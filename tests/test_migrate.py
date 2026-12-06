import json
import shutil
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from blast_radius import api, cli, indexer, migrate, seed

ROOT = Path(__file__).resolve().parent.parent
SAMPLE = ROOT / "sample_repo"

# What an agent changes to follow the total -> amount rename.
FIX = {
    "billing.py": [("SELECT total FROM", "SELECT amount FROM")],
    "orders.py": [("SELECT id, total FROM", "SELECT id, amount FROM"),
                  ("SET total = total *", "SET amount = amount *")],
    "invoices.py": [("Order.total", "Order.amount")],
    "db.py": [("total = Column(Float)", "amount = Column(Float)")],
    "tests/test_invoices.py": [("total=", "amount=")],
}


@pytest.fixture
def repo(tmp_path):
    """A scratch repo that was mapped before any edit, the way the agent workflow runs."""
    dst = tmp_path / "repo"
    shutil.copytree(SAMPLE, dst, ignore=shutil.ignore_patterns("__pycache__", ".blast"))
    _map(dst)
    return dst


def _unmapped(tmp_path):
    dst = tmp_path / "unmapped"
    shutil.copytree(SAMPLE, dst, ignore=shutil.ignore_patterns("__pycache__", ".blast"))
    return dst


def _map(repo):
    """The map step: saves the baseline graph before the edit."""
    res = api.map_target(repo, "billing.py:charge_order")
    assert res["error"] is None


def _apply_fix(repo):
    for rel, pairs in FIX.items():
        p = repo / rel
        text = p.read_text(encoding="utf-8")
        for old, new in pairs:
            assert old in text, (rel, old)
            text = text.replace(old, new)
        p.write_text(text, encoding="utf-8")


def _run(repo, migration_file):
    lines = []
    code = migrate.check(repo, migration_file, out=lines.append)
    return code, "\n".join(lines)


def test_parse_rename_drop_retype():
    (r,) = migrate.parse_migration("ALTER TABLE orders RENAME COLUMN total TO amount;")
    assert (r["kind"], r["table"], r["col"], r["new"]) == ("rename", "orders", "total", "amount")
    (d,) = migrate.parse_migration("alter table orders drop column total")
    assert (d["kind"], d["table"], d["col"]) == ("drop", "orders", "total")
    (t,) = migrate.parse_migration("ALTER TABLE orders ALTER COLUMN total TYPE text;")
    assert (t["kind"], t["col"], t["new"]) == ("retype", "total", "TEXT")
    ops = migrate.parse_migration(
        "ALTER TABLE orders RENAME COLUMN total TO amount; "
        "ALTER TABLE orders ALTER COLUMN amount TYPE TEXT;")
    assert [o["kind"] for o in ops] == ["rename", "retype"]


def test_parse_rejects_other_ddl():
    with pytest.raises(ValueError):
        migrate.parse_migration("ALTER TABLE orders ADD COLUMN note TEXT;")


def test_rename_total_is_blocked(repo):
    code, out = _run(repo, repo / "migrations" / "0002_rename_total.sql")
    assert code == 1
    assert "before: ok  after: error  no such column: total" in out
    assert "Row check: ok" in out
    assert "Rollback check: ok" in out
    assert "Untested paths: 2 (billing.py::charge_order, orders.py::apply_discount)" in out
    assert "Blocked: 4 queries fail. Breaks: GET /invoices, POST /checkout." in out


def test_blocked_result_lists_failing_queries_as_json(repo):
    res = migrate.verify(repo, repo / "migrations" / "0002_rename_total.sql")
    assert res["verdict"] == "Blocked"
    failing = {q["id"]: q for q in res["queries"] if q["status"] == "blocked"}
    charge = failing["billing.py::charge_order#1"]
    assert charge["file"] == "billing.py" and charge["line"] == 2
    assert "no such column" in charge["detail"]
    assert res["routes"] == ["GET /invoices", "POST /checkout"]
    json.dumps(res, default=str)  # must be serialisable for the agent loop


