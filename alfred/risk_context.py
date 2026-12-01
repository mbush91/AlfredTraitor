"""Trusted, read-only paper risk evidence. Not an execution authorization."""
from datetime import datetime, timezone
from uuid import uuid4

from alfred.alpaca import BrokerError
from alfred.market_tools import _symbol, _time, MarketError
from alfred.order_journal import OrderJournal, ReconciliationError
from alfred.portfolio import _account, _amount, _list, _object, _order, _position, _unique, SnapshotError
from alfred.risk import RiskContext
from alfred.store import AccountMismatch


class EvidenceError(ValueError):
    """Evidence was unavailable, malformed or inconsistent."""


def _now():
    return datetime.now(timezone.utc)


class RiskContextBuilder:
    def __init__(self, store, broker, market, now=_now):
        if broker.config.mode != "test" or market.config != broker.config:
            raise ValueError("Matching paper brokerage and market credentials required")
        self.store, self.broker, self.market, self.now = store, broker, market, now
        self.journal = OrderJournal(store)

    def build(self, symbol):
        try:
            return self._build(_symbol(symbol))
        except (BrokerError, MarketError, SnapshotError, AccountMismatch,
                ReconciliationError, ValueError, TypeError, AttributeError,
                KeyError, ArithmeticError) as exc:
            raise EvidenceError("Paper risk evidence unavailable or invalid") from None

    def _build(self, symbol):
        if self.broker.config.mode != "test" or self.market.config != self.broker.config:
            raise EvidenceError("Paper configuration changed")
        started = self.now()
        if not isinstance(started, datetime) or started.utcoffset() is None:
            raise EvidenceError("Invalid collection clock")
        # Preserve pending intents observed before the snapshot. A fill during
        # collection can invalidate the holdings/cash read, even if reconciliation
        # subsequently succeeds. A later collection must obtain new evidence.
        pending_before = self.journal.pending()
        raw_account = self.broker.account()
        identity, account = _account(raw_account)
        account["last_equity"] = _amount(raw_account, "last_equity")
        positions = [_position(row) for row in _list(self.broker.positions())]
        raw_orders = _list(self.broker.open_orders())
        if len(raw_orders) >= 500:
            raise EvidenceError("Incomplete open orders")
        orders = [_order(row) for row in raw_orders]
        _unique(positions, "symbol")
        _unique(orders, "id")
        _unique(orders, "client_order_id")

        clock = _object(self.broker.clock())
        clock_at = _time(clock.get("timestamp"))
        if type(clock.get("is_open")) is not bool:
            raise EvidenceError("Invalid market clock")
        assets = _list(self.broker.assets())
        matches = [asset for asset in assets if asset.get("symbol") == symbol]
        if len(matches) != 1:
            raise EvidenceError("Missing or ambiguous asset")
        asset = matches[0]
        tradable = (asset.get("class") == "us_equity" and
                    asset.get("status") == "active" and asset.get("tradable") is True)
        quote = _object(self.market.quote(symbol))
        if quote.get("source") != "alpaca" or quote.get("symbol") != symbol:
            raise EvidenceError("Quote identity mismatch")
        quote_at = _time(quote.get("timestamp"))
        bid, ask = _amount(quote, "bid"), _amount(quote, "ask")

        # Persist the allowlisted read and bind account identity before any
        # journal reconciliation. No raw account IDs are stored in this snapshot.
        self.store.record_portfolio_snapshot("test", "risk:"+uuid4().hex,
            identity, started.isoformat(), account, positions, orders)
        self.journal.reconcile(self.broker)
        pending_after = self.journal.pending()
        return RiskContext("test", started, clock_at, quote_at, clock["is_open"],
                           True, account, positions, orders,
                           pending_before + pending_after, symbol, bid, ask, tradable)
