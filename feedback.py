"""Quiet-period discussion feedback, separately authorized and bounded."""
import json
import re
import time
import uuid
from datetime import datetime, timezone, timedelta
from urllib.parse import urlsplit

from db import log, now
from service import string, integer, boolean
from integrations import Invalid
from wechat import ACCOUNT

DEFAULTS = {'mode':'off','idle_seconds':120,'min_messages':5,'window_minutes':30,
            'max_messages':20,'cooldown_minutes':30,'max_per_hour':2,
            'active_start':'09:00','active_end':'22:00',
            'requirements':'只补充有帮助的建议、尚未解决的问题或明确待办；不重复聊天内容，不为了发言而发言。'}
TZ = timezone(timedelta(hours=8))


class DiscussionFeedback:
    def __init__(self, bridge):
        self.bridge=bridge;self.db=bridge.db
        with self.db.tx() as c:
            c.execute('CREATE TABLE IF NOT EXISTS feedback_profile(id INTEGER PRIMARY KEY CHECK(id=1),value TEXT)')
            c.execute('INSERT OR IGNORE INTO feedback_profile VALUES(1,?)', (json.dumps(dict(DEFAULTS,
                revision='',wxid='',group_id='',fingerprint='',enabled_since=0,cursor=0)),))
            callback=bridge.connections.profile()['callback_url']
            if not getattr(bridge,'receiver_restored',False) and (urlsplit(callback).hostname or '').endswith('.trycloudflare.com'):
                p=self.profile(c)
                if p['mode']!='off':
                    p.update(mode='off',revision=str(uuid.uuid4()));self.save(c,p)
                    log(c,'feedback.paused_after_restart','临时回传需重新验证，适时反馈已暂停')

    def profile(self,c=None):
        if c:return json.loads(c.execute('SELECT value FROM feedback_profile WHERE id=1').fetchone()[0])
        return json.loads(self.db.rows('SELECT value FROM feedback_profile WHERE id=1')[0]['value'])

    def save(self,c,p):
        c.execute('UPDATE feedback_profile SET value=? WHERE id=1',(json.dumps(p,ensure_ascii=False),))

    def snapshot(self):
        p=self.profile()
        return {k:p[k] for k in (*DEFAULTS,'group_id')}

    def configure(self,d):
        if set(d)!=set(DEFAULTS)|{'confirmed','group_id'} or not boolean(d,'confirmed'):
            raise Invalid('请核对群、近期聊天提交范围和反馈方式后明确确认')
        p={k:string(d,k,20) for k in ('mode','active_start','active_end')}
        if p['mode'] not in ('off','draft','auto'):raise Invalid('反馈方式无效')
        for k,lo,hi in [('idle_seconds',60,3600),('min_messages',2,50),('window_minutes',5,120),
                        ('max_messages',2,50),('cooldown_minutes',10,1440),('max_per_hour',1,6)]:
            p[k]=integer(d,k,lo,hi,DEFAULTS[k])
        if p['min_messages']>p['max_messages']:raise Invalid('最低新消息数不能大于每批最大条数')
        for k in ('active_start','active_end'):
            if not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',p[k]):raise Invalid('活动时间格式为 HH:MM（北京时间）')
        if p['active_start']==p['active_end']:raise Invalid('活动开始与结束时间不能相同')
        p['requirements']=string(d,'requirements',1000)
        b=self.bridge
        with b.lock,b.connections.lock,b.wechat.lock:
            w=b.wechat.profile()
            if p['mode']!='off':
                if not b.wechat.snapshot()['connected'] or not w['receive_enabled'] or not w['target'] or d['group_id']!=w['target']:
                    raise Invalid('请先确认在线小号与测试群接收')
                if self.db.settings()['bot_mode']!='grok_routine' or not b.connections.check()['ready'] or not b.connections.profile()['callback_url']:
                    raise Invalid('请先配置已有 Bot 和结果回传入口')
                if not b.connections.snapshot()['return_verified']:
                    raise Invalid('先通过自动回传测试，再启用适时反馈')
                groups=self.db.rows('SELECT enabled,allow_reply FROM groups WHERE id=?',('wechat:'+w['target'],))
                if not groups or not groups[0]['enabled'] or not groups[0]['allow_reply']:raise Invalid('该群尚未启用或未允许回复')
            with self.db.tx() as c:
                cursor=c.execute('SELECT COALESCE(max(id),0) FROM messages').fetchone()[0]
                p.update(group_id=w['target'],wxid=w['wxid'],fingerprint=b.connections.fingerprint(),
                         revision=str(uuid.uuid4()),enabled_since=int(time.time()),cursor=cursor)
                self.save(c,p)
                c.execute("UPDATE real_bot_jobs SET state='cancelled',detail='适时反馈配置改变；旧批次不再提交或发送' WHERE kind='feedback' AND state IN ('queued','received')")
                log(c,'feedback.configured','mode='+p['mode']+'; 仅确认群的新普通文字讨论')
        return self.snapshot()

    def pause(self,c):
        p=self.profile(c);p.update(mode='off',revision=str(uuid.uuid4()));self.save(c,p)
        c.execute("UPDATE real_bot_jobs SET state='cancelled',detail='真实 Bot 处理暂停' WHERE kind='feedback' AND state IN ('queued','received')")

    def valid(self,job):
        p=self.profile();w=self.bridge.wechat.profile()
        return (p['mode']!='off' and p['revision']==job['revision'] and p['wxid']==w['wxid']==job['wxid']
                and p['group_id']==w['target']==job['group_id'] and w['receive_enabled']
                and p['fingerprint']==job['fingerprint']==self.bridge.connections.fingerprint())

    @staticmethod
    def active(p,current):
        t=datetime.fromtimestamp(current,TZ).strftime('%H:%M');start,end=p['active_start'],p['active_end']
        return start<=t<end if start<end else t>=start or t<end

    def candidates(self,c,p,current):
        floor=datetime.fromtimestamp(max(p['enabled_since'],current-p['window_minutes']*60),timezone.utc).isoformat()
        return c.execute("""SELECT id,sender_id,text,timestamp,received_at FROM messages WHERE account_id=? AND group_id=?
            AND id>? AND julianday(timestamp)>=julianday(?) AND direction='in' AND type='text'
            AND is_self=0 AND origin='user' AND sender_id!=? AND mentioned=0 AND trim(text)!=''
            ORDER BY id DESC LIMIT ?""",(ACCOUNT,'wechat:'+p['group_id'],p['cursor'],floor,p['wxid'],p['max_messages'])).fetchall()[::-1]

    @staticmethod
    def context(rows,requirements):
        aliases={};items=[];budget=12000
        for row in rows:
            alias=aliases.setdefault(row['sender_id'],'成员'+str(len(aliases)+1))
            text=row['text'][:min(1000,budget)]
            if not text:break
            budget-=len(text)
            items.append({'member':alias,'time':row['timestamp'],'text':text})
        return json.dumps({'requirements':requirements,'messages':items},ensure_ascii=False)

    def preview(self):
        p=self.profile();p['group_id']=self.bridge.wechat.profile()['target']
        with self.db.connect() as c:rows=self.candidates(c,p,time.time())
        return {'local_only':True,'count':len(rows),'context':json.loads(self.context(rows,p['requirements']))}

    def admit(self):
        p=self.profile();current=time.time();w=self.bridge.wechat.profile()
        if (p['mode']=='off' or not self.active(p,current) or p['wxid']!=w['wxid'] or p['group_id']!=w['target']
                or not w['receive_enabled'] or p['fingerprint']!=self.bridge.connections.fingerprint()
                or not self.bridge.wechat.snapshot()['connected']):return
        with self.db.tx() as c:
            group=c.execute('SELECT enabled,allow_reply FROM groups WHERE id=?',('wechat:'+p['group_id'],)).fetchone()
            if not group or not group['enabled'] or not group['allow_reply']:return
            if c.execute("SELECT 1 FROM real_bot_jobs WHERE group_id=? AND state IN ('queued','submitting','waiting','received','delivering','uncertain')",(p['group_id'],)).fetchone():return
            jobs=c.execute('SELECT kind,created_epoch FROM real_bot_jobs WHERE created_epoch>?',(current-86400,)).fetchall()
            own=[r['created_epoch'] for r in jobs if r['kind']=='feedback']
            if own and current-max(own)<p['cooldown_minutes']*60:return
            if sum(t>current-3600 for t in own)>=p['max_per_hour'] or sum(r['created_epoch']>current-3600 for r in jobs)>=20:return
            rows=self.candidates(c,p,current)
            if len(rows)<p['min_messages']:return
            last=c.execute('SELECT max(received_at) FROM messages WHERE group_id=?',('wechat:'+p['group_id'],)).fetchone()[0]
            if last and current-datetime.fromisoformat(last).timestamp()<p['idle_seconds']:return
            identity=str(uuid.uuid4())
            c.execute('''INSERT INTO real_bot_jobs(id,message_id,state,revision,fingerprint,wxid,group_id,mode,
                callback_hash,response,detail,created_at,created_epoch,deadline,kind,context) VALUES(?,NULL,?,?,?,?,?,?,?,NULL,?,?,?,?,?,?)''',
                (identity,'queued',p['revision'],p['fingerprint'],p['wxid'],p['group_id'],p['mode'],'',
                 '讨论已安静，等待 Bot 判断是否需要反馈',now(),current,current+600,'feedback',self.context(rows,p['requirements'])))
            p['cursor']=rows[-1]['id'];self.save(c,p)
            log(c,'feedback.queued','job='+identity+'; messages='+str(len(rows)))

    @staticmethod
    def parse_result(body):
        try:
            def unique(pairs):
                d={}
                for k,v in pairs:
                    if k in d:raise ValueError()
                    d[k]=v
                return d
            d=json.loads(body,object_pairs_hook=unique)
            if not isinstance(d,dict) or set(d)!={'decision','text'} or d['decision'] not in ('reply','skip') or not isinstance(d['text'],str):raise ValueError()
            d['text']=d['text'].strip()
            if (d['decision']=='skip' and d['text']) or (d['decision']=='reply' and not 0<len(d['text'])<=1000):raise ValueError()
            return d
        except (ValueError,TypeError):raise Invalid('适时反馈需在 text 中返回 decision=reply/skip 与 text 的 JSON；格式错误不会发送') from None
