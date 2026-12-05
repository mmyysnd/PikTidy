"""Plan cloud file changes, then journal and reconcile each remote operation."""
from __future__ import annotations

import copy
import re
from pathlib import PurePosixPath
from uuid import uuid4

from .domain import (NAMING_DEFAULTS, SUBTITLE_EXTENSIONS, VIDEO_EXTENSIONS, build_plan, canonical_path, code_regex,
                     entry_fingerprint, is_under, join_path, path_key, same_object, subtitle_suffix, text_key, work_stem)
from .errors import AppError
from .store import digest


SUBTITLE_PENDING_STATES = {"staging", "uploading", "upload_unknown", "publishing", "publish_unknown", "uploaded_unverified", "staged"}


def root_for(path, roots):
    matches = [root for root in roots.values() if root and is_under(path, root, True)]
    if len(matches) != 1:
        raise AppError("PATH_OUTSIDE_ROOT", "文件不在这笔任务的存放目录中。")
    return matches[0]


def lookup(client, path, roots, cache=None, *, refresh=True):
    path = canonical_path(path)
    root = root_for(path, roots)
    if path == root:
        return {"path": root, "is_dir": True, "is_link": False, "size": None}
    cache = {} if cache is None else cache
    parent = root
    for name in path[len(root.rstrip("/")) + 1:].split("/"):
        if parent not in cache:
            cache[parent] = client.list(parent, refresh=refresh)
        child = join_path(parent, name)
        matches = [entry for entry in cache[parent] if path_key(entry["path"]) == path_key(child)]
        if not matches:
            return None
        if len(matches) != 1 or matches[0]["path"] != child:
            raise AppError("PATH_CONFLICT", "目录中存在无法区分的同名路径，请先在 OpenList 中调整名称。")
        entry = matches[0]
        if child != path and (not entry["is_dir"] or entry.get("is_link")):
            raise AppError("PATH_CONFLICT", "存放位置的父路径不是普通目录。")
        parent = child
    return entry_fingerprint(entry)


def scan_tree(client, path, roots):
    folder = lookup(client, path, roots)
    if folder is None:
        return []
    if not folder["is_dir"] or folder["is_link"]:
        raise AppError("INVALID_TASK_DIRECTORY", "下载临时目录已经变动，请在 OpenList 中核对。")
    pending, result, visited = [(path, 0)], [], set()
    while pending:
        parent, depth = pending.pop()
        if depth > 48 or len(visited) >= 10000:
            raise AppError("SCAN_TOO_LARGE", "目录层级或数量过多，未进行任何整理。")
        if path_key(parent) in visited:
            raise AppError("INCOMPLETE_SCAN", "目录列表包含循环或别名，未进行整理。")
        visited.add(path_key(parent))
        keys = set()
        for raw in client.list(parent):
            entry = entry_fingerprint(raw)
            key = path_key(entry["path"])
            if str(PurePosixPath(entry["path"]).parent) != parent or key in keys:
                raise AppError("INCOMPLETE_SCAN", "目录返回了重复或越界条目，未进行整理。")
            keys.add(key)
            result.append(entry)
            if entry["is_dir"] and not entry["is_link"]:
                pending.append((entry["path"], depth + 1))
            if len(result) > 50000:
                raise AppError("SCAN_TOO_LARGE", "文件数量超过本次整理范围，未移动或删除文件。")
    return sorted(result, key=lambda item: item["path"])


