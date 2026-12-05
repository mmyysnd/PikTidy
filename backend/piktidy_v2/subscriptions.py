from __future__ import annotations

import re
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

from .catalog_codes import code_search_terms
from .domain import (
    code_key,
    parse_metatube_providers,
    parse_source_ids,
    split_terms,
    text_key,
    work_history_key,
    work_history_keys,
)
from .errors import AppError
from .integrations.search import CATALOGUES
from .store import digest


PROVIDERS = {"series": {"tvmaze", "bangumi"}, "actor": {"r18dev", "metatube"}}
FLAGS = {"trailer", "collection", "vr", "remaster"}
_COMMENTARY_SPAM = re.compile(
    r"(?:AV\s*解[說説说]|电影解[說説说]|電影解[說説说]|剧情解[說説说]|劇情解[說説说]|[\[【\(]解[說説说][\]】\)])",
    re.I,
)
_MULTI_CODE_EXCLUDED = frozenset({
    "H", "X", "HDR", "SDR", "BT", "MP", "AC", "AAC", "DTS", "UTF", "ISO", "WIN",
    "DVD", "VCD", "CD", "DISC", "DISK", "PART", "VOL", "EP", "SP", "OVA", "OAD",
    "HD", "FHD", "UHD", "WEB", "FPS", "AV",
})


def _has_multi_code_bundle(work, title):
    if work.get("category") != "av" or not work.get("code"):
        return False
    raw_code = str(work["code"]).strip()
    allowed = {code_key(raw_code)}
    if raw_code.upper().startswith("TK") and raw_code[2:].lstrip("-_ "):
        allowed.add(code_key(raw_code[2:].lstrip("-_ ")))
    other_codes = set()
    normalized = unicodedata.normalize("NFKC", title)
    for match in re.finditer(r"(?<![A-Z0-9])([A-Z]{2,6})-0*(\d{2,6})(?![A-Z0-9])", normalized, re.I):
        prefix, digits = match[1].upper(), int(match[2])
        if prefix in _MULTI_CODE_EXCLUDED or digits == 0:
            continue
        found = code_key(f"{prefix}-{digits}")
        if found and found not in allowed:
            other_codes.add(found)
    return len(other_codes) >= 2


