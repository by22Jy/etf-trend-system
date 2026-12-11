"""Minimal Binance USD-M REST client; never retry a market order blindly."""
from decimal import Decimal, ROUND_DOWN, ROUND_UP
import hashlib
import hmac
import time
from urllib.parse import urlencode

import requests

BASE = "https://fapi.binance.com"


class BinanceError(RuntimeError):
    def __init__(self, method, path, code=None, uncertain=False):
        self.code, self.uncertain = code, uncertain
        super().__init__(f"Binance {method} {path}: {code or 'transport error'}"
                         + (" (execution unknown)" if uncertain else ""))


def _align(value, step, rounding):
    value, step = Decimal(str(value)), Decimal(step)
    if step <= 0:
        raise ValueError("invalid exchange step")
    return (value / step).to_integral_value(rounding=rounding) * step


def market_quantity(symbol_info, quantity, price):
    filters = {f["filterType"]: f for f in symbol_info["filters"]}
    lot = filters.get("MARKET_LOT_SIZE", filters.get("LOT_SIZE"))
    step = lot["stepSize"]
    if Decimal(step) == 0:
        step = filters["LOT_SIZE"]["stepSize"]
    qty = _align(min(Decimal(str(quantity)), Decimal(lot["maxQty"])), step, ROUND_DOWN)
    if qty <= 0 or qty < Decimal(lot["minQty"]):
        return "0"
    minimum = Decimal(filters.get("MIN_NOTIONAL", {}).get("notional", "0"))
    return format(qty, "f") if qty * Decimal(str(price)) >= minimum else "0"


def stop_trigger(symbol_info, trigger, direction):
    rule = next(f for f in symbol_info["filters"] if f["filterType"] == "PRICE_FILTER")
    tick = rule["tickSize"]
    value = _align(trigger, tick, ROUND_UP if direction == 1 else ROUND_DOWN)
    if not max(Decimal(tick), Decimal(rule["minPrice"])) <= value <= Decimal(rule["maxPrice"]):
        raise ValueError("stop trigger outside exchange price filter")
    return format(value, "f")


def _ms():
    return time.time_ns() // 1_000_000


