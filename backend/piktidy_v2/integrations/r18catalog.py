"""Build an actor/release index from R18.dev's CC0 weekly data dump."""

from __future__ import annotations

import gzip
import hashlib
import io
import math
import os
import re
import sqlite3
import threading
import time
import unicodedata
import zlib
from contextlib import closing
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from ..errors import AppError
from .transport import IntegrationError, proxy_url, retry_seconds


LATEST = "https://r18.dev/dumps/latest"
DUMP_HOST = "r18dotdev.s3.eu-west-1.wasabisys.com"
MAX_COMPRESSED = 512 * 1024**2
MAX_INFLATED = 4 * 1024**3
MAX_LINE = 2 * 1024**2
FIELDS = {
    "derived_actress": ("id", "name_kanji", "name_romaji"),
    "derived_video": ("content_id", "dvd_id", "title_ja", "title_en", "release_date"),
    "derived_video_actress": ("content_id", "actress_id"),
}
SCHEMA = """
CREATE TABLE snapshot(day TEXT NOT NULL);
CREATE TABLE actors(id INTEGER PRIMARY KEY,name TEXT NOT NULL,name_key TEXT NOT NULL,romaji_key TEXT NOT NULL);
CREATE TABLE videos(content_id TEXT NOT NULL,code TEXT NOT NULL,title TEXT NOT NULL,released TEXT NOT NULL);
CREATE TABLE cast_members(content_id TEXT NOT NULL,actor_id INTEGER NOT NULL);
"""
INDEXES = (
    "CREATE INDEX actor_name ON actors(name_key)", "CREATE INDEX actor_romaji ON actors(romaji_key)",
    "CREATE INDEX video_content ON videos(content_id)", "CREATE INDEX actor_cast ON cast_members(actor_id,content_id)",
)


