"""Real threads and SQLite commits across proxy changes; all HTTP is synthetic."""
from __future__ import annotations

import copy
import gzip
import threading
import time

import httpx
import pytest

from piktidy_v2.errors import AppError
from piktidy_v2.integrations.r18catalog import R18Catalog
from piktidy_v2.integrations.releases import ReleaseService
from piktidy_v2.integrations.transport import IntegrationError
from piktidy_v2.integrations import r18catalog

from test_app_subscriptions import NOW, actor_release, runtime_at
from test_integrations import miniature_dump


OLD_PROXY = "http://old-fixture.example:7890"
NEW_PROXY = "http://new-fixture.example:7890"
LATEST = "https://r18dotdev.s3.eu-west-1.wasabisys.com/dumps/r18dotdev_dump_2026-12-01.sql.gz"
FEED = {"title": "Fixture Actor", "timezone": "UTC", "releases": []}


@pytest.fixture
def world(tmp_path):
    runtime, cloud, search, releases = runtime_at(tmp_path)
    runtime.proxy.configure({"mode": "direct", "input": OLD_PROXY})
    yield runtime, cloud, releases
    runtime.close()
    assert not cloud.writes


def action_thread(action):
    outcome = {"results": [], "errors": []}

    def run():
        try:
            outcome["results"].append(action())
        except BaseException as error:
            outcome["errors"].append(error)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, outcome


def finish(thread, release=None):
    if release is not None:
        release.set()
    thread.join(timeout=3)
    assert not thread.is_alive(), "network result thread did not finish"


def actor_subscription(runtime, name="Fixture Actor"):
    return runtime.subscriptions.create({"kind": "actor", "provider": "r18dev", "source_id": name})


@pytest.mark.parametrize("result_kind", ["success", "region_refused", "timeout"])
def test_metatube_check_does_not_wait_for_proxy_and_its_result_survives_proxy_change(world, tmp_path, result_kind):
    runtime, _, _ = world
    runtime.settings.save({"metatube_url": "http://metatube.test"})
    subscription = runtime.subscriptions.create({"kind": "actor", "provider": "metatube", "source_id": "Fixture Actor"})
    subscription["next_refresh_at"] = NOW + 3600
    runtime.store.save("subscriptions", subscription["id"], subscription)
    prior_health = runtime.store.save("provider_health", "metatube", {"status": "blocked", "message": "FANZA region restriction"})
    entered, release = threading.Event(), threading.Event()

    def handler(request):
        assert request.url.host == "metatube.test"
        entered.set()
        assert release.wait(3)
        if result_kind == "timeout":
            raise httpx.ReadTimeout("private direct-service timeout", request=request)
        if result_kind == "region_refused":
            return httpx.Response(500, json={"error": {"message": "not-available-in-your-region"}})
        return httpx.Response(200, json={"data": []})

    service = ReleaseService(runtime.settings, tmp_path / "metatube-catalog", httpx.MockTransport(handler))
    runtime.releases = runtime.subscriptions.releases = service
    thread = None
    try:
        # Another thread owns the proxy lock: a direct service check still starts.
        with runtime.proxy.lock:
            thread, outcome = action_thread(lambda: runtime.subscriptions.check(subscription["id"]))
            assert entered.wait(1), "MetaTube waited for the unrelated proxy lock"
            runtime.proxy.configure({"mode": "direct", "input": NEW_PROXY})
            assert runtime.store.get("provider_health", "metatube") == prior_health
            assert runtime.store.get("subscriptions", subscription["id"])["next_refresh_at"] == NOW + 3600
    finally:
        release.set()
        if thread is not None:
            finish(thread)

    persisted = runtime.store.get("subscriptions", subscription["id"])
    if result_kind == "success":
        assert not outcome["errors"] and len(outcome["results"]) == 1
        assert not outcome["results"][0].get("network_changed")
        assert runtime.store.get("provider_health", "metatube")["status"] == "ok"
        assert persisted["next_refresh_at"] == NOW + persisted["interval_minutes"] * 60
    else:
        assert not outcome["results"] and len(outcome["errors"]) == 1
        error = outcome["errors"][0]
        assert isinstance(error, AppError) and error.code == ("blocked" if result_kind == "region_refused" else "timeout")
        assert "private" not in str(error)
        assert persisted["next_refresh_at"] == NOW + 600
        assert runtime.store.get("provider_health", "metatube")["code"] == error.code
    assert subscription["id"] not in runtime.subscriptions.checking


