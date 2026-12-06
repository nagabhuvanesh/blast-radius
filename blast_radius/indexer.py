"""Index a Python repo into a Relate graph.

Nodes: File, Function, Test, Route, Table, Column, Query.
Edges: DEFINES (File->Function|Test), CALLS (Function->Function), TESTS (Test->Function),
       HANDLES (Route->Function), RUNS (Function->Query), READS|WRITES (Query->Table|Column),
       HAS (Table->Column).
CALLS and TESTS edges carry confidence='static' (parsed from source).

Routes: decorators like @app.post("/checkout") or @post("/checkout") on a function.
Queries: SQL string literals and f-strings passed to execute/executemany, plus SQLAlchemy-style
  session.query(Model.col).order_by(Model.col) calls (turned into the SQL they produce).
Query keys are stable: '<file>::<qualname>#<n>', where n counts SQL calls inside that function.

Resolution is name-based, so it is approximate:
  - bare call f(): same-file top-level def, else imported name, else unique top-level def repo-wide.
  - self.m() / cls.m(): method of the same class.
  - other x.m(): only if exactly one method named m exists repo-wide.
Unresolved calls are skipped, so the graph can miss edges. It never invents edges to ambiguous names.
Only function bodies are scanned for calls and SQL, not decorators.
"""

import ast
import shutil
from pathlib import Path

import relate

from . import sql as sqlmod

SKIP_DIRS = {".venv", "venv", ".git", "__pycache__", ".blast", "node_modules"}
STORE_DIR = ".blast"
STORE_NAME = "graph.relate"
BASELINE_NAME = "baseline.relate"
SCHEMA_FILE = "schema.sql"
EDGES_FILE = "seed_edges.sql"
BASELINE_SCHEMA = "baseline_schema.sql"
BASELINE_EDGES = "baseline_edges.sql"
ROUTE_METHODS = {"get", "post", "put", "delete", "patch"}


def store_path(root):
    return Path(root) / STORE_DIR / STORE_NAME


def baseline_path(root):
    """Graph saved by the map step (blast_radius) before an edit. Used as the 'before' state."""
    return Path(root) / STORE_DIR / BASELINE_NAME


def _remove(path):
    if path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink()


def _py_files(root):
    for p in sorted(root.rglob("*.py")):
        rel = p.relative_to(root)
        if any(part in SKIP_DIRS for part in rel.parts):
            continue
        yield p, rel.as_posix()


def _module_name(rel):
    parts = rel[:-3].split("/")
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _is_test_file(rel):
    name = rel.rsplit("/", 1)[-1]
    return name.startswith("test_") or name.endswith("_test.py")


def _body_nodes(fn):
    """Nodes inside the function body. Decorators are skipped."""
    for stmt in fn.body:
        yield from ast.walk(stmt)


def _defs(tree):
    """Yield (qualname, class_name or None, node) for top-level defs and class methods."""
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node.name, None, node
        elif isinstance(node, ast.ClassDef):
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    yield f"{node.name}.{sub.name}", node.name, sub


def _imports(tree):
    """Map local name -> (module, original name) for top-level absolute 'from x import y'."""
    out = {}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            for alias in node.names:
                out[alias.asname or alias.name] = (node.module, alias.name)
    return out


def _call_refs(fn):
    """Call sites inside fn as (kind, name). kind: 'name' | 'self' | 'attr'."""
    refs = set()
    for node in _body_nodes(fn):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        if isinstance(f, ast.Name):
            refs.add(("name", f.id))
        elif isinstance(f, ast.Attribute):
            if isinstance(f.value, ast.Name) and f.value.id in ("self", "cls"):
                refs.add(("self", f.attr))
            else:
                refs.add(("attr", f.attr))
    return refs


def _routes(fn):
    """'METHOD /path' for each route decorator on fn, e.g. 'POST /checkout'.
    Supports @get('/x') / @app.post('/x') and Flask's @app.route('/x', methods=[...])
    (GET when methods is not given)."""
    out = []
    for d in fn.decorator_list:
        if not isinstance(d, ast.Call) or not d.args:
            continue
        f = d.func
        if isinstance(f, ast.Attribute):
            name = f.attr
        elif isinstance(f, ast.Name):
            name = f.id
        else:
            continue
        arg = d.args[0]
        if not (isinstance(arg, ast.Constant) and isinstance(arg.value, str)
                and arg.value.startswith("/")):
            continue
        if name in ROUTE_METHODS:
            out.append(f"{name.upper()} {arg.value}")
        elif name == "route":
            for m in _methods_kw(d) or ["GET"]:
                out.append(f"{m.upper()} {arg.value}")
    return out


