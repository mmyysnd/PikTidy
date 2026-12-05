"""Pinned Mihomo installer and application-owned loopback proxy processes.

The generated configuration is private and temporary. The core never changes
the system proxy, enables TUN, imports subscription rules or joins other cores.
A small guardian owns each process, including configuration validation, so a
forcibly terminated Python service cannot leave a proxy process behind.
"""
from __future__ import annotations

import atexit
import copy
import ctypes
import gzip
import hashlib
import ipaddress
import json
import os
import platform
import re
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
import uuid
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

import httpx

from .config import writable_path
from .errors import AppError
from .integrations.transport import proxy_url
from .proxy_nodes import MAX_NODES, node_id, validate_proxy


VERSION = "v1.19.34"
RELEASE_URL = f"https://github.com/MetaCubeX/mihomo/releases/download/{VERSION}/"
MAX_ARCHIVE = 64 * 1024**2
MAX_BINARY = 128 * 1024**2
VALIDATE_TIMEOUT = 20
START_TIMEOUT = 12
GROUP = "PikTidy"


@dataclass(frozen=True)
class Asset:
    name: str
    sha256: str


ASSETS = {
    ("windows", "amd64"): Asset("mihomo-windows-amd64-compatible-v1.19.34.zip", "cd6738d4648cc1a5f48049a1343b697ab510889d648f045c5c780fc1ab443a79"),
    ("windows", "arm64"): Asset("mihomo-windows-arm64-v1.19.34.zip", "076cb04a21377675bcf009b8d1dd83006ce2464aa537e37bce1faf6d3504f554"),
    ("linux", "amd64"): Asset("mihomo-linux-amd64-compatible-v1.19.34.gz", "2763f5b414527f7baf6dc57e3f82f3ab561eedf34bfd7c2f2cde1f7e592efe06"),
    ("linux", "arm64"): Asset("mihomo-linux-arm64-v1.19.34.gz", "daaf78a6240a282cdfd75bcbf98fe321f6bd52765cc29e79f344191198f0b50f"),
}


def _platform(system=None, machine=None):
    system = (system or platform.system()).lower()
    architecture = (machine or platform.machine()).lower()
    architecture = {"x86_64": "amd64", "x64": "amd64", "aarch64": "arm64"}.get(architecture, architecture)
    if (system, architecture) not in ASSETS:
        raise AppError("PROXY_CORE_PLATFORM", "当前系统暂不支持内置代理核心，请使用 HTTP 或 SOCKS 代理地址。", 422)
    return system, architecture


def official_asset(system=None, machine=None):
    return ASSETS[_platform(system, machine)]


def _digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _private_json(path, value):
    # JSON is valid YAML and avoids serializing arbitrary YAML objects.
    with Path(path).open("w", encoding="utf-8", newline="\n") as output:
        os.chmod(path, 0o600)
        json.dump(value, output, ensure_ascii=False, separators=(",", ":"))


def _download_asset(asset, destination, bootstrap_proxy=None):
    target = RELEASE_URL + asset.name
    allowed = {"github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com", "github-releases.githubusercontent.com"}
    deadline = time.monotonic() + 180
    try:
        with httpx.Client(proxy=proxy_url(bootstrap_proxy), trust_env=False, follow_redirects=False,
                          timeout=httpx.Timeout(35, connect=8), headers={"User-Agent": "PikTidy/2.0", "Accept-Encoding": "identity"}) as client:
            for _ in range(6):
                parsed = urlsplit(target)
                if parsed.scheme != "https" or parsed.hostname not in allowed or parsed.username or parsed.password:
                    raise AppError("PROXY_CORE_DOWNLOAD", "代理核心下载地址不符合官方发布来源。", 502)
                with client.stream("GET", target) as response:
                    if response.status_code in {301, 302, 303, 307, 308}:
                        location = response.headers.get("location")
                        if not location:
                            break
                        target = str(response.url.join(location))
                        continue
                    if response.status_code != 200:
                        break
                    length = response.headers.get("content-length")
                    if length and (not length.isdecimal() or int(length) > MAX_ARCHIVE):
                        raise AppError("PROXY_CORE_DOWNLOAD", "代理核心下载内容异常，请稍后重试。", 502)
                    received = 0
                    with Path(destination).open("wb") as output:
                        os.chmod(destination, 0o600)
                        for chunk in response.iter_bytes(128 * 1024):
                            received += len(chunk)
                            if received > MAX_ARCHIVE or time.monotonic() > deadline:
                                raise AppError("PROXY_CORE_DOWNLOAD", "代理核心下载未完成，请检查网络后重试。", 502, retryable=True)
                            output.write(chunk)
                    if _digest(destination) != asset.sha256:
                        raise AppError("PROXY_CORE_CHECKSUM", "官方代理核心校验失败，未安装这次下载内容。", 502, retryable=True)
                    return
    except (httpx.HTTPError, OSError):
        raise AppError("PROXY_CORE_DOWNLOAD", "代理核心暂时无法下载，请检查网络和代理后重试。", 502, retryable=True) from None
    raise AppError("PROXY_CORE_DOWNLOAD", "代理核心暂时无法下载，请检查网络和代理后重试。", 502, retryable=True)


