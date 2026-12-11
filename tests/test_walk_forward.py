import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

from alfred.alpaca import AlpacaConfig
from alfred.market_tools import MarketError
from alfred.replay import sma_walk_forward
from alfred.scheduled_agent import ScheduledAgent
from alfred.store import Store


class WalkForwardTests(unittest.TestCase):
    def setUp(self):
        self.market = Mock()
        self.market.config = AlpacaConfig("test", "key", "secret")
        self.start = datetime(2026, 12, 1, 14, 30, tzinfo=timezone.utc)
        self.prepare([100, 110, 120, 130, 140, 150, 160, 170, 180, 190, 200, 210])

    def stamp(self, index):
        return (self.start + timedelta(minutes=index)).isoformat()

    def prepare(self, prices):
        self.end = self.start + timedelta(minutes=len(prices))
        self.market.now.return_value = self.end + timedelta(minutes=1)
        self.market.bars.return_value = dict(
            source="alpaca", symbol="ABC", feed="iex", currency="USD",
            adjustment="raw", timeframe="1Min", start=self.start.isoformat(),
            end=self.end.isoformat(), retrieved_at=self.market.now.return_value.isoformat(),
            complete=True, bars=[
                dict(timestamp=self.stamp(i), open=str(p), high=str(p),
                     low=str(p), close=str(p), volume="100")
                for i, p in enumerate(prices)])

    def args(self, **overrides):
        return dict(dict(symbol="ABC", timeframe="1Min", start=self.start.isoformat(),
                         end=self.end.isoformat(), training_bars=6, test_bars=3,
                         period_a=2, period_b=3, cost_bps=0), **overrides)

    def run_replay(self, **overrides):
        return sma_walk_forward(self.market, **self.args(**overrides))

    def test_disjoint_test_windows_with_trailing_training_warmup(self):
        report = self.run_replay()
        self.assertEqual(report["fold_count"], 2)
        first, second = report["folds"]
        self.assertEqual(first["training_first_bar_at"], self.stamp(0))
        self.assertEqual(first["training_last_bar_at"], self.stamp(5))
        self.assertEqual(first["test_first_bar_at"], self.stamp(6))
        self.assertEqual(first["test_last_bar_at"], self.stamp(8))
        self.assertEqual(second["training_first_bar_at"], self.stamp(3))
        self.assertEqual(second["training_last_bar_at"], self.stamp(8))
        self.assertEqual(second["test_first_bar_at"], self.stamp(9))
        self.assertEqual(second["test_last_bar_at"], self.stamp(11))
        self.assertEqual(first["selected_period"], 2)
        self.assertEqual(second["selected_period"], 2)
        self.assertAlmostEqual(float(first["strategy"]["return_ratio"]), 180 / 160 - 1)
        self.assertAlmostEqual(float(second["strategy"]["return_ratio"]), 210 / 190 - 1)
        self.assertAlmostEqual(float(report["aggregate"]["strategy_compounded_return_ratio"]),
                               180 / 160 * 210 / 190 - 1)
        self.assertAlmostEqual(float(report["aggregate"]["benchmark_compounded_return_ratio"]),
                               180 / 160 * 210 / 190 - 1)
        self.assertEqual(report["aggregate"]["cash_return_ratio"], "0")
        self.assertEqual(report["unused_completed_bars"], 0)
        self.assertEqual(len(report["bars_sha256"]), 64)
        self.market.bars.assert_called_once()

    def test_future_test_prices_cannot_change_earlier_selection(self):
        first = self.run_replay()
        self.prepare([100, 110, 120, 130, 140, 150, 160, 100, 90, 10, 20, 30])
        second = self.run_replay()
        self.assertEqual(first["folds"][0]["selected_period"], second["folds"][0]["selected_period"])
        self.assertEqual(first["folds"][0]["training_candidates"], second["folds"][0]["training_candidates"])
        self.assertNotEqual(first["folds"][0]["strategy"], second["folds"][0]["strategy"])

    def test_costs_and_compounding_match_each_independent_fold(self):
        report = self.run_replay(cost_bps=100, period_a=3, period_b=2)
        expected = Decimal(1)
        for fold in report["folds"]:
            self.assertEqual(fold["selected_period"], 2)
            self.assertGreater(Decimal(fold["strategy"]["transaction_cost"]), 0)
            self.assertEqual(fold["strategy"]["fill_count"], 2)
            expected *= 1 + Decimal(fold["strategy"]["return_ratio"])
        self.assertAlmostEqual(float(report["aggregate"]["strategy_compounded_return_ratio"]),
                               float(expected - 1))

    def test_incomplete_tail_is_explicit_and_not_scored(self):
        self.prepare([100] * 13)
        report = self.run_replay()
        self.assertEqual(report["fold_count"], 2)
        self.assertEqual(report["unused_completed_bars"], 1)
        self.assertEqual(Decimal(report["aggregate"]["strategy_compounded_return_ratio"]), 0)

    def test_invalid_windows_and_data_fail_closed(self):
        for overrides in (dict(training_bars=3), dict(test_bars=0), dict(test_bars=True),
                          dict(period_a=3), dict(cost_bps=1001)):
            with self.assertRaises(MarketError):
                self.run_replay(**overrides)
        self.market.bars.assert_not_called()
        self.prepare([100] * 11)
        with self.assertRaises(MarketError):
            self.run_replay()
        self.prepare([100] * 24)
        with self.assertRaises(MarketError):
            self.run_replay()
        self.prepare([100] * 12)
        self.market.bars.return_value["complete"] = False
        with self.assertRaises(MarketError):
            self.run_replay()
        self.prepare([100] * 12)
        self.market.bars.return_value["retrieved_at"] = self.stamp(99)
        with self.assertRaises(MarketError):
            self.run_replay()

    def test_agent_can_choose_and_journal_maximum_folds(self):
        self.prepare([100 + i for i in range(21)])
        with tempfile.TemporaryDirectory() as tmp, Store(Path(tmp) / "db") as store:
            broker = Mock()
            broker.config = self.market.config
            model = Mock(side_effect=[
                {"type":"tool","name":"sma_walk_forward","id":"wf","arguments":self.args()},
                {"type":"finish","summary":"Reviewed hypothetical results"}])
            agent = ScheduledAgent(store, broker, self.market, "fixture", lambda: model)
            self.assertEqual(agent.run("cycle").status, "completed")
            obs = model.call_args.args[0]["observations"][0]
            self.assertEqual(obs["status"], "ok")
            self.assertEqual(obs["trust"], "untrusted")
            self.assertEqual(obs["result"]["fold_count"], 5)
            row = store.connection.execute(
                "SELECT result_json FROM agent_calls WHERE call_id='wf'").fetchone()
            self.assertEqual(json.loads(row[0]), obs["result"])
            broker.submit_limit_order.assert_not_called()
