"""Durable paper order intents. This module never submits or cancels orders."""
import re
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256

from alfred.alpaca import BrokerError


class ReconciliationError(ValueError):
    """Uncertain or inconsistent order state; execution must remain blocked."""


_TERMINAL = frozenset({"filled", "canceled", "expired", "rejected"})
_OPEN = frozenset({"new", "accepted", "pending_new", "partially_filled",
                   "accepted_for_bidding", "pending_cancel", "pending_replace",
                   "done_for_day", "stopped", "suspended", "calculated"})
_DECIMAL = re.compile(r"[0-9]{1,12}(?:\.[0-9]{1,8})?")


def _number(value, positive=True):
    if not isinstance(value, str) or not _DECIMAL.fullmatch(value):
        raise ReconciliationError("Invalid order number")
    amount = Decimal(value)
    if positive and amount <= 0:
        raise ReconciliationError("Invalid order number")
    return amount


def replacement_client_id(client_order_id):
    return "at-r-" + sha256(client_order_id.encode("ascii")).hexdigest()[:40]


def _now():
    return datetime.now(timezone.utc).isoformat()


class OrderJournal:
    def __init__(self, store):
        self.db = store.connection
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS paper_order_intents (
                client_order_id TEXT PRIMARY KEY, identity_hash TEXT NOT NULL,
                symbol TEXT NOT NULL, side TEXT NOT NULL,
                qty TEXT NOT NULL, limit_price TEXT NOT NULL,
                broker_order_id TEXT UNIQUE, status TEXT NOT NULL,
                filled_qty TEXT NOT NULL, created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL)""")

            self.db.execute("""CREATE TABLE IF NOT EXISTS paper_fill_prices (
                client_order_id TEXT PRIMARY KEY REFERENCES paper_order_intents(client_order_id),
                broker_order_id TEXT NOT NULL, filled_qty TEXT NOT NULL,
                filled_avg_price TEXT NOT NULL)""")

            self.db.execute("""CREATE TABLE IF NOT EXISTS paper_replacement_lineage (
                successor_client_order_id TEXT PRIMARY KEY REFERENCES paper_order_intents(client_order_id),
                original_client_order_id TEXT NOT NULL UNIQUE REFERENCES paper_order_intents(client_order_id))""")

    def _capture_fill_price(self, row, order_id, fill, raw):
        # Called only inside the same transaction as a validated order update.
        # Optional accounting evidence must not prevent quantity reconciliation.
        # Never carry forward a price from an earlier cumulative observation.
        price = raw.get("filled_avg_price")
        try:
            avg = _number(price)
            limit = _number(row["limit_price"])
            valid = (_number(fill, positive=False) > 0 and
                     ((row["side"] == "buy" and avg <= limit) or
                      (row["side"] == "sell" and avg >= limit)))
        except ReconciliationError:
            valid = False
        if not valid:
            self.db.execute("DELETE FROM paper_fill_prices WHERE client_order_id=?",
                            (row["client_order_id"],))
            return
        self.db.execute("""INSERT INTO paper_fill_prices VALUES (?,?,?,?)
            ON CONFLICT(client_order_id) DO UPDATE SET broker_order_id=excluded.broker_order_id,
                filled_qty=excluded.filled_qty, filled_avg_price=excluded.filled_avg_price""",
            (row["client_order_id"], order_id, fill, price))

    def _identity(self):
        row = self.db.execute(
            "SELECT identity_hash FROM portfolio_accounts WHERE mode='test'").fetchone()
        if row is None:
            raise ReconciliationError("Capture a paper account snapshot first")
        return row["identity_hash"]

    def register(self, client_order_id, symbol, side, qty, limit_price, *, replacement_of=None):
        """Reserve a stable ID before a future execution attempt; no broker call."""
        if (not isinstance(client_order_id, str) or
                not re.fullmatch(r"[A-Za-z0-9_-]{1,48}", client_order_id) or
                not isinstance(symbol, str) or not re.fullmatch(r"[A-Z][A-Z0-9.]{0,15}", symbol) or
                side not in ("buy", "sell")):
            raise ReconciliationError("Invalid order intent")
        quantity, price = _number(qty), _number(limit_price)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            identity = self._identity()
            old = self.db.execute("SELECT * FROM paper_order_intents WHERE client_order_id=?",
                                  (client_order_id,)).fetchone()
            if replacement_of is not None:
                if (not isinstance(replacement_of, str)
                        or not re.fullmatch(r"[A-Za-z0-9_-]{1,48}", replacement_of)
                        or client_order_id != replacement_client_id(replacement_of)):
                    raise ReconciliationError("Invalid replacement identity")
                parent = self.db.execute("SELECT * FROM paper_order_intents WHERE client_order_id=?",
                                         (replacement_of,)).fetchone()
                if (parent is None or parent["identity_hash"] != identity
                        or parent["status"] != "canceled" or not parent["broker_order_id"]
                        or parent["symbol"] != symbol or parent["side"] != side
                        or _number(parent["qty"]) - _number(parent["filled_qty"], positive=False) != quantity
                        or quantity != quantity.to_integral_value()):
                    raise ReconciliationError("Invalid replacement remainder")
            if old is not None:
                lineage = self.db.execute("""SELECT original_client_order_id FROM paper_replacement_lineage
                    WHERE successor_client_order_id=?""", (client_order_id,)).fetchone()
                if (lineage[0] if lineage else None) != replacement_of:
                    raise ReconciliationError("Conflicting replacement lineage")
                if (old["identity_hash"], old["symbol"], old["side"],
                        Decimal(old["qty"]), Decimal(old["limit_price"])) != (
                        identity, symbol, side, quantity, price):
                    raise ReconciliationError("Conflicting client order ID")
                return False
            now = _now()
            self.db.execute("""INSERT INTO paper_order_intents VALUES
                (?,?,?,?,?,?,NULL,'unconfirmed','0',?,?)""",
                (client_order_id, identity, symbol, side, qty, limit_price, now, now))
            if replacement_of is not None:
                self.db.execute("INSERT INTO paper_replacement_lineage VALUES (?,?)",
                                (client_order_id, replacement_of))
            return True

    def history(self):
        return [dict(row) for row in self.db.execute(
            "SELECT * FROM paper_order_intents ORDER BY created_at, client_order_id")]

    def pending(self):
        return [row for row in self.history() if row["status"] not in _TERMINAL and row["status"] != "not_submitted"]

    def _validate(self, row, raw):
        if not isinstance(raw, dict):
            raise ReconciliationError("Invalid broker order response")
        for key, expected in (("client_order_id", row["client_order_id"]),
                              ("symbol", row["symbol"]), ("side", row["side"]),
                              ("type", "limit")):
            if raw.get(key) != expected:
                raise ReconciliationError("Broker order does not match intent")
        if (_number(raw.get("qty")) != Decimal(row["qty"]) or
                _number(raw.get("limit_price")) != Decimal(row["limit_price"])):
            raise ReconciliationError("Broker order does not match intent")
        order_id = raw.get("id")
        if (not isinstance(order_id, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,128}", order_id)
                or (row["broker_order_id"] is not None and row["broker_order_id"] != order_id)):
            raise ReconciliationError("Broker order identity mismatch")
        status = raw.get("status")
        if not isinstance(status, str) or status not in _OPEN | _TERMINAL:
            raise ReconciliationError("Unsupported broker order status")
        fill = _number(raw.get("filled_qty"), positive=False)
        qty = Decimal(row["qty"])
        if (fill < Decimal(row["filled_qty"]) or fill > qty or
                (status == "filled" and fill != qty) or
                (status == "partially_filled" and not 0 < fill < qty)):
            raise ReconciliationError("Invalid or regressed broker fill quantity")
        return order_id, status, raw["filled_qty"]

    def mark_not_submitted(self, client_order_id):
        """Only the locked gateway may call this before any broker request."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("""UPDATE paper_order_intents
                SET status='not_submitted', updated_at=?
                WHERE client_order_id=? AND identity_hash=?
                  AND status='unconfirmed' AND broker_order_id IS NULL""",
                (_now(), client_order_id, self._identity()))
            if row.rowcount != 1:
                raise ReconciliationError("Cannot close unattempted intent")

    def acknowledge(self, client_order_id, raw):
        """Persist a matching response to one submission; never retry a write."""
        try:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                row = self.db.execute(
                    "SELECT * FROM paper_order_intents WHERE client_order_id=?",
                    (client_order_id,)).fetchone()
                if (row is None or row["identity_hash"] != self._identity()
                        or row["status"] != "unconfirmed" or row["broker_order_id"] is not None):
                    raise ReconciliationError("Unexpected acknowledgment state")
                order_id, status, fill = self._validate(row, raw)
                self.db.execute("""UPDATE paper_order_intents
                    SET broker_order_id=?, status=?, filled_qty=?, updated_at=?
                    WHERE client_order_id=?""",
                    (order_id,status,fill,_now(),client_order_id))
                self._capture_fill_price(row, order_id, fill, raw)
                return status
        except sqlite3.IntegrityError:
            raise ReconciliationError("Duplicate broker order ID") from None

    def reconcile(self, broker):
        """Refresh nonterminal intents by client ID; any uncertainty fails closed."""
        if broker.config.mode != "test":
            raise ReconciliationError("Paper reconciliation only")
        pending = self.pending()
        if not pending:
            return 0
        identity = self._identity()
        try:
            account = broker.account()
            account_id = account.get("id") if isinstance(account, dict) else None
            if (not isinstance(account_id, str) or not account_id or len(account_id) > 256 or
                    sha256(account_id.encode()).hexdigest() != identity or
                    any(row["identity_hash"] != identity for row in pending)):
                raise ReconciliationError("Paper account identity mismatch")
            # Read all outstanding IDs before committing any updates. A missing
            # order is ambiguous (including HTTP 404); never retry submission.
            updates = []
            for row in pending:
                raw = broker.order_by_client_id(row["client_order_id"])
                updates.append((row, self._validate(row, raw), raw))
        except BrokerError:
            raise ReconciliationError("Broker order lookup unavailable; intent remains unresolved") from None
        try:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                if self._identity() != identity or self.pending() != pending:
                    raise ReconciliationError("Order journal changed during reconciliation")
                for row, (order_id, status, fill), raw in updates:
                    self.db.execute("""UPDATE paper_order_intents
                        SET broker_order_id=?, status=?, filled_qty=?, updated_at=?
                        WHERE client_order_id=?""",
                        (order_id, status, fill, _now(), row["client_order_id"]))
                    self._capture_fill_price(row, order_id, fill, raw)
        except sqlite3.IntegrityError:
            raise ReconciliationError("Duplicate broker order ID") from None
        return len(updates)
