# Tombstone: evidence-driven, reversible database cleanup

Tombstone finds tables, views, indexes, columns, collections and containers that nothing uses any more. It proves this with evidence from the database **and** from every application that connects to it. It shows you the full impact, waits for your approval, and only then cleans up, in two reversible steps. The same GitHub workflow promotes the cleanup from **dev → UAT → prod**, and each environment has to prove itself before the next one is allowed to act.

Supported: **Oracle**, **PostgreSQL**, **SQL Server / Azure SQL**, **MongoDB** (and Cosmos DB for MongoDB), **Azure Cosmos DB for NoSQL**.

## Try it in 2 minutes, no database needed

```bash
git clone https://github.com/ashokexplore/tombstone.git && cd tombstone
pip install -e ".[demo]"
python demo/run_demo.py
```

This starts a throwaway PostgreSQL and a small web shop ("Acme Shop") with dev and UAT databases full of realistic leftovers. It sends real user traffic through the app, then runs the whole lifecycle: analyze → apply → smoke test → promote to UAT → purge → incident rollback. It checks 42 expectations along the way. See [demo/README.md](demo/README.md) for the story, and [docs/sample-reports/](docs/sample-reports) for the reports it produces.

## Status

| Engine | Adapter | Verified against a live database |
|---|---|---|
| PostgreSQL 13+ | yes | **yes**: the demo, run in CI on every push |
| Oracle 12.2+ | yes | not yet: please report results |
| SQL Server 2017+ / Azure SQL | yes | not yet |
| MongoDB 4.4+ / Cosmos DB for MongoDB | yes | not yet |
| Cosmos DB for NoSQL | yes | not yet |

Start with `analyze` (read-only) and `apply --dry-run` on a non-production database. Open an issue with the report's "Collector warnings" section if something is off.

---

## What makes it different

Most cleanup scripts ask "has this index been used?" and then drop it. Tombstone handles cleanup like a production release:

1. **Evidence fusion, not one metric.** Each object gets an *obsolescence score* (0-100) built from separate signals:
   - Runtime counters from the engine.
   - Last access time.
   - References in every application repository.
   - References in stored procedures, functions and triggers.
   - Captured SQL history.
   - The dependency graph.

   Hard blockers (primary key, unique, TTL, clustered, protected pattern, a live dependent) force KEEP. Soft doubts (a short stats window, an ORM-inferred match, a write-only table) cap the verdict at REVIEW, so a person decides.
2. **Code impact that knows the difference between *using* and *mentioning*.** A table named only in a Flyway migration or a unit test is not "used". The scanner sorts every reference into **runtime**, **test**, **definition (migrations/DDL)** or **routine**. It also detects ORM mappings (`CustomerOrder` entity → `customer_orders`) and Oracle/SQL Server synonyms.
3. **Dead code path detection.** If the app references a table but the database recorded **0 reads in 120 days**, the code is dead too. Tombstone tells you to remove the code first instead of breaking it.
4. **View usage inference.** Views have no usage counters in any engine. But reading a view reads its base tables. So if every base table was unread for the whole window, the view was not queried either.
5. **Tombstone first, delete later (two phases).**
   - **Phase 1, quarantine:** the object is made invisible but kept. It is renamed into a `tombstone` schema, an index is made INVISIBLE, DISABLED or hidden, a column is renamed. Rollback is one statement.
   - **Phase 2, purge:** runs only after the object stays untouched for `quarantine_days`. If anything touched a tombstone during that time, the purge refuses and tells you to roll it back.
6. **Sealed plans.** The plan is SHA-256 sealed. The reviewer approves a hash, and `apply` refuses a plan that was edited, built for another environment or built for another engine.
7. **Drift guard.** Right before touching each object, its usage is measured again. If it was read after the plan was approved, it is skipped.
8. **Promotion ladder.** UAT only accepts objects that already survived quarantine in dev, and prod only accepts objects proven in UAT. The proof is the lower environment's ledger. The report also shows objects that are **used differently** in the higher environment (for example, a UAT-only load job), which a copy-paste script would have broken.
9. **Ledger inside the database.** Every change is recorded in the target database, with its exact rollback and the approver. An object rolled back after an incident is never proposed again automatically.
10. **Auto-rollback.** If the post-apply smoke test fails, the same run undoes its own quarantine.

## How it runs

```mermaid
flowchart LR
  subgraph A[analyze - read only]
    D[(Database telemetry<br/>catalog, usage stats,<br/>SQL history, routines)] --> S[Evidence fusion<br/>score + blockers]
    R[App repos<br/>customer-portal, reporting...] --> S
    L[Lower env ledger<br/>promotion proof] --> S
    S --> P[Sealed plan<br/>+ impact report]
  end
  P --> G{{Approval<br/>GitHub Environment<br/>required reviewers}}
  G --> X[apply<br/>hash check, drift guard,<br/>quarantine, ledger]
  X --> T[smoke test]
  T -- fails --> RB[auto rollback]
  T -- ok --> LE[ledger artifact] --> NEXT[next environment]
  X -. after quarantine_days .-> PU[purge phase<br/>backup hook, then drop]
```

