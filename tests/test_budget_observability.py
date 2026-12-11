import contextlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from alfred.ai_budget import DailyBudget
from alfred.config import Settings
from alfred.operational_status import operational_status, main as status_main
from alfred.operational_alerts import evaluate_alerts, main as alerts_main
from alfred.store import Store


class BudgetObservabilityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "journal.db"
        self.now = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
        self.cap = Decimal("0.0002")
        self.settings = Settings.from_env({"AI_AGENT_ENABLED": "true", "AI_MODEL": "example"})
        with Store(self.path):
            pass

    def report(self, cap=None):
        return operational_status(self.path, now=self.now, daily_limit=cap)

    def codes(self, report, *, enabled=True, active=False, alive=True):
        report["agent"].update(latest_status="running" if active else "completed",
                               started_at=self.now.isoformat(),
                               finished_at=None if active else self.now.isoformat(),
                               unfinished_count=int(active))
        return evaluate_alerts(report, self.settings if enabled else Settings.from_env({}),
                               alive=alive, now=self.now)

    def ledger(self, store):
        return DailyBudget(store.connection, self.cap, now=lambda: self.now)

    def test_missing_ledger_is_not_zero_and_does_not_initialize(self):
        report = self.report(self.cap)
        budget = report["ai_budget"]
        self.assertEqual(budget["status"], "not_observed")
        self.assertIsNone(budget["accounted_usd"])
        self.assertIsNone(budget["remaining_usd"])
        self.assertIn("ai_budget_unobserved", self.codes(report))
        with Store(self.path) as store:
            self.assertIsNone(store.connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name='ai_generation_budget'").fetchone())

    def test_exact_daily_amounts_and_older_unsettled_reservations(self):
        with Store(self.path) as store:
            ledger = self.ledger(store)
            self.now -= timedelta(days=1)
            ledger.reserve(Decimal("0.00003"))
            self.now += timedelta(days=1)
            first = ledger.reserve(Decimal("0.0001"))
            ledger.settle(first, Decimal("0.00006"))
            ledger.reserve(Decimal("0.00004"))
        budget = self.report(self.cap)["ai_budget"]
        self.assertEqual(budget["utc_day"], "2026-12-10")
        self.assertEqual(budget["status"], "observed")
        self.assertEqual(Decimal(budget["settled_usd"]), Decimal("0.00006"))
        self.assertEqual(Decimal(budget["unsettled_usd"]), Decimal("0.00004"))
        self.assertEqual(Decimal(budget["accounted_usd"]), Decimal("0.0001"))
        self.assertEqual(Decimal(budget["remaining_usd"]), Decimal("0.0001"))
        self.assertEqual(budget["unsettled_today"], 1)
        self.assertEqual(budget["unsettled_prior_days"], 1)
        self.assertFalse(budget["cap_reached"])
        self.assertNotIn("reservation_id", json.dumps(budget))
        self.assertFalse(budget["provider_billing_verified"])

    def test_configured_cap_uses_same_floor_and_clamps_remaining(self):
        with Store(self.path) as store:
            self.ledger(store).reserve(Decimal("0.0001"))
        report = self.report(Decimal("0.0000999999"))
        budget = report["ai_budget"]
        self.assertEqual(Decimal(budget["limit_usd"]), Decimal("0.000099999"))
        self.assertEqual(Decimal(budget["remaining_usd"]), Decimal(0))
        self.assertTrue(budget["cap_reached"])
        self.assertIn("ai_daily_budget_reached", self.codes(report))

    def test_no_configured_cap_still_reports_history(self):
        with Store(self.path) as store:
            self.ledger(store).reserve(Decimal("0.0001"))
        report = self.report()
        budget = report["ai_budget"]
        self.assertIsNone(budget["limit_usd"])
        self.assertIsNone(budget["remaining_usd"])
        self.assertIsNone(budget["cap_reached"])
        self.assertIn("ai_budget_unsettled", self.codes(report, enabled=False))

    def test_one_active_reservation_is_not_an_uncertainty_alert(self):
        with Store(self.path) as store:
            ledger = self.ledger(store)
            ledger.reserve(Decimal("0.00005"))
            report = self.report(self.cap)
            self.assertNotIn("ai_budget_unsettled", self.codes(report, active=True))
            self.assertIn("ai_budget_unsettled", self.codes(report, active=True, alive=False))
            ledger.reserve(Decimal("0.00005"))
            self.assertIn("ai_budget_unsettled", self.codes(self.report(self.cap), active=True))

    def test_prior_day_reservation_alerts_even_with_active_cycle(self):
        with Store(self.path) as store:
            self.now -= timedelta(days=1)
            self.ledger(store).reserve(Decimal("0.00001"))
            self.now += timedelta(days=1)
        self.assertIn("ai_budget_unsettled", self.codes(self.report(self.cap), active=True))

    def test_future_reservation_day_reports_clock_problem(self):
        with Store(self.path) as store:
            self.now += timedelta(days=1)
            self.ledger(store).reserve(Decimal("0.00001"))
            self.now -= timedelta(days=1)
        report = self.report(self.cap)
        self.assertTrue(report["ai_budget"]["clock_rollback_detected"])
        self.assertIsNone(report["ai_budget"]["remaining_usd"])
        self.assertIn("ai_budget_clock_rollback", self.codes(report))

    def test_invalid_ledger_is_not_reported_as_zero(self):
        with Store(self.path) as store:
            self.ledger(store)
            with store.connection:
                store.connection.execute("INSERT INTO ai_generation_budget(utc_day,amount_nusd,settled) VALUES ('private-invalid',1,0)")
        with self.assertRaises(ValueError):
            self.report(self.cap)

    def test_empty_initialized_ledger_is_observed_zero(self):
        with Store(self.path) as store:
            self.ledger(store)
        budget = self.report(self.cap)["ai_budget"]
        self.assertEqual(budget["status"], "observed")
        self.assertEqual(Decimal(budget["accounted_usd"]), Decimal(0))
        self.assertEqual(Decimal(budget["remaining_usd"]), self.cap)


    def test_cli_reads_configured_cap_without_provider_calls(self):
        self.now = datetime.now(timezone.utc)
        with Store(self.path) as store:
            self.ledger(store).reserve(self.cap)
        env = {
            "DATABASE_PATH": str(self.path), "AI_AGENT_ENABLED": "true",
            "AI_MODEL": "example", "OPENAI_API_KEY": "private-test-key",
            "AI_MAX_INPUT_TOKENS": "4000", "AI_MAX_OUTPUT_TOKENS": "128",
            "AI_CYCLE_BUDGET_USD": "0.001", "AI_DAILY_BUDGET_USD": str(self.cap),
            "AI_INPUT_USD_PER_MTOK": "0.10", "AI_OUTPUT_USD_PER_MTOK": "0.50",
            "AI_REASONING_EFFORT": "none",
        }
        with patch.dict(os.environ, env, clear=True), patch("sys.argv", ["status"]):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(status_main(), 0)
            self.assertTrue(json.loads(output.getvalue())["ai_budget"]["cap_reached"])
            self.assertNotIn("private-test-key", output.getvalue())
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(alerts_main(), 1)
            self.assertIn("ai_daily_budget_reached", json.loads(output.getvalue())["alerts"])
            self.assertNotIn("private-test-key", output.getvalue())
