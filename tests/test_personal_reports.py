"""Private daily delivery uses only isolated stores and fake contacts/receipts."""
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from integrations import Invalid
from real_bridge import RealBotBridge
from personal_reports import PersonalReportSettings,KIND
from agent_wechat import AgentWeChatAdapter,PREFIX
from wechat import ProtocolError
import test_reminders as base
import test_real_bridge as fixtures
from test_report_images import CONTENT


class PersonalReportTests(unittest.TestCase):
    setUpNative=fixtures.RealBridgeTests.setUp
    connect=fixtures.RealBridgeTests.connect
    ready=fixtures.RealBridgeTests.ready
    incoming=base.ReminderTests.incoming
    advance=base.ReminderTests.advance
    submit=fixtures.RealBridgeTests.submit
    callback=fixtures.RealBridgeTests.callback

    def setUp(self):
        base.ReminderTests.setUp(self)
        self.root=SimpleNamespace(store=self.db,wechat=self.wx,bridge=self.bridge,connections=self.conn,
            workspaces=SimpleNamespace(items=lambda:()))
        self.manager=PersonalReportSettings(self.root);self.personal=self.bridge.personal
        self.fake.contact=lambda identity:{'id':identity,'name':'我的另一个微信','nickname':'个人账号','remark':'我的另一个微信'}
        self.fake.contacts=lambda query:{'items':[self.fake.contact('wxid_recipient')],'more':False}
        self.uploads=[];self.private_sends=[];self.receipt=None
        def upload(data):self.uploads.append(data);return 'private-image-source'
        def send(wxid,target,source,key):
            self.private_sends.append((wxid,target,source,key))
            self.receipt={'id':'private-native-job','accountId':'console-test','kind':'send','sourceId':source,'threadId':target,
                'state':'accepted','serverMessageId':'888888','result':{'uploadReadbackVerified':True}}
            return dict(self.receipt)
        self.fake.upload_image=upload;self.fake.start_contact_image=send
        self.fake.image_job=lambda *args:dict(self.receipt)
        def render(directory,identity,*args,**kwargs):
            path=Path(directory)/'report-images'/(identity+'.jpg');path.parent.mkdir(exist_ok=True)
            data=b'\xff\xd8synthetic-private-daily\xff\xd9';path.write_bytes(data)
            return {'name':path.name,'sha256':hashlib.sha256(data).hexdigest()}
        renderer=patch('personal_reports.render_image',side_effect=render);renderer.start();self.addCleanup(renderer.stop)

    def configure(self,**changes):
        d={'enabled':True,'recipient_id':'wxid_recipient','workspace_ids':['primary'],'daily_time':'10:01','confirmed':True};d.update(changes)
        return self.manager.configure(d)

    def source(self):
        self.incoming('昨天的群聊：确认周三交付',mentioned=False,timestamp='2026-11-15T12:00:00+08:00')
        self.incoming('其他群的秘密',mentioned=False,group_id='wechat:200@chatroom',timestamp='2026-11-15T12:00:00+08:00')
        self.incoming('今天的聊天',mentioned=False)

    def due(self):self.advance(60);self.personal.admit()

    def test_disabled_default_and_save_does_not_send_or_change_group_reports(self):
        original=self.bridge.reports.profile();self.source();self.personal.admit()
        self.assertEqual(self.manager.snapshot()['history'],[])
        self.configure();self.personal.admit();self.assertEqual(self.private_sends,[])
        self.assertEqual(self.bridge.reports.profile(),original)
        self.assertEqual(self.manager.snapshot()['config']['recipient']['id'],'wxid_recipient')

    def test_daily_full_flow_filters_source_and_sends_only_to_selected_contact(self):
        self.source();self.configure();self.due();req=self.submit()
        self.assertEqual(req['kind'],'report_daily')
        self.assertEqual([x['text'] for x in json.loads(req['text'])['messages']],['昨天的群聊：确认周三交付'])
        self.assertNotIn('wxid_recipient',req['text'])
        self.callback(req,json.dumps(CONTENT));self.bridge.tick();self.bridge.tick();self.bridge.tick()
        self.assertEqual(len(self.private_sends),1);self.assertEqual(self.private_sends[0][1],'wxid_recipient')
        self.assertEqual(self.fake.sent,[])
        self.assertEqual(self.manager.snapshot()['history'][0]['state'],'sent')
        self.personal.admit();self.personal.tick();self.assertEqual(len(self.private_sends),1)
        self.assertEqual(self.db.rows("SELECT id FROM messages WHERE direction='out'"),[])

    def test_empty_day_does_not_call_bot_or_send(self):
        self.configure();self.due()
        self.assertEqual(self.db.rows('SELECT id FROM real_bot_jobs'),[])
        self.assertEqual(self.manager.snapshot()['history'][0]['state'],'empty')

    def test_contact_or_group_change_cancels_pending_result(self):
        self.source();self.configure();self.due();req=self.submit()
        self.configure(recipient_id='wxid_different')
        with self.assertRaises(Invalid):self.callback(req,json.dumps(CONTENT))
        self.bridge.tick();self.assertEqual(self.private_sends,[])
        self.assertEqual(self.manager.snapshot()['history'][0]['state'],'cancelled')

    def test_configuration_validation_and_idempotence(self):
        for change in ({'confirmed':False},{'workspace_ids':[]},{'workspace_ids':['unknown']},{'daily_time':'25:01'},{'recipient_id':'wxid_fixture'}):
            with self.subTest(change=change),self.assertRaises(Invalid):self.configure(**change)
        self.configure();revision=self.personal.policy()['revision'];self.configure();self.assertEqual(self.personal.policy()['revision'],revision)

    def test_reuses_same_day_report_without_second_cloud_request(self):
        self.source();self.configure()
        from reporting import DEFAULTS
        from test_connections import test_dns
        with patch('integrations.socket.getaddrinfo',side_effect=test_dns):
            self.bridge.reports.configure(dict(DEFAULTS,mode='auto',group_id='100@chatroom',confirmed=True,daily_send=False))
        with self.db.tx() as c:
            p=self.bridge.reports.profile(c);p.update(enabled_since=0,cursor=0);self.bridge.reports.save(c,p)
        created=self.bridge.reports.create('report_daily','2026-11-15')
        self.due();self.assertEqual(self.manager.snapshot()['history'][0]['state'],'waiting_source')
        with self.db.tx() as c:c.execute("UPDATE real_bot_jobs SET state='received',response=? WHERE id=?",(json.dumps(CONTENT),created['id']))
        self.personal.tick();job=self.db.rows('SELECT * FROM real_bot_jobs WHERE kind=?',(KIND,))[0]
        self.assertEqual(job['state'],'received');self.personal.prepare(job);self.personal.tick()
        self.assertEqual(len(self.private_sends),1)
        self.assertEqual(len(self.db.rows('SELECT * FROM real_bot_jobs')),2)
        self.assertEqual(self.requests,[])

    def test_restart_keeps_waiting_callback_and_does_not_resubmit(self):
        self.source();self.configure();self.due();req=self.submit()
        self.bridge=RealBotBridge(self.db,self.conn,self.wx);self.personal=self.bridge.personal;self.root.bridge=self.bridge
        with patch('real_bridge.call_bot') as cloud:self.bridge.tick();cloud.assert_not_called()
        self.callback(req,json.dumps(CONTENT));self.bridge.tick();self.bridge.tick()
        self.assertEqual(len(self.private_sends),1)

    def test_uncertain_send_never_retries_after_restart(self):
        self.source();self.configure();self.due();req=self.submit();self.callback(req,json.dumps(CONTENT));self.bridge.tick()
        def timeout(*args):self.private_sends.append(args);raise TimeoutError()
        self.fake.start_contact_image=timeout;self.bridge.tick();self.bridge.tick()
        self.assertEqual(self.manager.snapshot()['history'][0]['state'],'uncertain')
        restarted=RealBotBridge(self.db,self.conn,self.wx);restarted.personal.tick()
        self.assertEqual(len(self.private_sends),1)

    def test_disabling_after_render_stops_private_delivery(self):
        self.source();self.configure();self.due();req=self.submit();self.callback(req,json.dumps(CONTENT));self.bridge.tick()
        self.configure(enabled=False);self.bridge.tick();self.assertEqual(self.private_sends,[])

    def test_late_restart_marks_missed_day_without_flooding(self):
        self.source();self.configure();self.advance(7*3600);self.personal.admit()
        self.assertEqual(self.manager.snapshot()['history'][0]['state'],'expired')
        self.assertEqual(self.db.rows('SELECT * FROM real_bot_jobs'),[])

    def test_two_source_groups_share_settings_but_keep_separate_jobs(self):
        from group_workspaces import GroupWorkspaces
        from test_connections import test_dns
        self.root.workspaces=GroupWorkspaces(self.root,receiver_restored=True)
        self.addCleanup(self.root.workspaces.close)
        with patch('integrations.socket.getaddrinfo',side_effect=test_dns):
            added=self.root.workspaces.add({'group_id':'200@chatroom','name':'其他群','features':'chat','confirmed':True})
        child=self.root.workspaces.selected(added['id'])
        child.service.incoming({'external_id':'second-private-source','account_id':'wechat-pending','group_id':'wechat:200@chatroom',
            'sender_id':'second-member','type':'text','text':'第二个群昨日内容','mentioned':False,'is_self':False,'origin':'user',
            'timestamp':'2026-11-15T14:00:00+08:00'},trusted_reference=True)
        self.source();self.configure(workspace_ids=['primary',added['id']]);self.due()
        child.wechat.update(last_verified=self.clock,state='online');child.bridge.personal.admit()
        rootjobs=self.db.rows('SELECT context FROM real_bot_jobs WHERE kind=?',(KIND,))
        childjobs=child.store.rows('SELECT context FROM real_bot_jobs WHERE kind=?',(KIND,))
        self.assertEqual(len(rootjobs),1);self.assertEqual(len(childjobs),1)
        self.assertNotIn('第二个群昨日内容',rootjobs[0]['context']);self.assertNotIn('昨天的群聊',childjobs[0]['context'])
        self.assertEqual(len(self.manager.snapshot()['history']),2)
        self.configure(workspace_ids=['primary'])
        self.assertEqual(child.store.rows('SELECT state FROM personal_report_runs')[0]['state'],'cancelled')

    def test_submitted_image_only_polls_after_restart_and_validates_recipient(self):
        self.source();self.configure();self.due();req=self.submit();self.callback(req,json.dumps(CONTENT));self.bridge.tick()
        original=self.fake.start_contact_image
        def queued(*args):
            original(*args);self.receipt.update(state='queued',serverMessageId=None,result={});return dict(self.receipt)
        self.fake.start_contact_image=queued;self.bridge.tick()
        self.assertEqual(self.manager.snapshot()['history'][0]['state'],'image_sending')
        self.bridge=RealBotBridge(self.db,self.conn,self.wx);self.root.bridge=self.bridge
        self.receipt.update(state='accepted',threadId='wxid_wrong',serverMessageId='888888',result={'uploadReadbackVerified':True})
        self.bridge.personal.tick();self.assertEqual(self.manager.snapshot()['history'][0]['state'],'image_sending')
        self.receipt['threadId']='wxid_recipient';self.bridge.personal.tick()
        self.assertEqual(self.manager.snapshot()['history'][0]['state'],'sent');self.assertEqual(len(self.private_sends),1)

    def test_queued_image_receipt_expires_even_if_polling_keeps_succeeding(self):
        self.source();self.configure();self.due();req=self.submit();self.callback(req,json.dumps(CONTENT));self.bridge.tick()
        original=self.fake.start_contact_image
        def queued(*args):
            original(*args);self.receipt.update(state='queued',serverMessageId=None,result={});return dict(self.receipt)
        self.fake.start_contact_image=queued;self.bridge.tick();self.advance(3601);self.bridge.personal.tick()
        self.assertEqual(self.manager.snapshot()['history'][0]['state'],'uncertain');self.assertEqual(len(self.private_sends),1)


