"""1.3.2 增量更新：清单先问官网、小文件走官网、大文件按 prefer、同一线路复用连接、断了接着下、整包。"""
import json
import os
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from lolhex import cloud, patch
from test_patch import NEW, OLD, _tree

VERSION = "1.3.2"


class Server:
    """支持 Range、HTTP/1.1 长连接的静态文件服务器。可以让某个文件第一次只发一半就断开、不认 Range、回指定状态码。"""

    def __init__(self, root: Path):
        self.root = root
        self.log = []  # (路径, Range 头, 客户端端口)
        self.cut = {}  # 路径 → 发多少字节后断开（只断一次）
        self.ignore_range = set()
        self.status = {}  # 路径 → 状态码
        self.resume_status = {}  # 只对带非零起点 Range 的请求返回指定状态码
        srv = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                path = self.path.split("?")[0]
                rng = self.headers.get("Range")
                srv.log.append((path, rng, self.client_address[1]))
                status = srv.resume_status.get(path) if rng and not rng.startswith("bytes=0-") else None
                status = status or srv.status.get(path)
                if status:
                    self.send_response(status)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                f = srv.root / path.lstrip("/")
                if not f.is_file():
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = f.read_bytes()
                start = 0
                m = re.fullmatch(r"bytes=(\d+)-(\d*)", rng or "")
                if m and path not in srv.ignore_range:
                    start = int(m.group(1))
                    end = int(m.group(2)) if m.group(2) else len(body) - 1
                    end = min(end, len(body) - 1)
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(body)}")
                    body = body[start:end + 1]
                else:
                    self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                n = srv.cut.pop(path, None)
                if n is not None:
                    self.wfile.write(body[:n])
                    self.wfile.flush()
                    self.close_connection = True
                    self.connection.shutdown(2)
                    return
                self.wfile.write(body)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def hits(self, prefix: str):
        return [p for p, _, _ in self.log if p.startswith(prefix)]


@pytest.fixture
def srv(tmp_path):
    root = tmp_path / "srv"
    root.mkdir()
    s = Server(root)
    yield s
    s.httpd.shutdown()


BIG = {**NEW, "AramHex.exe": os.urandom(300 * 1024)}  # 压缩不了，压缩后约 300KB


def _publish(srv: Server, sub: str, files: dict, version: str = VERSION, previous: dict | None = None,
             tmp: Path | None = None):
    built = _tree(srv.root / f"build-{sub}", files)
    args = [str(built), version, str(srv.root / sub)]
    if previous is not None:
        prev = srv.root / f"prev-{sub.replace('/', '-')}.json"
        prev.write_text(json.dumps(previous), encoding="utf-8")
        args.append(str(prev))
    patch.main(args)
    return json.loads((srv.root / sub / "manifest.json").read_text(encoding="utf-8"))


@pytest.fixture
def cfg(monkeypatch, srv):
    """官网 /site/<版本>，备用线路 /m/<版本>；云控 update 段由测试填。"""
    data = {"update": {}, "features": {}}
    monkeypatch.setattr(cloud, "get", lambda: data)
    monkeypatch.setattr(patch.official, "urls", lambda kind, sites, version: [f"{srv.base}/site/{version}"])
    monkeypatch.setattr(patch.official, "updatable", lambda: True)
    real = patch.sources_for
    monkeypatch.setattr(patch, "sources_for", lambda v: [s for s in real(v) if "githubusercontent" not in s])
    monkeypatch.setattr(patch, "rank_by_speed", lambda order, *a, **k: order)  # 测速另测
    return data


def _publish_both(srv, files=BIG, previous=None):
    m = _publish(srv, f"site/{VERSION}", files, previous=previous)
    _publish(srv, f"m/{VERSION}", files, previous=previous)
    return m


def _start(rng):
    return int(re.fullmatch(r"bytes=(\d+)-", rng).group(1))


def _mirror(monkeypatch, srv):
    monkeypatch.setattr(patch.cloud, "mirrors", lambda kind: [f"{srv.base}/m/{{version}}"])


# ---- 断了接着下 ----

