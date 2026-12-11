import hashlib
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

from alfred.alpaca import AlpacaConfig
from alfred.ai_budget import DailyBudget
from alfred.order_journal import OrderJournal
from alfred.scheduled_agent import ScheduledAgent
from alfred.store import Store
from alfred.config import Settings
from alfred.adaptive_schedule import AdaptiveSchedule


class DashboardTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"state.db"

    def seed(self,store):
        store.record("monitor:60:1","fixture","","HOLD","ok","NO_ORDER",
                     monitor_outcome="reconciliation_reported_success",reconciled_intents=0)
        for n,equity in enumerate(("1000","1100","1050")):
            store.record_portfolio_snapshot("test",str(n),"private-account-hash",
                "2026-01-01T00:00:00+00:00",{"equity":equity},[],[])
            with store.connection:
                store.connection.execute("UPDATE portfolio_snapshots SET captured_at=? WHERE cycle_id=?",
                    (f"2026-01-01T00:0{n}:00+00:00",str(n)))
        journal=OrderJournal(store)
        journal.register("private-order-id","ABC","buy","2","10")
        broker,market=Mock(),Mock()
        broker.config=market.config=AlpacaConfig("test","private-api-key","private-secret")
        model=Mock(side_effect=[
            dict(type="tool",id="task",name="record_research_task",arguments=dict(
                task_id="trend",expected_revision=0,symbol="ABC",goal="<script>alert(1)</script>",
                progress="Collect bars",priority=5,status="open")),
            dict(type="finish",summary="<img src=x onerror=alert(2)>")])
        self.assertEqual(ScheduledAgent(store,broker,market,"fixture",lambda:model).run("research").status,"completed")
        budget=DailyBudget(store.connection,Decimal("1"))
        budget.settle(budget.reserve(Decimal("0.20")),Decimal("0.10"))
        schedule=AdaptiveSchedule(store,Settings.from_env({"ADAPTIVE_CADENCE_ENABLED":"true"}).adaptive_cadence,7200)
        cid,_=schedule.reserve(1796976000)
        schedule.finish(cid,1796976000,60,"exposure")
        broker.account.assert_not_called()
        broker.submit_limit_order.assert_not_called()

    def test_read_only_report_and_html(self):
        from alfred.dashboard import dashboard_data, render_dashboard
        with Store(self.path) as store:
            self.seed(store)
        before=hashlib.sha256(self.path.read_bytes()).hexdigest()
        report=dashboard_data(self.path,daily_limit=Decimal("1"))
        self.assertFalse(report["broker_refreshed"])
        self.assertFalse(report["execution_readiness_verified"])
        self.assertEqual(report["operations"]["monitoring"]["status"],"reconciliation_reported_success")
        self.assertEqual(report["operations"]["ai_budget"]["accounted_usd"],"0.100000000")
        self.assertEqual(report["performance"]["equity_change_usd"],"50")
        self.assertEqual(report["recent_orders"]["items"][0]["status"],"unconfirmed")
        self.assertEqual(report["research_tasks"]["items"][0]["task_id"],"trend")
        self.assertEqual(report["recent_cycles"]["items"][0]["summary"],"<img src=x onerror=alert(2)>")
        self.assertEqual(report["schedule"]["reason"],"exposure")
        html=render_dashboard(report)
        self.assertIn("AlfredTraitor",html)
        self.assertIn("Historical paper",html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;",html)
        self.assertIn("&lt;img src=x onerror=alert(2)&gt;",html)
        self.assertNotIn("<script",html)
        self.assertNotIn("<img",html)
        self.assertIn("Content-Security-Policy",html)
        for value in ("private-account-hash","private-api-key","private-secret","private-order-id"):
            self.assertNotIn(value,html)
            self.assertNotIn(value,str(report))
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).hexdigest(),before)

    def test_missing_and_invalid_sections_are_explicit_and_bounded(self):
        from alfred.dashboard import dashboard_data, render_dashboard
        with self.assertRaises(FileNotFoundError):
            dashboard_data(self.path)
        self.assertFalse(self.path.exists())
        with Store(self.path) as store:
            empty=dashboard_data(self.path)
            self.assertEqual(empty["research_tasks"]["status"],"not_observed")
            self.assertEqual(empty["recent_orders"]["status"],"not_observed")
            self.seed(store)
            with store.connection:
                store.connection.execute("UPDATE portfolio_snapshots SET account_json='private-invalid'")
                store.connection.execute("UPDATE paper_order_intents SET status='private-invalid'")
                for i in range(20):
                    store.connection.execute("INSERT INTO agent_cycles VALUES (?,?,?,?,?,?)",
                        (f"extra{i}","fixture","completed","x"*2048,
                         f"2026-12-01T00:{i:02}:00+00:00",f"2026-12-01T00:{i:02}:01+00:00"))
            report=dashboard_data(self.path)
            self.assertEqual(report["performance"]["status"],"unavailable")
            self.assertEqual(report["recent_orders"]["status"],"unavailable")
            self.assertTrue(report["recent_cycles"]["truncated"])
            self.assertEqual(len(report["recent_cycles"]["items"]),10)
            self.assertNotIn("private-invalid",render_dashboard(report))
            self.assertLess(len(render_dashboard(report).encode()),100000)

    def test_cli_generates_report_and_missing_database_fails_closed(self):
        with Store(self.path):
            pass
        args=[sys.executable,"-m","alfred.dashboard","--database",str(self.path)]
        result=subprocess.run(args,capture_output=True,text=True,timeout=15)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertIn("<!doctype html>",result.stdout)
        self.path.unlink()
        result=subprocess.run(args,capture_output=True,text=True,timeout=15)
        self.assertNotEqual(result.returncode,0)
        self.assertEqual(result.stdout,"")
        self.assertNotIn(str(self.path),result.stderr)
        self.assertFalse(self.path.exists())
