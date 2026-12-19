"""End-to-end test of the whole pipeline against the demo snapshots."""
import json
import shutil
from pathlib import Path

import pytest

from tombstone.cli import main

DEMO = Path(__file__).resolve().parents[1] / "examples" / "snapshot-demo"


@pytest.fixture()
def demo(tmp_path):
    d = tmp_path / "demo"
    shutil.copytree(DEMO, d, ignore=shutil.ignore_patterns("out"))
    return d


def run(*args):
    return main(list(args))


def plan(p: Path) -> dict:
    return json.loads(p.read_text())


def test_dev_plan_contents(demo):
    cfg, out = str(demo / "tombstone.yml"), demo / "out/dev"
    assert run("analyze", "--config", cfg, "--env", "dev", "--out", str(out)) == 0
    fqns = [i["fqn"] for i in plan(out / "plan.json")["items"]]
    # obsolete things are found
    assert "app.legacy_promo_2019" in fqns and "app.tmp_import_batch" in fqns
    assert "app.orders.idx_orders_legacy_status" in fqns and "app.customers.fax_number" in fqns
    # the view is tombstoned before the table it depends on
    assert fqns.index("app.v_promo_summary") < fqns.index("app.legacy_promo_2019")
    # live, protected, constraint and dead-code objects are not
    for keep in ("app.orders", "app.audit_events", "app.orders.orders_pkey", "app.customer_notes_old",
                 "app.legacy_promo_2019.legacy_promo_2019_pkey", "app.v_customer_dashboard"):
        assert keep not in fqns
    findings = {f["fqn"]: f for f in json.loads((out / "findings.json").read_text())}
    assert findings["app.customer_notes_old"]["verdict"] == "REVIEW"
    assert findings["app.audit_events"]["verdict"] == "KEEP"


def test_full_lifecycle(demo):
    cfg, o = str(demo / "tombstone.yml"), demo / "out"
    run("analyze", "--config", cfg, "--env", "dev", "--out", str(o / "dev"))
    h = plan(o / "dev/plan.json")["hash"]

    with pytest.raises(SystemExit):   # wrong hash is refused
        run("apply", "--config", cfg, "--env", "dev", "--plan", str(o / "dev/plan.json"), "--expect-hash", "0" * 64)
    tampered = plan(o / "dev/plan.json")
    tampered["items"][0]["forward"] = ["DROP TABLE app.customers"]
    (o / "tampered.json").write_text(json.dumps(tampered))
    with pytest.raises(SystemExit):   # edited plan is refused even with the right hash
        run("apply", "--config", cfg, "--env", "dev", "--plan", str(o / "tampered.json"), "--expect-hash", h)

    assert run("apply", "--config", cfg, "--env", "dev", "--plan", str(o / "dev/plan.json"), "--expect-hash", h,
               "--out", str(o / "dev")) == 0
    run("ledger", "--config", cfg, "--env", "dev", "--export", str(o / "ledger-dev.json"))

    with pytest.raises(SystemExit):   # uat needs proof from dev
        run("analyze", "--config", cfg, "--env", "uat", "--out", str(o / "uat"))
    run("analyze", "--config", cfg, "--env", "uat", "--out", str(o / "uat"), "--promote-from", str(o / "ledger-dev.json"))
    uat = plan(o / "uat/plan.json")
    assert "app.tmp_import_batch" not in [i["fqn"] for i in uat["items"]]   # still used in UAT
    assert "Used differently here" in (o / "uat/report.md").read_text()

    run("apply", "--config", cfg, "--env", "uat", "--plan", str(o / "uat/plan.json"), "--expect-hash", uat["hash"],
        "--out", str(o / "uat"))
    run("rollback", "--config", cfg, "--env", "uat", "--item", "app.orders.idx_orders_legacy_status", "--reason", "INC-1")
    run("analyze", "--config", cfg, "--env", "uat", "--out", str(o / "uat2"), "--promote-from", str(o / "ledger-dev.json"))
    assert "app.orders.idx_orders_legacy_status" not in [i["fqn"] for i in plan(o / "uat2/plan.json")["items"]]

    run("analyze", "--config", cfg, "--env", "dev", "--phase", "purge", "--out", str(o / "purge"))
    p = plan(o / "purge/plan.json")
    assert len(p["items"]) == 6
    assert run("apply", "--config", cfg, "--env", "dev", "--plan", str(o / "purge/plan.json"),
               "--expect-hash", p["hash"], "--out", str(o / "purge")) == 0
    statuses = {e["status"] for e in json.loads((o / "ledger.dev.json").read_text())}
    assert statuses == {"PURGED"}


def test_drift_guard(demo):
    cfg, o = str(demo / "tombstone.yml"), demo / "out"
    run("analyze", "--config", cfg, "--env", "dev", "--out", str(o / "dev"))
    p = plan(o / "dev/plan.json")
    snap = demo / "snapshots/dev.json"
    data = json.loads(snap.read_text())
    for obj in data["objects"]:
        if obj["name"] == "tmp_import_batch":
            obj["usage"]["reads"] = 3          # someone used it after approval
    snap.write_text(json.dumps(data))
    run("apply", "--config", cfg, "--env", "dev", "--plan", str(o / "dev/plan.json"), "--expect-hash", p["hash"],
        "--out", str(o / "dev"))
    res = json.loads((o / "dev/apply-dev.json").read_text())
    assert [s["fqn"] for s in res["skipped"]] == ["app.tmp_import_batch"]
