"""Graph queries for blast radius: caller tree, test coverage, rendering."""


def find_function(conn, target):
    """Resolve 'file.py:qualname' or bare 'qualname' to a list of Function keys."""
    if ":" in target:
        file, qual = target.rsplit(":", 1)
        key = f"{file}::{qual}"
        rows = list(conn.execute(
            "MATCH (f:Function {key: $k}) RETURN f.key AS key", {"k": key}))
        return [r["key"] for r in rows]
    rows = list(conn.execute(
        "MATCH (f:Function {qualname: $q}) RETURN f.key AS key ORDER BY key", {"q": target}))
    return [r["key"] for r in rows]


def node_info(conn, key):
    rows = list(conn.execute(
        "MATCH (f:Function {key: $k}) RETURN f.name AS name, f.qualname AS qual, "
        "f.file AS file, f.line AS line", {"k": key}))
    return rows[0] if rows else None


def routes_of(conn, key):
    """Route keys (e.g. 'POST /checkout') whose handler reaches the function key through CALLS."""
    rows = conn.execute(
        "MATCH (r:Route)-[:HANDLES]->(h:Function)-[:CALLS*0..5]->(f:Function {key: $k}) "
        "RETURN r.key AS key", {"k": key})
    return sorted({r["key"] for r in rows})


def callers(conn, key):
    rows = conn.execute(
        "MATCH (c:Function)-[:CALLS]->(f:Function {key: $k}) RETURN c.key AS key ORDER BY key",
        {"k": key})
    return [r["key"] for r in rows]


def tests_of(conn, key):
    rows = conn.execute(
        "MATCH (t:Test)-[:TESTS]->(f:Function {key: $k}) RETURN t.name AS name ORDER BY name",
        {"k": key})
    return [r["name"] for r in rows]


def build_tree(conn, key, max_depth=5):
    """Caller tree rooted at key. Nodes seen earlier are marked repeat, not expanded again."""
    seen = set()

    def walk(k, depth):
        info = node_info(conn, k)
        node = {"key": k, "info": info, "tests": tests_of(conn, k),
                "children": [], "repeat": k in seen}
        if node["repeat"] or depth >= max_depth:
            return node
        seen.add(k)
        for c in callers(conn, k):
            node["children"].append(walk(c, depth + 1))
        return node

    return walk(key, 0)


def tree_keys(node):
    """All Function keys in a tree, including repeat nodes."""
    keys = [node["key"]]
    for child in node["children"]:
        keys += tree_keys(child)
    return keys


def touches(conn, keys):
    """Map Table/Column key -> sorted verbs (READS/WRITES) reached from the given Functions."""
    out = {}
    for verb in ("READS", "WRITES"):
        for k in sorted(set(keys)):
            rows = conn.execute(
                f"MATCH (f:Function {{key: $k}})-[:RUNS]->(q:Query)-[:{verb}]->(t) "
                "RETURN t.key AS key", {"k": k})
            for r in rows:
                out.setdefault(r["key"], set()).add(verb)
    return {key: sorted(verbs) for key, verbs in sorted(out.items())}


def _label(node):
    info = node["info"]
    if node["tests"]:
        tag = "tested by " + ", ".join(node["tests"])
    else:
        tag = "UNTESTED"
    text = f"{info['qual']}  {info['file']}:{info['line']}  [{tag}]"
    if node["repeat"]:
        text += "  (see above)"
    return text


def render(root):
    """Return (lines, summary) for a tree from build_tree."""
    lines = [_label(root)]
    dependents = []

    def walk(node, prefix):
        for i, child in enumerate(node["children"]):
            last = i == len(node["children"]) - 1
            lines.append(prefix + ("\\- " if last else "+- ") + _label(child))
            if not child["repeat"]:
                dependents.append(child)
            walk(child, prefix + ("   " if last else "|  "))

    walk(root, "")
    unverified = sum(1 for d in dependents if not d["tests"])
    summary = (f"Unverified: {unverified} of {len(dependents)} dependents have no tests."
               if dependents else "No callers found.")
    if not root["tests"]:
        summary = "Target itself has no direct tests. " + summary
    return lines, summary
