"""Neo-Brutalism dynamic block image renderer for forwarded articles & video summaries."""
from datetime import datetime
import hashlib
import io
import json
from pathlib import Path
import re

from integrations import Invalid
from schedule_parser import TZ

ROOT = Path(__file__).resolve().parent
VENDOR_REG = ROOT / 'vendor/NotoSansCJKsc-Regular.otf'
VENDOR_BOLD = ROOT / 'vendor/NotoSansCJKsc-Bold.otf'

# Official Neo-Brutalism palette tokens
BLACK = '#000000'
CREAM = '#FFF6E5'
WHITE = '#FFFFFF'
YELLOW = '#FFD23F'
PINK = '#FF8FD6'
GREEN = '#B8F15A'
BLUE = '#7AA2FF'
ORANGE = '#FF7A45'

PALETTE = {
    'cream': CREAM,
    'white': WHITE,
    'yellow': YELLOW,
    'pink': PINK,
    'green': GREEN,
    'blue': BLUE,
    'orange': ORANGE,
    'black': BLACK,
}
SAFE_CARD_COLORS = {'white', 'yellow', 'pink', 'green', 'blue', 'orange'}

CANVAS_W = 1200
PAD_X = 64
CONTENT_W = CANVAS_W - PAD_X * 2  # 1072
MAX_HEIGHT = 8192

BORDER_MAIN = 4
BORDER_SUB = 3
SHADOW_SM = 4
SHADOW_MD = 8
SHADOW_LG = 14
DOT_STEP = 40

WEEKDAYS = ('MON', 'TUE', 'WED', 'THU', 'FRI', 'SAT', 'SUN')


def _clean_text(text, *, keep_newlines=False):
    """Strip unsupported non-BMP emoji / control glyphs to avoid tofu boxes across Linux & Windows."""
    if not text:
        return ''
    s = str(text)
    # Replace common symbol glyphs that may be missing in CJK bold fonts
    s = s.replace('✓', '+').replace('✔', '+').replace('✕', 'x').replace('✖', 'x')
    out = []
    for ch in s:
        code = ord(ch)
        if ch in ('\r', '\u200b', '\u200c', '\u200d', '\ufeff', '\ufe0e', '\ufe0f'):
            continue
        if ch == '\n':
            out.append('\n' if keep_newlines else ' ')
            continue
        if code < 32 or code > 0xFFFF:
            continue
        out.append(ch)
    cleaned = ''.join(out)
    if keep_newlines:
        lines = [re.sub(r'[ \t]+', ' ', ln).strip() for ln in cleaned.splitlines()]
        return '\n'.join(ln for ln in lines if ln)
    return re.sub(r'\s+', ' ', cleaned).strip()


def _clip(text, limit, *, keep_newlines=False):
    cleaned = _clean_text(text, keep_newlines=keep_newlines)
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)].rstrip() + '…'


def _pick_color(name, default):
    key = str(name or '').strip().lower()
    return key if key in SAFE_CARD_COLORS else default


def _format_date_label(created_at=''):
    dt = None
    if created_at:
        try:
            dt = datetime.fromisoformat(str(created_at))
            if dt.tzinfo is not None:
                dt = dt.astimezone(TZ)
        except Exception:
            dt = None
    if dt is None:
        dt = datetime.now(TZ)
    return f'{dt.strftime("%Y.%m.%d")} {WEEKDAYS[dt.weekday()]}'


def _fallback_blocks_from_text(raw_text):
    """Convert plain-text or legacy summary/commentary text into dynamic Neo-Brutalist blocks."""
    cleaned = _clean_text(raw_text, keep_newlines=True)
    if not cleaned:
        raise ValueError('Empty summary text')

    summary_lines = []
    comment_lines = []
    in_comment = False
    for ln in cleaned.splitlines():
        plain_hdr = re.sub(r'^[#*•\-0-9.、\s]+', '', ln).strip()
        if any(plain_hdr.startswith(k) for k in ('AI 视角点评', 'AI视角点评', 'AI 点评', 'AI点评', '深度点评', '点评与启发', 'Cheng 锐评')):
            in_comment = True
            rest = re.sub(r'^(?:AI\s*视角点评|AI\s*点评|深度点评|点评与启发|Cheng\s*锐评)[：:\s]*', '', plain_hdr).strip()
            if rest:
                comment_lines.append(rest)
            continue
        if any(plain_hdr.startswith(k) for k in ('内容摘要', '核心要点', '核心摘要', '摘要')):
            rest = re.sub(r'^(?:内容摘要|核心要点|核心摘要|摘要)[：:\s]*', '', plain_hdr).strip()
            if rest:
                summary_lines.append(rest)
            continue
        if in_comment:
            comment_lines.append(ln)
        else:
            summary_lines.append(ln)

    bullet_re = re.compile(r'^(?:[•·\-*]|(?:\d{1,2}[.、)]))\s*(.+)$')
    points = []
    lead_candidates = []
    for ln in summary_lines:
        m = bullet_re.match(ln)
        body = m.group(1).strip() if m else ln.strip()
        if not body:
            continue
        if not m and not points and not lead_candidates and len(summary_lines) > 1:
            lead_candidates.append(body)
            continue
        title = ''
        text_part = body
        colon_m = re.match(r'^\*\*([^*]{2,24})\*\*[：:\s]+(.+)$', body) or re.match(r'^([^：:，。]{2,18})[：:]\s*(.+)$', body)
        if colon_m:
            title = colon_m.group(1).strip()
            text_part = colon_m.group(2).strip()
        points.append({
            'badge': f'{len(points) + 1:02d}',
            'title': _clip(title, 36),
            'text': _clip(text_part, 240),
        })

    if not points and lead_candidates:
        points.append({'badge': '01', 'title': '核心内容', 'text': _clip(' '.join(lead_candidates), 320)})
        lead_candidates = []

    blocks = []
    if points:
        blocks.append({
            'type': 'points',
            'section_title': '核心要点提炼',
            'section_tag': 'KEY POINTS',
            'style': 'cards' if len(points) <= 4 else 'stacked',
            'items': points[:6],
        })
    if comment_lines:
        blocks.append({
            'type': 'callout',
            'color': 'blue',
            'label': 'CHENG 锐评',
            'title': 'AI 视角洞察与启发',
            'text': _clip(' '.join(re.sub(r'^[•·\-*]\s*', '', c) for c in comment_lines), 480),
        })
    lead = _clip(lead_candidates[0] if lead_candidates else points[0]['text'], 220)
    return lead, blocks


