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

    def test_ledger_deduplicates_overlapping_reads_and_survives_restart(self):
        with Store(self.path) as store:
            self.seed(store)
            self.broker.fill_activities.return_value = [self.activity()]
            first = self.read(store)
            second = self.read(store)
            self.assertEqual(first["ledger_inserted_count"], 1)
            self.assertEqual(second["ledger_inserted_count"], 0)
            self.assertEqual(second["ledger_duplicate_count"], 1)
        with Store(self.path) as store:
            report = fill_activities.read_fill_ledger(store, "ABC", 10)
            self.assertEqual(len(report["fills"]), 1)
            self.assertEqual(report["fills"][0]["activity_sha256"],
                             first["fills"][0]["activity_sha256"])
            self.assertEqual(report["fills"][0]["price"], "9")
            self.assertFalse(report["account_history_complete"])
            self.assertFalse(report["truncated"])
            self.assertEqual(len(report["coverage_observations"]), 1)
            self.assertEqual(report["coverage_observations"][0]["provider_activity_count"], 1)
            self.assertFalse(report["coverage_observations"][0]["page_saturated"])
            self.assertEqual(report["coverage_observations"][0]["after"], self.after)
            self.assertNotIn("paper-account", str(report))
            self.assertNotIn("broker-owned", str(report))
        self.assertEqual(self.broker.fill_activities.call_count, 2)

    def test_conflicting_activity_is_rejected_atomically(self):
        with Store(self.path) as store:
            self.seed(store)
            self.broker.fill_activities.return_value = [self.activity()]
            self.read(store)
            self.broker.fill_activities.return_value = [
                self.activity(id="new", type="fill", qty="2", price="10.5",
                              cum_qty="3", leaves_qty="0",
                              transaction_time="2026-12-01T14:59:00Z"),
                self.activity(price="9.50"),
            ]
            with self.assertRaises(ValueError):
                self.read(store)
            report = fill_activities.read_fill_ledger(store, "ABC", 10)
            self.assertEqual(len(report["fills"]), 1)
            self.assertEqual(report["fills"][0]["price"], "9")
            self.assertEqual(len(report["coverage_observations"]), 1)

    def test_ledger_records_saturated_and_unmatched_pages_without_claiming_coverage(self):
        with Store(self.path) as store:
            self.seed(store)
            self.broker.fill_activities.return_value = [self.activity()]
            self.read(store, 1)
            self.broker.fill_activities.return_value = [
                self.activity(), self.activity(id="foreign", order_id="other", symbol="XYZ"),
                self.activity(id="second", type="fill", qty="2", price="10.5",
                              cum_qty="3", leaves_qty="0",
                              transaction_time="2026-12-01T15:01:00Z"),
            ]
            self.read(store, 20)
            report = fill_activities.read_fill_ledger(store, "ABC", 1)
            self.assertTrue(report["truncated"])
            self.assertEqual(len(report["fills"]), 1)
            self.assertEqual(report["fills"][0]["qty"], "2")
            observations = report["coverage_observations"]
            self.assertEqual(len(observations), 2)
            self.assertTrue(any(x["page_saturated"] for x in observations))
            self.assertTrue(any(x["unmatched_activity_count"] == 1 for x in observations))
            self.assertFalse(report["account_history_complete"])
            self.assertEqual(fill_activities.read_fill_ledger(store, "XYZ", 10)["fills"], [])

    def test_ledger_empty_read_only_and_agent_tool(self):
        with Store(self.path) as store:
            report = fill_activities.read_fill_ledger(store, "ABC", 10)
            self.assertEqual(report["fills"], [])
            self.assertIsNone(store.connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name='paper_execution_ledger'").fetchone())
            for symbol, limit in (("abc", 10), ("ABC", True), ("ABC", 0), ("ABC", 11)):
                with self.assertRaises(ValueError):
                    fill_activities.read_fill_ledger(store, symbol, limit)
            self.seed(store)
            self.broker.fill_activities.return_value = [self.activity()]
            self.read(store)
            self.broker.reset_mock()
            model = Mock(side_effect=[
                dict(type="tool", name="read_fill_ledger", id="ledger",
                     arguments=dict(symbol="ABC", limit=10)),
                dict(type="finish", summary="done")])
            agent = ScheduledAgent(store, self.broker, self.market, "fixture", lambda: model)
            self.assertEqual(agent.run("ledger-reader").status, "completed")
            obs = model.call_args.args[0]["observations"][0]
            self.assertEqual(obs["status"], "ok")
            self.assertEqual(obs["trust"], "untrusted")
            self.assertEqual(len(obs["result"]["fills"]), 1)
        self.broker.account.assert_not_called()
        self.broker.fill_activities.assert_not_called()
        self.broker.submit_limit_order.assert_not_called()

    def test_full_page_persists_even_when_agent_report_omits_fills(self):
        with Store(self.path) as store:
            self.seed(store)
            journal = OrderJournal(store)
            rows = []
            for i in range(20):
                cid = "long-client-order-identifier-" + str(i).zfill(2)
                oid = "broker-" + str(i)
                journal.register(cid, "ABC", "buy", "1", "12")
                journal.acknowledge(cid, dict(id=oid, client_order_id=cid,
                    symbol="ABC", side="buy", type="limit", qty="1", limit_price="12",
                    status="filled", filled_qty="1", filled_avg_price="10"))
                rows.append(self.activity(id="activity-" + str(i), order_id=oid,
                    type="fill", qty="1", price="10", cum_qty="1", leaves_qty="0"))
            self.broker.fill_activities.return_value = rows
            report = self.read(store)
            self.assertEqual(report["ledger_inserted_count"], 20)
            self.assertGreater(report["omitted_owned_count"], 0)
            self.assertEqual(store.connection.execute(
                "SELECT count(*) FROM paper_execution_ledger").fetchone()[0], 20)
            self.assertTrue(report["possibly_truncated"])

    def test_empty_page_before_first_order_preserves_coverage(self):
        with Store(self.path) as store:
            store.record_portfolio_snapshot("test", "snapshot",
                hashlib.sha256(b"paper-account").hexdigest(), self.after, {}, [], [])
            self.broker.fill_activities.return_value = []
            self.read(store)
            report = fill_activities.read_fill_ledger(store, "ABC", 10)
            self.assertEqual(report["fills"], [])
            self.assertEqual(report["coverage_observations"][0]["provider_activity_count"], 0)
            self.assertFalse(report["account_history_complete"])
