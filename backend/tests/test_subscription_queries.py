"""Preserve source catalogue code spelling for display/naming while keeping dedup keys normalized."""

import copy

import httpx
import pytest

from piktidy_v2.catalog_codes import code_search_terms
from piktidy_v2.domain import code_key, normalize_work
from piktidy_v2.integrations.releases import ReleaseService, fanza_catalog_identity

from test_app_subscriptions import actor_release, api


NUMBERS = ["CAWB-073", "SODAH-003", "SODAH-012", "MNGS-087", "MNGS-079"]


def create_film(client, releases, number, *, source_number=None):
    rule = client.post("/api/subscriptions", json={"kind": "actor", "provider": "metatube",
                                                  "source_id": "Fixture Actor"}).json()
    release = actor_release(number, "2026-12-01")
    release["work"] = normalize_work({**release["work"], "title": "A distinctive film title"})
    release["title"] = release["work"]["title"]
    if source_number:
        release["source_identity"] = {"source_id": "source-film", "source_number": source_number}
    releases.feeds[rule["source_id"]] = {"title": "Fixture Actor", "timezone": "UTC", "releases": [release]}
    assert client.post(f"/api/subscriptions/{rule['id']}/check", json={}).status_code == 200
    return client.get("/api/updates").json()["items"][0]


def query_only(search, expected, candidate):
    def run(query, **kwargs):
        search.calls.append(query)
        return {"items": [copy.deepcopy(candidate)] if query == expected else [],
                "providers": [{"id": "sukebei", "status": "ok"}]}
    search.search = run


@pytest.mark.parametrize("number", NUMBERS)
def test_subscription_preserves_padded_catalogue_number_and_matches_same_identity(api, number):
    client, _, server, search, releases = api
    item = create_film(client, releases, number, source_number=number)
    original_work = copy.deepcopy(item["work"])
    candidate = search.add("known-resource", number + " [1080p]", downloads=1234)
    query_only(search, number, candidate)
    response = client.post(f"/api/updates/{item['id']}/search", json={})
    assert response.status_code == 200
    found = response.json()
    assert search.calls == [number] and found["search_queries"] == [number]
    assert found["candidates"][0]["infohash"] == candidate["infohash"]
    assert found["candidates"][0]["downloads"] == 1234 and not found["candidates"][0]["needs_review"]
    assert found["work"] == original_work and found["work"]["code"] == number
    assert not server.writes


@pytest.mark.parametrize("number", NUMBERS)
def test_work_key_matches_across_zero_variants_without_altering_display_code(api, number):
    prefix, digits = number.split("-", 1)
    unpadded = f"{prefix}-{int(digits)}"
    assert normalize_work({"category": "av", "code": number})["work_key"] == normalize_work({"category": "av", "code": unpadded})["work_key"]
    assert normalize_work({"category": "av", "code": number})["code"] == number


def test_no_dash_catalogue_variant_and_explicit_custom_search_do_not_change_work(api):
    client, _, server, search, releases = api
    item = create_film(client, releases, "SODAH-012", source_number="SODAH-012")
    candidate = search.add("known-resource", "SODAH-012 [1080p]")
    query_only(search, "SODAH012", candidate)
    found = client.post(f"/api/updates/{item['id']}/search", json={}).json()
    assert search.calls == ["SODAH-012", "SODAH012"] and found["candidates"][0]["id"] == candidate["id"]
    search.calls.clear()
    query_only(search, "my exact query", candidate)
    customized = client.post(f"/api/updates/{item['id']}/search", json={"query": "my exact query"}).json()
    assert search.calls == ["my exact query"] and customized["search_queries"] == ["my exact query"]
    assert customized["work"]["code"] == "SODAH-012" and not server.writes


def test_source_spelling_matches_only_same_normalized_identity_and_keeps_actual_padding():
    terms = code_search_terms("CAWB-073", ["TKCAWB-073", "CAWB-074", "prefix CAWB–00073 [1080p]", "CAWB-0730"])
    assert terms[:2] == ["CAWB-073", "CAWB073"]
    assert "CAWB-00073" in terms and "CAWB00073" in terms
    assert all("TK" not in term and "074" not in term and "0730" not in term for term in terms)
    assert code_search_terms("FC2-PPV-0001") == ["FC2-PPV-0001", "FC2PPV0001"]
    assert code_key("CAWB-073") == code_key("CAWB-73") == "cawb-73"


def test_true_tk_label_and_long_serial_have_no_guessed_identity_changes():
    assert code_search_terms("TKUN-003", ["TKUN-003"]) == ["TKUN-003", "TKUN003"]
    assert code_search_terms("ABF-306", ["ABF-00306"]) == ["ABF-306", "ABF306", "ABF-00306", "ABF00306"]
    assert code_search_terms("ABF-1234") == ["ABF-1234", "ABF1234"]


