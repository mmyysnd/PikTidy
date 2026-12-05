"""Exercise user workflows against an observable, fault-injectable cloud filesystem."""
import base64
import copy
import hashlib
from pathlib import PurePosixPath
from urllib.parse import urlencode

import pytest

from piktidy_v2.domain import (build_plan, detected_tags, infer_work, normalize_work, parse_magnet, parse_magnet_batch,
                              preview_paths, same_object)
from piktidy_v2.downloads import Downloads
from piktidy_v2.errors import AppError
from piktidy_v2.settings import DEFAULTS
from piktidy_v2.store import Store, Vault
from piktidy_v2.worker import Worker


class Clock:
    def __init__(self):
        self.value = 1000.0

    def __call__(self):
        return self.value


class Settings:
    def __init__(self):
        self.config = copy.deepcopy(DEFAULTS)
        self.config.update(openlist_url="http://cloud.test", token="local-test-token", min_video_bytes=100,
                           roots={"temp": "/pik/temp", "movie": "/pik/movies", "tv": "/pik/tv", "av": "/pik/av"})

    def read(self, *, network=True):
        return copy.deepcopy(self.config)


class Search:
    def __init__(self):
        self.items = {}

    def resolve(self, identifier):
        if identifier not in self.items:
            raise AppError("MISSING_CANDIDATE", "候选已经移除。", 404)
        return self.items[identifier]


class Cloud:
    def __init__(self, settings):
        self.nodes, self.tasks, self.calls = {}, {}, []
        self.effects = 0
        self.cut_after = None
        self.failure = None
        self.identity = "cloud-account-mount-A"
        for path in settings.config["roots"].values():
            self.folder(path)

    def folder(self, path):
        if path == "/":
            return
        self.folder(str(PurePosixPath(path).parent))
        if path not in self.nodes:
            self.nodes[path] = {"path": path, "is_dir": True, "is_link": False, "size": None,
                                "id": "dir-" + path, "modified": "2026-12-02T10:00:00Z"}

    def file(self, path, size=500, identifier=None):
        self.folder(str(PurePosixPath(path).parent))
        identifier = identifier or "file-" + path
        self.nodes[path] = {"path": path, "is_dir": False, "is_link": False, "size": size,
                            "id": identifier, "created": "2026-12-02T10:00:00Z", "modified": "2026-12-02T10:00:00Z",
                            "content_hash": "gcid:" + hashlib.sha1(identifier.encode()).hexdigest()}
        return self.nodes[path]

    def factory(self, config, expected_snapshot=None):
        return Client(self, config, expected_snapshot)

    def before(self, action, source=None, target=None):
        self.calls.append((action, source, target))
        if self.failure and self.failure[0] == action:
            _, code, uncertain = self.failure
            self.failure = None
            raise AppError(code, "模拟远端结果。", uncertain=uncertain)

    def after(self):
        self.effects += 1
        if self.effects == self.cut_after:
            self.cut_after = None
            raise KeyboardInterrupt("simulated process exit after remote effect")

    def rename(self, source, target, expected):
        self.before("rename", source, target)
        assert target not in self.nodes
        assert source in self.nodes and same_object(expected, self.nodes[source])
        self.nodes[target] = {**self.nodes.pop(source), "path": target}
        self.after()


class Client:
    def __init__(self, cloud, config, expected):
        self.cloud, self.config, self.expected = cloud, config, expected

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def inspect(self, roots=None, *, refresh=True):
        expected = self.expected.get("fingerprint") if isinstance(self.expected, dict) else self.expected
        if expected and expected != self.cloud.identity:
            raise AppError("CONNECTION_CHANGED", "账号或挂载变化。")
        return {"fingerprint": self.cloud.identity, "account": {"id": 17, "username": "personal", "base_path": "/"},
                "version": "v4.2.10", "mount": {"id": 4, "mount_path": "/pik", "driver": "PikPak"}, "roots": roots or self.config["roots"]}

    def list(self, path, *, read_only=False, refresh=True):
        assert path in self.cloud.nodes and self.cloud.nodes[path]["is_dir"], path
        return [copy.deepcopy(entry) for entry in self.cloud.nodes.values() if str(PurePosixPath(entry["path"]).parent) == path]

    def mkdir(self, path):
        self.cloud.before("mkdir", None, path)
        assert path not in self.cloud.nodes
        assert str(PurePosixPath(path).parent) in self.cloud.nodes
        self.cloud.folder(path)
        self.cloud.after()

    def submit(self, path, magnet):
        self.cloud.before("submit", path)
        identifier = "remote-" + str(len(self.cloud.tasks) + 1)
        self.cloud.tasks[identifier] = {"id": identifier, "path": path, "magnet": magnet, "state": "running", "progress": 0}
        self.cloud.after()
        return identifier

    def poll(self, identifier):
        return copy.deepcopy(self.cloud.tasks.get(identifier, {"state": "unknown", "progress": None}))

    def reconcile(self, path, magnet):
        return [identifier for identifier, task in self.cloud.tasks.items() if task["path"] == path and task["magnet"] == magnet]

    def rename(self, path, name, expected=None):
        self.cloud.rename(path, str(PurePosixPath(path).parent / name), expected)

    def move(self, source, destination, expected=None):
        self.cloud.before("move", source, destination)
        assert PurePosixPath(source).name == PurePosixPath(destination).name
        assert destination not in self.cloud.nodes
        assert same_object(expected, self.cloud.nodes[source])
        self.cloud.nodes[destination] = {**self.cloud.nodes.pop(source), "path": destination}
        self.cloud.after()

    def remove(self, path, expected=None):
        self.cloud.before("remove", path)
        assert same_object(expected, self.cloud.nodes[path])
        assert not self.cloud.nodes[path]["is_dir"] or not self.list(path)
        self.cloud.nodes.pop(path)
        parent = str(PurePosixPath(path).parent)
        if parent in self.cloud.nodes:
            self.cloud.nodes[parent]["modified"] = "2026-12-02T10:01:00Z"
        self.cloud.after()


