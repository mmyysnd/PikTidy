"""Protocol regressions use synthetic HTTP, never the user's OpenList instance."""

import gzip
import io
import json
from pathlib import Path
from posixpath import basename, dirname
from urllib.parse import unquote
from uuid import uuid4

import httpx
import pytest

from piktidy_v2.domain import entry_fingerprint, normalize_work, parse_magnet
from piktidy_v2.errors import AppError
from piktidy_v2.integrations.metadata import tmdb_match
from piktidy_v2.integrations.openlist import OpenList, OpenListError, gcid
from piktidy_v2.integrations.r18catalog import R18Catalog
from piktidy_v2.integrations.releases import ReleaseService
from piktidy_v2.integrations.search import SearchService, parse_bt4g_rss, parse_btsow, parse_catalog
from piktidy_v2.integrations.subtitlecat import SubtitleCat, automatic_choice, normalize_subtitle
from piktidy_v2.integrations.transport import IntegrationError, PublicHTTP
from piktidy_v2.settings import Settings
from piktidy_v2.store import Store, Vault, digest
from piktidy_v2.subtitles import SubtitleService


FIXTURES = Path(__file__).parent / "fixtures"
ROOTS = {"temp": "/temp", "movie": "/movies", "tv": "/tv", "av": "/av"}
MAGNET = "magnet:?xt=urn:btih:" + "1" * 40 + "&dn=Fixture"
SRT = b"1\n00:00:01,000 --> 00:00:02,000\nFixture subtitle\n"


def response(data, code=200, *, status=200):
    return httpx.Response(status, json={"code": code, "message": "success" if code == 200 else "fixture problem", "data": data})


def object_row(name, *, directory=False, size=0, identity=None, content_hash=None):
    row = {"name": name, "is_dir": directory, "size": size, "modified": "2026-01-01T00:00:00Z",
           "created": "2026-01-01T00:00:00Z", "id": identity or name}
    if content_hash:
        row["hash_info"] = {"gcid": content_hash.removeprefix("gcid:")}
    return row


class CloudHTTP:
    """An in-memory OpenList server using the documented envelope and account paths."""
    def __init__(self):
        self.lists = {root: [] for root in ROOTS.values()}
        self.lists["/"] = [object_row(root.removeprefix("/"), directory=True) for root in ROOTS.values()]
        self.list_calls = []
        self.tasks = {}
        self.writes = []
        self.async_move = False
        self.lose_upload_response = False
        self.lose_move_response = False
        self.version = "v4.2.10"
        self.mount_modified = "2026-01-01T00:00:00Z"

    def __call__(self, request):
        route = request.url.path.removeprefix("/prefix")
        assert request.headers.get("authorization") == "fixture-token"
        if route == "/api/me":
            return response({"id": 17, "username": "fixture-user", "role": 2, "disabled": False,
                             "base_path": "/PikPak", "permission": 255})
        if route == "/api/public/settings":
            return response({"version": self.version})
        if route == "/api/admin/storage/list":
            return response({"total": 1, "content": [{"id": 4, "mount_path": "/PikPak", "driver": "PikPak",
                                                       "disabled": False, "status": "work", "modified": self.mount_modified}]})
        if route == "/api/fs/list":
            body = json.loads(request.content)
            assert isinstance(body["refresh"], bool)
            self.list_calls.append({"path": body["path"], "refresh": body["refresh"]})
            path = body["path"]
            if path not in self.lists:
                return response(None, 404)
            rows = self.lists[path]
            offset = (body["page"] - 1) * body["per_page"]
            return response({"write": path != "/", "provider": "Virtual" if path == "/" else "PikPak",
                             "total": len(rows), "content": rows[offset:offset + body["per_page"]]})
        if route.startswith("/api/task/offline_download/"):
            side = route.rsplit("/", 1)[-1]
            if side == "info":
                row = self.tasks.get(request.url.params["tid"])
                return response(row) if row else response(None, 404)
            return response(list(self.tasks.values()))
        self.writes.append(route)
        if route == "/api/fs/mkdir":
            path = json.loads(request.content)["path"]
            if path in self.lists:
                return response(None, 409)
            self.lists[dirname(path)].append(object_row(basename(path), directory=True))
            self.lists[path] = []
            return response(None)
        if route == "/api/fs/add_offline_download":
            body = json.loads(request.content)
            assert body["tool"] == "PikPak" and body["delete_policy"] == "delete_never" and len(body["urls"]) == 1
            task_id = uuid4().hex
            self.tasks[task_id] = {"id": task_id, "state": 1, "progress": 100,
                                   "creator": "fixture-user", "name": f"download {body['urls'][0]} to (/PikPak{body['path']})"}
            return response({"tasks": [{"id": task_id}]})
        if route == "/api/fs/rename":
            body = json.loads(request.content)
            assert body["overwrite"] is False and body["follow_seed"] is False
            source = next(row for row in self.lists[dirname(body["path"])] if row["name"] == basename(body["path"]))
            source["name"] = body["name"]
            return response(None)
        if route == "/api/fs/move":
            body = json.loads(request.content)
            assert body["overwrite"] is False and body["follow_seed"] is False and body["skip_existing"] is False and len(body["names"]) == 1
            if self.async_move:
                return response({"tasks": [{"id": "unexpected-transfer"}]})
            source = next(row for row in self.lists[body["src_dir"]] if row["name"] == body["names"][0])
            self.lists[body["src_dir"]].remove(source)
            self.lists[body["dst_dir"]].append(source)
            if self.lose_move_response:
                self.lose_move_response = False
                raise httpx.ReadTimeout("synthetic lost response", request=request)
            return response({"message": "Move operations completed immediately"})
        if route == "/api/fs/put":
            assert request.headers["overwrite"] == "false" and request.headers["as-task"] == "false" and request.headers["x-generate-seed"] == "off"
            path = unquote(request.headers["file-path"])
            self.lists[dirname(path)].append(object_row(basename(path), size=len(request.content), identity="subtitle-1", content_hash=gcid(request.content)))
            if self.lose_upload_response:
                self.lose_upload_response = False
                raise httpx.ReadTimeout("synthetic lost response", request=request)
            return response(None)
        if route == "/api/fs/remove":
            body = json.loads(request.content)
            assert len(body["names"]) == 1 and body["follow_seed"] is False
            name = body["names"][0]
            self.lists[body["dir"]] = [row for row in self.lists[body["dir"]] if row["name"] != name]
            self.lists.pop(body["dir"].rstrip("/") + "/" + name, None)
            return response(None)
        raise AssertionError("unexpected synthetic cloud route: " + route)


@pytest.fixture
def settings(tmp_path):
    store = Store(tmp_path / "app.sqlite3")
    vault = Vault(tmp_path / "master.key")
    settings = Settings(store, vault, OpenList)
    settings.save({"openlist_url": "https://cloud.test/prefix", "token": "fixture-token", "roots": ROOTS})
    return settings


def cloud_factory(server):
    transport = httpx.MockTransport(server)
    return lambda config, **kwargs: OpenList(config, transport=transport, **kwargs)


def completed_task(settings, server, *, automatic=False):
    path = "/movies/Fixture - [720p].mp4"
    server.lists["/movies"].append(object_row(basename(path), size=123456, identity="video-1", content_hash="gcid:" + "a" * 40))
    factory = cloud_factory(server)
    with factory(settings.read()) as remote:
        inspection = remote.inspect()
        video = next(row for row in remote.list("/movies") if row["path"] == path)
    task = {"id": "task-1", "state": "completed", "work": normalize_work({"title": "Fixture", "category": "movie", "year": 2024}),
            "snapshot": {**settings.read(), "subtitle_auto_search": automatic}, "connection_snapshot": inspection,
            "connection_identity": inspection["fingerprint"], "files": [{"source": "/temp/original/Fixture.2024.720p.mp4",
                                                                         "target": path, "kind": "video", "fingerprint": video}]}
    settings.store.save("tasks", task["id"], task)
    return task, factory


def test_cloud_uses_account_relative_files_global_task_identity_and_known_states(settings):
    server = CloudHTTP()
    with cloud_factory(server)(settings.read()) as remote:
        snapshot = remote.inspect()
        assert snapshot["account"]["base_path"] == "/PikPak"
        path = "/temp/" + uuid4().hex
        remote.mkdir(path)
        task_id = remote.submit(path, MAGNET)
        assert remote.reconcile(path, MAGNET) == [task_id]
        assert remote.poll(task_id)["state"] == "running"  # 100% is not a completed state.
        server.tasks[task_id]["state"] = 2
        assert remote.poll(task_id)["state"] == "succeeded"
        server.tasks[task_id]["state"] = 4
        assert remote.poll(task_id)["state"] == "cancelled"
        server.tasks[task_id]["state"] = 7
        assert remote.poll(task_id)["state"] == "failed"
        assert remote.poll("missing")["state"] == "unknown"
        assert len(remote.browse("/")) == 4


