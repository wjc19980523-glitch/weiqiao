"""Documented reference-service adapter; all real sends require a reviewed draft.

HTTP field reference: hp0912/wechat-robot-client ipad.swagger.yml and pkg/robot.
Independent implementation; no protocol implementation, reverse engineering or
third-party source reuse. No requests to the provider's hosted management site.
"""
import base64
import http.client
import json
import re
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from db import now, log
from integrations import Invalid, Unsupported
from service import string, boolean
from wechat_runtime import runtime_secrets, runtime_block

ACCOUNT = 'wechat-pending'
DEFAULT = {'expected_group': '', 'runtime_ready': False, 'state': 'disconnected',
           'detail': '尚未连接微信', 'wxid': '', 'nickname': '', 'last_verified': 0,
           'rooms': [], 'target': '', 'receive_enabled': False, 'receive_since': 0,
           'last_received': '', 'device_id': ''}


class ProtocolError(Invalid):
    pass


def wx_string(value):
    if isinstance(value, dict):
        value = value.get('string')
    return value if isinstance(value, str) else ''


def valid_id(value, group=False):
    pattern = r'[A-Za-z0-9_.-]{1,150}@chatroom' if group else r'[A-Za-z0-9_.-]{1,150}'
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def business_data(value):
    # A bare HTTP 200, Success=true without Code, or malformed JSON is never success.
    if not isinstance(value, dict) or type(value.get('Code')) is not int or value['Code'] != 0 or value.get('Success') is False:
        msg = value.get('Message', '') if isinstance(value, dict) else ''
        if isinstance(msg, str) and any(word in msg for word in ('授权', '付费', '激活', 'license')):
            raise ProtocolError('协议服务要求授权或激活；已停止，请先确认使用条件与费用')
        raise ProtocolError('协议服务拒绝请求或返回格式不兼容；未把请求记为成功')
    data = value.get('Data')
    if isinstance(data, dict):
        base = data.get('BaseResponse', data.get('baseResponse'))
        ret = base.get('ret', base.get('Ret')) if isinstance(base, dict) else None
        if base is not None and (type(ret) is not int or ret != 0):
            raise ProtocolError('微信服务返回失败状态')
    return data


class ReferenceAdapter:
    capabilities = {'text': True, 'image': False, 'voice': False}

    def __init__(self, data_dir):
        self.data_dir = data_dir

    def request(self, path, body=None):
        try:
            token = runtime_secrets(self.data_dir).get('gateway', '')
        except (OSError, ValueError):
            token = ''
        if not token:
            raise ProtocolError('微信服务尚未准备，请先启动本地微信接入服务')
        # Fixed loopback destination; no configurable arbitrary internal URL, DNS,
        # redirect or environment proxy. The gateway also limits upstream routes.
        connection = http.client.HTTPConnection('127.0.0.1', 18767, timeout=24)
        try:
            headers = {'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'}
            connection.request('GET' if body is None else 'POST', path,
                               None if body is None else json.dumps(body).encode(), headers)
            response = connection.getresponse()
            raw = response.read(2 * 1024 * 1024 + 1)
            if response.status != 200 or len(raw) > 2 * 1024 * 1024:
                raise ProtocolError('微信接入网关未就绪或鉴权失败；未连接微信')
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise ValueError()
            return result
        except ProtocolError:
            raise
        except (OSError, ValueError, http.client.HTTPException):
            raise ProtocolError('无法连接本地微信接入服务；请检查服务运行状态') from None
        finally:
            connection.close()

    def health(self):
        reason = runtime_block(self.data_dir)
        if reason:
            raise ProtocolError(reason)
        result = self.request('/health')
        if result.get('gateway') != 'wechat-local-console/1' or result.get('protocol_reachable') is not True:
            raise ProtocolError('网关可访问，但微信协议服务尚未就绪')
        return True

    def call(self, path, body=None, query=None):
        return business_data(self.request('/call', {'path': path, 'body': body or {}, 'query': query or {}}))

    def profile(self, wxid):
        data = self.call('/User/GetContractProfile', query={'wxid': wxid})
        info = data.get('UserInfo', {}) if isinstance(data, dict) else {}
        if wx_string(info.get('UserName')) != wxid:
            raise ProtocolError('账号在线核验失败；没有确认登录成功')
        return wx_string(info.get('NickName'))[:80] or wxid

    def send(self, kind, wxid, target, text):
        if kind != 'text':
            raise Unsupported('真实适配器目前仅支持经确认的文字发送；不支持 ' + str(kind))
        result = self.call('/Msg/SendTxt', {'Wxid': wxid, 'ToWxid': target,
                                          'Content': text, 'Type': 1, 'At': ''})
        ret = result.get('ret', result.get('Ret')) if isinstance(result, dict) else None
        if type(ret) is not int or ret != 0:
            raise ProtocolError('未收到明确的发送成功回执；请在微信核对，勿立即重发')
        items = result.get('List')
        if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
            raise ProtocolError('发送回执格式未确认；请在微信核对，勿立即重发')
        item = items[0]
        receiver = wx_string(item.get('ToUsetName'))
        msg_id = item.get('NewMsgId') or item.get('MsgId')
        if type(item.get('Ret')) is not int or item['Ret'] != 0 or type(msg_id) not in (int, str) or not re.fullmatch(r'[0-9]{1,30}', str(msg_id)) or int(msg_id) <= 0 or (receiver and receiver != target):
            raise ProtocolError('未收到目标群的明确成功回执；请在微信核对')
        return str(msg_id)


