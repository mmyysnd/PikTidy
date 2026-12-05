"""Repair saved catalogue identities without cloud writes or lost inbox history."""

import copy
from contextlib import contextmanager

from fastapi.testclient import TestClient

from piktidy_v2.app import Runtime, create_app
from piktidy_v2.domain import normalize_work
from piktidy_v2.inbox_repair import REPAIR_ID, repair_inbox

from test_app_subscriptions import NOW, runtime_at
from test_integrations import cloud_factory


def inbox_item(identifier, code, rule, *, title=None, **changes):
    work = normalize_work({"category": "av", "title": title or "Fixture film", "code": code,
                           "actor": rule["source_id"], "provider_id": rule["provider"]})
    return {"id": identifier, "item_key": "av:" + code.casefold(), "revision": 1,
            "title": work["title"], "work": work, "release_date": "2026-12-01", "state": "waiting_candidates",
            "subscription_ids": [rule["id"]], "candidates": [], "orders": [], "created_at": NOW,
            "search_query": None, "last_search_at": None, "next_search_at": NOW + 600, **changes}


def seed_legacy_inbox(runtime, search):
    first = runtime.subscriptions.create({"kind": "actor", "provider": "metatube", "source_id": "Actor A", "title": "First actor"})
    second = runtime.subscriptions.create({"kind": "actor", "provider": "metatube", "source_id": "Actor B", "title": "Second actor"})
    rows = [search.add("candidate-" + digit, "WAAA-711 [720p]", digit) for digit in "12345678"]
    canonical = inbox_item("regular-film", "WAAA-711", first, candidates=rows[:4], state="ready",
                           orders=[{"task_id": "order-one", "candidate_id": rows[0]["id"]}])
    bonus = inbox_item("photo-package", "TKWAAA-711", second,
                       title="【FANZA限定】Fixture film 生写真2枚セット", candidates=rows[4:], state="ignored",
                       search_query="My carefully chosen query", search_queries=["My carefully chosen query"],
                       task_id="order-two", selected_candidate_id=rows[4]["id"])
    orphan = inbox_item("standalone-package", "TKCAWB-73", first,
                        title="【数量限定】Another film 生写真3枚セット")
    genuine = inbox_item("real-tk-label", "TKUN-123", first, title="A genuine TK label film")
    for row in (canonical, bonus, orphan, genuine):
        runtime.store.save("updates", row["id"], row)
    for identifier in ("order-one", "order-two"):
        runtime.store.save("tasks", identifier, {"state": "completed", "active": False, "private_source": "unchanged"})
    runtime.store.save("library", "owned-film", {"path": "/av/untouched/file.mkv", "code": "TKUN-123", "revision": 7})
    return first, second, {row["id"]: copy.deepcopy(runtime.store.get("updates", row["id"]))
                           for row in (canonical, bonus, orphan, genuine)}


def documents(store):
    with store.connect() as db:
        return [tuple(row) for row in db.execute("SELECT collection,id,document,updated_at FROM documents ORDER BY collection,id")]


@contextmanager
def forbid_proxy_resolution(settings):
    previous = settings.proxy_manager

    class NoNetwork:
        def connection(self):
            raise AssertionError("inbox repair must not resolve a proxy or perform network operations")

    settings.proxy_manager = NoNetwork()
    try:
        yield
    finally:
        settings.proxy_manager = previous


