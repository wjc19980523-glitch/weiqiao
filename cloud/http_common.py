"""Bounded HTTP framing; no request URLs, credentials or content in logs."""
import http.client
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MAX_BODY = 10 * 1024 * 1024
MAX_RESPONSE = 12 * 1024 * 1024


class Error(Exception):
    def __init__(self, status, message):
        self.status, self.message = status, message


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate JSON key')
        result[key] = value
    return result


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, limit=32):
        self.slots = threading.BoundedSemaphore(limit)
        super().__init__(address, handler)

    def process_request(self, request, address):
        if not self.slots.acquire(False):
            request.close()
            return
        try:
            super().process_request(request, address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()


class Handler(BaseHTTPRequestHandler):
    server_version = 'Weiqiao'

    def log_message(self, *_):
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(20)

    def body(self, limit=65536):
        lengths = self.headers.get_all('Content-Length', [])
        if self.headers.get('Transfer-Encoding') or len(lengths) != 1 or not lengths[0].isdigit():
            raise Error(400, '请求长度无效')
        size = int(lengths[0])
        if not 0 <= size <= limit:
            raise Error(413, '请求过大')
        self.body_read = True
        raw = self.rfile.read(size)
        if len(raw) != size:
            raise Error(400, '请求不完整')
        return raw

    def json_body(self):
        if self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
            raise Error(400, '需要 JSON 请求')
        try:
            data = json.loads(self.body(), object_pairs_hook=unique)
            if not isinstance(data, dict):
                raise ValueError()
            return data
        except (ValueError, UnicodeError):
            raise Error(400, 'JSON 无效') from None

    def reply(self, status, data, mime='application/json; charset=utf-8', extra=()):
        # Drain small framed rejected POSTs so Windows does not reset the socket
        # before the browser receives its 401/403. Never parse rejected content.
        if self.command == 'POST' and not getattr(self, 'body_read', False):
            lengths = self.headers.get_all('Content-Length', [])
            if len(lengths)==1 and lengths[0].isdigit() and int(lengths[0])<=65536 and not self.headers.get('Transfer-Encoding'):
                try:
                    self.connection.settimeout(2)
                    self.rfile.read(int(lengths[0]))
                except OSError:
                    pass
            self.body_read = True
        raw = data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False).encode('utf-8')
        self.close_connection = True
        self.send_response(status)
        for name, value in [('Content-Type', mime), ('Content-Length', str(len(raw))),
                            ('Cache-Control', 'no-store'), ('X-Content-Type-Options', 'nosniff'),
                            ('X-Frame-Options', 'DENY'), ('Referrer-Policy', 'no-referrer'),
                            ('Content-Security-Policy', "default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:; media-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"),
                            ('Connection', 'close'), *extra]:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(raw)


def request(host, port, method, path, body=None, headers=None, timeout=30):
    connection = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        connection.request(method, path, body, headers or {})
        response = connection.getresponse()
        payload = response.read(MAX_RESPONSE + 1)
        if len(payload) > MAX_RESPONSE:
            raise OSError('Upstream response too large')
        return response.status, payload, response.getheader('Content-Type', 'application/json')
    except http.client.HTTPException as error:
        raise OSError('Upstream HTTP failure') from error
    finally:
        connection.close()
