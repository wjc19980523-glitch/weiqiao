"""Isolated image pipeline; only renderer uses Windows, never a real send."""
import hashlib
import json
from pathlib import Path
import unittest
import uuid
from unittest.mock import patch

from integrations import Invalid
from real_bridge import RealBotBridge
from report_image import weekly_content,render_image,report_content
import test_reporting as fixture

CONTENT={'title':'合成周报','summary':'仅用于隔离测试。','topics':[{'title':'进展','summary':'合成任务完成。'}],
         'actions':['核对下周计划'],'questions':[]}


class ReportImageTests(unittest.TestCase):
    setUp=fixture.RealReportTests.setUp
    setUpNative=fixture.RealReportTests.setUpNative
    ready=fixture.RealReportTests.ready
    connect=fixture.RealReportTests.connect
    at=fixture.RealReportTests.at
    configure=fixture.RealReportTests.configure
    incoming=fixture.RealReportTests.incoming
    tick=fixture.RealReportTests.tick
    callback=fixture.RealReportTests.callback
    one_day=fixture.RealReportTests.one_day

    def prepare_week(self,mode='draft'):
        self.one_day(mode);self.callback();self.tick()
        self.at('2026-11-16T09:16:00+08:00');self.tick()
        self.callback(json.dumps(CONTENT,ensure_ascii=False))
        self.uploads=[];self.sends=[];self.polls=[]
        self.receipt={'id':'native-image-job','accountId':'console-test','kind':'send','sourceId':'source-fixture',
                      'threadId':'100@chatroom','state':'queued','result':{},'serverMessageId':None}
        def upload(data):self.uploads.append(data);return 'source-fixture'
        def send(*args):self.sends.append(args);return dict(self.receipt)
        def poll(*args):self.polls.append(args);return dict(self.receipt)
        self.fake.upload_image=upload;self.fake.start_image=send;self.fake.image_job=poll
        def render(directory,identity,*a,**k):
            path=Path(directory)/'report-images'/(identity+'.jpg');path.parent.mkdir(exist_ok=True)
            data=b'\xff\xd8synthetic-jpeg\xff\xd9';path.write_bytes(data)
            return {'name':path.name,'sha256':hashlib.sha256(data).hexdigest()}
        with patch('report_delivery.render_image',side_effect=render):self.tick()
        self.identity=self.requests[-1]['correlation_id']
        return self.identity

    def test_auto_image_polls_and_duplicate_never_sends_twice(self):
        identity=self.prepare_week('auto')
        self.assertEqual(len(self.uploads),1);self.assertEqual(len(self.sends),1)
        self.assertEqual(self.bridge.reports.snapshot()['history'][0]['state'],'image_sending')
        self.tick();self.assertEqual(len(self.sends),1)
        self.receipt.update(state='accepted',serverMessageId='998899',result={'uploadReadbackVerified':True})
        self.tick();self.tick();self.callback(json.dumps(CONTENT,ensure_ascii=False))
        self.assertEqual(self.bridge.images.send({'id':identity,'confirmed':True})['state'],'sent')
        self.assertEqual(len(self.sends),1)
        rows=self.db.rows("SELECT * FROM messages WHERE type='image' AND direction='out' AND correlation_id=?",(identity,))
        self.assertEqual(len(rows),1);self.assertTrue(rows[0]['is_self']);self.assertEqual(rows[0]['origin'],'bot')

    def test_image_draft_requires_confirmation_and_file_integrity(self):
        identity=self.prepare_week();self.assertEqual(self.uploads,[])
        with self.assertRaises(Invalid):self.bridge.images.send({'id':identity,'confirmed':False})
        with self.assertRaises(Invalid):self.bridge.images.content('../console.sqlite3')
        path=self.directory/'report-images'/(identity+'.jpg');path.write_bytes(b'changed')
        with self.assertRaises(Invalid):self.bridge.images.send({'id':identity,'confirmed':True})
        self.assertEqual(self.sends,[])

    def test_changed_scope_disabled_group_and_expired_draft_prevent_send(self):
        identity=self.prepare_week()
        with self.db.tx() as c:c.execute("UPDATE groups SET daily=0 WHERE id='wechat:100@chatroom'")
        with self.assertRaises(Invalid):self.bridge.images.send({'id':identity,'confirmed':True})
        with self.db.tx() as c:c.execute("UPDATE groups SET daily=1 WHERE id='wechat:100@chatroom'")
        self.clock+=1801;self.wx.update(last_verified=self.clock)
        with self.assertRaises(Invalid):self.bridge.images.send({'id':identity,'confirmed':True})
        self.assertEqual(self.sends,[])

    def test_uncertain_submit_never_retries_after_restart(self):
        identity=self.prepare_week()
        def fail(*args):self.sends.append(args);raise TimeoutError()
        self.fake.start_image=fail
        self.bridge.images.send({'id':identity,'confirmed':True});self.tick()
        restarted=RealBotBridge(self.db,self.conn,self.wx)
        restarted.images.tick();restarted.images.send({'id':identity,'confirmed':True})
        self.assertEqual(len(self.uploads),1);self.assertEqual(len(self.sends),1)
        self.assertEqual(restarted.reports.snapshot()['history'][0]['state'],'uncertain')

    def test_restart_with_known_job_only_polls_even_if_group_paused(self):
        identity=self.prepare_week('auto')
        with self.db.tx() as c:c.execute("UPDATE groups SET enabled=0 WHERE id='wechat:100@chatroom'")
        restarted=RealBotBridge(self.db,self.conn,self.wx)
        self.receipt.update(state='accepted',serverMessageId='998899',result={'uploadReadbackVerified':True})
        restarted.images.tick()
        self.assertEqual(len(self.sends),1);self.assertEqual(restarted.reports.snapshot()['history'][0]['state'],'sent')

    def test_restart_during_upload_or_submit_is_uncertain(self):
        identity=self.prepare_week()
        for state in ('uploading','submitting'):
            with self.db.tx() as c:
                c.execute('UPDATE wechat_image_drafts SET state=? WHERE id=?',(state,identity))
                c.execute('UPDATE real_bot_jobs SET state=? WHERE id=?',(state,identity))
            restarted=RealBotBridge(self.db,self.conn,self.wx)
            restarted.images.tick()
            self.assertEqual(restarted.reports.snapshot()['history'][0]['state'],'uncertain')
        self.assertEqual(self.sends,[])

    def test_readback_missing_or_wrong_target_not_success(self):
        identity=self.prepare_week('auto')
        self.receipt.update(state='accepted',serverMessageId='998899',result={'uploadReadbackVerified':False})
        self.tick();self.assertEqual(self.bridge.reports.snapshot()['history'][0]['state'],'image_sending')
        self.receipt.update(threadId='200@chatroom',result={'uploadReadbackVerified':True})
        self.tick();self.assertEqual(self.bridge.reports.snapshot()['history'][0]['state'],'image_sending')
        self.clock+=1801;self.tick()
        self.assertEqual(self.bridge.reports.snapshot()['history'][0]['state'],'uncertain');self.assertEqual(len(self.sends),1)

    def test_weekly_stats_ignore_bot_and_old_scope(self):
        self.incoming(sender_id='old');self.one_day();self.callback();self.tick()
        self.at('2026-11-11T12:00:00+08:00');self.incoming(sender_id='second');self.incoming(sender_id='second')
        self.incoming(is_self=True);self.incoming(origin='bot');self.incoming(type='image')
        preview=self.bridge.reports.preview({'kind':'report_weekly','date':'2026-11-09'})
        stats=preview['coverage']['statistics'];self.assertEqual(stats['messages'],3);self.assertEqual(stats['members'],2)
        self.assertEqual(stats['leaderboard'][0]['count'],2)

    def test_weekly_waits_for_in_flight_daily_report(self):
        self.configure();self.at('2026-11-15T12:00:00+08:00');self.incoming()
        self.at('2026-11-16T09:16:00+08:00');self.tick()
        self.assertEqual([r['kind'] for r in self.requests],['report_daily'])
        self.tick();self.assertEqual(len(self.requests),1)
        self.callback();self.tick();self.tick()
        self.assertEqual([r['kind'] for r in self.requests],['report_daily','report_weekly'])

    def test_sample_is_explicit_synthetic_idempotent_and_always_draft(self):
        identity=str(uuid.uuid4())
        with self.assertRaises(Invalid):self.bridge.reports.sample({'confirmed':True,'request_id':identity})
        self.configure('auto');self.incoming(text='PRIVATE CHAT MUST NOT BE EXPORTED BY SAMPLE')
        with self.assertRaises(Invalid):self.bridge.reports.sample({'confirmed':False,'request_id':identity})
        self.assertFalse(self.bridge.reports.sample({'confirmed':True,'request_id':identity})['duplicate'])
        self.assertTrue(self.bridge.reports.sample({'confirmed':True,'request_id':identity})['duplicate'])
        with self.assertRaises(Invalid):self.bridge.reports.sample({'confirmed':True,'request_id':str(uuid.uuid4())})
        self.tick();self.assertEqual(len(self.requests),1)
        req=self.requests[0];self.assertNotIn('PRIVATE CHAT',req['text']);self.assertTrue(json.loads(req['text'])['synthetic'])
        self.callback(json.dumps(CONTENT));self.tick()
        self.assertEqual(self.bridge.reports.snapshot()['history'][0]['state'],'image_draft')
        self.assertEqual(self.fake.sent,[])
        source=json.loads((self.directory/'report-images'/(identity+'.json')).read_text(encoding='utf-8'))
        self.assertIn('合成样例',source['title']);self.assertIn('非真实群统计',source['footer'])


