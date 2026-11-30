"""Administrator-triggered support posters; rendering and delivery are separate."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from functools import lru_cache
import json
import logging
from pathlib import Path
import random
import re
import shlex
import unicodedata
import uuid

from PIL import Image, ImageDraw, ImageFont

BASE=Path(__file__).resolve().parent
OUTPUT=BASE.parents[1]/'data/charts/thanks'
BG,INK,MUTED,GOLD,LINE='#fbf8ef','#263832','#66756b','#987032','#dedacb'
WIDTH,HEIGHT=1080,1380
LOG=logging.getLogger(__name__)
_random=random.SystemRandom()
USAGE=('用法：\n#bz thanks preview <赞赏人ID> [称呼]\n'
       '#bz thanks <QQ群号> <赞赏人ID> [称呼]\n'
       '感谢对 bazaarqiubot.com 和丘Bot 的支持；仅机器人管理员可用。')


@dataclass(frozen=True)
class Request:
    group_id: int | None
    supporter_id: str
    name: str


def _visible(value,label,limit):
    value=value.strip()
    if not value or len(value)>limit or any(unicodedata.category(c).startswith('C') for c in value) or '[CQ:' in value:
        raise ValueError(f'{label}须为 1—{limit} 个可见字符，不支持控制字符或 CQ 码')
    return value


def parse_request(arg):
    if any(unicodedata.category(c).startswith('C') for c in arg):
        raise ValueError('参数不能包含换行或控制字符')
    try:parts=shlex.split(arg)
    except ValueError:raise ValueError('引号未闭合；带空格的 ID 或称呼请用成对双引号包住') from None
    if len(parts)<2:raise ValueError(USAGE)
    mode=parts.pop(0)
    if mode.casefold()=='preview':group_id=None
    else:
        if not re.fullmatch(r'[1-9][0-9]{4,11}',mode):raise ValueError('QQ群号须为 5—12 位数字')
        group_id=int(mode)
    supporter_id=_visible(parts.pop(0),'赞赏人ID',40)
    name=_visible(' '.join(parts),'称呼',40) if parts else ''
    return Request(group_id,supporter_id,name)


@lru_cache(maxsize=1)
def thanks_lines():
    from .npc_dialogue import NPCS
    data=json.loads((BASE/'npc_thanks.json').read_text(encoding='utf-8'))
    if data.get('schema')!=1:raise ValueError('感谢台词格式不兼容')
    entries=data['entries']
    if set(entries)!={npc['id'] for npc in NPCS}:raise ValueError('感谢台词与 NPC 角色池不一致')
    for lines in entries.values():
        if not lines:raise ValueError('感谢台词为空')
        for line in lines:
            if not 1<=len(line['title'])<=75 or not 1<=len(line['quote'])<=130:
                raise ValueError('感谢台词长度不合适')
            if 'bazaarqiubot.com' not in line['quote'] or '丘Bot' not in line['quote']:
                raise ValueError('感谢对象缺失')
    return entries


def select_thanks(supporter_id):
    from .npc_dialogue import choose_npc
    entries=thanks_lines()
    npc=choose_npc('thanks:'+supporter_id,'gain')
    return npc,dict(_random.choice(entries[npc['id']]))


def render_poster(request, *, npc=None, line=None, preview=False, directory=None):
    from .player_report import _font_path
    from .npc_dialogue import ART
    if npc is None or line is None:npc,line=select_thanks(request.supporter_id)
    image=Image.new('RGB',(WIDTH,HEIGHT),BG);draw=ImageDraw.Draw(image);fonts={}
    def font(size,bold=False):
        key=size,bold
        if key not in fonts:fonts[key]=ImageFont.truetype(_font_path(bold),size)
        return fonts[key]
    def text(x,y,value,size=30,color=INK,bold=False,align='left'):
        anchor={'left':'lt','center':'mt','right':'rt'}[align]
        bounds=draw.textbbox((x,y),value,font=font(size,bold),anchor=anchor)
        if not (0<=bounds[0]<=bounds[2]<=WIDTH and 0<=bounds[1]<=bounds[3]<=HEIGHT):
            raise ValueError('感谢海报文本超出画布')
        draw.text((x,y),value,font=font(size,bold),fill=color,anchor=anchor)
    def wrap(value,width,size,bold=False,words=True):
        lines=[];current=''
        tokens=re.findall(r'丘Bot|[A-Za-z0-9]+(?:[._/-][A-Za-z0-9]+)*|.',value) if words else list(value)
        grouped=[]
        for token in tokens:
            if token in '，。！？；：、）》」】' and grouped:grouped[-1]+=token
            else:grouped.append(token)
        for token in grouped:
            if current and draw.textlength(current+token,font=font(size,bold))>width:
                lines.append(current.rstrip());current=''
            current+=token if current else token.lstrip()
        return lines+[current]
    draw.rectangle((64,0,1016,8),fill=GOLD)
    text(66,57,'bazaarqiubot.com  /  丘Bot',25,MUTED)
    text(1014,57,'支持鸣谢',25,GOLD,align='right')
    text(64,144,'感谢你的赞赏',80,INK,True)
    text(68,255,'每一份心意，都在支持 bazaarqiubot.com 和丘Bot。',29,MUTED)
    draw.line((68,330,1012,330),fill=LINE,width=2)
    draw.rounded_rectangle((68,363,1012,622),radius=24,fill=INK)
    text(540,390,'感谢赞赏人 ID',28,'#ddc18b',align='center')
    size=94
    while size>38 and draw.textlength(request.supporter_id,font=font(size,True))>850:size-=2
    id_lines=wrap(request.supporter_id,850,size,True,words=False)
    if len(id_lines)>2:raise ValueError('赞赏人ID过长，无法完整排版')
    for index,value in enumerate(id_lines):text(540,446+index*58,value,size,'#fff3cf',True,'center')
    if request.name:
        size=30
        while size>20 and draw.textlength(request.name,font=font(size))>850:size-=2
        text(540,582 if len(id_lines)>1 else 572,request.name,size,'#d7e0d6',align='center')
    with Image.open(ART/npc['art']) as source:portrait=source.convert('RGBA')
    box=portrait.getbbox()
    if box is None:raise ValueError('NPC 形象为空')
    portrait=portrait.crop(box);portrait.thumbnail((340,440),Image.Resampling.LANCZOS)
    draw.ellipse((76,1007,394,1063),fill='#e9e5d7')
    image.paste(portrait,(66+(340-portrait.width)//2,1045-portrait.height),portrait)
    name_size=36
    while name_size>24 and draw.textlength(npc['name'],font=font(name_size,True))>550:name_size-=2
    text(452,687,npc['name'],name_size,GOLD,True)
    # Reserve the same compact area for any character's full gratitude text.
    for size in (28,26):
        title_lines=wrap(line['title'],550,size+3,True)
        quote_lines=wrap(line['quote'],550,size)
        if 754+len(title_lines)*(size+16)+25+len(quote_lines)*(size+15)<=1120:break
    else:raise ValueError('NPC 感谢台词过长')
    y=754
    for value in title_lines:text(452,y,value,size+3,INK,True);y+=size+16
    y+=25
    for value in quote_lines:text(452,y,value,size,INK);y+=size+15
    text(540,1165,'愿好心意有回响，愿好故事继续发生。',31,GOLD,align='center')
    draw.line((68,1253,1012,1253),fill=LINE,width=2)
    text(68,1282,'因你支持，继续同行。',25,MUTED)
    text(1012,1282,'bazaarqiubot.com · 丘Bot',25,MUTED,align='right')
    if preview:text(540,1340,'效果预览 · NPC 台词为趣味创作',20,MUTED,align='center')
    target=Path(directory or OUTPUT);target.mkdir(parents=True,exist_ok=True)
    path=target/(uuid.uuid4().hex+'.png');image.save(path)
    return str(path.resolve())


async def handle_thanks(plugin,arg,event):
    # Check before parsing or touching the NPC pool, filesystem, or QQ transport.
    if not plugin._is_bot_admin(event):return '[丘Bot] 只有机器人管理员能发送赞赏感谢海报'
    try:request=parse_request(arg)
    except ValueError as error:return str(error)
    if not hasattr(plugin,'_thanks_lock'):plugin._thanks_lock=asyncio.Lock()
    if plugin._thanks_lock.locked():return '[丘Bot] 正在生成感谢海报，请稍后再试'
    async with plugin._thanks_lock:
        from .qq_images import upload_value
        try:
            def build():
                path=render_poster(request,preview=request.group_id is None)
                return upload_value(path)
            upload=await asyncio.to_thread(build)
        except Exception:
            LOG.exception('赞赏感谢海报生成失败')
            return '[丘Bot] 感谢海报生成失败，未向目标群发送'
        api=plugin._image_api()
        try:
            if request.group_id is not None:
                result=await api.post_group_msg(group_id=request.group_id,image=upload)
            elif getattr(event,'message_type',None)=='private':
                result=await api.post_private_msg(user_id=event.user_id,image=upload)
            else:
                result=await api.post_group_msg(group_id=event.group_id,image=upload)
            if isinstance(result,dict) and (result.get('status') in ('failed','error') or result.get('retcode',0)!=0):
                raise RuntimeError('QQ API returned a failed response')
        except Exception:
            LOG.exception('赞赏感谢海报发送未确认')
            return '[丘Bot] 发送失败或结果未确认，未自动重试；请先核实目标会话中的消息'
    if request.group_id is not None:return f'感谢海报已发送至 QQ 群 {request.group_id}'
    return None
