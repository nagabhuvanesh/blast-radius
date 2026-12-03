# Blast Radius

Check what depends on a function before you change it, and check a column migration against seeded SQLite data. Built for the Relate by Neo4j hackathon ("Context, Connected.").

AI coding assistants write code fast but rarely prove a change is safe. Code can compile and pass unit tests while a raw SQL query or a migration quietly breaks. Blast Radius stores the code's call graph, test links, and database access in a [Relate](https://relatedb.ai) graph, then answers two questions:

1. **Before an edit:** who calls this function, which of those callers have tests, and which tables and columns the code reads or writes.
2. **Before a migration ships:** rename or drop a column, run every query that touches it on seeded data, and compare results before and after.

Blast Radius cannot prove a change is correct. It shows which behaviors were checked, which were not, and what changed where tests and seed data exist.

## Demo output

From `python demo.py` (abridged for width; the real output is the same text):

```
== Before editing: what depends on billing.py:charge? ==
charge  billing.py:1  [UNTESTED]
\- checkout  shop.py:4  [tested by test_checkout]
   \- handle_request  api.py:4  [UNTESTED]

Target itself has no direct tests. Unverified: 1 of 2 dependents have no tests.

Touches: none (no DB access found)

== Migration: rename orders.total (expected: Blocked) ==
Migration: rename orders.total -> orders.amount
Affected queries (graph): 2
  orders.py::2:1  SELECT id, total FROM orders WHERE id = ?
      before: ok  after: error  no such column: total
  orders.py::7:1  UPDATE orders SET total = total * ? WHERE id = ?
      before: ok  after: error  no such column: total
Row check: ok
Rollback check: ok
Untested paths: 1 (orders.py::apply_discount)
Blocked: 2 queries changed, 1 paths untested
(exit 1)
```

## Setup

Tested on Windows 11 with Python 3.12. Other platforms and Python versions are not tested.

```
python -m venv .venv
.venv\Scripts\activate            # Windows
source .venv/bin/activate         # macOS / Linux
pip install -r requirements.txt
```

Run everything from the repo root:

```
python demo.py                    # full demo on sample_repo
python -m pytest -q               # 20 tests
```

Use it on your own repo:

```
python -m blast_radius path/to/file.py:function --root path/to/repo
python -m blast_radius migrate path/to/migration.sql --root path/to/repo --seed path/to/seed.sql
```

Exit code: `0` for a finished check that passed, `1` for Blocked or an error. A `.blast/` folder is created in the repo root on each run. It holds the Relate store and is rebuilt every run.

## Commands

**`blast_radius <file:function>`** prints the caller tree for a function, with test coverage on each node. It then lists the tables and columns the tree reads or writes, and counts SQL the tool skipped or could not fully analyze. A target can also be given as a bare function name if that name is unique.

**`blast_radius migrate <file.sql> --seed <seed.sql>`** accepts one `ALTER TABLE ... RENAME COLUMN` or `ALTER TABLE ... DROP COLUMN` statement. It:

1. Finds every query that reads or writes the column, using the Relate graph.
2. Runs each query on a copy of the seeded SQLite database, before and after applying the migration.
3. Checks that row values survive the migration.
4. Runs `BEGIN; migration; ROLLBACK` and checks that schema and data are restored.
5. Lists affected functions that have no direct test.

Verdicts: `Passed: ...` (exit 0) or `Blocked: ...` (exit 1).

## How Relate is used

Everything the tool reports comes from a Relate graph rebuilt from source on each run. The Python client (`relate-db`) runs embedded, with no server. The store is on disk under `.blast/`.

Graph model:

| Node | Key | Source |
|---|---|---|
| `File` | relative path | every `.py` file |
| `Function` | `file::qualname` | top-level functions and class methods |
| `Test` | `file::test_name` | top-level `test_*` functions in test files |
| `Query` | `file::line:n` | literal SQL passed to `execute` / `executemany` |
| `Table` | table name | from SQL |
| `Column` | `table.column` | from SQL, when the owning table is determinable |
| `Migration` | `table.column:kind` | the migration being checked |