def discover_flat(work, entries, snapshot):
    """Find exact identifiable flat files and only their known subtitle companions."""
    core = text_key(work_stem(work, snapshot.get("naming", NAMING_DEFAULTS).get(work["category"])))
    default = text_key(work_stem(work))
    strong = bool(work.get("code") or work.get("year") or work.get("metadata_id"))
    videos, companions, safe = [], [], strong
    for raw in entries:
        entry = entry_fingerprint(raw)
        filename = PurePosixPath(entry["path"])
        if entry["is_dir"] or entry["is_link"] or filename.suffix.lower() not in VIDEO_EXTENSIONS:
            continue
        stem = text_key(filename.stem)
        tails = [stem[len(base):] for base in (core, default) if stem.startswith(base)]
        if work.get("code"):
            pattern = code_regex(work["code"])
            code = pattern.match(stem) if pattern else None
            if code:
                tails.append(stem[code.end():])
        matched = False
        for tail in tails:
            if work["category"] == "tv":
                episode = re.match(r"[ ._-]+s(\d{1,3})[ ._-]*e(\d{1,3})", tail)
                if not episode or (work.get("season") is not None and int(episode[1]) != work["season"]) or (work.get("episode") is not None and int(episode[2]) != work["episode"]):
                    continue
                tail = tail[episode.end():]
            if re.fullmatch(r"(?: - (?:\[[^\[\]]{1,30}\]){1,3})?(?:-part[1-9]\d?)?", tail):
                matched = True
                break
        if matched:
            videos.append({**entry, "kind": "video"})
            safe &= same_object(entry, entry)
    for video in videos:
        video_stem = text_key(PurePosixPath(video["path"]).stem)
        for raw in entries:
            entry = entry_fingerprint(raw)
            name = PurePosixPath(entry["path"])
            if entry["is_dir"] or name.suffix.lower() not in SUBTITLE_EXTENSIONS | {".idx", ".ssa"}:
                continue
            stem = text_key(name.stem)
            if stem != video_stem and not stem.startswith(video_stem + "."):
                continue
            unsigned, _suffix = subtitle_suffix(name.stem)
            if text_key(unsigned) != video_stem or entry["is_link"] or name.suffix.lower() in (".idx", ".ssa") or not same_object(entry, entry):
                safe = False
                continue
            companions.append({**entry, "kind": "subtitle", "video_source": video["path"]})
    ordered = sorted({item["path"]: item for item in [*videos, *companions]}.values(), key=lambda item: item["path"])
    return {"safe": bool(videos) and safe, "entries": ordered,
            "candidates": [{"path": item["path"], "kind": item["kind"], "video_source": item.get("video_source")} for item in ordered]}


def archived_groups(task):
    grouped = {}
    for video in task.get("files", []):
        if video.get("kind") != "video":
            continue
        part = video.get("part")
        if part is None:
            match = re.search(r"-part(\d+)$", PurePosixPath(video["target"]).stem, re.I)
            part = int(match[1]) if match else None
        if part is None:
            continue
        season, episode = video.get("season"), video.get("episode")
        if task["work"]["category"] == "tv" and (season is None or episode is None):
            match = re.search(r"S(\d+)E(\d+)", PurePosixPath(video["target"]).stem, re.I)
            if match:
                season, episode = map(int, match.groups())
        key = f"s{season}e{episode}" if task["work"]["category"] == "tv" else "work"
        group = grouped.setdefault(key, {"id": key, "season": season, "episode": episode, "videos": [], "subtitles": []})
        group["videos"].append({**video, "part": part})
        group["subtitles"].extend(
            item for item in task.get("files", [])
            if item.get("kind") == "subtitle" and video.get("source") and item.get("video_source") == video.get("source")
        )
    result = []
    for group in grouped.values():
        group["videos"].sort(key=lambda item: item["part"])
        if len(group["videos"]) > 1 and [item["part"] for item in group["videos"]] == list(range(1, len(group["videos"]) + 1)):
            group["paths"] = [item["target"] for item in group["videos"]]
            result.append(group)
    return result


