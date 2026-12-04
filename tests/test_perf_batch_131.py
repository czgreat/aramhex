"""1.3.1 整体复核后的性能改动：空闲先读一列、整块扫描收窄、小图检测不放大太多、大厅缓存、换数据锁外校验。"""

import threading
from contextlib import contextmanager
from types import SimpleNamespace

import numpy as np
import pytest

from conftest import make_dataset
from lolhex import cloud
from lolhex.vision import champselect
from lolhex.vision.ocr import OCR, TextLine

synth = pytest.importorskip("synth")
needs_font = pytest.mark.skipif(not synth.fonts_available(), reason="没有中文字体")


def features(monkeypatch, **flags):
    monkeypatch.setattr(cloud, "get", lambda: cloud._merge({"features": flags}))


# ---------- 小图检测：最多放大几倍 ----------

def fake_ocr(limit_type="min"):
    seen = []
    ocr = OCR.__new__(OCR)
    ocr._lock = threading.Lock()
    det = SimpleNamespace(limit_type=limit_type, limit_side_len=736)

    def run(img, **kw):
        seen.append(det.limit_side_len)
        return None

    ocr._engine = type("Engine", (), {"text_det": det, "__call__": lambda self, img, **kw: run(img, **kw)})()
    ocr._profile = lambda *a, **k: None
    return ocr, det, seen


def test_detect_upscale_is_capped_for_one_call_and_restored():
    ocr, det, seen = fake_ocr()
    band = np.zeros((90, 1060, 3), np.uint8)
    ocr.detect(band, 2.0)
    ocr.detect(band, 1.0)
    ocr.detect(band)
    assert seen == [180, 90, 736] and det.limit_side_len == 736
    big = np.zeros((900, 1600, 3), np.uint8)
    ocr.detect(big, 2.0)
    assert seen[-1] == 736  # 原来就不放大的图不受影响


def test_detect_upscale_leaves_other_limit_types_alone():
    ocr, det, seen = fake_ocr("max")
    ocr.detect(np.zeros((90, 1060, 3), np.uint8), 2.0)
    assert seen == [736]


# ---------- 整块扫描收窄 ----------

class RecordingOCR:
    """检测替身：记下拿到的图大小和放大倍数，不返回字。"""

    def __init__(self):
        self.calls = []

    def detect(self, image, max_upscale=None):
        self.calls.append((image.shape[:2], max_upscale))
        return []

    def recognize(self, image):
        return "", 0.0


def make_det(ocr, tmp_path):
    from lolhex.vision.detector import AugmentDetector
    from lolhex.vision.matcher import NameMatcher
    return AugmentDetector(NameMatcher({"1": "甲甲"}), calib_path=tmp_path / "c.json", ocr=ocr)


def test_full_scan_narrows_rows_and_keeps_detection_scale(tmp_path, monkeypatch):
    from lolhex.vision.detector import BAND, DET_SHORT_SIDE, NARROW_Y
    features(monkeypatch, title_priority=False)
    ocr = RecordingOCR()
    det = make_det(ocr, tmp_path)
    det.calibration = None
    det.scan_full(np.zeros((720, 1280, 3), np.uint8))
    (h, w), up = ocr.calls[-1]
    assert h == int(NARROW_Y[1] * 720) - int(NARROW_Y[0] * 720)
    old_h = int(BAND[3] * 720) - int(BAND[1] * 720)
    assert up == pytest.approx(DET_SHORT_SIDE / old_h)  # 字放大的倍数和原来整块区域一样

    features(monkeypatch, title_priority=False, full_scan_narrow=False)
    det.scan_full(np.zeros((720, 1280, 3), np.uint8))
    assert ocr.calls[-1] == ((old_h, int(BAND[2] * 1280) - int(BAND[0] * 1280)), None)


