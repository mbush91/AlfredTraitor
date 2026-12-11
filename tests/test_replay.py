import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

from alfred.alpaca import AlpacaConfig
from alfred.market_tools import MarketError
from alfred.scheduled_agent import ScheduledAgent
from alfred.store import Store


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.market = Mock()
        self.market.config = AlpacaConfig("test", "key", "secret")
        self.start = datetime(2026, 12, 1, 14, 30, tzinfo=timezone.utc)
        self.end = self.start + timedelta(minutes=6)
        self.market.now.return_value = self.end + timedelta(minutes=1)
        self.set_prices([100, 90, 110, 120, 100, 80, 999])

    def set_prices(self, prices, **overrides):
        rows = [dict(timestamp=(self.start + timedelta(minutes=i)).isoformat(),
                     open=str(p), high=str(p), low=str(p), close=str(p), volume="100")
                for i, p in enumerate(prices)]
        self.market.bars.return_value = dict(
            dict(source="alpaca", symbol="ABC", feed="iex", currency="USD",
                 adjustment="raw", timeframe="1Min", start=self.start.isoformat(),
                 end=self.end.isoformat(), retrieved_at=self.market.now.return_value.isoformat(),
                 complete=True, bars=rows), **overrides)

    def args(self, **overrides):
        return dict(dict(symbol="ABC", timeframe="1Min", start=self.start.isoformat(),
                         end=self.end.isoformat(), period=2, cost_bps=0), **overrides)

    def replay(self, **overrides):
        from alfred.replay import sma_replay
        return sma_replay(self.market, **self.args(**overrides))

    def test_signal_uses_previous_close_and_next_open(self):
        report = self.replay()
        self.assertEqual(report["bar_count"], 6)
        self.assertEqual(report["excluded_partial_bars"], 1)
        self.assertEqual(report["warmup_bars"], 2)
        strategy = report["strategy"]
        benchmark = report["buy_and_hold"]
        self.assertEqual(strategy["fill_count"], 2)
        self.assertEqual(benchmark["fill_count"], 2)
        self.assertAlmostEqual(float(strategy["ending_equity"]), 10000 * 80 / 120)
        self.assertAlmostEqual(float(benchmark["ending_equity"]), 10000 * 80 / 110)
        self.assertAlmostEqual(float(strategy["max_close_drawdown_ratio"]), 1 - 80 / 120)
        self.assertEqual(report["cash"]["ending_equity"], "10000")
        self.assertLess(Decimal(report["excess_return_ratio"]), 0)
        self.assertEqual(len(report["bars_sha256"]), 64)

    def test_costs_on_both_sides_and_forced_final_exit(self):
        self.set_prices([100, 110, 120, 130, 140, 150, 999])
        report = self.replay(cost_bps=100)
        expected = Decimal(10000) / Decimal("1.01") / 120 * 150 * Decimal(".99")
        for name in ("strategy", "buy_and_hold"):
            row = report[name]
            self.assertAlmostEqual(float(row["ending_equity"]), float(expected))
            self.assertEqual(row["fill_count"], 2)
            self.assertGreater(Decimal(row["transaction_cost"]), 0)
        self.assertEqual(Decimal(report["excess_return_ratio"]), 0)

    def test_flat_prices_strategy_stays_in_cash(self):
        self.set_prices([100] * 7)
        report = self.replay(cost_bps=10)
        self.assertEqual(Decimal(report["strategy"]["ending_equity"]), 10000)
        self.assertEqual(report["strategy"]["fill_count"], 0)
        self.assertLess(Decimal(report["buy_and_hold"]["return_ratio"]), 0)

    def test_invalid_inputs_and_incomplete_data(self):
        for kwargs in (dict(period=1), dict(period=True), dict(cost_bps=-1),
                       dict(cost_bps=1001), dict(cost_bps=True)):
            with self.assertRaises(MarketError):
                self.replay(**kwargs)
        self.market.bars.assert_not_called()
        for overrides in (dict(complete=False), dict(symbol="XYZ"), dict(adjustment="split"),
                          dict(retrieved_at=(self.end-timedelta(seconds=1)).isoformat())):
            self.set_prices([100] * 7, **overrides)
            with self.assertRaises(MarketError):
                self.replay()
        self.set_prices([100, 110])
        with self.assertRaises(MarketError):
            self.replay()

    def test_agent_can_choose_replay_and_journal_report_without_broker_write(self):
        with tempfile.TemporaryDirectory() as tmp, Store(Path(tmp) / "db") as store:
            broker = Mock()
            broker.config = self.market.config
            model = Mock(side_effect=[
                {"type": "tool", "name": "sma_replay", "id": "replay", "arguments": self.args()},
                {"type": "finish", "summary": "Reviewed hypothetical performance"}])
            agent = ScheduledAgent(store, broker, self.market, "fixture", lambda: model)
            self.assertEqual(agent.run("cycle").status, "completed")
            obs = model.call_args.args[0]["observations"][0]
            self.assertEqual(obs["status"], "ok")
            self.assertEqual(obs["trust"], "untrusted")
            stored = store.connection.execute(
                "SELECT result_json FROM agent_calls WHERE call_id='replay'").fetchone()
            self.assertEqual(json.loads(stored[0]), obs["result"])
            broker.submit_limit_order.assert_not_called()

    def holdout(self, **kwargs):
        from alfred.replay import sma_holdout
        args = self.args()
        args.pop("period")
        args.update(training_bars=6, period_a=2, period_b=3)
        args.update(kwargs)
        return sma_holdout(self.market, **args)

    def prepare(self, prices):
        self.end = self.start + timedelta(minutes=len(prices))
        self.market.now.return_value = self.end + timedelta(minutes=1)
        self.set_prices(prices)

    def test_training_selection_is_independent_of_holdout(self):
        self.prepare([100, 110, 120, 130, 140, 150, 100, 110, 120, 130, 140, 150])
        first = self.holdout()
        self.prepare([100, 110, 120, 130, 140, 150, 150, 140, 130, 120, 110, 100])
        second = self.holdout()
        self.assertEqual(first["selected_period"], second["selected_period"])
        self.assertEqual(first["training"], second["training"])
        self.assertEqual(first["selected_period"], 2)
        self.assertNotEqual(first["holdout"]["strategy"], second["holdout"]["strategy"])
        self.assertEqual(first["training"]["bar_count"], 6)
        self.assertEqual(first["holdout"]["bar_count"], 6)
        self.assertLess(first["training"]["last_bar_at"], first["holdout"]["first_bar_at"])
        self.assertEqual(self.market.bars.call_count, 2)

    def test_invalid_split_or_candidates(self):
        self.prepare([100] * 12)
        for kw in (dict(training_bars=3), dict(training_bars=9),
                   dict(period_a=3), dict(period_a=True), dict(training_bars=True)):
            with self.assertRaises(MarketError):
                self.holdout(**kw)

    def test_training_tie_uses_smaller_period_and_costs_apply(self):
        self.prepare([100, 110, 120, 130, 140, 150] * 2)
        report = self.holdout(period_a=3, period_b=2, cost_bps=100)
        self.assertEqual(report["selected_period"], 2)
        self.assertGreater(Decimal(report["holdout"]["strategy"]["transaction_cost"]), 0)
        self.assertEqual(report["holdout"]["first_simulated_open_at"],
                         (self.start + timedelta(minutes=9)).isoformat())

    def test_strategy_families_signal_at_next_open_and_charge_costs(self):
        from alfred.replay import strategy_replay
        for family,prices in (("momentum",[100,110,120,130,140,150]),
                              ("breakout",[100,110,120,130,140,150]),
                              ("mean_reversion",[150,140,130,120,110,100])):
            with self.subTest(family=family):
                self.prepare(prices)
                result=strategy_replay(self.market,**self.args(cost_bps=100),family=family)
                self.assertEqual(result["family"],family)
                self.assertEqual(result["warmup_bars"],3)
                self.assertEqual(result["first_simulated_open_at"],(self.start+timedelta(minutes=3)).isoformat())
                expected=Decimal(10000)/Decimal("1.01")/Decimal(prices[3])*Decimal(prices[-1])*Decimal(".99")
                self.assertAlmostEqual(float(result["strategy"]["ending_equity"]),float(expected))
                self.assertEqual(result["strategy"]["fill_count"],2)
                self.assertEqual(result["strategy"],result["buy_and_hold"])
                self.assertEqual(len(result["bars_sha256"]),64)
        self.prepare([100]*6)
        for family in ("momentum","mean_reversion","breakout"):
            self.assertEqual(strategy_replay(self.market,**self.args(),family=family)["strategy"]["fill_count"],0)
        self.market.bars.reset_mock()
        with self.assertRaises(MarketError):
            strategy_replay(self.market,**self.args(),family="invalid")
        self.market.bars.assert_not_called()

    def test_strategy_holdout_training_selection_is_independent_and_walk_forward_bounded(self):
        from alfred.replay import strategy_holdout, strategy_walk_forward
        for family in ("momentum","mean_reversion","breakout"):
            self.prepare([100,110,120,130,140,150,100,110,120,130,140,150,160,170])
            args=self.args()
            del args["period"]
            args.update(family=family,training_bars=7,period_a=2,period_b=3)
            first=strategy_holdout(self.market,**args)
            self.prepare([100,110,120,130,140,150,100,170,160,150,140,130,120,110])
            second=strategy_holdout(self.market,**args)
            self.assertEqual(first["training"],second["training"])
            self.assertEqual(first["selected_period"],second["selected_period"])
            self.assertEqual(first["warmup_bars_per_segment"],4)
            self.assertEqual(first["family"],family)
            self.assertEqual(first["holdout"]["first_simulated_open_at"],(self.start+timedelta(minutes=11)).isoformat())
            walked=strategy_walk_forward(self.market,**args,test_bars=3)
            self.assertEqual(walked["fold_count"],2)
            self.assertLess(walked["folds"][0]["test_last_bar_at"],walked["folds"][1]["test_first_bar_at"])
            self.assertEqual(walked["unused_completed_bars"],1)

    def test_new_strategy_tools_and_history_preserve_family(self):
        from alfred.research_memory import recent_replay_results
        self.prepare([100+i for i in range(14)])
        args=self.args()
        del args["period"]
        args.update(family="breakout",training_bars=7,period_a=2,period_b=3)
        with tempfile.TemporaryDirectory() as tmp, Store(Path(tmp)/"db") as store:
            broker=Mock(config=self.market.config)
            model=Mock(side_effect=[
                dict(type="tool",name="strategy_holdout",id="run",arguments=args),
                dict(type="finish",summary="done")])
            self.assertEqual(ScheduledAgent(store,broker,self.market,"fixture",lambda:model).run("new").status,"completed")
            self.assertEqual(model.call_args.args[0]["observations"][0]["status"],"ok")
            result=recent_replay_results(store,"ABC","*",5)["evaluations"][0]
            self.assertEqual(result["tool"],"strategy_holdout")
            self.assertEqual(result["parameters"]["family"],"breakout")
            broker.submit_limit_order.assert_not_called()
