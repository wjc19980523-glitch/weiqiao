"""A separate, loopback-only result receiver. Never proxy the management UI."""
import argparse
import http.client
import json
import re
import threading
from callback_auth import bearer_token
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PATHS = {'/api/connection/result', '/api/bridge/result'}
MAX_RESULT_BYTES=524288
MAX_MEDIA_BYTES=10*1024*1024
MEDIA_INPUT=re.compile(r'/api/bridge/media/([0-9a-f-]{36})/([0-3])')
MEDIA_OUTPUT=re.compile(r'/api/bridge/output/([0-9a-f-]{36})/([0-3])')
TOOLS=re.compile(r'/api/bridge/tools/([0-9a-f-]{36})')
MEDIA_TYPES={'image/png','image/jpeg','audio/wav','audio/mpeg'}


class CallbackServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, port=18769, upstream_port=18765, *, on_result=None):
        self.upstream_port = upstream_port
        self.on_result = on_result
        self.slots = threading.BoundedSemaphore(12)
        super().__init__(('127.0.0.1', port), CallbackHandler)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            request.close()
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


class CallbackHandler(BaseHTTPRequestHandler):
    server_version = 'LocalResultReceiver/1'

    def log_message(self, *_args):
        pass

    def reply(self, code, payload, mime='application/json'):
        route=self.path if self.command=='POST' and self.path in PATHS else 'media' if self.command in ('GET','POST') and (MEDIA_INPUT.fullmatch(self.path) or MEDIA_OUTPUT.fullmatch(self.path)) else ''
        if route and self.server.on_result:
            reason=getattr(self,'auth_reason','') or {200:'accepted',400:'invalid_result',401:'authorization_missing_or_malformed',403:'credential_rejected',409:'result_conflict',502:'receiver_unavailable'}.get(code,'rejected')
            try:self.server.on_result(route,code,reason)
            except Exception:pass  # Diagnostics must not change the callback receipt.
        # Drain a small, well-framed rejected POST before closing. On Windows an
        # unread request body can reset the socket before the error reaches caller.
        if self.command == 'POST' and not getattr(self, 'body_read', False):
            values=self.headers.get_all('Content-Length',[])
            if len(values)==1 and values[0].isdigit() and int(values[0])<=MAX_RESULT_BYTES and not self.headers.get('Transfer-Encoding'):
                self.rfile.read(int(values[0]))
            self.body_read=True
        body = payload if isinstance(payload,bytes) else json.dumps(payload).encode()
        self.send_response(code)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy','no-referrer')
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(body)

    def authorization(self):
        values=self.headers.get_all('Authorization',[])
        token=bearer_token(values[0]) if len(values)==1 else ''
        if token:return 'Bearer '+token
        self.auth_reason=('authorization_missing' if not values else 'authorization_multiple' if len(values)>1
                          else 'authorization_placeholder' if 'callback_token' in values[0].lower() else 'authorization_malformed')
        return ''

    def unauthorized(self):
        return self.reply(401,{'error':'unauthorized','reason':self.auth_reason,
            'hint':'Use this task result_contract.headers.Authorization exactly; do not send a literal callback_token or a Webhook key.'})

    def do_GET(self):
        self.connection.settimeout(10)
        match=MEDIA_INPUT.fullmatch(self.path)
        if not match or self.raw_requestline.split(b' ')[1]!=self.path.encode('ascii'):return self.reply(404,{'error':'not_found'})
        auth=self.authorization()
        if not auth:return self.unauthorized()
        upstream=http.client.HTTPConnection('127.0.0.1',self.server.upstream_port,timeout=10)
        try:
            upstream.request('GET',self.path,headers={'Authorization':auth});response=upstream.getresponse()
            data=response.read(MAX_MEDIA_BYTES+1);mime=response.getheader('Content-Type','')
            if response.status!=200:return self.reply(response.status if response.status in (400,403) else 502,{'error':'media_unavailable'})
            if len(data)>MAX_MEDIA_BYTES or mime not in MEDIA_TYPES:raise ValueError()
            return self.reply(200,data,mime)
        except (ValueError,OSError,http.client.HTTPException):return self.reply(502,{'error':'media_unavailable'})
        finally:upstream.close()

    def denied(self):self.reply(404,{'error':'not_found'})
    do_HEAD = do_OPTIONS = do_PUT = do_DELETE = do_PATCH = denied

    def media_upload(self,match):
        auth=self.authorization();lengths=self.headers.get_all('Content-Length',[])
        if not auth:return self.unauthorized()
        mime=self.headers.get('Content-Type','').split(';')[0];kind=self.headers.get('X-Media-Kind','')
        if (self.headers.get('Transfer-Encoding') or len(lengths)!=1 or not lengths[0].isdigit() or not 0<int(lengths[0])<=MAX_MEDIA_BYTES
                or mime not in MEDIA_TYPES or kind not in ('image','voice')):return self.reply(400,{'error':'invalid_media'})
        upstream=http.client.HTTPConnection('127.0.0.1',self.server.upstream_port,timeout=10)
        try:
            # Authorize against the live task before buffering any attachment bytes.
            upstream.request('GET','/api/bridge/media-authorize/'+match[1],headers={'Authorization':auth})
            response=upstream.getresponse();response.read(4097)
            if response.status!=200:return self.reply(403,{'error':'unauthorized'})
            upstream.close();self.connection.settimeout(30)
            raw=self.rfile.read(int(lengths[0]));self.body_read=True
            if len(raw)!=int(lengths[0]):raise ValueError()
            upstream=http.client.HTTPConnection('127.0.0.1',self.server.upstream_port,timeout=30)
            upstream.request('POST',self.path,raw,{'Authorization':auth,'Content-Type':mime,'X-Media-Kind':kind})
            response=upstream.getresponse();body=response.read(4097)
            if len(body)>4096:raise ValueError()
            if response.status!=200:return self.reply(response.status if response.status in (400,403,409) else 502,{'error':'media_not_accepted'})
            result=json.loads(body);return self.reply(200,{'ok':True,'duplicate':result.get('duplicate') is True,'slot':int(match[2])})
        except (ValueError,OSError,http.client.HTTPException):return self.reply(502,{'error':'media_receiver_unavailable'})
        finally:upstream.close()

    def do_POST(self):
        self.connection.settimeout(5)
        upstream = None
        try:
            raw_target = self.raw_requestline.split(b' ')[1]
            media_match=MEDIA_OUTPUT.fullmatch(self.path)
            if media_match and raw_target==self.path.encode('ascii'):return self.media_upload(media_match)
            if TOOLS.fullmatch(self.path) and raw_target==self.path.encode('ascii'):return self.tool_query()
            if self.path not in PATHS or raw_target != self.path.encode('ascii'):
                return self.reply(404, {'error': 'not_found'})
            auth=self.authorization()
            if not auth:return self.unauthorized()
            lengths = self.headers.get_all('Content-Length', [])
            if (self.headers.get('Transfer-Encoding') or len(lengths) != 1
                    or not lengths[0].isdigit() or not 0 < int(lengths[0]) <= MAX_RESULT_BYTES
                    or self.headers.get('Content-Type', '').split(';')[0] != 'application/json'):
                return self.reply(400, {'error': 'invalid_request'})
            raw = self.rfile.read(int(lengths[0]))
            self.body_read=True
            def unique(pairs):
                value = {}
                for key, item in pairs:
                    if key in value:
                        raise ValueError()
                    value[key] = item
                return value
            data = json.loads(raw, object_pairs_hook=unique)
            if (not isinstance(data, dict) or set(data) != {'correlation_id', 'text'}
                    or not isinstance(data['correlation_id'], str) or len(data['correlation_id']) > 50
                    or not isinstance(data['text'], str) or not 0 < len(data['text']) <= (60000 if self.path=='/api/bridge/result' else 8000)):
                return self.reply(400, {'error': 'invalid_result'})
            # Fixed destination and two exact routes; no cookies, forwarded headers,
            # redirects, login pages, files, arbitrary URLs or secret-bearing logs.
            upstream = http.client.HTTPConnection('127.0.0.1', self.server.upstream_port, timeout=5)
            upstream.request('POST', self.path, raw, {'Content-Type': 'application/json', 'Authorization': auth})
            response = upstream.getresponse()
            body = response.read(4097)
            if len(body) > 4096:
                raise ValueError()
            if response.status == 200:
                result = json.loads(body)
                return self.reply(200, {'ok': True, 'duplicate': result.get('duplicate') is True})
            code = response.status if response.status in (400, 401, 403, 409, 429) else 502
            self.reply(code, {'error': 'result_not_accepted'})
        except (ValueError, TypeError, OSError, http.client.HTTPException):
            try:
                self.reply(502, {'error': 'receiver_unavailable'})
            except OSError:
                pass
        finally:
            if upstream:
                upstream.close()

    def tool_query(self):
        auth=self.authorization()
        if not auth:return self.unauthorized()
        lengths=self.headers.get_all('Content-Length',[])
        if (self.headers.get('Transfer-Encoding') or len(lengths)!=1 or not lengths[0].isdigit()
                or not 0<int(lengths[0])<=16384 or self.headers.get('Content-Type','').split(';')[0]!='application/json'):
            return self.reply(400,{'error':'invalid_tool_request'})
        raw=self.rfile.read(int(lengths[0]));self.body_read=True
        def unique(pairs):
            result={}
            for key,value in pairs:
                if key in result:raise ValueError()
                result[key]=value
            return result
        try:
            data=json.loads(raw,object_pairs_hook=unique)
            if not isinstance(data,dict) or set(data)!={'tool','arguments'} or not isinstance(data['tool'],str) or not isinstance(data['arguments'],dict):raise ValueError()
        except (ValueError,TypeError):return self.reply(400,{'error':'invalid_tool_request'})
        upstream=http.client.HTTPConnection('127.0.0.1',self.server.upstream_port,timeout=35)
        try:
            upstream.request('POST',self.path,raw,{'Authorization':auth,'Content-Type':'application/json'})
            response=upstream.getresponse();body=response.read(MAX_RESULT_BYTES+1)
            if response.status!=200:return self.reply(response.status if response.status in (400,401,403,409,429) else 502,{'error':'tool_not_available'})
            if len(body)>MAX_RESULT_BYTES:raise ValueError()
            result=json.loads(body)
            if not isinstance(result,dict) or set(result)!={'ok','tool','result'} or result['tool']!=data['tool']:raise ValueError()
            return self.reply(200,json.dumps(result,ensure_ascii=False).encode('utf-8'),'application/json; charset=utf-8')
        except (ValueError,OSError,http.client.HTTPException):return self.reply(502,{'error':'tool_receiver_unavailable'})
        finally:upstream.close()


def main():
    parser = argparse.ArgumentParser(description='Only accept authenticated Bot results; no management routes')
    parser.add_argument('--port', type=int, default=18769)
    parser.add_argument('--upstream-port', type=int, default=18765)
    args = parser.parse_args()
    server = CallbackServer(args.port, args.upstream_port)
    print(f'Result receiver: http://127.0.0.1:{server.server_port}; Ctrl+C to stop', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
