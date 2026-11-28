import io
import json
import os
import tempfile
import unittest
import sys
from pathlib import Path

tmp = tempfile.TemporaryDirectory()
os.environ['AVSYNC_DATA'] = tmp.name
if 'app' in sys.modules:
    raise RuntimeError('Test isolation requires importing app only after AVSYNC_DATA is set.')
from app import app, run_ffmpeg, db


class PlatformTests(unittest.TestCase):
    def setUp(self):
        with db() as c:
            c.execute('DELETE FROM results')
            c.execute('DELETE FROM videos')
    @classmethod
    def setUpClass(cls):
        cls.clip = Path(tmp.name) / 'sample.mp4'
        run_ffmpeg(['-f','lavfi','-i','color=c=white:s=320x240:r=30:d=2',
                    '-f','lavfi','-i',"aevalsrc=if(between(t\\,0.7\\,0.75)\\,0.7*sin(2*PI*800*t)\\,0):s=48000:d=2",
                    '-c:v','libx264','-c:a','aac','-shortest',str(cls.clip)])

    def test_complete_flow_and_privacy(self):
        client = app.test_client()
        other = app.test_client()
        with client.get('/') as response:
            self.assertEqual(response.status_code, 200)
        r = client.post('/api/videos', data={'title':'测试敲击','category':'敲击',
                        'file':(io.BytesIO(self.clip.read_bytes()),'sample.mp4')})
        self.assertEqual(r.status_code,200, r.data)
        vid = r.json['id']
        self.assertEqual(other.get(f'/media/{vid}/original.mp4').status_code,404)
        for offset in [-100,0,100]:
            r = client.post('/api/preview',json={'video':vid,'offset':offset})
            self.assertEqual(r.status_code,200,r.data)
            with client.get(r.json['url']) as response:
                self.assertEqual(response.status_code,200)
            self.assertEqual(other.get(r.json['url']).status_code,404)
        self.assertEqual(client.post('/api/preview',json={'video':vid,'offset':3000}).status_code,400)
        r = client.post('/api/results',json={'video':vid,'offset':100,'judgment':'同步','public':True,
            'downloadable':True,'trials':[{'offset':100,'judgment':'同步'}]})
        rid = r.json['id']
        self.assertNotIn('测试敲击',other.get('/api/export?public=1').data.decode('utf-8-sig'))
        client.post(f'/api/videos/{vid}/visibility',json={'public':True})
        self.assertEqual(len(other.get('/api/videos').json),1)
        self.assertEqual(len(other.get(f'/api/public/{vid}').json),1)
        self.assertIn('测试敲击',other.get('/api/export?public=1').data.decode('utf-8-sig'))
        self.assertEqual(other.post(f'/api/videos/{vid}/visibility',json={'public':False}).status_code,403)
        other.delete('/api/results/'+rid)
        self.assertEqual(len(client.get('/api/results').json),1)
        client.delete('/api/results/'+rid)
        self.assertEqual(other.get(f'/api/public/{vid}').json,[])
        client.post(f'/api/videos/{vid}/visibility',json={'public':False})
        self.assertEqual(other.get(f'/media/{vid}/original.mp4').status_code,404)

    def test_audio_shift(self):
        import array
        import wave
        client=app.test_client()
        r=client.post('/api/videos',data={'file':(io.BytesIO(self.clip.read_bytes()),'x.mp4')})
        vid=r.json['id']
        self.assertEqual(client.get(f'/api/videos/{vid}/frame?time=0.5').status_code,200)
        self.assertEqual(client.get(f'/api/videos/{vid}/frame?time=-1').status_code,400)
        detection=client.post(f'/api/videos/{vid}/detect',json={'method':'flash'})
        self.assertEqual(detection.status_code,200)
        self.assertIsNone(detection.json['estimated_lag_ms'])
        self.assertEqual(client.post(f'/api/videos/{vid}/detect',json={'roi':[0,0,2,1]}).status_code,400)
        onsets=[]
        for offset in [-100,0,100]:
            r=client.post('/api/preview',json={'video':vid,'offset':offset})
            target=Path(tmp.name)/vid/f'shift_{offset}.mp4'
            wav=Path(tmp.name)/f'{offset}.wav'
            run_ffmpeg(['-i',str(target),'-vn','-ac','1','-ar','48000','-c:a','pcm_s16le',str(wav)])
            with wave.open(str(wav)) as f:
                samples=array.array('h',f.readframes(f.getnframes()))
            onsets.append(next(i/48000 for i,v in enumerate(samples) if abs(v)>5000))
        self.assertAlmostEqual(onsets[1]-onsets[0],.1,delta=.005)
        self.assertAlmostEqual(onsets[2]-onsets[1],.1,delta=.005)

    def test_baseline_and_versioned_public_statistics(self):
        c=app.test_client()
        vid=c.post('/api/videos',data={'file':(io.BytesIO(self.clip.read_bytes()),'x.mp4')}).json['id']
        self.assertEqual(c.post('/api/preview',json={'video':vid,'offset':100,'reference':'baseline','revision':0}).status_code,400)
        base=dict(kind='event',marks=[dict(visual_s=.6,audio_s=.7)],evidence='人工标记接触事件与撞击音起点，示例测试',uncertainty_ms=34)
        b=c.post(f'/api/videos/{vid}/baseline',json=base)
        self.assertEqual(b.status_code,200,b.data)
        self.assertEqual(b.json['baseline']['correction_ms'],-100)
        p=c.post('/api/preview',json={'video':vid,'offset':100,'reference':'baseline','revision':1})
        self.assertEqual(p.json['original_offset'],0)
        record=dict(video=vid,offset=100,judgment='同步',mode='测试',reference='baseline',revision=1,public=True,downloadable=True,
                    trials=[dict(offset=100,judgment='同步'),dict(offset=100,judgment='不同步')])
        self.assertEqual(c.post('/api/results',json=record).status_code,400)
        record['trials'][1]['judgment']='声音晚了'
        self.assertEqual(c.post('/api/results',json=record).status_code,200)
        self.assertEqual(len(c.get('/api/analysis').json['reports']),1)
        self.assertFalse(c.get('/api/analysis').json['reports'][0]['usable'])
        c.post(f'/api/videos/{vid}/visibility',json={'public':True})
        stats=c.get(f'/api/public/{vid}/summary').json
        self.assertEqual(stats['conditions'][0]['total'],2)
        self.assertEqual(stats['conditions'][0]['synchronous'],1)
        c.post(f'/api/videos/{vid}/baseline',json=base)
        self.assertEqual(c.post('/api/results',json=record).status_code,400)
        self.assertEqual(json.loads(c.get('/api/results').json[0]['baseline_snapshot']),b.json['baseline'])
        self.assertEqual(c.get(f'/api/public/{vid}/summary').json['conditions'][0]['revision'],1)
        base.update(kind='subjective',correction_ms=-50)
        c.post(f'/api/videos/{vid}/baseline',json=base)
        self.assertEqual(c.post('/api/preview',json={'video':vid,'offset':100,'reference':'baseline','revision':3}).status_code,400)

if __name__=='__main__':
    unittest.main()
