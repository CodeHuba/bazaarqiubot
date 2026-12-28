import importlib.util
from pathlib import Path
from types import ModuleType
from typing import cast

MODULE_PATH = Path(__file__).resolve().parents[1] / "plugins" / "bazaar_plugin" / "gamedata_client.py"


def load_gamedata_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("gamedata_client_under_test", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return cast(ModuleType, module)


def test_merge_item_tier_blocks_joins_numeric_values():
    module = load_gamedata_module()
    assert module._merge_item_tier_blocks([
        ("Bronze", ["造成100伤害"]),
        ("Silver", ["造成150伤害"]),
        ("Gold", ["造成200伤害"]),
    ]) == ["造成100/150/200伤害"]
    assert module._merge_item_tier_blocks([
        ("Bronze", ["物品+20%暴击率"]),
        ("Silver", ["物品+30%暴击率"]),
        ("Gold", ["物品+40%暴击率"]),
    ]) == ["物品+20%/30%/40%暴击率"]
    assert module._merge_item_tier_blocks([
        ("Bronze", ["物品+20%暴击率"]),
        ("Silver", ["物品+20%暴击率"]),
        ("Gold", ["物品+30%暴击率"]),
        ("Diamond", ["物品+30%暴击率"]),
    ]) == ["物品+20%/30%暴击率"]
    assert module._merge_item_tier_blocks([
        ("Bronze", ["造成100伤害"]),
        ("Silver", ["造成100伤害"]),
    ]) == ["造成100伤害"]


def test_merge_item_tier_blocks_keeps_different_text_separate():
    module = load_gamedata_module()
    blocks = [
        ("Bronze", ["造成100伤害"]),
        ("Silver", ["获得护盾"]),
    ]
    assert module._merge_item_tier_blocks(blocks) is None


def test_render_tooltip_preserves_unknown_placeholder():
    module = load_gamedata_module()
    assert module.render_tooltip("获得 {ability.Missing}", {}, {}, {}) == "获得 {ability.Missing}"


def test_render_tooltip_uses_coalesce_fallback():
    module = load_gamedata_module()
    result = module.render_tooltip("造成 {ability.Damage ?? Custom_0} 点伤害", {}, {}, {"Custom_0": 7})
    assert result == "造成 7 点伤害"


def test_coalesce_treats_zero_as_unresolved_like_game_client():
    module = load_gamedata_module()
    abilities = {"Damage": {"Action": {"$type": "TActionPlayerDamage"}}}
    assert module.render_tooltip(
        "造成 {ability.Damage ?? Custom_0} 点伤害", abilities, {},
        {"DamageAmount": 0, "Custom_0": 7},
    ) == "造成 7 点伤害"


def test_render_tooltip_formats_milliseconds_as_seconds():
    module = load_gamedata_module()
    abilities = {"Slow": {"Action": {"$type": "TActionCardSlow"}}}
    assert module.render_tooltip("减速 {ability.Slow}", abilities, {}, {"SlowAmount": 1500}) == "减速 1.5"
    assert module.render_tooltip("{ChargeAmount}秒", {}, {}, {"ChargeAmount": 500}) == "0.5秒"


def test_duration_modifiers_use_the_target_unit_without_converting_counts_or_multipliers():
    module = load_gamedata_module()
    modifier = {"ModifyMode": "Multiply", "Value": {"$type": "TFixedValue", "Value": 1000}}
    base = {"$type": "TReferenceValueCardCount", "Modifier": modifier}
    action = {"$type": "TAuraActionCardModifyAttribute", "AttributeType": "FlatCooldownReduction",
              "Operation": "Add", "Value": base}
    actions = {"0": {"Action": action}}
    for strict in (False, True):
        assert module.render_tooltip("每件缩短{aura.0.mod}秒", {}, actions, {},
                                     strict_static=strict) == "每件缩短1秒"
    assert module.render_tooltip("{aura.0}", {}, actions, {}, strict_static=True) == "{aura.0}"
    modifier["Value"] = {"$type": "TReferenceValueCardAttribute", "AttributeType": "Custom_0"}
    attrs = {"Custom_0": 1500}
    assert module.render_tooltip("{aura.0.mod}秒", {}, actions, attrs, strict_static=True) == "1.5秒"
    assert module.render_tooltip("{aura.0.mod}", {}, actions, {}, strict_static=True) == "{aura.0.mod}"
    action["AttributeType"] = "DamageAmount"
    assert module.render_tooltip("{aura.0.mod}伤害", {}, actions, attrs, strict_static=True) == "1500伤害"
    action.update({"$type": "TActionCardModifyAttribute", "AttributeType": "ChargeAmount"})
    base.update({"$type": "TReferenceValueCardAttribute", "AttributeType": "ChargeAmount"})
    attrs.update({"ChargeAmount": 1000, "Custom_0": 2})
    assert module.render_tooltip("{ability.0.mod}倍", actions, {}, attrs, strict_static=True) == "2倍"


def test_ability_targets_defaults_to_zero_like_game_client():
    module = load_gamedata_module()
    abilities = {"Charge": {"Action": {"$type": "TActionCardCharge"}}}
    assert module.render_tooltip("目标 {ability.Charge.targets}", abilities, {}, {}) == "目标 0"


def test_ability_targets_does_not_fallback_to_target_count():
    module = load_gamedata_module()
    abilities = {"Destroy": {"Action": {"$type": "TActionCardDestroy", "TargetCount": {"$type": "TFixedValue", "Value": 3}}}}
    assert module.render_tooltip("目标 {ability.Destroy.targets}", abilities, {}, {}) == "目标 0"


def test_aura_targets_is_empty_like_game_client():
    module = load_gamedata_module()
    auras = {"Aura": {"Action": {"$type": "TAuraActionCardModifyAttribute"}}}
    assert module.render_tooltip("目标 {aura.Aura.targets}", {}, auras, {}) == "目标 "


def test_unknown_ability_action_resolves_to_zero_like_game_client():
    module = load_gamedata_module()
    abilities = {"Unknown": {"Action": {"$type": "TActionUnknown"}}}
    assert module.render_tooltip("数值 {ability.Unknown}", abilities, {}, {}) == "数值 0"


def test_game_reroll_uses_spawn_count():
    module = load_gamedata_module()
    abilities = {"Reroll": {"Action": {"$type": "TActionGameReroll", "SpawnCount": {"$type": "TFixedValue", "Value": 3}}}}
    assert module.render_tooltip("重掷 {ability.Reroll}", abilities, {}, {}) == "重掷 3"


def test_reference_value_reads_referenced_tier_attribute():
    module = load_gamedata_module()
    abilities = {"Damage": {"Action": {"$type": "TActionCardModifyAttribute", "AttributeType": "DamageAmount", "Value": {"$type": "TReferenceValueCardAttribute", "AttributeType": "Custom_1"}}}}
    assert module.render_tooltip("造成 {ability.Damage} 点伤害", abilities, {}, {"Custom_1": 42}) == "造成 42 点伤害"


def test_reference_value_applies_embedded_modifier():
    module = load_gamedata_module()
    abilities = {
        "Poison": {
            "Action": {
                "$type": "TActionCardModifyAttribute",
                "AttributeType": "PoisonApplyAmount",
                "Value": {
                    "$type": "TReferenceValueCardAttribute",
                    "AttributeType": "Custom_0",
                    "DefaultValue": 0.0,
                    "Modifier": {
                        "ModifyMode": "Multiply",
                        "Value": {"$type": "TFixedValue", "Value": 5.0},
                        "ShouldRound": True,
                    },
                },
            }
        }
    }
    assert module.render_tooltip("中毒 {ability.Poison}", abilities, {}, {"Custom_0": 2}) == "中毒 10"


def test_reference_value_ref_uses_raw_value_without_modifier():
    module = load_gamedata_module()
    abilities = {"Poison": {"Action": {
        "$type": "TActionCardModifyAttribute",
        "Value": {"$type": "TReferenceValueCardAttribute", "AttributeType": "Custom_0",
                  "Modifier": {"ModifyMode": "Multiply", "Value": {"$type": "TFixedValue", "Value": 5.0}}}
    }}}
    assert module.render_tooltip("{ability.Poison.ref}", abilities, {}, {"Custom_0": 2}) == "2"


def test_modifier_accessor_reads_modifier_value():
    module = load_gamedata_module()
    abilities = {"Damage": {"Action": {"$type": "TActionCardModifyAttribute", "AttributeType": "DamageAmount", "Value": {"$type": "TValueModifier", "Modifier": {"Value": {"$type": "TFixedValue", "Value": 9}}}}}}
    assert module.render_tooltip("增加 {ability.Damage.mod}", abilities, {}, {}) == "增加 9"


def test_modify_attribute_uses_action_value_before_target_attribute():
    module = load_gamedata_module()
    abilities = {"Damage": {"Action": {"$type": "TActionCardModifyAttribute", "AttributeType": "DamageAmount", "Value": {"$type": "TFixedValue", "Value": 9}}}}
    # The implicit unit is retained; the action's 9 must win over the target's 100.
    assert module.render_tooltip("修改 {ability.Damage}", abilities, {}, {"DamageAmount": 100}) == "修改 9伤害"


def test_legendary_quest_uses_diamond_reward_tier():
    module = load_gamedata_module()
    reward = {"Tiers": {
        "Diamond": {"Attributes": {"Custom_0": 20}},
        "Legendary": {"Attributes": {"Custom_0": 99}},
    }}
    assert module._get_quest_reward_attributes(reward, "Legendary") == {"Custom_0": 20}


def test_runtime_reference_values_use_default_without_runtime_targets():
    module = load_gamedata_module()
    for value_type in (
        "TReferenceValueCardAttributeAggregate",
        "TReferenceValueCardAttributeUnscaled",
        "TReferenceValuePlayerAttribute",
        "TReferenceValuePlayerAttributeUnscaled",
    ):
        value = {
            "$type": value_type,
            "AttributeType": "Custom_0",
            "DefaultValue": 7,
        }
        assert module._resolve_value_object(value, {"Custom_0": 99}) == (7, "")
        assert module._resolve_raw_value_object(value, {"Custom_0": 99}) == (7, "")


def test_tier_tooltips_respect_tooltip_ids():
    module = load_gamedata_module()
    item = {
        "Tiers": {
            "Gold": {"TooltipIds": [0, 1], "Attributes": {}},
            "Diamond": {"TooltipIds": [0], "Attributes": {}},
        },
        "Localization": {"Tooltips": [
            {"Content": {"Text": "always"}},
            {"Content": {"Text": "gold only"}},
        ]},
    }
    assert module.get_tier_tooltips(item, "Gold") == ["always", "gold only"]
    assert module.get_tier_tooltips(item, "Diamond") == ["always"]


def test_cooldown_modifier_formats_milliseconds_as_seconds():
    module = load_gamedata_module()
    abilities = {"Trail": {"Action": {
        "$type": "TActionCardModifyAttribute",
        "AttributeType": "CooldownMax",
        "Value": {"$type": "TFixedValue", "Value": 1000},
    }}}
    assert module.render_tooltip(
        "双方所有物品的冷却时间延长 {ability.Trail} 秒",
        abilities, {}, {},
    ) == "双方所有物品的冷却时间延长 1 秒"


def test_flat_cooldown_reduction_aura_uses_target_attribute_unit():
    module = load_gamedata_module()
    auras = {"Trail": {"Action": {
        "$type": "TAuraActionCardModifyAttribute",
        "AttributeType": "FlatCooldownReduction",
        "Operation": "Subtract",
        "Value": {
            "$type": "TReferenceValueCardAttribute",
            "AttributeType": "Custom_0",
            "DefaultValue": 0.0,
        },
    }}}
    assert module.render_tooltip(
        "双方所有物品的冷却时间延长 {aura.Trail} 秒",
        {}, auras, {"Custom_0": 2000},
    ) == "双方所有物品的冷却时间延长 2 秒"


def test_render_tooltip_adds_units_for_sharkray_damage_and_poison():
    module = load_gamedata_module()
    abilities = {
        "Damage": {"Action": {
            "$type": "TActionCardModifyAttribute",
            "AttributeType": "DamageAmount",
            "Value": {"$type": "TReferenceValueCardAttribute", "AttributeType": "Custom_0"},
        }},
        "Poison": {"Action": {
            "$type": "TActionCardModifyAttribute",
            "AttributeType": "PoisonApplyAmount",
            "Value": {"$type": "TReferenceValueCardAttribute", "AttributeType": "Custom_1"},
        }},
    }
    assert module.render_tooltip(
        "加速伙伴时，己方伙伴获得 {ability.Damage} 和 {ability.Poison}",
        abilities, {}, {"Custom_0": 5, "Custom_1": 1},
    ) == "加速伙伴时，己方伙伴获得 5伤害 和 1剧毒"


def test_render_tooltip_adds_units_for_real_multi_attribute_cards():
    module = load_gamedata_module()

    def action(attribute, source):
        return {"Action": {
            "$type": "TActionCardModifyAttribute",
            "AttributeType": attribute,
            "Value": {"$type": "TReferenceValueCardAttribute", "AttributeType": source},
        }}

    assert module.render_tooltip(
        "相邻物品获得 {ability.1} 和 {ability.2}",
        {"1": action("BurnApplyAmount", "Custom_1"), "2": action("ShieldApplyAmount", "Custom_2")},
        {}, {"Custom_1": 1, "Custom_2": 5},
    ) == "相邻物品获得 1灼烧 和 5护盾"
    assert module.render_tooltip(
        "你的物品获得 {ability.0}, {ability.1} 和 {ability.2}",
        {
            "0": action("DamageAmount", "Custom_0"),
            "1": action("HealAmount", "Custom_1"),
            "2": action("ShieldApplyAmount", "Custom_2"),
        }, {}, {"Custom_0": 10, "Custom_1": 10, "Custom_2": 10},
    ) == "你的物品获得 10伤害, 10治疗 和 10护盾"
    assert module.render_tooltip(
        "燃烧 {ability.0}。剧毒 {ability.1}",
        {"0": {"Action": {"$type": "TActionPlayerBurnApply"}},
         "1": {"Action": {"$type": "TActionPlayerPoisonApply"}}},
        {}, {"BurnApplyAmount": 3, "PoisonApplyAmount": 3},
    ) == "燃烧 3。剧毒 3"


def test_render_tooltip_does_not_duplicate_explicit_units():
    module = load_gamedata_module()
    abilities = {"Damage": {"Action": {"$type": "TActionPlayerDamage"}}}
    assert module.render_tooltip("造成 {ability.Damage} 点伤害", abilities, {}, {"DamageAmount": 20}) == "造成 20 点伤害"
