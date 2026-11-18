"""Double-click entry point for the self-contained Apple Silicon app bundle."""
import argparse
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import time
from launch import running
from runtime_platform import default_data_dir, require_supported

ROOT=Path(__file__).resolve().parent
PORT=18765


def alert(message):
    script='on run argv\n display alert "微桥" message (item 1 of argv) as critical\nend run'
    subprocess.run(['/usr/bin/osascript','-e',script,message],check=False)


def read_owner(path):
    from owned_process import OwnedProcess
    try:
        record=json.loads(path.read_text(encoding='utf-8'))
        if record['data_dir']!=str(path.parent.resolve()) or record['port']!=PORT:return None
        if type(record['created']) is not int or record['created']<=0:return None
        return OwnedProcess(record['pid'],sys.executable,record['created'])
    except (OSError,ValueError,KeyError,TypeError):return None


def run(stop=False):
    require_supported()
    if sys.platform!='darwin':raise ValueError('请在 Apple 芯片 Mac 上运行这个安装包')
    if int(platform.mac_ver()[0].split('.')[0])<15:raise ValueError('此安装包需要 macOS 15 或更新版本')
    import fcntl
    from owned_process import OwnedProcess
    data=default_data_dir();os.umask(0o077);data.mkdir(mode=0o700,parents=True,exist_ok=True);data.chmod(0o700)
    owner=data/'macos-console-owner.json'
    # Held for the whole launch/stop transaction, including readiness checks.
    with (data/'macos-launch.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        child=read_owner(owner)
        if stop:
            if child is None:
                if owner.exists():raise ValueError('无法核验原后台，请先从当前安装位置重新打开微桥，再使用停止入口')
                print('没有找到运行中的微桥后台。');return
            child.terminate()
            try:child.wait(timeout=120)
            except subprocess.TimeoutExpired:raise ValueError('平台仍在结束任务，请稍后再停止；没有强制中断发送') from None
            from native_runtime import lifecycle
            lifecycle('stop',data)
            owner.unlink(missing_ok=True)
            print('微桥已停止。再次双击微桥即可启动。')
            return
        if child is None:
            if running(PORT):raise ValueError('已有另一个平台实例占用端口，请先停止原实例')
            logs=data/'runtime-output';logs.mkdir(exist_ok=True)
            with (logs/'console-launch.log').open('ab') as output:
                child=subprocess.Popen([sys.executable,'-E','-s','-B','-X','utf8',str(ROOT/'app.py'),
                    '--port',str(PORT),'--data-dir',str(data)],cwd=data,stdin=subprocess.DEVNULL,
                    stdout=output,stderr=output,start_new_session=True)
            try:
                verified=OwnedProcess(child.pid,sys.executable)
                record={'pid':child.pid,'created':verified.created,'port':PORT,'data_dir':str(data.resolve())}
                temporary=owner.with_suffix('.tmp');temporary.write_text(json.dumps(record),encoding='utf-8');temporary.replace(owner)
            except (OSError,ValueError):
                child.terminate();child.wait(timeout=10)
                raise ValueError('后台未能启动，请查看“资源库/Application Support/微桥/runtime-output”日志') from None
        deadline=time.monotonic()+35
        while not running(PORT):
            if child.poll() is not None or time.monotonic()>deadline:
                raise ValueError('平台启动未完成，请查看“资源库/Application Support/微桥/runtime-output”日志')
            time.sleep(.25)
        subprocess.run(['/usr/bin/open',f'http://127.0.0.1:{PORT}/'],check=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--stop',action='store_true');args=parser.parse_args()
    try:run(args.stop)
    except (OSError,ValueError,subprocess.SubprocessError) as error:
        alert(str(error));raise SystemExit(1)
