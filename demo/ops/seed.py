"""Create the shop schema, load realistic data, then reset usage statistics
so the evidence reflects only the application traffic that follows."""
import sys
from pathlib import Path

import psycopg

MIGRATION = Path(__file__).resolve().parents[1] / "shop-app/db/migrations/V1__schema.sql"

DATA = """
INSERT INTO app.customers (email, name)
    SELECT 'customer' || g || '@example.com', 'Customer ' || g FROM generate_series(1, 5000) g;
INSERT INTO app.orders (customer_id, status, created_at)
    SELECT 1 + (g % 5000), (ARRAY['NEW','PAID','SHIPPED','DONE'])[1 + g % 4],
           now() - (g % 730) * interval '1 day' - (g % 1440) * interval '1 minute'
    FROM generate_series(1, 60000) g;
INSERT INTO app.order_items (order_id, sku, qty)
    SELECT 1 + (g % 60000), 'SKU-' || (g % 500), 1 + g % 3 FROM generate_series(1, 150000) g;
INSERT INTO app.legacy_promo_2019 (code, discount)
    SELECT 'PROMO' || g, (g % 30)::numeric FROM generate_series(1, 40000) g;
INSERT INTO app.tmp_import_batch (batch, payload)
    SELECT g % 10, jsonb_build_object('row', g, 'blob', repeat('x', 200)) FROM generate_series(1, 30000) g;
INSERT INTO app.customer_notes_old (customer_id, note)
    SELECT 1 + g % 5000, 'note ' || g FROM generate_series(1, 20000) g;
INSERT INTO app.audit_events (actor, event) SELECT 'system', 'boot' FROM generate_series(1, 1000);
"""


def seed(dsn: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS app CASCADE")
        c.execute("DROP SCHEMA IF EXISTS tombstone CASCADE")
        try:   # SQL history evidence, if the server preloads it (docker-compose does)
            c.execute("CREATE EXTENSION IF NOT EXISTS pg_stat_statements")
        except psycopg.Error:
            pass
        c.execute(MIGRATION.read_text())
        c.execute(DATA)
        c.execute("ANALYZE")                       # fills pg_stats: reveals the all-NULL / constant columns
        c.execute("SELECT pg_stat_reset()")        # usage counters start now
        try:
            c.execute("SELECT pg_stat_statements_reset()")
        except psycopg.Error:
            pass
    print(f"seeded {psycopg.conninfo.conninfo_to_dict(dsn).get('dbname')}")


if __name__ == "__main__":
    seed(sys.argv[1])
