"""Bounded hypothetical single-equity replay; never an execution strategy."""
from decimal import Decimal, localcontext
import hashlib
import json

from alfred.market_tools import MarketError, _limit, _time
from alfred.technical import _completed_bars, _DURATIONS, _mean


_INITIAL = Decimal(10000)


def _simulate(rows, closes, period, rate, benchmark=False):
    cash, units, costs = _INITIAL, Decimal(0), Decimal(0)
    peak, drawdown = _INITIAL, Decimal(0)
    fills = 0

    def sell(price):
        nonlocal cash, units, costs, fills
        gross = units * price
        fee = gross * rate
        cash, units = gross - fee, Decimal(0)
        costs += fee
        fills += 1

    for i in range(period, len(rows)):
        # The signal consumes only completed bars preceding this bar.
        want_long = benchmark or closes[i-1] > _mean(closes[i-period:i])
        price = Decimal(rows[i]["open"])
        if want_long and not units:
            gross = cash / (1 + rate)
            units = gross / price
            costs += gross * rate
            cash = Decimal(0)
            fills += 1
        elif not want_long and units:
            sell(price)
        if i == len(rows) - 1 and units:
            # Predetermined end-of-window liquidation, not a signal.
            sell(closes[i])
        equity = cash + units * closes[i]
        peak = max(peak, equity)
        drawdown = max(drawdown, (peak - equity) / peak)
    return {"ending_equity": str(cash),
            "return_ratio": str(cash / _INITIAL - 1),
            "max_close_drawdown_ratio": str(drawdown),
            "transaction_cost": str(costs), "fill_count": fills}


def sma_replay(market, symbol, timeframe, start, end, period, cost_bps):
    """Compare one explicit research hypothesis with two passive baselines."""
    _limit(period, 50, 2)
    _limit(cost_bps, 1000, 0)
    try:
        data, rows, closes, _, excluded = _completed_bars(market, symbol, timeframe, start, end)
        if len(rows) <= period or _time(data["retrieved_at"]) > market.now():
            raise MarketError("Insufficient or future-dated replay data")
        # A previous bar must actually be completed before the next open.
        stamps = [_time(row["timestamp"]) for row in rows]
        if any(a + _DURATIONS[timeframe] > b for a, b in zip(stamps, stamps[1:])):
            raise MarketError("Overlapping replay bars")
        with localcontext() as ctx:
            ctx.prec = 34
            rate = Decimal(cost_bps) / 10000
            strategy = _simulate(rows, closes, period, rate)
            benchmark = _simulate(rows, closes, period, rate, benchmark=True)
            encoded = json.dumps(rows, sort_keys=True, ensure_ascii=True,
                                 separators=(",", ":"), allow_nan=False).encode()
            return {"source": "alpaca", "feed": data["feed"], "symbol": symbol,
                    "currency": "USD", "adjustment": "raw", "timeframe": timeframe,
                    "start": start, "end": end, "retrieved_at": data["retrieved_at"],
                    "bar_count": len(rows), "excluded_partial_bars": excluded,
                    "first_bar_at": rows[0]["timestamp"], "last_bar_at": rows[-1]["timestamp"],
                    "first_simulated_open_at": rows[period]["timestamp"],
                    "bars_sha256": hashlib.sha256(encoded).hexdigest(),
                    "method_version": 1, "hypothesis": "previous_close_above_sma",
                    "warmup_bars": period, "cost_bps_per_side": cost_bps,
                    "initial_equity": str(_INITIAL),
                    "strategy": strategy, "buy_and_hold": benchmark,
                    "cash": {"ending_equity": str(_INITIAL), "return_ratio": "0",
                             "max_close_drawdown_ratio": "0", "transaction_cost": "0",
                             "fill_count": 0},
                    "excess_return_ratio": str(Decimal(strategy["return_ratio"]) -
                                               Decimal(benchmark["return_ratio"]))}
    except Exception:
        raise MarketError("Replay evidence unavailable or invalid") from None