def _extract_asset(asset, archive, destination):
    """Read one binary; never extract paths supplied by an archive."""
    try:
        if _digest(archive) != asset.sha256:
            raise AppError("PROXY_CORE_CHECKSUM", "官方代理核心校验失败，未安装这次下载内容。", 502)
        if asset.name.endswith(".zip"):
            with zipfile.ZipFile(archive) as zipped:
                entries = zipped.infolist()
                for entry in entries:
                    path = PurePosixPath(entry.filename.replace("\\", "/"))
                    mode = entry.external_attr >> 16
                    if path.is_absolute() or ".." in path.parts or (path.parts and ":" in path.parts[0]) or stat.S_ISLNK(mode):
                        raise ValueError
                binaries = [entry for entry in entries if not entry.is_dir() and entry.filename.lower().endswith(".exe")]
                if len(binaries) != 1 or binaries[0].file_size > MAX_BINARY:
                    raise ValueError
                with zipped.open(binaries[0]) as stream:
                    _copy_binary(stream, destination)
        elif asset.name.endswith(".gz"):
            with gzip.open(archive, "rb") as stream:
                _copy_binary(stream, destination)
        else:
            raise ValueError
        os.chmod(destination, 0o700)
        return _digest(destination)
    except (OSError, ValueError, EOFError, zipfile.BadZipFile, zlib.error):
        Path(destination).unlink(missing_ok=True)
        raise AppError("PROXY_CORE_ARCHIVE", "代理核心安装包无法读取，未替换已安装的核心。", 502) from None


def _copy_binary(stream, destination):
    total = 0
    with Path(destination).open("wb") as output:
        os.chmod(destination, 0o600)
        while chunk := stream.read(128 * 1024):
            total += len(chunk)
            if total > MAX_BINARY:
                raise ValueError
            output.write(chunk)
    if not total:
        raise ValueError