| Edge | From to | Meaning |
|---|---|---|
| `DEFINES` | File to Function or Test | file defines symbol |
| `CALLS` | Function to Function | static call site, `confidence: 'static'` |
| `TESTS` | Test to Function | test body calls the function, `confidence: 'static'` |
| `RUNS` | Function to Query | function executes this SQL |
| `READS`, `WRITES` | Query to Table or Column | SQL reads or writes it |
| `HAS` | Table to Column | column belongs to table |
| `MIGRATES` | Migration to Column | migration changes column |

Queries that drive the output, from `blast_radius/query.py` and `blast_radius/migrate.py`:

```cypher
MATCH (c:Function)-[:CALLS]->(f:Function {key: $k}) RETURN c.key AS key ORDER BY key
MATCH (t:Test)-[:TESTS]->(f:Function {key: $k}) RETURN t.name AS name ORDER BY name
MATCH (f:Function {key: $k})-[:RUNS]->(q:Query)-[:READS]->(t) RETURN t.key AS key
MATCH (f:Function)-[:RUNS]->(q:Query)-[:WRITES]->(c:Column {key: $c})
  RETURN f.key AS fkey, q.key AS qkey, q.sql AS sql
MATCH (m:Migration)-[:MIGRATES]->(c:Column) RETURN m.kind AS kind, c.key AS key
```

The caller tree is built by a Cypher query per node, with recursion in Python and a guard against cycles. Repeated nodes are marked `(see above)`.

## Limits

- **Static, name-based call resolution.** A bare call resolves to a same-file or imported function, or to a unique top-level function in the repo. `self.m()` resolves to the same class. Other `x.m()` calls resolve only if exactly one method has that name. Ambiguous calls are skipped, not guessed. Dynamic dispatch (`getattr`, decorators, callbacks) is not followed.
- **Test links are direct.** A test links to the functions it calls directly. A test that reaches a function through another function does not mark that function as tested.
- **SQL is regex-parsed.** Supported: plain `SELECT`, `INSERT`, `UPDATE`, `DELETE`, `REPLACE` with identifiers. Dynamic SQL (f-strings, concatenation) is skipped and counted. Expressions in a `SELECT` list such as `COUNT(x)` are not attributed to a column. Unqualified columns in multi-table joins are not attributed to a column. Table-level edges are still recorded.
- **Migrations:** only `RENAME COLUMN` and `DROP COLUMN`. Query parameters are bound to `1`; there is no probe data. `SELECT *` is not tracked as a column reader. "Rollback" means the SQL transaction rolls back, not a down-migration.
- **Python only.** Other languages are not parsed.
- **Index rebuilt each run.** Fine for small repos.

## Tools used

- **Relate features:** embedded Python client (`relate-db` 1.5.0), on-disk store, Cypher with parameters, `CREATE`, `MATCH`, `CALLS`/`TESTS`/`RUNS`/`READS`/`WRITES` edges, `ORDER BY`.
- **Third-party libraries:** `relate-db`; `pytest` for tests. Python standard library only otherwise: `ast`, `sqlite3`, `argparse`, `tempfile`, `shutil`, `re`.
- **AI tools:** built with Claude (Anthropic) through Claude Code, including code, tests, and this README.

## Tests

`python -m pytest -q` runs 20 tests in `tests/`:

- indexer counts and edges on `sample_repo`, self-method resolution, cycles, ambiguous and missing targets, dynamic SQL, and the CLI end to end;
- SQL parsing for each supported statement;
- migration verdicts: rename blocked, unused rename passes, drop blocked, migration node recorded.

## Sample repo

`sample_repo/` is a small app: `billing.py`, `shop.py`, `api.py`, `orders.py`, two test files, `seed.sql`, and two migrations. It has tested and untested paths on purpose.

## Not endorsed

This project is not endorsed by Neo4j. Relate is Neo4j's open-source embedded graph database.

## License

MIT. See [LICENSE](LICENSE).
