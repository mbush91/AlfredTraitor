import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock
from alfred.alpaca import AlpacaClient, AlpacaConfig, BrokerError
from alfred.config import Settings
from alfred.engine import Engine
from alfred.portfolio import PortfolioMonitor, run_monitored_cycle, SnapshotError
from alfred.store import Store

def broker():
    b = Mock()
    b.config.mode = "test"
    b.account.return_value = {"id":"account-1","status":"ACTIVE","cash":"1000",
        "equity":"1500","buying_power":"1000","trading_blocked":False,
        "account_number":"private-number"}
    b.positions.return_value = [{"symbol":"ABC","qty":"5","market_value":"500",
        "avg_entry_price":"90","unrealized_pl":"50"}]
    b.open_orders.return_value = [{"id":"order-1","client_order_id":"local-1",
        "symbol":"ABC","side":"sell","status":"partially_filled","qty":"2","filled_qty":"1"}]
    return b

class PortfolioTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)/"journal.db"
        self.settings = Settings.from_env({})
        self.broker = broker()

    def test_persist_allowlisted_snapshot_and_partial_fill(self):
        with Store(self.path) as store:
            result = PortfolioMonitor(self.broker, store).capture("cycle-1")
            self.assertTrue(result)
        with Store(self.path) as store:
            rows = store.portfolio_history()
            self.assertEqual(len(rows),1)
            row = rows[0]
            self.assertEqual(row["mode"],"test")
            self.assertEqual(row["account"]["equity"],"1500")
            self.assertEqual(row["positions"][0]["qty"],"5")
            self.assertEqual(row["orders"][0]["filled_qty"],"1")
            self.assertNotIn("private-number",str(row))
            self.assertNotIn("account-1",str(row))
        self.broker.submit_limit_order.assert_not_called()

    def test_duplicate_cycle_does_not_poll_again(self):
        with Store(self.path) as store:
            monitor=PortfolioMonitor(self.broker,store)
            self.assertTrue(monitor.capture("cycle-1"))
            self.assertFalse(monitor.capture("cycle-1"))
            self.broker.account.assert_called_once()
            self.assertEqual(len(store.portfolio_history()),1)

    def test_partial_failure_is_atomic_and_audited(self):
        self.broker.open_orders.side_effect=BrokerError("unavailable")
        with Store(self.path) as store:
            engine=Engine(self.settings,store)
            self.assertTrue(run_monitored_cycle(engine,"cycle-1",PortfolioMonitor(self.broker,store)))
            self.assertEqual(store.portfolio_history(),[])
            self.assertEqual(store.history()[0]["action"],"HOLD")
            self.assertIn("unavailable",store.history()[0]["rationale"].lower())
            self.broker.submit_limit_order.assert_not_called()

    def test_invalid_or_truncated_snapshot_rejected(self):
        for orders in ([{"id":"bad"}], [self.broker.open_orders.return_value[0]]*500):
            with self.subTest(count=len(orders)), Store(self.path) as store:
                self.broker.open_orders.return_value=orders
                with self.assertRaises(SnapshotError):
                    PortfolioMonitor(self.broker,store).capture("bad")
                self.assertEqual(store.portfolio_history(),[])

    def test_nonfinite_account_value_rejected(self):
        self.broker.account.return_value["equity"]="NaN"
        with Store(self.path) as store, self.assertRaises(SnapshotError):
            PortfolioMonitor(self.broker,store).capture("bad")

    def test_live_monitor_rejected(self):
        self.broker.config.mode="live"
        with Store(self.path) as store, self.assertRaises(ValueError):
            PortfolioMonitor(self.broker,store)

    def test_account_change_rejected(self):
        with Store(self.path) as store:
            monitor=PortfolioMonitor(self.broker,store)
            monitor.capture("first")
            self.broker.account.return_value["id"]="different"
            with self.assertRaises(SnapshotError):
                monitor.capture("second")
            self.assertEqual(len(store.portfolio_history()),1)

    def test_successful_cycle_still_holds(self):
        with Store(self.path) as store:
            engine=Engine(self.settings,store)
            monitor=PortfolioMonitor(self.broker,store)
            self.assertTrue(run_monitored_cycle(engine,"cycle",monitor))
            self.assertFalse(run_monitored_cycle(engine,"cycle",monitor))
            self.assertEqual(len(store.portfolio_history()),1)
            self.assertEqual(store.history()[0]["action"],"HOLD")
            self.broker.submit_limit_order.assert_not_called()

    def test_monitor_configuration_explicit_and_fail_closed(self):
        self.assertFalse(Settings.from_env({}).monitor_enabled)
        self.assertTrue(Settings.from_env({"ALPACA_MONITOR_ENABLED":"true"}).monitor_enabled)
        with self.assertRaises(ValueError):
            Settings.from_env({"ALPACA_MONITOR_ENABLED":"maybe"})
