"""Adapter contract. One subclass per database engine.

An adapter does four things:
  1. discover()            catalog + runtime usage telemetry -> [DbObject]
  2. routines()/query_log() extra evidence sources living inside the database
  3. quarantine_action()/purge_action()  engine-specific, reversible-first SQL
  4. execute() + ledger_*  apply statements and remember what was done

Action generation is pure (works from a DbObject, no connection needed) so a
plan can be produced from an offline snapshot and still contain real SQL.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from ..models import DbObject

QUARANTINE_SCHEMA = "tombstone"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def days_since(ts: Any) -> float | None:
    if ts is None:
        return None
    if isinstance(ts, str):
        ts = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return round((datetime.now(timezone.utc) - ts).total_seconds() / 86400, 1)


def iso(ts: Any) -> str | None:
    if ts is None:
        return None
    if isinstance(ts, datetime):
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return ts.isoformat(timespec="seconds")
    return str(ts)


def action(kind: str, forward: list[str], rollback: list[str], *, reversible: bool = True,
           quarantined_as: str | None = None, note: str = "") -> dict:
    return {"action": kind, "forward": forward, "rollback": rollback, "reversible": reversible,
            "quarantined_as": quarantined_as, "note": note}


class Adapter:
    engine = "base"
    #: kinds this engine can discover
    kinds: tuple[str, ...] = ()

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.conn: Any = None
        self.schemas = [s for s in cfg.get("schemas") or []]

    # -- lifecycle ------------------------------------------------------------
    def connect(self) -> None:
        raise NotImplementedError

    def close(self) -> None:
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass

    # -- evidence -------------------------------------------------------------
    def discover(self) -> list[DbObject]:
        raise NotImplementedError

    def routines(self) -> list[tuple[str, str]]:
        return []

    def query_log(self) -> list[str]:
        return []

    def capture_ddl(self, obj: DbObject) -> str | None:
        return obj.ddl

    # -- actions --------------------------------------------------------------
    def quarantine_action(self, obj: DbObject) -> dict:
        raise NotImplementedError

    def purge_action(self, entry: dict) -> dict:
        raise NotImplementedError

    def execute(self, statements: list[str]) -> None:
        raise NotImplementedError

    # -- ledger (the tombstone registry kept inside the target database) -----
    def ledger_list(self) -> list[dict]:
        raise NotImplementedError

    def ledger_put(self, entry: dict) -> None:
        raise NotImplementedError


class SqlAdapter(Adapter):
    """Shared DB-API plumbing for Oracle / PostgreSQL / SQL Server."""
    paramstyle = "%s"           # overridden per driver
    ledger_table = f"{QUARANTINE_SCHEMA}.ledger"
    ledger_ddl: list[str] = []

    def ph(self, i: int) -> str:
        return {"%s": "%s", "?": "?"}.get(self.paramstyle, f":{i}")

    def q(self, sql: str, params: tuple | list = ()) -> list[dict]:
        cur = self.conn.cursor()
        try:
            cur.execute(sql, params) if params else cur.execute(sql)
            cols = [c[0].lower() for c in cur.description]
            return [dict(zip(cols, row)) for row in cur.fetchall()]
        finally:
            cur.close()

    def try_q(self, sql: str, params: tuple | list = (), default: Any = None) -> list[dict]:
        """Optional telemetry: missing privileges/features degrade, never crash."""
        try:
            return self.q(sql, params)
        except Exception as e:  # noqa: BLE001
            self._rollback_quietly()
            self.warnings.append(f"optional query skipped: {str(e).splitlines()[0][:200]}")
            return default if default is not None else []

    @property
    def warnings(self) -> list[str]:
        if not hasattr(self, "_warnings"):
            self._warnings: list[str] = []
        return self._warnings

    def _rollback_quietly(self) -> None:
        try:
            self.conn.rollback()
        except Exception:
            pass

    def execute(self, statements: list[str]) -> None:
        cur = self.conn.cursor()
        try:
            for s in statements:
                cur.execute(s)
            self.conn.commit()
        except Exception:
            self._rollback_quietly()
            raise
        finally:
            cur.close()

    def _ensure_ledger(self) -> None:
        if getattr(self, "_ledger_ok", False):
            return
        for stmt in self.ledger_ddl:
            try:
                self.execute([stmt])
            except Exception:
                pass  # already exists
        self._ledger_ok = True

    def ledger_list(self) -> list[dict]:
        self._ensure_ledger()
        rows = self.q(f"SELECT payload FROM {self.ledger_table}")
        out = []
        for r in rows:
            p = r["payload"]
            out.append(json.loads(p.read() if hasattr(p, "read") else p))
        return out

    def ledger_put(self, entry: dict) -> None:
        self._ensure_ledger()
        cur = self.conn.cursor()
        try:
            cur.execute(f"DELETE FROM {self.ledger_table} WHERE item_id = {self.ph(1)}", (entry["item_id"],))
            cur.execute(
                f"INSERT INTO {self.ledger_table} (item_id, fqn, status, updated_at, payload) "
                f"VALUES ({self.ph(1)}, {self.ph(2)}, {self.ph(3)}, {self.ph(4)}, {self.ph(5)})",
                (entry["item_id"], entry["fqn"], entry["status"], entry["updated_at"], json.dumps(entry)))
            self.conn.commit()
        finally:
            cur.close()

    def in_list(self, values: list[str], start: int = 1) -> tuple[str, list[str]]:
        vals = values or ["__none__"]
        return ", ".join(self.ph(start + i) for i in range(len(vals))), vals
