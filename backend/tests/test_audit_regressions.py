"""Regression tests covering audited backend bugs and workflow fixes."""

from __future__ import annotations

import copy
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from piktidy_v2.app import create_app
from piktidy_v2.domain import infer_work, normalize_work, strip_format_chars
from piktidy_v2.errors import AppError
from piktidy_v2.integrations.openlist import OpenList
from piktidy_v2.integrations.r18catalog import _copy_text
from piktidy_v2.integrations.releases import _movie_identity, _name, fanza_catalog_identity
from piktidy_v2.integrations.search import SearchService
from piktidy_v2.integrations.subtitlecat import SubtitleCat
from piktidy_v2.proxy import UNAVAILABLE_PROXY
from piktidy_v2.subtitles import SubtitleService

from test_app_subscriptions import NOW, ReleasesStub, actor_release, runtime_at
from test_core_workflow import World
from test_integrations import CloudHTTP, ROOTS, cloud_factory, object_row, response as ol_response
from test_proxy import CoreFactory, DIRECT, Feed, SUBSCRIPTION, node


SRT_BYTES = b"1\n00:00:00,000 --> 00:00:02,000\nHello world\n"


class StubSubtitleSource:
    def __init__(self, candidates=None, content=SRT_BYTES):
        self.candidates = candidates or [
            {
                "id": "cand-1",
                "title": "Example 2024",
                "source_note": "zh-CN",
                "downloads": 42,
                "likes": 5,
                "dislikes": 0,
                "ratings": ["like"],
                "match": "完全匹配",
                "automatic_match": True,
                "asset": "/subs/1/example-zh-CN.srt",
                "extension": ".srt",
            },
            {
                "id": "cand-2",
                "title": "Example 2024 Alt",
                "source_note": "zh-CN",
                "downloads": 18,
                "likes": 2,
                "dislikes": 0,
                "ratings": ["like"],
                "match": "完全匹配",
                "automatic_match": False,
                "asset": "/subs/2/example-alt-zh-CN.srt",
                "extension": ".srt",
            },
        ]
        self.content = content

    def search(self, *, work, language, video_path, source_path=None, query=None, proxy=None):
        return copy.deepcopy(self.candidates)

    def download(self, candidate, *, language, proxy=None):
        return self.content

    def close(self):
        pass


class RebindCloudHTTP(CloudHTTP):
    def __init__(self):
        super().__init__()
        self.mount_id = 4

    def __call__(self, request):
        route = request.url.path.removeprefix("/prefix")
        if route == "/api/admin/storage/list":
            return ol_response(
                {
                    "total": 1,
                    "content": [
                        {
                            "id": self.mount_id,
                            "mount_path": "/PikPak",
                            "driver": "PikPak",
                            "disabled": False,
                            "status": "work",
                            "modified": self.mount_modified,
                        }
                    ],
                }
            )
        return super().__call__(request)


# #1: subtitle reset from upload_unknown/staged & switching candidate after needs_review
def test_subtitle_reset_and_needs_review_switch_candidate(tmp_path):
    server = CloudHTTP()
    runtime, _, _, _ = runtime_at(tmp_path, server=server)
    runtime.subtitles = SubtitleService(
        runtime.store,
        runtime.settings,
        openlist_factory=cloud_factory(server),
        source=StubSubtitleSource(),
        workflow_lock=runtime.downloads.lock,
    )
    movie_dir = "/movies/Example (2024)"
    video_name = "Example (2024).mkv"
    video_path = f"{movie_dir}/{video_name}"
    server.lists["/movies"].append(object_row("Example (2024)", directory=True))
    server.lists[movie_dir] = [object_row(video_name, size=1000)]

    with cloud_factory(server)(runtime.settings.read(network=False)) as client:
        snap = client.inspect()

    task = {
        "id": "task-sub-1",
        "state": "completed",
        "work": normalize_work({"category": "movie", "title": "Example", "year": 2024}),
        "snapshot": runtime.settings.read(network=False),
        "connection_identity": snap["fingerprint"],
        "connection_snapshot": snap,
        "files": [{"kind": "video", "source": "/temp/t/Example.mkv", "target": video_path}],
        "created_at": NOW,
        "updated_at": NOW,
    }
    runtime.store.save("tasks", task["id"], task)

    listed = runtime.subtitles.search(task["id"], {"language": "zh-CN"})
    job_id = listed["items"][0]["id"]

    # Simulate an upload_unknown state with no remote stage or target present
    job = runtime.store.get("subtitle_jobs", job_id)
    job.update(
        state="upload_unknown",
        stage_dir="/temp/.piktidy-subtitles/job-stage",
        stage_path="/temp/.piktidy-subtitles/job-stage/cand-1.srt",
        selected_candidate_id="cand-1",
        extension=".srt",
        target=f"{movie_dir}/Example (2024).zh-CN.srt",
    )
    runtime.store.save("subtitle_jobs", job_id, job)

    pub = SubtitleService.public(job)
    assert pub["can_reset"] is True

    # Reset clears stuck upload_unknown back to ready so user can pick another candidate
    reset_job = runtime.subtitles.reset(task["id"], job_id)
    assert reset_job["state"] == "ready"
    assert reset_job["can_reset"] is False
    stored = runtime.store.get("subtitle_jobs", job_id)
    assert not stored.get("stage_path") and not stored.get("selected_candidate_id")

    # Simulate needs_review with stale selected_candidate_id + stage_path but no stage_fingerprint
    stored.update(
        state="needs_review",
        stage_dir="/temp/.piktidy-subtitles/stale",
        stage_path="/temp/.piktidy-subtitles/stale/cand-1.srt",
        stage_fingerprint=None,
        selected_candidate_id="cand-1",
    )
    runtime.store.save("subtitle_jobs", job_id, stored)

    # Switching to cand-2 should not fail with SUBTITLE_STAGED_DIFFERENT
    applied = runtime.subtitles.apply(task["id"], job_id, {"candidate_id": "cand-2"})
    assert applied["state"] in {"staging", "saved", "queued", "uploading", "publishing"}
    runtime.close()


# #2: reorder archived segments with partial subtitle_jobs does not clobber moved job
def test_reorder_with_partial_subtitle_jobs_preserves_moved_job(tmp_path):
    w = World(tmp_path)
    w.settings.vault = w.vault
    task = w.create(work={"category": "av", "code": "SSIS-001", "title": "SSIS-001", "actor": "Actor"})
    w.finish_download(task, names=("SSIS-001-cd1.mp4", "SSIS-001-cd2.mp4"))
    w.run()
    completed = w.downloads.get(task["id"])
    assert completed["state"] == "completed"
    videos = [f["target"] for f in completed["files"] if f["kind"] == "video"]
    assert len(videos) == 2

    subtitles = SubtitleService(w.store, w.settings, openlist_factory=w.cloud.factory, source=StubSubtitleSource())
    initial = subtitles.list(task["id"], language="zh-CN")
    first_job = next(item for item in initial["items"] if item["video_path"] == videos[0])
    second_job = next(item for item in initial["items"] if item["video_path"] == videos[1])
    # Remove first video's job so only video[1] has a job (reproducing partial jobs)
    w.store.delete("subtitle_jobs", first_job["id"])
    saved = w.store.get("subtitle_jobs", second_job["id"])
    saved["state"] = "saved"
    saved["target"] = videos[1].replace(".mp4", ".zh-CN.srt")
    w.store.save("subtitle_jobs", second_job["id"], saved)

    # Swap the two archived segments so video[1] moves to video[0]'s path!
    group = completed["archived_segment_groups"][0]
    w.downloads.reorder(task["id"], {"group_id": group["id"], "paths": [videos[1], videos[0]]})
    w.run()

    # Now list subtitles: _ensure() creates a job for the other video and MUST NOT overwrite the moved saved job!
    after = subtitles.list(task["id"], language="zh-CN")
    assert len(after["items"]) == 2
    saved_items = [item for item in after["items"] if item["state"] == "saved"]
    assert len(saved_items) == 1
    assert saved_items[0]["id"] == second_job["id"]
    assert saved_items[0]["video_path"] == videos[0]


