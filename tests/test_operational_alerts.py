import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from alfred.config import Settings
from alfred.operational_alerts import evaluate_alerts
from alfred.operational_status import operational_status
from alfred.store import Store


class OperationalAlertTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "state.db"
        self.now = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
        self.settings = Settings.from_env({"CYCLE_INTERVAL_SECONDS": "60"})
        with Store(self.path) as store:
            store.record("scheduled:60:1", "disabled", "", "HOLD",
                         "Paper brokerage monitoring disabled", "NO_ORDER")
        self.report = operational_status(self.path)
        self.report["monitoring"]["last_decision_at"] = self.now.isoformat()

    def codes(self, settings=None, alive=True):
        return evaluate_alerts(self.report, settings or self.settings,
                               alive=alive, now=self.now)

    def test_offline_defaults_are_not_a_failure(self):
        self.assertEqual(self.codes(), [])

    def test_unhealthy_and_stale_monitoring_are_independent(self):
        self.report["monitoring"]["last_decision_at"] = (
            self.now - timedelta(seconds=1000)).isoformat()
        self.assertEqual(set(self.codes(alive=False)),
                         {"scheduler_unhealthy", "monitor_cycle_stale"})

    def test_monitoring_enabled_requires_observed_success_and_fresh_snapshot(self):
        settings = Settings.from_env({"ALPACA_MONITOR_ENABLED": "true"})
        self.assertEqual(set(self.codes(settings)),
                         {"monitor_not_successful", "portfolio_snapshot_stale"})
        self.report["monitoring"]["status"] = "reconciliation_reported_success"
        self.report["portfolio"]["last_snapshot_at"] = self.now.isoformat()
        self.assertEqual(self.codes(settings), [])

    def test_failed_agent_and_uncertain_orders_report_fixed_codes(self):
        settings = Settings.from_env({"AI_AGENT_ENABLED": "true", "AI_MODEL": "example"})
        self.report["agent"].update(latest_status="model_error",
            started_at=self.now.isoformat(), finished_at=self.now.isoformat(),
            unfinished_count=1)
        self.report["orders"].update(outstanding=3, unconfirmed=1,
                                     ambiguous_cancellations=1)
        self.assertEqual(set(self.codes(settings)), {
            "agent_cycle_failed", "agent_unfinished_cycles",
            "unconfirmed_orders", "ambiguous_cancellations"})

    def test_one_recent_running_cycle_is_not_abandoned(self):
        settings = Settings.from_env({"AI_AGENT_ENABLED": "true", "AI_MODEL": "example"})
        self.report["agent"].update(latest_status="running",
            started_at=self.now.isoformat(), finished_at=None, unfinished_count=1)
        self.assertEqual(self.codes(settings), [])
        self.report["agent"]["unfinished_count"] = 2
        self.assertEqual(self.codes(settings), ["agent_unfinished_cycles"])
        self.report["agent"]["unfinished_count"] = 1
        self.report["agent"]["started_at"] = (self.now - timedelta(seconds=901)).isoformat()
        self.assertIn("agent_cycle_stalled", self.codes(settings))

    def test_missing_agent_evidence_is_not_healthy(self):
        settings = Settings.from_env({"AI_AGENT_ENABLED": "true", "AI_MODEL": "example"})
        self.assertIn("agent_cycle_stale", self.codes(settings))

    def test_uncertain_orders_still_alert_when_execution_disabled(self):
        self.report["orders"].update(outstanding=2, unconfirmed=1,
                                     ambiguous_cancellations=1)
        self.assertEqual(set(self.codes()), {"unconfirmed_orders", "ambiguous_cancellations"})

    def test_future_timestamp_cannot_pass_freshness(self):
        self.report["monitoring"]["last_decision_at"] = (
            self.now + timedelta(seconds=60)).isoformat()
        self.assertIn("monitor_cycle_stale", self.codes())

    def test_cli_missing_database_is_sanitized(self):
        env = dict(os.environ, DATABASE_PATH=str(self.path) + "-private-missing",
                   TRADING_MODE="test", AI_AGENT_ENABLED="false",
                   ALPACA_MONITOR_ENABLED="false", PAPER_EXECUTION_ENABLED="false",
                   AI_MODEL="disabled", CYCLE_INTERVAL_SECONDS="60")
        result = subprocess.run([sys.executable, "-m", "alfred.operational_alerts"],
                                env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout)["alerts"], ["status_unavailable"])
        self.assertNotIn("private-missing", result.stdout + result.stderr)
