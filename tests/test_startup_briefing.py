import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from alfred.alpaca import AlpacaConfig
from alfred.agent_runtime import AgentRuntime, AgentLimits, ToolRegistry
from alfred.order_journal import OrderJournal
from alfred.scheduled_agent import ScheduledAgent
from alfred.store import Store


class StartupBriefingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "db"
        self.broker, self.market = Mock(), Mock()
        self.broker.config = self.market.config = AlpacaConfig("test", "key", "secret")

    def call(self, name, cid, **args):
        return dict(type="tool", name=name, id=cid, arguments=args)

    def task(self, task_id, priority):
        return self.call("record_research_task",task_id,task_id=task_id,
            expected_revision=0,symbol="ABC",goal="Evaluate momentum",
            progress="Collect data",priority=priority,status="open")

    def finish(self):
        return dict(type="finish",summary="done")

    def run_cycle(self, store, cycle, *calls):
        model=Mock(side_effect=[*calls,self.finish()])
        self.assertEqual(ScheduledAgent(store,self.broker,self.market,"fixture",
            lambda:model).run(cycle).status,"completed")
        return model

    def seed(self, store):
        self.run_cycle(store,"research",self.task("low",1),self.task("urgent",5),
            self.call("record_hypothesis","hypothesis",name="trend",expected_version=0,
                      statement="Momentum",evaluation_plan="Review evidence"),
            self.call("review_hypothesis","review",name="trend",version=1,symbol="ABC",
                      evaluation_limit=5,history_limit=100),
            self.call("record_hypothesis_conclusion","note",name="trend",version=1,
                      symbol="ABC",review_cycle_id="-",review_call_id="review",
                      confidence="insufficient",conclusion="No fills",
                      weaknesses="No held-out evidence",next_steps="Collect more data"))
        store.record_portfolio_snapshot("test","snapshot","identity",
            "2026-12-01T00:00:00Z",{},[],[])
        journal=OrderJournal(store)
        journal.register("pending","ABC","buy","1","10")
        for i in range(6):
            cid="terminal-"+str(i)
            journal.register(cid,"ABC","buy","1","10")
            journal.acknowledge(cid,dict(id="broker-"+cid,client_order_id=cid,
                symbol="ABC",side="buy",type="limit",qty="1",limit_price="10",
                status="filled",filled_qty="1"))

    def test_initial_briefing_includes_priority_findings_and_unresolved_before_limit(self):
        with Store(self.path) as store:
            self.seed(store)
        with Store(self.path) as store:
            model=self.run_cycle(store,"next",self.call("read_research_tasks","read",
                                                        status="open",limit=5))
            initial=model.call_args_list[0].args[0]
            briefing=initial["startup_context"]
            self.assertEqual(briefing["trust"],"untrusted")
            self.assertFalse(briefing["broker_refreshed"])
            self.assertEqual(initial["observations"],[])
            self.assertEqual(initial["remaining_calls"],6)
            self.assertEqual([x["task_id"] for x in briefing["research_tasks"]["items"]],
                             ["urgent","low"])
            self.assertEqual(briefing["strategy_findings"]["items"][0]["name"],"trend")
            self.assertEqual(briefing["strategy_findings"]["items"][0]["conclusion"],"No fills")
            self.assertEqual(briefing["unresolved_orders"]["items"][0]["client_order_id"],"pending")
            self.assertEqual(briefing["unresolved_orders"]["items"][0]["status"],"unconfirmed")
            self.assertEqual(briefing,model.call_args.args[0]["startup_context"])
            row=store.connection.execute("SELECT context_json FROM agent_cycle_startup_context "
                "WHERE cycle_id='next'").fetchone()
            self.assertEqual(json.loads(row[0]),briefing)
            self.assertLessEqual(len(row[0].encode()),3500)
            self.assertEqual(store.connection.execute(
                "SELECT count(*) FROM agent_calls WHERE cycle_id='next'").fetchone()[0],1)
        self.broker.account.assert_not_called()
        self.broker.submit_limit_order.assert_not_called()
        self.market.bars.assert_not_called()

    def test_empty_and_corrupt_order_state_are_distinct(self):
        with Store(self.path) as store:
            first=self.run_cycle(store,"empty").call_args.args[0]["startup_context"]
            self.assertEqual(first["research_tasks"]["items"],[])
            self.assertEqual(first["unresolved_orders"]["status"],"no_local_journal")
            self.seed(store)
            with store.connection:
                store.connection.execute("UPDATE paper_order_intents SET status='bad-secret' "
                                         "WHERE client_order_id='pending'")
            report=self.run_cycle(store,"corrupt").call_args.args[0]["startup_context"]
            self.assertEqual(report["unresolved_orders"]["status"],"unavailable")
            self.assertNotIn("bad-secret",str(report))
            self.assertEqual(report["research_tasks"]["items"][0]["task_id"],"urgent")

    def test_runtime_context_is_lazy_permission_scoped_and_detached(self):
        provider=Mock(return_value=dict(note="untrusted"))
        model=Mock(return_value=self.finish())
        with Store(self.path) as store:
            runtime=AgentRuntime(store,ToolRegistry(),model,"fixture",
                ("memory_read","portfolio_read"),AgentLimits(),startup_context=provider)
            self.assertEqual(runtime.run("once").status,"completed")
            self.assertEqual(runtime.run("once").status,"already_started")
            provider.assert_called_once()
            self.assertEqual(model.call_args.args[0]["startup_context"]["trust"],"untrusted")
            restricted=AgentRuntime(store,ToolRegistry(),model,"fixture",
                ("memory_read",),AgentLimits(),startup_context=provider)
            self.assertEqual(restricted.run("restricted").status,"completed")
            self.assertNotIn("startup_context",model.call_args.args[0])
            provider.assert_called_once()
            oversized=AgentRuntime(store,ToolRegistry(),model,"fixture",
                ("memory_read","portfolio_read"),AgentLimits(),
                startup_context=lambda:dict(text="x"*4000))
            self.assertEqual(oversized.run("oversized").status,"startup_context_error")
            self.assertEqual(model.call_count,2)
