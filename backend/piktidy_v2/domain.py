"""Resource identity, cloud names and archive decisions, independent of HTTP or SQLite."""
from __future__ import annotations

import base64
import hashlib
import json
import re
import unicodedata
from collections import defaultdict
from pathlib import PurePosixPath
from urllib.parse import parse_qsl, urlencode

from .errors import AppError


CATEGORIES = ("movie", "tv", "av")
VIDEO_EXTENSIONS = frozenset(".mkv .mp4 .m4v .avi .mov .webm .ts .m2ts .mpg .mpeg .wmv .flv .rmvb".split())
SUBTITLE_EXTENSIONS = frozenset(".srt .ass .sub .vtt".split())
NAMING_DEFAULTS = {"movie": ["title", "year"], "tv": ["title", "year"], "av": ["code"]}
TAG_GROUPS = (("UC", "C"), ("2160p", "1080p", "720p", "576p", "480p"), ("Remux", "Director's Cut"))
_TAG_NAMES = {tag.casefold(): tag for group in TAG_GROUPS for tag in group}
_TAG_NAMES.update({"4k": "2160p", "uhd": "2160p", "fhd": "1080p", "uncensored": "UC",
                   "directors cut": "Director's Cut", "director’s cut": "Director's Cut"})
_CODE = re.compile(r"(?<![A-Z0-9])(?:FC2[ _-]+PPV[ _-]+\d{1,12}|[A-Z]{2,12}[_-]+\d{1,12})(?![A-Z0-9]|\.\d)", re.I)
_EPISODE = re.compile(r"(?<![A-Z0-9])S(\d{1,3})[ ._-]*E(\d{1,3})(?![A-Z0-9])", re.I)
_SPECIAL = re.compile(r"(?<![A-Z0-9])(?:SP|OVA|OAD|Specials?|特典)[ ._#-]*(\d{1,3})(?![A-Z0-9])", re.I)
_RANGE = re.compile(r"(?:S\d+[ ._-]*E\d+)\s*(?:E\d+|[-~至]\s*(?:E|S\d+E)?\d+)", re.I)
_PART = re.compile(r"(?<![A-Z0-9])(?:part|cd|disc|disk)[ ._-]*(\d{1,2})(?:[ ._-]*of[ ._-]*(\d{1,2}))?(?![A-Z0-9])", re.I)
_LANGUAGE = frozenset("zh zho chi cmn chs cht sc tc gb big5 简 繁 简体 繁體 简中 繁中 en eng ja jpn jp ko kor de deu ger fr fra fre es spa it ita pt por ru rus uk ukr nl nld dut vi vie th tha ms msa id ind ar ara tr tur pl pol hi hin he heb sv swe no nor da dan fi fin cs ces sk slk el ell ro ron hu hun yue".split())
_STYLE = frozenset("forced sdh cc hi signs default commentary dub".split())


def _control(value):
    return any(unicodedata.category(char) in ("Cc", "Cf", "Cs") for char in value)


def strip_format_chars(value):
    """Strip invisible Unicode format characters (Cf, e.g. ZWSP/LRM/soft hyphen)."""
    return "".join(char for char in str(value or "") if unicodedata.category(char) != "Cf")


_TERM_SPLIT = re.compile(r"[\r\n,，;；、]+")


def text_key(value):
    return " ".join(unicodedata.normalize("NFKC", str(value or "")).casefold().split())


def split_terms(value, *, max_items=10, max_length=160, code="INVALID_TERMS", message="填写内容格式无效。"):
    raw_items = value if isinstance(value, (list, tuple)) else [value]
    terms, seen = [], set()
    for entry in raw_items:
        if entry is None:
            continue
        if isinstance(entry, bool) or not isinstance(entry, str):
            raise AppError(code, message, 422)
        for part in _TERM_SPLIT.split(entry):
            item = part.strip()
            if not item:
                continue
            if len(item) > max_length or any(ord(x) < 32 for x in item):
                raise AppError(code, message, 422)
            key = text_key(item)
            if key and key not in seen:
                seen.add(key)
                terms.append(item)
    if max_items and len(terms) > max_items:
        raise AppError(code, f"最多可填写 {max_items} 项。", 422)
    return terms


def parse_source_ids(provider, value, *, max_items=10):
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if provider in {"tvmaze", "bangumi"}:
        parts = split_terms(value, max_items=max_items, max_length=240,
                            code="INVALID_SUBJECT", message="请填写该作品的来源编号或作品页面链接。")
        ids, seen = [], set()
        for item in parts:
            match = re.search(r"(?:shows/|subject/)(\d+)", item)
            item = match[1] if match else item
            if not item.isascii() or not item.isdigit() or not 1 <= int(item) <= 999999999:
                raise AppError("INVALID_SUBJECT", "请填写该作品的来源编号或作品页面链接。", 422)
            if item not in seen:
                seen.add(item)
                ids.append(item)
        if not ids:
            raise AppError("INVALID_SUBJECT", "请填写该作品的来源编号或作品页面链接。", 422)
        return ids
    terms = split_terms(value, max_items=max_items, max_length=160,
                        code="INVALID_ACTOR", message="请填写演员姓名，R18.dev 也可填写演员编号。")
    if not terms:
        raise AppError("INVALID_ACTOR", "请填写演员姓名，R18.dev 也可填写演员编号。", 422)
    return terms


METATUBE_PROVIDERS = ("AVBASE", "FANZA", "MGS", "SOD", "DAHLIA", "FALENO", "AVE", "DUGA", "JavBus", "JAV321", "MadouQu")
_METATUBE_PROVIDER_NAMES = {name.casefold(): name for name in METATUBE_PROVIDERS}


