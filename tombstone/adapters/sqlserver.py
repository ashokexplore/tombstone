"""SQL Server / Azure SQL adapter (pyodbc).

Telemetry: sys.dm_db_index_usage_stats (since instance start - it is reset on
restart, failover and database detach), sys.dm_db_partition_stats for size,
Query Store (fallback sys.dm_exec_query_stats) for SQL history,
sys.sql_modules for procedure/function/trigger references,
sys.sql_expression_dependencies + sys.foreign_keys for the dependency graph.

Reversible-first: non-clustered indexes are DISABLEd (REBUILD restores them),
tables and views are transferred to the [tombstone] schema.
Permissions: VIEW SERVER STATE (or VIEW DATABASE STATE on Azure SQL).
"""
from __future__ import annotations

from ..config import secret
from ..models import INDEX, TABLE, VIEW, DbObject, Usage
from .base import QUARANTINE_SCHEMA as QS
from .base import SqlAdapter, action, days_since, iso


def qi(name: str) -> str:
    return "[" + name.replace("]", "]]") + "]"


def qn(schema: str, name: str) -> str:
    return f"{qi(schema)}.{qi(name)}"


def lit(s: str) -> str:
    return "N'" + s.replace("'", "''") + "'"


class SqlServerAdapter(SqlAdapter):
    engine = "sqlserver"
    kinds = (TABLE, VIEW, INDEX)
    paramstyle = "?"
    ledger_table = f"{QS}.ledger"
    ledger_ddl = [f"IF SCHEMA_ID('{QS}') IS NULL EXEC('CREATE SCHEMA {QS}')",
                  f"IF OBJECT_ID('{QS}.ledger') IS NULL CREATE TABLE {QS}.ledger (item_id NVARCHAR(64) PRIMARY KEY, "
                  "fqn NVARCHAR(512), status NVARCHAR(32), updated_at NVARCHAR(40), payload NVARCHAR(MAX))"]

    def connect(self) -> None:
        import pyodbc  # type: ignore
        cs = secret(self.cfg["connection"], "connection_string")
        if not cs:
            raise RuntimeError("sqlserver: set connection.connection_string or connection.connection_string_env")
        self.conn = pyodbc.connect(cs)
        self.schemas = self.schemas or [r["name"] for r in self.q(
            f"SELECT name FROM sys.schemas WHERE schema_id < 16384 AND name NOT IN "
            f"('sys', 'INFORMATION_SCHEMA', 'guest', '{QS}')")]

    def _window(self) -> float | None:
        r = self.try_q("SELECT sqlserver_start_time t FROM sys.dm_os_sys_info")
        return days_since(r[0]["t"]) if r else None

    # ------------------------------------------------------------------ evidence
    def discover(self) -> list[DbObject]:
        win = self._window()
        inl, sch = self.in_list(self.schemas)
        objs: dict[str, DbObject] = {}
        rows = self.q(f"""
            SELECT s.name sch, o.name tbl, o.object_id, i.index_id, i.name idx, i.type_desc,
                   i.is_primary_key, i.is_unique, i.is_unique_constraint, i.is_disabled, i.has_filter,
                   ISNULL(u.user_seeks,0) + ISNULL(u.user_scans,0) + ISNULL(u.user_lookups,0) reads,
                   ISNULL(u.user_updates,0) writes,
                   (SELECT MAX(v) FROM (VALUES (u.last_user_seek), (u.last_user_scan), (u.last_user_lookup)) x(v)) last_read,
                   u.last_user_update last_write,
                   (SELECT SUM(ps.used_page_count) * 8192 FROM sys.dm_db_partition_stats ps
                     WHERE ps.object_id = i.object_id AND ps.index_id = i.index_id) size,
                   (SELECT SUM(ps.row_count) FROM sys.dm_db_partition_stats ps
                     WHERE ps.object_id = i.object_id AND ps.index_id = i.index_id) rows_
            FROM sys.indexes i JOIN sys.objects o ON o.object_id = i.object_id AND o.type = 'U' AND o.is_ms_shipped = 0
            JOIN sys.schemas s ON s.schema_id = o.schema_id
            LEFT JOIN sys.dm_db_index_usage_stats u ON u.database_id = DB_ID() AND u.object_id = i.object_id
                 AND u.index_id = i.index_id
            WHERE s.name IN ({inl}) AND i.type IN (0, 1, 2, 5, 6)""", sch)
        tbl_writes: dict[str, int] = {}
        for r in rows:
            if r["index_id"] in (0, 1):   # heap or clustered index == the table itself
                o = DbObject(TABLE, r["sch"], r["tbl"], size_bytes=int(r["size"] or 0), rows=int(r["rows_"] or 0),
                             usage=Usage(int(r["reads"]), int(r["writes"]), iso(r["last_read"]), iso(r["last_write"]),
                                         win, "sys.dm_db_index_usage_stats"), extra={"object_id": r["object_id"]})
                prev = objs.get(o.fqn)
                if prev:   # aggregate reads across the table's indexes
                    o.usage.reads = (o.usage.reads or 0) + (prev.usage.reads or 0)
                objs[o.fqn] = o
                tbl_writes[o.fqn] = int(r["writes"])
        for r in rows:
            fq_t = f"{r['sch']}.{r['tbl']}"
            if r["index_id"] in (0, 1):
                continue
            objs[fq_t].usage.reads = (objs[fq_t].usage.reads or 0) + int(r["reads"])  # nc index reads = table reads
            flags = []
            if r["is_primary_key"]:
                flags.append("primary_key")
            if r["is_unique"] or r["is_unique_constraint"]:
                flags.append("unique")
            o = DbObject(INDEX, r["sch"], r["idx"], parent=r["tbl"], size_bytes=int(r["size"] or 0), flags=flags,
                         usage=Usage(int(r["reads"]), int(r["writes"]), iso(r["last_read"]), iso(r["last_write"]),
                                     win, "sys.dm_db_index_usage_stats"),
                         extra={"type": r["type_desc"], "disabled": bool(r["is_disabled"])})
            objs[o.fqn] = o
        for r in rows:   # clustered index on a table: the table itself, never a candidate on its own
            if r["index_id"] == 1:
                o = DbObject(INDEX, r["sch"], r["idx"], parent=r["tbl"], flags=["clustered"] +
                             (["primary_key"] if r["is_primary_key"] else []),
                             usage=Usage(int(r["reads"]), int(r["writes"]), None, None, win, "clustered"))
                objs[o.fqn] = o

        for r in self.q(f"SELECT s.name sch, v.name vw, m.definition FROM sys.views v JOIN sys.schemas s "
                        f"ON s.schema_id = v.schema_id JOIN sys.sql_modules m ON m.object_id = v.object_id "
                        f"WHERE s.name IN ({inl})", sch):
            o = DbObject(VIEW, r["sch"], r["vw"], ddl=r["definition"],
                         usage=Usage(None, None, None, None, win, "views have no runtime counters"))
            objs[o.fqn] = o

        for d in self.try_q("""
            SELECT OBJECT_SCHEMA_NAME(d.referencing_id) + '.' + OBJECT_NAME(d.referencing_id) dependent,
                   ISNULL(d.referenced_schema_name, 'dbo') + '.' + d.referenced_entity_name referenced
            FROM sys.sql_expression_dependencies d JOIN sys.objects o ON o.object_id = d.referencing_id
            WHERE o.type = 'V' AND d.referenced_database_name IS NULL
            UNION
            SELECT OBJECT_SCHEMA_NAME(fk.parent_object_id) + '.' + OBJECT_NAME(fk.parent_object_id),
                   OBJECT_SCHEMA_NAME(fk.referenced_object_id) + '.' + OBJECT_NAME(fk.referenced_object_id)
            FROM sys.foreign_keys fk WHERE fk.parent_object_id <> fk.referenced_object_id"""):
            if d["referenced"] in objs:
                objs[d["referenced"]].dependents.append(d["dependent"])
            if d["dependent"] in objs:
                objs[d["dependent"]].depends_on.append(d["referenced"])

        for s in self.try_q("SELECT name, base_object_name FROM sys.synonyms"):
            base = s["base_object_name"].replace("[", "").replace("]", "").split(".")
            o = objs.get(".".join(base[-2:]))
            if o:
                o.extra.setdefault("aliases", []).append(s["name"])
        return list(objs.values())

    def routines(self) -> list[tuple[str, str]]:
        return [(r["n"], r["definition"]) for r in self.try_q(
            "SELECT OBJECT_SCHEMA_NAME(m.object_id) + '.' + OBJECT_NAME(m.object_id) n, m.definition "
            "FROM sys.sql_modules m JOIN sys.objects o ON o.object_id = m.object_id "
            "WHERE o.type IN ('P', 'FN', 'IF', 'TF', 'TR')")]

    def query_log(self) -> list[str]:
        lim = int(self.cfg["query_log"]["limit"])
        qs = self.try_q(f"SELECT TOP ({lim}) t.query_sql_text q FROM sys.query_store_query_text t "
                        "JOIN sys.query_store_query qq ON qq.query_text_id = t.query_text_id "
                        "ORDER BY qq.last_execution_time DESC")
        if not qs:
            qs = self.try_q(f"SELECT TOP ({lim}) st.text q FROM sys.dm_exec_query_stats s "
                            "CROSS APPLY sys.dm_exec_sql_text(s.sql_handle) st WHERE st.dbid = DB_ID() "
                            "ORDER BY s.last_execution_time DESC")
        return [r["q"] for r in qs]

    def capture_ddl(self, obj: DbObject) -> str | None:
        if obj.kind == VIEW:
            return obj.ddl
        if obj.kind != INDEX:
            return None
        r = self.try_q("""
            SELECT 'CREATE ' + CASE WHEN i.is_unique = 1 THEN 'UNIQUE ' ELSE '' END + i.type_desc COLLATE DATABASE_DEFAULT
                 + ' INDEX ' + QUOTENAME(i.name) + ' ON ' + QUOTENAME(s.name) + '.' + QUOTENAME(o.name) + ' ('
                 + STRING_AGG(CASE WHEN ic.is_included_column = 0 THEN QUOTENAME(c.name)
                   + CASE WHEN ic.is_descending_key = 1 THEN ' DESC' ELSE '' END END, ', ')
                   WITHIN GROUP (ORDER BY ic.key_ordinal) + ')'
                 + ISNULL(' INCLUDE (' + STRING_AGG(CASE WHEN ic.is_included_column = 1 THEN QUOTENAME(c.name) END, ', ')
                   + ')', '')
                 + ISNULL(' WHERE ' + MAX(i.filter_definition), '') ddl
            FROM sys.indexes i JOIN sys.objects o ON o.object_id = i.object_id JOIN sys.schemas s ON s.schema_id = o.schema_id
            JOIN sys.index_columns ic ON ic.object_id = i.object_id AND ic.index_id = i.index_id
            JOIN sys.columns c ON c.object_id = ic.object_id AND c.column_id = ic.column_id
            WHERE s.name = ? AND o.name = ? AND i.name = ?
            GROUP BY i.is_unique, i.type_desc, i.name, s.name, o.name""", [obj.schema, obj.parent, obj.name])
        return r[0]["ddl"] if r else None

    def quarantine_usage(self, entry: dict) -> Usage | None:
        if entry["kind"] != TABLE:
            return None
        r = self.try_q("SELECT SUM(user_seeks + user_scans + user_lookups) r FROM sys.dm_db_index_usage_stats "
                       "WHERE database_id = DB_ID() AND object_id = OBJECT_ID(?)", [f"{QS}.{entry['quarantined_as']}"])
        return Usage(int(r[0]["r"] or 0), source="sys.dm_db_index_usage_stats") if r else None

    # ------------------------------------------------------------------ actions
    def quarantine_action(self, obj: DbObject) -> dict:
        s, n = obj.schema, obj.name
        if obj.kind == INDEX:
            on = qn(s, obj.parent)
            return action("quarantine", [f"ALTER INDEX {qi(n)} ON {on} DISABLE"],
                          [f"ALTER INDEX {qi(n)} ON {on} REBUILD WITH (ONLINE = ON)"],
                          note="disabled: definition kept, storage freed; REBUILD restores it")
        if obj.kind in (TABLE, VIEW):
            q = f"{s}__{n}"[:128]
            return action("quarantine", [
                f"IF SCHEMA_ID('{QS}') IS NULL EXEC('CREATE SCHEMA {QS}')",
                f"EXEC sp_rename {lit(f'{s}.{n}')}, {lit(q)}",
                f"ALTER SCHEMA {QS} TRANSFER {qn(s, q)}",
            ], [
                f"ALTER SCHEMA {qi(s)} TRANSFER {qn(QS, q)}",
                f"EXEC sp_rename {lit(f'{s}.{q}')}, {lit(n)}",
            ], quarantined_as=q, note=f"moved to schema [{QS}]: callers fail fast with 'Invalid object name'")
        raise ValueError(obj.kind)

    def purge_action(self, entry: dict) -> dict:
        kind, s, n, q = entry["kind"], entry["schema"], entry["name"], entry.get("quarantined_as")
        if kind == INDEX:
            return action("purge", [f"DROP INDEX {qi(n)} ON {qn(s, entry['parent'])}"],
                          [entry.get("ddl") or "/* no DDL captured */"])
        if kind == TABLE:
            return action("purge", [f"DROP TABLE {qn(QS, q)}"], [], reversible=False,
                          note="restore only from the pre-purge backup")
        if kind == VIEW:
            return action("purge", [f"DROP VIEW {qn(QS, q)}"], [entry.get("ddl") or "/* definition missing */"])
        raise ValueError(kind)
