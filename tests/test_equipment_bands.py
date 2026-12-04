"""1.1.7：选了前 5% 时核心三件、命运之武器首件装备用前 5% 的；前 5% 没有就用全体并标「全体」。"""

from lolhex import panel
from lolhex.data.public import Dataset
from lolhex.ui import buildview
from test_public import _add_file

ALL_CORE = [{"items": ["3118", "4645", "3089"], "ordered": True, "games": 45637, "wins": 23469,
             "win": 23469 / 45637, "pick": 0.07}]
HIGH_CORE = {"17": [
    {"items": ["3118", "6653", "3116"], "ordered": True, "games": 2444, "wins": 1286, "pick": 0.058},
    {"items": ["3118", "3118", "3116"], "ordered": True, "games": 5000, "wins": 2500, "pick": 0.1},  # 重复装备
    {"items": ["3118", "4645"], "ordered": True, "games": 5000, "wins": 2500, "pick": 0.1},          # 不是三件
    {"items": ["3118", {}, "3116"], "ordered": True, "games": 5000, "wins": 2500, "pick": 0.1},      # ID 不是字符串（1.1.9）
    {"items": ["3118", "4645", "3089"], "ordered": False, "games": 5000, "wins": 2500, "pick": 0.1}, # 无序
    {"items": ["3118", "4645", "3089"], "ordered": True, "games": 10, "wins": 11, "pick": 0.1},      # 胜场超局数
    {"items": ["3118", "4645", "6653"], "ordered": True, "games": 5854, "wins": 2936, "pick": 0.139}]}
DESTINY_ALL = {"17": {"3081": {"source": "stats", "total": 1000, "items": [
    {"item": "4645", "games": 300, "wins": 160}]}}}
DESTINY_HIGH = {"17": {"3081": {"source": "stats", "total": 100, "items": [
    {"item": "3135", "games": 40, "wins": 25}]}},
    "1": {"3081": {"source": "stats", "total": 50, "items": [], "note": "样本太少，暂无装备参考"}}}


def _with_files(store, files):
    for name, obj in files.items():
        _add_file(store.dataset.folder, name, obj)
    store.dataset = Dataset(store.dataset.folder, store.dataset.origin)


def _official_core(store, monkeypatch):
    real = store.hero

    def hero(hid, allow_network=True):
        data = real(hid, allow_network) or {}
        return {**data, "builds": {**(data.get("builds") or {}), "core": ALL_CORE}}
    monkeypatch.setattr(store, "hero", hero)


def test_core_builds_only_for_high_band_and_valid_rows(store):
    _with_files(store, {"core_builds.json": {"17": ALL_CORE}, "bands/high/core_builds.json": HIGH_CORE})
    assert store.core_builds("17") is None  # 没选分段：用官方资料包
    store.set_band("mid")
    assert store.core_builds("17") is None  # 中分没有单独的装备推荐
    store.set_band("high")
    rows = store.core_builds("17")
    assert [r["items"] for r in rows] == [["3118", "6653", "3116"], ["3118", "4645", "6653"]]  # 坏行跳过，顺序不变
    assert rows[0]["win"] == 1286 / 2444 and rows[0]["pick"] == 0.058 and rows[0]["ordered"] is True
    assert store.core_builds("1") is None  # 前 5% 没有这个英雄：退回全体
    store.set_band("top")  # 老设置里的 top 当 high
    assert store.core_builds("17")


def test_core_builds_without_band_file_falls_back(store):
    _with_files(store, {"core_builds.json": {"17": ALL_CORE}})  # 老数据：只有全体
    store.set_band("high")
    assert store.core_builds("17") is None


