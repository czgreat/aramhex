"""增量更新：只下载新版本里变了的几个文件（通常是程序本体和内置数据，约 10–20MB），不用重下完整安装包。

发版时 GitHub Actions 把新版本的文件清单和"会变的文件"推到本仓库的 updates 分支：
    manifest.json        {"schema_version": 1, "version", "encoding": "gzip", "files": {相对路径: {sha256, size}},
                          "patchable": [相对路径]}
    files/<相对路径>.gz   patchable 里的文件（AramHex.exe、_internal/base_library.zip、_internal/lolhex/**）的 gzip 压缩版。
                          jsDelivr 不给下 .exe（403），压缩后就可以；SHA-256 校验的是解压后的原文件。
    files/<相对路径>      原文件，给 1.0.3（只认原文件）从 GitHub 下载用
    pack/pack-*.zip      整包（1.3.2），清单的 packs 写大小、SHA-256、包里的文件，见 choose_pack
下载顺序（1.3.1）：官网 → 云控配置的备用地址 → GitHub。官网能连上、测速不低于最快线路的一半就用官网
（官网流量免费，备用线路要花钱）。1.1.7 起不再用 jsDelivr。只有官方安装包会自动更新，见 official.py。
1.3.2：清单先问官网；压缩后小于 update.small_kb 的文件先走官网，大文件测速、按 update.prefer 排；
同一条线路复用连接，断了接着下（Range）。update.mode="pack" 时先下一个整包，下不了再逐个文件下。

程序这边：
1. 读清单，确认版本号就是要更新到的版本（jsDelivr 有缓存，旧清单就换下一个地址）；
2. 和本机文件逐个比 SHA-256。变了的文件都在 patchable 里就能增量更新；
   第三方库也变了（例如升级 Qt）就不行，退回下载完整安装包；
3. 下载变了的文件到每次更新独用的暂存目录，逐个校验；
4. 助手退出后，由一个 PowerShell 小脚本替换文件：先把旧文件挪到 _update_old，任何一步失败就全部挪回去，
   最后重新打开助手。安装版和便携版都能用（程序目录都在用户目录下，不需要管理员权限）。
"""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote

import requests

from . import GITHUB_REPO, cloud, official
from .config import program_dir

log = logging.getLogger(__name__)
BRANCH = "updates"


def tag_for(version: str) -> str:
    """发版时给这一版的增量更新文件打的 tag。按 tag 取不受分支缓存影响，所以下载一律按 tag。"""
    return f"updates-v{version}"


def official_sources(version: str) -> list[str]:
    """增量更新目录，与网页入口分开选路。"""
    return [u.rstrip("/") for u in official.urls("update", cloud.assistant_sites("update"), version)]


def mirror_sources(version: str) -> list[str]:
    """云控 mirrors.update 里的备用线路（和官网重复的去掉）。"""
    site = official_sources(version)
    extra = [u.replace("{version}", version).rstrip("/") for u in cloud.mirrors("update")]
    return [u for u in dict.fromkeys(extra) if u not in site]


def preferred_sources(version: str) -> list[str]:
    """云控指定先走的那组线路（update.prefer）。official_first 关掉时没有指定，只按速度排（1.3.0）。"""
    if not cloud.feature("official_first"):
        return []
    if cloud.update_prefer() == "mirrors":
        return mirror_sources(version) or official_sources(version)
    return official_sources(version)


def sources_for(version: str) -> list[str]:
    if cloud.single_site("update"):
        return official_sources(version)
    tag = tag_for(version)
    extra = mirror_sources(version)
    site = official_sources(version)
    # 云控 features.official_first=false 退回 1.3.0：备用线路排在官网前面，测速只按速度排；
    # 开着时 update.prefer 指定的那组排第一（默认官网，可以改成 mirrors，比如 123 直链）
    mine = preferred_sources(version)
    first = (extra + site) if not mine or mine == extra else (site + extra)
    return (first + [f"https://raw.githubusercontent.com/{GITHUB_REPO}/{tag}"]
            # 分支地址兜底（1.0.3 发布时还没有 tag）；清单版本对不上会被跳过
            + [f"https://raw.githubusercontent.com/{GITHUB_REPO}/{BRANCH}"])


def manifest_sources(version: str) -> list[str]:
    """1.3.2：清单先问官网。清单只有几十 KB，官网上的总是最新的；123 没及时同步时也不会读到旧清单。
    云控 features.check_official_first=false 退回 1.3.1：清单和文件用同一个顺序。"""
    order = sources_for(version)
    if not cloud.feature("check_official_first"):
        return order
    site = official_sources(version)
    return [s for s in order if s in site] + [s for s in order if s not in site]


SOURCES = sources_for("0")  # 只用作默认值的形状；实际按要更新到的版本取 sources_for(version)
# 会随我们发版变化的文件；其余都是第三方库（Qt、OpenCV、识别模型……），变了就要完整安装包
EXE = "AramHex.exe"
PATCHABLE_PREFIXES = ("AramHex.exe", "_internal/base_library.zip", "_internal/lolhex/")
LOCAL_MARKERS = {"debug.txt", "portable.txt"}  # 程序旁的本机开关，各台电脑不一样，不算程序文件
STAGING, BACKUP = "_update_new", "_update_old"  # STAGING 是旧更新器的目录
STAGE_ROOT = "_update_stage"
SETUP_BACKUP = "_setup_old"
SETUP_RETIRED = ("_setup_old.retired", "_setup_old.retired2", "_setup_old/retired")
# 安装、卸载、增量换文件共用的事务锁：程序目录里的这个文件，谁独占打开谁持有（LolHex.iss 的 TransactionLock）。
# 以前是全机共用的 Global\ 互斥体，别的本机用户能抢先占住、让这里的安装和更新超时；改成目录里的文件后，
# 只有能写这个目录的人才能占，不同目录（别的用户、便携版）互不等待，同一目录换什么写法都是同一把锁，
# 进程被强行结束时系统自动关掉句柄、锁随之释放
TRANSACTION_LOCK = ".aramhex-install.lock"
MAX_PATH_LEN = 259  # Windows PowerShell 5.1 挪文件不支持更长的路径（MAX_PATH 260 含结尾的 0）
APPLY_MUTEX = "AramHexApplyUpdate"  # 和 packaging/LolHex.iss 里的 ApplyMutex 一致
# 1.3.1：命名互斥体默认只在本会话可见；再占一个 Global\ 的，另一个会话（远程桌面、切换用户）里的安装器也会等
APPLY_MUTEX_GLOBAL = "Global\\" + APPLY_MUTEX
ROLLBACK_INCOMPLETE = "update-rollback-incomplete.txt"  # 有这个文件就说明旧文件没全部还原，_update_old 不能删
UPDATE_INTERRUPTED = "Incremental update did not finish."
UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\{1107079E-6C48-46FD-938D-04B1C3EA9A72}_is1"


class NotWritable(Exception):
    """软件所在的文件夹不能写入（比如装在 Program Files）：增量更新放不了文件，只能手动下载安装。"""


class NeedFullInstall(Exception):
    """这次更新不能增量完成（第三方库变了、清单拿不到等），要下载完整安装包。"""


class IncompleteRollback(NeedFullInstall):
    """保留未完成回滚的备份，交由完整安装恢复。"""


class PathTooLong(Exception):
    """安装目录太深：暂存、备份目录里的路径会超过 Windows 的长度上限，换文件做不了，完整安装也一样。"""


@dataclass(frozen=True)
class PreparedPatch:
    root: Path
    version: str
    changed: list[str]
    stale: list[str]
    staging: Path
    before: dict[str, str | None]
    expected: dict[str, str]


def discard_prepared(prepared: PreparedPatch) -> None:
    shutil.rmtree(prepared.staging, ignore_errors=True)


# _internal 下的 VC++ 运行库是打包时从打包机的系统目录收进来的（1.0.0 的 msvcp140.dll 是 14.51），
# GitHub 的 Windows 构建机更新系统就会变；每个不到 1MB，也放进增量更新
VC_RUNTIME = {f"_internal/{n}" for n in ("msvcp140.dll", "msvcp140_1.dll", "msvcp140_2.dll",
                                         "vcruntime140.dll", "vcruntime140_1.dll")}


