"""The user's single download action and its durable cloud workflow."""
from __future__ import annotations

import copy
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import PurePosixPath
from uuid import uuid4

from .domain import (NAMING_DEFAULTS, TAG_GROUPS, VIDEO_EXTENSIONS, code_key, detected_tags, infer_work,
                     is_under, join_path, normalize_work, parse_magnet, path_key, preview_paths, same_object, text_key, validate_roots, work_stem)
from .errors import AppError
from .integrations.metadata import tmdb_match
from .integrations.openlist import OpenList
from .organizer import Organizer, archived_groups, discover_flat, lookup
from .store import digest


_SNAPSHOT_FIELDS = ("roots", "naming", "thresholds_mib", "min_video_bytes", "keep_subtitles", "subtitle_language", "stalled_minutes",
                    "actor_layer", "actor_aliases", "version_tag_preferences", "auto_collect_flat", "timezone")

_SUBTITLE_PRIORITY = (
    "upload_unknown",
    "publish_unknown",
    "uploaded_unverified",
    "staged",
    "uploading",
    "staging",
    "publishing",
    "searching",
    "queued",
    "saved",
    "existing",
    "ready",
    "needs_review",
    "failed",
    "not_found",
    "idle",
)


def _job_subtitle_state(job):
    """Normalize one subtitle_jobs record into a compact summary state."""
    state = job.get("state") or "idle"
    if state != "ready":
        return state
    if job.get("candidates"):
        return "ready"
    if (
        not job.get("events")
        and not job.get("search_query")
        and job.get("message") == "选择本机的 SRT、ASS 或 VTT 字幕"
    ):
        return "idle"
    return "not_found"


def _has_archived_subtitle(video_path, archived_subs, total_videos):
    if not archived_subs:
        return False
    if total_videos <= 1:
        return True
    vpath = PurePosixPath(video_path)
    prefix_dot = f"{vpath.stem}."
    prefix_dash = f"{vpath.stem}-"
    for sub in archived_subs:
        spath = sub.get("target") or sub.get("path")
        if not spath:
            continue
        sp = PurePosixPath(spath)
        if sp.parent == vpath.parent and (
            sp.name.startswith(prefix_dot) or sp.name.startswith(prefix_dash)
        ):
            return True
    return False


def _video_subtitle_state(vjobs, auto_search, has_archived_sub):
    states = {_job_subtitle_state(job) for job in vjobs}
    for candidate in _SUBTITLE_PRIORITY:
        if candidate not in states:
            continue
        if candidate == "idle" and has_archived_sub:
            return "existing"
        if candidate == "idle" and auto_search and any(job.get("automatic") for job in vjobs):
            return "queued"
        return candidate
    if auto_search:
        return "queued"
    return "existing" if has_archived_sub else "idle"


def _subtitle_status(task, subtitle_jobs):
    """Derive a concise task-level subtitle status from jobs and archived files."""
    if task.get("state") != "completed":
        return None
    files = task.get("files") or []
    videos = [f for f in files if f.get("kind") == "video" and (f.get("target") or f.get("path"))]
    archived_subs = [f for f in files if f.get("kind") == "subtitle"]
    video_paths = [f.get("target") or f.get("path") for f in videos]
    video_set = set(video_paths)
    relevant_jobs = [
        job for job in subtitle_jobs
        if not video_set or job.get("video_path") in video_set
    ]
    if not video_paths and not relevant_jobs:
        return "existing" if archived_subs else None
    jobs_by_video = {}
    for job in relevant_jobs:
        jobs_by_video.setdefault(job.get("video_path") or "", []).append(job)
    targets = video_paths or list(jobs_by_video.keys())
    auto_search = bool(
        task.get("snapshot", {}).get("subtitle_auto_search")
        or task.get("subtitle_auto_search")
    )
    video_states = [
        _video_subtitle_state(
            jobs_by_video.get(vp, []),
            auto_search,
            _has_archived_subtitle(vp, archived_subs, len(targets)),
        )
        for vp in targets
    ]
    unique = set(video_states)
    for urgent in (
        "upload_unknown",
        "publish_unknown",
        "uploaded_unverified",
        "staged",
        "uploading",
        "staging",
        "publishing",
        "searching",
        "queued",
        "failed",
        "needs_review",
        "ready",
    ):
        if urgent in unique:
            return urgent
    if unique <= {"saved", "existing"}:
        return "saved" if "saved" in unique else "existing"
    if unique & {"saved", "existing"}:
        return "partial"
    if "not_found" in unique:
        return "not_found"
    return "idle"


def _default_tags(category, detected, config):
    preferred = config.get("version_tag_preferences", {}).get(category, [])
    detected_set = set(detected)
    tags = []
    for group in TAG_GROUPS:
        preferred_tag = next((tag for tag in group if tag in preferred), None)
        if not preferred_tag:
            continue
        group_detected = detected_set & set(group)
        if len(group_detected) != 1 or preferred_tag in group_detected:
            tags.append(preferred_tag)
    return tags


