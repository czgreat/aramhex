"""受信站点、云控撤回和多用途隔离。仅使用模块替身与合成数据。"""
import json
import threading
import time

import pytest
import requests

from conftest import BACKUP_SITE, SITE
from lolhex import cloud, logupload, official, patch, rank, update
from lolhex.config import Settings

EXTRA = "https://extra.example"
LINK = "https://web.example"
DEFAULTS = [SITE, BACKUP_SITE]
CATALOG = {"first": SITE, "backup": BACKUP_SITE, "extra": EXTRA}


def block(**routes):
    return {"version": 1, "expires_at": int(time.time()) + 3600, "routes": routes}


@pytest.fixture
def module(fake_official, monkeypatch):
    monkeypatch.setattr(fake_official, "site_catalog", lambda: dict(CATALOG), raising=False)
    return fake_official


def test_reading_routes_creates_no_directory_until_config_saved(module, monkeypatch, tmp_path):
    home = tmp_path / "new_home"
    monkeypatch.setenv("ARAMHEX_HOME", str(home))
    monkeypatch.setattr(cloud, "_cache", None)
    assert cloud.assistant_sites("update") == DEFAULTS
    assert not home.exists()
    module.files[("config", "")] = b'{"min_version": "1.2.3"}'
    cloud.refresh()
    assert json.loads((home / "cloud.json").read_text(encoding="utf8"))["min_version"] == "1.2.3"


def test_only_the_module_can_add_routes(module, monkeypatch):
    monkeypatch.setattr(cloud, "_install_id", "test-only")
    monkeypatch.setattr(cloud, "_cache", cloud._merge({
        "site": {"urls": [LINK, BACKUP_SITE, EXTRA]},
        "mirrors": {"data": [LINK + "/stats"]},
    }))
    for kind in ("data", "official", "update", "config", "rank", "logs"):
        assert cloud.assistant_sites(kind) == DEFAULTS
    assert cloud.mirrors("data") == [LINK + "/stats"]
    assert cloud.site() == LINK and cloud.help_page() == LINK + "/#faq"
    assert update.download_page() == LINK + "/#download"
    for site in (LINK, EXTRA, SITE + ".other.example"):
        assert "X-AramHex-Id" not in cloud.update_headers(site + "/u/latest.json")
    assert cloud.update_headers(SITE + "/u/latest.json")["X-AramHex-Id"] == "test-only"


@pytest.mark.site
def test_uses_are_independent_and_website_does_not_move(module, monkeypatch, tmp_path):
    ident = "0123456789abcdef"
    cfg = cloud._merge({
        "assistant_routes": block(config=["extra"], data=["extra", "first"], official=["backup"],
                                  update=["backup", "extra"], rank=["first"], logs=["backup", "first"]),
        "mirrors": {"update": ["https://mirror.example/{version}"]},
        "logs": {"request": [ident]},
        "update": {"paused": True}
    })
    monkeypatch.setattr(cloud, "_cache", cfg)
    assert cloud.assistant_sites("config") == [EXTRA, *DEFAULTS]
    assert cloud.assistant_sites("official") == [BACKUP_SITE]
    cloud.fetch("official://data/latest.json")
    assert module.calls[-1][:3] == ("data", "latest.json", [EXTRA, SITE])
    with pytest.raises(rank.RankError):
        rank.lookup("test#1")
    assert module.rank_calls == [("test#1", [SITE])]
    settings = Settings.load(tmp_path / "settings.json")
    settings.install_id = ident
    monkeypatch.setattr(logupload, "_read_recent", lambda *_: b"test data\n")
    assert logupload.maybe_upload(settings, cfg) == [ident]
    assert module.calls[-1][:4] == ("logs", "", [BACKUP_SITE, SITE], "POST")
    assert patch.official_sources("1.0") == [BACKUP_SITE + "/u/1.0", EXTRA + "/u/1.0"]
    assert patch.mirror_sources("1.0") == ["https://mirror.example/1.0"]
    asked = []
    monkeypatch.setattr(update, "check_site", lambda current, timeout, url: asked.append(url))
    assert update.check("1.0") is None and asked == [BACKUP_SITE + "/u/latest.json"]
    assert not cloud.offer_update("2.0", ident)
    assert cloud.site() == SITE and update.download_page() == SITE + "/#download"


