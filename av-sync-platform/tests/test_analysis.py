import tempfile
import unittest
from pathlib import Path

from analysis_tools import detect_candidates, interval_report

def run_ffmpeg(args):
    import subprocess
    import imageio_ffmpeg
    p=subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(),'-v','error','-nostdin','-y']+args,capture_output=True,timeout=90)
    if p.returncode:
        raise RuntimeError(p.stderr.decode(errors='replace'))


class AnalysisTests(unittest.TestCase):
    def test_flash_delay_detection(self):
        with tempfile.TemporaryDirectory() as d:
            d=Path(d)
            for lag in [-.1,.1]:
                events=[1+lag,2+lag,3+lag]
                expression='+'.join(f'between(t\\,{t}\\,{t+.06})' for t in events)
                run_ffmpeg(['-f','lavfi','-i',"color=c=black:s=160x90:r=30:d=4,drawbox=x=20:y=20:w=40:h=40:color=white:t=fill:enable='between(t,1,1.1)+between(t,2,2.1)+between(t,3,3.1)'",
                    '-f','lavfi','-i',f'aevalsrc=if({expression}\\,0.6*sin(2*PI*800*t)\\,0):s=16000:d=4',
                    '-c:v','libx264','-c:a','aac','-shortest',str(d/'sample.mp4')])
                run_ffmpeg(['-i',str(d/'sample.mp4'),'-vn','-ac','1','-ar','16000','-c:a','pcm_s16le',str(d/'a.wav')])
                r=detect_candidates(d/'sample.mp4',d/'a.wav',method='flash')
                self.assertGreaterEqual(len(r['pairs']),3)
                self.assertAlmostEqual(r['estimated_lag_ms'],lag*1000,delta=40)
                self.assertFalse(r['ambiguous'])

    def test_impact_candidates(self):
        import imageio_ffmpeg
        import subprocess
        import numpy as np
        with tempfile.TemporaryDirectory() as d:
            d=Path(d)
            frames=np.full((120,90,160,3),255,dtype=np.uint8)
            for i in range(120):
                y=round(20+40*(1-abs((i/30%1)-.5)*2))
                frames[i,y:y+8,70:78,:]=0
            p=subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(),'-v','error','-y','-f','rawvideo','-pix_fmt','rgb24','-s','160x90','-r','30','-i','-',
                '-c:v','libx264','-pix_fmt','yuv420p',str(d/'v.mp4')],input=frames.tobytes(),capture_output=True)
            self.assertEqual(p.returncode,0,p.stderr)
            run_ffmpeg(['-i',str(d/'v.mp4'),'-f','lavfi','-i',
                'aevalsrc=if(between(t\\,0.6\\,0.66)+between(t\\,1.6\\,1.66)+between(t\\,2.6\\,2.66)+between(t\\,3.6\\,3.66)\\,0.6*sin(2*PI*800*t)\\,0):s=16000:d=4',
                '-c:v','copy','-c:a','aac','-shortest',str(d/'s.mp4')])
            run_ffmpeg(['-i',str(d/'s.mp4'),'-vn','-ac','1','-ar','16000','-c:a','pcm_s16le',str(d/'a.wav')])
            r=detect_candidates(d/'s.mp4',d/'a.wav')
            self.assertGreaterEqual(len(r['pairs']),3)
            self.assertAlmostEqual(r['estimated_lag_ms'],100,delta=40)

    def test_interval_and_incomplete_cases(self):
        def trials(shift=0):
            return [dict(offset=x+shift,judgment='同步' if abs(x)<=100 else '声音晚了') for x in [-200,-100,0,100,200] for _ in range(3)]
        a=interval_report(trials());b=interval_report(trials(75))
        self.assertTrue(a['usable'])
        self.assertEqual(a['runs'][0]['span_ms'],200)
        self.assertEqual(a['runs'][0]['span_ms'],b['runs'][0]['span_ms'])
        self.assertEqual(a['runs'][0]['lower_bracket'],[-200,-100])
        self.assertFalse(interval_report(trials()[3:-3])['usable'])
        self.assertFalse(interval_report(trials()[::3])['usable'])
        t=trials();t[5]['judgment']='无法判断'
        self.assertFalse(interval_report(t)['usable'])

if __name__=='__main__':
    unittest.main()
