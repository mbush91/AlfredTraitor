"""Individual paper execution evidence and persistent local ledger."""
from collections import deque
from datetime import datetime, timedelta, timezone
from decimal import Decimal, localcontext
from hashlib import sha256
import json
import re

from alfred.market_tools import _time
from alfred.order_journal import _number, _TERMINAL, replacement_client_id
from alfred.order_history import _read_orders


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


def paper_fifo_pnl(store, symbol, limit):
    """Calculate gross FIFO for the complete local owned cohort, not account basis."""
    return _fifo(store, symbol, limit)


def hypothesis_fifo_pnl(store, name, version, symbol, limit):
    """Calculate only same-version matches in the global local FIFO queue."""
    if (not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", name)
            or type(version) is not int or not 1 <= version <= 1_000_000):
        raise ValueError("Invalid hypothesis version")
    return _fifo(store, symbol, limit, target=(name, version))


def _direct_order_hypothesis(db, order):
    """Validate a prospective tag against the reserved source call and proposal."""
    cid = order["client_order_id"]
    row = db.execute("""SELECT l.*, h.name AS known_name, a.arguments_json,
            a.tool AS source_tool, a.created_at AS call_created_at, c.model AS call_model
        FROM hypothesis_order_links l
        LEFT JOIN strategy_hypotheses h ON h.name=l.name AND h.version=l.version
        LEFT JOIN agent_calls a ON a.cycle_id=l.cycle_id AND a.call_id=l.call_id
        LEFT JOIN agent_cycles c ON c.cycle_id=l.cycle_id
        WHERE l.client_order_id=?""", (cid,)).fetchone()
    if row is None:
        return None
    proposal = json.loads(row["proposal_json"])
    expected_id = "at-" + sha256(json.dumps(
        [row["cycle_id"], row["call_id"]], separators=(",", ":")).encode()).hexdigest()[:40]
    if (row["known_name"] != row["name"] or cid != expected_id
            or row["source_tool"] != "submit_hypothesis_paper_order"
            or row["created_at"] != row["call_created_at"] or row["model"] != row["call_model"]
            or set(proposal) != {"symbol", "side", "qty", "limit_price"}
            or json.loads(row["arguments_json"]) != dict(name=row["name"],
                version=row["version"], **proposal)
            or proposal["symbol"] != order["symbol"] or proposal["side"] != order["side"]
            or _number(proposal["qty"]) != _number(order["qty"])
            or _number(proposal["limit_price"]) != _number(order["limit_price"])):
        raise ValueError("Invalid prospective order provenance")
    return row["name"], row["version"]


def _order_hypothesis(db, order, owned):
    """Walk explicit, validated replacement edges to the prospective root."""
    has_lineage = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                             "AND name='paper_replacement_lineage'").fetchone()
    seen = set()
    while True:
        cid = order["client_order_id"]
        if cid in seen or len(seen) >= len(owned):
            raise ValueError("Invalid replacement chain")
        seen.add(cid)
        tag = _direct_order_hypothesis(db, order)
        edge = (db.execute("""SELECT original_client_order_id FROM paper_replacement_lineage
            WHERE successor_client_order_id=?""", (cid,)).fetchone() if has_lineage else None)
        if edge is None:
            return tag
        original_id = edge["original_client_order_id"]
        parent = owned.get(original_id)
        if (tag is not None or parent is None
                or cid != replacement_client_id(original_id)
                or parent["status"] != "canceled"
                or parent["symbol"] != order["symbol"] or parent["side"] != order["side"]
                or _number(parent["qty"]) - _number(parent["filled_qty"], positive=False)
                   != _number(order["qty"])
                or _number(order["qty"]) != _number(order["qty"]).to_integral_value()):
            raise ValueError("Invalid replacement lineage")
        order = parent


