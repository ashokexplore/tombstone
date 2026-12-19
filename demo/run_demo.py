"""Live end-to-end demo of Tombstone on a real PostgreSQL database.

What it does (about one minute):
  1. starts PostgreSQL (yours via DEMO_PG_ADMIN_URI, or a throwaway one via `pgserver`)
  2. creates two environments, shop_dev and shop_uat, with the Acme Shop schema and data
  3. starts the Acme Shop web app against each and drives real user traffic through it
  4. dev:  analyze -> apply the sealed plan -> smoke-test the app -> export the ledger
  5. uat:  analyze with dev's ledger as promotion proof -> apply -> smoke-test
  6. dev:  purge phase (backup hook first) -> objects removed for good
  7. uat:  roll one index back, as if an incident happened
Every step is checked; the script exits non-zero if anything is not as expected,
so it doubles as the integration test (CI runs it on every push).

    pip install -e ".[postgres]" pgserver      # pgserver only if you have no PostgreSQL
    python demo/run_demo.py
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import psycopg
from psycopg.conninfo import make_conninfo

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
OUT = HERE / "out"
CONFIG = HERE / "tombstone.demo.yml"
PORTS = {"dev": 8701, "uat": 8702}
sys.path.insert(0, str(HERE / "ops"))

failures: list[str] = []


def step(title: str) -> None:
    print(f"\n\033[1m== {title}\033[0m", flush=True)


def check(cond: bool, msg: str) -> None:
    print(f"  {'ok  ' if cond else 'FAIL'} {msg}", flush=True)
    if not cond:
        failures.append(msg)


def admin_uri() -> str:
    uri = os.environ.get("DEMO_PG_ADMIN_URI")
    if uri:
        return uri
    try:
        import pgserver  # type: ignore
    except ImportError:
        sys.exit("No PostgreSQL: set DEMO_PG_ADMIN_URI=postgresql://user:pass@host:5432/postgres "
                 "or `pip install pgserver` for a throwaway local server.")
    data = tempfile.mkdtemp(prefix="tombstone-pg-")
    print(f"  starting a throwaway PostgreSQL in {data}")
    srv = pgserver.get_server(data, cleanup_mode="delete")
    globals()["_pgserver"] = srv          # keep it alive until the script exits
    return srv.get_uri()


def tombstone(env_vars: dict, *args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, **env_vars, "PYTHONPATH": str(ROOT)}
    env.pop("GITHUB_OUTPUT", None)
    r = subprocess.run([sys.executable, "-m", "tombstone.cli", *args, "--config", str(CONFIG)],
                       cwd=HERE, env=env, capture_output=True, text=True)
    if r.returncode != 0:
        print(r.stdout[-3000:], r.stderr[-3000:])
    return r


def wait_http(url: str, timeout: float = 15) -> None:
    end = time.time() + timeout
    while time.time() < end:
        try:
            urllib.request.urlopen(url, timeout=2)
            return
        except Exception:
            time.sleep(0.3)
    raise RuntimeError(f"{url} did not come up")


def plan_items(path: Path) -> list[str]:
    return [i["fqn"] for i in json.loads(path.read_text())["items"]]


def one(dsn: str, sql: str, params=()):
    with psycopg.connect(dsn) as c:
        return c.execute(sql, params).fetchone()[0]


def main() -> int:
    import seed
    import smoke
    import traffic

    shutil.rmtree(OUT, ignore_errors=True)
    OUT.mkdir()
    step("1. PostgreSQL")
    admin = admin_uri()
    dsns = {}
    with psycopg.connect(admin, autocommit=True) as c:
        for env in PORTS:
            c.execute(f"DROP DATABASE IF EXISTS shop_{env} WITH (FORCE)")
            c.execute(f"CREATE DATABASE shop_{env}")
            dsns[env] = make_conninfo(admin, dbname=f"shop_{env}")
    envv = {"SHOP_DEV_DSN": dsns["dev"], "SHOP_UAT_DSN": dsns["uat"]}
    print(f"  {one(dsns['dev'], 'SELECT version()').split(',')[0]}")

    step("2. Seed both environments (schema + data, then reset usage statistics)")
    for env in PORTS:
        seed.seed(dsns[env])

    step("3. Start Acme Shop and drive real user traffic")
    apps = {}
    try:
        for env, port in PORTS.items():
            apps[env] = subprocess.Popen([sys.executable, str(HERE / "shop-app/app.py"), "--port", str(port)],
                                         env={**os.environ, "SHOP_DB_DSN": dsns[env]}, stdout=subprocess.DEVNULL)
            wait_http(f"http://127.0.0.1:{port}/health")
            traffic.run(f"http://127.0.0.1:{port}", 400)
            subprocess.run([sys.executable, str(HERE / "reporting-service/nightly_report.py"), dsns[env]], check=True)
        subprocess.run([sys.executable, str(HERE / "ops/uat_loader.py"), dsns["uat"]], check=True)
        time.sleep(1.5)   # PostgreSQL flushes usage counters to pg_stat_* about once per second

        # ---------------------------------------------------------------- dev
        step("4. dev - analyze: evidence, impact and a sealed plan")
        r = tombstone(envv, "analyze", "--env", "dev", "--out", str(OUT / "dev"))
        check(r.returncode == 0, "analyze dev succeeded")
        items = plan_items(OUT / "dev/plan.json")
        for fqn in ("app.legacy_promo_2019", "app.v_promo_summary", "app.tmp_import_batch",
                    "app.orders.idx_orders_legacy_status", "app.order_items.idx_order_items_legacy_sku",
                    "app.customers.fax_number"):
            check(fqn in items, f"plan tombstones {fqn}")
        for fqn in ("app.customers", "app.orders", "app.order_items", "app.v_customer_dashboard",
                    "app.orders.idx_orders_customer_id", "app.orders.idx_orders_created_at",
                    "app.audit_events", "app.customer_notes_old", "app.event_outbox"):
            check(fqn not in items, f"plan leaves {fqn} alone")
        check(items.index("app.v_promo_summary") < items.index("app.legacy_promo_2019"),
              "view is tombstoned before the table it reads")
        findings = {f["fqn"]: f for f in json.loads((OUT / "dev/findings.json").read_text())}
        check(findings["app.customer_notes_old"]["verdict"] == "REVIEW" and any(
            "dead code path" in c for c in findings["app.customer_notes_old"]["cautions"]),
            "customer_notes_old flagged as a dead code path in shop-app (REVIEW, not dropped)")
        check(findings["app.audit_events"]["verdict"] == "KEEP", "audit_events protected by config")
        print(f"  report: {OUT / 'dev/report.md'}")

        step("5. dev - apply the approved plan")
        h = json.loads((OUT / "dev/plan.json").read_text())["hash"]
        r = tombstone(envv, "apply", "--env", "dev", "--plan", str(OUT / "dev/plan.json"), "--expect-hash", "0" * 64,
                      "--out", str(OUT / "dev"))
        check(r.returncode != 0, "a plan with a different hash than the approved one is refused")
        r = tombstone(envv, "apply", "--env", "dev", "--plan", str(OUT / "dev/plan.json"), "--expect-hash", h,
                      "--out", str(OUT / "dev"))
        check(r.returncode == 0, "apply dev succeeded")
        check(one(dsns["dev"], "SELECT count(*) FROM pg_tables WHERE schemaname='tombstone' "
                               "AND tablename IN ('app__legacy_promo_2019','app__tmp_import_batch')") == 2,
              "legacy tables now sit in the tombstone schema (data intact)")
        # catalog statistics, not SELECT count(*): reading a tombstone counts as "still used"
        check(one(dsns["dev"], "SELECT reltuples::int FROM pg_class WHERE oid = 'tombstone.app__legacy_promo_2019'"
                               "::regclass") == 40000, "quarantined table still holds all 40,000 rows")
        check(one(dsns["dev"], "SELECT count(*) FROM pg_indexes WHERE indexname='idx_orders_legacy_status'") == 0,
              "unused index dropped online, rebuild DDL kept in the ledger")

        step("6. dev - smoke test the application after quarantine")
        check(smoke.smoke(f"http://127.0.0.1:{PORTS['dev']}"), "every Acme Shop endpoint still works")
        r = tombstone(envv, "ledger", "--env", "dev", "--export", str(OUT / "dev/ledger-dev.json"))
        check(r.returncode == 0, "dev ledger exported (promotion evidence for uat)")

        # ---------------------------------------------------------------- uat
        step("7. uat - analyze with dev's ledger as promotion proof")
        r = tombstone(envv, "analyze", "--env", "uat", "--out", str(OUT / "uat-no-proof"))
        check(r.returncode != 0 and "only accepts objects proven in 'dev'" in r.stderr + r.stdout,
              "uat refuses to plan without proof from dev")
        r = tombstone(envv, "analyze", "--env", "uat", "--out", str(OUT / "uat"),
                      "--promote-from", str(OUT / "dev/ledger-dev.json"))
        check(r.returncode == 0, "analyze uat succeeded")
        uitems = plan_items(OUT / "uat/plan.json")
        check("app.tmp_import_batch" not in uitems,
              "tmp_import_batch kept in uat: the QA loader reads it there (invisible to any code scan)")
        check("Used differently here than in `dev`" in (OUT / "uat/report.md").read_text(),
              "uat report calls out the difference from dev")
        check("app.legacy_promo_2019" in uitems, "objects proven in dev and idle in uat are promoted")
        uh = json.loads((OUT / "uat/plan.json").read_text())["hash"]
        r = tombstone(envv, "apply", "--env", "uat", "--plan", str(OUT / "uat/plan.json"), "--expect-hash", uh,
                      "--out", str(OUT / "uat"))
        check(r.returncode == 0, "apply uat succeeded")
        check(smoke.smoke(f"http://127.0.0.1:{PORTS['uat']}"), "every Acme Shop endpoint still works in uat")

        # ---------------------------------------------------------------- purge
        step("8. dev - purge phase: quiet tombstones removed for good (backup first)")
        r = tombstone(envv, "analyze", "--env", "dev", "--phase", "purge", "--out", str(OUT / "dev-purge"))
        check(r.returncode == 0, "purge plan built")
        ph = json.loads((OUT / "dev-purge/plan.json").read_text())["hash"]
        bk = {"TOMBSTONE_BACKUP_DIR": str(OUT / "dev-purge/backup"), "TOMBSTONE_BACKUP_DSN_ENV": "SHOP_DEV_DSN"}
        r = tombstone({**envv, **bk}, "apply", "--env", "dev", "--plan", str(OUT / "dev-purge/plan.json"),
                      "--expect-hash", ph, "--out", str(OUT / "dev-purge"))
        check(r.returncode == 0, "purge applied")
        check((OUT / "dev-purge/backup/app__legacy_promo_2019.csv").exists(), "backup hook saved the data first")
        check(one(dsns["dev"], "SELECT count(*) FROM pg_tables WHERE schemaname='tombstone' AND tablename<>'ledger'")
              == 0, "tombstoned tables are gone")
        check(smoke.smoke(f"http://127.0.0.1:{PORTS['dev']}"), "Acme Shop still healthy after purge")

        # ---------------------------------------------------------------- guard
        step("9. uat - a forgotten caller touches a tombstone during the quarantine period")
        with psycopg.connect(dsns["uat"]) as c:
            c.execute("SELECT count(*) FROM tombstone.app__legacy_promo_2019").fetchone()
        time.sleep(1.5)
        r = tombstone(envv, "analyze", "--env", "uat", "--phase", "purge", "--out", str(OUT / "uat-purge"))
        up = json.loads((OUT / "uat-purge/plan.json").read_text())
        check("app.legacy_promo_2019" in [b["fqn"] for b in up["blocked"]] and
              "app.legacy_promo_2019" not in [i["fqn"] for i in up["items"]],
              "purge refuses legacy_promo_2019: it was read while quarantined")

        # ---------------------------------------------------------------- rollback
        step("10. uat - incident drill: roll one object back")
        r = tombstone(envv, "rollback", "--env", "uat", "--item", "app.order_items.idx_order_items_legacy_sku",
                      "--reason", "INC-042 search page slow")
        check(r.returncode == 0, "rollback succeeded")
        check(one(dsns["uat"], "SELECT count(*) FROM pg_indexes WHERE indexname='idx_order_items_legacy_sku'") == 1,
              "index rebuilt from the saved DDL")
        r = tombstone(envv, "analyze", "--env", "uat", "--out", str(OUT / "uat-after-incident"),
                      "--promote-from", str(OUT / "dev/ledger-dev.json"))
        check("app.order_items.idx_order_items_legacy_sku" not in plan_items(OUT / "uat-after-incident/plan.json"),
              "a rolled-back object is never proposed again automatically")
    finally:
        for p in apps.values():
            p.terminate()

    step("Result")
    if failures:
        print(f"  {len(failures)} check(s) failed:")
        for f in failures:
            print(f"   - {f}")
        return 1
    print(f"  all checks passed. Reports: {OUT}/dev/report.md, {OUT}/uat/report.md, {OUT}/dev-purge/report.md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
