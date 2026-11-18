"""Synthetic media only. No real Bot or WeChat calls."""
import hashlib
import http.client
import io
import json
import secrets
import threading
import time
import unittest
import uuid
import wave
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
import test_real_bridge as bridge_tests
import test_connections as connections
from media_samples import image_sample,voice_sample
from media_bytes import inspect_media
from integrations import Invalid
from callback_gateway import CallbackServer
from real_bridge import RealBotBridge

class MediaTests(unittest.TestCase):
    setUp=bridge_tests.RealBridgeTests.setUp
    connect=bridge_tests.RealBridgeTests.connect
    ready=bridge_tests.RealBridgeTests.ready
    incoming=bridge_tests.RealBridgeTests.incoming
    submit=bridge_tests.RealBridgeTests.submit
    callback=bridge_tests.RealBridgeTests.callback

    def enable(self,mode='draft'):
        self.ready(mode,True)
        self.m=self.bridge.media
        self.m.configure({'enabled':True,'group_id':'100@chatroom','confirmed':True})
        with self.db.tx() as c:c.execute('UPDATE rules SET cooldown=0')

    def asset(self,kind='image',**changes):
        self.incoming(type=kind,text='media',mentioned=False)
        mid=self.db.rows('SELECT max(id) AS id FROM messages')[0]['id']
        with self.db.tx() as c:self.m.remember(c,mid,{'type':kind,'is_self':False,'origin':'user'},{'id':'native-'+str(mid)})
        data=image_sample() if kind=='image' else voice_sample()
        value={'id':'asset-'+str(mid),'state':'available','size':len(data),'sha256':hashlib.sha256(data).hexdigest(),
          'mime':'image/png' if kind=='image' else 'audio/wav','variant':'standard' if kind=='image' else 'normal','job_id':'download-job','retryable':False}
        value.update(changes)
        self.fake.media_assets=lambda *a:[value]
        self.fake.file_content=lambda a:data
        return mid,value

    def test_own_media_read_while_plain_media_does_not_trigger_bot(self):
        self.enable();mid,a=self.asset()
        self.assertEqual(self.db.rows('SELECT id FROM real_bot_jobs'),[])
        self.incoming(text='看看我刚发的图片')
        with patch('real_bridge.call_bot') as remote:self.bridge.tick();remote.assert_not_called()
        self.m.worker_tick()
        with self.db.tx() as c:c.execute('UPDATE real_bot_jobs SET next_prepare=0')
        req=self.submit();self.assertEqual(len(req['attachments']),1)
        data,mime=self.m.input_content(req['correlation_id'],0,'Bearer '+req['callback_token'])
        self.assertEqual(data,image_sample());self.assertEqual(mime,'image/png')
        self.callback(req);self.bridge.tick()
        self.assertEqual(self.fake.sent,[])
        with self.assertRaises(PermissionError):self.m.input_content(req['correlation_id'],0,'Bearer '+req['callback_token'])

    def test_no_implicit_other_member_media_and_output_intent_not_input(self):
        self.enable();self.asset('voice')
        self.incoming(text='听我刚发的语音',sender_id='other')
        missing=self.submit();payload=json.loads(missing['text'])
        self.assertIn('未找到',payload['source_notice']);self.assertEqual(missing['attachments'],[])
        self.callback(missing,'Grok：还没有收到你自己的语音。');self.bridge.tick();self.requests=[]
        self.incoming(text='用语音读出来：你好')
        req=self.submit();self.assertEqual(req['attachments'],[])

    def test_explicit_quote_can_select_other_member_media(self):
        self.enable();mid,a=self.asset()
        ext=self.db.rows('SELECT external_id FROM messages WHERE id=?',(mid,))[0]['external_id']
        self.incoming(text='解释这张图',sender_id='other')
        message=self.db.rows('SELECT * FROM messages ORDER BY id DESC LIMIT 1')[0]
        with self.db.tx() as c:
            c.execute('INSERT OR REPLACE INTO native_message_refs VALUES(?,?,?)',(message['id'],'quoted-native',ext))
            self.assertEqual(self.m.select(c,message['id'],message),mid)

    def test_thumbnail_fallback_and_explicit_retry_download_only(self):
        self.enable();mid,a=self.asset(variant='thumbnail')
        high=dict(a,id='higher',state='failed',variant='standard',retryable=True)
        self.fake.media_assets=lambda *args:[high,a]
        self.m.read(mid);self.m.worker_tick();self.assertEqual(self.m.row(mid)['variant'],'thumbnail')
        retries=[];self.fake.retry_download=lambda *args:retries.append(args)
        self.m.retry({'message_id':mid});self.m.worker_tick()
        self.assertEqual(retries,[('download-job','higher')]);self.assertEqual(self.m.row(mid)['retried'],1)
        self.assertEqual(self.fake.sent,[])

    def test_multiple_downloads_are_fair(self):
        self.enable();first,a=self.asset(state='pending');second,b=self.asset('voice')
        self.m.read(first);self.m.read(second)
        self.fake.media_assets=lambda mid,*args:[a if mid=='native-'+str(first) else b]
        self.fake.download_media=lambda *args:{'id':'pending-download'}
        self.fake.file_content=lambda a:voice_sample()
        self.m.worker_tick();self.m.worker_tick()
        self.assertEqual(self.m.row(second)['state'],'ready');self.assertEqual(self.m.row(first)['state'],'downloading')

    def test_restart_registers_only_existing_trusted_native_references(self):
        self.enable()
        self.incoming(type='image',text='old stored image',mentioned=False)
        mid=self.db.rows('SELECT max(id) AS id FROM messages')[0]['id']
        with self.db.tx() as c:c.execute('INSERT INTO native_message_refs VALUES(?,?,?)',(mid,'trusted-old-native',''))
        self.incoming(type='voice',text='no trusted reference',mentioned=False)
        restarted=RealBotBridge(self.db,self.conn,self.wx)
        self.assertEqual(restarted.media.row(mid)['state'],'registered')
        self.assertEqual(len(self.db.rows('SELECT * FROM chat_media')),1)
        self.assertEqual(self.fake.sent,[])

    def new_test(self,sample='outputs'):
        request={'sample':sample,'confirmed':True,'request_id':str(uuid.uuid4())}
        result=self.m.test(request);self.assertTrue(self.m.test(request)['duplicate']);req=self.submit()
        return req,'Bearer '+req['callback_token']

    def test_synthetic_inputs_use_real_bytes_and_never_real_context(self):
        self.enable();req,auth=self.new_test('voice')
        self.assertEqual(self.m.input_content(req['correlation_id'],0,auth),(voice_sample(),'audio/wav'))
        self.assertEqual(json.loads(req['text'])['messages'],[])
        self.assertEqual(self.fake.sent,[])

    def test_output_auth_idempotency_conflict_expiry_and_drafts(self):
        self.enable();req,auth=self.new_test();identity=req['correlation_id']
        with self.assertRaises(PermissionError):self.m.receive_output(identity,0,image_sample(),'image/png','image','Bearer wrong')
        self.assertFalse(self.m.receive_output(identity,0,image_sample(),'image/png','image',auth)['duplicate'])
        self.assertTrue(self.m.receive_output(identity,0,image_sample(),'image/png','image',auth)['duplicate'])
        with self.assertRaises(Invalid):self.m.receive_output(identity,0,voice_sample(),'audio/wav','voice',auth)
        with self.assertRaises(Invalid):self.m.receive_output(identity,4,image_sample(),'image/png','image',auth)
        with self.assertRaises(Invalid):self.m.receive_output(identity,1,b'<svg/>','image/svg+xml','image',auth)
        self.callback(req);self.bridge.tick()
        self.assertEqual(self.m.snapshot()['outgoing'][0]['state'],'draft');self.assertEqual(self.fake.sent,[])
        with self.assertRaises(PermissionError):self.m.receive_output(identity,1,voice_sample(),'audio/wav','voice',auth)

    def mock_sender(self):
        self.media_sent=[]
        self.fake.upload_media=lambda data,mime,kind:'uploaded-'+kind
        def start(wxid,target,source,key,kind):
            self.media_sent.append(kind)
            result={'uploadReadbackVerified':True} if kind=='image' else {'nativeReceipt':{'status':'server_accepted','serviceCode':0,'clientIdMatches':True,'serverMessageId':'100002'},'chunks':[{'index':0,'state':'accepted','serverMessageId':'100002','durationMs':2000}]}
            return {'id':'native-send-'+kind,'accountId':'console-test','kind':'send','sourceId':source,'threadId':target,
              'state':'accepted','serverMessageId':'100001' if kind=='image' else '100002','result':result}
        self.fake.start_media=start

    def test_image_and_voice_auto_output_receipts_once(self):
        self.enable('auto');self.mock_sender();self.incoming(text='画一个图，用语音回答')
        req=self.submit();auth='Bearer '+req['callback_token'];identity=req['correlation_id']
        for slot,data,mime,kind in [(0,image_sample(),'image/png','image'),(1,voice_sample(),'audio/wav','voice')]:self.m.receive_output(identity,slot,data,mime,kind,auth)
        self.callback(req);self.bridge.tick();self.bridge.tick();self.bridge.tick();self.bridge.tick()
        self.assertEqual(self.media_sent,['image','voice']);self.assertEqual(self.bridge.snapshot()['history'][0]['state'],'sent')
        self.assertEqual(self.db.rows("SELECT quality FROM media_outbox WHERE kind='image'")[0]['quality'],'standard')
        self.callback(req);self.bridge.tick();self.assertEqual(self.media_sent,['image','voice'])
        self.assertEqual(self.db.rows("SELECT count(*) n FROM messages WHERE direction='out' AND type IN ('image','voice')")[0]['n'],2)

    def test_changed_scope_blocks_pending_media(self):
        self.enable('auto');self.mock_sender();self.incoming(text='画一个图');req=self.submit()
        self.m.receive_output(req['correlation_id'],0,image_sample(),'image/png','image','Bearer '+req['callback_token'])
        self.callback(req);self.bridge.tick();self.m.configure({'enabled':False,'group_id':'100@chatroom','confirmed':True});self.bridge.tick()
        self.assertEqual(self.media_sent,[])

    def test_uncertain_manual_send_never_retries_after_restart(self):
        self.enable();self.mock_sender();d=self.m.delivery.draft(str(uuid.uuid4()),voice_sample(),'audio/wav','voice')
        with patch.object(self.fake,'start_media',side_effect=TimeoutError()):self.m.delivery.send({'id':d['id'],'confirmed':True})
        restarted=RealBotBridge(self.db,self.conn,self.wx)
        self.assertEqual(restarted.media.delivery.send({'id':d['id'],'confirmed':True})['state'],'uncertain')
        self.assertEqual(self.media_sent,[])

    def test_missing_receipt_evidence_cannot_claim_sent(self):
        self.enable();self.mock_sender();d=self.m.delivery.draft(str(uuid.uuid4()),image_sample(),'image/png','image')
        old=self.fake.start_media
        def no_proof(*a):r=old(*a);r['result']={};return r
        self.fake.start_media=no_proof
        self.assertEqual(self.m.delivery.send({'id':d['id'],'confirmed':True})['state'],'uncertain')
        self.assertEqual(self.db.rows("SELECT id FROM messages WHERE direction='out'"),[])

    def test_real_voice_receipt_reconciles_old_timeout_without_resend(self):
        self.enable('auto');self.mock_sender();self.incoming(text='用语音回答');req=self.submit()
        self.m.receive_output(req['correlation_id'],0,voice_sample(),'audio/wav','voice','Bearer '+req['callback_token'])
        self.callback(req);self.bridge.tick()
        row=self.m.snapshot()['outgoing'][0];identity=row['id']
        receipt=self.fake.start_media('wxid_fixture','100@chatroom','uploaded-voice','fixture-key','voice')
        with self.db.tx() as c:
            c.execute("UPDATE media_outbox SET state='uncertain',source_id='uploaded-voice',native_job='native-send-voice',deadline=0 WHERE id=?",(identity,))
            c.execute("UPDATE real_bot_jobs SET state='expired',deadline=0 WHERE id=?",(req['correlation_id'],))
        self.fake.media_job=lambda *a:receipt
        self.media_sent.clear();restarted=RealBotBridge(self.db,self.conn,self.wx);restarted.tick()
        self.assertEqual(restarted.media.delivery.row(identity)['state'],'sent')
        self.assertEqual(self.db.rows('SELECT state FROM real_bot_jobs WHERE id=?',(req['correlation_id'],))[0]['state'],'sent')
        restarted.media.delivery.reconcile({'id':identity});self.assertEqual(self.media_sent,[])
        self.assertEqual(self.db.rows("SELECT count(*) n FROM messages WHERE type='voice' AND direction='out'")[0]['n'],1)

    def test_failed_image_recovery_reuses_same_task_and_cannot_repeat_post(self):
        self.enable();self.mock_sender();identity=self.m.delivery.draft(str(uuid.uuid4()),image_sample(),'image/png','image')['id']
        failed={'id':'native-send-image','accountId':'console-test','kind':'send','sourceId':'uploaded-image','threadId':'100@chatroom',
          'state':'failed','phase':'readback','reason':'transport_unavailable','attempts':1,'retryable':True,'serverMessageId':None,'result':{'messageIds':[]}}
        self.fake.start_media=lambda *a:dict(failed);self.m.delivery.send({'id':identity,'confirmed':True})
        self.assertEqual(self.m.delivery.row(identity)['retryable'],1)
        self.fake.media_job=lambda *a:dict(failed)
        calls=[]
        def retry(*a):calls.append(a);return dict(failed,state='queued',attempts=2,retryable=False)
        self.fake.retry_image_readback=retry
        with patch.object(self.fake,'upload_media',side_effect=AssertionError('must not reupload')):
            self.m.delivery.retry_send({'id':identity,'confirmed':True});self.m.delivery.retry_send({'id':identity,'confirmed':True})
        self.assertEqual(calls,[('native-send-image','uploaded-image','100@chatroom')])
        self.assertEqual(self.m.delivery.row(identity)['native_job'],'native-send-image')

    def test_standard_replacement_stays_once_only_through_restart_and_lost_response(self):
        self.enable();self.mock_sender();identity=self.m.delivery.draft(str(uuid.uuid4()),image_sample(),'image/png','image')['id']
        failed={'id':'native-send-image','accountId':'console-test','kind':'send','sourceId':'uploaded-image','threadId':'100@chatroom',
          'state':'failed','phase':'readback','reason':'transport_unavailable','attempts':2,'retryable':True,'serverMessageId':None,'result':{'messageIds':[]}}
        self.fake.start_media=lambda *a:dict(failed);self.m.delivery.send({'id':identity,'confirmed':True})
        with self.db.tx() as c:c.execute("UPDATE media_outbox SET quality='original' WHERE id=?",(identity,))
        self.fake.media_job=lambda *a:dict(failed)
        calls=[]
        def replace(*a):calls.append(a);raise TimeoutError()
        self.fake.replace_failed_image_standard=replace
        self.m.delivery.send_standard({'id':identity,'confirmed':True})
        restarted=RealBotBridge(self.db,self.conn,self.wx);restarted.tick()
        restarted.media.delivery.send_standard({'id':identity,'confirmed':True})
        row=restarted.media.delivery.row(identity)
        self.assertEqual(row['state'],'uncertain');self.assertEqual(row['native_job'],'')
        self.assertEqual(row['previous_native_job'],'native-send-image');self.assertEqual(len(calls),1)
        with self.assertRaises(Invalid):restarted.media.delivery.reconcile({'id':identity})

    def test_standard_replacement_records_new_receipt_without_reupload(self):
        self.enable();self.mock_sender();identity=self.m.delivery.draft(str(uuid.uuid4()),image_sample(),'image/png','image')['id']
        failed={'id':'native-send-image','accountId':'console-test','kind':'send','sourceId':'uploaded-image','threadId':'100@chatroom',
          'state':'failed','phase':'readback','reason':'transport_unavailable','attempts':2,'retryable':True,'serverMessageId':None,'result':{'messageIds':[]}}
        self.fake.start_media=lambda *a:dict(failed);self.m.delivery.send({'id':identity,'confirmed':True})
        with self.assertRaises(Invalid):self.m.delivery.send_standard({'id':identity,'confirmed':True})
        with self.db.tx() as c:c.execute("UPDATE media_outbox SET quality='original' WHERE id=?",(identity,))
        self.fake.media_job=lambda *a:dict(failed)
        accepted=dict(failed,id='standard-job',state='accepted',serverMessageId='12345',result={'uploadReadbackVerified':True})
        calls=[]
        def replace(*a):calls.append(a);return accepted
        self.fake.replace_failed_image_standard=replace
        with patch.object(self.fake,'upload_media',side_effect=AssertionError('must not reupload')):
            self.assertEqual(self.m.delivery.send_standard({'id':identity,'confirmed':True})['state'],'sent')
            self.m.delivery.send_standard({'id':identity,'confirmed':True})
        self.assertEqual(len(calls),1);self.assertEqual(self.m.delivery.row(identity)['previous_native_job'],'native-send-image')
        self.assertEqual(self.m.delivery.row(identity)['native_job'],'standard-job')

    def test_unknown_submission_receipts_only_reconcile_never_retry(self):
        self.enable();self.mock_sender();identity=self.m.delivery.draft(str(uuid.uuid4()),image_sample(),'image/png','image')['id']
        with self.db.tx() as c:c.execute("UPDATE media_outbox SET state='failed',source_id='uploaded-image',native_job='native-send-image' WHERE id=?",(identity,))
        base={'id':'native-send-image','accountId':'console-test','kind':'send','sourceId':'uploaded-image','threadId':'100@chatroom',
          'state':'failed','phase':'readback','reason':'transport_unavailable','attempts':1,'retryable':True,'serverMessageId':None,'result':{'messageIds':[]}}
        for changes in [{'phase':'submitting'},{'state':'needs_review'},{'attempts':3},{'result':{'messageIds':['already-submitted']}},{'serverMessageId':'1234'}]:
            self.fake.media_job=lambda *a:dict(base,**changes)
            with self.assertRaises(Invalid):self.m.delivery.retry_send({'id':identity,'confirmed':True})
            with self.assertRaises(Invalid):self.m.delivery.send_standard({'id':identity,'confirmed':True})
        self.wx.pause();self.fake.media_job=lambda *a:base
        with self.assertRaises(Invalid):self.m.delivery.retry_send({'id':identity,'confirmed':True})
        with self.assertRaises(Invalid):self.m.delivery.send_standard({'id':identity,'confirmed':True})

    def test_formats_duration_and_cache_integrity(self):
        self.enable();inspect_media(image_sample(),'image/png','image');inspect_media(voice_sample(),'audio/wav','voice')
        for data,mime,kind in [(b'<html>','image/png','image'),(b'xx','audio/mpeg','voice'),(image_sample(),'image/png','voice')]:
            with self.assertRaises(Invalid):inspect_media(data,mime,kind)
        out=io.BytesIO()
        with wave.open(out,'wb') as f:f.setnchannels(1);f.setsampwidth(2);f.setframerate(8000);f.writeframes(b'\0\0'*8000*61)
        with self.assertRaises(Invalid):inspect_media(out.getvalue(),'audio/wav','voice')
        info=self.m.bytes.put(image_sample(),'image/png','image');(self.m.bytes.directory/info['name']).write_bytes(b'corrupt')
        with self.assertRaises(Invalid):self.m.bytes.read(info)

    def test_mp3_frames_enforce_duration_and_reject_truncation(self):
        # MPEG-2 Layer III, 48 kbps / 24 kHz: 144 bytes, 24 ms per frame.
        frame=bytes.fromhex('fff36400')+bytes(140)
        inspect_media(frame*80,'audio/mpeg','voice')
        for bad in (frame[:-1],frame*2501,b'ID3'+bytes(50),frame+b'not audio'):
            with self.assertRaises(Invalid):inspect_media(bad,'audio/mpeg','voice')

    def test_slow_webhook_does_not_hold_locks_and_callback_race_survives(self):
        self.enable();self.bridge.submit_pool=ThreadPoolExecutor(max_workers=4)
        entered=threading.Event();release=threading.Event();requests=[]
        def blocked(req,*args,**kw):requests.append(req);entered.set();release.wait(10)
        try:
            with patch('real_bridge.call_bot',side_effect=blocked):
                self.incoming();started=time.monotonic();self.bridge.tick()
                self.assertLess(time.monotonic()-started,1);self.assertTrue(entered.wait(2))
                self.assertTrue(self.wx.lock.acquire(timeout=.2));self.wx.lock.release()
                self.callback(requests[0]);self.bridge.tick()
                self.assertEqual(self.bridge.snapshot()['history'][0]['state'],'draft')
                release.set()
        finally:release.set();self.bridge.submit_pool.shutdown(wait=True)
        self.assertEqual(self.bridge.snapshot()['history'][0]['state'],'draft')