def test_cloud_binding_survives_upload_fix_but_blocks_mount_change_and_overwrite(settings):
    server = CloudHTTP()
    factory = cloud_factory(server)
    with factory(settings.read()) as remote:
        snapshot = remote.inspect()
    server.version = "beta (Commit: ef02ff0)"
    with factory(settings.read(), expected_snapshot=snapshot) as remote:
        assert remote.inspect()["fingerprint"] == snapshot["fingerprint"]
        server.lists["/temp"].append(object_row("fixture.mkv", size=20, identity="source-1"))
        server.lists["/movies"].append(object_row("fixture.mkv", size=30, identity="existing-1"))
        with pytest.raises(OpenListError, match="同名"):
            remote.move("/temp/fixture.mkv", "/movies/fixture.mkv")
        assert not server.writes
        server.mount_modified = "2026-01-02T00:00:00Z"
        with pytest.raises(OpenListError) as error:
            remote.rename("/temp/fixture.mkv", "other.mkv")
        assert error.value.code == "cloud_connection_changed" and not server.writes


def test_cloud_async_transfer_keeps_source_and_reports_unknown(settings):
    server = CloudHTTP()
    server.lists["/temp"].append(object_row("fixture.mkv", size=20, identity="source-1"))
    server.async_move = True
    with cloud_factory(server)(settings.read()) as remote:
        with pytest.raises(OpenListError) as error:
            remote.move("/temp/fixture.mkv", "/movies/fixture.mkv")
    assert error.value.code == "cloud_async_move" and error.value.uncertain
    assert error.value.task_ids == ("unexpected-transfer",)
    assert server.lists["/temp"] and not server.lists["/movies"]


def test_catalog_counts_unknowns_real_zero_and_source_scoped_identity():
    rows, next_page = parse_catalog((FIXTURES / "search/nyaa_page_1.html").read_bytes(), "nyaa")
    assert rows[0]["seeders"] == 1200 and rows[0]["downloads"] == 9 and rows[0]["size_bytes"] == 1342177280
    assert rows[1]["seeders"] is None and rows[1]["downloads"] is None
    assert rows[2]["seeders"] == 0 and next_page == 2
    assert rows[3]["magnet_state"] == "unavailable"
    for name in ("sukebei_changed.html", "sukebei_generic_table.html", "sukebei_challenge.html"):
        with pytest.raises(AppError):
            parse_catalog((FIXTURES / "search" / name).read_bytes(), "sukebei")
    for name in ("sukebei_empty.html", "sukebei_empty_legacy.html"):
        assert parse_catalog((FIXTURES / "search" / name).read_bytes(), "sukebei") == ([], None)


def test_search_aggregates_same_hash_keeps_selected_metrics_and_recovers_candidates(settings):
    settings.save({"providers": ["sukebei", "nyaa"]})
    calls = []
    def handler(request):
        calls.append((request.url.host, request.url.path))
        name = "nyaa" if request.url.host == "nyaa.si" else "sukebei"
        return httpx.Response(200, content=(FIXTURES / f"search/{name}_page_1.html").read_bytes())
    service = SearchService(settings.store, settings, httpx.MockTransport(handler))
    result = service.search("Fixture", sort="seeders", limit=30)
    merged = next(item for item in result["items"] if item.get("infohash") == "1" * 40)
    assert merged["sources"] == ["nyaa", "sukebei"]
    assert merged["seeders"] == 1200 and merged["downloads"] == 9
    assert all("magnet" not in item and "encrypted_magnet" not in item for item in result["items"])
    assert all(item["seeders"] != 0 and item["magnet_state"] != "unavailable" for item in result["items"])
    service.close()
    restarted = SearchService(settings.store, settings, httpx.MockTransport(handler))
    resolved = restarted.resolve(merged["id"])
    assert resolved["infohash"] == "1" * 40 and resolved["magnet"].startswith("magnet:")
    assert len(calls) == 2
    restarted.close()


@pytest.mark.parametrize("initial_count", [0, 1005])
def test_search_partial_rows_preserve_prior_download_counts_and_real_refresh_updates_them(settings, initial_count):
    settings.save({"providers": ["sukebei"]})
    original = (FIXTURES / "search/sukebei_page_1.html").read_text()
    pages = [original.replace("<td>1,005</td>", f"<td>{initial_count}</td>"),
             original.replace("<td>1,005</td>", ""),
             original.replace("<td>1,005</td>", "<td>2,345</td>")]

    def handler(request):
        return httpx.Response(200, content=pages.pop(0))

    service = SearchService(settings.store, settings, httpx.MockTransport(handler))
    try:
        first = next(item for item in service.search("Fixture")["items"] if item["source_item_id"] == "101")
        assert first["downloads"] == initial_count
        service.next_request["sukebei"] = 0
        partial = next(item for item in service.search("Fixture")["items"] if item["source_item_id"] == "101")
        assert partial["id"] == first["id"] and partial["downloads"] == initial_count
        service.next_request["sukebei"] = 0
        refreshed = next(item for item in service.search("Fixture")["items"] if item["source_item_id"] == "101")
        assert refreshed["downloads"] == 2345
    finally:
        service.close()


def test_search_does_not_borrow_download_counts_from_another_source_for_same_hash(settings):
    settings.save({"providers": ["sukebei", "nyaa"]})

    def handler(request):
        provider = "nyaa" if request.url.host == "nyaa.si" else "sukebei"
        page = (FIXTURES / f"search/{provider}_page_1.html").read_text()
        if provider == "nyaa":
            page = page.replace("<td>9</td>", "<td>—</td>")
        return httpx.Response(200, content=page)

    service = SearchService(settings.store, settings, httpx.MockTransport(handler))
    try:
        chosen = next(item for item in service.search("Fixture", sort="seeders")["items"] if item["infohash"] == "1" * 40)
        assert chosen["provider_id"] == "nyaa" and chosen["downloads"] is None
        same_hash = [item for item in settings.store.all("candidates") if item.get("infohash") == "1" * 40]
        assert {item["provider_id"]: item["downloads"] for item in same_hash} == {"sukebei": 1005, "nyaa": None}
    finally:
        service.close()


def test_partial_search_failure_retains_healthy_results(settings):
    settings.save({"providers": ["sukebei", "nyaa"]})
    def handler(request):
        if request.url.host == "nyaa.si":
            return httpx.Response(403)
        return httpx.Response(200, content=(FIXTURES / "search/sukebei_page_1.html").read_bytes())
    service = SearchService(settings.store, settings, httpx.MockTransport(handler))
    result = service.search("Fixture")
    assert result["items"]
    assert {item["id"]: item["status"] for item in result["providers"]} == {"sukebei": "ok", "nyaa": "blocked"}
    service.close()


