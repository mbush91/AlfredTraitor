import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from alfred.alpaca import AlpacaConfig
from alfred.agent_runtime import AgentLimits, AgentRuntime
from alfred.scheduled_agent import ScheduledAgent
from alfred.store import Store


class HypothesisTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "db"
        self.broker, self.market = Mock(), Mock()
        self.broker.config = self.market.config = AlpacaConfig("test", "key", "secret")

    def call(self, name, arguments, cid="call"):
        return dict(type="tool", name=name, arguments=arguments, id=cid)

    def record(self, name="trend", expected_version=0, statement="Trend may persist",
               evaluation_plan="Compare against cash and hold", cid="write"):
        return self.call("record_hypothesis", dict(name=name,
            expected_version=expected_version, statement=statement,
            evaluation_plan=evaluation_plan), cid)

    def read(self, name="trend", version=0, after_name="-", limit=5, cid="read"):
        return self.call("read_hypotheses", dict(name=name, version=version,
            after_name=after_name, limit=limit), cid)

    def cycle(self, store, cycle_id, *calls, model_name="fixture"):
        model = Mock(side_effect=[*calls, dict(type="finish", summary="done")])
        agent = ScheduledAgent(store, self.broker, self.market, model_name, lambda: model)
        self.assertEqual(agent.run(cycle_id).status, "completed")
        return model.call_args.args[0]["observations"]

    def test_append_only_versions_survive_restart_and_preserve_provenance(self):
        with Store(self.path) as store:
            obs = self.cycle(store, "first", self.record())
            self.assertEqual(obs[0]["status"], "ok")
            self.assertEqual(obs[0]["result"]["version"], 1)
        with Store(self.path) as store:
            obs = self.cycle(store, "second",
                self.record(expected_version=1, statement="Revised trend",
                            evaluation_plan="Reserve a later validation window"),
                self.read(), self.read(version=1, cid="old"), model_name="fixture-2")
            self.assertEqual(obs[0]["result"]["version"], 2)
            latest = obs[1]["result"]["hypotheses"][0]
            original = obs[2]["result"]["hypotheses"][0]
            self.assertEqual(latest["statement"], "Revised trend")
            self.assertEqual(latest["cycle_id"], "second")
            self.assertEqual(latest["call_id"], "write")
            self.assertEqual(latest["model"], "fixture-2")
            self.assertEqual(latest["version"], 2)
            self.assertEqual(original["statement"], "Trend may persist")
            self.assertEqual(original["cycle_id"], "first")
            self.assertEqual(original["version"], 1)
            self.assertEqual(obs[1]["trust"], "untrusted")
            self.assertEqual(store.connection.execute(
                "SELECT count(*) FROM strategy_hypotheses").fetchone()[0], 2)
        self.broker.submit_limit_order.assert_not_called()
        self.broker.cancel_order.assert_not_called()
        self.market.bars.assert_not_called()

    def test_stale_revision_is_rejected_and_invalid_payload_is_not_written(self):
        with Store(self.path) as store:
            self.cycle(store, "first", self.record())
            obs = self.cycle(store, "second",
                self.record(cid="stale"),
                self.record(expected_version=7, cid="future"),
                self.record(name="../bad", cid="bad"),
                self.record(statement=" " * 10, cid="blank"),
                self.record(statement="😀" * 512, cid="oversized"))
            self.assertEqual(obs[0]["result"]["status"], "version_conflict")
            self.assertEqual(obs[0]["result"]["current_version"], 1)
            self.assertEqual(obs[1]["result"]["status"], "version_conflict")
            self.assertEqual([o["status"] for o in obs[2:]], ["tool_error"] * 3)
            self.assertEqual(store.connection.execute(
                "SELECT count(*) FROM strategy_hypotheses").fetchone()[0], 1)

    def test_latest_list_pages_by_name_without_duplicate_versions(self):
        with Store(self.path) as store:
            self.cycle(store, "first", self.record(name="zeta", cid="z"),
                self.record(name="alpha", cid="a"), self.record(name="beta", cid="b"))
            self.cycle(store, "second", self.record(name="alpha", expected_version=1))
            obs = self.cycle(store, "third", self.read(name="*", limit=2),
                self.read(name="*", limit=2, after_name="beta", cid="next"))
            first, second = [o["result"] for o in obs]
            self.assertEqual([h["name"] for h in first["hypotheses"]], ["alpha", "beta"])
            self.assertEqual(first["hypotheses"][0]["version"], 2)
            self.assertEqual(first["next_after_name"], "beta")
            self.assertEqual([h["name"] for h in second["hypotheses"]], ["zeta"])
            self.assertIsNone(second["next_after_name"])
            self.assertLessEqual(len(json.dumps(first, ensure_ascii=True,
                separators=(",", ":")).encode()), 6000)

    def test_memory_write_requires_separate_capability(self):
        with Store(self.path) as store:
            model = Mock(side_effect=[self.record(), dict(type="finish", summary="done")])
            agent = ScheduledAgent(store, self.broker, self.market, "fixture", lambda: model)
            runtime = AgentRuntime(store, agent.registry, model, "fixture",
                                   ("memory_read",), AgentLimits())
            self.assertEqual(runtime.run("restricted").status, "completed")
            req = model.call_args.args[0]
            self.assertNotIn("record_hypothesis", {t["name"] for t in req["tools"]})
            self.assertEqual(req["observations"][0]["status"], "unavailable")
            self.assertEqual(store.connection.execute(
                "SELECT count(*) FROM strategy_hypotheses").fetchone()[0], 0)
