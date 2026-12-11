"""Locally prespecified hypothetical experiments; never trading authorization."""
from datetime import datetime, timezone
from decimal import Decimal, localcontext
import hashlib
import json

from alfred.experiment_planning import _canonical, _stamp
from alfred.hypotheses import _name, _integer, _MAX_VERSION
from alfred.research_memory import _replay_summary

SCAN_LIMIT = 100
LIST_MAX_BYTES = 6000


def _json(value):
    return json.dumps(value,ensure_ascii=True,allow_nan=False,sort_keys=True,separators=(",",":"))


def _digest(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _plan(args,now):
    args=dict(args)
    plan_id,name,version=(args.pop(k) for k in ("plan_id","name","version"))
    if not _name(plan_id) or not _name(name) or not _integer(version,1,_MAX_VERSION):
        raise ValueError("Invalid experiment identity")
    feed,tool=args.pop("feed"),args.pop("tool")
    if feed not in ("iex","sip") or tool not in ("sma_holdout","sma_walk_forward"):
        raise ValueError("Invalid held-out experiment")
    criteria={k:args.pop(k) for k in ("min_return_bps","min_excess_bps")}
    if not all(_integer(v,-10000,1000000) for v in criteria.values()):
        raise ValueError("Invalid experiment thresholds")
    if tool=="sma_holdout":
        if not _integer(args.pop("test_bars"),0,0):
            raise ValueError("Unused test bars must be zero")
    candidate=_canonical(tool,args,now)
    return dict(plan_id=plan_id,name=name,version=version,feed=feed,tool=tool,
                arguments=candidate,criteria=criteria)


def _candidate_key(plan):
    # Different thresholds, hypothesis names, or feed cannot re-register the
    # same experiment parameters as a new prespecified local experiment.
    return _digest([plan["tool"],plan["arguments"]])


class ExperimentJournal:
    def __init__(self,store,now=lambda:datetime.now(timezone.utc)):
        self.db=store.connection
        self.now=now
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS experiment_plans (
                plan_id TEXT PRIMARY KEY, candidate_sha256 TEXT NOT NULL UNIQUE,
                plan_json TEXT NOT NULL, plan_sha256 TEXT NOT NULL,
                cycle_id TEXT NOT NULL, call_id TEXT NOT NULL,
                created_at TEXT NOT NULL, UNIQUE(cycle_id,call_id))""")
            self.db.execute("""CREATE TABLE IF NOT EXISTS experiment_assessments (
                plan_id TEXT PRIMARY KEY REFERENCES experiment_plans(plan_id),
                evidence_cycle_id TEXT NOT NULL,evidence_call_id TEXT NOT NULL,
                evidence_sha256 TEXT NOT NULL,assessment_json TEXT NOT NULL,
                assessment_sha256 TEXT NOT NULL,cycle_id TEXT NOT NULL,
                call_id TEXT NOT NULL, UNIQUE(cycle_id,call_id))""")

    @classmethod
    def read_only(cls,store,now=lambda:datetime.now(timezone.utc)):
        if store.connection.execute("PRAGMA query_only").fetchone()[0]!=1:
            raise ValueError("Read-only experiment reader requires query_only")
        reader=cls.__new__(cls)
        reader.db=store.connection
        reader.now=now
        return reader

    def _writer(self,cycle_id,call_id,tool,args):
        row=self.db.execute("""SELECT a.*,c.status AS cycle_status FROM agent_calls a
            JOIN agent_cycles c ON c.cycle_id=a.cycle_id
            WHERE a.cycle_id=? AND a.call_id=? AND a.tool=? AND a.status='started'
            AND c.status='running'""",(cycle_id,call_id,tool)).fetchone()
        if row is None or json.loads(row["arguments_json"])!=args:
            raise ValueError("Experiment write not reserved")
        _stamp(row["created_at"])
        return row

    def _attempts(self,plan,now):
        # Scan exact method/symbol across timeframes and all statuses. Unknown
        # malformed scopes make coverage incomplete; do not certify novelty.
        rows=self.db.execute("""SELECT a.*,c.status AS cycle_status,c.finished_at,c.model
            FROM agent_calls a LEFT JOIN agent_cycles c ON c.cycle_id=a.cycle_id
            WHERE a.tool=? AND CASE WHEN json_valid(a.arguments_json) THEN
                (json_type(a.arguments_json,'$.symbol') IS NOT 'text'
                 OR json_extract(a.arguments_json,'$.symbol')=?) ELSE 1 END
            AND a.status NOT IN ('unavailable','invalid_arguments')
            ORDER BY a.created_at,a.cycle_id,a.sequence LIMIT ?""",
            (plan["tool"],plan["arguments"]["symbol"],SCAN_LIMIT+1)).fetchall()
        if len(rows)>SCAN_LIMIT:
            return None
        exact=[]
        for row in rows:
            try:
                args=_canonical(row["tool"],json.loads(row["arguments_json"]),now)
                stamp=_stamp(row["created_at"])
                if row["cycle_status"] is None or not _integer(row["sequence"],0,1000000):
                    raise ValueError("Invalid experiment reference")
            except (ValueError,TypeError,KeyError,ArithmeticError):
                return None
            if args==plan["arguments"]:
                exact.append((stamp,row))
        exact.sort(key=lambda pair:(pair[0],pair[1]["cycle_id"],pair[1]["sequence"]))
        return exact

    def record(self,cycle_id,call_id,**args):
        now=self.now()
        plan=_plan(args,now)
        key=_candidate_key(plan)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            writer=self._writer(cycle_id,call_id,"record_experiment_plan",args)
            if self.db.execute("SELECT 1 FROM strategy_hypotheses WHERE name=? AND version=?",
                               (plan["name"],plan["version"])).fetchone() is None:
                raise ValueError("Unknown hypothesis version")
            existing=self.db.execute("SELECT * FROM experiment_plans WHERE plan_id=?",
                                     (plan["plan_id"],)).fetchone()
            if existing is not None:
                self._read(plan["plan_id"],now)
                if existing["plan_json"]==_json(plan):
                    return dict(status="already_recorded",plan_id=plan["plan_id"])
                return dict(status="plan_conflict",plan_id=plan["plan_id"])
            if self.db.execute("SELECT 1 FROM experiment_plans WHERE candidate_sha256=?",
                               (key,)).fetchone():
                return dict(status="experiment_already_planned",plan_id=plan["plan_id"])
            attempts=self._attempts(plan,now)
            if attempts is None:
                return dict(status="coverage_incomplete",plan_id=plan["plan_id"])
            if attempts:
                return dict(status="prior_exact_attempt",plan_id=plan["plan_id"])
            self.db.execute("INSERT INTO experiment_plans VALUES (?,?,?,?,?,?,?)",
                (plan["plan_id"],key,_json(plan),_digest(plan),cycle_id,call_id,writer["created_at"]))
            return dict(status="recorded",plan_id=plan["plan_id"])

    def _read(self,plan_id,now):
        if not _name(plan_id):
            raise ValueError("Invalid experiment identifier")
        row=self.db.execute("""SELECT p.*,a.arguments_json,a.created_at AS writer_created,
            a.sequence,a.tool AS writer_tool FROM experiment_plans p
            LEFT JOIN agent_calls a ON a.cycle_id=p.cycle_id AND a.call_id=p.call_id
            WHERE p.plan_id=?""",(plan_id,)).fetchone()
        if row is None:
            raise ValueError("Unknown experiment plan")
        plan=_plan(json.loads(row["arguments_json"]),now)
        if (plan["plan_id"]!=plan_id or row["writer_tool"]!="record_experiment_plan"
                or row["writer_created"]!=row["created_at"]
                or not _integer(row["sequence"],0,1000000)
                or _json(plan)!=row["plan_json"] or _digest(plan)!=row["plan_sha256"]
                or _candidate_key(plan)!=row["candidate_sha256"]
                or self.db.execute("SELECT 1 FROM strategy_hypotheses WHERE name=? AND version=?",
                    (plan["name"],plan["version"])).fetchone() is None):
            raise ValueError("Experiment plan provenance changed")
        _stamp(row["created_at"])
        return plan,row

    def read(self,plan_id):
        self.db.execute("SAVEPOINT experiment_plan_read")
        try:
            plan,row=self._read(plan_id,self.now())
            return dict(source="experiment_plan_journal",plan=plan,created_at=row["created_at"],
                        strategy_validated=False,independence_verified=False)
        except Exception:
            raise ValueError("Experiment plan unavailable or invalid") from None
        finally:
            self.db.execute("RELEASE experiment_plan_read")

    def _outcome(self,plan,plan_row,row,now):
        if row["cycle_id"]==plan_row["cycle_id"]:
            if row["sequence"]<=plan_row["sequence"]:
                raise ValueError("Attempt predates plan")
        if _stamp(row["created_at"])<=_stamp(plan_row["created_at"]):
            raise ValueError("Attempt chronology ambiguous")
        if row["cycle_status"]=="running" or row["finished_at"] is None:
            return None
        digest=_digest([row["tool"],row["arguments_json"],row["status"],row["result_json"],
                        row["created_at"],row["sequence"],row["finished_at"]])
        result=dict(status="first_attempt_unsuccessful",plan_id=plan["plan_id"],
            evidence_cycle_id=row["cycle_id"],evidence_call_id=row["call_id"],
            evidence_sha256=digest,criteria=plan["criteria"],criteria_met=None,
            strategy_validated=False,independence_verified=False,
            strategy_return_ratio=None,benchmark_return_ratio=None,excess_return_ratio=None)
        if row["status"]=="ok":
            try:
                evidence=_replay_summary(row,plan["arguments"]["symbol"])
                if evidence["feed"]!=plan["feed"]:
                    return dict(result,status="first_attempt_feed_mismatch")
                with localcontext() as ctx:
                    ctx.prec=80
                    strategy=Decimal(evidence["strategy_return_ratio"])
                    benchmark=Decimal(evidence["benchmark_return_ratio"])
                    # Guard against corrupt extreme exponents in journal text.
                    if any(abs(v)>Decimal("1e12") or (v and abs(v)<Decimal("1e-60"))
                           for v in (strategy,benchmark)):
                        raise ValueError("Unsupported return")
                    excess=strategy-benchmark
                    result.update(status="assessed",strategy_return_ratio=str(strategy),
                        benchmark_return_ratio=str(benchmark),excess_return_ratio=str(excess),
                        criteria_met=(strategy*10000>=plan["criteria"]["min_return_bps"]
                                      and excess*10000>=plan["criteria"]["min_excess_bps"]))
            except (ValueError,TypeError,KeyError,ArithmeticError):
                result["status"]="first_attempt_evidence_unavailable"
        return result

    def assess(self,cycle_id,call_id,plan_id):
        now=self.now()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self._writer(cycle_id,call_id,"assess_experiment_plan",dict(plan_id=plan_id))
            plan,plan_row=self._read(plan_id,now)
            result,existing=self._inspect(plan,plan_row,now)
            if existing or result["status"] in ("coverage_incomplete","awaiting_attempt","awaiting_terminal_attempt"):
                return result
            self.db.execute("INSERT INTO experiment_assessments VALUES (?,?,?,?,?,?,?,?)",
                (plan_id,result["evidence_cycle_id"],result["evidence_call_id"],result["evidence_sha256"],
                 _json(result),_digest(result),cycle_id,call_id))
            return result

    def _inspect(self,plan,plan_row,now):
        plan_id=plan["plan_id"]
        old=self.db.execute("SELECT * FROM experiment_assessments WHERE plan_id=?",(plan_id,)).fetchone()
        if old is not None:
            source=self.db.execute("""SELECT a.*,c.status AS cycle_status,c.finished_at,c.model
                FROM agent_calls a JOIN agent_cycles c ON c.cycle_id=a.cycle_id
                WHERE a.cycle_id=? AND a.call_id=?""",
                (old["evidence_cycle_id"],old["evidence_call_id"])).fetchone()
            if source is None or source["tool"]!=plan["tool"] or _canonical(
                    source["tool"],json.loads(source["arguments_json"]),now)!=plan["arguments"]:
                raise ValueError("Assessment evidence changed")
            result=self._outcome(plan,plan_row,source,now)
            if (result is None or result["evidence_sha256"]!=old["evidence_sha256"]
                    or _json(result)!=old["assessment_json"] or _digest(result)!=old["assessment_sha256"]):
                raise ValueError("Assessment evidence changed")
            return result,True
        attempts=self._attempts(plan,now)
        if attempts is None:
            return dict(status="coverage_incomplete",plan_id=plan_id,criteria_met=None),False
        if not attempts:
            return dict(status="awaiting_attempt",plan_id=plan_id,criteria_met=None),False
        if len(attempts)>1 and attempts[0][0]==attempts[1][0] and (
                attempts[0][1]["cycle_id"]!=attempts[1][1]["cycle_id"]):
            return dict(status="coverage_incomplete",plan_id=plan_id,criteria_met=None),False
        result=self._outcome(plan,plan_row,attempts[0][1],now)
        if result is None:
            return dict(status="awaiting_terminal_attempt",plan_id=plan_id,criteria_met=None),False
        return result,False

    def list_plans(self,status,after_plan_id,limit):
        if (status not in ("pending","assessed","*")
                or not (after_plan_id=="-" or _name(after_plan_id))
                or not _integer(limit,1,10)):
            raise ValueError("Invalid experiment plan list")
        now=self.now()
        self.db.execute("SAVEPOINT experiment_list")
        try:
            rows=self.db.execute("""SELECT p.plan_id,a.plan_id IS NOT NULL AS assessed
                FROM experiment_plans p LEFT JOIN experiment_assessments a ON a.plan_id=p.plan_id
                WHERE p.plan_id>? AND (?='*' OR (?='assessed' AND a.plan_id IS NOT NULL)
                    OR (?='pending' AND a.plan_id IS NULL))
                ORDER BY p.plan_id LIMIT ?""",
                (after_plan_id,status,status,status,limit+1)).fetchall()
            report=dict(source="experiment_plan_journal",status="ok" if rows else "not_observed",
                filter=status,items=[],truncated=len(rows)>limit,next_after_plan_id=None,
                strategy_validated=False,independence_verified=False,broker_refreshed=False)
            for index,row in enumerate(rows[:limit]):
                plan_id=row["plan_id"]
                if not _name(plan_id):
                    raise ValueError("Invalid experiment list identifier")
                item=dict(plan_id=plan_id,status="unavailable",criteria_met=None)
                try:
                    plan,plan_row=self._read(plan_id,now)
                    item.update(name=plan["name"],version=plan["version"],tool=plan["tool"],
                        symbol=plan["arguments"]["symbol"],created_at=plan_row["created_at"],
                        criteria=plan["criteria"])
                    result,existing=self._inspect(plan,plan_row,now)
                    if existing:
                        item.update({key:result[key] for key in ("status","criteria_met",
                            "strategy_return_ratio","benchmark_return_ratio","excess_return_ratio")})
                    elif result["status"] in ("awaiting_attempt","awaiting_terminal_attempt","coverage_incomplete"):
                        item["status"]=result["status"]
                    else:
                        item["status"]="ready_for_assessment"
                except Exception:
                    # Never expose raw journal text or misleading criteria results.
                    pass
                more=index+1<len(rows)
                candidate=dict(report,items=[*report["items"],item],truncated=more,
                    next_after_plan_id=plan_id if more else None)
                if len(_json(candidate).encode())>LIST_MAX_BYTES:
                    if not report["items"]:
                        raise ValueError("Experiment list entry exceeds budget")
                    break
                report=candidate
            return report
        finally:
            self.db.execute("RELEASE experiment_list")
