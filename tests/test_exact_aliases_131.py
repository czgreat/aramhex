"""1.3.1：整词别名（温血 → 渴血、注廣 → 注魔）只在中文模式兜底；「罪恶快感」一对模糊命中没感叹号时不猜。
中文模式同时认国服、台服、马来西亚服（繁中译名转的简体）的名字；外服各用自己的名字，不受影响。"""
from types import SimpleNamespace

import pytest

from lolhex import cloud, i18n
from lolhex.data.store import DataStore
from lolhex.engine import augment_matcher


def _m(tmp_path, lang="zh_CN"):
    return augment_matcher(DataStore(tmp_path), SimpleNamespace(game_lang=lang, match_threshold=72.0))


def test_exact_aliases_only_rescue_unread_names(tmp_path, no_network):
    m = _m(tmp_path)
    assert m.match("温血") == ("1138", 100.0) and m.match("注廣") == ("2016", 100.0)
    assert m.match("渴血")[0] == "1138" and m.match("注魔")[0] == "2016"  # 正式名照旧
    assert m.exact("温血") is None  # 不算名字一字不差（颜色核对不放行）


def test_exact_aliases_never_reach_foreign_modes(tmp_path, no_network):
    for lang in ("en_US", "ja_JP"):
        m = _m(tmp_path, lang)
        assert m.match("温血")[0] is None and m.match("注廣")[0] is None and not m._folded


def test_cloud_aliases_for_the_same_id_turn_the_bundled_one_off(tmp_path, no_network, monkeypatch):
    monkeypatch.setattr(cloud, "get", lambda: cloud._merge({"augments": {"aliases": {"1138": []}}}))
    m = _m(tmp_path)
    assert m.match("温血")[0] is None and m.match("注廣")[0] == "2016"


def test_alias_that_is_part_of_a_name_is_ignored():
    from lolhex.vision.matcher import NameMatcher
    m = NameMatcher({"1": "连锁反应", "2": "喂呜喂呜"}, trad={}, exact_aliases={"1": ["连锁"], "2": ["喂呜喂呜"], "9": ["幽灵"]})
    assert m._folded == {}


def test_two_ids_claiming_one_alias_get_neither():
    from lolhex.vision.matcher import NameMatcher
    m = NameMatcher({"1": "连锁反应", "2": "喂呜喂呜"}, trad={}, exact_aliases={"1": ["怪读法"], "2": ["怪读法"]})
    assert m.match("怪读法")[0] is None


@pytest.mark.parametrize("text, want", [
    ("罪恶快感", "1322"), ("罪恶快感！", "3004"), ("罪恶快感!", "3004"), ("罪恶快惑！", "3004"), ("恶快感！", "3004"),
    ("罪恶快惑", None), ("恶快感", None), ("罪恶快感+", None), ("罪恶快感1", None),
    # 台服、马来西亚服两张名字不同，照常认
    ("狂躁！", "1322"), ("大鬧一場", "3004"), ("大闹一场", "3004"),
])
def test_guilty_pleasure_pair_in_chinese_mode(tmp_path, no_network, text, want):
    assert _m(tmp_path).match(text)[0] == want


def test_english_pair_is_not_a_bang_pair(tmp_path, no_network):
    m = _m(tmp_path, "en_US")
    assert not m._bang_pair
    assert m.match("Get Excited!")[0] == "1322" and m.match("Get Jinxed")[0] == "3004"
    assert m.match("Get Excitd")[0] == "1322"  # 外服没有同名的一对，模糊照常认


def test_only_the_chinese_guilty_pleasure_names_collide():
    """名字表里去掉标点后同名的只有国服这一对；出新的要回来看这条规则还够不够。"""
    from lolhex.vision.matcher import normalize
    t = i18n._table()["augments"]
    for lang in ("zh_CN", "zh_TW", "zh_MY", "en_US", "ja_JP"):
        seen: dict[str, set] = {}
        for aid, v in t.items():
            if v.get(lang):
                seen.setdefault(normalize(v[lang]), set()).add(aid)
        dup = {k: ids for k, ids in seen.items() if len(ids) > 1}
        assert dup == ({"罪恶快感": {"1322", "3004"}} if lang == "zh_CN" else {}), lang


def test_cloud_switch_restores_the_old_guess(tmp_path, no_network, monkeypatch):
    monkeypatch.setattr(cloud, "get", lambda: cloud._merge({"features": {"bang_strict": False}}))
    assert _m(tmp_path).match("罪恶快惑")[0] == "1322"
