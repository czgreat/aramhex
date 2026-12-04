"""属性碎片界面：标题条读到「…碎片」不算半截名字，也不兜底整块扫描（1.3.1）。"""
from pathlib import Path

import pytest

from lolhex import cloud
import lolhex.vision.detector as module
from lolhex.vision.detector import _non_offer_title
from test_strip_read import _detector


@pytest.fixture(autouse=True)
def _all_columns(monkeypatch):
    """这些用例的识别替身按调用顺序给结果，空闲时又按“每列都读”数次数：关掉 1.3.1 的空闲先读一列。
    先读一列另有用例（test_perf_batch_131.py）。"""
    from lolhex import cloud
    monkeypatch.setattr(cloud, "get", lambda: cloud._merge({"features": {"strip_probe": False}}))

SHARDS = ["韧性碎片", "法术穿透碎片", "生命值与体型碎片"]


@pytest.mark.parametrize("text, want", [
    ("韧性碎片", True), ("生命和體型碎片", True), (" 跑速 碎片 ", True),
    ("Tenacity Shard", True), ("TENACITYSHARD", True), ("Two Random Shards", True), ("Care Package", True),
    ("行動妨害耐性のかけら", True), ("ランダムのかけらx2", True), ("仕送り", True), ("关爱包裹", True),
    ("碎片", False), ("Shard", True), ("连锁反应", False), ("Titan's Resolve", False), ("巨人の誓い", False),
    ("Shard of the Monolith", False), ("", False), (None, False)])
def test_non_offer_title(text, want):
    assert _non_offer_title(text) is want


def _again(det):
    det._last_fp, det._cells = None, [None] * len(det._cells)


def test_shard_screen_is_not_a_layout_mismatch(monkeypatch, caplog):
    det, _, rect, strip = _detector(monkeypatch, SHARDS * 3, [None] * 3)
    with caplog.at_level("INFO"):
        for _ in range(3):
            _again(det)
            assert det.check_strip(strip, rect) is None
    assert not det.layout_suspect and det._garbled_reads == 0
    assert det.non_offer_screen and det.cost["non_offer"] == 3
    assert caplog.text.count("属性碎片界面") == 1


