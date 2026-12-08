import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from contextlib import closing

from alfred.operational_status import operational_status
from alfred.store import Store
from alfred.order_journal import OrderJournal


class OperationalStatusTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "state #?.db"

    def test_missing_database_is_not_created(self):
        with self.assertRaises(FileNotFoundError):
            operational_status(self.path)
        self.assertFalse(self.path.exists())

    def test_offline_database_reports_unobserved_not_ready(self):
        with Store(self.path) as store:
            store.record("scheduled:7200:1", "disabled", "", "HOLD",
                         "Paper brokerage monitoring disabled", "NO_ORDER")
        result = operational_status(self.path)
        self.assertEqual(result["monitoring"]["status"], "disabled_at_last_cycle")
        self.assertEqual(result["agent"]["latest_status"], "not_observed")
        self.assertIsNone(result["orders"]["outstanding"])
        self.assertIsNone(result["portfolio"]["last_snapshot_at"])
        self.assertFalse(result["broker_refreshed"])
        self.assertFalse(result["execution_readiness_verified"])
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name='agent_cycles'").fetchone())

    def test_failed_monitoring_and_agent_and_pending_intents(self):
        with Store(self.path) as store:
            store.record("scheduled:7200:1", "model", "", "HOLD",
                         "Order reconciliation unresolved; execution blocked", "NO_ORDER")
            store.record_portfolio_snapshot("test", "scheduled:7200:1", "private-hash",
                                            "2026-01-01T00:00:00+00:00", {}, [], [])
            journal = OrderJournal(store)
            journal.register("private-order", "ABC", "buy", "1", "10")
            with store.connection:
                store.connection.execute("CREATE TABLE agent_cycles (cycle_id TEXT PRIMARY KEY, model TEXT, status TEXT, summary TEXT, started_at TEXT, finished_at TEXT)")
                store.connection.executemany("INSERT INTO agent_cycles VALUES (?,?,?,?,?,?)", [
                    ("scheduled:7200:1", "private-model", "running", "private-summary",
                     "2026-01-01T00:00:00+00:00", None),
                    ("scheduled:7200:2", "private-model", "model_error", "private-summary",
                     "2026-01-02T00:00:00+00:00", "2026-01-02T00:01:00+00:00")])
        result = operational_status(self.path)
        self.assertEqual(result["monitoring"]["status"], "reconciliation_unresolved")
        self.assertEqual(result["agent"]["latest_status"], "model_error")
        self.assertEqual(result["agent"]["unfinished_count"], 1)
        self.assertEqual(result["orders"]["outstanding"], 1)
        self.assertEqual(result["orders"]["unconfirmed"], 1)
        self.assertIsNotNone(result["portfolio"]["last_snapshot_at"])
        self.assertNotIn("private-", json.dumps(result))

    def test_unexpected_status_and_rationale_are_not_leaked(self):
        with Store(self.path) as store:
            store.record("scheduled:7200:1", "private-model", "", "HOLD", "private-rationale", "NO_ORDER")
            with store.connection:
                store.connection.execute("CREATE TABLE agent_cycles (cycle_id TEXT, status TEXT, started_at TEXT, finished_at TEXT)")
                store.connection.execute("INSERT INTO agent_cycles VALUES ('scheduled:7200:1','private-status','private-time',NULL)")
        result = operational_status(self.path)
        self.assertEqual(result["monitoring"]["status"], "unknown")
        self.assertEqual(result["agent"]["latest_status"], "unknown")
        self.assertNotIn("private-", json.dumps(result))

    def test_cancel_attempts_count_only_unresolved_nonterminal_or_orphan(self):
        with Store(self.path) as store:
            store.record_portfolio_snapshot("test", "c", "hash", "2026-01-01T00:00:00+00:00", {}, [], [])
            journal = OrderJournal(store)
            for name in ("open", "closed"):
                journal.register(name, "ABC", "buy", "1", "10")
            with store.connection:
                store.connection.execute("UPDATE paper_order_intents SET status='canceled' WHERE client_order_id='closed'")
                store.connection.execute("CREATE TABLE paper_cancel_attempts (client_order_id TEXT, status TEXT)")
                store.connection.executemany("INSERT INTO paper_cancel_attempts VALUES (?,?)",
                    [("open","uncertain"),("closed","uncertain"),("orphan","started")])
        result = operational_status(self.path)
        self.assertEqual(result["orders"]["ambiguous_cancellations"], 2)
        self.assertEqual(result["orders"]["outstanding"], 1)

    def test_unrelated_database_rejected(self):
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("CREATE TABLE unrelated (x TEXT)")
            conn.commit()
        with self.assertRaises(ValueError):
            operational_status(self.path)
