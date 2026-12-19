"""Post-apply smoke test: every user-facing endpoint must still answer 2xx."""
import json
import sys
import urllib.error
import urllib.request

CHECKS = [("GET", "/health"), ("GET", "/customers/42"), ("GET", "/customers/search?email=customer42@example.com"),
          ("GET", "/customers/42/orders"), ("GET", "/orders/recent"), ("GET", "/admin/top-customers"),
          ("POST", "/orders")]


def smoke(base: str) -> bool:
    ok = True
    for method, path in CHECKS:
        data = json.dumps({"customer_id": 42}).encode() if method == "POST" else None
        req = urllib.request.Request(base + path, data=data, method=method, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                status = r.status
        except urllib.error.HTTPError as e:
            status = e.code
        good = 200 <= status < 300
        ok &= good
        print(f"  {'PASS' if good else 'FAIL'} {status} {method} {path}")
    return ok


if __name__ == "__main__":
    sys.exit(0 if smoke(sys.argv[1]) else 1)
