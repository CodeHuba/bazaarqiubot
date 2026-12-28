"""Local help cards with an independent, bounded NPC rotation. No network I/O."""
from __future__ import annotations

from collections import OrderedDict, deque
from functools import lru_cache
from io import BytesIO
import json
from pathlib import Path
import random
import re
import threading

from PIL import Image, ImageDraw, ImageFont

BASE = Path(__file__).resolve().parent
CATALOG = BASE / 'npc_catalog.json'
VOICES = BASE / 'npc_help_lines.json'
ART = BASE / 'assets/goal-npcs'
WIDTH = 1080
BG, INK, MUTED, GOLD, LINE = '#f7f3e9', '#243d36', '#738079', '#a97535', '#e0ddcf'
ADMIN_INK = '#34363c'
TOKENS = re.compile(r'#bz\s+(?:[a-zA-Z]+|[\u4e00-\u9fff]+)|[a-zA-Z0-9&]+|.', re.DOTALL)
CLOSING = '，。！？、；：）】」…,.!?;:'
_lock = threading.Lock()
_rotation = OrderedDict()
_rng = random.SystemRandom()


@lru_cache(maxsize=1)
def resources():
    npcs = json.loads(CATALOG.read_text(encoding='utf-8'))['npcs']
    document = json.loads(VOICES.read_text(encoding='utf-8'))
    entries = document['entries']
    if document['schema'] != 1 or set(entries) != {n['id'] for n in npcs}:
        raise ValueError('帮助台词与 NPC 名单不一致')
    result = {}
    for npc in npcs:
        entry = entries[npc['id']]
        quotes = entry['quotes']
        if entry['name'] != npc['name'] or len(quotes) != 3 or len(set(quotes)) != 3:
            raise ValueError('NPC 帮助台词缺失或重复: '+npc['id'])
        if any(not isinstance(q, str) or not q.strip() or len(q) > 100 or '#bz ' not in q for q in quotes):
            raise ValueError('NPC 帮助台词无效: '+npc['id'])
        if Path(npc['art']).name != npc['art'] or not (ART/npc['art']).is_file():
            raise ValueError('NPC 形象缺失: '+npc['id'])
        result[npc['id']] = dict(id=npc['id'], name=npc['name'], art=npc['art'], quotes=tuple(quotes))
    return result


def choose_npc(conversation):
    """Visit every NPC before repeating; rotate each NPC's three authored lines."""
    pool = resources()
    key = str(conversation)[:128]
    with _lock:
        if key not in _rotation:
            if len(_rotation) >= 512:
                _rotation.popitem(last=False)
            _rotation[key] = dict(queue=deque(), last=None, quotes={})
        _rotation.move_to_end(key)
        state = _rotation[key]
        if not state['queue']:
            identities = list(pool)
            _rng.shuffle(identities)
            if len(identities) > 1 and identities[0] == state['last']:
                identities[0], identities[1] = identities[1], identities[0]
            state['queue'].extend(identities)
        identity = state['queue'].popleft()
        npc = pool[identity]
        previous = state['quotes'].get(identity)
        choices = [q for q in npc['quotes'] if q != previous]
        quote = _rng.choice(choices)
        state['last'] = identity
        state['quotes'][identity] = quote
        return dict(npc, quote=quote)


@lru_cache(maxsize=48)
def font(size, bold=False):
    import os
    paths = [os.getenv('MONSTER_FONT', ''),
             'C:/Windows/Fonts/msyhbd.ttc' if bold else 'C:/Windows/Fonts/msyh.ttc',
             '/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc' if bold else '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc',
             '/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc']
    for path in paths:
        if path and Path(path).is_file():
            return ImageFont.truetype(path, size)
    raise OSError('未找到中文字体')


def wrap(text, width, size, bold=False):
    tokens = TOKENS.findall(text)
    face = font(size, bold)
    lines, start = [], 0
    while start < len(tokens):
        end, best = start, None
        while end < len(tokens):
            end += 1
            value = ''.join(tokens[start:end]).strip()
            if face.getlength(value) > width:
                break
            if end == len(tokens) or (tokens[end][0] not in CLOSING and not tokens[end].isspace()
                                      and tokens[end-1][-1] not in '（【「'):
                best = end
        if best is None:
            raise ValueError('帮助文字无法排版: '+text)
        lines.append(''.join(tokens[start:best]).strip())
        start = best
    return lines


