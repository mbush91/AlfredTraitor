import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import Mock

from alfred.alpaca import AlpacaConfig
from alfred.scheduled_agent import ScheduledAgent
from alfred.store import Store


class PerformanceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name)/"db")
        self.addCleanup(self.store.connection.close)
        self.now = datetime(2026,12,2,20,tzinfo=timezone.utc)

    def add(self, i, equity, cash="100", mode="test"):
        timestamp = (self.now-timedelta(hours=10-i)).isoformat()
        cycle = "sample-"+str(i)
        self.store.record_portfolio_snapshot(mode,cycle,"identity",timestamp,
            {"equity":equity,"cash":cash,"buying_power":cash},[],[])
        with self.store.connection:
            self.store.connection.execute(
                "UPDATE portfolio_snapshots SET captured_at=? WHERE mode=? AND cycle_id=?",
                (timestamp,mode,cycle))

    def report(self, limit=10):
        from alfred.performance import portfolio_performance
        return portfolio_performance(self.store,limit,now=self.now)

    def test_equity_change_and_observed_drawdown_not_investment_return(self):
        for i, equity in enumerate(("1000","1250","1000","1100")):
            self.add(i,equity)
        self.add(8,"900000",mode="live")
        report = self.report()
        self.assertEqual(report["source"],"paper_portfolio_journal")
        self.assertEqual(report["mode"],"test")
        self.assertEqual(report["sample_count"],4)
        self.assertEqual(report["first"]["equity"],"1000")
        self.assertEqual(report["last"]["equity"],"1100")
        self.assertEqual(report["equity_change_usd"],"100")
        self.assertEqual(report["equity_change_ratio"],"0.1")
        self.assertEqual(report["max_observed_drawdown_ratio"],"0.2")
        self.assertFalse(report["cash_flow_adjusted"])
        self.assertFalse(report["truncated"])
        self.assertNotIn("identity",str(report))

    def test_limit_and_chronological_window(self):
        for i in range(5):
            self.add(i,str(1000+i*100))
        result=self.report(2)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["sample_count"],2)
        self.assertEqual(result["first"]["cycle_id"],"sample-3")
        self.assertEqual(result["last"]["cycle_id"],"sample-4")
        self.assertEqual(result["equity_change_usd"],"100")

    def test_insufficient_evidence_and_nonpositive_equity(self):
        empty=self.report()
        self.assertEqual(empty["sample_count"],0)
        self.assertIsNone(empty["first"])
        self.assertIsNone(empty["equity_change_ratio"])
        self.assertIsNone(empty["max_observed_drawdown_ratio"])
        self.add(0,"0")
        self.assertIsNone(self.report()["equity_change_usd"])
        self.add(1,"-100")
        result=self.report()
        self.assertEqual(result["equity_change_usd"],"-100")
        self.assertIsNone(result["equity_change_ratio"])
        self.assertIsNone(result["max_observed_drawdown_ratio"])

    def test_invalid_evidence_fails_closed_and_limits_validate(self):
        from alfred.performance import PerformanceError
        for limit in (0,1,101,True):
            with self.assertRaises(PerformanceError):
                self.report(limit)
        self.add(0,"NaN")
        with self.assertRaises(PerformanceError):
            self.report()
        self.add(1,"100")
        with self.store.connection:
            self.store.connection.execute("DELETE FROM portfolio_snapshots WHERE cycle_id='sample-0'")
            self.store.connection.execute("UPDATE portfolio_snapshots SET captured_at=?",
                ((self.now+timedelta(hours=1)).isoformat(),))
        with self.assertRaises(PerformanceError):
            self.report()

    def test_agent_can_select_read_only_performance_and_journal_result(self):
        self.add(0,"1000")
        self.add(1,"1100")
        broker,market=Mock(),Mock()
        broker.config=market.config=AlpacaConfig("test","key","secret")
        model=Mock(side_effect=[
            {"type":"tool","id":"perf","name":"portfolio_performance","arguments":{"limit":10}},
            {"type":"finish","summary":"Reviewed past equity"}])
        agent=ScheduledAgent(self.store,broker,market,"fixture",lambda:model,now=lambda:self.now)
        self.assertEqual(agent.run("perf-cycle").status,"completed")
        obs=model.call_args.args[0]["observations"][0]
        self.assertEqual(obs["status"],"ok")
        self.assertEqual(obs["trust"],"untrusted")
        self.assertEqual(obs["result"]["equity_change_usd"],"100")
        self.assertEqual(self.store.connection.execute(
            "SELECT status FROM agent_calls WHERE call_id='perf'").fetchone()[0],"ok")
        broker.account.assert_not_called()
        broker.submit_limit_order.assert_not_called()
        broker.cancel_order.assert_not_called()
