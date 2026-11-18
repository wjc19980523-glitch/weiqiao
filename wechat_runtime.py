"""Start/stop the project-scoped protocol containers. Never logs in to WeChat."""
import argparse
import json
import os
from pathlib import Path
import secrets
import subprocess
from local_credentials import _dpapi

ROOT = Path(__file__).resolve().parent
IMAGE = 'registry.cn-shenzhen.aliyuncs.com/houhou/wechat-ipad:latest'
BLOCK_REASON = '协议服务缺少提供方的内部鉴权配置，当前版本无法启动；需要取得匹配版本的配置说明后才能登录'


def runtime_block(directory):
    path = Path(directory) / 'wechat-runtime-status.json'
    try:
        if path.is_file() and path.stat().st_size < 4096:
            value = json.loads(path.read_text(encoding='utf-8'))
            if value.get('state') == 'blocked_internal_auth':
                return BLOCK_REASON
    except (OSError, ValueError, AttributeError):
        return '本地接入状态文件无法读取，需先检查配置'
    return ''


def runtime_secrets(directory, create=False):
    path = Path(directory) / 'wechat-runtime.dpapi'
    if path.exists():
        value = json.loads(_dpapi(path.read_bytes(), decrypt=True))
        if not isinstance(value, dict) or set(value) != {'gateway', 'redis'} or any(
                not isinstance(x, str) or len(x) != 64 or any(c not in '0123456789abcdef' for c in x) for x in value.values()):
            raise ValueError('Invalid runtime credentials')
        return value
    if not create:
        return {}
    value = {'gateway': secrets.token_hex(32), 'redis': secrets.token_hex(32)}
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_suffix('.pending')
    pending.write_bytes(_dpapi(json.dumps(value).encode()))
    os.replace(pending, path)
    return value


def compose_env(directory):
    value = runtime_secrets(directory, create=True)
    lock = Path(directory) / 'wechat-image.json'
    if lock.exists():
        image = json.loads(lock.read_text(encoding='utf-8'))['image']
    else:
        # The user-visible pull is separate. Pin the already downloaded digest.
        result = subprocess.run(['docker', 'image', 'inspect', IMAGE, '--format', '{{json .RepoDigests}}'],
                                capture_output=True, text=True, check=True, timeout=15)
        matches = [x for x in json.loads(result.stdout) if x.startswith(IMAGE.rsplit(':', 1)[0] + '@sha256:')]
        if not matches:
            raise ValueError('Protocol image digest unavailable')
        image = matches[0]
        lock.write_text(json.dumps({'image': image}), encoding='utf-8')
    if not image.startswith(IMAGE.rsplit(':', 1)[0] + '@sha256:') or len(image.rsplit(':', 1)[-1]) != 64:
        raise ValueError('Invalid pinned protocol image')
    env = os.environ.copy()
    env.update(WECHAT_GATEWAY_TOKEN=value['gateway'], WECHAT_REDIS_PASSWORD=value['redis'], WECHAT_PROTOCOL_IMAGE=image)
    return env


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['start', 'stop', 'status'])
    args = parser.parse_args()
    try:
        if args.action == 'start' and runtime_block(ROOT / 'data'):
            raise SystemExit(BLOCK_REASON + '。本次没有启动协议容器。')
        env = compose_env(ROOT / 'data')
        command = ['docker', 'compose', '-f', str(ROOT / 'bridge' / 'compose.json')]
        command += {'start': ['up', '-d'], 'stop': ['stop'], 'status': ['ps']}[args.action]
        result = subprocess.run(command, cwd=ROOT / 'bridge', env=env, check=False)
        raise SystemExit(result.returncode)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        raise SystemExit('WeChat runtime unavailable. Check Docker and local encrypted configuration; no login attempted.')


if __name__ == '__main__':
    main()