class Downloads:
    def __init__(self, store, vault, settings, search, openlist_factory=OpenList, clock=time.time, metadata_matcher=tmdb_match):
        self.store, self.vault, self.settings, self.search = store, vault, settings, search
        self.openlist_factory, self.clock = openlist_factory, clock
        self.lock = threading.RLock()
        self.cache_lock = threading.Lock()
        self.organizer = Organizer(self)
        self.processing_connection = None
        self.metadata_matcher = metadata_matcher
        self.metadata_cache = {}

    def _save(self, task):
        task["updated_at"] = self.clock()
        task["revision"] = task.get("revision", 0) + 1
        return self.store.save("tasks", task["id"], task)

    def _event(self, task, code, message):
        task["events"] = [*task.get("events", [])[-199:], {"at": self.clock(), "code": code, "message": message}]

    def _task(self, task_id):
        task = self.store.get("tasks", task_id)
        if task is None:
            raise AppError("TASK_NOT_FOUND", "找不到这笔下载任务。", 404)
        return task

    def public(self, task, *, subtitle_jobs=None):
        task = copy.deepcopy(task)
        task.pop("encrypted_magnet", None)
        task.pop("connection_signature", None)
        task.pop("replace_manifest", None)
        task.pop("cleanup_preview", None)
        task.pop("flat_manifest", None)
        task["can_hide"] = not task.get("active") and task["state"] in ("failed", "skipped", "completed") and not task.get("pending_action")
        task["can_retry"] = task["state"] in ("failed", "submission_unknown", "recovery_required") or task.get("cleanup_status") == "failed"
        task["can_rebind"] = (task.get("error") or {}).get("code") in ("CONNECTION_CHANGED", "cloud_connection_changed")
        task["archived_segment_groups"] = archived_groups(task) if task.get("files") else []
        task["subtitle_auto_search"] = task.get("snapshot", {}).get("subtitle_auto_search", task.get("subtitle_auto_search", False))
        jobs = (
            [job for job in self.store.all("subtitle_jobs") if job.get("task_id") == task["id"]]
            if subtitle_jobs is None
            else subtitle_jobs
        )
        task["subtitle_status"] = _subtitle_status(task, jobs)
        return task

    def list(self, include_hidden=False):
        jobs_by_task = {}
        for job in self.store.all("subtitle_jobs"):
            jobs_by_task.setdefault(job.get("task_id"), []).append(job)
        return [
            self.public(task, subtitle_jobs=jobs_by_task.get(task["id"], []))
            for task in sorted(self.store.all("tasks"), key=lambda task: (task.get("created_at", 0), task["id"]), reverse=True)
            if include_hidden or not task.get("hidden")
        ]

    def get(self, task_id):
        return self.public(self._task(task_id))

    def _resolve_update(self, update_id):
        update = self.store.get("updates", update_id)
        seen = set()
        while update and update.get("merged_into") and update["id"] not in seen:
            seen.add(update["id"])
            update = self.store.get("updates", update["merged_into"])
        return update

    def _source(self, payload):
        if bool(payload.get("magnet")) == bool(payload.get("candidate_id")):
            raise AppError("SOURCE_REQUIRED", "请选择一条资源，或粘贴一条磁力。", 422)
        if payload.get("candidate_id"):
            resolved = self.search.resolve(payload["candidate_id"])
            parsed = parse_magnet(resolved["magnet"])
            item = resolved.get("item", {})
            source = {"candidate_id": payload["candidate_id"], "title": item.get("title") or parsed["title"],
                      "provider_id": item.get("provider_id"), "labels": item.get("labels", []), "seeders": item.get("seeders")}
        else:
            parsed = parse_magnet(payload["magnet"])
            source = {"title": parsed["title"], "labels": []}
        if payload.get("update_id"):
            update = self._resolve_update(payload["update_id"])
            source["update_id"] = update["id"] if update else payload["update_id"]
            if update:
                candidate = next((item for item in update.get("candidates", []) if item.get("id") == payload.get("candidate_id")), {})
                source["needs_review"] = bool(candidate.get("needs_review"))
        return parsed, source

    def _active(self, infohash, conn=None):
        return next((task for task in self.store.all("tasks", conn) if task.get("active") and task.get("infohash") == infohash), None)

    @staticmethod
    def _duplicate_requires_confirm(prepared):
        duplicates = prepared.get("duplicates") or []
        if not duplicates or prepared.get("existing_task_id"):
            return False
        if prepared.get("target_mode") == "collect":
            return True
        if any(item.get("kind") != "work" for item in duplicates):
            return True
        work = prepared.get("work") or {}
        return not (work.get("tags") or work.get("suffix"))

    def _completed(self, infohash, inspection, client, config, cache=None):
        for task in self.store.all("tasks"):
            if task.get("state") != "completed" or task.get("infohash") != infohash:
                continue
            if task.get("connection_identity") != inspection["fingerprint"]:
                prior = task.get("connection_snapshot") or {}
                prior_url = task.get("connection_url") or task.get("legacy_attestation", {}).get("base_url")
                if (not prior or prior_url and prior_url.rstrip("/") != config.get("openlist_url", "").rstrip("/")
                        or prior.get("account", {}).get("id") != inspection.get("account", {}).get("id")
                        or prior.get("account", {}).get("base_path") != inspection.get("account", {}).get("base_path")
                        or prior.get("mount") != inspection.get("mount")):
                    continue
            videos = [item for item in task.get("files", []) if item.get("kind") == "video"]
            roots = task.get("snapshot", {}).get("roots", {})
            if videos and roots and all(item.get("fingerprint") and same_object(item["fingerprint"], lookup(client, item["target"], roots, cache, refresh=False)) for item in videos):
                return task
        return None

    def _configuration(self):
        config = self.settings.read(network=False)
        config["roots"] = validate_roots(config.get("roots", {}))
        config.setdefault("naming", copy.deepcopy(NAMING_DEFAULTS))
        return config

    def _identity(self, payload, parsed, source, config):
        draft = payload.get("work", payload.get("draft", {})) or {}
        inferred = infer_work(source.get("title") or parsed["title"] or "", draft.get("category"))
        update = self._resolve_update(payload["update_id"]) if payload.get("update_id") else None
        if payload.get("update_id") and update is None:
            raise AppError("UPDATE_NOT_FOUND", "这条更新已不存在，请刷新追更列表。", 404)
        if update:
            inferred.update(update.get("work", {}))
        elif config.get("tmdb_key") and inferred["category"] in ("movie", "tv") and not draft.get("metadata_id"):
            network = self.settings.read()
            config["proxy"], config["proxy_revision"] = network.get("proxy"), network.get("proxy_revision", 0)
            title = draft.get("title") or inferred["title"]
            cache_key = digest([title, inferred["category"], config["tmdb_key"],
                                config.get("proxy"), config.get("proxy_revision", 0)])
            with self.cache_lock:
                cached = self.metadata_cache.get(cache_key)
            if cached and cached[0] > self.clock():
                matched = cached[1]
            else:
                matched = self.metadata_matcher(title, inferred["category"], config["tmdb_key"], config.get("proxy"))
                with self.cache_lock:
                    self.metadata_cache[cache_key] = (self.clock() + 900, matched)
            supplied_year = draft.get("year")
            if supplied_year in (None, ""):
                supplied_year = inferred.get("year")
            if supplied_year in (None, "") or str(supplied_year) == str(matched.get("year")):
                inferred.update(matched)
        inferred.update(draft)
        if payload.get("quick") or "tags" not in draft:
            detected = detected_tags(source.get("title"), parsed["title"], *("[" + tag + "]" for tag in source.get("labels", [])))
            inferred["tags"] = _default_tags(inferred["category"], detected, config)
        if payload.get("quick"):
            # A release's normalized Work may carry defaults from when it was
            # indexed. Direct downloads always use today's saved preferences.
            inferred["keep_subtitles"] = bool(config.get("keep_subtitles", True))
            inferred["actor_layer"] = bool(config.get("actor_layer"))
        else:
            if "keep_subtitles" not in draft:
                inferred["keep_subtitles"] = bool(config.get("keep_subtitles", True))
            if "actor_layer" not in draft:
                inferred["actor_layer"] = bool(config.get("actor_layer"))
        actor_required = (
            inferred.get("category") == "av"
            and bool(inferred.get("actor_layer"))
            and not str(inferred.get("actor") or "").strip()
        )
        if actor_required:
            work = normalize_work({**inferred, "actor_layer": False}, config)
            work["actor_layer"] = True
        else:
            work = normalize_work(inferred, config)
        if update:
            expected = normalize_work(update["work"], {**config, "actor_layer": False})
            if any(expected.get(name) is not None and expected[name] != work[name] for name in ("category", "code", "metadata_id", "season", "episode")):
                raise AppError("UPDATE_IDENTITY_CHANGED", "选择的资源属于这条发行更新，请保留它的作品和集号。", 422)
        return work, actor_required

    def _target(self, work, payload, config, client, cache=None):
        mode = payload.get("target_mode") or "directory"
        if mode not in ("directory", "flat", "collect"):
            raise AppError("INVALID_TARGET_MODE", "请选择目录归档、平铺或收拢旧件。", 422)
        requested = payload.get("target_dir")
        root = config["roots"][work["category"]]
        target = preview_paths(work, config, requested, mode == "flat")
        cache = {} if cache is None else cache
        if root not in cache:
            cache[root] = client.list(root, refresh=False)
        root_entries = cache[root]
        flat = discover_flat(work, root_entries, config)
        if not payload.get("target_mode") and not payload.get("quick") and config.get("auto_collect_flat") and flat["safe"]:
            mode = "collect"
        options = []
        canonical = preview_paths(work, config)["work_dir"]
        known = []
        for library in self.store.all("library"):
            if library.get("work_key") != work["work_key"] or not library.get("path") or not is_under(library["path"], root):
                continue
            directory = str(PurePosixPath(library["path"]).parent)
            if work["category"] == "tv" and PurePosixPath(directory).name.startswith("Season "):
                directory = str(PurePosixPath(directory).parent)
            if directory != root and directory not in known:
                known.append(directory)
        default_core = text_key(work_stem(work))
        expected_code = code_key(work["code"]) if work["category"] == "av" and work.get("code") else None
        for entry in root_entries:
            if not entry.get("is_dir") or entry.get("is_link"):
                continue
            folder_name = PurePosixPath(entry["path"]).name
            folder_code = code_key(infer_work(folder_name, "av").get("code")) if expected_code else ""
            if text_key(folder_name) in (text_key(PurePosixPath(canonical).name), default_core) or (
                expected_code and folder_code == expected_code
            ):
                if entry["path"] not in known:
                    known.append(entry["path"])
        for directory in known:
            entry = lookup(client, directory, config["roots"], cache, refresh=False)
            if entry and entry["is_dir"] and not entry["is_link"]:
                options.append({"path": directory, "kind": "existing", "recommended": not options})
        if not requested and options and mode != "flat":
            target = preview_paths(work, config, options[0]["path"])
        if requested and mode != "flat" and requested != canonical:
            selected = lookup(client, requested, config["roots"], cache, refresh=False)
            if selected is None or not selected["is_dir"] or selected["is_link"]:
                raise AppError("DIRECTORY_NOT_FOUND", "选择的归档目录已不存在，请重新选择。", 409)
        if canonical not in {item["path"] for item in options}:
            options.append({"path": canonical, "kind": "suggested", "recommended": not options})
        if mode == "collect" and not flat["safe"]:
            raise AppError("COLLECTION_UNAVAILABLE", "没有可以精确匹配并收拢的平铺旧文件，请选择目录归档。", 409)
        duplicate_entries = {}
        for item in flat["entries"]:
            if item["kind"] == "video":
                duplicate_entries[item["path"]] = item
        for directory in {target["work_dir"], target["file_dir"]}:
            if not directory or directory == root:
                continue
            entry = lookup(client, directory, config["roots"], cache, refresh=False)
            if entry and entry["is_dir"] and not entry["is_link"]:
                if directory not in cache:
                    cache[directory] = client.list(directory, refresh=False)
                for item in cache[directory]:
                    if not item.get("is_dir") and not item.get("is_link") and PurePosixPath(item["path"]).suffix.lower() in VIDEO_EXTENSIONS:
                        if work["category"] == "tv" and work.get("episode") is not None:
                            # A series directory containing another episode is an ordinary destination.
                            filename = text_key(PurePosixPath(item["path"]).stem)
                            episode = f"s{work['season']:02d}e{work['episode']:02d}" if work.get("season") is not None else None
                            if episode and episode not in filename:
                                continue
                        duplicate_entries[item["path"]] = item
        wanted_stem = path_key(str(PurePosixPath(target["file_path"]).with_suffix(""))) if target["file_path"] else None
        wanted_name = path_key("/" + PurePosixPath(target["file_path"]).stem) if target["file_path"] else None

        def same_version(item_path):
            if not wanted_stem:
                return False
            if path_key(str(PurePosixPath(item_path).with_suffix(""))) == wanted_stem:
                return True
            return bool(wanted_name and path_key("/" + PurePosixPath(item_path).stem) == wanted_name)

        duplicates = [{"kind": "version" if same_version(item["path"]) else "work",
                       "path": item["path"], "message": "已有同名版本" if same_version(item["path"]) else "已有同作品文件"}
                      for item in duplicate_entries.values()]
        if mode == "flat" and flat["entries"] and not (work["tags"] or work.get("suffix")):
            raise AppError("VERSION_REQUIRED", "平铺目录已有此作品，请用版本标签或后缀区分新文件。", 409)
        return target, duplicates, options, flat, mode

    def _prepare(self, payload):
        config = self._configuration()
        parsed, source = self._source(payload)
        work, actor_required = self._identity(payload, parsed, source, config)
        preview_work = {**work, "actor_layer": False} if actor_required else work
        target = preview_paths(preview_work, config, payload.get("target_dir"), payload.get("target_mode") == "flat")
        active = self._active(parsed["infohash"])
        result = {"work": work, "target": target, "duplicates": [], "warnings": [], "can_download": False,
                  "existing_task_id": active["id"] if active else None, "source": source, "infohash": parsed["infohash"],
                  "target_options": [], "flat_candidates": [], "can_collect": False, "target_mode": payload.get("target_mode") or "directory"}
        inspection = None
        flat = {"entries": [], "safe": False}
        if actor_required:
            result["warnings"].append("已启用按演员分文件夹，请填写主要演员，或在“位置与命名”中取消按演员分文件夹。")
            result["error_code"] = "ACTOR_REQUIRED"
        elif not config.get("openlist_url") or not config.get("token") or not config["roots"].get("temp"):
            result["warnings"].append("先在设置中连接 OpenList，并选择临时下载目录。")
        elif not target["root"]:
            result["warnings"].append("先在设置中选择这个分类的归档目录。")
        else:
            try:
                with self.openlist_factory(config) as client:
                    cache = {}
                    inspection = client.inspect(config["roots"], refresh=False)
                    completed = None if payload.get("force_download") else self._completed(parsed["infohash"], inspection, client, config, cache)
                    if completed:
                        result.update(work=completed["work"], target=completed.get("target") or target, existing_task_id=completed["id"],
                                      duplicates=[{"kind": "archived", "task_id": completed["id"], "message": "这个资源已归档，将打开原任务。"}], can_download=True)
                    else:
                        target, duplicates, options, flat, mode = self._target(work, payload, config, client, cache)
                        result.update(target=target, duplicates=duplicates, target_options=options, flat_candidates=flat.get("candidates", []),
                                      can_collect=flat["safe"], target_mode=mode, can_download=True)
            except AppError as error:
                result["warnings"].append(error.message)
                result["error_code"] = error.code
        if parsed["conflicting_titles"]:
            result["warnings"].append("磁力链接含多个不同名称，请核对作品信息。")
        if source.get("needs_review"):
            result["warnings"].append("所选资源没有明确匹配这条更新，请核对标题、番号和集号。")
        if active:
            result["duplicates"].insert(0, {"kind": "in_progress", "task_id": active["id"], "message": "这条磁力已有下载任务，将打开原任务。"})
            result["can_download"] = True
        result["duplicate_requires_confirm"] = self._duplicate_requires_confirm(result)
        return result, config, parsed, inspection, flat

    def prepare(self, payload):
        return self._prepare(payload)[0]

    def create(self, payload, key):
        if not isinstance(key, str) or not 8 <= len(key) <= 200:
            raise AppError("REQUEST_KEY_REQUIRED", "下载请求缺少标识，请重新点击下载。", 422)
        request_digest = digest(payload)
        with self.lock:
            replay = self.store.get("download_requests", key)
            if replay:
                if replay["body"] != request_digest:
                    raise AppError("REQUEST_KEY_REUSED", "这次下载请求已经使用，请重新打开下载窗口。", 409)
                return {**self.get(replay["task_id"]), "reused": True}
            prepared, config, parsed, inspection, flat = self._prepare(payload)
            active = self._active(parsed["infohash"])
            if active:
                self.store.save("download_requests", key, {"body": request_digest, "task_id": active["id"]})
                return {**self.public(active), "reused": True}
            if prepared.get("existing_task_id"):
                existing = self._task(prepared["existing_task_id"])
                if existing.get("hidden"):
                    existing["hidden"] = False
                    self._save(existing)
                self.store.save("download_requests", key, {"body": request_digest, "task_id": existing["id"]})
                return {**self.public(existing), "reused": True}
            if not prepared["can_download"] or inspection is None:
                raise AppError(prepared.get("error_code", "DOWNLOAD_NOT_READY"), prepared["warnings"][0] if prepared["warnings"] else "请先完成连接与作品信息。", 409, prepared)
            requires_confirm = bool(prepared.get("duplicate_requires_confirm"))
            if requires_confirm and not payload.get("allow_duplicate"):
                has_version = any(item.get("kind") == "version" for item in prepared["duplicates"])
                message = (
                    "目标目录已有同名版本，请修改版本标签或区分后缀后继续下载。"
                    if has_version
                    else "已找到同作品文件，请核对版本后继续下载。"
                )
                raise AppError("DUPLICATE_FOUND", message, 409, prepared)
            if payload.get("quick"):
                if not config.get("quick_order_enabled"):
                    raise AppError("QUICK_DISABLED", "先在设置中启用快捷下载。", 403, prepared)
                if prepared["work"]["identity_ambiguous"] or parsed["conflicting_titles"] or requires_confirm or prepared["target_mode"] != "directory" or prepared["source"].get("seeders") == 0 or prepared["source"].get("needs_review"):
                    raise AppError("REVIEW_REQUIRED", "请核对作品信息和存放位置后下载。", 409, prepared)
            task_id, now = str(uuid4()), self.clock()
            snapshot = {name: copy.deepcopy(config[name]) for name in _SNAPSHOT_FIELDS if name in config}
            snapshot["subtitle_auto_search"] = bool(config.get("quick_order_subtitle_auto_search")) if payload.get("quick") else bool(payload.get("subtitle_auto_search", False))
            task = {"id": task_id, "state": "queued", "active": True, "created_at": now, "updated_at": now, "revision": 1,
                    "title": prepared["work"]["title"], "category": prepared["work"]["category"], "work": prepared["work"],
                    "infohash": parsed["infohash"], "encrypted_magnet": self.vault.encrypt(parsed["magnet"]), "source": prepared["source"],
                    "task_dir": join_path(config["roots"]["temp"], task_id), "target_dir": prepared["target"]["work_dir"],
                    "target_mode": prepared["target_mode"], "target": prepared["target"], "snapshot": snapshot,
                    "connection_identity": inspection["fingerprint"], "connection_snapshot": inspection,
                    "connection_url": config["openlist_url"],
                    "remote_id": None, "remote_state": "not_started", "progress": None, "stage": "new", "next_run_at": now,
                    "plan": None, "operations": [], "files": [], "events": [], "message": "已加入下载队列。", "error": None,
                    "failures": 0, "empty_scans": 0, "subtitle_auto_search": snapshot["subtitle_auto_search"], "cleanup_status": "pending",
                    "flat_manifest": flat["entries"] if prepared["target_mode"] == "collect" else [], "quick": bool(payload.get("quick"))}
            self._event(task, "QUEUED", "已保存下载意图，后台开始云端下载。")
            try:
                with self.store.transaction() as conn:
                    active = self._active(parsed["infohash"], conn)
                    if active:
                        task = active
                    else:
                        self.store.save("tasks", task_id, task, conn)
                    self.store.save("download_requests", key, {"body": request_digest, "task_id": task["id"]}, conn)
            except sqlite3.IntegrityError:
                active = self._active(parsed["infohash"])
                if not active:
                    raise
                task = active
                self.store.save("download_requests", key, {"body": request_digest, "task_id": task["id"]})
            return self.public(task)

    @contextmanager
    def _client(self, task):
        config = self.settings.read(network=False)
        config["roots"] = task["snapshot"]["roots"]
        self.processing_connection = digest([config.get("openlist_url"), config.get("token")])
        try:
            with self.openlist_factory(config, expected_snapshot=task.get("connection_snapshot") or task.get("connection_identity")) as client:
                actual = client.inspect(config["roots"])
                if actual["fingerprint"] != task.get("connection_identity"):
                    raise AppError("CONNECTION_CHANGED", "OpenList 账号或挂载发生了变化，请核对原任务的存放位置。")
                yield client
        finally:
            self.processing_connection = None

    def _guard(self, task):
        current = self.settings.read(network=False)
        if self.processing_connection != digest([current.get("openlist_url"), current.get("token")]):
            raise AppError("CONNECTION_CHANGED", "操作期间连接设置已更改，文件操作已暂停。")

    def retry(self, task_id):
        with self.lock:
            task = self._task(task_id)
            if task["state"] not in ("failed", "submission_unknown", "recovery_required") and task.get("cleanup_status") != "failed":
                raise AppError("RETRY_UNAVAILABLE", "当前任务无需继续，或应先处理文件信息。", 409)
            for step in task.get("operations", []):
                if step["state"] == "rejected":
                    step["state"] = "planned"
            if task.get("pending_action") == "cleanup":
                task["cleanup_status"] = "queued"
            elif task["state"] != "submission_unknown":
                task["state"] = task.get("resume_state") or ("archiving" if task.get("operations") else "submitting" if task.get("stage") != "new" else "queued")
                if task["state"] == "downloading" and task.get("remote_state") in ("failed", "cancelled"):
                    task["retry_remote"] = True
            task.update(active=task.get("active", False) if task.get("pending_action") == "cleanup" else task["state"] != "completed",
                        next_run_at=self.clock(), failures=0, last_poll_at=None, stagnant_seconds=0,
                        error=None, message="正在核对远端结果后继续。")
            try:
                self._save(task)
            except sqlite3.IntegrityError:
                raise AppError("MAGNET_ACTIVE", "这条磁力已有其他进行中的下载任务。", 409) from None
            return self.public(task)

    def review(self, task_id, body):
        with self.lock:
            task = self._task(task_id)
            if task["state"] != "needs_review" or not task.get("plan"):
                raise AppError("REVIEW_UNAVAILABLE", "整理状态已经更新，请重新打开任务。", 409)
            if any(step["attempts"] for step in task.get("operations", [])):
                raise AppError("RECOVERY_REQUIRED", "上次文件操作需要先核对，不能重新生成整理清单。", 409)
            review = {**(task.get("review") or {}), **{name: body[name] for name in ("video_paths", "video_overrides", "subtitle_bindings", "segment_orders", "suffix", "replace") if name in body}}
            if body.get("replace"):
                if not task["plan"].get("replaceable"):
                    raise AppError("REPLACEMENT_UNAVAILABLE", "这些冲突不能安全备份，请改后缀或保留文件。", 409)
                task["replace_manifest"] = [item["fingerprint"] for item in task["plan"]["conflicts"]]
            else:
                task.pop("replace_manifest", None)
            if "flat_action" in body:
                if body["flat_action"] == "keep":
                    task.update(target_mode="directory", flat_manifest=[])
                elif body["flat_action"] == "collect" and task["plan"].get("flat_can_collect"):
                    task["flat_manifest"] = task["plan"]["flat_manifest"]
                else:
                    raise AppError("COLLECTION_UNAVAILABLE", "请保留旧件，或核对可收拢的最新清单。", 409)
            if "suffix" in body:
                task["work"] = normalize_work({**task["work"], "suffix": body["suffix"]}, task["snapshot"])
            task["quick"] = False
            task.update(review=review, state="scanning", active=True, next_run_at=self.clock(), operations=[], error=None, message="正在按你的选择重新核对文件。")
            self._event(task, "REVIEWED", "已保存正片、季集、分段与字幕的选择。")
            return self.public(self._save(task))

    def rebind(self, task_id):
        """Re-confirm the same OpenList account/mount after mount metadata changes (e.g. modified timestamp)."""
        with self.lock:
            task = self._task(task_id)
            config = self.settings.read(network=False)
            roots = task.get("snapshot", {}).get("roots") or config.get("roots")
            config["roots"] = roots
            prior = task.get("connection_snapshot") or {}
            prior_url = task.get("connection_url") or (task.get("legacy_attestation") or {}).get("base_url")
            if prior_url and prior_url.rstrip("/") != (config.get("openlist_url") or "").rstrip("/"):
                raise AppError("CONNECTION_MISMATCH", "当前 OpenList 地址与原任务不一致，不能直接重新绑定。", 409)
            with self.openlist_factory(config) as client:
                actual = client.inspect(roots)
                prior_account = prior.get("account") or {}
                prior_mount = prior.get("mount") or {}
                actual_account = actual.get("account") or {}
                actual_mount = actual.get("mount") or {}
                if prior_account and (
                    prior_account.get("id") != actual_account.get("id")
                    or prior_account.get("base_path") != actual_account.get("base_path")
                ):
                    raise AppError("CONNECTION_MISMATCH", "当前 OpenList 账号与原任务不一致，不能重新绑定。", 409)
                if prior_mount and (
                    prior_mount.get("id") != actual_mount.get("id")
                    or prior_mount.get("mount_path") != actual_mount.get("mount_path")
                    or prior_mount.get("driver") != actual_mount.get("driver")
                ):
                    raise AppError("CONNECTION_MISMATCH", "当前 PikPak 挂载路径或编号已变更，不能自动重新绑定。", 409)
                for item in task.get("files", []):
                    if item.get("fingerprint") and not same_object(item["fingerprint"], lookup(client, item["target"], roots)):
                        raise AppError("ARCHIVE_UNCONFIRMED", "已归档文件在当前挂载中无法核对，未重新绑定。", 409)
            old_identity = task.get("connection_identity")
            new_identity = actual["fingerprint"]
            task["connection_identity"] = new_identity
            task["connection_snapshot"] = actual
            task["connection_url"] = config.get("openlist_url")
            if (task.get("error") or {}).get("code") in ("CONNECTION_CHANGED", "cloud_connection_changed"):
                task["error"] = None
                if task["state"] in ("failed", "recovery_required"):
                    task["message"] = "已确认当前 OpenList 挂载，点击继续处理可恢复任务。"
            self._event(task, "REBOUND", "已核对并更新当前 OpenList 挂载绑定。")
            with self.store.transaction() as conn:
                for entry in self.store.all("library", conn):
                    if entry.get("task_id") == task["id"] and entry.get("connection_identity") == old_identity:
                        self.store.delete("library", entry["id"], conn)
                        new_key = digest([new_identity, path_key(entry["path"])])
                        self.store.save("library", new_key, {**entry, "connection_identity": new_identity}, conn)
                task["updated_at"] = self.clock()
                task["revision"] = task.get("revision", 0) + 1
                self.store.save("tasks", task["id"], task, conn)
            return self.public(task)

    def skip(self, task_id, body=None):
        with self.lock:
            task = self._task(task_id)
            confirm_unknown = bool((body or {}).get("confirm_unknown"))
            has_attempts = any(step["attempts"] for step in task.get("operations", []))
            remote_stopped = task.get("remote_state") in ("succeeded", "failed", "cancelled", "not_started")
            allow_confirmed = confirm_unknown and (
                task.get("state") == "submission_unknown"
                or (task.get("state") == "failed" and (task.get("error") or {}).get("code") == "DOWNLOAD_STALLED")
            )
            if has_attempts or (not remote_stopped and not allow_confirmed):
                raise AppError("SKIP_UNAVAILABLE", "远端下载或文件操作尚未结束，请先核对状态。", 409)
            task.update(state="skipped", active=False, next_run_at=None, cleanup_status="retained", message="已停止整理，临时文件全部保留。")
            self._event(task, "SKIPPED", "未归档的临时文件保留在网盘。")
            return self.public(self._save(task))

    def hide(self, task_id):
        with self.lock:
            task = self._task(task_id)
            if not self.public(task)["can_hide"]:
                raise AppError("TASK_ACTIVE", "当前任务仍在处理，结束后才能隐藏。", 409)
            task["hidden"] = True
            return self.public(self._save(task))

    def cleanup(self, task_id, body):
        with self.lock:
            task = self._task(task_id)
            if body.get("action", "preview") == "preview":
                with self._client(task) as client:
                    return self.organizer.cleanup_preview(task, client)
            if body.get("action") != "confirm":
                raise AppError("INVALID_CLEANUP_ACTION", "请先查看临时文件，再确认清理。", 422)
            return self.public(self.organizer.confirm_cleanup(task, body))

    def reorder(self, task_id, body):
        with self.lock:
            task = self._task(task_id)
            try:
                with self._client(task) as client:
                    return self.public(self.organizer.prepare_reorder(task, body, client))
            except sqlite3.IntegrityError:
                raise AppError("MAGNET_ACTIVE", "同一资源仍有下载在处理，结束后再调整分段。", 409) from None

    def process(self, task_id):
        with self.lock:
            task = self._task(task_id)
            try:
                with self._client(task) as client:
                    if task.get("pending_action") == "cleanup":
                        self.organizer.cleanup(task, client)
                    elif task.get("pending_action") == "reorder":
                        self.organizer.reorder(task, client)
                    elif task["state"] in ("queued", "submitting"):
                        self._submit(task, client)
                    elif task["state"] == "submission_unknown":
                        self._reconcile(task, client)
                    elif task["state"] == "downloading":
                        self._poll(task, client)
                    elif task["state"] == "scanning":
                        self._scan(task, client)
                    elif task["state"] == "archiving":
                        self.organizer.archive(task, client)
                    else:
                        task["next_run_at"] = None
                        self._save(task)
            except AppError as error:
                self._failure(task, error)
            except Exception:
                self._failure(task, AppError("WORKFLOW_PAUSED", "后台步骤未能完成，已保留现场，请查看任务后继续。", uncertain=True))
            finally:
                self.processing_connection = None
        return True

    def _submit(self, task, client):
        stage, roots = task.get("stage", "new"), task["snapshot"]["roots"]
        if stage == "submit_intent":
            self._reconcile(task, client)
            return
        if stage == "new":
            if lookup(client, task["task_dir"], roots):
                raise AppError("TEMP_DIRECTORY_OCCUPIED", "这笔下载的临时目录意外已存在，未提交下载。")
            self._guard(task)
            task.update(state="submitting", stage="mkdir_intent")
            self._save(task)
            try:
                client.mkdir(task["task_dir"])
            except AppError as error:
                folder = lookup(client, task["task_dir"], roots)
                if folder is None:
                    if not error.uncertain:
                        task["stage"] = "new"
                    raise
        folder = lookup(client, task["task_dir"], roots)
        if not folder or not folder["is_dir"] or folder["is_link"] or client.list(task["task_dir"]):
            raise AppError("TEMP_DIRECTORY_UNCONFIRMED", "下载临时目录未确认为空，未提交磁力。", uncertain=stage == "mkdir_intent")
        task.update(stage="dir_ready", state="submitting")
        self._save(task)
        self._guard(task)
        task["stage"] = "submit_intent"
        self._save(task)
        try:
            remote_id = client.submit(task["task_dir"], self.vault.decrypt(task["encrypted_magnet"]))
        except AppError as error:
            if error.uncertain:
                task.update(state="submission_unknown", remote_state="unknown", next_run_at=self.clock() + 10,
                            error=error.public(), message="正在核对远端是否受理，不会重复提交。")
            else:
                task.update(state="failed", active=False, stage="dir_ready", resume_state="submitting", remote_state="not_started", next_run_at=None,
                            error=error.public(), message=error.message)
            self._event(task, error.code, task["message"])
            self._save(task)
            return
        task.update(state="downloading", remote_id=remote_id, remote_state="running", stage="submitted", next_run_at=self.clock(),
                    failures=0, error=None, message="PikPak 正在下载。")
        self._event(task, "ACCEPTED", "PikPak 已返回下载任务编号。")
        self._save(task)

    def _reconcile(self, task, client):
        found = client.reconcile(task["task_dir"], self.vault.decrypt(task["encrypted_magnet"]))
        if len(found) == 1 and (not task.get("remote_id") or task["remote_id"] == found[0]):
            task.update(state="downloading", remote_id=found[0], stage="submitted", next_run_at=self.clock(), failures=0,
                        error=None, message="已找到原远端任务，继续查看下载进度。")
        else:
            failures = task.get("failures", 0) + 1
            task.update(state="submission_unknown", active=True, remote_state="unknown", failures=failures,
                        next_run_at=self.clock() + min(180, 10 * 2 ** min(failures - 1, 4)) if failures < 6 else None,
                        message="没有找到唯一远端任务，请核对原下载；临时文件已保留。",
                        error={"code": "SUBMISSION_UNKNOWN", "message": "远端受理结果仍不明确，不会重新下单。", "uncertain": True})
        self._save(task)

    def _poll(self, task, client):
        observation, now = client.poll(task["remote_id"]), self.clock()
        state, progress = observation["state"], observation.get("progress")
        if state == "succeeded":
            task.update(state="scanning", remote_state="succeeded", progress=100, failures=0, next_run_at=now, message="下载已完成，正在识别正片与字幕。", error=None)
            self._event(task, "DOWNLOADED", "远端明确报告下载成功。")
        elif state in ("failed", "cancelled"):
            if task.pop("retry_remote", False):
                folder = lookup(client, task["task_dir"], task["snapshot"]["roots"])
                if folder is None or folder["is_dir"] and not folder["is_link"] and not client.list(task["task_dir"]):
                    task.update(state="submitting", remote_id=None, remote_state="not_started", stage="dir_ready" if folder else "new", next_run_at=now, progress=None)
                else:
                    task.update(state="failed", active=False, remote_state=state, next_run_at=None, resume_state="downloading",
                                message="旧下载已停止，但临时目录有残留；清理或保留后再决定是否下载。", error={"code": "RESIDUAL_PRESENT", "message": "未重复提交旧下载。"})
            else:
                code = observation.get("code")
                message = observation.get("message") or {
                    "INSUFFICIENT_SPACE": "PikPak 空间不足，请腾出空间后继续。",
                    "cloud_space": "PikPak 空间不足，请腾出空间后继续。",
                    "OFFLINE_QUOTA": "PikPak 离线额度不足。",
                    "offline_quota": "PikPak 离线额度或并发任务已达上限。",
                    "DEAD_TORRENT": "资源没有可用来源，请选择其他版本。",
                    "dead_torrent": "PikPak 没有找到可用资源，请选择其他版本。",
                    "cloud_auth": "OpenList 或 PikPak 登录已过期，请更新连接凭据。",
                    "cloud_permission": "OpenList 拒绝访问，请检查当前账号权限。",
                }.get(code, "PikPak 下载失败或已取消，临时文件保留。")
                task.update(state="failed", active=False, remote_state=state, progress=progress, next_run_at=None, resume_state="downloading",
                            error={"code": code or "REMOTE_DOWNLOAD_FAILED", "message": message}, message=message)
        elif state != "running":
            task.update(state="submission_unknown", remote_state="unknown", active=True, next_run_at=now + 10, last_poll_at=None, stagnant_seconds=0,
                        message="远端任务记录不可用，正在核对原下载。", error={"code": "REMOTE_TASK_UNKNOWN", "message": "未将进度或临时文件视为下载完成。"})
        else:
            previous, last = task.get("progress"), task.get("last_poll_at")
            advanced = progress is not None and (previous is None or progress > previous)
            gap = now - last if last is not None else 0
            if advanced:
                stagnant = 0
            elif last is None:
                stagnant = task.get("stagnant_seconds", 0)
            else:
                # Normal polling jitter (>20s under multi-task load) accumulates instead of
                # resetting to zero; huge gaps (e.g. PC sleep/restart) preserve progress without
                # falsely tripping stalled on the very first wake poll.
                stagnant = task.get("stagnant_seconds", 0) + (gap if 0 < gap <= 120 else 0)
            stalled = stagnant >= task["snapshot"].get("stalled_minutes", 120) * 60
            next_progress = previous if progress is None else (max(previous, progress) if previous is not None else progress)
            task.update(progress=next_progress,
                        last_poll_at=None if stalled else now,
                        stagnant_seconds=0 if stalled else stagnant, failures=0,
                        remote_state="running", next_run_at=None if stalled else now + 10,
                        state="failed" if stalled else "downloading", resume_state="downloading", active=True,
                        message="下载长时间没有进展，请先在 OpenList/PikPak 核对或取消原任务，再继续或结束整理。" if stalled else "PikPak 正在下载。",
                        error={"code": "DOWNLOAD_STALLED", "message": "原远端任务可能仍在运行，确认停止后可在更多操作中结束整理。"} if stalled else None)
        self._save(task)

    def _scan(self, task, client):
        plan = self.organizer.plan(task, client)
        if plan["code"] == "NO_VALID_VIDEO" and not plan["sources"] and task.get("empty_scans", 0) < 6:
            task.update(empty_scans=task.get("empty_scans", 0) + 1, next_run_at=self.clock() + 10,
                        message="下载成功但文件还未出现在列表中，稍后继续读取。")
            self._save(task)
            return
        selected = [item for item in plan["candidates"] if item["selected"]]
        if task.get("quick") and plan["state"] == "ready" and (len(selected) != 1 or selected[0]["part"] is not None):
            plan.update(state="needs_review", code="QUICK_MEDIA_REVIEW", message="快捷下载发现多视频或分段，请核对后整理。", moves=[])
        task.update(plan=plan, state="archiving" if plan["state"] == "ready" else plan["state"],
                    active=plan["state"] != "failed", next_run_at=self.clock() if plan["state"] == "ready" else None,
                    message=plan["message"] or "正在整理视频和配套字幕。", resume_state="scanning",
                    error={"code": plan["code"], "message": plan["message"]} if plan["code"] else None, operations=[])
        self._save(task)

    def _failure(self, task, error):
        failures = task.get("failures", 0) + 1
        previous = task["state"]
        task.update(error=error.public(), message=error.message, failures=failures, next_run_at=None, last_poll_at=None, stagnant_seconds=0)
        if task.get("pending_action") == "cleanup":
            if not any(step["attempts"] for step in task.get("operations", [])) and error.code in ("CLEANUP_CHANGED", "ARCHIVE_UNCONFIRMED", "REMOTE_NOT_STOPPED"):
                task.update(pending_action=None, cleanup_preview=None, operations=[], cleanup_status="pending",
                            state=task.get("cleanup_previous_state", "completed"))
            else:
                task.update(cleanup_status="failed", state=task.get("cleanup_previous_state", "completed"))
        elif task.get("pending_action") == "reorder":
            if not any(step["attempts"] for step in task.get("operations", [])) and error.code in ("TARGET_CHANGED", "SOURCE_CHANGED"):
                task.update(state="completed", active=False, pending_action=None, pending_reorder=None,
                            message="分段文件有变化，未调整顺序；请重新核对文件。")
            else:
                task.update(state="recovery_required", resume_state="archiving")
        elif task.get("stage") == "submit_intent" or previous == "submission_unknown":
            task.update(state="submission_unknown", active=True, remote_state="unknown")
            if error.retryable and failures < 6:
                task["next_run_at"] = self.clock() + min(180, 10 * 2 ** min(failures, 4))
        elif previous == "archiving" and error.code in ("TARGET_CHANGED", "SOURCE_CHANGED") and not any(step["attempts"] for step in task.get("operations", [])):
            task.update(state="scanning", plan=None, review=None, operations=[], next_run_at=self.clock())
        elif previous == "archiving" or error.uncertain:
            task.update(state="recovery_required", resume_state=previous)
        elif error.retryable and failures < 6:
            task["next_run_at"] = self.clock() + min(180, 10 * 2 ** min(failures, 4))
        else:
            task.update(state="failed", resume_state=previous)
            if task.get("remote_state") in ("failed", "cancelled", "succeeded", "not_started"):
                task["active"] = False
        self._event(task, error.code, error.message)
        self._save(task)
