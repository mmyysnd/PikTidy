"""Owned real subprocess regressions using a synthetic local controller.

No personal nodes, paid API calls, system proxy changes or network downloads.
The parent-death test uses TerminateProcess/Stop-Process on Windows and SIGKILL
on Linux, then checks that the owned child exits and an unrelated child survives.
"""
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid
import zipfile

import httpx
import pytest

from piktidy_v2.config import LEGACY_ROOT
from piktidy_v2.errors import AppError
from piktidy_v2 import mihomo
from piktidy_v2.mihomo import Asset, MihomoCore, official_asset
from piktidy_v2.proxy_nodes import node_id
from piktidy_v2.proxy import ProxyManager
from piktidy_v2.store import Store, Vault


NODE = {"name": "中文节点", "type": "socks5", "server": "relay.example", "port": 1080, "username": "fixture-user", "password": "fixture-password"}
SECOND = {**NODE, "name": "另一个节点", "server": "second.example"}
HIDDEN = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}

FAKE_CORE = r'''
import json, socket, sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

config = json.loads(Path(sys.argv[sys.argv.index("-f") + 1]).read_text(encoding="utf-8"))
nodes = {item["name"]: item for item in config["proxies"]}
if "-t" in sys.argv:
    if any(item["server"] == "config-fail.invalid" for item in nodes.values()):
        print("fixture-password is a deliberately private core diagnostic", file=sys.stderr)
        sys.exit(2)
    sys.exit(0)
if any(item["server"] == "start-fail.invalid" for item in nodes.values()):
    sys.exit(3)
selected = next(iter(nodes))

class Controller(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass
    def authenticate(self):
        return self.headers.get("Authorization") == "Bearer " + config["secret"]
    def output(self, code, value=None):
        body = json.dumps(value).encode() if value is not None else b""
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def do_GET(self):
        if not self.authenticate():
            self.output(401)
        elif self.path == "/version":
            self.output(200, {"version": "v1.19.34-test"})
        elif self.path == "/proxies/PikTidy":
            self.output(200, {"now": selected, "all": list(nodes)})
        else:
            self.output(404)
    def do_PUT(self):
        global selected
        if not self.authenticate():
            self.output(401)
            return
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        name = body.get("name")
        if name not in nodes:
            self.output(400)
        else:
            if nodes[name]["server"] != "reject-selection.invalid":
                selected = name
            self.output(204)

listener = socket.socket()
listener.bind(("127.0.0.1", config["mixed-port"]))
listener.listen()
server = ThreadingHTTPServer(("127.0.0.1", int(config["external-controller"].rsplit(":", 1)[1])), Controller)
server.serve_forever(poll_interval=0.05)
'''


@pytest.fixture
def fake_binary(tmp_path):
    path = tmp_path / "fake_core.py"
    path.write_text(FAKE_CORE, encoding="utf-8")
    return [sys.executable, str(path)]


