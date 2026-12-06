"""blast_radius CLI.

Map (before an edit):   python -m blast_radius billing.py:charge_order --root sample_repo
Verify (after an edit): python -m blast_radius migrate migrations/0002_rename_total.sql --root sample_repo
Add --json to verify for machine-readable output.
"""
import argparse
import json
import sys

from . import api, migrate


def _migrate_cmd(argv):
    ap = argparse.ArgumentParser(
        prog="blast_radius migrate",
        description="Shadow-run a migration (rename, drop, type change) and compare affected queries.",
    )
    ap.add_argument("migration", help="path to .sql file with ';'-separated ALTER TABLE statements")
    ap.add_argument("--root", default=".", help="repo root (default: current dir)")
    ap.add_argument("--schema", default=None, help="schema SQL (default: the copy saved by the map step)")
    ap.add_argument("--edges", default=None, help="edge-row seed SQL (default: the copy saved by the map step)")
    ap.add_argument("--json", action="store_true", help="print the result as JSON")
    args = ap.parse_args(argv)
    try:
        if args.json:
            res = migrate.verify(args.root, args.migration, args.schema, args.edges)
            print(json.dumps(res, indent=2, default=str))
            return res["exit_code"]
        return migrate.check(args.root, args.migration, args.schema, args.edges)
    except (ValueError, FileNotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # verdict lines use emoji
    if argv and argv[0] == "migrate":
        return _migrate_cmd(argv[1:])
    ap = argparse.ArgumentParser(
        prog="blast_radius",
        description="Show callers, routes, tests and DB access for a function, from a Relate graph.",
    )
    ap.add_argument("target", help="file:function, e.g. billing.py:charge_order (or bare function name)")
    ap.add_argument("--root", default=".", help="repo root to index (default: current dir)")
    ap.add_argument("--depth", type=int, default=5, help="max caller depth (default: 5)")
    ap.add_argument("--reset-baseline", action="store_true",
                    help="overwrite the saved pre-edit baseline with the current code")
    ap.add_argument("--schema", default=None,
                    help="schema SQL to save with the baseline (default: <root>/schema.sql)")
    ap.add_argument("--edges", default=None,
                    help="edge-row seed SQL to save with the baseline (default: <root>/seed_edges.sql)")
    args = ap.parse_args(argv)

    res = api.map_target(args.root, args.target, depth=args.depth,
                         reset_baseline=args.reset_baseline,
                         schema=args.schema, edges=args.edges)
    for msg in res["skipped"]:
        print(f"skipped (parse error): {msg}", file=sys.stderr)
    if res["error"]:
        print(f"error: {res['error']}", file=sys.stderr)
        return 1

    print("\n".join(res["lines"]))
    print()
    print(res["summary"])
    print()
    if res["touched"]:
        print("Touches:")
        for key, verbs in res["touched"].items():
            print(f"  {key}  {'/'.join(verbs)}")
    else:
        print("Touches: none (no DB access found)")
    print("Routes: " + (", ".join(res["routes"]) if res["routes"] else "none reach this function"))
    c = res["counts"]
    print(f"SQL: {c['queries']} queries, {c['sql_dynamic']} dynamic (skipped), "
          f"{c['sql_unparsed']} unparsed, {c['sql_unresolved_cols']} unresolved columns")
    print(api.baseline_note(res["baseline"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
