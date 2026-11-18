"""Explicitly isolated browser QA. No actual protocol service or Bot calls."""
import secrets
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app import ConsoleServer, Handler
from test_wechat import FakeProtocol

original_reply = Handler.reply


def fixture_reply(self, code, payload, cookie=None, content_type='application/json; charset=utf-8'):
    if isinstance(payload, bytes) and content_type.startswith('text/html'):
        payload = payload.replace(b'<body>', '<body><div class="notice">隔离浏览器测试：所有微信状态、群及发送回执均为测试桩，不是真实微信。</div>'.encode())
    return original_reply(self, code, payload, cookie, content_type)


Handler.reply = fixture_reply
directory = ROOT / '.test-artifacts' / ('wechat-browser-' + secrets.token_hex(6))
server = ConsoleServer(18766, directory)
server.wechat.adapter = FakeProtocol()
server.wechat.configure({'expected_group': 'AI机器人测试群'})
server.wechat.check()
worker = threading.Thread(target=server.wechat_worker, daemon=True)
worker.start()
print('Offline browser fixture at http://127.0.0.1:18766/#accounts', flush=True)
try:
    server.serve_forever()
except KeyboardInterrupt:
    pass
finally:
    server.halt.set()
    worker.join(timeout=5)
    server.server_close()
