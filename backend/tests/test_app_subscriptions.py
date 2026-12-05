"""Exercise the actual app, persistent inbox and legacy import through user actions."""

import copy
import hashlib
import json
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path
from posixpath import basename, dirname

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from piktidy_v2.app import Runtime, create_app
from piktidy_v2.config import Config
from piktidy_v2.domain import normalize_work, parse_magnet, preview_paths
from piktidy_v2.errors import AppError
from piktidy_v2.integrations.transport import IntegrationError
from piktidy_v2.migration import import_legacy
from piktidy_v2.store import digest
from piktidy_v2.subscriptions import Subscriptions

from test_integrations import CloudHTTP, MAGNET, ROOTS, cloud_factory, object_row


NOW = datetime(2026, 12, 2, 0, 30, tzinfo=UTC).timestamp()


class SearchStub:
    def __init__(self):
        self.calls = []
        self.candidates = {}
        self.results = []

    def add(self, identifier, title, hash_digit="1", **fields):
        item = {"id": identifier, "title": title, "provider_id": "sukebei", "source_item_id": "101",
                "sources": ["sukebei"], "size_bytes": 200 * 1024**2, "seeders": 5, "downloads": 10,
                "magnet_state": "ready", "labels": [], "infohash": hash_digit * 40, **fields}
        self.candidates[identifier] = item
        return item

    def search(self, query, **kwargs):
        self.calls.append(query)
        return {"items": copy.deepcopy(self.results), "providers": [{"id": "sukebei", "status": "ok"}], "next_cursor": None}

    def resolve(self, identifier):
        item = self.candidates[identifier]
        return {"item": copy.deepcopy(item), "magnet": "magnet:?xt=urn:btih:" + item["infohash"] + "&dn=" + item["title"], "infohash": item["infohash"]}

    def close(self):
        pass


class ReleasesStub:
    def __init__(self):
        self.feeds = {}
        self.calls = []
        self.errors = {}

    def fetch(self, subscription):
        self.calls.append((subscription["provider"], subscription["source_id"]))
        if subscription["provider"] in self.errors:
            raise self.errors[subscription["provider"]]
        return copy.deepcopy(self.feeds.get(subscription["source_id"], {"title": "Fixture", "releases": [], "timezone": "UTC"}))

    def health(self):
        return {}

    def close(self):
        pass


def runtime_at(tmp_path, *, server=None, search=None, releases=None):
    server, search, releases = server or CloudHTTP(), search or SearchStub(), releases or ReleasesStub()
    config = Config(data_dir=tmp_path / "data", key_file=tmp_path / "keys/master.key", web_dir=tmp_path / "web", worker_enabled=False)
    runtime = Runtime(config, openlist_factory=cloud_factory(server), search=search, releases=releases)
    runtime.settings.save({"openlist_url": "https://cloud.test/prefix", "token": "fixture-token", "roots": ROOTS})
    runtime.subscriptions.clock = lambda: NOW
    return runtime, server, search, releases


@pytest.fixture
def api(tmp_path):
    runtime, server, search, releases = runtime_at(tmp_path)
    with TestClient(create_app(runtime=runtime), base_url="http://127.0.0.1:8080") as client:
        session = client.get("/api/session").json()
        client.headers["X-CSRF-Token"] = session["csrf_token"]
        yield client, runtime, server, search, releases


def actor_release(code, released, *, flags=(), actor="Fixture Actor"):
    work = normalize_work({"category": "av", "title": code + " Fixture", "code": code, "actor": actor})
    return {"id": code, "title": work["title"], "release_date": released, "work": work, "flags": list(flags), "special": False}


def series_release(episode, released, *, season=1, special=False, flags=()):
    work = normalize_work({"category": "tv", "title": "Fixture Series", "year": 2024, "metadata_id": "tvmaze:12",
                           "season": season, "episode": episode, "source_episode_id": "tvmaze:" + str(episode or "special")})
    return {"id": str(episode or "special"), "title": "Fixture Series", "release_date": released, "work": work,
            "flags": list(flags), "special": special}


def test_local_auto_session_csrf_origin_and_host_protect_real_settings(api):
    client, runtime, *_ = api
    assert client.get("/api/session").json()["authenticated"]
    assert client.get("/api/session").json()["local_mode"]
    assert "httponly" in client.get("/api/session").headers.get("set-cookie", "").lower() or client.cookies
    allowed = client.patch("/api/settings", json={"keep_subtitles": False})
    assert allowed.status_code == 200 and not allowed.json()["keep_subtitles"]
    blocked = client.patch("/api/settings", json={"keep_subtitles": True}, headers={"X-CSRF-Token": "wrong"})
    assert blocked.status_code == 403 and not runtime.settings.read()["keep_subtitles"]
    crossed = client.patch("/api/settings", json={"keep_subtitles": True}, headers={"Origin": "https://foreign.invalid"})
    assert crossed.status_code == 403 and not runtime.settings.read()["keep_subtitles"]
    rebound = client.get("/api/settings", headers={"Host": "foreign.invalid"})
    assert rebound.status_code == 400


def test_credentials_are_encrypted_redacted_and_survive_restart(api, tmp_path):
    client, runtime, server, search, releases = api
    secret = "fixture-secret-that-must-not-appear"
    result = client.patch("/api/settings", json={"tmdb_key": secret, "proxy": "http://fixture-user:fixture-pass@proxy.test:8080"})
    assert result.status_code == 200
    assert secret not in result.text and "fixture-pass" not in result.text
    assert result.json()["tmdb_configured"] and result.json()["proxy_configured"]
    assert secret.encode() not in runtime.config.database.read_bytes()
    assert secret == runtime.settings.read()["tmdb_key"]
    restarted = Runtime(runtime.config, openlist_factory=cloud_factory(server), search=search, releases=releases)
    assert restarted.settings.read()["tmdb_key"] == secret
    assert secret not in json.dumps(restarted.settings.public())
    restarted.close()


def test_series_start_episode_specials_and_local_release_day_filter(api):
    client, runtime, server, search, releases = api
    subscription = client.post("/api/subscriptions", json={"kind": "series", "provider": "tvmaze", "source_id": "https://www.tvmaze.com/shows/12/fixture",
                                                            "start_season": 1, "start_episode": 2, "include_specials": False}).json()
    releases.feeds["12"] = {"title": "Fixture Series", "timezone": "America/New_York", "releases": [
        series_release(1, "2026-12-01"), series_release(2, "2026-12-01"), series_release(3, "2026-12-02"),
        series_release(None, "2026-12-01", season=0, special=True), series_release(4, None),
    ]}
    # UTC Dec 2 is still Dec 1 in the broadcaster's calendar.
    checked = client.post(f"/api/subscriptions/{subscription['id']}/check", json={})
    assert checked.status_code == 200 and checked.json()["added"] == 1
    found = client.get("/api/updates").json()["items"]
    assert [item["work"]["episode"] for item in found] == [2]
    changed = client.patch(f"/api/subscriptions/{subscription['id']}", json={"include_specials": True})
    assert changed.status_code == 200
    client.post(f"/api/subscriptions/{subscription['id']}/check", json={})
    found = client.get("/api/updates").json()["items"]
    assert len(found) == 2 and any(item["work"]["season"] == 0 for item in found)
    assert not search.calls and not server.writes


