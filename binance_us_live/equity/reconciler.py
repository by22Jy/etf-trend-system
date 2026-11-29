"""Equity state, audit schema and cross-plan pending-order recovery."""

from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import Any, Dict, List, Optional

from binance_client import BinanceAPIError, BinanceStocksClient, decimal_to_plain_str
from common.store import ET_TZ, LOCAL_TZ, append_csv_row, atomic_write_json
from settings import DUST_POSITION_USD, RuntimeSettings, get_pool_names, get_pool_symbols
from . import EquityContext, RED, RESET

AUDIT_HEADERS = [
    "time_bj",
    "time_et",
    "run_id",
    "mode",
    "event",
    "symbol",
    "side",
    "quantity",
    "limit_price",
    "notional_usd",
    "spread_pct",
    "status",
    "order_id",
    "detail",
]

TERMINAL_STATUSES = {"FILLED", "CANCELED", "EXPIRED", "REJECTED"}


def append_audit(
    run_id: str,
    mode: str,
    event: str,
    status: str,
    detail: str,
    symbol: str = "-",
    side: str = "-",
    quantity: str = "-",
    limit_price: str = "-",
    notional_usd: str = "-",
    spread_pct: str = "-",
    order_id: str = "-",
    *,
    context: EquityContext | None = None,
) -> None:
    context = context or EquityContext()
    row = {
        "time_bj": context.clock.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "time_et": context.clock.now(ET_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "run_id": run_id,
        "mode": mode,
        "event": event,
        "symbol": symbol,
        "side": side,
        "quantity": quantity,
        "limit_price": limit_price,
        "notional_usd": notional_usd,
        "spread_pct": spread_pct,
        "status": status,
        "order_id": order_id,
        "detail": detail,
    }
    append_csv_row(context.audit_log_file, AUDIT_HEADERS, row, context.logs_dir)


def save_state(state: dict, path: Optional[Path] = None, *, context: EquityContext | None = None) -> None:
    context = context or EquityContext()
    target_path = path or context.state_file
    state["updated_at"] = context.clock.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S")
    atomic_write_json(target_path, state)


def load_or_init_state(settings: RuntimeSettings, path: Optional[Path] = None, *, context: EquityContext | None = None) -> dict:
    context = context or EquityContext()
    target_path = path or context.state_file
    symbols = get_pool_symbols()
    names = get_pool_names()
    if not target_path.exists():
        state = {
            "schema_version": "2.2-binance-us",
            "updated_at": context.clock.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S"),
            "sim_cash_usd": settings.sim_init_cash_usd,
            "executed_weeks": {},
            "plan_executions": {},
            "positions": {
                s: {
                    "name": names[s],
                    "shares": "0",
                    "avg_cost": None,
                    "buy_date": None,
                    "peak_close": None,
                    "last_stop_signal_date": None,
                    "last_stop_date": None,
                }
                for s in symbols
            },
        }
        save_state(state, target_path, context=context)
        return state

    with open(target_path, "r", encoding="utf-8") as f:
        state = json.load(f)

    state.setdefault("executed_weeks", {})
    state.setdefault("plan_executions", {})
    state.setdefault("positions", {})
    state.setdefault("sim_cash_usd", settings.sim_init_cash_usd)
    for s in symbols:
        if s not in state["positions"]:
            state["positions"][s] = {
                "name": names[s],
                "shares": "0",
                "avg_cost": None,
                "buy_date": None,
                "peak_close": None,
                "last_stop_signal_date": None,
                "last_stop_date": None,
            }
        else:
            state["positions"][s]["name"] = names[s]
            state["positions"][s].setdefault("last_stop_signal_date", None)
    return state


def make_deterministic_cid(plan_id: str, intent_key: str, attempt: int = 1) -> str:
    digest = hashlib.sha256(f"{plan_id}|{intent_key}|a{attempt}".encode("utf-8")).hexdigest()[:31]
    return f"v2_{digest}"


def is_effective_position(qty: Decimal, ref_price: float, min_usd: float = DUST_POSITION_USD) -> bool:
    return qty > Decimal("1e-9") and (float(qty) * ref_price >= min_usd)


def _poll_until_terminal(
    client: BinanceStocksClient,
    order_id: str,
    timeout_sec: int = 45,
    poll_interval: float = 3.0,
) -> Dict[str, Any]:
    deadline = time.time() + timeout_sec
    last_detail: Dict[str, Any] = {}
    while time.time() < deadline:
        last_detail = client.get_order_detail(order_id=order_id) or {}
        st = str(last_detail.get("status", "")).upper()
        if st in TERMINAL_STATUSES:
            return last_detail
        time.sleep(poll_interval)
    return last_detail


def _apply_fill_to_local_position(
    state: dict,
    symbol: str,
    side: str,
    filled_qty: Decimal,
    avg_px: float,
    is_stop_loss: bool,
    signal_date_str: str,
    exec_date_str: str,
    authoritative_shares: Optional[Decimal] = None,
) -> None:
    """
    按真实成交数量同步更新本地 state['positions'][symbol]：
    若传入权威账户真实股数 authoritative_shares，直接以其为准（杜绝本地与真实账户偏差导致重复累加或漏记止损冷静期！）。
    """
    if filled_qty <= Decimal("0"):
        return
    pos_rec = state["positions"][symbol]
    prev_q = Decimal(str(pos_rec.get("shares") or "0"))
    ref_px = avg_px if avg_px > 0 else 1.0

    if side == "SELL":
        rem_q = authoritative_shares if authoritative_shares is not None else max(Decimal("0"), prev_q - filled_qty)
        pos_rec["shares"] = decimal_to_plain_str(rem_q)
        if not is_effective_position(rem_q, ref_px):
            pos_rec["peak_close"] = None
            pos_rec["buy_date"] = None
            pos_rec["avg_cost"] = None
            if is_stop_loss:
                pos_rec["last_stop_signal_date"] = signal_date_str
                pos_rec["last_stop_date"] = exec_date_str
    else:
        new_q = authoritative_shares if authoritative_shares is not None else (prev_q + filled_qty)
        pos_rec["shares"] = decimal_to_plain_str(new_q)
        if not is_effective_position(prev_q, ref_px) or not pos_rec.get("buy_date"):
            pos_rec["buy_date"] = exec_date_str
            pos_rec["peak_close"] = round(avg_px, 4) if avg_px > 0 else None
            pos_rec["avg_cost"] = round(avg_px, 4) if avg_px > 0 else None


def reconcile_all_pending_orders(
    client: BinanceStocksClient,
    state: dict,
    now_et: datetime,
    run_id: str,
    mode_tag: str,
    audit_summary_lines: List[str],
    *,
    context: EquityContext | None = None,
) -> bool:
    """
    全局跨计划启动对账（不受新单时段锁与计划文件缺失限制！）：
    扫描 state['plan_executions'] 中所有未决订单，查单/撤单确认终态，并以权威重建持仓同步本地 shares 与止损冷静期。
    """
    context = context or EquityContext()
    audit = context.audit_writer or partial(append_audit, context=context)
    all_plans = state.setdefault("plan_executions", {})
    all_resolved = True

    for pid, plan_exec in list(all_plans.items()):
        if not isinstance(plan_exec, dict):
            continue
        for ikey, rec in list(plan_exec.items()):
            if not isinstance(rec, dict):
                continue
            st = str(rec.get("status", ""))
            if st not in {"SUBMITTING", "OPEN", "PENDING_RECONCILE"}:
                continue

            cid = rec.get("client_order_id")
            oid = rec.get("order_id")
            sym = rec.get("symbol", "-")
            side = rec.get("side", "-")
            orig_sig_date = str(rec.get("signal_date") or pid.replace("plan_", ""))
            if len(orig_sig_date) == 8 and orig_sig_date.isdigit():
                orig_sig_date = f"{orig_sig_date[:4]}-{orig_sig_date[4:6]}-{orig_sig_date[6:8]}"

            print(f"  🔎 [全局对账] 发现未决订单 {pid}/{ikey} (status={st}, oid={oid}, cid={cid})，先查单确认...")
            try:
                detail = client.get_order_detail(order_id=oid, client_order_id=None if oid else cid) or {}
            except BinanceAPIError as exc:
                if exc.code == -2013 or exc.status_code == 404:
                    rec["status"] = "NOT_FOUND_SAFE_RETRY"
                    rec["detail"] = f"查单确认未落地({exc.code})"
                    save_state(state, context=context)
                    audit(run_id, mode_tag, "RECONCILE_NOT_FOUND", "SAFE_RETRY", rec["detail"], symbol=sym, side=side)
                    continue
                msg = f"对账查询 {pid}/{ikey} 失败，为防重复下单强制中止: {exc}"
                print(f"  {RED}🛑 {msg}{RESET}")
                audit(run_id, mode_tag, "RECONCILE_ERROR", "BLOCKED", msg, symbol=sym, side=side)
                audit_summary_lines.append(f"• 🛑 **[对账失败]** {msg}")
                all_resolved = False
                continue
            except Exception as exc:
                msg = f"对账查询 {pid}/{ikey} 网络异常，为防重复下单强制中止: {exc}"
                print(f"  {RED}🛑 {msg}{RESET}")
                audit(run_id, mode_tag, "RECONCILE_ERROR", "BLOCKED", msg, symbol=sym, side=side)
                audit_summary_lines.append(f"• 🛑 **[对账异常]** {msg}")
                all_resolved = False
                continue

            order_st = str(detail.get("status", "")).upper()
            found_oid = str(detail.get("orderId") or oid or "-")
            rec["order_id"] = found_oid if found_oid != "-" else oid

            if order_st not in TERMINAL_STATUSES and found_oid != "-":
                try:
                    client.cancel_order(found_oid)
                    detail = _poll_until_terminal(client, found_oid, timeout_sec=15, poll_interval=2.0)
                    order_st = str(detail.get("status", "")).upper()
                except Exception as exc:
                    msg = f"对账撤单 {pid}/{ikey} (orderId={found_oid}) 失败: {exc}"
                    print(f"  {RED}🛑 {msg}{RESET}")
                    audit(run_id, mode_tag, "RECONCILE_CANCEL_FAIL", "BLOCKED", msg, symbol=sym, side=side, order_id=found_oid)
                    audit_summary_lines.append(f"• 🛑 **[撤单失败]** {msg}")
                    all_resolved = False
                    continue

            if order_st not in TERMINAL_STATUSES:
                msg = f"订单 {pid}/{ikey} (orderId={found_oid}) 撤单后仍非终态 {order_st}，强制中止！"
                print(f"  {RED}🛑 {msg}{RESET}")
                rec["status"] = "PENDING_RECONCILE"
                save_state(state, context=context)
                audit(run_id, mode_tag, "RECONCILE_UNRESOLVED", "BLOCKED", msg, symbol=sym, side=side, order_id=found_oid)
                audit_summary_lines.append(f"• 🛑 **[未决阻断]** {msg}")
                all_resolved = False
                continue

            filled_qty = Decimal(str(detail.get("filledQty") or "0"))
            req_qty = Decimal(str(rec.get("requested_qty") or "0"))
            avg_px = float(detail.get("avgFilledPrice") or rec.get("limit_price") or 0.0)
            rec["filled_qty"] = decimal_to_plain_str(filled_qty)
            rec["avg_filled_price"] = avg_px
            rec["final_exchange_status"] = order_st

            if filled_qty <= Decimal("0"):
                rec["status"] = "FAILED_ZERO_FILL"
                save_state(state, context=context)
            else:
                # 先获取权威持仓，失败则严禁标 DONE、严禁回退脏本地股数（fail-closed）！
                try:
                    auth_holdings = client.reconstruct_equity_holdings(target_symbols=get_pool_symbols())
                except Exception as exc:
                    msg = f"对账结算 {pid}/{ikey} 时权威持仓重建失败，保持 PENDING_RECONCILE 并中止: {exc}"
                    print(f"  {RED}🛑 {msg}{RESET}")
                    rec["status"] = "PENDING_RECONCILE"
                    save_state(state, context=context)
                    audit(run_id, mode_tag, "RECONCILE_SYNC_FAIL", "BLOCKED", msg, symbol=sym, side=side, order_id=found_oid)
                    audit_summary_lines.append(f"• 🛑 **[对账持仓同步失败]** {msg}")
                    all_resolved = False
                    continue

                prev_cum_usd = float(rec.get("cum_notional_usd") or 0.0)
                rec["cum_notional_usd"] = round(prev_cum_usd + float(filled_qty) * avg_px, 4)
                exec_ts = detail.get("updatedAt") or detail.get("createdAt")
                exec_date_str = (
                    context.clock.fromtimestamp(int(exec_ts) / 1000.0, tz=ET_TZ).strftime("%Y-%m-%d")
                    if exec_ts and int(exec_ts) > 0
                    else now_et.strftime("%Y-%m-%d")
                )
                unfilled_qty = max(Decimal("0"), req_qty - filled_qty)
                unfilled_is_dust = (avg_px > 0) and (float(unfilled_qty) * avg_px < DUST_POSITION_USD)
                was_constrained = bool(rec.get("was_cash_starved")) or bool(rec.get("was_qty_capped"))
                is_complete = (
                    (not was_constrained)
                    and ((order_st == "FILLED") or (req_qty > 0 and unfilled_qty <= Decimal("1e-9")) or unfilled_is_dust)
                )
                # 在同一次原子 save_state 中同步更新订单状态 + 权威股数 + 止损冷静期（杜绝崩溃割裂！）
                _apply_fill_to_local_position(
                    state=state,
                    symbol=sym,
                    side=side,
                    filled_qty=filled_qty,
                    avg_px=avg_px,
                    is_stop_loss=bool(rec.get("is_stop_loss", False)),
                    signal_date_str=orig_sig_date,
                    exec_date_str=exec_date_str,
                    authoritative_shares=auth_holdings.get(sym, Decimal("0")),
                )
                rec["status"] = "DONE" if is_complete else "PARTIAL_DONE"
                save_state(state, context=context)

            msg = f"对账结算 {pid}/{ikey}: exchange={order_st}, filled={rec['filled_qty']}/{rec.get('requested_qty')} -> {rec['status']}"
            print(f"  ✅ {msg}")
            audit(
                run_id, mode_tag, "RECONCILE_SETTLED", rec["status"], msg,
                symbol=sym, side=side, quantity=rec["filled_qty"], order_id=found_oid,
            )
            audit_summary_lines.append(f"• 🔎 **[全局对账]** {msg}")

    return all_resolved


_reconcile_all_unfinished_intents = reconcile_all_pending_orders
