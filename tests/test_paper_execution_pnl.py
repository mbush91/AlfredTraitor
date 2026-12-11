import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

from alfred.alpaca import AlpacaConfig
from alfred import order_history
from alfred.order_journal import OrderJournal
from alfred.scheduled_agent import ScheduledAgent
from alfred.store import Store


class PaperExecutionPnLTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "db"
        self.broker, self.market = Mock(), Mock()
        self.broker.config = self.market.config = AlpacaConfig("test", "key", "secret")

    def bind(self, store):
        store.record_portfolio_snapshot("test", "snapshot", "account-hash",
            "2026-12-01T00:00:00+00:00", {"equity": "1000"}, [], [])
        return OrderJournal(store)

    def order(self, journal, cid, side, qty, avg, *, symbol="ABC",
              status="filled", filled=None):
        limit = "1000" if side == "buy" else "1"
        journal.register(cid, symbol, side, qty, limit)
        if status == "unconfirmed":
            return
        journal.acknowledge(cid, dict(id="broker-" + cid, client_order_id=cid,
            symbol=symbol, side=side, type="limit", qty=qty, limit_price=limit,
            status=status, filled_qty=qty if filled is None else filled,
            filled_avg_price=avg))

    def report(self, store, symbol="ABC", limit=100):
        return order_history.paper_execution_pnl(store, symbol, limit)

    def test_balanced_terminal_orders_compute_gross_difference_without_double_count(self):
        with Store(self.path) as store:
            journal = self.bind(store)
            self.order(journal, "buy1", "buy", "2", "10.25")
            self.order(journal, "buy2", "buy", "2", "11.50", status="canceled", filled="1")
            self.order(journal, "sell1", "sell", "3", "12")
            self.order(journal, "foreign-symbol", "buy", "1", None, symbol="XYZ")
        with Store(self.path) as store:
            report = self.report(store)
            self.assertEqual(report["status"], "balanced_owned_fills")
            self.assertEqual(report["order_count"], 3)
            self.assertEqual(Decimal(report["bought_qty"]), Decimal("3"))
            self.assertEqual(Decimal(report["sold_qty"]), Decimal("3"))
            self.assertEqual(Decimal(report["buy_notional_usd"]), Decimal("32"))
            self.assertEqual(Decimal(report["sell_notional_usd"]), Decimal("36"))
            self.assertEqual(Decimal(report["closed_cohort_gross_pnl_usd"]), Decimal("4"))
            self.assertFalse(report["account_cost_basis_verified"])
            self.assertFalse(report["fees_included"])
            self.assertFalse(report["broker_refreshed"])
            self.assertNotIn("account-hash", str(report))
            self.assertNotIn("broker-buy1", str(report))

    def test_open_inventory_and_missing_price_withhold_profit(self):
        with Store(self.path) as store:
            journal = self.bind(store)
            self.order(journal, "buy", "buy", "3", "10")
            self.order(journal, "sell", "sell", "1", "12")
            report = self.report(store)
            self.assertEqual(report["status"], "unbalanced_owned_fills")
            self.assertIsNone(report["closed_cohort_gross_pnl_usd"])
            self.order(journal, "sell2", "sell", "2", None)
            report = self.report(store)
            self.assertEqual(report["status"], "missing_fill_prices")
            self.assertEqual(report["missing_price_count"], 1)
            self.assertIsNone(report["sell_notional_usd"])
            self.assertIsNone(report["closed_cohort_gross_pnl_usd"])

    def test_unresolved_and_truncated_history_never_reports_profit(self):
        with Store(self.path) as store:
            journal = self.bind(store)
            self.order(journal, "buy", "buy", "1", "10")
            self.order(journal, "sell", "sell", "1", "12")
            report = self.report(store, limit=1)
            self.assertEqual(report["status"], "history_limit_exceeded")
            self.assertTrue(report["truncated"])
            self.assertIsNone(report["bought_qty"])
            self.assertIsNone(report["closed_cohort_gross_pnl_usd"])
            self.order(journal, "pending", "buy", "1", None, status="unconfirmed")
            report = self.report(store)
            self.assertEqual(report["status"], "unresolved_orders")
            self.assertIsNone(report["closed_cohort_gross_pnl_usd"])

    def test_empty_invalid_and_corrupt_evidence(self):
        with Store(self.path) as store:
            self.assertEqual(self.report(store)["status"], "no_fills")
            self.assertIsNone(store.connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name='paper_order_intents'").fetchone())
            for symbol, limit in (("abc", 10), ("ABC", True), ("ABC", 101), ("ABC", 0)):
                with self.assertRaises(order_history.OrderHistoryError):
                    self.report(store, symbol, limit)
            journal = self.bind(store)
            self.order(journal, "buy", "buy", "1", "10")
            with store.connection:
                store.connection.execute("UPDATE paper_fill_prices SET filled_qty='2'")
            with self.assertRaises(order_history.OrderHistoryError):
                self.report(store)

    def test_agent_can_read_without_broker_requests(self):
        with Store(self.path) as store:
            journal = self.bind(store)
            self.order(journal, "buy", "buy", "1", "10")
            self.order(journal, "sell", "sell", "1", "8")
            model = Mock(side_effect=[
                dict(type="tool", id="pnl", name="paper_execution_pnl",
                     arguments=dict(symbol="ABC", limit=100)),
                dict(type="finish", summary="done")])
            agent = ScheduledAgent(store, self.broker, self.market, "fixture", lambda: model)
            self.assertEqual(agent.run("pnl-cycle").status, "completed")
            obs = model.call_args.args[0]["observations"][0]
            self.assertEqual(obs["status"], "ok")
            self.assertEqual(obs["trust"], "untrusted")
            self.assertEqual(Decimal(obs["result"]["closed_cohort_gross_pnl_usd"]), Decimal("-2"))
        self.broker.account.assert_not_called()
        self.broker.submit_limit_order.assert_not_called()
        self.market.bars.assert_not_called()
