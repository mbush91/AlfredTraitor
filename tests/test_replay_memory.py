import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

from alfred.alpaca import AlpacaConfig
from alfred.research_memory import cycle_research_evidence, recent_replay_results
from alfred.scheduled_agent import ScheduledAgent
from alfred.store import Store


class ReplayMemoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "db"
        self.market, self.broker = Mock(), Mock()
        self.market.config = self.broker.config = AlpacaConfig("test", "key", "secret")
        self.start = datetime(2026, 12, 1, 14, 30, tzinfo=timezone.utc)
        self.end = self.start + timedelta(minutes=12)
        self.market.now.return_value = self.end + timedelta(minutes=1)
        self.market.bars.side_effect = self.bars

    def bars(self, symbol, timeframe, start, end, limit):
        return dict(source="alpaca", symbol=symbol, feed="iex", currency="USD",
                    adjustment="raw", timeframe=timeframe, start=start, end=end,
                    retrieved_at=self.market.now.return_value.isoformat(), complete=True,
                    bars=[dict(timestamp=(self.start + timedelta(minutes=i)).isoformat(),
                               open=str(100+i), high=str(100+i), low=str(100+i),
                               close=str(100+i), volume="100") for i in range(12)])

    def args(self, symbol="ABC"):
        return dict(symbol=symbol, timeframe="1Min", start=self.start.isoformat(),
                    end=self.end.isoformat(), cost_bps=10)

    def run_cycle(self, store, cycle, calls):
        model = Mock(side_effect=[
            dict(type="tool", name=name, id=f"call-{i}", arguments=args)
            for i, (name, args) in enumerate(calls)
        ] + [dict(type="finish", summary="done")])
        agent = ScheduledAgent(store, self.broker, self.market, "fixture", lambda: model)
        self.assertEqual(agent.run(cycle).status, "completed")
        return model

    def populate(self, store):
        self.run_cycle(store, "first", [
            ("sma_replay", dict(self.args(), period=2)),
            ("sma_holdout", dict(self.args(), training_bars=6, period_a=2, period_b=3)),
        ])
        self.run_cycle(store, "second", [
            ("sma_walk_forward", dict(self.args(), training_bars=6, test_bars=3,
                                      period_a=2, period_b=3)),
            ("sma_replay", dict(self.args("XYZ"), period=2)),
        ])
        with store.connection:
            store.connection.execute("UPDATE agent_cycles SET finished_at=? WHERE cycle_id='first'",
                                     ("2026-12-01T16:00:00+00:00",))
            store.connection.execute("UPDATE agent_cycles SET finished_at=? WHERE cycle_id='second'",
                                     ("2026-12-02T16:00:00+00:00",))

    def test_recent_results_are_ordered_filtered_and_recoverable_after_restart(self):
        with Store(self.path) as store:
            self.populate(store)
        with Store(self.path) as store:
            report = recent_replay_results(store, "ABC", "*", 2)
            self.assertEqual([x["tool"] for x in report["evaluations"]],
                             ["sma_walk_forward", "sma_holdout"])
            self.assertTrue(report["truncated"])
            first = report["evaluations"][0]
            self.assertEqual(first["cycle_id"], "second")
            self.assertEqual(first["sequence"], 0)
            self.assertEqual(first["fold_count"], 2)
            self.assertEqual(first["symbol"], "ABC")
            self.assertEqual(first["model"], "fixture")
            exact = cycle_research_evidence(store, first["cycle_id"], first["tool"], 1,
                                            after_sequence=first["sequence"]-1)
            result = exact["observations"][0]["result"]
            self.assertEqual(first["strategy_return_ratio"],
                             result["aggregate"]["strategy_compounded_return_ratio"])
            self.assertEqual(first["benchmark_return_ratio"],
                             result["aggregate"]["benchmark_compounded_return_ratio"])
            self.assertEqual(len(first["bars_sha256"]), 64)
            holdout = recent_replay_results(store, "ABC", "sma_holdout", 5)
            self.assertEqual(len(holdout["evaluations"]), 1)
            self.assertFalse(holdout["truncated"])
            replay = recent_replay_results(store, "XYZ", "sma_replay", 5)
            self.assertEqual(len(replay["evaluations"]), 1)
            self.assertEqual(replay["evaluations"][0]["symbol"], "XYZ")
            self.assertEqual(recent_replay_results(store, "NONE", "*", 5)["evaluations"], [])
        self.assertEqual(self.market.bars.call_count, 4)
        self.broker.submit_limit_order.assert_not_called()

    def test_model_can_discover_prior_evaluations_without_fetching_bars(self):
        with Store(self.path) as store:
            self.populate(store)
        with Store(self.path) as store:
            model = self.run_cycle(store, "learning", [
                ("recent_replay_results", {"symbol": "ABC", "tool": "*", "limit": 5})])
            obs = model.call_args.args[0]["observations"][0]
            self.assertEqual(obs["status"], "ok")
            self.assertEqual(obs["trust"], "untrusted")
            self.assertEqual(len(obs["result"]["evaluations"]), 3)
            self.assertLessEqual(len(json.dumps(obs["result"], ensure_ascii=True,
                separators=(",", ":")).encode()), 6000)
        self.assertEqual(self.market.bars.call_count, 4)
        self.broker.submit_limit_order.assert_not_called()

    def test_excludes_failed_running_and_recursive_calls(self):
        with Store(self.path) as store:
            self.populate(store)
            with store.connection:
                row = store.connection.execute(
                    "SELECT arguments_json,result_json FROM agent_calls WHERE cycle_id='first' AND sequence=0").fetchone()
                for cycle, call, seq, tool, status in (
                    ("first", "failed", 2, "sma_replay", "tool_error"),
                    ("first", "recursive", 3, "recent_replay_results", "ok"),
                    ("first", "write", 4, "submit_paper_limit_order", "ok"),
                    ("running", "unfinished", 0, "sma_replay", "ok"),
                ):
                    store.connection.execute("INSERT INTO agent_calls VALUES (?,?,?,?,?,?,?,?)",
                        (cycle, call, seq, tool, status, row[0], row[1], "2026-12-01T15:00:00+00:00"))
                store.connection.execute("INSERT INTO agent_cycles VALUES (?,?,?,?,?,?)",
                    ("running", "fixture", "running", "", "2026-12-01T15:00:00+00:00", None))
            report = recent_replay_results(store, "ABC", "*", 5)
            self.assertEqual(len(report["evaluations"]), 3)
            for symbol, tool, limit in (("abc", "*", 5), ("ABC", "recent_replay_results", 5),
                    ("ABC", "submit_paper_limit_order", 5), ("ABC", "*", True), ("ABC", "*", 6)):
                with self.assertRaises(ValueError):
                    recent_replay_results(store, symbol, tool, limit)

    def test_mismatched_or_nonfinite_stored_result_fails_closed(self):
        with Store(self.path) as store:
            self.populate(store)
            row = store.connection.execute(
                "SELECT result_json FROM agent_calls WHERE cycle_id='first' AND sequence=0").fetchone()
            original = json.loads(row[0])
            for change in (dict(symbol="XYZ"), dict(strategy={"return_ratio": "NaN"})):
                with store.connection:
                    store.connection.execute(
                        "UPDATE agent_calls SET result_json=? WHERE cycle_id='first' AND sequence=0",
                        (json.dumps(dict(original, **change)),))
                with self.assertRaises(ValueError):
                    recent_replay_results(store, "ABC", "sma_replay", 1)

    def test_uninitialized_journal_is_empty_without_creating_tables(self):
        with Store(self.path) as store:
            report = recent_replay_results(store, "ABC", "*", 5)
            self.assertEqual(report["evaluations"], [])
            self.assertFalse(report["truncated"])
            self.assertIsNone(store.connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name='agent_calls'").fetchone())

    def test_hypothesis_links_preserve_exact_version_and_evaluation_after_restart(self):
        with Store(self.path) as store:
            self.populate(store)
            self.run_cycle(store, "hypothesis", [
                ("record_hypothesis", dict(name="trend", expected_version=0,
                    statement="Trend may persist", evaluation_plan="Compare holdout returns")),
            ])
            link = dict(name="trend", version=1, evidence_cycle_id="first",
                        evidence_call_id="call-1")
            model = self.run_cycle(store, "link", [
                ("link_hypothesis_evaluation", link),
                ("link_hypothesis_evaluation", link),
                ("link_hypothesis_evaluation", dict(link, evidence_cycle_id="second",
                                                    evidence_call_id="call-0")),
                ("record_hypothesis", dict(name="trend", expected_version=1,
                    statement="Revised trend", evaluation_plan="Test another window")),
            ])
            obs = model.call_args.args[0]["observations"]
            self.assertEqual([x["status"] for x in obs], ["ok"] * 4)
            self.assertEqual([x["result"]["status"] for x in obs[:3]],
                             ["linked", "already_linked", "linked"])
            expected = recent_replay_results(store, "ABC", "sma_holdout", 1)["evaluations"][0]
        with Store(self.path) as store:
            model = self.run_cycle(store, "read-links", [
                ("read_hypothesis_evaluations", dict(name="trend", version=1, limit=5)),
                ("read_hypothesis_evaluations", dict(name="trend", version=2, limit=5)),
                ("read_hypothesis_evaluations", dict(name="trend", version=1, limit=1)),
            ])
            obs = model.call_args.args[0]["observations"]
            self.assertEqual([x["status"] for x in obs], ["ok"] * 3)
            report = obs[0]["result"]
            self.assertEqual(obs[0]["trust"], "untrusted")
            self.assertEqual(len(report["evaluations"]), 2)
            holdout = next(x for x in report["evaluations"] if x["evidence"]["tool"] == "sma_holdout")
            self.assertEqual(holdout["evidence"], expected)
            self.assertEqual(holdout["link_cycle_id"], "link")
            self.assertEqual(holdout["link_call_id"], "call-0")
            self.assertEqual(len(holdout["evidence_sha256"]), 64)
            self.assertEqual(obs[1]["result"]["evaluations"], [])
            self.assertTrue(obs[2]["result"]["truncated"])
            self.assertLessEqual(len(json.dumps(report, ensure_ascii=True,
                separators=(",", ":")).encode()), 6000)
        self.assertEqual(self.market.bars.call_count, 4)
        self.broker.submit_limit_order.assert_not_called()

    def test_hypothesis_links_reject_invalid_or_in_sample_evidence(self):
        with Store(self.path) as store:
            self.populate(store)
            self.run_cycle(store, "hypothesis", [
                ("record_hypothesis", dict(name="trend", expected_version=0,
                    statement="Trend", evaluation_plan="Holdout")),
            ])
            link = dict(name="trend", version=1, evidence_cycle_id="first",
                        evidence_call_id="call-1")
            # In-sample replay, missing hypothesis, missing evidence and running cycle.
            with store.connection:
                store.connection.execute("UPDATE agent_cycles SET status='running', finished_at=NULL WHERE cycle_id='second'")
            model = self.run_cycle(store, "invalid-links", [
                ("link_hypothesis_evaluation", dict(link, evidence_call_id="call-0")),
                ("link_hypothesis_evaluation", dict(link, version=2)),
                ("link_hypothesis_evaluation", dict(link, evidence_call_id="missing")),
                ("link_hypothesis_evaluation", dict(link, evidence_cycle_id="second",
                                                    evidence_call_id="call-0")),
                ("link_hypothesis_evaluation", dict(link, version=0)),
            ])
            self.assertEqual([x["status"] for x in model.call_args.args[0]["observations"]],
                             ["tool_error"] * 5)
            model = self.run_cycle(store, "no-links", [
                ("read_hypothesis_evaluations", dict(name="trend", version=1, limit=5)),
            ])
            self.assertEqual(model.call_args.args[0]["observations"][0]["result"]["evaluations"], [])
            with store.connection:
                store.connection.execute("UPDATE agent_calls SET status='tool_error' WHERE cycle_id='first' AND call_id='call-1'")
            model = self.run_cycle(store, "failed-link", [("link_hypothesis_evaluation", link)])
            self.assertEqual(model.call_args.args[0]["observations"][0]["status"], "tool_error")
        self.broker.submit_limit_order.assert_not_called()

    def test_hypothesis_review_combines_exact_symbol_evidence_and_missing_paper_history(self):
        with Store(self.path) as store:
            self.populate(store)
            self.run_cycle(store,"other-symbol",[
                ("sma_holdout",dict(self.args("XYZ"),training_bars=6,period_a=2,period_b=3))])
            self.run_cycle(store,"hypothesis",[
                ("record_hypothesis",dict(name="trend",expected_version=0,
                    statement="Trend",evaluation_plan="Holdout and paper outcomes"))])
            link=dict(name="trend",version=1,evidence_cycle_id="first",evidence_call_id="call-1")
            self.run_cycle(store,"links",[
                ("link_hypothesis_evaluation",link),
                ("link_hypothesis_evaluation",dict(link,evidence_cycle_id="second",evidence_call_id="call-0")),
                ("link_hypothesis_evaluation",dict(link,evidence_cycle_id="other-symbol",evidence_call_id="call-0")),
                ("record_hypothesis",dict(name="trend",expected_version=1,
                    statement="Revision",evaluation_plan="New window"))])
        self.market.reset_mock()
        self.broker.reset_mock()
        with Store(self.path) as store:
            args=dict(name="trend",version=1,symbol="ABC",evaluation_limit=2,history_limit=100)
            model=self.run_cycle(store,"review",[
                ("review_hypothesis",args),
                ("review_hypothesis",dict(args,evaluation_limit=1)),
                ("review_hypothesis",dict(args,version=2)),
                ("review_hypothesis",dict(args,symbol="XYZ"))])
            obs=model.call_args.args[0]["observations"]
            self.assertEqual([x["status"] for x in obs],["ok"]*4)
            report=obs[0]["result"]
            self.assertEqual(obs[0]["trust"],"untrusted")
            self.assertEqual(report["version"],1)
            self.assertEqual(report["paper"]["status"],"no_hypothesis_fills")
            self.assertIsNone(report["paper"]["hypothesis_fifo_gross_pnl_usd"])
            self.assertEqual(len(report["evaluations"]),2)
            self.assertEqual({x["evidence"]["tool"] for x in report["evaluations"]},
                             {"sma_holdout","sma_walk_forward"})
            self.assertTrue(all(x["evidence"]["symbol"]=="ABC" for x in report["evaluations"]))
            self.assertFalse(report["evaluations_truncated"])
            self.assertFalse(report["strategy_validated"])
            self.assertFalse(report["evidence_independence_verified"])
            self.assertTrue(obs[1]["result"]["evaluations_truncated"])
            self.assertEqual(obs[2]["result"]["evaluations"],[])
            self.assertEqual(len(obs[3]["result"]["evaluations"]),1)
            self.assertLessEqual(len(json.dumps(report,ensure_ascii=True,
                separators=(",",":")).encode()),6000)
        self.market.bars.assert_not_called()
        self.broker.account.assert_not_called()
        self.broker.submit_limit_order.assert_not_called()

    def test_hypothesis_review_rejects_changed_linked_evidence_and_invalid_bounds(self):
        with Store(self.path) as store:
            self.populate(store)
            self.run_cycle(store,"hypothesis",[
                ("record_hypothesis",dict(name="trend",expected_version=0,
                    statement="Trend",evaluation_plan="Holdout"))])
            self.run_cycle(store,"link",[
                ("link_hypothesis_evaluation",dict(name="trend",version=1,
                    evidence_cycle_id="first",evidence_call_id="call-1"))])
            args=dict(name="trend",version=1,symbol="ABC",evaluation_limit=5,history_limit=100)
            model=self.run_cycle(store,"invalid",[
                ("review_hypothesis",dict(args,version=0)),
                ("review_hypothesis",dict(args,evaluation_limit=6)),
                ("review_hypothesis",dict(args,history_limit=101)),
                ("review_hypothesis",dict(args,symbol="abc"))])
            self.assertEqual([x["status"] for x in model.call_args.args[0]["observations"]],
                             ["tool_error"]*4)
            with store.connection:
                store.connection.execute("UPDATE agent_calls SET result_json=result_json||' ' "
                    "WHERE cycle_id='first' AND call_id='call-1'")
            model=self.run_cycle(store,"tampered",[("review_hypothesis",args)])
            self.assertEqual(model.call_args.args[0]["observations"][0]["status"],"tool_error")

    def test_dashboard_research_separates_replay_review_and_conclusion(self):
        from alfred.dashboard import dashboard_data, render_dashboard
        with Store(self.path) as store:
            self.populate(store)
            self.run_cycle(store,"hypothesis",[
                ("record_hypothesis",dict(name="trend",expected_version=0,
                    statement="Trend may persist",evaluation_plan="Compare later returns"))])
            self.run_cycle(store,"links",[
                ("link_hypothesis_evaluation",dict(name="trend",version=1,
                    evidence_cycle_id="first",evidence_call_id="call-1")),
                ("link_hypothesis_evaluation",dict(name="trend",version=1,
                    evidence_cycle_id="second",evidence_call_id="call-0")),
                ("record_hypothesis",dict(name="trend",expected_version=1,
                    statement="New version",evaluation_plan="Test new window"))])
            self.run_cycle(store,"conclusion",[
                ("review_hypothesis",dict(name="trend",version=1,symbol="ABC",
                    evaluation_limit=5,history_limit=100)),
                ("record_hypothesis_conclusion",dict(name="trend",version=1,symbol="ABC",
                    review_cycle_id="-",review_call_id="call-0",confidence="low",
                    conclusion="<script>untrusted</script>",weaknesses="Overlapping samples",
                    next_steps="Collect independent evidence"))])
        self.market.reset_mock()
        self.broker.reset_mock()
        report=dashboard_data(self.path)
        research=report["research_effectiveness"]
        self.assertFalse(research["strategy_validated"])
        self.assertFalse(research["evidence_independence_verified"])
        self.assertFalse(research["evaluation_prespecification_verified"])
        self.assertEqual(len(research["recent_replays"]["items"]),4)
        self.assertEqual({x["tool"] for x in research["recent_replays"]["items"]},
                         {"sma_replay","sma_holdout","sma_walk_forward"})
        self.assertEqual({x["version"] for x in research["hypotheses"]["items"]},{1,2})
        scope=research["scopes"]["items"][0]
        self.assertEqual((scope["name"],scope["version"],scope["symbol"]),("trend",1,"ABC"))
        self.assertEqual(scope["evaluation_status"],"ok")
        self.assertEqual(len(scope["evaluations"]),2)
        self.assertEqual(scope["paper_status"],"no_hypothesis_fills")
        self.assertIsNone(scope["paper_gross_pnl_usd"])
        self.assertEqual(scope["conclusion"]["confidence"],"low")
        html=render_dashboard(report)
        self.assertIn("Strategy research",html)
        self.assertIn("Simulated",html)
        self.assertIn("&lt;script&gt;untrusted&lt;/script&gt;",html)
        self.assertNotIn("<script>",html)
        self.assertNotIn("call-0",str(research))
        self.market.bars.assert_not_called()
        self.broker.account.assert_not_called()

    def test_dashboard_research_tampered_link_and_note_are_unavailable(self):
        from alfred.dashboard import dashboard_data, render_dashboard
        with Store(self.path) as store:
            self.populate(store)
            self.run_cycle(store,"hypothesis",[
                ("record_hypothesis",dict(name="trend",expected_version=0,
                    statement="Trend",evaluation_plan="Compare"))])
            self.run_cycle(store,"link",[
                ("link_hypothesis_evaluation",dict(name="trend",version=1,
                    evidence_cycle_id="first",evidence_call_id="call-1"))])
            self.run_cycle(store,"note",[
                ("review_hypothesis",dict(name="trend",version=1,symbol="ABC",
                    evaluation_limit=5,history_limit=100)),
                ("record_hypothesis_conclusion",dict(name="trend",version=1,symbol="ABC",
                    review_cycle_id="-",review_call_id="call-0",confidence="low",
                    conclusion="original",weaknesses="limited",next_steps="more"))])
            with store.connection:
                store.connection.execute("UPDATE hypothesis_evaluations SET evidence_sha256='private-corrupt'")
                store.connection.execute("UPDATE hypothesis_review_conclusions SET review_sha256='private-corrupt'")
            report=dashboard_data(self.path)
            scope=report["research_effectiveness"]["scopes"]["items"][0]
            self.assertEqual(scope["evaluation_status"],"unavailable")
            self.assertEqual(scope["conclusion_status"],"unavailable")
            self.assertEqual(scope["evaluations"],[])
            self.assertIsNone(scope["conclusion"])
            self.assertNotIn("private-corrupt",render_dashboard(report))
            self.assertEqual(len(report["research_effectiveness"]["recent_replays"]["items"]),4)

    def test_dashboard_research_empty_and_bounded_scope_discovery(self):
        from alfred.dashboard import dashboard_data
        with Store(self.path) as store:
            self.assertEqual(dashboard_data(self.path)["research_effectiveness"]["scopes"]["status"],"not_observed")
            for i in range(12):
                self.run_cycle(store,"hyp-"+str(i),[
                    ("record_hypothesis",dict(name="trend"+str(i),expected_version=0,
                        statement="Trend",evaluation_plan="Compare"))])
            report=dashboard_data(self.path)["research_effectiveness"]["hypotheses"]
            self.assertEqual(len(report["items"]),10)
            self.assertTrue(report["truncated"])

    def test_experiment_inspection_reuses_history_and_flags_overlapping_windows(self):
        from alfred.experiment_planning import inspect_replay_experiment
        with Store(self.path) as store:
            self.populate(store)
            self.market.reset_mock()
            self.broker.reset_mock()
            args=dict(self.args(),tool="sma_holdout",period=0,training_bars=6,
                      test_bars=0,period_a=3,period_b=2)
            result=inspect_replay_experiment(store,**args,now=self.market.now.return_value)
            self.assertEqual(result["status"],"exact_success_observed")
            self.assertEqual(result["exact_success_count"],1)
            self.assertEqual(result["overlap_count"],3)
            self.assertFalse(result["independence_verified"])
            self.assertFalse(result["broker_refreshed"])
            self.assertFalse(result["scan_truncated"])
            self.assertEqual(result["matches"][0]["relation"],"exact")
            self.assertEqual(result["matches"][0]["cycle_id"],"first")
            self.assertIn("strategy_return_ratio",result["matches"][0])
            # Equivalent UTC offsets are the same request, even if the text differs.
            equivalent=dict(args,start="2026-12-01T09:30:00-05:00",end="2026-12-01T09:42:00-05:00")
            self.assertEqual(inspect_replay_experiment(store,**equivalent,
                now=self.market.now.return_value)["exact_success_count"],1)
            # Different bar timeframe on the same interval is still overlap.
            other=dict(args,timeframe="5Min")
            result=inspect_replay_experiment(store,**other,now=self.market.now.return_value)
            self.assertEqual(result["status"],"overlap_observed")
            self.assertEqual(result["overlap_count"],3)
            # Touching requested boundaries do not overlap.
            new=dict(args,start=(self.start-timedelta(minutes=12)).isoformat(),
                     end=self.start.isoformat())
            result=inspect_replay_experiment(store,**new,now=self.market.now.return_value)
            self.assertEqual(result["status"],"no_overlap_observed")
            self.assertFalse(result["independence_verified"])
            self.market.bars.assert_not_called()
            self.broker.account.assert_not_called()

    def test_experiment_inspection_reports_failed_and_invalid_evidence(self):
        from alfred.experiment_planning import inspect_replay_experiment
        with Store(self.path) as store:
            self.populate(store)
            args=dict(self.args(),tool="sma_replay",period=2,training_bars=0,
                      test_bars=0,period_a=0,period_b=0)
            with store.connection:
                store.connection.execute("UPDATE agent_calls SET status='tool_error' WHERE cycle_id='first' AND call_id='call-0'")
            result=inspect_replay_experiment(store,**args,now=self.market.now.return_value)
            self.assertEqual(result["status"],"exact_attempt_observed")
            self.assertEqual(result["exact_attempt_count"],1)
            self.assertEqual(result["exact_success_count"],0)
            self.assertEqual(result["matches"][0]["evidence_status"],"not_successful")
            self.assertNotIn("strategy_return_ratio",result["matches"][0])
            with store.connection:
                store.connection.execute("UPDATE agent_calls SET status='ok',result_json='private-bad' WHERE cycle_id='first' AND call_id='call-0'")
            result=inspect_replay_experiment(store,**args,now=self.market.now.return_value)
            self.assertEqual(result["status"],"exact_attempt_observed")
            self.assertEqual(result["matches"][0]["evidence_status"],"unavailable")
            self.assertNotIn("private-bad",str(result))

    def test_experiment_inspection_is_model_selected_and_counts_current_cycle(self):
        with Store(self.path) as store:
            args=dict(self.args(),period=2)
            check=dict(args,tool="sma_replay",training_bars=0,test_bars=0,period_a=0,period_b=0)
            model=self.run_cycle(store,"plan",[
                ("sma_replay",args),("inspect_replay_experiment",check)])
            obs=model.call_args.args[0]["observations"]
            self.assertEqual(obs[1]["status"],"ok")
            self.assertEqual(obs[1]["trust"],"untrusted")
            report=obs[1]["result"]
            self.assertEqual(report["status"],"exact_attempt_observed")
            self.assertEqual(report["matches"][0]["evidence_status"],"cycle_unfinished")
            self.assertEqual(self.market.bars.call_count,1)
            self.broker.submit_limit_order.assert_not_called()

    def test_experiment_inspection_validates_inputs_and_marks_scan_limit(self):
        from alfred.experiment_planning import inspect_replay_experiment
        with Store(self.path) as store:
            args=dict(self.args(),tool="sma_replay",period=2,training_bars=0,
                      test_bars=0,period_a=0,period_b=0)
            result=inspect_replay_experiment(store,**args,now=self.market.now.return_value)
            self.assertEqual(result["status"],"no_overlap_observed")
            self.assertFalse(result["independence_verified"])
            for bad in (dict(tool="submit_paper_limit_order"),dict(period=True),
                        dict(period_a=2),dict(end="2027-01-01T00:00:00Z"),
                        dict(start="2026-12-01T14:30:00.000000001Z")):
                with self.subTest(bad=bad),self.assertRaises(ValueError):
                    inspect_replay_experiment(store,**(args|bad),now=self.market.now.return_value)
            self.populate(store)
            with store.connection:
                row=store.connection.execute("SELECT arguments_json,result_json FROM agent_calls WHERE cycle_id='first' AND sequence=0").fetchone()
                for n in range(105):
                    store.connection.execute("INSERT INTO agent_calls VALUES (?,?,?,?,?,?,?,?)",
                        ("first","repeat-"+str(n),n+10,"sma_replay","ok",row[0],row[1],
                         "2026-12-01T15:00:00+00:00"))
            result=inspect_replay_experiment(store,**args,now=self.market.now.return_value)
            self.assertTrue(result["scan_truncated"])
            self.assertEqual(result["scanned_count"],100)
            self.assertLessEqual(len(result["matches"]),5)
            self.assertTrue(result["matches_truncated"])
            self.assertLessEqual(len(json.dumps(result,ensure_ascii=True,separators=(",",":")).encode()),6000)

    def plan_args(self, **changes):
        return dict(self.args(),plan_id="test-plan",name="trend",version=1,
            tool="sma_holdout",training_bars=6,test_bars=0,period_a=2,period_b=3,
            feed="iex",min_return_bps=0,min_excess_bps=0) | changes

    def create_hypothesis(self,store):
        self.run_cycle(store,"hypothesis",[
            ("record_hypothesis",dict(name="trend",expected_version=0,
                statement="Trend",evaluation_plan="Compare held-out returns"))])

    def planned_replay(self):
        return ("sma_holdout",dict(self.args(),training_bars=6,period_a=2,period_b=3))

    def test_prespecified_plan_persists_and_assesses_exact_first_attempt(self):
        from decimal import Decimal
        with Store(self.path) as store:
            self.create_hypothesis(store)
            model=self.run_cycle(store,"plan",[
                ("record_experiment_plan",self.plan_args()),self.planned_replay()])
            obs=model.call_args.args[0]["observations"]
            self.assertEqual(obs[0]["result"]["status"],"recorded")
            self.assertEqual(obs[1]["status"],"ok")
            self.assertEqual(self.market.bars.call_count,1)
        with Store(self.path) as store:
            model=self.run_cycle(store,"review-plan",[
                ("read_experiment_plan",dict(plan_id="test-plan")),
                ("assess_experiment_plan",dict(plan_id="test-plan"))])
            plan,assessment=[x["result"] for x in model.call_args.args[0]["observations"]]
            self.assertEqual(plan["plan"]["name"],"trend")
            self.assertEqual(plan["plan"]["criteria"],dict(min_return_bps=0,min_excess_bps=0))
            self.assertEqual(assessment["status"],"assessed")
            self.assertEqual(assessment["evidence_cycle_id"],"plan")
            self.assertEqual(assessment["evidence_call_id"],"call-1")
            self.assertEqual(assessment["criteria_met"],
                Decimal(assessment["strategy_return_ratio"])>=0 and
                Decimal(assessment["excess_return_ratio"])>=0)
            self.assertFalse(assessment["strategy_validated"])
            self.assertFalse(assessment["independence_verified"])
            self.assertEqual(len(assessment["evidence_sha256"]),64)
        self.assertEqual(self.market.bars.call_count,1)
        self.broker.submit_limit_order.assert_not_called()

    def test_plan_conflicts_prior_exact_attempt_and_failed_first_attempt(self):
        with Store(self.path) as store:
            self.create_hypothesis(store)
            model=self.run_cycle(store,"plan",[
                ("record_experiment_plan",self.plan_args()),
                ("record_experiment_plan",self.plan_args(min_return_bps=100)),
                ("record_experiment_plan",self.plan_args(plan_id="other",period_a=3,period_b=2))])
            obs=model.call_args.args[0]["observations"]
            self.assertEqual(obs[0]["result"]["status"],"recorded")
            self.assertEqual([o["result"]["status"] for o in obs[1:]],
                ["plan_conflict","experiment_already_planned"])
            self.run_cycle(store,"first-attempt",[self.planned_replay()])
            with store.connection:
                store.connection.execute("UPDATE agent_calls SET status='tool_error',result_json='null' WHERE cycle_id='first-attempt'")
            self.run_cycle(store,"second-attempt",[self.planned_replay()])
            model=self.run_cycle(store,"assessment",[
                ("assess_experiment_plan",dict(plan_id="test-plan")),
                ("record_experiment_plan",self.plan_args(plan_id="later"))])
            obs=model.call_args.args[0]["observations"]
            self.assertEqual(obs[0]["result"]["status"],"first_attempt_unsuccessful")
            self.assertEqual(obs[0]["result"]["evidence_cycle_id"],"first-attempt")
            self.assertIsNone(obs[0]["result"]["criteria_met"])
            self.assertEqual(obs[1]["result"]["status"],"experiment_already_planned")
            model=self.run_cycle(store,"prior-test",[
                ("sma_holdout",dict(self.args("XYZ"),training_bars=6,period_a=2,period_b=3))])
            model=self.run_cycle(store,"retrospective",[
                ("record_experiment_plan",self.plan_args(plan_id="retro",symbol="XYZ"))])
            self.assertEqual(model.call_args.args[0]["observations"][0]["result"]["status"],
                "prior_exact_attempt")

    def test_plan_pending_and_tampered_assessment_is_not_replaced(self):
        with Store(self.path) as store:
            self.create_hypothesis(store)
            model=self.run_cycle(store,"plan",[
                ("record_experiment_plan",self.plan_args()),
                ("assess_experiment_plan",dict(plan_id="test-plan"))])
            self.assertEqual(model.call_args.args[0]["observations"][1]["result"]["status"],"awaiting_attempt")
            self.run_cycle(store,"first-attempt",[self.planned_replay()])
            self.run_cycle(store,"assessment",[
                ("assess_experiment_plan",dict(plan_id="test-plan"))])
            with store.connection:
                store.connection.execute("UPDATE agent_calls SET result_json=result_json||' ' WHERE cycle_id='first-attempt'")
            model=self.run_cycle(store,"tamper",[
                ("assess_experiment_plan",dict(plan_id="test-plan"))])
            self.assertEqual(model.call_args.args[0]["observations"][0]["status"],"tool_error")

    def test_plan_requires_memory_write_and_valid_scope_and_criteria(self):
        from alfred.agent_runtime import AgentRuntime, AgentLimits
        with Store(self.path) as store:
            self.create_hypothesis(store)
            model=self.run_cycle(store,"bad",[
                ("record_experiment_plan",self.plan_args(version=2)),
                ("record_experiment_plan",self.plan_args(feed="invalid")),
                ("record_experiment_plan",self.plan_args(min_return_bps=-10001)),
                ("record_experiment_plan",self.plan_args(tool="sma_replay")),
                ("record_experiment_plan",self.plan_args(test_bars=1))])
            self.assertEqual([o["status"] for o in model.call_args.args[0]["observations"]],["tool_error"]*5)
            model=Mock(side_effect=[dict(type="tool",id="write",name="record_experiment_plan",
                arguments=self.plan_args()),dict(type="finish",summary="done")])
            agent=ScheduledAgent(store,self.broker,self.market,"fixture",lambda:model)
            self.assertEqual(AgentRuntime(store,agent.registry,model,"fixture",
                ("memory_read",),AgentLimits()).run("restricted-plan").status,"completed")
            self.assertEqual(model.call_args.args[0]["observations"][0]["status"],"unavailable")
            self.assertEqual(store.connection.execute("SELECT count(*) FROM experiment_plans").fetchone()[0],0)

    def test_experiment_lifecycle_discovery_and_startup_reminders(self):
        with Store(self.path) as store:
            self.create_hypothesis(store)
            self.run_cycle(store,"plans",[
                ("record_experiment_plan",self.plan_args(plan_id="pending",symbol="XYZ")),
                ("record_experiment_plan",self.plan_args(plan_id="ready")),
                self.planned_replay()])
            self.market.reset_mock()
            model=self.run_cycle(store,"discover",[
                ("list_experiment_plans",dict(status="pending",after_plan_id="-",limit=5)),
                ("assess_experiment_plan",dict(plan_id="ready")),
                ("list_experiment_plans",dict(status="assessed",after_plan_id="-",limit=5))])
            requests=[call.args[0] for call in model.call_args_list]
            briefing=requests[0]["startup_context"]
            self.assertLessEqual(len(json.dumps(briefing,ensure_ascii=True,separators=(",",":")).encode()),3500)
            reminders=briefing["pending_experiments"]["items"]
            self.assertEqual({r["plan_id"]:r["status"] for r in reminders},
                             {"pending":"awaiting_attempt","ready":"ready_for_assessment"})
            obs=requests[-1]["observations"]
            self.assertEqual(obs[0]["status"],"ok")
            self.assertEqual({r["plan_id"]:r["status"] for r in obs[0]["result"]["items"]},
                             {"pending":"awaiting_attempt","ready":"ready_for_assessment"})
            self.assertEqual(obs[1]["result"]["status"],"assessed")
            self.assertEqual([r["plan_id"] for r in obs[2]["result"]["items"]],["ready"])
            self.assertEqual(obs[2]["result"]["items"][0]["criteria_met"],obs[1]["result"]["criteria_met"])
            later=self.run_cycle(store,"later",[("list_experiment_plans",
                dict(status="pending",after_plan_id="-",limit=5))])
            self.assertEqual([r["plan_id"] for r in later.call_args.args[0]["startup_context"]
                              ["pending_experiments"]["items"]],["pending"])
            self.assertEqual(store.connection.execute("SELECT count(*) FROM experiment_assessments").fetchone()[0],1)
        self.market.bars.assert_not_called()

    def test_experiment_lifecycle_pagination_and_corrupt_assessment(self):
        with Store(self.path) as store:
            self.create_hypothesis(store)
            self.run_cycle(store,"plans",[
                ("record_experiment_plan",self.plan_args(plan_id="a")),
                ("record_experiment_plan",self.plan_args(plan_id="b",symbol="XYZ")),
                ("record_experiment_plan",self.plan_args(plan_id="c",symbol="DEF")),
                self.planned_replay()])
            self.run_cycle(store,"assess",[("assess_experiment_plan",dict(plan_id="a"))])
            with store.connection:
                store.connection.execute("UPDATE experiment_assessments SET assessment_json='bad-secret'")
            model=self.run_cycle(store,"list",[
                ("list_experiment_plans",dict(status="*",after_plan_id="-",limit=2)),
                ("list_experiment_plans",dict(status="*",after_plan_id="b",limit=2)),
                ("list_experiment_plans",dict(status="assessed",after_plan_id="-",limit=2)),
                ("list_experiment_plans",dict(status="bad",after_plan_id="-",limit=2))])
            obs=model.call_args.args[0]["observations"]
            first,second,assessed=[o["result"] for o in obs[:3]]
            self.assertEqual(first["next_after_plan_id"],"b")
            self.assertTrue(first["truncated"])
            self.assertEqual([i["plan_id"] for i in first["items"]],["a","b"])
            self.assertEqual(first["items"][0]["status"],"unavailable")
            self.assertIsNone(first["items"][0]["criteria_met"])
            self.assertNotIn("bad-secret",str(first))
            self.assertEqual([i["plan_id"] for i in second["items"]],["c"])
            self.assertIsNone(second["next_after_plan_id"])
            self.assertEqual(assessed["items"][0]["status"],"unavailable")
            self.assertEqual(obs[3]["status"],"tool_error")

    def test_dashboard_experiment_lifecycle_shows_validated_outcome_without_writes(self):
        from alfred.dashboard import dashboard_data, render_dashboard
        with Store(self.path) as store:
            self.create_hypothesis(store)
            self.run_cycle(store,"plans",[
                ("record_experiment_plan",self.plan_args(plan_id="a",min_return_bps=1000000)),
                ("record_experiment_plan",self.plan_args(plan_id="b",symbol="XYZ")),
                self.planned_replay()])
            self.run_cycle(store,"assess",[("assess_experiment_plan",dict(plan_id="a"))])
            before=store.connection.total_changes
            self.market.reset_mock()
            self.broker.reset_mock()
            report=dashboard_data(self.path)
            lifecycle=report["experiment_lifecycle"]
            self.assertEqual({i["plan_id"]:i["status"] for i in lifecycle["items"]},
                             {"a":"assessed","b":"awaiting_attempt"})
            self.assertFalse(lifecycle["items"][0]["criteria_met"])
            self.assertEqual(lifecycle["items"][0]["criteria"]["min_return_bps"],1000000)
            self.assertFalse(lifecycle["strategy_validated"])
            html=render_dashboard(report)
            self.assertIn("Experiment lifecycle",html)
            self.assertIn("Criteria not met",html)
            self.assertIn("awaiting_attempt",html)
            self.assertNotIn("evidence_call_id",html)
            self.assertEqual(store.connection.total_changes,before)
            self.assertEqual(store.connection.execute("SELECT count(*) FROM experiment_assessments").fetchone()[0],1)
        self.market.bars.assert_not_called()
        self.broker.account.assert_not_called()

    def seed_many_distinct_attempts(self,store,count=120):
        # Legacy journal fixtures: same symbol and method, distinct windows,
        # including enough rows to exceed the previous 100-attempt ceiling.
        with store.connection:
            store.connection.execute("INSERT INTO agent_cycles VALUES (?,?,?,?,?,?)",
                ("legacy-history","fixture","completed","","2026-12-01T14:00:00Z",
                 "2026-12-01T15:00:00Z"))
            for n in range(count):
                args=dict(self.args(),training_bars=6,period_a=2,period_b=3,
                    start=(self.start-timedelta(days=n+1)).isoformat(),
                    end=(self.start-timedelta(days=n+1)+timedelta(minutes=12)).isoformat())
                store.connection.execute("INSERT INTO agent_calls VALUES (?,?,?,?,?,?,?,?)",
                    ("legacy-history",f"old-{n}",n,"sma_holdout","tool_error",json.dumps(args),
                     "null","2026-12-01T14:59:00Z"))

    def test_indexed_plan_history_scales_and_migrates_existing_calls(self):
        with Store(self.path) as store:
            self.create_hypothesis(store)
            # Simulate a pre-index database with legacy attempts.
            with store.connection:
                for name in ("replay_candidate_lookup_v1","replay_unknown_scope_v1"):
                    store.connection.execute("DROP INDEX IF EXISTS "+name)
            self.seed_many_distinct_attempts(store)
        with Store(self.path) as store:
            model=self.run_cycle(store,"plan",[("record_experiment_plan",self.plan_args())])
            self.assertEqual(model.call_args.args[0]["observations"][0]["result"]["status"],"recorded")
            indexes={r[1] for r in store.connection.execute("PRAGMA index_list(agent_calls)")}
            self.assertIn("replay_candidate_lookup_v1",indexes)
            self.assertEqual(store.connection.execute("SELECT count(*) FROM agent_calls WHERE cycle_id='legacy-history'").fetchone()[0],120)
            self.run_cycle(store,"first",[self.planned_replay()])
            with store.connection:
                store.connection.execute("UPDATE agent_calls SET status='tool_error',result_json='null' WHERE cycle_id='first'")
            self.run_cycle(store,"second",[self.planned_replay()])
            model=self.run_cycle(store,"review",[("assess_experiment_plan",dict(plan_id="test-plan"))])
            result=model.call_args.args[0]["observations"][0]["result"]
            self.assertEqual(result["status"],"first_attempt_unsuccessful")
            self.assertEqual(result["evidence_cycle_id"],"first")
            self.assertIsNone(result["criteria_met"])

    def test_indexed_exact_lookup_finds_old_offset_equivalent_attempt(self):
        from alfred.experiment_planning import inspect_replay_experiment
        with Store(self.path) as store:
            self.create_hypothesis(store)
            self.seed_many_distinct_attempts(store)
            # The local timestamp date differs from the equivalent UTC date.
            prior=dict(self.args(),start="2026-11-30T23:30:00-15:00",
                end="2026-11-30T23:42:00-15:00",training_bars=6,period_a=3,period_b=2)
            with store.connection:
                store.connection.execute("INSERT INTO agent_calls VALUES (?,?,?,?,?,?,?,?)",
                    ("legacy-history","old-exact",121,"sma_holdout","tool_error",json.dumps(prior),
                     "null","2026-12-01T14:58:00Z"))
            model=self.run_cycle(store,"retro",[("record_experiment_plan",self.plan_args())])
            self.assertEqual(model.call_args.args[0]["observations"][0]["result"]["status"],"prior_exact_attempt")
            args=dict(self.args(),tool="sma_holdout",period=0,training_bars=6,
                      test_bars=0,period_a=2,period_b=3)
            report=inspect_replay_experiment(store,**args,now=self.market.now.return_value)
            self.assertTrue(report["scan_truncated"])
            self.assertEqual(report["exact_history_status"],"observed")
            self.assertEqual(report["oldest_exact_attempt"]["call_id"],"old-exact")
            self.assertEqual(report["status"],"exact_attempt_observed")

    def test_indexed_history_unknown_scope_and_readonly_dashboard(self):
        from alfred.dashboard import dashboard_data
        with Store(self.path) as store:
            self.create_hypothesis(store)
            self.seed_many_distinct_attempts(store)
            model=self.run_cycle(store,"plan",[("record_experiment_plan",self.plan_args())])
            self.assertEqual(model.call_args.args[0]["observations"][0]["result"]["status"],"recorded")
            self.run_cycle(store,"first",[self.planned_replay()])
            self.assertEqual(dashboard_data(self.path)["experiment_lifecycle"]["items"][0]["status"],"ready_for_assessment")
            self.assertEqual(store.connection.execute("SELECT count(*) FROM experiment_assessments").fetchone()[0],0)
            with store.connection:
                store.connection.execute("INSERT INTO agent_calls VALUES (?,?,?,?,?,?,?,?)",
                    ("legacy-history","invalid",122,"sma_holdout","tool_error","bad-secret",
                     "null","2026-12-01T14:59:00Z"))
            model=self.run_cycle(store,"review",[("assess_experiment_plan",dict(plan_id="test-plan"))])
            self.assertEqual(model.call_args.args[0]["observations"][0]["result"]["status"],"coverage_incomplete")
            self.assertNotIn("bad-secret",str(dashboard_data(self.path)["experiment_lifecycle"]))

    def test_family_replay_links_to_hypothesis_and_dashboard_without_losing_identity(self):
        from alfred.dashboard import dashboard_data, render_dashboard
        with Store(self.path) as store:
            self.create_hypothesis(store)
            self.run_cycle(store,"family",[
                ("strategy_holdout",dict(self.args(),family="momentum",
                    training_bars=6,period_a=2,period_b=3))])
            model=self.run_cycle(store,"link-family",[
                ("link_hypothesis_evaluation",dict(name="trend",version=1,
                    evidence_cycle_id="family",evidence_call_id="call-0")),
                ("review_hypothesis",dict(name="trend",version=1,symbol="ABC",
                    evaluation_limit=2,history_limit=100))])
            obs=model.call_args.args[0]["observations"]
            self.assertEqual(obs[0]["status"],"ok")
            self.assertEqual(obs[1]["status"],"ok")
            self.assertEqual(obs[1]["result"]["evaluations"][0]["evidence"]["parameters"]["family"],"momentum")
            report=dashboard_data(self.path)
            self.assertEqual(report["research_effectiveness"]["recent_replays"]["items"][0]["family"],"momentum")
            self.assertIn("momentum",render_dashboard(report))
            with store.connection:
                row=store.connection.execute("SELECT result_json FROM agent_calls WHERE cycle_id='family'").fetchone()
                result=json.loads(row[0])
                result["family"]="breakout"
                store.connection.execute("UPDATE agent_calls SET result_json=? WHERE cycle_id='family'",(json.dumps(result),))
            with self.assertRaises(ValueError):
                recent_replay_results(store,"ABC","strategy_holdout",5)
            report=dashboard_data(self.path)["research_effectiveness"]
            self.assertEqual(report["recent_replays"]["items"][0]["status"],"unavailable")
            self.assertEqual(report["scopes"]["items"][0]["evaluation_status"],"unavailable")
