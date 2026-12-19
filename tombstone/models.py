"""Core data model shared by every adapter, the scorer, planner and executor."""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from typing import Any

# Object kinds understood across engines.
TABLE, VIEW, INDEX, COLUMN, COLLECTION, CONTAINER = (
    "table", "view", "index", "column", "collection", "container")

# Verdicts
CLEANUP, REVIEW, KEEP = "CLEANUP", "REVIEW", "KEEP"

# Ledger statuses (the tombstone lifecycle)
QUARANTINED, PURGED, ROLLED_BACK, FAILED = "QUARANTINED", "PURGED", "ROLLED_BACK", "FAILED"


@dataclass
class Usage:
    """Runtime telemetry the database itself recorded for an object."""
    reads: int | None = None            # scans / seeks / lookups / query ops
    writes: int | None = None           # inserts / updates / deletes / index maintenance
    last_read: str | None = None        # ISO timestamp, if the engine tracks it
    last_write: str | None = None
    window_days: float | None = None    # how long the counters have been collecting
    source: str = ""                    # e.g. "pg_stat_user_tables", "DBA_INDEX_USAGE"


@dataclass
class DbObject:
    kind: str
    schema: str
    name: str
    parent: str | None = None           # owning table/collection for index & column
    size_bytes: int = 0
    rows: int | None = None
    flags: list[str] = field(default_factory=list)   # primary_key, unique, ttl, clustered, all_null ...
    usage: Usage = field(default_factory=Usage)
    depends_on: list[str] = field(default_factory=list)   # fqns this object needs
    dependents: list[str] = field(default_factory=list)   # fqns that need this object
    ddl: str | None = None              # definition captured for rollback
    extra: dict[str, Any] = field(default_factory=dict)  # engine-specific details

    @property
    def fqn(self) -> str:
        if self.kind in (INDEX, COLUMN) and self.parent:
            return f"{self.schema}.{self.parent}.{self.name}"
        return f"{self.schema}.{self.name}"

    @property
    def parent_fqn(self) -> str | None:
        return f"{self.schema}.{self.parent}" if self.parent else None

    def to_dict(self) -> dict:
        d = asdict(self)
        d["fqn"] = self.fqn
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "DbObject":
        d = dict(d)
        d.pop("fqn", None)
        d["usage"] = Usage(**(d.get("usage") or {}))
        return cls(**d)


@dataclass
class CodeRef:
    app: str
    file: str
    line: int
    category: str      # runtime | test | definition | routine
    match: str         # exact | orm-inferred
    snippet: str = ""


@dataclass
class Finding:
    obj: DbObject
    score: int = 0
    verdict: str = KEEP
    reasons: list[str] = field(default_factory=list)      # why it looks obsolete
    blockers: list[str] = field(default_factory=list)     # why it must not be touched
    cautions: list[str] = field(default_factory=list)     # soft concerns -> REVIEW
    code_refs: list[CodeRef] = field(default_factory=list)
    query_refs: int = 0
    benefit: dict[str, Any] = field(default_factory=dict)
    promotion: str | None = None                           # evidence from lower environment

    @property
    def apps(self) -> dict[str, dict[str, int]]:
        out: dict[str, dict[str, int]] = {}
        for r in self.code_refs:
            out.setdefault(r.app, {}).setdefault(r.category, 0)
            out[r.app][r.category] += 1
        return out

    def to_dict(self) -> dict:
        return {
            "fqn": self.obj.fqn, "kind": self.obj.kind, "score": self.score,
            "verdict": self.verdict, "reasons": self.reasons, "blockers": self.blockers,
            "cautions": self.cautions, "apps": self.apps, "query_refs": self.query_refs,
            "benefit": self.benefit, "promotion": self.promotion,
            "code_refs": [asdict(r) for r in self.code_refs[:50]],
            "object": self.obj.to_dict(),
        }


def canonical_hash(payload: Any) -> str:
    """Stable SHA-256 over a JSON payload; the plan's tamper seal."""
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode()).hexdigest()
