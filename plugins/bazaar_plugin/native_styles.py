"""Native tooltip number styles, derived from TooltipComponentExtensions.

The numeric positions refer to the rendered plain text, not template token IDs.
Unknown/runtime values and target counts deliberately retain ordinary typography.
"""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

from . import gamedata_client as game

_CONFIG = Path(__file__).parent / "assets/native_ui/config.json"
_NUMBER = re.compile(r"\d+(?:\.\d+)?")
_PLACEHOLDER = re.compile(r"\{[^{}]+\}")
_TAG = re.compile(r"</?native(\d+)>")
_MARKER = re.compile(r"\x01(/?)(\d+)\x02")
_TARGETS = {"ChargeTargets", "FreezeTargets", "HasteTargets", "ReloadTargets", "SlowTargets"}
_PLAYER_ATTRIBUTES = {
    "Burn": "BurnApplyAmount", "CritChance": "CritChance", "DamageCrit": "DamageAmount",
    "Joy": "JoyApplyAmount", "JoyCrit": "JoyApplyAmount", "Health": "HealAmount",
    "HealthMax": "HealAmount", "HealAmount": "HealAmount", "HealCrit": "HealAmount",
    "Poison": "PoisonApplyAmount", "Shield": "ShieldApplyAmount", "ShieldCrit": "ShieldApplyAmount",
    "Gold": "SellPrice", "Income": "SellPrice", "Tempo": "TempoCost",
    "Experience": "Custom_8", "HealthRegen": "Custom_7", "Rage": "RageApplyAmount",
    "RageMax": "RageApplyAmount",
}
# The style switch is intentionally narrower than the value resolver's action map.
_STYLED_ACTIONS = {
    "TActionCardCharge", "TActionCardFreeze", "TActionCardHaste", "TActionCardReload",
    "TActionCardSlow", "TActionPlayerBurnApply", "TActionPlayerBurnRemove", "TActionPlayerDamage",
    "TActionPlayerHeal", "TActionPlayerPoisonApply", "TActionPlayerPoisonRemove",
    "TActionPlayerShieldApply", "TActionPlayerShieldRemove", "TActionPlayerRegenApply",
    "TActionPlayerRageApply",
}


@lru_cache(maxsize=2)
def _attributes(stamp: int) -> dict:
    try:
        return json.loads(_CONFIG.read_text(encoding="utf-8")).get("attributes", {})
    except (OSError, ValueError, TypeError):
        return {}


def _style_attribute(placeholder: str, abilities: dict, auras: dict) -> str | None:
    placeholder = placeholder.strip()
    if "??" in placeholder:
        return None  # A fallback's selected value may have a different semantic style.
    parts = placeholder.split(".")
    if len(parts) == 1:
        return None if placeholder in _TARGETS else placeholder
    if len(parts) > 2 and parts[2] == "targets":
        return None
    collection = abilities if parts[0] == "ability" else auras if parts[0] == "aura" else {}
    action = (collection.get(parts[1]) or {}).get("Action") or {}
    kind = action.get("$type", "")
    if kind in {"TActionPlayerModifyAttribute", "TAuraActionPlayerModifyAttribute"}:
        return _PLAYER_ATTRIBUTES.get(action.get("AttributeType"))
    if kind in {"TActionCardModifyAttribute", "TAuraActionCardModifyAttribute"}:
        return action.get("AttributeType")
    if parts[0] == "ability":
        if kind == "TActionCardDisable":
            return "DisableTargets"
        if kind in _STYLED_ACTIONS:
            return game.ACTION_ATTR_MAP.get(kind)
    return None


def number_styles(template, abilities, auras, attrs, plain_callable) -> list[str | None]:
    """Return nullable native icon names in rendered number occurrence order.

    Tagging and rerendering preserve contextual unit insertion. A full text equality
    check makes this metadata fail closed if rendering or plain-text cleanup changes.
    """
    rendered = game.render_tooltip(template, abilities, auras, attrs, strict_static=True)
    original = _PLACEHOLDER.sub("〔动态数值〕", plain_callable(rendered))
    fallback = [None for _ in _NUMBER.finditer(original)]
    try:
        attribute_styles = _attributes(_CONFIG.stat().st_mtime_ns)
    except OSError:
        return fallback
    if not attribute_styles:
        return fallback
    # Attribute spelling in templates is sometimes lower-case (e.g. custom_0).
    icon_by_attribute = {key.casefold(): value.get("icon") or None for key, value in attribute_styles.items()
                         if isinstance(value, dict)}
    token_styles = []

    def tag(match):
        index = len(token_styles)
        attribute = _style_attribute(match.group()[1:-1], abilities, auras)
        token_styles.append(icon_by_attribute.get(attribute.casefold()) if attribute else None)
        return f"<native{index}>{match.group()}</native{index}>"

    marked = game.render_tooltip(_PLACEHOLDER.sub(tag, template), abilities, auras, attrs, strict_static=True)
    # Keep boundaries through _plain, which strips all TMP/HTML-like tags.
    marked = _TAG.sub(lambda m: f"\x01{'/' if m.group().startswith('</') else ''}{m[1]}\x02", marked)
    marked = _PLACEHOLDER.sub("〔动态数值〕", plain_callable(marked))
    segments, spans, opened = [], [], {}
    cursor = position = 0
    for marker in _MARKER.finditer(marked):
        segment = marked[cursor:marker.start()]
        segments.append(segment)
        position += len(segment)
        index = int(marker[2])
        if marker[1]:
            spans.append((opened.pop(index, position), position, token_styles[index]))
        else:
            opened[index] = position
        cursor = marker.end()
    segments.append(marked[cursor:])
    clean = "".join(segments)
    if clean != original:
        return fallback
    return [next((icon for start, end, icon in spans if start <= match.start() and match.end() <= end), None)
            for match in _NUMBER.finditer(clean)]
