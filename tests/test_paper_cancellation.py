import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock

from alfred.alpaca import AlpacaConfig, BrokerError
from alfred.order_journal import OrderJournal
from alfred.paper_gateway import PaperGateway, SubmissionLock
from alfred.risk import RiskSettings, OrderProposal
from alfred.scheduled_agent import ScheduledAgent
from alfred.store import Store


class CancellationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/"db"
        self.store = Store(self.path)
        self.addCleanup(self.store.connection.close)
        self.now = datetime(2026,12,2,15,tzinfo=timezone.utc)
        self.broker,self.market = Mock(),Mock()
        self.broker.config = self.market.config = AlpacaConfig("test","key","secret")
        self.broker.account.return_value = {"id":"account","status":"ACTIVE",
            "trading_blocked":False,"cash":"10000","equity":"10000",
            "buying_power":"10000","last_equity":"10000"}
        self.broker.positions.return_value=[]
        self.broker.open_orders.return_value=[]
        self.broker.clock.return_value={"timestamp":self.now.isoformat(),"is_open":True}
        self.broker.assets.return_value=[{"symbol":"ABC","class":"us_equity",
            "status":"active","tradable":True}]
        self.market.quote.return_value={"source":"alpaca","symbol":"ABC",
            "timestamp":self.now.isoformat(),"bid":"99","ask":"100"}
        self.halt = self.path.parent/"halt"
        self.settings=RiskSettings.from_env({
            "PAPER_EXECUTION_ENABLED":"true","RISK_MAX_ORDER_NOTIONAL":"500",
            "RISK_MAX_POSITION_PCT":"10","RISK_MAX_GROSS_PCT":"50",
            "RISK_MAX_DAILY_LOSS_PCT":"2","RISK_MAX_QUOTE_AGE_SECONDS":"10",
            "RISK_MAX_SNAPSHOT_AGE_SECONDS":"10","RISK_MAX_PRICE_DEVIATION_PCT":"1",
            "RISK_KILL_SWITCH_PATH":str(self.halt)})
        self.raw={"id":"broker-1","client_order_id":"owned","symbol":"ABC","side":"buy",
                  "type":"limit","qty":"2","limit_price":"100","status":"new","filled_qty":"0"}
        self.broker.submit_limit_order.return_value=self.raw
        self.broker.order_by_client_id.return_value=self.raw
        self.broker.cancel_order.return_value=None
        self.gateway=self.make_gateway()
        self.assertEqual(self.gateway.submit("owned",OrderProposal("ABC","buy","2","100")).status,
                         "acknowledged")

    def make_gateway(self,settings=None,store=None):
        return PaperGateway(store or self.store,self.broker,self.market,
                            settings or self.settings,now=lambda:self.now)

    def cancellation(self):
        return self.store.connection.execute(
            "SELECT * FROM paper_cancel_attempts WHERE client_order_id='owned'").fetchone()

    def test_durable_reservation_then_verified_canceled(self):
        def cancel(order_id):
            with Store(self.path) as other:
                row=other.connection.execute("SELECT * FROM paper_cancel_attempts").fetchone()
                self.assertEqual(row["status"],"started")
                self.assertEqual(row["broker_order_id"],"broker-1")
            self.broker.order_by_client_id.return_value=dict(self.raw,status="canceled")
        self.broker.cancel_order.side_effect=cancel
        result=self.gateway.cancel("owned")
        self.assertEqual((result.status,result.broker_status),("acknowledged","canceled"))
        self.broker.cancel_order.assert_called_once_with("broker-1")
        self.assertEqual(self.cancellation()["status"],"acknowledged")
        self.assertEqual(OrderJournal(self.store).pending(),[])
        self.assertEqual(self.make_gateway().cancel("owned").status,"duplicate")
        self.broker.cancel_order.assert_called_once()

    def test_pending_cancel_is_acknowledgment_not_terminal(self):
        self.broker.order_by_client_id.side_effect=[self.raw,dict(self.raw,status="pending_cancel")]
        result=self.gateway.cancel("owned")
        self.assertEqual((result.status,result.broker_status),("acknowledged","pending_cancel"))
        self.assertEqual(OrderJournal(self.store).pending()[0]["status"],"pending_cancel")
        self.broker.order_by_client_id.side_effect=None
        self.broker.order_by_client_id.return_value=dict(self.raw,status="pending_cancel")
        self.assertEqual(self.make_gateway().submit("next",OrderProposal("ABC","buy","1","100")).code,
                         "outstanding_orders")
        self.broker.submit_limit_order.assert_called_once()

    def test_uncertain_cancellation_never_repeated_after_restart(self):
        self.broker.cancel_order.side_effect=BrokerError("private")
        self.assertEqual(self.gateway.cancel("owned").status,"uncertain")
        self.assertEqual(self.cancellation()["status"],"uncertain")
        self.assertEqual(self.make_gateway().cancel("owned").status,"uncertain")
        self.broker.cancel_order.assert_called_once()
        self.assertTrue(OrderJournal(self.store).pending())
        self.broker.order_by_client_id.return_value=dict(self.raw,status="canceled")
        self.assertEqual(self.make_gateway().cancel("owned").status,"duplicate")
        self.broker.cancel_order.assert_called_once()

    def test_unknown_terminal_disabled_mismatched_account_and_kill_switch_denied(self):
        self.assertEqual(self.gateway.cancel("external").status,"denied")
        self.assertEqual(self.make_gateway(RiskSettings()).cancel("owned").code,"disabled")
        self.halt.touch()
        self.assertEqual(self.gateway.cancel("owned").code,"kill_switch")
        self.halt.unlink()
        original=self.broker.account.return_value
        self.broker.account.return_value=dict(original,id="other")
        self.assertEqual(self.gateway.cancel("owned").status,"denied")
        self.broker.account.return_value=original
        self.broker.order_by_client_id.return_value=dict(self.raw,status="filled",filled_qty="2")
        self.assertEqual(self.gateway.cancel("owned").status,"denied")
        self.assertIsNone(self.cancellation())
        self.broker.cancel_order.assert_not_called()

    def test_partial_fill_is_preserved_and_lock_blocks_cancel(self):
        partial=dict(self.raw,status="partially_filled",filled_qty="1")
        self.broker.order_by_client_id.return_value=partial
        with SubmissionLock(self.store):
            self.assertEqual(self.gateway.cancel("owned").code,"writer_busy")
        self.broker.cancel_order.assert_not_called()
        self.broker.order_by_client_id.side_effect=[partial,dict(partial,status="canceled")]
        result=self.gateway.cancel("owned")
        self.assertEqual(result.status,"acknowledged")
        self.assertEqual(OrderJournal(self.store).history()[0]["filled_qty"],"1")

    def test_unconfirmed_submission_is_not_cancelable_until_reconciled(self):
        self.broker.order_by_client_id.side_effect=BrokerError("unavailable")
        self.assertEqual(self.gateway.cancel("owned").status,"denied")
        self.broker.cancel_order.assert_not_called()

    def test_agent_cannot_supply_broker_id_and_uncertainty_stops_cycle(self):
        self.broker.cancel_order.side_effect=BrokerError("private")
        model=Mock(side_effect=[
            {"type":"tool","name":"cancel_paper_order","id":"spoof",
             "arguments":{"client_order_id":"owned","broker_order_id":"foreign"}},
            {"type":"tool","name":"cancel_paper_order","id":"cancel",
             "arguments":{"client_order_id":"owned"}},
            {"type":"finish","summary":"unexpected"}])
        agent=ScheduledAgent(self.store,self.broker,self.market,"fixture",lambda:model,
                            risk_settings=self.settings,now=lambda:self.now)
        self.assertEqual(agent.run("cancel-cycle").status,"execution_uncertain")
        self.assertEqual(model.call_count,2)
        self.broker.cancel_order.assert_called_once_with("broker-1")
        disabled=ScheduledAgent(self.store,self.broker,self.market,"fixture",lambda:model)
        self.assertNotIn("cancel_paper_order",disabled.registry.snapshot())


    def test_kill_switch_between_reservation_and_request_prevents_delete(self):
        reserve=self.gateway._reserve_cancel
        def halt_after_reserve(row):
            reserve(row)
            self.halt.touch()
        self.gateway._reserve_cancel=halt_after_reserve
        self.assertEqual(self.gateway.cancel("owned").code,"kill_switch")
        self.assertEqual(self.cancellation()["status"],"not_attempted")
        self.halt.unlink()
        self.assertEqual(self.make_gateway().cancel("owned").code,"cancel_previously_blocked")
        self.broker.cancel_order.assert_not_called()

    def test_unchanged_readback_and_later_unavailable_lookup_remain_uncertain(self):
        self.assertEqual(self.gateway.cancel("owned").status,"uncertain")
        self.broker.order_by_client_id.side_effect=BrokerError("private")
        self.assertEqual(self.make_gateway().cancel("owned").status,"uncertain")
        self.broker.cancel_order.assert_called_once_with("broker-1")
