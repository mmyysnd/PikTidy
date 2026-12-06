"""Search two independent catalogues and keep selected resources across restarts."""

from __future__ import annotations

import html
import json
import re
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal
from email.utils import parsedate_to_datetime
from urllib.parse import quote, urlsplit
from uuid import uuid4
import xml.etree.ElementTree as ET

from bs4 import BeautifulSoup

from ..domain import infer_work, parse_magnet
from ..errors import AppError
from ..store import digest
from .transport import IntegrationError, PublicHTTP


CATALOGUES = {
    "sukebei": {"name": "Sukebei", "host": "sukebei.nyaa.si", "spacing": 0.35, "kind": "nyaa", "seederless": False},
    "nyaa": {"name": "Nyaa", "host": "nyaa.si", "spacing": 5, "kind": "nyaa", "seederless": False},
    "bt4g": {"name": "BT4G", "host": "bt4gprx.com", "spacing": 0.8, "kind": "bt4g", "seederless": True},
    "btsow": {"name": "BTSOW", "host": "btsow.lat", "spacing": 0.8, "kind": "btsow", "seederless": True},
}
_VIDEO_CATEGORIES = {"movie", "tv", "av"}
_BT4G_VIDEO_KINDS = {"movie", "video"}
_SIZE_UNITS = {"B": 1, **{f"{unit}B": 1000**power for power, unit in enumerate("KMGT", 1)},
               **{f"{unit}IB": 1024**power for power, unit in enumerate("KMGT", 1)}}


def _count(text):
    cleaned = text.strip()
    if not re.fullmatch(r"(?:[0-9]{1,15}|[0-9]{1,3}(?:,[0-9]{3}){1,4})", cleaned):
        return None
    return int(cleaned.replace(",", ""))


def _size(text):
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*(B|KiB|MiB|GiB|TiB|KB|MB|GB|TB)", text.strip(), re.I)
    if not match:
        return None
    result = int(Decimal(match[1]) * _SIZE_UNITS[match[2].upper()])
    return result if 0 <= result <= 2**53 - 1 else None


def title_labels(title):
    labels = {value.upper() for value in re.findall(r"\b(?:480p|720p|1080p|2160p|4K|UC|HEVC|HDR|WEB-DL|BluRay|REMUX)\b", title, re.I)}
    if "4K" in labels:
        labels.remove("4K")
        labels.add("2160P")
    return sorted(value.lower() if re.fullmatch(r"\d+P", value) else value for value in labels)


def _document(content):
    soup = BeautifulSoup(content, "html.parser")
    if soup.select_one("#challenge-form, #cf-challenge-running, .cf-turnstile") or (soup.title and "just a moment" in soup.title.get_text().casefold()):
        raise IntegrationError("blocked", "来源要求浏览器验证，暂时无法读取；可以粘贴已有磁力。")
    return soup


def parse_catalog(content, provider_id, page=1):
    soup = _document(content)
    table = soup.select_one("table.torrent-list")
    rows = table.select("tbody > tr") if table else []
    if not rows:
        empty = soup.select_one('form input[name="q"]') and any(
            re.fullmatch(r"no\s+results\s+found[.!]?", heading.get_text(" ", strip=True), re.I)
            for heading in soup.select("body > .container > h3, .alert.alert-info")
        )
        if empty:
            return [], None
        raise IntegrationError("parse_error", "来源页面格式已变化，无法读取这次结果。")
    parsed = []
    for row in rows:
        cells = row.find_all("td", recursive=False)
        if len(cells) < 6:
            continue
        names = []
        for link in cells[1].find_all("a", href=True):
            match = re.fullmatch(r"/view/([1-9][0-9]{0,11})", link["href"])
            if match and link.get_text(strip=True):
                names.append((match[1], link.get_text(" ", strip=True)[:500]))
        if not names:
            continue
        identifier, title = names[-1]
        magnet_link = cells[2].select_one('a[href^="magnet:"]')
        uri, infohash, state = None, None, "needs_resolution"
        if magnet_link:
            try:
                magnet = parse_magnet(magnet_link["href"])
                uri, infohash, state = magnet["magnet"], magnet["infohash"], "ready"
            except AppError:
                state = "unavailable"
        published = None
        stamp = cells[4].get("data-timestamp", "")
        if re.fullmatch(r"[1-9][0-9]{0,9}", stamp):
            try:
                published = datetime.fromtimestamp(int(stamp), UTC).isoformat()
            except (ValueError, OverflowError, OSError):
                pass
        parsed.append({
            "provider_id": provider_id, "source_item_id": identifier, "title": title,
            "magnet": uri, "infohash": infohash, "magnet_state": state,
            "size_bytes": _size(cells[3].get_text(strip=True)), "seeders": _count(cells[5].get_text(strip=True)),
            "downloads": _count(cells[7].get_text(strip=True)) if len(cells) >= 8 else None,
            "labels": title_labels(title), "published_at": published,
        })
    if not parsed:
        raise IntegrationError("parse_error", "来源有条目，但没有可识别的标题和链接。")
    next_link = soup.select_one('.pagination li:not(.disabled) a[rel="next"]')
    if not next_link:
        next_link = next((link for link in soup.select(".pagination li:not(.disabled) a[href]") if link.get_text(strip=True) == str(page + 1)), None)
    return parsed, page + 1 if next_link and page < 100 else None


