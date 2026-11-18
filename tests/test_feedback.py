"""Offline synthetic batches; never contacts Bot or a real WeChat account."""
import json
import time
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import test_real_bridge as fixtures
from test_connections import test_dns
from feedback import DEFAULTS, DiscussionFeedback
from real_bridge import RealBotBridge
from integrations import Invalid


class FeedbackTests(unittest.TestCase):
    setUpNative=fixtures.RealBridgeTests.setUp
    connect=fixtures.RealBridgeTests.connect
    ready=fixtures.RealBridgeTests.ready

    def setUp(self):
        # Stable daytime fixture; running this suite near midnight must not
        # accidentally enter the quiet hours while advancing the fake clock.
        self.clock=datetime.fromisoformat('2026-11-15T12:00:00+08:00').timestamp()
        self.clock_patch=patch('feedback.time.time',side_effect=lambda:self.clock)
        self.clock_patch.start();self.addCleanup(self.clock_patch.stop)
        for module in ('db','wechat','real_bridge','feedback','service'):
            p=patch(module+'.now',side_effect=lambda:datetime.fromtimestamp(self.clock,timezone.utc).isoformat(timespec='seconds'))
            p.start();self.addCleanup(p.stop)
        self.setUpNative();self.ready('auto',True)

    def configure(self,mode='draft',**changes):
        config=dict(DEFAULTS,mode=mode,group_id='100@chatroom',confirmed=True,active_start='00:00',active_end='23:59')
        config.update(changes)
        with patch('integrations.socket.getaddrinfo',side_effect=test_dns):self.bridge.feedback.configure(config)

    def incoming(self,**changes):
        changes.setdefault('mentioned',False)
        changes.setdefault('timestamp',datetime.fromtimestamp(self.clock,timezone.utc).isoformat())
        result=fixtures.RealBridgeTests.incoming(self,**changes)
        with self.db.tx() as c:
            c.execute('UPDATE messages SET received_at=? WHERE direction=\'in\' AND id=(SELECT max(id) FROM messages)',
                      (datetime.fromtimestamp(self.clock,timezone.utc).isoformat(),))
        return result

    def batch(self,n=5):
        for i in range(n):self.incoming(text='synthetic discussion '+str(i))

    def advance(self,seconds):
        self.clock+=seconds;self.wx.update(last_verified=self.clock)

    def tick(self):
        with patch('real_bridge.call_bot',side_effect=lambda request,*a,**k:self.requests.append(request)):
            self.bridge.tick()

    def callback(self,decision='reply',text='synthetic helpful feedback',req=None):
        req=req or self.requests[-1]
        return self.bridge.receive_result({'correlation_id':req['correlation_id'],'text':json.dumps({'decision':decision,'text':text})},'Bearer '+req['callback_token'])

    def test_defaults_off_preview_is_local_and_enabling_excludes_existing_history(self):
        self.batch();self.advance(121);self.tick()
        self.assertEqual(self.requests,[])
        self.assertEqual(self.bridge.feedback.preview()['count'],5)
        self.configure();self.tick();self.assertEqual(self.requests,[])
        self.assertEqual(self.bridge.feedback.preview()['count'],0)

    def test_batch_threshold_and_quiet_period_then_bounded_pseudonymous_context(self):
        self.configure(min_messages=5,max_messages=5)
        self.batch(4);self.advance(121);self.tick();self.assertEqual(self.requests,[])
        self.incoming(text='more discussion');self.tick();self.assertEqual(self.requests,[])
        self.advance(121);self.tick();self.assertEqual(len(self.requests),1)
        req=self.requests[0];self.assertEqual(req['kind'],'feedback')
        body=json.loads(req['text']);self.assertEqual(len(body['messages']),5)
        self.assertEqual(body['messages'][0]['member'],'成员1')
        self.assertNotIn('sender_id',body['messages'][0]);self.assertNotIn('wxid_fixture',req['text'])
        self.assertEqual(self.bridge.feedback.preview()['count'],0)
        self.tick();self.assertEqual(len(self.requests),1)

    def test_skip_does_not_create_draft_or_send_and_repeated_callback_is_idempotent(self):
        self.configure('auto');self.batch();self.advance(121);self.tick()
        self.assertFalse(self.callback('skip','')['duplicate'])
        self.assertTrue(self.callback('skip','')['duplicate']);self.tick()
        self.assertEqual(self.fake.sent,[]);self.assertEqual(self.db.rows('SELECT * FROM wechat_drafts'),[])
        self.assertEqual(self.bridge.snapshot()['history'][0]['state'],'skipped')
        with self.assertRaises(Invalid):self.callback('reply','different')

    def test_feedback_reply_auto_once_or_draft_without_send(self):
        self.configure('auto');self.batch();self.advance(121);self.tick();self.callback();self.tick();self.tick()
        self.assertEqual(len(self.fake.sent),1);self.assertEqual(self.fake.sent[0][3],'synthetic helpful feedback')
        self.assertEqual(self.bridge.snapshot()['history'][0]['state'],'sent')
        self.advance(1900);self.configure('draft');self.batch();self.advance(121);self.tick();self.callback();self.tick()
        self.assertEqual(len(self.fake.sent),1)
        self.assertEqual(self.bridge.snapshot()['history'][0]['state'],'draft')

    def test_new_activity_or_quiet_hours_cancel_outdated_reply(self):
        self.configure('auto');self.batch();self.advance(121);self.tick();self.callback()
        self.advance(1);self.incoming(text='discussion has moved on');self.tick()
        self.assertEqual(self.fake.sent,[]);self.assertEqual(self.bridge.snapshot()['history'][0]['state'],'cancelled')
        self.configure(active_start='01:00',active_end='01:01');self.batch();self.advance(121);self.tick()
        self.assertEqual(len(self.requests),1)

    def test_cooldown_hour_limit_and_restart_do_not_reprocess_batch(self):
        self.configure(cooldown_minutes=10,max_per_hour=1);self.batch();self.advance(121);self.tick();self.callback('skip','')
        self.advance(700);self.batch();self.advance(121);self.tick();self.assertEqual(len(self.requests),1)
        restarted=RealBotBridge(self.db,self.conn,self.wx)
        with patch('real_bridge.call_bot') as remote:restarted.tick();remote.assert_not_called()
        self.advance(3000);self.batch();self.advance(121);self.tick();self.assertEqual(len(self.requests),2)

    def test_other_groups_self_media_and_at_requests_are_not_feedback_candidates(self):
        self.configure()
        self.incoming(group_id='wechat:200@chatroom');self.incoming(is_self=True);self.incoming(origin='bot')
        self.incoming(type='image');self.incoming(mentioned=True)
        self.assertEqual(self.bridge.feedback.preview()['count'],0)
        self.advance(121);self.tick()
        self.assertEqual([r['kind'] for r in self.requests],['chat'])

    def test_confirmation_validation_and_strict_result_never_send_invalid_text(self):
        with self.assertRaises(Invalid):self.configure(confirmed=1)
        with self.assertRaises(Invalid):self.configure(max_messages=3,min_messages=5)
        with self.assertRaises(Invalid):self.configure(idle_seconds=0)
        self.configure('auto');self.batch();self.advance(121);self.tick();req=self.requests[-1]
        for body in ['plain reply','{"decision":"skip","text":"should not send"}',
                     '{"decision":"reply","text":""}','{"decision":"reply","decision":"skip","text":""}']:
            with self.assertRaises(Invalid):self.bridge.receive_result({'correlation_id':req['correlation_id'],'text':body},'Bearer '+req['callback_token'])
        with self.assertRaises(PermissionError):self.bridge.receive_result({'correlation_id':req['correlation_id'],'text':'{}'},'Bearer wrong')
        self.assertEqual(self.fake.sent,[])

    def test_pause_and_config_changes_invalidate_pending_feedback(self):
        self.configure('auto');self.batch();self.advance(121);self.tick();self.callback()
        self.bridge.configure({'mode':'off','group_id':'100@chatroom','confirmed':True});self.tick()
        self.assertEqual(self.bridge.feedback.snapshot()['mode'],'off');self.assertEqual(self.fake.sent,[])
        self.assertEqual(self.bridge.snapshot()['history'][0]['state'],'cancelled')

    def test_nested_json_cannot_echo_escaped_callback_secret(self):
        self.configure('auto');self.batch();self.advance(121);self.tick();req=self.requests[-1]
        escaped=''.join('\\u%04x'%ord(ch) for ch in req['callback_token'])
        self.bridge.receive_result({'correlation_id':req['correlation_id'],
            'text':'{"decision":"reply","text":"'+escaped+'"}'},'Bearer '+req['callback_token'])
        self.tick();self.assertEqual(self.fake.sent[0][3],'[已隐藏密钥]')
        self.assertNotIn(req['callback_token'],json.dumps(self.db.rows('SELECT * FROM real_bot_jobs')))

    def test_quick_tunnel_restart_pauses_feedback_and_context_size_is_bounded(self):
        self.configure();self.batch()
        with self.db.tx() as c:c.execute('UPDATE connection_profile SET callback_url=?',('https://fixture.trycloudflare.com/api/connection/result',))
        self.assertEqual(RealBotBridge(self.db,self.conn,self.wx).feedback.snapshot()['mode'],'off')
        rows=[{'sender_id':'member','text':'字'*8000,'timestamp':'now'} for _ in range(50)]
        body=json.loads(DiscussionFeedback.context(rows,'test'))
        self.assertLessEqual(sum(len(m['text']) for m in body['messages']),12000)


if __name__=='__main__':unittest.main()