def test_public_http_does_not_leak_to_redirect_or_system_proxy(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://unreachable.invalid:1")
    visited = []
    def handler(request):
        visited.append(request.url.host)
        assert "authorization" not in request.headers
        return httpx.Response(302, headers={"location": "https://other.invalid/secret"})
    with PublicHTTP(("nyaa.si",), transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(AppError):
            http.get("https://nyaa.si/", redirects=True)
    assert visited == ["nyaa.si"]


def test_tvmaze_bangumi_keep_original_days_and_independent_episode_identity(settings, tmp_path):
    def handler(request):
        if request.url.host == "api.tvmaze.com":
            name = "tvmaze_episodes.json" if request.url.path.endswith("episodes") else "tvmaze_show.json"
            return httpx.Response(200, json=json.loads((FIXTURES / "releases" / name).read_text()))
        name = "bangumi_episodes.json" if request.url.path.endswith("episodes") else "bangumi_subject.json"
        data = json.loads((FIXTURES / "releases" / name).read_text())
        if isinstance(data, list):
            data = {"data": data, "total": len(data), "limit": 100, "offset": 0}
        return httpx.Response(200, json=data)
    releases = ReleaseService(settings, tmp_path / "catalog", httpx.MockTransport(handler))
    maze = releases.fetch({"provider": "tvmaze", "source_id": "12"})
    bangumi = releases.fetch({"provider": "bangumi", "source_id": "12"})
    assert maze["timezone"] == "America/New_York" and bangumi["timezone"] == "Asia/Tokyo"
    assert maze["releases"][0]["release_date"] == "2024-03-14"
    assert bangumi["releases"][0]["work"]["episode"] == 1  # `sort` is 25; `ep` is 1.
    assert maze["releases"][0]["work"]["metadata_id"] == "tvmaze:12"
    assert bangumi["releases"][0]["work"]["metadata_id"] == "bangumi:12"
    assert any(item["special"] and item["work"]["episode"] is None for item in bangumi["releases"])
    releases.close()


def test_metatube_exact_cast_merges_missing_fields_and_ignores_merchandise(settings, tmp_path):
    settings.save({"metatube_url": "http://metatube.test", "metatube_token": "fixture-meta"})
    visited = []
    def handler(request):
        visited.append(request.url.path)
        assert request.headers["authorization"] == "Bearer fixture-meta"
        if request.url.path.endswith("search"):
            assert request.url.params["q"] == "Fixture Actor" and request.url.params["provider"] == "FANZA"
            return httpx.Response(200, json={"data": [
                {"provider": "FANZA", "id": "film1", "number": "ABF-0306", "release_date": "2024-01-01", "actors": ["Fixture Actor"]},
                {"provider": "FANZA", "id": "film2", "title": "Different", "number": "ABF-307", "release_date": "2024-01-01", "actors": ["Other Actor"]},
                {"provider": "FANZA", "id": "fig_1", "title": "Merchandise", "actors": ["Fixture Actor"]},
            ]})
        return httpx.Response(200, json={"data": {"provider": "FANZA", "id": "film1", "title": "A title without the actor name", "actors": ["Fixture Actor"]}})
    service = ReleaseService(settings, tmp_path / "catalog", httpx.MockTransport(handler))
    feed = service.fetch({"provider": "metatube", "source_id": "Fixture Actor"})
    assert len(feed["releases"]) == 1
    assert feed["releases"][0]["work"]["code"] == "ABF-0306"
    assert feed["releases"][0]["release_date"] == "2024-01-01"
    assert visited == ["/v1/movies/search", "/v1/movies/FANZA/film1"]
    service.close()


@pytest.mark.parametrize("product_number,product_title,expected_code,expected_title", [
    ("TKWAAA-00711", "【FANZA限定】Fixture film 生写真2枚セット", "WAAA-00711", "Fixture film"),
    ("TKCAWB-073", "【数量限定】Fixture film 生写真３枚セット", "CAWB-073", "Fixture film"),
    ("TKIPZZ-994", "【数量限定】Fixture film 生写真セット", "IPZZ-994", "Fixture film"),
    ("TKWAAA-711", "【数量限定】A distinct limited film", "TKWAAA-711", "【数量限定】A distinct limited film"),
    ("TKUN-123", "An actual TK label", "TKUN-123", "An actual TK label"),
    ("TKUN-123", "A real TK film about 生写真セット", "TKUN-123", "A real TK film about 生写真セット"),
])
def test_metatube_distinguishes_photo_bundle_product_numbers_from_real_tk_labels(
        settings, tmp_path, product_number, product_title, expected_code, expected_title):
    settings.save({"metatube_url": "http://metatube.test"})
    product = {"provider": "FANZA", "id": "tkwaaa00711", "number": product_number, "title": product_title,
               "actors": ["Fixture Actor"], "release_date": "2026-12-02"}
    visited = []

    def handler(request):
        visited.append(request.url.path)
        return httpx.Response(200, json={"data": [product]})

    service = ReleaseService(settings, tmp_path / "catalog", httpx.MockTransport(handler))
    try:
        feed = service.fetch({"provider": "metatube", "source_id": "Fixture Actor"})
        release = feed["releases"][0]
        assert release["work"]["code"] == expected_code and release["work"]["title"] == expected_title
        assert release["work"]["metadata_id"] == "fanza:tkwaaa00711"
        assert release["source_identity"]["source_number"] == product_number
        assert release["source_identity"]["source_id"] == product["id"]
        assert visited == ["/v1/movies/search"]
    finally:
        service.close()


def test_metatube_prefers_regular_film_over_photo_package_and_retains_both_source_ids(settings, tmp_path):
    settings.save({"metatube_url": "http://metatube.test"})
    common = {"provider": "FANZA", "actors": ["Fixture Actor"]}
    bundle = {**common, "id": "tkwaaa00711", "number": "TKWAAA-711",
              "title": "【FANZA限定】Fixture film 生写真2枚セット", "release_date": "2026-12-02"}
    regular = {**common, "id": "waaa00711", "number": "WAAA-711", "title": "Fixture film", "release_date": "2026-11-27"}
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"data": [bundle, regular]}))
    service = ReleaseService(settings, tmp_path / "catalog", transport)
    try:
        feed = service.fetch({"provider": "metatube", "source_id": "Fixture Actor"})
        assert len(feed["releases"]) == 1
        release = feed["releases"][0]
        assert release["id"] == "waaa00711" and release["release_date"] == "2026-11-27"
        assert release["work"]["code"] == "WAAA-711" and release["work"]["title"] == "Fixture film"
        assert {item["source_id"] for item in release["source_identities"]} == {bundle["id"], regular["id"]}
    finally:
        service.close()


def test_metatube_video_detail_maker_number_takes_precedence_over_search_content_number(settings, tmp_path):
    settings.save({"metatube_url": "http://metatube.test"})
    product = {"provider": "FANZA", "id": "tkwaaa00711", "number": "TKWAAA-711",
               "title": "【FANZA限定】Fixture film 生写真2枚セット", "release_date": "2026-12-02"}
    detail = {**product, "number": "WAAA-711", "title": "Fixture film", "actors": ["Fixture Actor"]}

    def handler(request):
        return httpx.Response(200, json={"data": [product] if request.url.path.endswith("search") else detail})

    service = ReleaseService(settings, tmp_path / "catalog", httpx.MockTransport(handler))
    try:
        release = service.fetch({"provider": "metatube", "source_id": "Fixture Actor"})["releases"][0]
        assert release["work"]["code"] == "WAAA-711" and release["work"]["title"] == "Fixture film"
        assert release["source_identity"]["source_number"] == "TKWAAA-711"
        assert release["source_identity"]["bundled"]
    finally:
        service.close()


def test_metatube_detail_uses_valid_fields_when_search_metadata_is_unknown(settings, tmp_path):
    settings.save({"metatube_url": "http://metatube.test"})
    long_title = "A complete film title " * 35
    rows = [
        {"provider": "FANZA", "id": "film1", "title": "Incomplete\nsearch title", "actors": "unknown"},
        {"provider": "FANZA", "id": "film2", "title": "Incomplete\nsearch title", "actors": ["Fixture Actor"]},
        {"provider": "FANZA", "id": "film3", "title": long_title, "actors": ["Fixture Actor"],
         "number": "ABF-3", "release_date": "2024-01-03"},
    ]
    visited = []
    def handler(request):
        visited.append(request.url.path)
        if request.url.path.endswith("search"):
            return httpx.Response(200, json={"data": rows})
        identifier = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(200, json={"data": {"provider": "FANZA", "id": identifier,
            "title": "Complete title " + identifier, "actors": ["Fixture Actor"],
            "number": "ABF-" + identifier[-1], "release_date": "2024-01-01"}})
    service = ReleaseService(settings, tmp_path / "catalog", httpx.MockTransport(handler))
    feed = service.fetch({"provider": "metatube", "source_id": "Fixture Actor"})
    assert {row["work"]["code"] for row in feed["releases"]} == {"ABF-1", "ABF-2", "ABF-3"}
    assert all("\n" not in row["title"] and len(row["title"]) <= 180 for row in feed["releases"])
    assert not any(path.endswith("/film3") for path in visited)
    service.close()


@pytest.mark.parametrize("complete_failure", [False, True])
@pytest.mark.parametrize("error_html", [False, True])
def test_metatube_partial_detail_failure_keeps_results_and_total_failure_is_not_empty(settings, tmp_path, complete_failure, error_html):
    settings.save({"metatube_url": "http://metatube.test"})
    def handler(request):
        if request.url.path.endswith("search"):
            return httpx.Response(200, json={"data": [{"provider": "FANZA", "id": "film1"},
                                                       {"provider": "FANZA", "id": "film2"}]})
        if request.url.path.endswith("film1") or complete_failure:
            return (httpx.Response(502, content="<html>upstream unavailable</html>", headers={"content-type": "text/html"})
                    if error_html else httpx.Response(500, json={"error": {"code": 500, "message": "temporary"}}))
        return httpx.Response(200, json={"data": {"provider": "FANZA", "id": "film2", "title": "Complete title",
            "actors": ["Fixture Actor"], "number": "ABF-2", "release_date": "2024-01-01"}})
    service = ReleaseService(settings, tmp_path / "catalog", httpx.MockTransport(handler))
    if complete_failure:
        with pytest.raises(AppError) as failed:
            service.fetch({"provider": "metatube", "source_id": "Fixture Actor"})
        assert failed.value.code == "metatube_http" and failed.value.retryable
    else:
        feed = service.fetch({"provider": "metatube", "source_id": "Fixture Actor"})
        assert [row["work"]["code"] for row in feed["releases"]] == ["ABF-2"]
    service.close()


