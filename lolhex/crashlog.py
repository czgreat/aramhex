"""原生崩溃记录：闪退时 Python 日志来不及写，由 faulthandler 把各线程调用栈写进 crash.log。

下次启动时转进普通日志（点名上传只收普通日志，上传前统一脱敏），然后清空。
Windows 上被库自己处理掉的底层异常也可能留下记录，所以这里只说“记录到”，不直接等于闪退。
这种异常可能反复出现，而 faulthandler 不管文件多大，所以由界面定时器顺带查大小，超过上限就停止记录。
"""

from __future__ import annotations

import faulthandler
import logging
import os
import re
from pathlib import Path

log = logging.getLogger(__name__)
MAX_BYTES = 4000
HEAD_BYTES = 1200  # 读太长时开头留这么多（异常代码、当前线程），其余从末尾取
# 被系统或库自己处理掉、不会让进程退出的 Windows 异常代码。只记录到这些时不说“可能已闪退”。
# 0x8001010d：RPC_E_CANTCALLOUT_ININPUTSYNCCALL，界面线程处理输入同步消息时 COM 外呼被拒，调用方会收到错误码
BENIGN_CODES = frozenset({0x8001010D})
_CODE = re.compile(r"Windows fatal exception: (?:code (0x[0-9a-fA-F]+)|([a-z][a-z ]+))")
MAX_FILE_BYTES = 1024 * 1024
_file = None  # 进程结束前一直开着：崩溃时 faulthandler 直接往这个句柄写


def enable(home: Path) -> None:
    global _file
    path = Path(home) / "crash.log"
    try:
        if path.exists():
            report(path.read_bytes())
        _file = open(path, "w", encoding="utf-8")
        faulthandler.enable(file=_file, all_threads=True)
    except (OSError, ValueError, RuntimeError) as e:
        log.info("崩溃记录没有打开：%s", e)


def report(raw: bytes) -> None:
    """把上次的记录写进日志。全是可忽略的异常代码时只记一行 INFO。"""
    text = raw.decode("utf-8", "replace").strip()
    if not text:
        return
    codes = _codes(text)
    # abort、Qt 致命错误写成 "Fatal Python error: ..."，不带 Windows 异常代码：有它就不能说"不是闪退"
    if codes and all(c in BENIGN_CODES for c in codes) and "Fatal Python error" not in text:
        log.info("上次运行记录到 %d 次可忽略的底层异常（%s），不是闪退",
                 len(codes), "、".join(sorted({f"0x{c:08x}" for c in codes})))
        return
    log.warning("上次运行记录到底层异常（可能已闪退）：\n%s", _clip(text))


def _codes(text: str) -> list[int | str]:
    """各条记录的异常代码；不是数字的（如 access violation）原样返回，算不可忽略。"""
    return [int(code, 16) if code else name.strip() for code, name in _CODE.findall(text)]


def _clip(text: str) -> str:
    """太长时留开头（异常代码、当前线程）和末尾，去掉中间。"""
    raw = text.encode("utf-8")
    if len(raw) <= MAX_BYTES:
        return text
    head = raw[:HEAD_BYTES].decode("utf-8", "ignore")
    tail = raw[-(MAX_BYTES - HEAD_BYTES):].decode("utf-8", "ignore")
    return f"{head}\n…（中间省略 {len(raw) - MAX_BYTES} 字节）…\n{tail}"


def enforce_limit() -> None:
    global _file
    if _file is None:
        return
    try:
        if os.fstat(_file.fileno()).st_size <= MAX_FILE_BYTES:
            return
        faulthandler.disable()
        _file.close()
    except (OSError, ValueError) as e:
        log.info("崩溃记录没有关掉：%s", e)
    _file = None
    log.warning("底层异常记录超过 %d 字节，这次运行不再记录", MAX_FILE_BYTES)
