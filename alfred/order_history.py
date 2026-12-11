"""Bounded, read-only view of previously persisted paper order observations."""
from datetime import datetime
from decimal import Decimal, localcontext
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
    return _read_orders(store, limit)


def _read_orders(store, limit, symbol=None, client_order_id=None, unresolved_only=False):
    """Shared validation; symbol-filtered rows are internal, not model payloads."""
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
        if client_order_id is not None:
            where, params = " WHERE o.client_order_id=? ", (client_order_id, limit + 1)
        else:
            where = " WHERE o.symbol=? " if symbol is not None else ""
            params = (symbol, limit + 1) if symbol is not None else (limit + 1,)
        if unresolved_only:
            where += (" AND " if where else " WHERE ") + (
                "o.status NOT IN ('filled','canceled','expired','rejected','not_submitted') ")
        rows = db.execute(
            """SELECT o.client_order_id, o.identity_hash, o.symbol, o.side, o.qty,
                      o.limit_price, o.broker_order_id, o.status, o.filled_qty,
                      o.updated_at, a.identity_hash AS bound_hash""" + extra +
            """ FROM paper_order_intents o LEFT JOIN portfolio_accounts a ON a.mode='test' """ +
            join + where + " ORDER BY o.updated_at DESC, o.client_order_id DESC LIMIT ?",
            params).fetchall()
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
            if symbol is None and len(json.dumps(result, ensure_ascii=True,
                    separators=(",", ":")).encode()) > 6000:
                result["orders"].pop()
                result["truncated"] = True
                break
        return result
    except Exception:
        raise OrderHistoryError("Historical paper order evidence unavailable or invalid") from None


def paper_execution_pnl(store, symbol, limit):
    """Gross cash difference of a balanced local cohort, not broker cost basis."""
    if (not isinstance(symbol, str) or not re.fullmatch(r"[A-Z][A-Z0-9.]{0,15}", symbol)
            or type(limit) is not int or not 1 <= limit <= 100):
        raise OrderHistoryError("Invalid paper execution accounting query")
    history = _read_orders(store, limit, symbol)
    rows = history["orders"]
    result = dict(source="paper_order_journal", mode="test", symbol=symbol,
                  method_version=1, currency="USD", broker_refreshed=False,
                  account_cost_basis_verified=False, fees_included=False,
                  truncated=history["truncated"], order_count=None,
                  bought_qty=None, sold_qty=None, buy_notional_usd=None,
                  sell_notional_usd=None, missing_price_count=None,
                  unresolved_order_count=None, closed_cohort_gross_pnl_usd=None,
                  status="history_limit_exceeded")
    if history["truncated"]:
        # Do not calculate even a partial aggregate from a selected tail.
        return result
    result["order_count"] = len(rows)
    quantities = {"buy": Decimal(0), "sell": Decimal(0)}
    notionals = {"buy": Decimal(0), "sell": Decimal(0)}
    missing = {"buy": 0, "sell": 0}
    unresolved = 0
    with localcontext() as ctx:
        # Each bounded input has at most 20 digits; sum up to 100 products.
        ctx.prec = 48
        for row in rows:
            side = row["side"]
            if row["status"] not in _TERMINAL | {"not_submitted"}:
                unresolved += 1
            filled = _number(row["filled_qty"], positive=False)
            quantities[side] += filled
            if filled:
                if row["filled_avg_price"] is None:
                    missing[side] += 1
                else:
                    notionals[side] += filled * _number(row["filled_avg_price"])
        result.update(bought_qty=str(quantities["buy"]), sold_qty=str(quantities["sell"]),
                      buy_notional_usd=None if missing["buy"] else str(notionals["buy"]),
                      sell_notional_usd=None if missing["sell"] else str(notionals["sell"]),
                      missing_price_count=sum(missing.values()),
                      unresolved_order_count=unresolved)
        if unresolved:
            result["status"] = "unresolved_orders"
        elif sum(missing.values()):
            result["status"] = "missing_fill_prices"
        elif not any(quantities.values()):
            result["status"] = "no_fills"
        elif quantities["buy"] != quantities["sell"]:
            result["status"] = "unbalanced_owned_fills"
        else:
            result["status"] = "balanced_owned_fills"
            result["closed_cohort_gross_pnl_usd"] = str(notionals["sell"] - notionals["buy"])
    return result