def test_panel_uses_high_core_and_labels_fallback(store, monkeypatch):
    _official_core(store, monkeypatch)
    _with_files(store, {"bands/high/core_builds.json": {"17": HIGH_CORE["17"][:1]}})
    d = panel.hero_panel(store, "17")
    assert [x["id"] for x in d["builds"]["core"][0]["items"]] == ["3118", "4645", "3089"]
    assert d["core_band"] is None  # 没选分段不标
    store.set_band("high")
    d = panel.hero_panel(store, "17")
    assert [x["id"] for x in d["builds"]["core"][0]["items"]] == ["3118", "6653", "3116"]
    assert d["core_band"] == "前 5%"
    assert "前 5%" in "".join(buildview.lines(d, None, True))
    _with_files(store, {"bands/high/core_builds.json": {"17": []}})  # 前 5% 留空：用全体，写「全体」
    d = panel.hero_panel(store, "17")
    assert [x["id"] for x in d["builds"]["core"][0]["items"]] == ["3118", "4645", "3089"]
    assert d["core_band"] == "全体"
    store.set_band("casual")
    assert panel.hero_panel(store, "17")["core_band"] == "全体"


def test_panel_without_any_core_has_no_label(store, monkeypatch):
    real = store.hero
    monkeypatch.setattr(store, "hero", lambda hid, allow_network=True: {
        **(real(hid, allow_network) or {}), "builds": {"core": []}})
    _with_files(store, {"bands/high/core_builds.json": {"17": []}})
    store.set_band("high")
    d = panel.hero_panel(store, "17")  # 佛耶戈这类全体也没有三件套的：不显示，也不标
    assert d["builds"]["core"] == [] and d["core_band"] is None
    assert not any("核心三件" in x for x in buildview.lines(d, None, True))


def test_destiny_items_use_high_band_then_all(store):
    _with_files(store, {"hero_augment_items.json": DESTINY_ALL, "bands/high/hero_augment_items.json": DESTINY_HIGH})
    hint = store.augment_items("17", "3081")
    assert [r["item"] for r in hint["items"]] == ["4645"] and "band_label" not in hint
    store.set_band("high")
    hint = store.augment_items("17", "3081")
    assert [r["item"] for r in hint["items"]] == ["3135"] and hint["band_label"] == "前 5%"
    assert store.augment_items("1", "3081") is None  # 前 5% 只有一句说明、全体也没有：不显示
    _with_files(store, {"hero_augment_items.json": {**DESTINY_ALL, "1": DESTINY_ALL["17"]}})
    hint = store.augment_items("1", "3081")
    assert [r["item"] for r in hint["items"]] == ["4645"] and hint["band_label"] == "全体"
    store.set_band("mid")
    assert store.augment_items("17", "3081")["band_label"] == "全体"


def test_destiny_hint_title_shows_band():
    from lolhex.ui.overlay import hint_title
    assert hint_title({"items": []}) == "首件传说装备"
    assert hint_title({"band_label": "前 5%"}) == "首件传说装备 · 前 5%"


# ---------- 1.3.1：三件套总是标明前 5% 还是全体；局数少的路线不显示 ----------

import pytest

from lolhex.data.official import core_release

RELEASE = {"default_band": "high", "all_fallback_heroes": ["6", "33"], "minimum_games": 1000,
           "external_source_heroes": {"234": {}}, "hero_overrides": {"517": {"population": "all"}, "1": {"population": "x"}}}


def _release(store, monkeypatch, raw=RELEASE):
    cr = core_release({"heroes": {"components": {"core_release": raw}}})
    monkeypatch.setattr(store, "core_release", lambda: cr)


def _core_rows(store, monkeypatch, rows):
    real = store.hero
    monkeypatch.setattr(store, "hero", lambda hid, allow_network=True: {
        **(real(hid, allow_network) or {}), "builds": {"core": rows}})


def test_core_release_parsing_ignores_bad_fields():
    cr = core_release({"heroes": {"components": {"core_release": RELEASE}}})
    assert cr["default_band"] == "high" and cr["all_heroes"] == {"6", "33"} and cr["minimum_games"] == 1000
    assert cr["overrides"] == {"517": "all"} and cr["external_heroes"] == {"234"}
    assert core_release({"heroes": {}}) == {}
    bad = core_release({"heroes": {"components": {"core_release": {"default_band": "top", "minimum_games": "9",
                                                                    "all_fallback_heroes": "6"}}}})
    assert "default_band" not in bad and "minimum_games" not in bad and bad["all_heroes"] == frozenset()


