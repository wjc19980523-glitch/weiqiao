"""Clock-driven reminder acceptance; all sends go to a local fake adapter."""
from datetime import datetime,timezone
import json
import unittest
from grok_task_fixture import GrokTaskFixture
from unittest.mock import patch

from reminders import parse_command,TZ
from integrations import Invalid
from real_bridge import RealBotBridge
import test_real_bridge as fixtures


class ReminderParsingTests(unittest.TestCase):
    base=datetime.fromisoformat('2026-11-16T10:00:00+08:00').timestamp()

    def test_relative_chinese_mentions_and_half_hours(self):
        for text,seconds in [('@Cheng\u200530分钟以后提醒我睡觉',1800),('请在三十分钟后提醒我休息',1800),
                ('半个小时后叫我喝水',1800),('一个半小时后提醒我休息',5400),('1小时半后提醒我休息',5400),
                ('1.5小时后提醒我休息',5400),('1小时30分钟后提醒我休息',5400),('提醒我10秒后抬头',10)]:
            with self.subTest(text=text):self.assertEqual(parse_command(text,self.base)['due'],self.base+seconds)

    def test_absolute_beijing_time_and_invalid_or_ambiguous_times(self):
        for text,expected in [('明天早上8点提醒我开会','2026-11-17T08:00:00+08:00'),
                ('今天下午三点半提醒我取件','2026-11-16T15:30:00+08:00'),('今晚8:05提醒我休息','2026-11-16T20:05:00+08:00'),
                ('2026-11-20 9:00提醒我交报告','2026-11-20T09:00:00+08:00')]:
            with self.subTest(text=text):self.assertEqual(parse_command(text,self.base)['due'],datetime.fromisoformat(expected).timestamp())
        for text in ['8点提醒我起床','明天25点提醒我起床','2026-02-30 9点提醒我开会',
                     '31天后提醒我回家','1秒后提醒我坐好','晚点提醒我睡觉','30分钟后提醒我','30分钟和1小时后提醒我喝水']:
            with self.subTest(text=text),self.assertRaises(Invalid):parse_command(text,self.base)
        self.assertIsNone(parse_command('请解释定时器的工作原理',self.base))


