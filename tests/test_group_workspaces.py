"""Multi-group tests use isolated SQLite and synthetic native/Bot fixtures only."""
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import time
import unittest
import uuid
from unittest.mock import patch

from db import now
from group_workspaces import GroupWorkspaces
from integrations import Invalid
from media_samples import image_sample
from native_connection import NativeWeChatConnection
from real_bridge import RealBotBridge
from wechat import ACCOUNT
import test_real_bridge as bridge_fixture
import test_connections as http_fixture
from test_native_connection import FakeNative


class GroupWorkspaceTests(unittest.TestCase):
    setUp=bridge_fixture.RealBridgeTests.setUp
    connect=bridge_fixture.RealBridgeTests.connect
    ready=bridge_fixture.RealBridgeTests.ready

    def prepare(self):
        self.ready('auto',True)
        self.root=SimpleNamespace(store=self.db,service=self.svc,wechat=self.wx,bridge=self.bridge,connections=self.conn)
        self.manager=GroupWorkspaces(self.root,receiver_restored=True)
        self.addCleanup(self.manager.close)
        before=self.db.rows('SELECT value FROM real_bridge_profile')[0]['value']
        with patch('integrations.socket.getaddrinfo',side_effect=http_fixture.test_dns):
            result=self.manager.add({'group_id':'200@chatroom','name':'其他群','features':'all','confirmed':True})
        self.assertEqual(self.db.rows('SELECT value FROM real_bridge_profile')[0]['value'],before)
        self.identity=result['id'];self.view=self.manager.selected(self.identity)
        return result

    def incoming(self,view,text='test request',**kwargs):
        p=view.wechat.profile()
        msg=dict(external_id=str(uuid.uuid4()),account_id=ACCOUNT,group_id='wechat:'+p['target'],
            sender_id='member',type='text',text=text,mentioned=True,is_self=False,origin='user',timestamp=now())
        msg.update(kwargs);return view.service.incoming(msg,trusted_reference=True)

    def test_add_requires_joined_group_exact_identity_and_confirmation(self):
        self.prepare()
        for d in [dict(group_id='300@chatroom',name='不存在群',features='all',confirmed=True),
                  dict(group_id='200@chatroom',name='其他群',features='all',confirmed=False)]:
            with self.assertRaises(Invalid):self.manager.add(d)
        self.assertEqual(len(self.manager.items()),1)
        self.assertTrue(self.manager.add(dict(group_id='200@chatroom',name='其他群',features='all',confirmed=True))['duplicate'])
        self.assertEqual(self.view.store.rows('SELECT * FROM admin'),[])
        self.assertEqual(self.view.store.rows('SELECT * FROM sessions'),[])
        self.assertEqual(self.view.wechat.profile()['target'],'200@chatroom')
        self.assertEqual(self.wx.profile()['target'],'100@chatroom')
        for feature in ('media','reminders'):
            self.assertTrue(getattr(self.view.bridge,feature).profile()['enabled'])
        self.assertTrue(self.view.bridge.context.profile()['documents'])
        for feature in ('feedback','reports'):self.assertEqual(getattr(self.view.bridge,feature).profile()['mode'],'auto')
        self.assertEqual(self.fake.sent,[])

    def test_native_receive_separate_cursors_and_no_cross_group_import(self):
        self.prepare()
        for n,gid in [(1,'100@chatroom'),(2,'200@chatroom')]:
            mid='native-'+str(n)
            self.fake.message_data[mid]={'id':mid,'accountId':'console-test','threadId':gid,'serverId':str(70000+n),
                'senderId':'member','direction':'incoming','type':1,'body':'group '+str(n),'createdAt':now(),
                'mentions':{'state':'known','self':True,'all':False,'userIds':['wxid_fixture']}}
            self.fake.events_data.append({'cursor':str(n),'kind':'message.committed','data':{'messageId':mid,'threadId':gid,'origin':'live'}})
        for _ in range(2):
            self.wx.next_poll=0;self.view.wechat.next_poll=0;self.wx.tick();self.manager.tick('wechat')
        self.assertEqual([r['group_id'] for r in self.db.rows('SELECT * FROM messages')],['wechat:100@chatroom'])
        self.assertEqual([r['group_id'] for r in self.view.store.rows('SELECT * FROM messages')],['wechat:200@chatroom'])
        self.assertEqual(self.view.wechat.profile()['native_cursor'],'10')
        self.assertEqual(self.wx.profile()['native_cursor'],'10')

    def test_context_tokens_and_responses_route_only_to_origin_group(self):
        self.prepare()
        self.bridge.context.configure(dict(enabled=True,documents=True,group_id='100@chatroom',confirmed=True))
        self.incoming(self.root,'PRIMARY_PRIVATE');self.incoming(self.view,'SECONDARY_PRIVATE')
        requests=[]
        with patch('real_bridge.call_bot',side_effect=lambda r,*a,**kw:requests.append(r)):
            self.bridge.tick();self.manager.tick('bridge')
        self.assertEqual(len(requests),2)
        self.assertNotIn('SECONDARY_PRIVATE',requests[0]['text']);self.assertNotIn('PRIMARY_PRIVATE',requests[1]['text'])
        self.assertIn('SECONDARY_PRIVATE',requests[1]['text'])
        for index,req in enumerate(requests):
            b=self.manager.for_job(req['correlation_id'])
            with self.assertRaises(PermissionError):b.receive_result({'correlation_id':req['correlation_id'],'text':'wrong'},'Bearer '+requests[1-index]['callback_token'])
            data={'correlation_id':req['correlation_id'],'text':'reply '+str(index)}
            b.receive_result(data,'Bearer '+req['callback_token']);b.receive_result(data,'Bearer '+req['callback_token'])
        self.bridge.tick();self.manager.tick('bridge')
        self.assertEqual([r[2] for r in self.fake.sent],['100@chatroom','200@chatroom'])
        self.assertEqual(self.incoming(self.view,'echo',is_self=True)['decision'],'self_or_loop')

    def test_reminders_reports_and_pause_are_independent(self):
        self.prepare();self.incoming(self.view,'30分钟后提醒我测试')
        self.assertEqual(self.view.store.rows('SELECT * FROM reminders'),[])
        requests=[]
        with patch('real_bridge.call_bot',side_effect=lambda r,*a,**kw:requests.append(r)):self.manager.tick('bridge')
        req=requests[0]
        self.view.bridge.receive_result({'correlation_id':req['correlation_id'],'text':json.dumps({'schedule_action':{'action':'create','command':'30分钟后提醒我测试'}})},'Bearer '+req['callback_token'])
        self.manager.tick('bridge')
        self.assertEqual(len(self.view.store.rows('SELECT * FROM reminders')),1)
        self.assertEqual(self.db.rows('SELECT * FROM reminders'),[])
        with self.view.store.tx() as c:c.execute("UPDATE groups SET enabled=0 WHERE id='wechat:200@chatroom'")
        self.incoming(self.root,'primary still active')
        requests=[]
        with patch('real_bridge.call_bot',side_effect=lambda r,*a,**kw:requests.append(r)):
            self.bridge.tick();self.manager.tick('bridge')
        self.assertEqual(len(requests),1)
        self.assertEqual(self.view.bridge.reports.profile()['group_id'],'200@chatroom')
        self.assertNotEqual(self.view.bridge.reports.profile()['revision'],self.bridge.reports.profile()['revision'])

    def test_restart_keeps_scope_data_and_does_not_send_drafts(self):
        self.prepare();self.incoming(self.view,'remember me')
        self.view.bridge.media.delivery.draft(str(uuid.uuid4()),image_sample(),'image/png','image')
        restarted=GroupWorkspaces(self.root,receiver_restored=True);self.addCleanup(restarted.close)
        v=restarted.selected(self.identity)
        self.assertEqual(v.store.rows('SELECT text FROM messages')[0]['text'],'remember me')
        self.assertEqual(v.bridge.media.snapshot()['outgoing'][0]['state'],'draft')
        self.assertFalse(v.wechat.snapshot()['connected']);v.wechat.check()
        self.assertTrue(v.wechat.snapshot()['connected']);self.assertEqual(self.fake.sent,[])
        self.assertEqual(v.bridge.context.profile()['group_id'],'200@chatroom')

    def test_same_local_media_ids_cannot_cross_workspace(self):
        self.prepare()
        first=self.bridge.media.delivery.draft(str(uuid.uuid4()),image_sample(),'image/png','image')['id']
        with self.assertRaises(Invalid):self.view.bridge.media.delivery.content(first)
        with self.assertRaises(Invalid):self.view.bridge.media.delivery.send({'id':first,'confirmed':True})
        self.assertEqual(self.fake.sent,[])

    def test_failed_setup_is_inert_and_can_retry_without_new_workspace(self):
        self.ready('auto',True)
        root=SimpleNamespace(store=self.db,service=self.svc,wechat=self.wx,bridge=self.bridge,connections=self.conn)
        manager=GroupWorkspaces(root,receiver_restored=True);self.addCleanup(manager.close)
        data=dict(group_id='200@chatroom',name='其他群',features='all',confirmed=True)
        with patch('integrations.socket.getaddrinfo',side_effect=http_fixture.test_dns):
            with patch('chat_media.ChatMedia.configure',side_effect=Invalid('synthetic failure')):
                with self.assertRaises(Invalid):manager.add(data)
            identity=self.db.rows('SELECT id FROM group_workspaces')[0]['id']
            self.assertEqual(manager.items(),());self.assertEqual(self.fake.sent,[])
            result=manager.add(data)
        self.assertEqual(result['id'],identity);self.assertEqual(len(manager.items()),1)

    def test_account_change_rejects_old_group_callback_and_skips_workers(self):
        self.prepare();r=self.incoming(self.view)
        self.wx.update(wxid='wxid_different_fixture')
        with self.assertRaises(Invalid):self.manager.selected(self.identity)
        with self.assertRaises(PermissionError):self.manager.for_job(r['correlation_id'])
        with patch('real_bridge.call_bot') as remote:self.manager.tick('bridge');remote.assert_not_called()

    def test_explicit_startup_command_syncs_metadata_and_is_idempotent(self):
        self.prepare();self.root.workspaces=self.manager
        from group_workspaces import enable_on_start
        with patch('integrations.socket.getaddrinfo',side_effect=http_fixture.test_dns):
            r=enable_on_start(self.root,'200@chatroom','其他群')
            self.assertTrue(r['duplicate']);self.assertEqual(r['id'],self.identity)
            with self.assertRaises(Invalid):enable_on_start(self.root,'300@chatroom','未入群')
        self.assertTrue(self.wx.profile()['receive_enabled']);self.assertEqual(self.fake.sent,[])

    def test_daily_send_restriction_preserves_weekly_chat_and_other_group_data(self):
        self.prepare();self.root.workspaces=self.manager
        from group_workspaces import set_daily_send_group
        before=self.view.bridge.reports.profile()
        set_daily_send_group(self.root,'100@chatroom')
        self.assertTrue(self.bridge.reports.profile()['daily_send'])
        after=self.view.bridge.reports.profile();self.assertFalse(after['daily_send'])
        self.assertEqual({k:v for k,v in after.items() if k!='daily_send'},{k:v for k,v in before.items() if k!='daily_send'})
        self.assertEqual(self.view.bridge.profile()['mode'],'auto')
        with self.assertRaises(Invalid):set_daily_send_group(self.root,'999@chatroom')
        self.assertTrue(self.bridge.reports.profile()['daily_send']);self.assertFalse(self.view.bridge.reports.profile()['daily_send'])


