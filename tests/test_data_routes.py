"""统计清单与下载线路分开，自动、手动、仅提示都用同一个决策。"""
import json

import pytest

from conftest import make_dataset
from lolhex import cloud
from lolhex.data import public


class Response:
    def __init__(self, manifest):
        self.manifest = manifest

    def raise_for_status(self):
        pass

    def json(self):
        return self.manifest


@pytest.mark.parametrize("mode", ["auto", "manual", "offer"])
@pytest.mark.parametrize("seq", [24, 25, 26])
@pytest.mark.parametrize("remove", [False, True])
def test_live_routes(tmp_path, monkeypatch, no_network, mode, seq, remove):
    mirror = "https://old.example"
    cfg = {"mirrors": {"data": [mirror, mirror + "/"]}}
    monkeypatch.setattr(cloud, "get", lambda: cfg)
    make_dataset(tmp_path / "local", seq=25)
    stale = make_dataset(tmp_path / "stale", seq=seq)
    target = make_dataset(tmp_path / "new", seq=29, snapshot_at="2026-10-19T00:00:00+08:00")
    store = public.PublicStore(tmp_path / "home", bundled=tmp_path / "local", check_updates=mode == "auto")
    assert store.base_urls.count(mirror) == 1
    if remove:
        cfg["mirrors"]["data"].clear()
    seen, files = [], []

    def fetch(url, **kwargs):
        seen.append(url)
        return Response(stale if url.startswith(mirror) else target)

    def download(url, *args, **kwargs):
        files.append(url)
        if url.endswith(".pack.xz"):
            raise FileNotFoundError
        return (tmp_path / "new" / url.split("/patches/16.20/")[1]).read_bytes()

    monkeypatch.setattr(cloud, "fetch", fetch)
    monkeypatch.setattr(public, "_fetch_file", download)
    changed = store.sync_data(force=True, manual=mode == "manual")
    assert seen[0] == "official://data/latest.json"
    assert (mirror + "/latest.json" in seen) == (not remove and mode != "offer")
    assert all(url.startswith("official://data/") for url in files)
    if mode == "offer":
        assert store.data_offer and not files and not changed and store.dataset.seq == 25
    else:
        assert changed and store.dataset.seq == 29


def test_mirror_matches_only_complete_target_and_pins_snapshot(tmp_path, monkeypatch, no_network):
    mirror = "https://first.example"
    cfg = {"mirrors": {"data": [mirror, "https://unused.example"]}}
    store = public.PublicStore(tmp_path / "home", bundled=tmp_path / "empty")
    target = make_dataset(tmp_path / "new", seq=4)
    monkeypatch.setattr(cloud, "get", lambda: cfg)
    monkeypatch.setattr(cloud, "assistant_sites", lambda *a: ["https://before.example"])
    seen = []

    def fetch(url, **kwargs):
        seen.append(url)
        if url.startswith("official:"):
            assert kwargs["sites_snapshot"] == ("https://before.example",)
            cfg["mirrors"]["data"] = []
        return Response(target)

    def download(base, manifest, pending, **kwargs):
        assert base == mirror and manifest == target and kwargs["pack_only"]
        make_dataset(pending, seq=4)

    monkeypatch.setattr(cloud, "fetch", fetch)
    monkeypatch.setattr(public, "download", download)
    assert store.sync_data(force=True)
    assert seen == ["official://data/latest.json", mirror + "/latest.json"]
    assert not store.sync_data(force=True)
    assert seen[2:] == ["official://data/latest.json"]


def test_broken_mirror_pack_falls_back_once_and_does_not_mix_files(tmp_path, monkeypatch, no_network):
    mirror = "https://pack.example"
    monkeypatch.setattr(cloud, "mirrors", lambda *args: [mirror])
    target = make_dataset(tmp_path / "new", seq=4)
    monkeypatch.setattr(cloud, "fetch", lambda *args, **kwargs: Response(target))
    seen = []

    def read(url, *args, **kwargs):
        seen.append(url)
        if url.endswith(".pack.xz"):
            return b"broken"
        return (tmp_path / "new" / url.split("/patches/16.20/")[1]).read_bytes()

    monkeypatch.setattr(public, "_fetch_file", read)
    store = public.PublicStore(tmp_path / "home", bundled=tmp_path / "empty")
    assert store.sync_data(force=True)
    assert [u for u in seen if u.startswith(mirror)] == [mirror + "/patches/16.20.pack.xz"]
    assert store.dataset.seq == 4


def test_same_release_does_not_drop_extra_bands(tmp_path):
    full = make_dataset(tmp_path, seq=8)
    extra = "bands/extra/heroes.json"
    (tmp_path / extra).parent.mkdir()
    (tmp_path / extra).write_bytes((tmp_path / "heroes.json").read_bytes())
    full["files"][extra] = full["files"]["heroes.json"]
    (tmp_path / "latest.json").write_text(json.dumps(full), encoding="utf-8")
    current = public.Dataset(tmp_path, "downloaded")
    full["files"].pop(extra)
    assert not public.newer_manifest(full, current)
    full["snapshot_at"] = "2026-10-20T00:00:00+08:00"
    assert not public.newer_manifest(full, current)
    full["seq"] += 1
    assert public.newer_manifest(full, current)


def test_explicit_sources_stay_fixed(tmp_path, monkeypatch):
    store = public.PublicStore(tmp_path, base_url=["https://custom.example/"])
    monkeypatch.setattr(cloud, "mirrors", lambda *args: ["https://new.example"])
    assert store.base_urls == ["https://custom.example"]


def test_active_primary_confirms_the_release_without_reenabling_disabled_sites(monkeypatch):
    monkeypatch.setattr(public.official, "sites", lambda: ["primary", "backup"])
    assert public._manifest_sites(("extra", "primary", "backup")) == ("primary", "extra", "backup")
    assert public._manifest_sites(("extra", "backup")) == ("extra", "backup")
    assert public._manifest_sites(None) is None