def test_metatube_continuation_checks_each_missing_detail_once_per_pass(settings, tmp_path):
    settings.save({"metatube_url": "http://metatube.test"})
    visited = []
    def handler(request):
        if request.url.path.endswith("search"):
            return httpx.Response(200, json={"data": [{"provider": "FANZA", "id": f"film{index}"} for index in range(1, 9)]})
        identifier = request.url.path.rsplit("/", 1)[-1]
        visited.append(identifier)
        return httpx.Response(200, json={"data": {"provider": "FANZA", "id": identifier, "title": "Complete title " + identifier,
            "actors": ["Fixture Actor"], "number": "ABF-" + identifier[-1], "release_date": "2024-01-01"}})
    service = ReleaseService(settings, tmp_path / "catalog", httpx.MockTransport(handler))
    subscription = {"provider": "metatube", "source_id": "Fixture Actor"}
    first = service.fetch(subscription)
    assert len(first["releases"]) == 6 and first["continuation"]
    second = service.fetch({**subscription, "continuation": first["continuation"]})
    assert len(second["releases"]) == 2 and second["continuation"] is None
    assert visited == [f"film{index}" for index in range(1, 9)]
    service.close()


def miniature_dump():
    return b"""DROP TABLE secret; -- Must never be executed
COPY public.unrelated (id) FROM stdin;
1
\\.
COPY public.derived_actress (name_romaji, id, name_kanji) FROM stdin;
Fixture Actor\t1\tFixture Actor
\\.
COPY public.derived_video (content_id, dvd_id, title_ja, title_en, release_date) FROM stdin;
v1\tABF-306\tFixture\\tFilm\t\t2024-01-02
v2\tABF-306\tFixture Film\t\t2024-01-01
\\.
COPY public.derived_video_actress (content_id, actress_id) FROM stdin;
v1\t1
v2\t1
\\.
"""


def test_r18_streams_copy_builds_compatible_index_and_keeps_old_on_failure(tmp_path):
    payload = gzip.compress(miniature_dump())
    latest = "https://r18dotdev.s3.eu-west-1.wasabisys.com/dumps/r18dotdev_dump_2026-12-01.sql.gz"
    def handler(request):
        if request.url.host == "r18.dev":
            return httpx.Response(302, headers={"location": latest})
        return httpx.Response(200, content=payload)
    catalog = R18Catalog(tmp_path, transport=httpx.MockTransport(handler))
    assert catalog.sync() == "2026-12-01"
    catalog.next_check = float("inf")
    found = catalog.lookup("Fixture Actor")
    assert found["actor_id"] == 1 and len(found["rows"]) == 1 and found["rows"][0][2] == "2024-01-01"
    before = catalog.path.read_bytes()
    def broken(request):
        if request.url.host == "r18.dev":
            return httpx.Response(302, headers={"location": latest.replace("12-01", "12-08")})
        return httpx.Response(200, content=b"not gzip")
    catalog.transport = httpx.MockTransport(broken)
    with pytest.raises(gzip.BadGzipFile):
        catalog.sync()
    assert catalog.path.read_bytes() == before
    catalog.close()
    restarted = R18Catalog(tmp_path)
    assert restarted.status()["snapshot_date"] == "2026-12-01"
    restarted.next_check = float("inf")
    assert restarted.lookup("1")["actor"] == "Fixture Actor"
    restarted.close()


def test_r18_code_aliases_use_earliest_release_before_applying_baseline(settings, tmp_path):
    service = ReleaseService(settings, tmp_path / "catalog")
    service.catalog.lookup = lambda _: {"actor_id": 1, "actor": "Fixture Actor", "syncing": False,
                                        "rows": [("ABF-306", "Later variant", "2024-01-03"),
                                                 ("ABF-00306", "Original release", "2024-01-01")]}
    feed = service.fetch({"provider": "r18dev", "source_id": "Fixture Actor", "start_date": "2024-01-01"})
    assert len(feed["releases"]) == 1 and feed["releases"][0]["release_date"] == "2024-01-01"
    assert service.fetch({"provider": "r18dev", "source_id": "Fixture Actor", "start_date": "2024-01-02"})["releases"] == []
    service.close()


def test_r18_background_records_ordinary_proxy_error_and_retries(tmp_path):
    import time
    def unavailable_proxy():
        raise AppError("PROXY_CORE_UNAVAILABLE", "代理核心未启动，请重新测试连接。", 502)
    catalog = R18Catalog(tmp_path, proxy=unavailable_proxy)
    previous_check = time.monotonic()
    catalog._background()
    assert catalog.thread is None and catalog.error == "代理核心未启动，请重新测试连接。"
    assert previous_check + 599 <= catalog.next_check <= time.monotonic() + 601
    assert not list(tmp_path.glob("r18dev-building-*.sqlite3"))
    catalog.close()


def test_subtitle_text_encoding_and_rating_selection():
    chinese = "1\r\n00:00:01,000 --> 00:00:02,000\r\n字幕\r\n".encode("gb18030")
    assert "字幕" in normalize_subtitle(chinese, ".srt", "zh-CN").decode()
    with pytest.raises(AppError):
        normalize_subtitle(b"<html>blocked</html>", ".srt", "zh-CN")
    options = [{"id": "a", "automatic_match": True, "language": "zh-CN", "extension": ".srt", "ratings": ["dislike"], "downloads": 100},
               {"id": "b", "automatic_match": True, "language": "zh-CN", "extension": ".srt", "ratings": ["like"], "downloads": 1}]
    assert automatic_choice(options, "zh-CN")["id"] == "b"
    assert automatic_choice(options[:1], "zh-CN")["id"] == "a"


def test_subtitlecat_preserves_title_note_counts_and_matches_language():
    title = "ABF-306 720p"
    listing = f'''<table class="sub-table"><h2 class="sec-title">2 subtitles found</h2>
    <tr><td><a href="/subs/1/low.html">{title}</a> (translated from Japanese)</td><td class="sub-table__stars"></td><td class="sub-table__metric"><span class="sub-table__metric-label"><img src="arrow.png"/> Downloads</span><span class="sub-table__metric-value">6<span class="sub-table__metric-unit">downloads</span></span></td></tr>
    <tr><td><a href="/subs/2/fixture.html">{title}</a> (translated from Japanese)</td><td class="sub-table__stars">👍</td><td class="sub-table__metric"><span class="sub-table__metric-label">Downloads</span><span class="sub-table__metric-value">1,005 <span class="sub-table__metric-unit">downloads</span></span></td></tr></table>'''
    def handler(request):
        if request.url.path == "/index.php":
            content = listing
        elif request.url.path.endswith(".html"):
            content = f'''<h2 class="sec-title">All language subtitles for {title}</h2><a id="download_zh-CN" href="{request.url.path.removesuffix('.html')}-zh-CN.srt">download</a>'''
        else:
            content = SRT
        return httpx.Response(200, content=content, headers={"content-type": "text/html" if isinstance(content, str) else "text/plain"})
    source = SubtitleCat(httpx.MockTransport(handler))
    options = source.search(work={"category": "av", "title": "Fixture", "code": "ABF-306"}, source_path="ABF-306.720p.mp4",
                            video_path="/av/ABF-306 - [720p].mp4", language="zh-CN")
    assert options[0]["title"] == title and options[0]["source_note"] == "(translated from Japanese)"
    assert options[0]["downloads"] == 1005 and options[0]["ratings"] == ["like"] and options[0]["automatic_match"]
    assert options[1]["downloads"] == 6 and options[1]["ratings"] == [] and options[1]["automatic_match"]
    assert automatic_choice([{**item, "ratings": []} for item in reversed(options)], "zh-CN")["id"] == options[0]["id"]
    assert source.download(options[0], language="zh-CN") == SRT


@pytest.mark.parametrize("title,found,automatic", [
    ("Fixture S01E01 and 02", False, False),
    ("Fixture S01E01-02", False, False),
    ("Fixture - 01", True, True),
    ("[Group] Fixture E01", True, True),
    ("Fixture (2005) S01E01", True, False),
    ("Fixture (2024) S01E01", True, True),
])
def test_subtitlecat_preserves_single_episode_matching_and_never_auto_selects_known_remake(title, found, automatic):
    listing = f'<table class="sub-table"><h2 class="sec-title">1 subtitles found</h2><tr><td><a href="/subs/1/fixture.html">{title}</a></td></tr></table>'
    detail = f'<h2 class="sec-title">All language subtitles for {title}</h2><a id="download_en" href="/subs/1/fixture-en.srt">download</a>'
    def handler(request):
        return httpx.Response(200, content=listing if request.url.path == "/index.php" else detail,
                              headers={"content-type": "text/html"})
    source = SubtitleCat(httpx.MockTransport(handler))
    options = source.search(work={"category": "tv", "title": "Fixture", "year": 2024, "season": 1, "episode": 1},
        source_path="/temp/Fixture (2024) S01E01.mkv", video_path="/tv/Fixture (2024) S01E01.mkv", language="en")
    assert bool(options) is found
    if options:
        assert options[0]["automatic_match"] is automatic


