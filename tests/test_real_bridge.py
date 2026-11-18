"""Synthetic Bot/native fixtures only: no real cloud triggers or WeChat sends."""
import json
import time
import uuid
from datetime import datetime, timezone
from unittest.mock import patch
import unittest

from connections import Connections
from real_bridge import RealBotBridge
from integrations import Invalid
from test_connections import test_dns
import test_native_connection as native_tests
from wechat import ACCOUNT
from db import now


class RealBridgeTests(unittest.TestCase):
    setUp = native_tests.NativeConnectionTests.setUp
    connect = native_tests.NativeConnectionTests.connect

    def ready(self,mode='draft',verified=False):
        self.connect()
        self.conn=Connections(self.db)
        with patch('integrations.socket.getaddrinfo',side_effect=test_dns):
            self.conn.configure({'name':'fixture','mode':'grok_routine','url':'https://bot.example.org/routine',
                'key':'fixture-key-not-a-real-secret','callback_url':'https://relay.example.org/api/connection/result'})
        self.bridge=RealBotBridge(self.db,self.conn,self.wx);self.svc.real_bridge=self.bridge
        if verified:
            with self.db.tx() as c:
                c.execute('INSERT INTO connection_tests VALUES(?,?,?,?,?,?,?,?,?)',
                    (str(uuid.uuid4()),self.conn.fingerprint(),'received','fixture verification','ok','',now(),now(),time.time()+1800))
        with patch('integrations.socket.getaddrinfo',side_effect=test_dns):
            self.bridge.configure({'mode':mode,'group_id':'100@chatroom','confirmed':True})
        self.requests=[]

    def incoming(self,**changes):
        data={'external_id':str(uuid.uuid4()),'account_id':ACCOUNT,'group_id':'wechat:100@chatroom','sender_id':'member',
              'type':'text','text':'synthetic @ request','mentioned':True,'is_self':False,'origin':'user',
              'timestamp':datetime.now(timezone.utc).isoformat()}
        data.update(changes)
        return self.svc.incoming(data,trusted_reference=True)

    def submit(self):
        with patch('real_bridge.call_bot',side_effect=lambda request,*a,**k:self.requests.append(request)):
            self.bridge.tick()
        self.assertEqual(len(self.requests),1)
        return self.requests[0]

    def callback(self,req,text='synthetic Bot reply'):
        return self.bridge.receive_result({'correlation_id':req['correlation_id'],'text':text},'Bearer '+req['callback_token'])

    def test_explicit_confirmation_and_verified_return_required_for_auto(self):
        self.ready('off')
        with self.assertRaises(Invalid): self.bridge.configure({'mode':'auto','group_id':'100@chatroom','confirmed':False})
        with patch('integrations.socket.getaddrinfo',side_effect=test_dns):
            with self.assertRaises(Invalid): self.bridge.configure({'mode':'auto','group_id':'100@chatroom','confirmed':True})
        self.assertEqual(self.incoming()['decision'],'real_receive_only')

    def test_no_mentions_self_other_group_old_messages_and_duplicate_are_blocked(self):
        self.ready()
        self.assertEqual(self.incoming(mentioned=False)['decision'],'mention_required')
        self.assertEqual(self.incoming(is_self=True)['decision'],'self_or_loop')
        self.assertEqual(self.incoming(group_id='wechat:200@chatroom')['decision'],'self_or_loop')
        self.assertEqual(self.incoming(timestamp='2020-01-01T00:00:00+00:00')['decision'],'real_receive_only')
        first=self.incoming(external_id='stable-id')
        self.assertEqual(first['decision'],'queued_real_bot')
        self.assertTrue(self.incoming(external_id='stable-id')['duplicate'])
        self.assertEqual(len(self.bridge.snapshot()['history']),1)

    def test_real_bot_reply_becomes_draft_and_wrong_token_cannot_supply_result(self):
        self.ready();self.incoming();req=self.submit()
        self.assertEqual(req['callback_url'],'https://relay.example.org/api/bridge/result')
        self.assertEqual(req['result_contract']['headers']['Authorization'],'Bearer '+req['callback_token'])
        self.assertEqual(req['result_contract']['authorization'],req['result_contract']['headers']['Authorization'])
        with self.assertRaises(PermissionError):
            self.bridge.receive_result({'correlation_id':req['correlation_id'],'text':'forged'},'Bearer wrong')
        self.assertFalse(self.callback(req)['duplicate']);self.assertTrue(self.callback(req)['duplicate'])
        with self.assertRaises(Invalid):self.callback(req,'changed')
        self.bridge.tick()
        self.assertEqual(self.fake.sent,[])
        draft=self.wx.snapshot()['drafts'][0]
        self.assertEqual(draft['text'],'synthetic Bot reply');self.assertEqual(draft['state'],'draft')
        self.assertEqual(self.bridge.snapshot()['history'][0]['state'],'draft')
        self.assertNotIn(req['callback_token'],json.dumps(self.db.rows('SELECT * FROM real_bot_jobs')))

    def test_auto_only_selected_group_one_send_even_on_duplicate_results(self):
        self.ready('auto',True);self.incoming();req=self.submit();self.callback(req)
        self.bridge.tick();self.callback(req);self.bridge.tick()
        self.assertEqual(len(self.fake.sent),1)
        self.assertEqual(self.fake.sent[0][2],'100@chatroom')
        self.assertEqual(self.bridge.snapshot()['history'][0]['state'],'sent')
        self.assertEqual(self.incoming()['decision'],'cooldown')

    def test_config_change_and_pause_stop_pending_delivery(self):
        self.ready('auto',True);self.incoming();req=self.submit();self.callback(req)
        self.wx.pause();self.bridge.tick()
        self.assertEqual(self.fake.sent,[])
        self.assertEqual(self.bridge.snapshot()['history'][0]['state'],'cancelled')

    def test_uncertain_delivery_and_restart_never_resend(self):
        self.ready('auto',True);self.incoming();req=self.submit();self.callback(req)
        self.fake.fail_send=True;self.bridge.tick()
        self.assertEqual(self.bridge.snapshot()['history'][0]['state'],'uncertain')
        restarted=RealBotBridge(self.db,self.conn,self.wx);restarted.tick()
        self.assertEqual(len(self.fake.sent),1)

    def test_bot_timeout_never_retriggers_and_late_authenticated_result_is_accepted(self):
        self.ready();self.incoming()
        def timeout(req,*a,**k):self.requests.append(req);raise TimeoutError()
        with patch('real_bridge.call_bot',side_effect=timeout) as call:
            self.bridge.tick();self.bridge.tick();self.assertEqual(call.call_count,1)
        self.assertEqual(self.bridge.snapshot()['history'][0]['state'],'uncertain')
        self.callback(self.requests[0]);self.bridge.tick()
        self.assertEqual(self.bridge.snapshot()['history'][0]['state'],'draft')

    def test_pending_attachment_does_not_block_following_chat(self):
        self.ready()
        with self.db.tx() as c:c.execute('UPDATE rules SET cooldown=0')
        self.incoming();first=self.db.rows('SELECT id FROM real_bot_jobs')[0]['id']
        with self.db.tx() as c:c.execute('UPDATE real_bot_jobs SET context=? WHERE id=?',('{"fixture":"waiting download"}',first))
        self.incoming()
        with patch.object(self.bridge.context,'prepare',return_value=None),patch('real_bridge.call_bot',side_effect=lambda r,*a,**k:self.requests.append(r)):
            self.bridge.tick()
        self.assertEqual(len(self.requests),1)
        self.assertNotEqual(self.requests[0]['correlation_id'],first)
        deferred=self.db.rows('SELECT * FROM real_bot_jobs WHERE id=?',(first,))[0]
        self.assertEqual(deferred['state'],'queued');self.assertGreater(deferred['next_prepare'],time.time())
        restarted=RealBotBridge(self.db,self.conn,self.wx)
        with patch.object(restarted.context,'prepare',side_effect=AssertionError('deferred download must wait')):
            restarted.tick()

    def test_ready_reply_has_priority_over_older_pending_attachment(self):
        self.ready('auto',True)
        with self.db.tx() as c:c.execute('UPDATE rules SET cooldown=0')
        self.incoming();first=self.db.rows('SELECT id FROM real_bot_jobs')[0]['id']
        with self.db.tx() as c:c.execute('UPDATE real_bot_jobs SET context=? WHERE id=?',('{"fixture":"waiting download"}',first))
        self.incoming()
        with patch.object(self.bridge.context,'prepare',return_value=None),patch('real_bridge.call_bot',side_effect=lambda r,*a,**k:self.requests.append(r)):
            self.bridge.tick()
        self.callback(self.requests[0])
        with patch.object(self.bridge.context,'prepare',side_effect=AssertionError('ready reply must go first')):
            self.bridge.tick()
        self.assertEqual(len(self.fake.sent),1)

    def test_timing_evidence_does_not_expose_chat_or_credentials(self):
        self.ready();self.incoming(text='private synthetic content');req=self.submit()
        timing=self.bridge.snapshot()['timings'][0]
        self.assertIsNotNone(timing['queue_seconds']);self.assertIsNotNone(timing['submit_seconds'])
        self.assertIsNotNone(timing['waiting_seconds']);self.assertIsNone(timing['bot_roundtrip_seconds'])
        self.callback(req);self.bridge.tick()
        timing=self.bridge.snapshot()['timings'][0]
        self.assertIsNone(timing['waiting_seconds']);self.assertIsNotNone(timing['bot_roundtrip_seconds'])
        self.assertIsNotNone(timing['delivery_seconds']);self.assertEqual(timing['state'],'draft')
        self.assertNotIn(req['callback_token'],json.dumps(timing));self.assertNotIn('private synthetic content',json.dumps(timing))

    def test_no_hourly_quota_or_hidden_cooldown_when_rule_is_zero(self):
        self.ready('auto',True)
        with self.db.tx() as c:c.execute('UPDATE rules SET cooldown=0 WHERE group_id=?',('wechat:100@chatroom',))
        for n in range(25):
            self.assertEqual(self.incoming(external_id='direct-'+str(n))['decision'],'queued_real_bot')
        self.assertTrue(self.incoming(external_id='direct-0')['duplicate'])
        self.assertEqual(self.incoming(is_self=True)['decision'],'self_or_loop')

    def test_capability_test_is_idempotent_without_chat_records_or_wechat_sends(self):
        self.ready('auto',True)
        d={'confirmed':True,'request_id':str(uuid.uuid4()),'text':'查询湖州天气'}
        with self.assertRaises(Invalid):self.bridge.capability_test(dict(d,confirmed=False))
        start=self.bridge.capability_test(d);self.assertTrue(self.bridge.capability_test(d)['duplicate'])
        req=self.submit();payload=json.loads(req['text']);self.assertEqual(payload['messages'],[])
        self.assertEqual(payload['question'],d['text']);self.callback(req,'合成天气资料');self.bridge.tick()
        self.assertEqual(self.fake.sent,[])
        self.assertEqual(self.bridge.snapshot()['capability_tests'][0]['state'],'draft')
        self.assertEqual(self.db.rows('SELECT count(*) n FROM messages')[0]['n'],0)

    def test_long_reply_is_complete_segmented_deduplicated_and_resumes(self):
        self.ready('auto',True);self.incoming();req=self.submit()
        text='长回复与完整内容。'*700
        self.callback(req,text);self.bridge.tick()
        self.assertEqual(len(self.fake.sent),1)
        self.assertEqual(self.bridge.snapshot()['history'][0]['state'],'received')
        self.bridge=RealBotBridge(self.db,self.conn,self.wx)
        self.assertTrue(self.callback(req,text)['duplicate'])
        for _ in range(10):self.bridge.tick()
        parts=[r[3] for r in self.fake.sent]
        self.assertTrue(all(len(p)<=2000 for p in parts))
        self.assertEqual(''.join(p.split('\n',1)[1] for p in parts),text)
        self.assertEqual(len({r[4] for r in self.fake.sent}),len(parts))
        self.assertEqual(self.bridge.snapshot()['history'][0]['state'],'sent')

    def test_uncertain_long_reply_stops_remaining_parts_without_retry(self):
        self.ready('auto',True);self.incoming();req=self.submit();self.callback(req,'文本'*2500)
        self.bridge.tick();self.fake.fail_send=True;self.bridge.tick()
        self.assertEqual(self.bridge.snapshot()['history'][0]['state'],'uncertain')
        self.bridge=RealBotBridge(self.db,self.conn,self.wx)
        for _ in range(5):self.bridge.tick()
        self.assertEqual(len(self.fake.sent),2)

    def test_long_reply_drafts_do_not_send_and_resource_limit_is_explicit(self):
        self.ready();self.incoming();req=self.submit()
        with self.assertRaises(Invalid):self.callback(req,'x'*60001)
        self.callback(req,'完整草稿'*1000);self.bridge.tick()
        self.assertEqual(self.fake.sent,[])
        self.assertGreater(len(self.db.rows('SELECT * FROM chat_reply_parts')),1)

    def test_temporary_callback_restart_pauses_automatic_bot_calls(self):
        self.ready('auto',True)
        with self.db.tx() as c:
            c.execute('UPDATE connection_profile SET callback_url=?',('https://fixture.trycloudflare.com/api/connection/result',))
        restarted=RealBotBridge(self.db,self.conn,self.wx)
        self.assertEqual(restarted.snapshot()['mode'],'off')


if __name__=='__main__':unittest.main()