class ReminderTests(GrokTaskFixture,unittest.TestCase):
    setUpNative=fixtures.RealBridgeTests.setUp
    connect=fixtures.RealBridgeTests.connect
    ready=fixtures.RealBridgeTests.ready

    def setUp(self):
        self.clock=datetime.fromisoformat('2026-11-16T10:00:00+08:00').timestamp()
        timer=patch('reminders.time.time',side_effect=lambda:self.clock);timer.start();self.addCleanup(timer.stop)
        for module in ('db','wechat','real_bridge','service','reminders'):
            p=patch(module+'.now',side_effect=lambda:datetime.fromtimestamp(self.clock,timezone.utc).isoformat(timespec='seconds'))
            p.start();self.addCleanup(p.stop)
        self.setUpNative();self.ready('auto',True)
        original=self.fake.send
        def send(*a):original(*a);return str(900000+len(self.fake.sent))
        self.fake.send=send;self.rem=self.bridge.reminders

    def enable(self,value=True):self.rem.configure({'enabled':value,'group_id':'100@chatroom','confirmed':True})

    def incoming(self,text='@Cheng\u200530分钟以后提醒我睡觉',**kw):
        kw.setdefault('timestamp',datetime.fromtimestamp(self.clock,timezone.utc).isoformat())
        return fixtures.RealBridgeTests.incoming(self,text=text,**kw)

    def advance(self,seconds):self.clock+=seconds;self.wx.update(last_verified=self.clock)

    def test_no_local_ack_or_schedule_before_grok_and_duplicate_is_once(self):
        self.enable();first=self.incoming(external_id='one-command');self.rem.tick()
        self.assertEqual(first['decision'],'queued_real_bot');self.assertEqual(self.fake.sent,[])
        self.assertEqual(self.rem.snapshot()['pending'],0);self.assertTrue(self.incoming(external_id='one-command')['duplicate'])
        req=self.ask_grok();self.assertIn('scheduler_contract',json.loads(req['text']))
        body=json.dumps({'schedule_action':{'action':'create','command':'30分钟后提醒我睡觉'}})
        self.callback(req,body);self.bridge.tick();self.callback(req,body)
        self.assertEqual(self.rem.snapshot()['pending'],1);self.assertEqual(self.fake.sent,[])
        ack=self.ask_grok();code=self.rem.snapshot()['history'][0]['code']
        self.callback(ack,'Grok 已安排 '+code);self.bridge.tick()
        self.advance(1799);self.rem.tick();self.assertEqual(len(self.fake.sent),1)
        self.advance(1);due=self.due_reply('Grok：该睡觉了。')
        self.assertEqual(self.fake.sent[-1][3],'Grok：该睡觉了。')
        self.callback(due,'Grok：该睡觉了。');self.bridge.tick();self.rem.tick()
        self.assertEqual(len(self.fake.sent),2);self.assertEqual(self.rem.snapshot()['history'][0]['state'],'sent')
        self.assertEqual(self.db.rows('SELECT * FROM reminder_outbox'),[])

    def test_restart_preserves_pending_and_still_requires_grok(self):
        self.create_task();self.advance(1200)
        self.bridge=RealBotBridge(self.db,self.conn,self.wx);self.rem=self.bridge.reminders
        self.advance(600);self.rem.tick();self.assertEqual(len(self.fake.sent),1)
        self.due_reply();self.assertEqual(len(self.fake.sent),2)

    def test_expired_after_long_downtime_is_not_sent_at_wrong_time(self):
        self.create_task();self.advance(2401);self.rem.tick()
        self.assertEqual(len(self.fake.sent),1);self.assertEqual(self.rem.snapshot()['history'][0]['state'],'expired')

    def test_short_offline_waits_and_within_grace_calls_grok_once(self):
        self.create_task();self.advance(1800);self.wx.update(state='disconnected',last_verified=0)
        self.rem.tick();self.assertEqual(len(self.fake.sent),1)
        self.advance(120);self.wx.update(state='online');self.due_reply();self.rem.tick()
        self.assertEqual(len(self.fake.sent),2)

    def test_default_closed_and_untrusted_self_unmentioned_other_scope_ignored(self):
        self.incoming();self.assertEqual(self.rem.snapshot()['pending'],0);self.enable()
        before=len(self.db.rows('SELECT id FROM real_bot_jobs'))
        for kw in ({'is_self':True},{'origin':'bot'},{'mentioned':False},{'sender_id':'wxid_fixture'},
                   {'group_id':'wechat:200@chatroom'},{'timestamp':'2026-11-15T10:00:00+08:00'}):self.incoming(**kw)
        self.assertEqual(len(self.db.rows('SELECT id FROM real_bot_jobs')),before)
        with self.assertRaises(Invalid):self.svc.incoming({'external_id':'forged','account_id':'wechat-pending','group_id':'wechat:100@chatroom',
            'sender_id':'member','text':'30分钟后提醒我睡觉','type':'text','mentioned':True,'is_self':False})

    def test_grok_cancel_and_list_are_restricted_to_requesting_member(self):
        r=self.create_task()
        other=self.action('取消提醒 '+r['code'],{'action':'cancel','code':r['code']},sender_id='other')
        self.assertEqual(other['cancelled'],[])
        listing=self.action('我的任务',{'action':'list'});self.assertEqual(listing['tasks'][0]['code'],r['code'])
        self.action('取消提醒 '+r['code'],{'action':'cancel','code':r['code']})
        self.advance(1800);self.rem.tick();self.assertEqual(self.rem.snapshot()['history'][0]['state'],'cancelled')
        self.assertEqual(self.rem.snapshot()['runs'],[])

    def test_admin_cancel_and_pause_group_permission(self):
        r=self.create_task();self.enable(False);self.advance(1800);self.rem.tick();self.assertEqual(len(self.fake.sent),1)
        self.enable(True)
        with self.db.tx() as c:c.execute("UPDATE groups SET allow_reply=0 WHERE id='wechat:100@chatroom'")
        self.rem.tick();self.assertEqual(len(self.fake.sent),1)
        self.rem.cancel({'id':r['id']});self.assertEqual(self.rem.snapshot()['history'][0]['state'],'cancelled')

    def test_scope_change_cancels_and_never_redirects_a_reminder(self):
        self.create_task();self.wx.update(target='200@chatroom');self.advance(1800);self.rem.tick()
        self.assertEqual(self.rem.snapshot()['history'][0]['state'],'cancelled');self.assertEqual(len(self.fake.sent),1)

    def test_uncertain_grok_reply_send_is_never_retried_after_restart(self):
        self.create_task();self.advance(1800);self.fake.fail_send=True;self.due_reply()
        self.assertEqual(self.rem.snapshot()['history'][0]['state'],'uncertain')
        restart=RealBotBridge(self.db,self.conn,self.wx);restart.tick();restart.reminders.tick()
        self.assertEqual(len(self.fake.sent),2)

    def test_grok_asks_unknown_time_without_platform_template(self):
        self.enable();reply='Grok：晚点是几点呀？'
        self.action('晚点提醒我睡觉',{'action':'clarify','reply':reply})
        self.assertEqual(self.rem.snapshot()['pending'],0);self.assertEqual(self.fake.sent[0][3],reply)

    def test_native_self_echo_of_grok_confirmation_cannot_create_another_job(self):
        self.create_task();n=len(self.db.rows('SELECT id FROM real_bot_jobs'))
        self.incoming(text=self.fake.sent[0][3],sender_id='wxid_fixture',is_self=True)
        self.assertEqual(len(self.db.rows('SELECT id FROM real_bot_jobs')),n)

    def test_new_commands_bypass_legacy_cooldown_and_count_limit_is_enforced(self):
        for i in range(10):self.create_task(f'{i+1}分钟后提醒我休息')
        result=self.action('30分钟后提醒我休息',{'action':'create','command':'30分钟后提醒我休息'})
        self.assertFalse(result['success']);self.assertEqual(self.rem.snapshot()['pending'],10)

if __name__=='__main__':unittest.main()