def test_actor_start_date_and_filters_preserve_candidates_on_recheck(api):
    client, runtime, server, search, releases = api
    subscription = client.post("/api/subscriptions", json={"kind": "actor", "provider": "r18dev", "source_id": "Fixture Actor",
                                                            "start_date": "2026-12-01", "exclude": ["trailer", "collection", "vr", "remaster"]}).json()
    releases.feeds["Fixture Actor"] = {"title": "Fixture Actor", "timezone": "Asia/Tokyo", "releases": [
        actor_release("ABF-1", "2026-11-30"), actor_release("ABF-2", "2026-12-01"), actor_release("ABF-3", "2026-12-03"),
        actor_release("ABF-4", None), actor_release("ABF-5", "2026-12-01", flags=["vr"]),
    ]}
    assert client.post(f"/api/subscriptions/{subscription['id']}/check", json={}).json()["added"] == 1
    item = client.get("/api/updates").json()["items"][0]
    search.results = [search.add("candidate-1", "ABF-2 [720p]")]
    searched = client.post(f"/api/updates/{item['id']}/search", json={"query": "ABF-2 custom"})
    assert searched.status_code == 200 and len(searched.json()["candidates"]) == 1
    check = client.post(f"/api/subscriptions/{subscription['id']}/check", json={})
    assert check.json()["added"] == 0
    persisted = client.get("/api/updates").json()["items"][0]
    assert persisted["candidates"][0]["id"] == "candidate-1" and persisted["search_query"] == "ABF-2 custom"
    assert len(search.calls) == 1 and not server.writes


def test_inbox_resumes_unsearched_entries_after_restart_and_paused_rules_stay_quiet(api):
    client, runtime, server, search, releases = api
    subscription = client.post("/api/subscriptions", json={"kind": "actor", "provider": "r18dev", "source_id": "Fixture Actor"}).json()
    releases.feeds["Fixture Actor"] = {"title": "Fixture Actor", "timezone": "UTC", "releases": [actor_release("ABF-1", "2026-12-01"), actor_release("ABF-2", "2026-12-01")]}
    client.post(f"/api/subscriptions/{subscription['id']}/check", json={})
    search.results = [search.add("first", "ABF-1 [720p]")]
    resumed = Subscriptions(runtime.store, runtime.settings, search, releases, automatic=True, clock=lambda: NOW)
    resumed.tick()
    assert len(search.calls) >= 1
    count = len(search.calls)
    client.patch(f"/api/subscriptions/{subscription['id']}", json={"paused": True})
    resumed.tick()
    assert len(search.calls) == count  # Pausing the rule also pauses its background resource lookups.
    assert not server.writes


def test_deleting_rule_removes_orphaned_updates_while_keeping_shared_and_reconnecting_history(api):
    client, runtime, server, search, releases = api
    first = client.post("/api/subscriptions", json={"kind": "actor", "provider": "r18dev", "source_id": "Fixture Actor"}).json()
    second = client.post("/api/subscriptions", json={"kind": "actor", "provider": "metatube", "source_id": "Fixture Actor"}).json()
    releases.feeds["Fixture Actor"] = {"title": "Fixture Actor", "timezone": "UTC", "releases": [actor_release("ABF-1", "2026-12-01")]}
    client.post(f"/api/subscriptions/{first['id']}/check", json={})
    client.post(f"/api/subscriptions/{second['id']}/check", json={})
    item = client.get("/api/updates").json()["items"][0]
    search.results = [search.add("candidate-1", "ABF-1 [720p]")]
    client.post(f"/api/updates/{item['id']}/search", json={"query": "ABF-1 custom"})

    # Deleting one rule keeps updates that still belong to another live subscription.
    assert client.delete(f"/api/subscriptions/{first['id']}").status_code == 200
    items = client.get("/api/updates").json()["items"]
    assert len(items) == 1 and items[0]["candidates"][0]["id"] == "candidate-1"
    assert items[0]["search_query"] == "ABF-1 custom" and items[0]["subscription_ids"] == [second["id"]]

    # Deleting the last remaining subscription removes the orphaned update cleanly.
    assert client.delete(f"/api/subscriptions/{second['id']}").status_code == 200
    assert client.get("/api/updates").json()["items"] == []
    assert not server.writes


def test_automatic_candidates_are_matching_healthy_and_bounded_while_manual_can_review(api):
    client, runtime, server, search, releases = api
    subscription = client.post("/api/subscriptions", json={"kind": "actor", "provider": "r18dev", "source_id": "Fixture Actor"}).json()
    releases.feeds["Fixture Actor"] = {"title": "Fixture Actor", "timezone": "UTC", "releases": [actor_release("ABF-306", "2026-12-01")]}
    client.post(f"/api/subscriptions/{subscription['id']}/check", json={})
    item = client.get("/api/updates").json()["items"][0]
    search.results = [search.add("wrong", "ABF-307 [720p]", "2"), search.add("dead", "ABF-306 [720p]", "3", seeders=0),
                      search.add("unresolved", "ABF-306 [720p]", "4", magnet_state="needs_resolution")]
    search.results += [search.add("good-" + digit, "ABF-00306 [1080p]", digit) for digit in "56789abc"]
    found = client.post(f"/api/updates/{item['id']}/search", json={}).json()["candidates"]
    assert len(found) == 5 and all(row["id"].startswith("good-") and not row.get("needs_review") for row in found)
    # An explicit custom query may surface a mismatching resource, with a review label.
    search.results = [search.candidates["wrong"]]
    current = runtime.store.get("updates", item["id"])
    current["candidates"] = []
    runtime.store.save("updates", item["id"], current)
    manual = client.post(f"/api/updates/{item['id']}/search", json={"query": "my custom query"}).json()["candidates"]
    assert len(manual) == 1 and manual[0]["needs_review"]
    assert not server.writes