def fit_quote(quote):
    for size in (31, 30, 29, 28, 27, 26):
        greedy = wrap(quote, 620, size)
        if len(greedy) > 4:
            continue
        # Balance line lengths so a final word never hangs alone below a full line.
        tokens = TOKENS.findall(quote)
        face = font(size)
        prefix = [0.0]
        for token in tokens:
            prefix.append(prefix[-1] + face.getlength(token))
        target = prefix[-1] / len(greedy)
        states = {(0, 0): (0, [])}
        for count in range(1, len(greedy)+1):
            for end in range(1, len(tokens)+1):
                if end < len(tokens) and (tokens[end][0] in CLOSING or tokens[end].isspace()
                                          or tokens[end-1][-1] in '（【「'):
                    continue
                for start in range(end):
                    previous = states.get((start, count-1))
                    if previous is None:
                        continue
                    value = ''.join(tokens[start:end]).strip()
                    width = prefix[end]-prefix[start]
                    if not value or width > 624 or face.getlength(value) > 620:
                        continue
                    penalty = 0 if tokens[end-1][-1] in '。！？' else 100 if tokens[end-1][-1] in '，；' else 800
                    cost = previous[0] + (width-target)**2 + penalty
                    if cost < states.get((end,count),(float('inf'),[]))[0]:
                        states[end,count] = cost, previous[1]+[value]
        best = states.get((len(tokens),len(greedy)))
        if best:
            return size, best[1]
    raise ValueError('帮助台词超过四行')


def parse_commands(help_text):
    commands = []
    for raw in help_text.splitlines():
        if raw.startswith(('#bz ', '抽老婆  ')):
            pair = re.split(r'\s{2,}', raw, maxsplit=1)
            if len(pair) != 2:
                match = re.match(r'^(#bz\s+\S+(?:\s+<[^>]+>|\s+\[[^\]]+\])*)\s+(.+)$', raw)
                if not match:
                    raise ValueError('帮助命令缺少说明: '+raw)
                pair = list(match.groups())
            commands.append(tuple(pair))
    if not commands:
        raise ValueError('帮助命令为空')
    return commands


def groups(help_text, is_admin):
    result = OrderedDict()
    for command, description in parse_commands(help_text):
        word = command.removeprefix('#bz ').split()[0]
        if is_admin:
            title = ('职业播报管理' if word == '职业播报' else '赞赏登记（私聊）' if word == '支持'
                     else '赞赏鸣谢' if word == 'thanks' else '缓存与推送')
        else:
            title = ('看玩家与战绩' if word in {'me', 'stat', 'history'} else '订阅每日战报（仅群聊）'
                     if word in {'watch', 'unwatch', 'watchlist'} else '物品别名'
                     if word in {'别名', '删别名', 'alias', 'delalias'} else '支持丘Bot'
                     if word == '支持' else '群聊互动' if word == '抽老婆' else '查卡牌与搭配')
        result.setdefault(title, []).append((command, description))
    order = (['缓存与推送', '职业播报管理', '赞赏鸣谢', '赞赏登记（私聊）'] if is_admin else
             ['查卡牌与搭配', '看玩家与战绩', '物品别名', '群聊互动', '订阅每日战报（仅群聊）', '支持丘Bot'])
    return [(title, result[title]) for title in order if title in result]