class MediaGatewayTests(unittest.TestCase):
    setUpClass=classmethod(connections.ConnectionTests.setUpClass.__func__)
    setUp=connections.ConnectionTests.setUp
    tearDown=connections.ConnectionTests.tearDown
    request=connections.ConnectionTests.request
    login=connections.ConnectionTests.login

    def test_admin_media_requires_auth_csrf(self):
        self.assertEqual(self.request('/api/media')[0],403)
        self.assertEqual(self.request('/api/media/config',{})[0],403)
        for path in ['/api/media/receipt','/api/media/retry-send','/api/media/send-standard']:self.assertEqual(self.request(path,{})[0],403)
        self.login();self.assertEqual(self.request('/api/media')[0],200)
        self.assertEqual(self.request('/api/media/config',{}, {'X-CSRF-Token':''})[0],403)
        for path in ['/api/media/receipt','/api/media/retry-send','/api/media/send-standard']:
            self.assertEqual(self.request(path,{}, {'X-CSRF-Token':''})[0],403)
            self.assertEqual(self.request(path,{})[0],400)
        self.assertEqual(self.request('/media.js')[0],200)

    def test_scoped_binary_two_http_hops_and_closed_admin_routes(self):
        identity=str(uuid.uuid4());token=secrets.token_urlsafe(32);m=self.server.bridge.media
        with self.db.tx() as c:
            c.execute('INSERT INTO real_bot_jobs(id,state,callback_hash,deadline,kind) VALUES(?,?,?,?,?)',(identity,'waiting',hashlib.sha256(token.encode()).hexdigest(),time.time()+1800,'chat'))
            c.execute('INSERT INTO chat_media_tests VALUES(?,?)',(identity,'image'))
        m.attach_input(identity,m.bytes.put(image_sample(),'image/png','image'),'synthetic')
        gateway=CallbackServer(0,self.server.server_port);thread=threading.Thread(target=gateway.serve_forever,daemon=True);thread.start()
        def call(method,path,body=None,auth=token,mime='image/png',kind='image'):
            c=http.client.HTTPConnection('127.0.0.1',gateway.server_port,timeout=5)
            c.request(method,path,body,{'Authorization':'Bearer '+auth,'Content-Type':mime,'X-Media-Kind':kind})
            r=c.getresponse();data=r.read();code=r.status;c.close();return code,data
        try:
            with patch.object(self.server.bridge,'_valid',return_value=True):
                url='/api/bridge/media/'+identity+'/0';out='/api/bridge/output/'+identity+'/0'
                self.assertEqual(call('GET',url),(200,image_sample()))
                self.assertEqual(call('GET',url,auth=secrets.token_urlsafe(32))[0],403)
                self.assertEqual(call('POST',out,image_sample())[0],200)
                self.assertTrue(json.loads(call('POST',out,image_sample())[1])['duplicate'])
                self.assertEqual(call('POST',out,voice_sample(),mime='audio/wav',kind='voice')[0],400)
                for path in ('/','/api/state','/api/bridge/media-authorize/'+identity,url+'?x=1',url+'/../1','//api/bridge/media/'+identity+'/0'):
                    self.assertEqual(call('GET',path)[0],404)
                with self.db.tx() as c:c.execute('UPDATE real_bot_jobs SET deadline=0')
                self.assertEqual(call('GET',url)[0],403);self.assertEqual(call('POST',out,image_sample())[0],403)
        finally:gateway.shutdown();gateway.server_close();thread.join()

if __name__=='__main__':unittest.main()