class World:
    def __init__(self, tmp_path):
        self.store, self.vault = Store(tmp_path / "data.sqlite3"), Vault(tmp_path / "key")
        self.settings, self.search, self.clock = Settings(), Search(), Clock()
        self.cloud = Cloud(self.settings)
        self.restart()

    def restart(self):
        self.downloads = Downloads(self.store, self.vault, self.settings, self.search, self.cloud.factory, self.clock)
        self.worker = Worker(self.downloads)

    def create(self, **changes):
        payload = {"magnet": "magnet:?" + urlencode({"xt": "urn:btih:" + "a" * 40, "dn": "Example (2024)"}, safe=":"), **changes}
        return self.downloads.create(payload, "request-key-" + str(len(self.store.all("download_requests"))))

    def finish_download(self, task, names=("Feature.mkv", "Feature.en.srt")):
        self.worker.tick()
        current = self.downloads.get(task["id"])
        self.cloud.tasks[current["remote_id"]].update(state="succeeded", progress=100)
        for name in names:
            self.cloud.file(task["task_dir"] + "/" + name, 500 if name.endswith((".mkv", ".mp4")) else 80)
        self.worker.tick()  # poll -> scanning
        self.worker.tick()  # scan -> archiving or review

    def run(self, limit=30):
        for _ in range(limit):
            if self.worker.tick():
                continue
            due = [task["next_run_at"] for task in self.store.all("tasks") if task.get("next_run_at") is not None]
            if not due:
                return
            self.clock.value = max(self.clock.value, min(due))
        raise AssertionError("workflow did not settle")


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def domain_task(work=None):
    settings = Settings().read()
    return {"id": "domain", "work": normalize_work(work or {"title": "Example", "year": 2024}), "snapshot": settings,
            "task_dir": "/pik/temp/domain", "target_mode": "directory", "target_dir": None}


def entry(name, *, size=500, directory=False):
    return {"path": "/pik/temp/domain/" + name, "size": None if directory else size, "is_dir": directory,
            "is_link": False, "id": "object-" + name}


def test_magnet_base32_identity_batch_isolation_and_real_zero():
    binary = bytes.fromhex("a" * 40)
    base32 = base64.b32encode(binary).decode()
    parsed = parse_magnet("magnet:?xt=urn:btih:" + base32 + "&dn=Example")
    assert parsed["infohash"] == "a" * 40
    rows = parse_magnet_batch(parsed["magnet"] + "\nnot-a-magnet\n" + parsed["magnet"])
    assert [row["valid"] for row in rows] == [True, False, True]
    assert rows[2]["duplicate"] and "not-a-magnet" not in str(rows[1])
    with pytest.raises(AppError):
        parse_magnet(parsed["magnet"] + "&xt=urn:btih:" + "b" * 40)


def test_names_preserve_version_and_clean_only_new_names():
    settings = Settings().read()
    target = preview_paths({"category": "av", "code": "CAWB-073", "title": "CAWB-073", "actor": "Actor", "actor_layer": True,
                            "tags": ["1080p", "UC"], "suffix": "补档"}, settings, extension=".MP4")
    assert target["file_path"] == "/pik/av/Actor/CAWB-073/CAWB-073 - [UC][1080p] - 补档.MP4"
    assert preview_paths({"title": "CON", "year": None}, settings)["work_dir"] == "/pik/movies/_CON"
    assert infer_work("FC2-PPV-000123 [1080p]")["code"] == "FC2-PPV-000123"
    assert infer_work("CAWB-073 [1080p]")["code"] == "CAWB-073"
    assert detected_tags("+++ [FHD] WAAA-711", "4k688.com@WAAA-711.mp4") == ["1080p"]
    assert detected_tags("[UHD] Movie (2025)", "FHD-123") == ["2160p"]


def test_title_badges_release_groups_and_plain_year_do_not_corrupt_identity():
    assert infer_work("[Release Group] Example [1080p]")["title"] == "Example"
    assert infer_work("Example [1080p][Remux].mkv")["title"] == "Example"
    assert infer_work("Example 2024")["category"] == "movie"
    assert infer_work("Example S01E02 [1080p]")["title"] == "Example"


def test_series_pack_specials_and_subtitle_language_association():
    task = domain_task({"category": "tv", "title": "Series", "year": 2024})
    result = build_plan(task, [entry("Season 01", directory=True), entry("Season 01/Raw S01E02.MKV"), entry("Season 01/Raw E03.mkv"),
                               entry("Raw SP01.mp4"), entry("Season 01/Raw S01E02.zh-Hans.forced.ass", size=40), entry("Raw SP01.en-US.vtt", size=40)])
    assert result["state"] == "ready"
    targets = [move["target"] for move in result["moves"]]
    assert "/pik/tv/Series (2024)/Season 01/Series (2024) - S01E02.zh-Hans.forced.ass" in targets
    assert "/pik/tv/Series (2024)/Season 01/Series (2024) - S01E03.mkv" in targets
    assert "/pik/tv/Series (2024)/Season 00/Series (2024) - S00E01.en-US.vtt" in targets


def test_video_selection_retains_other_video_and_its_subtitles():
    videos = [entry("First.mkv"), entry("Second.mp4"), entry("Second.eng.srt", size=10), entry("junk.txt", size=10)]
    task = domain_task()
    result = build_plan(task, videos)
    assert result["code"] == "MAIN_VIDEO_AMBIGUOUS" and not result["moves"] and not result["junk"]
    chosen = build_plan(task, videos, review={"video_paths": [videos[0]["path"]]})
    assert chosen["state"] == "ready" and len(chosen["moves"]) == 1
    assert {item["path"] for item in chosen["retained"]} == {videos[1]["path"], videos[2]["path"]}


