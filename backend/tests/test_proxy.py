"""User proxy changes, encrypted persistence and failures across the real app."""
from __future__ import annotations

import copy
import json
import threading
from types import SimpleNamespace
from urllib.parse import parse_qs, quote, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from piktidy_v2.app import create_app
from piktidy_v2.errors import AppError
from piktidy_v2.proxy import MAX_SUBSCRIPTION, UNAVAILABLE_PROXY, ProxyManager
from piktidy_v2.proxy_nodes import node_id, parse_node

from test_app_subscriptions import NOW, actor_release, runtime_at
from test_integrations import MAGNET


UUID = "11111111-2222-4333-8444-555555555555"
DIRECT = "http://fixture-user:fixture-password@proxy.example:7890"
SUBSCRIPTION = "https://airport.example/subscribe?token=fixture-airport-secret"
DIRECT_PASSWORD = urlsplit(DIRECT).netloc.rsplit("@", 1)[0].split(":", 1)[1]
SUBSCRIPTION_SECRET = parse_qs(urlsplit(SUBSCRIPTION).query)["token"][0]


def node(name="香港 01", host="one.example"):
    return f"vless://{UUID}@{host}:443?security=tls&type=ws&host=cdn.example&path=%2Fsocket#{quote(name)}"


class FakeCore:
    version = "v1.19.34"

    def __init__(self, factory, directory, bootstrap_proxy=None, direct_hosts=None):
        self.factory = factory
        self.directory = directory
        self.bootstrap = bootstrap_proxy
        self.direct_hosts = direct_hosts
        self.endpoint = f"http://127.0.0.1:{18000 + len(factory.instances)}"
        self.running = False
        self.starts, self.selections = [], []
        self.closed = 0
        self.selected = None
        factory.instances.append(self)

    def start(self, nodes, selected):
        self.starts.append((copy.deepcopy(nodes), selected))
        if self.factory.gate:
            entered, release = self.factory.gate
            entered.set()
            if not release.wait(3):
                raise RuntimeError("synthetic core gate timed out")
        if self.factory.fail_start:
            raise AppError("PROXY_CORE_READY", "代理核心暂时无法启动。", 502)
        self.running, self.selected = True, selected
        return self.endpoint

    def select(self, identifier):
        if self.factory.fail_select:
            raise AppError("PROXY_CORE_SELECTION", "节点切换未完成。", 502)
        self.selections.append(identifier)
        self.selected = identifier

    def close(self):
        self.running = False
        self.closed += 1


class CoreFactory:
    def __init__(self):
        self.instances = []
        self.fail_start = self.fail_select = False
        self.gate = None

    def __call__(self, *args, **kwargs):
        return FakeCore(self, *args, **kwargs)


class Feed:
    def __init__(self):
        self.content = (node() + "\n" + node("日本 02", "two.example")).encode()
        self.calls = []
        self.error = None

    def __call__(self, address, endpoint):
        self.calls.append((address, endpoint))
        if self.error:
            raise self.error
        return self.content


@pytest.fixture
def world(tmp_path):
    runtime, cloud, search, releases = runtime_at(tmp_path)
    factory, feed = CoreFactory(), Feed()
    runtime.proxy.core_factory, runtime.proxy.fetcher = factory, feed
    yield runtime, cloud, factory, feed, releases
    runtime.close()


def test_saved_direct_proxy_is_compatible_encrypted_and_retained_after_restart(world):
    runtime, cloud, factory, _, _ = world
    runtime.settings.save({"proxy": DIRECT})
    assert runtime.settings.read()["proxy"] == DIRECT
    assert runtime.settings.public()["proxy_configured"]
    public = runtime.proxy.public()
    assert public["source_label"] == "http://proxy.example:7890" and public["mode"] == "direct"
    assert DIRECT_PASSWORD not in json.dumps(public)
    assert DIRECT.encode() not in runtime.config.database.read_bytes()
    restarted = ProxyManager(runtime.store, runtime.vault, runtime.config.data_dir, core_factory=factory)
    restarted.start()
    assert restarted.effective_url() == DIRECT and not factory.instances
    restarted.close()
    assert not cloud.writes


def test_legacy_direct_secret_is_used_without_overwriting_it_on_read(world):
    runtime, _, factory, _, _ = world
    runtime.store.save("secrets", "proxy", {"ciphertext": runtime.vault.encrypt(DIRECT)})
    assert runtime.proxy.public()["mode"] == "direct" and runtime.proxy.effective_url() == DIRECT
    assert not runtime.store.get("network_proxy", "main") and not factory.instances


