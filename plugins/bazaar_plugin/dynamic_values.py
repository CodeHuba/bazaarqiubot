"""Conservative, symbolic explanations for encyclopedia tooltip values.

No run state is assumed; unsupported selectors remain explicitly unresolved.
"""
from dataclasses import dataclass
import math
import re

from . import gamedata_client as game

ATTRIBUTES = {**game.ATTRIBUTE_UNIT_ZH, 'HealthMax': '最大生命值', 'Health': '当前生命值',
              'Income': '收入', 'Gold': '金币', 'Shield': '护盾', 'Burn': '灼烧', 'Poison': '剧毒',
              'EnragedDurationMax': '暴怒总时长', 'CooldownMax': '冷却时间'}
SECTIONS = {'SelfHand': '己方布阵区', 'SelfStash': '己方储藏区',
            'OpponentHand': '敌方布阵区', 'OpponentStash': '敌方储藏区'}


@dataclass
class Expression:
    text: str
    number: float | None = None
    rounded: bool = False


def number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return Expression(f'{value:g}', value)


def combine(left, right, mode, rounded=False):
    if left is None or right is None or mode not in {'Add', 'Subtract', 'Multiply', 'Divide'}:
        return None
    if mode == 'Divide' and right.number == 0:
        return None
    if left.number is not None and right.number is not None:
        a, b = left.number, right.number
        result = {'Add': lambda: a+b, 'Subtract': lambda: a-b,
                  'Multiply': lambda: a*b, 'Divide': lambda: a/b}[mode]()
        return number(game._round_native(result) if rounded and mode in {'Multiply', 'Divide'} else result)
    if mode in {'Multiply', 'Divide'} and right.number == 1:
        return Expression(left.text, left.number, left.rounded or rounded)
    if mode in {'Add', 'Subtract'} and right.number == 0:
        return left
    if mode == 'Add' and left.number == 0:
        return right
    if mode == 'Multiply' and right.number == .001 and left.text.endswith('（毫秒）'):
        return Expression(left.text[:-4]+'（秒）', rounded=left.rounded or rounded)
    # Percentage notation retains the exact coefficient, without inventing live values.
    operator = {'Add': '＋', 'Subtract': '－', 'Multiply': '×', 'Divide': '÷'}[mode]
    rhs = f'{right.number*100:g}%' if mode == 'Multiply' and right.number is not None and 0 < right.number < 1 else right.text
    lhs = f'（{left.text}）' if any(op in left.text for op in ('＋', '－')) and mode in {'Multiply', 'Divide'} else left.text
    if right.number is None:
        rhs = f'（{rhs}）'
    return Expression(f'{lhs} {operator} {rhs}', rounded=left.rounded or right.rounded or rounded)


