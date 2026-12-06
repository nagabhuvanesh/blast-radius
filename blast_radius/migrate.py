"""Shadow-run: apply a migration to seeded SQLite and compare each affected query.

verify() steps:
  1. Affected queries come from the BASELINE graph (saved by blast_radius before the edit):
     every query that reads or writes a column the migration touches (Relate query).
  2. Before: run each baseline SQL on a fresh seeded copy.
  3. After: run the CURRENT SQL of the same query id (same file, function and order) on a copy
     with the migration applied. If the query is gone from the source, it counts as failing.
  4. Compare status, rows and table data after the statement.
  5. Row check: row counts must match (else Blocked). Values that changed give Warning.
  6. Rollback check: BEGIN; migration; ROLLBACK must restore schema and data (else Blocked).
Verdict: Blocked if a query fails or rollback fails; Warning if results differ; else Passed.
Exit codes: Passed 0, Blocked 1, Warning 2.

Migration file: statements separated by ';', each one of
  ALTER TABLE t RENAME COLUMN a TO b
  ALTER TABLE t DROP COLUMN a
  ALTER TABLE t ALTER COLUMN a TYPE TEXT     (SQLite cannot change a type in place: the table is rebuilt)

Limits: query parameters are bound to 1. Only queries the scanner finds are checked.
SELECT * is not tracked as a column reader.
"""

import ast
import re
import shutil
import sqlite3
import tempfile
from pathlib import Path

from . import indexer, query
from . import seed as seedmod

EXIT = {"Passed": 0, "Blocked": 1, "Warning": 2}
EMOJI = {"Passed": "🟢", "Blocked": "🔴", "Warning": "🟡"}

_PATTERNS = [
    (re.compile(r"ALTER\s+TABLE\s+(\w+)\s+RENAME\s+COLUMN\s+(\w+)\s+TO\s+(\w+)", re.I), "rename"),
    (re.compile(r"ALTER\s+TABLE\s+(\w+)\s+DROP\s+COLUMN\s+(\w+)", re.I), "drop"),
    (re.compile(r"ALTER\s+TABLE\s+(\w+)\s+ALTER\s+COLUMN\s+(\w+)\s+TYPE\s+(\w+)", re.I), "retype"),
]


def _parse_stmt(flat):
    for pat, kind in _PATTERNS:
        m = pat.fullmatch(flat)
        if m:
            if kind == "rename":
                table, col, new = m.groups()
            elif kind == "drop":
                table, col = m.groups()
                new = None
            else:
                table, col, new = m.groups()
                new = new.upper()
            return {"kind": kind, "table": table, "col": col, "new": new, "stmt": flat}
    raise ValueError(f"unsupported migration (rename, drop or type change only): {flat}")


def parse_migration(text):
    """Return a list of operations, one per ';'-separated statement."""
    ops = []
    for stmt in text.split(";"):
        flat = " ".join(stmt.split())
        if flat:
            ops.append(_parse_stmt(flat))
    if not ops:
        raise ValueError("empty migration")
    return ops


def describe(op):
    t = op["table"]
    if op["kind"] == "rename":
        return f"rename {t}.{op['col']} -> {t}.{op['new']}"
    if op["kind"] == "drop":
        return f"drop {t}.{op['col']}"
    return f"retype {t}.{op['col']} -> {op['new']}"


def affected_queries(conn, cols):
    """Query key -> {sql, file, line, funcs} for queries that touch any column in cols."""
    out = {}
    for col_key in sorted(cols):
        for verb in ("READS", "WRITES"):
            rows = conn.execute(
                f"MATCH (f:Function)-[:RUNS]->(q:Query)-[:{verb}]->(c:Column {{key: $c}}) "
                "RETURN f.key AS fkey, q.key AS qkey, q.sql AS sql, q.file AS file, q.line AS line",
                {"c": col_key})
            for r in rows:
                entry = out.setdefault(r["qkey"], {
                    "sql": r["sql"], "file": r["file"], "line": r["line"], "funcs": set()})
                entry["funcs"].add(r["fkey"])
    return dict(sorted(out.items()))


def _current_sql(conn, qid):
    rows = list(conn.execute("MATCH (q:Query {key: $q}) RETURN q.sql AS sql", {"q": qid}))
    return rows[0]["sql"] if rows else None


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
    """Run sql on db with parameters bound to 1. Returns (status, payload, table data)."""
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


def _apply_op(con, op):
    if op["kind"] in ("rename", "drop"):
        con.execute(op["stmt"])
        return
    # SQLite cannot change a column type in place: rebuild the table with the new type.
    t, c, new = op["table"], op["col"], op["new"]
    (create,) = con.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (t,)).fetchone()
    new_create, n = re.subn(rf"(\b{re.escape(c)}\s+)\w+", lambda m: m.group(1) + new,
                            create, count=1)
    if n == 0:
        raise sqlite3.OperationalError(f"no column {c} in table {t}")
    con.execute(f'ALTER TABLE "{t}" RENAME TO "{t}__retype"')
    con.execute(new_create)
    con.execute(f'INSERT INTO "{t}" SELECT * FROM "{t}__retype"')
    con.execute(f'DROP TABLE "{t}__retype"')