def test_resumes_on_same_source_after_drop(tmp_path, srv):
    m = _publish(srv, "u", BIG)
    srv.cut["/u/files/AramHex.exe.gz"] = 100 * 1024
    root = _tree(tmp_path / "app", OLD)
    staging = tmp_path / "stage"
    staging.mkdir()
    patch.download(m, ["AramHex.exe"], root, [f"{srv.base}/u"], staging=staging, timeout=5)
    assert (staging / "AramHex.exe").read_bytes() == BIG["AramHex.exe"]
    gets = [(p, r) for p, r, _ in srv.log if p == "/u/files/AramHex.exe.gz"]
    assert [r for _, r in gets][0] is None and len(gets) == 2
    assert 0 < _start(gets[1][1]) <= 100 * 1024  # 从断开的地方接着下（最后没收完的一块会丢掉）
    assert not list(staging.rglob("*.dl")) and not list(staging.rglob("*.part"))


def test_resume_carries_over_to_next_source(tmp_path, srv, monkeypatch):
    m = _publish(srv, "a", BIG)
    _publish(srv, "b", BIG)
    srv.cut["/a/files/AramHex.exe.gz"] = 120 * 1024
    monkeypatch.setattr(patch, "RESUME_TRIES", 0)  # 不在 a 上接着下，换到 b
    staging = tmp_path / "stage"
    staging.mkdir()
    patch.download(m, ["AramHex.exe"], tmp_path, [f"{srv.base}/a", f"{srv.base}/b"], staging=staging, timeout=5)
    assert (staging / "AramHex.exe").read_bytes() == BIG["AramHex.exe"]
    b_gets = [(p, r) for p, r, _ in srv.log if p.startswith("/b/")]
    assert len(b_gets) == 1 and b_gets[0][0] == "/b/files/AramHex.exe.gz" and 0 < _start(b_gets[0][1]) <= 120 * 1024


def test_server_ignoring_range_restarts_from_zero(tmp_path, srv):
    m = _publish(srv, "u", BIG)
    srv.cut["/u/files/AramHex.exe.gz"] = 150 * 1024
    srv.ignore_range.add("/u/files/AramHex.exe.gz")
    staging = tmp_path / "stage"
    staging.mkdir()
    patch.download(m, ["AramHex.exe"], tmp_path, [f"{srv.base}/u"], staging=staging, timeout=5)
    assert (staging / "AramHex.exe").read_bytes() == BIG["AramHex.exe"]


@pytest.mark.parametrize("mode", ["files", "pack"])
@pytest.mark.parametrize("failure", ["404", "bad-206", "bad-200"])
def test_resume_survives_a_bad_middle_source(tmp_path, srv, monkeypatch, mode, failure):
    """A leaves a good prefix; B cannot erase it even after its fresh retry fails; C resumes."""
    m = _publish(srv, "a", BIG)
    _publish(srv, "b", BIG)
    _publish(srv, "c", BIG)
    rel = "files/AramHex.exe.gz" if mode == "files" else "pack/pack-full.zip"
    b_path = f"/b/{rel}"
    srv.cut[f"/a/{rel}"] = 128 * 1024
    monkeypatch.setattr(patch, "RESUME_TRIES", 0)
    if failure == "404":
        srv.status[b_path] = 404
    else:
        # Same length, provably wrong content. Corrupt B's plain-file fallback too.
        payload = srv.root / b_path.lstrip("/")
        body = payload.read_bytes()
        payload.write_bytes(body[:-1] + bytes([body[-1] ^ 1]))
        if failure == "bad-200":
            srv.ignore_range.add(b_path)
    srv.status["/b/files/AramHex.exe"] = 404
    staging = tmp_path / "stage"
    staging.mkdir()
    sources = [f"{srv.base}/{name}" for name in "abc"]
    if mode == "files":
        patch.download(m, ["AramHex.exe"], tmp_path, sources, staging=staging, timeout=5)
    else:
        patch.download_pack(m, ["AramHex.exe"], "pack-full.zip", m["packs"]["pack-full.zip"],
                            sources, staging, timeout=5)
    assert (staging / "AramHex.exe").read_bytes() == BIG["AramHex.exe"]
    for name in "bc":
        head, *rest = [r for p, r, _ in srv.log if p == f"/{name}/{rel}"]
        assert head == "bytes=131072-"
        assert rest == ([None] if name == "b" and failure != "404" else [])
    assert not list(staging.rglob("*.dl"))


def test_empty_raw_fallback_creates_output(tmp_path, srv):
    m = _publish(srv, "u", {**NEW, "AramHex.exe": b""})
    srv.status["/u/files/AramHex.exe.gz"] = 404
    staging = tmp_path / "stage"
    staging.mkdir()
    patch.download(m, ["AramHex.exe"], tmp_path, [f"{srv.base}/u"], staging=staging, timeout=5)
    assert (staging / "AramHex.exe").read_bytes() == b""
    assert [(p, r) for p, r, _ in srv.log] == [
        ("/u/files/AramHex.exe.gz", None), ("/u/files/AramHex.exe", None),
    ]
    assert not list(staging.rglob("*.dl"))