def test_full_scan_narrow_widens_to_cover_local_calibration(tmp_path, monkeypatch):
    from lolhex.vision.detector import Calibration
    features(monkeypatch, title_priority=False)
    ocr = RecordingOCR()
    det = make_det(ocr, tmp_path)
    det.calibration = Calibration([(0.2, 0.66, 0.35, 0.70), (0.42, 0.66, 0.57, 0.70), (0.64, 0.66, 0.79, 0.70)],
                                  (1920, 1080))
    assert det._narrow_rows(1920, 1080, 108, 918) == (270, int(0.75 * 1080))


def test_full_scan_keeps_old_band_for_ocr_without_upscale_control(tmp_path, monkeypatch):
    """收窄只在能控制放大倍数时做：不然窄条短边更短，检测前放大得更多，反而更慢。"""
    from lolhex.vision.detector import BAND
    features(monkeypatch, title_priority=False)
    shapes = []
    ocr = SimpleNamespace(detect=lambda image: shapes.append(image.shape[:2]) or [],
                          recognize=lambda image: ("", 0.0))
    det = make_det(ocr, tmp_path)
    det.calibration = None
    det.scan_full(np.zeros((1080, 1920, 3), np.uint8))
    assert shapes == [(int(BAND[3] * 1080) - int(BAND[1] * 1080), int(BAND[2] * 1920) - int(BAND[0] * 1920))]


@needs_font
@pytest.mark.parametrize("size, count", [((1280, 720), 3), ((2560, 1080), 3), ((1440, 1080), 4), ((1920, 1200), 3)])
def test_full_scan_narrow_still_finds_titles(size, count, tmp_path):
    from test_four_choice import NAMES, FOUR, names
    from lolhex.vision.detector import AugmentDetector
    from lolhex.vision.matcher import NameMatcher
    want = FOUR if count == 4 else FOUR[:3]
    det = AugmentDetector(NameMatcher(NAMES), calib_path=tmp_path / "c.json")
    assert names(det.scan_full(synth.render_offer(want, size))) == want


# ---------- 空闲时标题条先读一列 ----------

def counting(ocr):
    calls = []
    original = ocr.recognize

    def recognize(img):
        calls.append(img.shape)
        return original(img)
    return calls, recognize


@pytest.fixture
def tracked(tmp_path, monkeypatch):
    from test_four_choice import NAMES
    from lolhex.vision.detector import AugmentDetector
    from lolhex.vision.matcher import NameMatcher
    from lolhex.vision.window import Rect
    size = (1920, 1080)
    det = AugmentDetector(NameMatcher(NAMES), calib_path=tmp_path / "c.json")
    assert det.scan_full(synth.render_offer(["炽燃利息", "虚幻武器", "泰坦的坚决"], size))
    det.clear_tracking()
    win = Rect(0, 0, *size)
    sr = det.strip_rect(win)
    calls, recognize = counting(det.ocr)
    monkeypatch.setattr(det.ocr, "recognize", recognize)
    return det, win, (lambda frame: frame[sr.top:sr.bottom, sr.left:sr.right]), calls, size


@needs_font
def test_idle_strip_reads_one_column_and_rotates(tracked):
    det, win, cut, calls, size = tracked
    for seed in range(6):
        frame = synth.render_offer([None] * 3, size, seed=10 + seed) // 2 + seed * 12  # 画面在动：每轮都要读
        assert det.check_strip(cut(frame), win) is None
    assert len(calls) == 6 and det.cost["probe_skip"] == 6
    assert all(c.get("skipped") for i, c in enumerate(det._cells) if i != (det._probe_next - 1) % 3)


@needs_font
def test_offer_is_read_in_full_the_same_round(tracked):
    from test_four_choice import NAMES
    det, win, cut, calls, size = tracked
    for seed in range(4):
        det.check_strip(cut(synth.render_offer([None] * 3, size, seed=20 + seed)), win)
    offer = det.check_strip(cut(synth.render_offer(["泰坦的坚决", "炽燃利息", "虚幻武器"], size, seed=30)), win)
    assert [NAMES[s] for s in offer.slots] == ["泰坦的坚决", "炽燃利息", "虚幻武器"]


