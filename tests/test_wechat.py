"""Offline contract/security tests. No actual WeChat or Bot login/send requests."""
import base64
import concurrent.futures
import http.client
import json
from pathlib import Path
import secrets
import sys
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import ConsoleServer
from db import Store
from integrations import Invalid, Unsupported
from service import Service
from wechat import WeChatConnection, ReferenceAdapter, ProtocolError, business_data, normalize_message, ACCOUNT
from bridge.gateway import make_server

ROOT = Path(__file__).resolve().parents[1]
# Tiny fixture PNG, never used by the real adapter or actual platform data.
PIXEL = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aXx8AAAAASUVORK5CYII='


class FakeProtocol:
    capabilities = ReferenceAdapter.capabilities
    def __init__(self):
        self.calls = []
        self.messages = []
        self.send_count = 0
        self.fail_send = False
        self.ticket = False
        self.malformed_qr = False
        self.wxid = 'wxid_fixture'
    def health(self):
        return True
    def profile(self, wxid):
        if wxid != self.wxid:
            raise ProtocolError('fixture identity mismatch')
        return '隔离测试账号（非真实微信）'
    def call(self, path, body=None, query=None):
        self.calls.append((path, body, query))
        if path == '/Login/LoginGetQR':
            return {'Uuid': 'fixture-uuid', 'QRCodeBase64': 'invalid' if self.malformed_qr else PIXEL, 'Data62': 'NEVER_EXPOSE'}
        if path == '/Login/LoginCheckQR':
            return {'ticket': 'never-expose-ticket'} if self.ticket else {'acctSectResp': {'userName': self.wxid}}
        if path == '/Friend/GetContractList':
            return {'ContactUsernameList': ['100@chatroom', '200@chatroom', 'friend'], 'CountinueFlag': 0}
        if path == '/Friend/GetContractDetail':
            return {'ContactList': [{'UserName': {'string': '100@chatroom'}, 'NickName': {'string': 'AI机器人测试群'}},
                                    {'UserName': {'string': '200@chatroom'}, 'NickName': {'string': '其他群'}}]}
        if path == '/Msg/Sync':
            return {'AddMsgs': self.messages}
        raise AssertionError('Unexpected fixture path: ' + path)
    def send(self, kind, wxid, target, text):
        self.send_count += 1
        if self.fail_send:
            raise TimeoutError()
        return '90000000000001'