# 1.3.0 官方包新增，和 cv2/config-3.py 逐字节相同（固定 OpenCV 实际读哪一份配置）。
# 1.2.0 按清单的 patchable 判断，列进去老版本就能增量拿到
CV2_PIN = "_internal/cv2/config-3.13.py"
_CODE = (".dll", ".pyd", ".exe", ".py", ".pyc", ".zip", ".pth")


# 程序目录顶层的协议和第三方声明（安装版、便携版都带）。1.3.1 改了 NOTICE.md：不列进来，
# 1.3.0 按清单比较时会因为它要求完整安装包，发版生成清单时也会被 blockers 拦下
TEXT_FILES = {"NOTICE.md", "LICENSE"}


def is_patchable(rel: str) -> bool:
    # 第三方库的 *.dist-info/ 是安装记录（RECORD 等），每次重新 pip install 内容都会变，但不影响运行；
    # 一共只有约 0.3MB，也放进增量更新，免得因为它们就要重下完整安装包
    return (rel == PATCHABLE_PREFIXES[0] or rel == PATCHABLE_PREFIXES[1] or rel.startswith(PATCHABLE_PREFIXES[2])
            or ".dist-info/" in rel or rel.lower() in VC_RUNTIME or rel == CV2_PIN or rel in TEXT_FILES)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def build_manifest(root: Path, version: str) -> dict:
    """发版用：扫描打包好的程序目录，生成清单。"""
    root = Path(root)
    files = {}
    for p in sorted(root.rglob("*")):
        if p.is_file() and (rel := p.relative_to(root).as_posix()).lower() not in LOCAL_MARKERS:
            files[rel] = {"sha256": sha256_file(p), "size": p.stat().st_size}
    return {"schema_version": 1, "version": version, "files": files,
            "patchable": [rel for rel in files if is_patchable(rel)]}


def _relative_path(rel: str) -> str:
    """Only canonical POSIX paths; Windows also treats backslashes/drives as paths."""
    if (not isinstance(rel, str) or not rel or unquote(rel) != rel
            or any(c in rel for c in '\\:?#<>"|*') or any(ord(c) < 32 for c in rel)
            or any(part in ("", ".", "..") or part.endswith((" ", ".")) for part in rel.split("/"))
            or rel.split("/", 1)[0].lower() in (STAGING, BACKUP, STAGE_ROOT, SETUP_BACKUP, "_setup_new", *SETUP_RETIRED[:2],
                                                TRANSACTION_LOCK)):
        raise NeedFullInstall(f"更新清单里有不合法的路径：{rel!r}")
    return rel


def _contained_path(root: Path, rel: str) -> Path:
    """Check resolved paths as well, so an existing junction cannot redirect writes."""
    target = root / rel
    if not target.resolve().is_relative_to(root.resolve()):
        raise NeedFullInstall(f"更新文件路径超出目录：{rel!r}")
    return target


