"""Modern minimalist card-style report renderer (1200px wide, cross-platform Pillow)."""
import hashlib
import io
import os
import re
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FONT = ROOT / 'vendor/NotoSansCJKsc-Regular.otf'
FONT_BOLD = ROOT / 'vendor/NotoSansCJKsc-Bold.otf'

CANVAS_W = 1200
PAD_X = 64
CONTENT_W = CANVAS_W - PAD_X * 2  # 1072
MAX_HEIGHT = 8192

BG_WHITE = '#FFFFFF'
BG_CARD = '#F5F6F8'
BG_PILL = '#FFFFFF'
BORDER_LIGHT = '#E5E7EB'
INK_PRIMARY = '#111827'
INK_BODY = '#374151'
INK_MUTED = '#6B7280'
INK_LIGHT = '#9CA3AF'

TOPIC_THEMES = (
    ('#FEF3C7', '#D97706'),  # Amber
    ('#FEE2E2', '#DC2626'),  # Coral Red
    ('#DBEAFE', '#2563EB'),  # Royal Blue
    ('#D1FAE5', '#059669'),  # Emerald
    ('#E0E7FF', '#4F46E5'),  # Indigo
    ('#CFFAFE', '#0891B2'),  # Cyan
    ('#FCE7F3', '#DB2777'),  # Rose
)

AVATAR_PALETTE = (
    ('#E0F2FE', '#0369A1'),
    ('#DCFCE7', '#15803D'),
    ('#FEF3C7', '#B45309'),
    ('#F3E8FF', '#7E22CE'),
    ('#FFE4E6', '#BE123C'),
    ('#E0E7FF', '#3730A3'),
    ('#CCFBF1', '#0F766E'),
    ('#FFEDD5', '#C2410C'),
)

RANK_STYLES = {
    1: ('#111827', '#FFFFFF', None),
    2: ('#2563EB', '#FFFFFF', None),
    3: ('#F59E0B', '#FFFFFF', None),
}


def _resolve_fonts(font_path=None):
    reg_candidates = []
    if font_path:
        reg_candidates.append(Path(font_path))
    reg_candidates.extend([
        FONT,
        Path('/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc'),
        Path('/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc'),
        Path('C:/Windows/Fonts/msyh.ttc'),
        Path('C:/Windows/Fonts/simhei.ttf'),
    ])
    regular = next((p for p in reg_candidates if p and p.exists()), None)
    if regular is None:
        raise FileNotFoundError('No usable CJK regular font found')

    bold_candidates = [
        FONT_BOLD,
        Path('/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc'),
        Path('/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc'),
        Path('C:/Windows/Fonts/msyhbd.ttc'),
    ]
    if font_path:
        fp = Path(font_path)
        if 'Regular' in fp.name:
            bold_candidates.insert(0, fp.with_name(fp.name.replace('Regular', 'Bold')))
    bold = next((p for p in bold_candidates if p and p.exists()), regular)
    return regular, bold


def _clean_text(text):
    """Remove zero-width / variation-selector / non-BMP glyphs unsupported by CJK fonts."""
    if not text:
        return ''
    out = []
    for ch in str(text):
        code = ord(ch)
        if ch in ('\r', '\u200b', '\u200c', '\u200d', '\ufeff', '\ufe0e', '\ufe0f'):
            continue
        if code < 32 and ch != '\n':
            continue
        if code > 0xFFFF:
            # Avoid hollow tofu boxes on Linux NotoSansCJK for color emoji codepoints.
            continue
        out.append(ch)
    return ''.join(out).strip()


def _format_period_label(period, kind):
    p = _clean_text(period)
    m = re.match(r'^(\d{4})-(\d{2})-(\d{2})', p)
    if not m:
        return p
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    start = date(y, mo, d)
    if kind == 'report_weekly' and '合成' not in p:
        end = start + timedelta(days=6)
        if end.year == start.year:
            return f'{start.strftime("%Y.%m.%d")} – {end.strftime("%m.%d")}'
        return f'{start.strftime("%Y.%m.%d")} – {end.strftime("%Y.%m.%d")}'
    return start.strftime('%Y.%m.%d')


