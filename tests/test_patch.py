"""增量更新：清单、比较、下载校验、退出后替换文件（失败全部还原）。"""

import functools
import os
import stat
import json
import subprocess
import sys
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from lolhex import patch


def _tree(root: Path, files: dict):
    for rel, body in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(body)
    return root


OLD = {"AramHex.exe": b"exe-old", "_internal/base_library.zip": b"lib", "_internal/lolhex/data/a.json": b"a-old",
       "_internal/lolhex/data/gone.json": b"x", "_internal/cv2/cv2.pyd": b"opencv"}
NEW = {"AramHex.exe": b"exe-new", "_internal/base_library.zip": b"lib", "_internal/lolhex/data/a.json": b"a-new",
       "_internal/lolhex/data/b.json": b"b", "_internal/cv2/cv2.pyd": b"opencv"}


def test_plan_downloads_only_changed_files(tmp_path):
    m = patch.build_manifest(_tree(tmp_path / "new", NEW), "1.0.3")
    assert set(m["patchable"]) == {"AramHex.exe", "_internal/base_library.zip", "_internal/lolhex/data/a.json",
                                   "_internal/lolhex/data/b.json"}
    changed, stale = patch.plan(m, _tree(tmp_path / "old", OLD))
    assert sorted(changed) == ["AramHex.exe", "_internal/lolhex/data/a.json", "_internal/lolhex/data/b.json"]
    assert stale == ["_internal/lolhex/data/gone.json"]


def test_third_party_change_needs_full_installer(tmp_path):
    m = patch.build_manifest(_tree(tmp_path / "new", {**NEW, "_internal/cv2/cv2.pyd": b"opencv-2"}), "1.0.3")
    with pytest.raises(patch.NeedFullInstall, match="cv2"):
        patch.plan(m, _tree(tmp_path / "old", OLD))


def test_vc_runtime_change_is_patchable(tmp_path):
    # 构建机系统里的 VC++ 运行库更新了：跟着增量更新换，不要求重下完整安装包
    old = {**OLD, "_internal/msvcp140.dll": b"14.51", "_internal/PySide6/MSVCP140.dll": b"qt"}
    new = {**NEW, "_internal/msvcp140.dll": b"14.52", "_internal/PySide6/MSVCP140.dll": b"qt"}
    m = patch.build_manifest(_tree(tmp_path / "new", new), "1.1.0")
    assert "_internal/msvcp140.dll" in m["patchable"] and "_internal/PySide6/MSVCP140.dll" not in m["patchable"]
    changed, _ = patch.plan(m, _tree(tmp_path / "old", old))
    assert "_internal/msvcp140.dll" in changed


def test_local_markers_are_not_program_files(tmp_path):
    # 测试包自带 debug.txt：清单里有它，没放这个开关的 1.2.0 就会被要求下完整安装包
    built = _tree(tmp_path / "new", {**NEW, "debug.txt": b"", "Portable.txt": b"x", "_internal/lolhex/debug.txt": b"y"})
    m = patch.build_manifest(built, "1.3.0-test.1")
    assert "debug.txt" not in m["files"] and "Portable.txt" not in m["files"]
    assert "_internal/lolhex/debug.txt" in m["files"]  # 只认程序旁的
    old = _tree(tmp_path / "old", OLD)
    changed, stale = patch.plan(m, old)
    assert "AramHex.exe" in changed and stale == ["_internal/lolhex/data/gone.json"]
    assert patch.plan(m, _tree(old, {"debug.txt": b"", "portable.txt": b"x"})) == (changed, stale)  # 玩家自己放的不动
    assert patch.main([str(built), "1.3.0-test.1", str(tmp_path / "out")]) == 0
    with pytest.raises(SystemExit, match="debug.txt"):
        patch.main([str(built), "1.3.0", str(tmp_path / "out2")])


@pytest.mark.parametrize("bad", [{"version": "1.0.2"}, {"files": {"../evil": {"sha256": "0", "size": 1}}},
                                 {"patchable": ["missing"]}])
def test_manifest_checks(tmp_path, bad):
    m = {**patch.build_manifest(_tree(tmp_path / "new", NEW), "1.0.3"), **bad}
    with pytest.raises(patch.NeedFullInstall):
        patch.check_manifest(m, "1.0.3")


@pytest.fixture
def server(tmp_path):
    root = tmp_path / "srv"
    root.mkdir()
    handler = functools.partial(SimpleHTTPRequestHandler, directory=str(root))
    handler.log_message = lambda *a: None
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield root, f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


def _publish(srv: Path, sub: str, files: dict, version: str):
    """模拟 updates 分支：manifest.json + files/<相对路径>。"""
    built = _tree(srv / f"build-{sub}", files)
    patch.main([str(built), version, str(srv / sub)])