def test_fixed_queries_pass_when_baseline_saved_before_edit(repo):
    _map(repo)
    _apply_fix(repo)
    code, out = _run(repo, repo / "migrations" / "0002_rename_total.sql")
    assert code == 0, out
    assert "Passed: results identical on all tested paths. Routes checked: GET /invoices, POST /checkout." in out


def test_type_change_warns_then_revert_passes(repo, tmp_path):
    _map(repo)
    _apply_fix(repo)
    twist = tmp_path / "twist.sql"
    twist.write_text("ALTER TABLE orders RENAME COLUMN total TO amount;\n"
                     "ALTER TABLE orders ALTER COLUMN amount TYPE TEXT;\n", encoding="utf-8")
    code, out = _run(repo, twist)
    assert code == 2, out
    assert "Warning: 4 queries return different results; table values changed. Affected: GET /invoices, POST /checkout." in out
    assert "Rollback check: ok" in out
    code, out = _run(repo, repo / "migrations" / "0002_rename_total.sql")
    assert code == 0, out


def test_retype_rebuild_keeps_rows(tmp_path):
    db = tmp_path / "seed.db"
    seed.build_db(db, SAMPLE / "schema.sql", SAMPLE / "seed_edges.sql")
    ops = migrate.parse_migration("ALTER TABLE orders ALTER COLUMN total TYPE TEXT;")
    assert migrate._apply(db, ops) is None
    con = sqlite3.connect(db)
    try:
        assert con.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == seed.ROWS_PER_TABLE + 5
        decl = con.execute("SELECT type FROM pragma_table_info('orders') WHERE name='total'").fetchone()
    finally:
        con.close()
    assert decl[0] == "TEXT"


def test_unused_column_rename_passes(repo):
    code, out = _run(repo, repo / "migrations" / "0003_rename_status.sql")
    assert code == 0
    assert "Affected queries (graph): 0" in out
    assert "Passed: no tracked queries touch" in out


def test_drop_column_is_blocked(repo, tmp_path):
    mig = tmp_path / "drop_total.sql"
    mig.write_text("ALTER TABLE orders DROP COLUMN total;\n", encoding="utf-8")
    code, out = _run(repo, mig)
    assert code == 1
    assert "Rollback check: ok" in out
    assert "Blocked:" in out


def test_seed_has_generated_and_edge_rows(tmp_path):
    db = tmp_path / "s.db"
    seed.build_db(db, SAMPLE / "schema.sql", SAMPLE / "seed_edges.sql")
    con = sqlite3.connect(db)
    try:
        n = con.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        nulls = con.execute("SELECT COUNT(*) FROM orders WHERE total IS NULL").fetchone()[0]
        ties = con.execute("SELECT COUNT(*) FROM orders WHERE total = 9.5").fetchone()[0]
    finally:
        con.close()
    assert n == seed.ROWS_PER_TABLE + 5
    assert nulls == 1
    assert ties >= 2


# --- baseline guard -------------------------------------------------------

def test_verify_refuses_without_baseline(tmp_path):
    dst = _unmapped(tmp_path)
    with pytest.raises(ValueError, match="no baseline"):
        migrate.verify(dst, dst / "migrations" / "0002_rename_total.sql")


def test_fixed_code_without_baseline_is_refused_not_passed(tmp_path):
    """The old false pass: code already fixed, no baseline -> 'Passed' with 0 queries checked."""
    dst = _unmapped(tmp_path)
    _apply_fix(dst)
    with pytest.raises(ValueError, match="no baseline"):
        migrate.verify(dst, dst / "migrations" / "0002_rename_total.sql")


def test_map_after_edit_keeps_pre_edit_baseline(repo):
    _apply_fix(repo)
    res = api.map_target(repo, "billing.py:charge_order")
    assert res["baseline"] == "kept"
    res = migrate.verify(repo, repo / "migrations" / "0002_rename_total.sql")
    assert res["verdict"] == "Passed"
    assert res["affected_count"] == 4  # checked against the pre-edit state, not vacuous


