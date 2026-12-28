import copy
from contextlib import closing
import importlib.util
import json
import sqlite3
import sys
import types
from pathlib import Path

import pytest
from flask import Flask

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins/bazaar_plugin"
for name, directory in (("plugins", ROOT / "plugins"), ("plugins.bazaar_plugin", PLUGIN)):
    package = types.ModuleType(name)
    package.__path__ = [str(directory)]
    sys.modules.setdefault(name, package)


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


preview = load("plugins.bazaar_plugin.card_preview", PLUGIN / "card_preview.py")
api = load("preview_api_under_test", ROOT / "web_runs/card_preview_api.py")
CARD_ID = "03842226-6605-466f-9ea3-a8a2dbea67e1"


@pytest.fixture
def card():
    return {"Id": CARD_ID, "Type": "Item", "StartingTier": "Silver", "Size": "Medium", "Version": "fixture-v1",
            "Localization": {"Title": {"Key": "title", "Text": "Example"}, "Tooltips": [
                {"TooltipType": "Active", "Content": {"Key": "damage", "Text": "Deal {ability.0} Damage"}},
                {"TooltipType": "Passive", "TooltipCondition": "Heated", "Content": {"Text": "Only while heated"}},
                {"TooltipType": "Passive", "Content": {"Text": "Gold unlock"}}]},
            "Tiers": {"Silver": {"Attributes": {"DamageAmount": 10, "CooldownMax": 2500}, "TooltipIds": [0, 1], "AuraIds": []},
                      "Gold": {"Attributes": {"DamageAmount": 20}, "TooltipIds": [0, 1, 2], "AuraIds": []}},
            "Abilities": {"0": {"Action": {"$type": "TActionPlayerDamage"}}},
            "Enchantments": {"Fiery": {"Auras": {"e": {"Action": {"$type": "TAuraActionCardModifyAttribute",
                "Target": {"$type": "TTargetCardSelf"}, "AttributeType": "DamageAmount", "Operation": "Multiply",
                "Value": {"$type": "TFixedValue", "Value": 2}}}}, "Localization": {"Tooltips": [
                    {"TooltipType": "Passive", "Content": {"Text": "Double damage"}}]}}}}


def render(card, quality="", enchantment="", language="zh-CN"):
    localized = {"title": "示例卡牌", "damage": "造成 {ability.0} 伤害"}
    return preview.build_preview(card, quality, enchantment, language,
                                 lambda c, lang: localized.get(c.get("Key"), c.get("Text", "")) if lang == "zh-CN" else c.get("Text", ""), {}, "test")


@pytest.mark.parametrize('kind', ['Item', 'Skill'])
def test_hidden_tags_preserve_direct_and_reference_and_selected_enchant_only(card, kind):
    card['Type'] = kind
    card['Tags'] = ['Tool']
    card['HiddenTags'] = ['Shield', 'ShieldReference', 'Shield', 'UnrecognizedNativeTag']
    card['Enchantments']['Fiery']['HiddenTags'] = ['Burn', 'ShieldReference']
    original = copy.deepcopy(card)
    result = render(card)
    assert result['hiddenTags'] == ['护盾', '护盾相关', 'UnrecognizedNativeTag']
    assert result['tags'] == ['Tool']
    assert render(card, enchantment='Fiery')['hiddenTags'] == ['护盾', '护盾相关', 'UnrecognizedNativeTag', '灼烧']
    assert render(card, language='en-US')['hiddenTags'] == ['Shield', 'Shield Related', 'UnrecognizedNativeTag']
    assert card == original


def test_hidden_tag_translation_prefers_official_full_then_base_label():
    official = {'Regen': '生命再生', 'ShieldReference': '官方关联词'}
    assert preview.game.localize_card_tag('RegenReference', official.get) == '生命再生相关'
    assert preview.game.localize_card_tag('ShieldReference', official.get) == '官方关联词'


@pytest.mark.parametrize("separator", [r"\n\n", r"\r\n\r\n", "\n\n", "<br><br>", "<BR /><br/>"])
def test_multiline_card_effects_normalize_game_line_breaks(card, separator):
    card["Localization"]["Tooltips"] = [{"TooltipType": "Active", "Content": {
        "Text": separator.join(["造成{ability.0}伤害", "获得10护盾", "获得10治疗", "造成2灼烧"])}}]
    card["Tiers"]["Silver"]["TooltipIds"] = [0]
    text = render(card)["effects"][0]["text"]
    assert text == "造成10伤害\n\n获得10护盾\n\n获得10治疗\n\n造成2灼烧"
    assert r"\n" not in text and "<br" not in text.lower()


