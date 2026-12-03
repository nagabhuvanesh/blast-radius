import subprocess
import sys
from pathlib import Path

from blast_radius import cli, indexer, query, sql

ROOT = Path(__file__).resolve().parent.parent
SAMPLE = ROOT / "sample_repo"


def _write(root, files):
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")


def _tree_lines(root, target):
    indexer.build(root)
    conn = indexer.open_store(root)
    try:
        keys = query.find_function(conn, target)
        assert len(keys) == 1, keys
        lines, summary = query.render(query.build_tree(conn, keys[0]))
    finally:
        conn.close()
    return lines, summary


def _copy_sample(dst):
    _write(dst, {p.relative_to(SAMPLE).as_posix(): p.read_text(encoding="utf-8")
                 for p in SAMPLE.rglob("*.py")})


def test_sample_counts_and_edges(tmp_path):
    _copy_sample(tmp_path)
    counts = indexer.build(tmp_path)
    assert counts["files"] == 6
    assert counts["functions"] == 5
    assert counts["tests"] == 2
    assert counts["calls"] == 2
    assert counts["tests_edges"] == 2
    assert counts["queries"] == 2
    assert counts["tables"] == 1
    assert counts["columns"] == 2
    assert counts["sql_dynamic"] == 0
    assert counts["sql_unparsed"] == 0
    assert counts["sql_unresolved_cols"] == 0
    assert counts["skipped"] == []


def test_sql_parse_select_alias_and_where():
    p = sql.parse("SELECT o.id, o.total FROM orders o WHERE o.status = ? AND id > 3")
    assert p["op"] == "SELECT"
    assert p["tables_read"] == {"orders"}
    assert sorted(sql.resolve_col(p, q, c) for q, c in p["cols_read"]) == [
        "orders.id", "orders.id", "orders.status", "orders.total"]


def test_sql_parse_update_reads_rhs_and_where():
    p = sql.parse("UPDATE orders SET total = total * ? WHERE id = ?")
    assert p["tables_write"] == {"orders"}
    assert [c for _, c in p["cols_write"]] == ["total"]
    reads = {sql.resolve_col(p, q, c) for q, c in p["cols_read"]}
    assert reads == {"orders.total", "orders.id"}


def test_sql_parse_insert_with_columns():
    p = sql.parse("INSERT INTO orders (id, total) VALUES (?, ?)")
    assert p["op"] == "INSERT"
    assert p["tables_write"] == {"orders"}
    assert {sql.resolve_col(p, q, c) for q, c in p["cols_write"]} == {"orders.id", "orders.total"}


def test_sql_parse_delete_and_unsupported():
    p = sql.parse("DELETE FROM orders WHERE id = ?")
    assert p["tables_write"] == {"orders"}
    assert sql.parse("PRAGMA table_info(orders)") is None
    assert sql.parse("SELECT 1") is None


def test_sql_join_unqualified_column_unresolved():
    p = sql.parse("SELECT id FROM orders JOIN users ON users.id = orders.uid")
    assert sql.resolve_col(p, None, "id") is None
    assert sql.resolve_col(p, "users", "id") == "users.id"


def test_dynamic_sql_counted(tmp_path):
    _write(tmp_path, {"d.py": (
        "def f(conn, t):\n"
        "    conn.execute('SELECT * FROM ' + t)\n"
    )})
    counts = indexer.build(tmp_path)
    assert counts["sql_dynamic"] == 1
    assert counts["queries"] == 0


def test_touches_for_update_function(tmp_path):
    _copy_sample(tmp_path)
    indexer.build(tmp_path)
    conn = indexer.open_store(tmp_path)
    try:
        key = query.find_function(conn, "orders.py:apply_discount")[0]
        t = query.touches(conn, [key])
    finally:
        conn.close()
    assert t == {
        "orders": ["WRITES"],
        "orders.id": ["READS"],
        "orders.total": ["READS", "WRITES"],
    }


def test_sample_caller_tree(tmp_path):
    _write(tmp_path, {p.relative_to(SAMPLE).as_posix(): p.read_text(encoding="utf-8")
                      for p in SAMPLE.rglob("*.py")})
    lines, summary = _tree_lines(tmp_path, "billing.py:charge")
    assert lines[0].startswith("charge  billing.py:1  [UNTESTED]")
    assert "checkout  shop.py:4  [tested by test_checkout]" in lines[1]
    assert "handle_request  api.py:4  [UNTESTED]" in lines[2]
    assert summary == ("Target itself has no direct tests. "
                       "Unverified: 1 of 2 dependents have no tests.")


def test_self_method_calls_resolve(tmp_path):
    _write(tmp_path, {
        "order.py": (
            "class Order:\n"
            "    def total(self):\n"
            "        return self.line_sum()\n"
            "    def line_sum(self):\n"
            "        return 0\n"
        ),
        "test_order.py": (
            "from order import Order\n\n"
            "def test_total():\n"
            "    assert Order().total() == 0\n"
        ),
    })
    lines, _ = _tree_lines(tmp_path, "order.py:Order.line_sum")
    assert lines[0].startswith("Order.line_sum  order.py:4  [UNTESTED]")
    assert "Order.total  order.py:2  [tested by test_total]" in lines[1]


def test_cycle_terminates(tmp_path):
    _write(tmp_path, {
        "loop.py": (
            "def ping(n):\n"
            "    return pong(n)\n\n"
            "def pong(n):\n"
            "    return ping(n)\n"
        ),
    })
    lines, _ = _tree_lines(tmp_path, "loop.py:ping")
    assert any("(see above)" in line for line in lines)


def test_ambiguous_name_is_refused(tmp_path, capsys):
    _write(tmp_path, {
        "a.py": "def helper():\n    return 1\n",
        "b.py": "def helper():\n    return 2\n",
    })
    code = cli.main(["helper", "--root", str(tmp_path)])
    err = capsys.readouterr().err
    assert code == 1
    assert "ambiguous" in err


def test_missing_target_exits_1(tmp_path, capsys):
    _write(tmp_path, {"a.py": "def f():\n    return 1\n"})
    code = cli.main(["a.py:nope", "--root", str(tmp_path)])
    assert code == 1
    assert "no function matches" in capsys.readouterr().err


def test_cli_end_to_end_subprocess():
    out = subprocess.run(
        [sys.executable, "-m", "blast_radius", "billing.py:charge", "--root", str(SAMPLE)],
        cwd=ROOT, capture_output=True, text=True, check=True,
    )
    assert "handle_request" in out.stdout
    assert "Unverified: 1 of 2 dependents" in out.stdout
