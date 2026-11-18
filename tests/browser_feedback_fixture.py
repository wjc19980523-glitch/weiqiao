"""Isolated UI fixture: all accounts, messages, Bot calls and receipts are synthetic."""
import json
from pathlib import Path
import secrets
import sys
import threading
import time
import uuid
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from app import ConsoleServer, Handler, password_hash
from db import now
from native_connection import NativeWeChatConnection
from real_bridge import RealBotBridge
from test_native_connection import FakeNative
from test_connections import test_dns
from wechat import ACCOUNT

directory=ROOT/'.test-artifacts'/('feedback-browser-'+secrets.token_hex(6))
server=ConsoleServer(18766,directory)
password=secrets.token_urlsafe(18);salt=secrets.token_hex(16)
with server.store.tx() as c:c.execute('INSERT INTO admin VALUES(1,?,?,?)',('qa',salt,password_hash(password,salt)))
fake=FakeNative();server.wechat=NativeWeChatConnection(server.store,server.service,fake)
wx=server.wechat;wx.configure({'expected_group':'AI机器人测试群（隔离测试桩）'})
wx.configure({'expected_group':'AI机器人测试群'})
wx.start_login({'confirmed':True});fake.online=True;fake.state='succeeded';wx.poll_login();wx.sync_groups();wx.select_group({'group_id':'100@chatroom','confirmed':True})
with patch('integrations.socket.getaddrinfo',side_effect=test_dns):
    server.connections.configure({'name':'Cheng（本地测试桩）','mode':'grok_routine','url':'https://bot.example.org/routine','key':'offline-fixture-key-not-real','callback_url':'https://relay.example.org/api/connection/result'})
with server.store.tx() as c:
    c.execute('UPDATE groups SET allow_reply=1 WHERE id=?',('wechat:100@chatroom',))
    c.execute('INSERT INTO connection_tests VALUES(?,?,?,?,?,?,?,?,?)',(str(uuid.uuid4()),server.connections.fingerprint(),'received','本地测试桩','本地测试桩','',now(),now(),time.time()+1800))
server.bridge=RealBotBridge(server.store,server.connections,wx);server.service.real_bridge=server.bridge
for text in ['明天要发布项目第一版。','测试报告需要汇总。','还有两项接口文档没确认。','我会在下午四点完成测试。','请汇总待办，但不需要发送公告。']:
    server.service.incoming({'external_id':str(uuid.uuid4()),'account_id':ACCOUNT,'group_id':'wechat:100@chatroom','sender_id':'synthetic-member',
        'type':'text','text':'【合成测试】'+text,'mentioned':False,'is_self':False,'origin':'user','timestamp':now()},trusted_reference=True)