@pytest.mark.parametrize("failure", [
    IntegrationError("blocked", "private old-route refusal", http_status=403),
    IntegrationError("timeout", "private old-route timeout", retryable=True),
    AppError("PROXY_CORE_UNAVAILABLE", "private old core diagnostic", 502),
])
def test_late_old_failure_cannot_block_new_route_or_delay_automatic_retry(world, failure):
    runtime, _, releases = world
    subscription = actor_subscription(runtime)
    runtime.store.save("provider_health", "r18dev", {"status": "blocked", "message": "previous route"})
    entered, release = threading.Event(), threading.Event()
    requests = []

    def fetch(_):
        requests.append(runtime.settings.read()["proxy"])
        if len(requests) == 1:
            entered.set()
            assert release.wait(3)
            raise failure
        return copy.deepcopy(FEED)

    releases.fetch = fetch
    thread, outcome = action_thread(lambda: runtime.subscriptions.check(subscription["id"]))
    try:
        assert entered.wait(1)
        runtime.proxy.configure({"mode": "direct", "input": NEW_PROXY})
        assert runtime.store.get("subscriptions", subscription["id"])["next_refresh_at"] == NOW
        assert runtime.store.get("provider_health", "r18dev") is None
    finally:
        finish(thread, release)
    assert not outcome["results"] and len(outcome["errors"]) == 1
    error = outcome["errors"][0]
    assert isinstance(error, AppError) and error.code == "NETWORK_CHANGED" and error.status == 409
    assert "private" not in str(error) and error.retryable
    assert runtime.store.get("provider_health", "r18dev") is None
    assert runtime.store.get("subscriptions", subscription["id"])["next_refresh_at"] == NOW
    assert subscription["id"] not in runtime.subscriptions.checking
    runtime.subscriptions.tick()
    assert requests == [OLD_PROXY, NEW_PROXY]
    assert runtime.store.get("provider_health", "r18dev")["status"] == "ok"


def test_late_old_success_keeps_releases_and_continuation_without_overwriting_new_health(world):
    runtime, _, releases = world
    subscription = actor_subscription(runtime)
    entered, release = threading.Event(), threading.Event()
    feed = {**FEED, "releases": [actor_release("ABF-306", "2026-12-01")], "continuation": {"page": 2}}

    def fetch(_):
        runtime.settings.read()
        entered.set()
        assert release.wait(3)
        return copy.deepcopy(feed)

    releases.fetch = fetch
    thread, outcome = action_thread(lambda: runtime.subscriptions.check(subscription["id"]))
    try:
        assert entered.wait(1)
        runtime.proxy.configure({"mode": "direct", "input": NEW_PROXY})
        runtime.store.save("provider_health", "r18dev", {"status": "ok", "last_success_at": NOW + 1,
                                                          "message": "current route result"})
        current_health = runtime.store.get("provider_health", "r18dev")
    finally:
        finish(thread, release)
    assert not outcome["errors"]
    assert outcome["results"][0]["network_changed"] and outcome["results"][0]["added"] == 1
    persisted = runtime.store.get("subscriptions", subscription["id"])
    assert persisted["next_refresh_at"] == NOW and persisted["continuation"] == {"page": 2}
    assert runtime.store.get("provider_health", "r18dev") == current_health
    first = runtime.store.all("updates")[0]
    assert first["work"]["code"] == "ABF-306"
    assert runtime.subscriptions.check(subscription["id"])["added"] == 0
    assert runtime.store.all("updates")[0]["id"] == first["id"]


