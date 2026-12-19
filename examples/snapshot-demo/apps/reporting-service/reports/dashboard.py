"""Nightly management dashboard."""
DASHBOARD_SQL = "SELECT * FROM app.v_customer_dashboard ORDER BY orders DESC LIMIT 100"
REVENUE_SQL = """
    SELECT date_trunc('month', o.created_at) m, sum(i.qty)
    FROM app.orders o JOIN app.order_items i ON i.order_id = o.id GROUP BY 1
"""
