from __future__ import annotations

import hashlib
import hmac
import secrets
import time

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

from .errors import AppError


COOKIE = "piktidy_v2_session"
LIFETIME = 30 * 86400
HASHER = PasswordHasher()


def token_hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


class Auth:
    def __init__(self, store, vault, config, clock=time.time):
        self.store, self.vault, self.config, self.clock = store, vault, config, clock

    def configured(self):
        return bool(self.store.get("auth", "password"))

    def local_allowed(self, request):
        return self.config.local_mode and bool(request.client and request.client.host in {"127.0.0.1", "::1", "testclient"})

    def create_session(self, mode="password"):
        token = secrets.token_urlsafe(32)
        self.store.save("sessions", token_hash(token), {"mode": mode, "created_at": self.clock(), "last_seen": self.clock()})
        return token

    def session(self, token, local_allowed=False):
        if not token or not isinstance(token, str) or len(token) != 43:
            return None
        session = self.store.get("sessions", token_hash(token))
        if not session or self.clock() - session["created_at"] > LIFETIME:
            return None
        if session["mode"] == "local" and not local_allowed:
            return None
        return {"authenticated": True, "local_mode": session["mode"] == "local", "csrf_token": self.vault.csrf(token),
                "password_configured": self.configured()}

    def login(self, password, address):
        now = self.clock()
        key = token_hash(address)
        attempts = self.store.get("auth_attempts", key, {"times": []})
        recent = [value for value in attempts["times"] if value > now - 600]
        if len(recent) >= 10:
            raise AppError("LOGIN_RETRY_LATER", "尝试次数较多，请十分钟后再登录。", 429)
        saved = self.store.get("auth", "password")
        if not saved:
            raise AppError("PASSWORD_NOT_SET", "请在本机设置访问密码后再从其他设备登录。", 403)
        try:
            valid = isinstance(password, str) and len(password.encode()) <= 1024 and HASHER.verify(saved["hash"], password)
        except (InvalidHashError, VerificationError):
            valid = False
        if not valid:
            self.store.save("auth_attempts", key, {"times": [*recent, now]})
            raise AppError("WRONG_PASSWORD", "密码不正确。", 401)
        self.store.delete("auth_attempts", key)
        return self.create_session()

    def change_password(self, current, new, local_allowed=False):
        if not isinstance(new, str) or not 8 <= len(new) <= 256:
            raise AppError("PASSWORD_LENGTH", "访问密码需要 8 到 256 个字符。", 422)
        saved = self.store.get("auth", "password")
        if saved and not local_allowed:
            try:
                valid = isinstance(current, str) and len(current.encode()) <= 1024 and HASHER.verify(saved["hash"], current)
            except (InvalidHashError, VerificationError):
                valid = False
            if not valid:
                raise AppError("WRONG_PASSWORD", "当前密码不正确。", 401)
        with self.store.transaction() as conn:
            self.store.save("auth", "password", {"hash": HASHER.hash(new)}, conn)
            for session in self.store.all("sessions", conn):
                if session["mode"] != "local":
                    self.store.delete("sessions", session["id"], conn)
        return {"password_configured": True}

    def logout(self, token):
        if token:
            self.store.delete("sessions", token_hash(token))

    def require(self, request):
        token = request.cookies.get(COOKIE)
        session = self.session(token, self.local_allowed(request))
        if not session:
            raise AppError("LOGIN_REQUIRED", "请先登录。", 401)
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            provided = request.headers.get("x-csrf-token", "")
            if not provided.isascii() or not hmac.compare_digest(provided, session["csrf_token"]):
                raise AppError("SESSION_EXPIRED", "页面会话已更新，请刷新后继续。", 403)
        return token
