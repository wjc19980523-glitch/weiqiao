"""Two actual processes, one SQLite DB and elapsed wall time. No external services."""
import json
import hashlib
from pathlib import Path
import secrets
import subprocess
import sys
import threading
import time
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))

if len(sys.argv)==1:
    directory=ROOT/'.test-artifacts'/('reminder-process-'+secrets.token_hex(5))
    for phase in ('create','restart'):
        result=subprocess.run([sys.executable,'-X','utf8',__file__,str(directory),phase],capture_output=True,text=True,encoding='utf-8',timeout=25)
        print(result.stdout.strip(),flush=True)
        if result.returncode:raise RuntimeError(result.stderr)
    raise SystemExit(0)

from app import ConsoleServer
from native_connection import NativeWeChatConnection
from real_bridge import RealBotBridge
from test_native_connection import FakeNative
from db import now
from unittest.mock import patch
from test_connections import test_dns
import uuid
from wechat import ACCOUNT
from integrations import request_body

def fetch_input(req):
    wire=request_body(req,server.store.settings());assert len(wire)<=4096
    trigger=json.loads(wire);assert next(iter(trigger))=='correlation_id'
    chunks=[]
    for page in range(trigger['tool_contract']['pages']):
        data=server.bridge.tools.call(trigger['correlation_id'],trigger['result_contract']['headers']['Authorization'],
            {'tool':'task.read','arguments':{'page':page}})
        chunks.append(data['result']['json_chunk'])
    raw=''.join(chunks);assert hashlib.sha256(raw.encode()).hexdigest()==trigger['tool_contract']['input_sha256']
    return json.loads(raw)

directory=Path(sys.argv[1]);phase=sys.argv[2]
server=ConsoleServer(0,directory);fake=FakeNative();wx=NativeWeChatConnection(server.store,server.service,fake)
fake.online=True;fake.state='succeeded'
if phase=='create':
    wx.configure({'expected_group':'AI机器人测试群'});wx.start_login({'confirmed':True});wx.poll_login();wx.sync_groups();wx.select_group({'group_id':'100@chatroom','confirmed':True})
with server.store.tx() as c:c.execute("UPDATE groups SET allow_reply=1 WHERE id='wechat:100@chatroom'")
wx.update(state='online',last_verified=time.time())
server.wechat=wx;server.bridge=RealBotBridge(server.store,server.connections,wx);server.service.real_bridge=server.bridge
original=fake.send
def fake_send(*args):
    original(*args)
    with (directory/'synthetic-receipts.jsonl').open('a',encoding='utf-8') as f:f.write(json.dumps({'phase':phase,'time':time.time(),'idempotency':args[-1],'text':args[3]},ensure_ascii=False)+'\n')
    return str(time.time_ns())
fake.send=fake_send
if phase=='create':
    with patch('integrations.socket.getaddrinfo',side_effect=test_dns):
        server.connections.configure({'name':'fixture','mode':'grok_routine','url':'https://bot.example.org/routine','key':'fixture-only','callback_url':'https://relay.example.org/api/connection/result'})
    with server.store.tx() as c:
        c.execute('INSERT INTO connection_tests VALUES(?,?,?,?,?,?,?,?,?)',(str(uuid.uuid4()),server.connections.fingerprint(),'received','fixture','ok','',now(),now(),time.time()+1800))
    with patch('integrations.socket.getaddrinfo',side_effect=test_dns):server.bridge.configure({'mode':'auto','group_id':'100@chatroom','confirmed':True})
    server.bridge.reminders.configure({'enabled':True,'group_id':'100@chatroom','confirmed':True})
    result=server.service.incoming({'external_id':'synthetic-restart-reminder','account_id':ACCOUNT,'group_id':'wechat:100@chatroom','sender_id':'fixture-member','type':'text','text':'@Cheng 10秒后提醒我抬头（隔离合成测试）','mentioned':True,'is_self':False,'origin':'user','timestamp':now()},trusted_reference=True)
    assert result['decision']=='queued_real_bot',result
    assert not fake.sent and server.bridge.reminders.snapshot()['pending']==0
    requests=[]
    with patch('real_bridge.call_bot',side_effect=lambda r,*a,**k:requests.append(r)):server.bridge.tick()
    req=requests.pop();assert 'scheduler_contract' in fetch_input(req)['payload']
    server.bridge.receive_result({'correlation_id':req['correlation_id'],'text':json.dumps({'schedule_action':{'action':'create','command':'10秒后提醒我抬头'}})},'Bearer '+req['callback_token']);server.bridge.tick()
    with patch('real_bridge.call_bot',side_effect=lambda r,*a,**k:requests.append(r)):server.bridge.tick()
    req=requests.pop();code=fetch_input(req)['payload']['task_result']['code']
    server.bridge.receive_result({'correlation_id':req['correlation_id'],'text':'合成 Grok 确认 '+code},'Bearer '+req['callback_token']);server.bridge.tick()
    assert len(fake.sent)==1
    print('Grok action persisted and Grok confirmation delivered; process exits before due time')
else:
    assert server.bridge.reminders.snapshot()['pending']==1
    calls=[]
    def fake_grok(req,*args,**kwargs):
        calls.append(req['correlation_id']);assert 'scheduled_execution' in fetch_input(req)
        server.bridge.receive_result({'correlation_id':req['correlation_id'],'text':'合成 Grok 到点提醒：抬头'},'Bearer '+req['callback_token'])
    worker=threading.Thread(target=server.reminder_worker);worker.start()
    try:
        with patch('real_bridge.call_bot',side_effect=fake_grok):
            deadline=time.monotonic()+18
            while time.monotonic()<deadline:
                server.bridge.tick();r=server.bridge.reminders.snapshot()['history'][0]
                if r['state']=='sent':break
                time.sleep(.1)
        assert r['state']=='sent',r
        assert len(fake.sent)==1 and fake.sent[0][3]=='合成 Grok 到点提醒：抬头'
        receipts=[json.loads(x) for x in (directory/'synthetic-receipts.jsonl').read_text(encoding='utf-8').splitlines()]
        assert len(receipts)==2 and receipts[-1]['time']>=r['due'] and receipts[-1]['time']-r['due']<3
        assert len(calls)==1
        print(json.dumps({'restart_persisted':True,'grok_ack_count':1,'grok_due_count':1,'mock_grok_lateness_seconds':round(receipts[-1]['time']-r['due'],2),'external_calls':0}))
    finally:server.halt.set();worker.join(3)
server.server_close()
