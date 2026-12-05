"""SubtitleCat lookup and subtitle text validation."""

from __future__ import annotations

import re
import time
from posixpath import basename, dirname, splitext
from urllib.parse import quote, unquote, urlsplit

from bs4 import BeautifulSoup

from ..domain import VIDEO_EXTENSIONS, canonical_path, code_key, code_regex, path_key, text_key
from ..errors import AppError
from ..store import digest
from .transport import IntegrationError, PublicHTTP


LANGUAGES = ("zh-CN", "zh-TW", "en", "ja")
EXTENSIONS = (".srt", ".ass", ".vtt")
_ALIASES = {
    "zh-CN": {"zh-cn", "zh-hans", "zh-hans-cn", "zh-sg", "chs", "sc", "zh", "chi", "zho"},
    "zh-TW": {"zh-tw", "zh-hant", "zh-hant-tw", "zh-hant-hk", "zh-hk", "cht", "tc", "zh", "chi", "zho"},
    "en": {"en", "eng", "en-us", "en-gb"}, "ja": {"ja", "jp", "jpn", "ja-jp"},
}
_EPISODE = re.compile(r"(?<![a-z0-9])s([0-9]{1,3})[ ._-]*e([0-9]{1,3})(?![0-9])", re.I)
_LOOSE_EPISODE = re.compile(r"(?:\s[-–]\s|(?<![a-z0-9])(?:ep|e)[ ._-]*)0*([0-9]{1,3})(?![a-z0-9])", re.I)
_YEAR = re.compile(r"(?<![a-z0-9])(?:19|20)[0-9]{2}(?![a-z0-9])", re.I)
_PART = re.compile(r"(?<![a-z0-9])(?:part|cd|disc|disk)[ ._-]*([0-9]{1,2})(?![a-z0-9])", re.I)


def subtitle_target(video_path, language, extension):
    if language not in LANGUAGES or extension not in EXTENSIONS:
        raise AppError("SUBTITLE_FORMAT", "请选择支持的字幕语言和 SRT、ASS 或 VTT 文件。", 422)
    stem, video_extension = splitext(canonical_path(video_path))
    if video_extension.lower() not in VIDEO_EXTENSIONS:
        raise AppError("SUBTITLE_VIDEO", "请选择已归档的视频。", 422)
    target = stem + "." + language + extension
    if len(basename(target).encode()) > 255:
        raise AppError("SUBTITLE_NAME_LONG", "视频名称太长，无法在原名后添加字幕语言。", 422)
    return target


def existing_subtitle(video_path, language, entries):
    if language not in LANGUAGES:
        raise AppError("SUBTITLE_LANGUAGE", "请选择支持的字幕语言。", 422)
    stem = path_key(splitext(video_path)[0])
    for item in entries:
        path = item["path"]
        other, extension = splitext(path)
        other = path_key(other)
        if dirname(path) != dirname(video_path) or path == video_path:
            continue
        if extension.lower() in VIDEO_EXTENSIONS and other in {stem, stem + "." + language.lower()}:
            raise AppError("SUBTITLE_VIDEO_AMBIGUOUS", "旁边有另一个同名视频，请先给版本加上不同标签。", 409)
        if extension.lower() not in {".srt", ".ass", ".ssa", ".sub", ".vtt"}:
            continue
        suffix = other[len(stem) + 1:].split(".")[0].replace("_", "-") if other.startswith(stem + ".") else None
        if other == stem or suffix in _ALIASES[language]:
            return path
    return None


def normalize_subtitle(content, extension, language):
    if extension.lower() not in EXTENSIONS or language not in LANGUAGES or not isinstance(content, bytes) or not 0 < len(content) <= 1024**2:
        raise AppError("SUBTITLE_FORMAT", "请选择不超过 1 MiB 的 SRT、ASS 或 VTT 字幕。", 422)
    try:
        if content.startswith((b"\xff\xfe", b"\xfe\xff")):
            text = content.decode("utf-16")
        else:
            try:
                text = content.decode("utf-8-sig")
            except UnicodeDecodeError:
                text = content.decode({"zh-CN": "gb18030", "zh-TW": "cp950", "en": "cp1252", "ja": "cp932"}[language])
    except UnicodeError:
        raise AppError("SUBTITLE_ENCODING", "无法读取字幕文字，请将文件另存为 UTF-8。", 422) from None
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    cue = re.search(r"(?m)^[ \t]*(?:[0-9]{2,4}:)?[0-5][0-9]:[0-5][0-9][,.][0-9]{3}[ \t]+-->[ \t]+(?:[0-9]{2,4}:)?[0-5][0-9]:[0-5][0-9][,.][0-9]{3}", text)
    if extension == ".ass":
        valid = re.search(r"(?im)^\[Events\][ \t]*$", text) and re.search(r"(?im)^Dialogue:", text)
    else:
        valid = cue and (extension != ".vtt" or re.match(r"^WEBVTT(?:\s|$)", text))
    if not valid or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", text) or re.match(r"(?i)^\s*<(?:!doctype|html|script)\b", text):
        raise AppError("SUBTITLE_CONTENT", "文件没有有效的字幕时间轴，未上传。", 422)
    result = (text + "\n").encode("utf-8")
    if len(result) > 1024**2:
        raise AppError("SUBTITLE_SIZE", "字幕转换为 UTF-8 后超过 1 MiB。", 422)
    return result


