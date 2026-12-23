"""中文短标题重读、换牌日志、空闲保护和慢整扫调度。"""

import logging
from types import SimpleNamespace

import numpy as np
import pytest

from lolhex import cloud, cloudsettings
from lolhex.config import Settings
from lolhex.engine import Engine, _slot_log, _unread
from lolhex.vision import cardframe, detector, title_probe
from lolhex.vision.detector import AugmentDetector, Calibration, Offer
from lolhex.vision.matcher import NameMatcher
from lolhex.vision.window import Rect
from test_exact_aliases_131 import _m
from test_vision_118 import _loop_with_cost


@pytest.fixture(autouse=True)
def local_config(monkeypatch, no_network):
    cfg = cloud._merge({})
    monkeypatch.setattr(cloud, "get", lambda: cfg)
    return cfg


def _setup(matcher, reads, n=3, colors=None):
    calls = []
    stream = iter(reads)

    def recognize(image):
        calls.append(image.shape)
        value = next(stream)
        return value if isinstance(value, tuple) else (value, .99)

    det = AugmentDetector(matcher, ocr=SimpleNamespace(recognize=recognize), rarities=colors)
    det.calibration = Calibration.default(1920, 1080, n)
    det.calibration.guess = False
    win = Rect(-1920, 45, 1920, 1080)
    r = det.strip_rect(win)
    return det, win, np.full((r.height, r.width, 3), 20, np.uint8), calls


@pytest.mark.parametrize("fragment, target", [
    ("血", "渴血"), ("漫血", "渴血"), ("金", "夺金"), ("大", "大力"), ("大カ", "大力"),
    ("易", "易损"), ("易报", "易损"), ("反", "反冲"), ("冰寨", "冰寒"), ("冰赛", "冰寒"), ("光里卡", "尤里卡"),
])
@pytest.mark.parametrize("n", [3, 4])
def test_retry_needs_a_second_crop_with_the_whole_title(tmp_path, fragment, target, n):
    m = _m(tmp_path)
    assert m.match(fragment)[0] is None and m.exact(fragment) is None
    row = ["炽燃利息", fragment, "虚幻武器", "连锁反应"][:n]
    det, win, strip, calls = _setup(m, row + [target], n)
    offer = det.check_strip(strip, win)
    assert offer.slots[1] == m.exact(target) and offer.texts[1] == target
    assert offer.observation == 1 and not any(offer.pending_columns)
    assert len(calls) == n + 1 and calls[-1][1] < calls[1][1]
    assert det.cost["title_recovered"] == 1
    assert det.check_strip(strip, win).source == "cache" and len(calls) == n + 1


@pytest.mark.parametrize("other", ["血", "吸血", "漫血", "夺金", "渴血碎片", ("渴血", .6)])
def test_retry_never_guesses_when_crop_is_inconclusive(tmp_path, other):
    det, win, strip, calls = _setup(_m(tmp_path), ["炽燃利息", "血", "虚幻武器", other])
    offer = det.check_strip(strip, win)
    assert len(calls) == 4 and offer.slots[1] is None and offer.texts[1] == "血"
    assert det.cost.get("title_recovered", 0) == 0


@pytest.mark.parametrize("a,b", [
    ("炽燃利息", "炽燃利息"), ("炽燃利息", "渴血"), ("韧性碎片", "法术穿透碎片"),
    ("多兰之刃", "长剑"), ("炽燃利息", "战士碎片"),
    (("炽燃利息", .4), "虚幻武器"),
])
def test_no_duplicate_or_weak_context_retry(tmp_path, a, b):
    det, win, strip, calls = _setup(_m(tmp_path), [a, "血", b])
    det.check_strip(strip, win)
    assert len(calls) == 3 and not det.cost.get("title_retry")


@pytest.mark.parametrize("lang", ["en_US", "ja_JP"])
def test_foreign_names_are_untouched(tmp_path, lang):
    assert not _m(tmp_path, lang).title_retries


