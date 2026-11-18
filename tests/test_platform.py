import concurrent.futures
import http.client
import json
import os
from pathlib import Path
import secrets
import socket
import sys
import threading
import time
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from app import ConsoleServer
from db import Store
from integrations import Invalid, Simulator, WeChatAdapter, validate_url, call_bot
from service import Service
from local_credentials import save_bot_token, bot_token, allowed_hosts

ARTIFACTS = Path(__file__).resolve().parents[1]/'.test-artifacts'


class PlatformTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.run_dir = ARTIFACTS / ('run-'+time.strftime('%Y%m%d-%H%M%S')+'-'+secrets.token_hex(3))

    def setUp(self):
        self.data_dir = self.run_dir/self._testMethodName
        self.server = ConsoleServer(0,self.data_dir,demo=True)
        self.thread = threading.Thread(target=self.server.serve_forever,daemon=True)
        self.thread.start()
        self.db,self.svc=self.server.store,self.server.service
        self.cookie=''
        self.csrf=''
        self.password=secrets.token_urlsafe(24)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def request(self,path,data=None,headers=None):
        conn=http.client.HTTPConnection('127.0.0.1',self.server.server_port,timeout=10)
        h={'Content-Type':'application/json','Cookie':self.cookie,'X-CSRF-Token':self.csrf}
        h.update(headers or {})
        conn.request('GET' if data is None else 'POST',path,body=None if data is None else json.dumps(data),headers=h)
        r=conn.getresponse()
        raw=r.read()
        content=json.loads(raw) if 'application/json' in r.getheader('Content-Type','') else raw
        cookie=r.getheader('Set-Cookie')
        code=r.status
        conn.close()
        return code,content,cookie

    def login(self):
        code,data,cookie=self.request('/api/setup',{'username':'tester','password':self.password})
        self.assertEqual(code,200,data)
        self.cookie=cookie.split(';')[0]
        self.csrf=data['csrf']

    def message(self,**kwargs):
        return dict({'external_id':secrets.token_hex(10),'account_id':'sim-account','group_id':'sim-group','sender_id':'member-1','type':'text','text':'今天完成了接口设计','mentioned':True,'is_self':False,'origin':'user'},**kwargs)

    def rule(self,**kwargs):
        return self.svc.save_rule(dict({'id':1,'name':'测试规则','group_id':'sim-group','enabled':True,'mention_only':True,'keyword':'','cooldown':0},**kwargs))

    def external(self):
        settings=self.db.settings()
        settings.update(auto_chat=True,bot_mode='webhook',webhook_url='https://bot.example.org/bridge')
        with self.db.tx() as c:
            c.execute('UPDATE settings SET value=?',(json.dumps(settings),))
        self.rule()

    def test_auth_setup_login_csrf_and_safe_defaults(self):
        self.assertEqual(self.request('/')[0],200)
        self.assertTrue(self.request('/api/status')[1]['setup_required'])
        self.assertEqual(self.request('/api/state')[0],403)
        self.assertEqual(self.request('/api/setup',{'username':'a','password':'short'})[0],400)
        self.login()
        state=self.request('/api/state')[1]
        for key in ('auto_chat','scheduler','real_send'):
            self.assertFalse(state['settings'][key])
        self.assertEqual(state['accounts'][1]['status'],'未连接')
        self.assertIn('未连接真实 Grok Bot',state['bot_status'])
        self.assertNotIn(self.password,json.dumps(state))
        self.assertEqual(self.request('/api/settings',{'scheduler':True}, {'X-CSRF-Token':''})[0],403)
        self.assertEqual(self.request('/api/setup',{'username':'a','password':self.password})[0],400)
        self.request('/api/logout',{})
        self.assertEqual(self.request('/api/state')[0],403)
        code,d,cookie=self.request('/api/login',{'username':'tester','password':self.password})
        self.assertEqual(code,200)
        self.assertIn('HttpOnly',cookie)
        self.assertIn('SameSite=Strict',cookie)
        self.assertTrue(cookie.startswith('wechat_console_'+str(self.server.server_port)+'='))

    def test_rate_limit(self):
        self.login()
        for _ in range(5):
            self.assertEqual(self.request('/api/login',{'username':'tester','password':'wrong'})[0],403)
        self.assertEqual(self.request('/api/login',{'username':'tester','password':self.password})[0],429)

    def test_bot_preferences_require_login_and_csrf_and_persist(self):
        from bot_preferences import DEFAULT
        self.assertEqual(self.request('/api/context/preferences')[0],403)
        self.login()
        self.assertEqual(self.request('/api/context/preferences')[1]['config']['recent_hours'],72)
        self.assertEqual(self.request('/api/context/preferences',dict(DEFAULT,recent_hours=168),{'X-CSRF-Token':''})[0],403)
        code,body,_=self.request('/api/context/preferences',dict(DEFAULT,recent_hours=168,summary_days=60))
        self.assertEqual(code,200,body);self.assertEqual(body['config']['recent_hours'],168)
        self.assertEqual(self.request('/api/context/preferences')[1]['config']['summary_days'],60)
        self.assertEqual(self.request('/api/context/memory/save',{'text':'备注'},{'X-CSRF-Token':''})[0],403)
        self.assertEqual(self.request('/api/context/memory/remove',{'id':'unknown'},{'X-CSRF-Token':''})[0],403)

    def test_personal_reports_require_login_and_config_requires_csrf(self):
        for path in ('/api/personal-reports','/api/personal-reports/contacts?search=owner','/api/personal-reports/image/unknown'):
            self.assertEqual(self.request(path)[0],403)
        self.login()
        code,data,_=self.request('/api/personal-reports');self.assertEqual(code,200);self.assertFalse(data['config']['enabled'])
        self.assertEqual(self.request('/api/personal-reports/config',{}, {'X-CSRF-Token':''})[0],403)
        self.assertEqual(self.request('/personal.js')[0],200)

    def test_origin_host_input_and_secret_safety(self):
        self.login()
        self.assertEqual(self.request('/api/state',headers={'Host':'evil.test'})[0],403)
        self.assertEqual(self.request('/api/settings',{}, {'Origin':'https://evil.test'})[0],403)
        self.assertEqual(self.request('/api/settings',{'real_send':True})[0],400)
        self.assertEqual(self.request('/api/settings',{'token':'secret'})[0],400)
        self.assertEqual(self.request('/api/simulate',self.message(mentioned='yes'))[0],400)
        self.assertEqual(self.request('/api/simulate',self.message(text='a'*8001))[0],400)
        self.assertEqual(self.request('/api/simulate',self.message(timestamp='yesterday'))[0],400)
        with patch.dict(os.environ,{'BOT_WEBHOOK_TOKEN':'SECRET-'+secrets.token_hex(24)}):
            state=self.request('/api/state')[1]
            self.assertTrue(state['secrets']['BOT_WEBHOOK_TOKEN'])
            self.assertNotIn(os.environ['BOT_WEBHOOK_TOKEN'],json.dumps(state))

    def test_simulation_duplicate_concurrency_and_persistence(self):
        self.login()
        self.rule()
        d=self.message()
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            results=list(pool.map(lambda _:self.svc.incoming(d,manual=True),range(6)))
        self.assertEqual(sum(not r['duplicate'] for r in results),1)
        self.assertEqual(len(self.db.rows('SELECT * FROM messages')),2)
        new=Service(Store(self.data_dir/'console.sqlite3',demo=True))
        self.assertTrue(new.incoming(d,manual=True)['duplicate'])
        self.assertEqual(new.messages({'account_id':'sim-account','group_id':'sim-group'})['total'],2)
        self.assertEqual(new.messages({'from':'2099-01-01T00:00:00+08:00'})['total'],0)
        self.assertEqual(new.messages({'account_id':'wechat-pending'})['total'],0)

    def test_rules_and_loop_prevention(self):
        self.rule(keyword='设计',cooldown=60)
        self.assertEqual(self.svc.incoming(self.message(mentioned=False),True)['decision'],'mention_required')
        self.assertEqual(self.svc.incoming(self.message(text='hello'),True)['decision'],'keyword_miss')
        first=self.svc.incoming(self.message(),True)
        self.assertEqual(first['decision'],'matched_mock')
        self.assertEqual(self.svc.incoming(self.message(),True)['decision'],'cooldown')
        for fields in ({'is_self':True},{'sender_id':'sim-self'},{'origin':'bot'},{'correlation_id':first['correlation_id']},{'external_id':'sim-out-any'}):
            self.assertEqual(self.svc.incoming(self.message(**fields),True)['decision'],'self_or_loop')
        self.assertEqual(len(self.db.rows("SELECT * FROM messages WHERE direction='out'")),1)

    def test_group_configuration_and_unsupported_types(self):
        self.login()
        self.rule()
        self.assertEqual(self.request('/api/groups',{'id':'sim-group','name':'测试改名','enabled':True,'allow_reply':False,'daily':True})[0],200)
        self.assertEqual(self.svc.incoming(self.message(),True)['decision'],'group_reply_disabled')
        self.assertEqual(self.svc.incoming(self.message(type='image'),True)['decision'],'unsupported_reply_type')
        for kind in ('image','voice','video'):
            with self.assertRaises(Invalid):
                Simulator().send(kind,'x',idempotency_key='one')
        with self.assertRaises(Invalid):
            WeChatAdapter().send('text','x',idempotency_key='one')

    def test_inbound_auth_and_auto_chat_gate(self):
        d=self.message()
        self.assertEqual(self.request('/api/inbound',d)[0],403)
        token=secrets.token_urlsafe(32)
        with patch.dict(os.environ,{'INBOUND_TOKEN':token}):
            headers={'Authorization':'Bearer '+token}
            self.assertEqual(self.request('/api/inbound',d,headers)[1]['decision'],'auto_chat_disabled')
            self.assertTrue(self.request('/api/inbound',d,headers)[1]['duplicate'])
            self.svc.save_settings({'auto_chat':True})
            self.assertEqual(self.request('/api/inbound',self.message(),headers)[1]['decision'],'matched_mock')

    def test_report_idempotency_timezone_and_scheduler(self):
        self.login()
        self.rule()
        self.svc.incoming(self.message(timestamp='2026-11-14T16:30:00+00:00'),True)
        self.svc.incoming(self.message(timestamp='2026-11-14T15:59:00+00:00'),True)
        self.svc.incoming(self.message(timestamp='2026-11-14T17:00:00+00:00',is_self=True),True)
        d={'id':1,'name':'北京日报','group_id':'sim-group','enabled':True,'time':'21:00','timezone':'Asia/Shanghai','prompt':'待办'}
        self.assertEqual(self.request('/api/tasks',d)[0],200)
        self.svc.tick(datetime(2026,11,15,14,tzinfo=timezone.utc))
        self.assertEqual(len(self.db.rows('SELECT * FROM reports')),0)
        self.svc.save_settings({'scheduler':True})
        self.svc.tick(datetime(2026,11,15,14,tzinfo=timezone.utc))
        self.svc.tick(datetime(2026,11,15,14,tzinfo=timezone.utc))
        r=self.request('/api/reports/preview',{'task_id':1,'date':'2026-11-15'})[1]
        self.assertTrue(r['duplicate'])
        self.assertIn('收录 1 条',r['text'])
        self.assertIn('模拟日报',r['text'])
        self.assertEqual(len(self.db.rows('SELECT * FROM reports')),1)

    def test_webhook_ssrf_checks(self):
        with patch.dict(os.environ,{'BOT_ALLOWED_WEBHOOK_HOSTS':'bot.example.org,127.0.0.1,localhost'}):
            for url in ('http://bot.example.org','https://bot.example.org:8443','https://user:secret@bot.example.org','https://bot.example.org/?token=x','https://unlisted.example.org'):
                with self.assertRaises(Invalid):validate_url(url)
            for ip in ('127.0.0.1','10.0.0.1','169.254.169.254','::1','fc00::1'):
                with patch('integrations.socket.getaddrinfo',return_value=[(socket.AF_INET,socket.SOCK_STREAM,6,'',(ip,443))]):
                    with self.assertRaises(Invalid):validate_url('https://bot.example.org/hook')
            with patch('integrations.socket.getaddrinfo',return_value=[(socket.AF_INET,socket.SOCK_STREAM,6,'',('8.8.8.8',443))]):
                self.assertEqual(validate_url('https://bot.example.org/hook')[2],['8.8.8.8'])

    def test_webhook_retry_and_callback_idempotency(self):
        self.external()
        r=self.svc.incoming(self.message())
        with patch('service.call_bot',side_effect=TimeoutError('secret-must-not-log')):
            self.svc.tick()
        job=self.db.rows('SELECT * FROM jobs')[0]
        self.assertEqual(job['state'],'queued')
        self.assertEqual(job['attempts'],1)
        with self.db.tx() as c:c.execute('UPDATE jobs SET next_at=0')
        with patch('service.call_bot',return_value=None) as call:
            self.svc.tick()
            self.assertEqual(call.call_args.args[0]['correlation_id'],r['correlation_id'])
        payload={'correlation_id':r['correlation_id'],'text':'外部 Bot 测试结果（桩）'}
        self.assertEqual(self.request('/api/bot/callback',payload)[0],403)
        token=secrets.token_urlsafe(32)
        with patch.dict(os.environ,{'BOT_CALLBACK_TOKEN':token}):
            headers={'Authorization':'Bearer '+token}
            self.assertFalse(self.request('/api/bot/callback',payload,headers)[1]['duplicate'])
            self.assertTrue(self.request('/api/bot/callback',payload,headers)[1]['duplicate'])
            self.assertEqual(self.request('/api/bot/callback',dict(payload,text='冲突'),headers)[0],400)
        self.assertEqual(len(self.db.rows("SELECT * FROM messages WHERE direction='out'")),1)
        self.assertNotIn('secret-must-not-log',json.dumps(self.db.rows('SELECT * FROM logs')))

    def test_timeout_exhaustion_and_crash_recovery(self):
        self.external()
        r=self.svc.incoming(self.message())
        with patch('service.call_bot',return_value=None):self.svc.tick()
        with self.db.tx() as c:c.execute('UPDATE jobs SET deadline=0')
        with patch('service.call_bot',return_value=None):self.svc.tick()
        self.assertEqual(self.db.rows('SELECT attempts FROM jobs')[0]['attempts'],2)
        with self.db.tx() as c:c.execute('UPDATE jobs SET deadline=0,attempts=3')
        self.svc.tick()
        self.assertEqual(self.db.rows('SELECT state FROM jobs')[0]['state'],'failed')
        with self.assertRaises(Invalid):self.svc.callback({'correlation_id':r['correlation_id'],'text':'late'})

    def test_real_wechat_rejected_and_mock_endpoint(self):
        self.login()
        self.assertEqual(self.request('/api/simulate',self.message(account_id='wechat-pending'))[0],400)
        self.assertEqual(self.request('/api/mock-bot',{'text':'hi','correlation_id':'x'})[0],403)
        with patch.dict(os.environ,{'BOT_WEBHOOK_TOKEN':'test-only-'+secrets.token_hex(20)}):
            r=self.request('/api/mock-bot',{'text':'hi','correlation_id':'x'},{'Authorization':'Bearer '+os.environ['BOT_WEBHOOK_TOKEN']})
            self.assertEqual(r[0],200)
            self.assertIn('模拟 Grok Bot',r[1]['text'])

    def test_transport_mapping_redirect_and_response_validation(self):
        settings=self.db.settings()
        settings.update(webhook_url='https://bot.example.org/hook',text_field='correlation_id',correlation_field='request_id')
        request={'correlation_id':'uuid-123','text':'test-message','kind':'chat'}
        with patch.dict(os.environ,{'BOT_WEBHOOK_TOKEN':secrets.token_urlsafe(32)}), patch('integrations.validate_url',return_value=('bot.example.org','/hook',['8.8.8.8'])), patch('integrations.PinnedHTTPS') as https:
            conn=https.return_value
            response=conn.getresponse.return_value
            response.status=200
            response.read.return_value=json.dumps({'request_id':'uuid-123','text':'result'}).encode()
            self.assertEqual(call_bot(request,settings),'result')
            payload=json.loads(conn.request.call_args.kwargs['body'])
            self.assertEqual(payload['correlation_id'],'test-message')
            self.assertEqual(payload['request_id'],'uuid-123')
            self.assertEqual(conn.request.call_args.kwargs['headers']['Idempotency-Key'],'uuid-123')
            https.assert_called_with('bot.example.org','8.8.8.8',10)
            response.status=302
            with self.assertRaises(Invalid):call_bot(request,settings)
            response.status=200
            response.read.return_value=b'{"request_id":"wrong","text":"bad"}'
            with self.assertRaises(Invalid):call_bot(request,settings)
            response.read.return_value=b'x'*65537
            with self.assertRaises(Invalid):call_bot(request,settings)

    def routine(self):
        self.external()
        with patch('service.validate_url'):
            s=self.svc.save_settings({'bot_mode':'grok_routine','max_attempts':3})
        self.assertEqual(s['max_attempts'],1)

    def test_grok_routine_http_200_is_acceptance_not_completion(self):
        self.routine()
        settings=self.db.settings()
        with patch.dict(os.environ,{'BOT_WEBHOOK_TOKEN':'provider-key'}), patch('integrations.validate_url',return_value=('bot.example.org','/hook',['8.8.8.8'])), patch('integrations.PinnedHTTPS') as https:
            response=https.return_value.getresponse.return_value
            response.status=200
            response.read.return_value=b'accepted'
            self.assertIsNone(call_bot({'correlation_id':'r-1','text':'safe test'},settings))
            response.status=202
            with self.assertRaises(Invalid):call_bot({'correlation_id':'r-1','text':'safe test'},settings)
        result=self.svc.incoming(self.message())
        with patch('service.call_bot',return_value=None):self.svc.tick()
        job=self.db.rows('SELECT * FROM jobs')[0]
        self.assertEqual(job['state'],'waiting')
        self.assertGreater(job['deadline']-time.time(),1700)
        self.assertEqual(len(self.db.rows("SELECT * FROM messages WHERE direction='out'")),0)
        payload={'correlation_id':result['correlation_id'],'text':'Routine callback test'}
        self.assertFalse(self.svc.callback(payload)['duplicate'])
        self.assertTrue(self.svc.callback(payload)['duplicate'])

    def test_grok_routine_does_not_retrigger_on_ambiguous_delivery(self):
        self.routine()
        result=self.svc.incoming(self.message())
        with patch('service.call_bot',side_effect=TimeoutError) as call:
            self.svc.tick()
            self.svc.tick()
            self.assertEqual(call.call_count,1)
        self.assertEqual(self.db.rows('SELECT state FROM jobs')[0]['state'],'uncertain')
        self.svc.callback({'correlation_id':result['correlation_id'],'text':'Delayed but valid result'})
        self.assertEqual(self.db.rows('SELECT state FROM jobs')[0]['state'],'completed')

    def test_grok_routine_expiration_does_not_retrigger(self):
        self.routine()
        self.svc.incoming(self.message())
        with patch('service.call_bot',return_value=None) as call:
            self.svc.tick()
            with self.db.tx() as c:c.execute('UPDATE jobs SET deadline=0')
            self.svc.tick()
            self.svc.tick()
            self.assertEqual(call.call_count,1)
        self.assertEqual(self.db.rows('SELECT state FROM jobs')[0]['state'],'failed')

    def test_queued_jobs_keep_their_transport_mode(self):
        self.external()
        self.svc.incoming(self.message())
        with patch('service.validate_url'):self.svc.save_settings({'bot_mode':'grok_routine'})
        with patch('service.call_bot') as call:
            self.svc.tick()
            call.assert_not_called()
        self.assertEqual(self.db.rows('SELECT state FROM jobs')[0]['state'],'queued')

    @unittest.skipUnless(os.name=='nt','Windows DPAPI only')
    def test_windows_encrypted_key_live_reload_and_no_api_disclosure(self):
        self.login()
        self.routine()
        token=secrets.token_urlsafe(32)
        with patch.dict(os.environ,{'BOT_WEBHOOK_TOKEN':''}):
            self.assertFalse(self.request('/api/state')[1]['secrets']['BOT_WEBHOOK_TOKEN'])
            save_bot_token(self.data_dir,token)
            encrypted=(self.data_dir/'bot-webhook-token.dpapi').read_bytes()
            self.assertNotIn(token.encode(),encrypted)
            self.assertEqual(bot_token(self.data_dir),token)
            state=self.request('/api/state')[1]
            self.assertTrue(state['secrets']['BOT_WEBHOOK_TOKEN'])
            self.assertNotIn(token,json.dumps(state))
            self.assertEqual(bot_token(self.data_dir/'other'), '')
            (self.data_dir/'bot-webhook-token.dpapi').write_bytes(b'invalid-test-ciphertext')
            self.assertEqual(bot_token(self.data_dir),'')
        self.assertNotIn(token,json.dumps(self.db.rows('SELECT * FROM logs')))

    @unittest.skipUnless(os.name=='nt','Windows DPAPI only')
    def test_encrypted_key_used_for_outbound_transport_without_network(self):
        self.routine()
        token=secrets.token_urlsafe(32)
        save_bot_token(self.data_dir,token)
        with patch.dict(os.environ,{'BOT_WEBHOOK_TOKEN':''}), patch('integrations.validate_url',return_value=('bot.example.org','/hook',['8.8.8.8'])), patch('integrations.PinnedHTTPS') as https:
            response=https.return_value.getresponse.return_value
            response.status=200
            response.read.return_value=b'ok'
            self.assertIsNone(call_bot({'correlation_id':'dpapi-test','text':'test'},self.db.settings(),data_dir=self.data_dir))
            self.assertEqual(https.return_value.request.call_args.kwargs['headers']['Authorization'],'Bearer '+token)
        with patch.dict(os.environ,{'BOT_WEBHOOK_TOKEN':'process-override'}):
            self.assertEqual(bot_token(self.data_dir),token)

    def test_local_allowlist_isolated_and_still_blocks_private_addresses(self):
        (self.data_dir/'webhook-hosts.json').write_text(json.dumps(['bot.example.org']),encoding='utf-8')
        with patch.dict(os.environ,{'BOT_ALLOWED_WEBHOOK_HOSTS':''}):
            self.assertEqual(allowed_hosts(self.data_dir),{'bot.example.org'})
            self.assertEqual(allowed_hosts(self.data_dir/'other'),set())
            with patch('integrations.socket.getaddrinfo',return_value=[(socket.AF_INET,socket.SOCK_STREAM,6,'',('127.0.0.1',443))]):
                with self.assertRaises(Invalid):validate_url('https://bot.example.org',data_dir=self.data_dir)


if __name__=='__main__':unittest.main(verbosity=2)