# This helper runs in an isolated Python interpreter. Arguments and ownership
# metadata contain paths and PIDs only; all node credentials stay in config.json.
# Windows JobObject handles are not inherited by the core. Killing the guardian
# closes its job handle, which kills only the process assigned to that job.
_GUARDIAN = r'''
import ctypes, json, os, re, shutil, signal, subprocess, sys, time
from pathlib import Path

runtime, run_root = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve()
stopped = False

def cleanup():
    if runtime.parent == run_root and re.fullmatch(r"[0-9a-f]{32}", runtime.name):
        # Windows may signal a terminated core before releasing its cache mmap.
        for _ in range(30):
            try:
                shutil.rmtree(runtime)
                return
            except FileNotFoundError:
                return
            except OSError:
                time.sleep(0.1)

def status(pid):
    temporary = runtime / "child.pending"
    temporary.write_text(json.dumps({"pid": pid}), encoding="utf-8")
    os.replace(temporary, runtime / "child.json")

def windows(data):
    from ctypes import wintypes as w
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    k.OpenProcess.restype = w.HANDLE
    k.CloseHandle.argtypes = [w.HANDLE]
    k.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
    k.WaitForSingleObject.restype = w.DWORD
    k.GetProcessTimes.argtypes = [w.HANDLE, ctypes.POINTER(w.FILETIME), ctypes.POINTER(w.FILETIME), ctypes.POINTER(w.FILETIME), ctypes.POINTER(w.FILETIME)]
    k.CreateJobObjectW.argtypes = [ctypes.c_void_p, w.LPCWSTR]
    k.CreateJobObjectW.restype = w.HANDLE
    k.SetInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]
    k.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
    class Basic(ctypes.Structure):
        _fields_ = [("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64), ("flags", w.DWORD),
                    ("min_work", ctypes.c_size_t), ("max_work", ctypes.c_size_t), ("active", w.DWORD),
                    ("affinity", ctypes.c_size_t), ("priority", w.DWORD), ("scheduling", w.DWORD)]
    class IO(ctypes.Structure):
        _fields_ = [(name, ctypes.c_uint64) for name in ("read_ops", "write_ops", "other_ops", "read_bytes", "write_bytes", "other_bytes")]
    class Extended(ctypes.Structure):
        _fields_ = [("basic", Basic), ("io", IO), ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
                    ("peak_process", ctypes.c_size_t), ("peak_job", ctypes.c_size_t)]
    parent = k.OpenProcess(0x100000 | 0x1000, False, data["parent"])
    job, proc, parent_dead = None, None, False
    try:
        if not parent:
            parent_dead = True
            return 1, True
        created, exited, kernel, user = w.FILETIME(), w.FILETIME(), w.FILETIME(), w.FILETIME()
        if not k.GetProcessTimes(parent, ctypes.byref(created), ctypes.byref(exited), ctypes.byref(kernel), ctypes.byref(user)):
            return 1, True
        stamp = (created.dwHighDateTime << 32) | created.dwLowDateTime
        if stamp != data["parent_stamp"] or k.WaitForSingleObject(parent, 0) != 258:
            parent_dead = True
            return 1, True
        job = k.CreateJobObjectW(None, None)
        limits = Extended()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not job or not k.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise RuntimeError
        proc = subprocess.Popen(data["command"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                close_fds=True, creationflags=0x08000000 | 0x00000004)
        if not k.AssignProcessToJobObject(job, int(proc._handle)):
            raise RuntimeError
        resume = ctypes.WinDLL("ntdll").NtResumeProcess
        resume.argtypes, resume.restype = [w.HANDLE], ctypes.c_long
        if resume(int(proc._handle)) != 0:
            raise RuntimeError
        status(proc.pid)
        while proc.poll() is None:
            if k.WaitForSingleObject(parent, 150) != 258:
                parent_dead = True
                break
        return (proc.returncode or 0) if not parent_dead else 1, parent_dead
    finally:
        if job:
            k.CloseHandle(job)
        if proc:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
        if parent:
            k.CloseHandle(parent)

def linux(data):
    global stopped
    def stop(*args):
        global stopped
        stopped = True
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    if os.getppid() != data["parent"]:
        return 1, True
    wrapper = """import ctypes, os, signal, sys
libc = ctypes.CDLL(None, use_errno=True)
if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0 or os.getppid() != int(sys.argv[1]):
    sys.exit(97)
os.execv(sys.argv[2], sys.argv[2:])
"""
    proc = subprocess.Popen([sys.executable, "-I", "-c", wrapper, str(os.getpid()), *data["command"]],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
    try:
        status(proc.pid)
        while proc.poll() is None and not stopped and os.getppid() == data["parent"]:
            time.sleep(0.15)
        dead = stopped or os.getppid() != data["parent"]
        return (proc.returncode or 0) if not dead else 1, dead
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)

code, parent_dead, remove = 1, True, True
try:
    data = json.loads((runtime / "ownership.json").read_text(encoding="utf-8"))
    remove = data["cleanup"]
    code, parent_dead = windows(data) if os.name == "nt" else linux(data)
except BaseException:
    code, parent_dead = 1, True
finally:
    if remove or parent_dead:
        cleanup()
sys.exit(0 if code == 0 else 1)
'''