def test_tmdb_metadata_is_optional_and_never_fills_an_invalid_year():
    visited = []
    def missing(request):
        visited.append(request.url.path)
        raise httpx.ConnectError("synthetic offline source", request=request)
    transport = httpx.MockTransport(missing)
    assert tmdb_match("Fixture", "movie", None, transport=transport) == {}
    assert tmdb_match("Fixture", "av", "fixture-key", transport=transport) == {}
    assert not visited
    assert tmdb_match("Fixture", "movie", "fixture-key", transport=transport) == {}
    assert visited == ["/3/search/movie"]
    def ambiguous(request):
        return httpx.Response(200, json={"results": [{"id": 1, "title": "Fixture"}, {"id": 2, "title": "Fixture"}], "total_pages": 1})
    assert tmdb_match("Fixture", "movie", "fixture-key", transport=httpx.MockTransport(ambiguous)) == {}
    def invalid_year(request):
        return httpx.Response(200, json={"results": [{"id": 1, "title": "Fixture", "release_date": "0000-00-00"}], "total_pages": 1})
    assert tmdb_match("Fixture", "movie", "fixture-key", transport=httpx.MockTransport(invalid_year)) == {"metadata_id": "tmdb:1", "year": None}


def test_real_adapter_clients_proxy_public_sources_and_keep_local_services_direct(settings, tmp_path, monkeypatch):
    proxy = "socks5h://network.test:1080"
    settings.save({"proxy": proxy, "providers": ["sukebei", "nyaa"], "metatube_url": "http://metatube.test/prefix",
                   "metatube_token": "fixture-meta"})
    server, records = CloudHTTP(), []
    dump_url = "https://r18dotdev.s3.eu-west-1.wasabisys.com/dumps/r18dotdev_dump_2026-12-01.sql.gz"
    def handler(request):
        host, path = request.url.host, request.url.path
        if host == "cloud.test":
            return server(request)
        if host == "metatube.test":
            assert request.headers["authorization"] == "Bearer fixture-meta" and path.startswith("/prefix/v1/")
            return httpx.Response(200, json={"data": []})
        assert "authorization" not in request.headers
        if host in {"nyaa.si", "sukebei.nyaa.si"}:
            source = "nyaa" if host == "nyaa.si" else "sukebei"
            return httpx.Response(200, content=(FIXTURES / f"search/{source}_page_1.html").read_bytes())
        if host == "www.subtitlecat.com":
            if path.endswith(".srt"):
                return httpx.Response(200, content=SRT)
            content = ('<table class="sub-table"><h2 class="sec-title">1 subtitles found</h2><tr><td><a href="/subs/1/fixture.html">ABF-306</a></td></tr></table>'
                       if path == "/index.php" else '<h2 class="sec-title">All language subtitles for ABF-306</h2><a id="download_zh-CN" href="/subs/1/fixture-zh-CN.srt">download</a>')
            return httpx.Response(200, content=content, headers={"content-type": "text/html"})
        if host == "api.themoviedb.org":
            return httpx.Response(200, json={"results": [{"id": 1, "title": "Fixture", "release_date": "2024-01-01"}], "total_pages": 1})
        if host in {"api.tvmaze.com", "api.bgm.tv"}:
            source = "tvmaze" if host == "api.tvmaze.com" else "bangumi"
            name = f"{source}_episodes.json" if path.endswith("episodes") else "tvmaze_show.json" if source == "tvmaze" else "bangumi_subject.json"
            data = json.loads((FIXTURES / "releases" / name).read_text())
            if source == "bangumi" and isinstance(data, list):
                data = {"data": data, "total": len(data), "limit": 100, "offset": 0}
            return httpx.Response(200, json=data)
        if host == "r18.dev":
            return httpx.Response(302, headers={"location": dump_url})
        assert host == "r18dotdev.s3.eu-west-1.wasabisys.com"
        return httpx.Response(200, content=gzip.compress(miniature_dump()))

    real_client = httpx.Client
    def recording_client(*args, **kwargs):
        configured_proxy = kwargs.pop("proxy", None)
        def record(request):
            records.append((request.url.host, configured_proxy, kwargs["trust_env"], kwargs["follow_redirects"]))
            return handler(request)
        # Observe production constructor arguments, then replace only the network.
        kwargs["transport"] = httpx.MockTransport(record)
        return real_client(*args, **kwargs)
    monkeypatch.setenv("HTTP_PROXY", "http://unreachable.invalid:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://unreachable.invalid:1")
    monkeypatch.setattr(httpx, "Client", recording_client)
    config = settings.read()
    with OpenList(config) as remote:
        assert remote.inspect()["account"]["id"] == 17
    search = SearchService(settings.store, settings)
    assert search.search("Fixture")["items"]
    search.close()
    subtitlecat = SubtitleCat()
    candidate = subtitlecat.search(work={"category": "av", "code": "ABF-306"}, source_path="ABF-306.mp4",
        video_path="/av/ABF-306.mp4", language="zh-CN", proxy=proxy)[0]
    assert subtitlecat.download(candidate, language="zh-CN", proxy=proxy) == SRT
    assert tmdb_match("Fixture", "movie", "fixture-key", proxy) == {"metadata_id": "tmdb:1", "year": 2024}
    releases = ReleaseService(settings, tmp_path / "catalog")
    assert releases.fetch({"provider": "tvmaze", "source_id": "12"})["releases"]
    assert releases.fetch({"provider": "bangumi", "source_id": "12"})["releases"]
    assert releases.fetch({"provider": "metatube", "source_id": "Fixture Actor"})["releases"] == []
    assert releases.catalog.sync() == "2026-12-01"
    releases.close()
    expected_hosts = {"cloud.test", "metatube.test", "nyaa.si", "sukebei.nyaa.si", "www.subtitlecat.com",
                      "api.themoviedb.org", "api.tvmaze.com", "api.bgm.tv", "r18.dev", "r18dotdev.s3.eu-west-1.wasabisys.com"}
    assert {host for host, *_ in records} == expected_hosts and not server.writes
    for host, actual_proxy, trust_env, follow_redirects in records:
        assert actual_proxy == (None if host in {"cloud.test", "metatube.test"} else proxy)
        assert not trust_env and not follow_redirects


def test_metatube_and_openlist_work_without_resolving_or_starting_proxy(settings, tmp_path, monkeypatch):
    settings.save({"metatube_url": "http://metatube.test", "metatube_token": "fixture-meta"})
    settings.store.save("secrets", "proxy", {"ciphertext": settings.vault.encrypt("ftp://broken.test:1080")})

    class UnavailableProxy:
        def connection(self):
            raise AssertionError("local service reads must not wait for or start a proxy core")

    settings.proxy_manager = UnavailableProxy()
    monkeypatch.setenv("HTTP_PROXY", "http://unreachable.invalid:1")
    monkeypatch.setenv("ALL_PROXY", "socks5://unreachable.invalid:1")
    requests = []

    def handler(request):
        requests.append(request.url.host)
        assert request.headers["authorization"] == "Bearer fixture-meta"
        return httpx.Response(200, json={"data": []})

    service = ReleaseService(settings, tmp_path / "catalog", httpx.MockTransport(handler))
    assert service.fetch({"provider": "metatube", "source_id": "Fixture Actor"})["releases"] == []
    assert requests == ["metatube.test"]
    server = CloudHTTP()
    with cloud_factory(server)(settings.read(network=False)) as remote:
        assert remote.inspect()["account"]["id"] == 17
    assert not server.writes
    service.close()


def test_metatube_stays_available_when_configured_proxy_is_unavailable(settings, tmp_path, monkeypatch):
    proxy = "http://network.test:18080"
    settings.save({"metatube_url": "http://metatube.test", "proxy": proxy, "metatube_token": "fixture-meta"})
    real_client, configured_clients = httpx.Client, []
    def recording_client(*args, **kwargs):
        actual_proxy = kwargs.pop("proxy", None)
        configured_clients.append(actual_proxy)
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
        def handler(request):
            assert request.headers["authorization"] == "Bearer fixture-meta"
            if actual_proxy:
                raise httpx.ProxyError("synthetic proxy unavailable")
            return httpx.Response(200, json={"data": []})
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)
    monkeypatch.setattr(httpx, "Client", recording_client)
    service = ReleaseService(settings, tmp_path / "catalog")
    assert service.fetch({"provider": "metatube", "source_id": "Fixture Actor"})["releases"] == []
    assert configured_clients == [None]
    service.close()


def test_existing_metatube_service_stays_direct_when_proxy_changes(settings, tmp_path, monkeypatch):
    settings.save({"metatube_url": "http://metatube.test", "metatube_token": "fixture-meta"})
    real_client, configured_clients = httpx.Client, []
    def recording_client(*args, **kwargs):
        configured_clients.append(kwargs.pop("proxy", None))
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
        def handler(request):
            assert request.headers["authorization"] == "Bearer fixture-meta"
            return httpx.Response(200, json={"data": []})
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)
    monkeypatch.setattr(httpx, "Client", recording_client)
    monkeypatch.setenv("HTTP_PROXY", "http://environment.test:1080")
    service = ReleaseService(settings, tmp_path / "catalog")
    subscription = {"provider": "metatube", "source_id": "Fixture Actor"}
    assert service.fetch(subscription)["releases"] == []
    first, second = "http://network.test:18080", "socks5h://network.test:1080"
    settings.save({"proxy": first})
    assert service.fetch(subscription)["releases"] == []
    settings.save({"proxy": second})
    assert service.fetch(subscription)["releases"] == []
    assert configured_clients == [None, None, None]
    service.close()


