"""1.3.1：calibration.json 多存一种窗口大小认出过的位置，来回切两种分辨率不用重新找位置。"""
import json

from lolhex import cloud
from lolhex.vision.detector import AugmentDetector, Calibration
from lolhex.vision.matcher import NameMatcher


def _det(path):
    return AugmentDetector(NameMatcher({"1": "连锁反应"}), calib_path=path)


def _confirm(det, w, h, count=3):
    """模拟这个窗口大小上认出了 count 张卡（和整块扫描校准后一样存盘）。"""
    det.ensure_calibration(w, h)
    c = Calibration.default(w, h, count=count)
    c.guess = False
    det.calibration = c
    det._save_calibration()
    return c


def test_switching_back_uses_the_saved_positions(tmp_path):
    path = tmp_path / "calibration.json"
    det = _det(path)
    fhd3 = _confirm(det, 1920, 1080)
    fhd4 = _confirm(det, 1920, 1080, count=4)
    qhd = _confirm(det, 2560, 1440)
    d = json.loads(path.read_text(encoding="utf-8"))
    assert tuple(d["size"]) == (2560, 1440) and tuple(d["previous"]["size"]) == (1920, 1080)

    det.ensure_calibration(1920, 1080)
    assert det.calibration.boxes == fhd4.boxes and not det.calibration.guess  # 最近认出的那份
    assert det.confirmed_for(1920, 1080) and det.layouts_known(1920, 1080)
    assert det._layouts[3].boxes == fhd3.boxes

    det.ensure_calibration(2560, 1440)  # 再换回来：2K 那份也还在
    assert det.calibration.boxes == qhd.boxes and det.confirmed_for(2560, 1440)


def test_previous_survives_a_restart(tmp_path):
    path = tmp_path / "calibration.json"
    det = _det(path)
    fhd = _confirm(det, 1920, 1080)
    _confirm(det, 2560, 1440)
    again = _det(path)
    assert tuple(again.calibration.size) == (2560, 1440)
    again.ensure_calibration(1920, 1080)
    assert again.calibration.boxes == fhd.boxes and again.confirmed_for(1920, 1080)


def test_only_two_sizes_are_kept(tmp_path):
    det = _det(tmp_path / "calibration.json")
    _confirm(det, 1920, 1080)
    _confirm(det, 2560, 1440)
    _confirm(det, 1600, 900)
    det.ensure_calibration(1920, 1080)
    assert det.calibration.guess  # 最早那种丢了，重新找位置
    det.ensure_calibration(1600, 900)
    assert not det.calibration.guess


def test_unconfirmed_default_positions_are_not_kept(tmp_path):
    det = _det(tmp_path / "calibration.json")
    fhd = _confirm(det, 1920, 1080)
    det.ensure_calibration(2560, 1440)  # 2K 还没认出过
    det.ensure_calibration(1600, 900)
    det.ensure_calibration(1920, 1080)
    assert det.calibration.boxes == fhd.boxes and not det.calibration.guess


def test_cloud_switch_restores_the_old_behaviour(tmp_path, monkeypatch):
    real = cloud.feature
    monkeypatch.setattr(cloud, "feature", lambda n, d=True: False if n == "size_memory" else real(n, d))
    det = _det(tmp_path / "calibration.json")
    _confirm(det, 1920, 1080)
    _confirm(det, 2560, 1440)
    det.ensure_calibration(1920, 1080)
    assert det.calibration.guess


def test_old_files_and_broken_previous_still_load(tmp_path):
    path = tmp_path / "calibration.json"
    c = Calibration.default(1920, 1080)
    path.write_text(json.dumps({"boxes": c.boxes, "size": c.size}), encoding="utf-8")  # 1.1.9 的格式
    assert _det(path).calibration.boxes == c.boxes
    path.write_text(json.dumps({"boxes": c.boxes, "size": c.size, "previous": {"boxes": "x"}}), encoding="utf-8")
    det = _det(path)
    assert det.calibration.boxes == c.boxes and det._spare is None


def test_reset_forgets_both_sizes(tmp_path):
    det = _det(tmp_path / "calibration.json")
    _confirm(det, 1920, 1080)
    _confirm(det, 2560, 1440)
    det.reset_calibration()
    det.ensure_calibration(1920, 1080)
    assert det.calibration.guess


def test_passing_through_an_unknown_size_keeps_previous(tmp_path):
    """切分辨率中途经过一个没认出过的大小（临时窗口）：previous 不能被顶掉。"""
    det = _det(tmp_path / "calibration.json")
    fhd = _confirm(det, 1920, 1080)
    qhd = _confirm(det, 2560, 1440)
    det.ensure_calibration(1280, 720)
    det.ensure_calibration(1920, 1080)
    assert det.calibration.boxes == fhd.boxes and not det.calibration.guess
    det.ensure_calibration(1280, 720)
    det.ensure_calibration(2560, 1440)
    assert det.calibration.boxes == qhd.boxes and not det.calibration.guess


def test_leaving_and_coming_back_before_the_new_size_is_found(tmp_path):
    det = _det(tmp_path / "calibration.json")
    _confirm(det, 1920, 1080)
    qhd = _confirm(det, 2560, 1440)
    det.ensure_calibration(1600, 900)  # 还没认出
    det.ensure_calibration(2560, 1440)
    assert det.calibration.boxes == qhd.boxes and not det.calibration.guess
    det.ensure_calibration(1920, 1080)  # previous 也还在
    assert not det.calibration.guess


def test_four_choice_off_uses_the_saved_three_card_positions(tmp_path, monkeypatch):
    det = _det(tmp_path / "calibration.json")
    fhd3 = _confirm(det, 1920, 1080)
    _confirm(det, 1920, 1080, count=4)
    _confirm(det, 2560, 1440)
    real = cloud.feature
    monkeypatch.setattr(cloud, "feature", lambda n, d=True: False if n == "four_choice" else real(n, d))
    det.ensure_calibration(1920, 1080)
    assert det.calibration.boxes == fhd3.boxes and not det.calibration.guess


def test_four_choice_off_without_three_keeps_the_saved_size(tmp_path, monkeypatch):
    det = _det(tmp_path / "calibration.json")
    _confirm(det, 1920, 1080, count=4)
    _confirm(det, 2560, 1440)
    real = cloud.feature
    monkeypatch.setattr(cloud, "feature", lambda n, d=True: False if n == "four_choice" else real(n, d))
    det.ensure_calibration(1920, 1080)
    assert det.calibration.guess and det.calibration.count == 3
    monkeypatch.setattr(cloud, "feature", real)
    det.ensure_calibration(2560, 1440)
    det.ensure_calibration(1920, 1080)
    assert not det.calibration.guess and det.calibration.count == 4  # 没被白白丢掉
