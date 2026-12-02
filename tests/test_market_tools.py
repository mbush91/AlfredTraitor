import unittest
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import urlsplit, parse_qs

from alfred.alpaca import AlpacaConfig, AlpacaClient
from alfred.market_tools import MarketData, MarketError, build_read_registry
from alfred.agent_runtime import AgentRuntime, AgentLimits
from alfred.store import Store


class MarketTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026,11,30,19,0,tzinfo=timezone.utc)
        self.config = AlpacaConfig("test","secret-key","secret-value")
        self.transport = Mock()
        self.data = MarketData(self.config,transport=self.transport,now=lambda:self.now)
        self.quote = {"symbol":"ABC","quote":{"t":"2026-11-30T18:59:59.123456789Z",
            "bp":99.5,"ap":100,"bs":10,"as":12,"private":"secret-value"}}
        self.bar = {"t":"2026-11-29T05:00:00Z","o":98,"h":101,"l":97,"c":100,"v":1000}
        self.broker = Mock()
        self.broker.config = self.config
        self.broker.account.return_value = {"id":"account-1","status":"ACTIVE",
            "trading_blocked":False,"cash":"1000","equity":"1100","buying_power":"1000",
            "account_number":"private"}
        self.broker.positions.return_value = [{"symbol":"ABC","qty":"1","market_value":"100"}]
        self.broker.open_orders.return_value = []
        self.broker.assets.return_value = [{"symbol":"ABC","name":"Alpha Corp",
            "class":"us_equity","status":"active","tradable":True,"exchange":"NYSE"},
            {"symbol":"XYZ","name":"Zeta Corp","class":"us_equity",
             "status":"active","tradable":False,"exchange":"NYSE"}]

    def test_quote_provenance_and_fixed_endpoint(self):
        self.transport.return_value=self.quote
        result=self.data.quote("ABC")
        self.assertEqual(result["bid"],"99.5")
        self.assertEqual(result["ask"],"100")
        self.assertEqual(result["feed"],"iex")
        self.assertEqual(result["source"],"alpaca")
        self.assertEqual(result["timestamp"],self.quote["quote"]["t"])
        self.assertEqual(result["retrieved_at"],self.now.isoformat())
        self.assertNotIn("secret",str(result))
        method,url,headers,body=self.transport.call_args.args
        self.assertEqual(method,"GET")
        self.assertEqual(url,"https://data.alpaca.markets/v2/stocks/ABC/quotes/latest?feed=iex")
        self.assertIsNone(body)
        self.assertEqual(headers["APCA-API-KEY-ID"],"secret-key")

    def test_bad_quote_and_invalid_symbol_rejected(self):
        for q in (dict(self.quote,symbol="XYZ"),
                  dict(self.quote,quote=dict(self.quote["quote"],bp=101)),
                  dict(self.quote,quote=dict(self.quote["quote"],ap=float("nan"))),
                  dict(self.quote,quote=dict(self.quote["quote"],t="2026-11-30T19:01:00Z")),
                  dict(self.quote,quote=dict(self.quote["quote"],t="2026-11-30T18:00:00Z"))):
            self.transport.return_value=q
            with self.assertRaises(MarketError):
                self.data.quote("ABC")
        self.transport.reset_mock()
        for symbol in ("../account","abc","ABC?feed=sip"):
            with self.assertRaises(MarketError):
                self.data.quote(symbol)
        self.transport.assert_not_called()

    def test_historical_bars_are_bounded_and_timestamped(self):
        self.transport.return_value={"symbol":"ABC","bars":[self.bar],"next_page_token":None}
        result=self.data.bars("ABC","1Day","2026-11-28T00:00:00Z","2026-11-30T00:00:00Z",10)
        self.assertEqual(result["bars"][0]["close"],"100")
        self.assertEqual(result["adjustment"],"raw")
        self.assertTrue(result["complete"])
        query=parse_qs(urlsplit(self.transport.call_args.args[1]).query)
        self.assertEqual(query["feed"],["iex"])
        self.assertEqual(query["limit"],["10"])
        self.assertEqual(query["sort"],["asc"])
        self.assertEqual(query["adjustment"],["raw"])

    def test_pagination_and_invalid_bars(self):
        self.transport.return_value={"symbol":"ABC","bars":[self.bar],"next_page_token":"more"}
        args=("ABC","1Day","2026-11-28T00:00:00Z","2026-11-30T00:00:00Z",10)
        self.assertFalse(self.data.bars(*args)["complete"])
        for bars in ([self.bar,self.bar],[dict(self.bar,h=90)],[dict(self.bar,v=-1)],
                     [dict(self.bar,t="2026-12-01T00:00:00Z")]):
            self.transport.return_value={"symbol":"ABC","bars":bars,"next_page_token":None}
            with self.assertRaises(MarketError):
                self.data.bars(*args)
        self.transport.reset_mock()
        for change in (("ABC","1Day",args[2],args[3],101),
                       ("ABC","1Day",args[2],"2026-12-01T00:00:00Z",10),
                       ("ABC","bad",args[2],args[3],10)):
            with self.assertRaises(MarketError):
                self.data.bars(*change)
        self.transport.assert_not_called()

    def test_registry_discovery_and_portfolio_are_read_only(self):
        with tempfile.TemporaryDirectory() as tmp, Store(Path(tmp)/"db") as store:
            tools=build_read_registry(self.broker,self.data,store).snapshot()
            self.assertEqual(set(tools),{"discover_assets","latest_quote","historical_bars","recent_news","portfolio_snapshot"})
            result=tools["discover_assets"].handler(query="alpha",offset=0,limit=10)
            self.assertEqual([a["symbol"] for a in result["assets"]],["ABC"])
            self.assertEqual(result["total_matches"],1)
            result=tools["portfolio_snapshot"].handler()
            self.assertEqual(result["account"]["equity"],"1100")
            self.assertEqual(result["positions"][0]["symbol"],"ABC")
            self.assertNotIn("private",str(result))
            self.assertNotIn("account-1",str(result))
            self.assertEqual(len(store.portfolio_history()),1)
            self.broker.account.return_value["id"]="changed"
            with self.assertRaises(ValueError):
                tools["portfolio_snapshot"].handler()
        self.broker.submit_limit_order.assert_not_called()
        self.broker.cancel_order.assert_not_called()

    def test_agent_selects_real_registered_tool(self):
        self.transport.return_value=self.quote
        with tempfile.TemporaryDirectory() as tmp, Store(Path(tmp)/"db") as store:
            registry=build_read_registry(self.broker,self.data,store)
            model=Mock(side_effect=[{"type":"tool","id":"q1","name":"latest_quote",
                "arguments":{"symbol":"ABC"}},{"type":"finish","summary":"Reviewed quote"}])
            runtime=AgentRuntime(store,registry,model,"fixture",("research",),AgentLimits())
            self.assertEqual(runtime.run("cycle").status,"completed")
            self.assertEqual(runtime.history("cycle")[0]["result"]["ask"],"100")

    def test_live_credentials_rejected_and_no_feed_fallback(self):
        with self.assertRaises(ValueError):
            MarketData(AlpacaConfig("live","key","secret"))
        self.transport.side_effect=RuntimeError("private response")
        with self.assertRaises(MarketError) as ctx:
            self.data.quote("ABC")
        self.assertNotIn("private",str(ctx.exception))
        self.transport.assert_called_once()
