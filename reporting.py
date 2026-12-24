"""Daily Bot reports and weekly reports derived from completed daily reports."""
import json
import re
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit

from db import now, log
from integrations import Invalid
from service import boolean, integer, string, zone
from wechat import ACCOUNT

DEFAULTS={'mode':'off','daily_enabled':True,'daily_send':True,'weekly_enabled':True,'daily_time':'09:00',
          'weekly_day':1,'weekly_time':'09:15','timezone':'Asia/Shanghai','max_messages':200,
          'daily_prompt':'总结主要话题、重要结论、明确待办和未解决问题；区分事实与建议，不编造责任人或日期。',
          'weekly_prompt':'汇总本周进展、反复出现的问题、已完成事项和下周待办；去掉日报间的重复内容，说明缺失的日期。'}
KINDS=('report_daily','report_weekly')


class RealReports:
    def __init__(self,bridge):
        self.bridge=bridge;self.db=bridge.db
        with self.db.tx() as c:
            c.executescript('''CREATE TABLE IF NOT EXISTS real_report_profile(id INTEGER PRIMARY KEY CHECK(id=1),value TEXT);
                CREATE TABLE IF NOT EXISTS real_report_runs(id TEXT PRIMARY KEY,kind TEXT,period TEXT,wxid TEXT,group_id TEXT,
                    timezone TEXT,starts_at TEXT,ends_at TEXT,source_count INTEGER,included_count INTEGER,
                    omitted_count INTEGER,missing_days TEXT,partial INTEGER,outcome TEXT,created_at TEXT,
                    UNIQUE(kind,period,wxid,group_id,timezone));''')
            c.execute('INSERT OR IGNORE INTO real_report_profile VALUES(1,?)',(json.dumps(dict(DEFAULTS,
                revision='',wxid='',group_id='',fingerprint='',enabled_since=0,cursor=0)),))
            if not getattr(bridge,'receiver_restored',False) and (urlsplit(bridge.connections.profile()['callback_url']).hostname or '').endswith('.trycloudflare.com'):
                self.pause(c,'临时回传需重新验证，真实日报周报已暂停')

    def profile(self,c=None):
        value=c.execute('SELECT value FROM real_report_profile').fetchone()[0] if c else self.db.rows('SELECT value FROM real_report_profile')[0]['value']
        return dict(DEFAULTS,**json.loads(value))

    def save(self,c,p):c.execute('UPDATE real_report_profile SET value=? WHERE id=1',(json.dumps(p,ensure_ascii=False),))

    def snapshot(self):
        p=self.profile()
        history=self.db.rows('''SELECT r.*,j.state,j.response,j.detail FROM real_report_runs r LEFT JOIN real_bot_jobs j ON j.id=r.id
            ORDER BY r.created_at DESC,r.rowid DESC LIMIT 60''')
        for r in history:
            r['state']=r['state'] or r['outcome'];r['missing_days']=json.loads(r['missing_days'])
            images=self.db.rows('SELECT state,detail,external_id FROM wechat_image_drafts WHERE id=?',(r['id'],))
            r['image']=dict(images[0],url='/api/report-image/'+r['id']) if images else None
        return {'config':{k:p[k] for k in (*DEFAULTS,'group_id')},'history':history}

    def pause(self,c,detail='真实 Bot 处理暂停'):
        p=self.profile(c)
        if p['mode']!='off':
            p.update(mode='off',revision=str(uuid.uuid4()));self.save(c,p)
            log(c,'reports.paused',detail)
        c.execute("UPDATE real_bot_jobs SET state='cancelled',detail=? WHERE kind IN ('report_daily','report_weekly') AND state IN ('queued','received')",(detail,))

    def configure(self,d):
        if set(d)!=set(DEFAULTS)|{'confirmed','group_id'} or not boolean(d,'confirmed'):
            raise Invalid('请确认日报周报的群、聊天提交范围和发送方式')
        p={k:string(d,k,20) for k in ('mode','daily_time','weekly_time','timezone')}
        if p['mode'] not in ('off','draft','auto'):raise Invalid('报告方式无效')
        if p['timezone'] not in ('Asia/Shanghai','UTC'):raise Invalid('真实报告目前支持北京时间或 UTC')
        for k in ('daily_time','weekly_time'):
            if not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',p[k]):raise Invalid('执行时间应为 HH:MM')
        for k in ('daily_enabled','daily_send','weekly_enabled'):p[k]=boolean(d,k)
        p['weekly_day']=integer(d,'weekly_day',1,7,1)
        p['max_messages']=integer(d,'max_messages',20,500,200)
        for k in ('daily_prompt','weekly_prompt'):p[k]=string(d,k,1500)
        b=self.bridge
        with b.lock,b.connections.lock,b.wechat.lock:
            w=b.wechat.profile()
            if p['mode']!='off':
                if not b.wechat.snapshot()['connected'] or not w['receive_enabled'] or not w['target'] or d['group_id']!=w['target']:
                    raise Invalid('请先确认在线小号与接收目标群')
                if self.db.settings()['bot_mode']!='grok_routine' or not b.connections.check()['ready'] or not b.connections.snapshot()['return_verified']:
                    raise Invalid('请先验证已有 Cheng Bot 自动回传')
                if p['weekly_enabled'] and not p['daily_enabled']:raise Invalid('周报来自已完成日报，请同时启用日报')
            with self.db.tx() as c:
                old=self.profile(c)
                same_scope=old['mode']!='off' and old['wxid']==w['wxid'] and old['group_id']==w['target']
                p.update(wxid=w['wxid'],group_id=w['target'],fingerprint=b.connections.fingerprint(),revision=str(uuid.uuid4()),
                         enabled_since=old['enabled_since'] if same_scope else int(time.time()),
                         cursor=old.get('cursor',0) if same_scope else c.execute('SELECT COALESCE(max(id),0) FROM messages').fetchone()[0])
                self.save(c,p)
                c.execute("UPDATE real_bot_jobs SET state='cancelled',detail='报告配置改变；旧任务不会继续提交或发送' WHERE kind IN ('report_daily','report_weekly') AND state IN ('queued','received')")
                if p['mode']!='off':c.execute('UPDATE groups SET daily=1 WHERE id=?',('wechat:'+w['target'],))
                log(c,'reports.configured','mode='+p['mode']+'; 日报与周报仅确认群')
        return self.snapshot()

    def valid(self,job):
        p=self.profile();w=self.bridge.wechat.profile()
        return (p['mode']!='off' and p['revision']==job['revision'] and p['wxid']==w['wxid']==job['wxid']
                and p['group_id']==w['target']==job['group_id'] and w['receive_enabled']
                and p['fingerprint']==job['fingerprint']==self.bridge.connections.fingerprint())

    @staticmethod
    def window(kind,p,day):
        try:target=date.fromisoformat(day)
        except (ValueError,TypeError):raise Invalid('报告日期应为 YYYY-MM-DD') from None
        if kind not in KINDS:raise Invalid('报告类型无效')
        start=datetime.combine(target,datetime.min.time(),zone(p['timezone']))
        if kind=='report_weekly':start-=timedelta(days=start.weekday())
        end=start+timedelta(days=1 if kind=='report_daily' else 7)
        return start,end

    @staticmethod
    def due(kind,p,current):
        local=datetime.fromtimestamp(current,zone(p['timezone']))
        h,m=map(int,p['daily_time' if kind=='report_daily' else 'weekly_time'].split(':'))
        due=local.replace(hour=h,minute=m,second=0,microsecond=0)
        if kind=='report_daily':
            if due>local:due-=timedelta(days=1)
            target=due.date()-timedelta(days=1)
        else:
            due-=timedelta(days=local.weekday())
            due+=timedelta(days=p['weekly_day']-1)
            if due>local:due-=timedelta(days=7)
            target=due.date()-timedelta(days=due.weekday()+7)
        return due,target.isoformat()

    def _member_directory(self, group_id):
        adapter = getattr(self.bridge.wechat, 'adapter', None)
        if not adapter or not callable(getattr(adapter, 'group_members', None)):
            return {}
        try:
            return {m['id']: m['mention_name'] for m in adapter.group_members(group_id) if m.get('id') and m.get('mention_name')}
        except Exception:
            return {}

    def build(self,c,kind,p,day):
        start,end=self.window(kind,p,day)
        floor=max(start.timestamp(),p['enabled_since'])
        member_names=self._member_directory(p['group_id'])
        metadata={'kind':kind,'period':start.date().isoformat(),'timezone':p['timezone'],
                  'starts_at':start.astimezone(timezone.utc).isoformat(),'ends_at':end.astimezone(timezone.utc).isoformat(),
                  'source_count':0,'included_count':0,'omitted_count':0,'missing_days':[],
                  'partial':floor>start.timestamp()}
        if kind=='report_daily':
            sql="""FROM messages WHERE account_id=? AND group_id=? AND direction='in' AND origin='user'
                AND is_self=0 AND sender_id!=? AND id>? AND type='text' AND trim(text)!=''
                AND julianday(timestamp)>=julianday(?) AND julianday(timestamp)<julianday(?)"""
            args=(ACCOUNT,'wechat:'+p['group_id'],p['wxid'],p.get('cursor',0),datetime.fromtimestamp(floor,timezone.utc).isoformat(),metadata['ends_at'])
            metadata['source_count']=c.execute('SELECT count(*) '+sql,args).fetchone()[0]
            rows=c.execute('SELECT id,sender_id,text,timestamp '+sql+' ORDER BY timestamp DESC,id DESC LIMIT ?',(*args,p['max_messages'])).fetchall()
            budget=12000;chosen=[]
            for r in rows:
                if budget<=0:break
                text=r['text'][:min(500,budget)];budget-=len(text);chosen.append((r,text))
            aliases={};items=[]
            for r,text in chosen[::-1]:
                member=member_names.get(r['sender_id']) or aliases.setdefault(r['sender_id'],'成员'+str(len(aliases)+1))
                items.append({'member':member,'time':r['timestamp'],'text':text})
            metadata['included_count']=len(items)
            metadata['omitted_count']=metadata['source_count']-len(items)
            metadata['partial']=metadata['partial'] or metadata['omitted_count']>0 or any(len(r['text'])>len(text) for r,text in chosen)
            payload={'requirements':p['daily_prompt'],'messages':items}
        else:
            rows=c.execute('''SELECT r.period,r.partial,j.response FROM real_report_runs r JOIN real_bot_jobs j ON j.id=r.id
                WHERE r.kind='report_daily' AND r.wxid=? AND r.group_id=? AND r.timezone=? AND r.period>=? AND r.period<?
                AND j.response IS NOT NULL AND (j.state IN ('received','draft','delivering','sent')
                    OR EXISTS (SELECT 1 FROM wechat_image_drafts i WHERE i.id=j.id)) ORDER BY r.period''',
                (p['wxid'],p['group_id'],p['timezone'],start.date().isoformat(),end.date().isoformat())).fetchall()
            available={r['period'] for r in rows}
            metadata['missing_days']=[(start.date()+timedelta(days=n)).isoformat() for n in range(7) if (start.date()+timedelta(days=n)).isoformat() not in available]
            metadata['source_count']=metadata['included_count']=len(rows)
            metadata['partial']=bool(metadata['missing_days']) or any(r['partial'] for r in rows)
            payload={'requirements':p['weekly_prompt'],'daily_reports':[{'date':r['period'],'partial':bool(r['partial']),'text':r['response']} for r in rows]}
        counts=c.execute('''SELECT sender_id,count(*) AS n FROM messages WHERE account_id=? AND group_id=?
                AND direction='in' AND origin='user' AND is_self=0 AND sender_id!=? AND id>?
                AND type='text' AND trim(text)!='' AND julianday(timestamp)>=julianday(?)
                AND julianday(timestamp)<julianday(?) GROUP BY sender_id ORDER BY n DESC,sender_id''',
                (ACCOUNT,'wechat:'+p['group_id'],p['wxid'],p.get('cursor',0),
                 datetime.fromtimestamp(floor,timezone.utc).isoformat(),metadata['ends_at'])).fetchall()
        leaderboard=[]
        name_to_id={name:uid for uid,name in member_names.items()}
        for n,r in enumerate(counts[:10]):
            sid=r['sender_id']
            label=member_names.get(sid) or ('成员 '+str(n+1))
            entry={'label':label,'count':r['n']}
            if sid in member_names:
                entry['id']=sid
                name_to_id[label]=sid
            leaderboard.append(entry)
        metadata['statistics']={'messages':sum(r['n'] for r in counts),'members':len(counts),
                'leaderboard':leaderboard,'member_map':name_to_id}
        payload['output_format']={'title':'80字以内标题','summary':'400字以内导语摘要',
                'topics':[{'title':'50字以内话题标题','summary':'250字以内话题精华','participants':['参与该话题的群友昵称，最多6位']}],
                'actions':['140字以内待办或关键结论'],'questions':['140字以内未决问题']}
        payload['output_constraints']='日报和周报均用于生成群聊精华长图。仅返回上述 JSON，topics 1–7 个，每个 topic 的 participants 填写参与该话题的真实群成员昵称（可留空数组），actions/questions 各 0–4 条，全部正文合计不超过 2200 字；不要自行填写统计或头像。'
        payload['coverage']=metadata
        return metadata,json.dumps(payload,ensure_ascii=False)

    def preview(self,d):
        if set(d)!={'kind','date'}:raise Invalid('预览需要报告类型和日期')
        p=self.profile();w=self.bridge.wechat.profile();p.update(wxid=w['wxid'],group_id=w['target'])
        with self.db.connect() as c:meta,body=self.build(c,d['kind'],p,d['date'])
        return {'local_only':True,'coverage':meta,'payload':json.loads(body)}

    def create(self,kind,day,manual=False):
        p=self.profile();start,end=self.window(kind,p,day)
        if p['mode']=='off':raise Invalid('请先配置并启用真实日报周报')
        if end.timestamp()>time.time():raise Invalid('只生成已结束的完整日期或自然周；当前日期可先本地预览')
        if not self.valid(dict(kind=kind,revision=p['revision'],wxid=p['wxid'],group_id=p['group_id'],fingerprint=p['fingerprint'])):
            raise Invalid('账号、群或 Bot 连接已改变，请重新确认报告配置')
        with self.db.tx() as c:
            prior=c.execute('SELECT id,outcome FROM real_report_runs WHERE kind=? AND period=? AND wxid=? AND group_id=? AND timezone=?',
                            (kind,start.date().isoformat(),p['wxid'],p['group_id'],p['timezone'])).fetchone()
            if prior:return {'id':prior['id'],'duplicate':True}
            if kind=='report_weekly' and c.execute('''SELECT 1 FROM real_report_runs r JOIN real_bot_jobs j ON j.id=r.id
                WHERE r.kind='report_daily' AND r.wxid=? AND r.group_id=? AND r.timezone=? AND r.period>=? AND r.period<?
                AND j.state IN ('queued','submitting','waiting','uncertain') AND j.response IS NULL AND j.deadline>? LIMIT 1''',
                (p['wxid'],p['group_id'],p['timezone'],start.date().isoformat(),end.date().isoformat(),time.time())).fetchone():
                raise Invalid('本周仍有日报等待 Bot 回传；周报会在日报结束后再生成')
            group=c.execute('SELECT enabled,daily FROM groups WHERE id=?',('wechat:'+p['group_id'],)).fetchone()
            if not group or not group['enabled'] or not group['daily']:raise Invalid('目标群未启用或未允许日报')
            if c.execute('SELECT count(*) FROM real_bot_jobs WHERE created_epoch>?',(time.time()-3600,)).fetchone()[0]>=20:raise Invalid('已达到真实 Bot 每小时 20 次上限')
            meta,body=self.build(c,kind,p,day);identity=str(uuid.uuid4())
            empty=meta['source_count']==0
            c.execute('INSERT INTO real_report_runs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (identity,kind,meta['period'],p['wxid'],p['group_id'],p['timezone'],meta['starts_at'],meta['ends_at'],
                 meta['source_count'],meta['included_count'],meta['omitted_count'],json.dumps(meta['missing_days']),int(meta['partial']),
                 'empty' if empty else 'queued',now()))
            if not empty:
                c.execute('''INSERT INTO real_bot_jobs(id,message_id,state,revision,fingerprint,wxid,group_id,mode,callback_hash,
                    response,detail,created_at,created_epoch,deadline,kind,context) VALUES(?,NULL,?,?,?,?,?,?,?,NULL,?,?,?,?,?,?)''',
                    (identity,'queued',p['revision'],p['fingerprint'],p['wxid'],p['group_id'],
                     'draft' if kind=='report_daily' and not p['daily_send'] else p['mode'],'',
                     '真实报告已排队；等待已有 Bot 总结',now(),time.time(),time.time()+1800,kind,body))
            log(c,'reports.created','job='+identity+'; kind='+kind+'; empty='+str(empty))
        return {'id':identity,'duplicate':False,'empty':empty}

    def generate(self,d):
        if set(d)!={'kind','date','confirmed'} or not boolean(d,'confirmed'):raise Invalid('调用真实 Bot 生成报告需明确确认')
        b=self.bridge
        with b.lock,b.connections.lock,b.wechat.lock:return self.create(d['kind'],d['date'],manual=True)

    def sample(self,d):
        """Explicit one-shot cloud contract check, always a synthetic image draft."""
        if set(d)!={'confirmed','request_id'} or not boolean(d,'confirmed'):raise Invalid('合成周报测试会调用 Cheng，需明确确认')
        try:identity=str(uuid.UUID(string(d,'request_id',50)))
        except ValueError:raise Invalid('测试请求 ID 无效') from None
        b=self.bridge
        with b.lock,b.connections.lock,b.wechat.lock:
            p=self.profile()
            if p['mode']=='off' or not self.valid(dict(revision=p['revision'],wxid=p['wxid'],group_id=p['group_id'],fingerprint=p['fingerprint'])):
                raise Invalid('请先启用已确认群的报告配置')
            if not b.connections.snapshot()['return_verified']:raise Invalid('请先完成连接回传测试')
            with self.db.tx() as c:
                if c.execute('SELECT id FROM real_report_runs WHERE id=?',(identity,)).fetchone():return {'id':identity,'duplicate':True}
                if c.execute('SELECT id FROM real_bot_jobs WHERE id=?',(identity,)).fetchone():raise Invalid('测试 ID 已用于其他任务')
                if c.execute("SELECT 1 FROM real_report_runs r JOIN real_bot_jobs j ON r.id=j.id WHERE r.outcome='synthetic' AND j.state IN ('queued','submitting','waiting','uncertain','received') LIMIT 1").fetchone():
                    raise Invalid('上一份合成周报尚未结束，请勿重复触发')
                if c.execute('SELECT count(*) FROM real_bot_jobs WHERE created_epoch>?',(time.time()-3600,)).fetchone()[0]>=20:
                    raise Invalid('已达到真实 Bot 每小时 20 次上限')
                coverage={'kind':'report_weekly','period':'合成联调样例','timezone':p['timezone'],
                    'source_count':7,'included_count':7,'omitted_count':0,'missing_days':[],'partial':False,
                    'statistics':{'messages':86,'members':9,'leaderboard':[{'label':'样例成员 '+str(n+1),'count':v}
                        for n,v in enumerate([20,16,12,10,8,6,5,5,4])]}}
                summaries=['确认需求和本周目标。','完成消息收发原型。','补充异常处理与去重。','讨论每日总结结构。','完成图片排版方案。','验证权限和断线恢复。','整理测试结果和下周待办。']
                payload={'synthetic':True,'requirements':'这是合成周报接口联调，不含真实聊天。生成清楚标注为合成样例的周报，涵盖进展、测试和后续计划。只使用这七条合成日报，不读取其他资料。',
                    'coverage':coverage,'daily_reports':[{'date':'合成第 '+str(n+1)+' 天','text':s} for n,s in enumerate(summaries)],
                    'output_format':{'title':'80字以内','summary':'400字以内','topics':[{'title':'50字以内','summary':'250字以内'}],'actions':['140字以内'],'questions':[]},
                    'output_constraints':'严格 JSON，topics 1–6 项，actions/questions 各最多 4 项，正文合计不超过 2200 字。'}
                c.execute('INSERT INTO real_report_runs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (identity,'report_weekly','合成样例 '+identity[:8],p['wxid'],p['group_id'],p['timezone'],now(),now(),7,7,0,'[]',0,'synthetic',now()))
                c.execute('''INSERT INTO real_bot_jobs(id,state,revision,fingerprint,wxid,group_id,mode,callback_hash,
                    detail,created_at,created_epoch,deadline,kind,context) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                    (identity,'queued',p['revision'],p['fingerprint'],p['wxid'],p['group_id'],'draft','',
                     '合成周报测试；真实调用 Bot，仅生成图片草稿',now(),time.time(),time.time()+1800,'report_weekly',json.dumps(payload,ensure_ascii=False)))
                log(c,'reports.sample_queued','job='+identity+'; synthetic=True')
            return {'id':identity,'duplicate':False}

    def admit(self):
        p=self.profile()
        if p['mode']=='off':return
        for kind,key in [('report_daily','daily_enabled'),('report_weekly','weekly_enabled')]:
            if not p[key]:continue
            due,day=self.due(kind,p,time.time())
            if due.timestamp()<p['enabled_since']:continue
            if self.window(kind,p,day)[1].timestamp()<=p['enabled_since']:continue
            try:self.create(kind,day)
            except Invalid:continue

    def render_reply(self,job):
        r=self.db.rows('SELECT * FROM real_report_runs WHERE id=?',(job['id'],))[0]
        title='日报' if job['kind']=='report_daily' else '周报（该日开始的一周）'
        detail=f'来源：{r["included_count"]} '+('条成员文字' if job['kind']=='report_daily' else '份已完成日报')
        if r['partial']:detail+='；范围不完整，缺失或截断情况见平台记录'
        return f'【{title} · {r["period"]}】\n{detail}\n\n'+job['response']
