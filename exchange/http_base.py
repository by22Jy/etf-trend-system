"""HTTP transport, signing, API errors and decimal helpers."""

from __future__ import annotations

import hashlib
import hmac
import time
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from typing import Any, Dict, Optional
from urllib.parse import urlencode

import requests

from settings import RuntimeSettings

OFFICIAL_ENDPOINTS: Dict[str, str] = {
    "exchange_info": "/sapi/v1/equity/market/exchangeInfo",
    "quote": "/sapi/v1/equity/market/quote",
    "tokenized_assets": "/sapi/v1/equity/market/tokenized-assets",
    "order_place": "/sapi/v1/equity/order/place",
    "order_cancel": "/sapi/v1/equity/order/cancel",
    "order_cancel_all": "/sapi/v1/equity/order/cancel-all",
    "open_orders": "/sapi/v1/equity/order/open-orders",
    "order_detail": "/sapi/v1/equity/order/detail",
    "order_history": "/sapi/v1/equity/order/history",
    "trade_history": "/sapi/v1/equity/trade/history",
    "corp_action_history": "/sapi/v1/equity/corp-action/history",
    "tokenized_history": "/sapi/v1/equity/tokenized/history",
    "disclaimer": "/sapi/v1/equity/account/disclaimer",
    "funding_wallet": "/sapi/v1/asset/get-funding-asset",
    "spot_wallet": "/sapi/v3/asset/getUserAsset",
    "universal_transfer": "/sapi/v1/asset/transfer",
    "earn_flexible_list": "/sapi/v1/simple-earn/flexible/list",
    "earn_flexible_position": "/sapi/v1/simple-earn/flexible/position",
    "earn_flexible_subscribe": "/sapi/v1/simple-earn/flexible/subscribe",
    "earn_flexible_redeem": "/sapi/v1/simple-earn/flexible/redeem",
    "spot_exchange_info": "/api/v3/exchangeInfo",
    "spot_book_ticker": "/api/v3/ticker/bookTicker",
    "spot_order": "/api/v3/order",
    "server_time": "/api/v3/time",
}


class BinanceAPIError(RuntimeError):
    """封装币安 SAPI / Equity 业务错误码。"""

    def __init__(self, status_code: int, code: Optional[int], msg: str, path: str):
        self.status_code = status_code
        self.code = code
        self.msg = msg
        self.path = path
        hint = ""
        if code == 486410:
            hint = " [提示：需先在币安 App 或调用 POST /sapi/v1/equity/account/disclaimer 签署美股免责声明]"
        elif code in (-2015, -1002):
            hint = " [提示：请检查 API Key 权限、IP 白名单或是否勾选了现货/SAPI交易权限]"
        elif code == -1021:
            hint = " [提示：本地系统时钟偏差过大，请校准本机时间]"
        super().__init__(f"Binance API 错误 ({path}, HTTP {status_code}, code={code}): {msg}{hint}")

    @property
    def is_definitive_rejection(self) -> bool:
        """
        判断是否为交易所明确的“未受理/业务拒单”（4xx 且非未知/超时系统码）。
        5xx、-1000(UNKNOWN)、-1001(DISCONNECTED)、-1006(UNEXPECTED_RESP)、-1007(TIMEOUT) 均属结果未知，绝不可判零成交！
        """
        uncertain_codes = {-1000, -1001, -1006, -1007}
        return (400 <= self.status_code < 500) and (self.code not in uncertain_codes)


def decimal_to_plain_str(d: Decimal) -> str:
    normalized = d.normalize()
    s = format(normalized, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def format_limit_price(raw_price: float | Decimal, side: str) -> str:
    """官方规范：LIMIT 委托价最多保留 2 位小数（USD）。BUY 向下取整，SELL 向上取整。"""
    d = Decimal(str(raw_price))
    rounding = ROUND_DOWN if side.upper() == "BUY" else ROUND_UP
    q = d.quantize(Decimal("0.01"), rounding=rounding)
    return format(q, "f")


def align_quantity_to_step(raw_qty: float | Decimal, step_size: str) -> Decimal:
    qty_d = Decimal(str(raw_qty))
    step_d = Decimal(str(step_size))
    if qty_d <= 0 or step_d <= 0:
        return Decimal("0")
    steps = (qty_d / step_d).to_integral_value(rounding=ROUND_DOWN)
    return steps * step_d


class BinanceHttpBase:
    """Shared Binance REST transport."""

    def __init__(self, settings: RuntimeSettings, timeout: int = 15, recv_window: int = 5000):
        self.settings = settings
        self.base_url = settings.base_url
        self.timeout = timeout
        self.recv_window = recv_window
        self.session = requests.Session()
        if settings.proxies:
            self.session.proxies.update(settings.proxies)

    def _headers(self, include_key: bool = True) -> Dict[str, str]:
        hdr = {"Accept": "application/json"}
        if include_key and self.settings.api_key:
            hdr["X-MBX-APIKEY"] = self.settings.api_key
        return hdr

    def _sign(self, params: Dict[str, Any]) -> str:
        clean = {k: v for k, v in params.items() if v is not None}
        query = urlencode(clean)
        sig = hmac.new(
            self.settings.api_secret.encode("utf-8"),
            query.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return f"{query}&signature={sig}"

    def _request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        signed: bool = False,
        require_api_key: bool = True,
    ) -> Any:
        url = f"{self.base_url}{path}"
        req_params: Dict[str, Any] = dict(params or {})

        if signed:
            if not self.settings.has_credentials:
                raise RuntimeError("缺少有效的 BINANCE_API_KEY / BINANCE_API_SECRET，无法发起签名请求。")
            req_params["timestamp"] = int(time.time() * 1000)
            req_params.setdefault("recvWindow", self.recv_window)
            query_with_sig = self._sign(req_params)
            full_url = f"{url}?{query_with_sig}"
            resp = self.session.request(
                method=method.upper(),
                url=full_url,
                headers=self._headers(include_key=True),
                timeout=self.timeout,
            )
        else:
            clean = {k: v for k, v in req_params.items() if v is not None}
            resp = self.session.request(
                method=method.upper(),
                url=url,
                params=clean,
                headers=self._headers(include_key=require_api_key),
                timeout=self.timeout,
            )

        if resp.status_code >= 400:
            code = None
            msg = resp.text[:300]
            try:
                err_json = resp.json()
                if isinstance(err_json, dict):
                    code = err_json.get("code")
                    msg = str(err_json.get("msg", msg))
            except Exception:
                pass
            raise BinanceAPIError(resp.status_code, code, msg, path)

        if not resp.text.strip():
            return None
        return resp.json()

    def get_server_time(self) -> int:
        data = self._request("GET", OFFICIAL_ENDPOINTS["server_time"], signed=False, require_api_key=False)
        return int(data["serverTime"])