@pytest.mark.parametrize("mode", ["off", "override", "trial"])
def test_short_retry_respects_config_and_layout_probe(tmp_path, local_config, mode):
    if mode == "override":
        local_config["augments"]["aliases"] = {"1138": []}
    det, win, strip, calls = _setup(_m(tmp_path), ["炽燃利息", "血", "虚幻武器"])
    if mode == "off":
        local_config["features"]["short_title_retry"] = False
    if mode == "trial":
        det._trial_from = det.calibration
        det._trial_at = detector.time.monotonic()
    assert det.check_strip(strip, win).slots[1] is None
    assert len(calls) == 3


def test_second_crop_cannot_confirm_a_reroll_by_itself(tmp_path):
    m = _m(tmp_path)
    det, win, strip, calls = _setup(m, ["炽燃利息", "大力", "虚幻武器", "血", "渴血", "渴血"])
    first = det.check_strip(strip, win)
    strip[:, strip.shape[1]//2-30:strip.shape[1]//2+30] = 190
    pending = det.check_strip(strip, win)
    assert pending.slots == first.slots and pending.pending_columns[1] and len(calls) == 5
    assert det.check_strip(strip, win).slots[1] == m.exact("渴血")
    assert len(calls) == 6


@pytest.mark.parametrize("n", [3, 4])
@pytest.mark.parametrize("mode", ["off", "log", "reject"])
def test_lazy_frame_color_keeps_rejection_reasons(n, mode, monkeypatch, local_config):
    names = {"1": "炽燃利息", "2": "泰坦的坚决", "3": "虚幻武器", "4": "连锁反应"}
    det, win, strip, _ = _setup(NameMatcher(names), ["", "泰坦的坚绝", names["1"], names["3"], names["4"]],
                                n, dict.fromkeys(names, "gold"))
    det.color_check = mode
    checks = []

    def classify(image, boxes, **kw):
        checks.append(len(boxes))
        return ["silver", "silver"] + ["gold"] * (n - 2)

    monkeypatch.setattr(cardframe, "classify_card_frames", classify)
    assert det.check_strip(strip, win) is None and not checks
    strip[:] = 60
    offer = det.check_strip(strip, win)
    assert offer.slots[0] == "1" and offer.slots[1] == (None if mode == "reject" else "2")
    assert offer.color_rejected[1] == (mode == "reject")
    assert checks == ([] if mode == "off" else [n])
    if mode == "reject":
        assert _unread(vars(offer), 1) == "颜色拒绝"
        assert det.check_strip(strip, win).color_rejected[1]


def test_eager_color_rollback(local_config, monkeypatch):
    local_config["features"]["lazy_card_color"] = False
    checks = []
    monkeypatch.setattr(cardframe, "classify_card_frames", lambda *a, **kw: checks.append(1) or [None]*3)
    det, win, strip, _ = _setup(NameMatcher({}), [""], colors={"1": "gold"})
    assert det.check_strip(strip, win) is None and checks == [1]


@pytest.mark.parametrize("old", [None, "2128"])
def test_pending_log_never_attributes_score_to_previous_card(tmp_path, store, caplog, old):
    engine = Engine(Settings(), home=tmp_path, store=store)
    engine.state.update(phase="ingame", hero_id="17")
    offer = Offer([old, "1029", "1373"], ["渴血", "", ""], [100]*3, [None]*3,
                  pending_columns=(True, False, False))
    with caplog.at_level(logging.INFO):
        engine._on_offer(offer)
        engine._on_offer(offer)
    assert "未识别「渴血」" not in caplog.text and "炽燃利息" not in caplog.text
    assert caplog.text.count("三选一（") == 1
    assert ("换牌待确认；" if old else "待确认；") in caplog.text
    assert _slot_log({}, 0, {"name": "渴血", "verdict": "nodata"}) == "渴血（无统计） nodata"


def test_empty_to_pending_then_empty_has_no_stuck_mask():
    det = AugmentDetector(NameMatcher({}))
    for middle in [None, "2", None]:
        offer = det._stabilize(Offer(["1", middle, "3"], [""]*3, [0]*3, [None]*3), [True]*3)
        assert offer.slots == ["1", None, "3"]
        assert offer.pending_columns[1] == bool(middle)
    assert not any(det._pending)


def test_exact_index_retains_duplicate_order_and_original_punctuation():
    matcher = NameMatcher({"a": ["双生", "双生"], "b": "双生！", "c": "双生!", "d": "慎"})
    for q, expected in [("双生", "a"), ("双生！", "b"), ("双生!", "b"), ("慎", "d"), ("双", None)]:
        assert matcher.exact(q) == matcher.match(q)[0] == expected


def test_auto_idle_can_be_disabled_by_feature_or_legacy_force(local_config):
    engine = Engine.__new__(Engine)
    engine.settings = Settings()
    assert engine._idle_guard(False, 60)
    assert not engine._idle_guard(True, 60) and not engine._idle_guard(False, .2)
    local_config["features"]["idle_title_probe"] = False
    assert not engine._idle_guard(False, 60)
    local_config["features"]["idle_title_probe"] = True
    cloudsettings.apply(engine.settings, {"settings": [{"force": {"idle_ocr_guard": False}}]}, "1.3.3")
    assert not engine._idle_guard(False, 60)
    cloudsettings.apply(engine.settings, {}, "1.3.3")
    assert engine._idle_guard(False, 60)


@pytest.mark.parametrize("gap, skipped", [(.999, True), (1., False), (1.2, False)])
def test_slow_cpu_guard_boundary(monkeypatch, gap, skipped):
    clock = [100.]
    monkeypatch.setattr(detector.time, "monotonic", lambda: clock[0])
    det, win, strip, calls = _setup(NameMatcher({}), ["", ""], 4)
    det.idle_ocr_guard = True
    assert det.check_strip(strip, win) is None
    clock[0] += gap
    strip[:] = 60
    assert det.check_strip(strip, win) is None
    assert det.cost.get("idle_skipped", 0) == int(skipped) and len(calls) == 2 - int(skipped)


@pytest.mark.parametrize("n", [3, 4])
def test_dim_cards_break_idle_guard_before_timeout(monkeypatch, n):
    pytest.importorskip("rapidocr")
    import synth
    if not synth.fonts_available():
        pytest.skip("需要中文字体")
    clock = [100.]
    monkeypatch.setattr(detector.time, "monotonic", lambda: clock[0])
    names = ["炽燃利息", "虚幻武器", "质变：棱彩阶", "泰坦的坚决"][:n]
    det, win, strip, _ = _setup(NameMatcher({k: k for k in names}), [""], n)
    det.idle_ocr_guard = True
    assert det.check_strip(strip, win) is None
    clock[0] += .3
    r = det.strip_rect(win)
    x, y = r.left - win.left, r.top - win.top
    img = synth.render_offer(names, (win.width, win.height))
    strip = (img[y:y+r.height, x:x+r.width] * .4).astype(np.uint8)
    boxes = det.calibration.pixel_boxes(win.width, win.height)
    assert title_probe.probe_titles(strip, boxes, (x, y)) is title_probe.TitleSignal.POSSIBLE
    det._ocr = None
    assert det.check_strip(strip, win).slots == names


@pytest.mark.parametrize("enabled", [True, False])
def test_slow_fallback_does_not_delay_ready_strip(monkeypatch, local_config, enabled):
    local_config["features"]["slow_scan_resume"] = enabled
    clock, full, hits = {}, [], []

    def scan(now, is_full, reason):
        if is_full:
            assert reason == "fallback"
            full.append(now)
            clock["advance"](2.)
        elif full:
            hits.append(now)
            return Offer(["1", "2", "3"], [""]*3, [100]*3, [None]*3)

    _loop_with_cost(monkeypatch, scan, 10, Settings(), clock)
    assert len(full) == 1 and hits[0] - full[0] == pytest.approx(2. if enabled else 2.1)