def _methods_kw(call):
    """Literal strings in methods=[...] of a call, or []."""
    for kw in call.keywords:
        if kw.arg == "methods" and isinstance(kw.value, (ast.List, ast.Tuple)):
            return [e.value for e in kw.value.elts
                    if isinstance(e, ast.Constant) and isinstance(e.value, str)]
    return []


def _models(trees):
    """Class name -> table name, for classes with a '__tablename__ = "..."' assignment."""
    out = {}
    for tree in trees.values():
        for node in tree.body:
            if not isinstance(node, ast.ClassDef):
                continue
            for stmt in node.body:
                if (isinstance(stmt, ast.Assign)
                        and any(isinstance(t, ast.Name) and t.id == "__tablename__" for t in stmt.targets)
                        and isinstance(stmt.value, ast.Constant)):
                    out[node.name] = stmt.value.value
    return out


def _orm_sql(fn, models):
    """SQL for SQLAlchemy-style 'Model.col' use: query(...) picks columns, order_by(...) sorts.
    Returns None when the function has no such call."""
    sel, order, table = [], [], None
    for node in _body_nodes(fn):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("query", "order_by")):
            continue
        for arg in node.args:
            if (isinstance(arg, ast.Attribute) and isinstance(arg.value, ast.Name)
                    and arg.value.id in models):
                table = models[arg.value.id]
                full = f"{table}.{arg.attr}"
                bucket = sel if node.func.attr == "query" else order
                if full not in bucket:
                    bucket.append(full)
    if not sel:
        return None
    text = f"SELECT {', '.join(sel)} FROM {table}"
    if order:
        text += f" ORDER BY {', '.join(order)}"
    return text


class _Repo:
    """Repo-wide symbol tables built in pass 1, used to resolve calls in pass 2."""

    def __init__(self):
        self.defs = {}          # rel -> {qualname: (cls, node)} for callable functions
        self.tests = {}         # rel -> {name: node} for test functions
        self.imports = {}       # rel -> {local: (module, orig)}
        self.module_file = {}   # dotted module -> rel
        self.top_by_name = {}   # simple name -> [key] top-level functions only
        self.method_by_name = {}  # simple name -> [key] class methods only

    @staticmethod
    def key(rel, qual):
        return f"{rel}::{qual}"

    def resolve(self, ref, rel, cls):
        kind, name = ref
        local = self.defs[rel]
        if kind == "self":
            if cls and f"{cls}.{name}" in local:
                return self.key(rel, f"{cls}.{name}")
            return None
        if kind == "name":
            if name in local and local[name][0] is None:
                return self.key(rel, name)
            imp = self.imports[rel].get(name)
            if imp:
                mod, orig = imp
                target_rel = self.module_file.get(mod)
                if target_rel and orig in self.defs.get(target_rel, {}) \
                        and self.defs[target_rel][orig][0] is None:
                    return self.key(target_rel, orig)
            cands = self.top_by_name.get(name, [])
            return cands[0] if len(cands) == 1 else None
        cands = self.method_by_name.get(name, []) + self.top_by_name.get(name, [])
        return cands[0] if len(cands) == 1 else None


