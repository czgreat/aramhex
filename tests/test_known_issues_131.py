"""1.3.1 发版前把复核留下的已知问题改掉：统计数据两份一起换时回退、识别反复出错提醒、位置失效时多久兜底可调。"""
import threading
from pathlib import Path

import pytest

from conftest import make_dataset


def test_second_dataset_swap_failure_puts_the_first_back(tmp_path, monkeypatch):
    """普通、活动两份数据一起换，活动那份换不了：普通那份也要换回去，硬盘上和内存里都还是换之前的。"""
    from lolhex.data import public
    bundled = tmp_path / "bundled"
    make_dataset(bundled, seq=1)
    root = tmp_path / "data"
    make_dataset(root / "public", seq=2)
    store = public.PublicStore(root, bundled=bundled, base_url=[])
    assert store.dataset.seq == 2
    make_dataset(root / "public-pending", snapshot_at="2026-10-20T00:00:00+08:00", seq=3)
    make_dataset(root / "public-event-pending", snapshot_at="2026-10-20T00:00:00+08:00", seq=3)

    rename = Path.rename

    def flaky(self, target):
        if self.name == "public-event-pending":
            raise PermissionError("被占用")
        return rename(self, target)
    monkeypatch.setattr(Path, "rename", flaky)

    with pytest.raises(OSError):
        store._activate_pending_data()
    assert store.dataset.seq == 2  # 内存里没换
    assert public.Dataset(root / "public", "downloaded").seq == 2  # 硬盘上也换回来了
    assert (root / "public-pending" / "latest.json").is_file()  # 暂存的留着，下次再换
    assert not list(root.glob("public.previous-*"))

    monkeypatch.setattr(Path, "rename", rename)
    assert store._activate_pending_data()  # 不再被占时照常换上
    assert store.dataset.seq == 3


def _engine():
    from lolhex.engine import Engine
    eng = Engine.__new__(Engine)
    eng._lock = threading.Lock()
    eng.state = {"vision": {"status": "idle", "calibrated": False, "last_scan": None, "blank": False}}
    return eng


def test_repeated_vision_restarts_are_flagged_once(monkeypatch, caplog):
    from lolhex import engine as emod
    clock = [1000.0]
    monkeypatch.setattr(emod.time, "monotonic", lambda: clock[0])
    eng = _engine()
    eng._note_vision_restart()
    clock[0] += 700  # 隔得久的不算
    eng._note_vision_restart()
    eng._note_vision_restart()
    assert not eng.state["vision"].get("failing")
    eng._note_vision_restart()  # 10 分钟里第 3 次
    assert eng.state["vision"]["failing"] is True
    eng._note_vision_restart()
    assert caplog.text.count("出错重来") == 1  # 只标一次


def test_vision_loop_flags_repeated_failures(monkeypatch):
    eng = _engine()
    eng._stop = threading.Event()
    calls = []

    def run():
        calls.append(1)
        if len(calls) <= 3:
            raise PermissionError("calibration.json 被占用")
        eng._stop.set()

    eng._vision_run = run
    monkeypatch.setattr(eng._stop, "wait", lambda s=None: None)
    eng._vision_loop()
    assert len(calls) == 4 and eng.state["vision"]["failing"] is True


def test_known_positions_blind_window_is_its_own_setting(monkeypatch):
    from lolhex import cloud
    from lolhex.config import Settings
    from lolhex.engine import Engine
    eng = Engine.__new__(Engine)
    eng.settings = Settings()
    cfg = cloud._merge({})
    monkeypatch.setattr(cloud, "get", lambda: cfg)
    s = eng.settings
    blind = float(max(s.fallback_scan_s, s.fallback_proven_s))
    late = max(float(min(s.fallback_scan_s, s.fallback_first_s)), float(s.fallback_late_s))
    assert s.fallback_known_after_s == 300  # 默认和以前一样
    assert eng._fallback_every(True, known=True, waited=299) == blind
    assert eng._fallback_every(True, known=True, waited=300) == late
    s.fallback_known_after_s = 60  # 云控调短
    assert eng._fallback_every(True, known=True, waited=61) == late
    assert eng._fallback_every(False, waited=61) == s.bootstrap_interval_s * s.speed_factor  # 没确认位置的不受影响


def test_known_after_setting_is_range_checked():
    from lolhex import cloudsettings
    from lolhex.config import _RANGES
    assert _RANGES["fallback_known_after_s"] == (30, 3600)
    assert "fallback_known_after_s" in cloudsettings.SPEC
