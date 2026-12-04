"""1.3.1：设置页「对局中一直显示浮窗按钮」（GitHub issue #12）。云控 features.overlay_pin_option 关掉回到 1.3.0。"""
import json
import os
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtWidgets = pytest.importorskip("PySide6.QtWidgets")

from test_mainwindow_cloud import mw  # noqa: E402,F401  真主窗口


def _flags(monkeypatch, cloud, **features):
    cfg = cloud._merge({"features": features})
    monkeypatch.setattr(cloud, "get", lambda: cfg)
    return cfg


def test_engine_on_demand(monkeypatch):
    from lolhex import cloud
    from lolhex.config import Settings
    eng = SimpleNamespace(settings=Settings())
    from lolhex.engine import Engine
    od = lambda: Engine.on_demand(eng)  # noqa: E731
    _flags(monkeypatch, cloud)
    assert od() is True
    eng.settings.overlay_pinned = True
    assert od() is False
    _flags(monkeypatch, cloud, overlay_pin_option=False)
    assert od() is True  # 云控关掉：不看玩家的选择，1.3.0 的按需
    eng.settings.overlay_on_demand = False  # 云控 force 关按需（以前的应急开关）照旧
    assert od() is False


def test_settings_roundtrip_and_bad_value(tmp_path):
    from lolhex.config import Settings
    p = tmp_path / "config.json"
    s = Settings()
    assert s.overlay_pinned is False
    s.overlay_pinned = True
    s.save(p)
    assert Settings.load(p).overlay_pinned is True
    p.write_text(json.dumps({"overlay_pinned": "yes"}), encoding="utf-8")
    assert Settings.load(p).overlay_pinned is False


def test_checkbox_warns_then_saves(mw, monkeypatch):
    from lolhex.config import Settings
    from lolhex.ui import mainwindow
    w, s, eng, cloud, home = mw
    _flags(monkeypatch, cloud)
    w._show_hotkey_row()
    assert not w.set_pinned.isHidden() and not w.set_pinned.isChecked()
    asked = []
    answer = [mainwindow.QMessageBox.Cancel]
    monkeypatch.setattr(mainwindow.QMessageBox, "question", staticmethod(lambda *a, **k: (asked.append(a[2]), answer[0])[1]))
    w.set_pinned.setChecked(True)  # 提示里点取消：不改
    assert "锁帧" in asked[-1] and not w.set_pinned.isChecked() and s.overlay_pinned is False
    assert eng.snapshot()["settings"]["overlay_on_demand"] is True
    answer[0] = mainwindow.QMessageBox.Yes
    w.set_pinned.setChecked(True)
    assert s.overlay_pinned is True and Settings.load(home / "config.json").overlay_pinned is True
    assert "overlay_pinned" in s.user_set
    assert eng.snapshot()["settings"]["overlay_on_demand"] is False
    assert "锁帧" in w.corner_hint.text()
    n = len(asked)
    w.set_pinned.setChecked(False)  # 关掉不用确认
    assert len(asked) == n and s.overlay_pinned is False
    assert Settings.load(home / "config.json").overlay_pinned is False
    assert w.corner_hint.text() == w.CORNER_HINT


def test_cloud_off_hides_checkbox_and_ignores_choice(mw, monkeypatch):
    from lolhex.ui import mainwindow
    w, s, eng, cloud, _ = mw
    monkeypatch.setattr(mainwindow.QMessageBox, "question", staticmethod(lambda *a, **k: mainwindow.QMessageBox.Yes))
    _flags(monkeypatch, cloud)
    w.set_pinned.setChecked(True)
    assert eng.snapshot()["settings"]["overlay_on_demand"] is False
    off = _flags(monkeypatch, cloud, overlay_pin_option=False)
    w._apply_cloud(off)
    assert w.set_pinned.isHidden() and w.corner_hint.text() == w.CORNER_HINT
    assert eng.snapshot()["settings"]["overlay_on_demand"] is True  # 1.3.0：按需
    assert s.overlay_pinned is True  # 玩家选的留着
    on = _flags(monkeypatch, cloud)
    w._apply_cloud(on)
    assert not w.set_pinned.isHidden() and w.set_pinned.isChecked()
    assert eng.snapshot()["settings"]["overlay_on_demand"] is False


def test_pinned_game_hides_when_covered(monkeypatch):
    """常驻按钮时游戏被别的程序盖住（对局里切去看视频）也藏浮窗。"""
    from PySide6.QtWidgets import QApplication
    from lolhex import cloud
    from lolhex.config import Settings
    from lolhex.ui import overlay as ov_mod
    from lolhex.ui.overlay import Overlay
    from lolhex.vision import window
    from lolhex.vision.window import Rect
    QApplication.instance() or QApplication([])
    grect = Rect(0, 0, 1920, 1080)
    cover, now, seen = [77], [0.0], []
    monkeypatch.setattr(cloud, "feature", lambda name, default=True: default)
    monkeypatch.setattr(window, "find_game_window", lambda: 5)
    monkeypatch.setattr(window, "client_rect", lambda h: grect if h == 5 else None)
    monkeypatch.setattr(window, "is_foreground", lambda _h: False)
    monkeypatch.setattr(window, "covered_by", lambda h, _x, _y: (seen.append(h), cover[0])[1])
    monkeypatch.setattr(window, "describe", str)
    monkeypatch.setattr(ov_mod.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(ov_mod.crashlog, "enforce_limit", lambda: None)
    shown = [True]
    ov = Overlay.__new__(Overlay)
    ov.engine = SimpleNamespace(snapshot=lambda: {"phase": "ingame", "settings": {"overlay_on_demand": False}},
                                settings=Settings())
    ov.hotkey = SimpleNamespace(sync=lambda *a: None)
    ov.badges = SimpleNamespace(update_from=lambda *a: None)
    ov.champ = SimpleNamespace(update_from=lambda *a: None)
    ov.autoshot = SimpleNamespace(tick=lambda *a: None)
    ov.panel = SimpleNamespace(
        owns_foreground=lambda: False, typing_source=lambda: None, update_from=lambda *a: None,
        auto_hide=lambda *a: None, isVisible=lambda: shown[0], place=lambda *a, **k: None,
        anchor=lambda r, in_client=False: (r.right - 60, r.top + 114),
        hide=lambda: shown.__setitem__(0, False), show=lambda: shown.__setitem__(0, True))
    ov._tick()
    assert shown[0] and seen == [5]
    now[0] += 1
    ov._tick()
    assert not shown[0]
    cover[0] = 0
    ov._tick()
    assert shown[0]
