from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from .errors import AppError
from .config import writable_path


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def decode(value):
    return json.loads(value) if value is not None else None


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class Store:
    """Small transactional document store; the DB enforces active-download uniqueness."""

    def __init__(self, path: Path):
        self.path = writable_path(Path(path))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.transaction() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS documents (
                    collection TEXT NOT NULL, id TEXT NOT NULL,
                    document TEXT NOT NULL CHECK(json_valid(document)), updated_at REAL NOT NULL,
                    PRIMARY KEY(collection,id)
                );
                CREATE UNIQUE INDEX IF NOT EXISTS active_download_hash
                ON documents(json_extract(document,'$.infohash'))
                WHERE collection='tasks' AND json_extract(document,'$.active')=1;
                CREATE INDEX IF NOT EXISTS document_collection ON documents(collection,updated_at);
                PRAGMA user_version=1;
            """)
        conn = self.connect()
        try:
            conn.execute("PRAGMA journal_mode=WAL")
        finally:
            conn.close()

    def connect(self):
        conn = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000")
        return conn

    @contextmanager
    def transaction(self):
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def get(self, collection, id, default=None, conn=None):
        if conn is None:
            conn = self.connect()
            try:
                return self.get(collection, id, default, conn)
            finally:
                conn.close()
        row = conn.execute("SELECT document FROM documents WHERE collection=? AND id=?", (collection, str(id))).fetchone()
        return decode(row[0]) if row else default

    def all(self, collection, conn=None):
        if conn is None:
            conn = self.connect()
            try:
                return self.all(collection, conn)
            finally:
                conn.close()
        return [decode(row[0]) for row in conn.execute(
            "SELECT document FROM documents WHERE collection=? ORDER BY updated_at DESC,id", (collection,))]

    def save(self, collection, id, document, conn=None):
        if conn is None:
            with self.transaction() as owned:
                return self.save(collection, id, document, owned)
        document = {**document, "id": str(id)}
        conn.execute("INSERT INTO documents VALUES(?,?,?,?) ON CONFLICT(collection,id) DO UPDATE SET "
                     "document=excluded.document,updated_at=excluded.updated_at",
                     (collection, str(id), encode(document), time.time()))
        return document

    def delete(self, collection, id, conn=None):
        if conn is None:
            with self.transaction() as owned:
                return self.delete(collection, id, owned)
        conn.execute("DELETE FROM documents WHERE collection=? AND id=?", (collection, str(id)))


class Vault:
    def __init__(self, path: Path):
        self.path = writable_path(Path(path))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            descriptor = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(Fernet.generate_key())
                stream.flush()
                os.fsync(stream.fileno())
        key = self.path.read_bytes().strip()
        self.cipher = Fernet(key)
        self.csrf_key = hmac.digest(key, b"piktidy-v2-csrf", "sha256")

    def encrypt(self, value: str) -> str:
        return self.cipher.encrypt(value.encode()).decode()

    def decrypt(self, value: str) -> str:
        try:
            return self.cipher.decrypt(value.encode()).decode()
        except (InvalidToken, UnicodeError):
            raise AppError("KEY_MISMATCH", "无法读取保存的数据，请恢复与数据库对应的密钥。", 500) from None

    def csrf(self, token: str) -> str:
        return hmac.digest(self.csrf_key, token.encode(), "sha256").hex()
