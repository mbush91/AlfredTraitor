import hashlib
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

from alfred.alpaca import AlpacaConfig
from alfred import fill_activities
from alfred.order_journal import OrderJournal
from alfred.scheduled_agent import ScheduledAgent
from alfred.store import Store


class PaperFIFOTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "db"
        self.broker, self.market = Mock(), Mock()
        self.broker.config = self.market.config = AlpacaConfig("test", "key", "secret")
        self.broker.account.return_value = {"id": "paper-account"}
        self.now = datetime(2026, 12, 3, tzinfo=timezone.utc)

    def seed(self, store):
        store.record_portfolio_snapshot("test", "snapshot",
            hashlib.sha256(b"paper-account").hexdigest(), "2026-12-01T00:00:00Z", {}, [], [])
        return OrderJournal(store)

    def order(self, journal, cid, side, qty, avg, status="filled", filled=None):
        limit = "1000" if side == "buy" else "1"
        journal.register(cid, "ABC", side, qty, limit)
        if status != "unconfirmed":
            journal.acknowledge(cid, dict(id="broker-" + cid, client_order_id=cid,
                symbol="ABC", side=side, type="limit", qty=qty, limit_price=limit,
                status=status, filled_qty=qty if filled is None else filled,
                filled_avg_price=avg))

    def fill(self, cid, side, qty, price, cum, leaves, minute, aid=None):
        return dict(activity_type="FILL", id=aid or cid, order_id="broker-" + cid,
            symbol="ABC", side=side, type="fill" if leaves == "0" else "partial_fill",
            qty=qty, price=price, cum_qty=cum, leaves_qty=leaves,
            transaction_time=f"2026-12-01T15:{minute}:00Z")

    def collect(self, store, rows):
        self.broker.fill_activities.return_value = rows
        fill_activities.paper_fill_activities(store, self.broker, "2026-12-01T00:00:00Z",
            "2026-12-02T00:00:00Z", 20, now=self.now)

    def report(self, store, limit=100):
        return fill_activities.paper_fifo_pnl(store, "ABC", limit)

    def test_fifo_matches_partial_lots_and_retains_open_basis(self):
        with Store(self.path) as store:
            journal = self.seed(store)
            self.order(journal, "b1", "buy", "3", "10")
            self.order(journal, "b2", "buy", "2", "12")
            self.order(journal, "s1", "sell", "4", "15")
            rows = [self.fill("b1", "buy", "1", "9", "1", "2", "00", "b1a"),
                    self.fill("b1", "buy", "2", "10.5", "3", "0", "01", "b1b"),
                    self.fill("b2", "buy", "2", "12", "2", "0", "02"),
                    self.fill("s1", "sell", "4", "15", "4", "0", "03")]
            self.collect(store, rows[::-1])
            self.collect(store, rows)
        with Store(self.path) as store:
            report = self.report(store)
            self.assertEqual(report["status"], "owned_fifo_calculated")
            for key, value in (("matched_qty", "4"), ("remaining_qty", "1"),
                               ("remaining_cost_basis_usd", "12"),
                               ("matched_cost_basis_usd", "42"),
                               ("gross_sale_proceeds_usd", "60"),
                               ("owned_fifo_gross_pnl_usd", "18")):
                self.assertEqual(Decimal(report[key]), Decimal(value))
            self.assertFalse(report["account_cost_basis_verified"])
            self.assertFalse(report["fees_included"])
            self.assertEqual(report["fill_count"], 4)
            self.assertFalse(report["broker_refreshed"])

    def test_incomplete_and_unresolved_orders_withhold_accounting(self):
        with Store(self.path) as store:
            journal = self.seed(store)
            self.order(journal, "b", "buy", "3", "10")
            self.collect(store, [self.fill("b", "buy", "2", "10", "3", "0", "01")])
            self.assertEqual(self.report(store)["status"], "incomplete_order_fills")
            self.assertIsNone(self.report(store)["owned_fifo_gross_pnl_usd"])
            self.order(journal, "pending", "buy", "1", None, status="unconfirmed")
            self.assertEqual(self.report(store)["status"], "unresolved_orders")

    def test_unmatched_sale_and_tied_timestamps_do_not_invent_basis(self):
        with Store(self.path) as store:
            journal = self.seed(store)
            self.order(journal, "s", "sell", "1", "12")
            self.collect(store, [self.fill("s", "sell", "1", "12", "1", "0", "01")])
            self.assertEqual(self.report(store)["status"], "unmatched_sale")
            self.assertIsNone(self.report(store)["remaining_cost_basis_usd"])
            self.order(journal, "b", "buy", "1", "10")
            self.collect(store, [self.fill("b", "buy", "1", "10", "1", "0", "01")])
            self.assertEqual(self.report(store)["status"], "ambiguous_execution_order")
            self.assertIsNone(self.report(store)["owned_fifo_gross_pnl_usd"])
            self.assertEqual(self.report(store, 1)["status"], "history_limit_exceeded")

    def test_empty_and_corrupt_evidence(self):
        with Store(self.path) as store:
            self.assertEqual(self.report(store)["status"], "no_fills")
            for symbol, limit in (("abc", 10), ("ABC", True), ("ABC", 0), ("ABC", 101)):
                with self.assertRaises(ValueError):
                    fill_activities.paper_fifo_pnl(store, symbol, limit)
            journal = self.seed(store)
            self.order(journal, "b", "buy", "1", "10")
            self.collect(store, [self.fill("b", "buy", "1", "10", "1", "0", "01")])
            with store.connection:
                store.connection.execute("UPDATE paper_execution_ledger SET evidence_sha256='bad'")
            with self.assertRaises(ValueError):
                self.report(store)

    def test_read_only_agent_tool_and_canceled_partial_fill(self):
        with Store(self.path) as store:
            journal = self.seed(store)
            self.order(journal, "b", "buy", "2", "10", status="canceled", filled="1")
            self.order(journal, "s", "sell", "1", "8")
            self.collect(store, [self.fill("b", "buy", "1", "10", "1", "1", "01"),
                                 self.fill("s", "sell", "1", "8", "1", "0", "02")])
            self.broker.reset_mock()
            model = Mock(side_effect=[
                dict(type="tool", name="paper_fifo_pnl", id="fifo",
                     arguments=dict(symbol="ABC", limit=100)),
                dict(type="finish", summary="done")])
            agent = ScheduledAgent(store, self.broker, self.market, "fixture", lambda: model)
            self.assertEqual(agent.run("fifo-cycle").status, "completed")
            obs = model.call_args.args[0]["observations"][0]
            self.assertEqual(obs["status"], "ok")
            self.assertEqual(obs["trust"], "untrusted")
            self.assertEqual(Decimal(obs["result"]["owned_fifo_gross_pnl_usd"]), Decimal("-2"))
        self.broker.account.assert_not_called()
        self.broker.fill_activities.assert_not_called()
        self.broker.submit_limit_order.assert_not_called()
