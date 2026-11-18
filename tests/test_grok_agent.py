import json
import unittest
from unittest.mock import patch
from bot_preferences import DEFAULT
from db import now
from integrations import Invalid
from real_bridge import RealBotBridge
from grok_task_fixture import GrokTaskFixture
import test_reminders as base
import test_real_bridge as fixtures

class GrokAgentTests(GrokTaskFixture,unittest.TestCase):
    setUp=base.ReminderTests.setUp
    setUpNative=fixtures.RealBridgeTests.setUp
    connect=fixtures.RealBridgeTests.connect
    ready=fixtures.RealBridgeTests.ready
    enable=base.ReminderTests.enable
    incoming=base.ReminderTests.incoming
    advance=base.ReminderTests.advance

    def context_on(self):self.bridge.context.configure({'enabled':True,'documents':True,'group_id':'100@chatroom','confirmed':True})

    def test_memory_persists_without_overriding_grok_personality(self):
        p=self.bridge.preferences;p.configure(dict(DEFAULT,recent_hours=168))
        p.save_memory({'text':'项目代号是星河'})
        self.bridge=RealBotBridge(self.db,self.conn,self.wx);self.svc.real_bridge=self.bridge;self.rem=self.bridge.reminders;self.context_on()
        self.incoming('项目叫什么');req=self.ask_grok();body=json.loads(req['text'])
        self.assertNotIn('bot_personality',body);self.assertNotIn('persona',self.bridge.preferences.profile())
        self.assertEqual(body['long_term_context']['notes'],['项目代号是星河']);self.callback(req,'星河。');self.bridge.tick()
        self.create_task('10秒后提醒我休息');self.advance(10);due=self.due_reply('Grok：该歇歇了。')
        body=json.loads(due['text']);self.assertNotIn('bot_personality',body)
        self.assertEqual(body['group_notes']['notes'],['项目代号是星河'])

    def test_notes_cannot_cross_groups_or_account_and_remove_stops_future_use(self):
        p=self.bridge.preferences;note=p.save_memory({'text':'本群项目背景'})['memories'][0]
        self.wx.update(target='200@chatroom');self.assertEqual(p.snapshot()['memories'],[])
        p.remove_memory({'id':note['id']});self.wx.update(target='100@chatroom')
        self.assertEqual(len(p.snapshot()['memories']),1)
        self.wx.update(wxid='another-account');self.assertEqual(p.snapshot()['memories'],[])
        self.wx.update(wxid='wxid_fixture');p.remove_memory({'id':note['id']})
        self.assertEqual(json.loads(p.decorate('ordinary'))['group_notes']['notes'],[])

    def test_context_settings_have_real_limits_and_stable_member_identifiers(self):
        self.context_on();p=self.bridge.preferences
        p.configure(dict(DEFAULT,recent_hours=168,recent_messages=50))
        self.incoming('三天前的背景',mentioned=False,timestamp='2026-11-13T10:00:00+08:00',sender_id='friend')
        self.incoming('继续聊');req=self.ask_grok();body=json.loads(req['text']);key=body['messages'][0]['member_key']
        self.assertEqual(body['messages'][0]['text'],'三天前的背景');self.callback(req,'Grok 第一轮');self.bridge.tick()
        self.advance(70);self.incoming('再次追问');req=self.ask_grok()
        self.assertEqual(json.loads(req['text'])['messages'][0]['member_key'],key)
        for field,value in [('recent_hours',169),('recent_messages',20001),('summary_days',91),('persona','unknown')]:
            with self.assertRaises(Invalid):p.configure(dict(DEFAULT,**{field:value}))

    def test_recall_uses_only_prior_real_same_group_daily_summaries(self):
        p=self.bridge.preferences
        with self.db.tx() as c:
            for identity,group,wxid,period,outcome in [('good','100@chatroom','wxid_fixture','2026-11-15','sent'),
                    ('other','200@chatroom','wxid_fixture','2026-11-15','sent'),('other-account','100@chatroom','old-account','2026-11-15','sent'),
                    ('fake','100@chatroom','wxid_fixture','2026-11-14','synthetic'),('future','100@chatroom','wxid_fixture','2026-11-16','sent')]:
                c.execute('INSERT INTO real_report_runs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (identity,'report_daily',period,wxid,group,'Asia/Shanghai',now(),now(),2,2,0,'[]',0,outcome,now()))
                c.execute("INSERT INTO real_bot_jobs(id,state,kind,response) VALUES(?,'sent','report_daily',?)",(identity,'summary-'+identity))
            result=p.recall(c,self.clock)
        self.assertEqual([x['summary'] for x in result['daily_summaries']],['summary-good'])

    def test_relative_due_time_is_based_on_user_message_and_past_time_is_rejected(self):
        self.enable();start=self.clock;self.incoming('30分钟后提醒我休息');req=self.ask_grok();self.advance(90)
        self.callback(req,json.dumps({'schedule_action':{'action':'create','command':'30分钟后提醒我休息'}}));self.bridge.tick()
        self.assertEqual(self.rem.snapshot()['history'][0]['due'],start+1800)
        ack=self.ask_grok();self.callback(ack,'Grok '+self.rem.snapshot()['history'][0]['code']);self.bridge.tick()
        self.incoming('10秒后提醒我休息');req=self.ask_grok();self.advance(11)
        self.callback(req,json.dumps({'schedule_action':{'action':'create','command':'10秒后提醒我休息'}}));self.bridge.tick()
        reply=self.ask_grok();result=json.loads(reply['text'])['task_result']
        self.assertFalse(result['success']);self.assertIn('已经过去',result['reason']);self.assertEqual(self.rem.snapshot()['pending'],1)

    def test_unsaved_promise_is_not_sent_and_confirmation_requires_real_code(self):
        self.enable();self.incoming();req=self.ask_grok();self.callback(req,'已经安排好了，到点会提醒你。');self.bridge.tick()
        self.assertEqual(self.fake.sent,[]);self.assertEqual(self.rem.snapshot()['pending'],0)
        follow=self.ask_grok();self.assertFalse(json.loads(follow['text'])['task_result']['success'])
        self.callback(follow,'Grok：刚才没有创建成功。');self.bridge.tick()
        self.action('10秒后提醒我休息',{'action':'create','command':'10秒后提醒我休息'},reply='Grok：安排好了。')
        self.assertEqual(len(self.fake.sent),1);self.assertEqual(self.rem.snapshot()['pending'],1)
        self.assertIn('未包含真实任务编号',self.db.rows("SELECT detail FROM real_bot_jobs WHERE state='failed'")[0]['detail'])

    def test_task_actions_are_ordered_and_duplicate_callback_does_not_mutate_again(self):
        self.enable();self.incoming('30分钟后提醒我休息');self.incoming('取消所有提醒')
        req=self.ask_grok()
        with patch('real_bridge.call_bot') as call:self.bridge.tick();call.assert_not_called()
        body=json.dumps({'schedule_action':{'action':'create','command':'30分钟后提醒我休息'}})
        self.callback(req,body);self.bridge.tick();self.callback(req,body)
        queued=self.ask_grok();self.assertIn('取消所有提醒',queued['text'])
        self.callback(queued,json.dumps({'schedule_action':{'action':'cancel_all'}}));self.bridge.tick()
        self.assertEqual(self.rem.snapshot()['history'][0]['state'],'cancelled')
        self.assertEqual(len(self.rem.snapshot()['history']),1)

    def test_invalid_or_extra_action_fields_do_not_mutate_tasks(self):
        self.enable();self.incoming();req=self.ask_grok()
        self.callback(req,json.dumps({'schedule_action':{'action':'create','command':'10秒后提醒我休息','group_id':'200@chatroom'}}));self.bridge.tick()
        self.assertEqual(self.rem.snapshot()['pending'],0);self.assertEqual(self.fake.sent,[])
        follow=self.ask_grok();self.assertFalse(json.loads(follow['text'])['task_result']['success'])

if __name__=='__main__':unittest.main()