def test_metatube_direct_connection_failure_reports_service_not_proxy(settings, tmp_path, monkeypatch):
    settings.save({"metatube_url": "http://metatube.test", "proxy": "http://network.test:18080"})
    real_client, configured_clients = httpx.Client, []

    def recording_client(*args, **kwargs):
        configured_clients.append(kwargs.pop("proxy", None))

        def unavailable(request):
            raise httpx.ConnectError("private service connection diagnostic", request=request)

        kwargs["transport"] = httpx.MockTransport(unavailable)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", recording_client)
    service = ReleaseService(settings, tmp_path / "catalog")
    with pytest.raises(AppError) as failed:
        service.fetch({"provider": "metatube", "source_id": "Fixture Actor"})
    assert failed.value.code == "metatube_network" and failed.value.retryable
    assert "代理" not in failed.value.message and "private" not in failed.value.message
    assert configured_clients == [None]
    service.close()


def test_local_subtitle_upload_does_not_require_external_search_and_keeps_version_name(settings):
    server = CloudHTTP()
    task, factory = completed_task(settings, server)
    class NoExternal:
        def search(self, **kwargs):
            raise AssertionError("local upload must not search")
    service = SubtitleService(settings.store, settings, factory, NoExternal())
    result = service.search(task["id"], {"local_only": True})
    job = result["items"][0]
    saved = service.apply(task["id"], job["id"], {"local_file": {"name": "fixture.srt", "content_b64": base64_srt()}})
    assert saved["state"] == "saved" and saved["target"] == "/movies/Fixture - [720p].zh-CN.srt"
    assert server.writes == ["/api/fs/mkdir", "/api/fs/put", "/api/fs/move"]
    updated_task = settings.store.get("tasks", task["id"])
    assert updated_task["state"] == "completed"
    attached = next(file for file in updated_task["files"] if file["kind"] == "subtitle")
    assert attached["target"] == saved["target"] and attached["video_source"] == updated_task["files"][0]["source"]
    assert attached["fingerprint"]["content_hash"] == gcid(SRT)
    service.apply(task["id"], job["id"], {"local_file": {"name": "fixture.srt", "content_b64": base64_srt()}})
    assert len(server.writes) == 3


def base64_srt():
    import base64
    return base64.b64encode(SRT).decode()


def test_unknown_subtitle_upload_recovers_after_restart_without_retransmission(settings):
    server = CloudHTTP()
    task, factory = completed_task(settings, server)
    service = SubtitleService(settings.store, settings, factory)
    job = service.search(task["id"], {"local_only": True})["items"][0]
    server.lose_upload_response = True
    with pytest.raises(AppError):
        service.apply(task["id"], job["id"], {"local_file": {"name": "fixture.srt", "content_b64": base64_srt()}})
    assert settings.store.get("subtitle_jobs", job["id"])["state"] == "upload_unknown"
    restarted = SubtitleService(settings.store, settings, factory)
    assert restarted.check(task["id"], job["id"])["state"] == "staged"
    assert restarted.apply(task["id"], job["id"], {})["state"] == "saved"
    assert server.writes.count("/api/fs/put") == 1


def test_unknown_subtitle_publish_confirms_effect_without_repeating_move(settings):
    server = CloudHTTP()
    task, factory = completed_task(settings, server)
    service = SubtitleService(settings.store, settings, factory)
    job = service.search(task["id"], {"local_only": True})["items"][0]
    server.lose_move_response = True
    with pytest.raises(AppError):
        service.apply(task["id"], job["id"], {"local_file": {"name": "fixture.srt", "content_b64": base64_srt()}})
    assert service.check(task["id"], job["id"])["state"] == "saved"
    assert server.writes.count("/api/fs/move") == 1


def test_automatic_subtitle_waits_for_explicit_identity_then_uses_order_snapshot(settings):
    server = CloudHTTP()
    task, factory = completed_task(settings, server, automatic=True)
    class Source:
        def search(self, **kwargs):
            assert kwargs["language"] == "zh-CN"
            return [{"id": "good", "automatic_match": True, "language": "zh-CN", "extension": ".srt", "ratings": ["like"], "downloads": 1}]
        def download(self, candidate, **kwargs):
            return SRT
    settings.save({"subtitle_language": "en"})
    service = SubtitleService(settings.store, settings, factory, Source())
    service.tick()
    assert service.list(task["id"], "zh-CN")["items"][0]["state"] == "saved"
    assert settings.store.get("tasks", task["id"])["state"] == "completed"


def test_opening_subtitles_does_not_cancel_order_auto_search_and_manual_search_takes_control(settings):
    class Source:
        def __init__(self):
            self.downloads = 0
        def search(self, **kwargs):
            return [{"id": "good", "automatic_match": True, "language": "zh-CN", "extension": ".srt", "ratings": ["like"]}]
        def download(self, candidate, **kwargs):
            self.downloads += 1
            return SRT
    server = CloudHTTP()
    task, factory = completed_task(settings, server, automatic=True)
    source = Source()
    service = SubtitleService(settings.store, settings, factory, source)
    opened = service.list(task["id"])["items"][0]
    service.tick()
    assert service.list(task["id"])["items"][0]["state"] == "saved" and source.downloads == 1

    # A user explicitly asking for candidates chooses when to publish them.
    saved = settings.store.get("subtitle_jobs", opened["id"])
    saved.update(state="queued", automatic=True, stage_dir=None, stage_path=None)
    settings.store.save("subtitle_jobs", saved["id"], saved)
    server.lists["/movies"] = [row for row in server.lists["/movies"] if not row["name"].endswith(".srt")]
    searched = service.search(task["id"])["items"][0]
    assert searched["state"] == "ready" and not searched["automatic"]
    writes = list(server.writes)
    service.tick()
    assert server.writes == writes and source.downloads == 1


def test_metatube_detail_error_with_continuation_raises(settings, tmp_path, monkeypatch):
    settings.save({"metatube_url": "http://metatube.test"})
    def handler(request):
        if request.url.path == "/v1/actors/search":
            return httpx.Response(200, json={"data": [{"id": "1", "provider": "javdb", "name": "Fixture Actor"}]})
        if request.url.path == "/v1/movies/search":
            return httpx.Response(200, json={"data": [
                {"id": "10", "provider": "dmm", "number": "ABF-306", "title": "ABF-306"},
                {"id": "11", "provider": "dmm", "number": "ABF-307", "title": "ABF-307"},
            ]})
        return httpx.Response(502)
    real_client = httpx.Client

    def make_client(*args, **kwargs):
        kwargs.pop("proxy", None)
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", make_client)
    service = ReleaseService(settings, tmp_path / "catalog")
    try:
        with pytest.raises(AppError):
            service.fetch({"provider": "metatube", "source_id": "Fixture Actor", "continuation": {"batch_size": 1}})
    finally:
        service.close()


def test_search_empty_page_omits_cursor_and_timeout_reports_provider_timeout(settings):
    settings.save({"providers": ["sukebei"]})
    def empty_handler(request):
        return httpx.Response(200, content=b'<html><body><div class="container"><h3>No results found</h3><form><input name="q"></form></div></body></html>')
    service = SearchService(settings.store, settings, httpx.MockTransport(empty_handler))
    try:
        res = service.search("nothing-here")
        assert res["items"] == [] and res["next_cursor"] is None
    finally:
        service.close()

    class TimedFuture:
        def result(self, timeout=None):
            raise TimeoutError("timed out")
    timeout_service = SearchService(settings.store, settings, httpx.MockTransport(empty_handler))
    try:
        timeout_service.executor.submit = lambda *a, **kw: TimedFuture()
        res = timeout_service.search("slow")
        assert res["providers"] == [{"id": "sukebei", "name": "Sukebei", "status": "timeout", "message": "来源请求超时，请稍后再试。", "retry_after": 15}]
        assert res["next_cursor"] is None
    finally:
        timeout_service.close()


