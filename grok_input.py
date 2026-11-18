"""Small webhook triggers and immutable, authenticated full task snapshots.

Transport size is independent of history size. The full original question is
never sliced; Grok assembles UTF-8 JSON chunks and verifies SHA-256 before work.
Credentials are carried only in the trigger, never persisted in the snapshot.
"""
import hashlib
import hmac
import json
import re
import time
from urllib.parse import urlsplit,urlunsplit

from callback_auth import bearer_token
from db import log,now
from integrations import Invalid,request_body

CHUNK_CHARS=4000
MAX_INPUT_BYTES=2*1024*1024


def clean(value):
    if isinstance(value,dict):return {k:clean(v) for k,v in value.items() if k not in ('callback_token','Authorization','authorization')}
    if isinstance(value,list):return [clean(v) for v in value]
    return value


class GrokInput:
    def __init__(self,bridge):
        self.b=bridge;self.db=bridge.db
        with self.db.tx() as c:
            c.execute('''CREATE TABLE IF NOT EXISTS grok_task_inputs(job_id TEXT PRIMARY KEY,
              payload TEXT,sha256 TEXT,pages INTEGER,input_bytes INTEGER,webhook_bytes INTEGER,
              context_revision TEXT,media_revision TEXT,created_at TEXT)''')

    def prepare(self,job,request,settings):
        if settings['bot_mode']!='grok_routine':return None
        try:payload=json.loads(request['text'])
        except (ValueError,TypeError):payload={'question':request['text']}
        if not isinstance(payload,dict):payload={'question':request['text']}
        snapshot={'correlation_id':job['id'],'kind':request['kind'],'payload':clean(payload)}
        # The full contract is returned after bootstrap, without repeating secrets.
        for key in ('account_id','group_id','attachments','media_contract','tool_contract','scheduled_execution'):
            if key in request:snapshot[key]=clean(request[key])
        raw=json.dumps(snapshot,ensure_ascii=False,separators=(',',':'));encoded=raw.encode('utf-8')
        if len(encoded)>MAX_INPUT_BYTES:raise Invalid('完整任务超过2 MiB安全上限，请拆分任务；未提交 Grok')
        digest=hashlib.sha256(encoded).hexdigest();pages=(len(raw)+CHUNK_CHARS-1)//CHUNK_CHARS
        u=urlsplit(request['callback_url']);url=urlunsplit((u.scheme,u.netloc,'/api/bridge/tools/'+job['id'],'',''))
        instruction=('先按 tool_contract 调用 task.read，读取 page=0 至 pages-1 的全部分块；可用代码循环请求。'
            '按 page 顺序拼接 result.json_chunk，按 UTF-8 计算 SHA-256 与 input_sha256 比对，再解析为 JSON。'
            '完整用户问题和资料在 full.payload；按 full.kind 处理 full.payload.question 或 requirements，'
            '遵循其中任务协议，使用 full.attachments/media_contract/tool_contract（若有）。'
            '所有鉴权沿用本次 result_contract.headers.Authorization；最终向本次 callback_url 回传原 correlation_id/text 一次。'
            '读取后分段查看相关资料，勿一次打印整个大 JSON 造成工具输出截断；必须读取完整问题和任务协议。'
            '缺页、校验失败或读取失败时不猜测任务，不重复执行。')
        question=payload.get('question','')
        if isinstance(question,str) and len(question.encode('utf-8'))<=600:
            instruction='完整当前问题：'+json.dumps(question,ensure_ascii=False)+'。'+instruction
        trigger={'correlation_id':job['id'],'kind':request['kind'],
            'text':json.dumps({'question' if request['kind']=='chat' else 'requirements':instruction},ensure_ascii=False,separators=(',',':')),
            'callback_url':request['callback_url'],
            'result_contract':{'method':'POST','headers':request['result_contract']['headers'],'json_fields':['correlation_id','text']},
            'callback_token':request['callback_token'],
            'tool_contract':{'url':url,'method':'POST','headers':{'Content-Type':'application/json'},
                'authorization':'Use this request result_contract.headers.Authorization exactly',
                'tools':[{'name':'task.read','arguments':{'page':'整数，0至pages-1'},'description':'读取本次完整任务的不可变 JSON 分块；此工具适用于所有 kind。'}],
                'body':{'tool':'task.read','arguments':{'page':0}},'pages':pages,'input_sha256':digest,
                'encoding':'Concatenate json_chunk strings in page order; SHA-256 of UTF-8 JSON; parse the complete JSON, not each chunk.'},
            'idempotency_key':job['id'],'schema_version':'1'}
        size=len(request_body({'_routine_trigger':trigger},settings))
        context=json.loads(job['context'] or '{}')
        with self.db.tx() as c:
            # A crash before the submitting transition can leave a queued snapshot.
            # It is inaccessible until a callback credential has been committed.
            c.execute('INSERT OR REPLACE INTO grok_task_inputs VALUES(?,?,?,?,?,?,?,?,?)',
                (job['id'],raw,digest,pages,len(encoded),size,context.get('revision',''),context.get('media_revision',''),now()))
            log(c,'bridge.payload','job='+job['id']+'; webhook_bytes='+str(size)+'; input_bytes='+str(len(encoded))+'; pages='+str(pages))
        return trigger

    def authorize(self,identity,authorization):
        if not isinstance(identity,str) or not re.fullmatch('[0-9a-f-]{36}',identity):raise PermissionError('任务资料鉴权失败')
        token=bearer_token(authorization);rows=self.db.rows('SELECT * FROM real_bot_jobs WHERE id=?',(identity,))
        if not token or not rows or not rows[0]['callback_hash'] or not hmac.compare_digest(hashlib.sha256(token.encode()).hexdigest(),rows[0]['callback_hash']):raise PermissionError('任务资料鉴权失败')
        job=rows[0]
        if job['state'] not in ('submitting','waiting','uncertain') or job['deadline']<time.time() or not self.b._valid(job):raise PermissionError('任务已结束、过期或绑定已变化')
        snapshots=self.db.rows('SELECT * FROM grok_task_inputs WHERE job_id=?',(identity,))
        if not snapshots:raise PermissionError('此任务没有完整资料快照')
        snapshot=snapshots[0]
        if ((snapshot['context_revision'] and snapshot['context_revision']!=self.b.context.profile()['revision'])
                or (snapshot['media_revision'] and snapshot['media_revision']!=self.b.media.profile()['revision'])):
            raise PermissionError('任务资料授权已变化')
        return snapshot

    def read(self,identity,authorization,args):
        with self.b.lock:
            snapshot=self.authorize(identity,authorization)
            if set(args)!={'page'} or type(args['page']) is not int or not 0<=args['page']<snapshot['pages']:raise Invalid('page 必须是本次快照有效的整数分块编号')
            page=args['page'];chunk=snapshot['payload'][page*CHUNK_CHARS:(page+1)*CHUNK_CHARS]
            with self.db.tx() as c:
                c.execute('INSERT INTO grok_tool_calls(job_id,tool,state,created_at) VALUES(?,?,?,?)',(identity,'task.read','ok',now()))
                log(c,'grok.tool','job='+identity+'; tool=task.read; page='+str(page))
            return {'ok':True,'tool':'task.read','result':{'page':page,'pages':snapshot['pages'],'json_chunk':chunk,
                'input_sha256':snapshot['sha256'],'chunk_sha256':hashlib.sha256(chunk.encode('utf-8')).hexdigest(),
                'next_page':page+1 if page+1<snapshot['pages'] else None}}

    def snapshot(self):
        return self.db.rows('SELECT job_id,input_bytes,webhook_bytes,pages,created_at FROM grok_task_inputs ORDER BY rowid DESC LIMIT 20')
