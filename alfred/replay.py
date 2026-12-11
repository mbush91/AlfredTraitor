"""Bounded hypothetical single-equity replay; never an execution strategy."""
from decimal import Decimal, localcontext
import hashlib
import json

from alfred.market_tools import MarketError, _limit, _time
from alfred.technical import _completed_bars, _DURATIONS, _mean


_INITIAL = Decimal(10000)
STRATEGY_FAMILIES = ("momentum", "mean_reversion", "breakout")


def _family(family):
    if family not in STRATEGY_FAMILIES:
        raise MarketError("Unsupported research strategy family")
    return family


def _signal(closes, i, period, family):
    previous = closes[i-1]
    if family == "sma":
        return previous > _mean(closes[i-period:i])
    history = closes[i-period-1:i-1]
    if family == "momentum":
        return previous > history[0]
    if family == "mean_reversion":
        return previous < _mean(history)
    if family == "breakout":
        return previous > max(history)
    raise MarketError("Unsupported research strategy family")


def _warmup(period, family):
    return period if family == "sma" else period+1


def _family_metadata(family):
    return {} if family == "sma" else {"family": family, "strategy_validated": False}


def _simulate(rows, closes, period, rate, benchmark=False, warmup=None, family="sma"):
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

    for i in range(_warmup(period,family) if warmup is None else warmup, len(rows)):
        # The signal consumes only completed bars preceding this bar.
        want_long = benchmark or _signal(closes,i,period,family)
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


def sma_replay(market, symbol, timeframe, start, end, period, cost_bps, *, _family_name="sma"):
    """Compare one explicit research hypothesis with two passive baselines."""
    _limit(period, 50, 2)
    _limit(cost_bps, 1000, 0)
    warmup = _warmup(period,_family_name)
    try:
        data, rows, closes, _, excluded = _completed_bars(market, symbol, timeframe, start, end)
        if len(rows) <= warmup or _time(data["retrieved_at"]) > market.now():
            raise MarketError("Insufficient or future-dated replay data")
        # A previous bar must actually be completed before the next open.
        stamps = [_time(row["timestamp"]) for row in rows]
        if any(a + _DURATIONS[timeframe] > b for a, b in zip(stamps, stamps[1:])):
            raise MarketError("Overlapping replay bars")
        with localcontext() as ctx:
            ctx.prec = 34
            rate = Decimal(cost_bps) / 10000
            strategy = _simulate(rows, closes, period, rate, family=_family_name)
            benchmark = _simulate(rows, closes, period, rate, benchmark=True, family=_family_name)
            encoded = json.dumps(rows, sort_keys=True, ensure_ascii=True,
                                 separators=(",", ":"), allow_nan=False).encode()
            return {**_family_metadata(_family_name), "source": "alpaca", "feed": data["feed"], "symbol": symbol,
                    "currency": "USD", "adjustment": "raw", "timeframe": timeframe,
                    "start": start, "end": end, "retrieved_at": data["retrieved_at"],
                    "bar_count": len(rows), "excluded_partial_bars": excluded,
                    "first_bar_at": rows[0]["timestamp"], "last_bar_at": rows[-1]["timestamp"],
                    "first_simulated_open_at": rows[warmup]["timestamp"],
                    "bars_sha256": hashlib.sha256(encoded).hexdigest(),
                    "method_version": 1, "hypothesis": "previous_close_above_sma" if _family_name=="sma" else _family_name,
                    "warmup_bars": warmup, "cost_bps_per_side": cost_bps,
                    "initial_equity": str(_INITIAL),
                    "strategy": strategy, "buy_and_hold": benchmark,
                    "cash": {"ending_equity": str(_INITIAL), "return_ratio": "0",
                             "max_close_drawdown_ratio": "0", "transaction_cost": "0",
                             "fill_count": 0},
                    "excess_return_ratio": str(Decimal(strategy["return_ratio"]) -
                                               Decimal(benchmark["return_ratio"]))}
    except Exception:
        raise MarketError("Replay evidence unavailable or invalid") from None


