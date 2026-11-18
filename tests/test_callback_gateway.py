import http.client
import json
import secrets
import threading
import unittest
import uuid
import hashlib
import time
from unittest.mock import patch

from callback_gateway import CallbackServer
from callback_auth import result_contract
import test_connections as connection_tests


class GatewayTests(unittest.TestCase):
    setUpClass=classmethod(connection_tests.ConnectionTests.setUpClass.__func__)
    setUp=connection_tests.ConnectionTests.setUp
    tearDown=connection_tests.ConnectionTests.tearDown
    request=connection_tests.ConnectionTests.request
    login=connection_tests.ConnectionTests.login
    configure=connection_tests.ConnectionTests.configure
    start_test=connection_tests.ConnectionTests.start_test

    def test_complete_headers_and_case_insensitive_scheme_still_require_exact_task_token(self):
        identity=str(uuid.uuid4());token=secrets.token_urlsafe(32);events=[]
        with self.db.tx() as c:c.execute('INSERT INTO real_bot_jobs(id,state,callback_hash,deadline,kind) VALUES(?,?,?,?,?)',
            (identity,'waiting',hashlib.sha256(token.encode()).hexdigest(),time.time()+1800,'chat'))
        gateway=CallbackServer(0,self.server.server_port,on_result=lambda *args:events.append(args))
        worker=threading.Thread(target=gateway.serve_forever,daemon=True);worker.start()
        def call(auth):
            client=http.client.HTTPConnection('127.0.0.1',gateway.server_port,timeout=5)
            headers={'Content-Type':'application/json'}
            if auth is not None:headers['Authorization']=auth
            client.request('POST','/api/bridge/result',json.dumps({'correlation_id':identity,'text':'isolated reply'}),headers)
            r=client.getresponse();body=json.loads(r.read());code=r.status;client.close();return code,body
        try:
            for header,reason in [(None,'authorization_missing'),('Bearer callback_token','authorization_placeholder'),('Bearer "'+token+'"','authorization_malformed')]:
                code,body=call(header);self.assertEqual(code,401);self.assertEqual(body['reason'],reason)
            self.assertEqual(call('Bearer '+token.swapcase())[0],403)
            headers=result_contract(token)['headers']
            self.assertEqual(headers['Authorization'],'Bearer '+token)
            self.assertEqual(call('bEaReR   '+token)[0],200)
            self.assertEqual(call(headers['Authorization']),(200,{'ok':True,'duplicate':True}))
            self.assertEqual(self.db.rows('SELECT response FROM real_bot_jobs WHERE id=?',(identity,))[0]['response'],'isolated reply')
            self.assertNotIn(token,json.dumps(events));self.assertNotIn('isolated reply',json.dumps(events))
            self.assertIn(('/api/bridge/result',401,'authorization_placeholder'),events)
        finally:gateway.shutdown();gateway.server_close();worker.join()

    def test_duplicate_authorization_headers_are_rejected(self):
        gateway=CallbackServer(0,self.server.server_port)
        worker=threading.Thread(target=gateway.serve_forever,daemon=True);worker.start()
        try:
            client=http.client.HTTPConnection('127.0.0.1',gateway.server_port,timeout=5)
            raw=json.dumps({'correlation_id':str(uuid.uuid4()),'text':'isolated reply'})
            client.putrequest('POST','/api/bridge/result')
            client.putheader('Authorization','Bearer '+secrets.token_urlsafe(32));client.putheader('Authorization','Bearer '+secrets.token_urlsafe(32))
            client.putheader('Content-Type','application/json');client.putheader('Content-Length',str(len(raw)));client.endheaders(raw.encode())
            r=client.getresponse();body=json.loads(r.read());client.close()
            self.assertEqual(r.status,401);self.assertEqual(body['reason'],'authorization_multiple')
        finally:gateway.shutdown();gateway.server_close();worker.join()

    def test_long_chat_callback_survives_both_http_hops_with_auth(self):
        identity=str(uuid.uuid4());token=secrets.token_urlsafe(32)
        with self.db.tx() as c:c.execute('INSERT INTO real_bot_jobs(id,state,callback_hash,deadline,kind) VALUES(?,?,?,?,?)',
            (identity,'waiting',hashlib.sha256(token.encode()).hexdigest(),time.time()+1800,'chat'))
        gateway=CallbackServer(0,self.server.server_port)
        worker=threading.Thread(target=gateway.serve_forever,daemon=True);worker.start()
        try:
            text='完整中文回复'*8000
            for auth,expected in [(secrets.token_urlsafe(32),403),(token,200),(token,200)]:
                client=http.client.HTTPConnection('127.0.0.1',gateway.server_port,timeout=6)
                client.request('POST','/api/bridge/result',json.dumps({'correlation_id':identity,'text':text}),
                    {'Authorization':'Bearer '+auth,'Content-Type':'application/json'})
                response=client.getresponse();response.read();self.assertEqual(response.status,expected);client.close()
            self.assertEqual(self.db.rows('SELECT response FROM real_bot_jobs WHERE id=?',(identity,))[0]['response'],text)
        finally:gateway.shutdown();gateway.server_close();worker.join()

    def test_gateway_has_no_admin_routes_and_per_test_authenticated_idempotent_results(self):
        self.configure(callback=True)
        self.start_test()
        requests=[]
        with patch('connections.call_bot',side_effect=lambda r,*a,**k:requests.append(r)):
            self.server.connections.tick()
        gateway=CallbackServer(0,self.server.server_port)
        worker=threading.Thread(target=gateway.serve_forever,daemon=True);worker.start()
        def call(path,data=None,token=''):
            client=http.client.HTTPConnection('127.0.0.1',gateway.server_port,timeout=4)
            client.request('GET' if data is None else 'POST',path,None if data is None else json.dumps(data),
                {'Authorization':'Bearer '+token,'Content-Type':'application/json'})
            resp=client.getresponse();value=json.loads(resp.read());code=resp.status;client.close();return code,value
        try:
            req=requests[0];result={'correlation_id':req['correlation_id'],'text':'synthetic reply'}
            for path in ('/','/api/state','/api/setup','/api/wechat/send','//api/connection/result','/api/connection/result?x=1'):
                self.assertEqual(call(path,result,req['callback_token'])[0],404)
            self.assertEqual(call('/api/connection/result',result)[0],401)
            self.assertEqual(call('/api/connection/result',result,secrets.token_urlsafe(32))[0],403)
            self.assertEqual(call('/api/connection/result',result,req['callback_token']),(200,{'ok':True,'duplicate':False}))
            self.assertEqual(call('/api/connection/result',result,req['callback_token']),(200,{'ok':True,'duplicate':True}))
            result['text']='conflict'
            self.assertEqual(call('/api/connection/result',result,req['callback_token'])[0],400)
        finally:
            gateway.shutdown();gateway.server_close();worker.join()


if __name__=='__main__':unittest.main()
