"""Synthetic reporting tests; no real Bot calls or WeChat sends."""
from datetime import datetime, timezone
import json
import unittest
from unittest.mock import patch

import test_real_bridge as fixtures
from test_connections import test_dns
from reporting import DEFAULTS, RealReports
from real_bridge import RealBotBridge
from integrations import Invalid


class RealReportTests(unittest.TestCase):
    setUpNative=fixtures.RealBridgeTests.setUp
    connect=fixtures.RealBridgeTests.connect
    ready=fixtures.RealBridgeTests.ready

    def setUp(self):
        self.clock=datetime.fromisoformat('2026-11-09T08:00:00+08:00').timestamp()
        clock=patch('reporting.time.time',side_effect=lambda:self.clock);clock.start();self.addCleanup(clock.stop)
        for module in ('db','wechat','real_bridge','reporting','service'):
            p=patch(module+'.now',side_effect=lambda:datetime.fromtimestamp(self.clock,timezone.utc).isoformat(timespec='seconds'))
            p.start();self.addCleanup(p.stop)
        self.setUpNative();self.ready('off',True)
        self.report_uploads=[];self.report_sends=[];self.report_receipts={}
        def upload(data):self.report_uploads.append(data);return 'synthetic-report-source'
        def send(wxid,target,source,key):
            self.report_sends.append((wxid,target,source,key))
            receipt=dict(id='synthetic-report-'+str(len(self.report_sends)),accountId='console-test',kind='send',
                         sourceId=source,threadId=target,state='accepted',result={'uploadReadbackVerified':True},
                         serverMessageId=str(910000+len(self.report_sends)))
            self.report_receipts[receipt['id']]=receipt;return receipt
        self.fake.upload_image=upload;self.fake.start_image=send
        self.fake.image_job=lambda identity,*args:self.report_receipts[identity]

    def at(self,stamp):
        self.clock=datetime.fromisoformat(stamp).timestamp();self.wx.update(last_verified=self.clock)

    def configure(self,mode='draft',**changes):
        d=dict(DEFAULTS,mode=mode,group_id='100@chatroom',confirmed=True);d.update(changes)
        with patch('integrations.socket.getaddrinfo',side_effect=test_dns):return self.bridge.reports.configure(d)

    def incoming(self,**changes):
        changes.setdefault('mentioned',False);changes.setdefault('timestamp',datetime.fromtimestamp(self.clock,timezone.utc).isoformat())
        return fixtures.RealBridgeTests.incoming(self,**changes)

    def tick(self):
        with patch('real_bridge.call_bot',side_effect=lambda request,*a,**k:self.requests.append(request)):self.bridge.tick()

    def callback(self,body='【合成 Bot 输出】讨论要点和待办',req=None):
        req=req or self.requests[-1]
        return self.bridge.receive_result({'correlation_id':req['correlation_id'],'text':body},'Bearer '+req['callback_token'])

    def one_day(self,mode='draft'):
        self.configure(mode);self.at('2026-11-09T12:00:00+08:00');self.incoming(text='synthetic work completed')
        self.at('2026-11-10T09:01:00+08:00');self.tick()

    def test_default_off_local_preview_no_call_and_daily_excludes_other_types(self):
        self.incoming();self.tick();self.assertEqual(self.requests,[])
        self.configure();self.at('2026-11-09T12:00:00+08:00')
        self.incoming(text='included ordinary');self.incoming(text='included at',mentioned=True)
        self.incoming(group_id='wechat:200@chatroom');self.incoming(is_self=True);self.incoming(origin='bot');self.incoming(type='voice')
        self.incoming(timestamp='2026-11-08T12:00:00+08:00')
        p=self.bridge.reports.preview({'kind':'report_daily','date':'2026-11-09'})
        self.assertTrue(p['local_only']);self.assertEqual(p['coverage']['source_count'],2)
        self.assertEqual(self.requests,[])

    def test_daily_scheduled_once_real_bot_then_image_send_with_coverage(self):
        self.one_day('auto');self.assertEqual(len(self.requests),1)
        req=self.requests[0];self.assertEqual(req['kind'],'report_daily')
        source=json.loads(req['text']);self.assertEqual(source['coverage']['period'],'2026-11-09')
        self.assertTrue(source['coverage']['partial']);self.assertEqual(source['messages'][0]['member'],'成员1')
        self.callback();self.tick();self.callback();self.tick()
        self.assertEqual(self.fake.sent,[]);self.assertEqual(len(self.report_sends),1)
        outgoing=self.db.rows("SELECT * FROM messages WHERE direction='out'")
        self.assertEqual(outgoing[0]['type'],'image');self.assertEqual(outgoing[0]['text'],'[日报图片]')
        self.assertEqual(self.bridge.reports.snapshot()['history'][0]['state'],'sent')
        r=self.bridge.reports.generate({'kind':'report_daily','date':'2026-11-09','confirmed':True})
        self.assertTrue(r['duplicate']);self.assertEqual(len(self.requests),1)

    def test_draft_stays_local_until_manual_send(self):
        self.one_day();self.callback();self.tick()
        self.assertEqual(self.fake.sent,[]);self.assertEqual(self.bridge.reports.snapshot()['history'][0]['state'],'image_draft')
        self.assertEqual(self.wx.snapshot()['drafts'],[]);self.assertEqual(self.report_sends,[])

    def test_weekly_uses_only_completed_daily_results_and_marks_missing_days(self):
        self.one_day();self.callback();self.tick()
        self.at('2026-11-16T09:16:00+08:00');self.tick()
        req=self.requests[-1];self.assertEqual(req['kind'],'report_weekly')
        body=json.loads(req['text']);self.assertEqual(len(body['daily_reports']),1)
        self.assertEqual(body['daily_reports'][0]['date'],'2026-11-09')
        self.assertEqual(len(body['coverage']['missing_days']),6)
        self.assertNotIn('messages',body)
        self.callback(json.dumps({'title':'合成周报','summary':'测试概要','topics':[{'title':'进展','summary':'工作已完成'}],'actions':[],'questions':[]},ensure_ascii=False));self.tick()
        self.assertEqual(self.bridge.reports.snapshot()['history'][0]['state'],'image_draft')
        self.assertEqual(len([r for r in self.requests if r['kind']=='report_weekly']),1)

    def test_empty_period_records_skip_without_bot_or_wechat(self):
        self.configure('auto');self.at('2026-11-10T09:01:00+08:00');self.tick();self.tick()
        self.assertEqual(self.requests,[]);self.assertEqual(self.fake.sent,[])
        history=self.bridge.reports.snapshot()['history'];self.assertEqual(len(history),1);self.assertEqual(history[0]['state'],'empty')

    def test_future_generation_rejected_and_no_catchup_before_enable(self):
        self.at('2026-11-09T20:00:00+08:00');self.configure();self.incoming();self.tick()
        self.assertEqual(self.bridge.reports.snapshot()['history'],[])
        with self.assertRaises(Invalid):self.bridge.reports.generate({'kind':'report_daily','date':'2026-11-09','confirmed':True})
        with self.assertRaises(Invalid):self.bridge.reports.generate({'kind':'report_daily','date':'2026-11-08','confirmed':False})

    def test_timezone_and_week_boundary(self):
        p=dict(DEFAULTS)
        current=datetime.fromisoformat('2026-11-16T09:16:00+08:00').timestamp()
        due,day=RealReports.due('report_weekly',p,current)
        self.assertEqual(day,'2026-11-09');self.assertEqual(due.isoformat(),'2026-11-16T09:15:00+08:00')
        due,day=RealReports.due('report_daily',p,current)
        self.assertEqual(day,'2026-11-15')
        p['timezone']='UTC';due,day=RealReports.due('report_daily',p,current)
        self.assertEqual(day,'2026-11-14')

    def test_limit_includes_latest_messages_and_marks_omissions(self):
        self.configure(max_messages=20);self.at('2026-11-09T12:00:00+08:00')
        for i in range(25):self.incoming(text=f'message {i}: '+'字'*1000)
        p=self.bridge.reports.preview({'kind':'report_daily','date':'2026-11-09'})
        self.assertEqual(p['coverage']['source_count'],25);self.assertEqual(p['coverage']['included_count'],20)
        self.assertEqual(p['coverage']['omitted_count'],5);self.assertTrue(p['coverage']['partial'])
        self.assertTrue(p['payload']['messages'][-1]['text'].startswith('message 24:'))
        self.assertLessEqual(sum(len(m['text']) for m in p['payload']['messages']),12000)

    def test_config_pause_and_group_daily_switch_block_pending_send(self):
        self.one_day('auto');self.callback()
        with self.db.tx() as c:c.execute("UPDATE groups SET daily=0 WHERE id='wechat:100@chatroom'")
        self.tick();self.assertEqual(self.fake.sent,[])
        self.assertEqual(self.bridge.reports.snapshot()['history'][0]['state'],'cancelled')
        self.bridge.configure({'mode':'off','group_id':'100@chatroom','confirmed':True})
        self.assertEqual(self.bridge.reports.profile()['mode'],'off')

    def test_untrusted_result_oversize_and_restart_are_safe(self):
        self.one_day('auto');req=self.requests[0]
        with self.assertRaises(PermissionError):self.bridge.receive_result({'correlation_id':req['correlation_id'],'text':'forged'},'Bearer wrong')
        with self.assertRaises(Invalid):self.callback('字'*1801)
        self.callback();self.tick()
        restarted=RealBotBridge(self.db,self.conn,self.wx)
        with patch('real_bridge.call_bot') as remote:restarted.tick();remote.assert_not_called()
        self.assertEqual(self.fake.sent,[]);self.assertEqual(len(self.report_sends),1)
        with self.db.tx() as c:c.execute('UPDATE connection_profile SET callback_url=?',('https://fixture.trycloudflare.com/api/connection/result',))
        self.assertEqual(RealBotBridge(self.db,self.conn,self.wx).reports.profile()['mode'],'off')

    def test_daily_structured_content_statistics_and_image_labels(self):
        from pathlib import Path
        self.configure();self.at('2026-11-09T12:00:00+08:00')
        self.incoming(sender_id='member-a');self.incoming(sender_id='member-a');self.incoming(sender_id='member-b')
        self.incoming(is_self=True);self.incoming(origin='bot');self.incoming(type='image')
        self.at('2026-11-10T09:01:00+08:00');self.tick()
        payload=json.loads(self.requests[-1]['text']);stats=payload['coverage']['statistics']
        self.assertEqual((stats['messages'],stats['members']),(3,2));self.assertEqual(stats['leaderboard'][0]['count'],2)
        self.assertIn('output_format',payload)
        content=dict(title='每日讨论精华',summary='合成摘要',topics=[dict(title='话题',summary='合成讨论')],actions=[],questions=[])
        self.callback(json.dumps(content,ensure_ascii=False));self.tick()
        source=json.loads((Path(self.directory)/'report-images'/(self.requests[-1]['correlation_id']+'.json')).read_text(encoding='utf-8'))
        self.assertEqual(source['kind'],'report_daily');self.assertEqual(source['period'],'2026-11-09')
        self.assertNotIn('已完成日报',source['coverage']);self.assertIn('3/3',source['coverage'])
        self.assertEqual(source['title'],content['title']);self.assertEqual(self.fake.sent,[])

    def test_daily_send_disabled_keeps_local_images_and_weekly_sources(self):
        self.configure('auto',daily_send=False);self.at('2026-11-09T12:00:00+08:00');self.incoming()
        self.at('2026-11-10T09:01:00+08:00');self.tick();self.callback();self.tick()
        identity=self.requests[-1]['correlation_id']
        self.assertEqual(self.report_sends,[]);self.assertEqual(self.fake.sent,[])
        self.assertEqual(self.bridge.reports.snapshot()['history'][0]['state'],'image_draft')
        with self.assertRaises(Invalid):self.bridge.images.send({'id':identity,'confirmed':True})
        self.at('2026-11-16T09:16:00+08:00');self.tick()
        self.assertEqual(self.requests[-1]['kind'],'report_weekly')
        self.assertEqual(len(json.loads(self.requests[-1]['text'])['daily_reports']),1)

    def test_disabling_send_after_callback_blocks_auto_and_manual_send(self):
        self.one_day('auto');self.callback()
        with self.db.tx() as c:
            p=self.bridge.reports.profile(c);p['daily_send']=False;self.bridge.reports.save(c,p)
        self.tick()
        self.assertEqual(self.report_sends,[])
        with self.assertRaises(Invalid):self.bridge.images.send({'id':self.requests[-1]['correlation_id'],'confirmed':True})

    def test_render_failure_never_falls_back_to_text(self):
        self.one_day('auto');self.callback()
        with patch('report_delivery.render_image',side_effect=Invalid('synthetic render failure')):self.tick()
        self.assertEqual(self.fake.sent,[]);self.assertEqual(self.report_sends,[])
        self.assertEqual(self.bridge.reports.snapshot()['history'][0]['state'],'failed')
        self.assertEqual(self.wx.snapshot()['drafts'],[])

    def test_preupgrade_daily_pending_text_converts_to_image(self):
        self.one_day();self.callback();identity=self.requests[-1]['correlation_id']
        with self.db.tx() as c:
            context=json.loads(c.execute('SELECT context FROM real_bot_jobs WHERE id=?',(identity,)).fetchone()[0])
            context['coverage'].pop('statistics')
            c.execute('UPDATE real_bot_jobs SET context=?,response=? WHERE id=?',(json.dumps(context),'旧格式合成日报',identity))
        self.tick()
        self.assertEqual(self.bridge.reports.snapshot()['history'][0]['state'],'image_draft')
        self.assertEqual(self.fake.sent,[])

    def test_preupgrade_text_draft_cannot_be_sent_as_daily(self):
        from db import now
        self.one_day();identity=self.requests[-1]['correlation_id'];w=self.wx.profile()
        with self.db.tx() as c:
            c.execute('INSERT INTO wechat_drafts VALUES(?,?,?,?,?,?,?,?,?)',
                      (identity,w['wxid'],w['target'],'旧文字日报','draft','','合成旧草稿',now(),now()))
        with self.assertRaises(Invalid):self.wx.send_draft({'id':identity,'confirmed':True})
        self.assertEqual(self.fake.sent,[])


if __name__=='__main__':unittest.main()