def _fifo(store, symbol, limit, target=None):
    if (not isinstance(symbol, str) or not re.fullmatch(r"[A-Z][A-Z0-9.]{0,15}", symbol)
            or type(limit) is not int or not 1 <= limit <= 100):
        raise ValueError("Invalid FIFO accounting query")
    report = dict(source="paper_execution_ledger", mode="test", currency="USD",
                  method_version=1, symbol=symbol, broker_refreshed=False,
                  account_cost_basis_verified=False, fees_included=False,
                  account_history_complete=False, opening_inventory_assumed_zero=True,
                  status="history_limit_exceeded", order_count=None, fill_count=None,
                  matched_qty=None, remaining_qty=None, matched_cost_basis_usd=None,
                  remaining_cost_basis_usd=None, gross_sale_proceeds_usd=None,
                  owned_fifo_gross_pnl_usd=None)
    pnl_key = "owned_fifo_gross_pnl_usd"
    if target is not None:
        report.pop(pnl_key)
        pnl_key = "hypothesis_fifo_gross_pnl_usd"
        report.update(name=target[0], version=target[1], strategy_attribution_verified=False,
                      hypothesis_fifo_gross_pnl_usd=None)
    db = store.connection
    # Keep the order and execution reads in the same SQLite read snapshot.
    db.execute("SAVEPOINT fifo_read")
    try:
        if target is not None:
            if db.execute("SELECT 1 FROM strategy_hypotheses WHERE name=? AND version=?",
                          target).fetchone() is None:
                raise ValueError("Unknown hypothesis version")
        orders = _read_orders(store, limit, symbol)
        if orders["truncated"]:
            return report
        owned = {row["client_order_id"]: row for row in orders["orders"]}
        report["order_count"] = len(owned)
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' "
                  "AND name IN ('paper_execution_ledger','paper_execution_coverage')")}
        if tables and len(tables) != 2:
            raise ValueError("Incomplete execution ledger")
        rows = (db.execute("""SELECT * FROM paper_execution_ledger WHERE symbol=?
            ORDER BY execution_key,activity_sha256 LIMIT ?""", (symbol, limit + 1)).fetchall()
                if tables else [])
        if len(rows) > limit:
            return report
        report["fill_count"] = len(rows)
        if any(row["status"] not in _TERMINAL | {"not_submitted"} for row in owned.values()):
            report["status"] = "unresolved_orders"
            return report
        identity = _bound_identity(db) if rows else None
        cumulative = {cid: Decimal(0) for cid in owned}
        fills = []
        previous = None
        ambiguous = False
        with localcontext() as ctx:
            ctx.prec = 48
            for row in rows:
                item = json.loads(row["evidence_json"])
                cid = row["client_order_id"]
                order = owned.get(cid)
                if (order is None or row["identity_hash"] != identity
                        or item["client_order_id"] != cid or item["symbol"] != symbol
                        or item["side"] != order["side"]
                        or item["activity_sha256"] != row["activity_sha256"]
                        or not re.fullmatch(r"[0-9a-f]{64}", row["activity_sha256"])
                        or _digest(item) != row["evidence_sha256"]
                        or _execution_key(_stamp_key(item["transaction_time"],
                            _time(row["first_seen_at"]))) != row["execution_key"]):
                    raise ValueError("Invalid execution evidence")
                qty, price = _number(item["qty"]), _number(item["price"])
                cum = _number(item["cum_qty"])
                leaves = _number(item["leaves_qty"], positive=False)
                order_limit = _number(order["limit_price"])
                if (cum < qty or cum + leaves != _number(order["qty"])
                        or item["type"] != ("fill" if leaves == 0 else "partial_fill")
                        or (order["side"] == "buy" and price > order_limit)
                        or (order["side"] == "sell" and price < order_limit)):
                    raise ValueError("Invalid fill amounts")
                if previous == row["execution_key"]:
                    ambiguous = True
                previous = row["execution_key"]
                fills.append((cid, order["side"], qty, price, cum))
            if ambiguous:
                report["status"] = "ambiguous_execution_order"
                return report
            for cid, side, qty, price, cum in fills:
                cumulative[cid] += qty
                if cumulative[cid] != cum:
                    report["status"] = "incomplete_order_fills"
                    return report
            if any(cumulative[cid] != _number(order["filled_qty"], positive=False)
                   for cid, order in owned.items()):
                report["status"] = "incomplete_order_fills"
                return report
            if not fills:
                report["status"] = "no_hypothesis_fills" if target is not None else "no_fills"
                return report
            tags = ({cid: _order_hypothesis(db, owned[cid], owned) for cid in cumulative
                     if cumulative[cid] > 0} if target is not None else {})
            if target is not None and target not in tags.values():
                report["status"] = "no_hypothesis_fills"
                return report
            lots = deque()
            matched = basis = proceeds = Decimal(0)
            mixed = False
            for cid, side, qty, price, _ in fills:
                tag = tags.get(cid)
                if side == "buy":
                    lots.append((qty, price, tag))
                    continue
                remaining = qty
                while remaining:
                    if not lots:
                        report["status"] = "unmatched_sale"
                        return report
                    lot_qty, lot_price, lot_tag = lots.popleft()
                    take = min(lot_qty, remaining)
                    if target is not None and (tag == target) != (lot_tag == target):
                        mixed = True
                    if target is None or tag == lot_tag == target:
                        basis += take * lot_price
                        matched += take
                        proceeds += take * price
                    remaining -= take
                    if lot_qty > take:
                        lots.appendleft((lot_qty - take, lot_price, lot_tag))
            if mixed:
                report["status"] = "mixed_hypothesis_inventory"
                return report
            remaining_lots = [(qty, price) for qty, price, tag in lots
                              if target is None or tag == target]
            report.update(status="hypothesis_fifo_calculated" if target is not None
                          else "owned_fifo_calculated", matched_qty=str(matched),
                          remaining_qty=str(sum((qty for qty, _ in remaining_lots), Decimal(0))),
                          matched_cost_basis_usd=str(basis),
                          remaining_cost_basis_usd=str(sum(
                              (qty * price for qty, price in remaining_lots), Decimal(0))),
                          gross_sale_proceeds_usd=str(proceeds))
            report[pnl_key] = str(proceeds - basis)
            return report
    except Exception:
        raise ValueError("Paper FIFO evidence unavailable or invalid") from None
    finally:
        db.execute("RELEASE fifo_read")