class BinanceFutures:
    def __init__(self, key="", secret="", *, session=None):
        self.key, self.secret = key, secret
        self.session = session if session is not None else requests.Session()
        self.session.trust_env = False
        self.offset = 0

    def _request(self, method, path, signed=False, **params):
        headers = {}
        if signed:
            if not self.key or not self.secret:
                raise ValueError("live API credentials required")
            params.update(timestamp=_ms() + self.offset, recvWindow=5000)
            params["signature"] = hmac.new(self.secret.encode(), urlencode(params).encode(),
                                           hashlib.sha256).hexdigest()
            headers["X-MBX-APIKEY"] = self.key
        try:
            response = self.session.request(method, BASE + path, params=params, headers=headers,
                                            timeout=(3, 8), allow_redirects=False)
            try:
                result = response.json()
            except ValueError:
                raise BinanceError(method, path, response.status_code, True) from None
        except requests.RequestException:
            raise BinanceError(method, path, uncertain=True) from None
        code = result.get("code") if isinstance(result, dict) else None
        if not 200 <= response.status_code < 300 or (isinstance(code, int) and code < 0):
            uncertain = response.status_code >= 500 or code in (-1000, -1001, -1006, -1007)
            raise BinanceError(method, path, code or response.status_code, uncertain)
        return result

    def server_time(self):
        start = _ms()
        value = int(self._request("GET", "/fapi/v1/time")["serverTime"])
        self.offset = value - (start + _ms()) // 2
        return value

    def symbols(self):
        return self._request("GET", "/fapi/v1/exchangeInfo")["symbols"]

    def tickers(self):
        return self._request("GET", "/fapi/v1/ticker/24hr")

    def premiums(self):
        return self._request("GET", "/fapi/v1/premiumIndex")

    def books(self):
        return self._request("GET", "/fapi/v1/ticker/bookTicker")

    def bars(self, symbol, now_ms, interval="1h", limit=260):
        return self._request("GET", "/fapi/v1/klines", symbol=symbol, interval=interval,
                             endTime=now_ms - 1, limit=limit)

    def funding(self, symbol, start, end):
        while start <= end:
            rows = self._request("GET", "/fapi/v1/fundingRate", symbol=symbol,
                                 startTime=start, endTime=end, limit=1000)
            last = start - 1
            for row in rows:
                when = int(row["fundingTime"])
                if row["symbol"] != symbol or not last < when <= end:
                    raise ValueError("invalid funding history response")
                last = when
                yield row
            if len(rows) < 1000:
                break
            start = last + 1

    def require_account_mode(self):
        dual = self._request("GET", "/fapi/v1/positionSide/dual", True)["dualSidePosition"]
        multi = self._request("GET", "/fapi/v1/multiAssetsMargin", True)["multiAssetsMargin"]
        if dual is not False or multi is not False:
            raise ValueError("live requires One-way and Single-Asset modes")

    def balances(self):
        account = self._request("GET", "/fapi/v3/account", True)
        asset = next(a for a in account["assets"] if a["asset"] == "USDT")
        return tuple(float(asset[k]) for k in ("walletBalance", "marginBalance", "availableBalance"))

    def positions(self):
        return {p["symbol"]: p for p in self._request("GET", "/fapi/v2/positionRisk", True)
                if Decimal(p["positionAmt"]) != 0}

    def ensure_isolated_and_leverage(self, symbol, leverage):
        try:
            self._request("POST", "/fapi/v1/marginType", True, symbol=symbol, marginType="ISOLATED")
        except BinanceError as exc:
            if exc.code != -4046:  # Already isolated.
                raise
        result = self._request("POST", "/fapi/v1/leverage", True, symbol=symbol, leverage=leverage)
        if int(result["leverage"]) != leverage:
            raise ValueError("exchange did not set requested leverage")

    def market(self, symbol, direction, quantity, client_id, *, reduce_only=False):
        params = dict(symbol=symbol, side="BUY" if direction == 1 else "SELL", positionSide="BOTH",
                      type="MARKET", quantity=format(Decimal(str(quantity)), "f"), newClientOrderId=client_id,
                      newOrderRespType="RESULT")
        if reduce_only:
            params["reduceOnly"] = "true"
        return self._request("POST", "/fapi/v1/order", True, **params)

    def order(self, symbol, *, client_id=None, order_id=None):
        lookup = {"origClientOrderId": client_id} if client_id else {"orderId": order_id}
        try:
            return self._request("GET", "/fapi/v1/order", True, symbol=symbol, **lookup)
        except BinanceError as exc:
            if exc.code == -2013:
                return None
            raise

    def open_orders(self, symbol):
        return self._request("GET", "/fapi/v1/openOrders", True, symbol=symbol)

    def open_stops(self, symbol=None):
        return self._request("GET", "/fapi/v1/openAlgoOrders", True,
                             **({"symbol": symbol} if symbol else {}))

    def place_stop(self, symbol, direction, trigger, client_id):
        # USD-M migrated conditional orders to the Algo service.
        return self._request("POST", "/fapi/v1/algoOrder", True, algoType="CONDITIONAL",
                             symbol=symbol, side="SELL" if direction == 1 else "BUY", positionSide="BOTH",
                             type="STOP_MARKET", workingType="MARK_PRICE", triggerPrice=trigger,
                             closePosition="true", clientAlgoId=client_id)

    def stop_order(self, client_id):
        try:
            return self._request("GET", "/fapi/v1/algoOrder", True, clientAlgoId=client_id)
        except BinanceError as exc:
            if exc.code in (-2011, -2013):
                return None
            raise

    def cancel_stop(self, client_id):
        try:
            self._request("DELETE", "/fapi/v1/algoOrder", True, clientAlgoId=client_id)
        except BinanceError as exc:
            if exc.code not in (-2011, -2013):
                raise
