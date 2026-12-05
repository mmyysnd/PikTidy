"""OpenList's native PikPak operations, with read-back evidence for each write."""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from posixpath import basename, dirname
from urllib.parse import quote

import httpx

from ..domain import canonical_path, entry_fingerprint, parse_magnet, path_key, validate_roots
from .transport import IntegrationError, direct_client, read_body


class OpenListError(IntegrationError):
    def __init__(self, code, message, *, task_ids=(), **kwargs):
        super().__init__(code, message, **kwargs)
        self.task_ids = tuple(task_ids)


def gcid(content: bytes) -> str:
    blocks = [hashlib.sha1(content[index:index + 0x40000]).digest() for index in range(0, len(content), 0x40000)]
    return "gcid:" + hashlib.sha1(b"".join(blocks)).hexdigest()


def _within(path, root):
    return path == root or path.startswith(root.rstrip("/") + "/")


def _remote_message(code, text):
    text = text.casefold()
    issues = (
        ("cloud_space", "PikPak 空间不足，请先释放网盘空间。", ("insufficient space", "not enough space", "no space left", "storage space", "storage quota", "空间不足")),
        ("offline_quota", "PikPak 离线额度或并发任务已达上限。", ("offline quota", "quota exceeded", "offline download limit", "离线配额", "离线次数")),
        ("cloud_auth", "OpenList 或 PikPak 登录已过期，请更新连接凭据。", ("invalid token", "token expired", "unauthorized", "credentials expired", "凭据过期")),
        ("cloud_permission", "OpenList 拒绝访问，请检查当前账号的权限。", ("permission denied", "access denied", "forbidden", "权限不足")),
        ("dead_torrent", "PikPak 没有找到可用资源，可以选择其它版本。", ("no seed", "no peer", "dead torrent", "no resource", "无资源", "死种")),
    )
    for name, message, markers in issues:
        if any(marker in text for marker in markers):
            return name, message
    if code == 401:
        return "cloud_auth", "OpenList Token 无效或已过期，请更新连接。"
    if code == 403:
        return "cloud_permission", "OpenList 拒绝访问，请检查当前账号的权限。"
    if code == 409 or "exists" in text:
        return "cloud_conflict", "目标已存在同名文件，请调整名称或选择其它目录。"
    if code == 429:
        return "cloud_rate_limited", "OpenList 暂时限流，请稍后继续。"
    return "cloud_remote", f"OpenList 未确认成功（HTTP/API {code}）。"


