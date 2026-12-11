import hashlib
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from alfred.agent_runtime import AgentRuntime, AgentLimits
from alfred.alpaca import AlpacaConfig, BrokerError
from alfred.config import Settings
from alfred.order_journal import OrderJournal
from alfred.risk import RiskSettings
from alfred.scheduled_agent import ScheduledAgent
from alfred.store import Store


class AgentPaperTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/"db"
        self.store = Store(self.path)
        self.addCleanup(self.store.connection.close)
        self.now = datetime(2026,12,1,15,0,tzinfo=timezone.utc)
        self.broker, self.market = Mock(), Mock()
        self.broker.config = self.market.config = AlpacaConfig("test","key","secret")
        self.broker.account.return_value = {"id":"account","status":"ACTIVE",
            "trading_blocked":False,"cash":"10000","equity":"10000",
            "buying_power":"10000","last_equity":"10000"}
        self.broker.positions.return_value = []
        self.broker.open_orders.return_value = []
        self.broker.clock.return_value = {"timestamp":self.now.isoformat(),"is_open":True}
        self.broker.assets.return_value = [{"symbol":"ABC","class":"us_equity",
            "status":"active","tradable":True,"name":"Alpha","exchange":"NYSE"}]
        self.market.quote.return_value = {"source":"alpaca","symbol":"ABC",
            "timestamp":self.now.isoformat(),"bid":"99","ask":"100"}
        self.env = {
            "PAPER_EXECUTION_ENABLED":"true","RISK_MAX_ORDER_NOTIONAL":"500",
            "RISK_MAX_POSITION_PCT":"10","RISK_MAX_GROSS_PCT":"50",
            "RISK_MAX_DAILY_LOSS_PCT":"2","RISK_MAX_QUOTE_AGE_SECONDS":"10",
            "RISK_MAX_SNAPSHOT_AGE_SECONDS":"10","RISK_MAX_PRICE_DEVIATION_PCT":"1",
            "RISK_KILL_SWITCH_PATH":str(self.path.parent/"halt")}
        self.risk = RiskSettings.from_env(self.env)

        def submit(symbol,side,qty,price,cid):
            return {"id":"order-1","client_order_id":cid,"symbol":symbol,"side":side,
                    "type":"limit","qty":str(qty),"limit_price":str(price),
                    "status":"new","filled_qty":"0"}
        self.broker.submit_limit_order.side_effect = submit

    def call(self, cid="submit-1", **extra):
        return {"type":"tool","name":"submit_paper_limit_order","id":cid,
                "arguments":dict({"symbol":"ABC","side":"buy","qty":"1","limit_price":"100"},**extra)}

    def finish(self):
        return {"type":"finish","summary":"Done"}

    def agent(self, model, enabled=True, store=None):
        return ScheduledAgent(store or self.store,self.broker,self.market,"fixture",
            lambda:model,risk_settings=self.risk if enabled else RiskSettings(),
            now=lambda:self.now)

    def observations(self, cycle):
        return [json.loads(row[0]) for row in self.store.connection.execute(
            "SELECT result_json FROM agent_calls WHERE cycle_id=? ORDER BY sequence",(cycle,))]

    def test_configuration_requires_explicit_agent_and_complete_risk_settings(self):
        self.assertFalse(Settings.from_env({}).paper_execution_enabled)
        for env in ({"PAPER_EXECUTION_ENABLED":"yes"},
                    self.env,
                    {"AI_AGENT_ENABLED":"true","AI_MODEL":"fixture","PAPER_EXECUTION_ENABLED":"true"}):
            with self.subTest(env=env), self.assertRaises(ValueError):
                Settings.from_env(env)
        self.assertTrue(Settings.from_env(dict(self.env,AI_AGENT_ENABLED="true",AI_MODEL="fixture")).paper_execution_enabled)

    def test_disabled_tool_not_exposed_and_spoofed_call_never_writes(self):
        model = Mock(side_effect=[self.call(),self.finish()])
        self.assertEqual(self.agent(model,False).run("read").status,"completed")
        self.assertNotIn("submit_paper_limit_order",{t["name"] for t in model.call_args_list[0].args[0]["tools"]})
        self.assertEqual(model.call_args_list[1].args[0]["observations"][0]["status"],"unavailable")
        self.broker.submit_limit_order.assert_not_called()

    def test_model_research_denial_replanning_and_acknowledgment(self):
        model = Mock(side_effect=[{"type":"tool","name":"latest_quote","id":"q",
                 "arguments":{"symbol":"ABC"}},self.call("too-large",qty="6"),self.call(),self.finish()])
        self.assertEqual(self.agent(model).run("cycle").status,"completed")
        catalog = {t["name"]:t for t in model.call_args_list[0].args[0]["tools"]}
        self.assertEqual(set(catalog["submit_paper_limit_order"]["parameters"]["properties"]),
                         {"symbol","side","qty","limit_price"})
        self.assertEqual(self.observations("cycle")[1]["code"],"order_cap")
        result = self.observations("cycle")[2]
        self.assertEqual((result["status"],result["broker_status"]),("acknowledged","new"))
        cid = "at-"+hashlib.sha256(json.dumps(["cycle","submit-1"],separators=(",",":")).encode()).hexdigest()[:40]
        self.assertEqual(result["client_order_id"],cid)
        self.assertEqual(OrderJournal(self.store).history()[0]["client_order_id"],cid)
        self.broker.submit_limit_order.assert_called_once()
        model.reset_mock()
        with Store(self.path) as restarted:
            self.assertEqual(self.agent(model,store=restarted).run("cycle").status,"already_started")
        model.assert_not_called()
        self.broker.submit_limit_order.assert_called_once()

    def test_model_cannot_inject_execution_context(self):
        model = Mock(side_effect=[self.call(mode="live",client_order_id="forged"),self.finish()])
        self.assertEqual(self.agent(model).run("spoof").status,"completed")
        self.assertEqual(model.call_args_list[1].args[0]["observations"][0]["status"],"invalid_arguments")
        self.broker.account.assert_not_called()
        self.broker.submit_limit_order.assert_not_called()

    def test_uncertainty_ends_cycle_and_new_cycle_cannot_resubmit_unresolved_order(self):
        self.broker.submit_limit_order.side_effect = BrokerError("private")
        model = Mock(side_effect=[self.call(),self.call("second")])
        self.assertEqual(self.agent(model).run("one").status,"execution_uncertain")
        self.assertEqual(model.call_count,1)
        self.assertEqual(self.observations("one")[0]["status"],"uncertain")
        self.broker.order_by_client_id.side_effect = BrokerError("missing")
        second = Mock(side_effect=[self.call(),self.finish()])
        self.assertEqual(self.agent(second).run("two").status,"completed")
        self.assertEqual(self.observations("two")[0]["code"],"evidence_unavailable")
        self.broker.submit_limit_order.assert_called_once()

    def test_cli_passes_operator_risk_settings_to_scheduler(self):
        from alfred.__main__ import main
        env = dict(self.env, DATABASE_PATH=str(self.path),AI_AGENT_ENABLED="true",
            AI_MODEL="fixture",OPENAI_API_KEY="fake",ALPACA_PAPER_KEY="fake",
            ALPACA_PAPER_SECRET="fake",AI_MAX_INPUT_TOKENS="1000",
            AI_MAX_OUTPUT_TOKENS="64",AI_CYCLE_BUDGET_USD="0.01",
            AI_INPUT_USD_PER_MTOK="1",AI_OUTPUT_USD_PER_MTOK="1",AI_REASONING_EFFORT="none")
        with patch.dict("os.environ",env,clear=True),patch("sys.argv",["alfred","--once"]), \
                patch("alfred.__main__.ScheduledAgent") as agent:
            main()
            self.assertEqual(agent.call_args.kwargs["risk_settings"],self.risk)
            agent.return_value.run.assert_called_once()

    def hypothesis(self, version=0):
        return dict(type="tool", name="record_hypothesis", id="hypothesis",
            arguments=dict(name="trend", expected_version=version,
                statement="Trend may persist", evaluation_plan="Evaluate paper execution"))

    def tagged(self, cid="tagged", version=1, **changes):
        call = self.call(cid, name="trend", version=version, **changes)
        call["name"] = "submit_hypothesis_paper_order"
        return call

    def read_tags(self, version=1):
        return dict(type="tool", name="read_hypothesis_orders", id="read",
            arguments=dict(name="trend", version=version, limit=5))

    def test_hypothesis_order_link_committed_before_gateway_and_read_after_restart(self):
        self.assertEqual(self.agent(Mock(side_effect=[self.hypothesis(),self.finish()]),
            False).run("research").status,"completed")
        original = self.broker.submit_limit_order.side_effect
        def submit(symbol, side, qty, price, cid):
            with Store(self.path) as second:
                link = second.connection.execute(
                    "SELECT name,version,client_order_id FROM hypothesis_order_links").fetchone()
                self.assertEqual(tuple(link), ("trend",1,cid))
            return original(symbol,side,qty,price,cid)
        self.broker.submit_limit_order.side_effect = submit
        model = Mock(side_effect=[self.tagged(),self.finish()])
        self.assertEqual(self.agent(model).run("trade").status,"completed")
        result = self.observations("trade")[0]
        self.assertEqual(result["status"],"acknowledged")
        self.assertEqual(result["hypothesis_version"],1)
        cid = result["client_order_id"]
        self.broker.reset_mock()
        with Store(self.path) as restarted:
            read = Mock(side_effect=[self.read_tags(),self.finish()])
            self.assertEqual(self.agent(read,False,restarted).run("read").status,"completed")
            obs = read.call_args.args[0]["observations"][0]
            self.assertEqual(obs["status"],"ok")
            self.assertFalse(obs["result"]["strategy_attribution_verified"])
            link = obs["result"]["orders"][0]
            self.assertEqual(link["client_order_id"],cid)
            self.assertEqual(link["cycle_id"],"trade")
            self.assertEqual(link["order"]["status"],"new")
            self.assertEqual(link["order"]["filled_qty"],"0")
        self.broker.account.assert_not_called()
        self.broker.submit_limit_order.assert_not_called()

    def test_invalid_hypothesis_disabled_execution_and_risk_denial(self):
        self.assertEqual(self.agent(Mock(side_effect=[self.hypothesis(),self.finish()]),
            False).run("research").status,"completed")
        invalid = Mock(side_effect=[self.tagged(version=9),self.finish()])
        self.assertEqual(self.agent(invalid).run("invalid").status,"completed")
        self.assertEqual(invalid.call_args.args[0]["observations"][0]["result"]["code"],
                         "hypothesis_link_rejected")
        self.broker.account.assert_not_called()
        disabled = Mock(side_effect=[self.tagged(),self.finish()])
        self.assertEqual(self.agent(disabled,False).run("disabled").status,"completed")
        self.assertEqual(disabled.call_args.args[0]["observations"][0]["status"],"unavailable")
        denied = Mock(side_effect=[self.tagged(qty="6"),self.read_tags(),self.finish()])
        self.assertEqual(self.agent(denied).run("denied").status,"completed")
        obs = denied.call_args.args[0]["observations"]
        self.assertEqual(obs[0]["result"]["code"],"order_cap")
        self.assertEqual(len(obs[1]["result"]["orders"]),1)
        self.assertIsNone(obs[1]["result"]["orders"][0]["order"])
        self.broker.submit_limit_order.assert_not_called()

    def test_version_isolation_and_untagged_orders_not_inferred(self):
        self.assertEqual(self.agent(Mock(side_effect=[self.hypothesis(),self.finish()]),
            False).run("v1").status,"completed")
        self.assertEqual(self.agent(Mock(side_effect=[self.hypothesis(1),self.finish()]),
            False).run("v2").status,"completed")
        model = Mock(side_effect=[self.tagged(version=1,qty="6"),self.read_tags(2),self.finish()])
        self.assertEqual(self.agent(model).run("tagged").status,"completed")
        self.assertEqual(model.call_args.args[0]["observations"][1]["result"]["orders"],[])
        untagged = Mock(side_effect=[self.call(),self.finish()])
        self.assertEqual(self.agent(untagged).run("untagged").status,"completed")
        read = Mock(side_effect=[self.read_tags(),self.finish()])
        self.assertEqual(self.agent(read,False).run("read").status,"completed")
        links = read.call_args.args[0]["observations"][0]["result"]["orders"]
        self.assertEqual(len(links),1)
        self.assertIsNone(links[0]["order"])
        self.broker.submit_limit_order.assert_called_once()