@needs_font
def test_strip_probe_off_reads_every_column(tracked, monkeypatch):
    features(monkeypatch, strip_probe=False)
    det, win, cut, calls, size = tracked
    det.check_strip(cut(synth.render_offer([None] * 3, size, seed=40)), win)
    assert len(calls) == 3 and not det.cost.get("probe_skip")


@needs_font
def test_probe_column_is_reread_when_only_other_columns_changed(tracked, monkeypatch):
    # 先读的那列自己没变、别的列变了：要重读这一列，不能拿上一轮的空白直接跳过别的列
    det, win, cut, calls, size = tracked
    features(monkeypatch, strip_probe=False)
    strip = cut(synth.render_offer([None] * 3, size, seed=50)).copy()
    det.check_strip(strip, win)
    assert len(calls) == 3
    features(monkeypatch, strip_probe=True)
    probe = det._probe_next % 3
    moved = strip.copy()
    w = moved.shape[1] // 3
    other = 2 if probe != 2 else 0
    moved[:, other * w:(other + 1) * w] = 255 - moved[:, other * w:(other + 1) * w]
    assert det.check_strip(moved, win) is None
    assert len(calls) == 4 and det.cost["probe_skip"] == 1


@needs_font
@pytest.mark.parametrize("old, new", [(["炽燃利息", "虚幻武器", "泰坦的坚决"], "FOUR"),
                                      ("FOUR", ["炽燃利息", "虚幻武器", "泰坦的坚决"])])
def test_layout_mismatch_is_still_flagged_with_probe(old, new, tmp_path):
    """定位和张数对不上时边上那列只读到一个字，也算有字：照旧两轮就要求整块扫描。"""
    from test_four_choice import NAMES, FOUR
    from lolhex.vision.detector import AugmentDetector
    from lolhex.vision.matcher import NameMatcher
    from lolhex.vision.window import Rect
    old, new = (FOUR if x == "FOUR" else x for x in (old, new))
    size = (1920, 1080)
    det = AugmentDetector(NameMatcher(NAMES), calib_path=tmp_path / "c.json")
    assert det.scan_full(synth.render_offer(old, size))
    det.clear_tracking()
    win = Rect(0, 0, *size)
    sr = det.strip_rect(win)
    strip = synth.render_offer(new, size, seed=7)[sr.top:sr.bottom, sr.left:sr.right]
    for _ in range(2):
        det._last_fp, det._cells = None, [None] * len(det._cells)
        det.check_strip(strip, win)
    assert det.layout_suspect


# ---------- 选英雄卡称号条：整条检测限频 ----------

def card_frame(value=200):
    img = np.zeros((1080, 1920, 3), np.uint8)
    x0, y0, x1, y1 = (int(v * s) for v, s in zip(champselect.CARD_NAME_BAND, (1920, 1080, 1920, 1080)))
    img[y0 + 30:y0 + 60, x0 + 100:x0 + 300] = value  # 一段亮字，按段认字认不出
    return img


def test_card_band_detect_is_throttled_while_band_is_still(monkeypatch):
    features(monkeypatch, lobby_cache=False)  # 只看整条检测的限频
    clock = [100.0]
    monkeypatch.setattr(champselect.time, "monotonic", lambda: clock[0])
    memo = champselect.Memo(clock=lambda: clock[0])
    detects = []
    recognize = lambda img: ("选择你的英雄", 0.99) if img.shape[0] < 80 else ("看不清", 0.9)
    detect = lambda band: detects.append(1) or [TextLine("看不清", 0.9, (100, 30, 300, 60))]
    run = lambda img: champselect.read_cards(img, recognize, detect, lambda t: None, memo=memo,
                                             detect_gap=champselect.CARD_DETECT_GAP_S)
    for _ in range(3):
        run(card_frame())
        clock[0] += 0.3
    assert len(detects) == 1
    clock[0] += 1.0
    run(card_frame())
    assert len(detects) == 2  # 隔够了照常再检测
    run(card_frame(120))
    assert len(detects) == 3  # 画面变了（卡片在淡入）不等


