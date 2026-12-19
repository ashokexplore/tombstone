"""Applies an approved plan, and rolls tombstones back.

Safety rails, in order:
  1. Seal check   - the plan's SHA-256 must match the hash the approver saw.
  2. Target check - plan env/engine must match the database we are connected to.
  3. Drift guard  - every object is re-measured right before it is touched;
                    if it was read since the plan was made, it is skipped.
  4. Ledger       - every change is recorded inside the target database with
                    its exact rollback statements, so any later run (or a
                    human) can undo it.
"""
from __future__ import annotations

import os
from dataclasses import asdict
from pathlib import Path

from .adapters.base import Adapter, now_iso
from .models import FAILED, PURGED, QUARANTINED, ROLLED_BACK
from .planner import verify_seal


class PlanRejected(SystemExit):
    pass


def _check(plan: dict, expect_hash: str | None, cfg: dict, adapter: Adapter) -> None:
    if not verify_seal(plan):
        raise PlanRejected("plan content does not match its own hash - it was modified after analysis")
    if expect_hash and plan["hash"] != expect_hash:
        raise PlanRejected(f"plan hash {plan['hash'][:12]} is not the approved hash {expect_hash[:12]}")
    if plan["meta"]["env"] != cfg["env"]:
        raise PlanRejected(f"plan was built for '{plan['meta']['env']}', not '{cfg['env']}'")
    if plan["meta"]["engine"] != adapter.engine:
        raise PlanRejected(f"plan engine {plan['meta']['engine']} != target {adapter.engine}")


def _drift(item: dict, current: dict) -> str | None:
    cur = current.get(item["fqn"])
    if cur is None:
        return "object no longer exists"
    pre, now = item.get("precheck") or {}, asdict(cur.usage)
    if pre.get("window_days") and now.get("window_days") is not None and now["window_days"] < pre["window_days"] - 1:
        return "statistics were reset since the plan was made - re-run analyze"
    if pre.get("reads") is not None and now.get("reads") is not None and now["reads"] > pre["reads"]:
        return f"DRIFT: read {now['reads'] - pre['reads']} time(s) since the plan was approved"
    return None


def apply(adapter: Adapter, plan: dict, cfg: dict, out: Path, *, expect_hash: str | None,
          dry_run: bool = False, continue_on_error: bool = False) -> dict:
    _check(plan, expect_hash, cfg, adapter)
    phase = plan["meta"]["phase"]
    current = {o.fqn: o for o in adapter.discover()} if phase == "quarantine" else {}
    result = {"plan_hash": plan["hash"], "env": cfg["env"], "phase": phase, "dry_run": dry_run,
              "applied": [], "skipped": [], "failed": []}
    rollback_lines: list[str] = []
    for item in plan["items"]:
        if phase == "quarantine":
            why = _drift(item, current)
            if why:
                result["skipped"].append({"fqn": item["fqn"], "why": why})
                continue
        if dry_run:
            result["applied"].append({"fqn": item["fqn"], "statements": item["forward"], "simulated": True})
            continue
        try:
            if item["forward"]:
                adapter.execute(item["forward"])
        except Exception as e:  # noqa: BLE001
            result["failed"].append({"fqn": item["fqn"], "error": str(e).splitlines()[0][:300]})
            adapter.ledger_put({**item, "status": FAILED, "updated_at": now_iso(), "error": str(e)[:500]})
            if not continue_on_error:
                break
            continue
        entry = {**item, "status": QUARANTINED if phase == "quarantine" else PURGED, "updated_at": now_iso(),
                 "plan_hash": plan["hash"], "run_id": os.environ.get("GITHUB_RUN_ID"),
                 "approved_by": os.environ.get("TOMBSTONE_APPROVER") or os.environ.get("GITHUB_ACTOR")}
        if phase == "quarantine":
            entry["quarantined_at"] = now_iso()
            base = getattr(adapter, "quarantine_usage", lambda _e: None)(entry)
            entry["baseline_usage"] = asdict(base) if base else None
        else:
            entry["purged_at"] = now_iso()
        adapter.ledger_put(entry)
        result["applied"].append({"fqn": item["fqn"], "statements": item["forward"]})
        rollback_lines.append(f"-- {item['fqn']}  ({item['item_id']})" +
                              ("" if item.get("reversible", True) else "  !! NOT REVERSIBLE: restore from backup"))
        rollback_lines += [s.rstrip(";") + ";" for s in item["rollback"]]

    out.mkdir(parents=True, exist_ok=True)
    rb = ["-- Tombstone rollback script, newest change first", f"-- plan {plan['hash']}", ""]
    blocks, cur = [], []
    for line in rollback_lines:
        if line.startswith("-- ") and cur:
            blocks.append(cur)
            cur = []
        cur.append(line)
    if cur:
        blocks.append(cur)
    for b in reversed(blocks):
        rb += b + [""]
    (out / f"rollback-{cfg['env']}.sql").write_text("\n".join(rb))
    return result


def rollback(adapter: Adapter, cfg: dict, *, ids: list[str] | None, plan_hash: str | None, reason: str,
             dry_run: bool = False) -> dict:
    ledger = adapter.ledger_list()
    sel = [e for e in ledger if e["status"] in (QUARANTINED, PURGED, FAILED)
           and ((ids and (e["item_id"] in ids or e["fqn"] in ids)) or (plan_hash and e.get("plan_hash") == plan_hash))]
    res = {"rolled_back": [], "not_reversible": [], "failed": []}
    for e in reversed(sorted(sel, key=lambda e: e.get("updated_at", ""))):
        if not e.get("reversible", True) and e["status"] == PURGED:
            res["not_reversible"].append(e["fqn"])
            continue
        try:
            if not dry_run:
                adapter.execute(e["rollback"])
                adapter.ledger_put({**e, "status": ROLLED_BACK, "updated_at": now_iso(), "incident": reason})
            res["rolled_back"].append(e["fqn"])
        except Exception as ex:  # noqa: BLE001
            res["failed"].append({"fqn": e["fqn"], "error": str(ex).splitlines()[0][:300]})
    return res
