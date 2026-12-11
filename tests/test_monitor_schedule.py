import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from alfred.config import Settings
from alfred.preflight import DeploymentConfig, configuration_report
from alfred.operational_status import operational_status
from alfred.operational_alerts import evaluate_alerts
from alfred.store import Store


class IndependentMonitorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "db"
        self.now = 1796976000
        self.env = dict(DATABASE_PATH=str(self.path), CYCLE_INTERVAL_SECONDS="600",
            ALPACA_MONITOR_ENABLED="true", ALPACA_PAPER_KEY="fake", ALPACA_PAPER_SECRET="fake",
            MONITOR_INTERVAL_SECONDS="60", AI_AGENT_ENABLED="true", AI_MODEL="fixture",
            OPENAI_API_KEY="fake", AI_MAX_INPUT_TOKENS="10000", AI_MAX_OUTPUT_TOKENS="64",
            AI_CYCLE_BUDGET_USD="0.01", AI_INPUT_USD_PER_MTOK="1",
            AI_OUTPUT_USD_PER_MTOK="1", AI_REASONING_EFFORT="none")

    def test_configuration_and_redacted_preflight(self):
        self.assertIsNone(Settings.from_env({}).monitor_interval_seconds)
        config=DeploymentConfig.from_env(self.env)
        self.assertEqual(configuration_report(config)["monitor_interval_seconds"],60)
        for value in ("0","-1","86401","1.5"," 60"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                Settings.from_env(self.env | dict(MONITOR_INTERVAL_SECONDS=value))
        with self.assertRaises(ValueError):
            Settings.from_env(dict(MONITOR_INTERVAL_SECONDS="60"))
        self.assertIsNone(Settings.from_env(dict(MONITOR_INTERVAL_SECONDS="")).monitor_interval_seconds)

    def run_at_times(self, times, adaptive=False):
        from alfred.__main__ import run_scheduler
        env=self.env | (dict(ADAPTIVE_CADENCE_ENABLED="true",
            ADAPTIVE_MIN_INTERVAL_SECONDS="60",ADAPTIVE_MAX_INTERVAL_SECONDS="1800") if adaptive else {})
        config=DeploymentConfig.from_env(env)
        broker=Mock()
        broker.account.return_value=dict(id="fixture",status="ACTIVE",trading_blocked=False,
            cash="1000",equity="1000",buying_power="1000")
        broker.positions.return_value=[]
        broker.open_orders.return_value=[]
        with patch("alfred.__main__.time.time") as clock, patch("alfred.__main__.signal.signal"), \
             patch("alfred.__main__.Heartbeat"), patch("alfred.__main__.AlpacaClient",return_value=broker), \
             patch("alfred.__main__.PortfolioMonitor") as monitor, \
             patch("alfred.__main__.OpenAIAgent") as adapter:
            # Use real monitor/reconciliation with the mock paper broker.
            from alfred.portfolio import PortfolioMonitor
            monitor.side_effect=lambda b,s: PortfolioMonitor(b,s)
            broker.config=config.broker
            adapter.return_value.return_value=dict(type="finish",summary="done")
            for now in times:
                clock.return_value=now
                run_scheduler(config,True,self.path)
            return broker,adapter

    def test_monitor_runs_in_separate_buckets_and_restart_deduplicates(self):
        broker,adapter=self.run_at_times([self.now,self.now+1,self.now+60,self.now+120,self.now+600])
        self.assertEqual(broker.positions.call_count,4)
        self.assertEqual(adapter.call_count,2)
        broker.submit_limit_order.assert_not_called()
        broker.cancel_order.assert_not_called()
        with Store(self.path) as store:
            self.assertEqual(store.connection.execute("SELECT count(*) FROM agent_cycles").fetchone()[0],2)
            rows=store.connection.execute("SELECT cycle_id FROM decisions ORDER BY cycle_id").fetchall()
            self.assertEqual(len(rows),4)
            self.assertTrue(all(r[0].startswith("monitor:60:") for r in rows))
        self.assertEqual(operational_status(self.path)["monitoring"]["status"],
                         "reconciliation_reported_success")

    def test_adaptive_agent_not_due_does_not_block_monitor(self):
        broker,adapter=self.run_at_times([self.now,self.now+60,self.now+120],adaptive=True)
        self.assertEqual(broker.positions.call_count,3)
        self.assertEqual(adapter.call_count,1)

    def test_scheduler_waits_for_earliest_deadline_and_prioritizes_monitor(self):
        from alfred.__main__ import run_scheduler
        config=DeploymentConfig.from_env(self.env)
        events=[]
        def monitor(engine,cid,monitor):
            events.append(("monitor",cid))
            return True
        def agent_run(cid):
            events.append(("agent",cid))
            return Mock(status="completed")
        def wait(stop,due,heartbeat):
            events.append(("wait",due))
            stop.set()
        with patch("alfred.__main__.time.time",return_value=self.now), \
             patch("alfred.__main__.signal.signal"),patch("alfred.__main__.Heartbeat"), \
             patch("alfred.__main__.run_monitored_cycle",side_effect=monitor), \
             patch("alfred.__main__.ScheduledAgent") as agent, \
             patch("alfred.__main__.wait_until",side_effect=wait):
            agent.return_value.run.side_effect=agent_run
            run_scheduler(config,False,self.path)
        self.assertEqual([x[0] for x in events],["monitor","agent","wait"])
        self.assertEqual(events[-1][1],self.now+60)

    def test_alerts_use_independent_monitor_and_adaptive_agent_freshness(self):
        settings=Settings.from_env(self.env | dict(ADAPTIVE_CADENCE_ENABLED="true",
            ADAPTIVE_MIN_INTERVAL_SECONDS="60",ADAPTIVE_MAX_INTERVAL_SECONDS="1800"))
        now=datetime.fromtimestamp(self.now,timezone.utc)
        with Store(self.path) as store:
            store.record("monitor:60:1","fixture","","HOLD","ok","NO_ORDER",
                monitor_outcome="reconciliation_reported_success",reconciled_intents=0)
            with store.connection:
                store.connection.execute("UPDATE decisions SET created_at=?",
                    (datetime.fromtimestamp(self.now-1000,timezone.utc).isoformat(),))
                store.connection.execute("CREATE TABLE agent_cycles (cycle_id TEXT, status TEXT, started_at TEXT, finished_at TEXT)")
                stamp=datetime.fromtimestamp(self.now-1800,timezone.utc).isoformat()
                store.connection.execute("INSERT INTO agent_cycles VALUES ('adaptive:1','completed',?,?)",(stamp,stamp))
        report=operational_status(self.path,now=now)
        alerts=evaluate_alerts(report,settings,alive=True,now=now)
        self.assertIn("monitor_cycle_stale",alerts)
        self.assertNotIn("agent_cycle_stale",alerts)
