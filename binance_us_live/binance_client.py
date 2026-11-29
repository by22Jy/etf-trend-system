"""
Binance Stocks (美股 ETF) REST API 客户端模块 (v2.2 安全加固版)

严格对照 2026 官方 Binance Stocks Trading REST API 规范（/sapi/v1/equity/*）：
- 资金钱包 CARD：`total = free + locked + freeze`（防止 T+1 在途资金从总权益蒸发）；
- 持仓重建严格性：
  1. `trade/history` 严格校验分页连续性、总记录条数（无论是否含 executionId 均严格核对 `len == total`），
     合法新账号 `total==0`（含 `rows: null/[]`）返回空仓；
  2. `corp-action/history` 与 `tokenized/history` 游标分页严格 fail-closed（满页耗尽 max_pages、游标不推进、
     缺少游标或响应结构异常一律抛 `HoldingsReconstructionError`，绝不静默返回半截历史）；
  3. 公司行动严格白名单：显式跳过现金分红（`DIVIDEND` 非送股、`CASH`、`USDC/USD/USDT`）与未生效状态；
     合股减股保留总成本不按卖出缩减；未明确方向的股数公司行动一律 fail-closed；
  4. 周期起点追踪：清仓后残留 `<$5` 不可交易微尘时重置当前持仓周期，防止污染下一周期 `buy_date_et`。
"""

from __future__ import annotations

import hashlib
import hmac
import time
import uuid
from datetime import datetime
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import requests

from settings import DUST_POSITION_USD, RuntimeSettings

ET_TZ = ZoneInfo("America/New_York")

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


class HoldingsReconstructionError(RuntimeError):
    """持仓重建出现分页截断、未识别公司行动、在途转换或历史倒挂时抛出（强制 fail-closed）。"""


def _first_present(d: dict, keys: Tuple[str, ...]) -> Any:
    """按显式 `is not None` 取第一个非 None 字段（杜绝 `"0"` / `0` 被 `or` 链误判跳过）。"""
    for k in keys:
        if k in d and d[k] is not None and d[k] != "":
            return d[k]
    return None


def _extract_list_rows(resp: Any, endpoint_name: str) -> List[Dict[str, Any]]:
    """严格提取分页列表字段，拒绝未知非列表结构静默返回空列表。"""
    if resp is None:
        return []
    if isinstance(resp, list):
        return resp
    if isinstance(resp, dict):
        for k in ("items", "rows", "data", "list", "records"):
            if k in resp:
                val = resp[k]
                if val is None:
                    return []
                if isinstance(val, list):
                    return val
                raise HoldingsReconstructionError(f"{endpoint_name} 字段 {k} 不是列表: {type(val)}")
        raise HoldingsReconstructionError(
            f"{endpoint_name} 返回未知字典结构，缺少 items/rows/data/list/records: {list(resp.keys())}"
        )
    raise HoldingsReconstructionError(f"{endpoint_name} 返回异常类型: {type(resp)}")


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


