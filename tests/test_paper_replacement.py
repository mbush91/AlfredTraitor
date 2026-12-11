import hashlib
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
from alfred.scheduled_agent import ScheduledAgent
from alfred.store import Store


class ReplacementTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"db"
        self.store=Store(self.path)
        self.addCleanup(self.store.connection.close)
        self.now=datetime(2026,12,2,20,tzinfo=timezone.utc)
        self.broker,self.market=Mock(),Mock()
        self.broker.config=self.market.config=AlpacaConfig("test","key","secret")
        self.broker.account.return_value={"id":"account","status":"ACTIVE",
            "trading_blocked":False,"cash":"10000","equity":"10000",
            "buying_power":"10000","last_equity":"10000"}
        self.broker.positions.return_value=[]
        self.broker.open_orders.return_value=[]
        self.broker.clock.return_value={"timestamp":self.now.isoformat(),"is_open":True}
        self.broker.assets.return_value=[{"symbol":"ABC","class":"us_equity",
            "status":"active","tradable":True}]
        self.market.quote.return_value={"source":"alpaca","symbol":"ABC",
            "timestamp":self.now.isoformat(),"bid":"99","ask":"100"}
        self.halt=self.path.parent/"halt"
        self.settings=RiskSettings.from_env({
            "PAPER_EXECUTION_ENABLED":"true","RISK_MAX_ORDER_NOTIONAL":"500",
            "RISK_MAX_POSITION_PCT":"10","RISK_MAX_GROSS_PCT":"50",
            "RISK_MAX_DAILY_LOSS_PCT":"2","RISK_MAX_QUOTE_AGE_SECONDS":"10",
            "RISK_MAX_SNAPSHOT_AGE_SECONDS":"10","RISK_MAX_PRICE_DEVIATION_PCT":"1",
            "RISK_KILL_SWITCH_PATH":str(self.halt)})
        self.raw={"id":"broker-1","client_order_id":"owned","symbol":"ABC","side":"buy",
                  "type":"limit","qty":"3","limit_price":"100","status":"new","filled_qty":"0"}
        self.broker.submit_limit_order.return_value=self.raw
        self.gateway=self.make_gateway()
        self.assertEqual(self.gateway.submit("owned",OrderProposal("ABC","buy","3","100")).status,
                         "acknowledged")
        self.broker.submit_limit_order.reset_mock()
        self.canceled=dict(self.raw,status="canceled",filled_qty="1")
        self.broker.order_by_client_id.return_value=self.canceled
        self.new_id="at-r-"+hashlib.sha256(b"owned").hexdigest()[:40]
        self.broker.submit_limit_order.side_effect=lambda symbol,side,qty,price,cid: {
            "id":"broker-2","client_order_id":cid,"symbol":symbol,"side":side,
            "type":"limit","qty":str(qty),"limit_price":str(price),"status":"new","filled_qty":"0"}

    def make_gateway(self,settings=None,store=None):
        return PaperGateway(store or self.store,self.broker,self.market,
                            settings or self.settings,now=lambda:self.now)

    def replace(self,price="100"):
        return self.gateway.replace_canceled("owned",price)

    def test_canceled_partial_fill_replaced_with_only_remainder_and_durable_id(self):
        def submit(symbol,side,qty,price,cid):
            with Store(self.path) as second:
                row=next(r for r in OrderJournal(second).history() if r["client_order_id"]==cid)
                self.assertEqual(row["status"],"unconfirmed")
                self.assertEqual(Decimal(row["qty"]),Decimal(2))
                lineage=second.connection.execute("SELECT original_client_order_id FROM paper_replacement_lineage WHERE successor_client_order_id=?", (cid,)).fetchone()
                self.assertEqual(lineage[0],"owned")
            return {"id":"broker-2","client_order_id":cid,"symbol":symbol,"side":side,
                    "type":"limit","qty":str(qty),"limit_price":str(price),"status":"new","filled_qty":"0"}
        self.broker.submit_limit_order.side_effect=submit
        result=self.replace("100.5")
        self.assertEqual(result.status,"acknowledged")
        self.broker.submit_limit_order.assert_called_once_with("ABC","buy",Decimal(2),Decimal("100.5"),self.new_id)
        self.broker.cancel_order.assert_not_called()
        self.assertEqual(self.make_gateway().replace_canceled("owned","100.5").status,"duplicate")
        self.assertEqual(self.make_gateway().replace_canceled("owned","100").status,"denied")
        self.broker.submit_limit_order.assert_called_once()

    def test_pending_or_filled_or_fractional_remainder_never_replaced(self):
        for raw in (dict(self.raw,status="pending_cancel"),
                    dict(self.raw,status="filled",filled_qty="3")):
            self.broker.order_by_client_id.return_value=raw
            self.assertEqual(self.replace().status,"denied")
        # Independent setup: a fractional remainder is not a whole-share order.
        with self.store.connection:
            self.store.connection.execute("UPDATE paper_order_intents SET status='canceled',filled_qty='1.5' WHERE client_order_id='owned'")
        self.broker.order_by_client_id.return_value=dict(self.canceled,filled_qty="1.5")
        self.assertEqual(self.replace().status,"denied")
        self.broker.submit_limit_order.assert_not_called()

    def test_fresh_risk_controls_and_shared_lock(self):
        self.halt.touch()
        self.assertEqual(self.replace().code,"kill_switch")
        self.halt.unlink()
        with SubmissionLock(self.store):
            self.assertEqual(self.replace().code,"writer_busy")
        self.assertEqual(self.replace("120").code,"price_band")
        self.broker.account.return_value=dict(self.broker.account.return_value,equity="9500")
        self.assertEqual(self.replace().code,"daily_loss")
        self.broker.submit_limit_order.assert_not_called()

    def test_account_mismatch_and_terminal_fill_change_fail_closed(self):
        original=self.broker.account.return_value
        self.broker.account.return_value=dict(original,id="other")
        self.assertEqual(self.replace().status,"denied")
        self.broker.account.return_value=original
        OrderJournal(self.store).reconcile(self.broker)
        self.broker.order_by_client_id.return_value=dict(self.canceled,filled_qty="2")
        self.assertEqual(self.replace().status,"denied")
        self.broker.submit_limit_order.assert_not_called()

    def test_uncertain_successor_never_automatically_resubmitted(self):
        self.broker.submit_limit_order.side_effect=BrokerError("private")
        self.assertEqual(self.replace().status,"uncertain")
        self.assertEqual(self.make_gateway().replace_canceled("owned","100").status,"uncertain")
        self.broker.submit_limit_order.assert_called_once()
        self.assertEqual(OrderJournal(self.store).pending()[0]["client_order_id"],self.new_id)

    def test_agent_tool_has_no_quantity_side_or_symbol_override(self):
        model=Mock(side_effect=[
            {"type":"tool","name":"replace_canceled_paper_order","id":"spoof",
             "arguments":{"client_order_id":"owned","limit_price":"100","qty":"20"}},
            {"type":"tool","name":"replace_canceled_paper_order","id":"replace",
             "arguments":{"client_order_id":"owned","limit_price":"100"}},
            {"type":"finish","summary":"Reviewed replacement"}])
        agent=ScheduledAgent(self.store,self.broker,self.market,"fixture",lambda:model,
                            risk_settings=self.settings,now=lambda:self.now)
        self.assertEqual(agent.run("replace-cycle").status,"completed")
        obs=model.call_args.args[0]["observations"]
        self.assertEqual(obs[0]["status"],"invalid_arguments")
        self.assertEqual(obs[1]["result"]["status"],"acknowledged")
        self.assertEqual(obs[1]["result"]["replacement_client_order_id"],self.new_id)
        disabled=ScheduledAgent(self.store,self.broker,self.market,"fixture",lambda:model)
        self.assertNotIn("replace_canceled_paper_order",disabled.registry.snapshot())
        self.broker.submit_limit_order.assert_called_once()

    def test_risk_denial_leaves_no_lineage_and_retry_can_change_price(self):
        self.assertEqual(self.replace("120").code,"price_band")
        self.assertEqual(self.store.connection.execute(
            "SELECT count(*) FROM paper_replacement_lineage").fetchone()[0],0)
        self.assertEqual(self.replace("100").status,"acknowledged")
        self.assertEqual(self.store.connection.execute(
            "SELECT count(*) FROM paper_replacement_lineage").fetchone()[0],1)

    def test_uncertain_replacement_retains_lineage(self):
        self.broker.submit_limit_order.side_effect=BrokerError("private")
        self.assertEqual(self.replace().status,"uncertain")
        with Store(self.path) as second:
            row=second.connection.execute("SELECT successor_client_order_id,original_client_order_id "
                "FROM paper_replacement_lineage").fetchone()
            self.assertEqual(tuple(row),(self.new_id,"owned"))
        self.assertEqual(self.make_gateway().replace_canceled("owned","100").status,"uncertain")
        self.broker.submit_limit_order.assert_called_once()
