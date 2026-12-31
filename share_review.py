"""Automatic summary & AI-perspective commentary for forwarded articles, Channels videos & MP4 videos."""
import gzip
from html import unescape
from html.parser import HTMLParser
import http.client
import io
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
        '请根据文章或视频的实际体裁提炼最核心的事实、关键数据、技术逻辑或实操步骤，拒绝套用死板模板；'
        '最后结合当前 AI 行业趋势给出有深度的锐评或可落地启发，不要编造未提供的信息。'
    ),
}

MAX_HTML_BYTES = 2 * 1024 * 1024
MAX_ARTICLE_CHARS = 8000
MAX_ARTICLE_IMAGE_BYTES = 8 * 1024 * 1024
MAX_VIDEO_BYTES = 60 * 1024 * 1024
USER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36'
)

_DECORATIVE_IMG_HINTS = (
    'qrcode', 'avatar', 'headimg', 'emoji', 'smiley', 'reward',
    'icon_', '/icon', 'spacer', 'blank.gif', '1x1',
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
        self.og_image = ''
        self.js_content_depth = 0
        self.article_depth = 0
        self.js_parts = []
        self.article_parts = []
        self.body_parts = []
        self.js_images = []
        self.article_images = []
        self.body_images = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attr_map = {k.lower(): (v or '') for k, v in attrs if k}
        if tag == 'title':
            self.in_title = True
            return
        if tag == 'meta':
            name = (attr_map.get('name') or attr_map.get('property') or '').lower()
            content = attr_map.get('content', '').strip()
            if content and name in ('description', 'og:description') and not self.meta_desc:
                self.meta_desc = content
            elif content and name in ('og:image', 'twitter:image') and not self.og_image:
                self.og_image = content
            return
        if tag in self.SKIP_TAGS:
            self.skip_depth += 1
            return
        if self.skip_depth:
            return
        if attr_map.get('id') in ('js_content', 'img_content', 'js_image_content') or self.js_content_depth:
            self.js_content_depth += 1
        if tag in ('article', 'main') or self.article_depth:
            self.article_depth += 1
        if tag == 'img':
            self._record_img(attr_map)
            return
        if tag in self.BLOCK_TAGS:
            self._append('\n')

    def _record_img(self, attr_map):
        candidate = ''
        for key in ('data-src', 'data-original', 'data-actualsrc', 'data-lazy-src', 'src'):
            val = attr_map.get(key, '').strip()
            if val and not val.lower().startswith(('data:', 'javascript:', 'about:')):
                candidate = val
                break
        if not candidate:
            return
        meta_blob = ' '.join((
            candidate,
            attr_map.get('class', ''),
            attr_map.get('id', ''),
            attr_map.get('alt', ''),
        )).lower()
        if any(h in meta_blob for h in _DECORATIVE_IMG_HINTS):
            return
        for w_key in ('data-w', 'width'):
            raw_w = re.sub(r'[^0-9]', '', attr_map.get(w_key, ''))
            if raw_w and int(raw_w) < 180:
                return
        if self.js_content_depth:
            self.js_images.append(candidate)
        if self.article_depth:
            self.article_images.append(candidate)
        self.body_images.append(candidate)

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

    def extract_images(self, html_raw='', base_url=''):
        """Return deduplicated content image URLs (body <img>, WeChat swipe album cdn_url, or og:image)."""
        chosen = self.js_images or self.article_images or self.body_images
        candidates = list(chosen)
        # Support WeChat Official Account multi-image swipe posts (picture_page_info_list)
        if not candidates and html_raw:
            for m in re.finditer(r'''cdn_url\s*:\s*['"](https?://mmbiz\.qpic\.cn/[^'"]+)['"]''', html_raw):
                raw_u = m.group(1).replace('\\x26amp;', '&').replace('\\x26', '&').replace('\\/', '/')
                candidates.append(unescape(raw_u))
        body_len = len(self._clean(self.js_parts or self.article_parts or self.body_parts))
        if not candidates and self.og_image and body_len < 200:
            candidates.append(self.og_image)

        urls = []
        seen = set()
        for raw_u in candidates:
            u = unescape(raw_u.strip())
            if base_url:
                u = urljoin(base_url, u)
            parts = urlsplit(u)
            if parts.scheme not in ('http', 'https') or not parts.hostname:
                continue
            if u not in seen:
                seen.add(u)
                urls.append(u)
            if len(urls) >= 8:
                break
        return urls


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


def fetch_article_content(url, *, timeout=10):
    """Fetch public article HTML with SSRF protection; extract readable text and content image URLs."""
    current = (url or '').strip()
    if not current:
        return '', [], '未提供文章链接'
    for _ in range(5):
        parts = urlsplit(current)
        if parts.scheme not in ('http', 'https') or not parts.hostname or parts.username or parts.password:
            return '', [], '文章链接协议或格式不支持自动抓取'
        port = parts.port or (443 if parts.scheme == 'https' else 80)
        if port not in (80, 443):
            return '', [], '文章链接端口不在允许范围'
        host = parts.hostname.encode('idna').decode('ascii').lower()
        try:
            ips = _resolve_public_ips(host, port)
        except Exception:
            return '', [], '文章链接解析失败或指向非公网地址'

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
                    return '', [], '文章链接重定向无效'
                current = urljoin(current, loc)
                continue
            if resp.status != 200:
                return '', [], f'网页返回状态码 HTTP {resp.status}'
            ctype = (resp.getheader('Content-Type') or '').lower()
            if ctype and not any(t in ctype for t in ('text/', 'html', 'xml', 'json')):
                return '', [], '链接不是网页正文格式'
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
            images = parser.extract_images(html, current)
            if not text and not images:
                return '', [], '网页未提取到可见正文或正文图片（可能需要登录或动态渲染）'
            prefix = f'网页标题：{page_title}\n' if page_title else ''
            if meta_desc and meta_desc not in (text or '')[:300]:
                prefix += f'页面简介：{meta_desc}\n'
            combined = (prefix + text).strip()[:MAX_ARTICLE_CHARS]
            return combined, images, ''
        except Exception:
            return '', [], '抓取网页正文超时或连接失败'
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    return '', [], '文章链接重定向次数过多'


def fetch_article_text(url, *, timeout=10):
    """Fetch public article HTML with SSRF protection and extract readable plain text."""
    text, _, note = fetch_article_content(url, timeout=timeout)
    return text, note


_DEFAULT_FETCH_ARTICLE_TEXT = fetch_article_text


def fetch_public_image(url, *, referer='', timeout=8):
    """Download a public article image with SSRF validation and bounded byte limit."""
    current = (url or '').strip()
    if not current:
        return b''
    for _ in range(3):
        parts = urlsplit(current)
        if parts.scheme not in ('http', 'https') or not parts.hostname or parts.username or parts.password:
            return b''
        port = parts.port or (443 if parts.scheme == 'https' else 80)
        if port not in (80, 443):
            return b''
        host = parts.hostname.encode('idna').decode('ascii').lower()
        try:
            ips = _resolve_public_ips(host, port)
        except Exception:
            return b''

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
                'Accept': 'image/webp,image/apng,image/*,*/*;q=0.8',
            }
            if referer:
                headers['Referer'] = referer
            conn.request('GET', target_path, headers=headers)
            resp = conn.getresponse()
            if resp.status in (301, 302, 303, 307, 308):
                loc = resp.getheader('Location', '').strip()
                resp.read(1024)
                if not loc:
                    return b''
                current = urljoin(current, loc)
                continue
            if resp.status != 200:
                return b''
            ctype = (resp.getheader('Content-Type') or '').lower()
            if ctype and not (ctype.startswith('image/') or 'octet-stream' in ctype):
                return b''
            raw = resp.read(MAX_ARTICLE_IMAGE_BYTES + 1)
            if not raw or len(raw) > MAX_ARTICLE_IMAGE_BYTES:
                return b''
            return raw
        except Exception:
            return b''
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    return b''


