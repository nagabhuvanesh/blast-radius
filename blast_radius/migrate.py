"""Migration check: apply a column RENAME/DROP to seeded SQLite and compare affected queries.

Steps:
  1. Graph: find every Query that READS or WRITES the migrated column (Relate), record a
     Migration node with MIGRATES edge to the column.
  2. Before: run each affected query on a copy of the seeded DB.
  3. After: apply the migration to a copy, run each affected query on a fresh copy.
  4. Compare results (rows or error text, plus table data after the statement).
  5. Row check: table data before vs after migration (values, not column names).
  6. Rollback check: BEGIN; migration; ROLLBACK; schema and data must equal the original.
  7. Untested paths: affected functions with no direct test in the graph.

Limits: query parameters are bound to 1 (no probe data). SELECT * is not tracked as a column
reader. Only the table-level READS/WRITES edges see those queries.
"""

import re
import shutil
import sqlite3
import tempfile
from pathlib import Path

from . import indexer, query

_PATTERNS = [
    (re.compile(r"ALTER\s+TABLE\s+(\w+)\s+RENAME\s+COLUMN\s+(\w+)\s+TO\s+(\w+)", re.I), "rename"),
    (re.compile(r"ALTER\s+TABLE\s+(\w+)\s+DROP\s+COLUMN\s+(\w+)", re.I), "drop"),
]


def parse_migration(text):
    stmt = text.strip().rstrip(";").strip()
    flat = " ".join(stmt.split())
    for pat, kind in _PATTERNS:
        m = pat.fullmatch(flat)
        if m:
            if kind == "rename":
                table, col, new = m.groups()
            else:
                table, col = m.groups()
                new = None
            return {"kind": kind, "table": table, "col": col, "new": new, "stmt": stmt}
    raise ValueError(f"unsupported migration (only RENAME COLUMN / DROP COLUMN): {flat}")


def affected_queries(conn, col_key):
    """Query key -> {'sql': str, 'funcs': set of Function keys} for queries touching col_key."""
    out = {}
    for verb in ("READS", "WRITES"):
        rows = conn.execute(
            f"MATCH (f:Function)-[:RUNS]->(q:Query)-[:{verb}]->(c:Column {{key: $c}}) "
            "RETURN f.key AS fkey, q.key AS qkey, q.sql AS sql",
            {"c": col_key})
        for r in rows:
            entry = out.setdefault(r["qkey"], {"sql": r["sql"], "funcs": set()})
            entry["funcs"].add(r["fkey"])
    return dict(sorted(out.items()))


def _column_exists(conn, col_key):
    return bool(list(conn.execute("MATCH (c:Column {key: $c}) RETURN c.key AS key",
                                  {"c": col_key})))


def _record_migration(conn, mig, col_key):
    key = f"{mig['table']}.{mig['col']}:{mig['kind']}"
    conn.execute("CREATE (:Migration {key: $k, kind: $kind, stmt: $s})",
                 {"k": key, "kind": mig["kind"], "s": mig["stmt"]})
    if _column_exists(conn, col_key):
        conn.execute("MATCH (m:Migration {key: $k}), (c:Column {key: $c}) "
                     "CREATE (m)-[:MIGRATES]->(c)", {"k": key, "c": col_key})


def _build_seed(seed_file, db):
    con = sqlite3.connect(db)
    try:
        con.executescript(Path(seed_file).read_text(encoding="utf-8"))
        con.commit()
    finally:
        con.close()


def _data(db):
    con = sqlite3.connect(db)
    try:
        names = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
            "ORDER BY name")]
        return {n: con.execute(f'SELECT * FROM "{n}" ORDER BY rowid').fetchall() for n in names}
    finally:
        con.close()


def _schema(db):
    con = sqlite3.connect(db)
    try:
        return con.execute("SELECT name, sql FROM sqlite_master ORDER BY name").fetchall()
    finally:
        con.close()


