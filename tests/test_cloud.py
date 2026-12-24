"""Synthetic users and loopback stubs only; never contacts WeChat or Grok."""
import hashlib
import http.client
import json
import os
from pathlib import Path
import secrets
import tempfile
import threading
import unittest
from unittest.mock import patch
from cloud.accounts import Accounts
from cloud.http_common import Error, Handler, Server
from cloud.portal import Portal, PortalHandler, COOKIE
from cloud.manage import configure
from callback_auth import new_callback_token, bearer_token


class StubHandler(Handler):
    def do_GET(self):
        self.reply(200, dict(worker=self.server.identity, path=self.path, key=self.headers.get('X-Cloud-Key')))

    def do_POST(self):
        data=self.json_body()
        if self.path=='/control':
            self.server.enabled=data['enabled']
            return self.reply(200, dict(enabled=data['enabled'],running=data['enabled']))
        self.reply(200, dict(worker=self.server.identity,received=data))


class CloudTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory=tempfile.TemporaryDirectory()
        cls.stubs=[];workers=[]
        for i in range(2):
            s=Server(('127.0.0.1',0),StubHandler)
            s.identity=str(i);s.enabled=False
            threading.Thread(target=s.serve_forever,daemon=True).start()
            cls.stubs.append(s)
            workers.append(dict(tenant=('%032x'%i),host='127.0.0.1',port=s.server_port,gateway_key=secrets.token_urlsafe(32)))
        cls.config=dict(origin='https://cloud.example.com',workers=workers)
        cls.portal=Portal(cls.config,Path(cls.directory.name)/'portal.sqlite3')
        cls.portal.accounts.bootstrap('owner','admin-password-123')
        admin_token,_=cls.portal.accounts.login('owner','admin-password-123','bootstrap')
        cls.admin=cls.portal.accounts.session(admin_token)
        cls.admin_token=admin_token
        cls.user_ids=[];cls.tokens=[]
        for i in range(2):
            identity=cls.portal.accounts.create(cls.admin['id'],'member'+str(i),'initial-password-123')
            cls.user_ids.append(identity)
            token,_=cls.portal.accounts.change_password(identity,'initial-password-123','personal-password-123')
            cls.tokens.append(token)
            cls.portal.control(workers[i]['tenant'])
        cls.server=Server(('127.0.0.1',0),PortalHandler)
        cls.server.portal=cls.portal
        threading.Thread(target=cls.server.serve_forever,daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown();cls.server.server_close()
        for s in cls.stubs:s.shutdown();s.server_close()
        cls.directory.cleanup()

    def call(self,path,data=None,token=None,headers=None):
        h={'Host':'cloud.example.com','Origin':'https://cloud.example.com','Content-Type':'application/json'}
        if token:
            h['Cookie']=COOKIE+'='+token
            user=self.portal.accounts.session(token)
            if user:h['X-CSRF-Token']=user['csrf']
        h.update(headers or {})
        c=http.client.HTTPConnection('127.0.0.1',self.server.server_port,timeout=5)
        try:
            c.request('GET' if data is None else 'POST',path,None if data is None else json.dumps(data),h)
            r=c.getresponse();raw=r.read()
            return r.status,json.loads(raw) if raw and r.getheader('Content-Type','').startswith('application/json') else raw,dict(r.getheaders())
        finally:c.close()

    def test_no_public_registration_or_admin_bootstrap(self):
        for route in ('/api/setup','/api/login','/cloud/api/register','/internal','/control'):
            self.assertIn(self.call(route,{})[0],(401,403,404))
        self.assertEqual(self.call('/cloud/api/users',{})[0],401)
        with self.assertRaises(Error):self.portal.accounts.bootstrap('stranger','another-password-123')

    def test_cookie_is_secure_and_session_is_hashed(self):
        code,d,h=self.call('/cloud/api/login',dict(username='owner',password='admin-password-123'))
        self.assertEqual(code,200)
        for flag in ('Secure','HttpOnly','SameSite=Strict','Path=/'):self.assertIn(flag,h['Set-Cookie'])
        token=h['Set-Cookie'].split(';')[0].split('=',1)[1]
        with self.portal.accounts.tx() as c:
            self.assertFalse(c.execute('SELECT 1 FROM sessions WHERE hash=?',(token,)).fetchone())
            self.assertTrue(c.execute('SELECT 1 FROM sessions WHERE hash=?',(hashlib.sha256(token.encode()).hexdigest(),)).fetchone())

    def test_sessions_choose_workers_and_ignore_forged_routing(self):
        for i,token in enumerate(self.tokens):
            code,d,_=self.call('/api/state',token=token,headers={'X-Tenant-ID':self.config['workers'][1-i]['tenant'],'X-Cloud-Key':'forged'})
            self.assertEqual((code,d['worker']),(200,str(i)))
            self.assertEqual(d['key'],self.config['workers'][i]['gateway_key'])
        self.assertEqual(self.call('/api/state',token=self.admin_token)[0],403)
        self.assertEqual(self.call('/cloud/api/users',token=self.tokens[0])[0],403)

    def test_browser_csrf_origin_and_host_guards(self):
        for headers in ({'X-CSRF-Token':'wrong'},{'Origin':'https://evil.example'},{'Origin':''},{'Host':'evil.example'},{'Sec-Fetch-Site':'cross-site'}):
            self.assertEqual(self.call('/api/wechat/check',{},self.tokens[0],headers)[0],403)

    def test_cookie_alone_never_grants_callback_access(self):
        for route in ('/api/bridge/result','/api/connection/result','/api/bridge/tools/'+'a'*36):
            self.assertEqual(self.call(route,{},self.tokens[0])[0],401)
        self.assertEqual(self.call('/api/bridge/media-authorize/'+'a'*36,token=self.tokens[0])[0],404)

    def test_callback_routing_is_scoped_and_does_not_forward_cookies(self):
        for i,w in enumerate(self.config['workers']):
            token=w['tenant']+'_'+secrets.token_urlsafe(32)
            code,d,_=self.call('/api/connection/result',{'correlation_id':'synthetic','text':'ok'},headers={'Authorization':'Bearer '+token})
            self.assertEqual((code,d['worker']),(200,str(i)))
        self.assertEqual(self.call('/api/connection/result',{},headers={'Authorization':'Bearer '+'f'*32+'_'+secrets.token_urlsafe(32)})[0],401)
        self.assertEqual(self.call('/api/connection/result?upstream=worker-2',{})[0],401)

    def test_capacity_cannot_reuse_a_disabled_account_data_directory(self):
        with self.assertRaises(Error) as raised:
            self.portal.accounts.create(self.admin['id'],'third','initial-password-123')
        self.assertEqual(raised.exception.status,409)

    def test_initial_password_blocks_runtime_and_requires_change(self):
        with tempfile.TemporaryDirectory() as root:
            a=Accounts(Path(root)/'accounts.sqlite3',['slot'])
            a.bootstrap('owner','admin-password-123');t,_=a.login('owner','admin-password-123','admin')
            identity=a.create(a.session(t)['id'],'member','initial-password-123')
            t,_=a.login('member','initial-password-123','member')
            self.assertTrue(a.session(t)['must_change']);self.assertFalse(a.active('slot'))
            a.change_password(identity,'initial-password-123','personal-password-123')
            self.assertIsNone(a.session(t));self.assertTrue(a.active('slot'))

    def test_disable_and_reset_revoke_sessions_and_stop_runtime(self):
        identity=self.user_ids[1];slot=self.config['workers'][1]['tenant']
        try:
            self.assertEqual(self.call('/cloud/api/users/'+identity+'/enabled',dict(enabled=False),self.admin_token)[0],200)
            self.assertFalse(self.stubs[1].enabled)
            self.assertIsNone(self.portal.accounts.session(self.tokens[1]))
            self.assertEqual(self.call('/api/connection/result',{},headers={'Authorization':'Bearer '+slot+'_'+secrets.token_urlsafe(32)})[0],403)
            self.portal.control(slot);self.assertFalse(self.stubs[1].enabled)
            self.portal.accounts.set_enabled(self.admin['id'],identity,True)
            self.portal.accounts.reset(self.admin['id'],identity,'reset-password-123')
            self.assertFalse(self.portal.accounts.active(slot))
            self.portal.accounts.change_password(identity,'reset-password-123','personal-password-123')
        finally:
            self.tokens[1],_=self.portal.accounts.login('member1','personal-password-123','restored')
            self.portal.control(slot)

    def test_sessions_and_rate_limits_survive_restart(self):
        restored=Accounts(self.portal.accounts.path,list(self.portal.workers))
        self.assertEqual(restored.session(self.tokens[0])['id'],self.user_ids[0])
        for _ in range(5):
            with self.assertRaises(Error):restored.login('absent','wrong','rate-test')
        restored=Accounts(self.portal.accounts.path,list(self.portal.workers))
        with self.assertRaises(Error) as raised:restored.login('absent','wrong','rate-test')
        self.assertEqual(raised.exception.status,429)

    def test_cloud_token_is_full_strength_and_desktop_unchanged(self):
        with patch.dict(os.environ,{'WQ_CLOUD':'1','WQ_TENANT_ID':'a'*32}):
            token=new_callback_token();self.assertEqual(len(token),76)
            self.assertEqual(bearer_token('Bearer '+token),token)
        with patch.dict(os.environ,{'WQ_CLOUD':'0','WQ_TENANT_ID':'a'*32}):
            self.assertEqual(len(new_callback_token()),43)

    def test_deployment_never_publishes_workers_or_mounts_docker_socket(self):
        with tempfile.TemporaryDirectory() as root:
            path=Path(root)/'runtime';configure(path,'cloud.example.com',2)
            compose=json.loads((path/'compose.json').read_text())
            self.assertEqual(set(k for k,v in compose['services'].items() if 'ports' in v),{'caddy'})
            self.assertNotIn('docker.sock',json.dumps(compose))
            self.assertNotEqual(compose['services']['worker-1']['networks'],compose['services']['worker-2']['networks'])
            self.assertTrue(compose['services']['worker-1']['read_only'])
            with self.assertRaises(ValueError):configure(path,'cloud.example.com',2)

    def test_existing_proxy_only_exposes_loopback_portal(self):
        with tempfile.TemporaryDirectory() as root:
            path=Path(root)/'runtime';configure(path,'cloud.example.com',2,'existing')
            compose=json.loads((path/'compose.json').read_text())
            self.assertEqual(compose['services']['portal']['ports'],['127.0.0.1:18800:8080'])
            self.assertEqual(compose['services']['caddy']['profiles'],['standalone-tls'])
            self.assertNotIn('ports',compose['services']['worker-1'])

    def test_parallel_static_bundle_loads_never_429_under_h2_burst(self):
        from concurrent.futures import ThreadPoolExecutor
        from cloud.portal import STATIC
        routes = list(STATIC) + ['/?group=test', '/api/state', '/api/connect', '/api/messages']
        with ThreadPoolExecutor(max_workers=len(routes)) as pool:
            statuses = [f.result()[0] for f in [pool.submit(self.call, r, None, self.tokens[0]) for r in routes]]
        self.assertEqual(statuses, [200] * len(routes))



if __name__=='__main__':unittest.main()