@pytest.mark.parametrize("hid, want", [("17", "high"), ("6", "all"), ("517", "all"), ("234", None), ("1", "high")])
def test_core_population_per_hero(store, monkeypatch, hid, want):
    _release(store, monkeypatch)
    assert store.core_population(hid) == want


@pytest.mark.parametrize("band", [None, "high", "mid", "casual"])
def test_core_label_shown_whatever_band_is_chosen(store, monkeypatch, band):
    _official_core(store, monkeypatch)
    _release(store, monkeypatch)
    if band:
        store.set_band(band)
    d = panel.hero_panel(store, "17")
    assert d["core_band"] == "前 5%"
    assert "前 5%" in "".join(buildview.lines(d, None, True))


def test_core_label_all_for_fallback_hero(store, monkeypatch):
    _official_core(store, monkeypatch)
    _release(store, monkeypatch, {**RELEASE, "all_fallback_heroes": ["17"]})
    assert panel.hero_panel(store, "17")["core_band"] == "全体"


def test_old_official_data_keeps_old_label(store, monkeypatch):
    _official_core(store, monkeypatch)
    _release(store, monkeypatch, None)
    assert panel.hero_panel(store, "17")["core_band"] is None
    store.set_band("high")
    assert panel.hero_panel(store, "17")["core_band"] == "全体"


def test_core_band_label_switch_off_keeps_old_label(store, monkeypatch):
    from lolhex import cloud
    monkeypatch.setattr(cloud, "get", lambda: cloud._merge({"features": {"core_band_label": False}}))
    _official_core(store, monkeypatch)
    _release(store, monkeypatch)
    assert panel.hero_panel(store, "17")["core_band"] is None


def _row(items, games):
    return {"items": items, "ordered": True, "games": games, "wins": games // 2, "win": .5, "pick": .05}


def test_low_sample_routes_are_hidden_not_labelled(store, monkeypatch):
    _release(store, monkeypatch)
    _core_rows(store, monkeypatch, [_row(["3118", "6653", "3116"], 1538), _row(["3118", "4645", "3089"], 778),
                                    _row(["3118", "4645", "6653"], 499)])
    d = panel.hero_panel(store, "17")
    assert [[x["id"] for x in c["items"]] for c in d["builds"]["core"]] == [["3118", "6653", "3116"]]
    text = "".join(buildview.lines(d, None, True))
    assert "样本" not in text and "778" not in text


def test_all_routes_low_sample_hides_section(store, monkeypatch):
    _release(store, monkeypatch)
    _core_rows(store, monkeypatch, [_row(["3118", "4645", "3089"], 778)])
    d = panel.hero_panel(store, "17")
    assert d["builds"]["core"] == [] and d["core_band"] is None
    assert not any("核心三件" in x for x in buildview.lines(d, None, True))


def test_min_games_defaults_to_1000_without_release(store, monkeypatch):
    _release(store, monkeypatch, None)
    _core_rows(store, monkeypatch, [_row(["3118", "4645", "3089"], 999), _row(["3118", "6653", "3116"], 1000)])
    assert len(panel.hero_panel(store, "17")["builds"]["core"]) == 1


def test_core_min_games_switch_off_shows_everything(store, monkeypatch):
    from lolhex import cloud
    monkeypatch.setattr(cloud, "get", lambda: cloud._merge({"features": {"core_min_games": False}}))
    _core_rows(store, monkeypatch, [_row(["3118", "4645", "3089"], 778)])
    assert len(panel.hero_panel(store, "17")["builds"]["core"]) == 1


def test_high_routes_all_below_min_games_fall_back_to_all(store, monkeypatch):
    # 复核 #2：前 5% 的路线局数都不够时，退回全体并标「全体」，不能整栏消失
    _official_core(store, monkeypatch)
    _release(store, monkeypatch, None)
    _with_files(store, {"bands/high/core_builds.json": {"17": [
        {"items": ["3118", "6653", "3116"], "ordered": True, "games": 400, "wins": 200, "pick": 0.05}]}})
    store.set_band("high")
    d = panel.hero_panel(store, "17")
    assert [x["id"] for x in d["builds"]["core"][0]["items"]] == ["3118", "4645", "3089"]
    assert d["core_band"] == "全体"