class BinanceStocksClient:
    """基于官方 /sapi/v1/equity/* 规范的安全可审计 REST 客户端。"""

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
        data = self._request("GET", OFFICIAL_ENDPOINTS["exchange_info"], signed=False, require_api_key=True)
        return data or {}

    def get_symbol_rules_map(self) -> Dict[str, Dict[str, Any]]:
        info = self.get_exchange_info()
        symbols_list = info.get("symbols") or []
        return {str(item.get("symbol", "")).upper(): item for item in symbols_list if item.get("symbol")}

    def get_quote(self, symbol: str) -> Optional[Dict[str, Any]]:
        return self._request(
            "GET",
            OFFICIAL_ENDPOINTS["quote"],
            params={"symbol": symbol.upper()},
            signed=False,
            require_api_key=True,
        )

    # -------------------------------------------------------------------------
    # 二、账户资金与严格持仓重建
    # -------------------------------------------------------------------------
    def get_funding_usdc_balance(self) -> Dict[str, Decimal]:
        """POST /sapi/v1/asset/get-funding-asset (asset=USDC) — total 包含 free + locked + freeze。"""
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
        return {"free": free, "locked": locked, "freeze": freeze, "total": free + locked + freeze}

    def get_spot_usdc_balance(self) -> Dict[str, Decimal]:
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

    # -------------------------------------------------------------------------
    # 二（续）、币安活期理财（Simple Earn Flexible USDC）查询与自动存取
    # -------------------------------------------------------------------------
    def get_simple_earn_usdc_product(self) -> Dict[str, Any]:
        """GET /sapi/v1/simple-earn/flexible/list?asset=USDC — 查询活期 USDC 产品与实时年化。"""
        resp = self._request(
            "GET",
            OFFICIAL_ENDPOINTS["earn_flexible_list"],
            params={"asset": "USDC", "size": 10},
            signed=True,
        ) or {}
        rows = resp.get("rows") or []
        for row in rows:
            if str(row.get("asset", "")).upper() == "USDC":
                base_apr = float(row.get("latestAnnualPercentageRate") or 0.0)
                tiers = row.get("tierAnnualPercentageRate") or {}
                top_tier_apr = max((float(v) for v in tiers.values()), default=0.0)
                return {
                    "product_id": str(row.get("productId") or "USDC001"),
                    "base_apr": base_apr,
                    "tier_apr": top_tier_apr,
                    "total_top_apr": base_apr + top_tier_apr,
                    "tiers": tiers,
                    "can_purchase": bool(row.get("canPurchase", False)),
                    "can_redeem": bool(row.get("canRedeem", False)),
                    "is_sold_out": bool(row.get("isSoldOut", False)),
                    "min_purchase": Decimal(str(row.get("minPurchaseAmount") or "0.01")),
                }
        return {
            "product_id": "USDC001",
            "base_apr": 0.0,
            "tier_apr": 0.0,
            "total_top_apr": 0.0,
            "tiers": {},
            "can_purchase": False,
            "can_redeem": False,
            "is_sold_out": True,
            "min_purchase": Decimal("0.01"),
        }

    def get_simple_earn_usdc_position(self) -> Dict[str, Any]:
        """GET /sapi/v1/simple-earn/flexible/position?asset=USDC — 查询当前活期理财 USDC 持仓。"""
        resp = self._request(
            "GET",
            OFFICIAL_ENDPOINTS["earn_flexible_position"],
            params={"asset": "USDC", "size": 50},
            signed=True,
        ) or {}
        rows = resp.get("rows") or []
        total_amt = Decimal("0")
        product_id = "USDC001"
        can_redeem = True
        for row in rows:
            if str(row.get("asset", "")).upper() == "USDC":
                total_amt += Decimal(str(row.get("totalAmount") or "0"))
                if row.get("productId"):
                    product_id = str(row["productId"])
                if row.get("canRedeem") is False:
                    can_redeem = False
        return {
            "total_amount": total_amt,
            "product_id": product_id,
            "can_redeem": can_redeem,
        }

    def subscribe_simple_earn_usdc(
        self,
        amount_usd: Decimal,
        product_id: str = "USDC001",
    ) -> Dict[str, Any]:
        """
        POST /sapi/v1/simple-earn/flexible/subscribe
        直接从资金钱包（sourceAccount=FUND）申购活期 USDC（0 手续费，无需划转权限）。
        """
        amt_q = Decimal(str(amount_usd)).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        if amt_q <= 0:
            raise ValueError(f"活期申购金额必须为正: {amount_usd}")
        return self._request(
            "POST",
            OFFICIAL_ENDPOINTS["earn_flexible_subscribe"],
            params={
                "productId": product_id,
                "amount": decimal_to_plain_str(amt_q),
                "autoSubscribe": "false",
                "sourceAccount": "FUND",
            },
            signed=True,
        )

    def redeem_simple_earn_usdc(
        self,
        amount_usd: Optional[Decimal] = None,
        product_id: str = "USDC001",
        redeem_all: bool = False,
    ) -> Dict[str, Any]:
        return self.redeem_simple_earn_flexible(
            amount=amount_usd,
            product_id=product_id,
            dest_account="FUND",
            redeem_all=redeem_all,
        )

    # --- 多稳定币通用 Simple Earn & Spot 限价 IOC 接口（供 earn_optimizer.py 使用） ---
    def get_simple_earn_product(self, asset: str) -> Optional[Dict[str, Any]]:
        """GET /sapi/v1/simple-earn/flexible/list?asset=<ASSET> — 查询任意稳定币活期产品与阶梯利率。"""
        sym = asset.upper()
        resp = self._request(
            "GET",
            OFFICIAL_ENDPOINTS["earn_flexible_list"],
            params={"asset": sym, "size": 20},
            signed=True,
        ) or {}
        for row in resp.get("rows") or []:
            if str(row.get("asset", "")).upper() == sym:
                base_apr = float(row.get("latestAnnualPercentageRate") or 0.0)
                tiers = row.get("tierAnnualPercentageRate") or {}
                top_tier_apr = max((float(v) for v in tiers.values()), default=0.0)
                return {
                    "asset": sym,
                    "product_id": str(row.get("productId") or f"{sym}001"),
                    "base_apr": base_apr,
                    "tier_apr": top_tier_apr,
                    "total_top_apr": base_apr + top_tier_apr,
                    "tiers": dict(tiers),
                    "can_purchase": bool(row.get("canPurchase", False)),
                    "can_redeem": bool(row.get("canRedeem", False)),
                    "is_sold_out": bool(row.get("isSoldOut", False)),
                    "min_purchase": Decimal(str(row.get("minPurchaseAmount") or "0.01")),
                }
        return None

    def get_simple_earn_positions(self, assets: Iterable[str]) -> Dict[str, Dict[str, Any]]:
        """批量查询指定白名单稳定币在 Simple Earn 活期中的真实持仓。"""
        wanted = {a.upper() for a in assets}
        out: Dict[str, Dict[str, Any]] = {
            a: {"total_amount": Decimal("0"), "product_id": f"{a}001", "can_redeem": True}
            for a in wanted
        }
        for sym in sorted(wanted):
            resp = self._request(
                "GET",
                OFFICIAL_ENDPOINTS["earn_flexible_position"],
                params={"asset": sym, "size": 50},
                signed=True,
            ) or {}
            total_amt = Decimal("0")
            pid = f"{sym}001"
            can_red = True
            for row in resp.get("rows") or []:
                if str(row.get("asset", "")).upper() == sym:
                    total_amt += Decimal(str(row.get("totalAmount") or "0"))
                    if row.get("productId"):
                        pid = str(row["productId"])
                    if row.get("canRedeem") is False:
                        can_red = False
            out[sym] = {"total_amount": total_amt, "product_id": pid, "can_redeem": can_red}
        return out

    def get_spot_asset_balances(self, assets: Iterable[str]) -> Dict[str, Dict[str, Decimal]]:
        """批量查询白名单稳定币在现货钱包（SPOT）中的可用/冻结余额。"""
        wanted = {a.upper() for a in assets}
        out: Dict[str, Dict[str, Decimal]] = {
            a: {"free": Decimal("0"), "locked": Decimal("0"), "total": Decimal("0")} for a in wanted
        }
        for sym in sorted(wanted):
            rows = self._request(
                "POST",
                OFFICIAL_ENDPOINTS["spot_wallet"],
                params={"asset": sym},
                signed=True,
            )
            if isinstance(rows, list):
                for r in rows:
                    if str(r.get("asset", "")).upper() == sym:
                        f = Decimal(str(r.get("free", "0")))
                        l = Decimal(str(r.get("locked", "0")))
                        out[sym] = {"free": f, "locked": l, "total": f + l}
                        break
        return out

    def get_funding_asset_balances(self, assets: Iterable[str]) -> Dict[str, Dict[str, Decimal]]:
        """批量查询白名单稳定币在资金钱包（FUND / CARD）中的可用/冻结余额。"""
        wanted = {a.upper() for a in assets}
        out: Dict[str, Dict[str, Decimal]] = {
            a: {"free": Decimal("0"), "locked": Decimal("0"), "freeze": Decimal("0"), "total": Decimal("0")}
            for a in wanted
        }
        for sym in sorted(wanted):
            rows = self._request(
                "POST",
                OFFICIAL_ENDPOINTS["funding_wallet"],
                params={"asset": sym},
                signed=True,
            )
            if isinstance(rows, list):
                for r in rows:
                    if str(r.get("asset", "")).upper() == sym:
                        f = Decimal(str(r.get("free", "0")))
                        l = Decimal(str(r.get("locked", "0")))
                        fr = Decimal(str(r.get("freeze", "0")))
                        out[sym] = {"free": f, "locked": l, "freeze": fr, "total": f + l + fr}
                        break
        return out

    def subscribe_simple_earn_flexible(
        self,
        amount: Decimal,
        product_id: str,
        source_account: str = "FUND",
    ) -> Dict[str, Any]:
        """POST /sapi/v1/simple-earn/flexible/subscribe — 支持 sourceAccount=FUND 或 SPOT。"""
        src = source_account.upper()
        if src not in {"FUND", "SPOT", "ALL"}:
            raise ValueError(f"非法 sourceAccount={source_account}")
        amt_q = Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        if amt_q <= 0:
            raise ValueError(f"活期申购金额必须为正: {amount}")
        return self._request(
            "POST",
            OFFICIAL_ENDPOINTS["earn_flexible_subscribe"],
            params={
                "productId": product_id,
                "amount": decimal_to_plain_str(amt_q),
                "autoSubscribe": "false",
                "sourceAccount": src,
            },
            signed=True,
        )

    def redeem_simple_earn_flexible(
        self,
        amount: Optional[Decimal],
        product_id: str,
        dest_account: str = "FUND",
        redeem_all: bool = False,
    ) -> Dict[str, Any]:
        """POST /sapi/v1/simple-earn/flexible/redeem — 支持 destAccount=FUND 或 SPOT。"""
        dst = dest_account.upper()
        if dst not in {"FUND", "SPOT"}:
            raise ValueError(f"非法 destAccount={dest_account}")
        params: Dict[str, Any] = {
            "productId": product_id,
            "destAccount": dst,
        }
        if redeem_all:
            params["redeemAll"] = "true"
        else:
            if amount is None:
                raise ValueError("非全额赎回必须提供 amount")
            # 使用 ROUND_DOWN，绝不向上取整越过实际可用活期余额
            amt_q = Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
            if amt_q <= 0:
                raise ValueError(f"活期赎回金额必须为正: {amount}")
            params["amount"] = decimal_to_plain_str(amt_q)
        return self._request(
            "POST",
            OFFICIAL_ENDPOINTS["earn_flexible_redeem"],
            params=params,
            signed=True,
        )

    def get_spot_exchange_filters(self, symbols: Iterable[str]) -> Dict[str, Dict[str, Any]]:
        """GET /api/v3/exchangeInfo — 拉取现货稳定币对精确 stepSize / tickSize / minNotional。"""
        import json as _json

        sym_list = sorted({s.upper() for s in symbols})
        if not sym_list:
            return {}
        resp = self._request(
            "GET",
            OFFICIAL_ENDPOINTS["spot_exchange_info"],
            params={"symbols": _json.dumps(sym_list, separators=(",", ":"))},
            signed=False,
            require_api_key=False,
        ) or {}
        out: Dict[str, Dict[str, Any]] = {}
        for item in resp.get("symbols") or []:
            s = str(item.get("symbol", "")).upper()
            flts = {f["filterType"]: f for f in item.get("filters") or []}
            lot = flts.get("LOT_SIZE", {})
            px = flts.get("PRICE_FILTER", {})
            notional = flts.get("NOTIONAL", flts.get("MIN_NOTIONAL", {}))
            out[s] = {
                "symbol": s,
                "base_asset": str(item.get("baseAsset", "")).upper(),
                "quote_asset": str(item.get("quoteAsset", "")).upper(),
                "status": str(item.get("status", "")).upper(),
                "step_size": str(lot.get("stepSize") or "1"),
                "min_qty": Decimal(str(lot.get("minQty") or "1")),
                "max_qty": Decimal(str(lot.get("maxQty") or "100000000")),
                "tick_size": str(px.get("tickSize") or "0.0001"),
                "min_notional": Decimal(str(notional.get("minNotional") or "5")),
            }
        return out

    def get_spot_book_ticker(self, symbol: str) -> Dict[str, Any]:
        """GET /api/v3/ticker/bookTicker — 返回实时买一/卖一及点差。"""
        data = self._request(
            "GET",
            OFFICIAL_ENDPOINTS["spot_book_ticker"],
            params={"symbol": symbol.upper()},
            signed=False,
            require_api_key=False,
        ) or {}
        bid = Decimal(str(data.get("bidPrice") or "0"))
        ask = Decimal(str(data.get("askPrice") or "0"))
        if bid <= 0 or ask <= 0 or ask < bid:
            raise RuntimeError(f"现货 {symbol} 盘口异常: bid={bid}, ask={ask}")
        mid = (bid + ask) / Decimal("2")
        spread = float((ask - bid) / mid)
        return {"symbol": symbol.upper(), "bid": bid, "ask": ask, "mid": mid, "spread": spread}

    def place_spot_limit_ioc(
        self,
        symbol: str,
        side: str,
        quantity_str: str,
        price_str: str,
        client_order_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        POST /api/v3/order — 仅发 LIMIT + IOC（立即成交否则撤销，绝不在现货留滞留挂单！）。
        """
        side_up = side.upper()
        if side_up not in {"BUY", "SELL"}:
            raise ValueError(f"非法方向 side={side}")
        cid = client_order_id or f"eo_{uuid.uuid4().hex[:28]}"
        return self._request(
            "POST",
            OFFICIAL_ENDPOINTS["spot_order"],
            params={
                "symbol": symbol.upper(),
                "side": side_up,
                "type": "LIMIT",
                "timeInForce": "IOC",
                "quantity": quantity_str,
                "price": price_str,
                "newClientOrderId": cid,
                "newOrderRespType": "FULL",
            },
            signed=True,
        )

    def get_spot_order(
        self,
        symbol: str,
        order_id: Optional[int] = None,
        orig_client_order_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        params: Dict[str, Any] = {"symbol": symbol.upper()}
        if order_id is not None:
            params["orderId"] = order_id
        elif orig_client_order_id:
            params["origClientOrderId"] = orig_client_order_id
        else:
            raise ValueError("查单必须提供 order_id 或 orig_client_order_id")
        return self._request("GET", OFFICIAL_ENDPOINTS["spot_order"], params=params, signed=True)

    def get_open_orders(self) -> List[Dict[str, Any]]:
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
        if data is None:
            return {"total": 0, "page": current, "size": size, "rows": []}
        if not isinstance(data, dict):
            raise HoldingsReconstructionError(f"trade/history 返回异常结构: {type(data)}")
        return data

    def _fetch_cursor_paginated_strict(
        self,
        endpoint: str,
        endpoint_name: str,
        id_keys: Tuple[str, ...],
        time_keys: Tuple[str, ...],
        limit: int = 100,
        max_pages: int = 50,
    ) -> List[Dict[str, Any]]:
        """
        严格游标分页器：
        - 只有当返回条数 < limit（明确到达末页）时才正常结束；
        - 满页耗尽 max_pages、满页却无游标、或游标不推进导致重复满页一律抛出 HoldingsReconstructionError！
        """
        all_rows: List[Dict[str, Any]] = []
        last_time: Optional[int] = None
        last_id: Optional[str] = None
        seen_ids: set[str] = set()
        prev_cursor: Optional[Tuple[Optional[int], Optional[str]]] = None

        for page_idx in range(1, max_pages + 1):
            params: Dict[str, Any] = {"limit": int(limit)}
            if last_time is not None:
                params["lastTime"] = last_time
            if last_id is not None:
                params["lastId"] = last_id

            resp = self._request("GET", endpoint, params=params, signed=True)
            rows = _extract_list_rows(resp, endpoint_name)
            if not rows:
                return all_rows

            new_count = 0
            for r in rows:
                rid_val = _first_present(r, id_keys)
                rid = str(rid_val) if rid_val is not None else ""
                if rid and rid in seen_ids:
                    continue
                if rid:
                    seen_ids.add(rid)
                all_rows.append(r)
                new_count += 1

            # 明确未满一页 -> 已达末页，完整返回
            if len(rows) < limit:
                return all_rows

            # 满页却 0 新增 -> 服务端重复返回同一页，拒绝静默截断
            if new_count == 0:
                raise HoldingsReconstructionError(
                    f"{endpoint_name} 第 {page_idx} 页满页重复且无新增记录，分页游标未推进，拒绝使用残缺历史！"
                )

            if page_idx >= max_pages:
                raise HoldingsReconstructionError(
                    f"{endpoint_name} 达到分页上限 max_pages={max_pages} 且末页仍满页，历史可能被截断，拒绝使用残缺历史！"
                )

            tail = rows[-1]
            next_time = _first_present(tail, time_keys)
            next_id_val = _first_present(tail, id_keys)
            next_id = str(next_id_val) if next_id_val is not None else None
            next_cursor = (int(next_time) if next_time is not None else None, next_id)

            if next_cursor == (None, None) or next_cursor == prev_cursor:
                raise HoldingsReconstructionError(
                    f"{endpoint_name} 第 {page_idx} 页满页但缺少有效游标或游标未推进 ({next_cursor})，拒绝静默截断！"
                )
            prev_cursor = next_cursor
            last_time, last_id = next_cursor

        raise HoldingsReconstructionError(f"{endpoint_name} 分页循环异常退出")

    def get_all_corp_actions(self, limit: int = 100, max_pages: int = 50) -> List[Dict[str, Any]]:
        return self._fetch_cursor_paginated_strict(
            endpoint=OFFICIAL_ENDPOINTS["corp_action_history"],
            endpoint_name="corp-action/history",
            id_keys=("id", "recordId", "corpActionId"),
            time_keys=("createTime", "time", "executionTime", "updatedAt"),
            limit=limit,
            max_pages=max_pages,
        )

    def get_all_tokenized_history(self, limit: int = 100, max_pages: int = 50) -> List[Dict[str, Any]]:
        return self._fetch_cursor_paginated_strict(
            endpoint=OFFICIAL_ENDPOINTS["tokenized_history"],
            endpoint_name="tokenized/history",
            id_keys=("issuerRequestId", "id", "requestId"),
            time_keys=("createTime", "createdAt", "time", "updatedAt"),
            limit=limit,
            max_pages=max_pages,
        )

    def reconstruct_equity_positions_detailed(
        self,
        start_time_ms: int = 0,
        target_symbols: Optional[Iterable[str]] = None,
    ) -> Dict[str, Dict[str, Any]]:
        """
        严格重建当前美股持仓、持仓均价与当前持仓周期起点（buy_date_et）。
        """
        target_set = {s.upper() for s in target_symbols} if target_symbols else None
        end_ms = int(time.time() * 1000)

        # --- Step 1: 严格分页拉取全部 trade/history ---
        seen_exec_ids: Dict[str, dict] = {}
        trade_events: List[dict] = []
        page = 1
        size = 100
        expected_total: Optional[int] = None

        while True:
            resp = self.get_trade_history_page(
                start_time_ms=start_time_ms,
                end_time_ms=end_ms,
                current=page,
                size=size,
            )
            total_val = resp.get("total")
            if total_val is None:
                # 兼容新账号首次调用返回 {}
                if not resp:
                    expected_total = 0
                    break
                raise HoldingsReconstructionError(f"trade/history 第 {page} 页缺少 total 字段")
            total_int = int(total_val)

            rows_raw = resp.get("rows")
            if total_int == 0 and (rows_raw is None or rows_raw == []):
                expected_total = 0
                break
            if not isinstance(rows_raw, list):
                raise HoldingsReconstructionError(f"trade/history 第 {page} 页 rows 字段格式错误: {type(rows_raw)}")

            resp_page = resp.get("page")
            if resp_page is not None and int(resp_page) != page:
                raise HoldingsReconstructionError(
                    f"trade/history 分页错位：请求第 {page} 页，返回第 {resp_page} 页"
                )

            if expected_total is None:
                expected_total = total_int
            elif total_int != expected_total:
                raise HoldingsReconstructionError(
                    f"trade/history 分页期间 total 发生变化 ({expected_total} -> {total_int})，拒绝使用非原子快照"
                )

            if not rows_raw:
                raise HoldingsReconstructionError(
                    f"trade/history 分页异常截断：声明 total={expected_total}，第 {page} 页为空，仅拉到 {len(trade_events)} 条"
                )

            for row in rows_raw:
                exec_id_val = _first_present(row, ("executionId", "id", "tradeId"))
                exec_id = str(exec_id_val) if exec_id_val is not None else ""
                sym = str(row.get("symbol", "")).upper()
                side = str(row.get("side", "")).upper()
                qty_val = _first_present(row, ("qty", "quantity"))
                px_val = _first_present(row, ("price", "execPrice"))
                ts_val = _first_present(row, ("executionAt", "time", "createdAt"))

                qty = Decimal(str(qty_val if qty_val is not None else "0"))
                price = Decimal(str(px_val if px_val is not None else "0"))
                ts = int(ts_val if ts_val is not None else 0)

                if not sym or side not in {"BUY", "SELL"} or qty <= 0:
                    raise HoldingsReconstructionError(f"trade/history 存在非法成交记录: {row}")

                if exec_id:
                    if exec_id in seen_exec_ids:
                        if seen_exec_ids[exec_id] != row:
                            raise HoldingsReconstructionError(f"trade/history 存在冲突的重复 executionId={exec_id}")
                        continue
                    seen_exec_ids[exec_id] = row

                trade_events.append(
                    {
                        "ts": ts,
                        "order": 0 if side == "BUY" else 1,
                        "seq": len(trade_events),
                        "kind": "TRADE",
                        "symbol": sym,
                        "delta_qty": qty if side == "BUY" else -qty,
                        "price": price,
                    }
                )

            if page * size >= expected_total:
                break
            if len(rows_raw) < size:
                raise HoldingsReconstructionError(
                    f"trade/history 分页提前短页截断：声明 total={expected_total}，第 {page} 页仅 {len(rows_raw)} 条"
                )
            page += 1

        # 无论是否含 executionId，均严格核验实际条数 == total
        if expected_total is not None and len(trade_events) != expected_total:
            raise HoldingsReconstructionError(
                f"trade/history 实际有效记录数 ({len(trade_events)}) 与声明 total ({expected_total}) 不一致，拒绝使用不完整持仓！"
            )

        events: List[dict] = list(trade_events)

        # --- Step 2: 严格白名单解析公司行动记录（先过滤现金分红与池外标的，再检查状态，避免待派发股息阻塞止损！） ---
        corp_rows = self.get_all_corp_actions()
        cash_assets = {"USDC", "USD", "USDT"}
        for cr in corp_rows:
            asset = str(_first_present(cr, ("asset", "symbol")) or "").upper()
            ctype = str(_first_present(cr, ("type", "corpActionType", "actionType")) or "").upper()

            # 1) 优先跳过现金分红与池外标的（不改变策略标的股数，待派发状态也不应阻塞止损！）
            is_cash_div = (
                (asset in cash_assets)
                or ("CASH" in ctype)
                or (("DIVIDEND" in ctype) and ("STOCK" not in ctype) and ("SHARE" not in ctype))
            )
            if not asset or is_cash_div:
                continue
            if target_set is not None and asset not in target_set:
                continue

            status_val = _first_present(cr, ("status", "state"))
            if status_val is not None and str(status_val).upper() not in {"S", "SUCCESS", "COMPLETED", "SETTLED", "DONE"}:
                if str(status_val).upper() in {"P", "PENDING", "PROCESSING", "IN_PROGRESS"}:
                    raise HoldingsReconstructionError(f"池内标的 {asset} 存在处理中的股数公司行动记录，暂不允许下单: {cr}")
                continue

            # 2) 仅允许明确白名单的股数公司行动，且必须具备明确的带符号增量字段（绝不盲取 amount）
            share_action_types = {"SPLIT", "STOCK_SPLIT", "FORWARD_SPLIT", "REVERSE_SPLIT", "STOCK_DIVIDEND", "SHARE_DIVIDEND"}
            if ctype not in share_action_types:
                raise HoldingsReconstructionError(
                    f"检测到标的 {asset} 存在未支持自动解析的公司行动 type={ctype!r}，请人工核对持仓: {cr}"
                )

            raw_delta = _first_present(cr, ("deltaQty", "qtyDelta", "quantity", "qty"))
            if raw_delta is None:
                raise HoldingsReconstructionError(
                    f"标的 {asset} 公司行动 {ctype} 缺少明确股数增量字段(deltaQty/qty)，请人工核对: {cr}"
                )
            delta_d = Decimal(str(raw_delta))
            direction = str(_first_present(cr, ("direction", "side")) or "").upper()
            if ctype == "REVERSE_SPLIT":
                if delta_d > 0 and direction in {"OUT", "DEBIT", "MINUS", "SELL"}:
                    delta_d = -delta_d
                elif delta_d > 0:
                    raise HoldingsReconstructionError(
                        f"标的 {asset} 合股记录 REVERSE_SPLIT 给出正数 {delta_d} 且无明确扣减方向，为防算反强制人工核对: {cr}"
                    )
            else:
                if direction in {"OUT", "DEBIT", "MINUS", "SELL"} and delta_d > 0:
                    delta_d = -delta_d

            ts_val = _first_present(cr, ("createTime", "time", "executionTime"))
            ts = int(ts_val if ts_val is not None else 0)
            if delta_d != 0:
                events.append(
                    {
                        "ts": ts,
                        "order": 0 if delta_d > 0 else 1,
                        "seq": len(events),
                        "kind": "CORP_ACTION",
                        "symbol": asset,
                        "delta_qty": delta_d,
                        "price": Decimal("0"),
                    }
                )

        # --- Step 3: 合并代币化 MINT / REDEEM 记录 ---
        tok_rows = self.get_all_tokenized_history()
        inflight_tok = {"P", "PENDING", "PROCESSING", "IN_PROGRESS"}
        for tr in tok_rows:
            sym = str(_first_present(tr, ("underlyingAsset", "symbol")) or "").upper()
            if not sym or (target_set is not None and sym not in target_set):
                continue
            st_str = str(_first_present(tr, ("status", "state")) or "").upper()
            if st_str in inflight_tok:
                raise HoldingsReconstructionError(f"标的 {sym} 存在处理中({st_str})的代币化转换单，持仓处于中间态！")
            if st_str not in {"S", "SUCCESS", "COMPLETED"}:
                continue
            conv_type = str(_first_present(tr, ("convertType", "type")) or "").upper()
            raw_q = _first_present(tr, ("underlyingQty", "quantity", "qty", "amount"))
            if raw_q is None or conv_type not in {"MINT", "REDEEM"}:
                raise HoldingsReconstructionError(f"无法解析标的 {sym} 的代币化转换记录: {tr}")
            q_d = Decimal(str(raw_q))
            delta_d = -q_d if conv_type == "MINT" else q_d
            ts_val = _first_present(tr, ("createTime", "createdAt", "time"))
            ts = int(ts_val if ts_val is not None else 0)
            events.append(
                {
                    "ts": ts,
                    "order": 0 if delta_d > 0 else 1,
                    "seq": len(events),
                    "kind": f"TOKENIZED_{conv_type}",
                    "symbol": sym,
                    "delta_qty": delta_d,
                    "price": Decimal("0"),
                }
            )

        # --- Step 4: 按时间顺序重放，精确维护股数、总成本与当前有效持仓周期起点 ---
        events.sort(key=lambda e: (e["ts"], e["order"], e["seq"]))
        qty_map: Dict[str, Decimal] = {}
        cost_map: Dict[str, Decimal] = {}
        last_px_map: Dict[str, Decimal] = {}
        cycle_start_map: Dict[str, Optional[int]] = {}
        dust_usd_d = Decimal(str(DUST_POSITION_USD))

        for ev in events:
            sym = ev["symbol"]
            if target_set is not None and sym not in target_set:
                continue
            dq: Decimal = ev["delta_qty"]
            ev_px: Decimal = ev["price"]
            if ev_px > 0:
                last_px_map[sym] = ev_px
            ref_px = last_px_map.get(sym, Decimal("0"))

            prev_q = qty_map.get(sym, Decimal("0"))
            prev_c = cost_map.get(sym, Decimal("0"))
            was_effective = prev_q > Decimal("1e-9") and (ref_px == 0 or prev_q * ref_px >= dust_usd_d)
            new_q = prev_q + dq

            if new_q < Decimal("-1e-7"):
                raise HoldingsReconstructionError(
                    f"标的 {sym} 历史持仓重放出现负仓位 ({new_q})，可能存在未计入的外部划转或公司行动，请人工核对！"
                )

            if dq > 0:
                if (not was_effective) or (cycle_start_map.get(sym) is None):
                    cycle_start_map[sym] = ev["ts"]
                if ev["kind"] == "TRADE":
                    cost_map[sym] = prev_c + dq * ev_px
                else:
                    # 拆股/送股总成本不变
                    cost_map[sym] = prev_c
                qty_map[sym] = new_q
            else:
                if new_q <= Decimal("1e-9"):
                    qty_map[sym] = Decimal("0")
                    cost_map[sym] = Decimal("0")
                    cycle_start_map[sym] = None
                else:
                    qty_map[sym] = new_q
                    if ev["kind"] == "CORP_ACTION":
                        # 合股减股保留总成本不变（均价自然按合股比例抬升）
                        cost_map[sym] = prev_c
                    else:
                        ratio = new_q / prev_q if prev_q > 0 else Decimal("0")
                        cost_map[sym] = prev_c * ratio
                        # 卖出后若仅剩不可交易微尘 (<$5)，关闭当前持仓周期，防止下轮买入继承旧 buy_date！
                        if ref_px > 0 and (new_q * ref_px) < dust_usd_d:
                            cycle_start_map[sym] = None

        result: Dict[str, Dict[str, Any]] = {}
        for sym, q in qty_map.items():
            if q > Decimal("1e-9"):
                c_ms = cycle_start_map.get(sym)
                buy_dt_et = (
                    datetime.fromtimestamp(c_ms / 1000.0, tz=ET_TZ).strftime("%Y-%m-%d")
                    if c_ms and c_ms > 0
                    else None
                )
                avg_c = float(cost_map.get(sym, Decimal("0")) / q) if cost_map.get(sym, Decimal("0")) > 0 else None
                result[sym] = {
                    "shares": q,
                    "buy_date_et": buy_dt_et,
                    "avg_cost": round(avg_c, 4) if avg_c is not None else None,
                }
        return result

    def reconstruct_equity_holdings(
        self,
        start_time_ms: int = 0,
        target_symbols: Optional[Iterable[str]] = None,
    ) -> Dict[str, Decimal]:
        detailed = self.reconstruct_equity_positions_detailed(
            start_time_ms=start_time_ms, target_symbols=target_symbols
        )
        return {s: info["shares"] for s, info in detailed.items()}

    # -------------------------------------------------------------------------
    # 三、下单与订单状态查询（仅封装 LIMIT 限价单）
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
        side_up = side.upper()
        if side_up not in {"BUY", "SELL"}:
            raise ValueError(f"非法方向 side={side}")
        cid = client_order_id or f"v2_{uuid.uuid4().hex}"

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
        if side_up == "BUY" and wallet_type:
            params["walletType"] = wallet_type.upper()

        return self._request("POST", OFFICIAL_ENDPOINTS["order_place"], params=params, signed=True)

    def get_order_detail(
        self,
        order_id: Optional[str] = None,
        client_order_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not order_id and not client_order_id:
            raise ValueError("查询订单详情必须提供 order_id 或 client_order_id")
        # 优先使用 orderId，无 orderId 时再用 clientOrderId
        params: Dict[str, Any] = {"orderId": order_id} if order_id else {"clientOrderId": client_order_id}
        return self._request("GET", OFFICIAL_ENDPOINTS["order_detail"], params=params, signed=True)

    def cancel_order(self, order_id: str) -> Dict[str, Any]:
        return self._request(
            "POST",
            OFFICIAL_ENDPOINTS["order_cancel"],
            params={"orderId": order_id},
            signed=True,
        )
