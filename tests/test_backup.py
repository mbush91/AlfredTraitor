import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from alfred.backup import backup_database
from alfred.store import Store


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.source = Path(self.tmp.name) / "source #?.db"
        self.destination = Path(self.tmp.name) / "backup.db"

    def test_copies_committed_wal_and_all_tables(self):
        with Store(self.source) as store:
            store.record("cycle-1", "test", "", "HOLD", "test", "NO_ORDER")
            with store.connection:
                store.connection.execute("CREATE TABLE extra (value TEXT)")
                store.connection.execute("INSERT INTO extra VALUES ('journal')")
            self.assertTrue(Path(str(self.source) + "-wal").exists())
            backup_database(self.source, self.destination)
            store.record("cycle-2", "test", "", "HOLD", "later", "NO_ORDER")
        with sqlite3.connect(self.destination) as restored:
            self.assertEqual(restored.execute("SELECT cycle_id FROM decisions").fetchall(),
                             [("cycle-1",)])
            self.assertEqual(restored.execute("SELECT value FROM extra").fetchall(),
                             [("journal",)])
            self.assertEqual(restored.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
        self.assertEqual(self.destination.stat().st_mode & 0o777, 0o600)

    def test_existing_destination_is_not_overwritten(self):
        with Store(self.source):
            self.destination.write_bytes(b"preserve")
            with self.assertRaises(FileExistsError):
                backup_database(self.source, self.destination)
        self.assertEqual(self.destination.read_bytes(), b"preserve")

    def test_source_cannot_be_destination(self):
        with Store(self.source) as store:
            with self.assertRaises(FileExistsError):
                backup_database(self.source, self.source)
            self.assertEqual(store.history(), [])

    def test_missing_source_does_not_create_files(self):
        with self.assertRaises(FileNotFoundError):
            backup_database(self.source, self.destination)
        self.assertEqual(list(Path(self.tmp.name).iterdir()), [])

    def test_invalid_database_does_not_publish_partial_backup(self):
        self.source.write_bytes(b"not sqlite")
        with self.assertRaises(sqlite3.DatabaseError):
            backup_database(self.source, self.destination)
        self.assertEqual(list(Path(self.tmp.name).iterdir()), [self.source])

    def test_dangling_symlink_destination_is_not_followed(self):
        with Store(self.source):
            target = Path(self.tmp.name) / "target.db"
            self.destination.symlink_to(target)
            with self.assertRaises(FileExistsError):
                backup_database(self.source, self.destination)
            self.assertTrue(self.destination.is_symlink())
            self.assertFalse(target.exists())

    def test_unrelated_sqlite_database_is_rejected(self):
        with sqlite3.connect(self.source) as conn:
            conn.execute("CREATE TABLE unrelated (value TEXT)")
        with self.assertRaises(ValueError):
            backup_database(self.source, self.destination)
        self.assertFalse(self.destination.exists())