# #3: OpenList poll error codes propagate Chinese messages into Downloads._poll
@pytest.mark.parametrize(
    ("raw_error", "expected_openlist_code"),
    [
        ("no space left on cloud", "cloud_space"),
        ("offline quota exceeded", "offline_quota"),
        ("dead torrent no seeders", "dead_torrent"),
        ("token unauthorized 401", "cloud_auth"),
        ("permission denied 403", "cloud_permission"),
    ],
)
def test_openlist_poll_error_codes_propagate_messages(tmp_path, raw_error, expected_openlist_code):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/api/task/offline_download/info"):
            return httpx.Response(200, json={"code": 200, "data": {"id": "r1", "state": 7, "error": raw_error}})
        return httpx.Response(200, json={"code": 200, "data": {}})

    with OpenList(
        {"openlist_url": "https://cloud.test", "token": "t", "roots": ROOTS},
        transport=httpx.MockTransport(handler),
    ) as client:
        obs = client.poll("r1")
    assert obs["state"] == "failed"
    assert obs["code"] == expected_openlist_code
    assert obs["message"] and isinstance(obs["message"], str)

    w = World(tmp_path)
    task = w.create()
    w.worker.tick()  # submit
    current = w.downloads.get(task["id"])
    w.cloud.tasks[current["remote_id"]].update(state="failed", code=obs["code"], message=obs["message"])
    w.worker.tick()  # poll
    failed = w.downloads.get(task["id"])
    assert failed["state"] == "failed"
    assert failed["error"]["code"] == expected_openlist_code
    assert failed["message"] == obs["message"]


# #4: infer_work avoids false AV on media/codec tokens and extracts real code after prefix badge
def test_infer_work_media_tokens_and_code_extraction():
    movie = infer_work("Interstellar.CD-1.1080p.DD-5.1.AC-3.HDR-10.mkv")
    assert movie["category"] == "movie"
    assert movie["code"] is None

    movie_part = infer_work("Lord of the Rings PART-2 2002 BluRay FHD-1080")
    assert movie_part["category"] == "movie"
    assert movie_part["code"] is None

    av = infer_work("[HD-1080] ABF-306 [FHD]")
    assert av["category"] == "av"
    assert av["code"] == "ABF-306"

    tv = infer_work("Example.Show.S02E05.Part-1.1080p.DD-5.1")
    assert tv["category"] == "tv"
    assert tv["season"] == 2 and tv["episode"] == 5


# #5: SubtitleCat manual cross-language query matches candidates and validates detail page
def test_subtitlecat_manual_query_cross_language():
    search_html = """
    <html><body><table class="sub-table">
      <h2 class="sec-title">1 subtitles found</h2>
      <tbody>
        <tr>
          <td><a href="/subs/99/dune-2021.html">Dune 2021 1080p BluRay</a></td>
          <td>100 downloads</td><td>12</td><td>0</td>
        </tr>
      </tbody>
    </table></body></html>
    """
    detail_html = """
    <html><head><title>Dune 2021 1080p BluRay</title></head><body>
      <h2 class="sec-title">All language subtitles for Dune 2021 1080p BluRay</h2>
      <a id="download_zh-CN" href="/subs/99/dune-2021-zh-CN.srt">Chinese (Simplified)</a>
    </body></html>
    """

    def handler(request: httpx.Request) -> httpx.Response:
        if "search=" in str(request.url):
            return httpx.Response(200, text=search_html, headers={"content-type": "text/html; charset=utf-8"})
        if request.url.path.endswith(".html"):
            return httpx.Response(200, text=detail_html, headers={"content-type": "text/html; charset=utf-8"})
        if request.url.path.endswith(".srt"):
            return httpx.Response(200, content=SRT_BYTES, headers={"content-type": "text/plain; charset=utf-8"})
        return httpx.Response(404)

    cat = SubtitleCat(transport=httpx.MockTransport(handler))
    work = {"category": "movie", "title": "沙丘", "year": 2021}
    candidates = cat.search(
        work=work,
        language="zh-CN",
        video_path="/pik/movies/沙丘 (2021)/沙丘 (2021).mkv",
        source_path="/pik/temp/t/沙丘.2021.mkv",
        query="Dune",
    )
    assert len(candidates) == 1
    assert candidates[0]["automatic_match"] is False
    assert candidates[0]["match"] == "自定义词匹配"
    content = cat.download(candidates[0], language="zh-CN")
    assert b"Hello world" in content


# #6: Proxy direct refresh, legacy secret cleanup, and UNAVAILABLE_PROXY bootstrap guard
def test_proxy_direct_refresh_and_legacy_cleanup(tmp_path):
    runtime, _, _, _ = runtime_at(tmp_path)
    factory, feed = CoreFactory(), Feed()
    runtime.proxy.core_factory, runtime.proxy.fetcher = factory, feed

    # Legacy direct secret gets deleted when turning proxy off
    runtime.store.save("secrets", "proxy", {"ciphertext": runtime.vault.encrypt(DIRECT)})
    runtime.proxy.configure({"mode": "off"})
    assert runtime.store.get("secrets", "proxy") is None

    # Configure subscription, then refresh directly
    runtime.proxy.configure({"mode": "subscription", "input": SUBSCRIPTION})
    assert len(feed.calls) == 1

    # Direct refresh while active forces endpoint=None even when core is running
    feed.content = (node("新加坡 03", "three.example") + "\n" + node("香港 01", "one.example")).encode()
    state = runtime.proxy.refresh(direct=True)
    assert state["status"] == "ready"
    assert feed.calls[-1] == (SUBSCRIPTION, None)

    # Disable proxy and verify direct refresh works on saved subscription without bootstrap=UNAVAILABLE_PROXY
    runtime.proxy.configure({"mode": "off"})
    assert runtime.proxy.public()["saved_mode"] == "subscription"
    restored = runtime.proxy.refresh(direct=True)
    assert restored["mode"] == "subscription"
    assert restored["status"] == "ready"
    assert feed.calls[-1] == (SUBSCRIPTION, None)
    assert all(inst.bootstrap != UNAVAILABLE_PROXY for inst in factory.instances)
    runtime.close()


# #7: Stalled detection accumulates across long gaps / progress=None and allows confirm_unknown skip
def test_stalled_detection_accumulates_and_allows_confirmed_skip(tmp_path):
    w = World(tmp_path)
    w.settings.config["stalled_minutes"] = 2
    task = w.create()
    w.worker.tick()  # submit at t=1000
    current = w.downloads.get(task["id"])
    w.cloud.tasks[current["remote_id"]].update(state="running", progress=10)

    # First poll establishes progress=10 at t=1035; next 4 polls (35s each = 140s >= 120s)
    # include a progress=None glitch and gaps >20s (which previously reset stagnant_seconds to 0).
    for step in range(5):
        w.clock.value += 35
        if step == 2:
            w.cloud.tasks[current["remote_id"]]["progress"] = None
        else:
            w.cloud.tasks[current["remote_id"]]["progress"] = 10
        w.worker.tick()

    stalled = w.downloads.get(task["id"])
    assert stalled["state"] == "failed"
    assert stalled["error"]["code"] == "DOWNLOAD_STALLED"

    # Unconfirmed skip is rejected because remote_state is still "running"
    with pytest.raises(AppError) as err:
        w.downloads.skip(task["id"])
    assert err.value.code == "SKIP_UNAVAILABLE"

    # Confirmed skip succeeds for DOWNLOAD_STALLED
    skipped = w.downloads.skip(task["id"], {"confirm_unknown": True})
    assert skipped["state"] == "skipped"


