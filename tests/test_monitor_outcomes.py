import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from alfred.alpaca import BrokerError
from alfred.config import Settings
from alfred.engine import Engine
from alfred.operational_status import operational_status
from alfred.order_journal import ReconciliationError
from alfred.portfolio import PortfolioMonitor, run_monitored_cycle
from alfred.store import Store


class MonitorOutcomeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "state.db"
        self.cycle = "scheduled:7200:1"

    def run_monitor(self, store, monitor=None):
        return run_monitored_cycle(Engine(Settings.from_env({}), store), self.cycle, monitor)

    def monitor(self, store):
        broker = Mock()
        broker.config.mode = "test"
        broker.account.return_value = {
            "id": "synthetic", "status": "ACTIVE", "cash": "100",
            "equity": "100", "buying_power": "100", "trading_blocked": False}
        broker.positions.return_value = []
        broker.open_orders.return_value = []
        return PortfolioMonitor(broker, store)

    def test_disabled_outcome_survives_restart_and_ignores_display_text(self):
        with Store(self.path) as store:
            self.assertTrue(self.run_monitor(store))
            with store.connection:
                store.connection.execute("UPDATE decisions SET rationale='new wording'")
        report = operational_status(self.path)["monitoring"]
        self.assertEqual(report["status"], "disabled_at_last_cycle")
        self.assertEqual(report["outcome_source"], "structured")
        self.assertIsNone(report["reconciled_intents"])

    def test_snapshot_failure_has_no_reconciliation_count(self):
        with Store(self.path) as store:
            monitor = self.monitor(store)
            monitor.broker.open_orders.side_effect = BrokerError("private-error")
            self.assertTrue(self.run_monitor(store, monitor))
        report = operational_status(self.path)["monitoring"]
        self.assertEqual(report["status"], "snapshot_failed")
        self.assertIsNone(report["reconciled_intents"])
        self.assertNotIn("private-error", str(report))

    def test_reconciliation_failure_is_structured(self):
        with Store(self.path) as store:
            monitor = self.monitor(store)
            with patch("alfred.portfolio.OrderJournal.reconcile",
                       side_effect=ReconciliationError("private-error")):
                self.assertTrue(self.run_monitor(store, monitor))
        report = operational_status(self.path)["monitoring"]
        self.assertEqual(report["status"], "reconciliation_unresolved")
        self.assertEqual(report["outcome_source"], "structured")
        self.assertIsNone(report["reconciled_intents"])

    def test_success_count_and_duplicate_cycle(self):
        with Store(self.path) as store:
            monitor = self.monitor(store)
            with patch("alfred.portfolio.OrderJournal.reconcile", return_value=2) as reconcile:
                self.assertTrue(self.run_monitor(store, monitor))
                self.assertFalse(self.run_monitor(store, monitor))
                reconcile.assert_called_once()
        report = operational_status(self.path)["monitoring"]
        self.assertEqual(report["status"], "reconciliation_reported_success")
        self.assertEqual(report["reconciled_intents"], 2)

    def test_atomic_decision_and_outcome_on_storage_failure(self):
        with Store(self.path) as store:
            with store.connection:
                store.connection.execute("""CREATE TRIGGER reject_outcome
                    BEFORE INSERT ON monitor_outcomes BEGIN
                    SELECT RAISE(ABORT, 'synthetic failure'); END""")
            with self.assertRaises(sqlite3.IntegrityError):
                self.run_monitor(store)
            self.assertFalse(store.has_cycle(self.cycle))
            self.assertEqual(store.connection.execute(
                "SELECT COUNT(*) FROM monitor_outcomes").fetchone()[0], 0)

    def test_latest_legacy_decision_does_not_reuse_older_structured_result(self):
        with Store(self.path) as store:
            self.run_monitor(store)
            store.record("scheduled:7200:2", "disabled", "", "HOLD",
                         "Brokerage snapshot unavailable or invalid", "NO_ORDER")
            with store.connection:
                store.connection.execute("UPDATE decisions SET created_at='2099-01-01T00:00:00+00:00' WHERE cycle_id='scheduled:7200:2'")
        report = operational_status(self.path)["monitoring"]
        self.assertEqual(report["status"], "snapshot_failed")
        self.assertEqual(report["outcome_source"], "legacy_rationale")
        self.assertIsNone(report["reconciled_intents"])