def check_manifest(m: dict, version: str) -> dict:
    if not isinstance(m, dict) or m.get("schema_version") != 1 or m.get("version") != version:
        raise NeedFullInstall(f"更新清单不是 {version} 的")
    files, patchable = m.get("files"), m.get("patchable")
    if not isinstance(files, dict) or not isinstance(patchable, list):
        raise NeedFullInstall("更新清单不完整")
    for rel, info in files.items():
        _relative_path(rel)
        if (not isinstance(info, dict) or type(info.get("size")) is not int or info["size"] < 0
                or not isinstance(info.get("sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", info["sha256"])):
            raise NeedFullInstall(f"更新清单里的文件校验信息不完整：{rel}")
    if any(not isinstance(rel, str) for rel in patchable) or not set(patchable) <= set(files):
        raise NeedFullInstall("更新清单不完整")
    packed = m.get("packed")
    if packed is not None and (not isinstance(packed, dict) or not set(packed) <= set(patchable)
                               or any(type(size) is not int or size <= 0 for size in packed.values())):
        raise NeedFullInstall("更新清单里的压缩文件大小不正确")
    return m


def fetch_manifest(version: str, sources=SOURCES, timeout: float = 15) -> tuple[dict, str]:
    """依次试每个地址，返回 (清单, 地址)。版本对不上（如 jsDelivr 缓存还是旧的）就换下一个。"""
    errors = []
    for base in sources:
        try:
            r = cloud.get_update(f"{base}/manifest.json", timeout=timeout)
            r.raise_for_status()
            return check_manifest(r.json(), version), base
        except (requests.RequestException, ValueError, NeedFullInstall) as e:
            errors.append(f"{base.split('/')[2]}：{e}")
    raise NeedFullInstall("拿不到更新清单：" + "；".join(errors))


def plan(manifest: dict, root: Path, *, before: dict | None = None) -> tuple[list[str], list[str]]:
    """和本机文件比较，返回 (要下载的文件, 要删掉的文件)。有第三方库变了就抛 NeedFullInstall。"""
    root = Path(root)
    check_manifest(manifest, manifest.get("version"))
    files, patchable = manifest["files"], set(manifest["patchable"])
    changed = []
    for rel, f in files.items():
        p = _contained_path(root, rel)
        present = p.is_file()
        same_size = present and p.stat().st_size == f["size"]
        digest = sha256_file(p) if present and (same_size or before is not None) else None
        if before is not None:
            before[rel] = digest
        if same_size and digest == f["sha256"]:
            continue
        if rel not in patchable:
            raise NeedFullInstall(f"{rel} 也变了，要用完整安装包")
        changed.append(rel)
    known = {os.path.normcase(rel) for rel in files}
    stale = [rel for p in (root / "_internal" / "lolhex").rglob("*")
             if p.is_file() and os.path.normcase(rel := p.relative_to(root).as_posix()) not in known]
    if before is not None:
        before.update((rel, sha256_file(_contained_path(root, rel))) for rel in stale)
    return changed, stale


def download(manifest: dict, changed: list[str], root: Path, sources=SOURCES, progress=None,
             timeout: float = 30, *, staging: Path | None = None, small_sources=None, small_limit: int = 0,
             sessions: dict | None = None) -> Path:
    """下载变了的文件，逐个校验 SHA-256。prepare 提供本次独用的空目录。
    1.3.2：压缩后小于 small_limit 字节的文件按 small_sources 的顺序下（官网在前），其余按 sources；
    同一条线路复用连接（sessions）；下到一半断了先在同一条线路接着下，换线路也接着下（.gz 各线路是同一份）。"""
    check_manifest(manifest, manifest.get("version"))
    legacy = staging is None
    staging = _contained_path(Path(root), STAGING) if legacy else staging
    for rel in changed:
        _relative_path(rel)
        if rel not in manifest["files"] or rel not in manifest["patchable"]:
            raise NeedFullInstall("更新文件不在可更新清单中")
        _contained_path(staging, rel)
    if legacy:
        shutil.rmtree(staging, ignore_errors=True)
    gz = manifest.get("encoding") == "gzip"
    packed = manifest.get("packed") or {}
    # 进度按实际要下载的字节算：有压缩版就按压缩后的大小（清单里有记录时）
    share = {rel: (packed.get(rel) if gz and packed.get(rel) else manifest["files"][rel]["size"]) for rel in changed}
    total = sum(share.values())
    finished = 0  # 已经下完的文件的字节数

    def report(n_in_file):
        if progress:
            progress(min(finished + n_in_file, total), total)
    big = list(sources)  # 线路失败后往后排，后面的文件先试别的线路
    small = list(small_sources) if small_sources else big
    own = sessions is None
    sessions = {} if own else sessions
    try:
        for rel in changed:
            want = manifest["files"][rel]
            out = _contained_path(staging, rel)
            out.parent.mkdir(parents=True, exist_ok=True)
            order = small if small_limit and share[rel] < small_limit else big
            done, errors = False, []
            # 优先下压缩版（.gz）：jsDelivr 不给下 .exe，压缩后也更小；没有压缩版的旧清单下原文件
            suffixes = [".gz", ""] if gz else [""]
            for base in list(order):
                answered = True
                for suffix in suffixes:
                    part = _partial(out, ".gz" if suffix else "")
                    tries = 0
                    restarted = False
                    while True:
                        before = _size(part)
                        got = [0]

                        def on_bytes(n):
                            got[0] += n
                            report(got[0])
                        try:
                            _fetch_to(f"{base}/files/{rel}{suffix}", out, want, gzipped=bool(suffix),
                                      max_raw=_raw_limit(want["size"], packed.get(rel) if suffix else None),
                                      timeout=timeout, on_bytes=on_bytes, session=_session(sessions, base),
                                      expect=(packed.get(rel) if suffix else want["size"]), restart=restarted)
                            done = True
                            break
                        except (requests.RequestException, ValueError, OSError, EOFError, zlib.error) as e:
                            errors.append(f"{base.split('/')[2]}{suffix}：{e}")
                            answered = _answered(e)
                            if before and not restarted and _resume_rejected(e):
                                # 旧断点可能来自别的线路；拼接失败不等于当前线路没有正确的完整文件。
                                restarted = True
                                continue  # 当前线路从头试，保留原断点给下一条线路
                            # 断在半路、这次又下到了新内容：同一条线路接着下，不从头来
                            if not answered and _size(part) > before and tries < RESUME_TRIES:
                                tries += 1
                                log.info("%s 下到 %d 字节断了，接着下（第 %d 次）", rel, _size(part), tries)
                                continue
                            break
                    if done or not answered:
                        break  # 连不上、超时：这条线路的原文件也不用试了，换下一条（下了一半的留着，下一条接着下）
                if done:
                    finished += share[rel]
                    break
                order.remove(base)
                order.append(base)
            for suffix in (".gz", ""):
                _partial(out, suffix).unlink(missing_ok=True)
            if not done:
                raise NeedFullInstall(f"{rel} 下载失败：" + "；".join(errors))
            report(0)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    finally:
        if own:
            _close(sessions)
    return staging


CHUNK = 64 * 1024
RESUME_TRIES = 3  # 同一条线路下到一半断了，最多接着下几次（每次都要下到新内容才算）


def _session(sessions: dict, base: str):
    s = sessions.get(base)
    if s is None:
        s = sessions[base] = cloud.update_session()
    return s


def _close(sessions: dict) -> None:
    for s in sessions.values():
        try:
            s.close()
        except Exception:  # noqa: BLE001  关连接失败不影响更新
            pass
    sessions.clear()


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _partial(out: Path, suffix: str) -> Path:
    """下载中的原始字节（压缩版就是 .gz 的字节）。断了从这里接着下，下完再解压校验。"""
    return out.with_name(out.name + suffix + ".dl")


def _raw_limit(size: int, packed: int | None) -> int:
    """下载最多收这么多字节：清单写了压缩后大小就按它，否则按原文件大小（gzip 最坏多一点头尾）。"""
    return (packed if packed else size) + 64 * 1024


def _answered(e: Exception) -> bool:
    """服务器有应答（404 等状态码、内容不对）。连不上、超时、半路断开、5xx 不算：同一条线路换原文件也多半一样。"""
    if isinstance(e, requests.HTTPError):
        code = getattr(e.response, "status_code", 0) or 0
        return code < 500
    if isinstance(e, requests.exceptions.ChunkedEncodingError):
        return False  # 下到一半连接断了（IncompleteRead 等）
    return not isinstance(e, (requests.ConnectionError, requests.Timeout, OSError)) or isinstance(e, EOFError)


def _resume_rejected(e: Exception) -> bool:
    """断点被拒绝或拼接后的内容不对：在当前线路无断点再试一次。"""
    if isinstance(e, requests.HTTPError):
        return getattr(e.response, "status_code", None) == 416
    return isinstance(e, (ValueError, EOFError, zlib.error))


def _range_start(value: str | None) -> int | None:
    m = re.fullmatch(r"\s*bytes\s+(\d+)-(\d+)/(\d+|\*)\s*", value or "")
    return int(m.group(1)) if m else None


def _fetch_raw(url: str, part: Path, *, expect: int | None, max_raw: int, timeout: float, on_bytes=None,
               session=None) -> None:
    """把服务器给的字节原样存进 part。part 里已经有内容就带 Range 接着下：
    服务器回 206 且起点对得上才接在后面，回 200 就从头写。知道应有大小（expect）时核对大小。
    半路断开（超时、连接断了）时已下的留在 part 里，由调用方决定接着下还是换线路。"""
    have = _size(part)
    if expect is not None:
        if have == expect and (have or part.is_file()):
            return
        if have > expect:
            part.unlink(missing_ok=True)
            have = 0
    # 不要服务器再压缩一遍：Range 按传输的字节算，压过一遍就对不上了
    headers = {"Accept-Encoding": "identity"}
    if have:
        headers["Range"] = f"bytes={have}-"
    n = 0
    with cloud.get_update(url, headers=headers, timeout=timeout, stream=True, session=session) as r:
        r.raise_for_status()
        if have and r.status_code == 206:
            if _range_start(r.headers.get("Content-Range")) != have:
                raise ValueError("续传位置不对")
            mode = "ab"
        else:
            if have:
                log.info("%s 不支持接着下，从头下", url.split("/")[2])
            have, mode = 0, "wb"
        n = have
        if on_bytes and have:
            on_bytes(have)
        with open(part, mode) as f:
            for chunk in r.iter_content(CHUNK):
                n += len(chunk)
                if n > max_raw or (expect is not None and n > expect):
                    raise ValueError("下载的内容比清单写的大")
                f.write(chunk)
                if on_bytes:
                    on_bytes(len(chunk))
            f.flush()
            os.fsync(f.fileno())
    # 半路断开时 requests 会报错（ChunkedEncodingError），走不到这里；正常结束却比清单小，是服务器上的文件不对
    if expect is not None and n < expect:
        raise ValueError(f"下载的内容比清单写的小（{n}/{expect} 字节）")


def _fetch_checked(url: str, part: Path, accept, *, expect: int | None, max_raw: int,
                   timeout: float, on_bytes=None, session=None, restart: bool = False) -> None:
    """先保留旧断点，再试当前应答。HTTP 错误、校验失败或从头试失败都不能毁掉旧断点。"""
    before = _size(part)
    trial = part
    if before:
        fd, name = tempfile.mkstemp(prefix=".resume-", suffix=".dl", dir=part.parent)
        os.close(fd)
        trial = Path(name)
    try:
        if before and not restart:
            # 206 会追加，200 会覆盖。两者都只改临时副本，直到验完或真有续传进展。
            shutil.copyfile(part, trial)
        _fetch_raw(url, trial, expect=expect, max_raw=max_raw, timeout=timeout,
                   on_bytes=on_bytes, session=session)
        accept(trial)
    except Exception as e:
        if trial == part:
            if _answered(e):
                part.unlink(missing_ok=True)
        elif not restart and not _answered(e) and _size(trial) > before:
            # 真续传断开才接纳新进度；忽略 Range 并重发了一份不同内容的线路不能改写旧前缀。
            with part.open("rb") as old, trial.open("rb") as new:
                same_prefix = all(new.read(len(chunk)) == chunk for chunk in iter(lambda: old.read(CHUNK), b""))
            if same_prefix:
                os.replace(trial, part)
        raise
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    else:
        part.unlink(missing_ok=True)
    finally:
        if trial != part:
            trial.unlink(missing_ok=True)


def _fetch_to(url: str, out: Path, want: dict, *, gzipped: bool, max_raw: int, timeout: float, on_bytes=None,
              session=None, expect: int | None = None, restart: bool = False) -> None:
    """下载后边解压边校验，不把整个文件放进内存。"""
    part = _partial(out, ".gz" if gzipped else "")
    _fetch_checked(url, part, lambda trial: _unpack(trial, out, want, gzipped=gzipped),
                   expect=expect, max_raw=max_raw, timeout=timeout, on_bytes=on_bytes,
                   session=session, restart=restart)


def _unpack(src: Path, out: Path, want: dict, *, gzipped: bool) -> None:
    """把下好的字节解压（.gz）或原样写成 out，限大小、核对 SHA-256。不对就删掉，抛 ValueError。"""
    tmp = out.with_name(out.name + ".part")
    h = hashlib.sha256()
    written = 0
    inflate = zlib.decompressobj(16 + zlib.MAX_WBITS) if gzipped else None
    try:
        with open(src, "rb") as s, open(tmp, "wb") as f:
            for chunk in iter(lambda: s.read(CHUNK), b""):
                data = inflate.decompress(chunk, want["size"] + 1 - written) if inflate else chunk
                if inflate and inflate.unconsumed_tail:
                    raise ValueError("解压后比清单写的大")
                written += len(data)
                if written > want["size"]:
                    raise ValueError("解压后比清单写的大" if inflate else "下载的内容比清单写的大")
                h.update(data)
                f.write(data)
            if inflate:
                rest = inflate.flush()
                written += len(rest)
                h.update(rest)
                f.write(rest)
                if not inflate.eof:
                    raise EOFError("压缩文件不完整")
            # 先落盘再改名：断电后不会留下名字对、内容是空的文件
            f.flush()
            os.fsync(f.fileno())
        if written != want["size"] or h.hexdigest() != want["sha256"]:
            raise ValueError("校验不对")
        os.replace(tmp, out)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


# 整包（1.3.2）：发版时把可增量的文件打成 zip 放在 <版本>/pack/ 下，清单的 packs 写每个包的大小、SHA-256、
# 包里有哪些文件。pack-full.zip 是全部可增量文件，pack-from-<旧版本>.zip 只有相对那一版变了的。
# 123 这类线路每个文件都要重新握手、冷门文件首字节慢，一个整包只握手一次、预热一个文件就够；下到一半断了接着下。
# 1.3.1 及以前不认 packs，照旧逐个文件下。
PACK_DIR = "pack"
PACK_MAX_RATIO = 3  # 整包比逐个文件要下的（压缩后）多出这么多倍就不用整包
_PACK_NAME = re.compile(r"pack-[0-9A-Za-z][0-9A-Za-z.\-]*\.zip")


def choose_pack(manifest: dict, changed: list[str]) -> tuple[str, dict] | None:
    """挑包含全部要换的文件、最小的那个整包；没有合适的返回 None。清单里写错的整包跳过，不影响逐个文件下。"""
    packs = manifest.get("packs")
    if not changed or not isinstance(packs, dict):
        return None
    packed = manifest.get("packed") or {}
    need = sum(packed.get(rel) or manifest["files"][rel]["size"] for rel in changed)
    best = None
    for name, p in packs.items():
        if not (isinstance(name, str) and _PACK_NAME.fullmatch(name) and isinstance(p, dict)
                and type(p.get("size")) is int and p["size"] > 0 and isinstance(p.get("sha256"), str)
                and re.fullmatch(r"[0-9a-f]{64}", p["sha256"]) and isinstance(p.get("files"), list)):
            continue
        if not set(changed) <= {rel for rel in p["files"] if isinstance(rel, str)}:
            continue
        if p["size"] > need * PACK_MAX_RATIO + (1 << 20):
            continue
        if best is None or p["size"] < best[1]["size"]:
            best = (name, p)
    return best


def download_pack(manifest: dict, changed: list[str], name: str, info: dict, sources, staging: Path,
                  progress=None, timeout: float = 30, *, sessions: dict | None = None) -> None:
    """下整包到暂存目录（断了在同一条线路接着下，换线路也接着下），核对整包的 SHA-256，
    再从包里取出要换的文件、逐个核对大小和 SHA-256，放进暂存目录。失败抛异常，暂存目录里可能留着取出了一半的文件。"""
    holder = _contained_path(staging, STAGE_ROOT)  # 清单里的相对路径不会以它开头（_relative_path 拦着），不会混
    holder.mkdir(exist_ok=True)
    zpath = holder / name
    part = _partial(zpath, "")
    total = info["size"]
    errors: list[str] = []
    own = sessions is None
    sessions = {} if own else sessions

    def report(n):
        if progress:
            progress(min(n, total), total)
    def accept(trial):
        if sha256_file(trial) != info["sha256"]:
            raise ValueError("整包校验不对")
        os.replace(trial, zpath)

    try:
        ok = False
        for base in list(sources):
            tries = 0
            restarted = False
            while True:
                before = _size(part)
                got = [0]

                def on_bytes(n):
                    got[0] += n
                    report(got[0])
                try:
                    _fetch_checked(f"{base}/{PACK_DIR}/{name}", part, accept, expect=total, max_raw=total,
                                   timeout=timeout, on_bytes=on_bytes, session=_session(sessions, base),
                                   restart=restarted)
                except (requests.RequestException, ValueError, OSError) as e:
                    errors.append(f"{base.split('/')[2]}：{e}")
                    if _answered(e):
                        if before and not restarted and _resume_rejected(e):
                            restarted = True
                            continue
                        break
                    if _size(part) > before and tries < RESUME_TRIES:
                        tries += 1
                        log.info("整包下到 %d 字节断了，接着下（第 %d 次）", _size(part), tries)
                        continue
                    break
                ok = True
                break
            if ok:
                break
        if not ok:
            raise NeedFullInstall("整包下载失败：" + "；".join(errors))
        with zipfile.ZipFile(zpath) as zf:
            for rel in changed:
                want = manifest["files"][rel]
                try:
                    member = zf.getinfo(rel)
                except KeyError:
                    raise ValueError(f"整包里没有 {rel}") from None
                if member.file_size != want["size"]:
                    raise ValueError(f"整包里的 {rel} 大小不对")
                out = _contained_path(staging, rel)
                out.parent.mkdir(parents=True, exist_ok=True)
                _extract(zf, member, out, want)
        report(total)
    finally:
        shutil.rmtree(holder, ignore_errors=True)
        if own:
            _close(sessions)


def _extract(zf: zipfile.ZipFile, member: zipfile.ZipInfo, out: Path, want: dict) -> None:
    tmp = out.with_name(out.name + ".part")
    h = hashlib.sha256()
    written = 0
    try:
        with zf.open(member) as s, open(tmp, "wb") as f:
            for chunk in iter(lambda: s.read(CHUNK), b""):
                written += len(chunk)
                if written > want["size"]:
                    raise ValueError("解压后比清单写的大")
                h.update(chunk)
                f.write(chunk)
            f.flush()
            os.fsync(f.fileno())
        if written != want["size"] or h.hexdigest() != want["sha256"]:
            raise ValueError(f"整包里的 {member.filename} 校验不对")
        os.replace(tmp, out)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def write_pack(root: Path, rels: list[str], dst: Path) -> None:
    """发版用：把文件按固定顺序、固定时间打成 zip。同样的文件打出来的包逐字节一样（官网和 123 上是同一份，才能跨线路接着下）。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dst, "w") as zf:
        for rel in sorted(rels):
            zi = zipfile.ZipInfo(rel, date_time=(1980, 1, 1, 0, 0, 0))
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.create_system = 0
            zi.external_attr = 0
            zf.writestr(zi, (Path(root) / rel).read_bytes(), compresslevel=9)


def _validate_prepared(prepared: PreparedPatch, q) -> list[str]:
    # 5.1 的 JSON 对象有属性名限制；把清单路径写成 PowerShell 的字面量。
    return [
        "  $before = @{",
        *(f"    {q(rel)} = {q(digest) if digest else '$null'}" for rel, digest in prepared.before.items()),
        "  }",
        "  foreach ($rel in $before.Keys) {",
        "    $current = $rel; $file = Join-Path $root $rel; $digest = $before[$rel]",
        "    if ($null -eq $digest) { $matchesBefore = -not (Test-Path -LiteralPath $file) }",
        "    else { try { $matchesBefore = (Get-Sha $file).Replace('-', '') -eq $digest }"
        " catch { $matchesBefore = $false } }",
        "    if (-not $matchesBefore) { throw 'Installed files changed; retry the update' }",
        "  }",
        "  $scan = Join-Path $root '_internal/lolhex'",
        "  if (Test-Path -LiteralPath $scan -PathType Container) {",
        "    foreach ($file in Get-ChildItem -LiteralPath $scan -Recurse -Force -File) {",
        r"      $rel = $file.FullName.Substring($root.Length + 1).Replace('\', '/')",
        "      if (-not $before.ContainsKey($rel)) { throw 'Installed file list changed; retry the update' }",
        "    }",
        "  }",
        *(f"  $current = {q(rel)}; try {{ $match = (Get-Sha (Join-Path $new $current)).Replace('-', '') -eq {q(digest)} }}"
          " catch { $match = $false }; if (-not $match) { throw 'Staged file changed; retry the update' }"
          for rel, digest in prepared.expected.items()),
    ]


def apply_script(root: Path, changed: list[str], stale: list[str], pid: int, version: str,
                 relaunch: str | None, *, prepared: PreparedPatch | None = None) -> str:
    """生成替换文件的 PowerShell 脚本：等助手退出 → 旧文件挪到 _update_old → 新文件挪进来 →
    删掉新版本里没有的旧文件；任何一步失败就全部挪回去。最后重新打开助手。"""
    root = Path(root)
    stage_rel = STAGING
    if prepared is not None:
        if (root != prepared.root or version != prepared.version or changed != prepared.changed
                or stale != prepared.stale or prepared.staging.parent != root / STAGE_ROOT):
            raise NeedFullInstall("增量更新计划和暂存目录不一致")
        stage_rel = prepared.staging.relative_to(root).as_posix()
    staging = _contained_path(root, stage_rel)
    backup = _contained_path(root, BACKUP)
    for rel in changed + stale:
        _relative_path(rel)
        _contained_path(root, rel)
        _contained_path(backup, rel)
    for rel in changed:
        _contained_path(staging, rel)

    def q(s: str) -> str:
        return "'" + str(s).replace("'", "''") + "'"
    lines = [
        "$ErrorActionPreference = 'Stop'",
        f"$root = {q(Path(root))}",
        f"$new = Join-Path $root {q(stage_rel)}",
        f"$old = Join-Path $root {q(BACKUP)}",
        f"$recovery = Join-Path $root {q(ROLLBACK_INCOMPLETE)}",
        f"$changed = @({', '.join(q(r) for r in sorted(changed, key=lambda r: r == EXE))})",
        f"$stale = @({', '.join(q(r) for r in stale)})",
        # 独占打开程序目录里的锁文件；被别人占着（共享冲突）就等，最多约 3 分钟。打不开别的原因（没权限）直接失败
        f"$lockPath = Join-Path $root {q(TRANSACTION_LOCK)}",
        "function Open-Gate {",
        "  try { return [IO.File]::Open($lockPath, 'OpenOrCreate', 'ReadWrite', 'None') }",
        "  catch [IO.IOException] { return $null }",
        "}",
        "$gate = $null; $applyMutex = $null; $applyMutexGlobal = $null",
        "$planMayBeStale = $false",
        "try {",
        "  $gate = Open-Gate",
        "  if (-not $gate) {",
        "    $planMayBeStale = $true",
        "    $deadline = [DateTime]::UtcNow.AddSeconds(180)",
        "    while (-not $gate -and [DateTime]::UtcNow -lt $deadline) { Start-Sleep -Milliseconds 500; $gate = Open-Gate }",
        "  }",
        "  if (-not $gate) { throw 'Timed out waiting for another installation or update' }",
        "} catch {",
        "  if ($gate) { $gate.Dispose() }",
        "  [Console]::Error.WriteLine($_.ToString())",
        # 对方可能仍在换文件，此时不自动运行安装目录里的 exe。
        *(["  try { (New-Object -ComObject WScript.Shell).Popup(" +
          q("另一个安装或更新尚未结束。请稍后重新打开助手，再试一次。") +
          ", 20, 'AramHex', 48) | Out-Null } catch { }",
          "  Remove-Item -LiteralPath $new -Recurse -Force -ErrorAction SilentlyContinue",
          "  Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue"] if prepared and relaunch else []),
        "  exit 7",
        "}",
        "try {",
        # 兼容还只检查旧更新标记的安装器（旧安装器先开始时无法参与新协议）。
        f"$applyMutex = New-Object System.Threading.Mutex($false, {q(APPLY_MUTEX)})",
        f"try {{ $applyMutexGlobal = New-Object System.Threading.Mutex($false, {q(APPLY_MUTEX_GLOBAL)}) }} catch {{ }}",
        # 等助手退出；30 秒还没退（例如卡在某个网络请求上）就结束它——只结束我们自己的这个进程
        f"$pid0 = {int(pid)}",
        "try { Wait-Process -Id $pid0 -Timeout 30 -ErrorAction Stop } catch { }",
        "if (Get-Process -Id $pid0 -ErrorAction SilentlyContinue) {"
        " Stop-Process -Id $pid0 -Force -ErrorAction SilentlyContinue; Start-Sleep -Seconds 2 }",
        "Start-Sleep -Milliseconds 500",
        # 1.3.1：同一目录里别的助手进程（更新时玩家又双击打开、开机自启）会在换文件时加载到一半的新旧文件而崩，
        # 或者占着文件让这次更新失败。挪文件前结束它们：只看这个目录下的 AramHex.exe，不碰别处装的
        # 1.3.1 复核：每条语句单独一行。以前拼成一行、语句之间没有分号，PowerShell 整个脚本解析失败，一个文件都没换
        "function Stop-Strays {",
        "  $exe = [IO.Path]::GetFullPath((Join-Path $root 'AramHex.exe'))",
        "  $hit = @(Get-Process -Name 'AramHex' -ErrorAction SilentlyContinue | Where-Object {"
        " $_.Id -ne $PID -and $_.Path -and ([IO.Path]::GetFullPath($_.Path) -ieq $exe) })",
        "  foreach ($p in $hit) { Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue }",
        "  if ($hit.Count) { Start-Sleep -Seconds 2 }",
        "}",
        "Stop-Strays",
        # 文件刚释放时常被占着（杀毒软件扫描等）：每次挪文件最多等约 1 分钟；文件本来就没有的不用等
        "function Move-Retry($from, $to) {"
        " if (-not (Test-Path -LiteralPath $from)) { throw 'file not found' }"
        " for ($i = 0; $i -lt 30; $i++) {"
        " try { Move-Item -LiteralPath $from $to -Force -ErrorAction Stop; return } catch { if ($i -eq 29) { throw }"
        " Start-Sleep -Seconds 2 } } }",
        # 1.3.1 复核：exe 不挪走，用 File.Replace 原位换成新的（同一磁盘上一步完成），目录里一直有 exe。
        # $saved 是刚复制进 _update_old 的旧 exe。部分失败（1176/1177）会让原路径上没有文件：这时不再重试，
        # 马上把旧 exe 复制回原处再报错，缺 exe 的时间尽量短，后面照常回滚。
        # 1.3.1：传备份名 $parked（在 _update_old 里）。不传时 1177 会把旧 exe 改成一个随机的临时名留在安装目录里
        "function Replace-Retry($from, $to, $saved) {"
        " if (-not (Test-Path -LiteralPath $from)) { throw 'file not found' }"
        " $parked = $saved + '.replaced';"
        # 只读的旧 exe（例如从压缩包解出来的便携版）ReplaceFile 会拒绝，先去掉只读属性
        " try { $f = Get-Item -LiteralPath $to -Force -ErrorAction Stop; if ($f.IsReadOnly) { $f.IsReadOnly = $false } } catch { }"
        " for ($i = 0; $i -lt 30; $i++) {"
        " try { if (Test-Path -LiteralPath $parked) { Remove-Item -LiteralPath $parked -Force -ErrorAction Stop };"
        " [IO.File]::Replace($from, $to, $parked); return } catch { $e = $_;"
        " if (-not (Test-Path -LiteralPath $to)) {"
        " try { Copy-Item -LiteralPath $saved $to -Force -ErrorAction Stop } catch { }; throw $e };"
        " if ($i -eq 29) { throw $e };"
        " Start-Sleep -Seconds 2 } } }",
        # 还原：源文件被占着（挪不动但读得了）就复制回去；目标被占着就等一会儿，最多约 18 秒
        "function Restore-File($from, $to) {"
        " for ($i = 0; $i -lt 10; $i++) {"
        " try { Move-Item -LiteralPath $from $to -Force -ErrorAction Stop; return } catch {"
        " try { Copy-Item -LiteralPath $from $to -Force -ErrorAction Stop; return } catch { if ($i -eq 9) { throw }"
        " Start-Sleep -Seconds 2 } } } }",
        # 1.3.1：不用 Get-FileHash。它在 5.1 里是要自动加载的模块函数，环境变量 PSModulePath 被 PowerShell 7 改过时
        # （从 PowerShell 7 窗口里打开的助手）加载不了，回滚会把没动过的 exe 当成要还原、误报 rollback_incomplete
        "function Get-Sha($path) {",
        "  $s = [IO.File]::Open($path, 'Open', 'Read', 'ReadWrite, Delete')",
        "  try { $h = [Security.Cryptography.SHA256]::Create(); try { [BitConverter]::ToString($h.ComputeHash($s)) }"
        " finally { $h.Dispose() } } finally { $s.Dispose() }",
        "}",
        # 删除：刚放下的文件也可能在被扫描，同样等一会儿，最多约 18 秒；本来就没有的不用等
        "function Remove-Retry($path) {"
        " for ($i = 0; $i -lt 10; $i++) {"
        " if (-not (Test-Path -LiteralPath $path)) { return }"
        " try { Remove-Item -LiteralPath $path -Recurse -Force -ErrorAction Stop; return } catch { if ($i -eq 9) { throw }"
        " Start-Sleep -Seconds 2 } } }",
        "$moved = @()",
        "$placed = @()",
        "$current = ''",
        "$started = $false; $committed = $false",
        "$keepStaging = Test-Path -LiteralPath $recovery",
        "try {",
        "  if ($keepStaging) { throw 'Previous rollback incomplete; reinstall required' }",
        # 下载前的 plan 不能跨过另一次安装/更新继续使用（对方可能已清掉暂存文件或改变目标版本）。
        "  if ($planMayBeStale) { throw 'Another installation or update ran first; retry the update' }",
        # 安装未收尾时，带 backup.ok 的 _setup_old 可能是唯一完整版本；交给完整安装修复，不靠增量猜哪一代该作废。
        # 没有 backup.ok 的只是没删干净的残留（安装器不会拿它恢复），不挡增量更新，留给下次安装清理
        "  $current = '_setup_old'",
        f"  if ((Test-Path -LiteralPath (Join-Path $root {q(SETUP_BACKUP + '/backup.ok')}) -PathType Leaf) -and -not ("
        + " -or ".join(f"(Test-Path -LiteralPath (Join-Path $root {q(mark)}) -PathType Leaf)"
                      for mark in SETUP_RETIRED) + ")) { throw 'Previous installation unfinished; use the full installer' }",
        # 另一事务可能早在本脚本拿锁前就结束了；即使没有等待也要重新核对。
        *(_validate_prepared(prepared, q) if prepared else []),
        # 上次留下的备份删不掉就不更新：不能和这次的备份混在一起；走下面的失败分支，记下原因并重新打开助手
        f"  $current = {q(BACKUP)}",
        "  Remove-Retry $old",
        f"  Set-Content -LiteralPath $recovery -Value {q(UPDATE_INTERRUPTED)} -Encoding UTF8",
        "  $started = $true",
        "  Stop-Strays",
        # 1.3.1 复核：逐个文件“旧的挪走、新的马上放进来”，AramHex.exe 放最后。exe 先复制一份旧的进备份，
        # 再原位替换，中间没有缺 exe 的时刻：换文件的进程被强杀时，目录里总有一个能双击打开的 exe
        # （旧版或新版），打开后能看到 rollback_incomplete 的提示
        "  foreach ($rel in $stale + $changed) {",
        "    $current = $rel",
        "    $dst = Join-Path $root $rel",
        "    if (Test-Path -LiteralPath $dst) {",
        "      $bak = Join-Path $old $rel",
        "      New-Item -ItemType Directory -Force (Split-Path $bak) | Out-Null",
        f"      if ($rel -eq {q(EXE)} -and $changed -contains $rel) {{",
        # 换文件期间玩家可能又双击打开了旧 exe：替换前再结束一次，否则正在运行的 exe 换不掉
        "        Stop-Strays",
        "        Copy-Item -LiteralPath $dst $bak -Force",
        "        $moved += $rel",
        "        Replace-Retry (Join-Path $new $rel) $dst $bak",
        "        $placed += $rel",
        "        continue",
        "      }",
        "      Move-Retry $dst $bak",
        "      $moved += $rel",
        "    }",
        "    if ($changed -contains $rel) {",
        "      New-Item -ItemType Directory -Force (Split-Path $dst) | Out-Null",
        "      Move-Retry (Join-Path $new $rel) $dst",
        "      $placed += $rel",
        "    }",
        "  }",
        "  Remove-Item -LiteralPath $recovery -Force",
        "  $committed = $true",
        "} catch {",
        "  $reason = $current + ': ' + $_.ToString()",  # 写明卡在哪个文件，下次启动记进日志
        # 有旧文件的会被直接覆盖，这里只删新版本新增的文件
        "  $restored = $true",
        "  foreach ($rel in $placed) { if ($moved -notcontains $rel) { try {"
        " Remove-Retry (Join-Path $root $rel) } catch { $restored = $false } } }",
        # exe 是复制进备份、原位替换的：没换成时目录里的就是旧 exe（和备份一模一样），不用还原。
        # 这时它常常还被占着，硬要还原会失败，误报 rollback_incomplete，用户只能重装
        "  foreach ($rel in $moved) { $dst = Join-Path $root $rel; $same = $false;"
        f" if ($rel -eq {q(EXE)}) {{ try {{ $same = (Get-Sha $dst) -eq (Get-Sha (Join-Path $old $rel)) }} catch {{ }} }}"
        " if ($same) { continue }"
        " try { New-Item -ItemType Directory -Force (Split-Path $dst) | Out-Null;"
        " Restore-File (Join-Path $old $rel) $dst } catch { $restored = $false } }",
        "  if ($started) {",
        "    if ($restored) { Remove-Item -LiteralPath $recovery -Force -ErrorAction SilentlyContinue }",
        "    else { Set-Content -LiteralPath $recovery -Value $reason -Encoding UTF8 }",
        "  }",
        # 磁盘满时这里也可能写不进：不能让它中断脚本，后面还要清理和重新打开助手
        "  try { Set-Content -LiteralPath (Join-Path $root 'update-failed.txt') -Value $reason -Encoding UTF8 } catch { }",
        "}",
        "if ($committed) {",
        # 只改本目录的安装信息；便携版与其他目录里的安装版互不影响。
        "  if (-not (Test-Path -LiteralPath (Join-Path $root 'portable.txt'))) {",
        f"    foreach ($hive in 'HKCU:\\', 'HKLM:\\') {{ try {{ $k = $hive + {q(UNINSTALL_KEY)}; "
        "if (Test-Path -LiteralPath $k) { $location = (Get-ItemProperty -LiteralPath $k -ErrorAction Stop).InstallLocation; "
        "if ($location -and ([IO.Path]::GetFullPath($location).TrimEnd('\\') -ieq [IO.Path]::GetFullPath($root).TrimEnd('\\'))) { "
        f"Set-ItemProperty -LiteralPath $k -Name DisplayVersion -Value {q(version)} -ErrorAction Stop }} }} }} "
        "catch { } }",
        "  }",
        "  Remove-Item -LiteralPath $old -Recurse -Force -ErrorAction SilentlyContinue",
        "}",
        "if (-not $keepStaging) { Remove-Item -LiteralPath $new -Recurse -Force -ErrorAction SilentlyContinue }",
        "} finally {",
        "  if ($applyMutex) { $applyMutex.Dispose() }",
        "  if ($applyMutexGlobal) { $applyMutexGlobal.Dispose() }",
        "  $gate.Dispose()",
        "}",
    ]
    if relaunch:
        lines.append(f"Start-Process -FilePath {q(relaunch)} -WorkingDirectory $root")
    lines.append("Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue")
    return "\n".join(lines) + "\n"


def _powershell_fallback() -> str | None:
    """个别电脑的 PATH 里找不到 powershell.exe（WinError 2）时，改用系统目录里的完整路径。"""
    system_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR")
    if system_root:
        path = Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        if path.is_file():
            return str(path)
    return None


def launch_apply(root: Path, changed: list[str], stale: list[str], version: str,
                 relaunch: str | None = None, pid: int | None = None, wait: bool = False,
                 *, prepared: PreparedPatch | None = None) -> Path:
    """写出并启动替换脚本。调用后助手应当马上退出，让出文件。"""
    body = apply_script(root, changed, stale, pid or os.getpid(), version, relaunch, prepared=prepared)
    with tempfile.NamedTemporaryFile(mode="w", prefix="aramhex-apply-", suffix=".ps1", delete=False,
                                     encoding="utf-8-sig") as f:
        script = Path(f.name)
        f.write(body)  # Windows PowerShell 5.1 要 BOM 才按 UTF-8 读中文路径
    args = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
            "-File", str(script)]

    def start(command):
        if wait:
            subprocess.run(command, check=False, timeout=180)
        else:
            # 不能用 DETACHED_PROCESS：PowerShell 没有控制台时会直接退出。用 CREATE_NO_WINDOW 隐藏窗口，
            # 新进程组让它在助手退出后继续运行
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            subprocess.Popen(command, close_fds=True, creationflags=flags, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    try:
        try:
            start(args)  # 绝大多数电脑走这里，和以前完全一样
        except FileNotFoundError:
            fallback = _powershell_fallback()
            if not fallback:
                raise
            log.info("PATH 里找不到 powershell.exe，改用系统目录里的")
            start([fallback] + args[1:])
    except OSError:
        script.unlink(missing_ok=True)
        raise
    return script


def take_failure(root: Path | None = None) -> str | None:
    """上次增量更新没装上时返回原因，并清理留下的临时目录；没有返回 None。
    旧文件没全部还原时保留 _update_old，见 rollback_incomplete。"""
    root = root or install_root()
    if root is None:
        return None
    root = Path(root)
    interrupted = False
    if rollback_incomplete(root):
        try:
            interrupted = (root / ROLLBACK_INCOMPLETE).read_text(encoding="utf-8-sig").strip() == UPDATE_INTERRUPTED
        except (OSError, UnicodeError):
            interrupted = True
    else:
        shutil.rmtree(root / BACKUP, ignore_errors=True)
    if not interrupted:
        shutil.rmtree(root / STAGING, ignore_errors=True)
    f = root / "update-failed.txt"
    if not f.exists():
        return "上次更新进程未结束，已保留备份和暂存文件" if interrupted else None
    try:
        reason = f.read_text(encoding="utf-8-sig", errors="replace").strip()
    finally:
        f.unlink(missing_ok=True)
    return reason or "未知原因"


def rollback_incomplete(root: Path | None = None) -> bool:
    """上次更新未完整还原：保留备份，必须完整安装；便携版需解压到新目录。"""
    root = root or install_root()
    return root is not None and (Path(root) / ROLLBACK_INCOMPLETE).exists()


def install_root() -> Path | None:
    """打包后的程序目录；源码运行时没有，不做增量更新。"""
    return program_dir() if getattr(sys, "frozen", False) else None


RANK_MIN_BYTES = 3 * 1024 * 1024  # 要下载的超过这么多才测速挑线路


OFFICIAL_MIN_SHARE = 0.5  # 指定线路测速不低于最快线路的这个比例，就排第一（云控 update.prefer_min_share 可改）


def probe_file(manifest: dict, changed: list[str]) -> str:
    """测速用的文件：要换的文件里最大的那个。清单有压缩版时测 .gz，和实际下载的一样
    （123 备用线路的 .json、.zip 只放了压缩版，测原文件会是 0；1.3.1 复核）。"""
    rel = max(changed, key=lambda r: manifest["files"][r]["size"])
    return rel + ".gz" if manifest.get("encoding") == "gzip" else rel


def rank_by_speed(sources: list[str], rel: str, sample: int = 256 * 1024, timeout: float = 6,
                  prefer=(), share: float = OFFICIAL_MIN_SHARE, min_kbps: float = 0, under: str = "files/") -> list[str]:
    """几条线路同时下载同一个文件的前 256KB，按速度从快到慢排。连不上的排最后。
    国内实测：GitHub 32KB/s，jsDelivr 的 gcore 节点 207KB/s——不能"GitHub 能连上就一直用它"。
    prefer（云控指定的那组，默认官网）里最快的一条能连上、且不算太慢（不低于最快线路的 share，
    或者 min_kbps 大于 0 时达到 min_kbps KB/s），就把它排第一。测出 0 的线路不会因为指定而排第一，
    但仍留在末尾兜底（前面的都下载失败时再试）；全都测出 0 时保持原来的顺序。
    要下载的不到 RANK_MIN_BYTES 时根本不测速（见 prepare）。under 是测速文件所在的子目录（整包是 "pack/"）。"""
    import time
    from concurrent.futures import ThreadPoolExecutor

    def probe(base):
        start = time.monotonic()
        got = 0
        try:
            with cloud.get_update(f"{base}/{under}{rel}", headers={"Range": f"bytes=0-{sample - 1}"},
                                  timeout=timeout, stream=True) as r:
                if r.status_code not in (200, 206):
                    return 0.0
                for chunk in r.iter_content(32 * 1024):
                    got += len(chunk)
                    if got >= sample or time.monotonic() - start > timeout:
                        break
        except requests.RequestException:
            return 0.0
        return got / max(time.monotonic() - start, 1e-3)

    with ThreadPoolExecutor(max_workers=len(sources)) as pool:
        speeds = list(pool.map(probe, sources))
    order = sorted(range(len(sources)), key=lambda i: -speeds[i])
    best = speeds[order[0]] if order else 0.0
    mine = [i for i in order if sources[i] in set(prefer)]
    picked = ""
    if mine and mine[0] != order[0]:
        v = speeds[mine[0]]
        if v > 0 and (v >= best * share or (min_kbps > 0 and v >= min_kbps * 1024)):
            order.remove(mine[0])
            order.insert(0, mine[0])
            picked = f"，指定线路 {sources[mine[0]].split('/')[2]} 不算太慢，先用它"
    log.info("线路测速（KB/s）：%s%s", "，".join(f"{sources[i].split('/')[2]} {speeds[i] / 1024:.0f}" for i in order),
             picked)
    return [sources[i] for i in order]


# 换文件时最长的路径在暂存目录里：<root>\_update_stage\p-xxxxxxxx\<文件>.part（_update_old 那边更短）
_STAGE_EXTRA = len("\\" + STAGE_ROOT + "\\p-xxxxxxxx\\") + len(".part")


def check_path_length(root: Path, rels: list[str]) -> None:
    """安装目录太深时，暂存、备份目录里的路径会超过 Windows 的上限，挪到一半失败。下载前就停下。"""
    deepest = max((len(rel) for rel in rels), default=0)
    if len(str(root)) + _STAGE_EXTRA + deepest > MAX_PATH_LEN:
        raise PathTooLong(f"软件所在的文件夹路径太长（{len(str(root))} 个字符），自动更新放不下新文件。"
                          "请把软件重新安装（或把便携版解压）到短一点的文件夹，比如 D:\\AramHex。")


def _check_writable(root: Path) -> None:
    probe = Path(root) / f".aramhex-write-test-{os.getpid()}"
    try:
        probe.write_bytes(b"")
        probe.unlink()
    except OSError as e:
        raise NotWritable(f"{root}：{e}") from e


def prepare(version: str, progress=None, root: Path | None = None, sources=None,
            phase=None) -> PreparedPatch:
    """查清单、比较、下载。返回与本次暂存及下载前文件状态绑定的计划。
    1.3.2：清单先问官网（manifest_sources）；云控 update.mode="pack" 且清单里有合适的整包时先下整包，
    整包下不了再逐个文件下；逐个文件下时小文件先走官网（update.small_kb），大文件测速、按 update.prefer 排。"""
    given = sources
    sources = sources or sources_for(version)
    root = root or install_root()
    if root is None:
        raise NeedFullInstall("源码运行，不做增量更新")
    root = Path(root).resolve()
    if not official.updatable():
        raise NeedFullInstall("不是官方安装包，不自动更新")
    if (root / SETUP_BACKUP / "backup.ok").is_file() and not any((root / mark).is_file() for mark in SETUP_RETIRED):
        raise IncompleteRollback("上次安装尚未完成，请使用完整安装包修复；已保留原有备份。")
    if rollback_incomplete(root):
        raise IncompleteRollback("上次更新未能完整还原，请重新下载安装包（便携版解压到新目录）；已保留旧文件备份")
    _check_writable(root)  # 下载前就查，不让玩家白等，也不误报成下载失败
    say = phase or (lambda text: None)  # 界面显示当前在做什么
    say("检查更新文件…")
    asked = list(given or manifest_sources(version))
    manifest, base = fetch_manifest(version, asked)
    say("比对本机文件…")
    before: dict[str, str | None] = {}
    changed, stale = plan(manifest, root, before=before)
    if not changed and not stale:
        raise NeedFullInstall("本机文件已经和新版本一样")
    check_path_length(root, changed + stale)
    log.info("增量更新到 %s：%d 个文件要换（%.1f MB），清单来自 %s", version, len(changed),
             sum(manifest["files"][r]["size"] for r in changed) / 1e6, base)
    say("下载更新…")
    # 清单没拿到（连不上、版本是旧的）的线路排到最后；其余按 prefer 的顺序（不再跟着拿到清单的那条线路走）
    failed = asked[:asked.index(base)] if base in asked else []
    order = [s for s in sources if s not in failed] + [s for s in failed if s in sources]
    if base not in order:
        order.insert(0, base)

    def rank_download(rel, *, pack_sources=(), **probe_options):
        # 文件测速成功只说明这条线路能给出字节，不代表它提供的是当前版本。
        eligible = [s for s in order if s not in failed]
        delayed = [s for s in order if s in failed]
        preferred = preferred_sources(version)
        if pack_sources:
            mirror_first = cloud.feature("official_first") and cloud.update_prefer() == "mirrors"
            if mirror_first:
                preferred = list(pack_sources) + mirror_sources(version)
            eligible = list(dict.fromkeys([*pack_sources, *eligible] if mirror_first else [*eligible, *pack_sources]))
        if len(eligible) > 1:
            eligible = rank_by_speed(eligible, rel, prefer=preferred, share=cloud.update_prefer_share(),
                                     min_kbps=cloud.update_prefer_kbps(), **probe_options)
        return eligible + delayed

    small_limit = cloud.update_small_kb() * 1024
    site = set(official_sources(version)) - set(failed)  # 官网连清单都没给的，小文件也不先找它
    small = [s for s in order if s in site] + [s for s in order if s not in site]  # 小文件官网在前
    gz = manifest.get("encoding") == "gzip"
    packed = manifest.get("packed") or {}
    big = [r for r in changed if not small_limit or (packed.get(r) if gz and packed.get(r)
                                                      else manifest["files"][r]["size"]) >= small_limit]
    pick = choose_pack(manifest, changed) if cloud.update_mode() == "pack" else None
    cache = _contained_path(root, STAGE_ROOT)
    try:
        cache.mkdir(exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix="p-", dir=cache))
    except OSError as e:
        raise NotWritable(str(e)) from e
    sessions: dict = {}
    try:
        if pick:
            name, info = pick
            # 仅给 ZIP 测速和下载。此类线路不参与清单、逐文件回退及显式指定源的任务。
            pack_sources = [] if given else [
                u.replace("{version}", version).rstrip("/") for u in cloud.mirrors("update_pack")
            ]
            pack_sources = [u for u in pack_sources if u not in order]
            porder = order
            if len(order) > 1 or pack_sources:
                say("挑选最快的下载线路…")
                porder = rank_download(name, pack_sources=pack_sources, under=PACK_DIR + "/")
            log.info("下整包 %s（%.1f MB）", name, info["size"] / 1e6)
            say("下载更新包…")
            try:
                download_pack(manifest, changed, name, info, porder, staging, progress, sessions=sessions)
            except Exception as e:  # noqa: BLE001  整包不行就逐个文件下，不让玩家去下完整安装包
                log.warning("整包下载失败，改成逐个文件下：%s", e)
                shutil.rmtree(staging, ignore_errors=True)
                staging.mkdir()
                pick = None
                say("下载更新…")
        if not pick:
            size = sum(manifest["files"][r]["size"] for r in big)
            if len(order) > 1 and big and size >= RANK_MIN_BYTES:  # 小更新不测速，测速反而更慢
                say("挑选最快的下载线路…")
                order = rank_download(probe_file(manifest, big))
            download(manifest, changed, root, order, progress, staging=staging, small_sources=small,
                     small_limit=small_limit, sessions=sessions)
        expected = {rel: manifest["files"][rel]["sha256"] for rel in changed}
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    finally:
        _close(sessions)
    return PreparedPatch(root, version, changed, stale, staging, before, expected)


def blockers(previous: dict, current: dict) -> list[str]:
    """上一版能不能增量更新到这一版；返回挡住的文件，空的就是能。
    - 不能增量的文件变了、多了：老用户只能下完整安装包。
    - 上一版有、这一版没有的程序文件：增量更新不删 _internal/lolhex 以外的文件，老用户那里会留着，
      程序可能照旧加载它；官方包会因此不给官网凭证。打包机缺运行库时会少收 DLL，就是这种情况。"""
    old = {rel.lower(): f for rel, f in previous["files"].items()}
    new = {rel.lower(): f for rel, f in current["files"].items()}
    patchable = {rel.lower() for rel in current["patchable"]}
    out = [f"{rel}（{'变了' if rel in old else '新增'}，不能增量）" for rel, f in new.items()
           if rel not in patchable and (rel not in old or old[rel]["sha256"] != f["sha256"])]
    out += [f"{rel}（上一版有，这一版没有）" for rel in old
            if rel not in new and rel.endswith(_CODE) and not rel.startswith(PATCHABLE_PREFIXES[2])]
    return sorted(out)


def main(argv=None) -> int:
    """发版用：python -m lolhex.patch <程序目录> <版本> <输出目录> [旧版本的 manifest.json ...]，生成 updates 分支的内容。
    给了旧版本的清单就检查那一版的老用户能不能增量更新，不能就不生成；每个旧版本再打一个只含变了的文件的整包
    pack/pack-from-<旧版本>.zip（1.3.2）。pack/pack-full.zip 总是打，含全部可增量文件。"""
    argv = sys.argv[1:] if argv is None else argv
    root, version, out = Path(argv[0]), argv[1], Path(argv[2])
    if "-test." not in version and (root / "debug.txt").exists():
        raise SystemExit("正式版的程序目录里有 debug.txt（测试包的调试开关），重新打包再生成增量更新文件")
    previous = [json.loads(Path(a).read_text(encoding="utf-8")) for a in argv[3:]]
    for prev in previous:
        stopped = blockers(prev, build_manifest(root, version))
        if stopped:
            raise SystemExit(f"{prev.get('version')} 不能增量更新到这一版：\n  " + "\n  ".join(stopped))
    m = {**build_manifest(root, version), "encoding": "gzip"}
    shutil.rmtree(out, ignore_errors=True)
    packed = 0
    for rel in m["patchable"]:
        dst = out / "files" / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / rel, dst)
        gz = gzip.compress((root / rel).read_bytes(), 9, mtime=0)
        if len(gz) > 20 * 1024 * 1024:
            raise SystemExit(f"{rel} 压缩后仍超过 jsDelivr 的 20MB 上限")
        dst.with_name(dst.name + ".gz").write_bytes(gz)
        m.setdefault("packed", {})[rel] = len(gz)  # 压缩后大小：程序据此算下载进度
        packed += len(gz)
    packs = {"pack-full.zip": list(m["patchable"])}
    for prev in previous:
        old = {rel: (f or {}).get("sha256") for rel, f in (prev.get("files") or {}).items()}
        diff = [rel for rel in m["patchable"] if old.get(rel) != m["files"][rel]["sha256"]]
        name = f"pack-from-{prev.get('version')}.zip"
        if not _PACK_NAME.fullmatch(name):
            raise SystemExit(f"旧版本号不能用在整包文件名里：{prev.get('version')!r}")
        if diff:
            packs[name] = diff
    for name, rels in packs.items():
        dst = out / PACK_DIR / name
        write_pack(root, rels, dst)
        m.setdefault("packs", {})[name] = {"size": dst.stat().st_size, "sha256": sha256_file(dst), "files": sorted(rels)}
    (out / "manifest.json").write_text(json.dumps(m, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
                                       encoding="utf-8")
    size = sum(m["files"][r]["size"] for r in m["patchable"])
    print(f"updates 分支内容：{len(m['patchable'])} 个文件，原始 {size / 1e6:.1f} MB，压缩后 {packed / 1e6:.1f} MB → {out}")
    for name, p in m["packs"].items():
        print(f"  整包 {PACK_DIR}/{name}：{len(p['files'])} 个文件，{p['size'] / 1e6:.1f} MB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