def build(root):
    """Rebuild the current graph for repo at root. Returns counts dict.
    The baseline graph (baseline_path) is not touched."""
    root = Path(root).resolve()
    store = store_path(root)
    _remove(store)
    store.parent.mkdir(parents=True, exist_ok=True)

    trees = {}
    skipped = []
    for p, rel in _py_files(root):
        try:
            trees[rel] = ast.parse(p.read_text(encoding="utf-8"), filename=rel)
        except (SyntaxError, UnicodeDecodeError) as exc:
            skipped.append(f"{rel}: {exc.__class__.__name__}")

    repo = _Repo()
    for rel, tree in trees.items():
        repo.module_file[_module_name(rel)] = rel
        repo.imports[rel] = _imports(tree)
        repo.defs[rel] = {}
        repo.tests[rel] = {}
        for qual, cls, fn in _defs(tree):
            # pytest tests: top-level test_* functions, and test_* methods of Test* classes
            if _is_test_file(rel) and fn.name.startswith("test_") and (cls is None or cls.startswith("Test")):
                repo.tests[rel][qual] = fn
                continue
            repo.defs[rel][qual] = (cls, fn)
            k = repo.key(rel, qual)
            if cls is None:
                repo.top_by_name.setdefault(fn.name, []).append(k)
            else:
                repo.method_by_name.setdefault(fn.name, []).append(k)

    models = _models(trees)
    conn = relate.connect(str(store))
    counts = {"files": 0, "functions": 0, "tests": 0, "routes": 0, "calls": 0, "tests_edges": 0,
              "route_tests": 0,
              "queries": 0, "tables": 0, "columns": 0, "sql_dynamic": 0, "sql_unparsed": 0,
              "sql_unresolved_cols": 0, "skipped": skipped}
    try:
        for rel in trees:
            conn.execute("CREATE (:File {key: $k, path: $k})", {"k": rel})
            counts["files"] += 1

        for rel in trees:
            for qual, (cls, fn) in repo.defs[rel].items():
                k = repo.key(rel, qual)
                conn.execute(
                    "CREATE (:Function {key: $k, name: $n, qualname: $q, file: $f, line: $l})",
                    {"k": k, "n": fn.name, "q": qual, "f": rel, "l": fn.lineno},
                )
                conn.execute(
                    "MATCH (f:File {key: $f}), (fn:Function {key: $k}) CREATE (f)-[:DEFINES]->(fn)",
                    {"f": rel, "k": k},
                )
                counts["functions"] += 1
            for name, fn in repo.tests[rel].items():
                k = repo.key(rel, name)
                conn.execute(
                    "CREATE (:Test {key: $k, name: $n, file: $f, line: $l})",
                    {"k": k, "n": name, "f": rel, "l": fn.lineno},
                )
                conn.execute(
                    "MATCH (f:File {key: $f}), (t:Test {key: $k}) CREATE (f)-[:DEFINES]->(t)",
                    {"f": rel, "k": k},
                )
                counts["tests"] += 1

        _index_routes(conn, repo, counts)
        _index_route_tests(conn, repo, counts)

        for rel in trees:
            for qual, (cls, fn) in repo.defs[rel].items():
                caller = repo.key(rel, qual)
                targets = {repo.resolve(r, rel, cls) for r in _call_refs(fn)} - {None}
                for t in sorted(targets):
                    if t == caller:
                        continue
                    conn.execute(
                        "MATCH (a:Function {key: $a}), (b:Function {key: $b}) "
                        "CREATE (a)-[:CALLS {confidence: 'static'}]->(b)",
                        {"a": caller, "b": t},
                    )
                    counts["calls"] += 1
            for name, fn in repo.tests[rel].items():
                caller = repo.key(rel, name)
                targets = {repo.resolve(r, rel, None) for r in _call_refs(fn)} - {None}
                for t in sorted(targets):
                    conn.execute(
                        "MATCH (a:Test {key: $a}), (b:Function {key: $b}) "
                        "CREATE (a)-[:TESTS {confidence: 'static'}]->(b)",
                        {"a": caller, "b": t},
                    )
                    counts["tests_edges"] += 1

        _index_sql(conn, repo, trees, models, counts)
    finally:
        conn.close()
    return counts


def _index_route_tests(conn, repo, counts):
    """Test-[:TESTS]->handler for tests that call a route through a test client, e.g.
    client.get('/') or client.post('/login'). Matches method and path exactly."""
    handlers = {}  # 'METHOD /path' -> [function keys]
    for rel in repo.defs:
        for qual, (cls, fn) in repo.defs[rel].items():
            for rkey in _routes(fn):
                handlers.setdefault(rkey, []).append(repo.key(rel, qual))
    for rel in repo.tests:
        for name, fn in repo.tests[rel].items():
            tkey = repo.key(rel, name)
            linked = set()
            for node in _body_nodes(fn):
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr in ROUTE_METHODS and node.args):
                    continue
                arg = node.args[0]
                if not (isinstance(arg, ast.Constant) and isinstance(arg.value, str)):
                    continue
                for handler in handlers.get(f"{node.func.attr.upper()} {arg.value}", []):
                    if handler in linked:
                        continue
                    linked.add(handler)
                    conn.execute(
                        "MATCH (a:Test {key: $a}), (b:Function {key: $b}) "
                        "CREATE (a)-[:TESTS {confidence: 'static'}]->(b)",
                        {"a": tkey, "b": handler},
                    )
                    counts["route_tests"] += 1


def _index_routes(conn, repo, counts):
    """Route-[:HANDLES]->Function for every function with a route decorator."""
    made = set()
    for rel in repo.defs:
        for qual, (cls, fn) in repo.defs[rel].items():
            for rkey in _routes(fn):
                if rkey not in made:
                    conn.execute("CREATE (:Route {key: $k, path: $k})", {"k": rkey})
                    made.add(rkey)
                    counts["routes"] += 1
                conn.execute(
                    "MATCH (r:Route {key: $r}), (f:Function {key: $f}) CREATE (r)-[:HANDLES]->(f)",
                    {"r": rkey, "f": repo.key(rel, qual)},
                )