def test_shard_hold_expires_and_real_offer_clears_it(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    det, ocr, rect, strip = _detector(monkeypatch, SHARDS + ["连锁反应", "喂呜喂呜", "咏叹奏鸣"], [None] * 3)
    det.check_strip(strip, rect)
    assert det.non_offer_screen
    clock[0] += module.NON_OFFER_HOLD_S + 0.1
    assert not det.non_offer_screen
    det._non_offer_until = clock[0] + 1
    _again(det)
    assert det.check_strip(strip, rect).slots == ["2078", "1005", "1420"]
    assert not det.non_offer_screen


def test_unchanged_shard_screen_keeps_the_hold(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    det, ocr, rect, strip = _detector(monkeypatch, SHARDS, [None] * 3)
    det.check_strip(strip, rect)
    for _ in range(4):  # 画面不动：用缓存，每次续上
        clock[0] += module.NON_OFFER_HOLD_S - 1
        det.check_strip(strip, rect)
        assert det.non_offer_screen
    assert ocr.calls == 3


def test_one_shard_column_is_still_garbled(monkeypatch):
    det, _, rect, strip = _detector(monkeypatch, ["韧性碎片", "鼓声暴", "倒倒黄"] * 2, [None] * 3)
    for _ in range(2):
        _again(det)
        det.check_strip(strip, rect)
    assert det.layout_suspect and not det.non_offer_screen


def test_cloud_switch_turns_shard_skip_off(monkeypatch):
    monkeypatch.setattr(cloud, "get", lambda: cloud._merge({"features": {"shard_skip": False}}))
    det, _, rect, strip = _detector(monkeypatch, SHARDS * 2, [None] * 3)
    for _ in range(2):
        _again(det)
        det.check_strip(strip, rect)
    assert det.layout_suspect and not det.non_offer_screen


def test_clear_tracking_drops_the_hold(monkeypatch):
    det, _, rect, strip = _detector(monkeypatch, SHARDS, [None] * 3)
    det.check_strip(strip, rect)
    det.clear_tracking()
    assert not det.non_offer_screen


def test_engine_skips_fallback_full_scans_on_the_shard_screen(monkeypatch):
    """碎片界面持续期间不做兜底整块扫描；离开后照常每 5 秒兜底。"""
    from types import SimpleNamespace
    from test_four_choice_engine import _loop
    full = []
    det = SimpleNamespace(ensure_calibration=lambda *a: None, calibrated_for=lambda *a: True,
                          confirmed_for=lambda *a: True, non_offer_screen=False)

    def scan(now, is_full, reason):
        det.non_offer_screen = 2 <= now < 30  # 第 2～30 秒是碎片界面
        if is_full:
            full.append((round(now, 1), reason))
        return None
    _loop(monkeypatch, scan, until=45, det=det)
    assert not [t for t, r in full if 3 <= t < 30]
    assert [t for t, r in full if r == "fallback" and t >= 30]


LANGS = ("zh_CN", "zh_TW", "zh_MY", "en_US", "ja_JP")


def test_every_language_has_shard_names():
    from lolhex import i18n
    shards = i18n._table()["shards"]
    assert set(LANGS) <= set(shards)
    for lang in LANGS:
        assert len(shards[lang]) >= 10, lang


def test_all_shard_names_are_recognized():
    from lolhex import i18n
    missed = [n for names in i18n._table()["shards"].values() for n in names if not _non_offer_title(n)]
    assert not missed


def test_no_augment_name_looks_like_a_shard():
    """哪种语言的海克斯名（含腾讯的名字）都不能被当成碎片，读错一两头也不能，否则那张卡认不出时会少兜底一次。"""
    import json
    from lolhex import i18n
    names = {n for v in i18n._table()["augments"].values() for n in v.values()}
    bundled = Path(module.__file__).resolve().parents[1] / "data" / "static_bundled.json"
    names |= {a["name"] for a in json.loads(bundled.read_text(encoding="utf-8"))["augments"].values()}
    hits = [(n, v) for n in names
            for v in {n, n[1:], n[:-1], n[2:], n[:-2], n[1:-1], "1" + n, n + "1"} if _non_offer_title(v)]
    assert len(names) > 1000 and not hits


# 本机 OCR 读合成的碎片画面（720p/1080p/1440p）实际读出来的写法
OCR_READS = ["Heal & Shield Power Sharo", "Magic Penetration Shald", "Ability Power SPhard",
             "けら所持者向けバリューか", "リティカルダメージのかけ", "回復＆シールド効果のか", "ナら所持者向けバリューが",
             "オムニヴァンプのかけ6", "オキルヘイストのかけ6", "カ回復＆シールド効果のかい", "1关爱包裹", "1物資箱"]


@pytest.mark.parametrize("text", OCR_READS)
def test_misread_shard_names_are_recognized(text):
    assert _non_offer_title(text)


@pytest.mark.parametrize("text", OCR_READS)
def test_shard_near_off_only_takes_exact_names(text, monkeypatch):
    monkeypatch.setattr(cloud, "get", lambda: cloud._merge({"features": {"strip_probe": False, "shard_near": False}}))
    assert not _non_offer_title(text)


@pytest.mark.parametrize("text", ["Ability", "Shark Bait", "倒倒黄", "鼓声暴", "Infernal Soul", "Shard of the Monolith"])
def test_short_or_unlike_reads_are_not_shards(text):
    assert not _non_offer_title(text)


def test_spliced_half_names_rarely_look_like_shards():
    """定位和张数对不上时读到两张卡各半截拼起来的字：要两列都被当成碎片才会少兜底，单列误认要很少。"""
    import random
    from lolhex import i18n
    rng, hits, total = random.Random(1), 0, 0
    for lang in LANGS:
        names = [v[lang] for v in i18n._table()["augments"].values() if v.get(lang)]
        for _ in range(1000):
            a, b = rng.sample(names, 2)
            hits += _non_offer_title(a[len(a) // 2:] + b[:len(b) // 2])
            total += 1
    assert hits / total < 0.002


@pytest.mark.parametrize("shards", [
    ["Tenacity Shard", "Magic Penetration Shard", "Health and Size Shard"],
    ["行動妨害耐性のかけら", "魔法防御貫通のかけら", "体力とサイズのかけら"]])
def test_foreign_shard_screen_is_not_a_layout_mismatch(monkeypatch, shards):
    det, _, rect, strip = _detector(monkeypatch, shards * 3, [None] * 3)
    for _ in range(3):
        _again(det)
        assert det.check_strip(strip, rect) is None
    assert not det.layout_suspect and det._garbled_reads == 0
    assert det.non_offer_screen and det.cost["non_offer"] == 3


synth = pytest.importorskip("synth")


@pytest.mark.skipif(not synth.fonts_available(), reason="没有中文字体")
@pytest.mark.parametrize("lang", LANGS)
def test_real_ocr_reads_every_shard_name_as_shard(lang, tmp_path, monkeypatch):
    """用真的 OCR 读合成的碎片画面：每种语言的每个碎片名读出来都要认成碎片（游戏里的字体不同，这里只保证认错几个字也能过）。"""
    from lolhex import i18n
    from lolhex.vision.detector import AugmentDetector
    from lolhex.vision.matcher import NameMatcher
    from lolhex.vision.window import Rect
    from test_four_choice import NAMES
    size = (1280, 720)
    det = AugmentDetector(NameMatcher(NAMES), calib_path=tmp_path / "c.json")
    assert det.scan_full(synth.render_offer(["炽燃利息", "虚幻武器", "泰坦的坚决"], size))
    det.clear_tracking()
    win = Rect(0, 0, *size)
    sr = det.strip_rect(win)
    names = i18n._table()["shards"][lang]
    missed = []
    for i in range(0, len(names), 3):
        group = (names[i:i + 3] + names[:3])[:3]
        _again(det)
        frame = synth.render_offer(group, size, seed=i, desc="")
        det.check_strip(frame[sr.top:sr.bottom, sr.left:sr.right], win)
        missed += [(want, c and c["text"]) for want, c in zip(group, det._cells)
                   if not (c and _non_offer_title(c["text"]))]
    assert not missed
