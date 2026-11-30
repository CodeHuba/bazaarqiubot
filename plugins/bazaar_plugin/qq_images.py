"""Apply the QQ footer once at delivery; never mutate cached source images."""
import asyncio
import base64
from collections import OrderedDict
from functools import lru_cache
import hashlib
import html
import io
from pathlib import Path
import re
import threading
from urllib.parse import urlparse
from urllib.request import url2pathname

import httpx
from PIL import Image, ImageDraw, ImageFont, ImageOps, PngImagePlugin

DOMAIN = 'bazaarqiubot.com'
LABEL = '巴扎丘 '+DOMAIN
MARKER = LABEL+'|single-footer-v2'
LEGACY_MARKER = DOMAIN+'|single-footer-v1'
MARKER_KEY = 'qiubot_watermark'
BG, GOLD, LINE = '#101621', '#d6b779', '#273244'
MAX_BYTES, MAX_PIXELS = 12*1024*1024, 20_000_000
MAX_ANIMATION_PIXELS = 40_000_000
CACHE_BYTES = 32*1024*1024
CQ_IMAGE = re.compile(r'\[CQ:image,([^\]]*)\]')
FAILURE_TEXT = '[巴扎] 图片暂时处理失败，请稍后重试。'
_cache = OrderedDict()
_cache_size = 0
_cache_lock = threading.Lock()


@lru_cache(maxsize=32)
def _font(size):
    # Latin-only fonts silently turn the Chinese brand name into missing glyphs.
    candidates = [Path(__file__).parent/'assets/native_ui/fonts/NotoSansSC-Bold.ttf',
                  'C:/Windows/Fonts/msyh.ttc',
                  '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc']
    for path in candidates:
        if Path(path).is_file():
            return ImageFont.truetype(path,size)
    raise OSError('未找到水印字体')


def _upgrade_footer(source):
    """Replace known v1 footer slots while preserving chart contents and QR codes."""
    width,height=source.size
    scale=width/1080
    size=max(10,round(28*scale))
    band=max(size+16,round(76*scale))
    top=height-band
    # The old delivery footer has a full-width separator and an opaque plain band.
    if top>=0 and all(source.getpixel((x,top))[:3]==(39,50,68) and
                     source.getpixel((x,height-1))[:3]==(16,22,33)
                     for x in (0,width-1)):
        return source.crop((0,0,width,top)),False
    draw=ImageDraw.Draw(source)
    if width==1200 and height>=700:
        # Earlier native cards used a vertical background gradient in this slot.
        for y in range(height-56,height-4):
            draw.line((44,y,440,y),fill=source.getpixel((0,y)))
        draw.text((48,height-50),LABEL,font=_font(24),fill='#a18e68')
        return source,True
    if width==1080 and height>=271 and source.getpixel((0,height-1))[:3]==(16,22,33):
        # Legacy detailed compositions have a QR code below the original URL.
        qr=(height>=702 and source.getpixel((904,height-138))[:3]==(255,255,255)
            and source.getpixel((1031,height-11))[:3]==(255,255,255))
        if qr:
            draw.rectangle((44,height-129,440,height-91),fill=BG)
            draw.text((48,height-123),LABEL,font=_font(26),fill='#e9c27b',anchor='lt')
        else:
            draw.rectangle((width-360,height-45,width-35,height-5),fill=BG)
            draw.text((48,height-40),LABEL,font=_font(23),fill='#a8b5c7',anchor='lt')
        return source,True
    return source,False


