"""Print schema/counts only; never execute any module from the original project."""
import json
import sqlite3
from pathlib import Path

from cryptography.fernet import Fernet

source = Path(__file__).resolve().parents[1].parent / "PikTidy" / ".piktidy" / "data" / "piktidy.sqlite3"
with sqlite3.connect(source.as_uri() + "?mode=ro&immutable=1", uri=True) as conn:
    conn.row_factory = sqlite3.Row
    tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    print(json.dumps({"counts": {table: conn.execute('SELECT COUNT(*) FROM "' + table + '"').fetchone()[0]
                                  for table in tables}}, ensure_ascii=False))
    print(json.dumps({"task_states": [dict(row) for row in conn.execute("SELECT state,count(*) AS count FROM tasks GROUP BY state")]}, ensure_ascii=False))
    for table, field in (("settings", "document"), ("works", "snapshot"), ("tasks", "confirmation"),
                         ("tasks", "binding"), ("archive_plans", "document"), ("subscriptions", "document"),
                         ("trusted_binding", "document"), ("update_items", "work")):
        if table in tables:
            row = conn.execute(f'SELECT "{field}" FROM "{table}" LIMIT 1').fetchone()
            if row:
                try:
                    value = json.loads(row[0])
                except json.JSONDecodeError:
                    if not row[0].startswith("gAAAA"):
                        value = "opaque identifier"
                    else:
                        cipher = Fernet((source.parents[1] / "keys" / "master.key").read_bytes().strip())
                        value = json.loads(cipher.decrypt(row[0].encode()))
                print(json.dumps({"table": table, "field": field, "keys": list(value) if isinstance(value, dict) else type(value).__name__}))
                if isinstance(value, dict):
                    print(json.dumps({"nested_keys": {key: list(item) if isinstance(item, dict) else
                                                      (list(item[0]) if item and isinstance(item, list) and isinstance(item[0], dict) else None)
                                                      for key, item in value.items() if isinstance(item, (dict, list))}}))
