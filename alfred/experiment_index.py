"""Indexed coarse candidate lookup; exact identity always verified in Python.

Only standard SQLite expressions are persisted, so backup, restore and other
SQLite writers do not need a process-specific SQL function.
"""
from datetime import timedelta
import json

# All JSON functions receive valid JSON even on corrupt legacy rows.
_DOCUMENT = "CASE WHEN json_valid(arguments_json) THEN arguments_json ELSE '{}' END"


def _field(key):
    return f"json_extract({_DOCUMENT}, '$.{key}')"


_SYMBOL = _field("symbol")
_ELIGIBLE = ("tool IN ('sma_replay','sma_holdout','sma_walk_forward') "
             "AND status NOT IN ('unavailable','invalid_arguments')")
_UNKNOWN = f"typeof({_SYMBOL}) != 'text'"
_FIELDS = ("timeframe", "cost_bps", "period", "training_bars", "test_bars")
_LOW = f"min({_field('period_a')},{_field('period_b')})"
_HIGH = f"max({_field('period_a')},{_field('period_b')})"
_DAY = f"substr({_field('start')},1,10)"
_EXPRESSIONS = (*(_field(key) for key in _FIELDS), _LOW, _HIGH)


def initialize_replay_indexes(db):
    # SQLite builds the indexes over legacy rows atomically and maintains
    # them on future insert/update/delete, without rewriting source evidence.
    db.execute(f"""CREATE INDEX IF NOT EXISTS replay_candidate_lookup_v1
        ON agent_calls(tool,{_SYMBOL},{','.join(_EXPRESSIONS)},{_DAY})
        WHERE {_ELIGIBLE}""")
    db.execute(f"""CREATE INDEX IF NOT EXISTS replay_unknown_scope_v1
        ON agent_calls(tool) WHERE {_ELIGIBLE} AND {_UNKNOWN}""")


def oldest_exact_attempts(db, tool, candidate, now, *, canonical, stamp):
    """Return at most the earliest two matches, or None for unknown coverage.

    Candidate time buckets are intentionally coarse: any valid offset can
    move a local calendar date by one day. Exact UTC instants and all typed
    parameters are compared after selection, not by SQLite date rounding.
    """
    if db.execute(f"""SELECT 1 FROM agent_calls WHERE {_ELIGIBLE}
        AND tool=? AND {_UNKNOWN} LIMIT 1""",(tool,)).fetchone():
        return None
    day=stamp(candidate["start"]).date()
    first=(day-timedelta(days=1)).isoformat() if day.year>1 or day.month>1 or day.day>1 else day.isoformat()
    last=(day+timedelta(days=1)).isoformat() if (day.year,day.month,day.day)!=(9999,12,31) else day.isoformat()
    params=[tool,candidate["symbol"],*(candidate.get(key) for key in _FIELDS),
            candidate.get("period_a"),candidate.get("period_b"),first,last]
    conditions=" AND ".join(f"{expr} IS ?" for expr in _EXPRESSIONS)
    # Fetch only candidate metadata here. Result payloads are retrieved for
    # at most two selected rows, even if an experiment was repeated often.
    sql=f"""SELECT cycle_id,call_id,sequence,arguments_json,created_at
        FROM agent_calls WHERE {_ELIGIBLE} AND tool=? AND {_SYMBOL}=?
        AND {conditions} AND {_DAY} BETWEEN ? AND ?"""
    earliest=[]
    for row in db.execute(sql,params):
        try:
            args=canonical(tool,json.loads(row["arguments_json"]),now)
            if args!=candidate:
                continue
            if (type(row["sequence"]) is not int or not 0<=row["sequence"]<=1000000
                    or not isinstance(row["cycle_id"],str) or not 0<len(row["cycle_id"])<=256
                    or not isinstance(row["call_id"],str) or not 0<len(row["call_id"])<=128):
                raise ValueError("Invalid experiment reference")
            key=(stamp(row["created_at"]),row["cycle_id"],row["sequence"])
        except (ValueError,TypeError,KeyError,ArithmeticError):
            return None
        earliest.append((key,row["call_id"]))
        earliest.sort()
        del earliest[2:]
    result=[]
    for key,call_id in earliest:
        row=db.execute("""SELECT a.*,c.status AS cycle_status,c.finished_at,c.model
            FROM agent_calls a LEFT JOIN agent_cycles c ON c.cycle_id=a.cycle_id
            WHERE a.cycle_id=? AND a.call_id=?""",(key[1],call_id)).fetchone()
        if row is None or row["cycle_status"] is None:
            return None
        result.append((key[0],row))
    return result