def test_card_band_detect_without_gap_runs_every_time(monkeypatch):
    features(monkeypatch, lobby_cache=False)
    memo = champselect.Memo()
    detects = []
    recognize = lambda img: ("选择你的英雄", 0.99) if img.shape[0] < 80 else ("看不清", 0.9)
    detect = lambda band: detects.append(1) or []
    for _ in range(3):
        champselect.read_cards(card_frame(), recognize, detect, lambda t: None, memo=memo)
    assert len(detects) == 3


# ---------- 大厅缓存 ----------

def test_memo_reuses_negative_on_truly_still_frames_for_a_while():
    clock = [0.0]
    memo = champselect.Memo(clock=lambda: clock[0])
    calls = []
    fn = lambda crop: calls.append(1) or None
    a = np.full((40, 40, 3), 100, np.uint8)
    for _ in range(5):
        assert memo("k", a.copy(), fn, bool) is None
        clock[0] += 0.4
    assert len(calls) == 2 and memo.still_hits == 3  # 头两次照认，第三次起复用
    clock[0] += champselect.Memo.STILL_HOLD_S
    memo("k", a.copy(), fn, bool)
    assert len(calls) == 3  # 最多复用 STILL_HOLD_S 秒


def test_memo_does_not_reuse_negative_while_fading_in(monkeypatch):
    clock = [0.0]
    memo = champselect.Memo(clock=lambda: clock[0])
    calls = []
    fn = lambda crop: calls.append(1) or None
    for v in range(100, 160, 10):  # 每帧亮一点：淡入中
        memo("k", np.full((40, 40, 3), v, np.uint8), fn, bool)
    assert len(calls) == 6


def test_lobby_cache_off_restores_130(monkeypatch):
    features(monkeypatch, lobby_cache=False)
    memo = champselect.Memo(clock=lambda: 0.0)
    calls = []
    a = np.full((40, 40, 3), 100, np.uint8)
    for _ in range(4):
        memo("k", a.copy(), lambda crop: calls.append(1) or None, bool)
    assert len(calls) == 4


# ---------- 换统计数据：校验在锁外 ----------

def test_dataset_swap_builds_and_validates_outside_the_lock(tmp_path, monkeypatch):
    from lolhex.data import public
    bundled = tmp_path / "bundled"
    make_dataset(bundled, seq=1)
    root = tmp_path / "data"
    make_dataset(root / "public", seq=2)
    store = public.PublicStore(root, bundled=bundled, base_url=[])
    assert store.dataset.seq == 2
    make_dataset(root / "public-pending", snapshot_at="2026-10-20T00:00:00+08:00", seq=3)

    held = [False]
    inside = []

    @contextmanager
    def guard():
        held[0] = True
        try:
            yield
        finally:
            held[0] = False
    store.activation_guard = guard
    init = public.Dataset.__init__

    def tracking(self, *a, **k):
        inside.append(held[0])
        return init(self, *a, **k)
    monkeypatch.setattr(public.Dataset, "__init__", tracking)

    assert store._activate_pending_data()
    assert store.dataset.seq == 3 and store.dataset.folder == store.downloaded
    assert inside and not any(inside)
    assert not list(root.glob("public.previous-*")) and not (root / "public-pending").exists()
    heroes, _ = store.dataset.table(None)  # 换名以后按正式目录读表
    assert isinstance(heroes, dict)


def test_dataset_swap_waits_when_game_starts_meanwhile(tmp_path):
    from lolhex.data import public
    bundled = tmp_path / "bundled"
    make_dataset(bundled, seq=1)
    root = tmp_path / "data"
    store = public.PublicStore(root, bundled=bundled, base_url=[])
    pending = root / "public-pending"
    make_dataset(pending, snapshot_at="2026-10-20T00:00:00+08:00", seq=3)
    checks = iter([False, True])
    store.hold = lambda: next(checks, True)  # 锁外挑好以后、进锁前开局了
    assert not store._activate_pending_data()
    assert pending.is_dir() and store.dataset.seq == 1  # 打完再换
