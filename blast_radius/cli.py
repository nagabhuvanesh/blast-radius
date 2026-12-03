"""blast_radius CLI: python -m blast_radius billing.py:charge --root sample_repo"""
import argparse
import sys

from . import indexer, migrate, query


def _migrate_cmd(argv):
    ap = argparse.ArgumentParser(
        prog="blast_radius migrate",
        description="Run a column RENAME/DROP against seeded SQLite; compare affected queries.",
    )
    ap.add_argument("migration", help="path to .sql file with one ALTER TABLE statement")
    ap.add_argument("--root", default=".", help="repo root to index (default: current dir)")
    ap.add_argument("--seed", required=True, help="SQL file that creates and seeds the DB")
    args = ap.parse_args(argv)
    try:
        return migrate.check(args.root, args.migration, args.seed)
    except (ValueError, FileNotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "migrate":
        return _migrate_cmd(argv[1:])
    ap = argparse.ArgumentParser(
        prog="blast_radius",
        description="Show callers, tests and coverage gaps for a function, from a Relate graph.",
    )
    ap.add_argument("target", help="file:function, e.g. billing.py:charge (or bare function name)")
    ap.add_argument("--root", default=".", help="repo root to index (default: current dir)")
    ap.add_argument("--depth", type=int, default=5, help="max caller depth (default: 5)")
    args = ap.parse_args(argv)

    counts = indexer.build(args.root)
    for msg in counts["skipped"]:
        print(f"skipped (parse error): {msg}", file=sys.stderr)

    conn = indexer.open_store(args.root)
    try:
        matches = query.find_function(conn, args.target)
        if not matches:
            print(f"error: no function matches '{args.target}'", file=sys.stderr)
            return 1
        if len(matches) > 1:
            print(f"error: '{args.target}' is ambiguous, use file:function:", file=sys.stderr)
            for m in matches:
                print(f"  {m}", file=sys.stderr)
            return 1
        tree = query.build_tree(conn, matches[0], max_depth=args.depth)
        lines, summary = query.render(tree)
        touched = query.touches(conn, query.tree_keys(tree))
    finally:
        conn.close()

    print("\n".join(lines))
    print()
    print(summary)
    print()
    if touched:
        print("Touches:")
        for key, verbs in touched.items():
            print(f"  {key}  {'/'.join(verbs)}")
    else:
        print("Touches: none (no DB access found)")
    print(f"SQL: {counts['queries']} queries, {counts['sql_dynamic']} dynamic (skipped), "
          f"{counts['sql_unparsed']} unparsed, {counts['sql_unresolved_cols']} unresolved columns")
    return 0


if __name__ == "__main__":
    sys.exit(main())
