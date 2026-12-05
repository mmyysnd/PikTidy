"""Bundle the same checksum-verified official core in a Linux container image."""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from piktidy_v2.mihomo import VERSION, MihomoCore


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--destination", type=Path, default=Path("/usr/local/bin/mihomo"))
    args = parser.parse_args()
    if os.name == "nt":
        raise SystemExit("This build helper is for the Linux container image.")
    with tempfile.TemporaryDirectory(prefix="piktidy-mihomo-") as cache:
        core = MihomoCore(cache, bootstrap_proxy=os.getenv("HTTPS_PROXY") or os.getenv("HTTP_PROXY"))
        binary = core._ensure_binary()[0]
        result = subprocess.run([binary, "-v"], capture_output=True, text=True, timeout=10, check=True)
        if VERSION not in result.stdout:
            raise SystemExit("The bundled core version does not match the pinned release.")
        args.destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(binary, args.destination)
        args.destination.chmod(0o755)
        core.close()
    print(f"Bundled official Mihomo {VERSION}.")


if __name__ == "__main__":
    main()
