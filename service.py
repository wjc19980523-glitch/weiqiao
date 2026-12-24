import json
import re
import time
import uuid
from pathlib import Path
from datetime import datetime, timedelta, timezone, date
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from db import now, log, DEFAULTS
from integrations import Invalid, Simulator, WeChatAdapter, mock_bot, call_bot, validate_url


def zone(name):
    # Windows does not ship IANA data. Beijing and UTC work without any dependency.
    if name == 'Asia/Shanghai':
        return timezone(timedelta(hours=8), name)
    if name == 'UTC':
        return timezone.utc
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        raise Invalid('该时区不可用；内置支持 Asia/Shanghai 与 UTC') from None


def string(data, key, maximum=200, default=None):
    value = data.get(key, default)
    if not isinstance(value, str) or len(value) > maximum or (default is None and not value.strip()):
        raise Invalid(key + ' 必须是有效文本')
    return value


def boolean(data, key, default=False):
    value = data.get(key, default)
    if type(value) is not bool:
        raise Invalid(key + ' 必须为布尔值')
    return value


def integer(data, key, low, high, default):
    v = data.get(key, default)
    if type(v) is not int or not low <= v <= high:
        raise Invalid(f'{key} 必须为 {low}–{high} 的整数')
    return v


def timestamp(value):
    try:
        d = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if d.tzinfo is None:
            raise ValueError()
        return d.astimezone(timezone.utc).isoformat(timespec='seconds')
    except (ValueError, TypeError, AttributeError):
        raise Invalid('时间必须是带时区的 ISO 8601 格式') from None


