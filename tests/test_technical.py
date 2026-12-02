import hashlib
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

from alfred.alpaca import AlpacaConfig
from alfred.market_tools import MarketError
from alfred.scheduled_agent import ScheduledAgent
from alfred.store import Store


class TechnicalTests(unittest.TestCase):
    def setUp(self):
        from alfred.technical import indicators
        self.indicators = indicators
        self.market = Mock()
        self.market.config = AlpacaConfig("test","key","secret")
        self.first = datetime(2026,12,1,14,30,tzinfo=timezone.utc)
        self.last = self.first + timedelta(minutes=40)
        self.market.now.return_value = self.last + timedelta(minutes=1)
        self.rows = [self.bar(i, 100+i, 1000 if i<39 else 2000) for i in range(41)]

    def bar(self, i, close, volume):
        return {"timestamp":(self.first+timedelta(minutes=i)).isoformat(),
                "open":str(close),"high":str(close),"low":str(close),
                "close":str(close),"volume":str(volume)}

    def response(self, **overrides):
        return dict({"source":"alpaca","feed":"iex","symbol":"ABC",
                     "retrieved_at":self.market.now.return_value.isoformat(),
                     "currency":"USD","timeframe":"1Min","start":self.first.isoformat(),
                     "end":self.last.isoformat(),"adjustment":"raw","complete":True,
                     "bars":self.rows},**overrides)

    def calculate(self, period=5):
        return self.indicators(self.market,"ABC","1Min",self.first.isoformat(),
                               self.last.isoformat(),period)

    def test_rising_series_and_exclusion_of_incomplete_bar(self):
        self.market.bars.return_value=self.response()
        result=self.calculate()
        self.assertEqual(result["source"],"alpaca")
        self.assertEqual(result["bar_count"],40)
        self.assertEqual(result["excluded_partial_bars"],1)
        self.assertEqual(result["last_bar_at"],self.rows[39]["timestamp"])
        self.assertEqual(result["period"],5)
        self.assertEqual(Decimal(result["sma"]),Decimal(137))
        self.assertEqual(Decimal(result["ema"]),Decimal(137))
        self.assertEqual(Decimal(result["rsi"]),Decimal(100))
        self.assertEqual(Decimal(result["volume_ratio"]),Decimal(2))
        self.assertEqual(Decimal(result["macd"]["line"]),Decimal(7))
        self.assertEqual(Decimal(result["macd"]["signal"]),Decimal(7))
        self.assertEqual(Decimal(result["macd"]["histogram"]),Decimal(0))
        self.assertGreater(Decimal(result["return_volatility"]),0)
        encoded=json.dumps(self.rows[:40],sort_keys=True,ensure_ascii=True,
                           separators=(",",":"),allow_nan=False).encode()
        self.assertEqual(result["bars_sha256"],hashlib.sha256(encoded).hexdigest())
        self.market.bars.assert_called_once_with("ABC","1Min",self.first.isoformat(),
                                                self.last.isoformat(),100)

    def test_flat_prices_zero_volatility_and_neutral_rsi(self):
        self.rows=[self.bar(i,100,0) for i in range(40)]
        self.market.bars.return_value=self.response()
        result=self.calculate()
        self.assertEqual(Decimal(result["rsi"]),50)
        self.assertEqual(Decimal(result["return_volatility"]),0)
        self.assertIsNone(result["volume_ratio"])
        self.assertEqual(Decimal(result["macd"]["histogram"]),0)

    def test_falling_series_and_short_history(self):
        self.rows=[self.bar(i,100-i,100) for i in range(7)]
        self.market.bars.return_value=self.response()
        result=self.calculate()
        self.assertEqual(Decimal(result["rsi"]),0)
        self.assertIsNone(result["macd"]["line"])
        self.assertIsNone(result["macd"]["signal"])
        self.rows=self.rows[:3]
        self.market.bars.return_value=self.response()
        result=self.calculate()
        for key in ("sma","ema","rsi","return_volatility","volume_ratio"):
            self.assertIsNone(result[key])

    def test_incomplete_wrong_symbol_and_invalid_numeric_data_fail_closed(self):
        for response in (self.response(complete=False),self.response(symbol="XYZ"),
                         self.response(adjustment="split"),
                         self.response(bars=[dict(self.rows[0],close="NaN")]),
                         self.response(bars=[self.rows[1],self.rows[0]]),
                         self.response(bars=[self.rows[0],self.rows[0]])):
            self.market.bars.return_value=response
            with self.assertRaises(MarketError):
                self.calculate()

    def test_invalid_periods_fail_before_market_access(self):
        for period in (0,1,51,True):
            with self.assertRaises(MarketError):
                self.calculate(period)
        self.market.bars.assert_not_called()

    def test_agent_selects_indicator_and_journals_it(self):
        self.market.bars.return_value=self.response()
        with tempfile.TemporaryDirectory() as tmp, Store(Path(tmp)/"db") as store:
            broker=Mock()
            broker.config=self.market.config
            model=Mock(side_effect=[
                {"type":"tool","name":"technical_indicators","id":"ta",
                 "arguments":{"symbol":"ABC","timeframe":"1Min",
                              "start":self.first.isoformat(),"end":self.last.isoformat(),
                              "period":5}},
                {"type":"finish","summary":"Analyzed bars"}])
            agent=ScheduledAgent(store,broker,self.market,"fixture",lambda:model)
            self.assertEqual(agent.run("cycle").status,"completed")
            obs=model.call_args.args[0]["observations"][0]
            self.assertEqual(obs["status"],"ok")
            self.assertEqual(obs["trust"],"untrusted")
            row=store.connection.execute("SELECT result_json FROM agent_calls WHERE call_id='ta'").fetchone()
            self.assertEqual(json.loads(row[0])["bar_count"],40)
            broker.submit_limit_order.assert_not_called()