def parse_detail(content):
    soup = _document(content)
    link = soup.select_one('.panel-footer a[href^="magnet:"], .panel a[href^="magnet:"]')
    if not link:
        raise IntegrationError("magnet_unavailable", "这个资源没有可用磁力，可以选择其它版本。")
    return parse_magnet(link["href"])


def parse_bt4g_rss(content, provider_id="bt4g", *, category=None):
    text = content.decode("utf-8", errors="replace") if isinstance(content, (bytes, bytearray)) else str(content)
    if not text.lstrip().startswith(("<rss", "<?xml")):
        _document(content)
        raise IntegrationError("parse_error", "来源页面格式已变化，无法读取这次结果。")
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", text, re.I):
        raise IntegrationError("parse_error", "来源返回了不安全的 XML 内容，已停止读取。")
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        raise IntegrationError("parse_error", "来源页面格式已变化，无法读取这次结果。") from None
    channel = root.find("channel") if root.tag == "rss" else None
    if channel is None:
        raise IntegrationError("parse_error", "来源页面格式已变化，无法读取这次结果。")
    items = channel.findall("item")
    if not items:
        return [], None
    video_only = category in _VIDEO_CATEGORIES
    parsed, filtered = [], 0
    for entry in items:
        title = " ".join((entry.findtext("title") or "").split())[:500]
        if not title:
            continue
        desc = entry.findtext("description") or ""
        parts = [part.strip() for part in re.split(r"<br\s*/?>", desc, flags=re.I) if part.strip()]
        if parts and re.fullmatch(r"[0-9a-f]{40}", parts[-1], re.I):
            parts.pop()
        size_bytes, item_kind = None, None
        for part in reversed(parts[1:] if len(parts) > 1 else parts):
            if size_bytes is None and (parsed_size := _size(part)) is not None:
                size_bytes = parsed_size
            elif item_kind is None and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{1,24}", part):
                item_kind = part.casefold()
            if size_bytes is not None and item_kind is not None:
                break
        if video_only and item_kind and item_kind not in _BT4G_VIDEO_KINDS:
            filtered += 1
            continue
        link = (entry.findtext("link") or "").strip()
        uri, infohash, state = None, None, "unavailable"
        if link:
            try:
                magnet = parse_magnet(link)
                uri, infohash, state = magnet["magnet"], magnet["infohash"], "ready"
            except AppError:
                state = "unavailable"
        guid = (entry.findtext("guid") or "").strip()
        guid_match = re.search(r"/magnet/([A-Za-z0-9_-]{4,128})(?:[/?#]|$)", guid)
        identifier = guid_match[1] if guid_match else (infohash or digest([title])[:32])
        published = None
        pub_text = (entry.findtext("pubDate") or "").strip()
        if pub_text:
            try:
                when = parsedate_to_datetime(pub_text)
                if when.tzinfo is None:
                    when = when.replace(tzinfo=UTC)
                published = when.astimezone(UTC).isoformat()
            except (ValueError, TypeError, OverflowError):
                pass
        parsed.append({
            "provider_id": provider_id, "source_item_id": identifier, "title": title,
            "magnet": uri, "infohash": infohash, "magnet_state": state,
            "size_bytes": size_bytes, "seeders": None, "downloads": None,
            "labels": title_labels(title), "published_at": published,
        })
    if not parsed and not filtered:
        raise IntegrationError("parse_error", "来源有条目，但没有可识别的标题和链接。")
    return parsed, None


