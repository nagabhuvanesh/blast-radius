"""One-command demo of the Blast Radius loop, on a scratch copy of sample_repo.

Run from the repo root:  python demo.py
Steps: grep baseline -> map (before edit) -> rename check (Blocked) -> scripted agent fix
       -> check (Passed) -> type-change twist (Warning) -> revert the type -> check (Passed).
The agent's edits are scripted below, so the demo runs without a live AI client.
Blocked (1) and Warning (2) exit codes are expected output in this demo.
"""
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SAMPLE = HERE / "sample_repo"

# What the agent changes to follow the total -> amount rename.
FIX = {
    "billing.py": [("SELECT total FROM", "SELECT amount FROM")],
    "orders.py": [("SELECT id, total FROM", "SELECT id, amount FROM"),
                  ("SET total = total *", "SET amount = amount *")],
    "invoices.py": [("Order.total", "Order.amount")],
    "db.py": [("total = Column(Float)", "amount = Column(Float)")],
    "tests/test_invoices.py": [("total=", "amount=")],
}

RENAME = "ALTER TABLE orders RENAME COLUMN total TO amount;\n"
RENAME_AND_RETYPE = RENAME + "ALTER TABLE orders ALTER COLUMN amount TYPE TEXT;\n"


def blast(work, args, title):
    print(f"\n== {title} ==")
    p = subprocess.run(
        [sys.executable, "-m", "blast_radius", *args, "--root", str(work)],
        cwd=HERE, capture_output=True, text=True, encoding="utf-8",
    )
    print(p.stdout, end="")
    if p.stderr:
        print(p.stderr, end="")
    print(f"(exit {p.returncode})")
    return p.returncode


def apply_fix(work):
    for rel, pairs in FIX.items():
        p = work / rel
        text = p.read_text(encoding="utf-8")
        for old, new in pairs:
            text = text.replace(old, new)
        p.write_text(text, encoding="utf-8")


def grep_baseline():
    hits = []
    for p in sorted(SAMPLE.rglob("*")):
        if p.is_file() and p.suffix in (".py", ".sql") and "__pycache__" not in p.parts:
            hits += [line.strip() for line in p.read_text(encoding="utf-8").splitlines()
                     if "total" in line]
    print("== Step 1: grep total ==")
    print(f"grep total: {len(hits)} lines, none say which route they reach.")


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # verdict lines use emoji
    grep_baseline()

    work = Path(tempfile.mkdtemp(prefix="blast_demo_")) / "shop"
    shutil.copytree(SAMPLE, work, ignore=shutil.ignore_patterns("__pycache__", ".blast"))
    print(f"\nScratch copy: {work}")

    blast(work, ["billing.py:charge_order"], "Step 2: map before editing (agent calls blast_radius)")

    mig = work / "migrations" / "rename_total.sql"
    mig.write_text(RENAME, encoding="utf-8")
    code_blocked = blast(work, ["migrate", str(mig)], "Step 3: agent writes the rename, shadow-run")

    apply_fix(work)
    code_fixed = blast(work, ["migrate", str(mig)], "Step 4: agent fixes the queries, rerun")

    twist = work / "migrations" / "rename_and_retype.sql"
    twist.write_text(RENAME_AND_RETYPE, encoding="utf-8")
    code_warn = blast(work, ["migrate", str(twist)], "Step 5: agent also changes total to TEXT")

    code_reverted = blast(work, ["migrate", str(mig)], "Step 6: agent reverts the type, rerun")

    ok = (code_blocked, code_fixed, code_warn, code_reverted) == (1, 0, 2, 0)
    print("\nDemo " + ("OK: Blocked -> Passed -> Warning -> Passed" if ok else "UNEXPECTED exit codes"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
