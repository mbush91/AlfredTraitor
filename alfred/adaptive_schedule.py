"""Operator-bounded cadence using local observations, never trading authority."""
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import json
import math
import re

from alfred.ai_budget import budget_status
from alfred.order_history import _read_orders


@dataclass(frozen=True)
class AdaptiveCadence:
    enabled: bool = False
    min_interval_seconds: int = 60
    max_interval_seconds: int = 86400

    def __post_init__(self):
        if (type(self.enabled) is not bool
                or type(self.min_interval_seconds) is not int
                or type(self.max_interval_seconds) is not int
                or not 1 <= self.min_interval_seconds <= self.max_interval_seconds <= 86400):
            raise ValueError("Invalid adaptive cadence bounds")


_REASONS = frozenset({"reserved", "flat", "exposure", "unresolved_orders",
                      "order_evidence_unavailable", "snapshot_unavailable",
                      "budget_exhausted", "budget_unavailable", "budget_low",
                      "flat_budget_available", "order_state_changed", "market_closed",
                      "market_open", "market_clock_unavailable"})


class AdaptiveSchedule:
    """Persist a due time before any work; missed intervals never replay."""
    def __init__(self, store, cadence, base_interval):
        if (not isinstance(cadence, AdaptiveCadence) or not cadence.enabled
                or type(base_interval) is not int
                or not cadence.min_interval_seconds <= base_interval <= cadence.max_interval_seconds):
            raise ValueError("Invalid adaptive scheduling configuration")
        self.store, self.db = store, store.connection
        self.cadence, self.base_interval = cadence, base_interval
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS adaptive_schedule (
                cycle_id TEXT PRIMARY KEY, started_at INTEGER NOT NULL UNIQUE,
                next_due INTEGER NOT NULL, reason TEXT NOT NULL)""")

    @staticmethod
    def _clock(now):
        if type(now) is not int or not 0 < now <= 253402214400:
            raise ValueError("Invalid scheduler clock")

    def reserve(self, now):
        self._clock(now)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            latest = self.db.execute("""SELECT * FROM adaptive_schedule
                ORDER BY started_at DESC LIMIT 1""").fetchone()
            if latest is not None:
                start, due = latest["started_at"], latest["next_due"]
                self._clock(start)
                self._clock(due)
                if (latest["cycle_id"] != f"adaptive:{start}" or due <= start
                        or latest["reason"] not in _REASONS):
                    raise ValueError("Invalid persisted adaptive schedule")
                if now < due:
                    return None, due
            cycle = f"adaptive:{now}"
            due = now + self.cadence.min_interval_seconds
            self.db.execute("INSERT INTO adaptive_schedule VALUES (?,?,?,'reserved')",
                            (cycle, now, due))
            return cycle, due

    def finish(self, cycle, now, delay, reason):
        self._clock(now)
        if (type(delay) is not int
                or not self.cadence.min_interval_seconds <= delay <= self.cadence.max_interval_seconds
                or reason not in _REASONS - {"reserved"}):
            raise ValueError("Invalid adaptive delay")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            latest = self.db.execute("""SELECT * FROM adaptive_schedule
                ORDER BY started_at DESC LIMIT 1""").fetchone()
            if (latest is None or latest["cycle_id"] != cycle
                    or latest["reason"] != "reserved"):
                raise ValueError("Adaptive cycle not reserved")
            # A backward wall clock cannot shorten the reserved minimum wait.
            due = max(now, latest["started_at"]) + delay
            self.db.execute("UPDATE adaptive_schedule SET next_due=?,reason=? WHERE cycle_id=?",
                            (due, reason, cycle))
            return due

    def choose(self, now, daily_limit=None, cycle_limit=None):
        self._clock(now)
        low, high = self.cadence.min_interval_seconds, self.cadence.max_interval_seconds
        self.db.execute("SAVEPOINT adaptive_signals")
        try:
            try:
                orders = _read_orders(self.store, 1, unresolved_only=True)
                if orders["orders"] or orders["truncated"]:
                    return low, "unresolved_orders"
            except Exception:
                return low, "order_evidence_unavailable"
            try:
                snapshot = self.db.execute("""SELECT started_at,captured_at,positions_json,orders_json
                    FROM portfolio_snapshots WHERE mode='test'
                    ORDER BY captured_at DESC,cycle_id DESC LIMIT 1""").fetchone()
                if snapshot is None:
                    return self.base_interval, "snapshot_unavailable"
                captured = datetime.fromisoformat(snapshot["captured_at"])
                started = datetime.fromisoformat(snapshot["started_at"])
                if (captured.utcoffset() is None or started.utcoffset() is None
                        or started > captured):
                    raise ValueError("Invalid snapshot timestamp")
                age = now - int(captured.timestamp())
                # Existing exposure warrants prompt review even if stale. Only
                # recent, apparently flat snapshots permit slowing the cadence.
                positions, open_orders = (json.loads(snapshot[k])
                    for k in ("positions_json", "orders_json"))
                if not isinstance(positions, list) or not isinstance(open_orders, list):
                    raise ValueError("Invalid portfolio snapshot")
                exposed = bool(open_orders)
                for position in positions:
                    qty = position["qty"]
                    if (not isinstance(qty, str) or len(qty) > 80
                            or not isinstance(position["symbol"], str)
                            or not re.fullmatch(r"[A-Z][A-Z0-9.]{0,15}", position["symbol"])):
                        raise ValueError("Invalid position")
                    value = Decimal(qty)
                    if not value.is_finite():
                        raise ValueError("Invalid position quantity")
                    exposed = exposed or value != 0
                if age < 0:
                    return self.base_interval, "snapshot_unavailable"
                if exposed:
                    return low, "exposure"
                if age > self.base_interval:
                    return self.base_interval, "snapshot_unavailable"
                # A fill or other order update during or after the snapshot
                # can invalidate an apparently flat account observation.
                exists = self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                         "AND name='paper_order_intents'").fetchone()
                if exists:
                    stamp = self.db.execute("SELECT MAX(updated_at) FROM paper_order_intents").fetchone()[0]
                    if stamp is not None:
                        changed = datetime.fromisoformat(stamp)
                        if changed.utcoffset() is None:
                            raise ValueError("Invalid order timestamp")
                        if changed >= started:
                            return low, "order_state_changed"
            except Exception:
                return self.base_interval, "snapshot_unavailable"
            if daily_limit is not None:
                try:
                    budget = budget_status(self.db, observed=True,
                        now=datetime.fromtimestamp(now, timezone.utc), daily_limit=daily_limit)
                    if budget["clock_rollback_detected"]:
                        return self.base_interval, "budget_unavailable"
                    if budget["cap_reached"]:
                        return high, "budget_exhausted"
                    if cycle_limit is not None:
                        if not isinstance(cycle_limit, Decimal) or not cycle_limit.is_finite() or cycle_limit <= 0:
                            raise ValueError("Invalid cycle limit")
                        if Decimal(budget["remaining_usd"]) < cycle_limit:
                            return high, "budget_low"
                        return self.base_interval, "flat_budget_available"
                except Exception:
                    return self.base_interval, "budget_unavailable"
            return high, "flat"
        finally:
            self.db.execute("RELEASE adaptive_signals")

    def choose_with_session(self, now, broker, daily_limit=None, cycle_limit=None):
        """Only flat local evidence permits clock-driven changes to cadence."""
        delay, reason = self.choose(now, daily_limit, cycle_limit)
        if reason not in {"flat", "flat_budget_available", "budget_low", "budget_exhausted"}:
            return delay, reason
        try:
            # Import lazily: market_tools depends on portfolio and deployment config.
            from alfred.market_tools import _time
            if broker.config.mode != "test":
                raise ValueError("Paper market clock required")
            raw = broker.clock()
            if not isinstance(raw, dict) or type(raw.get("is_open")) is not bool:
                raise ValueError("Invalid market clock")
            stamp, opening, closing = (_time(raw[key]).timestamp()
                                      for key in ("timestamp", "next_open", "next_close"))
            if (abs(stamp - now) > 60 or opening <= stamp or closing <= stamp
                    or (raw["is_open"] and (closing >= opening or closing <= now))
                    or (not raw["is_open"] and (opening >= closing or opening <= now))):
                raise ValueError("Inconsistent or stale market clock")
            if raw["is_open"]:
                if reason in {"budget_low", "budget_exhausted"}:
                    return delay, reason
                return self.base_interval, "market_open"
            # A closure must not schedule beyond the next reported opening
            # unless the operator's minimum interval requires it.
            until_open = math.ceil(opening - now)
            return max(self.cadence.min_interval_seconds,
                       min(self.cadence.max_interval_seconds, until_open)), "market_closed"
        except Exception:
            return self.base_interval, "market_clock_unavailable"
