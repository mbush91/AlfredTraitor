import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock

from alfred.alpaca import AlpacaConfig
from alfred.sec_research import SecResearch, SecError
from alfred.scheduled_agent import ScheduledAgent
from alfred.store import Store


class SecFundamentalsTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026,12,2,15,tzinfo=timezone.utc)
        self.transport = Mock()
        self.sec = SecResearch("AlfredTraitor ops@example.com",
                               transport=self.transport, now=lambda:self.now)
        self.mapping = {"0":{"ticker":"ABC","cik_str":123}}
        self.tag = "NetIncomeLoss"
        self.facts = [
            self.fact("2026-07-01","2026-09-30","2026-11-01",50),
            self.fact("2026-01-01","2026-09-30","2026-11-01",150),
            self.fact("2026-04-01","2026-06-30","2026-08-01",-20),
            self.fact("2026-07-01","2026-09-30","2026-11-20",55,accn="0000000123-26-000002"),
            self.fact("2026-07-01","2026-09-30","2026-12-02",999),
            self.fact("2025-01-01","2025-12-31","2026-02-01",200,form="10-K"),
        ]

    def fact(self,start,end,filed,val,**extra):
        return dict({"start":start,"end":end,"filed":filed,"val":val,
                     "form":"10-Q","accn":"0000000123-26-000001"},**extra)

    def response(self, **extra):
        return dict({"cik":123,"taxonomy":"us-gaap","tag":self.tag,
                     "units":{"USD":self.facts,"EUR":[{"val":99999}]}},**extra)

    def test_quarterly_periods_exclude_ytd_and_use_latest_prior_day_filing(self):
        self.transport.side_effect = [self.mapping,self.response()]
        result = self.sec.financial_facts("ABC",self.tag,"quarter",4)
        self.assertEqual(result["source"],"sec_edgar")
        self.assertEqual(result["unit"],"USD")
        self.assertEqual(result["period"],"quarter")
        self.assertEqual(result["cik"],"0000000123")
        self.assertEqual([r["value"] for r in result["facts"]],["55","-20"])
        self.assertEqual(result["facts"][0]["start"],"2026-07-01")
        self.assertEqual(result["facts"][0]["filed"],"2026-11-20")
        self.assertEqual(result["facts"][0]["accession_number"],"0000000123-26-000002")
        self.assertEqual(result["source_url"],
            "https://data.sec.gov/api/xbrl/companyconcept/CIK0000000123/us-gaap/NetIncomeLoss.json")
        self.assertEqual(self.transport.call_args.args[0],result["source_url"])
        self.assertNotIn("ops@example.com",str(result))

    def test_annual_and_instant_facts_keep_periods_and_units(self):
        self.transport.side_effect = [self.mapping,self.response()]
        self.assertEqual(self.sec.financial_facts("ABC",self.tag,"annual",1)["facts"][0]["value"],"200")
        self.tag = "Assets"
        self.facts = [{"end":"2026-09-30","filed":"2026-11-01","val":1000,
                       "form":"10-Q","accn":"0000000123-26-000001"}]
        self.transport.side_effect = [self.mapping,self.response()]
        row = self.sec.financial_facts("ABC",self.tag,"instant",1)["facts"][0]
        self.assertIsNone(row["start"])
        self.assertEqual(row["value"],"1000")

    def test_invalid_requests_do_not_reach_provider(self):
        for args in (("../ABC",self.tag,"quarter",1),("ABC","../../bad","quarter",1),
                     ("ABC","Assets","quarter",1),("ABC",self.tag,"instant",1),
                     ("ABC",self.tag,"quarter",0),("ABC",self.tag,"quarter",True)):
            with self.assertRaises(SecError):
                self.sec.financial_facts(*args)
        self.transport.assert_not_called()

    def test_wrong_issuer_wrong_tag_and_conflicting_values_fail_closed(self):
        for response in (self.response(cik=999),self.response(tag="Assets"),
                         self.response(taxonomy="ifrs-full")):
            self.transport.side_effect = [self.mapping,response]
            with self.assertRaises(SecError):
                self.sec.financial_facts("ABC",self.tag,"quarter",4)
        self.facts.append(dict(self.facts[3],val=99))
        self.transport.side_effect = [self.mapping,self.response()]
        with self.assertRaises(SecError):
            self.sec.financial_facts("ABC",self.tag,"quarter",4)

    def test_absent_unit_is_not_zero_and_nonfinite_values_fail(self):
        self.transport.side_effect = [self.mapping,self.response(units={"EUR":[]})]
        self.assertEqual(self.sec.financial_facts("ABC",self.tag,"quarter",1)["facts"],[])
        self.facts[0]["val"] = float("nan")
        self.transport.side_effect = [self.mapping,self.response()]
        with self.assertRaises(SecError):
            self.sec.financial_facts("ABC",self.tag,"quarter",1)

    def test_agent_selects_tool_and_persists_observation(self):
        with tempfile.TemporaryDirectory() as tmp, Store(Path(tmp)/"db") as store:
            broker, market = Mock(), Mock()
            broker.config = market.config = AlpacaConfig("test","key","secret")
            self.transport.side_effect = [self.mapping,self.response()]
            model = Mock(side_effect=[
                {"type":"tool","id":"facts","name":"sec_financial_facts",
                 "arguments":{"symbol":"ABC","concept":self.tag,"period":"quarter","limit":1}},
                {"type":"finish","summary":"reviewed"}])
            agent = ScheduledAgent(store,broker,market,"fixture",lambda:model,sec=self.sec)
            self.assertEqual(agent.run("cycle").status,"completed")
            obs = model.call_args.args[0]["observations"][0]
            self.assertEqual(obs["status"],"ok")
            self.assertEqual(obs["trust"],"untrusted")
            self.assertTrue(obs["result"]["truncated"])
            self.assertEqual(store.connection.execute(
                "SELECT status FROM agent_calls WHERE call_id='facts'").fetchone()[0],"ok")
            broker.submit_limit_order.assert_not_called()
