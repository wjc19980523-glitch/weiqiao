"""Automatic summary & AI-perspective commentary for forwarded articles, Channels videos & MP4 videos."""
import gzip
from html.parser import HTMLParser
import http.client
import ipaddress
import json
from pathlib import Path
import re
import socket
import ssl
import subprocess
import tempfile
import threading
import time
from urllib.parse import urljoin, urlsplit
import uuid
import zlib

from db import log, now
from integrations import Invalid
from media_bytes import normalize_incoming_media
from service import boolean, integer, string
from wechat import ACCOUNT, valid_id

DEFAULTS = {
    'mode': 'off',  # 'off' | 'draft' | 'auto'
    'articles': True,
    'channels': True,
    'videos': True,
    'ai_only': True,
    'cooldown_seconds': 30,
    'max_per_hour': 8,
    'requirements': (
        '请先给出 2–4 个精炼核心要点作为摘要，再结合当前 AI 行业与技术趋势给出有深度的点评或可落地启发。'
        '风格自然友好、适合微信群手机端阅读，总字数控制在 350–550 字；不要编造未提供的信息。'
    ),
}

MAX_HTML_BYTES = 2 * 1024 * 1024
MAX_ARTICLE_CHARS = 8000
MAX_VIDEO_BYTES = 25 * 1024 * 1024
USER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36'
)


class _ArticleHTMLParser(HTMLParser):
    SKIP_TAGS = {'script', 'style', 'noscript', 'svg', 'iframe', 'template', 'head'}
    BLOCK_TAGS = {'p', 'div', 'section', 'article', 'li', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'br', 'tr', 'blockquote'}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip_depth = 0
        self.in_title = False
        self.title_parts = []
        self.meta_desc = ''
        self.js_content_depth = 0
        self.article_depth = 0
        self.js_parts = []
        self.article_parts = []
        self.body_parts = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attr_map = dict(attrs)
        if tag == 'title':
            self.in_title = True
            return
        if tag == 'meta':
            name = (attr_map.get('name') or attr_map.get('property') or '').lower()
            content = (attr_map.get('content') or '').strip()
            if content and name in ('description', 'og:description') and not self.meta_desc:
                self.meta_desc = content
            return
        if tag in self.SKIP_TAGS:
            self.skip_depth += 1
            return
        if self.skip_depth:
            return
        if attr_map.get('id') == 'js_content' or self.js_content_depth:
            self.js_content_depth += 1
        if tag in ('article', 'main') or self.article_depth:
            self.article_depth += 1
        if tag in self.BLOCK_TAGS:
            self._append('\n')

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == 'title':
            self.in_title = False
            return
        if tag in self.SKIP_TAGS:
            if self.skip_depth:
                self.skip_depth -= 1
            return
        if self.skip_depth:
            return
        if tag in self.BLOCK_TAGS:
            self._append('\n')
        if self.js_content_depth:
            self.js_content_depth -= 1
        if self.article_depth:
            self.article_depth -= 1

    def handle_data(self, data):
        if self.in_title:
            self.title_parts.append(data)
            return
        if self.skip_depth or not data:
            return
        self._append(data)

    def _append(self, text):
        if self.js_content_depth:
            self.js_parts.append(text)
        if self.article_depth:
            self.article_parts.append(text)
        self.body_parts.append(text)

    @staticmethod
    def _clean(chunks):
        raw = ''.join(chunks)
        lines = [re.sub(r'[ \t\u00a0]+', ' ', ln).strip() for ln in raw.splitlines()]
        lines = [ln for ln in lines if ln]
        return '\n'.join(lines)

    def extract(self):
        title = re.sub(r'\s+', ' ', ''.join(self.title_parts)).strip()
        for chunks in (self.js_parts, self.article_parts, self.body_parts):
            text = self._clean(chunks)
            if len(text) >= 80:
                return title, self.meta_desc, text[:MAX_ARTICLE_CHARS]
        fallback = self._clean(self.body_parts)
        return title, self.meta_desc, (fallback or self.meta_desc)[:MAX_ARTICLE_CHARS]