class WeChatTests(unittest.TestCase):
    def setUp(self):
        self.directory = ROOT / '.test-artifacts' / ('wechat-' + secrets.token_hex(8))
        self.server = ConsoleServer(0, self.directory,demo=True)
        self.fake = FakeProtocol()
        self.server.wechat.adapter = self.fake
        self.wx = self.server.wechat
        self.db = self.server.store
        self.svc = self.server.service
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.cookie = self.csrf = ''
    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
    def request(self, path, body=None, headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port)
        h = {'Content-Type': 'application/json', 'Cookie': self.cookie, 'X-CSRF-Token': self.csrf}
        h.update(headers or {})
        conn.request('GET' if body is None else 'POST', path, None if body is None else json.dumps(body), h)
        r = conn.getresponse()
        value, cookie, status = json.loads(r.read()), r.getheader('Set-Cookie'), r.status
        conn.close()
        return status, value, cookie
    def login_admin(self):
        _, value, cookie = self.request('/api/setup', {'username': 'fixture', 'password': secrets.token_urlsafe(24)})
        self.cookie, self.csrf = cookie.split(';')[0], value['csrf']
    def connect(self):
        self.wx.configure({'expected_group': 'AI机器人测试群'})
        self.wx.check()
        self.wx.start_login({'confirmed': True})
        self.wx.poll_login()
        self.wx.sync_groups()
        self.wx.select_group({'group_id': '100@chatroom', 'confirmed': True})
    def message(self, msg_id=123, target='100@chatroom', sender='member', created=None, own=False, kind=1):
        return {'NewMsgId': msg_id, 'FromUserName': {'string': self.fake.wxid if own else target},
                'ToUserName': {'string': target if own else self.fake.wxid},
                'Content': {'string': 'fixture text' if own else sender + ':\nfixture text'},
                'CreateTime': int(time.time()) if created is None else created, 'MsgType': kind,
                'MsgSource': '<msgsource><atuserlist><![CDATA[wxid_fixture]]></atuserlist></msgsource>'}

    def test_auth_csrf_no_login_from_check_or_startup(self):
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.request('/api/wechat')[0], 403)
        self.assertEqual(self.request('/api/wechat/login', {'confirmed': True})[0], 403)
        self.login_admin()
        self.assertEqual(self.request('/api/wechat/config', {'expected_group': 'AI机器人测试群'}, {'X-CSRF-Token': ''})[0], 403)
        self.assertEqual(self.request('/api/wechat/config', {'expected_group': 'AI机器人测试群', 'url': 'http://127.0.0.1:22'})[0], 400)
        self.request('/api/wechat/config', {'expected_group': 'AI机器人测试群'})
        result = self.request('/api/wechat/check', {})[1]
        self.assertTrue(result['runtime_ready'])
        self.assertFalse(result['connected'])
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.request('/api/wechat/login', {'confirmed': False})[0], 400)
        self.assertFalse(self.request('/api/state')[1]['connections']['wechat_connected'])

    def test_qr_only_after_confirmation_and_private_fields_never_exposed(self):
        self.wx.configure({'expected_group': 'AI机器人测试群'})
        self.wx.check()
        result = self.wx.start_login({'confirmed': True})
        self.assertFalse(result['connected'])
        self.assertTrue(result['qr_image'].startswith('data:image/png;'))
        self.assertNotIn('Data62', json.dumps(result))
        self.assertNotIn('NEVER_EXPOSE', json.dumps(result))
        self.wx.start_login({'confirmed': True})
        self.assertEqual(len(self.fake.calls), 1)
        self.wx.poll_login()
        self.assertTrue(self.wx.snapshot()['connected'])
        self.assertEqual(self.wx.snapshot()['qr_image'], '')
        self.assertFalse(self.wx.snapshot()['receive_enabled'])
        self.assertFalse(self.db.settings()['real_send'])

    def test_extra_verification_and_bad_qr_fail_closed(self):
        self.wx.configure({'expected_group': 'AI机器人测试群'})
        self.fake.malformed_qr = True
        with self.assertRaises(ProtocolError):
            self.wx.start_login({'confirmed': True})
        self.assertEqual(self.wx.snapshot()['qr_image'], '')
        self.fake.malformed_qr = False
        self.wx.start_login({'confirmed': True})
        self.fake.ticket = True
        self.wx.poll_login()
        self.assertEqual(self.wx.snapshot()['state'], 'verification_required')
        self.assertFalse(self.wx.snapshot()['connected'])
        self.assertNotIn('never-expose-ticket', json.dumps(self.wx.snapshot()))

    def test_group_confirmation_boundary_no_history_and_no_bot_export(self):
        self.connect()
        groups = self.db.rows('SELECT * FROM groups WHERE account_id=?', (ACCOUNT,))
        self.assertEqual([g['id'] for g in groups if g['enabled']], ['wechat:100@chatroom'])
        self.assertFalse(any(g['allow_reply'] for g in groups))
        with self.assertRaises(Invalid):
            self.wx.select_group({'group_id': '200@chatroom', 'confirmed': True})
        with self.assertRaises(Invalid):
            self.wx.select_group({'group_id': '100@chatroom', 'confirmed': False})
        s = self.db.settings(); s['auto_chat'] = True
        with self.db.tx() as c:
            c.execute('UPDATE settings SET value=?', (json.dumps(s),))
        self.fake.messages = [self.message(), self.message(), self.message(2, target='200@chatroom'),
                              self.message(3, created=1), self.message(4, own=True)]
        self.wx.next_poll = 0
        self.wx.tick()
        messages = self.db.rows('SELECT * FROM messages')
        self.assertEqual(len(messages), 2)
        self.assertEqual(messages[0]['status'], 'real_receive_only')
        self.assertEqual(messages[1]['status'], 'self_or_loop')
        self.assertEqual(self.db.rows('SELECT * FROM jobs'), [])
        self.assertTrue(messages[0]['mentioned'])
        self.assertEqual(self.fake.send_count, 0)

    def test_external_endpoints_cannot_forge_real_or_manual_messages(self):
        self.connect()
        data = normalize_message(self.message(), self.fake.wxid, '100@chatroom', 0)
        with self.assertRaises(Invalid):
            self.svc.incoming(data)
        with self.assertRaises(Invalid):
            self.svc.incoming(data, manual=True, trusted_reference=True)
        with patch.dict('os.environ', {'INBOUND_TOKEN': 'a' * 32}):
            self.assertEqual(self.request('/api/inbound', data, {'Authorization': 'Bearer ' + 'a' * 32})[0], 400)

    def test_draft_send_confirmation_atomic_dedup_and_unsupported_media(self):
        self.connect()
        draft = self.wx.create_draft({'text': 'synthetic send'})['drafts'][0]
        self.assertEqual(self.fake.send_count, 0)
        with self.assertRaises(Invalid):
            self.wx.send_draft({'id': draft['id'], 'confirmed': False})
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: self.wx.send_draft({'id': draft['id'], 'confirmed': True}), range(6)))
        self.assertEqual(self.fake.send_count, 1)
        self.assertEqual(sum(not x['duplicate'] for x in results), 1)
        self.assertEqual(self.db.rows("SELECT count(*) AS n FROM messages WHERE status='sent'")[0]['n'], 1)
        self.assertFalse(self.db.settings()['real_send'])
        with self.assertRaises(Unsupported):
            ReferenceAdapter(self.directory).send('image', 'id', 'target', 'x')

    def test_uncertain_send_and_restart_never_retry(self):
        self.connect()
        self.fake.fail_send = True
        draft = self.wx.create_draft({'text': 'synthetic uncertain'})['drafts'][0]
        self.assertEqual(self.wx.send_draft({'id': draft['id'], 'confirmed': True})['state'], 'uncertain')
        self.wx.send_draft({'id': draft['id'], 'confirmed': True})
        self.assertEqual(self.fake.send_count, 1)
        with self.db.tx() as c:
            c.execute("UPDATE wechat_drafts SET state='sending'")
        restart = WeChatConnection(self.db, self.svc, self.fake)
        self.assertFalse(restart.snapshot()['connected'])
        self.assertEqual(restart.snapshot()['drafts'][0]['state'], 'uncertain')
        restart.send_draft({'id': draft['id'], 'confirmed': True})
        self.assertEqual(self.fake.send_count, 1)

    def test_group_change_pause_and_stale_status_block_sends(self):
        self.connect()
        draft = self.wx.create_draft({'text': 'synthetic'})['drafts'][0]
        self.wx.pause()
        with self.assertRaises(Invalid):
            self.wx.send_draft({'id': draft['id'], 'confirmed': True})
        self.wx.update(receive_enabled=True, last_verified=0)
        self.assertFalse(self.wx.snapshot()['connected'])
        with self.assertRaises(Invalid):
            self.wx.send_draft({'id': draft['id'], 'confirmed': True})
        self.wx.configure({'expected_group': '另一个测试群'})
        self.assertEqual(self.wx.snapshot()['target'], '')
        self.assertFalse(self.wx.snapshot()['receive_enabled'])
        self.assertEqual(self.fake.send_count, 0)

    def test_strict_success_and_receipt_validation(self):
        for value in ({}, {'Success': True}, {'Code': False, 'Data': {}}, {'Code': 0, 'Data': {'BaseResponse': {'ret': False}}}, {'Code': 0, 'Success': False}):
            with self.assertRaises(ProtocolError):business_data(value)
        adapter = ReferenceAdapter(self.directory)
        for result in ({'ret': 0}, {'ret': False, 'List': []}, {'ret': 0, 'List': [{'Ret': 0, 'NewMsgId': 'bad'}]},
                       {'ret': 0, 'List': [{'Ret': 0, 'NewMsgId': 5, 'ToUsetName': {'string': 'wrong'}}]}):
            with patch.object(adapter, 'call', return_value=result), self.assertRaises(ProtocolError):
                adapter.send('text', 'me', 'room', 'text')

    def test_media_xml_not_saved_and_unreliable_identity_rejected(self):
        item = self.message(kind=3)
        item['Content']['string'] = 'member:\n<msg aeskey="SENSITIVE"/>'
        normalized = normalize_message(item, self.fake.wxid, '100@chatroom', 0)
        self.assertNotIn('SENSITIVE', json.dumps(normalized))
        self.assertEqual(normalized['type'], 'image')
        item = self.message(); item['Content']['string'] = 'no sender prefix'
        with self.assertRaises(Invalid):normalize_message(item, self.fake.wxid, '100@chatroom', 0)

    def test_known_runtime_block_prevents_network_and_survives_restart(self):
        (self.directory / 'wechat-runtime-status.json').write_text(json.dumps({'state': 'blocked_internal_auth'}), encoding='utf-8')
        adapter = ReferenceAdapter(self.directory)
        with patch.object(adapter, 'request') as request:
            with self.assertRaises(ProtocolError):adapter.health()
            request.assert_not_called()
        restart = WeChatConnection(self.db, self.svc, adapter)
        self.assertEqual(restart.snapshot()['state'], 'blocked')
        self.assertFalse(restart.snapshot()['runtime_ready'])
        restart.configure({'expected_group': 'AI机器人测试群'})
        with patch.object(adapter, 'request') as request:
            with self.assertRaises(ProtocolError):restart.start_login({'confirmed': True})
            request.assert_not_called()
        self.assertEqual(restart.snapshot()['qr_image'], '')
        item = self.message(); item['NewMsgId'] = 0
        with self.assertRaises(Invalid):normalize_message(item, self.fake.wxid, '100@chatroom', 0)