class Service:
    def __init__(self, store):
        self.db = store
        self.data_dir = Path(store.path).parent
        self.real_bridge = None

    def save_settings(self, data):
        if set(data) - set(DEFAULTS):
            raise Invalid('未知设置字段；密钥仅通过本地环境变量配置')
        s = self.db.settings()
        s.update(data)
        for k in ('auto_chat', 'scheduler', 'real_send'):
            boolean(s, k)
        if s['real_send']:
            raise Invalid('自动真实发送尚未开放；微信账号页只允许逐条确认测试草稿')
        if s['bot_mode'] not in ('mock', 'webhook', 'grok_routine'):
            raise Invalid('无效 Bot 模式')
        string(s, 'webhook_url', 2000, '')
        integer(s, 'timeout', 2, 30, 10)
        integer(s, 'max_attempts', 1, 3, 3)
        if s['bot_mode'] == 'grok_routine':
            s['max_attempts'] = 1  # Provider documents no delivery idempotency guarantee.
        for k in ('text_field', 'correlation_field', 'response_field'):
            if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,39}', string(s, k)):
                raise Invalid('接口字段必须是简单 JSON 键名')
        if s['text_field'] == s['correlation_field'] or {s['text_field'], s['correlation_field']} & {'schema_version','kind','message_id','account_id','group_id','callback_path','idempotency_key'}:
            raise Invalid('接口字段发生冲突')
        if s['response_field'] == s['correlation_field']:
            raise Invalid('响应字段与关联字段不能相同')
        if s['webhook_url']:
            validate_url(s['webhook_url'], data_dir=self.data_dir)
        if s['bot_mode'] != 'mock' and not s['webhook_url']:
            raise Invalid('请先配置 Webhook 地址')
        with self.db.tx() as c:
            c.execute('UPDATE settings SET value=? WHERE id=1', (json.dumps(s),))
            log(c, 'settings.saved', '连接设置已更新；真实发送关闭')
        return s

    def save_group(self, data):
        gid = string(data, 'id')
        with self.db.tx() as c:
            old = c.execute('SELECT * FROM groups WHERE id=?', (gid,)).fetchone()
            if not old:
                raise Invalid('群不存在；真实群需要经核实的适配器同步')
            c.execute('UPDATE groups SET name=?,enabled=?,allow_reply=?,daily=? WHERE id=?', (
                string(data, 'name', 80), boolean(data, 'enabled'), boolean(data, 'allow_reply'), boolean(data, 'daily'), gid))
            log(c, 'group.saved', gid)
        return {'ok': True}

    def save_rule(self, d):
        values = (string(d, 'name', 80), string(d, 'group_id'), boolean(d, 'enabled'),
                  boolean(d, 'mention_only'), string(d, 'keyword', 200, ''), integer(d, 'cooldown', 0, 86400, 30))
        with self.db.tx() as c:
            if not c.execute('SELECT 1 FROM groups WHERE id=?', (values[1],)).fetchone():
                raise Invalid('群不存在')
            if d.get('id'):
                rid = integer(d, 'id', 1, 2**31, 1)
                if not c.execute('UPDATE rules SET name=?,group_id=?,enabled=?,mention_only=?,keyword=?,cooldown=? WHERE id=?', values + (rid,)).rowcount:
                    raise Invalid('规则不存在')
            else:
                rid = c.execute('INSERT INTO rules(name,group_id,enabled,mention_only,keyword,cooldown) VALUES(?,?,?,?,?,?)', values).lastrowid
            log(c, 'rule.saved', str(rid))
        return {'id': rid}

    def save_task(self, d):
        t = string(d, 'time', 5)
        if not re.fullmatch(r'([01]\d|2[0-3]):[0-5]\d', t):
            raise Invalid('执行时间须为 HH:MM')
        tz = string(d, 'timezone', 80)
        zone(tz)
        values = (string(d, 'name', 80), string(d, 'group_id'), boolean(d, 'enabled'), t, tz, string(d, 'prompt', 2000))
        with self.db.tx() as c:
            if not c.execute('SELECT 1 FROM groups WHERE id=?', (values[1],)).fetchone():
                raise Invalid('群不存在')
            if d.get('id'):
                tid = integer(d, 'id', 1, 2**31, 1)
                if not c.execute('UPDATE tasks SET name=?,group_id=?,enabled=?,time=?,timezone=?,prompt=? WHERE id=?', values + (tid,)).rowcount:
                    raise Invalid('任务不存在')
            else:
                tid = c.execute('INSERT INTO tasks(name,group_id,enabled,time,timezone,prompt) VALUES(?,?,?,?,?,?)', values).lastrowid
            log(c, 'task.saved', str(tid))
        return {'id': tid}

    def incoming(self, d, manual=False, trusted_reference=False, native_details=None):
        allowed = {'external_id','account_id','group_id','sender_id','type','text','mentioned','is_self','origin','timestamp','correlation_id'}
        if set(d) - allowed:
            raise Invalid('入站消息包含未知字段')
        aid, gid = string(d, 'account_id'), string(d, 'group_id')
        external, sender = string(d, 'external_id'), string(d, 'sender_id')
        kind = string(d, 'type', 20)
        if kind not in ('text','image','voice','file','article','channel','video'):
            raise Invalid('不支持的入站类型')
        if kind in ('file','article','channel','video') and not trusted_reference:raise Invalid('此类消息只支持已核验的真实微信入站')
        content = string(d, 'text', 8000, '')
        mention, own = boolean(d, 'mentioned'), boolean(d, 'is_self')
        origin = string(d, 'origin', 20, 'user')
        if origin not in ('user','bot'):
            raise Invalid('origin 必须是 user 或 bot')
        corr_in = string(d, 'correlation_id', 100, '')
        ts = timestamp(d.get('timestamp', now()))
        with self.db.tx() as c:
            account = c.execute('SELECT * FROM accounts WHERE id=?', (aid,)).fetchone()
            group = c.execute('SELECT * FROM groups WHERE id=? AND account_id=?', (gid, aid)).fetchone()
            if not account or not group:
                raise Invalid('账号或群未注册')
            real = account['adapter'] in ('reference', 'agent-wechat') and not group['simulated']
            if not self.db.demo and not real:raise Invalid('正式平台只接收真实账号消息，并交给 Grok Bot 处理')
            if account['adapter'] != 'simulator' and not (real and trusted_reference and not manual):
                raise Invalid('真实微信适配器尚未配置，不接收伪装的真实消息')
            old = c.execute('SELECT id,correlation_id FROM messages WHERE account_id=? AND external_id=?', (aid, external)).fetchone()
            if old:
                log(c, 'message.duplicate', str(old['id']))
                return {'duplicate': True, 'id': old['id'], 'correlation_id': old['correlation_id']}
            corr = str(uuid.uuid4())
            mid = c.execute('INSERT INTO messages(external_id,account_id,group_id,sender_id,type,text,mentioned,is_self,origin,direction,status,timestamp,received_at,correlation_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                            (external,aid,gid,sender,kind,content,mention,own,origin,'in','received',ts,now(),corr)).lastrowid
            if real and self.real_bridge and native_details:
                self.real_bridge.context.documents.remember(c,mid,dict(d,is_self=own,origin=origin),native_details)
                self.real_bridge.media.remember(c,mid,dict(d,is_self=own,origin=origin),native_details)
                if hasattr(self.real_bridge, 'shares'):
                    self.real_bridge.shares.remember(c,mid,dict(d,is_self=own,origin=origin),native_details)
            log(c, 'message.received', f'message={mid}; type={kind}; simulated={int(not real)}')
            s = self.db.settings(c)
            reason = 'no_matching_rule'
            loop = own or sender == account['self_id'] or origin == 'bot' or external.startswith('sim-out-') or (corr_in and c.execute('SELECT 1 FROM jobs WHERE id=?', (corr_in,)).fetchone())
            if loop:
                reason = 'self_or_loop'
            elif kind != 'text':
                reason = 'file_received' if kind=='file' else 'unsupported_reply_type'
            elif real:
                # Separate explicit real-group authorization, never simulator switches.
                msg=dict(d,timestamp=ts,mentioned=mention,is_self=own,origin=origin)
                reason = self.real_bridge.enqueue(c,mid,corr,msg,group) if self.real_bridge else 'real_receive_only'
            elif not group['enabled'] or not group['allow_reply']:
                reason = 'group_reply_disabled'
            elif not manual and not s['auto_chat']:
                reason = 'auto_chat_disabled'
            else:
                for rule in c.execute('SELECT * FROM rules WHERE group_id=? AND enabled=1 ORDER BY id', (gid,)):
                    if rule['mention_only'] and not mention:
                        reason = 'mention_required'
                        continue
                    if rule['keyword'] and rule['keyword'].casefold() not in content.casefold():
                        reason = 'keyword_miss'
                        continue
                    if time.time() - rule['last_trigger'] < rule['cooldown']:
                        reason = 'cooldown'
                        continue
                    c.execute('UPDATE rules SET last_trigger=? WHERE id=?', (time.time(), rule['id']))
                    req = {'schema_version': '1', 'kind': 'chat', 'correlation_id': corr, 'idempotency_key': corr,
                           'message_id': external, 'account_id': aid, 'group_id': gid, 'text': content,
                           'callback_path': '/api/bot/callback'}
                    # Manual simulator always stays in-process; it never contacts an external Bot.
                    mode = 'mock' if manual else s['bot_mode']
                    req['_mode'] = mode
                    c.execute('INSERT INTO jobs(id,message_id,state,request,created_at) VALUES(?,?,?,?,?)', (corr,mid,'queued',json.dumps(req),now()))
                    reason = 'matched_mock' if mode == 'mock' else 'queued_webhook'
                    if mode == 'mock':
                        self._finish(c, corr, mock_bot(req)['text'])
                    break
            c.execute('UPDATE messages SET status=? WHERE id=?', (reason,mid))
            log(c, 'rule.evaluated', f'message={mid}; reason={reason}')
            return {'id': mid, 'duplicate': False, 'correlation_id': corr, 'decision': reason}

    def _finish(self, c, corr, text):
        if not self.db.demo:raise Invalid('正式平台已移除本地自动回复')
        job = c.execute('SELECT * FROM jobs WHERE id=?', (corr,)).fetchone()
        if not job:
            raise Invalid('未知关联 ID')
        if job['state'] == 'completed':
            if job['response'] != text:
                raise Invalid('同一关联 ID 的结果冲突')
            return {'duplicate': True}
        if job['state'] not in ('queued','processing','waiting','uncertain'):
            raise Invalid('任务已终止，不能接受迟到回调')
        msg = c.execute('SELECT * FROM messages WHERE id=?', (job['message_id'],)).fetchone()
        account = c.execute('SELECT * FROM accounts WHERE id=?', (msg['account_id'],)).fetchone()
        # Future real adapters MUST use a separate, explicitly confirmed draft/send workflow.
        adapter = Simulator() if account['adapter'] == 'simulator' else WeChatAdapter()
        sent = adapter.send('text', text, idempotency_key=corr)
        c.execute('INSERT OR IGNORE INTO messages(external_id,account_id,group_id,sender_id,type,text,mentioned,is_self,origin,direction,status,timestamp,received_at,correlation_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                  (sent['external_id'],msg['account_id'],msg['group_id'],account['self_id'],'text',text,0,1,'bot','out',sent['status'],now(),now(),corr))
        c.execute("UPDATE jobs SET state='completed', response=?,error=NULL WHERE id=?", (text,corr))
        log(c, 'send.simulated', 'job=' + corr)
        return {'duplicate': False, 'status': sent['status']}

    def callback(self, d):
        if not self.db.demo:raise Invalid('请使用 Grok Bot 的任务回传接口')
        if set(d) != {'correlation_id','text'}:
            raise Invalid('回调只接受 correlation_id 和 text')
        corr, content = string(d, 'correlation_id',100), string(d, 'text',8000)
        with self.db.tx() as c:
            job = c.execute('SELECT request,deadline,state FROM jobs WHERE id=?', (corr,)).fetchone()
            if not job or json.loads(job['request'])['_mode'] not in ('webhook','grok_routine'):
                raise Invalid('没有对应的外部 Bot 请求')
            if job['state'] not in ('processing','waiting','uncertain','completed') or (job['state'] != 'completed' and job['deadline'] < time.time()):
                raise Invalid('回调已超时或任务尚未发出')
            result = self._finish(c, corr, content)
            log(c, 'bot.callback', 'job=' + corr)
            return result

    def tick(self, clock=None):
        if not self.db.demo:return
        current = time.time()
        with self.db.tx() as c:
            s = self.db.settings(c)
            # A crashed in-flight job recovers after its lease. Same idempotency key on retries.
            for j in c.execute("SELECT * FROM jobs WHERE state IN ('processing','waiting','uncertain') AND deadline<?", (current,)).fetchall():
                routine = json.loads(j['request'])['_mode'] == 'grok_routine'
                state = 'failed' if routine or j['attempts'] >= s['max_attempts'] else 'queued'
                c.execute('UPDATE jobs SET state=?,next_at=?,error=? WHERE id=?', (state,current,'timeout',j['id']))
                log(c, 'bot.timeout', 'job=' + j['id'], 'WARN')
            job = c.execute("SELECT * FROM jobs WHERE state='queued' AND next_at<=? AND json_extract(request,'$._mode')=? ORDER BY created_at LIMIT 1", (current,s['bot_mode'])).fetchone()
            # Disabling automation stops new outbound calls, including retries.
            callback_wait = 1800 if s['bot_mode'] == 'grok_routine' else 60
            if job and s['auto_chat'] and s['bot_mode'] in ('webhook','grok_routine'):
                c.execute("UPDATE jobs SET state='processing',attempts=attempts+1,deadline=? WHERE id=?", (current + s['timeout'] + callback_wait,job['id']))
            else:
                job = None
        if job:
            req = json.loads(job['request'])
            req.pop('_mode')
            try:
                result = call_bot(req,s,data_dir=self.data_dir)
                with self.db.tx() as c:
                    if result is None:
                        c.execute("UPDATE jobs SET state='waiting',deadline=? WHERE id=? AND state='processing'", (time.time()+callback_wait,job['id']))
                        log(c, 'bot.await_callback', 'job=' + job['id'])
                    else:
                        self._finish(c,job['id'],result)
            except Exception:
                # Never log remote exception strings: they may contain credentials or payloads.
                with self.db.tx() as c:
                    state = 'uncertain' if s['bot_mode'] == 'grok_routine' else ('failed' if job['attempts']+1 >= s['max_attempts'] else 'queued')
                    c.execute("UPDATE jobs SET state=?,next_at=?,error='connection_or_response_error' WHERE id=? AND state!='completed'", (state,time.time()+2**(job['attempts']+1),job['id']))
                    log(c, 'bot.connection_error', 'job=' + job['id'], 'ERROR')
        if s['scheduler']:
            utc = clock or datetime.now(timezone.utc)
            for task in self.db.rows('SELECT * FROM tasks WHERE enabled=1'):
                local = utc.astimezone(zone(task['timezone']))
                if local.strftime('%H:%M') >= task['time']:
                    self.report(task['id'], local.date().isoformat(), scheduled=True)

    def report(self, tid, day, scheduled=False):
        if not self.db.demo:raise Invalid('正式报告必须经过 Grok Bot')
        try:
            target = date.fromisoformat(day)
        except (ValueError, TypeError):
            raise Invalid('日报日期无效') from None
        with self.db.tx() as c:
            task = c.execute('SELECT * FROM tasks WHERE id=?', (tid,)).fetchone()
            if not task:
                raise Invalid('日报任务不存在')
            group = c.execute('SELECT * FROM groups WHERE id=?', (task['group_id'],)).fetchone()
            if not group['enabled'] or not group['daily']:
                if scheduled:
                    return {'skipped': True}
                raise Invalid('群已停用或未允许日报')
            existing = c.execute('SELECT * FROM reports WHERE task_id=? AND date=?', (tid,day)).fetchone()
            if existing:
                return {**dict(existing), 'duplicate': True}
            start = datetime.combine(target, datetime.min.time(), zone(task['timezone']))
            end = start + timedelta(days=1)
            rows = c.execute("SELECT text,sender_id FROM messages WHERE group_id=? AND direction='in' AND origin='user' AND is_self=0 AND sender_id!=(SELECT self_id FROM accounts WHERE id=messages.account_id) AND timestamp>=? AND timestamp<? ORDER BY timestamp", (task['group_id'], start.astimezone(timezone.utc).isoformat(timespec='seconds'),end.astimezone(timezone.utc).isoformat(timespec='seconds'))).fetchall()
            body = f'【模拟日报 · 未调用真实 AI · 未发送微信】\n{group["name"]} | {day} | {task["timezone"]}\n摘要要求：{task["prompt"]}\n收录 {len(rows)} 条成员消息，{len(set(r["sender_id"] for r in rows))} 位参与者。\n消息摘录（非 AI 总结）：\n' + ('\n'.join('• '+r['text'][:120] for r in rows[-10:]) or '当天暂无消息。')
            rid = c.execute('INSERT INTO reports(task_id,date,text,mode,created_at) VALUES(?,?,?,?,?)', (tid,day,body,'mock',now())).lastrowid
            log(c, 'report.created', f'report={rid}; task={tid}; simulated=1; sent=0')
            return {'id': rid, 'text': body, 'date': day, 'mode': 'mock', 'duplicate': False}

    def messages(self, filters):
        clauses, args = [], []
        for key in ('account_id','group_id'):
            if filters.get(key):
                clauses.append(key+'=?')
                args.append(filters[key])
        for key, op in (('from','>='),('to','<=')):
            if filters.get(key):
                clauses.append('timestamp'+op+'?')
                args.append(timestamp(filters[key]))
        try:
            offset = max(0,int(filters.get('offset',0)))
        except ValueError:
            raise Invalid('offset 无效') from None
        where = ' WHERE '+' AND '.join(clauses) if clauses else ''
        return {'items': self.db.rows('SELECT * FROM messages'+where+' ORDER BY id DESC LIMIT 100 OFFSET ?', args+[offset]),
                'total': self.db.rows('SELECT count(*) AS n FROM messages'+where,args)[0]['n']}
