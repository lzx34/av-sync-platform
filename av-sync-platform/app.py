import csv
import io
import json
import math
import os
import secrets
import sqlite3
import subprocess
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path

from flask import Flask, abort, jsonify, request, send_file, send_from_directory, session
import imageio_ffmpeg
from werkzeug.middleware.proxy_fix import ProxyFix
from analysis_tools import detect_candidates, interval_report

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get('AVSYNC_DATA', ROOT / 'data'))
DATA.mkdir(parents=True, exist_ok=True)
app = Flask(__name__, static_folder='static')
if os.environ.get('AVSYNC_TRUST_PROXY') == '1':
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
keyfile = DATA / 'secret'
if not keyfile.exists():
    keyfile.write_text(secrets.token_hex(32))
app.secret_key = keyfile.read_text()
app.config.update(MAX_CONTENT_LENGTH=200 * 1024 * 1024, SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax')
app.config['SESSION_COOKIE_SECURE'] = os.environ.get('AVSYNC_HTTPS') == '1'
if os.environ.get('AVSYNC_SECRET_KEY'):
    app.secret_key = os.environ['AVSYNC_SECRET_KEY']
render_lock = threading.Lock()

@contextmanager
def db():
    conn = sqlite3.connect(DATA / 'records.sqlite')
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            yield conn
    finally:
        conn.close()

with db() as c:
    c.executescript('''CREATE TABLE IF NOT EXISTS videos (
    id TEXT PRIMARY KEY, owner TEXT, title TEXT, category TEXT, public INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS results (id TEXT PRIMARY KEY, owner TEXT, video TEXT,
    offset REAL, judgment TEXT, mode TEXT, environment TEXT, trials TEXT,
    public INTEGER, downloadable INTEGER, created TEXT DEFAULT CURRENT_TIMESTAMP);''')
    for table, name, declaration in [('videos','baseline',"TEXT DEFAULT '{}'"),
                                     ('videos','revision','INTEGER DEFAULT 0'),
                                     ('results','reference',"TEXT DEFAULT 'original'"),
                                     ('results','baseline_snapshot',"TEXT DEFAULT '{}'"),
                                     ('results','protocol',"TEXT DEFAULT '{}'" )]:
        if name not in [r['name'] for r in c.execute(f'PRAGMA table_info({table})')]:
            c.execute(f'ALTER TABLE {table} ADD COLUMN {name} {declaration}')

@app.before_request
def identify():
    if request.method in ('POST', 'DELETE'):
        origin = request.headers.get('Origin')
        if origin and origin != request.host_url.rstrip('/'):
            abort(403)
    if 'owner' not in session:
        session['owner'] = secrets.token_hex(16)

def video(vid):
    with db() as c:
        row = c.execute('SELECT * FROM videos WHERE id=?', (vid,)).fetchone()
    if not row or (row['owner'] != session['owner'] and not row['public']):
        abort(404)
    return row

def run_ffmpeg(args):
    p = subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), '-hide_banner', '-loglevel', 'error', '-nostdin', '-y'] + args,
                       capture_output=True, timeout=180)
    if p.returncode:
        app.logger.error('FFmpeg: %s', p.stderr.decode('utf-8', errors='replace')[-2000:])
        raise ValueError('视频处理失败，请使用包含音轨的常规 MP4/MOV/WebM 视频。')

@app.errorhandler(ValueError)
def invalid(e):
    return jsonify(error=str(e)), 400

@app.errorhandler(413)
def too_large(e):
    return jsonify(error='视频不能超过 200 MB'), 413

@app.errorhandler(subprocess.TimeoutExpired)
def timeout(e):
    return jsonify(error='处理超时，请使用更短的视频。'), 408

@app.get('/')
def index():
    return send_from_directory(app.static_folder, 'index.html')

@app.get('/health')
def health():
    return jsonify(status='ok')

@app.get('/api/videos')
def listing():
    with db() as c:
        rows = c.execute('SELECT * FROM videos WHERE owner=? OR public=1 ORDER BY rowid DESC', (session['owner'],)).fetchall()
    return jsonify([dict(id=r['id'], title=r['title'], category=r['category'], public=bool(r['public']), mine=r['owner']==session['owner'], baseline=json.loads(r['baseline']), revision=r['revision']) for r in rows])

