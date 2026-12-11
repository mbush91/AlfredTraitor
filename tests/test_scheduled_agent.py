import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from alfred.config import Settings
from alfred.agent_runtime import AgentLimits
from alfred.alpaca import AlpacaConfig
from alfred.store import Store
from alfred.scheduled_agent import ScheduledAgent


class ScheduledAgentTests(unittest.TestCase):
    def test_opt_in_is_explicit(self):
        self.assertFalse(Settings.from_env({}).agent_enabled)
        self.assertFalse(Settings.from_env({"AI_MODEL":"example"}).agent_enabled)
        self.assertTrue(Settings.from_env({"AI_AGENT_ENABLED":"true","AI_MODEL":"example"}).agent_enabled)
        for env in ({"AI_AGENT_ENABLED":"yes"},
                    {"AI_AGENT_ENABLED":"true"},
                    {"AI_AGENT_ENABLED":"true","TRADING_MODE":"live","AI_MODEL":"example"}):
            with self.subTest(env=env), self.assertRaises(ValueError):
                Settings.from_env(env)

    def test_agent_runs_model_selected_tools_and_resets_budget_per_cycle(self):
        with tempfile.TemporaryDirectory() as tmp, Store(Path(tmp)/"db") as store:
            broker = Mock()
            market = Mock()
            broker.config = market.config = AlpacaConfig("test","paper-key","paper-secret")
            market.quote.return_value = {"source":"fixture","ask":"10"}
            first = Mock(side_effect=[
                {"type":"tool","id":"quote1","name":"latest_quote","arguments":{"symbol":"ABC"}},
                {"type":"finish","summary":"Research complete"}])
            second = Mock(return_value={"type":"finish","summary":"No opportunities"})
            factory = Mock(side_effect=[first,second])
            agent = ScheduledAgent(store,broker,market,"fixture",factory)
            self.assertEqual(agent.run("one").status,"completed")
            self.assertEqual(agent.run("one").status,"already_started")
            self.assertEqual(agent.run("two").status,"completed")
            self.assertEqual(factory.call_count,2)
            market.quote.assert_called_once_with(symbol="ABC")
            self.assertEqual(first.call_args.args[0]["observations"][0]["result"]["ask"],"10")
            names = {t["name"] for t in first.call_args.args[0]["tools"]}
            self.assertEqual(names,{"discover_assets","latest_quote","historical_bars","recent_news","portfolio_snapshot","recent_cycle_summaries","cycle_research_evidence","recent_symbol_research","technical_indicators","sma_replay","sma_holdout", "sma_walk_forward","strategy_replay","strategy_holdout","strategy_walk_forward","recent_replay_results","inspect_replay_experiment","record_experiment_plan","read_experiment_plan","assess_experiment_plan","list_experiment_plans","record_hypothesis","read_hypotheses","link_hypothesis_evaluation","read_hypothesis_evaluations","portfolio_performance","paper_order_history","paper_execution_pnl","paper_fill_activities","read_fill_ledger","paper_fifo_pnl","read_hypothesis_orders","hypothesis_fifo_pnl","review_hypothesis","record_hypothesis_conclusion","read_hypothesis_conclusions","record_research_task","read_research_tasks","read_research_task_history"})
            broker.submit_limit_order.assert_not_called()
            broker.cancel_order.assert_not_called()
            self.assertEqual(store.connection.execute("SELECT count(*) FROM agent_cycles").fetchone()[0],2)
            self.assertEqual(store.connection.execute("SELECT count(*) FROM agent_calls").fetchone()[0],1)
            restarted = ScheduledAgent(store,broker,market,"fixture",factory)
            self.assertEqual(restarted.run("one").status,"already_started")
            self.assertEqual(factory.call_count,2)

    def test_model_failure_is_durable_and_never_retried_for_same_cycle(self):
        with tempfile.TemporaryDirectory() as tmp, Store(Path(tmp)/"db") as store:
            broker = Mock()
            market = Mock()
            broker.config = market.config = AlpacaConfig("test","paper-key","paper-secret")
            model = Mock(side_effect=RuntimeError("sensitive error"))
            factory = Mock(return_value=model)
            agent = ScheduledAgent(store,broker,market,"fixture",factory)
            self.assertEqual(agent.run("one").status,"model_error")
            self.assertEqual(agent.run("one").status,"already_started")
            model.assert_called_once()
            row = store.connection.execute("SELECT status,summary FROM agent_cycles").fetchone()
            self.assertEqual(tuple(row),("model_error",""))

    def test_cli_default_does_not_initialize_paid_adapter(self):
        from alfred.__main__ import main
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {
            "DATABASE_PATH":str(Path(tmp)/"db")}, clear=True), patch("sys.argv", ["alfred","--once"]), \
                patch("alfred.preflight.OpenAISettings.from_env") as config:
            main()
            config.assert_not_called()

    def test_cli_opt_in_runs_agent(self):
        from alfred.__main__ import main
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {
            "DATABASE_PATH":str(Path(tmp)/"db"),"AI_AGENT_ENABLED":"true",
            "AI_MODEL":"fixture","OPENAI_API_KEY":"fake","ALPACA_PAPER_KEY":"fake",
            "ALPACA_PAPER_SECRET":"fake","AI_MAX_INPUT_TOKENS":"1000",
            "AI_MAX_OUTPUT_TOKENS":"64","AI_CYCLE_BUDGET_USD":"0.01",
            "AI_INPUT_USD_PER_MTOK":"1","AI_OUTPUT_USD_PER_MTOK":"1",
            "AI_REASONING_EFFORT":"none"}, clear=True), patch("sys.argv", ["alfred","--once"]), \
                patch("alfred.__main__.OpenAIAgent") as adapter:
            adapter.return_value.return_value = {"type":"finish","summary":"done"}
            main()
            adapter.assert_called_once()
            adapter.return_value.assert_called_once()
            with Store(Path(tmp)/"db") as store:
                row = store.connection.execute("SELECT status,summary FROM agent_cycles").fetchone()
                self.assertEqual(tuple(row),("completed","done"))


    def test_cycle_memory_survives_restart_and_excludes_unfinished_cycles(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"db"
            broker, market = Mock(), Mock()
            broker.config = market.config = AlpacaConfig("test","key","secret")
            with Store(path) as store:
                for cycle, summary in (("first","old evidence"),("second","new evidence")):
                    agent = ScheduledAgent(store,broker,market,"fixture",
                        lambda: lambda request: {"type":"finish","summary":summary})
                    self.assertEqual(agent.run(cycle).status,"completed")
                with store.connection:
                    store.connection.execute(
                        "UPDATE agent_cycles SET finished_at=? WHERE cycle_id=?",
                        ("2026-01-01T00:00:00+00:00","first"))
                    store.connection.execute(
                        "UPDATE agent_cycles SET finished_at=? WHERE cycle_id=?",
                        ("2026-01-02T00:00:00+00:00","second"))
                    store.connection.execute(
                        "INSERT INTO agent_cycles VALUES (?,?,?,?,?,?)",
                        ("interrupted","fixture","running","","2026-01-03",None))
            with Store(path) as store:
                model = Mock(side_effect=[
                    {"type":"tool","id":"memory","name":"recent_cycle_summaries",
                     "arguments":{"limit":5}},
                    {"type":"finish","summary":"reviewed"}])
                agent = ScheduledAgent(store,broker,market,"fixture",lambda:model)
                self.assertEqual(agent.run("current").status,"completed")
                observation = model.call_args.args[0]["observations"][0]
                self.assertEqual(observation["trust"],"untrusted")
                self.assertEqual(observation["status"],"ok")
                result = observation["result"]
                self.assertEqual(result["source"],"agent_journal")
                self.assertEqual([c["cycle_id"] for c in result["cycles"]],["second","first"])
                self.assertEqual(result["cycles"][0]["summary"],"new evidence")
                self.assertEqual(result["cycles"][0]["model"],"fixture")
                self.assertFalse(result["truncated"])
                broker.submit_limit_order.assert_not_called()

    def test_cycle_memory_bounds_empty_results_and_invalid_limits(self):
        with tempfile.TemporaryDirectory() as tmp, Store(Path(tmp)/"db") as store:
            broker, market = Mock(), Mock()
            broker.config = market.config = AlpacaConfig("test","key","secret")
            def call(cid, limit):
                return {"type":"tool","id":cid,"name":"recent_cycle_summaries",
                        "arguments":{"limit":limit}}
            first = Mock(side_effect=[call("empty",5),
                {"type":"finish","summary":"😀"*2048}])
            self.assertEqual(ScheduledAgent(store,broker,market,"fixture",
                lambda:first).run("first").status,"completed")
            self.assertEqual(first.call_args.args[0]["observations"][0]["result"]["cycles"],[])
            second = Mock(side_effect=[call("invalid",0),call("oversized",6),
                call("bounded",1),{"type":"finish","summary":"done"}])
            self.assertEqual(ScheduledAgent(store,broker,market,"fixture",
                lambda:second).run("second").status,"completed")
            observations = second.call_args.args[0]["observations"]
            self.assertEqual([o["status"] for o in observations],
                             ["tool_error","tool_error","ok"])
            result = observations[2]["result"]
            self.assertEqual(len(result["cycles"]),1)
            self.assertTrue(result["cycles"][0]["summary_truncated"])
            self.assertLessEqual(len(result["cycles"][0]["summary"]),256)
            broker.submit_limit_order.assert_not_called()

    def test_scheduled_agent_uses_operator_limits_and_resets_each_cycle(self):
        with tempfile.TemporaryDirectory() as tmp, Store(Path(tmp)/"db") as store:
            broker, market = Mock(), Mock()
            broker.config = market.config = AlpacaConfig("test","key","secret")
            market.quote.return_value = {"data":"x"*200}
            def choose(request):
                return {"type":"tool","id":"quote","name":"latest_quote",
                        "arguments":{"symbol":"ABC"}}
            model = Mock(side_effect=choose)
            agent=ScheduledAgent(store,broker,market,"fixture",lambda:model,
                limits=AgentLimits(max_turns=3,max_calls=1,max_result_bytes=100,
                                   max_context_bytes=65536))
            for cycle in ("first","second"):
                self.assertEqual(agent.run(cycle).status,"call_budget")
                self.assertEqual(model.call_args.args[0]["remaining_turns"],3)
                self.assertEqual(model.call_args.args[0]["remaining_calls"],1)
                row=store.connection.execute("SELECT status,result_json FROM agent_calls WHERE cycle_id=?",
                    (cycle,)).fetchone()
                self.assertEqual(tuple(row),("result_too_large","null"))
            self.assertEqual(model.call_count,2)
            self.assertEqual(market.quote.call_count,2)
            blocked=ScheduledAgent(store,broker,market,"fixture",lambda:model,
                limits=AgentLimits(max_context_bytes=10))
            self.assertEqual(blocked.run("blocked").status,"context_budget")
            self.assertEqual(model.call_count,2)

    def test_cli_passes_runtime_limits_to_real_scheduled_agent(self):
        from alfred.__main__ import main
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {
            "DATABASE_PATH":str(Path(tmp)/"db"),"AI_AGENT_ENABLED":"true",
            "AI_MODEL":"fixture","OPENAI_API_KEY":"fake","ALPACA_PAPER_KEY":"fake",
            "ALPACA_PAPER_SECRET":"fake","AI_MAX_INPUT_TOKENS":"1000",
            "AI_MAX_OUTPUT_TOKENS":"64","AI_CYCLE_BUDGET_USD":"0.01",
            "AI_INPUT_USD_PER_MTOK":"1","AI_OUTPUT_USD_PER_MTOK":"1",
            "AI_REASONING_EFFORT":"none","AI_MAX_TURNS":"2","AI_MAX_TOOL_CALLS":"1"},
            clear=True), patch("sys.argv",["alfred","--once"]), patch("alfred.__main__.OpenAIAgent") as adapter:
            adapter.return_value.return_value={"type":"tool","id":"read",
                "name":"read_research_tasks","arguments":{"status":"open","limit":1}}
            main()
            req=adapter.return_value.call_args.args[0]
            self.assertEqual(req["remaining_turns"],2)
            self.assertEqual(req["remaining_calls"],1)
            adapter.return_value.assert_called_once()
            with Store(Path(tmp)/"db") as store:
                self.assertEqual(store.connection.execute("SELECT status FROM agent_cycles").fetchone()[0],
                                 "call_budget")
