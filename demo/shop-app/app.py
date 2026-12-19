"""Acme Shop: a tiny web application on PostgreSQL, used to demonstrate Tombstone.

Standard library HTTP server + psycopg, so it runs anywhere:
    SHOP_DB_DSN=postgresql://... python app.py --port 8701
"""
import argparse
import json
import os
import random
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import psycopg

DSN = os.environ.get("SHOP_DB_DSN", "")


def query(sql, params=()):
    with psycopg.connect(DSN) as conn:
        cur = conn.execute(sql, params)
        rows = cur.fetchall() if cur.description else []
        return [list(map(str, r)) for r in rows]


# ---- data access (what Tombstone's code scanner finds) ---------------------
def get_customer(cid):
    return query("SELECT id, email, name FROM app.customers WHERE id = %s", (cid,))


def find_customer_by_email(email):
    return query("SELECT id, email, name FROM app.customers WHERE email = %s", (email,))


def customer_orders(cid):
    return query("""SELECT o.id, o.status, o.created_at, sum(i.qty)
                    FROM app.orders o JOIN app.order_items i ON i.order_id = o.id
                    WHERE o.customer_id = %s GROUP BY o.id, o.status, o.created_at""", (cid,))


def recent_orders():
    return query("SELECT id, status, created_at FROM app.orders "
                 "WHERE created_at > now() - interval '1 day' ORDER BY created_at DESC LIMIT 50")


def top_customers():
    return query("SELECT id, name, orders FROM app.v_customer_dashboard ORDER BY orders DESC LIMIT 10")


def place_order(cid, sku, qty):
    with psycopg.connect(DSN) as conn:
        oid = conn.execute("INSERT INTO app.orders (customer_id, status) VALUES (%s, 'NEW') RETURNING id",
                           (cid,)).fetchone()[0]
        conn.execute("INSERT INTO app.order_items (order_id, sku, qty) VALUES (%s, %s, %s)", (oid, sku, qty))
        conn.execute("INSERT INTO app.audit_events (actor, event) VALUES (%s, %s)", (f"customer:{cid}", "order"))
        conn.execute("INSERT INTO app.event_outbox (topic, body) VALUES ('order.created', %s)",
                     (json.dumps({"order": oid}),))
    return [[str(oid)]]


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass

    def do_GET(self):
        u = urlparse(self.path)
        parts = [p for p in u.path.split("/") if p]
        try:
            if parts == ["health"]:
                return self._send(200, {"ok": query("SELECT 1")[0][0] == "1"})
            if parts[:1] == ["customers"] and len(parts) == 2 and parts[1] == "search":
                return self._send(200, find_customer_by_email(parse_qs(u.query)["email"][0]))
            if parts[:1] == ["customers"] and len(parts) == 2:
                return self._send(200, get_customer(int(parts[1])))
            if parts[:1] == ["customers"] and len(parts) == 3 and parts[2] == "orders":
                return self._send(200, customer_orders(int(parts[1])))
            if parts == ["orders", "recent"]:
                return self._send(200, recent_orders())
            if parts == ["admin", "top-customers"]:
                return self._send(200, top_customers())
            return self._send(404, {"error": "not found"})
        except Exception as e:  # surface DB errors (e.g. a quarantined table) as 500s
            return self._send(500, {"error": str(e).splitlines()[0]})

    def do_POST(self):
        if self.path != "/orders":
            return self._send(404, {"error": "not found"})
        n = int(self.headers.get("Content-Length", 0))
        b = json.loads(self.rfile.read(n) or b"{}")
        try:
            return self._send(201, place_order(b["customer_id"], b.get("sku", f"SKU-{random.randint(1, 500)}"),
                                               b.get("qty", 1)))
        except Exception as e:
            return self._send(500, {"error": str(e).splitlines()[0]})


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8701)
    a = ap.parse_args()
    print(f"Acme Shop on http://127.0.0.1:{a.port}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", a.port), Handler).serve_forever()
