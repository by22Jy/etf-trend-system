"""Binance Spot REST client for the 4H satellite."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from decimal import Decimal, InvalidOperation, localcontext
from math import isfinite
from urllib.parse import urlencode

import requests

from settings import BASE_ASSETS, INTERVAL, Settings


class BinanceApiError(RuntimeError):
    def __init__(self, message: str, status_code: int = 0, code: int | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


def _align(value: Decimal, step: Decimal, *, up: bool = False) -> Decimal:
    if not step.is_finite() or step <= 0:
        raise ValueError("step/tick must be finite and positive")
    # Integer division cannot round a just-below-boundary value up to the next step.
    n, d = value.as_integer_ratio()
    sn, sd = step.as_integer_ratio()
    units, remainder = divmod(n * sd, d * sn)
    count = Decimal(units + (up and remainder != 0))
    with localcontext() as ctx:
        ctx.prec = len(count.as_tuple().digits) + len(step.as_tuple().digits)
        return count * step


def floor_to_step(value: Decimal, step: Decimal) -> Decimal:
    return _align(value, step)


def round_price_to_tick(price: Decimal, tick: Decimal, side: str) -> Decimal:
    side = side.upper()
    if side not in {"BUY", "SELL"}:
        raise ValueError("side must be BUY or SELL")
    # Round BUY up and SELL down so aligning to a tick does not make the IOC less marketable.
    return _align(price, tick, up=side == "BUY")


def format_decimal(d: Decimal) -> str:
    if not d.is_finite():
        raise ValueError("decimal must be finite")
    if not d:
        return "0"
    text = format(d, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def build_client_order_id(bar_open_ms: int, symbol: str, side: str) -> str:
    side = side.upper()
    if side not in {"BUY", "SELL"} or not re.fullmatch(r"[A-Za-z0-9]+", symbol):
        raise ValueError("invalid symbol or order side")
    cid = f"c4h_{bar_open_ms}_{symbol.upper()}_{side[0]}"
    if not re.fullmatch(r"[A-Za-z0-9_]{1,36}", cid):
        raise ValueError("invalid timestamp or client order ID exceeds 36 characters")
    return cid


class BinanceSpotClient:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.session = requests.Session()
        self.time_offset_ms = 0
        self._time_synced = False

    def _request(self, method: str, path: str, params: dict | None = None, *, signed: bool = False):
        headers = {}
        if signed:
            if not self.settings.api_key or not self.settings.api_secret:
                raise BinanceApiError("BINANCE_API_KEY and BINANCE_API_SECRET are required")
            headers["X-MBX-APIKEY"] = self.settings.api_key
            if not self._time_synced:
                self.get_server_time_ms()

        retries = 0
        refreshed = False
        while True:
            query = urlencode(params or {})
            if signed:
                query = urlencode({**(params or {}), "recvWindow": 10000,
                                   "timestamp": time.time_ns() // 1_000_000 + self.time_offset_ms})
                signature = hmac.new(self.settings.api_secret.encode(), query.encode(), hashlib.sha256).hexdigest()
                query += f"&signature={signature}"
            delay = 0.5 * 2**retries
            try:
                response = self.session.request(
                    method, self.settings.base_url + path, params=query, headers=headers,
                    proxies=self.settings.proxies, timeout=10, allow_redirects=False,
                )
            except (requests.Timeout, requests.ConnectionError) as exc:
                error = BinanceApiError(f"{method} {path}: {type(exc).__name__}")
                retryable = True
            except requests.RequestException as exc:
                raise BinanceApiError(f"{method} {path}: {type(exc).__name__}") from None
            else:
                status = response.status_code
                retryable = status == 429 or 500 <= status <= 599
                try:
                    data = response.json()
                except ValueError:
                    data = None
                code = data.get("code") if isinstance(data, dict) else None
                code = code if isinstance(code, int) and code < 0 else None
                if 200 <= status < 300 and code is None and isinstance(data, (dict, list)):
                    return data
                if signed and code == -1021 and 200 <= status < 500 and not retryable and not refreshed:
                    self.get_server_time_ms()
                    refreshed = True
                    continue
                message = data.get("msg") if isinstance(data, dict) else None
                if not message:
                    message = "invalid JSON response" if 200 <= status < 300 else "request failed"
                error = BinanceApiError(f"{method} {path}: HTTP {status}: {message}", status, code)
                if status == 429:
                    retry_after = response.headers.get("Retry-After", "")
                    if retry_after.isascii() and retry_after.isdecimal():
                        delay = max(delay, int(retry_after))
            # A timeout or HTTP error can hide an executed write; the caller must reconcile its CID.
            if method != "GET" or not retryable or retries >= 2 or delay > 10:
                raise error
            retries += 1
            time.sleep(delay)

    def ping(self) -> bool:
        self._request("GET", "/api/v3/ping")
        return True

    def get_server_time_ms(self) -> int:
        before_ms = time.time_ns() // 1_000_000
        server_ms = int(self._request("GET", "/api/v3/time")["serverTime"])
        after_ms = time.time_ns() // 1_000_000
        self.time_offset_ms = server_ms - (before_ms + after_ms) // 2
        self._time_synced = True
        return server_ms

    def get_klines_4h(self, symbol: str, limit: int = 220) -> list[dict]:
        if limit == 0:
            return []
        if limit < 0:
            raise ValueError("limit cannot be negative")
        # Sample server time before fetching to exclude a candle that closes during the request.
        server_ms = self.get_server_time_ms()
        rows = self._request("GET", "/api/v3/klines", {
            "symbol": symbol, "interval": INTERVAL, "limit": min(limit + 2, 1000),
        })
        bars = []
        try:
            for row in rows:
                close_time = int(row[6])
                if close_time >= server_ms:
                    continue
                open_time = int(row[0])
                open_, high, low, close = map(float, row[1:5])
                if not all(isfinite(value) and value > 0 for value in (open_, high, low, close)):
                    raise ValueError("invalid OHLC")
                if bars and open_time <= bars[-1]["open_time"]:
                    raise ValueError("open_time is not strictly increasing")
                bars.append({"open_time": open_time, "close_time": close_time, "open": open_,
                             "high": high, "low": low, "close": close, "volume": float(row[5])})
        except (TypeError, ValueError, IndexError, KeyError, OverflowError) as exc:
            raise BinanceApiError(f"{symbol}: invalid 4H candle data: {exc}") from None
        return bars[-limit:]

    def get_exchange_filters(self, symbols: list[str]) -> dict[str, dict]:
        if not symbols:
            return {}
        data = self._request("GET", "/api/v3/exchangeInfo", {"symbols": json.dumps(symbols, separators=(",", ":"))})
        result = {}
        for entry in data["symbols"]:
            symbol = entry["symbol"]
            filters = {f["filterType"]: f for f in entry["filters"]}
            try:
                result[symbol] = {
                    "step_size": Decimal(filters["LOT_SIZE"]["stepSize"]),
                    "min_qty": Decimal(filters["LOT_SIZE"]["minQty"]),
                    "tick_size": Decimal(filters["PRICE_FILTER"]["tickSize"]),
                    "min_notional": max(Decimal(filters[name]["minNotional"])
                                        for name in ("NOTIONAL", "MIN_NOTIONAL") if name in filters),
                    "status": entry["status"],
                }
            except (KeyError, TypeError, ValueError, InvalidOperation):
                raise BinanceApiError(f"{symbol}: missing or invalid exchange filters") from None
        missing = set(symbols) - result.keys()
        if missing:
            raise BinanceApiError(f"Missing exchange filters: {', '.join(sorted(missing))}")
        return result

    def get_book_ticker(self, symbol: str) -> dict:
        data = self._request("GET", "/api/v3/ticker/bookTicker", {"symbol": symbol})
        bid, ask = float(data["bidPrice"]), float(data["askPrice"])
        if not (isfinite(bid) and isfinite(ask) and 0 < bid <= ask):
            raise BinanceApiError(f"{symbol}: invalid bid/ask")
        mid = bid + (ask - bid) / 2
        return {"symbol": symbol, "bid": bid, "ask": ask, "mid": mid, "spread_pct": (ask - bid) / mid}

    def get_account_balances(self) -> dict[str, dict[str, float]]:
        data = self._request("GET", "/api/v3/account", signed=True)
        balances = {asset: {"free": 0.0, "locked": 0.0, "total": 0.0}
                    for asset in (self.settings.quote_asset, *BASE_ASSETS)}
        for row in data["balances"]:
            asset = row["asset"]
            free, locked = Decimal(row["free"]), Decimal(row["locked"])
            if free or locked or asset in balances:
                balances[asset] = {"free": float(free), "locked": float(locked), "total": float(free + locked)}
        return balances

    def get_order_by_client_id(self, symbol: str, client_order_id: str) -> dict | None:
        try:
            return self._request("GET", "/api/v3/order", {
                "symbol": symbol, "origClientOrderId": client_order_id,
            }, signed=True)
        except BinanceApiError as exc:
            if exc.code == -2013:
                return None
            raise

    def place_ioc_limit_order(
        self, symbol: str, side: str, quantity: Decimal, price: Decimal, client_order_id: str,
    ) -> dict:
        return self._request("POST", "/api/v3/order", {
            "symbol": symbol, "side": side, "type": "LIMIT", "timeInForce": "IOC",
            "quantity": format_decimal(quantity), "price": format_decimal(price),
            "newClientOrderId": client_order_id,
        }, signed=True)

    def get_order_fills(self, symbol: str, order_id: int) -> list[dict]:
        return self._request("GET", "/api/v3/myTrades", {
            "symbol": symbol, "orderId": order_id, "limit": 1000,
        }, signed=True)

    def probe_simple_earn(self, asset: str = "USDT") -> dict:
        try:
            products = self._request("GET", "/sapi/v1/simple-earn/flexible/list", {"asset": asset}, signed=True)
            positions = self._request("GET", "/sapi/v1/simple-earn/flexible/position", {"asset": asset}, signed=True)
            product_rows = products.get("rows") if isinstance(products, dict) else None
            position_rows = positions.get("rows") if isinstance(positions, dict) else None
            if not isinstance(product_rows, list) or not isinstance(position_rows, list):
                raise BinanceApiError("unexpected Simple Earn response format")
            matching = [row for row in product_rows if isinstance(row, dict) and row.get("asset") == asset
                        and (asset != "USDC" or row.get("productId") == "USDC001")]
            product = next((row for row in matching if row.get("canPurchase")), matching[0] if matching else None)
            if product is None:
                raise BinanceApiError(f"no {asset} flexible product returned")
            product_id = product["productId"]
            apr = float(product["latestAnnualPercentageRate"])
            amounts = [float(row["totalAmount"]) for row in position_rows]
            position = sum(amounts, 0.0)
            if (not isinstance(product_id, str) or not product_id.strip()
                    or not isfinite(apr) or not isfinite(position)
                    or any(not isfinite(amount) or amount < 0 for amount in amounts)):
                raise BinanceApiError("invalid Simple Earn product or position fields")
            return {"supported": True, "product_id": product_id, "apr": apr,
                    "position_usdt": position, "reason": ""}
        except (BinanceApiError, KeyError, TypeError, ValueError, OverflowError) as exc:
            code = getattr(exc, "code", None)
            reason = f"{exc} (code={code})" if code is not None else str(exc)
            return {"supported": False, "product_id": None, "apr": 0.0, "position_usdt": 0.0, "reason": reason}

    def probe_simple_earn_usdt(self) -> dict:
        return self.probe_simple_earn()

    def subscribe_simple_earn(self, product_id: str, amount: float) -> dict:
        return self._earn_write("subscribe", product_id, amount)

    def redeem_simple_earn(self, product_id: str, amount: float) -> dict:
        return self._earn_write("redeem", product_id, amount)

    subscribe_simple_earn_usdt = subscribe_simple_earn
    redeem_simple_earn_usdt = redeem_simple_earn

    def _earn_write(self, operation: str, product_id: str, amount: float) -> dict:
        value = Decimal(str(amount))
        if not value.is_finite() or value <= 0:
            raise ValueError("amount must be finite and greater than zero")
        return self._request("POST", f"/sapi/v1/simple-earn/flexible/{operation}", {
            "productId": product_id, "amount": format_decimal(value),
        }, signed=True)
