"""Independent client for agent-wechat v2.5.0's published HTTP contract.

Reference: thisnick/agent-wechat, ce5c0687c0e99e3f93fd85266baa3fad26d63a11.
This module implements no WeChat protocol. Reading health/account never logs in.
The controller owns explicit login/send approval, target selection and persistence.
"""
import http.client
import hashlib
import json
import math
from pathlib import Path
import re
import secrets
import time
from datetime import datetime, timezone
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

from integrations import Invalid, Unsupported
from wechat import ACCOUNT, ProtocolError, valid_id

NATIVE_ACCOUNT = 'console-test'
PREFIX = '/v1/accounts/' + NATIVE_ACCOUNT
MAX_RESPONSE = 2 * 1024 * 1024
VERSION = '2.5.0'
SAFE_ERRORS = {'invalid_request', 'account_alias_conflict', 'not_found', 'unauthorized', 'forbidden', 'event_cursor_expired',
               'cursor_expired', 'pagination_cursor_expired', 'invalid_cursor',
               'login_challenge_superseded', 'operation_cannot_cancel',
               'idempotency_conflict', 'account_not_found'}
OP_STATES = {'starting', 'resuming', 'authenticating', 'queued', 'running', 'succeeded', 'failed', 'cancelled',
             'awaiting_scan', 'awaiting_approval', 'needs_review', 'needs_login',
             'expired', 'rejected'}


def _string(value, maximum=512):
    return (isinstance(value, str) and 0 < len(value) <= maximum
            and all(ord(c) >= 32 and ord(c) != 127 for c in value))


def _segment(value):
    if not _string(value) or value in ('.', '..'):
        raise Invalid('本地接入资源 ID 无效')
    return quote(value, safe='')


def _decimal(value, maximum=(1 << 64) - 1, zero=False):
    return (isinstance(value, str) and re.fullmatch(r'0|[1-9][0-9]{0,19}', value) is not None
            and (0 if zero else 1) <= int(value) <= maximum)


def _cursor(value):
    if not _decimal(value, (1 << 63) - 1, zero=True):
        raise Invalid('事件游标无效；不能自动重置后跳过消息')
    return value


def _json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate field')
        result[key] = value
    return result


def _json_load(data):
    def bad_constant(_value):
        raise ValueError('nonfinite value')
    return json.loads(data.decode('utf-8'), object_pairs_hook=_json_object,
                      parse_constant=bad_constant)


def _operation(value, expected=None, kind=None):
    if (not isinstance(value, dict) or value.get('accountId') != NATIVE_ACCOUNT
            or not _string(value.get('id')) or (expected is not None and value['id'] != expected)
            or value.get('kind') not in ('login', 'metadata', 'sync') or (kind is not None and value.get('kind') != kind)
            or not isinstance(value.get('state'), str) or value['state'] not in OP_STATES
            or not isinstance(value.get('result'), dict)):
        raise ProtocolError('登录任务回执格式不匹配；尚未确认微信在线')
    result = value['result']
    safe = {}
    if type(result.get('qrGeneration')) is int and 0 <= result['qrGeneration'] <= (1 << 32):
        safe['qrGeneration'] = result['qrGeneration']
    if type(result.get('qrAvailable')) is bool:
        safe['qrAvailable'] = result['qrAvailable']
    expiry = result.get('expiresAt')
    if (type(expiry) is int and 0 < expiry < (1 << 53)) or (_string(expiry, 64) and re.fullmatch(r'[0-9TZ+:.\-]+', expiry)):
        safe['expiresAt'] = expiry
    if isinstance(result.get('errorCode'), str) and result['errorCode'] in SAFE_ERRORS | {'timeout', 'login_rejected', 'login_expired', 'needs_login'}:
        safe['errorCode'] = result['errorCode']
    for name in ('complete', 'catalogComplete', 'resumeAvailable'):
        if type(result.get(name)) is bool:
            safe[name] = result[name]
    for name in ('failedItems', 'unavailableCount'):
        if type(result.get(name)) is int and 0 <= result[name] < (1 << 32):
            safe[name] = result[name]
    if result.get('profileProjection') in ('complete', 'partial', 'pending', 'failed'):
        safe['profileProjection'] = result['profileProjection']
    # Never return challenge tokens, raw protocol failures or arbitrary result keys.
    challenge = result.get('lanChallenge')
    if isinstance(challenge, dict):
        challenge = challenge.get('state')
    if isinstance(challenge, str) and challenge in {'pending', 'requested', 'awaiting_approval', 'confirmed', 'rejected', 'expired', 'unavailable'}:
        safe['lanChallenge'] = challenge
    return {'id': value['id'], 'accountId': NATIVE_ACCOUNT, 'kind': value['kind'],
            'state': value['state'], 'result': safe}


