"""MongoDB adapter (pymongo). Also works for Azure Cosmos DB for MongoDB (vCore).

Telemetry: $collStats.latencyStats (since mongod start), $indexStats
(per index, with its own 'since'), system.profile when profiling is on.
NOTE: in a replica set / sharded cluster $indexStats and latencyStats are per
member - point the connection at each member (or run per environment against
the primary and the read-preference secondaries) before trusting a zero.

Reversible-first: indexes are hidden (collMod hidden:true, 4.4+), collections
renamed to tombstone__<name>. Statements are JSON: {"db": ..., "cmd": {...}}.
"""
from __future__ import annotations

import json

from ..config import secret
from ..models import COLLECTION, INDEX, VIEW, DbObject, Usage
from .base import Adapter, action, days_since, now_iso

PREFIX = "tombstone__"
LEDGER = "tombstone_ledger"


def cmd(db: str, c: dict) -> str:
    return json.dumps({"db": db, "cmd": c}, default=str)


class MongoAdapter(Adapter):
    engine = "mongodb"
    kinds = (COLLECTION, VIEW, INDEX)

    def connect(self) -> None:
        from pymongo import MongoClient  # type: ignore
        uri = secret(self.cfg["connection"], "uri")
        if not uri:
            raise RuntimeError("mongodb: set connection.uri or connection.uri_env")
        self.conn = MongoClient(uri)
        self.schemas = self.schemas or [d for d in self.conn.list_database_names()
                                        if d not in ("admin", "local", "config")]

    def discover(self) -> list[DbObject]:
        try:
            uptime_days = round(self.conn.admin.command("serverStatus")["uptime"] / 86400, 1)
        except Exception:
            uptime_days = None
        objs: dict[str, DbObject] = {}
        for dbn in self.schemas:
            db = self.conn[dbn]
            for info in db.list_collections():
                name, typ = info["name"], info.get("type", "collection")
                if name.startswith("system.") or name.startswith(PREFIX) or name == LEDGER:
                    continue
                if typ == "view":
                    o = DbObject(VIEW, dbn, name, depends_on=[f"{dbn}.{info['options'].get('viewOn')}"],
                                 ddl=json.dumps(info["options"], default=str),
                                 usage=Usage(None, None, None, None, uptime_days, "views have no counters"))
                    objs[o.fqn] = o
                    continue
                reads = writes = size = count = 0
                try:
                    for st in db[name].aggregate([{"$collStats": {"latencyStats": {}, "storageStats": {}}}]):
                        ls, ss = st.get("latencyStats", {}), st.get("storageStats", {})
                        reads += ls.get("reads", {}).get("ops", 0) + ls.get("commands", {}).get("ops", 0)
                        writes += ls.get("writes", {}).get("ops", 0)
                        size += ss.get("storageSize", 0) + ss.get("totalIndexSize", 0)
                        count += ss.get("count", 0)
                except Exception:
                    reads = writes = None
                o = DbObject(COLLECTION, dbn, name, size_bytes=size, rows=count,
                             usage=Usage(reads, writes, None, None, uptime_days, "$collStats.latencyStats"),
                             extra={"capped": info.get("options", {}).get("capped", False)})
                objs[o.fqn] = o
                try:
                    stats = list(db[name].aggregate([{"$indexStats": {}}]))
                except Exception:
                    stats = []
                for ix in stats:
                    spec = ix.get("spec", {"key": ix.get("key"), "name": ix["name"]})
                    flags = []
                    if ix["name"] == "_id_":
                        flags.append("primary_key")
                    if spec.get("unique"):
                        flags.append("unique")
                    if "expireAfterSeconds" in spec:
                        flags.append("ttl")
                    acc = ix.get("accesses", {})
                    io = DbObject(INDEX, dbn, ix["name"], parent=name, flags=flags,
                                  ddl=json.dumps(spec, default=str),
                                  usage=Usage(int(acc.get("ops", 0)), writes, None, None,
                                              days_since(acc.get("since")) if acc.get("since") else uptime_days,
                                              "$indexStats"), extra={"hidden": spec.get("hidden", False)})
                    objs[io.fqn] = io
        for o in list(objs.values()):
            for dep in o.depends_on:
                if dep in objs:
                    objs[dep].dependents.append(o.fqn)
        return list(objs.values())

    def query_log(self) -> list[str]:
        lim = int(self.cfg["query_log"]["limit"])
        out: list[str] = []
        for dbn in self.schemas:
            try:
                for d in self.conn[dbn]["system.profile"].find({}, {"ns": 1}).limit(lim):
                    out.append(d.get("ns", "").split(".", 1)[-1])
            except Exception:
                pass
        return out

    def quarantine_usage(self, entry: dict) -> Usage | None:
        if entry["kind"] != COLLECTION:
            return None
        try:
            st = next(self.conn[entry["schema"]][entry["quarantined_as"]].aggregate(
                [{"$collStats": {"latencyStats": {}}}]))
            return Usage(st["latencyStats"]["reads"]["ops"], st["latencyStats"]["writes"]["ops"],
                         source="$collStats")
        except Exception:
            return None

    # ------------------------------------------------------------------ actions
    def quarantine_action(self, obj: DbObject) -> dict:
        d, n = obj.schema, obj.name
        if obj.kind == INDEX:
            return action("quarantine", [cmd(d, {"collMod": obj.parent, "index": {"name": n, "hidden": True}})],
                          [cmd(d, {"collMod": obj.parent, "index": {"name": n, "hidden": False}})],
                          note="hidden from the planner, still maintained: instant rollback")
        if obj.kind == COLLECTION:
            q = PREFIX + n
            return action("quarantine", [cmd("admin", {"renameCollection": f"{d}.{n}", "to": f"{d}.{q}"})],
                          [cmd("admin", {"renameCollection": f"{d}.{q}", "to": f"{d}.{n}"})], quarantined_as=q,
                          note="renamed; NOTE: a find() on a missing collection returns empty instead of failing, "
                               "watch app error rates and empty-result alarms")
        if obj.kind == VIEW:
            opts = json.loads(obj.ddl or "{}")
            return action("quarantine", [cmd(d, {"drop": n})],
                          [cmd(d, {"create": n, "viewOn": opts.get("viewOn"), "pipeline": opts.get("pipeline", [])})],
                          note="views hold no data; definition saved")
        raise ValueError(obj.kind)

    def purge_action(self, entry: dict) -> dict:
        kind, d, n, q = entry["kind"], entry["schema"], entry["name"], entry.get("quarantined_as")
        if kind == INDEX:
            spec = json.loads(entry.get("ddl") or "{}")
            spec.pop("hidden", None)
            spec.pop("v", None)
            return action("purge", [cmd(d, {"dropIndexes": entry["parent"], "index": n})],
                          [cmd(d, {"createIndexes": entry["parent"], "indexes": [spec]})])
        if kind == COLLECTION:
            return action("purge", [cmd(d, {"drop": q})], [], reversible=False,
                          note="restore only from the pre-purge mongodump/snapshot")
        if kind == VIEW:
            return action("purge", [], entry.get("rollback") or [], note="already dropped during quarantine")
        raise ValueError(kind)

    def execute(self, statements: list[str]) -> None:
        for s in statements:
            st = json.loads(s)
            self.conn[st["db"]].command(st["cmd"])

    # ------------------------------------------------------------------ ledger
    def _ledger(self):
        return self.conn[self.schemas[0]][LEDGER]

    def ledger_list(self) -> list[dict]:
        return [{k: v for k, v in d.items() if k != "_id"} for d in self._ledger().find({})]

    def ledger_put(self, entry: dict) -> None:
        self._ledger().replace_one({"_id": entry["item_id"]}, {**entry, "_id": entry["item_id"],
                                                               "updated_at": entry.get("updated_at") or now_iso()},
                                   upsert=True)

