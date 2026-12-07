# Blast Radius

A safety gate for AI coding agents. Before an agent edits code, Blast Radius shows what depends on it: callers, the routes users hit, which paths have tests, and which tables and columns are touched. After a database migration, it runs the affected queries on seeded SQLite data, before and after the change, and compares the results. The agent gets a verdict and the exact failing queries, fixes them, and reruns until the check passes. Built for the Relate by Neo4j hackathon ("Context, Connected.").

AI coding assistants write code fast but cannot see what they will break. Code can compile and pass unit tests while a raw SQL string or an ORM call quietly breaks a checkout. Blast Radius stores the code's call graph, routes, tests and database access in a [Relate](https://relatedb.ai) graph and answers those questions.

Blast Radius cannot prove a change is correct. It shows which behaviors were checked, which were not, and what changed where the seed data exercises them.

## The loop

1. **Map (before the edit).** `blast_radius billing.py:charge_order` prints the callers, the route `POST /checkout` reached through them, the tests covering them, and the tables and columns touched. It also saves a baseline graph that the shadow-run compares against. The baseline is written only if none exists. Mapping again after an edit keeps the pre-edit baseline. `--reset-baseline` overwrites it on purpose.
2. **Shadow-run (after the edit).** `blast_radius migrate <file.sql>` applies a rename, drop or type change to seeded SQLite data. It runs every query that touches the column, with the baseline SQL before and the current SQL after, and compares rows.
3. **Verdict.**
   - 🔴 **Blocked**: a query fails, the migration does not apply, or rollback does not restore the state.
   - 🟡 **Warning**: a query runs but returns different results (for example, a changed sort order after a type change).
   - 🟢 **Passed**: results match on all tested paths.
   Each verdict names the routes affected.
4. **Self-correction.** `--json` (or the MCP tool `verify_change`) returns the failing queries with file, line and error. The agent fixes them and reruns.

## Quick start

```
python -m venv .venv
.venv\Scripts\activate            # Windows
source .venv/bin/activate         # macOS / Linux
pip install -r requirements.txt

python demo.py                    # full loop on a scratch copy of sample_repo
python inspect_store.py           # open the committed Relate store and run the key query
python -m pytest -q               # project tests (46)
cd sample_repo && python -m pytest -q    # sample app's own tests (2); run inside sample_repo
```

`demo.py` runs: grep baseline, map, rename check (🔴 Blocked, exit 1), a scripted agent fix (🟢 Passed, exit 0), a type-change twist (🟡 Warning, exit 2), and a revert (🟢 Passed, exit 0). The agent's edits are scripted, so no AI client is needed. Expected exit codes are checked at the end. No API key or paid service is needed for anything in this repo.

Use it on your own repo:

```
python -m blast_radius path/to/file.py:function --root path/to/repo
python -m blast_radius migrate path/to/migration.sql --root path/to/repo [--schema schema.sql] [--edges seed_edges.sql] [--json]
```

The map step saves a copy of the pre-edit `schema.sql` (and `seed_edges.sql`, if present) with the baseline. If the schema is not at `<root>/schema.sql`, pass it to the map step:

```
python -m blast_radius app/app.py:handler --root repo --schema repo/app/schema.sql
```

`migrate` seeds its database from that saved copy, so editing `schema.sql` later does not change the "before" state. Without a baseline it refuses with `no baseline` (exit 1). Without a saved schema copy it refuses with `no schema copy`. It never falls back to the current code, because that would pass a fixed repo without checking anything.

### Trying it on a real project

1. Clone the project. Run its own tests first and note the result.
2. Map before any change: `python -m blast_radius <file.py>:<function> --root <repo> --schema <schema.sql>`.
3. Write the migration as a `.sql` file and run `python -m blast_radius migrate <file.sql> --root <repo>`.
4. Fix the code, then check again. A 🟢 Passed means no tracked query or test string still uses the old name.
5. Run the project's own tests again. The check does not replace them.

Tested on `flaskr` (Flask tutorial app): rename `entries.title` → `heading`. Unfixed: 🔴 Blocked, breaks `GET /` and `POST /add`. Fixed code plus test: 🟢 Passed, and the project's suite passes (8 tests). Without the test fix, the tool gives 🟡 Warning, naming `tests/test_flaskr.py:58`.

## MCP server (for AI agents)

`.mcp.json` registers the server for Claude Code. It exposes two tools:

- `blast_radius(target, root, reset_baseline, schema, edges)`: the map step. Saves the baseline (and the schema copy) only if none exists.
- `verify_change(migration_file, root)`: the shadow-run. Returns JSON.

