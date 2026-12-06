"""Map step (before an edit). Shared by the CLI and the MCP server."""

from . import indexer, query


def map_target(root, target, depth=5, reset_baseline=False, schema=None, edges=None):
    """Index the repo, save the baseline graph if none exists, and build the caller tree.

    Returns a dict: error (str or None), skipped (parse errors), lines, summary, touched,
    routes, counts, baseline ('saved' or 'kept').
    """
    counts = indexer.build(root)
    saved = indexer.save_baseline(root, reset=reset_baseline, schema=schema, edges=edges)
    out = {"error": None, "skipped": counts["skipped"], "lines": [], "summary": "",
           "touched": {}, "routes": [], "counts": counts,
           "baseline": "saved" if saved else "kept"}
    conn = indexer.open_store(root)
    try:
        matches = query.find_function(conn, target)
        if not matches:
            out["error"] = f"no function matches '{target}'"
            return out
        if len(matches) > 1:
            out["error"] = f"'{target}' is ambiguous, use file:function: " + ", ".join(matches)
            return out
        key = matches[0]
        tree = query.build_tree(conn, key, max_depth=depth)
        out["lines"], out["summary"] = query.render(tree)
        out["touched"] = query.touches(conn, query.tree_keys(tree))
        out["routes"] = query.routes_of(conn, key)
    finally:
        conn.close()
    return out


def map_text(root, target, depth=5, reset_baseline=False, schema=None, edges=None):
    """Plain-text version of map_target, for the MCP tool."""
    res = map_target(root, target, depth, reset_baseline, schema, edges)
    if res["error"]:
        return f"error: {res['error']}"
    parts = ["\n".join(res["lines"]), "", res["summary"], ""]
    if res["touched"]:
        parts.append("Touches:")
        parts += [f"  {k}  {'/'.join(v)}" for k, v in res["touched"].items()]
    else:
        parts.append("Touches: none (no DB access found)")
    parts.append("Routes: " + (", ".join(res["routes"]) if res["routes"] else "none reach this function"))
    parts.append(baseline_note(res["baseline"]))
    return "\n".join(parts)


def baseline_note(state):
    if state == "saved":
        return "Baseline saved: migrate will compare against this state."
    return ("Baseline kept (already saved earlier, so migrate still compares against the "
            "pre-edit state). Map with --reset-baseline (CLI) or reset_baseline=True (MCP) to overwrite.")
