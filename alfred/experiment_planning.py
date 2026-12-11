"""Advisory experiment planning from local journal evidence, never a trading gate."""
from datetime import datetime, timedelta, timezone
import json
import re
import sqlite3

from alfred.market_tools import _symbol, _time, _TIMEFRAMES, _limit
from alfred.research_memory import _replay_summary, _SMA_REPLAY_TOOLS
from alfred.experiment_index import oldest_exact_attempts

SCAN_LIMIT = 100
MATCH_LIMIT = 5
REPORT_BYTES = 6000


def _stamp(value):
    # datetime only retains microseconds. Reject finer precision rather than
    # silently treating distinct requested intervals as exact matches.
    if not isinstance(value,str) or re.search(r"\.[0-9]{7,}",value):
        raise ValueError("Unsupported timestamp precision")
    return _time(value).astimezone(timezone.utc)


def _canonical(tool, args, now):
    if tool not in _SMA_REPLAY_TOOLS or not isinstance(args,dict):
        raise ValueError("Invalid experiment method")
    fields={"symbol","timeframe","start","end","cost_bps"}
    if tool=="sma_replay":
        fields.add("period")
    else:
        fields.update(("training_bars","period_a","period_b"))
        if tool=="sma_walk_forward":
            fields.add("test_bars")
    if set(args)!=fields:
        raise ValueError("Invalid experiment arguments")
    result=dict(args)
    _symbol(result["symbol"])
    if result["timeframe"] not in _TIMEFRAMES:
        raise ValueError("Invalid timeframe")
    start,end=_stamp(result["start"]),_stamp(result["end"])
    if not start<end<=now or end-start>timedelta(days=366):
        raise ValueError("Invalid experiment interval")
    result.update(start=start.isoformat(),end=end.isoformat())
    _limit(result["cost_bps"],1000,0)
    if tool=="sma_replay":
        _limit(result["period"],50,2)
    else:
        a,b=sorted((_limit(result["period_a"],50,2),_limit(result["period_b"],50,2)))
        training=_limit(result["training_bars"],99 if tool=="sma_holdout" else 98)
        if a==b or training<=b:
            raise ValueError("Invalid training windows")
        if tool=="sma_holdout":
            if training+b>=100:
                raise ValueError("Insufficient possible holdout bars")
        else:
            test=_limit(result["test_bars"],49)
            if training+2*test>100:
                raise ValueError("Insufficient possible walk-forward bars")
        result.update(period_a=a,period_b=b)
    return result


def _bytes(value):
    return len(json.dumps(value,ensure_ascii=True,allow_nan=False,
                          separators=(",",":")).encode())