def test_episode_ranges_and_incomplete_parts_require_user_decision():
    assert build_plan(domain_task({"category": "tv", "title": "Series"}), [entry("Series S01E01-E02.mkv")])["code"] == "EPISODE_UNKNOWN"
    assert build_plan(domain_task(), [entry("Feature (下).mkv")])["code"] == "PART_ORDER_AMBIGUOUS"
    assert build_plan(domain_task(), [entry("Feature CD1 of 2.mkv")])["code"] == "PART_ORDER_AMBIGUOUS"
    fixed = build_plan(domain_task(), [entry("Feature (下).mkv")], review={"video_overrides": {entry("Feature (下).mkv")["path"]: {"part": None}}})
    assert fixed["state"] == "ready" and "part" not in PurePosixPath(fixed["moves"][0]["target"]).stem


def test_explicit_segment_order_keeps_original_subtitle_part_identity():
    first, second, subtitle = entry("First CD1.mkv"), entry("Second CD2.mkv"), entry("Subs CD1.eng.srt", size=40)
    plan = build_plan(domain_task(), [first, second, subtitle], review={"segment_orders": {"work": [second["path"], first["path"]]}})
    assert plan["state"] == "ready"
    linked = next(move for move in plan["moves"] if move["kind"] == "subtitle")
    assert linked["video_source"] == first["path"] and linked["target"].endswith("-part2.eng.srt")


def test_unknown_or_empty_scan_never_prepares_changes():
    for rows in ([], [entry("tiny.mkv", size=99), entry("junk.txt", size=10)], [entry("Feature.mkv", size=None)]):
        plan = build_plan(domain_task(), rows)
        assert plan["state"] == "failed" and not plan["moves"] and not plan["junk"]
    with pytest.raises(AppError):
        build_plan(domain_task(), [entry("Feature.mkv"), {**entry("other.mkv"), "path": "/pik/temp/other.mkv"}])


def test_same_object_requires_evidence_and_accepts_verified_content_mtime_change():
    weak = {"path": "/pik/temp/a.mp4", "size": 100, "is_dir": False}
    assert not same_object(weak, {**weak, "path": "/pik/movies/a.mp4"})
    known = {**weak, "created": "2026-12-02T10:00:00Z", "content_hash": "gcid:" + "a" * 40, "modified": "before"}
    assert same_object(known, {**known, "modified": "after"})
    assert not same_object(known, {**known, "content_hash": "gcid:" + "b" * 40})


def test_one_user_action_archives_and_replays_even_after_candidate_removed(world):
    magnet = "magnet:?xt=urn:btih:" + "a" * 40 + "&dn=Example%20%282024%29"
    world.search.items["version"] = {"item": {"title": "Example (2024)"}, "magnet": magnet}
    task = world.downloads.create({"candidate_id": "version"}, "original-request")
    del world.search.items["version"]
    assert world.downloads.create({"candidate_id": "version"}, "original-request")["id"] == task["id"]
    world.finish_download(task)
    world.run()
    result = world.downloads.get(task["id"])
    assert result["state"] == "completed" and not result["active"] and len(result["files"]) == 2
    assert result["files"][0]["fingerprint"]["path"] == result["files"][0]["target"]
    assert len([call for call in world.cloud.calls if call[0] == "submit"]) == 1
    assert "encrypted_magnet" not in result and all(step["state"] == "done" for step in result["operations"])


def test_same_inflight_magnet_reuses_original_task(world):
    first = world.create()
    second = world.create()
    assert first["id"] == second["id"] and second["reused"]
    assert len(world.store.all("tasks")) == 1


def test_tmdb_matches_are_cached_and_respect_a_user_corrected_year(world):
    calls = []
    world.settings.config["tmdb_key"] = "private-metadata-test"
    def match(title, category, key, proxy):
        calls.append((title, category))
        return {"metadata_id": "tmdb:12", "year": 2024}
    world.downloads.metadata_matcher = match
    payload = {"magnet": "magnet:?xt=urn:btih:" + "a" * 40 + "&dn=Example"}
    first = world.downloads.prepare(payload)
    second = world.downloads.prepare(payload)
    assert first["work"]["metadata_id"] == second["work"]["metadata_id"] == "tmdb:12" and len(calls) == 1
    corrected = world.downloads.prepare({**payload, "work": {"title": "Example", "year": 2023}})
    assert corrected["work"]["year"] == 2023 and corrected["work"]["metadata_id"] is None


def test_tmdb_same_name_remake_cannot_replace_the_year_in_the_magnet_title(world):
    world.settings.config["tmdb_key"] = "private-metadata-test"
    world.downloads.metadata_matcher = lambda *_: {"metadata_id": "tmdb:60935", "year": 2011}
    payload = {"magnet": "magnet:?xt=urn:btih:" + "a" * 40 + "&dn=The%20Thing%20%281982%29", "work": {"title": "The Thing"}}
    prepared = world.downloads.prepare(payload)
    assert prepared["work"]["year"] == 1982 and prepared["work"]["metadata_id"] is None
    assert prepared["target"]["file_path"] == "/pik/movies/The Thing (1982)/The Thing (1982).mkv"
    created = world.downloads.create(payload, "original-film-year")
    assert created["work"]["year"] == 1982 and created["work"]["metadata_id"] is None
    assert not world.cloud.calls