class Organizer:
    def __init__(self, downloads):
        self.downloads = downloads
        self.store = downloads.store
        self.clock = downloads.clock

    def save(self, task):
        return self.downloads._save(task)

    def _pending_subtitles(self, task, paths):
        owners = {older["id"] for older in self.store.all("tasks")
                  if older.get("connection_identity") == task.get("connection_identity")}
        return any(job.get("task_id") in owners and job.get("video_path") in paths and job.get("state") in SUBTITLE_PENDING_STATES
                   for job in self.store.all("subtitle_jobs"))

    def plan(self, task, client):
        roots = task["snapshot"]["roots"]
        entries = scan_tree(client, task["task_dir"], roots)
        base = build_plan(task, entries, review=task.get("review"))
        if base["state"] != "ready":
            return base
        existing, cache = {}, {}
        for move in base["moves"]:
            entry = lookup(client, move["target"], roots, cache)
            if entry:
                existing[entry["path"]] = entry
        review = task.get("review") or {}
        backups = []
        if review.get("replace"):
            manifest = task.get("replace_manifest", [])
            if not manifest or any(item["path"] not in existing or not same_object(item, existing[item["path"]]) for item in manifest):
                base.update(state="needs_review", code="SOURCE_CHANGED", message="冲突旧文件发生了变化，请重新核对。", moves=[])
                return base
            backup_dir = join_path(join_path(task["task_dir"], ".piktidy-backups"), "backup-" + uuid4().hex[:12])
            backups = [{"source": item["path"], "target": join_path(backup_dir, PurePosixPath(item["path"]).name), "kind": "backup", "fingerprint": item} for item in manifest]
            for item in manifest:
                existing.pop(item["path"])
        plan = build_plan(task, entries, existing.values(), review)
        if plan["state"] != "ready":
            return plan
        plan["backups"] = backups
        if task.get("target_mode") == "collect":
            current = discover_flat(task["work"], client.list(plan["target_root"]), task["snapshot"])
            pending = self._pending_subtitles(task, {item["path"] for item in current["entries"] if item["kind"] == "video"})
            if pending or not current["safe"] or digest(current["entries"]) != digest(task.get("flat_manifest", [])):
                message = "旧视频的字幕上传尚未处理，请先检查它，或保留平铺旧件。" if pending else "平铺旧文件有变化，请核对新的清单或保留旧件。"
                plan.update(state="needs_review", code="FLAT_COLLECTION_CHANGED", message=message, moves=[],
                            flat_candidates=current["candidates"], flat_manifest=current["entries"], flat_can_collect=current["safe"] and not pending)
                return plan
            relocations = []
            planned_keys = {path_key(item["target"]) for item in plan["moves"]}
            for item in current["entries"]:
                target = join_path(plan["work_dir"], PurePosixPath(item["path"]).name)
                if path_key(target) in planned_keys or lookup(client, target, roots):
                    plan.update(state="needs_review", code="ARCHIVE_TARGET_CONFLICT", message="收拢位置已有同名文件，请保留旧件或调整新版本名称。", moves=[])
                    return plan
                relocations.append({"source": item["path"], "target": target, "kind": item["kind"], "video_source": item.get("video_source"), "fingerprint": entry_fingerprint(item)})
            plan["relocations"] = relocations
        plan["revision"] = digest(plan)
        return plan

    def _parents(self, target, task, client):
        roots = task["snapshot"]["roots"]
        directory = str(PurePosixPath(target).parent)
        root = root_for(directory, roots)
        missing, parent, cache = [], root, {}
        for name in directory[len(root.rstrip("/")) + 1:].split("/") if directory != root else []:
            child = join_path(parent, name)
            entry = None if missing else lookup(client, child, roots, cache)
            if entry is None:
                missing.append(child)
            elif not entry["is_dir"] or entry["is_link"]:
                raise AppError("PATH_CONFLICT", "目标的父路径不是普通目录，未开始整理。")
            parent = child
        return missing

    def compile(self, task, client):
        plan = task["plan"]
        roots = task["snapshot"]["roots"]
        if task.get("target_mode") == "collect":
            current = discover_flat(task["work"], client.list(plan["target_root"]), task["snapshot"])
            pending = self._pending_subtitles(task, {item["path"] for item in current["entries"] if item["kind"] == "video"})
            if pending or not current["safe"] or digest(current["entries"]) != digest(task.get("flat_manifest", [])):
                raise AppError("SOURCE_CHANGED", "旧文件或配套字幕已经变化，未开始收拢，请重新核对。")
        all_moves = [*plan.get("backups", []), *plan.get("relocations", []), *plan["moves"]]
        backup_sources = {path_key(item["source"]) for item in plan.get("backups", [])}
        targets = set()
        for item in all_moves:
            if not same_object(item["fingerprint"], lookup(client, item["source"], roots)):
                raise AppError("SOURCE_CHANGED", "文件已经变化，未开始整理。")
            key = path_key(item["target"])
            if key in targets:
                raise AppError("PATH_CONFLICT", "整理清单有重复目标，未开始整理。")
            targets.add(key)
            if lookup(client, item["target"], roots) and key not in backup_sources:
                raise AppError("TARGET_CHANGED", "目标出现了同名文件，未开始整理。")
        steps, directories = [], set()
        for item in all_moves:
            directories.update(self._parents(item["target"], task, client))
        for path in sorted(directories, key=lambda value: (value.count("/"), value)):
            steps.append({"action": "mkdir", "source": None, "target": path, "expected": None})
        for index, item in enumerate(all_moves):
            source, target = item["source"], item["target"]
            if source == target:
                continue
            source_dir, target_dir = str(PurePosixPath(source).parent), str(PurePosixPath(target).parent)
            stage_name = ".piktidy-stage-" + task["id"].replace("-", "")[:8] + "-" + str(index) + PurePosixPath(source).suffix
            stage = join_path(source_dir, stage_name)
            destination = join_path(target_dir, stage_name)
            if lookup(client, stage, roots) or source_dir != target_dir and lookup(client, destination, roots):
                raise AppError("STAGING_CONFLICT", "发现之前留下的暂存文件，请核对任务后继续。")
            steps.append({"action": "rename", "source": source, "target": stage, "expected": item["fingerprint"]})
            if source_dir != target_dir:
                steps.append({"action": "move", "source": stage, "target": destination, "expected": item["fingerprint"]})
            steps.append({"action": "rename", "source": destination, "target": target, "expected": item["fingerprint"]})
        return self._number_steps(steps)

    @staticmethod
    def _number_steps(steps):
        return [{**step, "id": "operation-" + str(index + 1), "state": "planned", "attempts": 0} for index, step in enumerate(steps)]

    @staticmethod
    def _remote_stopped_for_cleanup(task, client):
        if task.get("remote_state") == "not_started" and task.get("stage") != "submit_intent":
            return True
        if not task.get("remote_id"):
            return False
        polled = client.poll(task["remote_id"])
        if polled["state"] in ("succeeded", "failed", "cancelled"):
            return True
        return (
            polled["state"] == "unknown"
            and polled.get("code") == "cloud_task_unknown"
            and task.get("remote_state") in ("succeeded", "failed", "cancelled")
        )

    def _observe(self, step, task, client):
        roots = task["snapshot"]["roots"]
        if step["action"] == "mkdir":
            target = lookup(client, step["target"], roots)
            if target is None:
                return "ready"
            return "done" if target["is_dir"] and not target["is_link"] else "changed"
        source = lookup(client, step["source"], roots)
        if step["action"] == "remove":
            if source is None:
                return "done"
            if source["is_dir"] and not source["is_link"] and step["expected"].get("is_dir"):
                if client.list(source["path"]):
                    return "changed"
                if step["state"] in ("planned", "rejected"):
                    # Removing children legitimately changes a directory's mtime.
                    step["expected"] = source
                return "ready"
            if same_object(step["expected"], source):
                return "ready"
            return "changed"
        target = lookup(client, step["target"], roots)
        if source is None and target is not None and same_object(step["expected"], target):
            return "done"
        if source is not None and source["path"] == step["source"] and same_object(step["expected"], source) and target is None:
            return "ready"
        return "changed"

    def execute(self, task, client):
        for step in task["operations"]:
            if step["state"] == "done":
                continue
            if step["state"] == "blocked":
                raise AppError("ASYNC_MOVE_UNSUPPORTED", "远端创建了异步转存，请先在 OpenList 中核对该任务。", uncertain=True)
            observed = self._observe(step, task, client)
            if step["state"] == "intent":
                if observed == "done":
                    step.update(state="done", updated_at=self.clock())
                    self.save(task)
                    continue
                raise AppError("RECOVERY_REQUIRED", "上次操作的结果仍不明确，请核对 OpenList 中的源和目标。", uncertain=True)
            if step["state"] == "rejected":
                raise AppError("RETRY_REQUIRED", "上次操作未执行，点击继续后重新核对。")
            if observed == "done" and step["action"] == "mkdir":
                step.update(state="done", updated_at=self.clock())
                self.save(task)
                continue
            if observed != "ready":
                raise AppError("SOURCE_CHANGED", "文件或目标位置发生变化，整理已停止。")
            self.downloads._guard(task)
            if task.get("pending_action") == "cleanup":
                for file in task.get("files", []):
                    if not same_object(file["fingerprint"], lookup(client, file["target"], task["snapshot"]["roots"])):
                        raise AppError("ARCHIVE_UNCONFIRMED", "已归档视频或字幕有变化，临时清理已暂停。")
                if task.get("cleanup_previous_state") != "completed" and not self._remote_stopped_for_cleanup(task, client):
                    raise AppError("REMOTE_NOT_STOPPED", "尚未确认远端下载停止，已保留剩余临时文件。")
            if step["source"] is not None:
                # The adapter checks an exact fresh source record; identity has
                # already been reconciled above, including legitimate mtime drift.
                fresh = lookup(client, step["source"], task["snapshot"]["roots"])
                if not same_object(step["expected"], fresh):
                    raise AppError("SOURCE_CHANGED", "写入前源文件已经变化，已停止本次整理。")
                step["expected"] = fresh
            step.update(state="intent", attempts=step["attempts"] + 1, updated_at=self.clock())
            self.save(task)
            try:
                if step["action"] == "mkdir":
                    client.mkdir(step["target"])
                elif step["action"] == "rename":
                    client.rename(step["source"], PurePosixPath(step["target"]).name, expected=step["expected"])
                elif step["action"] == "move":
                    client.move(step["source"], step["target"], expected=step["expected"])
                else:
                    client.remove(step["source"], expected=step["expected"])
            except Exception as raw_error:
                error = raw_error if isinstance(raw_error, AppError) else AppError("REMOTE_RESULT_UNKNOWN", "远端没有返回明确操作结果。", uncertain=True)
                if "ASYNC" in error.code.upper():
                    step.update(state="blocked", error=error.public())
                    self.save(task)
                    raise error
                try:
                    observed = self._observe(step, task, client)
                except AppError:
                    observed = "unknown"
                if observed == "done":
                    step.update(state="done", updated_at=self.clock())
                    self.save(task)
                    continue
                step.update(state="intent" if error.uncertain else "rejected", error=error.public())
                self.save(task)
                raise error
            if self._observe(step, task, client) != "done":
                raise AppError("REMOTE_RESULT_UNKNOWN", "操作已提交，但未确认文件到达目标，整理已暂停。", uncertain=True)
            step.update(state="done", updated_at=self.clock())
            self.save(task)

    def archive(self, task, client):
        if not task.get("operations"):
            task["operations"] = self.compile(task, client)
            self.save(task)
        self.execute(task, client)
        files = []
        for move in task["plan"]["moves"]:
            current = lookup(client, move["target"], task["snapshot"]["roots"])
            if current is None or not same_object(move["fingerprint"], current):
                raise AppError("ARCHIVE_UNCONFIRMED", "尚未确认全部视频与字幕到位，请核对目标文件。", uncertain=True)
            files.append({**move, "fingerprint": current})
        for move in [*task["plan"].get("relocations", []), *task["plan"].get("backups", [])]:
            current = lookup(client, move["target"], task["snapshot"]["roots"])
            if current is None or not same_object(move["fingerprint"], current):
                raise AppError("ARCHIVE_UNCONFIRMED", "旧件的移动或备份结果尚未核对，已保留现场。", uncertain=True)
            move["fingerprint"] = current
        completed = copy.deepcopy(task)
        completed.update(files=files, state="completed", active=False, progress=100, next_run_at=None, message="已下载并整理到网盘。",
                         error=None, cleanup_status="retained", completed_at=self.clock())
        self.downloads._event(completed, "ARCHIVED", "视频和配套字幕已核对到位。")
        self._index(completed)
        task.clear()
        task.update(completed)
        return task

    def _index(self, task, previous=None, reordered=None):
        relocations = {item["source"]: item for item in (task.get("plan") or {}).get("relocations", [])}
        targets = {move["target"] for move in relocations.values()}
        video_paths = {member["source"]: member["target"] for member in reordered or [] if member["kind"] == "video"}
        all_paths = {member["source"]: member["target"] for member in reordered or []}
        final_files = {file["target"]: file for file in task.get("files", [])}
        task.update(updated_at=self.clock(), revision=task.get("revision", 0) + 1)
        with self.store.transaction() as conn:
            tasks = self.store.all("tasks", conn)
            owners = {older["id"] for older in tasks if older.get("connection_identity") == task.get("connection_identity")}
            indexed = set()
            for library in self.store.all("library", conn):
                path = library.get("path")
                if previous and path in previous and library.get("connection_identity") == task.get("connection_identity"):
                    self.store.delete("library", library["id"], conn)
                if path in relocations and library.get("connection_identity") == task.get("connection_identity"):
                    moved = relocations[path]
                    self.store.delete("library", library["id"], conn)
                    key = digest([task.get("connection_identity"), path_key(moved["target"])])
                    self.store.save("library", key, {**library, "path": moved["target"]}, conn)
                    indexed.add(moved["target"])
                elif path in targets and library.get("connection_identity") == task.get("connection_identity"):
                    indexed.add(path)
            for older in tasks:
                if older["id"] == task["id"] or older.get("connection_identity") != task.get("connection_identity"):
                    continue
                changed = False
                for file in older.get("files", []):
                    move = relocations.get(file.get("target"))
                    if move and file.get("fingerprint") and same_object(file["fingerprint"], move["fingerprint"]):
                        file.update(target=move["target"], fingerprint=move["fingerprint"])
                        changed = True
                if changed:
                    for move in (older.get("plan") or {}).get("moves", []):
                        if move.get("target") in relocations:
                            move["target"] = relocations[move["target"]]["target"]
                    videos = [file for file in older["files"] if file.get("kind") == "video"]
                    if videos:
                        older.update(target_mode="directory", target_dir=str(PurePosixPath(videos[0]["target"]).parent))
                        older["target"] = {**older.get("target", {}), "work_dir": older["target_dir"], "file_dir": older["target_dir"], "file_path": videos[0]["target"]}
                    older["relocation_history"] = [*older.get("relocation_history", []), {"at": self.clock(), "by_task": task["id"],
                        "paths": [{"source": move["source"], "target": move["target"]} for move in relocations.values()]}]
                    older.update(updated_at=self.clock(), revision=older.get("revision", 0) + 1)
                    self.store.save("tasks", older["id"], older, conn)
            for job in self.store.all("subtitle_jobs", conn):
                if job.get("task_id") not in owners:
                    continue
                changed, video_moved = False, False
                if job.get("video_path") in relocations:
                    move = relocations[job["video_path"]]
                    if job.get("video_fingerprint") and same_object(job["video_fingerprint"], move["fingerprint"]):
                        job.update(video_path=move["target"], video_fingerprint=move["fingerprint"])
                        changed, video_moved = True, True
                if job.get("target") in relocations:
                    move = relocations[job["target"]]
                    expected = job.get("saved_fingerprint")
                    if (expected and same_object(expected, move["fingerprint"]) or
                            not expected and video_moved and job.get("state") in ("saved", "existing")):
                        job.update(target=move["target"], saved_fingerprint=move["fingerprint"])
                        changed = True
                if job.get("task_id") == task["id"] and job.get("video_path") in video_paths:
                    job["video_path"] = video_paths[job["video_path"]]
                    video = final_files[job["video_path"]]
                    job["video_fingerprint"] = video["fingerprint"]
                    job["work"] = {**job.get("work", task["work"]), "part": video.get("part")}
                    if job.get("target") in all_paths:
                        job["target"] = all_paths[job["target"]]
                        job["saved_fingerprint"] = final_files[job["target"]]["fingerprint"]
                    changed = True
                if changed:
                    job["updated_at"] = self.clock()
                    self.store.save("subtitle_jobs", job["id"], job, conn)
            for item in task.get("files", []):
                if item.get("kind") == "video":
                    key = digest([task.get("connection_identity"), path_key(item["target"])])
                    self.store.save("library", key, {"path": item["target"], "work_key": task["work"]["work_key"],
                                                    "version_key": task["work"]["version_key"], "infohash": task["infohash"],
                                                    "connection_identity": task.get("connection_identity"), "task_id": task["id"]}, conn)
            for item in relocations.values():
                if item["kind"] == "video" and item["target"] not in indexed:
                    key = digest([task.get("connection_identity"), path_key(item["target"])])
                    self.store.save("library", key, {"path": item["target"], "work_key": task["work"]["work_key"],
                                                    "version_key": None, "infohash": None,
                                                    "connection_identity": task.get("connection_identity"), "relocated_by": task["id"]}, conn)
            self.store.save("tasks", task["id"], task, conn)

    def cleanup_preview(self, task, client):
        if task["state"] not in ("completed", "skipped", "failed") or task.get("active"):
            raise AppError("CLEANUP_UNAVAILABLE", "下载和整理结束后才能清理临时文件。")
        if task.get("pending_action") == "reorder" or (task.get("pending_action") == "cleanup" and task.get("cleanup_status") != "failed"):
            raise AppError("CLEANUP_UNAVAILABLE", "清理或调整操作正在进行，请结束后再试。", 409)
        if any(step["state"] in ("intent", "blocked") for step in task.get("operations", [])):
            raise AppError("RECOVERY_REQUIRED", "请先核对上次文件操作，再清理临时目录。")
        if task["state"] != "completed":
            if not self._remote_stopped_for_cleanup(task, client):
                raise AppError("REMOTE_NOT_STOPPED", "尚未确认远端下载停止，不能清理临时目录。")
        for item in task.get("files", []):
            if not same_object(item["fingerprint"], lookup(client, item["target"], task["snapshot"]["roots"])):
                raise AppError("ARCHIVE_UNCONFIRMED", "已归档文件发生变化，未开始清理。")
        entries = scan_tree(client, task["task_dir"], task["snapshot"]["roots"])
        protected = [item["path"] for item in entries if item["is_link"] or PurePosixPath(item["path"]).suffix.casefold() == ".strm"
                     or ".piktidy-backups" in PurePosixPath(item["path"]).parts or PurePosixPath(item["path"]).name.startswith(".piktidy-stage-")]
        keep, remove = [], []
        for entry in entries:
            if any(entry["path"] == path or entry["is_dir"] and is_under(path, entry["path"]) for path in protected):
                keep.append({"path": entry["path"], "reason": "备份、暂存、链接或媒体库文件保留"})
            elif not same_object(entry, entry):
                keep.append({"path": entry["path"], "reason": "没有足够的对象信息，保留文件"})
            else:
                remove.append(entry)
        remove.sort(key=lambda entry: (entry["is_dir"], -entry["path"].count("/"), entry["path"]))
        remove = [entry for entry in remove if not entry["is_dir"] or not any(is_under(item["path"], entry["path"]) for item in keep)]
        task["cleanup_preview"] = {"entries": remove, "paths": [entry["path"] for entry in remove], "retained": keep}
        self.save(task)
        return {"paths": task["cleanup_preview"]["paths"], "retained": keep}

    def confirm_cleanup(self, task, body):
        retrying_unstarted = (task.get("pending_action") == "cleanup" and task.get("cleanup_status") == "failed"
                              and not any(step["attempts"] for step in task.get("operations", [])))
        if task.get("active") or task["state"] not in ("completed", "skipped", "failed") or (task.get("pending_action") and not retrying_unstarted):
            raise AppError("CLEANUP_UNAVAILABLE", "任务仍在处理，请结束后重新核对临时文件。", 409)
        preview = task.get("cleanup_preview")
        if preview is None or sorted(body.get("paths", [])) != sorted(preview["paths"]):
            raise AppError("CLEANUP_CHANGED", "请核对最新临时文件清单后确认清理。", 409)
        if not retrying_unstarted:
            task["operation_history"] = [*task.get("operation_history", []), {"kind": "archive", "operations": task.get("operations", [])}]
        task["operations"] = self._number_steps([{"action": "remove", "source": item["path"], "target": None, "expected": item} for item in preview["entries"]])
        task.update(pending_action="cleanup", cleanup_previous_state=task["state"], cleanup_status="queued", next_run_at=self.clock(), error=None,
                    message="正在清理已确认的临时文件。")
        return self.save(task)

    def cleanup(self, task, client):
        if not any(step["attempts"] for step in task["operations"]):
            current = scan_tree(client, task["task_dir"], task["snapshot"]["roots"])
            expected = {item["path"]: item for item in task["cleanup_preview"]["entries"]}
            if any(item["path"] not in {entry["path"] for entry in current} or not same_object(item, next(entry for entry in current if entry["path"] == item["path"])) for item in expected.values()):
                raise AppError("CLEANUP_CHANGED", "临时文件发生了变化，请重新核对清单。")
        self.execute(task, client)
        task.update(pending_action=None, state=task.get("cleanup_previous_state", "completed"), next_run_at=None, cleanup_status="cleaned",
                    message="已清理确认清单中的临时文件。", error=None)
        self.downloads._event(task, "CLEANED", "只清理了确认清单中的对象，备份与媒体库文件保留。")
        return self.save(task)

    def prepare_reorder(self, task, body, client):
        if task["state"] != "completed" or task.get("pending_action"):
            raise AppError("REORDER_UNAVAILABLE", "整理完成后才能调整分段顺序。")
        groups = archived_groups(task)
        group = next((group for group in groups if group["id"] == body.get("group_id")), groups[0] if len(groups) == 1 else None)
        paths = body.get("paths", body.get("video_paths", []))
        if not group or not isinstance(paths, list) or len(paths) != len(group["paths"]) or set(paths) != set(group["paths"]):
            raise AppError("INVALID_SEGMENT_ORDER", "请调整同一组全部分段的顺序，不可缺项、重复或跨集。", 422)
        if paths == group["paths"]:
            return task
        if any(job.get("task_id") == task["id"] and job.get("video_path") in group["paths"] and job.get("state") in SUBTITLE_PENDING_STATES
               for job in self.store.all("subtitle_jobs")):
            raise AppError("SUBTITLE_UPLOAD_PENDING", "有分段字幕的上次上传尚未处理，请先检查并保存它，再调整分段。", 409)
        roots = task["snapshot"]["roots"]
        members, changes, known = [], [], {item["target"] for item in [*group["videos"], *group["subtitles"]]}
        for index, path in enumerate(paths, 1):
            video = next(item for item in group["videos"] if item["target"] == path)
            old_stem = str(PurePosixPath(path).with_suffix(""))
            new_stem = re.sub(r"-part\d+$", "-part" + str(index), old_stem)
            for item in [video, *[subtitle for subtitle in group["subtitles"] if video.get("source") and subtitle.get("video_source") == video.get("source")]]:
                current = lookup(client, item["target"], roots)
                if not same_object(item["fingerprint"], current):
                    raise AppError("SOURCE_CHANGED", "已归档分段或字幕发生变化，未调整顺序。")
                target = new_stem + item["target"][len(old_stem):]
                entry = lookup(client, target, roots)
                if entry and target not in known:
                    raise AppError("TARGET_CHANGED", "分段目标有其他文件，未调整顺序。")
                members.append({"source": item["target"], "target": target, "expected": current, "kind": item["kind"], "archive_source": item.get("source"), "part": index})
                changes.append({"source": item["target"], "target": target, "kind": item["kind"]})
        for directory in {str(PurePosixPath(path).parent) for path in group["paths"]}:
            for entry in client.list(directory):
                if entry["path"] in known or entry.get("is_dir"):
                    continue
                stem = str(PurePosixPath(entry["path"]).with_suffix(""))
                if PurePosixPath(entry["path"]).suffix.lower() in SUBTITLE_EXTENSIONS | {".idx", ".ssa"} and any(stem.startswith(str(PurePosixPath(path).with_suffix(""))) for path in group["paths"]):
                    raise AppError("UNTRACKED_SUBTITLE", "有未关联到本任务的分段字幕，请先核对这些字幕。")
        first, last = [], []
        for index, member in enumerate(members):
            stage = join_path(str(PurePosixPath(member["source"]).parent), ".piktidy-stage-swap-" + uuid4().hex[:12] + "-" + str(index))
            first.append({"action": "rename", "source": member["source"], "target": stage, "expected": member["expected"]})
            last.append({"action": "rename", "source": stage, "target": member["target"], "expected": member["expected"]})
        task["operation_history"] = [*task.get("operation_history", []), {"kind": "archive", "operations": task.get("operations", [])}]
        task.update(operations=self._number_steps(first + last), pending_reorder=members, pending_action="reorder", state="archiving", active=True,
                    next_run_at=self.clock(), error=None, message="正在按新顺序调整视频和配套字幕。")
        return self.save(task)

    def reorder(self, task, client):
        self.execute(task, client)
        members = task["pending_reorder"]
        original_paths = [member["source"] for member in members]
        updated_files = copy.deepcopy(task["files"])
        original_files = {item["target"]: item for item in updated_files}
        for member in members:
            current = lookup(client, member["target"], task["snapshot"]["roots"])
            if not same_object(member["expected"], current):
                raise AppError("RECOVERY_REQUIRED", "分段结果尚未核对完整，已暂停。", uncertain=True)
            item = original_files[member["source"]]
            item.update(target=member["target"], fingerprint=current)
            if item["kind"] == "video":
                item["part"] = member["part"]
        completed = copy.deepcopy(task)
        completed.update(files=updated_files, state="completed", active=False, pending_action=None, pending_reorder=None, next_run_at=None,
                         error=None, message="已调整视频和配套字幕的分段顺序。")
        completed["reorder_history"] = [*task.get("reorder_history", []), {"at": self.clock(), "paths": [{"source": member["source"], "target": member["target"], "kind": member["kind"]} for member in members]}]
        self.downloads._event(completed, "REORDERED", "分段顺序已调整；OpenList 更新 .strm 后媒体库使用新路径。")
        self._index(completed, original_paths, reordered=members)
        task.clear()
        task.update(completed)
        return task
