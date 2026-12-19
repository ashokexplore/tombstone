# Tombstone plan · `dev` · postgres · phase 2 of 2 (purge)

**6** tombstone(s) were quiet for at least 0 days and will be removed permanently. Reclaims about **12.8 MB**. Plan hash `ed7008c321800b30b8d1ac761705419f23e62613889550ae4a8cfd96330bc4eb`.

| Object | Kind | Quarantined | Days quiet | Statement | Reversible |
|---|---|---|---:|---|---|
| `app.v_promo_summary` | view | 2026-12-19 | 0 | `DROP VIEW "tombstone"."app__v_promo_summary"` | yes |
| `app.customers.fax_number` | column | 2026-12-19 | 0 | `ALTER TABLE "app"."customers" DROP COLUMN "__tombstone_fax_number"` | **NO**: backup hook runs first |
| `app.order_items.idx_order_items_legacy_sku` | index | 2026-12-19 | 0 | `ledger close only` | yes |
| `app.orders.idx_orders_legacy_status` | index | 2026-12-19 | 0 | `ledger close only` | yes |
| `app.legacy_promo_2019` | table | 2026-12-19 | 0 | `DROP TABLE "tombstone"."app__legacy_promo_2019"` | **NO**: backup hook runs first |
| `app.tmp_import_batch` | table | 2026-12-19 | 0 | `DROP TABLE "tombstone"."app__tmp_import_batch"` | **NO**: backup hook runs first |