def _clean_btsow_title(raw):
    text = html.unescape(re.sub(r"<[^>]+>", "", str(raw or "")))
    cleaned = "".join(
        " " if unicodedata.category(ch) == "Zs" else "" if unicodedata.category(ch) in ("Cc", "Cf", "Cs") else ch
        for ch in text
    )
    return " ".join(cleaned.split())[:500]


def parse_btsow(content, provider_id="btsow", page=1):
    try:
        payload = json.loads(content)
    except (ValueError, UnicodeDecodeError):
        _document(content)
        raise IntegrationError("parse_error", "来源页面格式已变化，无法读取这次结果。") from None
    if not isinstance(payload, dict):
        raise IntegrationError("parse_error", "来源页面格式已变化，无法读取这次结果。")
    code = payload.get("code")
    if code in {401, 403}:
        raise IntegrationError("blocked", "来源拒绝访问，已有记录会保留。", http_status=code)
    if code != 200:
        raise IntegrationError("parse_error", "来源返回异常状态，无法读取这次结果。")
    raw_rows = payload.get("data")
    if raw_rows is None:
        raw_rows = []
    if not isinstance(raw_rows, list):
        raise IntegrationError("parse_error", "来源页面格式已变化，无法读取这次结果。")
    if not raw_rows:
        return [], None
    parsed = []
    for row in raw_rows:
        if not isinstance(row, dict):
            continue
        raw_hash = str(row.get("hash") or "").strip()
        if not re.fullmatch(r"[0-9a-f]{40}", raw_hash, re.I):
            continue
        infohash = raw_hash.lower()
        title = _clean_btsow_title(row.get("name"))
        if not title:
            continue
        try:
            magnet = parse_magnet(f"magnet:?xt=urn:btih:{infohash}&dn={quote(title)}")
        except AppError:
            magnet = parse_magnet(f"magnet:?xt=urn:btih:{infohash}")
        raw_size = row.get("size")
        size_bytes = raw_size if isinstance(raw_size, int) and not isinstance(raw_size, bool) and 0 <= raw_size <= 2**53 - 1 else None
        published = None
        stamp = row.get("lastUpdateTime")
        if isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
            try:
                published = datetime.fromtimestamp(int(stamp), UTC).isoformat()
            except (ValueError, OverflowError, OSError):
                pass
        parsed.append({
            "provider_id": provider_id, "source_item_id": infohash, "title": title,
            "magnet": magnet["magnet"], "infohash": magnet["infohash"], "magnet_state": "ready",
            "size_bytes": size_bytes, "seeders": None, "downloads": None,
            "labels": title_labels(title), "published_at": published,
        })
    if not parsed:
        raise IntegrationError("parse_error", "来源有条目，但没有可识别的标题和链接。")
    return parsed, page + 1 if len(raw_rows) >= 30 and page < 100 else None


