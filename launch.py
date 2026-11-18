"""Open the existing local console, or start this project's backend quietly."""
import argparse
import hashlib
import http.client
import json
from pathlib import Path
import subprocess
import sys
import time
import webbrowser

ROOT=Path(__file__).resolve().parent

def backend_version():
    digest = hashlib.sha256()
    for path in sorted(ROOT.glob('*.py')):
        digest.update(path.name.encode('utf-8') + b'\0')
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def status(port):
    connection=http.client.HTTPConnection('127.0.0.1',port,timeout=1)
    try:
        connection.request('GET','/api/status');r=connection.getresponse()
        if r.status==200 and r.getheader('Server','').startswith('LocalConsole/1'):
            info=json.loads(r.read())
            if isinstance(info,dict) and 'setup_required' in info:return info
    except (OSError,ValueError,http.client.HTTPException):return None
    finally:connection.close()

def running(port):
    return status(port) is not None

def main():
    parser=argparse.ArgumentParser();parser.add_argument('--port',type=int,default=18765)
    args,rest=parser.parse_known_args()
    current = status(args.port)
    if current is None:
        logs=ROOT/'data'/'runtime-output';logs.mkdir(parents=True,exist_ok=True)
        with (logs/'console-launch.log').open('ab') as output:
            child=subprocess.Popen([sys.executable,'-X','utf8',str(ROOT/'app.py'),'--port',str(args.port),*rest],cwd=ROOT,
                stdin=subprocess.DEVNULL,stdout=output,stderr=output,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        deadline=time.monotonic()+20
        while (current := status(args.port)) is None:
            if child.poll() is not None or time.monotonic()>deadline:
                raise SystemExit('平台未能启动。请检查端口，详情见 data/runtime-output/console-launch.log')
            time.sleep(.3)
    webbrowser.open('http://127.0.0.1:'+str(args.port)+'/')
    if current.get('backend_version') != backend_version():
        raise SystemExit('已打开正在运行的旧版微桥。请退出微桥后台，再双击 start.cmd 加载当前版本。')

if __name__=='__main__':main()
