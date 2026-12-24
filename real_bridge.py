"""Durable, explicitly enabled selected-group -> existing Bot -> WeChat bridge."""
import hashlib
import hmac
import json
from pathlib import Path
import secrets
import threading
import time
import uuid
from datetime import datetime
from urllib.parse import urlsplit, urlunsplit

from db import log, now
from callback_auth import bearer_token, result_contract, new_callback_token
from integrations import Invalid, BotHTTPError, call_bot
from local_credentials import bot_token
from service import boolean, string
from wechat import ACCOUNT
from chat_delivery import ChatDelivery,MAX_REPLY
from private_todos import KIND as PRIVATE_TODOS


class RealBotBridge:
    def __init__(self, store, connections, wechat, *, receiver_restored=False, async_submit=False):
        self.db, self.connections, self.wechat = store, connections, wechat
        self.receiver_restored = receiver_restored
        self.private_todos = None
        self.data_dir = Path(store.path).parent
        self.lock = threading.RLock()
        from concurrent.futures import ThreadPoolExecutor
        self.submit_pool=ThreadPoolExecutor(max_workers=4,thread_name_prefix='cheng-submit') if async_submit else None
        self.submissions=[]
        with store.tx() as c:
            c.executescript('''
                CREATE TABLE IF NOT EXISTS real_bridge_profile(id INTEGER PRIMARY KEY CHECK(id=1),value TEXT);
                CREATE TABLE IF NOT EXISTS real_bot_jobs(id TEXT PRIMARY KEY,message_id INTEGER UNIQUE,
                    state TEXT,revision TEXT,fingerprint TEXT,wxid TEXT,group_id TEXT,mode TEXT,
                    callback_hash TEXT,response TEXT,detail TEXT,created_at TEXT,created_epoch REAL,deadline REAL);
            ''')
            columns={r['name'] for r in c.execute('PRAGMA table_info(real_bot_jobs)')}
            if 'kind' not in columns:c.execute("ALTER TABLE real_bot_jobs ADD COLUMN kind TEXT NOT NULL DEFAULT 'chat'")
            if 'context' not in columns:c.execute("ALTER TABLE real_bot_jobs ADD COLUMN context TEXT NOT NULL DEFAULT ''")
            if 'next_prepare' not in columns:c.execute("ALTER TABLE real_bot_jobs ADD COLUMN next_prepare REAL NOT NULL DEFAULT 0")
            c.execute('INSERT OR IGNORE INTO real_bridge_profile VALUES(1,?)',
                      (json.dumps({'mode':'off','revision':'','wxid':'','group_id':'','enabled_since':0}),))
            c.execute('CREATE TABLE IF NOT EXISTS chat_capability_tests(id TEXT PRIMARY KEY,question TEXT,created_at TEXT)')
            c.execute('CREATE INDEX IF NOT EXISTS logs_job_events ON logs(detail,event)')
            # Quick Tunnel ownership is process-local; a restarted console must
            # not trigger paid Bot runs against an expired temporary receiver.
            callback=c.execute('SELECT callback_url FROM connection_profile WHERE id=1').fetchone()[0]
            current=json.loads(c.execute('SELECT value FROM real_bridge_profile WHERE id=1').fetchone()[0])
            if not self.receiver_restored and (urlsplit(callback).hostname or '').endswith('.trycloudflare.com') and current['mode']!='off':
                current.update(mode='off',revision=str(uuid.uuid4()))
                c.execute('UPDATE real_bridge_profile SET value=? WHERE id=1',(json.dumps(current),))
                log(c,'bridge.paused_after_restart','临时回传需重新验证，真实 Bot 处理已暂停')
            c.execute("UPDATE real_bot_jobs SET state='uncertain',detail='提交期间平台重启；没有自动重试' WHERE state='submitting'")
            c.execute("UPDATE real_bot_jobs SET state='uncertain',detail='发送期间平台重启；请核对微信发送回执，不自动重发' WHERE state='delivering'")
        from feedback import DiscussionFeedback
        self.feedback=DiscussionFeedback(self)
        from reporting import RealReports
        self.reports=RealReports(self)
        from report_delivery import ReportImages
        self.images=ReportImages(self)
        from reminders import Reminders
        self.reminders=Reminders(self)
        from chat_context import ChatContext
        self.context=ChatContext(self)
        self.chat_delivery=ChatDelivery(self)
        from chat_media import ChatMedia
        self.media=ChatMedia(self)
        from personal_reports import PersonalReports
        self.personal=PersonalReports(self)
        from bot_preferences import BotPreferences
        self.preferences=BotPreferences(self)
        from grok_scheduler import GrokScheduler
        self.scheduler=GrokScheduler(self)
        from grok_tools import GrokTools
        self.tools=GrokTools(self)
        from grok_input import GrokInput
        self.inputs=GrokInput(self)
        from group_welcome import GroupWelcome
        self.welcome=GroupWelcome(self)
        from external_relay import ExternalRelay
        self.relay=ExternalRelay(self)
        from share_review import ShareReview
        self.shares=ShareReview(self)

    def profile(self, c=None):
        if c:
            return json.loads(c.execute('SELECT value FROM real_bridge_profile WHERE id=1').fetchone()[0])
        return json.loads(self.db.rows('SELECT value FROM real_bridge_profile WHERE id=1')[0]['value'])

    def snapshot(self):
        from bridge_timing import timing_history
        profile = self.profile()
        return {'mode':profile['mode'],'group_id':profile['group_id'],
                'core':self.core_features.snapshot() if hasattr(self,'core_features') else None,
                'feedback':self.feedback.snapshot(),
                'reports':self.reports.snapshot(),
                'reminders':self.reminders.snapshot(),
                'context':self.context.snapshot(),
                'preferences':self.preferences.snapshot(),
                'tool_activity':self.tools.snapshot(),
                'input_delivery':self.inputs.snapshot(),
                'media':self.media.snapshot(),
                'welcome':self.welcome.snapshot(),
                'relay':self.relay.snapshot(),
                'shares':self.shares.snapshot(),
                'timings':timing_history(self.db),
                'capability_tests':self.db.rows('SELECT t.id,t.question,j.state,j.response,j.detail,t.created_at FROM chat_capability_tests t JOIN real_bot_jobs j ON t.id=j.id ORDER BY t.created_at DESC,t.rowid DESC LIMIT 5'),
                'history':self.db.rows('SELECT id,state,detail,created_at,kind FROM real_bot_jobs ORDER BY created_epoch DESC LIMIT 30')}

    def capability_test(self,d):
        if set(d)!={'confirmed','request_id','text'} or not boolean(d,'confirmed'):raise Invalid('请确认使用已有 Cheng 运行测试；结果只生成草稿')
        try:request_id=str(uuid.UUID(d['request_id']))
        except (ValueError,TypeError,AttributeError):raise Invalid('测试请求编号无效') from None
        question=string(d,'text',8000).strip()
        if not question:raise Invalid('请输入给 Cheng 的任务')
        identity=str(uuid.uuid5(uuid.NAMESPACE_URL,'cheng-capability:'+request_id))
        with self.lock,self.connections.lock,self.wechat.lock:
            p=self.profile();w=self.wechat.profile()
            if p['mode']=='off' or not self.wechat.snapshot()['connected'] or not self.connections.snapshot()['return_verified']:raise Invalid('请先完成现有 Bot 和微信连接')
            from chat_context import INSTRUCTIONS
            context={'schema':'chat_context_v1','revision':self.context.profile()['revision'],'question':question,
                'messages':[],'documents':[],'document_id':None,'local_error':'','instructions':INSTRUCTIONS,
                'coverage':{'kind':'recent','start':now(),'end':now(),'timezone':'Asia/Shanghai','available':0,'included':0,'truncated':False,'notice':'平台能力验证，不含真实聊天，不发送微信。'}}
            with self.db.tx() as c:
                existing=c.execute('SELECT question FROM chat_capability_tests WHERE id=?',(identity,)).fetchone()
                if existing:
                    if existing['question']!=question:raise Invalid('相同测试编号的内容冲突')
                    return {'id':identity,'duplicate':True}
                c.execute('INSERT INTO chat_capability_tests VALUES(?,?,?)',(identity,question,now()))
                c.execute('INSERT INTO real_bot_jobs(id,message_id,state,revision,fingerprint,wxid,group_id,mode,callback_hash,response,detail,created_at,created_epoch,deadline,kind,context) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (identity,None,'queued',p['revision'],self.connections.fingerprint(),w['wxid'],w['target'],'draft','',None,'平台能力测试；不含群聊，只生成草稿',now(),time.time(),time.time()+1800,'chat',json.dumps(context,ensure_ascii=False)))
                log(c,'bridge.capability_test','job='+identity)
        return {'id':identity,'duplicate':False}

    def configure(self, d):
        if set(d) != {'mode','group_id','confirmed'} or not boolean(d,'confirmed'):
            raise Invalid('必须确认目标群和真实 Bot 回复方式')
        mode = string(d,'mode',20)
        if mode not in ('off','draft','auto'):
            raise Invalid('回复方式无效')
        with self.lock, self.connections.lock, self.wechat.lock:
            p = self.wechat.profile()
            if mode != 'off':
                if not self.wechat.snapshot()['connected'] or not p['receive_enabled'] or not p['target'] or d['group_id'] != p['target']:
                    raise Invalid('请先在微信账号页确认在线小号与测试群接收')
                if self.db.settings()['bot_mode'] != 'grok_routine' or not self.connections.check()['ready']:
                    raise Invalid('请先配置已有 Grok Bot Routine')
                if not self.connections.profile()['callback_url']:
                    raise Invalid('请先配置结果回传入口')
                if mode == 'auto' and not self.connections.snapshot()['return_verified']:
                    raise Invalid('先完成结果自动回传测试，再开启群内自动回复')
            config={'mode':mode,'revision':str(uuid.uuid4()),'wxid':p['wxid'],
                    'group_id':p['target'],'enabled_since':int(time.time()),
                    'fingerprint':self.connections.fingerprint()}
            with self.db.tx() as c:
                c.execute('UPDATE real_bridge_profile SET value=? WHERE id=1',(json.dumps(config),))
                c.execute("UPDATE real_bot_jobs SET state='cancelled',detail='回复配置改变，旧任务不再提交或发送' WHERE kind='chat' AND state IN ('queued','received')")
                if mode=='off':
                    self.feedback.pause(c)
                    self.reports.pause(c)
                    self.shares.pause(c)
                if mode != 'off':
                    gid='wechat:'+p['target']
                    c.execute('UPDATE groups SET allow_reply=1 WHERE id=?',(gid,))
                    if not c.execute('SELECT id FROM rules WHERE group_id=?',(gid,)).fetchone():
                        c.execute('INSERT INTO rules(name,group_id,enabled,mention_only,keyword,cooldown,last_trigger) VALUES(?,?,1,1,\'\',60,0)',('测试群 @ 小号回复',gid))
                log(c,'bridge.configured','mode='+mode+'; 已确认群的 @ 请求；按群规则处理')
        return self.snapshot()

    def enqueue(self, c, mid, corr, msg, group):
        """Called only inside the trusted real-message ingest transaction."""
        p=self.profile(c)
        core=getattr(self,'core_features',None)
        if core and not core.bot_ready:
            return 'bot_connection_pending'
        if p['mode']=='off':
            return 'real_receive_only'
        if datetime.fromisoformat(msg['timestamp']).timestamp() < p['enabled_since']:
            return 'real_receive_only'
        if (msg['group_id']!='wechat:'+p['group_id'] or msg['sender_id']==p['wxid']
                or msg['is_self'] or msg['origin']=='bot'):
            return 'self_or_loop'
        if not group['enabled'] or not group['allow_reply']:
            return 'group_reply_disabled'
        direct=self.wechat.profile(c).get('target_kind')=='direct'
        if direct and msg['sender_id']!=p['group_id']:
            return 'self_or_loop'
        if not direct and not msg['mentioned']:
            return 'mention_required'
        reason='no_matching_rule'
        scheduled_request=self.scheduler.candidate(msg['text'])
        rules = [{'id':None,'keyword':'','cooldown':0,'last_trigger':0}] if core else c.execute('SELECT * FROM rules WHERE group_id=? AND enabled=1 ORDER BY id',(msg['group_id'],))
        for rule in rules:
            if not scheduled_request and rule['keyword'] and rule['keyword'].casefold() not in msg['text'].casefold():
                reason='keyword_miss';continue
            if not scheduled_request and time.time()-rule['last_trigger']<rule['cooldown']:
                reason='cooldown';continue
            if rule['id'] is not None:
                c.execute('UPDATE rules SET last_trigger=? WHERE id=?',(time.time(),rule['id']))
            c.execute('INSERT INTO real_bot_jobs(id,message_id,state,revision,fingerprint,wxid,group_id,mode,callback_hash,response,detail,created_at,created_epoch,deadline) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                      (corr,mid,'queued',p['revision'],p['fingerprint'],p['wxid'],p['group_id'],p['mode'],
                       '',None,'已收到私聊，等待提交 Grok' if direct else '已命中 @ 规则，等待提交已有 Bot',now(),time.time(),time.time()+1800))
            if direct and self.private_todos and self.private_todos.attach(c,corr,msg,p['wxid']):
                return 'queued_real_bot'
            self.context.attach(c,mid,corr,msg,conversation_only=self.scheduler.candidate(msg['text']))
            self.scheduler.attach(c,mid,corr,msg)
            return 'queued_real_bot'
        return reason

    def _valid(self, job):
        w=self.wechat.profile()
        if w.get('target_kind')=='direct' and not w.get('direct_enabled'):return False
        if job['kind']==PRIVATE_TODOS and not (w.get('target_kind')=='direct' and self.private_todos and self.private_todos.valid(job)):return False
        if job['kind']=='report_private_daily':return self.personal.valid(job)
        if not self.reminders.valid_job(job):return False
        if job['kind']=='feedback':return self.feedback.valid(job)
        if job['kind']=='share_review':return self.shares.valid(job)
        if job['kind'] in ('report_daily','report_weekly'):return self.reports.valid(job)
        p=self.profile(); w=self.wechat.profile()
        return (p['mode']!='off' and p['revision']==job['revision']
                and job['fingerprint']==self.connections.fingerprint()
                and w['wxid']==job['wxid'] and w['target']==job['group_id'] and w['receive_enabled'])

    def receive_result(self, data, authorization):
        if set(data)!={'correlation_id','text'}:
            raise Invalid('回传只接受 correlation_id 和 text')
        identity=string(data,'correlation_id',50); body=string(data,'text',MAX_REPLY).strip()
        if not body:
            raise Invalid('回复不能为空')
        token=bearer_token(authorization)
        digest=hashlib.sha256(token.encode()).hexdigest()
        with self.lock, self.db.tx() as c:
            row=c.execute('SELECT * FROM real_bot_jobs WHERE id=?',(identity,)).fetchone()
            if not token or not row or not row['callback_hash'] or not hmac.compare_digest(digest,row['callback_hash']):
                raise PermissionError('结果鉴权失败')
            if row['kind']==PRIVATE_TODOS and not self._valid(row):
                raise PermissionError('私聊待办的收件人或来源授权已改变')
            for secret in (token,bot_token(self.data_dir)):
                if secret: body=body.replace(secret,'[已隐藏密钥]')
            if row['kind']!='chat' and len(body)>8000:raise Invalid('结构化报告或反馈超过传输上限')
            if row['kind'] in ('report_daily','report_weekly','report_private_daily'):
                from report_image import report_content
                content=report_content(body,'report_daily' if row['kind']=='report_private_daily' else row['kind'])
                # Re-serialize first, then redact to cover escaped JSON credentials.
                body=json.dumps(content,ensure_ascii=False,sort_keys=True)
                for secret in (token,bot_token(self.data_dir)):
                    if secret:body=body.replace(json.dumps(secret,ensure_ascii=False)[1:-1],'[已隐藏密钥]')
            decision=None
            if row['kind']=='feedback':
                decision=self.feedback.parse_result(body)
                for secret in (token,bot_token(self.data_dir)):
                    if secret:decision['text']=decision['text'].replace(secret,'[已隐藏密钥]')
                body=json.dumps(decision,ensure_ascii=False,sort_keys=True)
            elif row['kind']=='share_review':
                decision=self.shares.parse_result(body)
                for secret in (token,bot_token(self.data_dir)):
                    if secret:decision['text']=decision['text'].replace(secret,'[已隐藏密钥]')
                body=json.dumps(decision,ensure_ascii=False,sort_keys=True)
            if row['response'] is not None:
                if row['response']!=body: raise Invalid('同一任务的结果内容冲突')
                return {'duplicate':True}
            if row['state'] not in ('submitting','waiting','uncertain') or row['deadline']<time.time():
                raise Invalid('任务已结束或回传超时')
            state='skipped' if decision and decision['decision']=='skip' else 'received'
            detail='Bot 判断无需补充，保持沉默' if state=='skipped' else '已收到 Bot 回复；等待目标和发送权限核验'
            c.execute('UPDATE real_bot_jobs SET state=?,response=?,detail=? WHERE id=?',(state,body,detail,identity))
            if row['kind']=='share_review' and state=='skipped':
                reason = decision.get('reason') if decision else ''
                self.shares.sync_job(c, identity, 'skipped', ('已自动跳过：'+reason) if reason else '与AI/科技主题无关，已自动跳过')
            log(c,'bridge.result_received','job='+identity)
        return {'duplicate':False}

    def tick(self):
        if hasattr(self,'core_features'):
            self.core_features.reconcile()
        # Locks serialize enable/disable/config changes with submission and sends.
        with self.lock, self.connections.lock, self.wechat.lock:
            now_ts = time.time()
            if self.db.rows("SELECT 1 FROM real_bot_jobs WHERE state IN ('queued','waiting','uncertain','received') AND deadline<? AND id NOT IN (SELECT id FROM wechat_image_drafts) AND NOT (state='uncertain' AND id IN (SELECT job_id FROM media_outbox)) LIMIT 1", (now_ts,)):
                with self.db.tx() as c:
                    c.execute("UPDATE real_bot_jobs SET state='expired',detail='任务超时，未自动重试或发送' WHERE state IN ('queued','waiting','uncertain','received') AND deadline<? AND id NOT IN (SELECT id FROM wechat_image_drafts) AND NOT (state='uncertain' AND id IN (SELECT job_id FROM media_outbox))",(now_ts,))
            self.images.tick()
            self.media.delivery.tick()
            self.feedback.admit()
            self.reports.admit()
            self.personal.tick()
            self.personal.admit()
            self.welcome.tick()
            self.shares.tick()
            rows=self.db.rows("""SELECT * FROM real_bot_jobs
                WHERE state='received' OR (state='queued' AND next_prepare<=?)
                ORDER BY CASE state WHEN 'received' THEN 0 ELSE 1 END,
                    CASE kind WHEN 'chat' THEN 0 ELSE 1 END,next_prepare,created_epoch LIMIT 16""",(time.time(),))
            for job in rows:
                if self._tick_job(job):break

    def _tick_job(self,job):
        if not self.scheduler.ready(job):return False
        if not self._valid(job):
            with self.db.tx() as c:
                c.execute("UPDATE real_bot_jobs SET state='cancelled',detail='账号、群或连接配置改变；未提交或发送' WHERE id=?",(job['id'],))
            return
        if job['kind'] in ('chat','schedule_reply',PRIVATE_TODOS) and hasattr(self,'core_features') and not self.core_features.bot_ready:
            return True
        if job['kind']=='feedback':
            current=time.time()
            recent=self.db.rows('SELECT max(received_at) AS latest FROM messages WHERE group_id=?',('wechat:'+job['group_id'],))[0]['latest']
            if (not self.feedback.active(self.feedback.profile(),current)
                    or recent and datetime.fromisoformat(recent).timestamp()>job['created_epoch']):
                with self.db.tx() as c:c.execute("UPDATE real_bot_jobs SET state='cancelled',detail='讨论已继续或进入免打扰时段，本次反馈不再发送' WHERE id=?",(job['id'],))
                return
        if not self.wechat.snapshot()['connected']:
            return True
        groups=self.db.rows('SELECT enabled,allow_reply,daily FROM groups WHERE id=?',('wechat:'+job['group_id'],))
        permission='enabled' if job['kind']=='report_private_daily' else 'daily' if job['kind'] in ('report_daily','report_weekly') else 'allow_reply'
        if not groups or not groups[0]['enabled'] or not groups[0][permission]:
            with self.db.tx() as c: c.execute("UPDATE real_bot_jobs SET state='cancelled',detail='群回复已关闭' WHERE id=?",(job['id'],))
            return
        if job['state']=='queued':
            return self._submit(job)
        else:
            self._deliver(job)
            return True

    def _submit(self, job):
        if self.submit_pool:
            self.submissions=[f for f in self.submissions if not f.done()]
            if len(self.submissions)>=4:return False
        prepared=None
        if job['context'] and (job['kind']=='chat' or job['kind']=='schedule_reply' and 'revision' in json.loads(job['context'])):
            prepared=self.context.prepare(job)
            if prepared is None:
                # A downloading file must not block unrelated chat or ready replies.
                # Persistent deferral also prevents a long queue of downloads from
                # monopolizing the first batch after a restart.
                with self.db.tx() as c:
                    c.execute("UPDATE real_bot_jobs SET next_prepare=? WHERE id=? AND state='queued'",(time.time()+2,job['id']))
                return False
        token=new_callback_token()
        source=({'text':prepared} if prepared is not None else {'text':job['context']} if job['kind']!='chat'
                else self.db.rows('SELECT text FROM messages WHERE id=?',(job['message_id'],))[0])
        if job['kind']==PRIVATE_TODOS:
            payload=json.loads(source['text'])
            del payload['policy_revision'], payload['source_revisions']
            payload['conversation']={'type':'direct','peer_id':job['group_id']}
            source['text']=json.dumps(payload,ensure_ascii=False)
        else:
            source={'text':self.preferences.decorate(self.scheduler.enrich(job,source['text']))}
        if job['kind']!=PRIVATE_TODOS and self.wechat.profile().get('target_kind')=='direct':
            payload=json.loads(source['text'])
            payload['conversation']={'type':'direct','peer_id':job['group_id']}
            if 'scheduler_contract' in payload:
                payload['scheduler_contract']['scope']='仅当前联系人在本次私聊中的任务；结果回到本私聊，不接受其他联系人、群、代码或系统操作。'
            payload['instructions']=('这是已获授权的一对一微信私聊，无需 @，请直接回复当前联系人。'
                '兼容字段 group_id 在本次表示联系人微信 ID，不要求以 @chatroom 结尾。'
                '下文的本群、群成员均指本次私聊会话；只能使用此联系人与你的记录，不能访问其他私聊或群聊。'
                '回复和定时结果均回到此私聊，不发送其他联系人。沿用你已有的性格。\n'+payload.get('instructions',''))
            source['text']=json.dumps(payload,ensure_ascii=False)
        callback=urlsplit(self.connections.profile()['callback_url'])
        callback=urlunsplit((callback.scheme,callback.netloc,'/api/bridge/result','',''))
        request={'schema_version':'1','kind':'report_daily' if job['kind']=='report_private_daily' else 'chat' if job['kind'] in ('schedule_reply',PRIVATE_TODOS,'share_review') else job['kind'],'correlation_id':job['id'],'idempotency_key':job['id'],
                 'account_id':job['wxid'],'group_id':job['group_id'],
                 'text':source['text'],'callback_url':callback,'callback_token':token,
                 'result_contract':result_contract(token,MAX_REPLY if job['kind']=='chat' else 8000 if job['kind'] in ('report_daily','report_weekly','report_private_daily',PRIVATE_TODOS) else 4000 if job['kind']=='share_review' else 2000)}
        scheduled=self.db.rows('SELECT x.planned,r.code FROM reminder_runs x JOIN reminders r ON r.id=x.reminder_id WHERE x.job_id=?',(job['id'],))
        if scheduled:
            request['scheduled_execution']={**scheduled[0],'instructions':'The saved task is due now. Execute text/question now, then return the result once. The local platform handles future occurrences; do not create or wait on another timer.'}
        if job['kind'] in ('chat','share_review'):request.update(self.media.contract(job,callback))
        if request.get('media_contract'):
            request['media_contract']['authorization']='Bearer '+token
            request['media_contract']['headers']['Authorization']='Bearer '+token
        tool_contract=self.tools.contract(job,callback)
        if tool_contract:
            tool_contract['headers']['Authorization']='Bearer '+token
            request['tool_contract']=tool_contract
            payload=json.loads(request['text'])
            payload['tool_contract']=tool_contract
            payload['instructions']=payload.get('instructions','')+' '+tool_contract['instructions']
            request['text']=json.dumps(payload,ensure_ascii=False)
        settings=self.db.settings()
        try:
            trigger=self.inputs.prepare(job,request,settings)
            if trigger:request['_routine_trigger']=trigger
        except Invalid as e:
            with self.db.tx() as c:c.execute("UPDATE real_bot_jobs SET state='failed',detail=? WHERE id=?",(str(e),job['id']))
            return True
        with self.db.tx() as c:
            c.execute("UPDATE real_bot_jobs SET state='submitting',callback_hash=?,detail='正在提交已有 Bot；不自动重试' WHERE id=?",(hashlib.sha256(token.encode()).hexdigest(),job['id']))
            c.execute("UPDATE reminder_runs SET state='running',started=?,detail='正在提交 Grok' WHERE job_id=?",(time.time(),job['id']))
            log(c,'bridge.submitting','job='+job['id'])
        if self.submit_pool:
            # Dispatch is authorized and persisted while holding configuration locks.
            # Socket waiting happens outside them, so receiving, callbacks and the
            # UI never wait for an unrelated Webhook network timeout.
            token_snapshot=bot_token(self.data_dir)
            self.submissions.append(self.submit_pool.submit(self._transmit,job['id'],request,settings,token_snapshot))
        else:self._transmit(job['id'],request,settings)
        return True

    def _transmit(self,identity,request,settings,token_snapshot=None):
        try:
            options={'data_dir':self.data_dir}
            if token_snapshot is not None:options['token_override']=token_snapshot
            call_bot(request,settings,**options)
            with self.db.tx() as c:
                c.execute("UPDATE real_bot_jobs SET state='waiting',detail='Bot 已接受；等待自动回传' WHERE id=? AND state='submitting'",(identity,))
                log(c,'bridge.accepted','job='+identity)
        except BotHTTPError as e:
            with self.db.tx() as c:
                c.execute("UPDATE real_bot_jobs SET state='failed',detail=? WHERE id=? AND state='submitting'",('Bot 拒绝请求：HTTP '+str(e.status),identity))
        except Exception:
            with self.db.tx() as c:
                c.execute("UPDATE real_bot_jobs SET state='uncertain',detail='未取得投递回执；等待可能的回传，不自动重试' WHERE id=? AND state='submitting'",(identity,))

    def _deliver(self, job):
        if job['kind']==PRIVATE_TODOS:
            self.chat_delivery.deliver(job,job['response'])
            return
        if job['kind']=='schedule_reply':
            self.scheduler.deliver_reply(job)
            return
        if job['kind']=='chat' and self.scheduler.handle(job):return
        if job['kind']=='report_private_daily':
            self.personal.prepare(job)
            return
        if job['kind'] in ('report_daily','report_weekly'):
            self.images.prepare(job)
            return
        reply=(self.feedback.parse_result(job['response'])['text'] if job['kind']=='feedback'
               else self.shares.parse_result(job['response'])['text'] if job['kind']=='share_review'
               else job['response'])
        if job['kind']=='chat':
            self.chat_delivery.deliver(job,reply)
            self.media.delivery.after_text(job)
            return
        with self.db.tx() as c:
            c.execute('INSERT OR IGNORE INTO wechat_drafts VALUES(?,?,?,?,?,?,?,?,?)',
                      (job['id'],job['wxid'],job['group_id'],reply,'draft','','来自已有 Grok Bot 的真实回复，尚未发送',now(),now()))
            c.execute('UPDATE real_bot_jobs SET state=?,detail=? WHERE id=?',
                      ('draft' if job['mode']=='draft' else 'delivering','Bot 结果已生成微信草稿',job['id']))
            if job['kind']=='share_review' and job['mode']=='draft':
                self.shares.sync_job(c, job['id'], 'draft', '点评已生成草稿，等待确认发送')
        if job['mode']=='draft': return
        # The stored, explicitly confirmed auto mode grants only this selected
        # group's @ replies. Existing draft sender still checks identity/TTL/dedup.
        try:
            result=self.wechat.send_draft({'id':job['id'],'confirmed':True})
            state=result['state']
        except Exception:
            state='uncertain'
        with self.db.tx() as c:
            detail='已取得微信发送成功回执' if state=='sent' else '发送结果未确认；不会自动重发'
            c.execute('UPDATE real_bot_jobs SET state=?,detail=? WHERE id=?',(state,detail,job['id']))
            if job['kind']=='share_review':
                self.shares.sync_job(c, job['id'], state, '已自动完成摘要并发送到群' if state=='sent' else detail)
            log(c,'bridge.delivery','job='+job['id']+'; state='+state)
