"""Opt-in, local Docker acceptance with synthetic accounts; no real Bot sends.

Run on the development machine: python -m cloud.acceptance
Uses only project weiqiao-acceptance and cloud/test-runtime, never cloud/runtime.
"""
import hashlib
import http.client
import json
import os
from pathlib import Path
import secrets
import subprocess
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
DIRECTORY = ROOT/'cloud/test-runtime'
PASSWORD = 'synthetic-only-initial-123'
PERSONAL = 'synthetic-only-personal-456'
BASE = ['docker','compose','-f',str(DIRECTORY/'compose.json'),'-f',str(DIRECTORY/'publish.json'),'-p','weiqiao-acceptance']


def run(args, code=None):
    r = subprocess.run(args, input=code, text=True, encoding='utf-8', capture_output=True, cwd=ROOT, timeout=60)
    if r.returncode:
        raise RuntimeError('Acceptance command failed: '+r.stderr[-1500:])
    return r.stdout.strip()


def inside(worker, code):
    return run(BASE+['exec','-T',worker,'python','-'], code)


def wait(predicate, message, seconds=35):
    deadline=time.monotonic()+seconds
    while time.monotonic()<deadline:
        try:
            if predicate():
                print('PASS '+message,flush=True)
                return
        except (OSError, KeyError, ValueError):
            pass
        time.sleep(1)
    raise AssertionError(message)


