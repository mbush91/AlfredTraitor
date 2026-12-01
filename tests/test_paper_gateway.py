import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

from alfred.alpaca import AlpacaConfig, BrokerError
from alfred.order_journal import OrderJournal
from alfred.paper_gateway import PaperGateway, SubmissionLock
from alfred.risk import OrderProposal, RiskSettings
from alfred.store import Store


class PaperGatewayTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/"db"
        self.store = Store(self.path)
        self.addCleanup(self.store.connection.close)
        self.now = datetime(2026,12,1,15,0,tzinfo=timezone.utc)
        self.broker, self.market = Mock(), Mock()
        self.broker.config = self.market.config = AlpacaConfig("test","key","secret")
        self.broker.account.return_value = {"id":"account","status":"ACTIVE",
            "trading_blocked":False,"cash":"10000","equity":"10000",
            "buying_power":"10000","last_equity":"10000"}
        self.broker.positions.return_value = []
        self.broker.open_orders.return_value = []
        self.broker.clock.return_value = {"timestamp":self.now.isoformat(),"is_open":True}
        self.broker.assets.return_value = [{"symbol":"ABC","class":"us_equity",
            "status":"active","tradable":True}]
        self.market.quote.return_value = {"source":"alpaca","symbol":"ABC",
            "timestamp":self.now.isoformat(),"bid":"99","ask":"100"}
        self.halt = self.path.parent/"halt"
        self.settings = RiskSettings.from_env({
            "PAPER_EXECUTION_ENABLED":"true","RISK_MAX_ORDER_NOTIONAL":"500",
            "RISK_MAX_POSITION_PCT":"10","RISK_MAX_GROSS_PCT":"50",
            "RISK_MAX_DAILY_LOSS_PCT":"2","RISK_MAX_QUOTE_AGE_SECONDS":"10",
            "RISK_MAX_SNAPSHOT_AGE_SECONDS":"10","RISK_MAX_PRICE_DEVIATION_PCT":"1",
            "RISK_KILL_SWITCH_PATH":str(self.halt)})
        self.p = OrderProposal("ABC","buy","1","100")
        self.raw = {"id":"order-1","client_order_id":"intent","symbol":"ABC","side":"buy",
                    "type":"limit","qty":"1","limit_price":"100","status":"new","filled_qty":"0"}
        self.broker.submit_limit_order.return_value = self.raw
        self.gateway = self.make_gateway()

    def make_gateway(self, settings=None, store=None):
        return PaperGateway(store or self.store,self.broker,self.market,
                            settings or self.settings,now=lambda:self.now)

    def test_reservation_is_committed_before_mutation_and_ack_persisted(self):
        def submit(*args):
            with Store(self.path) as second:
                row = OrderJournal(second).history()[0]
                self.assertEqual(row["status"],"unconfirmed")
                self.assertEqual(row["client_order_id"],"intent")
            return self.raw
        self.broker.submit_limit_order.side_effect = submit
        result = self.gateway.submit("intent",self.p)
        self.assertEqual((result.status,result.code,result.broker_status),
                         ("acknowledged","broker_acknowledged","new"))
        self.broker.submit_limit_order.assert_called_once_with(
            "ABC","buy",Decimal("1"),Decimal("100"),"intent")
        row = OrderJournal(self.store).history()[0]
        self.assertEqual((row["status"],row["broker_order_id"]),("new","order-1"))
        self.assertEqual(self.make_gateway().submit("intent",self.p).status,"duplicate")
        self.assertEqual(self.make_gateway().submit("intent",OrderProposal("ABC","buy","2","100")).code,
                         "intent_conflict")
        self.broker.submit_limit_order.assert_called_once()

    def test_disabled_invalid_and_risk_denials_do_not_reserve_or_write(self):
        self.assertEqual(self.make_gateway(RiskSettings()).submit("intent",self.p).code,"disabled")
        self.broker.account.assert_not_called()
        for proposal,code in [(OrderProposal("ABC","buy","6","100"),"order_cap"),
                              (OrderProposal("ABC","buy","0.5","100"),"invalid_proposal")]:
            self.assertEqual(self.gateway.submit("intent",proposal).code,code)
        self.halt.touch()
        self.assertEqual(self.gateway.submit("intent",self.p).code,"kill_switch")
        self.assertEqual(OrderJournal(self.store).history(),[])
        self.broker.submit_limit_order.assert_not_called()

    def test_uncertain_write_never_retried_and_blocks_new_orders(self):
        self.broker.submit_limit_order.side_effect = BrokerError("private")
        self.assertEqual(self.gateway.submit("intent",self.p).status,"uncertain")
        self.assertEqual(OrderJournal(self.store).pending()[0]["status"],"unconfirmed")
        self.assertEqual(self.make_gateway().submit("intent",self.p).status,"duplicate")
        self.broker.order_by_client_id.side_effect = BrokerError("not found")
        result = self.make_gateway().submit("another",self.p)
        self.assertEqual(result.code,"evidence_unavailable")
        self.broker.submit_limit_order.assert_called_once()

    def test_mismatched_response_is_uncertain(self):
        self.broker.submit_limit_order.return_value = dict(self.raw,symbol="XYZ")
        self.assertEqual(self.gateway.submit("intent",self.p).status,"uncertain")
        self.assertEqual(OrderJournal(self.store).pending()[0]["status"],"unconfirmed")

    def test_shared_database_lock_blocks_other_gateway(self):
        with SubmissionLock(self.store):
            with Store(self.path) as second:
                self.assertEqual(self.make_gateway(store=second).submit("intent",self.p).code,"writer_busy")
        self.broker.account.assert_not_called()
        self.broker.submit_limit_order.assert_not_called()

    def test_kill_switch_after_reservation_prevents_write(self):
        original = self.gateway.journal.register
        def register(*args):
            result = original(*args)
            self.halt.touch()
            return result
        self.gateway.journal.register = register
        result = self.gateway.submit("intent",self.p)
        self.assertEqual(result.code,"kill_switch")
        self.broker.submit_limit_order.assert_not_called()
        self.assertEqual(OrderJournal(self.store).history()[0]["status"],"not_submitted")
        self.assertEqual(OrderJournal(self.store).pending(),[])
        self.halt.unlink()
        self.assertEqual(self.gateway.submit("intent",self.p).status,"duplicate")

    def test_live_and_mismatched_configuration_rejected(self):
        self.broker.config = self.market.config = AlpacaConfig("live","key","secret")
        with self.assertRaises(ValueError):
            self.make_gateway()
        self.broker.submit_limit_order.assert_not_called()

    def test_new_intent_after_ack_requires_reconciliation(self):
        self.gateway.submit("intent",self.p)
        self.broker.order_by_client_id.return_value = self.raw
        self.assertEqual(self.gateway.submit("other",self.p).code,"outstanding_orders")
        self.broker.submit_limit_order.assert_called_once()
