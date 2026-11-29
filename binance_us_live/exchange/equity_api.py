"""Equity market data, strict position reconstruction and orders."""

from __future__ import annotations

import time
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo

from exchange.http_base import OFFICIAL_ENDPOINTS
from settings import DUST_POSITION_USD

ET_TZ = ZoneInfo("America/New_York")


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


class EquityApiMixin:
    """Equity APIs using the shared transport."""

    # -------------------------------------------------------------------------
    # 一、连通性与市场规则 / 实时报价（只读）
    # -------------------------------------------------------------------------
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