class GroupHttpTests(unittest.TestCase):
    setUpClass=classmethod(http_fixture.ConnectionTests.setUpClass.__func__)
    setUp=http_fixture.ConnectionTests.setUp
    tearDown=http_fixture.ConnectionTests.tearDown
    request=http_fixture.ConnectionTests.request
    login=http_fixture.ConnectionTests.login
    configure=http_fixture.ConnectionTests.configure

    def prepare(self):
        self.configure(callback=True)
        server=self.server;self.fake=FakeNative();self.fake.online=True;self.fake.state='succeeded'
        server.wechat=NativeWeChatConnection(self.db,self.svc,self.fake)
        server.wechat.update(wxid='wxid_fixture',nickname='fixture',expected_group='AI机器人测试群',state='online',last_verified=time.time())
        server.wechat.sync_groups();server.wechat.select_group(dict(group_id='100@chatroom',confirmed=True))
        server.bridge=RealBotBridge(self.db,server.connections,server.wechat);self.svc.real_bridge=server.bridge
        with self.db.tx() as c:c.execute('INSERT INTO connection_tests VALUES(?,?,?,?,?,?,?,?,?)',
            (str(uuid.uuid4()),server.connections.fingerprint(),'received','synthetic','ok','',now(),now(),time.time()+1800))
        server.workspaces=GroupWorkspaces(server,receiver_restored=True);self.addCleanup(server.workspaces.close)
        with patch('integrations.socket.getaddrinfo',side_effect=http_fixture.test_dns):
            code,r,_=self.request('/api/workspaces/add',dict(group_id='200@chatroom',name='其他群',features='all',confirmed=True))
        self.assertEqual(code,200,r);self.identity=r['id'];self.prefix='/api/workspaces/'+self.identity
        self.view=server.workspaces.selected(self.identity)

    def test_auth_csrf_unknown_scope_and_global_settings_boundary(self):
        self.assertEqual(self.request('/api/workspaces')[0],403)
        self.assertEqual(self.request('/api/workspaces/add',{})[0],403)
        self.prepare()
        self.assertEqual(self.request(self.prefix+'/context')[0],200)
        self.assertEqual(self.request(self.prefix+'/context/config',{}, {'X-CSRF-Token':''})[0],403)
        self.assertEqual(self.request(self.prefix+'/login',{})[0],400)
        self.assertEqual(self.request(self.prefix+'/settings',{})[0],400)
        self.assertEqual(self.request('/api/workspaces/'+str(uuid.uuid4())+'/state')[0],400)
        self.assertEqual(self.request(self.prefix+'/state')[1]['wechat']['target'],'200@chatroom')
        self.assertEqual(self.request('/api/state')[1]['wechat']['target'],'100@chatroom')
        cookie=self.cookie;self.cookie=''
        self.assertEqual(self.request(self.prefix+'/media')[0],403);self.cookie=cookie

    def test_public_callback_and_media_dispatch_use_job_token_not_selected_ui(self):
        self.prepare();v=self.view
        result=v.service.incoming(dict(external_id='fixture-media-job',account_id=ACCOUNT,group_id='wechat:200@chatroom',sender_id='member',type='text',text='画图',mentioned=True,is_self=False,origin='user',timestamp=now()),trusted_reference=True)
        requests=[]
        with patch('real_bridge.call_bot',side_effect=lambda r,*a,**kw:requests.append(r)):v.bridge.tick()
        self.assertEqual(len(requests),1);req=requests[0];authorization='Bearer '+req['callback_token']
        self.assertEqual(self.request('/api/bridge/media-authorize/'+req['correlation_id'],headers={'Authorization':authorization})[0],200)
        self.assertEqual(self.request('/api/bridge/media-authorize/'+req['correlation_id'],headers={'Authorization':'Bearer wrong'})[0],403)
        code,_,_=self.request('/api/bridge/result',{'correlation_id':req['correlation_id'],'text':'secondary result'},headers={'Authorization':authorization})
        self.assertEqual(code,200)
        self.assertEqual(v.store.rows('SELECT state FROM real_bot_jobs')[0]['state'],'received')
        self.assertEqual(self.db.rows('SELECT * FROM real_bot_jobs'),[])
        self.assertEqual(self.request(self.prefix+'/media/draft/'+str(uuid.uuid4()))[0],400)


if __name__=='__main__':unittest.main()
