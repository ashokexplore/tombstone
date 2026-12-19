"""Simulate real users of Acme Shop by calling its HTTP API."""
import json
import random
import sys
import urllib.request


def call(base, path, body=None):
    req = urllib.request.Request(base + path, data=json.dumps(body).encode() if body else None,
                                 headers={"Content-Type": "application/json"}, method="POST" if body else "GET")
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.status


def run(base: str, n: int = 300, seed: int = 7) -> None:
    rnd = random.Random(seed)
    for _ in range(n):
        cid = rnd.randint(1, 5000)
        rnd.choice([
            lambda: call(base, f"/customers/{cid}"),
            lambda: call(base, f"/customers/search?email=customer{cid}@example.com"),
            lambda: call(base, f"/customers/{cid}/orders"),
            lambda: call(base, "/orders/recent"),
            lambda: call(base, "/admin/top-customers"),
            lambda: call(base, "/orders", {"customer_id": cid, "qty": rnd.randint(1, 4)}),
        ])()
    print(f"traffic: {n} requests to {base}")


if __name__ == "__main__":
    run(sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 300)
