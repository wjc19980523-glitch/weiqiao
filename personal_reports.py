"""Owner-selected daily group reports, delivered to one explicitly bound contact."""
import hashlib
import json
import re
import time
import uuid
from contextlib import ExitStack
from datetime import datetime,timedelta
from pathlib import Path

from db import now,log
from integrations import Invalid
from service import boolean,string
from schedule_parser import TZ
from report_image import collect_avatars,render_image,report_content

KIND='report_private_daily'
DEFAULT={'enabled':False,'recipient':None,'groups':[],'daily_time':'09:00','wxid':'','revision':'','enabled_since':0}
ACTIVE=('waiting_source','queued','waiting','received','image_ready')


class PersonalReports:
    def __init__(self,bridge):
        self.b=bridge;self.db=bridge.db;self.policy_db=self.db;self.workspace_id='primary'
        with self.db.tx() as c:
            c.execute('CREATE TABLE IF NOT EXISTS personal_report_config(id INTEGER PRIMARY KEY CHECK(id=1),value TEXT)')
            c.execute('INSERT OR IGNORE INTO personal_report_config VALUES(1,?)',(json.dumps(DEFAULT),))
            c.execute('''CREATE TABLE IF NOT EXISTS personal_report_runs(id TEXT PRIMARY KEY,period TEXT,wxid TEXT,
                group_id TEXT,group_name TEXT,recipient_id TEXT,recipient_name TEXT,revision TEXT,planned REAL,
                state TEXT,detail TEXT,source_job TEXT,image TEXT,created_at TEXT,finished_at TEXT,deadline REAL,
                UNIQUE(period,wxid,group_id))''')
            for row in c.execute("SELECT id FROM personal_report_runs WHERE state IN ('uploading','submitting')").fetchall():
                self._state(c,row['id'],'uncertain','图片提交期间重启；不自动重发')

    def policy(self):return dict(DEFAULT,**json.loads(self.policy_db.rows('SELECT value FROM personal_report_config')[0]['value']))

    def selected(self,p):
        w=self.b.wechat.profile()
        return p['enabled'] and w['wxid']==p['wxid'] and any(g['workspace_id']==self.workspace_id and g['group_id']==w['target'] for g in p['groups'])

    def authorized(self,row):
        p=self.policy();w=self.b.wechat.profile()
        group=self.db.rows('SELECT enabled FROM groups WHERE id=?',('wechat:'+row['group_id'],))
        return (self.selected(p) and row['revision']==p['revision'] and p['recipient'] and row['recipient_id']==p['recipient']['id']
            and w['wxid']==row['wxid'] and w['target']==row['group_id'] and w['receive_enabled'] and group and group[0]['enabled'])

    def valid(self,job):
        rows=self.db.rows('SELECT * FROM personal_report_runs WHERE id=?',(job['id'],))
        return bool(rows and self.authorized(rows[0]) and rows[0]['state'] not in ('cancelled','expired','failed','uncertain')
            and job['fingerprint']==self.b.connections.fingerprint())

    def _state(self,c,identity,state,detail):
        finished=now() if state in ('sent','cancelled','expired','failed','uncertain','empty') else None
        c.execute('UPDATE personal_report_runs SET state=?,detail=?,finished_at=? WHERE id=?',(state,detail,finished,identity))
        c.execute('UPDATE real_bot_jobs SET state=?,detail=? WHERE id=?',(state,detail,identity))
        log(c,'personal_report.state','job='+identity+'; state='+state)

    def _job(self,c,row,context,response=None):
        c.execute('''INSERT INTO real_bot_jobs(id,message_id,state,revision,fingerprint,wxid,group_id,mode,
            callback_hash,response,detail,created_at,created_epoch,deadline,kind,context)
            VALUES(?,NULL,?,?,?,?,?,'auto','',?,?,?,?,?,?,?)''',
            (row['id'],'received' if response else 'queued',row['revision'],self.b.connections.fingerprint(),
             row['wxid'],row['group_id'],response,'复用已生成日报' if response else '私发日报：等待 Grok 总结',now(),time.time(),time.time()+1800,KIND,context))
        self._state(c,row['id'],'received' if response else 'queued','已有日报已就绪，等待生成私发图片' if response else '已到点，等待 Grok 生成日报')

    def admit(self):
        p=self.policy()
        if not self.selected(p):return
        local=datetime.fromtimestamp(time.time(),TZ);hour,minute=map(int,p['daily_time'].split(':'))
        planned=local.replace(hour=hour,minute=minute,second=0,microsecond=0).timestamp()
        if time.time()<planned or planned<p['enabled_since']:return
        w=self.b.wechat.profile();period=(local.date()-timedelta(days=1)).isoformat()
        if self.db.rows('SELECT id FROM personal_report_runs WHERE period=? AND wxid=? AND group_id=?',(period,w['wxid'],w['target'])):return
        if time.time()-planned<=21600:
            if not self.b.wechat.snapshot()['connected'] or not w['receive_enabled'] or not self.b.connections.snapshot()['return_verified']:return
            if hasattr(self.b,'core_features') and not self.b.core_features.bot_ready:return
        identity=str(uuid.uuid4());recipient=p['recipient']
        with self.db.tx() as c:
            group=c.execute('SELECT enabled FROM groups WHERE id=?',('wechat:'+w['target'],)).fetchone()
            if not group or not group['enabled']:return
            source=c.execute('''SELECT r.id,j.state,j.response,j.context FROM real_report_runs r JOIN real_bot_jobs j ON j.id=r.id
                WHERE r.kind='report_daily' AND r.period=? AND r.wxid=? AND r.group_id=? AND r.timezone='Asia/Shanghai'
                AND r.outcome<>'synthetic' ORDER BY r.created_at DESC LIMIT 1''',(period,w['wxid'],w['target'])).fetchone()
            c.execute('INSERT OR IGNORE INTO personal_report_runs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (identity,period,w['wxid'],w['target'],w['expected_group'],recipient['id'],recipient['name'],p['revision'],planned,
                 'waiting_source','等待日报来源',source['id'] if source else '', '{}',now(),None,time.time()+3600))
            row=c.execute('SELECT * FROM personal_report_runs WHERE id=?',(identity,)).fetchone()
            if not row:return
            if time.time()-planned>21600:self._state(c,identity,'expired','已错过私发时间超过6小时；当天不补发');return
            if source:
                if source['response']:self._job(c,row,source['context'],source['response'])
                elif source['state'] in ('failed','expired','cancelled'):self._state(c,identity,'failed','当天日报生成失败；未再次调用 Grok')
                return
            scope=dict(self.b.reports.profile(c),wxid=w['wxid'],group_id=w['target'],timezone='Asia/Shanghai',enabled_since=0,cursor=0)
            meta,body=self.b.reports.build(c,'report_daily',scope,period)
            if not meta['source_count']:self._state(c,identity,'empty','前一天没有已保存的群聊文字；未调用 Grok 或发送');return
            self._job(c,row,body)

    def prepare(self,job):
        row=self.db.rows('SELECT * FROM personal_report_runs WHERE id=?',(job['id'],))[0]
        if row['state']=='image_ready' or json.loads(row['image']):return
        try:
            meta=json.loads(job['context'])['coverage'];content=report_content(job['response'],'report_daily')
            coverage=f'本群已存文字：摘要纳入 {meta["included_count"]}/{meta["source_count"]} 条。'
            if meta.get('partial'):coverage+='内容范围不完整。'
            stats=meta.get('statistics')
            avatars,bot_name,bot_avatar=collect_avatars(self.b,row['group_id'],content,stats)
            info=render_image(self.b.data_dir,job['id'],content,stats,row['period'],coverage,
                kind='report_daily',group_name=row['group_name'],avatars=avatars,bot_name=bot_name,bot_avatar=bot_avatar)
            with self.db.tx() as c:
                c.execute('UPDATE personal_report_runs SET image=? WHERE id=?',(json.dumps(info),row['id']))
                self._state(c,row['id'],'image_ready','日报图片已生成，等待私发给所选联系人')
        except Exception:
            with self.db.tx() as c:self._state(c,row['id'],'failed','日报图片生成失败；未发送')

    def content(self,identity):
        if not re.fullmatch(r'[a-f0-9-]{36}',identity):raise Invalid('日报图片编号无效')
        rows=self.db.rows('SELECT image FROM personal_report_runs WHERE id=?',(identity,))
        if not rows:raise Invalid('私发日报不存在')
        image=json.loads(rows[0]['image'])
        if image.get('name')!=identity+'.jpg':raise Invalid('图片尚未生成')
        path=Path(self.b.data_dir)/'report-images'/image['name']
        try:
            if path.stat().st_size>10*1024*1024:raise ValueError()
            data=path.read_bytes()
            if not data.startswith(b'\xff\xd8') or hashlib.sha256(data).hexdigest()!=image['sha256']:raise ValueError()
        except (OSError,KeyError,ValueError):raise Invalid('图片内容缺失或发生变化，未发送') from None
        return data

    def finish(self,row,receipt):
        from agent_wechat import AgentWeChatAdapter
        image=json.loads(row['image'])
        AgentWeChatAdapter.validate_image_job(receipt,image['source_id'],row['recipient_id'],image['native_job'])
        if receipt['state']=='accepted':
            image['external_id']=receipt['serverMessageId']
            with self.db.tx() as c:
                c.execute('UPDATE personal_report_runs SET image=? WHERE id=?',(json.dumps(image),row['id']))
                self._state(c,row['id'],'sent','微信已接受发给所选联系人的日报图片；不代表已阅读')
        elif receipt['state'] in ('failed','unsupported','cancelled','expired','needs_review'):
            with self.db.tx() as c:self._state(c,row['id'],'uncertain' if receipt['state']=='needs_review' else 'failed','私发未取得成功回执；不自动重发')

    def tick(self):
        for row in self.db.rows("SELECT * FROM personal_report_runs WHERE state IN ('waiting_source','queued','waiting','received','image_ready','image_sending') ORDER BY planned LIMIT 20"):
            if row['state']=='image_sending':
                image=json.loads(row['image'])
                try:self.finish(row,self.b.wechat.adapter.image_job(image['native_job'],image['source_id'],row['recipient_id']))
                except Exception:pass
                if time.time()>row['deadline']:
                    with self.db.tx() as c:
                        current=c.execute('SELECT state FROM personal_report_runs WHERE id=?',(row['id'],)).fetchone()[0]
                        if current=='image_sending':self._state(c,row['id'],'uncertain','私发回执等待超时；不自动重发')
                continue
            if not self.authorized(row):
                with self.db.tx() as c:self._state(c,row['id'],'cancelled','私发设置或来源群已改变；旧任务不发送')
                continue
            if time.time()>row['deadline']:
                with self.db.tx() as c:self._state(c,row['id'],'expired','本次私发任务已超时；未补发')
                continue
            if row['state']=='waiting_source':
                source=self.db.rows('SELECT state,response,context FROM real_bot_jobs WHERE id=?',(row['source_job'],))
                if source:
                    with self.db.tx() as c:
                        if source[0]['response']:self._job(c,row,source[0]['context'],source[0]['response'])
                        elif source[0]['state'] in ('failed','expired','cancelled'):self._state(c,row['id'],'failed','来源日报未生成成功；未重复调用 Grok')
                continue
            if row['state']!='image_ready':
                jobs=self.db.rows('SELECT state,detail FROM real_bot_jobs WHERE id=?',(row['id'],))
                if jobs:
                    state=jobs[0]['state']
                    if state in ('failed','expired','cancelled'):
                        with self.db.tx() as c:self._state(c,row['id'],state,jobs[0]['detail'])
                    else:
                        with self.db.tx() as c:c.execute('UPDATE personal_report_runs SET detail=? WHERE id=?',(jobs[0]['detail'],row['id']))
                continue
            if not self.b.wechat.snapshot()['connected']:continue
            image=json.loads(row['image'])
            try:
                data=self.content(row['id'])
                # Verify the selected identity before uploading any image.
                if self.b.wechat.adapter.contact(row['recipient_id'])['id']!=row['recipient_id']:raise Invalid('联系人身份不匹配')
                with self.db.tx() as c:self._state(c,row['id'],'uploading','正在上传私发日报图片')
                image['source_id']=self.b.wechat.adapter.upload_image(data)
                with self.db.tx() as c:
                    c.execute('UPDATE personal_report_runs SET image=? WHERE id=?',(json.dumps(image),row['id']))
                    self._state(c,row['id'],'submitting','正在提交给已绑定联系人，最多一次')
                receipt=self.b.wechat.adapter.start_contact_image(row['wxid'],row['recipient_id'],image['source_id'],'personal-'+row['id'])
                image['native_job']=receipt['id']
                with self.db.tx() as c:
                    c.execute('UPDATE personal_report_runs SET image=? WHERE id=?',(json.dumps(image),row['id']))
                    self._state(c,row['id'],'image_sending','已提交微信，等待私发回执')
                self.finish(dict(row,image=json.dumps(image)),receipt)
            except Exception:
                with self.db.tx() as c:self._state(c,row['id'],'uncertain','未取得确定的私发回执；不会重新发送')