def _resolve_public_ips(host, port):
    addrs = []
    for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        ip_str = info[4][0]
        ip_obj = ipaddress.ip_address(ip_str)
        if not ip_obj.is_global:
            raise ValueError('Refused non-public destination IP')
        if ip_str not in addrs:
            addrs.append(ip_str)
    if not addrs:
        raise ValueError('No resolvable public IP')
    return addrs


def fetch_article_text(url, *, timeout=10):
    """Fetch public article HTML with SSRF protection and extract readable plain text."""
    current = (url or '').strip()
    if not current:
        return '', '未提供文章链接'
    for _ in range(5):
        parts = urlsplit(current)
        if parts.scheme not in ('http', 'https') or not parts.hostname or parts.username or parts.password:
            return '', '文章链接协议或格式不支持自动抓取'
        port = parts.port or (443 if parts.scheme == 'https' else 80)
        if port not in (80, 443):
            return '', '文章链接端口不在允许范围'
        host = parts.hostname.encode('idna').decode('ascii').lower()
        try:
            ips = _resolve_public_ips(host, port)
        except Exception:
            return '', '文章链接解析失败或指向非公网地址'

        target_path = (parts.path or '/') + ('?' + parts.query if parts.query else '')
        conn = None
        try:
            if parts.scheme == 'https':
                ctx = ssl.create_default_context()
                conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=ctx)
                sock = socket.create_connection((ips[0], port), timeout)
                conn.sock = ctx.wrap_socket(sock, server_hostname=host)
            else:
                conn = http.client.HTTPConnection(ips[0], port, timeout=timeout)
            headers = {
                'Host': parts.netloc,
                'User-Agent': USER_AGENT,
                'Accept': 'text/html,application/xhtml+xml;q=0.9,*/*;q=0.8',
                'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
                'Accept-Encoding': 'gzip, deflate',
            }
            conn.request('GET', target_path, headers=headers)
            resp = conn.getresponse()
            if resp.status in (301, 302, 303, 307, 308):
                loc = resp.getheader('Location', '').strip()
                resp.read(1024)
                if not loc:
                    return '', '文章链接重定向无效'
                current = urljoin(current, loc)
                continue
            if resp.status != 200:
                return '', f'网页返回状态码 HTTP {resp.status}'
            ctype = (resp.getheader('Content-Type') or '').lower()
            if ctype and not any(t in ctype for t in ('text/', 'html', 'xml', 'json')):
                return '', '链接不是网页正文格式'
            raw = resp.read(MAX_HTML_BYTES + 1)
            if len(raw) > MAX_HTML_BYTES:
                raw = raw[:MAX_HTML_BYTES]
            enc = (resp.getheader('Content-Encoding') or '').lower()
            if 'gzip' in enc:
                try:
                    raw = gzip.decompress(raw)
                except Exception:
                    pass
            elif 'deflate' in enc:
                try:
                    raw = zlib.decompress(raw)
                except Exception:
                    pass
            charset = 'utf-8'
            m = re.search(r'charset=([A-Za-z0-9_-]+)', ctype)
            if m:
                charset = m.group(1)
            try:
                html = raw.decode(charset, errors='replace')
            except LookupError:
                html = raw.decode('utf-8', errors='replace')
            parser = _ArticleHTMLParser()
            parser.feed(html)
            page_title, meta_desc, text = parser.extract()
            if not text:
                return '', '网页未提取到可见正文（可能需要登录或动态渲染）'
            prefix = f'网页标题：{page_title}\n' if page_title else ''
            if meta_desc and meta_desc not in text[:300]:
                prefix += f'页面简介：{meta_desc}\n'
            return (prefix + text)[:MAX_ARTICLE_CHARS], ''
        except Exception:
            return '', '抓取网页正文超时或连接失败'
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    return '', '文章链接重定向次数过多'