def test_node_is_encrypted_and_public_state_contains_no_auth_or_raw_source(world):
    runtime, cloud, factory, _, _ = world
    runtime.proxy.configure({"mode": "direct", "input": DIRECT})
    result = runtime.proxy.configure({"mode": "node", "input": node()})
    assert result["nodes"] == [{"id": node_id(parse_node(node())), "name": "香港 01", "type": "vless"}]
    assert result["core_version"] == "v1.19.34" and result["status"] == "ready"
    assert factory.instances[-1].bootstrap == DIRECT
    assert runtime.settings.read()["proxy"] == factory.instances[-1].endpoint
    raw = json.dumps(result) + json.dumps(runtime.settings.public()) + json.dumps(runtime.store.all("network_proxy"))
    assert all(secret not in raw for secret in (UUID, DIRECT_PASSWORD, "vless://", "cdn.example", "/socket"))
    assert node().encode() not in runtime.config.database.read_bytes()
    assert not cloud.writes


@pytest.mark.parametrize("mode,input_value", [("direct", DIRECT), ("node", node()), ("subscription", SUBSCRIPTION)])
def test_disabling_preserves_source_and_blank_input_reenables_after_restart(world, mode, input_value):
    runtime, _, factory, feed, _ = world
    original = runtime.proxy.configure({"mode": mode, "input": input_value})
    disabled = runtime.proxy.configure({"mode": "off"})
    assert disabled["configured"] and disabled["saved_mode"] == mode and disabled["status"] == "disabled"
    assert not runtime.settings.public()["proxy_configured"] and runtime.settings.read()["proxy"] is None
    assert disabled["selected_node_id"] == original["selected_node_id"]
    assert all(not core.running for core in factory.instances)
    restarted = ProxyManager(runtime.store, runtime.vault, runtime.config.data_dir, core_factory=factory, fetcher=feed)
    try:
        fetches = len(feed.calls)
        restored = restarted.configure({"mode": mode})
        assert restored["mode"] == mode and restored["status"] == "ready"
        assert restored["selected_node_id"] == original["selected_node_id"] and len(feed.calls) == fetches
    finally:
        restarted.close()


def test_select_switches_existing_core_immediately_and_restart_uses_saved_selection(world):
    runtime, _, factory, feed, _ = world
    state = runtime.proxy.configure({"mode": "subscription", "input": SUBSCRIPTION})
    endpoint, revision = runtime.proxy.connection()
    selected = state["nodes"][1]["id"]
    changed = runtime.proxy.select(selected)
    assert changed["selected_node_id"] == selected and runtime.proxy.connection() == (endpoint, revision + 1)
    assert factory.instances[-1].selections == [selected] and len(factory.instances[-1].starts) == 1
    runtime.proxy.close()
    restarted = ProxyManager(runtime.store, runtime.vault, runtime.config.data_dir, core_factory=factory, fetcher=feed)
    try:
        restarted.start()
        assert restarted.public()["selected_node_id"] == selected and factory.instances[-1].selected == selected
        assert len(feed.calls) == 1
    finally:
        restarted.close()


def test_subscription_refresh_uses_current_proxy_and_keeps_selected_node_when_name_changes(world):
    runtime, _, factory, feed, _ = world
    runtime.proxy.configure({"mode": "direct", "input": DIRECT})
    state = runtime.proxy.configure({"mode": "subscription", "input": SUBSCRIPTION})
    assert feed.calls[-1] == (SUBSCRIPTION, DIRECT)
    selected = state["nodes"][1]["id"]
    runtime.proxy.select(selected)
    old_core = runtime.proxy.core
    feed.content = (node("日本 02 新名字", "two.example") + "\n" + node()).encode()
    changed = runtime.proxy.refresh()
    assert feed.calls[-1] == (SUBSCRIPTION, old_core.endpoint)
    assert changed["selected_node_id"] == selected and changed["nodes"][0]["name"] == "日本 02 新名字"
    assert not old_core.running and runtime.proxy.core.running and runtime.proxy.core is factory.instances[-1]