def _footer(frame, *, legacy_hero_footer=False, legacy_marked=False):
    source = ImageOps.exif_transpose(frame).convert('RGBA')
    if legacy_marked:
        source,complete=_upgrade_footer(source)
        if complete:
            return source
    if legacy_hero_footer and source.size == (1080,1832):
        # Only the known old overview URL slot. The right-hand command is retained.
        ImageDraw.Draw(source).rectangle((44,1774,320,1814),fill=BG)
    width = max(320,source.width)
    scale = width/1080
    size,margin = max(10,round(28*scale)),max(12,round(48*scale))
    height = max(size+16,round(76*scale))
    canvas = Image.new('RGBA',(width,source.height+height),(0,0,0,0))
    canvas.paste(source,((width-source.width)//2,0))
    draw = ImageDraw.Draw(canvas)
    draw.rectangle((0,source.height,width,canvas.height),fill=BG)
    draw.line((0,source.height,width,source.height),fill=LINE,width=max(1,round(scale)))
    font = _font(size)
    # 90% opacity on the opaque footer, without reducing source-image opacity.
    draw.text((margin,source.height+height/2),LABEL,font=font,fill=(195,167,112,255),anchor='lm')
    return canvas


def watermark_bytes(data, *, legacy_hero_footer=False):
    global _cache_size
    if not isinstance(data,bytes) or not data or len(data)>MAX_BYTES:
        raise ValueError('图片数据为空或超过大小限制')
    key = (MARKER,hashlib.sha256(data).digest(),legacy_hero_footer)
    with _cache_lock:
        cached = _cache.get(key)
        if cached is not None:
            _cache.move_to_end(key)
            return cached
    with Image.open(io.BytesIO(data)) as image:
        frames = getattr(image,'n_frames',1)
        if image.width*image.height>MAX_PIXELS or frames>120 or (frames>1 and image.width*image.height*frames>MAX_ANIMATION_PIXELS):
            raise ValueError('图片像素或动画帧数超过限制')
        if image.info.get(MARKER_KEY)==MARKER or MARKER.encode() in image.info.get('comment',b'').splitlines():
            return data
        legacy_marked=(image.info.get(MARKER_KEY)==LEGACY_MARKER or
                       LEGACY_MARKER.encode() in image.info.get('comment',b'').splitlines())
        output = io.BytesIO()
        if frames>1:
            rendered,durations = [],[]
            loop = image.info.get('loop',0)
            comment = image.info.get('comment',b'')
            for index in range(frames):
                image.seek(index)
                durations.append(image.info.get('duration',100))
                frame=image.copy()
                if legacy_marked:
                    # Only the delivery adapter marks GIFs; palette quantization can
                    # change separator colours, so use the known old band geometry.
                    size=max(10,round(28*frame.width/1080))
                    band=max(size+16,round(76*frame.width/1080))
                    frame=frame.crop((0,0,frame.width,frame.height-band))
                rendered.append(_footer(frame,legacy_hero_footer=legacy_hero_footer))
            rendered[0].save(output,format='GIF',save_all=True,append_images=rendered[1:],
                             duration=durations,loop=loop,disposal=2,
                             comment=comment+b'\n'+MARKER.encode())
        else:
            metadata = PngImagePlugin.PngInfo()
            metadata.add_text(MARKER_KEY,MARKER)
            _footer(image,legacy_hero_footer=legacy_hero_footer,legacy_marked=legacy_marked).save(output,format='PNG',pnginfo=metadata)
    result = output.getvalue()
    if len(result)>MAX_BYTES:
        raise ValueError('处理后的图片超过大小限制')
    with _cache_lock:
        if len(result)<=CACHE_BYTES:
            while _cache and _cache_size+len(result)>CACHE_BYTES:
                _,removed = _cache.popitem(last=False)
                _cache_size -= len(removed)
            # Another worker may have completed the same input while rendering.
            previous = _cache.pop(key,None)
            if previous is not None:
                _cache_size -= len(previous)
            _cache[key] = result
            _cache_size += len(result)
    return result


def _read_url(url):
    with httpx.Client(timeout=httpx.Timeout(8,connect=3),follow_redirects=True,
                      max_redirects=3,trust_env=False) as client:
        with client.stream('GET',url) as response:
            response.raise_for_status()
            length = response.headers.get('content-length')
            if length and int(length)>MAX_BYTES:
                raise ValueError('远程图片超过大小限制')
            content = bytearray()
            for block in response.iter_bytes():
                content.extend(block)
                if len(content)>MAX_BYTES:
                    raise ValueError('远程图片超过大小限制')
    return bytes(content)


def read_image(value):
    if isinstance(value,bytes):return value
    if isinstance(value,Path):value=str(value)
    if not isinstance(value,str):raise ValueError('不支持的图片来源')
    if value.startswith('base64://'):
        if len(value)>MAX_BYTES*4//3+32:raise ValueError('图片超过大小限制')
        return base64.b64decode(value[9:],validate=True)
    if value.startswith('data:image/') and ';base64,' in value:
        return read_image('base64://'+value.split(';base64,',1)[1])
    parsed = urlparse(value)
    if parsed.scheme in ('http','https'):
        return _read_url(value)
    if parsed.scheme=='file':
        if parsed.netloc not in ('','localhost'):raise ValueError('不支持网络文件路径')
        value=url2pathname(parsed.path)
    path = Path(value)
    if not path.is_file() or path.stat().st_size>MAX_BYTES:raise OSError('图片不存在或超过大小限制')
    return path.read_bytes()


def upload_value(value, *, legacy_hero_footer=False):
    data = watermark_bytes(read_image(value),legacy_hero_footer=legacy_hero_footer)
    return 'base64://'+base64.b64encode(data).decode('ascii')


def prepare_reply(text):
    def replace(match):
        attrs = dict(part.split('=',1) for part in match.group(1).split(',') if '=' in part)
        source = html.unescape(attrs.get('file') or attrs.get('url') or '')
        try:return '[CQ:image,file='+upload_value(source)+']'
        except Exception as exc:
            print('[qq-images] 图片处理失败: '+type(exc).__name__,flush=True)
            return ''
    return CQ_IMAGE.sub(replace,text).strip() or FAILURE_TEXT


def _segments(message):
    if isinstance(message,str):return prepare_reply(message) if '[CQ:image,' in message else message
    if not isinstance(message,list):return message
    result = []
    for segment in message:
        if not isinstance(segment,dict) or segment.get('type')!='image':
            result.append(segment);continue
        body = dict(segment.get('data') or {})
        try:
            body['file'] = upload_value(body.get('file') or body.get('url'))
            body.pop('url',None)
            result.append(dict(segment,data=body))
        except Exception as exc:
            print('[qq-images] 图片段处理失败: '+type(exc).__name__,flush=True)
    return result or [{'type':'text','data':{'text':FAILURE_TEXT}}]


def prepare_payload(payload):
    result = dict(payload)
    if result.get('image'):
        try:result['image']=upload_value(result['image'])
        except Exception as exc:
            print('[qq-images] 图片上传处理失败: '+type(exc).__name__,flush=True)
            result.pop('image',None)
            if not result.get('text') and not result.get('message'):result['text']=FAILURE_TEXT
    for key in ('text','message'):
        if key in result:result[key]=_segments(result[key])
    return result


class ImageApi:
    """Per-plugin adapter: transport exceptions/acknowledgements remain unchanged."""
    def __init__(self,api):
        self.api=api
        self.slots=asyncio.Semaphore(1)

    def __getattr__(self,name):return getattr(self.api,name)

    async def _send(self,method,args,payload):
        async with self.slots:
            prepared=await asyncio.to_thread(prepare_payload,payload)
        try:
            from bot_query_analytics import delivered, mark
        except ModuleNotFoundError as error:
            if error.name != 'bot_query_analytics':
                raise
            return await getattr(self.api,method)(*args,**prepared)
        if payload.get('image') and not prepared.get('image'):
            mark(degraded=True)
            if not payload.get('text') and not payload.get('message'):
                mark(delivery_override='failed', error='image_prepare')
        try:
            response = await getattr(self.api,method)(*args,**prepared)
        except Exception:
            delivered(failed=True)
            raise
        delivered(response)
        return response

    async def post_group_msg(self,*args,**payload):
        return await self._send('post_group_msg',args,payload)

    async def post_private_msg(self,*args,**payload):
        return await self._send('post_private_msg',args,payload)