_UNKNOWN_PROCESS = object()


def _process_stamp(pid):
    """Creation identity, None for an exited PID, unknown when access is denied."""
    if os.name != "nt":
        try:
            fields = Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()
            return None if fields[0] == "Z" else int(fields[19])
        except FileNotFoundError:
            return None
        except (OSError, ValueError, IndexError):
            return _UNKNOWN_PROCESS
    from ctypes import wintypes as w
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes, kernel.OpenProcess.restype = [w.DWORD, w.BOOL, w.DWORD], w.HANDLE
    kernel.WaitForSingleObject.argtypes, kernel.WaitForSingleObject.restype = [w.HANDLE, w.DWORD], w.DWORD
    kernel.CloseHandle.argtypes = [w.HANDLE]
    kernel.GetProcessTimes.argtypes = [w.HANDLE, ctypes.POINTER(w.FILETIME), ctypes.POINTER(w.FILETIME), ctypes.POINTER(w.FILETIME), ctypes.POINTER(w.FILETIME)]
    handle = kernel.OpenProcess(0x100000 | 0x1000, False, pid)
    if not handle:
        return _UNKNOWN_PROCESS if ctypes.get_last_error() == 5 else None
    try:
        if kernel.WaitForSingleObject(handle, 0) == 0:
            return None
        created, exited, used, user = w.FILETIME(), w.FILETIME(), w.FILETIME(), w.FILETIME()
        if not kernel.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited), ctypes.byref(used), ctypes.byref(user)):
            return _UNKNOWN_PROCESS
        return (created.dwHighDateTime << 32) | created.dwLowDateTime
    finally:
        kernel.CloseHandle(handle)


def _parent_stamp():
    value = _process_stamp(os.getpid())
    if value is None or value is _UNKNOWN_PROCESS:
        raise OSError("Cannot identify the parent process.")
    return value


def _remove_owned_runtime(directory, root):
    directory, root = writable_path(Path(directory)), writable_path(Path(root))
    if directory.parent != root or not re.fullmatch(r"[0-9a-f]{32}", directory.name):
        raise RuntimeError("Invalid owned proxy runtime directory.")
    for _ in range(30):
        try:
            shutil.rmtree(directory)
            return
        except FileNotFoundError:
            return
        except OSError:
            time.sleep(0.1)


@dataclass
class _Running:
    guardian: subprocess.Popen
    directory: Path
    endpoint: str
    controller: str
    secret: str
    names: dict[str, str]
    selected: str | None = None
    version: str | None = None
    core_pid: int | None = None


