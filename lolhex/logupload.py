"""帮助改善软件（1.1.1）：开发者在云控里点名某台电脑，才上传这台电脑的运行日志，用来查问题。

- 只在设置里「帮助改善软件」开着时才会上传（就是 send_usage，默认开）；关掉就不发匿名编号，也不上传。
- 云控 config.json：
      "logs": {"request": ["<匿名编号>", "<匿名编号>:<单号>"]}
  由官方模块发到官网，没有官方模块就不上传。
  列表里有本机的匿名编号才上传；同一条（编号或编号:单号）只传一次，要再传一次就换个单号。
- 远程详细日志（1.1.2）：云控 logs.verbose 里有本机（"<匿名编号>:<单号>"）时，这台电脑临时记详细日志
  （和 debug.txt 一样的 DEBUG 级别，但不自动截图），每个单号最多 VERBOSE_HOURS 小时，到时自动恢复；
  同样只在「帮助改善软件」开着时生效。之后用 logs.request 点名上传就能拿到细节。
- 只传最近的日志：默认最后 MAX_BYTES 字节，云控 logs.max_kb 可调（64–4096 KB）；aramhex.log 不够长时
  接着读上一个文件 aramhex.log.1。上传前去掉游戏账号名（名字#编号）、电脑用户名、计算机名。
"""

from __future__ import annotations

import base64
import gzip
import json
import logging
import os
import re
import threading
from pathlib import Path

import requests

from . import __version__, cloud, official, rank
from .config import app_home

log = logging.getLogger(__name__)
MAX_BYTES = 512 * 1024
MAX_PACKED = 760 * 1024  # 官网一次最多收 1 MiB；装进 JSON（base64）后约是压缩包的 4/3
VERBOSE_HOURS = 24
_lock = threading.Lock()
_expiry_lock = threading.Lock()  # 和上传用的 _lock 分开：上传卡在慢网时也不能挡住关详细日志
_expiry: threading.Timer | None = None  # 详细日志到点自动关：不等下次刷新云控（可能隔几个小时；无界面模式根本不刷新）


TICKET = re.compile(r"[0-9A-Za-z_-]{1,32}")  # 单号：和服务端同一个规则（字母、数字、_、-，最多 32 位）
GIVE_UP = {400, 403, 404, 413}  # 这几种重试也没用；其他失败（5xx、429、断网）下次刷新云控再试
MAX_TRIES = 5
_INVISIBLE = re.compile(r"[\u061c\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]")

# 只保留本程序固定诊断事件中的计数/单位，不把任意文本里的数字当作性能数据。
_DIAGNOSTIC_EVENT = re.compile(
    r"^(?:推荐状态发布|扫描诊断|这局认字|运行资源|OCR(?:整块|标题)耗时|运行环境)：")
_LOG_HEADER = re.compile(
    r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} "
    r"(?:DEBUG|INFO|WARNING|ERROR|CRITICAL) lolhex(?:\.[a-z_]+)*: ")
_DIAGNOSTIC_NUMBER = re.compile(
    r"(?:\b(?:scan|observation|capture|work|after|total|frame_age)|文本行|输入|逻辑核|"
    r"可用/总内存|标题间隔|启动扫描间隔|已运行|本程序内存|系统可用/总内存|总计|等待锁|检测|认字)="
    r"\d+(?:\.\d+)?(?:/\d+)?(?:x\d+)?(?:ms|MB|毫秒|秒|小时)?(?=\s|[；;）)\r\n]|$)"
    r"|(?:标题条|整块扫描|标题OCR|平均) \d+(?:\.\d+)?(?=\s*(?:次|毫秒))"
    r"|(?<=CPU )\d+(?=）)"
    r"|(?<=峰值)\d+(?=MB)"
    r"|(?<=私有)\d+(?=MB)")


def _redact_names(text: str, patterns: list[re.Pattern]) -> str:
    for pattern in patterns:
        text = pattern.sub("<已去掉>", text)
    return text


def _redact_line(line: str, patterns: list[re.Pattern]) -> str:
    header = _LOG_HEADER.match(line)
    prefix = header.group() if header else ""
    message = line[len(prefix):]
    event = _DIAGNOSTIC_EVENT.match(message)
    if not event:
        return prefix + _redact_names(message, patterns)
    # 数字原样拷贝，其余仍脱敏；不用可与用户名字相撞的临时占位符。
    parts, end = [prefix, event.group()], event.end()
    for match in _DIAGNOSTIC_NUMBER.finditer(message, end):
        parts.extend((_redact_names(message[end:match.start()], patterns), match.group()))
        end = match.end()
    parts.append(_redact_names(message[end:], patterns))
    return "".join(parts)


def _tickets(cfg: dict, install_id: str) -> list[str]:
    req = ((cfg or {}).get("logs") or {}).get("request") or []
    out = []
    for e in req:
        if not isinstance(e, str):
            continue
        if e == install_id:
            out.append(e)
        elif e.startswith(install_id + ":") and TICKET.fullmatch(e.partition(":")[2]):
            out.append(e)
    return list(dict.fromkeys(out))


