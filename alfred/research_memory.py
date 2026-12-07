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