def extract_video_media(mp4_bytes):
    """Extract up to 3 JPEG keyframes and up to 55s mono MP3 audio from an MP4 video."""
    frames = []
    audio_bytes = b''
    duration = 0.0
    with tempfile.TemporaryDirectory(prefix='wq-video-') as tmpdir:
        tmp = Path(tmpdir)
        video_path = tmp / 'input.mp4'
        video_path.write_bytes(mp4_bytes)

        # Probe duration
        try:
            probe = subprocess.run(
                ['ffprobe', '-v', 'error', '-show_entries', 'format=duration',
                 '-of', 'default=noprint_wrappers=1:nokey=1', str(video_path)],
                capture_output=True, text=True, timeout=10,
            )
            if probe.returncode == 0 and probe.stdout.strip():
                duration = max(0.0, float(probe.stdout.strip()))
        except Exception:
            duration = 0.0

        # Pick up to 3 timestamps
        if duration >= 6.0:
            stamps = [duration * 0.15, duration * 0.50, duration * 0.85]
        elif duration >= 2.0:
            stamps = [duration * 0.2, duration * 0.75]
        else:
            stamps = [0.2]

        for idx, ts in enumerate(stamps):
            frame_path = tmp / f'frame_{idx}.jpg'
            try:
                res = subprocess.run(
                    ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y',
                     '-ss', f'{ts:.2f}', '-i', str(video_path),
                     '-frames:v', '1', '-vf', "scale='min(960,iw)':-2", '-q:v', '4',
                     str(frame_path)],
                    capture_output=True, timeout=15,
                )
                if res.returncode == 0 and frame_path.exists() and frame_path.stat().st_size > 0:
                    frames.append(frame_path.read_bytes())
            except Exception:
                continue

        # Extract mono MP3 audio (max 55s) for speech understanding
        audio_path = tmp / 'audio.mp3'
        try:
            res = subprocess.run(
                ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y',
                 '-i', str(video_path), '-vn', '-t', '55',
                 '-ac', '1', '-ar', '16000', '-b:a', '32k', str(audio_path)],
                capture_output=True, timeout=20,
            )
            if res.returncode == 0 and audio_path.exists() and audio_path.stat().st_size > 200:
                audio_bytes = audio_path.read_bytes()
        except Exception:
            audio_bytes = b''

    return frames, audio_bytes, duration


