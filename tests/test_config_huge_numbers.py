"""设置文件里几百位的整数不能让启动抛 OverflowError：收回范围或回到默认值。"""
from lolhex.config import Settings, _RANGES


def test_huge_integers_are_clamped(tmp_path):
    path = tmp_path / "config.json"
    big = "9" * 350
    path.write_text('{"scan_interval_ms": %s, "fallback_scan_s": -%s}' % (big, big), encoding="utf-8")
    s = Settings.load(path)
    if "scan_interval_ms" in _RANGES:
        assert s.scan_interval_ms == _RANGES["scan_interval_ms"][1]
    if "fallback_scan_s" in _RANGES:
        assert s.fallback_scan_s == _RANGES["fallback_scan_s"][0]


def test_huge_integer_without_range_falls_back_to_default(tmp_path):
    path = tmp_path / "config.json"
    names = [n for n, v in vars(Settings()).items()
             if type(v) is float and n not in _RANGES]
    if not names:
        return
    path.write_text('{"%s": %s}' % (names[0], "9" * 350), encoding="utf-8")
    assert getattr(Settings.load(path), names[0]) == getattr(Settings(), names[0])