def test_bad_rows_are_skipped_but_a_failed_update_keeps_the_whole_last_working_config(world):
    runtime, _, _, feed, _ = world
    feed.content += b"\nssr://unsupported-synthetic-row"
    state = runtime.proxy.configure({"mode": "subscription", "input": SUBSCRIPTION})
    assert len(state["nodes"]) == 2 and state["warnings"]
    before = runtime.store.get("network_proxy", "main")
    endpoint = runtime.proxy.effective_url()
    feed.error = AppError("SUBSCRIPTION_NETWORK", "订阅读取失败，已保存节点会保留。", 502)
    with pytest.raises(AppError, match="已保存节点会保留"):
        runtime.proxy.refresh()
    assert runtime.store.get("network_proxy", "main") == before and runtime.proxy.effective_url() == endpoint
    feed.error, feed.content = None, b"ssr://only-unsupported"
    with pytest.raises(AppError):
        runtime.proxy.refresh()
    assert runtime.store.get("network_proxy", "main") == before and runtime.proxy.effective_url() == endpoint


def test_failed_candidate_core_keeps_old_process_data_and_endpoint(world):
    runtime, _, factory, _, _ = world
    runtime.proxy.configure({"mode": "node", "input": node()})
    old_core, old_endpoint = runtime.proxy.core, runtime.proxy.effective_url()
    before = runtime.store.get("network_proxy", "main")
    factory.fail_start = True
    with pytest.raises(AppError, match="暂时无法启动"):
        runtime.proxy.configure({"mode": "node", "input": node("新节点", "new.example")})
    assert runtime.proxy.core is old_core and old_core.running and old_core.closed == 0
    assert factory.instances[-1].closed == 1 and runtime.proxy.effective_url() == old_endpoint
    assert runtime.store.get("network_proxy", "main") == before


def test_database_failure_closes_candidate_without_stopping_or_restarting_old_core(world, monkeypatch):
    runtime, _, factory, _, _ = world
    runtime.proxy.configure({"mode": "node", "input": node()})
    old_core, before = runtime.proxy.core, runtime.store.get("network_proxy", "main")
    save = runtime.store.save

    def reject(collection, *args, **kwargs):
        if collection == "network_proxy":
            raise OSError("synthetic disk failure")
        return save(collection, *args, **kwargs)

    monkeypatch.setattr(runtime.store, "save", reject)
    with pytest.raises(OSError, match="synthetic disk failure"):
        runtime.proxy.configure({"mode": "node", "input": node("新节点", "new.example")})
    assert old_core.running and not old_core.closed and len(old_core.starts) == 1
    assert not factory.instances[-1].running and factory.instances[-1].closed == 1
    assert runtime.proxy.core is old_core and runtime.proxy.effective_url() == old_core.endpoint
    assert runtime.store.get("network_proxy", "main") == before


def test_compat_settings_and_proxy_changes_commit_in_one_transaction(world, monkeypatch):
    runtime, _, _, _, _ = world
    runtime.settings.save({"proxy": DIRECT})
    before = runtime.settings.public()
    save = runtime.store.save

    def reject(collection, *args, **kwargs):
        if collection == "network_proxy":
            raise OSError("synthetic disk failure")
        return save(collection, *args, **kwargs)

    monkeypatch.setattr(runtime.store, "save", reject)
    with pytest.raises(OSError):
        runtime.settings.save({"proxy": "socks5://other.example:1080", "keep_subtitles": False})
    assert runtime.settings.public() == before and runtime.settings.read()["proxy"] == DIRECT


def test_select_failure_and_database_failure_restore_saved_selection(world, monkeypatch):
    runtime, _, factory, _, _ = world
    state = runtime.proxy.configure({"mode": "subscription", "input": SUBSCRIPTION})
    old_id, new_id = state["selected_node_id"], state["nodes"][1]["id"]
    factory.fail_select = True
    with pytest.raises(AppError):
        runtime.proxy.select(new_id)
    assert runtime.proxy.public()["selected_node_id"] == old_id
    factory.fail_select = False
    save = runtime.store.save

    def reject(collection, *args, **kwargs):
        if collection == "network_proxy":
            raise OSError("synthetic disk failure")
        return save(collection, *args, **kwargs)

    monkeypatch.setattr(runtime.store, "save", reject)
    with pytest.raises(OSError):
        runtime.proxy.select(new_id)
    assert runtime.proxy.core.selected == old_id and runtime.proxy.public()["selected_node_id"] == old_id


