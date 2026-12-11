"""Read-only retrieval of journaled market research, never fresh risk evidence."""
import json
from decimal import Decimal, InvalidOperation
import re

from alfred.market_tools import _symbol, _time


# Explicit allowlist prevents exposing broker mutations, portfolio data, or
# recursively embedding historical memory reports.
_SMA_REPLAY_TOOLS = ("sma_replay", "sma_holdout", "sma_walk_forward")
_REPLAY_TOOLS = (*_SMA_REPLAY_TOOLS, "strategy_replay", "strategy_holdout", "strategy_walk_forward")
_RESEARCH_TOOLS = (
    "discover_assets", "latest_quote", "historical_bars", "recent_news",
    "recent_sec_filings", "sec_financial_facts", "technical_indicators",
    *_REPLAY_TOOLS,
)
_MAX_BYTES = 6000


def _size(value):
    return len(json.dumps(value, ensure_ascii=True, allow_nan=False,
                          separators=(",", ":")).encode("utf-8"))


def _reject_constant(value):
    raise ValueError("Nonfinite journal JSON")


def cycle_research_evidence(store, cycle_id, tool, limit, after_sequence=-1):
    """Return one bounded page of successful research from a terminal cycle."""
    if (not isinstance(cycle_id, str) or not 0 < len(cycle_id) <= 256
            or tool not in (*_RESEARCH_TOOLS, "*")
            or type(limit) is not int or not 1 <= limit <= 5
            or type(after_sequence) is not int or not -1 <= after_sequence <= 1_000_000):
        raise ValueError("Invalid research memory request")
    tools = _RESEARCH_TOOLS if tool == "*" else (tool,)
    placeholders = ",".join("?" for _ in tools)
    rows = store.connection.execute(
        f"""SELECT a.call_id, a.sequence, a.tool, a.arguments_json, a.result_json,
                   a.created_at, c.model, c.status AS cycle_status, c.finished_at
            FROM agent_calls a JOIN agent_cycles c ON a.cycle_id=c.cycle_id
            WHERE a.cycle_id=? AND a.status='ok' AND a.tool IN ({placeholders})
                AND a.sequence > ?
                AND c.finished_at IS NOT NULL AND c.status != 'running'
            ORDER BY a.sequence LIMIT ?""",
        (cycle_id, *tools, after_sequence, limit + 1)).fetchall()
    report = {"source": "agent_journal", "cycle_id": cycle_id,
              "observations": [], "truncated": False, "next_after_sequence": None}

    def page(items, more):
        return dict(report, observations=items,
                    truncated=more or any(i["result_omitted"] for i in items),
                    next_after_sequence=items[-1]["sequence"] if more else None)

    for index, row in enumerate(rows[:limit]):
        item = dict(row)
        if type(item["sequence"]) is not int or not 0 <= item["sequence"] <= 1_000_000:
            raise ValueError("Invalid journal sequence")
        item["arguments"] = json.loads(item.pop("arguments_json"),
                                       parse_constant=_reject_constant)
        item["result"] = json.loads(item.pop("result_json"),
                                    parse_constant=_reject_constant)
        if not isinstance(item["arguments"], dict):
            raise ValueError("Invalid journal arguments")
        item["result_omitted"] = False
        more = index + 1 < len(rows)
        items = report["observations"]
        candidate = page([*items, item], more)
        if _size(candidate) > _MAX_BYTES:
            # Defer a recoverable payload rather than omit it just because
            # earlier observations consumed this page's byte budget.
            if _size(page([item], more)) <= _MAX_BYTES:
                break
            # A payload too large even alone is explicitly omitted.
            item["result"] = None
            item["result_omitted"] = True
            candidate = page([*items, item], more)
            if _size(candidate) > _MAX_BYTES:
                if not items:
                    raise ValueError("Research observation metadata exceeds page budget")
                break
        report = candidate
    return report


def _ratio(value):
    if not isinstance(value, str) or not 0 < len(value) <= 128:
        raise ValueError("Invalid replay return")
    try:
        number = Decimal(value)
        if not number.is_finite() or number < -1:
            raise ValueError("Invalid replay return")
    except InvalidOperation:
        raise ValueError("Invalid replay return") from None
    return value