if '--reports' in sys.argv:
    from reporting import DEFAULTS
    from report_image import render_image
    from test_report_images import CONTENT
    with patch('integrations.socket.getaddrinfo',side_effect=test_dns):
        server.bridge.reports.configure(dict(DEFAULTS,mode='draft',group_id='100@chatroom',confirmed=True))
    p=server.bridge.reports.profile();identity=str(uuid.uuid4())
    source=ROOT/'.test-artifacts'/'weekly-layout'/'report-images'/'ad5f1b2f-35b4-4adc-a665-df9229142667.json'
    content=json.loads(source.read_text(encoding='utf-8')) if source.exists() else CONTENT
    content={k:content[k] for k in CONTENT}
    meta={'statistics':{'messages':86,'members':9,'leaderboard':[{'label':'成员 '+str(i+1),'count':n}
         for i,n in enumerate([20,16,12,10,8,6,5,5,4])]}}
    with server.store.tx() as c:
        c.execute('INSERT INTO real_report_runs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (identity,'report_weekly','2026-11-09',p['wxid'],p['group_id'],'Asia/Shanghai',now(),now(),7,7,0,'[]',0,'received',now()))
        c.execute('''INSERT INTO real_bot_jobs(id,state,revision,fingerprint,wxid,group_id,mode,response,detail,
            created_at,created_epoch,deadline,kind,context) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (identity,'received',p['revision'],p['fingerprint'],p['wxid'],p['group_id'],'draft',json.dumps(content,ensure_ascii=False),
             '合成排版验收',now(),time.time(),time.time()+1800,'report_weekly',json.dumps({'coverage':meta})))
    def synthetic_render(*a,**k):
        k["synthetic"]=True;return render_image(*a,**k)
    with patch('report_delivery.render_image',side_effect=synthetic_render):
        server.bridge.images.prepare(server.store.rows('SELECT * FROM real_bot_jobs WHERE id=?',(identity,))[0])
server.bridge.reminders.configure({'enabled':True,'group_id':'100@chatroom','confirmed':True})
server.service.incoming({'external_id':str(uuid.uuid4()),'account_id':ACCOUNT,'group_id':'wechat:100@chatroom','sender_id':'synthetic-member',
    'type':'text','text':'@Cheng\u200530分钟后提醒我睡觉（合成验收）','mentioned':True,'is_self':False,'origin':'user','timestamp':now()},trusted_reference=True)
if '--context' in sys.argv:
    from test_chat_context import docx
    import hashlib
    server.bridge.context.configure({'enabled':True,'documents':True,'group_id':'100@chatroom','confirmed':True})
    with patch('integrations.socket.getaddrinfo',side_effect=test_dns):server.bridge.configure({'mode':'draft','group_id':'100@chatroom','confirmed':True})
    blob=docx();asset={'id':'synthetic-doc','filename':'项目周会.docx','state':'available','size':len(blob),'sha256':hashlib.sha256(blob).hexdigest()}
    fake.file_assets=lambda _mid:[asset];fake.file_content=lambda _a:blob
    m={'external_id':'98765401','account_id':ACCOUNT,'group_id':'wechat:100@chatroom','sender_id':'synthetic-member','type':'file','text':'文件','mentioned':False,'is_self':False,'origin':'user','timestamp':now()}
    r=server.service.incoming(m,trusted_reference=True,native_details={'id':'native-synthetic-doc'})
    server.bridge.context.documents.inspect(r['id']);server.bridge.context.documents.read(r['id'])
    m.update(external_id='98765402',type='text',text='总结我刚发的文件',mentioned=True)
    r=server.service.incoming(m,trusted_reference=True)
    job=server.store.rows('SELECT * FROM real_bot_jobs WHERE id=?',(r['correlation_id'],))[0]
    server.bridge.context.prepare(job)
if '--core' in sys.argv:
    from core_features import CoreFeatures
    CoreFeatures(server.bridge,server.callback_runtime)
    with patch('integrations.socket.getaddrinfo',side_effect=test_dns):server.bridge.core_features.reconcile(force=True)
original_reply=Handler.reply
def fixture_reply(self,code,payload,cookie=None,content_type='application/json; charset=utf-8'):
    if isinstance(payload,bytes) and content_type.startswith('text/html'):
        payload=payload.replace(b'<body>','<body><div class="notice">隔离验收环境：账号、群、消息、Bot 与发送回执都是本地测试桩，不会连接真实服务。</div>'.encode())
    return original_reply(self,code,payload,cookie,content_type)
Handler.reply=fixture_reply
if '--connections' in sys.argv:
    from test_connection_setup import FakeReceiver
    server.callback_runtime=FakeReceiver()
    if '--callback-auth' in sys.argv:
        server.callback_runtime.gateway=object()
        server.callback_runtime.callback_history=lambda:[{'time':time.time()-60,'route':'/api/bridge/result','status':401,'reason':'authorization_placeholder'}]
        with server.store.tx() as c:c.execute("INSERT INTO real_bot_jobs(id,state,kind,created_at,created_epoch,deadline) VALUES(?,?,?,?,?,?)",
            (str(uuid.uuid4()),'waiting','chat',now(),time.time()-300,time.time()+1500))
    if hasattr(server.bridge,'core_features'):server.bridge.core_features.runtime=server.callback_runtime
    def connection_preview_worker():
        with patch('connections.call_bot',return_value='连接测试已收到'),patch('prepare_callback.prepare'):
            while not server.halt.wait(.3):
                if wx.pending_login:wx.poll_login()
                else:wx.check()
                server.setup.tick();server.connections.tick()
    threading.Thread(target=connection_preview_worker,daemon=True).start()
print(json.dumps({'url':'http://127.0.0.1:18766/#settings','username':'qa','password':password}),flush=True)
if '--personal' in sys.argv:
    fixture_contact={'id':'wxid_personal_fixture','name':'我的另一个微信（隔离）','nickname':'个人账号（隔离）','remark':'我的另一个微信（隔离）'}
    fake.contacts=lambda query:{'items':[fixture_contact],'more':False}
    fake.contact=lambda identity:dict(fixture_contact,id=identity)
    with patch('integrations.socket.getaddrinfo',side_effect=test_dns):
        server.workspaces.add({'group_id':'200@chatroom','name':'其他群','features':'chat','confirmed':True})
if '--schedules' in sys.argv:
    with patch('integrations.socket.getaddrinfo',side_effect=test_dns):server.bridge.configure({'mode':'auto','group_id':'100@chatroom','confirmed':True})
    with server.store.tx() as c:c.execute("UPDATE real_bot_jobs SET state='cancelled' WHERE state='queued'")
    for text in ['每天8点查湖州天气发到群里','接下来5分钟每分钟发一句“你好”','明天8点提醒大家带外套']:
        r=server.service.incoming({'external_id':str(uuid.uuid4()),'account_id':ACCOUNT,'group_id':'wechat:100@chatroom','sender_id':'synthetic-member',
            'type':'text','text':text,'mentioned':True,'is_self':False,'origin':'user','timestamp':now()},trusted_reference=True)
        requests=[]
        with patch('real_bridge.call_bot',side_effect=lambda request,*a,**k:requests.append(request)):server.bridge.tick()
        req=requests[0];server.bridge.receive_result({'correlation_id':req['correlation_id'],'text':json.dumps({'schedule_action':{'action':'create','command':text}})},'Bearer '+req['callback_token']);server.bridge.tick()
        requests=[]
        with patch('real_bridge.call_bot',side_effect=lambda request,*a,**k:requests.append(request)):server.bridge.tick()
        req=requests[0];code=json.loads(req['text'])['task_result']['code']
        server.bridge.receive_result({'correlation_id':req['correlation_id'],'text':'合成 Grok 确认 '+code},'Bearer '+req['callback_token']);server.bridge.tick()
with patch('real_bridge.call_bot',return_value=None),patch('integrations.socket.getaddrinfo',side_effect=test_dns):
    # Deliberately no task worker; UI preview/configuration cannot trigger anything.
    try:server.serve_forever()
    except KeyboardInterrupt:pass
    finally:server.halt.set();server.server_close()