def test_prepare_uses_next_source_when_cache_is_stale(tmp_path, server):
    srv, base = server
    _publish(srv, "stale", OLD, "1.0.2")   # jsDelivr 缓存还是旧版本的清单
    _publish(srv, "fresh", NEW, "1.0.3")
    root = _tree(tmp_path / "app", OLD)
    prepared = patch.prepare("1.0.3", root=root, sources=[f"{base}/stale", f"{base}/fresh"])
    assert (prepared.staging / "AramHex.exe").read_bytes() == b"exe-new"
    assert len(prepared.changed) == 3 and prepared.stale == ["_internal/lolhex/data/gone.json"]


def test_prepare_uses_next_source_when_manifest_lacks_size(tmp_path, server):
    srv, base = server
    _publish(srv, "incomplete", NEW, "1.0.3")
    _publish(srv, "complete", NEW, "1.0.3")
    path = srv / "incomplete" / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    del manifest["files"]["AramHex.exe"]["size"]
    path.write_text(json.dumps(manifest), encoding="utf-8")

    root = _tree(tmp_path / "app", OLD)
    prepared = patch.prepare("1.0.3", root=root, sources=[f"{base}/incomplete", f"{base}/complete"])
    assert "AramHex.exe" in prepared.changed
    assert (prepared.staging / "AramHex.exe").read_bytes() == b"exe-new"


def test_download_rejects_tampered_file(tmp_path, server):
    srv, base = server
    _publish(srv, "u", NEW, "1.0.3")
    (srv / "u" / "files" / "AramHex.exe").write_bytes(b"evil!!!")
    (srv / "u" / "files" / "AramHex.exe.gz").write_bytes(__import__("gzip").compress(b"evil!!!"))
    root = _tree(tmp_path / "app", OLD)
    with pytest.raises(patch.NeedFullInstall, match="AramHex.exe"):
        patch.prepare("1.0.3", root=root, sources=[f"{base}/u"])
    assert not list((root / patch.STAGE_ROOT).iterdir())  # 校验不过：只清本次的暂存目录


win = pytest.mark.skipif(sys.platform != "win32", reason="替换脚本是 Windows PowerShell")


def _done_pid():
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


@win
def test_apply_script_replaces_files(tmp_path):
    root = _tree(tmp_path / "应用 目录", OLD)  # 中文和空格路径
    staged = {f"{patch.STAGING}/{k}": v for k, v in NEW.items() if k != "_internal/cv2/cv2.pyd" and NEW[k] != OLD.get(k)}
    _tree(root, staged)
    changed = [k[len(patch.STAGING) + 1:] for k in staged]
    patch.launch_apply(root, changed, ["_internal/lolhex/data/gone.json"], "1.0.3", pid=_done_pid(), wait=True)
    assert (root / "AramHex.exe").read_bytes() == b"exe-new"
    assert (root / "_internal/lolhex/data/b.json").read_bytes() == b"b"
    assert not (root / "_internal/lolhex/data/gone.json").exists()
    assert (root / "_internal/cv2/cv2.pyd").read_bytes() == b"opencv"
    assert not (root / patch.STAGING).exists() and not (root / patch.BACKUP).exists()
    assert not patch.rollback_incomplete(root)
    assert not (root / "update-failed.txt").exists()


@win
def test_interrupted_script_keeps_old_and_staged_files(tmp_path):
    root = _tree(tmp_path / "app", {"AramHex.exe": b"old"})
    _tree(root, {f"{patch.STAGING}/AramHex.exe": b"new"})
    body = patch.apply_script(root, ["AramHex.exe"], [], _done_pid(), "1.0.3", None)
    script = tmp_path / "interrupted.ps1"
    script.write_text(body.replace("$moved += $rel", "$moved += $rel\n exit 91"), encoding="utf-8-sig")
    process = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        timeout=30,
    )
    assert process.returncode == 91
    # exe 是先复制进备份再原位替换：在这之间被强停，目录里仍是旧 exe，能双击打开
    assert (root / "AramHex.exe").read_bytes() == b"old"
    assert patch.take_failure(root)
    assert (root / patch.BACKUP / "AramHex.exe").read_bytes() == b"old"
    assert (root / patch.STAGING / "AramHex.exe").read_bytes() == b"new"


@win
def test_apply_script_rolls_back_on_failure(tmp_path):
    root = _tree(tmp_path / "app", OLD)
    _tree(root, {f"{patch.STAGING}/AramHex.exe": b"exe-new"})  # a.json 的新文件缺了：替换到一半失败
    patch.launch_apply(root, ["AramHex.exe", "_internal/lolhex/data/a.json"], ["_internal/lolhex/data/gone.json"],
                       "1.0.3", pid=_done_pid(), wait=True)
    for rel, body in OLD.items():
        assert (root / rel).read_bytes() == body, rel  # 全部还原成旧版本
    assert (root / "update-failed.txt").exists()

