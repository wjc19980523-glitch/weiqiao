"""Deployment preparation and interactive admin bootstrap. Never prints secrets."""
import argparse
import base64
import getpass
import json
import os
from pathlib import Path
import re
import secrets
import sys
from cloud.accounts import Accounts
from cloud.http_common import Error


def write_private(path, value):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        f.write(json.dumps(value, indent=2) if isinstance(value, dict) else value)
    if hasattr(os, 'geteuid') and os.geteuid()==0:
        os.chown(path, 10001, 10001)


def configure(directory, domain, count=3, proxy='caddy'):
    if not re.fullmatch(r'(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}', domain):
        raise ValueError('填写不含 https:// 或路径的完整域名')
    if not 1 <= count <= 3:
        raise ValueError('此试用版支持 1–3 个使用账号')
    if proxy not in ('caddy', 'existing'):
        raise ValueError('反向代理模式无效')
    directory = Path(directory).resolve()
    if directory.exists() and any(directory.iterdir()):
        raise ValueError('配置目录非空；不会覆盖密钥或现有数据。更新版本不需要重新初始化')
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    origin = 'https://'+domain
    workers = []
    common = dict(image='weiqiao-cloud:pilot', restart='unless-stopped', read_only=True,
        cap_drop=['ALL'], security_opt=['no-new-privileges:true'], tmpfs=['/tmp:rw,noexec,nosuid,size=128m'],
        pids_limit=256, logging=dict(driver='json-file', options={'max-size':'5m','max-file':'2'}),
        healthcheck=dict(test=['CMD','python','-c',"import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3)"], interval='30s', timeout='5s', retries=3))
    services, networks = {}, {'edge': {}}

    def data_dir(name):
        p = directory/name
        p.mkdir(mode=0o700)
        if hasattr(os, 'geteuid') and os.geteuid()==0:
            os.chown(p, 10001, 10001)
        return './'+name+':/data'

    for i in range(1, count+1):
        name = 'worker-'+str(i)
        config = dict(tenant=secrets.token_hex(16), gateway_key=secrets.token_urlsafe(32),
                      encryption_key=base64.urlsafe_b64encode(secrets.token_bytes(32)).decode(), origin=origin)
        write_private(directory/(name+'.json'), config)
        workers.append(dict(tenant=config['tenant'], gateway_key=config['gateway_key'], host=name))
        network = 'tenant-'+str(i)
        networks[network] = {}
        services[name] = dict(common, command=['python','-m','cloud.worker'], mem_limit='640m', cpus=.5,
            environment={'WQ_WORKER_CONFIG':'/run/secrets/worker.json'},
            volumes=[data_dir(name), './'+name+'.json:/run/secrets/worker.json:ro'], networks=[network])
    write_private(directory/'portal.json', dict(origin=origin, workers=workers))
    services['portal'] = dict(common, build=dict(context='../..', dockerfile='cloud/Dockerfile'),
        command=['python','-m','cloud.portal'], mem_limit='256m', cpus=.35,
        environment={'WQ_PORTAL_CONFIG':'/run/secrets/portal.json'},
        volumes=[data_dir('portal-data'), './portal.json:/run/secrets/portal.json:ro'], networks=list(networks))
    write_private(directory/'Caddyfile', domain+''' {
    encode zstd gzip
    header Strict-Transport-Security "max-age=31536000"
    request_body {
        max_size 10MB
    }
    reverse_proxy portal:8080 {
        header_up Host {host}
        header_up X-Real-IP {remote_host}
        header_up -X-Cloud-Key
        header_up -X-Tenant-ID
        transport http {
            response_header_timeout 40s
        }
    }
}
''')
    services['caddy'] = dict(image='caddy:2.11.9-alpine', restart='unless-stopped',
        ports=['80:80','443:443'], volumes=['./Caddyfile:/etc/caddy/Caddyfile:ro','caddy-data:/data','caddy-config:/config'],
        networks=['edge'], depends_on=['portal'], mem_limit='128m', cpus=.15,
        security_opt=['no-new-privileges:true'], cap_drop=['ALL'], cap_add=['NET_BIND_SERVICE'],
        logging=common['logging'])
    if proxy == 'existing':
        services['portal']['ports'] = ['127.0.0.1:18800:8080']
        services['caddy']['profiles'] = ['standalone-tls']
    write_private(directory/'compose.json', dict(name='weiqiao-cloud', services=services,
        networks=networks, volumes={'caddy-data':{}, 'caddy-config':{}}))
    return directory


def bootstrap():
    config = json.loads(Path(os.environ['WQ_PORTAL_CONFIG']).read_text())
    name = input('管理员用户名（3–32 位英文或数字）：').strip()
    secret = getpass.getpass('管理员密码（至少 12 字符，不显示）：')
    if secret != getpass.getpass('再次输入密码：'):
        raise ValueError('两次密码不一致')
    Accounts('/data/accounts.sqlite3', [w['tenant'] for w in config['workers']]).bootstrap(name, secret)
    print('管理员已创建。请登录网站，在账号管理页开通使用账号。')


def recover_admin():
    config = json.loads(Path(os.environ['WQ_PORTAL_CONFIG']).read_text())
    accounts = Accounts('/data/accounts.sqlite3', [w['tenant'] for w in config['workers']])
    from cloud.accounts import password, password_hash
    name = input('需要恢复的管理员用户名：').strip().lower()
    secret = password(getpass.getpass('新密码（至少 12 字符，不显示）：'))
    if secret != getpass.getpass('再次输入新密码：'):
        raise ValueError('两次密码不一致')
    salt = secrets.token_hex(16)
    hashed = password_hash(secret, salt)
    with accounts.tx() as c:
        user = c.execute("SELECT id FROM users WHERE role='admin' AND username=?", (name,)).fetchone()
        if not user:
            raise ValueError('指定的管理员不存在；没有修改任何账号')
        c.execute('UPDATE users SET salt=?,password=? WHERE id=?', (salt, hashed, user['id']))
        c.execute('DELETE FROM sessions WHERE user_id=?', (user['id'],))
        accounts.audit(c, 'server-operator', 'recover_admin', user['id'])
    print('管理员密码已恢复，原管理登录已失效。')


def main():
    parser = argparse.ArgumentParser(description='微桥云端准备工具')
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('configure')
    p.add_argument('--domain', required=True)
    p.add_argument('--slots', type=int, default=3)
    p.add_argument('--directory', default='cloud/runtime')
    p.add_argument('--proxy', choices=('caddy','existing'), default='caddy')
    sub.add_parser('bootstrap')
    sub.add_parser('recover-admin')
    args = parser.parse_args()
    try:
        if args.command == 'configure':
            directory = configure(args.directory, args.domain, args.slots, args.proxy)
            print('云端配置已生成：'+str(directory))
            print('密钥未显示。接下来构建容器并初始化管理员，详见 cloud/README.md。')
        elif args.command == 'bootstrap':
            bootstrap()
        else:
            recover_admin()
    except (Error, ValueError) as error:
        parser.exit(1, (error.message if isinstance(error, Error) else str(error))+'\n')


if __name__ == '__main__':
    main()