@pytest.mark.parametrize("mode", ["files", "pack"])
@pytest.mark.parametrize("reject_range", [False, True], ids=["bad-prefix", "range-416"])
def test_bad_partial_restarts_on_last_good_source(tmp_path, srv, mode, reject_range):
    """旧线路断开后，最后一个好线路用坏断点校验不通过（或拒绝断点），仍能完整重下。"""
    m = _publish(srv, "good", BIG)
    bad = {**BIG, "AramHex.exe": bytes([BIG["AramHex.exe"][0] ^ 1]) + BIG["AramHex.exe"][1:]}
    _publish(srv, "old", bad)
    rel = "files/AramHex.exe.gz" if mode == "files" else "pack/pack-full.zip"
    srv.cut[f"/old/{rel}"] = 120 * 1024
    srv.resume_status[f"/old/{rel}"] = 503  # 原线路无法继续，保留已收到的部分换线路
    srv.status["/good/files/AramHex.exe"] = 404  # 好线路只提供压缩文件，不靠原文件兜底
    if reject_range:
        srv.resume_status[f"/good/{rel}"] = 416
    staging = tmp_path / "stage"
    staging.mkdir()
    order = [f"{srv.base}/old", f"{srv.base}/good"]
    if mode == "files":
        patch.download(m, ["AramHex.exe"], tmp_path, order, staging=staging, timeout=5)
    else:
        patch.download_pack(m, ["AramHex.exe"], "pack-full.zip", m["packs"]["pack-full.zip"], order,
                            staging, timeout=5)
    assert (staging / "AramHex.exe").read_bytes() == BIG["AramHex.exe"]
    resumed, restarted = [r for p, r, _ in srv.log if p == f"/good/{rel}"]
    assert _start(resumed) > 0 and restarted is None
    assert not list(staging.rglob("*.dl"))


def test_partial_progress_does_not_go_back_to_zero(tmp_path, srv):
    m = _publish(srv, "u", BIG)
    srv.cut["/u/files/AramHex.exe.gz"] = 100 * 1024
    seen = []
    staging = tmp_path / "stage"
    staging.mkdir()
    patch.download(m, ["AramHex.exe"], tmp_path, [f"{srv.base}/u"], staging=staging, timeout=5,
                   progress=lambda done, total: seen.append(done))
    peak = 0
    for v in seen:
        assert v >= min(peak, 100 * 1024)  # 断开后不会退回 0
        peak = max(peak, v)
    assert seen[-1] == m["packed"]["AramHex.exe"]


# ---- 复用连接 ----

def test_one_connection_per_source(tmp_path, srv):
    many = {**NEW, **{f"_internal/lolhex/data/f{i}.json": b"x%d" % i for i in range(8)}}
    m = _publish(srv, "u", many)
    root = _tree(tmp_path / "app", OLD)
    changed, _ = patch.plan(m, root)
    staging = tmp_path / "stage"
    staging.mkdir()
    patch.download(m, changed, root, [f"{srv.base}/u"], staging=staging, timeout=5)
    ports = {port for p, _, port in srv.log if p.startswith("/u/files/")}
    assert len(changed) > 5 and len(ports) == 1


# ---- 小文件走官网、大文件按 prefer ----

def test_small_files_official_big_files_mirror(tmp_path, srv, cfg, monkeypatch):
    cfg["update"] = {"prefer": "mirrors", "small_kb": 100}
    _mirror(monkeypatch, srv)
    _publish_both(srv)
    root = _tree(tmp_path / "app", OLD)
    prepared = patch.prepare(VERSION, root=root)
    assert (prepared.staging / "AramHex.exe").read_bytes() == BIG["AramHex.exe"]
    assert srv.log[0][0] == f"/site/{VERSION}/manifest.json"  # 清单先问官网
    assert srv.hits(f"/m/{VERSION}/") == [f"/m/{VERSION}/files/AramHex.exe.gz"]
    site_files = [p for p in srv.hits(f"/site/{VERSION}/files/")]
    assert site_files and f"/site/{VERSION}/files/AramHex.exe.gz" not in site_files


