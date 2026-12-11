"""Read-only individual paper executions; not a complete account ledger."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import re

from alfred.market_tools import _time
from alfred.order_journal import _number


def _identifier(value, pattern):
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError("Invalid activity identifier")
    return value


def _bound_identity(db):
    row = db.execute("SELECT identity_hash FROM portfolio_accounts WHERE mode='test'").fetchone()
    if row is None:
        raise ValueError("Capture a paper account snapshot first")
    return row["identity_hash"]


def _stamp_key(value, now):
    stamp = _time(value)
    if stamp > now:
        raise ValueError("Future execution timestamp")
    # datetime preserves microseconds; retain the remaining provider precision
    # for sorting, and return the original timestamp without rounding.
    fraction = re.search(r"\.([0-9]{1,9})", value)
    nanos = int((fraction.group(1) + "000000000")[:9]) if fraction else 0
    if stamp == now and nanos % 1000:
        raise ValueError("Future execution timestamp")
    return stamp, nanos % 1000


def paper_fill_activities(store, broker, after, until, limit, now=None):
    """Return one creation-time-filtered page of broker execution evidence."""
    now = datetime.now(timezone.utc) if now is None else now
    try:
        if (broker.config.mode != "test" or type(limit) is not int or not 1 <= limit <= 20
                or now.tzinfo is None or now.utcoffset() is None):
            raise ValueError("Invalid paper activity request")
        for value in (after, until):
            if not isinstance(value, str) or not re.fullmatch(
                    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)", value):
                raise ValueError("UTC activity interval required")
        start, end = _time(after), _time(until)
        if not timedelta(0) < end - start <= timedelta(days=31) or end > now:
            raise ValueError("Invalid activity interval")
        db = store.connection
        identity = _bound_identity(db)
        account = broker.account()
        account_id = account.get("id") if isinstance(account, dict) else None
        if (not isinstance(account_id, str) or not 0 < len(account_id) <= 256
                or sha256(account_id.encode()).hexdigest() != identity):
            raise ValueError("Paper account mismatch")
        raw = broker.fill_activities(after, until, limit)
        if not isinstance(raw, list) or len(raw) > limit or _bound_identity(db) != identity:
            raise ValueError("Invalid activity page")
        owned_table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                 "AND name='paper_order_intents'").fetchone()
        seen = set()
        matches = []
        unmatched = 0
        for row in raw:
            if not isinstance(row, dict) or row.get("activity_type") != "FILL":
                raise ValueError("Invalid fill activity")
            aid = _identifier(row.get("id"), r"[A-Za-z0-9:_-]{1,256}")
            oid = _identifier(row.get("order_id"), r"[A-Za-z0-9-]{1,128}")
            if aid in seen:
                raise ValueError("Duplicate activity")
            seen.add(aid)
            intent = (db.execute("SELECT * FROM paper_order_intents WHERE broker_order_id=?",
                                 (oid,)).fetchone() if owned_table else None)
            if intent is None:
                unmatched += 1
                continue
            if (intent["identity_hash"] != identity or row.get("symbol") != intent["symbol"]
                    or row.get("side") != intent["side"] or intent["side"] not in ("buy", "sell")
                    or row.get("type") not in ("fill", "partial_fill")):
                raise ValueError("Fill does not match owned order")
            _identifier(intent["client_order_id"], r"[A-Za-z0-9_-]{1,48}")
            _identifier(intent["symbol"], r"[A-Z][A-Z0-9.]{0,15}")
            qty, price = _number(row.get("qty")), _number(row.get("price"))
            cumulative = _number(row.get("cum_qty"))
            leaves = _number(row.get("leaves_qty"), positive=False)
            order_qty, order_limit = _number(intent["qty"]), _number(intent["limit_price"])
            if (qty > cumulative or cumulative + leaves != order_qty
                    or (row["type"] == "fill" and leaves != 0)
                    or (row["type"] == "partial_fill" and leaves == 0)
                    or (intent["side"] == "buy" and price > order_limit)
                    or (intent["side"] == "sell" and price < order_limit)):
                raise ValueError("Invalid owned fill amount")
            key = _stamp_key(row.get("transaction_time"), now)
            item = dict(activity_sha256=sha256(aid.encode()).hexdigest(),
                        client_order_id=intent["client_order_id"], symbol=intent["symbol"],
                        side=intent["side"], type=row["type"], qty=row["qty"], price=row["price"],
                        cum_qty=row["cum_qty"], leaves_qty=row["leaves_qty"],
                        transaction_time=row["transaction_time"])
            matches.append((key, item))
        matches.sort(key=lambda pair: pair[0])
        report = dict(source="alpaca_fill_activities", mode="test", currency="USD",
                      after=after, until=until, retrieved_at=now.isoformat(),
                      provider_activity_count=len(raw), unmatched_activity_count=unmatched,
                      omitted_owned_count=0, possibly_truncated=len(raw) == limit,
                      account_history_complete=False, fills=[item for _, item in matches])
        while len(json.dumps(report, ensure_ascii=True, separators=(",", ":")).encode()) > 6000:
            report["fills"].pop()
            report["omitted_owned_count"] += 1
            report["possibly_truncated"] = True
        return report
    except Exception:
        raise ValueError("Paper fill activities unavailable or invalid") from None
