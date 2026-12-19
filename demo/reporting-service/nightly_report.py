"""Nightly management report: a second application on the same database."""
import os
import sys

import psycopg

DASHBOARD_SQL = "SELECT id, name, orders FROM app.v_customer_dashboard ORDER BY orders DESC LIMIT 100"
REVENUE_SQL = """
    SELECT date_trunc('month', o.created_at) AS month, sum(i.qty) AS units
    FROM app.orders o JOIN app.order_items i ON i.order_id = o.id
    GROUP BY 1 ORDER BY 1
"""


def main(dsn):
    with psycopg.connect(dsn) as conn:
        top = conn.execute(DASHBOARD_SQL).fetchall()
        rev = conn.execute(REVENUE_SQL).fetchall()
    print(f"report: {len(top)} top customers, {len(rev)} months of revenue")


if __name__ == "__main__":
    main(os.environ.get("SHOP_DB_DSN") or sys.argv[1])