def test_actor_search_can_fall_back_to_exact_film_title_without_accepting_other_code(api):
    client, runtime, server, search, releases = api
    title = "A sufficiently distinctive fixture film title"
    release = actor_release("ABF-306", "2026-12-01")
    release["work"] = normalize_work({**release["work"], "title": title})
    release["title"] = title
    subscription = client.post("/api/subscriptions", json={"kind": "actor", "provider": "r18dev", "source_id": "Fixture Actor"}).json()
    releases.feeds["Fixture Actor"] = {"title": "Fixture Actor", "timezone": "UTC", "releases": [release]}
    client.post(f"/api/subscriptions/{subscription['id']}/check", json={})
    item = client.get("/api/updates").json()["items"][0]
    search.results = [search.add("wrong-number", "ABF-307 " + title, "2"), search.add("title-only", title + " [1080p]", "1")]
    found = client.post(f"/api/updates/{item['id']}/search", json={}).json()["candidates"]
    assert [row["id"] for row in found] == ["title-only"]
    assert not found[0].get("needs_review") and not server.writes


def test_source_refusal_stops_same_source_automatic_checks_but_manual_remains_available(api):
    client, runtime, server, search, releases = api
    first = client.post("/api/subscriptions", json={"kind": "actor", "provider": "metatube", "source_id": "Fixture A"}).json()
    second = client.post("/api/subscriptions", json={"kind": "actor", "provider": "metatube", "source_id": "Fixture B"}).json()
    client.post("/api/subscriptions", json={"kind": "actor", "provider": "r18dev", "source_id": "Fixture C"})
    releases.errors["metatube"] = IntegrationError("blocked", "Fixture source refuses access", http_status=403)
    assert client.post(f"/api/subscriptions/{first['id']}/check", json={}).status_code == 502
    runtime.subscriptions.tick()
    runtime.subscriptions.tick()
    assert sum(provider == "metatube" for provider, _ in releases.calls) == 1
    assert any(provider == "r18dev" for provider, _ in releases.calls)
    # Manual check can ask the same source once more and receives its current result.
    assert client.post(f"/api/subscriptions/{second['id']}/check", json={}).status_code == 502
    assert sum(provider == "metatube" for provider, _ in releases.calls) == 2


def test_rate_limit_cooldown_applies_to_all_same_source_rules_and_keeps_other_source_running(api):
    client, runtime, server, search, releases = api
    first = client.post("/api/subscriptions", json={"kind": "actor", "provider": "metatube", "source_id": "Fixture A"}).json()
    second = client.post("/api/subscriptions", json={"kind": "actor", "provider": "metatube", "source_id": "Fixture B"}).json()
    client.post("/api/subscriptions", json={"kind": "actor", "provider": "r18dev", "source_id": "Fixture C"})
    releases.errors["metatube"] = IntegrationError("rate_limited", "Fixture limit", http_status=429, retry_after=300)
    assert client.post(f"/api/subscriptions/{first['id']}/check", json={}).status_code == 429
    assert client.post(f"/api/subscriptions/{second['id']}/check", json={}).status_code == 429
    runtime.subscriptions.tick()
    assert sum(provider == "metatube" for provider, _ in releases.calls) == 1
    assert any(provider == "r18dev" for provider, _ in releases.calls)
    runtime.subscriptions.clock = lambda: NOW + 301
    releases.errors.clear()
    assert client.post(f"/api/subscriptions/{second['id']}/check", json={}).status_code == 200


def test_multiple_selected_versions_keep_history_and_request_replay_after_removed_update(api):
    client, runtime, server, search, releases = api
    subscription = client.post("/api/subscriptions", json={"kind": "actor", "provider": "r18dev", "source_id": "Fixture Actor"}).json()
    releases.feeds["Fixture Actor"] = {"title": "Fixture Actor", "timezone": "UTC", "releases": [actor_release("ABF-306", "2026-12-01")]}
    client.post(f"/api/subscriptions/{subscription['id']}/check", json={})
    item = client.get("/api/updates").json()["items"][0]
    search.results = [search.add("version-a", "ABF-306 [720p]", "1"), search.add("version-b", "ABF-306 [1080p]", "2")]
    client.post(f"/api/updates/{item['id']}/search", json={})
    first_payload = {"candidate_id": "version-a", "update_id": item["id"], "work": {**item["work"], "tags": ["720p"]}}
    second_payload = {"candidate_id": "version-b", "update_id": item["id"], "work": {**item["work"], "tags": ["1080p"]}}
    first = client.post("/api/downloads", json=first_payload, headers={"Idempotency-Key": "order-key-first"})
    second = client.post("/api/downloads", json=second_payload, headers={"Idempotency-Key": "order-key-second"})
    assert first.status_code == second.status_code == 200
    assert first.json()["id"] != second.json()["id"]
    pending = client.get("/api/updates?state=pending").json()["items"]
    history = client.get("/api/updates?state=queued").json()["items"]
    assert not pending and len(history) == 1 and len(history[0]["orders"]) == 2 and len(history[0]["candidates"]) == 2
    runtime.downloads.process(first.json()["id"])
    runtime.downloads.process(second.json()["id"])
    assert server.writes.count("/api/fs/add_offline_download") == 2
    runtime.store.delete("updates", item["id"])
    client.patch("/api/settings", json={"subtitle_language": "en", "roots": {"av": "/other-av"}})
    replay = client.post("/api/downloads", json=first_payload, headers={"Idempotency-Key": "order-key-first"})
    assert replay.status_code == 200 and replay.json()["id"] == first.json()["id"] and replay.json()["reused"]
    assert server.writes.count("/api/fs/add_offline_download") == 2
    altered = client.post("/api/downloads", json=second_payload, headers={"Idempotency-Key": "order-key-first"})
    assert altered.status_code == 409


def test_quick_download_after_saving_tag_preferences_applies_default_tags(api):
    client, runtime, server, search, releases = api
    saved = client.patch("/api/settings", json={
        "quick_order_enabled": True,
        "version_tag_preferences": {"av": ["1080p"]},
    })
    assert saved.status_code == 200 and saved.json()["version_tag_preferences"]["av"] == ["1080p"]
    subscription = client.post("/api/subscriptions", json={"kind": "actor", "provider": "r18dev", "source_id": "Fixture Actor"}).json()
    releases.feeds["Fixture Actor"] = {"title": "Fixture Actor", "timezone": "UTC", "releases": [actor_release("WAAA-711", "2026-12-01")]}
    client.post(f"/api/subscriptions/{subscription['id']}/check", json={})
    item = client.get("/api/updates").json()["items"][0]
    search.results = [search.add("fhd-candidate", "+++ [FHD] WAAA-711 Fixture Release", "1")]
    client.post(f"/api/updates/{item['id']}/search", json={})

    created = client.post(
        "/api/downloads",
        json={"candidate_id": "fhd-candidate", "update_id": item["id"], "quick": True},
        headers={"Idempotency-Key": "quick-pref-key"},
    )
    assert created.status_code == 200
    task = created.json()
    assert task["work"]["tags"] == ["1080p"]
    assert task["target"]["file_path"] == "/av/WAAA-711/WAAA-711 - [1080p].mkv"

    runtime.downloads.process(task["id"])
    running = runtime.downloads.get(task["id"])
    server.tasks[running["remote_id"]]["state"] = 2
    server.lists[running["task_dir"]].append(object_row("4k688.com@WAAA-711.mp4", size=200 * 1024**2, identity="video-waaa"))
    for _ in range(3):
        runtime.downloads.process(task["id"])
    completed = runtime.downloads.get(task["id"])
    assert completed["state"] == "completed"
    assert completed["files"][0]["target"] == "/av/WAAA-711/WAAA-711 - [1080p].mp4"


