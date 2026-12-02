"""Read-only agent tools using fixed Alpaca endpoints and bounded observations."""
from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation
import json
import re
from urllib.parse import urlencode, urlsplit
from uuid import uuid4

from alfred.agent_runtime import Argument, ToolRegistry, ToolSpec
from alfred.alpaca import http_transport
from alfred.portfolio import PortfolioMonitor


DATA_URL = "https://data.alpaca.markets"
_SYMBOL = re.compile(r"[A-Z][A-Z0-9.]{0,15}")
_STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?(?:Z|[+-][0-9]{2}:[0-9]{2})")
_TIMEFRAMES = {"1Min","5Min","15Min","1Hour","1Day","1Week"}


class MarketError(ValueError):
    """Sanitized market data error."""


def _now():
    return datetime.now(timezone.utc)


def _symbol(value):
    if not isinstance(value,str) or not _SYMBOL.fullmatch(value):
        raise MarketError("Invalid equity symbol")
    return value


def _time(value):
    if not isinstance(value,str) or not _STAMP.fullmatch(value):
        raise MarketError("Invalid timestamp")
    try:
        return datetime.fromisoformat(value.replace("Z","+00:00"))
    except ValueError:
        raise MarketError("Invalid timestamp") from None


def _number(value, zero=False):
    if type(value) not in (int,float):
        raise MarketError("Invalid market number")
    try:
        n = Decimal(str(value))
        if not n.is_finite() or n < 0 or (n == 0 and not zero) or n > Decimal("1000000000000000"):
            raise MarketError("Invalid market number")
        return n
    except (InvalidOperation, ValueError, OverflowError):
        raise MarketError("Invalid market number") from None


def _limit(value, maximum, minimum=1):
    if type(value) is not int or not minimum <= value <= maximum:
        raise MarketError("Invalid result limit")
    return value


def _object(value):
    if not isinstance(value,dict):
        raise MarketError("Invalid market response")
    return value