`.mcp.json` uses the Windows venv path `.venv/Scripts/python.exe`. On macOS or Linux, change it to `.venv/bin/python`.

Run it by hand: `python -m blast_radius.mcp_server` (stdio). Tool registration was checked over stdio (`initialize` and `tools/list`). Driving a live agent through it was not tested.

## What is parsed

- **Routes:** functions with a decorator like `@post("/checkout")` or `@app.get("/invoices")`. Key: `POST /checkout`.
- **Calls and tests:** static, by name (see Limits).
- **SQL:** string literals and f-strings passed to `execute` / `executemany`. An f-string hole becomes `?`.
- **SQLAlchemy:** `session.query(Model.col).order_by(Model.col)` where `Model` has `__tablename__`. The tool builds the SQL it produces.

## Migrations

One or more statements separated by `;`:

```
ALTER TABLE orders RENAME COLUMN total TO amount;
ALTER TABLE orders DROP COLUMN total;
ALTER TABLE orders ALTER COLUMN amount TYPE TEXT;
```

SQLite cannot change a column type in place, so the table is rebuilt (create new table, copy rows, drop old). Statements apply in order inside one transaction.

## How Relate is used

- **Mode:** directory. Each graph is a Relate store directory opened with `relate.connect("<path>.relate")`.
- **Why this mode:** the check spans separate processes. The map step runs before the agent edits code; the shadow-run runs later, after the edit, in a new CLI or MCP call. It compares the current graph with the pre-edit one, so that graph must outlive the process that built it. In memory, it would be gone. As a directory, the pre-edit baseline is a plain folder copy (`shutil.copytree`), and judges can open the store and query it.
- **What the graph models:** the code's routes, functions, tests, SQL queries, tables and columns, and how they connect (calls, handles, tests, runs, reads, writes). The question it answers: "if this column or function changes, which user-facing routes break, and are they tested?"

Everything the tool reports comes from Relate graphs. The Python client (`relate-db`) runs embedded, with no server. The current graph is rebuilt from source on each run. The baseline is a copy of the graph saved by the map step. Both are under `.blast/`.

Graph model:

| Node | Key | Source |
|---|---|---|
| `File` | relative path | every `.py` file |
| `Function` | `file::qualname` | top-level functions and class methods |
| `Test` | `file::test_name` | top-level `test_*` functions in test files |
| `Route` | `POST /checkout` | route decorators |
| `Query` | `file::qualname#n` | SQL calls (stable across line shifts) |
| `Table` | table name | from SQL and models |
| `Column` | `table.column` | from SQL and models, with a `table` property |

| Edge | From to | Meaning |
|---|---|---|
| `DEFINES` | File to Function or Test | file defines symbol |
| `CALLS` | Function to Function | static call site, `confidence: 'static'` |
| `TESTS` | Test to Function | test body calls the function, `confidence: 'static'` |
| `HANDLES` | Route to Function | route handler |
| `RUNS` | Function to Query | function executes this SQL |
| `READS`, `WRITES` | Query to Table or Column | SQL reads or writes it |
| `HAS` | Table to Column | column belongs to table |

The key query, from the spec, is a Cypher traversal from a column to every route it can break (`EXISTS { }` form for the test flag):

```cypher
MATCH path = (c:Column {name:'total', table:'orders'})<-[:READS|WRITES]-(q:Query)
             <-[:RUNS]-(f:Function)<-[:CALLS*0..5]-(:Function)<-[:HANDLES]-(r:Route)
RETURN r.path, q.sql, f.name,
       EXISTS { (f)<-[:TESTS]-(:Test) } AS tested
```

The shadow-run takes its affected queries from the baseline graph with this query, per column:

```cypher
MATCH (f:Function)-[:RUNS]->(q:Query)-[:READS]->(c:Column {key: $c})
RETURN f.key AS fkey, q.key AS qkey, q.sql AS sql, q.file AS file, q.line AS line
```

Routes for each query come from `routes_of` in `blast_radius/query.py`, which uses `CALLS*0..5`.

## Where the data lives

- **`store/sample_repo.relate/`** (committed): the graph built from `sample_repo/` before any edit (28 nodes, 37 edges). Open it with `python inspect_store.py`. It prints node and edge counts by type, then runs the key query above:

  ```
  Routes that break if orders.total changes:
    GET /invoices    list_invoices    [tested]  SELECT orders.total FROM orders ORDER BY orders.total
    POST /checkout   charge_order     [UNTESTED]  SELECT total FROM orders WHERE id = ?
  ```

  The script only reads. Opening a store creates empty `.relate.writer` files, which git ignores.
