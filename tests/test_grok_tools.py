"""Task tool integration, auth boundaries and real HTTP hops; fake accounts only."""
import hashlib
import http.client
import json
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

import test_real_bridge as fixture
from app import Handler
from callback_gateway import CallbackServer
from db import now
from integrations import Invalid
from media_samples import image_sample
from real_bridge import RealBotBridge
from wechat import ACCOUNT


class GrokToolTests(unittest.TestCase):
    setUpNative=fixture.RealBridgeTests.setUp
    connect=fixture.RealBridgeTests.connect
    ready=fixture.RealBridgeTests.ready
    incoming=fixture.RealBridgeTests.incoming
    submit=fixture.RealBridgeTests.submit
    callback=fixture.RealBridgeTests.callback

    def setUp(self):
        self.setUpNative();self.ready('auto',True)
        self.bridge.context.configure({'enabled':True,'documents':True,'group_id':'100@chatroom','confirmed':True})
        self.bridge.media.configure({'enabled':True,'group_id':'100@chatroom','confirmed':True})
        with self.db.tx() as c:c.execute('UPDATE rules SET cooldown=0')

    def start(self,text='请帮我核对一下'):
        self.incoming(text=text);self.requests=[];self.req=self.submit();return self.req

    def call(self,tool,**args):
        return self.bridge.tools.call(self.req['correlation_id'],self.req['result_contract']['headers']['Authorization'],{'tool':tool,'arguments':args})

    def test_search_pagination_old_history_sender_and_snapshot_scope(self):
        wanted=[]
        for n in range(4):wanted.append(self.incoming(text='预算 100%_'+str(n),mentioned=False,sender_id='friend',timestamp='2026-10-01T00:00:00Z')['id'])
        self.incoming(text='预算 100%_其他群',group_id='wechat:200@chatroom',mentioned=False)
        self.start();self.incoming(text='预算 100%_未来消息',mentioned=False)
        first=self.call('history.search',keyword='100%_',limit=2)['result']
        self.assertEqual([r['message_id'] for r in first['items']],wanted[::-1][:2])
        second=self.call('history.search',keyword='100%_',before_id=first['next_before_id'],limit=2)['result']
        self.assertEqual([r['message_id'] for r in second['items']],wanted[::-1][2:]);self.assertIsNone(second['next_before_id'])
        key=first['items'][0]['member_key']
        self.assertEqual(len(self.call('history.search',member_key=key)['result']['items']),4)
        self.assertEqual(self.call('history.search',**{'from':'2026-11-01T00:00:00+08:00','keyword':'预算'})['result']['items'],[])
        self.assertFalse(self.call('history.search',group_id='200@chatroom')['ok'])
        self.assertFalse(self.call('history.search',**{'from':'2026-10-01'})['ok'])
        self.assertEqual(self.fake.sent,[])

    def test_quoted_message_ids_and_no_cross_group_reads(self):
        source=self.incoming(text='周三交付',mentioned=False,external_id='quoted-id')['id']
        other=self.incoming(text='他群机密',group_id='wechat:200@chatroom',mentioned=False)['id']
        current=self.incoming(text='上面说的是什么时候')
        with self.db.tx() as c:c.execute('INSERT INTO native_message_refs VALUES(?,?,?)',(current['id'],'native-current','quoted-id'))
        self.req=self.submit()
        result=self.call('messages.read',message_ids=[current['id'],other])['result']
        self.assertEqual(result['items'][0]['quoted_message']['message_id'],source)
        self.assertEqual(result['unavailable_ids'],[other]);self.assertNotIn('他群机密',json.dumps(result,ensure_ascii=False))
        payload=json.loads(self.req['text']);self.assertEqual(payload['messages'][0]['message_id'],source)
        self.assertEqual(payload['tool_contract'],self.req['tool_contract'])

    def test_only_grok_reply_is_sent_and_tools_close_on_callback(self):
        self.incoming(text='秘密项目名：星河',mentioned=False)
        self.start();found=self.call('history.search',keyword='秘密项目名')
        self.assertEqual(found['result']['items'][0]['text'],'秘密项目名：星河')
        self.assertEqual(self.fake.sent,[])
        self.callback(self.req,'Grok 已核对，项目叫星河。');self.bridge.tick()
        self.assertEqual([r[3] for r in self.fake.sent],['Grok 已核对，项目叫星河。'])
        with self.assertRaises(PermissionError):self.call('context.info')
        logs=json.dumps(self.db.rows("SELECT detail FROM logs WHERE event='grok.tool'"),ensure_ascii=False)
        self.assertNotIn('秘密项目名',logs);self.assertNotIn(self.req['callback_token'],logs)

    def test_credentials_expiry_rebinding_and_context_revision_revoke(self):
        self.start();t=self.bridge.tools;identity=self.req['correlation_id'];auth=self.req['result_contract']['headers']['Authorization']
        with self.assertRaises(PermissionError):t.call(identity,'Bearer wrong',{'tool':'context.info','arguments':{}})
        with self.db.tx() as c:c.execute('UPDATE real_bot_jobs SET deadline=? WHERE id=?',(time.time()-1,identity))
        with self.assertRaises(PermissionError):self.call('context.info')
        with self.db.tx() as c:c.execute('UPDATE real_bot_jobs SET deadline=? WHERE id=?',(time.time()+1800,identity))
        self.wx.update(wxid='other-account')
        with self.assertRaises(PermissionError):self.call('context.info')
        self.wx.update(wxid='wxid_fixture')
        self.bridge.context.configure({'enabled':True,'documents':True,'group_id':'100@chatroom','confirmed':True})
        with self.assertRaises(PermissionError):self.call('context.info')

    def test_restart_keeps_scope_and_rechecks_after_read(self):
        self.start();self.bridge=RealBotBridge(self.db,self.conn,self.wx);self.svc.real_bridge=self.bridge
        self.assertTrue(self.call('context.info')['ok'])
        original=self.bridge.tools.info
        def close(job,scope,args):
            result=original(job,scope,args);self.callback(self.req,'Grok 正在结束');return result
        with patch.object(self.bridge.tools,'info',side_effect=close):
            with self.assertRaises(PermissionError):self.call('context.info')

    def file(self):
        raw={'external_id':'file-one','account_id':ACCOUNT,'group_id':'wechat:100@chatroom','sender_id':'member','type':'file','text':'预算文件','mentioned':False,'is_self':False,'origin':'user','timestamp':now()}
        mid=self.svc.incoming(raw,trusted_reference=True,native_details={'id':'native-file'})['id']
        data='预算：4800元'.encode();asset={'id':'file-asset','filename':'budget.txt','size':len(data),'sha256':hashlib.sha256(data).hexdigest(),'state':'pending'}
        self.fake.file_assets=lambda _: [asset];self.fake.file_content=lambda _:data;self.downloads=[]
        self.fake.download_file=lambda *args:self.downloads.append(args) or 'download-operation'
        return mid,asset

    def test_document_pending_ready_and_permission_scope(self):
        mid,asset=self.file();self.start()
        self.assertEqual(self.call('documents.read',message_id=mid)['result']['state'],'pending')
        self.call('documents.read',message_id=mid);self.assertEqual(len(self.downloads),1)
        asset['state']='available';result=self.call('documents.read',message_id=mid)['result']
        self.assertEqual(result['text'],'预算：4800元');self.assertFalse(result['partial']);self.assertEqual(self.fake.sent,[])
        self.assertFalse(self.call('documents.read',message_id=mid+100)['ok'])
        self.assertFalse(self.call('documents.read',message_id=mid,path='C:/secret')['ok'])

    def test_media_selection_after_grok_query_and_output_voice_intent(self):
        mid=self.incoming(type='image',text='图片',mentioned=False)['id']
        with self.db.tx() as c:self.bridge.media.remember(c,mid,{'type':'image','is_self':False,'origin':'user'},{'id':'native-image'})
        data=image_sample();asset={'id':'img','state':'available','size':len(data),'sha256':hashlib.sha256(data).hexdigest(),'mime':'image/png','variant':'standard','job_id':'download','retryable':False}
        self.fake.media_assets=lambda *a:[asset];self.fake.file_content=lambda a:data
        self.start('可以调整语音的声音吗，换一个音色看看')
        self.assertNotIn('source_notice',json.loads(self.req['text']))
        self.assertEqual(self.call('media.read',message_id=mid)['result']['state'],'pending')
        self.bridge.media.worker_tick()
        first=self.call('media.read',message_id=mid)['result'];second=self.call('media.read',message_id=mid)['result']
        self.assertEqual(first['url'],second['url']);self.assertEqual(len(self.db.rows('SELECT * FROM chat_media_inputs')),1)
        self.assertEqual(self.bridge.media.input_content(self.req['correlation_id'],0,self.req['result_contract']['headers']['Authorization'])[0],data)

    def test_tasks_only_for_current_owner_and_group(self):
        with self.db.tx() as c:
            for n,owner,group,wx in [(1,'member','100@chatroom','wxid_fixture'),(2,'friend','100@chatroom','wxid_fixture'),(3,'member','200@chatroom','wxid_fixture'),(4,'member','100@chatroom','other')]:
                c.execute('INSERT INTO reminders(id,code,wxid,group_id,owner,content,due,state,created_at,detail) VALUES(?,?,?,?,?,?,?,?,?,?)',
                    (str(n),'R0000000'+str(n),wx,group,owner,'休息',time.time()+600,'pending',now(),''))
        self.start();items=self.call('tasks.list')['result']['items'];self.assertEqual([x['code'] for x in items],['R00000001'])
        self.assertEqual(self.call('tasks.list',code='R00000002')['result']['items'],[])
        self.assertFalse(self.call('tasks.list',owner='friend')['ok'])
        self.assertEqual(self.call('tasks.list',code='R00000001')['result']['items'][0]['state'],'pending')

    def test_two_http_hops_allow_queries_but_deny_admin_and_malformed_requests(self):
        self.incoming(text='预算是300元',mentioned=False);self.start()
        app=ThreadingHTTPServer(('127.0.0.1',0),Handler);app.demo=False;app.store=self.db;app.bridge=self.bridge
        def for_job(identity):
            if identity!=self.req['correlation_id']:raise PermissionError('unknown')
            return self.bridge
        app.workspaces=SimpleNamespace(for_job=for_job)
        thread=threading.Thread(target=app.serve_forever,daemon=True);thread.start()
        gateway=CallbackServer(0,app.server_port);worker=threading.Thread(target=gateway.serve_forever,daemon=True);worker.start()
        self.addCleanup(app.server_close);self.addCleanup(app.shutdown);self.addCleanup(gateway.server_close);self.addCleanup(gateway.shutdown)
        path='/api/bridge/tools/'+self.req['correlation_id']
        def request(raw,path=path,auth=None,method='POST'):
            client=http.client.HTTPConnection('127.0.0.1',gateway.server_port,timeout=5)
            client.request(method,path,raw.encode(),{'Content-Type':'application/json','Authorization':auth or self.req['result_contract']['headers']['Authorization']})
            response=client.getresponse();body=json.loads(response.read());client.close();return response.status,body
        raw=json.dumps({'tool':'history.search','arguments':{'keyword':'预算'}},ensure_ascii=False)
        status,result=request(raw);self.assertEqual(status,200);self.assertEqual(result['result']['items'][0]['text'],'预算是300元')
        self.assertEqual(request(raw,auth='Bearer '+'x'*43)[0],403)
        self.assertEqual(request(raw,path='/api/state')[0],404)
        self.assertEqual(request(raw,path=path+'?group=other')[0],404)
        self.assertEqual(request(raw,method='GET')[0],404)
        self.assertEqual(request('{"tool":"history.search","tool":"context.info","arguments":{}}')[0],400)
        self.callback(self.req,'Grok 已核对');self.assertEqual(request(raw)[0],403)

    def test_production_legacy_reply_engine_cannot_send_or_generate_reports(self):
        self.start();self.assertFalse(self.db.demo)
        with patch('service.mock_bot') as local:self.svc.tick();local.assert_not_called()
        with self.db.tx() as c:
            with self.assertRaises(Invalid):self.svc._finish(c,'unused','平台生成的回答')
        with self.assertRaises(Invalid):self.svc.report(1,'2026-11-17')
        self.assertEqual(self.fake.sent,[])


if __name__=='__main__':unittest.main()
