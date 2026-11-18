"""Structured Grok schedules: isolated clocks, stores and fake transports."""
import json
import unittest
from datetime import datetime
from unittest.mock import patch

from integrations import Invalid
from real_bridge import RealBotBridge
from schedule_parser import structured_schedule,next_due,TZ
from grok_scheduler import GrokScheduler
from grok_task_fixture import GrokTaskFixture
import test_reminders as base
import test_real_bridge as fixtures
import test_direct_messages as direct
from test_grok_input import read_full
from media_samples import image_sample


def epoch(value):return datetime.fromisoformat(value).timestamp()


def hourly(start='2026-11-18T23:00:00+08:00',**changes):
    return dict(type='interval',start_at=start,seconds=3600,**changes)


def create(schedule=None):
    return {'action':'create','content':'生成4张新的风景照片并发送到当前会话，每次变换场景和角度',
        'task_type':'bot','schedule':schedule or hourly()}


class StructuredScheduleValidationTests(unittest.TestCase):
    base=epoch('2026-11-18T22:24:12+08:00')

    def parse(self,schedule,task_type='bot',content='生成4张照片'):
        return structured_schedule(content,task_type,schedule,self.base)

    def test_explicit_hourly_start_crosses_midnight_and_stays_unbounded(self):
        r=self.parse(hourly());self.assertEqual(r['due'],epoch('2026-11-18T23:00:00+08:00'))
        self.assertEqual(r['schedule'],{'type':'interval','seconds':3600})
        previous=r['due']
        for hours in range(1,49):
            previous,skipped=next_due(r['schedule'],previous,previous+90)
            self.assertEqual(previous,r['due']+hours*3600);self.assertEqual(skipped,0)

    def test_media_requirements_remain_content_and_are_not_reparsed(self):
        content='向本私聊发送4张新照片；按约定风格变化，保持参考形象一致'
        r=self.parse(hourly(),content=content)
        self.assertEqual((r['content'],r['task_type']),(content,'bot'))

    def test_beijing_calendar_and_timezone_conversion(self):
        r=self.parse({'type':'calendar','start_at':'2026-11-18T15:00:00Z','weekdays':[4,2]})
        self.assertEqual(r['schedule'],{'type':'calendar','weekdays':[2,4],'hour':23,'minute':0})
        due,_=next_due(r['schedule'],r['due'],r['due']+30)
        self.assertEqual(due,epoch('2026-11-20T23:00:00+08:00'))
        once=self.parse({'type':'once','start_at':'2026-11-18T23:00+08:00'})
        self.assertEqual(next_due(once['schedule'],once['due'],once['due']),(None,0))

    def test_end_time_is_inclusive_and_never_adds_an_extra_cycle(self):
        r=self.parse(hourly(end_at='2026-11-19T01:00:00+08:00'))
        due,_=next_due(r['schedule'],r['due'],r['due']+3601)
        self.assertEqual(due,epoch('2026-11-19T01:00:00+08:00'))
        self.assertEqual(next_due(r['schedule'],due,due),(None,0))

    def test_invalid_times_and_unknown_constraints_are_rejected(self):
        variants=[hourly(start='2026-11-18T23:00:00'),hourly(start='2026-02-30T23:00:00+08:00'),
            hourly(start='2026-11-18T21:00:00+08:00'),hourly(start='2027-01-18T23:00:00+08:00'),hourly(start='2026-11-18T23:00:00+08:60'),
            hourly(end_at='2026-11-18T22:00:00+08:00'),hourly(end_at='2027-01-18T23:00:00+08:00'),
            hourly(quiet_hours=[0,7]),hourly(recipient='someone_else'),{'type':'interval','seconds':3600},
            {'type':[],'start_at':'2026-11-18T23:00:00+08:00'},
            {'type':'once','start_at':'2026-11-18T23:00:00+08:00','end_at':'2026-11-19T23:00:00+08:00'}]
        for spec in variants:
            with self.subTest(spec=spec),self.assertRaises(Invalid):self.parse(spec)

    def test_interval_types_limits_and_task_content(self):
        for seconds in (True,'3600',3600.0,float('nan'),float('inf'),-1,0,59,299,2592001):
            with self.subTest(seconds=seconds),self.assertRaises(Invalid):self.parse(dict(hourly(),seconds=seconds))
        self.assertEqual(self.parse(dict(hourly(),seconds=60),'message')['schedule']['seconds'],60)
        for content in ('',' '*10,'a'*501,'text\x00',None):
            with self.subTest(content=content),self.assertRaises(Invalid):self.parse(hourly(),content=content)

    def test_calendar_weekdays_are_strict_and_match_first_occurrence(self):
        for weekdays in ([True],[7],[],[2,2],[[2]],'2',[3]):
            with self.subTest(weekdays=weekdays),self.assertRaises(Invalid):
                self.parse({'type':'calendar','start_at':'2026-11-18T23:00:00+08:00','weekdays':weekdays})
        with self.assertRaises(Invalid):self.parse({'type':'calendar','start_at':'2026-11-18T23:00:01+08:00','weekdays':[2]})

    def test_protocol_rejects_mixed_forms_and_extra_destination_fields(self):
        for action in (dict(create(),command='每小时发照片'),dict(create(),group_id='other'),dict(create(),action='cancel')):
            with self.subTest(action=action),self.assertRaises(Invalid):GrokScheduler.decode(json.dumps({'schedule_action':action}))
        self.assertEqual(GrokScheduler.decode(json.dumps({'schedule_action':create()})),create())

    def test_hourly_commands_participate_in_per_user_ordering(self):
        for text in ('每小时发4张图','每1个小时发照片','每个整点查天气','循环执行这个任务'):
            with self.subTest(text=text):self.assertTrue(GrokScheduler.candidate(text))


