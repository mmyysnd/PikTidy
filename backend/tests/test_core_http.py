"""Run the entire core workflow through the real OpenList HTTP adapter."""
import httpx

from piktidy_v2.downloads import Downloads
from piktidy_v2.integrations.openlist import OpenList
from piktidy_v2.settings import Settings
from piktidy_v2.store import Store, Vault
from piktidy_v2.subtitles import SubtitleService
from piktidy_v2.worker import Worker

from test_integrations import CloudHTTP, ROOTS, base64_srt, object_row


class NoSearch:
    def resolve(self, _):
        raise AssertionError("manual magnets do not contact search sources")


def setup(tmp_path):
    store, vault, cloud = Store(tmp_path / "app.sqlite3"), Vault(tmp_path / "key"), CloudHTTP()
    transport = httpx.MockTransport(cloud)
    factory = lambda config, **kwargs: OpenList(config, transport=transport, **kwargs)
    settings = Settings(store, vault, factory)
    settings.save({"openlist_url": "https://cloud.test/prefix", "token": "fixture-token", "roots": ROOTS,
                   "thresholds_mib": {"movie": 1, "tv": 1, "av": 1}})
    downloads = Downloads(store, vault, settings, NoSearch(), factory)
    worker = Worker(downloads)
    return cloud, downloads, worker


def start(cloud, downloads, worker):
    task = downloads.create({"magnet": "magnet:?xt=urn:btih:" + "a" * 40 + "&dn=Fixture%20%282024%29"}, "http-original-request")
    worker.tick()
    task = downloads.get(task["id"])
    cloud.tasks[task["remote_id"]]["state"] = 2
    cloud.lists[task["task_dir"]].extend([object_row("Raw.mkv", size=2 * 1024**2, identity="media-1"),
                                          object_row("Raw.en.srt", size=60, identity="subtitle-1")])
    worker.tick()
    worker.tick()
    return task


def test_real_http_adapter_archives_and_reuses_original_completed_order(tmp_path):
    cloud, downloads, worker = setup(tmp_path)
    task = start(cloud, downloads, worker)
    worker.tick()
    result = downloads.get(task["id"])
    assert result["state"] == "completed", result.get("error")
    assert [item["target"] for item in result["files"]] == ["/movies/Fixture (2024)/Fixture (2024).mkv", "/movies/Fixture (2024)/Fixture (2024).en.srt"]
    assert len([route for route in cloud.writes if route.endswith("add_offline_download")]) == 1
    reused = downloads.create({"magnet": "magnet:?xt=urn:btih:" + "a" * 40 + "&dn=Fixture%20%282024%29"}, "http-repeat-request")
    assert reused["id"] == task["id"] and reused["reused"]


def test_real_http_lost_move_response_reconciles_then_finishes(tmp_path):
    cloud, downloads, worker = setup(tmp_path)
    task = start(cloud, downloads, worker)
    cloud.lose_move_response = True
    worker.tick()
    result = downloads.get(task["id"])
    assert result["state"] == "completed", result.get("error")
    assert len([route for route in cloud.writes if route.endswith("/move")]) == 2


def test_real_http_async_transfer_never_replays_on_retry(tmp_path):
    cloud, downloads, worker = setup(tmp_path)
    task = start(cloud, downloads, worker)
    cloud.async_move = True
    worker.tick()
    result = downloads.get(task["id"])
    assert result["state"] == "recovery_required" and any(step["state"] == "blocked" for step in result["operations"])
    writes = len(cloud.writes)
    cloud.async_move = False
    downloads.retry(task["id"])
    worker.tick()
    assert len(cloud.writes) == writes and downloads.get(task["id"])["state"] == "recovery_required"