@pytest.mark.parametrize("source", ["ability", "aura"])
@pytest.mark.parametrize("strict_static", [False, True])
@pytest.mark.parametrize("template, expected", [
    ("此物品+{value}%暴击率", "此物品+25%暴击率"),
    ("获得{value}% 暴击率", "获得25% 暴击率"),
    ("获得{value}％暴击率", "获得25％暴击率"),
    ("This has +{value}% Crit Chance", "This has +25% Crit Chance"),
    ("获得{value}暴击率", "获得25暴击率"),
    ("获得{value}", "获得25暴击率"),
    ('获得{value}<color=#fff>%暴击率</color>', '获得25<color=#fff>%暴击率</color>'),
    ('获得{value}<color=#fff>暴击率</color>', '获得25<color=#fff>暴击率</color>'),
])
def test_explicit_percentage_and_unit_do_not_duplicate_crit(source, strict_static, template, expected):
    definitions = {"0": {"Action": {"$type": "TActionCardModifyAttribute", "AttributeType": "CritChance",
                                      "Value": {"$type": "TFixedValue", "Value": 25}}}}
    text = preview.game.render_tooltip(template.replace("{value}", "{" + source + ".0}"),
                                       definitions if source == "ability" else {},
                                       definitions if source == "aura" else {}, {}, strict_static=strict_static)
    assert text == expected


@pytest.mark.parametrize('source', ['ability', 'aura'])
@pytest.mark.parametrize('strict_static', [False, True])
@pytest.mark.parametrize('unit', ['多重释放', '多重施放', '多重施法'])
def test_official_multicast_wording_is_not_given_a_duplicate_unit(source, strict_static, unit):
    definitions = {'0': {'Action': {'$type': 'TAuraActionCardModifyAttribute', 'AttributeType': 'Multicast',
                                    'Value': {'$type': 'TFixedValue', 'Value': 1}}}}
    text = preview.game.render_tooltip('此物品+{'+source+'.0}'+unit,
                                      definitions if source == 'ability' else {},
                                      definitions if source == 'aura' else {}, {}, strict_static=strict_static)
    assert text == '此物品+1'+unit


def test_percentage_damage_and_enchantment_crit_are_not_given_extra_units(card):
    card["Abilities"]["0"]["Action"] = {"$type": "TActionCardModifyAttribute", "AttributeType": "DamageAmount",
                                          "Value": {"$type": "TFixedValue", "Value": 50}}
    card["Localization"]["Tooltips"] = [{"Content": {"Text": "己方高温物品+{ability.0}%伤害"}}]
    card["Tiers"]["Silver"]["TooltipIds"] = [0]
    card["Enchantments"]["Deadly"] = {"Auras": {"crit": {"Action": {
        "$type": "TAuraActionCardModifyAttribute", "AttributeType": "CritChance",
        "Value": {"$type": "TFixedValue", "Value": 50}}}},
        "Localization": {"Tooltips": [{"Content": {"Text": "此物品+{aura.crit}%暴击率"}}]}}
    effects = render(card, enchantment="Deadly")["effects"]
    assert [effect["text"] for effect in effects] == ["己方高温物品+50%伤害", "此物品+50%暴击率"]


def test_only_real_qualities_and_localized_templates_are_used(card):
    result = render(card)
    assert result["quality"] == "Silver"
    assert [q["value"] for q in result["availableQualities"]] == ["Silver", "Gold"]
    assert result["effects"][0]["text"] == "造成 10 伤害"
    assert result["name"] == "示例卡牌"
    assert result["attributes"][0]["value"] == "2.5秒"
    assert len(result["effects"]) == 2
    assert result["effects"][1]["condition"] == "灼热时"
    assert len(render(card, "Gold")["effects"]) == 3
    assert render(card, language="en-US")["name"] == "Example"
    with pytest.raises(ValueError):
        render(card, "Bronze")


def test_enchantment_modifies_selected_quality_without_mutating_template(card):
    original = copy.deepcopy(card)
    assert render(card, "Gold", "Fiery")["effects"][0]["text"] == "造成 40 伤害"
    result = render(card, "Silver", "Fiery")
    assert result["effects"][0]["text"] == "造成 20 伤害"
    assert result["effects"][-1]["source"] == "enchantment"
    assert card == original
    with pytest.raises(ValueError):
        render(card, enchantment="Missing")


def test_runtime_values_and_coalesce_are_unknown_not_zero(card):
    card["Abilities"]["0"]["Action"] = {"$type": "TActionCardModifyAttribute", "AttributeType": "DamageAmount",
        "Value": {"$type": "TReferenceValuePlayerAttribute", "AttributeType": "Gold", "DefaultValue": 0}}
    card["Localization"]["Tooltips"][0]["Content"] = {"Text": "Deal {ability.0 ?? DamageAmount} Damage"}
    result = render(card)
    assert "〔动态数值〕" in result["effects"][0]["text"]
    assert "10" not in result["effects"][0]["text"]
    assert result["hasDynamicValues"] is True