def wait_until(predicate, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    assert predicate(), "owned process did not reach the expected state"


def alive(pid):
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes as w
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes, kernel.OpenProcess.restype = [w.DWORD, w.BOOL, w.DWORD], w.HANDLE
        kernel.WaitForSingleObject.argtypes, kernel.WaitForSingleObject.restype = [w.HANDLE, w.DWORD], w.DWORD
        kernel.CloseHandle.argtypes = [w.HANDLE]
        handle = kernel.OpenProcess(0x100000, False, pid)
        if not handle:
            return False
        try:
            return kernel.WaitForSingleObject(handle, 0) == 258
        finally:
            kernel.CloseHandle(handle)
    try:
        status = Path(f"/proc/{pid}/stat")
        if status.exists() and status.read_text().rsplit(") ", 1)[1].split()[0] == "Z":
            return False
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


@pytest.mark.parametrize("system,machine,name", [
    ("Windows", "AMD64", "mihomo-windows-amd64-compatible-v1.19.34.zip"),
    ("Windows", "ARM64", "mihomo-windows-arm64-v1.19.34.zip"),
    ("Linux", "x86_64", "mihomo-linux-amd64-compatible-v1.19.34.gz"),
    ("Linux", "aarch64", "mihomo-linux-arm64-v1.19.34.gz"),
])
def test_fixed_official_asset_platforms(system, machine, name):
    asset = official_asset(system, machine)
    assert asset.name == name and len(asset.sha256) == 64


def test_constructor_is_lazy_and_original_directory_is_forbidden(tmp_path, monkeypatch):
    def forbidden(*args):
        raise AssertionError("a constructor must not download")
    monkeypatch.setattr(mihomo, "_download_asset", forbidden)
    core = MihomoCore(tmp_path / "unused")
    assert not core.running and core.version is None and not core.directory.exists()
    core.close()
    with pytest.raises(RuntimeError):
        MihomoCore(LEGACY_ROOT / "core")


def test_cached_binary_is_verified_and_corruption_is_reinstalled(tmp_path, monkeypatch):
    content = gzip.compress(b"fixture binary content")
    asset = Asset("fixture.gz", hashlib.sha256(content).hexdigest())
    monkeypatch.setitem(mihomo.ASSETS, ("linux", "amd64"), asset)
    monkeypatch.setattr(mihomo, "_platform", lambda *args: ("linux", "amd64"))
    downloads = []
    def download(actual, path, proxy):
        assert actual == asset and proxy == "http://bootstrap.example:18080"
        downloads.append(path)
        path.write_bytes(content)
    monkeypatch.setattr(mihomo, "_download_asset", download)
    core = MihomoCore(tmp_path, bootstrap_proxy="http://bootstrap.example:18080")
    path = Path(core._ensure_binary()[0])
    assert path.read_bytes() == b"fixture binary content"
    assert core._ensure_binary() == [str(path)] and len(downloads) == 1
    path.write_bytes(b"corrupted binary")
    assert core._ensure_binary() == [str(path)] and len(downloads) == 2
    assert path.read_bytes() == b"fixture binary content"
    assert sorted(item.name for item in path.parent.iterdir()) == [path.name, path.name + ".json"]
    core.close()


def test_download_uses_explicit_proxy_trusted_redirects_and_digest(tmp_path, monkeypatch):
    content = gzip.compress(b"fixture binary")
    asset = Asset("fixture.gz", hashlib.sha256(content).hexdigest())
    captured, visited = [], []
    real = httpx.Client
    def handler(request):
        visited.append(request.url.host)
        if request.url.host == "github.com":
            return httpx.Response(302, headers={"location": "https://release-assets.githubusercontent.com/fixture.gz?signature=fixture"})
        return httpx.Response(200, content=content)
    def client(**kwargs):
        captured.append(kwargs.pop("proxy", None))
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
        return real(**kwargs, transport=httpx.MockTransport(handler))
    monkeypatch.setenv("HTTPS_PROXY", "http://environment.invalid:1234")
    monkeypatch.setattr(httpx, "Client", client)
    destination = tmp_path / "download"
    mihomo._download_asset(asset, destination, "socks5h://bootstrap.example:1080")
    assert destination.read_bytes() == content
    assert captured == ["socks5h://bootstrap.example:1080"] and visited == ["github.com", "release-assets.githubusercontent.com"]


def test_failed_download_has_no_direct_fallback(tmp_path, monkeypatch):
    attempts = []
    real = httpx.Client
    def client(**kwargs):
        attempts.append(kwargs.pop("proxy", None))
        def handler(request):
            raise httpx.ProxyError("a private endpoint diagnostic")
        return real(**kwargs, transport=httpx.MockTransport(handler))
    monkeypatch.setattr(httpx, "Client", client)
    with pytest.raises(AppError) as error:
        mihomo._download_asset(official_asset("Windows", "AMD64"), tmp_path / "download", "http://bootstrap.example:1080")
    assert attempts == ["http://bootstrap.example:1080"]
    assert "private endpoint" not in str(error.value)


def test_checksum_and_archive_path_failures_do_not_install_any_file(tmp_path):
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w") as zipped:
        zipped.writestr("../outside.exe", b"fixture executable")
    compressed = payload.getvalue()
    archive, target = tmp_path / "archive", tmp_path / "binary"
    archive.write_bytes(compressed)
    with pytest.raises(AppError) as mismatch:
        mihomo._extract_asset(Asset("fixture.zip", "0" * 64), archive, target)
    assert mismatch.value.code == "PROXY_CORE_CHECKSUM" and not target.exists()
    with pytest.raises(AppError) as traversal:
        mihomo._extract_asset(Asset("fixture.zip", hashlib.sha256(compressed).hexdigest()), archive, target)
    assert traversal.value.code == "PROXY_CORE_ARCHIVE" and not target.exists()
    assert not (tmp_path.parent / "outside.exe").exists()


def test_generated_config_and_selection_use_owned_local_controller(tmp_path, fake_binary):
    core = MihomoCore(tmp_path / "owned", direct_hosts=["host.docker.internal", "192.168.20.2"], binary=fake_binary)
    try:
        endpoint = core.start([NODE, SECOND], node_id(SECOND))
        state = core._state
        assert core.running and core.version == "v1.19.34-test"
        assert endpoint.startswith("http://127.0.0.1:") and endpoint != state.controller
        configuration = json.loads((state.directory / "config.json").read_text(encoding="utf-8"))
        assert [item["name"] for item in configuration["proxies"]] == ["piktidy-" + node_id(item) for item in (NODE, SECOND)]
        assert configuration["allow-lan"] is False and configuration["bind-address"] == "127.0.0.1"
        assert configuration["tun"]["enable"] is False and not configuration["profile"]["store-selected"]
        assert configuration["rules"] == ["DOMAIN,localhost,DIRECT", "IP-CIDR,127.0.0.0/8,DIRECT,no-resolve", "IP-CIDR6,::1/128,DIRECT,no-resolve",
                                           "DOMAIN,host.docker.internal,DIRECT", "DOMAIN,gateway.docker.internal,DIRECT",
                                           "IP-CIDR,192.168.20.2/32,DIRECT,no-resolve", "MATCH,PikTidy"]
        assert configuration["proxy-groups"] == [{"name": "PikTidy", "type": "select", "proxies": list(state.names.values())}]
        assert core._request(state, "GET", "/proxies/PikTidy")["now"] == "piktidy-" + node_id(SECOND)
        with httpx.Client(trust_env=False) as client:
            assert client.get(state.controller + "/version").status_code == 401
        core.select(node_id(NODE))
        assert core._request(state, "GET", "/proxies/PikTidy")["now"] == "piktidy-" + node_id(NODE)
        child, runtime = state.core_pid, state.directory
    finally:
        core.close()
    assert not core.running and not runtime.exists()
    wait_until(lambda: not alive(child))


@pytest.mark.parametrize("failure", ["config-fail.invalid", "start-fail.invalid", "reject-selection.invalid"])
def test_failed_candidate_keeps_previous_core_and_hides_diagnostics(tmp_path, fake_binary, failure):
    core = MihomoCore(tmp_path / "owned", binary=fake_binary)
    try:
        previous_endpoint = core.start([NODE], node_id(NODE))
        previous = core._state
        failing = {**NODE, "server": failure}
        candidates = [NODE, failing] if failure == "reject-selection.invalid" else [failing]
        with pytest.raises(AppError) as error:
            core.start(candidates, node_id(failing))
        assert "fixture-password" not in json.dumps(error.value.public())
        assert core.running and core._state is previous and core._state.endpoint == previous_endpoint
        assert core._request(previous, "GET", "/proxies/PikTidy")["now"] == "piktidy-" + node_id(NODE)
        assert list((core.directory / "run").iterdir()) == [previous.directory]
    finally:
        core.close()


def test_successful_replacement_closes_only_previous_owned_core(tmp_path, fake_binary):
    core = MihomoCore(tmp_path / "owned", binary=fake_binary)
    try:
        old_endpoint = core.start([NODE], node_id(NODE))
        previous = core._state
        endpoint = core.start([SECOND], node_id(SECOND))
        assert endpoint != old_endpoint and core._state is not previous and core.running
        assert not previous.directory.exists()
        wait_until(lambda: not alive(previous.core_pid))
    finally:
        core.close()


def test_selection_readback_failure_restores_current_selection(tmp_path, fake_binary):
    failing = {**SECOND, "server": "reject-selection.invalid"}
    core = MihomoCore(tmp_path / "owned", binary=fake_binary)
    try:
        core.start([NODE, failing], node_id(NODE))
        previous = core._state
        with pytest.raises(AppError) as error:
            core.select(node_id(failing))
        assert error.value.code == "PROXY_CORE_SELECTION" and core.running and core._state is previous
        assert previous.selected == node_id(NODE)
        assert core._request(previous, "GET", "/proxies/PikTidy")["now"] == "piktidy-" + node_id(NODE)
    finally:
        core.close()


def test_forced_parent_death_kills_owned_core_and_preserves_unrelated_process(tmp_path, fake_binary):
    marker = tmp_path / "parent-ready.json"
    node_path = tmp_path / "synthetic-node.json"
    node_path.write_text(json.dumps(NODE), encoding="utf-8")
    source = """import json, os, sys, time
from pathlib import Path
from piktidy_v2.mihomo import MihomoCore
from piktidy_v2.proxy_nodes import node_id
node = json.loads(Path(sys.argv[4]).read_text(encoding="utf-8"))
core = MihomoCore(sys.argv[1], binary=[sys.executable, sys.argv[2]])
core.start([node], node_id(node))
state = core._state
Path(sys.argv[3]).write_text(json.dumps({"parent": os.getpid(), "core": state.core_pid, "guardian": state.guardian.pid, "runtime": str(state.directory)}))
time.sleep(60)
"""
    parent = subprocess.Popen([sys.executable, "-c", source, str(tmp_path / "owned"), fake_binary[1], str(marker), str(node_path)],
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **HIDDEN)
    unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **HIDDEN)
    try:
        wait_until(marker.exists, 15)
        owned = json.loads(marker.read_text())
        assert alive(owned["core"]) and alive(owned["guardian"]) and unrelated.poll() is None
        if os.name == "nt":
            subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", f"Stop-Process -Id {owned['parent']} -Force"],
                           check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **HIDDEN)
        else:
            parent.kill()
        parent.wait(timeout=5)
        wait_until(lambda: not alive(owned["core"]) and not alive(owned["guardian"]) and not Path(owned["runtime"]).exists())
        assert unrelated.poll() is None
    finally:
        for process in (parent, unrelated):
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)


