"""Human-readable impact report (GitHub-flavoured Markdown -> job summary / PR / artifact)."""
from __future__ import annotations

from collections import Counter, defaultdict

from .models import CLEANUP, KEEP, REVIEW, Finding
from .scoring import _fmt_bytes, fmt_window


def _esc(s: str) -> str:
    return str(s).replace("|", "\\|").replace("\n", " ")


def _apps_cell(apps: dict) -> str:
    if not apps:
        return "none"
    return "<br>".join(f"{a}: " + ", ".join(f"{n} {c}" for c, n in sorted(cats.items())) for a, cats in sorted(apps.items()))


def _usage(f: Finding) -> str:
    u = f.obj.usage
    bits = []
    if u.reads is not None:
        bits.append(f"{u.reads:,} reads")
    if u.writes is not None:
        bits.append(f"{u.writes:,} writes")
    if u.window_days is not None:
        bits.append(f"in {fmt_window(u.window_days)}")
    return " ".join(bits) or "n/a"


def render_quarantine(plan: dict, findings: dict[str, Finding], cfg: dict, promotion: dict,
                      warnings: list[str]) -> str:
    m = plan["meta"]
    fs = list(findings.values())
    by = Counter(f.verdict for f in fs)
    items = plan["items"]
    reclaim = sum((i.get("benefit") or {}).get("reclaim_bytes", 0) for i in items)
    ops = sum((i.get("benefit") or {}).get("write_overhead_ops", 0) for i in items)
    wins = sorted({fmt_window(f.obj.usage.window_days) for f in fs if f.obj.usage.window_days is not None})
    L: list[str] = []
    L += [f"# Tombstone plan · `{m['env']}` · {m['engine']} · phase 1 of 2 (quarantine)", ""]
    L += ["| Objects analysed | Cleanup candidates | In this plan | Needs review | Kept | Space reclaimable | "
          "Index writes avoided | Stats window |",
          "|---:|---:|---:|---:|---:|---:|---:|---|",
          f"| {len(fs)} | {by[CLEANUP]} | **{len(items)}** | {by[REVIEW]} | {by[KEEP]} | **{_fmt_bytes(reclaim)}** | "
          f"{ops:,} | {', '.join(wins[:3]) or 'n/a'} |", ""]
    L += [f"Plan hash `{plan['hash']}`. The approver signs off on exactly this hash; `apply` refuses anything else.",
          "", "Nothing is deleted in this phase. Every object is moved to a reversible quarantine (renamed, hidden "
          f"or made invisible). After {m['quarantine_days']} quiet days, run phase 2 (`purge`) to remove them.", ""]

    # ---- application impact map
    app_objs: dict[str, dict[str, set]] = defaultdict(lambda: defaultdict(set))
    for f in fs:
        for r in f.code_refs:
            app_objs[r.app][r.category].add(f.obj.fqn)
    planned = {i["fqn"] for i in items}
    L += ["## Application impact map", "",
          "| Application | Objects used at runtime | Only in tests | Only in migrations/DDL | Runtime impact of this plan |",
          "|---|---:|---:|---:|---|"]
    for app in [a["name"] for a in cfg["applications"]] + (["db-routines"] if "db-routines" in app_objs else []):
        cats = app_objs.get(app, {})
        rt = cats.get("runtime", set()) | cats.get("routine", set())
        hit = sorted(rt & planned)
        cleanup_only = sorted((cats.get("test", set()) | cats.get("definition", set())) & planned - rt)
        cell = ("**BREAKS: " + _esc(", ".join(hit)) + "**") if hit else "none"
        if cleanup_only:
            cell += f" ({len(cleanup_only)} planned object(s) appear only in its tests/migrations: tidy those too)"
        L.append(f"| **{app}** | {len(rt)} | {len(cats.get('test', set()) - rt)} | "
                 f"{len(cats.get('definition', set()) - rt)} | {cell} |")
    L.append("")

    # ---- the plan
    L += ["## What this run will do", ""]
    if not items:
        L += ["Nothing qualifies in this run. See the review and promotion sections.", ""]
    else:
        L += ["| # | Object | Kind | Score | Action | Evidence | App references | Reclaims | Rollback |",
              "|---:|---|---|---:|---|---|---|---:|---|"]
        for n, i in enumerate(items, 1):
            L.append(f"| {n} | `{i['fqn']}` | {i['kind']} | {i['score']} | {_esc(i.get('note') or i['action'])} | "
                     f"{_esc('; '.join(i['reasons']))}{'<br>' + _esc(i['promotion']) if i.get('promotion') else ''} | "
                     f"{_apps_cell(i['apps'])} | {i['benefit'].get('reclaim', '')} | "
                     f"{'instant' if i['rollback'] else 'n/a'} |")
        L.append("")

    if promotion.get("required_from"):
        src = promotion["required_from"]
        L += [f"## Promotion check against `{src}`", "",
              f"`{m['env']}` only accepts objects that already survived quarantine in `{src}`.", ""]
        held = [f for f in fs if f.verdict == CLEANUP and f.obj.fqn in promotion.get("excluded", [])]
        if held:
            L += ["| Object | Status |", "|---|---|"] + [f"| `{f.obj.fqn}` | {_esc(f.promotion)} |" for f in held] + [""]
        if promotion["differs"]:
            L += [f"**Used differently here than in `{src}`.** These were tombstoned in `{src}` but are "
                  f"**not** safe in `{m['env']}`, so they stay:", "", "| Object | In "
                  f"{src} | Here | Why |", "|---|---|---|---|"]
            L += [f"| `{d['fqn']}` | {d['lower_status']} | {d['here']} | {_esc('; '.join(d['why']))} |"
                  for d in promotion["differs"]] + [""]

    rev = sorted([f for f in fs if f.verdict == REVIEW], key=lambda f: -f.score)
    if rev:
        L += ["## Needs a human decision (REVIEW)", "",
              "| Object | Kind | Score | Usage | Looks dead because | Held back because |", "|---|---|---:|---|---|---|"]
        for f in rev[:60]:
            L.append(f"| `{f.obj.fqn}` | {f.obj.kind} | {f.score} | {_usage(f)} | {_esc('; '.join(f.reasons))} | "
                     f"{_esc('; '.join(f.cautions))} |")
        L.append("")

    keep = [f for f in fs if f.verdict == KEEP]
    why = Counter(b.split(":")[0][:70] for f in keep for b in (f.blockers[:1] or ["low score"]))
    L += ["<details><summary>Kept objects: reasons</summary>", "", "| Reason | Objects |", "|---|---:|"]
    L += [f"| {_esc(k)} | {v} |" for k, v in why.most_common(15)] + ["", "</details>", ""]

    if items:
        L += ["<details><summary>Exact statements to execute</summary>", "", "```sql"]
        for i in items:
            L += [f"-- {i['fqn']}"] + [s.rstrip(";") + ";" for s in i["forward"]]
        L += ["```", "", "</details>", "",
              "<details><summary>Rollback statements</summary>", "", "```sql"]
        for i in reversed(items):
            L += [f"-- {i['fqn']}"] + [s.rstrip(";") + ";" for s in i["rollback"]]
        L += ["```", "", "</details>", ""]
    if warnings:
        L += ["<details><summary>Collector warnings (missing privileges/features lower confidence)</summary>", ""]
        L += [f"- {_esc(w)}" for w in sorted(set(warnings))] + ["", "</details>", ""]
    return "\n".join(L)


