import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from alfred.agent_runtime import AgentLimits, AgentRuntime
from alfred.alpaca import AlpacaConfig
from alfred.scheduled_agent import ScheduledAgent
from alfred.store import Store


class ResearchBacklogTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "db"
        self.broker, self.market = Mock(), Mock()
        self.broker.config = self.market.config = AlpacaConfig("test", "key", "secret")

    def tool(self, name, cid, **args):
        return dict(type="tool", name=name, id=cid, arguments=args)

    def task(self, task_id="trend", expected_revision=0, cid="task", **changes):
        args = dict(task_id=task_id, expected_revision=expected_revision,
                    symbol="ABC", goal="Evaluate trend with held-out data",
                    progress="Need more bars", priority=3, status="open")
        return self.tool("record_research_task", cid, **(args | changes))

    def listing(self, status="open", limit=5, cid="list"):
        return self.tool("read_research_tasks", cid, status=status, limit=limit)

    def history(self, task_id="trend", limit=5, cid="history"):
        return self.tool("read_research_task_history", cid, task_id=task_id, limit=limit)

    def run_cycle(self, store, cycle_id, *calls):
        model = Mock(side_effect=[*calls, dict(type="finish", summary="done")])
        self.assertEqual(ScheduledAgent(store, self.broker, self.market, "fixture",
            lambda: model).run(cycle_id).status, "completed")
        return model.call_args.args[0]["observations"]

    def test_resume_prioritized_work_after_restart_and_terminal_history(self):
        with Store(self.path) as store:
            obs = self.run_cycle(store,"first",self.task(),
                self.task("urgent",cid="urgent",priority=5),
                self.task("low",cid="low",priority=1))
            self.assertEqual([o["status"] for o in obs],["ok"]*3)
            self.assertEqual(obs[0]["result"]["revision"],1)
        with Store(self.path) as store:
            obs = self.run_cycle(store,"next",self.listing(limit=2),
                self.task(expected_revision=1,progress="Bars collected",priority=4),
                self.task(expected_revision=2,cid="finish",status="completed",
                          progress="Review recorded"),
                self.listing(cid="remaining"),self.listing("completed",cid="done"))
            obs += self.run_cycle(store,"recall-history",self.history())
            self.assertEqual([x["status"] for x in obs],["ok"]*6)
            first=obs[0]["result"]
            self.assertTrue(first["truncated"])
            self.assertEqual([x["task_id"] for x in first["tasks"]],["urgent","trend"])
            self.assertEqual([x["task_id"] for x in obs[3]["result"]["tasks"]],["urgent","low"])
            self.assertEqual(obs[4]["result"]["tasks"][0]["status"],"completed")
            history=obs[5]["result"]["tasks"]
            self.assertEqual([x["revision"] for x in history],[3,2,1])
            self.assertEqual(history[1]["progress"],"Bars collected")
            self.assertEqual(history[0]["cycle_id"],"next")
            self.assertEqual(history[0]["model"],"fixture")
            self.assertEqual(obs[5]["trust"],"untrusted")
        self.broker.account.assert_not_called()
        self.broker.submit_limit_order.assert_not_called()
        self.market.bars.assert_not_called()

    def test_compare_and_set_immutable_scope_and_no_reopen(self):
        with Store(self.path) as store:
            self.run_cycle(store,"first",self.task())
            obs=self.run_cycle(store,"conflicts",self.task(cid="stale"),
                self.task(expected_revision=1,cid="wrong-symbol",symbol="XYZ"),
                self.task(expected_revision=1,cid="wrong-goal",goal="Different question"),
                self.task(expected_revision=1,cid="closed",status="abandoned",progress="Not useful"),
                self.task(expected_revision=2,cid="reopen"))
            obs += self.run_cycle(store,"history",self.history())
            self.assertEqual(obs[0]["result"]["status"],"revision_conflict")
            self.assertEqual(obs[0]["result"]["current_revision"],1)
            self.assertEqual([x["status"] for x in obs[1:3]],["tool_error"]*2)
            self.assertEqual(obs[3]["result"]["revision"],2)
            self.assertEqual(obs[4]["status"],"tool_error")
            self.assertEqual(len(obs[5]["result"]["tasks"]),2)

    def test_reject_invalid_and_oversized_tasks_and_limit(self):
        with Store(self.path) as store:
            obs=self.run_cycle(store,"invalid",self.task("../bad",cid="id"),
                self.task(cid="priority",priority=6),self.task(cid="closed",status="completed"),
                self.task(cid="blank",progress=" "),self.task(cid="size",progress="😀"*512))
            obs += self.run_cycle(store,"invalid-limit",self.listing(limit=6))
            self.assertEqual([x["status"] for x in obs],["tool_error"]*6)
            obs=self.run_cycle(store,"empty",self.listing(),self.history())
            self.assertEqual(obs[0]["result"]["tasks"],[])
            self.assertEqual(obs[1]["result"]["tasks"],[])

    def test_memory_read_cannot_write_and_history_bounded(self):
        with Store(self.path) as store:
            self.run_cycle(store,"first",self.task())
            self.run_cycle(store,"second",self.task(expected_revision=1,progress="Updated"))
            model=Mock(side_effect=[self.task(expected_revision=2),self.history(limit=1),
                                    dict(type="finish",summary="done")])
            agent=ScheduledAgent(store,self.broker,self.market,"fixture",lambda:model)
            runtime=AgentRuntime(store,agent.registry,model,"fixture",("memory_read",),AgentLimits())
            self.assertEqual(runtime.run("restricted").status,"completed")
            obs=model.call_args.args[0]["observations"]
            self.assertEqual(obs[0]["status"],"unavailable")
            self.assertTrue(obs[1]["result"]["truncated"])
            self.assertEqual(obs[1]["result"]["tasks"][0]["revision"],2)
            self.assertLessEqual(len(json.dumps(obs[1]["result"],ensure_ascii=True,
                separators=(",",":")).encode()),6000)
            self.assertEqual(store.connection.execute(
                "SELECT count(*) FROM research_task_revisions").fetchone()[0],2)
