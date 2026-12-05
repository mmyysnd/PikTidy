"""User-facing subscription results, edits and history through the actual API."""

import copy
import threading

from fastapi.testclient import TestClient

from piktidy_v2.app import Runtime, create_app
from piktidy_v2.integrations.transport import IntegrationError

from test_app_subscriptions import NOW, actor_release, api, runtime_at
from test_integrations import cloud_factory


def create_rule(client, **changes):
    response = client.post("/api/subscriptions", json={"kind": "actor", "provider": "r18dev",
                                                      "source_id": "Fixture Actor", "title": "", **changes})
    assert response.status_code == 200
    return response.json()


def authenticated(client):
    client.headers["X-CSRF-Token"] = client.get("/api/session").json()["csrf_token"]


def test_check_all_reports_each_source_success_failure_pause_and_real_inflight_check(api):
    client, runtime, server, _, releases = api
    good = create_rule(client, title="My actor")
    failed = create_rule(client, provider="metatube", source_id="Blocked Actor", title="Blocked actor")
    paused = create_rule(client, kind="series", provider="tvmaze", source_id="12", paused=True)
    inflight = create_rule(client, kind="series", provider="bangumi", source_id="13", title="Already checking")
    releases.feeds[good["source_id"]] = {"title": "Fixture Actor", "timezone": "UTC", "releases": [
        actor_release("ABF-306", "2026-12-01"),
        actor_release("ABF-307", "2026-12-01", flags=["trailer"]),
        actor_release("ABF-308", "2026-12-03"),
    ]}
    releases.errors["metatube"] = IntegrationError("blocked", "FANZA refuses the MetaTube service region", http_status=403)
    original_fetch = releases.fetch
    entered, finish = threading.Event(), threading.Event()
    errors = []

    def fetch(rule):
        if rule["id"] == inflight["id"]:
            entered.set()
            assert finish.wait(5)
        return original_fetch(rule)

    def check_inflight():
        try:
            runtime.subscriptions.check(inflight["id"])
        except BaseException as error:
            errors.append(error)

    releases.fetch = fetch
    thread = threading.Thread(target=check_inflight, daemon=True)
    thread.start()
    try:
        assert entered.wait(2)
        response = client.post("/api/subscriptions/check-all", json={})
        assert response.status_code == 200
        result = response.json()
        assert {name: result[name] for name in ("checked", "failed", "skipped", "added")} == {
            "checked": 1, "failed": 1, "skipped": 2, "added": 1,
        }
        rows = {row["subscription_id"]: row for row in result["items"]}
        assert rows[good["id"]]["provider"] == "r18dev" and rows[good["id"]]["title"] == "My actor"
        assert {name: rows[good["id"]][name] for name in ("seen", "matched", "filtered", "added")} == {
            "seen": 3, "matched": 1, "filtered": 2, "added": 1,
        }
        assert rows[failed["id"]]["status"] == "failed" and rows[failed["id"]]["provider"] == "metatube"
        assert rows[failed["id"]]["code"] == "blocked" and "region" in rows[failed["id"]]["message"]
        assert rows[paused["id"]]["status"] == "paused"
        assert rows[inflight["id"]]["status"] == "checking" and rows[inflight["id"]]["added"] == 0
        assert ("tvmaze", "12") not in releases.calls
    finally:
        finish.set()
        thread.join(3)
    assert not thread.is_alive() and not errors and not server.writes


def test_check_all_with_no_success_keeps_each_subscription_and_source_error(api):
    client, _, server, _, releases = api
    first = create_rule(client, provider="metatube", source_id="Actor A")
    second = create_rule(client, provider="metatube", source_id="Actor B")
    releases.errors["metatube"] = IntegrationError("metatube_network", "MetaTube service is not running", retryable=True)
    result = client.post("/api/subscriptions/check-all", json={}).json()
    assert result["checked"] == 0 and result["failed"] == 2 and result["skipped"] == 0
    assert {row["subscription_id"] for row in result["items"]} == {first["id"], second["id"]}
    assert {row["title"] for row in result["items"]} == {"Actor A", "Actor B"}
    assert all(row["provider"] == "metatube" and row["message"] == "MetaTube service is not running"
               and row["code"] == "metatube_network" and row["status"] == "failed" for row in result["items"])
    assert not server.writes


