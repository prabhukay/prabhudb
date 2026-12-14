import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from backup_restore_lab import EXPECTED_RECEIPTS, RestoreResult, run_lab, verify_restore


class RestoreLabTests(unittest.TestCase):
    def test_generated_snapshots_and_absent_artifact(self):
        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            results = run_lab(directory)
            self.assertEqual(results["current"], RestoreResult("VERIFIED", "ok", EXPECTED_RECEIPTS))
            self.assertEqual(results["stale"], RestoreResult("DATA MISMATCH", "ok", ((101, 1200),)))
            self.assertEqual(results["missing"], RestoreResult("MISSING ARTIFACT", "unavailable", ()))
            self.assertFalse((directory / "missing.sqlite").exists())

    def test_correct_row_count_and_ids_with_wrong_amount_fail(self):
        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            run_lab(directory)
            artifact = directory / "current.sqlite"
            with closing(sqlite3.connect(artifact)) as database:
                database.execute("UPDATE receipts SET amount_cents=999 WHERE receipt_id=102")
                database.commit()
            result = verify_restore(artifact)
            self.assertEqual(result, RestoreResult("DATA MISMATCH", "ok", ((101, 1200), (102, 999))))


if __name__ == "__main__":
    unittest.main()