def test_quick_manual_update_candidate_needing_review_uses_same_editor(world):
    world.settings.config["quick_order_enabled"] = True
    world.search.items["wrong-version"] = {"item": {"title": "ABF-999"}, "magnet": "magnet:?xt=urn:btih:" + "a" * 40 + "&dn=ABF-999"}
    world.store.save("updates", "release", {"work": normalize_work({"category": "av", "code": "ABF-306"}),
                                           "candidates": [{"id": "wrong-version", "needs_review": True}]})
    payload = {"candidate_id": "wrong-version", "update_id": "release"}
    prepared = world.downloads.prepare(payload)
    assert prepared["source"]["needs_review"] and prepared["warnings"]
    with pytest.raises(AppError) as error:
        world.downloads.create({**payload, "quick": True}, "quick-review-request")
    assert error.value.code == "REVIEW_REQUIRED" and not world.store.all("tasks")
    assert world.downloads.create(payload, "ordinary-review-request")["state"] == "queued"


@pytest.mark.parametrize("enabled", [True, False])
def test_direct_update_download_uses_current_defaults_instead_of_saved_release_preferences(world, enabled):
    world.settings.config.update(quick_order_enabled=True, quick_order_subtitle_auto_search=enabled,
                                 keep_subtitles=enabled, actor_layer=enabled,
                                 naming={**world.settings.config["naming"], "av": ["actor", "code"]},
                                 version_tag_preferences={"movie": [], "tv": [], "av": ["1080p"]})
    release_work = normalize_work({"category": "av", "code": "ABF-306", "actor": "Fixture Actor",
                                  "keep_subtitles": not enabled, "actor_layer": False})
    world.store.save("updates", "release", {"work": release_work, "candidates": [{"id": "direct-version"}]})
    world.search.items["direct-version"] = {
        "item": {"title": "ABF-306 [1080p]", "labels": ["1080p"], "seeders": 25},
        "magnet": "magnet:?xt=urn:btih:" + "a" * 40 + "&dn=ABF-306%20%5B1080p%5D",
    }
    payload = {"candidate_id": "direct-version", "update_id": "release", "quick": True}
    task = world.downloads.create(payload, "direct-current-defaults")
    assert task["quick"] and task["state"] == "queued"
    assert task["work"]["code"] == "ABF-306" and task["work"]["tags"] == ["1080p"]
    assert task["work"]["keep_subtitles"] is enabled and task["work"]["actor_layer"] is enabled
    assert task["snapshot"]["keep_subtitles"] is enabled
    assert task["subtitle_auto_search"] is enabled and task["snapshot"]["subtitle_auto_search"] is enabled
    assert task["snapshot"]["naming"]["av"] == ["actor", "code"]
    parent = "/pik/av/Fixture Actor" if enabled else "/pik/av"
    assert task["target"]["work_dir"] == parent + "/Fixture Actor - ABF-306"
    assert task["target"]["file_path"].endswith("Fixture Actor - ABF-306 - [1080p].mkv")
    world.settings.config.update(keep_subtitles=not enabled, quick_order_subtitle_auto_search=not enabled)
    reused = world.downloads.create(payload, "direct-current-defaults")
    assert reused["id"] == task["id"] and reused["reused"]
    assert reused["work"]["keep_subtitles"] is enabled and reused["subtitle_auto_search"] is enabled
    assert not world.cloud.calls and len(world.store.all("tasks")) == 1


def test_direct_and_prepared_downloads_apply_preferred_tags_without_title_match(world):
    world.settings.config.update(
        quick_order_enabled=True,
        version_tag_preferences={"movie": ["1080p"], "tv": [], "av": ["UC", "1080p"]},
    )
    release_work = normalize_work({"category": "av", "code": "WAAA-711", "title": "Sample Title", "actor": "Sample Actor"})
    world.store.save("updates", "rel-fhd", {"work": release_work, "candidates": [{"id": "cand-fhd"}, {"id": "cand-plain"}, {"id": "cand-720p"}]})
    world.search.items["cand-fhd"] = {
        "item": {"title": "+++ [FHD] WAAA-711 Sample Title", "labels": [], "seeders": 30},
        "magnet": "magnet:?xt=urn:btih:" + "a" * 40 + "&dn=WAAA-711",
    }
    world.search.items["cand-plain"] = {
        "item": {"title": "WAAA-712 Plain Release", "labels": [], "seeders": 20},
        "magnet": "magnet:?xt=urn:btih:" + "b" * 40 + "&dn=WAAA-712",
    }
    world.search.items["cand-720p"] = {
        "item": {"title": "WAAA-711 [720p]", "labels": ["720p"], "seeders": 15},
        "magnet": "magnet:?xt=urn:btih:" + "c" * 40 + "&dn=WAAA-711%20%5B720p%5D",
    }
    world.search.items["movie-plain"] = {
        "item": {"title": "Example Movie (2026)", "labels": [], "seeders": 10},
        "magnet": "magnet:?xt=urn:btih:" + "d" * 40 + "&dn=Example%20Movie%20%282026%29",
    }

    fhd_task = world.downloads.create({"candidate_id": "cand-fhd", "update_id": "rel-fhd", "quick": True}, "quick-fhd")
    assert fhd_task["work"]["tags"] == ["UC", "1080p"]
    assert fhd_task["target"]["file_path"] == "/pik/av/WAAA-711/WAAA-711 - [UC][1080p].mkv"

    plain_task = world.downloads.create({"candidate_id": "cand-plain", "quick": True}, "quick-plain")
    assert plain_task["work"]["tags"] == ["UC", "1080p"]
    assert plain_task["target"]["file_path"] == "/pik/av/WAAA-712/WAAA-712 - [UC][1080p].mkv"

    conflict_task = world.downloads.create({"candidate_id": "cand-720p", "update_id": "rel-fhd", "quick": True}, "quick-720p")
    assert conflict_task["work"]["tags"] == ["UC"]
    assert conflict_task["target"]["file_path"] == "/pik/av/WAAA-711/WAAA-711 - [UC].mkv"

    prepared_movie = world.downloads.prepare({"candidate_id": "movie-plain"})
    assert prepared_movie["work"]["tags"] == ["1080p"]
    assert prepared_movie["target"]["file_path"] == "/pik/movies/Example Movie (2026)/Example Movie (2026) - [1080p].mkv"

    manual_movie = world.downloads.create({"candidate_id": "movie-plain", "work": {**prepared_movie["work"], "tags": []}}, "manual-uncheck")
    assert manual_movie["work"]["tags"] == []
    assert manual_movie["target"]["file_path"] == "/pik/movies/Example Movie (2026)/Example Movie (2026).mkv"


