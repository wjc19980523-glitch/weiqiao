"""Native adapter contract tests against an isolated HTTP fixture, never WeChat."""
import base64
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import http.client
import hashlib
import json
from pathlib import Path
import secrets
import sys
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent_wechat import AgentWeChatAdapter, NATIVE_ACCOUNT, PREFIX, MAX_RESPONSE, normalize_native_message
from integrations import Invalid, Unsupported
from wechat import ProtocolError

ROOT = Path(__file__).resolve().parents[1]
REAL_HTTP = http.client.HTTPConnection
PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aXx8AAAAASUVORK5CYII=')


def account(authenticated=True, **overrides):
    value = {'id': NATIVE_ACCOUNT, 'authenticated': authenticated,
             'connection': 'online' if authenticated else 'disconnected',
             'ownUsername': 'wxid_fixture' if authenticated else None}
    value.update(overrides)
    return value


def operation(state='awaiting_scan', **overrides):
    value = {'id': 'op-fixture', 'accountId': NATIVE_ACCOUNT, 'kind': 'login',
             'state': state, 'result': {'qrAvailable': True, 'qrGeneration': 1,
                                      'expiresAt': 1794744000}}
    value.update(overrides)
    return value


def receipt(state='accepted', **overrides):
    value = {'id': 'send-fixture', 'accountId': NATIVE_ACCOUNT, 'destination': '100@chatroom',
             'state': state, 'serverId': '18446744073709551615' if state == 'accepted' else None}
    value.update(overrides)
    return value


def message(**overrides):
    value = {'id': 'message/fixture', 'accountId': NATIVE_ACCOUNT, 'threadId': '100@chatroom',
             'serverId': '9007199254740993', 'senderId': 'wxid_member', 'type': 1,
             'direction': 'incoming', 'body': '今天的测试消息',
             'createdAt': datetime.now(timezone.utc).isoformat(),
             'mentions': {'state': 'known', 'self': False, 'all': False}}
    value.update(overrides)
    return value


