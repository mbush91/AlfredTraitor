import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock

from alfred.alpaca import AlpacaConfig
from alfred.scheduled_agent import ScheduledAgent
from alfred.store import Store


class SecResearchTests(unittest.TestCase):
    def setUp(self):
        from alfred.sec_research import SecResearch
        self.now = datetime(2026, 12, 2, 15, tzinfo=timezone.utc)
        self.transport = Mock()
        self.sec = SecResearch("AlfredTraitor ops@example.com",
                               transport=self.transport, now=lambda: self.now)
        self.mapping = {"0": {"ticker": "ABC", "cik_str": 123, "title": "Alpha"}}
        self.submissions = {"cik": "0000000123", "tickers": ["ABC"], "filings": {
            "recent": {
                "form": ["10-Q", "8-K", "4"],
                "filingDate": ["2026-11-10", "2026-11-01", "2026-10-01"],
                "reportDate": ["2026-09-30", "2026-11-01", ""],
                "acceptanceDateTime": ["2026-11-10T15:00:00Z", "2026-11-01T16:00:00Z", "2026-10-01T15:00:00Z"],
                "accessionNumber": ["0000000123-26-000003", "0000000123-26-000002", "0000000123-26-000001"],
                "primaryDocument": ["quarter.htm", "event.htm", "ownership.xml"]
            }}}

    def test_source_metadata_and_limit(self):
        self.transport.side_effect = [self.mapping, self.submissions]
        result = self.sec.recent_filings("ABC", 1)
        self.assertEqual(result["source"], "sec_edgar")
        self.assertEqual(result["symbol"], "ABC")
        self.assertEqual(result["cik"], "0000000123")
        self.assertEqual(result["retrieved_at"], self.now.isoformat())
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["filings"]), 1)
        filing = result["filings"][0]
        self.assertEqual(filing["form"], "10-Q")
        self.assertEqual(filing["accepted_at"], "2026-11-10T15:00:00Z")
        self.assertEqual(filing["url"], "https://www.sec.gov/Archives/edgar/data/123/000000012326000003/quarter.htm")
        self.assertEqual([c.args[0] for c in self.transport.call_args_list],
            ["https://www.sec.gov/files/company_tickers.json",
             "https://data.sec.gov/submissions/CIK0000000123.json"])
        for call in self.transport.call_args_list:
            self.assertEqual(call.args[1]["User-Agent"], "AlfredTraitor ops@example.com")
            self.assertNotIn("Authorization", call.args[1])
        self.assertNotIn("ops@example.com", str(result))

    def test_invalid_requests_do_not_access_network(self):
        from alfred.sec_research import SecError, SecResearch
        for symbol, limit in (("../ABC", 1), ("ABC", 0), ("ABC", 9), ("ABC", True)):
            with self.assertRaises(SecError):
                self.sec.recent_filings(symbol, limit)
        self.transport.assert_not_called()
        for agent in ("", "AlfredTraitor", "AlfredTraitor ops@example.com\n"):
            with self.assertRaises(ValueError):
                SecResearch(agent)

    def test_untrusted_malformed_or_future_metadata_fails_closed(self):
        from alfred.sec_research import SecError
        import copy
        for key, value in (("primaryDocument", "../unsafe"),
                           ("acceptanceDateTime", "2027-01-01T00:00:00Z"),
                           ("accessionNumber", "invalid")):
            data = copy.deepcopy(self.submissions)
            data["filings"]["recent"][key][0] = value
            self.transport.side_effect = [self.mapping, data]
            with self.assertRaises(SecError):
                self.sec.recent_filings("ABC", 2)
        self.transport.side_effect = [self.mapping, dict(self.submissions, cik="999")]
        with self.assertRaises(SecError):
            self.sec.recent_filings("ABC", 2)

    def test_optional_tool_is_journaled_and_read_only(self):
        with tempfile.TemporaryDirectory() as tmp, Store(Path(tmp)/"db") as store:
            broker, market = Mock(), Mock()
            broker.config = market.config = AlpacaConfig("test", "key", "secret")
            self.transport.side_effect = [self.mapping, self.submissions]
            model = Mock(side_effect=[
                {"type":"tool", "id":"filings", "name":"recent_sec_filings",
                 "arguments":{"symbol":"ABC","limit":2}},
                {"type":"finish","summary":"Reviewed filings"}])
            agent = ScheduledAgent(store, broker, market, "fixture", lambda:model,
                                   sec=self.sec)
            self.assertEqual(agent.run("one").status, "completed")
            observation = model.call_args.args[0]["observations"][0]
            self.assertEqual(observation["trust"], "untrusted")
            self.assertEqual(observation["status"], "ok")
            self.assertEqual(len(observation["result"]["filings"]), 2)
            self.assertEqual(store.connection.execute(
                "SELECT status FROM agent_calls WHERE call_id='filings'").fetchone()[0], "ok")
            disabled = ScheduledAgent(store, broker, market, "fixture", lambda:model)
            self.assertNotIn("recent_sec_filings", disabled.registry.snapshot())
            broker.submit_limit_order.assert_not_called()
