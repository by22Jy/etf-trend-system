"""
Binance Stocks (美股 ETF) REST API 客户端模块

严格对照 2026 官方 Binance Stocks Trading REST API 规范（/sapi/v1/equity/*）：
- 公共行情（MARKET_DATA，需携带 X-MBX-APIKEY，无需签名）：
    GET  /sapi/v1/equity/market/exchangeInfo     交易规则（tradability / fractionable / stepSize / minNotional 等）
    GET  /sapi/v1/equity/market/quote            实时买一/卖一报价（服务端约 5 秒缓存，USD 计价）
    GET  /sapi/v1/equity/market/tokenized-assets 代币化美股资产列表
- 私有交易与查询（USER_DATA / TRADE，HMAC-SHA256 签名）：
    POST /sapi/v1/equity/order/place             下单（LIMIT 必须提供 price<=2位小数、quantity、tradingSession=RTH）
    POST /sapi/v1/equity/order/cancel            撤单
    GET  /sapi/v1/equity/order/open-orders       当前未成交挂单
    GET  /sapi/v1/equity/order/detail            单笔订单详情（支持 orderId / clientOrderId）
    GET  /sapi/v1/equity/order/history           历史订单分页查询
    GET  /sapi/v1/equity/trade/history           历史成交明细分页查询（用于重建当前美股持仓）
- 钱包余额（官方规范说明：美股以 USDC 结算，默认扣款/回款均为资金钱包 CARD）：
    POST /sapi/v1/asset/get-funding-asset        查询资金钱包（CARD）USDC 可用余额与冻结余额
    POST /sapi/v3/asset/getUserAsset             查询现货钱包（MAIN）USDC 余额（辅助核对）
"""

from __future__ import annotations

import hashlib
import hmac
import time
import uuid
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode

import requests

from settings import RuntimeSettings

# 官方精确 Endpoint 清单（供探路脚本与审计日志显式核对）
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
    "disclaimer": "/sapi/v1/equity/account/disclaimer",
    "funding_wallet": "/sapi/v1/asset/get-funding-asset",
    "spot_wallet": "/sapi/v3/asset/getUserAsset",
    "server_time": "/api/v3/time",
}


class BinanceAPIError(RuntimeError):
    """封装币安 SAPI / Equity 业务错误码（如 -1022 签名失败、486410 未签署美股免责声明）。"""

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