@win
def test_backup_failure_preserves_files_not_yet_backed_up(tmp_path):
    """第三个旧文件被占用：前两个还原，后面尚未备份的文件不能被删。"""
    import ctypes
    from ctypes import wintypes

    files = {f"文件 {i}.txt": f"old-{i}".encode() for i in range(1, 5)}
    root = _tree(tmp_path / "应用 目录", files)
    _tree(root, {f"{patch.STAGING}/{rel}": b"new" for rel in files})
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    # 允许读写，拒绝共享删除/重命名，让真正的 Move-Item 在备份第三个文件时失败。
    handle = kernel.CreateFileW(str(root / "文件 3.txt"), 0x80000000, 0x1 | 0x2,
                                None, 3, 0x80, None)
    assert handle != wintypes.HANDLE(-1).value, ctypes.get_last_error()
    try:
        patch.launch_apply(root, list(files), [], "1.1.2", pid=_done_pid(), wait=True)
    finally:
        assert kernel.CloseHandle(handle)
    for rel, body in files.items():
        assert (root / rel).read_bytes() == body, rel
    assert (root / "update-failed.txt").is_file()
    assert not (root / patch.STAGING).exists()
    assert not any(p.is_file() for p in (root / patch.BACKUP).rglob("*"))


@win
def test_place_failure_removes_only_new_files_and_restores_old_files(tmp_path):
    """先放入新文件，再因暂存文件缺失失败：已放入的新文件须移除，旧文件须还原。"""
    root = _tree(tmp_path / "app", {"old.txt": b"old", "stale.txt": b"stale"})
    _tree(root, {f"{patch.STAGING}/added.txt": b"added"})
    patch.launch_apply(root, ["added.txt", "old.txt"], ["stale.txt"],
                       "1.1.2", pid=_done_pid(), wait=True)
    assert not (root / "added.txt").exists()
    assert (root / "old.txt").read_bytes() == b"old"
    assert (root / "stale.txt").read_bytes() == b"stale"
    assert (root / "update-failed.txt").is_file()


def _run_with_file_held(root, anchor, target, held="AramHex.exe"):
    """让替换脚本在指定位置打开文件并一直占着（拒绝共享删除），模拟扫描软件；时机确定，不靠抢。
    held 换在 b.txt 前面（AramHex.exe 总是最后换，换它之前 b.txt 就已失败）。"""
    body = patch.apply_script(root, [held, "b.txt"], [], _done_pid(), "9.9.9", None)
    assert anchor in body
    hold = f"$global:held = [IO.File]::Open({target}, 'Open', 'Read', 'Read')"
    script = root.parent / "apply.ps1"
    script.write_text(body.replace(anchor, f"{anchor}\nif ($rel -eq '{held}') {{ {hold} }}"), encoding="utf-8-sig")
    subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                    "-File", str(script)], check=True, timeout=120)


@win
def test_rollback_copies_back_when_backup_is_held(tmp_path):
    """旧 EXE 刚进备份就被占着，挪不回去：不能让安装目录里没有 EXE。"""
    root = _tree(tmp_path / "app", {"AramHex.exe": b"exe-old", "b.txt": b"b-old"})
    _tree(root, {f"{patch.STAGING}/AramHex.exe": b"exe-new"})  # b.txt 的新文件缺了：替换到一半失败
    _run_with_file_held(root, "$moved += $rel", "$bak")
    assert (root / "AramHex.exe").read_bytes() == b"exe-old"
    assert (root / "b.txt").read_bytes() == b"b-old"
    assert (root / "update-failed.txt").is_file() and not patch.rollback_incomplete(root)
    patch.take_failure(root)
    assert not (root / patch.BACKUP).exists()


@win
def test_rollback_keeps_backup_when_new_file_cannot_be_replaced(tmp_path):
    """新换进来的文件被占着换不回去：保留备份、如实报告，并拒绝再次增量覆盖唯一备份。"""
    root = _tree(tmp_path / "app", {"a.txt": b"a-old", "b.txt": b"b-old"})
    _tree(root, {f"{patch.STAGING}/a.txt": b"a-new"})
    _run_with_file_held(root, "$placed += $rel", "$dst", held="a.txt")
    assert patch.rollback_incomplete(root)
    assert patch.take_failure(root)
    assert (root / patch.BACKUP / "a.txt").read_bytes() == b"a-old"
    assert patch.take_failure(root) is None  # 只报一次，备份还在
    assert (root / patch.BACKUP / "a.txt").is_file()
    _tree(root, {f"{patch.STAGING}/a.txt": b"a-new2"})
    patch.launch_apply(root, ["a.txt"], [], "9.9.9", pid=_done_pid(), wait=True)
    assert (root / "a.txt").read_bytes() == b"a-new"
    assert patch.rollback_incomplete(root)
    assert (root / patch.BACKUP / "a.txt").read_bytes() == b"a-old"


