"""Oracle adapter (python-oracledb, thin mode).

Telemetry: DBA_INDEX_USAGE (12.2+), V$SEGMENT_STATISTICS (since instance
startup), ALL_TAB_MODIFICATIONS, column statistics for dead columns, V$SQL
(and optionally AWR - requires the Diagnostics Pack licence) for SQL history,
ALL_SOURCE for PL/SQL references and synonyms as aliases.

Reversible-first: indexes become INVISIBLE, tables are renamed TS$<name>,
purged tables go to the recycle bin (FLASHBACK TABLE ... TO BEFORE DROP).
Grants needed: SELECT on the ALL_* views (default) and, for best evidence,
SELECT_CATALOG_ROLE (V$ views, DBA_INDEX_USAGE, DBA_SEGMENTS).
"""
from __future__ import annotations

from ..config import secret
from ..models import COLUMN, INDEX, TABLE, VIEW, DbObject, Usage
from .base import SqlAdapter, action, days_since, iso

PREFIX = "TS$"


def qi(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def qn(owner: str, name: str) -> str:
    return f"{qi(owner)}.{qi(name)}"


class OracleAdapter(SqlAdapter):
    engine = "oracle"
    kinds = (TABLE, VIEW, INDEX, COLUMN)
    paramstyle = ":n"
    ledger_table = "tombstone_ledger"
    ledger_ddl = ["CREATE TABLE tombstone_ledger (item_id VARCHAR2(64) PRIMARY KEY, fqn VARCHAR2(512), "
                  "status VARCHAR2(32), updated_at VARCHAR2(40), payload CLOB)"]

    def connect(self) -> None:
        import oracledb  # type: ignore
        c = self.cfg["connection"]
        self.conn = oracledb.connect(user=secret(c, "user"), password=secret(c, "password"),
                                     dsn=secret(c, "dsn"))
        self.schemas = [s.upper() for s in self.schemas] or [self.q("SELECT USER u FROM dual")[0]["u"]]

    def _in(self, start: int = 1) -> tuple[str, list[str]]:
        return self.in_list(self.schemas, start)

    # ------------------------------------------------------------------ evidence
    def discover(self) -> list[DbObject]:
        inl, sch = self._in()
        objs: dict[str, DbObject] = {}
        up = self.try_q("SELECT startup_time FROM v$instance")
        seg_window = days_since(up[0]["startup_time"]) if up else None

        sizes = {(r["owner"], r["segment_name"]): int(r["b"]) for r in self.try_q(
            f"SELECT owner, segment_name, SUM(bytes) b FROM dba_segments WHERE owner IN ({inl}) "
            "GROUP BY owner, segment_name", sch)}
        segstats: dict[tuple, dict] = {}
        for r in self.try_q(
                f"SELECT owner, object_name, statistic_name, SUM(value) v FROM v$segment_statistics "
                f"WHERE owner IN ({inl}) AND statistic_name IN ('logical reads', 'db block changes') "
                "GROUP BY owner, object_name, statistic_name", sch):
            segstats.setdefault((r["owner"], r["object_name"]), {})[r["statistic_name"]] = int(r["v"])
        mods = {(r["table_owner"], r["table_name"]): r for r in self.try_q(
            f"SELECT table_owner, table_name, SUM(inserts + updates + deletes) w, MAX(timestamp) ts "
            f"FROM all_tab_modifications WHERE table_owner IN ({inl}) GROUP BY table_owner, table_name", sch)}

        for r in self.q(f"""
            SELECT t.owner, t.table_name, t.num_rows, o.created FROM all_tables t
            JOIN all_objects o ON o.owner = t.owner AND o.object_name = t.table_name AND o.object_type = 'TABLE'
            WHERE t.owner IN ({inl}) AND t.nested = 'NO' AND t.secondary = 'N' AND t.iot_name IS NULL
              AND t.temporary = 'N' AND t.dropped = 'NO' AND t.table_name NOT LIKE 'BIN$%'
              AND t.table_name NOT LIKE 'TS$%' AND t.table_name <> 'TOMBSTONE_LEDGER'""", sch):
            key = (r["owner"], r["table_name"])
            st, m = segstats.get(key), mods.get(key)
            writes = (st or {}).get("db block changes")
            if m is not None:
                writes = max(writes or 0, int(m["w"] or 0))
            o = DbObject(TABLE, r["owner"], r["table_name"], size_bytes=sizes.get(key, 0), rows=r["num_rows"],
                         usage=Usage(st.get("logical reads", 0) if st is not None else (0 if segstats else None),
                                     writes, None, iso(m["ts"]) if m else None, seg_window,
                                     "V$SEGMENT_STATISTICS + ALL_TAB_MODIFICATIONS"),
                         extra={"created": iso(r["created"])})
            objs[o.fqn] = o

        idx_usage = {(r["owner"], r["name"]): r for r in self.try_q(
            f"SELECT owner, name, total_access_count, last_used FROM dba_index_usage WHERE owner IN ({inl})", sch)}
        have_iu = not any("dba_index_usage" in w.lower() for w in self.warnings)
        for r in self.q(f"""
            SELECT i.owner, i.index_name, i.table_name, i.uniqueness, i.index_type, i.visibility,
                   o.created, MAX(c.constraint_type) ctype
            FROM all_indexes i JOIN all_objects o ON o.owner = i.owner AND o.object_name = i.index_name
                 AND o.object_type = 'INDEX'
            LEFT JOIN all_constraints c ON c.owner = i.owner AND c.index_name = i.index_name
                 AND c.constraint_type IN ('P', 'U')
            WHERE i.owner IN ({inl}) AND i.index_type NOT IN ('LOB', 'IOT - TOP', 'CLUSTER')
              AND i.table_name NOT LIKE 'BIN$%' AND i.table_name <> 'TOMBSTONE_LEDGER'
            GROUP BY i.owner, i.index_name, i.table_name, i.uniqueness, i.index_type, i.visibility, o.created""",
                        sch):
            key = (r["owner"], r["index_name"])
            flags = []
            if r["ctype"] == "P":
                flags.append("primary_key")
            if r["uniqueness"] == "UNIQUE" or r["ctype"] == "U":
                flags.append("unique")
            parent = objs.get(f"{r['owner']}.{r['table_name']}")
            if have_iu:
                iu = idx_usage.get(key)
                usage = Usage(int(iu["total_access_count"]) if iu else 0,
                              parent.usage.writes if parent else None, iso(iu["last_used"]) if iu else None, None,
                              days_since(r["created"]), "DBA_INDEX_USAGE (sampled tracking)")
            else:
                st = segstats.get(key)
                usage = Usage(st.get("logical reads", 0) if st else (0 if segstats else None),
                              (st or {}).get("db block changes"), None, None, seg_window, "V$SEGMENT_STATISTICS")
            o = DbObject(INDEX, r["owner"], r["index_name"], parent=r["table_name"], size_bytes=sizes.get(key, 0),
                         flags=flags, usage=usage, extra={"visibility": r["visibility"], "type": r["index_type"]})
            objs[o.fqn] = o

        for r in self.q(f"SELECT owner, view_name, text_vc FROM all_views WHERE owner IN ({inl})", sch):
            o = DbObject(VIEW, r["owner"], r["view_name"], extra={"text": r["text_vc"]},
                         usage=Usage(None, None, None, None, seg_window, "views have no runtime counters"))
            objs[o.fqn] = o

        for r in self.try_q(f"""
            SELECT c.owner, c.table_name, c.column_name, c.num_nulls, c.num_distinct, t.num_rows
            FROM all_tab_columns c JOIN all_tables t ON t.owner = c.owner AND t.table_name = c.table_name
            WHERE c.owner IN ({inl}) AND t.num_rows > 0
              AND (c.num_nulls = t.num_rows OR (c.num_distinct = 1 AND c.num_nulls = 0))
              AND NOT EXISTS (SELECT 1 FROM all_ind_columns ic WHERE ic.table_owner = c.owner
                              AND ic.table_name = c.table_name AND ic.column_name = c.column_name)""", sch):
            if f"{r['owner']}.{r['table_name']}" not in objs:
                continue
            flag = "all_null" if r["num_nulls"] == r["num_rows"] else "constant"
            o = DbObject(COLUMN, r["owner"], r["column_name"], parent=r["table_name"], flags=[flag],
                         usage=Usage(source="ALL_TAB_COLUMNS statistics"))
            objs[o.fqn] = o

        # dependency graph (views / mviews on tables) and FK parent -> child
        inl2, _ = self._in(len(sch) + 1)
        for d in self.q(f"""
            SELECT owner || '.' || name dependent, referenced_owner || '.' || referenced_name referenced
            FROM all_dependencies WHERE referenced_owner IN ({inl})
              AND referenced_type IN ('TABLE', 'VIEW') AND type IN ('VIEW', 'MATERIALIZED VIEW')
            UNION
            SELECT c.owner || '.' || c.table_name, p.owner || '.' || p.table_name
            FROM all_constraints c JOIN all_constraints p ON p.owner = c.r_owner
                 AND p.constraint_name = c.r_constraint_name
            WHERE c.constraint_type = 'R' AND p.owner IN ({inl2}) AND c.table_name <> p.table_name""",
                        sch + sch):
            if d["referenced"] in objs:
                objs[d["referenced"]].dependents.append(d["dependent"])
            if d["dependent"] in objs:
                objs[d["dependent"]].depends_on.append(d["referenced"])

        # synonyms: apps often query PUBLIC/private synonyms, never the base name
        for s in self.try_q(f"SELECT synonym_name, table_owner, table_name FROM all_synonyms "
                            f"WHERE table_owner IN ({inl})", sch):
            o = objs.get(f"{s['table_owner']}.{s['table_name']}")
            if o and s["synonym_name"] != o.name:
                o.extra.setdefault("aliases", []).append(s["synonym_name"])
        return list(objs.values())

    def routines(self) -> list[tuple[str, str]]:
        inl, sch = self._in()
        bodies: dict[str, list[str]] = {}
        for r in self.try_q(f"SELECT owner || '.' || name n, text FROM all_source WHERE owner IN ({inl}) "
                            "AND type IN ('PACKAGE BODY', 'PROCEDURE', 'FUNCTION', 'TRIGGER', 'TYPE BODY') "
                            "ORDER BY owner, name, type, line", sch):
            bodies.setdefault(r["n"], []).append(r["text"] or "")
        return [(n, "".join(lines)) for n, lines in bodies.items()]

    def query_log(self) -> list[str]:
        lim = int(self.cfg["query_log"]["limit"])
        texts = [r["sql_text"] for r in self.try_q(
            "SELECT sql_text FROM (SELECT sql_text FROM v$sql WHERE parsing_schema_name NOT IN ('SYS', 'SYSTEM') "
            "AND sql_text NOT LIKE '%tombstone%' ORDER BY last_active_time DESC) WHERE ROWNUM <= :1", [lim])]
        if self.cfg["query_log"].get("awr"):   # Diagnostics Pack licence required
            texts += [r["t"] for r in self.try_q(
                "SELECT DBMS_LOB.SUBSTR(sql_text, 4000, 1) t FROM dba_hist_sqltext WHERE ROWNUM <= :1", [lim])]
        return texts

    def capture_ddl(self, obj: DbObject) -> str | None:
        otype = {TABLE: "TABLE", VIEW: "VIEW", INDEX: "INDEX"}.get(obj.kind)
        if not otype:
            return None
        r = self.try_q("SELECT DBMS_METADATA.GET_DDL(:1, :2, :3) d FROM dual", [otype, obj.name, obj.schema])
        if not r:
            return None
        d = r[0]["d"]
        return (d.read() if hasattr(d, "read") else d).strip()

    def quarantine_usage(self, entry: dict) -> Usage | None:
        if entry["kind"] != TABLE:
            return None
        r = self.try_q("SELECT SUM(value) v FROM v$segment_statistics WHERE owner = :1 AND object_name = :2 "
                       "AND statistic_name = 'logical reads'", [entry["schema"], entry["quarantined_as"]])
        return Usage(int(r[0]["v"] or 0), source="V$SEGMENT_STATISTICS") if r else None

    # ------------------------------------------------------------------ actions
    def quarantine_action(self, obj: DbObject) -> dict:
        o, n = obj.schema, obj.name
        if obj.kind == INDEX:
            return action("quarantine", [f"ALTER INDEX {qn(o, n)} INVISIBLE"], [f"ALTER INDEX {qn(o, n)} VISIBLE"],
                          note="optimizer stops using it, DML still maintains it: instant, zero-risk rollback")
        if obj.kind == TABLE:
            q = (PREFIX + n)[:128]
            return action("quarantine", [f"ALTER TABLE {qn(o, n)} RENAME TO {qi(q)}"],
                          [f"ALTER TABLE {qn(o, q)} RENAME TO {qi(n)}"], quarantined_as=q,
                          note="renamed: callers fail fast with ORA-00942, data untouched")
        if obj.kind == VIEW:
            ddl = obj.ddl or f"/* DDL capture failed for {obj.fqn} */"
            return action("quarantine", [f"DROP VIEW {qn(o, n)}"], [ddl], note="views hold no data; DDL saved")
        if obj.kind == COLUMN:
            q = (PREFIX + n)[:128]
            return action("quarantine", [f"ALTER TABLE {qn(o, obj.parent)} RENAME COLUMN {qi(n)} TO {qi(q)}"],
                          [f"ALTER TABLE {qn(o, obj.parent)} RENAME COLUMN {qi(q)} TO {qi(n)}"], quarantined_as=q)
        raise ValueError(obj.kind)

    def purge_action(self, entry: dict) -> dict:
        kind, o, n, q = entry["kind"], entry["schema"], entry["name"], entry.get("quarantined_as")
        if kind == INDEX:
            return action("purge", [f"DROP INDEX {qn(o, n)}"], [entry.get("ddl") or "/* no DDL captured */"])
        if kind == TABLE:
            return action("purge", [f"DROP TABLE {qn(o, q)} CASCADE CONSTRAINTS"],
                          [f"FLASHBACK TABLE {qn(o, q)} TO BEFORE DROP", f"ALTER TABLE {qn(o, q)} RENAME TO {qi(n)}"],
                          note="goes to the recycle bin (reversible until the bin is purged)")
        if kind == VIEW:
            return action("purge", [], entry.get("rollback") or [], note="already dropped during quarantine")
        if kind == COLUMN:
            return action("purge", [f"ALTER TABLE {qn(o, entry['parent'])} SET UNUSED ({qi(q)})"], [],
                          reversible=False, note="run ALTER TABLE ... DROP UNUSED COLUMNS in a maintenance window")
        raise ValueError(kind)

    def execute(self, statements: list[str]) -> None:
        # Oracle DDL auto-commits; run one by one so the error names the statement
        cur = self.conn.cursor()
        try:
            for s in statements:
                cur.execute(s)
            self.conn.commit()
        finally:
            cur.close()
