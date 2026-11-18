"""Both schedule types run against isolated SQLite, fake Bot and fake WeChat."""
import json
import threading
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

from integrations import Invalid
from real_bridge import RealBotBridge
from reminder_dispatcher import ReminderDispatcher
from schedule_parser import parse_command,next_due
from grok_task_fixture import GrokTaskFixture
import test_reminders as base
import test_real_bridge as fixtures


class ScheduleParsingTests(unittest.TestCase):
    clock=datetime.fromisoformat('2026-11-16T19:36:00+08:00').timestamp()

    def test_real_recipient_first_and_time_first_forms(self):
        r=parse_command('@Cheng\u2005提醒@WhaleFall\u2005今晚10点睡觉',self.clock)
        self.assertEqual(r['content'],'@WhaleFall：睡觉')
        self.assertEqual(r['due'],datetime.fromisoformat('2026-11-16T22:00:00+08:00').timestamp())
        r=parse_command('明天8:00提醒三只大文旦要提醒我带件风衣',self.clock)
        self.assertEqual(r['content'],'三只大文旦要提醒我带件风衣')
        with self.assertRaisesRegex(Invalid,'上午下午'):parse_command('提醒@WhaleFall 10点睡觉',self.clock)

    def test_finite_minute_pattern_and_calendar_bot(self):
        r=parse_command('接下来5分钟 你每分钟在群里发一句“你好”',self.clock)
        self.assertEqual((r['task_type'],r['content']),('message','你好'))
        self.assertEqual(r['due'],self.clock+60)
        self.assertEqual(r['schedule']['end'],self.clock+300)
        r=parse_command('每天8点查湖州天气发到群里',self.clock)
        self.assertEqual(r['task_type'],'bot');self.assertEqual(r['schedule']['type'],'calendar')
        self.assertEqual(r['due'],datetime.fromisoformat('2026-11-17T08:00:00+08:00').timestamp())

    def test_weekly_range_count_and_no_clock_drift(self):
        r=parse_command('每周三到周日20点提醒大家发日报，共3次',self.clock)
        self.assertEqual(r['schedule']['weekdays'],[2,3,4,5,6])
        self.assertEqual(r['due'],datetime.fromisoformat('2026-11-18T20:00:00+08:00').timestamp())
        self.assertEqual(r['schedule']['end'],datetime.fromisoformat('2026-11-20T20:00:00+08:00').timestamp())
        self.assertEqual(next_due({'type':'interval','seconds':60},100,235),(280,2))
        spec={'type':'calendar','weekdays':list(range(7)),'hour':8,'minute':0}
        due=datetime.fromisoformat('2026-11-16T08:00:00+08:00').timestamp()
        self.assertEqual(next_due(spec,due,due+3*86400+1),(due+4*86400,3))

    def test_status_is_local_and_unsupported_schedule_is_not_a_promise(self):
        self.assertEqual(parse_command('10点为什么没有提醒@WhaleFall 睡觉',self.clock)['action'],'status')
        for text in ['每分钟搜一次天气','每5秒提醒我喝水','每隔5分钟提醒我喝水，共101次',
                     '接下来30秒每分钟发一句你好','每天25点提醒我睡觉']:
            with self.subTest(text=text),self.assertRaises(Invalid):parse_command(text,self.clock)
        self.assertIsNone(parse_command('如何实现一个定时任务',self.clock))