# #8: _public_update with failed + completed orders reports archived (not queued)
def test_update_state_failed_plus_completed_is_archived(tmp_path):
    runtime, _, _, releases = runtime_at(tmp_path)
    releases.feeds["Actor"] = {"title": "Actor", "releases": [actor_release("SSIS-101", "2026-12-01")], "timezone": "UTC"}
    sub = runtime.subscriptions.create({"kind": "actor", "provider": "r18dev", "source_id": "Actor", "start_date": "2026-01-01"})
    runtime.subscriptions.check(sub["id"])
    update = runtime.subscriptions.updates()["items"][0]

    runtime.store.save("tasks", "t-failed", {"id": "t-failed", "state": "failed"})
    runtime.store.save("tasks", "t-done", {"id": "t-done", "state": "completed"})
    runtime.store.save("tasks", "t-active", {"id": "t-active", "state": "downloading"})
    raw = runtime.store.get("updates", update["id"])
    raw["orders"] = [
        {"task_id": "t-failed", "state": "failed", "created_at": NOW},
        {"task_id": "t-done", "state": "completed", "created_at": NOW + 1},
    ]
    runtime.store.save("updates", update["id"], raw)
    assert runtime.subscriptions.updates()["items"][0]["state"] == "archived"

    raw["orders"].append({"task_id": "t-active", "state": "downloading", "created_at": NOW + 2})
    runtime.store.save("updates", update["id"], raw)
    assert runtime.subscriptions.updates()["items"][0]["state"] == "queued"
    runtime.close()


# #9: Paginated reconcile does not drop page-2 updates until continuation finishes
def test_paginated_reconcile_waits_for_final_batch(tmp_path):
    runtime, _, _, releases = runtime_at(tmp_path)
    runtime.settings.save({"metatube_url": "https://mt.example"})

    sub = runtime.subscriptions.create(
        {"kind": "actor", "provider": "metatube", "source_id": "Actor", "start_date": "2026-01-01"}
    )
    releases.feeds["Actor"] = {
        "title": "Actor",
        "releases": [
            actor_release("MT-001", "2026-12-01"),
            actor_release("MT-002", "2026-11-30"),
            actor_release("MT-003", "2026-11-29"),
        ],
        "timezone": "UTC",
    }
    runtime.subscriptions.check(sub["id"])
    assert len(runtime.subscriptions.updates()["items"]) == 3

    # Trigger reconcile_pending via patch
    runtime.subscriptions.patch(sub["id"], {"start_date": "2026-11-01"})

    # Batch 1 returns only MT-001 with continuation
    releases.feeds["Actor"] = {
        "title": "Actor",
        "releases": [actor_release("MT-001", "2026-12-01")],
        "timezone": "UTC",
        "continuation": {"page": 2},
    }
    runtime.subscriptions.check(sub["id"])
    codes_after_page1 = {item["work"]["code"] for item in runtime.subscriptions.updates()["items"]}
    assert codes_after_page1 == {"MT-001", "MT-002", "MT-003"}

    # Batch 2 returns MT-002 with no continuation -> reconcile removes only MT-003
    releases.feeds["Actor"] = {
        "title": "Actor",
        "releases": [actor_release("MT-002", "2026-11-30")],
        "timezone": "UTC",
        "continuation": None,
    }
    runtime.subscriptions.check(sub["id"])
    codes_after_page2 = {item["work"]["code"] for item in runtime.subscriptions.updates()["items"]}
    assert codes_after_page2 == {"MT-001", "MT-002"}
    runtime.close()


# #10: Format chars (Cf) and NFKC-expanding titles never fail normalize_work
def test_format_chars_and_nfkc_expansion_safe():
    zwsp_title = "Example\u200bTitle\ufeffName"
    assert strip_format_chars(zwsp_title) == "ExampleTitleName"
    expanding = "…" * 180
    assert len(_copy_text(expanding.encode("utf-8"), 180)) <= 180
    assert len(_name(expanding)) <= 180

    work = normalize_work({"category": "av", "code": "ABF-306", "title": _name(expanding + "\u200b"), "actor": _name("Actor\u200b")[:80]})
    assert len(work["title"]) <= 180
    assert "\u200b" not in work["actor"]

    fid = fanza_catalog_identity({"title": expanding + "\u200b", "number": "ABF-306", "actors": ["Actor\u200b"]})
    assert fid is not None
    mid = _movie_identity("FANZA", {"number": "ABF-306", "title": expanding + "\u200b", "actors": ["Actor\u200b"]})
    assert mid is not None


# #11: Cleanup allows not_started failed/skipped tasks and expired 404 remote tasks
def test_cleanup_allows_not_started_and_expired_remote_tasks(tmp_path):
    w = World(tmp_path)
    t1 = w.create()
    w.cloud.file(t1["task_dir"] + "/leftover.txt", 10)
    raw1 = w.store.get("tasks", t1["id"])
    raw1.update(state="failed", stage="prepare", remote_state="not_started", remote_id=None, active=False)
    w.store.save("tasks", t1["id"], raw1)
    preview1 = w.downloads.cleanup(t1["id"], {"action": "preview"})
    assert preview1["paths"]

    t2 = w.create(magnet="magnet:?xt=urn:btih:" + "b" * 40 + "&dn=Movie2")
    w.worker.tick()
    raw2 = w.store.get("tasks", t2["id"])
    w.cloud.file(raw2["task_dir"] + "/part.tmp", 10)
    w.cloud.tasks[raw2["remote_id"]] = {"state": "unknown", "code": "cloud_task_unknown", "progress": None}
    raw2.update(state="failed", remote_state="failed", active=False)
    w.store.save("tasks", t2["id"], raw2)
    preview2 = w.downloads.cleanup(t2["id"], {"action": "preview"})
    assert preview2["paths"]

    raw2.update(state="failed", remote_state="running", active=False)
    w.store.save("tasks", t2["id"], raw2)
    with pytest.raises(AppError) as err:
        w.downloads.cleanup(t2["id"], {"action": "preview"})
    assert err.value.code == "REMOTE_NOT_STOPPED"


# #12: Saving MetaTube URL or token clears blocked provider_health and reschedules checks
def test_saving_metatube_credentials_clears_blocked_health(tmp_path):
    runtime, _, _, _ = runtime_at(tmp_path)
    runtime.settings.save({"metatube_url": "https://mt.example"})
    sub = runtime.subscriptions.create({"kind": "actor", "provider": "metatube", "source_id": "Actor"})
    future = time.time() + 7200
    raw_sub = runtime.store.get("subscriptions", sub["id"])
    raw_sub["next_refresh_at"] = future
    runtime.store.save("subscriptions", sub["id"], raw_sub)
    runtime.store.save("provider_health", "metatube", {"provider": "metatube", "status": "blocked", "code": "metatube_auth", "message": "401"})

    runtime.settings.save({"metatube_token": "new-secret-token"})
    assert runtime.store.get("provider_health", "metatube") is None
    updated_sub = runtime.store.get("subscriptions", sub["id"])
    assert updated_sub["next_refresh_at"] < future
    runtime.close()


