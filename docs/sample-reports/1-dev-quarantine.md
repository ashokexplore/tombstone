# Tombstone plan · `dev` · postgres · phase 1 of 2 (quarantine)

| Objects analysed | Cleanup candidates | In this plan | Needs review | Kept | Space reclaimable | Index writes avoided | Stats window |
|---:|---:|---:|---:|---:|---:|---:|---|
| 27 | 6 | **6** | 2 | 19 | **12.8 MB** | 134 | 1 minute |

Plan hash `79ae87eea32f196cd3f9a28ce4dbce6ad9542c4ce096e3e518780d88de348072`. The approver signs off on exactly this hash; `apply` refuses anything else.

Nothing is deleted in this phase. Every object is moved to a reversible quarantine (renamed, hidden or made invisible). After 0 quiet days, run phase 2 (`purge`) to remove them.

## Application impact map

| Application | Objects used at runtime | Only in tests | Only in migrations/DDL | Runtime impact of this plan |
|---|---:|---:|---:|---|
| **shop-app** | 9 | 1 | 9 | none (6 planned object(s) appear only in its tests/migrations: tidy those too) |
| **reporting-service** | 4 | 0 | 0 | none |
| **db-routines** | 1 | 0 | 0 | none |

## What this run will do

| # | Object | Kind | Score | Action | Evidence | App references | Reclaims | Rollback |
|---:|---|---|---:|---|---|---|---:|---|
| 1 | `app.v_promo_summary` | view | 75 | moved to schema 'tombstone': any caller now fails fast and visibly | engine does not record reads for this view (lower confidence); only referenced by migrations/DDL (1 place); absent from captured SQL history; every base table (app.legacy_promo_2019) had 0 reads for 1 minute, so the view was not queried either | shop-app: 1 definition | 0 B | instant |
| 2 | `app.customers.fax_number` | column | 75 | renamed; code still selecting it fails fast | every row holds NULL in this column; only referenced by migrations/DDL (1 place); absent from captured SQL history | shop-app: 1 definition | 0 B | instant |
| 3 | `app.order_items.idx_order_items_legacy_sku` | index | 80 | PostgreSQL has no invisible indexes: dropped online, exact DDL kept for rebuild | 0 reads in 1 minute of statistics; the optimizer never chose this index; only referenced by migrations/DDL (1 place); costs 67 index-maintenance writes without serving a read | shop-app: 1 definition | 1.2 MB | instant |
| 4 | `app.orders.idx_orders_legacy_status` | index | 80 | PostgreSQL has no invisible indexes: dropped online, exact DDL kept for rebuild | 0 reads in 1 minute of statistics; the optimizer never chose this index; only referenced by migrations/DDL (1 place); costs 67 index-maintenance writes without serving a read | shop-app: 1 definition | 400.0 KB | instant |
| 5 | `app.tmp_import_batch` | table | 80 | moved to schema 'tombstone': any caller now fails fast and visibly | 0 reads in 1 minute of statistics; no inserts/updates/deletes; only referenced by tests (1 place); absent from captured SQL history | shop-app: 1 definition, 1 test | 8.3 MB | instant |
| 6 | `app.legacy_promo_2019` | table | 90 | moved to schema 'tombstone': any caller now fails fast and visibly | 0 reads in 1 minute of statistics; no inserts/updates/deletes; only referenced by migrations/DDL (2 places); absent from captured SQL history | shop-app: 2 definition | 2.9 MB | instant |

## Needs a human decision (REVIEW)

| Object | Kind | Score | Usage | Looks dead because | Held back because |
|---|---|---:|---|---|---|
| `app.customer_notes_old` | table | 70 | 0 reads 0 writes in 1 minute | 0 reads in 1 minute of statistics; no inserts/updates/deletes; absent from captured SQL history | referenced by shop-app (2) but the database saw 0 reads/writes in 1 minute - likely a dead code path; remove the code first |
| `app.event_outbox` | table | 55 | 0 reads 67 writes in 1 minute | 0 reads in 1 minute of statistics; absent from captured SQL history | write-only: 67 writes but never read (audit/log sink or dead feed?); still written by shop-app (1) but never read: retire the writer first, or keep it as a deliberate sink; referenced by stored routine(s): app.purge_old_outbox |

<details><summary>Kept objects: reasons</summary>

| Reason | Objects |
|---|---:|
| actively read | 6 |
| backs a PRIMARY KEY | 6 |
| protected by rule 'app.audit_*' | 5 |
| enforces a UNIQUE constraint | 1 |
| used by application code | 1 |

</details>

<details><summary>Exact statements to execute</summary>

```sql
-- app.v_promo_summary
CREATE SCHEMA IF NOT EXISTS tombstone;
ALTER VIEW "app"."v_promo_summary" RENAME TO "app__v_promo_summary";
ALTER VIEW "app"."app__v_promo_summary" SET SCHEMA tombstone;
-- app.customers.fax_number
ALTER TABLE "app"."customers" RENAME COLUMN "fax_number" TO "__tombstone_fax_number";
-- app.order_items.idx_order_items_legacy_sku
DROP INDEX CONCURRENTLY IF EXISTS "app"."idx_order_items_legacy_sku";
-- app.orders.idx_orders_legacy_status
DROP INDEX CONCURRENTLY IF EXISTS "app"."idx_orders_legacy_status";
-- app.tmp_import_batch
CREATE SCHEMA IF NOT EXISTS tombstone;
ALTER TABLE "app"."tmp_import_batch" RENAME TO "app__tmp_import_batch";
ALTER TABLE "app"."app__tmp_import_batch" SET SCHEMA tombstone;
-- app.legacy_promo_2019
CREATE SCHEMA IF NOT EXISTS tombstone;
ALTER TABLE "app"."legacy_promo_2019" RENAME TO "app__legacy_promo_2019";
ALTER TABLE "app"."app__legacy_promo_2019" SET SCHEMA tombstone;
```

</details>

<details><summary>Rollback statements</summary>

```sql
-- app.legacy_promo_2019
ALTER TABLE "tombstone"."app__legacy_promo_2019" SET SCHEMA "app";
ALTER TABLE "app"."app__legacy_promo_2019" RENAME TO "legacy_promo_2019";
-- app.tmp_import_batch
ALTER TABLE "tombstone"."app__tmp_import_batch" SET SCHEMA "app";
ALTER TABLE "app"."app__tmp_import_batch" RENAME TO "tmp_import_batch";
-- app.orders.idx_orders_legacy_status
CREATE INDEX CONCURRENTLY idx_orders_legacy_status ON app.orders USING btree (status, legacy_flag);
-- app.order_items.idx_order_items_legacy_sku
CREATE INDEX CONCURRENTLY idx_order_items_legacy_sku ON app.order_items USING btree (lower(sku));
-- app.customers.fax_number
ALTER TABLE "app"."customers" RENAME COLUMN "__tombstone_fax_number" TO "fax_number";
-- app.v_promo_summary
ALTER VIEW "tombstone"."app__v_promo_summary" SET SCHEMA "app";
ALTER VIEW "app"."app__v_promo_summary" RENAME TO "v_promo_summary";
```

</details>

<details><summary>Collector warnings (missing privileges/features lower confidence)</summary>

- optional query skipped: relation "pg_stat_statements" does not exist

</details>
