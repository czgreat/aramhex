"""1.3.1：客户端被别的程序盖住时藏浮窗（GitHub issue #12）。"""
from types import SimpleNamespace

import pytest

from lolhex.vision import window
from lolhex.vision.window import Rect, TopWindow, covering

ME, LOL = 100, 200


def w(hwnd, pid, rect=Rect(0, 0, 1920, 1080), **kw):
    return TopWindow(hwnd, pid, rect, **kw)


def test_covering_rules():
    pt = (1800, 60)
    assert covering([], *pt, LOL, ME) is None
    browser = w(9, 300)
    assert covering([browser], *pt, LOL, ME) is browser
    # 客户端自己的弹窗、本程序的窗口不算
    assert covering([w(1, LOL), w(2, ME)], *pt, LOL, ME) is None
    # 看不见的、最小化、别的虚拟桌面、鼠标穿透的透明层、没盖到那一点的不算
    skip = [w(3, 301, visible=False), w(4, 302, minimized=True), w(5, 303, cloaked=True),
            w(6, 304, click_through=True), w(7, 305, rect=Rect(0, 0, 800, 600)), w(8, 306, rect=None)]
    assert covering(skip, *pt, LOL, ME) is None
    assert covering(skip + [browser], *pt, LOL, ME) is browser
    # 另一块屏幕上的全屏视频不算
    assert covering([w(10, 307, rect=Rect(1920, 0, 1920, 1080))], *pt, LOL, ME) is None


def test_covering_skips_companions(monkeypatch):
    monkeypatch.setattr(window, "_companions", {11})
    assert covering([w(11, 999)], 5, 5, LOL, ME) is None


def test_not_windows_never_covered():
    if window.IS_WINDOWS:
        pytest.skip("只在非 Windows 上验证兜底返回")
    assert window.covered_by(123, 0, 0) == 0


def _overlay(monkeypatch, *, cover, front=False, flag=True, now):
    from lolhex import cloud
    from lolhex.ui import overlay as ov_mod
    from lolhex.ui.overlay import Overlay
    monkeypatch.setattr(cloud, "feature", lambda name, default=True: flag if name == "panel_hide_covered" else default)
    monkeypatch.setattr(window, "is_foreground", lambda _h: front[0] if isinstance(front, list) else front)
    monkeypatch.setattr(window, "covered_by", lambda _h, _x, _y: cover[0])
    monkeypatch.setattr(window, "describe", lambda h: str(h))
    monkeypatch.setattr(ov_mod.time, "monotonic", lambda: now[0])
    ov = Overlay.__new__(Overlay)
    ov.panel = SimpleNamespace(owns_foreground=lambda: False, anchor=lambda r, in_client=False: (r.right - 60, r.top + 53))
    return ov


def test_hides_after_delay_and_shows_at_once(monkeypatch):
    cover, now = [0], [100.0]
    ov = _overlay(monkeypatch, cover=cover, now=now)
    crect = Rect(0, 0, 1280, 720)
    assert not ov._covered(7, crect, True)
    cover[0] = 55
    assert not ov._covered(7, crect, True)  # 刚盖上：先不藏（提示框一闪而过）
    now[0] += 0.3
    assert not ov._covered(7, crect, True)
    now[0] += 0.3
    assert ov._covered(7, crect, True)
    now[0] += 5
    assert ov._covered(7, crect, True)
    cover[0] = 0
    assert not ov._covered(7, crect, True)  # 露出来马上显示
    cover[0] = 55
    assert not ov._covered(7, crect, True)  # 再盖上重新计时


def test_foreground_or_flag_off_never_hides(monkeypatch):
    cover, now = [55], [0.0]
    ov = _overlay(monkeypatch, cover=cover, front=True, now=now)
    for _ in range(5):
        now[0] += 1
        assert not ov._covered(7, Rect(0, 0, 1280, 720), True)
    ov = _overlay(monkeypatch, cover=cover, flag=False, now=now)
    for _ in range(5):
        now[0] += 1
        assert not ov._covered(7, Rect(0, 0, 1280, 720), True)


def test_tick_hides_panel_in_lobby_when_covered(monkeypatch):
    from PySide6.QtWidgets import QApplication
    from lolhex.config import Settings
    from lolhex.ui import overlay as ov_mod
    QApplication.instance() or QApplication([])
    crect = Rect(0, 0, 1280, 720)
    cover, now = [55], [0.0]
    monkeypatch.setattr(window, "find_game_window", lambda: 0)
    monkeypatch.setattr(window, "find_client_window", lambda: 7)
    monkeypatch.setattr(window, "client_rect", lambda h: crect if h == 7 else None)
    ov = _overlay(monkeypatch, cover=cover, now=now)
    shown = [True]
    ov.engine = SimpleNamespace(snapshot=lambda: {"phase": "client"}, settings=Settings())
    ov.hotkey = SimpleNamespace(sync=lambda *a: None)
    ov.badges = SimpleNamespace(update_from=lambda *a: None)
    ov.champ = SimpleNamespace(update_from=lambda *a: None)
    ov.autoshot = SimpleNamespace(tick=lambda *a: None)
    ov.panel = SimpleNamespace(
        owns_foreground=lambda: False, typing_source=lambda: None, update_from=lambda *a: None,
        auto_hide=lambda *a: None, isVisible=lambda: shown[0], place=lambda *a, **k: None,
        anchor=lambda r, in_client=False: (r.right - 60, r.top + 53),
        hide=lambda: shown.__setitem__(0, False), show=lambda: shown.__setitem__(0, True))
    monkeypatch.setattr(ov_mod.crashlog, "enforce_limit", lambda: None)
    ov._tick()
    assert shown[0]
    now[0] += 1
    ov._tick()
    assert not shown[0]
    cover[0] = 0
    ov._tick()
    assert shown[0]


def test_switching_target_restarts_timer(monkeypatch):
    """1.3.1：客户端被盖住计时到一半换成了游戏（或客户端重开换了窗口），重新计时，不沿用上一个窗口的时间。"""
    cover, now = [55], [100.0]
    ov = _overlay(monkeypatch, cover=cover, now=now)
    crect = Rect(0, 0, 1280, 720)
    assert not ov._covered(7, crect, True)
    now[0] += 0.5
    assert not ov._covered(8, crect, False)  # 换成游戏：从这里重新算
    now[0] += 0.3
    assert not ov._covered(8, crect, False)
    now[0] += 0.3
    assert ov._covered(8, crect, False)
    assert not ov._covered(9, crect, True)  # 客户端重开换了窗口：再重新算


def test_visible_rect_drops_invisible_border(monkeypatch):
    """1.3.1：GetWindowRect 含看不见的拖拽边框；DWM 给出看得见的范围时用它判断盖没盖住。"""
    def fake_dwm(hwnd, attr, ref, size):
        assert attr == 9  # DWMWA_EXTENDED_FRAME_BOUNDS
        rc = ref._obj  # ctypes.byref 指向的 RECT
        rc.left, rc.top, rc.right, rc.bottom = 107, 0, 893, 593
        return 0
    assert window._visible_rect(fake_dwm, 1) == Rect(107, 0, 786, 593)
    assert window._visible_rect(lambda *a: 1, 1) is None  # DWM 报错：退回 GetWindowRect