class PersonalReportSettings:
    def __init__(self,server):self.server=server

    def views(self):return tuple((identity,view) for identity,view in (('primary',self.server),*self.server.workspaces.items())
                                 if view.wechat.profile().get('target_kind')!='direct')

    def snapshot(self):
        p=self.server.bridge.personal.policy();history=[];groups=[]
        for identity,view in self.views():
            w=view.wechat.profile()
            if w['wxid']!=self.server.wechat.profile()['wxid'] or not w['target']:continue
            groups.append({'workspace_id':identity,'group_id':w['target'],'name':w['expected_group'],'receiving':w['receive_enabled']})
            for row in view.store.rows('SELECT id,period,group_name,recipient_name,state,detail,planned,created_at,finished_at,image FROM personal_report_runs ORDER BY planned DESC LIMIT 30'):
                row['workspace_id']=identity;row['image_ready']=bool(json.loads(row.pop('image')).get('sha256'));history.append(row)
        history.sort(key=lambda r:r['planned'],reverse=True)
        return {'config':{k:p[k] for k in ('enabled','recipient','groups','daily_time')},'groups':groups,'history':history[:60],'timezone':'Asia/Shanghai'}

    def contacts(self,query):
        w=self.server.wechat
        if w.adapter_kind!='agent-wechat' or not w.snapshot()['connected']:raise Invalid('请先连接微信小号')
        result=w.adapter.contacts(query)
        result['items']=[r for r in result['items'] if r['id']!=w.profile()['wxid']]
        return result

    def configure(self,d):
        if set(d)!={'enabled','recipient_id','workspace_ids','daily_time','confirmed'} or not boolean(d,'confirmed'):raise Invalid('请核对私发收件人、来源群和时间')
        enabled=boolean(d,'enabled');clock=string(d,'daily_time',5)
        if not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',clock):raise Invalid('发送时间须为 HH:MM，北京时间')
        ids=d['workspace_ids']
        if not isinstance(ids,list) or any(not isinstance(x,str) for x in ids) or len(set(ids))!=len(ids) or len(ids)>100:raise Invalid('来源群列表无效')
        views=dict(self.views())
        if any(x not in views for x in ids):raise Invalid('来源群尚未接入或工作区未恢复')
        recipient=None
        if enabled:
            if not ids:raise Invalid('请至少选择一个来源群')
            if not self.server.wechat.snapshot()['connected']:raise Invalid('请先连接微信')
            recipient=self.server.wechat.adapter.contact(string(d,'recipient_id',150))
            if recipient['id']==self.server.wechat.profile()['wxid']:raise Invalid('请选择另一个微信账号作为收件人')
        elif d['recipient_id']:
            old=self.server.bridge.personal.policy()['recipient']
            if old and old['id']==d['recipient_id']:recipient=old
        with ExitStack() as stack:
            for view in views.values():stack.enter_context(view.bridge.lock)
            stack.enter_context(self.server.connections.lock)
            for view in views.values():stack.enter_context(view.wechat.lock)
            wxid=self.server.wechat.profile()['wxid'];groups=[]
            for identity in sorted(ids):
                w=views[identity].wechat.profile()
                if w['wxid']!=wxid or not w['target'] or enabled and not w['receive_enabled']:raise Invalid('所选群未在当前小号接收，请先恢复连接')
                groups.append({'workspace_id':identity,'group_id':w['target'],'name':w['expected_group']})
            old=self.server.bridge.personal.policy()
            p=dict(enabled=enabled,recipient=recipient,groups=groups,daily_time=clock,wxid=wxid)
            if all(old.get(k)==v for k,v in p.items()):return self.snapshot()
            p.update(revision=str(uuid.uuid4()),enabled_since=time.time())
            with self.server.store.tx() as c:
                c.execute('UPDATE personal_report_config SET value=?',(json.dumps(p,ensure_ascii=False),))
                log(c,'personal_report.configured','enabled='+str(enabled)+'; groups='+str(len(groups)))
            for view in views.values():
                with view.store.tx() as c:
                    for row in c.execute("SELECT id FROM personal_report_runs WHERE state IN ('waiting_source','queued','waiting','received','image_ready')").fetchall():
                        view.bridge.personal._state(c,row['id'],'cancelled','私发设置已更新；旧任务不发送')
        return self.snapshot()

    def content(self,identity):
        for _,view in self.views():
            if view.store.rows('SELECT 1 FROM personal_report_runs WHERE id=?',(identity,)):return view.bridge.personal.content(identity)
        raise Invalid('私发日报不存在')
