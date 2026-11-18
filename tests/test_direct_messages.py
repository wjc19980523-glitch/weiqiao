"""Private chat: isolated stores and fake native transport; no live sends."""
import json
import time
import threading
import unittest
import uuid
from datetime import datetime, timedelta
from unittest.mock import patch

from agent_wechat import normalize_native_message
from agent_wechat import AgentWeChatAdapter
from db import now
from group_workspaces import GroupWorkspaces
from schedule_parser import TZ
from integrations import Invalid
import test_connection_setup as fixture
import test_platform as http_helpers
from test_grok_input import read_full
from wechat import ACCOUNT


class DirectMessageTests(unittest.TestCase):
    request=http_helpers.PlatformTests.request
    def setUp(self):
        self.fx=fixture.SetupTests();self.fx.setUp();self.addCleanup(self.fx.tearDown)
        self.s=self.fx.server;self.fake=self.fx.fake;self.fx.login()
        self.fx.setup.select_group({'group_id':'100@chatroom','confirmed':True});self.fx.configure()
        with self.s.store.tx() as c:
            c.execute('INSERT INTO connection_tests VALUES(?,?,?,?,?,?,?,?,?)',
                (str(uuid.uuid4()),self.fx.conn.fingerprint(),'received','fixture','fixture','',now(),now(),time.time()+1800))
        self.s.bridge.core_features.reconcile(force=True)
        self.contacts={p:{'id':p,'name':p,'nickname':p,'remark':''} for p in ['wxid_me','wxid_other']}
        def contact(peer):
            if peer not in self.contacts:raise Invalid('Not a personal contact')
            return self.contacts[peer]
        self.fake.contact=contact
        self.fake.contacts=lambda query:{'items':list(self.contacts.values()),'more':False}

    def enroll(self,peer='wxid_me'):
        r=self.s.workspaces.add_direct({'contact_id':peer,'confirmed':True})
        v=self.s.workspaces.selected(r['id'])
        if v.bridge.submit_pool:v.bridge.submit_pool.shutdown(wait=True);v.bridge.submit_pool=None
        return r['id'],v

    def incoming(self,v,text='你好，不带艾特',**changes):
        p=v.wechat.profile()
        m=dict(external_id=str(uuid.uuid4()),account_id=ACCOUNT,group_id='wechat:'+p['target'],sender_id=p['target'],
            type='text',text=text,mentioned=False,is_self=False,origin='user',timestamp=now())
        m.update(changes)
        return v.service.incoming(m,trusted_reference=True)

    def submit(self,v):
        requests=[]
        with patch('real_bridge.call_bot',side_effect=lambda req,*a,**kw:requests.append(req)):v.bridge.tick()
        self.assertEqual(len(requests),1)
        return requests[0]

    def native(self,peer,sender=None,direction='incoming',stamp=None):
        return dict(id='native-1',accountId='console-test',threadId=peer,serverId='1234567',senderId=sender or peer,
            direction=direction,type=1,body='你好',createdAt=stamp or now(),mentions={'state':'unknown'})

    def test_direct_normalization_validates_peer_thread_self_and_time(self):
        msg=self.native('wxid_me')
        r=normalize_native_message(msg,'wxid_fixture','wxid_me',0,direct=True)
        self.assertFalse(r['mentioned']);self.assertFalse(r['is_self'])
        self.assertIsNone(normalize_native_message(dict(msg,threadId='wxid_other'),'wxid_fixture','wxid_me',0,direct=True))
        with self.assertRaises(Invalid):normalize_native_message(dict(msg,senderId='wxid_other'),'wxid_fixture','wxid_me',0,direct=True)
        with self.assertRaises(Invalid):normalize_native_message(msg,'wxid_fixture','wxid_me',0)
        own=normalize_native_message(self.native('wxid_me','wxid_fixture','outgoing'),'wxid_fixture','wxid_me',0,direct=True)
        self.assertTrue(own['is_self'])
        self.assertIsNone(normalize_native_message(msg,'wxid_fixture','wxid_me',time.time()+1,direct=True))

    def test_enrollment_is_explicit_contact_bound_and_group_is_unchanged(self):
        before=self.s.wechat.profile()
        for peer,confirmed in [('wxid_fixture',True),('gh_unknown',True),('100@chatroom',True),('wxid_me',False)]:
            with self.assertRaises(Invalid):self.s.workspaces.add_direct({'contact_id':peer,'confirmed':confirmed})
        identity,v=self.enroll()
        self.assertTrue(self.s.workspaces.add_direct({'contact_id':'wxid_me','confirmed':True})['duplicate'])
        self.assertEqual(self.s.wechat.profile(),before)
        self.assertEqual(v.wechat.profile()['target_kind'],'direct')
        self.assertTrue(v.bridge.core_features.bot_ready)
        self.assertTrue(v.bridge.reminders.profile()['enabled'])
        self.assertEqual(v.store.rows('SELECT * FROM sessions'),[])
        self.assertEqual(v.store.rows('SELECT * FROM admin'),[])
        self.assertEqual(self.fake.sent,[])
        self.assertNotIn(identity,[x['workspace_id'] for x in self.s.personal_reports.snapshot()['groups']])

    def test_no_mention_required_and_only_grok_result_is_delivered_once(self):
        identity,v=self.enroll();self.incoming(v)
        self.assertEqual(self.fake.sent,[])
        req=self.submit(v);full=read_full(v.bridge,req)
        self.assertEqual(full['payload']['conversation'],{'type':'direct','peer_id':'wxid_me'})
        self.assertIn('你好，不带艾特',json.dumps(full,ensure_ascii=False))
        self.assertEqual(self.fake.sent,[])
        result={'correlation_id':req['correlation_id'],'text':'这是 Grok 的回复'}
        v.bridge.receive_result(result,'Bearer '+req['callback_token']);v.bridge.tick();v.bridge.tick()
        self.assertEqual(len(self.fake.sent),1)
        self.assertEqual(self.fake.sent[0][2:4],('wxid_me','这是 Grok 的回复'))
        self.incoming(v,'自己的消息',sender_id='wxid_fixture',is_self=True,origin='bot')
        self.assertEqual(len(v.store.rows('SELECT * FROM real_bot_jobs')),1)
        self.assertEqual(self.s.workspaces.for_job(req['correlation_id']),v.bridge)

    def test_context_tools_and_credentials_do_not_cross_private_conversations(self):
        _,a=self.enroll('wxid_me');_,b=self.enroll('wxid_other')
        self.incoming(a,'ONLY_A_PRIVATE');self.incoming(b,'ONLY_B_PRIVATE')
        ra=self.submit(a);rb=self.submit(b)
        full=read_full(a.bridge,ra)
        self.assertNotIn('ONLY_B_PRIVATE',json.dumps(full))
        self.assertNotIn('ONLY_A_PRIVATE',json.dumps(read_full(b.bridge,rb)))
        with self.assertRaises(PermissionError):a.bridge.tools.call(ra['correlation_id'],'Bearer '+rb['callback_token'],{'tool':'task.read','arguments':{'page':0}})
        with self.assertRaises(PermissionError):a.bridge.receive_result({'correlation_id':ra['correlation_id'],'text':'wrong'},'Bearer '+rb['callback_token'])
        self.assertEqual(self.fake.sent,[])

    def test_native_event_collection_does_not_import_unselected_contacts(self):
        _,a=self.enroll();_,b=self.enroll('wxid_other')
        for n,peer in enumerate(['wxid_me','wxid_other','wxid_unselected']):
            mid='native-'+str(n);self.fake.message_data[mid]=dict(self.native(peer),id=mid,serverId=str(12340+n))
            self.fake.events_data.append({'cursor':str(n+1),'kind':'message.committed','data':{'messageId':mid,'threadId':peer,'origin':'live'}})
        for _ in range(2):
            for v in [a,b]:v.wechat.next_poll=0;v.wechat.tick()
        self.assertEqual([x['sender_id'] for x in a.store.rows('SELECT * FROM messages')],['wxid_me'])
        self.assertEqual([x['sender_id'] for x in b.store.rows('SELECT * FROM messages')],['wxid_other'])
        self.assertEqual(len(a.store.rows('SELECT * FROM real_bot_jobs')),1)
        self.assertEqual(self.s.store.rows('SELECT * FROM messages'),[])

    def test_stop_revokes_inflight_result_and_old_worker_cannot_reenable(self):
        identity,v=self.enroll();self.incoming(v);req=self.submit(v)
        self.s.workspaces.stop_direct({'id':identity,'confirmed':True})
        v.bridge.core_features.reconcile(force=True);v.wechat.next_poll=0;v.wechat.tick();v.bridge.tick()
        self.assertFalse(v.wechat.profile()['receive_enabled'])
        self.assertFalse(v.bridge.core_features.bot_ready)
        with self.assertRaises(PermissionError):v.bridge.receive_result({'correlation_id':req['correlation_id'],'text':'late'},'Bearer '+req['callback_token'])
        with self.assertRaises(PermissionError):self.s.workspaces.for_job(req['correlation_id'])
        self.assertEqual(self.fake.sent,[])
        again,w=self.enroll();self.assertEqual(again,identity)
        self.assertEqual(len(w.store.rows('SELECT * FROM messages')),1)
        with self.assertRaises(PermissionError):w.bridge.receive_result({'correlation_id':req['correlation_id'],'text':'old'},'Bearer '+req['callback_token'])

    def test_restart_preserves_authorized_scope_and_history(self):
        identity,v=self.enroll();self.incoming(v,'remember me')
        other=GroupWorkspaces(self.s,receiver_restored=True);self.addCleanup(other.close)
        resumed=other.selected(identity)
        self.assertEqual(resumed.wechat.profile()['target'],'wxid_me')
        self.assertTrue(resumed.wechat.profile()['direct_enabled'])
        self.assertEqual(resumed.store.rows('SELECT text FROM messages')[0]['text'],'remember me')
        self.assertEqual(self.fake.sent,[])

    def test_groups_still_require_mentions(self):
        p=self.s.wechat.profile()
        r=self.s.service.incoming(dict(external_id=str(uuid.uuid4()),account_id=ACCOUNT,group_id='wechat:'+p['target'],sender_id='wxid_me',
            type='text',text='group without mention',mentioned=False,is_self=False,origin='user',timestamp=now()),trusted_reference=True)
        self.assertEqual(self.s.store.rows('SELECT * FROM real_bot_jobs'),[])

    def bind_report_sources(self, ids, peer='wxid_me'):
        self.s.personal_reports.configure(dict(enabled=True, recipient_id=peer, workspace_ids=ids,
                                               daily_time='09:00', confirmed=True))

    def test_owner_requests_group_todos_by_private_message(self):
        _, owner = self.enroll()
        _, other = self.enroll('wxid_other')
        second_id = self.s.workspaces.add(dict(group_id='200@chatroom', name='其他群', features='chat', confirmed=True))['id']
        second = self.s.workspaces.selected(second_id)
        self.bind_report_sources(['primary', second_id])
        self.incoming(self.s, '我今天要交报价', sender_id='wxid_me')
        self.incoming(second, '明天订会议室', sender_id='wxid_other')
        self.incoming(second, '仅昨天出现', sender_id='wxid_other',
                      timestamp=(datetime.now(TZ)-timedelta(days=1)).isoformat())
        self.incoming(other, '群聊待办')
        ordinary = read_full(other.bridge, self.submit(other))
        self.assertNotIn('我今天要交报价', json.dumps(ordinary, ensure_ascii=False))
        self.assertNotIn('groups', ordinary['payload'])
        self.incoming(owner, '群聊代办')
        request = self.submit(owner)
        full = read_full(owner.bridge, request)
        self.assertEqual(full['kind'], 'chat')
        self.assertNotIn('scheduler_contract', full['payload'])
        self.assertNotIn('tool_contract', full)
        groups = full['payload']['groups']
        messages = [m for group in groups for m in group['messages']]
        self.assertCountEqual([m['text'] for m in messages], ['我今天要交报价', '明天订会议室'])
        self.assertEqual(next(m for m in messages if m['text']=='我今天要交报价')['speaker'], '你')
        result = {'correlation_id':request['correlation_id'], 'text':'报价群：今天交报价。讨论群：明天订会议室。'}
        owner.bridge.receive_result(result, 'Bearer '+request['callback_token'])
        owner.bridge.tick()
        owner.bridge.receive_result(result, 'Bearer '+request['callback_token'])
        owner.bridge.tick()
        self.assertEqual([send[2:4] for send in self.fake.sent], [('wxid_me', result['text'])])
        self.bind_report_sources(['primary'])
        self.incoming(owner, '群聊待办')
        payload = read_full(owner.bridge, self.submit(owner))['payload']
        self.assertEqual(len(payload['groups']), 1)
        self.assertNotIn('明天订会议室', json.dumps(payload, ensure_ascii=False))
        self.bind_report_sources(['primary',second_id])
        self.incoming(owner, '昨天的群聊待办')
        payload = read_full(owner.bridge, self.submit(owner))['payload']
        self.assertEqual([m['text'] for g in payload['groups'] for m in g['messages']], ['仅昨天出现'])

    def test_private_todo_revocation_blocks_pending_snapshot_callback_and_delivery(self):
        _, owner = self.enroll()
        self.bind_report_sources(['primary'])
        self.incoming(self.s, '只用于私聊的资料', sender_id='wxid_me')
        self.incoming(owner, '群聊待办')
        req = self.submit(owner)
        self.bind_report_sources(['primary'], 'wxid_other')
        with self.assertRaises(PermissionError):
            read_full(owner.bridge, req)
        with self.assertRaises(PermissionError):
            owner.bridge.receive_result({'correlation_id':req['correlation_id'],'text':'过期'},'Bearer '+req['callback_token'])
        self.bind_report_sources(['primary'])
        self.incoming(owner, '群聊待办')
        req = self.submit(owner)
        owner.bridge.receive_result({'correlation_id':req['correlation_id'],'text':'不应发送'},'Bearer '+req['callback_token'])
        self.bind_report_sources(['primary'], 'wxid_other')
        owner.bridge.tick()
        self.assertEqual(self.fake.sent, [])

    def test_natural_group_questions_in_owner_dm_use_only_requested_sources(self):
        _, owner = self.enroll()
        second = self.s.workspaces.add(dict(group_id='200@chatroom', name='其他群', features='chat', confirmed=True))['id']
        self.bind_report_sources(['primary', second])
        self.incoming(self.s, '今天要整理报价单', sender_id='wxid_me')
        self.incoming(self.s.workspaces.selected(second), '只属于第二个群', sender_id='wxid_other')
        for question, expected, period in [
            ('我新增加了功能 现在你能读取我群聊记录并整理待办事项给我吗', 2, 'today'),
            ('去看看群聊情况', 2, 'today'),
            ('最近群里发生了什么？', 2, 'recent'),
            ('你应该还在另外两个群里 比如说“AI机器人测试群” 这里面的记录你能读取吗', 1, 'today'),
            ('看看未配置的销售群聊了什么', 0, 'today'),
            ('帮我看看“AI机器人测试群二群”的情况', 0, 'today'),
        ]:
            with self.subTest(question=question):
                self.incoming(owner, question)
                req = self.submit(owner)
                payload = read_full(owner.bridge, req)['payload']
                self.assertEqual((len(payload['groups']),payload['period']), (expected,period))
                self.assertEqual(payload['scope_unmatched'], expected == 0)
                if expected == 1:
                    self.assertIn('今天要整理报价单', json.dumps(payload['groups'],ensure_ascii=False))
                    self.assertNotIn('只属于第二个群', json.dumps(payload,ensure_ascii=False))
                owner.bridge.receive_result({'correlation_id':req['correlation_id'],'text':'已按范围整理'},'Bearer '+req['callback_token'])
                owner.bridge.tick()
        self.assertTrue(all(send[2]=='wxid_me' for send in self.fake.sent))
        self.incoming(owner,'明天早上提醒我看看群聊情况')
        payload = read_full(owner.bridge,self.submit(owner))['payload']
        self.assertNotIn('groups', payload)
        self.assertIn('scheduler_contract', payload)

    def test_private_catchup_progress_requires_successful_delivery(self):
        _, owner = self.enroll()
        self.bind_report_sources(['primary'])
        self.incoming(self.s, '第一件事', sender_id='wxid_me')
        self.incoming(owner, '我错过了什么？')
        first = self.submit(owner)
        self.incoming(owner, '我错过了什么')
        second = self.submit(owner)
        for req in (first, second):
            payload = read_full(owner.bridge, req)['payload']
            self.assertEqual([m['text'] for m in payload['groups'][0]['messages']], ['第一件事'])
        owner.bridge.receive_result({'correlation_id':second['correlation_id'],'text':'第一件事'},'Bearer '+second['callback_token'])
        owner.bridge.tick()
        self.incoming(self.s, '第二件事', sender_id='wxid_me')
        self.incoming(owner, '我错过了什么')
        payload = read_full(owner.bridge, self.submit(owner))['payload']
        self.assertEqual([m['text'] for m in payload['groups'][0]['messages']], ['第二件事'])

    def test_empty_private_catchup_retains_position_across_restart(self):
        identity, owner = self.enroll()
        self.bind_report_sources(['primary'])
        self.incoming(owner, '我错过了什么')
        req = self.submit(owner)
        self.assertEqual(read_full(owner.bridge, req)['payload']['groups'][0]['messages'], [])
        owner.bridge.receive_result({'correlation_id':req['correlation_id'],'text':'没有新增讨论'},'Bearer '+req['callback_token'])
        owner.bridge.tick()
        resumed = GroupWorkspaces(self.s, receiver_restored=True)
        self.addCleanup(resumed.close)
        owner = resumed.selected(identity)
        owner.bridge.submit_pool.shutdown(wait=True)
        owner.bridge.submit_pool = None
        owner.bridge.core_features.prepare_receive()
        self.incoming(self.s, '空清单之后的待办', sender_id='wxid_me')
        self.incoming(owner, '我错过了什么', timestamp=(datetime.now(TZ)+timedelta(days=2)).isoformat())
        payload = read_full(owner.bridge, self.submit(owner))['payload']
        self.assertEqual([m['text'] for m in payload['groups'][0]['messages']], ['空清单之后的待办'])

    def test_private_reminders_are_confirmed_and_executed_by_grok_in_same_chat(self):
        _,v=self.enroll();command='10秒后提醒我喝水';self.incoming(v,command);req=self.submit(v)
        v.bridge.receive_result({'correlation_id':req['correlation_id'],'text':json.dumps({'schedule_action':{'action':'create','command':command}})},'Bearer '+req['callback_token'])
        v.bridge.tick();self.assertEqual(self.fake.sent,[])
        confirm=self.submit(v);payload=read_full(v.bridge,confirm)['payload']
        self.assertTrue(payload['task_result']['success']);self.assertEqual(payload['conversation']['type'],'direct')
        ack='Grok 已确认提醒 '+payload['task_result']['code']
        v.bridge.receive_result({'correlation_id':confirm['correlation_id'],'text':ack},'Bearer '+confirm['callback_token']);v.bridge.tick()
        with patch('time.time',return_value=time.time()+12):
            v.bridge.reminders.tick();due=self.submit(v)
            self.assertIn('scheduled_execution',due)
            self.assertEqual(read_full(v.bridge,due)['payload']['conversation']['peer_id'],'wxid_me')
            v.bridge.receive_result({'correlation_id':due['correlation_id'],'text':'Grok 提醒喝水'},'Bearer '+due['callback_token']);v.bridge.tick()
        self.assertEqual([x[2:4] for x in self.fake.sent],[('wxid_me',ack),('wxid_me','Grok 提醒喝水')])

    def test_private_send_uses_personal_contact_and_exact_destination_receipt(self):
        adapter=AgentWeChatAdapter(self.fx.directory)
        account={'ownUsername':'wxid_fixture','authenticated':True,'connection':'online'}
        receipt={'id':'send-direct','accountId':'console-test','destination':'wxid_me','state':'accepted','serverId':'7654321'}
        with patch.object(adapter,'contact',return_value=self.contacts['wxid_me']) as contact,patch.object(adapter,'account',return_value=account),patch.object(adapter,'request',return_value=receipt) as request:
            self.assertEqual(adapter.send('text','wxid_fixture','wxid_me','hello','unique-key'),'7654321')
            contact.assert_called_once_with('wxid_me')
            self.assertEqual(request.call_args.args[2],{'threadId':'wxid_me','text':'hello'})
            self.assertEqual(request.call_args.kwargs['key'],'unique-key')
            request.return_value=dict(receipt,destination='wxid_other')
            with self.assertRaises(Invalid):adapter.send('text','wxid_fixture','wxid_me','hello','another-key')
        with self.assertRaises(Invalid):adapter.send('text','wxid_fixture','wxid_fixture','hello','key')

    def test_private_routes_require_login_csrf_and_never_join_report_sources(self):
        self.server=self.s;self.cookie='';self.csrf='';self.password='isolated-private-tests-password'
        thread=threading.Thread(target=self.s.serve_forever,daemon=True);thread.start()
        try:
            self.assertEqual(self.request('/api/direct-messages/contacts?search=me')[0],403)
            http_helpers.PlatformTests.login(self)
            self.assertEqual(self.request('/api/direct-messages/add',{'contact_id':'wxid_me','confirmed':True},headers={'X-CSRF-Token':'wrong'})[0],403)
            code,contacts,_=self.request('/api/direct-messages/contacts?search=me');self.assertEqual(code,200);self.assertEqual(len(contacts['items']),2)
            code,result,_=self.request('/api/direct-messages/add',{'contact_id':'wxid_me','confirmed':True});self.assertEqual(code,200,result)
            prefix='/api/workspaces/'+result['id']
            code,state,_=self.request(prefix+'/state');self.assertEqual(code,200);self.assertEqual(state['wechat']['target_kind'],'direct')
            self.assertEqual(self.request(prefix+'/real-reports')[0],400)
            self.assertNotIn(result['id'],[x['workspace_id'] for x in self.request('/api/personal-reports')[1]['groups']])
            self.assertEqual(self.request('/api/direct-messages/stop',{'id':result['id'],'confirmed':True})[0],200)
        finally:self.s.shutdown();thread.join(3)


if __name__=='__main__':unittest.main()
