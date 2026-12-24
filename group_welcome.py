"""Friendly new-member group welcome with real WeChat @mentions and randomized templates."""
import hashlib
import json
import secrets
import threading
import time

from db import log, now
from integrations import Invalid
from service import boolean, string
from wechat import ACCOUNT, ProtocolError, valid_id

DEFAULT_TEMPLATES = [
    '欢迎新朋友加入～方便的话简单做个自我介绍，让大家认识一下你呀！',
    '欢迎入群！新来的小伙伴有空可以介绍一下自己，平时常关注什么话题也可以说说看～',
    '又有新伙伴加入啦，欢迎欢迎～方便的话发一段简单的自我介绍吧，大家都很友好！',
    '欢迎来到这个大家庭！可以先做个小自我介绍，方便大家认识你、以后多多交流～',
    '欢迎加入我们～有空的话简单介绍一下自己吧，随时欢迎在群里一起聊天交流！',
    '欢迎新朋友！刚进群可以简单自我介绍一下，让大家认识认识，有什么想聊的直接开口就好～',
]

DEFAULT_PROFILE = {
    'enabled': True,
    'templates': list(DEFAULT_TEMPLATES),
    'baseline_wxid': '',
    'baseline_group_id': '',
    'last_index': -1,
}


def clean_templates(items):
    if not isinstance(items, list):
        raise Invalid('欢迎语列表格式无效')
    result = []
    for raw in items:
        if not isinstance(raw, str):
            raise Invalid('欢迎语必须是文字')
        text = raw.strip()
        if not text:
            continue
        if len(text) > 500:
            raise Invalid('单条欢迎语最多 500 个字符')
        result.append(text)
    if not 1 <= len(result) <= 20:
        raise Invalid('请保留 1–20 条欢迎语')
    return result