class ScheduledTasksTests(GrokTaskFixture,unittest.TestCase):
    setUp=base.ReminderTests.setUp
    setUpNative=fixtures.RealBridgeTests.setUp
    connect=fixtures.RealBridgeTests.connect
    ready=fixtures.RealBridgeTests.ready
    enable=base.ReminderTests.enable
    incoming=base.ReminderTests.incoming
    advance=base.ReminderTests.advance
    submit=fixtures.RealBridgeTests.submit
    callback=fixtures.RealBridgeTests.callback

    def start(self,text):
        return self.create_task(text)

    def test_five_occurrences_survive_restart_and_keep_original_phase(self):
        self.start('接下来5分钟每分钟发一句“你好”')
        for i in range(5):
            self.advance(60)
            if i==2:
                self.bridge=RealBotBridge(self.db,self.conn,self.wx);self.rem=self.bridge.reminders
            self.due_reply('你好');self.rem.tick()
        self.advance(60);self.rem.tick()
        self.assertEqual(len(self.fake.sent),6)
        self.assertTrue(all(x[3].endswith('你好') for x in self.fake.sent[1:]))
        s=self.rem.snapshot();self.assertEqual(s['history'][0]['state'],'sent');self.assertEqual(s['history'][0]['runs'],5)
        self.assertEqual(len(s['runs']),5)

    def test_bot_is_not_called_before_due_and_stages_end_with_receipt(self):
        self.start('10秒后查湖州天气发到群里')
        self.assertEqual(self.db.rows('SELECT id FROM reminder_runs'),[])
        self.advance(10);self.rem.tick();req=self.ask_grok()
        self.assertEqual(json.loads(req['text'])['question'],'查湖州天气发到群里')
        self.assertIn('scheduled_execution',req)
        self.assertEqual(self.rem.snapshot()['runs'][0]['started'],self.clock)
        self.advance(7);self.callback(req,'合成天气结果');self.bridge.tick();self.rem.tick()
        r=self.rem.snapshot()['runs'][0]
        self.assertEqual(r['state'],'sent');self.assertTrue(r['returned_at']);self.assertTrue(r['finished'])
        self.assertEqual(self.fake.sent[-1][3],'合成天气结果')
        self.callback(req,'合成天气结果');self.bridge.tick();self.rem.tick();self.assertEqual(len(self.fake.sent),2)

    def test_repeated_bot_has_distinct_jobs_and_no_overlapping_or_burst_runs(self):
        r=self.start('每5分钟查湖州天气，共3次')
        self.advance(300);self.rem.tick();req=self.ask_grok()
        self.advance(350);self.rem.tick()
        self.assertEqual(len(self.db.rows('SELECT id FROM reminder_runs')),1)
        self.callback(req);self.bridge.tick();self.rem.tick()
        r=self.rem.snapshot()['history'][0];self.assertEqual(r['missed'],1)
        self.advance(250);self.rem.tick();req2=self.ask_grok()
        self.assertNotEqual(req['correlation_id'],req2['correlation_id'])
        self.callback(req2);self.bridge.tick();self.rem.tick()
        self.assertEqual(self.rem.snapshot()['history'][0]['state'],'sent')
        self.assertEqual(len(self.db.rows('SELECT id FROM reminder_runs')),2)

    def test_at_due_context_uses_new_same_group_messages_and_execution_day(self):
        self.bridge.context.configure({'enabled':True,'documents':True,'group_id':'100@chatroom','confirmed':True})
        self.start('明天8点总结昨天00:00到23:59的聊天记录')
        self.advance(3600);self.incoming('任务创建之后的新讨论',mentioned=False)
        self.incoming('其他群消息',group_id='wechat:200@chatroom',mentioned=False)
        due=self.rem.snapshot()['history'][0]['due'];self.advance(due-self.clock);self.rem.tick();req=self.ask_grok()
        payload=json.loads(req['text']);texts=[m['text'] for m in payload['messages']]
        self.assertIn('任务创建之后的新讨论',texts);self.assertNotIn('其他群消息',texts)
        self.assertTrue(payload['coverage']['start'].startswith('2026-11-15T16:00'))

    def test_cancel_waiting_result_prevents_delivery_and_future_cycles(self):
        r=self.start('每5分钟查湖州天气');self.advance(300);self.rem.tick();req=self.ask_grok()
        self.rem.cancel({'id':r['id']})
        with self.assertRaises(Invalid):self.callback(req)
        self.advance(300);self.bridge.tick();self.rem.tick()
        self.assertEqual(len(self.fake.sent),1);self.assertEqual(self.rem.snapshot()['history'][0]['state'],'cancelled')

    def test_uncertain_submission_can_receive_once_without_retrigger(self):
        self.start('10秒后查天气');self.advance(10);self.rem.tick();self.requests=[]
        def timeout(req,*a,**kw):self.requests.append(req);raise TimeoutError()
        with patch('real_bridge.call_bot',side_effect=timeout) as cloud:
            self.bridge.tick();self.rem.tick();self.bridge.tick();self.rem.tick();self.assertEqual(cloud.call_count,1)
        self.assertEqual(self.rem.snapshot()['history'][0]['state'],'running')
        self.callback(self.requests[0]);self.bridge.tick();self.rem.tick()
        self.assertEqual(self.rem.snapshot()['history'][0]['state'],'sent')

    def test_restart_waiting_bot_preserves_job_and_accepts_existing_callback(self):
        self.start('10秒后查天气');self.advance(10);self.rem.tick();req=self.ask_grok()
        self.bridge=RealBotBridge(self.db,self.conn,self.wx);self.rem=self.bridge.reminders
        with patch('real_bridge.call_bot') as cloud:
            self.rem.tick();self.bridge.tick();cloud.assert_not_called()
        self.callback(req);self.bridge.tick();self.rem.tick();self.assertEqual(len(self.fake.sent),2)

    def test_disabled_command_is_understood_and_explained_by_grok(self):
        self.enable(False)
        result=self.action('10秒后查天气',{'action':'create','command':'10秒后查天气'},reply='Grok：本群定时任务暂停了，先在平台开启吧。')
        self.assertFalse(result['success']);self.assertEqual(self.rem.snapshot()['pending'],0)
        self.assertEqual(self.fake.sent[-1][3],'Grok：本群定时任务暂停了，先在平台开启吧。')

    def test_disconnected_bot_never_falls_back_to_local_fixed_message(self):
        self.start('10秒后查天气');self.create_task('10秒后提醒我休息')
        with self.db.tx() as c:c.execute('DELETE FROM connection_tests')
        self.advance(10);self.rem.tick();self.rem.tick()
        self.assertEqual(len(self.fake.sent),2);self.assertEqual(self.db.rows('SELECT id FROM reminder_runs'),[])
        self.advance(601);self.rem.tick()
        self.assertTrue(all(r['state']=='expired' for r in self.rem.snapshot()['history']))

    def test_due_task_survives_missing_confirmation(self):
        self.enable();self.incoming('10秒后提醒我休息');req=self.ask_grok()
        self.callback(req,json.dumps({'schedule_action':{'action':'create','command':'10秒后提醒我休息'}}));self.bridge.tick()
        ack=self.ask_grok();self.assertEqual(self.fake.sent,[])
        self.advance(10);self.due_reply('Grok 到点提醒')
        self.assertEqual(self.fake.sent[-1][3],'Grok 到点提醒')
        self.assertEqual(self.rem.snapshot()['history'][0]['state'],'sent')

    def test_uncertain_cycle_does_not_duplicate_and_future_cycles_continue(self):
        self.start('每分钟发一句“你好”，共3次');self.advance(60);self.fake.fail_send=True
        self.due_reply('你好');self.fake.fail_send=False
        self.bridge=RealBotBridge(self.db,self.conn,self.wx);self.rem=self.bridge.reminders
        self.rem.tick();self.assertEqual(len(self.fake.sent),2)
        self.advance(60);self.due_reply('你好');self.assertEqual(len(self.fake.sent),3)
        self.assertEqual(self.rem.snapshot()['history'][0]['state'],'pending')


