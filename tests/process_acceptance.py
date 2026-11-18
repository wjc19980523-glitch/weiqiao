"""Start a real OS process, exercise HTTP, stop and restart against the same DB.
All generated artifacts are retained, never remove user's files.
"""
import http.client
import json
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]


def run():
    directory=ROOT/'.test-artifacts'/('process-'+time.strftime('%Y%m%d-%H%M%S')+'-'+secrets.token_hex(3))
    directory.mkdir(parents=True)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0))
        port=sock.getsockname()[1]
    password=secrets.token_urlsafe(32)
    cookie,csrf='',''
    process=None

    def req(path,data=None):
        c=http.client.HTTPConnection('127.0.0.1',port,timeout=5)
        c.request('GET' if data is None else 'POST',path,body=None if data is None else json.dumps(data),headers={'Content-Type':'application/json','Cookie':cookie,'X-CSRF-Token':csrf})
        r=c.getresponse()
        body=r.read()
        result=json.loads(body) if 'json' in r.getheader('Content-Type','') else body
        session=r.getheader('Set-Cookie','').split(';')[0]
        assert r.status==200,(r.status,result)
        c.close()
        return result,session

    def launch():
        p=subprocess.Popen([sys.executable,str(ROOT/'app.py'),'--port',str(port),'--data-dir',str(directory)],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        for _ in range(50):
            try:req('/api/status');return p
            except OSError:time.sleep(.1)
        p.terminate();p.wait()
        raise RuntimeError('server did not start')

    try:
        process=launch()
        req('/')
        result,cookie=req('/api/setup',{'username':'acceptance','password':password});csrf=result['csrf']
        msg={'external_id':'process-persist-1','account_id':'sim-account','group_id':'sim-group','sender_id':'qa-member','type':'text','text':'进程重启持久化验收','mentioned':True}
        result,_=req('/api/simulate',msg)
        assert result['decision']=='matched_mock'
        report,_=req('/api/reports/preview',{'task_id':1,'date':'2026-11-15'})
        process.terminate();process.wait(timeout=10);process=None
        process=launch()
        result,new_cookie=req('/api/login',{'username':'acceptance','password':password});cookie=new_cookie;csrf=result['csrf']
        state,_=req('/api/state')
        assert state['counts']['messages']==2
        assert len(state['reports'])==1
        repeated,_=req('/api/simulate',msg);assert repeated['duplicate']
        repeated,_=req('/api/reports/preview',{'task_id':1,'date':'2026-11-15'});assert repeated['duplicate'] and repeated['id']==report['id']
        result={'result':'PASS','checks':['HTTP serves','first-run setup','login','simulated receive/rule/reply','process restart','SQLite persistence','message deduplication','daily idempotency'],'real_wechat_connected':False,'real_grok_bot_connected':False}
        (directory/'result.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
        print(json.dumps(result,ensure_ascii=False))
        print('Evidence:',directory/'result.json')
    finally:
        if process is not None:process.terminate();process.wait(timeout=10)


if __name__=='__main__':run()