def test_repair_merges_canonical_film_preserving_all_candidates_orders_preferences_and_backup(tmp_path):
    runtime, server, search, releases = runtime_at(tmp_path)
    first, second, originals = seed_legacy_inbox(runtime, search)
    tasks_before, library_before = copy.deepcopy(runtime.store.all("tasks")), copy.deepcopy(runtime.store.all("library"))
    try:
        with forbid_proxy_resolution(runtime.settings):
            report = repair_inbox(runtime.store, runtime.settings, runtime.subscriptions)
        assert report["corrected_codes"] == 2 and report["merged_updates"] == 1
        canonical = runtime.store.get("updates", "regular-film")
        assert canonical["work"]["code"] == "WAAA-711" and canonical["state"] == "ignored"
        assert {row["id"] for row in canonical["candidates"]} == {"candidate-" + digit for digit in "12345678"}
        assert {row["task_id"] for row in canonical["orders"]} == {"order-one", "order-two"}
        assert canonical["search_query"] == "My carefully chosen query"
        assert set(canonical["subscription_ids"]) == {first["id"], second["id"]}
        assert {row["source_id"] for row in canonical["source_subscriptions"]} == {"Actor A", "Actor B"}
        assert canonical["source_identities"][0]["source_number"] == "TKWAAA-711"
        alias = runtime.store.get("updates", "photo-package")
        assert alias["merged_into"] == "regular-film" and alias["state"] == "merged"
        for identifier in ("regular-film", "photo-package", "standalone-package"):
            assert runtime.store.get("inbox_repair_backup", identifier)["original"] == originals[identifier]
        standalone = runtime.store.get("updates", "standalone-package")
        assert standalone["id"] == "standalone-package" and standalone["work"]["code"] == "CAWB-73"
        assert standalone["work"]["title"] == "Another film" and not standalone.get("merged_into")
        assert standalone["next_search_at"] == NOW
        assert runtime.store.get("updates", "real-tk-label")["work"] == originals["real-tk-label"]["work"]
        assert runtime.store.all("tasks") == tasks_before and runtime.store.all("library") == library_before
        assert {item["id"] for item in runtime.subscriptions.updates()["items"]} == {
            "regular-film", "standalone-package", "real-tk-label",
        }
        assert not releases.calls and not search.calls and not server.writes
    finally:
        runtime.close()


def test_repair_is_once_only_and_restart_leaves_documents_identical_without_network(tmp_path):
    runtime, server, search, releases = runtime_at(tmp_path)
    seed_legacy_inbox(runtime, search)
    try:
        with forbid_proxy_resolution(runtime.settings):
            repair_inbox(runtime.store, runtime.settings, runtime.subscriptions)
            initial_report = runtime.store.get("meta", REPAIR_ID)
            after = documents(runtime.store)
            assert repair_inbox(runtime.store, runtime.settings, runtime.subscriptions) == initial_report
            assert documents(runtime.store) == after
    finally:
        runtime.close()
    restarted = Runtime(runtime.config, openlist_factory=cloud_factory(server), search=search, releases=releases)
    restarted.subscriptions.clock = lambda: NOW
    original_start = restarted.proxy.start

    def start_without_connections():
        with forbid_proxy_resolution(restarted.settings):
            assert repair_inbox(restarted.store, restarted.settings, restarted.subscriptions) == initial_report
        return original_start()

    restarted.proxy.start = start_without_connections
    with TestClient(create_app(runtime=restarted), base_url="http://127.0.0.1:8080"):
        assert documents(restarted.store) == after
        assert restarted.store.get("meta", REPAIR_ID)["corrected_codes"] == 2
    assert not server.writes and not releases.calls and not search.calls


def test_old_inbox_id_search_ignore_and_attach_resolve_to_canonical_without_losing_history(tmp_path):
    runtime, server, search, releases = runtime_at(tmp_path)
    seed_legacy_inbox(runtime, search)
    with TestClient(create_app(runtime=runtime), base_url="http://127.0.0.1:8080") as client:
        client.headers["X-CSRF-Token"] = client.get("/api/session").json()["csrf_token"]
        alias_before = copy.deepcopy(runtime.store.get("updates", "photo-package"))
        response = client.post("/api/updates/photo-package/search", json={"query": "Correct WAAA-711"})
        assert response.status_code == 200 and response.json()["id"] == "regular-film"
        assert runtime.store.get("updates", "regular-film")["search_query"] == "Correct WAAA-711"
        assert {row["id"] for row in response.json()["candidates"]} == {"candidate-" + digit for digit in "12345678"}
        assert runtime.store.get("updates", "photo-package") == alias_before
        ignored = client.post("/api/updates/photo-package/ignore", json={"ignored": True})
        assert ignored.status_code == 200 and ignored.json()["id"] == "regular-film" and ignored.json()["state"] == "ignored"
        runtime.store.save("tasks", "order-three", {"state": "completed", "active": False})
        runtime.subscriptions.attach("photo-package", {"id": "order-three"}, "candidate-8")
        canonical = runtime.store.get("updates", "regular-film")
        assert {row["task_id"] for row in canonical["orders"]} == {"order-one", "order-two", "order-three"}
        assert canonical["task_id"] == "order-three"
        assert runtime.store.get("updates", "photo-package") == alias_before
        assert client.get("/api/updates").json()["total"] == 3
        assert not releases.calls and not server.writes