class OpenList:
    def __init__(self, config, *, transport=None, expected_snapshot=None):
        self.config = config
        connection = config.get("openlist", config)
        self.url = connection.get("url") or config.get("openlist_url") or ""
        token = connection.get("token") or config.get("openlist_token") or config.get("token") or ""
        if not self.url or not isinstance(token, str) or not token or any(ch.isspace() or ord(ch) < 32 for ch in token):
            raise OpenListError("cloud_unconfigured", "先在设置里连接 OpenList，再开始下载。")
        self.roots = connection.get("roots") or config.get("roots") or {}
        self.expected_snapshot = expected_snapshot
        self.client = direct_client(self.url, transport=transport, headers={"Authorization": token})
        self.url = str(self.client.base_url).rstrip("/")

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        self.client.close()

    def _request(self, method, route, *, payload=None, params=None, content=None, headers=None, mutation=False):
        timeout = 45 if route == "/api/fs/put" else 12
        try:
            with self.client.stream(method, route, json=payload, params=params, content=content, headers=headers,
                                    timeout=httpx.Timeout(timeout, connect=4)) as response:
                if response.status_code != 200:
                    code, message = _remote_message(response.status_code, "")
                    raise OpenListError(code, message, http_status=response.status_code,
                                        uncertain=mutation and response.status_code >= 500,
                                        retryable=response.status_code in {429, 502, 503, 504})
                data = json.loads(read_body(response, limit=8 * 1024**2, deadline=time.monotonic() + timeout))
        except httpx.TimeoutException:
            raise OpenListError("cloud_timeout", "OpenList 响应超时；任务会先检查远端结果再继续。", retryable=True, uncertain=mutation) from None
        except httpx.RequestError:
            raise OpenListError("cloud_network", "暂时连不到 OpenList，请检查地址和网络。", retryable=True, uncertain=mutation) from None
        except (ValueError, UnicodeError, RecursionError):
            raise OpenListError("cloud_response", "OpenList 返回了无法识别的结果。", uncertain=mutation) from None
        except IntegrationError as error:
            if isinstance(error, OpenListError):
                raise
            raise OpenListError(error.code, error.message, uncertain=mutation) from None
        if not isinstance(data, dict) or type(data.get("code")) is not int or "data" not in data:
            raise OpenListError("cloud_response", "OpenList 返回了不完整的结果。", uncertain=mutation)
        if data["code"] != 200:
            code = data["code"]
            text = data.get("message", "")
            text = text if isinstance(text, str) else ""
            if route == "/api/fs/put" and code >= 500 and any(word in text.casefold() for word in ("no such host", "failed to resolve", "name resolution")) and "mypikpak." in text.casefold():
                raise OpenListError("pikpak_upload_dns", "OpenList 的 PikPak 上传域名解析失败。请使用包含上传修复的 ef02ff0 或后续兼容构建。", uncertain=mutation, http_status=code)
            name, message = _remote_message(code, text[:4096])
            raise OpenListError(name, message, http_status=code,
                                uncertain=mutation and code not in {400, 401, 403, 404, 409, 422, 429},
                                retryable=code == 429 or code >= 500)
        return data["data"]

    def identity(self):
        account = self._request("GET", "/api/me")
        if not isinstance(account, dict) or type(account.get("id")) is not int or account["id"] <= 0 or account.get("disabled", False):
            raise OpenListError("cloud_auth", "无法确认 OpenList 账号，请更新 Token。")
        if account.get("role") not in {0, 2} or not isinstance(account.get("username"), str):
            raise OpenListError("cloud_auth", "请使用自己的 OpenList 账号 Token。")
        return {
            "id": account["id"], "username": account["username"], "base_path": canonical_path(account.get("base_path") or "/"),
            "permission": account.get("permission"), "role": account.get("role"),
        }

    def _pages(self, fetch, transform, key, *, maximum=20000):
        output, seen, total = [], set(), None
        for page in range(1, maximum // 100 + 2):
            result = fetch(page)
            if not isinstance(result, dict) or type(result.get("total")) is not int:
                raise OpenListError("cloud_incomplete_list", "OpenList 目录分页不完整，请稍后刷新。", retryable=True)
            current = result["total"]
            rows = result.get("content") or []
            if not 0 <= current <= maximum or not isinstance(rows, list) or current < len(output) or (total is not None and total != current):
                raise OpenListError("cloud_incomplete_list", "OpenList 列表正在变化或超出范围，请稍后刷新。", retryable=True)
            if len(rows) != min(100, current - len(output)):
                raise OpenListError("cloud_incomplete_list", "OpenList 返回了缺页，暂时无法判断文件是否存在。", retryable=True)
            total = current
            for row in rows:
                item = transform(row)
                identifier = key(item)
                if identifier in seen:
                    raise OpenListError("cloud_incomplete_list", "OpenList 分页出现重复文件，请稍后刷新。", retryable=True)
                seen.add(identifier)
                output.append(item)
            if len(output) == total:
                return output
        raise OpenListError("cloud_incomplete_list", "OpenList 列表过大。")

    def _topology(self):
        def transform(row):
            if not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] <= 0 or not isinstance(row.get("driver"), str):
                raise OpenListError("cloud_topology", "无法识别 OpenList 挂载信息。")
            return {"id": row["id"], "mount_path": canonical_path(row.get("mount_path")), "driver": row["driver"],
                    "status": row.get("status"), "disabled": row.get("disabled", False), "modified": row.get("modified")}
        return self._pages(
            lambda page: self._request("GET", "/api/admin/storage/list", params={"page": page, "per_page": 100}),
            transform, lambda row: row["id"], maximum=2000,
        )

    def inspect(self, roots=None, *, refresh=True):
        account = self.identity()
        settings = self._request("GET", "/api/public/settings")
        version = settings.get("version", "未知") if isinstance(settings, dict) else "未知"
        if not isinstance(version, str) or len(version) > 512:
            raise OpenListError("cloud_version", "OpenList 版本信息无法识别。")
        try:
            storages = self._topology()
        except OpenListError as error:
            trusted = self.config.get("openlist_topology") or self.config.get("topology") or self.config.get("attestation")
            if error.http_status == 403 and trusted:
                # Explicit imported topology is for accounts that cannot read the admin endpoint.
                if isinstance(trusted, dict):
                    if trusted.get("account_id", account["id"]) != account["id"] or trusted.get("base_path", account["base_path"]) != account["base_path"]:
                        raise OpenListError("cloud_account_changed", "导入的挂载信息属于其它账号，请更新连接。")
                    storages = trusted.get("storages")
                else:
                    storages = trusted
                if not isinstance(storages, list) or not storages:
                    raise OpenListError("cloud_topology", "导入的挂载信息不完整。")
            else:
                raise
        requested = roots if roots is not None else self.roots
        mount = None
        checked = {}
        if requested and requested.get("temp"):
            checked = validate_roots(requested)
            for root in checked.values():
                if not root:
                    continue
                global_root = canonical_path(account["base_path"].rstrip("/") + root)
                candidates = []
                for record in storages:
                    storage_path = canonical_path(record["mount_path"])
                    if ".balance" in storage_path and (_within(global_root, storage_path.split(".balance")[0]) or _within(storage_path.split(".balance")[0], global_root)):
                        raise OpenListError("cloud_topology", "这些目录使用均衡或别名挂载，请选择原生 PikPak 目录。")
                    if _within(global_root, storage_path):
                        candidates.append(record)
                    elif _within(path_key(global_root), path_key(storage_path)):
                        raise OpenListError("cloud_topology", "目录和挂载的名称大小写或文字形式有冲突。")
                    if _within(storage_path, global_root) and storage_path != global_root:
                        raise OpenListError("cloud_topology", "归档目录里包含其它挂载，请使用独立目录。")
                candidates.sort(key=lambda row: len(row["mount_path"]), reverse=True)
                if not candidates or candidates[0].get("driver") != "PikPak" or candidates[0].get("disabled") or candidates[0].get("status") != "work":
                    raise OpenListError("cloud_topology", "临时与归档目录都需要位于正常的原生 PikPak 挂载。")
                selected = candidates[0]
                if len(candidates) > 1 and candidates[1]["mount_path"] == selected["mount_path"]:
                    raise OpenListError("cloud_topology", "同一目录对应多个挂载，暂时无法确认移动位置。")
                if mount is not None and selected["id"] != mount["id"]:
                    raise OpenListError("cloud_cross_mount", "临时与归档目录需在同一个 PikPak 挂载里，才能直接移动文件。")
                mount = selected
        evidence = {"url": self.url, "account_id": account["id"], "base_path": account["base_path"], "mount": mount, "roots": checked}
        signature = hashlib.sha256(json.dumps(evidence, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        result = {"account": account, "version": version, "mount": mount, "storages": storages, "roots": checked, "fingerprint": signature}
        expected = self.expected_snapshot
        expected_key = expected.get("fingerprint") if isinstance(expected, dict) else expected
        if expected_key and expected_key != signature:
            raise OpenListError("cloud_connection_changed", "OpenList 账号、挂载或目录已变化，请重新选择任务的存放位置。")
        if refresh:
            for root in checked.values():
                if root:
                    self.list(root)
        return result

    def _entry(self, parent, row):
        if not isinstance(row, dict) or not isinstance(row.get("name"), str) or type(row.get("is_dir")) is not bool:
            raise OpenListError("cloud_response", "OpenList 文件信息不完整。")
        name = row["name"]
        if not name or "/" in name or "\\" in name or name in {".", ".."}:
            raise OpenListError("cloud_unsafe_name", "OpenList 文件名无法安全识别。")
        path = canonical_path(parent.rstrip("/") + "/" + name)
        size = row.get("size")
        if not row["is_dir"] and (type(size) is not int or size < 0):
            raise OpenListError("cloud_response", "OpenList 未返回文件大小。")
        entry = {"path": path, "name": name, "size": size, "is_dir": row["is_dir"], "provider": "PikPak",
                 "is_link": bool(row.get("is_link") or row.get("mount_details")), "modified": row.get("modified")}
        for field in ("created", "id", "revision"):
            if row.get(field) is not None:
                entry[field] = row[field]
        hashes = row.get("hash_info")
        value = hashes.get("gcid") if isinstance(hashes, dict) else None
        if isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{40}", value) and value != "0" * 40:
            entry["content_hash"] = "gcid:" + value.lower()
        return entry

    def list(self, path, *, read_only=False, refresh=True):
        path = canonical_path(path)
        def fetch(page):
            data = self._request("POST", "/api/fs/list", payload={"path": path, "refresh": bool(refresh), "page": page, "per_page": 100})
            if not isinstance(data, dict) or (not read_only and data.get("write") is not True):
                raise OpenListError("cloud_permission", "当前账号无法刷新或写入该目录。")
            if not read_only and data.get("provider") != "PikPak":
                raise OpenListError("cloud_topology", "请选择原生 PikPak 目录。")
            return data
        return self._pages(fetch, lambda row: self._entry(path, row), lambda row: path_key(row["path"]))

    def browse(self, path):
        return self.list(path, read_only=True)

    def _guard(self, paths):
        snapshot = self.inspect(refresh=False)
        roots = snapshot["roots"]
        if not roots or not snapshot["mount"]:
            raise OpenListError("cloud_unconfigured", "请先选择临时与归档目录。")
        for path in paths:
            if not any(_within(path, root) for root in roots.values() if root):
                raise OpenListError("cloud_unsafe_path", "任务路径不在已选择的目录内。")
        return snapshot

    def _source(self, path, *, expected=None, allow_dir=False):
        rows = self.list(dirname(path))
        matches = [row for row in rows if path_key(row["path"]) == path_key(path)]
        if len(matches) != 1 or matches[0]["path"] != path or matches[0]["is_link"] or (matches[0]["is_dir"] and not allow_dir):
            raise OpenListError("cloud_source_changed", "源文件已变化，任务会保留现场等待处理。")
        row = matches[0]
        if expected is not None and entry_fingerprint(expected) != entry_fingerprint(row):
            raise OpenListError("cloud_source_changed", "文件信息已变化，请重新检查任务。")
        return row

    def _absent(self, path):
        if any(path_key(row["path"]) == path_key(path) for row in self.list(dirname(path))):
            raise OpenListError("cloud_conflict", "目标已有同名文件，请给这个版本添加标签。")

    def _write(self, route, payload, *, move=False):
        result = self._request("POST", route, payload=payload, mutation=True)
        if isinstance(result, dict) and result.get("tasks"):
            task_ids = [row.get("id") for row in result["tasks"] if isinstance(row, dict)] if isinstance(result["tasks"], list) else []
            raise OpenListError("cloud_async_move" if move else "cloud_response", "OpenList 返回了转存任务，已暂停整理；请在 OpenList 检查。", uncertain=True, task_ids=task_ids)
        if move:
            if not isinstance(result, dict) or result.get("message") != "Move operations completed immediately":
                raise OpenListError("cloud_move_unknown", "OpenList 未确认文件直接移动完成，任务会先检查结果。", uncertain=True)
        elif result is not None:
            raise OpenListError("cloud_response", "OpenList 未明确确认写入结果。", uncertain=True)

    def mkdir(self, path):
        path = canonical_path(path)
        self._guard([path, dirname(path)])
        self._absent(path)
        self._write("/api/fs/mkdir", {"path": path})

    def submit(self, path, magnet):
        path = canonical_path(path)
        snapshot = self._guard([path])
        if not _within(path, snapshot["roots"]["temp"]) or path == snapshot["roots"]["temp"]:
            raise OpenListError("cloud_unsafe_path", "下载需要自己的临时目录。")
        row = self._source(path, allow_dir=True)
        if not row["is_dir"] or self.list(path):
            raise OpenListError("cloud_conflict", "下载临时目录已存在文件，请使用这笔任务自己的目录。")
        uri = parse_magnet(magnet)["magnet"]
        result = self._request("POST", "/api/fs/add_offline_download", payload={"path": path, "urls": [uri], "tool": "PikPak", "delete_policy": "delete_never"}, mutation=True)
        rows = result.get("tasks") if isinstance(result, dict) else None
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", str(rows[0].get("id", ""))):
            raise OpenListError("cloud_submit_unknown", "下单结果未确认，任务会检查原请求，避免重复下载。", uncertain=True)
        return str(rows[0]["id"])

    def poll(self, task_id):
        try:
            result = self._request("POST", "/api/task/offline_download/info", params={"tid": task_id})
        except OpenListError as error:
            if error.http_status == 404:
                return {"state": "unknown", "progress": None, "code": "cloud_task_unknown"}
            raise
        if not isinstance(result, dict) or result.get("id") != task_id or type(result.get("state")) is not int:
            raise OpenListError("cloud_task_response", "无法识别 OpenList 的任务状态。")
        state = result["state"]
        progress = result.get("progress")
        progress = float(progress) if type(progress) in {int, float} and math.isfinite(progress) and 0 <= progress < 100 else None
        if state == 2:
            return {"state": "succeeded", "progress": 100, "code": None}
        if state == 4:
            return {"state": "cancelled", "progress": progress, "code": "cloud_task_cancelled"}
        if state == 7:
            code, message = _remote_message(500, str(result.get("error", "")) + " " + str(result.get("status", "")))
            return {"state": "failed", "progress": progress,
                    "code": code if code != "cloud_remote" else "cloud_download_failed",
                    "message": message if code != "cloud_remote" else None}
        return {"state": "running" if state in {0, 1, 3, 5, 6, 8, 9} else "unknown", "progress": progress, "code": None if state in {0, 1, 3, 5, 6, 8, 9} else "cloud_task_unknown"}

    def reconcile(self, path, magnet):
        snapshot = self._guard([canonical_path(path)])
        account = snapshot["account"]
        global_path = canonical_path(account["base_path"].rstrip("/") + path)
        expected_name = f"download {parse_magnet(magnet)['magnet']} to ({global_path})"
        found = set()
        for side in ("undone", "done"):
            rows = self._request("GET", "/api/task/offline_download/" + side)
            if rows is None:
                continue
            if not isinstance(rows, list) or len(rows) > 20000:
                raise OpenListError("cloud_task_response", "无法完整读取 OpenList 的任务记录。")
            for row in rows:
                if isinstance(row, dict) and row.get("creator") == account["username"] and row.get("name") == expected_name and isinstance(row.get("id"), str):
                    found.add(row["id"])
        return sorted(found)

    def rename(self, path, name, *, expected=None):
        path = canonical_path(path)
        if not isinstance(name, str) or not name or "/" in name or "\\" in name:
            raise OpenListError("cloud_unsafe_name", "文件名不能包含目录分隔符。")
        target = canonical_path(dirname(path).rstrip("/") + "/" + name)
        snapshot = self._guard([path, target])
        if path in snapshot["roots"].values() or target in snapshot["roots"].values() or path_key(path) == path_key(target):
            raise OpenListError("cloud_unsafe_path", "不能改名已选择的根目录或改成同一个名称。")
        self._source(path, expected=expected)
        self._absent(target)
        self._write("/api/fs/rename", {"path": path, "name": name, "overwrite": False, "follow_seed": False})

    def move(self, source, destination, *, expected=None):
        source, destination = canonical_path(source), canonical_path(destination)
        if basename(source) != basename(destination):
            raise OpenListError("cloud_move_name", "移动前需要先完成文件改名。")
        snapshot = self._guard([source, destination])
        if source in snapshot["roots"].values() or destination in snapshot["roots"].values() or path_key(source) == path_key(destination):
            raise OpenListError("cloud_unsafe_path", "不能移动已选择的根目录。")
        self._source(source, expected=expected)
        self._absent(destination)
        self._write("/api/fs/move", {"src_dir": dirname(source), "dst_dir": dirname(destination), "names": [basename(source)],
                                    "overwrite": False, "skip_existing": False, "follow_seed": False}, move=True)

    def upload(self, path, content):
        path = canonical_path(path)
        if not isinstance(content, bytes) or not 0 < len(content) <= 1024**2:
            raise OpenListError("subtitle_size", "请选择不超过 1 MiB 的字幕文件。")
        snapshot = self._guard([path])
        if path in snapshot["roots"].values():
            raise OpenListError("cloud_unsafe_path", "不能向已选择的根目录上传为文件。")
        self._absent(path)
        result = self._request("PUT", "/api/fs/put", content=content, mutation=True,
                               headers={"File-Path": quote(path, safe="/"), "As-Task": "false", "Overwrite": "false", "X-Generate-Seed": "off", "Content-Type": "application/octet-stream"})
        if result is not None:
            raise OpenListError("cloud_upload_unknown", "OpenList 未确认上传结果，先检查上次上传。", uncertain=True)

    def remove(self, path, *, expected=None):
        path = canonical_path(path)
        snapshot = self._guard([path])
        if path in snapshot["roots"].values():
            raise OpenListError("cloud_unsafe_path", "不能删除已选择的根目录。")
        row = self._source(path, expected=expected, allow_dir=True)
        if row["is_dir"] and self.list(path):
            raise OpenListError("cloud_directory_not_empty", "目录里仍有文件，已保留。")
        self._write("/api/fs/remove", {"dir": dirname(path), "names": [basename(path)], "follow_seed": False})
