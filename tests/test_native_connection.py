"""Controller checks use synthetic API data; no actual login or messages."""
import base64
import concurrent.futures
from datetime import datetime, timezone
import json
from pathlib import Path
import secrets
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from db import Store
from integrations import Invalid
from service import Service
from wechat import ProtocolError, ACCOUNT
from native_connection import NativeWeChatConnection

PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aXx8AAAAASUVORK5CYII=')
ROOT = Path(__file__).resolve().parents[1]


class FakeNative:
    capabilities = {'text':True, 'image':False, 'voice':False}
    def __init__(self):
        self.calls = []
        self.state = 'awaiting_scan'
        self.online = False
        self.sent = []
        self.quoted = []
        self.fail_send = False
        self.events_data = []
        self.message_data = {}
    def health(self):
        self.calls.append('health'); return True
    def account(self):
        return {'id':'console-test', 'ownUsername':'wxid_fixture', 'connection':'online' if self.online else 'disconnected', 'authenticated':self.online}
    def ensure_account(self):
        self.calls.append('ensure_account'); return self.account()
    def start_login(self, key):
        self.calls.append(('login',key)); return {'id':'login-fixture','state':'starting','kind':'login','accountId':'console-test'}
    def operation(self, op):
        return {'id':op,'state':'succeeded' if op=='metadata-fixture' else self.state,
                'kind':'metadata' if op=='metadata-fixture' else 'login','accountId':'console-test',
                'result':{'qrAvailable':True,'qrGeneration':1}}
    def qr(self, op, generation):
        self.calls.append('qr'); return PNG
    def cancel(self, op):
        self.calls.append(('cancel',op)); return {'state':'cancelled'}
    def request(self, method, path, body):
        assert method=='POST' and path=='/v1/accounts/console-test/group-sync' and body=={}
        return {'id':'metadata-fixture'}
    def groups(self):
        return [{'id':'100@chatroom','name':'AI机器人测试群'},{'id':'200@chatroom','name':'其他群'}]
    def events(self, after):
        self.calls.append(('events',after))
        return {'items':self.events_data,'nextCursor':'10'}
    def message(self, mid):
        self.calls.append(('message',mid)); return self.message_data[mid]
    def send(self, kind, wxid, target, text, idempotency_key, *, quote=None):
        self.sent.append((kind,wxid,target,text,idempotency_key))
        if quote is not None:self.quoted.append((idempotency_key,dict(quote)))
        if self.fail_send: raise ProtocolError('test uncertain')
        return '999001'