@win
def test_old_backup_held_records_failure_and_relaunches(tmp_path):
    """上次留下的备份删不掉：这次不更新，但要记下原因并重新打开助手，不能让助手直接消失。"""
    root = _tree(tmp_path / "app", {"AramHex.exe": b"exe-old"})
    _tree(root, {f"{patch.STAGING}/AramHex.exe": b"exe-new", f"{patch.BACKUP}/left.txt": b"left"})
    relaunch = tmp_path / "relaunch.cmd"
    relaunch.write_text("echo ok> relaunched.txt\n")
    with open(root / patch.BACKUP / "left.txt", "rb"):  # 不允许删除
        patch.launch_apply(root, ["AramHex.exe"], [], "9.9.9", relaunch=str(relaunch), pid=_done_pid(), wait=True)
    deadline = time.time() + 10
    while not (root / "relaunched.txt").exists() and time.time() < deadline:
        time.sleep(0.1)
    assert (root / "relaunched.txt").exists()
    assert (root / "AramHex.exe").read_bytes() == b"exe-old"
    assert (root / patch.BACKUP / "left.txt").read_bytes() == b"left"
    assert not patch.rollback_incomplete(root)
    assert patch.BACKUP in patch.take_failure(root)


@win
def test_rollback_reports_incomplete_when_new_file_cannot_be_removed(tmp_path):
    """这次新增的文件被占着删不掉：不能说已恢复原版本。"""
    root = _tree(tmp_path / "app", {"b.txt": b"b-old"})
    _tree(root, {f"{patch.STAGING}/a.txt": b"added"})  # 旧版本没有 a.txt；b.txt 的新文件缺了，替换到一半失败
    _run_with_file_held(root, "$placed += $rel", "$dst", held="a.txt")
    assert (root / "b.txt").read_bytes() == b"b-old"
    assert (root / "a.txt").exists()
    assert (root / "update-failed.txt").is_file() and patch.rollback_incomplete(root)


def test_gz_preferred_and_plain_fallback(tmp_path, server):
    """新清单优先下 .gz（jsDelivr 不给下 .exe）；.gz 坏了就下原文件，照样校验。"""
    import gzip
    srv, base = server
    _publish(srv, "u", NEW, "1.0.3")
    assert (srv / "u" / "files" / "AramHex.exe.gz").exists() and (srv / "u" / "files" / "AramHex.exe").exists()
    assert gzip.decompress((srv / "u" / "files" / "AramHex.exe.gz").read_bytes()) == b"exe-new"
    (srv / "u" / "files" / "AramHex.exe.gz").write_bytes(b"not gzip")
    root = _tree(tmp_path / "app", OLD)
    prepared = patch.prepare("1.0.3", root=root, sources=[f"{base}/u"])
    assert (prepared.staging / "AramHex.exe").read_bytes() == b"exe-new"

def test_dist_info_metadata_is_patchable(tmp_path):
    """两次正式构建之间，第三方库的安装记录（dist-info/RECORD）会变：不能因此要求完整安装包。"""
    old = {**OLD, "_internal/numpy-2.5.3.dist-info/RECORD": b"a"}
    new = {**NEW, "_internal/numpy-2.5.3.dist-info/RECORD": b"b"}
    m = patch.build_manifest(_tree(tmp_path / "new", new), "1.0.3")
    changed, _ = patch.plan(m, _tree(tmp_path / "old", old))
    assert "_internal/numpy-2.5.3.dist-info/RECORD" in changed

def test_notice_and_license_are_patchable(tmp_path):
    """1.3.1 精简了 NOTICE.md：老用户照常增量换掉它，发版检查也不拦。"""
    old = {**OLD, "NOTICE.md": b"old notice", "LICENSE": b"mit"}
    new = {**NEW, "NOTICE.md": b"new notice", "LICENSE": b"mit"}
    m = patch.build_manifest(_tree(tmp_path / "new", new), "1.3.1")
    assert {"NOTICE.md", "LICENSE"} <= set(m["patchable"])
    changed, _ = patch.plan(m, _tree(tmp_path / "old", old))
    assert "NOTICE.md" in changed and "LICENSE" not in changed
    prev = patch.build_manifest(_tree(tmp_path / "prev", old), "1.3.0")
    assert not patch.blockers(prev, m)
    # 别处的同名文件不算
    assert not patch.is_patchable("_internal/numpy/NOTICE.md") and not patch.is_patchable("notice.md")


def test_prepare_reports_phases_and_progress(tmp_path, server):
    srv, base = server
    _publish(srv, "u", NEW, "1.0.3")
    m = json.loads((srv / "u" / "manifest.json").read_text(encoding="utf-8"))
    assert set(m["packed"]) == set(m["patchable"])  # 清单记了压缩后大小，进度按它算
    phases, seen = [], []
    patch.prepare("1.0.3", root=_tree(tmp_path / "app", OLD), sources=[f"{base}/u"],
                  phase=phases.append, progress=lambda d, t: seen.append((d, t)))
    assert phases == ["检查更新文件…", "比对本机文件…", "下载更新…"]
    total = sum(m["packed"][r] for r in ("AramHex.exe", "_internal/lolhex/data/a.json", "_internal/lolhex/data/b.json"))
    assert seen and seen[-1] == (total, total) and all(d <= t for d, t in seen)


