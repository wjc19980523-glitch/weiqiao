"""Private tenant gateway. A short portal lease controls the whole runtime."""
import hmac
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from cloud.http_common import Error, Handler, Server, MAX_BODY, request

LEASE_SECONDS = 30


class Runtime:
    def __init__(self, config):
        self.config = config
        self.lock = threading.RLock()
        self.process = None
        self.enabled = False
        self.until = 0
        self.next_start = 0

    def stop(self):
        self.enabled = False
        self.until = 0
        process, self.process = self.process, None
        if process and process.poll() is None:
            # No extra sends during a long graceful shutdown. The DB's existing
            # recovery logic marks ambiguous work instead of blindly replaying it.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait(timeout=5)
        # The native daemon may detach into its own session. Only this container's
        # exact pinned executable is eligible; no host PID namespace is mounted.
        expected = str(Path('/app/tools/agent-wechat-2.5.0/wx'))
        for item in Path('/proc').iterdir():
            if not item.name.isdigit():
                continue
            try:
                if os.readlink(item/'exe') == expected:
                    os.kill(int(item.name), signal.SIGKILL)
            except (OSError, ProcessLookupError):
                pass

    def control(self, enabled):
        with self.lock:
            if not enabled:
                self.stop()
            else:
                self.enabled = True
                self.until = time.monotonic() + LEASE_SECONDS
                if (not self.process or self.process.poll() is not None) and time.monotonic() >= self.next_start:
                    self.next_start = time.monotonic() + 5
                    self.process = subprocess.Popen([sys.executable, '-m', 'cloud.runtime'],
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=sys.stderr,
                        start_new_session=True)
            return self.status()

    def status(self):
        return dict(enabled=self.enabled, running=bool(self.enabled and self.process and self.process.poll() is None))

    def watch(self):
        while True:
            time.sleep(1)
            with self.lock:
                if self.enabled and time.monotonic() >= self.until:
                    self.stop()


class WorkerHandler(Handler):
    def do_GET(self):
        self.handle_route(False)

    def do_POST(self):
        self.handle_route(True)

    def handle_route(self, write):
        try:
            runtime = self.server.runtime
            if not write and self.path == '/healthz':
                return self.reply(200, dict(ok=True))
            keys = self.headers.get_all('X-Cloud-Key', [])
            if len(keys) != 1 or not hmac.compare_digest(keys[0], runtime.config['gateway_key']):
                raise Error(403, '入口鉴权失败')
            if self.path == '/control' and write:
                data = self.json_body()
                if set(data) != {'enabled'} or type(data['enabled']) is not bool:
                    raise Error(400, '控制参数无效')
                return self.reply(200, runtime.control(data['enabled']))
            if not runtime.status()['running'] or time.monotonic() >= runtime.until:
                raise Error(503, '账号已停用或服务正在启动')
            if not self.path.startswith('/') or self.path.startswith('//'):
                raise Error(400, '地址无效')
            headers = {'X-Cloud-Key': keys[0], 'X-CSRF-Token': keys[0]}
            for name in ('Content-Type', 'Authorization', 'X-Media-Kind', 'Idempotency-Key'):
                if self.headers.get(name):
                    headers[name] = self.headers[name]
            payload = self.body(MAX_BODY) if write else None
            code, body, mime = request('127.0.0.1', 18765, self.command, self.path, payload, headers)
            self.reply(code, body, mime)
        except Error as error:
            self.reply(error.status, dict(error=error.message))
        except (OSError, ValueError):
            self.reply(503, dict(error='账号服务正在启动或恢复，请稍后刷新'))


def main():
    os.umask(0o077)
    config = json.loads(Path(os.environ['WQ_WORKER_CONFIG']).read_text())
    runtime = Runtime(config)
    server = Server(('0.0.0.0', 8080), WorkerHandler, limit=16)
    server.runtime = runtime
    threading.Thread(target=runtime.watch, daemon=True).start()

    def stop(*_):
        with runtime.lock:
            runtime.stop()
        threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        server.serve_forever(poll_interval=.2)
    finally:
        with runtime.lock:
            runtime.stop()
        server.server_close()


if __name__ == '__main__':
    main()