def render_purge(plan: dict) -> str:
    m, items = plan["meta"], plan["items"]
    reclaim = sum((i.get("benefit") or {}).get("reclaim_bytes", 0) for i in items)
    L = [f"# Tombstone plan · `{m['env']}` · {m['engine']} · phase 2 of 2 (purge)", "",
         f"**{len(items)}** tombstone(s) were quiet for at least {m['quarantine_days']} days and will be removed "
         f"permanently. Reclaims about **{_fmt_bytes(reclaim)}**. Plan hash `{plan['hash']}`.", ""]
    if items:
        L += ["| Object | Kind | Quarantined | Days quiet | Statement | Reversible |", "|---|---|---|---:|---|---|"]
        for i in items:
            L.append(f"| `{i['fqn']}` | {i['kind']} | {i.get('quarantined_at', '')[:10]} | {i['age_days']:.0f} | "
                     f"`{_esc('; '.join(i['forward']) or 'ledger close only')}` | "
                     f"{'yes' if i.get('reversible', True) else '**NO**: backup hook runs first'} |")
        L.append("")
    if plan.get("blocked"):
        L += ["## Accessed while quarantined: do not purge, roll back", "", "| Object | Finding |", "|---|---|"]
        L += [f"| `{b['fqn']}` | {_esc(b['why'])} |" for b in plan["blocked"]] + [""]
    if plan.get("waiting"):
        L += ["## Still in observation", "", "| Object | Days in quarantine | Days left |", "|---|---:|---:|"]
        L += [f"| `{w['fqn']}` | {w['age_days']:.0f} | {w['remaining_days']:.0f} |" for w in plan["waiting"]] + [""]
    return "\n".join(L)


def render_apply(res: dict) -> str:
    L = [f"# Tombstone apply · `{res['env']}` · {res['phase']}" + (" · DRY RUN" if res["dry_run"] else ""), "",
         f"Plan `{res['plan_hash'][:16]}`: **{len(res['applied'])} applied**, {len(res['skipped'])} skipped, "
         f"{len(res['failed'])} failed.", ""]
    if res["skipped"]:
        L += ["| Skipped | Why |", "|---|---|"] + [f"| `{s['fqn']}` | {_esc(s['why'])} |" for s in res["skipped"]] + [""]
    if res["failed"]:
        L += ["| Failed | Error |", "|---|---|"] + [f"| `{s['fqn']}` | {_esc(s['error'])} |" for s in res["failed"]] + [""]
    if res["applied"]:
        L += ["| Applied |", "|---|"] + [f"| `{a['fqn']}` |" for a in res["applied"]] + [""]
    return "\n".join(L)
