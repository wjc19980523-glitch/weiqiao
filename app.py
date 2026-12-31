"""Loopback-only personal console; Python 3.12+, bundled PDF parser only."""
import argparse
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import signal
import sqlite3
import sys
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs
from db import Store, log
from service import Service, string, integer, Invalid
from integrations import Simulator, WeChatAdapter, mock_bot
from local_credentials import bot_token
from connections import Connections
from launch import backend_version
from wechat import WeChatConnection, ReferenceAdapter

ROOT = Path(__file__).resolve().parent
BACKEND_VERSION = backend_version()


def password_hash(password, salt):
    return hashlib.scrypt(password.encode(),salt=bytes.fromhex(salt),n=16384,r=8,p=1).hex()


class ConsoleServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, port, data_dir, *, demo=False):
        # Claim the port before touching live state; a second launch must be harmless.
        super().__init__(('127.0.0.1',port), Handler)
        self.demo = demo
        self.store = Store(Path(data_dir) / 'console.sqlite3', demo=demo)
        self.service = Service(self.store)
        self.connections = Connections(self.store)
        transport_path = Path(data_dir) / 'wechat-transport.json'
        transport = json.loads(transport_path.read_text(encoding='utf-8')) if transport_path.exists() else {'adapter': 'reference' if demo else 'agent-wechat'}
        if transport == {'adapter': 'agent-wechat'}:
            from native_connection import NativeWeChatConnection
            self.wechat = NativeWeChatConnection(self.store, self.service)
        elif transport == {'adapter': 'reference'}:
            self.wechat = WeChatConnection(self.store, self.service)
        else:
            raise ValueError('Invalid local WeChat transport selection')
        from callback_runtime import CallbackRuntime
        self.callback_runtime = CallbackRuntime(data_dir,port)
        recovered=self.callback_runtime.recover(self.connections.profile()['callback_url'])
        receiver_restored=recovered and self.connections.snapshot()['return_verified']
        from real_bridge import RealBotBridge
        self.bridge = RealBotBridge(self.store, self.connections, self.wechat, receiver_restored=receiver_restored,async_submit=True)
        self.service.real_bridge = self.bridge
        if self.wechat.adapter_kind == 'agent-wechat':
            from core_features import CoreFeatures
            CoreFeatures(self.bridge, self.callback_runtime)
        from group_workspaces import GroupWorkspaces
        self.workspaces=GroupWorkspaces(self,receiver_restored=receiver_restored)
        from personal_reports import PersonalReportSettings
        self.personal_reports=PersonalReportSettings(self)
        self.halt = threading.Event()
        from connection_setup import ConnectionSetup
        self.setup = ConnectionSetup(self)
        if not demo:self.setup.restore_fixed_receiver()

    def worker(self):
        while not self.halt.wait(.5):
            try:
                self.connections.tick()
                self.service.tick()
                self.bridge.tick()
                self.workspaces.tick('bridge')
            except Exception:
                with self.store.tx() as c:
                    log(c,'worker.error','任务执行异常；检查本地配置','ERROR')

    def wechat_worker(self):
        while not self.halt.wait(.4):
            try:
                if hasattr(self.bridge, 'core_features'):
                    self.bridge.core_features.prepare_receive()
                self.wechat.tick()
                self.workspaces.tick('wechat')
                self.setup.tick()
            except Exception:
                self.wechat.update(state='disconnected',last_verified=0,detail='微信接入处理异常，已停止本次接收')
                with self.store.tx() as c:
                    log(c,'wechat.worker_error','微信接入处理异常；未记录敏感响应','ERROR')

    def reminder_worker(self):
        from reminder_dispatcher import ReminderDispatcher
        dispatcher=ReminderDispatcher()
        try:
            while not self.halt.wait(1.0):
                dispatcher.tick((('primary',self),*self.workspaces.items()))
        finally:dispatcher.close()

    def media_worker(self):
        while not self.halt.wait(1):
            try:
                self.bridge.media.worker_tick()
                self.workspaces.tick('media')
            except Exception:
                with self.store.tx() as c:log(c,'media.worker_error','媒体处理异常；未记录附件或凭据','ERROR')


