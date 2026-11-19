"""Self-service configuration, explicit one-shot tests, and truthful connection evidence."""
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit
from db import log, now
from callback_auth import bearer_token, result_contract, new_callback_token
from integrations import Invalid, BotHTTPError, validate_url, call_bot
from local_credentials import bot_token, save_bot_token, approve_host
from service import string, boolean, integer

TEST_TEXT = '这是一条微信桥接连通性测试，不含真实聊天。请只回复“连接测试已收到”，并原样保留 correlation_id。'
ACTIVE = ('queued','sending','accepted','uncertain')
DETAILS = {
    'queued':'已排队，只会发送一次。',
    'sending':'正在提交测试，请勿重复点击。',
    'accepted':'Bot 已接受触发；尚未收到自动回传。可先在 Bot 对话核对结果。',
    'uncertain':'没有取得明确的接受响应。为避免重复消耗额度，不会自动重试；请在 Bot 内核对。',
    'received':'已收到自动回传，本次连接测试闭环通过。',
    'reviewed':'已人工导入结果；这不证明自动回传可用。',
    'expired':'等待结果已超时，没有自动重复触发。',
    'changed':'配置已改变，本次排队测试未发送。',
    'closed':'已结束本地等待；已发出的云端任务不会因此取消。',
}


class Connections:
    def __init__(self, store):
        self.db = store
        self.data_dir = Path(store.path).parent
        self.lock = threading.RLock()

    def profile(self):
        return self.db.rows('SELECT name,callback_url FROM connection_profile WHERE id=1')[0]

    def fingerprint(self):
        s=self.db.settings()
        relevant={k:s[k] for k in ('bot_mode','webhook_url','text_field','correlation_field','response_field')}
        relevant['callback_url']=self.profile()['callback_url']
        relevant['key_hash']=hashlib.sha256(bot_token(self.data_dir).encode()).hexdigest()
        return hashlib.sha256(json.dumps(relevant,sort_keys=True).encode()).hexdigest()

    @staticmethod
    def _public_url(url, data_dir):
        # Saving is explicit approval of this one host, never an exemption for private IPs.
        try:
            host=urlsplit(url).hostname
            if not host:
                raise ValueError()
            host=host.encode('idna').decode().lower()
        except (ValueError,UnicodeError):
            raise Invalid('请输入完整 HTTPS 地址') from None
        return validate_url(url,data_dir=data_dir,approved_hosts=(host,))[0]

    def configure(self,d):
        if set(d)-{'name','mode','url','key','callback_url','text_field','correlation_field','response_field','timeout','max_attempts'}:
            raise Invalid('连接配置包含未知字段')
        name=string(d,'name',80)
        mode=string(d,'mode',30)
        if mode not in ('mock','grok_routine','webhook'):
            raise Invalid('请选择有效连接方式')
        url=string(d,'url',2000,'').strip()
        key=string(d,'key',8192,'').strip()
        callback=string(d,'callback_url',2000,'').strip()
        advanced=self.db.settings()
        advanced.update({k:d[k] for k in ('text_field','correlation_field','response_field','timeout','max_attempts') if k in d})
        integer(advanced,'timeout',2,30,10)
        integer(advanced,'max_attempts',1,3,1)
        fields=[string(advanced,k,40) for k in ('text_field','correlation_field','response_field')]
        if any(not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,39}',v) for v in fields):
            raise Invalid('接口字段须为简单 JSON 键名')
        if fields[0]==fields[1] or fields[1]==fields[2] or set(fields[:2]) & {'schema_version','kind','message_id','account_id','group_id','callback_path','idempotency_key','callback_url','callback_token','result_contract'}:
            raise Invalid('接口字段与关联或系统字段冲突')
        if mode!='mock' and not url:
            raise Invalid('请填写 Bot 的 Webhook 地址')
        host=self._public_url(url,self.data_dir) if url else None
        if callback:
            self._public_url(callback,self.data_dir)
            source,target=urlsplit(url),urlsplit(callback)
            if source.hostname==target.hostname and source.path.rstrip('/')==target.path.rstrip('/'):
                raise Invalid('结果接收地址不能是 Bot 的触发地址，这会造成重复触发')
        # Be forgiving of the provider's copyable header, without ever returning it.
        if key.lower().startswith('authorization:'):
            key=key.split(':',1)[1].strip()
        if key.lower().startswith('bearer '):
            key=key[7:].strip()
        if key and mode=='webhook' and len(key)<24:
            raise Invalid('通用 Webhook 密钥至少 24 字符')
        with self.lock:
            if key:
                try:
                    save_bot_token(self.data_dir,key)
                except ValueError:
                    raise Invalid('密钥格式或系统密钥保存失败；请输入 key 或 Bearer header，并允许本机密钥存储访问') from None
            if host:
                approve_host(self.data_dir,host)
            with self.db.tx() as c:
                s=self.db.settings(c)
                s.update({k:advanced[k] for k in ('text_field','correlation_field','response_field','timeout','max_attempts')})
                s.update(bot_mode=mode,webhook_url=url,auto_chat=False,real_send=False)
                if mode=='grok_routine':
                    s.update(max_attempts=1,text_field='text',correlation_field='correlation_id',response_field='text')
                c.execute('UPDATE settings SET value=? WHERE id=1',(json.dumps(s),))
                c.execute('UPDATE connection_profile SET name=?,callback_url=? WHERE id=1',(name,callback))
                c.execute("UPDATE connection_tests SET state='changed',detail=?,updated_at=? WHERE state IN ('queued','sending','accepted','uncertain')",
                          (DETAILS['changed'],now()))
                log(c,'connection.saved','连接配置已保存；自动聊天与真实发送关闭')
        return self.snapshot()

    def check(self):
        s=self.db.settings()
        checks=[]
        if s['bot_mode']=='mock':
            checks.append({'ok':False,'title':'尚未配置 Bot 连接','detail':'选择 Grok Bot Routine 并保存后，才能验证 Bot 连接。'})
        else:
            try:
                validate_url(s['webhook_url'],data_dir=self.data_dir)
                checks.append({'ok':True,'title':'地址检查通过','detail':'域名、HTTPS 与公网 DNS 解析符合限制；没有调用 Bot。'})
            except Invalid as e:
                checks.append({'ok':False,'title':'地址需要处理','detail':str(e)})
        token=bot_token(self.data_dir)
        key_ok=bool(token) and (s['bot_mode']=='grok_routine' or len(token)>=24)
        checks.append({'ok':key_ok,'title':'密钥已可用' if key_ok else '需要填写密钥','detail':'只检查本机能否读取，不代表 Bot 已验证这个 key。' if key_ok else '在上方密码框粘贴 key 并保存。'})
        return {'ready':all(x['ok'] for x in checks),'checks':checks,'sent':False}

    def set_callback(self, url):
        """Wizard-managed receiver only; preserve existing Bot URL and secret."""
        self._public_url(url,self.data_dir)
        with self.lock:
            source=urlsplit(self.db.settings()['webhook_url']);target=urlsplit(url)
            if source.hostname==target.hostname and source.path.rstrip('/')==target.path.rstrip('/'):
                raise Invalid('回传地址不能指向 Bot 触发入口')
            if self.profile()['callback_url']==url:return False
            with self.db.tx() as c:
                c.execute('UPDATE connection_profile SET callback_url=? WHERE id=1',(url,))
                c.execute("UPDATE connection_tests SET state='changed',detail=?,updated_at=? WHERE state IN ('queued','sending','accepted','uncertain')",(DETAILS['changed'],now()))
                log(c,'connection.receiver_updated','回传地址已更新，等待 Bot 连接验证')
            return True

    def snapshot(self):
        s=self.db.settings()
        profile=self.profile()
        fingerprint=self.fingerprint()
        history=self.db.rows('SELECT id,fingerprint,state,detail,result,created_at,updated_at FROM connection_tests ORDER BY created_at DESC,rowid DESC LIMIT 30')
        current=[x for x in history if x['fingerprint']==fingerprint]
        for row in history:
            row['current_config']=row.pop('fingerprint')==fingerprint
        latest=current[0] if current else None
        triggered=any(x['state'] in ('accepted','received','reviewed') for x in current)
        returned=any(x['state']=='received' for x in current)
        return {'name':profile['name'],'mode':s['bot_mode'],'url':s['webhook_url'],
                'callback_url':profile['callback_url'],'key_configured':bool(bot_token(self.data_dir)),
                'configured':s['bot_mode']!='mock' and bool(s['webhook_url']) and bool(bot_token(self.data_dir)),
                'trigger_verified':triggered,'return_verified':returned,'wechat_connected':False,
                'latest':latest,'history':history,'test_text':TEST_TEXT}

    def start_test(self,d):
        if not boolean(d,'confirmed'):
            raise Invalid('请先确认：测试会发送一条合成文本，可能消耗 Bot 额度')
        raw=string(d,'request_id',50)
        try:
            identity=str(uuid.UUID(raw))
        except ValueError:
            raise Invalid('测试请求 ID 无效') from None
        with self.lock:
            # A repeated POST never triggers a second provider request, including after a restart.
            if self.db.rows('SELECT id FROM connection_tests WHERE id=?',(identity,)):
                return {'id':identity,'duplicate':True}
            check=self.check()
            if not check['ready']:
                raise Invalid('请先完成地址和密钥检查；尚未发出测试')
            fingerprint=self.fingerprint()
            with self.db.tx() as c:
                active=c.execute("SELECT id FROM connection_tests WHERE state IN ('queued','sending','accepted','uncertain') LIMIT 1").fetchone()
                if active:
                    return {'id':active['id'],'duplicate':True}
                recent=c.execute('SELECT id FROM connection_tests WHERE deadline>? ORDER BY rowid DESC LIMIT 1',(time.time()+1770,)).fetchone()
                if recent:
                    raise Invalid('请勿连续触发测试，至少间隔 30 秒')
                c.execute('INSERT INTO connection_tests VALUES(?,?,?,?,?,?,?,?,?)',
                          (identity,fingerprint,'queued',DETAILS['queued'],None,None,now(),now(),time.time()+1800))
                log(c,'connection.test_queued','test='+identity)
        return {'id':identity,'duplicate':False}

    def tick(self):
        # Lease expiration never retries a submitted request.
        with self.lock:
            with self.db.tx() as c:
                c.execute("UPDATE connection_tests SET state='expired',detail=?,updated_at=? WHERE state IN ('queued','sending','accepted','uncertain') AND deadline<?",(DETAILS['expired'],now(),time.time()))
                row=c.execute("SELECT * FROM connection_tests WHERE state='queued' ORDER BY rowid LIMIT 1").fetchone()
                if not row:
                    return
                if row['fingerprint']!=self.fingerprint():
                    c.execute("UPDATE connection_tests SET state='changed',detail=?,updated_at=? WHERE id=?",(DETAILS['changed'],now(),row['id']))
                    return
                callback_token=new_callback_token()
                digest=hashlib.sha256(callback_token.encode()).hexdigest()
                c.execute("UPDATE connection_tests SET state='sending',callback_hash=?,detail=?,updated_at=? WHERE id=?",(digest,DETAILS['sending'],now(),row['id']))
            s=self.db.settings()
            profile=self.profile()
            request={'schema_version':'1','kind':'connection_test','correlation_id':row['id'],'idempotency_key':row['id'],
                     'text':TEST_TEXT,'callback_url':profile['callback_url'],
                     'callback_token':callback_token if profile['callback_url'] else '',
                     'result_contract':result_contract(callback_token) if profile['callback_url'] else None}
            # Hold config lock through submission so a concurrent key update cannot change its destination.
            try:
                result=call_bot(request,s,data_dir=self.data_dir)
                state='accepted' if result is None else 'received'
                clean=self._redact(result or '',callback_token)
                with self.db.tx() as c:
                    c.execute("UPDATE connection_tests SET state=?,detail=?,result=?,updated_at=? WHERE id=? AND state='sending'",(state,DETAILS[state],clean or None,now(),row['id']))
                    log(c,'connection.test_'+state,'test='+row['id'])
            except BotHTTPError as e:
                explanations={401:'密钥未被接受，请在上方重新填写 key。',403:'服务拒绝访问，请检查 Routine 权限、状态或密钥。',404:'未找到这个入口，请重新复制 Routine 的 POST to 地址。',429:'服务限流，请稍后再手动测试。'}
                detail=f'HTTP {e.status}：'+explanations.get(e.status,'服务未接受调用，请检查 Routine 是否启用。')
                with self.db.tx() as c:
                    c.execute("UPDATE connection_tests SET state='failed',detail=?,updated_at=? WHERE id=? AND state='sending'",(detail,now(),row['id']))
                    log(c,'connection.test_rejected',f'test={row["id"]}; http={e.status}','WARN')
            except Exception:
                with self.db.tx() as c:
                    c.execute("UPDATE connection_tests SET state='uncertain',detail=?,updated_at=? WHERE id=? AND state='sending'",(DETAILS['uncertain'],now(),row['id']))
                    log(c,'connection.test_uncertain','test='+row['id'],'WARN')

    def _redact(self,text,receipt=''):
        for value in (bot_token(self.data_dir),receipt):
            if value:
                text=text.replace(value,'[已隐藏密钥]')
        return text

    def receive_result(self,d,authorization):
        if set(d)!={'correlation_id','text'}:
            raise Invalid('结果只接受 correlation_id 和 text')
        identity=string(d,'correlation_id',50)
        body=string(d,'text',8000)
        token=bearer_token(authorization)
        digest=hashlib.sha256(token.encode()).hexdigest()
        with self.db.tx() as c:
            row=c.execute('SELECT * FROM connection_tests WHERE id=?',(identity,)).fetchone()
            if not token or not row or not row['callback_hash'] or not hmac.compare_digest(digest,row['callback_hash']):
                raise PermissionError('测试结果鉴权失败')
            clean=self._redact(body,token)
            if row['state']=='received':
                if row['result']!=clean:
                    raise Invalid('重复结果内容冲突')
                return {'duplicate':True}
            if row['state'] not in ('sending','accepted','uncertain') or row['deadline']<time.time():
                raise Invalid('测试已结束或回传已超时')
            c.execute("UPDATE connection_tests SET state='received',result=?,detail=?,updated_at=? WHERE id=?",(clean,DETAILS['received'],now(),identity))
            log(c,'connection.result_received','test='+identity)
        return {'duplicate':False}

    def review_result(self,d):
        identity=string(d,'correlation_id',50)
        body=self._redact(string(d,'text',8000))
        with self.db.tx() as c:
            row=c.execute('SELECT * FROM connection_tests WHERE id=?',(identity,)).fetchone()
            if not row or row['state'] not in ('accepted','uncertain','expired','reviewed'):
                raise Invalid('当前测试不接受人工导入')
            c.execute("UPDATE connection_tests SET state='reviewed',result=?,detail=?,updated_at=? WHERE id=?",(body,DETAILS['reviewed'],now(),identity))
            log(c,'connection.result_reviewed','test='+identity)
        return {'ok':True}

    def close_test(self,d):
        identity=string(d,'id',50)
        with self.db.tx() as c:
            c.execute("UPDATE connection_tests SET state='closed',detail=?,updated_at=? WHERE id=? AND state IN ('queued','sending','accepted','uncertain')",(DETAILS['closed'],now(),identity))
        return {'ok':True}
