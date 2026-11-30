import unittest
from decimal import Decimal
from unittest.mock import patch
from alfred.alpaca import AlpacaConfig, AlpacaClient, BrokerError, _NoRedirect, http_transport

class BrokerSafetyTests(unittest.TestCase):
    def test_live_stays_read_only_even_with_flag(self):
        cfg = AlpacaConfig.from_env({"TRADING_MODE":"live","ALPACA_LIVE_KEY":"k",
            "ALPACA_LIVE_SECRET":"s","ALPACA_LIVE_WRITES_ENABLED":"true","ALPACA_MAX_ORDER_NOTIONAL":"100"})
        def no_transport(*args):
            self.fail("Live mutation reached transport")
        client = AlpacaClient(cfg,no_transport)
        with self.assertRaises(PermissionError):
            client.submit_limit_order("ABC","buy",Decimal("1"),Decimal("10"),"test")
        with self.assertRaises(PermissionError):
            client.cancel_order("test")

    def test_open_orders_clock_and_assets(self):
        calls=[]
        def transport(method,url,headers,body):
            calls.append((method,url))
            return []
        client=AlpacaClient(AlpacaConfig.from_env({"ALPACA_PAPER_KEY":"k","ALPACA_PAPER_SECRET":"s"}),transport)
        client.open_orders()
        client.clock()
        client.assets()
        self.assertEqual(calls,[
            ("GET","https://paper-api.alpaca.markets/v2/orders?status=open&limit=500"),
            ("GET","https://paper-api.alpaca.markets/v2/clock"),
            ("GET","https://paper-api.alpaca.markets/v2/assets?status=active")])

    def test_redirect_blocked(self):
        self.assertIsNone(_NoRedirect().redirect_request(None,None,302,"",{},"https://example.com"))

    def test_network_errors_are_sanitized(self):
        with patch("alfred.alpaca.build_opener") as factory:
            factory.return_value.open.side_effect=TimeoutError("secret-value")
            with self.assertRaises(BrokerError) as caught:
                http_transport("GET","https://paper-api.alpaca.markets/v2/account",{},None)
            self.assertNotIn("secret-value",str(caught.exception))

    def test_cancel_path_rejects_traversal(self):
        client=AlpacaClient(AlpacaConfig.from_env({"ALPACA_PAPER_KEY":"k","ALPACA_PAPER_SECRET":"s"}),lambda *a:self.fail("network"))
        for bad in ("../account","a/b","a?x=1",""):
            with self.assertRaises(ValueError):
                client.cancel_order(bad)