def _run_query(db, sql):
    con = sqlite3.connect(db)
    try:
        n = sql.count("?")
        try:
            cur = con.execute(sql, [1] * n)
            payload = cur.fetchall() if cur.description else [("rowcount", cur.rowcount)]
            con.commit()
            status = "ok"
        except sqlite3.Error as exc:
            con.rollback()
            payload = str(exc)
            status = "error"
    finally:
        con.close()
    return (status, payload, _data(db))


def _apply(db, stmt):
    con = sqlite3.connect(db)
    try:
        con.execute(stmt)
        con.commit()
        return None
    except sqlite3.Error as exc:
        con.rollback()
        return str(exc)
    finally:
        con.close()


def _rollback_ok(base, stmt, tmp):
    db = tmp / "rollback.db"
    shutil.copy(base, db)
    con = sqlite3.connect(db, isolation_level=None)
    try:
        con.execute("BEGIN")
        con.execute(stmt)
        con.execute("ROLLBACK")
    finally:
        con.close()
    return _schema(db) == _schema(base) and _data(db) == _data(base)


def check(root, migration_file, seed_file, out=print):
    """Run the migration check. Returns exit code: 0 Passed, 1 Blocked or error."""
    root = Path(root).resolve()
    mig = parse_migration(Path(migration_file).read_text(encoding="utf-8"))
    col_key = f"{mig['table']}.{mig['col']}"

    indexer.build(root)
    conn = indexer.open_store(root)
    try:
        affected = affected_queries(conn, col_key)
        func_keys = sorted({f for a in affected.values() for f in a["funcs"]})
        untested = [k for k in func_keys if not query.tests_of(conn, k)]
        _record_migration(conn, mig, col_key)
    finally:
        conn.close()

    out(f"Migration: {mig['kind']} {col_key}" + (f" -> {mig['table']}.{mig['new']}" if mig["new"] else ""))
    out(f"Affected queries (graph): {len(affected)}")

    tmp = Path(tempfile.mkdtemp(prefix="blast_migrate_"))
    try:
        base = tmp / "base.db"
        _build_seed(seed_file, base)
        base_data = _data(base)

        before = {}
        for i, (qk, a) in enumerate(affected.items()):
            db = tmp / f"before_{i}.db"
            shutil.copy(base, db)
            before[qk] = _run_query(db, a["sql"])

        migrated = tmp / "migrated.db"
        shutil.copy(base, migrated)
        err = _apply(migrated, mig["stmt"])
        if err:
            out(f"Migration statement failed: {err}")
            out("Blocked: migration fails to apply")
            return 1

        changed = []
        for i, (qk, a) in enumerate(affected.items()):
            db = tmp / f"after_{i}.db"
            shutil.copy(migrated, db)
            after = _run_query(db, a["sql"])
            status = "same" if after == before[qk] else "CHANGED"
            if status == "CHANGED":
                changed.append(qk)
            detail = after[1] if after[0] == "error" else "rows match"
            out(f"  {qk}  {a['sql']}")
            out(f"      before: {before[qk][0]}  after: {after[0]}  {detail if after[0] == 'error' else ''}".rstrip())

        migrated_data = _data(migrated)
        row_ok = {t: len(r) for t, r in base_data.items()} == {t: len(r) for t, r in migrated_data.items()} \
            and [r for r in base_data.values()] == [r for r in migrated_data.values()]
        out(f"Row check: {'ok' if row_ok else 'FAILED'}")

        rollback = _rollback_ok(base, mig["stmt"], tmp)
        out(f"Rollback check: {'ok' if rollback else 'FAILED'}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    out(f"Untested paths: {len(untested)}" + (f" ({', '.join(untested)})" if untested else ""))

    if not affected:
        out("Passed: no tracked queries touch " + col_key + ". SELECT * is not tracked.")
        return 0
    if changed or not row_ok or not rollback:
        reasons = []
        if changed:
            reasons.append(f"{len(changed)} queries changed")
        if not row_ok:
            reasons.append("rows changed")
        if not rollback:
            reasons.append("rollback did not restore state")
        reasons.append(f"{len(untested)} paths untested")
        out("Blocked: " + ", ".join(reasons))
        return 1
    out(f"Passed: behavior matches on all tested paths. {len(untested)} paths untested.")
    return 0
