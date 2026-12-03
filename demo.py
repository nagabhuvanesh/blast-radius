"""One-command demo: caller trees and migration checks on sample_repo.

Run from the repo root:  python demo.py
Exit code 0 when the demo ran. Migration checks that are Blocked (exit 1) are expected output.
"""
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SAMPLE = HERE / "sample_repo"


def run(title, args):
    print(f"\n== {title} ==")
    p = subprocess.run(
        [sys.executable, "-m", "blast_radius", *args],
        cwd=HERE, capture_output=True, text=True, encoding="utf-8",
    )
    print(p.stdout, end="")
    if p.stderr:
        print(p.stderr, end="")
    print(f"(exit {p.returncode})")
    return p.returncode


def main():
    run("Before editing: what depends on orders.py:apply_discount?",
        ["orders.py:apply_discount", "--root", str(SAMPLE)])
    run("Before editing: what depends on billing.py:charge?",
        ["billing.py:charge", "--root", str(SAMPLE)])
    run("Migration: rename orders.total (expected: Blocked)",
        ["migrate", str(SAMPLE / "migrations" / "0002_rename_total.sql"),
         "--root", str(SAMPLE), "--seed", str(SAMPLE / "seed.sql")])
    run("Migration: rename orders.status (no tracked readers: Passed)",
        ["migrate", str(SAMPLE / "migrations" / "0003_rename_status.sql"),
         "--root", str(SAMPLE), "--seed", str(SAMPLE / "seed.sql")])
    return 0


if __name__ == "__main__":
    sys.exit(main())
