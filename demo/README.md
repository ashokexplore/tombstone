# Live demo: Acme Shop on PostgreSQL

This demo runs Tombstone against a **real database and a real web application**. You don't need an existing database or Docker. It takes about a minute.

```bash
pip install -e ".[demo]"        # tombstone + psycopg + pgserver (a throwaway local PostgreSQL)
python demo/run_demo.py
```

When it finishes, open `demo/out/dev/report.md`. That is the report a reviewer approves in GitHub. Copies of every report from a real run are in [`docs/sample-reports/`](../docs/sample-reports).

## The story

**Acme Shop** is a small web shop: a Python web app ([`shop-app/app.py`](shop-app/app.py)) on PostgreSQL, plus a nightly [`reporting-service`](reporting-service/nightly_report.py) on the same database. After years of changes, its database is full of leftovers. The demo creates two environments, `shop_dev` and `shop_uat`, sends real user traffic through the web app, and lets Tombstone work out what is obsolete.

| Object | The truth | What Tombstone does | Evidence it uses |
|---|---|---|---|
| `app.customers`, `app.orders`, `app.order_items` | core tables | **KEEP** | thousands of reads, runtime code in both apps |
| `idx_orders_customer_id`, `idx_orders_created_at` | used by app queries | **KEEP** | index scans recorded by `pg_stat_user_indexes` |
| `idx_orders_legacy_status`, `idx_order_items_legacy_sku` | screens deleted years ago | **CLEANUP**: dropped online, rebuild DDL kept | 0 scans, and every order still pays to maintain them |
| `app.legacy_promo_2019` | replaced promo engine | **CLEANUP**: moved to schema `tombstone` | 0 reads, 0 writes, named only in a migration |
| `app.v_promo_summary` | view on the table above | **CLEANUP**, *before* the table | views have no counters; its only base table was never read |
| `app.customers.fax_number` | always NULL | **CLEANUP**: column renamed | `pg_stats.null_frac = 1` |
| `app.tmp_import_batch` | dev: leftover. UAT: still read by a QA loader | dev **CLEANUP**, UAT **KEEP** | the [UAT loader](ops/uat_loader.py) is in no app repo, so only UAT's own counters reveal it |
| `app.customer_notes_old` | UI removed, the code was not | **REVIEW**: "dead code path, remove the code first" | `shop-app/legacy/customer_notes_old.py` references it, the database saw 0 reads |
| `app.event_outbox` | written on every order, consumer retired | **REVIEW** | write-only, still written by shop-app, purged by a stored function |
| `app.audit_events` | regulatory audit trail | **KEEP** | `protect: ["app.audit_*"]` in the config |
| primary keys, unique keys | constraints | **KEEP** | always blocked |

## What `run_demo.py` does, and checks

| # | Step | Checked |
|---:|---|---|
| 1 | Start PostgreSQL (yours, or a throwaway one) | |
| 2 | Create `shop_dev` and `shop_uat`: schema, 300k rows, `ANALYZE`, reset usage counters | |
| 3 | Start Acme Shop for each environment, send 400 user requests, run the nightly report, run the QA loader in UAT | |
| 4 | **dev analyze** | the 6 obsolete objects are planned; live, protected, constraint and dead-code objects are not; the view comes before its table |
| 5 | **dev apply** | a wrong hash is refused; tables are in schema `tombstone` with all rows; indexes are gone |
| 6 | **smoke test** | every Acme Shop endpoint still answers 2xx |
| 7 | **uat analyze + apply** | refused without dev's ledger; `tmp_import_batch` is kept and the report shows the difference from dev; the rest is promoted |
| 8 | **dev purge** | the backup hook writes CSVs first; the tombstone tables are dropped; the app is still healthy |
| 9 | **guard** | something reads a tombstone in UAT, so the purge refuses it |
| 10 | **incident drill** | rolling back an index rebuilds it from the saved DDL, and it is never proposed again |

The script exits non-zero if any check fails, so it is also the project's integration test. CI runs it on every push (see [`.github/workflows/ci.yml`](../.github/workflows/ci.yml)).

## Three ways to provide PostgreSQL

| You have | Run |
|---|---|
| nothing | `pip install -e ".[demo]"` then `python demo/run_demo.py` (uses `pgserver`, a throwaway local server) |
| Docker | `docker compose -f demo/docker-compose.yml up -d`, then `DEMO_PG_ADMIN_URI=postgresql://postgres:postgres@localhost:55432/postgres python demo/run_demo.py`. This also turns on `pg_stat_statements` for SQL-history evidence |
| your own PostgreSQL 13+ | `DEMO_PG_ADMIN_URI=postgresql://user:pass@host:5432/postgres python demo/run_demo.py`. The user needs `CREATEDB`; the demo creates and drops `shop_dev` and `shop_uat` only |

## Run the steps by hand

```bash
export SHOP_DEV_DSN=postgresql://postgres:postgres@localhost:55432/shop_dev
python demo/ops/seed.py "$SHOP_DEV_DSN"
SHOP_DB_DSN=$SHOP_DEV_DSN python demo/shop-app/app.py --port 8701 &
python demo/ops/traffic.py http://127.0.0.1:8701 400
cd demo
tombstone analyze --config tombstone.demo.yml --env dev --out out/dev --print
tombstone apply   --config tombstone.demo.yml --env dev --plan out/dev/plan.json --expect-hash <hash from the report>
python ops/smoke.py http://127.0.0.1:8701
tombstone ledger  --config tombstone.demo.yml --env dev
```

## Demo-only settings

[`tombstone.demo.yml`](tombstone.demo.yml) sets `min_stats_window_days: 0` and `quarantine_days: 0`, because the demo's statistics are only minutes old. **Never use these values for a real database.** Use at least 30 days of statistics, so month-end jobs are included, and a 14-30 day quarantine.

## Files

| Path | What it is |
|---|---|
| `shop-app/` | the web app: `app.py`, migrations in `db/migrations/`, dead legacy code in `legacy/`, tests |
| `reporting-service/` | a second application on the same database |
| `ops/seed.py` | creates schema and data, resets statistics |
| `ops/traffic.py` | simulated users calling the HTTP API |
| `ops/uat_loader.py` | the hidden UAT-only consumer |
| `ops/smoke.py` | post-apply smoke test (used as `smoke_command` in a real setup) |
| `ops/backup.py` | pre-purge backup hook (CSV copy of the tombstone schema) |
| `tombstone.demo.yml` | Tombstone config for both environments |
| `run_demo.py` | runs everything and checks it |
