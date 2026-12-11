import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from alfred.dashboard import dashboard_data, render_dashboard
from alfred.store import Store


class DashboardAnalyticsTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"journal.db"
        self.start=datetime(2026,1,1,tzinfo=timezone.utc)
        self.now=self.start+timedelta(days=2)

    def snapshot(self,store,n,equity="1000",cash="800",positions=(),seconds=None):
        stamp=(self.start+timedelta(seconds=n*60 if seconds is None else seconds)).isoformat()
        store.record_portfolio_snapshot("test",str(n),"private-hash",stamp,
            dict(equity=equity,cash=cash,buying_power="2000"),list(positions),[])
        with store.connection:
            store.connection.execute("UPDATE portfolio_snapshots SET captured_at=? WHERE cycle_id=?",
                                     (stamp,str(n)))

    def test_equity_series_and_signed_exposure(self):
        with Store(self.path) as store:
            self.snapshot(store,0,equity="900")
            self.snapshot(store,1,equity="1100",seconds=120)
            self.snapshot(store,2,equity="1000",cash="800",seconds=600,positions=[
                dict(symbol="ABC",qty="3",market_value="300",avg_entry_price="90",unrealized_pl="30"),
                dict(symbol="XYZ",qty="-2",market_value="-100",avg_entry_price="60",unrealized_pl="20")])
        report=dashboard_data(self.path,now=self.now)
        series=report["equity_series"]
        self.assertEqual(series["status"],"ok")
        self.assertEqual([p["equity"] for p in series["items"]],["900","1100","1000"])
        self.assertEqual(report["performance"]["equity_change_usd"],"100")
        allocation=report["allocation"]
        self.assertEqual(allocation["status"],"ok")
        self.assertEqual(allocation["gross_market_value_usd"],"400")
        self.assertEqual(allocation["net_market_value_usd"],"200")
        self.assertEqual(Decimal(allocation["gross_equity_ratio"]),Decimal("0.4"))
        self.assertEqual(Decimal(allocation["cash_equity_ratio"]),Decimal("0.8"))
        self.assertEqual([p["symbol"] for p in allocation["items"]],["ABC","XYZ"])
        self.assertEqual(Decimal(allocation["items"][1]["equity_ratio"]),Decimal("-0.1"))
        self.assertFalse(allocation["broker_refreshed"])
        self.assertFalse(series["cash_flow_adjusted"])
        html=render_dashboard(report)
        self.assertIn("<svg",html)
        self.assertIn("Equity history",html)
        self.assertIn("Gross exposure",html)
        self.assertIn("XYZ",html)
        self.assertIn("-10.00%",html)
        self.assertNotIn("private-hash",html)

    def test_history_and_positions_bounded_without_partial_totals(self):
        with Store(self.path) as store:
            for n in range(105):
                self.snapshot(store,n,equity=str(1000+n),positions=[
                    dict(symbol=f"A{i}",qty="1",market_value=str(i+1)) for i in range(30)])
        report=dashboard_data(self.path,now=self.now)
        self.assertEqual(len(report["equity_series"]["items"]),100)
        self.assertTrue(report["equity_series"]["truncated"])
        self.assertEqual(report["equity_series"]["items"][0]["equity"],"1005")
        allocation=report["allocation"]
        self.assertEqual(allocation["position_count"],30)
        self.assertTrue(allocation["truncated"])
        self.assertEqual(len(allocation["items"]),20)
        self.assertEqual(allocation["items"][0]["symbol"],"A29")
        self.assertEqual(allocation["gross_market_value_usd"],"465")

    def test_missing_or_invalid_evidence_not_zero_and_not_leaked(self):
        with Store(self.path) as store:
            empty=dashboard_data(self.path,now=self.now)
            self.assertEqual(empty["equity_series"]["status"],"not_observed")
            self.assertEqual(empty["allocation"]["status"],"not_observed")
            self.snapshot(store,0,positions=[dict(symbol="ABC",qty="1",market_value="100")])
            self.snapshot(store,1,positions=[dict(symbol="ABC",qty="1",market_value="private-bad")])
            report=dashboard_data(self.path,now=self.now)
            self.assertEqual(report["allocation"]["status"],"unavailable")
            self.assertEqual(report["equity_series"]["status"],"ok")
            self.assertNotIn("private-bad",render_dashboard(report))
            with store.connection:
                store.connection.execute("UPDATE portfolio_snapshots SET account_json='private-bad'")
            report=dashboard_data(self.path,now=self.now)
            self.assertEqual(report["equity_series"]["status"],"unavailable")
            self.assertEqual(report["allocation"]["status"],"unavailable")

    def test_nonpositive_equity_no_ratio_and_duplicate_symbols_rejected(self):
        with Store(self.path) as store:
            self.snapshot(store,0,equity="0",cash="-10",positions=[dict(symbol="ABC",qty="1",market_value="10")])
            report=dashboard_data(self.path,now=self.now)
            self.assertEqual(report["allocation"]["status"],"ok")
            self.assertIsNone(report["allocation"]["gross_equity_ratio"])
            self.assertIsNone(report["allocation"]["items"][0]["equity_ratio"])
            self.snapshot(store,1,positions=[dict(symbol="ABC",qty="1",market_value="10")]*2)
            self.assertEqual(dashboard_data(self.path,now=self.now)["allocation"]["status"],"unavailable")

    def test_elapsed_spacing_constant_equity_and_model_payload_unchanged(self):
        from alfred.performance import portfolio_performance
        with Store(self.path) as store:
            for n,seconds in enumerate((0,100,400)):
                self.snapshot(store,n,seconds=seconds)
            perf=portfolio_performance(store,100,now=self.now)
            self.assertNotIn("series",perf)
        html=render_dashboard(dashboard_data(self.path,now=self.now))
        self.assertIn('points="22.00,90.00 191.00,90.00 698.00,90.00"',html)

    def test_oversized_or_inconsistent_positions_do_not_report_partial_totals(self):
        with Store(self.path) as store:
            self.snapshot(store,0,positions=[dict(symbol=f"A{i}",qty="1",market_value="1")
                                            for i in range(1001)])
            report=dashboard_data(self.path,now=self.now)["allocation"]
            self.assertEqual(report["status"],"unavailable")
            self.assertIsNone(report["gross_market_value_usd"])
            self.assertEqual(report["items"],[])
            self.snapshot(store,1,positions=[dict(symbol="ABC",qty="-1",market_value="10")])
            report=dashboard_data(self.path,now=self.now)["allocation"]
            self.assertEqual(report["status"],"unavailable")
            self.assertIsNone(report["net_market_value_usd"])