def test_saved_core_failure_is_fail_closed_and_does_not_break_openlist(world):
    runtime, cloud, factory, _, _ = world
    runtime.proxy.configure({"mode": "node", "input": node()})
    runtime.proxy.close()
    factory.fail_start = True
    runtime.proxy.start()
    assert runtime.settings.read()["proxy"] == UNAVAILABLE_PROXY and runtime.proxy.public()["status"] == "error"
    inspection = runtime.settings.test()
    assert inspection["account"]["username"] and not cloud.writes
    attempts = sum(len(core.starts) for core in factory.instances)
    runtime.settings.read()
    assert sum(len(core.starts) for core in factory.instances) == attempts
    factory.fail_start = False
    runtime.proxy.tester = lambda endpoint: None
    assert runtime.proxy.test()["test"]["ok"] and runtime.proxy.public()["status"] == "ready"


def test_test_connection_records_safe_failure_without_changing_source_or_selection(world):
    runtime, _, _, _, _ = world
    runtime.proxy.configure({"mode": "node", "input": node()})
    endpoint = runtime.proxy.effective_url()
    calls = []
    runtime.proxy.tester = calls.append
    good = runtime.proxy.test()
    assert calls == [endpoint] and good["test"]["ok"] and good["nodes"][0]["latency_ms"] >= 1

    def failure(_):
        raise httpx.ProxyError(DIRECT_PASSWORD + " must not be shown")

    runtime.proxy.tester = failure
    bad = runtime.proxy.test()
    assert not bad["test"]["ok"] and bad["selected_node_id"] == good["selected_node_id"]
    assert DIRECT_PASSWORD not in json.dumps(bad) and runtime.proxy.effective_url() == endpoint


def test_proxy_changes_invalidate_public_sources_without_touching_metatube_health_or_schedule(world):
    runtime, _, _, _, releases = world
    runtime.downloads.metadata_cache["old"] = (NOW + 900, {})
    releases.catalog = SimpleNamespace(next_check=NOW + 3600)
    active = runtime.subscriptions.create({"kind": "actor", "provider": "r18dev", "source_id": "Fixture A"})
    paused = runtime.subscriptions.create({"kind": "actor", "provider": "r18dev", "source_id": "Fixture B", "paused": True})
    direct = runtime.subscriptions.create({"kind": "actor", "provider": "metatube", "source_id": "Fixture C"})
    for value in (active, paused, direct):
        value["next_refresh_at"] = NOW + 3600
        runtime.store.save("subscriptions", value["id"], value)
    runtime.store.save("provider_health", "r18dev", {"status": "blocked"})
    saved_direct_health = runtime.store.save("provider_health", "metatube", {"status": "blocked", "message": "FANZA region restriction"})
    runtime.store.save("provider_health", "tvmaze", {"status": "rate_limited", "retry_at": NOW + 300})
    runtime.proxy.configure({"mode": "direct", "input": DIRECT})
    assert not runtime.downloads.metadata_cache and releases.catalog.next_check == 0
    assert not runtime.store.get("provider_health", "r18dev")
    assert runtime.store.get("provider_health", "metatube") == saved_direct_health
    assert runtime.store.get("provider_health", "tvmaze")["status"] == "rate_limited"
    assert runtime.store.get("subscriptions", active["id"])["next_refresh_at"] == NOW
    assert runtime.store.get("subscriptions", paused["id"])["next_refresh_at"] == NOW + 3600
    assert runtime.store.get("subscriptions", direct["id"])["next_refresh_at"] == NOW + 3600


def test_release_identity_does_not_wait_for_proxy_lock_inside_inbox_transaction(world):
    runtime, cloud, factory, _, releases = world
    subscription = runtime.subscriptions.create({"kind": "actor", "provider": "metatube", "source_id": "Fixture A"})
    releases.feeds["Fixture A"] = {"timezone": "UTC", "releases": [actor_release("ABF-00306", "2026-12-01")]}
    entered, release, checked = threading.Event(), threading.Event(), threading.Event()
    factory.gate = (entered, release)
    errors = []

    def configure():
        try:
            runtime.proxy.configure({"mode": "node", "input": node()})
        except BaseException as error:
            errors.append(error)

    def check():
        try:
            runtime.subscriptions.check(subscription["id"])
        except BaseException as error:
            errors.append(error)
        finally:
            checked.set()

    switching = threading.Thread(target=configure, daemon=True)
    checking = threading.Thread(target=check, daemon=True)
    switching.start()
    try:
        assert entered.wait(1)
        checking.start()
        assert checked.wait(1), "inbox identity tried to acquire the proxy lock while holding the DB writer"
    finally:
        release.set()
        switching.join(timeout=3)
        if checking.ident:
            checking.join(timeout=3)
    assert not errors and not switching.is_alive() and not checking.is_alive()
    assert runtime.store.all("updates")[0]["item_key"] == "av:abf-306" and not cloud.writes


