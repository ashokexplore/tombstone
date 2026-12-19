"""Azure Cosmos DB for NoSQL adapter (azure-cosmos, optional azure-monitor-query).

Cosmos has no per-container read counters inside the database, so evidence
comes from:
  * last write time  - MAX(_ts) per container (cheap: _ts is indexed by default)
  * document count   - optional (costs RUs on big containers)
  * Azure Monitor    - TotalRequests split by CollectionName / OperationType
                       (set connection.metrics_resource_id; needs Monitoring Reader)
Without Azure Monitor, reads are "unknown" and nothing reaches CLEANUP on its
own - it lands in REVIEW, which is the honest answer.

Quarantine: Cosmos cannot rename a container, so quarantine = drop dedicated
throughput to the minimum (saves money immediately, data untouched, rollback
restores the old RU/s). Purge = delete container. With continuous backup
enabled a deleted container can be point-in-time restored.
For Cosmos DB for MongoDB use engine: mongodb.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from ..config import secret
from ..models import CONTAINER, DbObject, Usage
from .base import Adapter, action

LEDGER = "tombstone-ledger"
READ_OPS = {"Read", "Query", "ReadFeed", "SqlQuery"}


def op(**kw) -> str:
    return json.dumps(kw)


class CosmosAdapter(Adapter):
    engine = "cosmos"
    kinds = (CONTAINER,)

    def connect(self) -> None:
        from azure.cosmos import CosmosClient  # type: ignore
        c = self.cfg["connection"]
        key = secret(c, "key")
        if key:
            self.client = CosmosClient(secret(c, "endpoint"), credential=key)
        else:   # managed identity / OIDC federated credential from the GitHub runner
            from azure.identity import DefaultAzureCredential  # type: ignore
            self.client = CosmosClient(secret(c, "endpoint"), credential=DefaultAzureCredential())
        self.schemas = self.schemas or [secret(c, "database")]
        self.conn = None

    def close(self) -> None:
        pass

    def _metrics(self, days: int) -> dict[str, dict[str, int]]:
        rid = secret(self.cfg["connection"], "metrics_resource_id")
        if not rid:
            return {}
        try:
            from azure.identity import DefaultAzureCredential  # type: ignore
            from azure.monitor.query import MetricAggregationType, MetricsQueryClient  # type: ignore
        except ImportError:
            return {}
        client = MetricsQueryClient(DefaultAzureCredential())
        res = client.query_resource(rid, ["TotalRequests"], timespan=timedelta(days=days),
                                    granularity=timedelta(days=1), aggregations=[MetricAggregationType.COUNT],
                                    filter="CollectionName eq '*' and OperationType eq '*'")
        out: dict[str, dict[str, int]] = {}
        for m in res.metrics:
            for ts in m.timeseries:
                md = {k.lower(): v for k, v in ts.metadata_values.items()}
                coll, kind = md.get("collectionname"), md.get("operationtype")
                total = int(sum((p.count or 0) for p in ts.data))
                bucket = "reads" if kind in READ_OPS else "writes"
                out.setdefault(coll, {"reads": 0, "writes": 0})[bucket] += total
        return out

    def discover(self) -> list[DbObject]:
        days = min(int(self.cfg["connection"].get("metrics_days", 90)), 93)
        metrics = self._metrics(days)
        objs = []
        for dbn in self.schemas:
            db = self.client.get_database_client(dbn)
            for props in db.list_containers():
                name = props["id"]
                if name == LEDGER:
                    continue
                cont = db.get_container_client(name)
                last_ts = None
                try:
                    r = list(cont.query_items("SELECT TOP 1 c._ts FROM c ORDER BY c._ts DESC",
                                              enable_cross_partition_query=True))
                    last_ts = datetime.fromtimestamp(r[0]["_ts"], timezone.utc).isoformat() if r else None
                except Exception:
                    pass
                count = None
                if self.cfg["connection"].get("count_documents"):
                    count = list(cont.query_items("SELECT VALUE COUNT(1) FROM c", enable_cross_partition_query=True))[0]
                ru = None
                try:
                    t = cont.get_throughput()
                    ru = t.offer_throughput or (t.properties.get("content", {}).get("offerAutopilotSettings") or {})
                except Exception:
                    pass   # shared database throughput or serverless
                m = metrics.get(name)
                o = DbObject(CONTAINER, dbn, name, rows=count,
                             flags=[],
                             usage=Usage(m["reads"] if m else None, m["writes"] if m else None, None, last_ts,
                                         days if metrics else None,
                                         "Azure Monitor TotalRequests" if m else "MAX(_ts) only"),
                             extra={"throughput": ru, "partition_key": props.get("partitionKey"),
                                    "default_ttl": props.get("defaultTtl")})
                if o.usage.writes is None and last_ts is None:
                    o.usage.writes = 0
                objs.append(o)
        return objs

    def quarantine_usage(self, entry: dict) -> Usage | None:
        m = self._metrics(max(1, int(entry.get("age_days", 1)))).get(entry["name"])
        return Usage(m["reads"], m["writes"], source="Azure Monitor") if m else None

    # ------------------------------------------------------------------ actions
    def quarantine_action(self, obj: DbObject) -> dict:
        ru = obj.extra.get("throughput")
        if isinstance(ru, int) and ru > 400:
            return action("quarantine", [op(op="set_throughput", db=obj.schema, container=obj.name, value=400)],
                          [op(op="set_throughput", db=obj.schema, container=obj.name, value=ru)],
                          note=f"dedicated throughput {ru} -> 400 RU/s (cost saved now, data untouched)")
        return action("quarantine", [], [], note="shared/serverless/autoscale throughput: ledger-only mark; "
                                                 "Cosmos cannot rename containers")

    def purge_action(self, entry: dict) -> dict:
        return action("purge", [op(op="delete_container", db=entry["schema"], container=entry["name"])], [],
                      reversible=False, note="restorable only via continuous-backup point-in-time restore")

    def execute(self, statements: list[str]) -> None:
        for s in statements:
            st = json.loads(s)
            db = self.client.get_database_client(st["db"])
            if st["op"] == "set_throughput":
                db.get_container_client(st["container"]).replace_throughput(st["value"])
            elif st["op"] == "delete_container":
                db.delete_container(st["container"])
            else:
                raise ValueError(st["op"])

    # ------------------------------------------------------------------ ledger
    def _ledger(self):
        from azure.cosmos import PartitionKey  # type: ignore
        db = self.client.get_database_client(self.schemas[0])
        return db.create_container_if_not_exists(LEDGER, partition_key=PartitionKey(path="/id"))

    def ledger_list(self) -> list[dict]:
        return [d["entry"] for d in self._ledger().read_all_items()]

    def ledger_put(self, entry: dict) -> None:
        self._ledger().upsert_item({"id": entry["item_id"], "entry": entry})
