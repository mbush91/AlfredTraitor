"""Deterministic indicators from a bounded page of completed raw bars."""
from datetime import timedelta
from decimal import Decimal, localcontext
import hashlib
import json

from alfred.market_tools import MarketError, _symbol, _time, _limit

_DURATIONS = {"1Min": timedelta(minutes=1), "5Min": timedelta(minutes=5),
              "15Min": timedelta(minutes=15), "1Hour": timedelta(hours=1),
              "1Day": timedelta(days=1), "1Week": timedelta(days=7)}


def _mean(values):
    return sum(values, Decimal(0)) / len(values)


def _ema(values, period):
    """SMA seed, then conventional 2/(period+1) smoothing."""
    if len(values) < period:
        return []
    current = _mean(values[:period])
    result = [current]
    for value in values[period:]:
        current = (2 * value + (period - 1) * current) / (period + 1)
        result.append(current)
    return result


def _rsi(closes, period):
    if len(closes) <= period:
        return None
    changes = [b - a for a, b in zip(closes, closes[1:])]
    gains = [max(Decimal(0), d) for d in changes]
    losses = [max(Decimal(0), -d) for d in changes]
    gain, loss = _mean(gains[:period]), _mean(losses[:period])
    for g, l in zip(gains[period:], losses[period:]):
        gain = (gain * (period - 1) + g) / period
        loss = (loss * (period - 1) + l) / period
    if not loss:
        return Decimal(100) if gain else Decimal(50)
    return 100 * gain / (gain + loss)


def _number(value, positive):
    if not isinstance(value, str) or not 0 < len(value) <= 64:
        raise MarketError("Invalid technical input")
    result = Decimal(value)
    if (not result.is_finite() or result < 0 or (positive and result == 0)
            or result > Decimal("1e15") or (result and result < Decimal("1e-12"))):
        raise MarketError("Invalid technical input")
    return result


def _str(value):
    return None if value is None else str(value)


def _completed_bars(market, symbol, timeframe, start, end):
    _symbol(symbol)
    if timeframe not in _DURATIONS:
        raise MarketError("Unsupported technical timeframe")
    first, last = _time(start), _time(end)
    now = market.now()
    if not first < last <= now or last - first > timedelta(days=366):
        raise MarketError("Invalid technical interval")
    data = market.bars(symbol, timeframe, start, end, 100)
    if (not isinstance(data, dict) or data.get("complete") is not True
            or data.get("source") != "alpaca" or data.get("symbol") != symbol
            or data.get("feed") not in ("iex", "sip")
            or data.get("currency") != "USD" or data.get("adjustment") != "raw"
            or data.get("timeframe") != timeframe or data.get("start") != start
            or data.get("end") != end):
        raise MarketError("Incomplete or mismatched technical data")
    retrieved = _time(data["retrieved_at"])
    if retrieved < last:
        raise MarketError("Invalid retrieval timestamp")
    raw = data["bars"]
    if not isinstance(raw, list) or len(raw) > 100:
        raise MarketError("Invalid technical bars")
    rows, closes, volumes = [], [], []
    previous = None
    excluded = 0
    with localcontext() as ctx:
        ctx.prec = 34
        for row in raw:
            if not isinstance(row, dict) or set(row) != {
                    "timestamp", "open", "high", "low", "close", "volume"}:
                raise MarketError("Invalid technical bar")
            stamp = _time(row["timestamp"])
            if (not first <= stamp <= last or stamp > retrieved
                    or (previous is not None and stamp <= previous)):
                raise MarketError("Invalid bar timestamps")
            previous = stamp
            o, h, l, c = (_number(row[k], True) for k in ("open", "high", "low", "close"))
            v = _number(row["volume"], False)
            if not l <= min(o, c) <= max(o, c) <= h:
                raise MarketError("Invalid technical OHLC")
            # Conservative nominal duration, including daily/weekly bars.
            # Never consume a bar extending beyond the requested end.
            if stamp + _DURATIONS[timeframe] > last:
                excluded += 1
                continue
            rows.append(row)
            closes.append(c)
            volumes.append(v)
    return data, rows, closes, volumes, excluded


def indicators(market, symbol, timeframe, start, end, period):
    _limit(period, 50, 2)
    try:
        data, rows, closes, volumes, excluded = _completed_bars(market, symbol, timeframe, start, end)
        with localcontext() as ctx:
            ctx.prec = 34
            sma = _mean(closes[-period:]) if len(closes) >= period else None
            ema = _ema(closes, period)
            rsi = _rsi(closes, period)
            volatility = ratio = None
            if len(closes) > period:
                tail = closes[-period-1:]
                returns = [b/a - 1 for a,b in zip(tail, tail[1:])]
                mean = _mean(returns)
                volatility = (sum((v-mean)**2 for v in returns)/(period-1)).sqrt()
                baseline = _mean(volumes[-period-1:-1])
                if baseline:
                    ratio = volumes[-1]/baseline
            fast, slow = _ema(closes, 12), _ema(closes, 26)
            lines = [a-b for a,b in zip(fast[-len(slow):], slow)] if slow else []
            signal = _ema(lines, 9)
            line = lines[-1] if lines else None
            sig = signal[-1] if signal else None
            histogram = line-sig if sig is not None else None
            encoded = json.dumps(rows, sort_keys=True, ensure_ascii=True,
                                 separators=(",", ":"), allow_nan=False).encode()
            return {"source": "alpaca", "feed": data["feed"], "symbol": symbol,
                    "currency": "USD", "adjustment": "raw", "timeframe": timeframe,
                    "start": start, "end": end, "retrieved_at": data["retrieved_at"],
                    "bar_count": len(rows), "excluded_partial_bars": excluded,
                    "first_bar_at": rows[0]["timestamp"] if rows else None,
                    "last_bar_at": rows[-1]["timestamp"] if rows else None,
                    "bars_sha256": hashlib.sha256(encoded).hexdigest(),
                    "period": period, "method_version": 1,
                    "sma": _str(sma), "ema": _str(ema[-1] if ema else None),
                    "rsi": _str(rsi), "return_volatility": _str(volatility),
                    "volume_ratio": _str(ratio),
                    "macd": {"fast_period": 12, "slow_period": 26, "signal_period": 9,
                             "line": _str(line), "signal": _str(sig),
                             "histogram": _str(histogram)}}
    except Exception:
        raise MarketError("Technical evidence unavailable or invalid") from None