def test_per_subscription_last_check_survives_actual_service_restart(tmp_path):
    runtime, server, search, releases = runtime_at(tmp_path)
    with TestClient(create_app(runtime=runtime), base_url="http://127.0.0.1:8080") as client:
        authenticated(client)
        good = create_rule(client)
        bad = create_rule(client, provider="metatube", source_id="Blocked Actor")
        assert good["title"] == "" and bad["title"] == ""
        releases.feeds[good["source_id"]] = {"title": "Actual actor", "timezone": "UTC", "releases": [
            actor_release("ABF-306", "2026-12-01"),
        ]}
        releases.errors["metatube"] = IntegrationError("blocked", "FANZA region blocked", http_status=403)
        assert client.post(f"/api/subscriptions/{good['id']}/check", json={}).status_code == 200
        assert client.post(f"/api/subscriptions/{bad['id']}/check", json={}).status_code == 502
        listed = {row["id"]: row for row in client.get("/api/subscriptions").json()["items"]}
        saved = {identifier: copy.deepcopy(listed[identifier]["last_check"]) for identifier in (good["id"], bad["id"])}
        assert saved[good["id"]]["status"] == "ok" and saved[good["id"]]["added"] == 1
        assert saved[bad["id"]]["status"] == "failed" and saved[bad["id"]]["code"] == "blocked"
    calls_before_restart = list(releases.calls)
    restarted = Runtime(runtime.config, openlist_factory=cloud_factory(server), search=search, releases=releases)
    restarted.subscriptions.clock = lambda: NOW
    with TestClient(create_app(runtime=restarted), base_url="http://127.0.0.1:8080") as client:
        authenticated(client)
        listed = {row["id"]: row for row in client.get("/api/subscriptions").json()["items"]}
        assert {identifier: listed[identifier]["last_check"] for identifier in saved} == saved
        assert all(listed[identifier]["last_check"]["provider"] == listed[identifier]["provider"] for identifier in saved)
        assert releases.calls == calls_before_restart
    assert not server.writes


def test_editing_rule_resets_old_source_result_but_retains_discovery_origins(api):
    client, runtime, server, _, releases = api
    rule = create_rule(client, title="Old actor", source_id="Actor A")
    film = actor_release("ABF-306", "2026-12-01")
    releases.feeds["Actor A"] = {"title": "Actor A", "timezone": "UTC", "releases": [film], "continuation": {"page": 2}}
    assert client.post(f"/api/subscriptions/{rule['id']}/check", json={}).status_code == 200
    before = runtime.store.get("subscriptions", rule["id"])
    assert before["last_check"]["status"] == "ok" and before["continuation"]
    edited = client.patch(f"/api/subscriptions/{rule['id']}", json={
        "provider": "metatube", "source_id": "Actor B", "title": "", "interval_minutes": 60,
        "start_date": "2026-12-01", "exclude": ["trailer"],
    })
    assert edited.status_code == 200
    changed = edited.json()
    assert changed["title"] == "" and changed["provider"] == "metatube" and changed["source_id"] == "Actor B"
    assert changed["last_check"] is None and changed["last_success_at"] is None and changed["last_attempt_at"] is None
    assert changed["source_title"] is None and changed["continuation"] is None and changed["next_refresh_at"] == NOW
    releases.feeds["Actor B"] = {"title": "Actor B", "timezone": "UTC", "releases": [film]}
    result = client.post(f"/api/subscriptions/{rule['id']}/check", json={})
    assert result.status_code == 200 and result.json()["added"] == 0
    history = client.get("/api/updates").json()["items"]
    assert len(history) == 1
    assert {(row["provider"], row["source_id"]) for row in history[0]["source_subscriptions"]} == {
        ("r18dev", "Actor A"), ("metatube", "Actor B"),
    }
    assert not server.writes