class GroupWelcome:
    poll_interval = 5.0
    refresh_interval = 1800.0
    refresh_cooldown = 3.0

    def __init__(self, bridge):
        self.b = bridge
        self.db = bridge.db
        self.lock = threading.RLock()
        self.next_check = 0.0
        self.next_refresh = 0.0
        self.next_periodic_refresh = 0.0
        with self.db.tx() as c:
            c.executescript('''
                CREATE TABLE IF NOT EXISTS group_welcome_profile(
                    id INTEGER PRIMARY KEY CHECK(id=1),
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS group_welcome_members(
                    wxid TEXT NOT NULL,
                    group_id TEXT NOT NULL,
                    member_id TEXT NOT NULL,
                    mention_name TEXT NOT NULL DEFAULT '',
                    first_seen REAL NOT NULL,
                    welcomed_at TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    external_id TEXT NOT NULL DEFAULT '',
                    message TEXT NOT NULL DEFAULT '',
                    detail TEXT NOT NULL DEFAULT '',
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(wxid, group_id, member_id)
                );
            ''')
            c.execute(
                'INSERT OR IGNORE INTO group_welcome_profile VALUES(1, ?)',
                (json.dumps(DEFAULT_PROFILE, ensure_ascii=False),),
            )
            c.execute(
                "UPDATE group_welcome_members SET status='uncertain', detail='发送期间服务重启；不自动重发' WHERE status='sending'"
            )

    def profile(self, c=None):
        raw = (
            c.execute('SELECT value FROM group_welcome_profile WHERE id=1').fetchone()[0]
            if c is not None
            else self.db.rows('SELECT value FROM group_welcome_profile WHERE id=1')[0]['value']
        )
        data = dict(DEFAULT_PROFILE, **json.loads(raw))
        if not isinstance(data.get('templates'), list) or not data['templates']:
            data['templates'] = list(DEFAULT_TEMPLATES)
        return data

    def save_profile(self, c, p):
        c.execute(
            'UPDATE group_welcome_profile SET value=? WHERE id=1',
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

    def snapshot(self):
        p = self.profile()
        w = self.b.wechat.profile()
        supported = self._supported_group() is not None
        baseline_ready = bool(
            supported
            and p['baseline_wxid'] == w['wxid']
            and p['baseline_group_id'] == w['target']
        )
        member_count = 0
        history = []
        if supported:
            member_count = self.db.rows(
                'SELECT count(*) AS n FROM group_welcome_members WHERE wxid=? AND group_id=?',
                (w['wxid'], w['target']),
            )[0]['n']
            history = self.db.rows(
                '''SELECT member_id, mention_name, first_seen, welcomed_at, status, external_id, message, detail
                   FROM group_welcome_members
                   WHERE wxid=? AND group_id=? AND status<>'baseline'
                   ORDER BY first_seen DESC LIMIT 30''',
                (w['wxid'], w['target']),
            )
        return {
            'supported': supported,
            'config': {
                'enabled': bool(p['enabled']),
                'templates': list(p['templates']),
                'group_id': w['target'],
            },
            'baseline_ready': baseline_ready,
            'member_count': member_count,
            'history': history,
        }

    def configure(self, d):
        if set(d) != {'enabled', 'templates', 'group_id', 'confirmed'} or not boolean(d, 'confirmed'):
            raise Invalid('请确认新人入群欢迎设置')
        enabled = boolean(d, 'enabled')
        templates = clean_templates(d.get('templates'))
        gid = string(d, 'group_id', 128)
        with self.lock, self.b.wechat.lock:
            w = self._supported_group()
            if not w or gid != w['target']:
                raise Invalid('新人入群欢迎仅支持已确认的微信群')
            with self.db.tx() as c:
                p = self.profile(c)
                re_enabling = enabled and not p['enabled']
                p['enabled'] = enabled
                p['templates'] = templates
                if re_enabling:
                    # Re-snapshot current roster when turning back on so joins while disabled are not backfilled.
                    p['baseline_wxid'] = ''
                    p['baseline_group_id'] = ''
                self.save_profile(c, p)
                log(c, 'welcome.configured', f'enabled={enabled}; templates={len(templates)}')
            if enabled:
                self.request_check(0.0)
        return self.snapshot()

    def request_check(self, delay=0.0, *, refresh=False):
        with self.lock:
            now_mono = time.monotonic()
            target_time = now_mono + max(0.0, float(delay))
            if self.next_check == 0.0 or target_time < self.next_check:
                self.next_check = target_time
            if refresh and now_mono >= self.next_refresh:
                w = self._supported_group()
                if w and self.b.wechat.snapshot()['connected']:
                    self.next_refresh = now_mono + self.refresh_cooldown
                    try:
                        self.b.wechat.adapter.refresh_group_members(w['target'])
                    except Exception:
                        pass

    def _pick_template(self, p):
        templates = p['templates'] or DEFAULT_TEMPLATES
        count = len(templates)
        if count == 1:
            return 0, templates[0]
        last = p.get('last_index', -1)
        candidates = [i for i in range(count) if i != last]
        chosen = candidates[secrets.randbelow(len(candidates))]
        return chosen, templates[chosen]

    def _sync_members(self, w):
        p = self.profile()
        if not p['enabled']:
            return
        members = self.b.wechat.adapter.group_members(w['target'])
        if not members:
            return
        wxid, gid = w['wxid'], w['target']
        baseline_ready = p['baseline_wxid'] == wxid and p['baseline_group_id'] == gid
        ts = time.time()
        past_speakers = {
            r['sender_id']
            for r in self.db.rows(
                "SELECT DISTINCT sender_id FROM messages WHERE account_id=? AND group_id=? AND sender_id<>''",
                (ACCOUNT, 'wechat:' + gid),
            )
        }
        if not baseline_ready:
            with self.db.tx() as c:
                for m in members:
                    c.execute(
                        '''INSERT OR IGNORE INTO group_welcome_members
                           (wxid, group_id, member_id, mention_name, first_seen, status, detail)
                           VALUES(?, ?, ?, ?, ?, 'baseline', '开启功能时已在群内的老成员')''',
                        (wxid, gid, m['id'], m['mention_name'], ts),
                    )
                for sid in past_speakers:
                    c.execute(
                        '''INSERT OR IGNORE INTO group_welcome_members
                           (wxid, group_id, member_id, mention_name, first_seen, status, detail)
                           VALUES(?, ?, ?, '', ?, 'baseline', '历史发言老成员')''',
                        (wxid, gid, sid, ts),
                    )
                p = self.profile(c)
                p['baseline_wxid'] = wxid
                p['baseline_group_id'] = gid
                self.save_profile(c, p)
                log(c, 'welcome.baseline', f'members={len(members)}')
            return
        known = {
            r['member_id']
            for r in self.db.rows(
                'SELECT member_id FROM group_welcome_members WHERE wxid=? AND group_id=?',
                (wxid, gid),
            )
        }
        newcomers = [m for m in members if m['id'] not in known and m['id'] != wxid]
        if not newcomers:
            return
        with self.db.tx() as c:
            inserted = 0
            for m in newcomers:
                if m['id'] in past_speakers:
                    c.execute(
                        '''INSERT OR IGNORE INTO group_welcome_members
                           (wxid, group_id, member_id, mention_name, first_seen, status, detail)
                           VALUES(?, ?, ?, ?, ?, 'baseline', '历史发言老成员')''',
                        (wxid, gid, m['id'], m['mention_name'], ts),
                    )
                    continue
                cur = c.execute(
                    '''INSERT OR IGNORE INTO group_welcome_members
                       (wxid, group_id, member_id, mention_name, first_seen, status, detail)
                       VALUES(?, ?, ?, ?, ?, 'pending', '检测到新成员入群，准备发送欢迎语')''',
                    (wxid, gid, m['id'], m['mention_name'], ts),
                )
                inserted += cur.rowcount
            if inserted:
                log(c, 'welcome.detected', f'count={inserted}')

    def _deliver_pending(self, w):
        wxid, gid = w['wxid'], w['target']
        pending = self.db.rows(
            '''SELECT * FROM group_welcome_members
               WHERE wxid=? AND group_id=? AND status='pending'
               ORDER BY first_seen ASC, member_id ASC LIMIT 5''',
            (wxid, gid),
        )
        if not pending:
            return
        groups = self.db.rows(
            'SELECT enabled, allow_reply FROM groups WHERE id=? AND account_id=?',
            ('wechat:' + gid, ACCOUNT),
        )
        if not groups or not groups[0]['enabled'] or not groups[0]['allow_reply']:
            return
        member_ids = [r['member_id'] for r in pending]
        names = [r['mention_name'] or r['member_id'] for r in pending]
        p = self.profile()
        if not p['enabled']:
            return
        chosen_idx, text = self._pick_template(p)
        seed = f"{wxid}|{gid}|{','.join(sorted(member_ids))}|{int(pending[0]['first_seen'])}"
        idem_key = 'welcome-' + hashlib.sha256(seed.encode('utf-8')).hexdigest()[:24]
        placeholders = ','.join('?' for _ in member_ids)
        with self.db.tx() as c:
            c.execute(
                f"UPDATE group_welcome_members SET status='sending', message=?, detail='正在 @ 新成员发送欢迎语' WHERE wxid=? AND group_id=? AND status='pending' AND member_id IN ({placeholders})",
                (text, wxid, gid, *member_ids),
            )
        try:
            server_id = self.b.wechat.adapter.send(
                'text', wxid, gid, text, idem_key, mentions=member_ids
            )
        except ProtocolError as err:
            # Explicit 4xx rejection means message was never sent; allow one refresh retry if roster lagged.
            status_code = getattr(err, 'status_code', None)
            can_retry = status_code is not None and 400 <= status_code < 500 and all(r['retry_count'] < 1 for r in pending)
            if can_retry:
                with self.db.tx() as c:
                    c.execute(
                        f"UPDATE group_welcome_members SET status='pending', retry_count=retry_count+1, detail='等待同步新成员昵称后重试' WHERE wxid=? AND group_id=? AND member_id IN ({placeholders})",
                        (wxid, gid, *member_ids),
                    )
                self.request_check(2.0, refresh=True)
                return
            with self.db.tx() as c:
                c.execute(
                    f"UPDATE group_welcome_members SET status='uncertain', detail='欢迎语发送未取得明确回执；不会自动重发' WHERE wxid=? AND group_id=? AND member_id IN ({placeholders})",
                    (wxid, gid, *member_ids),
                )
                log(c, 'welcome.send_uncertain', f'count={len(member_ids)}', 'WARN')
            return
        except Exception:
            with self.db.tx() as c:
                c.execute(
                    f"UPDATE group_welcome_members SET status='uncertain', detail='欢迎语发送异常；不会自动重发' WHERE wxid=? AND group_id=? AND member_id IN ({placeholders})",
                    (wxid, gid, *member_ids),
                )
                log(c, 'welcome.send_error', f'count={len(member_ids)}', 'WARN')
            return

        sent_at = now()
        display_prefix = ''.join(f'@{n}\u2005' for n in names)
        with self.db.tx() as c:
            c.execute(
                f"UPDATE group_welcome_members SET status='sent', welcomed_at=?, external_id=?, message=?, detail='已 @ 新成员发送欢迎语' WHERE wxid=? AND group_id=? AND member_id IN ({placeholders})",
                (sent_at, server_id, text, wxid, gid, *member_ids),
            )
            p = self.profile(c)
            p['last_index'] = chosen_idx
            self.save_profile(c, p)
            c.execute(
                '''INSERT OR IGNORE INTO messages(
                    external_id, account_id, group_id, sender_id, type, text,
                    mentioned, is_self, origin, direction, status, timestamp, received_at, correlation_id
                ) VALUES(?, ?, ?, ?, 'text', ?, 0, 1, 'bot', 'out', 'sent', ?, ?, ?)''',
                (server_id, ACCOUNT, 'wechat:' + gid, wxid, display_prefix + text, sent_at, sent_at, idem_key),
            )
            log(c, 'welcome.sent', f'count={len(member_ids)}; template={chosen_idx + 1}')

    def tick(self):
        if not self.lock.acquire(blocking=False):
            return
        try:
            w = self._supported_group()
            if not w or not w['receive_enabled']:
                return
            p = self.profile()
            if not p['enabled']:
                return
            if not self.b.wechat.snapshot()['connected']:
                return
            now_mono = time.monotonic()
            if now_mono >= self.next_periodic_refresh:
                self.next_periodic_refresh = now_mono + self.refresh_interval
                if now_mono >= self.next_refresh:
                    self.next_refresh = now_mono + self.refresh_cooldown
                    try:
                        if callable(getattr(self.b.wechat.adapter, 'refresh_group_members', None)):
                            self.b.wechat.adapter.refresh_group_members(w['target'])
                            if self.next_check > now_mono + 1.5:
                                self.next_check = now_mono + 1.5
                    except Exception:
                        pass
            if now_mono >= self.next_check:
                self.next_check = now_mono + self.poll_interval
                try:
                    self._sync_members(w)
                except Exception:
                    pass
            self._deliver_pending(w)
        finally:
            self.lock.release()
