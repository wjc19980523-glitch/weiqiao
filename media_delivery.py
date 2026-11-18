"""Generic image / native voice outbox with explicit draft or scoped chat approval."""
import json
import time
import uuid
from db import now,log
from integrations import Invalid
from wechat import ACCOUNT

class MediaDelivery:
    def __init__(self,media):
        self.m=media;self.b=media.b;self.db=media.db
        with self.db.tx() as c:
            c.execute('''CREATE TABLE IF NOT EXISTS media_outbox(id TEXT PRIMARY KEY,job_id TEXT,slot INTEGER,
              wxid TEXT,group_id TEXT,revision TEXT,kind TEXT,blob TEXT,state TEXT,source_id TEXT,native_job TEXT,
              external_id TEXT,detail TEXT,created_at TEXT,deadline REAL)''')
            c.execute("UPDATE media_outbox SET state='uncertain',detail='提交期间重启；不会自动重新发送' WHERE state IN ('uploading','submitting')")
            if 'retryable' not in {r['name'] for r in c.execute('PRAGMA table_info(media_outbox)')}:
                c.execute('ALTER TABLE media_outbox ADD COLUMN retryable INTEGER NOT NULL DEFAULT 0')
            for name in ('previous_native_job','quality'):
                if name not in {r['name'] for r in c.execute('PRAGMA table_info(media_outbox)')}:
                    c.execute("ALTER TABLE media_outbox ADD COLUMN "+name+" TEXT NOT NULL DEFAULT '"+('original' if name=='quality' else '')+"'")
        # Query known operations once after restart, including previously misread
        # receipts. This never submits, uploads or retries a send.
        self.recovery=[r['id'] for r in self.db.rows("SELECT id FROM media_outbox WHERE native_job<>'' AND state IN ('uncertain','failed')")]
    def row(self,identity):
        if not isinstance(identity,str) or len(identity)>64:raise Invalid('媒体编号无效')
        rows=self.db.rows('SELECT * FROM media_outbox WHERE id=?',(identity,))
        if not rows:raise Invalid('媒体草稿不存在')
        return rows[0]
    def state(self,identity,state,detail):
        with self.db.tx() as c:
            c.execute('UPDATE media_outbox SET state=?,detail=? WHERE id=?',(state,detail,identity))
            log(c,'media.delivery','draft='+identity+'; state='+state)
    def draft(self,identity,data,mime,kind):
        try:identity=str(uuid.UUID(identity))
        except (ValueError,TypeError,AttributeError):raise Invalid('媒体请求编号无效') from None
        with self.b.lock,self.b.wechat.lock:
            w=self.b.wechat.profile();p=self.m.profile()
            if not self.b.wechat.snapshot()['connected'] or not w['target'] or not w['receive_enabled']:raise Invalid('请先核对在线小号和目标群')
            info=self.m.bytes.put(data,mime,kind)
            with self.db.tx() as c:
                old=c.execute('SELECT * FROM media_outbox WHERE id=?',(identity,)).fetchone()
                if old:
                    if json.loads(old['blob'])!=info or old['wxid']!=w['wxid'] or old['group_id']!=w['target']:raise Invalid('草稿编号内容冲突')
                    return {'id':identity,'duplicate':True}
                c.execute('INSERT INTO media_outbox(id,job_id,slot,wxid,group_id,revision,kind,blob,state,source_id,native_job,external_id,detail,created_at,deadline,quality) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (identity,'',0,w['wxid'],w['target'],p['revision'],kind,json.dumps(info),'draft','','','','本地上传草稿；预览后确认发送',now(),time.time()+1800,'standard' if kind=='image' else 'original'))
            return {'id':identity,'duplicate':False}
    def stage(self,job):
        p=self.m.profile()
        with self.db.tx() as c:
            for row in c.execute('SELECT * FROM chat_media_outputs WHERE job_id=? ORDER BY slot',(job['id'],)).fetchall():
                identity=str(uuid.uuid5(uuid.NAMESPACE_URL,'media:'+job['id']+':'+str(row['slot'])))
                info=json.loads(row['blob'])
                c.execute('INSERT OR IGNORE INTO media_outbox(id,job_id,slot,wxid,group_id,revision,kind,blob,state,source_id,native_job,external_id,detail,created_at,deadline,quality) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (identity,job['id'],row['slot'],job['wxid'],job['group_id'],p['revision'],info['kind'],row['blob'],'draft','','','','Cheng 媒体结果，尚未发送',now(),time.time()+1800,'standard' if info['kind']=='image' else 'original'))
    def after_text(self,job):
        if not self.db.rows('SELECT 1 FROM chat_media_outputs WHERE job_id=?',(job['id'],)):return
        self.stage(job)
        with self.db.tx() as c:
            c.execute("UPDATE real_bot_jobs SET state='media_pending',detail='文字已发送，等待媒体回执' WHERE id=? AND state='sent' AND mode='auto'",(job['id'],))
    def content(self,identity):
        row=self.row(identity);w=self.b.wechat.profile()
        if row['wxid']!=w['wxid'] or row['group_id']!=w['target']:raise Invalid('媒体不在当前账号与群范围')
        info=json.loads(row['blob']);return self.m.bytes.read(info),info['mime']
    def valid(self,row):
        w=self.b.wechat.profile();p=self.m.profile()
        if row['wxid']!=w['wxid'] or row['group_id']!=w['target'] or row['revision']!=p['revision'] or not w['receive_enabled']:return False
        if row['job_id']:
            jobs=self.db.rows('SELECT * FROM real_bot_jobs WHERE id=?',(row['job_id'],))
            if not jobs or not self.b._valid(jobs[0]) or not self.m.enabled_for(jobs[0]):return False
        return True
    def send(self,d):
        if set(d)!={'id','confirmed'} or d['confirmed'] is not True:raise Invalid('请先预览并明确确认发送到当前测试群')
        with self.b.lock,self.b.connections.lock,self.b.wechat.lock:
            row=self.row(d['id'])
            if row['state']!='draft':return {'state':row['state'],'duplicate':True}
            group=self.db.rows('SELECT enabled,allow_reply FROM groups WHERE id=?',('wechat:'+row['group_id'],))
            if not self.valid(row) or not self.b.wechat.snapshot()['connected'] or not group or not group[0]['enabled'] or not group[0]['allow_reply']:raise Invalid('账号、群或媒体授权已变化，未发送')
            if row['deadline']<time.time():raise Invalid('媒体草稿超过30分钟，请重新生成')
            info=json.loads(row['blob']);data=self.m.bytes.read(info)
            self.state(row['id'],'uploading','正在上传媒体文件')
            try:
                # All new ordinary image sends use the verified standard path.
                # Existing unsent drafts adopt it too; report images use a
                # separate original-quality sender.
                if row['kind']=='image':
                    with self.db.tx() as c:c.execute("UPDATE media_outbox SET quality='standard' WHERE id=?",(row['id'],))
                source=self.b.wechat.adapter.upload_media(data,info['mime'],row['kind'])
                with self.db.tx() as c:c.execute('UPDATE media_outbox SET source_id=? WHERE id=?',(source,row['id']))
                self.state(row['id'],'submitting','已上传，正在提交一次微信发送')
                receipt=self.b.wechat.adapter.start_media(row['wxid'],row['group_id'],source,'media-'+row['id'],row['kind'])
                with self.db.tx() as c:c.execute('UPDATE media_outbox SET native_job=? WHERE id=?',(receipt['id'],row['id']))
                self.state(row['id'],'sending','微信已受理媒体任务，等待真实发送回执')
                self.finish(row['id'],receipt)
            except Exception:self.state(row['id'],'uncertain','媒体操作回执未确认；不会自动重新上传或发送')
            return {'state':self.row(row['id'])['state'],'duplicate':False}
    def finish(self,identity,receipt):
        row=self.row(identity)
        if row['state'] not in ('sending','uncertain','failed'):return
        from agent_wechat import AgentWeChatAdapter
        AgentWeChatAdapter.validate_media_job(receipt,row['source_id'],row['group_id'],row['native_job'],row['kind'])
        if receipt['state']=='accepted':
            with self.db.tx() as c:
                detail='微信已接受图片，上传核验通过；不代表已阅读' if row['kind']=='image' else '微信已接受语音，原生回执与语音段匹配；不代表已收听'
                if row['kind']=='image' and row['quality']=='standard':detail='微信已接受普通画质图片，上传核验通过；原文件保留在本机'
                c.execute("UPDATE media_outbox SET state='sent',retryable=0,external_id=?,detail=? WHERE id=?",(receipt['serverMessageId'],detail,identity))
                c.execute('''INSERT OR IGNORE INTO messages(external_id,account_id,group_id,sender_id,type,text,
                  mentioned,is_self,origin,direction,status,timestamp,received_at,correlation_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                  (receipt['serverMessageId'],ACCOUNT,'wechat:'+row['group_id'],row['wxid'],row['kind'],'[Cheng 图片]' if row['kind']=='image' else '[Cheng 语音]',0,1,'bot','out','sent',now(),now(),row['job_id'] or identity))
                log(c,'media.sent','draft='+identity+'; kind='+row['kind'])
        elif receipt['state'] in ('failed','unsupported','expired','cancelled','needs_review'):
            retryable=row['kind']=='image' and AgentWeChatAdapter.retryable_image_readback(receipt)
            reasons={'transport_unavailable':'微信媒体传输异常','media_integrity_failed':'媒体完整性校验失败','media_encoder_unavailable':'原生媒体编码器不可用','media_expired':'微信媒体已过期','voice_duration_limit':'语音超过原生时长上限'}
            detail=reasons.get(receipt.get('reason'),'微信媒体发送未成功')
            if retryable:detail+='：上传后的回读校验失败，确认尚未提交群消息；可手动恢复原任务'
            else:detail+='；未自动重发'
            with self.db.tx() as c:c.execute('UPDATE media_outbox SET retryable=? WHERE id=?',(int(retryable),identity))
            self.state(identity,'uncertain' if receipt['state']=='needs_review' else 'failed',detail)

    def settle_parent(self,identity):
        row=self.row(identity)
        if not row['job_id']:return
        with self.db.tx() as c:
            job=c.execute('SELECT * FROM real_bot_jobs WHERE id=?',(row['job_id'],)).fetchone()
            if not job or job['mode']!='auto':return
            media=c.execute('SELECT state FROM media_outbox WHERE job_id=?',(job['id'],)).fetchall()
            parts=c.execute('SELECT d.state FROM chat_reply_parts p JOIN wechat_drafts d ON d.id=p.draft_id WHERE p.job_id=?',(job['id'],)).fetchall()
            if media and all(r['state']=='sent' for r in media) and parts and all(r['state']=='sent' for r in parts):
                c.execute("UPDATE real_bot_jobs SET state='sent',detail='文字和媒体全部取得微信回执' WHERE id=?",(job['id'],))
            elif any(r['state']=='failed' for r in media):
                c.execute("UPDATE real_bot_jobs SET state='failed',detail='文字与媒体分开核验；媒体发送失败，详见图片/语音页面' WHERE id=?",(job['id'],))

    def reconcile(self,d):
        if set(d)!={'id'}:raise Invalid('媒体回执查询参数无效')
        with self.b.lock:
            row=self.row(d['id']);w=self.b.wechat.profile()
            if row['wxid']!=w['wxid'] or row['group_id']!=w['target']:raise Invalid('媒体不在当前账号与群范围')
            if not row['native_job']:raise Invalid('没有原生任务编号，不能查询或盲目重发')
            receipt=self.b.wechat.adapter.media_job(row['native_job'],row['source_id'],row['group_id'],row['kind'])
            self.finish(row['id'],receipt);self.settle_parent(row['id'])
            return {'state':self.row(row['id'])['state'],'retryable':bool(self.row(row['id'])['retryable'])}

    def retry_send(self,d):
        if set(d)!={'id','confirmed'} or d['confirmed'] is not True:raise Invalid('请确认仅恢复尚未提交群消息的原图片任务')
        with self.b.lock,self.b.connections.lock,self.b.wechat.lock:
            row=self.row(d['id'])
            if row['state']!='failed':return {'state':row['state'],'duplicate':True}
            group=self.db.rows('SELECT enabled,allow_reply FROM groups WHERE id=?',('wechat:'+row['group_id'],))
            if row['kind']!='image' or not row['native_job'] or not self.valid(row) or not self.b.wechat.snapshot()['connected'] or not group or not group[0]['enabled'] or not group[0]['allow_reply']:raise Invalid('账号、群或媒体授权已改变，不能恢复')
            from agent_wechat import AgentWeChatAdapter
            old=self.b.wechat.adapter.media_job(row['native_job'],row['source_id'],row['group_id'],'image')
            if not AgentWeChatAdapter.retryable_image_readback(old):raise Invalid('当前回执不能证明群消息尚未提交；禁止重发')
            # Intent before the one retry POST. Lost responses require read-only
            # reconciliation, never a new upload or a new send identifier.
            with self.db.tx() as c:c.execute("UPDATE media_outbox SET state='submitting',retryable=0,deadline=?,detail='正在恢复原图片任务；不会创建第二次发送' WHERE id=?",(time.time()+1800,row['id']))
            try:
                receipt=self.b.wechat.adapter.retry_image_readback(row['native_job'],row['source_id'],row['group_id'])
                self.state(row['id'],'sending','已恢复原图片任务，等待回读校验和微信回执')
                self.finish(row['id'],receipt);self.settle_parent(row['id'])
            except Exception:self.state(row['id'],'uncertain','恢复请求回执不确定；仅查询原任务，不再次恢复或重发')
            return {'state':self.row(row['id'])['state'],'duplicate':False}

    def send_standard(self,d):
        if set(d)!={'id','confirmed'} or d['confirmed'] is not True:raise Invalid('请先预览并确认改用普通画质')
        with self.b.lock,self.b.connections.lock,self.b.wechat.lock:
            row=self.row(d['id'])
            if row['state']!='failed' or row['previous_native_job']:return {'state':row['state'],'duplicate':True}
            if row['quality']!='original':raise Invalid('该任务已使用普通画质，不能再次改画质创建发送')
            group=self.db.rows('SELECT enabled,allow_reply FROM groups WHERE id=?',('wechat:'+row['group_id'],))
            if row['kind']!='image' or not row['native_job'] or not self.valid(row) or not self.b.wechat.snapshot()['connected'] or not group or not group[0]['enabled'] or not group[0]['allow_reply']:raise Invalid('账号、群或媒体授权已改变，不能发送')
            from agent_wechat import AgentWeChatAdapter
            old=self.b.wechat.adapter.media_job(row['native_job'],row['source_id'],row['group_id'],'image')
            if not AgentWeChatAdapter.retryable_image_readback(old):raise Invalid('原任务不能确认尚未提交，禁止改画质重发')
            # Persist the replacement intent before any mutation. Losing the POST
            # response must not allow reconciliation of the old job to unlock it.
            with self.db.tx() as c:
                c.execute("UPDATE media_outbox SET previous_native_job=native_job,native_job='',quality='standard',state='submitting',retryable=0,deadline=?,detail='原图未发送，正在改用普通画质' WHERE id=?",(time.time()+1800,row['id']))
            try:
                receipt=self.b.wechat.adapter.replace_failed_image_standard(row['wxid'],row['group_id'],row['source_id'],row['native_job'],'media-standard-'+row['id'])
                with self.db.tx() as c:c.execute('UPDATE media_outbox SET native_job=? WHERE id=?',(receipt['id'],row['id']))
                self.state(row['id'],'sending','已提交普通画质任务，仍需完整上传校验与微信回执')
                self.finish(row['id'],receipt);self.settle_parent(row['id'])
            except Exception:self.state(row['id'],'uncertain','普通画质提交回执不确定；保留原任务编号，不会自动再发')
            return {'state':self.row(row['id'])['state'],'duplicate':False}

    def tick(self):
        if self.recovery:
            identity=self.recovery.pop(0)
            try:self.reconcile({'id':identity})
            except Exception:pass
        for row in self.db.rows("SELECT * FROM media_outbox WHERE state='sending'"):
            try:self.reconcile({'id':row['id']})
            except Exception:pass
            if self.row(row['id'])['state']=='sending' and row['deadline']<time.time():self.state(row['id'],'uncertain','媒体回执超时；可查询原任务，不会重发')
        for job in self.db.rows("SELECT * FROM real_bot_jobs WHERE state='media_pending'"):
            rows=self.db.rows('SELECT * FROM media_outbox WHERE job_id=? ORDER BY slot',(job['id'],))
            if not rows:continue
            if all(r['state']=='sent' for r in rows):state,detail='sent','文字和媒体全部取得微信回执'
            elif any(r['state']=='failed' for r in rows):state,detail='failed','媒体发送失败；后续媒体已停止，详见图片/语音页面'
            elif any(r['state']=='uncertain' for r in rows):state,detail='uncertain','媒体发送未确认；后续媒体已停止，未重发'
            elif job['deadline']<time.time():state,detail='expired','媒体等待超时，未继续发送'
            elif not self.valid(rows[0]):state,detail='cancelled','媒体授权或目标改变，未继续发送'
            else:
                if any(r['state'] in ('sending','uploading','submitting') for r in rows):continue
                pending=next((r for r in rows if r['state']=='draft'),None)
                if pending:
                    try:self.send({'id':pending['id'],'confirmed':True})
                    except Invalid:pass
                continue
            with self.db.tx() as c:c.execute('UPDATE real_bot_jobs SET state=?,detail=? WHERE id=?',(state,detail,job['id']))
