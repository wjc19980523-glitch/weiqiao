"""Self-service wizard contract tests; no requests to an actual Bot."""
import concurrent.futures
import json
import os
import secrets
import socket
import time
import unittest
import uuid
from unittest.mock import patch
import test_platform as helpers
from connections import Connections
from integrations import BotHTTPError
from local_credentials import bot_token, allowed_hosts


PUBLIC=[(socket.AF_INET,socket.SOCK_STREAM,6,'',('8.8.8.8',443))]
ORIGINAL_DNS=socket.getaddrinfo
def test_dns(host,*args,**kwargs):
    if host in ('127.0.0.1','localhost'):
        return ORIGINAL_DNS(host,*args,**kwargs)
    return PUBLIC


class ConnectionTests(unittest.TestCase):
    setUp=helpers.PlatformTests.setUp
    tearDown=helpers.PlatformTests.tearDown
    request=helpers.PlatformTests.request
    login=helpers.PlatformTests.login

    @classmethod
    def setUpClass(cls):
        cls.run_dir=helpers.ARTIFACTS/('wizard-'+time.strftime('%Y%m%d-%H%M%S')+'-'+secrets.token_hex(3))

    def configure(self,callback=False):
        self.login()
        self.token=secrets.token_urlsafe(32)
        d={'name':'测试 Bot','mode':'grok_routine','url':'https://bot.example.org/routine',
           'key':self.token,'callback_url':'https://relay.example.org/api/connection/result' if callback else ''}
        with patch('integrations.socket.getaddrinfo',side_effect=test_dns):
            code,result,_=self.request('/api/connection/config',d)
        self.assertEqual(code,200,result)
        return d

    def start_test(self):
        d={'confirmed':True,'request_id':str(uuid.uuid4())}
        with patch('integrations.socket.getaddrinfo',side_effect=test_dns):
            code,result,_=self.request('/api/connection/test',d)
        self.assertEqual(code,200,result)
        return d,result

    def test_second_launch_cannot_mutate_running_database(self):
        from app import ConsoleServer
        with self.db.tx() as c:c.execute("UPDATE wechat_profile SET value=?",(json.dumps({'state':'online','wxid':'fixture','last_verified':12345}),))
        before=self.db.rows('SELECT value FROM wechat_profile')
        with self.assertRaises(OSError):ConsoleServer(self.server.server_port,self.data_dir)
        self.assertEqual(before,self.db.rows('SELECT value FROM wechat_profile'))

    def test_context_requires_login_csrf_and_known_scope(self):
        for path in ('/api/context','/api/context/document/1'):self.assertEqual(self.request(path)[0],403)
        self.assertEqual(self.request('/api/context/config',{})[0],403)
        self.login()
        self.assertFalse(self.request('/api/context')[1]['config']['enabled'])
        self.assertFalse(self.request('/api/context')[1]['config']['documents'])
        for path in ('/api/context/config','/api/context/retry-file','/api/bridge/capability-test'):
            self.assertEqual(self.request(path,{}, {'X-CSRF-Token':''})[0],403)
            self.assertEqual(self.request(path,{})[0],400)
        self.assertEqual(self.request('/api/context/config',{'enabled':True,'documents':True,'group_id':'not-confirmed','confirmed':True})[0],400)
        self.assertEqual(self.request('/api/context/document/1')[0],400)

    def test_reminder_admin_csrf_validation_and_static_assets(self):
        self.assertEqual(self.request('/api/reminders')[0],403)
        for path in ('/api/reminders/config','/api/reminders/cancel'):
            self.assertEqual(self.request(path,{})[0],403)
        self.login()
        self.assertFalse(self.request('/api/reminders')[1]['config']['enabled'])
        for path in ('/api/reminders/config','/api/reminders/cancel'):
            self.assertEqual(self.request(path,{}, {'X-CSRF-Token':''})[0],403)
            self.assertEqual(self.request(path,{})[0],400)
        self.assertEqual(self.request('/api/reminders/config',{'enabled':True,'group_id':'fake','confirmed':True})[0],400)
        for path in ('/workspace.js','/workspace.css'):
            code,body,_=self.request(path);self.assertEqual(code,200);self.assertGreater(len(body),1000)

    def test_config_auth_csrf_encryption_blank_key_and_no_remote_call(self):
        self.assertEqual(self.request('/api/connection/config',{})[0],403)
        with patch('connections.call_bot') as remote:
            config=self.configure()
            self.assertEqual(self.request('/api/connection/config',config,{'X-CSRF-Token':''})[0],403)
            before=(self.data_dir/'bot-webhook-token.dpapi').read_bytes()
            config['key']=''
            with patch('integrations.socket.getaddrinfo',side_effect=test_dns):
                response=self.request('/api/connection/config',config)[1]
            remote.assert_not_called()
        self.assertEqual(before,(self.data_dir/'bot-webhook-token.dpapi').read_bytes())
        self.assertNotIn(self.token,json.dumps(response))
        self.assertNotIn(self.token,before.decode('latin1'))
        self.assertTrue(response['key_configured'])
        self.assertFalse(response['trigger_verified'])
        self.assertIn('bot.example.org',allowed_hosts(self.data_dir))
        self.assertFalse(self.db.settings()['auto_chat'])
        self.assertFalse(self.db.settings()['real_send'])

    def test_key_header_paste_and_bad_urls_fail_without_mutation(self):
        config=self.configure()
        original=self.server.connections.fingerprint()
        config.update(url='https://127.0.0.1/routine',key='replacement-key')
        private=[(socket.AF_INET,socket.SOCK_STREAM,6,'',('127.0.0.1',443))]
        with patch('integrations.socket.getaddrinfo',side_effect=test_dns):
            self.assertEqual(self.request('/api/connection/config',config)[0],400)
        self.assertEqual(original,self.server.connections.fingerprint())
        config.update(url='https://bot.example.org/routine',callback_url='https://bot.example.org/routine/')
        with patch('integrations.socket.getaddrinfo',side_effect=test_dns):
            self.assertEqual(self.request('/api/connection/config',config)[0],400)
        self.assertEqual(original,self.server.connections.fingerprint())
        config['callback_url']=''
        config.update(url='https://bot.example.org/routine',key='Authorization: Bearer '+self.token)
        with patch('integrations.socket.getaddrinfo',side_effect=test_dns):
            self.assertEqual(self.request('/api/connection/config',config)[0],200)
        self.assertEqual(bot_token(self.data_dir),self.token)

    def test_check_is_free_of_provider_calls(self):
        self.configure()
        with patch('connections.call_bot') as remote,patch('integrations.socket.getaddrinfo',side_effect=test_dns):
            result=self.request('/api/connection/check',{})[1]
        remote.assert_not_called()
        self.assertTrue(result['ready'])
        self.assertFalse(result['sent'])
        self.assertEqual(self.db.rows('SELECT count(*) AS n FROM connection_tests')[0]['n'],0)

    def test_feedback_preview_and_configuration_require_admin_and_csrf(self):
        from feedback import DEFAULTS
        config=dict(DEFAULTS,group_id='',confirmed=True)
        self.assertEqual(self.request('/api/feedback/preview')[0],403)
        self.assertEqual(self.request('/api/feedback/config',config)[0],403)
        self.login()
        with patch('real_bridge.call_bot') as remote:
            self.assertEqual(self.request('/api/feedback/config',config,{'X-CSRF-Token':''})[0],403)
            self.assertEqual(self.request('/api/feedback/config',config)[0],200)
            code,result,_=self.request('/api/feedback/preview')
            self.assertEqual(code,200);self.assertTrue(result['local_only']);self.assertEqual(result['count'],0)
            remote.assert_not_called()

    def test_real_reports_auth_csrf_preview_and_closed_generation(self):
        from reporting import DEFAULTS
        config=dict(DEFAULTS,group_id='',confirmed=True)
        self.assertEqual(self.request('/api/real-reports')[0],403)
        self.assertEqual(self.request('/api/real-reports/config',config)[0],403)
        self.assertEqual(self.request('/api/report-image/00000000-0000-0000-0000-000000000000')[0],403)
        self.assertEqual(self.request('/api/real-reports/send-image',{'id':'x','confirmed':True})[0],403)
        self.assertEqual(self.request('/api/real-reports/sample',{'request_id':'x','confirmed':True})[0],403)
        self.login()
        with patch('real_bridge.call_bot') as remote:
            self.assertEqual(self.request('/api/real-reports/config',config,{'X-CSRF-Token':''})[0],403)
            self.assertEqual(self.request('/api/real-reports/send-image',{'id':'x','confirmed':True},{'X-CSRF-Token':''})[0],403)
            self.assertEqual(self.request('/api/real-reports/sample',{'request_id':'x','confirmed':True},{'X-CSRF-Token':''})[0],403)
            self.assertEqual(self.request('/api/report-image/00000000-0000-0000-0000-000000000000')[0],400)
            self.assertEqual(self.request('/api/real-reports/config',config)[0],200)
            self.assertEqual(self.request('/api/real-reports/generate',{'kind':'report_daily','date':'2026-11-01','confirmed':True})[0],400)
            code,preview,_=self.request('/api/real-reports/preview',{'kind':'report_daily','date':'2026-11-01'})
            self.assertEqual(code,200);self.assertTrue(preview['local_only'])
            self.assertEqual(preview['coverage']['source_count'],0)
            self.assertEqual(self.request('/api/real-reports/preview',{'kind':'unexpected','date':'bad'})[0],400)
            remote.assert_not_called()

    def test_old_accepted_test_does_not_block_changed_callback_configuration(self):
        config=self.configure();self.start_test()
        with patch('connections.call_bot',return_value=None):self.server.connections.tick()
        self.assertEqual(self.db.rows('SELECT state FROM connection_tests')[0]['state'],'accepted')
        config['callback_url']='https://relay.example.org/api/connection/result'
        with patch('integrations.socket.getaddrinfo',side_effect=test_dns):
            self.assertEqual(self.request('/api/connection/config',config)[0],200)
        self.assertEqual(self.db.rows('SELECT state FROM connection_tests')[0]['state'],'changed')
        with self.db.tx() as c:c.execute('UPDATE connection_tests SET deadline=?',(time.time()+1700,))
        self.start_test()
        self.assertEqual(self.db.rows('SELECT count(*) AS n FROM connection_tests')[0]['n'],2)

    def test_connection_page_uses_live_shared_wechat_status(self):
        self.login()
        self.server.wechat.update(state='online',wxid='wxid_fixture',last_verified=time.time(),detail='synthetic live status')
        state=self.request('/api/state')[1]
        connection=self.request('/api/connection')[1]
        self.assertEqual(connection['wechat_connected'],state['wechat']['connected'])
        self.assertEqual(connection['wechat_status']['detail'],'synthetic live status')
        self.server.wechat.update(state='disconnected',last_verified=0,detail='synthetic disconnected')
        self.assertFalse(self.request('/api/connection')[1]['wechat_status']['connected'])

    def test_explicit_confirmation_concurrent_dedup_and_persistence(self):
        self.configure()
        request={'confirmed':False,'request_id':str(uuid.uuid4())}
        self.assertEqual(self.request('/api/connection/test',request)[0],400)
        request['confirmed']=True
        with patch('integrations.socket.getaddrinfo',side_effect=test_dns),concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            results=list(pool.map(lambda _:self.server.connections.start_test(request),range(6)))
        self.assertEqual(sum(not x['duplicate'] for x in results),1)
        with patch('connections.call_bot',return_value=None) as remote:
            self.server.connections.tick()
            self.server.connections.tick()
            self.assertEqual(remote.call_count,1)
        self.assertEqual(self.db.rows('SELECT state FROM connection_tests')[0]['state'],'accepted')
        self.assertTrue(Connections(self.db).start_test(request)['duplicate'])
        self.assertEqual(self.db.rows('SELECT count(*) AS n FROM messages')[0]['n'],0)

    def test_result_auth_race_dedup_redaction_and_automatic_evidence(self):
        self.configure(callback=True)
        _,started=self.start_test()
        receipt={}
        def transport(request,settings,data_dir=None):
            receipt.update(request)
            payload={'correlation_id':request['correlation_id'],'text':'result '+self.token+' '+request['callback_token']}
            self.assertEqual(self.request('/api/connection/result',payload,{'Authorization':'Bearer wrong'})[0],403)
            result=self.request('/api/connection/result',payload,{'Authorization':'Bearer '+request['callback_token']})
            self.assertEqual(result[0],200,result)
            return None
        with patch('connections.call_bot',side_effect=transport):self.server.connections.tick()
        snapshot=self.request('/api/connection')[1]
        self.assertTrue(snapshot['return_verified'])
        self.assertEqual(snapshot['latest']['state'],'received')
        self.assertNotIn(self.token,json.dumps(snapshot))
        self.assertNotIn(receipt['callback_token'],json.dumps(snapshot))
        payload={'correlation_id':started['id'],'text':'result '+self.token+' '+receipt['callback_token']}
        header={'Authorization':'Bearer '+receipt['callback_token']}
        self.assertTrue(self.request('/api/connection/result',payload,header)[1]['duplicate'])
        self.assertEqual(self.request('/api/connection/result',dict(payload,text='conflict'),header)[0],400)
        self.assertNotIn(receipt['callback_token'],json.dumps(self.db.rows('SELECT * FROM logs')))

    def test_manual_import_does_not_claim_automatic_return(self):
        self.configure()
        _,started=self.start_test()
        with patch('connections.call_bot',return_value=None):self.server.connections.tick()
        result=self.request('/api/connection/review',{'correlation_id':started['id'],'text':'manually checked'})
        self.assertEqual(result[0],200)
        snapshot=self.request('/api/connection')[1]
        self.assertEqual(snapshot['latest']['state'],'reviewed')
        self.assertFalse(snapshot['return_verified'])
        self.assertFalse(snapshot['wechat_connected'])

    def test_no_retries_after_timeout_expiry_or_process_recovery(self):
        self.configure()
        self.start_test()
        with patch('connections.call_bot',side_effect=TimeoutError('do not log '+self.token)) as remote:
            self.server.connections.tick()
            self.server.connections.tick()
            self.assertEqual(remote.call_count,1)
        self.assertEqual(self.db.rows('SELECT state FROM connection_tests')[0]['state'],'uncertain')
        with self.db.tx() as c:c.execute('UPDATE connection_tests SET deadline=0')
        with patch('connections.call_bot') as remote:Connections(self.db).tick()
        remote.assert_not_called()
        self.assertEqual(self.db.rows('SELECT state FROM connection_tests')[0]['state'],'expired')
        self.assertNotIn(self.token,json.dumps(self.db.rows('SELECT * FROM logs')))

    def test_config_change_cancels_unsent_test(self):
        config=self.configure()
        self.start_test()
        config['url']='https://bot.example.org/different'
        config['key']=''
        with patch('integrations.socket.getaddrinfo',side_effect=test_dns):
            self.request('/api/connection/config',config)
        with patch('connections.call_bot') as remote:self.server.connections.tick()
        remote.assert_not_called()
        snapshot=self.request('/api/connection')[1]
        self.assertIsNone(snapshot['latest'])
        self.assertFalse(snapshot['history'][0]['current_config'])
        self.assertEqual(snapshot['history'][0]['state'],'changed')

    def test_actionable_http_error_and_close_before_send(self):
        self.configure()
        _,started=self.start_test()
        with patch('connections.call_bot',side_effect=BotHTTPError(401)):self.server.connections.tick()
        snapshot=self.request('/api/connection')[1]
        self.assertEqual(snapshot['latest']['state'],'failed')
        self.assertIn('401',snapshot['latest']['detail'])
        with self.db.tx() as c:c.execute('UPDATE connection_tests SET deadline=0')
        _,started=self.start_test()
        self.assertEqual(self.request('/api/connection/close',{'id':started['id']})[0],200)
        with patch('connections.call_bot') as remote:self.server.connections.tick()
        remote.assert_not_called()
