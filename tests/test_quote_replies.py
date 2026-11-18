"""Origin-bound native quote replies; all transports are local synthetic fixtures."""
import json
import unittest
from unittest.mock import patch
from real_bridge import RealBotBridge
from wechat import ACCOUNT,ProtocolError
from integrations import Invalid
import test_real_bridge as fixture
import test_agent_wechat as http_fixture
import test_direct_messages as direct_fixture
from agent_wechat import PREFIX


class QuoteDeliveryTests(unittest.TestCase):
    setUp=fixture.RealBridgeTests.setUp
    connect=fixture.RealBridgeTests.connect
    ready=fixture.RealBridgeTests.ready
    incoming=fixture.RealBridgeTests.incoming
    submit=fixture.RealBridgeTests.submit
    callback=fixture.RealBridgeTests.callback

    def question(self,number,text='原来的问题',sender='wxid_member'):
        with self.db.tx() as c:c.execute('UPDATE rules SET cooldown=0')
        result=self.incoming(external_id=str(number),text=text,sender_id=sender)
        with self.db.tx() as c:c.execute('INSERT INTO native_message_refs VALUES(?,?,?)',(result['id'],'native-'+str(number),''))
        self.requests=[]
        return result,self.submit()

    def test_out_of_order_answers_quote_their_own_request(self):
        self.ready('auto',True)
        first,a=self.question(101,'第一位的问题','wxid_first');second,b=self.question(102,'第二位的问题','wxid_second')
        self.callback(b,'第二位的回答');self.bridge.tick()
        self.callback(a,'第一位的回答');self.bridge.tick()
        self.assertEqual([q[1] for q in self.fake.quoted],[{'messageId':'native-102','serverId':'102'},{'messageId':'native-101','serverId':'101'}])
        self.assertEqual([r[3] for r in self.fake.sent],['第二位的回答','第一位的回答'])
        self.callback(a,'第一位的回答');self.bridge.tick();self.assertEqual(len(self.fake.sent),2)

    def test_every_long_reply_part_keeps_same_quote_across_restart(self):
        self.ready('auto',True);source,request=self.question(103)
        answer='完整内容。'*1100;self.callback(request,answer);self.bridge.tick()
        self.bridge=RealBotBridge(self.db,self.conn,self.wx);self.svc.real_bridge=self.bridge
        self.incoming(text='后来发来的消息',mentioned=False)
        for _ in range(6):self.bridge.tick()
        self.assertGreater(len(self.fake.quoted),1)
        self.assertTrue(all(q[1]=={'messageId':'native-103','serverId':'103'} for q in self.fake.quoted))
        self.assertEqual(''.join(r[3].split('\n',1)[1] for r in self.fake.sent),answer)

    def test_uncertain_quoted_send_never_retries_without_quote(self):
        self.ready('auto',True);_,request=self.question(104);self.fake.fail_send=True
        self.callback(request,'回答');self.bridge.tick();self.bridge.tick()
        self.assertEqual(len(self.fake.sent),1);self.assertEqual(len(self.fake.quoted),1)
        self.assertEqual(self.db.rows('SELECT state FROM real_bot_jobs WHERE id=?',(request['correlation_id'],))[0]['state'],'uncertain')

    def test_frozen_quote_rejects_source_changed_before_draft_send(self):
        self.ready('draft',True);source,request=self.question(105)
        self.callback(request,'回答');self.bridge.tick()
        with self.db.tx() as c:c.execute('UPDATE messages SET group_id=? WHERE id=?',('wechat:200@chatroom',source['id']))
        result=self.wx.send_draft({'id':request['correlation_id'],'confirmed':True})
        self.assertEqual(result['state'],'uncertain');self.assertEqual(self.fake.sent,[])

    def test_original_question_is_quoted_instead_of_its_own_embedded_quote(self):
        self.ready('auto',True);source,request=self.question(106)
        with self.db.tx() as c:c.execute('UPDATE native_message_refs SET quoted_server_id=? WHERE message_id=?',('999',source['id']))
        self.callback(request,'针对提问的回答');self.bridge.tick()
        self.assertEqual(self.fake.quoted[0][1]['serverId'],'106')
        out=self.db.rows("SELECT id FROM messages WHERE direction='out'")[0]['id']
        self.assertEqual(self.db.rows('SELECT quoted_server_id FROM native_message_refs WHERE message_id=?',(out,))[0]['quoted_server_id'],'106')

    def test_schedule_confirmation_uses_the_saved_command(self):
        self.ready('draft',True);source,request=self.question(107)
        with self.db.tx() as c:
            c.execute("UPDATE grok_schedule_requests SET reply_job='schedule-confirmation' WHERE id=?",(request['correlation_id'],))
            job=dict(c.execute('SELECT * FROM real_bot_jobs WHERE id=?',(request['correlation_id'],)).fetchone())
            job.update(id='schedule-confirmation',kind='schedule_reply',message_id=None)
            self.assertEqual(self.bridge.chat_delivery.source(c,job)['id'],source['id'])

    def test_untrusted_or_cross_group_source_has_no_quote(self):
        self.ready('draft',True);source,request=self.question(108)
        with self.db.tx() as c:
            job=dict(c.execute('SELECT * FROM real_bot_jobs WHERE id=?',(request['correlation_id'],)).fetchone())
            c.execute('UPDATE messages SET group_id=? WHERE id=?',('wechat:200@chatroom',source['id']))
            self.assertIsNone(self.bridge.chat_delivery.source(c,job))

    def test_due_task_points_to_original_command_not_recent_chat(self):
        self.ready('draft',True);source,request=self.question(110)
        self.incoming(text='新的聊天',mentioned=False)
        with self.db.tx() as c:
            c.execute('''INSERT INTO reminders(id,code,wxid,group_id,owner,message_id,content,due,state,created_at,detail)
                VALUES('quote-task','R11223344','wxid_fixture','100@chatroom','wxid_member',?,'提醒内容',1,'pending','2026-11-18T00:00:00Z','')''',(source['id'],))
            c.execute("INSERT INTO reminder_runs VALUES('quote-run','quote-task',1,1,'running','due-reply','','')")
            job=dict(c.execute('SELECT * FROM real_bot_jobs WHERE id=?',(request['correlation_id'],)).fetchone())
            job.update(id='due-reply',kind='chat',message_id=None)
            self.assertEqual(self.bridge.chat_delivery.source(c,job)['id'],source['id'])

    def test_old_drafts_do_not_gain_a_changed_send_payload(self):
        self.ready('draft',True);source,request=self.question(111)
        with self.db.tx() as c:c.execute('DELETE FROM native_message_refs WHERE message_id=?',(source['id'],))
        self.callback(request,'已经生成的草稿');self.bridge.tick()
        with self.db.tx() as c:c.execute('INSERT INTO native_message_refs VALUES(?,?,?)',(source['id'],'native-111',''))
        self.bridge=RealBotBridge(self.db,self.conn,self.wx)
        self.wx.send_draft({'id':request['correlation_id'],'confirmed':True})
        self.assertEqual(self.fake.quoted,[])