def test_real_http_local_subtitle_moves_with_segment_and_keeps_its_job_after_swap(tmp_path):
    cloud, downloads, worker = setup(tmp_path)
    task = downloads.create({"magnet": "magnet:?xt=urn:btih:" + "a" * 40 + "&dn=Fixture%20%282024%29"}, "http-parts-request")
    worker.tick()
    task = downloads.get(task["id"])
    cloud.tasks[task["remote_id"]]["state"] = 2
    cloud.lists[task["task_dir"]].extend([object_row("Raw CD1.mkv", size=2 * 1024**2, identity="part-1"),
                                        object_row("Raw CD2.mkv", size=2 * 1024**2, identity="part-2")])
    for _ in range(3):
        worker.tick()
    original = downloads.get(task["id"])
    assert original["state"] == "completed", original.get("error")
    paths = original["archived_segment_groups"][0]["paths"]

    class NoExternal:
        def search(self, **kwargs):
            raise AssertionError("local subtitle must not search external sources")

    subtitles = SubtitleService(downloads.store, downloads.settings, downloads.openlist_factory, source=NoExternal(),
                                workflow_lock=downloads.lock)
    prepared = subtitles.search(task["id"], {"language": "zh-CN", "local_only": True, "video_path": paths[0]})
    job = next(job for job in prepared["items"] if job["video_path"] == paths[0])
    saved = subtitles.apply(task["id"], job["id"], {"local_file": {"name": "local.srt", "content_b64": base64_srt()}})
    assert saved["state"] == "saved"
    job_ids = {job["id"] for job in subtitles.list(task["id"], "zh-CN")["items"]}
    before = downloads.store.get("subtitle_jobs", job["id"])
    downloads.reorder(task["id"], {"group_id": "work", "paths": list(reversed(paths))})
    worker.tick()
    swapped = downloads.get(task["id"])
    assert swapped["state"] == "completed", swapped.get("error")
    moved = downloads.store.get("subtitle_jobs", job["id"])
    assert moved["video_path"] == paths[1] and moved["work"]["part"] == 2
    assert moved["video_fingerprint"]["id"] == before["video_fingerprint"]["id"]
    assert moved["target"].endswith("-part2.zh-CN.srt") and moved["saved_fingerprint"]["content_hash"] == before["saved_fingerprint"]["content_hash"]
    assert {job["id"] for job in subtitles.list(task["id"], "zh-CN")["items"]} == job_ids
    downloads.reorder(task["id"], {"group_id": "work", "paths": list(reversed(paths))})
    worker.tick()
    returned = downloads.store.get("subtitle_jobs", job["id"])
    assert returned["video_path"] == paths[0] and returned["target"] == saved["target"]
    assert {job["id"] for job in subtitles.list(task["id"], "zh-CN")["items"]} == job_ids
    assert returned["state"] == "saved"
    assert downloads.get(task["id"])["subtitle_status"] == "partial"