@app.post('/api/videos')
def upload():
    f = request.files.get('file')
    if not f:
        raise ValueError('请选择视频')
    vid = uuid.uuid4().hex
    folder = DATA / vid
    folder.mkdir()
    src = folder / 'input'
    f.save(src)
    try:
        run_ffmpeg(['-i', str(src), '-t', '120', '-map', '0:v:0', '-map', '0:a:0', '-vf', "scale='trunc(min(1280,iw)/2)*2':-2",
                    '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '23', '-c:a', 'aac', '-movflags', '+faststart', str(folder/'original.mp4')])
    finally:
        src.unlink(missing_ok=True)
    with db() as c:
        c.execute('INSERT INTO videos (id,owner,title,category,public) VALUES (?,?,?,?,0)', (vid, session['owner'], request.form.get('title','未命名视频')[:120], request.form.get('category','其他')[:30]))
    return jsonify(id=vid)

@app.get('/media/<vid>/<name>')
def media(vid, name):
    video(vid)
    if name not in ('original.mp4','waveform.wav') and not (name.startswith('shift_') and name.endswith('.mp4') and name[6:-4].lstrip('-').isdigit()):
        abort(404)
    return send_from_directory(DATA / vid, name, conditional=True)

@app.post('/api/preview')
def preview():
    body = request.get_json()
    vid = body['video']
    row = video(vid)
    offset = int(body['offset'])
    if not -2000 <= offset <= 2000:
        raise ValueError('偏移范围为 -2000 至 2000 ms')
    if body.get('reference') == 'baseline':
        baseline = json.loads(row['baseline'])
        if not baseline or baseline['kind'] == 'subjective':
            raise ValueError('先建立有事件依据的素材基准，主观满意位置不能当作客观基准。')
        if body.get('revision') != row['revision']:
            raise ValueError('基准已变化，请重新选择素材并开始测试。')
        offset += baseline['correction_ms']
    if abs(offset) > 4000:
        raise ValueError('叠加基准后的偏移超出处理范围。')
    folder = DATA / vid
    name = f'shift_{offset}.mp4'
    with render_lock:
        if not (folder / name).exists():
            # Positive = delay audio. Negative = trim audio. Pad to original video duration.
            af = f'adelay={offset}:all=1,apad' if offset >= 0 else f'atrim=start={-offset/1000},asetpts=PTS-STARTPTS,apad'
            temp = folder / 'rendering.mp4'
            try:
                run_ffmpeg(['-i', str(folder/'original.mp4'), '-map','0:v:0','-map','0:a:0', '-c:v','copy',
                            '-af', af, '-c:a','aac', '-shortest', '-movflags','+faststart', str(temp)])
                temp.replace(folder/name)
            finally:
                temp.unlink(missing_ok=True)
    return jsonify(url=f'/media/{vid}/{name}', original_offset=offset)

@app.post('/api/videos/<vid>/baseline')
def baseline_update(vid):
    row = video(vid)
    if row['owner'] != session['owner']:
        abort(403)
    b = request.json
    kind = b.get('kind')
    if kind not in ('event','subjective'):
        raise ValueError('请选择事件标记或主观参考。')
    evidence = str(b.get('evidence','')).strip()
    uncertainty = float(b.get('uncertainty_ms',0))
    if len(evidence) < 5 or len(evidence)>2000 or not math.isfinite(uncertainty) or not 0 < uncertainty <= 2000:
        raise ValueError('请填写依据（5–2000字）和大于0的估计误差。')
    baseline = dict(kind=kind, evidence=evidence, uncertainty_ms=uncertainty,
                    hardware_verified=False, revision=row['revision']+1)
    if kind == 'event':
        marks = b.get('marks',[])
        if not 1 <= len(marks) <= 20:
            raise ValueError('请标记1至20组同一事件的画面接触时刻与声音起点。')
        differences=[]
        for mark in marks:
            v,a = float(mark['visual_s']),float(mark['audio_s'])
            if not all(math.isfinite(x) and 0<=x<=120 for x in (v,a)):
                raise ValueError('事件时刻应在0至120秒之间。')
            differences.append((a-v)*1000)
        spread=max(differences)-min(differences)
        if spread > max(2*uncertainty,40):
            raise ValueError('多组事件偏差不一致，可能存在漂移或标记错误，请检查。')
        baseline.update(marks=marks, correction_ms=round(-sum(differences)/len(differences)), spread_ms=spread)
    else:
        value=float(b.get('correction_ms',0))
        if not math.isfinite(value):
            raise ValueError('修正量不合法')
        baseline['correction_ms']=round(value)
    if abs(baseline['correction_ms'])>2000:
        raise ValueError('基准修正超过2000毫秒，请检查标记。')
    with db() as c:
        c.execute('UPDATE videos SET baseline=?,revision=? WHERE id=?', (json.dumps(baseline,ensure_ascii=False),baseline['revision'],vid))
    return jsonify(baseline=baseline)

@app.post('/api/videos/<vid>/waveform')
def waveform(vid):
    video(vid)
    folder=DATA/vid
    with render_lock:
        if not (folder/'waveform.wav').exists():
            run_ffmpeg(['-i',str(folder/'original.mp4'),'-vn','-ac','1','-ar','16000','-c:a','pcm_s16le',str(folder/'waveform.wav')])
    return jsonify(url=f'/media/{vid}/waveform.wav')

@app.post('/api/videos/<vid>/detect')
def detect(vid):
    video(vid)
    body=request.get_json() or {}
    roi=body.get('roi',[0,0,1,1])
    if len(roi)!=4 or not all(isinstance(v,(int,float)) and math.isfinite(v) for v in roi):
        raise ValueError('区域格式错误')
    x,y,w,h=roi
    if min(x,y)<0 or min(w,h)<=0 or x+w>1 or y+h>1:
        raise ValueError('区域须位于画面内，宽高大于0')
    method=body.get('method','impact')
    if method not in ('impact','flash'):
        raise ValueError('不支持的检测类型')
    folder=DATA/vid
    with render_lock:
        if not (folder/'waveform.wav').exists():
            run_ffmpeg(['-i',str(folder/'original.mp4'),'-vn','-ac','1','-ar','16000','-c:a','pcm_s16le',str(folder/'waveform.wav')])
        return jsonify(detect_candidates(folder/'original.mp4',folder/'waveform.wav',roi,method))

@app.get('/api/videos/<vid>/frame')
def frame(vid):
    video(vid)
    t=float(request.args.get('time',0))
    if not math.isfinite(t) or not 0<=t<=120:
        raise ValueError('时间超出范围')
    p=subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(),'-v','error','-nostdin','-ss',str(t),'-i',str(DATA/vid/'original.mp4'),
                      '-frames:v','1','-vf','scale=640:-2','-f','image2pipe','-c:v','png','-'],capture_output=True,timeout=30)
    if p.returncode or not p.stdout:
        raise ValueError('该时刻没有可用画面')
    return send_file(io.BytesIO(p.stdout),mimetype='image/png')

