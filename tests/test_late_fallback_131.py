"""1.3.1：进对局很久还没认出三选一（没有海克斯的模式、或认不出），兜底整块扫描放慢；认出后照旧。"""
from lolhex.config import Settings
from lolhex.vision.detector import Offer
from test_four_choice_engine import _loop


def _gaps(times):
    return [round(b - a, 1) for a, b in zip(times, times[1:])]


def test_no_offer_all_game_slows_down_after_five_minutes(monkeypatch):
    full = []

    def scan(now, is_full, reason):
        if is_full:
            full.append(now)
        return None
    _loop(monkeypatch, scan, until=900)
    early = [t for t in full if t < 290]
    late = [t for t in full if t > 340]
    assert len(early) >= 40 and all(g < 7 for g in _gaps(early))  # 前 5 分钟照旧约 5 秒一次
    assert late and all(29 <= g <= 32 for g in _gaps(late))  # 之后约 30 秒一次
    assert len(full) < 90  # 1.3.0 这里是约 170 次


def test_offer_seen_by_full_scan_keeps_the_normal_pace(monkeypatch):
    """整块扫描认出过（标题条一直没认出）：不算“整局没认出”，不放慢。"""
    full = []
    offer = Offer(["1", "2", "3"], [""] * 3, [100] * 3, [None] * 3)

    def scan(now, is_full, reason):
        if is_full:
            full.append(now)
            return offer if 100 <= now < 106 else None
        return None
    _loop(monkeypatch, scan, until=900)
    late = [t for t in full if t > 340]
    assert late and max(_gaps(late)) < 10


def test_cloud_can_restore_the_old_pace(monkeypatch):
    full = []
    s = Settings()
    s.fallback_late_s = s.fallback_first_s

    def scan(now, is_full, reason):
        if is_full:
            full.append(now)
        return None
    _loop(monkeypatch, scan, until=900, settings=s)
    late = [t for t in full if t > 340]
    assert late and max(_gaps(late)) < 7


def test_fallback_interval_never_gets_faster():
    from lolhex.engine import Engine
    e = Engine.__new__(Engine)
    e.settings = Settings()
    e.settings.fallback_late_s = 1
    assert e._fallback_every(True, False, 10_000) == e._fallback_every(True, False, 0) == 5.0
    assert e._fallback_every(True, True, 10_000) == 3600.0
    assert e._fallback_every(False, False, 10_000) == e.settings.bootstrap_interval_s * e.settings.speed_factor


def test_known_layouts_skip_the_blind_fallback_before_the_first_offer(monkeypatch):
    """三张、四张的位置都认出过：这局认出之前不定时整块扫描（云控 known_no_fallback 默认开）。"""
    from types import SimpleNamespace
    full = []
    det = SimpleNamespace(ensure_calibration=lambda *a: None, calibrated_for=lambda *a: True,
                          confirmed_for=lambda *a: True, layouts_known=lambda w, h: True)

    def scan(now, is_full, reason):
        if is_full:
            full.append(now)
        return None
    _loop(monkeypatch, scan, until=290, det=det)
    assert full == []  # 5 分钟以后的慢速保底见 test_known_layouts_still_scan_late_in_a_long_game


def test_cloud_can_bring_back_the_slowed_fallback_for_known_layouts(monkeypatch):
    from types import SimpleNamespace
    from lolhex import cloud
    real = cloud.feature
    monkeypatch.setattr(cloud, "feature", lambda n, d=True: False if n == "known_no_fallback" else real(n, d))
    full = []
    det = SimpleNamespace(ensure_calibration=lambda *a: None, calibrated_for=lambda *a: True,
                          confirmed_for=lambda *a: True, layouts_known=lambda w, h: True)

    def scan(now, is_full, reason):
        if is_full:
            full.append(now)
        return None
    _loop(monkeypatch, scan, until=200, det=det)
    assert full and min(_gaps(full)) >= 15


