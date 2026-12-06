import asyncio
import subprocess
import sys
from pathlib import Path

from blast_radius import api, cli, indexer, query, sql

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
    assert counts["files"] == 8
    assert counts["functions"] == 9
    assert counts["tests"] == 2
    assert counts["routes"] == 2
    assert counts["calls"] == 4
    assert counts["tests_edges"] == 2
    assert counts["queries"] == 4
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


def test_fstring_sql_is_a_query(tmp_path):
    _write(tmp_path, {"b.py": (
        "def charge(conn, order_id):\n"
        "    return conn.execute(f\"SELECT total FROM orders WHERE id = {order_id}\")\n"
    )})
    counts = indexer.build(tmp_path)
    assert counts["queries"] == 1
    conn = indexer.open_store(tmp_path)
    try:
        rows = list(conn.execute("MATCH (q:Query) RETURN q.key AS key, q.sql AS sql"))
    finally:
        conn.close()
    assert rows == [{"key": "b.py::charge#1", "sql": "SELECT total FROM orders WHERE id = ?"}]


def test_orm_call_becomes_query(tmp_path):
    _copy_sample(tmp_path)
    indexer.build(tmp_path)
    conn = indexer.open_store(tmp_path)
    try:
        rows = list(conn.execute(
            "MATCH (f:Function)-[:RUNS]->(q:Query) WHERE f.name = 'list_invoices' "
            "RETURN q.sql AS sql"))
    finally:
        conn.close()
    assert [r["sql"] for r in rows] == ["SELECT orders.total FROM orders ORDER BY orders.total"]


def test_routes_are_handled_functions(tmp_path):
    _copy_sample(tmp_path)
    indexer.build(tmp_path)
    conn = indexer.open_store(tmp_path)
    try:
        assert query.routes_of(conn, "billing.py::charge_order") == ["POST /checkout"]
        assert query.routes_of(conn, "orders.py::order_total") == []
    finally:
        conn.close()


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


def test_map_saves_baseline_and_reports_routes(tmp_path):
    _copy_sample(tmp_path)
    res = api.map_target(tmp_path, "billing.py:charge_order")
    assert res["error"] is None
    assert res["routes"] == ["POST /checkout"]
    assert res["touched"]["orders.total"] == ["READS"]
    assert indexer.baseline_path(tmp_path).exists()
    indexer.build(tmp_path)  # rebuilding the current graph must not remove the baseline
    assert indexer.baseline_path(tmp_path).exists()


def test_sample_caller_tree(tmp_path):
    _copy_sample(tmp_path)
    lines, summary = _tree_lines(tmp_path, "billing.py:charge_order")
    assert lines[0].startswith("charge_order  billing.py:1  [UNTESTED]")
    assert "checkout  api.py:9  [UNTESTED]" in lines[1]
    assert summary == ("Target itself has no direct tests. "
                       "Unverified: 1 of 1 dependents have no tests.")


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


def test_mcp_tools_registered():
    from blast_radius import mcp_server
    tools = asyncio.run(mcp_server.mcp.list_tools())
    assert {"blast_radius", "verify_change"} <= {t.name for t in tools}


def test_cli_end_to_end_subprocess():
    out = subprocess.run(
        [sys.executable, "-m", "blast_radius", "billing.py:charge_order", "--root", str(SAMPLE)],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=True,
    )
    assert "checkout" in out.stdout
    assert "Unverified: 1 of 1 dependents" in out.stdout
    assert "Routes: POST /checkout" in out.stdout


def test_flask_route_methods_and_client_tests(tmp_path):
    """Flask-style @app.route(path, methods=[...]) and class-based pytest tests that call
    the route through a test client are linked to the handler."""
    _write(tmp_path, {
        "app.py": (
            "from flask import Flask\n"
            "app = Flask(__name__)\n\n"
            "@app.route('/items', methods=['GET', 'POST'])\n"
            "def items():\n"
            "    return []\n\n"
            "@app.route('/')\n"
            "def index():\n"
            "    return 'hi'\n"
        ),
        "tests/test_app.py": (
            "class TestApp:\n"
            "    def test_index(self, client):\n"
            "        assert client.get('/').status_code == 200\n\n"
            "    def test_items_post(self, client):\n"
            "        client.post('/items', data={})\n"
        ),
    })
    counts = indexer.build(tmp_path)
    assert counts["routes"] == 3  # GET /items, POST /items, GET /
    conn = indexer.open_store(tmp_path)
    try:
        assert query.routes_of(conn, "app.py::items") == ["GET /items", "POST /items"]
        assert query.tests_of(conn, "app.py::index") == ["TestApp.test_index"]
        assert query.tests_of(conn, "app.py::items") == ["TestApp.test_items_post"]
    finally:
        conn.close()