def test_exe_is_swapped_last_and_file_by_file(tmp_path):
    """换文件的进程被强杀时目录里要一直有能打开的 AramHex.exe：exe 最后换，每个文件挪走后马上放新的。"""
    body = patch.apply_script(tmp_path, ["AramHex.exe", "_internal/lolhex/a.py"], ["_internal/lolhex/old.py"],
                              1, "9.9.9", None)
    changed = next(ln for ln in body.splitlines() if ln.startswith("$changed"))
    assert changed.index("a.py") < changed.index("AramHex.exe")
    loop = body[body.index("foreach ($rel in $stale + $changed)"):body.index("Remove-Item -LiteralPath $recovery -Force\n")]
    assert loop.index("Move-Retry $dst $bak") < loop.index("Move-Retry (Join-Path $new $rel) $dst")
    # exe 不挪走：先复制旧的进备份，再原位替换，中间没有缺 exe 的时刻
    exe = loop[loop.index("if ($rel -eq 'AramHex.exe'"):loop.index("Move-Retry $dst $bak")]
    assert exe.index("Copy-Item -LiteralPath $dst $bak") < exe.index("Replace-Retry (Join-Path $new $rel) $dst $bak")
    assert "Move-Retry $dst" not in exe and "[IO.File]::Replace($from, $to, $parked)" in body


@win
def test_exe_replaced_in_place_rolls_back(tmp_path):
    """exe 原位换成新的之后才失败：旧 exe 要从备份还原，不留 rollback_incomplete。"""
    root = _tree(tmp_path / "应用 目录", {"AramHex.exe": b"exe-old", "a.txt": b"a-old"})
    _tree(root, {f"{patch.STAGING}/AramHex.exe": b"exe-new", f"{patch.STAGING}/a.txt": b"a-new"})
    body = patch.apply_script(root, ["AramHex.exe", "a.txt"], [], _done_pid(), "9.9.9", None)
    anchor = "        Replace-Retry (Join-Path $new $rel) $dst $bak\n"
    assert anchor in body
    body = body.replace(anchor, anchor + "        if ((Get-Content -LiteralPath $dst -Raw) -ne 'exe-new') { throw 'not replaced' }\n"
                        "        throw 'boom after exe'\n")
    script = root.parent / "apply.ps1"
    script.write_text(body, encoding="utf-8-sig")
    subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                    "-File", str(script)], check=True, timeout=120)
    assert (root / "AramHex.exe").read_bytes() == b"exe-old"
    assert (root / "a.txt").read_bytes() == b"a-old"
    assert "boom after exe" in (root / "update-failed.txt").read_text(encoding="utf-8-sig")
    assert not patch.rollback_incomplete(root)


def _fast_replace(body: str) -> str:
    """测试里 Replace-Retry 只试一次，不用等满 1 分钟。"""
    lines = body.splitlines(keepends=True)
    i = next(n for n, ln in enumerate(lines) if ln.startswith("function Replace-Retry"))
    lines[i] = lines[i].replace("$i -lt 30", "$i -lt 1").replace("$i -eq 29", "$i -eq 0")
    return "".join(lines)


@win
def test_held_exe_replace_failure_is_not_incomplete_rollback(tmp_path):
    """旧 exe 被占着换不掉：它本来就在原处，回滚不用动它，不能误报 rollback_incomplete 逼用户重装。"""
    root = _tree(tmp_path / "应用 目录", {"AramHex.exe": b"exe-old", "a.txt": b"a-old"})
    _tree(root, {f"{patch.STAGING}/AramHex.exe": b"exe-new", f"{patch.STAGING}/a.txt": b"a-new"})
    body = _fast_replace(patch.apply_script(root, ["AramHex.exe", "a.txt"], [], _done_pid(), "9.9.9", None))
    script = root.parent / "apply.ps1"
    script.write_text(body, encoding="utf-8-sig")
    # 像正在运行的 exe 一样只许别人读：不能写、不能删、不能改名，ReplaceFile 和覆盖还原都会失败
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    h = k32.CreateFileW(str(root / "AramHex.exe"), 0x80000000, 0x1, None, 3, 0x80, None)  # GENERIC_READ, SHARE_READ
    assert h and h != wintypes.HANDLE(-1).value, ctypes.get_last_error()
    try:
        subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                        "-File", str(script)], check=True, timeout=120)
    finally:
        k32.CloseHandle(h)
    assert (root / "AramHex.exe").read_bytes() == b"exe-old"
    assert (root / "a.txt").read_bytes() == b"a-old"
    assert (root / "update-failed.txt").is_file()
    assert not patch.rollback_incomplete(root)