@pytest.mark.parametrize("change", [
    {"version": True}, {"version": 2}, {"extra": 1}, {"expires_at": False}, {"expires_at": "future"},
    {"expires_at": 0}, {"expires_at": 10 ** 20}, {"routes": {}}, {"routes": None},
    *({"routes": {"config": ["extra"], "data": value}}
      for value in ([], "first", ["first", "first"], ["unknown"], ["extra", {}], [EXTRA], [None])),
    {"routes": {"config": ["extra"], "payments": ["first"]}},
])
def test_malformed_block_is_rejected_as_a_whole(module, change):
    cfg = cloud._merge({"assistant_routes": block(data=["extra"]) | change})
    assert not cfg["assistant_routes"]
    assert cloud.assistant_sites("data", cfg) == cloud.assistant_sites("config", cfg) == DEFAULTS


def test_refresh_offline_expiration_and_withdrawal(module, monkeypatch):
    raw = block(data=["extra"], config=["extra", "backup"])
    module.files["config", ""] = json.dumps({"assistant_routes": raw}).encode()
    cloud.refresh()
    assert module.calls[-1][2] == DEFAULTS
    monkeypatch.setattr(cloud, "_cache", None)
    assert cloud.assistant_sites("config") == [EXTRA, BACKUP_SITE, SITE]
    module.down = True
    cloud.refresh()
    assert cloud.assistant_sites("data") == [EXTRA] and cloud.assistant_sites("config") == DEFAULTS
    with monkeypatch.context() as m:
        m.setattr(cloud.time, "time", lambda: raw["expires_at"])
        assert cloud.assistant_sites("data") == DEFAULTS
    module.down = False
    module.files["config", ""] = b"{}"
    cloud.refresh()
    assert module.calls[-1][2] == DEFAULTS and cloud.assistant_sites("data") == DEFAULTS
    monkeypatch.setattr(cloud, "_cache", None)
    assert cloud.assistant_sites("data") == DEFAULTS


def test_config_limit_keeps_route_and_no_immediate_retry(module, monkeypatch):
    monkeypatch.setattr(cloud, "_cache", cloud._merge({"assistant_routes": block(config=["extra"])}))
    seen = []

    def limited(kind, name, sites, **kwargs):
        seen.append(sites)
        return 429, b"", {"Retry-After": "20"}

    monkeypatch.setattr(module, "resource", limited)
    cloud.refresh()
    assert seen == [[EXTRA, *DEFAULTS]] and cloud.assistant_sites("config") == seen[0]


@pytest.mark.parametrize("status", [401, 403, 429, 503])
def test_config_recovery_after_restart_only_discards_refused_route(module, monkeypatch, status):
    raw = {"assistant_routes": block(config=["extra"], data=["extra"]), "future_field": True}
    module.files["config", ""] = json.dumps(raw).encode()
    cloud.refresh()
    seen = []

    def refused(kind, name, sites, **kwargs):
        seen.append(sites)
        return status, b"", {}

    monkeypatch.setattr(module, "resource", refused)
    cloud.refresh()
    assert seen == [[EXTRA, *DEFAULTS]]
    monkeypatch.setattr(cloud, "_cache", None)
    assert cloud.assistant_sites("config") == (DEFAULTS if status in (401, 403) else [EXTRA, *DEFAULTS])
    assert cloud.assistant_sites("data") == [EXTRA]
    assert json.loads(cloud._path().read_text(encoding="utf-8"))["future_field"] is True


def test_slow_response_cannot_undo_a_later_withdrawal(module, monkeypatch):
    started, resume = threading.Event(), threading.Event()

    def fetch(*args):
        reply = requests.Response()
        reply.status_code = 200
        if not started.is_set():
            started.set()
            assert resume.wait(5)
            reply._content = json.dumps({"assistant_routes": block(data=["extra"])}).encode()
        else:
            reply._content = b"{}"
        return reply

    monkeypatch.setattr(cloud, "fetch", fetch)
    first = threading.Thread(target=cloud.refresh)
    first.start()
    try:
        assert started.wait(5)
        cloud.refresh()
    finally:
        resume.set()
        first.join(timeout=5)
    assert not first.is_alive() and cloud.assistant_sites("data") == DEFAULTS
    assert json.loads(cloud._path().read_text(encoding="utf-8")) == {}


def test_snapshot_and_first_successful_range_are_stable(module, monkeypatch):
    cfg = cloud._merge({"assistant_routes": block(data=["extra", "backup", "first"])})
    order = tuple(cloud.assistant_sites("data", cfg))
    monkeypatch.setattr(cloud, "_cache", cloud._merge({}))
    cloud.fetch("official://data/latest.json", sites_snapshot=order)
    assert module.calls[-1][2] == list(order)
    monkeypatch.setattr(official, "CHUNK", 2)
    module.files["data", "part"] = b"abcdef"
    original = module.resource

    def ranged(kind, name, sites, **kwargs):
        status, body, meta = original(kind, name, sites, **kwargs)
        return status, body, {**meta, "X-Route-Index": str(sites.index(BACKUP_SITE))}

    monkeypatch.setattr(module, "resource", ranged)
    assert official.download("data", "part", order) == b"abcdef"
    assert [call[2] for call in module.calls[1:]] == [list(order), [BACKUP_SITE], [BACKUP_SITE]]
    assert cloud.assistant_sites("data") == DEFAULTS