def _digest(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError("Invalid replay digest")
    return value


def _replay_summary(row, symbol):
    args = json.loads(row["arguments_json"], parse_constant=_reject_constant)
    result = json.loads(row["result_json"], parse_constant=_reject_constant)
    tool = row["tool"]
    try:
        if (not isinstance(args, dict) or not isinstance(result, dict)
                or args["symbol"] != symbol or result["symbol"] != symbol
                or result["source"] != "alpaca" or result["adjustment"] != "raw"
                or result["currency"] != "USD" or result["feed"] not in ("iex", "sip")
                or type(result["method_version"]) is not int or result["method_version"] != 1
                or any(args[key] != result[key] for key in ("timeframe", "start", "end"))
                or args["timeframe"] not in ("1Min", "5Min", "15Min", "1Hour", "1Day", "1Week")
                or not _time(args["start"]) < _time(args["end"]) <= _time(result["retrieved_at"])
                or type(args["cost_bps"]) is not int or not 0 <= args["cost_bps"] <= 1000
                or type(result["cost_bps_per_side"]) is not int
                or args["cost_bps"] != result["cost_bps_per_side"]):
            raise ValueError("Invalid replay provenance")
        params = {"cost_bps": args["cost_bps"]}
        if tool.startswith("strategy_"):
            if (args["family"] not in ("momentum","mean_reversion","breakout")
                    or result["family"] != args["family"] or result["strategy_validated"] is not False):
                raise ValueError("Invalid strategy family provenance")
            params["family"] = args["family"]
        elif "family" in args or "family" in result:
            raise ValueError("Unexpected strategy family")
        if tool in ("sma_replay","strategy_replay"):
            fields = {"period": (2, 50)}
        else:
            fields = {"training_bars": (1, 99), "period_a": (2, 50), "period_b": (2, 50)}
            if tool in ("sma_walk_forward","strategy_walk_forward"):
                fields["test_bars"] = (1, 49)
        for key, (low, high) in fields.items():
            value = args[key]
            if type(value) is not int or not low <= value <= high:
                raise ValueError("Invalid replay arguments")
            params[key] = value
        summary = {
            "cycle_id": row["cycle_id"], "call_id": row["call_id"],
            "sequence": row["sequence"], "model": row["model"],
            "finished_at": row["finished_at"], "tool": tool, "symbol": symbol,
            "timeframe": args["timeframe"], "start": args["start"], "end": args["end"],
            "retrieved_at": result["retrieved_at"], "feed": result["feed"],
            "method_version": result["method_version"], "parameters": params,
            "fold_count": None, "bars_sha256": None,
        }
        if tool in ("sma_walk_forward","strategy_walk_forward"):
            count = result["fold_count"]
            if type(count) is not int or not 2 <= count <= 5 or len(result["folds"]) != count:
                raise ValueError("Invalid replay folds")
            metrics = result["aggregate"]
            strategy = metrics["strategy_compounded_return_ratio"]
            benchmark = metrics["benchmark_compounded_return_ratio"]
            summary.update(fold_count=count, bars_sha256=_digest(result["bars_sha256"]))
        elif tool in ("sma_holdout","strategy_holdout"):
            strategy = result["holdout"]["strategy"]["return_ratio"]
            benchmark = result["holdout"]["buy_and_hold"]["return_ratio"]
            summary.update(fold_count=1,
                           training_bars_sha256=_digest(result["training"]["bars_sha256"]),
                           test_bars_sha256=_digest(result["holdout"]["bars_sha256"]))
        else:
            strategy = result["strategy"]["return_ratio"]
            benchmark = result["buy_and_hold"]["return_ratio"]
            summary["bars_sha256"] = _digest(result["bars_sha256"])
        summary.update(strategy_return_ratio=_ratio(strategy),
                       benchmark_return_ratio=_ratio(benchmark))
        if type(summary["sequence"]) is not int or not 0 <= summary["sequence"] <= 1_000_000:
            raise ValueError("Invalid replay sequence")
        return summary
    except (KeyError, TypeError, AttributeError):
        raise ValueError("Invalid replay evidence") from None


def recent_replay_results(store, symbol, tool, limit):
    """Discover recent journaled evaluations; do not recompute or rank strategies."""
    _symbol(symbol)
    if tool not in (*_REPLAY_TOOLS, "*") or type(limit) is not int or not 1 <= limit <= 5:
        raise ValueError("Invalid replay memory query")
    report = {"source": "agent_journal", "symbol": symbol,
              "evaluations": [], "truncated": False}
    tables = {row[0] for row in store.connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('agent_calls','agent_cycles')")}
    if not tables:
        return report
    if tables != {"agent_calls", "agent_cycles"}:
        raise ValueError("Incomplete agent journal")
    tools = _REPLAY_TOOLS if tool == "*" else (tool,)
    placeholders = ",".join("?" for _ in tools)
    rows = store.connection.execute(
        f"""SELECT a.cycle_id, a.call_id, a.sequence, a.tool, a.arguments_json,
                   a.result_json, c.model, c.finished_at
            FROM agent_calls a JOIN agent_cycles c ON a.cycle_id=c.cycle_id
            WHERE a.status='ok' AND a.tool IN ({placeholders})
                AND c.finished_at IS NOT NULL AND c.status != 'running'
                AND json_extract(a.arguments_json, '$.symbol')=?
            ORDER BY c.finished_at DESC, a.cycle_id DESC, a.sequence DESC LIMIT ?""",
        (*tools, symbol, limit + 1)).fetchall()
    report["truncated"] = len(rows) > limit
    for row in rows[:limit]:
        item = _replay_summary(row, symbol)
        candidate = dict(report, evaluations=[*report["evaluations"], item])
        if _size(candidate) > _MAX_BYTES:
            if not report["evaluations"]:
                raise ValueError("Replay summary exceeds size limit")
            report["truncated"] = True
            break
        report = candidate
    return report


# Only tools with an exact singular equity-symbol argument are discoverable.
# Exclude universe discovery, replay (which has its own richer summary), memory
# reads and all portfolio/execution tools.
_SYMBOL_TOOLS = (
    "latest_quote", "historical_bars", "recent_news",
    "recent_sec_filings", "sec_financial_facts", "technical_indicators",
)


def recent_symbol_research(store, symbol, tool, limit):
    """Find bounded references to historical research, without exposing payloads."""
    _symbol(symbol)
    if tool not in (*_SYMBOL_TOOLS, "*") or type(limit) is not int or not 1 <= limit <= 5:
        raise ValueError("Invalid symbol research query")
    report = {"source": "agent_journal", "symbol": symbol,
              "observations": [], "truncated": False}
    tables = {row[0] for row in store.connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('agent_calls','agent_cycles')")}
    if not tables:
        return report
    if tables != {"agent_calls", "agent_cycles"}:
        raise ValueError("Incomplete agent journal")
    tools = _SYMBOL_TOOLS if tool == "*" else (tool,)
    placeholders = ",".join("?" for _ in tools)
    rows = store.connection.execute(
        f"""SELECT a.cycle_id, a.call_id, a.sequence, a.tool, a.created_at,
                   c.model, c.finished_at, c.status AS cycle_status
            FROM agent_calls a JOIN agent_cycles c ON a.cycle_id=c.cycle_id
            WHERE a.status='ok' AND a.tool IN ({placeholders})
                AND c.finished_at IS NOT NULL AND c.status != 'running'
                AND json_extract(a.arguments_json, '$.symbol')=?
            ORDER BY c.finished_at DESC, a.cycle_id DESC, a.sequence DESC LIMIT ?""",
        (*tools, symbol, limit + 1)).fetchall()
    report["truncated"] = len(rows) > limit
    for row in rows[:limit]:
        item = dict(row)
        if type(item["sequence"]) is not int or not 0 <= item["sequence"] <= 1_000_000:
            raise ValueError("Invalid research sequence")
        candidate = dict(report, observations=[*report["observations"], item])
        if _size(candidate) > _MAX_BYTES:
            if not report["observations"]:
                raise ValueError("Research reference exceeds size limit")
            report["truncated"] = True
            break
        report = candidate
    return report
