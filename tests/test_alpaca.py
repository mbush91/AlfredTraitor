import unittest
from decimal import Decimal
from alfred.alpaca import AlpacaConfig, AlpacaClient

class AlpacaTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        def transport(method, url, headers, body):
            self.calls.append((method,url,headers,body))
            return {"ok": True}
        self.transport = transport

    def test_paper_never_uses_live_credentials(self):
        cfg = AlpacaConfig.from_env({"ALPACA_PAPER_KEY":"paper","ALPACA_PAPER_SECRET":"paper-secret",
            "ALPACA_LIVE_KEY":"live","ALPACA_LIVE_SECRET":"live-secret"})
        client = AlpacaClient(cfg,self.transport)
        client.account()
        self.assertEqual(self.calls[0][1],"https://paper-api.alpaca.markets/v2/account")
        self.assertEqual(self.calls[0][2]["APCA-API-KEY-ID"],"paper")
        self.assertNotIn("paper-secret",repr(cfg))

    def test_live_has_separate_credentials_and_read_only_default(self):
        cfg = AlpacaConfig.from_env({"TRADING_MODE":"live","ALPACA_LIVE_KEY":"live",
                                     "ALPACA_LIVE_SECRET":"secret"})
        client = AlpacaClient(cfg,self.transport)
        client.positions()
        self.assertEqual(self.calls[0][1],"https://api.alpaca.markets/v2/positions")
        with self.assertRaises(PermissionError):
            client.submit_limit_order("AAPL","buy",Decimal("1"),Decimal("100"),"test-id")
        with self.assertRaises(PermissionError):
            client.cancel_order("order-id")
        self.assertEqual(len(self.calls),1)

    def test_missing_and_mixed_credentials_fail(self):
        for env in ({},{"TRADING_MODE":"oops"},{"TRADING_MODE":"live","ALPACA_PAPER_KEY":"x","ALPACA_PAPER_SECRET":"y"},
                    {"ALPACA_PAPER_KEY":"x"}):
            with self.subTest(env=env), self.assertRaises(ValueError):
                AlpacaConfig.from_env(env)

    def test_paper_order_and_cancel(self):
        cfg = AlpacaConfig.from_env({"ALPACA_PAPER_KEY":"x","ALPACA_PAPER_SECRET":"y"})
        client = AlpacaClient(cfg,self.transport)
        client.submit_limit_order("AAPL","buy",Decimal("1"),Decimal("100"),"cycle-123")
        method,url,_,body = self.calls[0]
        self.assertEqual(method,"POST")
        self.assertTrue(url.endswith("/v2/orders"))
        self.assertEqual(body,{"symbol":"AAPL","side":"buy","qty":"1","type":"limit",
                              "limit_price":"100","time_in_force":"day","client_order_id":"cycle-123"})
        client.cancel_order("abc-123")
        self.assertEqual(self.calls[-1][0],"DELETE")

    def test_live_write_requires_explicit_limits_and_permission(self):
        env = {"TRADING_MODE":"live","ALPACA_LIVE_KEY":"live","ALPACA_LIVE_SECRET":"secret",
               "ALPACA_LIVE_WRITES_ENABLED":"true"}
        with self.assertRaises(ValueError):
            AlpacaConfig.from_env(env)
        env["ALPACA_MAX_ORDER_NOTIONAL"]="50"
        client = AlpacaClient(AlpacaConfig.from_env(env),self.transport)
        with self.assertRaises(ValueError):
            client.submit_limit_order("AAPL","buy",Decimal("1"),Decimal("100"),"test")
        self.assertEqual(self.calls,[])

    def test_invalid_orders_do_not_reach_transport(self):
        cfg = AlpacaConfig.from_env({"ALPACA_PAPER_KEY":"x","ALPACA_PAPER_SECRET":"y"})
        client = AlpacaClient(cfg,self.transport)
        for symbol,side,qty,price,cid in [
            ("AAPL","buy",Decimal("NaN"),Decimal("10"),"id"),
            ("AAPL","buy",Decimal("0"),Decimal("10"),"id"),
            ("AAPL","sell",Decimal("1"),Decimal("-1"),"id"),
            ("AAPL","short",Decimal("1"),Decimal("10"),"id"),
            ("AAPL","buy",Decimal("1"),Decimal("10"),""),
            ("../orders","buy",Decimal("1"),Decimal("10"),"id")]:
            with self.subTest(symbol=symbol,side=side), self.assertRaises(ValueError):
                client.submit_limit_order(symbol,side,qty,price,cid)
        self.assertEqual(self.calls,[])

    def test_order_lookup_escapes_query(self):
        client = AlpacaClient(AlpacaConfig.from_env({"ALPACA_PAPER_KEY":"x","ALPACA_PAPER_SECRET":"y"}),self.transport)
        client.order_by_client_id("abc&status=all")
        self.assertTrue(self.calls[-1][1].endswith("client_order_id=abc%26status%3Dall"))