class RendererTests(unittest.TestCase):
    def test_daily_legacy_text_preserved_and_malformed_json_rejected(self):
        text='合成每日讨论。'*200
        parsed=report_content(text,'report_daily')
        self.assertEqual(parsed['summary']+''.join(t['summary'] for t in parsed['topics']),text)
        self.assertEqual(weekly_content(json.dumps(parsed)),parsed)
        self.assertEqual(report_content(json.dumps(CONTENT),'report_daily'),CONTENT)
        for value in ('{"bad":"json"}','[1,2]','字'*1801):
            with self.assertRaises(Invalid):report_content(value,'report_daily')

    def test_structured_weekly_contract_rejects_invented_statistics_and_bad_limits(self):
        self.assertEqual(weekly_content(json.dumps(CONTENT)),CONTENT)
        for value in (dict(CONTENT,messages=100),dict(CONTENT,topics=[]),dict(CONTENT,summary='x'*401),
                      dict(CONTENT,actions=['x']*5),dict(CONTENT,topics=[{'title':'x','summary':'x','url':'http://localhost'}])):
            with self.assertRaises(Invalid):weekly_content(json.dumps(value))
        with self.assertRaises(Invalid):weekly_content('{"title":"a","title":"b"}')

    def test_actual_windows_renderer_with_maximum_layout(self):
        content={'title':'测试周报'*20,'summary':'摘要文字'*100,
                 'topics':[{'title':'话题标题'*12,'summary':'话题内容'*60} for _ in range(6)],
                 'actions':[],'questions':[]}
        content=weekly_content(json.dumps(content,ensure_ascii=False))
        directory=Path(__file__).resolve().parents[1]/'.test-artifacts'/'report-render-test'
        result=render_image(directory,str(uuid.uuid4()),content,{'messages':99,'members':10,
            'leaderboard':[{'label':'成员 '+str(i),'count':10} for i in range(10)]},'2026-11-09 起的一周','合成极限排版测试',synthetic=True)
        self.assertLessEqual(result['height'],8192);self.assertEqual(result['width'],1200)
        self.assertLess(result['size'],10*1024*1024)

    def test_participants_contract_and_card_renderer_with_avatars(self):
        from PIL import Image
        import io
        buf=io.BytesIO();Image.new('RGB',(96,96),'#3B82F6').save(buf,format='PNG');sample_avatar=buf.getvalue()
        payload={
            'title':'群聊精华',
            'summary':'本周群内围绕模型部署、自动化流程与工具评测展开密集讨论，产出多项可落地结论。',
            'topics':[
                {'title':'海外工具订阅与多账号切换','summary':'群友交流了订阅风控和常用工具替代方案，总结出稳定可用的配置步骤。','participants':['阿杰','山止川行','陆远']},
                {'title':'线下 Meetup 筹备与议题征集','summary':'确认了活动时间与场地方向，大家积极报名分享实战案例。','participants':['林澈','明月','阿杰']},
                {'title':'本地部署与显存优化实测','summary':'对比了不同量化精度在日常对话与长图渲染中的速度与画质表现。','participants':['陆远']},
            ],
            'actions':['周三前汇总 Meetup 分享名单','整理一份常见报错排查清单置顶'],
            'questions':['是否在下周增加一次线上语音答疑？'],
        }
        parsed=weekly_content(json.dumps(payload,ensure_ascii=False))
        self.assertEqual(parsed['topics'][0]['participants'],['阿杰','山止川行','陆远'])
        bad=dict(payload,topics=[{'title':'a','summary':'b','participants':['x']*9}])
        with self.assertRaises(Invalid):weekly_content(json.dumps(bad,ensure_ascii=False))
        directory=Path(__file__).resolve().parents[1]/'.test-artifacts'/'report-render-test'
        stats={'messages':98,'members':15,'leaderboard':[
            {'id':'wxid_1','label':'阿杰','count':14},
            {'id':'wxid_2','label':'山止川行','count':12},
            {'id':'wxid_3','label':'陆远','count':8},
            {'id':'wxid_4','label':'林澈','count':6},
        ]}
        result=render_image(directory,str(uuid.uuid4()),parsed,stats,'2026-11-23 起的一周',
                            '已完成日报 7/7；统计仅覆盖启用后已接收的成员文字。',
                            group_name='湖州深度AI Talk Group',
                            avatars={'wxid_1':sample_avatar,'阿杰':sample_avatar},
                            bot_name='微桥 · Cheng',bot_avatar=sample_avatar)
        self.assertEqual(result['width'],1200);self.assertLessEqual(result['height'],8192)
        self.assertLess(result['size'],10*1024*1024)


if __name__=='__main__':unittest.main()