@pytest.mark.parametrize("context", [{"Prerequisites": [{"$type": "TPrerequisitePlayerAttribute"}]}, {"WorksIn": "CombatOnly"}])
def test_contextual_self_auras_do_not_leave_a_false_base_value(card, context):
    aura = card["Enchantments"]["Fiery"]["Auras"]["e"]
    aura.update(context)
    result = render(card, "Gold", "Fiery")
    assert result["effects"][0]["text"] == "造成 〔动态数值〕 伤害"
    assert not any(a["key"] == "DamageAmount" for a in result["attributes"])


def test_per_card_duration_is_static_but_the_total_depends_on_the_board(card):
    card["Tiers"]["Silver"]["AuraIds"] = ["a"]
    card["Auras"] = {"a": {"Action": {
        "$type": "TAuraActionCardModifyAttribute", "AttributeType": "FlatCooldownReduction",
        "Operation": "Add", "Target": {"$type": "TTargetCardSelf"},
        "Value": {"$type": "TReferenceValueCardCount", "Modifier": {
            "ModifyMode": "Multiply", "Value": {"$type": "TFixedValue", "Value": 1000}}}}}}
    card["Localization"]["Tooltips"] = [
        {"Content": {"Text": "每件缩短{aura.a.mod}秒"}}, {"Content": {"Text": "合计{aura.a}秒"}}]
    per_card, total = render(card)["effects"]
    assert per_card["text"] == "每件缩短1秒" and not per_card["dynamic"]
    assert total["dynamic"]


def test_conditional_double_charge_keeps_the_base_duration_and_condition(card):
    tier = card["Tiers"]["Silver"]
    tier["Attributes"]["ChargeAmount"] = 2000
    tier["AuraIds"] = ["a"]
    card["Abilities"]["0"]["Action"]["$type"] = "TActionCardCharge"
    card["Auras"] = {"a": {"Prerequisites": [{"$type": "TPrerequisitePlayerIsEnraged"}], "Action": {
        "$type": "TAuraActionCardModifyAttribute", "AttributeType": "ChargeAmount",
        "Operation": "Multiply", "Target": {"$type": "TTargetCardSelf"},
        "Value": {"$type": "TFixedValue", "Value": 2}}}}
    card["Localization"]["Tooltips"] = [
        {"Content": {"Text": "充能{ability.0}秒"}}, {"Content": {"Text": "Double Charge while enraged."}}]
    assert [e["text"] for e in render(card)["effects"]] == ["充能2秒", "Double Charge while enraged."]
    tier["TooltipIds"] = [0]
    assert render(card)["effects"][0]["dynamic"]


def test_reload_is_ammo_not_time_while_cooldown_is_seconds(card):
    card["Tiers"]["Silver"]["Attributes"]["ReloadAmount"] = 1
    card["Abilities"]["0"]["Action"] = {"$type": "TActionCardReload"}
    card["Localization"]["Tooltips"][0]["Content"] = {"Text": "Reload {ability.0} Ammo"}
    result = render(card)
    assert result["effects"][0]["text"] == "Reload 1 Ammo"
    assert result["attributes"][0]["value"] == "2.5秒"


def test_dependent_auras_use_final_dependency_without_repeat_multiplication():
    auras = {"burn": {"Action": {"$type": "TAuraActionCardModifyAttribute", "Target": {"$type": "TTargetCardSelf"},
        "AttributeType": "BurnApplyAmount", "Operation": "Add", "Value": {"$type": "TReferenceValueCardAttribute",
            "AttributeType": "DamageAmount", "Target": {"$type": "TTargetCardSelf"}}}},
        "damage": {"Action": {"$type": "TAuraActionCardModifyAttribute", "Target": {"$type": "TTargetCardSelf"},
            "AttributeType": "DamageAmount", "Operation": "Multiply", "Value": {"$type": "TFixedValue", "Value": 2}}}}
    attrs, unknown = preview._apply_self_auras({"DamageAmount": 10}, auras)
    assert attrs == {"DamageAmount": 20, "BurnApplyAmount": 20}
    assert unknown == []


def test_skill_is_supported_and_markup_is_text(card):
    card["Type"] = "Skill"
    card["Enchantments"] = {}
    card["Localization"]["Title"] = {"Text": "<color=red>Title</color>"}
    result = render(card)
    assert result["name"] == "Title"
    assert result["availableEnchantments"] == []


