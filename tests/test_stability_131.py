"""1.3.1：可忽略的底层异常不报闪退；名字匹配出错按没认出；识别异常去重、内存不够时退避。"""
import logging

import pytest

from lolhex import crashlog
from lolhex.vision import matcher as matcher_mod
from lolhex.vision.matcher import NameMatcher

COM = ("Windows fatal exception: code 0x8001010d\n\nCurrent thread 0x00001a2c (most recent call first):\n"
       "  File \"lolhex\\ui\\overlay.py\", line 1449 in run\n\nThread 0x00002b10:\n  File \"threading.py\", line 359 in wait\n")
AV = "Windows fatal exception: access violation\n\nCurrent thread 0x0000 (most recent call first):\n  File \"x.py\", line 1\n"


def test_com_callout_rejection_is_not_reported_as_a_crash(caplog):
    with caplog.at_level(logging.INFO):
        crashlog.report((COM * 2).encode())
    assert "可能已闪退" not in caplog.text
    assert "2 次可忽略的底层异常（0x8001010d）" in caplog.text
    assert all(r.levelno == logging.INFO for r in caplog.records)


ABORT = "Fatal Python error: Aborted\n\nCurrent thread 0x0000 (most recent call first):\n  File \"x.py\", line 1\n"


@pytest.mark.parametrize("text", [COM + AV, AV, COM + ABORT, "  File \"numpy\\core.py\", line 3 in <module>\n"])
def test_other_records_still_warn(caplog, text):
    with caplog.at_level(logging.INFO):
        crashlog.report(text.encode())
    assert "可能已闪退" in caplog.text


def test_long_record_keeps_the_head_and_the_tail(caplog):
    body = "".join(f"  File \"m{i}.py\", line {i} in f\n" for i in range(400))
    with caplog.at_level(logging.INFO):
        crashlog.report((AV + body + "END-OF-RECORD\n").encode())
    assert "access violation" in caplog.text and "END-OF-RECORD" in caplog.text and "中间省略" in caplog.text


def test_empty_record_says_nothing(caplog):
    with caplog.at_level(logging.INFO):
        crashlog.report(b"  \n")
    assert not caplog.records


def test_enable_uses_the_filter(tmp_path, caplog):
    (tmp_path / "crash.log").write_text(COM, encoding="utf-8")
    with caplog.at_level(logging.INFO):
        crashlog.enable(tmp_path)
    try:
        assert "不是闪退" in caplog.text and "可能已闪退" not in caplog.text
    finally:
        import faulthandler
        faulthandler.disable()
        crashlog._file.close()
        crashlog._file = None


def test_matcher_failure_counts_as_no_match(monkeypatch, caplog):
    m = NameMatcher({"1": "连锁反应", "2": "喂呜喂呜"})

    def boom(*a, **k):
        raise TypeError("unsupported operand type(s) for -: 'float' and 'NoneType'")
    monkeypatch.setattr(matcher_mod.process, "extractOne", boom)
    monkeypatch.setattr(matcher_mod, "_failures", set())
    with caplog.at_level(logging.WARNING):
        assert m.match("连锁反") == (None, 0.0)
        assert m.match("喂呜喂") == (None, 0.0)
    assert caplog.text.count("名字匹配出错") == 1
    assert m.match("连锁反应") == ("1", 100.0)  # 完全一样不走 rapidfuzz


def test_rapidfuzz_implementation_is_reported():
    assert matcher_mod.implementation() in ("cpp", "python")


def _engine():
    from lolhex.engine import Engine
    return Engine.__new__(Engine)


def test_same_vision_error_logs_the_stack_once(caplog):
    eng = _engine()
    with caplog.at_level(logging.INFO):
        for _ in range(5):
            assert eng._vision_error(ValueError("坏了")) == 0.0
        eng._log_vision_errors()
    assert caplog.text.count("Traceback") <= 1 and caplog.text.count("识别异常\n") <= 1
    assert "ValueError: 坏了 5 次" in caplog.text


@pytest.mark.parametrize("err", [MemoryError(), RuntimeError("[ONNXRuntimeError] : 6 : RUNTIME_EXCEPTION : bad allocation"),
                                 RuntimeError("Unable to allocate 32.8 MiB for an array with shape (896, 1600, 3)")])
def test_memory_errors_back_off_longer_each_time(err):
    eng = _engine()
    waits = [eng._vision_error(err) for _ in range(6)]
    assert waits == [2.0, 5.0, 10.0, 30.0, 30.0, 30.0]
    eng._log_vision_errors()
    assert eng._vision_error(err) == 2.0  # 新的一局从头算
