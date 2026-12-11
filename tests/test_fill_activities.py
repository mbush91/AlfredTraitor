import hashlib
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

from alfred.alpaca import AlpacaClient, AlpacaConfig
from alfred import fill_activities
from alfred.order_journal import OrderJournal
from alfred.scheduled_agent import ScheduledAgent
from alfred.store import Store


class FillActivityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "db"
        self.broker, self.market = Mock(), Mock()
        self.broker.config = self.market.config = AlpacaConfig("test", "key", "secret")
        self.broker.account.return_value = {"id": "paper-account"}
        self.now = datetime(2026, 12, 3, tzinfo=timezone.utc)
        self.after = "2026-12-01T00:00:00Z"
        self.until = "2026-12-02T00:00:00Z"

    def seed(self, store):
        store.record_portfolio_snapshot("test", "snapshot",
            hashlib.sha256(b"paper-account").hexdigest(), self.after, {}, [], [])
        journal = OrderJournal(store)
        journal.register("owned", "ABC", "buy", "3", "12")
        journal.acknowledge("owned", dict(id="broker-owned", client_order_id="owned",
            symbol="ABC", side="buy", type="limit", qty="3", limit_price="12",
            status="filled", filled_qty="3", filled_avg_price="10"))

    def activity(self, **changes):
        return dict(activity_type="FILL", id="20261201::fill-1", order_id="broker-owned",
            symbol="ABC", side="buy", type="partial_fill", qty="1", price="9",
            cum_qty="1", leaves_qty="2", transaction_time="2026-12-01T15:00:00.123456789Z") | changes

    def read(self, store, limit=20):
        return fill_activities.paper_fill_activities(store, self.broker, self.after,
                                                   self.until, limit, now=self.now)

    def test_adapter_uses_fixed_paper_get_and_bounded_parameters(self):
        transport = Mock(return_value=[])
        client = AlpacaClient(self.broker.config, transport)
        client.fill_activities(self.after, self.until, 20)
        method, url, headers, body = transport.call_args.args
        self.assertEqual(method, "GET")
        self.assertEqual(urlsplit(url).netloc, "paper-api.alpaca.markets")
        self.assertEqual(urlsplit(url).path, "/v2/account/activities/FILL")
        self.assertEqual(parse_qs(urlsplit(url).query), dict(after=[self.after],
            until=[self.until], direction=["asc"], page_size=["20"]))
        self.assertIsNone(body)
        for args in ((self.after, self.until, True), (self.after, self.until, 21),
                     ("bad", self.until, 20), (self.until, self.after, 20)):
            with self.assertRaises(ValueError):
                client.fill_activities(*args)
        with self.assertRaises(ValueError):
            AlpacaClient(AlpacaConfig("live", "key", "secret"), transport).fill_activities(
                self.after, self.until, 20)
        self.assertEqual(transport.call_count, 1)

    def test_individual_owned_fills_preserve_time_price_and_identity(self):
        with Store(self.path) as store:
            self.seed(store)
            self.broker.fill_activities.return_value = [
                self.activity(),
                self.activity(id="foreign", order_id="other", symbol="XYZ"),
                self.activity(id="fill-2", type="fill", qty="2", price="10.5",
                    cum_qty="3", leaves_qty="0", transaction_time="2026-12-01T15:01:00Z"),
            ]
            report = self.read(store)
            self.assertEqual(report["source"], "alpaca_fill_activities")
            self.assertEqual(report["unmatched_activity_count"], 1)
            self.assertFalse(report["possibly_truncated"])
            self.assertFalse(report["account_history_complete"])
            self.assertEqual([x["qty"] for x in report["fills"]], ["1", "2"])
            self.assertEqual([x["price"] for x in report["fills"]], ["9", "10.5"])
            self.assertEqual(report["fills"][0]["transaction_time"],
                             "2026-12-01T15:00:00.123456789Z")
            self.assertEqual(report["fills"][0]["client_order_id"], "owned")
            self.assertEqual(len(report["fills"][0]["activity_sha256"]), 64)
            self.assertNotIn("broker-owned", str(report))
            self.assertNotIn("paper-account", str(report))
            self.assertNotIn("XYZ", str(report))
            self.broker.fill_activities.assert_called_once_with(self.after, self.until, 20)

    def test_full_page_is_incomplete_and_bad_evidence_rejected(self):
        with Store(self.path) as store:
            self.seed(store)
            self.broker.fill_activities.return_value = [self.activity()]
            self.assertTrue(self.read(store, 1)["possibly_truncated"])
            for rows in ([self.activity(price="12.01")], [self.activity(qty="0")],
                         [self.activity(side="sell")], [self.activity(cum_qty="4")],
                         [self.activity(transaction_time="2026-12-04T00:00:00Z")],
                         [self.activity(), self.activity()], [dict(id="bad")]):
                with self.subTest(rows=rows), self.assertRaises(ValueError):
                    self.broker.fill_activities.return_value = rows
                    self.read(store)
            self.broker.account.return_value = {"id": "different"}
            self.broker.fill_activities.reset_mock()
            with self.assertRaises(ValueError):
                self.read(store)
            self.broker.fill_activities.assert_not_called()

    def test_agent_journals_owned_execution_evidence(self):
        with Store(self.path) as store:
            self.seed(store)
            self.broker.fill_activities.return_value = [self.activity()]
            model = Mock(side_effect=[
                dict(type="tool", name="paper_fill_activities", id="fills",
                     arguments=dict(after=self.after, until=self.until, limit=20)),
                dict(type="finish", summary="done")])
            agent = ScheduledAgent(store, self.broker, self.market, "fixture", lambda: model,
                                   now=lambda: self.now)
            self.assertEqual(agent.run("fill-cycle").status, "completed")
            obs = model.call_args.args[0]["observations"][0]
            self.assertEqual(obs["status"], "ok")
            self.assertEqual(obs["trust"], "untrusted")
            self.assertEqual(obs["result"]["fills"][0]["client_order_id"], "owned")
            self.assertEqual(store.connection.execute(
                "SELECT status FROM agent_calls WHERE cycle_id='fill-cycle' AND call_id='fills'"
                ).fetchone()[0], "ok")
        self.broker.submit_limit_order.assert_not_called()
        self.broker.cancel_order.assert_not_called()