def decimal_to_plain_str(d: Decimal) -> str:
    """将 Decimal 转为不带科学计数法和多余末尾 0 的纯数字字符串。"""
    normalized = d.normalize()
    s = format(normalized, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def format_limit_price(raw_price: float | Decimal, side: str) -> str:
    """
    官方规范硬约束：LIMIT 委托价最多保留 2 位小数（USD 计价）。
    BUY 向下取 2 位小数（不突破 +0.2% 保护上限），SELL 向上取 2 位小数（不跌破 -0.2% 保护下限）。
    """
    d = Decimal(str(raw_price))
    rounding = ROUND_DOWN if side.upper() == "BUY" else ROUND_UP
    q = d.quantize(Decimal("0.01"), rounding=rounding)
    return format(q, "f")


def align_quantity_to_step(raw_qty: float | Decimal, step_size: str) -> Decimal:
    """按交易对 stepSize 向下取整，返回精确 Decimal 数量。"""
    qty_d = Decimal(str(raw_qty))
    step_d = Decimal(str(step_size))
    if qty_d <= 0 or step_d <= 0:
        return Decimal("0")
    steps = (qty_d / step_d).to_integral_value(rounding=ROUND_DOWN)
    return steps * step_d


class BinanceStocksClient:
    """基于官方 /sapi/v1/equity/* 规范的轻量、安全、可审计 REST 客户端。"""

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

    # -------------------------------------------------------------------------
    # 一、连通性与市场规则 / 实时报价（只读）
    # -------------------------------------------------------------------------
    def get_server_time(self) -> int:
        data = self._request("GET", OFFICIAL_ENDPOINTS["server_time"], signed=False, require_api_key=False)
        return int(data["serverTime"])

    def get_exchange_info(self) -> Dict[str, Any]:
        """GET /sapi/v1/equity/market/exchangeInfo — 返回全量美股/ETF 规则列表。"""
        data = self._request("GET", OFFICIAL_ENDPOINTS["exchange_info"], signed=False, require_api_key=True)
        return data or {}

    def get_symbol_rules_map(self) -> Dict[str, Dict[str, Any]]:
        """返回 {SYMBOL: rule_dict} 映射，便于按 ticker 检索。"""
        info = self.get_exchange_info()
        symbols_list = info.get("symbols") or []
        return {str(item.get("symbol", "")).upper(): item for item in symbols_list if item.get("symbol")}

    def get_quote(self, symbol: str) -> Optional[Dict[str, Any]]:
        """GET /sapi/v1/equity/market/quote?symbol=SPY — 返回实时买一/卖一报价（约 5s 缓存）。"""
        return self._request(
            "GET",
            OFFICIAL_ENDPOINTS["quote"],
            params={"symbol": symbol.upper()},
            signed=False,
            require_api_key=True,
        )

    # -------------------------------------------------------------------------
    # 二、账户资金与美股持仓重建（只读）
    # -------------------------------------------------------------------------
    def get_funding_usdc_balance(self) -> Dict[str, Decimal]:
        """
        POST /sapi/v1/asset/get-funding-asset (asset=USDC)
        官方规范：币安美股默认使用资金钱包（CARD）USDC 结算（卖出回款始终回到 CARD）。
        """
        rows = self._request(
            "POST",
            OFFICIAL_ENDPOINTS["funding_wallet"],
            params={"asset": "USDC"},
            signed=True,
        )
        free = Decimal("0")
        locked = Decimal("0")
        freeze = Decimal("0")
        if isinstance(rows, list):
            for r in rows:
                if str(r.get("asset", "")).upper() == "USDC":
                    free = Decimal(str(r.get("free", "0")))
                    locked = Decimal(str(r.get("locked", "0")))
                    freeze = Decimal(str(r.get("freeze", "0")))
                    break
        return {"free": free, "locked": locked, "freeze": freeze, "total": free + locked}

    def get_spot_usdc_balance(self) -> Dict[str, Decimal]:
        """POST /sapi/v3/asset/getUserAsset (asset=USDC) — 辅助核对现货钱包（MAIN）USDC。"""
        rows = self._request(
            "POST",
            OFFICIAL_ENDPOINTS["spot_wallet"],
            params={"asset": "USDC"},
            signed=True,
        )
        free = Decimal("0")
        locked = Decimal("0")
        if isinstance(rows, list):
            for r in rows:
                if str(r.get("asset", "")).upper() == "USDC":
                    free = Decimal(str(r.get("free", "0")))
                    locked = Decimal(str(r.get("locked", "0")))
                    break
        return {"free": free, "locked": locked, "total": free + locked}

    def get_open_orders(self) -> List[Dict[str, Any]]:
        """GET /sapi/v1/equity/order/open-orders — 查询当前所有未成交挂单。"""
        data = self._request("GET", OFFICIAL_ENDPOINTS["open_orders"], signed=True)
        return data if isinstance(data, list) else []

    def get_trade_history_page(
        self,
        start_time_ms: int = 0,
        end_time_ms: Optional[int] = None,
        current: int = 1,
        size: int = 100,
        symbol: Optional[str] = None,
    ) -> Dict[str, Any]:
        """GET /sapi/v1/equity/trade/history — 分页查询历史成交记录。"""
        if end_time_ms is None:
            end_time_ms = int(time.time() * 1000)
        params: Dict[str, Any] = {
            "startTime": int(start_time_ms),
            "endTime": int(end_time_ms),
            "current": int(current),
            "size": int(size),
        }
        if symbol:
            params["symbol"] = symbol.upper()
        data = self._request("GET", OFFICIAL_ENDPOINTS["trade_history"], params=params, signed=True)
        return data or {"total": 0, "page": current, "size": size, "rows": []}

    def reconstruct_equity_holdings(self, start_time_ms: int = 0) -> Dict[str, Decimal]:
        """
        通过全量分页拉取 GET /sapi/v1/equity/trade/history 重建当前美股持仓数量。
        （说明：当前 Binance Stocks API 尚未单独暴露 equity 持仓余额查询接口，官方生态统一由成交明细汇总重建。）
        """
        end_ms = int(time.time() * 1000)
        seen_exec_ids: set[str] = set()
        holdings: Dict[str, Decimal] = {}
        page = 1
        size = 100

        while True:
            resp = self.get_trade_history_page(
                start_time_ms=start_time_ms,
                end_time_ms=end_ms,
                current=page,
                size=size,
            )
            rows = resp.get("rows") or []
            total = int(resp.get("total") or 0)
            if not rows:
                break

            for row in rows:
                exec_id = str(row.get("executionId") or row.get("id") or "")
                if exec_id:
                    if exec_id in seen_exec_ids:
                        continue
                    seen_exec_ids.add(exec_id)

                sym = str(row.get("symbol", "")).upper()
                side = str(row.get("side", "")).upper()
                qty = Decimal(str(row.get("qty") or row.get("quantity") or "0"))
                if not sym or qty <= 0:
                    continue
                cur = holdings.get(sym, Decimal("0"))
                if side == "BUY":
                    holdings[sym] = cur + qty
                elif side == "SELL":
                    holdings[sym] = cur - qty

            if page * size >= total or len(rows) < size:
                break
            page += 1

        # 过滤掉已清仓或浮点微尘（<= 0）
        return {s: q for s, q in holdings.items() if q > Decimal("1e-9")}

    # -------------------------------------------------------------------------
    # 三、下单与订单状态查询（仅限 live_bot.py --live 经 6 道护栏放行后调用）
    # -------------------------------------------------------------------------
    def place_limit_order(
        self,
        symbol: str,
        side: str,
        price_str: str,
        quantity_str: str,
        trading_session: str = "RTH",
        time_in_force: str = "DAY",
        quote_asset: str = "USDC",
        wallet_type: Optional[str] = None,
        client_order_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        POST /sapi/v1/equity/order/place — 仅封装 LIMIT 限价单，彻底禁止发裸市价单。
        """
        side_up = side.upper()
        if side_up not in {"BUY", "SELL"}:
            raise ValueError(f"非法方向 side={side}")
        cid = client_order_id or f"v2_{uuid.uuid4().hex}"  # 35 chars, matches [A-Za-z0-9_-]{32,36}

        params: Dict[str, Any] = {
            "symbol": symbol.upper(),
            "side": side_up,
            "orderType": "LIMIT",
            "price": price_str,
            "quantity": quantity_str,
            "tradingSession": trading_session.upper(),
            "timeInForce": time_in_force.upper(),
            "quoteAsset": quote_asset.upper(),
            "clientOrderId": cid,
        }
        # 官方规范：SELL 始终结算到 CARD，不可传 walletType=MAIN
        if side_up == "BUY" and wallet_type:
            params["walletType"] = wallet_type.upper()

        return self._request("POST", OFFICIAL_ENDPOINTS["order_place"], params=params, signed=True)

    def get_order_detail(
        self,
        order_id: Optional[str] = None,
        client_order_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """GET /sapi/v1/equity/order/detail — 查询单笔订单成交状态与成交明细。"""
        if not order_id and not client_order_id:
            raise ValueError("查询订单详情必须提供 order_id 或 client_order_id")
        params: Dict[str, Any] = {}
        if order_id:
            params["orderId"] = order_id
        if client_order_id:
            params["clientOrderId"] = client_order_id
        return self._request("GET", OFFICIAL_ENDPOINTS["order_detail"], params=params, signed=True)

    def cancel_order(self, order_id: str) -> Dict[str, Any]:
        """POST /sapi/v1/equity/order/cancel — 撤销单笔未成交挂单。"""
        return self._request(
            "POST",
            OFFICIAL_ENDPOINTS["order_cancel"],
            params={"orderId": order_id},
            signed=True,
        )