def apply_verbose(settings, cfg: dict, now: float | None = None) -> bool:
    """按云控 logs.verbose 打开 / 关掉本机的详细日志；返回现在是否在记详细日志。debug.txt 开着时一直详细。"""
    import time
    now = time.time() if now is None else now
    entries = ((cfg or {}).get("logs") or {}).get("verbose") or []
    active = None
    ends = []
    with settings._lock:
        history = settings.extra.get("verbose_seen")
        old = history if isinstance(history, dict) else {}
        seen = dict(old)
        mine = set()
        if settings.send_usage and settings.install_id:
            for e in entries:
                if isinstance(e, str) and e.startswith(settings.install_id + ":") and TICKET.fullmatch(e.partition(":")[2]):
                    mine.add(e)
                    first = seen.get(e)
                    if not isinstance(first, (int, float)):
                        first = seen[e] = now
                    if now - first < VERBOSE_HOURS * 3600:
                        active = e
                        ends.append(first + VERBOSE_HOURS * 3600)
        dirty = seen != old
        if dirty:
            # 云控里还列着的本机单号都留着；其余只留最近 20 条。
            rest = [k for k in seen if k not in mine][-20:]
            settings.extra["verbose_seen"] = {k: v for k, v in seen.items() if k in mine or k in rest}
        verbose = bool(active) or bool(getattr(settings, "debug_mode", False))
    if dirty:
        settings.save()
    _arm(settings, min(ends) - now + 1 if ends else None)
    root = logging.getLogger()
    level = logging.DEBUG if verbose else logging.INFO
    if root.level != level:
        root.setLevel(level)
        if active:
            log.info("按官网配置暂时记录详细日志，方便查问题（%s，最多 %d 小时，不截图）", active.partition(":")[2], VERBOSE_HOURS)
        elif not verbose:
            log.info("详细日志已结束，恢复普通日志")
    return verbose


def _arm(settings, delay: float | None) -> None:
    """delay 秒后按当前云控重算一次（到期就恢复普通日志）；None 表示不用等。"""
    global _expiry
    with _expiry_lock:
        if _expiry is not None:
            _expiry.cancel()
            _expiry = None
        if delay is not None:
            _expiry = threading.Timer(max(1.0, delay), lambda: apply_verbose(settings, cloud.get()))
            _expiry.daemon = True
            _expiry.start()


def redact(text: str, riot_id: str = "") -> str:
    """去掉日志里能认出人的东西：游戏账号名、Windows 用户名（含路径里的）、计算机名。"""
    text = _INVISIBLE.sub("", text)
    rid = rank.normalize(_INVISIBLE.sub("", riot_id or ""))
    name, separator, tag = rid.rpartition("#")
    names = [rid, name]
    for var in ("USERNAME", "USER", "COMPUTERNAME", "USERDOMAIN"):
        v = os.environ.get(var) or ""
        if len(v) >= 2:
            names.append(v)
    try:
        names.append(Path.home().name)
    except (OSError, RuntimeError):
        pass
    # 用户文件夹名可以带空格：一直到下一个 \ / 引号 或行尾
    text = re.sub(r"(?i)([A-Z]:[\\/]+(?:Users|Documents and Settings)[\\/]+)[^\\/\"'\r\n：]+", r"\1<用户>", text)
    text = re.sub(r"(/(?:home|Users)/)[^/\"'\r\n]+", r"\1<用户>", text)
    if separator:
        known_account = re.escape(name) + r"[ \t]*[#＃][ \t]*" + re.escape(tag)
        text = re.sub(known_account, "<游戏账号>", text, flags=re.I)
    # 名字#编号 这种写法（别人的游戏账号也可能出现在日志里）
    text = re.sub(r"[^\s#＃：:，,（()）\[\]\"'<>]{1,16}[#＃][0-9A-Za-z]{3,5}(?![0-9A-Za-z])", "<游戏账号>", text)
    patterns = []
    for name in sorted({n for n in names if n and len(n) >= 2}, key=len, reverse=True):
        # ASCII 名称只匹配完整标识，Win/78 不应破坏 Windows/178ms；中文周围常没有空格。
        pattern = re.escape(name)
        if name.isascii():
            pattern = r"(?<![A-Za-z0-9_])" + pattern + r"(?![A-Za-z0-9_])"
        patterns.append(re.compile(pattern, re.I))
    return "".join(_redact_line(line, patterns) for line in text.splitlines(keepends=True))


def _read_recent(folder, limit: int) -> bytes:
    """最近 limit 字节日志：先取 aramhex.log 结尾，不够再从 aramhex.log.1 结尾补在前面。"""
    data = _read_tail(folder / "aramhex.log", limit)
    rest = limit - len(data)
    older = folder / "aramhex.log.1"
    if rest > 4096 and older.is_file():
        try:
            data = _read_tail(older, rest) + data
        except OSError:
            pass
    return data