def slice_or_fit_article_image(raw_bytes, *, avail_slots=4):
    """Filter decorative banners, flatten transparency onto white, and slice tall infographics into readable JPEGs."""
    if not raw_bytes or avail_slots <= 0:
        return []
    try:
        from PIL import Image, ImageOps
        im = Image.open(io.BytesIO(raw_bytes))
        w, h = im.size
        if w < 220 or h < 140 or w * h > 60_000_000:
            return []
        # Skip thin horizontal divider bars / "click to follow" banners
        if w / max(1, h) > 6.8:
            return []
        if im.mode in ('RGBA', 'LA') or (im.mode == 'P' and 'transparency' in im.info):
            rgba = im.convert('RGBA')
            bg = Image.new('RGB', rgba.size, '#FFFFFF')
            bg.paste(rgba, (0, 0), rgba)
            im = bg
        else:
            im = im.convert('RGB')

        # Tall infographic / long-scroll image: slice vertically with 80px overlap so small text stays crisp
        if h >= 2000 and (h / max(1, w)) >= 2.4 and avail_slots >= 2:
            if w > 1440:
                new_h = max(1, int(round(h * (1440.0 / w))))
                im = im.resize((1440, new_h), Image.Resampling.LANCZOS)
                w, h = im.size
            n_slices = min(avail_slots, max(2, min(4, (h + 1100) // 2000)))
            step = h / n_slices
            overlap = 80
            outputs = []
            for idx in range(n_slices):
                top = max(0, int(idx * step) - (overlap // 2 if idx > 0 else 0))
                bot = min(h, int((idx + 1) * step) + (overlap // 2 if idx < n_slices - 1 else 0))
                if bot - top < 120:
                    continue
                part = im.crop((0, top, w, bot))
                if part.width > 1440 or part.height > 3600:
                    part = ImageOps.contain(part, (1440, 3600), method=Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                part.save(buf, format='JPEG', quality=88, optimize=True)
                outputs.append((buf.getvalue(), f'公众号长图分段 {idx + 1}/{n_slices}（自上而下连续阅读）'))
            return outputs

        if w > 1600 or h > 2400:
            im = ImageOps.contain(im, (1600, 2400), method=Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format='JPEG', quality=88, optimize=True)
        return [(buf.getvalue(), '')]
    except Exception:
        return []


def collect_article_images(image_urls, *, article_url='', max_slots=4):
    """Download and normalize up to max_slots content JPEGs / long-image slices from an article."""
    if not image_urls or max_slots <= 0:
        return []
    parts = urlsplit(article_url or '')
    referer = f'{parts.scheme}://{parts.netloc}/' if parts.scheme in ('http', 'https') and parts.netloc else ''
    results = []
    started = time.monotonic()
    for img_url in image_urls[:6]:
        if len(results) >= max_slots or (time.monotonic() - started) > 18.0:
            break
        raw = fetch_public_image(img_url, referer=referer, timeout=8)
        if not raw:
            continue
        prepared = slice_or_fit_article_image(raw, avail_slots=max_slots - len(results))
        for jpg_bytes, label in prepared:
            results.append((jpg_bytes, label))
            if len(results) >= max_slots:
                break
    total_regular = sum(1 for _, lbl in results if not lbl)
    reg_idx = 0
    labeled = []
    for jpg_bytes, lbl in results:
        if lbl:
            labeled.append((jpg_bytes, lbl))
        else:
            reg_idx += 1
            labeled.append((jpg_bytes, f'公众号正文图片 {reg_idx}/{total_regular}'))
    return labeled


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
                      j.response AS job_response,
                      i.state AS image_state
               FROM share_review_items s
               LEFT JOIN real_bot_jobs j ON j.id = s.job_id
               LEFT JOIN wechat_image_drafts i ON i.id = s.job_id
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
            img_state = item.pop('image_state', None)
            item['image'] = (
                {'url': '/api/shares/image/' + item['job_id'], 'state': img_state}
                if img_state and item.get('job_id')
                else None
            )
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
    def _preview_from_card(card):
        if not isinstance(card, dict):
            return ''
        parts = []
        title = str(card.get('title') or '').strip()
        lead = str(card.get('lead') or '').replace('**', '').strip()
        if title:
            parts.append(title)
        if lead:
            parts.append(lead)
        for blk in (card.get('blocks') or [])[:3]:
            if not isinstance(blk, dict):
                continue
            btype = blk.get('type')
            if btype == 'callout' and blk.get('text'):
                parts.append(str(blk['text']).replace('**', '').strip())
            elif btype == 'points':
                for pt in (blk.get('items') or [])[:2]:
                    if isinstance(pt, dict) and (pt.get('title') or pt.get('text')):
                        t = f"{pt.get('title')}: {pt.get('text')}" if pt.get('title') and pt.get('text') else (pt.get('title') or pt.get('text'))
                        parts.append(str(t).replace('**', '').strip())
        return ' ｜ '.join(p for p in parts if p)[:600]

    @classmethod
    def parse_result(cls, text):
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
                card = d.get('card') if isinstance(d.get('card'), dict) else None
                body = str(d.get('text') or '').strip()[:1900]
                if decision == 'reply':
                    preview = cls._preview_from_card(card) if card else ''
                    effective_text = body or preview
                    if not effective_text and not (card and card.get('blocks')):
                        return {'decision': 'skip', 'reason': reason or '内容为空，跳过发送', 'text': ''}
                    res = {'decision': 'reply', 'reason': reason, 'text': effective_text[:1900]}
                    if card:
                        res['card'] = card
                    return res
                return {'decision': 'skip', 'reason': reason, 'text': ''}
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
               WHERE s.state IN ('queued', 'waiting', 'received', 'image_draft', 'uploading', 'submitting', 'image_sending')'''
        )
        if not rows:
            return
        with self.db.tx() as c:
            for r in rows:
                js = r['job_state']
                mapped = 'failed' if js == 'expired' else js
                if mapped in (
                    'sent', 'draft', 'image_draft', 'uploading', 'submitting', 'image_sending',
                    'skipped', 'failed', 'cancelled', 'uncertain',
                ) and r['item_state'] != mapped:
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
                        (mapped, detail, r['message_id']),
                    )
                elif js == 'waiting' and r['item_state'] == 'queued':
                    c.execute(
                        "UPDATE share_review_items SET state='waiting', detail='已提交 Cheng，等待提炼与排版' WHERE message_id=?",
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
            active_states = "('queued','waiting','received','image_draft','uploading','submitting','image_sending','sent','draft')"
            recent_hour = self.db.rows(
                f"SELECT count(*) AS n FROM share_review_items WHERE state IN {active_states} AND created_epoch>?",
                (now_ts - 3600,),
            )[0]['n']
            if recent_hour >= p['max_per_hour']:
                self._update_item(mid, state='skipped', detail=f'已达到本群每小时 {p["max_per_hour"]} 条点评上限，本次跳过')
                return
            last_sent = self.db.rows(
                f"SELECT max(created_epoch) AS ts FROM share_review_items WHERE message_id<>? AND state IN {active_states}",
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
            self._update_item(mid, state='preparing', started_prepare=time.time(), detail='正在抓取文章正文与配图')
            if fetch_article_text is not _DEFAULT_FETCH_ARTICLE_TEXT:
                extracted_text, fetch_note = fetch_article_text(item['url'])
                image_urls = []
            else:
                extracted_text, image_urls, fetch_note = fetch_article_content(item['url'])
            # Strip metadata prefix lines when measuring actual body length
            body_only = '\n'.join(
                ln for ln in (extracted_text or '').splitlines()
                if not ln.startswith(('网页标题：', '页面简介：'))
            ).strip()
            if image_urls:
                # Image-heavy / infographic posts (< 900 chars) get all 4 visual slots; long text articles get up to 2 key charts
                slot_budget = 4 if len(body_only) < 900 else 2
                self._update_item(mid, detail='正在提取公众号正文图片以供多模态识别')
                for jpg_bytes, img_notice in collect_article_images(image_urls, article_url=item['url'], max_slots=slot_budget):
                    try:
                        blob = self.b.media.bytes.put(jpg_bytes, 'image/jpeg', 'image')
                        attachments.append((blob, img_notice))
                    except Exception:
                        continue
            if attachments and len(body_only) < 300:
                fetch_note = (
                    f'该公众号文章主要以图片/长图形式呈现内容（已提取 {len(attachments)} 张正文图片/分段图放入 attachments），'
                    '请务必用本次 callback_token 下载查看全部图片，完整识别图中的文字、表格与核心观点后再提炼总结。'
                )
            elif attachments:
                fetch_note = f'除正文文字外，已提取 {len(attachments)} 张文章核心配图放入 attachments，可下载查看图中的架构图、海报或数据表。'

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
            # Separate actual MP4 video variants from WeChat's JPEG video-thumbnail asset
            thumb_asset = next((a for a in assets if a['variant'] == 'thumbnail' and a['state'] == 'available'), None)
            mp4_assets = [a for a in assets if a['variant'] != 'thumbnail']
            variant_rank = {'normal': 0, 'standard': 1, 'original': 2, 'encoded': 3}
            mp4_assets.sort(key=lambda a: (0 if a['state'] == 'available' else 1, variant_rank.get(a['variant'], 9)))
            # Filter out permanently dead variants when another downloadable MP4 variant exists
            viable_mp4 = [
                a for a in mp4_assets
                if a['state'] in ('available', 'pending') or (a['state'] == 'failed' and a['retryable'] and not item['retried'])
            ]
            if not viable_mp4:
                if thumb_asset:
                    try:
                        raw_thumb = self.b.wechat.adapter.file_content(thumb_asset)
                        norm_thumb = normalize_incoming_media(raw_thumb, thumb_asset['mime'] or 'image/jpeg', 'image')
                        blob = self.b.media.bytes.put(norm_thumb, thumb_asset['mime'] or 'image/jpeg', 'image')
                        attachments.append((blob, '群短视频首帧缩略图'))
                        fetch_note = '微信客户端未开放该大体积视频原流下载，仅提供视频首帧画面；请基于首帧画面与标题谨慎判断，若信息不足或属于无关娱乐动画请按规则 skip，勿编造未看到的后续画面。'
                    except Exception:
                        self._update_item(mid, state='failed', detail='微信拒绝下载该群视频流，且首帧读取失败')
                        return
                else:
                    self._update_item(mid, state='failed', detail='微信未提供可下载的视频流（可能原片过大或已过期）')
                    return
            else:
                best = viable_mp4[0]
                if best['state'] != 'available':
                    if time.time() - started > 90:
                        self._update_item(mid, state='failed', detail='视频下载超过 90 秒超时，已跳过')
                        return
                    if best['state'] == 'failed':
                        self._update_item(mid, retried=1, detail='正在重试视频下载')
                        try:
                            self.b.wechat.adapter.retry_download(best['job_id'], best['id'])
                        except Exception:
                            pass
                        return
                    if item['asset_id'] != best['id'] or not item['dl_job_id']:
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
                if duration >= 6.0:
                    frame_stamps = [duration * 0.15, duration * 0.50, duration * 0.85]
                elif duration >= 2.0:
                    frame_stamps = [duration * 0.2, duration * 0.75]
                else:
                    frame_stamps = [0.2]
                for f_idx, frame_jpg in enumerate(frames[:3]):
                    blob = self.b.media.bytes.put(frame_jpg, 'image/jpeg', 'image')
                    ts_sec = int(frame_stamps[f_idx]) if f_idx < len(frame_stamps) else 0
                    ts_tag = f'{ts_sec // 60:02d}:{ts_sec % 60:02d}'
                    attachments.append((blob, f'群短视频关键帧 {f_idx + 1}/{min(3, len(frames))} [{ts_tag}]（总时长约 {int(duration)} 秒）'))
                if audio_bytes:
                    blob = self.b.media.bytes.put(audio_bytes, 'audio/mpeg', 'voice')
                    attachments.append((blob, f'群短视频音轨（前 {min(55, int(duration) or 55)} 秒）'))
                fetch_note = f'已从群内短视频（约 {int(duration)} 秒）抽取 {len(frames[:3])} 张关键帧和' + ('音轨，请看图并听音后总结点评。' if audio_bytes else '无音轨，请看关键帧总结点评。')

        # Build structured Bot job (Neo-Brutalist dynamic block image card output)
        job_id = str(uuid.uuid4())
        kind_cn = {'article': '公众号文章/网页链接', 'channel': '微信视频号卡片', 'video': '群内短视频'}[kind]
        filter_rule = (
            '【智能筛选规则】先判断内容是否与 AI、人工智能、大模型、科技产品、软件开发、商业模式、创业或职场效率相关。'
            '如果明显属于纯生活琐事、美食娱乐、八卦、情感鸡汤或无关广告，必须返回 {"decision":"skip","reason":"简短原因"}，保持沉默不发到群里。'
            if p['ai_only']
            else '无论主题如何，都尽量提炼核心内容并结合当下 AI 视角给出有启发性的点评，返回 decision="reply"。'
        )
        payload = {
            'schema': 'share_review_v2',
            'question': f'请分析群友转发的{kind_cn}「{item["title"][:60]}」，按 instructions 中的动态积木 JSON 规范输出总结卡片数据（平台将直接渲染为新粗野主义信息长图发到群里）。',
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
                + ('以及 attachments 中的文章正文图片/长图分段/视频关键帧/音轨/封面图（务必用本次 callback_token 实际下载查看图片文字与画面细节）' if attachments else '')
                + '完成分析，输出结构化 JSON 供平台渲染为「新粗野主义」总结长图。\n'
                + filter_rule + '\n'
                + '【非固定模板·动态积木规则】不要死板套用同一套目录！请根据这篇内容的真实体裁，从下方积木池里自由挑选最契合的 2–5 个积木组合成 blocks（无对应信息时绝不硬凑；视频类无需你输出图片块，平台会自动嵌入抽帧画面）：\n'
                + '1. quote（有高价值原话金句/人物发声时用）：{"type":"quote","accent":"pink","text":"原话金句","author":"发言人·头衔"}\n'
                + '2. stats（有关键量化指标/跑分/规模数字时用，1-3项）：{"type":"stats","items":[{"value":"25万+","label":"指标说明","color":"yellow"}]}\n'
                + '3. points（核心事实/论点提炼，style 可选 "cards" 分卡或 "stacked" 紧凑分隔）：{"type":"points","section_title":"核心要点提炼","section_tag":"KEY POINTS","style":"cards","items":[{"badge":"01","color":"yellow","title":"精炼小标题","text":"展开说明，可用 **重点词** 做荧光高亮"}]}\n'
                + '4. table（多维度对比/技术清单/活动时间地点要素时用）：{"type":"table","section_title":"关键信息清单","section_tag":"DETAILS","key_color":"yellow","rows":[["维度","具体内容，支持 **重点高亮**"]]}\n'
                + '5. steps（实操教程/视频演示步骤/演进脉络时用，2-4步）：{"type":"steps","section_title":"核心流程拆解","section_tag":"WORKFLOW","items":[{"code":"STEP 01","color":"yellow","title":"步骤标题","desc":"简短说明"}]}\n'
                + '6. dual_cards（亮点vs短板/正反观点/新旧方案对比时用）：{"type":"dual_cards","section_title":"亮点 vs 边界","section_tag":"PROS & CONS","left":{"title":"PROS · 优势亮点","color":"green","items":["要点1"]},"right":{"title":"CONS · 局限边界","color":"pink","items":["要点1"]}}\n'
                + '7. tags（涉及技术栈/工具清单/核心概念词时用）：{"type":"tags","section_title":"涉及工具与关键词","section_tag":"TAGS","items":["标签1","标签2"]}\n'
                + '8. callout（风险提示/省流结论/结尾必带的 CHENG 锐评）：{"type":"callout","color":"blue","label":"CHENG 锐评","title":"一针见血的判断标题","text":"结合当前 AI 行业趋势与落地启发给出有见地的点评，支持 **关键结论** 高亮"}\n'
                + '颜色名仅限：yellow / pink / green / blue / orange / white。请善用 **关键词** 标记核心结论（渲染器会自动画上高对比平涂荧光底块），不要使用 Emoji。\n'
                + '【严格输出格式】只返回一个合法 JSON 对象（不要包裹多余解释）：\n'
                + '{"decision":"reply","reason":"相关判断理由","card":{"eyebrow":"简短英文分类如 AI AGENT / INDUSTRY","title":"直击重点的主标题（22字内）","lead":"一句话核心导语（支持 **重点词** 高亮，90字内）","sticker":"右上角斜贴纸2-4字（如 深度拆解/行业风向/视频拆解/实测干货/安全预警）","hero_color":"yellow或white或blue或green","hero_chips":["可选短标签1","可选短标签2"],"blocks":[...按内容自由组合的积木...]}}'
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
