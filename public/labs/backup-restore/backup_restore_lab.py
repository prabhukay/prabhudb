"""Run with python3 backup_restore_lab.py. All fixtures are synthetic."""

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory


# Application receipt manifest at the recovery point. This is independent of
# the recovery query: never derive expected values from the restored database.
EXPECTED_RECEIPTS = ((101, 1200), (102, 3750))


@dataclass(frozen=True)
class RestoreResult:
    outcome: str
    integrity: str
    receipts: tuple


def save_snapshot(source, artifact):
    with closing(sqlite3.connect(artifact)) as destination:
        source.backup(destination)


def verify_restore(artifact):
    if not artifact.exists():
        return RestoreResult("MISSING ARTIFACT", "unavailable", ())

    # Read-only mode also prevents SQLite from silently creating an empty
    # artifact. Each restore gets a fresh, private database in memory.
    uri = artifact.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as snapshot:
        with closing(sqlite3.connect(":memory:")) as restored:
            snapshot.backup(restored)
            checks = tuple(row[0] for row in restored.execute("PRAGMA integrity_check"))
            if checks != ("ok",):
                return RestoreResult("INTEGRITY FAILURE", ", ".join(checks), ())
            receipts = tuple(restored.execute(
                "SELECT receipt_id, amount_cents FROM receipts ORDER BY receipt_id"
            ))
    outcome = "VERIFIED" if receipts == EXPECTED_RECEIPTS else "DATA MISMATCH"
    return RestoreResult(outcome, "ok", receipts)


def run_lab(directory):
    current = directory / "current.sqlite"
    stale = directory / "stale.sqlite"
    missing = directory / "missing.sqlite"
    with closing(sqlite3.connect(directory / "source.sqlite")) as source:
        source.execute("CREATE TABLE receipts (receipt_id INTEGER PRIMARY KEY, amount_cents INTEGER)")
        source.execute("INSERT INTO receipts VALUES (101, 1200)")
        source.commit()
        save_snapshot(source, stale)
        source.execute("INSERT INTO receipts VALUES (102, 3750)")
        source.commit()
        save_snapshot(source, current)

    # The synthetic scheduler reported success for each case.
    return {label: verify_restore(path) for label, path in (
        ("current", current), ("stale", stale), ("missing", missing)
    )}


def main():
    with TemporaryDirectory() as temporary:
        results = run_lab(Path(temporary))
    print(f"Expected receipts (ID, cents): {EXPECTED_RECEIPTS}")
    for case, result in results.items():
        print(f"{case}: job=SUCCESS | integrity={result.integrity} | "
              f"receipts={result.receipts} | {result.outcome}")
    expected = {
        "current": RestoreResult("VERIFIED", "ok", EXPECTED_RECEIPTS),
        "stale": RestoreResult("DATA MISMATCH", "ok", ((101, 1200),)),
        "missing": RestoreResult("MISSING ARTIFACT", "unavailable", ()),
    }
    return 0 if results == expected else 1


if __name__ == "__main__":
    raise SystemExit(main())