class Handler(BaseHTTPRequestHandler):
    server_version = 'LocalConsole/1'

    def log_message(self, *args):
        pass  # No URLs, headers or submitted values in HTTP access logs.

    @property
    def db(self):
        return self.server.store

    @property
    def cookie_name(self):
        return 'wechat_console_'+str(self.server.server_port)

    def reply(self, code, payload, cookie=None, content_type='application/json; charset=utf-8'):
        # Windows may reset a closed socket with an unread POST body before a
        # 403 reaches the caller. Drain bounded, framed bytes without parsing or
        # processing an unauthenticated payload.
        if self.command=='POST' and not getattr(self,'body_read',False):
            lengths=self.headers.get_all('Content-Length',[])
            if len(lengths)==1 and lengths[0].isdigit() and int(lengths[0])<=65536 and not self.headers.get('Transfer-Encoding'):
                try:self.rfile.read(int(lengths[0]))
                except OSError:pass
            self.body_read=True
        body = payload if isinstance(payload, bytes) else json.dumps(payload,ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type',content_type)
        self.send_header('Content-Length',str(len(body)))
        self.send_header('Cache-Control','no-store')
        self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('X-Frame-Options','DENY')
        self.send_header('Referrer-Policy','no-referrer')
        self.send_header('Content-Security-Policy',"default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:; media-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; connect-src 'self'")
        if cookie:
            self.send_header('Set-Cookie', cookie)
        self.end_headers()
        self.wfile.write(body)

    def guard(self):
        port = self.server.server_port
        if self.headers.get('Host') not in (f'127.0.0.1:{port}',f'localhost:{port}'):
            raise PermissionError('Host 校验失败')
        origin = self.headers.get('Origin')
        if origin and origin not in (f'http://127.0.0.1:{port}', f'http://localhost:{port}'):
            raise PermissionError('拒绝跨站请求')
        if self.headers.get('Sec-Fetch-Site') == 'cross-site':
            raise PermissionError('拒绝跨站请求')

    def session(self):
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get('Cookie',''))
            item=cookie.get(self.cookie_name) or cookie.get('session')
            if not item:
                return None
            token = item.value
        except Exception:
            return None
        digest = hashlib.sha256(token.encode()).hexdigest()
        auth_store=getattr(self,'root_server',self.server).store
        rows = auth_store.rows('SELECT * FROM sessions WHERE token=? AND expires>?',(digest,time.time()))
        return rows[0] if rows else None

    def require_user(self, write=False):
        s = self.session()
        if not s:
            raise PermissionError('请先登录')
        if write and not hmac.compare_digest(s['csrf'],self.headers.get('X-CSRF-Token','')):
            raise PermissionError('CSRF 校验失败，请刷新页面')
        return s

    def require_token(self, name):
        expected = bot_token(Path(self.db.path).parent) if name=='BOT_WEBHOOK_TOKEN' else os.environ.get(name,'')
        if len(expected) < 24 or not hmac.compare_digest(('Bearer '+expected).encode(),self.headers.get('Authorization','').encode()):
            raise PermissionError('接口鉴权失败或本地密钥尚未配置')

    def read_body(self):
        if self.headers.get('Transfer-Encoding'):
            raise Invalid('不支持分块请求')
        if self.headers.get('Content-Type','').split(';')[0] != 'application/json':
            raise Invalid('必须使用 application/json')
        try:
            n = int(self.headers.get('Content-Length','0'))
            if not 0 < n <= (524288 if self.path=='/api/bridge/result' else 65536):
                raise ValueError()
            raw=self.rfile.read(n)
            self.body_read=True
            def unique(pairs):
                value={}
                for key,item in pairs:
                    if key in value:raise ValueError()
                    value[key]=item
                return value
            d = json.loads(raw,object_pairs_hook=unique)
            if not isinstance(d,dict):
                raise ValueError()
            return d
        except (ValueError, UnicodeError):
            raise Invalid('JSON 无效或请求体超过接口传输上限') from None

    def read_media(self):
        from media_bytes import MAX_MEDIA_BYTES
        lengths=self.headers.get_all('Content-Length',[])
        if self.headers.get('Transfer-Encoding') or len(lengths)!=1 or not lengths[0].isdigit() or not 0<int(lengths[0])<=MAX_MEDIA_BYTES:raise Invalid('媒体请求大小或格式无效')
        self.connection.settimeout(30)
        raw=self.rfile.read(int(lengths[0]));self.body_read=True
        if len(raw)!=int(lengths[0]):raise Invalid('媒体请求不完整')
        return raw,self.headers.get('Content-Type','').split(';')[0],self.headers.get('X-Media-Kind','')

    def do_GET(self):
        self.handle_request(False)

    def do_POST(self):
        self.handle_request(True)

    def handle_request(self, write):
        self.root_server=self.server
        self.workspace_id='primary'
        self.connection.settimeout(10)
        try:
            self.guard()
            path = urlsplit(self.path).path
            if path.startswith('/api/workspaces/') and path not in ('/api/workspaces/add','/api/workspaces/sync'):
                import re
                self.require_user(write)
                match=re.fullmatch(r'/api/workspaces/([0-9a-f-]{36})(/.*)',path)
                if not match:raise Invalid('群工作区地址无效')
                scoped='/api'+match[2]
                allowed=(scoped in {'/api/state','/api/messages','/api/groups','/api/rules','/api/tasks','/api/reports/preview','/api/simulate','/api/bridge','/api/connection','/api/wechat','/api/wechat/draft','/api/wechat/send','/api/wechat/pause','/api/bridge/config','/api/bridge/capability-test'}
                    or any(scoped.startswith(prefix) for prefix in ('/api/media','/api/context','/api/reminders','/api/real-reports','/api/report-image/','/api/feedback/','/api/welcome','/api/relay','/api/shares')))
                if not allowed:raise Invalid('此项为账号共用设置，请切回主工作区操作')
                self.server=self.root_server.workspaces.selected(match[1]);self.workspace_id=match[1];path=scoped
                if self.server.wechat.profile().get('target_kind')=='direct' and any(path.startswith(prefix) for prefix in ('/api/real-reports','/api/report-image/','/api/feedback/','/api/welcome','/api/relay','/api/shares')):
                    raise Invalid('群日报、讨论反馈、新人欢迎、外部 Bot 投递和文章视频点评不用于私聊')
            if not self.root_server.demo and path in {'/api/simulate','/api/mock-bot','/api/inbound','/api/bot/callback',
                    '/api/tasks','/api/reports/preview','/api/rules','/api/bridge/capability-test','/api/media/test','/api/real-reports/sample'}:
                return self.reply(404, {'error':'接口不存在'})
            if not write:
                return self.get(path)
            self.post(path)
        except PermissionError as e:
            self.reply(403, {'error':str(e)})
        except Invalid as e:
            self.reply(400, {'error':str(e)})
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        except Exception:
            with self.db.tx() as c:
                log(c,'http.error','请求处理异常','ERROR')
            self.reply(500, {'error':'服务器处理异常，详见运行日志'})
        finally:
            self.server=self.root_server

    def get(self,path):
        import re
        match=re.fullmatch(r'/api/bridge/media/([0-9a-f-]{36})/([0-3])',path)
        if match:
            data,mime=self.root_server.workspaces.for_job(match[1]).media.input_content(match[1],int(match[2]),self.headers.get('Authorization',''))
            return self.reply(200,data,content_type=mime)
        match=re.fullmatch(r'/api/bridge/media-authorize/([0-9a-f-]{36})',path)
        if match:
            self.root_server.workspaces.for_job(match[1]).media.authorize(match[1],self.headers.get('Authorization',''));return self.reply(200,{'ok':True})
        if path in ('/','/app.js','/connections.js','/wechat.js','/style.css','/workspace.js','/workspace.css','/media.js','/groups.js','/core.js','/setup.js','/personal.js','/memory.js'):
            file, mime = {'/':('index.html','text/html'),'/app.js':('app.js','text/javascript'),'/connections.js':('connections.js','text/javascript'),'/wechat.js':('wechat.js','text/javascript'),'/style.css':('style.css','text/css'),'/workspace.js':('workspace.js','text/javascript'),'/workspace.css':('workspace.css','text/css'),'/media.js':('media.js','text/javascript'),'/groups.js':('groups.js','text/javascript'),'/core.js':('core.js','text/javascript'),'/setup.js':('setup.js','text/javascript'),'/personal.js':('personal.js','text/javascript'),'/memory.js':('memory.js','text/javascript')}[path]
            return self.reply(200,(ROOT/'static'/file).read_bytes(),content_type=mime+'; charset=utf-8')
        if path == '/api/status':
            s = self.session()
            migration=None
            if s:
                cookies=SimpleCookie(self.headers.get('Cookie',''))
                if self.cookie_name not in cookies and 'session' in cookies:
                    migration=f'{self.cookie_name}={cookies["session"].value}; HttpOnly; SameSite=Strict; Path=/; Max-Age={max(0,int(s["expires"]-time.time()))}'
            return self.reply(200,{'setup_required': not bool(self.db.rows('SELECT id FROM admin')), 'authenticated': bool(s), 'csrf':s['csrf'] if s else None,'backend_version':BACKEND_VERSION},migration)
        self.require_user()
        if path=='/api/personal-reports':return self.reply(200,self.root_server.personal_reports.snapshot())
        if path=='/api/personal-reports/contacts':
            query=parse_qs(urlsplit(self.path).query).get('search',[''])[0]
            return self.reply(200,self.root_server.personal_reports.contacts(query))
        if path=='/api/direct-messages/contacts':
            query=parse_qs(urlsplit(self.path).query).get('search',[''])[0]
            return self.reply(200,self.root_server.personal_reports.contacts(query))
        if path.startswith('/api/personal-reports/image/'):
            return self.reply(200,self.root_server.personal_reports.content(path.removeprefix('/api/personal-reports/image/')),content_type='image/jpeg')
        if path=='/api/connect':return self.reply(200,self.root_server.setup.snapshot())
        if path=='/api/workspaces':return self.reply(200,self.root_server.workspaces.snapshot())
        if path=='/api/media':return self.reply(200,self.server.bridge.media.snapshot())
        match=re.fullmatch(r'/api/media/preview/([1-9][0-9]{0,12})',path)
        if match:
            data,mime=self.server.bridge.media.preview(int(match[1]));return self.reply(200,data,content_type=mime)
        match=re.fullmatch(r'/api/media/draft/([0-9a-f-]{36})',path)
        if match:
            data,mime=self.server.bridge.media.delivery.content(match[1]);return self.reply(200,data,content_type=mime)
        if path.startswith('/api/report-image/'):
            return self.reply(200,self.server.bridge.images.content(path.removeprefix('/api/report-image/')),content_type='image/jpeg')
        if path.startswith('/api/shares/image/'):
            return self.reply(200,self.server.bridge.images.content(path.removeprefix('/api/shares/image/')),content_type='image/jpeg')
        if path == '/api/connection':
            connection=self.server.connections.snapshot()
            wechat=self.server.wechat.snapshot()
            connection['wechat_connected']=wechat['connected']
            connection['wechat_status']={k:wechat.get(k) for k in ('connected','state','detail','receive_enabled')}
            connection['real_bridge']=self.server.bridge.snapshot()
            connection['callback_runtime']=self.server.callback_runtime.snapshot()
            return self.reply(200,connection)
        if path == '/api/wechat':
            return self.reply(200,self.server.wechat.snapshot())
        if path == '/api/bridge':
            return self.reply(200,self.server.bridge.snapshot())
        if path == '/api/feedback/preview':
            return self.reply(200,self.server.bridge.feedback.preview())
        if path == '/api/real-reports':
            return self.reply(200,self.server.bridge.reports.snapshot())
        if path.startswith('/api/context/document/'):
            return self.reply(200,self.server.bridge.context.document_preview(path.removeprefix('/api/context/document/')))
        if path == '/api/context':
            return self.reply(200,self.server.bridge.context.snapshot())
        if path == '/api/context/preferences':
            return self.reply(200,self.server.bridge.preferences.snapshot())
        if path == '/api/reminders':
            return self.reply(200,self.server.bridge.reminders.snapshot())
        if path == '/api/welcome':
            return self.reply(200,self.server.bridge.welcome.snapshot())
        if path == '/api/relay':
            return self.reply(200,self.server.bridge.relay.snapshot())
        if path == '/api/shares':
            return self.reply(200,self.server.bridge.shares.snapshot())
        if path == '/api/state':
            connection=self.server.connections.snapshot()
            wechat=self.server.wechat.snapshot()
            connection['wechat_connected']=wechat['connected']
            data = {k:self.db.rows('SELECT * FROM '+k) for k in ('accounts','groups','rules','tasks')}
            data['production'] = not self.root_server.demo
            data['connection_setup'] = self.root_server.setup.snapshot()
            data['personal_reports'] = self.root_server.personal_reports.snapshot()
            if data['production']:
                data['accounts']=[a for a in data['accounts'] if a['adapter'] in ('reference','agent-wechat') and a['self_id']]
            data['groups']=[g for g in data['groups'] if g['simulated'] or g['id']=='wechat:'+wechat['target']]
            data['workspaces']=self.root_server.workspaces.snapshot()
            data['workspace_id']=self.workspace_id
            for account in data['accounts']:
                if account['id']=='wechat-pending' and not wechat['connected']:
                    account['status']='未连接'
            data.update(settings=self.db.settings(),connections=connection,wechat=wechat,real_bridge=self.server.bridge.snapshot(),counts=self.db.rows("SELECT count(*) AS messages, sum(direction='out') AS replies,sum(direction='out' AND status='simulated') AS simulated_replies,sum(direction='out' AND status='sent') AS real_replies FROM messages")[0],
                        reports=self.db.rows('SELECT * FROM reports ORDER BY id DESC LIMIT 100'),
                        jobs=self.db.rows('SELECT id,message_id,state,attempts,error,created_at FROM jobs ORDER BY created_at DESC LIMIT 100'),
                        logs=self.db.rows('SELECT * FROM logs ORDER BY id DESC LIMIT 150'),
                        capabilities={'simulator':Simulator.capabilities,'unconfigured':WeChatAdapter.capabilities,'reference':ReferenceAdapter.capabilities,'agent-wechat':self.server.wechat.adapter.capabilities},
                        secrets={k:(bool(bot_token(Path(self.db.path).parent)) if self.db.settings()['bot_mode']=='grok_routine' else len(bot_token(Path(self.db.path).parent))>=24) if k=='BOT_WEBHOOK_TOKEN' else len(os.environ.get(k,''))>=24 for k in ('BOT_WEBHOOK_TOKEN','INBOUND_TOKEN','BOT_CALLBACK_TOKEN')},
                        bot_status='Bot 连接已验证' if connection['return_verified'] else ('Bot 已触发；自动回传尚未验证' if connection['trigger_verified'] else {'mock':'未配置 Bot 连接' if data['production'] else '模拟处理，未连接真实 Grok Bot','webhook':'Webhook 已配置，等待连接验证','grok_routine':'Grok Bot 已配置，等待连接验证'}[self.db.settings()['bot_mode']]))
            return self.reply(200,data)
        if path == '/api/messages':
            q = {k:v[0] for k,v in parse_qs(urlsplit(self.path).query).items()}
            return self.reply(200,self.server.service.messages(q))
        self.reply(404,{'error':'接口不存在'})

    def post(self,path):
        import re
        match=re.fullmatch(r'/api/bridge/tools/([0-9a-f-]{36})',path)
        if match:
            bridge=self.root_server.workspaces.for_job(match[1])
            auth=self.headers.get('Authorization','')
            # Authenticate bootstrap snapshots as well as existing chat tools.
            if bridge.db.rows('SELECT 1 FROM grok_task_inputs WHERE job_id=?',(match[1],)):
                bridge.inputs.authorize(match[1],auth)
            else:bridge.tools.authorize(match[1],auth)
            self.connection.settimeout(40)
            return self.reply(200,bridge.tools.call(match[1],auth,self.read_body()))
        match=re.fullmatch(r'/api/bridge/output/([0-9a-f-]{36})/([0-3])',path)
        if match:
            bridge=self.root_server.workspaces.for_job(match[1])
            auth=self.headers.get('Authorization','');bridge.media.authorize(match[1],auth)
            data,mime,kind=self.read_media()
            return self.reply(200,bridge.media.receive_output(match[1],int(match[2]),data,mime,kind,auth))
        if path in ('/api/setup','/api/login'):
            return self.auth(path,self.read_body())
        if path == '/api/connection/result':
            return self.reply(200,self.server.connections.receive_result(self.read_body(),self.headers.get('Authorization','')))
        if path == '/api/bridge/result':
            d=self.read_body()
            return self.reply(200,self.root_server.workspaces.for_job(d.get('correlation_id')).receive_result(d,self.headers.get('Authorization','')))
        if path == '/api/relay/publish':
            from callback_auth import bearer_token
            auth=self.headers.get('Authorization','')
            tok=bearer_token(auth)
            target_view=None
            if tok:
                for _,view in (('primary',self.root_server),*self.root_server.workspaces.items()):
                    if view.bridge.relay.matches_token(tok):
                        target_view=view
                        break
            if target_view is None:
                raise PermissionError('投递密钥无效或已重置')
            return self.reply(200,target_view.bridge.relay.publish(self.read_body(),auth,self.headers.get('Idempotency-Key','')))
        # Authenticate before parsing or processing inbound messages.
        if path in ('/api/inbound','/api/bot/callback','/api/mock-bot'):
            self.require_token({'/api/inbound':'INBOUND_TOKEN','/api/bot/callback':'BOT_CALLBACK_TOKEN','/api/mock-bot':'BOT_WEBHOOK_TOKEN'}[path])
            d = self.read_body()
            if path == '/api/inbound':
                result = self.server.service.incoming(d)
            elif path == '/api/bot/callback':
                result = self.server.service.callback(d)
            else:
                result = mock_bot({'correlation_id':string(d,'correlation_id',100),'text':string(d,'text',8000)})
            return self.reply(200,result)
        session = self.require_user(True)
        if path=='/api/media/draft':
            data,mime,kind=self.read_media()
            return self.reply(200,self.server.bridge.media.delivery.draft(self.headers.get('X-Request-ID',''),data,mime,kind))
        d = self.read_body()
        if not self.root_server.demo:
            if path=='/api/connection/config' and d.get('mode')=='mock':raise Invalid('请选择实际 Bot 连接方式')
            if path=='/api/settings' and (d.get('auto_chat') or d.get('scheduler') or d.get('bot_mode')=='mock'):
                raise Invalid('演示功能已移除')
        core = getattr(self.server.bridge, 'core_features', None)
        if core:
            core.check_request(path, d)
        connect_methods={'/api/connect/wechat/start':self.root_server.setup.wechat_start,
                         '/api/connect/wechat/groups':self.root_server.setup.sync,
                         '/api/connect/wechat/group':self.root_server.setup.select_group,
                         '/api/connect/bot/prepare':self.root_server.setup.bot_prepare,
                         '/api/connect/bot/connect':self.root_server.setup.bot_connect}
        if path in connect_methods:return self.reply(200,connect_methods[path](d))
        if path=='/api/connect/wechat/cancel':
            if d:raise Invalid('取消扫码不接受附加参数')
            self.root_server.setup.awaiting_groups=False
            return self.reply(200,self.root_server.wechat.cancel_login())
        if path=='/api/workspaces/add':return self.reply(200,self.root_server.workspaces.add(d))
        if path=='/api/direct-messages/add':return self.reply(200,self.root_server.workspaces.add_direct(d))
        if path=='/api/direct-messages/stop':return self.reply(200,self.root_server.workspaces.stop_direct(d))
        if path=='/api/workspaces/sync':
            if d:raise Invalid('同步群不接受附加参数')
            self.root_server.wechat.sync_groups()
            return self.reply(200,self.root_server.workspaces.snapshot())
        media_methods={'/api/media/config':self.server.bridge.media.configure,'/api/media/load':self.server.bridge.media.load,
          '/api/media/retry':self.server.bridge.media.retry,'/api/media/send':self.server.bridge.media.delivery.send,'/api/media/test':self.server.bridge.media.test,
          '/api/media/receipt':self.server.bridge.media.delivery.reconcile,'/api/media/retry-send':self.server.bridge.media.delivery.retry_send,
          '/api/media/send-standard':self.server.bridge.media.delivery.send_standard}
        if path in media_methods:return self.reply(200,media_methods[path](d))
        svc = self.server.service
        wx=self.server.wechat
        if path == '/api/callback/start':
            return self.reply(200,self.server.callback_runtime.start(d))
        if path == '/api/callback/stop':
            if d: raise Invalid('停止回传不接受额外参数')
            return self.reply(200,self.server.callback_runtime.stop())
        if path == '/api/context/config':
            return self.reply(200,self.server.bridge.context.configure(d))
        preference_methods={'/api/context/preferences':self.server.bridge.preferences.configure,
            '/api/context/memory/save':self.server.bridge.preferences.save_memory,
            '/api/context/memory/remove':self.server.bridge.preferences.remove_memory}
        if path in preference_methods:return self.reply(200,preference_methods[path](d))
        if path == '/api/context/retry-file':
            return self.reply(200,self.server.bridge.context.documents.retry(d))
        if path == '/api/bridge/config':
            return self.reply(200,self.server.bridge.configure(d))
        if path == '/api/bridge/capability-test':
            return self.reply(200,self.server.bridge.capability_test(d))
        if path == '/api/feedback/config':
            return self.reply(200,self.server.bridge.feedback.configure(d))
        if path == '/api/welcome/config':
            apply_all = d.pop('apply_all', False)
            if type(apply_all) is not bool:
                raise Invalid('同步范围参数无效')
            result = self.server.bridge.welcome.configure(d)
            if apply_all:
                for _, view in (('primary', self.root_server), *self.root_server.workspaces.items()):
                    if view is self.server:
                        continue
                    w = view.wechat.profile()
                    if w.get('target_kind') == 'direct' or not w.get('target'):
                        continue
                    try:
                        view.bridge.welcome.configure({
                            'enabled': d['enabled'],
                            'templates': d['templates'],
                            'group_id': w['target'],
                            'confirmed': True,
                        })
                    except Invalid:
                        pass
            return self.reply(200, result)
        if path == '/api/relay/config':
            return self.reply(200,self.server.bridge.relay.configure(d))
        if path == '/api/shares/send-image':
            return self.reply(200,self.server.bridge.images.send(d))
        if path == '/api/shares/config':
            apply_all = d.pop('apply_all', False)
            if type(apply_all) is not bool:
                raise Invalid('同步范围参数无效')
            result = self.server.bridge.shares.configure(d)
            if apply_all:
                for _, view in (('primary', self.root_server), *self.root_server.workspaces.items()):
                    if view is self.server:
                        continue
                    w = view.wechat.profile()
                    if w.get('target_kind') == 'direct' or not w.get('target'):
                        continue
                    try:
                        view.bridge.shares.configure(dict(d, group_id=w['target'], confirmed=True))
                    except Invalid:
                        pass
            return self.reply(200, result)
        if path in ('/api/reminders/config','/api/reminders/cancel'):
            return self.reply(200,{'/api/reminders/config':self.server.bridge.reminders.configure,
                                   '/api/reminders/cancel':self.server.bridge.reminders.cancel}[path](d))
        report_methods={'/api/real-reports/config':self.server.bridge.reports.configure,
                        '/api/personal-reports/config':self.root_server.personal_reports.configure,
                        '/api/real-reports/preview':self.server.bridge.reports.preview,
                        '/api/real-reports/generate':self.server.bridge.reports.generate,
                        '/api/real-reports/sample':self.server.bridge.reports.sample,
                        '/api/real-reports/send-image':self.server.bridge.images.send}
        if path in report_methods:
            return self.reply(200,report_methods[path](d))
        if path == '/api/wechat/start-service':
            if d or wx.adapter_kind != 'agent-wechat':
                raise Invalid('此操作仅支持当前本机开源服务，不接受额外配置')
            return self.reply(200,wx.start_service())
        wechat_methods={'/api/wechat/config':wx.configure,'/api/wechat/login':wx.start_login,
                        '/api/wechat/group':wx.select_group,'/api/wechat/draft':wx.create_draft,
                        '/api/wechat/send':wx.send_draft}
        if path in wechat_methods:
            result = wechat_methods[path](d)
            if core and path == '/api/wechat/group':
                core.reconcile(force=True)
                result = wx.snapshot()
            return self.reply(200,result)
        if path in ('/api/wechat/check','/api/wechat/groups','/api/wechat/pause'):
            return self.reply(200,{'/api/wechat/check':wx.check,'/api/wechat/groups':wx.sync_groups,'/api/wechat/pause':wx.pause}[path]())
        connection_methods={'/api/connection/config':self.server.connections.configure,
                            '/api/connection/test':self.server.connections.start_test,
                            '/api/connection/review':self.server.connections.review_result,
                            '/api/connection/close':self.server.connections.close_test}
        if path in connection_methods:
            return self.reply(200,connection_methods[path](d))
        if path == '/api/connection/check':
            return self.reply(200,self.server.connections.check())
        if path == '/api/logout':
            with self.db.tx() as c:
                c.execute('DELETE FROM sessions WHERE token=?',(session['token'],))
            return self.reply(200,{'ok':True},self.cookie_name+'=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0')
        methods = {'/api/groups':svc.save_group,'/api/rules':svc.save_rule,'/api/tasks':svc.save_task,'/api/settings':svc.save_settings}
        if path in methods:
            return self.reply(200,methods[path](d))
        if path == '/api/simulate':
            result = svc.incoming(d,manual=True)
        elif path == '/api/reports/preview':
            result = svc.report(integer(d,'task_id',1,2**31,1),d.get('date'))
        else:
            return self.reply(404,{'error':'接口不存在'})
        self.reply(200,result)

    def auth(self,path,d):
        username = string(d,'username',80)
        password = string(d,'password',256)
        with self.db.tx() as c:
            ip = self.client_address[0]
            rate = c.execute('SELECT * FROM auth_limits WHERE ip=?',(ip,)).fetchone()
            if rate and rate['until'] > time.time():
                return self.reply(429,{'error':'登录尝试过多，请 5 分钟后重试'})
            admin = c.execute('SELECT * FROM admin WHERE id=1').fetchone()
            if path == '/api/setup':
                if admin:
                    raise Invalid('管理员已设置')
                if len(password)<12:
                    raise Invalid('请使用至少 12 字符的独有密码')
                salt = secrets.token_hex(16)
                c.execute('INSERT INTO admin VALUES(1,?,?,?)',(username,salt,password_hash(password,salt)))
                log(c,'admin.created','首次设置完成')
            else:
                valid = admin and hmac.compare_digest(password_hash(password,admin['salt']),admin['password']) and hmac.compare_digest(username.encode(),admin['username'].encode())
                if not valid:
                    failures = (rate['failures'] if rate else 0)+1
                    c.execute('INSERT OR REPLACE INTO auth_limits VALUES(?,?,?)',(ip,0 if failures>=5 else failures,time.time()+300 if failures>=5 else 0))
                    log(c,'auth.failed','凭据不匹配','WARN')
                    return self.reply(403,{'error':'用户名或密码错误'})
            token, csrf = secrets.token_urlsafe(32),secrets.token_urlsafe(32)
            c.execute('DELETE FROM sessions WHERE expires<?',(time.time(),))
            c.execute('DELETE FROM auth_limits WHERE ip=?',(ip,))
            c.execute('INSERT INTO sessions VALUES(?,?,?)',(hashlib.sha256(token.encode()).hexdigest(),csrf,time.time()+43200))
            log(c,'auth.login','管理员登录')
        self.reply(200,{'ok':True,'csrf':csrf},self.cookie_name+'='+token+'; HttpOnly; SameSite=Strict; Path=/; Max-Age=43200')


