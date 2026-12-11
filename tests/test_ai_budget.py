import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

from alfred.ai_budget import DailyBudget, BudgetExceeded
from alfred.openai_agent import OpenAIAgent, OpenAISettings, ModelError
from alfred.store import Store


class DailyBudgetTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "journal.db"
        self.now = datetime(2026, 12, 10, 23, 59, tzinfo=timezone.utc)
        self.limit = Decimal("0.00017")
        self.reserve = Decimal("0.000114")
        self.actual = Decimal("0.00006")
        self.env = {
            "AI_MODEL": "example", "OPENAI_API_KEY": "test-secret",
            "AI_MAX_INPUT_TOKENS": "4000", "AI_MAX_OUTPUT_TOKENS": "128",
            "AI_CYCLE_BUDGET_USD": "0.001", "AI_DAILY_BUDGET_USD": str(self.limit),
            "AI_INPUT_USD_PER_MTOK": "0.10", "AI_OUTPUT_USD_PER_MTOK": "0.50",
            "AI_REASONING_EFFORT": "none",
        }
        self.request = {"mode": "test", "remaining_turns": 3,
                        "remaining_calls": 2, "tools": [], "observations": []}
        self.response = {"status": "completed", "usage": {
            "input_tokens": 500, "output_tokens": 20}, "output": [
                {"type": "function_call", "name": "finish_cycle",
                 "call_id": "call_1", "arguments": '{"summary":"Done"}'}]}

    def ledger(self, store, limit=None):
        return DailyBudget(store.connection, self.limit if limit is None else limit,
                           now=lambda: self.now)

    def test_reserve_and_settle_survive_reopen(self):
        with Store(self.path) as store:
            ledger = self.ledger(store)
            reservation = ledger.reserve(self.reserve)
            ledger.settle(reservation, self.actual)
            with self.assertRaises(ValueError):
                ledger.settle(reservation, Decimal(0))
        with Store(self.path) as store:
            ledger = self.ledger(store)
            with self.assertRaises(BudgetExceeded):
                ledger.reserve(self.reserve)
            ledger.reserve(Decimal("0.00011"))
            with self.assertRaises(BudgetExceeded):
                ledger.reserve(Decimal("0.000000001"))

    def test_uncertain_reservation_survives_restart_and_midnight(self):
        with Store(self.path) as store:
            self.ledger(store).reserve(self.reserve)
        with Store(self.path) as store:
            ledger = self.ledger(store)
            with self.assertRaises(BudgetExceeded):
                ledger.reserve(self.reserve)
            self.now = datetime(2026, 12, 11, tzinfo=timezone.utc)
            ledger.reserve(self.reserve)
            self.now = datetime(2026, 12, 10, tzinfo=timezone.utc)
            with self.assertRaises(BudgetExceeded):
                ledger.reserve(Decimal("0.000001"))

    def test_late_settlement_does_not_credit_new_day(self):
        with Store(self.path) as store:
            ledger = self.ledger(store)
            previous = ledger.reserve(self.reserve)
            self.now = datetime(2026, 12, 11, tzinfo=timezone.utc)
            ledger.reserve(self.reserve)
            ledger.settle(previous, Decimal(0))
            with self.assertRaises(BudgetExceeded):
                ledger.reserve(self.reserve)

    def test_independent_connections_share_budget(self):
        with Store(self.path) as first, Store(self.path) as second:
            self.ledger(first).reserve(self.reserve)
            with self.assertRaises(BudgetExceeded):
                self.ledger(second).reserve(self.reserve)

    def test_round_up_reservations_round_down_cap_and_reject_over_settlement(self):
        with Store(self.path) as store:
            ledger = self.ledger(store, Decimal("0.0000000019"))
            rid = ledger.reserve(Decimal("0.0000000001"))
            with self.assertRaises(BudgetExceeded):
                ledger.reserve(Decimal("0.0000000001"))
            with self.assertRaises(ValueError):
                ledger.settle(rid, Decimal("0.000000002"))
            ledger.settle(rid, Decimal(0))
            ledger.reserve(Decimal("0.000000001"))

    def test_adapter_refuses_generation_across_new_instances(self):
        settings = OpenAISettings.from_env(self.env)
        with Store(self.path) as store:
            transport = Mock(side_effect=[{"input_tokens": 500}, self.response])
            agent = OpenAIAgent(settings, transport, daily_budget=self.ledger(store))
            self.assertEqual(agent(self.request)["type"], "finish")
        with Store(self.path) as store:
            transport = Mock(return_value={"input_tokens": 500})
            agent = OpenAIAgent(settings, transport, daily_budget=self.ledger(store))
            with self.assertRaises(ModelError):
                agent(self.request)
            transport.assert_called_once()

    def test_uncertain_generation_retains_cost_in_durable_ledger(self):
        settings = OpenAISettings.from_env(self.env)
        with Store(self.path) as store:
            transport = Mock(side_effect=[{"input_tokens": 500}, TimeoutError()])
            with self.assertRaises(ModelError):
                OpenAIAgent(settings, transport, daily_budget=self.ledger(store))(self.request)
        with Store(self.path) as store:
            with self.assertRaises(BudgetExceeded):
                self.ledger(store).reserve(self.reserve)

    def test_reservation_failure_prevents_generation(self):
        settings = OpenAISettings.from_env(self.env)
        ledger = Mock()
        ledger.reserve.side_effect = sqlite3.OperationalError("private data")
        transport = Mock(return_value={"input_tokens": 500})
        with self.assertRaises(ModelError) as caught:
            OpenAIAgent(settings, transport, daily_budget=ledger)(self.request)
        self.assertNotIn("private data", str(caught.exception))
        transport.assert_called_once()

    def test_settlement_failure_blocks_adapter(self):
        settings = OpenAISettings.from_env(self.env)
        ledger = Mock()
        ledger.settle.side_effect = sqlite3.OperationalError("private data")
        transport = Mock(side_effect=[{"input_tokens": 500}, self.response])
        agent = OpenAIAgent(settings, transport, daily_budget=ledger)
        with self.assertRaises(ModelError):
            agent(self.request)
        with self.assertRaises(ModelError):
            agent(self.request)
        self.assertEqual(transport.call_count, 2)

    def test_daily_configuration_default_and_validation(self):
        self.assertEqual(OpenAISettings.from_env(self.env).daily_budget, self.limit)
        default = dict(self.env)
        del default["AI_DAILY_BUDGET_USD"]
        self.assertEqual(OpenAISettings.from_env(default).daily_budget, Decimal("0.01"))
        for raw in ("NaN", "0", "-1", "1e9", "0.0000000001"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                OpenAISettings.from_env(dict(self.env, AI_DAILY_BUDGET_USD=raw))
