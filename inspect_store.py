"""Open the committed Relate store and print what is in it.

Run from the repo root:  python inspect_store.py [path/to/store.relate]

The default store is store/sample_repo.relate: the graph Blast Radius built from
sample_repo/ before any edit. The script counts nodes and edges by type, then runs the
key query: every route that can break if the column orders.total changes.
It only reads. It never writes to the store.
"""
import sys
from pathlib import Path

import relate

HERE = Path(__file__).resolve().parent
DEFAULT = HERE / "store" / "sample_repo.relate"

KEY_QUERY = """
MATCH (c:Column {name: 'total', table: 'orders'})<-[:READS|WRITES]-(q:Query)
      <-[:RUNS]-(f:Function)<-[:CALLS*0..5]-(:Function)<-[:HANDLES]-(r:Route)
RETURN DISTINCT r.path AS route, f.name AS function, q.sql AS sql,
       EXISTS { (f)<-[:TESTS]-(:Test) } AS tested
ORDER BY route, function
"""


def main():
    store = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT
    if not store.is_dir():
        sys.exit(f"no Relate store at {store}")
    conn = relate.connect(str(store))
    try:
        print(f"Relate store: {store}\n")
        print("Nodes:")
        for row in conn.execute(
            "MATCH (n) UNWIND labels(n) AS label "
            "RETURN label, count(*) AS n ORDER BY label"
        ):
            print(f"  {row['label']:<10} {row['n']}")
        print("Edges:")
        for row in conn.execute(
            "MATCH ()-[r]->() RETURN type(r) AS type, count(*) AS n ORDER BY type"
        ):
            print(f"  {row['type']:<10} {row['n']}")
        print("\nRoutes that break if orders.total changes:")
        for row in conn.execute(KEY_QUERY):
            flag = "tested" if row["tested"] else "UNTESTED"
            print(f"  {row['route']:<16} {row['function']:<16} [{flag}]  {row['sql']}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