def _sanitize_block(blk):
    if not isinstance(blk, dict):
        return None
    btype = str(blk.get('type') or '').strip().lower()
    sec_title = _clip(blk.get('section_title', ''), 32)
    sec_tag = _clip(blk.get('section_tag', ''), 20).upper()
    sec_color = _pick_color(blk.get('section_color'), 'white')
    base = {}
    if sec_title:
        base['section_title'] = sec_title
        if sec_tag:
            base['section_tag'] = sec_tag
        base['section_color'] = sec_color

    if btype == 'quote':
        txt = _clip(blk.get('text', ''), 280)
        if not txt:
            return None
        if not (txt.startswith('“') or txt.startswith('"') or txt.startswith('「')):
            txt = f'“{txt}”'
        return {
            **base,
            'type': 'quote',
            'color': _pick_color(blk.get('color'), 'white'),
            'accent': _pick_color(blk.get('accent'), 'pink'),
            'text': txt,
            'author': _clip(blk.get('author', ''), 64),
        }

    if btype == 'stats':
        raw_items = blk.get('items')
        if not isinstance(raw_items, list):
            return None
        items = []
        default_cols = ('yellow', 'green', 'blue')
        for idx, it in enumerate(raw_items[:3]):
            if not isinstance(it, dict):
                continue
            val = _clip(it.get('value', ''), 18)
            lbl = _clip(it.get('label', ''), 28)
            if val and lbl:
                items.append({
                    'value': val,
                    'label': lbl,
                    'color': _pick_color(it.get('color'), default_cols[idx % 3]),
                })
        return {**base, 'type': 'stats', 'items': items} if items else None

    if btype == 'points':
        raw_items = blk.get('items')
        if not isinstance(raw_items, list):
            return None
        items = []
        for idx, it in enumerate(raw_items[:6]):
            if isinstance(it, str):
                txt = _clip(it, 260)
                if txt:
                    items.append({'badge': f'{idx + 1:02d}', 'title': '', 'text': txt, 'color': ''})
                continue
            if not isinstance(it, dict):
                continue
            title = _clip(it.get('title', ''), 40)
            txt = _clip(it.get('text', ''), 260)
            if not title and not txt:
                continue
            badge = _clip(it.get('badge', ''), 8) or f'{idx + 1:02d}'
            color = _pick_color(it.get('color'), '') if it.get('color') else ''
            items.append({'badge': badge, 'title': title, 'text': txt, 'color': color})
        if not items:
            return None
        style = 'stacked' if blk.get('style') == 'stacked' else 'cards'
        return {**base, 'type': 'points', 'style': style, 'items': items}

    if btype == 'table':
        raw_rows = blk.get('rows')
        if not isinstance(raw_rows, list):
            return None
        rows = []
        for r in raw_rows[:8]:
            if isinstance(r, (list, tuple)) and len(r) >= 2:
                k, v = _clip(r[0], 24), _clip(r[1], 180)
            elif isinstance(r, dict):
                k = _clip(r.get('key') or r.get('label') or '', 24)
                v = _clip(r.get('value') or r.get('text') or '', 180)
            else:
                continue
            if k and v:
                rows.append([k, v])
        if not rows:
            return None
        return {
            **base,
            'type': 'table',
            'key_color': _pick_color(blk.get('key_color'), 'yellow'),
            'rows': rows,
        }

    if btype == 'steps':
        raw_items = blk.get('items')
        if not isinstance(raw_items, list):
            return None
        items = []
        for idx, it in enumerate(raw_items[:4]):
            if not isinstance(it, dict):
                continue
            title = _clip(it.get('title', ''), 28)
            desc = _clip(it.get('desc') or it.get('text') or '', 110)
            if not title and not desc:
                continue
            code = _clip(it.get('code', ''), 12) or f'STEP 0{idx + 1}'
            color = _pick_color(it.get('color'), '') if it.get('color') else ''
            items.append({'code': code, 'title': title or code, 'desc': desc, 'color': color})
        if len(items) < 2:
            return None
        return {**base, 'type': 'steps', 'items': items}

    if btype == 'dual_cards':
        left_raw = blk.get('left')
        right_raw = blk.get('right')
        if not isinstance(left_raw, dict) or not isinstance(right_raw, dict):
            return None
        def clean_side(side, def_title, def_col):
            raw_list = side.get('items')
            if not isinstance(raw_list, list):
                return None
            pts = [_clip(x, 140) for x in raw_list[:5] if _clip(x, 140)]
            if not pts:
                return None
            return {
                'title': _clip(side.get('title', ''), 26) or def_title,
                'color': _pick_color(side.get('color'), def_col),
                'items': pts,
            }
        left = clean_side(left_raw, '亮点与优势', 'green')
        right = clean_side(right_raw, '局限与边界', 'pink')
        if not left or not right:
            return None
        return {**base, 'type': 'dual_cards', 'left': left, 'right': right}

    if btype == 'tags':
        raw_items = blk.get('items')
        if not isinstance(raw_items, list):
            return None
        tags = [_clip(x, 24) for x in raw_items[:12] if _clip(x, 24)]
        return {**base, 'type': 'tags', 'items': tags} if tags else None

    if btype == 'callout':
        txt = _clip(blk.get('text', ''), 460)
        if not txt:
            return None
        return {
            **base,
            'type': 'callout',
            'color': _pick_color(blk.get('color'), 'blue'),
            'label': _clip(blk.get('label', ''), 16) or 'CHENG 锐评',
            'title': _clip(blk.get('title', ''), 42),
            'text': txt,
        }

    return None


def build_share_card(parsed, item, *, media_frames=None, bot_name=''):
    """Normalize parsed Bot output + item metadata into a deterministic Neo-Brutalist card document."""
    kind = item.get('kind', 'article')
    kind_meta = {
        'article': ('公众号总结', 'green', 'yellow', 'OFFICIAL ACCOUNT / DIGEST', '深度解读'),
        'channel': ('视频号总结', 'yellow', 'green', 'CHANNELS / VIDEO DIGEST', '视频号拆解'),
        'video': ('视频分享总结', 'yellow', 'blue', 'VIDEO BREAKDOWN / MULTIMODAL', '视频拆解'),
    }.get(kind, ('内容总结', 'green', 'yellow', 'CONTENT DIGEST', '核心提炼'))
    kind_label, kind_color, def_hero_color, def_eyebrow, def_sticker = kind_meta

    source_name = _clip(item.get('source_name', ''), 36)
    orig_title = _clip(item.get('title', ''), 80)
    if not source_name:
        source_name = {
            'article': '群内公众号 / 网页分享',
            'channel': '微信视频号分享',
            'video': '群内短视频分享',
        }.get(kind, '群内分享')

    card_in = parsed.get('card') if isinstance(parsed, dict) and isinstance(parsed.get('card'), dict) else None
    blocks = []
    lead = ''
    title = ''
    eyebrow = ''
    sticker = ''
    sticker_color = 'orange'
    hero_color = def_hero_color
    hero_chips = []

    if card_in:
        title = _clip(card_in.get('title', ''), 72)
        eyebrow = _clip(card_in.get('eyebrow', ''), 44).upper()
        lead = _clip(card_in.get('lead', ''), 280)
        sticker = _clip(card_in.get('sticker', ''), 8)
        sticker_color = _pick_color(card_in.get('sticker_color'), 'orange' if def_hero_color != 'orange' else 'yellow')
        hero_color = _pick_color(card_in.get('hero_color'), def_hero_color)
        if sticker_color == hero_color:
            sticker_color = 'yellow' if hero_color != 'yellow' else 'orange'
        if isinstance(card_in.get('hero_chips'), list):
            hero_chips = [_clip(c, 22) for c in card_in['hero_chips'][:4] if _clip(c, 22)]
        if isinstance(card_in.get('blocks'), list):
            for raw_b in card_in['blocks'][:7]:
                clean_b = _sanitize_block(raw_b)
                if clean_b:
                    blocks.append(clean_b)

    if not blocks:
        fallback_text = (parsed.get('text') if isinstance(parsed, dict) else str(parsed or '')) or ''
        fb_lead, blocks = _fallback_blocks_from_text(fallback_text)
        if not lead:
            lead = fb_lead

    title = title or orig_title or ('视频核心总结' if kind in ('video', 'channel') else '文章核心总结')
    eyebrow = eyebrow or def_eyebrow
    sticker = sticker or def_sticker

    # Inject real video keyframes / Channels cover right below Hero card when available
    valid_frames = []
    for entry in (media_frames or [])[:3]:
        if isinstance(entry, (list, tuple)) and len(entry) == 2 and isinstance(entry[1], (bytes, bytearray)) and entry[1]:
            valid_frames.append((_clip(entry[0], 14), bytes(entry[1])))
    if valid_frames and kind in ('video', 'channel'):
        frame_block = {
            'type': 'media_frames',
            'section_title': '关键画面直击' if kind == 'video' else '视频号封面速览',
            'section_tag': f'{len(valid_frames)} KEYFRAMES' if kind == 'video' else 'COVER',
            'frames': valid_frames,
            'caption': (
                f'实拍抽帧 · 共截取 {len(valid_frames)} 处关键节点画面辅助多模态理解'
                if kind == 'video'
                else (f'来源：{source_name}' if source_name else '')
            ),
        }
        blocks.insert(0, frame_block)

    angle_choices = (-3.6, -3.0, 3.0, 3.5)
    digest_byte = hashlib.md5(title.encode('utf-8')).digest()[0]
    sticker_angle = angle_choices[digest_byte % len(angle_choices)]

    shared_prefix = {
        'article': '来自群内公众号分享',
        'channel': '来自群内视频号分享',
        'video': '来自群内视频分享 · 多模态解析',
    }.get(kind, '来自群内分享')
    if item.get('source_name'):
        shared_by = f'{shared_prefix} · 来源：{_clip(item["source_name"], 24)}'
    else:
        shared_by = shared_prefix

    clean_bot = _clip(bot_name, 16)
    brand = f'{clean_bot} · 微桥解读' if clean_bot else 'CHENG · 微桥智能解读'

    return {
        'kind': kind,
        'kind_label': kind_label,
        'kind_color': kind_color,
        'source': source_name,
        'date': _format_date_label(item.get('created_at', '')),
        'hero_color': hero_color,
        'eyebrow': eyebrow,
        'title': title,
        'lead': lead,
        'hero_chips': hero_chips,
        'sticker': sticker,
        'sticker_color': sticker_color,
        'sticker_angle': sticker_angle,
        'shared_by': shared_by,
        'brand': brand,
        'blocks': blocks,
    }