def normalize_message(item, wxid, target, since):
    """Keep only newly received messages from the explicitly selected real group."""
    if not isinstance(item, dict):
        raise Invalid('消息格式错误')
    source, receiver = wx_string(item.get('FromUserName')), wx_string(item.get('ToUserName'))
    own = source == wxid
    if (receiver if own else source) != target:
        return None
    created = item.get('CreateTime')
    if type(created) is not int or created < since or created > time.time() + 300:
        return None
    message_id = item.get('NewMsgId') or item.get('MsgId')
    if type(message_id) not in (str, int) or not re.fullmatch(r'[0-9]{1,30}', str(message_id)) or int(message_id) <= 0:
        raise Invalid('消息缺少可靠 ID，拒绝入库')
    text = wx_string(item.get('Content'))
    sender = wxid
    if not own:
        sender, separator, text = text.partition(':\n')
        if not separator or not valid_id(sender):
            raise Invalid('群消息缺少可靠发送人，拒绝入库')
    own = own or sender == wxid
    mentioned = False
    xml = item.get('MsgSource', '')
    if isinstance(xml, str) and len(xml) <= 16000 and '<!DOCTYPE' not in xml.upper() and '<!ENTITY' not in xml.upper():
        try:
            root = ET.fromstring(xml)
            at = root.findtext('.//atuserlist') or ''
            mentioned = wxid in [x.strip() for x in at.split(',')]
        except ET.ParseError:
            pass
    kind = {1: 'text', 3: 'image', 34: 'voice'}.get(item.get('MsgType'))
    if not kind:
        return None
    # Never persist media XML containing remote URLs or media decryption keys.
    if kind != 'text':
        text = {'image': '【图片消息：未下载】', 'voice': '【语音消息：未转录】'}[kind]
    if len(text) > 8000:
        raise Invalid('文字消息超出存储上限')
    return {'account_id': ACCOUNT, 'group_id': 'wechat:' + target, 'external_id': str(message_id),
            'sender_id': sender, 'type': kind, 'text': text, 'mentioned': mentioned,
            'is_self': own, 'origin': 'bot' if own else 'user',
            'timestamp': datetime.fromtimestamp(created, timezone.utc).isoformat(timespec='seconds')}


