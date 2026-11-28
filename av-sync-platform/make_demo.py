"""Create an explicitly synthetic public demonstration clip, with no user results."""
from app import DATA, db, run_ffmpeg
import json

vid = 'demo_flash_beep'
folder = DATA / vid
folder.mkdir(exist_ok=True)
run_ffmpeg(['-f','lavfi','-i',"color=c=0x163e33:s=640x360:r=60:d=8,drawbox=x=240:y=100:w=160:h=160:color=0xd9ff85:t=fill:enable='between(t,1,1.12)+between(t,3,3.12)+between(t,5,5.12)'",
            '-f','lavfi','-i',"aevalsrc=if(between(t\\,1\\,1.08)+between(t\\,3\\,3.08)+between(t\\,5\\,5.08)\\,0.4*sin(2*PI*650*t)\\,0):s=48000:d=8",
            '-c:v','libx264','-pix_fmt','yuv420p','-c:a','aac','-shortest','-movflags','+faststart',str(folder/'original.mp4')])
with db() as c:
    c.execute('INSERT OR IGNORE INTO videos (id,owner,title,category,public) VALUES (?,?,?,?,1)',(vid,'system','合成演示 · 闪光与短音（非真人实验）','其他'))
    baseline=dict(kind='synthetic',correction_ms=0,uncertainty_ms=17,revision=1,
        evidence='程序生成：闪光与短音预设在1、3、5秒。60fps，保守以一帧约17ms记录素材时间不确定性，非硬件实测误差。',hardware_verified=False)
    c.execute('UPDATE videos SET baseline=?,revision=1 WHERE id=? AND revision=0',(json.dumps(baseline,ensure_ascii=False),vid))
print('演示素材已生成；事件预设时刻为 1、3、5 秒，编码与设备实际输出另行验证。')
