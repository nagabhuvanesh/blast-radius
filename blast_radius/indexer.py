"""Index a Python repo into a Relate graph.

Nodes: File, Function, Test.
Edges: DEFINES (File->Function|Test), CALLS (Function->Function), TESTS (Test->Function).
Every CALLS and TESTS edge carries confidence='static' (parsed from source).

Resolution is name-based, so it is approximate:
  - bare call f(): same-file top-level def, else imported name, else unique top-level def repo-wide.
  - self.m() / cls.m(): method of the same class.
  - other x.m(): only if exactly one method named m exists repo-wide.
Unresolved calls are skipped, so the graph can miss edges. It never invents edges to ambiguous names.
"""

import ast
import shutil
from pathlib import Path

import relate

from . import sql as sqlmod

SKIP_DIRS = {".venv", "venv", ".git", "__pycache__", ".blast", "node_modules"}
STORE_DIR = ".blast"
STORE_NAME = "graph.relate"


def store_path(root):
    return Path(root) / STORE_DIR / STORE_NAME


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
    for node in ast.walk(fn):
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
    """Rebuild the graph for repo at root. Returns counts dict."""
    root = Path(root).resolve()
    store_dir = store_path(root).parent
    if store_dir.exists():
        shutil.rmtree(store_dir)
    store_dir.mkdir(parents=True)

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
            if _is_test_file(rel) and cls is None and fn.name.startswith("test_"):
                repo.tests[rel][qual] = fn
                continue
            repo.defs[rel][qual] = (cls, fn)
            k = repo.key(rel, qual)
            if cls is None:
                repo.top_by_name.setdefault(fn.name, []).append(k)
            else:
                repo.method_by_name.setdefault(fn.name, []).append(k)

    conn = relate.connect(str(store_path(root)))
    counts = {"files": 0, "functions": 0, "tests": 0, "calls": 0, "tests_edges": 0,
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

        _index_sql(conn, repo, trees, counts)
    finally:
        conn.close()
    return counts


def _index_sql(conn, repo, trees, counts):
    """Function-[:RUNS]->Query, Query-[:READS|WRITES]->Table|Column, Table-[:HAS]->Column."""
    queries = []  # (func_key, query_key, parsed, sql, rel, line)
    tables, columns = set(), {}
    for rel in trees:
        for qual, (cls, fn) in repo.defs[rel].items():
            fkey = repo.key(rel, qual)
            n = 0
            for node in ast.walk(fn):
                if not isinstance(node, ast.Call):
                    continue
                kind = sqlmod.sql_call_kind(node)
                if kind is None:
                    continue
                if kind == "dynamic":
                    counts["sql_dynamic"] += 1
                    continue
                text = sqlmod.sql_literal(node)
                parsed = sqlmod.parse(text)
                if parsed is None:
                    counts["sql_unparsed"] += 1
                    continue
                n += 1
                qkey = f"{rel}::{node.lineno}:{n}"
                queries.append((fkey, qkey, parsed, text, rel, node.lineno))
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


def open_store(root):
    return relate.connect(str(store_path(Path(root).resolve())))