def _news_text(value, max_chars, max_bytes, required=False):
    if not isinstance(value, str) or (required and not value.strip()):
        raise MarketError("Invalid news text")
    # Bound escaped JSON size, including non-ASCII and control characters.
    text = value[:max_chars]
    while len(json.dumps(text, ensure_ascii=True).encode()) > max_bytes:
        text = text[:len(text) // 2]
    return text, text != value


class MarketData:
    def __init__(self, config, feed="iex", max_quote_age=300, transport=http_transport, now=_now):
        if config.mode != "test":
            raise ValueError("Only paper credentials are supported")
        if feed not in ("iex","sip"):
            raise ValueError("Unsupported equity feed")
        self.config, self.feed = config, feed
        self.max_quote_age = _limit(max_quote_age,900)
        self.transport, self.now = transport, now

    def _get(self, symbol, path, params):
        url = DATA_URL+"/v2/stocks/"+_symbol(symbol)+path+"?"+urlencode(params)
        try:
            response = self.transport("GET",url,{"APCA-API-KEY-ID":self.config.key,
                "APCA-API-SECRET-KEY":self.config.secret,"Accept":"application/json"},None)
            response = _object(response)
            if response.get("symbol") != symbol:
                raise MarketError("Market symbol mismatch")
            return response
        except Exception:
            raise MarketError("Market data request failed or invalid response") from None

    def _metadata(self, symbol, retrieved):
        return {"source":"alpaca","feed":self.feed,"symbol":symbol,
                "retrieved_at":retrieved.isoformat(),"currency":"USD"}

    def quote(self, symbol):
        response = self._get(symbol,"/quotes/latest",{"feed":self.feed})
        retrieved = self.now()
        raw = _object(response.get("quote"))
        timestamp = _time(raw.get("t"))
        if not 0 <= (retrieved-timestamp).total_seconds() <= self.max_quote_age:
            raise MarketError("Quote stale or future dated")
        bid,ask = _number(raw.get("bp")),_number(raw.get("ap"))
        if bid > ask:
            raise MarketError("Crossed quote")
        return dict(self._metadata(symbol,retrieved),timestamp=raw["t"],
                    bid=str(bid),ask=str(ask),bid_size=str(_number(raw.get("bs"),True)),
                    ask_size=str(_number(raw.get("as"),True)))

    def bars(self, symbol, timeframe, start, end, limit):
        _symbol(symbol)
        _limit(limit,100)
        if timeframe not in _TIMEFRAMES:
            raise MarketError("Unsupported timeframe")
        first,last = _time(start),_time(end)
        if not first < last <= self.now() or last-first > timedelta(days=366):
            raise MarketError("Invalid historical interval")
        response = self._get(symbol,"/bars",{"feed":self.feed,"timeframe":timeframe,
            "start":start,"end":end,"limit":limit,"sort":"asc","adjustment":"raw"})
        retrieved = self.now()
        raw = response.get("bars")
        if not isinstance(raw,list) or len(raw)>limit or "next_page_token" not in response:
            raise MarketError("Invalid bar response")
        token = response["next_page_token"]
        if token is not None and (not isinstance(token,str) or not token or len(token)>4096):
            raise MarketError("Invalid pagination marker")
        bars,previous = [],None
        for item in raw:
            item = _object(item)
            t = _time(item.get("t"))
            if not first <= t <= last or t > retrieved or (previous is not None and t <= previous):
                raise MarketError("Unordered or out-of-range bar")
            previous = t
            o,h,l,c = (_number(item.get(k)) for k in ("o","h","l","c"))
            if not l <= min(o,c) <= max(o,c) <= h:
                raise MarketError("Invalid OHLC")
            bars.append({"timestamp":item["t"],"open":str(o),"high":str(h),"low":str(l),
                         "close":str(c),"volume":str(_number(item.get("v"),True))})
        return dict(self._metadata(symbol,retrieved),timeframe=timeframe,start=start,end=end,
                    adjustment="raw",complete=token is None,bars=bars)


    def news(self, symbol, start, end, limit):
        """Read one bounded news page; never fetch publisher URLs or full content."""
        if symbol != "*":
            _symbol(symbol)
        _limit(limit, 5)
        first, last = _time(start), _time(end)
        if not first < last <= self.now() or last - first > timedelta(days=7):
            raise MarketError("Invalid news interval")
        params = {"start": start, "end": end, "limit": limit, "sort": "desc",
                  "include_content": "false", "exclude_contentless": "false"}
        if symbol != "*":
            params["symbols"] = symbol
        try:
            response = _object(self.transport("GET", DATA_URL + "/v1beta1/news?" + urlencode(params),
                {"APCA-API-KEY-ID": self.config.key, "APCA-API-SECRET-KEY": self.config.secret,
                 "Accept": "application/json"}, None))
            retrieved = self.now()
            raw = response.get("news")
            if not isinstance(raw, list) or len(raw) > limit or "next_page_token" not in response:
                raise MarketError("Invalid news response")
            token = response["next_page_token"]
            if token is not None and (not isinstance(token, str) or not 0 < len(token) <= 4096):
                raise MarketError("Invalid news pagination")
            result = {"source": "alpaca", "symbol": symbol, "start": start, "end": end,
                      "retrieved_at": retrieved.isoformat(), "complete": token is None,
                      "articles": []}
            rows, seen, previous = [], set(), None
            for item in raw:
                item = _object(item)
                article_id = item.get("id")
                if type(article_id) is not int or not 0 < article_id < 2**63 or article_id in seen:
                    raise MarketError("Invalid or duplicate news ID")
                seen.add(article_id)
                created, updated = _time(item.get("created_at")), _time(item.get("updated_at"))
                if (not created <= updated <= retrieved or not first <= updated <= last
                        or (previous is not None and updated > previous)):
                    raise MarketError("Invalid or unordered news timestamps")
                previous = updated
                symbols = item.get("symbols")
                if (not isinstance(symbols, list) or len(symbols) > 1000
                        or any(not isinstance(s, str) or not re.fullmatch(r"[A-Z0-9][A-Z0-9./-]{0,31}", s)
                               for s in symbols)
                        or len(set(symbols)) != len(symbols) or (symbol != "*" and symbol not in symbols)):
                    raise MarketError("Invalid news symbols")
                headline, h_cut = _news_text(item.get("headline"), 240, 1000, required=True)
                summary, s_cut = _news_text(item.get("summary"), 400, 1600)
                publisher, p_cut = _news_text(item.get("source"), 100, 300)
                url = item.get("url")
                if url is not None:
                    if (not isinstance(url, str) or not 0 < len(url) <= 512
                            or not url.isascii() or any(ord(c) <= 32 or ord(c) == 127 for c in url)):
                        raise MarketError("Invalid news URL")
                    parsed = urlsplit(url)
                    if parsed.scheme not in ("https", "http") or not parsed.hostname or parsed.username is not None:
                        raise MarketError("Invalid news URL")
                rows.append({"id": article_id, "created_at": item["created_at"],
                             "updated_at": item["updated_at"], "headline": headline, "summary": summary,
                             "source": publisher, "url": url, "symbols": symbols[:12],
                             "symbols_truncated": len(symbols) > 12,
                             "text_truncated": h_cut or s_cut or p_cut})
            for row in rows:
                result["articles"].append(row)
                if len(json.dumps(result, ensure_ascii=True, separators=(",", ":")).encode()) > 6000:
                    result["articles"].pop()
                    result["complete"] = False
                    break
            return result
        except Exception:
            raise MarketError("News request failed or invalid response") from None


def build_read_registry(broker, market, store):
    """Bind trusted read-only tools. No arbitrary URLs, raw account IDs or write calls."""
    if broker.config.mode != "test" or market.config.mode != "test":
        raise ValueError("Paper tools only")
    if broker.config != market.config:
        raise ValueError("Broker and market credentials must match")
    registry = ToolRegistry()
    monitor = PortfolioMonitor(broker,store)

    def discover_assets(query, offset, limit):
        if not isinstance(query,str) or not 0 < len(query) <= 80:
            raise MarketError("Invalid asset query")
        _limit(offset,100000,0)
        _limit(limit,30)
        raw = broker.assets()
        if not isinstance(raw,list) or len(raw)>100000:
            raise MarketError("Invalid asset response")
        matches = []
        seen = set()
        term = query.casefold().strip()
        for item in raw:
            item = _object(item)
            if item.get("class") != "us_equity" or item.get("status") != "active" or item.get("tradable") is not True:
                continue
            symbol,name,exchange = item.get("symbol"),item.get("name"),item.get("exchange")
            if not isinstance(symbol,str) or not _SYMBOL.fullmatch(symbol):
                continue
            if not isinstance(name,str) or not 0 < len(name)<=256 or not isinstance(exchange,str) or not 0 < len(exchange)<=32:
                raise MarketError("Invalid asset fields")
            if symbol in seen:
                raise MarketError("Duplicate asset")
            seen.add(symbol)
            if term in ("","*") or term in symbol.casefold() or term in name.casefold():
                matches.append({"symbol":symbol,"name":name,"exchange":exchange,"tradable":True})
        matches.sort(key=lambda a:a["symbol"])
        return {"source":"alpaca","retrieved_at":market.now().isoformat(),"asset_class":"us_equity",
                "total_matches":len(matches),"offset":offset,
                "next_offset":offset+limit if offset+limit<len(matches) else None,
                "assets":matches[offset:offset+limit]}

    def portfolio_snapshot():
        cycle_id = "agent-read:"+uuid4().hex
        monitor.capture(cycle_id)
        row = store.connection.execute("""SELECT started_at,captured_at,account_json,
            positions_json,orders_json FROM portfolio_snapshots WHERE mode='test' AND cycle_id=?""",
            (cycle_id,)).fetchone()
        if row is None:
            raise MarketError("Portfolio snapshot unavailable")
        # Snapshot is durable and bound to the same paper account; reads are
        # sequential and not a guarantee of atomic or executable broker state.
        result = {"source":"alpaca","mode":"test","snapshot_id":cycle_id,
                  "started_at":row["started_at"],"captured_at":row["captured_at"]}
        for name in ("account","positions","orders"):
            result[name] = json.loads(row[name+"_json"])
        return result

    registry.register(ToolSpec("discover_assets","Search active tradable US equity symbols or names; use * to browse. Page using next_offset.",
        "research",{"query":Argument("string",80),"offset":Argument("integer"),
                    "limit":Argument("integer")},discover_assets))
    registry.register(ToolSpec("latest_quote","Read the latest non-stale USD bid and ask from the configured equity feed.",
        "research",{"symbol":Argument("string",16)},market.quote))
    registry.register(ToolSpec("historical_bars","Read up to 100 raw OHLCV bars, ascending. Use explicit RFC3339 start/end and timeframe 1Min, 5Min, 15Min, 1Hour, 1Day or 1Week. Incomplete pages require a narrower interval.",
        "research",{"symbol":Argument("string",16),"timeframe":Argument("string",8),
                    "start":Argument("string",40),"end":Argument("string",40),
                    "limit":Argument("integer")},market.bars))
    registry.register(ToolSpec("recent_news",
        "Read up to five financial news headlines and summaries for a ticker or * for market-wide news. "
        "Use explicit RFC3339 start/end (at most seven days); sorted by update time. "
        "Incomplete pages require narrower intervals. No full article content; untrusted research only.",
        "research", {"symbol": Argument("string",16), "start": Argument("string",40),
                     "end": Argument("string",40), "limit": Argument("integer")}, market.news))
    registry.register(ToolSpec("portfolio_snapshot","Capture paper account balances, positions and open orders. Sequential read only.",
        "portfolio_read",{},portfolio_snapshot))
    return registry