@app.get('/api/analysis')
def personal_analysis():
    with db() as c:
        rows=c.execute('SELECT r.*,v.title FROM results r JOIN videos v ON v.id=r.video WHERE r.owner=? AND r.mode=? ORDER BY r.created DESC',
                       (session['owner'],'测试')).fetchall()
    reports=[]
    for r in rows:
        snap=json.loads(r['baseline_snapshot'])
        if r['reference']!='baseline' or not snap:
            continue
        report=interval_report(json.loads(r['trials']))
        report.update(id=r['id'],video=r['video'],title=r['title'],environment=r['environment'],baseline=snap)
        reports.append(report)
    comparisons=[]
    for i,a in enumerate(reports):
        for b in reports[i+1:]:
            if a['video']==b['video'] or not a['usable'] or not b['usable']:
                continue
            ra,rb=a['runs'][0],b['runs'][0]
            delta=ra['span_ms']-rb['span_ms']
            same_environment=bool(a['environment'].strip()) and a['environment']==b['environment']
            comparisons.append(dict(a=a['id'],b=b['id'],difference_ms=delta,
                text=f"本次记录中，{a['title']}与{b['title']}的已测同步点跨度相差{abs(delta):g} ms。"+
                     ('播放条件填写一致，但未硬件核验。' if same_environment else '播放条件未填写或不同，不能单独归因于素材。')+
                     '结果仅适用于当前参与者与素材；不是类别规律或显著性结论。'))
    return jsonify(reports=reports,comparisons=comparisons)

@app.post('/api/videos/<vid>/visibility')
def visibility(vid):
    row = video(vid)
    if row['owner'] != session['owner']:
        abort(403)
    with db() as c:
        c.execute('UPDATE videos SET public=? WHERE id=?', (int(bool(request.json.get('public'))), vid))
    return jsonify(ok=True)