# #13: Merged update alias resolves on prepare & create without breaking idempotency
def test_merged_update_alias_resolves_and_keeps_idempotency(tmp_path):
    runtime, _, search, releases = runtime_at(tmp_path)
    releases.feeds["Actor"] = {"title": "Actor", "releases": [actor_release("SSIS-202", "2026-12-01")], "timezone": "UTC"}
    sub = runtime.subscriptions.create({"kind": "actor", "provider": "r18dev", "source_id": "Actor", "start_date": "2026-01-01"})
    runtime.subscriptions.check(sub["id"])
    canonical = runtime.subscriptions.updates()["items"][0]

    old_id = "old-merged-update"
    runtime.store.save("updates", old_id, {"id": old_id, "merged_into": canonical["id"], "work": {"category": "av", "code": "OLD", "title": "OLD", "tags": ["UC"]}})
    cand = search.add("cand-merged", "SSIS-202 [1080p][UC]", hash_digit="c")
    canonical_doc = runtime.store.get("updates", canonical["id"])
    canonical_doc["candidates"] = [cand]
    runtime.store.save("updates", canonical["id"], canonical_doc)
    runtime.settings.save({"version_tag_preferences": {"movie": [], "tv": [], "av": ["1080p"]}})

    with TestClient(create_app(runtime=runtime), base_url="http://127.0.0.1:8080") as client:
        csrf = client.get("/api/session").json()["csrf_token"]
        headers = {"X-CSRF-Token": csrf}

        prep = client.post("/api/downloads/prepare", json={"candidate_id": cand["id"], "update_id": old_id}, headers=headers)
        assert prep.status_code == 200
        prep_body = prep.json()
        assert prep_body["work"]["code"] == "SSIS-202"
        assert prep_body["work"]["tags"] == ["1080p"]

        create_headers = {**headers, "Idempotency-Key": "merged-idem-1"}
        r1 = client.post("/api/downloads", json={"candidate_id": cand["id"], "update_id": old_id}, headers=create_headers)
        assert r1.status_code == 200
        r2 = client.post("/api/downloads", json={"candidate_id": cand["id"], "update_id": old_id}, headers=create_headers)
        assert r2.status_code == 200
        assert r1.json()["id"] == r2.json()["id"]

        canonical_stored = runtime.store.get("updates", canonical["id"])
        assert any(o["task_id"] == r1.json()["id"] for o in canonical_stored.get("orders", []))
    runtime.close()


# #14: Task rebind recovers same account/mount after mount.modified drift, rejects different mount
def test_task_rebind_same_mount_succeeds_different_mount_rejected(tmp_path):
    server = RebindCloudHTTP()
    runtime, _, _, _ = runtime_at(tmp_path, server=server)
    movie_dir = "/movies/Rebind (2024)"
    video_name = "Rebind (2024).mkv"
    video_path = f"{movie_dir}/{video_name}"
    server.lists["/movies"].append(object_row("Rebind (2024)", directory=True))
    gcid_hash = "gcid:" + "a" * 40
    row = object_row(video_name, size=1000, content_hash=gcid_hash)
    server.lists[movie_dir] = [row]

    with cloud_factory(server)(runtime.settings.read(network=False)) as client:
        snap1 = client.inspect()

    task_id = "task-rebind-1"
    runtime.store.save(
        "tasks",
        task_id,
        {
            "id": task_id,
            "state": "completed",
            "work": normalize_work({"category": "movie", "title": "Rebind", "year": 2024}),
            "snapshot": runtime.settings.read(network=False),
            "connection_identity": snap1["fingerprint"],
            "connection_snapshot": snap1,
            "files": [
                {
                    "kind": "video",
                    "source": "/temp/t/Rebind.mkv",
                    "target": video_path,
                    "fingerprint": {
                        "path": video_path,
                        "is_dir": False,
                        "is_link": False,
                        "size": 1000,
                        "id": row["id"],
                        "created": row["created"],
                        "modified": row["modified"],
                        "content_hash": gcid_hash,
                    },
                }
            ],
            "created_at": NOW,
            "updated_at": NOW,
        },
    )
    runtime.store.save("library", "lib-rebind", {"id": "lib-rebind", "task_id": task_id, "connection_identity": snap1["fingerprint"], "path": video_path})

    # Mount modified timestamp changes (same account/mount) -> rebind succeeds
    server.mount_modified = "2026-12-05T12:00:00Z"

    with TestClient(create_app(runtime=runtime), base_url="http://127.0.0.1:8080") as http:
        csrf = http.get("/api/session").json()["csrf_token"]
        headers = {"X-CSRF-Token": csrf}

        res = http.post(f"/api/tasks/{task_id}/rebind", headers=headers)
        assert res.status_code == 200
        new_snap = runtime.store.get("tasks", task_id)["connection_snapshot"]
        assert new_snap["fingerprint"] != snap1["fingerprint"]
        libs = runtime.store.all("library")
        assert len(libs) == 1 and libs[0]["connection_identity"] == new_snap["fingerprint"]

        # Changing mount_id must be rejected by rebind
        server.mount_id = 999
        bad = http.post(f"/api/tasks/{task_id}/rebind", headers=headers)
        assert bad.status_code == 409
        assert bad.json()["code"] == "CONNECTION_MISMATCH"
    runtime.close()


# #15, #18, #23: Search cached magnet after disable, cache pruning, Sukebei category, and spacing queue
def test_search_resolve_disabled_source_prune_category_and_spacing(tmp_path):
    runtime, _, _, _ = runtime_at(tmp_path)
    runtime.settings.save({"providers": ["sukebei"]})
    seen_urls = []
    nyaa_html = """
    <html><body><table class="torrent-list"><tbody>
      <tr>
        <td>Cat</td>
        <td><a href="/view/12345">ABF-306 1080p</a></td>
        <td><a href="magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa&dn=ABF-306">M</a></td>
        <td>1.2 GiB</td>
        <td data-timestamp="1700000000">2023</td>
        <td>10</td><td>1</td><td>50</td>
      </tr>
    </tbody></table></body></html>
    """

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        return httpx.Response(200, text=nyaa_html, headers={"content-type": "text/html; charset=utf-8"})

    engine = SearchService(runtime.store, runtime.settings, transport=httpx.MockTransport(handler))
    try:
        # #18: Sukebei category="av" passes c=2_2
        res = engine.search("ABF-306", category="av")
        assert any("c=2_2" in url for url in seen_urls)
        cand_id = res["items"][0]["id"]

        # #15: Disable sukebei -> cached encrypted_magnet still resolves!
        runtime.settings.save({"providers": ["nyaa"]})
        resolved = engine.resolve(cand_id)
        assert resolved["infohash"] == "a" * 40

        # #15: Expired cursors are pruned
        runtime.store.save("search_cursors", "expired-cur", {"id": "expired-cur", "expires_at": time.time() - 60})
        engine.last_prune = 0.0
        engine._prune_cache()
        assert runtime.store.get("search_cursors", "expired-cur") is None

        # #23: Spacing queue does not falsely throw rate_limited; real cooldown_until does!
        import piktidy_v2.integrations.search as search_mod

        slept = []
        old_sleep = search_mod.time.sleep
        try:
            search_mod.time.sleep = lambda s: slept.append(s)
            engine.next_request["nyaa"] = time.monotonic() + 1.0
            result = engine._run_source("nyaa", None, lambda _http, _source: "ok")
            assert result == "ok"
            assert slept and slept[0] > 0

            engine.cooldown_until["nyaa"] = time.monotonic() + 30.0
            with pytest.raises(Exception) as exc:
                engine._run_source("nyaa", None, lambda _http, _source: "ok")
            assert getattr(exc.value, "code", "") == "rate_limited"
        finally:
            search_mod.time.sleep = old_sleep
    finally:
        engine.close()
        runtime.close()


