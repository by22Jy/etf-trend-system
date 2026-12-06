"""Friday indicator, inverse-volatility signal and pending-plan job."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from functools import partial
from typing import Dict, List, Optional

import numpy as np
import pandas as pd
from tabulate import tabulate

from binance_client import decimal_to_plain_str
from common.shared_ledger import get_satellite_reserved_cash
from common.store import ET_TZ, LOCAL_TZ, atomic_write_json
from common.wallet import get_other_whitelist_cash as _get_other_whitelist_cash, get_trading_usdc as _get_trading_usdc
from market_data import load_us_etf_strict
from settings import (
    ATR_STOP_MULT,
    ATR_WINDOW,
    BUFFER_PCT,
    LONG_MA,
    REBALANCE_DRIFT_THRESHOLD,
    RuntimeSettings,
    US_LIVE_POOL,
    VOL_WINDOW,
    get_pool_names,
    get_pool_symbols,
)
from . import BOLD, CYAN, RED, RESET, YELLOW, EquityContext
from .market_hours import _is_symbol_in_cooldown, get_et_week_key
from .reconciler import append_audit, is_effective_position, load_or_init_state, save_state


def _prepare_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """严格无未来函数计算 MA200、ATR(20) 与 60 日波动率（完全独立于 backtest/）。"""
    out = df[["open", "high", "low", "close", "volume"]].copy()
    out["ma_long"] = out["close"].rolling(window=LONG_MA, min_periods=LONG_MA).mean()
    prev_close = out["close"].shift(1)
    tr = pd.concat(
        [
            out["high"] - out["low"],
            (out["high"] - prev_close).abs(),
            (out["low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    out["atr"] = tr.rolling(window=ATR_WINDOW, min_periods=ATR_WINDOW).mean()
    out["vol"] = out["close"].pct_change().rolling(window=VOL_WINDOW, min_periods=VOL_WINDOW).std(ddof=1)
    return out


def _compute_base_weights(
    symbols: List[str],
    static_weights: Dict[str, float],
    vol_today: Dict[str, float],
    weighting_mode: str = "inv_vol",
) -> Dict[str, float]:
    """按 60 日历史波动率倒数计算各标的目标资金预算上限（之和 <= static_weights 之和）。"""
    total_cap = sum(static_weights[s] for s in symbols)
    if weighting_mode == "equal" or len(symbols) == 1:
        return {s: static_weights[s] for s in symbols}
    inv_vols = {
        s: (1.0 / vol_today[s]) if (not np.isnan(vol_today[s]) and vol_today[s] > 1e-8) else 0.0
        for s in symbols
    }
    inv_sum = sum(inv_vols.values())
    if inv_sum <= 0.0:
        return {s: static_weights[s] for s in symbols}
    return {s: total_cap * (inv_vols[s] / inv_sum) for s in symbols}


def run_signal_mode(settings: RuntimeSettings, force_refresh: bool, run_id: str, *, context: EquityContext | None = None) -> None:
    context = context or EquityContext()
    audit = context.audit_writer or partial(append_audit, context=context)
    symbols = get_pool_symbols()
    names = get_pool_names()
    static_weights = {s: float(US_LIVE_POOL[s]["weight"]) for s in symbols}
    state = load_or_init_state(settings, context=context)

    print("=" * 98)
    print(f"{BOLD}{CYAN}📡 Binance US ETF v2.2 — 周五收盘信号扫描 (--mode signal){RESET}")
    print("=" * 98)

    # 1. 拉取严格复权外部日线
    us_data: Dict[str, pd.DataFrame] = {
        s: load_us_etf_strict(s, force_refresh=force_refresh) for s in symbols
    }

    # 2. 同步币安真实账户（CARD 总 USDC + 严格历史持仓与当前建仓周期）
    account_sync_ok = False
    account_sync_error: Optional[str] = None
    data_source_note = "本地模拟账本 (state.json，降级不可用于实盘)"
    cash_usd = float(state.get("sim_cash_usd", settings.sim_init_cash_usd))
    sat_reserved: Optional[float] = None
    live_holdings: Dict[str, Decimal] = {
        s: Decimal(str(state["positions"][s].get("shares") or "0")) for s in symbols
    }

    if settings.has_credentials:
        try:
            client = context.client_factory(settings)
            bal = _get_trading_usdc(client, settings)
            earn_usdc_pos = client.get_simple_earn_usdc_position()
            earn_usdc_val = float(earn_usdc_pos.get("total_amount") or 0.0)
            other_wl_val = float(_get_other_whitelist_cash(client, settings))
            detailed_pos = client.reconstruct_equity_positions_detailed(target_symbols=symbols)
            raw_cash_usd = float(bal["total"]) + earn_usdc_val + other_wl_val
            ledger_path = settings.shared_ledger_path
            if ledger_path is not None:
                sat_reserved = float(get_satellite_reserved_cash(ledger_path))
            cash_usd = raw_cash_usd if sat_reserved is None else max(0.0, raw_cash_usd - sat_reserved)
            live_holdings = {s: (detailed_pos[s]["shares"] if s in detailed_pos else Decimal("0")) for s in symbols}
            account_sync_ok = True
            data_source_note = (
                f"币安真实账户 ({settings.wallet_type}_USDC=${bal['total']:,.2f} + 活期USDC=${earn_usdc_val:,.2f}"
                f" + 其他白名单稳定币=${other_wl_val:,.2f} + 持仓)"
            )
            for s in symbols:
                pos_rec = state["positions"][s]
                qty = live_holdings[s]
                pos_rec["shares"] = decimal_to_plain_str(qty)
                if s in detailed_pos:
                    # 始终以历史重建的当前持仓周期校准 buy_date（避免沿用上一轮已清仓周期的旧高点！）
                    if detailed_pos[s].get("buy_date_et"):
                        pos_rec["buy_date"] = detailed_pos[s]["buy_date_et"]
                    if detailed_pos[s].get("avg_cost") is not None:
                        pos_rec["avg_cost"] = detailed_pos[s]["avg_cost"]
                else:
                    pos_rec["peak_close"] = None
                    pos_rec["buy_date"] = None
                    pos_rec["avg_cost"] = None
        except Exception as exc:
            account_sync_error = str(exc)
            print(f"{RED}⚠️ 同步币安真实账户失败（将标记为降级计划，禁止用于 --live 实盘）: {exc}{RESET}")

    # 3. 严格校验日期对齐、周五属性与美东收盘定格状态
    latest_dates = {s: us_data[s].index[-1] for s in symbols}
    min_latest = min(latest_dates.values())
    max_latest = max(latest_dates.values())
    dates_aligned = (min_latest == max_latest)
    is_friday_bar = (min_latest.weekday() == 4)
    now_et = context.clock.now(ET_TZ)
    friday_intraday_unclosed = (min_latest.date() == now_et.date()) and (now_et.hour < 16)

    plan_id = f"plan_{min_latest.strftime('%Y%m%d')}"
    # 防护：如果该 plan_id 已经开始执行（plan_executions 非空），严禁重跑 signal 覆盖已执行中的计划！
    existing_plan_exec = (state.get("plan_executions") or {}).get(plan_id) or {}
    if context.pending_plan_file.exists() and existing_plan_exec:
        msg = f"计划 {plan_id} 已存在执行/对账记录（{len(existing_plan_exec)} 项），拒绝覆盖执行中的 pending_plan.json！"
        print(f"{RED}🛑 {msg}{RESET}")
        audit(run_id, "signal", "SIGNAL_OVERWRITE_BLOCKED", "BLOCKED", msg)
        context.send_webhook(
            settings.webhook_url,
            "⚠️ 拒绝覆盖执行中计划",
            msg,
            settings.proxies,
            template="orange",
            mentions=settings.webhook_mentions,
            mention_level=settings.webhook_mention_level,
        )
        return

    reserve_note = "" if sat_reserved is None else f" ｜ 卫星预留现金（satellite_reserved_cash_usd）`${sat_reserved:,.2f}`"
    print(f"\n  账户估值来源: {data_source_note}{reserve_note}")
    print("  外部复权日线最新日期 -> " + " | ".join(f"{s}: {latest_dates[s].strftime('%Y-%m-%d')}" for s in symbols))

    ref_idx = us_data[symbols[0]].index
    prior_fridays_in_month = ref_idx[
        (ref_idx.year == min_latest.year)
        & (ref_idx.month == min_latest.month)
        & (ref_idx < min_latest)
        & (ref_idx.day_of_week == 4)
    ]
    is_first_friday = is_friday_bar and dates_aligned and (not friday_intraday_unclosed) and (len(prior_fridays_in_month) == 0)

    # 4. 计算指标并检查 NaN 完整性；同步更新高水位
    ind_map = {s: _prepare_indicators(us_data[s]) for s in symbols}
    latest_closes = {s: float(ind_map[s]["close"].iloc[-1]) for s in symbols}
    has_nan_indicator = any(
        np.isnan(float(ind_map[s]["ma_long"].iloc[-1]))
        or np.isnan(float(ind_map[s]["atr"].iloc[-1]))
        or np.isnan(float(ind_map[s]["vol"].iloc[-1]))
        for s in symbols
    )

    for s in symbols:
        pos = state["positions"][s]
        qty = live_holdings[s]
        if is_effective_position(qty, latest_closes[s]):
            buy_date_str = pos.get("buy_date")
            old_peak = pos.get("peak_close")
            if buy_date_str:
                sub_df = ind_map[s].loc[ind_map[s].index >= pd.Timestamp(buy_date_str)]
                if not sub_df.empty:
                    new_peak = max(float(sub_df["open"].iloc[0]), float(sub_df["close"].max()))
                else:
                    new_peak = max(float(old_peak or 0.0), latest_closes[s])
            else:
                new_peak = max(float(old_peak or 0.0), latest_closes[s])
            pos["peak_close"] = round(new_peak, 4)
    save_state(state, context=context)

    # 5. 生成策略信号
    cur_vals = {s: float(live_holdings[s]) * latest_closes[s] for s in symbols}
    total_pos_val = sum(cur_vals.values())
    total_equity = cash_usd + total_pos_val
    vol_today = {s: float(ind_map[s]["vol"].iloc[-1]) for s in symbols}
    base_target_w = _compute_base_weights(
        symbols=symbols,
        static_weights=static_weights,
        vol_today=vol_today,
        weighting_mode="inv_vol",
    )

    intents: List[dict] = []
    desired_active_symbols: List[str] = []
    rows: List[dict] = []
    skip_reason: Optional[str] = None

    if not dates_aligned:
        skip_reason = f"各标的最新日线日期不一致（最早 {min_latest.strftime('%Y-%m-%d')}，最晚 {max_latest.strftime('%Y-%m-%d')}）"
    elif has_nan_indicator:
        skip_reason = "存在 NaN 指标（MA200 / ATR / Vol 数据不足），拒绝生成实盘信号"
    elif friday_intraday_unclosed:
        skip_reason = f"当前美东时间 {now_et.strftime('%Y-%m-%d %H:%M')} ET 尚未满 16:00 收盘，周五日线未定格！"
    elif not is_friday_bar:
        skip_reason = f"最新行情日期 {min_latest.strftime('%Y-%m-%d')} 非周五（可能遇美股周五休市如耶稣受难日），按规则跳过本周"

    if skip_reason:
        print(f"  {YELLOW}⚠️ {skip_reason}{RESET}")

    for s in symbols:
        df_s = ind_map[s]
        pos = state["positions"][s]
        c = latest_closes[s]
        ml = float(df_s["ma_long"].iloc[-1])
        av = float(df_s["atr"].iloc[-1])
        qty = live_holdings[s]
        effective_held = is_effective_position(qty, c)
        is_dust = (qty > Decimal("1e-9")) and (not effective_held)
        cur_w = (cur_vals[s] / total_equity) if total_equity > 0 else 0.0
        tgt_w = base_target_w[s]

        in_cd, cooldown_left = (False, 0) if effective_held else _is_symbol_in_cooldown(pos, min_latest.date(), df_s.index)

        if np.isnan(ml) or np.isnan(av):
            ma_str, atr_str, decision = "NaN", "NaN", "指标异常(跳过)"
        elif not effective_held:
            buy_line = ml * (1.0 + BUFFER_PCT)
            dist_ma = (c / buy_line - 1.0) * 100.0
            ma_str = f"距买线 {dist_ma:+.2f}%"
            atr_str = f"参考宽 -{ATR_STOP_MULT * av / c * 100:.1f}%"
            dust_tag = "(含微尘)" if is_dust else ""
            if skip_reason:
                decision = f"跳过本周{dust_tag}"
            elif in_cd:
                decision = f"空仓观望(冷静剩{cooldown_left}天){dust_tag}"
            elif c > buy_line:
                decision = f"【新买入】{dust_tag}"
                desired_active_symbols.append(s)
                intents.append(
                    {
                        "intent_key": f"BUY:{s}:NEW_ENTRY",
                        "symbol": s,
                        "name": names[s],
                        "side": "BUY",
                        "action_type": "NEW_ENTRY",
                        "target_weight": round(tgt_w, 6),
                        "target_usd": round(total_equity * tgt_w, 2),
                        "ref_close": round(c, 4),
                        "reason": f"站上 MA{LONG_MA}+2% 买入线({buy_line:.2f})",
                        "is_stop_loss": False,
                    }
                )
            else:
                decision = f"空仓观望{dust_tag}"
        else:
            sell_line = ml * (1.0 - BUFFER_PCT)
            peak = float(pos.get("peak_close") or c)
            stop_px = peak - ATR_STOP_MULT * av
            dist_ma = (c / sell_line - 1.0) * 100.0
            dist_atr = (c / stop_px - 1.0) * 100.0
            ma_str = f"距卖线 {dist_ma:+.2f}%"
            atr_str = f"{stop_px:.2f} ({dist_atr:+.2f}%)"

            if skip_reason:
                decision = "跳过本周(保持持仓)"
                desired_active_symbols.append(s)
            elif c < stop_px:
                decision = "【清仓卖出:ATR止损】"
                intents.append(
                    {
                        "intent_key": f"SELL:{s}:EXIT_STOP_LOSS",
                        "symbol": s,
                        "name": names[s],
                        "side": "SELL",
                        "action_type": "EXIT_STOP_LOSS",
                        "sell_all": True,
                        "est_shares": decimal_to_plain_str(qty),
                        "target_weight": 0.0,
                        "target_usd": round(cur_vals[s], 2),
                        "ref_close": round(c, 4),
                        "reason": f"跌破 4.5×ATR 移动止损 {stop_px:.2f}（最高价 {peak:.2f}）",
                        "is_stop_loss": True,
                    }
                )
            elif c < sell_line:
                decision = "【清仓卖出:跌破年线】"
                intents.append(
                    {
                        "intent_key": f"SELL:{s}:EXIT_MA_TREND",
                        "symbol": s,
                        "name": names[s],
                        "side": "SELL",
                        "action_type": "EXIT_MA_TREND",
                        "sell_all": True,
                        "est_shares": decimal_to_plain_str(qty),
                        "target_weight": 0.0,
                        "target_usd": round(cur_vals[s], 2),
                        "ref_close": round(c, 4),
                        "reason": f"跌破 MA{LONG_MA}-2% 卖出线({sell_line:.2f})",
                        "is_stop_loss": False,
                    }
                )
            else:
                desired_active_symbols.append(s)
                drift = cur_w - tgt_w
                if is_first_friday and abs(drift) > REBALANCE_DRIFT_THRESHOLD:
                    decision = "【首周五待动态减仓】" if drift > 0 else "【首周五待动态加仓】"
                else:
                    decision = "持仓不动"

        rows.append(
            {
                "标的": f"{s} {names[s]}",
                "最新收盘(USD)": f"{c:.2f}",
                "MA200±2%位置": ma_str,
                "4.5×ATR止损价": atr_str,
                "冷静期": f"剩{cooldown_left}天" if cooldown_left > 0 else "无",
                "目标权重": f"{tgt_w*100:.1f}%",
                "当前权重": f"{cur_w*100:.1f}%",
                "决策": decision,
            }
        )

    intents.sort(key=lambda x: (0 if x["side"] == "SELL" else 1, x["symbol"]))
    next_monday = min_latest.date() + timedelta(days=(7 - min_latest.weekday()) % 7 or 7)
    expected_exec_week = get_et_week_key(next_monday)
    signal_valid_for_live = bool(
        account_sync_ok and dates_aligned and is_friday_bar and (not friday_intraday_unclosed) and (not has_nan_indicator)
    )

    plan = {
        "schema_version": "2.2-binance-us",
        "plan_id": plan_id,
        "generated_at_bj": context.clock.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "generated_at_et": now_et.strftime("%Y-%m-%d %H:%M:%S"),
        "signal_date": min_latest.strftime("%Y-%m-%d"),
        "expected_exec_week": expected_exec_week,
        "account_sync_ok": account_sync_ok,
        "account_sync_error": account_sync_error,
        "degraded": not account_sync_ok,
        "dates_aligned": dates_aligned,
        "is_friday_bar": is_friday_bar,
        "friday_intraday_unclosed": friday_intraday_unclosed,
        "has_nan_indicator": has_nan_indicator,
        "signal_valid_for_live": signal_valid_for_live,
        "skip_reason": skip_reason,
        "is_first_friday_of_month": is_first_friday,
        "valuation_snapshot": {
            "source": data_source_note,
            "cash_usd": round(cash_usd, 2),
            "positions_usd": round(total_pos_val, 2),
            "total_equity_usd": round(total_equity, 2),
        },
        "desired_active_symbols": desired_active_symbols,
        "target_weights_if_active": {s: round(base_target_w[s], 6) for s in symbols},
        "ref_closes": {s: round(latest_closes[s], 4) for s in symbols},
        "intents": intents,
    }
    if sat_reserved is not None:
        plan["valuation_snapshot"]["satellite_reserved_cash_usd"] = sat_reserved
    atomic_write_json(context.pending_plan_file, plan)

    print("\n" + "-" * 98)
    print(
        f"  总资产估值: {BOLD}${total_equity:,.2f}{RESET} | 持仓: ${total_pos_val:,.2f} | "
        f"USDC总计: ${cash_usd:,.2f} | 首周五调仓: {'开启(±5%)' if is_first_friday else '关闭'} | "
        f"实盘可执行: {'✅ 是' if signal_valid_for_live else '❌ 否'}"
    )
    print("-" * 98)
    print(tabulate(pd.DataFrame(rows), headers="keys", tablefmt="github", showindex=False))

    rebal_label = "开启（本月首个评估周五，周一偏离>5%动态调仓）" if is_first_friday else "关闭（普通周五，仅买卖/止损）"
    pos_pct = (total_pos_val / total_equity * 100.0) if total_equity > 0 else 0.0
    summary_lines = [
        f"**📅 信号基准日**：`{plan['signal_date']}`（计划 `{plan_id}`，目标执行周 `{expected_exec_week}`）",
        f"**💰 账户快照**：总资产 **${total_equity:,.2f}** ｜ 持仓 ${total_pos_val:,.2f}（{pos_pct:.1f}%）｜ USDC **${cash_usd:,.2f}**{reserve_note}",
        f"**🔁 月度调仓**：{rebal_label}",
        f"**🔒 计划状态**：{'✅ 实盘校验就绪' if signal_valid_for_live else '⚠️ 仅观察（' + (skip_reason or account_sync_error or '未同步真实账户') + '）'}",
        "---",
        "**📊 4 只标的逐项体检**：",
    ]
    for r in rows:
        summary_lines.append(
            f"• **{r['标的']}**｜收 `{r['最新收盘(USD)']}`｜{r['MA200±2%位置']}｜ATR `{r['4.5×ATR止损价']}`｜"
            f"冷静 `{r['冷静期']}`｜权重 `{r['当前权重']} → {r['目标权重']}`｜**{r['决策']}**"
        )
    summary_lines.append("---")
    if not intents and not is_first_friday:
        summary_lines.append("**🎯 下周一操作计划**：✅ 本周无任何买卖操作，保持现状即可。")
    else:
        summary_lines.append(f"**🎯 下周一操作计划（明确买卖 {len(intents)} 笔{' + 首周五动态调仓' if is_first_friday else ''}）**：")
        for i, it in enumerate(intents, 1):
            w_pct = float(it.get("target_weight", 0.0)) * 100.0
            summary_lines.append(
                f"{i}. **[{it['side']}] {it['symbol']} {it['name']}**：目标占比 **{w_pct:.1f}%**（按当前余额约 `${it['target_usd']:,.2f}`）\n"
                f"   └ 理由：{it['reason']}"
            )

    audit(
        run_id=run_id,
        mode="signal",
        event="SIGNAL_PLAN_CREATED",
        status="OK" if signal_valid_for_live else "DEGRADED",
        detail=f"signal_date={plan['signal_date']}, intents={len(intents)}, valid_live={signal_valid_for_live}",
    )
    context.send_webhook(
        settings.webhook_url,
        title=f"📡 美股ETF v2.2 周五信号报告 ({plan['signal_date']})",
        body="\n".join(summary_lines),
        proxies=settings.proxies,
        template="blue" if signal_valid_for_live else "orange",
        mentions=settings.webhook_mentions,
        mention_level=settings.webhook_mention_level,
    )
    print("=" * 98)

