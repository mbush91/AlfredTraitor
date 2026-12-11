"""Individual paper execution evidence and persistent local ledger."""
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
        inserted = _persist_page(db, identity, report, limit, seen, matches)
        report["ledger_inserted_count"] = inserted
        report["ledger_duplicate_count"] = len(matches) - inserted
        while len(json.dumps(report, ensure_ascii=True, separators=(",", ":")).encode()) > 6000:
            report["fills"].pop()
            report["omitted_owned_count"] += 1
            report["possibly_truncated"] = True
        return report
    except Exception:
        raise ValueError("Paper fill activities unavailable or invalid") from None


def _json(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False, sort_keys=True,
                      separators=(",", ":"))


def _digest(value):
    return sha256(_json(value).encode("utf-8")).hexdigest()


def _execution_key(key):
    stamp, remainder = key
    return stamp.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + str(remainder).zfill(3) + "Z"


def _persist_page(db, identity, report, limit, seen, matches):
    """Store all validated matches before any model-facing truncation."""
    page = dict(after=report["after"], until=report["until"], limit=limit,
                provider_activity_count=report["provider_activity_count"],
                unmatched_activity_count=report["unmatched_activity_count"],
                page_saturated=report["provider_activity_count"] == limit)
    page_id = _digest([page, sorted(sha256(aid.encode()).hexdigest() for aid in seen),
                       sorted(_digest(item) for _, item in matches)])
    inserted = 0
    with db:
        db.execute("BEGIN IMMEDIATE")
        if _bound_identity(db) != identity:
            raise ValueError("Paper account binding changed")
        db.execute("""CREATE TABLE IF NOT EXISTS paper_execution_ledger (
            activity_sha256 TEXT PRIMARY KEY, identity_hash TEXT NOT NULL,
            client_order_id TEXT NOT NULL REFERENCES paper_order_intents(client_order_id),
            symbol TEXT NOT NULL, execution_key TEXT NOT NULL,
            evidence_json TEXT NOT NULL, evidence_sha256 TEXT NOT NULL,
            first_seen_at TEXT NOT NULL)""")
        db.execute("""CREATE INDEX IF NOT EXISTS paper_execution_symbol_time
            ON paper_execution_ledger(symbol,execution_key,activity_sha256)""")
        db.execute("""CREATE TABLE IF NOT EXISTS paper_execution_coverage (
            page_sha256 TEXT PRIMARY KEY, identity_hash TEXT NOT NULL,
            evidence_json TEXT NOT NULL, first_seen_at TEXT NOT NULL)""")
        for key, item in matches:
            aid = item["activity_sha256"]
            encoded = _json(item)
            digest = _digest(item)
            stamp = _execution_key(key)
            intent = db.execute("""SELECT identity_hash,symbol,side FROM paper_order_intents
                WHERE client_order_id=?""", (item["client_order_id"],)).fetchone()
            if intent is None or tuple(intent) != (identity, item["symbol"], item["side"]):
                raise ValueError("Owned order binding changed")
            existing = db.execute("""SELECT identity_hash,client_order_id,symbol,execution_key,
                evidence_json,evidence_sha256 FROM paper_execution_ledger
                WHERE activity_sha256=?""", (aid,)).fetchone()
            values = (identity, item["client_order_id"], item["symbol"], stamp, encoded, digest)
            if existing is not None:
                if tuple(existing) != values:
                    raise ValueError("Conflicting execution evidence")
                continue
            db.execute("INSERT INTO paper_execution_ledger VALUES (?,?,?,?,?,?,?,?)",
                       (aid, *values, report["retrieved_at"]))
            inserted += 1
        existing_page = db.execute("""SELECT identity_hash,evidence_json
            FROM paper_execution_coverage WHERE page_sha256=?""", (page_id,)).fetchone()
        if existing_page is None:
            db.execute("INSERT INTO paper_execution_coverage VALUES (?,?,?,?)",
                       (page_id, identity, _json(page), report["retrieved_at"]))
        elif tuple(existing_page) != (identity, _json(page)):
            raise ValueError("Conflicting coverage evidence")
    return inserted


def read_fill_ledger(store, symbol, limit):
    """Read recent stored fills and recent account-wide page observations."""
    if (not isinstance(symbol, str) or not re.fullmatch(r"[A-Z][A-Z0-9.]{0,15}", symbol)
            or type(limit) is not int or not 1 <= limit <= 10):
        raise ValueError("Invalid fill ledger query")
    report = dict(source="paper_execution_ledger", mode="test", currency="USD",
                  symbol=symbol, broker_refreshed=False, account_history_complete=False,
                  fills=[], coverage_observations=[], truncated=False, coverage_truncated=False)
    try:
        db = store.connection
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' "
                  "AND name IN ('paper_execution_ledger','paper_execution_coverage')")}
        if not tables:
            return report
        if len(tables) != 2:
            raise ValueError("Incomplete execution ledger")
        identity = _bound_identity(db)
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                      "AND name='paper_order_intents'").fetchone() is None:
            if db.execute("SELECT 1 FROM paper_execution_ledger LIMIT 1").fetchone():
                raise ValueError("Missing owned order journal")
            rows = []
        else:
            rows = db.execute("""SELECT l.*,o.identity_hash AS owner_identity,o.symbol AS owner_symbol,
                o.side AS owner_side FROM paper_execution_ledger l LEFT JOIN paper_order_intents o
                ON o.client_order_id=l.client_order_id WHERE l.symbol=?
                ORDER BY l.execution_key DESC,l.activity_sha256 DESC LIMIT ?""",
                (symbol, limit + 1)).fetchall()
        report["truncated"] = len(rows) > limit
        for row in rows[:limit]:
            item = json.loads(row["evidence_json"])
            if (row["identity_hash"] != identity or row["owner_identity"] != identity
                    or row["owner_symbol"] != symbol or item["symbol"] != symbol
                    or item["side"] != row["owner_side"]
                    or item["client_order_id"] != row["client_order_id"]
                    or item["activity_sha256"] != row["activity_sha256"]
                    or _digest(item) != row["evidence_sha256"]
                    or _execution_key(_stamp_key(item["transaction_time"],
                       _time(row["first_seen_at"]))) != row["execution_key"]):
                raise ValueError("Invalid execution ledger evidence")
            report["fills"].append(item)
        pages = db.execute("""SELECT * FROM paper_execution_coverage
            ORDER BY first_seen_at DESC,page_sha256 DESC LIMIT 6""").fetchall()
        report["coverage_truncated"] = len(pages) > 5
        for row in pages[:5]:
            if row["identity_hash"] != identity:
                raise ValueError("Invalid coverage account binding")
            page = json.loads(row["evidence_json"])
            report["coverage_observations"].append(dict(page, first_seen_at=row["first_seen_at"],
                                                        page_sha256=row["page_sha256"]))
        while len(_json(report).encode("utf-8")) > 6000:
            if report["coverage_observations"]:
                report["coverage_observations"].pop()
                report["coverage_truncated"] = True
            elif report["fills"]:
                report["fills"].pop()
                report["truncated"] = True
            else:
                raise ValueError("Ledger response exceeds budget")
        return report
    except Exception:
        raise ValueError("Paper execution ledger unavailable or invalid") from None