| Step | Where | What you see |
|---|---|---|
| `analyze` | job on environment `dev` (read-only secrets) | Run summary: counts, space reclaimable, application impact map, the plan, items needing review, promotion check, the exact SQL and rollback |
| approval | environment `dev-apply` (required reviewers) | GitHub pauses the run until a reviewer approves |
| `apply` | environment `dev-apply` (write secrets) | Applied, skipped (drift) and failed items, plus a `rollback-dev.sql` artifact |
| `ledger` | same job | `tombstone-ledger-dev` artifact, the input for UAT |

### Your release sequence

| # | Run the workflow with | Result |
|---|---|---|
| 1 | `environment=dev`, `phase=quarantine` | Review, approve: dev objects are tombstoned |
| 2 | wait `quarantine_days` and watch dev | |
| 3 | `environment=dev`, `phase=purge` | Approve: quiet dev tombstones removed (backup hook first) |
| 4 | `environment=uat`, `phase=quarantine`, `promote_from_run=<run id of step 1>` | Only dev-proven objects that are also idle in UAT |
| 5 | `environment=uat`, `phase=purge` | |
| 6 | `environment=prod`, `phase=quarantine`, `promote_from_run=<run id of step 4>` | Prod reviewers approve |
| 7 | `environment=prod`, `phase=purge` | |

Break-glass: the `db-tombstone-rollback` workflow restores items by id, by name, or everything one plan did.

## What evidence each engine gives

| Engine | Runtime usage | Window | SQL history | Code inside the DB | Dependencies |
|---|---|---|---|---|---|
| Oracle | `DBA_INDEX_USAGE` (12.2+), `V$SEGMENT_STATISTICS`, `ALL_TAB_MODIFICATIONS` | instance startup / index creation | `V$SQL` (+ AWR if licensed) | `ALL_SOURCE` | `ALL_DEPENDENCIES`, FKs, synonyms |
| PostgreSQL | `pg_stat_user_tables/indexes` (+ `last_idx_scan` on 16+) | `stats_reset` / server start | `pg_stat_statements` | `pg_proc` | `pg_depend`, FKs |
| SQL Server | `sys.dm_db_index_usage_stats` | instance start | Query Store / `dm_exec_query_stats` | `sys.sql_modules` | `sql_expression_dependencies`, FKs, synonyms |
| MongoDB | `$collStats.latencyStats`, `$indexStats` | mongod start / per index `since` | `system.profile` | n/a | views → `viewOn` |
| Cosmos NoSQL | Azure Monitor `TotalRequests` by container | metrics window (max 93 days) | n/a | n/a | n/a |

Dead **columns** (every value NULL, or one constant value) come from optimizer statistics on Oracle and PostgreSQL.

## How each engine quarantines (phase 1) and purges (phase 2)

| Engine | Index | Table / collection | View | Column |
|---|---|---|---|---|
| Oracle | `INVISIBLE` → `DROP` | rename `TS$name` → `DROP` to recycle bin (`FLASHBACK` restores) | drop with DDL saved | rename → `SET UNUSED` |
| PostgreSQL | `DROP CONCURRENTLY` with exact DDL saved (rebuild `CONCURRENTLY`) | move to schema `tombstone` → `DROP` | move to `tombstone` → `DROP` | rename → `DROP COLUMN` |
| SQL Server | `DISABLE` → `DROP` (`REBUILD` restores) | transfer to schema `[tombstone]` → `DROP` | transfer → `DROP` | not analysed |
| MongoDB | `hidden: true` → `dropIndexes` | rename `tombstone__name` → `drop` | drop with pipeline saved | n/a |
| Cosmos NoSQL | n/a | throughput to 400 RU/s (saves money at once) → delete container | n/a | n/a |

Quarantine is chosen so that a forgotten caller **fails loudly**, and is fixed by one statement, while the data is still there.

## Setup

1. Copy `tombstone/` into a repository (a "db-ops" repo, or the application repo itself). Edit `tombstone.yml` with the engine, schemas and the list of application repositories.
2. In `.github/workflows/db-tombstone.yml`, add one `actions/checkout` step per application repository (`your-org/...` placeholders). Add a read-only token as the secret `APP_REPOS_READ_TOKEN`.
3. Create GitHub Environments:
   - `dev`, `uat`, `prod`: **read-only** database account secrets (`DB_DSN`, `DB_USER`, `DB_PASSWORD`, or `DB_CONNECTION_STRING` / `DB_URI` / `COSMOS_*`).
   - `dev-apply`, `uat-apply`, `prod-apply`: a **write** account. Under *Required reviewers*, add the DBA and the application owner, tick *Prevent self-review*, and limit deployments to the `main` branch.
