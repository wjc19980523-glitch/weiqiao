"""Independent platform controller for Agent WeChat's documented v2.5.0 API."""
import base64
from pathlib import Path
import time
import uuid

from db import log, now
from integrations import Invalid
from service import boolean
from wechat import WeChatConnection, ProtocolError, ACCOUNT, valid_id
from agent_wechat import AgentWeChatAdapter, normalize_native_message


class NativeWeChatConnection(WeChatConnection):
    adapter_kind = 'agent-wechat'

    def runtime_block_reason(self):
        # The old provider's recorded failure does not describe this independent service.
        return ''

    def __init__(self, store, service, adapter=None):
        super().__init__(store, service, adapter or AgentWeChatAdapter(Path(store.path).parent))
        p=self.profile()
        self.pending_login = bool(p.get('native_operation') and p.get('native_login_deadline',0)>time.time())
        self.metadata_operation = ''

    def snapshot(self):
        public = super().snapshot()
        for field in ('native_operation', 'native_login_key', 'native_cursor', 'native_login_deadline'):
            public.pop(field, None)
        public['login_pending'] = self.pending_login
        public['group_sync_pending'] = bool(self.metadata_operation)
        return public

    def identity(self, expected=''):
        account = self.adapter.account()
        wxid = account.get('ownUsername')
        if account.get('authenticated') is not True or account.get('connection') != 'online' or not valid_id(wxid):
            raise ProtocolError('本地服务可达，但微信账号尚未通过在线核验')
        if expected and wxid != expected:
            raise ProtocolError('接入账号与已绑定小号不一致，已停止接收及发送')
        return wxid

    def start_service(self):
        from native_runtime import lifecycle
        with self.lock:
            try:
                lifecycle('start', Path(self.db.path).parent)
            except Exception:
                raise ProtocolError('本项目开源服务未能启动；请检查独立程序、18768 端口及数据权限，未申请登录') from None
            return self.check()

    def check(self):
        with self.lock:
            runtime_ready=False
            try:
                self.adapter.health()
                runtime_ready=True
                p = self.profile()
                if p['wxid']:
                    self.identity(p['wxid'])
                    self.update(runtime_ready=True, state='online', last_verified=time.time(), detail='Agent WeChat 已核验账号在线')
                elif not self.pending_login:
                    self.update(runtime_ready=True, state='disconnected', last_verified=0, detail='Agent WeChat 2.5.0 本机服务已就绪；微信尚未登录，请先确认使用专用小号')
            except ProtocolError as error:
                self.update(runtime_ready=runtime_ready, state='disconnected', last_verified=0, detail=str(error))
            self.next_verify = time.time() + 30
        return self.snapshot()

    def start_login(self, data, *, reconnect=False):
        if set(data) != {'confirmed'} or not boolean(data, 'confirmed'):
            raise Invalid('真实微信登录必须由你明确确认')
        with self.lock:
            p = self.profile()
            if p['wxid'] and not reconnect:
                raise Invalid('已绑定小号，请先检查在线状态；不会自动切换账号')
            if self.pending_login:
                return self.snapshot()
            if reconnect and p['wxid']:
                account=self.adapter.account()
                if account['authenticated'] and account['connection']=='online':
                    self.identity(p['wxid'])
                    return self.check()
            try:
                self.adapter.health()
                self.adapter.ensure_account()
            except ProtocolError as error:
                self.update(state='disconnected', last_verified=0,
                            login_error='二维码申请失败：'+str(error), detail='二维码申请失败：'+str(error))
                with self.db.tx() as c:
                    log(c, 'wechat.login_failed', '创建登录任务失败；未取得二维码，详见账号页', 'ERROR')
                raise
            # Persist the logical operation key before an external submission. An
            # uncertain HTTP response can only be retried with this same key.
            key = p.get('native_login_key') or str(uuid.uuid4())
            self.update(native_login_key=key, runtime_ready=True)
            try:
                operation = self.adapter.start_login(key)
            except ProtocolError as error:
                self.update(state='disconnected', last_verified=0,
                            login_error='二维码申请未取得回执：'+str(error), detail='二维码申请未取得回执：'+str(error))
                with self.db.tx() as c:
                    log(c, 'wechat.login_failed', '登录申请未取得有效回执；保留幂等键，未自动重试', 'ERROR')
                raise
            self.update(native_operation=operation['id'], native_login_deadline=time.time()+180,
                        login_error='', state='waiting_scan', last_verified=0, detail='已确认申请真实登录；等待服务提供二维码，尚未登录')
            self.pending_login = True
            self.next_poll = 0
            with self.db.tx() as c:
                log(c, 'wechat.login_requested', '管理员确认后申请 Agent WeChat 登录；没有导入桌面微信资料')
        return self.snapshot()

    def poll_login(self):
        p = self.profile()
        op_id = p.get('native_operation', '')
        if time.time() >= p.get('native_login_deadline', 0):
            self.adapter.cancel(op_id)
            self.finish_login_wait('登录等待已结束；没有自动重新申请二维码')
            return
        operation = self.adapter.operation(op_id)
        status = operation.get('state')
        if status == 'succeeded':
            wxid = self.identity(p['wxid'])
            self.qr = None
            self.pending_login = False
            self.update(wxid=wxid, nickname=wxid, native_operation='', native_login_key='',
                        state='online', last_verified=time.time(), receive_enabled=p['receive_enabled'] if p['wxid'] else False,
                        detail='微信已连接，原群设置已保留' if p['wxid'] else '微信已连接，请选择要接入的群')
            with self.db.tx() as c:
                log(c, 'wechat.login_verified', 'Agent WeChat 真实账号核验成功；尚未选群')
            return
        if status in ('failed', 'cancelled', 'expired', 'rejected', 'needs_login'):
            self.finish_login_wait('登录未完成；请核对手机提示与网络。若要求局域网验证，需要另行确认配置，不会自动修改防火墙')
            return
        result = operation.get('result') or {}
        if result.get('qrAvailable') is True:
            generation = result.get('qrGeneration')
            if not self.qr or self.qr.get('generation') != generation:
                png = self.adapter.qr(op_id, generation)
                self.qr = {'image': 'data:image/png;base64,' + base64.b64encode(png).decode(),
                           'uuid': op_id, 'generation': generation, 'expires': p['native_login_deadline']}
        self.update(state='waiting_scan', detail='请在手机确认专用小号登录；尚未核验成功' if status == 'awaiting_approval' else ('等待扫码；二维码由开源本地服务返回，尚未登录' if self.qr else '正在申请二维码；接入服务尚未返回图片，请稍候'))

    def finish_login_wait(self, detail):
        self.pending_login = False
        self.qr = None
        self.update(native_operation='', native_login_key='', state='disconnected', last_verified=0, login_error=detail, detail=detail)

    def cancel_login(self):
        with self.lock:
            if self.pending_login:
                self.adapter.cancel(self.profile().get('native_operation',''))
                self.finish_login_wait('已取消扫码，账号和群设置已保留')
        return self.snapshot()

    def pause(self):
        with self.lock:
            if self.pending_login:
                self.adapter.cancel(self.profile().get('native_operation', ''))
                self.finish_login_wait('已取消本次登录等待')
            return super().pause()

    def sync_groups(self):
        with self.lock:
            p = self.profile()
            if not self.snapshot()['connected']:
                raise Invalid('请先确认登录')
            self.identity(p['wxid'])
            # Explicit button refreshes only group metadata, never a chat-history API.
            if not self.metadata_operation:
                op = self.adapter.request('POST', '/v1/accounts/console-test/group-sync', {})
                if not isinstance(op, dict) or not isinstance(op.get('id'), str):
                    raise ProtocolError('群元数据同步未返回操作 ID')
                self.metadata_operation = op['id']
            op = self.adapter.operation(self.metadata_operation)
            if op.get('state') not in ('succeeded', 'failed', 'cancelled'):
                self.update(detail='群元数据正在同步，请稍后再次点击同步；未读取历史聊天')
                return self.snapshot()
            self.metadata_operation = ''
            if op.get('state') != 'succeeded':
                raise ProtocolError('群元数据同步未完成；没有生成虚假群列表')
            rooms = [{'id': r['id'], 'local_id': 'wechat:' + r['id'], 'name': r['name']} for r in self.adapter.groups()]
            with self.db.tx() as c:
                for room in rooms:
                    c.execute('INSERT INTO groups VALUES(?,?,?,?,0,0,0) ON CONFLICT(id) DO UPDATE SET name=excluded.name',
                              (room['local_id'], ACCOUNT, room['name'], 0))
                p = self.profile(c)
                p.update(rooms=rooms, last_verified=time.time(), detail='已读取可用群元数据，请核对群 ID；若未出现目标群，可稍后再次同步')
                matched = next((r for r in rooms if r['id'] == p['target']), None) if p['target'] else None
                if matched:
                    if matched['name'] and matched['name'] != p['expected_group']:
                        p['expected_group'] = matched['name']
                        log(c, 'wechat.group_renamed', f"已绑定群名称已同步更新：{matched['name']}")
                elif p['target']:
                    p.update(target='', receive_enabled=False)
                self.save(p, c)
                log(c, 'wechat.groups_synced', '开源服务群元数据已同步；未导入旧聊天')
        return self.snapshot()

    def send_text(self, draft, profile):
        reference=None
        with self.db.connect() as c:
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wechat_draft_quotes'").fetchone():
                quote=c.execute('SELECT * FROM wechat_draft_quotes WHERE draft_id=?',(draft['id'],)).fetchone()
                if quote:
                    source=c.execute('''SELECT n.native_id,m.external_id FROM messages m JOIN native_message_refs n ON n.message_id=m.id
                        WHERE m.id=? AND m.account_id=? AND m.group_id=? AND m.direction='in' AND m.origin='user' AND m.is_self=0''',
                        (quote['message_id'],ACCOUNT,'wechat:'+profile['target'])).fetchone()
                    if (quote['wxid']!=profile['wxid'] or quote['group_id']!=profile['target'] or not source
                            or source['native_id']!=quote['native_id'] or source['external_id']!=quote['server_id']):
                        raise ProtocolError('引用的原消息身份或会话已变化，未发送')
                    reference={'messageId':quote['native_id'],'serverId':quote['server_id']}
        if reference is not None:
            return self.adapter.send('text',profile['wxid'],profile['target'],draft['text'],draft['id'],quote=reference)
        return self.adapter.send('text', profile['wxid'], profile['target'], draft['text'], draft['id'])

    def tick(self):
        if time.time() < self.next_poll or not self.lock.acquire(blocking=False):
            return
        try:
            self.next_poll = time.time() + .5
            if self.pending_login:
                self.poll_login()
                return
            p = self.profile()
            if not p['wxid']:
                return
            if p.get('target_kind')=='direct' and not p.get('direct_enabled'):
                return
            if time.time() >= self.next_verify:
                self.check()
                p = self.profile()
            if not self.snapshot()['connected'] or not p['receive_enabled'] or not p['target']:
                return
            groups = self.db.rows('SELECT enabled FROM groups WHERE id=? AND account_id=?', ('wechat:'+p['target'], ACCOUNT))
            if not groups or not groups[0]['enabled']:
                return
            page = self.adapter.events(p.get('native_cursor', '0'))
            welcome = getattr(self.service.real_bridge, 'welcome', None)
            for event in page['items']:
                metadata = event.get('data', {})
                if (welcome and event.get('kind') == 'group.updated'
                        and metadata.get('groupId') == p['target']
                        and (metadata.get('origin') == 'live' or metadata.get('membersRefreshed') is True)):
                    welcome.request_check(0.0)
                    continue
                if (welcome and event.get('kind') == 'account.control_observed'
                        and metadata.get('controlMessageType') in (10000, 10002)):
                    welcome.request_check(1.5, refresh=True)
                    continue
                if event.get('kind') != 'message.committed' or metadata.get('threadId') != p['target'] or metadata.get('origin') not in ('live', 'local_send'):
                    continue
                message = self.adapter.message(metadata['messageId'])
                if welcome and message.get('type') in (10000, 10002) and metadata.get('origin') == 'live':
                    welcome.request_check(1.5, refresh=True)
                normalized = normalize_native_message(message, p['wxid'], p['target'], p['receive_since'],direct=p.get('target_kind')=='direct')
                if normalized:
                    result = self.service.incoming(normalized, trusted_reference=True, native_details=message)
                    if not result['duplicate']:
                        self.update(last_received=now())
                        context=getattr(self.service.real_bridge,'context',None)
                        if normalized['type']=='file' and context and context.profile()['documents']:
                            try:context.documents.inspect(result['id'])
                            except Exception:
                                context.documents.update(result['id'],detail='附件元数据尚未就绪；明确读取时再次检查')
            if page['nextCursor']!=p.get('native_cursor','0'):
                self.update(native_cursor=page['nextCursor'])
        except (ProtocolError, Invalid, KeyError, TypeError, ValueError):
            # Keep the cursor; don't drop an event or recreate a send on an uncertain
            # response. Online validation expiry remains independent of polling.
            self.qr = None
            self.update(state='disconnected', last_verified=0, detail='开源微信接入响应未通过核验；已暂停本轮处理，请检查服务及账号状态')
            self.next_verify = time.time()+30
            self.next_poll = time.time()+10
            with self.db.tx() as c:
                log(c, 'wechat.connection_error', '开源微信接入异常；未记录原始响应或密钥', 'WARN')
        finally:
            self.lock.release()