def make_legacy_source(directory, server):
    data, keys = directory / ".piktidy/data", directory / ".piktidy/keys"
    data.mkdir(parents=True)
    keys.mkdir(parents=True)
    old_key = Fernet.generate_key()
    (keys / "master.key").write_bytes(old_key)
    cipher = Fernet(old_key)
    work = normalize_work({"category": "movie", "title": "Fixture", "year": 2024, "tags": ["720p"]})
    config = {"openlist_url": "https://cloud.test/prefix", "roots": ROOTS}
    target = preview_paths(work, {**config, "naming": {"movie": ["title", "year"]}}, extension=".mkv")
    path = target["file_path"]
    directory_path = dirname(path)
    server.lists["/movies"].append(object_row(basename(directory_path), directory=True))
    server.lists[directory_path] = [object_row(basename(path), size=200 * 1024**2, identity="legacy-video", content_hash="gcid:" + "a" * 40)]
    fingerprint = {"path": "/temp/legacy/Fixture.2024.mkv", "is_dir": False, "is_link": False, "size": 200 * 1024**2,
                   "id": "legacy-video", "modified": "2026-01-01T00:00:00Z", "created": "2026-01-01T00:00:00Z", "content_hash": "gcid:" + "a" * 40}
    plan = {"sources": [fingerprint], "moves": [{"source": fingerprint["path"], "target": path, "kind": "video"}], "retained": []}
    conn = sqlite3.connect(data / "piktidy.sqlite3")
    conn.executescript("""
        CREATE TABLE settings(document TEXT);
        CREATE TABLE secret_values(name TEXT,ciphertext TEXT);
        CREATE TABLE works(work_key TEXT,snapshot TEXT);
        CREATE TABLE tasks(id TEXT,state TEXT,binding TEXT,infohash TEXT,confirmation TEXT,task_dir TEXT,created_at REAL,updated_at REAL,plan_revision INTEGER,magnet_ciphertext TEXT);
        CREATE TABLE archive_plans(task_id TEXT,revision INTEGER,document TEXT);
        CREATE TABLE subtitle_jobs(id TEXT,task_id TEXT,video_key TEXT,video_path TEXT,source_path TEXT,fingerprint TEXT,language TEXT,automatic INTEGER,revision INTEGER,state TEXT,message TEXT,target_path TEXT,candidates TEXT,created_at REAL,updated_at REAL,upload_attempt_id TEXT);
    """)
    conn.execute("INSERT INTO settings VALUES(?)", (json.dumps(config),))
    conn.execute("INSERT INTO secret_values VALUES(?,?)", ("token", cipher.encrypt(b"fixture-token").decode()))
    conn.execute("INSERT INTO works VALUES(?,?)", (work["work_key"], json.dumps(work)))
    conn.execute("INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?,?,?)", ("legacy-task", "completed", "legacy-binding", parse_magnet(MAGNET)["infohash"], json.dumps({"work": work, "roots": ROOTS, "target": target}), "/temp/legacy", NOW, NOW, 1, cipher.encrypt(MAGNET.encode()).decode()))
    conn.execute("INSERT INTO archive_plans VALUES(?,?,?)", ("legacy-task", 1, json.dumps(plan)))
    conn.execute("INSERT INTO subtitle_jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", ("legacy-job", "legacy-task", "video-key", path, fingerprint["path"], json.dumps({**fingerprint, "path": path}), "zh-CN", 0, 1, "uploaded", None, path.rsplit(".", 1)[0] + ".zh-CN.srt", "[]", NOW, NOW, "legacy-attempt"))
    conn.commit()
    conn.close()
    return path


def source_manifest(directory):
    return {str(path.relative_to(directory)): (path.stat().st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest())
            for path in directory.rglob("*") if path.is_file()}


def test_legacy_import_is_read_only_reuses_completed_tasks_and_subtitle_history(tmp_path):
    source = tmp_path / "original-reference"
    server = CloudHTTP()
    path = make_legacy_source(source, server)
    before = source_manifest(source)
    config = Config(data_dir=tmp_path / "v2/data", key_file=tmp_path / "v2/keys/master.key", web_dir=tmp_path / "v2/web", worker_enabled=False)
    runtime = Runtime(config, openlist_factory=cloud_factory(server), search=SearchStub(), releases=ReleasesStub())
    report = import_legacy(runtime, source)
    assert report["tasks"] == 1 and report["subtitle_jobs"] == 1 and report["connection_checked"]
    assert source_manifest(source) == before and not server.writes
    jobs = runtime.subtitles.list("legacy-task")["items"]
    assert len(jobs) == 1 and jobs[0]["state"] == "saved" and jobs[0]["legacy_id"] == "legacy-job"
    assert jobs[0]["id"] == digest(["legacy-task", path, "zh-CN"])[:32]
    task = runtime.downloads.create({"magnet": MAGNET, "work": {"category": "movie", "title": "Fixture", "year": 2024}}, "reused-old-request")
    assert task["id"] == "legacy-task" and task["reused"]
    assert import_legacy(runtime, source)["tasks"] == 1
    assert len(runtime.store.all("tasks")) == 1 and source_manifest(source) == before and not server.writes
    assert "fixture-token" not in json.dumps(runtime.settings.public())
    runtime.close()