# #17: actor_layer=True with missing actor blocks both prepare and create consistently
def test_actor_layer_missing_actor_blocks_prepare_and_create(tmp_path):
    w = World(tmp_path)
    w.settings.config["actor_layer"] = True
    payload = {"magnet": "magnet:?xt=urn:btih:" + "d" * 40 + "&dn=ABF-999"}

    prep = w.downloads.prepare(payload)
    assert prep["can_download"] is False
    assert prep["error_code"] == "ACTOR_REQUIRED"
    assert prep["work"]["actor_layer"] is True

    with pytest.raises(AppError) as err:
        w.downloads.create(payload, "actor-req-1")
    assert err.value.code == "ACTOR_REQUIRED"
    assert err.value.status == 409
    assert err.value.details["work"]["actor_layer"] is True
    assert err.value.details["can_download"] is False


# #20: check_all runs distinct providers concurrently and preserves subscription order
def test_check_all_concurrent_across_distinct_providers(tmp_path):
    barrier = threading.Barrier(2, timeout=2.0)

    class BarrierReleases(ReleasesStub):
        def fetch(self, subscription):
            barrier.wait()
            return super().fetch(subscription)

    runtime, _, _, _ = runtime_at(tmp_path, releases=BarrierReleases())
    runtime.subscriptions.create({"kind": "actor", "provider": "r18dev", "source_id": "ActorA"})
    runtime.subscriptions.create({"kind": "series", "provider": "tvmaze", "source_id": "12"})
    expected_order = [item["id"] for item in runtime.store.all("subscriptions")]

    summary = runtime.subscriptions.check_all()
    assert summary["checked"] == 2
    assert [item["subscription_id"] for item in summary["items"]] == expected_order
    runtime.close()


# --- Updates / Subscriptions deep audit regressions (#1-#8) ---


# Updates #1: MetaTube partial sub-provider failure / timeout must NOT trigger reconcile_all
def test_partial_metatube_feed_skips_reconcile_all_and_preserves_other_subproviders(tmp_path):
    from piktidy_v2.integrations.releases import ReleaseService

    runtime, _, _, releases = runtime_at(tmp_path)
    runtime.settings.save({"metatube_url": "https://mt.example"})
    sub = runtime.subscriptions.create({
        "kind": "actor",
        "provider": "metatube",
        "source_id": "ActorA",
        "metatube_providers": ["FANZA", "AVBASE"],
        "start_date": "2026-01-01",
    })
    releases.feeds["ActorA"] = {
        "title": "ActorA",
        "releases": [actor_release("FZ-001", "2026-12-01"), actor_release("AVB-001", "2026-12-01")],
        "timezone": "UTC",
    }
    runtime.subscriptions.check(sub["id"])
    assert {item["work"]["code"] for item in runtime.subscriptions.updates()["items"]} == {"FZ-001", "AVB-001"}

    # Edit filters to trigger reconcile_pending, then simulate a partial MetaTube fetch (FANZA failed)
    runtime.subscriptions.patch(sub["id"], {"start_date": "2026-06-01"})
    releases.feeds["ActorA"] = {
        "title": "ActorA",
        "releases": [actor_release("AVB-001", "2026-12-01")],
        "timezone": "UTC",
        "partial": True,
        "message": "以下 MetaTube 子源本次未返回：FANZA",
    }
    runtime.subscriptions.check(sub["id"])
    assert {item["work"]["code"] for item in runtime.subscriptions.updates()["items"]} == {"FZ-001", "AVB-001"}
    assert runtime.store.get("subscriptions", sub["id"])["reconcile_pending"] is True

    # Verify real ReleaseService._metatube sets partial=True when one sub-provider fails
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("provider") == "FANZA":
            return httpx.Response(500, json={"error": {"message": "not-available-in-your-region"}})
        return httpx.Response(200, json={"data": [
            {"provider": "AVBASE", "id": "s:AVB-001", "number": "AVB-001", "title": "AVB Film",
             "actors": ["ActorA"], "release_date": "2026-12-01"},
        ]})

    svc = ReleaseService(runtime.settings, tmp_path / "r18", transport=httpx.MockTransport(handler))
    try:
        feed = svc.fetch({"provider": "metatube", "source_id": "ActorA", "metatube_providers": ["FANZA", "AVBASE"]})
        assert feed["partial"] is True
        assert "FANZA" in (feed["message"] or "")
    finally:
        svc.close()
        runtime.close()


# Updates #2: Changing custom query replaces stale junk, and failed order does not pin disabled provider
def test_custom_query_change_replaces_stale_junk_and_failed_order_not_pinned(tmp_path):
    runtime, _, search, releases = runtime_at(tmp_path)
    releases.feeds["Actor"] = {"title": "Actor", "releases": [actor_release("ABF-306", "2026-12-01")], "timezone": "UTC"}
    sub = runtime.subscriptions.create({"kind": "actor", "provider": "r18dev", "source_id": "Actor"})
    runtime.subscriptions.check(sub["id"])
    update = runtime.subscriptions.updates()["items"][0]

    # Typo'd custom query brings back unrelated junk with needs_review=True
    junk = search.add("junk-1", "Completely Unrelated File", hash_digit="9", provider_id="sukebei")
    search.results = [junk]
    after_typo = runtime.subscriptions.search_update(update["id"], {"query": "wrong keyword"})
    assert [c["id"] for c in after_typo["candidates"]] == ["junk-1"]

    # Fixing custom query (or resetting to default) replaces the stale junk cleanly!
    good = search.add("good-1", "ABF-306 [1080p]", hash_digit="a", provider_id="sukebei")
    search.results = [good]
    after_fix = runtime.subscriptions.search_update(update["id"], {"query": ""})
    assert [c["id"] for c in after_fix["candidates"]] == ["good-1"]

    # Attach a FAILED task on good-1, disable sukebei, switch to bt4g -> failed order must NOT pin sukebei candidate
    runtime.store.save("tasks", "t-fail", {"id": "t-fail", "state": "failed", "infohash": good["infohash"]})
    raw = runtime.store.get("updates", update["id"])
    raw["orders"] = [{"task_id": "t-fail", "candidate_id": "good-1"}]
    raw["selected_candidate_id"] = "good-1"
    runtime.store.save("updates", update["id"], raw)

    runtime.settings.save({"providers": ["bt4g"]})
    bt4g = search.add("bt4g-1", "ABF-306 [1080p]", hash_digit="b", provider_id="bt4g", sources=["bt4g"], seeders=None)
    search.results = [bt4g]
    after_switch = runtime.subscriptions.search_update(update["id"])
    assert [c["id"] for c in after_switch["candidates"]] == ["bt4g-1"]
    runtime.close()


# Updates #3: Editing custom search_query while update is actively searching raises 409 instead of silent 200
def test_custom_query_edit_while_searching_returns_409(tmp_path):
    runtime, _, _, releases = runtime_at(tmp_path)
    releases.feeds["Actor"] = {"title": "Actor", "releases": [actor_release("ABF-306", "2026-12-01")], "timezone": "UTC"}
    sub = runtime.subscriptions.create({"kind": "actor", "provider": "r18dev", "source_id": "Actor"})
    runtime.subscriptions.check(sub["id"])
    update = runtime.subscriptions.updates()["items"][0]

    runtime.subscriptions.searching.add(update["id"])
    try:
        with pytest.raises(AppError) as err:
            runtime.subscriptions.search_update(update["id"], {"query": "ABF-306 1080p"})
        assert err.value.code == "UPDATE_SEARCHING"
        assert err.value.status == 409
    finally:
        runtime.subscriptions.searching.discard(update["id"])
        runtime.close()