def test_old_module_ignores_new_policy(fake_official):
    cfg = cloud._merge({"assistant_routes": block(data=["extra"]), "site": {"urls": [BACKUP_SITE]}})
    assert not cfg["assistant_routes"] and cloud.assistant_sites("data", cfg) == [BACKUP_SITE, SITE]


@pytest.mark.source
def test_no_module_never_adds_sites():
    cfg = cloud._merge({"assistant_routes": block(data=["extra"]), "site": {"urls": [EXTRA]}})
    assert cloud.assistant_sites("data", cfg) == []


def persistent(*locked, **routes):
    return {"version": 2, "routes": routes, "no_fallback": list(locked)}


@pytest.mark.parametrize("bad", [
    {"version": 2.0}, {"version": True}, {"expires_at": 0}, {"no_fallback": ["unknown"]},
    {"no_fallback": ["config"]}, {"no_fallback": ["data", "data"]}, {"no_fallback": [{}]},
    {"no_fallback": "data"}, {"no_fallback": None}, {"routes": {"data": ["first", "extra"]}},
    {"routes": {"config": ["extra"]}}, {"routes": {"data": ["bad"]}}, {"reset": True},
])
def test_reject_invalid_persistent_policy(module, bad):
    bad = persistent("data", data=["extra"], config=["extra"]) | bad
    assert not cloud._merge({"assistant_routes": bad})["assistant_routes"]


def test_persistent_routes_require_deliberate_replacement_or_reset(module, monkeypatch):
    active = persistent("data", data=["extra"], config=["extra"])
    def refresh(payload):
        module.files["config", ""] = json.dumps(payload).encode()
        cloud.refresh()
        monkeypatch.setattr(cloud, "_cache", None)
        return cloud.get()
    refresh({"assistant_routes": active})
    far_future = time.time() + 400 * 86400
    monkeypatch.setattr(cloud.time, "time", lambda: far_future)
    for bad in ({}, {"version": 2, "reset": 1}, {"version": 2.0, "reset": True},
                {"version": 2, "reset": True, "unexpected": 1}, block(data=["first"]),
                {"version": 2, "no_fallback": [], "routes": {"data": ["unknown"]}}, None):
        payload = {"update": {"paused": True}}
        if bad is not None:
            payload["assistant_routes"] = bad
        cfg = refresh(payload)
        assert cfg["update"]["paused"] and cfg["assistant_routes"] == active
        assert cloud.assistant_sites("data") == [EXTRA] and cloud.single_site("data")
        assert cloud.assistant_sites("config") == [EXTRA, *DEFAULTS]
    refresh({"assistant_routes": persistent(data=["backup", "extra"])})
    assert not cloud.single_site("data") and cloud.assistant_sites("data") == [BACKUP_SITE, EXTRA]
    refresh({"assistant_routes": {"version": 2, "reset": True}})
    assert cloud.assistant_sites("data") == DEFAULTS and not cloud.get()["assistant_routes"]


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("persistent_mode", [False, True])
def test_temporary_failure_cannot_mask_concurrent_rejection(module, monkeypatch, status, persistent_mode):
    from concurrent.futures import ThreadPoolExecutor
    rule = (persistent("data", data=["extra"], config=["backup"]) if persistent_mode
            else block(data=["extra"], config=["backup"]))
    module.files["config", ""] = json.dumps({"assistant_routes": rule, "future_field": True}).encode()
    cloud.refresh()
    started, release = threading.Event(), threading.Event()
    both = threading.Barrier(2)

    def request(*args, **kwargs):
        first = not started.is_set()
        started.set()
        both.wait(5)
        if not first:
            assert release.wait(5)
        return (503 if first else status), b"", {}

    monkeypatch.setattr(module, "resource", request)
    with ThreadPoolExecutor(2) as pool:
        early = pool.submit(cloud.refresh)
        assert started.wait(5)
        late = pool.submit(cloud.refresh)
        try:
            early.result(timeout=5)
            assert cloud.assistant_sites("config") == DEFAULTS
        finally:
            release.set()
        late.result(timeout=5)
    monkeypatch.setattr(cloud, "_cache", None)
    assert cloud.assistant_sites("config") == DEFAULTS
    assert cloud.assistant_sites("data") == [EXTRA] and cloud.single_site("data") == persistent_mode
    assert json.loads(cloud._path().read_text(encoding="utf8"))["future_field"]