def test_openlist_and_manual_download_preview_remain_usable_while_node_import_is_waiting(world):
    runtime, cloud, factory, _, _ = world
    entered, release, inspected = threading.Event(), threading.Event(), threading.Event()
    factory.gate = entered, release
    results, errors = [], []

    def configure():
        try:
            runtime.proxy.configure({"mode": "node", "input": node()})
        except BaseException as error:
            errors.append(error)

    def inspect():
        try:
            results.append(runtime.settings.test())
            results.append(runtime.downloads.prepare({"magnet": MAGNET}))
        except BaseException as error:
            errors.append(error)
        finally:
            inspected.set()

    switching, checking = threading.Thread(target=configure, daemon=True), threading.Thread(target=inspect, daemon=True)
    switching.start()
    try:
        assert entered.wait(2)
        checking.start()
        assert inspected.wait(1), "OpenList waited for the unrelated proxy import lock"
    finally:
        release.set()
        switching.join(timeout=3)
        if checking.ident:
            checking.join(timeout=3)
    assert not errors and len(results) == 2 and results[1]["can_download"] and not cloud.writes


def test_late_metadata_failure_from_old_proxy_does_not_cache_over_new_proxy(world):
    runtime, cloud, _, _, _ = world
    runtime.settings.save({"tmdb_key": "synthetic-metadata-key"})
    runtime.proxy.configure({"mode": "direct", "input": DIRECT})
    entered, release = threading.Event(), threading.Event()
    calls, first, errors = [], [], []

    def match(title, category, key, proxy):
        calls.append(proxy)
        if len(calls) == 1:
            entered.set()
            if not release.wait(3):
                raise RuntimeError("synthetic metadata gate timed out")
            return {}
        return {"metadata_id": "tmdb:14", "year": 2024}

    def preview():
        try:
            first.append(runtime.downloads.prepare({"magnet": MAGNET}))
        except BaseException as error:
            errors.append(error)

    runtime.downloads.metadata_matcher = match
    checking = threading.Thread(target=preview, daemon=True)
    checking.start()
    try:
        assert entered.wait(2)
        runtime.proxy.configure({"mode": "direct", "input": "socks5://new.example:1080"})
    finally:
        release.set()
        checking.join(timeout=3)
    current = runtime.downloads.prepare({"magnet": MAGNET})
    assert not errors and first[0]["work"]["metadata_id"] is None
    assert current["work"]["metadata_id"] == "tmdb:14" and calls == [DIRECT, "socks5://new.example:1080"]
    assert not cloud.writes


@pytest.mark.parametrize("address", [
    "file:///private", "https://user:password@airport.example/sub", "https://airport.example:0/sub",
    "https://airport.example/sub#secret", "https://airport.example/sub\nAuthorization: secret",
])
def test_invalid_subscription_addresses_never_fetch_or_replace_current_source(world, address):
    runtime, _, _, feed, _ = world
    runtime.proxy.configure({"mode": "direct", "input": DIRECT})
    before = runtime.store.get("network_proxy", "main")
    with pytest.raises(AppError) as error:
        runtime.proxy.configure({"mode": "subscription", "input": address})
    assert not feed.calls and runtime.store.get("network_proxy", "main") == before
    assert address not in json.dumps(error.value.public())


def test_subscription_http_requests_keep_proxy_on_redirect_and_bound_response(world, monkeypatch):
    runtime, _, _, _, _ = world
    runtime.proxy.fetcher = None
    requests, client_options = [], []
    client = httpx.Client

    def handler(request):
        requests.append(request)
        if request.url.path == "/subscribe":
            return httpx.Response(302, headers={"location": "https://cdn.airport.example/list"})
        return httpx.Response(200, content=node().encode())

    def transport_client(**kwargs):
        client_options.append(dict(kwargs))
        kwargs.pop("proxy", None)
        return client(**kwargs, transport=httpx.MockTransport(handler))

    monkeypatch.setattr("piktidy_v2.proxy.httpx.Client", transport_client)
    runtime.proxy.configure({"mode": "direct", "input": DIRECT})
    state = runtime.proxy.configure({"mode": "subscription", "input": SUBSCRIPTION})
    assert state["mode"] == "subscription" and len(requests) == 2
    assert client_options[0]["proxy"] == DIRECT and client_options[0]["trust_env"] is False
    assert requests[1].url.host == "cdn.airport.example" and "authorization" not in requests[1].headers
    before = runtime.store.get("network_proxy", "main")
    monkeypatch.setattr("piktidy_v2.proxy.MAX_SUBSCRIPTION", 20)
    with pytest.raises(AppError) as error:
        runtime.proxy.refresh()
    assert error.value.code == "SUBSCRIPTION_TOO_LARGE" and runtime.store.get("network_proxy", "main") == before