def test_map_reset_replaces_baseline(repo):
    _apply_fix(repo)
    res = api.map_target(repo, "billing.py:charge_order", reset_baseline=True)
    assert res["baseline"] == "saved"
    res = migrate.verify(repo, repo / "migrations" / "0002_rename_total.sql")
    assert res["affected_count"] == 0  # reset made the edited code the new 'before'


# --- warning detail -------------------------------------------------------

def test_warning_names_query_whose_result_changed(repo, tmp_path):
    _apply_fix(repo)
    twist = tmp_path / "twist.sql"
    twist.write_text("ALTER TABLE orders RENAME COLUMN total TO amount;\n"
                     "ALTER TABLE orders ALTER COLUMN amount TYPE TEXT;\n", encoding="utf-8")
    res = migrate.verify(repo, twist)
    assert res["verdict"] == "Warning"
    by_id = {q["id"]: q for q in res["queries"]}
    assert by_id["invoices.py::list_invoices#1"]["status"] == "warning"
    assert by_id["invoices.py::list_invoices#1"]["detail"] == "different result"


def test_text_type_changes_sort_order(tmp_path):
    """The spec's twist: after TEXT, 10.0 and 100.0 sort before 9.5."""
    db = tmp_path / "seed.db"
    seed.build_db(db, SAMPLE / "schema.sql", SAMPLE / "seed_edges.sql")
    sql = "SELECT total FROM orders WHERE id IN (9002, 9004, 9005) ORDER BY total"
    before = migrate._run_query(db, sql)[1]
    assert before == [(9.5,), (10.0,), (100.0,)]
    retyped = tmp_path / "retyped.db"
    shutil.copy(db, retyped)
    assert migrate._apply(retyped, migrate.parse_migration(
        "ALTER TABLE orders ALTER COLUMN total TYPE TEXT;")) is None
    after = migrate._run_query(retyped, sql)[1]
    assert after == [("10.0",), ("100.0",), ("9.5",)]


# --- CLI ------------------------------------------------------------------

def test_cli_json_verdict(repo, capsys):
    code = cli.main(["migrate", str(repo / "migrations" / "0002_rename_total.sql"),
                     "--root", str(repo), "--json"])
    res = json.loads(capsys.readouterr().out)
    assert code == 1
    assert res["verdict"] == "Blocked" and res["exit_code"] == 1


def test_cli_migrate_without_baseline_exits_1(tmp_path, capsys):
    dst = _unmapped(tmp_path)
    code = cli.main(["migrate", str(dst / "migrations" / "0002_rename_total.sql"), "--root", str(dst)])
    assert code == 1
    assert "no baseline" in capsys.readouterr().err


def test_cli_map_reports_kept_then_reset(tmp_path, capsys):
    dst = _unmapped(tmp_path)
    cli.main(["billing.py:charge_order", "--root", str(dst)])
    assert "Baseline saved" in capsys.readouterr().out
    cli.main(["billing.py:charge_order", "--root", str(dst)])
    assert "Baseline kept" in capsys.readouterr().out
    cli.main(["billing.py:charge_order", "--root", str(dst), "--reset-baseline"])
    assert "Baseline saved" in capsys.readouterr().out


# --- MCP over stdio -------------------------------------------------------