@win
def test_read_only_exe_is_replaced(tmp_path):
    """旧 exe 带只读属性（压缩包解出来的便携版）：也要能换成新的。"""
    root = _tree(tmp_path / "app", {"AramHex.exe": b"exe-old"})
    _tree(root, {f"{patch.STAGING}/AramHex.exe": b"exe-new"})
    os.chmod(root / "AramHex.exe", stat.S_IREAD)
    patch.launch_apply(root, ["AramHex.exe"], [], "9.9.9", pid=_done_pid(), wait=True)
    assert (root / "AramHex.exe").read_bytes() == b"exe-new"
    assert not (root / "update-failed.txt").exists()
    assert not patch.rollback_incomplete(root)


@win
@pytest.mark.parametrize("partial", [
    # 1176：新文件改名失败，旧文件已不在原路径
    "Remove-Item -LiteralPath $to -Force; throw 'simulated 1176'",
    # 1177：旧文件被改成备份名（1.3.1 起是 _update_old 里的 $parked），新文件还在暂存路径
    "Move-Item -LiteralPath $to $parked -Force; throw 'simulated 1177'",
])
def test_exe_partial_replace_failure_restores_at_once(tmp_path, partial):
    """ReplaceFile 部分失败、原路径上没了 exe：不能再重试将近 1 分钟，要马上放回旧 exe 并回滚。"""
    root = _tree(tmp_path / "应用 目录", {"AramHex.exe": b"exe-old", "a.txt": b"a-old"})
    _tree(root, {f"{patch.STAGING}/AramHex.exe": b"exe-new", f"{patch.STAGING}/a.txt": b"a-new"})
    body = patch.apply_script(root, ["AramHex.exe", "a.txt"], [], _done_pid(), "9.9.9", None)
    call = "[IO.File]::Replace($from, $to, $parked)"
    assert call in body
    body = body.replace(call, partial)
    script = root.parent / "apply.ps1"
    script.write_text(body, encoding="utf-8-sig")
    t0 = time.monotonic()
    subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                    "-File", str(script)], check=True, timeout=120)
    assert time.monotonic() - t0 < 30  # 没有走满 30 次重试
    assert (root / "AramHex.exe").read_bytes() == b"exe-old"
    assert (root / "a.txt").read_bytes() == b"a-old"
    assert "simulated" in (root / "update-failed.txt").read_text(encoding="utf-8-sig")
    assert not patch.rollback_incomplete(root)
    # 1.3.1：改了名的旧 exe 在 _update_old 里，安装目录里不多出别的 exe（事务锁文件本来就常驻，不算）
    left = sorted(p.name for p in root.iterdir() if p.is_file() and p.name != patch.TRANSACTION_LOCK)
    assert left == ["AramHex.exe", "a.txt", "update-failed.txt"]


def _apply_prepared(prepared):
    patch.launch_apply(prepared.root, prepared.changed, prepared.stale, prepared.version,
                       pid=_done_pid(), wait=True, prepared=prepared)


@win
@pytest.mark.parametrize("invalidated", [None, "staging", "changed", "unchanged", "new-stale", "unfinished-setup"])
def test_two_preparations_stay_isolated_and_apply_checks_snapshot(tmp_path, server, invalidated):
    srv, base = server
    _publish(srv, "first", NEW, "1.0.3")
    other_files = NEW | {"AramHex.exe": b"other-exe", "_internal/lolhex/data/b.json": b"other-b"}
    _publish(srv, "second", other_files, "1.0.4")
    root = _tree(tmp_path / "app", OLD)
    first = patch.prepare("1.0.3", root=root, sources=[f"{base}/first"])
    second = patch.prepare("1.0.4", root=root, sources=[f"{base}/second"])
    assert first.staging != second.staging
    assert (first.staging / "AramHex.exe").read_bytes() == b"exe-new"
    assert (second.staging / "AramHex.exe").read_bytes() == b"other-exe"
    if invalidated == "staging":
        (first.staging / "AramHex.exe").write_bytes(b"other-exe")
    elif invalidated == "changed":
        (root / "AramHex.exe").write_bytes(b"concurrent-change")
    elif invalidated == "unchanged":
        (root / "_internal/base_library.zip").write_bytes(b"concurrent-change")
    elif invalidated == "new-stale":
        (root / "_internal/lolhex/data/leftover.json").write_bytes(b"late addition")
    elif invalidated == "unfinished-setup":
        _tree(root, {"_setup_old/backup.ok": b"ok", "_setup_old/_internal/x": b"only copy"})
    before = {path: (root / path).read_bytes() for path in OLD}
    _apply_prepared(first)
    assert (second.staging / "AramHex.exe").read_bytes() == b"other-exe"
    assert not first.staging.exists()
    assert not patch.rollback_incomplete(root)
    if invalidated:
        assert {path: (root / path).read_bytes() for path in OLD} == before
        assert not (root / "_internal/lolhex/data/b.json").exists()
        why = (root / "update-failed.txt").read_text(encoding="utf-8-sig")
        assert ("use the full installer" if invalidated == "unfinished-setup" else "retry the update") in why
        if invalidated == "unfinished-setup":
            assert (root / "_setup_old/_internal/x").read_bytes() == b"only copy"
            assert not any((root / mark).exists() for mark in patch.SETUP_RETIRED)
    else:
        assert not (root / "update-failed.txt").exists()
        assert not (root / "_internal/lolhex/data/gone.json").exists()
        assert {path: (root / path).read_bytes() for path in NEW} == NEW
        # B did not wait for a lock, but its download-time snapshot is no longer current.
        _apply_prepared(second)
        assert "retry the update" in (root / "update-failed.txt").read_text(encoding="utf-8-sig")
        assert {path: (root / path).read_bytes() for path in NEW} == NEW


