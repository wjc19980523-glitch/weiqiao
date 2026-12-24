"""One tenant's existing console, only reachable through its private gateway."""
import hmac
import json
import os
from pathlib import Path
import signal
import threading


def main():
    config = json.loads(Path(os.environ['WQ_WORKER_CONFIG']).read_text())
    os.environ['WQ_TENANT_ID'] = config['tenant']
    key = config['gateway_key']
    origin = config['origin']
    data = Path('/data')
    import app
    import callback_runtime
    import connection_setup
    from integrations import Invalid

    class FixedReceiver:
        def __init__(self, *_args):
            self.gateway = True
            self.url = origin

        def recover(self, url):
            return url == origin + '/api/connection/result'

        def start_receiver(self):
            self.gateway = True

        def snapshot(self):
            return dict(running=True, url=origin, callback_url=origin+'/api/connection/result',
                        needs_restart=False, detail='固定 HTTPS 回传入口；完成 Grok 验证后才表示双向连通')

        def callback_history(self):
            return []

        def start(self, _):
            return self.snapshot()

        def stop(self):
            self.gateway = None

    class CloudSetup(connection_setup.ConnectionSetup):
        def bot_prepare(self, d):
            self.confirmed(d, ('callback_url',))
            if d.get('callback_url') not in (None, '', origin+'/api/connection/result'):
                raise Invalid('云端回传地址由管理员的部署域名统一配置')
            return super().bot_prepare(dict(confirmed=True, callback_url=origin+'/api/connection/result'))

    class CloudHandler(app.Handler):
        def guard(self):
            values = self.headers.get_all('X-Cloud-Key', [])
            if len(values) != 1 or not hmac.compare_digest(values[0], key):
                raise PermissionError('入口鉴权失败')
            super().guard()

        def session(self):
            return dict(token='cloud', csrf=key, expires=0)

        def read_body(self):
            data = super().read_body()
            if self.path == '/api/connection/config' and data.get('callback_url') not in (None, '', origin+'/api/connection/result'):
                raise Invalid('云端回传地址由管理员统一配置')
            return data

        def post(self, path):
            if path in ('/api/setup', '/api/login', '/api/logout'):
                return self.reply(404, dict(error='账号由云端管理'))
            return super().post(path)

    app.Handler = CloudHandler
    # Only within an isolated worker: avoid a TIME_WAIT delay after lease stop.
    # This still cannot bind over a live listener and does not change desktop mode.
    app.ConsoleServer.allow_reuse_address = True
    callback_runtime.CallbackRuntime = FixedReceiver
    connection_setup.ConnectionSetup = CloudSetup
    # Set only the trusted deployment callback before bridge recovery. No DNS
    # request or Bot trigger is needed on restart. Changing it invalidates proofs.
    from db import Store
    fresh = not (data/'console.sqlite3').exists()
    store = Store(data/'console.sqlite3')
    with store.tx() as c:
        c.execute('UPDATE connection_profile SET callback_url=? WHERE id=1', (origin+'/api/connection/result',))
        if fresh:
            c.execute("UPDATE connection_profile SET name='Grok Bot' WHERE id=1")
    # Starting the daemon reuses this tenant's own profile, never requests a QR
    # code or switches accounts. Container restart must not need a browser click.
    import shutil
    import subprocess
    from native_runtime import EXE, PORT, lifecycle

    wx_proc = {'p': None}
    wx_lock = threading.Lock()

    def _clean_stale_admissions():
        accounts_dir = data / 'agent-wechat' / 'accounts'
        if not accounts_dir.is_dir():
            return
        for stale in accounts_dir.glob('*/agent/.sqlite-admission-*'):
            if stale.is_dir():
                shutil.rmtree(stale, ignore_errors=True)

    def _start_managed_wx():
        with wx_lock:
            token_file = data / 'agent-wechat' / 'api-token'
            if not token_file.is_file() or not EXE.is_file():
                lifecycle('start', data)
                return
            proc = wx_proc['p']
            if proc is not None and proc.poll() is None:
                return
            _clean_stale_admissions()
            config = data / 'agent-wechat-server.toml'
            if not config.exists():
                config.write_text('schemaVersion = 1\n', encoding='utf-8')
            daemon_dir = data / 'agent-wechat' / 'daemon'
            daemon_dir.mkdir(parents=True, exist_ok=True)
            cmd = [
                str(EXE), 'serve',
                '--data-dir', str(data / 'agent-wechat'),
                '--listen', f'127.0.0.1:{PORT}',
                '--token-file', str(token_file),
                '--server-config', str(config),
            ]
            env = {k: v for k, v in os.environ.items() if not k.startswith('AGENT_WECHAT_')}
            env['XDG_CONFIG_HOME'] = str(data / 'agent-wechat-config')
            env['XDG_DATA_HOME'] = str(data / 'agent-wechat-xdg')
            log_fh = (daemon_dir / 'daemon.log').open('ab')
            try:
                wx_proc['p'] = subprocess.Popen(
                    cmd,
                    cwd=EXE.parent.parent.parent,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=log_fh,
                    stderr=log_fh,
                )
            finally:
                log_fh.close()

    try:
        _start_managed_wx()
    except Exception:
        print('WeChat runtime unavailable; connection page will report its state.', flush=True)
    server = app.ConsoleServer(18765, data)
    server.wechat.check()
    server.setup.path.write_text(json.dumps(dict(fixed_callback=origin+'/api/connection/result')))

    def native_watch():
        while not server.halt.wait(10):
            try:
                server.wechat.adapter.health()
                if server.wechat.profile().get('state') != 'online':
                    server.wechat.check()
            except Exception:
                proc = wx_proc['p']
                if proc is not None and proc.poll() is None:
                    continue
                try:
                    _start_managed_wx()
                except Exception:
                    pass  # Existing snapshot shows disconnected; no login attempt.
    threading.Thread(target=native_watch, daemon=True).start()
    threads = [threading.Thread(target=getattr(server, name), daemon=True) for name in
               ('worker', 'wechat_worker', 'reminder_worker', 'media_worker')]
    for thread in threads:
        thread.start()

    def stop(*_):
        server.halt.set()
        threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        server.serve_forever(poll_interval=.2)
    finally:
        server.halt.set()
        proc = wx_proc['p']
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        server.server_close()


if __name__ == '__main__':
    main()
