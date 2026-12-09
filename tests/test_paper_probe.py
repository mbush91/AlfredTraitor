import json
import unittest
from unittest.mock import Mock

from alfred.alpaca import PAPER_URL, BrokerError
from alfred.paper_probe import PaperProbeError, probe_paper


class PaperProbeTests(unittest.TestCase):
    def setUp(self):
        self.env = {"ALPACA_PAPER_KEY": "private-key",
                    "ALPACA_PAPER_SECRET": "private-secret"}
        self.account = {"id": "private-account", "status": "ACTIVE",
                        "trading_blocked": False, "cash": "100",
                        "equity": "100", "buying_power": "100"}
        self.positions = [{"symbol": "PRIVATE", "qty": "1", "market_value": "10"}]
        self.orders = [{"id": "private-order", "client_order_id": "private-client",
                        "symbol": "PRIVATE", "side": "sell", "status": "new",
                        "qty": "1", "filled_qty": "0"}]
        self.clock = {"timestamp": "2026-01-01T15:00:00+00:00", "is_open": False}

    def transport(self):
        return Mock(side_effect=[self.account, self.positions, self.orders, self.clock])

    def test_exact_read_only_endpoints_and_redacted_result(self):
        transport = self.transport()
        result = probe_paper(self.env, transport)
        self.assertEqual([(c.args[0], c.args[1], c.args[3]) for c in transport.call_args_list],
                         [("GET", PAPER_URL + path, None) for path in
                          ("/v2/account", "/v2/positions", "/v2/orders?status=open&limit=500", "/v2/clock")])
        self.assertTrue(result["paper_reads_verified"])
        self.assertTrue(result["account_active_unblocked"])
        self.assertFalse(result["market_open_reported"])
        self.assertFalse(result["execution_readiness_verified"])
        self.assertNotIn("private", json.dumps(result).lower())

    def test_no_live_or_write_enabled_configuration(self):
        for env in (dict(self.env, TRADING_MODE="live"),
                    dict(self.env, ALPACA_LIVE_WRITES_ENABLED="true"),
                    dict(self.env, PAPER_EXECUTION_ENABLED="true"),
                    dict(self.env, ALPACA_PAPER_SECRET="")):
            transport = self.transport()
            with self.assertRaises(PaperProbeError):
                probe_paper(env, transport)
            transport.assert_not_called()

    def test_blocked_account_is_reported_without_claiming_readiness(self):
        self.account["trading_blocked"] = True
        result = probe_paper(self.env, self.transport())
        self.assertTrue(result["paper_reads_verified"])
        self.assertFalse(result["account_active_unblocked"])

    def test_invalid_or_truncated_portfolio_fails_before_clock(self):
        for orders in ([{"id": "private-invalid"}], self.orders * 500):
            transport = Mock(side_effect=[self.account, self.positions, orders, self.clock])
            with self.assertRaises(PaperProbeError) as ctx:
                probe_paper(self.env, transport)
            self.assertEqual(transport.call_count, 3)
            self.assertNotIn("private", str(ctx.exception))

    def test_invalid_clock_fails(self):
        for clock in ({"timestamp": "bad", "is_open": False},
                      {"timestamp": self.clock["timestamp"], "is_open": "false"}):
            transport = Mock(side_effect=[self.account, self.positions, self.orders, clock])
            with self.assertRaises(PaperProbeError):
                probe_paper(self.env, transport)
            self.assertEqual(transport.call_count, 4)

    def test_transport_failure_sanitized_and_not_retried(self):
        transport = Mock(side_effect=BrokerError("private-response"))
        with self.assertRaises(PaperProbeError) as ctx:
            probe_paper(self.env, transport)
        self.assertNotIn("private", str(ctx.exception))
        transport.assert_called_once()
