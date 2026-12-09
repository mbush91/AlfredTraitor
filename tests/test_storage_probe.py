import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from alfred.scheduler_lock import SchedulerLock
from alfred.storage_probe import probe_storage
from alfred.store import Store


class StorageProbeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.path = self.directory / "private-journal.db"

    def test_empty_volume_verified_without_creating_target(self):
        result = probe_storage(self.path)
        self.assertTrue(result["scratch_storage_verified"])
        self.assertFalse(result["target_database_exists"])
        self.assertFalse(result["execution_readiness_verified"])
        self.assertEqual(list(self.directory.iterdir()), [])
        self.assertNotIn("private-", json.dumps(result))

    def test_existing_journal_and_held_scheduler_lock_unchanged(self):
        with SchedulerLock(self.path), Store(self.path) as store:
            store.record("cycle", "disabled", "", "HOLD", "test", "NO_ORDER")
            before = set(self.directory.iterdir())
            result = probe_storage(self.path)
            self.assertTrue(result["target_database_exists"])
            self.assertTrue(result["scratch_storage_verified"])
            self.assertEqual(set(self.directory.iterdir()), before)
            self.assertEqual(len(store.history()), 1)

    def test_missing_parent_not_created(self):
        missing = self.directory / "missing" / "journal.db"
        with self.assertRaises(OSError):
            probe_storage(missing)
        self.assertFalse(missing.parent.exists())

    def test_unsafe_target_rejected_without_changes(self):
        target = self.directory / "other"
        target.write_text("preserve")
        self.path.symlink_to(target)
        with self.assertRaises(OSError):
            probe_storage(self.path)
        self.assertEqual(target.read_text(), "preserve")
        self.path.unlink()
        os.link(target, self.path)
        with self.assertRaises(OSError):
            probe_storage(self.path)
        self.path.unlink()
        self.path.mkdir()
        with self.assertRaises(OSError):
            probe_storage(self.path)

    def test_scratch_failure_cleans_artifacts(self):
        with patch("alfred.storage_probe.sqlite3.connect",
                   side_effect=sqlite3.OperationalError("private-error")):
            with self.assertRaises(sqlite3.Error):
                probe_storage(self.path)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_cli_invalid_path_is_redacted(self):
        env = dict(os.environ, DATABASE_PATH=str(self.directory / "private-missing" / "state.db"),
                   TRADING_MODE="test", ALPACA_LIVE_WRITES_ENABLED="false",
                   PAPER_EXECUTION_ENABLED="false", AI_AGENT_ENABLED="false",
                   ALPACA_MONITOR_ENABLED="false", AI_MODEL="disabled",
                   CYCLE_INTERVAL_SECONDS="7200")
        result = subprocess.run([sys.executable, "-m", "alfred.storage_probe"],
                                env=env, capture_output=True, text=True, timeout=15)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(json.loads(result.stdout)["scratch_storage_verified"])
        self.assertNotIn("private-missing", result.stdout + result.stderr)
