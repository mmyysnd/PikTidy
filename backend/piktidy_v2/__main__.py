from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import webbrowser
from pathlib import Path

import uvicorn

from .app import Runtime, create_app
from .config import Config, LEGACY_ROOT
from .errors import AppError


def main():
    parser = argparse.ArgumentParser(prog="piktidy", description="PikTidy v2 personal cloud workspace")
    subparsers = parser.add_subparsers(dest="command")
    serve = subparsers.add_parser("serve", help="Start the local web workspace")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=int(os.getenv("PIKTIDY_PORT", "8090")))
    serve.add_argument("--open", action="store_true", help="Open the workspace in the default browser")
    serve.add_argument("--no-import", action="store_true", help="Start with new personal data")
    migrate = subparsers.add_parser("import-legacy", help="Import the old personal data through a read-only snapshot")
    migrate.add_argument("source", nargs="?", type=Path, default=LEGACY_ROOT)
    subparsers.add_parser("init-password", aliases=["init-admin"], help="Set a password for remote access")
    subparsers.add_parser("status", help="Show saved data counts")
    args = parser.parse_args()
    if args.command is None:
        args = parser.parse_args(["serve"])
    runtime = None
    try:
        config = Config.from_env()
        if args.command == "serve" and args.host not in {"127.0.0.1", "localhost", "::1"}:
            config.local_mode = False
        runtime = Runtime.open(config)
        if args.command != "status":
            runtime.instance.acquire()
        if args.command == "import-legacy":
            from .migration import import_legacy
            print(json.dumps(import_legacy(runtime, args.source), ensure_ascii=False, indent=2))
            runtime.close()
        elif args.command in {"init-password", "init-admin"}:
            password = getpass.getpass("New access password: ")
            if password != getpass.getpass("Repeat password: "):
                raise AppError("PASSWORD_MISMATCH", "两次密码输入不一致。")
            runtime.auth.change_password(None, password, local_allowed=True)
            print("Access password saved.")
            runtime.close()
        elif args.command == "status":
            print(json.dumps({"version": "2.0.0", "tasks": len(runtime.store.all("tasks")),
                              "subscriptions": len(runtime.store.all("subscriptions")),
                              "updates": len(runtime.store.all("updates")),
                              "ready": runtime.settings.public()["ready"]}, ensure_ascii=False, indent=2))
            runtime.close()
        else:
            if not args.no_import and not runtime.store.get("meta", "legacy_import") and not runtime.store.get("settings", "main"):
                from .migration import import_legacy
                result = import_legacy(runtime, LEGACY_ROOT)
                if result.get("imported"):
                    print(f"Imported {result['tasks']} tasks, {result['subscriptions']} subscriptions and {result['updates']} updates.")
            if not config.local_mode and not runtime.auth.configured():
                raise AppError("PASSWORD_NEEDED", "远程访问前请先运行 piktidy init-password 设置访问密码。")
            url = f"http://{'127.0.0.1' if args.host in {'0.0.0.0', '::'} else args.host}:{args.port}"
            print(f"PikTidy v2: {url}")
            if args.open:
                import threading
                threading.Timer(1.5, lambda: webbrowser.open(url)).start()
            uvicorn.run(create_app(runtime=runtime), host=args.host, port=args.port, workers=1,
                        access_log=False, proxy_headers=bool(config.trusted_proxies),
                        forwarded_allow_ips=config.trusted_proxies or "")
        return 0
    except (AppError, RuntimeError, OSError, ValueError) as error:
        message = error.message if isinstance(error, AppError) else str(error)
        print(message, file=sys.stderr)
        if runtime:
            runtime.close()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
