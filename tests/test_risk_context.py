import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import Mock

from alfred.alpaca import AlpacaConfig, BrokerError
from alfred.risk import OrderProposal, RiskPolicy, RiskSettings
from alfred.risk_context import RiskContextBuilder, EvidenceError
from alfred.order_journal import OrderJournal
from alfred.store import Store


class RiskContextTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name)/"db")
        self.addCleanup(self.store.connection.close)
        self.now = datetime(2026,12,1,15,0,tzinfo=timezone.utc)
        self.broker, self.market = Mock(), Mock()
        self.broker.config = self.market.config = AlpacaConfig("test","key","secret")
        self.broker.account.return_value = {"id":"paper-account","status":"ACTIVE",
            "trading_blocked":False,"equity":"10000","last_equity":"10000",
            "cash":"10000","buying_power":"10000","account_number":"private"}
        self.broker.positions.return_value = []
        self.broker.open_orders.return_value = []
        self.broker.clock.return_value = {"timestamp":self.now.isoformat(),"is_open":True}
        self.broker.assets.return_value = [{"symbol":"ABC","class":"us_equity",
            "status":"active","tradable":True}]
        self.market.quote.return_value = {"source":"alpaca","symbol":"ABC",
            "timestamp":self.now.isoformat(),"bid":"99","ask":"100"}
        self.builder = RiskContextBuilder(self.store,self.broker,self.market,now=lambda:self.now)
        self.proposal = OrderProposal("ABC","buy","1","100")
        self.policy = RiskPolicy(RiskSettings.from_env({
            "PAPER_EXECUTION_ENABLED":"true","RISK_MAX_ORDER_NOTIONAL":"500",
            "RISK_MAX_POSITION_PCT":"10","RISK_MAX_GROSS_PCT":"50",
            "RISK_MAX_DAILY_LOSS_PCT":"2","RISK_MAX_QUOTE_AGE_SECONDS":"10",
            "RISK_MAX_SNAPSHOT_AGE_SECONDS":"10","RISK_MAX_PRICE_DEVIATION_PCT":"1",
            "RISK_KILL_SWITCH_PATH":str(Path(self.tmp.name)/"halt")}))

    def test_trusted_inputs_and_no_mutations(self):
        context = self.builder.build("ABC")
        self.assertEqual(context.snapshot_at,self.now)
        self.assertEqual(context.clock_at,self.now)
        self.assertEqual(context.quote_at,self.now)
        self.assertEqual(context.account["last_equity"],"10000")
        self.assertNotIn("paper-account",str(context))
        self.assertNotIn("private",str(context))
        self.assertTrue(self.policy.evaluate(self.proposal,context,self.now).allowed)
        self.assertEqual(len(self.store.portfolio_history()),1)
        self.broker.submit_limit_order.assert_not_called()
        self.broker.cancel_order.assert_not_called()

    def test_stale_market_evidence_is_not_approval(self):
        self.broker.clock.return_value["timestamp"] = (self.now-timedelta(seconds=11)).isoformat()
        context = self.builder.build("ABC")
        self.assertEqual(self.policy.evaluate(self.proposal,context,self.now).code,"stale_evidence")

    def test_invalid_evidence_fails_closed(self):
        cases = [(self.broker.clock,{"timestamp":self.now.isoformat(),"is_open":"true"}),
                 (self.broker.clock,{"timestamp":"2026-12-01T15:00:00","is_open":True}),
                 (self.market.quote,dict(self.market.quote.return_value,symbol="XYZ")),
                 (self.broker.assets,self.broker.assets.return_value*2),
                 (self.broker.account,dict(self.broker.account.return_value,last_equity=None))]
        for mock,value in cases:
            original = mock.return_value
            mock.return_value = value
            with self.subTest(value=value), self.assertRaises(EvidenceError):
                self.builder.build("ABC")
            mock.return_value = original

    def test_identity_change_and_unresolved_orders_block(self):
        self.builder.build("ABC")
        journal = OrderJournal(self.store)
        journal.register("intent","ABC","buy","1","100")
        self.broker.order_by_client_id.side_effect = BrokerError("private")
        with self.assertRaises(EvidenceError):
            self.builder.build("ABC")
        self.broker.account.return_value["id"]="other"
        with self.assertRaises(EvidenceError):
            self.builder.build("ABC")
        self.broker.submit_limit_order.assert_not_called()

    def test_recently_reconciled_order_requires_new_snapshot(self):
        self.builder.build("ABC")
        OrderJournal(self.store).register("intent","ABC","buy","1","100")
        self.broker.order_by_client_id.return_value = {"id":"order-1","client_order_id":"intent",
            "symbol":"ABC","side":"buy","qty":"1","limit_price":"100","type":"limit",
            "status":"filled","filled_qty":"1"}
        context = self.builder.build("ABC")
        self.assertEqual(self.policy.evaluate(self.proposal,context,self.now).code,"outstanding_orders")
        self.assertTrue(self.policy.evaluate(self.proposal,self.builder.build("ABC"),self.now).allowed)

    def test_nonpaper_or_mismatched_credentials_rejected(self):
        self.market.config = AlpacaConfig("live","key","secret")
        with self.assertRaises(ValueError):
            RiskContextBuilder(self.store,self.broker,self.market)
        self.market.config = AlpacaConfig("test","different","secret")
        with self.assertRaises(ValueError):
            RiskContextBuilder(self.store,self.broker,self.market)