def test_failed_proxy_http_request_does_not_retry_subscription_direct(world, monkeypatch):
    runtime, _, _, _, _ = world
    runtime.proxy.fetcher = None
    calls = []
    client = httpx.Client

    def fail(request):
        calls.append(request)
        raise httpx.ProxyError(SUBSCRIPTION_SECRET)

    def transport_client(**kwargs):
        assert kwargs.pop("proxy") == DIRECT
        return client(**kwargs, transport=httpx.MockTransport(fail))

    monkeypatch.setattr("piktidy_v2.proxy.httpx.Client", transport_client)
    runtime.proxy.configure({"mode": "direct", "input": DIRECT})
    with pytest.raises(AppError) as error:
        runtime.proxy.configure({"mode": "subscription", "input": SUBSCRIPTION})
    assert len(calls) == 1 and runtime.proxy.effective_url() == DIRECT
    assert SUBSCRIPTION_SECRET not in json.dumps(error.value.public())


def test_oversized_injected_subscription_leaves_current_source_intact(world):
    runtime, _, _, feed, _ = world
    runtime.proxy.configure({"mode": "direct", "input": DIRECT})
    feed.content = b"x" * (MAX_SUBSCRIPTION + 1)
    with pytest.raises(AppError) as error:
        runtime.proxy.configure({"mode": "subscription", "input": SUBSCRIPTION})
    assert error.value.code == "SUBSCRIPTION_TOO_LARGE" and runtime.proxy.effective_url() == DIRECT


def test_new_proxy_routes_require_session_csrf_and_return_redacted_state(world):
    runtime, cloud, _, _, _ = world
    with TestClient(create_app(runtime=runtime), base_url="http://127.0.0.1:8090") as client:
        assert client.get("/api/proxy").status_code == 401
        session = client.get("/api/session").json()
        for path in ("/api/proxy", "/api/proxy/refresh", "/api/proxy/select", "/api/proxy/test"):
            assert client.post(path, json={"mode": "off", "node_id": "invalid"}).status_code == 403
        client.headers["X-CSRF-Token"] = session["csrf_token"]
        assert client.post("/api/proxy", json={"mode": {"bad": True}}).status_code == 422
        assert client.post("/api/proxy/select", json={"node_id": {"bad": True}}).status_code == 409
        configured = client.post("/api/proxy", json={"mode": "subscription", "input": SUBSCRIPTION})
        assert configured.status_code == 200 and UUID not in configured.text and SUBSCRIPTION_SECRET not in configured.text
        second = configured.json()["nodes"][1]["id"]
        assert client.post("/api/proxy/select", json={"node_id": second}).json()["selected_node_id"] == second
        runtime.proxy.tester = lambda endpoint: None
        assert client.post("/api/proxy/test", json={}).json()["test"]["ok"]
        assert client.post("/api/proxy/refresh", json={}).status_code == 200
        disabled = client.post("/api/proxy", json={"mode": "off"}).json()
        assert disabled["configured"] and disabled["saved_mode"] == "subscription"
        assert not client.get("/api/settings").json()["proxy_configured"]
    assert not cloud.writes


def test_remote_proxy_routes_do_not_allow_local_auto_session(world):
    runtime, _, _, _, _ = world
    runtime.config.local_mode = False
    with TestClient(create_app(runtime=runtime), base_url="http://127.0.0.1:8090") as client:
        assert not client.get("/api/session").json()["authenticated"]
        assert client.get("/api/proxy").status_code == 401
        assert client.post("/api/proxy", json={"mode": "off"}).status_code == 401


def test_reconfiguring_unchanged_subscription_without_refresh_preserves_last_refresh_at(world):
    runtime, _, _, _, _ = world
    clock = [1000.0]
    runtime.proxy.clock = lambda: clock[0]
    first = runtime.proxy.configure({"mode": "subscription", "input": SUBSCRIPTION})
    initial_refresh = first["last_refresh_at"]
    clock[0] += 3600
    reapplied = runtime.proxy.configure({"mode": "subscription", "input": SUBSCRIPTION})
    assert reapplied["last_refresh_at"] == initial_refresh
