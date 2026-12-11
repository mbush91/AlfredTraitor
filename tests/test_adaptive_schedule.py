import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

from alfred.config import Settings
from alfred.preflight import DeploymentConfig, configuration_report
from alfred.store import Store
from alfred.order_journal import OrderJournal
from alfred.ai_budget import DailyBudget


class AdaptiveScheduleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "db"
        self.now = 1796976000
        self.env = dict(CYCLE_INTERVAL_SECONDS="600",
                        ADAPTIVE_CADENCE_ENABLED="true",
                        ADAPTIVE_MIN_INTERVAL_SECONDS="60",
                        ADAPTIVE_MAX_INTERVAL_SECONDS="1800")

    def test_configuration_opt_in_and_ordered_bounds(self):
        self.assertFalse(Settings.from_env({}).adaptive_cadence.enabled)
        config = DeploymentConfig.from_env(self.env)
        self.assertEqual(configuration_report(config)["adaptive_cadence"],
                         dict(enabled=True,min_interval_seconds=60,max_interval_seconds=1800))
        for changes in (dict(ADAPTIVE_CADENCE_ENABLED="yes"),
                        dict(ADAPTIVE_MIN_INTERVAL_SECONDS="0"),
                        dict(ADAPTIVE_MIN_INTERVAL_SECONDS="601"),
                        dict(ADAPTIVE_MAX_INTERVAL_SECONDS="599"),
                        dict(ADAPTIVE_MAX_INTERVAL_SECONDS="86401"),
                        dict(ADAPTIVE_MAX_INTERVAL_SECONDS=""),
                        dict(ADAPTIVE_MIN_INTERVAL_SECONDS="1.5")):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                Settings.from_env(self.env | changes)

    def snapshot(self, store, positions=(), orders=()):
        store.record_portfolio_snapshot("test","observed","identity",
            datetime.fromtimestamp(self.now,timezone.utc).isoformat(),{},
            list(positions),list(orders))
        with store.connection:
            store.connection.execute("UPDATE portfolio_snapshots SET captured_at=?",
                (datetime.fromtimestamp(self.now,timezone.utc).isoformat(),))

    def schedule(self,store):
        from alfred.adaptive_schedule import AdaptiveSchedule
        settings=Settings.from_env(self.env)
        return AdaptiveSchedule(store,settings.adaptive_cadence,settings.interval_seconds)

    def test_reservation_and_completion_survive_restart_without_catchup(self):
        with Store(self.path) as store:
            scheduler=self.schedule(store)
            cid,due=scheduler.reserve(self.now)
            self.assertEqual(cid,f"adaptive:{self.now}")
            self.assertEqual(due,self.now+60)
            self.assertEqual(scheduler.reserve(self.now+1),(None,due))
            self.assertEqual(scheduler.reserve(self.now-1),(None,due))
            self.assertEqual(scheduler.finish(cid,self.now+10,1800,"flat"),self.now+1810)
        with Store(self.path) as store:
            scheduler=self.schedule(store)
            self.assertEqual(scheduler.reserve(self.now+1800),(None,self.now+1810))
            cid,due=scheduler.reserve(self.now+10000)
            self.assertEqual(cid,f"adaptive:{self.now+10000}")
            self.assertEqual(due,self.now+10060)
            with self.assertRaises(ValueError):
                scheduler.finish(cid,self.now+10001,1801,"flat")
            self.assertEqual(scheduler.reserve(self.now+10001),(None,due))

    def test_local_signals_prioritize_exposure_and_uncertainty_over_budget(self):
        with Store(self.path) as store:
            scheduler=self.schedule(store)
            self.assertEqual(scheduler.choose(self.now),(600,"snapshot_unavailable"))
            self.snapshot(store)
            self.assertEqual(scheduler.choose(self.now),(1800,"flat"))
            budget=DailyBudget(store.connection,Decimal("1"),
                now=lambda:datetime.fromtimestamp(self.now,timezone.utc))
            self.assertEqual(scheduler.choose(self.now,Decimal("1"),Decimal("0.2")),
                             (600,"flat_budget_available"))
            budget.reserve(Decimal("0.9"))
            self.assertEqual(scheduler.choose(self.now,Decimal("1"),Decimal("0.2")),
                             (1800,"budget_low"))
            budget.reserve(Decimal("0.1"))
            self.assertEqual(scheduler.choose(self.now,Decimal("1")),(1800,"budget_exhausted"))
            journal=OrderJournal(store)
            journal.register("pending","ABC","buy","1","10")
            self.assertEqual(scheduler.choose(self.now,Decimal("1")),(60,"unresolved_orders"))
            journal.mark_not_submitted("pending")
            with store.connection:
                store.connection.execute("UPDATE portfolio_snapshots SET positions_json=?",
                    ('[{"symbol":"ABC","qty":"2"}]',))
            self.assertEqual(scheduler.choose(self.now,Decimal("1")),(60,"exposure"))
            self.assertEqual(scheduler.choose(self.now+601),(60,"exposure"))
            with store.connection:
                store.connection.execute("UPDATE paper_order_intents SET status='corrupt'")
            self.assertEqual(scheduler.choose(self.now),(60,"order_evidence_unavailable"))

    def test_cli_once_respects_durable_adaptive_due_without_provider_calls(self):
        from alfred.__main__ import run_scheduler
        config=DeploymentConfig.from_env(self.env | dict(DATABASE_PATH=str(self.path)))
        with patch("alfred.__main__.time.time",return_value=self.now), \
             patch("alfred.__main__.signal.signal"), patch("alfred.__main__.Heartbeat"), \
             patch("alfred.__main__.run_monitored_cycle",return_value=True) as run:
            run_scheduler(config,True,self.path)
            run_scheduler(config,True,self.path)
            run.assert_called_once()
        with Store(self.path) as store:
            row=store.connection.execute("SELECT next_due,reason FROM adaptive_schedule").fetchone()
            self.assertEqual(tuple(row),(self.now+600,"snapshot_unavailable"))

    def test_terminal_fill_after_snapshot_prevents_flat_backoff(self):
        with Store(self.path) as store:
            self.snapshot(store)
            stamp=datetime.fromtimestamp(self.now+1,timezone.utc).isoformat()
            journal=OrderJournal(store)
            with patch("alfred.order_journal._now",return_value=stamp):
                journal.register("filled","ABC","buy","1","10")
                journal.acknowledge("filled",dict(id="broker-filled",client_order_id="filled",
                    symbol="ABC",side="buy",type="limit",qty="1",limit_price="10",
                    status="filled",filled_qty="1"))
            self.assertEqual(self.schedule(store).choose(self.now+2),(60,"order_state_changed"))

    def test_snapshot_within_current_second_is_fresh(self):
        with Store(self.path) as store:
            self.snapshot(store)
            with store.connection:
                store.connection.execute("UPDATE portfolio_snapshots SET captured_at=?",
                    (datetime.fromtimestamp(self.now+0.5,timezone.utc).isoformat(),))
            self.assertEqual(self.schedule(store).choose(self.now),(1800,"flat"))