def sma_holdout(market, symbol, timeframe, start, end, training_bars,
                period_a, period_b, cost_bps, *, _family_name="sma"):
    """Select on earlier bars only, then evaluate a disjoint later segment."""
    _limit(training_bars, 99, 1)
    _limit(period_a, 50, 2)
    _limit(period_b, 50, 2)
    _limit(cost_bps, 1000, 0)
    if period_a == period_b:
        raise MarketError("Distinct candidate periods required")
    warmup = _warmup(max(period_a, period_b),_family_name)
    try:
        data, rows, closes, _, excluded = _completed_bars(
            market, symbol, timeframe, start, end)
        if (_time(data["retrieved_at"]) > market.now()
                or training_bars <= warmup or len(rows) - training_bars <= warmup):
            raise MarketError("Insufficient or future-dated holdout data")
        stamps = [_time(row["timestamp"]) for row in rows]
        if any(a + _DURATIONS[timeframe] > b for a, b in zip(stamps, stamps[1:])):
            raise MarketError("Overlapping replay bars")

        def segment_metadata(segment):
            encoded = json.dumps(segment, sort_keys=True, ensure_ascii=True,
                                 separators=(",", ":"), allow_nan=False).encode()
            return {"bar_count": len(segment), "first_bar_at": segment[0]["timestamp"],
                    "last_bar_at": segment[-1]["timestamp"],
                    "first_simulated_open_at": segment[warmup]["timestamp"],
                    "bars_sha256": hashlib.sha256(encoded).hexdigest()}

        with localcontext() as ctx:
            ctx.prec = 34
            rate = Decimal(cost_bps) / 10000
            train, train_closes = rows[:training_bars], closes[:training_bars]
            candidates = [
                {"period": period, "strategy": _simulate(
                    train, train_closes, period, rate, warmup=warmup, family=_family_name)}
                for period in sorted((period_a, period_b))
            ]
            # Stable tie-break: candidates are sorted by ascending period.
            selected = max(candidates, key=lambda item: Decimal(
                item["strategy"]["return_ratio"]))["period"]
            training = dict(segment_metadata(train), candidates=candidates)
            held, held_closes = rows[training_bars:], closes[training_bars:]
            strategy = _simulate(held, held_closes, selected, rate, warmup=warmup, family=_family_name)
            benchmark = _simulate(held, held_closes, selected, rate,
                                  benchmark=True, warmup=warmup, family=_family_name)
            holdout = dict(segment_metadata(held), strategy=strategy,
                           buy_and_hold=benchmark,
                           cash_return_ratio="0",
                           excess_return_ratio=str(Decimal(strategy["return_ratio"]) -
                                                   Decimal(benchmark["return_ratio"])))
            return {**_family_metadata(_family_name), "source": "alpaca", "feed": data["feed"], "symbol": symbol,
                    "currency": "USD", "adjustment": "raw", "timeframe": timeframe,
                    "start": start, "end": end, "retrieved_at": data["retrieved_at"],
                    "excluded_partial_bars": excluded, "method_version": 1,
                    "selection_rule": "max_training_net_return_then_smaller_period",
                    "warmup_bars_per_segment": warmup, "cost_bps_per_side": cost_bps,
                    "initial_equity_per_segment": str(_INITIAL),
                    "selected_period": selected, "training": training, "holdout": holdout}
    except Exception:
        raise MarketError("Holdout evidence unavailable or invalid") from None