@app.route('/api/results', methods=['GET','POST'])
def results():
    if request.method == 'POST':
        b = request.json
        row=video(b['video'])
        offset = float(b['offset'])
        if not -2000 <= offset <= 2000 or b['judgment'] not in ['同步','声音早了','声音晚了','无法判断']:
            raise ValueError('结果参数不合法')
        rid = uuid.uuid4().hex
        reference=b.get('reference','original')
        snapshot={}
        if b.get('mode')=='测试':
            snapshot=json.loads(row['baseline'])
            if reference!='baseline' or not snapshot or snapshot['kind']=='subjective' or b.get('revision')!=row['revision']:
                raise ValueError('固定条件测试必须基于当前有效的事件基准；旧记录不自动改写。')
        elif reference!='original':
            raise ValueError('校准记录必须相对原片。')
        trials=b.get('trials',[])
        if not isinstance(trials,list) or len(trials)>500:
            raise ValueError('测试记录格式错误')
        for t in trials:
            if not isinstance(t,dict) or t.get('judgment') not in ['同步','声音早了','声音晚了','无法判断'] or not math.isfinite(float(t.get('offset',float('nan')))) or abs(float(t['offset']))>2000:
                raise ValueError('逐轮记录格式错误')
        with db() as c:
            c.execute('INSERT INTO results (id,owner,video,offset,judgment,mode,environment,trials,public,downloadable,reference,baseline_snapshot,protocol) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                      (rid, session['owner'], b['video'], offset, b['judgment'], str(b.get('mode','校准'))[:20],
                       str(b.get('environment',''))[:300], json.dumps(trials,ensure_ascii=False),
                       int(bool(b.get('public'))), int(bool(b.get('public') and b.get('downloadable'))),reference,
                       json.dumps(snapshot,ensure_ascii=False),json.dumps(b.get('protocol',{}),ensure_ascii=False)))
        return jsonify(id=rid)
    with db() as c:
        rows = c.execute('SELECT r.*,v.title,v.category FROM results r JOIN videos v ON v.id=r.video WHERE r.owner=? ORDER BY r.created DESC', (session['owner'],)).fetchall()
    return jsonify([dict(r) for r in rows])

@app.delete('/api/results/<rid>')
def delete_result(rid):
    with db() as c:
        c.execute('DELETE FROM results WHERE id=? AND owner=?', (rid,session['owner']))
    return jsonify(ok=True)

@app.get('/api/public/<vid>')
def public_results(vid):
    video(vid)
    with db() as c:
        rows = c.execute('SELECT offset,judgment,mode FROM results WHERE video=? AND public=1', (vid,)).fetchall()
    return jsonify([dict(r) for r in rows])

@app.get('/api/public/<vid>/summary')
def summary(vid):
    row=video(vid)
    if not row['public']:
        abort(404)
    with db() as c:
        rows=c.execute('SELECT mode,offset,judgment,trials,reference,baseline_snapshot FROM results WHERE video=? AND public=1',(vid,)).fetchall()
    groups={}
    calibration=[]
    for r in rows:
        snap=json.loads(r['baseline_snapshot'])
        if r['mode']!='测试' or r['reference']!='baseline' or not snap:
            calibration.append(dict(offset=r['offset'],judgment=r['judgment']))
            continue
        for t in json.loads(r['trials']):
            key=(snap['revision'],float(t['offset']))
            g=groups.setdefault(key,dict(revision=key[0],offset=key[1],total=0,synchronous=0,uncertain=0))
            g['total']+=1
            g['synchronous']+=t['judgment']=='同步'
            g['uncertain']+=t['judgment']=='无法判断'
    return jsonify(records=len(rows),calibration=calibration,conditions=sorted(groups.values(),key=lambda g:(g['revision'],g['offset'])))

@app.get('/api/export')
def export():
    public = request.args.get('public') == '1'
    with db() as c:
        if public:
            rows = c.execute('SELECT r.video,v.title,v.category,r.offset,r.judgment,r.mode,r.trials,r.reference,r.baseline_snapshot,r.protocol FROM results r JOIN videos v ON v.id=r.video WHERE r.public=1 AND r.downloadable=1 AND v.public=1').fetchall()
        else:
            rows = c.execute('SELECT r.video,v.title,v.category,r.offset,r.judgment,r.mode,r.environment,r.trials,r.created,r.reference,r.baseline_snapshot,r.protocol FROM results r JOIN videos v ON v.id=r.video WHERE r.owner=?', (session['owner'],)).fetchall()
    out = io.StringIO()
    columns = list(rows[0].keys()) if rows else ['video','title','category','offset','judgment','mode']
    writer = csv.writer(out)
    writer.writerow(columns)
    for row in rows:
        values=dict(row)
        if public and 'trials' in values:
            values['trials']=json.dumps([{k:v for k,v in t.items() if k in ('offset','original_offset','reference','judgment')} for t in json.loads(values['trials'])],ensure_ascii=False)
        writer.writerow([("'"+str(values[k])) if str(values[k]).startswith(('=','+','-','@')) and not isinstance(values[k],(float,int)) else values[k] for k in columns])
    return send_file(io.BytesIO(out.getvalue().encode('utf-8-sig')), mimetype='text/csv', as_attachment=True, download_name='avsync-results.csv')

if __name__ == '__main__':
    app.run(host='127.0.0.1', port=5000, threaded=True)