# Updates #4: MetaTube actor match ignores whitespace and warns when all rows fail cast match
def test_metatube_actor_space_insensitive_and_mismatch_notice(tmp_path):
    from piktidy_v2.integrations.releases import ReleaseService

    runtime, _, _, _ = runtime_at(tmp_path)
    runtime.settings.save({"metatube_url": "https://mt.example"})

    def handler(request: httpx.Request) -> httpx.Response:
        q = request.url.params.get("q")
        if q == "三上 悠亜":
            return httpx.Response(200, json={"data": [
                {"provider": "AVBASE", "id": "s:SSIS-001", "number": "SSIS-001", "title": "Film",
                 "actors": ["三上悠亜"], "release_date": "2026-12-01"},
            ]})
        return httpx.Response(200, json={"data": [
            {"provider": "AVBASE", "id": "s:SSIS-002", "number": "SSIS-002", "title": "Film 2",
             "actors": ["三上悠亜"], "release_date": "2026-12-01"},
        ]})

    svc = ReleaseService(runtime.settings, tmp_path / "r18", transport=httpx.MockTransport(handler))
    try:
        matched = svc.fetch({"provider": "metatube", "source_id": "三上 悠亜", "metatube_providers": ["AVBASE"]})
        assert [r["work"]["code"] for r in matched["releases"]] == ["SSIS-001"]

        unmatched = svc.fetch({"provider": "metatube", "source_id": "三上悠亚", "metatube_providers": ["AVBASE"]})
        assert unmatched["releases"] == []
        assert "主演姓名" in (unmatched["message"] or "")
    finally:
        svc.close()
        runtime.close()


# Updates #5: TV series reconnects archived orders and owned marks across TVmaze <-> Bangumi with year guard
def test_series_cross_provider_reconnects_orders_and_owned_with_year_guard(tmp_path):
    runtime, _, _, releases = runtime_at(tmp_path)
    tv_sub = runtime.subscriptions.create({
        "kind": "series", "provider": "tvmaze", "source_id": "12", "start_season": 1, "start_episode": 1,
    })
    ep1_work = normalize_work({
        "category": "tv", "title": "Frieren", "year": 2023,
        "metadata_id": "tvmaze:12", "season": 1, "episode": 1, "source_episode_id": "tvmaze:101",
    })
    ep2_work = normalize_work({
        "category": "tv", "title": "Frieren", "year": 2023,
        "metadata_id": "tvmaze:12", "season": 1, "episode": 2, "source_episode_id": "tvmaze:102",
    })
    releases.feeds["12"] = {
        "title": "Frieren", "timezone": "UTC",
        "releases": [
            {"id": "101", "title": "Frieren S01E01", "release_date": "2026-12-01", "work": ep1_work, "flags": [], "special": False},
            {"id": "102", "title": "Frieren S01E02", "release_date": "2026-12-01", "work": ep2_work, "flags": [], "special": False},
        ],
    }
    runtime.subscriptions.check(tv_sub["id"])
    by_ep = {row["work"]["episode"]: row for row in runtime.subscriptions.updates()["items"]}
    runtime.store.save("tasks", "tv-ep1-done", {"id": "tv-ep1-done", "state": "completed", "work": ep1_work, "infohash": "1" * 40})
    runtime.subscriptions.ignore(by_ep[2]["id"], ignored=False, state="owned")
    runtime.subscriptions.delete(tv_sub["id"])

    # Re-subscribe via Bangumi with Chinese main title + English alias "Frieren" (same year 2023)
    bgm_sub = runtime.subscriptions.create({
        "kind": "series", "provider": "bangumi", "source_id": "400",
        "search_aliases": ["Frieren"], "start_season": 1, "start_episode": 1,
    })
    bgm_ep1 = normalize_work({
        "category": "tv", "title": "葬送的芙莉莲", "year": 2023,
        "metadata_id": "bangumi:400", "season": 1, "episode": 1, "source_episode_id": "bangumi:4001",
    })
    bgm_ep2 = normalize_work({
        "category": "tv", "title": "葬送的芙莉莲", "year": 2023,
        "metadata_id": "bangumi:400", "season": 1, "episode": 2, "source_episode_id": "bangumi:4002",
    })
    releases.feeds["400"] = {
        "title": "葬送的芙莉莲", "timezone": "UTC",
        "releases": [
            {"id": "4001", "title": "葬送的芙莉莲 S01E01", "release_date": "2026-12-01", "work": bgm_ep1, "flags": [], "special": False},
            {"id": "4002", "title": "葬送的芙莉莲 S01E02", "release_date": "2026-12-01", "work": bgm_ep2, "flags": [], "special": False},
        ],
    }
    runtime.subscriptions.check(bgm_sub["id"])
    restored = {row["work"]["episode"]: row for row in runtime.subscriptions.updates()["items"]}
    assert restored[1]["state"] == "archived" and restored[1]["orders"][0]["task_id"] == "tv-ep1-done"
    assert restored[2]["state"] == "owned"

    # Different-year remake with same title must NOT falsely match 2023 history
    remake_sub = runtime.subscriptions.create({
        "kind": "series", "provider": "tvmaze", "source_id": "99", "start_season": 1, "start_episode": 1,
    })
    remake_ep1 = normalize_work({
        "category": "tv", "title": "Frieren", "year": 2005,
        "metadata_id": "tvmaze:99", "season": 1, "episode": 1, "source_episode_id": "tvmaze:9901",
    })
    releases.feeds["99"] = {
        "title": "Frieren", "timezone": "UTC",
        "releases": [
            {"id": "9901", "title": "Frieren S01E01", "release_date": "2026-12-01", "work": remake_ep1, "flags": [], "special": False},
        ],
    }
    runtime.subscriptions.check(remake_sub["id"])
    remake_items = runtime.subscriptions.updates(subscription_id=remake_sub["id"])["items"]
    assert remake_items[0]["state"] == "waiting_candidates" and remake_items[0]["orders"] == []
    runtime.close()


# Updates #7: Detaching a shared update from a live subscription marks detached=True, removed=False
def test_detached_shared_origin_marks_detached_not_removed(tmp_path):
    runtime, _, _, releases = runtime_at(tmp_path)
    s1 = runtime.subscriptions.create({"kind": "actor", "provider": "r18dev", "source_id": "Actor1", "start_date": "2026-01-01"})
    s2 = runtime.subscriptions.create({"kind": "actor", "provider": "metatube", "source_id": "Actor2", "start_date": "2026-01-01"})
    shared = actor_release("SHARED-77", "2026-05-01")
    releases.feeds["Actor1"] = {"title": "Actor1", "releases": [shared], "timezone": "UTC"}
    releases.feeds["Actor2"] = {"title": "Actor2", "releases": [shared], "timezone": "UTC"}
    runtime.subscriptions.check(s1["id"])
    runtime.subscriptions.check(s2["id"])

    # Move s1 start_date past SHARED-77 without deleting s1
    runtime.subscriptions.patch(s1["id"], {"start_date": "2026-10-01"})
    runtime.subscriptions.check(s1["id"])
    item = runtime.subscriptions.updates()["items"][0]
    origins = {src["subscription_id"]: src for src in item["source_subscriptions"]}
    assert origins[s1["id"]]["removed"] is False and origins[s1["id"]].get("detached") is True
    assert origins[s2["id"]]["removed"] is False and not origins[s2["id"]].get("detached")
    runtime.close()