def test_patch_duplicate_subscription_rejected_and_failed_order_falls_back_from_ordered(api):
    client, runtime, _, search, releases = api
    first = client.post("/api/subscriptions", json={"kind": "actor", "provider": "r18dev", "source_id": "Actor One"}).json()
    second = client.post("/api/subscriptions", json={"kind": "actor", "provider": "r18dev", "source_id": "Actor Two"}).json()
    duplicate = client.patch(f"/api/subscriptions/{second['id']}", json={"source_id": "  actor one  "})
    assert duplicate.status_code == 409 and duplicate.json()["code"] == "ALREADY_SUBSCRIBED"

    releases.feeds["Actor One"] = {"title": "Actor One", "timezone": "UTC", "releases": [actor_release("ABF-306", "2026-12-01")]}
    assert client.post(f"/api/subscriptions/{first['id']}/check", json={}).status_code == 200
    search.results = [search.add("cand-1", "ABF-306 [1080p]")]
    item = client.get("/api/updates").json()["items"][0]
    assert client.post(f"/api/updates/{item['id']}/search", json={}).status_code == 200
    runtime.store.save("tasks", "failed-order", {"state": "failed"})
    stored = runtime.store.get("updates", item["id"])
    stored["orders"] = [{"task_id": "failed-order", "candidate_id": "cand-1"}]
    runtime.store.save("updates", item["id"], stored)
    loaded = client.get("/api/updates?state=pending").json()["items"]
    assert len(loaded) == 1 and loaded[0]["state"] == "ready"
    runtime.settings.connect({})
    runtime.store.save("tasks", "cleanup-bad", {"state": "completed", "active": False, "cleanup_status": "failed"})
    status = client.get("/api/status").json()
    assert status["connected"] is True and status["needs_attention"] >= 1


def test_settings_draft_empty_token_and_temp_only_test(tmp_path):
    server = CloudHTTP()
    runtime, _, _, _ = runtime_at(tmp_path, server=server)
    try:
        with pytest.raises(AppError) as error:
            runtime.settings.test({"token": ""})
        assert error.value.code == "CONNECTION_NEEDED"
        result = runtime.settings.test({"roots": {"temp": "/temp", "movie": "", "tv": "", "av": ""}})
        assert result["roots"]["temp"] == "/temp"
    finally:
        runtime.close()


def test_subtitle_search_does_not_block_downloads_lock(tmp_path):
    import threading
    server = CloudHTTP()
    task_path = "/movies/Fixture (2024)/Fixture (2024).mkv"
    server.lists["/movies"] = [object_row("Fixture (2024)", directory=True)]
    server.lists["/movies/Fixture (2024)"] = [object_row("Fixture (2024).mkv", size=200 * 1024**2, identity="v-1", content_hash="gcid:" + "a" * 40)]
    runtime, _, _, _ = runtime_at(tmp_path, server=server)
    try:
        runtime.store.save("tasks", "done-1", {
            "id": "done-1", "state": "completed", "title": "Fixture", "category": "movie", "active": False,
            "work": {"category": "movie", "title": "Fixture", "year": 2024},
            "snapshot": runtime.settings.read(network=False),
            "files": [{"kind": "video", "source": "/temp/done-1/Fixture.mkv", "target": task_path,
                       "fingerprint": {"path": task_path, "is_dir": False, "is_link": False, "size": 200 * 1024**2, "id": "v-1"}}],
        })
        entered, release = threading.Event(), threading.Event()
        class SlowSource:
            def search(self, **kwargs):
                entered.set()
                release.wait(timeout=3)
                return []
        runtime.subtitles.source = SlowSource()
        thread = threading.Thread(target=lambda: runtime.subtitles.search("done-1", {"language": "zh-CN"}), daemon=True)
        thread.start()
        assert entered.wait(timeout=2)
        acquired = runtime.downloads.lock.acquire(timeout=0.5)
        try:
            assert acquired, "downloads.lock should stay free during slow external subtitle search"
        finally:
            if acquired:
                runtime.downloads.lock.release()
            release.set()
            thread.join(timeout=2)
    finally:
        runtime.close()


def test_updating_search_providers_uses_new_sources_and_wakes_waiting_updates(tmp_path):
    provider_calls = []

    class ProviderAwareSearch(SearchStub):
        def __init__(self, settings):
            super().__init__()
            self.settings = settings
            self.by_provider = {"sukebei": [], "nyaa": []}
            self.statuses = {}

        def search(self, query, **kwargs):
            active = list(self.settings.read(network=False).get("providers", []))
            provider_calls.append((query, list(active)))
            self.calls.append(query)
            items = [
                copy.deepcopy(row)
                for name in active
                if self.statuses.get(name, "ok") in {"ok", "cached"}
                for row in self.by_provider.get(name, [])
            ]
            providers = [{"id": name, "status": self.statuses.get(name, "ok"),
                          **({"message": f"{name} blocked"} if self.statuses.get(name) == "blocked" else {})}
                         for name in active]
            return {"items": items, "providers": providers, "next_cursor": None}

    runtime, _, search, releases = runtime_at(tmp_path)
    search = ProviderAwareSearch(runtime.settings)
    runtime.search = runtime.subscriptions.search = runtime.downloads.search = search
    try:
        with TestClient(create_app(runtime=runtime), base_url="http://127.0.0.1:8080") as client:
            csrf = client.get("/api/session").json()["csrf_token"]
            client.headers["X-CSRF-Token"] = csrf
            subscription = client.post("/api/subscriptions", json={
                "kind": "actor", "provider": "r18dev", "source_id": "Fixture Actor",
            }).json()
            releases.feeds["Fixture Actor"] = {
                "title": "Fixture Actor", "timezone": "UTC",
                "releases": [actor_release("CAWB-040", "2026-12-01")],
            }
            assert client.post(f"/api/subscriptions/{subscription['id']}/check", json={}).json()["added"] == 1
            item = client.get("/api/updates").json()["items"][0]

            # Empty results under Sukebei schedule a 6-hour wait; disabling providers surfaces SEARCH_SOURCE_REQUIRED.
            assert client.patch("/api/settings", json={"providers": []}).status_code == 200
            empty_sources = client.post(f"/api/updates/{item['id']}/search", json={}).json()
            assert empty_sources["search_code"] == "SEARCH_SOURCE_REQUIRED"

            assert client.patch("/api/settings", json={"providers": ["sukebei"]}).status_code == 200
            searched = client.post(f"/api/updates/{item['id']}/search", json={}).json()
            assert searched["state"] == "waiting_candidates" and searched["search_code"] is None
            assert searched["next_search_at"] == NOW + 6 * 3600

            # Enabling Nyaa wakes up waiting updates immediately and queries Nyaa instead of Sukebei.
            search.by_provider["nyaa"] = [search.add("nyaa-1", "CAWB-040 [1080p]", "2", provider_id="nyaa", sources=["nyaa"])]
            assert client.patch("/api/settings", json={"providers": ["nyaa"]}).status_code == 200
            woken = runtime.store.get("updates", item["id"])
            assert woken["next_search_at"] == 0

            runtime.subscriptions.clock = lambda: NOW + 10
            runtime.subscriptions.tick()
            assert provider_calls[-1] == ("CAWB-040", ["nyaa"])
            ready = client.get("/api/updates").json()["items"][0]
            assert ready["state"] == "ready" and [row["id"] for row in ready["candidates"]] == ["nyaa-1"]

            # All-provider failures record PROVIDERS_FAILED, which clears once a later search succeeds.
            search.statuses["nyaa"] = "blocked"
            failed = client.post(f"/api/updates/{item['id']}/search", json={}).json()
            assert failed["search_code"] == "PROVIDERS_FAILED"
            search.statuses.clear()
            recovered = client.post(f"/api/updates/{item['id']}/search", json={}).json()
            assert recovered["search_code"] is None
    finally:
        runtime.close()


