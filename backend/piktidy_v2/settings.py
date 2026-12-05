from __future__ import annotations

import copy
import time
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .errors import AppError


DEFAULTS = {
    "openlist_url": "", "roots": {"temp": "", "movie": "", "tv": "", "av": ""},
    "thresholds_mib": {"movie": 100, "tv": 30, "av": 30},
    "stalled_minutes": 120, "keep_subtitles": True, "actor_layer": False,
    "actor_aliases": {}, "providers": ["sukebei"], "timezone": "Asia/Shanghai",
    "subtitle_language": "zh-CN", "subtitle_auto_search": False,
    "naming": {"movie": ["title", "year"], "tv": ["title", "year"], "av": ["code"]},
    "auto_collect_flat": False, "quick_order_enabled": False,
    "quick_order_subtitle_auto_search": False,
    "version_tag_preferences": {"movie": [], "tv": [], "av": []},
    "metatube_url": "",
}
SECRETS = ("token", "proxy", "tmdb_key", "metatube_token")


def validate_endpoint(value, proxy=False):
    if not isinstance(value, str) or len(value) > 2048:
        raise AppError("INVALID_ADDRESS", "请填写有效的服务地址。", 422)
    try:
        parsed = urlsplit(value)
        schemes = {"http", "https", "socks5", "socks5h"} if proxy else {"http", "https"}
        if (parsed.scheme not in schemes or not parsed.hostname or parsed.port == 0
                or parsed.query or parsed.fragment or (not proxy and parsed.username)
                or (proxy and parsed.path not in {"", "/"})
                or any(ord(x) < 33 or ord(x) == 127 for x in value) or "\\" in value):
            raise ValueError()
    except ValueError:
        raise AppError("INVALID_ADDRESS", "地址需要包含 http:// 或 https:// 和主机；代理还支持 SOCKS5。", 422) from None
    return value.rstrip("/")


