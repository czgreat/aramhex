"""云控 update.prefer：增量更新先走哪组线路、多慢算太慢（1.3.1）。"""
import concurrent.futures

import pytest

from lolhex import cloud, patch

SITE = "https://site.example"
M123 = "https://m123.example"
GH = "https://gh.example"


@pytest.fixture
def cfg(monkeypatch):
    data = {}
    monkeypatch.setattr(cloud, "get", lambda: data)
    monkeypatch.setattr(patch.official, "urls", lambda kind, sites, version: [f"{SITE}/u/{version}"])
    data["mirrors"] = {"update": [M123 + "/{version}"]}
    return data


def _speeds(monkeypatch, speeds):
    class Pool:
        def __init__(self, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def map(self, fn, items):
            return [speeds[i] * 1024.0 for i in items]
    monkeypatch.setattr(concurrent.futures, "ThreadPoolExecutor", Pool)


def test_default_is_official_first(cfg):
    assert cloud.update_prefer() == "official"
    assert patch.sources_for("1.3.1")[:2] == [f"{SITE}/u/1.3.1", f"{M123}/1.3.1"]
    assert patch.preferred_sources("1.3.1") == [f"{SITE}/u/1.3.1"]


def test_cloud_can_prefer_the_mirror(cfg):
    cfg["update"] = {"prefer": "mirrors"}
    assert patch.sources_for("1.3.1")[:2] == [f"{M123}/1.3.1", f"{SITE}/u/1.3.1"]
    assert patch.preferred_sources("1.3.1") == [f"{M123}/1.3.1"]


def test_prefer_mirrors_without_mirrors_falls_back_to_official(cfg):
    cfg["update"] = {"prefer": "mirrors"}
    cfg["mirrors"] = {}
    assert patch.sources_for("1.3.1")[0] == f"{SITE}/u/1.3.1"
    assert patch.preferred_sources("1.3.1") == [f"{SITE}/u/1.3.1"]


@pytest.mark.parametrize("bad", ["123", "", None, 5, ["mirrors"]])
def test_unknown_prefer_means_official(cfg, bad):
    cfg["update"] = {"prefer": bad}
    assert cloud.update_prefer() == "official"


def test_official_first_off_ignores_prefer(cfg):
    cfg["update"] = {"prefer": "official"}
    cfg["features"] = {"official_first": False}
    assert patch.preferred_sources("1.3.1") == []
    assert patch.sources_for("1.3.1")[:2] == [f"{M123}/1.3.1", f"{SITE}/u/1.3.1"]


@pytest.mark.parametrize("raw, want", [(None, 0.5), (0.3, 0.3), (2, 1.0), (-1, 0.0), ("x", 0.5), (True, 0.5)])
def test_share_is_clamped(cfg, raw, want):
    if raw is not None:
        cfg["update"] = {"prefer_min_share": raw}
    assert cloud.update_prefer_share() == want


@pytest.mark.parametrize("raw, want", [(None, 0.0), (150, 150.0), (10 ** 9, 100000.0), (-5, 0.0), ("nan", 0.0)])
def test_kbps_is_clamped(cfg, raw, want):
    if raw is not None:
        cfg["update"] = {"prefer_min_kbps": raw}
    assert cloud.update_prefer_kbps() == want


@pytest.mark.parametrize("m123, share, kbps, picked", [
    (600, 0.5, 0, True),     # 不低于最快的一半
    (400, 0.5, 0, False),    # 太慢，按速度排
    (400, 0.3, 0, True),     # 比例调低就用它
    (200, 0.5, 150, True),   # 达到绝对速度也算不慢
    (100, 0.5, 150, False),
    (0, 0.0, 0, False),      # 连不上一定不用
])
def test_preferred_mirror_goes_first_unless_too_slow(monkeypatch, m123, share, kbps, picked):
    _speeds(monkeypatch, {SITE: 1000, M123: m123, GH: 10})
    order = patch.rank_by_speed([SITE, M123, GH], "a.exe.gz", prefer=[M123], share=share, min_kbps=kbps)
    assert (order[0] == M123) is picked
    if not picked:
        assert order[0] == SITE


def test_prepare_passes_cloud_values_to_ranking(cfg, monkeypatch, tmp_path):
    cfg["update"] = {"prefer": "mirrors", "prefer_min_share": 0.2, "prefer_min_kbps": 300}
    seen = {}

    def rank(order, rel, prefer=(), share=None, min_kbps=None):
        seen.update(prefer=prefer, share=share, kbps=min_kbps)
        return order
    manifest = {"files": {"AramHex.exe": {"size": 5 * 1024 * 1024, "sha256": "0" * 64}}}
    monkeypatch.setattr(patch, "install_root", lambda: tmp_path)
    monkeypatch.setattr(patch.official, "updatable", lambda: True)
    monkeypatch.setattr(patch, "fetch_manifest", lambda version, sources: (manifest, sources[0]))
    monkeypatch.setattr(patch, "plan", lambda m, root, **kwargs: (["AramHex.exe"], []))
    monkeypatch.setattr(patch, "rank_by_speed", rank)
    monkeypatch.setattr(patch, "download", lambda *a, **k: None)
    patch.prepare("1.3.1", root=tmp_path)
    assert seen == {"prefer": [f"{M123}/1.3.1"], "share": 0.2, "kbps": 300.0}