def _resolve_fonts(font_path=None):
    reg_candidates = []
    if font_path:
        reg_candidates.append(Path(font_path))
    reg_candidates.extend([
        VENDOR_REG,
        Path('/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc'),
        Path('/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc'),
        Path('C:/Windows/Fonts/msyh.ttc'),
        Path('C:/Windows/Fonts/simhei.ttf'),
    ])
    regular = next((p for p in reg_candidates if p and p.exists()), None)
    if regular is None:
        raise FileNotFoundError('No usable CJK regular font found')

    bold_candidates = [
        VENDOR_BOLD,
        Path('/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc'),
        Path('/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc'),
        Path('C:/Windows/Fonts/msyhbd.ttc'),
    ]
    if font_path:
        fp = Path(font_path)
        if 'Regular' in fp.name:
            bold_candidates.insert(0, fp.with_name(fp.name.replace('Regular', 'Bold')))
    bold = next((p for p in bold_candidates if p and p.exists()), regular)

    mono_candidates = [
        Path('/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf'),
        Path('C:/Windows/Fonts/consolab.ttf'),
        Path('C:/Windows/Fonts/DejaVuSansMono-Bold.ttf'),
    ]
    mono = next((p for p in mono_candidates if p and p.exists()), bold)
    return regular, bold, mono