@pytest.mark.parametrize("change_during_request", [False, True])
def test_real_source_429_cooldown_survives_proxy_changes_and_uses_response_time(world, change_during_request):
    runtime, _, releases = world
    first = actor_subscription(runtime)
    second = actor_subscription(runtime, "Other Fixture Actor")
    entered, release = threading.Event(), threading.Event()
    requests = []

    def fetch(_):
        requests.append(runtime.settings.read()["proxy"])
        if len(requests) == 1:
            entered.set()
            assert release.wait(3)
            raise IntegrationError("rate_limited", "Fixture source cooldown", http_status=429, retry_after=300)
        return copy.deepcopy(FEED)

    releases.fetch = fetch
    thread, outcome = action_thread(lambda: runtime.subscriptions.check(first["id"]))
    try:
        assert entered.wait(1)
        if change_during_request:
            runtime.proxy.configure({"mode": "direct", "input": NEW_PROXY})
        runtime.subscriptions.clock = lambda: NOW + 20
    finally:
        finish(thread, release)
    assert len(outcome["errors"]) == 1 and outcome["errors"][0].status == 429
    health = runtime.store.get("provider_health", "r18dev")
    assert health["status"] == "rate_limited" and health["retry_at"] == NOW + 320
    assert runtime.store.get("subscriptions", first["id"])["next_refresh_at"] == NOW + 320
    runtime.proxy.configure({"mode": "direct", "input": NEW_PROXY})
    assert runtime.store.get("provider_health", "r18dev") == health
    with pytest.raises(AppError) as error:
        runtime.subscriptions.check(second["id"])
    assert error.value.code == "SOURCE_COOLDOWN" and len(requests) == 1
    runtime.subscriptions.clock = lambda: NOW + 321
    runtime.subscriptions.check(second["id"])
    assert len(requests) == 2 and runtime.store.get("provider_health", "r18dev")["status"] == "ok"


def test_another_inflight_success_cannot_erase_source_cooldown(world):
    runtime, _, releases = world
    first = actor_subscription(runtime)
    second = actor_subscription(runtime, "Limited Fixture Actor")
    entered, release = threading.Event(), threading.Event()

    def fetch(subscription):
        if subscription["id"] == first["id"]:
            entered.set()
            assert release.wait(3)
            return copy.deepcopy(FEED)
        raise IntegrationError("rate_limited", "Fixture source cooldown", http_status=429, retry_after=300)

    releases.fetch = fetch
    thread, outcome = action_thread(lambda: runtime.subscriptions.check(first["id"]))
    try:
        assert entered.wait(1)
        with pytest.raises(AppError):
            runtime.subscriptions.check(second["id"])
        cooldown = runtime.store.get("provider_health", "r18dev")
    finally:
        finish(thread, release)
    assert not outcome["errors"] and runtime.store.get("provider_health", "r18dev") == cooldown


def test_result_commit_does_not_acquire_proxy_lock_while_holding_db_writer(world):
    runtime, _, releases = world
    subscription = actor_subscription(runtime)
    entered, release = threading.Event(), threading.Event()

    def fetch(_):
        runtime.settings.read()
        entered.set()
        assert release.wait(3)
        raise IntegrationError("blocked", "Old route refusal", http_status=403)

    releases.fetch = fetch
    thread, outcome = action_thread(lambda: runtime.subscriptions.check(subscription["id"]))
    try:
        assert entered.wait(1)
        runtime.proxy.configure({"mode": "direct", "input": NEW_PROXY})
        with runtime.proxy.lock:
            release.set()
            thread.join(timeout=1)
            assert not thread.is_alive(), "failure commit waited for the proxy lock while owning DB writer"
    finally:
        finish(thread, release)
    assert outcome["errors"][0].code == "NETWORK_CHANGED"


def test_cached_catalog_feed_retry_hint_is_used_before_normal_subscription_interval(world):
    runtime, _, releases = world
    subscription = actor_subscription(runtime)
    releases.feeds[subscription["source_id"]] = {**FEED, "retry_after": 30}
    runtime.subscriptions.check(subscription["id"])
    assert runtime.store.get("subscriptions", subscription["id"])["next_refresh_at"] == NOW + 30


