"""Record and verify the legacy checkout without writing into it."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path


def scan(root: Path) -> dict[str, dict]:
    files = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.is_symlink():
            stat = path.stat()
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
            files[path.relative_to(root).as_posix()] = {
                "size": stat.st_size,
                "mtime_ns": stat.st_mtime_ns,
                "sha256": digest.hexdigest(),
            }
    return files


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("record", "verify"))
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    args = parser.parse_args()
    source = args.source.resolve()
    manifest = args.manifest.resolve()
    if manifest.is_relative_to(source):
        parser.error("The manifest must be outside the legacy directory.")
    actual = scan(source)
    if args.mode == "record":
        if manifest.exists():
            parser.error("Refusing to replace an existing baseline.")
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(json.dumps({"source": str(source), "files": actual}), encoding="utf-8")
        print(f"Recorded {len(actual)} legacy files; {sum(f['size'] for f in actual.values()):,} bytes.")
        return
    baseline = json.loads(manifest.read_text(encoding="utf-8"))
    if Path(baseline["source"]).resolve() != source:
        parser.error("Source does not match the baseline.")
    expected = baseline["files"]
    changed = sorted(key for key in expected.keys() | actual.keys() if expected.get(key) != actual.get(key))
    if changed:
        print(json.dumps({"changed": changed}, ensure_ascii=False))
        raise SystemExit(1)
    print(f"Verified: all {len(actual)} legacy files retain their content and modification times.")


if __name__ == "__main__":
    main()