def _build_badge_text(coverage, kind, synthetic):
    if synthetic:
        return '合成联调测试'
    m = re.search(r'已完成日报\s*(\d+)/(\d+)', coverage or '')
    if m:
        return f'覆盖 {m.group(1)}/{m.group(2)} 天日报'
    m = re.search(r'纳入文字\s*(\d+)/(\d+)', coverage or '')
    if m:
        return f'汇总 {m.group(1)} 条精华'
    return '群聊深度复盘' if kind == 'report_weekly' else '每日精华速览'


def _circular_avatar(raw_bytes, size, fallback_label, font_bold_path):
    """Return an RGBA circular avatar image of (size, size) with 2x antialiased mask."""
    from PIL import Image, ImageDraw, ImageFont, ImageOps

    scale = 2
    hi = size * scale
    if raw_bytes:
        try:
            src = Image.open(io.BytesIO(raw_bytes)).convert('RGBA')
            src = ImageOps.fit(src, (hi, hi), method=Image.Resampling.LANCZOS)
            mask = Image.new('L', (hi, hi), 0)
            ImageDraw.Draw(mask).ellipse((0, 0, hi - 1, hi - 1), fill=255)
            out = Image.new('RGBA', (hi, hi), (0, 0, 0, 0))
            out.paste(src, (0, 0), mask)
            return out.resize((size, size), Image.Resampling.LANCZOS)
        except Exception:
            pass

    label = _clean_text(fallback_label) or '群'
    digest = hashlib.md5(label.encode('utf-8')).digest()
    bg_hex, fg_hex = AVATAR_PALETTE[digest[0] % len(AVATAR_PALETTE)]
    canvas = Image.new('RGBA', (hi, hi), (0, 0, 0, 0))
    d = ImageDraw.Draw(canvas)
    d.ellipse((0, 0, hi - 1, hi - 1), fill=bg_hex)
    initial = label[0].upper()
    f = ImageFont.truetype(str(font_bold_path), int(hi * 0.44))
    d.text((hi / 2, hi / 2), initial, font=f, fill=fg_hex, anchor='mm')
    return canvas.resize((size, size), Image.Resampling.LANCZOS)


