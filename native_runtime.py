"""Pinned portable Agent WeChat lifecycle. Does not log in or import any profile."""
import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path
import subprocess
import urllib.request
import uuid
from runtime_platform import WX_ASSET, WX_NAME, WX_SHA256, default_data_dir, require_supported

ROOT = Path(__file__).resolve().parent
VERSION = '2.5.0'
COMMIT = 'ce5c0687c0e99e3f93fd85266baa3fad26d63a11'
SHA256 = WX_SHA256
PORT = 18768
DIRECTORY = ROOT / 'tools' / 'agent-wechat-2.5.0'
EXE = DIRECTORY / WX_NAME
DATA = default_data_dir()


def prepare():
    require_supported()
    DIRECTORY.mkdir(parents=True, exist_ok=True)
    assets = [(WX_NAME, WX_ASSET, SHA256),
              ('THIRD-PARTY-NOTICES.txt', 'wx-v2.5.0-THIRD-PARTY-NOTICES.txt', '2c2b8ae50533dc8f7c86a4c930a1f31d806e53aa905cf13e2f5d7ee0fa1c1331')]
    for name, asset, expected in assets:
        path = DIRECTORY / name
        if not path.exists():
            url = 'https://github.com/thisnick/agent-wechat/releases/download/v2.5.0/' + asset
            with urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': 'WechatConsole/1'}), timeout=60) as response:
                payload = response.read(60_000_001)
            if len(payload)>60_000_000 or hashlib.sha256(payload).hexdigest() != expected:
                raise ValueError('下载内容未通过发布摘要校验，未运行')
            path.write_bytes(payload)
            if os.name != 'nt' and name == WX_NAME:path.chmod(0o755)
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError('已有文件摘要不匹配，保留文件并停止')
    # This module does not add PATH, registry entries, services, firewall rules,
    # a Windows installer, or an automatic scheduled task.


def lifecycle(action, data_dir=None):
    if not EXE.is_file() or hashlib.sha256(EXE.read_bytes()).hexdigest() != SHA256:
        raise ValueError('请先运行 python native_runtime.py prepare 下载并校验独立程序')
    data = Path(data_dir) if data_dir is not None else DATA
    data.mkdir(parents=True, exist_ok=True)
    config = data / 'agent-wechat-server.toml'
    if not config.exists():
        config.write_text('schemaVersion = 1\n', encoding='utf-8')
    # Only our own explicit settings/data, no implicit official-profile discovery.
    command = [str(EXE), '--json', '--server-config', str(config), '--data-dir', str(data/'agent-wechat'),
               '--listen', '127.0.0.1:'+str(PORT), 'daemon', action]
    env = {k:v for k,v in os.environ.items() if not k.startswith('AGENT_WECHAT_')}
    env['XDG_CONFIG_HOME'] = str(data/'agent-wechat-config')
    env['XDG_DATA_HOME'] = str(data/'agent-wechat-xdg')
    trace = data / 'runtime-output'
    trace.mkdir(exist_ok=True)
    # Windows launcher descendants can inherit pipe handles. Files avoid a stuck
    # communicate() and retain evidence; output never contains a token argument.
    stem = uuid.uuid4().hex
    output, errors = trace/(stem+'.out'), trace/(stem+'.err')
    with output.open('wb') as out, errors.open('wb') as err:
        result = subprocess.run(command, cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                timeout=40, creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    if result.returncode:
        raise ValueError('本地独立服务操作失败；请检查固定端口 18768 是否占用及本项目数据权限，不会操作其他服务')
    value = json.loads(output.read_text(encoding='utf-8'))
    if action == 'start' and value.get('state') != 'ready':
        raise ValueError('独立服务尚未就绪')
    return value


def main():
    parser = argparse.ArgumentParser(description='本项目开源微信服务；管理命令不会登录微信')
    parser.add_argument('action', choices=['prepare','start','stop','status'])
    args = parser.parse_args()
    try:
        if args.action == 'prepare':
            prepare()
            print('Agent WeChat 2.5.0 portable files verified. No login or system installation.')
        else:
            result = lifecycle(args.action)
            print(json.dumps({'action':args.action,'state':result.get('state', 'stopped' if args.action=='stop' else 'unknown'),
                              'port':PORT,'login_requested':False}, ensure_ascii=False))
    except (OSError, ValueError, subprocess.SubprocessError):
        raise SystemExit('开源微信服务操作失败；请核对已校验的独立程序、固定端口和本项目数据权限。未申请微信登录。')


if __name__ == '__main__':
    main()
