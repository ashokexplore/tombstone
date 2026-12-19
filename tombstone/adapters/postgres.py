"""PostgreSQL adapter (psycopg 3).

Telemetry: pg_stat_user_tables / pg_stat_user_indexes (window = since
pg_stat_database.stats_reset or server start), pg_stats for dead columns,
pg_stat_statements for SQL history, pg_proc bodies for routine references.
"""
from __future__ import annotations

from ..config import secret
from ..models import COLUMN, INDEX, TABLE, VIEW, DbObject, Usage
from .base import QUARANTINE_SCHEMA as QS
from .base import SqlAdapter, action, iso


def qi(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def qn(schema: str, name: str) -> str:
    return f"{qi(schema)}.{qi(name)}"


class PostgresAdapter(SqlAdapter):
    engine = "postgres"
    kinds = (TABLE, VIEW, INDEX, COLUMN)
    paramstyle = "%s"
    ledger_table = f"{QS}.ledger"
    ledger_ddl = [f"CREATE SCHEMA IF NOT EXISTS {QS}",
                  f"CREATE TABLE IF NOT EXISTS {QS}.ledger (item_id text PRIMARY KEY, fqn text, status text, "
                  "updated_at text, payload text)"]

    def connect(self) -> None:
        import psycopg  # type: ignore
        dsn = secret(self.cfg["connection"], "dsn")
        if not dsn:
            raise RuntimeError("postgres: set connection.dsn or connection.dsn_env")
        self.conn = psycopg.connect(dsn)
        self.schemas = self.schemas or [r["s"] for r in self.q(
            "SELECT nspname s FROM pg_namespace WHERE nspname NOT LIKE 'pg_%%' "
            f"AND nspname NOT IN ('information_schema', '{QS}')")]

    # ------------------------------------------------------------------ evidence
    def _window(self) -> float:
        r = self.q("SELECT EXTRACT(EPOCH FROM now() - COALESCE(stats_reset, pg_postmaster_start_time()))/86400 d "
                   "FROM pg_stat_database WHERE datname = current_database()")
        return round(float(r[0]["d"]), 4)

    def discover(self) -> list[DbObject]:
        win = self._window()
        sch = self.schemas
        objs: dict[str, DbObject] = {}
        pg16 = int(self.q("SHOW server_version_num")[0]["server_version_num"]) >= 160000
        last_t = "GREATEST(s.last_seq_scan, s.last_idx_scan)" if pg16 else "NULL::timestamptz"
        last_i = "s.last_idx_scan" if pg16 else "NULL::timestamptz"

        for r in self.q(f"""
            SELECT s.schemaname, s.relname, c.relkind, s.seq_scan, COALESCE(s.idx_scan,0) idx_scan,
                   s.n_tup_ins + s.n_tup_upd + s.n_tup_del writes, s.n_live_tup,
                   pg_total_relation_size(s.relid) size, {last_t} last_read
            FROM pg_stat_user_tables s JOIN pg_class c ON c.oid = s.relid
            WHERE s.schemaname = ANY(%s) AND NOT c.relispartition""", (sch,)):
            kind = VIEW if r["relkind"] == "m" else TABLE
            o = DbObject(kind, r["schemaname"], r["relname"], size_bytes=int(r["size"] or 0),
                         rows=int(r["n_live_tup"] or 0),
                         usage=Usage(int(r["seq_scan"] or 0) + int(r["idx_scan"] or 0), int(r["writes"] or 0),
                                     iso(r["last_read"]), None, win, "pg_stat_user_tables"),
                         extra={"matview": r["relkind"] == "m", "relkind": r["relkind"]})
            objs[o.fqn] = o

        for r in self.q(f"""
            SELECT s.schemaname, s.relname tbl, s.indexrelname idx, s.idx_scan, {last_i} last_read,
                   pg_relation_size(s.indexrelid) size, i.indisunique, i.indisprimary, i.indisexclusion,
                   pg_get_indexdef(s.indexrelid) ddl, t.n_tup_ins + t.n_tup_upd + t.n_tup_del parent_writes,
                   EXISTS (SELECT 1 FROM pg_constraint c WHERE c.conindid = s.indexrelid) backs_constraint,
                   EXISTS (SELECT 1 FROM pg_constraint fk WHERE fk.contype = 'f' AND fk.conrelid = i.indrelid
                           AND fk.conkey[1] = i.indkey[0]) fk_support
            FROM pg_stat_user_indexes s JOIN pg_index i ON i.indexrelid = s.indexrelid
            JOIN pg_stat_user_tables t ON t.relid = s.relid
            WHERE s.schemaname = ANY(%s)""", (sch,)):
            flags = []
            if r["indisprimary"]:
                flags.append("primary_key")
            if r["indisunique"] or r["backs_constraint"]:
                flags.append("unique")
            if r["indisexclusion"]:
                flags.append("exclusion")
            if r["fk_support"]:
                flags.append("fk_support")
            o = DbObject(INDEX, r["schemaname"], r["idx"], parent=r["tbl"], size_bytes=int(r["size"] or 0),
                         flags=flags, ddl=r["ddl"],
                         usage=Usage(int(r["idx_scan"] or 0), int(r["parent_writes"] or 0), iso(r["last_read"]),
                                     None, win, "pg_stat_user_indexes"))
            objs[o.fqn] = o

        for r in self.q("SELECT schemaname, viewname, definition FROM pg_views WHERE schemaname = ANY(%s)", (sch,)):
            o = DbObject(VIEW, r["schemaname"], r["viewname"], ddl=r["definition"],
                         usage=Usage(None, None, None, None, win, "pg_views (no runtime counters)"))
            objs[o.fqn] = o
        for r in self.q("SELECT schemaname, matviewname, definition FROM pg_matviews WHERE schemaname = ANY(%s)",
                        (sch,)):
            fq = f"{r['schemaname']}.{r['matviewname']}"
            if fq in objs:
                objs[fq].ddl = r["definition"]

        for r in self.try_q("""
            SELECT schemaname, tablename, attname, null_frac, n_distinct FROM pg_stats s
            WHERE schemaname = ANY(%s) AND (null_frac >= 0.999 OR n_distinct = 1)
              AND NOT EXISTS (SELECT 1 FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid
                              AND a.attnum = ANY(i.indkey)
                              WHERE i.indrelid = (quote_ident(s.schemaname)||'.'||quote_ident(s.tablename))::regclass
                              AND a.attname = s.attname)""", (sch,)):
            if f"{r['schemaname']}.{r['tablename']}" not in objs:
                continue
            flag = "all_null" if float(r["null_frac"]) >= 0.999 else "constant"
            o = DbObject(COLUMN, r["schemaname"], r["attname"], parent=r["tablename"], flags=[flag],
                         usage=Usage(source="pg_stats"))
            objs[o.fqn] = o

        # dependency graph: views on tables, FK children on parents
        deps = self.q("""
            SELECT DISTINCT dn.nspname || '.' || v.relname dependent, rn.nspname || '.' || t.relname referenced
            FROM pg_depend d JOIN pg_rewrite rw ON rw.oid = d.objid
            JOIN pg_class v ON v.oid = rw.ev_class JOIN pg_namespace dn ON dn.oid = v.relnamespace
            JOIN pg_class t ON t.oid = d.refobjid JOIN pg_namespace rn ON rn.oid = t.relnamespace
            WHERE d.classid = 'pg_rewrite'::regclass AND d.refclassid = 'pg_class'::regclass AND v.oid <> t.oid
            UNION
            SELECT cn.nspname || '.' || c.relname, pn.nspname || '.' || p.relname
            FROM pg_constraint fk JOIN pg_class c ON c.oid = fk.conrelid JOIN pg_namespace cn ON cn.oid = c.relnamespace
            JOIN pg_class p ON p.oid = fk.confrelid JOIN pg_namespace pn ON pn.oid = p.relnamespace
            WHERE fk.contype = 'f' AND fk.conrelid <> fk.confrelid""")
        for d in deps:
            if d["referenced"] in objs:
                objs[d["referenced"]].dependents.append(d["dependent"])
            if d["dependent"] in objs:
                objs[d["dependent"]].depends_on.append(d["referenced"])
        return list(objs.values())

    def routines(self) -> list[tuple[str, str]]:
        return [(r["name"], r["src"]) for r in self.try_q(
            "SELECT n.nspname || '.' || p.proname AS name, p.prosrc AS src FROM pg_proc p "
            "JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = ANY(%s)", (self.schemas,))]

    def query_log(self) -> list[str]:
        lim = int(self.cfg["query_log"]["limit"])
        return [r["query"] for r in self.try_q(
            "SELECT query FROM pg_stat_statements WHERE calls > 0 AND dbid = "
            "(SELECT oid FROM pg_database WHERE datname = current_database()) ORDER BY calls DESC LIMIT %s", (lim,))]

    def quarantine_usage(self, entry: dict) -> Usage | None:
        if entry["kind"] not in (TABLE, VIEW) or not entry.get("quarantined_as"):
            return None
        r = self.try_q("SELECT seq_scan + COALESCE(idx_scan,0) reads, n_tup_ins+n_tup_upd+n_tup_del writes "
                       "FROM pg_stat_user_tables WHERE schemaname = %s AND relname = %s",
                       (QS, entry["quarantined_as"]))
        return Usage(int(r[0]["reads"]), int(r[0]["writes"]), source="pg_stat_user_tables") if r else None

    # ------------------------------------------------------------------ actions
    def quarantine_action(self, obj: DbObject) -> dict:
        s, n = obj.schema, obj.name
        if obj.kind in (TABLE, VIEW):
            word = "MATERIALIZED VIEW" if obj.extra.get("matview") else ("VIEW" if obj.kind == VIEW else "TABLE")
            q = f"{s}__{n}"[:63]
            return action("quarantine", [
                f"CREATE SCHEMA IF NOT EXISTS {QS}",
                f"ALTER {word} {qn(s, n)} RENAME TO {qi(q)}",
                f"ALTER {word} {qn(s, q)} SET SCHEMA {QS}",
            ], [
                f"ALTER {word} {qn(QS, q)} SET SCHEMA {qi(s)}",
                f"ALTER {word} {qn(s, q)} RENAME TO {qi(n)}",
            ], quarantined_as=q, note=f"moved to schema '{QS}': any caller now fails fast and visibly")
        if obj.kind == INDEX:
            ddl = (obj.ddl or "").replace("CREATE UNIQUE INDEX", "CREATE UNIQUE INDEX CONCURRENTLY", 1) \
                .replace("CREATE INDEX", "CREATE INDEX CONCURRENTLY", 1)
            return action("quarantine", [f"DROP INDEX CONCURRENTLY IF EXISTS {qn(s, n)}"], [ddl],
                          note="PostgreSQL has no invisible indexes: dropped online, exact DDL kept for rebuild")
        if obj.kind == COLUMN:
            q = f"__tombstone_{n}"[:63]
            return action("quarantine", [f"ALTER TABLE {qn(s, obj.parent)} RENAME COLUMN {qi(n)} TO {qi(q)}"],
                          [f"ALTER TABLE {qn(s, obj.parent)} RENAME COLUMN {qi(q)} TO {qi(n)}"], quarantined_as=q,
                          note="renamed; code still selecting it fails fast")
        raise ValueError(obj.kind)

    def purge_action(self, entry: dict) -> dict:
        kind, s, n, q = entry["kind"], entry["schema"], entry["name"], entry.get("quarantined_as")
        if kind == TABLE:
            return action("purge", [f"DROP TABLE {qn(QS, q)}"], [], reversible=False,
                          note="data removed: restore only from the pre-purge backup")
        if kind == VIEW:
            word = "MATERIALIZED VIEW" if entry.get("extra", {}).get("matview") else "VIEW"
            return action("purge", [f"DROP {word} {qn(QS, q)}"],
                          [f"CREATE {word} {qn(s, n)} AS {entry.get('ddl') or '/* definition missing */'}"])
        if kind == INDEX:
            return action("purge", [], [entry["rollback"][0]] if entry.get("rollback") else [],
                          note="index was already dropped during quarantine; ledger closed")
        if kind == COLUMN:
            return action("purge", [f"ALTER TABLE {qn(s, entry['parent'])} DROP COLUMN {qi(q)}"], [],
                          reversible=False)
        raise ValueError(kind)

    def execute(self, statements: list[str]) -> None:
        if any("CONCURRENTLY" in s for s in statements):
            self.conn.commit()            # leave any open read transaction first
            self.conn.autocommit = True
            try:
                cur = self.conn.cursor()
                for s in statements:
                    cur.execute(s)
            finally:
                self.conn.autocommit = False
            return
        super().execute(statements)
