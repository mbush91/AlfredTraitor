import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from alfred.agent_runtime import AgentRuntime, AgentLimits, ToolRegistry, ToolSpec, Argument
from alfred.store import Store


class AgentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "agent.db"
        self.registry = ToolRegistry()
        self.search = Mock(return_value={"symbols":["ABC","XYZ"],"note":"untrusted content"})
        self.quote = Mock(return_value={"symbol":"XYZ","price":"10","as_of":"fixture"})
        self.registry.register(ToolSpec("discover","Discover assets","research",
            {"query":Argument("string",max_length=40)},self.search))
        self.registry.register(ToolSpec("quote","Read quote","research",
            {"symbol":Argument("string",max_length=16)},self.quote))
        self.limits = AgentLimits(max_turns=5,max_calls=3,max_result_bytes=1024,max_context_bytes=8192)

    def runtime(self, store, model, permissions=("research",), limits=None):
        return AgentRuntime(store,self.registry,model,"fixture-model",permissions,limits or self.limits)

    def call(self, name, args, cid="call-1"):
        return {"type":"tool","id":cid,"name":name,"arguments":args}

    def finish(self):
        return {"type":"finish","summary":"No trade needed"}

    def test_model_directs_sequence_and_observes_results(self):
        model = Mock(side_effect=[self.call("discover",{"query":"technology"}),
            self.call("quote",{"symbol":"XYZ"},"call-2"),self.finish()])
        with Store(self.path) as store:
            runtime=self.runtime(store,model)
            result=runtime.run("cycle-1")
            self.assertEqual(result.status,"completed")
            self.search.assert_called_once_with(query="technology")
            self.quote.assert_called_once_with(symbol="XYZ")
            request=model.call_args_list[1].args[0]
            self.assertEqual(request["observations"][0]["result"]["symbols"],["ABC","XYZ"])
            self.assertEqual(request["observations"][0]["trust"],"untrusted")
            self.assertEqual(request["observations"][0]["arguments"],{"query":"technology"})
            self.assertEqual({tool["name"] for tool in request["tools"]},{"discover","quote"})
            self.assertEqual(len(runtime.history("cycle-1")),2)
        with Store(self.path) as store:
            model.reset_mock()
            runtime=self.runtime(store,model)
            self.assertEqual(runtime.run("cycle-1").status,"already_started")
            model.assert_not_called()
            self.assertEqual(runtime.history("cycle-1")[1]["status"],"ok")

    def test_unknown_or_unauthorized_tools_never_dispatch(self):
        model=Mock(side_effect=[self.call("quote",{"symbol":"XYZ"}),self.finish()])
        with Store(self.path) as store:
            runtime=self.runtime(store,model,permissions=())
            self.assertEqual(runtime.run("deny").status,"completed")
            self.assertEqual(model.call_args_list[0].args[0]["tools"],[])
            self.assertEqual(model.call_args_list[1].args[0]["observations"][0]["status"],"unavailable")
            self.quote.assert_not_called()

    def test_schema_rejects_extra_missing_and_wrong_type(self):
        for i,args in enumerate(({},{"symbol":123},{"symbol":"XYZ","mode":"live"},{"symbol":"X"*17})):
            model=Mock(side_effect=[self.call("quote",args),self.finish()])
            with Store(self.path) as store:
                runtime=self.runtime(store,model)
                runtime.run(f"bad-{i}")
                self.assertEqual(runtime.history(f"bad-{i}")[0]["status"],"invalid_arguments")
        self.quote.assert_not_called()

    def test_duplicate_call_id_ends_cycle_without_replaying(self):
        model=Mock(side_effect=[self.call("quote",{"symbol":"XYZ"}),
            self.call("quote",{"symbol":"ABC"})])
        with Store(self.path) as store:
            self.assertEqual(self.runtime(store,model).run("dup").status,"duplicate_call")
        self.quote.assert_called_once_with(symbol="XYZ")

    def test_budget_counts_denials_and_bounds_model_turns(self):
        model=Mock(side_effect=[self.call("unknown",{},f"call-{i}") for i in range(10)])
        limits=AgentLimits(max_turns=5,max_calls=2,max_result_bytes=1024,max_context_bytes=8192)
        with Store(self.path) as store:
            runtime=self.runtime(store,model,limits=limits)
            self.assertEqual(runtime.run("budget").status,"call_budget")
            self.assertEqual(len(runtime.history("budget")),2)
        self.assertEqual(model.call_count,2)

    def test_tool_failure_and_oversized_response_are_sanitized(self):
        self.search.side_effect=RuntimeError("private-secret")
        self.quote.return_value={"text":"x"*2000}
        model=Mock(side_effect=[self.call("discover",{"query":"test"}),
            self.call("quote",{"symbol":"XYZ"},"call-2"),self.finish()])
        with Store(self.path) as store:
            runtime=self.runtime(store,model)
            self.assertEqual(runtime.run("errors").status,"completed")
            rows=runtime.history("errors")
            self.assertEqual([row["status"] for row in rows],["tool_error","result_too_large"])
            self.assertNotIn("private-secret",str(rows))
            self.assertNotIn("private-secret",str(model.call_args_list))

    def test_model_error_or_malformed_response_stops(self):
        for i,model in enumerate((Mock(side_effect=RuntimeError("secret")),
                                 Mock(return_value={"type":"tool","id":"bad","name":"quote","arguments":[]}))):
            with Store(self.path) as store:
                result=self.runtime(store,model).run(f"invalid-{i}")
                self.assertIn(result.status,("model_error","invalid_response"))
                self.assertNotIn("secret",str(result))
        self.quote.assert_not_called()

    def test_interrupted_tool_is_never_replayed(self):
        self.quote.side_effect=KeyboardInterrupt
        model=Mock(return_value=self.call("quote",{"symbol":"XYZ"}))
        with Store(self.path) as store:
            runtime=self.runtime(store,model)
            with self.assertRaises(KeyboardInterrupt):
                runtime.run("interrupted")
            self.assertEqual(runtime.history("interrupted")[0]["status"],"started")
        with Store(self.path) as store:
            model.reset_mock()
            result=self.runtime(store,model).run("interrupted")
            self.assertEqual(result.status,"already_started")
            model.assert_not_called()
        self.quote.assert_called_once()

    def test_execution_capabilities_not_available_in_read_only_runtime(self):
        with self.assertRaises(ValueError):
            self.registry.register(ToolSpec("submit","Submit order","execution",{},Mock()))
        with Store(self.path) as store:
            with self.assertRaises(ValueError):
                self.runtime(store,Mock(),permissions=("execution",))

    def test_context_budget_prevents_model_invocation(self):
        model=Mock(return_value=self.finish())
        limits=AgentLimits(max_turns=5,max_calls=3,max_result_bytes=1024,max_context_bytes=10)
        with Store(self.path) as store:
            runtime=self.runtime(store,model,limits=limits)
            self.assertEqual(runtime.run("context").status,"context_budget")
        model.assert_not_called()

    def test_model_mutating_request_does_not_change_observations_or_permissions(self):
        def next_turn(request):
            if not request["observations"]:
                request["tools"].clear()
                return self.call("quote",{"symbol":"XYZ"})
            self.assertEqual(request["observations"][0]["result"]["symbol"],"XYZ")
            request["observations"][0]["result"]["symbol"]="CORRUPTED"
            return self.finish()
        with Store(self.path) as store:
            runtime=self.runtime(store,next_turn)
            self.assertEqual(runtime.run("isolation").status,"completed")
            self.assertEqual(runtime.history("isolation")[0]["result"]["symbol"],"XYZ")
