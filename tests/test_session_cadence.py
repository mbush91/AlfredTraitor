import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

from alfred.alpaca import AlpacaConfig
from alfred.config import Settings
from alfred.preflight import DeploymentConfig, configuration_report
from alfred.store import Store
from alfred.adaptive_schedule import AdaptiveSchedule


class SessionCadenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/"db"
        self.now = 1796976000
        self.env = dict(AI_AGENT_ENABLED="true",AI_MODEL="fixture",
            ADAPTIVE_CADENCE_ENABLED="true",CYCLE_INTERVAL_SECONDS="600",
            ADAPTIVE_MIN_INTERVAL_SECONDS="60",ADAPTIVE_MAX_INTERVAL_SECONDS="1800",
            MARKET_SESSION_CADENCE_ENABLED="true")
        self.broker = Mock(config=AlpacaConfig("test","fake","fake"))

    def stamp(self, seconds):
        return datetime.fromtimestamp(self.now+seconds,timezone.utc).isoformat()

    def clock(self, *, opened=False, opening=900):
        return dict(timestamp=self.stamp(0),is_open=opened,
            next_open=self.stamp(86400 if opened else opening),
            next_close=self.stamp(3600 if opened else opening+23400))

    def test_opt_in_validation(self):
        self.assertFalse(Settings.from_env({}).market_session_cadence_enabled)
        self.assertTrue(Settings.from_env(self.env).market_session_cadence_enabled)
        for changes in (dict(MARKET_SESSION_CADENCE_ENABLED="yes"),
                        dict(ADAPTIVE_CADENCE_ENABLED="false"),
                        dict(AI_AGENT_ENABLED="false"),
                        dict(ALPACA_MONITOR_ENABLED="true")):
            with self.subTest(changes=changes),self.assertRaises(ValueError):
                Settings.from_env(self.env | changes)
        self.assertTrue(Settings.from_env(self.env | dict(ALPACA_MONITOR_ENABLED="true",
            MONITOR_INTERVAL_SECONDS="60")).market_session_cadence_enabled)

    def scheduler(self,store):
        settings=Settings.from_env(self.env)
        return AdaptiveSchedule(store,settings.adaptive_cadence,settings.interval_seconds)

    def snapshot(self,store,positions=()):
        store.record_portfolio_snapshot("test","observed","identity",self.stamp(0),{},list(positions),[])
        with store.connection:
            store.connection.execute("UPDATE portfolio_snapshots SET captured_at=?",(self.stamp(0),))

    def test_closed_session_backoff_bounded_by_next_open_and_operator_limits(self):
        with Store(self.path) as store:
            self.snapshot(store)
            schedule=self.scheduler(store)
            for opening,expected in ((900,900),(100000,1800),(15,60),(120,120)):
                self.broker.clock.return_value=self.clock(opening=opening)
                self.assertEqual(schedule.choose_with_session(self.now,self.broker),
                                 (expected,"market_closed"))
            self.assertEqual(self.broker.clock.call_count,4)
            self.broker.clock.return_value=self.clock(opened=True)
            self.assertEqual(schedule.choose_with_session(self.now,self.broker),(600,"market_open"))
            cycle,_=schedule.reserve(self.now)
            self.assertEqual(schedule.finish(cycle,self.now,900,"market_closed"),self.now+900)
            self.assertEqual(schedule.reserve(self.now+899),(None,self.now+900))

    def test_no_clock_call_for_uncertain_or_exposed_portfolio(self):
        with Store(self.path) as store:
            schedule=self.scheduler(store)
            self.assertEqual(schedule.choose_with_session(self.now,self.broker),
                             (600,"snapshot_unavailable"))
            self.snapshot(store,[{"symbol":"ABC","qty":"1"}])
            self.assertEqual(schedule.choose_with_session(self.now,self.broker),(60,"exposure"))
            self.broker.clock.assert_not_called()

    def test_invalid_clock_does_not_extend_delay_and_never_leaks_payload(self):
        with Store(self.path) as store:
            self.snapshot(store)
            schedule=self.scheduler(store)
            for payload in (None,self.clock() | dict(is_open="false"),
                    self.clock() | dict(timestamp=self.stamp(-61)),
                    self.clock() | dict(timestamp=self.stamp(61)),
                    self.clock() | dict(next_open=self.stamp(-1)),
                    self.clock() | dict(next_close=self.stamp(10)),
                    self.clock() | dict(next_open="secret")):
                self.broker.clock.return_value=payload
                self.assertEqual(schedule.choose_with_session(self.now,self.broker),
                                 (600,"market_clock_unavailable"))
            self.broker.clock.side_effect=RuntimeError("secret")
            self.assertEqual(schedule.choose_with_session(self.now,self.broker),
                             (600,"market_clock_unavailable"))

    def test_scheduler_uses_clock_only_when_enabled_and_due(self):
        from alfred.__main__ import run_scheduler
        env=self.env | dict(DATABASE_PATH=str(self.path),
            ALPACA_MONITOR_ENABLED="true",MONITOR_INTERVAL_SECONDS="60",
            ALPACA_PAPER_KEY="fake",ALPACA_PAPER_SECRET="fake",OPENAI_API_KEY="fake",
            AI_MAX_INPUT_TOKENS="10000",AI_MAX_OUTPUT_TOKENS="64",
            AI_CYCLE_BUDGET_USD="0.01",AI_INPUT_USD_PER_MTOK="1",
            AI_OUTPUT_USD_PER_MTOK="1",AI_REASONING_EFFORT="none")
        config=DeploymentConfig.from_env(env)
        self.assertTrue(configuration_report(config)["market_session_cadence_enabled"])
        self.broker.config=config.broker
        self.broker.clock.return_value=self.clock()
        def monitor(engine,cycle,monitor):
            if not engine.store.has_portfolio_snapshot("test","observed"):
                self.snapshot(engine.store)
            return True
        with patch("alfred.__main__.time.time",return_value=self.now), \
             patch("alfred.__main__.signal.signal"),patch("alfred.__main__.Heartbeat"), \
             patch("alfred.__main__.AlpacaClient",return_value=self.broker), \
             patch("alfred.__main__.run_monitored_cycle",side_effect=monitor), \
             patch("alfred.__main__.OpenAIAgent") as adapter:
            adapter.return_value.return_value=dict(type="finish",summary="done")
            run_scheduler(config,True,self.path)
            run_scheduler(config,True,self.path)
            adapter.assert_called_once()
            self.broker.clock.assert_called_once()
        with Store(self.path) as store:
            self.assertEqual(tuple(store.connection.execute(
                "SELECT next_due,reason FROM adaptive_schedule").fetchone()),
                (self.now+900,"market_closed"))
        self.broker.submit_limit_order.assert_not_called()
        self.broker.cancel_order.assert_not_called()

    def test_open_market_preserves_budget_backoff_and_closed_market_caps_it(self):
        from alfred.ai_budget import DailyBudget
        with Store(self.path) as store:
            self.snapshot(store)
            budget=DailyBudget(store.connection,Decimal("1"),
                now=lambda:datetime.fromtimestamp(self.now,timezone.utc))
            budget.reserve(Decimal("0.95"))
            schedule=self.scheduler(store)
            self.broker.clock.return_value=self.clock(opened=True)
            self.assertEqual(schedule.choose_with_session(self.now,self.broker,
                Decimal("1"),Decimal("0.1")),(1800,"budget_low"))
            self.broker.clock.return_value=self.clock(opening=120)
            self.assertEqual(schedule.choose_with_session(self.now,self.broker,
                Decimal("1"),Decimal("0.1")),(120,"market_closed"))
            self.broker.clock.return_value=self.clock() | dict(
                timestamp=self.stamp(-30),next_open=self.stamp(-1))
            self.assertEqual(schedule.choose_with_session(self.now,self.broker),
                             (600,"market_clock_unavailable"))
            self.broker.clock.reset_mock()
            self.broker.config=AlpacaConfig("live","fake","fake")
            self.assertEqual(schedule.choose_with_session(self.now,self.broker),
                             (600,"market_clock_unavailable"))
            self.broker.clock.assert_not_called()