def _words(value):
    return " ".join(re.findall(r"[^\W_]+", text_key(value)))


def _slot(value):
    matches = list(_EPISODE.finditer(value))
    if len(matches) != 1 or re.match(r"[ ._]*(?:e[0-9]|(?:[-–+&,]|and\b)\s*(?:e\s*)?[0-9])", value[matches[0].end():], re.I):
        return None
    return int(matches[0][1]), int(matches[0][2])


def _parts(value):
    result = {int(match[1]) for match in _PART.finditer(value)}
    if re.search(r"(?:^|[ ._\-[(])上(?:[ ._\-)\]]|$)", value):
        result.add(1)
    if re.search(r"(?:^|[ ._\-[(])下(?:[ ._\-)\]]|$)", value):
        result.add(2)
    return result


def _cuts(value):
    found = set()
    for name, pattern in {"extended": r"extended", "directors-cut": r"director[’']?s[ ._-]+cut", "theatrical": r"theatrical", "uncut": r"uncut|uncensored"}.items():
        if re.search(rf"(?<![a-z0-9])(?:{pattern})(?![a-z0-9])", value, re.I):
            found.add(name)
    return found


def _identity(work, source_path, video_path):
    title = str(work.get("title") or "").strip()
    code = work.get("code") if work.get("category") == "av" else None
    if code:
        cleaned = str(code).strip()
        pattern = code_regex(cleaned)
        terms = [cleaned]
        compact = re.sub(r"[ ._\-]+", "", cleaned)
        if compact and compact != cleaned:
            terms.append(compact)
        return terms, lambda value: bool(pattern and pattern.search(value)), None
    if not title:
        raise AppError("SUBTITLE_TITLE", "任务里没有可搜索的片名，可以上传本机字幕。", 422)
    episode = None
    if work.get("category") == "tv":
        slots = {_slot(basename(value)) for value in (source_path, video_path) if _EPISODE.search(basename(value))}
        if None in slots or len(slots) > 1:
            raise AppError("SUBTITLE_EPISODE", "视频包含多集或集号不一致，请上传对应字幕。", 422)
        if slots:
            episode = next(iter(slots))
        elif type(work.get("episode")) is int:
            episode = work.get("season") if type(work.get("season")) is int else 1, work["episode"]
        if episode is None:
            raise AppError("SUBTITLE_EPISODE", "这个视频的集号不明确，可以上传本机字幕。", 422)
    title_words = " " + _words(title) + " "
    year = work.get("year")
    def matches(value):
        if title_words not in " " + _words(value) + " ":
            return False
        if episode:
            if _EPISODE.search(value):
                return _slot(value) == episode
            loose = _LOOSE_EPISODE.findall(value)
            return episode[0] == 1 and len(loose) == 1 and int(loose[0]) == episode[1]
        years = _YEAR.findall(value)
        return type(year) is not int or not years or str(year) in years
    first = f"{title[:160]} S{episode[0]:02d}E{episode[1]:02d}" if episode else f"{title[:160]} {year}" if type(year) is int else title[:160]
    return list(dict.fromkeys((first, title[:160]))), matches, episode


