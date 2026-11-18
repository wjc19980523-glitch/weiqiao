"""Explicitly requested, same-message file retrieval. Never follow URLs or local paths."""
import json
import time
import threading
from pathlib import PurePosixPath
from db import log
from integrations import Invalid
from document_reader import extract,SUPPORTED

class ChatDocuments:
    def __init__(self,context):
        self.ctx=context;self.b=context.b;self.db=self.b.db;self.io_lock=threading.RLock()
        with self.db.tx() as c:
            c.executescript('''CREATE TABLE IF NOT EXISTS native_message_refs(message_id INTEGER PRIMARY KEY,native_id TEXT,quoted_server_id TEXT);
                CREATE TABLE IF NOT EXISTS chat_documents(message_id INTEGER PRIMARY KEY,native_id TEXT,filename TEXT,
                    state TEXT,asset_id TEXT,job_id TEXT,started REAL,size INTEGER,sha256 TEXT,extracted TEXT,detail TEXT);''')
    def remember(self,c,mid,msg,raw):
        if not isinstance(raw,dict) or not isinstance(raw.get('id'),str) or len(raw['id'])>512:return
        quote=raw.get('quote') or {};quoted=quote.get('serverId','') if isinstance(quote,dict) else ''
        c.execute('INSERT OR IGNORE INTO native_message_refs VALUES(?,?,?)',(mid,raw['id'],quoted))
        if msg['type']=='file' and not msg['is_self'] and msg['origin']!='bot':
            c.execute('INSERT OR IGNORE INTO chat_documents VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                (mid,raw['id'],'等待附件名称','registered','','',0,0,'','','尚未读取；请在群里 @ Cheng 要求分析'))
    def row(self,mid):
        rows=self.db.rows('SELECT * FROM chat_documents WHERE message_id=?',(mid,))
        if not rows:raise Invalid('找不到文件消息，请重新发送文件再 @ Cheng')
        return rows[0]
    def update(self,mid,**values):
        with self.db.tx() as c:c.execute('UPDATE chat_documents SET '+','.join(k+'=?' for k in values)+' WHERE message_id=?',(*values.values(),mid))
    def inspect(self,mid):
        row=self.row(mid)
        assets=self.b.wechat.adapter.file_assets(row['native_id'])
        if len(assets)!=1:raise Invalid('没有找到唯一的普通文件附件，请将文件直接发送到本群')
        a=assets[0]
        self.update(mid,filename=a['filename'],size=a['size'],asset_id=a['id'])
        if PurePosixPath(a['filename'].lower()).suffix not in SUPPORTED:raise Invalid('支持 .docx、.xlsx、.csv、.md、.pptx、.pdf、.txt；请将 .doc/.xls 另存为新格式后重发')
        if a['state'] in ('expired','unsupported'):raise Invalid('微信附件已过期或不支持下载，请重新发送')
        return a
    def read(self,mid):
        with self.io_lock:return self._read(mid)
    def _read(self,mid):
        row=self.row(mid)
        if row['state']=='ready':return json.loads(row['extracted'])
        if row['state']=='failed':raise Invalid(row['detail'])
        try:
            if row['started'] and time.time()-row['started']>180:raise Invalid('附件下载等待超过3分钟；请在平台重试或重新发送文件')
            a=self.inspect(mid)
            if a['state']!='available':
                if not row['started']:
                    # Persist before submitting; a restart never blindly creates a second download.
                    self.update(mid,state='downloading',started=time.time(),detail='正在等待微信附件下载')
                    job=self.b.wechat.adapter.download_file(row['native_id'],a['id']);self.update(mid,job_id=job)
                return None
            data=self.b.wechat.adapter.file_content(a)
            result=extract(data,a['filename']);result['filename']=a['filename'];result['sha256']=a['sha256']
            self.update(mid,state='ready',extracted=json.dumps(result,ensure_ascii=False),sha256=a['sha256'],detail='已校验并提取文本'+('；内容截取，非全文' if result['partial'] else ''))
            with self.db.tx() as c:log(c,'document.extracted','message='+str(mid)+'; partial='+str(result['partial']))
            return result
        except Exception as e:
            detail=str(e) if isinstance(e,Invalid) else '附件读取失败，未交给 Bot；请检查微信服务后在平台重试'
            self.update(mid,state='failed',detail=detail)
            with self.db.tx() as c:log(c,'document.failed','message='+str(mid),'WARN')
            raise Invalid(detail) from None
    def retry(self,d):
        if set(d)!={'message_id'} or type(d['message_id']) is not int:raise Invalid('请选择文件记录')
        row=self.row(d['message_id']);p=self.ctx.profile();wx=self.b.wechat.profile()
        message=self.db.rows('SELECT group_id,account_id FROM messages WHERE id=?',(row['message_id'],))[0]
        from wechat import ACCOUNT
        if not p['documents'] or wx['wxid']!=p['wxid'] or wx['target']!=p['group_id'] or message['group_id']!='wechat:'+p['group_id'] or message['account_id']!=ACCOUNT:raise Invalid('当前账号或群范围不匹配')
        if row['state']!='failed':raise Invalid('只有读取失败的文件需要重试')
        self.update(row['message_id'],state='registered',started=0,job_id='',detail='已允许下次明确读取请求重试')
        return {'ok':True}