class AgentWeChatAdapter:
    capabilities = {'text': True, 'image': True, 'voice': True}
    poll_attempts = 60
    poll_delay = 0.25

    def __init__(self, data_dir):
        self.data_dir = Path(data_dir)

    @staticmethod
    def _route(method, path, raw):
        if method not in {'GET', 'POST', 'DELETE'} or not isinstance(path, str) or len(path) > 4096:
            raise Invalid('不支持的本地接入请求')
        parts = urlsplit(path)
        if parts.scheme or parts.netloc or parts.fragment or not path.startswith('/') or any(ord(c) < 32 for c in path):
            raise Invalid('接入地址必须是固定本机服务的相对路径')
        route = parts.path
        pairs = parse_qsl(parts.query, keep_blank_values=True)
        query = dict(pairs)
        if len(query) != len(pairs):
            raise Invalid('接入查询参数重复')
        segment = r'[A-Za-z0-9_.~%\-]{1,1536}'
        qr = re.fullmatch(re.escape(PREFIX) + r'/operations/' + segment + r'/qr', route) is not None
        content_route = re.fullmatch(re.escape(PREFIX) + r'/media/' + segment + r'/content', route) is not None
        avatar_route = re.fullmatch(re.escape(PREFIX) + r'/avatars/' + segment, route) is not None
        allowed = False
        if method == 'GET':
            allowed = route in {'/v1/status', '/v1/accounts', PREFIX, PREFIX + '/capabilities'}
            if route == PREFIX + '/groups':
                allowed = set(query) <= {'cursor', 'limit'} and query.get('limit') == '200'
                if 'cursor' in query and not _string(query['cursor'], 1024):
                    allowed = False
            elif re.fullmatch(re.escape(PREFIX) + r'/groups/' + segment + r'/members', route):
                allowed = set(query) <= {'cursor', 'limit'} and query.get('limit') == '200'
                if 'cursor' in query and not _string(query['cursor'], 1024):
                    allowed = False
            elif route == PREFIX + '/contacts':
                allowed = set(query)<= {'search','limit'} and query.get('limit')=='50' and _string(query.get('search'),256) and len(query['search'].encode('utf-8'))<=256
            elif re.fullmatch(re.escape(PREFIX)+r'/contacts/'+segment,route):
                allowed = not query
            elif route == PREFIX + '/events':
                allowed = set(query) == {'after', 'limit'} and query.get('limit') == '200'
                if allowed:
                    _cursor(query['after'])
            elif qr:
                allowed = set(query) == {'generation'} and re.fullmatch(r'[0-9]{1,10}', query['generation']) is not None
            elif content_route or avatar_route or re.fullmatch(re.escape(PREFIX)+r'/messages/'+segment+r'/media',route):
                allowed = not query
            elif re.fullmatch(re.escape(PREFIX) + r'/(?:operations|messages|sends|jobs)/' + segment, route):
                allowed = not query
            elif query:
                allowed = False
        elif method == 'POST':
            allowed = route in {'/v1/accounts', PREFIX + '/login-attempts', PREFIX + '/sends', PREFIX + '/group-sync', PREFIX + '/uploads'} and not query
            if re.fullmatch(re.escape(PREFIX)+r'/groups/'+segment+r'/members/refresh',route):allowed=not query
            if re.fullmatch(re.escape(PREFIX)+r'/avatars/'+segment+r'/refresh',route):allowed=not query
            if re.fullmatch(re.escape(PREFIX)+r'/messages/'+segment+r'/media-transfers',route):allowed=not query
            if re.fullmatch(re.escape(PREFIX)+r'/jobs/'+segment+r'/(?:retry|cancel)',route):allowed=not query
        elif method == 'DELETE':
            allowed = re.fullmatch(re.escape(PREFIX) + r'/operations/' + segment, route) is not None and not query
        if not allowed or (raw and not (method == 'GET' and ((raw is True and qr) or (raw=='file' and content_route) or (raw=='avatar' and avatar_route)))):
            raise Invalid('本地接入路径未列入允许范围')

    def request(self, method, path, body=None, key=None, raw=False, image=None, media=None):
        self._route(method, path, raw)
        if media is not None:
            from media_bytes import inspect_media
            if image is not None or method!='POST' or path!=PREFIX+'/uploads' or body is not None:raise Invalid('媒体上传请求无效')
            inspect_media(media['data'],media['mime'],media['kind'])
        if image is not None and (method != 'POST' or path != PREFIX + '/uploads' or body is not None
                or not isinstance(image, bytes) or not image.startswith(b'\xff\xd8') or len(image) > 10*1024*1024):
            raise Invalid('仅允许上传平台生成的 JPEG 周报')
        if path == PREFIX + '/uploads' and image is None and media is None:
            raise Invalid('上传接口需要图片或音频内容')
        if key is not None and (not _string(key, 200) or re.fullmatch(r'[A-Za-z0-9._:\-]{8,200}', key) is None):
            raise Invalid('幂等键无效')
        if method == 'POST' and path in {PREFIX + '/login-attempts', PREFIX + '/sends'} and key is None:
            raise Invalid('登录和发送必须提供稳定幂等键')
        if method == 'GET' and body is not None:
            raise Invalid('只读请求不能携带操作正文')
        try:
            token_path = self.data_dir / 'agent-wechat' / 'api-token'
            with token_path.open('rb') as handle:
                token = handle.read(1025).decode('ascii').strip()
            if not 24 <= len(token) <= 1024 or re.fullmatch(r'[!-~]+', token) is None:
                raise ValueError()
        except (OSError, UnicodeError, ValueError):
            raise ProtocolError('本地 Agent WeChat 凭据尚未就绪；请先启动本项目接入服务') from None
        try:
            payload = None if body is None else json.dumps(body, ensure_ascii=False, allow_nan=False).encode('utf-8')
        except (TypeError, ValueError):
            raise Invalid('接入请求正文不是有效 JSON') from None
        if payload is not None and len(payload) > 64 * 1024:
            raise Invalid('接入请求正文过大')
        boundary = 'WechatReport' + secrets.token_hex(20)
        if image is not None:
            payload = (('--'+boundary+'\r\nContent-Disposition: form-data; name="file"; filename="weekly-report.jpg"\r\n'
                        'Content-Type: image/jpeg\r\n\r\n').encode() + image + ('\r\n--'+boundary+'--\r\n').encode())
        if media is not None:
            from media_bytes import TYPES
            payload=(('--'+boundary+'\r\nContent-Disposition: form-data; name="file"; filename="reply.'+TYPES[media['mime']][1]+'"\r\nContent-Type: '+media['mime']+'\r\n\r\n').encode()+media['data']+('\r\n--'+boundary+'--\r\n').encode())
        # Direct HTTPConnection has no environment proxy, DNS host choice or redirects.
        connection = http.client.HTTPConnection('127.0.0.1', 18768, timeout=5)
        headers = {'Authorization': 'Bearer ' + token, 'Accept': 'image/*' if raw=='avatar' else 'application/octet-stream' if raw=='file' else 'image/png' if raw else 'application/json'}
        if payload is not None:
            headers['Content-Type'] = 'multipart/form-data; boundary='+boundary if image is not None or media is not None else 'application/json'
        if key is not None:
            headers['Idempotency-Key'] = key
        try:
            connection.request(method, path, payload, headers)
            response = connection.getresponse()
            limit=60*1024*1024 if raw=='file' else MAX_RESPONSE
            content = response.read(limit + 1)
            if len(content) > limit:
                raise ProtocolError('本地接入响应超出大小上限')
            if response.status not in {200, 201, 202}:
                error = ProtocolError('本地接入服务拒绝请求或尚未就绪；未把请求记为成功')
                error.status_code = response.status
                error.code = 'request_failed'
                try:
                    parsed = _json_load(content)
                    code = parsed.get('error', {}).get('code')
                    if isinstance(code, str) and code in SAFE_ERRORS:
                        error.code = code
                except (ValueError, AttributeError, TypeError):
                    pass
                if error.code in {'event_cursor_expired', 'cursor_expired', 'pagination_cursor_expired'}:
                    error.args = ('接入服务的事件或分页游标已过期；请检查消息缺口，不会自动导入历史',)
                elif error.code == 'invalid_request':
                    error.args = ('本地接入服务拒绝了请求参数（HTTP 400）；请检查接入版本与参数格式，本次请求未成功',)
                raise error
            content_type = response.getheader('Content-Type', '').split(';', 1)[0].strip().lower()
            if raw=='file':
                if response.status!=200:raise ProtocolError('附件响应不完整')
                return content
            if raw=='avatar':
                if response.status!=200 or not content_type.startswith('image/') or not content:
                    raise ProtocolError('头像响应无效')
                return content
            if raw:
                if content_type != 'image/png' or not content.startswith(b'\x89PNG\r\n\x1a\n') or len(content) < 33:
                    raise ProtocolError('登录二维码不是有效 PNG 响应')
                return content
            if content_type != 'application/json':
                raise ProtocolError('本地接入服务未返回 JSON 契约')
            value = _json_load(content)
            if not isinstance(value, dict):
                raise ValueError()
            return value
        except ProtocolError:
            raise
        except (OSError, ValueError, TypeError, http.client.HTTPException):
            raise ProtocolError('本地接入请求未得到有效回执；请检查服务，勿自动重发操作') from None
        finally:
            connection.close()

    def health(self):
        value = self.request('GET', '/v1/status')
        identity = value.get('version')
        if (value.get('state') != 'ready' or not isinstance(identity, dict)
                or identity.get('product') != 'agent-wechat' or identity.get('backend') != 'native'
                or identity.get('version') != VERSION or type(identity.get('apiVersion')) is not int
                or identity['apiVersion'] != 1 or not isinstance(identity.get('capabilities'), list)
                or not {'native-login', 'events', 'text-send'} <= set(x for x in identity['capabilities'] if isinstance(x, str))):
            raise ProtocolError('本机服务身份或版本不匹配；不能把模拟服务或其他平台当作微信接入')
        return True

    def account(self):
        value = self.request('GET', PREFIX)
        if (value.get('id') != NATIVE_ACCOUNT or type(value.get('authenticated')) is not bool
                or not isinstance(value.get('connection'), str) or value['connection'] not in {'online', 'disconnected', 'reconnecting'}):
            raise ProtocolError('指定小号的连接状态缺失或格式不兼容')
        own = value.get('ownUsername')
        if value['authenticated'] and not valid_id(own):
            raise ProtocolError('账号身份尚未核实，不能确认登录成功')
        if own is not None and not valid_id(own):
            raise ProtocolError('账号身份格式不兼容')
        return {'id': NATIVE_ACCOUNT, 'authenticated': value['authenticated'],
                'connection': value['connection'], 'ownUsername': own,
                'contactSyncReady': value.get('contactSyncReady') is True,
                'alias': value.get('alias') if _string(value.get('alias'), 80) else ''}

    def ensure_account(self):
        value = self.request('GET', '/v1/accounts')
        items = value.get('items')
        if not isinstance(items, list) or any(not isinstance(x, dict) or not _string(x.get('id')) for x in items):
            raise ProtocolError('接入服务的账号列表格式不兼容')
        matches = [x for x in items if x['id'] == NATIVE_ACCOUNT]
        if len(matches) > 1:
            raise ProtocolError('接入服务返回重复账号标识')
        if not matches:
            # v2.5.0 aliases are identifiers: ASCII letters/digits, '-' and '_'.
            # A human display name with spaces is rejected before registration.
            created = self.request('POST', '/v1/accounts', {'id': NATIVE_ACCOUNT, 'alias': 'local-console'})
            if created.get('id') != NATIVE_ACCOUNT:
                raise ProtocolError('新账号标识不匹配；未开始登录')
        return self.account()

    def start_login(self, key):
        return _operation(self.request('POST', PREFIX + '/login-attempts',
                          {'strategy': 'qr', 'allowQr': True, 'timeoutSeconds': 180,
                           'computerName': 'Local WeChat Console'}, key=key), kind='login')

    def operation(self, id):
        return _operation(self.request('GET', PREFIX + '/operations/' + _segment(id)), id)

    def qr(self, id, generation):
        if type(generation) is not int or not 0 <= generation <= (1 << 32):
            raise Invalid('二维码代数无效')
        return self.request('GET', PREFIX + '/operations/' + _segment(id) + '/qr?generation=' + str(generation), raw=True)

    def cancel(self, id):
        return _operation(self.request('DELETE', PREFIX + '/operations/' + _segment(id)), id)

    def groups(self):
        groups, seen, cursors = [], set(), set()
        cursor = None
        for _ in range(20):
            query = {'limit': '200'}
            if cursor is not None:
                query['cursor'] = cursor
            value = self.request('GET', PREFIX + '/groups?' + urlencode(query))
            items = value.get('items')
            if not isinstance(items, list) or len(items) > 200:
                raise ProtocolError('接入服务的群列表格式不兼容')
            for item in items:
                if not isinstance(item, dict) or not valid_id(item.get('id'), group=True):
                    raise ProtocolError('接入服务未返回可核实的真实群 ID')
                if item.get('deleted') is True:
                    continue
                if item.get('roomId') != item['id'] or item['id'] in seen:
                    raise ProtocolError('群列表包含重复或不一致的群 ID')
                seen.add(item['id'])
                if item.get('isInGroup') is False:
                    continue
                name = item.get('name') or item.get('displayName') or item['id']
                if not _string(name, 256):
                    raise ProtocolError('真实群名称格式不兼容')
                groups.append({'id': item['id'], 'name': name})
            if 'nextCursor' not in value:
                raise ProtocolError('群分页缺少游标状态')
            cursor = value['nextCursor']
            if cursor is None:
                return groups
            if not _string(cursor, 1024) or cursor in cursors:
                raise ProtocolError('群列表分页游标无效或重复')
            cursors.add(cursor)
        raise ProtocolError('群列表超过单次读取上限；未把部分列表当作完整同步')

    @staticmethod
    def _valid_member_id(value):
        return (isinstance(value, str) and value != 'notify@all'
                and not value.endswith('@chatroom')
                and re.fullmatch(r'[A-Za-z0-9_.-]{1,150}(?:@[A-Za-z0-9_.-]{1,64})?', value) is not None)

    def group_members(self, room_id):
        if not valid_id(room_id, group=True):
            raise Invalid('群 ID 无效')
        members, seen, cursors = [], set(), set()
        cursor = None
        for _ in range(20):
            query = {'limit': '200'}
            if cursor is not None:
                query['cursor'] = cursor
            value = self.request('GET', PREFIX + '/groups/' + _segment(room_id) + '/members?' + urlencode(query))
            items = value.get('items')
            if not isinstance(items, list) or len(items) > 200:
                raise ProtocolError('群成员列表格式不兼容')
            for item in items:
                if not isinstance(item, dict):
                    raise ProtocolError('群成员条目格式不兼容')
                if item.get('deleted') is True:
                    continue
                uid = item.get('id')
                if not self._valid_member_id(uid) or item.get('username') != uid:
                    raise ProtocolError('群成员身份标识无效')
                if uid in seen:
                    continue
                seen.add(uid)
                name = item.get('mentionName') or item.get('roomDisplayName') or item.get('nickname') or item.get('displayName') or uid
                members.append({'id': uid, 'mention_name': str(name)[:120]})
            if 'nextCursor' not in value:
                raise ProtocolError('群成员分页缺少游标状态')
            cursor = value['nextCursor']
            if cursor is None:
                return members
            if not _string(cursor, 1024) or cursor in cursors:
                raise ProtocolError('群成员分页游标无效或重复')
            cursors.add(cursor)
        raise ProtocolError('群成员列表超过单次读取上限')

    def refresh_group_members(self, room_id):
        if not valid_id(room_id, group=True):
            raise Invalid('群 ID 无效')
        return self.request('POST', PREFIX + '/groups/' + _segment(room_id) + '/members/refresh', {})

    def member_avatar(self, member_id, room_id='', *, refresh=True):
        if not self._valid_member_id(member_id):
            return None
        path = PREFIX + '/avatars/' + _segment(member_id)
        try:
            return self.request('GET', path, raw='avatar')
        except (ProtocolError, Invalid):
            if not refresh:
                return None
        try:
            body = {'roomId': room_id} if room_id and valid_id(room_id, group=True) else {}
            op = self.request('POST', path + '/refresh', body)
            op_id = op.get('id') if isinstance(op, dict) else None
            if _string(op_id):
                for _ in range(12):
                    status = self.request('GET', PREFIX + '/operations/' + _segment(op_id))
                    if status.get('state') not in ('queued', 'running', 'starting', 'pending'):
                        break
                    time.sleep(0.25)
            return self.request('GET', path, raw='avatar')
        except (ProtocolError, Invalid):
            return None

    @staticmethod
    def contact_record(item):
        if not isinstance(item,dict) or not valid_id(item.get('id')) or item.get('username')!=item['id']:
            raise ProtocolError('联系人身份字段不匹配')
        if item.get('deleted') is True:raise Invalid('联系人已从本机记录移除')
        identity=item['id'];category=(item.get('classification') or {}).get('category','unknown')
        namespace=(item.get('classification') or {}).get('namespace','wechat')
        if identity.startswith('gh_') or identity in ('filehelper','weixin','fmessage','newsapp','brandsessionholder') or namespace not in ('wechat','unknown') or category in ('official','official_account','system','group','enterprise'):
            raise Invalid('请选择个人微信联系人')
        name=item.get('displayName') or item.get('remark') or item.get('nickname') or identity
        if not _string(name,256):raise ProtocolError('联系人名称格式不兼容')
        return {'id':identity,'name':name,'nickname':item.get('nickname') or '', 'remark':item.get('remark') or ''}

    def contacts(self,search):
        if not _string(search,256) or len(search.encode('utf-8'))>256:raise Invalid('请输入联系人昵称、备注或微信 ID，最多256字节')
        value=self.request('GET',PREFIX+'/contacts?'+urlencode({'search':search,'limit':'50'}))
        if not isinstance(value.get('items'),list) or len(value['items'])>50 or 'nextCursor' not in value:raise ProtocolError('联系人搜索结果格式不兼容')
        result=[];seen=set()
        for item in value['items']:
            if isinstance(item,dict) and item.get('deleted') is True:continue
            try:record=self.contact_record(item)
            except ProtocolError:raise
            except Invalid:continue
            if record['id'] in seen:raise ProtocolError('联系人结果重复')
            seen.add(record['id']);result.append(record)
        return {'items':result,'more':value['nextCursor'] is not None}

    def contact(self,identity):
        if not valid_id(identity):raise Invalid('联系人 ID 无效')
        record=self.contact_record(self.request('GET',PREFIX+'/contacts/'+_segment(identity)))
        if record['id']!=identity:raise ProtocolError('返回的联系人不是所选账号')
        return record

    def start_contact_image(self,wxid,target,source,key):
        if not valid_id(wxid) or not valid_id(target) or wxid==target or not _string(source):raise Invalid('私发图片的账号、联系人或来源无效')
        self.contact(target)
        account=self.account()
        if not account['authenticated'] or account['connection']!='online' or account['ownUsername']!=wxid:raise ProtocolError('私发图片前小号身份不匹配')
        return self.validate_image_job(self.request('POST',PREFIX+'/sends',
            {'threadId':target,'kind':'image','sourceId':source,'imageQuality':'standard'},key=key),source,target)

    def events(self, after):
        after = _cursor(after)
        value = self.request('GET', PREFIX + '/events?' + urlencode({'after': after, 'limit': '200'}))
        items = value.get('items')
        if not isinstance(items, list) or len(items) > 200:
            raise ProtocolError('接入事件列表格式不兼容')
        previous, safe = int(after), []
        for item in items:
            if (not isinstance(item, dict) or not _decimal(item.get('cursor'), (1 << 63) - 1)
                    or int(item['cursor']) <= previous or not _string(item.get('kind'), 80)
                    or not isinstance(item.get('data'), dict)):
                raise ProtocolError('事件游标无效或顺序不一致；暂停读取以免遗漏消息')
            previous = int(item['cursor'])
            data = {}
            for name in ('messageId', 'threadId', 'groupId', 'operationId'):
                if name in item['data']:
                    # Background job notifications may have no associated thread.
                    # Message events must still provide their required identifiers.
                    if item['data'][name] is None and item['kind'] != 'message.committed':
                        continue
                    if not _string(item['data'][name]):
                        raise ProtocolError('事件资源标识格式不兼容')
                    data[name] = item['data'][name]
            if item['data'].get('origin') in ('live', 'local_send', 'startup', 'catchup'):
                data['origin'] = item['data']['origin']
            if item['data'].get('direction') in ('incoming', 'outgoing'):
                data['direction'] = item['data']['direction']
            if type(item['data'].get('membersRefreshed')) is bool:
                data['membersRefreshed'] = item['data']['membersRefreshed']
            control = item['data'].get('control')
            if isinstance(control, dict) and type(control.get('messageType')) is int:
                data['controlMessageType'] = control['messageType']
            if item['kind'] == 'message.committed' and not {'messageId', 'threadId'} <= data.keys():
                raise ProtocolError('新消息事件缺少群或消息标识')
            safe.append({'cursor': item['cursor'], 'kind': item['kind'], 'data': data})
        cursor = value.get('nextCursor')
        if not _decimal(cursor, (1 << 63) - 1, zero=True) or int(cursor) != previous:
            raise ProtocolError('接入事件的下一游标不一致；未跳过消息')
        return {'items': safe, 'nextCursor': cursor}

    def message(self, id):
        value = self.request('GET', PREFIX + '/messages/' + _segment(id))
        if value.get('id') != id or value.get('accountId') != NATIVE_ACCOUNT:
            raise ProtocolError('读取的消息身份与请求不一致')
        allowed = ('id', 'accountId', 'threadId', 'serverId', 'senderId', 'type', 'direction', 'createdAt')
        safe = {name: value.get(name) for name in allowed}
        safe['appMessageType']=value.get('appMessageType') if type(value.get('appMessageType')) is int else None
        raw_body = value.get('body')
        if value.get('type')==1 or (value.get('type')==49 and safe['appMessageType'] in (5,6,51,57)):
            safe['body'] = raw_body[:4000] if isinstance(raw_body, str) else None
        else:
            safe['body'] = None
        link_ref = value.get('link')
        if isinstance(link_ref, dict) and value.get('type') == 49 and safe['appMessageType'] in (5, 51):
            safe_link = {}
            for lk, lim in (('title', 300), ('description', 2000), ('sourceName', 160), ('url', 1200)):
                lv = link_ref.get(lk)
                if isinstance(lv, str) and lv.strip():
                    safe_link[lk] = lv.strip()[:lim]
            safe['link'] = safe_link or None
        else:
            safe['link'] = None
        quote_ref=value.get('quote')
        if isinstance(quote_ref,dict) and _decimal(quote_ref.get('serverId')) and quote_ref.get('state')!='recalled':safe['quote']={'serverId':quote_ref['serverId']}
        if value.get('recall') is not None:safe['recalled']=True;safe['body']='[消息已撤回]'
        mentions = value.get('mentions')
        safe['mentions'] = {name: mentions.get(name) for name in ('state', 'self', 'all')} if isinstance(mentions, dict) else {}
        return safe

    def file_assets(self,message_id):
        value=self.request('GET',PREFIX+'/messages/'+_segment(message_id)+'/media')
        items=value.get('items')
        if not isinstance(items,list) or len(items)>20:raise ProtocolError('附件列表格式无效')
        files=[]
        for a in items:
            if not isinstance(a,dict) or a.get('accountId')!=NATIVE_ACCOUNT or a.get('messageId')!=message_id:raise ProtocolError('附件与消息归属不一致')
            if a.get('kind')!='file':continue
            if not _string(a.get('id')) or a.get('state') not in ('pending','available','expired','unsupported'):raise ProtocolError('附件状态无效')
            name=a.get('filename')
            if not _string(name,240) or any(x in name for x in ('/','\\')):raise ProtocolError('附件名称无效')
            size=a.get('byteLength') if a['state']=='available' else a.get('advertisedByteLength')
            if type(size) is not int or not 0<size<=10*1024*1024:raise Invalid('附件大小未知或超过 10 MiB，无法安全读取')
            sha=a.get('sha256')
            if a['state']=='available' and (not isinstance(sha,str) or not re.fullmatch('[0-9a-f]{64}',sha)):raise ProtocolError('附件缺少完整性校验')
            files.append({'id':a['id'],'filename':name,'state':a['state'],'size':size,'sha256':sha})
        return files

    def media_assets(self,message_id,kind):
        if kind not in ('image','voice','video'):raise Invalid('媒体类型不支持')
        value=self.request('GET',PREFIX+'/messages/'+_segment(message_id)+'/media')
        items=value.get('items')
        if not isinstance(items,list) or len(items)>20:raise ProtocolError('媒体附件列表无效')
        max_bytes = 60*1024*1024 if kind=='video' else 10*1024*1024
        result=[]
        oversize_skipped=False
        for a in items:
            if not isinstance(a,dict) or a.get('accountId')!=NATIVE_ACCOUNT or a.get('messageId')!=message_id:raise ProtocolError('媒体归属不匹配')
            if a.get('kind')!=kind:continue
            if not _string(a.get('id')) or a.get('state') not in ('pending','available','expired','unsupported','failed'):raise ProtocolError('媒体状态无效')
            size=a.get('byteLength') if a['state']=='available' else a.get('advertisedByteLength')
            if size is not None and (type(size) is not int or size<=0):
                raise Invalid(f'媒体超过 {max_bytes//(1024*1024)} MiB 或大小无效')
            if size is not None and size>max_bytes:
                if kind=='video':
                    # Skip an oversize raw original variant so smaller normal/thumbnail variants remain usable.
                    oversize_skipped=True
                    continue
                raise Invalid(f'媒体超过 {max_bytes//(1024*1024)} MiB 或大小无效')
            if a['state']=='available' and (size is None or not isinstance(a.get('sha256'),str) or not re.fullmatch('[0-9a-f]{64}',a['sha256'])):raise ProtocolError('媒体完整性信息缺失')
            if a.get('variant') not in ('thumbnail','standard','original','normal','encoded'):raise ProtocolError('媒体副本类型无效')
            result.append({'id':a['id'],'kind':kind,'state':a['state'],'size':size,'sha256':a.get('sha256'),
                'mime':a.get('contentType'),'variant':a['variant'],'job_id':a.get('jobId') if _string(a.get('jobId')) else '',
                'retryable':a.get('retryable') is True})
        if not result and oversize_skipped:
            raise Invalid(f'媒体超过 {max_bytes//(1024*1024)} MiB 或大小无效')
        return result

    def download_media(self,message_id,asset):
        if asset['size'] is None:raise Invalid('媒体大小未知，不能自动下载')
        value=self.request('POST',PREFIX+'/messages/'+_segment(message_id)+'/media-transfers',
            {'messageId':message_id,'assetId':asset['id'],'quality':asset['variant']})
        self.validate_download(value,asset['id']);return value

    @staticmethod
    def validate_download(value,asset_id,identity=None):
        if (value.get('accountId')!=NATIVE_ACCOUNT or value.get('kind')!='download' or value.get('assetId')!=asset_id
                or not _string(value.get('id')) or (identity and value['id']!=identity)
                or value.get('state') not in ('queued','running','available','failed','expired','unsupported','needs_review','cancelled')):raise ProtocolError('媒体下载回执不匹配')
        return value

    def retry_download(self,identity,asset_id):
        job=self.validate_download(self.request('GET',PREFIX+'/jobs/'+_segment(identity)),asset_id,identity)
        if job['state']!='failed' or job.get('retryable') is not True or type(job.get('attempts')) is not int or job['attempts']>=3:raise Invalid('该附件不能再次下载，请重新发送')
        return self.validate_download(self.request('POST',PREFIX+'/jobs/'+_segment(identity)+'/retry',{}),asset_id,identity)

    def upload_media(self,data,mime,kind):
        from media_bytes import inspect_media
        info=inspect_media(data,mime,kind)
        caps=self.request('GET',PREFIX+'/capabilities');limit=caps.get('mediaSendMaxBytes',{}).get(kind)
        if kind not in caps.get('mediaKinds',[]) or type(limit) is not int or len(data)>limit:raise Unsupported('微信接入未声明该媒体发送能力或大小超限')
        value=self.request('POST',PREFIX+'/uploads',media={'data':data,'mime':mime,'kind':kind})
        if not _string(value.get('id')) or value.get('mediaType')!=mime or value.get('byteLength')!=len(data) or value.get('sha256')!=info['sha256']:raise ProtocolError('媒体上传完整性核验失败')
        return value['id']

    def start_media(self,wxid,target,source,key,kind,quality='standard'):
        if kind not in ('image','voice') or not valid_id(wxid) or not (valid_id(target,group=True) or valid_id(target)) or not _string(source):raise Invalid('媒体发送参数无效')
        if valid_id(target):
            if target==wxid:raise Invalid('不能向机器人自己发送')
            self.contact(target)
        if quality not in ('original','standard'):raise Invalid('图片画质无效')
        account=self.account()
        if not account['authenticated'] or account['connection']!='online' or account['ownUsername']!=wxid:raise ProtocolError('媒体发送账号未在线核验')
        body={'threadId':target,'kind':kind,'sourceId':source}
        if kind=='image':body['imageQuality']=quality
        return self.validate_media_job(self.request('POST',PREFIX+'/sends',body,key=key),source,target,kind=kind)

    def download_file(self,message_id,asset_id):
        value=self.request('POST',PREFIX+'/messages/'+_segment(message_id)+'/media-transfers',
            {'messageId':message_id,'assetId':asset_id,'quality':'best'})
        if (value.get('accountId')!=NATIVE_ACCOUNT or value.get('kind')!='download' or value.get('assetId')!=asset_id
                or not _string(value.get('id')) or value.get('state') not in ('queued','running','available','failed','expired','unsupported','needs_review')):
            raise ProtocolError('附件下载任务回执不匹配')
        return value['id']

    def file_content(self,asset):
        if asset['state']!='available':raise Invalid('附件尚未下载完成')
        data=self.request('GET',PREFIX+'/media/'+_segment(asset['id'])+'/content',raw='file')
        if len(data)!=asset['size'] or hashlib.sha256(data).hexdigest()!=asset['sha256']:raise ProtocolError('附件大小或 SHA-256 不匹配，拒绝读取')
        return data

    def upload_image(self, data):
        caps = self.request('GET', PREFIX + '/capabilities')
        limit = caps.get('mediaSendMaxBytes', {}).get('image')
        if type(limit) is not int or len(data) > limit:
            raise ProtocolError('当前微信服务未声明可用图片额度或图片超过上限')
        value = self.request('POST', PREFIX + '/uploads', image=data)
        if (not _string(value.get('id')) or value.get('mediaType') != 'image/jpeg'
                or type(value.get('byteLength')) is not int or value['byteLength'] != len(data)
                or value.get('sha256') != hashlib.sha256(data).hexdigest()):
            raise ProtocolError('图片上传回执与生成文件不匹配；未提交发送')
        return value['id']

    @staticmethod
    def validate_image_job(value, source, target, identity=None):
        return AgentWeChatAdapter.validate_media_job(value,source,target,identity,kind='image')

    @staticmethod
    def validate_media_job(value,source,target,identity=None,kind='image'):
        if (not isinstance(value, dict) or not _string(value.get('id'))
                or (identity is not None and value['id'] != identity)
                or value.get('accountId') != NATIVE_ACCOUNT or value.get('kind') != 'send'
                or value.get('sourceId') != source or value.get('threadId') != target
                or value.get('state') not in {'queued','running','accepted','needs_review','cancelled','expired','unsupported','failed'}):
            raise ProtocolError('媒体任务回执与账号、来源或目标群不一致')
        if kind not in ('image','voice'):raise Invalid('媒体回执类型无效')
        if value['state']=='accepted':
            result=value.get('result')
            if not _decimal(value.get('serverMessageId')) or not isinstance(result,dict):raise ProtocolError('媒体缺少服务端回执')
            if kind=='image':
                if result.get('uploadReadbackVerified') is not True:raise ProtocolError('图片尚无完整发送与上传核验回执，不能记为发送成功')
            else:
                receipt=result.get('nativeReceipt');chunks=result.get('chunks')
                if (not isinstance(receipt,dict) or receipt.get('status')!='server_accepted' or type(receipt.get('serviceCode')) is not int
                    or receipt['serviceCode']!=0 or receipt.get('clientIdMatches') is not True or receipt.get('serverMessageId')!=value['serverMessageId']
                    or not isinstance(chunks,list) or len(chunks)!=1):raise ProtocolError('语音缺少匹配的原生发送回执')
                chunk=chunks[0]
                if (not isinstance(chunk,dict) or chunk.get('state')!='accepted' or chunk.get('serverMessageId')!=value['serverMessageId']
                    or type(chunk.get('index')) is not int or chunk['index']!=0 or type(chunk.get('durationMs')) is not int
                    or not 0<chunk['durationMs']<=60000):raise ProtocolError('语音分段回执不完整或时长无效')
        return value

    def media_job(self,identity,source,target,kind):
        return self.validate_media_job(self.request('GET',PREFIX+'/jobs/'+_segment(identity)),source,target,identity,kind)

    @staticmethod
    def retryable_image_readback(job):
        result=job.get('result')
        return (job.get('kind')=='send' and job.get('state')=='failed' and job.get('phase')=='readback'
            and job.get('reason')=='transport_unavailable' and job.get('retryable') is True
            and type(job.get('attempts')) is int and 0<job['attempts']<3 and job.get('serverMessageId') is None
            and isinstance(result,dict) and result.get('nativeReceipt') is None and result.get('messageIds')==[]
            and result.get('chunks') in (None,[]) and result.get('uploadReadbackVerified') is not True)

    def retry_image_readback(self,identity,source,target):
        job=self.media_job(identity,source,target,'image')
        if not self.retryable_image_readback(job):raise Invalid('没有确认图片在群消息提交前失败；禁止重发')
        return self.validate_media_job(self.request('POST',PREFIX+'/jobs/'+_segment(identity)+'/retry',{}),source,target,identity,'image')

    def replace_failed_image_standard(self,wxid,target,source,identity,key):
        job=self.media_job(identity,source,target,'image')
        if not self.retryable_image_readback(job):raise Invalid('原图片尚不能确认未提交；禁止替代发送')
        cancelled=self.validate_media_job(self.request('POST',PREFIX+'/jobs/'+_segment(identity)+'/cancel',{}),source,target,identity,'image')
        if not self.retryable_image_readback(cancelled) or cancelled.get('cancelRequested') is not True:
            raise Invalid('未能停止原失败任务，不能替代发送')
        return self.start_media(wxid,target,source,key,'image',quality='standard')

    def start_image(self, wxid, target, source, key):
        if not valid_id(wxid) or not valid_id(target, group=True) or not _string(source):
            raise Invalid('图片发送目标或来源无效')
        account = self.account()
        if not account['authenticated'] or account['connection'] != 'online' or account['ownUsername'] != wxid:
            raise ProtocolError('图片发送前小号身份或在线状态不匹配')
        return self.validate_image_job(self.request('POST', PREFIX + '/sends',
            {'threadId': target, 'kind': 'image', 'sourceId': source, 'imageQuality': 'original'}, key=key), source, target)

    def image_job(self, identity, source, target):
        return self.validate_image_job(self.request('GET', PREFIX + '/jobs/' + _segment(identity)), source, target, identity)

    def send(self, kind, wxid, target, text, idempotency_key, *, quote=None, mentions=None):
        if kind != 'text':
            raise Unsupported('此入口仅支持文字；图片与语音须通过受控媒体草稿发送')
        if not valid_id(wxid) or not (valid_id(target, group=True) or valid_id(target)):
            raise Invalid('发送账号或会话 ID 无效')
        if valid_id(target):
            if target==wxid:raise Invalid('不能向机器人自己发送')
            self.contact(target)
        if not isinstance(text, str) or not text.strip() or len(text) > 2000:
            raise Invalid('待发送文字须为 1–2000 字符')
        if mentions is not None:
            if not valid_id(target, group=True):
                raise Invalid('仅微信群聊支持 @ 成员')
            if (not isinstance(mentions, (list, tuple)) or not 1 <= len(mentions) <= 20
                    or len(set(mentions)) != len(mentions)
                    or any(not self._valid_member_id(uid) or uid == wxid for uid in mentions)):
                raise Invalid('@ 成员列表无效')
        if quote is not None:
            if not isinstance(quote,dict) or set(quote)!={'messageId','serverId'} or not _string(quote['messageId']) or not _decimal(quote['serverId']):
                raise Invalid('引用消息编号无效')
            original=self.message(quote['messageId'])
            if (original['threadId']!=target or original['serverId']!=quote['serverId'] or original.get('recalled')
                    or original['direction']!='incoming' or original['senderId']==wxid
                    or valid_id(target) and original['senderId']!=target):
                raise ProtocolError('引用原消息与当前会话不匹配或已撤回，未发送')
        account = self.account()
        if account['authenticated'] is not True or account['connection'] != 'online' or account['ownUsername'] != wxid:
            raise ProtocolError('小号身份或在线状态不匹配，未提交发送')
        body={'threadId':target,'text':text}
        if quote is not None:body['quote']=dict(quote)
        if mentions is not None:body['mentions']={'userIds':list(mentions)}
        result = self.request('POST', PREFIX + '/sends', body, key=idempotency_key)
        send_id = result.get('id')
        if not _string(send_id):
            raise ProtocolError('发送回执缺少任务 ID；请在微信核对，勿立即重发')
        for attempt in range(self.poll_attempts + 1):
            if result.get('id') != send_id or result.get('accountId') != NATIVE_ACCOUNT or result.get('destination') != target:
                raise ProtocolError('发送回执与账号或目标群不匹配；请在微信核对')
            if result.get('state') == 'accepted':
                if not _decimal(result.get('serverId')):
                    raise ProtocolError('发送回执缺少可靠的服务端消息 ID；请在微信核对')
                return result['serverId']
            if not isinstance(result.get('state'), str) or result['state'] not in {'queued', 'submitting', 'running'} or attempt == self.poll_attempts:
                break
            time.sleep(self.poll_delay)
            result = self.request('GET', PREFIX + '/sends/' + _segment(send_id))
        raise ProtocolError('发送结果尚未确认成功；请在微信核对，不会自动重新提交')


