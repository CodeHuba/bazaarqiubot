"""Render the public sponsorship card and route its private follow-up commands."""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from io import BytesIO
from itertools import combinations
import json
import logging
from pathlib import Path
import re

from PIL import Image, ImageDraw, ImageFont


BASE = Path(__file__).resolve().parent
QR = BASE.parents[1] / 'web_runs/static/wechat_qr.png'
EXPIRY = date(2027, 6, 30)
BEIJING = timezone(timedelta(hours=8))
JOIN = '#bz 支持 登记 <QQ群号> <赞赏备注ID>'
HOW_TO = f'赞赏后私聊丘Bot，发送 {JOIN}。网站赞赏名单：https://bazaarqiubot.com/support'
LOG = logging.getLogger(__name__)
TOKENS = re.compile(
    r'网站赞赏名单|网站赞赏名册|赞赏备注|专属感谢海报|私聊丘Bot|丘Bot|'
    r'样本登记|仿生手|弹着|甘卓琴|随机助手|调度|交接|进群|入群|群里|[A-Za-z0-9&]+|.'
)
PALETTES = (
    ('#f2e4d6', '#ead7c3', '#8b4b29'), ('#eae7e0', '#ded9d0', '#605349'),
    ('#e6ebd8', '#dbe3ca', '#4b613b'), ('#e6ebee', '#d8e2e8', '#365b72'),
    ('#f3e5d2', '#ebdcc8', '#86522c'),
)


@lru_cache(maxsize=1)
def invite_entries():
    from .npc_dialogue import NPCS

    document = json.loads((BASE / 'npc_support_invites.json').read_text(encoding='utf-8'))
    entries = document['entries']
    if document['schema'] != 1 or set(entries) != {npc['id'] for npc in NPCS}:
        raise ValueError('赞赏台词与 NPC 目录不一致')
    return entries


@lru_cache(maxsize=32)
def font(size, bold=False):
    from .player_report import _font_path

    return ImageFont.truetype(_font_path(bold), size)


def fit_quote(quote):
    tokens = TOKENS.findall(f'「{quote}」')
    cuts = [
        i for i, (left, right) in enumerate(zip(tokens, tokens[1:]), 1)
        if left[-1] not in '（【「' and right[0] not in '，。！？、；：）】」…' and not right.isspace()
    ]
    for size in (25, 24, 23, 22):
        face = font(size)
        prefix = [0.0]
        for token in tokens:
            prefix.append(prefix[-1] + face.getlength(token))
        target = prefix[-1] / 3
        best = None
        for first, second in combinations(cuts, 2):
            segments = ((0, first), (first, second), (second, len(tokens)))
            widths = [prefix[end] - prefix[start] for start, end in segments]
            if max(widths) > 530:
                continue
            cost = sum((width - target) ** 2 for width in widths) / 400
            for cut in (first, second):
                preceding = tokens[cut - 1][-1]
                if preceding not in '。！？':
                    cost += 10 if preceding in '，、；' else 30
            if best is None or cost < best[0]:
                best = cost, segments
        if best is not None:
            lines = tuple(''.join(tokens[start:end]).strip() for start, end in best[1])
            if all(face.getlength(line) <= 530 for line in lines):
                return size, lines
    raise ValueError('NPC 赞赏台词无法排为三行')


def render_card(npc, *, today=None):
    from .npc_dialogue import ART

    today = today if today is not None else datetime.now(BEIJING).date()
    remaining = (EXPIRY - today).days
    canvas = Image.new('RGB', (880, 1124), '#fbf7ee')
    draw = ImageDraw.Draw(canvas)
    ink, muted, dark = '#1d342d', '#4e6157', '#203a31'

    def text(x, y, label, size, color=ink, *, bold=False, anchor='lt'):
        draw.text((x, y), label, font=font(size, bold), fill=color, anchor=anchor)

    draw.rectangle((0, 0, 880, 8), fill=dark)
    text(54, 41, 'BazaarQiuBot', 26, '#a36a30', bold=True)
    draw.rounded_rectangle((668, 30, 826, 78), 24, fill='#eee7d7')
    text(747, 43, '#bz 支持', 23, bold=True, anchor='mt')
    text(50, 96, '支持巴扎丘Bot', 62, bold=True)
    text(54, 176, '一起给丘Bot和网站续上服务器。', 29, muted)

    draw.rounded_rectangle((52, 228, 828, 646), 28, fill='#e8eee3', outline='#dce5d7', width=2)
    draw.rounded_rectangle((271, 250, 609, 589), 22, fill='#fff')
    with Image.open(QR) as source:
        canvas.paste(source.convert('RGB'), (297, 275))
    text(440, 602, '微信扫码赞赏', 29, dark, bold=True, anchor='mt')

    draw.rounded_rectangle((52, 667, 828, 800), 26, fill=dark)
    text(79, 688, '服务器到期日', 26, '#c9d9cc')
    text(78, 732, f'{EXPIRY.year} 年 {EXPIRY.month} 月 {EXPIRY.day} 日', 35, '#fffaf1', bold=True)
    draw.line((458, 696, 458, 771), fill='#557064', width=2)
    if remaining > 0:
        text(531, 724, '还剩', 26, '#c9d9cc')
        text(739, 696, str(remaining), 65, '#f5d594', bold=True, anchor='rt')
        text(757, 732, '天', 30, '#f5d594')
    else:
        text(646, 720, '今日到期' if remaining == 0 else '已到期', 40, '#f5d594', bold=True, anchor='mt')

    npc_id = npc['id']
    panel, border, accent = PALETTES[int(npc_id[-2:], 16) % len(PALETTES)]
    draw.rounded_rectangle((52, 822, 828, 1049), 26, fill=panel, outline=border, width=2)
    text(78, 852, npc['name'], 33, accent, bold=True)
    size, lines = fit_quote(invite_entries()[npc_id]['quote'])
    for y, line in zip((910, 949, 988), lines, strict=True):
        text(78, y, line, size)
    with Image.open(ART / npc['art']) as source:
        portrait = source.convert('RGBA')
    portrait = portrait.crop(portrait.getbbox())
    portrait.thumbnail((190, 183), Image.Resampling.LANCZOS)
    canvas.paste(portrait, (810 - portrait.width, 1032 - portrait.height), portrait)
    text(54, 1075, '赞赏自愿，查询照常免费。', 22, muted)

    output = BytesIO()
    canvas.save(output, format='PNG')
    return output.getvalue()


async def handle_support(plugin, arg, event):
    if arg:
        from .support_claims import handle_claim

        return await handle_claim(plugin, arg, event)

    from .npc_dialogue import choose_npc
    from .qq_images import upload_value

    private = event.message_type == 'private'
    try:
        npc = choose_npc(f'support-invite:{event.user_id}', 'flat')
        image = await asyncio.to_thread(lambda: upload_value(render_card(npc)))
        api = plugin._image_api()
        if private:
            receipt = await api.post_private_msg(user_id=event.user_id, image=image, text=HOW_TO)
        else:
            receipt = await api.post_group_msg(group_id=event.group_id, image=image)
        if not receipt:
            raise RuntimeError('赞赏卡发送未确认')
    except Exception:
        LOG.exception('赞赏卡回复失败')
        return f'[丘Bot] 赞赏图片暂时无法发送。{HOW_TO}'
    return None