def test_r18_multiple_names_tolerate_missing_translation_and_expand_aliases(settings, tmp_path):
    service = ReleaseService(settings, tmp_path / "catalog")
    catalogs = {
        "彩月七緒": {"actor_id": 1089946, "actor": "彩月七緒", "syncing": False,
                 "rows": [("START-001", "First release", "2026-12-01")]},
        "旧艺名": {"actor_id": 1099999, "actor": "旧艺名", "syncing": False,
                "rows": [("START-001", "Duplicate code", "2026-12-02"), ("OLD-002", "Earlier film", "2026-11-15")]},
    }

    def lookup(identity):
        if identity in catalogs:
            return catalogs[identity]
        raise IntegrationError("r18_actor_missing", "片库里未找到这个演员，请检查姓名或 R18.dev 演员 ID。")

    service.catalog.lookup = lookup
    try:
        feed = service.fetch({"provider": "r18dev", "source_id": "彩月七绪, 彩月七緒", "source_ids": ["彩月七绪", "彩月七緒"]})
        assert feed["title"] == "彩月七緒"
        assert [row["work"]["code"] for row in feed["releases"]] == ["START-001"]

        merged = service.fetch({"provider": "r18dev", "source_ids": ["彩月七緒", "旧艺名"]})
        assert merged["title"] == "彩月七緒 / 旧艺名"
        assert [row["work"]["code"] for row in merged["releases"]] == ["START-001", "OLD-002"]

        settings.save({"actor_aliases": {"彩月七绪": "彩月七緒"}})
        via_alias = service.fetch({"provider": "r18dev", "source_id": "彩月七绪"})
        assert via_alias["title"] == "彩月七緒"
        assert [row["work"]["code"] for row in via_alias["releases"]] == ["START-001"]

        with pytest.raises(IntegrationError) as missing:
            service.fetch({"provider": "r18dev", "source_ids": ["不存在", "也没有"]})
        assert missing.value.code == "r18_actor_missing"
    finally:
        service.close()


def test_metatube_multiple_actor_names_merge_across_languages(settings, tmp_path):
    settings.save({"metatube_url": "http://metatube.test", "actor_aliases": {"彩月七绪": "彩月七緒"}})
    queries = []

    def handler(request):
        q = request.url.params.get("q")
        queries.append(q)
        if q == "彩月七緒":
            return httpx.Response(200, json={"data": [{
                "provider": "FANZA", "id": "start00001", "number": "START-001",
                "title": "Sample Film", "actors": ["彩月七緒"], "release_date": "2026-12-01",
            }]})
        return httpx.Response(200, json={"data": []})

    service = ReleaseService(settings, tmp_path / "catalog", httpx.MockTransport(handler))
    try:
        feed = service.fetch({"provider": "metatube", "source_ids": ["彩月七绪", "彩月七緒"]})
        assert queries == ["彩月七绪", "彩月七緒"]
        assert feed["title"] == "彩月七緒"
        assert [row["work"]["code"] for row in feed["releases"]] == ["START-001"]

        queries.clear()
        aliased = service.fetch({"provider": "metatube", "source_id": "彩月七绪"})
        assert queries == ["彩月七绪", "彩月七緒"]
        assert aliased["releases"][0]["work"]["actor"] == "彩月七緒"
    finally:
        service.close()


def test_bangumi_and_tvmaze_multiple_ids_merge_and_emit_title_aliases(settings, tmp_path):
    def handler(request):
        path = request.url.path
        if request.url.host == "api.bgm.tv":
            if path == "/v0/subjects/101":
                return httpx.Response(200, json={"id": 101, "type": 2, "platform": "TV",
                                                 "name": "Sousou no Frieren", "name_cn": "葬送的芙莉莲", "date": "2023-09-29"})
            if path == "/v0/subjects/102":
                return httpx.Response(200, json={"id": 102, "type": 2, "platform": "TV",
                                                 "name": "Sousou no Frieren 2", "name_cn": "", "date": "2026-01-01"})
            if path == "/v0/episodes":
                sid = int(request.url.params["subject_id"])
                ep_id = sid * 10 + 1
                return httpx.Response(200, json={"offset": 0, "limit": 100, "total": 1, "data": [
                    {"id": ep_id, "subject_id": sid, "type": 0, "ep": 1, "name": "Ep1", "airdate": "2026-01-01"},
                ]})
        if request.url.host == "api.tvmaze.com":
            if path == "/shows/10":
                return httpx.Response(200, json={"id": 10, "name": "Show A", "premiered": "2024-01-01"})
            if path == "/shows/20":
                return httpx.Response(404)
            if path == "/shows/10/episodes":
                return httpx.Response(200, json=[{"id": 1001, "type": "regular", "season": 1, "number": 1, "name": "Pilot", "airdate": "2024-01-01"}])
        return httpx.Response(404)

    service = ReleaseService(settings, tmp_path / "catalog", httpx.MockTransport(handler))
    try:
        bgm = service.fetch({"provider": "bangumi", "source_ids": ["101", "102"]})
        assert bgm["title"] == "葬送的芙莉莲 / Sousou no Frieren 2"
        assert len(bgm["releases"]) == 2
        assert bgm["releases"][0]["title_aliases"] == ["Sousou no Frieren"]
        assert bgm["releases"][1]["title_aliases"] == []

        with pytest.raises(IntegrationError):
            service.fetch({"provider": "tvmaze", "source_ids": ["10", "20"]})
    finally:
        service.close()


def test_metatube_multi_provider_merges_avbase_mgs_and_tolerates_partial_region_block(settings, tmp_path):
    settings.save({"metatube_url": "http://metatube.test"})
    visited = []

    def handler(request):
        visited.append((request.url.path, request.url.params.get("provider")))
        if request.url.path == "/v1/movies/search":
            sub = request.url.params.get("provider")
            if sub == "FANZA":
                return httpx.Response(500, json={"error": {"message": "not-available-in-your-region"}})
            if sub == "AVBASE":
                return httpx.Response(200, json={"data": [
                    {"provider": "AVBASE", "id": "prestige:ABP-123", "number": "ABP-123", "title": "Pre-start Old",
                     "release_date": "2025-12-01"},
                    {"provider": "AVBASE", "id": "tameike:MEYD-900", "number": "MEYD-900", "title": "AVBASE New Film",
                     "actors": ["Fixture Actor"], "release_date": "2026-12-02"},
                ]})
            if sub == "MGS":
                return httpx.Response(200, json={"data": [
                    {"provider": "MGS", "id": "300MIUM-101", "number": "300MIUM-101", "title": "MGS Film"},
                    {"provider": "MGS", "id": "SIRO-999", "number": "SIRO-999", "title": "Other Actor",
                     "release_date": "2026-12-02"},
                ]})
        if request.url.path == "/v1/movies/MGS/300MIUM-101":
            return httpx.Response(200, json={"data": {
                "provider": "MGS", "id": "300MIUM-101", "number": "300MIUM-101", "title": "MGS Film Full",
                "actors": ["Fixture Actor"], "release_date": "2026-12-03",
            }})
        if request.url.path == "/v1/movies/MGS/SIRO-999":
            return httpx.Response(200, json={"data": {
                "provider": "MGS", "id": "SIRO-999", "number": "SIRO-999", "title": "Other Actor",
                "actors": ["Someone Else"], "release_date": "2026-12-02",
            }})
        return httpx.Response(404)

    service = ReleaseService(settings, tmp_path / "catalog", httpx.MockTransport(handler))
    try:
        feed = service.fetch({
            "provider": "metatube",
            "source_id": "Fixture Actor",
            "start_date": "2026-12-01",
            "metatube_providers": ["FANZA", "AVBASE", "MGS"],
        })
        codes = {row["work"]["code"]: row for row in feed["releases"]}
        assert set(codes) == {"MEYD-900", "300MIUM-101"}
        assert codes["MEYD-900"]["work"]["metadata_id"] == "avbase:tameike:MEYD-900"
        assert codes["300MIUM-101"]["work"]["metadata_id"] == "mgs:300MIUM-101"
        assert "FANZA" in (feed["message"] or "")
        # Pre-start-date row lacking actors never triggered a detail request, and SIRO-999 (wrong cast) was filtered.
        assert ("/v1/movies/AVBASE/prestige:ABP-123", None) not in visited
    finally:
        service.close()


def test_metatube_parses_iso_timezone_dates_without_detail_fetches_and_keeps_results_on_detail_timeout(settings, tmp_path):
    settings.save({"metatube_url": "http://metatube.test"})
    visited = []

    def handler(request):
        visited.append(request.url.path)
        if request.url.path == "/v1/movies/search":
            return httpx.Response(200, json={"data": [
                {"provider": "AVBASE", "id": "s1:START-672", "number": "START-672", "title": "Direct With Offset Date",
                 "actors": ["Fixture Actor"], "release_date": "2026-11-24T09:00:00+09:00"},
                {"provider": "AVBASE", "id": "s1:START-673", "number": "START-673", "title": "Needs Detail",
                 "release_date": "2026-11-25T09:00:00+09:00"},
            ]})
        if request.url.path == "/v1/movies/AVBASE/s1:START-673":
            raise httpx.ReadTimeout("slow detail")
        return httpx.Response(404)

    service = ReleaseService(settings, tmp_path / "catalog", httpx.MockTransport(handler))
    try:
        feed = service.fetch({
            "provider": "metatube",
            "source_id": "Fixture Actor",
            "metatube_providers": ["AVBASE"],
        })
        assert visited == ["/v1/movies/search", "/v1/movies/AVBASE/s1:START-673"]
        assert [row["work"]["code"] for row in feed["releases"]] == ["START-672"]
        assert feed["releases"][0]["release_date"] == "2026-11-24"
        assert feed["continuation"] and feed["continuation"].endswith(":0")
        assert "部分条目详情拉取超时" in (feed["message"] or "")
    finally:
        service.close()


