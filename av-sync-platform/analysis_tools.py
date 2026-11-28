"""Transparent candidate detection and descriptive, grid-based interval analysis."""
import subprocess
import wave
from pathlib import Path

import imageio_ffmpeg
import numpy as np


def peak_events(values, threshold, minimum_gap):
    indices=[]
    for i in range(1,len(values)-1):
        if values[i] >= threshold and values[i] > values[i-1] and values[i] >= values[i+1]:
            if indices and i-indices[-1]<minimum_gap:
                if values[i]>values[indices[-1]]:
                    indices[-1]=i
            else:
                indices.append(i)
    return indices


def detect_candidates(path, wav_path, roi=(0,0,1,1), method='impact'):
    # Fixed-rate analysis grid only; candidate times are approximate, not exact frame timestamps.
    p=subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(),'-v','error','-nostdin','-i',str(path),
                      '-t','30','-vf','fps=30,scale=160:90','-pix_fmt','gray','-f','rawvideo','-'],
                     capture_output=True,timeout=90)
    if p.returncode or not p.stdout:
        raise ValueError('画面分析失败')
    frames=np.frombuffer(p.stdout,dtype=np.uint8).reshape(-1,90,160).astype(np.float32)
    x,y,w,h=roi
    region=frames[:,int(y*90):max(int((y+h)*90),int(y*90)+1),int(x*160):max(int((x+w)*160),int(x*160)+1)]
    if method=='flash':
        curve=region.mean(axis=(1,2))
        changes=np.maximum(0,np.diff(curve,prepend=curve[0]))
        vi=peak_events(changes,max(8,float(changes.max())*.35),8)
        description='区域亮度突增（只适合闪光刺激）'
    else:
        # Dark object on light background, viewed side-on, moving vertically.
        weights=np.maximum(0,100-region)
        mass=weights.sum(axis=(1,2))
        ys=np.arange(region.shape[1])[None,:,None]
        curve=(weights*ys).sum(axis=(1,2))/np.maximum(mass,1)
        curve=np.convolve(np.pad(curve,(1,1),mode='edge'),[.25,.5,.25],mode='valid')
        prominence=max(1.,float(np.ptp(curve))*.10)
        vi=[]
        for i in range(3,len(curve)-3):
            if mass[i]>30 and curve[i]>=max(curve[i-2:i]) and curve[i]>max(curve[i+1:i+3]) and curve[i]-min(curve[max(0,i-8):i])>prominence:
                if not vi or i-vi[-1]>=8:
                    vi.append(i)
        description='浅背景深色物体的竖直位置反转（接触候选，不是接触证明）'
    visual=[round(i/30,4) for i in vi][:80]
    with wave.open(str(wav_path)) as f:
        rate=f.getframerate()
        a=np.frombuffer(f.readframes(min(f.getnframes(),rate*30)),dtype='<i2').astype(float)/32768
    hop=max(1,round(rate*.002))
    n=len(a)//hop
    env=np.sqrt(np.mean(a[:n*hop].reshape(n,hop)**2,axis=1)) if n else np.array([])
    audio=[]
    if env.size and env.max()>.002:
        threshold=max(.003,float(np.median(env))*4,float(env.max())*.16)
        active=env>threshold
        starts=np.where(active & ~np.r_[False,active[:-1]])[0]
        for i in starts:
            t=i*hop/rate
            if not audio or t-audio[-1]>.25:
                audio.append(round(t,4))
    audio=audio[:80]
    # Search constant-lag hypotheses; match each event at most once.
    hypotheses={round((a-v)/.02)*.02 for a in audio for v in visual if abs(a-v)<=2}
    candidates=[]
    for lag in hypotheses:
        used=set();pairs=[]
        for v in visual:
            options=[(abs(a-v-lag),j,a) for j,a in enumerate(audio) if j not in used and abs(a-v-lag)<=.065]
            if options:
                _,j,a=min(options);used.add(j);pairs.append(dict(visual_s=v,audio_s=a))
        if pairs:
            residuals=np.array([m['audio_s']-m['visual_s'] for m in pairs])
            median=float(np.median(residuals))
            candidates.append((len(pairs),float(np.median(abs(residuals-median))),median,pairs))
    candidates.sort(key=lambda c:(-c[0],c[1],abs(c[2])))
    best=candidates[0] if candidates else None
    ambiguous=bool(best and any(c[0]==best[0] and abs(c[2]-best[2])>.12 and c[1]<=best[1]+.02 for c in candidates[1:]))
    return dict(visual=visual,audio=audio,pairs=best[3] if best else [],
                estimated_lag_ms=round(best[2]*1000) if best else None,
                ambiguous=ambiguous,uncertainty_ms=70,method=description,
                warning='仅分析前30秒；默认误差70ms为保守算法设置，非实测置信区间。候选必须人工复核。重复节奏可能有错配。'+('检测存在多解，不能直接采用。' if ambiguous else ''))


def interval_report(trials, minimum_repeats=3):
    groups={}
    for t in trials:
        key=float(t['offset'])
        g=groups.setdefault(key,dict(offset=key,total=0,synchronous=0,uncertain=0))
        g['total']+=1;g['synchronous']+=t['judgment']=='同步';g['uncertain']+=t['judgment']=='无法判断'
    points=[]
    for x,g in sorted(groups.items()):
        g['accepted']=None if g['total']<minimum_repeats or g['uncertain'] else g['synchronous']/g['total']>=2/3
        points.append(g)
    runs=[];run=[]
    for i,g in enumerate(points+[dict(accepted=False)]):
        if g['accepted'] is True:
            run.append(g)
        elif run:
            first=points.index(run[0]);last=points.index(run[-1])
            bounded=first>0 and last<len(points)-1 and points[first-1]['accepted'] is False and points[last+1]['accepted'] is False
            runs.append(dict(lower=run[0]['offset'],upper=run[-1]['offset'],span_ms=run[-1]['offset']-run[0]['offset'],
                             points=len(run),bounded=bounded,
                             lower_bracket=[points[first-1]['offset'],run[0]['offset']] if first>0 else None,
                             upper_bracket=[run[-1]['offset'],points[last+1]['offset']] if last<len(points)-1 else None))
            run=[]
    usable=len(runs)==1 and runs[0]['bounded'] and runs[0]['points']>=2 and all(p['accepted'] is not None for p in points)
    return dict(points=points,runs=runs,usable=usable,
                rule='每条件至少3次、无无法判断记录、同步比例≥2/3；描述已测网格，不拟合连续阈值。',
                note='可比较的是已测同步点跨度。仅一个连续区段且两侧有拒绝点时才生成宽度比较；网格稀疏、区段多解或边界未封闭时不下结论。')