- **`<root>/.blast/graph.relate/`**: the current graph, rebuilt from source on every run.
- **`<root>/.blast/baseline.relate/`**: the pre-edit copy saved by the map step, with `baseline_schema.sql` and `baseline_edges.sql`.

`.blast/` is not committed, because every run rewrites it. To rebuild the committed store yourself: `python -m blast_radius billing.py:charge_order --root sample_repo`, then open `sample_repo/.blast/graph.relate` with `python inspect_store.py sample_repo/.blast/graph.relate`.

## Limits

- **Static, name-based call resolution.** A bare call resolves to a same-file or imported function, or to a unique top-level function in the repo. `self.m()` resolves to the same class. Other `x.m()` calls resolve only if exactly one method has that name. Ambiguous calls are skipped. Dynamic dispatch (`getattr`, callbacks) is not followed.
- **Routes are decorator-based.** Recognized: `@get/@post/@put/@delete/@patch('/x')` and `@app.route('/x', methods=[...])` (GET when `methods` is missing).
- **Test links:** a test links to the functions it calls directly, and to route handlers it calls through a test client with a literal path (`client.get('/')`, method and path must match). Both pytest function tests and `class Test*` methods are read. Tests that only use other test helpers are not linked.
- **Old names in tests:** a rename is also checked against string literals in test files. A test that still asserts the old name gives 🟡 Warning, even if no query fails. Only whole words are matched.
- **SQL is regex-parsed.** Supported: plain `SELECT`, `INSERT`, `UPDATE`, `DELETE`, `REPLACE` with identifiers. Dynamic SQL (non-literal, non-f-string) is skipped and counted. f-string holes are treated as `?` parameters, so a table name built from a variable is not analyzed.
- **SQLAlchemy is read-only and simple.** Only `query(Model.col)` with `order_by(Model.col)` is recognized. The tool builds the SQL itself; it does not run SQLAlchemy.
- **Shadow-run uses seeded data.** Seed rows are generated from the schema (20 per table) plus hand-written edge rows (NULL, ties, text-sorting totals). Query parameters are bound to `1`. A result difference only shows where the seed data exposes it.
- **Migrations:** only rename, drop and type change. `SELECT *` is not tracked. "Rollback" means the SQL transaction rolls back, not a down-migration.
- **Python only.** SQLite only.
- **Index rebuilt each run.** Fine for small repos.

## Tools used

- **Relate features:** embedded Python client (`relate-db` 1.5.0), on-disk store, Cypher with parameters, `CREATE`, `MATCH`, `ORDER BY`, variable-length `CALLS*0..5`, `EXISTS { }`, node properties, edges with `confidence` property, and in `inspect_store.py` `UNWIND`, `labels()`, `type()`, `count()`, `DISTINCT`.
- **Third-party libraries:** `relate-db`, `sqlalchemy` (sample models and tests), `mcp` (MCP server, `mcp<2`), `pytest`. Otherwise Python standard library: `ast`, `sqlite3`, `argparse`, `tempfile`, `shutil`, `re`, `json`, `random`.
- **AI tools:** built with Claude (Anthropic) through Claude Code. Code, tests and this README were drafted with AI help and checked by running them.

## Tests

- `python -m pytest -q` (46): indexer counts and edges on `sample_repo`, routes (including `methods=[...]`), class-based tests, test-client links, f-string and ORM queries, SQL parsing, caller trees, cycles, ambiguous and missing targets; migration verdicts (blocked, fixed-and-passed, type-change warning and revert, drop, unused column); baseline guard (no baseline refused, map keeps or resets the baseline); schema copy (edited schema does not change the seed, missing copy refused); old-name warning in test strings (whole words only); the Warning sort-order change; rollback on type change; seed rows; CLI JSON and exit codes; MCP `tools/call` over stdio (both tools, success and error).
- `cd sample_repo && python -m pytest -q` (2): the sample app's own tests, including a real SQLAlchemy query.

## Sample repo

`sample_repo/` is a small shop: `api.py` (routes `POST /checkout`, `GET /invoices`), `billing.py` (`charge_order`, an f-string query), `invoices.py` (`list_invoices`, a SQLAlchemy call), `orders.py` (plain SQL), `db.py` (model), `router.py` (route decorators), `schema.sql`, `seed_edges.sql`, migrations, and tests. `POST /checkout` has no tests on purpose.

## Not endorsed

This project is not endorsed by Neo4j. Relate is Neo4j's open-source embedded graph database.

## License

MIT. See [LICENSE](LICENSE).