@pytest.mark.parametrize("status", [401, 403])
def test_rejection_while_saving_cannot_lose_new_business_routes(module, monkeypatch, status):
    from concurrent.futures import ThreadPoolExecutor

    module.files["config", ""] = b'{"future_field":"old"}'
    cloud.refresh()
    rule = persistent("data", data=["extra"], config=["backup"])
    module.files["config", ""] = json.dumps({"assistant_routes": rule, "future_field": "new"}).encode()
    saving, release, withdrawing = threading.Event(), threading.Event(), threading.Event()
    dumps, write_lock = json.dumps, cloud._write_lock

    def slow_encode(obj, **kwargs):
        # 复现读者已看见新策略，但写线程还没有把这一代配置交给文件系统。
        if isinstance(obj, dict) and obj.get("assistant_routes") == rule and not saving.is_set():
            saving.set()
            assert release.wait(5)
        return dumps(obj, **kwargs)

    class ObservedWriter:
        def __enter__(self):
            if saving.is_set() and cloud.assistant_sites("config") == DEFAULTS:
                withdrawing.set()
            return write_lock.__enter__()

        def __exit__(self, *exc):
            return write_lock.__exit__(*exc)

    monkeypatch.setattr(json, "dumps", slow_encode)
    monkeypatch.setattr(cloud, "_write_lock", ObservedWriter())
    with ThreadPoolExecutor(2) as pool:
        writer = pool.submit(cloud.refresh)
        try:
            assert saving.wait(5)
            assert cloud.assistant_sites("config") == [BACKUP_SITE, SITE]
            monkeypatch.setattr(module, "resource", lambda *a, **kw: (status, b"", {}))
            refusal = pool.submit(cloud.refresh)
            assert withdrawing.wait(5)
        finally:
            release.set()
        writer.result(timeout=5)
        refusal.result(timeout=5)
    monkeypatch.setattr(cloud, "_cache", None)
    assert cloud.assistant_sites("config") == DEFAULTS
    assert cloud.assistant_sites("data") == [EXTRA] and cloud.single_site("data")
    assert json.loads(cloud._path().read_text(encoding="utf8"))["future_field"] == "new"