class Resolver:
    def __init__(self, abilities, auras, attrs, translate, active_auras=None, base_attrs=None):
        self.abilities, self.auras, self.attrs, self.translate = abilities, auras, attrs, translate
        self.active_auras, self.base_attrs = active_auras or {}, base_attrs or {}
        self.visiting = set()

    def attribute(self, key):
        if key in self.attrs: return number(self.attrs[key])
        if key in self.visiting: return None
        matches = [a for a in self.active_auras.values()
                   if (a.get('Action') or {}).get('$type') == 'TAuraActionCardModifyAttribute'
                   and (a.get('Action') or {}).get('AttributeType') == key
                   and ((a.get('Action') or {}).get('Target') or {}).get('$type') == 'TTargetCardSelf']
        if len(matches) != 1: return None
        aura = matches[0]
        action = aura['Action']
        if aura.get('Prerequisites') or action['Target'].get('Conditions') or aura.get('WorksIn') not in (None, 'Anywhere') or aura.get('ActiveIn') not in (None, 'HandOnly', 'HandAndStash'):
            return None
        self.visiting.add(key)
        try:
            value = self.value(action.get('Value'))
            if action.get('Operation') == 'Set': return value
            # A missing attribute begins at zero in this explicit self-aura path.
            return combine(number(self.base_attrs.get(key, 0)), value, action.get('Operation'))
        finally:
            self.visiting.remove(key)

    def selector(self, target):
        section = SECTIONS.get(target.get('TargetSection'))
        if target.get('$type') != 'TTargetCardSection' or not section:
            return None
        condition = target.get('Conditions') or {}
        kind = condition.get('$type')
        if condition.get('IsNot'):
            return None
        suffix = ''
        if kind == 'TCardConditionalSize':
            sizes = {'Small': '小型', 'Medium': '中型', 'Large': '大型'}
            values = condition.get('Sizes') or []
            if not values or any(v not in sizes for v in values): return None
            suffix = '或'.join(sizes[v] for v in values)
        elif kind == 'TCardConditionalTag':
            tags = condition.get('Tags') or []
            # A multi-tag selector needs its precise AND/OR semantics verified first.
            if len(tags) != 1: return None
            suffix = self.translate({'Text': tags[0]}, 'zh-CN')
        elif condition:
            return None
        return section+suffix+'物品数量'+('（不含自身）' if target.get('ExcludeSelf') else '（含自身，若符合条件）')

    def value(self, value, raw=False):
        if not isinstance(value, dict): return None
        kind = value.get('$type')
        target = value.get('Target') or {}
        if kind == 'TFixedValue':
            result = number(value.get('Value'))
        elif kind == 'TReferenceValueCardAttribute':
            if target and (target.get('$type') != 'TTargetCardSelf' or target.get('Conditions')): return None
            result = self.attribute(value.get('AttributeType'))
        elif kind in {'TReferenceValuePlayerAttribute', 'TReferenceValuePlayerAttributeUnscaled'}:
            label = ATTRIBUTES.get(value.get('AttributeType'))
            who = {'Self': '你的', 'Opponent': '敌方的'}.get(target.get('TargetMode'))
            if target.get('$type') != 'TTargetPlayerRelative' or target.get('Conditions') or not label or not who: return None
            # Raw duration references are milliseconds, so preserve that unit in formulas.
            if value.get('AttributeType') == 'EnragedDurationMax': label += '（毫秒）'
            result = Expression(who+label)
        elif kind == 'TReferenceValueCardCount':
            label = self.selector(target)
            result = Expression(label) if label else None
        elif kind == 'TReferenceValueCardTagCount':
            if target.get('$type') != 'TTargetCardSelf' or target.get('Conditions') or not value.get('Distinct'): return None
            result = Expression('此物品当前拥有的不同类型数量')
        else:
            return None
        modifier = value.get('Modifier')
        if raw or not modifier: return result
        return combine(result, self.value(modifier.get('Value')), modifier.get('ModifyMode'), modifier.get('ShouldRound', False))

    def token(self, token):
        # An unknown runtime branch must never silently become its fallback/default zero.
        if '??' in token:
            return None
        parts = token.strip().split('.')
        if len(parts) < 2:
            return number(self.attrs.get(token.strip()))
        collection = {'ability': self.abilities, 'aura': self.auras}.get(parts[0], {})
        action = (collection.get(parts[1]) or {}).get('Action') or {}
        sub = parts[2] if len(parts) == 3 else ''
        if len(parts) > 3: return None
        value = action.get('Value')
        attr = action.get('AttributeType') or game.ACTION_ATTR_MAP.get(action.get('$type'))
        if sub == 'mod':
            return self.value(((value or {}).get('Modifier') or {}).get('Value'))
        if sub == 'ref':
            return self.value(value, raw=True)
        if sub == 'targets':
            return number(self.attrs.get(game.ACTION_TARGETS_MAP.get(action.get('$type'))))
        if sub: return None
        if isinstance(value, dict):
            result = self.value(value)
        else:
            result = self.attribute(attr)
        if result and attr in game.MS_ATTRS:
            result = combine(result, number(1000), 'Divide')
        return result


def explain(text, abilities, auras, attrs, translate, active_auras=None, base_attrs=None):
    """Enrich only unresolved tokens; do not re-render already verified official text."""
    resolver = Resolver(abilities, auras, attrs, translate, active_auras, base_attrs)
    details, keys = [], {}
    def remove_redundant(match):
        value = resolver.token(match.group(1))
        if not value or value.number is not None: return match.group(0)
        formula = re.fullmatch(r'你的(最大生命值|收入)(?: × (\d+(?:\.\d+)?%?))?', value.text)
        if not formula: return match.group(0)
        subject, factor = formula.groups()
        body = text[:match.start()]+text[match.end():]
        body = re.sub(r'\s+', '', body)
        if '你的'+subject not in body and '你'+subject not in body: return match.group(0)
        factor = factor or '1'
        # Only remove a duplicated bracketed computed result when the official
        # body already states that same source and multiplier explicitly.
        coefficient = factor if factor.endswith('%') else factor+'倍'
        pattern = r'(?:你的|你)'+re.escape(subject)+r'的?'+re.escape(coefficient)+r'(?![\d.])'
        return '' if re.search(pattern, body) else match.group(0)
    text = re.sub(r'\[\s*\{([^{}]+)\}\s*\]', remove_redundant, text)
    def replace(match):
        token = match.group(1)
        value = resolver.token(token)
        if value is None:
            parts = token.split('??')[0].strip().split('.')
            collection = {'ability': abilities, 'aura': auras}.get(parts[0], {})
            action = (collection.get(parts[1]) or {}).get('Action', {}) if len(parts) > 1 else {}
            if game._preview_requires_context(action):
                return '〔随局内状态变化；计算方式暂未解析〕'
            return '〔数值暂未解析〕'
        if value.number is not None:
            return value.text
        key = (value.text, value.rounded)
        if key not in keys:
            keys[key] = len(keys)+1
            details.append(f'{keys[key]} = {value.text}'+('；按游戏规则取整' if value.rounded else ''))
        return f'〔计算值{keys[key]}〕'
    display = re.sub(r'\{([^{}]+)\}', replace, text)
    return {'displayText': display, 'dynamicDetails': details}


def effect_display(effect):
    text = effect.get('displayText', effect['text'])
    if effect.get('dynamicDetails'):
        text += '\n计算说明：'+'\n'.join(effect['dynamicDetails'])
    return text