class NativeAdapterTests(unittest.TestCase):
    def setUp(self):
        self.directory = ROOT / '.test-artifacts' / ('agent-wechat-' + secrets.token_hex(8))
        (self.directory / 'agent-wechat').mkdir(parents=True)
        self.token = secrets.token_hex(32)
        (self.directory / 'agent-wechat' / 'api-token').write_text(self.token, encoding='ascii')
        self.routes, self.requests = {}, []
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def handle_request(self):
                body = self.rfile.read(int(self.headers.get('Content-Length', '0')))
                fixture.requests.append({'method': self.command, 'path': self.path,
                                         'headers': dict(self.headers), 'body': (body if self.headers.get('Content-Type','').startswith('multipart/') else json.loads(body)) if body else None})
                if self.headers.get('Authorization') != 'Bearer ' + fixture.token:
                    status, content, content_type, headers = 401, {'error': {'code': 'unauthorized'}}, 'application/json', {}
                else:
                    route = fixture.routes.get((self.command, self.path))
                    if isinstance(route, deque):
                        route = route.popleft() if len(route) > 1 else route[0]
                    status, content, content_type, headers = route or (404, {'error': {'code': 'not_found'}}, 'application/json', {})
                payload = content if isinstance(content, bytes) else json.dumps(content, ensure_ascii=False).encode('utf-8')
                self.send_response(status)
                self.send_header('Content-Type', content_type)
                self.send_header('Content-Length', str(len(payload)))
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()
                try:
                    self.wfile.write(payload)
                except (ConnectionResetError, BrokenPipeError):
                    pass

            do_GET = do_POST = do_DELETE = handle_request

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

        def isolated_connection(host, port, timeout):
            self.assertEqual((host, port), ('127.0.0.1', 18768))
            self.assertLessEqual(timeout, 5)
            return REAL_HTTP('127.0.0.1', self.server.server_port, timeout=2)

        self.patch = patch('agent_wechat.http.client.HTTPConnection', side_effect=isolated_connection)
        self.patch.start()
        self.adapter = AgentWeChatAdapter(self.directory)
        self.adapter.poll_delay = 0
        self.route('GET', PREFIX, account())

    def tearDown(self):
        self.patch.stop()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)

    def test_generic_image_and_voice_upload_send_and_strict_receipts(self):
        from media_samples import image_sample,voice_sample
        for kind,mime,data in [('image','image/png',image_sample()),('voice','audio/wav',voice_sample())]:
            self.route('GET',PREFIX+'/capabilities',{'mediaKinds':['image','voice'],'mediaSendMaxBytes':{'image':26214383,'voice':26214383}})
            self.route('POST',PREFIX+'/uploads',{'id':'source-'+kind,'mediaType':mime,'byteLength':len(data),'sha256':hashlib.sha256(data).hexdigest()})
            source=self.adapter.upload_media(data,mime,kind)
            body=self.requests[-1]['body'];self.assertIn(('Content-Type: '+mime).encode(),body);self.assertIn(data,body)
            job={'id':'media-send','accountId':NATIVE_ACCOUNT,'kind':'send','sourceId':source,'threadId':'100@chatroom',
              'state':'accepted','serverMessageId':'987654321','result':{'uploadReadbackVerified':True}}
            if kind=='voice':job['result']={'nativeReceipt':{'status':'server_accepted','serviceCode':0,'clientIdMatches':True,'serverMessageId':'987654321'},'chunks':[{'index':0,'state':'accepted','serverMessageId':'987654321','durationMs':2000}]}
            self.route('POST',PREFIX+'/sends',job)
            self.assertEqual(self.adapter.start_media('wxid_fixture','100@chatroom',source,'media-test-key',kind)['state'],'accepted')
            self.assertEqual(self.requests[-1]['body']['kind'],kind)
            if kind=='image':self.assertEqual(self.requests[-1]['body']['imageQuality'],'standard')
            self.assertEqual(self.requests[-1]['headers']['Idempotency-Key'],'media-test-key')
            job['result']={};self.route('POST',PREFIX+'/sends',job)
            with self.assertRaises(ProtocolError):self.adapter.start_media('wxid_fixture','100@chatroom',source,'other-media-key',kind)

    def test_voice_receipt_checks_native_confirmation_instead_of_image_flag(self):
        good={'id':'voice-send','accountId':NATIVE_ACCOUNT,'kind':'send','sourceId':'voice-source','threadId':'100@chatroom',
          'state':'accepted','serverMessageId':'12345','result':{'nativeReceipt':{'status':'server_accepted','serviceCode':0,'clientIdMatches':True,'serverMessageId':'12345'},'chunks':[{'index':0,'state':'accepted','serverMessageId':'12345','durationMs':19248}]}}
        self.assertEqual(self.adapter.validate_media_job(good,'voice-source','100@chatroom','voice-send','voice')['state'],'accepted')
        for field,value in [('status','needs_review'),('serviceCode',1),('clientIdMatches',False),('serverMessageId','999')]:
            bad=json.loads(json.dumps(good));bad['result']['nativeReceipt'][field]=value
            with self.assertRaises(ProtocolError):self.adapter.validate_media_job(bad,'voice-source','100@chatroom','voice-send','voice')
        bad=json.loads(json.dumps(good));bad['result']={'uploadReadbackVerified':True}
        with self.assertRaises(ProtocolError):self.adapter.validate_media_job(bad,'voice-source','100@chatroom','voice-send','voice')

    def test_image_readback_retry_rechecks_unsubmitted_job_and_same_identity(self):
        job={'id':'image-job','accountId':NATIVE_ACCOUNT,'kind':'send','sourceId':'image-source','threadId':'100@chatroom',
          'state':'failed','phase':'readback','reason':'transport_unavailable','retryable':True,'attempts':1,'serverMessageId':None,'result':{'messageIds':[]}}
        self.route('GET',PREFIX+'/jobs/image-job',job)
        self.route('POST',PREFIX+'/jobs/image-job/retry',dict(job,state='queued',attempts=2,retryable=False))
        self.assertEqual(self.adapter.retry_image_readback('image-job','image-source','100@chatroom')['id'],'image-job')
        self.assertEqual(self.requests[-1]['body'],{})
        job['result']['nativeReceipt']={'status':'needs_review'};self.route('GET',PREFIX+'/jobs/image-job',job)
        count=len([r for r in self.requests if r['method']=='POST'])
        with self.assertRaises(Invalid):self.adapter.retry_image_readback('image-job','image-source','100@chatroom')
        self.assertEqual(len([r for r in self.requests if r['method']=='POST']),count)

    def test_standard_replacement_cancels_failed_unsubmitted_original_first(self):
        job={'id':'image-job','accountId':NATIVE_ACCOUNT,'kind':'send','sourceId':'image-source','threadId':'100@chatroom',
          'state':'failed','phase':'readback','reason':'transport_unavailable','retryable':True,'attempts':2,'serverMessageId':None,'result':{'messageIds':[]}}
        self.route('GET',PREFIX+'/jobs/image-job',job)
        self.route('POST',PREFIX+'/jobs/image-job/cancel',dict(job,cancelRequested=True))
        self.route('POST',PREFIX+'/sends',dict(job,id='replacement',state='queued',phase='preparing'))
        self.adapter.replace_failed_image_standard('wxid_fixture','100@chatroom','image-source','image-job','standard-key')
        self.assertEqual(self.requests[-1]['body']['imageQuality'],'standard')
        self.assertEqual(self.requests[-1]['headers']['Idempotency-Key'],'standard-key')
        before=len([r for r in self.requests if r['path']==PREFIX+'/sends'])
        self.route('POST',PREFIX+'/jobs/image-job/cancel',dict(job,state='needs_review',cancelRequested=True))
        with self.assertRaises(Invalid):self.adapter.replace_failed_image_standard('wxid_fixture','100@chatroom','image-source','image-job','standard-key')
        self.assertEqual(len([r for r in self.requests if r['path']==PREFIX+'/sends']),before)

    def test_media_download_scope_hash_and_retry_cannot_resend(self):
        from media_samples import voice_sample
        data=voice_sample();asset={'id':'voice-asset','accountId':NATIVE_ACCOUNT,'messageId':'native-media','kind':'voice','variant':'normal',
          'state':'available','byteLength':len(data),'sha256':hashlib.sha256(data).hexdigest(),'contentType':'audio/wav','retryable':False}
        self.route('GET',PREFIX+'/messages/native-media/media',{'items':[asset]})
        self.route('GET',PREFIX+'/media/voice-asset/content',data,content_type='audio/wav')
        a=self.adapter.media_assets('native-media','voice')[0];self.assertEqual(self.adapter.file_content(a),data)
        a['sha256']='0'*64
        with self.assertRaises(ProtocolError):self.adapter.file_content(a)
        asset['messageId']='different';self.route('GET',PREFIX+'/messages/native-media/media',{'items':[asset]})
        with self.assertRaises(ProtocolError):self.adapter.media_assets('native-media','voice')
        job={'id':'job','accountId':NATIVE_ACCOUNT,'kind':'send','assetId':'voice-asset','state':'failed','attempts':1,'retryable':True}
        self.route('GET',PREFIX+'/jobs/job',job)
        with self.assertRaises(ProtocolError):self.adapter.retry_download('job','voice-asset')
        job['kind']='download';self.route('GET',PREFIX+'/jobs/job',job)
        self.route('POST',PREFIX+'/jobs/job/retry',dict(job,state='queued',attempts=2))
        self.assertEqual(self.adapter.retry_download('job','voice-asset')['state'],'queued')
        self.assertEqual(self.requests[-1]['body'],{})

    def test_document_download_is_bounded_verified_and_ignores_content_url(self):
        from test_chat_context import docx
        data=docx();a={'id':'asset-file','accountId':NATIVE_ACCOUNT,'messageId':'m-file','kind':'file','filename':'test.docx',
          'state':'available','byteLength':len(data),'sha256':hashlib.sha256(data).hexdigest(),'contentUrl':'http://127.0.0.1:1/private'}
        self.route('GET',PREFIX+'/messages/m-file/media',{'items':[a]})
        self.route('GET',PREFIX+'/media/asset-file/content',data,content_type='application/octet-stream')
        asset=self.adapter.file_assets('m-file')[0];self.assertEqual(self.adapter.file_content(asset),data)
        self.assertEqual(self.requests[-1]['path'],PREFIX+'/media/asset-file/content')
        self.assertEqual(self.requests[-1]['headers']['Accept'],'application/octet-stream')
        asset['sha256']='0'*64
        with self.assertRaises(ProtocolError):self.adapter.file_content(asset)
        a.update(byteLength=10485761);self.route('GET',PREFIX+'/messages/m-file/media',{'items':[a]})
        with self.assertRaises(Invalid):self.adapter.file_assets('m-file')
        a.update(byteLength=len(data),messageId='another-message');self.route('GET',PREFIX+'/messages/m-file/media',{'items':[a]})
        with self.assertRaises(ProtocolError):self.adapter.file_assets('m-file')
        self.route('POST',PREFIX+'/messages/m-file/media-transfers',{'id':'job-download','accountId':NATIVE_ACCOUNT,'kind':'download','assetId':'asset-file','state':'queued'})
        self.assertEqual(self.adapter.download_file('m-file','asset-file'),'job-download')
        self.assertEqual(self.requests[-1]['body'],{'messageId':'m-file','assetId':'asset-file','quality':'best'})

    def test_file_and_quoted_text_normalization_keep_trusted_metadata(self):
        value=message(type=49,appMessageType=6,body='report.docx')
        self.route('GET',PREFIX+'/messages/message%2Ffixture',value)
        file=self.adapter.message('message/fixture');self.assertEqual(normalize_native_message(file,'wxid_fixture','100@chatroom',0)['type'],'file')
        value.update(appMessageType=57,body='请总结一下',quote={'serverId':'123456','state':'embedded','embeddedText':'untrusted quoted content'})
        self.route('GET',PREFIX+'/messages/message%2Ffixture',value)
        quoted=self.adapter.message('message/fixture');self.assertEqual(quoted['quote'],{'serverId':'123456'})
        self.assertEqual(normalize_native_message(quoted,'wxid_fixture','100@chatroom',0)['type'],'text')
        value['recall']={'reason':'recalled'};self.route('GET',PREFIX+'/messages/message%2Ffixture',value)
        self.assertIsNone(normalize_native_message(self.adapter.message('message/fixture'),'wxid_fixture','100@chatroom',0))

    def test_image_upload_multipart_hash_and_capability_contract(self):
        data=b'\xff\xd8synthetic-jpeg\xff\xd9'
        self.route('GET',PREFIX+'/capabilities',{'mediaSendMaxBytes':{'image':26214383}})
        source={'id':'source-fixture','mediaType':'image/jpeg','byteLength':len(data),'sha256':hashlib.sha256(data).hexdigest()}
        self.route('POST',PREFIX+'/uploads',source)
        self.assertEqual(self.adapter.upload_image(data),'source-fixture')
        uploaded=self.requests[-1]
        self.assertIn(data,uploaded['body']);self.assertIn(b'name="file"',uploaded['body'])
        self.assertTrue(uploaded['headers']['Content-Type'].startswith('multipart/form-data; boundary='))
        source['sha256']='0'*64;self.route('POST',PREFIX+'/uploads',source)
        with self.assertRaises(ProtocolError):self.adapter.upload_image(data)
        self.route('GET',PREFIX+'/capabilities',{'mediaSendMaxBytes':{'image':1}})
        count=len(self.requests)
        with self.assertRaises(ProtocolError):self.adapter.upload_image(data)
        self.assertEqual(len(self.requests),count+1)

    def test_image_send_original_quality_and_receipt_integrity(self):
        value={'id':'image-job','accountId':NATIVE_ACCOUNT,'kind':'send','sourceId':'source-fixture',
               'threadId':'100@chatroom','state':'queued','serverMessageId':None,'result':{}}
        self.route('POST',PREFIX+'/sends',value)
        result=self.adapter.start_image('wxid_fixture','100@chatroom','source-fixture','stable-image-key')
        self.assertEqual(result['state'],'queued')
        self.assertEqual(self.requests[-1]['body']['imageQuality'],'original')
        self.assertEqual(self.requests[-1]['headers']['Idempotency-Key'],'stable-image-key')
        value.update(state='accepted',serverMessageId='9007199254740993',result={'uploadReadbackVerified':True})
        self.route('GET',PREFIX+'/jobs/image-job',value)
        self.assertEqual(self.adapter.image_job('image-job','source-fixture','100@chatroom')['state'],'accepted')
        for change in ({'sourceId':'wrong'},{'threadId':'200@chatroom'},{'accountId':'wrong'},
                       {'id':'wrong'},{'serverMessageId':123},{'result':{'uploadReadbackVerified':False}}):
            self.route('GET',PREFIX+'/jobs/image-job',dict(value,**change))
            with self.assertRaises(ProtocolError):self.adapter.image_job('image-job','source-fixture','100@chatroom')
        self.assertEqual(sum(r['method']=='POST' for r in self.requests),1)

    def route(self, method, path, value, status=200, content_type='application/json', headers=None):
        self.routes[(method, path)] = (status, value, content_type, headers or {})

    def health_route(self, **changes):
        identity = {'product': 'agent-wechat', 'backend': 'native', 'version': '2.5.0', 'apiVersion': 1,
                    'capabilities': ['native-login', 'events', 'text-send']}
        identity.update(changes)
        self.route('GET', '/v1/status', {'state': 'ready', 'version': identity})

    def test_health_identifies_native_pinned_version_without_login_or_account_creation(self):
        self.health_route()
        with patch.dict('os.environ', {'HTTP_PROXY': 'http://invalid.example:9'}):
            self.assertTrue(self.adapter.health())
        self.assertEqual([(x['method'], x['path']) for x in self.requests], [('GET', '/v1/status')])
        for update in ({'backend': 'simulator'}, {'product': 'other-platform'}, {'version': '2.5.1'},
                       {'apiVersion': True}, {'capabilities': ['events']}):
            with self.subTest(update=update):
                self.health_route(**update)
                with self.assertRaises(ProtocolError):
                    self.adapter.health()

    def test_auth_fixed_paths_redirect_and_secrets_redacted(self):
        self.health_route()
        (self.directory / 'agent-wechat' / 'api-token').write_text('x' * 32, encoding='ascii')
        with self.assertRaises(ProtocolError) as raised:
            self.adapter.health()
        self.assertEqual(raised.exception.status_code, 401)
        self.assertNotIn(self.token, str(raised.exception))
        (self.directory / 'agent-wechat' / 'api-token').write_text(self.token, encoding='ascii')
        self.route('GET', '/v1/status', {'secret': self.token}, 302, headers={'Location': 'http://169.254.169.254/'})
        count = len(self.requests)
        with self.assertRaises(ProtocolError):
            self.adapter.health()
        self.assertEqual(len(self.requests), count + 1)
        for path in ('http://evil.example/v1/status', '//evil.example/v1/status', '/v1/tokens',
                     '/v1/accounts/other/messages/x', '/v1/status?url=x', '/v1/status\r\nX: y'):
            with self.subTest(path=path), self.assertRaises(Invalid):
                self.adapter.request('GET', path)
        self.assertEqual(len(self.requests), count + 1)

    def test_response_size_json_and_content_type_are_checked(self):
        for value, ct in ((b'x' * (MAX_RESPONSE + 1), 'application/json'),
                          (b'{"state":1,"state":2}', 'application/json'),
                          (b'{"x":NaN}', 'application/json'),
                          (b'[]', 'application/json'), (b'{}', 'text/html')):
            with self.subTest(content_type=ct, size=len(value)):
                self.route('GET', '/v1/status', value, content_type=ct)
                with self.assertRaises(ProtocolError):
                    self.adapter.health()

    def test_account_creation_is_explicit_exact_and_read_only_checks_never_create(self):
        self.route('GET', '/v1/accounts', {'items': [{'id': NATIVE_ACCOUNT}]})
        self.assertEqual(self.adapter.account()['ownUsername'], 'wxid_fixture')
        self.adapter.ensure_account()
        self.assertTrue(all(x['method'] == 'GET' for x in self.requests))
        self.route('GET', '/v1/accounts', {'items': [{'id': 'unrelated'}]})
        self.route('POST', '/v1/accounts', {'id': NATIVE_ACCOUNT}, 201)
        self.route('GET', PREFIX, account(False))
        result = self.adapter.ensure_account()
        self.assertFalse(result['authenticated'])
        posts = [x for x in self.requests if x['method'] == 'POST']
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]['body']['id'], NATIVE_ACCOUNT)
        # The actual v2.5.0 store rejects spaces (the original QR blocker).
        self.assertRegex(posts[0]['body']['alias'], r'^[A-Za-z0-9_-]{1,64}$')
        self.assertFalse(any('login' in x['path'] for x in self.requests))
        self.route('GET', '/v1/accounts', {'items': [{'id': NATIVE_ACCOUNT}, {'id': NATIVE_ACCOUNT}]})
        with self.assertRaises(ProtocolError):
            self.adapter.ensure_account()

    def test_account_unknown_or_mismatched_fields_never_mean_online(self):
        for value in (account(id='other'), account(authenticated=1), account(ownUsername=None),
                      account(connection=['online']), account(ownUsername='bad @user')):
            self.route('GET', PREFIX, value)
            with self.subTest(value=value), self.assertRaises(ProtocolError):
                self.adapter.account()

    def test_invalid_request_has_safe_actionable_error(self):
        self.route('GET', '/v1/status', {'error': {'code': 'invalid_request', 'detail': self.token}}, 400)
        with self.assertRaises(ProtocolError) as raised:
            self.adapter.health()
        self.assertEqual(raised.exception.code, 'invalid_request')
        self.assertIn('HTTP 400', str(raised.exception))
        self.assertNotIn(self.token, str(raised.exception))

    def test_login_qr_cancel_and_operation_sanitization(self):
        secret = 'DO_NOT_RETURN_SECRET'
        op = operation(result={'qrAvailable': True, 'qrGeneration': 1, 'expiresAt': 1794744000,
                               'secret': secret, 'errorCode': secret,
                               'lanChallenge': {'state': 'pending', 'token': secret}})
        self.route('POST', PREFIX + '/login-attempts', op, 202)
        self.route('GET', PREFIX + '/operations/op-fixture', op)
        self.route('GET', PREFIX + '/operations/op-fixture/qr?generation=1', PNG, content_type='image/png')
        self.route('DELETE', PREFIX + '/operations/op-fixture', operation('cancelled'))
        result = self.adapter.start_login('login-test-fixture')
        self.assertNotIn(secret, json.dumps(result))
        self.assertEqual(self.requests[-1]['headers']['Idempotency-Key'], 'login-test-fixture')
        self.assertEqual(self.requests[-1]['body'], {'strategy': 'qr', 'allowQr': True, 'timeoutSeconds': 180, 'computerName': 'Local WeChat Console'})
        self.assertEqual(self.adapter.operation('op-fixture')['result']['lanChallenge'], 'pending')
        self.assertEqual(self.adapter.qr('op-fixture', 1), PNG)
        self.assertEqual(self.adapter.cancel('op-fixture')['state'], 'cancelled')
        self.assertEqual(sum(x['method'] == 'POST' for x in self.requests), 1)
        self.route('GET', PREFIX + '/operations/op-fixture/qr?generation=1', b'not png', content_type='image/png')
        with self.assertRaises(ProtocolError):
            self.adapter.qr('op-fixture', 1)
        with self.assertRaises(Invalid):
            self.adapter.qr('op-fixture', True)

    def test_missing_or_header_injecting_idempotency_key_never_posts(self):
        for key in (None, '', 'short', 'header\r\nInjected: value'):
            with self.subTest(key=key), self.assertRaises(Invalid):
                self.adapter.start_login(key)
        self.assertEqual(self.requests, [])

    def test_public_runtime_login_starting_states_and_metadata_operation(self):
        for state in ('starting', 'resuming', 'authenticating', 'succeeded'):
            self.route('POST', PREFIX + '/login-attempts', operation(state), 202)
            with self.subTest(state=state):
                self.assertEqual(self.adapter.start_login('login-source-shape')['state'], state)
        metadata = operation('succeeded', kind='metadata', result={'complete': False, 'catalogComplete': False,
                            'resumeAvailable': True, 'failedItems': 1, 'profileProjection': 'partial', 'secret': 'hidden'})
        self.route('GET', PREFIX + '/operations/op-fixture', metadata)
        result = self.adapter.operation('op-fixture')
        self.assertEqual(result['kind'], 'metadata')
        self.assertFalse(result['result']['complete'])
        self.assertNotIn('secret', result['result'])
        self.route('POST', PREFIX + '/group-sync', metadata, 202)
        self.assertEqual(self.adapter.request('POST', PREFIX + '/group-sync', {})['kind'], 'metadata')
        self.route('POST', PREFIX + '/login-attempts', metadata, 202)
        with self.assertRaises(ProtocolError):
            self.adapter.start_login('login-source-shape')

    def test_groups_use_only_cached_paginated_metadata_and_stop_on_cursor_loop(self):
        first = {'items': [{'id': '100@chatroom', 'roomId': '100@chatroom', 'name': 'AI机器人测试群', 'displayName': '备注'}],
                 'nextCursor': 'opaque/+=='}
        second = {'items': [{'id': '200@chatroom', 'roomId': '200@chatroom', 'displayName': '另一个群'},
                            {'id': '300@chatroom', 'deleted': True}], 'nextCursor': None}
        self.route('GET', PREFIX + '/groups?limit=200', first)
        self.route('GET', PREFIX + '/groups?limit=200&cursor=opaque%2F%2B%3D%3D', second)
        self.assertEqual(self.adapter.groups(), [{'id': '100@chatroom', 'name': 'AI机器人测试群'}, {'id': '200@chatroom', 'name': '另一个群'}])
        self.assertTrue(all(x['method'] == 'GET' and '/groups?' in x['path'] for x in self.requests))
        self.route('GET', PREFIX + '/groups?limit=200&cursor=opaque%2F%2B%3D%3D', {'items': [], 'nextCursor': 'opaque/+=='})
        with self.assertRaises(ProtocolError):
            self.adapter.groups()

    def test_events_enforce_cursor_and_keep_only_resource_identifiers(self):
        items = [{'cursor': '8', 'kind': 'message.committed',
                  'data': {'messageId': 'm/1', 'threadId': '100@chatroom', 'origin': 'live', 'direction': 'incoming', 'body': self.token}},
                 {'cursor': '9', 'kind': 'account.status', 'data': {'secret': self.token}}]
        self.route('GET', PREFIX + '/events?after=7&limit=200', {'items': items, 'nextCursor': '9'})
        result = self.adapter.events('7')
        self.assertNotIn(self.token, json.dumps(result))
        self.assertEqual(result['items'][0]['data'], {'messageId': 'm/1', 'threadId': '100@chatroom', 'origin': 'live', 'direction': 'incoming'})
        for bad in ({'items': items, 'nextCursor': '10'}, {'items': list(reversed(items)), 'nextCursor': '8'},
                    {'items': [], 'nextCursor': '8'}):
            self.route('GET', PREFIX + '/events?after=7&limit=200', bad)
            with self.assertRaises(ProtocolError):
                self.adapter.events('7')
        self.route('GET', PREFIX + '/events?after=7&limit=200', {'error': {'code': 'event_cursor_expired', 'detail': self.token}}, 409)
        with self.assertRaises(ProtocolError) as raised:
            self.adapter.events('7')
        self.assertEqual(raised.exception.code, 'event_cursor_expired')
        self.assertNotIn(self.token, str(raised.exception))
        with self.assertRaises(Invalid):
            self.adapter.events(True)

    def test_message_fetch_percent_encodes_opaque_id_and_discards_media_payload(self):
        self.route('GET', PREFIX + '/messages/message%2Ffixture', message(type=3, body='<xml>SECRET_KEY</xml>', media=[{'secret': 'KEY'}]))
        result = self.adapter.message('message/fixture')
        self.assertIsNone(result['body'])
        self.assertNotIn('SECRET', json.dumps(result))
        self.route('GET', PREFIX + '/messages/message%2Ffixture', message(accountId='other'))
        with self.assertRaises(ProtocolError):
            self.adapter.message('message/fixture')

    def test_background_job_null_thread_does_not_block_message_cursor(self):
        items=[{'cursor':'163','kind':'job.updated','data':{'threadId':None}},
               {'cursor':'164','kind':'message.committed','data':{'messageId':'m1','threadId':'100@chatroom','origin':'live'}}]
        self.route('GET',PREFIX+'/events?after=162&limit=200',{'items':items,'nextCursor':'164'})
        page=self.adapter.events('162')
        self.assertEqual(page['nextCursor'],'164')
        self.assertEqual(page['items'][0]['data'],{})
        self.assertEqual(page['items'][1]['data']['threadId'],'100@chatroom')
        items[1]['data']['threadId']=None
        with self.assertRaises(ProtocolError): self.adapter.events('162')

    def test_send_posts_once_then_reads_receipt_with_stable_key(self):
        self.route('POST', PREFIX + '/sends', receipt('queued'), 202)
        self.routes[('GET', PREFIX + '/sends/send-fixture')] = deque([
            (200, receipt('submitting'), 'application/json', {}),
            (200, receipt(), 'application/json', {})])
        result = self.adapter.send('text', 'wxid_fixture', '100@chatroom', '已确认测试文字', 'draft-fixture-01')
        self.assertEqual(result, '18446744073709551615')
        posts = [x for x in self.requests if x['method'] == 'POST']
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]['body'], {'threadId': '100@chatroom', 'text': '已确认测试文字'})
        self.assertEqual(posts[0]['headers']['Idempotency-Key'], 'draft-fixture-01')

    def test_send_uncertain_failed_malformed_or_wrong_identity_never_claims_success(self):
        for bad in (receipt('needs_review'), receipt('failed'), receipt(serverId=True), receipt(serverId=123),
                    receipt(serverId='00123'), receipt(serverId='0'), receipt(serverId=str(1 << 64)),
                    receipt(destination='other@chatroom'), receipt(accountId='other'), receipt(state=[])):
            self.requests.clear()
            self.route('POST', PREFIX + '/sends', bad, 202)
            with self.subTest(bad=bad), self.assertRaises(ProtocolError):
                self.adapter.send('text', 'wxid_fixture', '100@chatroom', '测试', 'draft-fixture-02')
            self.assertEqual(sum(x['method'] == 'POST' for x in self.requests), 1)
        self.requests.clear()
        self.route('POST', PREFIX + '/sends', receipt('queued'), 202)
        self.route('GET', PREFIX + '/sends/send-fixture', receipt('queued'))
        with self.assertRaises(ProtocolError):
            self.adapter.send('text', 'wxid_fixture', '100@chatroom', '测试', 'draft-fixture-02')
        self.assertEqual(sum(x['method'] == 'POST' for x in self.requests), 1)
        self.assertEqual(sum('/sends/' in x['path'] for x in self.requests), self.adapter.poll_attempts)

    def test_send_requires_matching_online_account_and_supported_type(self):
        with self.assertRaises(Unsupported):
            self.adapter.send('image', 'wxid_fixture', '100@chatroom', 'picture', 'draft-fixture-03')
        self.assertEqual(self.requests, [])
        for value in (account(False), account(connection='reconnecting'), account(ownUsername='wxid_other')):
            self.route('GET', PREFIX, value)
            with self.assertRaises(ProtocolError):
                self.adapter.send('text', 'wxid_fixture', '100@chatroom', '测试', 'draft-fixture-03')
        self.assertFalse(any(x['method'] == 'POST' for x in self.requests))


