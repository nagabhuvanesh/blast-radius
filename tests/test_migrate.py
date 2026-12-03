import shutil
from pathlib import Path

import pytest

from blast_radius import migrate

ROOT = Path(__file__).resolve().parent.parent
SAMPLE = ROOT / "sample_repo"


@pytest.fixture
def repo(tmp_path):
    dst = tmp_path / "repo"
    shutil.copytree(SAMPLE, dst, ignore=shutil.ignore_patterns("__pycache__"))
    return dst


def _run(repo, mig_name):
    lines = []
    code = migrate.check(repo, repo / "migrations" / mig_name, repo / "seed.sql",
                         out=lines.append)
    return code, "\n".join(lines)


def test_parse_rename_and_drop():
    r = migrate.parse_migration("ALTER TABLE orders RENAME COLUMN total TO amount;")
    assert (r["kind"], r["table"], r["col"], r["new"]) == ("rename", "orders", "total", "amount")
    d = migrate.parse_migration("alter table orders drop column total")
    assert (d["kind"], d["table"], d["col"]) == ("drop", "orders", "total")


def test_parse_rejects_other_ddl():
    with pytest.raises(ValueError):
        migrate.parse_migration("ALTER TABLE orders ADD COLUMN note TEXT;")


def test_rename_total_is_blocked(repo):
    code, out = _run(repo, "0002_rename_total.sql")
    assert code == 1
    assert "before: ok  after: error  no such column: total" in out
    assert out.count("after: error") == 2
    assert "Row check: ok" in out
    assert "Rollback check: ok" in out
    assert "Untested paths: 1 (orders.py::apply_discount)" in out
    assert out.strip().endswith("Blocked: 2 queries changed, 1 paths untested")


def test_rename_unused_column_passes(repo):
    code, out = _run(repo, "0003_rename_status.sql")
    assert code == 0
    assert "Affected queries (graph): 0" in out
    assert "Passed: no tracked queries touch orders.status" in out


def test_drop_column_is_blocked(repo):
    mig = repo / "migrations" / "drop_total.sql"
    mig.write_text("ALTER TABLE orders DROP COLUMN total;\n", encoding="utf-8")
    code, out = _run(repo, "drop_total.sql")
    assert code == 1
    assert "Rollback check: ok" in out
    assert out.count("after: error") == 2


def test_migration_node_recorded(repo):
    from blast_radius import indexer
    _run(repo, "0002_rename_total.sql")
    conn = indexer.open_store(repo)
    try:
        rows = list(conn.execute(
            "MATCH (m:Migration)-[:MIGRATES]->(c:Column) RETURN m.kind AS kind, c.key AS key"))
    finally:
        conn.close()
    assert [(r["kind"], r["key"]) for r in rows] == [("rename", "orders.total")]