def _automatic(work, candidate, source_path, video_path, episode):
    clean = re.sub(r"^(?:\[[^\[\]]{1,60}\][ ._-]*)+", "", candidate)
    words = re.findall(r"[^\W_]+", text_key(work.get("title")))
    prefix = re.match(r"[ ._-]+".join(map(re.escape, words)) + r"(?=$|[\W_])", text_key(clean)) if words else None
    suffix = text_key(clean)[prefix.end():] if prefix else text_key(clean)
    label_text = suffix if prefix and work.get("category") != "av" else candidate
    if re.search(r"\b(?:VR|trailer|preview|collection|compilation|best.of)\b|合集|総集|予告", label_text, re.I):
        return False
    years = set(_YEAR.findall(suffix))
    if work.get("category") != "av" and type(work.get("year")) is int and years and years != {str(work["year"])}:
        return False
    parts = _parts(source_path + " " + video_path)
    if type(work.get("part")) is int:
        parts.add(work["part"])
    if parts != _parts(candidate) or len(parts) > 1:
        return False
    cuts, offered = _cuts(source_path + " " + video_path), _cuts(candidate)
    if len(cuts) > 1 or len(offered) > 1 or (cuts and offered and cuts != offered):
        return False
    if work.get("category") == "av" and work.get("code"):
        codes = {
            code_key(token)
            for token in re.findall(r"(?<![a-z0-9])(?:FC2[ ._-]+PPV|[A-Z0-9]*[A-Z]{2,12})[ ._-]*[0-9]+(?![a-z0-9])", candidate, re.I)
        }
        return codes == {code_key(work["code"])}
    if _words(splitext(basename(source_path))[0]) == _words(candidate):
        return True
    if not prefix:
        return False
    positions = [match.start() for pattern in (_YEAR, _EPISODE, _LOOSE_EPISODE) if (match := pattern.search(suffix))]
    if suffix[:min(positions, default=len(suffix))].strip(" ._-()[]"):
        return False
    if episode:
        return True
    return type(work.get("year")) is int and years == {str(work["year"])}


def automatic_choice(candidates, language):
    matching = [item for item in candidates if item.get("automatic_match") is True and item.get("language") == language and item.get("extension") in EXTENSIONS]
    if len(matching) > 1:
        matching = [item for item in matching if "dislike" not in item.get("ratings", []) and not item.get("dislikes", 0)]
    if not matching:
        return None
    return max(matching, key=lambda item: ("like" in item.get("ratings", []) or item.get("likes", 0) > 0,
                                           item.get("downloads") if type(item.get("downloads")) is int else -1))


