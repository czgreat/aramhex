"""1.3.1 增量更新：官网优先、失败线路后移、只在服务器有应答时才试原文件、边下边解压限大小。"""
import gzip
import hashlib
import socket
import sys

import pytest

from lolhex import patch
from test_patch import NEW, OLD, _publish, _tree, server  # noqa: F401  (server 是 fixture)


def _dead():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()  # 没人听：连接马上被拒
    return f"http://127.0.0.1:{port}/u"


def _spy(monkeypatch):
    calls = []
    real = patch._fetch_to

    def spy(url, *a, **k):
        calls.append(url)
        return real(url, *a, **k)
    monkeypatch.setattr(patch, "_fetch_to", spy)
    return calls


def _manifest(srv, sub):
    import json
    return json.loads((srv / sub / "manifest.json").read_text(encoding="utf-8"))


def test_failed_source_moves_to_the_back_for_later_files(tmp_path, server, monkeypatch):
    srv, base = server
    _publish(srv, "u", NEW, "1.0.3")
    dead = _dead()
    calls = _spy(monkeypatch)
    root = _tree(tmp_path / "app", OLD)
    m = _manifest(srv, "u")
    changed, _ = patch.plan(m, root)
    patch.download(m, changed, root, [dead, f"{base}/u"], timeout=3)
    assert sum(c.startswith(dead) for c in calls) == 1  # 只有第一个文件试过这条线路
    assert (root / patch.STAGING / "AramHex.exe").read_bytes() == b"exe-new"


def test_connection_failure_skips_the_plain_file_on_that_source(tmp_path, server, monkeypatch):
    srv, base = server
    _publish(srv, "u", NEW, "1.0.3")
    dead = _dead()
    calls = _spy(monkeypatch)
    root = _tree(tmp_path / "app", OLD)
    m = _manifest(srv, "u")
    patch.download(m, ["AramHex.exe"], root, [dead, f"{base}/u"], timeout=3)
    assert calls == [f"{dead}/files/AramHex.exe.gz", f"{base}/u/files/AramHex.exe.gz"]


@pytest.mark.parametrize("damage", ["missing", "truncated", "corrupt"])
def test_answered_failures_still_try_the_plain_file(tmp_path, server, monkeypatch, damage):
    srv, base = server
    _publish(srv, "u", NEW, "1.0.3")
    gz = srv / "u" / "files" / "AramHex.exe.gz"
    if damage == "missing":
        gz.unlink()
    elif damage == "truncated":
        gz.write_bytes(gz.read_bytes()[:-6])
    else:
        gz.write_bytes(gzip.compress(b"exe-NEW"))
    calls = _spy(monkeypatch)
    root = _tree(tmp_path / "app", OLD)
    patch.download(_manifest(srv, "u"), ["AramHex.exe"], root, [f"{base}/u"])
    assert calls == [f"{base}/u/files/AramHex.exe.gz", f"{base}/u/files/AramHex.exe"]
    assert (root / patch.STAGING / "AramHex.exe").read_bytes() == b"exe-new"
    assert not list((root / patch.STAGING).rglob("*.part"))


def test_gzip_bomb_stops_early_and_leaves_no_part_file(tmp_path, server):
    srv, base = server
    (srv / "x").mkdir()
    (srv / "x" / "bomb.gz").write_bytes(gzip.compress(b"\0" * (50 << 20)))
    want = {"size": 1000, "sha256": hashlib.sha256(b"a" * 1000).hexdigest()}
    out = tmp_path / "out.bin"
    with pytest.raises(ValueError, match="比清单写的大"):
        patch._fetch_to(f"{base}/x/bomb.gz", out, want, gzipped=True, max_raw=10 << 20, timeout=5)
    assert not out.exists() and not out.with_name("out.bin.part").exists()


def test_raw_download_is_capped(tmp_path, server):
    srv, base = server
    (srv / "x").mkdir()
    (srv / "x" / "big").write_bytes(b"a" * 300_000)
    want = {"size": 1000, "sha256": "0" * 64}
    with pytest.raises(ValueError, match="比清单写的大"):
        patch._fetch_to(f"{base}/x/big", tmp_path / "o", want, gzipped=False,
                        max_raw=patch._raw_limit(1000, None), timeout=5)


def test_official_site_goes_first_then_mirrors_then_github(monkeypatch):
    monkeypatch.setattr(patch.official, "urls", lambda kind, sites, version: [f"https://site.example/u/{version}/"])
    monkeypatch.setattr(patch.cloud, "mirrors", lambda kind: ["https://m.example/{version}", "https://site.example/u/{version}"])
    src = patch.sources_for("1.3.1")
    assert src[:2] == ["https://site.example/u/1.3.1", "https://m.example/1.3.1"]
    assert src[2].startswith("https://raw.githubusercontent.com/") and len(src) == 4