def _apply(db, ops):
    """Apply all ops in one transaction. Returns the error text, or None."""
    con = sqlite3.connect(db, isolation_level=None)
    try:
        con.execute("BEGIN")
        for op in ops:
            _apply_op(con, op)
        con.execute("COMMIT")
        return None
    except sqlite3.Error as exc:
        con.execute("ROLLBACK")
        return str(exc)
    finally:
        con.close()


def _rollback_ok(seed_db, ops, tmp):
    db = tmp / "rollback.db"
    shutil.copy(seed_db, db)
    con = sqlite3.connect(db, isolation_level=None)
    try:
        con.execute("BEGIN")
        for op in ops:
            _apply_op(con, op)
        con.execute("ROLLBACK")
    finally:
        con.close()
    return _schema(db) == _schema(seed_db) and _data(db) == _data(seed_db)


def stale_test_refs(root, names):
    """String literals in test files that still contain a migrated column name as a whole word.
    A test that asserts on 'title' breaks after title is renamed, even though no query does."""
    pats = {n: re.compile(rf"\b{re.escape(n)}\b") for n in sorted(names)}
    found = []
    for path, rel in indexer._py_files(Path(root)):
        if not indexer._is_test_file(rel):
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        except (SyntaxError, UnicodeDecodeError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                for name, pat in pats.items():
                    if pat.search(node.value):
                        found.append({"file": rel, "line": node.lineno, "name": name,
                                      "text": node.value[:80]})
    return found


def verify(root, migration_file, schema_file=None, edges_file=None):
    """Run the shadow-run. Returns a dict with verdict, exit_code, reason, queries, routes."""
    root = Path(root).resolve()
    ops = parse_migration(Path(migration_file).read_text(encoding="utf-8"))
    cols = {f"{o['table']}.{o['col']}" for o in ops}
    if not indexer.baseline_path(root).exists():
        # Without the pre-edit state, the 'before' side is the already-edited code and a
        # fixed repo would pass with zero queries checked. Refuse instead.
        raise ValueError(
            "no baseline: run the map step before editing "
            "(blast_radius <file:function> --root <repo>)")
    # Seed data comes from the pre-edit schema saved by the map step, not from the schema
    # file the agent may already have changed. An explicit schema_file overrides it.
    if schema_file:
        schema = Path(schema_file)
        if not schema.exists():
            raise FileNotFoundError(f"schema file not found: {schema}")
    else:
        schema = indexer.baseline_schema(root)
        if not schema.exists():
            raise ValueError("baseline has no schema copy: run the map step with --schema <schema.sql> "
                             "(add --reset-baseline if a baseline already exists)")
    edges = Path(edges_file) if edges_file else indexer.baseline_edges(root)
    if not edges.exists():
        edges = None

    indexer.build(root)
    cur = indexer.open_store(root)
    base = indexer.open_baseline(root)
    try:
        affected = affected_queries(base, cols)
        current = {qid: _current_sql(cur, qid) for qid in affected}
        funcs = sorted({f for a in affected.values() for f in a["funcs"]})
        untested = [f for f in funcs if not query.tests_of(base, f)]
        routes_by_q = {qid: sorted({r for f in a["funcs"] for r in query.routes_of(base, f)})
                       for qid, a in affected.items()}
    finally:
        base.close()
        cur.close()

    tmp = Path(tempfile.mkdtemp(prefix="blast_verify_"))
    try:
        seed_db = tmp / "seed.db"
        seedmod.build_db(seed_db, schema, edges)
        base_data = _data(seed_db)

        before = {}
        for i, (qid, a) in enumerate(affected.items()):
            db = tmp / f"before_{i}.db"
            shutil.copy(seed_db, db)
            before[qid] = _run_query(db, a["sql"])

        migrated = tmp / "migrated.db"
        shutil.copy(seed_db, migrated)
        migration_error = _apply(migrated, ops)
        migrated_data = _data(migrated) if migration_error is None else None

        rows_out = []
        for i, (qid, a) in enumerate(affected.items()):
            b = before[qid]
            sql_after = current[qid]
            if migration_error is not None:
                after_status, detail, status = "error", f"migration fails: {migration_error}", "blocked"
            elif sql_after is None:
                after_status, detail, status = "error", "query removed from source", "blocked"
            else:
                db = tmp / f"after_{i}.db"
                shutil.copy(migrated, db)
                after = _run_query(db, sql_after)
                after_status = after[0]
                if after[0] == "error":
                    detail, status = after[1], "blocked"
                elif after != b:
                    detail, status = "different result", "warning"
                else:
                    detail, status = "same result", "same"
            rows_out.append({
                "id": qid, "file": a["file"], "line": a["line"],
                "sql_before": a["sql"], "sql_after": sql_after, "status": status,
                "before_status": b[0], "after_status": after_status, "detail": detail,
                "routes": routes_by_q[qid],
            })

        if migrated_data is None:
            row_counts_ok = False
            values_ok = False
        else:
            row_counts_ok = ({t: len(r) for t, r in base_data.items()}
                             == {t: len(r) for t, r in migrated_data.items()})
            values_ok = base_data == migrated_data
        try:
            rollback_ok = _rollback_ok(seed_db, ops, tmp)
        except sqlite3.Error:
            rollback_ok = False  # a migration that cannot even run inside a transaction fails the check
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    blocked = [r for r in rows_out if r["status"] == "blocked"]
    warned = [r for r in rows_out if r["status"] == "warning"]
    stale = stale_test_refs(root, {o["col"] for o in ops})
    if migration_error is not None:
        verdict, reason = "Blocked", "migration fails to apply"
    elif blocked:
        verdict, reason = "Blocked", f"{len(blocked)} queries fail"
    elif not rollback_ok:
        verdict, reason = "Blocked", "rollback does not restore state"
    elif not row_counts_ok:
        verdict, reason = "Blocked", "row count changed"
    elif warned or stale or not values_ok:
        parts = []
        if warned:
            parts.append(f"{len(warned)} queries return different results")
        if stale:
            parts.append(f"{len(stale)} test string(s) still use an old name")
        if not values_ok:
            parts.append("table values changed")
        verdict, reason = "Warning", "; ".join(parts)
    else:
        verdict, reason = "Passed", "results identical on all tested paths"

    if verdict == "Blocked":
        routes = sorted({r for q in blocked for r in q["routes"]})
    elif verdict == "Warning":
        routes = sorted({r for q in warned for r in q["routes"]})
    else:
        routes = sorted({r for q in rows_out for r in q["routes"]})
    untested_set = set(untested)
    routes_untested = sorted({r for qid, a in affected.items() if a["funcs"] & untested_set
                              for r in routes_by_q[qid]})

    return {
        "verdict": verdict,
        "exit_code": EXIT[verdict],
        "reason": reason,
        "migration": [describe(o) for o in ops],
        "affected_count": len(affected),
        "queries": rows_out,
        "routes": routes,
        "routes_untested": routes_untested,
        "untested": untested,
        "stale_refs": stale,
        "row_check": "ok" if (row_counts_ok and values_ok) else "changed",
        "rollback_check": rollback_ok,
    }


def render(res):
    """Text lines for a verify() result."""
    lines = [f"Migration: {'; '.join(res['migration'])}",
             f"Affected queries (graph): {res['affected_count']}"]
    for q in res["queries"]:
        lines.append(f"  {q['id']}  {q['file']}:{q['line']}  {q['sql_before']}")
        if q["sql_after"] and q["sql_after"] != q["sql_before"]:
            lines.append(f"      now:    {q['sql_after']}")
        detail = q["detail"] if q["status"] != "same" else ""
        lines.append(f"      before: {q['before_status']}  after: {q['after_status']}  {detail}".rstrip())
    lines.append(f"Row check: {res['row_check']}")
    lines.append(f"Rollback check: {'ok' if res['rollback_check'] else 'FAILED'}")
    untested = res["untested"]
    lines.append(f"Untested paths: {len(untested)}" + (f" ({', '.join(untested)})" if untested else ""))
    if res["routes_untested"]:
        lines.append(f"Untested routes: {', '.join(res['routes_untested'])}")
    for ref in res["stale_refs"]:
        lines.append(f"Old name in test: {ref['file']}:{ref['line']}  '{ref['name']}'  ({ref['text']!r})")

    v = res["verdict"]
    routes = ", ".join(res["routes"]) if res["routes"] else "no route"
    if v == "Blocked":
        lines.append(f"{EMOJI[v]} Blocked: {res['reason']}. Breaks: {routes}.")
    elif v == "Warning":
        affected = f" Affected: {routes}." if res["routes"] else ""
        lines.append(f"{EMOJI[v]} Warning: {res['reason']}.{affected}")
    elif res["affected_count"] == 0:
        lines.append(f"{EMOJI[v]} Passed: no tracked queries touch the migrated columns. "
                     "SELECT * is not tracked.")
    else:
        lines.append(f"{EMOJI[v]} Passed: {res['reason']}. Routes checked: {routes}.")
    return lines


def check(root, migration_file, schema_file=None, edges_file=None, out=print):
    """Print the verify() report. Returns exit code: 0 Passed, 1 Blocked, 2 Warning."""
    res = verify(root, migration_file, schema_file, edges_file)
    for line in render(res):
        out(line)
    return res["exit_code"]