4. If GitHub-hosted runners cannot reach the database, use a self-hosted runner inside your network (`runs-on: [self-hosted, db-network]`).
5. Replace `scripts/smoke.sh` and `scripts/backup-before-purge.sh` with real checks. The backup script deliberately exits 1 until you do.

Minimum grants for the read-only account:

| Engine | Grants |
|---|---|
| Oracle | `SELECT_CATALOG_ROLE` (V$ views, `DBA_INDEX_USAGE`, `DBA_SEGMENTS`). Without it, analysis still runs with lower confidence |
| PostgreSQL | `pg_read_all_stats`, plus `CREATE EXTENSION pg_stat_statements` for SQL history |
| SQL Server | `VIEW SERVER STATE` (or `VIEW DATABASE STATE` on Azure SQL), `VIEW DEFINITION` |
| MongoDB | `clusterMonitor`, plus `read` on the databases |
| Cosmos | Cosmos DB Built-in Data Reader, plus Monitoring Reader on the account |

The write account also needs `ALTER`/`DROP` on the analysed schemas, and `CREATE SCHEMA` or `CREATE TABLE` once, for the `tombstone` schema and ledger.

## Run it locally

```bash
pip install -e ".[postgres]"          # or oracle, sqlserver, mongodb, cosmos, all
tombstone analyze  --config tombstone.yml --env dev --out out --print
tombstone apply    --config tombstone.yml --env dev --plan out/plan.json --expect-hash <hash> --dry-run
tombstone ledger   --config tombstone.yml --env dev
tombstone rollback --config tombstone.yml --env dev --item app.orders.idx_x --reason "INC-123"
tombstone snapshot --config tombstone.yml --env prod --out prod.json   # analyse prod offline later
```

**Demos:**

- [`demo/`](demo): the live demo on real PostgreSQL (see above).
- [`examples/snapshot-demo/`](examples/snapshot-demo): fully offline, from JSON snapshots, with a Java and a Python app. `python -m tombstone.cli analyze --config examples/snapshot-demo/tombstone.yml --env dev --out /tmp/out --print`

**Tests:** `pip install -e ".[dev]" && pytest -q` (unit and lifecycle tests), plus `python demo/run_demo.py` (integration).

## Honest limits (read before prod)

- **Statistics windows.** Counters reset on restart or failover (SQL Server, MongoDB, the Oracle V$ views) or on `pg_stat_reset`. Tombstone measures the window and will not move anything past REVIEW while the window is shorter than `min_stats_window_days`. Set this to cover your month-end or quarter-end jobs.
- **Replica sets and read replicas.** Usage counters are per node. Reads served by a PostgreSQL replica, an Oracle Active Data Guard standby or a MongoDB secondary are not visible on the primary. Run `snapshot` against the replicas too, or route reporting reads into the evidence.
- **Oracle `DBA_INDEX_USAGE` is sampled by default.** A rarely used index can look unused. Quarantining with INVISIBLE first is exactly what makes this safe.
- **Dynamic SQL.** Table names built at runtime (`"tbl_" + tenant`) cannot be found by any static scan. The runtime counters and the quarantine period are the safety net. Add such tables to `protect`.
- **Not analysed yet:** PostgreSQL partitions (children are skipped), SQL Server columns, MongoDB fields and Cosmos indexing-policy paths.
- **Purges of tables and columns cannot be undone by Tombstone.** That is why the purge runs the backup hook first and aborts if the hook fails.

## Repository layout

| Path | Contents |
|---|---|
| `tombstone/` | the tool: `scoring.py` (evidence fusion), `code_scan.py` (application impact), `planner.py` (sealed plans, promotion), `executor.py` (apply, drift guard, rollback), `report.py`, `adapters/` (one per engine) |
| `.github/workflows/db-tombstone.yml` | the approval-gated cleanup workflow to use on your databases |
| `.github/workflows/db-tombstone-rollback.yml` | break-glass rollback |
| `.github/workflows/ci.yml` | unit tests + live PostgreSQL demo |
| `tombstone.yml` | annotated configuration template |
| `scripts/` | smoke test and pre-purge backup hook templates |
| `demo/` | Acme Shop live demo |
| `examples/snapshot-demo/` | offline demo |
| `docs/sample-reports/` | reports from a real demo run |

## Contributing

- **New engine:** subclass `Adapter` (or `SqlAdapter`) in `tombstone/adapters/`. Implement `discover`, `quarantine_action`, `purge_action`, `execute` and the ledger, then register it in `adapters/__init__.py`. `tests/test_adapters.py` checks that every quarantine has a rollback.
- **Verifying an adapter:** a demo like `demo/` for your engine (seed, traffic, `run_demo`-style checks) is the most valuable contribution.
- Every scoring change must keep `pytest` and `python demo/run_demo.py` green.

## License

[MIT](LICENSE). Tombstone changes database schemas: review every plan, and keep backups. The software comes with no warranty (see the license).
