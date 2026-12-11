"""Read-only, bounded observed equity analysis of durable paper snapshots."""
from datetime import datetime, timezone
from decimal import Decimal, localcontext
import json
import re


class PerformanceError(ValueError):
    """Historical portfolio evidence is unavailable or invalid."""


def _timestamp(value):
    # Store writes canonical UTC timestamps; require that convention to make
    # the SQL lexical ordering equivalent to chronological ordering.
    if not isinstance(value, str) or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{6})?\+00:00", value):
        raise PerformanceError("Invalid snapshot timestamp")
    return datetime.fromisoformat(value)


def _equity(raw):
    account = json.loads(raw)
    if not isinstance(account, dict):
        raise PerformanceError("Invalid account snapshot")
    value = account.get("equity")
    if not isinstance(value, str) or not 0 < len(value) <= 80:
        raise PerformanceError("Invalid snapshot equity")
    number = Decimal(value)
    if (not number.is_finite() or abs(number) > Decimal("1e18")
            or (number and abs(number) < Decimal("1e-12"))):
        raise PerformanceError("Invalid snapshot equity")
    return number


def _point(row, equity):
    return {"cycle_id": row["cycle_id"], "captured_at": row["captured_at"],
            "equity": str(equity)}


def portfolio_performance(store, limit, now=None, *, include_series=False):
    if type(limit) is not int or not 2 <= limit <= 100:
        raise PerformanceError("Snapshot limit must be 2–100")
    now = datetime.now(timezone.utc) if now is None else now
    try:
        if now.tzinfo is None or now.utcoffset() is None:
            raise PerformanceError("Timezone required")
        # Single query, one consistent SQLite read. No live account information.
        rows = store.connection.execute(
            """SELECT cycle_id, started_at, captured_at, account_json
               FROM portfolio_snapshots WHERE mode='test'
               ORDER BY captured_at DESC, cycle_id DESC LIMIT ?""",
            (limit + 1,)).fetchall()
        truncated = len(rows) > limit
        rows = list(reversed(rows[:limit]))
        values = []
        previous = None
        for row in rows:
            start, stamp = _timestamp(row["started_at"]), _timestamp(row["captured_at"])
            if (not start <= stamp <= now or (previous is not None and stamp <= previous)
                    or not isinstance(row["cycle_id"], str) or not 0 < len(row["cycle_id"]) <= 256):
                raise PerformanceError("Invalid or ambiguous snapshot order")
            previous = stamp
            values.append(_equity(row["account_json"]))
        result = {"source": "paper_portfolio_journal", "mode": "test",
                  "currency": "USD", "method_version": 1,
                  "sample_count": len(rows), "truncated": truncated,
                  "cash_flow_adjusted": False, "first": None, "last": None,
                  "equity_change_usd": None, "equity_change_ratio": None,
                  "max_observed_drawdown_ratio": None}
        if include_series:
            result["series"] = [{"captured_at": row["captured_at"], "equity": str(equity)}
                                for row, equity in zip(rows, values)]
        if not rows:
            return result
        result["first"] = _point(rows[0], values[0])
        result["last"] = _point(rows[-1], values[-1])
        if len(rows) < 2:
            return result
        with localcontext() as ctx:
            ctx.prec = 34
            change = values[-1] - values[0]
            result["equity_change_usd"] = str(change)
            if values[0] > 0:
                result["equity_change_ratio"] = str(change / values[0])
            if all(value > 0 for value in values):
                peak, drawdown = values[0], Decimal(0)
                for equity in values:
                    peak = max(peak, equity)
                    drawdown = max(drawdown, (peak - equity) / peak)
                result["max_observed_drawdown_ratio"] = str(drawdown)
        return result
    except Exception:
        raise PerformanceError("Historical paper portfolio evidence unavailable or invalid") from None
