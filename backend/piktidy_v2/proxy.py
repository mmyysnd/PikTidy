"""Personal proxy sources, encrypted node selection and a managed mihomo core."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .config import writable_path
from .errors import AppError
from .integrations.transport import proxy_url


MODES = {"off", "direct", "node", "subscription"}
UNAVAILABLE_PROXY = "http://127.0.0.1:1"
MAX_SUBSCRIPTION = 5 * 1024**2


def subscription_url(value):
    try:
        parsed = urlsplit(value)
        if (not isinstance(value, str) or len(value) > 8192 or parsed.scheme not in {"http", "https"}
                or not parsed.hostname or parsed.port == 0 or parsed.username or parsed.password
                or parsed.fragment or "\\" in value or any(ord(char) < 33 or ord(char) == 127 for char in value)):
            raise ValueError
        return value
    except (TypeError, ValueError, AttributeError):
        raise AppError("INVALID_SUBSCRIPTION_URL", "请粘贴机场提供的 HTTP 或 HTTPS 订阅链接。", 422) from None


class ProxyManager:
    def __init__(self, store, vault, directory, *, core_factory=None, fetcher=None, tester=None, clock=time.time):
        self.store, self.vault, self.clock = store, vault, clock
        self.directory = writable_path(Path(directory) / "proxy")
        self.core_factory, self.fetcher, self.tester = core_factory, fetcher, tester
        self.lock = threading.RLock()
        self.core = None
        self.core_revision = None
        self.endpoint = None
        self.error = None
        self.retry_at = 0
        self.closed = False
        self.on_change = None

    def _read(self):
        document = self.store.get("network_proxy", "main")
        if document:
            payload = json.loads(self.vault.decrypt(document["encrypted_source"]))
            return {**document, **payload}
        old = self.store.get("secrets", "proxy")
        value = self.vault.decrypt(old["ciphertext"]) if old else ""
        return {"mode": "direct" if value else "off", "saved_mode": "direct" if value else None,
                "input": value, "nodes": [], "selected_node_id": None, "revision": 0,
                "last_refresh_at": None, "warnings": [], "latencies": {}}

    def _persist(self, value, conn=None):
        payload = {"input": value.get("input", ""), "nodes": value.get("nodes", [])}
        document = {key: value.get(key) for key in (
            "mode", "saved_mode", "revision", "selected_node_id", "last_refresh_at", "warnings", "latencies", "test")}
        document["encrypted_source"] = self.vault.encrypt(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        self.store.save("network_proxy", "main", document, conn)

    @property
    def revision(self):
        return self._read().get("revision", 0)

    @property
    def active(self):
        value = self._read()
        return value["mode"] != "off" and bool(value.get("input"))

    def _make_core(self, bootstrap_proxy=None):
        if self.core_factory is None:
            from .mihomo import MihomoCore
            factory = MihomoCore
        else:
            factory = self.core_factory
        return factory(self.directory, bootstrap_proxy=bootstrap_proxy)

    def _running(self):
        if self.core is None:
            return False
        return bool(getattr(self.core, "running", True))

    def _ensure(self, value, *, force=False):
        if value["mode"] not in {"node", "subscription"}:
            return value.get("input") if value["mode"] == "direct" else None
        if self.closed:
            return UNAVAILABLE_PROXY
        if self.core_revision == value["revision"] and self._running() and self.endpoint:
            return self.endpoint
        if not force and self.retry_at > self.clock():
            return UNAVAILABLE_PROXY
        try:
            if self.core is None:
                old = self.store.get("secrets", "proxy")
                bootstrap = self.vault.decrypt(old["ciphertext"]) if old else None
                self.core = self._make_core(bootstrap)
            self.endpoint = self.core.start(value.get("nodes", []), value["selected_node_id"])
            self.core_revision, self.error, self.retry_at = value["revision"], None, 0
            return self.endpoint
        except (AppError, OSError, RuntimeError, ValueError) as error:
            self.error = error.message if isinstance(error, AppError) else "代理核心未能启动，请测试连接后重试。"
            self.retry_at = self.clock() + 30
            return UNAVAILABLE_PROXY

    def connection(self):
        with self.lock:
            value = self._read()
            return self._ensure(value), value.get("revision", 0)

    def effective_url(self):
        return self.connection()[0]

    def start(self):
        from .mihomo import MihomoCore

        with self.lock:
            # Runtime already owns the service instance lock at startup.
            # Also clean crash-gap configs when the saved proxy is disabled.
            MihomoCore.cleanup_orphans(self.directory)
            self.closed = False
            self._ensure(self._read(), force=True)

    def _source_label(self, value):
        mode = value.get("saved_mode") if value["mode"] == "off" else value["mode"]
        if mode == "node":
            return value.get("nodes", [{}])[0].get("name", "已保存节点") if value.get("nodes") else "已保存节点"
        parsed = urlsplit(value.get("input") or "")
        if mode == "subscription":
            return parsed.hostname or "已保存订阅"
        if mode == "direct" and parsed.hostname:
            port = f":{parsed.port}" if parsed.port else ""
            return f"{parsed.scheme}://{parsed.hostname}{port}"
        return ""

    def public(self, *, ensure=True):
        from .proxy_nodes import public_node

        with self.lock:
            value = self._read()
            if ensure and value["mode"] in {"node", "subscription"}:
                self._ensure(value)
            disabled = value["mode"] == "off"
            status = "disabled" if disabled else "error" if self.error else "ready"
            nodes = []
            for node in value.get("nodes", []):
                item = public_node(node)
                latency = (value.get("latencies") or {}).get(item["id"])
                if latency is not None:
                    item["latency_ms"] = latency
                nodes.append(item)
            result = {"mode": value["mode"], "saved_mode": value.get("saved_mode"),
                      "configured": bool(value.get("input")), "source_label": self._source_label(value),
                      "saved_source_label": self._source_label(value), "status": status, "nodes": nodes,
                      "selected_node_id": value.get("selected_node_id"), "last_refresh_at": value.get("last_refresh_at"),
                      "warnings": value.get("warnings") or [], "test": value.get("test"), "message": self.error}
            version = getattr(self.core, "version", None) if self.core else None
            if version:
                result["core_version"] = version
            return result

    def _changed(self):
        if self.on_change:
            self.on_change()

    def _stop_core(self):
        if self.core:
            self.core.close()
        self.core, self.core_revision, self.endpoint = None, None, None

    def save_direct_compat(self, value, *, save=None):
        """Keep existing PATCH /settings callers working without node exposure."""
        if value:
            proxy_url(value)
        with self.lock:
            previous = self._read()
            current = {**previous, "mode": "direct" if value else "off", "revision": previous["revision"] + 1, "test": None}
            if value:
                current.update(input=value, nodes=[], selected_node_id=None, saved_mode="direct", warnings=[], latencies={})
            with self.store.transaction() as conn:
                if save:
                    save(conn)
                self._persist(current, conn)
                if value:
                    self.store.save("secrets", "proxy", {"ciphertext": self.vault.encrypt(value)}, conn)
                else:
                    self.store.delete("secrets", "proxy", conn)
            self._stop_core()
            self.error, self.retry_at = None, 0
            self._changed()

    def _fetch_subscription(self, address, endpoint):
        if self.fetcher:
            result = self.fetcher(address, endpoint)
            content = result if isinstance(result, bytes) else str(result).encode()
            if len(content) > MAX_SUBSCRIPTION:
                raise AppError("SUBSCRIPTION_TOO_LARGE", "订阅内容过大，请使用节点订阅链接。", 422)
            return content
        target = subscription_url(address)
        deadline = time.monotonic() + 30
        try:
            with httpx.Client(trust_env=False, follow_redirects=False, proxy=proxy_url(endpoint),
                              timeout=httpx.Timeout(25, connect=6), headers={"User-Agent": "clash.meta/PikTidy-v2",
                              "Accept": "application/yaml, text/plain, */*", "Accept-Encoding": "identity"}) as client:
                for _ in range(5):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise httpx.ReadTimeout("Subscription response deadline exceeded")
                    with client.stream("GET", target, timeout=httpx.Timeout(remaining, connect=min(6, remaining))) as response:
                        if response.status_code in {301, 302, 303, 307, 308}:
                            target = subscription_url(str(response.url.join(response.headers.get("location", ""))))
                            continue
                        if response.status_code in {401, 403}:
                            raise AppError("SUBSCRIPTION_ACCESS", "订阅链接被拒绝，请检查机场订阅是否有效。", 502)
                        if response.status_code != 200:
                            raise AppError("SUBSCRIPTION_UNAVAILABLE", "暂时无法读取订阅，当前节点会保留。", 502)
                        content = bytearray()
                        for chunk in response.iter_bytes():
                            if time.monotonic() > deadline:
                                raise httpx.ReadTimeout("Subscription response deadline exceeded")
                            content.extend(chunk)
                            if len(content) > MAX_SUBSCRIPTION:
                                raise AppError("SUBSCRIPTION_TOO_LARGE", "订阅内容过大，请使用节点订阅链接。", 422)
                        return bytes(content)
                raise AppError("SUBSCRIPTION_REDIRECT", "订阅跳转次数过多，请使用机场提供的最终订阅链接。", 502)
        except httpx.RequestError:
            raise AppError("SUBSCRIPTION_NETWORK", "订阅读取失败，请检查网络和当前代理；已保存节点会保留。", 502) from None

    def configure(self, body):
        from .proxy_nodes import node_id, parse_node, parse_subscription_with_warnings

        mode = body.get("mode")
        if not isinstance(mode, str) or mode not in MODES:
            raise AppError("INVALID_PROXY_MODE", "请选择代理地址、单条节点或机场订阅。", 422)
        text = body.get("input", "")
        if not isinstance(text, str) or len(text) > 65536:
            raise AppError("INVALID_PROXY_INPUT", "代理内容格式无效，请重新粘贴链接。", 422)
        text = text.strip()
        with self.lock:
            previous = self._read()
            if mode == "off":
                value = {**previous, "mode": "off", "revision": previous["revision"] + 1, "test": None}
                with self.store.transaction() as conn:
                    self._persist(value, conn)
                    self.store.delete("secrets", "proxy", conn)
                self._stop_core()
                self.error, self.retry_at = None, 0
                self._changed()
                return self.public(ensure=False)
            original_mode = previous.get("saved_mode") if previous["mode"] == "off" else previous["mode"]
            if not text:
                if original_mode != mode or not previous.get("input"):
                    raise AppError("PROXY_INPUT_NEEDED", "请填写这个来源的代理或订阅链接。", 422)
                text = previous["input"]
            nodes, warnings = [], []
            refreshed = False
            if mode == "direct":
                proxy_url(text)
            elif mode == "node":
                nodes = [parse_node(text)]
            else:
                subscription_url(text)
                if not body.get("refresh") and text == previous.get("input") and original_mode == mode and previous.get("nodes"):
                    nodes, warnings = previous["nodes"], previous.get("warnings", [])
                else:
                    fetch_proxy = None if body.get("direct") else self._ensure(previous)
                    content = self._fetch_subscription(text, fetch_proxy)
                    nodes, skipped = parse_subscription_with_warnings(content)
                    warnings = [f"订阅中的 {len(skipped)} 个无效或不支持的节点已跳过。"] if skipped else []
                    refreshed = True
            selected = previous.get("selected_node_id")
            if nodes and selected not in {node_id(node) for node in nodes}:
                selected = node_id(nodes[0])
            value = {"mode": mode, "saved_mode": mode, "input": text, "nodes": nodes,
                     "selected_node_id": selected if nodes else None, "warnings": warnings, "latencies": {},
                     "revision": previous["revision"] + 1, "test": None,
                     "last_refresh_at": (self.clock() if refreshed else previous.get("last_refresh_at")) if mode == "subscription" else None}
            bootstrap = self._ensure(previous) if nodes else None
            if bootstrap == UNAVAILABLE_PROXY:
                bootstrap = None
            old_core = self.core
            candidate = None
            try:
                if nodes:
                    candidate = self._make_core(bootstrap)
                    endpoint = candidate.start(nodes, selected)
                else:
                    endpoint = text
                with self.store.transaction() as conn:
                    self._persist(value, conn)
                    if mode == "direct":
                        self.store.save("secrets", "proxy", {"ciphertext": self.vault.encrypt(text)}, conn)
                    else:
                        self.store.delete("secrets", "proxy", conn)
            except BaseException:
                if candidate:
                    candidate.close()
                raise
            if mode == "direct":
                self._stop_core()
            else:
                self.core = candidate
                self.endpoint, self.core_revision = endpoint, value["revision"]
                if old_core and old_core is not candidate:
                    old_core.close()
            self.error, self.retry_at = None, 0
            self._changed()
            return self.public(ensure=False)

    def refresh(self, *, direct=False):
        with self.lock:
            value = self._read()
            has_saved_sub = value["mode"] == "off" and value.get("saved_mode") == "subscription" and bool(value.get("input"))
            if value["mode"] != "subscription" and not (direct and has_saved_sub):
                raise AppError("SUBSCRIPTION_NOT_ACTIVE", "先保存并启用一个机场订阅。", 409)
            return self.configure({"mode": "subscription", "refresh": True, "direct": bool(direct)})

    def select(self, identifier):
        from .proxy_nodes import node_id

        if not isinstance(identifier, str) or len(identifier) != 32:
            raise AppError("PROXY_NODE_MISSING", "这个节点已不在当前订阅中，请重新选择。", 409)
        with self.lock:
            value = self._read()
            if value["mode"] not in {"node", "subscription"} or identifier not in {node_id(node) for node in value.get("nodes", [])}:
                raise AppError("PROXY_NODE_MISSING", "这个节点已不在当前订阅中，请重新选择。", 409)
            if self._ensure(value, force=True) == UNAVAILABLE_PROXY:
                raise AppError("PROXY_CORE_UNAVAILABLE", self.error, 502)
            old_id = value["selected_node_id"]
            self.core.select(identifier)
            value.update(selected_node_id=identifier, revision=value["revision"] + 1, test=None)
            try:
                self._persist(value)
            except BaseException:
                try:
                    self.core.select(old_id)
                except (AppError, OSError, RuntimeError):
                    self.core_revision = None
                    self.error = "节点切换未完成，请测试连接后继续。"
                raise
            self.core_revision = value["revision"]
            self._changed()
            return self.public(ensure=False)

    def test(self):
        with self.lock:
            value = self._read()
            if value["mode"] == "off":
                raise AppError("PROXY_DISABLED", "先启用代理再测试连接。", 409)
            endpoint = self._ensure(value, force=True)
            started = time.monotonic()
            try:
                if endpoint == UNAVAILABLE_PROXY:
                    raise AppError("PROXY_CORE_UNAVAILABLE", "代理核心未启动。", 502)
                if self.tester:
                    self.tester(endpoint)
                else:
                    with httpx.Client(proxy=proxy_url(endpoint), trust_env=False, follow_redirects=False,
                                      timeout=httpx.Timeout(12, connect=5)) as client:
                        response = client.get("https://www.gstatic.com/generate_204")
                        if response.status_code not in {200, 204}:
                            raise AppError("PROXY_TEST_FAILED", "测试来源没有返回成功响应。", 502)
                latency = max(1, round((time.monotonic() - started) * 1000))
                value["test"] = {"ok": True, "latency_ms": latency}
                if value.get("selected_node_id"):
                    value.setdefault("latencies", {})[value["selected_node_id"]] = latency
                self.error = None
            except (AppError, httpx.RequestError):
                value["test"] = {"ok": False, "message": "代理连接未成功，请换一个节点或检查代理地址。"}
            self._persist(value)
            return self.public(ensure=False)

    def close(self):
        with self.lock:
            self.closed = True
            self._stop_core()