def _draw_topic_icon(draw, x, y, size, index, font_bold):
    """Draw a crisp geometric rounded icon badge so Linux never falls back to B&W emoji."""
    bg, fg = TOPIC_THEMES[index % len(TOPIC_THEMES)]
    r = max(8, size // 4)
    draw.rounded_rectangle((x, y, x + size, y + size), radius=r, fill=bg)
    kind = index % 7
    cx = x + size / 2
    cy = y + size / 2
    u = size * 0.24
    if kind == 0:
        # Card / bar glyph
        draw.rounded_rectangle((cx - u * 1.15, cy - u * 0.8, cx + u * 1.15, cy + u * 0.8), radius=3, fill=fg)
        draw.rectangle((cx - u * 1.15, cy - u * 0.25, cx + u * 1.15, cy - u * 0.02), fill=bg)
    elif kind == 1:
        # Diamond pin
        pts = [(cx, cy - u * 1.1), (cx + u * 0.95, cy), (cx, cy + u * 1.1), (cx - u * 0.95, cy)]
        draw.polygon(pts, fill=fg)
    elif kind == 2:
        # Concentric ring / spark
        draw.ellipse((cx - u, cy - u, cx + u, cy + u), outline=fg, width=max(3, size // 12))
        draw.ellipse((cx - u * 0.36, cy - u * 0.36, cx + u * 0.36, cy + u * 0.36), fill=fg)
    elif kind == 3:
        # Stacked bars
        for row_i, w_ratio in enumerate((1.05, 0.78, 0.95)):
            ry = cy - u * 0.85 + row_i * (u * 0.75)
            draw.rounded_rectangle((cx - u * 1.0, ry, cx - u * 1.0 + u * 2.0 * w_ratio, ry + max(3, size // 11)), radius=2, fill=fg)
    elif kind == 4:
        # Four-grid blocks
        g = u * 0.85
        gap = u * 0.18
        for dx in (-1, 1):
            for dy in (-1, 1):
                bx0 = cx + (gap if dx > 0 else -g)
                bx1 = cx + (g if dx > 0 else -gap)
                by0 = cy + (gap if dy > 0 else -g)
                by1 = cy + (g if dy > 0 else -gap)
                draw.rounded_rectangle((bx0, by0, bx1, by1), radius=2, fill=fg)
    elif kind == 5:
        # Chat bubble
        draw.rounded_rectangle((cx - u * 1.1, cy - u * 0.85, cx + u * 1.1, cy + u * 0.65), radius=4, fill=fg)
        draw.polygon([(cx - u * 0.5, cy + u * 0.55), (cx - u * 0.9, cy + u * 1.1), (cx + u * 0.05, cy + u * 0.55)], fill=fg)
    else:
        # Numbered badge
        draw.text((cx, cy), f'{index + 1}', font=font_bold, fill=fg, anchor='mm')


def _layout_and_render(data, path, *, regular_path, bold_path, avatars=None, bot_avatar=None, compact=False):
    from PIL import Image, ImageDraw, ImageFont

    avatars = avatars or {}
    font_cache = {}

    def font(size, bold=False):
        key = (size, bold)
        if key not in font_cache:
            font_cache[key] = ImageFont.truetype(str(bold_path if bold else regular_path), size)
        return font_cache[key]

    measure_draw = ImageDraw.Draw(Image.new('RGB', (1, 1)))

    def text_w(text, size, bold=False):
        return measure_draw.textlength(text, font=font(size, bold))

    def truncate(text, size, max_w, bold=False):
        t = _clean_text(text)
        if text_w(t, size, bold) <= max_w:
            return t
        ell = '…'
        ew = text_w(ell, size, bold)
        out = ''
        for ch in t:
            if text_w(out + ch, size, bold) + ew > max_w:
                break
            out += ch
        return (out or t[:1]) + ell

    def wrap(text, size, max_w, bold=False):
        t = _clean_text(text)
        if not t:
            return []
        lines = []
        token_re = re.compile(r'[A-Za-z0-9._%+-]+|.')
        for para in t.split('\n'):
            if not para:
                continue
            cur = ''
            for tok in token_re.findall(para):
                if cur and text_w(cur + tok, size, bold) > max_w:
                    if len(tok) > 1 and text_w(tok, size, bold) > max_w:
                        for ch in tok:
                            if cur and text_w(cur + ch, size, bold) > max_w:
                                lines.append(cur.rstrip())
                                cur = ch
                            else:
                                cur += ch
                    else:
                        lines.append(cur.rstrip())
                        cur = tok.lstrip()
                else:
                    cur += tok
            if cur.strip():
                lines.append(cur.rstrip())
        return lines

    # Spacing scale (normal vs compact fallback for maximum-length stress tests)
    s = 0.84 if compact else 1.0
    gap_sec = int(38 * s)
    gap_card = int(20 * s)
    card_pad_x = 34
    card_pad_y = int(28 * s)
    body_size = 24 if compact else 26
    body_lh = int(body_size * (1.52 if compact else 1.68))

    kind = data.get('kind', 'report_weekly')
    is_daily = kind == 'report_daily'
    synthetic = bool(data.get('synthetic'))
    group_name = _clean_text(data.get('group_name', ''))
    raw_title = _clean_text(data.get('title', ''))
    bot_name = _clean_text(data.get('bot_name', '')) or '微桥 · Cheng'
    period_display = _format_period_label(data.get('period', ''), kind)
    kind_cn = '日报' if is_daily else '周报'
    kind_pill = '合成样例' if synthetic else ('群聊日报' if is_daily else '群聊周报')

    # Draw ops collected during layout pass
    ops = []
    y = int(52 * s)

    # 1. Header bar
    avatar_sz = 68
    ops.append(('avatar', (PAD_X, y, avatar_sz), bot_avatar, bot_name, True))
    ops.append(('text', (PAD_X + avatar_sz + 18, y + 6), truncate(bot_name, 28, 680, True), 28, True, INK_PRIMARY, 'lt'))
    ops.append(('text', (PAD_X + avatar_sz + 18, y + 42), '智能群聊助理 · 自动整理', 19, False, INK_MUTED, 'lt'))

    pill_text_w = text_w(kind_pill, 21, True)
    pill_w = int(pill_text_w + 40)
    pill_h = 46
    pill_x = CANVAS_W - PAD_X - pill_w
    pill_y = y + (avatar_sz - pill_h) // 2
    ops.append(('rrect', (pill_x, pill_y, pill_x + pill_w, pill_y + pill_h), 23, BG_CARD, BORDER_LIGHT, 1))
    ops.append(('text', (pill_x + pill_w / 2, pill_y + pill_h / 2), kind_pill, 21, True, INK_BODY, 'mm'))
    y += avatar_sz + int(42 * s)

    # 2. Hero section: eyebrow + large title + summary
    eyebrow = f'{kind_cn}  ·  {period_display}' if period_display else kind_cn
    ops.append(('text', (PAD_X, y), eyebrow, 22, True, INK_LIGHT, 'lt'))
    y += 38

    title_size = 46 if compact else 52
    title_lh = int(title_size * 1.28)
    title_lines = []
    if group_name and not synthetic:
        title_lines.extend(wrap(group_name, title_size, CONTENT_W, True))
        if raw_title and raw_title != group_name and raw_title not in ('群聊日报', '群聊周报'):
            if len(raw_title) <= 18:
                title_lines.extend(wrap(raw_title, title_size, CONTENT_W, True))
            else:
                title_lines.append('群聊精华')
        else:
            title_lines.append('群聊精华')
    else:
        title_lines.extend(wrap(raw_title or '群聊精华', title_size, CONTENT_W, True))

    for tl in title_lines:
        ops.append(('text', (PAD_X, y), tl, title_size, True, INK_PRIMARY, 'lt'))
        y += title_lh
    y += int(14 * s)

    summary_lines = wrap(data.get('summary', ''), body_size, CONTENT_W, False)
    for sl in summary_lines:
        ops.append(('text', (PAD_X, y), sl, body_size, False, INK_BODY, 'lt'))
        y += body_lh
    y += int(24 * s)

    # 3. 3-column KPI stats cards
    kpi_gap = 20
    kpi_w = (CONTENT_W - kpi_gap * 2) // 3
    kpi_h = int(144 * s)
    kpis = (
        (str(data.get('message_count', 0)), '消息数'),
        (str(data.get('topic_count', len(data.get('topics', [])))), '大话题'),
        (str(data.get('member_count', 0)), '活跃群友'),
    )
    for idx, (val, lbl) in enumerate(kpis):
        kx = PAD_X + idx * (kpi_w + kpi_gap)
        ops.append(('rrect', (kx, y, kx + kpi_w, y + kpi_h), 24, BG_CARD, None, 0))
        ops.append(('text', (kx + kpi_w / 2, y + kpi_h * 0.39), val, 46 if compact else 52, True, INK_PRIMARY, 'mm'))
        ops.append(('text', (kx + kpi_w / 2, y + kpi_h * 0.77), lbl, 21, False, INK_MUTED, 'mm'))
    y += kpi_h + int(24 * s)

    # 4. Dual capsules + storyline card
    cap_h = 50
    cap1_text = '今日核心脉络' if is_daily else '本期核心脉络'
    cap1_w = int(text_w(cap1_text, 21, True) + 44)
    ops.append(('rrect', (PAD_X, y, PAD_X + cap1_w, y + cap_h), 25, INK_PRIMARY, None, 0))
    ops.append(('text', (PAD_X + cap1_w / 2, y + cap_h / 2), cap1_text, 21, True, BG_WHITE, 'mm'))

    cap2_text = _build_badge_text(data.get('coverage', ''), kind, synthetic)
    cap2_w = int(text_w(cap2_text, 21, False) + 44)
    cap2_x = PAD_X + cap1_w + 14
    ops.append(('rrect', (cap2_x, y, cap2_x + cap2_w, y + cap_h), 25, BG_CARD, BORDER_LIGHT, 1))
    ops.append(('text', (cap2_x + cap2_w / 2, y + cap_h / 2), cap2_text, 21, False, INK_BODY, 'mm'))
    y += cap_h + int(18 * s)

    topics = data.get('topics', [])
    chain_titles = [_clean_text(t.get('title', '')) for t in topics if _clean_text(t.get('title', ''))]
    if chain_titles:
        chain_text = '主线：' + ' → '.join(chain_titles)
        chain_lines = wrap(chain_text, 24, CONTENT_W - card_pad_x * 2, False)
        chain_lh = int(24 * 1.62)
        chain_h = card_pad_y * 2 + max(1, len(chain_lines)) * chain_lh - int(24 * 0.5)
        ops.append(('rrect', (PAD_X, y, PAD_X + CONTENT_W, y + chain_h), 24, BG_CARD, None, 0))
        cy = y + card_pad_y
        for li, cl in enumerate(chain_lines):
            if li == 0 and cl.startswith('主线：'):
                prefix = '主线：'
                pw = text_w(prefix, 24, True)
                ops.append(('text', (PAD_X + card_pad_x, cy), prefix, 24, True, INK_PRIMARY, 'lt'))
                ops.append(('text', (PAD_X + card_pad_x + pw, cy), cl[len(prefix):], 24, False, INK_BODY, 'lt'))
            else:
                ops.append(('text', (PAD_X + card_pad_x, cy), cl, 24, False, INK_BODY, 'lt'))
            cy += chain_lh
        y += chain_h + gap_sec
    else:
        y += int(16 * s)

    # 5. TOPICS section
    if topics:
        ops.append(('text', (PAD_X, y), 'TOPICS  ·  本期核心讨论' if not is_daily else 'TOPICS  ·  今日核心讨论', 22, True, INK_LIGHT, 'lt'))
        y += int(38 * s)

        inner_w = CONTENT_W - card_pad_x * 2
        t_title_size = 28 if compact else 31
        t_title_lh = int(t_title_size * 1.38)
        icon_sz = 36

        for t_idx, topic in enumerate(topics):
            t_title = _clean_text(topic.get('title', ''))
            t_summary = _clean_text(topic.get('summary', ''))
            t_parts = [_clean_text(p) for p in (topic.get('participants') or []) if _clean_text(p)]

            title_wrap = wrap(t_title, t_title_size, inner_w - icon_sz - 14, True) or ['话题讨论']
            sum_wrap = wrap(t_summary, body_size, inner_w, False)

            # Layout participant pills
            pill_rows = []
            pill_h_member = 46
            pill_av_sz = 32
            pill_gap_x = 12
            pill_gap_y = 10
            if t_parts:
                cur_row = []
                cur_x = 0
                for p_name in t_parts[:8]:
                    disp = truncate(p_name, 20, 210, False)
                    pw = int(10 + pill_av_sz + 10 + text_w(disp, 20, False) + 16)
                    if cur_row and cur_x + pw > inner_w:
                        pill_rows.append(cur_row)
                        cur_row = []
                        cur_x = 0
                    cur_row.append((cur_x, pw, p_name, disp))
                    cur_x += pw + pill_gap_x
                if cur_row:
                    pill_rows.append(cur_row)

            # Calculate card height
            h_title = max(icon_sz, len(title_wrap) * t_title_lh)
            h_sum = len(sum_wrap) * body_lh
            h_pills = (len(pill_rows) * pill_h_member + max(0, len(pill_rows) - 1) * pill_gap_y + 14) if pill_rows else 0
            card_h = card_pad_y + h_title + int(12 * s) + h_sum + h_pills + card_pad_y - int(body_size * 0.35)

            ops.append(('rrect', (PAD_X, y, PAD_X + CONTENT_W, y + card_h), 26, BG_CARD, None, 0))
            ty = y + card_pad_y
            ops.append(('topic_icon', (PAD_X + card_pad_x, ty + 2, icon_sz), t_idx))
            for tl in title_wrap:
                ops.append(('text', (PAD_X + card_pad_x + icon_sz + 14, ty), tl, t_title_size, True, INK_PRIMARY, 'lt'))
                ty += t_title_lh
            ty = max(ty, y + card_pad_y + icon_sz) + int(10 * s)

            for sl in sum_wrap:
                ops.append(('text', (PAD_X + card_pad_x, ty), sl, body_size, False, INK_BODY, 'lt'))
                ty += body_lh

            if pill_rows:
                ty += 8
                for prow in pill_rows:
                    for rel_x, pw, raw_name, disp in prow:
                        px = PAD_X + card_pad_x + rel_x
                        ops.append(('rrect', (px, ty, px + pw, ty + pill_h_member), pill_h_member // 2, BG_PILL, BORDER_LIGHT, 1))
                        av_bytes = avatars.get(raw_name)
                        ops.append(('avatar', (px + 7, ty + (pill_h_member - pill_av_sz) // 2, pill_av_sz), av_bytes, raw_name, False))
                        ops.append(('text', (px + 7 + pill_av_sz + 10, ty + pill_h_member / 2), disp, 20, False, INK_BODY, 'lm'))
                    ty += pill_h_member + pill_gap_y

            y += card_h + gap_card
        y += gap_sec - gap_card

    # 6. INSIGHTS (actions & questions)
    actions = [_clean_text(a) for a in (data.get('actions') or []) if _clean_text(a)]
    questions = [_clean_text(q) for q in (data.get('questions') or []) if _clean_text(q)]
    insight_items = [('action', a) for a in actions] + [('question', q) for q in questions]
    if insight_items:
        ops.append(('text', (PAD_X, y), 'INSIGHTS  ·  待办与关注点', 22, True, INK_LIGHT, 'lt'))
        y += int(36 * s)
        item_size = 24
        item_lh = int(item_size * 1.55)
        item_pad_y = int(20 * s)
        for kind_tag, text_item in insight_items:
            lines = wrap(text_item, item_size, CONTENT_W - card_pad_x * 2 - 28, False) or [text_item]
            box_h = item_pad_y * 2 + len(lines) * item_lh - int(item_size * 0.45)
            ops.append(('rrect', (PAD_X, y, PAD_X + CONTENT_W, y + box_h), 20, BG_CARD, None, 0))
            dot_color = INK_PRIMARY if kind_tag == 'action' else '#2563EB'
            dot_y = y + item_pad_y + int(item_size * 0.45)
            ops.append(('dot', (PAD_X + card_pad_x + 5, dot_y, 5), dot_color))
            iy = y + item_pad_y
            for ln in lines:
                ops.append(('text', (PAD_X + card_pad_x + 24, iy), ln, item_size, False, INK_PRIMARY, 'lt'))
                iy += item_lh
            y += box_h + int(14 * s)
        y += gap_sec - int(14 * s)

    # 7. LEADERBOARD (Top 10 active members)
    leaders = (data.get('leaderboard') or [])[:10]
    if leaders:
        ops.append(('text', (PAD_X, y), 'LEADERBOARD  ·  本期活跃群友' if not is_daily else 'LEADERBOARD  ·  今日活跃群友', 22, True, INK_LIGHT, 'lt'))
        y += int(34 * s)

        cov_text = _clean_text(data.get('coverage', ''))
        if cov_text:
            cov_lines = wrap(cov_text, 20, CONTENT_W, False)
            for cl in cov_lines:
                ops.append(('text', (PAD_X, y), cl, 20, False, INK_LIGHT, 'lt'))
                y += 30
            y += 10

        row_h = int(84 * s)
        lb_pad_y = 10
        lb_h = lb_pad_y * 2 + len(leaders) * row_h
        ops.append(('rrect', (PAD_X, y, PAD_X + CONTENT_W, y + lb_h), 26, BG_CARD, None, 0))

        badge_sz = 44
        lb_av_sz = 52
        ry = y + lb_pad_y
        for rank, item in enumerate(leaders, 1):
            name_raw = str(item.get('label', item.get('name', '群友')))
            uid = str(item.get('id', ''))
            count = item.get('count', item.get('messages', item.get('n', 0)))

            if rank > 1:
                ops.append(('line', (PAD_X + card_pad_x, ry, PAD_X + CONTENT_W - card_pad_x, ry), BORDER_LIGHT, 1))

            mid_y = ry + row_h / 2
            bx = PAD_X + card_pad_x
            by = int(mid_y - badge_sz / 2)
            bg_c, fg_c, bd_c = RANK_STYLES.get(rank, (BG_WHITE, INK_BODY, BORDER_LIGHT))
            ops.append(('rrect', (bx, by, bx + badge_sz, by + badge_sz), 12, bg_c, bd_c, 1 if bd_c else 0))
            ops.append(('text', (bx + badge_sz / 2, mid_y), f'{rank:02d}', 21, True, fg_c, 'mm'))

            ax = bx + badge_sz + 20
            ay = int(mid_y - lb_av_sz / 2)
            av_bytes = (uid and avatars.get(uid)) or avatars.get(name_raw)
            ops.append(('avatar', (ax, ay, lb_av_sz), av_bytes, name_raw, False))

            count_num = str(count)
            count_unit = ' 条'
            cw_unit = text_w(count_unit, 22, False)
            cw_num = text_w(count_num, 26, True)
            right_edge = PAD_X + CONTENT_W - card_pad_x
            ops.append(('text', (right_edge, mid_y), count_unit, 22, False, INK_MUTED, 'rm'))
            ops.append(('text', (right_edge - cw_unit, mid_y), count_num, 26, True, INK_PRIMARY, 'rm'))

            nx = ax + lb_av_sz + 18
            max_name_w = max(120, right_edge - cw_unit - cw_num - 24 - nx)
            ops.append(('text', (nx, mid_y), truncate(name_raw, 25, max_name_w, True), 25, True, INK_PRIMARY, 'lm'))

            ry += row_h
        y += lb_h + int(36 * s)

    # 8. Minimal footer
    footer_text = _clean_text(data.get('footer', '微桥自动整理生成'))
    foot_sz = 26
    ops.append(('rrect', (PAD_X, y, PAD_X + foot_sz, y + foot_sz), 13, INK_PRIMARY, None, 0))
    ops.append(('text', (PAD_X + foot_sz / 2, y + foot_sz / 2), 'W', 14, True, BG_WHITE, 'mm'))
    ops.append(('text', (PAD_X + foot_sz + 12, y + foot_sz / 2), truncate(footer_text, 20, 740, False), 20, False, INK_MUTED, 'lm'))
    if period_display:
        ops.append(('text', (CANVAS_W - PAD_X, y + foot_sz / 2), period_display, 20, False, INK_LIGHT, 'rm'))

    height = int(y + foot_sz + 48)
    if height > MAX_HEIGHT:
        return None, height

    # Paint pass
    image = Image.new('RGB', (CANVAS_W, height), BG_WHITE)
    draw = ImageDraw.Draw(image)
    icon_num_font = font(18, True)
    avatar_cache = {}

    for op in ops:
        tag = op[0]
        if tag == 'rrect':
            _, box, rad, fill_c, out_c, out_w = op
            draw.rounded_rectangle(box, radius=rad, fill=fill_c, outline=out_c, width=out_w)
        elif tag == 'line':
            _, coords, color, width = op
            draw.line(coords, fill=color, width=width)
        elif tag == 'dot':
            _, (cx, cy, rad), color = op
            draw.ellipse((cx - rad, cy - rad, cx + rad, cy + rad), fill=color)
        elif tag == 'topic_icon':
            _, (ix, iy, isz), idx = op
            _draw_topic_icon(draw, ix, iy, isz, idx, icon_num_font)
        elif tag == 'avatar':
            _, (ax, ay, asz), raw_b, label, ring = op
            ck = (id(raw_b) if raw_b else None, asz, label)
            if ck not in avatar_cache:
                avatar_cache[ck] = _circular_avatar(raw_b, asz, label, bold_path)
            av_img = avatar_cache[ck]
            image.paste(av_img, (int(ax), int(ay)), av_img)
            if ring:
                draw.ellipse((ax, ay, ax + asz - 1, ay + asz - 1), outline=BORDER_LIGHT, width=2)
        elif tag == 'text':
            _, pos, txt, sz, is_bold, color, anchor = op
            draw.text(pos, txt, font=font(sz, is_bold), fill=color, anchor=anchor)

    image.save(path, format='JPEG', quality=92, optimize=True, subsampling=0)
    return {'width': CANVAS_W, 'height': height}, height


def render(data, path, *, font_path=None, avatars=None, bot_avatar=None):
    regular_path, bold_path = _resolve_fonts(font_path)
    result, height = _layout_and_render(
        data, path, regular_path=regular_path, bold_path=bold_path,
        avatars=avatars, bot_avatar=bot_avatar, compact=False,
    )
    if result is None:
        result, height = _layout_and_render(
            data, path, regular_path=regular_path, bold_path=bold_path,
            avatars=avatars, bot_avatar=bot_avatar, compact=True,
        )
    if result is None or height > MAX_HEIGHT:
        raise ValueError(f'Report image exceeds height limit ({height} > {MAX_HEIGHT})')
    return result