class NativeConnectionTests(unittest.TestCase):
    def setUp(self):
        self.directory = ROOT/'.test-artifacts'/('native-controller-'+secrets.token_hex(7))
        self.directory.mkdir(parents=True)
        (self.directory/'wechat-runtime-status.json').write_text('{"state":"blocked_internal_auth"}')
        self.db = Store(self.directory/'console.sqlite3')
        self.svc = Service(self.db)
        self.fake = FakeNative()
        self.wx = NativeWeChatConnection(self.db,self.svc,self.fake)
        self.wx.configure({'expected_group':'AI机器人测试群'})
    def connect(self):
        self.wx.start_login({'confirmed':True})
        self.fake.online=True; self.fake.state='succeeded'
        self.wx.poll_login()
        self.wx.sync_groups()
        self.wx.select_group({'group_id':'100@chatroom','confirmed':True})

    def test_idle_fast_poll_does_not_rewrite_account_and_honors_interval(self):
        self.connect();self.wx.update(native_cursor='10');current=time.time()
        self.wx.next_verify=current+30
        with patch('native_connection.time.time',return_value=current),patch.object(self.wx,'update',wraps=self.wx.update) as update:
            self.wx.tick();self.wx.tick();update.assert_not_called()
        self.assertEqual(self.wx.next_poll,current+.5)
        self.assertEqual(len([x for x in self.fake.calls if isinstance(x,tuple) and x[0]=='events']),1)
        with patch('native_connection.time.time',return_value=current+.5):self.wx.tick()
        self.assertEqual(len([x for x in self.fake.calls if isinstance(x,tuple) and x[0]=='events']),2)

    def test_fast_poll_error_keeps_backoff_and_original_cursor(self):
        self.connect();self.wx.update(native_cursor='10');current=time.time()
        with patch('native_connection.time.time',return_value=current),patch.object(self.fake,'events',side_effect=ProtocolError('fixture error')):
            self.wx.tick()
        self.assertEqual(self.wx.next_poll,current+10);self.assertEqual(self.wx.profile()['native_cursor'],'10')
    def test_new_transport_ignores_only_old_provider_block_without_login(self):
        self.assertEqual(self.fake.calls,[])
        self.assertFalse(self.wx.snapshot()['connected'])
        state=self.wx.check()
        self.assertTrue(state['runtime_ready']); self.assertFalse(state['connected'])
        self.assertEqual(self.fake.calls,['health'])
        with self.assertRaises(Invalid): self.wx.start_login({'confirmed':False})
        self.assertNotIn('ensure_account',self.fake.calls)
    def test_async_qr_confirmation_cancel_and_no_duplicate_submission(self):
        first=self.wx.start_login({'confirmed':True})
        self.assertEqual(first['qr_image'],''); self.assertFalse(first['connected'])
        self.wx.start_login({'confirmed':True})
        self.assertEqual(len([x for x in self.fake.calls if isinstance(x,tuple) and x[0]=='login']),1)
        self.wx.poll_login(); self.assertTrue(self.wx.snapshot()['qr_image'].startswith('data:image/png;'))
        self.wx.pause(); self.assertIn(('cancel','login-fixture'),self.fake.calls)
        self.assertFalse(self.wx.snapshot()['login_pending'])
        self.assertEqual(self.wx.snapshot()['qr_image'],'')

    def test_failed_account_creation_is_visible_and_no_login_is_submitted(self):
        with patch.object(self.fake, 'ensure_account', side_effect=ProtocolError('invalid account alias')):
            with self.assertRaises(ProtocolError): self.wx.start_login({'confirmed':True})
        self.assertIn('invalid account alias', self.wx.snapshot()['login_error'])
        self.assertFalse(self.wx.snapshot()['login_pending'])
        self.assertFalse(any(isinstance(x,tuple) and x[0]=='login' for x in self.fake.calls))
        self.assertEqual(self.db.rows("SELECT event FROM logs ORDER BY id DESC LIMIT 1")[0]['event'],'wechat.login_failed')
        restarted=NativeWeChatConnection(self.db,self.svc,self.fake)
        restarted.check()
        self.assertIn('invalid account alias',restarted.snapshot()['login_error'])

    def test_failed_submission_reuses_key_and_clears_error_after_retry(self):
        with patch.object(self.fake, 'start_login', side_effect=ProtocolError('HTTP timeout')):
            with self.assertRaises(ProtocolError): self.wx.start_login({'confirmed':True})
        key=self.wx.profile()['native_login_key']
        self.assertTrue(key)
        self.assertIn('HTTP timeout',self.wx.snapshot()['login_error'])
        self.wx.start_login({'confirmed':True})
        self.assertIn(('login',key),self.fake.calls)
        self.assertEqual(self.wx.snapshot()['login_error'],'')
        self.assertTrue(self.wx.snapshot()['login_pending'])
    def test_operation_completed_requires_real_account_identity(self):
        self.wx.start_login({'confirmed':True}); self.fake.state='succeeded'
        with self.assertRaises(ProtocolError): self.wx.poll_login()
        self.assertFalse(self.wx.snapshot()['connected'])
        self.fake.online=True; self.wx.poll_login()
        self.assertTrue(self.wx.snapshot()['connected'])
        self.assertFalse(self.wx.snapshot()['receive_enabled'])
        self.assertFalse(self.db.settings()['real_send'])
    def test_explicit_group_and_public_inbound_cannot_forge_native(self):
        self.connect()
        with self.assertRaises(Invalid): self.wx.select_group({'group_id':'200@chatroom','confirmed':True})
        with self.assertRaises(Invalid): self.svc.incoming({'account_id':ACCOUNT,'group_id':'wechat:100@chatroom','external_id':'bad','sender_id':'member','type':'text','text':'no'})
        self.assertEqual(self.db.rows('SELECT adapter FROM accounts WHERE id=?',(ACCOUNT,))[0]['adapter'],'agent-wechat')
    def test_event_filter_dedupe_persistence_and_no_external_bot(self):
        self.connect()
        recent=datetime.now(timezone.utc).isoformat()
        m={'id':'m1','accountId':'console-test','threadId':'100@chatroom','serverId':'70001','senderId':'member',
           'direction':'incoming','type':1,'body':'synthetic message','createdAt':recent,
           'mentions':{'state':'known','self':True,'all':False,'userIds':['wxid_fixture']}}
        self.fake.message_data={'m1':m}
        self.fake.events_data=[{'cursor':'1','kind':'message.committed','data':{'messageId':'m1','threadId':'100@chatroom','origin':'live'}},
          {'cursor':'2','kind':'message.committed','data':{'messageId':'private-other','threadId':'200@chatroom','origin':'live'}},
          {'cursor':'3','kind':'message.committed','data':{'messageId':'old','threadId':'100@chatroom','origin':'startup'}}]
        for _ in range(2): self.wx.next_poll=0; self.wx.tick()
        rows=self.db.rows('SELECT * FROM messages WHERE account_id=?',(ACCOUNT,))
        self.assertEqual(len(rows),1); self.assertEqual(rows[0]['status'],'real_receive_only')
        self.assertNotIn(('message','private-other'),self.fake.calls)
        self.assertNotIn(('message','old'),self.fake.calls)
        self.assertEqual(self.db.rows('SELECT * FROM jobs'),[])
        restarted=NativeWeChatConnection(self.db,self.svc,self.fake)
        self.assertEqual(restarted.profile()['native_cursor'],'10')
        self.assertFalse(restarted.snapshot()['connected'])
    def test_reviewed_send_uses_draft_key_once_and_unknown_not_retried(self):
        self.connect(); self.wx.create_draft({'text':'synthetic test only'})
        draft=self.wx.snapshot()['drafts'][0]['id']
        with self.assertRaises(Invalid): self.wx.send_draft({'id':draft,'confirmed':False})
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(lambda _:self.wx.send_draft({'id':draft,'confirmed':True}),range(3)))
        self.assertEqual(len(self.fake.sent),1); self.assertEqual(self.fake.sent[0][-1],draft)
        self.fake.fail_send=True; self.wx.create_draft({'text':'uncertain fixture'})
        draft=self.wx.snapshot()['drafts'][0]['id']
        result=self.wx.send_draft({'id':draft,'confirmed':True})
        self.assertEqual(result['state'],'uncertain')
        restarted=NativeWeChatConnection(self.db,self.svc,self.fake)
        self.assertTrue(restarted.send_draft({'id':draft,'confirmed':True})['duplicate'])
        self.assertEqual(len(self.fake.sent),2)

    def test_sync_groups_updates_renamed_bound_group_without_unbinding(self):
        self.connect()
        with patch.object(self.fake, 'groups', return_value=[
            {'id': '100@chatroom', 'name': 'AI机器人改名测试群'},
            {'id': '200@chatroom', 'name': '其他群'},
        ]):
            self.wx.sync_groups()
        prof = self.wx.profile()
        self.assertEqual(prof['target'], '100@chatroom')
        self.assertTrue(prof['receive_enabled'])
        self.assertEqual(prof['expected_group'], 'AI机器人改名测试群')
        self.assertEqual(
            self.db.rows("SELECT name FROM groups WHERE id='wechat:100@chatroom'")[0]['name'],
            'AI机器人改名测试群',
        )


if __name__=='__main__': unittest.main()