def test_task_list_and_detail_expose_subtitle_status(tmp_path):
    cloud, downloads, worker = setup(tmp_path)
    active = downloads.create({"magnet": "magnet:?xt=urn:btih:" + "b" * 40 + "&dn=Active%20(2025)"}, "active-req")
    assert active["subtitle_status"] is None

    def make_completed(task_id, *, auto_search=False, extra_files=()):
        task = {
            "id": task_id,
            "title": f"Task {task_id}",
            "category": "av",
            "state": "completed",
            "active": False,
            "progress": 100,
            "subtitle_auto_search": auto_search,
            "snapshot": {"subtitle_auto_search": auto_search},
            "files": [
                {"source": "/Temp/v.mp4", "target": f"/PikPak/AV/{task_id}/video.mp4", "kind": "video"},
                *extra_files,
            ],
            "created_at": 100,
            "updated_at": 100,
        }
        downloads.store.save("tasks", task_id, task)
        return task

    make_completed("t-idle")
    make_completed("t-archived", extra_files=[{"source": "/Temp/v.srt", "target": "/PikPak/AV/t-archived/video.srt", "kind": "subtitle"}])
    downloads.store.save("subtitle_jobs", "j-archived-idle", {
        "id": "j-archived-idle", "task_id": "t-archived", "video_path": "/PikPak/AV/t-archived/video.mp4",
        "language": "zh-CN", "state": "idle", "candidates": [],
    })
    make_completed("t-queued", auto_search=True)
    make_completed("t-searching")
    downloads.store.save("subtitle_jobs", "j-searching", {
        "id": "j-searching", "task_id": "t-searching", "video_path": "/PikPak/AV/t-searching/video.mp4",
        "language": "zh-CN", "state": "searching", "candidates": [],
    })
    make_completed("t-ready")
    downloads.store.save("subtitle_jobs", "j-ready", {
        "id": "j-ready", "task_id": "t-ready", "video_path": "/PikPak/AV/t-ready/video.mp4",
        "language": "zh-CN", "state": "ready", "candidates": [{"id": "c1", "title": "sub"}],
    })
    make_completed("t-not-found")
    downloads.store.save("subtitle_jobs", "j-not-found", {
        "id": "j-not-found", "task_id": "t-not-found", "video_path": "/PikPak/AV/t-not-found/video.mp4",
        "language": "zh-CN", "state": "ready", "candidates": [], "events": [{"at": 1, "message": "找到 0 条匹配字幕"}],
    })
    make_completed("t-stale-error")
    downloads.store.save("subtitle_jobs", "j-stale-error", {
        "id": "j-stale-error", "task_id": "t-stale-error", "video_path": "/PikPak/AV/t-stale-error/video.mp4",
        "language": "zh-CN", "state": "ready", "candidates": [], "error": {"code": "timeout"},
    })
    make_completed("t-needs-review")
    downloads.store.save("subtitle_jobs", "j-needs-review", {
        "id": "j-needs-review", "task_id": "t-needs-review", "video_path": "/PikPak/AV/t-needs-review/video.mp4",
        "language": "zh-CN", "state": "needs_review", "candidates": [], "error": {"code": "timeout"},
    })
    make_completed("t-saved-en")
    downloads.store.save("subtitle_jobs", "j-nf-zh", {
        "id": "j-nf-zh", "task_id": "t-saved-en", "video_path": "/PikPak/AV/t-saved-en/video.mp4",
        "language": "zh-CN", "state": "ready", "candidates": [],
    })
    downloads.store.save("subtitle_jobs", "j-ok-en", {
        "id": "j-ok-en", "task_id": "t-saved-en", "video_path": "/PikPak/AV/t-saved-en/video.mp4",
        "language": "en", "state": "saved", "candidates": [],
    })
    make_completed("t-staged")
    downloads.store.save("subtitle_jobs", "j-staged", {
        "id": "j-staged", "task_id": "t-staged", "video_path": "/PikPak/AV/t-staged/video.mp4",
        "language": "zh-CN", "state": "staged", "candidates": [],
    })
    make_completed("t-multi", extra_files=[{"source": "/Temp/v2.mp4", "target": "/PikPak/AV/t-multi/video2.mp4", "kind": "video"}])
    downloads.store.save("subtitle_jobs", "j-m1", {
        "id": "j-m1", "task_id": "t-multi", "video_path": "/PikPak/AV/t-multi/video.mp4",
        "language": "zh-CN", "state": "saved", "candidates": [],
    })

    by_id = {item["id"]: item["subtitle_status"] for item in downloads.list()}
    assert by_id[active["id"]] is None
    assert by_id["t-idle"] == "idle"
    assert by_id["t-archived"] == "existing"
    assert by_id["t-queued"] == "queued"
    assert by_id["t-searching"] == "searching"
    assert by_id["t-ready"] == "ready"
    assert by_id["t-not-found"] == "not_found"
    assert by_id["t-stale-error"] == "not_found"
    assert by_id["t-needs-review"] == "needs_review"
    assert by_id["t-saved-en"] == "saved"
    assert by_id["t-staged"] == "staged"
    assert by_id["t-multi"] == "partial"

    downloads.store.save("subtitle_jobs", "j-m2", {
        "id": "j-m2", "task_id": "t-multi", "video_path": "/PikPak/AV/t-multi/video2.mp4",
        "language": "zh-CN", "state": "existing", "candidates": [],
    })
    assert downloads.get("t-multi")["subtitle_status"] == "saved"

    from piktidy_v2.errors import AppError

    class FlakySource:
        def __init__(self):
            self.fail = True

        def search(self, **_kwargs):
            if self.fail:
                self.fail = False
                raise AppError("TIMEOUT", "来源响应超时，请稍后再试。", 504, retryable=True)
            return []

    worker.tick()
    retried = downloads.get(active["id"])
    cloud.tasks[retried["remote_id"]]["state"] = 2
    cloud.lists[retried["task_dir"]].append(object_row("Retry.mp4", size=2 * 1024**2, identity="retry-vid"))
    for _ in range(3):
        worker.tick()
    sub_svc = SubtitleService(downloads.store, downloads.settings, downloads.openlist_factory,
                              source=FlakySource(), workflow_lock=downloads.lock)
    try:
        sub_svc.search(retried["id"], {"language": "zh-CN"})
    except AppError:
        pass
    assert downloads.get(retried["id"])["subtitle_status"] == "needs_review"
    listed = sub_svc.search(retried["id"], {"language": "zh-CN"})
    assert listed["items"][0]["error"] is None
    assert downloads.get(retried["id"])["subtitle_status"] == "not_found"
    assert worker.downloads is downloads
