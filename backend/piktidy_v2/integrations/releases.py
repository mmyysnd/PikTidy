"""Read release metadata without submitting any cloud downloads."""

from __future__ import annotations

import json
import re
import time
import unicodedata
from datetime import date
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from ..domain import code_key, normalize_work, parse_metatube_providers, split_terms, strip_format_chars, text_key
from ..errors import AppError
from ..store import digest
from .r18catalog import R18Catalog
from .transport import IntegrationError, PublicHTTP, direct_client, read_body, retry_seconds


def _clean_text(value, limit):
    cleaned = unicodedata.normalize("NFKC", strip_format_chars(value)).strip()
    return cleaned[:limit]


def fanza_catalog_identity(row, detail=None):
    """Separate FANZA's bonus-package product number from its film number."""
    detail = detail or {}
    title = next((_clean_text(value, 500) for source in (detail, row) if isinstance(value := source.get("title"), str)
                  and value.strip() and not any(ord(char) < 32 for char in value)), None)
    number = code = None
    # The search number is derived from content_id. Video details can provide
    # the actual maker number, so prefer it when details were needed anyway.
    for source in (detail, row):
        value = source.get("number")
        if isinstance(value, str) and value.strip() and not any(ord(char) < 32 for char in value):
            cleaned = _clean_text(value, 180)
            if cleaned and cleaned not in {".", ".."}:
                code = cleaned
                number = _clean_text(value, 180)
                break
    if not title or not code:
        return None
    product_title = next((_clean_text(value, 400) for source in (row, detail) if isinstance(value := source.get("title"), str)
                          and not any(ord(char) < 32 for char in value)
                          and re.match(r"^\s*[【\[]\s*(?:FANZA限定|数量限定)\s*[】\]]", value)
                          and re.search(r"生写真\s*(?:[0-9０-９]+\s*枚)?\s*(?:セット|付き|付属)\s*$", value)), None)
    bundled = bool(product_title)
    if code.upper().startswith("TK") and bundled:
        # Only an explicitly identified bonus photo package has this wrapper.
        # A genuine TK label, or an unknown TK record, keeps its exact number.
        inner = code[2:].lstrip("-_ ")
        if inner:
            code = inner
        else:
            bundled = False
    if bundled:
        title = re.sub(r"\s*生写真\s*(?:[0-9０-９]+\s*枚)?\s*(?:セット|付き|付属)\s*$", "", title).strip()
        title = re.sub(r"^\s*[【\[]\s*(?:FANZA限定|数量限定)\s*[】\]]\s*", "", title).strip()
    return {"code": code, "title": _clean_text(title, 180), "source_id": row.get("id") or detail.get("id"),
            "source_number": _clean_text(row.get("number") or number, 180), "search_number": code,
            "source_title": _clean_text(product_title or title, 400), "bundled": bundled}


def release_flags(text):
    expressions = {
        "trailer": r"\b(?:teaser|trailer|preview)\b|予告|預告|预告|トレーラー",
        "collection": r"\b(?:compilation|collection|best of)\b|総集[編篇]|[总總]集[篇編]|合[集輯辑]|ベスト盤|傑作選",
        "vr": r"\b(?:VR|virtual reality)\b", "remaster": r"\b(?:remaster(?:ed)?|reissue)\b|リマスター|再発売|再販|復刻",
    }
    return [name for name, pattern in expressions.items() if re.search(pattern, str(text), re.I)]


def _day(value):
    if not isinstance(value, str):
        return None
    value = re.sub(r"[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?$", "", value.strip())
    match = re.fullmatch(r"([0-9]{4})[-/.年]([0-9]{1,2})[-/.月]([0-9]{1,2})日?", value)
    try:
        result = date(*map(int, match.groups())).isoformat() if match else None
        return result if result != "0001-01-01" else None
    except ValueError:
        return None


