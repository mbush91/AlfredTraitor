import contextlib
import hashlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from alfred.backup import backup_database
from alfred.recovery_check import verify_export, main
from alfred.store import Store


class RecoveryCheckTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "source.db"
        self.export = self.root / "export #?.db"

    def make_export(self):
        with Store(self.source) as store:
            store.record("fixture", "disabled", "", "HOLD", "fixture", "NO_ORDER")
            backup_database(self.source, self.export)

    def test_valid_export_is_read_only_and_not_execution_readiness(self):
        self.make_export()
        before = hashlib.sha256(self.export.read_bytes()).digest()
        files = set(self.root.iterdir())
        result = verify_export(self.export)
        self.assertTrue(result["export_integrity_verified"])
        self.assertTrue(result["core_schema_verified"])
        self.assertTrue(result["declared_foreign_keys_verified"])
        self.assertFalse(result["broker_reconciliation_verified"])
        self.assertFalse(result["execution_readiness_verified"])
        self.assertEqual(hashlib.sha256(self.export.read_bytes()).digest(), before)
        self.assertEqual(set(self.root.iterdir()), files)

    def test_missing_corrupt_and_unrelated_files_fail(self):
        with self.assertRaises(OSError):
            verify_export(self.export)
        self.assertFalse(self.export.exists())
        self.export.write_bytes(b"invalid sqlite")
        with self.assertRaises(sqlite3.Error):
            verify_export(self.export)
        self.export.unlink()
        with contextlib.closing(sqlite3.connect(self.export)) as db:
            db.execute("CREATE TABLE decisions (cycle_id TEXT)")
        with self.assertRaises(ValueError):
            verify_export(self.export)

    def test_wrong_core_columns_fail(self):
        self.make_export()
        with contextlib.closing(sqlite3.connect(self.export)) as db:
            db.execute("ALTER TABLE decisions RENAME COLUMN rationale TO incorrect")
        with self.assertRaises(ValueError):
            verify_export(self.export)

    def test_foreign_key_violation_fails(self):
        self.make_export()
        with contextlib.closing(sqlite3.connect(self.export)) as db:
            with db:
                db.execute("INSERT INTO monitor_outcomes VALUES ('missing', 'disabled_at_last_cycle', NULL)")
        with self.assertRaises(ValueError):
            verify_export(self.export)

    def test_sidecars_and_symlinks_fail_without_removing_them(self):
        self.make_export()
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(str(self.export) + suffix)
            sidecar.symlink_to(self.root / "missing")
            with self.assertRaises(ValueError):
                verify_export(self.export)
            self.assertTrue(sidecar.is_symlink())
            sidecar.unlink()
        alias = self.root / "alias.db"
        alias.symlink_to(self.export)
        with self.assertRaises(ValueError):
            verify_export(alias)

    def test_wal_format_without_sidecars_is_not_a_standalone_export(self):
        self.make_export()
        with contextlib.closing(sqlite3.connect(self.export)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
        for suffix in ("-wal", "-shm"):
            self.assertFalse(Path(str(self.export) + suffix).exists())
        with self.assertRaises(ValueError):
            verify_export(self.export)
        self.assertFalse(Path(str(self.export) + "-wal").exists())

    def test_cli_failure_sanitizes_path(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(main([str(self.export)]), 1)
        result = json.loads(output.getvalue())
        self.assertEqual(result["error"], "recovery_export_invalid")
        self.assertFalse(result["execution_readiness_verified"])
        self.assertNotIn(str(self.export), output.getvalue())

    def test_cli_success(self):
        self.make_export()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(main([str(self.export)]), 0)
        self.assertTrue(json.loads(output.getvalue())["export_integrity_verified"])
