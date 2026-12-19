from .base import Adapter
from .cosmos import CosmosAdapter
from .mongodb import MongoAdapter
from .oracle import OracleAdapter
from .postgres import PostgresAdapter
from .sqlserver import SqlServerAdapter

ADAPTERS: dict[str, type[Adapter]] = {
    "postgres": PostgresAdapter,
    "oracle": OracleAdapter,
    "sqlserver": SqlServerAdapter,
    "mongodb": MongoAdapter,
    "cosmos": CosmosAdapter,
}


def get_adapter(cfg: dict) -> Adapter:
    if cfg["engine"] == "snapshot":
        from .snapshot import SnapshotAdapter
        return SnapshotAdapter(cfg)
    try:
        return ADAPTERS[cfg["engine"]](cfg)
    except KeyError:
        raise SystemExit(f"unknown engine '{cfg['engine']}'. choose: {', '.join(ADAPTERS)} or snapshot")
