from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit


_SOURCE_ROOT = Path(__file__).resolve().parents[2]
PROJECT_ROOT = (_SOURCE_ROOT if (_SOURCE_ROOT / "backend" / "piktidy_v2").is_dir()
                else Path.cwd().resolve())
LEGACY_ROOT = PROJECT_ROOT.parent / "PikTidy"


def writable_path(path: Path) -> Path:
    path = path.resolve()
    if path == LEGACY_ROOT.resolve() or path.is_relative_to(LEGACY_ROOT.resolve()):
        raise RuntimeError("PikTidy v2 cannot write into the original PikTidy directory.")
    return path


@dataclass
class Config:
    data_dir: Path = field(default_factory=lambda: PROJECT_ROOT / ".piktidy" / "data")
    key_file: Path = field(default_factory=lambda: PROJECT_ROOT / ".piktidy" / "keys" / "master.key")
    web_dir: Path = field(default_factory=lambda: PROJECT_ROOT / "web" / "dist")
    public_origin: str | None = None
    allowed_hosts: tuple[str, ...] = ("127.0.0.1", "localhost", "::1")
    worker_enabled: bool = True
    local_mode: bool = True
    trusted_proxies: str = ""

    def __post_init__(self):
        self.data_dir = writable_path(Path(self.data_dir))
        self.key_file = writable_path(Path(self.key_file))
        self.web_dir = Path(self.web_dir).resolve()

    @property
    def database(self):
        return self.data_dir / "piktidy-v2.sqlite3"

    @property
    def secure_cookie(self):
        return bool(self.public_origin and self.public_origin.startswith("https://"))

    @classmethod
    def from_env(cls):
        directory = writable_path(Path(os.getenv("PIKTIDY_HOME", PROJECT_ROOT / ".piktidy")))
        origin = os.getenv("PIKTIDY_PUBLIC_ORIGIN", "").rstrip("/") or None
        hosts = tuple(x.strip() for x in os.getenv("PIKTIDY_ALLOWED_HOSTS", "127.0.0.1,localhost,::1").split(",") if x.strip())
        if not hosts or any("*" in x for x in hosts):
            raise RuntimeError("Set explicit PIKTIDY_ALLOWED_HOSTS host names.")
        if origin:
            parsed = urlsplit(origin)
            if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username
                    or parsed.path or parsed.query or parsed.fragment):
                raise RuntimeError("PIKTIDY_PUBLIC_ORIGIN must be a site origin, such as https://tidy.example.com.")
            if parsed.scheme != "https" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
                raise RuntimeError("Remote access requires an HTTPS public origin.")
            hosts = tuple(dict.fromkeys((*hosts, parsed.hostname)))
        trusted = os.getenv("PIKTIDY_TRUSTED_PROXIES", "")
        if "*" in trusted:
            raise RuntimeError("Trusted proxy addresses must be explicit.")
        return cls(
            data_dir=Path(os.getenv("PIKTIDY_DATA_DIR", directory / "data")),
            key_file=Path(os.getenv("PIKTIDY_KEY_FILE", directory / "keys" / "master.key")),
            web_dir=Path(os.getenv("PIKTIDY_WEB_DIR", PROJECT_ROOT / "web" / "dist")),
            public_origin=origin, allowed_hosts=hosts,
            worker_enabled=os.getenv("PIKTIDY_WORKER_ENABLED", "1") != "0",
            local_mode=not origin and os.getenv("PIKTIDY_REQUIRE_LOGIN", "0") != "1",
            trusted_proxies=trusted,
        )