class SearchService:
    def __init__(self, store, settings, transport=None):
        self.store, self.settings, self.transport = store, settings, transport
        self.vault = settings.vault
        self.executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="piktidy-search")
        self.lock = threading.Lock()
        self.source_locks = {name: threading.Lock() for name in CATALOGUES}
        self.next_request = dict.fromkeys(CATALOGUES, 0.0)
        self.cooldown_until = dict.fromkeys(CATALOGUES, 0.0)
        self.last_prune = 0.0
        self.detail_locks = {}
        self.btsow_host = CATALOGUES["btsow"]["host"]

    def close(self):
        self.executor.shutdown(wait=True, cancel_futures=True)

    def _run_source(self, provider_id, proxy, action, *, host=None):
        source = CATALOGUES[provider_id]
        active_host = host or source["host"]
        with self.source_locks[provider_id]:
            now = time.monotonic()
            cooldown = self.cooldown_until[provider_id] - now
            if cooldown > 0:
                raise IntegrationError("rate_limited", "来源暂时限流，请稍后再试。", retryable=True, retry_after=int(cooldown) + 1)
            wait = self.next_request[provider_id] - now
            if wait > max(15.0, source["spacing"] * 3):
                raise IntegrationError("rate_limited", "当前搜索排队较多，请稍后再试。", retryable=True, retry_after=int(wait) + 1)
            slot = max(now, self.next_request[provider_id])
            self.next_request[provider_id] = slot + source["spacing"]
        if slot > now:
            time.sleep(slot - now)
        try:
            with PublicHTTP((active_host,), proxy, transport=self.transport) as http:
                return action(http, {**source, "host": active_host})
        except IntegrationError as error:
            if error.code == "rate_limited":
                until = time.monotonic() + min(900, error.retry_after or 30)
                with self.source_locks[provider_id]:
                    self.cooldown_until[provider_id] = max(self.cooldown_until[provider_id], until)
                    self.next_request[provider_id] = max(self.next_request[provider_id], until)
            raise
        finally:
            with self.source_locks[provider_id]:
                self.next_request[provider_id] = max(self.next_request[provider_id], time.monotonic() + source["spacing"])

    def _get(self, provider_id, path, *, params=None, proxy=None):
        return self._run_source(
            provider_id,
            proxy,
            lambda http, source: http.get(f"https://{source['host']}{path}", params, redirects=False).content,
        )

    def _discover_btsow_host(self, proxy, current_host):
        try:
            with PublicHTTP(("tellme.pw",), proxy, transport=self.transport) as http:
                soup = _document(http.get("https://tellme.pw/btsow", redirects=False).content)
        except IntegrationError:
            return None
        candidates = []
        for anchor in soup.select("a[href]"):
            parsed = urlsplit((anchor.get("href") or "").strip())
            host = (parsed.hostname or "").lower()
            if parsed.scheme == "https" and parsed.port is None and re.fullmatch(r"btsow\.[a-z]{2,15}", host) and host != current_host:
                if host not in candidates:
                    candidates.append(host)
        for host in candidates:
            if host != "btsow.com":
                return host
        return candidates[0] if candidates else None

    def _btsow_page(self, provider_id, query, page, proxy):
        def fetch(http, source):
            base = f"https://{source['host']}"
            soup = _document(http.get(f"{base}/", redirects=False).content)
            token_node = soup.select_one('meta[name="csrf-token"]')
            csrf = token_node.get("content", "").strip() if token_node else ""
            if not csrf:
                raise IntegrationError("parse_error", "来源页面缺少访问令牌，无法读取这次结果。")
            response = http.post(
                f"{base}/bts/data/api/search",
                json=[{"search": query}, 30, page],
                headers={
                    "X-Requested-With": "XMLHttpRequest",
                    "X-CSRF-Token": csrf,
                    "Origin": base,
                    "Referer": f"{base}/search/{quote(query, safe='')}",
                },
            )
            return parse_btsow(response.content, provider_id, page)

        current_host = self.btsow_host
        try:
            return self._run_source(provider_id, proxy, fetch, host=current_host)
        except IntegrationError as error:
            if error.code == "blocked" and error.http_status in {301, 302, 303, 307, 308}:
                discovered = self._discover_btsow_host(proxy, current_host)
                if discovered:
                    self.btsow_host = discovered
                    return self._run_source(provider_id, proxy, fetch, host=discovered)
            raise

    def _page(self, provider_id, query, sort, page, proxy, *, category=None):
        source = CATALOGUES[provider_id]
        if source["kind"] == "bt4g":
            params = {"q": query, "page": "rss"}
            if category in _VIDEO_CATEGORIES:
                params["category"] = "movie"
            if sort == "seeders":
                params["orderby"] = "seeders"
            content = self._get(provider_id, "/search", params=params, proxy=proxy)
            return parse_bt4g_rss(content, provider_id, category=category)
        if source["kind"] == "btsow":
            return self._btsow_page(provider_id, query, page, proxy)
        params = {"q": query, "f": 0, "p": page}
        if provider_id == "sukebei" and category == "av":
            params["c"] = "2_2"
        if sort == "seeders":
            params.update({"s": "seeders", "o": "desc"})
        content = self._get(provider_id, "/", params=params, proxy=proxy)
        return parse_catalog(content, provider_id, page)

    @staticmethod
    def public(item):
        return {key: value for key, value in item.items() if key not in {"magnet", "encrypted_magnet", "asset", "resolved_at"}}

    @staticmethod
    def _rank(item, query, sort, category=None):
        relevance = int(query.casefold() in item["title"].casefold())
        category_match = int(infer_work(item["title"])["category"] == category) if category in _VIDEO_CATEGORIES else 0
        seeders = item.get("seeders") if item.get("seeders") is not None else -1
        resolution = max((int(value[:-1]) for value in item.get("labels", []) if re.fullmatch(r"\d+p", value)), default=0)
        score = {"relevance": relevance, "seeders": seeders, "resolution": resolution}[sort]
        return -category_match, -score, -relevance, -seeders, item["title"].casefold(), item["provider_id"], item["source_item_id"]

    def _prune_cache(self):
        now = time.time()
        with self.lock:
            if now - self.last_prune < 600:
                return
            self.last_prune = now
        try:
            with self.store.transaction() as conn:
                for row in self.store.all("search_cursors", conn):
                    if row.get("expires_at", 0) < now:
                        self.store.delete("search_cursors", row["id"], conn)
                cutoff = now - 30 * 86400
                candidates = self.store.all("candidates", conn)
                stale = [row for row in candidates if (row.get("seen_at") or 0) < cutoff]
                if stale:
                    referenced = set()
                    for update in self.store.all("updates", conn):
                        for cand in update.get("candidates", []):
                            if cand.get("id"):
                                referenced.add(cand["id"])
                        if update.get("selected_candidate_id"):
                            referenced.add(update["selected_candidate_id"])
                        for order in update.get("orders", []):
                            if order.get("candidate_id"):
                                referenced.add(order["candidate_id"])
                    for task in self.store.all("tasks", conn):
                        cid = (task.get("source") or {}).get("candidate_id")
                        if cid:
                            referenced.add(cid)
                    for row in stale:
                        if row["id"] not in referenced:
                            self.store.delete("candidates", row["id"], conn)
        except Exception:
            pass

    def _persist(self, item, *, existing_id=None):
        identifier = existing_id or digest([item["provider_id"], item["source_item_id"], item.get("infohash")])[:32]
        prior = self.store.get("candidates", identifier, {})
        document = {**prior, **item, "id": identifier, "seen_at": time.time()}
        if (item.get("downloads") is None and type(prior.get("downloads")) is int
                and prior["downloads"] >= 0):
            # A shortened/partial catalogue row must not erase an earlier
            # actual count. Counts stay attached to this source item, rather
            # than borrowing another catalogue's total for the same hash.
            document["downloads"] = prior["downloads"]
        uri = document.pop("magnet", None)
        if uri:
            document["encrypted_magnet"] = self.vault.encrypt(uri)
        self.store.save("candidates", identifier, document)
        return document

    def search(self, query, category=None, sort="relevance", cursor=None, limit=30, show_zero=False, show_invalid=False):
        query = str(query).strip()
        if not query or len(query) > 180 or any(ord(ch) < 32 for ch in query):
            raise AppError("SEARCH_QUERY", "请输入不超过 180 字的片名、番号或关键词。", 422)
        if sort not in {"relevance", "seeders", "resolution"}:
            raise AppError("SEARCH_SORT", "搜索排序无效。", 422)
        limit = max(1, min(100, int(limit)))
        self._prune_cache()
        config = self.settings.read()
        providers = [name for name in config.get("providers", ["sukebei"]) if name in CATALOGUES]
        if not providers:
            return {"items": [], "providers": [], "next_cursor": None}
        signature = digest([query, category, sort, bool(show_zero), bool(show_invalid), limit, providers])
        if cursor:
            state = self.store.get("search_cursors", cursor)
            if not state or state.get("signature") != signature or state.get("expires_at", 0) < time.time():
                raise AppError("SEARCH_CURSOR_EXPIRED", "分页已过期，请重新搜索。", 409)
        else:
            state = {"signature": signature, "pages": {name: 1 for name in providers}, "backlog": [], "seen": [], "statuses": {}}
        backlog, pages, statuses = list(state["backlog"]), dict(state["pages"]), dict(state["statuses"])
        seen = set(state["seen"])
        if len(backlog) < limit and pages:
            jobs = {
                name: self.executor.submit(self._page, name, query, sort, page, config.get("proxy"), category=category)
                for name, page in pages.items()
            }
            for name, future in jobs.items():
                try:
                    rows, following = future.result(timeout=15)
                except TimeoutError:
                    statuses[name] = {"id": name, "name": CATALOGUES[name]["name"], "status": "timeout", "message": "来源请求超时，请稍后再试。", "retry_after": 15}
                except IntegrationError as error:
                    statuses[name] = {"id": name, "name": CATALOGUES[name]["name"], "status": error.code, "message": error.message, "retry_after": error.retry_after}
                except Exception:
                    statuses[name] = {"id": name, "name": CATALOGUES[name]["name"], "status": "parse_error", "message": "来源暂时无法返回有效结果。"}
                else:
                    statuses[name] = {"id": name, "name": CATALOGUES[name]["name"], "status": "ok"}
                    if following:
                        pages[name] = following
                    else:
                        pages.pop(name)
                    for row in rows:
                        backlog.append(self._persist(row))
        grouped = {}
        for item in backlog:
            if (item.get("seeders") == 0 and not show_zero) or (item.get("magnet_state") == "unavailable" and not show_invalid):
                continue
            key = item.get("infohash") or f"{item['provider_id']}:{item['source_item_id']}"
            if key in seen:
                continue
            if key not in grouped:
                grouped[key] = {**item, "sources": list(item.get("sources") or [item["provider_id"]])}
            else:
                sources = sorted(set(grouped[key]["sources"] + [item["provider_id"]]))
                if self._rank(item, query, "seeders") < self._rank(grouped[key], query, "seeders"):
                    grouped[key] = {**item, "sources": sources}
                else:
                    grouped[key]["sources"] = sources
        ordered = sorted(grouped, key=lambda key: self._rank(grouped[key], query, sort, category=category))
        shown = ordered[:limit]
        output = []
        for key in shown:
            item = self._persist(grouped[key], existing_id=grouped[key]["id"])
            output.append(self.public(item))
        seen.update(shown)
        new_cursor = None
        any_ok = any(row.get("status") == "ok" for row in statuses.values())
        if (ordered[limit:] or (pages and any_ok)) and len(seen) < 3000:
            new_cursor = uuid4().hex
            self.store.save("search_cursors", new_cursor, {
                "signature": signature, "pages": pages, "backlog": [grouped[key] for key in ordered[limit:]],
                "seen": list(seen), "statuses": statuses, "expires_at": time.time() + 1200,
            })
        return {"items": output, "providers": [statuses.get(name, {"id": name, "name": CATALOGUES[name]["name"], "status": "cached"}) for name in providers], "next_cursor": new_cursor}

    def resolve(self, candidate_id):
        with self.lock:
            candidate_lock = self.detail_locks.setdefault(candidate_id, threading.Lock())
        with candidate_lock:
            item = self.store.get("candidates", candidate_id)
            if not item:
                raise AppError("SEARCH_ITEM_MISSING", "这个资源已找不到，请重新搜索。", 404)
            config = self.settings.read()
            enabled = set(config.get("providers", ["sukebei"]))
            if item.get("encrypted_magnet"):
                magnet = parse_magnet(self.vault.decrypt(item["encrypted_magnet"]))
            else:
                if item.get("provider_id") not in enabled and not (set(item.get("sources") or []) & enabled):
                    raise AppError("SEARCH_SOURCE_DISABLED", "这个资源的来源已关闭，请启用后继续。", 409)
                if CATALOGUES[item["provider_id"]]["kind"] != "nyaa":
                    raise AppError("SEARCH_ITEM_MISSING", "这个资源无法补全磁力，请重新搜索。", 404)
                identifier = str(item.get("source_item_id", ""))
                if not re.fullmatch(r"[1-9][0-9]{0,11}", identifier):
                    raise AppError("SEARCH_ITEM_INVALID", "资源标识无效，请重新搜索。", 422)
                try:
                    magnet = parse_detail(self._get(item["provider_id"], "/view/" + identifier, proxy=config.get("proxy")))
                except IntegrationError as error:
                    name = CATALOGUES[item["provider_id"]]["name"]
                    message = error.message if error.message.casefold().startswith(name.casefold()) else f"{name}：{error.message}"
                    raise IntegrationError(
                        error.code,
                        message,
                        retryable=error.retryable,
                        retry_after=error.retry_after,
                        http_status=error.http_status,
                    ) from error
                item = self._persist({**item, "magnet": magnet["magnet"], "infohash": magnet["infohash"], "magnet_state": "ready", "resolved_at": time.time()}, existing_id=candidate_id)
            return {"item": self.public(item), "magnet": magnet["magnet"], "infohash": magnet["infohash"]}