def _mcp_call(name, arguments):
    msgs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                    "clientInfo": {"name": "test", "version": "0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
         "params": {"name": name, "arguments": arguments}},
    ]
    # Keep stdin open until the reply arrives: closing it early lets the server drop the
    # queued request, which is an EOF race, not how an MCP client behaves.
    proc = subprocess.Popen([sys.executable, "-m", "blast_radius.mcp_server"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8", cwd=ROOT)
    watchdog = threading.Timer(120, proc.kill)
    watchdog.start()
    try:
        for m in msgs:
            proc.stdin.write(json.dumps(m) + "\n")
        proc.stdin.flush()
        for line in proc.stdout:
            if line.startswith("{"):
                msg = json.loads(line)
                if msg.get("id") == 2:
                    return msg["result"]
        raise AssertionError(f"no tools/call response.\nstderr: {proc.stderr.read()}")
    finally:
        watchdog.cancel()
        proc.kill()
        proc.wait()


def test_mcp_verify_change_over_stdio(repo):
    res = _mcp_call("verify_change", {"migration_file": str(repo / "migrations" / "0002_rename_total.sql"),
                                      "root": str(repo)})
    assert not res.get("isError")
    assert json.loads(res["content"][0]["text"])["verdict"] == "Blocked"


def test_mcp_verify_change_without_baseline_is_error(tmp_path):
    dst = _unmapped(tmp_path)
    res = _mcp_call("verify_change", {"migration_file": str(dst / "migrations" / "0002_rename_total.sql"),
                                      "root": str(dst)})
    assert res.get("isError") is True
    assert "no baseline" in res["content"][0]["text"]


def test_mcp_blast_radius_over_stdio(tmp_path):
    dst = _unmapped(tmp_path)
    res = _mcp_call("blast_radius", {"target": "billing.py:charge_order", "root": str(dst)})
    assert not res.get("isError")
    text = res["content"][0]["text"]
    assert "Routes: POST /checkout" in text
    assert "Baseline saved" in text


def test_edited_schema_does_not_change_baseline_seed(repo):
    """Bug found on a real project: after the agent edits schema.sql, the shadow-run used the
    edited schema as the 'before' seed, crashed in the rollback check, and printed a traceback.
    The seed must come from the schema saved at map time, and the run must give a verdict."""
    schema = repo / "schema.sql"
    schema.write_text(schema.read_text(encoding="utf-8").replace("total REAL", "amount REAL"),
                      encoding="utf-8")
    res = migrate.verify(repo, repo / "migrations" / "0002_rename_total.sql")
    assert res["verdict"] == "Blocked"
    assert res["reason"] == "4 queries fail"
    assert res["rollback_check"] is True


def test_schema_from_map_is_used_for_seed(tmp_path):
    dst = _unmapped(tmp_path)
    api.map_target(dst, "billing.py:charge_order", schema=dst / "schema.sql")
    assert indexer.baseline_schema(dst).exists()
    (dst / "schema.sql").unlink()  # the schema file is gone after mapping: baseline still works
    res = migrate.verify(dst, dst / "migrations" / "0002_rename_total.sql")
    assert res["verdict"] == "Blocked"


def test_verify_without_schema_copy_gives_clear_error(tmp_path):
    dst = _unmapped(tmp_path)
    (dst / "schema.sql").unlink()
    api.map_target(dst, "billing.py:charge_order")  # map without a schema file
    with pytest.raises(ValueError, match="no schema copy"):
        migrate.verify(dst, dst / "migrations" / "0002_rename_total.sql")


def test_old_name_in_test_string_gives_warning(repo):
    """Real case: a test asserts the column name as text, so it breaks after the rename even
    though no query does. Whole words only: 'totals' must not match 'total'."""
    _apply_fix(repo)
    (repo / "tests" / "test_schema_names.py").write_text(
        "def test_columns():\n"
        "    assert 'total' in ['id', 'amount']\n"
        "    assert 'totals' in ['x']\n", encoding="utf-8")
    res = migrate.verify(repo, repo / "migrations" / "0002_rename_total.sql")
    assert res["verdict"] == "Warning"
    assert res["reason"] == "1 test string(s) still use an old name"
    assert res["stale_refs"] == [{"file": "tests/test_schema_names.py", "line": 2, "name": "total",
                                  "text": "total"}]
    out = "\n".join(migrate.render(res))
    assert "Old name in test: tests/test_schema_names.py:2" in out
    assert "Warning: 1 test string(s) still use an old name." in out
