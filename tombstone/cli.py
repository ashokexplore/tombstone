"""tombstone CLI.

  tombstone analyze  --config tombstone.yml --env dev [--phase quarantine|purge] [--promote-from ledger.json]
  tombstone apply    --config tombstone.yml --env dev --plan out/plan.json --expect-hash <sha256>
  tombstone rollback --config tombstone.yml --env dev (--item <id|fqn> ... | --plan-hash <sha256>) --reason "..."
  tombstone ledger   --config tombstone.yml --env dev --export out/ledger-dev.json
  tombstone snapshot --config tombstone.yml --env prod --out prod-snapshot.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import config as config_mod
from .adapters import get_adapter
from .code_scan import scan_applications, scan_query_log, scan_routines
from .executor import apply, rollback
from .planner import apply_ledger_memory, apply_promotion, build_purge_plan, build_quarantine_plan
from .report import render_apply, render_purge, render_quarantine
from .scoring import score_all


def _gh_output(**kv) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a") as f:
            for k, v in kv.items():
                f.write(f"{k}={v}\n")


def _gh_summary(md: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a") as f:
            f.write(md + "\n")


def _write(out: Path, name: str, data) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    p = out / name
    p.write_text(data if isinstance(data, str) else json.dumps(data, indent=2, default=str))
    return p


def cmd_analyze(a, cfg) -> int:
    ad = get_adapter(cfg)
    ad.connect()
    out = Path(a.out)
    try:
        ledger = ad.ledger_list()
        if a.phase == "purge":
            plan = build_purge_plan(ad, cfg, ledger)
            md = render_purge(plan)
        else:
            print(f"[1/5] discovering objects and usage telemetry ({ad.engine})", file=sys.stderr)
            objs = [o for o in ad.discover() if o.kind in cfg["include_kinds"]]
            print(f"[2/5] scanning {len(cfg['applications'])} application repo(s) for references", file=sys.stderr)
            refs = scan_applications(objs, cfg["applications"], cfg["scan"])
            for fqn, rr in scan_routines(objs, ad.routines()).items():
                refs.setdefault(fqn, []).extend(rr)
            print("[3/5] matching captured SQL history", file=sys.stderr)
            qrefs = scan_query_log(objs, ad.query_log()) if cfg["query_log"]["enabled"] else {}
            print("[4/5] scoring evidence", file=sys.stderr)
            findings = score_all(objs, refs, qrefs, cfg)
            apply_ledger_memory(findings, ledger)
            lower = json.loads(Path(a.promote_from).read_text()) if a.promote_from else None
            promo = apply_promotion(findings, cfg, lower)
            print("[5/5] building sealed plan", file=sys.stderr)
            plan = build_quarantine_plan(ad, findings, cfg, promo, ledger)
            md = render_quarantine(plan, findings, cfg, promo, getattr(ad, "warnings", []))
            _write(out, "findings.json", [f.to_dict() for f in sorted(findings.values(), key=lambda f: -f.score)])
    finally:
        ad.close()
    _write(out, "plan.json", plan)
    _write(out, "report.md", md)
    _gh_output(plan_hash=plan["hash"], items=len(plan["items"]))
    _gh_summary(md)
    print(md if a.print else f"plan {plan['hash']}  items={len(plan['items'])}  -> {out}/report.md")
    return 0


def cmd_apply(a, cfg) -> int:
    plan = json.loads(Path(a.plan).read_text())
    ad = get_adapter(cfg)
    ad.connect()
    try:
        if not a.dry_run and plan["meta"]["phase"] == "purge" and cfg["hooks"].get("backup_command") \
                and plan["items"] and not a.skip_backup:
            print("running pre-purge backup hook", file=sys.stderr)
            os.environ["TOMBSTONE_OBJECTS"] = " ".join(i["fqn"] for i in plan["items"])
            os.environ["TOMBSTONE_PYTHON"] = sys.executable   # hooks can run Python with tombstone's deps
            if os.system(cfg["hooks"]["backup_command"]) != 0:
                raise SystemExit("backup hook failed: nothing was purged")
        res = apply(ad, plan, cfg, Path(a.out), expect_hash=a.expect_hash, dry_run=a.dry_run,
                    continue_on_error=a.continue_on_error)
    finally:
        ad.close()
    md = render_apply(res)
    _write(Path(a.out), f"apply-{cfg['env']}.json", res)
    _gh_summary(md)
    print(md)
    return 1 if res["failed"] else 0


def cmd_rollback(a, cfg) -> int:
    ad = get_adapter(cfg)
    ad.connect()
    try:
        res = rollback(ad, cfg, ids=a.item, plan_hash=a.plan_hash, reason=a.reason, dry_run=a.dry_run)
    finally:
        ad.close()
    print(json.dumps(res, indent=2))
    _gh_summary(f"# Tombstone rollback · `{cfg['env']}`\n\n```json\n{json.dumps(res, indent=2)}\n```")
    return 1 if res["failed"] else 0


def cmd_ledger(a, cfg) -> int:
    ad = get_adapter(cfg)
    ad.connect()
    try:
        rows = ad.ledger_list()
    finally:
        ad.close()
    slim = [{k: r.get(k) for k in ("item_id", "fqn", "kind", "status", "quarantined_at", "purged_at",
                                   "plan_hash", "run_id", "approved_by", "incident")} for r in rows]
    if a.export:
        _write(Path(a.export).parent, Path(a.export).name, slim)
    print(json.dumps(slim, indent=2))
    return 0


def cmd_snapshot(a, cfg) -> int:
    ad = get_adapter(cfg)
    ad.connect()
    try:
        data = {"engine": ad.engine, "schemas": ad.schemas, "objects": [o.to_dict() for o in ad.discover()],
                "routines": ad.routines(), "query_log": ad.query_log()}
    finally:
        ad.close()
    _write(Path(a.out).parent, Path(a.out).name, data)
    print(f"snapshot of {len(data['objects'])} objects -> {a.out}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser("tombstone", description="Evidence-driven, reversible database cleanup")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp):
        sp.add_argument("--config", default="tombstone.yml")
        sp.add_argument("--env", required=True)
        return sp

    s = common(sub.add_parser("analyze", help="collect evidence, score, build a sealed plan + report"))
    s.add_argument("--phase", choices=["quarantine", "purge"], default="quarantine")
    s.add_argument("--promote-from", help="ledger export of the lower environment (required for uat/prod)")
    s.add_argument("--out", default="out")
    s.add_argument("--print", action="store_true", help="print the full report")
    s.set_defaults(fn=cmd_analyze)

    s = common(sub.add_parser("apply", help="execute an approved plan"))
    s.add_argument("--plan", required=True)
    s.add_argument("--expect-hash", required=True, help="hash shown in the approved report")
    s.add_argument("--out", default="out")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--continue-on-error", action="store_true")
    s.add_argument("--skip-backup", action="store_true")
    s.set_defaults(fn=cmd_apply)

    s = common(sub.add_parser("rollback", help="restore tombstoned objects"))
    s.add_argument("--item", nargs="*", help="item ids or fqns")
    s.add_argument("--plan-hash", help="roll back everything one plan did")
    s.add_argument("--reason", required=True)
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(fn=cmd_rollback)

    s = common(sub.add_parser("ledger", help="show/export the tombstone ledger"))
    s.add_argument("--export")
    s.set_defaults(fn=cmd_ledger)

    s = common(sub.add_parser("snapshot", help="capture evidence to JSON for offline analysis"))
    s.add_argument("--out", required=True)
    s.set_defaults(fn=cmd_snapshot)

    a = p.parse_args(argv)
    cfg = config_mod.load(a.config, a.env)
    return a.fn(a, cfg)


if __name__ == "__main__":
    sys.exit(main())

