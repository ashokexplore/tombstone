def test_dashboard_sql_mentions_view():
    from reports.dashboard import DASHBOARD_SQL
    assert "v_customer_dashboard" in DASHBOARD_SQL