class Settings:
    def __init__(self, store, vault, openlist_factory):
        self.store = store
        self.vault = vault
        self.openlist_factory = openlist_factory
        self.proxy_manager = None

    def _read_saved(self):
        saved = self.store.get("settings", "main", {})
        result = copy.deepcopy(DEFAULTS)
        result.update({k: v for k, v in saved.items() if k in DEFAULTS})
        result["revision"] = saved.get("revision", 0)
        result["connection_identity"] = saved.get("connection_identity")
        result["attestation"] = saved.get("legacy_attestation")
        for name in SECRETS:
            secret = self.store.get("secrets", name)
            result[name] = self.vault.decrypt(secret["ciphertext"]) if secret else None
        return result

    def read(self, *, network=True):
        result = self._read_saved()
        if network and self.proxy_manager is not None:
            result["proxy"], result["proxy_revision"] = self.proxy_manager.connection()
        return result

    def public(self):
        result = self._read_saved()
        for name in SECRETS:
            result[f"{name.removesuffix('_key')}_configured"] = bool(result.pop(name))
        if self.proxy_manager is not None:
            result["proxy_configured"] = self.proxy_manager.active
        identity = result.pop("connection_identity", None)
        result.pop("attestation", None)
        result["connected"] = bool(identity and result["token_configured"] and result["openlist_url"])
        result["ready"] = bool(result["token_configured"] and result["openlist_url"] and result["roots"].get("temp")
                               and any(result["roots"].get(c) for c in ("movie", "tv", "av")))
        result["account"] = identity.get("account") if identity else None
        result["openlist_version"] = identity.get("version") if identity else None
        result["migration"] = self.store.get("meta", "legacy_import")
        return result

    def validate(self, result):
        from .domain import validate_roots
        from .integrations.search import CATALOGUES

        for key in ("openlist_url", "metatube_url"):
            if result[key]:
                result[key] = validate_endpoint(result[key])
        if result.get("proxy"):
            validate_endpoint(result["proxy"], proxy=True)
        if not isinstance(result["roots"], dict):
            raise AppError("INVALID_ROOTS", "请选择临时目录和使用的分类目录。", 422)
        roots = {k: result["roots"].get(k, "") for k in ("temp", "movie", "tv", "av")}
        if any(roots.values()):
            roots = validate_roots(roots)
        result["roots"] = roots
        if not isinstance(result["providers"], list) or any(x not in CATALOGUES for x in result["providers"]):
            raise AppError("INVALID_SOURCES", "请选择有效的磁力搜索来源（Sukebei、Nyaa、BT4G 或 BTSOW）。", 422)
        result["providers"] = list(dict.fromkeys(result["providers"]))
        if result["subtitle_language"] not in {"zh-CN", "zh-TW", "en", "ja"}:
            raise AppError("INVALID_LANGUAGE", "请选择支持的字幕语言。", 422)
        boolean_keys = ("keep_subtitles", "actor_layer", "subtitle_auto_search", "auto_collect_flat",
                        "quick_order_enabled", "quick_order_subtitle_auto_search")
        if any(type(result[k]) is not bool for k in boolean_keys):
            raise AppError("INVALID_PREFERENCE", "开关设置需要为是或否。", 422)
        for category in ("movie", "tv", "av"):
            value = result["thresholds_mib"].get(category)
            if type(value) is not int or not 1 <= value <= 65536:
                raise AppError("INVALID_SIZE", "最小视频大小需要在 1 到 65536 MiB 之间。", 422)
            fields = result["naming"].get(category, [])
            allowed = {"code", "title", "actor"} if category == "av" else {"title", "year"}
            if (not isinstance(fields, list) or not 1 <= len(fields) <= 3 or len(fields) != len(set(fields))
                    or any(x not in allowed for x in fields) or not set(fields).intersection({"title", "code"})):
                raise AppError("INVALID_NAMING", "命名需要保留作品名或番号，且同一字段只能使用一次。", 422)
            groups = ({"UC", "C"}, {"2160p", "1080p", "720p", "576p", "480p"}, {"Remux", "Director's Cut"})
            tags = result["version_tag_preferences"].get(category, [])
            if (not isinstance(tags, list) or len(tags) != len(set(tags)) or any(x not in set.union(*groups) for x in tags)
                    or any(len(set(tags) & g) > 1 for g in groups)):
                raise AppError("INVALID_TAGS", "每组版本标签请选择一个。", 422)
        if type(result["stalled_minutes"]) is not int or not 1 <= result["stalled_minutes"] <= 10080:
            raise AppError("INVALID_TIMEOUT", "下载停滞提醒需要在 1 分钟到 7 天之间。", 422)
        try:
            ZoneInfo(result["timezone"])
        except (ValueError, ZoneInfoNotFoundError):
            raise AppError("INVALID_TIMEZONE", "请填写有效时区，例如 Asia/Shanghai。", 422) from None
        aliases = result["actor_aliases"]
        if not isinstance(aliases, dict) or len(aliases) > 500:
            raise AppError("INVALID_ALIASES", "演员别名需要填写为别名和标准名。", 422)
        import unicodedata
        normalized = {}
        for alias, name in aliases.items():
            if not isinstance(alias, str) or not isinstance(name, str) or not alias.strip() or not name.strip():
                raise AppError("INVALID_ALIASES", "演员别名和标准名不能为空。", 422)
            key = " ".join(unicodedata.normalize("NFKC", alias).casefold().split())
            if any(ord(x) < 32 for x in alias + name) or (key in normalized and normalized[key] != name.strip()):
                raise AppError("INVALID_ALIASES", "演员别名重复或包含无效字符。", 422)
            normalized[key] = name.strip()
        for key, name in normalized.items():
            other = " ".join(unicodedata.normalize("NFKC", name).casefold().split())
            if other != key and other in normalized and normalized[other] != name:
                raise AppError("INVALID_ALIASES", "别名请直接对应标准名，避免相互引用。", 422)
        result["actor_aliases"] = normalized
        for name in SECRETS:
            value = result.get(name)
            if value is not None and (not isinstance(value, str) or len(value) > 4096
                                      or any(ord(x) < 32 or ord(x) == 127 for x in value)):
                raise AppError("INVALID_CREDENTIAL", "凭据格式无效，请重新填写。", 422)

    def save(self, changes):
        unknown = set(changes) - set(DEFAULTS) - set(SECRETS) - {"revision"}
        if unknown:
            raise AppError("INVALID_SETTINGS", "设置中包含无法识别的字段。", 422)
        current = self._read_saved()
        result = {**current, **changes}
        # Nested preferences are patches, allowing unused categories to stay untouched.
        for key in ("roots", "thresholds_mib", "naming", "version_tag_preferences"):
            if key in changes:
                if not isinstance(changes[key], dict):
                    raise AppError("INVALID_SETTINGS", "设置格式无效。", 422)
                result[key] = {**current[key], **changes[key]}
        if result["metatube_url"] != current["metatube_url"] and "metatube_token" not in changes:
            result["metatube_token"] = None
        self.validate(result)
        connection_changed = any(result.get(k) != current.get(k) for k in ("openlist_url", "token", "roots"))
        credentials_changed = any(result.get(k) != current.get(k) for k in ("openlist_url", "token"))
        metatube_changed = any(result.get(k) != current.get(k) for k in ("metatube_url", "metatube_token"))
        providers_added = bool(set(result["providers"]) - set(current.get("providers", [])))

        def persist(conn):
            saved = self.store.get("settings", "main", {}, conn)
            document = {k: result[k] for k in DEFAULTS}
            document["revision"] = saved.get("revision", 0) + 1
            if not connection_changed:
                document["connection_identity"] = saved.get("connection_identity")
            if not credentials_changed:
                document["legacy_attestation"] = saved.get("legacy_attestation")
            self.store.save("settings", "main", document, conn)
            for name in SECRETS:
                if name == "proxy" and "proxy" in changes and self.proxy_manager is not None:
                    continue
                if name in changes or (name == "metatube_token" and result[name] != current[name]):
                    if result[name]:
                        self.store.save("secrets", name, {"ciphertext": self.vault.encrypt(result[name])}, conn)
                    else:
                        self.store.delete("secrets", name, conn)
            if metatube_changed and result.get("metatube_url"):
                mt_health = self.store.get("provider_health", "metatube", None, conn)
                if mt_health and mt_health.get("status") in {"blocked", "failed", "unavailable", "timeout"}:
                    self.store.delete("provider_health", "metatube", conn)
                now = time.time()
                for sub in self.store.all("subscriptions", conn):
                    if sub.get("provider") == "metatube" and not sub.get("paused"):
                        sub["next_refresh_at"] = now
                        self.store.save("subscriptions", sub["id"], sub, conn)
            if providers_added:
                for row in self.store.all("updates", conn):
                    if (not row.get("merged_into") and row.get("state") == "waiting_candidates"
                            and not row.get("candidates") and row.get("next_search_at") is not None
                            and row["next_search_at"] != 0 and row.get("search_code") != "EPISODE_UNNUMBERED"):
                        row["next_search_at"] = 0
                        self.store.save("updates", row["id"], row, conn)
        if "proxy" in changes and self.proxy_manager is not None:
            self.proxy_manager.save_direct_compat(result.get("proxy"), save=persist)
        else:
            with self.store.transaction() as conn:
                persist(conn)
        return self.public()

    def draft(self, changes):
        result = self.read(network=False)
        saved_token = result["token"]
        result.update({k: v for k, v in changes.items() if k in DEFAULTS or k in SECRETS})
        if "token" not in changes or changes.get("token") is None:
            result["token"] = saved_token
        return result

    def test(self, changes=None):
        candidate = self.draft(changes or {})
        if not candidate["openlist_url"] or not candidate.get("token"):
            raise AppError("CONNECTION_NEEDED", "请填写 OpenList 地址和 Token。", 422)
        candidate["openlist_url"] = validate_endpoint(candidate["openlist_url"])
        with self.openlist_factory(candidate) as client:
            roots = candidate["roots"] if candidate["roots"].get("temp") else None
            return client.inspect(roots)

    def connect(self, changes):
        # Saving configuration is local. A temporary remote outage never discards typed paths.
        self.save(changes)
        warning = None
        inspection = None
        try:
            inspection = self.test()
        except AppError as error:
            warning = error.message
        if inspection:
            with self.store.transaction() as conn:
                saved = self.store.get("settings", "main", {}, conn)
                saved["connection_identity"] = inspection
                self.store.save("settings", "main", saved, conn)
        current = self.read(network=False)
        if not warning and current["roots"].get("temp") and not any(current["roots"].get(k) for k in ("movie", "tv", "av")):
            warning = "请至少填写一个分类存放目录（电影、剧集或 AV），否则对应类型暂时无法下载归档。"
        return {"settings": self.public(), "inspection": inspection, "warning": warning}
