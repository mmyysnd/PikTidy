"""Small, separate HTTP clients for trusted services and public sources."""

from __future__ import annotations

import math
import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import httpx

from ..errors import AppError


class IntegrationError(AppError):
    def __init__(self, code, message, *, retryable=False, uncertain=False, http_status=None, retry_after=None):
        super().__init__(code, message, status=502 if http_status != 429 else 429)
        self.retryable = retryable
        self.uncertain = uncertain
        self.http_status = http_status
        self.retry_after = retry_after


def service_url(value: str) -> str:
    try:
        parsed = urlsplit(value.strip())
        if (
            parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.port == 0
            or parsed.username or parsed.password or parsed.query or parsed.fragment
            or any(ch.isspace() or ord(ch) < 32 for ch in value) or "\\" in value
        ):
            raise ValueError
        return value.strip().rstrip("/")
    except (ValueError, AttributeError):
        raise IntegrationError("invalid_service_url", "请填写完整的 HTTP 或 HTTPS 服务地址。") from None


def proxy_url(value):
    if not value:
        return None
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme not in {"http", "https", "socks5", "socks5h"}
            or not parsed.hostname or parsed.port == 0 or parsed.path not in {"", "/"}
            or parsed.query or parsed.fragment or "\\" in value
            or any(ch.isspace() or ord(ch) < 32 for ch in value)
        ):
            raise ValueError
        httpx.Proxy(value)
    except (ValueError, httpx.InvalidURL, TypeError):
        raise IntegrationError("invalid_proxy", "代理地址需要 HTTP、HTTPS 或 SOCKS5 协议、主机和端口。") from None
    return value


def retry_seconds(value):
    if not value or len(value) > 128:
        return None
    try:
        if value.isascii() and value.isdecimal():
            seconds = int(value)
        else:
            when = parsedate_to_datetime(value)
            if when.tzinfo is None:
                return None
            seconds = int((when - datetime.now(UTC)).total_seconds())
        return min(900, max(1, seconds))
    except (ValueError, TypeError, OverflowError):
        return None


def read_body(response, *, limit=2 * 1024**2, deadline=None):
    """Read raw bytes with one deadline; reject unexpected transport compression."""
    encoding = response.headers.get("content-encoding", "identity").strip().lower()
    length = response.headers.get("content-length")
    if encoding not in {"", "identity"} or (length is not None and (
        not length.isascii() or not length.isdecimal() or len(length) > 12 or int(length) > limit
    )):
        raise IntegrationError("response_too_large", "来源响应大小或编码异常，请稍后重试。")
    if response.is_stream_consumed:
        content = response.content
        if len(content) > limit:
            raise IntegrationError("response_too_large", "来源响应过大。")
        return content
    content = bytearray()
    for chunk in response.iter_raw():
        if deadline is not None and time.monotonic() > deadline:
            raise httpx.ReadTimeout("Response deadline exceeded")
        if len(content) + len(chunk) > limit:
            raise IntegrationError("response_too_large", "来源响应过大。")
        content.extend(chunk)
    return bytes(content)


def direct_client(base_url, *, transport=None, headers=None):
    """OpenList and MetaTube use their own direct, authenticated connections."""
    return httpx.Client(
        base_url=service_url(base_url), trust_env=False, follow_redirects=False,
        headers={"Accept-Encoding": "identity", "User-Agent": "PikTidy/2.0", **(headers or {})},
        timeout=httpx.Timeout(12, connect=4), transport=transport,
    )


class PublicHTTP:
    def __init__(self, hosts, proxy=None, *, transport=None):
        self.hosts = {host.lower() for host in hosts}
        self.client = httpx.Client(
            trust_env=False, follow_redirects=False, proxy=proxy_url(proxy) if transport is None else None,
            transport=transport, headers={"Accept-Encoding": "identity", "User-Agent": "PikTidy/2.0"},
        )

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        self.client.close()

    def checked_url(self, value):
        try:
            url = httpx.URL(value)
            if url.scheme != "https" or url.host not in self.hosts or url.port not in {None, 443} or url.userinfo or url.fragment:
                raise ValueError
            return url
        except (ValueError, httpx.InvalidURL):
            raise IntegrationError("blocked", "来源跳转到不支持的地址，已停止读取。") from None

    def _request(self, method, url, *, params=None, json=None, headers=None, timeout=8, redirects=False, limit=2 * 1024**2):
        if not math.isfinite(timeout) or timeout <= 0:
            raise IntegrationError("timeout", "来源响应超时。", retryable=True)
        deadline = time.monotonic() + min(timeout, 20)
        target = self.checked_url(url)
        try:
            for hop in range(4):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise httpx.ReadTimeout("Response deadline exceeded")
                kwargs = {"params": params if hop == 0 else None, "timeout": httpx.Timeout(remaining, connect=min(4, remaining))}
                if hop == 0 and json is not None:
                    kwargs["json"] = json
                if headers:
                    kwargs["headers"] = headers
                with self.client.stream(method, target, **kwargs) as response:
                    code = response.status_code
                    if code == 429:
                        raise IntegrationError("rate_limited", "来源暂时限流，请稍后再试。", retryable=True,
                                               http_status=code, retry_after=retry_seconds(response.headers.get("retry-after")))
                    if code in {401, 403, 451}:
                        raise IntegrationError("blocked", "来源拒绝访问，已有记录会保留。", http_status=code)
                    if code in {301, 302, 303, 307, 308}:
                        location = response.headers.get("location", "")
                        if not redirects or hop == 3 or not location or len(location) > 4096:
                            raise IntegrationError("blocked", "来源要求跳转，暂时无法读取。", http_status=code)
                        target = self.checked_url(response.url.join(location))
                        continue
                    if code != 200:
                        raise IntegrationError("unavailable", f"来源暂时不可用（HTTP {code}）。", retryable=code >= 500, http_status=code)
                    body = read_body(response, limit=limit, deadline=deadline)
                    return httpx.Response(code, headers=response.headers, content=body, request=response.request)
        except httpx.TimeoutException:
            raise IntegrationError("timeout", "来源响应超时，请稍后再试。", retryable=True) from None
        except httpx.RequestError:
            raise IntegrationError("unavailable", "暂时连不到来源，请检查网络或代理。", retryable=True) from None
        raise IntegrationError("blocked", "来源跳转次数过多。")

    def get(self, url, params=None, *, timeout=8, redirects=False, limit=2 * 1024**2):
        return self._request("GET", url, params=params, timeout=timeout, redirects=redirects, limit=limit)

    def post(self, url, *, params=None, json=None, headers=None, timeout=8, limit=2 * 1024**2):
        return self._request("POST", url, params=params, json=json, headers=headers, timeout=timeout, redirects=False, limit=limit)
