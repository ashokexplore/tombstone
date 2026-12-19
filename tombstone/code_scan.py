"""Application impact scanner.

Walks every configured application repository (plus the database's own stored
routines and its recent SQL text) and finds where each database object is
referenced. References are classified so that a table that only appears in a
Flyway migration or a unit test is not mistaken for one the running app uses.
"""
from __future__ import annotations

import fnmatch
import os
import re
from collections import defaultdict
from pathlib import Path

from .models import COLUMN, INDEX, CodeRef, DbObject

TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_$#]*")
DDL_LINE = re.compile(r"\b(create|alter|drop|comment\s+on|grant|revoke|truncate)\b\s", re.I)
SKIP_DIRS = {".git", "node_modules", "target", "build", "dist", "bin", "obj", ".venv", "venv",
             "__pycache__", ".idea", ".vscode", ".gradle", "vendor"}
MIN_NAME = 3


def _norm(s: str) -> str:
    return s.replace("_", "").replace("$", "").replace("#", "").lower()


def _singular(s: str) -> str:
    if s.endswith("ies") and len(s) > 4:
        return s[:-3] + "y"
    if s.endswith("ses") or s.endswith("xes"):
        return s[:-2]
    if s.endswith("s") and not s.endswith("ss"):
        return s[:-1]
    return s


class RefIndex:
    """name -> objects lookup, with exact and ORM-style (CamelCase/singular) keys."""

    def __init__(self, objects: list[DbObject], orm_inference: bool = True):
        self.exact: dict[str, list[DbObject]] = defaultdict(list)
        self.orm: dict[str, list[DbObject]] = defaultdict(list)
        for o in objects:
            if len(o.name) < MIN_NAME:
                continue
            self.exact[o.name.lower()].append(o)
            for alias in o.extra.get("aliases", []):      # synonyms, ORM table overrides...
                self.exact[alias.lower()].append(o)
            if orm_inference and o.kind not in (INDEX, COLUMN):
                n = _norm(o.name)
                for key in {n, _singular(n)}:
                    if len(key) >= MIN_NAME + 1:
                        self.orm[key].append(o)

    def match(self, token: str) -> list[tuple[DbObject, str]]:
        hits = [(o, "exact") for o in self.exact.get(token.lower(), [])]
        if not hits:
            n = _norm(token)
            hits = [(o, "orm-inferred") for o in self.orm.get(n, [])]
            if not hits:
                hits = [(o, "orm-inferred") for o in self.orm.get(_singular(n), [])]
        return hits


def _category(rel: str, line: str, scan_cfg: dict) -> str:
    low = rel.replace("\\", "/").lower()
    parts = low.split("/")
    def is_def(p: str) -> bool:
        if "/" in p or "." in p:
            return p in low
        return any(seg == p or seg.startswith(p) for seg in parts)
    if any(is_def(p) for p in scan_cfg["definition_paths"]) or DDL_LINE.search(line):
        return "definition"
    if any(p in scan_cfg["test_paths"] for p in parts[:-1]) or re.search(r"(^|[._-])tests?([._-]|$)", parts[-1]):
        return "test"
    return "runtime"


def scan_applications(objects: list[DbObject], apps: list[dict], scan_cfg: dict) -> dict[str, list[CodeRef]]:
    """Return fqn -> [CodeRef] for every reference found in the application repos."""
    idx = RefIndex(objects, scan_cfg.get("orm_inference", True))
    refs: dict[str, list[CodeRef]] = defaultdict(list)
    exts = {e.lower() for e in scan_cfg["extensions"]}
    for app in apps:
        root = Path(app["path"])
        if not root.exists():
            raise FileNotFoundError(f"application '{app['name']}' path not found: {root}")
        includes, excludes = app.get("include") or ["*"], app.get("exclude") or []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            for fn in filenames:
                full = Path(dirpath) / fn
                rel = str(full.relative_to(root))
                if full.suffix.lower() not in exts:
                    continue
                if not any(fnmatch.fnmatch(rel, g) for g in includes) or any(fnmatch.fnmatch(rel, g) for g in excludes):
                    continue
                try:
                    if full.stat().st_size > scan_cfg["max_file_bytes"]:
                        continue
                    text = full.read_text(errors="ignore")
                except OSError:
                    continue
                for lineno, line in enumerate(text.splitlines(), 1):
                    seen: set[str] = set()
                    for tok in TOKEN.findall(line):
                        for obj, how in idx.match(tok):
                            if obj.fqn in seen:
                                continue
                            seen.add(obj.fqn)
                            refs[obj.fqn].append(CodeRef(app["name"], rel, lineno, _category(rel, line, scan_cfg),
                                                         how, line.strip()[:160]))
    return refs


def scan_routines(objects: list[DbObject], routines: list[tuple[str, str]]) -> dict[str, list[CodeRef]]:
    """Stored procedures / functions / triggers / packages are an application too."""
    idx = RefIndex(objects, orm_inference=False)
    refs: dict[str, list[CodeRef]] = defaultdict(list)
    for rname, body in routines:
        for lineno, line in enumerate((body or "").splitlines(), 1):
            for tok in set(TOKEN.findall(line)):
                for obj, how in idx.match(tok):
                    if obj.name.lower() == rname.split(".")[-1].lower():
                        continue
                    refs[obj.fqn].append(CodeRef("db-routines", rname, lineno, "routine", how, line.strip()[:160]))
    return refs


def scan_query_log(objects: list[DbObject], texts: list[str]) -> dict[str, int]:
    """Count how many captured SQL statements mention each object."""
    idx = RefIndex(objects, orm_inference=False)
    counts: dict[str, int] = defaultdict(int)
    for t in texts:
        seen: set[str] = set()
        for tok in TOKEN.findall(t or ""):
            for obj, _ in idx.match(tok):
                if obj.fqn not in seen:
                    seen.add(obj.fqn)
                    counts[obj.fqn] += 1
    return counts
