"""Operator-only portfolio analytics; historical paper observations, not trade authority."""
import json
import re
from datetime import datetime
from decimal import Decimal, localcontext
from html import escape

from alfred.performance import _equity, _timestamp

MAX_POSITIONS = 1000
DISPLAY_POSITIONS = 20


def _number(raw):
    if not isinstance(raw, str) or not 0 < len(raw) <= 80:
        raise ValueError("Invalid snapshot amount")
    value = Decimal(raw)
    if (not value.is_finite() or abs(value) > Decimal("1e18")
            or (value and abs(value) < Decimal("1e-12"))):
        raise ValueError("Invalid snapshot amount")
    return value


def allocation(db, now):
    """Aggregate the entire bounded latest snapshot before limiting the display."""
    empty = dict(status="not_observed", items=[], truncated=False,
                 broker_refreshed=False, position_count=None, captured_at=None,
                 gross_market_value_usd=None, net_market_value_usd=None,
                 gross_equity_ratio=None, net_equity_ratio=None, cash_equity_ratio=None,
                 equity_usd=None, cash_usd=None)
    try:
        rows = db.execute("""SELECT started_at,captured_at,
            CASE WHEN length(account_json)<=65536 THEN account_json END AS account_json,
            CASE WHEN length(positions_json)<=1048576 THEN positions_json END AS positions_json
            FROM portfolio_snapshots WHERE mode='test'
            ORDER BY captured_at DESC,cycle_id DESC LIMIT 2""").fetchall()
        if not rows:
            return empty
        row = rows[0]
        start, stamp = _timestamp(row["started_at"]), _timestamp(row["captured_at"])
        if not start <= stamp <= now or (len(rows)>1 and _timestamp(rows[1]["captured_at"]) == stamp):
            raise ValueError("Invalid latest snapshot")
        equity = _equity(row["account_json"])
        account = json.loads(row["account_json"])
        cash = _number(account["cash"])
        positions = json.loads(row["positions_json"])
        if not isinstance(positions, list) or len(positions)>MAX_POSITIONS:
            raise ValueError("Unsupported position count")
        seen = set()
        entries = []
        with localcontext() as ctx:
            ctx.prec = 80
            gross, net = Decimal(0), Decimal(0)

            def ratio(value):
                return str(value/equity) if equity>0 else None

            for position in positions:
                if not isinstance(position, dict):
                    raise ValueError("Invalid position")
                symbol = position["symbol"]
                if (not isinstance(symbol, str) or not re.fullmatch(r"[A-Z][A-Z0-9.]{0,15}",symbol)
                        or symbol in seen):
                    raise ValueError("Invalid or duplicate symbol")
                seen.add(symbol)
                qty, value = _number(position["qty"]), _number(position["market_value"])
                if (qty==0 and value!=0) or (qty>0 and value<0) or (qty<0 and value>0):
                    raise ValueError("Inconsistent signed exposure")
                gross += abs(value)
                net += value
                entries.append(dict(symbol=symbol,qty=str(qty),market_value_usd=str(value),
                    equity_ratio=ratio(value)))
            entries.sort(key=lambda p:(-abs(Decimal(p["market_value_usd"])),p["symbol"]))
            return dict(empty,status="ok",captured_at=row["captured_at"],
                equity_usd=str(equity),cash_usd=str(cash),position_count=len(entries),
                gross_market_value_usd=str(gross),net_market_value_usd=str(net),
                gross_equity_ratio=ratio(gross),net_equity_ratio=ratio(net),cash_equity_ratio=ratio(cash),
                items=entries[:DISPLAY_POSITIONS],truncated=len(entries)>DISPLAY_POSITIONS)
    except (ValueError, TypeError, KeyError, ArithmeticError, IndexError):
        return dict(empty,status="unavailable")


def equity_chart(section):
    if section["status"] != "ok":
        return "<p>Equity history "+escape(section["status"])+".</p>"
    points = section["items"]
    if len(points)<2:
        return "<p>Equity history requires two or more observations.</p>"
    stamps = [datetime.fromisoformat(item["captured_at"]) for item in points]
    values = [Decimal(item["equity"]) for item in points]
    low, high = min(values), max(values)
    duration = (stamps[-1]-stamps[0]).total_seconds()
    coords = []
    with localcontext() as ctx:
        ctx.prec = 48
        for stamp, value in zip(stamps, values):
            x = 22 + 676*(stamp-stamps[0]).total_seconds()/duration
            y = 90 if high==low else 150-120*float((value-low)/(high-low))
            coords.append(f"{x:.2f},{y:.2f}")
    label = escape("Observed equity history, minimum USD "+str(low)+", maximum USD "+str(high),quote=True)
    return ('<h3>Equity history</h3><svg role="img" aria-label="'+label+
        '" viewBox="0 0 720 180" width="100%" xmlns="http://www.w3.org/2000/svg">'
        '<title>'+label+'</title><path d="M22 30H698 M22 90H698 M22 150H698" '
        'stroke="#314553" fill="none"/><polyline fill="none" stroke="#76adce" stroke-width="3" '
        'stroke-linejoin="round" points="'+' '.join(coords)+'"/></svg>'
        '<p>USD '+escape(str(low))+' – '+escape(str(high))+' · '+
        escape(points[0]["captured_at"])+' to '+escape(points[-1]["captured_at"])+
        (' · Earlier snapshots omitted.' if section["truncated"] else '')+
        ' · Elapsed-time spacing; lines connect observations, not intraperiod prices.</p>')