def test_completed_magnet_opens_existing_task_only_while_video_still_exists(world):
    first = world.create()
    world.finish_download(first)
    world.run()
    reused = world.create()
    assert reused["id"] == first["id"] and reused["reused"]
    assert len(world.store.all("tasks")) == 1
    for file in world.downloads.get(first["id"])["files"]:
        world.cloud.nodes.pop(file["target"])
    replacement = world.create()
    assert replacement["id"] != first["id"] and replacement["state"] == "queued"


@pytest.mark.parametrize("boundary", range(1, 8))
def test_process_restart_after_every_archive_effect_does_not_repeat_writes(world, boundary):
    task = world.create()
    world.finish_download(task)
    world.cloud.cut_after = world.cloud.effects + boundary
    with pytest.raises(KeyboardInterrupt):
        world.worker.tick()
    world.restart()
    world.run()
    result = world.downloads.get(task["id"])
    assert result["state"] == "completed" and len(result["files"]) == 2
    assert len([call for call in world.cloud.calls if call[0] == "submit"]) == 1
    assert len([call for call in world.cloud.calls if call[0] == "rename"]) == 4
    assert len([call for call in world.cloud.calls if call[0] == "move"]) == 2


def test_uncertain_rename_without_effect_is_never_replayed(world):
    task = world.create()
    world.finish_download(task)
    world.cloud.failure = ("rename", "CONNECTION_LOST", True)
    world.worker.tick()
    result = world.downloads.get(task["id"])
    assert result["state"] == "recovery_required"
    calls = len([call for call in world.cloud.calls if call[0] == "rename"])
    world.downloads.retry(task["id"])
    world.worker.tick()
    assert world.downloads.get(task["id"])["state"] == "recovery_required"
    assert len([call for call in world.cloud.calls if call[0] == "rename"]) == calls


def test_known_rejection_can_retry_after_readonly_recheck(world):
    task = world.create()
    world.finish_download(task)
    world.cloud.failure = ("rename", "PERMISSION_DENIED", False)
    world.worker.tick()
    assert world.downloads.get(task["id"])["state"] == "recovery_required"
    world.downloads.retry(task["id"])
    world.run()
    assert world.downloads.get(task["id"])["state"] == "completed"


def test_source_replacement_between_observation_and_write_is_not_adopted(world, monkeypatch):
    task = world.create()
    world.finish_download(task)
    guard = world.downloads._guard
    replaced = None

    def replace_before_write(current):
        nonlocal replaced
        guard(current)
        step = next(step for step in current["operations"] if step["state"] != "done")
        if replaced is None and step["action"] == "rename":
            replaced = step["source"]
            world.cloud.file(replaced, identifier="external-replacement")

    monkeypatch.setattr(world.downloads, "_guard", replace_before_write)
    world.worker.tick()
    assert replaced is not None and world.cloud.nodes[replaced]["id"] == "external-replacement"
    assert not any(action == "rename" for action, *_ in world.cloud.calls)
    assert world.downloads.get(task["id"])["error"]["code"] == "SOURCE_CHANGED"


def test_async_move_remains_blocked_on_explicit_retry(world):
    task = world.create()
    world.finish_download(task)
    world.cloud.failure = ("move", "cloud_async_move", True)
    world.worker.tick()
    assert any(step["state"] == "blocked" for step in world.downloads.get(task["id"])["operations"])
    calls = len(world.cloud.calls)
    world.downloads.retry(task["id"])
    world.worker.tick()
    assert len(world.cloud.calls) == calls and world.downloads.get(task["id"])["state"] == "recovery_required"


def test_restart_after_submission_effect_reconciles_exact_remote_task(world):
    task = world.create()
    world.cloud.cut_after = world.cloud.effects + 2
    with pytest.raises(KeyboardInterrupt):
        world.worker.tick()
    world.restart()
    world.worker.tick()
    assert world.downloads.get(task["id"])["state"] == "downloading"
    assert len([call for call in world.cloud.calls if call[0] == "submit"]) == 1


def test_missing_remote_history_and_100_percent_never_imply_success(world):
    task = world.create()
    world.worker.tick()
    identifier = world.downloads.get(task["id"])["remote_id"]
    world.cloud.tasks[identifier]["progress"] = 100
    world.worker.tick()
    assert world.downloads.get(task["id"])["state"] == "downloading"
    world.cloud.file(task["task_dir"] + "/Feature.mkv")
    del world.cloud.tasks[identifier]
    world.clock.value += 10
    world.worker.tick()
    world.run()
    result = world.downloads.get(task["id"])
    assert result["state"] == "submission_unknown" and result["active"] and not result["files"]
    assert task["task_dir"] + "/Feature.mkv" in world.cloud.nodes
    assert len([call for call in world.cloud.calls if call[0] == "submit"]) == 1


def test_naming_and_directory_changes_do_not_redirect_existing_order(world):
    task = world.create()
    world.settings.config["naming"]["movie"] = ["title"]
    world.settings.config["roots"]["movie"] = "/pik/new-movies"
    world.cloud.folder("/pik/new-movies")
    world.finish_download(task)
    world.run()
    assert world.downloads.get(task["id"])["files"][0]["target"].startswith("/pik/movies/Example (2024)/")