class _BrutalPainter:
    def __init__(self, font_path=None):
        from PIL import Image, ImageDraw
        self.reg_path, self.bold_path, self.mono_path = _resolve_fonts(font_path)
        self.font_cache = {}
        self.probe = ImageDraw.Draw(Image.new('RGB', (8, 8)))

    def font(self, size, weight='regular'):
        from PIL import ImageFont
        key = (size, weight)
        if key not in self.font_cache:
            path = (
                self.mono_path if weight == 'mono'
                else self.bold_path if weight == 'bold'
                else self.reg_path
            )
            self.font_cache[key] = ImageFont.truetype(str(path), size)
        return self.font_cache[key]

    @staticmethod
    def is_ascii_mono(text):
        return bool(text) and all(32 <= ord(c) <= 126 for c in text)

    def text_w(self, text, size, weight='regular'):
        if weight == 'mono' and not self.is_ascii_mono(text):
            weight = 'bold'
        return self.probe.textlength(text, font=self.font(size, weight))

    def parse_rich_tokens(self, text):
        parts = re.split(r'(\*\*[^*]+\*\*)', str(text or ''))
        raw_tokens = []
        tok_re = re.compile(r'[A-Za-z0-9._%+:/-]+|\s+|.')
        for part in parts:
            if not part:
                continue
            hl = part.startswith('**') and part.endswith('**') and len(part) > 4
            content = part[2:-2] if hl else part
            for m in tok_re.findall(content):
                raw_tokens.append((m, hl))

        no_start = set('，。、；：！？）》」』】〉》”!?,.:;)]}%')
        no_end = set('（《「『【〈《“([{#¥$')
        tokens = []
        i = 0
        while i < len(raw_tokens):
            tok, hl = raw_tokens[i]
            if tok in no_end and i + 1 < len(raw_tokens) and not raw_tokens[i + 1][0].isspace():
                nxt_tok, nxt_hl = raw_tokens[i + 1]
                if hl == nxt_hl:
                    tokens.append((tok + nxt_tok, hl, False))
                else:
                    tokens.append((tok, hl, False))
                    tokens.append((nxt_tok, nxt_hl, True))
                i += 2
                continue
            if tok in no_start and tokens and not tokens[-1][0].isspace():
                prev_tok, prev_hl, prev_glued = tokens[-1]
                if prev_hl == hl:
                    tokens[-1] = (prev_tok + tok, prev_hl, prev_glued)
                else:
                    tokens.append((tok, hl, True))
                i += 1
                continue
            tokens.append((tok, hl, False))
            i += 1
        return tokens

    @staticmethod
    def _merge_line(spans):
        merged = []
        for s, hl in spans:
            if merged and merged[-1][1] == hl:
                merged[-1] = (merged[-1][0] + s, hl)
            else:
                merged.append((s, hl))
        if merged:
            last_s, last_hl = merged[-1]
            merged[-1] = (last_s.rstrip(), last_hl)
            if not merged[-1][0]:
                merged.pop()
        return merged

    def wrap_rich(self, text, size, max_w, base_weight='regular'):
        lines = []
        for raw_para in _clean_text(text, keep_newlines=True).split('\n'):
            para = raw_para.strip()
            if not para:
                continue
            raw_toks = self.parse_rich_tokens(para)
            units = []
            for tok_s, tok_hl, glued in raw_toks:
                if glued and units:
                    units[-1].append((tok_s, tok_hl))
                else:
                    units.append([(tok_s, tok_hl)])

            cur_line = []
            cur_w = 0.0
            for unit in units:
                if not cur_line and len(unit) == 1 and unit[0][0].isspace():
                    continue
                uw = 0.0
                for seg_s, seg_hl in unit:
                    w_mode = 'bold' if (seg_hl or base_weight == 'bold') else base_weight
                    uw += self.text_w(seg_s, size, w_mode) + (6 if seg_hl else 0)
                if uw > max_w and len(unit) == 1 and len(unit[0][0]) > 1:
                    seg_s, seg_hl = unit[0]
                    w_mode = 'bold' if (seg_hl or base_weight == 'bold') else base_weight
                    for ch in seg_s:
                        cw = self.text_w(ch, size, w_mode)
                        if cur_line and cur_w + cw > max_w:
                            lines.append(self._merge_line(cur_line))
                            cur_line = [(ch, seg_hl)]
                            cur_w = cw
                        else:
                            cur_line.append((ch, seg_hl))
                            cur_w += cw
                    continue
                if cur_line and cur_w + uw > max_w:
                    lines.append(self._merge_line(cur_line))
                    if len(unit) == 1 and unit[0][0].isspace():
                        cur_line = []
                        cur_w = 0.0
                    else:
                        cur_line = list(unit)
                        cur_w = uw
                else:
                    cur_line.extend(unit)
                    cur_w += uw
            if cur_line:
                lines.append(self._merge_line(cur_line))
        return lines

    def wrap_plain(self, text, size, max_w, weight='regular'):
        rich_lines = self.wrap_rich(str(text or '').replace('**', ''), size, max_w, weight)
        return [''.join(s for s, _ in ln) for ln in rich_lines]

    def truncate(self, text, size, max_w, weight='regular'):
        t = _clean_text(text)
        if self.text_w(t, size, weight) <= max_w:
            return t
        ell = '…'
        ew = self.text_w(ell, size, weight)
        out = ''
        for ch in t:
            if self.text_w(out + ch, size, weight) + ew > max_w:
                break
            out += ch
        return (out or t[:1]) + ell

    @staticmethod
    def draw_box(draw, box, fill=WHITE, border=BORDER_MAIN, shadow=SHADOW_MD):
        x0, y0, x1, y1 = [int(v) for v in box]
        if shadow > 0:
            draw.rectangle((x0 + shadow, y0 + shadow, x1 + shadow, y1 + shadow), fill=BLACK)
        draw.rectangle((x0, y0, x1, y1), fill=fill, outline=BLACK, width=border)

    @staticmethod
    def draw_pill(draw, box, fill=WHITE, border=BORDER_SUB, shadow=0):
        x0, y0, x1, y1 = [int(v) for v in box]
        rad = max(1, (y1 - y0) // 2)
        if shadow > 0:
            draw.rounded_rectangle((x0 + shadow, y0 + shadow, x1 + shadow, y1 + shadow), radius=rad, fill=BLACK)
        draw.rounded_rectangle((x0, y0, x1, y1), radius=rad, fill=fill, outline=BLACK, width=border)

    def draw_rich_lines(self, draw, x, y, lines, size, lh, *, base_weight='regular', color=BLACK, hl_fill=YELLOW):
        cy = y
        ref_font = self.font(size, 'bold')
        bbox = ref_font.getbbox('国Ag')
        top_off = bbox[1] - 3
        bot_off = bbox[3] + 4
        for line in lines:
            cx = x
            for seg, hl in line:
                w_mode = 'bold' if (hl or base_weight == 'bold') else base_weight
                seg_w = self.text_w(seg, size, w_mode)
                if hl:
                    cx += 3
                    draw.rectangle(
                        (int(cx - 3), int(cy + top_off), int(cx + seg_w + 3), int(cy + bot_off)),
                        fill=hl_fill,
                    )
                    draw.text((cx, cy), seg, font=self.font(size, w_mode), fill=BLACK, anchor='lt')
                    cx += seg_w + 4
                else:
                    draw.text((cx, cy), seg, font=self.font(size, w_mode), fill=color, anchor='lt')
                    cx += seg_w
            cy += lh
        return cy

    def make_tilted_sticker(self, text, fill=ORANGE, angle=-3.5):
        from PIL import Image, ImageDraw, ImageFont
        scale = 4
        font_sz = 26 * scale
        f = ImageFont.truetype(str(self.bold_path), font_sz)
        bbox = f.getbbox(text)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        pad_x = 28 * scale
        pad_y = 14 * scale
        bw = int(tw + pad_x * 2)
        bh = int(th + pad_y * 2)
        sh = 5 * scale
        bd = 4 * scale
        margin = 16 * scale

        layer = Image.new('RGBA', (bw + sh + margin * 2, bh + sh + margin * 2), (0, 0, 0, 0))
        d = ImageDraw.Draw(layer)
        x0, y0 = margin, margin
        d.rectangle((x0 + sh, y0 + sh, x0 + bw + sh, y0 + bh + sh), fill=BLACK)
        d.rectangle((x0, y0, x0 + bw, y0 + bh), fill=fill, outline=BLACK, width=bd)
        tx = x0 + (bw - tw) / 2 - bbox[0]
        ty = y0 + (bh - th) / 2 - bbox[1]
        d.text((tx, ty), text, font=f, fill=BLACK)

        rotated = layer.rotate(angle, resample=Image.Resampling.BICUBIC, expand=True)
        target_size = (max(1, rotated.width // scale), max(1, rotated.height // scale))
        return rotated.resize(target_size, Image.Resampling.LANCZOS)


def _layout_and_paint(doc, out_path, *, font_path=None, compact=False):
    from PIL import Image, ImageDraw, ImageOps

    p = _BrutalPainter(font_path)
    s = 0.84 if compact else 1.0
    ops = []
    stickers = []

    y = int(48 * s)
    hero_fill = PALETTE.get(doc.get('hero_color', 'yellow'), YELLOW)

    # 1. Top Structural Metadata Bar
    bar_h = 54 if compact else 56
    kind_badge = _clean_text(doc.get('kind_label', '公众号总结'))
    kind_fill = PALETTE.get(doc.get('kind_color', 'green'), GREEN)
    date_label = _clean_text(doc.get('date', ''))
    kb_w = int(p.text_w(kind_badge, 22, 'bold') + 36)
    ops.append(('box', (PAD_X, y, PAD_X + kb_w, y + bar_h), kind_fill, BORDER_MAIN, SHADOW_SM))
    ops.append(('text', (PAD_X + kb_w / 2, y + bar_h / 2), kind_badge, 22, 'bold', BLACK, 'mm'))

    meta_x = PAD_X + kb_w + 16
    date_w = p.text_w(date_label, 21, 'mono')
    max_src_w = max(160, PAD_X + CONTENT_W - meta_x - date_w - 64)
    source_label = p.truncate(doc.get('source', ''), 22, max_src_w, 'bold')
    ops.append(('box', (meta_x, y, PAD_X + CONTENT_W, y + bar_h), WHITE, BORDER_MAIN, SHADOW_SM))
    ops.append(('text', (meta_x + 22, y + bar_h / 2), source_label, 22, 'bold', BLACK, 'lm'))
    ops.append(('text', (PAD_X + CONTENT_W - 22, y + bar_h / 2), date_label, 21, 'mono', BLACK, 'rm'))
    y += bar_h + int(28 * s)

    # 2. Hero Card
    hero_pad_x = 40
    hero_pad_y = int(36 * s)
    hero_inner_w = CONTENT_W - hero_pad_x * 2

    eyebrow = _clean_text(doc.get('eyebrow', ''))
    title_sz = 46 if compact else 52
    title_lh = int(title_sz * 1.30)
    lead_sz = 24 if compact else 26
    lead_lh = int(lead_sz * 1.62)

    title_lines = p.wrap_plain(doc.get('title', ''), title_sz, hero_inner_w, 'bold') or ['内容解读']
    lead_lines = p.wrap_rich(doc.get('lead', ''), lead_sz, hero_inner_w, 'regular')
    meta_chips = [_clean_text(c) for c in (doc.get('hero_chips') or []) if _clean_text(c)]

    hy = y + hero_pad_y
    hero_ops = []
    if eyebrow:
        eb_txt = p.truncate(eyebrow, 20, hero_inner_w - 180, 'mono')
        eb_w = int(p.text_w(eb_txt, 20, 'mono') + 32)
        eb_h = 38
        hero_ops.append(('box', (PAD_X + hero_pad_x, hy, PAD_X + hero_pad_x + eb_w, hy + eb_h), BLACK, 0, 0))
        hero_ops.append(('text', (PAD_X + hero_pad_x + eb_w / 2, hy + eb_h / 2), eb_txt, 20, 'mono', YELLOW, 'mm'))
        hy += eb_h + int(20 * s)

    for tl in title_lines:
        hero_ops.append(('text', (PAD_X + hero_pad_x, hy), tl, title_sz, 'bold', BLACK, 'lt'))
        hy += title_lh

    if lead_lines:
        hy += int(14 * s)
        hero_ops.append(('line', (PAD_X + hero_pad_x, hy, PAD_X + CONTENT_W - hero_pad_x, hy), BLACK, 3))
        hy += int(20 * s)
        lead_hl = WHITE if hero_fill in (YELLOW, GREEN) else YELLOW
        hero_ops.append(('rich', (PAD_X + hero_pad_x, hy), lead_lines, lead_sz, lead_lh, 'regular', BLACK, lead_hl))
        hy += len(lead_lines) * lead_lh

    if meta_chips:
        hy += int(16 * s)
        cx = PAD_X + hero_pad_x
        chip_h = 42
        for ch_text in meta_chips:
            disp = p.truncate(ch_text, 20, 300, 'bold')
            cw = int(p.text_w(disp, 20, 'bold') + 28)
            if cx + cw > PAD_X + CONTENT_W - hero_pad_x and cx > PAD_X + hero_pad_x:
                cx = PAD_X + hero_pad_x
                hy += chip_h + 12
            hero_ops.append(('box', (cx, hy, cx + cw, hy + chip_h), WHITE, BORDER_SUB, SHADOW_SM))
            hero_ops.append(('text', (cx + cw / 2, hy + chip_h / 2), disp, 20, 'bold', BLACK, 'mm'))
            cx += cw + 14
        hy += chip_h

    hero_bottom = hy + hero_pad_y
    ops.append(('box', (PAD_X, y, PAD_X + CONTENT_W, hero_bottom), hero_fill, BORDER_MAIN, SHADOW_LG))
    ops.extend(hero_ops)

    sticker_text = _clean_text(doc.get('sticker', ''))
    if sticker_text:
        st_fill = PALETTE.get(doc.get('sticker_color', 'orange'), ORANGE)
        st_angle = float(doc.get('sticker_angle', -3.5))
        stickers.append((sticker_text, st_fill, st_angle, PAD_X + CONTENT_W - 24, y - 18))

    y = hero_bottom + SHADOW_LG + int(28 * s)

    def add_section_header(num_str, sec_title, tag_right='', bar_fill=WHITE):
        nonlocal y
        sh_h = 58 if compact else 64
        ops.append(('box', (PAD_X, y, PAD_X + CONTENT_W, y + sh_h), bar_fill, BORDER_MAIN, SHADOW_MD))
        num_w = 76
        ops.append(('box', (PAD_X, y, PAD_X + num_w, y + sh_h), BLACK, BORDER_MAIN, 0))
        ops.append(('text', (PAD_X + num_w / 2, y + sh_h / 2), num_str, 26, 'mono', YELLOW, 'mm'))
        ops.append(('text', (PAD_X + num_w + 22, y + sh_h / 2), p.truncate(sec_title, 30, 660, 'bold'), 28 if compact else 30, 'bold', BLACK, 'lm'))
        if tag_right:
            pill_txt = f'[ {tag_right} ]'
            pw = int(p.text_w(pill_txt, 19, 'mono') + 32)
            ph = 38
            px = PAD_X + CONTENT_W - 20 - pw
            py = y + (sh_h - ph) // 2
            ops.append(('pill', (px, py, px + pw, py + ph), WHITE, BORDER_SUB, 0))
            ops.append(('text', (px + pw / 2, py + ph / 2), pill_txt, 19, 'mono', BLACK, 'mm'))
        y += sh_h + int(22 * s)

    # 3. Dynamic Blocks
    body_sz = 22 if compact else 24
    body_lh = int(body_sz * 1.62)
    sec_counter = 0

    for blk in doc.get('blocks', []):
        btype = blk.get('type')
        if blk.get('section_title'):
            sec_counter += 1
            num_str = f'{sec_counter:02d}'
            sh_fill = PALETTE.get(blk.get('section_color', 'white'), WHITE)
            add_section_header(num_str, blk['section_title'], blk.get('section_tag', ''), sh_fill)

        if btype == 'quote':
            q_fill = PALETTE.get(blk.get('color', 'white'), WHITE)
            accent_c = PALETTE.get(blk.get('accent', 'pink'), PINK)
            pad_l, pad_r, pad_y = 52, 36, int(28 * s)
            q_sz = 24 if compact else 26
            q_lh = int(q_sz * 1.62)
            q_lines = p.wrap_rich(blk['text'], q_sz, CONTENT_W - pad_l - pad_r, 'bold')
            if not q_lines:
                continue
            author = _clean_text(blk.get('author', ''))
            qh = pad_y * 2 + len(q_lines) * q_lh + (38 if author else 0)
            ops.append(('box', (PAD_X, y, PAD_X + CONTENT_W, y + qh), q_fill, BORDER_MAIN, SHADOW_MD))
            ops.append(('box', (PAD_X, y, PAD_X + 22, y + qh), accent_c, BORDER_MAIN, 0))
            qy = y + pad_y
            ops.append(('rich', (PAD_X + pad_l, qy), q_lines, q_sz, q_lh, 'bold', BLACK, YELLOW))
            qy += len(q_lines) * q_lh
            if author:
                ops.append(('text', (PAD_X + pad_l, qy + 8), f'—— {p.truncate(author, 21, CONTENT_W - pad_l - pad_r, "regular")}', 21, 'regular', BLACK, 'lt'))
            y += qh + int(28 * s)

        elif btype == 'stats':
            items = blk.get('items', [])[:3]
            if not items:
                continue
            cols = len(items)
            gap = 24
            cw = (CONTENT_W - gap * (cols - 1)) // cols
            card_h = int(168 * s)
            plaque_h = int(78 * s)
            for idx, st in enumerate(items):
                cx = PAD_X + idx * (cw + gap)
                c_fill = PALETTE.get(st.get('color', 'yellow'), YELLOW)
                ops.append(('box', (cx, y, cx + cw, y + card_h), c_fill, BORDER_MAIN, SHADOW_MD))
                ops.append(('box', (cx + 18, y + 18, cx + cw - 18, y + 18 + plaque_h), BLACK, BORDER_SUB, 0))
                val_color = YELLOW if c_fill != YELLOW else WHITE
                val_str = p.truncate(st['value'], 38 if compact else 40, cw - 52, 'bold')
                ops.append(('text', (cx + cw / 2, y + 18 + plaque_h / 2), val_str, 38 if compact else 40, 'bold', val_color, 'mm'))
                lbl_str = p.truncate(st['label'], 22, cw - 32, 'bold')
                ops.append(('text', (cx + cw / 2, y + 18 + plaque_h + (card_h - 18 - plaque_h) / 2), lbl_str, 21 if compact else 22, 'bold', BLACK, 'mm'))
            y += card_h + int(30 * s)

        elif btype == 'points':
            items = blk.get('items', [])
            if not items:
                continue
            style = blk.get('style', 'cards')
            badge_colors = (YELLOW, GREEN, BLUE, ORANGE, PINK)
            if style == 'cards':
                for idx, pt in enumerate(items):
                    pad_x = 32
                    pad_y = int(26 * s)
                    badge_txt = _clean_text(pt.get('badge')) or f'{idx + 1:02d}'
                    b_fill = PALETTE.get(pt.get('color', ''), None) or badge_colors[idx % len(badge_colors)]
                    bw = max(58, int(p.text_w(badge_txt, 22, 'mono') + 24))
                    bh = 44
                    title_str = _clean_text(pt.get('title', ''))
                    t_sz = 26 if compact else 28
                    t_lh = int(t_sz * 1.38)
                    t_lines = p.wrap_plain(title_str, t_sz, CONTENT_W - pad_x * 2 - bw - 20, 'bold') if title_str else []
                    b_max_w = (CONTENT_W - pad_x * 2) if t_lines else (CONTENT_W - pad_x * 2 - bw - 20)
                    b_lines = p.wrap_rich(pt.get('text', ''), body_sz, b_max_w, 'regular')

                    if t_lines:
                        header_h = max(bh, len(t_lines) * t_lh)
                        card_h = pad_y + header_h + (int(14 * s) + len(b_lines) * body_lh if b_lines else 0) + pad_y
                        ops.append(('box', (PAD_X, y, PAD_X + CONTENT_W, y + card_h), WHITE, BORDER_MAIN, SHADOW_MD))
                        ops.append(('box', (PAD_X + pad_x, y + pad_y, PAD_X + pad_x + bw, y + pad_y + bh), b_fill, BORDER_SUB, SHADOW_SM))
                        ops.append(('text', (PAD_X + pad_x + bw / 2, y + pad_y + bh / 2), badge_txt, 22, 'mono', BLACK, 'mm'))
                        ty = y + pad_y + 3
                        for tl in t_lines:
                            ops.append(('text', (PAD_X + pad_x + bw + 20, ty), tl, t_sz, 'bold', BLACK, 'lt'))
                            ty += t_lh
                        if b_lines:
                            ops.append(('rich', (PAD_X + pad_x, y + pad_y + header_h + int(14 * s)), b_lines, body_sz, body_lh, 'regular', BLACK, YELLOW))
                    else:
                        if not b_lines:
                            continue
                        card_h = pad_y * 2 + max(bh, len(b_lines) * body_lh)
                        ops.append(('box', (PAD_X, y, PAD_X + CONTENT_W, y + card_h), WHITE, BORDER_MAIN, SHADOW_MD))
                        ops.append(('box', (PAD_X + pad_x, y + pad_y, PAD_X + pad_x + bw, y + pad_y + bh), b_fill, BORDER_SUB, SHADOW_SM))
                        ops.append(('text', (PAD_X + pad_x + bw / 2, y + pad_y + bh / 2), badge_txt, 22, 'mono', BLACK, 'mm'))
                        ops.append(('rich', (PAD_X + pad_x + bw + 20, y + pad_y + 2), b_lines, body_sz, body_lh, 'regular', BLACK, YELLOW))
                    y += card_h + int(20 * s)
                y += int(10 * s)
            else:
                row_ops = []
                cy = y
                pad_x = 32
                for idx, pt in enumerate(items):
                    if idx > 0:
                        row_ops.append(('line', (PAD_X, cy, PAD_X + CONTENT_W, cy), BLACK, 3))
                    ry = cy + int(24 * s)
                    badge_txt = _clean_text(pt.get('badge')) or f'{idx + 1:02d}'
                    b_fill = PALETTE.get(pt.get('color', ''), None) or badge_colors[idx % len(badge_colors)]
                    bw = max(54, int(p.text_w(badge_txt, 21, 'mono') + 22))
                    bh = 40
                    row_ops.append(('box', (PAD_X + pad_x, ry, PAD_X + pad_x + bw, ry + bh), b_fill, BORDER_SUB, SHADOW_SM))
                    row_ops.append(('text', (PAD_X + pad_x + bw / 2, ry + bh / 2), badge_txt, 21, 'mono', BLACK, 'mm'))
                    tx = PAD_X + pad_x + bw + 20
                    tw_avail = PAD_X + CONTENT_W - pad_x - tx
                    combined = f"**{pt['title']}**：{pt['text']}" if pt.get('title') and pt.get('text') else (pt.get('title') or pt.get('text') or '')
                    lines = p.wrap_rich(combined, body_sz, tw_avail, 'regular')
                    row_ops.append(('rich', (tx, ry + 1), lines, body_sz, body_lh, 'regular', BLACK, YELLOW))
                    cy = ry + max(bh, len(lines) * body_lh) + int(24 * s)
                ops.append(('box', (PAD_X, y, PAD_X + CONTENT_W, cy), WHITE, BORDER_MAIN, SHADOW_MD))
                ops.extend(row_ops)
                y = cy + int(28 * s)

        elif btype == 'table':
            rows = blk.get('rows', [])
            if not rows:
                continue
            key_w = 228
            val_w = CONTENT_W - key_w
            key_bg = PALETTE.get(blk.get('key_color', 'yellow'), YELLOW)
            cell_sz = 21 if compact else 23
            cell_lh = int(cell_sz * 1.6)
            t_ops = []
            div_ops = []
            cy = y
            for idx, (k_str, v_str) in enumerate(rows):
                if idx > 0:
                    div_ops.append(('line', (PAD_X, cy, PAD_X + CONTENT_W, cy), BLACK, 3))
                k_lines = p.wrap_plain(k_str, cell_sz, key_w - 40, 'bold') or ['项目']
                v_lines = p.wrap_rich(v_str, cell_sz, val_w - 44, 'regular') or [[('—', False)]]
                rh = max(len(k_lines), len(v_lines)) * cell_lh + int(32 * s)
                ky = cy + int(16 * s)
                for kl in k_lines:
                    t_ops.append(('text', (PAD_X + 22, ky), kl, cell_sz, 'bold', BLACK, 'lt'))
                    ky += cell_lh
                t_ops.append(('rich', (PAD_X + key_w + 22, cy + int(16 * s)), v_lines, cell_sz, cell_lh, 'regular', BLACK, GREEN))
                cy += rh
            ops.append(('box', (PAD_X, y, PAD_X + CONTENT_W, cy), WHITE, BORDER_MAIN, SHADOW_MD))
            ops.append(('rect_fill', (PAD_X, y, PAD_X + key_w, cy), key_bg))
            ops.extend(div_ops)
            ops.append(('line', (PAD_X + key_w, y, PAD_X + key_w, cy), BLACK, 3))
            ops.append(('box_border', (PAD_X, y, PAD_X + CONTENT_W, cy), BORDER_MAIN))
            ops.extend(t_ops)
            y = cy + int(28 * s)

        elif btype == 'media_frames':
            frames = blk.get('frames', [])
            if not frames:
                continue
            caption = _clean_text(blk.get('caption', ''))
            pad = 22
            inner_w = CONTENT_W - pad * 2
            n = len(frames)
            gap = 16
            fw = (inner_w - gap * (n - 1)) // n
            fh = int(fw * 9 / 16) if n > 1 else int(fw * 0.48)
            box_h = pad + fh + (44 if caption else 0) + pad
            ops.append(('box', (PAD_X, y, PAD_X + CONTENT_W, y + box_h), WHITE, BORDER_MAIN, SHADOW_MD))
            for idx, (ts_lbl, raw_jpg) in enumerate(frames):
                fx = PAD_X + pad + idx * (fw + gap)
                fy = y + pad
                ops.append(('image', (fx, fy, fw, fh), raw_jpg))
                if ts_lbl:
                    tw = int(p.text_w(ts_lbl, 18, 'mono') + 20)
                    ops.append(('box', (fx + 10, fy + 10, fx + 10 + tw, fy + 40), YELLOW, BORDER_SUB, 0))
                    ops.append(('text', (fx + 10 + tw / 2, fy + 25), ts_lbl, 18, 'mono', BLACK, 'mm'))
            if caption:
                ops.append(('text', (PAD_X + pad, y + pad + fh + 14), p.truncate(caption, 21, inner_w, 'bold'), 21, 'bold', BLACK, 'lt'))
            y += box_h + int(28 * s)

        elif btype == 'steps':
            steps = blk.get('items', [])[:4]
            if not steps:
                continue
            n = len(steps)
            gap = 22
            sw = (CONTENT_W - gap * (n - 1)) // n
            step_colors = (YELLOW, GREEN, BLUE, PINK)
            st_t_sz = 24 if compact else 26
            st_t_lh = int(st_t_sz * 1.35)
            st_d_sz = 20 if compact else 21
            st_d_lh = int(st_d_sz * 1.52)
            max_h = 0
            prepared = []
            for st in steps:
                t_lines = p.wrap_plain(st['title'], st_t_sz, sw - 36, 'bold')
                d_lines = p.wrap_plain(st.get('desc', ''), st_d_sz, sw - 36, 'regular')
                h = 58 + len(t_lines) * st_t_lh + (8 + len(d_lines) * st_d_lh if d_lines else 0) + 22
                max_h = max(max_h, h)
                prepared.append((st, t_lines, d_lines))
            for idx, (st, t_lines, d_lines) in enumerate(prepared):
                sx = PAD_X + idx * (sw + gap)
                c_fill = PALETTE.get(st.get('color', ''), None) or step_colors[idx % len(step_colors)]
                ops.append(('box', (sx, y, sx + sw, y + max_h), WHITE, BORDER_MAIN, SHADOW_MD))
                ops.append(('box', (sx, y, sx + sw, y + 44), c_fill, BORDER_MAIN, 0))
                step_code = _clean_text(st.get('code')) or f'STEP 0{idx + 1}'
                ops.append(('text', (sx + 18, y + 22), step_code, 19, 'mono', BLACK, 'lm'))
                sy = y + 58
                for tl in t_lines:
                    ops.append(('text', (sx + 18, sy), tl, st_t_sz, 'bold', BLACK, 'lt'))
                    sy += st_t_lh
                sy += 6
                for dl in d_lines:
                    ops.append(('text', (sx + 18, sy), dl, st_d_sz, 'regular', BLACK, 'lt'))
                    sy += st_d_lh
                if idx < n - 1:
                    ay = y + max_h // 2
                    ops.append(('line', (sx + sw + 2, ay, sx + sw + gap - 2, ay), BLACK, 4))
            y += max_h + int(30 * s)

        elif btype == 'dual_cards':
            left, right = blk['left'], blk['right']
            gap = 26
            cw = (CONTENT_W - gap) // 2
            dc_sz = 21 if compact else 23
            dc_lh = int(dc_sz * 1.56)
            cols_data = ((PAD_X, left, GREEN), (PAD_X + cw + gap, right, PINK))
            rendered_cols = []
            max_ch = 0
            for cx, col, def_c in cols_data:
                c_fill = PALETTE.get(col.get('color', ''), def_c)
                head = p.truncate(col.get('title', ''), 24, cw - 72, 'bold')
                b_wrapped = [p.wrap_rich(b, dc_sz, cw - 68, 'regular') for b in col.get('items', [])]
                b_wrapped = [ln for ln in b_wrapped if ln]
                ch = 88 + sum(len(lines) * dc_lh + 14 for lines in b_wrapped) + 16
                max_ch = max(max_ch, ch)
                rendered_cols.append((cx, c_fill, head, b_wrapped))
            for cx, c_fill, head, b_wrapped in rendered_cols:
                ops.append(('box', (cx, y, cx + cw, y + max_ch), c_fill, BORDER_MAIN, SHADOW_MD))
                ops.append(('box', (cx + 24, y + 24, cx + cw - 24, y + 72), BLACK, BORDER_SUB, 0))
                ops.append(('text', (cx + cw / 2, y + 48), head, 23 if compact else 24, 'bold', WHITE, 'mm'))
                by = y + 90
                for lines in b_wrapped:
                    ops.append(('box', (cx + 24, by + 9, cx + 38, by + 23), BLACK, 0, 0))
                    ops.append(('rich', (cx + 50, by), lines, dc_sz, dc_lh, 'regular', BLACK, WHITE))
                    by += len(lines) * dc_lh + 14
            y += max_ch + int(30 * s)

        elif btype == 'tags':
            tags = [_clean_text(t) for t in blk.get('items', []) if _clean_text(t)]
            if not tags:
                continue
            cx = PAD_X
            tag_h = 48
            colors = (WHITE, YELLOW, GREEN, PINK, BLUE)
            for idx, tg in enumerate(tags):
                disp = p.truncate(tg, 22, 360, 'bold')
                tw = int(p.text_w(disp, 22, 'bold') + 36)
                if cx + tw > PAD_X + CONTENT_W and cx > PAD_X:
                    cx = PAD_X
                    y += tag_h + 16
                ops.append(('box', (cx, y, cx + tw, y + tag_h), colors[idx % len(colors)], BORDER_SUB, SHADOW_SM))
                ops.append(('text', (cx + tw / 2, y + tag_h / 2), disp, 22, 'bold', BLACK, 'mm'))
                cx += tw + 16
            y += tag_h + int(30 * s)

        elif btype == 'callout':
            c_fill = PALETTE.get(blk.get('color', 'blue'), BLUE)
            label = _clean_text(blk.get('label', 'CHENG 锐评')) or 'CHENG 锐评'
            title = _clean_text(blk.get('title', ''))
            pad_x = 36
            pad_y = int(30 * s)
            inner_w = CONTENT_W - pad_x * 2
            lw = int(p.text_w(label, 20, 'bold') + 34)
            lh_pill = 40
            co_t_sz = 27 if compact else 30
            co_t_lh = int(co_t_sz * 1.35)
            co_b_sz = 23 if compact else 25
            co_b_lh = int(co_b_sz * 1.64)
            t_lines = p.wrap_plain(title, co_t_sz, max(200, inner_w - lw - 20), 'bold') if title else []
            b_lines = p.wrap_rich(blk.get('text', ''), co_b_sz, inner_w, 'regular')
            if not b_lines:
                continue
            top_h = max(lh_pill, len(t_lines) * co_t_lh)
            ch = pad_y + top_h + int(18 * s) + len(b_lines) * co_b_lh + pad_y
            ops.append(('box', (PAD_X, y, PAD_X + CONTENT_W, y + ch), c_fill, BORDER_MAIN, SHADOW_MD))
            ops.append(('pill', (PAD_X + pad_x, y + pad_y, PAD_X + pad_x + lw, y + pad_y + lh_pill), WHITE, BORDER_SUB, SHADOW_SM))
            ops.append(('text', (PAD_X + pad_x + lw / 2, y + pad_y + lh_pill / 2), label, 20, 'bold', BLACK, 'mm'))
            if t_lines:
                ty = y + pad_y + 2
                for tl in t_lines:
                    ops.append(('text', (PAD_X + pad_x + lw + 18, ty), tl, co_t_sz, 'bold', BLACK, 'lt'))
                    ty += co_t_lh
            hl_c = WHITE if c_fill in (YELLOW, GREEN) else YELLOW
            ops.append(('rich', (PAD_X + pad_x, y + pad_y + top_h + int(18 * s)), b_lines, co_b_sz, co_b_lh, 'regular', BLACK, hl_c))
            y += ch + int(30 * s)

    # 4. Footer Signature Strip
    y += 6
    foot_h = 68
    brand_right = _clean_text(doc.get('brand', 'CHENG · 微桥智能解读'))
    br_w = int(p.text_w(brand_right, 21, 'bold') + 34)
    shared_by = p.truncate(doc.get('shared_by', '来自群内分享'), 22, CONTENT_W - br_w - 68, 'regular')
    ops.append(('box', (PAD_X, y, PAD_X + CONTENT_W, y + foot_h), BLACK, BORDER_MAIN, 0))
    ops.append(('text', (PAD_X + 26, y + foot_h / 2), shared_by, 22, 'regular', WHITE, 'lm'))
    ops.append(('box', (PAD_X + CONTENT_W - 16 - br_w, y + 12, PAD_X + CONTENT_W - 16, y + foot_h - 12), YELLOW, 0, 0))
    ops.append(('text', (PAD_X + CONTENT_W - 16 - br_w / 2, y + foot_h / 2), brand_right, 21, 'bold', BLACK, 'mm'))

    total_h = int(y + foot_h + 52)
    if total_h > MAX_HEIGHT:
        return None, total_h

    canvas = Image.new('RGB', (CANVAS_W, total_h), CREAM)
    draw = ImageDraw.Draw(canvas)

    for gy in range(28, total_h - 16, DOT_STEP):
        for gx in range(28, CANVAS_W - 16, DOT_STEP):
            draw.ellipse((gx - 1, gy - 1, gx + 2, gy + 2), fill=BLACK)

    for op in ops:
        tag = op[0]
        if tag == 'box':
            _, box, fill_c, bd, sh = op
            p.draw_box(draw, box, fill=fill_c, border=bd, shadow=sh)
        elif tag == 'box_border':
            _, box, bd = op
            draw.rectangle([int(v) for v in box], outline=BLACK, width=bd)
        elif tag == 'pill':
            _, box, fill_c, bd, sh = op
            p.draw_pill(draw, box, fill=fill_c, border=bd, shadow=sh)
        elif tag == 'rect_fill':
            _, box, fill_c = op
            draw.rectangle([int(v) for v in box], fill=fill_c)
        elif tag == 'line':
            _, coords, col, w = op
            draw.line([int(v) for v in coords], fill=col, width=w)
        elif tag == 'text':
            _, pos, txt, sz, wt, col, anc = op
            actual_wt = 'bold' if (wt == 'mono' and not p.is_ascii_mono(txt)) else wt
            draw.text(pos, txt, font=p.font(sz, actual_wt), fill=col, anchor=anc)
        elif tag == 'rich':
            _, (rx, ry), rlines, sz, lh, bwt, col, hlc = op
            p.draw_rich_lines(draw, rx, ry, rlines, sz, lh, base_weight=bwt, color=col, hl_fill=hlc)
        elif tag == 'image':
            _, (ix, iy, iw, ih), raw_bytes = op
            try:
                im = Image.open(io.BytesIO(raw_bytes)).convert('RGB')
                fitted = ImageOps.fit(im, (iw, ih), method=Image.Resampling.LANCZOS)
                canvas.paste(fitted, (int(ix), int(iy)))
            except Exception:
                draw.rectangle((ix, iy, ix + iw, iy + ih), fill=CREAM)
            draw.rectangle((ix, iy, ix + iw, iy + ih), outline=BLACK, width=BORDER_SUB)

    for st_txt, st_fill, st_ang, anchor_right, anchor_top in stickers:
        st_im = p.make_tilted_sticker(st_txt, fill=st_fill, angle=st_ang)
        sx = int(anchor_right - st_im.width)
        sy = int(anchor_top)
        canvas.paste(st_im, (sx, sy), st_im)

    canvas.save(out_path, format='JPEG', quality=92, optimize=True, subsampling=0)
    return {'width': CANVAS_W, 'height': total_h}, total_h


def render_share_image(directory, identity, card_doc, *, font_path=None):
    """Render Neo-Brutalist share digest JPEG into report-images/<identity>.jpg with strict bounds."""
    if not re.fullmatch(r'[a-f0-9-]{36}', str(identity or '')):
        raise Invalid('解读图片任务 ID 无效')
    out_dir = Path(directory).resolve() / 'report-images'
    out_dir.mkdir(parents=True, exist_ok=True)
    jpg_path = out_dir / f'{identity}.jpg'
    meta_path = out_dir / f'{identity}.json'

    serializable = dict(card_doc)
    serializable['blocks'] = [
        ({k: v for k, v in b.items() if k != 'frames'} | {'frame_count': len(b.get('frames', []))})
        if b.get('type') == 'media_frames' else b
        for b in card_doc.get('blocks', [])
    ]
    meta_path.write_text(json.dumps(serializable, ensure_ascii=False), encoding='utf-8')

    try:
        dims, height = _layout_and_paint(card_doc, jpg_path, font_path=font_path, compact=False)
        if dims is None:
            dims, height = _layout_and_paint(card_doc, jpg_path, font_path=font_path, compact=True)
        if dims is None or height > MAX_HEIGHT:
            raise ValueError('Share digest image exceeds max height')
        blob = jpg_path.read_bytes()
        if not blob.startswith(b'\xff\xd8') or len(blob) > 10 * 1024 * 1024:
            raise ValueError('Invalid JPEG output')
    except (ValueError, OSError, KeyError, ImportError):
        raise Invalid('文章与视频解读长图渲染失败；未发送图片') from None

    return {
        'name': jpg_path.name,
        'sha256': hashlib.sha256(blob).hexdigest(),
        'size': len(blob),
        **dims,
    }
