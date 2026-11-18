"""Private HTTP gateway for the documented reference protocol API.

Independently implemented. The protocol binary is not included or inspected.
Only the gateway port is published, on host loopback. No login on startup.
"""
import hmac
import http.client
import json
import os
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlencode

ROUTES = {
    '/Login/LoginGetQR': set(), '/Login/LoginCheckQR': {'uuid'},
    '/User/GetContractProfile': {'wxid'}, '/Login/HeartBeat': {'wxid'},
    '/Friend/GetContractList': set(), '/Friend/GetContractDetail': set(),
    '/Msg/Sync': set(), '/Msg/SendTxt': set(),
}
MAX_BODY = 2 * 1024 * 1024


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, data):
        raw = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(raw)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(raw)

    def authorized(self):
        token = self.server.token
        return len(token) >= 32 and not self.headers.get('Origin') and hmac.compare_digest(
            self.headers.get('Authorization', '').encode(), ('Bearer ' + token).encode())

    def do_GET(self):
        if not self.authorized():
            return self.reply(403, {'error': 'unauthorized'})
        if self.path != '/health':
            return self.reply(404, {'error': 'unknown_route'})
        try:
            with socket.create_connection((self.server.upstream, self.server.upstream_port), timeout=2):
                ready = True
        except OSError:
            ready = False
        self.reply(200, {'gateway': 'wechat-local-console/1', 'protocol_reachable': ready,
                         'login_verified': False})

    def do_POST(self):
        self.connection.settimeout(25)
        if not self.authorized():
            return self.reply(403, {'error': 'unauthorized'})
        if self.path != '/call':
            return self.reply(404, {'error': 'unknown_route'})
        try:
            if self.headers.get('Transfer-Encoding') or self.headers.get('Content-Type') != 'application/json':
                raise ValueError()
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= 65536:
                raise ValueError()
            req = json.loads(self.rfile.read(size))
            if not isinstance(req, dict) or set(req) != {'path', 'query', 'body'}:
                raise ValueError()
            path, query, body = req['path'], req['query'], req['body']
            if not isinstance(path, str) or path not in ROUTES or not isinstance(query, dict) or not isinstance(body, dict):
                raise ValueError()
            if set(query) != ROUTES[path] or any(not isinstance(v, str) or not 0 < len(v) <= 200 for v in query.values()):
                raise ValueError()
        except (ValueError, TypeError, UnicodeError):
            return self.reply(400, {'error': 'invalid_request'})
        conn = http.client.HTTPConnection(self.server.upstream, self.server.upstream_port, timeout=20)
        try:
            target = '/api' + path + ('?' + urlencode(query) if query else '')
            conn.request('POST', target, json.dumps(body).encode(), {'Content-Type': 'application/json'})
            resp = conn.getresponse()
            raw = resp.read(MAX_BODY + 1)
            if resp.status != 200 or len(raw) > MAX_BODY:
                return self.reply(502, {'error': 'protocol_http_error', 'status': resp.status})
            value = json.loads(raw)
            if not isinstance(value, dict):
                raise ValueError()
            self.reply(200, value)
        except (OSError, ValueError, http.client.HTTPException):
            self.reply(502, {'error': 'protocol_unavailable'})
        finally:
            conn.close()


def make_server(address, token, upstream='protocol', upstream_port=9000):
    server = ThreadingHTTPServer(address, Handler)
    server.daemon_threads = True
    server.token = token
    server.upstream = upstream
    server.upstream_port = upstream_port
    return server


if __name__ == '__main__':
    token = os.environ.get('WECHAT_GATEWAY_TOKEN', '')
    if len(token) < 32:
        raise SystemExit('Gateway credential missing')
    make_server(('0.0.0.0', 8080), token).serve_forever()
