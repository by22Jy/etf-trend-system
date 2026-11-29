"""稳定币现货路由、执行盘口校验、CID 对账与钱包桥接。"""

from __future__ import annotations

import hashlib
import math
import time
import uuid
from datetime import datetime
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from binance_client import BinanceAPIError, BinanceStocksClient, align_quantity_to_step, decimal_to_plain_str
from common.store import EARN_STATE_FILE, LOCAL_TZ, atomic_write_json, read_json_safe
from common.wallet import wait_for_balance
from settings import RuntimeSettings
from . import RESET, YELLOW

STABLE_SWAP_ROUTES: Dict[Tuple[str, str], List[Tuple[str, str]]] = {
    ("USDC", "USDT"): [("USDCUSDT", "SELL")],
    ("USDT", "USDC"): [("USDCUSDT", "BUY")],
    ("USDC", "U"): [("UUSDC", "BUY")],
    ("U", "USDC"): [("UUSDC", "SELL")],
    ("USDC", "USD1"): [("USD1USDC", "BUY")],
    ("USD1", "USDC"): [("USD1USDC", "SELL")],
    ("USDC", "RLUSD"): [("USDCUSDT", "SELL"), ("RLUSDUSDT", "BUY")],
    ("RLUSD", "USDC"): [("RLUSDUSDT", "SELL"), ("USDCUSDT", "BUY")],
    ("USDT", "U"): [("UUSDT", "BUY")],
    ("U", "USDT"): [("UUSDT", "SELL")],
    ("USDT", "USD1"): [("USD1USDT", "BUY")],
    ("USD1", "USDT"): [("USD1USDT", "SELL")],
    ("USDT", "RLUSD"): [("RLUSDUSDT", "BUY")],
    ("RLUSD", "USDT"): [("RLUSDUSDT", "SELL")],
}

PEG_REF_PAIRS: Dict[str, List[Tuple[str, str]]] = {
    "USDT": [("USDCUSDT", "INV")],
    "U": [("UUSDC", "DIRECT")],
    "USD1": [("USD1USDC", "DIRECT")],
    "RLUSD": [("RLUSDUSDT", "DIRECT"), ("USDCUSDT", "INV")],
}

SIMPLE_EARN_PACE_SEC: float = 3.2  # 限频间隔（到账确认另用余额轮询！）


def _save_earn_state(st_obj: dict, path: Optional[Path] = None) -> None:
    st_obj["updated_at"] = datetime.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S")
    atomic_write_json(path or EARN_STATE_FILE, st_obj)


def _load_earn_state(path: Optional[Path] = None) -> dict:
    state = read_json_safe(path or EARN_STATE_FILE)
    state.setdefault("pending_spot_orders", {})
    return state


def _wait_for_balance(
    fetch_fn: Callable[[], Decimal],
    expected_min: Decimal,
    timeout_sec: float = 15.0,
    poll_interval: float = 2.0,
) -> Decimal:
    return wait_for_balance(fetch_fn, expected_min, timeout_sec, poll_interval, sleep_fn=time.sleep)


TERMINAL_SPOT_STATUSES = {"FILLED", "CANCELED", "EXPIRED", "REJECTED", "NOT_FOUND"}


def get_swap_route(from_asset: str, to_asset: str) -> List[Tuple[str, str]]:
    a, b = from_asset.upper(), to_asset.upper()
    if a == b:
        return []
    if (a, b) in STABLE_SWAP_ROUTES:
        return STABLE_SWAP_ROUTES[(a, b)]
    if (a, "USDC") in STABLE_SWAP_ROUTES and ("USDC", b) in STABLE_SWAP_ROUTES:
        return STABLE_SWAP_ROUTES[(a, "USDC")] + STABLE_SWAP_ROUTES[("USDC", b)]
    raise ValueError(f"未配置从 {a} 到 {b} 的 0 费率稳定币现货路由")


