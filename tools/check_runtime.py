"""Exit without noisy import tracebacks when the first-run environment is incomplete."""
import importlib.util

modules = ("piktidy_v2", "fastapi", "httpx", "cryptography", "bs4", "argon2", "uvicorn", "tzdata", "yaml")
raise SystemExit(0 if all(importlib.util.find_spec(name) for name in modules) else 1)