class StructuredScheduleExecutionTests(GrokTaskFixture,unittest.TestCase):
    setUp=base.ReminderTests.setUp
    setUpNative=fixtures.RealBridgeTests.setUp
    connect=fixtures.RealBridgeTests.connect
    ready=fixtures.RealBridgeTests.ready
    enable=base.ReminderTests.enable
    incoming=base.ReminderTests.incoming
    advance=base.ReminderTests.advance

    def specification(self,delay=3600,**changes):
        return create(hourly(datetime.fromtimestamp(self.clock+delay,TZ).isoformat(),**changes))

    def test_save_is_transactional_duplicate_callback_does_not_create_twice(self):
        self.enable();self.incoming('从下个整点开始每小时发4张照片');req=self.ask_grok()
        contract=json.loads(req['text'])['scheduler_contract']
        self.assertEqual(contract['version'],2);self.assertIn('create_format',contract)
        response=json.dumps({'schedule_action':self.specification()})
        self.callback(req,response);self.bridge.tick();self.callback(req,response)
        saved=self.db.rows('SELECT * FROM reminders');self.assertEqual(len(saved),1)
        self.assertEqual(saved[0]['task_type'],'bot');self.assertEqual(saved[0]['content'],create()['content'])
        self.assertEqual(self.fake.sent,[])
        confirmation=self.ask_grok();payload=json.loads(confirmation['text'])
        self.assertTrue(payload['task_result']['success']);self.assertEqual(payload['task_result']['repeat'],'每60分钟')

    def test_explicit_phase_survives_restart_slow_response_and_cancel(self):
        self.enable();first=self.clock+3600
        result=self.action('每小时发4张照片',self.specification())
        self.bridge=RealBotBridge(self.db,self.conn,self.wx);self.rem=self.bridge.reminders
        self.advance(3600);req=self.due_reply('Grok 本轮结果');self.advance(130)
        payload=json.loads(req['text']);self.assertEqual(payload['question'],create()['content'])
        self.assertEqual(payload['scheduled_task']['kind'],'bot');self.assertIn('不再安排时间',payload['instructions'])
        self.assertEqual(self.rem.snapshot()['history'][0]['due'],first+3600)
        self.rem.cancel({'id':result['id']});self.advance(3600)
        with patch('real_bridge.call_bot') as cloud:self.rem.tick();self.bridge.tick();cloud.assert_not_called()
        self.assertEqual(len(self.fake.sent),2)

    def test_delayed_creation_skips_past_ticks_without_losing_hourly_phase(self):
        self.enable();self.incoming('一分钟后开始，每小时生成4张图片');req=self.ask_grok()
        action=self.specification(60);first=self.clock+60;self.advance(3700)
        # Exercise a long processing delay directly, independently of the callback
        # credential's 30-minute lifetime. No external request is made.
        row=self.db.rows('SELECT * FROM grok_schedule_requests WHERE id=?',(req['correlation_id'],))[0]
        with self.db.tx() as c:result=self.bridge.scheduler.apply(c,row,action)
        self.assertTrue(result['success']);self.assertEqual(result['skipped_before_save'],2)
        saved=self.rem.snapshot()['history'][0];self.assertEqual(saved['due'],first+7200)
        self.assertEqual(saved['missed'],2);self.assertEqual(self.db.rows('SELECT id FROM reminder_runs'),[])

    def test_expired_once_or_finished_finite_repeat_is_not_recreated(self):
        self.enable();self.incoming('稍后执行');req=self.ask_grok();start=datetime.fromtimestamp(self.clock+60,TZ).isoformat()
        row=self.db.rows('SELECT * FROM grok_schedule_requests WHERE id=?',(req['correlation_id'],))[0]
        actions=[create({'type':'once','start_at':start}),create(hourly(start,end_at=start))]
        self.advance(61)
        for action in actions:
            with self.subTest(action=action),self.assertRaisesRegex(Invalid,'已经过去'):
                with self.db.tx() as c:self.bridge.scheduler.apply(c,row,action)
        self.assertEqual(self.db.rows('SELECT id FROM reminders'),[])

    def test_invalid_structured_rule_reports_actual_failure_through_grok(self):
        self.enable();result=self.action('每小时发照片但凌晨不要发',self.specification(quiet_hours=[0,7]))
        self.assertFalse(result['success']);self.assertIn('不支持的规则',result['reason'])
        self.assertEqual(self.db.rows('SELECT id FROM reminders'),[])
        self.assertTrue(self.fake.sent[-1][3].startswith('Grok：'))


