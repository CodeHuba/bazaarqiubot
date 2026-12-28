import asyncio
import base64
import importlib
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock

from PIL import Image, ImageDraw, PngImagePlugin
import pytest

from test_bz_db_command import load_plugin_module


@pytest.fixture
def qq(monkeypatch):
    load_plugin_module(monkeypatch)
    return importlib.import_module('plugins.bazaar_plugin.qq_images')


def png(image, marker=None):
    output=io.BytesIO()
    info=PngImagePlugin.PngInfo()
    if marker:
        info.add_text('qiubot_watermark',marker)
    image.save(output,format='PNG',pnginfo=info)
    return output.getvalue()


def test_delivery_brand_is_chinese_supported_and_idempotent(qq):
    source=Image.new('RGBA',(600,400),(80,130,160,180))
    data=png(source)
    result=qq.watermark_bytes(data)
    with Image.open(io.BytesIO(result)) as image:
        assert image.info[qq.MARKER_KEY]==qq.MARKER
        assert image.crop((0,0,600,400)).tobytes()==source.tobytes()
    assert qq.LABEL=='巴扎丘 bazaarqiubot.com'
    assert bytes(qq._font(24).getmask('巴'))!=bytes(qq._font(24).getmask('\u0378'))
    assert qq.watermark_bytes(result)==result


def test_old_delivery_footer_is_replaced_without_adding_another_band(qq):
    source=Image.new('RGBA',(1080,600),'#305060')
    old=Image.new('RGBA',(1080,676),qq.BG)
    old.paste(source,(0,0))
    draw=ImageDraw.Draw(old)
    draw.line((0,600,1080,600),fill=qq.LINE)
    draw.text((48,638),qq.DOMAIN,font=qq._font(28),fill='#c3a770',anchor='lm')
    result=qq.watermark_bytes(png(old,qq.LEGACY_MARKER))
    with Image.open(io.BytesIO(result)) as image:
        assert image.size==old.size
        assert image.crop((0,0,1080,600)).tobytes()==source.tobytes()
        assert image.info[qq.MARKER_KEY]==qq.MARKER


def test_cached_native_card_footer_upgrade_preserves_card_content(qq):
    source=Image.new('RGBA',(1200,800),'#211a11')
    draw=ImageDraw.Draw(source)
    draw.rectangle((40,60,1150,700),fill='#604321')
    draw.text((48,750),qq.DOMAIN,font=qq._font(24),fill='#a18e68')
    before=source.crop((0,0,1200,744)).tobytes()
    result=qq.watermark_bytes(png(source,qq.LEGACY_MARKER))
    with Image.open(io.BytesIO(result)) as image:
        assert image.size==source.size
        assert image.crop((0,0,1200,744)).tobytes()==before
        assert image.info[qq.MARKER_KEY]==qq.MARKER


def test_legacy_composition_upgrade_preserves_qr_and_command(qq):
    source=Image.new('RGBA',(1080,702),qq.BG)
    draw=ImageDraw.Draw(source)
    draw.rectangle((904,564,1031,691),fill='white')
    draw.rectangle((920,580,1010,670),fill='black')
    draw.text((48,579),qq.DOMAIN,font=qq._font(26),fill='#e9c27b',anchor='lt')
    draw.text((48,620),'#bz 阵容 原子钟',font=qq._font(22),fill='white',anchor='lt')
    result=qq.watermark_bytes(png(source,qq.LEGACY_MARKER))
    with Image.open(io.BytesIO(result)) as image:
        assert image.size==source.size
        for rect in [(904,564,1032,692),(0,611,700,702)]:
            assert image.crop(rect).tobytes()==source.crop(rect).tobytes()


def test_animation_preserves_frames_timing_and_does_not_repeat_footer(qq):
    frames=[Image.new('RGB',(320,200),color) for color in ['red','blue']]
    output=io.BytesIO()
    frames[0].save(output,format='GIF',save_all=True,append_images=frames[1:],duration=[100,200],loop=2)
    result=qq.watermark_bytes(output.getvalue())
    with Image.open(io.BytesIO(result)) as image:
        assert image.n_frames==2 and image.info['loop']==2
        assert qq.MARKER.encode() in image.info['comment']
        durations=[]
        for i in range(image.n_frames):
            image.seek(i);durations.append(image.info['duration'])
        assert durations==[100,200]
    assert qq.watermark_bytes(result)==result


def test_old_animated_footer_upgrades_without_growing_or_losing_frames(qq):
    frames=[]
    for color in ['red','blue']:
        frame=Image.new('RGB',(320,226),qq.BG)
        frame.paste(Image.new('RGB',(320,200),color),(0,0))
        ImageDraw.Draw(frame).text((12,213),qq.DOMAIN,font=qq._font(10),fill='#c3a770',anchor='lm')
        frames.append(frame)
    output=io.BytesIO()
    frames[0].save(output,format='GIF',save_all=True,append_images=frames[1:],duration=[100,200],
                   comment=qq.LEGACY_MARKER.encode(),loop=1)
    result=qq.watermark_bytes(output.getvalue())
    with Image.open(io.BytesIO(result)) as image:
        assert image.n_frames==2 and image.size==(320,226)
        assert qq.MARKER.encode() in image.info['comment']


def test_all_qq_payload_image_formats_receive_same_brand(qq,tmp_path):
    path=tmp_path/'source.png';path.write_bytes(png(Image.new('RGB',(600,300),'navy')))
    encoded='base64://'+base64.b64encode(path.read_bytes()).decode()
    payload=qq.prepare_payload({'image':encoded,'text':'[CQ:image,file='+str(path)+']',
                                'message':[{'type':'image','data':{'file':str(path)}}]})
    result=base64.b64decode(payload['image'][9:])
    with Image.open(io.BytesIO(result)) as image:
        assert image.info[qq.MARKER_KEY]==qq.MARKER
    assert payload['message'][0]['data']['file']==payload['image']
    assert payload['image'] in payload['text']


@pytest.mark.parametrize('method',['post_private_msg','post_group_msg'])
def test_private_and_group_adapter_apply_brand_before_transport(qq,monkeypatch,method):
    import sys
    monkeypatch.setitem(sys.modules,'bot_query_analytics',SimpleNamespace(delivered=lambda *a,**k:None,
                                                                      mark=lambda **k:None))
    api=SimpleNamespace(**{method:AsyncMock(return_value={'retcode':0})})
    wrapped=qq.ImageApi(api)
    raw=png(Image.new('RGB',(600,300),'navy'))
    response=asyncio.run(getattr(wrapped,method)(image=raw))
    assert response=={'retcode':0}
    sent=getattr(api,method).call_args.kwargs['image']
    with Image.open(io.BytesIO(base64.b64decode(sent[9:]))) as image:
        assert image.info[qq.MARKER_KEY]==qq.MARKER
