"""Persistent subtitle jobs, independent of a video's completed download."""

from __future__ import annotations

import base64
import binascii
import threading
import time
from posixpath import basename, dirname, splitext
from uuid import uuid4

from .domain import canonical_path, entry_fingerprint, same_object
from .errors import AppError
from .integrations.openlist import OpenList, gcid
from .integrations.subtitlecat import (EXTENSIONS, LANGUAGES, SubtitleCat, automatic_choice, existing_subtitle,
                                      normalize_subtitle, subtitle_target)
from .store import digest


UNCERTAIN_STATES = {"staging", "uploading", "upload_unknown", "publishing", "publish_unknown", "uploaded_unverified"}
FINISHED_STATES = {"saved", "existing", "needs_review", "failed", "upload_unknown", "publish_unknown", "uploaded_unverified"}


class SubtitleService:
    def __init__(self, store, settings, openlist_factory=OpenList, source=None, clock=time.time, workflow_lock=None):
        self.store, self.settings, self.vault = store, settings, settings.vault
        self.openlist_factory, self.source, self.clock = openlist_factory, source or SubtitleCat(), clock
        self.lock = threading.RLock()
        self.workflow_lock = workflow_lock or threading.RLock()
        self.job_locks = {}
        self.stopped = False

    def close(self):
        self.stopped = True

    def _lock(self, identifier):
        with self.lock:
            return self.job_locks.setdefault(identifier, threading.RLock())

    @staticmethod
    def public(job):
        result = {key: value for key, value in job.items() if key not in {"encrypted_content", "video_fingerprint", "stage_fingerprint", "saved_fingerprint", "expected_hash", "work"}}
        result["candidates"] = [{key: value for key, value in candidate.items() if key not in {"asset", "encrypted_content"}} for candidate in job.get("candidates", [])]
        result["can_download"] = bool(job.get("encrypted_content") or job.get("candidates"))
        result["can_reset"] = (
            job.get("state") in {"upload_unknown", "publish_unknown", "uploaded_unverified", "staged", "needs_review"}
            and bool(job.get("stage_path"))
            and not job.get("async_task_ids")
        )
        return result

    def _task(self, task_id):
        task = self.store.get("tasks", task_id)
        if not task:
            raise AppError("TASK_MISSING", "任务不存在。", 404)
        if task.get("state") != "completed":
            raise AppError("SUBTITLE_AFTER_ARCHIVE", "视频归档完成后即可为它添加字幕。", 409)
        return task

    def _assert_task_ready(self, task_id):
        task = self._task(task_id)
        if task.get("pending_action") == "reorder":
            raise AppError("SUBTITLE_VIDEO_BUSY", "视频正在整理，完成后再继续保存字幕。", 409)
        return task

    def _config(self, task):
        config = self.settings.read(network=False)
        config["roots"] = task.get("snapshot", {}).get("roots") or config.get("roots")
        return config

    def _remote(self, task):
        return self.openlist_factory(self._config(task), expected_snapshot=task.get("connection_snapshot") or task.get("connection_identity"))

    def _language(self, task, language=None):
        value = language or task.get("snapshot", {}).get("subtitle_language") or self.settings.read(network=False).get("subtitle_language", "zh-CN")
        if value not in LANGUAGES:
            raise AppError("SUBTITLE_LANGUAGE", "请选择简体中文、繁体中文、英文或日文字幕。", 422)
        return value

    def _ensure(self, task, language, video_path=None, *, automatic=False):
        created = []
        for file in task.get("files", []):
            path = file.get("target") or file.get("path")
            if file.get("kind") != "video" or not path or (video_path and path != video_path):
                continue
            identifier = digest([task["id"], path, language])[:32]
            job = next((job for job in self.store.all("subtitle_jobs") if job.get("task_id") == task["id"]
                        and job.get("video_path") == path and job.get("language") == language), None)
            if not job:
                if self.store.get("subtitle_jobs", identifier) is not None:
                    identifier = str(uuid4())
                work = {**task.get("work", {})}
                for key in ("season", "episode", "part"):
                    if file.get(key) is not None:
                        work[key] = file[key]
                now = self.clock()
                job = {
                    "id": identifier, "task_id": task["id"], "video_path": path, "source_path": file.get("source") or path,
                    "work": work, "video_fingerprint": file.get("fingerprint"), "language": language,
                    "state": "queued" if automatic else "idle", "automatic": bool(automatic), "candidates": [],
                    "created_at": now, "updated_at": now, "message": "归档后会查找匹配字幕" if automatic else "可以查找字幕，或直接上传本机字幕", "events": [],
                }
                self.store.save("subtitle_jobs", identifier, job)
            created.append(job)
        if video_path and not created:
            raise AppError("SUBTITLE_VIDEO_MISSING", "所选视频不在这笔任务的归档记录里。", 404)
        return created

    def _save(self, job, **changes):
        job.update(changes)
        job["updated_at"] = self.clock()
        self.store.save("subtitle_jobs", job["id"], job)
        return job

    def _event(self, job, message):
        events = list(job.get("events", []))
        events.append({"at": self.clock(), "message": message})
        self._save(job, events=events[-30:], message=message)

    def _video(self, remote, job, *, establish=False):
        entries = remote.list(dirname(job["video_path"]))
        exact = [entry for entry in entries if entry["path"] == job["video_path"] and not entry.get("is_dir") and not entry.get("is_link")]
        if len(exact) != 1:
            raise AppError("SUBTITLE_VIDEO_CHANGED", "归档视频已找不到或发生变化，未上传字幕。", 409)
        current = exact[0]
        expected = job.get("video_fingerprint")
        if expected is None and establish:
            expected = entry_fingerprint(current)
            if not same_object(expected, current):
                raise AppError("SUBTITLE_VIDEO_UNKNOWN", "OpenList 未返回可核对的视频信息，请下载字幕后用网盘客户端保存。", 409)
            self._save(job, video_fingerprint=expected)
        if expected is None or not same_object(expected, current):
            raise AppError("SUBTITLE_VIDEO_CHANGED", "视频已变化，未向它添加字幕；可以下载字幕到本机。", 409)
        return current, entries

    def list(self, task_id, language=None):
        with self.workflow_lock:
            task = self._task(task_id)
            language = self._language(task, language)
            automatic = bool(task.get("subtitle_auto_search") or task.get("snapshot", {}).get("subtitle_auto_search"))
            self._ensure(task, language, automatic=automatic and language == self._language(task))
            items = [self.public(job) for job in self.store.all("subtitle_jobs") if job.get("task_id") == task_id and job.get("language") == language]
        return {"language": language, "items": sorted(items, key=lambda item: item["video_path"])}

    def search(self, task_id, body=None):
        body = body or {}
        with self.workflow_lock:
            task = self._assert_task_ready(task_id)
            language = self._language(task, body.get("language"))
            jobs = self._ensure(task, language, body.get("video_path"))
        for initial in jobs:
            with self._lock(initial["id"]):
                with self.workflow_lock:
                    task = self._assert_task_ready(task_id)
                    job = self.store.get("subtitle_jobs", initial["id"])
                if job["state"] in UNCERTAIN_STATES:
                    raise AppError("SUBTITLE_UPLOAD_PENDING", "先检查上次上传，再选择新的字幕。", 409, details=self.public(job))
                if body.get("local_only"):
                    self._save(job, state="ready", candidates=[], automatic=False, error=None, message="选择本机的 SRT、ASS 或 VTT 字幕")
                    continue
                self._search_one(task, job, query=body.get("query"), manual=True)
        return self.list(task_id, language)

    def _search_one(self, task, job, *, query=None, manual=False):
        self._save(job, state="searching", error=None, message="正在查找这个视频的字幕", search_query=query,
                   automatic=False if manual else job.get("automatic", False))
        try:
            with self._remote(task) as remote:
                _, entries = self._video(remote, job, establish=manual)
                present = existing_subtitle(job["video_path"], job["language"], entries)
                if present:
                    self._save(job, state="existing", target=present, error=None, message="这个版本已有所选语言的字幕")
                    return
            candidates = self.source.search(work=job["work"], source_path=job["source_path"], video_path=job["video_path"],
                                            language=job["language"], proxy=self.settings.read().get("proxy"), query=query)
            self._save(job, state="ready", candidates=candidates, error=None, message="选择一条字幕保存" if candidates else "没有匹配字幕，可以上传本机字幕")
            self._event(job, f"找到 {len(candidates)} 条匹配字幕")
        except AppError as error:
            self._save(job, state="needs_review", error=error.public(), message=error.message)
            if manual:
                raise

    def _get_job(self, task_id, job_id):
        job = self.store.get("subtitle_jobs", job_id)
        if not job or job.get("task_id") != task_id:
            raise AppError("SUBTITLE_JOB_MISSING", "字幕任务不存在，请重新打开任务。", 404)
        return job

    def _content(self, job, body):
        local_file = body.get("local_file")
        if local_file:
            name = local_file.get("name", "")
            extension = splitext(name)[1].lower()
            if not isinstance(name, str) or "/" in name or "\\" in name or extension not in EXTENSIONS:
                raise AppError("SUBTITLE_FORMAT", "请选择 SRT、ASS 或 VTT 字幕文件。", 422)
            encoded = local_file.get("content_b64", "")
            if not isinstance(encoded, str) or len(encoded) > 1400000:
                raise AppError("SUBTITLE_SIZE", "字幕文件不能超过 1 MiB。", 422)
            try:
                content = base64.b64decode(encoded, validate=True)
            except (binascii.Error, ValueError):
                raise AppError("SUBTITLE_CONTENT", "无法读取上传的字幕文件。", 422) from None
            return normalize_subtitle(content, extension, job["language"]), extension, None
        candidate_id = body.get("candidate_id") or job.get("selected_candidate_id")
        if job.get("encrypted_content") and (not candidate_id or candidate_id == job.get("selected_candidate_id")):
            content = base64.b64decode(self.vault.decrypt(job["encrypted_content"]))
            return content, job["extension"], job.get("selected_candidate_id")
        candidate = next((candidate for candidate in job.get("candidates", []) if candidate["id"] == candidate_id), None)
        if not candidate:
            raise AppError("SUBTITLE_SELECT", "请选择一条字幕，或上传本机字幕。", 422)
        content = self.source.download(candidate, language=job["language"], proxy=self.settings.read().get("proxy"))
        return normalize_subtitle(content, candidate.get("extension", ".srt"), job["language"]), candidate.get("extension", ".srt"), candidate_id

    def download(self, task_id, job_id, body=None):
        with self._lock(job_id):
            with self.workflow_lock:
                self._task(task_id)
                job = self._get_job(task_id, job_id)
            content, extension, _ = self._content(job, body or {})
        return content, basename(subtitle_target(job["video_path"], job["language"], extension))

    def apply(self, task_id, job_id, body=None):
        body = body or {}
        with self._lock(job_id):
            with self.workflow_lock:
                task = self._assert_task_ready(task_id)
                job = self._get_job(task_id, job_id)
                if job["state"] in {"saved", "existing"}:
                    return self.public(job)
            if job["state"] in UNCERTAIN_STATES:
                self.check(task_id, job_id)
                job = self._get_job(task_id, job_id)
                if job["state"] in {"saved", "existing"}:
                    return self.public(job)
                if job.get("legacy") and (body.get("local_file") or body.get("candidate_id")) and job.get("stage_path"):
                    # Legacy uploads did not retain the downloaded bytes. Selecting the
                    # same file now supplies the evidence needed to reuse its staged copy.
                    content, extension, candidate_id = self._content(job, body)
                    with self._remote(task) as remote:
                        staged = next((entry for entry in remote.list(job["stage_dir"]) if entry["path"] == job["stage_path"]), None)
                    if staged and staged.get("size") == len(content) and staged.get("content_hash") == gcid(content):
                        with self.workflow_lock:
                            task = self._assert_task_ready(task_id)
                            self._save(job, state="staged", extension=extension, target=subtitle_target(job["video_path"], job["language"], extension),
                                       selected_candidate_id=candidate_id, expected_hash=gcid(content), expected_size=len(content),
                                       encrypted_content=self.vault.encrypt(base64.b64encode(content).decode()), stage_fingerprint=entry_fingerprint(staged))
                if job["state"] != "staged":
                    raise AppError("SUBTITLE_UPLOAD_PENDING", job.get("message") or "上次上传结果还未确认。", 409, details=self.public(job))
            content, extension, candidate_id = self._content(job, body)
            target = subtitle_target(job["video_path"], job["language"], extension)
            content_hash = gcid(content)
            if job.get("state") == "needs_review" and job.get("stage_path") and not job.get("stage_fingerprint"):
                for field in ("stage_dir", "stage_path", "stage_fingerprint", "expected_hash", "expected_size"):
                    job.pop(field, None)
            if job.get("stage_path") and job.get("expected_hash") != content_hash:
                raise AppError("SUBTITLE_STAGED_DIFFERENT", "上次已暂存另一份字幕，请继续保存同一份，或先重置上次上传记录。", 409)
            if job.get("state") != "staged":
                self._save(job, extension=extension, target=target, selected_candidate_id=candidate_id, expected_hash=content_hash,
                           expected_size=len(content), encrypted_content=self.vault.encrypt(base64.b64encode(content).decode()))
            try:
                with self._remote(task) as remote:
                    _, entries = self._video(remote, job, establish=not job.get("automatic"))
                    present = existing_subtitle(job["video_path"], job["language"], entries)
                    if present:
                        self._save(job, state="existing", target=present, error=None, message="这个版本已有字幕，已保留现有文件")
                        return self.public(job)
                    if job.get("state") != "staged":
                        stage_dir = canonical_path(self._config(task)["roots"]["temp"].rstrip("/") + "/" + uuid4().hex)
                        stage_path = stage_dir + "/" + basename(target)
                        with self.workflow_lock:
                            task = self._assert_task_ready(task_id)
                            self._save(job, state="staging", error=None, stage_dir=stage_dir, stage_path=stage_path, message="正在准备字幕暂存目录")
                        remote.mkdir(stage_dir)
                        self._save(job, state="uploading", message="正在上传字幕", upload_started_at=self.clock())
                        remote.upload(stage_path, content)
                        staged = self._wait_stage(remote, job)
                        self._save(job, state="staged", stage_fingerprint=entry_fingerprint(staged), message="字幕已上传，正在保存到视频旁")
                    self._publish(remote, job)
                self._event(job, "字幕已保存到视频旁")
            except AppError as error:
                previous = job.get("state")
                unknown = previous in {"uploading", "staging", "publishing"} or error.uncertain
                state = "publish_unknown" if previous == "publishing" else "upload_unknown" if unknown else "needs_review"
                if state == "needs_review" and (previous not in {"staged", "uploading", "staging", "publishing"} or error.code == "SUBTITLE_STAGE_CHANGED"):
                    for field in ("stage_dir", "stage_path", "stage_fingerprint", "expected_hash", "expected_size"):
                        job.pop(field, None)
                self._save(job, state=state, error=error.public(), message=error.message,
                           async_task_ids=list(getattr(error, "task_ids", ())))
                raise
            return self.public(job)

    @staticmethod
    def _matching_uploaded(entry, job):
        return entry and not entry.get("is_dir") and not entry.get("is_link") and entry.get("size") == job.get("expected_size") and entry.get("content_hash") == job.get("expected_hash")

    def _wait_stage(self, remote, job):
        for delay in (0, 0.5, 1, 2):
            if delay:
                time.sleep(delay)
            entry = next((entry for entry in remote.list(job["stage_dir"]) if entry["path"] == job["stage_path"]), None)
            if self._matching_uploaded(entry, job):
                return entry
            if entry and entry.get("content_hash") and not self._matching_uploaded(entry, job):
                raise AppError("SUBTITLE_UPLOAD_CHANGED", "暂存字幕的大小或内容与上传的不一致，已停止保存。", 409, uncertain=True)
        raise AppError("SUBTITLE_UPLOAD_NOT_VISIBLE", "上传已返回，但网盘还未显示字幕内容；请检查上次上传。", 409, uncertain=True)

    def _publish(self, remote, job):
        _, entries = self._video(remote, job)
        if existing_subtitle(job["video_path"], job["language"], entries):
            raise AppError("SUBTITLE_EXISTS", "视频旁已有字幕，已保留现有文件。", 409)
        staged = next((entry for entry in remote.list(job["stage_dir"]) if entry["path"] == job["stage_path"]), None)
        if not self._matching_uploaded(staged, job) or (job.get("stage_fingerprint") and not same_object(job["stage_fingerprint"], staged)):
            raise AppError("SUBTITLE_STAGE_CHANGED", "暂存字幕已经变化，未继续移动。", 409)
        with self.workflow_lock:
            self._assert_task_ready(job["task_id"])
            self._save(job, state="publishing", publish_started_at=self.clock(), message="正在将字幕放到视频旁")
        remote.move(job["stage_path"], job["target"], expected=entry_fingerprint(staged))
        _, entries = self._video(remote, job)
        saved = next((entry for entry in entries if entry["path"] == job["target"]), None)
        source_remains = any(entry["path"] == job["stage_path"] for entry in remote.list(job["stage_dir"]))
        if not self._matching_uploaded(saved, job) or not same_object(staged, saved) or source_remains:
            raise AppError("SUBTITLE_PUBLISH_UNVERIFIED", "字幕保存结果还未确认，请检查上次上传。", 409, uncertain=True)
        self._record_saved(job, saved, "字幕已保存到视频旁")

    def _record_saved(self, job, entry, message):
        """Commit the subtitle and its video association together for later reordering."""
        with self.workflow_lock:
            with self.store.transaction() as conn:
                task = self.store.get("tasks", job["task_id"], conn=conn)
                if not task or task.get("state") != "completed" or task.get("pending_action") == "reorder":
                    raise AppError("SUBTITLE_VIDEO_BUSY", "视频正在整理，完成后再继续保存字幕。", 409)
                video = next((file for file in task.get("files", []) if file.get("kind") == "video"
                              and (file.get("target") or file.get("path")) == job["video_path"]), None)
                if not video:
                    raise AppError("SUBTITLE_VIDEO_CHANGED", "视频归档记录已变化，请重新打开任务。", 409)
                fingerprint = entry_fingerprint(entry)
                tracked = {"source": job["stage_path"], "target": job["target"], "kind": "subtitle",
                           "video_source": video.get("source"), "fingerprint": fingerprint,
                           **{key: video[key] for key in ("season", "episode", "part") if video.get(key) is not None}}
                files = list(task.get("files", []))
                prior = next((file for file in files if file.get("target") == job["target"]), None)
                if prior:
                    prior.update(tracked)
                else:
                    files.append(tracked)
                task.update(files=files, updated_at=self.clock(), revision=task.get("revision", 0) + 1)
                job.update(state="saved", saved_fingerprint=fingerprint, saved_at=self.clock(), updated_at=self.clock(), message=message, error=None)
                self.store.save("tasks", task["id"], task, conn)
                self.store.save("subtitle_jobs", job["id"], job, conn)

    def check(self, task_id, job_id):
        with self._lock(job_id):
            with self.workflow_lock:
                task = self._assert_task_ready(task_id)
                job = self._get_job(task_id, job_id)
                if job.get("state") in {"saved", "existing"} or not job.get("stage_path"):
                    return self.public(job)
            with self._remote(task) as remote:
                _, entries = self._video(remote, job)
                target = next((entry for entry in entries if entry["path"] == job.get("target")), None)
                try:
                    stage_entries = remote.list(job["stage_dir"])
                except AppError as error:
                    if getattr(error, "http_status", None) == 404:
                        stage_entries = []
                    else:
                        raise
                staged = next((entry for entry in stage_entries if entry["path"] == job["stage_path"]), None)
                if target:
                    if job.get("legacy") and not job.get("expected_hash") and existing_subtitle(job["video_path"], job["language"], entries) == job.get("target"):
                        self._save(job, state="existing", message="已确认视频旁有字幕，现有文件会保留", error=None)
                    elif self._matching_uploaded(target, job) and staged is None and (not job.get("stage_fingerprint") or same_object(job["stage_fingerprint"], target)):
                        self._record_saved(job, target, "已确认字幕保存完成")
                    else:
                        self._save(job, state="needs_review", message="视频旁已有文件，但无法确认是这次上传的字幕；已保留现场")
                elif self._matching_uploaded(staged, job):
                    if job.get("async_task_ids"):
                        self._save(job, state="publish_unknown", message="OpenList 转存任务尚未确认，请先在 OpenList 检查")
                    else:
                        self._save(job, state="staged", error=None, stage_fingerprint=entry_fingerprint(staged), message="已确认暂存字幕，继续保存会直接移动它")
                elif staged:
                    self._save(job, state="uploaded_unverified", message="暂存字幕可见，但网盘未返回匹配的内容指纹；可以下载到本机保存")
                else:
                    self._save(job, state="upload_unknown", message="网盘未找到上次上传的字幕；没有自动重传，可以下载到本机或重置后重试")
            return self.public(job)

    def reset(self, task_id, job_id):
        """Clear a stalled/unconfirmed upload record after verifying the cloud state."""
        with self._lock(job_id):
            with self.workflow_lock:
                task = self._assert_task_ready(task_id)
                job = self._get_job(task_id, job_id)
                if job.get("state") in {"saved", "existing"}:
                    return self.public(job)
                if job.get("state") in {"staging", "uploading", "publishing"}:
                    raise AppError("SUBTITLE_UPLOAD_BUSY", "字幕正在上传或保存中，请稍后再试。", 409)
                if job.get("async_task_ids"):
                    raise AppError("SUBTITLE_ASYNC_PENDING", "OpenList 存在未确认的转存任务，请先在 OpenList 核对。", 409)
            if job.get("stage_path"):
                with self._remote(task) as remote:
                    _, entries = self._video(remote, job)
                    target = next((entry for entry in entries if entry["path"] == job.get("target")), None)
                    try:
                        stage_entries = remote.list(job["stage_dir"])
                    except AppError as error:
                        if getattr(error, "http_status", None) == 404:
                            stage_entries = []
                        else:
                            raise
                    staged = next((entry for entry in stage_entries if entry["path"] == job["stage_path"]), None)
                    if target:
                        if self._matching_uploaded(target, job) and staged is None:
                            self._record_saved(job, target, "已确认字幕保存完成")
                            return self.public(job)
                        self._save(job, state="needs_review", message="视频旁已有同名文件，已保留现场")
                        return self.public(job)
                    if job.get("state") in {"upload_unknown", "publish_unknown"} and self._matching_uploaded(staged, job):
                        self._save(job, state="staged", error=None, stage_fingerprint=entry_fingerprint(staged),
                                   message="已发现上次暂存的字幕，可直接继续保存到视频旁")
                        return self.public(job)
            for field in (
                "stage_dir", "stage_path", "stage_fingerprint", "expected_hash",
                "expected_size", "encrypted_content", "selected_candidate_id",
                "async_task_ids", "target", "extension",
            ):
                job.pop(field, None)
            next_state = "ready" if job.get("candidates") else "idle"
            self._save(job, state=next_state, error=None, automatic=False,
                       message="已重置上次上传记录，可以重新选择字幕或上传本机字幕")
            self._event(job, "已重置未完成的字幕上传记录")
            return self.public(job)

    def tick(self):
        if self.stopped:
            return
        with self.workflow_lock:
            for task in self.store.all("tasks"):
                if task.get("state") != "completed" or task.get("pending_action") == "reorder" or not (
                    task.get("subtitle_auto_search") or task.get("snapshot", {}).get("subtitle_auto_search")
                ):
                    continue
                self._ensure(task, self._language(task), automatic=True)
        for initial in self.store.all("subtitle_jobs"):
            if not initial.get("automatic") or initial.get("state") in FINISHED_STATES or initial.get("state") == "idle":
                continue
            if not self._lock(initial["id"]).acquire(blocking=False):
                continue
            try:
                job = self.store.get("subtitle_jobs", initial["id"])
                with self.workflow_lock:
                    task = self.store.get("tasks", job["task_id"])
                    if not task or task.get("state") != "completed" or task.get("pending_action") == "reorder":
                        continue
                if job["state"] in {"queued", "searching"}:
                    self._search_one(task, job)
                    job = self.store.get("subtitle_jobs", job["id"])
                if job["state"] == "ready":
                    candidate = automatic_choice(job.get("candidates", []), job["language"])
                    if candidate:
                        self.apply(task["id"], job["id"], {"candidate_id": candidate["id"]})
                    else:
                        self._save(job, state="needs_review", message="没有可自动选用的字幕，可以手动选择或上传本机字幕")
                elif job["state"] == "staged":
                    self.apply(task["id"], job["id"], {})
                elif job["state"] in UNCERTAIN_STATES:
                    self.check(task["id"], job["id"])
            except AppError as error:
                latest = self.store.get("subtitle_jobs", initial["id"])
                if latest and latest["state"] not in FINISHED_STATES:
                    self._save(latest, state="needs_review", message=error.message, error=error.public())
            finally:
                self._lock(initial["id"]).release()
            return