class ContactContractTests(unittest.TestCase):
    def setUp(self):self.adapter=AgentWeChatAdapter(Path('.'))

    def test_search_and_identity_validation(self):
        item={'id':'wxid_peer','username':'wxid_peer','displayName':'收件人','classification':{'category':'unknown','namespace':'wechat'}}
        with patch.object(self.adapter,'request',return_value={'items':[item],'nextCursor':None}) as req:
            self.assertEqual(self.adapter.contacts('收件人')['items'][0]['id'],'wxid_peer')
            method,path=req.call_args.args;self.adapter._route(method,path,False)
        for bad in (dict(item,id='123@chatroom'),dict(item,username='wrong')):
            with self.assertRaises(ProtocolError):self.adapter.contact_record(bad)
        with patch.object(self.adapter,'request',return_value=dict(item,id='wxid_wrong',username='wxid_wrong')):
            with self.assertRaises(ProtocolError):self.adapter.contact('wxid_peer')

    def test_private_image_verifies_contact_account_and_receipt(self):
        receipt={'id':'job-id','accountId':'console-test','kind':'send','sourceId':'source','threadId':'wxid_peer','state':'queued'}
        with patch.object(self.adapter,'contact',return_value={'id':'wxid_peer'}),patch.object(self.adapter,'account',return_value={'authenticated':True,'connection':'online','ownUsername':'wxid_self'}),patch.object(self.adapter,'request',return_value=receipt) as req:
            self.adapter.start_contact_image('wxid_self','wxid_peer','source','stable-key')
            self.assertEqual(req.call_args.args[2]['threadId'],'wxid_peer')
            with self.assertRaises(Invalid):self.adapter.start_contact_image('wxid_self','100@chatroom','source','stable-key')
            with self.assertRaises(Invalid):self.adapter.start_contact_image('wxid_self','wxid_self','source','stable-key')
            with self.assertRaises(Invalid):self.adapter.start_image('wxid_self','wxid_peer','source','stable-key')


if __name__=='__main__':unittest.main()