def normalize_native_message(item, wxid, target, since, *, direct=False):
    """Return only selected-group, post-confirmation messages with reliable identity."""
    if not isinstance(item, dict) or not valid_id(wxid) or not valid_id(target, group=not direct) or direct and target==wxid:
        raise Invalid('消息或当前账号/群格式无效')
    if type(since) not in (int, float) or not math.isfinite(since) or since < 0:
        raise Invalid('接收起始时间无效')
    if item.get('accountId') != NATIVE_ACCOUNT or item.get('threadId') != target:
        return None
    kind = {1: 'text', 3: 'image', 34: 'voice', 43: 'video'}.get(item.get('type')) if type(item.get('type')) is int else None
    if item.get('type')==49 and item.get('appMessageType') in (5,6,51,57):
        kind = {5: 'article', 6: 'file', 51: 'channel', 57: 'text'}[item['appMessageType']]
    if item.get('recalled'):return None
    if kind is None:
        return None
    sender, direction = item.get('senderId'), item.get('direction')
    if not valid_id(sender) or not isinstance(direction, str) or direction not in {'incoming', 'outgoing'}:
        raise Invalid('消息缺少可靠发送者或方向，拒绝入库')
    if direction == 'outgoing' and sender != wxid:
        raise Invalid('出站消息的发送者与小号不一致')
    if direct and direction=='incoming' and sender!=target:
        raise Invalid('私聊发送者与已选联系人不一致')
    if not _decimal(item.get('serverId')):
        raise Invalid('消息缺少可靠的服务端 ID，拒绝入库')
    stamp = item.get('createdAt')
    if not isinstance(stamp, str) or re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|[+-]\d{2}:\d{2})', stamp) is None:
        raise Invalid('消息缺少带时区的准确时间')
    try:
        created = datetime.fromisoformat(stamp.replace('Z', '+00:00'))
        timestamp = created.timestamp()
    except (ValueError, OverflowError):
        raise Invalid('消息时间无效') from None
    if timestamp < since or timestamp > time.time() + 300:
        return None
    own = direction == 'outgoing' or sender == wxid
    mentions = item.get('mentions')
    mentioned = isinstance(mentions, dict) and mentions.get('state') == 'known' and mentions.get('self') is True
    if kind == 'text':
        text = item.get('body')
    elif kind == 'article':
        lk = item.get('link') if isinstance(item.get('link'), dict) else {}
        parts = [p for p in (lk.get('title'), lk.get('sourceName'), lk.get('url')) if isinstance(p, str) and p.strip()]
        text = '【公众号/链接】' + (' · '.join(parts[:2]) + ('\n' + parts[2] if len(parts) > 2 else '') if parts else (item.get('body') or '链接分享'))
        text = text[:4000]
    elif kind == 'channel':
        lk = item.get('link') if isinstance(item.get('link'), dict) else {}
        src = lk.get('sourceName') or ''
        desc = lk.get('description') or item.get('body') or '视频号分享'
        text = ('【视频号】' + (src + '：' if src else '') + str(desc))[:4000]
    else:
        text = {'image': '【图片消息：未下载】', 'voice': '【语音消息：未转录】', 'file': '【文件消息：等待明确读取请求】', 'video': '【视频消息】'}[kind]
    if not isinstance(text, str) or len(text) > 8000:
        raise Invalid('消息正文缺失或超出存储上限')
    return {'account_id': ACCOUNT, 'group_id': 'wechat:' + target,
            'external_id': item['serverId'], 'sender_id': sender, 'type': kind,
            'text': text, 'mentioned': mentioned, 'is_self': own,
            'origin': 'bot' if own else 'user',
            'timestamp': created.astimezone(timezone.utc).isoformat(timespec='seconds')}