@lru_cache(maxsize=4)
def body(help_text, is_admin=False):
    """Cache only immutable command backgrounds; copy before adding an NPC."""
    sections = groups(help_text, is_admin)
    rows = []
    y = 437
    for number, (title, commands) in enumerate(sections, 1):
        rows.append(('heading', y, f'{number:02d}', title))
        y += 69
        for command, description in commands:
            command_lines = wrap(command, 916, 30, True)
            badge = command.startswith(('#bz 阶段榜 ', '#bz 阶段 '))
            available = 916 - font(30, True).getlength(command) - 36 - (98 if badge else 0)
            inline = len(command_lines) == 1 and font(26).getlength(description) <= available
            descriptions = [description] if inline else wrap(description, 898, 26)
            rows.append(('command', y, command_lines, descriptions, inline, badge))
            y += 57 if inline else len(command_lines)*42 + len(descriptions)*37 + 12
        rows.append(('line', y+3))
        y += 38
    note_lines = wrap('<…> 换成实际内容；[…] 为选填，输入时不带括号。', 916, 24)
    if is_admin and any(title == '职业播报管理' for title, _ in sections):
        note_lines += wrap('职业播报可指定目标群，群内可省略群号。', 916, 24)
    npc_y = y + len(note_lines)*35 + 22
    height = npc_y + 320 + 88
    if height > 3600:
        raise ValueError('帮助图片过长')
    image = Image.new('RGB', (WIDTH, height), BG)
    d = ImageDraw.Draw(image)
    ink = ADMIN_INK if is_admin else INK
    def text(x, yy, value, size=30, color=INK, bold=False, anchor='lt'):
        box = d.textbbox((x, yy), value, font=font(size,bold), anchor=anchor)
        if not (0 <= box[0] <= box[2] <= WIDTH and 0 <= box[1] <= box[3] <= height):
            raise ValueError('帮助文字越界: '+value)
        d.text((x, yy), value, font=font(size,bold), fill=color, anchor=anchor)
    d.rectangle((0, 0, WIDTH, 240), fill=ink)
    d.rectangle((64, 0, 1016, 7), fill='#d6b475')
    text(64,35,'巴扎丘Bot   /   THE BAZAAR',25,'#d7c69f')
    text(64,87,'管理员命令指南' if is_admin else '你的巴扎查询指南',65,'#fff8e8',True)
    text(68,183,'仅机器人管理员 · 管理命令独立展示' if is_admin else '查卡牌 · 看战绩 · 找搭配',29,'#d5dfd3')
    d.rounded_rectangle((64,269,1016,405),radius=20,fill='#e9e3d2')
    text(89,289,'管理帮助入口' if is_admin else '第一次用？先试试这一条',25,GOLD,True)
    text(89,334,'#bz help -admin' if is_admin else '#bz db 船锚',41,ink,True)
    if not is_admin:
        text(988,352,'发送到聊天即可查询',25,MUTED,anchor='rt')
    for row in rows:
        kind, yy = row[:2]
        if kind == 'heading':
            d.rounded_rectangle((64,yy,110,yy+43),radius=12,fill=ink)
            text(87,yy+7,row[2],23,'#f5e8c8',True,'mt')
            text(128,yy+2,row[3],34,ink,True)
        elif kind == 'line':
            d.line((64,yy,1016,yy),fill=LINE,width=2)
        else:
            _, _, command_lines, descriptions, inline, badge = row
            if badge:
                x = 98 + round(font(30, True).getlength(command_lines[0]))
                d.rounded_rectangle((x, yy-2, x+82, yy+32), radius=10, fill='#ba482e')
                text(x+41, yy+6, 'NEW', 20, '#fff8e8', True, 'mt')
            for value in command_lines:
                text(82,yy,value,30,ink,True)
                yy += 42
            if inline:
                text(998,row[1]+3,descriptions[0],26,MUTED,anchor='rt')
            else:
                for value in descriptions:
                    text(98,yy,value,26,MUTED)
                    yy += 37
    for index,value in enumerate(note_lines):
        text(82,y+index*35,value,24,MUTED)
    text(64,height-53,'丘Bot · 大巴扎查询助手',24,MUTED)
    text(1016,height-53,'发 #bz help，随时回来看看',24,MUTED,anchor='rt')
    return image, npc_y


def render_help(help_text, conversation, *, is_admin=False, npc=None):
    npc = npc if npc is not None else choose_npc(conversation)
    background, y = body(help_text, is_admin)
    image = background.copy()
    d = ImageDraw.Draw(image)
    d.rounded_rectangle((64,y,1016,y+320),radius=24,fill='#eae5d7')
    d.ellipse((82,y+265,315,y+304),fill='#dbd4c2')
    with Image.open(ART/npc['art']) as source:
        art = source.convert('RGBA')
    art = art.crop(art.getbbox())
    art.thumbnail((250,274),Image.Resampling.LANCZOS)
    image.paste(art,(78+(250-art.width)//2,y+301-art.height),art)
    name_size = 34
    while font(name_size,True).getlength(npc['name']) > 420 and name_size > 24:
        name_size -= 1
    d.text((365,y+29),npc['name'],font=font(name_size,True),fill=INK,anchor='lt')
    d.text((982,y+39),'本次带路人',font=font(23),fill=GOLD,anchor='rt')
    size, lines = fit_quote(npc['quote'])
    for index, value in enumerate(lines):
        d.text((365,y+99+index*44),value,font=font(size),fill=INK,anchor='lt')
    output = BytesIO()
    image.save(output,format='PNG')
    return output.getvalue()
