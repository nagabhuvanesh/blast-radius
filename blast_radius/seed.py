"""Seed SQLite data: generated rows from the schema, plus hand-written edge rows.

Generated rows: ROWS_PER_TABLE rows per table, values chosen by column type, deterministic.
Edge rows (seed_edges.sql): NULLs, tied values and values that sort differently as text, so
that result diffs show up in the shadow-run.
"""

import random
import sqlite3
from pathlib import Path

ROWS_PER_TABLE = 20
RNG_SEED = 7


def _value(col, i, rng):
    _cid, name, ctype, _notnull, _default, pk = col
    ctype = (ctype or "").upper()
    if pk:
        return i
    if "INT" in ctype:
        return rng.randint(1, 3)
    if any(t in ctype for t in ("REAL", "FLOA", "DOUB")):
        return round(rng.uniform(1, 100), 2)
    if "status" in name.lower():
        return rng.choice(["paid", "open"])
    return f"{name}-{i}"


def build_db(db, schema_file, edges_file=None):
    """Create db from schema_file, add generated rows, then the edge rows if given."""
    rng = random.Random(RNG_SEED)
    con = sqlite3.connect(db)
    try:
        con.executescript(Path(schema_file).read_text(encoding="utf-8"))
        names = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
            "ORDER BY name")]
        for name in names:
            cols = con.execute(f'PRAGMA table_info("{name}")').fetchall()
            marks = ",".join("?" * len(cols))
            for i in range(1, ROWS_PER_TABLE + 1):
                con.execute(f'INSERT INTO "{name}" VALUES ({marks})',
                            [_value(c, i, rng) for c in cols])
        if edges_file:
            con.executescript(Path(edges_file).read_text(encoding="utf-8"))
        con.commit()
    finally:
        con.close()