def test_target_conflict_requires_actual_user_version_choice(world):
    task = world.create()
    world.finish_download(task)
    world.cloud.file("/pik/movies/Example (2024)/Example (2024).mkv", identifier="existing-video")
    world.run()
    result = world.downloads.get(task["id"])
    assert result["state"] == "needs_review" and result["plan"]["replaceable"]
    world.downloads.review(task["id"], {"suffix": "补档"})
    world.run()
    assert world.downloads.get(task["id"])["state"] == "completed"
    assert world.cloud.nodes["/pik/movies/Example (2024)/Example (2024).mkv"]["id"] == "existing-video"


def test_explicit_replacement_preserves_old_file_in_backup(world):
    old = "/pik/movies/Example (2024)/Example (2024).mkv"
    world.cloud.file(old, identifier="old-video")
    task = world.create(allow_duplicate=True)
    world.finish_download(task)
    assert world.downloads.get(task["id"])["state"] == "needs_review"
    world.downloads.review(task["id"], {"replace": True})
    world.run()
    result = world.downloads.get(task["id"])
    assert result["state"] == "completed" and result["plan"]["backups"]
    backup = result["plan"]["backups"][0]["target"]
    assert world.cloud.nodes[backup]["id"] == "old-video" and world.cloud.nodes[old]["id"] != "old-video"
    preview = world.downloads.cleanup(task["id"], {"action": "preview"})
    assert backup not in preview["paths"]


def test_flat_collection_rechecks_and_can_keep_changed_old_files(world):
    old = "/pik/movies/Example (2024).mkv"
    world.cloud.file(old, identifier="old-video")
    world.cloud.file("/pik/movies/Example (2024).en.srt", size=40)
    task = world.create(target_mode="collect", allow_duplicate=True, work={"suffix": "新版"})
    world.worker.tick()
    world.cloud.nodes[old]["size"] += 1
    current = world.downloads.get(task["id"])
    world.cloud.tasks[current["remote_id"]].update(state="succeeded", progress=100)
    world.cloud.file(task["task_dir"] + "/Feature.mkv")
    world.worker.tick()
    world.worker.tick()
    assert world.downloads.get(task["id"])["plan"]["code"] == "FLAT_COLLECTION_CHANGED"
    world.downloads.review(task["id"], {"flat_action": "keep"})
    world.run()
    assert world.downloads.get(task["id"])["state"] == "completed" and old in world.cloud.nodes


def test_collection_updates_original_task_and_keeps_its_download_identity(world):
    original = world.create(target_mode="flat", work={"tags": ["720p"]})
    world.finish_download(original)
    world.run()
    completed = world.downloads.get(original["id"])
    old_paths = [item["target"] for item in completed["files"]]
    video = next(file for file in completed["files"] if file["kind"] == "video")
    subtitle = next(file for file in completed["files"] if file["kind"] == "subtitle")
    world.store.save("subtitle_jobs", "original-subtitle", {"task_id": original["id"], "video_path": video["target"], "language": "en",
        "video_fingerprint": video["fingerprint"], "target": subtitle["target"], "work": completed["work"], "state": "existing"})
    world.store.save("tasks", "other-account", {**completed, "infohash": "c" * 40, "connection_identity": "other-cloud-account"})
    foreign_job = world.store.save("subtitle_jobs", "foreign-subtitle", {"task_id": "other-account", "video_path": video["target"], "language": "en",
        "video_fingerprint": video["fingerprint"], "target": subtitle["target"], "saved_fingerprint": subtitle["fingerprint"], "state": "saved"})
    new = world.create(target_mode="collect", allow_duplicate=True, work={"tags": ["1080p"]},
                       magnet="magnet:?xt=urn:btih:" + "b" * 40 + "&dn=Example%20%282024%29")
    world.finish_download(new)
    world.run()
    moved = world.downloads.get(original["id"])
    assert all(item["target"].startswith("/pik/movies/Example (2024)/") for item in moved["files"])
    assert all(path not in world.cloud.nodes for path in old_paths)
    assert world.create()["id"] == original["id"]
    library = next(item for item in world.store.all("library") if item.get("task_id") == original["id"])
    assert library["infohash"] == "a" * 40 and library["path"] == moved["files"][0]["target"]
    moved_job = world.store.get("subtitle_jobs", "original-subtitle")
    assert moved_job["video_path"] == moved["files"][0]["target"] and moved_job["target"] == moved["files"][1]["target"]
    assert moved_job["saved_fingerprint"]["id"] == subtitle["fingerprint"]["id"]
    assert world.store.get("subtitle_jobs", foreign_job["id"]) == foreign_job


@pytest.mark.parametrize("change", ["new_subtitle", "pending_upload"])
def test_collection_rechecks_subtitle_changes_before_any_archive_write(world, change):
    original = world.create(target_mode="flat", work={"tags": ["720p"]})
    world.finish_download(original)
    world.run()
    completed = world.downloads.get(original["id"])
    video = next(file for file in completed["files"] if file["kind"] == "video")
    new = world.create(target_mode="collect", allow_duplicate=True, work={"tags": ["1080p"]},
                       magnet="magnet:?xt=urn:btih:" + "b" * 40 + "&dn=Example%20%282024%29")
    world.finish_download(new)
    assert world.downloads.get(new["id"])["state"] == "archiving"
    extra = str(PurePosixPath(video["target"]).with_suffix("")) + ".zh-CN.srt"
    if change == "new_subtitle":
        world.cloud.file(extra, size=60, identifier="additional-subtitle")
    else:
        world.store.save("subtitle_jobs", "old-pending-subtitle", {"task_id": original["id"], "video_path": video["target"],
            "video_fingerprint": video["fingerprint"], "target": extra, "state": "staged", "language": "zh-CN"})
    writes = len(world.cloud.calls)
    world.worker.tick()
    assert world.downloads.get(new["id"])["state"] == "scanning" and len(world.cloud.calls) == writes
    world.worker.tick()
    review = world.downloads.get(new["id"])
    assert review["state"] == "needs_review" and review["plan"]["code"] == "FLAT_COLLECTION_CHANGED"
    assert review["plan"]["flat_can_collect"] is (change == "new_subtitle")
    world.downloads.review(new["id"], {"flat_action": "collect" if change == "new_subtitle" else "keep"})
    world.run()
    assert world.downloads.get(new["id"])["state"] == "completed"
    if change == "new_subtitle":
        assert extra not in world.cloud.nodes
        assert "/pik/movies/Example (2024)/" + PurePosixPath(extra).name in world.cloud.nodes
    else:
        assert video["target"] in world.cloud.nodes


