"""Always-on essentials for explicitly enrolled groups; no new group discovery."""
import time
from urllib.parse import urlsplit

from db import log
from integrations import Invalid
from wechat import ACCOUNT


class CoreFeatures:
    def __init__(self, bridge, callback_runtime):
        self.b = bridge
        self.runtime = callback_runtime
        self.next_check = 0
        self.detail = '基础功能默认启用，等待连接检查'
        self.bot_ready = False
        self.receive_prepared = False
        bridge.core_features = self

    def prepare_receive(self):
        if self.receive_prepared:
            return
        # Resolve restart verification and defaults before the first inbox poll.
        if self.b.wechat.profile()['wxid']:
            self.b.wechat.check()
            self.reconcile(force=True)
        self.receive_prepared = True

    def snapshot(self):
        return {'enabled': True, 'bot_ready': self.bot_ready, 'detail': self.detail,
                'file_send': False}

    def reconcile(self, force=False):
        if not force and time.monotonic() < self.next_check:
            return
        self.next_check = time.monotonic() + 2
        b = self.b
        with b.lock, b.connections.lock, b.wechat.lock:
            self.bot_ready = False
            w = b.wechat.profile()
            if w.get('target_kind')=='direct' and not w.get('direct_enabled'):
                self.detail = '此联系人已停止接入'
                return
            if not w['target'] or not w['wxid']:
                self.detail = '基础功能默认启用，等待连接微信并添加群'
                return
            if not b.wechat.snapshot()['connected']:
                self.detail = '基础功能默认启用，等待微信恢复连接'
                return
            # A selected target is the enrollment boundary. Never enable other
            # discovered rooms or a stale binding belonging to another account.
            matched = next((r for r in w['rooms'] if r['id'] == w['target']), None)
            if not matched:
                self.detail = '等待核对已接入群的身份'
                return
            if matched['name'] and matched['name'] != w['expected_group']:
                with b.db.tx() as c:
                    w = b.wechat.profile(c)
                    w['expected_group'] = matched['name']
                    b.wechat.save(w, c)
                    c.execute('UPDATE groups SET name=? WHERE id=? AND account_id=?', (matched['name'], 'wechat:' + w['target'], ACCOUNT))
                    log(c, 'core.group_renamed', f"已同步更新群名称：{matched['name']}")
            gid = 'wechat:' + w['target']
            groups = b.db.rows('SELECT * FROM groups WHERE id=? AND account_id=?', (gid, ACCOUNT))
            if not groups:
                self.detail = '等待恢复已接入的群记录'
                return
            if not groups[0]['enabled'] or not groups[0]['allow_reply'] or not w['receive_enabled']:
                with b.db.tx() as c:
                    group = c.execute('SELECT * FROM groups WHERE id=? AND account_id=?', (gid, ACCOUNT)).fetchone()
                    if not group:
                        self.detail = '等待恢复已接入的群记录'
                        return
                    if not group['enabled'] or not group['allow_reply']:
                        c.execute('UPDATE groups SET enabled=1,allow_reply=1 WHERE id=?', (gid,))
                        log(c, 'core.enabled', '已接入群的基础收发自动启用')
                    if not w['receive_enabled']:
                        w.update(receive_enabled=True, receive_since=time.time())
                        b.wechat.save(w, c)
            context = b.context.profile()
            if not (context['enabled'] and context['documents'] and context['wxid'] == w['wxid'] and context['group_id'] == w['target']):
                b.context.configure(dict(enabled=True, documents=True, group_id=w['target'], confirmed=True))
            media = b.media.profile()
            if not (media['enabled'] and media['wxid'] == w['wxid'] and media['group_id'] == w['target']):
                b.media.configure(dict(enabled=True, group_id=w['target'], confirmed=True))
            connection = b.connections.snapshot()
            if not connection['return_verified']:
                self.detail = '基础收发已就绪，@ 回复等待 Bot 连接验证'
                return
            callback = connection['callback_url']
            if (urlsplit(callback).hostname or '').endswith('.trycloudflare.com'):
                runtime = self.runtime.snapshot()
                if not runtime['running'] or runtime['callback_url'] != callback:
                    self.detail = '基础收发已就绪，@ 回复等待恢复 Bot 回传连接'
                    return
            p = b.profile()
            if not (p['mode'] == 'auto' and p['wxid'] == w['wxid'] and p['group_id'] == w['target'] and p.get('fingerprint') == b.connections.fingerprint()):
                try:
                    b.configure(dict(mode='auto', group_id=w['target'], confirmed=True))
                except Invalid:
                    self.detail = '基础收发已就绪，@ 回复等待 Bot 配置检查通过'
                    return
            self.bot_ready = True
            self.detail = '基础功能已就绪 · @ 自动回复、上下文和媒体无需开关'

    def check_request(self, path, data):
        """Old clients cannot silently restore removed per-feature switches."""
        if path in ('/api/bridge/config', '/api/context/config', '/api/media/config'):
            raise Invalid('该功能是默认启用的基础能力，无需设置开关；请刷新页面')
        if path == '/api/wechat/pause' and not self.b.wechat.pending_login:
            raise Invalid('已接入群的消息接收默认启用，无需单独开关')
        if path == '/api/groups' and data.get('id') == 'wechat:' + self.b.wechat.profile()['target']:
            if data.get('enabled') is not True or data.get('allow_reply') is not True:
                raise Invalid('已接入群的接收与 @ 回复是默认能力')
        if path == '/api/rules':
            rules = self.b.db.rows('SELECT group_id FROM rules WHERE id=?', (data.get('id'),))
            target = 'wechat:' + self.b.wechat.profile()['target']
            if data.get('group_id') == target or any(r['group_id'] == target for r in rules):
                raise Invalid('真实群的 @ 回复默认自动处理，不再设置启停或关键词规则')
