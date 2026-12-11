import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

from alfred.alpaca import AlpacaConfig
from alfred.research_memory import cycle_research_evidence, recent_replay_results
from alfred.scheduled_agent import ScheduledAgent
from alfred.store import Store


class ReplayMemoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "db"
        self.market, self.broker = Mock(), Mock()
        self.market.config = self.broker.config = AlpacaConfig("test", "key", "secret")
        self.start = datetime(2026, 12, 1, 14, 30, tzinfo=timezone.utc)
        self.end = self.start + timedelta(minutes=12)
        self.market.now.return_value = self.end + timedelta(minutes=1)
        self.market.bars.side_effect = self.bars

    def bars(self, symbol, timeframe, start, end, limit):
        return dict(source="alpaca", symbol=symbol, feed="iex", currency="USD",
                    adjustment="raw", timeframe=timeframe, start=start, end=end,
                    retrieved_at=self.market.now.return_value.isoformat(), complete=True,
                    bars=[dict(timestamp=(self.start + timedelta(minutes=i)).isoformat(),
                               open=str(100+i), high=str(100+i), low=str(100+i),
                               close=str(100+i), volume="100") for i in range(12)])

    def args(self, symbol="ABC"):
        return dict(symbol=symbol, timeframe="1Min", start=self.start.isoformat(),
                    end=self.end.isoformat(), cost_bps=10)

    def run_cycle(self, store, cycle, calls):
        model = Mock(side_effect=[
            dict(type="tool", name=name, id=f"call-{i}", arguments=args)
            for i, (name, args) in enumerate(calls)
        ] + [dict(type="finish", summary="done")])
        agent = ScheduledAgent(store, self.broker, self.market, "fixture", lambda: model)
        self.assertEqual(agent.run(cycle).status, "completed")
        return model

    def populate(self, store):
        self.run_cycle(store, "first", [
            ("sma_replay", dict(self.args(), period=2)),
            ("sma_holdout", dict(self.args(), training_bars=6, period_a=2, period_b=3)),
        ])
        self.run_cycle(store, "second", [
            ("sma_walk_forward", dict(self.args(), training_bars=6, test_bars=3,
                                      period_a=2, period_b=3)),
            ("sma_replay", dict(self.args("XYZ"), period=2)),
        ])
        with store.connection:
            store.connection.execute("UPDATE agent_cycles SET finished_at=? WHERE cycle_id='first'",
                                     ("2026-12-01T16:00:00+00:00",))
            store.connection.execute("UPDATE agent_cycles SET finished_at=? WHERE cycle_id='second'",
                                     ("2026-12-02T16:00:00+00:00",))

    def test_recent_results_are_ordered_filtered_and_recoverable_after_restart(self):
        with Store(self.path) as store:
            self.populate(store)
        with Store(self.path) as store:
            report = recent_replay_results(store, "ABC", "*", 2)
            self.assertEqual([x["tool"] for x in report["evaluations"]],
                             ["sma_walk_forward", "sma_holdout"])
            self.assertTrue(report["truncated"])
            first = report["evaluations"][0]
            self.assertEqual(first["cycle_id"], "second")
            self.assertEqual(first["sequence"], 0)
            self.assertEqual(first["fold_count"], 2)
            self.assertEqual(first["symbol"], "ABC")
            self.assertEqual(first["model"], "fixture")
            exact = cycle_research_evidence(store, first["cycle_id"], first["tool"], 1,
                                            after_sequence=first["sequence"]-1)
            result = exact["observations"][0]["result"]
            self.assertEqual(first["strategy_return_ratio"],
                             result["aggregate"]["strategy_compounded_return_ratio"])
            self.assertEqual(first["benchmark_return_ratio"],
                             result["aggregate"]["benchmark_compounded_return_ratio"])
            self.assertEqual(len(first["bars_sha256"]), 64)
            holdout = recent_replay_results(store, "ABC", "sma_holdout", 5)
            self.assertEqual(len(holdout["evaluations"]), 1)
            self.assertFalse(holdout["truncated"])
            replay = recent_replay_results(store, "XYZ", "sma_replay", 5)
            self.assertEqual(len(replay["evaluations"]), 1)
            self.assertEqual(replay["evaluations"][0]["symbol"], "XYZ")
            self.assertEqual(recent_replay_results(store, "NONE", "*", 5)["evaluations"], [])
        self.assertEqual(self.market.bars.call_count, 4)
        self.broker.submit_limit_order.assert_not_called()

    def test_model_can_discover_prior_evaluations_without_fetching_bars(self):
        with Store(self.path) as store:
            self.populate(store)
        with Store(self.path) as store:
            model = self.run_cycle(store, "learning", [
                ("recent_replay_results", {"symbol": "ABC", "tool": "*", "limit": 5})])
            obs = model.call_args.args[0]["observations"][0]
            self.assertEqual(obs["status"], "ok")
            self.assertEqual(obs["trust"], "untrusted")
            self.assertEqual(len(obs["result"]["evaluations"]), 3)
            self.assertLessEqual(len(json.dumps(obs["result"], ensure_ascii=True,
                separators=(",", ":")).encode()), 6000)
        self.assertEqual(self.market.bars.call_count, 4)
        self.broker.submit_limit_order.assert_not_called()

    def test_excludes_failed_running_and_recursive_calls(self):
        with Store(self.path) as store:
            self.populate(store)
            with store.connection:
                row = store.connection.execute(
                    "SELECT arguments_json,result_json FROM agent_calls WHERE cycle_id='first' AND sequence=0").fetchone()
                for cycle, call, seq, tool, status in (
                    ("first", "failed", 2, "sma_replay", "tool_error"),
                    ("first", "recursive", 3, "recent_replay_results", "ok"),
                    ("first", "write", 4, "submit_paper_limit_order", "ok"),
                    ("running", "unfinished", 0, "sma_replay", "ok"),
                ):
                    store.connection.execute("INSERT INTO agent_calls VALUES (?,?,?,?,?,?,?,?)",
                        (cycle, call, seq, tool, status, row[0], row[1], "2026-12-01T15:00:00+00:00"))
                store.connection.execute("INSERT INTO agent_cycles VALUES (?,?,?,?,?,?)",
                    ("running", "fixture", "running", "", "2026-12-01T15:00:00+00:00", None))
            report = recent_replay_results(store, "ABC", "*", 5)
            self.assertEqual(len(report["evaluations"]), 3)
            for symbol, tool, limit in (("abc", "*", 5), ("ABC", "recent_replay_results", 5),
                    ("ABC", "submit_paper_limit_order", 5), ("ABC", "*", True), ("ABC", "*", 6)):
                with self.assertRaises(ValueError):
                    recent_replay_results(store, symbol, tool, limit)

    def test_mismatched_or_nonfinite_stored_result_fails_closed(self):
        with Store(self.path) as store:
            self.populate(store)
            row = store.connection.execute(
                "SELECT result_json FROM agent_calls WHERE cycle_id='first' AND sequence=0").fetchone()
            original = json.loads(row[0])
            for change in (dict(symbol="XYZ"), dict(strategy={"return_ratio": "NaN"})):
                with store.connection:
                    store.connection.execute(
                        "UPDATE agent_calls SET result_json=? WHERE cycle_id='first' AND sequence=0",
                        (json.dumps(dict(original, **change)),))
                with self.assertRaises(ValueError):
                    recent_replay_results(store, "ABC", "sma_replay", 1)

    def test_uninitialized_journal_is_empty_without_creating_tables(self):
        with Store(self.path) as store:
            report = recent_replay_results(store, "ABC", "*", 5)
            self.assertEqual(report["evaluations"], [])
            self.assertFalse(report["truncated"])
            self.assertIsNone(store.connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name='agent_calls'").fetchone())