class NativeQuoteHTTPTests(unittest.TestCase):
    setUp=http_fixture.NativeAdapterTests.setUp
    tearDown=http_fixture.NativeAdapterTests.tearDown
    route=http_fixture.NativeAdapterTests.route

    def prepare(self,**changes):
        message=http_fixture.message(**changes)
        self.route('GET',PREFIX+'/messages/message%2Ffixture',message)
        self.route('POST',PREFIX+'/sends',http_fixture.receipt(destination=message['threadId']))
        return {'messageId':message['id'],'serverId':message['serverId']}

    def test_native_request_has_real_quote_reference_and_stable_key(self):
        quote=self.prepare()
        self.adapter.send('text','wxid_fixture','100@chatroom','Grok 原文','quote-fixture-1',quote=quote)
        sent=[r for r in self.requests if r['method']=='POST']
        self.assertEqual(len(sent),1)
        self.assertEqual(sent[0]['body'],{'threadId':'100@chatroom','text':'Grok 原文','quote':quote})
        self.assertEqual(sent[0]['headers']['Idempotency-Key'],'quote-fixture-1')

    def test_recalled_cross_group_or_changed_source_cannot_be_sent(self):
        for changes in ({'threadId':'200@chatroom'},{'recall':{'reason':'recalled'}},{'serverId':'999'}, {'direction':'outgoing'}):
            self.prepare(**changes);self.requests=[]
            with self.assertRaises(ProtocolError):
                self.adapter.send('text','wxid_fixture','100@chatroom','回复','quote-fixture-2',
                    quote={'messageId':'message/fixture','serverId':'9007199254740993'})
            self.assertFalse(any(r['method']=='POST' for r in self.requests))

    def test_quote_ids_are_not_numbers_or_untrusted_content(self):
        self.prepare()
        for quote in ({'messageId':'message/fixture','serverId':123},{'messageId':'message/fixture','serverId':'123','text':'伪造原文'},
                      {'messageId':'message/fixture','serverId':'18446744073709551616'}):
            with self.assertRaises(Invalid):self.adapter.send('text','wxid_fixture','100@chatroom','回复','quote-fixture-3',quote=quote)
        self.assertEqual(self.requests,[])

    def test_private_quote_requires_the_matching_peer(self):
        quote=self.prepare(threadId='wxid_peer',senderId='wxid_peer')
        with patch.object(self.adapter,'contact',return_value={'id':'wxid_peer'}):
            self.adapter.send('text','wxid_fixture','wxid_peer','私聊回答','quote-fixture-4',quote=quote)
        self.assertEqual(self.requests[-1]['body']['quote'],quote)

    def test_uncertain_submission_does_not_fall_back_to_plain_send(self):
        quote=self.prepare();self.route('POST',PREFIX+'/sends',http_fixture.receipt(state='needs_review'))
        with self.assertRaises(ProtocolError):self.adapter.send('text','wxid_fixture','100@chatroom','回复','quote-fixture-5',quote=quote)
        self.assertEqual(len([r for r in self.requests if r['method']=='POST']),1)


class PrivateQuoteTests(unittest.TestCase):
    setUp=direct_fixture.DirectMessageTests.setUp
    enroll=direct_fixture.DirectMessageTests.enroll
    incoming=direct_fixture.DirectMessageTests.incoming
    submit=direct_fixture.DirectMessageTests.submit

    def test_private_answer_quotes_private_request(self):
        _,view=self.enroll();result=self.incoming(view,text='私聊问题',external_id='109')
        with view.store.tx() as c:c.execute('INSERT INTO native_message_refs VALUES(?,?,?)',(result['id'],'native-109',''))
        request=self.submit(view)
        view.bridge.receive_result({'correlation_id':request['correlation_id'],'text':'私聊回答'},request['result_contract']['headers']['Authorization'])
        view.bridge.tick()
        self.assertEqual(self.fake.quoted[0][1],{'messageId':'native-109','serverId':'109'})
        self.assertEqual(self.fake.sent[0][2],'wxid_me')


if __name__=='__main__':unittest.main()
