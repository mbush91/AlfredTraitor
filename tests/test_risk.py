import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from alfred.risk import RiskPolicy, RiskSettings, OrderProposal, RiskContext


class RiskTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.stop = Path(tmp.name) / "STOP"
        self.now = datetime(2026, 11, 30, 19, 0, tzinfo=timezone.utc)
        self.env = {
            "PAPER_EXECUTION_ENABLED": "true",
            "RISK_MAX_ORDER_NOTIONAL": "200",
            "RISK_MAX_POSITION_PCT": "20",
            "RISK_MAX_GROSS_PCT": "80",
            "RISK_MAX_DAILY_LOSS_PCT": "3",
            "RISK_MAX_QUOTE_AGE_SECONDS": "30",
            "RISK_MAX_SNAPSHOT_AGE_SECONDS": "30",
            "RISK_MAX_PRICE_DEVIATION_PCT": "2",
            "RISK_KILL_SWITCH_PATH": str(self.stop),
        }
        self.policy = RiskPolicy(RiskSettings.from_env(self.env))
        self.proposal = OrderProposal("ABC", "buy", "1", "100")
        self.context = RiskContext(
            mode="test", snapshot_at=self.now, clock_at=self.now,
            quote_at=self.now, market_open=True, reconciled=True,
            account={"status":"ACTIVE","trading_blocked":False,
                     "cash":"1000","buying_power":"2000","equity":"1000",
                     "last_equity":"1000"},
            positions=[], open_orders=[], pending_intents=[],
            quote_symbol="ABC", bid="99", ask="100", tradable=True,
        )

    def check(self, proposal=None, context=None, policy=None):
        return (policy or self.policy).evaluate(
            proposal or self.proposal, context or self.context, self.now)

    def test_valid_paper_proposal(self):
        self.assertTrue(self.check().allowed)

    def test_default_disabled_and_explicit_limits_required(self):
        disabled = RiskPolicy(RiskSettings.from_env({}))
        self.assertEqual(self.check(policy=disabled).code, "disabled")
        for key in self.env:
            if key == "PAPER_EXECUTION_ENABLED":
                continue
            env = dict(self.env)
            del env[key]
            with self.subTest(key=key), self.assertRaises(ValueError):
                RiskSettings.from_env(env)
        for value in ("NaN", "0", "-1", "1e100000"):
            with self.assertRaises(ValueError):
                RiskSettings.from_env(dict(self.env, RISK_MAX_ORDER_NOTIONAL=value))

    def test_live_kill_switch_and_unreconciled_state_block(self):
        self.assertEqual(self.check(context=replace(self.context, mode="live")).code, "mode")
        self.assertEqual(self.check(context=replace(self.context, reconciled=False)).code, "reconciliation")
        self.stop.touch()
        self.assertEqual(self.check().code, "kill_switch")
        self.stop.unlink()
        self.stop.symlink_to(self.stop.parent / "missing")
        self.assertEqual(self.check().code, "kill_switch")

    def test_stale_future_or_naive_evidence_and_closed_market(self):
        for field in ("snapshot_at", "clock_at", "quote_at"):
            for stamp in (self.now-timedelta(seconds=31), self.now+timedelta(seconds=1),
                          self.now.replace(tzinfo=None)):
                self.assertFalse(self.check(context=replace(self.context, **{field:stamp})).allowed)
        self.assertEqual(self.check(context=replace(self.context, market_open=False)).code, "market_closed")

    def test_cash_buying_power_and_daily_loss(self):
        for key, val, code in (("cash","99","funds"),("buying_power","99","funds"),
                               ("last_equity","1040","daily_loss"),
                               ("status","INACTIVE","account"),("trading_blocked",True,"account")):
            context = replace(self.context, account=dict(self.context.account, **{key:val}))
            self.assertEqual(self.check(context=context).code, code)

    def test_notional_position_and_gross_caps(self):
        self.assertEqual(self.check(proposal=replace(self.proposal, qty="3")).code, "order_cap")
        position = {"symbol":"ABC","qty":"2","market_value":"200"}
        self.assertEqual(self.check(context=replace(self.context, positions=[position])).code, "position_cap")
        position = {"symbol":"XYZ","qty":"8","market_value":"750"}
        self.assertEqual(self.check(context=replace(self.context, positions=[position])).code, "gross_cap")

    def test_sell_cannot_open_short_or_exceed_holdings(self):
        sell = replace(self.proposal, side="sell")
        self.assertEqual(self.check(proposal=sell).code, "holdings")
        context = replace(self.context, positions=[{"symbol":"ABC","qty":"1","market_value":"100"}])
        self.assertTrue(self.check(proposal=sell, context=context).allowed)
        self.assertEqual(self.check(proposal=replace(sell, qty="2"), context=context).code, "holdings")

    def test_pending_or_open_orders_conservatively_block(self):
        for field in ("open_orders","pending_intents"):
            self.assertEqual(self.check(context=replace(self.context, **{field:[{}]})).code, "outstanding_orders")

    def test_bad_quote_invalid_proposal_and_untradable_asset(self):
        for changes in ({"quote_symbol":"XYZ"},{"bid":"101"},{"ask":"0"},{"tradable":False}):
            self.assertFalse(self.check(context=replace(self.context, **changes)).allowed)
        for changes in ({"qty":"NaN"},{"qty":"0.5"},{"symbol":"abc"},{"side":"short"},{"limit_price":"0"}):
            self.assertFalse(self.check(proposal=replace(self.proposal, **changes)).allowed)
        self.assertEqual(self.check(proposal=replace(self.proposal, limit_price="110")).code, "price_band")

    def test_malformed_account_or_positions_fail_closed(self):
        for account in ({}, dict(self.context.account, equity="NaN"),
                        dict(self.context.account, last_equity="0")):
            self.assertFalse(self.check(context=replace(self.context, account=account)).allowed)
        pos = {"symbol":"ABC","qty":"1","market_value":"100"}
        for positions in ([pos,pos], [dict(pos,qty="-1")], [dict(pos,market_value="0")]):
            self.assertFalse(self.check(context=replace(self.context, positions=positions)).allowed)
