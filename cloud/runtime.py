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
    from native_runtime import lifecycle
    try:
        lifecycle('start', data)
    except Exception:
        print('WeChat runtime unavailable; connection page will report its state.', flush=True)
    server = app.ConsoleServer(18765, data)
    server.wechat.check()
    server.setup.path.write_text(json.dumps(dict(fixed_callback=origin+'/api/connection/result')))

    def native_watch():
        while not server.halt.wait(30):
            try:
                server.wechat.adapter.health()
            except Exception:
                try:
                    server.wechat.start_service()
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
        server.server_close()


if __name__ == '__main__':
    main()
