"""Minimal Alpaca Trading API adapter. Live mutations are deliberately disabled."""
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
import json
import os
import re
from typing import Any, Callable, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

PAPER_URL = "https://paper-api.alpaca.markets"
LIVE_URL = "https://api.alpaca.markets"
MAX_RESPONSE = 16 * 1024 * 1024
Transport = Callable[[str, str, dict[str, str], dict | None], Any]

class BrokerError(RuntimeError):
    """A sanitized brokerage or transport failure."""

class BrokerHTTPError(BrokerError):
    """HTTP failure carrying only a status and a known provider error code."""

    def __init__(self, status, provider_code=None):
        super().__init__(f"Broker returned HTTP {status}")
        self.status = status
        self.provider_code = provider_code

_OPENAI_ERROR_CODES = frozenset({
    "invalid_api_key", "model_not_found", "insufficient_quota",
    "credit_balance_exhausted", "rate_limit_exceeded", "slow_down",
    "invalid_request_error", "unsupported_parameter", "unsupported_value",
    "billing_hard_limit_reached",
})

def _safe_openai_error_code(exc):
    # Never retain or print raw response data; accept only known static codes.
    try:
        payload = exc.read(16385)
        if len(payload) > 16384:
            return None
        code = json.loads(payload).get("error", {}).get("code")
        return code if isinstance(code, str) and code in _OPENAI_ERROR_CODES else None
    except (OSError, ValueError, AttributeError, TypeError):
        return None

class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

def http_transport(method, url, headers, body):
    request = Request(url, data=None if body is None else json.dumps(body).encode("utf-8"),
                      headers=headers, method=method)
    try:
        with build_opener(_NoRedirect()).open(request, timeout=15) as response:
            payload = response.read(MAX_RESPONSE + 1)
            if len(payload) > MAX_RESPONSE:
                raise BrokerError("Broker response exceeds size limit")
            return json.loads(payload) if payload else None
    except HTTPError as exc:
        code = (_safe_openai_error_code(exc)
                if url == "https://api.openai.com/v1/responses" else None)
        raise BrokerHTTPError(exc.code, code) from None
    except (URLError, OSError, ValueError):
        raise BrokerError("Broker request failed or returned invalid JSON") from None

def _positive(value: Decimal) -> bool:
    return isinstance(value, Decimal) and value.is_finite() and value > 0

@dataclass(frozen=True)
class AlpacaConfig:
    mode: str
    key: str = field(repr=False)
    secret: str = field(repr=False)
    max_order_notional: Decimal | None = None

    @property
    def base_url(self):
        if self.mode == "test":
            return PAPER_URL
        if self.mode == "live":
            return LIVE_URL
        raise ValueError("Unsupported brokerage mode")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None):
        env = os.environ if env is None else env
        mode = env.get("TRADING_MODE", "test")
        if mode not in ("test", "live"):
            raise ValueError("Invalid brokerage mode")
        prefix = "ALPACA_PAPER_" if mode == "test" else "ALPACA_LIVE_"
        key, secret = (env.get(prefix + item, "").strip() for item in ("KEY", "SECRET"))
        if not key or not secret:
            raise ValueError(f"Missing {prefix} credentials")
        if any(not v.isascii() or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in v)
               for v in (key, secret)):
            raise ValueError("Invalid brokerage credentials")
        flag = env.get("ALPACA_LIVE_WRITES_ENABLED", "false")
        if flag not in ("true", "false"):
            raise ValueError("Invalid live writes setting")
        raw = env.get("ALPACA_MAX_ORDER_NOTIONAL", "")
        cap = None
        if raw:
            try:
                cap = Decimal(raw)
            except InvalidOperation:
                raise ValueError("Invalid notional limit") from None
            if not _positive(cap):
                raise ValueError("Invalid notional limit")
        if mode == "live" and flag == "true" and cap is None:
            raise ValueError("Explicit notional limit required")
        return cls(mode, key, secret, cap)

class AlpacaClient:
    def __init__(self, config: AlpacaConfig, transport: Transport = http_transport):
        self.config = config
        self._transport = transport

    def _request(self, method, path, body=None):
        if method not in ("GET", "POST", "DELETE"):
            raise ValueError("Unsupported method")
        if self.config.mode != "test" and method != "GET":
            raise PermissionError("Live brokerage mutations are not implemented")
        return self._transport(method, self.config.base_url + path,
            {"APCA-API-KEY-ID": self.config.key, "APCA-API-SECRET-KEY": self.config.secret,
             "Accept": "application/json", "Content-Type": "application/json"}, body)

    def account(self):
        return self._request("GET", "/v2/account")

    def positions(self):
        return self._request("GET", "/v2/positions")

    def open_orders(self):
        return self._request("GET", "/v2/orders?status=open&limit=500")

    def clock(self):
        return self._request("GET", "/v2/clock")

    def assets(self):
        return self._request("GET", "/v2/assets?status=active")

    def order_by_client_id(self, client_order_id):
        if not isinstance(client_order_id, str) or not client_order_id.strip():
            raise ValueError("Client order ID required")
        return self._request("GET", "/v2/orders:by_client_order_id?" +
                             urlencode({"client_order_id": client_order_id}))

    def fill_activities(self, after, until, page_size):
        """Read one bounded paper Trading API FILL activity page."""
        if self.config.mode != "test" or type(page_size) is not int or not 1 <= page_size <= 20:
            raise ValueError("Invalid paper fill activity request")
        stamps = []
        for value in (after, until):
            if not isinstance(value, str) or not re.fullmatch(
                    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)", value):
                raise ValueError("UTC activity interval required")
            stamps.append(datetime.fromisoformat(value.replace("Z", "+00:00")))
        if not timedelta(0) < stamps[1] - stamps[0] <= timedelta(days=31):
            raise ValueError("Invalid activity interval")
        return self._request("GET", "/v2/account/activities/FILL?" + urlencode(
            {"after": after, "until": until, "direction": "asc", "page_size": page_size}))

    def cancel_order(self, order_id):
        if not isinstance(order_id, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,128}", order_id):
            raise ValueError("Invalid order ID")
        return self._request("DELETE", "/v2/orders/" + order_id)

    def submit_limit_order(self, symbol, side, qty, limit_price, client_order_id):
        if not isinstance(symbol, str) or not re.fullmatch(r"[A-Z][A-Z0-9.]{0,15}", symbol):
            raise ValueError("Invalid equity symbol")
        if side not in ("buy", "sell") or not _positive(qty) or not _positive(limit_price):
            raise ValueError("Invalid limit order")
        if not isinstance(client_order_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", client_order_id):
            raise ValueError("Invalid client order ID")
        cap = self.config.max_order_notional
        if cap is not None and qty * limit_price > cap:
            raise ValueError("Order exceeds configured notional limit")
        return self._request("POST", "/v2/orders", {
            "symbol": symbol, "side": side, "qty": str(qty), "type": "limit",
            "limit_price": str(limit_price), "time_in_force": "day",
            "client_order_id": client_order_id})