def test_quest_goals_and_quality_specific_rewards_are_included(card):
    card["Quests"] = [{"Entries": [{"Localization": {"Tooltips": [{"Content": {"Text": "Visit a Gold Encounter"}}]},
        "Reward": {"Tiers": {"Silver": {"Attributes": {"DamageAmount": 30}}, "Gold": {"Attributes": {"DamageAmount": 50}}},
                   "Localization": {"Tooltips": [{"Content": {"Text": "Deal {ability.0} Damage"}}]}}}]}]
    quest = [e for e in render(card, "Gold")["effects"] if e["source"] == "quest"]
    assert len(quest) == 2
    assert quest[0]["text"] == "Visit a Gold Encounter"
    assert quest[0]["condition"] == "任务 1 目标"
    assert quest[1]["text"] == "Deal 50 Damage"
    assert quest[1]["condition"] == "任务 1 奖励"
    assert [effect["quest"]["role"] for effect in quest] == ["goal", "reward"]


def test_dog_quest_cooldown_uses_its_own_aura_and_preserves_multicast(card):
    card["Id"] = "6965d291-610d-46b7-a10d-83578b0e1981"
    def entry(index, attribute, value, text):
        action = {"$type": "TAuraActionCardModifyAttribute", "AttributeType": attribute,
                  "Operation": "Add", "Value": {"$type": "TFixedValue", "Value": value}}
        return {"AttributeType": f"Quest_{index}", "Target": index*12,
                "Reward": {"Auras": {f"q{index}": {"Action": action}},
                           "Localization": {"Tooltips": [{"Content": {"Text": text}}]}}}
    card["Quests"] = [
        {"Entries": [entry(2, "FlatCooldownReduction", 2000, "此物品的冷却时间缩短{aura.q3}秒")]},
        {"Entries": [entry(3, "Multicast", 1, "此物品+{aura.q3}多重释放")]},
    ]
    original = copy.deepcopy(card)
    rewards = [e for e in render(card)["effects"] if e.get("quest", {}).get("role") == "reward"]
    assert [e["text"] for e in rewards] == ["此物品的冷却时间缩短2秒", "此物品+1多重释放"]
    assert card == original


@pytest.fixture
def repository(tmp_path, card):
    db = tmp_path / "GameData.db"
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE cards (Id TEXT PRIMARY KEY, Data TEXT)")
        conn.execute("INSERT INTO cards VALUES (?, ?)", (CARD_ID, json.dumps(card)))
        conn.commit()
    translations = tmp_path / "zh-CN.json"
    translations.write_text(json.dumps({"title": "中文名", "damage": "造成 {ability.0} 伤害"}), encoding="utf-8")
    return preview.CardPreviewRepository(db, translations, tmp_path / "missing-images.json")


def test_read_only_lookup_and_translation_change_invalidate_cache(repository):
    first = repository.get(CARD_ID)
    assert first["name"] == "中文名"
    repository.translations.write_text(json.dumps({"title": "更新后的中文名"}), encoding="utf-8")
    second = repository.get(CARD_ID)
    assert second["name"] == "更新后的中文名"
    assert first["version"] != second["version"]
    assert sorted(p.name for p in repository.database.parent.glob("*.db*")) == ["GameData.db"]


def test_database_change_invalidates_cache(repository, card):
    first = repository.get(CARD_ID)
    card["Tiers"]["Silver"]["Attributes"]["DamageAmount"] = 123
    with closing(sqlite3.connect(repository.database)) as conn:
        conn.execute("UPDATE cards SET Data=?", (json.dumps(card),))
        conn.commit()
    assert repository.get(CARD_ID)["effects"][0]["text"] == "造成 123 伤害"
    assert repository.get(CARD_ID)["version"] != first["version"]


def test_http_boundary_validates_variants_and_supports_etag(repository):
    app = Flask(__name__)
    app.register_blueprint(api.create_card_preview_blueprint(repository))
    client = app.test_client()
    url = "/api/card-preview/" + CARD_ID
    response = client.get(url)
    assert response.status_code == 200
    assert client.get(url, headers={"If-None-Match": response.headers["ETag"]}).status_code == 304
    assert client.get(url + "?quality=Bronze").status_code == 400
    assert client.get(url + "?enchantment=Fake").status_code == 400
    assert client.get(url + "?lang=unknown").status_code == 400
    assert client.get("/api/card-preview/not-a-card").status_code == 400
    assert client.get("/api/card-preview/00000000-0000-0000-0000-000000000000").status_code == 404
    repository.database.unlink()
    unavailable = client.get(url)
    assert unavailable.status_code == 503
    assert str(repository.database) not in unavailable.get_data(as_text=True)
