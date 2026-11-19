"""Connection wizard tests: isolated databases and local protocol stubs only."""
import concurrent.futures
import json
from pathlib import Path
import secrets
import threading
import time
import unittest
import uuid
from unittest.mock import patch

from app import ConsoleServer
from integrations import Invalid
from local_credentials import bot_token
from native_connection import NativeWeChatConnection
from test_native_connection import FakeNative, ROOT
from test_connections import test_dns
from wechat import ProtocolError
import test_platform as helpers


class FakeReceiver:
    def __init__(self):
        self.gateway=None;self.running=False;self.url='https://fixture.trycloudflare.com/api/connection/result';self.starts=0
    def snapshot(self):return {'running':self.running,'callback_url':self.url if self.running else ''}
    def start(self,d):self.starts+=1;self.running=True;self.gateway=object()
    def start_receiver(self):self.gateway=object()


class SetupTests(unittest.TestCase):
    def setUp(self):
        self.directory=ROOT/'.test-artifacts'/('self-service-'+secrets.token_hex(6))
        self.server=ConsoleServer(0,self.directory)
        self.fake=FakeNative();self.wx=NativeWeChatConnection(self.server.store,self.server.service,self.fake)
        self.server.wechat=self.wx;self.server.bridge.wechat=self.wx
        self.runtime=FakeReceiver();self.server.callback_runtime=self.runtime
        self.server.bridge.core_features.runtime=self.runtime
        self.setup=self.server.setup;self.db=self.server.store;self.conn=self.server.connections
        self.dns=patch('integrations.socket.getaddrinfo',side_effect=test_dns);self.dns.start()

    def tearDown(self):
        self.server.halt.set()
        for t in self.setup.threads:t.join(3)
        self.dns.stop();self.server.workspaces.close();self.server.bridge.submit_pool.shutdown(wait=True);self.server.server_close()

    def finish(self,kind):
        for t in self.setup.threads:t.join(3)
        self.assertEqual(self.setup.jobs[kind]['state'],'done',self.setup.jobs[kind])

    def login(self):
        self.setup.wechat_start({'confirmed':True});self.finish('wechat')
        self.fake.online=True;self.fake.state='succeeded';self.wx.poll_login()
        self.setup.tick();self.finish('groups')

    def configure(self,quick=False):
        self.conn.configure({'name':'Fixture','mode':'grok_routine','url':'https://bot.example.org/run',
                             'key':'fixture-only-key','callback_url':self.runtime.url if quick else 'https://relay.example.org/api/connection/result'})
        self.runtime.gateway=object();self.runtime.running=True

    def test_login_before_group_name_and_enroll_only_selected_room(self):
        self.assertEqual(self.wx.profile()['expected_group'],'')
        self.setup.wechat_start({'confirmed':True});self.finish('wechat')
        self.assertTrue(self.wx.pending_login);self.wx.poll_login()
        self.assertTrue(self.setup.snapshot()['wechat']['qr_image'])
        self.fake.online=True;self.fake.state='succeeded';self.wx.poll_login();self.setup.tick();self.finish('groups')
        self.assertEqual(self.wx.profile()['target'],'')
        result=self.setup.select_group({'group_id':'200@chatroom','confirmed':True})
        self.assertEqual(result['id'],'primary');self.assertEqual(self.wx.profile()['target'],'200@chatroom')
        self.assertEqual(self.db.rows("SELECT id FROM groups WHERE enabled=1"),[{'id':'wechat:200@chatroom'}])
        self.assertEqual(self.fake.sent,[])

    def test_online_account_is_reused_without_new_login_or_download(self):
        self.fake.online=True
        with patch('native_runtime.prepare') as prepare:
            self.setup.wechat_start({'confirmed':True});self.finish('wechat')
        prepare.assert_not_called()
        self.assertTrue(self.wx.snapshot()['connected'])
        self.assertFalse(any(isinstance(x,tuple) and x[0]=='login' for x in self.fake.calls))

    def test_bound_offline_account_reconnect_keeps_group_and_cursor(self):
        self.login();self.setup.select_group({'group_id':'100@chatroom','confirmed':True})
        self.wx.update(native_cursor='25');before=self.wx.profile();self.fake.online=False
        with patch('native_runtime.prepare') as prepare:
            self.setup.wechat_start({'confirmed':True});self.finish('wechat')
        prepare.assert_not_called();self.assertTrue(self.wx.pending_login)
        self.fake.online=True;self.wx.poll_login()
        for k in ('wxid','target','expected_group','native_cursor','receive_since','receive_enabled'):
            self.assertEqual(self.wx.profile()[k],before[k],k)

    def test_wrong_account_does_not_replace_original_binding(self):
        self.login();self.setup.select_group({'group_id':'100@chatroom','confirmed':True})
        self.fake.online=False;self.wx.start_login({'confirmed':True},reconnect=True)
        with patch.object(self.fake,'account',return_value={'authenticated':True,'connection':'online','ownUsername':'wxid_other'}):
            with self.assertRaises(ProtocolError):self.wx.poll_login()
        self.assertEqual(self.wx.profile()['wxid'],'wxid_fixture');self.assertEqual(self.wx.profile()['target'],'100@chatroom')
        self.assertFalse(self.wx.snapshot()['connected']);self.wx.cancel_login()
        self.assertTrue(self.wx.profile()['receive_enabled'])

    def test_restart_resumes_same_pending_login(self):
        self.wx.start_login({'confirmed':True});before=self.wx.profile()['native_login_key']
        restarted=NativeWeChatConnection(self.db,self.server.service,self.fake)
        self.assertTrue(restarted.pending_login);restarted.start_login({'confirmed':True});restarted.poll_login()
        self.assertEqual(restarted.profile()['native_login_key'],before)
        self.assertEqual(len([x for x in self.fake.calls if isinstance(x,tuple) and x[0]=='login']),1)

    def test_double_click_runs_one_background_job(self):
        release=threading.Event();entered=threading.Event()
        def slow():entered.set();release.wait(2)
        self.setup.run('wechat',slow);self.assertTrue(entered.wait(1))
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            outcomes=list(pool.map(lambda _:self.setup.run('wechat',slow),range(4)))
        release.set();self.finish('wechat')
        self.assertTrue(all(x=={'started':False} for x in outcomes))

    def test_prepare_preserves_bot_key_and_does_not_trigger_bot(self):
        self.configure(quick=True)
        with patch('prepare_callback.prepare'),patch('connections.call_bot') as remote:
            self.setup.bot_prepare({'confirmed':True});self.finish('bot')
        remote.assert_not_called();self.assertEqual(bot_token(self.directory),'fixture-only-key')
        self.assertEqual(self.conn.snapshot()['url'],'https://bot.example.org/run')
        self.assertEqual(self.db.rows('SELECT id FROM connection_tests'),[])
        self.assertTrue(self.setup.snapshot()['receiver_ready'])
        self.assertNotIn('fixture-only-key',json.dumps(self.setup.snapshot()))

    def test_callback_change_invalidates_previous_verification(self):
        self.configure(quick=True)
        r=self.setup.bot_connect({'confirmed':True,'request_id':str(uuid.uuid4())})
        with patch('connections.call_bot',return_value='连接测试已收到'):self.conn.tick()
        self.assertTrue(self.setup.snapshot()['bot_ready'])
        self.runtime.url='https://changed.trycloudflare.com/api/connection/result'
        with patch('prepare_callback.prepare'):
            self.setup.bot_prepare({'confirmed':True});self.finish('bot')
        self.assertFalse(self.setup.snapshot()['bot_ready'])
        self.assertEqual(bot_token(self.directory),'fixture-only-key')

    def test_new_tunnel_waits_for_dns_without_recreating_or_sending_to_bot(self):
        original=self.conn.set_callback;attempts=[]
        def delayed(url):
            attempts.append(url)
            if len(attempts)==1:raise Invalid('Webhook 地址或 DNS 无效')
            return original(url)
        with patch('prepare_callback.prepare'),patch.object(self.conn,'set_callback',side_effect=delayed),patch('connections.call_bot') as remote:
            self.setup.bot_prepare({'confirmed':True});self.finish('bot')
        self.assertEqual(len(attempts),2);self.assertEqual(self.runtime.starts,1)
        self.assertTrue(self.setup.receiver_ready());remote.assert_not_called()

    def test_verify_is_idempotent_and_requires_callback_receipt(self):
        self.configure(quick=True);d={'confirmed':True,'request_id':str(uuid.uuid4())}
        self.setup.bot_connect(d);self.assertTrue(self.setup.bot_connect(d)['duplicate'])
        with self.assertRaises(Invalid):self.setup.bot_connect(dict(d,request_id=str(uuid.uuid4())))
        with patch('connections.call_bot',return_value=None) as remote:self.conn.tick();self.conn.tick()
        self.assertEqual(remote.call_count,1);self.assertFalse(self.setup.snapshot()['bot_ready'])
        self.conn.receive_result({'correlation_id':d['request_id'],'text':'连接测试已收到'},'Bearer '+remote.call_args.args[0]['callback_token'])
        self.assertTrue(self.setup.snapshot()['bot_ready'])
        self.runtime.running=False;self.assertFalse(self.setup.snapshot()['bot_ready'])
        self.assertEqual(self.fake.sent,[])

    def test_fixed_receiver_restores_only_saved_matching_address(self):
        self.configure()
        with patch('prepare_callback.prepare') as prepare:
            self.setup.bot_prepare({'confirmed':True});self.finish('bot')
        prepare.assert_not_called();self.runtime.gateway=None
        self.assertTrue(self.setup.restore_fixed_receiver());self.assertIsNotNone(self.runtime.gateway)
        self.conn.set_callback('https://elsewhere.example.org/api/connection/result');self.runtime.gateway=None
        self.assertFalse(self.setup.restore_fixed_receiver());self.assertIsNone(self.runtime.gateway)

    def test_failure_is_visible_and_does_not_disclose_exception_secret(self):
        def fail():raise OSError('fixture-secret')
        self.setup.run('bot',fail)
        for t in self.setup.threads:t.join(2)
        self.assertEqual(self.setup.jobs['bot']['state'],'failed')
        self.assertNotIn('fixture-secret',json.dumps(self.setup.snapshot()))

    def test_unsupported_tunnel_explains_fixed_callback_without_changing_config(self):
        self.configure(quick=True)
        before=self.conn.profile()
        with patch('runtime_platform.sys.platform','linux'),patch('prepare_callback.urllib.request.urlopen') as download,patch('connections.call_bot') as remote:
            self.setup.bot_prepare({'confirmed':True})
            for thread in self.setup.threads:thread.join(3)
        self.assertEqual(self.setup.jobs['bot']['state'],'failed')
        self.assertIn('固定 HTTPS 回传地址',self.setup.jobs['bot']['detail'])
        self.assertIn('Ubuntu / Linux',self.setup.jobs['bot']['detail'])
        self.assertEqual(self.conn.profile(),before)
        self.assertEqual(bot_token(self.directory),'fixture-only-key')
        self.assertEqual(self.runtime.starts,0)
        download.assert_not_called();remote.assert_not_called()

    def test_old_verification_does_not_hide_pending_message_flow(self):
        self.configure(quick=True)
        self.setup.bot_connect({'confirmed':True,'request_id':str(uuid.uuid4())})
        with patch('connections.call_bot',return_value='连接测试已收到'):self.conn.tick()
        with self.db.tx() as c:c.execute("INSERT INTO real_bot_jobs(id,state,kind,created_at,created_epoch) VALUES(?,?,?,?,?)",
            (str(uuid.uuid4()),'waiting','chat','2026-11-16T15:17:00+00:00',time.time()-320))
        s=self.setup.snapshot();self.assertTrue(s['bot_ready'])
        self.assertEqual(s['flow']['pending'],1);self.assertGreaterEqual(s['flow']['oldest_seconds'],320)
        self.assertEqual(s['flow']['groups'][0]['recent'][0]['state'],'waiting')
        with self.db.tx() as c:c.execute("UPDATE real_bot_jobs SET state='expired' WHERE state='waiting'")
        f=self.setup.snapshot()['flow'];self.assertEqual(f['pending'],0);self.assertEqual(f['failed'],1)