def _name(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 500 or any(ord(char) < 32 for char in value):
        raise IntegrationError("release_format", "发行来源的作品信息不完整，已有更新会保留。")
    cleaned = _clean_text(value, 180)
    if not cleaned:
        raise IntegrationError("release_format", "发行来源的作品信息不完整，已有更新会保留。")
    return cleaned


def _source_id(value):
    value = str(value)
    if not re.fullmatch(r"[1-9][0-9]{0,11}", value):
        raise AppError("SOURCE_ID", "请填写来源页面中的数字作品 ID。", 422)
    return value


def _series_ids(subscription):
    raw = subscription.get("source_ids")
    parts = list(raw) if isinstance(raw, list) and raw else split_terms(subscription.get("source_id") or "", max_items=10)
    if not parts:
        raise AppError("SOURCE_ID", "请填写来源页面中的数字作品 ID。", 422)
    return list(dict.fromkeys(_source_id(part) for part in parts))


def _actor_terms(subscription, config):
    raw = subscription.get("source_ids")
    terms = list(raw) if isinstance(raw, list) and raw else split_terms(subscription.get("source_id") or "", max_items=10)
    base = [_name(term) for term in terms]
    if not base:
        raise AppError("INVALID_ACTOR", "请填写演员姓名，R18.dev 也可填写演员编号。", 422)
    expanded, seen = [], set()
    aliases = config.get("actor_aliases") or {}

    def add(term):
        cleaned = term.strip()[:180] if isinstance(term, str) else ""
        key = text_key(cleaned)
        if cleaned and key and key not in seen:
            seen.add(key)
            expanded.append(cleaned)

    for term in base:
        add(term)
        key = text_key(term)
        canonical = aliases.get(key)
        target_key = text_key(canonical or term)
        if canonical:
            add(canonical)
        for alias_key, target in aliases.items():
            if text_key(target) == target_key:
                add(alias_key)
    return base, expanded[:16]


def _metatube_providers(subscription):
    raw = subscription.get("metatube_providers")
    if isinstance(raw, list) and raw:
        return parse_metatube_providers(raw)
    return ["FANZA"]


def _movie_identity(provider_name, row, detail=None):
    if provider_name.upper() == "FANZA":
        return fanza_catalog_identity(row, detail)
    detail = detail or {}
    title = next(
        (_clean_text(value, 180) for source in (detail, row) if isinstance(value := source.get("title"), str)
         and value.strip() and not any(ord(char) < 32 for char in value)),
        None,
    )
    code = next(
        (_clean_text(value, 180)
         for source in (detail, row)
         if isinstance(value := source.get("number"), str)
         and value.strip() and not any(ord(char) < 32 for char in value)),
        None,
    )
    if not title or not code or code in {".", ".."} or len(code) > 180:
        return None
    return {
        "code": code,
        "title": title,
        "source_id": row.get("id") or detail.get("id"),
        "source_number": code,
        "search_number": code,
        "source_title": _clean_text(title, 400),
        "bundled": False,
        "source_provider": provider_name,
    }


def _public_json(http, host, path, *, params=None, timeout=12):
    response = http.get(f"https://{host}{path}", params=params, timeout=timeout, redirects=False)
    if "json" not in response.headers.get("content-type", "").lower():
        raise IntegrationError("release_format", "发行来源返回了无法读取的页面。")
    try:
        return response.json()
    except (ValueError, RecursionError):
        raise IntegrationError("release_format", "发行来源数据格式已变化，已有更新会保留。") from None


class ReleaseService:
    def __init__(self, settings, directory, transport=None):
        self.settings, self.transport = settings, transport
        self.catalog = R18Catalog(directory, transport=transport, proxy=lambda: settings.read().get("proxy"))

    def close(self):
        self.catalog.close()

    def health(self):
        config = self.settings.read(network=False)
        return {
            "tvmaze": {"id": "tvmaze", "name": "TVmaze", "configured": True},
            "bangumi": {"id": "bangumi", "name": "Bangumi", "configured": True},
            "metatube": {"id": "metatube", "name": "MetaTube", "configured": bool(config.get("metatube_url"))},
            "r18dev": {"id": "r18dev", "name": "R18.dev（周更片库）", "configured": True, **self.catalog.status()},
        }

    def fetch(self, subscription):
        provider = subscription.get("provider")
        config = self.settings.read(network=provider != "metatube")
        if provider == "tvmaze":
            return self._tvmaze(subscription, config)
        if provider == "bangumi":
            return self._bangumi(subscription, config)
        if provider == "metatube":
            return self._metatube(subscription, config)
        if provider == "r18dev":
            return self._r18(subscription, config)
        raise AppError("SOURCE_RETIRED", "这个发行来源已停用，请选择当前支持的来源。", 422)

    def _tvmaze(self, subscription, config):
        identifiers, host = _series_ids(subscription), "api.tvmaze.com"
        titles, timezones, releases, seen_episodes = [], [], [], set()
        with PublicHTTP((host,), config.get("proxy"), transport=self.transport) as http:
            for identifier in identifiers:
                show = _public_json(http, host, "/shows/" + identifier)
                if not isinstance(show, dict) or type(show.get("id")) is not int or str(show["id"]) != identifier:
                    raise IntegrationError("release_identity", "TVmaze 返回的作品与订阅不一致。")
                title, premiered = _name(show.get("name")), _day(show.get("premiered"))
                episodes = _public_json(http, host, "/shows/" + identifier + "/episodes", params={"specials": 1})
                if not isinstance(episodes, list) or len(episodes) > 2000:
                    raise IntegrationError("release_incomplete", "TVmaze 分集列表不完整，已有更新会保留。")
                if all(text_key(item) != text_key(title) for item in titles):
                    titles.append(title)
                timezone = "UTC"
                channel = show.get("network") or show.get("webChannel") or {}
                candidate_zone = (channel.get("country") or {}).get("timezone") if isinstance(channel, dict) else None
                try:
                    if candidate_zone:
                        timezone = ZoneInfo(candidate_zone).key
                except (ValueError, ZoneInfoNotFoundError):
                    pass
                timezones.append(timezone)
                seen = set()
                for row in episodes:
                    if not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] <= 0 or row["id"] in seen:
                        raise IntegrationError("release_incomplete", "TVmaze 分集身份不完整，已有更新会保留。")
                    seen.add(row["id"])
                    if row["id"] in seen_episodes:
                        continue
                    seen_episodes.add(row["id"])
                    kind, season, episode = row.get("type"), row.get("season"), row.get("number")
                    if kind not in {"regular", "significant_special", "insignificant_special"} or type(season) is not int or not 0 <= season <= 999:
                        raise IntegrationError("release_format", "TVmaze 分集编号无法确认。")
                    if episode is not None and (type(episode) is not int or not 1 <= episode <= 999):
                        raise IntegrationError("release_format", "TVmaze 分集编号无法确认。")
                    special = kind != "regular"
                    if not special and (season == 0 or episode is None):
                        raise IntegrationError("release_format", "TVmaze 普通分集缺少明确季集号。")
                    if special:
                        episode = episode if season == 0 else None
                        season = 0
                    name = _name(row.get("name"))
                    work = normalize_work({"category": "tv", "title": title, "year": int(premiered[:4]) if premiered else None,
                                           "metadata_id": "tvmaze:" + identifier, "season": season, "episode": episode,
                                           "source_episode_id": "tvmaze:" + str(row["id"]), "provider_id": "tvmaze"}, config)
                    release_title = f"{title} S{season:02d}E{episode:02d} · {name}" if episode is not None else f"{title} · {name}"
                    releases.append({"id": str(row["id"]), "title": release_title, "release_date": _day(row.get("airdate")),
                                     "work": work, "flags": release_flags(name), "special": special})
        return {"title": " / ".join(titles), "releases": releases, "continuation": None,
                "timezone": timezones[0] if timezones else "UTC"}

    def _bangumi(self, subscription, config):
        identifiers, host = _series_ids(subscription), "api.bgm.tv"
        titles, releases, seen_episodes = [], [], set()
        with PublicHTTP((host,), config.get("proxy"), transport=self.transport) as http:
            for identifier in identifiers:
                subject = _public_json(http, host, "/v0/subjects/" + identifier)
                if not isinstance(subject, dict) or type(subject.get("id")) is not int or str(subject["id"]) != identifier:
                    raise IntegrationError("release_identity", "Bangumi 返回的条目与订阅不一致。")
                if subject.get("type") != 2 or subject.get("platform") not in {"TV", "WEB", "OVA"}:
                    raise AppError("SUBJECT_NOT_SERIES", "请选择 Bangumi 的 TV、WEB 或 OVA 动漫条目。", 422)
                raw_name, raw_name_cn = subject.get("name"), subject.get("name_cn")
                title, premiered = _name(raw_name_cn or raw_name), _day(subject.get("date"))
                if all(text_key(item) != text_key(title) for item in titles):
                    titles.append(title)
                title_aliases = []
                for raw_title in (raw_name_cn, raw_name):
                    if isinstance(raw_title, str) and raw_title.strip() and not any(ord(c) < 32 for c in raw_title):
                        candidate_title = raw_title.strip()[:180]
                        if (text_key(candidate_title) != text_key(title)
                                and all(text_key(x) != text_key(candidate_title) for x in title_aliases)):
                            title_aliases.append(candidate_title)
                episodes, total = [], None
                for offset in range(0, 3000, 100):
                    page = _public_json(http, host, "/v0/episodes", params={"subject_id": identifier, "offset": offset, "limit": 100})
                    if not isinstance(page, dict) or any(type(page.get(field)) is not int for field in ("offset", "limit", "total")):
                        raise IntegrationError("release_incomplete", "Bangumi 分集列表不完整。")
                    expected = page["total"]
                    if expected > 3000:
                        raise IntegrationError("release_too_large", "Bangumi 条目分集超过 3000 集，超出单次支持范围。")
                    if page["offset"] != offset or page["limit"] != 100 or expected < offset or (total is not None and total != expected):
                        raise IntegrationError("release_incomplete", "Bangumi 分页发生变化，已有更新会保留。")
                    rows = page.get("data")
                    if not isinstance(rows, list) or len(rows) != min(100, expected - offset):
                        raise IntegrationError("release_incomplete", "Bangumi 分页缺失，已有更新会保留。")
                    total = expected
                    episodes.extend(rows)
                    if len(episodes) == total:
                        break
                if len(episodes) != total:
                    raise IntegrationError("release_incomplete", "Bangumi 未返回完整分集。")
                seen_ids, seen_subject_eps = set(), set()
                for row in episodes:
                    if not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] <= 0 or row["id"] in seen_ids or str(row.get("subject_id")) != identifier:
                        raise IntegrationError("release_identity", "Bangumi 分集身份或所属条目无法确认。")
                    seen_ids.add(row["id"])
                    kind = row.get("type")
                    if type(kind) is not int or not 0 <= kind <= 6:
                        raise IntegrationError("release_format", "Bangumi 分集类别无法识别。")
                    if kind not in {0, 1, 4}:
                        continue
                    special = kind != 0
                    episode, season = None, 0
                    if not special:
                        number = row.get("ep")
                        if type(number) not in {int, float} or not 1 <= number <= 999 or int(number) != number:
                            continue
                        episode, season = int(number), 1
                        if episode in seen_subject_eps:
                            raise IntegrationError("release_identity", "Bangumi 出现重复集号，已有更新会保留。")
                        seen_subject_eps.add(episode)
                    if row["id"] in seen_episodes:
                        continue
                    seen_episodes.add(row["id"])
                    name = row.get("name_cn") or row.get("name") or ("预告" if kind == 4 else "番外" if special else "")
                    flags = release_flags(name)
                    if kind == 4 and "trailer" not in flags:
                        flags.append("trailer")
                    work = normalize_work({"category": "tv", "title": title, "year": int(premiered[:4]) if premiered else None,
                                           "metadata_id": "bangumi:" + identifier, "season": season, "episode": episode,
                                           "source_episode_id": "bangumi:" + str(row["id"]), "provider_id": "bangumi"}, config)
                    label = title if special else f"{title} S01E{episode:02d}"
                    releases.append({"id": str(row["id"]), "title": label + (f" · {name}" if name else ""),
                                     "release_date": _day(row.get("airdate")), "work": work, "flags": flags,
                                     "special": special, "title_aliases": title_aliases})
        return {"title": " / ".join(titles), "releases": releases, "continuation": None, "timezone": "Asia/Tokyo"}

    def _metatube_request(self, http, path, *, params=None, deadline, source_label="FANZA"):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise IntegrationError("timeout", "MetaTube 查询超时，请稍后再试。", retryable=True)
        try:
            with http.stream("GET", path, params=params, timeout=httpx.Timeout(remaining, connect=min(4, remaining))) as response:
                status = response.status_code
                if status == 401:
                    raise IntegrationError("metatube_access", "MetaTube 拒绝访问，请检查其 Token 和权限。", http_status=status)
                if status == 403:
                    if "json" not in response.headers.get("content-type", "").lower():
                        raise IntegrationError("metatube_access", "MetaTube 拒绝访问，请检查其 Token 和权限。", http_status=status)
                    raise IntegrationError("blocked", f"{source_label} 拒绝访问（HTTP 403，可能触发反爬或地区限制）。", http_status=status)
                if status == 451:
                    raise IntegrationError("blocked", "MetaTube 来源拒绝该地区的访问。", http_status=status)
                if status == 429:
                    raise IntegrationError("rate_limited", "MetaTube 暂时限流，请稍后再试。", retryable=True,
                                           http_status=status, retry_after=retry_seconds(response.headers.get("retry-after")))
                if status in {301, 302, 303, 307, 308}:
                    raise IntegrationError("metatube_redirect", "MetaTube 要求跳转，请填写其直接服务地址。")
                failure = IntegrationError("metatube_http", f"MetaTube 查询失败（HTTP {status}）。", retryable=status >= 500, http_status=status)
                if status not in {200, 404, 500}:
                    raise failure
                if "json" not in response.headers.get("content-type", "").lower():
                    if status != 200:
                        raise failure
                    raise IntegrationError("metatube_format", "这个地址没有返回可识别的 MetaTube 数据。")
                payload = json.loads(read_body(response, deadline=deadline))
        except httpx.TimeoutException:
            raise IntegrationError("timeout", "MetaTube 查询超时，请稍后再试。", retryable=True) from None
        except httpx.RequestError:
            raise IntegrationError("metatube_network", "连不到 MetaTube，请检查服务是否运行以及地址和端口。", retryable=True) from None
        except (ValueError, RecursionError):
            raise IntegrationError("metatube_format", "这个地址没有返回可识别的 MetaTube 数据。") from None
        if not isinstance(payload, dict):
            raise IntegrationError("metatube_format", "MetaTube 数据格式已变化。")
        if status != 200:
            error = payload.get("error")
            error = error if isinstance(error, dict) else {}
            if status == 404 and error.get("message") in {"Not Found", "info not found"}:
                return None
            if status == 404 and error.get("message") == "provider not found":
                raise IntegrationError("metatube_provider_missing", f"这个 MetaTube 实例未启用 {source_label} 影片来源。")
            if status == 500 and error.get("message") == "not-available-in-your-region":
                raise IntegrationError("blocked", f"{source_label} 拒绝该 MetaTube 实例所在地区的访问。")
            raise failure
        if "error" in payload or "data" not in payload or payload["data"] is None:
            raise IntegrationError("metatube_format", "MetaTube 数据不完整。")
        return payload["data"]

    @staticmethod
    def _movie_id(row, allowed_providers=None):
        if not isinstance(row, dict):
            return None, None
        provider_name = row.get("provider")
        if not isinstance(provider_name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}", provider_name):
            return None, None
        if allowed_providers is not None and provider_name.casefold() not in allowed_providers:
            return None, None
        identifier = row.get("id")
        if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", identifier):
            return None, None
        return provider_name, identifier

    @staticmethod
    def _cast(row):
        values = row.get("actors")
        return {text_key(value) for value in values if isinstance(value, str) and value.strip()} if isinstance(values, list) else set()

    @staticmethod
    def _compact_actor(value):
        return re.sub(r"\s+", "", text_key(value))

    @classmethod
    def _match_actor(cls, cast, actor_list):
        if not cast:
            return None
        compact_cast = {cls._compact_actor(name) for name in cast}
        for item in actor_list:
            key = text_key(item)
            if key in cast or cls._compact_actor(item) in compact_cast:
                return item
        return None

    @staticmethod
    def _not_video(row):
        if str(row.get("id", "")).casefold().startswith("fig_"):
            return True
        try:
            page = urlsplit(row.get("homepage") or "")
            section = page.path.casefold().split("/")[1:3]
            return page.hostname in {"www.dmm.co.jp", "dmm.co.jp"} and len(section) == 2 and section[0] == "mono" and section[1] not in {"", "dvd", "anime"}
        except ValueError:
            return False

    def _fanza_release(self, row, actors, config, detail=None):
        detail = detail or {}
        cast = self._cast(detail) or self._cast(row)
        actor_list = [actors] if isinstance(actors, str) else list(actors)
        matched_actor = self._match_actor(cast, actor_list)
        if not matched_actor:
            return None
        provider_name = str(row.get("provider") or "FANZA")
        identity = _movie_identity(provider_name, row, detail)
        released = _day(row.get("release_date")) or _day(detail.get("release_date"))
        if not identity or not released:
            return None
        title, code = identity["title"], identity["code"]
        meta_prefix = "fanza:" if provider_name.upper() == "FANZA" else provider_name.casefold() + ":"
        try:
            work = normalize_work({"category": "av", "title": title[:180], "code": code, "actor": matched_actor,
                                   "actor_id": "metatube:" + text_key(matched_actor), "provider_id": "metatube",
                                   "metadata_id": meta_prefix + row["id"],
                                   "source_title": identity["source_title"][:400] if identity["bundled"] else None}, config)
        except AppError:
            return None
        genres = " ".join(value for source in (row, detail) for value in (source.get("genres") or []) if isinstance(value, str))
        return {"id": row["id"], "title": work["title"], "release_date": released, "work": work,
                "flags": release_flags(str(title) + " " + genres), "special": False,
                "source_identity": {**identity, "source_provider": provider_name}}

    def _metatube(self, subscription, config):
        base_actors, actors = _actor_terms(subscription, config)
        if any(len(actor) > 80 for actor in actors):
            raise AppError("ACTOR_NAME", "演员姓名应不超过 80 字。", 422)
        if not config.get("metatube_url"):
            raise AppError("METATUBE_NEEDED", "先在设置里填写 MetaTube 服务地址，再检查这条订阅。", 422)
        selected_providers = _metatube_providers(subscription)
        allowed = {item.casefold() for item in selected_providers}
        start_date = subscription.get("start_date")
        headers = {"Authorization": "Bearer " + config["metatube_token"]} if config.get("metatube_token") else {}
        deadline = time.monotonic() + min(36, 18 + 6 * (len(selected_providers) - 1))
        matched_actors = []
        cast_mismatch_count = 0

        def remember_actor(release):
            actor_name = release["work"].get("actor")
            if actor_name and all(text_key(item) != text_key(actor_name) for item in matched_actors):
                matched_actors.append(actor_name)

        with direct_client(config["metatube_url"], transport=self.transport, headers=headers) as http:
            releases, missing = {}, {}
            succeeded_providers, provider_errors = [], []
            for idx, sub_provider in enumerate(selected_providers):
                if deadline - time.monotonic() <= 0 and succeeded_providers:
                    for skipped_provider in selected_providers[idx:]:
                        provider_errors.append((
                            skipped_provider,
                            IntegrationError("timeout", "本次查询达到时间上限，未完成该子源拉取。"),
                        ))
                    break
                sub_failed = None
                for query_actor in actors:
                    try:
                        rows = self._metatube_request(
                            http, "/v1/movies/search",
                            params={"q": query_actor, "provider": sub_provider, "fallback": "false"},
                            deadline=deadline, source_label=sub_provider,
                        ) or []
                    except IntegrationError as error:
                        if error.code in {"metatube_access", "metatube_network", "metatube_redirect"}:
                            raise
                        sub_failed = error
                        break
                    if not isinstance(rows, list) or len(rows) > 500:
                        sub_failed = IntegrationError("metatube_format", f"{sub_provider} 片单格式无法识别。")
                        break
                    valid = False
                    for row in rows:
                        row_provider, identifier = self._movie_id(row, allowed)
                        if not row_provider:
                            continue
                        valid = True
                        if self._not_video(row):
                            continue
                        cast = self._cast(row)
                        if cast and not self._match_actor(cast, actors):
                            cast_mismatch_count += 1
                            continue
                        pre_date = _day(row.get("release_date"))
                        if start_date and pre_date and pre_date < start_date:
                            continue
                        key = (row_provider.casefold(), identifier.casefold())
                        if key in releases:
                            continue
                        release = self._fanza_release(row, actors, config)
                        if release:
                            releases[key] = release
                            missing.pop(key, None)
                            remember_actor(release)
                        elif key not in missing:
                            missing[key] = (row_provider, row)
                    if rows and not valid:
                        sub_failed = IntegrationError("metatube_format", f"MetaTube 没有返回可识别的 {sub_provider} 影片。")
                        break
                if sub_failed:
                    provider_errors.append((sub_provider, sub_failed))
                else:
                    succeeded_providers.append(sub_provider)
            if not succeeded_providers:
                raise provider_errors[0][1]
            queue = sorted(
                missing,
                key=lambda key: (not bool(self._cast(missing[key][1])),
                                 not bool(_day(missing[key][1].get("release_date"))), key[0], key[1]),
            )
            signature = digest(queue)
            continuation = subscription.get("continuation") or ""
            prior = re.fullmatch(r"([a-f0-9]{64}):([0-9]+)", continuation) if isinstance(continuation, str) else None
            prior_checked = {
                tuple(item)
                for item in (subscription.get("detail_checked") or [])
                if isinstance(item, (list, tuple)) and len(item) == 2
            } if continuation else set()
            if prior and prior[1] == signature and int(prior[2]) < len(queue):
                offset = int(prior[2])
                batch = [key for key in queue[offset:] if key not in prior_checked][:6]
            else:
                remaining_queue = [key for key in queue if key not in prior_checked]
                offset = len(queue) - len(remaining_queue)
                batch = remaining_queue[:6]
            processed = 0
            checked_keys = set(prior_checked)
            detail_error = None
            for key in batch:
                if deadline - time.monotonic() <= 0.5 and releases:
                    break
                row_provider, row = missing[key]
                try:
                    detail = self._metatube_request(
                        http, "/v1/movies/" + row_provider + "/" + row["id"],
                        deadline=deadline, source_label=row_provider,
                    )
                except IntegrationError as error:
                    if error.code == "timeout" and releases:
                        detail_error = detail_error or error
                        break
                    if (error.code == "metatube_http" and error.retryable) or (error.code == "blocked" and releases):
                        detail_error = detail_error or error
                        processed += 1
                        checked_keys.add(key)
                        continue
                    raise
                processed += 1
                checked_keys.add(key)
                if not detail:
                    continue
                detail_provider, identifier = self._movie_id(detail, {row_provider.casefold()})
                if not identifier or detail_provider.casefold() != key[0] or identifier.casefold() != key[1]:
                    detail_error = detail_error or IntegrationError("metatube_format", "MetaTube 详情与片单里的影片不一致。")
                    continue
                if self._not_video(detail):
                    continue
                detail_cast = self._cast(detail) or self._cast(row)
                if detail_cast and not self._match_actor(detail_cast, actors):
                    cast_mismatch_count += 1
                    continue
                release = self._fanza_release(row, actors, config, detail)
                if release:
                    releases[key] = release
                    remember_actor(release)
            still_pending = [key for key in queue if key not in checked_keys]
            if prior and prior[1] == signature and int(prior[2]) < len(queue):
                next_offset = offset + processed
                next_continuation = f"{signature}:{next_offset}" if next_offset < len(queue) and still_pending else None
            else:
                next_offset = len(queue) - len(still_pending)
                next_continuation = f"{signature}:{next_offset}" if still_pending else None
            detail_checked = sorted(list(k) for k in checked_keys if k in set(queue))[:500] if next_continuation else []
        if detail_error and not releases:
            raise detail_error
        films = {}
        for release in releases.values():
            code = release["work"]["code"]
            dedup_key = code_key(code)
            previous = films.get(dedup_key)
            identities = [*(previous.get("source_identities", []) if previous else []), release["source_identity"]]
            if previous is None or (previous["source_identity"]["bundled"] and not release["source_identity"]["bundled"]):
                release["source_identities"] = identities
                films[dedup_key] = release
            else:
                previous["source_identities"] = identities
        notices = []
        if provider_errors:
            notices.append("以下 MetaTube 子源本次未返回：" + "；".join(f"{name}（{err.message.rstrip('。')}）" for name, err in provider_errors))
        if detail_error and detail_error.code == "timeout":
            notices.append("部分条目详情拉取超时，已保留已读取结果，下轮会继续补查。")
        elif detail_error and detail_error.code == "blocked":
            notices.append(f"部分条目详情拉取受阻（{detail_error.message.rstrip('。')}），已保留其余结果。")
        if not films and cast_mismatch_count > 0:
            notices.append(f"MetaTube 搜到 {cast_mismatch_count} 条影片，但主演姓名与填写名称未完全匹配，建议补充该演员的日文原名或核对艺名。")
        message = " ".join(notices) if notices else None
        partial = bool(provider_errors or (detail_error and detail_error.code in {"timeout", "blocked"}))
        return {"title": " / ".join(matched_actors) if matched_actors else ", ".join(base_actors),
                "releases": list(films.values()), "continuation": next_continuation, "detail_checked": detail_checked,
                "partial": partial, "timezone": "Asia/Tokyo",
                "message": message}

    def _r18(self, subscription, config):
        _, identities = _actor_terms(subscription, config)
        matched_actors, seen_actor_ids, releases, syncing, missing_error = [], set(), {}, False, None
        for identity in identities:
            try:
                catalog = self.catalog.lookup(identity)
            except IntegrationError as error:
                if error.code == "r18_actor_missing":
                    missing_error = missing_error or error
                    continue
                raise
            syncing = syncing or bool(catalog["syncing"])
            if catalog["actor_id"] in seen_actor_ids:
                continue
            seen_actor_ids.add(catalog["actor_id"])
            matched_actors.append(catalog["actor"])
            for raw_code, title, released in catalog["rows"]:
                try:
                    raw_number = _clean_text(str(raw_code), 180)
                    clean_title = _clean_text(str(title or ""), 180)
                    clean_actor = _clean_text(str(catalog["actor"]), 180)
                    work = normalize_work({"category": "av", "title": clean_title, "code": raw_number, "actor": clean_actor,
                                           "actor_id": "r18dev:" + str(catalog["actor_id"]), "provider_id": "r18dev"}, config)
                except AppError:
                    continue
                source = {"source_id": raw_code, "source_number": raw_code, "search_number": raw_number,
                          "source_title": title, "bundled": False}
                prior = releases.get(work["work_key"])
                if prior and prior["release_date"] <= released:
                    prior["source_identities"].append(source)
                    continue
                releases[work["work_key"]] = {"id": work["code"], "title": work["title"], "release_date": released, "work": work,
                                              "flags": release_flags(title), "special": False, "source_identity": source,
                                              "source_identities": [*(prior.get("source_identities", []) if prior else []), source]}
        if not matched_actors:
            raise missing_error
        selected = [item for item in releases.values() if not subscription.get("start_date") or item["release_date"] >= subscription["start_date"]]
        ordered = sorted(selected, key=lambda item: (item["release_date"], item["id"]), reverse=True)
        return {"title": " / ".join(matched_actors), "releases": ordered, "continuation": None, "timezone": "Asia/Tokyo",
                "retry_after": 30 if syncing else None}