def _limit(cfg: dict) -> int:
    kb = ((cfg or {}).get("logs") or {}).get("max_kb")
    if isinstance(kb, bool) or not isinstance(kb, (int, float)):
        return MAX_BYTES
    return int(max(64, min(4096, kb))) * 1024


def _read_tail(path, limit: int) -> bytes:
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        start = max(0, size - limit)
        f.seek(max(0, start - 1))
        previous = f.read(1) if start else b"\n"
        data = f.read(size - start)
    if previous != b"\n":  # 开头可能只有半行
        data = data.partition(b"\n")[2]
    # 文件仍在写入时，快照末尾也可能只有半行。
    return data[:data.rfind(b"\n") + 1]


def _pack(raw: bytes) -> bytes:
    """压缩；装进请求后超过上限就只留后一半（日志越新越有用）。"""
    body = gzip.compress(raw)
    while len(body) > MAX_PACKED and raw:
        raw = raw[len(raw) // 2:].split(b"\n", 1)[-1]
        body = gzip.compress(raw)
    return body


def _message(install_id: str, ticket: str, body: bytes) -> bytes:
    return json.dumps({"id": install_id, "ticket": ticket, "version": __version__,
                       "gzip": base64.b64encode(body).decode("ascii")}, separators=(",", ":")).encode("ascii")


def _upload_history(settings) -> tuple[list, dict]:
    sent = settings.extra.get("logs_sent")
    tries = settings.extra.get("logs_tries")
    return list(sent) if isinstance(sent, list) else [], dict(tries) if isinstance(tries, dict) else {}


def maybe_upload(settings, cfg: dict, timeout: float = 30) -> list[str]:
    """云控点名了本机就上传日志；返回这次传成功的单号。不在主线程调用。"""
    if not official.available() or not _lock.acquire(blocking=False):
        return []
    done = []
    try:
        with settings._lock:
            install_id = settings.install_id
            if not settings.send_usage or not install_id:
                return []
            sent, tries = _upload_history(settings)
        # 对局后才执行的任务可能带着旧配置。新点名留给新任务，撤回的不用读日志。
        current = cloud.get()
        active = set(_tickets(current, install_id))
        todo = [t for t in _tickets(cfg, install_id)
                if t in active and t not in sent and int(tries.get(t) or 0) < MAX_TRIES]
        if not todo:
            return []
        try:
            limit = min(_limit(cfg), _limit(current))
            text = _read_recent(app_home(), limit).decode("utf-8", "replace")
        except OSError as e:
            log.info("读不到日志，不上传：%s", e)
            return []
        raw = redact(text, settings.riot_id).encode("utf-8")
        if len(raw) > limit:
            start = len(raw) - limit
            raw = raw[start:] if raw[start - 1:start] == b"\n" else raw[start:].partition(b"\n")[2]
        if not raw:
            return []
        body = _pack(raw)
        failed = {}
        for t in todo:
            payload = _message(install_id, t.partition(":")[2], body)
            # 准备内容或发送上一单时可能又刷新了配置。超出新上限就等下次重做。
            current = cloud.get()
            if len(raw) > _limit(current):
                break
            if t not in _tickets(current, install_id):
                continue
            sites = cloud.assistant_sites("logs", current)
            with settings._lock:
                if not settings.send_usage or settings.install_id != install_id:
                    break
            try:
                r = official.resource("logs", "", sites, method="POST", timeout=timeout, body=payload)
            except requests.RequestException as e:
                log.info("上传日志失败（下次再试）：%s", e)
                failed[t] = int(tries.get(t) or 0) + 1
                break
            if r.status_code in (200, 201, 204, 409):  # 409：服务器已经收过这一份
                done.append(t)
                log.info("已按开发者请求上传运行日志（%d KB，已去掉账号名和电脑用户名）", len(body) // 1024)
            elif r.status_code in GIVE_UP:
                log.info("上传日志被拒（%s），不再重试这一份", r.status_code)
                done.append(t)
            else:
                log.info("上传日志失败（%s），下次再试", r.status_code)
                failed[t] = int(tries.get(t) or 0) + 1
        if done or failed:
            with settings._lock:  # 界面线程也会改设置、存设置
                sent, tries = _upload_history(settings)
                sent.extend(ticket for ticket in done if ticket not in sent)
                for ticket in sent:
                    if isinstance(ticket, str):
                        tries.pop(ticket, None)
                for ticket, count in failed.items():
                    if ticket not in sent:
                        tries[ticket] = max(int(tries.get(ticket) or 0), count)
                settings.extra["logs_sent"] = sent[-20:]
                settings.extra["logs_tries"] = tries
            settings.save()
    finally:
        _lock.release()
    return done
