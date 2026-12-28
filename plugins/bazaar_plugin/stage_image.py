"""Compact QQ stage cards. All art is read locally."""
from functools import lru_cache
import hashlib
from io import BytesIO
import json
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .monster_image import _font_path
from .stage_board import LABELS, DAYS, TOP_N, stamp
from .winrate_image import BG, PANEL, LINE, TEXT, MUTED, GOLD, GREEN

BASE = Path(__file__).resolve().parent
ART = BASE.parents[1] / 'web_runs/static/comp-art'
RED = '#ffa599'


@lru_cache(maxsize=48)
def font(size, bold):
    return ImageFont.truetype(_font_path(bold), size)


def prepare(report, cid=None):
    # Only retain the displayed cards in the bounded render cache.
    keys = [cid] if cid else sorted(set(sum(report['top'], [])))
    payload = dict(report, cards={k: report['cards'][k] for k in keys})
    return render(json.dumps(payload, ensure_ascii=False), cid)


@lru_cache(maxsize=12)
def render(payload, cid):
    report = json.loads(payload)
    cards, hero, zh = report['cards'], report['hero'], report['zh']
    height = 1320 if cid else 2670
    image = Image.new('RGB', (1080, height), BG)
    pen = ImageDraw.Draw(image)

    def text(x, y, value, size, color=TEXT, bold=False, anchor='lm', width=990):
        face = font(size, bold)
        while size > 13 and face.getlength(value) > width:
            size -= 1
            face = font(size, bold)
        pen.text((x, y), value, font=face, anchor=anchor, fill=color)

    def art(card, x, y, h):
        key = hashlib.sha256((card.get('art') or '').encode()).hexdigest()
        try:
            path = ART/(key+'.webp')
            if not path.is_file():
                path = BASE/'cache/monster_art'/(key+'.png')
            with Image.open(path) as source:
                ratio = {'Small': .5, 'Medium': 1, 'Large': 1.5}.get(card['size'], 1)
                pic = source.convert('RGBA').resize((round(h*ratio), h), Image.Resampling.LANCZOS)
            image.paste(pic, (x-pic.width//2, y), pic)
        except OSError:
            text(x, y+h//2, '卡图暂缺', 22, MUTED, anchor='mm', width=104)

    pen.rounded_rectangle((46, 36, 53, 64), 3, fill=GOLD)
    text(69, 49, '巴扎丘Bot   /   '+('单卡阶段表现' if cid else '阶段推荐'), 25, GOLD, True)
    text(44, 112, zh+' · '+(cards[cid]['name'] if cid else f'本家卡推荐 TOP {TOP_N}'), 52, TEXT, True, width=770)
    text(47, 172, f"带卡与不带卡的 PvP 胜率差   /   {report['runs']:,} 局", 26, MUTED)
    if cid:
        art(cards[cid], 904, 27, 174)
    else:
        portrait = BASE/'assets/hero_portraits'/(hero.lower().replace(' ', '-')+'.webp')
        if portrait.is_file():
            with Image.open(portrait) as source:
                face = source.convert('RGBA')
                face.thumbnail((273, 197), Image.Resampling.LANCZOS)
                image.paste(face, (1045-face.width, 207-face.height), face)
    for i, label in enumerate(LABELS):
        if cid:
            y = 216 + i*231
            pen.rounded_rectangle((44, y, 1036, y+212), 24, PANEL, LINE, 2)
            text(76, y+36, label, 33, TEXT, True)
            text(203, y+37, DAYS[i], 25, GOLD, True)
            text(1002, y+36, f"共 {report['games'][i]:,} 场 PvP", 23, MUTED, anchor='rm')
            row = cards[cid]['stages'][i]
            if not row:
                text(540, y+130, '样本不足', 30, MUTED, anchor='mm')
                continue
            delta = row['delta']
            color = GREEN if delta >= 0 else RED
            text(75, y+111, f'{delta:+.1f}%', 48, color, True)
            text(76, y+172, f"带卡样本 {row['used']:,} 场", 24, MUTED)
            text(1002, y+102, f"带 {row['rate']:.1f}%   /   不带 {row['baseline']:.1f}%", 28, TEXT, True, 'rm')
            pen.rounded_rectangle((470,y+158,1002,y+170),6,LINE)
            scale = max(15, max(abs(r['delta']) for r in cards[cid]['stages'] if r))
            end = 736+round(delta*266/scale)
            pen.rounded_rectangle((min(736,end),y+158,max(736,end),y+170),6,color)
            pen.line((736,y+149,736,y+179),TEXT,2)
            continue
        y = 210 + i*581
        pen.rounded_rectangle((28, y, 1052, y+563), 22, PANEL, LINE, 2)
        text(58, y+36, label, 34, TEXT, True)
        text(181, y+37, DAYS[i], 25, GOLD, True)
        text(1019, y+36, f"共 {report['games'][i]:,} 场 PvP", 24, MUTED, anchor='rm')
        for x, title in zip((91, 269, 509, 681, 780, 879, 978), ('排名', '本家装备', '胜率差', *LABELS)):
            text(x, y+91, title, 22, GOLD if title == label else MUTED, title == label, 'mm')
        for j in range(TOP_N):
            cy = y+160+88*j
            pen.line((51, cy-44, 1029, cy-44), LINE, 1)
            ink = (GOLD, '#c0cde1', '#d99d7c')[j] if j < 3 else '#39495e'
            pen.rounded_rectangle((51, cy-19, 89, cy+19), 10, ink)
            text(70, cy, str(j+1), 24, BG if j < 3 else TEXT, True, 'mm')
            if j >= len(report['top'][i]):
                text(220, cy, '暂无达标卡', 25, MUTED)
                continue
            card = cards[report['top'][i][j]]
            row = card['stages'][i]
            art(card, 154, cy-34, 68)
            text(220, cy-17, card['name'], 30, TEXT, True, width=211)
            text(220, cy+19, f"带 {row['rate']:.1f}%  不带 {row['baseline']:.1f}%", 20, MUTED, width=220)
            text(517, cy-16, f"{row['delta']:+.1f}%", 35, GREEN, True, 'mm', 148)
            text(517, cy+20, f"{row['used']:,} 场", 21, MUTED, anchor='mm')
            for k, val in enumerate(card['stages']):
                box, fg = ('#233040', MUTED) if not val else (
                    ('#1c393c', GREEN) if val['delta'] >= 0 else ('#3a2c36', RED))
                if i == k:
                    box, fg = '#373537', GOLD
                cx = 681 + k*99
                pen.rounded_rectangle((cx-46, cy-25, cx+46, cy+25), 9, box, GOLD if i == k else None, 2)
                text(cx, cy, f"{val['delta']:+.1f}%" if val else '—', 23, fg, True, 'mm', 87)

    text(48, height-124, '同职业、同一天、开战前战绩相同的场次作比较。胜率差仅供选卡参考。', 24, MUTED)
    note = ('每阶段至少 100 局、出场率 ≥ 1%，且须有足够对照样本。' if cid else
            '金框标记当前阶段，横线表示样本不足。场数为参与比较的带卡样本。')
    text(48, height-83, note, 23, MUTED)
    text(48, height-37, f"赛段 {report['phase']}  ·  {stamp(report)} 同步（北京时间）  ·  零胜局收录不全", 21, MUTED, width=680)
    command = '阶段 '+cards[cid]['name'] if cid else '阶段榜 '+zh
    text(1032, height-37, '#bz '+command, 22, GOLD, True, 'rm', 292)
    stream = BytesIO()
    image.save(stream, format='PNG')
    return stream.getvalue()