def test_readding_subscription_reconnects_orders_infohash_and_owned_without_keeping_ignored(api):
    client, runtime, server, search, releases = api
    rule = client.post("/api/subscriptions", json={
        "kind": "actor", "provider": "r18dev", "source_id": "Fixture Actor", "start_date": "2026-11-01",
    }).json()
    releases.feeds["Fixture Actor"] = {
        "title": "Fixture Actor", "timezone": "UTC",
        "releases": [
            actor_release("CAWB-73", "2026-11-27"),
            actor_release("SODAH-003", "2026-11-28"),
            actor_release("NAAC-036", "2026-11-29"),
        ],
    }
    assert client.post(f"/api/subscriptions/{rule['id']}/check", json={}).json()["added"] == 3
    by_code = {row["work"]["code"]: row for row in client.get("/api/updates").json()["items"]}

    # Search and place an archived order on CAWB-73, mark SODAH-003 owned, and ignore NAAC-036.
    cand_fhd = search.add("old-fhd", "CAWB-073 [1080p]", "a", provider_id="sukebei")
    search.results = [cand_fhd]
    client.post(f"/api/updates/{by_code['CAWB-73']['id']}/search", json={})
    task = client.post("/api/downloads", json={
        "candidate_id": "old-fhd", "update_id": by_code["CAWB-73"]["id"],
        "work": {**by_code["CAWB-73"]["work"], "tags": ["1080p"]},
    }, headers={"Idempotency-Key": "order-cawb-73"}).json()
    runtime.downloads.process(task["id"])
    submitted = client.get(f"/api/tasks/{task['id']}").json()
    assert submitted["state"] == "downloading" and submitted["remote_id"]
    server.tasks[submitted["remote_id"]]["state"] = 2
    server.lists[submitted["task_dir"]] = [
        object_row("CAWB-073.mp4", size=200 * 1024**2, identity="fhd-vid", content_hash="gcid:" + "a" * 40),
    ]
    for _ in range(4):
        if client.get(f"/api/tasks/{task['id']}").json()["state"] == "completed":
            break
        runtime.downloads.process(task["id"])
    assert client.get(f"/api/tasks/{task['id']}").json()["state"] == "completed"

    assert client.post(f"/api/updates/{by_code['SODAH-003']['id']}/ignore", json={"state": "owned"}).json()["state"] == "owned"
    assert client.post(f"/api/updates/{by_code['NAAC-036']['id']}/ignore", json={"ignored": True}).json()["state"] == "ignored"

    # Deleting the sole subscription removes all 3 updates while tasks and owned_works persist.
    assert client.delete(f"/api/subscriptions/{rule['id']}").status_code == 200
    assert client.get("/api/updates").json()["items"] == []
    assert client.get(f"/api/tasks/{task['id']}").json()["state"] == "completed"

    # Re-adding the same actor subscription (even with padded CAWB-073 spelling) restores owned + archived + infohash order match.
    recreated = client.post("/api/subscriptions", json={
        "kind": "actor", "provider": "metatube", "source_id": "Fixture Actor", "start_date": "2026-11-01",
    }).json()
    releases.feeds["Fixture Actor"] = {
        "title": "Fixture Actor", "timezone": "UTC",
        "releases": [
            actor_release("CAWB-073", "2026-11-27"),
            actor_release("SODAH-003", "2026-11-28"),
            actor_release("NAAC-036", "2026-11-29"),
        ],
    }
    assert client.post(f"/api/subscriptions/{recreated['id']}/check", json={}).json()["added"] == 3
    restored = {row["work"]["code"]: row for row in client.get("/api/updates").json()["items"]}
    assert restored["CAWB-073"]["state"] == "archived"
    assert restored["CAWB-073"]["next_search_at"] is None
    assert restored["CAWB-073"]["orders"][0]["task_id"] == task["id"]
    assert restored["CAWB-073"]["orders"][0]["infohash"] == cand_fhd["infohash"]
    assert restored["SODAH-003"]["state"] == "owned"
    assert restored["NAAC-036"]["state"] == "waiting_candidates"

    # Re-searching Sukebei gives a brand-new candidate_id with the same infohash; order metadata exposes infohash for UI matching.
    search.results = [
        search.add("new-fhd-id", "CAWB-073 [1080p]", "a", provider_id="sukebei"),
        search.add("new-ltx-id", "CAWB-073 [720p]", "b", provider_id="sukebei"),
    ]
    researched = client.post(f"/api/updates/{restored['CAWB-073']['id']}/search", json={}).json()
    assert researched["state"] == "archived"
    assert researched["orders"][0]["candidate_id"] == "old-fhd"
    assert researched["orders"][0]["infohash"] == "a" * 40 and researched["orders"][0]["provider_id"] == "sukebei"

    # Putting owned back to pending clears owned_works so future re-subscriptions start fresh too.
    assert client.post(f"/api/updates/{restored['SODAH-003']['id']}/ignore", json={"state": "ready"}).json()["state"] == "waiting_candidates"
    assert client.delete(f"/api/subscriptions/{recreated['id']}").status_code == 200
    third = client.post("/api/subscriptions", json={
        "kind": "actor", "provider": "r18dev", "source_id": "Fixture Actor", "start_date": "2026-11-01",
    }).json()
    client.post(f"/api/subscriptions/{third['id']}/check", json={})
    after_clear = {row["work"]["code"]: row for row in client.get("/api/updates").json()["items"]}
    assert after_clear["SODAH-003"]["state"] == "waiting_candidates"
    assert after_clear["CAWB-073"]["state"] == "archived"


def test_readding_series_subscription_matches_history_per_episode(api):
    client, runtime, _, _, releases = api
    series = client.post("/api/subscriptions", json={
        "kind": "series", "provider": "tvmaze", "source_id": "12", "start_season": 1, "start_episode": 1,
    }).json()
    releases.feeds["12"] = {
        "title": "Fixture Series", "timezone": "UTC",
        "releases": [series_release(1, "2026-12-01"), series_release(2, "2026-12-01")],
    }
    client.post(f"/api/subscriptions/{series['id']}/check", json={})
    ep1 = next(row for row in client.get("/api/updates").json()["items"] if row["work"]["episode"] == 1)
    runtime.store.save("tasks", "ep1-task", {"id": "ep1-task", "state": "completed", "work": ep1["work"], "infohash": "1" * 40})
    assert client.delete(f"/api/subscriptions/{series['id']}").status_code == 200

    readded = client.post("/api/subscriptions", json={
        "kind": "series", "provider": "tvmaze", "source_id": "12", "start_season": 1, "start_episode": 1,
    }).json()
    client.post(f"/api/subscriptions/{readded['id']}/check", json={})
    episodes = {row["work"]["episode"]: row for row in client.get("/api/updates").json()["items"]}
    assert episodes[1]["state"] == "archived" and episodes[1]["orders"][0]["task_id"] == "ep1-task"
    assert episodes[2]["state"] == "waiting_candidates" and episodes[2]["orders"] == []


