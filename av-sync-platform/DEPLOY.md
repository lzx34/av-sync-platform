# 在线课堂演示部署

本项目提供Render的Python Web Service配置。将新版代码上传到GitHub后，登录Render，新建Blueprint并选择此仓库，Render会读取根目录的render.yaml，创建Free实例。部署完成后，服务页面显示的https://…onrender.com地址即可提供给老师。

如果使用New → Web Service创建，填写以下参数：

- Language：Python 3。
- Build Command：pip install -r requirements-deploy.txt。
- Start Command：python make_demo.py && gunicorn app:app --bind 0.0.0.0:$PORT --workers 1 --threads 4 --timeout 240。
- Health Check Path：/health。
- Instance Type：Free。
- 环境变量AVSYNC_TRUST_PROXY和AVSYNC_HTTPS均设为1，AVSYNC_SECRET_KEY使用随机生成的密钥。

## 演示数据

每次启动生成合成闪光演示。Free实例空闲后会休眠，再次访问需要等待启动。上传视频和SQLite记录存放在临时文件系统中，休眠、重启或重新部署后可能被清除，请及时导出需要保留的结果。此配置用于课程体验，长期保存公共素材和判断记录需要持久化存储，当前配置未创建付费服务。

建议老师先使用合成演示，真实视频优先选择短片，视频处理需要等待服务器完成计算。本站点不依赖学生电脑持续开机。

代理信任与HTTPS Cookie配置仅由部署环境变量启用，本地启动仍使用原来的HTTP方式。生产进程使用一个Worker和四个线程，避免同时创建数据库及媒体任务时的多进程竞争。
