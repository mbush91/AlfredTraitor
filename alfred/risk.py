"""Pure risk checks for a future paper execution gateway; never submits orders."""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
import os
import re


def _number(value, *, zero=False):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,8})?", value):
        raise ValueError("Invalid decimal")
    number = Decimal(value)
    if not zero and number == 0:
        raise ValueError("Expected positive number")
    return number


def _age(value, now, limit):
    return (isinstance(value, datetime) and value.utcoffset() is not None
            and 0 <= (now - value).total_seconds() <= limit)


@dataclass(frozen=True)
class RiskSettings:
    enabled: bool = False
    max_order: Decimal = Decimal(0)
    max_position_pct: Decimal = Decimal(0)
    max_gross_pct: Decimal = Decimal(0)
    max_daily_loss_pct: Decimal = Decimal(0)
    max_quote_age: int = 0
    max_snapshot_age: int = 0
    max_price_deviation_pct: Decimal = Decimal(0)
    kill_switch_path: Path | None = None

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        flag = env.get("PAPER_EXECUTION_ENABLED", "false")
        if flag not in ("true", "false"):
            raise ValueError("Invalid PAPER_EXECUTION_ENABLED")
        if flag == "false":
            return cls()
        def required(key):
            if not env.get(key):
                raise ValueError(f"Missing {key}")
            return env[key]
        def pct(key):
            value = _number(required(key))
            if value > 100:
                raise ValueError(f"Invalid {key}")
            return value
        def seconds(key):
            raw = required(key)
            if not re.fullmatch(r"[0-9]{1,3}", raw) or not 1 <= int(raw) <= 300:
                raise ValueError(f"Invalid {key}")
            return int(raw)
        path = Path(required("RISK_KILL_SWITCH_PATH"))
        if not path.is_absolute():
            raise ValueError("Kill switch path must be absolute")
        return cls(True, _number(required("RISK_MAX_ORDER_NOTIONAL")),
                   pct("RISK_MAX_POSITION_PCT"), pct("RISK_MAX_GROSS_PCT"),
                   pct("RISK_MAX_DAILY_LOSS_PCT"),
                   seconds("RISK_MAX_QUOTE_AGE_SECONDS"),
                   seconds("RISK_MAX_SNAPSHOT_AGE_SECONDS"),
                   pct("RISK_MAX_PRICE_DEVIATION_PCT"), path)


@dataclass(frozen=True)
class OrderProposal:
    symbol: str
    side: str
    qty: str
    limit_price: str


@dataclass(frozen=True)
class RiskContext:
    # The future gateway must construct this from verified broker/data reads,
    # never from model output. Timestamps represent source/read freshness.
    mode: str
    snapshot_at: datetime
    clock_at: datetime
    quote_at: datetime
    market_open: bool
    reconciled: bool
    account: dict
    positions: list
    open_orders: list
    pending_intents: list
    quote_symbol: str
    bid: str
    ask: str
    tradable: bool


@dataclass(frozen=True)
class RiskResult:
    allowed: bool
    code: str


def _symbol(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Z][A-Z0-9.]{0,15}", value)


class RiskPolicy:
    def __init__(self, settings):
        self.settings = settings

    def evaluate(self, proposal, context, now):
        try:
            code = self._evaluate(proposal, context, now)
        except (ValueError, TypeError, AttributeError, KeyError, ArithmeticError, OSError):
            code = "invalid_evidence"
        return RiskResult(code == "allowed", code)

    def _evaluate(self, p, c, now):
        s = self.settings
        if s.enabled is not True:
            return "disabled"
        if c.mode != "test":
            return "mode"
        if s.kill_switch_path is None:
            return "kill_switch"
        try:
            # lstat also detects a dangling symlink; missing parent is unsafe.
            s.kill_switch_path.parent.stat()
            s.kill_switch_path.lstat()
            return "kill_switch"
        except FileNotFoundError:
            if not s.kill_switch_path.parent.is_dir():
                return "kill_switch"
        except OSError:
            return "kill_switch"
        if c.reconciled is not True:
            return "reconciliation"
        if not isinstance(now, datetime) or now.utcoffset() is None:
            return "invalid_evidence"
        if not all((_age(c.snapshot_at, now, s.max_snapshot_age),
                    _age(c.clock_at, now, s.max_snapshot_age),
                    _age(c.quote_at, now, s.max_quote_age))):
            return "stale_evidence"
        if c.market_open is not True:
            return "market_closed"
        if not isinstance(c.open_orders, list) or not isinstance(c.pending_intents, list):
            return "invalid_evidence"
        if c.open_orders or c.pending_intents:
            return "outstanding_orders"
        if (not _symbol(p.symbol) or p.side not in ("buy", "sell")
                or c.quote_symbol != p.symbol or c.tradable is not True):
            return "invalid_proposal"
        qty, limit = _number(p.qty), _number(p.limit_price)
        if qty != qty.to_integral_value():
            return "invalid_proposal"
        bid, ask = _number(c.bid), _number(c.ask)
        if bid > ask:
            return "invalid_quote"
        reference = ask if p.side == "buy" else bid
        if abs(limit-reference)*100 > reference*s.max_price_deviation_pct:
            return "price_band"
        if c.account.get("status") != "ACTIVE" or c.account.get("trading_blocked") is not False:
            return "account"
        equity = _number(c.account["equity"])
        prior_equity = _number(c.account["last_equity"])
        cash = _number(c.account["cash"], zero=True)
        buying_power = _number(c.account["buying_power"], zero=True)
        if (prior_equity-equity)*100 >= prior_equity*s.max_daily_loss_pct:
            return "daily_loss"
        if qty*limit > s.max_order:
            return "order_cap"
        if not isinstance(c.positions, list):
            return "invalid_evidence"
        holdings = {}
        gross = Decimal(0)
        for pos in c.positions:
            symbol = pos["symbol"]
            if not _symbol(symbol) or symbol in holdings:
                return "invalid_evidence"
            held, value = _number(pos["qty"]), _number(pos["market_value"])
            if symbol == p.symbol:
                value = max(value, held*ask)
            holdings[symbol] = (held, value)
            gross += value
        held, value = holdings.get(p.symbol, (Decimal(0), Decimal(0)))
        if p.side == "sell":
            return "allowed" if qty <= held else "holdings"
        if qty*limit > min(cash, buying_power):
            return "funds"
        added_exposure = qty*max(ask, limit)
        if (value+added_exposure)*100 > equity*s.max_position_pct:
            return "position_cap"
        if (gross+added_exposure)*100 > equity*s.max_gross_pct:
            return "gross_cap"
        return "allowed"