def test_layouts_known_needs_both_counts_for_this_window(tmp_path):
    from lolhex.vision.detector import AugmentDetector, Calibration
    from lolhex.vision.matcher import NameMatcher
    det = AugmentDetector(NameMatcher({"1": "连锁反应"}), calib_path=tmp_path / "c.json")
    three = Calibration.default(1920, 1080)
    three.guess = False
    det._layouts = {3: three}
    assert not det.layouts_known(1920, 1080)
    four = Calibration.default(1920, 1080, count=4)
    det._layouts[4] = four
    assert not det.layouts_known(1920, 1080)  # 四张是推算的
    four.guess = False
    assert det.layouts_known(1920, 1080) and not det.layouts_known(2560, 1440)


def test_known_layouts_still_scan_late_in_a_long_game(monkeypatch):
    """存的位置失效、标题条读到空白：进对局很久还没认出，按 fallback_late_s 扫，不会整局不扫。"""
    from types import SimpleNamespace
    full = []
    det = SimpleNamespace(ensure_calibration=lambda *a: None, calibrated_for=lambda *a: True,
                          confirmed_for=lambda *a: True, layouts_known=lambda w, h: True)

    def scan(now, is_full, reason):
        if is_full:
            full.append(now)
        return None
    _loop(monkeypatch, scan, until=900, det=det)
    assert full and min(full) >= 290 and all(29 <= g <= 32 for g in _gaps(full))


def _games(monkeypatch, scan, phase, until, det):
    """和 test_four_choice_engine._loop 一样，但 phase 按时钟变（几局连着打）。"""
    from lolhex.config import Settings
    from lolhex.engine import Engine
    from lolhex.vision import capture, window
    import lolhex.engine as module
    clock = [0.0]

    class Stop:
        def is_set(self):
            return clock[0] >= until

        def wait(self, delay):
            clock[0] += delay

    class Rescan(Stop):
        def clear(self):
            pass

        def is_set(self):
            return False

    class State(dict):
        def __getitem__(self, k):
            return phase(clock[0]) if k == "phase" else super().__getitem__(k)
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(window, "find_game_window", lambda: 1)
    monkeypatch.setattr(window, "client_rect", lambda _: window.Rect(0, 0, 1920, 1080))
    monkeypatch.setattr(window, "is_foreground", lambda _: True)
    monkeypatch.setattr(window, "set_vision_thread", lambda *a: False)
    monkeypatch.setattr(capture, "release", lambda: None)
    engine = Engine.__new__(Engine)
    engine._stop, engine._rescan, engine._detector = Stop(), Rescan(), det
    engine.state = State(vision={})
    engine.settings = Settings()
    engine._observed_scan = lambda det, rect, *, full=False, reason, **kw: scan(clock[0], full, reason)
    engine._on_offer = engine._save_offer_shot = engine._log_vision_cost = lambda *a: None
    engine._log_full_scans = engine._log_vision_errors = lambda *a: None
    engine._scan_discarded = False
    engine._sync_augment_tables = lambda det: None
    engine._vision_loop()
    return engine


def test_a_missed_game_brings_back_the_fallback_until_the_next_offer(monkeypatch):
    """不定时兜底的一局整局没认出（位置多半失效了）：下一局照原来的节奏兜底，认出后再停。"""
    from types import SimpleNamespace
    from lolhex.vision.detector import Offer
    det = SimpleNamespace(ensure_calibration=lambda *a: None, calibrated_for=lambda *a: True,
                          confirmed_for=lambda *a: True, layouts_known=lambda w, h: True,
                          cost={})
    offer = Offer(["1", "2", "3"], [""] * 3, [100] * 3, [None] * 3)
    full = []

    def phase(t):  # 第一局 0–200，第二局 300–500，第三局 600–800
        return "ingame" if any(a <= t < a + 200 for a in (0, 300, 600)) else "lobby"

    def scan(now, is_full, reason):
        if is_full:
            full.append(now)
            return offer if 400 <= now < 403 else None  # 第二局靠兜底认出
        return None
    _games(monkeypatch, scan, phase, 900, det)
    assert not [t for t in full if t < 200]  # 第一局不兜底
    second = [t for t in full if 300 <= t < 400]
    assert len(second) >= 15  # 第二局照常约 5 秒一次
    assert not [t for t in full if 600 <= t < 800]  # 第二局认出过：第三局又不兜底
