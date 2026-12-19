"""Evidence fusion: turns telemetry + code references + dependencies into a verdict.

Every object gets an *obsolescence score* (0-100) built from independent
signals. Hard blockers force KEEP, soft cautions cap the verdict at REVIEW,
and only clean, high-scoring objects become CLEANUP candidates.
"""
from __future__ import annotations

import fnmatch
from datetime import datetime, timezone

from .models import CLEANUP, COLUMN, INDEX, KEEP, REVIEW, TABLE, CodeRef, DbObject, Finding

HARD_FLAGS = {
    "primary_key": "backs a PRIMARY KEY",
    "unique": "enforces a UNIQUE constraint",
    "clustered": "is the clustered index (the table itself)",
    "ttl": "is a TTL index (used by the expiry monitor, invisible to usage stats)",
    "system": "is a system object",
    "exclusion": "enforces an EXCLUSION constraint",
    "shard_key": "is the shard key index",
}
SOFT_FLAGS = {
    "fk_support": "may support a FOREIGN KEY lookup (locks on parent deletes)",
    "partition_key": "is a partition/shard key",
}


def _age_days(ts: str | None) -> float | None:
    if not ts:
        return None
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - d).total_seconds() / 86400


def _fmt_bytes(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PB"


def _n(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def fmt_window(days: float | None) -> str:
    if days is None:
        return "an unknown period"
    def unit(n: float, word: str) -> str:
        return f"{n:.0f} {word}{'' if round(n) == 1 else 's'}"
    if days >= 2:
        return unit(days, "day")
    if days * 24 >= 2:
        return unit(days * 24, "hour")
    return unit(max(days * 1440, 1), "minute")


def _summarise_apps(refs: list[CodeRef]) -> str:
    by: dict[str, int] = {}
    for r in refs:
        by[r.app] = by.get(r.app, 0) + 1
    return ", ".join(f"{a} ({n})" for a, n in sorted(by.items()))


def score_object(obj: DbObject, refs: list[CodeRef], query_refs: int, cfg: dict, n_apps: int) -> Finding:
    f = Finding(obj=obj, code_refs=refs, query_refs=query_refs)
    obs, u = cfg["observation"], obj.usage
    pts = 0

    # ---- guard rails ------------------------------------------------------
    for pat in cfg.get("protect") or []:
        if fnmatch.fnmatch(obj.fqn.lower(), pat.lower()) or fnmatch.fnmatch(obj.name.lower(), pat.lower()):
            f.blockers.append(f"protected by rule '{pat}'")
    for flag in obj.flags:
        if flag in HARD_FLAGS:
            f.blockers.append(HARD_FLAGS[flag])
        elif flag in SOFT_FLAGS:
            f.cautions.append(SOFT_FLAGS[flag])

    # ---- signal 1: runtime telemetry from the engine ----------------------
    if obj.kind == COLUMN:
        if "all_null" in obj.flags:
            pts += 45
            f.reasons.append("every row holds NULL in this column")
        elif "constant" in obj.flags:
            pts += 25
            f.reasons.append("column holds a single distinct value")
        else:
            f.blockers.append("column holds real data")
    else:
        win = u.window_days
        if u.reads is None:
            pts += 10
            f.reasons.append(f"engine does not record reads for this {obj.kind} (lower confidence)")
        elif u.reads == 0:
            pts += 40
            f.reasons.append(f"0 reads in {fmt_window(win)} of statistics")
            if obj.kind == INDEX and win is not None and win >= obs["min_stats_window_days"]:
                pts += 15
                f.reasons.append("the optimizer never chose this index")
        elif u.reads <= obs["low_read_threshold"]:
            pts += 20
            f.reasons.append(f"only {u.reads} reads in {fmt_window(win)}")
        else:
            f.blockers.append(f"actively read: {u.reads:,} reads in {fmt_window(win)}")

        if u.reads is not None and (win is None or win < obs["min_stats_window_days"]):
            f.cautions.append(
                f"statistics only cover {fmt_window(win)} (< {obs['min_stats_window_days']} days); "
                "month-end/quarter-end jobs may not be visible yet")

        if obj.kind in (TABLE, "collection", "container"):
            if u.writes == 0:
                pts += 15
                f.reasons.append("no inserts/updates/deletes")
            elif u.writes and (u.reads or 0) == 0:
                f.cautions.append(f"write-only: {u.writes:,} writes but never read (audit/log sink or dead feed?)")

        ages = [a for a in (_age_days(u.last_read), _age_days(u.last_write)) if a is not None]
        if ages and min(ages) > obs["stale_days"]:
            pts += 15
            f.reasons.append(f"last touched {min(ages):.0f} days ago")
        elif not ages and (u.reads == 0):
            pts += 5

    # ---- signal 2: application code impact --------------------------------
    runtime = [r for r in refs if r.category == "runtime" and r.match == "exact"]
    inferred = [r for r in refs if r.category == "runtime" and r.match != "exact"]
    routines = [r for r in refs if r.category == "routine"]
    tests = [r for r in refs if r.category == "test"]
    defs = [r for r in refs if r.category == "definition"]
    proven_idle = (u.reads == 0 and u.window_days is not None and u.window_days >= obs["min_stats_window_days"])
    written = (u.writes or 0) > 0

    if runtime:
        if obj.kind == INDEX:
            f.blockers.append(f"named in application code (optimizer hint?): {_summarise_apps(runtime)}")
        elif proven_idle and written:
            f.cautions.append(f"still written by {_summarise_apps(runtime)} but never read: retire the writer "
                              "first, or keep it as a deliberate sink")
        elif proven_idle:
            f.cautions.append(f"referenced by {_summarise_apps(runtime)} but the database saw 0 reads/writes in "
                              f"{fmt_window(u.window_days)} - likely a dead code path; remove the code first")
        else:
            f.blockers.append(f"used by application code: {_summarise_apps(runtime)}")
    elif inferred:
        pts += 5
        f.cautions.append(f"possibly mapped by an ORM entity: {_summarise_apps(inferred)}")
    if routines:
        f.cautions.append(f"referenced by stored routine(s): {', '.join(sorted({r.file for r in routines}))}")
    if not runtime and not inferred and not routines:
        if tests:
            pts += 10
            f.reasons.append(f"only referenced by tests ({_n(len(tests), 'place')})")
        elif defs:
            pts += 20
            f.reasons.append(f"only referenced by migrations/DDL ({_n(len(defs), 'place')})")
        elif obj.kind != INDEX:
            pts += 20
            f.reasons.append(f"no references in any of {n_apps} application repo(s)")
        else:
            pts += 20

    # ---- signal 3: SQL actually seen by the database ----------------------
    if cfg["query_log"]["enabled"] and obj.kind != INDEX:
        if query_refs:
            (f.cautions if proven_idle else f.blockers).append(
                f"appears in {query_refs} captured SQL statement(s)")
        else:
            pts += 10
            f.reasons.append("absent from captured SQL history")

    # ---- benefit ------------------------------------------------------------
    f.benefit["reclaim_bytes"] = obj.size_bytes
    f.benefit["reclaim"] = _fmt_bytes(obj.size_bytes)
    if obj.kind == INDEX and (u.writes or 0) > 0:
        f.benefit["write_overhead_ops"] = u.writes
        f.reasons.append(f"costs {u.writes:,} index-maintenance writes without serving a read")

    f.score = min(100, pts)
    return f


def decide(findings: dict[str, Finding], cfg: dict) -> None:
    """Assign verdicts, then propagate dependency blockers until stable."""
    th = cfg["thresholds"]

    def verdict(f: Finding) -> str:
        if f.blockers:
            return KEEP
        if f.score >= th["cleanup"] and not f.cautions:
            return CLEANUP
        return REVIEW if f.score >= th["review"] else KEEP

    for f in findings.values():
        f.verdict = verdict(f)

    changed = True
    while changed:
        changed = False
        for f in findings.values():
            if f.verdict != CLEANUP:
                continue
            live = [d for d in f.obj.dependents if d in findings and findings[d].verdict != CLEANUP]
            unknown = [d for d in f.obj.dependents if d not in findings]
            if live or unknown:
                f.blockers.append("required by " + ", ".join(live + unknown) + " which stay(s)")
                f.verdict = KEEP
                changed = True
            parent = findings.get(f.obj.parent_fqn or "")
            if f.obj.kind in (INDEX, COLUMN) and parent and parent.verdict == CLEANUP:
                f.reasons.append(f"parent {parent.obj.fqn} is itself a cleanup candidate")


def _infer_view_usage(findings: dict[str, Finding], cfg: dict) -> None:
    """Views have no counters, but reading a view reads its base tables.
    If every base table was unread for a full window, the view was not queried either."""
    min_win = cfg["observation"]["min_stats_window_days"]
    for f in findings.values():
        o = f.obj
        if o.kind != "view" or o.usage.reads is not None:
            continue
        base = [findings[d] for d in o.depends_on if d in findings]
        if base and all(b.obj.usage.reads == 0 and (b.obj.usage.window_days or 0) >= min_win for b in base):
            f.score = min(100, f.score + 35)
            f.reasons.append("every base table (" + ", ".join(b.obj.fqn for b in base) +
                             f") had 0 reads for {fmt_window(min(b.obj.usage.window_days for b in base))}, "
                             "so the view was not queried either")
        elif any((b.obj.usage.reads or 0) > 0 for b in base):
            f.reasons.append("base tables are read, so view usage cannot be inferred")


def score_all(objects: list[DbObject], refs: dict[str, list[CodeRef]], qrefs: dict[str, int],
              cfg: dict) -> dict[str, Finding]:
    n_apps = len(cfg["applications"])
    findings = {o.fqn: score_object(o, refs.get(o.fqn, []), qrefs.get(o.fqn, 0), cfg, n_apps) for o in objects}
    _infer_view_usage(findings, cfg)
    decide(findings, cfg)
    return findings