def start_catalog(catalog):
    # Keep a reference before a very short synthetic background job finishes.
    with catalog.lock:
        try:
            catalog.lookup("Fixture Actor")
        except IntegrationError as error:
            assert error.code == "syncing"
        thread = catalog.thread
    assert thread is not None
    return thread


def bind_catalog(runtime, releases, tmp_path, handler):
    routes = []

    def proxy():
        endpoint = runtime.settings.read()["proxy"]
        routes.append(endpoint)
        return endpoint

    catalog = R18Catalog(tmp_path / "catalog", proxy=proxy, transport=httpx.MockTransport(handler))
    releases.catalog = catalog
    return catalog, routes


@pytest.mark.parametrize("old_response", ["proxy_error", "http_error", "success"])
def test_cancelled_old_catalog_header_result_retries_new_route_without_error_delay(world, tmp_path, old_response):
    runtime, _, releases = world
    entered, release = threading.Event(), threading.Event()
    requests = []
    payload = gzip.compress(miniature_dump())

    def handler(request):
        requests.append(str(request.url))
        if len(requests) == 1:
            entered.set()
            assert release.wait(3)
            if old_response == "proxy_error":
                raise httpx.ProxyError("private old proxy diagnostic")
            if old_response == "http_error":
                return httpx.Response(503, content=b"private old source diagnostic")
        if request.url.host == "r18.dev":
            return httpx.Response(302, headers={"location": LATEST})
        return httpx.Response(200, content=payload)

    catalog, routes = bind_catalog(runtime, releases, tmp_path, handler)
    try:
        thread = start_catalog(catalog)
        try:
            assert entered.wait(1)
            runtime.proxy.configure({"mode": "direct", "input": NEW_PROXY})
        finally:
            finish(thread, release)
        assert catalog.thread is None and catalog.next_check == 0 and catalog.error is None
        assert not list(catalog.directory.glob("r18dev-building-*.sqlite3"))
        finish(start_catalog(catalog))
        assert routes == [OLD_PROXY, NEW_PROXY]
        assert catalog.day == "2026-12-01" and catalog.lookup("Fixture Actor")["actor_id"] == 1
        assert len(requests) == 3 and catalog.error is None
    finally:
        release.set()
        catalog.close()


def test_catalog_generation_cancels_import_without_replacing_existing_snapshot(world, tmp_path, monkeypatch):
    runtime, _, releases = world
    entered, release = threading.Event(), threading.Event()
    latest = [LATEST]
    payload = gzip.compress(miniature_dump())

    def handler(request):
        return (httpx.Response(302, headers={"location": latest[0]}) if request.url.host == "r18.dev"
                else httpx.Response(200, content=payload))

    catalog, routes = bind_catalog(runtime, releases, tmp_path, handler)
    original = r18catalog.import_dump
    imports = []

    def blocked_import(connection, stream, check):
        original(connection, stream, check)
        imports.append(True)
        if len(imports) == 1:
            entered.set()
            assert release.wait(3)

    try:
        catalog.sync()
        before = catalog.path.read_bytes()
        latest[0] = LATEST.replace("12-01", "12-08")
        monkeypatch.setattr(r18catalog, "import_dump", blocked_import)
        thread = start_catalog(catalog)
        try:
            assert entered.wait(1)
            runtime.proxy.configure({"mode": "direct", "input": NEW_PROXY})
        finally:
            finish(thread, release)
        assert catalog.path.read_bytes() == before and catalog.day == "2026-12-01"
        assert catalog.next_check == 0 and catalog.error is None
        assert not list(catalog.directory.glob("r18dev-building-*.sqlite3"))
        finish(start_catalog(catalog))
        assert catalog.day == "2026-12-08" and routes == [OLD_PROXY, OLD_PROXY, NEW_PROXY]
    finally:
        release.set()
        catalog.close()


