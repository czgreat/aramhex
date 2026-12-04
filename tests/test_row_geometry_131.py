"""1.3.1 row_geometry：整块扫描选组时按卡距挑，同排高分干扰不能挤掉真卡、也不能存成已确认的校准。

外部复核的合成例子：真卡心 650、1000、1350，810 处多读到一个海克斯名（描述里提到的），
1.3.0 按分数截前三会选 650、810、1000 并写进校准。"""
import json

import numpy as np
import pytest

from lolhex import cloud
from lolhex.vision.detector import AugmentDetector, BAND, CARD_SPACING_H, DETECT_MAX_W
from lolhex.vision.matcher import NameMatcher
from lolhex.vision.ocr import TextLine

W, H = 2000, 1080
NAMES = {"0": "炽燃利息", "1": "虚幻武器", "2": "泰坦的坚决", "3": "珠光护手", "9": "升级收集者"}


def make(lines, path=None):
    """lines: [(名字, 卡心 x, OCR 置信度)]，都在同一行。"""
    x0, y0 = int(BAND[0] * W), int(BAND[1] * H)
    scale = min(1.0, DETECT_MAX_W / (int(BAND[2] * W) - x0))

    class OCR:
        def detect(self, image):
            return [TextLine(name, conf, tuple(int(v * scale) for v in
                    (cx - 70 - x0, 450 - y0, cx + 70 - x0, 480 - y0))) for name, cx, conf in lines]
    return AugmentDetector(NameMatcher(NAMES), calib_path=path, ocr=OCR())


def centers(det):
    return [round((b[0] + b[2]) / 2) for b in det.calibration.pixel_boxes(W, H)]


@pytest.mark.parametrize("ghost_first", [False, True])
def test_three_cards_with_high_scoring_ghost_between(tmp_path, ghost_first):
    real = [(NAMES["0"], 650, .90), (NAMES["1"], 1000, .90), (NAMES["2"], 1350, .90)]
    ghost = (NAMES["9"], 810, 1.0)
    lines = [ghost, *real] if ghost_first else [*real, ghost]
    path = tmp_path / "calibration.json"
    det = make(lines, path)
    offer = det.scan_full(np.zeros((H, W, 3), np.uint8))
    assert offer.slots == ["0", "1", "2"] and offer.padded
    assert all(abs(c - e) < 3 for c, e in zip(centers(det), (650, 1000, 1350)))
    saved = json.loads(path.read_text(encoding="utf-8"))["boxes"]
    assert all(abs((b[0] + b[2]) / 2 * W - e) < 3 for b, e in zip(saved, (650, 1000, 1350)))


def test_three_choice_missing_one_plus_ghost_is_partial_and_not_saved(tmp_path):
    # 中卡没读出来，650、1350 两张真卡，810 有干扰：只出左右两张，缺中间，不写校准
    path = tmp_path / "calibration.json"
    det = make([(NAMES["9"], 810, 1.0), (NAMES["0"], 650, .9), (NAMES["2"], 1350, .9)], path)
    offer = det.scan_full(np.zeros((H, W, 3), np.uint8))
    assert offer.slots == ["0", None, "2"] and not offer.padded
    assert not path.exists()


def four_centers():
    s = CARD_SPACING_H * H
    return [round(W / 2 + k * s) for k in (-1.5, -0.5, 0.5, 1.5)]


def test_four_choice_with_ghost_keeps_four_even_cards(tmp_path):
    c = four_centers()
    path = tmp_path / "calibration.json"
    det = make([(NAMES["9"], c[1] + 150, 1.0)] + [(NAMES[str(i)], x, .9) for i, x in enumerate(c)], path)
    offer = det.scan_full(np.zeros((H, W, 3), np.uint8))
    assert offer.slots == ["0", "1", "2", "3"] and offer.padded
    assert all(abs(a - b) < 3 for a, b in zip(centers(det), c))


@pytest.mark.parametrize("missing", [0, 1, 2, 3])
def test_four_choice_missing_one_plus_ghost(tmp_path, missing):
    c = four_centers()
    path = tmp_path / "calibration.json"
    lines = [(NAMES[str(i)], x, .9) for i, x in enumerate(c) if i != missing]
    ghost_x = (c[1] + c[2]) // 2 + 60
    det = make([(NAMES["9"], ghost_x, 1.0)] + lines, path)
    offer = det.scan_full(np.zeros((H, W, 3), np.uint8))
    expected = [str(i) for i in range(4)]
    expected[missing] = None
    assert offer.slots == expected and not offer.padded
    assert not path.exists()


def test_row_geometry_off_keeps_130_behaviour(monkeypatch):
    monkeypatch.setattr(cloud, "get", lambda: cloud._merge({"features": {"row_geometry": False}}))
    group = AugmentDetector._pick_row(
        [(TextLine(n, s, (x - 70, 450, x + 70, 480)), aid, 100.0 if aid == "9" else 95.0)
         for (n, x, s), aid in zip([(NAMES["0"], 650, .9), (NAMES["1"], 1000, .9),
                                     (NAMES["2"], 1350, .9), (NAMES["9"], 810, 1.0)], "0129")], H)
    assert sorted(t[1] for t in group) != ["0", "1", "2"]  # 1.3.0：按分数截前三，干扰进组


def test_pick_row_prefers_geometry_over_score():
    rows = [(TextLine("x", 1, (x - 70, 450, x + 70, 480)), aid, sc)
            for x, aid, sc in ((650, "0", 90), (810, "9", 100), (1000, "1", 90), (1350, "2", 90))]
    assert sorted(t[1] for t in AugmentDetector._pick_row(rows, H)) == ["0", "1", "2"]


def test_same_column_ghost_does_not_evict_real_card(tmp_path):
    # 710 处同排干扰分数更高、先到；横向去重不能先把 650 的真卡扔掉
    path = tmp_path / "calibration.json"
    det = make([(NAMES["9"], 710, 1.0), (NAMES["0"], 650, .9), (NAMES["1"], 1000, .9),
                (NAMES["2"], 1350, .9)], path)
    offer = det.scan_full(np.zeros((H, W, 3), np.uint8))
    assert offer.slots == ["0", "1", "2"] and offer.padded
    assert all(abs(c - e) < 3 for c, e in zip(centers(det), (650, 1000, 1350)))


def test_two_adjacent_cards_with_narrow_spacing_still_found():
    # 完整三张允许 0.2H–0.5H 的卡距；只读到相邻两张时也要认
    gap = round(0.25 * H)
    rows = [(TextLine("x", 1, (x - 70, 450, x + 70, 480)), aid, 90.0)
            for x, aid in ((1000 - gap, "0"), (1000, "1"))]
    assert sorted(t[1] for t in AugmentDetector._pick_row(rows, H)) == ["0", "1"]
