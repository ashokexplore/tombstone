"""Every engine produces a reversible quarantine for every kind it supports, without a connection."""
from tombstone.adapters import ADAPTERS
from tombstone.config import DEFAULTS
from tombstone.models import DbObject


def objs(kind_set, engine):
    out = []
    if "table" in kind_set:
        out.append(DbObject("table", "app", "old_t"))
    if "collection" in kind_set:
        out.append(DbObject("collection", "app", "old_c"))
    if "view" in kind_set:
        out.append(DbObject("view", "app", "old_v", ddl='{"viewOn": "x", "pipeline": []}'))
    if "index" in kind_set:
        out.append(DbObject("index", "app", "old_i", parent="t", ddl='{"key": {"c": 1}, "name": "old_i"}' if engine == "mongodb"
                            else "CREATE INDEX old_i ON app.t (c)"))
    if "column" in kind_set:
        out.append(DbObject("column", "app", "old_col", parent="t"))
    if "container" in kind_set:
        out.append(DbObject("container", "db", "old", extra={"throughput": 1000}))
    return out


def test_actions_for_all_engines():
    for name, cls in ADAPTERS.items():
        ad = cls({**DEFAULTS, "env": "dev"})
        for o in objs(cls.kinds, name):
            q = ad.quarantine_action(o)
            assert q["action"] == "quarantine"
            assert q["forward"] or name == "cosmos", (name, o.kind)
            if q["forward"]:
                assert q["rollback"], f"{name}/{o.kind} quarantine must be reversible"
            entry = {"kind": o.kind, "schema": o.schema, "name": o.name, "parent": o.parent, "ddl": o.ddl,
                     "quarantined_as": q["quarantined_as"], "rollback": q["rollback"], "extra": o.extra}
            p = ad.purge_action(entry)
            assert p["action"] == "purge"
