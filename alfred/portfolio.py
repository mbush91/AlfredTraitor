"""Read-only paper portfolio monitoring; snapshots are not atomic broker state."""
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from alfred.alpaca import BrokerError
from alfred.engine import Decision
from alfred.store import AccountMismatch
from alfred.order_journal import OrderJournal, ReconciliationError

class SnapshotError(ValueError):
    """Invalid or incomplete broker snapshot; do not use for decisions."""

def _text(record, key):
    value = record.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise SnapshotError("Invalid brokerage text field")
    return value

def _amount(record, key, optional=False):
    value = record.get(key)
    if value is None and optional:
        return None
    if not isinstance(value, str) or len(value) > 80:
        raise SnapshotError("Invalid brokerage numeric field")
    try:
        parsed = Decimal(value)
    except InvalidOperation:
        raise SnapshotError("Invalid brokerage numeric field") from None
    if not parsed.is_finite():
        raise SnapshotError("Nonfinite brokerage numeric field")
    return value

def _object(value):
    if not isinstance(value, dict):
        raise SnapshotError("Expected brokerage object")
    return value

def _list(value):
    if not isinstance(value, list):
        raise SnapshotError("Expected brokerage list")
    return [_object(row) for row in value]

def _account(raw):
    row = _object(raw)
    identity = sha256(_text(row, "id").encode()).hexdigest()
    blocked = row.get("trading_blocked")
    if not isinstance(blocked, bool):
        raise SnapshotError("Missing trading restriction flag")
    return identity, {
        "status": _text(row, "status"), "trading_blocked": blocked,
        **{key: _amount(row,key) for key in ("cash","equity","buying_power")},
    }

def _position(row):
    return {"symbol": _text(row, "symbol"),
            **{key: _amount(row,key,optional=key in ("avg_entry_price","unrealized_pl"))
               for key in ("qty","market_value","avg_entry_price","unrealized_pl")}}

def _order(row):
    result = {key:_text(row,key) for key in ("id","client_order_id","symbol","side","status")}
    result.update({key:_amount(row,key,optional=key!="filled_qty")
                   for key in ("qty","notional","filled_qty","filled_avg_price","limit_price","stop_price")})
    if result["side"] not in ("buy","sell"):
        raise SnapshotError("Unknown order side")
    if result["qty"] is None and result["notional"] is None:
        raise SnapshotError("Missing order sizing")
    filled = Decimal(result["filled_qty"])
    if filled < 0 or (result["qty"] is not None and
                      (Decimal(result["qty"]) <= 0 or filled > Decimal(result["qty"]))):
        raise SnapshotError("Invalid fill quantity")
    if result["notional"] is not None and Decimal(result["notional"]) <= 0:
        raise SnapshotError("Invalid order notional")
    return result

def _unique(rows, key):
    if len({row[key] for row in rows}) != len(rows):
        raise SnapshotError("Duplicate brokerage records")

def read_portfolio_snapshot(broker):
    """Fetch and validate three paper portfolio reads without persisting data."""
    if broker.config.mode != "test":
        raise ValueError("Paper portfolio reads only")
    identity, account = _account(broker.account())
    positions = [_position(row) for row in _list(broker.positions())]
    raw_orders = _list(broker.open_orders())
    if len(raw_orders) >= 500:
        raise SnapshotError("Open-order response may be truncated")
    orders = [_order(row) for row in raw_orders]
    _unique(positions,"symbol")
    _unique(orders,"id")
    _unique(orders,"client_order_id")
    return identity, account, positions, orders


class PortfolioMonitor:
    def __init__(self, broker, store):
        if broker.config.mode != "test":
            raise ValueError("Portfolio monitor supports paper mode only")
        self.broker = broker
        self.store = store

    def capture(self, cycle_id):
        if not isinstance(cycle_id,str) or not cycle_id.strip():
            raise ValueError("Cycle ID required")
        if self.store.has_portfolio_snapshot("test",cycle_id):
            return False
        started = datetime.now(timezone.utc).isoformat()
        identity, account, positions, orders = read_portfolio_snapshot(self.broker)
        try:
            return self.store.record_portfolio_snapshot(
                "test",cycle_id,identity,started,account,positions,orders)
        except AccountMismatch:
            raise SnapshotError("Paper account changed; use a separate database") from None

def run_monitored_cycle(engine, cycle_id, monitor=None):
    def decide():
        if monitor is None:
            return Decision("", "HOLD", "Paper brokerage monitoring disabled", "disabled_at_last_cycle")
        try:
            monitor.capture(cycle_id)
        except (BrokerError, SnapshotError):
            return Decision("", "HOLD", "Brokerage snapshot unavailable or invalid", "snapshot_failed")
        try:
            count = OrderJournal(monitor.store).reconcile(monitor.broker)
        except ReconciliationError:
            return Decision("", "HOLD", "Order reconciliation unresolved; execution blocked", "reconciliation_unresolved")
        return Decision("", "HOLD", "Portfolio snapshot captured; research and execution are not configured",
                        "reconciliation_reported_success", count)
    return engine.run_cycle(cycle_id,decide)