class MihomoCore:
    def __init__(self, directory, bootstrap_proxy=None, direct_hosts=None, binary=None):
        self.directory = writable_path(Path(directory))
        self.bootstrap_proxy = proxy_url(bootstrap_proxy)
        self.direct_hosts = tuple(direct_hosts or ())
        self.binary = binary or os.getenv("PIKTIDY_MIHOMO_BINARY")
        self.lock = threading.RLock()
        self._state: _Running | None = None
        self._exit_registered = False

    @classmethod
    def cleanup_orphans(cls, directory):
        """Run once after the service instance lock, including when proxy is off.

        Never call this as a blanket candidate-start cleanup. A live owner is
        retained, including the old working core while another core starts.
        Old unmarked UUID directories belong to this exclusive runtime namespace.
        """
        root = writable_path(Path(directory) / "run")
        if not root.is_dir():
            return 0
        removed = 0
        for entry in list(root.iterdir()):
            if not re.fullmatch(r"[0-9a-f]{32}", entry.name) or entry.is_symlink() or not entry.is_dir():
                continue
            try:
                resolved = writable_path(entry)
            except RuntimeError:
                continue
            if resolved.parent != root:
                continue
            owner = None
            for name in ("owner.json", "ownership.json"):
                try:
                    marker = resolved / name
                    if marker.stat().st_size > 4096:
                        continue
                    value = json.loads(marker.read_text(encoding="utf-8"))
                    pid = value.get("pid", value.get("parent"))
                    stamp = value.get("stamp", value.get("parent_stamp"))
                    if type(pid) is int and pid > 0 and (stamp is None or type(stamp) is int):
                        owner = pid, stamp
                        break
                except (OSError, ValueError, AttributeError, TypeError):
                    continue
            if owner:
                current = _process_stamp(owner[0])
                if current is _UNKNOWN_PROCESS or (current is not None and (owner[1] is None or current == owner[1])):
                    continue
            _remove_owned_runtime(resolved, root)
            if not resolved.exists():
                removed += 1
        return removed

    @property
    def running(self):
        with self.lock:
            return self._state is not None and self._state.guardian.poll() is None

    @property
    def version(self):
        with self.lock:
            return self._state.version if self._state else None

    def _ensure_binary(self):
        with self.lock:
            if self.binary:
                command = list(self.binary) if isinstance(self.binary, (list, tuple)) else [self.binary]
                if not command:
                    raise AppError("PROXY_CORE_BINARY", "代理核心路径无效。", 422)
                executable = Path(command[0]).resolve()
                if not executable.is_file():
                    raise AppError("PROXY_CORE_BINARY", "未找到内置代理核心，请检查安装位置。", 502)
                return [str(executable), *(str(item) for item in command[1:])]
            system, architecture = _platform()
            asset = ASSETS[(system, architecture)]
            directory = writable_path(self.directory / "bin")
            directory.mkdir(parents=True, exist_ok=True)
            path = writable_path(directory / f"mihomo-{VERSION}-{system}-{architecture}{'.exe' if system == 'windows' else ''}")
            manifest = path.with_suffix(path.suffix + ".json")
            try:
                cached = json.loads(manifest.read_text(encoding="utf-8"))
                if (cached.get("asset") == asset.name and cached.get("asset_sha256") == asset.sha256
                        and cached.get("binary_sha256") == _digest(path)):
                    return [str(path)]
            except (OSError, ValueError, TypeError, AttributeError):
                pass
            token = uuid.uuid4().hex
            archive, candidate, metadata = (directory / (token + ending) for ending in (".download", ".binary", ".json"))
            try:
                _download_asset(asset, archive, self.bootstrap_proxy)
                digest = _extract_asset(asset, archive, candidate)
                _private_json(metadata, {"version": VERSION, "asset": asset.name, "asset_sha256": asset.sha256, "binary_sha256": digest})
                os.replace(candidate, path)
                os.replace(metadata, manifest)
            except OSError:
                raise AppError("PROXY_CORE_INSTALL", "无法保存代理核心，请检查新版数据目录的空间和权限。", 502) from None
            finally:
                for temporary in (archive, candidate, metadata):
                    temporary.unlink(missing_ok=True)
            return [str(path)]

    def _rules(self):
        rules = ["DOMAIN,localhost,DIRECT", "IP-CIDR,127.0.0.0/8,DIRECT,no-resolve", "IP-CIDR6,::1/128,DIRECT,no-resolve",
                 "DOMAIN,host.docker.internal,DIRECT", "DOMAIN,gateway.docker.internal,DIRECT"]
        for host in self.direct_hosts:
            if not isinstance(host, str) or not host or len(host) > 253:
                raise AppError("PROXY_LOCAL_HOST", "本机服务地址无效，请检查 MetaTube 地址。", 422)
            host = host.strip("[]").rstrip(".")
            try:
                address = ipaddress.ip_address(host)
                rule = f"{'IP-CIDR6' if address.version == 6 else 'IP-CIDR'},{address}/{address.max_prefixlen},DIRECT,no-resolve"
            except ValueError:
                try:
                    host = host.encode("idna").decode("ascii").lower()
                except UnicodeError:
                    host = ""
                if not re.fullmatch(r"[a-z0-9_-]+(?:\.[a-z0-9_-]+)*", host):
                    raise AppError("PROXY_LOCAL_HOST", "本机服务地址无效，请检查 MetaTube 地址。", 422) from None
                rule = f"DOMAIN,{host},DIRECT"
            if rule not in rules:
                rules.append(rule)
        return [*rules, f"MATCH,{GROUP}"]

    def _launch(self, directory, command, *, cleanup):
        _private_json(directory / "ownership.json", {"command": command, "parent": os.getpid(), "parent_stamp": _parent_stamp(), "cleanup": cleanup})
        # Windows venv python.exe can be a redirector with another PID. The
        # helper needs only stdlib; use the real interpreter to own its job.
        interpreter = getattr(sys, "_base_executable", None) or sys.executable
        return subprocess.Popen([interpreter, "-I", "-c", _GUARDIAN, str(directory), str(self.directory / "run")],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
                                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)

    @staticmethod
    def _stop_process(process):
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)

    def _remove_runtime(self, directory):
        _remove_owned_runtime(directory, self.directory / "run")

    def _stop(self, state):
        if state:
            self._stop_process(state.guardian)
            # Job termination is asynchronous on Windows. Allow the owned core
            # to release its files before removing the private configuration.
            if os.name == "nt" and state.core_pid:
                from ctypes import wintypes as w
                kernel = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel.OpenProcess.argtypes, kernel.OpenProcess.restype = [w.DWORD, w.BOOL, w.DWORD], w.HANDLE
                kernel.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
                kernel.CloseHandle.argtypes = [w.HANDLE]
                handle = kernel.OpenProcess(0x100000, False, state.core_pid)
                if handle:
                    try:
                        kernel.WaitForSingleObject(handle, 3000)
                    finally:
                        kernel.CloseHandle(handle)
            self._remove_runtime(state.directory)

    @staticmethod
    def _request(state, method, path, body=None):
        try:
            with httpx.Client(trust_env=False, follow_redirects=False, timeout=httpx.Timeout(0.8, connect=0.3),
                              headers={"Authorization": "Bearer " + state.secret}) as client:
                with client.stream(method, state.controller + path, json=body) as response:
                    if response.status_code not in {200, 204}:
                        raise ValueError
                    content = bytearray()
                    for chunk in response.iter_bytes():
                        content.extend(chunk)
                        if len(content) > 1024 * 1024:
                            raise ValueError
                    return json.loads(content) if content else {}
        except (httpx.HTTPError, ValueError, UnicodeError):
            raise AppError("PROXY_CORE_CONTROL", "代理核心暂时没有响应，请重新测试连接。", 502, retryable=True) from None

    def _choose(self, state, identifier):
        self._request(state, "PUT", f"/proxies/{GROUP}", {"name": state.names[identifier]})
        selected = self._request(state, "GET", f"/proxies/{GROUP}")
        if not isinstance(selected, dict) or selected.get("now") != state.names[identifier]:
            raise AppError("PROXY_CORE_SELECTION", "节点切换未能确认，请重新选择或测试连接。", 502)

    def start(self, nodes, selected_node_id):
        with self.lock:
            if not isinstance(nodes, (list, tuple)) or not nodes or len(nodes) > MAX_NODES:
                raise AppError("PROXY_NODE_MISSING", "没有可用代理节点，请重新导入节点或订阅。", 422)
            proxies, names = [], {}
            for value in nodes:
                proxy = validate_proxy(copy.deepcopy(value))
                identifier = node_id(proxy)
                if identifier not in names:
                    names[identifier] = "piktidy-" + identifier
                    proxy["name"] = names[identifier]
                    proxies.append(proxy)
            if selected_node_id not in names:
                raise AppError("PROXY_NODE_MISSING", "所选节点已不在订阅中，请重新选择。", 409)
            rules = self._rules()
            command = self._ensure_binary()
            root = writable_path(self.directory / "run")
            root.mkdir(parents=True, exist_ok=True)
            directory = writable_path(root / uuid.uuid4().hex)
            directory.mkdir(mode=0o700)
            if not self._exit_registered:
                atexit.register(self.close)
                self._exit_registered = True
            candidate, reservations = None, []
            try:
                # Write ownership before any node credentials. Startup can clean
                # a crash between config writing and either guardian launch.
                _private_json(directory / "owner.json", {"pid": os.getpid(), "stamp": _parent_stamp()})
                for _ in range(2):
                    reservation = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    reservations.append(reservation)
                    reservation.bind(("127.0.0.1", 0))
                mixed_port, control_port = (item.getsockname()[1] for item in reservations)
                secret = uuid.uuid4().hex + uuid.uuid4().hex
                configuration = {"mixed-port": mixed_port, "allow-lan": False, "bind-address": "127.0.0.1", "ipv6": True,
                                 "external-controller": f"127.0.0.1:{control_port}", "secret": secret, "mode": "rule", "log-level": "silent",
                                 "tun": {"enable": False}, "dns": {"enable": False}, "geo-auto-update": False,
                                 "profile": {"store-selected": False, "store-fake-ip": False}, "proxies": proxies,
                                 "proxy-groups": [{"name": GROUP, "type": "select", "proxies": list(names.values())}], "rules": rules}
                config_path = directory / "config.json"
                _private_json(config_path, configuration)
                arguments = [*command, "-d", str(directory), "-f", str(config_path)]
                validator = self._launch(directory, [*arguments, "-t"], cleanup=False)
                try:
                    validator.wait(timeout=VALIDATE_TIMEOUT)
                except subprocess.TimeoutExpired:
                    self._stop_process(validator)
                    raise AppError("PROXY_CORE_CONFIG", "代理节点配置检查超时，请重新导入节点。", 502) from None
                if validator.returncode != 0:
                    raise AppError("PROXY_CORE_CONFIG", "代理核心无法使用这些节点，请使用有效的 Clash/Mihomo 节点配置。", 422)
                for reservation in reservations:
                    reservation.close()
                reservations.clear()
                process = self._launch(directory, arguments, cleanup=True)
                candidate = _Running(process, directory, f"http://127.0.0.1:{mixed_port}", f"http://127.0.0.1:{control_port}", secret, names)
                deadline = time.monotonic() + START_TIMEOUT
                while process.poll() is None:
                    try:
                        version = self._request(candidate, "GET", "/version")
                        value = version.get("version") if isinstance(version, dict) else None
                        if not isinstance(value, str) or not re.fullmatch(r"v?\d+\.\d+\.\d+(?:[-+][a-zA-Z0-9._-]+)?", value) or len(value) > 100:
                            raise AppError("PROXY_CORE_READY", "代理核心未能完成启动，请重新测试连接。", 502)
                        candidate.version = value
                        break
                    except AppError:
                        if time.monotonic() >= deadline:
                            raise AppError("PROXY_CORE_READY", "代理核心未能完成启动，请重新测试连接。", 502, retryable=True) from None
                        time.sleep(0.1)
                else:
                    raise AppError("PROXY_CORE_READY", "代理核心启动失败，请重新导入节点或检查安装。", 502)
                self._choose(candidate, selected_node_id)
                candidate.selected = selected_node_id
                candidate.core_pid = json.loads((directory / "child.json").read_text(encoding="utf-8"))["pid"]
                previous, self._state = self._state, candidate
                candidate = None
                self._stop(previous)
                return self._state.endpoint
            except (OSError, ValueError, KeyError, TypeError):
                raise AppError("PROXY_CORE_START", "代理核心未能启动，请检查新版数据目录和节点配置。", 502) from None
            finally:
                for reservation in reservations:
                    reservation.close()
                if candidate:
                    self._stop(candidate)
                if self._state is None or self._state.directory != directory:
                    self._remove_runtime(directory)
                if self._state is None:
                    atexit.unregister(self.close)
                    self._exit_registered = False

    def select(self, node_id):
        with self.lock:
            state = self._state
            if not self.running or state is None:
                raise AppError("PROXY_CORE_UNAVAILABLE", "代理核心未启动，请重新测试连接。", 502)
            if node_id not in state.names:
                raise AppError("PROXY_NODE_MISSING", "所选节点已不在订阅中，请重新选择。", 409)
            previous = state.selected
            try:
                self._choose(state, node_id)
            except AppError:
                try:
                    if previous:
                        self._choose(state, previous)
                except AppError:
                    self._state = None
                    self._stop(state)
                raise
            state.selected = node_id

    def close(self):
        with self.lock:
            previous, self._state = self._state, None
            try:
                self._stop(previous)
            finally:
                atexit.unregister(self.close)
                self._exit_registered = False
