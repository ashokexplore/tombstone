"""Offline engine: analyse a JSON snapshot taken with `tombstone snapshot`.

Lets you review a production database's evidence without a live connection
(or test the whole pipeline). The snapshot records which real dialect it came
from, so the generated plan contains that engine's real SQL. `apply` against a
snapshot only simulates: statements are written to a log, the ledger to a file.
"""
from __future__ import annotations

import json
from pathlib import Path

from ..models import DbObject, Usage
from .base import Adapter


class SnapshotAdapter(Adapter):
    engine = "snapshot"

    def __init__(self, cfg: dict):
        super().__init__(cfg)
        from . import ADAPTERS
        path = Path(cfg["connection"]["file"])
        self.path = path if path.is_absolute() else Path(cfg["config_dir"]) / path
        self.data = json.loads(self.path.read_text())
        self.dialect = ADAPTERS[self.data["engine"]](cfg)
        self.engine = f"{self.data['engine']} (snapshot)"
        lf = cfg["ledger"].get("file") or str(self.path.with_suffix(f".{cfg['env']}.ledger.json"))
        self.ledger_path = Path(lf) if Path(lf).is_absolute() else Path(cfg["config_dir"]) / lf
        self.exec_log = self.ledger_path.with_suffix(".executed.sql")

    def connect(self) -> None:
        pass

    def discover(self) -> list[DbObject]:
        return [DbObject.from_dict(o) for o in self.data["objects"]]

    def routines(self) -> list[tuple[str, str]]:
        return [tuple(r) for r in self.data.get("routines", [])]

    def query_log(self) -> list[str]:
        return self.data.get("query_log", [])

    def quarantine_usage(self, entry: dict) -> Usage | None:
        u = self.data.get("quarantine_usage", {}).get(entry["fqn"])
        return Usage(**u) if u else Usage(0, 0, source="snapshot")

    def quarantine_action(self, obj: DbObject) -> dict:
        return self.dialect.quarantine_action(obj)

    def purge_action(self, entry: dict) -> dict:
        return self.dialect.purge_action(entry)

    def execute(self, statements: list[str]) -> None:
        with self.exec_log.open("a") as f:
            for s in statements:
                f.write(s.rstrip(";") + ";\n")

    def ledger_list(self) -> list[dict]:
        return json.loads(self.ledger_path.read_text()) if self.ledger_path.exists() else []

    def ledger_put(self, entry: dict) -> None:
        rows = [r for r in self.ledger_list() if r["item_id"] != entry["item_id"]] + [entry]
        self.ledger_path.write_text(json.dumps(rows, indent=2, default=str))
