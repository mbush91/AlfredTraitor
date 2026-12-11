import hashlib
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch
from alfred.risk import RiskSettings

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

    def tagged_order(self, store, journal, cycle, side, qty, price, version=1):
        from alfred.scheduled_agent import _client_id
        from dataclasses import make_dataclass
        Result = make_dataclass("Result", ["status", "code", "broker_status"])
        cid = _client_id(cycle, "submit")
        # Use the real agent reservation and prospective link; simulate gateway
        # acknowledgment offline with the same durable owned-order journal.
        def submit(actual_id, proposal):
            self.assertEqual(actual_id, cid)
            self.order(journal, cid, side, qty, price)
            return Result("acknowledged", "broker_acknowledged", "filled")
        model = Mock(side_effect=[
            dict(type="tool", name="submit_hypothesis_paper_order", id="submit",
                arguments=dict(name="trend", version=version, symbol="ABC", side=side,
                               qty=qty, limit_price="1000" if side=="buy" else "1")),
            dict(type="finish", summary="done")])
        risk = RiskSettings.from_env({
            "PAPER_EXECUTION_ENABLED":"true","RISK_MAX_ORDER_NOTIONAL":"500",
            "RISK_MAX_POSITION_PCT":"10","RISK_MAX_GROSS_PCT":"50",
            "RISK_MAX_DAILY_LOSS_PCT":"2","RISK_MAX_QUOTE_AGE_SECONDS":"10",
            "RISK_MAX_SNAPSHOT_AGE_SECONDS":"10","RISK_MAX_PRICE_DEVIATION_PCT":"1",
            "RISK_KILL_SWITCH_PATH":str(self.path.parent/"halt")})
        with patch("alfred.scheduled_agent.PaperGateway") as gateway:
            gateway.return_value.submit.side_effect = submit
            self.assertEqual(ScheduledAgent(store, self.broker, self.market, "fixture",
                lambda: model, risk_settings=risk).run(cycle).status, "completed")
        self.assertEqual(model.call_args.args[0]["observations"][0]["result"]["status"],
                         "acknowledged")
        return cid

    def hypotheses(self, store):
        for version in (0, 1):
            model = Mock(side_effect=[
                dict(type="tool", name="record_hypothesis", id="record",
                    arguments=dict(name="trend", expected_version=version,
                        statement="Trend", evaluation_plan="Compare paper outcomes")),
                dict(type="finish", summary="done")])
            self.assertEqual(ScheduledAgent(store, self.broker, self.market, "fixture",
                lambda: model).run("hypothesis-"+str(version)).status, "completed")

    def strategy_report(self, store, version=1, limit=100):
        return fill_activities.hypothesis_fifo_pnl(store, "trend", version, "ABC", limit)

    def test_hypothesis_fifo_separates_versions_using_global_fifo(self):
        with Store(self.path) as store:
            journal = self.seed(store)
            self.hypotheses(store)
            b1 = self.tagged_order(store,journal,"b1","buy","3","10")
            s1 = self.tagged_order(store,journal,"s1","sell","2","15")
            b2 = self.tagged_order(store,journal,"b2","buy","2","20",2)
            self.collect(store,[self.fill(b1,"buy","3","10","3","0","01"),
                self.fill(s1,"sell","2","15","2","0","02"),
                self.fill(b2,"buy","2","20","2","0","03")])
        with Store(self.path) as store:
            one, two = self.strategy_report(store), self.strategy_report(store,2)
            self.assertEqual(one["status"],"hypothesis_fifo_calculated")
            self.assertEqual(Decimal(one["hypothesis_fifo_gross_pnl_usd"]),Decimal("10"))
            self.assertEqual(Decimal(one["remaining_qty"]),Decimal("1"))
            self.assertEqual(Decimal(one["remaining_cost_basis_usd"]),Decimal("10"))
            self.assertEqual(Decimal(two["remaining_cost_basis_usd"]),Decimal("40"))
            self.assertEqual(Decimal(two["hypothesis_fifo_gross_pnl_usd"]),Decimal("0"))
            self.assertFalse(one["strategy_attribution_verified"])
            self.assertFalse(one["account_cost_basis_verified"])
            self.assertFalse(one["fees_included"])
            self.assertEqual(self.strategy_report(store,limit=1)["status"],"history_limit_exceeded")

    def test_cross_version_and_untagged_matches_withhold_target_results(self):
        with Store(self.path) as store:
            journal=self.seed(store)
            self.hypotheses(store)
            b=self.tagged_order(store,journal,"b","buy","2","10",1)
            s=self.tagged_order(store,journal,"s","sell","1","15",2)
            self.collect(store,[self.fill(b,"buy","2","10","2","0","01"),
                                self.fill(s,"sell","1","15","1","0","02")])
            for version in (1,2):
                report=self.strategy_report(store,version)
                self.assertEqual(report["status"],"mixed_hypothesis_inventory")
                self.assertIsNone(report["hypothesis_fifo_gross_pnl_usd"])
            self.order(journal,"untagged","sell","1","12")
            self.collect(store,[self.fill("untagged","sell","1","12","1","0","03")])
            self.assertIsNone(self.strategy_report(store)["remaining_cost_basis_usd"])

    def test_strategy_read_only_and_missing_fill_history(self):
        with Store(self.path) as store:
            journal=self.seed(store)
            self.hypotheses(store)
            self.assertEqual(self.strategy_report(store)["status"],"no_hypothesis_fills")
            b=self.tagged_order(store,journal,"b","buy","2","10")
            self.assertEqual(self.strategy_report(store)["status"],"incomplete_order_fills")
            self.collect(store,[self.fill(b,"buy","2","10","2","0","01")])
            self.broker.reset_mock()
            model=Mock(side_effect=[
                dict(type="tool",name="hypothesis_fifo_pnl",id="fifo",
                    arguments=dict(name="trend",version=1,symbol="ABC",limit=100)),
                dict(type="finish",summary="done")])
            self.assertEqual(ScheduledAgent(store,self.broker,self.market,"fixture",
                lambda:model).run("read-strategy").status,"completed")
            obs=model.call_args.args[0]["observations"][0]
            self.assertEqual(obs["status"],"ok")
            self.assertEqual(obs["trust"],"untrusted")
            self.assertEqual(Decimal(obs["result"]["remaining_cost_basis_usd"]),Decimal("20"))
            with store.connection:
                store.connection.execute("UPDATE hypothesis_order_links SET version=2")
            with self.assertRaises(ValueError):
                self.strategy_report(store,2)
        self.broker.account.assert_not_called()
        self.broker.fill_activities.assert_not_called()
        self.broker.submit_limit_order.assert_not_called()
