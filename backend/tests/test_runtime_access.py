"""Validate the delivered service lifecycle and the two real access modes."""

import threading

import pytest
from fastapi.testclient import TestClient

from piktidy_v2.app import Runtime, create_app
from piktidy_v2.config import Config, LEGACY_ROOT
from piktidy_v2.migration import import_legacy

from test_app_subscriptions import ReleasesStub, SearchStub, runtime_at
from test_integrations import cloud_factory


def test_same_personal_data_has_one_service_even_when_background_is_disabled(tmp_path):
    first, server, *_ = runtime_at(tmp_path)
    first.start()
    first.start()
    second = Runtime(first.config, openlist_factory=cloud_factory(server), search=SearchStub(), releases=ReleasesStub())
    try:
        with pytest.raises(RuntimeError, match="already running"):
            second.start()
    finally:
        second.close()
        first.close()
    restarted = Runtime(first.config, openlist_factory=cloud_factory(server), search=SearchStub(), releases=ReleasesStub())
    try:
        restarted.start()
        assert restarted.settings.public()["ready"]
    finally:
        restarted.close()
    assert not server.writes


def test_import_cannot_run_alongside_an_existing_service_or_touch_its_snapshot(tmp_path):
    first, server, *_ = runtime_at(tmp_path)
    first.start()
    second = Runtime(first.config, openlist_factory=cloud_factory(server), search=SearchStub(), releases=ReleasesStub())
    before = first.settings.public()
    try:
        with pytest.raises(RuntimeError, match="already running"):
            import_legacy(second, tmp_path / "old-reference")
        assert not (first.config.data_dir / "import").exists()
        assert first.settings.public() == before
        assert not server.writes
    finally:
        second.close()
        first.close()


def test_close_retains_instance_lock_while_an_operation_thread_is_still_running(tmp_path):
    first, server, *_ = runtime_at(tmp_path)
    first.start()
    operation_finished = threading.Event()
    first.subtitle_thread = threading.Thread(target=operation_finished.wait, daemon=True)
    first.subtitle_thread.start()
    second = Runtime(first.config, openlist_factory=cloud_factory(server), search=SearchStub(), releases=ReleasesStub())
    try:
        first.close()
        assert first.subtitle_thread.is_alive()
        with pytest.raises(RuntimeError, match="already running"):
            second.start()
        operation_finished.set()
        first.subtitle_thread.join(timeout=1)
        first.close()
        second.start()
    finally:
        operation_finished.set()
        first.close()
        second.close()
    assert not server.writes


def test_local_password_changes_preserve_the_local_session_without_current_password(tmp_path):
    runtime, server, *_ = runtime_at(tmp_path)
    with TestClient(create_app(runtime=runtime), base_url="http://127.0.0.1:8090") as client:
        original = client.get("/api/session").json()
        client.headers["X-CSRF-Token"] = original["csrf_token"]
        assert client.post("/api/password", json={"new_password": "local-access-first"}).status_code == 200
        assert client.post("/api/password", json={"new_password": "local-access-next"}).status_code == 200
        session = client.get("/api/session").json()
        assert session["authenticated"] and session["local_mode"] and session["password_configured"]
        assert session["csrf_token"] == original["csrf_token"]
        assert client.get("/api/settings").status_code == 200
    assert not server.writes


def test_remote_access_requires_password_and_only_successful_change_revokes_session(tmp_path):
    runtime, server, *_ = runtime_at(tmp_path)
    runtime.config.local_mode = False
    runtime.config.public_origin = "https://tidy.test"
    runtime.config.allowed_hosts = ("tidy.test",)
    runtime.auth.change_password(None, "remote-access-first", local_allowed=True)
    with TestClient(create_app(runtime=runtime), base_url="https://tidy.test") as client:
        assert not client.get("/api/session").json()["authenticated"]
        assert client.get("/api/settings").status_code == 401
        response = client.post("/api/login", json={"password": "remote-access-first"})
        assert response.status_code == 200 and not response.json()["local_mode"]
        cookie = response.headers["set-cookie"].lower()
        assert "secure" in cookie and "httponly" in cookie and "samesite=strict" in cookie
        client.headers["X-CSRF-Token"] = response.json()["csrf_token"]
        denied = client.post("/api/password", json={"current_password": "incorrect", "new_password": "remote-access-next"})
        assert denied.status_code == 401 and denied.json()["code"] == "WRONG_PASSWORD"
        assert client.get("/api/settings").status_code == 200
        changed = client.post("/api/password", json={"current_password": "remote-access-first", "new_password": "remote-access-next"})
        assert changed.status_code == 200
        assert client.get("/api/settings").status_code == 401
        assert client.post("/api/login", json={"password": "remote-access-first"}).status_code == 401
        response = client.post("/api/login", json={"password": "remote-access-next"})
        assert response.status_code == 200
        client.headers["X-CSRF-Token"] = response.json()["csrf_token"]
        assert client.patch("/api/settings", json={"keep_subtitles": False}).status_code == 200
    assert not server.writes


def test_original_directory_cannot_be_selected_for_new_data_or_keys(tmp_path):
    with pytest.raises(RuntimeError, match="original PikTidy"):
        Config(data_dir=LEGACY_ROOT / ".piktidy/data", key_file=tmp_path / "key")
    with pytest.raises(RuntimeError, match="original PikTidy"):
        Config(data_dir=tmp_path / "data", key_file=LEGACY_ROOT / ".piktidy/keys/new.key")