def fetch_all_pegs_to_usdc(
    client: BinanceStocksClient,
    assets: Tuple[str, ...] | List[str],
    pre_fetched_tickers: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Tuple[Dict[str, Optional[float]], Dict[str, Dict[str, Any]]]:
    needed_pairs: set[str] = set()
    for a in assets:
        for sym, _ in PEG_REF_PAIRS.get(a.upper(), []):
            needed_pairs.add(sym)

    tickers: Dict[str, Dict[str, Any]] = dict(pre_fetched_tickers or {})
    for sym in sorted(needed_pairs):
        if sym in tickers:
            continue
        try:
            tickers[sym] = client.get_spot_book_ticker(sym)
        except Exception:
            pass

    pegs: Dict[str, Optional[float]] = {"USDC": 1.0}
    for a in assets:
        au = a.upper()
        if au == "USDC":
            continue
        legs = PEG_REF_PAIRS.get(au)
        if not legs:
            pegs[au] = None
            continue
        val = Decimal("1")
        ok = True
        for sym, mode in legs:
            tk = tickers.get(sym)
            if not tk or tk["mid"] <= 0:
                ok = False
                break
            val = (val * tk["mid"]) if mode == "DIRECT" else (val / tk["mid"])
        pegs[au] = round(float(val), 6) if ok else None

    return pegs, tickers


def _align_price_to_tick(raw_px: Decimal, tick_size: str, side: str) -> str:
    tick_d = Decimal(str(tick_size))
    rounding = ROUND_UP if side.upper() == "BUY" else ROUND_DOWN
    q = (raw_px / tick_d).to_integral_value(rounding=rounding) * tick_d
    return decimal_to_plain_str(q)


def _assert_live_peg_safe(
    client: BinanceStocksClient,
    from_asset: str,
    to_asset: str,
    settings: RuntimeSettings,
    pre_fetched_tickers: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Optional[float]]:
    """每一跳现货下单前复用同一份执行盘口行情实时重算买卖双向对 USDC 锚定汇率，防止行情突跌绕过脱锚熔断！"""
    check_list = [a for a in {from_asset.upper(), to_asset.upper()} if a != "USDC"]
    pegs, _ = fetch_all_pegs_to_usdc(client, check_list, pre_fetched_tickers=pre_fetched_tickers)
    if from_asset.upper() != "USDC":
        p_from = pegs.get(from_asset.upper())
        if p_from is None or abs(p_from - 1.0) > settings.earn_max_sell_depeg_pct:
            raise RuntimeError(
                f"[执行前脱锚熔断] 卖出币 {from_asset} 最新对 USDC 汇率 {p_from} 偏离超 ±{settings.earn_max_sell_depeg_pct*100:.2f}%，拒绝割肉卖出！"
            )
    if to_asset.upper() != "USDC":
        p_to = pegs.get(to_asset.upper())
        if p_to is None or abs(p_to - 1.0) > settings.earn_max_buy_depeg_pct:
            raise RuntimeError(
                f"[执行前脱锚熔断] 买入币 {to_asset} 最新对 USDC 汇率 {p_to} 偏离超 ±{settings.earn_max_buy_depeg_pct*100:.2f}%，拒绝接刀换入！"
            )
    return pegs


def _validate_and_price_hop(
    client: BinanceStocksClient,
    cur_asset: str,
    next_asset: str,
    sym: str,
    side: str,
    flt: Dict[str, Any],
    settings: RuntimeSettings,
) -> Tuple[Dict[str, Any], Decimal, str]:
    """
    单一执行盘口原子校验 + 双向脱锚边界限价计算：
    1) 只拉取一次 sym 执行盘口 tk，并直接喂给 _assert_live_peg_safe（消除校验盘口与下单盘口二次拉取竞态）；
    2) 严格校核 tk['bid'] 与 tk['ask'] 均落在精确双向锚定区间 [band_lo, band_hi] 内，杜绝 0.94 接刀或 1.06 异常成交；
    3) 将 ±0.05% IOC 激进限价钳制并按 tick_size 对齐至 [band_lo, band_hi] 内后二次复核。
    """
    tk = client.get_spot_book_ticker(sym)
    pegs = _assert_live_peg_safe(client, cur_asset, next_asset, settings, pre_fetched_tickers={sym: tk})

    if tk["spread"] > settings.earn_max_swap_spread_pct:
        raise RuntimeError(
            f"现货 {sym} 买卖点差 {tk['spread']*100:.3f}% 超过上限 {settings.earn_max_swap_spread_pct*100:.2f}%，暂停换币！"
        )

    base_a = str(flt["base_asset"]).upper()
    quote_a = str(flt["quote_asset"]).upper()
    buy_tol = Decimal(str(settings.earn_max_buy_depeg_pct))
    sell_tol = Decimal(str(settings.earn_max_sell_depeg_pct))

    if quote_a == "USDC":
        tol = buy_tol if side == "BUY" else sell_tol
        band_lo = Decimal("1") - tol
        band_hi = Decimal("1") + tol
    elif base_a == "USDC":
        # 交易对价格 = 1 / (quote 对 USDC 汇率)：BUY 表示卖出 quote 买 USDC，SELL 表示卖出 USDC 买 quote
        tol = sell_tol if side == "BUY" else buy_tol
        band_lo = Decimal("1") / (Decimal("1") + tol)
        band_hi = Decimal("1") / (Decimal("1") - tol)
    else:
        p_quote = pegs.get(quote_a)
        if p_quote is None or p_quote <= 0:
            raise RuntimeError(f"[执行盘口脱锚熔断] 无法确认计价币 {quote_a} 对 USDC 汇率，拒绝下单 {sym}")
        p_q = Decimal(str(p_quote))
        tol = buy_tol if side == "BUY" else sell_tol
        band_lo = (Decimal("1") - tol) / p_q
        band_hi = (Decimal("1") + tol) / p_q

    if tk["bid"] < band_lo or tk["bid"] > band_hi or tk["ask"] < band_lo or tk["ask"] > band_hi:
        raise RuntimeError(
            f"[执行盘口脱锚熔断] {sym} {side} 实时盘口 bid={tk['bid']}/ask={tk['ask']} 越出双向保护区间 "
            f"[{band_lo:.6f}, {band_hi:.6f}]，严禁成交！"
        )

    raw_lim = (tk["ask"] * Decimal("1.0005")) if side == "BUY" else (tk["bid"] * Decimal("0.9995"))
    clamped_lim = min(max(raw_lim, band_lo), band_hi)
    lim_px_str = _align_price_to_tick(clamped_lim, flt["tick_size"], side)
    lim_px = Decimal(lim_px_str)
    # 若 tick 向上/向下取整刚好越界，退回区间的向内取整端
    if lim_px > band_hi:
        lim_px_str = _align_price_to_tick(band_hi, flt["tick_size"], "SELL")
        lim_px = Decimal(lim_px_str)
    elif lim_px < band_lo:
        lim_px_str = _align_price_to_tick(band_lo, flt["tick_size"], "BUY")
        lim_px = Decimal(lim_px_str)

    if lim_px < band_lo or lim_px > band_hi:
        raise RuntimeError(
            f"[执行限价越界熔断] {sym} {side} 对齐限价 {lim_px} 超出双向保护区间 [{band_lo:.6f}, {band_hi:.6f}]"
        )
    return tk, lim_px, lim_px_str


def reconcile_pending_spot_orders(
    client: BinanceStocksClient,
    settings: RuntimeSettings,
    run_id: str,
    mode_tag: str,
    is_live: bool,
) -> None:
    """
    启动/下单前强制对账 earn_state.json 中遗留的 SUBMITTING / UNKNOWN / 非终态现货订单：
    - 实盘模式：逐笔调用 get_spot_order(origClientOrderId) 确认最终态；-2013 标记为 NOT_FOUND；
      若仍查单失败或仍处于非终态，fail-closed 抛异常阻断一切后续资金动作，严防超额重复换汇！
    - 模拟模式：仅打印告警，不修改实盘状态。
    """
    from .jobs import append_earn_audit

    earn_state = _load_earn_state()
    pending = earn_state.get("pending_spot_orders") or {}
    unresolved = [
        (cid, rec)
        for cid, rec in pending.items()
        if str((rec or {}).get("status") or "").upper() not in TERMINAL_SPOT_STATUSES
    ]
    if not unresolved:
        # 清理过旧终态记录，只保留最近 50 条
        if len(pending) > 50:
            keys_to_keep = list(pending.keys())[-50:]
            earn_state["pending_spot_orders"] = {k: pending[k] for k in keys_to_keep}
            _save_earn_state(earn_state)
        return

    if not is_live:
        print(f"  {YELLOW}⚠️ [DRY-RUN 提醒] earn_state.json 中存在 {len(unresolved)} 笔历史未决现货订单（实盘运行前将强制查单对账）{RESET}")
        return

    print(f"  🔍 [现货对账] 发现 {len(unresolved)} 笔历史未决现货订单，正在逐笔向币安查单核实...")
    for cid, rec in unresolved:
        sym = str((rec or {}).get("symbol") or "").upper()
        if not sym:
            raise RuntimeError(f"历史未决现货订单缺少 symbol 字段 (cid={cid})，拒绝继续资金操作！")
        try:
            resp = client.get_spot_order(sym, orig_client_order_id=cid)
        except BinanceAPIError as exc:
            if exc.code == -2013:
                rec["status"] = "NOT_FOUND"
                _save_earn_state(earn_state)
                append_earn_audit(run_id, mode_tag, "RECONCILE_SPOT", "NOT_FOUND", f"cid={cid} sym={sym} 交易所无此单(-2013)")
                print(f"    ✅ [现货对账] cid={cid} ({sym}) 确认未落地 (-2013 -> NOT_FOUND)")
                continue
            raise RuntimeError(f"历史未决现货订单对账失败 (cid={cid}, sym={sym})，阻断后续操作: {exc}") from exc
        except Exception as exc:
            raise RuntimeError(f"历史未决现货订单对账异常 (cid={cid}, sym={sym})，阻断后续操作: {exc}") from exc

        st = str(resp.get("status") or "UNKNOWN").upper()
        rec["status"] = st
        rec["executedQty"] = str(resp.get("executedQty") or "0")
        rec["cummulativeQuoteQty"] = str(resp.get("cummulativeQuoteQty") or "0")
        _save_earn_state(earn_state)
        append_earn_audit(
            run_id, mode_tag, "RECONCILE_SPOT", st,
            f"cid={cid} sym={sym} exec={rec['executedQty']} quote={rec['cummulativeQuoteQty']}",
        )
        print(f"    ✅ [现货对账] cid={cid} ({sym}) -> status={st}, exec={rec['executedQty']}")
        if st not in TERMINAL_SPOT_STATUSES:
            raise RuntimeError(f"历史未决现货订单仍处于非终态 status={st} (cid={cid}, sym={sym})，阻断后续资金操作！")


def check_route_tradable(
    client: BinanceStocksClient,
    from_asset: str,
    to_asset: str,
    amount_in: Decimal,
    spot_filters: Dict[str, Dict[str, Any]],
    settings: RuntimeSettings,
) -> Tuple[bool, str]:
    """
    在赎回或换汇前预检整条 1~2 跳路由按 stepSize 取整后的可执行性：
    避免 5 USDT 这类取整后为 4 (< minNotional $5) 的零碎粉尘阻断后续主资金操作，也避免赎回后滞留 SPOT。
    """
    route = get_swap_route(from_asset, to_asset)
    cur_asset = from_asset.upper()
    cur_qty = Decimal(str(amount_in))
    for sym, side in route:
        flt = spot_filters.get(sym)
        if not flt or flt.get("status") != "TRADING":
            return False, f"交易对 {sym} 不可交易"
        next_asset = flt["base_asset"] if side == "BUY" else flt["quote_asset"]
        try:
            _, lim_px, _ = _validate_and_price_hop(client, cur_asset, next_asset, sym, side, flt, settings)
        except Exception as exc:
            return False, str(exc)
        qty_aligned = align_quantity_to_step(cur_qty / lim_px, flt["step_size"]) if side == "BUY" else align_quantity_to_step(cur_qty, flt["step_size"])
        notional = qty_aligned * lim_px
        if qty_aligned < flt["min_qty"] or notional < flt["min_notional"]:
            return False, f"{sym} {side} 取整数量 {qty_aligned} (约 ${notional:.2f}) 低于最小门槛 ${flt['min_notional']}"
        cur_qty = qty_aligned if side == "BUY" else notional
        cur_asset = next_asset
    return True, ""


def compute_safe_slice_cap(
    client: BinanceStocksClient,
    from_asset: str,
    to_asset: str,
    spot_filters: Dict[str, Dict[str, Any]],
    settings: RuntimeSettings,
) -> float:
    """
    结合实时可执行价格与单笔上限计算安全切片上限，确保即便健康小幅溢价（如 1.001~1.003）
    也不会出现赎回后因 notional > earn_max_single_swap_usd 而中止滞留 SPOT。
    """
    base_cap = max(10.0, math.floor(settings.earn_max_single_swap_usd * 0.95))
    try:
        route = get_swap_route(from_asset, to_asset)
        if not route:
            return base_cap
        sym0, side0 = route[0]
        flt0 = spot_filters.get(sym0)
        if flt0:
            tk0 = client.get_spot_book_ticker(sym0)
            est_px = float(tk0["bid"] if side0 == "SELL" else tk0["ask"])
            if est_px > 0:
                px_cap = math.floor(settings.earn_max_single_swap_usd / max(1.0, est_px * 1.005))
                return max(10.0, min(base_cap, float(px_cap)))
    except Exception:
        pass
    return base_cap


def execute_spot_swap_route(
    client: BinanceStocksClient,
    from_asset: str,
    to_asset: str,
    amount_in: Decimal,
    spot_filters: Dict[str, Dict[str, Any]],
    settings: RuntimeSettings,
    run_id: str,
    mode_tag: str,
    is_live: bool,
) -> Tuple[Decimal, bool]:
    """
    在现货账户（SPOT）内执行 1~2 跳稳定币限价 IOC 互换：
    - 实盘下单前先对账所有历史未决 CID，存在未决异常直接 fail-closed 拒绝下新单；
    - 每跳仅拉取一次执行盘口，严格执行双向脱锚边界校验 + 限价钳位；
    - 发单前持久化 CID 至 earn_state.json，若网络超时自动调 get_spot_order 对账；
    - 实盘按“扣除 fills 输出币手续费 + 核对真实 SPOT 余额增量”计算净到手金额，绝不用毛成交额透支下一跳！
    """
    from .jobs import append_earn_audit

    if is_live:
        reconcile_pending_spot_orders(client, settings, run_id, mode_tag, is_live=True)

    route = get_swap_route(from_asset, to_asset)
    cur_asset = from_asset.upper()
    cur_qty = amount_in
    fully_filled_all = True
    earn_state = _load_earn_state()

    for hop_idx, (sym, side) in enumerate(route):
        flt = spot_filters.get(sym)
        if not flt or flt.get("status") != "TRADING":
            raise RuntimeError(f"现货交易对 {sym} 当前不可交易")

        next_asset = flt["base_asset"] if side == "BUY" else flt["quote_asset"]
        # 原子化单盘口校验 + 双向脱锚限价计算（零 TOCTOU 漂移！）
        tk, lim_px, lim_px_str = _validate_and_price_hop(
            client, cur_asset, next_asset, sym, side, flt, settings
        )

        if side == "BUY":
            qty_aligned = align_quantity_to_step(cur_qty / lim_px, flt["step_size"])
        else:
            qty_aligned = align_quantity_to_step(cur_qty, flt["step_size"])

        notional = qty_aligned * lim_px
        if qty_aligned < flt["min_qty"] or notional < flt["min_notional"]:
            raise RuntimeError(
                f"现货 {sym} {side} 换算数量 {qty_aligned} (约 ${notional:.2f}) 低于最小门槛 ${flt['min_notional']}"
            )
        if float(notional) > settings.earn_max_single_swap_usd:
            raise RuntimeError(
                f"现货 {sym} {side} 金额 ${notional:,.2f} 超过单笔换币上限 ${settings.earn_max_single_swap_usd:,.2f}"
            )

        qty_str = decimal_to_plain_str(qty_aligned)
        if not is_live:
            print(f"    [DRY-RUN 现货换币] {sym} LIMIT IOC {side} qty={qty_str} @ {lim_px_str} (点差 {tk['spread']*100:.4f}%)")
            cur_qty = qty_aligned if side == "BUY" else (qty_aligned * lim_px)
            cur_asset = next_asset
            continue

        # 实盘：下单前记录目标币 SPOT 基准余额 + 持久化 CID，超时立刻用 get_spot_order 对账！
        pre_next_bal = client.get_spot_asset_balances([next_asset])[next_asset]["free"]
        cid = f"eo_{hashlib.sha256(f'{run_id}|{sym}|{hop_idx}|{uuid.uuid4().hex}'.encode()).hexdigest()[:28]}"
        earn_state["pending_spot_orders"][cid] = {
            "symbol": sym, "side": side, "qty": qty_str, "price": lim_px_str, "status": "SUBMITTING",
        }
        _save_earn_state(earn_state)

        used_timeout_reconcile = False
        try:
            resp = client.place_spot_limit_ioc(sym, side, qty_str, lim_px_str, client_order_id=cid)
        except Exception as exc:
            # 超时/不确定异常：立刻通过 origClientOrderId 查单对账
            used_timeout_reconcile = True
            try:
                resp = client.get_spot_order(sym, orig_client_order_id=cid)
            except Exception:
                earn_state["pending_spot_orders"][cid]["status"] = "UNKNOWN"
                _save_earn_state(earn_state)
                raise RuntimeError(f"现货 {sym} 下单异常且查单对账失败 (cid={cid}): {exc}") from exc

        exec_base = Decimal(str(resp.get("executedQty") or "0"))
        cum_quote = Decimal(str(resp.get("cummulativeQuoteQty") or "0"))
        st_str = str(resp.get("status") or "UNKNOWN").upper()
        earn_state["pending_spot_orders"][cid]["status"] = st_str
        earn_state["pending_spot_orders"][cid]["executedQty"] = str(exec_base)
        earn_state["pending_spot_orders"][cid]["cummulativeQuoteQty"] = str(cum_quote)
        _save_earn_state(earn_state)

        if st_str not in TERMINAL_SPOT_STATUSES:
            raise RuntimeError(f"现货 {sym} LIMIT IOC {side} 返回非终态 status={st_str} (cid={cid})，阻断后续资金流转！")

        gross_proceeds = exec_base if side == "BUY" else cum_quote
        if exec_base <= 0 or gross_proceeds <= 0:
            append_earn_audit(
                run_id, mode_tag, f"SPOT_{side}", st_str, f"{sym} qty={qty_str}@{lim_px_str} exec=0",
                from_asset=cur_asset, to_asset=next_asset, amount_usd="0.00", rate=lim_px_str,
            )
            raise RuntimeError(f"现货 {sym} LIMIT IOC {side} 零成交 (status={st_str})")

        # 精确计算净到手余额：优先扣除 fills 中输出币手续费，并结合真实 SPOT 余额增量（特别是超时查单无 fills 时！）
        fills = resp.get("fills")
        post_next_bal = client.get_spot_asset_balances([next_asset])[next_asset]["free"]
        bal_delta = max(Decimal("0"), post_next_bal - pre_next_bal)

        if isinstance(fills, list) and len(fills) > 0 and not used_timeout_reconcile:
            comm_in_next = sum(
                (
                    Decimal(str(f.get("commission") or "0"))
                    for f in fills
                    if str(f.get("commissionAsset") or "").upper() == next_asset
                ),
                Decimal("0"),
            )
            net_from_fills = max(Decimal("0"), gross_proceeds - comm_in_next)
            # 实盘 SAPI getUserAsset 存在约 0.5~1.5s 缓存延迟：若初次读取未见新增余额，先轮询等待入账！
            if bal_delta <= Decimal("0") and net_from_fills > Decimal("0"):
                post_next_bal = _wait_for_balance(
                    lambda a=next_asset: client.get_spot_asset_balances([a])[a]["free"],
                    pre_next_bal + net_from_fills * Decimal("0.98"),
                    timeout_sec=8.0,
                    poll_interval=1.0,
                )
                bal_delta = max(Decimal("0"), post_next_bal - pre_next_bal)
            if bal_delta > Decimal("0"):
                net_proceeds = min(net_from_fills, bal_delta, post_next_bal)
            elif post_next_bal >= net_from_fills and net_from_fills > Decimal("0"):
                net_proceeds = net_from_fills
            else:
                raise RuntimeError(
                    f"现货 {sym} {side} 成交回执净额 {net_from_fills} {next_asset}，但 SPOT 实际余额仅 {post_next_bal}，拒绝继续！"
                )
        else:
            # 超时通过 get_spot_order 对账（或无 fills 字段）：必须以真实 SPOT 余额增量确认可用净额，绝不挪用原有余额！
            if bal_delta <= Decimal("0"):
                post_next_bal = _wait_for_balance(
                    lambda a=next_asset: client.get_spot_asset_balances([a])[a]["free"],
                    pre_next_bal + gross_proceeds * Decimal("0.95"),
                    timeout_sec=6.0,
                    poll_interval=1.5,
                )
                bal_delta = max(Decimal("0"), post_next_bal - pre_next_bal)
            if bal_delta <= Decimal("0"):
                raise RuntimeError(
                    f"现货 {sym} {side} 对账后缺少 fills 且 SPOT {next_asset} 未观测到新增到账余额 (pre={pre_next_bal}, post={post_next_bal})，拒绝按毛成交额 {gross_proceeds} 继续！"
                )
            net_proceeds = min(gross_proceeds, bal_delta, post_next_bal)

        if net_proceeds <= Decimal("0"):
            raise RuntimeError(f"现货 {sym} {side} 扣费/余额核验后净到手 {next_asset} 为 0！")

        print(
            f"    ✅ [现货回执] {sym} {side} status={st_str} executedBase={exec_base}/{qty_aligned} "
            f"gross={gross_proceeds} net={net_proceeds} {next_asset}"
        )
        append_earn_audit(
            run_id, mode_tag, f"SPOT_{side}", st_str,
            f"{sym} qty={qty_str}@{lim_px_str} exec={exec_base} net={net_proceeds}",
            from_asset=cur_asset, to_asset=next_asset,
            amount_usd=f"{float(cum_quote if cum_quote > 0 else notional):.2f}", rate=lim_px_str,
        )
        if exec_base < qty_aligned * Decimal("0.98"):
            fully_filled_all = False

        cur_qty = net_proceeds
        cur_asset = next_asset

    return cur_qty, fully_filled_all


def _bridge_usdc_spot_to_fund_via_earn(
    client: BinanceStocksClient,
    amount: Decimal,
    usdc_product_id: str,
    run_id: str,
    mode_tag: str,
    is_live: bool,
) -> Decimal:
    """零万向划转权限桥梁：SPOT USDC -> 存 USDC001 -> 轮询确认后赎回到 FUND(CARD) 并确认到账！"""
    from .jobs import append_earn_audit

    amt_q = amount.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    if amt_q < Decimal("0.01"):
        return Decimal("0")
    if not is_live:
        print(f"    [DRY-RUN 零权限回流] SPOT ${amt_q:,.2f} USDC -> 经 {usdc_product_id} 免费转回 CARD(FUND)")
        return amt_q

    pre_fund = client.get_funding_usdc_balance()["free"]
    pre_earn = client.get_simple_earn_usdc_position()["total_amount"]
    client.subscribe_simple_earn_flexible(amt_q, product_id=usdc_product_id, source_account="SPOT")
    time.sleep(SIMPLE_EARN_PACE_SEC)
    _wait_for_balance(
        lambda: client.get_simple_earn_usdc_position()["total_amount"],
        pre_earn + amt_q * Decimal("0.99"),
        timeout_sec=15.0,
    )
    client.redeem_simple_earn_flexible(amt_q, product_id=usdc_product_id, dest_account="FUND")
    post_fund = _wait_for_balance(
        lambda: client.get_funding_usdc_balance()["free"],
        pre_fund + amt_q * Decimal("0.99"),
        timeout_sec=15.0,
    )
    arrived = max(Decimal("0"), post_fund - pre_fund)
    append_earn_audit(
        run_id, mode_tag, "BRIDGE_SPOT_TO_FUND", "OK" if arrived >= amt_q * Decimal("0.98") else "PARTIAL",
        f"请求 ${amt_q:.2f}, 实际到账 CARD ${arrived:.2f}",
        from_asset="USDC(SPOT)", to_asset="USDC(CARD)", amount_usd=f"{arrived:.2f}",
    )
    return arrived


def _bridge_asset_fund_to_spot_via_earn(
    client: BinanceStocksClient,
    asset: str,
    amount: Decimal,
    product_id: str,
    run_id: str,
    mode_tag: str,
    is_live: bool,
) -> Decimal:
    """通用零万向划转权限桥梁：FUND(CARD) 任意白名单稳定币 -> 存活期 -> 轮询确认后赎回到 SPOT 并确认到账！"""
    from .jobs import append_earn_audit

    asset_up = asset.upper()
    amt_q = amount.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    if amt_q < Decimal("0.01"):
        return Decimal("0")
    if not is_live:
        print(f"    [DRY-RUN 零权限出流] FUND ${amt_q:,.2f} {asset_up} -> 经 {product_id} 免费转至 SPOT")
        return amt_q

    pre_spot = client.get_spot_asset_balances([asset_up])[asset_up]["free"]
    pre_earn = client.get_simple_earn_positions([asset_up])[asset_up]["total_amount"]
    client.subscribe_simple_earn_flexible(amt_q, product_id=product_id, source_account="FUND")
    time.sleep(SIMPLE_EARN_PACE_SEC)
    _wait_for_balance(
        lambda a=asset_up: client.get_simple_earn_positions([a])[a]["total_amount"],
        pre_earn + amt_q * Decimal("0.99"),
        timeout_sec=15.0,
    )
    client.redeem_simple_earn_flexible(amt_q, product_id=product_id, dest_account="SPOT")
    post_spot = _wait_for_balance(
        lambda a=asset_up: client.get_spot_asset_balances([a])[a]["free"],
        pre_spot + amt_q * Decimal("0.99"),
        timeout_sec=15.0,
    )
    arrived = max(Decimal("0"), post_spot - pre_spot)
    append_earn_audit(
        run_id, mode_tag, "BRIDGE_FUND_TO_SPOT", "OK" if arrived >= amt_q * Decimal("0.98") else "PARTIAL",
        f"请求 ${amt_q:.2f} {asset_up}, 实际到账 SPOT ${arrived:.2f}",
        from_asset=f"{asset_up}(FUND)", to_asset=f"{asset_up}(SPOT)", amount_usd=f"{arrived:.2f}",
    )
    return arrived


def _bridge_usdc_fund_to_spot_via_earn(
    client: BinanceStocksClient,
    amount: Decimal,
    usdc_product_id: str,
    run_id: str,
    mode_tag: str,
    is_live: bool,
) -> Decimal:
    return _bridge_asset_fund_to_spot_via_earn(client, "USDC", amount, usdc_product_id, run_id, mode_tag, is_live)
