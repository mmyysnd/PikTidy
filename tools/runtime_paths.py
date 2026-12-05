"""Resolve launcher paths before any file operation, including junction targets."""

import sys
from pathlib import Path


workspace = Path(__file__).resolve().parents[1]
legacy = (workspace.parent / "PikTidy").resolve()


def checked(path):
    resolved = Path(path).resolve()
    if resolved == legacy or resolved.is_relative_to(legacy):
        raise ValueError("The original PikTidy directory is read-only. Choose an independent path.")
    return resolved


try:
    directory = checked(sys.argv[1])
    for path in (directory / "data", directory / "keys", directory / "keys/master.key",
                 directory / "logs", directory / "logs/server.log", directory / "logs/server-error.log",
                 directory / "running.json", workspace / ".venv", workspace / "web/node_modules",
                 workspace / "web/dist"):
        checked(path)
    print(directory)
except (ValueError, OSError, IndexError) as error:
    print(str(error), file=sys.stderr)
    raise SystemExit(1)