def test_editing_source_does_not_invent_discovery_until_new_source_actually_matches_film(api):
    client, runtime, server, _, releases = api
    rule = create_rule(client, title="Original actor label", source_id="Actor A")
    film = actor_release("ABF-306", "2026-12-01")
    releases.feeds["Actor A"] = {"title": "Actor A", "timezone": "UTC", "releases": [film]}
    assert client.post(f"/api/subscriptions/{rule['id']}/check", json={}).status_code == 200
    original = client.get("/api/updates").json()["items"][0]
    assert original["source_subscriptions"][0]["title"] == "Original actor label"
    assert client.patch(f"/api/subscriptions/{rule['id']}", json={
        "provider": "metatube", "source_id": "Actor B", "title": "New actor label",
    }).status_code == 200
    edited = client.get("/api/updates").json()["items"][0]
    assert [(source["provider"], source["source_id"], source["title"]) for source in edited["source_subscriptions"]] == [
        ("r18dev", "Actor A", "Original actor label"),
    ]
    assert runtime.store.get("updates", original["id"])["source_subscriptions"] == [
        {"subscription_id": rule["id"], "provider": "r18dev", "source_id": "Actor A", "title": "Original actor label"},
    ]
    releases.feeds["Actor B"] = {"title": "Actor B", "timezone": "UTC", "releases": [film]}
    matched = client.post(f"/api/subscriptions/{rule['id']}/check", json={})
    assert matched.status_code == 200 and matched.json()["added"] == 0
    discovered = client.get("/api/updates").json()["items"][0]
    assert {(source["provider"], source["source_id"], source["title"]) for source in discovered["source_subscriptions"]} == {
        ("r18dev", "Actor A", "Original actor label"), ("metatube", "Actor B", "New actor label"),
    }
    co_rule = create_rule(client, title="Shared co-star", source_id="Co Actor")
    releases.feeds["Co Actor"] = {"title": "Co Actor", "timezone": "UTC", "releases": [film]}
    assert client.post(f"/api/subscriptions/{co_rule['id']}/check", json={}).status_code == 200
    assert client.delete(f"/api/subscriptions/{rule['id']}").status_code == 200
    history = client.get("/api/updates").json()["items"][0]
    assert {(source["provider"], source["source_id"], source["removed"]) for source in history["source_subscriptions"]} == {
        ("r18dev", "Actor A", True), ("metatube", "Actor B", True), ("r18dev", "Co Actor", False),
    }
    assert history["id"] == original["id"] and not server.writes
    assert client.delete(f"/api/subscriptions/{co_rule['id']}").status_code == 200
    assert client.get("/api/updates").json()["items"] == []


def test_deleting_edited_rule_does_not_save_a_new_origin_that_never_discovered_the_film(api):
    client, runtime, server, _, releases = api
    rule = create_rule(client, source_id="Actor A", title="Original actor label")
    film = actor_release("ABF-306", "2026-12-01")
    releases.feeds["Actor A"] = {"title": "Actor A", "timezone": "UTC", "releases": [film]}
    assert client.post(f"/api/subscriptions/{rule['id']}/check", json={}).status_code == 200
    item = client.get("/api/updates").json()["items"][0]
    co_rule = create_rule(client, title="Shared co-star", source_id="Co Actor")
    releases.feeds["Co Actor"] = {"title": "Co Actor", "timezone": "UTC", "releases": [film]}
    assert client.post(f"/api/subscriptions/{co_rule['id']}/check", json={}).status_code == 200
    assert client.patch(f"/api/subscriptions/{rule['id']}", json={"title": "Updated original label"}).status_code == 200
    assert any(source["title"] == "Updated original label" for source in client.get("/api/updates").json()["items"][0]["source_subscriptions"])
    assert client.patch(f"/api/subscriptions/{rule['id']}", json={
        "provider": "metatube", "source_id": "Actor B", "title": "Never checked actor",
    }).status_code == 200
    calls_before_delete = list(releases.calls)
    assert client.delete(f"/api/subscriptions/{rule['id']}").status_code == 200
    history = client.get("/api/updates").json()["items"][0]
    removed_origins = [source for source in history["source_subscriptions"] if source["removed"]]
    assert removed_origins == [{"subscription_id": rule["id"], "provider": "r18dev",
                                "source_id": "Actor A", "title": "Original actor label", "removed": True}]
    persisted = runtime.store.get("updates", item["id"])
    assert {(source["provider"], source["source_id"]) for source in persisted["source_subscriptions"]} == {
        ("r18dev", "Actor A"), ("r18dev", "Co Actor"),
    }
    assert releases.calls == calls_before_delete and not server.writes