def main():
    os.chdir(ROOT)
    from cloud.manage import configure
    if not (DIRECTORY/'compose.json').exists():
        configure(DIRECTORY,'cloud.example.invalid',2)
    config=json.loads((DIRECTORY/'portal.json').read_text())
    assert config['origin']=='https://cloud.example.invalid' and len(config['workers'])==2
    (DIRECTORY/'publish.json').write_text(json.dumps({'services':{'portal':{'ports':['127.0.0.1::8080']}}}))
    run(BASE+['up','-d','portal','worker-1','worker-2'])
    port=int(run(BASE+['port','portal','8080']).rsplit(':',1)[1])
    def api(path, data=None, session=None, auth=None):
        headers={'Host':'cloud.example.invalid','Origin':config['origin'],'Content-Type':'application/json'}
        if session:
            headers.update(Cookie='__Host-weiqiao='+session['token'], **{'X-CSRF-Token':session['csrf']})
        if auth:headers['Authorization']='Bearer '+auth
        c=http.client.HTTPConnection('127.0.0.1',port,timeout=30)
        try:
            c.request('GET' if data is None else 'POST',path,json.dumps(data) if data is not None else None,headers)
            r=c.getresponse();raw=r.read();h=dict(r.getheaders())
            return r.status,json.loads(raw) if raw and h.get('Content-Type','').startswith('application/json') else raw,h
        finally:c.close()
    def login(name, secret):
        code,d,h=api('/cloud/api/login',dict(username=name,password=secret));assert code==200,(code,d)
        return dict(token=h['Set-Cookie'].split(';')[0].split('=',1)[1],csrf=d['csrf'])
    def change(session):
        code,d,h=api('/cloud/api/password',dict(old=PASSWORD,new=PERSONAL),session);assert code==200,(code,d)
        return dict(token=h['Set-Cookie'].split(';')[0].split('=',1)[1],csrf=d['csrf'])
    wait(lambda:api('/healthz')[0]==200,'portal starts')
    inside('portal',f'''
from cloud.accounts import Accounts
import json
from pathlib import Path
c=json.loads(Path('/run/secrets/portal.json').read_text())
assert c['origin']=='https://cloud.example.invalid'
a=Accounts('/data/accounts.sqlite3',[w['tenant'] for w in c['workers']])
with a.tx() as db:exists=db.execute("SELECT 1 FROM users WHERE role='admin'").fetchone()
if not exists:a.bootstrap('acceptance-admin',{PASSWORD!r})
''')
    admin=login('acceptance-admin',PASSWORD)
    users=[];identities=[]
    members=api('/cloud/api/users',session=admin)[1]['users']
    assert all(u['username'] in ('acceptance-one','acceptance-two') for u in members)
    for i,name in enumerate(('acceptance-one','acceptance-two')):
        found=next((u for u in members if u['username']==name),None)
        if found:
            identity=found['id']
            assert api('/cloud/api/users/'+identity+'/enabled',dict(enabled=True),admin)[0]==200
            assert api('/cloud/api/users/'+identity+'/password',dict(password=PASSWORD),admin)[0]==200
        else:
            code,result,_=api('/cloud/api/users',dict(username=name,password=PASSWORD),admin);assert code==201,(code,result)
            identity=result['id']
        identities.append(identity)
        initial=login(name,PASSWORD)
        assert api('/api/state',session=initial)[0]==403
        users.append(change(initial))
        wait(lambda:api('/api/state',session=users[i])[0]==200,'independent runtime '+str(i+1))
    print('PASS admin-only provisioning and forced password change',flush=True)
    callback_id=str(uuid.uuid4());tokens=[];secrets_in=[]
    for i in range(2):
        worker='worker-'+str(i+1)
        token=config['workers'][i]['tenant']+'_'+secrets.token_urlsafe(32);tokens.append(token)
        secret=secrets.token_urlsafe(32);secrets_in.append(secret)
        inside(worker,f'''
import json,os,time,hashlib
from pathlib import Path
from db import Store,now
from connections import Connections
from local_credentials import save_bot_token,bot_token
from native_runtime import lifecycle
from report_image_pillow import render
assert json.loads(Path('/run/secrets/worker.json').read_text())['origin']=='https://cloud.example.invalid'
assert sorted(p.name for p in Path('/run/secrets').iterdir())==['worker.json']
save_bot_token('/data',{secret!r})
assert bot_token('/data')=={secret!r}
assert {secret!r}.encode() not in Path('/data/bot-webhook-token.enc').read_bytes()
s=Store('/data/console.sqlite3');c=Connections(s)
with s.tx() as db:
    settings=s.settings();settings['cloud_acceptance_marker']={i}
    db.execute('UPDATE settings SET value=? WHERE id=1',(json.dumps(settings),))
    db.execute('INSERT OR REPLACE INTO connection_tests VALUES(?,?,?,?,?,?,?,?,?)',
        ({callback_id!r},c.fingerprint(),'accepted','synthetic acceptance','',hashlib.sha256({token!r}.encode()).hexdigest(),now(),now(),time.time()+3600))
assert lifecycle('start',Path('/data'))['state']=='ready'
data=dict(kind='report_daily',title='隔离验收',group_name='合成数据',period='测试',coverage='本地合成记录',message_count=1,member_count=1,topic_count=1,leaderboard=[],summary='中文图片生成正常',topics=[dict(title='验收',summary='不发送任何微信消息')],actions=[],questions=[],footer='合成测试')
render(data,Path('/data/acceptance-report.jpg'))
assert Path('/data/acceptance-report.jpg').read_bytes().startswith(b'\\xff\\xd8')
print('verified')
''')
        assert api('/api/wechat/check',{},users[i])[0]==200
        state=api('/api/state',session=users[i])[1]
        assert state['settings']['cloud_acceptance_marker']==i
        assert state['wechat']['runtime_ready'] and not state['wechat']['connected']
    print('PASS Linux native daemons without login, encrypted keys, Chinese images, separate data',flush=True)
    bad=config['workers'][0]['tenant']+'_'+tokens[1].split('_',1)[1]
    assert api('/api/connection/result',dict(correlation_id=callback_id,text='wrong'),auth=bad)[0]==403
    for i,token in enumerate(tokens):
        payload=dict(correlation_id=callback_id,text='synthetic reply '+str(i))
        code,result,_=api('/api/connection/result',payload,auth=token);assert code==200,(code,result)
        assert api('/api/connection/result',payload,auth=token)[1]['duplicate']
        assert api('/api/connection/result',dict(payload,text='conflict'),auth=token)[0]==400
        history=api('/api/connection',session=users[i])[1]['history']
        assert next(x for x in history if x['id']==callback_id)['result']=='synthetic reply '+str(i)
    print('PASS full callback credential checks, cross-account rejection and duplicate protection',flush=True)
    run(BASE+['restart','worker-1'])
    wait(lambda:api('/api/state',session=users[0])[0]==200,'worker recovers after container restart')
    assert api('/api/state',session=users[0])[1]['settings']['cloud_acceptance_marker']==0
    assert api('/api/wechat/check',{},users[0])[1]['runtime_ready']
    inside('worker-1',f"from local_credentials import bot_token; assert bot_token('/data')=={secrets_in[0]!r}")
    assert api('/api/connection/result',dict(correlation_id=callback_id,text='synthetic reply 0'),auth=tokens[0])[1]['duplicate']
    assert api('/cloud/api/users/'+identities[0]+'/enabled',dict(enabled=False),admin)[0]==200
    assert api('/api/state',session=users[0])[0]==401
    assert api('/api/connection/result',dict(correlation_id=callback_id,text='synthetic reply 0'),auth=tokens[0])[0]==403
    wait(lambda:'stopped'==inside('worker-1',"import socket\ns=socket.socket();r=s.connect_ex(('127.0.0.1',18765));s.close();print('stopped' if r else 'running')"),'disabled account stops actual app process')
    assert api('/api/state',session=users[1])[0]==200
    print('PASS stop one account without interrupting the other',flush=True)
    run(BASE+['stop','portal'])
    wait(lambda:'stopped'==inside('worker-2',"import socket\ns=socket.socket();r=s.connect_ex(('127.0.0.1',18765));s.close();print('stopped' if r else 'running')"),'lost portal lease stops unattended worker',seconds=40)
    run(BASE+['start','portal'])
    port=int(run(BASE+['port','portal','8080']).rsplit(':',1)[1])
    wait(lambda:api('/api/state',session=users[1])[0]==200,'portal restart preserves sessions and restores enabled worker')
    assert api('/api/state',session=users[1])[1]['settings']['cloud_acceptance_marker']==1
    print('ACCEPTANCE PASSED — synthetic traffic only, no WeChat login or Grok request',flush=True)


if __name__=='__main__':main()