@pytest.mark.parametrize("crash_phase", ["validation", "running"])
def test_startup_cleans_secret_config_after_crash_in_either_launch_gap(tmp_path, fake_binary, crash_phase):
    manager_directory = tmp_path / "manager"
    owned = manager_directory / "proxy"
    node_file = tmp_path / "synthetic-node.json"
    node_file.write_text(json.dumps(NODE), encoding="utf-8")
    source = """import json, os, sys
from pathlib import Path
from piktidy_v2.mihomo import MihomoCore
from piktidy_v2.proxy_nodes import node_id
class CrashGap(MihomoCore):
    def _launch(self, directory, command, *, cleanup):
        if cleanup == (sys.argv[4] == "running"):
            os._exit(91)
        return super()._launch(directory, command, cleanup=cleanup)
node = json.loads(Path(sys.argv[3]).read_text(encoding="utf-8"))
core = CrashGap(sys.argv[1], binary=[sys.executable, sys.argv[2]])
core.start([node], node_id(node))
"""
    parent = subprocess.Popen([sys.executable, "-c", source, str(owned), fake_binary[1], str(node_file), crash_phase],
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **HIDDEN)
    parent.wait(timeout=15)
    assert parent.returncode == 91
    orphans = list((owned / "run").iterdir())
    assert len(orphans) == 1 and (orphans[0] / "config.json").is_file()
    owner = json.loads((orphans[0] / "owner.json").read_text())
    assert type(owner["pid"]) is int and type(owner["stamp"]) is int
    # Venv Windows launchers and the service interpreter can have different
    # PIDs. The owner is the actual interpreter, and it must have exited.
    assert mihomo._process_stamp(owner["pid"]) is None
    # This is the real startup hook. Proxy is off and no core needs starting.
    store = Store(manager_directory / "data.sqlite3")
    vault = Vault(manager_directory / "key")
    manager = ProxyManager(store, vault, manager_directory)
    manager.start()
    assert not orphans[0].exists() and manager.core is None and manager.public(ensure=False)["mode"] == "off"
    manager.close()
    core = MihomoCore(owned, binary=fake_binary)
    try:
        core.start([NODE], node_id(NODE))
        assert core.running
    finally:
        core.close()