def test_prepare_and_quick_download_detect_existing_av_folder_across_zero_variants(api):
    client, _, server, search, _ = api
    server.lists[ROOTS["av"]] = [object_row("CAWB-73", directory=True)]
    server.lists[ROOTS["av"] + "/CAWB-73"] = [
        object_row("CAWB-73.mp4", size=200 * 1024**2, identity="old-video", content_hash="gcid:" + "c" * 40),
    ]
    cand = search.add("ltx-cawb", "CAWB-073 [720p]", "d")
    prepared = client.post("/api/downloads/prepare", json={
        "candidate_id": cand["id"],
        "work": {"category": "av", "title": "CAWB-073", "code": "CAWB-073"},
    })
    assert prepared.status_code == 200
    assert prepared.json()["duplicates"] == [{
        "kind": "work",
        "path": ROOTS["av"] + "/CAWB-73/CAWB-73.mp4",
        "message": "已有同作品文件",
    }]
    client.patch("/api/settings", json={"quick_order_enabled": True})
    blocked_quick = client.post("/api/downloads", json={
        "candidate_id": cand["id"],
        "work": {"category": "av", "title": "CAWB-073", "code": "CAWB-073"},
        "quick": True,
    }, headers={"Idempotency-Key": "quick-existing-folder"})
    assert blocked_quick.status_code == 409 and blocked_quick.json()["code"] == "DUPLICATE_FOUND"


def test_multi_source_subscription_validation_dedup_and_patch(api):
    client, runtime, _, _, _ = api
    created = client.post("/api/subscriptions", json={
        "kind": "actor",
        "provider": "r18dev",
        "source_id": "彩月七绪，彩月七緒\nMomo Sakura",
        "search_aliases": "别名一、别名二",
    })
    assert created.status_code == 200
    body = created.json()
    assert body["source_ids"] == ["彩月七绪", "彩月七緒", "Momo Sakura"]
    assert body["source_id"] == "彩月七绪, 彩月七緒, Momo Sakura"
    assert body["search_aliases"] == ["别名一", "别名二"]

    duplicate = client.post("/api/subscriptions", json={
        "kind": "actor",
        "provider": "r18dev",
        "source_ids": ["momo sakura", "彩月七緒", "彩月七绪"],
    })
    assert duplicate.status_code == 409 and duplicate.json()["code"] == "ALREADY_SUBSCRIBED"

    bangumi = client.post("/api/subscriptions", json={
        "kind": "series",
        "provider": "bangumi",
        "source_id": "https://bangumi.tv/subject/10380; 20450, 10380",
        "search_aliases": ["Frieren", "Sousou no Frieren"],
    })
    assert bangumi.status_code == 200
    assert bangumi.json()["source_ids"] == ["10380", "20450"]
    assert bangumi.json()["source_id"] == "10380, 20450"

    saved_sub = runtime.store.get("subscriptions", body["id"])
    saved_sub["last_check"] = {"status": "ok", "at": NOW, "seen": 1, "matched": 1, "filtered": 0, "added": 0}
    runtime.store.save("subscriptions", body["id"], saved_sub)
    paused = client.patch(f"/api/subscriptions/{body['id']}", json={"paused": True})
    assert paused.status_code == 200 and paused.json()["last_check"]["status"] == "ok"
    assert paused.json()["source_ids"] == ["彩月七绪", "彩月七緒", "Momo Sakura"]

    updated = client.patch(f"/api/subscriptions/{body['id']}", json={"source_id": "新演员A，新演员B"})
    assert updated.status_code == 200
    assert updated.json()["source_ids"] == ["新演员A", "新演员B"]
    assert updated.json()["source_id"] == "新演员A, 新演员B"
    assert updated.json()["search_aliases"] == ["别名一", "别名二"]


def test_metatube_providers_defaults_validation_and_patch_reset(api):
    client, runtime, _, _, _ = api
    default_rule = client.post("/api/subscriptions", json={
        "kind": "actor", "provider": "metatube", "source_id": "Actor One",
    })
    assert default_rule.status_code == 200
    assert default_rule.json()["metatube_providers"] == ["FANZA"]

    empty_mt = client.post("/api/subscriptions", json={
        "kind": "actor", "provider": "metatube", "source_id": "Actor Two", "metatube_providers": [],
    })
    assert empty_mt.status_code == 422

    multi_mt = client.post("/api/subscriptions", json={
        "kind": "actor", "provider": "metatube", "source_id": "Actor Three",
        "metatube_providers": ["avbase", "fanza", "mgs", "JAVBUS"],
    })
    assert multi_mt.status_code == 200
    assert multi_mt.json()["metatube_providers"] == ["AVBASE", "FANZA", "MGS", "JavBus"]

    sub_id = multi_mt.json()["id"]
    stored = runtime.store.get("subscriptions", sub_id)
    stored["continuation"] = "abc:6"
    stored["last_check"] = {"status": "ok", "at": NOW, "seen": 2, "matched": 2, "filtered": 0, "added": 0}
    runtime.store.save("subscriptions", sub_id, stored)
    patched = client.patch(f"/api/subscriptions/{sub_id}", json={"metatube_providers": ["AVBASE", "SOD"]})
    assert patched.status_code == 200
    assert patched.json()["metatube_providers"] == ["AVBASE", "SOD"]
    assert patched.json()["more_pending"] is False
    assert patched.json()["last_check"] is None