@pytest.mark.parametrize("official, picked", [(60, True), (49, False), (0, False), (120, True)])
def test_speed_ranking_prefers_the_official_site(monkeypatch, official, picked):
    speeds = {"https://site.example": official, "https://m.example": 100, "https://gh.example": 10}

    class Pool:
        def __init__(self, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def map(self, fn, items):
            return [speeds[i] * 1024.0 for i in items]
    import concurrent.futures
    monkeypatch.setattr(concurrent.futures, "ThreadPoolExecutor", Pool)
    order = patch.rank_by_speed(list(speeds), "a.exe", prefer=["https://site.example"])
    assert (order[0] == "https://site.example") is picked
    if not picked:
        assert order[0] == ("https://site.example" if official > 100 else "https://m.example")


def test_apply_script_stops_other_instances_of_this_folder_before_moving_files():
    s = patch.apply_script(patch.Path("C:/x"), ["AramHex.exe"], [], 1234, "9.9.9", "C:/x/AramHex.exe")
    define = s.index("function Stop-Strays")
    calls = [i for i in range(len(s)) if s.startswith("Stop-Strays", i) and not s.startswith("Stop-Strays {", i)]
    first_move = s.index("Move-Retry $dst $bak")
    exe_copy = s.index("Copy-Item -LiteralPath $dst $bak")
    # 开头一次、开始挪文件前一次，换 exe 前再一次（换文件期间玩家又打开了旧 exe）
    assert len(calls) == 3 and define < calls[0] < calls[1] < first_move
    assert calls[2] < exe_copy < s.index("Replace-Retry (Join-Path $new $rel) $dst")
    assert "-ieq $exe" in s and "$_.Id -ne $PID" in s  # 只结束这个目录下的 AramHex.exe，不结束脚本自己


def test_cloud_can_put_mirrors_back_in_front(monkeypatch):
    monkeypatch.setattr(patch.official, "urls", lambda kind, sites, version: [f"https://site.example/u/{version}"])
    monkeypatch.setattr(patch.cloud, "mirrors", lambda kind: ["https://m.example/{version}"])
    monkeypatch.setattr(patch.cloud, "feature", lambda name, default=True: name != "official_first")
    assert patch.sources_for("1.3.1")[:2] == ["https://m.example/1.3.1", "https://site.example/u/1.3.1"]


def test_speed_probe_uses_the_gz_that_will_be_downloaded():
    files = {"AramHex.exe": {"size": 9}, "_internal/lolhex/data/item_icons.json": {"size": 6}}
    changed = ["_internal/lolhex/data/item_icons.json", "AramHex.exe"]
    assert patch.probe_file({"encoding": "gzip", "files": files}, changed) == "AramHex.exe.gz"
    assert patch.probe_file({"files": files}, changed[:1]) == "_internal/lolhex/data/item_icons.json"


def test_apply_script_has_no_two_statements_glued_on_one_line():
    # 1.3.1 复核：Stop-Strays 拼成一行、两条赋值之间没有分号，Windows 上整个脚本解析失败、一个文件都没换。
    # 替换脚本的真跑测试只在 Windows 上跑，这里在所有平台上挡住同一类写法。
    import re
    s = patch.apply_script(patch.Path("C:/x"), ["AramHex.exe"], [], 1234, "9.9.9", "C:/x/AramHex.exe")
    glued = [line for line in s.splitlines() if re.search(r"\)\s+\$\w+\s*=\s", line)]
    assert glued == []


@pytest.mark.skipif(sys.platform != "win32", reason="用 Windows PowerShell 的解析器检查")
def test_apply_script_parses_in_windows_powershell(tmp_path):
    """1.3.1：脚本里有几处是拼成一行的函数，少一个分号整个脚本解析失败、一个文件都不换。用 5.1 的解析器查一遍。"""
    import subprocess
    from lolhex import patch
    script = tmp_path / "a.ps1"
    script.write_text(patch.apply_script(tmp_path, ["a.txt", "AramHex.exe"], ["_internal/lolhex/old.py"], 1, "9.9.9",
                                         str(tmp_path / "AramHex.exe")), encoding="utf-8-sig")
    path = str(script).replace("'", "''")
    check = (f"$e = $null; [void][System.Management.Automation.Language.Parser]::ParseFile('{path}', [ref]$null, [ref]$e);"
             " @($e).Count")
    out = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", check],
                         capture_output=True, text=True, timeout=60)
    assert out.stdout.strip() == "0", out.stdout + out.stderr