def test_orphan_cleanup_keeps_live_core_and_ignores_other_directories(tmp_path, fake_binary):
    core = MihomoCore(tmp_path / "owned", binary=fake_binary)
    try:
        core.start([NODE], node_id(NODE))
        state = core._state
        root = core.directory / "run"
        reused = root / uuid.uuid4().hex
        reused.mkdir()
        (reused / "owner.json").write_text(json.dumps({"pid": os.getpid(), "stamp": mihomo._parent_stamp() - 1}))
        (reused / "config.json").write_text("fixture secret")
        unowned = root / uuid.uuid4().hex
        unowned.mkdir()
        (unowned / "config.json").write_text("fixture legacy config")
        old_live = root / uuid.uuid4().hex
        old_live.mkdir()
        (old_live / "ownership.json").write_text(json.dumps({"parent": os.getpid(), "parent_stamp": mihomo._parent_stamp()}))
        foreign = root / "other-user-files"
        foreign.mkdir()
        assert MihomoCore.cleanup_orphans(core.directory) == 2
        assert core.running and state.directory.exists() and old_live.exists() and foreign.exists()
        assert not reused.exists() and not unowned.exists()
        assert core._request(state, "GET", "/proxies/PikTidy")["now"] == "piktidy-" + node_id(NODE)
    finally:
        core.close()


def test_orphan_cleanup_keeps_owner_when_process_access_is_unknown(tmp_path, monkeypatch):
    root = tmp_path / "run"
    orphan = root / uuid.uuid4().hex
    orphan.mkdir(parents=True)
    (orphan / "owner.json").write_text(json.dumps({"pid": 321, "stamp": 456}))
    (orphan / "config.json").write_text("fixture private config")
    monkeypatch.setattr(mihomo, "_process_stamp", lambda pid: mihomo._UNKNOWN_PROCESS)
    assert MihomoCore.cleanup_orphans(tmp_path) == 0 and orphan.exists()
    with pytest.raises(RuntimeError):
        MihomoCore.cleanup_orphans(LEGACY_ROOT)


def test_closed_core_is_released_after_atexit_unregister(tmp_path, fake_binary):
    import gc
    import weakref
    core = MihomoCore(tmp_path / "owned", binary=fake_binary)
    core.start([NODE], node_id(NODE))
    reference = weakref.ref(core)
    core.close()
    del core
    gc.collect()
    assert reference() is None
