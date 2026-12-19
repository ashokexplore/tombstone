"""Builds the demo dev/uat snapshots (PostgreSQL dialect) used by the walkthrough and tests.

In real use you never write these by hand: `tombstone snapshot --env prod --out prod.json`
captures them from a live database.
"""
import copy
import json
from pathlib import Path

W = 120.0   # days since pg_stat_database.stats_reset

def t(name, reads, writes, size_mb, rows, **kw):
    return {"kind": "table", "schema": "app", "name": name, "size_bytes": int(size_mb * 1024 * 1024), "rows": rows,
            "usage": {"reads": reads, "writes": writes, "window_days": W, "source": "pg_stat_user_tables"}, **kw}

def ix(name, table, reads, writes, size_mb, ddl, flags=()):
    return {"kind": "index", "schema": "app", "name": name, "parent": table, "size_bytes": int(size_mb * 1024 * 1024),
            "flags": list(flags), "ddl": ddl,
            "usage": {"reads": reads, "writes": writes, "window_days": W, "source": "pg_stat_user_indexes"}}

def v(name, depends_on, ddl):
    return {"kind": "view", "schema": "app", "name": name, "depends_on": depends_on, "ddl": ddl,
            "usage": {"window_days": W, "source": "pg_views (no runtime counters)"}}

def col(name, table, flag):
    return {"kind": "column", "schema": "app", "name": name, "parent": table, "flags": [flag],
            "usage": {"source": "pg_stats"}}

dev = {
    "engine": "postgres", "schemas": ["app"],
    "objects": [
        t("customers", 1_250_000, 40_000, 820, 1_900_000, dependents=["app.orders", "app.v_customer_dashboard"]),
        t("orders", 9_800_000, 2_100_000, 6_400, 14_000_000, dependents=["app.order_items", "app.v_customer_dashboard"],
          depends_on=["app.customers"]),
        t("order_items", 7_200_000, 3_900_000, 9_100, 52_000_000, depends_on=["app.orders"]),
        t("legacy_promo_2019", 0, 0, 1_450, 3_100_000, dependents=["app.v_promo_summary"]),
        t("tmp_import_batch", 0, 0, 2_300, 880_000),
        t("customer_notes_old", 0, 0, 640, 410_000),
        t("audit_events", 0, 6_500_000, 12_800, 61_000_000),
        t("event_outbox", 0, 48_000, 35, 48_000),
        ix("customers_pkey", "customers", 990_000, 40_000, 41, "CREATE UNIQUE INDEX customers_pkey ON app.customers USING btree (id)", ["primary_key", "unique"]),
        ix("customers_email_key", "customers", 210_000, 40_000, 88, "CREATE UNIQUE INDEX customers_email_key ON app.customers USING btree (email)", ["unique"]),
        ix("orders_pkey", "orders", 4_400_000, 2_100_000, 300, "CREATE UNIQUE INDEX orders_pkey ON app.orders USING btree (id)", ["primary_key", "unique"]),
        ix("idx_orders_customer_id", "orders", 5_100_000, 2_100_000, 310, "CREATE INDEX idx_orders_customer_id ON app.orders USING btree (customer_id)", ["fk_support"]),
        ix("idx_orders_legacy_status", "orders", 0, 2_100_000, 420, "CREATE INDEX idx_orders_legacy_status ON app.orders USING btree (status, legacy_flag)"),
        ix("idx_orders_created_at_dup", "orders", 0, 2_100_000, 305, "CREATE INDEX idx_orders_created_at_dup ON app.orders USING btree (created_at)"),
        ix("idx_orders_created_at", "orders", 380_000, 2_100_000, 305, "CREATE INDEX idx_orders_created_at ON app.orders USING btree (created_at)"),
        ix("legacy_promo_2019_pkey", "legacy_promo_2019", 0, 0, 70, "CREATE UNIQUE INDEX legacy_promo_2019_pkey ON app.legacy_promo_2019 USING btree (id)", ["primary_key", "unique"]),
        v("v_promo_summary", ["app.legacy_promo_2019"], " SELECT code, discount FROM app.legacy_promo_2019;"),
        v("v_customer_dashboard", ["app.customers", "app.orders"], " SELECT c.id, c.name, count(o.id) AS orders FROM app.customers c LEFT JOIN app.orders o ON o.customer_id = c.id GROUP BY c.id, c.name;"),
        col("fax_number", "customers", "all_null"),
        col("legacy_flag", "orders", "constant"),
    ],
    "routines": [["app.purge_old_outbox", "BEGIN\n  DELETE FROM app.event_outbox WHERE id < (SELECT max(id) - 100000 FROM app.event_outbox);\nEND;"]],
    "query_log": [
        "SELECT o.* FROM app.orders o JOIN app.order_items i ON i.order_id = o.id WHERE o.customer_id = $1",
        "SELECT * FROM app.v_customer_dashboard ORDER BY orders DESC LIMIT $1",
        "INSERT INTO app.audit_events(actor, event, at) VALUES ($1, $2, now())",
        "SELECT id, email, name FROM app.customers WHERE email = $1",
    ],
}

# UAT: same schema, but a UAT-only data-load job still reads tmp_import_batch
uat = copy.deepcopy(dev)
for o in uat["objects"]:
    if o["name"] == "tmp_import_batch":
        o["usage"]["reads"] = 312
        o["usage"]["writes"] = 880_000
uat["query_log"].append("INSERT INTO app.orders SELECT * FROM app.tmp_import_batch WHERE batch = $1")

here = Path(__file__).parent
(here / "snapshots").mkdir(exist_ok=True)
(here / "snapshots/dev.json").write_text(json.dumps(dev, indent=1))
(here / "snapshots/uat.json").write_text(json.dumps(uat, indent=1))
print("wrote snapshots/dev.json, snapshots/uat.json")