class ShareReview:
    def __init__(self, bridge):
        self.b = bridge
        self.db = bridge.db
        self.io_lock = threading.Lock()
        self.worker_thread = None
        with self.db.tx() as c:
            c.executescript('''
                CREATE TABLE IF NOT EXISTS share_review_profile(
                    id INTEGER PRIMARY KEY CHECK(id=1),
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS share_review_items(
                    message_id INTEGER PRIMARY KEY,
                    native_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    source_name TEXT NOT NULL DEFAULT '',
                    url TEXT NOT NULL DEFAULT '',
                    description TEXT NOT NULL DEFAULT '',
                    extracted_text TEXT NOT NULL DEFAULT '',
                    state TEXT NOT NULL,
                    job_id TEXT NOT NULL DEFAULT '',
                    detail TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    created_epoch REAL NOT NULL,
                    started_prepare REAL NOT NULL DEFAULT 0,
                    asset_id TEXT NOT NULL DEFAULT '',
                    dl_job_id TEXT NOT NULL DEFAULT '',
                    retried INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS share_review_state ON share_review_items(state, created_epoch);
            ''')
            c.execute(
                'INSERT OR IGNORE INTO share_review_profile VALUES(1, ?)',
                (json.dumps(dict(
                    DEFAULTS, revision='', wxid='', group_id='', fingerprint='', enabled_since=0,
                ), ensure_ascii=False),),
            )
            c.execute(
                "UPDATE share_review_items SET state='failed', detail='服务重启中断了素材预处理' WHERE state='preparing'"
            )

    def profile(self, c=None):
        raw = (
            c.execute('SELECT value FROM share_review_profile WHERE id=1').fetchone()[0]
            if c is not None
            else self.db.rows('SELECT value FROM share_review_profile WHERE id=1')[0]['value']
        )
        return {
            **DEFAULTS,
            'revision': '',
            'wxid': '',
            'group_id': '',
            'fingerprint': '',
            'enabled_since': 0,
            **json.loads(raw),
        }

    def save_profile(self, c, p):
        c.execute('UPDATE share_review_profile SET value=? WHERE id=1', (json.dumps(p, ensure_ascii=False),))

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
        active_mode = p['mode'] if (supported and p['wxid'] == w['wxid'] and p['group_id'] == w['target']) else 'off'
        history = self.db.rows(
            '''SELECT s.message_id, s.kind, s.title, s.source_name, s.url, s.state, s.job_id, s.detail, s.created_at,
                      j.response AS job_response
               FROM share_review_items s
               LEFT JOIN real_bot_jobs j ON j.id = s.job_id
               ORDER BY s.created_epoch DESC LIMIT 30'''
        )
        for item in history:
            reply_preview = ''
            if item.get('job_response'):
                try:
                    parsed = self.parse_result(item['job_response'])
                    reply_preview = parsed.get('text') or parsed.get('reason') or ''
                except Exception:
                    reply_preview = str(item['job_response'])[:240]
            item['reply_preview'] = reply_preview[:300]
            item.pop('job_response', None)
        return {
            'supported': supported,
            'config': {
                'mode': active_mode,
                'articles': bool(p['articles']),
                'channels': bool(p['channels']),
                'videos': bool(p['videos']),
                'ai_only': bool(p['ai_only']),
                'cooldown_seconds': int(p['cooldown_seconds']),
                'max_per_hour': int(p['max_per_hour']),
                'requirements': p['requirements'],
                'group_id': w.get('target', ''),
                'group_name': w.get('expected_group', ''),
            },
            'history': history,
        }

    def configure(self, d):
        required = set(DEFAULTS) | {'confirmed', 'group_id'}
        if set(d) != required or not boolean(d, 'confirmed'):
            raise Invalid('请确认文章与视频自动点评设置')
        mode = string(d, 'mode', 20)
        if mode not in ('off', 'draft', 'auto'):
            raise Invalid('点评方式无效')
        gid = string(d, 'group_id', 128)
        cfg = {
            'mode': mode,
            'articles': boolean(d, 'articles'),
            'channels': boolean(d, 'channels'),
            'videos': boolean(d, 'videos'),
            'ai_only': boolean(d, 'ai_only'),
            'cooldown_seconds': integer(d, 'cooldown_seconds', 10, 3600, DEFAULTS['cooldown_seconds']),
            'max_per_hour': integer(d, 'max_per_hour', 1, 30, DEFAULTS['max_per_hour']),
            'requirements': string(d, 'requirements', 1000),
        }
        b = self.b
        with b.lock, b.connections.lock, b.wechat.lock:
            w = self._supported_group()
            if not w or gid != w['target']:
                raise Invalid('文章与视频点评仅支持已确认的微信群')
            if mode != 'off':
                if not b.wechat.snapshot()['connected'] or not w['receive_enabled']:
                    raise Invalid('请先确认在线小号与目标群接收')
                if self.db.settings()['bot_mode'] != 'grok_routine' or not b.connections.snapshot()['return_verified']:
                    raise Invalid('请先完成已有 Grok Bot（Cheng）自动回传验证')
                if not (cfg['articles'] or cfg['channels'] or cfg['videos']):
                    raise Invalid('请至少勾选一种要分析的转发内容类型')
            with self.db.tx() as c:
                old = self.profile(c)
                same_scope = old['mode'] != 'off' and old['wxid'] == w['wxid'] and old['group_id'] == w['target']
                cfg.update(
                    wxid=w['wxid'],
                    group_id=w['target'],
                    fingerprint=b.connections.fingerprint(),
                    revision=str(uuid.uuid4()),
                    enabled_since=old['enabled_since'] if same_scope else int(time.time()),
                )
                self.save_profile(c, cfg)
                if mode == 'off':
                    c.execute(
                        "UPDATE real_bot_jobs SET state='cancelled', detail='文章与视频点评已关闭' WHERE kind='share_review' AND state IN ('queued','received')"
                    )
                    c.execute(
                        "UPDATE share_review_items SET state='cancelled', detail='功能已关闭' WHERE state IN ('pending','downloading','queued')"
                    )
                log(c, 'share_review.configured', f"mode={mode}; ai_only={cfg['ai_only']}")
        return self.snapshot()

    def pause(self, c):
        p = self.profile(c)
        if p['mode'] != 'off':
            p.update(mode='off', revision=str(uuid.uuid4()))
            self.save_profile(c, p)
            log(c, 'share_review.paused', 'Bot 连接变化，文章与视频点评已暂停')
        c.execute(
            "UPDATE real_bot_jobs SET state='cancelled', detail='Bot 连接变化，任务已取消' WHERE kind='share_review' AND state IN ('queued','received')"
        )

    def valid(self, job):
        p = self.profile()
        w = self.b.wechat.profile()
        return (
            p['mode'] != 'off'
            and p['revision'] == job['revision']
            and p['wxid'] == w['wxid'] == job['wxid']
            and p['group_id'] == w['target'] == job['group_id']
            and w['receive_enabled']
            and p['fingerprint'] == job['fingerprint'] == self.b.connections.fingerprint()
        )

    def remember(self, c, mid, msg, raw):
        kind = msg.get('type')
        if kind not in ('article', 'channel', 'video'):
            return
        if msg.get('is_self') or msg.get('origin') == 'bot' or not isinstance(raw, dict):
            return
        native_id = raw.get('id')
        if not isinstance(native_id, str) or not native_id:
            return
        w = self.b.wechat.profile(c)
        if w.get('target_kind') == 'direct' or msg.get('group_id') != 'wechat:' + w.get('target', ''):
            return

        lk = raw.get('link') if isinstance(raw.get('link'), dict) else {}
        title = str(lk.get('title') or '').strip()[:300]
        source_name = str(lk.get('sourceName') or '').strip()[:160]
        url = str(lk.get('url') or '').strip()[:1200]
        description = str(lk.get('description') or raw.get('body') or '').strip()[:2000]
        if kind == 'video' and not title:
            title = '群内短视频'
        elif kind == 'channel' and not title:
            title = (source_name + ' 的视频号') if source_name else '微信视频号分享'

        p = self.profile(c)
        type_enabled = (
            (kind == 'article' and p['articles'])
            or (kind == 'channel' and p['channels'])
            or (kind == 'video' and p['videos'])
        )
        active = (
            p['mode'] != 'off'
            and type_enabled
            and p['wxid'] == w['wxid']
            and p['group_id'] == w['target']
        )
        state = 'pending' if active else 'ignored'
        detail = '已识别转发内容，准备抓取与分析' if active else '本群未启用该类型的自动点评'
        c.execute(
            '''INSERT OR IGNORE INTO share_review_items
               (message_id, native_id, kind, title, source_name, url, description, extracted_text,
                state, job_id, detail, created_at, created_epoch, started_prepare, asset_id, dl_job_id, retried)
               VALUES(?, ?, ?, ?, ?, ?, ?, '', ?, '', ?, ?, ?, 0, '', '', 0)''',
            (mid, native_id, kind, title, source_name, url, description, state, detail, now(), time.time()),
        )
        if active:
            log(c, 'share_review.detected', f'message={mid}; kind={kind}')

    @staticmethod
    def parse_result(text):
        raw = (text or '').strip()
        cleaned = raw
        if cleaned.startswith('```json') and cleaned.endswith('```'):
            cleaned = cleaned[7:-3].strip()
        elif cleaned.startswith('```') and cleaned.endswith('```'):
            cleaned = cleaned[3:-3].strip()
        try:
            d = json.loads(cleaned)
            if isinstance(d, dict) and d.get('decision') in ('reply', 'skip'):
                decision = d['decision']
                reason = str(d.get('reason') or '').strip()[:240]
                body = str(d.get('text') or '').strip()[:1900]
                if decision == 'reply' and not body:
                    return {'decision': 'skip', 'reason': reason or '内容为空，跳过发送', 'text': ''}
                return {'decision': decision, 'reason': reason, 'text': body if decision == 'reply' else ''}
        except (ValueError, TypeError):
            pass
        if raw.upper() in ('SKIP', '[SKIP]') or raw in ('跳过', '无关内容，跳过'):
            return {'decision': 'skip', 'reason': '与 AI/科技主题无关，保持沉默', 'text': ''}
        if not raw:
            raise Invalid('点评回复不能为空')
        return {'decision': 'reply', 'reason': '', 'text': raw[:1900]}

    def sync_job(self, c, job_id, state, detail=''):
        row = c.execute('SELECT message_id FROM share_review_items WHERE job_id=?', (job_id,)).fetchone()
        if not row:
            return
        c.execute(
            'UPDATE share_review_items SET state=?, detail=? WHERE message_id=?',
            (state, detail, row['message_id']),
        )

    def _sync_terminal_jobs(self):
        rows = self.db.rows(
            '''SELECT s.message_id, s.state AS item_state, j.state AS job_state, j.detail AS job_detail, j.response
               FROM share_review_items s
               JOIN real_bot_jobs j ON j.id = s.job_id
               WHERE s.state IN ('queued', 'waiting')'''
        )
        if not rows:
            return
        with self.db.tx() as c:
            for r in rows:
                js = r['job_state']
                if js in ('sent', 'draft', 'skipped', 'failed', 'cancelled', 'uncertain', 'expired'):
                    detail = r['job_detail']
                    if js == 'skipped' and r['response']:
                        try:
                            reason = self.parse_result(r['response']).get('reason')
                            if reason:
                                detail = '已自动跳过：' + reason
                        except Exception:
                            pass
                    c.execute(
                        'UPDATE share_review_items SET state=?, detail=? WHERE message_id=?',
                        ('failed' if js == 'expired' else js, detail, r['message_id']),
                    )
                elif js == 'waiting' and r['item_state'] == 'queued':
                    c.execute(
                        "UPDATE share_review_items SET state='waiting', detail='已提交 Cheng，等待摘要与点评' WHERE message_id=?",
                        (r['message_id'],),
                    )

    def tick(self):
        self._sync_terminal_jobs()
        p = self.profile()
        if p['mode'] == 'off':
            return
        w = self._supported_group()
        if not w or p['wxid'] != w['wxid'] or p['group_id'] != w['target']:
            return
        if not w.get('receive_enabled') or not self.b.wechat.snapshot()['connected']:
            return
        pending = self.db.rows(
            "SELECT * FROM share_review_items WHERE state IN ('pending', 'downloading') ORDER BY created_epoch ASC LIMIT 1"
        )
        if not pending:
            return
        if self.worker_thread and self.worker_thread.is_alive():
            return
        item = pending[0]
        self.worker_thread = threading.Thread(
            target=self._process_item_safe, args=(item['message_id'],), daemon=True, name='share-review-prep'
        )
        self.worker_thread.start()

    def _process_item_safe(self, mid):
        if not self.io_lock.acquire(blocking=False):
            return
        try:
            self._process_item(mid)
        except Exception as exc:
            with self.db.tx() as c:
                c.execute(
                    "UPDATE share_review_items SET state='failed', detail=? WHERE message_id=?",
                    ('内容分析预处理异常：' + str(exc)[:160], mid),
                )
                log(c, 'share_review.error', f'message={mid}', 'WARN')
        finally:
            self.io_lock.release()

    def _update_item(self, mid, **fields):
        with self.db.tx() as c:
            c.execute(
                'UPDATE share_review_items SET ' + ','.join(f'{k}=?' for k in fields) + ' WHERE message_id=?',
                (*fields.values(), mid),
            )

    def _process_item(self, mid):
        rows = self.db.rows('SELECT * FROM share_review_items WHERE message_id=?', (mid,))
        if not rows or rows[0]['state'] not in ('pending', 'downloading'):
            return
        item = rows[0]
        p = self.profile()
        w = self._supported_group()
        if p['mode'] == 'off' or not w or p['wxid'] != w['wxid'] or p['group_id'] != w['target']:
            self._update_item(mid, state='cancelled', detail='点评功能已关闭或群配置变化')
            return

        # Cooldown & hourly rate limit check (only before starting a new item)
        if item['state'] == 'pending':
            now_ts = time.time()
            recent_hour = self.db.rows(
                "SELECT count(*) AS n FROM share_review_items WHERE state IN ('queued','waiting','sent','draft') AND created_epoch>?",
                (now_ts - 3600,),
            )[0]['n']
            if recent_hour >= p['max_per_hour']:
                self._update_item(mid, state='skipped', detail=f'已达到本群每小时 {p["max_per_hour"]} 条点评上限，本次跳过')
                return
            last_sent = self.db.rows(
                "SELECT max(created_epoch) AS ts FROM share_review_items WHERE message_id<>? AND state IN ('queued','waiting','sent','draft')",
                (mid,),
            )[0]['ts']
            if last_sent and now_ts - last_sent < p['cooldown_seconds']:
                self._update_item(mid, state='skipped', detail=f'距离上次自动点评不足 {p["cooldown_seconds"]} 秒冷却，本次跳过')
                return

        kind = item['kind']
        extracted_text = item['extracted_text']
        fetch_note = ''
        attachments = []  # list of (blob_info_dict, notice_str)

        if kind == 'article':
            self._update_item(mid, state='preparing', started_prepare=time.time(), detail='正在抓取文章正文')
            extracted_text, fetch_note = fetch_article_text(item['url'])

        elif kind == 'channel':
            self._update_item(mid, state='preparing', started_prepare=time.time(), detail='正在整理视频号文案与封面')
            fetch_note = '微信视频号仅提供卡片文案、标签与封面图（无原片视频流），请基于文案、封面与公开背景分析，勿编造未看到的画面。'
            try:
                assets = self.b.wechat.adapter.media_assets(item['native_id'], 'image')
                avail = next((a for a in assets if a['state'] == 'available'), None)
                if avail:
                    raw_img = self.b.wechat.adapter.file_content(avail)
                    norm_img = normalize_incoming_media(raw_img, avail['mime'] or 'image/jpeg', 'image')
                    blob = self.b.media.bytes.put(norm_img, avail['mime'] or 'image/jpeg', 'image')
                    attachments.append((blob, '微信视频号转发卡片封面图'))
            except Exception:
                pass

        elif kind == 'video':
            started = item['started_prepare'] or time.time()
            if item['state'] == 'pending':
                self._update_item(mid, state='downloading', started_prepare=started, detail='正在检查并下载群视频')
            try:
                assets = self.b.wechat.adapter.media_assets(item['native_id'], 'video')
            except Invalid as err:
                self._update_item(mid, state='failed', detail=str(err))
                return
            except Exception:
                self._update_item(mid, state='failed', detail='无法获取视频媒体列表')
                return
            candidates = [a for a in assets if a['variant'] != 'encoded'] or assets
            if not candidates:
                self._update_item(mid, state='failed', detail='微信未提供可下载的视频副本')
                return
            best = candidates[0]
            if best['state'] != 'available':
                if time.time() - started > 90:
                    self._update_item(mid, state='failed', detail='视频下载超过 90 秒超时，已跳过')
                    return
                if best['state'] in ('expired', 'unsupported'):
                    self._update_item(mid, state='failed', detail='视频已过期或不支持下载')
                    return
                if best['state'] == 'failed':
                    if item['retried'] or not best['job_id'] or not best['retryable']:
                        self._update_item(mid, state='failed', detail='微信视频下载失败')
                        return
                    self._update_item(mid, retried=1, detail='正在重试视频下载')
                    try:
                        self.b.wechat.adapter.retry_download(best['job_id'], best['id'])
                    except Exception:
                        pass
                    return
                if not item['dl_job_id']:
                    self._update_item(mid, state='downloading', started_prepare=started, asset_id=best['id'], dl_job_id='pending', detail='正在向微信请求下载视频')
                    try:
                        dl = self.b.wechat.adapter.download_media(item['native_id'], best)
                        self._update_item(mid, dl_job_id=dl['id'])
                    except Exception as err:
                        self._update_item(mid, state='failed', detail='发起视频下载失败：' + str(err)[:120])
                time.sleep(2.0)
                return

            self._update_item(mid, state='preparing', detail='正在用 ffmpeg 抽取视频关键帧与音轨')
            try:
                mp4_bytes = self.b.wechat.adapter.file_content(best)
            except Exception as err:
                self._update_item(mid, state='failed', detail='读取视频文件失败：' + str(err)[:120])
                return
            frames, audio_bytes, duration = extract_video_media(mp4_bytes)
            if not frames and not audio_bytes:
                self._update_item(mid, state='failed', detail='未能从视频中提取到关键帧或音轨')
                return
            for f_idx, frame_jpg in enumerate(frames[:3]):
                blob = self.b.media.bytes.put(frame_jpg, 'image/jpeg', 'image')
                attachments.append((blob, f'群短视频关键帧 {f_idx + 1}/{min(3, len(frames))}（总时长约 {int(duration)} 秒）'))
            if audio_bytes:
                blob = self.b.media.bytes.put(audio_bytes, 'audio/mpeg', 'voice')
                attachments.append((blob, f'群短视频音轨（前 {min(55, int(duration) or 55)} 秒）'))
            fetch_note = f'已从群内短视频（约 {int(duration)} 秒）抽取 {len(frames[:3])} 张关键帧和' + ('音轨，请看图并听音后总结点评。' if audio_bytes else '无音轨，请看关键帧总结点评。')

        # Build structured Bot job
        job_id = str(uuid.uuid4())
        kind_cn = {'article': '公众号文章/网页链接', 'channel': '微信视频号卡片', 'video': '群内短视频'}[kind]
        filter_rule = (
            '【智能筛选规则】先判断内容是否与 AI、人工智能、大模型、科技产品、软件开发、商业模式、创业或职场效率相关。'
            '如果明显属于纯生活琐事、美食娱乐、八卦、情感鸡汤或无关广告，必须返回 {"decision":"skip","reason":"简短原因","text":""}，保持沉默不发到群里。'
            if p['ai_only']
            else '无论主题如何，都尽量提炼核心内容并结合当下 AI 视角给出有启发性的点评，返回 decision="reply"。'
        )
        payload = {
            'schema': 'share_review_v1',
            'question': f'请分析群友转发的{kind_cn}「{item["title"][:60]}」，按 instructions 中的智能筛选规则与 JSON 格式给出摘要和 AI 视角点评。',
            'share_type': kind,
            'share_type_label': kind_cn,
            'group_name': w.get('expected_group', ''),
            'item': {
                'title': item['title'],
                'source_name': item['source_name'],
                'url': item['url'],
                'description': item['description'],
                'extracted_text': extracted_text,
                'note': fetch_note,
            },
            'requirements': p['requirements'],
            'instructions': (
                f'群友刚刚转发了一条【{kind_cn}】。请根据 item 中的资料'
                + ('以及 attachments 中的视频关键帧/音轨/封面图（用本次 callback_token 下载查看）' if attachments else '')
                + '完成分析。\n'
                + filter_rule + '\n'
                + '【输出格式要求】严格只返回一个 JSON 对象：{"decision":"reply"或"skip","reason":"简短判断理由","text":"发到群里的内容，skip时留空"}。\n'
                + '当 decision="reply" 时，text 建议按以下清晰结构输出（总字数 350–550 字，不要输出 Markdown 表格或多余客套）：\n'
                + '📌 内容摘要\n• 要点1\n• 要点2\n• 要点3\n\n🤖 AI 视角点评\n结合当前 AI 发展趋势、技术落地或商业机会给出 1–2 段有见地的点评。'
            ),
        }

        with self.b.lock, self.db.tx() as c:
            latest_p = self.profile(c)
            if latest_p['mode'] == 'off' or latest_p['revision'] != p['revision']:
                c.execute(
                    "UPDATE share_review_items SET state='cancelled', detail='提交前配置已变更' WHERE message_id=?",
                    (mid,),
                )
                return
            c.execute(
                '''INSERT INTO real_bot_jobs(
                       id, message_id, state, revision, fingerprint, wxid, group_id, mode,
                       callback_hash, response, detail, created_at, created_epoch, deadline, kind, context
                   ) VALUES(?, NULL, 'queued', ?, ?, ?, ?, ?, '', NULL, ?, ?, ?, ?, 'share_review', ?)''',
                (
                    job_id, latest_p['revision'], latest_p['fingerprint'], latest_p['wxid'], latest_p['group_id'],
                    latest_p['mode'], f'转发{kind_cn}素材已就绪，等待提交 Cheng 分析',
                    now(), time.time(), time.time() + 1800, json.dumps(payload, ensure_ascii=False),
                ),
            )
            for slot, (blob, notice) in enumerate(attachments[:4]):
                c.execute(
                    'INSERT OR REPLACE INTO chat_media_inputs VALUES(?, ?, ?, ?)',
                    (job_id, slot, json.dumps(blob), notice),
                )
            c.execute(
                "UPDATE share_review_items SET extracted_text=?, state='queued', job_id=?, detail='素材就绪，已排队交由 Cheng 点评' WHERE message_id=?",
                (extracted_text[:4000], job_id, mid),
            )
            log(c, 'share_review.queued', f'message={mid}; job={job_id}; kind={kind}; attachments={len(attachments[:4])}')