class LaunchTests(unittest.TestCase):
    def test_existing_server_opens_browser_without_second_backend(self):
        import launch
        with patch('sys.argv',['launch.py']),patch('launch.status',return_value={'backend_version':launch.backend_version()}),patch('launch.subprocess.Popen') as spawn,patch('launch.webbrowser.open') as browser:
            launch.main()
        spawn.assert_not_called();browser.assert_called_once_with('http://127.0.0.1:18765/')

    def test_new_backend_runs_hidden_before_browser_opens(self):
        import launch
        with patch('sys.argv',['launch.py']),patch('launch.status',side_effect=[None,{'backend_version':launch.backend_version()}]),patch('launch.subprocess.Popen') as spawn,patch('launch.webbrowser.open') as browser:
            launch.main()
        self.assertEqual(spawn.call_args.kwargs['creationflags'],launch.subprocess.CREATE_NO_WINDOW)
        self.assertIn(str(launch.ROOT/'app.py'),spawn.call_args.args[0]);browser.assert_called_once()

    def test_old_backend_opens_existing_console_and_explains_restart(self):
        import launch
        with patch('sys.argv',['launch.py']),patch('launch.status',return_value={'setup_required':False}),patch('launch.subprocess.Popen') as spawn,patch('launch.webbrowser.open') as browser:
            with self.assertRaisesRegex(SystemExit,'正在运行的旧版'):
                launch.main()
        spawn.assert_not_called()
        browser.assert_called_once()


