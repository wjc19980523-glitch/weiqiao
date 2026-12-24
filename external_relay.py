"""Authenticated external Bot relay: deliver ready-made text + doc links straight to a WeChat group."""
import hashlib
import hmac
import json
import re
import threading
import time
import uuid

from callback_auth import bearer_token, new_callback_token
from db import log, now
from integrations import Invalid
from service import boolean, string
from wechat import ACCOUNT, ProtocolError, valid_id

DEFAULT_PROFILE = {
    'enabled': False,
    'token': '',
    'wxid': '',
    'group_id': '',
    'updated_at': '',
}

MAX_PER_HOUR = 30
MAX_TEXT_LEN = 4500


def _split_segments(text, limit=1600):
    if len(text) <= limit:
        return [text]
    segments = []
    rest = text
    while rest:
        if len(rest) <= limit:
            segments.append(rest)
            break
        cut = rest.rfind('\n', 0, limit)
        if cut < limit // 2:
            cut = limit
        segments.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip('\n')
    return [s for s in segments if s]


class ExternalRelay:
    def __init__(self, bridge):
        self.b = bridge
        self.db = bridge.db
        self.lock = threading.RLock()
        with self.db.tx() as c:
            c.executescript('''
                CREATE TABLE IF NOT EXISTS external_relay_profile(
                    id INTEGER PRIMARY KEY CHECK(id=1),
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS external_relay_runs(
                    id TEXT PRIMARY KEY,
                    idem_key TEXT UNIQUE NOT NULL,
                    source TEXT NOT NULL DEFAULT '',
                    text TEXT NOT NULL DEFAULT '',
                    state TEXT NOT NULL,
                    external_id TEXT NOT NULL DEFAULT '',
                    detail TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    created_epoch REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS external_relay_epoch ON external_relay_runs(created_epoch);
            ''')
            c.execute(
                'INSERT OR IGNORE INTO external_relay_profile VALUES(1, ?)',
                (json.dumps(DEFAULT_PROFILE, ensure_ascii=False),),
            )

    def profile(self, c=None):
        raw = (
            c.execute('SELECT value FROM external_relay_profile WHERE id=1').fetchone()[0]
            if c is not None
            else self.db.rows('SELECT value FROM external_relay_profile WHERE id=1')[0]['value']
        )
        return dict(DEFAULT_PROFILE, **json.loads(raw))

    def save_profile(self, c, p):
        c.execute(
            'UPDATE external_relay_profile SET value=? WHERE id=1',
            (json.dumps(p, ensure_ascii=False),),
        )

    def _supported_group(self):
        w = self.b.wechat.profile()
        if self.b.wechat.adapter_kind != 'agent-wechat':
            return None
        if w.get('target_kind') == 'direct':
            return None
        if not valid_id(w.get('wxid', '')) or not valid_id(w.get('target', ''), group=True):
            return None
        return w

    def matches_token(self, raw_token):
        if not raw_token:
            return False
        p = self.profile()
        saved = p.get('token') or ''
        if not saved:
            return False
        return hmac.compare_digest(saved.encode('utf-8'), raw_token.encode('utf-8'))

    def snapshot(self):
        p = self.profile()
        w = self.b.wechat.profile()
        supported = self._supported_group() is not None
        active = bool(
            supported
            and p['enabled']
            and p['token']
            and p['wxid'] == w['wxid']
            and p['group_id'] == w['target']
        )
        history = self.db.rows(
            '''SELECT id, source, text, state, external_id, detail, created_at
               FROM external_relay_runs
               ORDER BY created_epoch DESC LIMIT 30'''
        )
        return {
            'supported': supported,
            'config': {
                'enabled': active,
                'has_token': bool(p.get('token')),
                'token': p.get('token', '') if active else '',
                'group_id': w.get('target', ''),
                'group_name': w.get('expected_group', ''),
                'updated_at': p.get('updated_at', ''),
            },
            'endpoint': '/api/relay/publish',
            'max_per_hour': MAX_PER_HOUR,
            'history': history,
        }

    def configure(self, d):
        allowed = {'enabled', 'group_id', 'confirmed', 'rotate'}
        if not set(d) <= allowed or not {'enabled', 'group_id', 'confirmed'} <= set(d) or not boolean(d, 'confirmed'):
            raise Invalid('请确认外部 Bot 投递发群设置')
        enabled = boolean(d, 'enabled')
        rotate = boolean(d, 'rotate') if 'rotate' in d else False
        gid = string(d, 'group_id', 128)
        with self.lock, self.b.wechat.lock:
            w = self._supported_group()
            if not w or gid != w['target']:
                raise Invalid('外部 Bot 投递仅支持已确认的微信群')
            with self.db.tx() as c:
                p = self.profile(c)
                scope_changed = p['wxid'] != w['wxid'] or p['group_id'] != w['target']
                p['enabled'] = enabled
                p['wxid'] = w['wxid']
                p['group_id'] = w['target']
                p['updated_at'] = now()
                if enabled and (not p['token'] or rotate or scope_changed):
                    p['token'] = new_callback_token()
                elif rotate:
                    p['token'] = new_callback_token()
                self.save_profile(c, p)
                log(c, 'relay.configured', f'enabled={enabled}; rotated={bool(rotate or scope_changed)}')
        return self.snapshot()

    @staticmethod
    def _compose_message(d):
        if not isinstance(d, dict):
            raise Invalid('请求正文必须是 JSON 对象')
        raw_text = d.get('text')
        if raw_text is None:
            raw_text = d.get('content')
        if raw_text is None:
            raw_text = d.get('summary')
        title = d.get('title')
        url = d.get('feishu_url') or d.get('doc_url') or d.get('url')

        if title is not None:
            if not isinstance(title, str) or len(title.strip()) > 120:
                raise Invalid('title 必须是 120 字以内的文字')
            title = title.strip()
        else:
            title = ''

        if raw_text is not None:
            if not isinstance(raw_text, str):
                raise Invalid('text 必须是文字')
            body = raw_text.strip()
        else:
            body = ''

        if url is not None:
            if not isinstance(url, str):
                raise Invalid('文档链接必须是文字')
            url = url.strip()
            if url and (not re.match(r'^https?://\S+$', url) or len(url) > 1000):
                raise Invalid('文档链接必须是有效的 http/https 地址')
        else:
            url = ''

        parts = []
        if title and (not body or not body.startswith(title)):
            parts.append(title)
        if body:
            parts.append(body)
        final_text = '\n\n'.join(parts).strip()
        if url and url not in final_text:
            final_text = (final_text + '\n\n完整版飞书云文档：\n' + url).strip() if final_text else url

        if not final_text:
            raise Invalid('请提供要发送到群里的 text 内容或文档链接')
        if len(final_text) > MAX_TEXT_LEN:
            raise Invalid(f'单次投递正文不能超过 {MAX_TEXT_LEN} 字')

        source = d.get('source') or d.get('bot_name') or '外部 Bot'
        if not isinstance(source, str):
            source = '外部 Bot'
        source = source.strip()[:60] or '外部 Bot'
        return final_text, source

    def publish(self, d, auth_header, idempotency_header=''):
        token = bearer_token(auth_header)
        if not self.matches_token(token):
            raise PermissionError('投递密钥无效或已重置')
        final_text, source = self._compose_message(d)

        raw_key = d.get('idempotency_key') if isinstance(d.get('idempotency_key'), str) else ''
        raw_key = (raw_key or idempotency_header or '').strip()
        if raw_key:
            if len(raw_key) > 160 or any(ord(ch) < 32 for ch in raw_key):
                raise Invalid('idempotency_key 格式无效')
            idem_seed = 'explicit:' + raw_key
        else:
            bucket = int(time.time() // 600)
            idem_seed = f'auto:{bucket}:{final_text}'
        idem_hash = hashlib.sha256(idem_seed.encode('utf-8')).hexdigest()

        with self.lock, self.b.wechat.lock:
            p = self.profile()
            w = self._supported_group()
            if not p['enabled'] or not w or p['wxid'] != w['wxid'] or p['group_id'] != w['target']:
                raise Invalid('本群外部 Bot 投递未开启或群配置已变化')
            if not w.get('receive_enabled') or not self.b.wechat.snapshot()['connected']:
                raise Invalid('微信小号当前未在线，无法投递到群')
            groups = self.db.rows(
                'SELECT enabled, allow_reply FROM groups WHERE id=? AND account_id=?',
                ('wechat:' + w['target'], ACCOUNT),
            )
            if not groups or not groups[0]['enabled'] or not groups[0]['allow_reply']:
                raise Invalid('目标群未启用或未允许发消息')

            existing = self.db.rows(
                'SELECT * FROM external_relay_runs WHERE idem_key=?',
                (idem_hash,),
            )
            if existing:
                row = existing[0]
                if row['state'] == 'sent':
                    return {
                        'ok': True,
                        'duplicate': True,
                        'group': w.get('expected_group', w['target']),
                        'server_id': row['external_id'],
                    }
                raise Invalid('相同内容的投递正在处理或上次结果未确认，请勿重复发送')

            recent_count = self.db.rows(
                "SELECT count(*) AS n FROM external_relay_runs WHERE state='sent' AND created_epoch>?",
                (time.time() - 3600,),
            )[0]['n']
            if recent_count >= MAX_PER_HOUR:
                raise Invalid(f'已达到本群每小时 {MAX_PER_HOUR} 条外部投递上限')

            run_id = str(uuid.uuid4())
            created = now()
            epoch = time.time()
            with self.db.tx() as c:
                c.execute(
                    '''INSERT INTO external_relay_runs
                       (id, idem_key, source, text, state, external_id, detail, created_at, created_epoch)
                       VALUES(?, ?, ?, ?, 'sending', '', '正在通过 Cheng 发往微信群', ?, ?)''',
                    (run_id, idem_hash, source, final_text[:1000], created, epoch),
                )

            wxid, gid = w['wxid'], w['target']
            segments = _split_segments(final_text)
            server_ids = []
            send_scope = hashlib.sha256(f'{gid}:{idem_hash}'.encode('utf-8')).hexdigest()[:24]
            try:
                for idx, seg in enumerate(segments):
                    send_key = f'relay-{send_scope}-{idx}'
                    sid = self.b.wechat.adapter.send('text', wxid, gid, seg, send_key)
                    server_ids.append(sid)
            except (ProtocolError, Invalid, Exception) as exc:
                with self.db.tx() as c:
                    c.execute(
                        "UPDATE external_relay_runs SET state='uncertain', detail='发送到微信未取得明确回执；不会自动重发' WHERE id=?",
                        (run_id,),
                    )
                    log(c, 'relay.send_uncertain', f'run={run_id}; source={source}; err={str(exc)[:120]}', 'WARN')
                raise Invalid('发送到微信群失败或回执未确认，请检查微桥运行日志') from None

            sent_at = now()
            with self.db.tx() as c:
                c.execute(
                    "UPDATE external_relay_runs SET state='sent', external_id=?, detail=? WHERE id=?",
                    (server_ids[0], f'已原样发到群里（共 {len(segments)} 段）', run_id),
                )
                for idx, (seg, sid) in enumerate(zip(segments, server_ids)):
                    c.execute(
                        '''INSERT OR IGNORE INTO messages(
                            external_id, account_id, group_id, sender_id, type, text,
                            mentioned, is_self, origin, direction, status, timestamp, received_at, correlation_id
                        ) VALUES(?, ?, ?, ?, 'text', ?, 0, 1, 'bot', 'out', 'sent', ?, ?, ?)''',
                        (sid, ACCOUNT, 'wechat:' + gid, wxid, seg, sent_at, sent_at, f'{run_id}:{idx}'),
                    )
                log(c, 'relay.sent', f'run={run_id}; source={source}; parts={len(segments)}')

            return {
                'ok': True,
                'duplicate': False,
                'group': w.get('expected_group', gid),
                'server_id': server_ids[0],
                'parts': len(segments),
            }
