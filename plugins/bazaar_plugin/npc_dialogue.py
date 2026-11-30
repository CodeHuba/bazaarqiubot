"""Local game-character dialogue with contextual emotions and shuffled rotation."""
from collections import deque
from copy import deepcopy
import json
import logging
from pathlib import Path
import random
import threading

BASE=Path(__file__).resolve().parent
CATALOG=BASE/'npc_catalog.json'
ART=BASE/'assets/goal-npcs'
EMOTION_LABELS = {
    'adore': '膜拜', 'praise': '赞赏', 'scorn': '鄙夷', 'regret': '惋惜',
    'tease': '调侃', 'encourage': '鼓励', 'challenge': '邀战', 'calm': '沉着',
    'amazed': '惊讶', 'proud': '得意',
}
# Weights are about this score change, never inferred personality or real mood.
WEIGHTS = {
    'gain': dict(praise=38, adore=27, amazed=30, proud=24, tease=12, challenge=9),
    'loss': dict(scorn=18, regret=32, encourage=34, calm=28, tease=23, challenge=22),
    'close': dict(challenge=42, tease=24, calm=24, encourage=24, praise=15, adore=8),
    'flat': dict(tease=30, calm=27, challenge=18, encourage=18, praise=14, adore=5),
}
_random=random.SystemRandom()
_lock=threading.Lock()
_rotation={}


def load_catalog():
    document=json.loads(CATALOG.read_text(encoding='utf-8'))
    if document.get('schema') != 2 or set(document['emotions']) != set(EMOTION_LABELS):
        raise ValueError('NPC 角色库格式不兼容')
    result=[];seen=set()
    for original in document['npcs']:
        npc=deepcopy(original)
        if npc['id'] in seen or not npc['name'].strip():raise ValueError('NPC 标识重复或名称缺失')
        seen.add(npc['id'])
        if Path(npc['art']).name!=npc['art'] or not (ART/npc['art']).is_file():
            raise ValueError('NPC 素材缺失或路径不合法: '+npc['id'])
        voices = npc['lines']
        for emotion, lines in voices.items():
            if emotion not in EMOTION_LABELS or not isinstance(lines, list) or not lines or any(
                not isinstance(line, str) or not line.strip() or len(line) > 60 for line in lines
            ):
                raise ValueError('NPC 台词缺失或过长: '+npc['id']+'/'+emotion)
        if not {'adore', 'praise', 'scorn'} <= voices.keys() or any(
            len(weights.keys() & voices.keys()) < 2 for weights in WEIGHTS.values()
        ):
            raise ValueError('NPC 台词无法轮换: '+npc['id'])
        # Compatibility for existing preview tools; production uses weighted lines.
        npc.update(gain=voices['praise'][0], loss=voices['scorn'][0],
                   close=voices.get('challenge', voices['praise'])[0])
        result.append(npc)
    if not result:raise ValueError('NPC 角色库为空')
    return tuple(result)


NPCS=load_catalog()
_index={npc['id']:npc for npc in NPCS}


def choose_npc(username,mood):
    """Visit the whole pool before repeating; avoid the prior portrait and emotion."""
    mood=mood if mood in WEIGHTS else 'flat'
    key=username.strip().casefold()
    with _lock:
        if key not in _rotation:
            if len(_rotation)>=2048:_rotation.pop(next(iter(_rotation)))
            _rotation[key]=dict(queue=deque(),last_id=None,last_emotion=None,last_quote=None)
        state=_rotation[key]
        if not state['queue']:
            identities=list(_index)
            _random.shuffle(identities)
            if len(identities)>1 and identities[0]==state['last_id']:
                identities[0],identities[1]=identities[1],identities[0]
            state['queue'].extend(identities)
        npc=deepcopy(_index[state['queue'].popleft()])
        emotions = [tone for tone in npc['lines']
                    if tone in WEIGHTS[mood] and tone != state['last_emotion']]
        weights = [WEIGHTS[mood][tone] for tone in emotions]
        emotion=_random.choices(emotions,weights=weights,k=1)[0]
        lines=[line for line in npc['lines'][emotion] if line!=state['last_quote']]
        quote=_random.choice(lines or npc['lines'][emotion])
        state.update(last_id=npc['id'],last_emotion=emotion,last_quote=quote)
        npc.update(quote=quote,emotion=emotion,emotion_label=EMOTION_LABELS[emotion])
    return npc