def test_cleanup_scopes_exact_files_and_keeps_strm(world):
    task = world.create()
    world.finish_download(task, ("Feature.mkv", "junk.txt", "folder/unknown.json", "library.strm"))
    world.run()
    preview = world.downloads.cleanup(task["id"], {"action": "preview"})
    assert task["task_dir"] + "/library.strm" not in preview["paths"]
    assert task["task_dir"] + "/folder" in preview["paths"]
    world.downloads.cleanup(task["id"], {"action": "confirm", "paths": preview["paths"]})
    world.run()
    result = world.downloads.get(task["id"])
    assert result["state"] == "completed" and result["cleanup_status"] == "cleaned"
    assert task["task_dir"] + "/library.strm" in world.cloud.nodes
    assert all(item["target"] in world.cloud.nodes for item in result["files"])


def test_reorder_moves_entire_group_and_subtitles_then_repeats(world):
    task = world.create()
    world.finish_download(task, ("Feature CD1.mkv", "Feature CD2.mkv", "Feature CD1.en.srt", "Feature CD2.en.srt"))
    world.run()
    first = world.downloads.get(task["id"])
    assert first["state"] == "completed"
    paths = first["archived_segment_groups"][0]["paths"]
    identities = [world.cloud.nodes[path]["id"] for path in paths]
    world.downloads.reorder(task["id"], {"group_id": "work", "paths": list(reversed(paths))})
    world.run()
    assert [world.cloud.nodes[path]["id"] for path in paths] == list(reversed(identities))
    swapped = world.downloads.get(task["id"])
    for video in [item for item in swapped["files"] if item["kind"] == "video"]:
        subtitle = next(item for item in swapped["files"] if item.get("video_source") == video["source"])
        assert subtitle["target"].startswith(str(PurePosixPath(video["target"]).with_suffix("")))
    world.downloads.reorder(task["id"], {"group_id": "work", "paths": list(reversed(paths))})
    world.run()
    assert [world.cloud.nodes[path]["id"] for path in paths] == identities
    assert len(world.downloads.get(task["id"])["reorder_history"]) == 2


def test_reorder_preserves_saved_subtitle_job_identity_and_unknown_upload_blocks_it(world):
    task = world.create()
    world.finish_download(task, ("Feature CD1.mkv", "Feature CD2.mkv", "Feature CD1.en.srt", "Feature CD2.en.srt"))
    world.run()
    completed = world.downloads.get(task["id"])
    paths = completed["archived_segment_groups"][0]["paths"]
    first_video = next(file for file in completed["files"] if file["kind"] == "video" and file["part"] == 1)
    subtitle = next(file for file in completed["files"] if file.get("video_source") == first_video["source"])
    world.store.save("subtitle_jobs", "stable-job", {"task_id": task["id"], "video_path": first_video["target"], "language": "en",
        "video_fingerprint": first_video["fingerprint"], "target": subtitle["target"], "saved_fingerprint": subtitle["fingerprint"],
        "work": completed["work"], "state": "upload_unknown", "candidates": [], "automatic": False})
    before = len(world.cloud.calls)
    with pytest.raises(AppError) as error:
        world.downloads.reorder(task["id"], {"group_id": "work", "paths": list(reversed(paths))})
    assert error.value.code == "SUBTITLE_UPLOAD_PENDING" and len(world.cloud.calls) == before
    job = world.store.get("subtitle_jobs", "stable-job")
    job["state"] = "saved"
    world.store.save("subtitle_jobs", job["id"], job)
    world.downloads.reorder(task["id"], {"group_id": "work", "paths": list(reversed(paths))})
    world.run()
    moved = world.store.get("subtitle_jobs", "stable-job")
    assert moved["video_path"] == paths[1] and moved["work"]["part"] == 2
    assert moved["video_fingerprint"]["id"] == first_video["fingerprint"]["id"]
    assert moved["target"].endswith("-part2.en.srt") and moved["saved_fingerprint"]["id"] == subtitle["fingerprint"]["id"]
    assert len(world.store.all("subtitle_jobs")) == 1


