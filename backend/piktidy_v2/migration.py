"""Import personal data through a read-only file snapshot into the independent v2 store."""
from __future__ import annotations

import copy
import json
import shutil
import sqlite3
import time
from pathlib import Path

from cryptography.fernet import Fernet

from .config import writable_path
from .errors import AppError
from .settings import DEFAULTS, SECRETS
from .store import digest


def _json(value, default=None):
    return json.loads(value) if value else default


def _release_identity(value, fallback):
    try:
        identity = _json(value, fallback)
    except (json.JSONDecodeError, TypeError):
        return [fallback[0], value or fallback[-1]]
    return identity if isinstance(identity, list) and len(identity) >= 2 else fallback


def import_legacy(runtime, source: Path, *, check_connection=True):
    runtime.instance.acquire()
    marker = runtime.store.get("meta", "legacy_import")
    if marker:
        return repair_imported_data(runtime)
    source = Path(source).resolve()
    database = source / ".piktidy" / "data" / "piktidy.sqlite3"
    key_file = source / ".piktidy" / "keys" / "master.key"
    if not database.is_file():
        return {"imported": False, "message": "没有发现旧版个人数据。"}
    if runtime.store.all("tasks") or runtime.store.all("subscriptions") or runtime.store.get("settings", "main"):
        raise AppError("IMPORT_TARGET_NOT_EMPTY", "新版已经有个人数据，不能用旧数据覆盖。", 409)
    if not key_file.is_file():
        raise AppError("LEGACY_KEY_MISSING", "旧版数据的密钥缺失，无法导入凭据。", 422)
    old_cipher = Fernet(key_file.read_bytes().strip())
    stage = writable_path(runtime.config.data_dir / "import" / "legacy.sqlite3")
    stage.parent.mkdir(parents=True, exist_ok=True)
    # SQLite only opens this new copy. WAL files, if present, are also copied to v2.
    stage.write_bytes(database.read_bytes())
    for suffix in ("-wal", "-shm"):
        auxiliary = Path(str(database) + suffix)
        if auxiliary.is_file():
            Path(str(stage) + suffix).write_bytes(auxiliary.read_bytes())
    conn = sqlite3.connect(stage)
    conn.row_factory = sqlite3.Row
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    def rows(table):
        return [dict(row) for row in conn.execute('SELECT * FROM "' + table + '"')] if table in tables else []

    raw_settings = rows("settings")
    saved = _json(raw_settings[0]["document"], {}) if raw_settings else {}
    config = copy.deepcopy(DEFAULTS)
    config.update({key: value for key, value in saved.items() if key in DEFAULTS})
    old_secrets = {row["name"]: old_cipher.decrypt(row["ciphertext"].encode()).decode() for row in rows("secret_values")}
    connection_config = {**config, **{key: old_secrets.get(key) for key in SECRETS}}
    binding_rows = rows("trusted_binding")
    old_binding = _json(binding_rows[0]["document"], {}) if binding_rows else {}
    if old_binding.get("storages"):
        connection_config["openlist_topology"] = old_binding
    inspection = None
    connection_warning = None
    if check_connection and config["openlist_url"] and old_secrets.get("token"):
        try:
            with runtime.openlist_factory(connection_config) as client:
                inspection = client.inspect(config["roots"])
        except AppError as error:
            connection_warning = error.message
    tasks, updates, subs, jobs = rows("tasks"), rows("update_items"), rows("subscriptions"), rows("subtitle_jobs")
    plans = {(row["task_id"], row["revision"]): _json(row["document"], {}) for row in rows("archive_plans")}
    events, steps = rows("task_events"), rows("operation_steps")
    imported_at = time.time()
    report = {"imported": True, "at": imported_at, "tasks": len(tasks), "subscriptions": len(subs),
              "updates": len(updates), "subtitle_jobs": len(jobs), "candidates": 0,
              "connection_checked": bool(inspection), "warning": connection_warning,
              "message": "旧版个人数据已复制到新版，旧目录保持只读。", "schema": 2}
    from .domain import normalize_work

    def legacy_work(work, snapshot):
        work = dict(work)
        if work.get("keep_subtitles") is None:
            work["keep_subtitles"] = snapshot.get("keep_subtitles", True)
        return normalize_work(work, snapshot)

    work_map = {row["work_key"]: legacy_work(_json(row["snapshot"], {}), config) for row in rows("works")}

    with runtime.store.transaction() as target:
        document = {**config, "revision": 1, "legacy_attestation": old_binding, "connection_identity": inspection}
        runtime.store.save("settings", "main", document, target)
        for key in SECRETS:
            if old_secrets.get(key):
                runtime.store.save("secrets", key, {"ciphertext": runtime.vault.encrypt(old_secrets[key])}, target)
        old_auth = rows("auth_config")
        if old_auth:
            runtime.store.save("auth", "password", {"hash": old_auth[0]["password_hash"]}, target)
        for row in rows("works"):
            work = _json(row["snapshot"], {})
            runtime.store.save("legacy_works", row["work_key"], work, target)
        for row in rows("library_index"):
            runtime.store.save("library", digest([row["instance_key"], row["path_key"]]), {
                **row, "work_key": work_map.get(row["work_key"], {}).get("work_key", row["work_key"]),
                "connection_identity": inspection.get("fingerprint") if inspection else None, "legacy": True}, target)
        for old in tasks:
            confirmation = _json(old["confirmation"], {})
            work = confirmation.get("work", {})
            category = work.get("category", "movie")
            plan = copy.deepcopy(plans.get((old["id"], old.get("plan_revision")), {}))
            snapshot = copy.deepcopy(config)
            snapshot["roots"] = confirmation.get("roots", config["roots"])
            if isinstance(confirmation.get("naming"), list):
                snapshot["naming"][category] = confirmation["naming"]
            elif isinstance(confirmation.get("naming"), dict):
                snapshot["naming"] = confirmation["naming"]
            for key in ("keep_subtitles", "min_video_bytes", "stalled_minutes", "subtitle_language", "subtitle_auto_search"):
                if key in confirmation:
                    snapshot[key] = confirmation[key]
            snapshot["subtitle_auto_search"] = confirmation.get("subtitle_auto_search", False)
            work = legacy_work(work, snapshot)
            placement = confirmation.get("placement", {})
            sources = {entry["path"]: entry for entry in plan.get("sources", []) if isinstance(entry, dict)}
            candidates_by_path = {entry["path"]: entry for entry in plan.get("candidates", []) if isinstance(entry, dict)}
            files = []
            for move in [*plan.get("moves", []), *plan.get("backups", []), *plan.get("relocations", [])]:
                if not isinstance(move, dict) or not move.get("target"):
                    continue
                fingerprint = move.get("fingerprint") or move.get("expected") or sources.get(move.get("source"))
                if isinstance(fingerprint, dict) and isinstance(fingerprint.get("fingerprint"), dict):
                    fingerprint = fingerprint["fingerprint"]
                if isinstance(fingerprint, dict):
                    fingerprint = {**fingerprint, "path": move["target"]}
                hints = candidates_by_path.get(move.get("source"), {})
                files.append({**move, "kind": move.get("kind", "video"), "fingerprint": fingerprint,
                              **{key: hints.get(key) for key in ("season", "episode", "part")}, "legacy": True})
            segment_archive = _json(old.get("segment_archive"), None)
            if isinstance(segment_archive, list):
                for move in segment_archive:
                    if isinstance(move, dict) and move.get("target"):
                        prior = next((file for file in files if file.get("source") == move.get("source")), None)
                        if prior:
                            prior.update(move)
                        elif not any(file["target"] == move["target"] for file in files):
                            files.append(move)
            completed = old["state"] == "completed"
            terminal = old["state"] in {"completed", "skipped", "failed"} and not old.get("in_flight")
            state = old["state"] if terminal else "recovery_required"
            if state == "awaiting_review":
                state = "needs_review"
            task = {"id": old["id"], "state": state, "active": not terminal,
                    "title": work.get("title", ""), "category": category, "work": work,
                    "infohash": old["infohash"], "snapshot": snapshot,
                    "target": confirmation.get("target", {}),
                    "target_mode": placement.get("mode", "directory"),
                    "target_dir": placement.get("destination") or confirmation.get("target", {}).get("work_dir"),
                    "task_dir": old["task_dir"], "remote_id": old.get("remote_id"),
                    "remote_state": "succeeded" if completed else old.get("remote_state", "unknown"),
                    "progress": old.get("progress"), "created_at": old["created_at"], "updated_at": old["updated_at"],
                    "connection_identity": inspection.get("fingerprint") if inspection else None,
                    "connection_snapshot": inspection, "legacy_binding": old["binding"],
                    "legacy_attestation": old_binding, "legacy": True,
                    "plan": plan or None, "files": files, "hidden": bool(old.get("hidden")),
                    "cleanup_status": old.get("cleanup_status"), "retained": plan.get("retained", []),
                    "review": _json(old.get("review"), {}), "stage": "completed" if completed else "legacy_hold",
                    "retry_at": None, "next_run_at": None, "message": old.get("message") if terminal else
                    "旧版活动任务已保留，请先核对原下载结果再继续，避免重复下单。",
                    "events": [{"at": event["occurred_at"], "code": event["code"], "message": event["message"]}
                               for event in events if event["task_id"] == old["id"]],
                    "operations": [{**step, "state": step.get("status", "planned"), "attempts": int(step.get("attempts") or 0),
                                    "expected": _json(step.get("expected"), {}).get("fingerprint", _json(step.get("expected"), {}))}
                                   for step in steps if step["task_id"] == old["id"]]}
            if old.get("magnet_ciphertext"):
                magnet = old_cipher.decrypt(old["magnet_ciphertext"].encode()).decode()
                task["encrypted_magnet"] = runtime.vault.encrypt(magnet)
            runtime.store.save("tasks", old["id"], task, target)
        for old in subs:
            spec = _json(old["document"], {})
            cursor = old.get("cursor") or ""
            subscription = {**spec, **{key: old.get(key) for key in ("id", "kind", "provider", "source_id", "title", "source_title",
                                                                        "revision", "created_at", "last_attempt_at", "last_success_at")},
                            "paused": bool(old.get("paused")), "next_refresh_at": old.get("next_refresh_at") or imported_at,
                            "continuation": _json(cursor, None) if cursor.startswith(('{', '[')) else (cursor or None), "legacy": True}
            subscription.setdefault("exclude", ["trailer", "collection"])
            subscription.setdefault("include_specials", False)
            subscription.setdefault("interval_minutes", 720)
            subscription.setdefault("start_season", None)
            subscription.setdefault("start_episode", None)
            subscription.setdefault("start_date", old.get("baseline_date"))
            if not subscription.get("start_date") and old.get("baseline_date"):
                subscription["start_date"] = old["baseline_date"]
            runtime.store.save("subscriptions", old["id"], subscription, target)
        links = rows("update_subscriptions")
        task_links = rows("update_tasks")
        for old in updates:
            candidates = []
            for candidate in _json(old["candidates"], []):
                candidate = dict(candidate)
                encrypted = candidate.pop("ciphertext", None) or candidate.pop("magnet_ciphertext", None)
                if encrypted:
                    candidate["encrypted_magnet"] = runtime.vault.encrypt(old_cipher.decrypt(encrypted.encode()).decode())
                candidate.setdefault("source_item_id", candidate.get("source_id", ""))
                runtime.store.save("candidates", candidate["id"], candidate, target)
                candidates.append({key: value for key, value in candidate.items() if key != "encrypted_magnet"})
            report["candidates"] += len(candidates)
            orders = [{"task_id": link["task_id"], "candidate_id": old.get("selected_candidate_id")}
                      for link in task_links if link["update_id"] == old["id"]]
            if old.get("task_id") and not any(order["task_id"] == old["task_id"] for order in orders):
                orders.append({"task_id": old["task_id"], "candidate_id": old.get("selected_candidate_id")})
            item = {**old, "work": legacy_work(_json(old["work"], {}), config), "candidates": candidates, "orders": orders,
                    "subscription_ids": [link["subscription_id"] for link in links if link["update_id"] == old["id"]],
                    "search_queries": _json(old.get("search_queries"), []), "next_search_at":
                    (old.get("last_search_at") or 0) + 6 * 3600, "legacy": True}
            old_identity = _release_identity(old.get("item_key"), ["legacy", old["id"]])
            provider = item["work"].get("provider_id") or old_identity[0]
            source_id = (item["work"].get("metadata_id") or "legacy").split(":")[-1]
            item["item_key"] = runtime.subscriptions._item_key({"work": item["work"], "id": old_identity[-1]},
                                                               {"provider": provider, "source_id": source_id})
            runtime.store.save("updates", old["id"], item, target)
        for old in jobs:
            task = runtime.store.get("tasks", old["task_id"], {}, target)
            identifier = digest([old["task_id"], old["video_path"], old["language"]])[:32]
            states = {"uploaded": "saved", "not_found": "ready", "existing": "existing", "pending": "queued",
                      "searching": "queued", "uploading": "upload_unknown", "failed": "needs_review"}
            state = states.get(old["state"], old["state"])
            candidates = []
            for candidate in _json(old["candidates"], []):
                candidates.append({**candidate, "language": candidate.get("language", old["language"]),
                                   "extension": candidate.get("extension", ".srt"), "source": "字幕猫",
                                   "ratings": candidate.get("ratings", []), "automatic_match": candidate.get("automatic_match", False)})
            work = dict(task.get("work", {}))
            archived = next((file for file in task.get("files", []) if file.get("target") == old["video_path"]), {})
            for field in ("season", "episode", "part"):
                if archived.get(field) is not None:
                    work[field] = archived[field]
            subtitle_path = old.get("target_path")
            job = {**old, "id": identifier, "legacy_id": old["id"], "video_fingerprint": _json(old["fingerprint"], {}),
                   "work": work, "state": state, "target": subtitle_path, "candidates": candidates,
                   "automatic": bool(old["automatic"]), "legacy": True, "events": [],
                   "message": old.get("message") or ("字幕已保存到视频旁" if state == "saved" else
                                "这个版本已有字幕" if state == "existing" else "可以重新查找，或上传本机字幕")}
            if subtitle_path:
                job["extension"] = "." + subtitle_path.rsplit(".", 1)[-1].lower()
            if state in {"upload_unknown", "publish_unknown"} and old.get("upload_attempt_id") and subtitle_path:
                stage_dir = task.get("snapshot", {}).get("roots", {}).get("temp", "").rstrip("/") + "/" + old["upload_attempt_id"]
                job.update(stage_dir=stage_dir, stage_path=stage_dir + "/" + subtitle_path.rsplit("/", 1)[-1])
            job.pop("fingerprint", None)
            runtime.store.save("subtitle_jobs", identifier, job, target)
        for old in rows("provider_health"):
            runtime.store.save("provider_health", old["provider"], old, target)
        runtime.store.save("meta", "legacy_import", report, target)
    conn.close()
    # The expensive, public R18 catalogue is copied once; v2 updates its own copy from now on.
    legacy_catalog = database.parent / "r18dev-v1.sqlite3"
    catalog = writable_path(runtime.config.data_dir / "r18dev-v1.sqlite3")
    if legacy_catalog.is_file() and not catalog.exists():
        shutil.copyfile(legacy_catalog, catalog)
        report["r18_catalog_copied"] = True
        runtime.store.save("meta", "legacy_import", report)
    # Only the snapshot inside the new data directory is removed after a successful import.
    for suffix in ("", "-wal", "-shm"):
        candidate = writable_path(Path(str(stage) + suffix))
        candidate.unlink(missing_ok=True)
    return report


def repair_imported_data(runtime):
    """Finish schema refinements in the v2 copy; never reopen the original database."""
    report = runtime.store.get("meta", "legacy_import")
    if not report or report.get("schema", 0) >= 2:
        return report
    with runtime.store.transaction() as conn:
        for item in runtime.store.all("updates", conn):
            if not item.get("legacy"):
                continue
            identity = _release_identity(item.get("item_key"), ["legacy", item["id"]])
            provider = item["work"].get("provider_id") or identity[0]
            source_id = (item["work"].get("metadata_id") or "legacy").split(":")[-1]
            item["item_key"] = runtime.subscriptions._item_key({"work": item["work"], "id": identity[-1]},
                                                               {"provider": provider, "source_id": source_id})
            runtime.store.save("updates", item["id"], item, conn)
        report["schema"] = 2
        runtime.store.save("meta", "legacy_import", report, conn)
    return report
