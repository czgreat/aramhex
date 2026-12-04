"""1.3.1 整体复核修的问题。"""
import os
import threading

import numpy as np

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def test_vision_loop_survives_errors_outside_try(monkeypatch):
    """循环里 try 外面出错（例如换窗口大小时写不进校准文件），识别线程不退出，记一次异常后重新开始。"""
    from lolhex.engine import Engine
    eng = Engine.__new__(Engine)
    eng._stop = threading.Event()
    calls = []

    def run():
        calls.append(1)
        if len(calls) < 3:
            raise PermissionError("calibration.json 被占用")
        eng._stop.set()

    eng._vision_run = run
    monkeypatch.setattr(eng._stop, "wait", lambda s=None: None)
    t = threading.Thread(target=eng._vision_loop)
    t.start()
    t.join(5)
    assert not t.is_alive() and len(calls) == 3
    assert list(eng._vision_errors.values()) == [2]


def test_fallback_slows_late_even_unconfirmed(monkeypatch):
    from lolhex import cloud
    from lolhex.config import Settings
    from lolhex.engine import Engine
    eng = Engine.__new__(Engine)
    eng.settings = Settings()
    cfg = cloud._merge({})
    monkeypatch.setattr(cloud, "get", lambda: cfg)
    boot = eng.settings.bootstrap_interval_s * eng.settings.speed_factor
    assert eng._fallback_every(False, waited=10) == boot
    assert eng._fallback_every(False, waited=1000) == max(boot, eng.settings.fallback_late_s)
    off = cloud._merge({"features": {"late_unconfirmed": False}})
    monkeypatch.setattr(cloud, "get", lambda: off)
    assert eng._fallback_every(False, waited=1000) == boot


def test_champ_layer_paint_with_nothing(monkeypatch):
    from PySide6.QtWidgets import QApplication
    from lolhex.ui.overlay import ChampSelectLayer
    QApplication.instance() or QApplication([])
    layer = ChampSelectLayer()
    layer.cs = None
    layer.paintEvent(None)  # 以前局部变量 win 遮住模块，这里抛 UnboundLocalError
    layer.close()


def test_calibration_write_failure_is_logged_not_raised(tmp_path, monkeypatch, caplog):
    from lolhex.vision import detector as dmod
    from lolhex.vision.detector import AugmentDetector, Calibration
    det = AugmentDetector.__new__(AugmentDetector)
    det.calib_path = tmp_path / "calibration.json"
    det.calibration = Calibration.default(1920, 1080)
    det._layouts, det._spare, det._parked = {}, None, None
    monkeypatch.setattr(dmod, "atomic_write_text", lambda *a: (_ for _ in ()).throw(PermissionError("占用")))
    det._write_calibration()
    assert "写不进去" in caplog.text


def test_bgra_to_bgr_same_bytes():
    from lolhex.vision.capture import _bgra_to_bgr
    rng = np.random.default_rng(1)
    arr = rng.integers(0, 256, (37, 53, 4), dtype=np.uint8)
    out = _bgra_to_bgr(arr)
    assert out.flags["C_CONTIGUOUS"] and out.shape == (37, 53, 3)
    assert np.array_equal(out, arr[:, :, :3])