class GatewayTests(unittest.TestCase):
    def test_auth_origin_and_fixed_route_validation(self):
        server = make_server(('127.0.0.1', 0), 't' * 64, '127.0.0.1', 1)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        def call(path, body=None, auth=True, origin=False):
            connection = http.client.HTTPConnection('127.0.0.1', server.server_port)
            headers = {'Content-Type': 'application/json'}
            if auth:headers['Authorization'] = 'Bearer ' + 't' * 64
            if origin:headers['Origin'] = 'https://untrusted.example'
            connection.request('GET' if body is None else 'POST', path, None if body is None else json.dumps(body), headers)
            response = connection.getresponse(); result = response.status, json.loads(response.read()); connection.close(); return result
        try:
            self.assertEqual(call('/health', auth=False)[0], 403)
            self.assertEqual(call('/health', origin=True)[0], 403)
            status, body = call('/health'); self.assertEqual(status, 200); self.assertFalse(body['protocol_reachable'])
            self.assertFalse(body['login_verified'])
            for path in ('http://127.0.0.1:22', '/Login/LogOut', '/api/../Msg/SendTxt'):
                self.assertEqual(call('/call', {'path': path, 'query': {}, 'body': {}})[0], 400)
            self.assertEqual(call('/call', {'path': '/Login/LoginCheckQR', 'query': {}, 'body': {}})[0], 400)
        finally:
            server.shutdown(); server.server_close(); thread.join()


if __name__ == '__main__':
    unittest.main()