def test_late_rejection_cannot_undo_successful_same_value_refresh(module, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    raw = json.dumps({"assistant_routes": persistent("data", data=["extra"], config=["backup"])}).encode()
    module.files["config", ""] = raw
    cloud.refresh()
    started, release = threading.Event(), threading.Event()
    def request(*args, **kwargs):
        if started.is_set():
            return 200, raw, {}
        started.set()
        assert release.wait(5)
        return 403, b"", {}
    monkeypatch.setattr(module, "resource", request)
    with ThreadPoolExecutor(1) as pool:
        old = pool.submit(cloud.refresh)
        try:
            assert started.wait(5)
            cloud.refresh()
        finally:
            release.set()
        old.result(timeout=5)
    monkeypatch.setattr(cloud, "_cache", None)
    assert cloud.assistant_sites("config") == [BACKUP_SITE, SITE]


@pytest.mark.site
def test_isolated_update_does_not_probe_mirrors_redirect_or_fetch_old_installer(module, monkeypatch):
    cfg = cloud._merge({"assistant_routes": persistent("update", update=["extra"]),
                        "mirrors": {k: [SITE + "/u/{version}"] for k in ("update", "update_pack")}})
    monkeypatch.setattr(cloud, "_cache", cfg)
    assert patch.sources_for("1.4") == patch.manifest_sources("1.4") == [EXTRA + "/u/1.4"]
    assert not cloud.mirrors("update_pack") and not patch.mirror_sources("1.4")
    calls = []
    def respond(url, **kwargs):
        calls.append(url)
        assert kwargs.get("allow_redirects") is False
        raise requests.ConnectionError("unavailable")
    monkeypatch.setattr(requests, "get", respond)
    assert update.check("1.0") is None
    with pytest.raises(requests.ConnectionError):
        update.check("1.0", strict=True)
    with pytest.raises(requests.ConnectionError):
        cloud.get_update(SITE + "/installer.exe")
    assert calls == [EXTRA + "/u/latest.json"] * 2


def test_isolated_data_and_official_keep_cache_during_outage(module, tmp_path, monkeypatch):
    from lolhex.data import public
    from lolhex.data.official import ManagedOfficial
    cfg = cloud._merge({"assistant_routes": persistent("data", "official", data=["extra"], official=["extra"]),
                        "mirrors": {"official": [SITE + "/legacy"], "data": [SITE + "/old"],
                                    "update_pack": [SITE + "/u/{version}"]}})
    monkeypatch.setattr(cloud, "_cache", cfg)
    assert cloud.mirrors("update_pack") == [SITE + "/u/{version}"]
    stats = public.PublicStore(tmp_path / "stats")
    official_data = ManagedOfficial(tmp_path / "official", minutes=lambda: 60)
    assert stats.base_urls == ["official://data"]
    assert official_data._config()[1] == ("official://official",)
    old, old_revision = stats.dataset.revision, official_data.snapshot.revision
    module.down = True
    assert not stats.sync_data(force=True) and stats.sync_error
    assert not official_data.sync(force=True) and official_data.last_error
    assert stats.dataset.revision == old and official_data.snapshot.revision == old_revision
    assert [(c[0], c[2]) for c in module.calls] == [("data", [EXTRA]), ("official", [EXTRA])]
    assert cloud.assistant_sites("config") == DEFAULTS


def test_single_site_update_rejects_redirect(module, monkeypatch):
    monkeypatch.setattr(cloud, "_cache", cloud._merge({
        "assistant_routes": persistent("update", update=["extra"])}))
    def redirect(url, **kwargs):
        assert kwargs["allow_redirects"] is False
        reply = requests.Response()
        reply.status_code = 302
        reply.headers["Location"] = SITE + "/legacy"
        reply._content_consumed = True
        return reply
    monkeypatch.setattr(requests, "get", redirect)
    with pytest.raises(requests.ConnectionError):
        cloud.get_update(EXTRA + "/u/latest.json")


def test_deferred_log_request_obeys_current_ticket_and_route(module, monkeypatch, tmp_path):
    ident = "0123456789abcdef"
    settings = Settings.load(tmp_path / "settings.json")
    settings.install_id = ident
    old = cloud._merge({"logs": {"request": [ident, ident + ":t2"]}})

    def read(*args):
        raise AssertionError("已撤回的点名不能再读日志")

    monkeypatch.setattr(logupload, "_read_recent", read)
    monkeypatch.setattr(cloud, "_cache", cloud._merge({}))
    assert logupload.maybe_upload(settings, old) == [] and not module.calls
    monkeypatch.setattr(logupload, "_read_recent", lambda *_: b"sample\n")
    monkeypatch.setattr(cloud, "_cache", cloud._merge({
        "assistant_routes": persistent("logs", logs=["backup"]),
        "logs": {"request": [ident + ":t2"]}}))
    assert logupload.maybe_upload(settings, old) == [ident + ":t2"]
    assert [call[:3] for call in module.calls] == [("logs", "", [BACKUP_SITE])]


@pytest.mark.parametrize("action", ["withdraw", "shrink", "move"])
def test_recheck_logs_after_preparing_body(module, monkeypatch, tmp_path, action):
    ident = "0123456789abcdef"
    settings = Settings.load(tmp_path / "settings.json")
    settings.install_id = ident
    old = cloud._merge({"logs": {"request": [ident]}})
    monkeypatch.setattr(cloud, "_cache", old)
    monkeypatch.setattr(logupload, "_read_recent", lambda *_: b"sample data " * 6900 + b"\n")
    pack = logupload._pack

    def prepare(raw):
        log_rule = {"request": [] if action == "withdraw" else [ident]}
        if action == "shrink":
            log_rule["max_kb"] = 64
        monkeypatch.setattr(cloud, "_cache", cloud._merge({
            "assistant_routes": persistent("logs", logs=["backup"]), "logs": log_rule}))
        return pack(raw)

    monkeypatch.setattr(logupload, "_pack", prepare)
    done = logupload.maybe_upload(settings, old)
    if action == "move":
        assert done == [ident] and [call[:3] for call in module.calls] == [("logs", "", [BACKUP_SITE])]
    else:
        assert done == [] and not module.calls and "logs_tries" not in settings.extra


def test_unrelated_uses_keep_their_own_order_when_data_pinned(module, monkeypatch):
    cfg = cloud._merge({"assistant_routes": persistent("data", data=["extra"], logs=["backup", "first"]),
                        "mirrors": {"official": [SITE + "/legacy"]}})
    monkeypatch.setattr(cloud, "_cache", cfg)
    assert cloud.assistant_sites("logs") == [BACKUP_SITE, SITE]
    assert cloud.assistant_sites("rank") == DEFAULTS
    assert cloud.mirrors("official") == [SITE + "/legacy"]
    assert cloud.site() == SITE and cloud.assistant_sites("config") == DEFAULTS