class SetupHttpTests(unittest.TestCase):
    setUp=helpers.PlatformTests.setUp
    tearDown=helpers.PlatformTests.tearDown
    request=helpers.PlatformTests.request
    login=helpers.PlatformTests.login

    @classmethod
    def setUpClass(cls):cls.run_dir=ROOT/'.test-artifacts'/('setup-http-'+secrets.token_hex(5))

    def test_connection_routes_require_local_admin_and_csrf(self):
        self.assertEqual(self.request('/api/connect')[0],403)
        self.assertEqual(self.request('/api/connect/bot/prepare',{'confirmed':True})[0],403)
        self.login();self.assertEqual(self.request('/api/connect')[0],200)
        self.assertEqual(self.request('/api/connect/bot/prepare',{'confirmed':True},headers={'X-CSRF-Token':'incorrect'})[0],403)
        self.assertEqual(self.request('/api/connect/bot/prepare',{'confirmed':False})[0],400)
        self.assertEqual(self.server.setup.jobs,{})

    def test_snapshot_and_opening_pages_dont_initiate_connections(self):
        self.login()
        with patch('connections.call_bot') as remote,patch('prepare_callback.prepare') as prepare:
            for route in ('/api/state','/api/connect','/setup.js'):
                self.assertEqual(self.request(route)[0],200)
        remote.assert_not_called();prepare.assert_not_called()
        self.assertEqual(self.server.setup.jobs,{})