def main():
    if sys.platform=='darwin':
        # Finder launches the server in the background; the stop helper uses TERM.
        def stop_from_launcher(*_):
            signal.signal(signal.SIGTERM,signal.SIG_IGN)
            raise KeyboardInterrupt
        signal.signal(signal.SIGTERM,stop_from_launcher)
    p = argparse.ArgumentParser(description='微信机器人本地管理平台（仅监听本机）')
    p.add_argument('--port',type=int,default=18765)
    from runtime_platform import default_data_dir
    p.add_argument('--data-dir',type=Path,default=default_data_dir())
    p.add_argument('--enable-group',help='本机所有者启动时明确启用的真实群 ID；通常使用网页群管理')
    p.add_argument('--group-name',help='与同步元数据完全一致的群名，必须与 --enable-group 同时提供')
    p.add_argument('--group-features',choices=('all','chat'),default='chat')
    p.add_argument('--daily-send-only-group',help='仅允许当前已接入群中的指定群发送图片日报；其他群保留本地日报及周报设置')
    args = p.parse_args()
    if bool(args.enable_group)!=bool(args.group_name):p.error('--enable-group 与 --group-name 必须同时提供')
    server = ConsoleServer(args.port,args.data_dir)
    if args.daily_send_only_group:
        from group_workspaces import set_daily_send_group
        set_daily_send_group(server,args.daily_send_only_group)
        print('Daily image sending limited to: '+args.daily_send_only_group,flush=True)
    if args.enable_group:
        from group_workspaces import enable_on_start
        try:
            result=enable_on_start(server,args.enable_group,args.group_name,args.group_features)
            print('Group enabled: '+args.group_name+' | workspace '+result['id'],flush=True)
        except Exception:
            with server.store.tx() as c:log(c,'groups.start_enable_failed','启动时启群未完成；原群配置保留，请检查群列表与回传状态','ERROR')
            print('Requested group was NOT enabled; inspect group management. Existing groups retained.',flush=True)
    worker = threading.Thread(target=server.worker,daemon=True)
    worker.start()
    wechat_worker = threading.Thread(target=server.wechat_worker,daemon=True)
    wechat_worker.start()
    reminder_worker = threading.Thread(target=server.reminder_worker,daemon=True)
    reminder_worker.start()
    media_worker = threading.Thread(target=server.media_worker,daemon=True)
    media_worker.start()
    print(f'Local console: http://127.0.0.1:{server.server_port} | Ctrl+C to stop',flush=True)
    try:
        server.serve_forever(poll_interval=.3)
    except KeyboardInterrupt:
        pass
    finally:
        server.halt.set()
        server.callback_runtime.stop()
        worker.join(timeout=35)
        wechat_worker.join(timeout=30)
        reminder_worker.join(timeout=35)
        media_worker.join(timeout=10)
        if server.bridge.submit_pool:server.bridge.submit_pool.shutdown(wait=False,cancel_futures=True)
        server.workspaces.close()
        server.server_close()


if __name__ == '__main__':
    main()