def test_subscriptions_accept_bt4g_seederless_candidates_filter_junk_and_prefer_seeded(api):
    client, _, server, search, releases = api
    saved = client.patch("/api/settings", json={"providers": ["sukebei", "bt4g"]})
    assert saved.status_code == 200 and saved.json()["providers"] == ["sukebei", "bt4g"]

    rule = client.post("/api/subscriptions", json={
        "kind": "actor", "provider": "metatube", "source_id": "Fixture Actor", "exclude": ["collection"],
    }).json()
    releases.feeds["Fixture Actor"] = {
        "title": "Fixture Actor", "timezone": "UTC",
        "releases": [actor_release("SNOS-365", "2026-12-01")],
    }
    assert client.post(f"/api/subscriptions/{rule['id']}/check", json={}).json()["added"] == 1
    item = client.get("/api/updates").json()["items"][0]

    search.results = [
        search.add("bt4g-commentary", "AV解说 SNOS-365 十分钟看完", "1", provider_id="bt4g", sources=["bt4g"], seeders=None),
        search.add("bt4g-bundle", "SNOS-364 SNOS-365 SNOS-366", "2", provider_id="bt4g", sources=["bt4g"], seeders=None),
        search.add("bt4g-collection", "SNOS-365 白上咲花 合集", "3", provider_id="bt4g", sources=["bt4g"], seeders=None),
        search.add("bt4g-tiny", "SNOS-365 promo.mp4", "4", provider_id="bt4g", sources=["bt4g"], seeders=None,
                   size_bytes=5 * 1024**2),
        search.add("bt4g-zero", "SNOS-365 [1080p]", "5", provider_id="bt4g", sources=["bt4g"], seeders=0),
        search.add("sukebei-no-seeders", "SNOS-365 [1080p]", "6", provider_id="sukebei", sources=["sukebei"], seeders=None),
        search.add("bt4g-valid", "SNOS-365-UC [1080p]", "7", provider_id="bt4g", sources=["bt4g"], seeders=None),
        search.add("sukebei-seeded", "SNOS-365 [1080p]", "8", provider_id="sukebei", sources=["sukebei"], seeders=12),
    ]
    found = client.post(f"/api/updates/{item['id']}/search", json={}).json()
    assert [row["id"] for row in found["candidates"]] == ["sukebei-seeded", "bt4g-valid"]
    assert found["state"] == "ready" and not server.writes


def test_researching_after_disabling_provider_drops_unordered_candidates_but_keeps_ordered(api):
    client, runtime, server, search, releases = api
    by_provider = {
        "sukebei": lambda query: [
            search.add(f"suke-ordered-{query}", f"{query} [1080p]", "1", provider_id="sukebei", sources=["sukebei"], seeders=20),
            search.add(f"suke-unordered-{query}", f"{query} [720p]", "2", provider_id="sukebei", sources=["sukebei"], seeders=10),
        ],
        "bt4g": lambda query: [
            search.add(f"bt4g-{query}", query, "3", provider_id="bt4g", sources=["bt4g"], seeders=None),
        ],
    }
    provider_status = {}

    def provider_aware_search(query, **kwargs):
        active = list(runtime.settings.read(network=False).get("providers", []))
        items = [
            copy.deepcopy(row)
            for name in active
            if provider_status.get(name, "ok") == "ok"
            for row in by_provider.get(name, lambda _: [])(query)
        ]
        providers = [
            {"id": name, "status": provider_status.get(name, "ok"),
             **({"message": f"{name} failed"} if provider_status.get(name, "ok") != "ok" else {})}
            for name in active
        ]
        return {"items": items, "providers": providers, "next_cursor": None}

    search.search = provider_aware_search
    rule = client.post("/api/subscriptions", json={
        "kind": "actor", "provider": "metatube", "source_id": "Fixture Actor",
    }).json()
    releases.feeds["Fixture Actor"] = {
        "title": "Fixture Actor", "timezone": "UTC",
        "releases": [actor_release("SNOS-473", "2026-12-01"), actor_release("SNOS-474", "2026-12-02")],
    }
    assert client.post(f"/api/subscriptions/{rule['id']}/check", json={}).json()["added"] == 2
    by_code = {row["work"]["code"]: row for row in client.get("/api/updates").json()["items"]}

    # Initial search under Sukebei finds both Sukebei versions; user orders one on SNOS-473.
    assert [row["id"] for row in client.post(f"/api/updates/{by_code['SNOS-473']['id']}/search", json={}).json()["candidates"]] == [
        "suke-ordered-SNOS-473", "suke-unordered-SNOS-473",
    ]
    assert client.post("/api/downloads", json={
        "candidate_id": "suke-ordered-SNOS-473", "update_id": by_code["SNOS-473"]["id"],
    }, headers={"Idempotency-Key": "order-snos-473"}).status_code == 200
    assert [row["id"] for row in client.post(f"/api/updates/{by_code['SNOS-474']['id']}/search", json={}).json()["candidates"]] == [
        "suke-ordered-SNOS-474", "suke-unordered-SNOS-474",
    ]

    # Disable Sukebei, keep only BT4G, and simulate BT4G failure first: existing candidates stay intact during outage.
    assert client.patch("/api/settings", json={"providers": ["bt4g"]}).status_code == 200
    provider_status["bt4g"] = "timeout"
    during_outage = client.post(f"/api/updates/{by_code['SNOS-474']['id']}/search", json={}).json()
    assert [row["id"] for row in during_outage["candidates"]] == ["suke-ordered-SNOS-474", "suke-unordered-SNOS-474"]

    # Once BT4G succeeds, unordered Sukebei rows are pruned while ordered Sukebei versions stay paired.
    provider_status.clear()
    after_switch = client.post(f"/api/updates/{by_code['SNOS-473']['id']}/search", json={}).json()
    assert [row["id"] for row in after_switch["candidates"]] == ["suke-ordered-SNOS-473", "bt4g-SNOS-473"]

    # Even if BT4G returns 0 matches cleanly, disabled unordered Sukebei candidates do not remain behind.
    by_provider["bt4g"] = lambda _: []
    empty_bt4g = client.post(f"/api/updates/{by_code['SNOS-474']['id']}/search", json={}).json()
    assert empty_bt4g["candidates"] == [] and empty_bt4g["state"] == "waiting_candidates"
    assert not server.writes


def test_subscriptions_accept_btsow_seederless_candidates(api):
    client, _, server, search, releases = api
    saved = client.patch("/api/settings", json={"providers": ["btsow"]})
    assert saved.status_code == 200 and saved.json()["providers"] == ["btsow"]

    rule = client.post("/api/subscriptions", json={
        "kind": "actor", "provider": "metatube", "source_id": "Fixture Actor",
    }).json()
    releases.feeds["Fixture Actor"] = {
        "title": "Fixture Actor", "timezone": "UTC",
        "releases": [actor_release("SNOS-473", "2026-12-01")],
    }
    assert client.post(f"/api/subscriptions/{rule['id']}/check", json={}).json()["added"] == 1
    item = client.get("/api/updates").json()["items"][0]

    search.results = [
        search.add("btsow-valid", "SNOS-473.mp4", "9", provider_id="btsow", sources=["btsow"], seeders=None),
    ]
    found = client.post(f"/api/updates/{item['id']}/search", json={}).json()
    assert [row["id"] for row in found["candidates"]] == ["btsow-valid"]
    assert found["state"] == "ready" and not server.writes
