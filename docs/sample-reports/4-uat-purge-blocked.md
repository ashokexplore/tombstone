# Tombstone plan · `uat` · postgres · phase 2 of 2 (purge)

**4** tombstone(s) were quiet for at least 0 days and will be removed permanently. Reclaims about **1.6 MB**. Plan hash `38ef01deb380a8fd9234c1ccd0dacbaedb95c03d7d0e4ce6590ea7038ee8fce4`.

| Object | Kind | Quarantined | Days quiet | Statement | Reversible |
|---|---|---|---:|---|---|
| `app.v_promo_summary` | view | 2026-12-19 | 0 | `DROP VIEW "tombstone"."app__v_promo_summary"` | yes |
| `app.customers.fax_number` | column | 2026-12-19 | 0 | `ALTER TABLE "app"."customers" DROP COLUMN "__tombstone_fax_number"` | **NO**: backup hook runs first |
| `app.order_items.idx_order_items_legacy_sku` | index | 2026-12-19 | 0 | `ledger close only` | yes |
| `app.orders.idx_orders_legacy_status` | index | 2026-12-19 | 0 | `ledger close only` | yes |

## Accessed while quarantined: do not purge, roll back

| Object | Finding |
|---|---|
| `app.legacy_promo_2019` | accessed 1 time(s) while quarantined - something still needs it: roll it back |