def test_small_kb_zero_sends_everything_by_prefer(tmp_path, srv, cfg, monkeypatch):
    cfg["update"] = {"prefer": "mirrors", "small_kb": 0}
    _mirror(monkeypatch, srv)
    _publish_both(srv)
    patch.prepare(VERSION, root=_tree(tmp_path / "app", OLD))
    assert not srv.hits(f"/site/{VERSION}/files/")


def test_small_files_fall_back_when_official_is_down(tmp_path, srv, cfg, monkeypatch):
    cfg["update"] = {"prefer": "official", "small_kb": 1024}
    _mirror(monkeypatch, srv)
    _publish_both(srv, files=NEW)
    srv.status[f"/site/{VERSION}/manifest.json"] = 503
    for rel in NEW:
        srv.status[f"/site/{VERSION}/files/{rel}.gz"] = 503
    prepared = patch.prepare(VERSION, root=_tree(tmp_path / "app", OLD))
    assert (prepared.staging / "AramHex.exe").read_bytes() == NEW["AramHex.exe"]
    # 官网清单都拿不到：文件直接先走备用线路，不再先碰官网
    assert srv.hits(f"/site/{VERSION}/files/") == []


@pytest.mark.parametrize("mode", ["files", "pack"])
@pytest.mark.parametrize("fallback_only", [False, True], ids=["healthy-mirror", "last-resort"])
def test_manifest_failure_stays_last_after_speed_ranking(tmp_path, srv, cfg, monkeypatch, mode, fallback_only):
    cfg["update"] = {"mode": mode, "small_kb": 0, "prefer": "official"}
    site = f"{srv.base}/site/{VERSION}"
    mirror = f"{srv.base}/m/{VERSION}"
    backup = f"{srv.base}/b/{VERSION}"
    monkeypatch.setattr(cloud, "mirrors", lambda kind: [mirror, backup])
    monkeypatch.setattr(patch, "RANK_MIN_BYTES", 0)
    _publish_both(srv)
    srv.status[f"/site/{VERSION}/manifest.json"] = 503
    rel = "files/AramHex.exe.gz" if mode == "files" else "pack/pack-full.zip"
    if fallback_only:
        srv.status[f"/m/{VERSION}/{rel}"] = 503
    probes = []

    def rank(order, *args, **kwargs):
        probes.append(order)
        return sorted(order, key=lambda base: base != site)  # 官网最快且是优先线路

    monkeypatch.setattr(patch, "rank_by_speed", rank)
    prepared = patch.prepare(VERSION, root=_tree(tmp_path / "app", OLD))
    assert (prepared.staging / "AramHex.exe").read_bytes() == BIG["AramHex.exe"]
    assert probes == [[mirror, backup]]
    paths = [p for p, rng, _ in srv.log if p.endswith(rel) and rng is None]
    assert paths == [f"/m/{VERSION}/{rel}"] + (
        [f"/b/{VERSION}/{rel}", f"/site/{VERSION}/{rel}"] if fallback_only else [])


def test_check_official_first_off_restores_131_manifest_order(tmp_path, srv, cfg, monkeypatch):
    cfg["update"] = {"prefer": "mirrors"}
    cfg["features"] = {"check_official_first": False}
    _mirror(monkeypatch, srv)
    _publish_both(srv)
    patch.prepare(VERSION, root=_tree(tmp_path / "app", OLD))
    assert srv.log[0][0] == f"/m/{VERSION}/manifest.json"


# ---- 整包 ----

def _old_manifest(tmp_path):
    return patch.build_manifest(_tree(tmp_path / "oldbuild", OLD), "1.3.0")


def test_release_builds_full_and_from_packs(tmp_path, srv):
    m = _publish(srv, "u", BIG, previous=_old_manifest(tmp_path))
    assert set(m["packs"]) == {"pack-full.zip", "pack-from-1.3.0.zip"}
    assert m["packs"]["pack-full.zip"]["files"] == sorted(m["patchable"])
    assert set(m["packs"]["pack-from-1.3.0.zip"]["files"]) == {"AramHex.exe", "_internal/lolhex/data/a.json",
                                                              "_internal/lolhex/data/b.json"}
    for name, p in m["packs"].items():
        f = srv.root / "u" / "pack" / name
        assert f.stat().st_size == p["size"] and patch.sha256_file(f) == p["sha256"]
    # 同样的文件再打一次，逐字节一样
    again = _publish(srv, "u2", BIG, previous=_old_manifest(tmp_path))
    assert again["packs"] == m["packs"]
    # 旧客户端只看这几项：多出来的 packs 不影响
    patch.check_manifest(m, VERSION)


