"""Public portal. The session selects a fixed worker; clients never select an upstream."""
import hmac
import json
import os
from pathlib import Path
import re
import signal
import threading
import time
from http.cookies import SimpleCookie
from urllib.parse import urlsplit
from cloud.accounts import Accounts
from cloud.http_common import Error, Handler, Server, MAX_BODY, request

ROOT = Path(__file__).resolve().parent
COOKIE = '__Host-weiqiao'
CALLBACK = re.compile(r'/api/(?:connection/result|relay/publish|bridge/(?:result|tools/[0-9a-f-]{36}|media/[0-9a-f-]{36}/[0-3]|output/[0-9a-f-]{36}/[0-3]))')
TOKEN = re.compile(r'(?i:Bearer) +([0-9a-f]{32})_([A-Za-z0-9_-]{43})')
STATIC = {'/': ('index.html', 'text/html'), '/app.js': ('app.js', 'text/javascript'),
          '/connections.js': ('connections.js', 'text/javascript'), '/wechat.js': ('wechat.js', 'text/javascript'),
          '/style.css': ('style.css', 'text/css'), '/workspace.js': ('workspace.js', 'text/javascript'),
          '/workspace.css': ('workspace.css', 'text/css'), '/media.js': ('media.js', 'text/javascript'),
          '/groups.js': ('groups.js', 'text/javascript'), '/core.js': ('core.js', 'text/javascript'),
          '/setup.js': ('setup.js', 'text/javascript'), '/personal.js': ('personal.js', 'text/javascript'),
          '/memory.js': ('memory.js', 'text/javascript')}


class Portal:
    def __init__(self, config, path):
        self.config = config
        self.origin = config['origin']
        parsed = urlsplit(self.origin)
        if parsed.scheme != 'https' or not parsed.hostname or parsed.path or parsed.query or parsed.fragment or parsed.username or parsed.port:
            raise ValueError('A canonical HTTPS origin without a port or path is required')
        self.host = parsed.netloc
        self.workers = {w['tenant']: w for w in config['workers']}
        if not 1 <= len(self.workers) <= 3 or len(self.workers) != len(config['workers']):
            raise ValueError('The pilot supports 1 to 3 distinct worker slots')
        for tenant, worker in self.workers.items():
            if not re.fullmatch('[0-9a-f]{32}', tenant) or not re.fullmatch('[A-Za-z0-9_-]{43}', worker['gateway_key']):
                raise ValueError('Invalid worker identity or credential')
        self.accounts = Accounts(path, list(self.workers))
        self.status = {}
        self.locks = {t: threading.Lock() for t in self.workers}
        self.proxy_slots = {t: threading.BoundedSemaphore(8) for t in self.workers}
        self.body_slots = threading.BoundedSemaphore(8)
        self.halt = threading.Event()

    def control(self, tenant):
        worker = self.workers[tenant]
        with self.locks[tenant]:
            # Re-read under the same lock used by heartbeat: a stale heartbeat
            # must never re-enable a just-disabled account.
            enabled = self.accounts.active(tenant)
            try:
                code, raw, _ = request(worker['host'], worker.get('port', 8080), 'POST', '/control',
                    json.dumps(dict(enabled=enabled)).encode(),
                    {'X-Cloud-Key': worker['gateway_key'], 'Content-Type': 'application/json'}, timeout=3)
                if code != 200:
                    raise ValueError()
                result = json.loads(raw)
                self.status[tenant] = dict(reachable=True, running=bool(result['running']), time=time.time())
            except (OSError, ValueError, KeyError):
                self.status[tenant] = dict(reachable=False, running=False, time=time.time())
        return self.status[tenant]

    def maintain(self):
        while not self.halt.is_set():
            for tenant in self.workers:
                if self.halt.is_set():
                    break
                self.control(tenant)
            self.halt.wait(5)

    def forward(self, tenant, method, path, payload, headers):
        if not self.accounts.active(tenant):
            raise Error(403, '账号未启用或需要先修改密码')
        if not self.proxy_slots[tenant].acquire(timeout=8):
            raise Error(429, '当前账号请求过多，请稍后重试')
        try:
            worker = self.workers[tenant]
            headers = dict(headers, **{'X-Cloud-Key': worker['gateway_key']})
            return request(worker['host'], worker.get('port', 8080), method, path, payload, headers)
        except OSError:
            raise Error(503, '账号服务暂时不可用，正在恢复；请稍后刷新') from None
        finally:
            self.proxy_slots[tenant].release()