@pytest.mark.parametrize("failure", [KeyboardInterrupt, RuntimeError])
def test_reorder_commits_task_and_subtitle_together_then_recovers_without_remapping(world, monkeypatch, failure):
    task = world.create()
    world.finish_download(task, ("Feature CD1.mkv", "Feature CD2.mkv", "Feature CD1.en.srt", "Feature CD2.en.srt"))
    world.run()
    original = world.downloads.get(task["id"])
    paths = original["archived_segment_groups"][0]["paths"]
    video = next(file for file in original["files"] if file["kind"] == "video" and file["part"] == 1)
    subtitle = next(file for file in original["files"] if file.get("video_source") == video["source"])
    job = world.store.save("subtitle_jobs", "stable-job", {"task_id": task["id"], "video_path": video["target"], "language": "en",
        "video_fingerprint": video["fingerprint"], "target": subtitle["target"], "saved_fingerprint": subtitle["fingerprint"],
        "work": original["work"], "state": "saved", "candidates": [], "automatic": False})
    world.downloads.reorder(task["id"], {"group_id": "work", "paths": list(reversed(paths))})
    saved = world.store.save
    interrupted = False

    def interrupt_final_task(collection, identifier, document, conn=None):
        nonlocal interrupted
        if not interrupted and collection == "tasks" and identifier == task["id"] and document["state"] == "completed" and conn is not None:
            interrupted = True
            raise failure("simulated failure during final transaction")
        return saved(collection, identifier, document, conn)

    with monkeypatch.context() as patch:
        patch.setattr(world.store, "save", interrupt_final_task)
        if failure is KeyboardInterrupt:
            with pytest.raises(KeyboardInterrupt):
                world.worker.tick()
        else:
            world.worker.tick()
    assert interrupted
    persisted = world.store.get("tasks", task["id"])
    assert persisted["pending_action"] == "reorder" and persisted["files"] == original["files"]
    assert world.store.get("subtitle_jobs", job["id"]) == job
    writes = len(world.cloud.calls)
    world.restart()
    if persisted["state"] == "recovery_required":
        world.downloads.retry(task["id"])
    world.run()
    completed = world.downloads.get(task["id"])
    moved = world.store.get("subtitle_jobs", job["id"])
    assert completed["state"] == "completed" and len(world.cloud.calls) == writes
    assert moved["video_path"] == paths[1] and moved["work"]["part"] == 2
    assert moved["video_fingerprint"]["id"] == video["fingerprint"]["id"]
    assert moved["target"].endswith("-part2.en.srt") and moved["saved_fingerprint"]["id"] == subtitle["fingerprint"]["id"]
    assert len(completed["reorder_history"]) == 1


def test_tv_single_field_override_space_dot_subtitle_prefix_and_no_empty_subtitle_videos():
    task = domain_task({"category": "tv", "title": "Series", "season": 1, "episode": 2})
    first = entry("Series S02E02.mkv")
    conflict = build_plan(task, [first])
    assert conflict["code"] == "EPISODE_UNKNOWN" and conflict["candidates"][0]["episode_conflict"]
    resolved = build_plan(task, [first], review={"video_overrides": {first["path"]: {"season": 2}}})
    assert resolved["state"] == "ready" and resolved["code"] is None

    movie = domain_task({"category": "movie", "title": "Film Name", "year": 2024})
    main_v = entry("Film   Name.mkv")
    other_v = entry("Other Video.mkv")
    matching_s = entry("Film Name.zh-CN.srt", size=40)
    other_s = entry("Other Video.zh-CN.srt", size=40)
    matched_plan = build_plan(movie, [main_v, other_v, matching_s, other_s], review={"video_paths": [main_v["path"]]})
    assert [move["source"] for move in matched_plan["moves"] if move["kind"] == "subtitle"] == [matching_s["path"]]
    assert all(candidate["video_paths"] for candidate in matched_plan["subtitle_candidates"])
    assert any(candidate["path"] == other_s["path"] for candidate in matched_plan["subtitle_candidates"]) is False


def test_cleanup_pre_attempt_failure_resets_and_failed_cleanup_can_repreview(world):
    task = world.create()
    world.finish_download(task, ("Feature.mkv", "extra.txt"))
    world.run()
    preview = world.downloads.cleanup(task["id"], {"action": "preview"})
    assert preview["paths"] == [task["task_dir"] + "/extra.txt"]
    world.downloads.cleanup(task["id"], {"action": "confirm", "paths": preview["paths"]})
    # Mutate extra.txt before cleanup runs -> CLEANUP_CHANGED clears pending_action.
    world.cloud.nodes[task["task_dir"] + "/extra.txt"]["size"] = 999
    world.worker.tick()
    after_changed = world.downloads.get(task["id"])
    assert after_changed["pending_action"] is None and after_changed["cleanup_status"] == "pending"

    preview2 = world.downloads.cleanup(task["id"], {"action": "preview"})
    world.downloads.cleanup(task["id"], {"action": "confirm", "paths": preview2["paths"]})
    world.cloud.identity = "changed-mount"
    world.worker.tick()
    failed = world.downloads.get(task["id"])
    assert failed["cleanup_status"] == "failed" and failed["pending_action"] == "cleanup"
    assert not any(step["attempts"] for step in failed["operations"])
    world.cloud.identity = "cloud-account-mount-A"
    repreview = world.downloads.cleanup(task["id"], {"action": "preview"})
    world.downloads.cleanup(task["id"], {"action": "confirm", "paths": repreview["paths"]})
    world.run()
    assert world.downloads.get(task["id"])["cleanup_status"] == "cleaned"


def test_submission_unknown_skip_requires_confirm_unknown(world):
    task = world.create()
    world.cloud.failure = ("submit", "TIMEOUT", True)
    world.worker.tick()  # mkdir -> submit fails with uncertain=True -> submission_unknown
    unknown = world.downloads.get(task["id"])
    assert unknown["state"] == "submission_unknown"
    with pytest.raises(AppError) as error:
        world.downloads.skip(task["id"])
    assert error.value.code == "SKIP_UNAVAILABLE"
    skipped = world.downloads.skip(task["id"], {"confirm_unknown": True})
    assert skipped["state"] == "skipped"


def test_stalled_retry_resets_stagnant_seconds_before_next_poll(world):
    world.settings.config["stalled_minutes"] = 1
    task = world.create()
    world.worker.tick()  # dir_ready
    world.worker.tick()  # downloading
    world.clock.value += 10
    world.worker.tick()  # establish progress at 0
    for _ in range(6):
        world.clock.value += 10
        world.worker.tick()
    stalled = world.downloads.get(task["id"])
    assert stalled["state"] == "failed" and stalled["error"]["code"] == "DOWNLOAD_STALLED"
    retried = world.downloads.retry(task["id"])
    assert retried["state"] == "downloading"
    stored = world.store.get("tasks", task["id"])
    assert stored["stagnant_seconds"] == 0 and stored["last_poll_at"] is None
    world.clock.value += 10
    world.worker.tick()
    after_poll = world.downloads.get(task["id"])
    assert after_poll["state"] == "downloading"