def test_choose_pack_prefers_smallest_that_covers(tmp_path, srv):
    m = _publish(srv, "u", BIG, previous=_old_manifest(tmp_path))
    changed, _ = patch.plan(m, _tree(tmp_path / "app", OLD))
    assert patch.choose_pack(m, changed)[0] == "pack-from-1.3.0.zip"
    # 本机还有别的文件不一样：从 1.3.0 的包不够，用全量包
    assert patch.choose_pack(m, changed + ["_internal/base_library.zip"])[0] == "pack-full.zip"
    # 全量包比要下的大太多就不用
    m2 = {**m, "packs": {"pack-full.zip": {**m["packs"]["pack-full.zip"], "size": 10 ** 9}}}
    assert patch.choose_pack(m2, changed) is None
    # 清单里写错的整包跳过
    m3 = {**m, "packs": {"../x.zip": m["packs"]["pack-full.zip"], "pack-a.zip": {"size": "1"}}}
    assert patch.choose_pack(m3, changed) is None


def test_pack_mode_downloads_one_file(tmp_path, srv, cfg, monkeypatch):
    cfg["update"] = {"prefer": "mirrors", "mode": "pack"}
    _mirror(monkeypatch, srv)
    _publish_both(srv, previous=_old_manifest(tmp_path))
    root = _tree(tmp_path / "app", OLD)
    prepared = patch.prepare(VERSION, root=root)
    for rel in prepared.changed:
        assert (prepared.staging / rel).read_bytes() == BIG[rel]
    assert set(os.listdir(prepared.staging)) == {"AramHex.exe", "_internal"}  # 整包已删
    assert not srv.hits(f"/m/{VERSION}/files/") and not srv.hits(f"/site/{VERSION}/files/")
    gets = [(p, r) for p, r, _ in srv.log if p == f"/m/{VERSION}/pack/pack-from-1.3.0.zip" and r != "bytes=0-262143"]
    assert gets == [(f"/m/{VERSION}/pack/pack-from-1.3.0.zip", None)]


def test_pack_resumes_after_drop(tmp_path, srv, cfg, monkeypatch):
    cfg["update"] = {"prefer": "mirrors", "mode": "pack"}
    _mirror(monkeypatch, srv)
    _publish_both(srv, previous=_old_manifest(tmp_path))
    path = f"/m/{VERSION}/pack/pack-from-1.3.0.zip"
    monkeypatch.setattr(patch, "rank_by_speed", lambda order, *a, **k: order)
    srv.cut[path] = 100 * 1024
    prepared = patch.prepare(VERSION, root=_tree(tmp_path / "app", OLD))
    assert (prepared.staging / "AramHex.exe").read_bytes() == BIG["AramHex.exe"]
    rs = [r for p, r, _ in srv.log if p == path]
    assert rs[0] is None and len(rs) == 2 and 0 < _start(rs[1]) <= 100 * 1024


def test_bad_pack_falls_back_to_files(tmp_path, srv, cfg, monkeypatch):
    cfg["update"] = {"prefer": "mirrors", "mode": "pack"}
    _mirror(monkeypatch, srv)
    _publish_both(srv, previous=_old_manifest(tmp_path))
    for sub in ("m", "site"):
        (srv.root / sub / VERSION / "pack" / "pack-from-1.3.0.zip").write_bytes(b"PK broken")
        (srv.root / sub / VERSION / "pack" / "pack-full.zip").unlink()
    prepared = patch.prepare(VERSION, root=_tree(tmp_path / "app", OLD))
    for rel in prepared.changed:
        assert (prepared.staging / rel).read_bytes() == BIG[rel]
    assert [p for p, _, _ in srv.log if "/files/AramHex.exe" in p]  # 整包不行，逐个文件下的