def test_unfinished_setup_is_refused_before_download(tmp_path, monkeypatch):
    monkeypatch.setattr(patch.official, "updatable", lambda: True)
    root = _tree(tmp_path / "app", {"_setup_old/backup.ok": b"ok", "_setup_old/_internal/x": b"only copy"})
    monkeypatch.setattr(patch, "fetch_manifest", lambda *a: pytest.fail("must repair before downloading"))
    with pytest.raises(patch.IncompleteRollback, match="完整安装包"):
        patch.prepare("1.0.3", root=root, sources=["https://example.invalid"])
    assert (root / "_setup_old/_internal/x").read_bytes() == b"only copy"
    assert not any((root / mark).exists() for mark in patch.SETUP_RETIRED)


def test_setup_residue_without_backup_marker_does_not_block(tmp_path, server):
    """没有 backup.ok 的 _setup_old 只是没删干净的残留（安装器不会拿它恢复）：不挡增量更新，也不动它。"""
    srv, base = server
    _publish(srv, "u", NEW, "1.0.3")
    root = _tree(tmp_path / "app", {**OLD, "_setup_old/_internal/x": b"partial"})
    prepared = patch.prepare("1.0.3", root=root, sources=[f"{base}/u"])
    assert (prepared.staging / "AramHex.exe").read_bytes() == b"exe-new"
    assert (root / "_setup_old/_internal/x").read_bytes() == b"partial"
    body = patch.apply_script(prepared.root, prepared.changed, prepared.stale, 1, "1.0.3", None, prepared=prepared)
    assert "'_setup_old/backup.ok') -PathType Leaf" in body


def test_path_too_long_stops_before_download(tmp_path, server, monkeypatch):
    """安装目录太深：暂存目录里的路径会超过 Windows 上限。下载前就停下，不建暂存目录、不下文件。"""
    srv, base = server
    _publish(srv, "u", NEW, "1.0.3")
    root = _tree(tmp_path / "app", OLD)
    deepest = len("_internal/lolhex/data/gone.json")
    fits = len(str(root.resolve())) + patch._STAGE_EXTRA + deepest
    monkeypatch.setattr(patch, "MAX_PATH_LEN", fits - 1)
    monkeypatch.setattr(patch, "download", lambda *a, **k: pytest.fail("must not download"))
    with pytest.raises(patch.PathTooLong, match="路径太长"):
        patch.prepare("1.0.3", root=root, sources=[f"{base}/u"])
    assert not (root / patch.STAGE_ROOT).exists()
    monkeypatch.setattr(patch, "MAX_PATH_LEN", fits)
    patch.check_path_length(root.resolve(), ["_internal/lolhex/data/gone.json"])  # 刚好放得下


def test_lock_file_is_not_a_program_file():
    with pytest.raises(patch.NeedFullInstall):
        patch._relative_path(patch.TRANSACTION_LOCK)


@win
@pytest.mark.parametrize("mark", patch.SETUP_RETIRED)
def test_retired_setup_backup_does_not_block_or_get_deleted(tmp_path, mark):
    root = _tree(tmp_path / "app", {"a.txt": b"a-old", f"{patch.STAGING}/a.txt": b"a-new",
                                    "_setup_old/backup.ok": b"ok", "_setup_old/_internal/x": b"older",
                                    mark: b"retired"})
    patch.launch_apply(root, ["a.txt"], [], "9.9.9", pid=_done_pid(), wait=True)
    assert (root / "a.txt").read_bytes() == b"a-new"
    assert (root / mark).read_bytes() == b"retired"
    assert (root / "_setup_old/_internal/x").read_bytes() == b"older"
    assert not patch.rollback_incomplete(root)