def inspect_replay_experiment(store, *, tool, symbol, timeframe, start, end,
                              period, training_bars, test_bars, period_a, period_b,
                              cost_bps, now=None):
    """Inspect a proposed replay before fetching bars; no independence claim."""
    now=datetime.now(timezone.utc) if now is None else now
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("Timezone required")
    if tool not in _SMA_REPLAY_TOOLS:
        raise ValueError("Invalid experiment method")
    optional=dict(period=period,training_bars=training_bars,test_bars=test_bars,
                  period_a=period_a,period_b=period_b)
    used={"period"} if tool=="sma_replay" else {"training_bars","period_a","period_b"}
    if tool=="sma_walk_forward":
        used.add("test_bars")
    if any(type(v) is not int or (k not in used and v!=0) for k,v in optional.items()):
        raise ValueError("Unused experiment parameters must be zero")
    candidate=_canonical(tool,dict(symbol=symbol,timeframe=timeframe,start=start,end=end,
                        cost_bps=cost_bps,**{k:v for k,v in optional.items() if k in used}),now)
    report=dict(source="local_experiment_history",trust="untrusted",
                broker_refreshed=False,independence_verified=False,strategy_validated=False,
                candidate=dict(tool=tool,arguments=candidate),status="no_overlap_observed",
                scanned_count=0,scan_truncated=False,invalid_attempt_count=0,
                exact_attempt_count=0,exact_success_count=0,overlap_count=0,
                matches=[],matches_truncated=False,exact_history_status="not_observed",
                oldest_exact_attempt=None)
    db=store.connection
    db.execute("SAVEPOINT experiment_inspection")
    try:
        tables={row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                            "AND name IN ('agent_calls','agent_cycles')")}
        if not tables:
            return report
        if tables!={"agent_calls","agent_cycles"}:
            return dict(report,status="coverage_incomplete")
        exact_history=oldest_exact_attempts(db,tool,candidate,now,canonical=_canonical,stamp=_stamp)
        if exact_history is None:
            report["exact_history_status"]="coverage_incomplete"
        elif exact_history:
            oldest=exact_history[0][1]
            report["exact_history_status"]="observed"
            item=dict(cycle_id=oldest["cycle_id"],call_id=oldest["call_id"],
                      sequence=oldest["sequence"],evidence_status="not_successful")
            if oldest["cycle_status"]=="running" or oldest["finished_at"] is None:
                item["evidence_status"]="cycle_unfinished"
            elif oldest["status"]=="ok":
                try:
                    evidence=_replay_summary(oldest,symbol)
                    item.update(evidence_status="ok",strategy_return_ratio=evidence["strategy_return_ratio"],
                                benchmark_return_ratio=evidence["benchmark_return_ratio"],
                                feed=evidence["feed"])
                except (ValueError,TypeError,KeyError,ArithmeticError):
                    item["evidence_status"]="unavailable"
            report["oldest_exact_attempt"]=item
        # Include malformed/unknown-symbol replay rows as uncertainty, not as
        # evidence that a candidate is novel. Restrict the history to replay tools.
        rows=db.execute("""SELECT a.cycle_id,a.call_id,a.sequence,a.tool,a.status,
            a.arguments_json,a.result_json,c.model,c.finished_at,c.status AS cycle_status
            FROM agent_calls a LEFT JOIN agent_cycles c ON c.cycle_id=a.cycle_id
            WHERE a.tool IN ('sma_replay','sma_holdout','sma_walk_forward')
            AND CASE WHEN json_valid(a.arguments_json) THEN
                (json_type(a.arguments_json,'$.symbol') IS NOT 'text'
                 OR json_extract(a.arguments_json,'$.symbol')=?)
                ELSE 1 END
            ORDER BY a.created_at DESC,a.cycle_id DESC,a.sequence DESC LIMIT ?""",
            (symbol,SCAN_LIMIT+1)).fetchall()
        report["scan_truncated"]=len(rows)>SCAN_LIMIT
        report["scanned_count"]=min(len(rows),SCAN_LIMIT)
        first,last=_stamp(candidate["start"]),_stamp(candidate["end"])
        matches=[]
        for row in rows[:SCAN_LIMIT]:
            try:
                args=_canonical(row["tool"],json.loads(row["arguments_json"]),now)
                if args["symbol"]!=symbol:
                    raise ValueError("Unknown symbol scope")
                if not (_stamp(args["start"])<last and first<_stamp(args["end"])):
                    continue
                exact=row["tool"]==tool and args==candidate
                ids={key:row[key] for key in ("cycle_id","call_id")}
                if (not isinstance(ids["cycle_id"],str) or not 0<len(ids["cycle_id"])<=256
                        or not isinstance(ids["call_id"],str) or not 0<len(ids["call_id"])<=128
                        or type(row["sequence"]) is not int or not 0<=row["sequence"]<=1_000_000):
                    raise ValueError("Invalid journal reference")
            except (ValueError,TypeError,KeyError,ArithmeticError):
                report["invalid_attempt_count"]+=1
                continue
            item=dict(**ids,sequence=row["sequence"],tool=row["tool"],arguments=args,
                      relation="exact" if exact else "overlap",evidence_status="not_successful")
            report["overlap_count"]+=1
            report["exact_attempt_count"]+=int(exact)
            if row["cycle_status"] is None:
                item["evidence_status"]="unavailable"
            elif row["cycle_status"]=="running" or row["finished_at"] is None:
                item["evidence_status"]="cycle_unfinished"
            elif row["status"]=="ok":
                try:
                    evidence=_replay_summary(row,symbol)
                    item.update(evidence_status="ok",
                                strategy_return_ratio=evidence["strategy_return_ratio"],
                                benchmark_return_ratio=evidence["benchmark_return_ratio"],
                                feed=evidence["feed"],method_version=evidence["method_version"])
                    report["exact_success_count"]+=int(exact)
                except (ValueError,TypeError,KeyError,ArithmeticError):
                    item["evidence_status"]="unavailable"
            matches.append(item)
        # Prefer exact reusable evidence, then other exact attempts, then overlaps.
        matches.sort(key=lambda item:(item["relation"]!="exact",item["evidence_status"]!="ok"))
        if report["exact_success_count"] or (report["oldest_exact_attempt"] or {}).get("evidence_status")=="ok":
            report["status"]="exact_success_observed"
        elif report["exact_attempt_count"] or report["exact_history_status"]=="observed":
            report["status"]="exact_attempt_observed"
        elif report["overlap_count"]:
            report["status"]="overlap_observed"
        elif report["scan_truncated"] or report["invalid_attempt_count"] or report["exact_history_status"]=="coverage_incomplete":
            report["status"]="coverage_incomplete"
        report["matches_truncated"]=len(matches)>MATCH_LIMIT
        for item in matches[:MATCH_LIMIT]:
            updated=dict(report,matches=[*report["matches"],item])
            if _bytes(updated)>REPORT_BYTES:
                report["matches_truncated"]=True
                break
            report=updated
        return report
    except sqlite3.Error:
        return dict(report,status="coverage_incomplete",matches=[],matches_truncated=True)
    finally:
        db.execute("RELEASE experiment_inspection")