def test_old_completed_catalog_success_cannot_replace_immediate_check_with_six_hour_wait(world, tmp_path, monkeypatch):
    runtime, _, releases = world
    entered, release = threading.Event(), threading.Event()
    payload = gzip.compress(miniature_dump())

    def handler(request):
        return (httpx.Response(302, headers={"location": LATEST}) if request.url.host == "r18.dev"
                else httpx.Response(200, content=payload))

    catalog, routes = bind_catalog(runtime, releases, tmp_path, handler)
    original_sync = catalog.sync
    completed = []

    def completed_sync(*, generation=None):
        day = original_sync(generation=generation)
        completed.append(day)
        if len(completed) == 1:
            entered.set()
            assert release.wait(3)
        return day

    monkeypatch.setattr(catalog, "sync", completed_sync)
    try:
        thread = start_catalog(catalog)
        try:
            assert entered.wait(1)
            runtime.proxy.configure({"mode": "direct", "input": NEW_PROXY})
        finally:
            finish(thread, release)
        assert catalog.day == "2026-12-01" and catalog.next_check == 0 and catalog.error is None
        finish(start_catalog(catalog))
        assert routes == [OLD_PROXY, NEW_PROXY] and catalog.next_check > time.monotonic() + 21590
    finally:
        release.set()
        catalog.close()


@pytest.mark.parametrize("change_during_request", [False, True])
def test_r18_real_source_cooldown_survives_generation_change(world, tmp_path, change_during_request):
    runtime, _, releases = world
    entered, release = threading.Event(), threading.Event()
    requests = []
    payload = gzip.compress(miniature_dump())

    def handler(request):
        requests.append(str(request.url))
        if len(requests) == 1:
            entered.set()
            assert release.wait(3)
            return httpx.Response(429, headers={"retry-after": "300"})
        return (httpx.Response(302, headers={"location": LATEST}) if request.url.host == "r18.dev"
                else httpx.Response(200, content=payload))

    catalog, routes = bind_catalog(runtime, releases, tmp_path, handler)
    try:
        thread = start_catalog(catalog)
        try:
            assert entered.wait(1)
            if change_during_request:
                runtime.proxy.configure({"mode": "direct", "input": NEW_PROXY})
        finally:
            finish(thread, release)
        cooldown = catalog.cooldown_until
        assert time.monotonic() + 299 <= cooldown <= time.monotonic() + 301
        assert catalog.next_check == cooldown
        runtime.proxy.configure({"mode": "direct", "input": NEW_PROXY})
        assert catalog.next_check == cooldown and catalog.cooldown_until == cooldown
        with pytest.raises(IntegrationError) as error:
            catalog.lookup("Fixture Actor")
        assert error.value.status == 429 and len(requests) == 1
        with catalog.lock:
            catalog.cooldown_until -= 301
            catalog.next_check -= 301
        finish(start_catalog(catalog))
        assert routes == [OLD_PROXY, NEW_PROXY] and catalog.day == "2026-12-01"
    finally:
        release.set()
        catalog.close()


def test_r18_proxy_callback_does_not_hold_catalog_lock_during_network_invalidation(world, tmp_path):
    runtime, _, releases = world
    callback_entered = threading.Event()
    requests = []

    def proxy():
        callback_entered.set()
        return runtime.settings.read()["proxy"]

    catalog = R18Catalog(tmp_path / "catalog", proxy=proxy,
                         transport=httpx.MockTransport(lambda request: requests.append(request) or httpx.Response(503)))
    releases.catalog = catalog
    try:
        with runtime.proxy.lock:
            thread = start_catalog(catalog)
            assert callback_entered.wait(1)
            invalidation, outcome = action_thread(runtime._network_changed)
            try:
                invalidation.join(timeout=1)
                assert not invalidation.is_alive(), "catalog lock was held while waiting for the proxy callback"
            finally:
                # Release the manager lock before joining a failed regression.
                pass
        finish(invalidation)
        finish(thread)
        assert not outcome["errors"] and not requests
        assert catalog.next_check == 0 and catalog.error is None
    finally:
        catalog.close()