class PrivateStructuredScheduleTests(unittest.TestCase):
    setUp=direct.DirectMessageTests.setUp
    enroll=direct.DirectMessageTests.enroll
    incoming=direct.DirectMessageTests.incoming
    submit=direct.DirectMessageTests.submit

    def test_private_hourly_media_task_has_four_output_slots_and_same_recipient(self):
        import time
        _,view=self.enroll();self.incoming(view,'从下个整点起每小时发4张图片，凌晨也发，直到我取消')
        req=self.submit(view);start=int(time.time())+15
        action=create(hourly(datetime.fromtimestamp(start,TZ).isoformat()))
        result={'correlation_id':req['correlation_id'],'text':json.dumps({'schedule_action':action})}
        view.bridge.receive_result(result,'Bearer '+req['callback_token']);view.bridge.tick()
        confirmation=self.submit(view);payload=read_full(view.bridge,confirmation)['payload']
        self.assertTrue(payload['task_result']['success'])
        view.bridge.receive_result({'correlation_id':confirmation['correlation_id'],
            'text':'Grok 确认 '+payload['task_result']['code']},'Bearer '+confirmation['callback_token']);view.bridge.tick()
        with patch('time.time',return_value=start):
            view.bridge.reminders.tick();due=self.submit(view);full=read_full(view.bridge,due)
            self.assertEqual(full['payload']['question'],action['content'])
            self.assertEqual(full['payload']['conversation'],{'type':'direct','peer_id':'wxid_me'})
            self.assertIn('media_contract',full)
            self.assertEqual(full['group_id'],'wxid_me')
            self.assertEqual([u.rsplit('/',1)[1] for u in full['media_contract']['upload_urls']],['0','1','2','3'])
            media_sent=[]
            self.fake.upload_media=lambda data,mime,kind:'uploaded-'+kind
            def send(wxid,target,source,key,kind):
                media_sent.append((target,kind,key));server=str(100000+len(media_sent))
                return {'id':'native-'+key,'accountId':'console-test','kind':'send','sourceId':source,'threadId':target,
                    'state':'accepted','serverMessageId':server,'result':{'uploadReadbackVerified':True}}
            self.fake.start_media=send
            auth='Bearer '+due['callback_token']
            for slot in range(4):view.bridge.media.receive_output(due['correlation_id'],slot,image_sample(),'image/png','image',auth)
            reply={'correlation_id':due['correlation_id'],'text':'Grok 本轮图片'}
            view.bridge.receive_result(reply,auth)
            for _ in range(6):view.bridge.tick()
            view.bridge.reminders.tick()
            self.assertEqual([(target,kind) for target,kind,_ in media_sent],[('wxid_me','image')]*4)
            self.assertEqual(len({key for _,_,key in media_sent}),4)
            self.assertEqual(view.bridge.reminders.snapshot()['history'][0]['due'],start+3600)
            view.bridge.receive_result(reply,auth);view.bridge.tick()
            self.assertEqual(len(media_sent),4)
        self.assertEqual([s[2] for s in self.fake.sent],['wxid_me','wxid_me'])


if __name__=='__main__':unittest.main()