def test_bt4g_rss_parsing_category_filtering_and_multi_source_ranking(settings):
    rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>BT4G - Search RSS for SNOS-365</title>
<item>
  <title>SNOS-365 [1080p]</title>
  <link>magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa&amp;dn=SNOS-365</link>
  <guid isPermaLink="true">https://bt4gprx.com/magnet/Bt4gSlugMovie1</guid>
  <pubDate>Tue,24 Nov 2026 00:57:25 -0000</pubDate>
  <description><![CDATA[SNOS-365 [1080p]<br>3.69GB<br>Movie<br>aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa]]></description>
</item>
<item>
  <title>SNOS-365 Photobook</title>
  <link>magnet:?xt=urn:btih:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb&amp;dn=Book</link>
  <guid isPermaLink="true">https://bt4gprx.com/magnet/Bt4gSlugOther1</guid>
  <pubDate>Tue,24 Nov 2026 00:50:00 -0000</pubDate>
  <description><![CDATA[SNOS-365 Photobook<br>64.55MB<br>Other<br>bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb]]></description>
</item>
</channel></rss>"""

    all_rows, next_page = parse_bt4g_rss(rss_xml)
    assert len(all_rows) == 2 and next_page is None
    assert all_rows[0]["source_item_id"] == "Bt4gSlugMovie1"
    assert all_rows[0]["seeders"] is None and all_rows[0]["downloads"] is None
    assert all_rows[0]["magnet_state"] == "ready" and all_rows[0]["published_at"] == "2026-11-24T00:57:25+00:00"
    assert all_rows[0]["labels"] == ["1080p"]

    video_rows, _ = parse_bt4g_rss(rss_xml, category="av")
    assert [row["source_item_id"] for row in video_rows] == ["Bt4gSlugMovie1"]

    other_only = rss_xml.replace(b">Movie<", b">Audio<")
    assert parse_bt4g_rss(other_only, category="movie") == ([], None)
    assert parse_bt4g_rss(b'<rss version="2.0"><channel><title>BT4G</title></channel></rss>', category="av") == ([], None)

    for bad in (
        b"<!DOCTYPE html><html><head><title>Just a moment...</title></head></html>",
        b"<!DOCTYPE foo [<!ENTITY xxe '1'>]><rss version='2.0'><channel/></rss>",
    ):
        with pytest.raises(IntegrationError):
            parse_bt4g_rss(bad)

    settings.save({"providers": ["bt4g", "sukebei"]})
    bt4g_calls = []

    def handler(request):
        if request.url.host == "bt4gprx.com":
            bt4g_calls.append(dict(request.url.params))
            shared_and_extra = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>BT4G</title>
<item>
  <title>Fixture [1080p] [UC]</title>
  <link>magnet:?xt=urn:btih:1111111111111111111111111111111111111111&amp;dn=Fixture</link>
  <guid isPermaLink="true">https://bt4gprx.com/magnet/SharedSlug</guid>
  <pubDate>Tue,24 Nov 2026 00:57:25 -0000</pubDate>
  <description><![CDATA[Fixture [1080p] [UC]<br>1.50GB<br>Movie<br>1111111111111111111111111111111111111111]]></description>
</item>
<item>
  <title>Fixture BT4G Exclusive</title>
  <link>magnet:?xt=urn:btih:cccccccccccccccccccccccccccccccccccccccc&amp;dn=Exclusive</link>
  <guid isPermaLink="true">https://bt4gprx.com/magnet/Bt4gOnlySlug</guid>
  <pubDate>Tue,24 Nov 2026 00:57:25 -0000</pubDate>
  <description><![CDATA[Fixture BT4G Exclusive<br>2.10GB<br>Movie<br>cccccccccccccccccccccccccccccccccccccccc]]></description>
</item>
<item>
  <title>Fixture NonVideo</title>
  <link>magnet:?xt=urn:btih:dddddddddddddddddddddddddddddddddddddddd&amp;dn=Doc</link>
  <guid isPermaLink="true">https://bt4gprx.com/magnet/DocSlug</guid>
  <pubDate>Tue,24 Nov 2026 00:57:25 -0000</pubDate>
  <description><![CDATA[Fixture NonVideo<br>120MB<br>Doc<br>dddddddddddddddddddddddddddddddddddddddd]]></description>
</item>
</channel></rss>"""
            return httpx.Response(200, content=shared_and_extra)
        return httpx.Response(200, content=(FIXTURES / "search/sukebei_page_1.html").read_bytes())

    service = SearchService(settings.store, settings, httpx.MockTransport(handler))
    try:
        res = service.search("Fixture", category="av", sort="seeders", limit=30)
        assert bt4g_calls == [{"q": "Fixture", "page": "rss", "category": "movie", "orderby": "seeders"}]
        assert {item["id"]: item["status"] for item in res["providers"]} == {"bt4g": "ok", "sukebei": "ok"}
        ids = [item["infohash"] for item in res["items"]]
        assert "d" * 40 not in ids
        merged = next(item for item in res["items"] if item["infohash"] == "1" * 40)
        bt4g_only = next(item for item in res["items"] if item["infohash"] == "c" * 40)
        assert merged["sources"] == ["bt4g", "sukebei"] and merged["seeders"] == 42
        assert bt4g_only["seeders"] is None and bt4g_only["provider_id"] == "bt4g"
        assert res["items"].index(merged) < res["items"].index(bt4g_only)
        resolved = service.resolve(bt4g_only["id"])
        assert resolved["infohash"] == "c" * 40 and resolved["magnet"].startswith("magnet:?")
    finally:
        service.close()


def test_btsow_csrf_search_cleaning_pagination_and_guards(settings):
    page1_rows = [
        {"hash": f"{i:040x}", "name": f"<em>SNOS-473</em> [1080p]\u200b #{i}", "size": 2_000_000_000 + i, "lastUpdateTime": 1796272749}
        for i in range(1, 31)
    ]
    rows, nxt = parse_btsow(json.dumps({"code": 200, "data": page1_rows}).encode(), page=1)
    assert len(rows) == 30 and nxt == 2
    assert rows[0]["title"] == "SNOS-473 [1080p] #1" and "\u200b" not in rows[0]["title"]
    assert rows[0]["labels"] == ["1080p"] and rows[0]["seeders"] is None and rows[0]["downloads"] is None
    assert rows[0]["magnet_state"] == "ready" and rows[0]["size_bytes"] == 2_000_000_001
    assert parse_btsow(json.dumps({"code": 200, "data": []}).encode()) == ([], None)
    with pytest.raises(IntegrationError):
        parse_btsow(json.dumps({"code": 403, "data": []}).encode())
    with pytest.raises(IntegrationError):
        parse_btsow(b"<html><head><title>Just a moment...</title></head></html>")

    settings.save({"providers": ["btsow"]})
    seen_requests = []

    def handler(request):
        seen_requests.append((request.method, request.url.path, request.headers.get("cookie", ""), request.headers.get("x-csrf-token")))
        if request.method == "GET" and request.url.path == "/":
            return httpx.Response(
                200,
                headers={"set-cookie": "_csrf=fixture-cookie; Path=/; HttpOnly"},
                text='<html><head><meta name="csrf-token" content="fixture-csrf-token"></head></html>',
            )
        if request.method == "POST" and request.url.path == "/bts/data/api/search":
            assert request.headers["x-csrf-token"] == "fixture-csrf-token"
            assert "_csrf=fixture-cookie" in request.headers.get("cookie", "")
            assert request.headers["x-requested-with"] == "XMLHttpRequest"
            assert request.headers["referer"].startswith("https://btsow.live/search/")
            body = json.loads(request.content)
            page = body[2]
            data = page1_rows if page == 1 else [
                {"hash": "f" * 40, "name": "<em>白上咲花</em> SONE-323.mp\u200b4", "size": 5_840_886_853, "lastUpdateTime": 1727837557},
            ]
            return httpx.Response(200, json={"code": 200, "data": data})
        return httpx.Response(404)

    service = SearchService(settings.store, settings, httpx.MockTransport(handler))
    try:
        first = service.search("白上咲花", category="av", sort="seeders", limit=30)
        assert first["providers"] == [{"id": "btsow", "name": "BTSOW", "status": "ok"}]
        assert len(first["items"]) == 30 and first["next_cursor"]
        service.next_request["btsow"] = 0
        second = service.search("白上咲花", category="av", sort="seeders", cursor=first["next_cursor"], limit=30)
        assert len(second["items"]) == 1 and second["next_cursor"] is None
        assert second["items"][0]["title"] == "白上咲花 SONE-323.mp4"
        resolved = service.resolve(second["items"][0]["id"])
        assert resolved["infohash"] == "f" * 40 and resolved["magnet"].startswith("magnet:?")
        assert len(seen_requests) == 4
    finally:
        service.close()
