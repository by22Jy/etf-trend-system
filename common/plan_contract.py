"""交易计划契约校验与备钱需求估算（live_bot 与 earn_optimizer 共享同一份真相源）。"""

from __future__ import annotations

import json
from datetime import datetime
from decimal import ROUND_DOWN, Decimal
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from common.shared_ledger import get_satellite_reserved_cash
from settings import (
    PENDING_PLAN_FILE,
    REBALANCE_DRIFT_THRESHOLD,
    RuntimeSettings,
    STATE_FILE,
    US_LIVE_POOL,
)


def validate_plan_freshness(
    plan: Dict[str, Any],
    now_et: datetime,
    max_age_days: int = 4,
) -> Tuple[bool, Optional[str]]:
    """校验 pending_plan.json 是否可用于实盘执行/备钱（非降级、实盘有效、未过期）。"""
    if plan.get("degraded") or not plan.get("signal_valid_for_live", False):
        return False, f"计划 {plan.get('plan_id')} 为降级/非实盘有效计划，拒绝盲目操作"
    import pandas as pd  # 共享账本无需导入行情依赖。

    sig_dt = pd.Timestamp(str(plan["signal_date"])).date()
    age_days = (now_et.date() - sig_dt).days
    if age_days > max_age_days or age_days < 0:
        return False, f"计划 {plan.get('plan_id')} 已过期（距今 {age_days} 天），拒绝操作"
    return True, None


def compute_required_usdc_from_plan(
    client: Any,
    snap: Dict[str, Any],
    settings: RuntimeSettings,
    now_et: datetime,
    pending_plan_file: Optional[Path] = None,
    state_file: Optional[Path] = None,
) -> Tuple[float, Optional[str]]:
    """
    严格复用 live_bot 的计划有效性与执行进度契约，计算周一/周二备钱真实需求：
    - 拦截过期 (>4 天)、降级、非实盘有效或本周已 COMPLETED 的计划；
    - 扣除已在 state.json 中 DONE 的买单，并涵盖本月首周五动态加仓 REBALANCE_ADD 需求；
    - 首周五重建美股持仓失败时 fail-closed 抛异常，绝不静默返回 0。
    """
    plan_path = pending_plan_file or PENDING_PLAN_FILE
    st_path = state_file or STATE_FILE

    if not plan_path.exists():
        return 0.0, "未找到 pending_plan.json"

    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    ok_fresh, err_msg = validate_plan_freshness(plan, now_et)
    if not ok_fresh:
        return 0.0, err_msg

    plan_id = str(plan["plan_id"])
    iso = now_et.date().isocalendar()
    week_key = f"{iso.year}-W{iso.week:02d}"
    bot_state = json.loads(st_path.read_text(encoding="utf-8")) if st_path.exists() else {}
    week_rec = (bot_state.get("executed_weeks") or {}).get(week_key)
    if isinstance(week_rec, dict) and week_rec.get("status", "COMPLETED") == "COMPLETED":
        return 0.0, f"本周 {week_key} 交易计划已全部 COMPLETED，无需重复备钱"

    plan_exec = (bot_state.get("plan_executions") or {}).get(plan_id) or {}
    val_snap = plan.get("valuation_snapshot") or {}
    ledger_path = settings.shared_ledger_path
    reserved_cash = val_snap.get("satellite_reserved_cash_usd")
    if ledger_path is not None:
        reserved_cash = get_satellite_reserved_cash(ledger_path)
    idle_usd = snap["total_idle"]
    if reserved_cash is None:
        est_equity = float(val_snap.get("total_equity_usd") or idle_usd)
    else:
        idle_usd = max(Decimal("0"), Decimal(str(idle_usd)) - Decimal(str(reserved_cash)))
        # 计划权益已扣卫星预留；0 是有效值，不得回退到主账户总现金。
        est_equity = float(val_snap.get("total_equity_usd", idle_usd))

    # 1. 累加尚未 DONE 的显式 BUY 意图（扣除已有成交额）
    need = 0.0
    explicit_buy_syms: set[str] = set()
    for it in plan.get("intents") or []:
        if it.get("side") != "BUY":
            continue
        ikey = it.get("intent_key") or f"BUY:{it.get('symbol')}:NEW_ENTRY"
        rec = plan_exec.get(ikey) or {}
        if rec.get("status") == "DONE":
            continue
        explicit_buy_syms.add(str(it.get("symbol", "")).upper())
        already = float(rec.get("cum_notional_usd") or 0.0)
        tgt_usd = float(it.get("target_usd") or (est_equity * float(it.get("target_weight") or 0.0)))
        need += max(0.0, tgt_usd - already)

    # 2. 若为本月首个周五，同时估算动态加仓 REBALANCE_ADD 的现金需求（持仓查询失败必须 fail-closed！）
    if bool(plan.get("is_first_friday_of_month", False)):
        ref_closes = {k: float(v) for k, v in (plan.get("ref_closes") or {}).items()}
        tgt_weights = {k: float(v) for k, v in (plan.get("target_weights_if_active") or {}).items()}
        desired_active = list(plan.get("desired_active_symbols") or [])
        try:
            held_stocks = client.reconstruct_equity_holdings(target_symbols=list(US_LIVE_POOL.keys()))
        except Exception as exc:
            raise RuntimeError(
                f"首周五备钱重建美股持仓失败，拒绝静默忽略月度动态加仓 (REBALANCE_ADD) 需求: {exc}"
            ) from exc
        stock_vals = {s: float(held_stocks.get(s, Decimal("0"))) * ref_closes.get(s, 0.0) for s in US_LIVE_POOL}
        tot_eq = float(idle_usd) + sum(stock_vals.values())
        if tot_eq > 0:
            for s in desired_active:
                if s in explicit_buy_syms or stock_vals.get(s, 0.0) < 5.0:
                    continue
                cur_w = stock_vals[s] / tot_eq
                tw = tgt_weights.get(s, 0.0)
                if tw - cur_w > REBALANCE_DRIFT_THRESHOLD:
                    ikey = f"BUY:{s}:REBALANCE_ADD"
                    if (plan_exec.get(ikey) or {}).get("status") == "DONE":
                        continue
                    need += (tw - cur_w) * tot_eq

    buffered_need = round(need * 1.015, 2)  # 预留 1.5% 缓冲覆盖周一高开与手续费
    if reserved_cash is not None:
        spendable_cash = idle_usd.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        buffered_need = min(buffered_need, float(spendable_cash))
    return buffered_need, None