def parse_metatube_providers(value, *, max_items=12):
    items = split_terms(value, max_items=max_items, max_length=32,
                        code="INVALID_SUBSCRIPTION", message="请至少选择一个有效的 MetaTube 数据来源。")
    if not items:
        raise AppError("INVALID_SUBSCRIPTION", "请至少选择一个有效的 MetaTube 数据来源。", 422)
    providers = []
    for item in items:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}", item):
            raise AppError("INVALID_SUBSCRIPTION", "MetaTube 数据来源名称格式无效。", 422)
        canonical = _METATUBE_PROVIDER_NAMES.get(item.casefold(), item)
        if all(existing.casefold() != canonical.casefold() for existing in providers):
            providers.append(canonical)
    return providers


def canonical_path(value):
    if not isinstance(value, str):
        raise AppError("INVALID_PATH", "请选择或填写网盘目录。", 422)
    value = value.strip().rstrip("/") or "/"
    invalid = not value.startswith("/") or "\\" in value or _control(value) or len(value.encode()) > 4096
    invalid |= value != "/" and any(part in ("", ".", "..") for part in value.split("/")[1:])
    if invalid:
        raise AppError("INVALID_PATH", "目录应是 OpenList 中的路径，例如 /PikPak/电影。", 422)
    return value


def path_key(value):
    return "/".join(unicodedata.normalize("NFKC", part).casefold().rstrip(" .") for part in canonical_path(value).split("/"))


def is_under(value, root, inclusive=False):
    value, root = canonical_path(value), canonical_path(root)
    return inclusive if value == root else value.startswith(root.rstrip("/") + "/")


def join_path(parent, name):
    if not isinstance(name, str) or name in ("", ".", "..") or "/" in name or "\\" in name:
        raise AppError("INVALID_PATH", "文件名不能包含目录分隔符。", 422)
    return canonical_path(parent).rstrip("/") + "/" + name


def validate_roots(roots):
    result = {name: canonical_path(roots[name]) if roots.get(name) else "" for name in ("temp", *CATEGORIES)}
    values = [(name, path_key(value)) for name, value in result.items() if value]
    for i, (name, value) in enumerate(values):
        for other_name, other in values[i + 1:]:
            if value == other or value.startswith(other.rstrip("/") + "/") or other.startswith(value.rstrip("/") + "/"):
                raise AppError("OVERLAPPING_DIRECTORIES", "临时目录与各分类目录需要分开，不能相同或互相包含。", 422,
                               details={"directories": [name, other_name]})
    return result