class DispatcherTests(unittest.TestCase):
    def test_slow_group_does_not_block_other_group_or_overlap_itself(self):
        blocked=threading.Event();release=threading.Event();fast=threading.Event();calls=[]
        def slow():calls.append('slow');blocked.set();release.wait(3)
        def view(tick):return SimpleNamespace(bridge=SimpleNamespace(reminders=SimpleNamespace(tick=tick)))
        dispatcher=ReminderDispatcher()
        try:
            dispatcher.tick([('slow',view(slow)),('fast',view(fast.set))])
            self.assertTrue(blocked.wait(1));self.assertTrue(fast.wait(1))
            dispatcher.tick([('slow',view(slow))]);self.assertEqual(calls,['slow'])
        finally:release.set();dispatcher.close()

    def test_account_changed_group_is_not_dispatched(self):
        calls=[];root=SimpleNamespace(wechat=SimpleNamespace(profile=lambda:{'wxid':'new'}))
        child=SimpleNamespace(root=root,wechat=SimpleNamespace(profile=lambda:{'wxid':'old'}),
            bridge=SimpleNamespace(reminders=SimpleNamespace(tick=lambda:calls.append(1))))
        ReminderDispatcher.execute(child);self.assertEqual(calls,[])


if __name__=='__main__':unittest.main()