def test_pack_with_tampered_member_is_rejected(tmp_path, srv, cfg, monkeypatch):
    """整包的 SHA-256 对上了但里面的文件不对（清单和包一起被改）：逐个文件还要核对，退回逐个文件下。"""
    cfg["update"] = {"prefer": "mirrors", "mode": "pack"}
    _mirror(monkeypatch, srv)
    m = _publish_both(srv, previous=_old_manifest(tmp_path))
    evil = srv.root / "evil.zip"
    patch.write_pack(_tree(srv.root / "evilbuild", {**BIG, "AramHex.exe": b"x" * len(BIG["AramHex.exe"])}),
                     m["packs"]["pack-from-1.3.0.zip"]["files"], evil)
    for sub in ("m", "site"):
        mp = srv.root / sub / VERSION / "manifest.json"
        mm = json.loads(mp.read_text(encoding="utf-8"))
        mm["packs"]["pack-from-1.3.0.zip"].update(size=evil.stat().st_size, sha256=patch.sha256_file(evil))
        mp.write_text(json.dumps(mm), encoding="utf-8")
        (srv.root / sub / VERSION / "pack" / "pack-from-1.3.0.zip").write_bytes(evil.read_bytes())
    prepared = patch.prepare(VERSION, root=_tree(tmp_path / "app", OLD))
    assert (prepared.staging / "AramHex.exe").read_bytes() == BIG["AramHex.exe"]


def test_files_mode_ignores_packs(tmp_path, srv, cfg, monkeypatch):
    cfg["update"] = {"prefer": "mirrors"}
    _mirror(monkeypatch, srv)
    _publish_both(srv, previous=_old_manifest(tmp_path))
    patch.prepare(VERSION, root=_tree(tmp_path / "app", OLD))
    assert not [p for p, _, _ in srv.log if "/pack/" in p]


def test_cloud_mode_and_small_kb_parsing(monkeypatch):
    data = {"update": {}}
    monkeypatch.setattr(cloud, "get", lambda: data)
    assert cloud.update_mode() == "files" and cloud.update_small_kb() == 1024
    data["update"] = {"mode": " PACK ", "small_kb": "200"}
    assert cloud.update_mode() == "pack" and cloud.update_small_kb() == 200
    data["update"] = {"mode": "zip", "small_kb": -5}
    assert cloud.update_mode() == "files" and cloud.update_small_kb() == 0
    data["update"] = {"small_kb": True}
    assert cloud.update_small_kb() == 1024


def test_pack_mode_ranks_by_probing_the_pack(tmp_path, srv, cfg, monkeypatch):
    cfg["update"] = {"prefer": "mirrors", "mode": "pack", "prefer_min_share": 0}
    _mirror(monkeypatch, srv)
    _publish_both(srv, previous=_old_manifest(tmp_path))
    seen = {}

    def rank(order, rel, **k):
        seen.update(rel=rel, **k)
        return order
    monkeypatch.setattr(patch, "rank_by_speed", rank)
    patch.prepare(VERSION, root=_tree(tmp_path / "app", OLD))
    assert seen["rel"] == "pack-from-1.3.0.zip" and seen["under"] == "pack/" and seen["share"] == 0


def test_rank_probes_under_given_dir(srv, tmp_path):
    _publish(srv, "u", BIG, previous=_old_manifest(tmp_path))
    patch.rank_by_speed([f"{srv.base}/u", f"{srv.base}/nope"], "pack-full.zip", under="pack/", timeout=3)
    assert ("/u/pack/pack-full.zip", "bytes=0-262143") in [(p, r) for p, r, _ in srv.log]


@pytest.mark.parametrize("mode, broken", [("pack", False), ("pack", True), ("files", False)])
def test_zip_only_never_receives_manifest_or_file_fallback(tmp_path, srv, cfg, mode, broken):
    cfg["update"] = {"prefer": "mirrors", "mode": mode}
    cfg["mirrors"] = {"update_pack": [srv.base + "/m/{version}"]}
    _publish_both(srv, previous=_old_manifest(tmp_path))
    if broken:
        for name in ("m", "site"):
            for file in (srv.root / name / VERSION / "pack").glob("*.zip"):
                file.write_bytes(b"wrong")
    root = _tree(tmp_path / "app", OLD)
    prepared = patch.prepare(VERSION, root=root)
    for rel in prepared.changed:
        assert (prepared.staging / rel).read_bytes() == BIG[rel]
    seen = [p for p, _, _ in srv.log if p.startswith("/m/")]
    assert bool(seen) == (mode == "pack")
    assert all(p.startswith(f"/m/{VERSION}/pack/") for p in seen)
    assert bool(srv.hits(f"/site/{VERSION}/files/")) == (mode == "files" or broken)


def test_pack_only_validates_templates():
    good = "https://cdn.example/app/u/{version}"
    bad = ["http://cdn.example/u/{version}", "https://user@cdn.example/{version}",
           good + "?token=1", "https://{version}.example/u", "https://cdn.example/../{version}"]
    assert cloud._merge({"mirrors": {"update_pack": bad + [good]}})["mirrors"]["update_pack"] == [good]