class NativeMessageTests(unittest.TestCase):
    def normalize(self, item):
        return normalize_native_message(item, 'wxid_fixture', '100@chatroom', time.time() - 60)

    def test_new_target_only_reliable_identity_native_mentions_and_self(self):
        normalized = self.normalize(message())
        self.assertEqual(normalized['external_id'], '9007199254740993')
        self.assertFalse(normalized['mentioned'])
        self.assertFalse(normalized['is_self'])
        self.assertIsNone(self.normalize(message(accountId='other')))
        self.assertIsNone(self.normalize(message(threadId='200@chatroom')))
        self.assertIsNone(self.normalize(message(createdAt='2000-01-01T00:00:00Z')))
        self.assertIsNone(self.normalize(message(type=49)))
        self.assertIsNone(self.normalize(message(type=True)))
        for change in ({'senderId': None}, {'direction': None}, {'direction': []}, {'serverId': None},
                       {'serverId': True}, {'serverId': 123}, {'serverId': '00123'},
                       {'createdAt': '2026-11-15T18:00:00'}, {'direction': 'outgoing'}):
            with self.subTest(change=change), self.assertRaises(Invalid):
                self.normalize(message(**change))
        own = self.normalize(message(senderId='wxid_fixture', direction='outgoing'))
        self.assertTrue(own['is_self'])
        self.assertEqual(own['origin'], 'bot')
        self.assertTrue(self.normalize(message(senderId='wxid_fixture'))['is_self'])
        self.assertFalse(self.normalize(message(body='@bot 普通文本', mentions={'state': 'unknown', 'self': True}))['mentioned'])
        self.assertFalse(self.normalize(message(mentions={'state': 'known', 'self': 1}))['mentioned'])
        self.assertTrue(self.normalize(message(mentions={'state': 'known', 'self': True}))['mentioned'])

    def test_media_does_not_store_protocol_xml_or_unrelated_fields(self):
        for kind, expected in ((3, 'image'), (34, 'voice')):
            normalized = self.normalize(message(type=kind, body='<xml>token=SECRET</xml>', media=[{'key': 'SECRET'}]))
            self.assertEqual(normalized['type'], expected)
            self.assertNotIn('SECRET', json.dumps(normalized))
        with self.assertRaises(Invalid):
            self.normalize(message(body='a' * 8001))


if __name__ == '__main__':
    unittest.main()