def test_photo_bundle_uses_original_serial_without_reintroducing_tk_product_number(api):
    client, runtime, server, search, releases = api
    item = create_film(client, releases, "CAWB-073")
    identity = fanza_catalog_identity({"id": "tkcawb00073", "number": "TKCAWB-073",
                                        "title": "【FANZA限定】A distinctive film title 生写真3枚セット"})
    assert identity["source_number"] == "TKCAWB-073" and identity["search_number"] == "CAWB-073"
    saved = runtime.store.get("updates", item["id"])
    saved["source_identities"] = [identity]
    runtime.store.save("updates", item["id"], saved)
    terms = runtime.subscriptions._queries(saved)
    assert terms[:2] == ["CAWB-073", "CAWB073"] and all("TKCAWB" not in term for term in terms)
    candidate = search.add("ordinary-film", "CAWB-073 [1080p]")
    query_only(search, "CAWB-073", candidate)
    found = client.post(f"/api/updates/{item['id']}/search", json={}).json()
    assert search.calls == ["CAWB-073"] and found["candidates"][0]["id"] == "ordinary-film"
    assert found["work"]["code"] == "CAWB-073" and not server.writes


def test_metatube_and_r18_keep_raw_catalogue_spelling_in_work_code_and_source_identity(api, tmp_path):
    _, runtime, server, _, _ = api
    product = {"provider": "FANZA", "id": "sodah00003", "number": "SODAH-003", "title": "Fixture film",
               "actors": ["Fixture Actor"], "release_date": "2026-12-01"}
    service = ReleaseService(runtime.settings, tmp_path / "source-catalogue",
                             httpx.MockTransport(lambda request: httpx.Response(200, json={"data": [product]})))
    runtime.settings.save({"metatube_url": "http://metatube.test"})
    try:
        release = service.fetch({"provider": "metatube", "source_id": "Fixture Actor"})["releases"][0]
        assert release["work"]["code"] == "SODAH-003"
        assert release["source_identity"]["source_number"] == "SODAH-003"
        assert release["source_identity"]["search_number"] == "SODAH-003"
        service.catalog.lookup = lambda _: {"actor_id": 1, "actor": "Fixture Actor", "syncing": False,
                                            "rows": [("CAWB-073", "Fixture film", "2026-12-01")]}
        release = service.fetch({"provider": "r18dev", "source_id": "Fixture Actor"})["releases"][0]
        assert release["work"]["code"] == "CAWB-073"
        assert release["source_identity"]["search_number"] == "CAWB-073"
        assert release["source_identities"][0]["source_number"] == "CAWB-073"
        assert not server.writes
    finally:
        service.close()


def test_bangumi_title_aliases_and_search_aliases_match_tv_without_actor_name_leak(api):
    client, runtime, _, search, releases = api
    rule = client.post("/api/subscriptions", json={
        "kind": "series",
        "provider": "bangumi",
        "source_id": "101",
        "search_aliases": ["Frieren"],
        "start_episode": 1,
    }).json()
    ep_work = normalize_work({
        "category": "tv", "title": "葬送的芙莉莲", "year": 2023,
        "metadata_id": "bangumi:101", "season": 1, "episode": 1,
        "source_episode_id": "bangumi:9001", "provider_id": "bangumi",
    })
    releases.feeds["101"] = {
        "title": "葬送的芙莉莲",
        "timezone": "Asia/Tokyo",
        "releases": [{
            "id": "9001", "title": "葬送的芙莉莲 S01E01", "release_date": "2026-12-01",
            "work": ep_work, "flags": [], "special": False,
            "title_aliases": ["Sousou no Frieren"],
        }],
    }
    assert client.post(f"/api/subscriptions/{rule['id']}/check", json={}).status_code == 200
    tv_item = client.get("/api/updates").json()["items"][0]
    assert runtime.subscriptions._queries(tv_item) == [
        "葬送的芙莉莲 S01E01", "Sousou no Frieren S01E01", "Frieren S01E01",
        "葬送的芙莉莲", "Sousou no Frieren", "Frieren",
    ]
    cand = search.add("frieren-ep1", "[SubsPlease] Frieren - S01E01 (1080p)", downloads=800)
    query_only(search, "Frieren S01E01", cand)
    found = client.post(f"/api/updates/{tv_item['id']}/search", json={}).json()
    assert found["candidates"][0]["id"] == "frieren-ep1"
    assert found["candidates"][0]["needs_review"] is False

    # Actor names entered on an actor subscription must never match unrelated film titles.
    actor_rule = client.post("/api/subscriptions", json={
        "kind": "actor", "provider": "r18dev", "source_id": "彩月七绪, 彩月七緒",
    }).json()
    actor_release_item = actor_release("START-009", "2026-12-01")
    actor_release_item["work"] = normalize_work({**actor_release_item["work"], "title": "Totally Different Title"})
    actor_release_item["title"] = "Totally Different Title"
    releases.feeds[actor_rule["source_id"]] = {
        "title": "彩月七緒", "timezone": "Asia/Tokyo", "releases": [actor_release_item],
    }
    assert client.post(f"/api/subscriptions/{actor_rule['id']}/check", json={}).status_code == 200
    av_item = next(row for row in client.get("/api/updates").json()["items"] if row["work"].get("code") == "START-009")
    unrelated = search.add("unrelated-av", "彩月七绪 1080p", downloads=100)
    search.search = lambda query, **kwargs: {"items": [copy.deepcopy(unrelated)], "providers": [{"id": "sukebei", "status": "ok"}]}
    av_res = client.post(f"/api/updates/{av_item['id']}/search", json={}).json()
    assert av_res["candidates"] == []