def _index_sql(conn, repo, trees, models, counts):
    """Function-[:RUNS]->Query, Query-[:READS|WRITES]->Table|Column, Table-[:HAS]->Column."""
    queries = []  # (func_key, query_key, parsed, sql, rel, line)
    tables, columns = set(), {}
    for rel in trees:
        for qual, (cls, fn) in repo.defs[rel].items():
            fkey = repo.key(rel, qual)
            found = []  # (sql text, line)
            for node in _body_nodes(fn):
                if not isinstance(node, ast.Call):
                    continue
                kind = sqlmod.sql_call_kind(node)
                if kind is None:
                    continue
                if kind == "dynamic":
                    counts["sql_dynamic"] += 1
                    continue
                found.append((sqlmod.sql_literal(node), node.lineno))
            orm = _orm_sql(fn, models)
            if orm:
                found.append((orm, fn.lineno))

            for n, (text, line) in enumerate(found, 1):
                parsed = sqlmod.parse(text)
                if parsed is None or not (parsed["tables_read"] or parsed["tables_write"]):
                    counts["sql_unparsed"] += 1
                    continue
                qkey = f"{fkey}#{n}"
                queries.append((fkey, qkey, parsed, text, rel, line))
                tables |= parsed["tables_read"] | parsed["tables_write"]
                for q, c in parsed["cols_read"] + parsed["cols_write"]:
                    full = sqlmod.resolve_col(parsed, q, c)
                    if full is None:
                        counts["sql_unresolved_cols"] += 1
                        continue
                    columns[full] = full.split(".", 1)

    for t in sorted(tables):
        conn.execute("CREATE (:Table {key: $k, name: $k})", {"k": t})
    counts["tables"] = len(tables)
    for full, (t, c) in sorted(columns.items()):
        conn.execute("CREATE (:Column {key: $k, table: $t, name: $c})",
                     {"k": full, "t": t, "c": c})
        conn.execute("MATCH (t:Table {key: $t}), (c:Column {key: $k}) CREATE (t)-[:HAS]->(c)",
                     {"t": t, "k": full})
    counts["columns"] = len(columns)

    for fkey, qkey, parsed, text, rel, line in queries:
        conn.execute(
            "CREATE (:Query {key: $k, sql: $s, op: $o, file: $f, line: $l})",
            {"k": qkey, "s": text, "o": parsed["op"], "f": rel, "l": line})
        conn.execute("MATCH (f:Function {key: $f}), (q:Query {key: $q}) CREATE (f)-[:RUNS]->(q)",
                     {"f": fkey, "q": qkey})
        counts["queries"] += 1
        for t in sorted(parsed["tables_read"]):
            conn.execute("MATCH (q:Query {key: $q}), (t:Table {key: $t}) CREATE (q)-[:READS]->(t)",
                         {"q": qkey, "t": t})
        for t in sorted(parsed["tables_write"]):
            conn.execute("MATCH (q:Query {key: $q}), (t:Table {key: $t}) CREATE (q)-[:WRITES]->(t)",
                         {"q": qkey, "t": t})
        seen = set()
        for verb, cols in (("READS", parsed["cols_read"]), ("WRITES", parsed["cols_write"])):
            for q, c in cols:
                full = sqlmod.resolve_col(parsed, q, c)
                if full is None or (verb, full) in seen:
                    continue
                seen.add((verb, full))
                conn.execute(
                    f"MATCH (q:Query {{key: $q}}), (c:Column {{key: $c}}) CREATE (q)-[:{verb}]->(c)",
                    {"q": qkey, "c": full})


def save_baseline(root, reset=False, schema=None, edges=None):
    """Copy the current graph to the baseline. Call right after build(), before any edit.
    An existing baseline is kept unless reset=True, so re-mapping after an edit cannot
    overwrite the 'before' state. Returns True if a baseline was written."""
    root = Path(root).resolve()
    dst = baseline_path(root)
    if dst.exists() and not reset:
        return False
    _remove(dst)
    shutil.copytree(store_path(root), dst)
    # The pre-edit schema and seed rows are part of the 'before' state too. Copy them now,
    # so an agent that edits schema.sql later does not change the baseline seed.
    for given, default, copy_name in ((schema, SCHEMA_FILE, BASELINE_SCHEMA),
                                      (edges, EDGES_FILE, BASELINE_EDGES)):
        src = Path(given) if given else Path(root) / default
        if src.exists():
            shutil.copy(src, Path(root) / STORE_DIR / copy_name)
    return True


def baseline_schema(root):
    return Path(root) / STORE_DIR / BASELINE_SCHEMA


def baseline_edges(root):
    return Path(root) / STORE_DIR / BASELINE_EDGES


def open_store(root):
    return relate.connect(str(store_path(Path(root).resolve())))


def open_baseline(root):
    return relate.connect(str(baseline_path(Path(root).resolve())))