# Updates #8: MetaTube detail pagination skips already-checked items even when queue grows between rounds
def test_metatube_detail_pagination_resists_queue_growth(tmp_path):
    from piktidy_v2.integrations.releases import ReleaseService

    runtime, _, _, _ = runtime_at(tmp_path)
    runtime.settings.save({"metatube_url": "https://mt.example"})
    detail_calls = []
    round_num = [1]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/movies/search":
            count = 8 if round_num[0] == 1 else 9
            return httpx.Response(200, json={"data": [
                {"provider": "MGS", "id": f"MGS-{i:03d}", "number": f"MGS-{i:03d}", "title": f"Film {i}"}
                for i in range(1, count + 1)
            ]})
        if request.url.path.startswith("/v1/movies/MGS/"):
            mid = request.url.path.rsplit("/", 1)[-1]
            detail_calls.append(mid)
            return httpx.Response(200, json={"data": {
                "provider": "MGS", "id": mid, "number": mid, "title": f"Full {mid}",
                "actors": ["ActorA"], "release_date": "2026-12-01",
            }})
        return httpx.Response(404)

    svc = ReleaseService(runtime.settings, tmp_path / "r18", transport=httpx.MockTransport(handler))
    try:
        sub = {"provider": "metatube", "source_id": "ActorA", "metatube_providers": ["MGS"]}
        feed1 = svc.fetch(sub)
        assert len(feed1["releases"]) == 6
        assert feed1["continuation"] is not None
        assert len(feed1["detail_checked"]) == 6

        # Round 2 adds a 9th film (changing queue digest); already-checked 6 must NOT be re-fetched!
        round_num[0] = 2
        sub["continuation"] = feed1["continuation"]
        sub["detail_checked"] = feed1["detail_checked"]
        feed2 = svc.fetch(sub)
        assert len(feed2["releases"]) == 3
        assert feed2["continuation"] is None
        assert len(detail_calls) == 9 and len(set(detail_calls)) == 9
    finally:
        svc.close()
        runtime.close()


def test_update_search_names_failed_providers_and_resolve_prefixes_source(tmp_path):
    """Magnet search errors in updates and detail resolution must always name the failing provider."""
    runtime, server, search, releases = runtime_at(tmp_path)
    try:
        runtime.settings.save({"providers": ["sukebei", "bt4g"]})
        rule = runtime.subscriptions.create({
            "kind": "actor", "provider": "r18dev", "source_id": "ProviderActor", "start_date": "2026-11-01",
        })
        releases.feeds["ProviderActor"] = {
            "title": "ProviderActor", "timezone": "UTC",
            "releases": [actor_release("IPOK-044", "2026-11-28")],
        }
        runtime.subscriptions.check(rule["id"])
        update_id = runtime.subscriptions.updates()["items"][0]["id"]

        # Both providers fail: search_message must identify Sukebei and BT4G individually, and persist search_providers.
        def both_fail(query, category=None, sort="relevance", limit=30):
            return {
                "items": [],
                "providers": [
                    {"id": "sukebei", "name": "Sukebei", "status": "rate_limited", "message": "来源暂时限流，请稍后再试。", "retry_after": 60},
                    {"id": "bt4g", "name": "BT4G", "status": "unavailable", "message": "来源暂时不可用（HTTP 503）。"},
                ],
                "next_cursor": None,
            }

        search.search = both_fail
        failed = runtime.subscriptions.search_update(update_id)
        assert failed["search_code"] == "PROVIDERS_FAILED"
        assert "Sukebei：来源暂时限流，请稍后再试。" in failed["search_message"]
        assert "BT4G：来源暂时不可用（HTTP 503）。" in failed["search_message"]
        assert [(p["id"], p["status"]) for p in failed["search_providers"]] == [
            ("sukebei", "rate_limited"),
            ("bt4g", "unavailable"),
        ]

        # Partial failure (BT4G finds a candidate while Sukebei is rate-limited): warning still names Sukebei.
        item = search.add("cand-bt4g", "IPOK-044 [1080p]", "8", provider_id="bt4g", sources=["bt4g"])
        def partial_fail(query, category=None, sort="relevance", limit=30):
            return {
                "items": [item],
                "providers": [
                    {"id": "sukebei", "name": "Sukebei", "status": "rate_limited", "message": "来源暂时限流，请稍后再试。", "retry_after": 60},
                    {"id": "bt4g", "name": "BT4G", "status": "ok"},
                ],
                "next_cursor": None,
            }

        search.search = partial_fail
        partial = runtime.subscriptions.search_update(update_id)
        assert partial["state"] == "ready"
        assert "部分来源暂未返回：Sukebei：来源暂时限流，请稍后再试。" == partial["search_message"]
        assert [(p["id"], p["status"]) for p in partial["search_providers"]] == [
            ("sukebei", "rate_limited"),
            ("bt4g", "ok"),
        ]

        # SearchService.resolve() detail fetch error also includes provider name.
        from piktidy_v2.integrations.transport import IntegrationError
        def rate_limit_transport(request: httpx.Request) -> httpx.Response:
            return httpx.Response(429, headers={"Retry-After": "30"})

        real_search = SearchService(runtime.store, runtime.settings, transport=httpx.MockTransport(rate_limit_transport))
        try:
            runtime.store.save("candidates", "cand-detail-429", {
                "id": "cand-detail-429",
                "provider_id": "sukebei",
                "source_item_id": "123456",
                "title": "IPOK-044",
                "magnet_state": "detail",
            })
            with pytest.raises(IntegrationError) as exc:
                real_search.resolve("cand-detail-429")
            assert exc.value.code == "rate_limited"
            assert exc.value.message.startswith("Sukebei：")
        finally:
            real_search.close()
    finally:
        runtime.close()