class PortalHandler(Handler):
    def do_GET(self):
        self.dispatch(False)

    def do_POST(self):
        self.dispatch(True)

    def cookie(self, token, clear=False):
        return [('Set-Cookie', f'{COOKIE}={token}; Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age={0 if clear else 43200}')]

    def session(self):
        cookie = SimpleCookie()
        self.session_token = ''
        try:
            values = self.headers.get_all('Cookie', [])
            if len(values) > 1:
                return None
            raw = values[0] if values else ''
            if len(raw)>4096:
                return None
            cookie.load(raw)
            if COOKIE in cookie:
                self.session_token = cookie[COOKIE].value
        except Exception:
            return None
        return self.server.portal.accounts.session(self.session_token)

    def require_user(self, write=False, admin=False, allow_change=False):
        user = self.session()
        if not user:
            raise Error(401, '请先登录微桥')
        if write:
            values = self.headers.get_all('X-CSRF-Token', [])
            if len(values) != 1 or not hmac.compare_digest(values[0], user['csrf']):
                raise Error(403, '请刷新页面后重试')
        if admin and user['role'] != 'admin':
            raise Error(403, '仅管理员可以操作')
        if user['must_change'] and not allow_change:
            raise Error(403, '请先修改初始密码')
        return user

    def proxy_response(self, tenant, write, headers, limit):
        # Acquire before reading media bodies, not after buffering them. Keep
        # total in-flight buffers bounded under the portal's memory limit.
        portal = self.server.portal
        if not portal.body_slots.acquire(timeout=8):
            raise Error(429, '平台正在处理附件，请稍后重试')
        try:
            payload = self.body(limit) if write else None
            code, raw, mime = portal.forward(tenant, self.command, self.path, payload, headers)
            return self.reply(code, raw, mime)
        finally:
            portal.body_slots.release()

    def dispatch(self, write):
        try:
            portal = self.server.portal
            if not write and self.path == '/healthz':
                return self.reply(200, dict(ok=True))
            if self.headers.get_all('Host', []) != [portal.host]:
                raise Error(403, '访问域名无效')
            if len(self.path)>4096 or not self.path.startswith('/') or self.path.startswith('//') or '\\' in self.path:
                raise Error(400, '请求地址无效')
            if self.raw_requestline.split(b' ')[1] != self.path.encode('ascii'):
                raise Error(400, '请求地址无效')
            path = urlsplit(self.path).path
            # Cookie-free public callback allowlist. All tokens are also verified
            # against their actual task by the selected worker.
            if CALLBACK.fullmatch(self.path):
                values = self.headers.get_all('Authorization', [])
                match = TOKEN.fullmatch(values[0]) if len(values)==1 else None
                if not match or match[1] not in portal.workers:
                    raise Error(401, '回传凭据无效')
                if not write and '/bridge/media/' not in path:
                    raise Error(405, '请求方法无效')
                if write and '/bridge/media/' in path:
                    raise Error(405, '请求方法无效')
                limit = MAX_BODY if '/bridge/output/' in path else 524288 if path=='/api/bridge/result' else 65536
                headers = {name:self.headers[name] for name in ('Content-Type','Authorization','X-Media-Kind','Idempotency-Key') if self.headers.get(name)}
                return self.proxy_response(match[1], write, headers, limit)
            # Never accept externally supplied routing/authentication hints.
            if self.headers.get('Origin') not in (None, portal.origin) or self.headers.get('Sec-Fetch-Site') == 'cross-site':
                raise Error(403, '拒绝跨站请求')
            if write and self.headers.get('Origin') != portal.origin:
                raise Error(403, '请求来源无效，请从平台页面操作')
            if path in ('/api/setup', '/api/login') or path.startswith('/control') or path.startswith('/internal'):
                raise Error(404, '接口不存在')
            if not write and path in ('/cloud/login', '/cloud/admin', '/cloud/account', '/cloud/style.css', '/cloud/ui.js'):
                name = {'/cloud/style.css':'style.css', '/cloud/ui.js':'ui.js'}.get(path, 'index.html')
                mime = {'style.css':'text/css', 'ui.js':'text/javascript', 'index.html':'text/html'}[name]
                return self.reply(200, (ROOT/'static'/name).read_bytes(), mime+'; charset=utf-8')
            if not write and path in ('/api/status', '/cloud/api/me'):
                user = self.session()
                result = dict(setup_required=False, authenticated=bool(user), csrf=user['csrf'] if user else None,
                              backend_version='cloud-pilot-1')
                if user:
                    result.update(username=user['username'], role=user['role'], must_change=bool(user['must_change']))
                return self.reply(200, result)
            if path == '/cloud/api/login' and write:
                d = self.json_body()
                # Only Caddy is attached to the public network. It overwrites this
                # header; direct portal port publication is deliberately absent.
                ip = self.headers.get('X-Real-IP', self.client_address[0])[:128]
                token, csrf = portal.accounts.login(d.get('username'), d.get('password'), ip)
                return self.reply(200, dict(ok=True, csrf=csrf), extra=self.cookie(token))
            if path in ('/api/logout', '/cloud/api/logout') and write:
                self.require_user(True, allow_change=True)
                portal.accounts.logout(self.session_token)
                return self.reply(200, dict(ok=True), extra=self.cookie('', clear=True))
            if path == '/cloud/api/password' and write:
                user = self.require_user(True, allow_change=True)
                d = self.json_body()
                token, csrf = portal.accounts.change_password(user['id'], d.get('old'), d.get('new'))
                if user['slot']:
                    portal.control(user['slot'])
                return self.reply(200, dict(ok=True, csrf=csrf), extra=self.cookie(token))
            if path == '/cloud/api/users':
                user = self.require_user(write, admin=True)
                if write:
                    d = self.json_body()
                    identity = portal.accounts.create(user['id'], d.get('username'), d.get('password'))
                    return self.reply(201, dict(ok=True, id=identity))
                users = portal.accounts.members()
                for member in users:
                    member['runtime'] = portal.status.get(member.pop('slot'), dict(reachable=False, running=False))
                return self.reply(200, dict(users=users, capacity=len(portal.workers)))
            match = re.fullmatch(r'/cloud/api/users/([a-f0-9]{32})/(enabled|password)', path)
            if match and write:
                user = self.require_user(True, admin=True)
                d = self.json_body()
                if match[2] == 'enabled':
                    tenant = portal.accounts.set_enabled(user['id'], match[1], d.get('enabled'))
                else:
                    portal.accounts.reset(user['id'], match[1], d.get('password'))
                    tenant = next(u['slot'] for u in portal.accounts.members() if u['id']==match[1])
                state = portal.control(tenant)
                return self.reply(200, dict(ok=True, worker_acknowledged=state['reachable'],
                    detail='账号状态已保存' if state['reachable'] else '账号状态已保存；后台连接异常，原服务最迟在 30 秒租约到期后停止'))
            if path.startswith('/cloud/'):
                raise Error(404, '接口不存在')
            user = self.session()
            if not write and path=='/':
                target = '/cloud/login' if not user else '/cloud/admin' if user['role']=='admin' else '/cloud/account' if user['must_change'] else ''
                if target:
                    return self.reply(302, b'', extra=[('Location', target)])
            user = self.require_user(write)
            if user['role'] != 'member' or not user['slot']:
                raise Error(403, '管理账号仅用于开户，请创建独立的使用账号连接微信')
            if path not in STATIC and not path.startswith('/api/'):
                raise Error(404, '接口不存在')
            if not write and path in STATIC:
                if not portal.accounts.active(user['slot']):
                    raise Error(403, '账号未启用或需要先修改密码')
                file, mime = STATIC[path]
                return self.reply(200, (ROOT.parent/'static'/file).read_bytes(), mime+'; charset=utf-8')
            # Public callbacks must take the token route above, never a browser
            # session route with an attacker-chosen workspace or tenant header.
            if any(path.startswith(p) for p in ('/api/relay/publish', '/api/bridge/tools/', '/api/bridge/output/', '/api/bridge/media/', '/api/bridge/media-authorize/')):
                raise Error(404, '接口不存在')
            headers = {name:self.headers[name] for name in ('Content-Type','X-Media-Kind') if self.headers.get(name)}
            self.proxy_response(user['slot'], write, headers, MAX_BODY)
        except Error as error:
            self.reply(error.status, dict(error=error.message))
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        except Exception:
            self.reply(500, dict(error='服务处理失败，请稍后重试或联系管理员'))


def main():
    os.umask(0o077)
    config = json.loads(Path(os.environ['WQ_PORTAL_CONFIG']).read_text())
    portal = Portal(config, '/data/accounts.sqlite3')
    server = Server(('0.0.0.0', 8080), PortalHandler, limit=64)
    server.portal = portal
    threading.Thread(target=portal.maintain, daemon=True).start()

    def stop(*_):
        portal.halt.set()
        threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        server.serve_forever(poll_interval=.2)
    finally:
        portal.halt.set()
        server.server_close()


if __name__ == '__main__':
    main()
