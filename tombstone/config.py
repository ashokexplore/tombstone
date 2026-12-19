"""Loads tombstone.yml and merges the per-environment overrides."""
from __future__ import annotations

import copy
import os
from pathlib import Path
from typing import Any

import yaml

DEFAULTS: dict[str, Any] = {
    "engine": "postgres",
    "connection": {},
    "schemas": [],
    "include_kinds": ["table", "view", "index", "column", "collection", "container"],
    "observation": {
        "min_stats_window_days": 30,   # counters younger than this can't prove "unused"
        "stale_days": 90,              # last access older than this counts as stale
        "quarantine_days": 14,         # how long a tombstoned object must stay quiet before purge
        "low_read_threshold": 5,       # this many reads or fewer counts as "near zero"
    },
    "thresholds": {"cleanup": 75, "review": 50},
    "protect": [],                     # glob patterns on fqn that are never touched
    "applications": [],                # [{name, path, include?, exclude?}]
    "scan": {
        "extensions": [".java", ".kt", ".scala", ".cs", ".vb", ".py", ".js", ".jsx", ".ts", ".tsx",
                       ".go", ".rb", ".php", ".sql", ".xml", ".yml", ".yaml", ".json", ".properties",
                       ".jsp", ".cshtml", ".razor", ".html", ".graphql", ".prisma", ".groovy", ".pls",
                       ".pkb", ".pks", ".plsql", ".config"],
        "definition_paths": ["migration", "migrations", "flyway", "liquibase", "changelog",
                             "db/schema", "ddl", "seed", "seeds", "alembic", "dbup", "schema.sql"],
        "test_paths": ["test", "tests", "spec", "specs", "__tests__", "fixtures", "mock", "mocks"],
        "max_file_bytes": 2_000_000,
        "orm_inference": True,         # CustomerOrder entity  ->  customer_orders table
    },
    "query_log": {"enabled": True, "limit": 20000},
    "promotion": {"require": {"uat": "dev", "prod": "uat"}},
    "hooks": {"backup_command": None, "smoke_command": None},
    "ledger": {"file": None},          # used only by the snapshot (demo) engine
    "environments": {},
}


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _expand_env(value: Any) -> Any:
    if isinstance(value, str):
        return os.path.expandvars(value)
    if isinstance(value, dict):
        return {k: _expand_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand_env(v) for v in value]
    return value


def load(path: str, env: str) -> dict[str, Any]:
    p = Path(path)
    raw = yaml.safe_load(p.read_text()) or {}
    cfg = _merge(DEFAULTS, raw)
    cfg = _merge(cfg, (raw.get("environments") or {}).get(env, {}))
    cfg["env"] = env
    cfg["config_dir"] = str(p.parent.resolve())
    cfg = _expand_env(cfg)
    # application paths are relative to the config file
    for app in cfg["applications"]:
        ap = Path(app["path"])
        app["path"] = str(ap if ap.is_absolute() else (p.parent / ap).resolve())
    return cfg


def secret(conn: dict, key: str, default: str | None = None) -> str | None:
    """Read connection values either inline or from an env var named by `<key>_env`."""
    if conn.get(f"{key}_env"):
        return os.environ.get(conn[f"{key}_env"], default)
    return conn.get(key, default)
