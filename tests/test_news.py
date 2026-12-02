import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

from alfred.alpaca import AlpacaConfig
from alfred.market_tools import MarketData, MarketError
from alfred.scheduled_agent import ScheduledAgent
from alfred.store import Store


class NewsTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026,12,2,16,tzinfo=timezone.utc)
        self.transport = Mock()
        self.config = AlpacaConfig("test","fake-key","fake-secret")
        self.market = MarketData(self.config,transport=self.transport,now=lambda:self.now)
        self.start = "2026-12-01T00:00:00Z"
        self.end = "2026-12-02T15:30:00Z"
        self.article = {"id":123,"headline":"Alpha reports results","summary":"Reported earnings",
                        "created_at":"2026-12-01T12:00:00Z","updated_at":"2026-12-01T13:00:00Z",
                        "source":"Fixture wire","url":"https://example.com/story",
                        "symbols":["ABC","XYZ"],"content":"DO NOT RETURN","images":[]}

    def test_fixed_read_endpoint_and_provenance(self):
        self.transport.return_value = {"news":[self.article],"next_page_token":"opaque"}
        result = self.market.news("ABC",self.start,self.end,3)
        method,url,headers,body = self.transport.call_args.args
        self.assertEqual(method,"GET")
        self.assertEqual(urlsplit(url).netloc,"data.alpaca.markets")
        self.assertEqual(urlsplit(url).path,"/v1beta1/news")
        query = parse_qs(urlsplit(url).query)
        self.assertEqual(query["symbols"],["ABC"])
        self.assertEqual(query["include_content"],["false"])
        self.assertEqual(query["sort"],["desc"])
        self.assertEqual(query["start"],[self.start])
        self.assertEqual(query["end"],[self.end])
        self.assertEqual(query["limit"],["3"])
        self.assertIsNone(body)
        self.assertEqual(headers["APCA-API-KEY-ID"],"fake-key")
        self.assertEqual(result["source"],"alpaca")
        self.assertFalse(result["complete"])
        self.assertEqual(result["retrieved_at"],self.now.isoformat())
        row = result["articles"][0]
        self.assertEqual(row["source"],"Fixture wire")
        self.assertEqual(row["created_at"],self.article["created_at"])
        self.assertEqual(row["updated_at"],self.article["updated_at"])
        self.assertEqual(row["url"],self.article["url"])
        self.assertNotIn("DO NOT RETURN",str(result))
        self.assertNotIn("fake-secret",str(result))
        self.assertNotIn("opaque",str(result))

    def test_invalid_requests_do_not_touch_provider(self):
        for args in (("../ABC",self.start,self.end,1),
                     ("ABC",self.start,"2026-12-03T00:00:00Z",1),
                     ("ABC","2026-11-01T00:00:00Z",self.end,1),
                     ("ABC",self.end,self.start,1),
                     ("ABC",self.start,self.end,6),
                     ("ABC",self.start,self.end,True)):
            with self.assertRaises(MarketError):
                self.market.news(*args)
        self.transport.assert_not_called()

    def test_mismatched_duplicate_future_or_invalid_rows_fail_closed(self):
        for articles in ([dict(self.article,symbols=["XYZ"])],
                         [dict(self.article,updated_at="2026-12-02T16:01:00Z")],
                         [dict(self.article,created_at="2026-12-01T14:00:00Z")],
                         [dict(self.article,url="https://user:pass@example.com/story")],
                         [self.article,self.article]):
            self.transport.return_value={"news":articles,"next_page_token":None}
            with self.assertRaises(MarketError):
                self.market.news("ABC",self.start,self.end,3)

    def test_empty_marketwide_and_bounded_unicode_content(self):
        self.transport.return_value={"news":[],"next_page_token":None}
        result=self.market.news("*",self.start,self.end,5)
        self.assertTrue(result["complete"])
        self.assertEqual(result["articles"],[])
        self.assertNotIn("symbols",parse_qs(urlsplit(self.transport.call_args.args[1]).query))
        self.transport.return_value={"news":[dict(self.article,id=i,headline="😀"*400,
            summary="😀"*800) for i in range(1,6)],"next_page_token":None}
        result=self.market.news("*",self.start,self.end,5)
        self.assertFalse(result["complete"])
        self.assertGreater(len(result["articles"]),0)
        self.assertLessEqual(len(json.dumps(result,ensure_ascii=True,separators=(",",":")).encode()),6000)
        self.assertTrue(result["articles"][0]["text_truncated"])

    def test_news_error_is_sanitized(self):
        self.transport.side_effect=RuntimeError("private response")
        with self.assertRaises(MarketError) as ctx:
            self.market.news("ABC",self.start,self.end,1)
        self.assertNotIn("private",str(ctx.exception))
        self.transport.assert_called_once()

    def test_scheduled_agent_journals_news_as_untrusted(self):
        self.transport.return_value={"news":[self.article],"next_page_token":None}
        with tempfile.TemporaryDirectory() as tmp, Store(Path(tmp)/"db") as store:
            broker=Mock()
            broker.config=self.config
            model=Mock(side_effect=[
                {"type":"tool","name":"recent_news","id":"news",
                 "arguments":{"symbol":"ABC","start":self.start,"end":self.end,"limit":1}},
                {"type":"finish","summary":"Reviewed news"}])
            agent=ScheduledAgent(store,broker,self.market,"fixture",lambda:model)
            self.assertEqual(agent.run("cycle").status,"completed")
            obs=model.call_args.args[0]["observations"][0]
            self.assertEqual(obs["status"],"ok")
            self.assertEqual(obs["trust"],"untrusted")
            row=store.connection.execute("SELECT result_json FROM agent_calls WHERE call_id='news'").fetchone()
            self.assertEqual(json.loads(row[0])["articles"][0]["id"],123)
            broker.submit_limit_order.assert_not_called()


    def test_empty_optional_text_and_older_revised_article(self):
        # Provider sorts by update time; creation may precede the query window.
        article=dict(self.article,created_at="2026-11-30T12:00:00Z",
                     summary="",source="")
        self.transport.return_value={"news":[article],"next_page_token":None}
        row=self.market.news("ABC",self.start,self.end,1)["articles"][0]
        self.assertEqual(row["summary"],"")
        self.assertEqual(row["source"],"")
        self.assertEqual(row["created_at"],article["created_at"])

    def test_provider_order_and_pagination_are_not_silently_corrected(self):
        newer=dict(self.article,id=124,updated_at="2026-12-02T12:00:00Z")
        for response in ({"news":[self.article,newer],"next_page_token":None},
                         {"news":[self.article]},
                         {"news":[self.article],"next_page_token":""},
                         {"news":[self.article],"next_page_token":42}):
            self.transport.return_value=response
            with self.assertRaises(MarketError):
                self.market.news("ABC",self.start,self.end,3)
