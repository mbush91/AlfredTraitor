import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from alfred.alpaca import AlpacaConfig
from alfred.scheduled_agent import ScheduledAgent
from alfred.store import Store
from alfred.research_memory import cycle_research_evidence


class ResearchMemoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "db"
        self.broker, self.market = Mock(), Mock()
        self.broker.config = self.market.config = AlpacaConfig("test", "key", "secret")

    def run_cycle(self, store, cycle, *responses):
        model = Mock(side_effect=responses)
        agent = ScheduledAgent(store, self.broker, self.market, "fixture", lambda: model)
        self.assertEqual(agent.run(cycle).status, "completed")
        return model

    def call(self, name, args, cid="call-1"):
        return {"type": "tool", "name": name, "arguments": args, "id": cid}

    def finish(self):
        return {"type": "finish", "summary": "done"}

    def test_persisted_evidence_is_available_after_restart_without_network(self):
        self.market.quote.return_value = {"source": "fixture", "ask": "10"}
        with Store(self.path) as store:
            self.run_cycle(store, "old",
                self.call("latest_quote", {"symbol": "ABC"}), self.finish())
        with Store(self.path) as store:
            model = self.run_cycle(store, "new",
                self.call("cycle_research_evidence",
                    {"cycle_id": "old", "tool": "latest_quote", "limit": 3, "after_sequence": -1}),
                self.finish())
            observation = model.call_args.args[0]["observations"][0]
            self.assertEqual(observation["status"], "ok")
            self.assertEqual(observation["trust"], "untrusted")
            report = observation["result"]
            self.assertEqual(report["source"], "agent_journal")
            self.assertFalse(report["truncated"])
            self.assertEqual(report["cycle_id"], "old")
            item = report["observations"][0]
            self.assertEqual(item["call_id"], "call-1")
            self.assertEqual(item["arguments"], {"symbol": "ABC"})
            self.assertEqual(item["result"], {"source": "fixture", "ask": "10"})
            self.assertEqual(item["model"], "fixture")
        self.market.quote.assert_called_once_with(symbol="ABC")
        self.broker.submit_limit_order.assert_not_called()

    def test_only_successful_research_from_terminal_cycles(self):
        self.market.quote.return_value = {"ask": "10"}
        with Store(self.path) as store:
            self.run_cycle(store, "old",
                self.call("latest_quote", {"symbol": "ABC"}), self.finish())
            with store.connection:
                for cycle, cid, seq, tool, status in (
                    ("old", "bad", 1, "latest_quote", "tool_error"),
                    ("old", "write", 2, "submit_paper_limit_order", "ok"),
                    ("old", "memory", 3, "cycle_research_evidence", "ok"),
                    ("old", "portfolio", 4, "portfolio_snapshot", "ok"),
                    ("running", "quote", 0, "latest_quote", "ok"),
                ):
                    store.connection.execute(
                        "INSERT INTO agent_calls VALUES (?,?,?,?,?,?,?,?)",
                        (cycle, cid, seq, tool, status, "{}", '{"private":"excluded"}',
                         "2026-01-01T00:00:00+00:00"))
                store.connection.execute("INSERT INTO agent_cycles VALUES (?,?,?,?,?,?)",
                    ("running", "fixture", "running", "", "2026-01-01", None))
            report = cycle_research_evidence(store, "old", "*", 5)
            self.assertEqual([x["call_id"] for x in report["observations"]], ["call-1"])
            self.assertEqual(cycle_research_evidence(store, "running", "*", 5)["observations"], [])
            for tool in ("submit_paper_limit_order", "portfolio_snapshot", "cycle_research_evidence"):
                with self.assertRaises(ValueError):
                    cycle_research_evidence(store, "old", tool, 5)

    def test_bound_and_explicitly_omit_oversized_payload(self):
        self.market.quote.side_effect = [{"text": "x" * 7000}, {"ask": "10"}]
        with Store(self.path) as store:
            self.run_cycle(store, "old", self.call("latest_quote", {"symbol": "ABC"}),
                self.call("latest_quote", {"symbol": "XYZ"}, "call-2"), self.finish())
            report = cycle_research_evidence(store, "old", "*", 5)
            self.assertTrue(report["truncated"])
            self.assertTrue(report["observations"][0]["result_omitted"])
            self.assertIsNone(report["observations"][0]["result"])
            self.assertEqual(report["observations"][1]["result"], {"ask": "10"})
            self.assertLessEqual(len(json.dumps(report, ensure_ascii=True,
                separators=(",", ":")).encode()), 6000)
            self.assertTrue(cycle_research_evidence(store, "old", "*", 1)["truncated"])
            for limit in (0, 6, True):
                with self.assertRaises(ValueError):
                    cycle_research_evidence(store, "old", "*", limit)

    def test_corrupt_json_fails_closed(self):
        self.market.quote.return_value = {"ask": "10"}
        with Store(self.path) as store:
            self.run_cycle(store, "old",
                self.call("latest_quote", {"symbol": "ABC"}), self.finish())
            with store.connection:
                store.connection.execute("UPDATE agent_calls SET result_json='NaN'")
            with self.assertRaises(ValueError):
                cycle_research_evidence(store, "old", "*", 1)

    def test_cursor_retrieves_later_calls_in_sequence_without_duplicates(self):
        self.market.quote.return_value = {"ask": "10"}
        with Store(self.path) as store:
            self.run_cycle(store, "old", *[
                self.call("latest_quote", {"symbol": "ABC"}, "q-" + str(i))
                for i in range(5)], self.finish())
            first = cycle_research_evidence(store, "old", "*", 2, after_sequence=-1)
            self.assertEqual([i["sequence"] for i in first["observations"]], [0, 1])
            self.assertEqual(first["next_after_sequence"], 1)
            self.assertTrue(first["truncated"])
            second = cycle_research_evidence(store, "old", "*", 2, after_sequence=1)
            self.assertEqual([i["sequence"] for i in second["observations"]], [2, 3])
            self.assertEqual(second["next_after_sequence"], 3)
            last = cycle_research_evidence(store, "old", "*", 2, after_sequence=3)
            self.assertEqual([i["sequence"] for i in last["observations"]], [4])
            self.assertIsNone(last["next_after_sequence"])
            self.assertFalse(last["truncated"])
            empty = cycle_research_evidence(store, "old", "*", 2, after_sequence=4)
            self.assertEqual(empty["observations"], [])
            self.assertIsNone(empty["next_after_sequence"])
            for invalid in (-2, True, 1.5, 1000001):
                with self.assertRaises(ValueError):
                    cycle_research_evidence(store, "old", "*", 2, after_sequence=invalid)

    def test_byte_limit_defers_recoverable_results_to_next_page(self):
        self.market.quote.side_effect = [{"text": "a" * 3300}, {"text": "b" * 3300}]
        with Store(self.path) as store:
            self.run_cycle(store, "old", self.call("latest_quote", {"symbol": "ABC"}),
                self.call("latest_quote", {"symbol": "XYZ"}, "call-2"), self.finish())
            first = cycle_research_evidence(store, "old", "*", 5, after_sequence=-1)
            self.assertEqual(len(first["observations"]), 1)
            self.assertFalse(first["observations"][0]["result_omitted"])
            self.assertEqual(first["next_after_sequence"], 0)
            self.assertTrue(first["truncated"])
            model = self.run_cycle(store, "new",
                self.call("cycle_research_evidence", {"cycle_id": "old", "tool": "*",
                    "limit": 5, "after_sequence": first["next_after_sequence"]}),
                self.finish())
            observation = model.call_args.args[0]["observations"][0]
            self.assertEqual(observation["status"], "ok")
            second = observation["result"]
            self.assertEqual(second["observations"][0]["result"], {"text": "b" * 3300})
            self.assertIsNone(second["next_after_sequence"])
            self.assertFalse(second["truncated"])
            self.assertLessEqual(len(json.dumps(first, ensure_ascii=True,
                separators=(",", ":")).encode()), 6000)
