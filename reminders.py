"""Durable local schedules for fixed messages and existing Grok jobs."""
import json
import re
import time
import unicodedata
import uuid
import threading
from datetime import datetime, timedelta, timezone

from db import now, log
from integrations import Invalid
from service import boolean, string
from wechat import ACCOUNT

from schedule_parser import TZ,NUM,HELP,number,parse_command,next_due,schedule_label
ACTIVE=('pending','queued','running')


class Reminders:
    def __init__(self,bridge):
        self.b=bridge;self.db=bridge.db;self.wx=bridge.wechat
        self.lock=threading.RLock()
        with self.db.tx() as c:
            c.executescript('''CREATE TABLE IF NOT EXISTS reminder_profile(id INTEGER PRIMARY KEY CHECK(id=1),value TEXT);
                CREATE TABLE IF NOT EXISTS reminders(id TEXT PRIMARY KEY,code TEXT UNIQUE,message_id INTEGER UNIQUE,
                    wxid TEXT,group_id TEXT,owner TEXT,content TEXT,due REAL,state TEXT,created_at TEXT,delivered_at TEXT,
                    external_id TEXT,detail TEXT);
                CREATE INDEX IF NOT EXISTS reminder_due ON reminders(state,due);
                CREATE TABLE IF NOT EXISTS reminder_outbox(id TEXT PRIMARY KEY,reminder_id TEXT,kind TEXT,
                    wxid TEXT,group_id TEXT,text TEXT,state TEXT,expires REAL,created_at TEXT,external_id TEXT,detail TEXT);''')
            columns={r[1] for r in c.execute('PRAGMA table_info(reminders)')}
            for name,definition in [('task_type',"TEXT NOT NULL DEFAULT 'message'"),('schedule',"TEXT NOT NULL DEFAULT '{}'"),('runs','INTEGER NOT NULL DEFAULT 0'),('missed','INTEGER NOT NULL DEFAULT 0')]:
                if name not in columns:c.execute('ALTER TABLE reminders ADD COLUMN '+name+' '+definition)
            c.execute('''CREATE TABLE IF NOT EXISTS reminder_runs(id TEXT PRIMARY KEY,reminder_id TEXT,
                planned REAL,started REAL,state TEXT,job_id TEXT,finished TEXT,detail TEXT,
                UNIQUE(reminder_id,planned));''')
            c.execute('INSERT OR IGNORE INTO reminder_profile VALUES(1,?)',(json.dumps({'enabled':False,'wxid':'','group_id':'','enabled_since':0,'cursor':0}),))
            uncertain=c.execute("SELECT reminder_id FROM reminder_outbox WHERE state='sending' AND kind='due'").fetchall()
            for r in uncertain:
                run=c.execute("SELECT * FROM reminder_runs WHERE reminder_id=? AND state='sending'",(r['reminder_id'],)).fetchone()
                if run:self._finish(c,run,'uncertain','发送期间重启；本次不自动重发',time.time())
                else:c.execute("UPDATE reminders SET state='uncertain',detail='发送期间重启；不自动重发' WHERE id=?",(r['reminder_id'],))
            c.execute("UPDATE reminder_outbox SET state='uncertain',detail='发送期间重启；不自动重发' WHERE state='sending'")
            c.execute("UPDATE reminders SET state='pending',detail='等待到点由 Grok 回复' WHERE state='queued' AND id IN (SELECT reminder_id FROM reminder_outbox WHERE state='queued' AND kind='due')")
            c.execute("UPDATE reminder_outbox SET state='cancelled',detail='已升级为全部经过 Grok；本地模板不再发送' WHERE state='queued'")

    def profile(self,c=None):
        if c:return json.loads(c.execute('SELECT value FROM reminder_profile').fetchone()[0])
        return json.loads(self.db.rows('SELECT value FROM reminder_profile')[0]['value'])

    def snapshot(self):
        p=self.profile()
        return {'config':{k:p[k] for k in ('enabled','group_id')},
                'pending':self.db.rows("SELECT count(*) AS n FROM reminders WHERE state IN ('pending','queued','running')")[0]['n'],
                'history':[{**r,'schedule_label':schedule_label(json.loads(r['schedule']))} for r in self.db.rows('SELECT id,code,content,due,state,task_type,schedule,runs,missed,created_at,delivered_at,detail FROM reminders ORDER BY due DESC LIMIT 100')],
                'runs':self.db.rows("SELECT x.*,r.code,r.content,r.task_type,(SELECT time FROM logs WHERE event='bridge.result_received' AND detail='job='||x.job_id ORDER BY id LIMIT 1) AS returned_at FROM reminder_runs x JOIN reminders r ON r.id=x.reminder_id ORDER BY x.planned DESC LIMIT 50"),
                'commands':self.b.scheduler.snapshot(),
                'help':HELP,'timezone':'Asia/Shanghai','late_grace_seconds':600}

    def configure(self,d):
        if set(d)!={'enabled','group_id','confirmed'} or not boolean(d,'confirmed'):raise Invalid('请确认定时提醒的群和发送权限')
        enabled=boolean(d,'enabled')
        with self.wx.lock,self.db.tx() as c:
            w=self.wx.profile(c);p=self.profile(c)
            if enabled and (self.wx.adapter_kind!='agent-wechat' or not self.wx.snapshot()['connected'] or not w['receive_enabled'] or not w['target'] or d['group_id']!=w['target']):
                raise Invalid('请先确认在线小号与正在接收的目标群')
            same=p['wxid']==w['wxid'] and p['group_id']==w['target']
            p.update(enabled=enabled,wxid=w['wxid'],group_id=w['target'],enabled_since=int(time.time()),
                     cursor=c.execute('SELECT COALESCE(max(id),0) FROM messages').fetchone()[0])
            c.execute('UPDATE reminder_profile SET value=?',(json.dumps(p),))
            if not same:
                c.execute("UPDATE reminders SET state='cancelled',detail='任务账号或群改变；未发送' WHERE state IN ('pending','queued','running')")
                c.execute("UPDATE reminder_outbox SET state='cancelled',detail='提醒范围改变；未发送' WHERE state='queued'")
            log(c,'reminder.configured','enabled='+str(enabled))
        return self.snapshot()

    def _cancel(self,c,identity):
        c.execute("UPDATE reminders SET state='cancelled',detail='已取消后续执行；已开始的云端请求不重投' WHERE id=? AND state IN ('pending','queued','running')",(identity,))
        c.execute("UPDATE reminder_outbox SET state='cancelled',detail='提醒已取消' WHERE reminder_id=? AND state='queued'",(identity,))
        c.execute("UPDATE real_bot_jobs SET state='cancelled',detail='所属定时任务已取消，结果不再发送' WHERE id IN (SELECT job_id FROM reminder_runs WHERE reminder_id=?) AND state IN ('queued','submitting','waiting','received','uncertain')",(identity,))
        c.execute("UPDATE reminder_runs SET state='cancelled',finished=?,detail='任务已取消' WHERE reminder_id=? AND state IN ('queued','running')",(now(),identity))

    def cancel(self,d):
        if set(d)!={'id'}:raise Invalid('取消提醒只接受任务 ID')
        identity=string(d,'id',50)
        with self.wx.lock,self.db.tx() as c:
            if not c.execute('SELECT id FROM reminders WHERE id=?',(identity,)).fetchone():raise Invalid('提醒不存在')
            self._cancel(c,identity);log(c,'reminder.cancelled','id='+identity)
        return self.snapshot()

    def valid_job(self,job):
        rows=self.db.rows("SELECT r.*,x.state AS run_state FROM reminder_runs x JOIN reminders r ON r.id=x.reminder_id WHERE x.job_id=?",(job['id'],))
        if not rows:return True
        r=rows[0];p=self.profile()
        return bool(p['enabled'] and r['state']!='cancelled' and r['wxid']==job['wxid'] and r['group_id']==job['group_id']
                    and r['wxid']==p['wxid'] and r['group_id']==p['group_id'] and r['run_state'] not in ('cancelled','expired','failed','uncertain'))

    def _finish(self,c,run,state,detail,current,external=''):
        c.execute('UPDATE reminder_runs SET state=?,finished=?,detail=? WHERE id=?',(state,now(),detail,run['id']))
        r=c.execute('SELECT * FROM reminders WHERE id=?',(run['reminder_id'],)).fetchone()
        if not r or r['state']=='cancelled':return
        spec=json.loads(r['schedule']);future,missed=next_due(spec,run['planned'],current)
        if future is not None:
            c.execute("UPDATE reminders SET state='pending',due=?,missed=missed+?,delivered_at=CASE WHEN ?='sent' THEN ? ELSE delivered_at END,external_id=?,detail=? WHERE id=?",
                (future,missed,state,now(),external,'上次：'+detail+'；等待下一次计划时间'+(f'；跳过 {missed} 个已过时点' if missed else ''),r['id']))
        else:
            c.execute('UPDATE reminders SET state=?,delivered_at=?,external_id=?,detail=?,missed=missed+? WHERE id=?',
                (state,now() if state=='sent' else r['delivered_at'],external,detail,missed,r['id']))

    def _sync_runs(self,c,current):
        rows=c.execute("SELECT x.*,j.state AS job_state,j.detail AS job_detail,j.response IS NOT NULL AS has_response FROM reminder_runs x JOIN real_bot_jobs j ON j.id=x.job_id WHERE x.state IN ('queued','running')").fetchall()
        for row in rows:
            state=row['job_state']
            if state=='uncertain' and not row['has_response']:
                c.execute("UPDATE reminders SET detail='Grok 请求结果尚未确认；等待可能的回传，不重复调用' WHERE id=?",(row['reminder_id'],));continue
            if state in ('sent','failed','expired','cancelled','uncertain','draft'):
                self._finish(c,row,state,row['job_detail'],current)
            else:
                c.execute('UPDATE reminder_runs SET detail=? WHERE id=?',(row['job_detail'],row['id']))
                c.execute("UPDATE reminders SET detail=? WHERE id=? AND state='running'",(row['job_detail'],row['reminder_id']))

    def _queue_bot(self,c,r,run_id,current):
        b=self.b;p=b.profile(c)
        identity=str(uuid.uuid5(uuid.NAMESPACE_URL,'scheduled-bot:'+run_id))
        c.execute('''INSERT OR IGNORE INTO real_bot_jobs(id,message_id,state,revision,fingerprint,wxid,group_id,mode,response,detail,
            created_at,created_epoch,deadline,kind,context) VALUES(?,NULL,'queued',?,?,?,?,?,NULL,?,?,?,?, 'chat','')''',
            (identity,p['revision'],b.connections.fingerprint(),r['wxid'],r['group_id'],p['mode'],'定时任务已到点，等待提交 Grok',now(),current,current+1800))
        mid=r['message_id'];cutoff=c.execute('SELECT COALESCE(max(id),0)+1 FROM messages').fetchone()[0]
        b.context.attach(c,mid,identity,{'text':r['content'],'sender_id':r['owner'],'group_id':'wechat:'+r['group_id'],
            'timestamp':datetime.fromtimestamp(current,timezone.utc).isoformat()},cutoff=cutoff,conversation_only=r['task_type']=='message')
        # Legacy installations may have no context permission. Keep only the saved task.
        if not c.execute('SELECT context FROM real_bot_jobs WHERE id=?',(identity,)).fetchone()[0]:
            context={'schema':'chat_context_v1','revision':b.context.profile(c)['revision'],'question':r['content'],
                'instructions':'现在执行这次已保存的定时任务，不再另设定时器。','messages':[],'documents':[],
                'coverage':{'kind':'scheduled','available':0,'included':0,'truncated':False,'notice':'本次没有附加群聊记录'}}
            c.execute('UPDATE real_bot_jobs SET context=? WHERE id=?',(json.dumps(context,ensure_ascii=False),identity))
        raw=c.execute('SELECT context FROM real_bot_jobs WHERE id=?',(identity,)).fetchone()[0]
        context=json.loads(raw)
        original=c.execute('SELECT text FROM messages WHERE id=?',(r['message_id'],)).fetchone()
        context['scheduled_task']={'code':r['code'],'kind':r['task_type'],'original_request':original[0] if original else '',
            'content':r['content'],'planned_beijing':datetime.fromtimestamp(r['due'],TZ).isoformat()}
        context['instructions']+=' 若原指令明确要求逐字发送某一句话，仅返回那句话。'
        context['instructions']+=' 这是已经到点的提醒，请直接提醒本群用户，不要再次创建任务或承诺稍后发送。' if r['task_type']=='message' else ' 这是已经到点的任务，立即按 question 执行并返回结果，不再安排时间。'
        c.execute('UPDATE real_bot_jobs SET context=? WHERE id=?',(json.dumps(context,ensure_ascii=False),identity))
        c.execute("UPDATE reminder_runs SET state='queued',job_id=?,detail='已到点，等待提交 Grok' WHERE id=?",(identity,run_id))
        c.execute("UPDATE reminders SET state='running',detail='已到点，等待 Grok 生成；耗时另计' WHERE id=?",(r['id'],))
        log(c,'reminder.bot_queued','run='+run_id+'; job='+identity)

    def tick(self):
        # Each group is dispatched independently; never wait behind another group's socket.
        if not self.wx.lock.acquire(blocking=False):return
        try:
            with self.lock:self._tick()
        finally:self.wx.lock.release()

    def _tick(self):
        current=time.time();p=self.profile();w=self.wx.profile()
        need_housekeep = bool(
            self.db.rows("SELECT 1 FROM reminder_runs WHERE state IN ('queued','running') LIMIT 1")
            or self.db.rows("SELECT 1 FROM reminder_outbox WHERE state='queued' AND expires<? LIMIT 1", (current,))
            or self.db.rows("SELECT 1 FROM reminders WHERE state IN ('pending','queued') AND due<? LIMIT 1", (current-600,))
        )
        if need_housekeep:
            with self.db.tx() as c:
                self._sync_runs(c,current)
                c.execute("UPDATE reminder_outbox SET state='expired',detail='超过发送期限，未补发' WHERE state='queued' AND expires<?",(current,))
                for r in c.execute("SELECT * FROM reminders WHERE state IN ('pending','queued') AND due<?",(current-600,)).fetchall():
                    existing=c.execute("SELECT * FROM reminder_runs WHERE reminder_id=? AND planned=?",(r['id'],r['due'])).fetchone()
                    if existing:self._finish(c,existing,'expired','错过计划时间超过10分钟，本次未补发',current)
                    else:
                        run_id=str(uuid.uuid5(uuid.NAMESPACE_URL,r['id']+':'+format(r['due'],'.6f')))
                        c.execute('INSERT OR IGNORE INTO reminder_runs VALUES(?,?,?,?,?,?,?,?)',(run_id,r['id'],r['due'],None,'expired',None,now(),'错过计划时间超过10分钟，本次未补发'))
                        self._finish(c,{'id':run_id,'reminder_id':r['id'],'planned':r['due']},'expired','错过计划时间超过10分钟，本次未补发',current)
                    c.execute('UPDATE reminders SET missed=missed+1 WHERE id=?',(r['id'],))
        if not p['enabled']:p=dict(p,wxid=w['wxid'],group_id=w['target'])
        if p['wxid']!=w['wxid'] or p['group_id']!=w['target']:
            with self.db.tx() as c:
                for r in c.execute("SELECT id FROM reminders WHERE state IN ('pending','queued','running')").fetchall():self._cancel(c,r['id'])
            return
        groups=self.db.rows('SELECT enabled,allow_reply FROM groups WHERE id=?',('wechat:'+p['group_id'],))
        if not w['receive_enabled'] or not groups or not groups[0]['enabled'] or not groups[0]['allow_reply'] or not self.wx.snapshot()['connected']:return
        with self.db.tx() as c:
            for r in c.execute("SELECT * FROM reminders WHERE state='pending' AND due<=? AND ? ORDER BY due LIMIT 10",(current,p['enabled'])).fetchall():
                core=getattr(self.b,'core_features',None)
                if self.b.profile(c)['mode']!='auto' or (core and not core.bot_ready) or not self.b.connections.snapshot()['return_verified']:
                    c.execute("UPDATE reminders SET detail='已到点，等待 Grok 连接恢复；最多延后10分钟启动' WHERE id=?",(r['id'],));continue
                run_id=str(uuid.uuid5(uuid.NAMESPACE_URL,r['id']+':'+format(r['due'],'.6f')))
                c.execute('INSERT OR IGNORE INTO reminder_runs VALUES(?,?,?,?,?,?,?,?)',(run_id,r['id'],r['due'],None,'queued',None,None,'已到点'))
                if c.execute('SELECT changes()').fetchone()[0]:c.execute('UPDATE reminders SET runs=runs+1 WHERE id=?',(r['id'],))
                self._queue_bot(c,r,run_id,current)
