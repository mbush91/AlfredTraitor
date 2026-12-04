"""Read-only retrieval of journaled market research, never fresh risk evidence."""
import json


# Explicit allowlist prevents exposing broker mutations, portfolio data, or
# recursively embedding historical memory reports.
_RESEARCH_TOOLS = (
    "discover_assets", "latest_quote", "historical_bars", "recent_news",
    "recent_sec_filings", "sec_financial_facts", "technical_indicators",
)
_MAX_BYTES = 6000


def _size(value):
    return len(json.dumps(value, ensure_ascii=True, allow_nan=False,
                          separators=(",", ":")).encode("utf-8"))


def _reject_constant(value):
    raise ValueError("Nonfinite journal JSON")


def cycle_research_evidence(store, cycle_id, tool, limit):
    """Return successful allowlisted calls from one terminal cycle in call order."""
    if (not isinstance(cycle_id, str) or not 0 < len(cycle_id) <= 256
            or tool not in (*_RESEARCH_TOOLS, "*")
            or type(limit) is not int or not 1 <= limit <= 5):
        raise ValueError("Invalid research memory request")
    tools = _RESEARCH_TOOLS if tool == "*" else (tool,)
    placeholders = ",".join("?" for _ in tools)
    rows = store.connection.execute(
        f"""SELECT a.call_id, a.sequence, a.tool, a.arguments_json, a.result_json,
                   a.created_at, c.model, c.status AS cycle_status, c.finished_at
            FROM agent_calls a JOIN agent_cycles c ON a.cycle_id=c.cycle_id
            WHERE a.cycle_id=? AND a.status='ok' AND a.tool IN ({placeholders})
                AND c.finished_at IS NOT NULL AND c.status != 'running'
            ORDER BY a.sequence LIMIT ?""",
        (cycle_id, *tools, limit + 1)).fetchall()
    report = {"source": "agent_journal", "cycle_id": cycle_id,
              "observations": [], "truncated": len(rows) > limit}
    for row in rows[:limit]:
        item = dict(row)
        item["arguments"] = json.loads(item.pop("arguments_json"),
                                       parse_constant=_reject_constant)
        item["result"] = json.loads(item.pop("result_json"),
                                    parse_constant=_reject_constant)
        if not isinstance(item["arguments"], dict):
            raise ValueError("Invalid journal arguments")
        item["result_omitted"] = False
        report["observations"].append(item)
        if _size(report) > _MAX_BYTES:
            # Never slice JSON or invent a partial market observation.
            report["truncated"] = True
            item["result"] = None
            item["result_omitted"] = True
            if _size(report) > _MAX_BYTES:
                report["observations"].pop()
                break
    return report