def sma_walk_forward(market, symbol, timeframe, start, end, training_bars,
                     test_bars, period_a, period_b, cost_bps, *, _family_name="sma"):
    """Rolling training selection with nonoverlapping scored test windows."""
    _limit(training_bars, 98, 1)
    _limit(test_bars, 49, 1)
    _limit(period_a, 50, 2)
    _limit(period_b, 50, 2)
    _limit(cost_bps, 1000, 0)
    warmup = _warmup(max(period_a, period_b),_family_name)
    if period_a == period_b or training_bars <= warmup or training_bars + 2*test_bars > 100:
        raise MarketError("Invalid walk-forward windows or candidates")
    try:
        data, rows, closes, _, excluded = _completed_bars(
            market, symbol, timeframe, start, end)
        count = (len(rows) - training_bars) // test_bars
        if not 2 <= count <= 5 or _time(data["retrieved_at"]) > market.now():
            raise MarketError("Walk-forward requires two to five complete test windows")
        stamps = [_time(row["timestamp"]) for row in rows]
        if any(a + _DURATIONS[timeframe] > b for a, b in zip(stamps, stamps[1:])):
            raise MarketError("Overlapping replay bars")

        def digest(segment):
            encoded = json.dumps(segment, sort_keys=True, ensure_ascii=True,
                                 separators=(",", ":"), allow_nan=False).encode()
            return hashlib.sha256(encoded).hexdigest()

        with localcontext() as ctx:
            ctx.prec = 34
            rate = Decimal(cost_bps) / 10000
            folds = []
            strategy_factor = benchmark_factor = Decimal(1)
            for i in range(count):
                boundary = training_bars + i * test_bars
                first = boundary - training_bars
                last = boundary + test_bars
                train, train_closes = rows[first:boundary], closes[first:boundary]
                candidates = [
                    {"period": period, "return_ratio": _simulate(
                        train, train_closes, period, rate, warmup=warmup, family=_family_name)["return_ratio"]}
                    for period in sorted((period_a, period_b))
                ]
                selected = max(candidates, key=lambda item: Decimal(item["return_ratio"]))["period"]
                # Trailing training bars supply signal history, not simulated
                # positions or P&L. The first scored fill is at the test open.
                held = rows[boundary-warmup:last]
                held_closes = closes[boundary-warmup:last]
                strategy = _simulate(held, held_closes, selected, rate, warmup=warmup, family=_family_name)
                benchmark = _simulate(held, held_closes, selected, rate,
                                      benchmark=True, warmup=warmup, family=_family_name)
                strategy_factor *= 1 + Decimal(strategy["return_ratio"])
                benchmark_factor *= 1 + Decimal(benchmark["return_ratio"])
                folds.append({
                    "training_first_bar_at": train[0]["timestamp"],
                    "training_last_bar_at": train[-1]["timestamp"],
                    "test_first_bar_at": rows[boundary]["timestamp"],
                    "test_last_bar_at": rows[last-1]["timestamp"],
                    "training_candidates": candidates, "selected_period": selected,
                    "strategy": strategy, "buy_and_hold": benchmark,
                })
            return {
                **_family_metadata(_family_name), "source": "alpaca", "feed": data["feed"], "symbol": symbol,
                "currency": "USD", "adjustment": "raw", "timeframe": timeframe,
                "start": start, "end": end, "retrieved_at": data["retrieved_at"],
                "bar_count": len(rows), "excluded_partial_bars": excluded,
                "bars_sha256": digest(rows), "method_version": 1,
                "selection_rule": "max_training_net_return_then_smaller_period",
                "training_bars": training_bars, "test_bars": test_bars,
                "warmup_bars": warmup, "cost_bps_per_side": cost_bps,
                "initial_equity_per_fold": str(_INITIAL), "fold_count": count,
                "unused_completed_bars": len(rows) - training_bars - count*test_bars,
                "folds": folds,
                "aggregate": {
                    "strategy_compounded_return_ratio": str(strategy_factor - 1),
                    "benchmark_compounded_return_ratio": str(benchmark_factor - 1),
                    "cash_return_ratio": "0",
                    "excess_compounded_return_ratio": str(strategy_factor - benchmark_factor),
                },
            }
    except Exception:
        raise MarketError("Walk-forward evidence unavailable or invalid") from None

def strategy_replay(market,symbol,timeframe,start,end,period,cost_bps,family):
    return sma_replay(market,symbol,timeframe,start,end,period,cost_bps,
                      _family_name=_family(family))


def strategy_holdout(market,symbol,timeframe,start,end,training_bars,period_a,period_b,cost_bps,family):
    return sma_holdout(market,symbol,timeframe,start,end,training_bars,period_a,period_b,cost_bps,
                       _family_name=_family(family))


def strategy_walk_forward(market,symbol,timeframe,start,end,training_bars,test_bars,period_a,period_b,cost_bps,family):
    return sma_walk_forward(market,symbol,timeframe,start,end,training_bars,test_bars,period_a,period_b,
                            cost_bps,_family_name=_family(family))