def test_deleting_rule_cleans_orphaned_updates_and_preserves_tasks_and_owned_for_readd(api):
    client, runtime, server, search, releases = api
    rule = create_rule(client, title="My actor")
    releases.feeds[rule["source_id"]] = {"title": "Fixture Actor", "timezone": "UTC", "releases": [
        actor_release("ABF-306", "2026-12-01"),
        actor_release("ABF-307", "2026-12-01"),
    ]}
    assert client.post(f"/api/subscriptions/{rule['id']}/check", json={}).status_code == 200
    items = {row["work"]["code"]: row for row in client.get("/api/updates").json()["items"]}
    item = items["ABF-306"]
    cand = search.add("candidate-one", "ABF-306 [720p]")
    search.results = [cand]
    assert client.post(f"/api/updates/{item['id']}/search", json={}).status_code == 200
    # Record a completed task on ABF-306 and mark ABF-307 as ignored.
    runtime.store.save("tasks", "completed-order", {
        "id": "completed-order", "state": "completed", "work": item["work"],
        "infohash": cand["infohash"], "source": {"candidate_id": "candidate-one", "provider_id": "sukebei"},
    })
    assert client.post(f"/api/updates/{items['ABF-307']['id']}/ignore", json={"ignored": True}).status_code == 200
    calls_before_delete = len(search.calls)
    assert client.delete(f"/api/subscriptions/{rule['id']}").json() == {"deleted": True}
    assert client.get("/api/subscriptions").json()["items"] == []
    assert client.get("/api/updates").json()["items"] == []
    assert runtime.store.get("tasks", "completed-order")["state"] == "completed"
    runtime.subscriptions.tick()
    assert len(search.calls) == calls_before_delete and not server.writes

    # Re-adding the rule restores ABF-306's completed order while treating previously ignored ABF-307 as new.
    readded = create_rule(client, title="My actor")
    assert client.post(f"/api/subscriptions/{readded['id']}/check", json={}).json()["added"] == 2
    restored = {row["work"]["code"]: row for row in client.get("/api/updates").json()["items"]}
    assert restored["ABF-306"]["state"] == "archived" and restored["ABF-306"]["orders"][0]["task_id"] == "completed-order"
    assert restored["ABF-307"]["state"] == "waiting_candidates"


def test_inbox_candidates_use_current_same_identity_statistics_and_preserve_real_zero(api):
    client, runtime, server, search, releases = api
    rule = create_rule(client)
    releases.feeds[rule["source_id"]] = {"title": "Fixture Actor", "timezone": "UTC", "releases": [
        actor_release("ABF-306", "2026-12-01"),
    ]}
    client.post(f"/api/subscriptions/{rule['id']}/check", json={})
    item = client.get("/api/updates").json()["items"][0]
    candidate = search.add("candidate-zero", "ABF-306 [720p]", downloads=15)
    search.results = [candidate]
    client.post(f"/api/updates/{item['id']}/search", json={})
    runtime.store.save("candidates", candidate["id"], {**candidate, "downloads": 0, "seeders": 18})
    current = client.get("/api/updates").json()["items"][0]["candidates"][0]
    assert current["downloads"] == 0 and current["seeders"] == 18
    # Unknown data for the same identity does not turn an old real count into 0.
    runtime.store.save("candidates", candidate["id"], {**candidate, "downloads": None})
    assert client.get("/api/updates").json()["items"][0]["candidates"][0]["downloads"] == 15
    runtime.store.save("candidates", candidate["id"], {**candidate, "infohash": "2" * 40, "downloads": 999})
    assert client.get("/api/updates").json()["items"][0]["candidates"][0]["downloads"] == 15
    assert not server.writes