class Subscriptions:
    """Persistent release inbox. Feed checks and searches never create downloads."""

    def __init__(self, store, settings, search, releases, automatic=True, clock=time.time):
        self.store, self.settings, self.search, self.releases = store, settings, search, releases
        self.automatic, self.clock = automatic, clock
        self.checking, self.searching = set(), set()
        self.lock = threading.RLock()
        self.stopping = threading.Event()
        self.thread = None

    def _subscription(self, identifier):
        result = self.store.get("subscriptions", identifier)
        if not result:
            raise AppError("SUBSCRIPTION_NOT_FOUND", "这条订阅已经移除。", 404)
        return result

    def _update(self, identifier, conn=None):
        result = self.store.get("updates", identifier, conn=conn)
        if result and result.get("merged_into"):
            result = self.store.get("updates", result["merged_into"], conn=conn)
        if not result:
            raise AppError("UPDATE_NOT_FOUND", "这条更新已经移除。", 404)
        return result

    def _validate(self, body, existing=None):
        result = {"kind": "series", "provider": "tvmaze", "source_id": "", "source_ids": [],
                  "search_aliases": [], "metatube_providers": [], "title": "",
                  "start_season": None, "start_episode": None, "include_specials": False,
                  "start_date": None, "exclude": ["trailer", "collection"],
                  "interval_minutes": 720, "paused": False, **(existing or {}), **body}
        kind, provider = result["kind"], result["provider"]
        if kind not in PROVIDERS or provider not in PROVIDERS[kind]:
            raise AppError("INVALID_SUBSCRIPTION", "请选择演员或剧集，以及对应的发行来源。", 422)
        raw_sources = body["source_ids"] if body.get("source_ids") is not None else (
            body["source_id"] if "source_id" in body else (result.get("source_ids") or result.get("source_id"))
        )
        source_ids = parse_source_ids(provider, raw_sources)
        result["source_ids"] = source_ids
        result["source_id"] = ", ".join(source_ids)
        raw_aliases = body["search_aliases"] if "search_aliases" in body else result.get("search_aliases", [])
        result["search_aliases"] = split_terms(
            raw_aliases, max_items=10, max_length=160,
            code="INVALID_ALIAS", message="搜索别名格式无效，每项最多 160 个字符。",
        ) if raw_aliases is not None else []
        if provider == "metatube":
            raw_sub = body["metatube_providers"] if "metatube_providers" in body else result.get("metatube_providers")
            if not raw_sub and "metatube_providers" not in body:
                result["metatube_providers"] = ["FANZA"]
            else:
                result["metatube_providers"] = parse_metatube_providers(raw_sub)
        else:
            result["metatube_providers"] = []
        if not isinstance(result["title"], str) or len(result["title"]) > 180:
            raise AppError("INVALID_TITLE", "订阅名称最多 180 个字符。", 422)
        for key in ("include_specials", "paused"):
            if type(result[key]) is not bool:
                raise AppError("INVALID_SUBSCRIPTION", "订阅开关格式无效。", 422)
        if kind == "actor" and result.get("start_date"):
            try:
                datetime.strptime(result["start_date"], "%Y-%m-%d")
            except (ValueError, TypeError):
                raise AppError("INVALID_DATE", "起始日期请填写为 YYYY-MM-DD。", 422) from None
        for key, minimum in (("start_season", 0), ("start_episode", 1)):
            value = result[key]
            if value is not None and (type(value) is not int or not minimum <= value <= 999):
                raise AppError("INVALID_EPISODE", "季和集需要为有效整数。", 422)
        if not isinstance(result["exclude"], list) or any(x not in FLAGS for x in result["exclude"]):
            raise AppError("INVALID_FILTER", "发行过滤选项无效。", 422)
        value = result["interval_minutes"]
        if type(value) is not int or not 30 <= value <= 10080:
            raise AppError("INVALID_INTERVAL", "检查间隔请设为 30 分钟到 7 天。", 422)
        return result

    def _ensure_unique(self, result, exclude_id=None):
        wanted = (result["kind"], result["provider"], tuple(sorted(text_key(x) for x in result["source_ids"])))
        for row in self.store.all("subscriptions"):
            if exclude_id and row["id"] == exclude_id:
                continue
            existing_ids = row.get("source_ids") or split_terms(row.get("source_id") or "", max_items=0)
            current = (row["kind"], row["provider"], tuple(sorted(text_key(x) for x in existing_ids)))
            if current == wanted:
                raise AppError("ALREADY_SUBSCRIBED", "已经订阅这个对象了。", 409, {"subscription": self._public_subscription(row)})

    def create(self, body):
        result = self._validate(body)
        self._ensure_unique(result)
        identifier = str(uuid4())
        result.update(id=identifier, revision=1, created_at=self.clock(), next_refresh_at=self.clock(),
                      source_title=None, last_success_at=None, last_attempt_at=None, continuation=None,
                      detail_checked=[], reconcile_pending=False)
        self.store.save("subscriptions", identifier, result)
        return self._public_subscription(result)

    def patch(self, identifier, changes):
        current = self._subscription(identifier)
        result = self._validate(changes, current)
        current_ids = current.get("source_ids") or split_terms(current.get("source_id") or "", max_items=0)
        current_mt = (current.get("metatube_providers") or ["FANZA"]) if current["provider"] == "metatube" else []
        changed_source = (
            result["kind"] != current["kind"]
            or result["provider"] != current["provider"]
            or result["source_ids"] != current_ids
            or result["metatube_providers"] != current_mt
        )
        changed_filters = (
            result.get("start_date") != current.get("start_date")
            or result.get("start_season") != current.get("start_season")
            or result.get("start_episode") != current.get("start_episode")
            or result.get("include_specials") != current.get("include_specials")
            or set(result.get("exclude", [])) != set(current.get("exclude", []))
        )
        if changed_source:
            self._ensure_unique(result, exclude_id=identifier)
            result["continuation"] = None
            result["detail_checked"] = []
            result["source_title"] = None
            result["last_check"] = None
            result["last_success_at"] = None
            result["last_attempt_at"] = None
        if changed_source or changed_filters:
            result["reconcile_pending"] = True
            result["reconcile_seen"] = []
        result.update(revision=current.get("revision", 1) + 1, next_refresh_at=self.clock())
        self.store.save("subscriptions", identifier, result)
        return self._public_subscription(result)

    @staticmethod
    def _history_compatible(key, left_work, right_work):
        if not key.startswith("tv:title:"):
            return True
        left_year = (left_work or {}).get("year")
        right_year = (right_work or {}).get("year")
        return not (left_year and right_year and left_year != right_year)

    def _save_owned_work(self, work, conn, item=None, aliases=()):
        key = work_history_key(work)
        if key:
            merged_aliases = list(dict.fromkeys([
                *((item or {}).get("title_aliases") or []),
                *(aliases or ()),
            ]))
            self.store.save("owned_works", key, {
                "id": key, "work": work, "title_aliases": merged_aliases, "owned_at": self.clock(),
            }, conn)
        return key

    def _clear_owned_work(self, work, item, conn, aliases=()):
        target_keys = set(work_history_keys(work, item, aliases=aliases))
        for key in target_keys:
            self.store.delete("owned_works", key, conn)
        for row in self.store.all("owned_works", conn):
            row_keys = work_history_keys(row.get("work"), row)
            if any(
                rkey in target_keys and self._history_compatible(rkey, work, row.get("work"))
                for rkey in row_keys
            ):
                self.store.delete("owned_works", row["id"], conn)

    def _detach_from_updates(self, identifier, subscription, conn, *, predicate=None):
        updates = self.store.all("updates", conn)
        removed_ids = set()
        for item in updates:
            if item.get("merged_into") or identifier not in item.get("subscription_ids", []):
                continue
            if predicate and not predicate(item):
                continue
            origins = [source for source in item.get("source_subscriptions", [])
                       if source.get("subscription_id") == identifier]
            if not origins or any(source.get("provider") == subscription["provider"]
                                  and source.get("source_id") == subscription["source_id"] for source in origins):
                self._remember_source(item, subscription)
            item["subscription_ids"].remove(identifier)
            if not item["subscription_ids"]:
                if item.get("state") == "owned":
                    self._save_owned_work(item.get("work"), conn, item=item, aliases=subscription.get("search_aliases") or ())
                removed_ids.add(item["id"])
                self.store.delete("updates", item["id"], conn)
            else:
                item["source_removed"] = False
                self.store.save("updates", item["id"], item, conn)
        if removed_ids:
            for item in updates:
                if item.get("merged_into") in removed_ids:
                    self.store.delete("updates", item["id"], conn)

    def delete(self, identifier):
        subscription = self._subscription(identifier)
        with self.store.transaction() as conn:
            self.store.delete("subscriptions", identifier, conn)
            self._detach_from_updates(identifier, subscription, conn)
        return {"deleted": True}

    def _public_subscription(self, row):
        source_ids = row.get("source_ids")
        if not isinstance(source_ids, list) or not source_ids:
            source_ids = split_terms(row.get("source_id") or "", max_items=0)
        aliases = row.get("search_aliases")
        mt_providers = row.get("metatube_providers")
        if row.get("provider") == "metatube":
            mt_providers = list(mt_providers) if isinstance(mt_providers, list) and mt_providers else ["FANZA"]
        else:
            mt_providers = []
        return {**row, "source_ids": source_ids, "search_aliases": aliases if isinstance(aliases, list) else [],
                "metatube_providers": mt_providers,
                "checking": row["id"] in self.checking, "more_pending": bool(row.get("continuation"))}

    @staticmethod
    def _source(subscription):
        return {"subscription_id": subscription["id"], "provider": subscription["provider"],
                "source_id": subscription["source_id"],
                "title": subscription.get("title") or subscription.get("source_title") or subscription["source_id"]}

    def _remember_source(self, item, subscription, release=None):
        source = self._source(subscription)
        sources = item.setdefault("source_subscriptions", [])
        existing = next((row for row in sources if row.get("subscription_id") == subscription["id"]
                         and row.get("provider") == subscription["provider"]
                         and row.get("source_id") == subscription["source_id"]), None)
        if existing:
            existing.update(source)
        else:
            sources.append(source)
        if release:
            identities = release.get("source_identities") or ([release["source_identity"]] if release.get("source_identity") else [])
            stored = item.setdefault("source_identities", [])
            for identity in identities:
                if identity not in stored:
                    stored.append(identity)

    def check_all(self):
        rules = self.store.all("subscriptions")
        provider_locks: dict[str, threading.Lock] = {}
        for rule in rules:
            provider_locks.setdefault(rule["provider"], threading.Lock())

        def run_one(rule):
            entry = {"subscription_id": rule["id"], "title": self._source(rule)["title"], "provider": rule["provider"]}
            if rule.get("paused"):
                return {**entry, "status": "paused", "message": "订阅已暂停，本次未检查。"}
            with provider_locks[rule["provider"]]:
                try:
                    result = self.check(rule["id"])
                except AppError as error:
                    return {**entry, "status": "failed", "message": error.message, "code": error.code,
                            "checked_at": self.clock()}
                else:
                    checked = result.get("subscription", {}).get("last_check") or {}
                    return {**entry, "status": "checking" if result.get("checking") else "ok",
                            "seen": result.get("seen", 0), "matched": result.get("matched", 0),
                            "filtered": result.get("filtered", 0), "added": result.get("added", 0),
                            "message": checked.get("message"), "checked_at": checked.get("at") or self.clock()}

        if len(provider_locks) <= 1 or len(rules) <= 1:
            items = [run_one(rule) for rule in rules]
        else:
            with ThreadPoolExecutor(max_workers=min(4, len(provider_locks)), thread_name_prefix="piktidy-check") as pool:
                items = list(pool.map(run_one, rules))
        return {"checked": sum(item["status"] == "ok" for item in items),
                "failed": sum(item["status"] == "failed" for item in items),
                "skipped": sum(item["status"] in {"paused", "checking"} for item in items),
                "added": sum(item.get("added", 0) for item in items), "items": items}

    def list(self):
        health = self.store.all("provider_health")
        if hasattr(self.releases, "health"):
            live = self.releases.health()
            if isinstance(live, dict):
                live = [{"provider": k, **v} for k, v in live.items() if isinstance(v, dict)]
            for item in live or []:
                key = item.get("provider") or item.get("id")
                prior = next((value for value in health if (value.get("provider") or value.get("id")) == key), None)
                if prior:
                    prior.update(item)
                else:
                    health.append(item)
        return {"items": [self._public_subscription(row) for row in self.store.all("subscriptions")],
                "health": health, "automatic": self.automatic}

    def _eligible(self, release, subscription, timezone):
        released = release.get("release_date") or release.get("date")
        if not released:
            return False
        try:
            date = datetime.strptime(released[:10], "%Y-%m-%d").date()
            today = datetime.fromtimestamp(self.clock(), ZoneInfo(timezone)).date()
        except (ValueError, TypeError):
            return False
        if date > today:
            return False
        if subscription.get("start_date") and released < subscription["start_date"]:
            return False
        if set(release.get("flags", [])) & set(subscription.get("exclude", [])):
            return False
        work = release.get("work", {})
        special = work.get("season") == 0 or release.get("special") or "special" in release.get("flags", [])
        if special and not subscription["include_specials"]:
            return False
        if subscription["kind"] == "series" and not special:
            season, episode = work.get("season"), work.get("episode")
            start_s, start_e = subscription.get("start_season"), subscription.get("start_episode")
            if start_s is not None and season is not None:
                if season < start_s or (season == start_s and start_e is not None and episode is not None and episode < start_e):
                    return False
            elif start_e is not None and episode is not None and episode < start_e:
                return False
        return True

    def _item_key(self, release, subscription):
        work = release["work"]
        if work.get("category") == "av" and work.get("code"):
            from .domain import code_key
            # Release identity is independent of network configuration. This is
            # also called while an inbox/import transaction owns the DB writer.
            return "av:" + code_key(work["code"])
        # Episode identity includes source namespace. A sequel or a special cannot steal another episode's history.
        return digest([subscription["provider"], work.get("metadata_id") or subscription["source_id"],
                       work.get("season"), work.get("episode"),
                       (work.get("source_episode_id") or release.get("id")) if work.get("episode") is None else None])

    def _network_revision(self, conn=None):
        # This also runs while holding the DB writer. Reading saved state avoids
        # acquiring the proxy manager lock or starting a core inside a transaction.
        return self.store.get("network_proxy", "main", {}, conn).get("revision", 0)

    @staticmethod
    def _cooldown(health, now):
        return (health.get("retry_at") or 0) if health.get("status") == "rate_limited" and (health.get("retry_at") or 0) > now else 0

    @staticmethod
    def _stored_item_eligible(item, subscription):
        from .integrations.releases import release_flags

        released = item.get("release_date")
        if released and subscription.get("start_date") and released[:10] < subscription["start_date"]:
            return False
        if set(release_flags(item.get("title") or "")) & set(subscription.get("exclude", [])):
            return False
        if subscription["kind"] == "series":
            work = item.get("work") or {}
            season, episode = work.get("season"), work.get("episode")
            special = season == 0
            if special:
                return bool(subscription.get("include_specials"))
            start_s, start_e = subscription.get("start_season"), subscription.get("start_episode")
            if start_s is not None and season is not None:
                if season < start_s or (season == start_s and start_e is not None and episode is not None and episode < start_e):
                    return False
            elif start_e is not None and episode is not None and episode < start_e:
                return False
        return True

    def check(self, identifier):
        subscription = self._subscription(identifier)
        health = self.store.get("provider_health", subscription["provider"], {})
        if self._cooldown(health, self.clock()):
            error = AppError("SOURCE_COOLDOWN", "发行来源正在限流，稍后会继续检查。", 429,
                             {"retry_at": health["retry_at"]}, retryable=True)
            subscription["last_check"] = {"status": "failed", "provider": subscription["provider"],
                                          "source_id": subscription["source_id"], "at": self.clock(),
                                          "code": error.code, "message": error.message}
            self.store.save("subscriptions", identifier, subscription)
            raise error
        with self.lock:
            if identifier in self.checking:
                return {"subscription": self._public_subscription(self._subscription(identifier)),
                        "provider": subscription["provider"], "seen": 0, "added": 0, "checking": True}
            self.checking.add(identifier)
        now = self.clock()
        seen = matched = added = 0
        try:
            network_revision = None if subscription["provider"] == "metatube" else self._network_revision()
            feed = self.releases.fetch(subscription)
            timezone = feed.get("timezone") or self.settings.read(network=False)["timezone"]
            with self.store.transaction() as conn:
                current = self.store.get("subscriptions", identifier, conn=conn)
                if not current or current.get("revision") != subscription.get("revision"):
                    raise AppError("SUBSCRIPTION_CHANGED", "订阅已更新，下一次会使用新设置检查。", 409)
                network_changed = network_revision is not None and self._network_revision(conn) != network_revision
                prior = {row.get("item_key"): row for row in self.store.all("updates", conn) if not row.get("merged_into")}
                owned_by_key = {}
                for owned_row in self.store.all("owned_works", conn):
                    for okey in set([owned_row["id"], *work_history_keys(owned_row.get("work"), owned_row)]):
                        owned_by_key.setdefault(okey, []).append(owned_row)
                tasks_by_key = {}
                for task in sorted(self.store.all("tasks", conn), key=lambda row: (row.get("created_at") or 0, row["id"])):
                    if not task.get("work") or task.get("state") in {"failed", "skipped"}:
                        continue
                    for task_key in work_history_keys(task["work"]):
                        tasks_by_key.setdefault(task_key, []).append(task)
                matched_keys = set()
                sub_aliases = current.get("search_aliases") or ()
                for release in feed.get("releases", []):
                    seen += 1
                    if not self._eligible(release, subscription, timezone):
                        continue
                    matched += 1
                    key = self._item_key(release, subscription)
                    matched_keys.add(key)
                    release_keys = work_history_keys(release["work"], release, aliases=sub_aliases)
                    is_owned = any(
                        self._history_compatible(rkey, release["work"], owned_row.get("work"))
                        for rkey in release_keys
                        for owned_row in owned_by_key.get(rkey, ())
                    )
                    matched_tasks, seen_task_ids = [], set()
                    for rkey in release_keys:
                        for task in tasks_by_key.get(rkey, []):
                            if (task["id"] not in seen_task_ids
                                    and self._history_compatible(rkey, release["work"], task.get("work"))):
                                seen_task_ids.add(task["id"])
                                matched_tasks.append(task)
                    release_aliases = [alias.strip() for alias in (release.get("title_aliases") or [])
                                       if isinstance(alias, str) and alias.strip()]
                    item = prior.get(key)
                    if item:
                        if identifier not in item.get("subscription_ids", []):
                            item.setdefault("subscription_ids", []).append(identifier)
                        self._remember_source(item, subscription, release)
                        if release_aliases:
                            existing_aliases = item.setdefault("title_aliases", [])
                            seen_aliases = {text_key(alias) for alias in existing_aliases}
                            for alias in release_aliases:
                                alias_key = text_key(alias)
                                if alias_key not in seen_aliases:
                                    seen_aliases.add(alias_key)
                                    existing_aliases.append(alias)
                        if item.get("state") not in {"ignored", "owned"}:
                            if is_owned:
                                item["state"] = "owned"
                                item["next_search_at"] = None
                            elif matched_tasks:
                                existing_orders = item.setdefault("orders", [])
                                existing_ids = {entry.get("task_id") for entry in existing_orders}
                                for task in matched_tasks:
                                    if task["id"] not in existing_ids:
                                        existing_orders.append({
                                            "task_id": task["id"],
                                            "candidate_id": (task.get("source") or {}).get("candidate_id"),
                                        })
                                        existing_ids.add(task["id"])
                                item["task_id"] = existing_orders[-1]["task_id"]
                                item["selected_candidate_id"] = existing_orders[-1].get("candidate_id")
                                if item["state"] in {"waiting_candidates", "ready"}:
                                    item["state"] = "queued"
                                    item["next_search_at"] = None
                        self.store.save("updates", item["id"], item, conn)
                        continue
                    orders = [{
                        "task_id": task["id"],
                        "candidate_id": (task.get("source") or {}).get("candidate_id"),
                    } for task in matched_tasks]
                    initial_state = "owned" if is_owned else ("queued" if orders else "waiting_candidates")
                    item_id = str(uuid4())
                    item = {"id": item_id, "item_key": key, "revision": 1,
                            "title": release.get("title") or release["work"].get("title", ""),
                            "release_date": release.get("release_date") or release.get("date"), "work": release["work"],
                            "title_aliases": list(dict.fromkeys(release_aliases)),
                            "state": initial_state, "candidates": [], "subscription_ids": [identifier],
                            "created_at": now, "last_search_at": None,
                            "next_search_at": None if initial_state in {"owned", "queued"} else now,
                            "search_query": None, "search_message": None, "orders": orders}
                    if orders:
                        item["task_id"] = orders[-1]["task_id"]
                        item["selected_candidate_id"] = orders[-1].get("candidate_id")
                    self._remember_source(item, subscription, release)
                    self.store.save("updates", item_id, item, conn)
                    prior[key] = item
                    added += 1
                has_more = bool(feed.get("continuation"))
                is_partial = bool(feed.get("partial"))
                reconcile_pending = bool(current.get("reconcile_pending"))
                accumulated_keys = set(current.get("reconcile_seen") or []) | matched_keys if reconcile_pending else matched_keys
                reconcile_all = reconcile_pending and not has_more and not is_partial

                def is_stale(entry):
                    if entry.get("item_key") in accumulated_keys:
                        return False
                    if reconcile_all:
                        return True
                    origins = [source for source in entry.get("source_subscriptions", [])
                               if source.get("subscription_id") == identifier]
                    if origins and not any(source.get("provider") == current["provider"]
                                           and source.get("source_id") == current["source_id"] for source in origins):
                        return True
                    return not self._stored_item_eligible(entry, current)

                self._detach_from_updates(identifier, current, conn, predicate=is_stale)
                current.update(last_attempt_at=now, last_success_at=now,
                               source_title=feed.get("title") or current.get("source_title"),
                               continuation=feed.get("continuation"),
                               detail_checked=feed.get("detail_checked", []) if has_more else [])
                if not network_changed:
                    if reconcile_pending and (has_more or is_partial):
                        current["reconcile_pending"] = True
                        current["reconcile_seen"] = sorted(accumulated_keys)
                    else:
                        current["reconcile_pending"] = False
                        current["reconcile_seen"] = []
                delay = 30 if feed.get("continuation") else current["interval_minutes"] * 60
                if isinstance(feed.get("retry_after"), (int, float)) and feed["retry_after"] > 0:
                    delay = min(delay, feed["retry_after"])
                current["next_refresh_at"] = (min(current.get("next_refresh_at") or self.clock(), self.clock()) if network_changed
                                              else self.clock() + delay)
                if not network_changed:
                    current["last_check"] = {"status": "ok", "provider": subscription["provider"],
                                             "source_id": subscription["source_id"], "at": self.clock(),
                                             "seen": seen, "matched": matched, "filtered": seen - matched,
                                             "added": added, "message": feed.get("message")}
                self.store.save("subscriptions", identifier, current, conn)
                prior_health = self.store.get("provider_health", subscription["provider"], {}, conn)
                if not network_changed and not self._cooldown(prior_health, self.clock()):
                    self.store.save("provider_health", subscription["provider"], {
                        "provider": subscription["provider"], "status": "ok", "last_attempt_at": now,
                        "last_success_at": now, "message": feed.get("message"), "consecutive_failures": 0}, conn)
            result = {"subscription": self._public_subscription(current), "provider": subscription["provider"],
                      "seen": seen, "matched": matched, "filtered": seen - matched, "added": added}
            if network_changed:
                result["network_changed"] = True
            return result
        except AppError as error:
            if error.code in {"SUBSCRIPTION_CHANGED", "SUBSCRIPTION_NOT_FOUND"}:
                raise
            limited = "rate" in error.code.lower() or error.status == 429
            refused = (getattr(error, "http_status", None) in {401, 403, 451} or error.status in {401, 403}
                       or error.code.lower() in {"blocked", "metatube_access", "unauthorized", "permission_denied"})
            retry = min(900, max(30, getattr(error, "retry_after", None) or 60)) if limited else (60 if "sync" in error.code.lower() else 600)
            failed_at = self.clock()
            with self.store.transaction() as conn:
                network_changed = network_revision is not None and self._network_revision(conn) != network_revision
                current = self.store.get("subscriptions", identifier, conn=conn)
                current_matches = current and current.get("revision") == subscription.get("revision")
                if network_changed and not limited:
                    if current_matches and not current.get("paused"):
                        current["next_refresh_at"] = min(current.get("next_refresh_at") or failed_at, failed_at)
                        self.store.save("subscriptions", identifier, current, conn)
                else:
                    prior = self.store.get("provider_health", subscription["provider"], {}, conn)
                    cooldown = self._cooldown(prior, failed_at)
                    retry_at = max(failed_at + retry, cooldown)
                    if current_matches:
                        current.update(last_attempt_at=now, next_refresh_at=retry_at,
                                       last_check={"status": "failed", "provider": subscription["provider"],
                                                   "source_id": subscription["source_id"], "at": failed_at,
                                                   "message": error.message, "code": error.code})
                        self.store.save("subscriptions", identifier, current, conn)
                    # A real 429 remains a source cooldown across proxy changes.
                    # Another in-flight success or failure cannot shorten it.
                    if limited or not cooldown:
                        self.store.save("provider_health", subscription["provider"], {
                            "provider": subscription["provider"], "status": "rate_limited" if limited else "blocked" if refused else "syncing" if "sync" in error.code.lower() else "failed",
                            "last_attempt_at": now, "last_success_at": prior.get("last_success_at"),
                            "message": error.message, "code": error.code,
                            "consecutive_failures": prior.get("consecutive_failures", 0) + 1,
                            "retry_at": None if refused and not limited else retry_at}, conn)
            if network_changed and not limited:
                raise AppError("NETWORK_CHANGED", "代理已更新，已安排使用新连接继续检查发行。", 409, retryable=True) from None
            raise
        finally:
            with self.lock:
                self.checking.discard(identifier)

    def _title_aliases(self, item):
        title_norm = text_key((item.get("work") or {}).get("title") or item.get("title"))
        aliases, seen = [], {title_norm} if title_norm else set()

        def add_all(values):
            for value in values or ():
                if not isinstance(value, str):
                    continue
                cleaned = value.strip()
                key = text_key(cleaned)
                if cleaned and key and key not in seen:
                    seen.add(key)
                    aliases.append(cleaned)

        add_all(item.get("title_aliases"))
        for sub_id in item.get("subscription_ids", []):
            sub = self.store.get("subscriptions", sub_id)
            if sub:
                add_all(sub.get("search_aliases"))
        return aliases

    def _queries(self, item):
        if item.get("search_query"):
            return [item["search_query"]]
        work = item["work"]
        title = work.get("title") or item["title"]
        aliases = self._title_aliases(item)
        if work.get("category") == "av" and work.get("code"):
            originals = [value for identity in item.get("source_identities", [])
                         for value in (identity.get("search_number"), identity.get("source_number"))]
            originals.extend((work.get("source_title"), work.get("title"), item.get("title")))
            originals.extend(candidate.get("title") for candidate in item.get("candidates", []))
            return list(dict.fromkeys([*code_search_terms(work["code"], originals), title, *aliases]))
        names = list(dict.fromkeys([title, *aliases]))
        if work.get("season") is not None and work.get("episode") is not None:
            episodic = [f"{name} S{work['season']:02d}E{work['episode']:02d}" for name in names]
            return list(dict.fromkeys([*episodic, *names[:6]]))
        return names

    @staticmethod
    def _candidate_match(work, title, aliases=()):
        from .domain import code_key, code_regex, infer_work

        subject = lambda value: re.sub(r"[\W_]+", "", text_key(value))
        actual = infer_work(title, work.get("category"))
        if work.get("category") == "av" and work.get("code"):
            pattern = code_regex(work["code"])
            if pattern and pattern.search(unicodedata.normalize("NFKC", title)):
                return True
            def forms(value):
                clean = " ".join(unicodedata.normalize("NFKC", str(value or "")).split())
                variants = [clean]
                # Metadata sites often prepend non-title badges or the performer.
                stripped = re.sub(r"^(?:\[[^\[\]]{1,80}\]\s*)+", "", clean).strip()
                if stripped:
                    variants.append(stripped)
                    unbadged = re.sub(r"\s*[\[(](?:2160p|1080p|720p|480p|4k|uc|uncensored|remux)[\])]\s*", " ", stripped, flags=re.I).strip()
                    if unbadged:
                        variants.append(unbadged)
                actor = " ".join(unicodedata.normalize("NFKC", str(work.get("actor") or "")).split())
                if actor:
                    for current in list(variants):
                        if current.startswith(actor + " "):
                            variants.append(current[len(actor):].lstrip())
                        head, separator, tail = current.rpartition(" " + actor)
                        if head and separator and (not tail or tail.startswith(" ")):
                            variants.append(head.rstrip())
                # Keep meaningful title punctuation, but remove trailing release badges.
                return list(dict.fromkeys(value for value in variants if subject(value)))

            expected_forms = []
            for value in (work.get("title"), *aliases):
                expected_forms.extend(forms(value))
            expected_forms = list(dict.fromkeys(expected_forms))
            if actual.get("code"):
                # A TK bonus release can correspond to its ordinary product only when
                # the sufficiently long film title also identifies it.
                raw_code = str(work["code"]).strip()
                return bool(
                    raw_code.upper().startswith("TK")
                    and code_key(actual["code"]) == code_key(raw_code[2:].lstrip("-_ "))
                    and any(len(subject(value)) >= 30 and subject(value) in subject(title) for value in expected_forms)
                )
            offered_forms = forms(title) + forms(actual.get("title"))
            for expected_title in expected_forms:
                expected_key = subject(expected_title)
                for offered_title in offered_forms:
                    offered_key = subject(offered_title)
                    if expected_key == offered_key and len(expected_key) >= 8:
                        return True
                    if min(len(expected_key), len(offered_key)) >= 30 and (
                        (expected_title.endswith(("...", "…")) and offered_key.startswith(expected_key))
                        or (offered_title.endswith(("...", "…")) and expected_key.startswith(offered_key))
                    ):
                        return True
            return False
        expected_titles = {value for value in (subject(name) for name in (work.get("title"), *aliases)) if value}
        actual_title = subject(actual.get("title"))
        if not expected_titles or actual_title not in expected_titles:
            return False
        if work.get("year") and actual.get("year") and work["year"] != actual["year"]:
            return False
        if work.get("category") == "tv":
            return work.get("season") is not None and work.get("episode") is not None and (
                actual.get("season"), actual.get("episode")) == (work["season"], work["episode"])
        return True

    def _verified_candidates(self, item, rows, manual=False):
        from .integrations.releases import release_flags

        subscriptions = [self.store.get("subscriptions", key) for key in item.get("subscription_ids", [])]
        exclusions = [set(sub.get("exclude", [])) for sub in subscriptions if sub]
        aliases = self._title_aliases(item)
        category = item["work"].get("category") or "movie"
        thresholds = self.settings.read(network=False).get("thresholds_mib", {})
        min_bytes = int(thresholds.get(category, 30)) * 1024 * 1024
        prior = {row.get("infohash"): row for row in item.get("candidates", []) if row.get("infohash")}
        ordered = sorted(
            rows,
            key=lambda row: (
                row.get("seeders") is None,
                -(row["seeders"] if isinstance(row.get("seeders"), int) and not isinstance(row.get("seeders"), bool) else -1),
            ),
        )
        output, seen = [], set()
        for row in ordered:
            seeders = row.get("seeders")
            seederless_ok = CATALOGUES.get(row.get("provider_id"), {}).get("seederless", False)
            if (row.get("magnet_state") != "ready" or not row.get("infohash")
                    or not isinstance(row.get("title"), str) or isinstance(seeders, bool)):
                continue
            if isinstance(seeders, int):
                if seeders <= 0:
                    continue
            elif not (seeders is None and seederless_ok):
                continue
            size_bytes = row.get("size_bytes")
            if not manual and isinstance(size_bytes, int) and not isinstance(size_bytes, bool) and size_bytes < min_bytes:
                continue
            if not manual and (_COMMENTARY_SPAM.search(row["title"]) or _has_multi_code_bundle(item["work"], row["title"])):
                continue
            flags = set(release_flags(row["title"]))
            matched = self._candidate_match(item["work"], row["title"], aliases=aliases) and not (
                exclusions and all(flags & excluded for excluded in exclusions))
            if not matched and not manual:
                continue
            if row["infohash"] in seen:
                continue
            # A ready public row must still resolve to its stored, usable magnet identity.
            try:
                resolved = self.search.resolve(row["id"])
            except AppError:
                continue
            if resolved.get("infohash") != row["infohash"]:
                continue
            candidate = {**row, "needs_review": not matched}
            old = prior.get(row["infohash"])
            if old and old["id"] != row["id"]:
                stored = self.store.get("candidates", row["id"])
                if stored:
                    self.store.save("candidates", old["id"], stored)
                candidate["id"] = old["id"]
            output.append(candidate)
            seen.add(row["infohash"])
            if len(output) >= 5 and not manual:
                break
        return sorted(
            output,
            key=lambda row: (
                bool(row.get("needs_review")),
                row.get("seeders") is None,
                -(row["seeders"] if isinstance(row.get("seeders"), int) else -1),
            ),
        )[:5]

    def search_update(self, identifier, body=None):
        body = body or {}
        query_changed = "query" in body
        identifier = self._update(identifier)["id"]
        with self.lock:
            if identifier in self.searching:
                if query_changed:
                    raise AppError("UPDATE_SEARCHING", "这条更新正在搜索资源，请等待当前搜索完成后再修改搜索词。", 409, retryable=True)
                return self._public_update(self._update(identifier))
            self.searching.add(identifier)
        try:
            item = self._update(identifier)
            if query_changed:
                value = body["query"]
                if value is not None and (not isinstance(value, str) or len(value.strip()) > 180):
                    raise AppError("INVALID_QUERY", "搜索词最多 180 个字符。", 422)
                item["search_query"] = value.strip() if value else None
                self.store.save("updates", identifier, item)
            manual = bool(item.get("search_query"))
            if item["work"].get("category") == "tv" and item["work"].get("episode") is None and not manual:
                item.update(search_message="来源没有提供明确集号，请填写自己的搜索词后选择资源。",
                            search_code="EPISODE_UNNUMBERED", search_providers=[], next_search_at=None)
                self.store.save("updates", identifier, item)
                return self._public_update(item)
            candidates, used, retry_delays = [], [], []
            provider_results = {}
            extra_messages = []
            succeeded_providers = set()
            all_failed = False
            no_providers = False
            for query in self._queries(item):
                if not query:
                    continue
                used.append(query)
                result = self.search.search(query, category=item["work"].get("category"), sort="seeders", limit=30)
                candidates.extend(self._verified_candidates(item, result.get("items", []), manual))
                providers = result.get("providers", [])
                for row in providers:
                    pid = row.get("id") or row.get("name")
                    label = str(row.get("name") or row.get("id") or "").strip()
                    status = row.get("status") or "failed"
                    if status in {"ok", "cached"}:
                        if row.get("id"):
                            succeeded_providers.add(row["id"])
                        if pid:
                            provider_results[pid] = {"id": row.get("id") or pid, "name": label or pid, "status": status}
                    else:
                        text = str(row.get("message") or "").strip()
                        if pid:
                            entry = {"id": row.get("id") or pid, "name": label or pid, "status": status}
                            if text:
                                entry["message"] = text
                            if isinstance(row.get("retry_after"), (int, float)):
                                entry["retry_after"] = row["retry_after"]
                            provider_results[pid] = entry
                        elif text:
                            extra_messages.append(text)
                if candidates:
                    all_failed = False
                    break
                if providers and all(row.get("status") not in {"ok", "cached"} for row in providers):
                    all_failed = True
                    retry_delays.extend(row["retry_after"] for row in providers if isinstance(row.get("retry_after"), (int, float)) and row["retry_after"] > 0)
                    break
                if not providers:
                    no_providers = True
                    extra_messages.append("请在设置中启用至少一个资源搜索来源。")
                    break
            active_providers = set(self.settings.read(network=False).get("providers", ["sukebei"]))
            with self.store.transaction() as conn:
                current = self.store.get("updates", identifier, conn=conn)
                if not current:
                    raise AppError("UPDATE_NOT_FOUND", "这条更新已经移除。", 404)
                if current.get("search_query") != item.get("search_query"):
                    return self._public_update(current)
                effective_orders, ordered_ids, ordered_hashes = [], set(), set()
                for entry in current.get("orders", []):
                    task = self.store.get("tasks", entry["task_id"], conn=conn) if entry.get("task_id") else None
                    if not task or task.get("state") in {"failed", "skipped"}:
                        continue
                    effective_orders.append(entry)
                    if entry.get("candidate_id"):
                        ordered_ids.add(entry["candidate_id"])
                    if task.get("infohash"):
                        ordered_hashes.add(task["infohash"])
                if current.get("selected_candidate_id") and any(
                    entry.get("candidate_id") == current["selected_candidate_id"] for entry in effective_orders
                ):
                    ordered_ids.add(current["selected_candidate_id"])

                def is_ordered(row):
                    return row.get("id") in ordered_ids or bool(row.get("infohash") and row["infohash"] in ordered_hashes)

                def keep_prior(row):
                    if is_ordered(row):
                        return True
                    if no_providers or all_failed:
                        return True
                    provider_id = row.get("provider_id")
                    if provider_id not in active_providers:
                        return False
                    if query_changed:
                        return not candidates and not row.get("needs_review")
                    if provider_id in succeeded_providers and (candidates or row.get("needs_review")):
                        return False
                    return True

                # Preserve effective orders and fallback results during outages, while replacing
                # stale unordered leftovers on query edits, provider switches, or fresh matches.
                by_hash = {}
                for row in [*candidates, *(row for row in current.get("candidates", []) if keep_prior(row))]:
                    by_hash.setdefault(row.get("infohash") or row["id"], row)
                sort_key = lambda row: (
                    bool(row.get("needs_review")),
                    row.get("seeders") is None,
                    -(row["seeders"] if isinstance(row.get("seeders"), int) and not isinstance(row.get("seeders"), bool) else -1),
                )
                ordered_rows = [row for row in by_hash.values() if is_ordered(row)]
                unordered_rows = sorted([row for row in by_hash.values() if not is_ordered(row)], key=sort_key)
                if candidates and not (no_providers or all_failed):
                    unordered_rows = unordered_rows[:5]
                merged = sorted([*ordered_rows, *unordered_rows], key=sort_key)
                now = self.clock()
                delay = min(900, max(60, max(retry_delays, default=180))) if all_failed else 6 * 3600
                search_code = None if candidates else (
                    "SEARCH_SOURCE_REQUIRED" if no_providers else ("PROVIDERS_FAILED" if all_failed else None)
                )
                failed_messages = []
                for row in provider_results.values():
                    if row.get("status") in {"ok", "cached"}:
                        continue
                    text = str(row.get("message") or "").strip()
                    if not text:
                        continue
                    label = str(row.get("name") or row.get("id") or "").strip()
                    failed_messages.append(
                        text if (not label or text.casefold().startswith(label.casefold())) else f"{label}：{text}"
                    )
                messages = list(dict.fromkeys([*failed_messages, *extra_messages]))
                if candidates:
                    search_message = f"部分来源暂未返回：{'；'.join(messages)}" if messages else None
                else:
                    search_message = "；".join(messages) or "暂时没有找到资源，稍后会继续查找。"
                current.update(candidates=merged, last_search_at=now, next_search_at=now + delay,
                               search_queries=used, search_code=search_code,
                               search_providers=list(provider_results.values()),
                               search_message=search_message)
                if current["state"] in {"waiting_candidates", "ready"}:
                    current["state"] = "ready" if current["candidates"] else "waiting_candidates"
                self.store.save("updates", identifier, current, conn)
            return self._public_update(current)
        except AppError as error:
            if error.code not in {"INVALID_QUERY", "UPDATE_NOT_FOUND"}:
                item = self.store.get("updates", identifier)
                if item:
                    delay = min(900, max(60, getattr(error, "retry_after", None) or 180)) if error.retryable else 6 * 3600
                    item.update(last_search_at=self.clock(), next_search_at=self.clock() + delay, search_message=error.message)
                    self.store.save("updates", identifier, item)
            raise
        finally:
            with self.lock:
                self.searching.discard(identifier)

    def _public_update(self, row):
        result = {**row, "searching": row["id"] in self.searching, "source_removed": not row.get("subscription_ids")}
        sources = [dict(source) for source in row.get("source_subscriptions", [])]
        for identifier in row.get("subscription_ids", []):
            subscription = self.store.get("subscriptions", identifier)
            if subscription:
                source = self._source(subscription)
                existing = next((value for value in sources if value.get("subscription_id") == identifier
                                 and value.get("provider") == source["provider"]
                                 and value.get("source_id") == source["source_id"]), None)
                if existing:
                    existing.update(source)
                elif not any(value.get("subscription_id") == identifier for value in sources):
                    sources.append(source)
        for source in sources:
            sub_id = source.get("subscription_id")
            sub_exists = bool(sub_id and self.store.get("subscriptions", sub_id))
            detached = sub_id not in row.get("subscription_ids", [])
            source["removed"] = detached and not sub_exists
            if detached and sub_exists:
                source["detached"] = True
        result["source_subscriptions"] = sources
        candidates = []
        for candidate in row.get("candidates", []):
            candidate = dict(candidate)
            stored = self.store.get("candidates", candidate.get("id"), {})
            if (stored and stored.get("infohash") == candidate.get("infohash")
                    and stored.get("provider_id") == candidate.get("provider_id")):
                for field in ("downloads", "size_bytes", "seeders", "sources", "source_item_id"):
                    if stored.get(field) is not None:
                        candidate[field] = stored[field]
            candidates.append(candidate)
        result["candidates"] = candidates
        orders = [dict(x) for x in row.get("orders", [])]
        if row.get("task_id") and not any(x.get("task_id") == row["task_id"] for x in orders):
            orders.append({"task_id": row["task_id"], "candidate_id": row.get("selected_candidate_id")})
        for order in orders:
            task = self.store.get("tasks", order["task_id"])
            order["task_state"] = task["state"] if task else "missing"
            if task and task.get("infohash"):
                order["infohash"] = task["infohash"]
            provider_id = (task or {}).get("source", {}).get("provider_id") if task else None
            if provider_id:
                order["provider_id"] = provider_id
        result["orders"] = orders
        if orders:
            result["task_id"] = orders[-1]["task_id"]
            result["task_state"] = orders[-1]["task_state"]
            if result["state"] not in {"ignored", "owned"}:
                if any(x["task_state"] not in {"completed", "failed", "skipped", "missing"} for x in orders):
                    result["state"] = "queued"
                elif any(x["task_state"] == "completed" for x in orders):
                    result["state"] = "archived"
                else:
                    result["state"] = "ready" if result.get("candidates") else "waiting_candidates"
        return result

    def updates(self, state=None, subscription_id=None):
        items = [self._public_update(row) for row in self.store.all("updates") if not row.get("merged_into")]
        if subscription_id:
            items = [row for row in items if subscription_id in row.get("subscription_ids", [])]
        if state and state != "all":
            states = {"waiting_candidates", "ready"} if state == "pending" else {state}
            items = [row for row in items if row["state"] in states]
        items.sort(key=lambda row: (row.get("release_date") or "", row["id"]), reverse=True)
        return {"items": items, "total": len(items)}

    def ignore(self, identifier, ignored=True, state=None):
        with self.store.transaction() as conn:
            item = self._update(identifier, conn)
            aliases = self._title_aliases(item)
            if state == "owned":
                item["state"] = "owned"
                item["next_search_at"] = None
                self._save_owned_work(item.get("work"), conn, item=item, aliases=aliases)
            elif ignored:
                self._clear_owned_work(item.get("work"), item, conn, aliases=aliases)
                item["state"] = "ignored"
            else:
                self._clear_owned_work(item.get("work"), item, conn, aliases=aliases)
                has_order = any(
                    (self.store.get("tasks", order["task_id"], {}, conn) or {}).get("state") not in {None, "failed", "skipped"}
                    for order in item.get("orders", [])
                )
                item["state"] = "queued" if has_order else ("ready" if item.get("candidates") else "waiting_candidates")
                if item["state"] == "waiting_candidates" and item.get("next_search_at") is None:
                    item["next_search_at"] = self.clock()
            self.store.save("updates", item["id"], item, conn)
        return self._public_update(item)

    def attach(self, identifier, task, candidate_id=None):
        item = self.store.get("updates", identifier)
        if item and item.get("merged_into"):
            identifier = item["merged_into"]
        with self.store.transaction() as conn:
            item = self.store.get("updates", identifier, conn=conn)
            if not item:
                return
            orders = item.setdefault("orders", [])
            if not any(x["task_id"] == task["id"] for x in orders):
                orders.append({"task_id": task["id"], "candidate_id": candidate_id})
            item.update(state="queued", task_id=task["id"], selected_candidate_id=candidate_id)
            self.store.save("updates", identifier, item, conn)

    def tick(self):
        now = self.clock()
        subscriptions = self.store.all("subscriptions")
        health = {row.get("provider", row.get("id")): row for row in self.store.all("provider_health")}
        due = [row for row in subscriptions if not row.get("paused") and row.get("next_refresh_at", 0) <= now
               and health.get(row["provider"], {}).get("status") != "blocked"
               and not (health.get(row["provider"], {}).get("status") == "rate_limited"
                        and (health[row["provider"]].get("retry_at") or 0) > now)]
        if due:
            try:
                self.check(min(due, key=lambda row: row.get("next_refresh_at", 0))["id"])
            except AppError:
                pass
        active_ids = {row["id"] for row in subscriptions if not row.get("paused")}
        pending = [row for row in self.store.all("updates") if row["state"] == "waiting_candidates"
                   and not row.get("candidates") and row.get("next_search_at") is not None and row["next_search_at"] <= now
                   and set(row.get("subscription_ids", [])) & active_ids]
        if pending:
            try:
                self.search_update(min(pending, key=lambda row: row.get("next_search_at", 0))["id"])
            except AppError:
                pass

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.stopping.clear()

        def run():
            while not self.stopping.is_set():
                try:
                    self.tick()
                except Exception as error:
                    # Persist a useful service status without exposing external payloads.
                    self.store.save("meta", "subscription_worker", {"status": "retrying", "error_type": type(error).__name__})
                self.stopping.wait(2)

        self.thread = threading.Thread(target=run, name="piktidy-updates", daemon=True)
        self.thread.start()

    def stop(self):
        self.stopping.set()
        if self.thread:
            self.thread.join(timeout=3)
