"""Builds the sealed, ordered action plan for one environment.

Phase 1 - quarantine: reversible "tombstone" of every CLEANUP candidate.
Phase 2 - purge:      permanent removal of tombstones that stayed untouched
                      for observation.quarantine_days.
Promotion ladder:     in uat/prod, a candidate only enters the plan if the
                      lower environment's ledger proves it survived quarantine.
"""
from __future__ import annotations

import hashlib
import os
from dataclasses import asdict

from . import __version__
from .adapters.base import Adapter, days_since, now_iso
from .models import (CLEANUP, COLUMN, INDEX, PURGED, QUARANTINED, ROLLED_BACK, VIEW, Finding,
                     canonical_hash)

ORDER = {VIEW: 0, COLUMN: 1, INDEX: 2}   # tables / collections / containers last


def item_id(fqn: str) -> str:
    return hashlib.sha1(fqn.lower().encode()).hexdigest()[:12]


def _meta(cfg: dict, adapter: Adapter, phase: str) -> dict:
    return {"tool": f"tombstone {__version__}", "env": cfg["env"], "engine": adapter.engine, "phase": phase,
            "schemas": adapter.schemas, "generated_at": now_iso(),
            "git_sha": os.environ.get("GITHUB_SHA"), "run_id": os.environ.get("GITHUB_RUN_ID"),
            "quarantine_days": cfg["observation"]["quarantine_days"]}


def seal(plan: dict) -> dict:
    plan["hash"] = canonical_hash({k: v for k, v in plan.items() if k != "hash"})
    return plan


def verify_seal(plan: dict) -> bool:
    return plan.get("hash") == canonical_hash({k: v for k, v in plan.items() if k != "hash"})


def _levels(cands: dict[str, Finding]) -> dict[str, int]:
    """Dependents first: a view on a table must be tombstoned before the table."""
    memo: dict[str, int] = {}

    def lvl(fqn: str, stack: frozenset = frozenset()) -> int:
        if fqn in memo:
            return memo[fqn]
        deps = [d for d in cands[fqn].obj.dependents if d in cands and d not in stack]
        memo[fqn] = 0 if not deps else 1 + max(lvl(d, stack | {fqn}) for d in deps)
        return memo[fqn]
    return {f: lvl(f) for f in cands}


def apply_ledger_memory(findings: dict[str, Finding], ledger: list[dict]) -> None:
    """An object that was rolled back after an incident is never re-proposed automatically."""
    for e in ledger:
        f = findings.get(e["fqn"])
        if f and e["status"] == ROLLED_BACK:
            f.blockers.append(f"rolled back on {str(e.get('updated_at'))[:10]}: {e.get('incident') or 'no reason'}"
                              " - remove the ledger entry to reconsider")
            f.verdict = "KEEP"


def apply_promotion(findings: dict[str, Finding], cfg: dict, lower_ledger: list[dict] | None) -> dict:
    """Mark which CLEANUP candidates are proven by the lower environment."""
    src = (cfg.get("promotion", {}).get("require") or {}).get(cfg["env"])
    info = {"required_from": src, "differs": [], "excluded": []}
    if not src:
        return info
    if lower_ledger is None:
        raise SystemExit(f"environment '{cfg['env']}' only accepts objects proven in '{src}': pass "
                         f"--promote-from <ledger export from {src}>")
    qd = cfg["observation"]["quarantine_days"]
    by = {e["fqn"]: e for e in lower_ledger}
    for fqn, e in by.items():
        f = findings.get(fqn)
        if e["status"] in (QUARANTINED, PURGED) and (not f or f.verdict != CLEANUP):
            info["differs"].append({"fqn": fqn, "lower_status": e["status"],
                                    "here": f.verdict if f else "not found",
                                    "why": ((f.blockers + f.cautions) or
                                            [r for r in f.reasons if "read" in r])[:2] if f else []})
    for fqn, f in findings.items():
        if f.verdict != CLEANUP:
            continue
        e = by.get(fqn)
        if not e:
            f.promotion = f"not yet proven in {src}"
        elif e["status"] == ROLLED_BACK:
            f.promotion = f"ROLLED BACK in {src}: {e.get('incident') or 'no reason given'}"
        else:
            age = days_since(e.get("quarantined_at")) or 0
            if e["status"] == PURGED or age >= qd:
                f.promotion = f"proven in {src}: {e['status'].lower()}, {age:.0f} days without incident"
                continue
            f.promotion = f"in {src} quarantine for {age:.0f}/{qd} days"
        info["excluded"].append(fqn)
    return info


def build_quarantine_plan(adapter: Adapter, findings: dict[str, Finding], cfg: dict,
                          promotion: dict, ledger: list[dict]) -> dict:
    already = {e["fqn"] for e in ledger if e["status"] in (QUARANTINED, PURGED)}
    cands = {k: f for k, f in findings.items()
             if f.verdict == CLEANUP and k not in promotion.get("excluded", []) and k not in already}
    # children of a table that is itself going away are covered by the table
    cands = {k: f for k, f in cands.items()
             if not (f.obj.kind in (INDEX, COLUMN) and f.obj.parent_fqn in cands)}
    lv = _levels(cands)
    ordered = sorted(cands.values(), key=lambda f: (lv[f.obj.fqn], ORDER.get(f.obj.kind, 9), f.obj.fqn))
    items = []
    for f in ordered:
        o = f.obj
        if not o.ddl:
            o.ddl = adapter.capture_ddl(o)
        act = adapter.quarantine_action(o)
        items.append({
            "item_id": item_id(o.fqn), "fqn": o.fqn, "kind": o.kind, "schema": o.schema, "name": o.name,
            "parent": o.parent, "score": f.score, "reasons": f.reasons, "apps": f.apps,
            "benefit": f.benefit, "promotion": f.promotion, "precheck": asdict(o.usage),
            "ddl": o.ddl, "extra": o.extra, **act})
    return seal({"meta": _meta(cfg, adapter, "quarantine"), "items": items,
                 "already_tombstoned": sorted(already)})


def build_purge_plan(adapter: Adapter, cfg: dict, ledger: list[dict]) -> dict:
    qd = cfg["observation"]["quarantine_days"]
    items, waiting, blocked = [], [], []
    for e in sorted(ledger, key=lambda e: (ORDER.get(e["kind"], 9), e["fqn"])):
        if e["status"] != QUARANTINED:
            continue
        age = days_since(e.get("quarantined_at")) or 0
        if age < qd:
            waiting.append({"fqn": e["fqn"], "age_days": age, "remaining_days": round(qd - age, 1)})
            continue
        e = {**e, "age_days": age}
        now = adapter.quarantine_usage(e)
        base = (e.get("baseline_usage") or {}).get("reads")
        if now and now.reads is not None and base is not None and now.reads > base:
            blocked.append({"fqn": e["fqn"], "why": f"accessed {now.reads - base} time(s) while quarantined - "
                                                    "something still needs it: roll it back"})
            continue
        act = adapter.purge_action(e)
        items.append({**{k: e[k] for k in ("item_id", "fqn", "kind", "schema", "name", "parent", "score",
                                           "reasons", "apps", "benefit", "ddl", "extra", "quarantined_as")
                         if k in e},
                      "quarantined_at": e.get("quarantined_at"), "age_days": age,
                      "quarantine_rollback": e.get("rollback", []), **act})
    return seal({"meta": _meta(cfg, adapter, "purge"), "items": items, "waiting": waiting, "blocked": blocked})
