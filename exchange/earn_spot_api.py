"""Funding/spot wallets, Simple Earn and spot IOC orders."""

from __future__ import annotations

import uuid
from decimal import Decimal, ROUND_DOWN
from typing import Any, Dict, Iterable, Optional

from exchange.http_base import OFFICIAL_ENDPOINTS, decimal_to_plain_str


class EarnSpotApiMixin:
    """Wallet, Simple Earn and spot APIs using the shared transport."""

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

    def get_trading_usdc_balance(self, wallet_type: str = "MAIN") -> Dict[str, Decimal]:
        """按配置的交易钱包口径读取可用与总 USDC：MAIN=现货钱包(推荐，与活期闭环)，CARD=资金钱包。"""
        if str(wallet_type).upper() == "MAIN":
            return self.get_spot_usdc_balance()
        return self.get_funding_usdc_balance()

    def transfer_funding_to_spot(self, asset: str, amount: Decimal) -> Dict[str, Any]:
        """POST /sapi/v1/asset/transfer (type=FUNDING_MAIN) — 将资金钱包分红/闲置稳定币零手续费划转至现货钱包。"""
        amt_q = Decimal(str(amount)).quantize(Decimal("0.00000001"), rounding=ROUND_DOWN)
        if amt_q <= 0:
            raise ValueError(f"划转金额必须为正: {amount}")
        return self._request(
            "POST",
            OFFICIAL_ENDPOINTS["universal_transfer"],
            params={
                "type": "FUNDING_MAIN",
                "asset": asset.upper(),
                "amount": decimal_to_plain_str(amt_q),
            },
            signed=True,
        )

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
        从现货钱包（sourceAccount=SPOT，币安 Simple Earn API 唯一支持口径）申购活期 USDC（0 手续费）。
        """
        return self.subscribe_simple_earn_flexible(
            amount=amount_usd,
            product_id=product_id,
            source_account="SPOT",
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
            dest_account="SPOT",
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
        source_account: str = "SPOT",
    ) -> Dict[str, Any]:
        """POST /sapi/v1/simple-earn/flexible/subscribe — 币安实盘仅接受 sourceAccount=SPOT。"""
        src = source_account.upper()
        if src not in {"SPOT", "FUND", "ALL"}:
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
        dest_account: str = "SPOT",
        redeem_all: bool = False,
    ) -> Dict[str, Any]:
        """POST /sapi/v1/simple-earn/flexible/redeem — 币安实盘仅接受 destAccount=SPOT。"""
        dst = dest_account.upper()
        if dst not in {"SPOT", "FUND"}:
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

