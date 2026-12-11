import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from alfred.alpaca import BrokerHTTPError
from alfred.order_journal import OrderJournal, ReconciliationError
from alfred.store import Store
from alfred.config import Settings
from alfred.engine import Engine
from alfred.portfolio import PortfolioMonitor, run_monitored_cycle


class OrderJournalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "journal.db"
        self.identity = hashlib.sha256(b"paper-account").hexdigest()
        self.broker = Mock()
        self.broker.config.mode = "test"
        self.broker.account.return_value = {"id": "paper-account"}
        self.broker.order_by_client_id.return_value = self.order()
        with Store(self.path) as store:
            store.record_portfolio_snapshot("test", "snapshot", self.identity,
                "2026-01-01T00:00:00+00:00", {}, [], [])

    def order(self, **changes):
        return dict(id="broker-1", client_order_id="intent-1", symbol="ABC",
                    side="buy", type="limit", qty="2", limit_price="10",
                    status="partially_filled", filled_qty="1") | changes

    def register(self, journal):
        return journal.register("intent-1", "ABC", "buy", "2", "10")

    def test_restart_and_idempotent_registration(self):
        with Store(self.path) as store:
            journal = OrderJournal(store)
            self.assertTrue(self.register(journal))
            self.assertFalse(self.register(journal))
            with self.assertRaises(ReconciliationError):
                journal.register("intent-1", "ABC", "buy", "3", "10")
        with Store(self.path) as store:
            journal = OrderJournal(store)
            self.assertEqual(journal.history()[0]["status"], "unconfirmed")
            journal.reconcile(self.broker)
            self.assertEqual(journal.history()[0]["filled_qty"], "1")
            self.assertEqual(journal.history()[0]["status"], "partially_filled")
        with Store(self.path) as store:
            journal = OrderJournal(store)
            self.broker.order_by_client_id.return_value = self.order(status="filled", filled_qty="2")
            journal.reconcile(self.broker)
            self.assertEqual(journal.history()[0]["status"], "filled")
            self.broker.order_by_client_id.reset_mock()
            journal.reconcile(self.broker)
            self.broker.order_by_client_id.assert_not_called()
        self.broker.submit_limit_order.assert_not_called()
        self.broker.cancel_order.assert_not_called()

    def test_missing_order_is_never_resubmitted_or_assumed_rejected(self):
        with Store(self.path) as store:
            journal = OrderJournal(store)
            self.register(journal)
            self.broker.order_by_client_id.side_effect = BrokerHTTPError(404)
            with self.assertRaises(ReconciliationError):
                journal.reconcile(self.broker)
            self.assertEqual(journal.history()[0]["status"], "unconfirmed")
            self.broker.submit_limit_order.assert_not_called()

    def test_reject_inconsistent_broker_data_and_regressed_fills(self):
        with Store(self.path) as store:
            journal = OrderJournal(store)
            self.register(journal)
            journal.reconcile(self.broker)
            for changes in ({"client_order_id":"other"}, {"symbol":"OTHER"},
                            {"qty":"3"}, {"limit_price":"11"}, {"id":"different"},
                            {"filled_qty":"0"}, {"status":"filled", "filled_qty":"1"},
                            {"status":"replaced"}, {"filled_qty":"NaN"}):
                with self.subTest(changes=changes):
                    self.broker.order_by_client_id.return_value = self.order(**changes)
                    with self.assertRaises(ReconciliationError):
                        journal.reconcile(self.broker)
                    self.assertEqual(journal.history()[0]["filled_qty"], "1")
            self.broker.submit_limit_order.assert_not_called()

    def test_rejected_order_is_terminal(self):
        with Store(self.path) as store:
            journal = OrderJournal(store)
            self.register(journal)
            self.broker.order_by_client_id.return_value = self.order(status="rejected", filled_qty="0")
            journal.reconcile(self.broker)
            self.assertEqual(journal.history()[0]["status"], "rejected")
            self.broker.order_by_client_id.reset_mock()
            journal.reconcile(self.broker)
            self.broker.order_by_client_id.assert_not_called()

    def test_wrong_account_or_live_broker_fails_before_lookup(self):
        with Store(self.path) as store:
            journal = OrderJournal(store)
            self.register(journal)
            self.broker.account.return_value = {"id":"different"}
            with self.assertRaises(ReconciliationError):
                journal.reconcile(self.broker)
            self.broker.order_by_client_id.assert_not_called()
            self.broker.config.mode = "live"
            with self.assertRaises(ReconciliationError):
                journal.reconcile(self.broker)
            self.broker.order_by_client_id.assert_not_called()

    def test_invalid_intent_and_unbound_account_rejected(self):
        with Store(self.path) as store:
            journal = OrderJournal(store)
            for qty in ("0", "-1", "NaN", "1e1000000"):
                with self.assertRaises(ReconciliationError):
                    journal.register("intent-1", "ABC", "buy", qty, "10")
            self.assertEqual(journal.history(), [])
        with Store(self.path.parent / "unbound.db") as store:
            with self.assertRaises(ReconciliationError):
                self.register(OrderJournal(store))

    def test_duplicate_broker_id_rejected(self):
        with Store(self.path) as store:
            journal = OrderJournal(store)
            self.register(journal)
            journal.reconcile(self.broker)
            journal.register("intent-2", "ABC", "buy", "2", "10")
            self.broker.order_by_client_id.side_effect = lambda cid: self.order(client_order_id=cid)
            with self.assertRaises(ReconciliationError):
                journal.reconcile(self.broker)
            self.assertEqual(journal.history()[1]["status"], "unconfirmed")

    def test_monitored_cycle_records_hold_when_lookup_is_unresolved(self):
        self.broker.account.return_value.update(status="ACTIVE", cash="1000",
            equity="1000", buying_power="1000", trading_blocked=False)
        self.broker.positions.return_value = []
        self.broker.open_orders.return_value = []
        self.broker.order_by_client_id.side_effect = BrokerHTTPError(404)
        with Store(self.path) as store:
            self.register(OrderJournal(store))
            run_monitored_cycle(Engine(Settings.from_env({}), store), "new-cycle",
                                PortfolioMonitor(self.broker, store))
            self.assertEqual(store.history()[0]["action"], "HOLD")
            self.assertIn("reconciliation", store.history()[0]["rationale"])
            self.assertEqual(OrderJournal(store).history()[0]["status"], "unconfirmed")
            self.broker.submit_limit_order.assert_not_called()

    def test_fill_price_evidence_survives_restart_and_tracks_cumulative_quantity(self):
        from alfred.order_history import paper_order_history
        with Store(self.path) as store:
            journal = OrderJournal(store)
            self.register(journal)
            journal.acknowledge("intent-1", self.order(filled_avg_price="9.50"))
            row = paper_order_history(store, 1)["orders"][0]
            self.assertEqual(row["filled_avg_price"], "9.50")
            self.assertEqual(row["filled_notional_usd"], "9.50")
        with Store(self.path) as store:
            journal = OrderJournal(store)
            self.broker.order_by_client_id.return_value = self.order(
                status="filled", filled_qty="2", filled_avg_price="9.75")
            journal.reconcile(self.broker)
            row = paper_order_history(store, 1)["orders"][0]
            self.assertEqual(row["filled_qty"], "2")
            self.assertEqual(row["filled_avg_price"], "9.75")
            self.assertEqual(row["filled_notional_usd"], "19.50")
        with Store(self.path) as store:
            self.assertEqual(paper_order_history(store, 1)["orders"][0]["filled_notional_usd"], "19.50")
        self.broker.submit_limit_order.assert_not_called()

    def test_missing_or_invalid_price_is_not_guessed_or_carried_forward(self):
        from alfred.order_history import paper_order_history
        with Store(self.path) as store:
            journal = OrderJournal(store)
            self.register(journal)
            journal.acknowledge("intent-1", self.order(filled_avg_price="9.50"))
            for raw in (self.order(filled_avg_price="NaN"),
                        self.order(filled_avg_price="10.01"),
                        self.order(status="filled", filled_qty="2")):
                self.broker.order_by_client_id.return_value = raw
                journal.reconcile(self.broker)
                row = paper_order_history(store, 1)["orders"][0]
                self.assertIsNone(row["filled_avg_price"])
                self.assertIsNone(row["filled_notional_usd"])
            self.assertEqual(row["status"], "filled")
            self.assertEqual(row["filled_qty"], "2")

    def test_legacy_intents_do_not_invent_fill_prices(self):
        from alfred.order_history import paper_order_history
        with Store(self.path) as store:
            journal = OrderJournal(store)
            self.register(journal)
            journal.acknowledge("intent-1", self.order())
            with store.connection:
                store.connection.execute("DROP TABLE paper_fill_prices")
            row = paper_order_history(store, 1)["orders"][0]
            self.assertIsNone(row["filled_avg_price"])
            self.assertIsNone(row["filled_notional_usd"])
            self.assertEqual(row["filled_qty"], "1")
