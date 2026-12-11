import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from alfred.alpaca import AlpacaConfig
from alfred import research_memory
from alfred.scheduled_agent import ScheduledAgent
from alfred.store import Store


class SymbolMemoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "db"
        self.broker, self.market = Mock(), Mock()
        self.broker.config = self.market.config = AlpacaConfig("test", "key", "secret")

    def seed(self, store):
        agent = ScheduledAgent(store, self.broker, self.market, "fixture", lambda: Mock())
        # Initialize the normal runtime journal without provider calls.
        model = Mock(return_value=dict(type="finish", summary="done"))
        agent = ScheduledAgent(store, self.broker, self.market, "fixture", lambda: model)
        agent.run("seed")
        with store.connection:
            for cycle, finished, status in (
                ("older", "2026-12-01T16:00:00+00:00", "completed"),
                ("newer", "2026-12-02T16:00:00+00:00", "completed"),
                ("running", None, "running"),
            ):
                store.connection.execute("INSERT INTO agent_cycles VALUES (?,?,?,?,?,?)",
                    (cycle, "fixture", status, "", "2026-12-01T15:00:00+00:00", finished))
            for cycle, seq, tool, symbol, status in (
                ("older", 0, "latest_quote", "ABC", "ok"),
                ("newer", 0, "historical_bars", "ABC", "ok"),
                ("newer", 1, "technical_indicators", "ABC", "ok"),
                ("newer", 2, "latest_quote", "XYZ", "ok"),
                ("newer", 3, "submit_paper_limit_order", "ABC", "ok"),
                ("newer", 4, "recent_symbol_research", "ABC", "ok"),
                ("newer", 5, "latest_quote", "ABC", "tool_error"),
                ("running", 0, "latest_quote", "ABC", "ok"),
            ):
                store.connection.execute("INSERT INTO agent_calls VALUES (?,?,?,?,?,?,?,?)",
                    (cycle, f"c{seq}", seq, tool, status, json.dumps({"symbol": symbol}),
                     json.dumps({"secret_fixture": "not returned by discovery"}),
                     "2026-12-01T15:30:00+00:00"))

    def test_discovery_is_filtered_ordered_and_metadata_only(self):
        with Store(self.path) as store:
            self.seed(store)
        with Store(self.path) as store:
            result = research_memory.recent_symbol_research(store, "ABC", "*", 2)
            self.assertEqual([r["tool"] for r in result["observations"]],
                             ["technical_indicators", "historical_bars"])
            self.assertTrue(result["truncated"])
            self.assertEqual(result["observations"][0]["sequence"], 1)
            self.assertEqual(result["observations"][0]["cycle_id"], "newer")
            self.assertNotIn("secret_fixture", json.dumps(result))
            exact = research_memory.cycle_research_evidence(store, "newer",
                "technical_indicators", 1, after_sequence=0)
            self.assertEqual(exact["observations"][0]["call_id"], result["observations"][0]["call_id"])
            filtered = research_memory.recent_symbol_research(store, "ABC", "latest_quote", 5)
            self.assertEqual([r["cycle_id"] for r in filtered["observations"]], ["older"])
            self.assertFalse(filtered["truncated"])
            self.assertEqual(research_memory.recent_symbol_research(store, "NONE", "*", 5)["observations"], [])
            for args in (("abc", "*", 5), ("ABC", "submit_paper_limit_order", 5),
                         ("ABC", "recent_symbol_research", 5), ("ABC", "*", True),
                         ("ABC", "*", 6)):
                with self.assertRaises(ValueError):
                    research_memory.recent_symbol_research(store, *args)

    def test_registered_tool_is_read_only_and_untrusted(self):
        with Store(self.path) as store:
            self.seed(store)
            model = Mock(side_effect=[
                dict(type="tool", name="recent_symbol_research", id="find",
                     arguments=dict(symbol="ABC", tool="*", limit=5)),
                dict(type="finish", summary="done")])
            agent = ScheduledAgent(store, self.broker, self.market, "fixture", lambda: model)
            self.assertEqual(agent.run("reader").status, "completed")
            observation = model.call_args.args[0]["observations"][0]
            self.assertEqual(observation["status"], "ok")
            self.assertEqual(observation["trust"], "untrusted")
            self.assertEqual(len(observation["result"]["observations"]), 3)
        self.market.bars.assert_not_called()
        self.broker.submit_limit_order.assert_not_called()

    def test_empty_store_and_bounded_metadata(self):
        with Store(self.path) as store:
            result = research_memory.recent_symbol_research(store, "ABC", "*", 5)
            self.assertEqual(result["observations"], [])
            self.assertFalse(result["truncated"])
            self.assertIsNone(store.connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name='agent_calls'").fetchone())
            self.seed(store)
            with store.connection:
                store.connection.execute("UPDATE agent_cycles SET model=? WHERE cycle_id='newer'",
                                         ("x" * 7000,))
            with self.assertRaises(ValueError):
                research_memory.recent_symbol_research(store, "ABC", "*", 5)