def safe_name(value, budget=180):
    value = unicodedata.normalize("NFKC", str(value or ""))
    value = "".join("_" if _control(char) else char for char in value)
    value = re.sub(r'[<>:"/\\|?*]', "_", value).strip().rstrip(" .")
    if not value or value in (".", ".."):
        raise AppError("NAME_REQUIRED", "请填写作品名称或番号。", 422)
    if re.fullmatch(r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[1-9]|LPT[1-9]", value.split(".")[0], re.I):
        value = "_" + value
    raw = value.encode()
    if len(raw) > budget:
        suffix = "~" + hashlib.sha256(raw).hexdigest()[:10]
        value = raw[:budget - len(suffix)].decode(errors="ignore").rstrip(" .") + suffix
    return value


def entry_fingerprint(entry):
    size = entry.get("size")
    return {"path": canonical_path(entry["path"]), "is_dir": bool(entry.get("is_dir")),
            "is_link": bool(entry.get("is_link")), "size": size,
            **{name: entry.get(name) or None for name in ("id", "modified", "created", "revision", "content_hash")}}


def same_object(expected, current):
    if current is None or not isinstance(current, dict):
        return False
    expected, current = entry_fingerprint(expected), entry_fingerprint(current)
    if expected["is_link"] or current["is_link"] or expected["is_dir"] != current["is_dir"] or expected["size"] != current["size"]:
        return False
    known = [name for name in ("id", "modified", "created", "revision", "content_hash") if expected[name] not in (None, "0", 0)]
    if not known or any(expected[name] != current[name] for name in known if name != "modified"):
        return False
    stable = bool(expected["content_hash"] and (expected["id"] or expected["created"]))
    if expected["modified"] and expected["modified"] != current["modified"] and not stable:
        return False
    return stable or any(expected[name] for name in ("id", "modified", "revision"))


def parse_magnet(value):
    if not isinstance(value, str) or _control(value) or len(value.encode()) > 8192:
        raise AppError("INVALID_MAGNET", "磁力链接格式无效或过长。", 422)
    value = value.strip()
    if not value.lower().startswith("magnet:?") or "#" in value or re.search(r"%(?![0-9a-f]{2})", value, re.I):
        raise AppError("INVALID_MAGNET", "请粘贴完整的 magnet:? 链接。", 422)
    try:
        pairs = parse_qsl(value[8:], keep_blank_values=True, errors="strict", max_num_fields=100)
    except (ValueError, UnicodeError):
        raise AppError("INVALID_MAGNET", "磁力链接中的参数无法识别。", 422) from None
    hashes, titles, kept, v2 = set(), [], [], []
    for name, content in pairs:
        if _control(name) or _control(content) or name.casefold().startswith("xt."):
            raise AppError("INVALID_MAGNET", "磁力链接的资源标识或参数无效。", 422)
        if name.casefold() == "xt":
            if content.casefold().startswith("urn:btih:"):
                raw = content[9:]
                if re.fullmatch(r"[0-9a-f]{40}", raw, re.I):
                    hashes.add(raw.lower())
                elif re.fullmatch(r"[a-z2-7]{32}", raw, re.I):
                    hashes.add(base64.b32decode(raw.upper()).hex())
                else:
                    raise AppError("INVALID_MAGNET", "磁力链接中的 v1 哈希无效。", 422)
            elif content.casefold().startswith("urn:btmh:"):
                v2.append(content)
        else:
            kept.append((name, content))
            if name.casefold() == "dn" and content.strip():
                titles.append(content.strip())
    if len(hashes) != 1 or len(set(v2)) > 1:
        message = "暂不支持只有 BitTorrent v2 哈希的磁力。" if v2 and not hashes else "磁力链接缺少唯一的 v1 资源哈希。"
        raise AppError("INVALID_MAGNET", message, 422)
    infohash = next(iter(hashes))
    magnet = "magnet:?" + urlencode([("xt", "urn:btih:" + infohash), *[("xt", item) for item in v2], *kept], safe=":")
    if len(magnet.encode()) > 8192:
        raise AppError("INVALID_MAGNET", "磁力链接规范化后过长。", 422)
    return {"magnet": magnet, "infohash": infohash, "title": titles[0] if titles else None,
            "conflicting_titles": len({text_key(title) for title in titles}) > 1}


def parse_magnet_batch(value):
    if isinstance(value, list):
        value = "\n".join(value)
    rows = [(line, row.strip()) for line, row in enumerate(str(value).splitlines(), 1) if row.strip()]
    if len(rows) > 20:
        raise AppError("BATCH_TOO_LARGE", "每次可粘贴 20 条磁力，请分批添加。", 422)
    result, seen = [], set()
    for line, row in rows:
        try:
            parsed = parse_magnet(row)
            result.append({"line": line, "valid": True, **parsed, "work": infer_work(parsed["title"] or ""),
                           "duplicate": parsed["infohash"] in seen})
            seen.add(parsed["infohash"])
        except AppError as error:
            result.append({"line": line, "valid": False, "error": error.public()})
    return result


_NON_CODES = frozenset({
    "CD", "DISC", "DISK", "EP", "PART", "SEASON", "SP", "OVA", "OAD",
    "HD", "FHD", "UHD", "WEB", "AC", "AAC", "DD", "DDP", "DTS", "EAC",
    "HDR", "SDR", "MP", "BT", "AV", "AVC", "HEVC", "FPS", "BIT",
    "DVD", "VCD", "VOL", "CH", "ISO", "WIN", "UTF",
})


def code_key(value):
    """Canonical comparison key for internal dedup/matching, never for display or naming."""
    raw = unicodedata.normalize("NFKC", str(value or "")).strip()
    if not raw:
        return ""
    hyphen = re.sub(r"[\s._‐‑‒–—−-]+", "-", raw).casefold()
    match = re.fullmatch(r"(fc2-ppv|[a-z]{2,12})-?0*(\d{1,12})", hyphen)
    if match:
        return f"{match[1]}-{int(match[2])}"
    return text_key(raw)


def code_regex(value):
    """Regex matching variants of code across separators and optional leading zeros."""
    raw = unicodedata.normalize("NFKC", str(value or "")).strip()
    if not raw:
        return None
    hyphen = re.sub(r"[\s._‐‑‒–—−-]+", "-", raw)
    match = re.fullmatch(r"(FC2-PPV|[A-Za-z]{2,12})-?0*(\d{1,12})", hyphen, re.I)
    if match:
        prefix, number = match[1], str(int(match[2]))
        expr = r"[ ._-]*".join(re.escape(part) for part in prefix.split("-")) + r"[ ._-]*0*" + re.escape(number)
        return re.compile(rf"(?<![A-Z0-9]){expr}(?![A-Z0-9])", re.I)
    return re.compile(rf"(?<![A-Z0-9]){re.escape(raw)}(?![A-Z0-9])", re.I)


def _extracted_code(token):
    raw = re.sub(r"[\s._‐‑‒–—−-]+", "-", unicodedata.normalize("NFKC", str(token)).strip()).upper()
    match = re.fullmatch(r"(FC2-PPV|[A-Z]{2,12})-?(\d{1,12})", raw)
    if not match or match[1] in _NON_CODES or int(match[2]) == 0:
        return None
    return token.strip()


def normalize_tags(values):
    if not isinstance(values, (list, tuple)):
        raise AppError("INVALID_TAGS", "请选择版本标签。", 422)
    tags = []
    for value in values:
        name = _TAG_NAMES.get(text_key(value))
        if not name or name in tags:
            raise AppError("INVALID_TAGS", "版本标签不受支持或重复。", 422)
        tags.append(name)
    if any(len(set(group) & set(tags)) > 1 for group in TAG_GROUPS):
        raise AppError("INVALID_TAGS", "同一组版本标签只能选一个。", 422)
    return [tag for group in TAG_GROUPS for tag in group if tag in tags]


def detected_tags(*titles):
    text = unicodedata.normalize("NFKC", " ".join(str(title or "") for title in titles))
    found = set()
    for match in re.finditer(r"(?<![A-Z0-9])(?:uncensored|uc|2160p|1080p|720p|576p|480p|4k|uhd(?!-\d)|fhd(?!-\d)|remux|director[’']?s[ ._-]+cut)(?![A-Z0-9])|\[(c)\]", text, re.I):
        name = re.sub(r"[ ._-]+", " ", match[1] or match[0]).casefold()
        if name in _TAG_NAMES:
            found.add(_TAG_NAMES[name])
    return [tag for group in TAG_GROUPS for tag in group if tag in found]


def _number(value, name, minimum, maximum):
    if value in (None, ""):
        return None
    if isinstance(value, str) and re.fullmatch(r"\d+", value):
        value = int(value)
    if type(value) is not int or not minimum <= value <= maximum:
        raise AppError("INVALID_WORK", f"{name}应是 {minimum} 到 {maximum} 的整数。", 422)
    return value


def normalize_work(draft, settings=None):
    settings, draft = settings or {}, dict(draft or {})
    category = draft.get("category", "movie")
    if category not in CATEGORIES:
        raise AppError("INVALID_CATEGORY", "请选择电影、剧集或演员与番号。", 422)
    result = {name: None for name in ("title", "code", "actor", "actor_id", "metadata_id", "source_title", "source_episode_id", "provider_id", "suffix")}
    for name in result:
        value = draft.get(name)
        if value in (None, ""):
            continue
        value = unicodedata.normalize("NFKC", str(value)).strip()
        if _control(value) or value in (".", "..") or len(value) > (400 if name == "source_title" else 180):
            raise AppError("INVALID_WORK", "作品信息包含无法使用的文字。", 422)
        result[name] = value or None
    if category != "av":
        result["code"] = result["actor"] = result["actor_id"] = None
    result["title"] = result["title"] or result["code"]
    if not result["title"]:
        raise AppError("WORK_TITLE_REQUIRED", "请填写作品名称，或填写番号。", 422)
    if result["actor"]:
        result["actor"] = settings.get("actor_aliases", {}).get(text_key(result["actor"]), result["actor"])
    if result["metadata_id"] and result["metadata_id"].isascii() and result["metadata_id"].isdecimal():
        result["metadata_id"] = "tmdb:" + str(int(result["metadata_id"]))
    result.update(category=category, year=_number(draft.get("year"), "年份", 1800, 2199) if category != "av" else None,
                  season=_number(draft.get("season"), "季号", 0, 999) if category == "tv" else None,
                  episode=_number(draft.get("episode"), "集号", 1, 999) if category == "tv" else None,
                  part=_number(draft.get("part"), "分段号", 1, 99), tags=normalize_tags(draft.get("tags", [])),
                  actor_layer=bool(draft.get("actor_layer", settings.get("actor_layer", False))) and category == "av",
                  keep_subtitles=draft.get("keep_subtitles", settings.get("keep_subtitles", True)))
    if type(result["keep_subtitles"]) is not bool:
        raise AppError("INVALID_WORK", "保留字幕应是开关选项。", 422)
    if result["actor_layer"] and not result["actor"]:
        raise AppError("ACTOR_REQUIRED", "启用演员目录时，请填写主要演员。", 422)
    identity = ("code", code_key(result["code"])) if result["code"] else ("id", result["metadata_id"]) if result["metadata_id"] else (
        "title", text_key(result["title"]), result["year"], result["actor_id"] or text_key(result["actor"]) if category == "av" else None)
    result["work_key"] = category + ":" + hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()[:32]
    result["version_key"] = hashlib.sha256(json.dumps((result["tags"], text_key(result["suffix"])), ensure_ascii=False).encode()).hexdigest()[:24]
    result["identity_ambiguous"] = not (result["code"] or result["metadata_id"] or result["year"])
    return result


def work_history_key(work):
    """Canonical per-work or per-episode key for reconnecting orders and owned marks."""
    if not isinstance(work, dict) or not work:
        return None
    category = work.get("category") or "movie"
    if category == "av" and work.get("code"):
        code = code_key(work["code"])
        if code:
            return "av:code:" + code
    if category == "tv":
        base = (
            ("id", work["metadata_id"])
            if work.get("metadata_id")
            else ("title", text_key(work.get("title")), work.get("year"))
        )
        episode = (
            work.get("season"),
            work.get("episode"),
            (work.get("source_episode_id") or None) if work.get("episode") is None else None,
        )
        return "tv:" + hashlib.sha256(json.dumps((base, episode), ensure_ascii=False).encode()).hexdigest()[:32]
    identity = (
        ("id", work["metadata_id"])
        if work.get("metadata_id")
        else (
            "title",
            text_key(work.get("title")),
            work.get("year"),
            (work.get("actor_id") or text_key(work.get("actor"))) if category == "av" else None,
        )
    )
    return category + ":" + hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()[:32]


def work_history_keys(work, item=None, aliases=()):
    """Return canonical work history keys including FANZA bundled aliases and TV title+episode fallback keys."""
    keys = []
    primary = work_history_key(work)
    if primary:
        keys.append(primary)
    if not isinstance(work, dict):
        return keys
    category = work.get("category") or "movie"
    if category == "av" and isinstance(item, dict):
        identities = list(item.get("source_identities") or [])
        if item.get("source_identity"):
            identities.append(item["source_identity"])
        for identity in identities:
            if isinstance(identity, dict) and identity.get("bundled") and identity.get("source_number"):
                alias = work_history_key({**work, "code": identity["source_number"]})
                if alias and alias not in keys:
                    keys.append(alias)
    elif category == "tv" and work.get("season") is not None and work.get("episode") is not None:
        names = [work.get("title")]
        if isinstance(item, dict):
            names.extend(item.get("title_aliases") or [])
        names.extend(aliases or ())
        season, episode = work.get("season"), work.get("episode")
        for name in names:
            norm = text_key(name)
            if not norm:
                continue
            fallback = "tv:title:" + hashlib.sha256(
                json.dumps((norm, season, episode), ensure_ascii=False).encode()
            ).hexdigest()[:32]
            if fallback not in keys:
                keys.append(fallback)
    return keys


def infer_work(title, category=None):
    raw = unicodedata.normalize("NFKC", str(title or "")).strip()
    episode, special = _EPISODE.search(raw), _SPECIAL.search(raw)
    code_match = next(((match, extracted) for match in _CODE.finditer(raw) if (extracted := _extracted_code(match[0]))), None)
    year = re.search(r"[\[(]((?:18|19|20|21)\d{2})[\])]", raw)
    inferred = category or ("tv" if episode or special else "av" if code_match else "movie")
    boundary = min([match.start() for match in (episode, special, year) if match] or [len(raw)])
    name = raw[:boundary] or raw
    name = re.sub(r"^(?:\[[^\]]{1,48}\]\s*)+", "", name)
    name = re.sub(r"\s*[\[(](?:2160p|1080p|720p|576p|480p|4k|uc|c|uncensored|remux|director[’']?s[ ._-]+cut)[\])]\s*", " ", name, flags=re.I)
    if PurePosixPath(name.strip()).suffix.lower() in VIDEO_EXTENSIONS:
        name = str(PurePosixPath(name.strip()).with_suffix(""))
    name = re.sub(r"(?:[ ._-]+(?:2160p|1080p|720p|576p|480p|4k|uc|uncensored|remux|director[’']?s[ ._-]+cut))+$", "", name, flags=re.I)
    name = name.strip(" ._-[]()") or raw
    if inferred == "av" and code_match:
        number = code_match[1]
        name = number or name
    else:
        number = None
    return {"category": inferred, "title": name[:180], "code": number, "year": int(year[1]) if year and inferred != "av" else None,
            "season": int(episode[1]) if episode else 0 if special else None,
            "episode": int(episode[2]) if episode else int(special[1]) if special else None, "source_title": raw[:400] or None}


def work_stem(work, blocks=None):
    blocks = blocks or NAMING_DEFAULTS[work["category"]]
    allowed = {"title", "year"} if work["category"] != "av" else {"title", "code", "actor"}
    if (not isinstance(blocks, list) or not blocks or len(blocks) > 3 or len(set(blocks)) != len(blocks)
            or not set(blocks) <= allowed or not ({"title", "code"} & set(blocks))):
        raise AppError("INVALID_NAMING", "命名需保留作品名称或番号，每个项目只使用一次。", 422)
    values = {"title": work["title"], "code": work["code"] or work["title"], "actor": work["actor"],
              "year": f"({work['year']})" if work["year"] is not None else None}
    parts = [values[name] for name in blocks if values[name]]
    if work["category"] == "av" and "title" in blocks and "code" in blocks and values["title"] == values["code"]:
        parts = [values[name] for name in blocks if values[name] and name != "title"]
    return safe_name((" - " if work["category"] == "av" else " ").join(parts), 110)


def preview_paths(work, settings, target_dir=None, flat=False, extension=".mkv"):
    work = normalize_work(work, settings)
    root = settings.get("roots", {}).get(work["category"], "")
    if not root:
        return {"root": None, "work_dir": None, "file_dir": None, "file_path": None, "stem": None, "warnings": ["CATEGORY_NOT_CONFIGURED"]}
    root = canonical_path(root)
    core = work_stem(work, settings.get("naming", NAMING_DEFAULTS).get(work["category"]))
    parent = join_path(root, safe_name(work["actor"], 148)) if work["actor_layer"] else root
    directory = canonical_path(target_dir) if target_dir and not flat else join_path(parent, core)
    if not is_under(directory, root):
        raise AppError("TARGET_OUTSIDE_CATEGORY", "请选择当前分类目录里的存放位置。", 422)
    output = root if flat else directory
    episode = ""
    if work["category"] == "tv":
        if work["season"] is not None and not flat:
            output = join_path(directory, f"Season {work['season']:02d}")
        if work["season"] is None or work["episode"] is None:
            return {"root": root, "work_dir": directory, "file_dir": output, "file_path": None, "stem": None, "warnings": ["EPISODE_UNKNOWN"]}
        episode = f" - S{work['season']:02d}E{work['episode']:02d}"
    tags = " - " + "".join("[" + tag + "]" for tag in work["tags"]) if work["tags"] else ""
    suffix = " - " + safe_name(work["suffix"], 40) if work["suffix"] else ""
    part = f"-part{work['part']}" if work["part"] is not None else ""
    stem = safe_name(core + episode + tags + suffix + part, 220)
    if not re.fullmatch(r"\.[a-z0-9]{1,8}", extension, re.I):
        raise AppError("INVALID_EXTENSION", "文件扩展名无效。", 422)
    return {"root": root, "work_dir": directory, "file_dir": output, "file_path": join_path(output, stem + extension), "stem": stem, "warnings": []}


def _hints(path, task_dir):
    relative = path[len(task_dir.rstrip("/")) + 1:]
    filename = PurePosixPath(relative).stem
    direct = unicodedata.normalize("NFKC", filename)
    ancestors = unicodedata.normalize("NFKC", str(PurePosixPath(relative).parent))
    episodes = {(int(item[1]), int(item[2])) for item in _EPISODE.finditer(direct)}
    episodes.update((0, int(item[1])) for item in _SPECIAL.finditer(direct))
    seasons = {season for season, _ in episodes}
    numbers = {number for _, number in episodes}
    for match in re.finditer(r"(?<![A-Z0-9])(?:season[ ._-]*|s)(\d{1,3})(?![A-Z0-9])|第\s*(\d{1,3})\s*季", direct, re.I):
        seasons.add(int(match[1] or match[2]))
    for match in re.finditer(r"(?<![A-Z0-9])(?:episode[ ._-]*|ep?[ ._-]*)(\d{1,3})(?![A-Z0-9])|第\s*(\d{1,3})\s*[集话話]", direct, re.I):
        numbers.add(int(match[1] or match[2]))
    if not seasons:
        seasons = {int(match[1] or match[2]) for match in re.finditer(r"(?:season[ ._-]*|\bs)(\d{1,3})|第\s*(\d{1,3})\s*季", ancestors, re.I)}
        if re.search(r"(?:^|/)(?:specials?|特典|番外)(?:/|$)", ancestors, re.I):
            seasons.add(0)
    if not numbers and not _RANGE.search(ancestors):
        numbers = {int(match[2]) for match in _EPISODE.finditer(ancestors)}
    part_matches = list(_PART.finditer(direct)) or list(_PART.finditer(ancestors))
    parts = {int(match[1]) for match in part_matches}
    totals = {int(match[2]) for match in part_matches if match[2]}
    chinese = re.search(r"(?:^|[\[（(\s._-])([上下])(?:集|篇)?[\]）)\s]*$", direct)
    if chinese:
        parts.add(1 if chinese[1] == "上" else 2)
    return {"season": next(iter(seasons)) if len(seasons) == 1 else None,
            "episode": next(iter(numbers)) if len(numbers) == 1 else None,
            "part": next(iter(parts)) if len(parts) == 1 else None,
            "part_total": next(iter(totals)) if len(totals) == 1 else None,
            "episode_conflict": bool(_RANGE.search(direct) or len(seasons) > 1 or len(numbers) > 1 or 0 in numbers),
            "part_conflict": len(parts) > 1 or len(totals) > 1 or 0 in parts or 0 in totals,
            "tags": detected_tags(direct, ancestors)}


def _language_token(token):
    token = token.casefold()
    return token in _LANGUAGE or token in _STYLE or ("-" in token and token.split("-")[0] in _LANGUAGE and bool(re.fullmatch(r"[a-z]{2,3}(?:-[a-z0-9]{2,8}){1,2}", token)))


def subtitle_suffix(stem):
    parts = stem.split(".")
    index = len(parts)
    while index > 1 and _language_token(parts[index - 1]):
        index -= 1
    return ".".join(parts[:index]), "." + ".".join(parts[index:]) if index < len(parts) else ""


def _promotion(path, task_dir, work):
    stem = PurePosixPath(path).stem
    if text_key(stem) in (text_key(work["title"]), text_key(work.get("code"))):
        return False
    parents = path[len(task_dir.rstrip("/")) + 1:].split("/")[:-1]
    if any(text_key(part) in ("ad", "ads", "sample", "samples", "advertisements", "promo", "广告", "样片", "宣传") for part in parents):
        return True
    return bool(re.fullmatch(r"(?:sample|trailer|teaser|promo|ad|advert|advertisement|advertisements|preview|广告(?:图|片)?|样片|预告|宣传)(?:[ ._-]+(?:\d{1,4}|\d{3,4}p|4k))*", stem, re.I)
                or re.search(r"(?:\[(?:sample|trailer|promo|广告|样片)\]|[._](?:sample|trailer|promo)|\s-\s*(?:sample|trailer|promo))$", stem, re.I))


def build_plan(task, entries, existing=None, review=None):
    snapshot = task["snapshot"]
    work = normalize_work({**task["work"], **({"suffix": review["suffix"]} if review and "suffix" in review else {})}, snapshot)
    task_dir = canonical_path(task["task_dir"])
    review = review or {}
    mode = task.get("target_mode", "directory")
    root = snapshot["roots"][work["category"]]
    initial = preview_paths(work, snapshot, task.get("target_dir"), mode == "flat")
    candidates, subtitles, retained, junk, moves = [], [], [], [], []
    plan = {"state": "ready", "code": None, "message": None, "work_dir": initial["work_dir"], "target_root": root,
            "candidates": candidates, "subtitle_candidates": [], "moves": moves, "retained": retained,
            "junk": junk, "directories": [], "warnings": [], "segment_groups": [], "conflicts": [], "replaceable": False}
    sources = []
    seen = set()
    for raw in entries:
        entry = entry_fingerprint(raw)
        key = path_key(entry["path"])
        if not is_under(entry["path"], task_dir) or key in seen:
            raise AppError("INCOMPLETE_SCAN", "目录包含重复或越界文件，请重新读取。")
        seen.add(key)
        sources.append(entry)
    plan["sources"] = sorted(sources, key=lambda item: item["path"])
    by_path = {path_key(item["path"]): item for item in sources}
    for item in sources:
        for parent in PurePosixPath(item["path"]).parents:
            if str(parent) == task_dir:
                break
            ancestor = by_path.get(path_key(str(parent)))
            if ancestor and (not ancestor["is_dir"] or ancestor["is_link"] or ancestor["path"] != str(parent)):
                raise AppError("INCOMPLETE_SCAN", "目录中的链接或别名无法安全整理。")
    threshold = snapshot.get("thresholds_mib", {}).get(work["category"], 30) * 1024 * 1024
    threshold = snapshot.get("min_video_bytes", threshold)

    def hold(code, message, failed=False):
        plan.update(state="failed" if failed else "needs_review", code=code, message=message, moves=[], junk=[])
        plan["revision"] = hashlib.sha256(json.dumps(plan, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        return plan

    for entry in sources:
        path, extension = entry["path"], PurePosixPath(entry["path"]).suffix.lower()
        if entry["is_link"]:
            retained.append({"path": path, "reason": "链接保留"})
        elif entry["is_dir"]:
            plan["directories"].append(entry)
        elif type(entry["size"]) is not int or entry["size"] < 0:
            return hold("INCOMPLETE_SCAN", "没有读到完整文件信息，稍后重新核对。", True)
        elif extension in VIDEO_EXTENSIONS:
            if entry["size"] < threshold or _promotion(path, task_dir, work):
                junk.append({"path": path, "fingerprint": entry, "reason": "样片或过小视频"})
            else:
                candidates.append({**_hints(path, task_dir), "path": path, "size": entry["size"], "fingerprint": entry, "selected": True})
        elif extension in SUBTITLE_EXTENSIONS:
            subtitles.append(entry)
        elif extension in (".txt", ".url", ".html", ".htm", ".apk", ".exe") or (extension in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp") and _promotion(path, task_dir, work)):
            junk.append({"path": path, "fingerprint": entry, "reason": "附带杂项"})
        else:
            retained.append({"path": path, "reason": "附件保留"})
    if not candidates:
        return hold("NO_VALID_VIDEO", "没有找到达到体积设置的正片，所有文件已保留。", True)
    selected = set(review.get("video_paths", [item["path"] for item in candidates]))
    if not selected or not selected <= {item["path"] for item in candidates}:
        raise AppError("VIDEO_SELECTION_REQUIRED", "请至少选择一个当前目录里的视频。", 422)
    chosen = []
    source_hints = _hints(join_path(task_dir, (work["source_title"] or "source").replace("/", "_").replace("\\", "_") + ".mkv"), task_dir)
    for item in candidates:
        item["selected"] = item["path"] in selected
        item["source_part"] = None if item["part_conflict"] else item["part"]
        overrides = review.get("video_overrides", {}).get(item["path"], {})
        if not item["selected"]:
            retained.append({"path": item["path"], "reason": "未选视频保留"})
            continue
        if work["category"] == "tv":
            for name in ("season", "episode"):
                confirmed = work[name] if len(selected) == 1 or name == "season" else None
                if len(selected) == 1 and item[name] is not None and confirmed is not None and item[name] != confirmed:
                    item["episode_conflict"] = True
                if item[name] is None:
                    item[name] = confirmed if confirmed is not None else source_hints[name] if len(selected) == 1 and not source_hints["episode_conflict"] else None
        else:
            item.update(season=None, episode=None, episode_conflict=False)
        if len(selected) == 1 and work["part"] is not None:
            item["part_conflict"] |= item["part"] not in (None, work["part"])
            item["part"] = work["part"]
        for name, value in overrides.items():
            if name not in ("season", "episode", "part"):
                raise AppError("INVALID_REVIEW", "文件信息只能修正季、集和分段。", 422)
            item[name] = _number(value, {"season": "季号", "episode": "集号", "part": "分段"}[name], 0 if name == "season" else 1, 99 if name == "part" else 999)
            if name == "part":
                item.update(part_conflict=False, part_total=None)
        if work["category"] == "tv" and ("season" in overrides or "episode" in overrides) and item["season"] is not None and item["episode"] is not None:
            item["episode_conflict"] = False
        chosen.append(item)
    groups = defaultdict(list)
    for item in chosen:
        group_id = f"s{item['season']}e{item['episode']}" if work["category"] == "tv" else "work"
        groups[group_id].append(item)
    for group_id, items in groups.items():
        order = review.get("segment_orders", {}).get(group_id)
        if order is not None:
            if not isinstance(order, list) or len(order) != len(items) or set(order) != {item["path"] for item in items}:
                raise AppError("INVALID_SEGMENT_ORDER", "请排序同一组的全部视频，不可缺项或跨集。", 422)
            for item in items:
                item.update(part=order.index(item["path"]) + 1, part_total=len(items), part_conflict=False)
        if len(items) > 1:
            parts = [item["part"] for item in items]
            valid = None not in parts and sorted(parts) == list(range(1, len(items) + 1)) and not any(item["part_conflict"] or item["part_total"] not in (None, len(items)) for item in items)
            plan["segment_groups"].append({"id": group_id, "video_paths": [item["path"] for item in sorted(items, key=lambda item: (item["part"] or 999, item["path"]))],
                                           "needs_order": not valid, "season": items[0]["season"], "episode": items[0]["episode"]})
    if work["category"] == "tv" and any(item["season"] is None or item["episode"] is None or item["episode_conflict"] for item in chosen):
        return hold("EPISODE_UNKNOWN", "请补充或修正视频的季号和集号。")
    if any(group["needs_order"] for group in plan["segment_groups"]):
        code = "PART_ORDER_AMBIGUOUS" if any(item["part"] is not None or item["part_conflict"] for item in chosen) else "MAIN_VIDEO_AMBIGUOUS"
        return hold(code, "请选择正片，或确认这些视频的分段顺序。")
    for item in chosen:
        group_id = f"s{item['season']}e{item['episode']}" if work["category"] == "tv" else "work"
        count = len(groups[group_id])
        if item["part_conflict"] or count == 1 and item["part"] not in (None, 1) or item["part_total"] not in (None, count):
            return hold("PART_ORDER_AMBIGUOUS", "分段不完整，请确认顺序或移除分段号。")
    rendered = {}
    for item in chosen:
        output = preview_paths({**work, **{name: item[name] for name in ("season", "episode", "part")}}, snapshot,
                               task.get("target_dir"), mode == "flat", PurePosixPath(item["path"]).suffix)
        rendered[item["path"]] = output
        moves.append({"source": item["path"], "target": output["file_path"], "kind": "video", "fingerprint": item["fingerprint"],
                      "season": item["season"], "episode": item["episode"], "part": item["part"]})
    for entry in subtitles:
        path, stem, extension = entry["path"], PurePosixPath(entry["path"]).stem, PurePosixPath(entry["path"]).suffix
        if extension.lower() == ".sub" and path_key(str(PurePosixPath(path).with_suffix(".idx"))) in by_path:
            retained.append({"path": path, "reason": "与 IDX 成对，保留原件"})
            continue
        if not work["keep_subtitles"]:
            retained.append({"path": path, "reason": "本单不整理字幕"})
            continue
        bindings = review.get("subtitle_bindings", {})
        if path in bindings and bindings[path] is None:
            retained.append({"path": path, "reason": "字幕保留"})
            continue
        matches, unsafe_matches, suffix, unsafe = [], [], "", False
        stem_parts = stem.split(".")
        for video in candidates:
            prefix = PurePosixPath(video["path"]).stem
            prefix_parts = prefix.split(".")
            if text_key(stem) == text_key(prefix):
                matches.append(video)
                suffix = ""
            elif len(stem_parts) > len(prefix_parts) and text_key(".".join(stem_parts[:len(prefix_parts)])) == text_key(prefix):
                tail_parts = stem_parts[len(prefix_parts):]
                if all(_language_token(token) for token in tail_parts):
                    matches.append(video)
                    suffix = "." + ".".join(tail_parts)
                else:
                    unsafe_matches.append(video)
        if not matches and unsafe_matches:
            matches = unsafe_matches
            unsafe = True
            _, suffix = subtitle_suffix(stem)
        same_dir = [item for item in matches if PurePosixPath(item["path"]).parent == PurePosixPath(path).parent]
        matches = same_dir or matches
        if not matches:
            unsigned, suffix = subtitle_suffix(stem)
            hint = _hints(join_path(str(PurePosixPath(path).parent), unsigned + ".mkv"), task_dir)
            if hint["episode"] is not None or hint["part"] is not None or hint["tags"]:
                matches = []
                for video in candidates:
                    compatible = all(hint[field] is None or video[field] == hint[field] for field in ("season", "episode"))
                    if hint["part"] is not None:
                        compatible &= video.get("source_part", video["part"]) == hint["part"]
                    if compatible and set(hint["tags"]) <= set(video["tags"]):
                        matches.append(video)
                unsafe |= bool(matches and re.search(r"\.[a-z][a-z-]{1,20}$", unsigned, re.I))
        if path in bindings:
            if bindings[path] not in selected:
                raise AppError("INVALID_SUBTITLE_BINDING", "字幕需要配对到所选的视频。", 422)
            matches = [item for item in chosen if item["path"] == bindings[path]]
            unsafe = False
        selected_matches = [item for item in matches if item["path"] in selected]
        if matches and not selected_matches:
            retained.append({"path": path, "reason": "对应未选视频，保留字幕"})
        elif unsafe or len(selected_matches) > 1:
            plan["subtitle_candidates"].append({"path": path, "video_paths": [item["path"] for item in selected_matches], "reason": "请选择字幕对应的视频"})
        elif not selected_matches:
            retained.append({"path": path, "reason": "未匹配字幕保留"})
        else:
            output = rendered[selected_matches[0]["path"]]
            moves.append({"source": path, "target": join_path(output["file_dir"], output["stem"] + suffix + extension),
                          "kind": "subtitle", "video_source": selected_matches[0]["path"], "fingerprint": entry})
    if plan["subtitle_candidates"]:
        return hold("SUBTITLE_REVIEW_REQUIRED", "有字幕需要确认对应的视频。")
    targets = defaultdict(list)
    for move in moves:
        targets[path_key(move["target"])].append(move)
    existing_keys = defaultdict(list)
    for entry in existing or []:
        existing_keys[path_key(entry["path"])].append(entry)
    for key, planned in targets.items():
        occupied = existing_keys.get(key, [])
        if len(planned) > 1 or occupied:
            plan["conflicts"].append({"target": planned[0]["target"], "sources": [item["source"] for item in planned],
                                     "existing": occupied[0]["path"] if occupied else None, "fingerprint": entry_fingerprint(occupied[0]) if occupied else None})
        for ancestor in PurePosixPath(planned[0]["target"]).parents:
            if not is_under(str(ancestor), root, True):
                break
            for entry in existing_keys.get(path_key(str(ancestor)), []):
                if not entry["is_dir"] or entry.get("is_link") or entry["path"] != str(ancestor):
                    plan["conflicts"].append({"target": str(ancestor), "existing": entry["path"], "fingerprint": entry_fingerprint(entry), "sources": []})
    if plan["conflicts"]:
        plan["replaceable"] = all(item["fingerprint"] and not item["fingerprint"]["is_dir"] and not item["fingerprint"]["is_link"] and item["sources"] and same_object(item["fingerprint"], item["fingerprint"]) for item in plan["conflicts"])
        return hold("ARCHIVE_TARGET_CONFLICT", "已有同名文件，请改版本后缀，或选择备份旧件后替换。")
    plan["revision"] = hashlib.sha256(json.dumps(plan, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    return plan