def test_prepare_uses_cached_listing_and_distinct_versions_coexist_without_blocking(tmp_path):
    """Pre-check avoids redundant forced root refreshes, allows distinct tagged versions directly, and still blocks collisions."""
    runtime, server, search, _ = runtime_at(tmp_path)
    try:
        runtime.settings.save({
            "quick_order_enabled": True,
            "version_tag_preferences": {"movie": [], "tv": [], "av": ["UC"]},
        })

        # 1) Brand-new work: prepare only lists /av once with refresh=False; never touches /temp, /movies, /tv.
        cand_new = search.add("cand-new", "NEW-001 [UC]", "1")
        server.list_calls.clear()
        prep_new = runtime.downloads.prepare({"candidate_id": cand_new["id"]})
        assert prep_new["can_download"] is True and prep_new["duplicate_requires_confirm"] is False
        assert server.list_calls == [{"path": ROOTS["av"], "refresh": False}]

        # 2) Existing folder with [1080p] + new [UC]: lists /av once + /av/DEMO-586 once (refresh=False), allows quick order!
        server.lists[ROOTS["av"]] = [object_row("DEMO-586", directory=True)]
        server.lists[ROOTS["av"] + "/DEMO-586"] = [
            object_row("DEMO-586 - [1080p].mp4", size=200 * 1024**2, identity="old-1080p", content_hash="gcid:" + "a" * 40),
        ]
        cand_uc = search.add("cand-uc", "DEMO-586 [UC]", "2")
        server.list_calls.clear()
        prep_uc = runtime.downloads.prepare({"candidate_id": cand_uc["id"]})
        assert prep_uc["duplicates"] == [{
            "kind": "work",
            "path": ROOTS["av"] + "/DEMO-586/DEMO-586 - [1080p].mp4",
            "message": "已有同作品文件",
        }]
        assert prep_uc["duplicate_requires_confirm"] is False
        assert prep_uc["target"]["file_path"] == ROOTS["av"] + "/DEMO-586/DEMO-586 - [UC].mkv"
        assert server.list_calls == [
            {"path": ROOTS["av"], "refresh": False},
            {"path": ROOTS["av"] + "/DEMO-586", "refresh": False},
        ]

        # Quick download passes directly without needing allow_duplicate!
        created = runtime.downloads.create({"candidate_id": cand_uc["id"], "quick": True}, "req-distinct-uc")
        assert created["state"] == "queued"
        assert created["target"]["file_path"] == ROOTS["av"] + "/DEMO-586/DEMO-586 - [UC].mkv"

        # Archiving phase MUST still use refresh=True for live cloud verification.
        server.list_calls.clear()
        task_dir = runtime.store.get("tasks", created["id"])["task_dir"]
        server.lists[ROOTS["temp"]] = [object_row(created["id"], directory=True)]
        server.lists[task_dir] = [
            object_row("demo-586-uc.mp4", size=300 * 1024**2, identity="new-uc", content_hash="gcid:" + "b" * 40),
        ]
        with runtime.downloads._client(runtime.store.get("tasks", created["id"])) as client:
            plan = runtime.downloads.organizer.plan(runtime.store.get("tasks", created["id"]), client)
        assert plan["state"] == "ready"
        assert plan["moves"][0]["target"] == ROOTS["av"] + "/DEMO-586/DEMO-586 - [UC].mp4"
        assert any(call["refresh"] is True for call in server.list_calls)

        # 3) Same [1080p] version collides -> duplicate_requires_confirm=True and quick download is blocked!
        runtime.settings.save({"version_tag_preferences": {"movie": [], "tv": [], "av": ["1080p"]}})
        cand_same = search.add("cand-same", "DEMO-586 [1080p]", "3")
        prep_same = runtime.downloads.prepare({"candidate_id": cand_same["id"]})
        assert prep_same["duplicates"][0]["kind"] == "version"
        assert prep_same["duplicate_requires_confirm"] is True
        with pytest.raises(AppError) as blocked_same:
            runtime.downloads.create({"candidate_id": cand_same["id"], "quick": True}, "req-same-1080p")
        assert blocked_same.value.code == "DUPLICATE_FOUND"
        assert "同名版本" in blocked_same.value.message

        # 4) Existing flat file in /av root: distinct [UC] passes, same [1080p] is caught as version collision!
        server.lists[ROOTS["av"]] = [
            object_row("FLAT-100 - [1080p].mp4", size=200 * 1024**2, identity="flat-1080p", content_hash="gcid:" + "c" * 40),
        ]
        runtime.settings.save({"version_tag_preferences": {"movie": [], "tv": [], "av": ["UC"]}})
        cand_flat_uc = search.add("cand-flat-uc", "FLAT-100 [UC]", "4")
        prep_flat_uc = runtime.downloads.prepare({"candidate_id": cand_flat_uc["id"]})
        assert prep_flat_uc["duplicates"][0]["kind"] == "work"
        assert prep_flat_uc["duplicate_requires_confirm"] is False
        created_flat = runtime.downloads.create({"candidate_id": cand_flat_uc["id"], "quick": True}, "req-flat-uc")
        assert created_flat["state"] == "queued"

        runtime.settings.save({"version_tag_preferences": {"movie": [], "tv": [], "av": ["1080p"]}})
        cand_flat_same = search.add("cand-flat-same", "FLAT-100 [1080p]", "5")
        prep_flat_same = runtime.downloads.prepare({"candidate_id": cand_flat_same["id"]})
        assert prep_flat_same["duplicates"][0]["kind"] == "version"
        assert prep_flat_same["duplicate_requires_confirm"] is True
        with pytest.raises(AppError) as blocked_flat:
            runtime.downloads.create({"candidate_id": cand_flat_same["id"], "quick": True}, "req-flat-same")
        assert blocked_flat.value.code == "DUPLICATE_FOUND"
    finally:
        runtime.close()


def test_metatube_json_403_is_subprovider_block_not_token_error(tmp_path):
    """MetaTube upstream JSON 403 should only skip that sub-provider; 401 still fails auth."""
    from piktidy_v2.integrations.releases import ReleaseService
    from piktidy_v2.integrations.transport import IntegrationError
    runtime, _, _, _ = runtime_at(tmp_path)
    try:
        runtime.settings.save({"metatube_url": "http://127.0.0.1:16666", "metatube_token": "tok"})

        def handler(request: httpx.Request) -> httpx.Response:
            provider = request.url.params.get("provider")
            if provider == "MGS":
                return httpx.Response(403, json={"error": {"code": 403, "message": "Forbidden"}})
            if provider == "AVBASE":
                return httpx.Response(200, json={"data": [{
                    "provider": "AVBASE", "id": "DEMO-101", "number": "DEMO-101",
                    "title": "Healthy Film", "actors": ["ActorA"], "release_date": "2026-12-01",
                }]})
            return httpx.Response(401, json={"error": {"code": 401, "message": "Unauthorized"}})

        svc = ReleaseService(runtime.settings, tmp_path / "r18", transport=httpx.MockTransport(handler))
        try:
            feed = svc.fetch({"provider": "metatube", "source_id": "ActorA", "metatube_providers": ["MGS", "AVBASE"]})
            assert [row["work"]["code"] for row in feed["releases"]] == ["DEMO-101"]
            assert "MGS" in (feed["message"] or "") and "403" in (feed["message"] or "")

            with pytest.raises(IntegrationError) as auth_err:
                svc.fetch({"provider": "metatube", "source_id": "ActorA", "metatube_providers": ["FANZA"]})
            assert auth_err.value.code == "metatube_access"
        finally:
            svc.close()
    finally:
        runtime.close()


def test_btsow_auto_discovers_new_domain_from_tellme_on_redirect(tmp_path):
    """When BTSOW rotates domains and redirects, discover the new https://btsow.<tld> from tellme.pw/btsow."""
    runtime, _, _, _ = runtime_at(tmp_path)
    try:
        runtime.settings.save({"providers": ["btsow"]})

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "btsow.lat":
                return httpx.Response(302, headers={"location": "https://tellme.pw/btsow"})
            if request.url.host == "tellme.pw" and request.url.path == "/btsow":
                return httpx.Response(
                    200,
                    text='<html><body><a href="https://evil.example/">bad</a><a href="https://btsow.new">new</a><a href="https://btsow.com">old</a></body></html>',
                )
            if request.url.host == "btsow.new" and request.method == "GET":
                return httpx.Response(200, text='<html><head><meta name="csrf-token" content="tok-new"></head></html>')
            if request.url.host == "btsow.new" and request.method == "POST":
                assert request.headers["x-csrf-token"] == "tok-new"
                return httpx.Response(200, json={"code": 200, "data": [
                    {"hash": "a" * 40, "name": "DEMO-777 [1080p]", "size": 2_000_000_000, "lastUpdateTime": 1727837557},
                ]})
            return httpx.Response(404)

        svc = SearchService(runtime.store, runtime.settings, transport=httpx.MockTransport(handler))
        try:
            res = svc.search("DEMO-777")
            assert res["providers"] == [{"id": "btsow", "name": "BTSOW", "status": "ok"}]
            assert len(res["items"]) == 1 and res["items"][0]["infohash"] == "a" * 40
            assert svc.btsow_host == "btsow.new"
        finally:
            svc.close()
    finally:
        runtime.close()