@win
@pytest.mark.parametrize("release", [False, True])
def test_apply_waits_for_held_install_gate_without_touching_app(tmp_path, release):
    """安装器（或另一个会话的更新）独占着程序目录里的锁文件：换文件脚本要等，等到了也要按"计划可能过期"放弃。"""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                   wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL

    root = _tree(tmp_path / "app", {"a.txt": b"old"})
    _tree(root, {f"{patch.STAGING}/a.txt": b"new"})
    body = patch.apply_script(root, ["a.txt"], [], _done_pid(), "9.9.9", None)
    flag = "    $planMayBeStale = $true\n"
    wait = "[DateTime]::UtcNow.AddSeconds(180)"
    assert flag in body and wait in body
    ready = tmp_path / "waiting"
    body = body.replace(flag, f"    [IO.File]::WriteAllText('{ready}', 'ready'); $planMayBeStale = $true\n")
    body = body.replace(wait, f"[DateTime]::UtcNow.AddSeconds({10 if release else 1})")
    script = tmp_path / "apply.ps1"
    script.write_text(body, encoding="utf-8-sig")
    # 和 LolHex.iss 一样独占打开（GENERIC_READ|GENERIC_WRITE，不共享，OPEN_ALWAYS）
    handle = kernel.CreateFileW(str(root / patch.TRANSACTION_LOCK), 0xC0000000, 0, None, 4, 0x80, None)
    assert handle and handle != wintypes.HANDLE(-1).value, ctypes.get_last_error()
    held = True
    try:
        with subprocess.Popen(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                               "-File", str(script)], stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            deadline = time.monotonic() + 10
            while not ready.exists() and proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            try:
                assert ready.is_file(), "updater never observed the held gate"
                assert (root / "a.txt").read_bytes() == b"old"
                assert not patch.rollback_incomplete(root)
                if release:
                    assert kernel.CloseHandle(handle)
                    held = False
                _, err = proc.communicate(timeout=30)
            finally:
                if proc.poll() is None:
                    proc.kill()
        assert (root / "a.txt").read_bytes() == b"old"
        assert not patch.rollback_incomplete(root)
        if release:
            assert proc.returncode == 0, err
            assert "retry the update" in (root / "update-failed.txt").read_text(encoding="utf-8-sig")
        else:
            assert proc.returncode == 7, err
            assert b"Timed out" in err
            assert not (root / "update-failed.txt").exists()
            assert (root / patch.STAGING / "a.txt").read_bytes() == b"new"
    finally:
        if held:
            assert kernel.CloseHandle(handle)


def test_apply_script_and_installer_share_transaction_gate():
    root = Path(__file__).resolve().parent.parent
    body = patch.apply_script(Path("C:/app"), ["a.txt"], [], 1, "9.9.9", None)
    iss = (root / "packaging" / "LolHex.iss").read_text(encoding="utf-8")
    assert f"TransactionLockName = '{patch.TRANSACTION_LOCK}';" in iss
    assert f"Join-Path $root '{patch.TRANSACTION_LOCK}'" in body
    assert "[IO.File]::Open($lockPath, 'OpenOrCreate', 'ReadWrite', 'None')" in body
    assert body.index("$gate = Open-Gate") < body.index("Wait-Process")
    assert body.index("  $gate.Dispose()\n}") > body.index("Restore-File (Join-Path $old")
    assert "AramHexInstallTransaction" not in body and "AramHexInstallTransaction" not in iss
    prepare = iss[iss.index("function PrepareToInstallInner"):iss.index("procedure InitializeWizard")]
    assert prepare.index("if not PathsFit") < prepare.index("Result := AcquireTransaction(True)")
    assert prepare.index("Result := AcquireTransaction(True)") < prepare.index("DelTree(SetupNewDir")
    assert "if Result <> '' then ReleaseTransactionLock;" in prepare  # 停在报错页时不占着锁
    assert f"ApplyMutex = '{patch.APPLY_MUTEX},{patch.APPLY_MUTEX_GLOBAL}';" in iss
    gate = iss[iss.index("function AcquireTransaction"):iss.index("function SetFileAttributes")]
    assert "CheckForMutexes(ApplyMutex)" in gate
    assert r"SetupMutex=AramHexSetup,Global\AramHexSetup" in iss
    assert "Result := AcquireTransaction(False) = '';" in iss
    assert "CommitFailedExitCode = 20;" in iss and "Result := CommitFailedExitCode;" in iss
    assert "{#MaxRelPath}" in iss
    assert '"/DMaxRelPath=' in (root / "packaging" / "package.ps1").read_text(encoding="utf-8-sig")


def test_installer_never_discards_an_unretired_complete_backup():
    """安装目录空了、_setup_old 带 backup.ok：可能是强停后唯一的旧版。只能清没有 backup.ok 的残留（bd3788f 会删）。"""
    iss = (Path(__file__).resolve().parent.parent / "packaging" / "LolHex.iss").read_text(encoding="utf-8")
    backup = iss[iss.index("function BackupOldProgram"):iss.index("if SetupOldComplete then", iss.index("function BackupOldProgram"))]
    residue = backup[backup.index("if DirExists(Old) and"):backup.index("Removed a _setup_old left behind")]
    cond = residue[:residue.index(" then")]
    assert "not FileExists(SetupOldMarker)" in cond
