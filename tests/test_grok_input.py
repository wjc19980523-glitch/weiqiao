"""Regression tests capture the real serialized HTTPS body, not just call_bot args."""
import hashlib
import http.client
import json
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch,MagicMock

import test_grok_tools as fixtures
import test_reporting as reports
from app import Handler
from callback_gateway import CallbackServer
from db import now
from grok_input import CHUNK_CHARS
from integrations import call_bot,request_body,Invalid
from real_bridge import RealBotBridge
from test_connections import test_dns
from wechat import ACCOUNT


def read_full(bridge,request):
    trigger=request['_routine_trigger'];parts=[];identity=request['correlation_id'];auth=request['result_contract']['headers']['Authorization']
    for page in range(trigger['tool_contract']['pages']):
        result=bridge.tools.call(identity,auth,{'tool':'task.read','arguments':{'page':page}})['result']
        assert result['page']==page and len(result['json_chunk'])<=CHUNK_CHARS
        assert hashlib.sha256(result['json_chunk'].encode()).hexdigest()==result['chunk_sha256']
        parts.append(result['json_chunk'])
    raw=''.join(parts)
    assert hashlib.sha256(raw.encode()).hexdigest()==trigger['tool_contract']['input_sha256']
    return json.loads(raw)


class GrokInputTests(unittest.TestCase):
    setUp=fixtures.GrokToolTests.setUp
    setUpNative=fixtures.GrokToolTests.setUpNative
    connect=fixtures.GrokToolTests.connect
    ready=fixtures.GrokToolTests.ready
    incoming=fixtures.GrokToolTests.incoming
    submit=fixtures.GrokToolTests.submit
    callback=fixtures.GrokToolTests.callback
    start=fixtures.GrokToolTests.start

    def history(self):
        with self.db.tx() as c:
            for n in range(100):
                c.execute('''INSERT INTO messages(external_id,account_id,group_id,sender_id,type,text,
                  mentioned,is_self,origin,direction,status,timestamp,received_at,correlation_id)
                  VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                  ('large-'+str(n),ACCOUNT,'wechat:100@chatroom','member','text','完整上下文'+str(n)+'：'+('项目讨论🙂'*90),0,0,'user','in','received',now(),now(),'background-'+str(n)))

    def test_actual_https_body_has_identity_first_and_is_bounded_with_large_history(self):
        self.history();req=self.start('上次的结论是什么？');settings=self.db.settings()
        conn=MagicMock();response=conn.getresponse.return_value;response.status=200;response.read.return_value=b'{}'
        with patch('integrations.socket.getaddrinfo',side_effect=test_dns),patch('integrations.PinnedHTTPS',return_value=conn):
            call_bot(req,settings,data_dir=self.directory,token_override='f'*40)
        raw=conn.request.call_args.kwargs['body'];body=json.loads(raw)
        self.assertEqual(next(iter(body)),'correlation_id');self.assertEqual(body['correlation_id'],req['correlation_id'])
        self.assertLessEqual(len(raw),4096);self.assertIn('上次的结论是什么',body['text'])
        self.assertNotIn('完整上下文',raw.decode());self.assertNotIn('_routine_trigger',body)
        original=json.loads(req['text']);full=read_full(self.bridge,req)
        self.assertEqual(full['payload']['messages'],original['messages']);self.assertEqual(full['payload']['question'],original['question'])
        self.assertEqual(len(full['payload']['messages']),100)
        metrics=self.bridge.inputs.snapshot()[0]
        self.assertEqual(metrics['webhook_bytes'],len(raw));self.assertGreater(metrics['input_bytes'],100000)
        self.assertNotIn(req['callback_token'],self.db.rows('SELECT payload FROM grok_task_inputs')[0]['payload'])
        self.assertNotIn('Authorization',full['tool_contract']['headers'])

    def test_long_question_is_preserved_in_full_snapshot_not_sliced(self):
        question='请完整处理：'+'甲乙丙🙂'*1700+'。最后的问题必须保留。'
        req=self.start(question);raw=request_body(req,self.db.settings());self.assertLessEqual(len(raw),4096)
        full=read_full(self.bridge,req);self.assertEqual(full['payload']['question'],question)
        self.assertNotIn('完整当前问题',req['_routine_trigger']['text'])

    def test_snapshot_is_immutable_across_new_messages_and_restart(self):
        req=self.start('请核对');first=read_full(self.bridge,req)
        self.incoming(text='后来的记录不能加入已开始的任务',mentioned=False)
        self.bridge=RealBotBridge(self.db,self.conn,self.wx)
        self.assertEqual(read_full(self.bridge,req),first)
        self.callback(req,'Grok 完成')
        with self.assertRaises(PermissionError):read_full(self.bridge,req)

    def test_input_auth_page_validation_and_context_revocation(self):
        req=self.start();identity=req['correlation_id'];auth=req['result_contract']['headers']['Authorization']
        with self.assertRaises(PermissionError):self.bridge.inputs.read(identity,'Bearer '+'x'*43,{'page':0})
        for args in ({'page':-1},{'page':999999},{'page':True},{'page':0,'group_id':'other'},{'page':'0'}):
            with self.assertRaises(Invalid):self.bridge.inputs.read(identity,auth,args)
        with self.db.tx() as c:c.execute('UPDATE real_bot_jobs SET deadline=0 WHERE id=?',(identity,))
        with self.assertRaises(PermissionError):read_full(self.bridge,req)
        with self.db.tx() as c:c.execute('UPDATE real_bot_jobs SET deadline=? WHERE id=?',(time.time()+1800,identity))
        self.bridge.context.configure({'enabled':True,'documents':True,'group_id':'100@chatroom','confirmed':True})
        with self.assertRaises(PermissionError):read_full(self.bridge,req)

    def test_two_http_hops_deliver_exact_chunks_with_integrity_and_no_send(self):
        self.history();req=self.start();app=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        app.demo=False;app.store=self.db;app.bridge=self.bridge
        app.workspaces=SimpleNamespace(for_job=lambda _:self.bridge)
        threading.Thread(target=app.serve_forever,daemon=True).start()
        gateway=CallbackServer(0,app.server_port);threading.Thread(target=gateway.serve_forever,daemon=True).start()
        self.addCleanup(app.server_close);self.addCleanup(app.shutdown);self.addCleanup(gateway.server_close);self.addCleanup(gateway.shutdown)
        chunks=[]
        for page in range(req['_routine_trigger']['tool_contract']['pages']):
            client=http.client.HTTPConnection('127.0.0.1',gateway.server_port,timeout=5)
            client.request('POST','/api/bridge/tools/'+req['correlation_id'],json.dumps({'tool':'task.read','arguments':{'page':page}}),
                req['result_contract']['headers'])
            response=client.getresponse();body=json.loads(response.read());client.close();self.assertEqual(response.status,200)
            chunks.append(body['result']['json_chunk'])
        raw=''.join(chunks);self.assertEqual(hashlib.sha256(raw.encode()).hexdigest(),req['_routine_trigger']['tool_contract']['input_sha256'])
        self.assertEqual(len(json.loads(raw)['payload']['messages']),100);self.assertEqual(self.fake.sent,[])

    def test_no_oversize_request_is_sent_and_reprepare_before_submission_is_safe(self):
        req=self.start();row=self.db.rows('SELECT * FROM real_bot_jobs WHERE id=?',(req['correlation_id'],))[0]
        # Exercise a queued recovery window without making a remote call.
        self.bridge.inputs.prepare(row,req,self.db.settings());self.assertEqual(len(self.db.rows('SELECT * FROM grok_task_inputs')),1)
        malicious=dict(req);malicious['_routine_trigger']=dict(req['_routine_trigger'],text='x'*5000)
        with self.assertRaises(Invalid):request_body(malicious,self.db.settings())


class ReportInputTests(unittest.TestCase):
    setUp=reports.RealReportTests.setUp
    setUpNative=reports.RealReportTests.setUpNative
    connect=reports.RealReportTests.connect
    ready=reports.RealReportTests.ready
    configure=reports.RealReportTests.configure
    at=reports.RealReportTests.at
    incoming=reports.RealReportTests.incoming
    tick=reports.RealReportTests.tick
    one_day=reports.RealReportTests.one_day
    callback=reports.RealReportTests.callback

    def test_report_input_fetch_works_without_chat_history_permission(self):
        self.one_day('draft');req=self.requests[-1]
        self.assertEqual(req['_routine_trigger']['kind'],'report_daily')
        self.assertLessEqual(len(request_body(req,self.db.settings())),4096)
        full=read_full(self.bridge,req)
        self.assertEqual(full['payload']['coverage'],json.loads(req['text'])['coverage'])
        self.assertIn('synthetic work completed',json.dumps(full))
        self.assertNotIn('tool_contract',full)
        with self.assertRaises(PermissionError):
            self.bridge.tools.call(req['correlation_id'],req['result_contract']['headers']['Authorization'],{'tool':'history.search','arguments':{}})
        self.callback(req=req)
        with self.assertRaises(PermissionError):read_full(self.bridge,req)


if __name__=='__main__':unittest.main()
