"""Bounded, read-only view of previously persisted paper order observations."""
from datetime import datetime
from decimal import localcontext
import json
import re

from alfred.order_journal import _OPEN, _TERMINAL, _number


class OrderHistoryError(ValueError):
    """Historical order evidence is unavailable or invalid."""


def _timestamp(value):
    if not isinstance(value, str) or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{6})?\+00:00", value):
        raise OrderHistoryError("Invalid order observation timestamp")
    datetime.fromisoformat(value)
    return value


def paper_order_history(store, limit):
    if type(limit) is not int or not 1 <= limit <= 10:
        raise OrderHistoryError("Order history limit must be 1–10")
    result = {"source": "paper_order_journal", "mode": "test",
              "broker_refreshed": False, "truncated": False, "orders": []}
    try:
        db = store.connection
        tables = {row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
            "('paper_order_intents','paper_cancel_attempts','paper_fill_prices')")}
        if "paper_order_intents" not in tables:
            if tables:
                raise OrderHistoryError("Missing owned-order journal")
            return result
        if "paper_cancel_attempts" in tables:
            extra = (", c.status AS cancel_status, c.broker_order_id AS cancel_broker_id, "
                     "c.updated_at AS cancel_updated_at")
            join = " LEFT JOIN paper_cancel_attempts c ON c.client_order_id=o.client_order_id "
        else:
            extra = ", NULL AS cancel_status, NULL AS cancel_broker_id, NULL AS cancel_updated_at"
            join = ""
        if "paper_fill_prices" in tables:
            extra += (", p.broker_order_id AS price_broker_id, p.filled_qty AS price_qty, "
                      "p.filled_avg_price AS fill_price")
            join += " LEFT JOIN paper_fill_prices p ON p.client_order_id=o.client_order_id "
        else:
            extra += ", NULL AS price_broker_id, NULL AS price_qty, NULL AS fill_price"
        rows = db.execute(
            """SELECT o.client_order_id, o.identity_hash, o.symbol, o.side, o.qty,
                      o.limit_price, o.broker_order_id, o.status, o.filled_qty,
                      o.updated_at, a.identity_hash AS bound_hash""" + extra +
            """ FROM paper_order_intents o LEFT JOIN portfolio_accounts a ON a.mode='test' """ +
            join + " ORDER BY o.updated_at DESC, o.client_order_id DESC LIMIT ?",
            (limit + 1,)).fetchall()
        result["truncated"] = len(rows) > limit
        for row in rows[:limit]:
            if (not isinstance(row["bound_hash"], str) or not row["bound_hash"]
                    or row["identity_hash"] != row["bound_hash"]
                    or not isinstance(row["client_order_id"], str)
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,48}", row["client_order_id"])
                    or not isinstance(row["symbol"], str)
                    or not re.fullmatch(r"[A-Z][A-Z0-9.]{0,15}", row["symbol"])
                    or row["side"] not in ("buy", "sell")):
                raise OrderHistoryError("Invalid owned order identity")
            qty = _number(row["qty"])
            _number(row["limit_price"])
            filled = _number(row["filled_qty"], positive=False)
            status = row["status"]
            if (status not in _OPEN | _TERMINAL | {"unconfirmed", "not_submitted"}
                    or filled > qty or (status == "filled" and filled != qty)
                    or (status == "partially_filled" and not 0 < filled < qty)):
                raise OrderHistoryError("Invalid owned order state")
            broker_id = row["broker_order_id"]
            if status in ("unconfirmed", "not_submitted"):
                if broker_id is not None or filled != 0:
                    raise OrderHistoryError("Unexpected unconfirmed order data")
            elif (not isinstance(broker_id, str)
                  or not re.fullmatch(r"[A-Za-z0-9-]{1,128}", broker_id)):
                raise OrderHistoryError("Missing broker order identity")
            cancel = row["cancel_status"]
            if cancel is not None:
                if (cancel not in ("started", "acknowledged", "uncertain", "not_attempted")
                        or row["cancel_broker_id"] != broker_id or broker_id is None):
                    raise OrderHistoryError("Invalid cancellation observation")
                _timestamp(row["cancel_updated_at"])
            fill_price = row["fill_price"]
            notional = None
            if any(row[key] is not None for key in ("fill_price", "price_broker_id", "price_qty")):
                avg = _number(fill_price)
                limit_price = _number(row["limit_price"])
                if (broker_id is None or row["price_broker_id"] != broker_id
                        or filled <= 0 or _number(row["price_qty"]) != filled
                        or (row["side"] == "buy" and avg > limit_price)
                        or (row["side"] == "sell" and avg < limit_price)):
                    raise OrderHistoryError("Invalid cumulative fill price evidence")
                with localcontext() as ctx:
                    ctx.prec = 48
                    notional = str(filled * avg)
            item = {"client_order_id": row["client_order_id"], "symbol": row["symbol"],
                    "side": row["side"], "qty": row["qty"], "limit_price": row["limit_price"],
                    "filled_qty": row["filled_qty"], "status": status,
                    "filled_avg_price": fill_price, "filled_notional_usd": notional,
                    "updated_at": _timestamp(row["updated_at"]),
                    "cancel_attempt_status": cancel, "cancel_updated_at": row["cancel_updated_at"]}
            result["orders"].append(item)
            if len(json.dumps(result, ensure_ascii=True, separators=(",", ":")).encode()) > 6000:
                result["orders"].pop()
                result["truncated"] = True
                break
        return result
    except Exception:
        raise OrderHistoryError("Historical paper order evidence unavailable or invalid") from None