def text_key(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _copy_text(value, limit=180):
    if value == b"\\N":
        return ""
    def decode_escape(match):
        raw = match[1]
        if raw.startswith(b"x"):
            return bytes((int(raw[1:], 16),))
        if raw[:1] in b"01234567":
            return bytes((int(raw, 8) & 255,))
        return {b"b": b"\b", b"f": b"\f", b"n": b"\n", b"r": b"\r", b"t": b"\t", b"v": b"\v"}.get(raw, raw)
    decoded = re.sub(rb"\\(x[0-9a-fA-F]{1,2}|[0-7]{1,3}|.)", decode_escape, value).decode("utf-8")
    cleaned = "".join(ch for ch in decoded if unicodedata.category(ch) != "Cf")
    return " ".join(unicodedata.normalize("NFKC", cleaned).split())[:limit]


def _row(table, values):
    if table == "derived_actress":
        actor_id = int(values[0]) if re.fullmatch(rb"[1-9][0-9]{0,9}", values[0]) else None
        kanji, romaji = _copy_text(values[1], 80), _copy_text(values[2], 80)
        return (actor_id, kanji or romaji, text_key(kanji), text_key(romaji)) if actor_id and (kanji or romaji) else None
    content_id = _copy_text(values[0], 160)
    if not content_id:
        return None
    if table == "derived_video_actress":
        actor_id = int(values[1]) if re.fullmatch(rb"[1-9][0-9]{0,9}", values[1]) else None
        return (content_id, actor_id) if actor_id else None
    code = _copy_text(values[1], 48)
    try:
        released = date.fromisoformat(values[4].decode("ascii")).isoformat()
    except (ValueError, UnicodeError):
        return None
    if not code:
        return None
    return content_id, code, _copy_text(values[2]) or _copy_text(values[3]) or code, released


def import_dump(connection, stream, check=lambda: None):
    """Read COPY data, never evaluate any statement from the downloaded SQL."""
    remaining, current, indexes, columns = set(FIELDS), None, [], []
    accepted, batch, inflated = 0, [], 0
    insert = {"derived_actress": "INSERT INTO actors VALUES(?,?,?,?)", "derived_video": "INSERT INTO videos VALUES(?,?,?,?)",
              "derived_video_actress": "INSERT INTO cast_members VALUES(?,?)"}
    while True:
        raw = stream.readline(MAX_LINE + 1)
        if not raw:
            break
        inflated += len(raw)
        if len(raw) > MAX_LINE or inflated > MAX_INFLATED or not raw.endswith(b"\n"):
            raise IntegrationError("r18_format", "R18.dev 片库不完整，已保留上次片库。")
        if inflated % (4 * 1024**2) < len(raw):
            check()
        line = raw.rstrip(b"\r\n")
        if current is None:
            header = re.fullmatch(rb"COPY public\.([a-z_][a-z_0-9]*) \(([a-z_0-9, ]+)\) FROM stdin;", line)
            if not header:
                continue
            current = header[1].decode()
            if current not in FIELDS:
                continue
            columns = header[2].decode().split(", ")
            if current not in remaining or len(columns) != len(set(columns)) or any(field not in columns for field in FIELDS[current]):
                raise IntegrationError("r18_format", "R18.dev 片库字段已变化，已保留上次片库。")
            indexes = [columns.index(field) for field in FIELDS[current]]
            accepted, batch = 0, []
            continue
        if line == b"\\.":
            if current in FIELDS:
                if accepted == 0:
                    raise IntegrationError("r18_format", "R18.dev 片库缺少必要数据，已保留上次片库。")
                connection.executemany(insert[current], batch)
                remaining.remove(current)
            current, batch = None, []
            continue
        if current not in FIELDS:
            continue
        values = line.split(b"\t")
        if len(values) != len(columns):
            raise IntegrationError("r18_format", "R18.dev 片库记录不完整，已保留上次片库。")
        item = _row(current, [values[index] for index in indexes])
        if item:
            batch.append(item)
            accepted += 1
        if len(batch) >= 2000:
            check()
            connection.executemany(insert[current], batch)
            batch.clear()
    if remaining or current in FIELDS:
        raise IntegrationError("r18_format", "R18.dev 片库下载未完整结束，已保留上次片库。")


class _ByteStream(io.RawIOBase):
    def __init__(self, response, check, progress):
        super().__init__()
        length = response.headers.get("content-length")
        if length and (not length.isdecimal() or int(length) > MAX_COMPRESSED):
            raise IntegrationError("r18_size", "R18.dev 片库超出支持大小。")
        if response.headers.get("content-encoding", "identity") not in {"", "identity"}:
            raise IntegrationError("r18_encoding", "R18.dev 片库响应编码异常。")
        self.total = int(length) if length else None
        self.chunks = iter((response.content,)) if response.is_stream_consumed else response.iter_raw(128 * 1024)
        self.buffer = memoryview(b"")
        self.received, self.last_progress = 0, -1
        self.check, self.progress = check, progress

    def readable(self):
        return True

    def readinto(self, target):
        self.check()
        if not self.buffer:
            chunk = next(self.chunks, b"")
            if not chunk:
                return 0
            self.received += len(chunk)
            if self.received > MAX_COMPRESSED:
                raise IntegrationError("r18_size", "R18.dev 片库超出支持大小。")
            percent = self.received * 100 // self.total if self.total else self.received // 1024**2
            if percent != self.last_progress:
                self.last_progress = percent
                self.progress(f"正在读取 R18.dev 片库：{percent}{'%' if self.total else ' MiB'}")
            self.buffer = memoryview(chunk)
        count = min(len(target), len(self.buffer))
        target[:count], self.buffer = self.buffer[:count], self.buffer[count:]
        return count


class R18Catalog:
    def __init__(self, directory, *, transport=None, proxy=None):
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        # This schema/name also reads the user's existing catalogue copy.
        self.path = self.directory / "r18dev-v1.sqlite3"
        self.transport, self.proxy = transport, proxy
        self.lock, self.stopped = threading.RLock(), threading.Event()
        self.thread, self.message, self.error, self.day = None, None, None, None
        self.next_check = 0.0
        self.network_generation = 0
        self.cooldown_until = 0.0
        self._load_existing()

    def _load_existing(self):
        if self.day is None and self.path.exists():
            try:
                with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as conn:
                    saved = conn.execute("SELECT day FROM snapshot").fetchone()
                self.day = date.fromisoformat(saved[0]).isoformat() if saved else None
            except (sqlite3.Error, TypeError, ValueError):
                self.error = "上次片库无法读取，下一次检查会重新同步。"

    def status(self):
        with self.lock:
            self._load_existing()
            return {"snapshot_date": self.day, "catalog_syncing": bool(self.thread), "catalog_message": self.message or self.error}

    def invalidate_network(self):
        """Cancel old-route work while retaining a real source rate limit."""
        with self.lock:
            self.network_generation += 1
            limited = self.cooldown_until > time.monotonic()
            self.next_check = self.cooldown_until if limited else 0
            if not limited:
                self.error = None
            self.message = "代理已更新，正在重新检查片库" if self.thread and not limited else None

    @staticmethod
    def _rate_limit(response):
        if response.status_code == 429:
            raise IntegrationError("rate_limited", "R18.dev 暂时限流，稍后会继续检查片库。", retryable=True,
                                   http_status=429, retry_after=retry_seconds(response.headers.get("retry-after")))

    def sync(self, *, generation=None):
        if generation is None:
            with self.lock:
                generation = self.network_generation
        stage = self.directory / ("r18dev-building-" + hashlib.sha256(str(time.monotonic_ns()).encode()).hexdigest()[:12] + ".sqlite3")
        deadline = time.monotonic() + 1800
        def check():
            if generation != self.network_generation:
                raise IntegrationError("network_changed", "代理已更新，片库会使用新连接继续检查。", retryable=True)
            if self.stopped.is_set() or time.monotonic() > deadline:
                raise IntegrationError("r18_timeout", "片库同步已停止或超时，稍后会再试。", retryable=True)
        def progress(message):
            with self.lock:
                check()
                self.message = message
        try:
            check()
            proxy = self.proxy() if callable(self.proxy) else self.proxy
            check()
            with httpx.Client(trust_env=False, follow_redirects=False, proxy=proxy_url(proxy) if self.transport is None else None,
                              transport=self.transport, headers={"Accept-Encoding": "identity", "User-Agent": "PikTidy/2.0"}) as http:
                with http.stream("GET", LATEST, timeout=15) as response:
                    self._rate_limit(response)
                    check()
                    if response.status_code not in {302, 303, 307, 308}:
                        raise IntegrationError("r18_unavailable", "R18.dev 片库入口暂时不可用。", retryable=True)
                    target = urlsplit(response.headers.get("location", ""))
                    match = re.fullmatch(r"/dumps/r18dotdev_dump_([0-9]{4}-[0-9]{2}-[0-9]{2})\.sql\.gz", target.path)
                    if target.scheme != "https" or target.netloc != DUMP_HOST or target.query or target.fragment or not match:
                        raise IntegrationError("r18_location", "R18.dev 片库地址已变化，已保留上次片库。")
                    day = date.fromisoformat(match[1]).isoformat()
                with self.lock:
                    current_day = self.day
                if current_day and day <= current_day:
                    return current_day
                check()
                with http.stream("GET", target.geturl(), timeout=httpx.Timeout(30, connect=8)) as response:
                    self._rate_limit(response)
                    check()
                    if response.status_code != 200:
                        raise IntegrationError("r18_unavailable", "R18.dev 片库暂时无法下载。", retryable=True)
                    with closing(sqlite3.connect(stage)) as conn, gzip.GzipFile(fileobj=io.BufferedReader(_ByteStream(response, check, progress))) as stream:
                        conn.execute("PRAGMA journal_mode=OFF")
                        conn.executescript(SCHEMA)
                        import_dump(conn, stream, check)
                        progress("正在建立演员与发行索引")
                        for statement in INDEXES:
                            check()
                            conn.execute(statement)
                        if not conn.execute("SELECT 1 FROM cast_members JOIN actors ON actors.id=cast_members.actor_id JOIN videos USING(content_id) LIMIT 1").fetchone():
                            raise IntegrationError("r18_format", "片库未能建立完整演员关联，已保留上次片库。")
                        conn.execute("INSERT INTO snapshot VALUES(?)", (day,))
                        conn.commit()
                check()
                with self.lock:
                    check()
                    for attempt in range(5):
                        try:
                            os.replace(stage, self.path)
                            break
                        except PermissionError:
                            if attempt == 4:
                                raise
                            time.sleep(0.05)
                    self.day = day
                return day
        finally:
            stage.unlink(missing_ok=True)

    def _background(self, generation=None):
        if generation is None:
            with self.lock:
                generation = self.network_generation
        error, retry_after = None, None
        try:
            self.sync(generation=generation)
        except AppError as failure:
            error = failure.message
            if failure.status == 429 or failure.code == "rate_limited":
                retry_after = getattr(failure, "retry_after", None) or 60
        except (httpx.HTTPError, gzip.BadGzipFile, EOFError, zlib.error, ValueError, UnicodeError):
            error = "片库同步未完成，已保留上次片库，稍后会再试。"
        except (OSError, sqlite3.Error):
            error = "无法保存片库，请检查数据盘空间和权限。"
        finally:
            with self.lock:
                now = time.monotonic()
                if self.thread is threading.current_thread():
                    self.thread = None
                if retry_after is not None:
                    self.cooldown_until = max(self.cooldown_until, now + retry_after)
                limited = self.cooldown_until > now
                if generation == self.network_generation or retry_after is not None:
                    self.message, self.error = None, error
                    self.next_check = self.cooldown_until if retry_after is not None else max(
                        now + (600 if error else 6 * 3600), self.cooldown_until)
                else:
                    # A cancelled old request cannot replace the new route's
                    # immediate check with a failure delay or a six-hour wait.
                    self.message = None
                    if not limited:
                        self.error = None
                    self.next_check = self.cooldown_until if limited else 0

    def lookup(self, identity):
        with self.lock:
            self._load_existing()
            if not self.thread and time.monotonic() >= self.next_check and not self.stopped.is_set():
                self.message = "正在检查 R18.dev 周更片库"
                self.thread = threading.Thread(target=self._background, args=(self.network_generation,), name="piktidy-r18", daemon=True)
                self.thread.start()
            if not self.day:
                remaining = self.cooldown_until - time.monotonic()
                if remaining > 0:
                    raise IntegrationError("rate_limited", "R18.dev 暂时限流，稍后会继续检查片库。", retryable=True,
                                           http_status=429, retry_after=max(1, math.ceil(remaining)))
                raise IntegrationError("syncing", self.message or self.error or "正在准备片库", retryable=True, retry_after=30)
            syncing = bool(self.thread)
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=5)) as conn:
                if identity.isascii() and identity.isdecimal():
                    actors = conn.execute("SELECT id,name FROM actors WHERE id=?", (int(identity),)).fetchall()
                else:
                    normalized = text_key(identity)
                    compact = normalized.replace(" ", "")
                    actors = conn.execute("SELECT id,name FROM actors WHERE name_key=? OR romaji_key=? LIMIT 6", (normalized, normalized)).fetchall()
                    if not actors and compact:
                        actors = conn.execute(
                            "SELECT id,name FROM actors WHERE REPLACE(name_key, ' ', '')=? OR REPLACE(romaji_key, ' ', '')=? LIMIT 6",
                            (compact, compact),
                        ).fetchall()
                if not actors:
                    raise IntegrationError("r18_actor_missing", "片库里未找到这个演员，请检查姓名或 R18.dev 演员 ID。")
                if len(actors) != 1:
                    raise IntegrationError("r18_actor_ambiguous", "有同名演员，请填 R18.dev 演员 ID：" + "、".join(str(row[0]) for row in actors))
                actor_id, actor = actors[0]
                rows = conn.execute("SELECT videos.code,videos.title,MIN(videos.released) FROM cast_members JOIN videos USING(content_id) WHERE actor_id=? GROUP BY videos.code ORDER BY MIN(videos.released) DESC,videos.code LIMIT 20001", (actor_id,)).fetchall()
        if len(rows) > 20000:
            raise IntegrationError("r18_catalog_too_large", "这位演员的片库超过本次可读取范围。")
        return {"actor_id": actor_id, "actor": actor, "rows": rows, "syncing": syncing}

    def close(self):
        self.stopped.set()
        with self.lock:
            thread = self.thread
        if thread:
            thread.join(timeout=2)