class SubtitleCat:
    host = "www.subtitlecat.com"

    def __init__(self, transport=None):
        self.transport = transport

    @staticmethod
    def _asset(value, extension):
        try:
            parsed = urlsplit(value)
            decoded = unquote(parsed.path, errors="strict")
            path = "/" + decoded.removeprefix("./").lstrip("/")
            if parsed.scheme or parsed.netloc or parsed.query or parsed.fragment or "\\" in decoded or "%" in decoded or any(ord(ch) < 32 for ch in decoded):
                return None
            if not re.fullmatch(r"/subs/[0-9]{1,10}/[^/]+\." + extension, path, re.I):
                return None
            return quote(path, safe="/")
        except (ValueError, UnicodeError, TypeError):
            return None

    def _page(self, http, path, deadline, params=None):
        response = http.get(f"https://{self.host}{path}", params=params, timeout=deadline - time.monotonic(), redirects=False)
        if "html" not in response.headers.get("content-type", "").lower():
            raise IntegrationError("subtitle_source_format", "字幕猫页面格式已变化，请上传本机字幕。")
        soup = BeautifulSoup(response.content, "html.parser", from_encoding="utf-8")
        if soup.select_one("#challenge-form, #cf-challenge-running, .cf-turnstile"):
            raise IntegrationError("blocked", "字幕猫要求访问验证，暂时无法查询。")
        return soup

    def _results(self, http, query, deadline):
        soup = self._page(http, "/index.php", deadline, {"search": query})
        table = soup.select_one("table.sub-table")
        heading = table.select_one("h2.sec-title") if table else None
        count = re.match(r"^([0-9][\d,]*) subtitles? found\b", heading.get_text(" ", strip=True), re.I) if heading else None
        if not count:
            raise IntegrationError("subtitle_source_format", "字幕猫查询页面无法识别。")
        result = []
        for link in table.select("tr td:first-child a[href]")[:100]:
            asset = self._asset(link["href"], "html")
            title = " ".join(link.get_text().split())
            if not asset or not title or len(title) > 240:
                continue
            row = link.find_parent("tr")
            candidate = {"title": title, "source": "字幕猫", "source_note": None, "downloads": None, "ratings": []}
            cell_text = " ".join(link.find_parent("td").get_text().split())
            note = cell_text[len(title):].strip() if cell_text.startswith(title) else ""
            if re.fullmatch(r"\(translated from .{1,80}\)", note, re.I):
                candidate["source_note"] = note
            rating = row.find("td", class_="sub-table__stars", recursive=False)
            rating_text = rating.get_text() if rating else ""
            candidate["ratings"] = [name for marker, name in (("👍", "like"), ("👎", "dislike")) if marker in rating_text]
            for metric in row.find_all("td", class_="sub-table__metric", recursive=False):
                label, value = metric.select_one(".sub-table__metric-label"), metric.select_one(".sub-table__metric-value")
                if label and label.get_text(" ", strip=True).casefold() == "downloads" and value:
                    cleaned = re.sub(r"\s*downloads?$", "", value.get_text(" ", strip=True), flags=re.I).replace(",", "")
                    candidate["downloads"] = int(cleaned) if cleaned.isascii() and cleaned.isdecimal() else None
            result.append((asset, candidate))
        if not result and count[1].replace(",", "") != "0":
            raise IntegrationError("subtitle_source_format", "字幕猫有条目，但下载链接无法识别。")
        return result

    def search(self, *, work, source_path, video_path, language, proxy=None, query=None):
        if language not in LANGUAGES:
            raise AppError("SUBTITLE_LANGUAGE", "请选择支持的字幕语言。", 422)
        queries, matches, episode = _identity(work, source_path, video_path)
        manual_query = str(query).strip()[:180] if query else ""
        if manual_query:
            queries = [manual_query]
            manual_words = [token for token in _words(manual_query).split() if token]
            manual_code = code_regex(manual_query)

            def manual_matches(value):
                if matches(value):
                    return True
                if manual_code and manual_code.search(value):
                    return True
                haystack = " " + _words(value) + " "
                if manual_words and all(f" {token} " in haystack for token in manual_words):
                    return True
                return text_key(manual_query) in text_key(value)
        else:
            manual_matches = matches
        deadline, ranked = time.monotonic() + 18, {}
        with PublicHTTP((self.host,), proxy, transport=self.transport) as http:
            for search_query in queries:
                for asset, item in self._results(http, search_query, deadline):
                    strict_match = matches(item["title"])
                    if strict_match or (manual_query and manual_matches(item["title"])):
                        automatic = strict_match and _automatic(work, item["title"], source_path, video_path, episode)
                        cut_conflict = bool(_cuts(source_path + " " + video_path) and _cuts(item["title"]) and _cuts(source_path + " " + video_path) != _cuts(item["title"]))
                        match_label = (
                            "自定义词匹配"
                            if not strict_match
                            else "剪辑版本需核对"
                            if cut_conflict
                            else "作品与集号匹配"
                            if episode
                            else "番号匹配"
                            if work.get("code")
                            else "作品匹配"
                        )
                        ranked.setdefault(asset, {**item, "automatic_match": automatic, "language": language,
                                                  "match": match_label, "_strict": strict_match})
                if len(ranked) >= 4:
                    break
            ordered = sorted(ranked, key=lambda asset: (not ranked[asset]["automatic_match"], "dislike" in ranked[asset]["ratings"],
                                                       "like" not in ranked[asset]["ratings"], -(ranked[asset]["downloads"] or 0)))
            output = []
            for asset in ordered[:4]:
                try:
                    soup = self._page(http, asset, deadline)
                except IntegrationError as error:
                    if error.http_status in {404, 410}:
                        continue
                    raise
                heading = soup.select_one("h2.sec-title")
                detail_title = heading.get_text(" ", strip=True) if heading else ""
                prefix = "All language subtitles for "
                item = ranked[asset]
                strict_item = item.get("_strict", True)
                detail_name = detail_title[len(prefix):] if detail_title.startswith(prefix) else ""
                valid_detail = bool(
                    detail_title.startswith(prefix)
                    and (
                        matches(detail_name)
                        if strict_item
                        else (text_key(detail_name) == text_key(item["title"]) or manual_matches(detail_name))
                    )
                )
                if not valid_detail:
                    raise IntegrationError("subtitle_source_identity", "字幕详情与搜索结果不一致，未下载。")
                link = soup.find("a", id="download_" + language, href=True)
                download_asset = self._asset(link["href"], "srt") if link else None
                if not download_asset or not download_asset.casefold().endswith("-" + language.casefold() + ".srt"):
                    continue
                public_item = {k: v for k, v in item.items() if k != "_strict"}
                output.append({**public_item, "id": digest([self.host, download_asset, language])[:32], "asset": download_asset, "extension": ".srt",
                               "automatic_match": public_item["automatic_match"] and _automatic(work, detail_name, source_path, video_path, episode)})
        return output

    def download(self, candidate, *, language, proxy=None):
        asset = self._asset(candidate.get("asset"), "srt")
        if not asset or not asset.casefold().endswith("-" + language.casefold() + ".srt") or candidate.get("id") != digest([self.host, asset, language])[:32]:
            raise AppError("SUBTITLE_CANDIDATE", "字幕候选已变化，请重新查找。", 422)
        with PublicHTTP((self.host,), proxy, transport=self.transport) as http:
            response = http.get(f"https://{self.host}{asset}", timeout=10, limit=1024**2)
        return normalize_subtitle(response.content, ".srt", language)