def test_switching_subscription_source_refreshes_updates_preserves_tasks_and_owned_for_switch_back(api):
    client, runtime, server, search, releases = api
    rule = create_rule(client, provider="r18dev", source_id="Actor A", start_date="2026-01-01")
    releases.feeds["Actor A"] = {"title": "Actor A", "timezone": "UTC", "releases": [
        actor_release("AAA-001", "2026-12-01"),
        actor_release("AAA-002", "2026-12-01"),
        actor_release("AAA-003", "2026-12-01"),
        actor_release("SHARED-009", "2026-12-01"),
    ]}
    assert client.post(f"/api/subscriptions/{rule['id']}/check", json={}).json()["added"] == 4
    by_code = {row["work"]["code"]: row for row in client.get("/api/updates").json()["items"]}

    cand = search.add("cand-aaa1", "AAA-001 [1080p]", "a")
    search.results = [cand]
    assert client.post(f"/api/updates/{by_code['AAA-001']['id']}/search", json={}).status_code == 200
    runtime.store.save("tasks", "task-aaa1", {
        "id": "task-aaa1", "state": "completed", "work": by_code["AAA-001"]["work"],
        "infohash": cand["infohash"], "source": {"candidate_id": cand["id"], "provider_id": "sukebei"},
    })
    assert client.post(f"/api/updates/{by_code['AAA-002']['id']}/ignore", json={"state": "owned"}).status_code == 200

    # Switch subscription to Actor B; until Actor B succeeds, existing updates remain safe.
    assert client.patch(f"/api/subscriptions/{rule['id']}", json={"provider": "metatube", "source_id": "Actor B"}).status_code == 200
    releases.errors["metatube"] = IntegrationError("metatube_network", "MetaTube offline", retryable=True)
    assert client.post(f"/api/subscriptions/{rule['id']}/check", json={}).status_code == 502
    assert {row["work"]["code"] for row in client.get("/api/updates").json()["items"]} == {"AAA-001", "AAA-002", "AAA-003", "SHARED-009"}

    # Once Actor B check succeeds, Actor A-only updates clear out, while shared/new items appear and task history survives.
    releases.errors.clear()
    releases.feeds["Actor B"] = {"title": "Actor B", "timezone": "UTC", "releases": [
        actor_release("SHARED-009", "2026-12-01"),
        actor_release("BBB-001", "2026-12-02"),
    ]}
    assert client.post(f"/api/subscriptions/{rule['id']}/check", json={}).json()["added"] == 1
    assert {row["work"]["code"] for row in client.get("/api/updates").json()["items"]} == {"SHARED-009", "BBB-001"}
    assert runtime.store.get("tasks", "task-aaa1")["state"] == "completed"

    # Switching back (or re-adding Actor A) restores AAA-001 archived task + AAA-002 owned mark + AAA-003.
    assert client.patch(f"/api/subscriptions/{rule['id']}", json={"provider": "r18dev", "source_id": "Actor A"}).status_code == 200
    assert client.post(f"/api/subscriptions/{rule['id']}/check", json={}).json()["added"] == 3
    restored = {row["work"]["code"]: row for row in client.get("/api/updates").json()["items"]}
    assert set(restored) == {"AAA-001", "AAA-002", "AAA-003", "SHARED-009"}
    assert restored["AAA-001"]["state"] == "archived" and restored["AAA-001"]["orders"][0]["task_id"] == "task-aaa1"
    assert restored["AAA-002"]["state"] == "owned"
    assert restored["AAA-003"]["state"] == "waiting_candidates"
    assert not server.writes


def test_editing_filters_or_metatube_providers_reconciles_updates_without_wiping_routine_batches(api):
    client, _, server, _, releases = api
    rule = create_rule(
        client, provider="metatube", source_id="Fixture Actor",
        metatube_providers=["AVBASE", "FANZA"], start_date="2024-01-01", exclude=["trailer"],
    )
    releases.feeds["Fixture Actor"] = {
        "title": "Fixture Actor", "timezone": "UTC",
        "releases": [
            actor_release("OLD-001", "2024-05-01"),
            actor_release("NEW-001", "2026-12-01"),
            actor_release("COL-001", "2026-12-02", flags=["collection"]),
        ],
        "continuation": "sig:6",
    }
    assert client.post(f"/api/subscriptions/{rule['id']}/check", json={}).json()["added"] == 3

    # A routine subsequent batch (e.g. MetaTube continuation) must NOT erase previously discovered items.
    releases.feeds["Fixture Actor"] = {
        "title": "Fixture Actor", "timezone": "UTC",
        "releases": [actor_release("NEW-002", "2026-12-02")],
        "continuation": None,
    }
    assert client.post(f"/api/subscriptions/{rule['id']}/check", json={}).json()["added"] == 1
    assert {row["work"]["code"] for row in client.get("/api/updates").json()["items"]} == {"OLD-001", "NEW-001", "COL-001", "NEW-002"}

    # Tightening filters & MetaTube sub-sources reconciles stale items away on the next successful check.
    assert client.patch(f"/api/subscriptions/{rule['id']}", json={
        "metatube_providers": ["FANZA"],
        "start_date": "2026-11-01",
        "exclude": ["trailer", "collection"],
    }).status_code == 200
    releases.feeds["Fixture Actor"] = {
        "title": "Fixture Actor", "timezone": "UTC",
        "releases": [actor_release("OLD-001", "2024-05-01"), actor_release("NEW-002", "2026-12-02"), actor_release("COL-001", "2026-12-02", flags=["collection"])],
    }
    assert client.post(f"/api/subscriptions/{rule['id']}/check", json={}).status_code == 200
    assert {row["work"]["code"] for row in client.get("/api/updates").json()["items"]} == {"NEW-002"}
    assert not server.writes
