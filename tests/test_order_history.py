import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from alfred.alpaca import AlpacaConfig
from alfred.order_journal import OrderJournal
from alfred.paper_gateway import PaperGateway
from alfred.risk import RiskSettings
from alfred.scheduled_agent import ScheduledAgent
from alfred.store import Store


class OrderHistoryTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"db"
        self.store=Store(self.path)
        self.addCleanup(self.store.connection.close)
        self.broker,self.market=Mock(),Mock()
        self.broker.config=self.market.config=AlpacaConfig("test","key","secret")

    def read(self,limit=5):
        from alfred.order_history import paper_order_history
        return paper_order_history(self.store,limit)

    def setup_orders(self):
        self.store.record_portfolio_snapshot("test","snapshot","identity",
            "2026-12-01T00:00:00+00:00",{"equity":"1000"},[],[])
        journal=OrderJournal(self.store)
        for i in range(3):
            cid=f"owned-{i}"
            journal.register(cid,"ABC","buy","2","100")
            journal.acknowledge(cid,{"id":f"broker-{i}","client_order_id":cid,
                "symbol":"ABC","side":"buy","type":"limit","qty":"2","limit_price":"100",
                "status":"canceled" if i==2 else "partially_filled","filled_qty":"1"})
            with self.store.connection:
                self.store.connection.execute("UPDATE paper_order_intents SET updated_at=? WHERE client_order_id=?",
                    (f"2026-12-01T00:00:0{i}+00:00",cid))
        return journal

    def test_empty_database_is_read_only_and_explicit(self):
        result=self.read()
        self.assertEqual(result["orders"],[])
        self.assertEqual(result["source"],"paper_order_journal")
        self.assertFalse(result["broker_refreshed"])
        self.assertFalse(result["truncated"])
        self.assertIsNone(self.store.connection.execute(
            "SELECT name FROM sqlite_master WHERE name='paper_order_intents'").fetchone())
        self.broker.account.assert_not_called()

    def test_recent_limit_status_partial_fills_and_no_raw_identity(self):
        self.setup_orders()
        result=self.read(2)
        self.assertTrue(result["truncated"])
        self.assertEqual([r["client_order_id"] for r in result["orders"]],["owned-2","owned-1"])
        self.assertEqual(result["orders"][0]["status"],"canceled")
        self.assertEqual(result["orders"][0]["filled_qty"],"1")
        self.assertIsNone(result["orders"][0]["cancel_attempt_status"])
        self.assertNotIn("identity",str(result))
        self.assertNotIn("broker-2",str(result))
        self.assertFalse(result["broker_refreshed"])

    def test_cancel_outcomes_survive_reopen(self):
        self.setup_orders()
        PaperGateway(self.store,self.broker,self.market,RiskSettings())
        with self.store.connection:
            self.store.connection.execute("INSERT INTO paper_cancel_attempts VALUES (?,?,?,?,?)",
                ("owned-2","broker-2","acknowledged","2026-12-01T00:00:00+00:00","2026-12-01T00:00:02+00:00"))
        from alfred.order_history import paper_order_history
        with Store(self.path) as reopened:
            row=paper_order_history(reopened,3)["orders"][0]
            self.assertEqual(row["cancel_attempt_status"],"acknowledged")
            self.assertEqual(row["status"],"canceled")

    def test_mismatched_account_or_cancel_id_fails_closed(self):
        from alfred.order_history import OrderHistoryError
        self.setup_orders()
        with self.store.connection:
            self.store.connection.execute("UPDATE paper_order_intents SET identity_hash='foreign' WHERE client_order_id='owned-2'")
        with self.assertRaises(OrderHistoryError):
            self.read()
        with self.store.connection:
            self.store.connection.execute("UPDATE paper_order_intents SET identity_hash='identity'")
        PaperGateway(self.store,self.broker,self.market,RiskSettings())
        with self.store.connection:
            self.store.connection.execute("INSERT INTO paper_cancel_attempts VALUES (?,?,?,?,?)",
                ("owned-2","foreign-broker","started","2026-12-01T00:00:00+00:00","2026-12-01T00:00:02+00:00"))
        with self.assertRaises(OrderHistoryError):
            self.read()

    def test_invalid_limits_and_corrupt_fill_fail_closed(self):
        from alfred.order_history import OrderHistoryError
        for limit in (0,11,True):
            with self.assertRaises(OrderHistoryError):
                self.read(limit)
        self.setup_orders()
        with self.store.connection:
            self.store.connection.execute("UPDATE paper_order_intents SET filled_qty='3' WHERE client_order_id='owned-2'")
        with self.assertRaises(OrderHistoryError):
            self.read()

    def test_agent_reads_history_even_with_execution_disabled(self):
        self.setup_orders()
        model=Mock(side_effect=[
            {"type":"tool","id":"orders","name":"paper_order_history","arguments":{"limit":2}},
            {"type":"finish","summary":"Reviewed prior orders"}])
        agent=ScheduledAgent(self.store,self.broker,self.market,"fixture",lambda:model)
        self.assertEqual(agent.run("history-cycle").status,"completed")
        obs=model.call_args.args[0]["observations"][0]
        self.assertEqual(obs["trust"],"untrusted")
        self.assertEqual(obs["status"],"ok")
        self.assertEqual(obs["result"]["orders"][0]["client_order_id"],"owned-2")
        self.assertEqual(self.store.connection.execute(
            "SELECT status FROM agent_calls WHERE call_id='orders'").fetchone()[0],"ok")
        self.broker.account.assert_not_called()
        self.broker.cancel_order.assert_not_called()
        self.broker.submit_limit_order.assert_not_called()