class WeChatConnection:
    adapter_kind = 'reference'

    def runtime_block_reason(self):
        return runtime_block(Path(self.db.path).parent)

    def __init__(self, store, service, adapter=None):
        self.db, self.service = store, service
        self.adapter = adapter or ReferenceAdapter(Path(store.path).parent)
        self.lock = threading.RLock()
        self.qr = None
        self.next_poll = 0
        self.next_verify = 0
        with store.tx() as c:
            c.executescript('''
                CREATE TABLE IF NOT EXISTS wechat_profile(id INTEGER PRIMARY KEY CHECK(id=1),value TEXT);
                CREATE TABLE IF NOT EXISTS wechat_drafts(id TEXT PRIMARY KEY,wxid TEXT,group_id TEXT,
                    text TEXT,state TEXT,external_id TEXT,detail TEXT,created_at TEXT,updated_at TEXT);
            ''')
            c.execute('INSERT OR IGNORE INTO wechat_profile VALUES(1,?)', (json.dumps(DEFAULT),))
            c.execute("UPDATE wechat_drafts SET state='uncertain',detail='发送期间服务重启，请先到微信核对，系统不会重发' WHERE state='sending'")
            p = self.profile(c)
            p.update(runtime_ready=False, last_verified=0, state='checking' if p['wxid'] else 'disconnected',
                     detail='服务重启，等待重新核验在线状态' if p['wxid'] else '尚未登录微信')
            blocked = self.runtime_block_reason()
            if blocked:
                p.update(state='blocked', detail=blocked)
            self.save(p, c)

    def profile(self, c=None):
        row = c.execute('SELECT value FROM wechat_profile WHERE id=1').fetchone() if c else self.db.rows('SELECT value FROM wechat_profile WHERE id=1')[0]
        return {**DEFAULT, **json.loads(row['value'])}

    def save(self, p, c):
        c.execute('UPDATE wechat_profile SET value=? WHERE id=1', (json.dumps(p, ensure_ascii=False),))
        status = '已连接 · 仅接收目标群' if p['state'] == 'online' and p['receive_enabled'] else (
                 '已连接 · 接收未开启' if p['state'] == 'online' else '未连接' if not p['wxid'] else '未连接 · ' + p['detail'][:60])
        c.execute('UPDATE accounts SET adapter=?,status=?,self_id=?,name=? WHERE id=?',
                  (self.adapter_kind if p['wxid'] else 'unconfigured', status, p['wxid'], p['nickname'] or '待接入微信小号', ACCOUNT))

    def update(self, **values):
        with self.db.tx() as c:
            p = self.profile(c)
            p.update(values)
            self.save(p, c)
        return p

    def snapshot(self):
        p = self.profile()
        connected = p['state'] == 'online' and time.time() - p['last_verified'] < 90
        public = {k: v for k, v in p.items() if k not in ('device_id',)}
        public.update(connected=connected, adapter_kind=self.adapter_kind, real_send_enabled=False, capabilities=self.adapter.capabilities,
                      drafts=self.db.rows('SELECT * FROM wechat_drafts ORDER BY created_at DESC,rowid DESC LIMIT 20'))
        if not connected and p['state'] == 'online':
            public.update(state='checking', detail='在线核验已过期，等待重新检查')
        qr = self.qr
        public['qr_image'] = qr['image'] if qr and qr['expires'] > time.time() else ''
        public['qr_expires'] = int(qr['expires']) if qr else 0
        return public

    def configure(self, d):
        if set(d) != {'expected_group'}:
            raise Invalid('目标群配置只接受 expected_group')
        name = string(d, 'expected_group', 80).strip()
        with self.lock:
            p = self.profile()
            if p['expected_group'] != name:
                self.update(expected_group=name, target='', receive_enabled=False, receive_since=0)
                with self.db.tx() as c:
                    c.execute('UPDATE groups SET enabled=0,allow_reply=0,daily=0 WHERE account_id=?', (ACCOUNT,))
                    log(c, 'wechat.target_configured', '目标群名称已设置；尚未选择真实群 ID')
        return self.snapshot()

    def check(self):
        with self.lock:
            try:
                self.adapter.health()
                p = self.profile()
                if p['wxid']:
                    nickname = self.adapter.profile(p['wxid'])
                    self.update(runtime_ready=True, state='online', nickname=nickname,
                                last_verified=time.time(), detail='账号在线状态已核验')
                else:
                    self.update(runtime_ready=True, detail='本地服务已就绪，微信尚未登录')
            except ProtocolError as e:
                blocked = bool(self.runtime_block_reason())
                self.update(runtime_ready=False, state='blocked' if blocked else 'disconnected', last_verified=0, detail=str(e))
            self.next_verify = time.time() + 30
        return self.snapshot()

    def start_login(self, d):
        if set(d) != {'confirmed'}:
            raise Invalid('登录请求字段无效')
        if not boolean(d, 'confirmed'):
            raise Invalid('申请真实登录二维码前，需要明确确认使用专用小号登录')
        with self.lock:
            p = self.profile()
            if p['wxid']:
                raise Invalid('此实例已绑定小号，请检查在线状态；不会自动切换账号或退出已有登录')
            if not p['expected_group']:
                raise Invalid('请先填写目标群名称')
            if self.qr and self.qr['expires'] > time.time():
                return self.snapshot()
            self.adapter.health()
            device = p['device_id'] or uuid.uuid4().hex
            self.update(device_id=device, runtime_ready=True)
            data = self.adapter.call('/Login/LoginGetQR', {'DeviceID': device, 'DeviceName': 'Local WeChat Console',
                                                          'LoginType': 'ipad', 'Proxy': {'ProxyIp': '', 'ProxyUser': '', 'ProxyPassword': ''}})
            if not isinstance(data, dict) or not isinstance(data.get('Uuid'), str) or not 1 <= len(data['Uuid']) <= 200:
                raise ProtocolError('协议服务未返回有效二维码标识；未登录')
            raw = data.get('QRCodeBase64', '')
            if not isinstance(raw, str) or len(raw) > 400000:
                raise ProtocolError('二维码数据格式不兼容；未登录')
            if raw.startswith('data:image/png;base64,') or raw.startswith('data:image/jpeg;base64,'):
                raw = raw.split(',', 1)[1]
            try:
                binary = base64.b64decode(raw, validate=True)
                mime = 'png' if binary.startswith(b'\x89PNG\r\n\x1a\n') else 'jpeg' if binary.startswith(b'\xff\xd8\xff') else ''
                if not mime:
                    raise ValueError()
            except (ValueError, TypeError):
                raise ProtocolError('协议未提供可展示的真实二维码图片；需核实版本，不生成替代二维码') from None
            self.qr = {'uuid': data['Uuid'], 'image': 'data:image/' + mime + ';base64,' + raw, 'expires': time.time() + 180}
            self.update(state='waiting_scan', detail='请用专用小号扫码并在手机确认；尚未登录', last_verified=0)
            with self.db.tx() as c:
                log(c, 'wechat.login_requested', '管理员确认后申请二维码；没有自动登录或同步历史消息')
            self.next_poll = time.time() + 3
        return self.snapshot()

    def poll_login(self):
        if not self.qr:
            return
        if self.qr['expires'] < time.time():
            self.qr = None
            self.update(state='disconnected', detail='二维码等待时间已结束；尚未登录')
            return
        result = self.adapter.call('/Login/LoginCheckQR', query={'uuid': self.qr['uuid']})
        if isinstance(result, str) or (isinstance(result, dict) and result.get('ticket')):
            self.qr = None
            self.update(state='verification_required', detail='微信要求额外安全认证；已停止自动流程，未调用第三方认证服务')
            return
        if not isinstance(result, dict):
            raise ProtocolError('登录状态返回格式不兼容；没有确认登录')
        account = result.get('acctSectResp') or {}
        wxid = account.get('userName') if isinstance(account, dict) else ''
        if wxid:
            if not valid_id(wxid):
                raise ProtocolError('账号标识格式无法核实')
            nickname = self.adapter.profile(wxid)
            self.qr = None
            self.update(wxid=wxid, nickname=nickname, state='online', last_verified=time.time(),
                        detail='已核验真实登录；请选择目标群，尚未开启消息接收', receive_enabled=False)
            with self.db.tx() as c:
                log(c, 'wechat.login_verified', '真实账号信息核验成功；自动聊天与发送仍关闭')
            self.next_verify = time.time() + 30

    def sync_groups(self):
        with self.lock:
            p = self.profile()
            if not self.snapshot()['connected']:
                raise Invalid('请先完成真实登录并检查在线状态')
            self.adapter.profile(p['wxid'])
            ids, wx_seq, room_seq, seen = [], 0, 0, set()
            for _ in range(20):
                result = self.adapter.call('/Friend/GetContractList', {'Wxid': p['wxid'],
                    'CurrentWxcontactSeq': wx_seq, 'CurrentChatRoomContactSeq': room_seq})
                values = result.get('ContactUsernameList') if isinstance(result, dict) else None
                if not isinstance(values, list):
                    raise ProtocolError('通讯录返回格式不兼容；未伪造群列表')
                ids.extend(x for x in values if valid_id(x, group=True))
                if result.get('CountinueFlag', 0) == 0:
                    break
                wx_seq, room_seq = result.get('CurrentWxcontactSeq'), result.get('CurrentChatRoomContactSeq')
                if type(wx_seq) is not int or type(room_seq) is not int or (wx_seq, room_seq) in seen:
                    raise ProtocolError('通讯录分页未推进；请核实接口版本')
                seen.add((wx_seq, room_seq))
            else:
                raise ProtocolError('通讯录分页超过上限，未把部分结果当成完整群列表')
            ids = list(dict.fromkeys(ids))
            if len(ids) > 1000:
                raise Invalid('群数量超出当前支持范围，请缩小账号范围')
            rooms = []
            for offset in range(0, len(ids), 20):
                batch = ids[offset:offset + 20]
                result = self.adapter.call('/Friend/GetContractDetail', {'Wxid': p['wxid'], 'Towxids': ','.join(batch), 'ChatRoom': ''})
                contacts = result.get('ContactList') if isinstance(result, dict) else None
                if not isinstance(contacts, list):
                    raise ProtocolError('群详情返回格式不兼容')
                for item in contacts:
                    if not isinstance(item, dict):
                        continue
                    gid, name = wx_string(item.get('UserName')), wx_string(item.get('NickName'))
                    if gid in batch and name:
                        rooms.append({'id': gid, 'local_id': 'wechat:' + gid, 'name': name[:80]})
            with self.db.tx() as c:
                for room in rooms:
                    c.execute('INSERT INTO groups VALUES(?,?,?,?,0,0,0) ON CONFLICT(id) DO UPDATE SET name=excluded.name',
                              (room['local_id'], ACCOUNT, room['name'], 0))
                p = self.profile(c)
                p.update(rooms=rooms, last_verified=time.time())
                if not any(x['id'] == p['target'] and x['name'] == p['expected_group'] for x in rooms):
                    p.update(target='', receive_enabled=False)
                self.save(p, c)
                log(c, 'wechat.groups_synced', '真实群元数据已同步；未读取历史聊天')
        return self.snapshot()

    def select_group(self, d):
        if set(d) != {'confirmed', 'group_id'}:
            raise Invalid('群确认请求字段无效')
        if not boolean(d, 'confirmed'):
            raise Invalid('请确认目标群名称和实际群 ID，并授权只接收该群的新消息')
        gid = string(d, 'group_id')
        with self.lock:
            p = self.profile()
            if not self.snapshot()['connected']:
                raise Invalid('账号未连接')
            room = next((r for r in p['rooms'] if r['id'] == gid and r['name'] == p['expected_group']), None)
            if not room:
                raise Invalid('请选择同步列表中与目标群名称一致的真实群')
            with self.db.tx() as c:
                p = self.profile(c)
                p.update(target=gid, receive_enabled=True, receive_since=int(time.time()), detail='仅接收已选目标群的新消息')
                c.execute('UPDATE groups SET enabled=0,allow_reply=0,daily=0 WHERE account_id=?', (ACCOUNT,))
                c.execute('UPDATE groups SET enabled=1,daily=1 WHERE id=? AND account_id=?', (room['local_id'], ACCOUNT))
                self.save(p, c)
                log(c, 'wechat.group_selected', '目标群 ID 已确认；开始接收新消息')
        return self.snapshot()

    def pause(self):
        with self.lock:
            self.qr = None
            online = self.snapshot()['connected']
            self.update(receive_enabled=False, state='online' if online else 'disconnected',
                        detail='已暂停接收；不退出手机账号，也不发送消息')
        return self.snapshot()

    def create_draft(self, d):
        if set(d) != {'text'}:
            raise Invalid('草稿只接受 text；目标群由已确认设置确定')
        text = string(d, 'text', 2000).strip()
        with self.lock:
            p = self.profile()
            if not self.snapshot()['connected'] or not p['target'] or not p['receive_enabled']:
                raise Invalid('请先登录并确认目标群')
            draft = str(uuid.uuid4())
            with self.db.tx() as c:
                c.execute('INSERT INTO wechat_drafts VALUES(?,?,?,?,?,?,?,?,?)',
                          (draft, p['wxid'], p['target'], text, 'draft', '', '草稿，尚未发送', now(), now()))
                log(c, 'wechat.draft_created', '已生成单条测试文字草稿，未发送')
        return self.snapshot()

    def send_draft(self, d):
        if set(d) != {'id', 'confirmed'}:
            raise Invalid('发送确认请求字段无效')
        if not boolean(d, 'confirmed'):
            raise Invalid('真实发送需要逐条确认目标群和草稿内容')
        draft_id = string(d, 'id', 40)
        with self.lock:
            p = self.profile()
            with self.db.tx() as c:
                draft = c.execute('SELECT * FROM wechat_drafts WHERE id=?', (draft_id,)).fetchone()
                if not draft:
                    raise Invalid('草稿不存在')
                if draft['state'] != 'draft':
                    return {'duplicate': True, 'state': draft['state']}
                if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='real_bot_jobs'").fetchone():
                    report=c.execute("SELECT 1 FROM real_bot_jobs WHERE id=? AND kind IN ('report_daily','report_weekly')",(draft_id,)).fetchone()
                    if report:raise Invalid('日报周报只发送图片；旧文字草稿保留供查看，不发送')
                if not self.snapshot()['connected'] or not p['receive_enabled'] or draft['wxid'] != p['wxid'] or draft['group_id'] != p['target']:
                    raise Invalid('账号或目标群已变化，请重新创建草稿')
                if time.time() - datetime.fromisoformat(draft['created_at']).timestamp() > 600:
                    raise Invalid('草稿超过 10 分钟，请重新创建并核对')
                group = c.execute('SELECT * FROM groups WHERE id=? AND account_id=?', ('wechat:' + p['target'], ACCOUNT)).fetchone()
                if not group or not group['enabled']:
                    raise Invalid('目标群已停用')
                c.execute("UPDATE wechat_drafts SET state='sending',detail='管理员已逐条确认，正在发送',updated_at=? WHERE id=?", (now(), draft_id))
                log(c, 'wechat.send_confirmed', '单条草稿获管理员明确确认；自动发送开关保持关闭')
            try:
                external_id = self.send_text(draft, p)
            except Exception:
                # There is no documented provider idempotency guarantee. Never retry.
                with self.db.tx() as c:
                    c.execute("UPDATE wechat_drafts SET state='uncertain',detail='未取得明确回执，请先在微信核对；系统不会重发',updated_at=? WHERE id=?", (now(), draft_id))
                    log(c, 'wechat.send_uncertain', '单条发送结果未确认，不自动重试', 'WARN')
                return {'state': 'uncertain', 'duplicate': False}
            with self.db.tx() as c:
                c.execute("UPDATE wechat_drafts SET state='sent',external_id=?,detail='协议服务已返回明确成功回执',updated_at=? WHERE id=?", (external_id, now(), draft_id))
                c.execute('INSERT OR IGNORE INTO messages(external_id,account_id,group_id,sender_id,type,text,mentioned,is_self,origin,direction,status,timestamp,received_at,correlation_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                          (external_id, ACCOUNT, 'wechat:' + p['target'], p['wxid'], 'text', draft['text'], 0, 1, 'bot', 'out', 'sent', now(), now(), draft_id))
                if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wechat_draft_quotes'").fetchone():
                    quote=c.execute('SELECT server_id FROM wechat_draft_quotes WHERE draft_id=?',(draft_id,)).fetchone()
                    if quote:
                        message=c.execute('SELECT id FROM messages WHERE external_id=? AND account_id=? AND group_id=?',
                            (external_id,ACCOUNT,'wechat:'+p['target'])).fetchone()
                        c.execute('INSERT OR IGNORE INTO native_message_refs VALUES(?,?,?)',(message[0],'',quote[0]))
                log(c, 'wechat.sent', '收到单条文字发送成功回执')
            return {'state': 'sent', 'duplicate': False}

    def send_text(self, draft, profile):
        return self.adapter.send('text', profile['wxid'], profile['target'], draft['text'])

    def tick(self):
        if time.time() < self.next_poll or not self.lock.acquire(blocking=False):
            return
        try:
            self.next_poll = time.time() + 3
            if self.qr:
                self.poll_login()
                return
            p = self.profile()
            if not p['wxid']:
                return
            if time.time() >= self.next_verify:
                self.check()
                p = self.profile()
            if not self.snapshot()['connected'] or not p['receive_enabled'] or not p['target']:
                return
            groups = self.db.rows('SELECT enabled FROM groups WHERE id=? AND account_id=?', ('wechat:' + p['target'], ACCOUNT))
            if not groups or not groups[0]['enabled']:
                return
            result = self.adapter.call('/Msg/Sync', {'Wxid': p['wxid'], 'Scene': 0, 'Synckey': ''})
            items = result.get('AddMsgs') if isinstance(result, dict) else None
            if not isinstance(items, list) or len(items) > 2000:
                raise ProtocolError('消息同步格式不兼容；已停止本次接收')
            for item in items:
                try:
                    normalized = normalize_message(item, p['wxid'], p['target'], p['receive_since'])
                    if normalized:
                        received = self.service.incoming(normalized, trusted_reference=True)
                        if not received['duplicate']:
                            self.update(last_received=now())
                except Invalid:
                    with self.db.tx() as c:
                        log(c, 'wechat.message_rejected', '目标群消息字段未通过校验；未记录原始载荷', 'WARN')
            self.update(last_verified=time.time())
        except ProtocolError as e:
            self.qr = None
            self.update(state='disconnected', last_verified=0, detail=str(e))
            self.next_verify = time.time() + 30
            self.next_poll = time.time() + 10
            with self.db.tx() as c:
                log(c, 'wechat.connection_error', str(e), 'WARN')
        finally:
            self.lock.release()
