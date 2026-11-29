"""
Binance Stocks (美股 ETF) v2.0 方案 A 全自动执行主程序（live_bot.py）

严格复用已冻结的美股 v2.0（方案 A）策略参数与 6 道硬性保命护栏：
- 正式标的池：SPY / SMH / SCHD / GLD
- 信号与执行分离：外部复权日线算信号（免疫拆股跳价），币安 /sapi/v1/equity/* 查账户/盘口/下单
- 默认强制安全模拟模式（--dry-run），绝不在未显式传入 --live 时发送真实订单！

三种运行模式：
  1. 每周五美股收盘后生成计划：
     .venv/bin/python binance_us_live/live_bot.py --mode signal
  2. 周一开盘前/模拟检查拟下单参数（默认安全模式，绝不发单）：
     .venv/bin/python binance_us_live/live_bot.py --mode execute --dry-run
  3. 周一美东 09:35~11:00 实盘执行（需同时通过 6 道安全护栏）：
     .venv/bin/python binance_us_live/live_bot.py --mode execute --live
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import time
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_DOWN
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from tabulate import tabulate

# 导入项目根目录的复用引擎（只读复用，绝不修改 A 股或回测脚本）
LIVE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = LIVE_DIR.parent
sys.path.insert(0, str(LIVE_DIR))
sys.path.insert(0, str(PROJECT_ROOT))

from backtester import _compute_base_weights, _prepare_indicators  # noqa: E402
from binance_client import (  # noqa: E402
    BinanceAPIError,
    BinanceStocksClient,
    align_quantity_to_step,
    decimal_to_plain_str,
    format_limit_price,
)
from config import DEFAULT_STRATEGY_CONFIG  # noqa: E402
from notifier import send_webhook  # noqa: E402
from settings import (  # noqa: E402
    ATR_STOP_MULT,
    ATR_WINDOW,
    AUDIT_LOG_FILE,
    BUFFER_PCT,
    BUY_FEE_RESERVE_RATIO,
    COOLDOWN_DAYS,
    EXEC_SPREAD_BLOCK_PCT,
    LIMIT_BUY_SLIPPAGE,
    LIMIT_SELL_SLIPPAGE,
    LONG_MA,
    LOGS_DIR,
    PENDING_PLAN_FILE,
    REBALANCE_DRIFT_THRESHOLD,
    RTH_END_HHMM,
    RTH_START_HHMM,
    RuntimeSettings,
    STATE_FILE,
    US_LIVE_POOL,
    VOL_WINDOW,
    get_pool_names,
    get_pool_symbols,
    load_runtime_settings,
)
from us_etf_backtest import load_us_etf  # noqa: E402

ET_TZ = ZoneInfo("America/New_York")
LOCAL_TZ = ZoneInfo("Asia/Shanghai")

RED = "\033[1;31m"
YELLOW = "\033[1;33m"
GREEN = "\033[1;32m"
CYAN = "\033[1;36m"
BOLD = "\033[1m"
RESET = "\033[0m"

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


# =============================================================================
# 一、全链路审计日志（logs/execution_audit.csv）与状态读写（state.json）
# =============================================================================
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
) -> None:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    file_exists = AUDIT_LOG_FILE.exists()
    now_bj = datetime.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S")
    now_et = datetime.now(ET_TZ).strftime("%Y-%m-%d %H:%M:%S")
    row = {
        "time_bj": now_bj,
        "time_et": now_et,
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
    with open(AUDIT_LOG_FILE, "a", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=AUDIT_HEADERS)
        if not file_exists:
            writer.writeheader()
        writer.writerow(row)


def load_or_init_state(settings: RuntimeSettings, path: Path = STATE_FILE) -> dict:
    symbols = get_pool_symbols()
    names = get_pool_names()
    if not path.exists():
        state = {
            "schema_version": "2.0-binance-us",
            "updated_at": datetime.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S"),
            "sim_cash_usd": settings.sim_init_cash_usd,
            "executed_weeks": {},  # {"2026-W49": {"executed_at_et": ..., "run_id": ...}}
            "positions": {
                s: {
                    "name": names[s],
                    "shares": "0",
                    "avg_cost": None,
                    "buy_date": None,
                    "peak_close": None,
                    "last_stop_date": None,
                }
                for s in symbols
            },
        }
        save_state(state, path)
        return state

    with open(path, "r", encoding="utf-8") as f:
        state = json.load(f)

    state.setdefault("executed_weeks", {})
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
                "last_stop_date": None,
            }
        else:
            state["positions"][s]["name"] = names[s]
    return state


def save_state(state: dict, path: Path = STATE_FILE) -> None:
    state["updated_at"] = datetime.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


# =============================================================================
# 二、美股常规交易时段锁（RTH Lock）与美国法定休市日历
# =============================================================================
def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    next_m = date(year + (1 if month == 12 else 0), 1 if month == 12 else month + 1, 1)
    last = next_m - timedelta(days=1)
    offset = (last.weekday() - weekday) % 7
    return last - timedelta(days=offset)


def _observed_fixed(year: int, month: int, day: int) -> date:
    d = date(year, month, day)
    if d.weekday() == 5:  # 周六 -> 周五休市
        return d - timedelta(days=1)
    if d.weekday() == 6:  # 周日 -> 周一休市
        return d + timedelta(days=1)
    return d


def is_nyse_holiday(d: date) -> bool:
    """判断给定美东日期是否为 NYSE 主要固定/周一法定休市日（用于放行周二为本周首交易日）。"""
    y = d.year
    holidays = {
        _observed_fixed(y, 1, 1),     # New Year's Day
        _nth_weekday(y, 1, 0, 3),     # MLK Jr. Day (3rd Mon Jan)
        _nth_weekday(y, 2, 0, 3),     # Presidents' Day (3rd Mon Feb)
        _last_weekday(y, 5, 0),       # Memorial Day (Last Mon May)
        _observed_fixed(y, 6, 19),    # Juneteenth
        _observed_fixed(y, 7, 4),     # Independence Day
        _nth_weekday(y, 9, 0, 1),     # Labor Day (1st Mon Sep)
        _nth_weekday(y, 11, 3, 4),    # Thanksgiving (4th Thu Nov)
        _observed_fixed(y, 12, 25),   # Christmas
    }
    return d in holidays


def check_rth_window(now_et: datetime) -> Tuple[bool, str]:
    """
    护栏 1：常规交易时段锁（RTH Lock）。
    要求美东时间必须在周一（若周一为美股法定假日则顺延至周二）09:35 ~ 11:00 ET 之间。
    """
    d = now_et.date()
    wd = d.weekday()  # 0=Mon, 1=Tue ... 6=Sun
    if is_nyse_holiday(d):
        return False, f"美东日期 {d} 为 NYSE 法定休市日，禁止下单"

    is_first_trading_day = (wd == 0) or (wd == 1 and is_nyse_holiday(d - timedelta(days=1)))
    if not is_first_trading_day:
        wd_names = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
        return (
            False,
            f"当前美东时间为 {d} ({wd_names[wd]})，非周一（或休市顺延后的周二）首个交易日，RTH 锁拒绝执行",
        )

    cur_hhmm = (now_et.hour, now_et.minute)
    if not (RTH_START_HHMM <= cur_hhmm <= RTH_END_HHMM):
        return (
            False,
            f"当前美东时间 {now_et.strftime('%H:%M')} ET 不在允许的常规盘执行窗口 "
            f"{RTH_START_HHMM[0]:02d}:{RTH_START_HHMM[1]:02d}~{RTH_END_HHMM[0]:02d}:{RTH_END_HHMM[1]:02d} ET 内（严禁盘前/盘后/夜盘下单）",
        )

    return True, f"通过 RTH 常规交易时段锁（美东 {now_et.strftime('%Y-%m-%d %H:%M')} ET）"


def get_et_week_key(now_et: datetime) -> str:
    iso = now_et.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


# =============================================================================
# 三、模式 A：周五收盘信号计算（--mode signal）-> 生成 pending_plan.json
# =============================================================================
def run_signal_mode(settings: RuntimeSettings, force_refresh: bool, run_id: str) -> None:
    symbols = get_pool_symbols()
    names = get_pool_names()
    static_weights = {s: float(US_LIVE_POOL[s]["weight"]) for s in symbols}
    state = load_or_init_state(settings)

    print("=" * 98)
    print(f"{BOLD}{CYAN}📡 Binance US ETF v2.0 — 周五收盘信号扫描 (--mode signal){RESET}")
    print("=" * 98)
    print(
        f"冻结规则: MA{LONG_MA}(±{int(BUFFER_PCT*100)}%) | {ATR_STOP_MULT}×ATR({ATR_WINDOW})移动止损 | "
        f"{COOLDOWN_DAYS}日冷静期 | {VOL_WINDOW}日波动率倒数配仓 | 首周五偏离>{int(REBALANCE_DRIFT_THRESHOLD*100)}%调仓"
    )

    # 1. 拉取外部复权日线（数据与执行分离，免疫拆股跳价）
    us_data: Dict[str, pd.DataFrame] = {
        s: load_us_etf(s, force_refresh=force_refresh) for s in symbols
    }

    # 2. 尝试从币安同步真实账户余额与重建持仓（若无 Key 则回退本地模拟账本）
    data_source_note = "本地模拟账本 (state.json)"
    cash_usd = float(state.get("sim_cash_usd", settings.sim_init_cash_usd))
    live_holdings: Dict[str, Decimal] = {
        s: Decimal(str(state["positions"][s].get("shares") or "0")) for s in symbols
    }
    if settings.has_credentials:
        try:
            client = BinanceStocksClient(settings)
            bal = (
                client.get_funding_usdc_balance()
                if settings.wallet_type == "CARD"
                else client.get_spot_usdc_balance()
            )
            cash_usd = float(bal["free"])
            reconstructed = client.reconstruct_equity_holdings()
            live_holdings = {s: reconstructed.get(s, Decimal("0")) for s in symbols}
            data_source_note = f"币安真实账户 ({settings.wallet_type} 可用 USDC + 成交重建持仓)"
            # 同步更新 state.json 的股数
            for s in symbols:
                state["positions"][s]["shares"] = decimal_to_plain_str(live_holdings[s])
                if live_holdings[s] <= Decimal("1e-9"):
                    state["positions"][s]["peak_close"] = None
                    state["positions"][s]["buy_date"] = None
        except Exception as exc:
            print(f"{YELLOW}⚠️ 同步币安真实账户失败，暂用本地 state.json 估值生成信号: {exc}{RESET}")

    # 3. 检查行情日期新鲜度与是否为本月首个评估周五
    latest_dates = {s: us_data[s].index[-1] for s in symbols}
    min_latest = min(latest_dates.values())
    max_latest = max(latest_dates.values())
    now_et = datetime.now(ET_TZ)
    print(f"\n  账户估值来源: {data_source_note}")
    print(
        "  外部复权日线最新日期 -> "
        + " | ".join(f"{s}: {latest_dates[s].strftime('%Y-%m-%d')}" for s in symbols)
    )
    if min_latest != max_latest:
        print(f"  {RED}⚠️ 警告：各标的最新行情日期不一致，请核实！{RESET}")
    if min_latest.weekday() != 4:
        print(f"  {YELLOW}⚠️ 提示：最新日线日期 {min_latest.strftime('%Y-%m-%d')} 不是周五（若周五为美股休市日可按当周最后一个交易日参考）。{RESET}")

    ref_idx = us_data[symbols[0]].index
    prior_fridays_in_month = ref_idx[
        (ref_idx.year == min_latest.year)
        & (ref_idx.month == min_latest.month)
        & (ref_idx < min_latest)
        & (ref_idx.day_of_week == 4)
    ]
    is_first_friday = (min_latest.weekday() == 4) and (len(prior_fridays_in_month) == 0)

    # 4. 计算技术指标并更新持仓期最高收盘价
    ind_map = {s: _prepare_indicators(us_data[s], DEFAULT_STRATEGY_CONFIG) for s in symbols}
    latest_closes = {s: float(ind_map[s]["close"].iloc[-1]) for s in symbols}

    for s in symbols:
        pos = state["positions"][s]
        qty = live_holdings[s]
        if qty > Decimal("1e-9"):
            buy_date_str = pos.get("buy_date")
            old_peak = pos.get("peak_close")
            if buy_date_str:
                sub = ind_map[s].loc[ind_map[s].index >= pd.Timestamp(buy_date_str), "close"]
                new_peak = float(sub.max()) if not sub.empty else max(float(old_peak or 0.0), latest_closes[s])
            else:
                new_peak = max(float(old_peak or 0.0), latest_closes[s])
            pos["peak_close"] = round(new_peak, 4)
    save_state(state)

    # 5. 计算目标权重（60 日波动率倒数）与操作意图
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
    rows: List[dict] = []

    for s in symbols:
        df_s = ind_map[s]
        pos = state["positions"][s]
        c = latest_closes[s]
        ml = float(df_s["ma_long"].iloc[-1])
        av = float(df_s["atr"].iloc[-1])
        qty = live_holdings[s]
        cur_w = (cur_vals[s] / total_equity) if total_equity > 0 else 0.0
        tgt_w = base_target_w[s]

        buy_line = ml * (1.0 + BUFFER_PCT)
        sell_line = ml * (1.0 - BUFFER_PCT)

        cooldown_left = 0
        last_stop = pos.get("last_stop_date")
        if last_stop and qty <= Decimal("1e-9"):
            days_after = int((df_s.index > pd.Timestamp(last_stop)).sum())
            cooldown_left = max(0, COOLDOWN_DAYS - days_after)

        if qty <= Decimal("1e-9"):
            dist_ma = (c / buy_line - 1.0) * 100.0
            ma_str = f"距买线 {dist_ma:+.2f}%"
            atr_str = f"参考宽 -{ATR_STOP_MULT * av / c * 100:.1f}%"
            if cooldown_left > 0:
                decision = f"空仓观望(冷静剩{cooldown_left}天)"
            elif c > buy_line:
                decision = "【新买入】"
                intents.append(
                    {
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
                decision = "空仓观望"
        else:
            peak = float(pos.get("peak_close") or c)
            stop_px = peak - ATR_STOP_MULT * av
            dist_ma = (c / sell_line - 1.0) * 100.0
            dist_atr = (c / stop_px - 1.0) * 100.0
            ma_str = f"距卖线 {dist_ma:+.2f}%"
            atr_str = f"{stop_px:.2f} ({dist_atr:+.2f}%)"

            if c < stop_px:
                decision = "【清仓卖出:ATR止损】"
                intents.append(
                    {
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
                drift = cur_w - tgt_w
                if is_first_friday and abs(drift) > REBALANCE_DRIFT_THRESHOLD:
                    if drift > REBALANCE_DRIFT_THRESHOLD:
                        trim_usd = (cur_w - tgt_w) * total_equity
                        decision = "【月度调仓减仓】"
                        intents.append(
                            {
                                "symbol": s,
                                "name": names[s],
                                "side": "SELL",
                                "action_type": "REBALANCE_TRIM",
                                "sell_all": False,
                                "target_weight": round(tgt_w, 6),
                                "target_usd": round(trim_usd, 2),
                                "ref_close": round(c, 4),
                                "reason": f"首周五偏离调仓：实际 {cur_w*100:.1f}% > 目标 {tgt_w*100:.1f}%",
                                "is_stop_loss": False,
                            }
                        )
                    else:
                        add_usd = (tgt_w - cur_w) * total_equity
                        decision = "【月度调仓加仓】"
                        intents.append(
                            {
                                "symbol": s,
                                "name": names[s],
                                "side": "BUY",
                                "action_type": "REBALANCE_ADD",
                                "target_weight": round(tgt_w, 6),
                                "target_usd": round(add_usd, 2),
                                "ref_close": round(c, 4),
                                "reason": f"首周五偏离调仓：实际 {cur_w*100:.1f}% < 目标 {tgt_w*100:.1f}%",
                                "is_stop_loss": False,
                            }
                        )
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

    # 6. 保存 pending_plan.json（严格按先卖后买排序）
    intents.sort(key=lambda x: (0 if x["side"] == "SELL" else 1, x["symbol"]))
    plan = {
        "schema_version": "2.0-binance-us",
        "plan_id": f"plan_{min_latest.strftime('%Y%m%d')}_{run_id[:8]}",
        "generated_at_bj": datetime.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "generated_at_et": now_et.strftime("%Y-%m-%d %H:%M:%S"),
        "signal_date": min_latest.strftime("%Y-%m-%d"),
        "is_first_friday_of_month": is_first_friday,
        "valuation_snapshot": {
            "source": data_source_note,
            "cash_usd": round(cash_usd, 2),
            "positions_usd": round(total_pos_val, 2),
            "total_equity_usd": round(total_equity, 2),
        },
        "target_weights_if_active": {s: round(base_target_w[s], 6) for s in symbols},
        "intents": intents,
    }
    with open(PENDING_PLAN_FILE, "w", encoding="utf-8") as f:
        json.dump(plan, f, ensure_ascii=False, indent=2)

    # 7. 打印终端清单 + 审计日志 + 富信息飞书卡片推送
    print("\n" + "-" * 98)
    print(
        f"  总资产估值: {BOLD}${total_equity:,.2f}{RESET} | 持仓: ${total_pos_val:,.2f} | "
        f"可用 USDC: ${cash_usd:,.2f} | 本月首周五调仓: {'开启(±5%)' if is_first_friday else '关闭(普通周五)'}"
    )
    print("-" * 98)
    print(tabulate(pd.DataFrame(rows), headers="keys", tablefmt="github", showindex=False))

    print(f"\n{BOLD}📋 已生成下周一执行计划 -> {PENDING_PLAN_FILE}{RESET}")
    rebal_label = "开启（本月首个评估周五，偏离>5%调仓）" if is_first_friday else "关闭（普通周五，仅买卖/止损）"
    pos_pct = (total_pos_val / total_equity * 100.0) if total_equity > 0 else 0.0
    summary_lines = [
        f"**📅 信号基准日**：`{plan['signal_date']}`（计划号 `{plan['plan_id']}`）",
        f"**💰 账户快照**：总资产 **${total_equity:,.2f}** ｜ 持仓 ${total_pos_val:,.2f}（{pos_pct:.1f}%）｜ 可用 USDC **${cash_usd:,.2f}**",
        f"**🔁 月度调仓**：{rebal_label}",
        "---",
        "**📊 4 只标的逐项体检**：",
    ]
    for r in rows:
        summary_lines.append(
            f"• **{r['标的']}**｜收 `{r['最新收盘(USD)']}`｜{r['MA200±2%位置']}｜ATR `{r['4.5×ATR止损价']}`｜"
            f"冷静 `{r['冷静期']}`｜权重 `{r['当前权重']} → {r['目标权重']}`｜**{r['决策']}**"
        )
    summary_lines.append("---")
    if not intents:
        print(f"  {GREEN}✅ 本周无任何买卖操作指令。{RESET}")
        summary_lines.append("**🎯 下周一操作计划**：✅ 本周无任何买卖操作，保持现状即可。")
    else:
        summary_lines.append(f"**🎯 下周一操作计划（共 {len(intents)} 笔）**：")
        for i, it in enumerate(intents, 1):
            w_pct = float(it.get("target_weight", 0.0)) * 100.0
            line = (
                f"  {i}. [{it['side']}] {it['symbol']} ({it['action_type']}) "
                f"目标占比 {w_pct:.1f}% (当前估值约 ${it['target_usd']:,.2f}) — {it['reason']}"
            )
            print(line)
            summary_lines.append(
                f"{i}. **[{it['side']}] {it['symbol']} {it['name']}**：目标占比 **{w_pct:.1f}%**（按当前余额约 `${it['target_usd']:,.2f}`）\n"
                f"   └ 理由：{it['reason']}"
            )

    append_audit(
        run_id=run_id,
        mode="signal",
        event="SIGNAL_PLAN_CREATED",
        status="OK",
        detail=f"signal_date={plan['signal_date']}, intents={len(intents)}, first_friday={is_first_friday}",
    )
    pushed = send_webhook(
        settings.webhook_url,
        title=f"📡 美股ETF v2.0 周五信号报告 ({plan['signal_date']})",
        body="\n".join(summary_lines),
        proxies=settings.proxies,
        template="blue",
    )
    if settings.webhook_url:
        print(f"  [Webhook 通知] {'✅ 已推送' if pushed else '⚠️ 推送失败'}")
    print("=" * 98)


# =============================================================================
# 四、模式 B/C：执行引擎（--mode execute --dry-run / --live）+ 6 道保命护栏
# =============================================================================
def _poll_order_filled(
    client: BinanceStocksClient,
    order_id: str,
    timeout_sec: int = 45,
    poll_interval: float = 3.0,
) -> Dict[str, Any]:
    """轮询单笔订单详情直至终态（FILLED / CANCELED / EXPIRED / REJECTED）或超时。"""
    deadline = time.time() + timeout_sec
    last_detail: Dict[str, Any] = {}
    terminal = {"FILLED", "CANCELED", "EXPIRED", "REJECTED"}
    while time.time() < deadline:
        last_detail = client.get_order_detail(order_id=order_id) or {}
        st = str(last_detail.get("status", "")).upper()
        if st in terminal:
            return last_detail
        time.sleep(poll_interval)
    return last_detail


def run_execute_mode(
    settings: RuntimeSettings,
    is_live: bool,
    offline_sim: bool,
    run_id: str,
) -> None:
    mode_tag = "execute:LIVE" if is_live else "execute:DRY_RUN"
    now_et = datetime.now(ET_TZ)
    week_key = get_et_week_key(now_et)
    state = load_or_init_state(settings)

    print("=" * 98)
    if is_live:
        print(f"{BOLD}{RED}🚨 Binance US ETF v2.0 — 实盘执行模式 (--mode execute --live) 🚨{RESET}")
    else:
        print(f"{BOLD}{CYAN}🛡️  Binance US ETF v2.0 — 安全模拟执行 (--mode execute --dry-run，绝不发真实订单){RESET}")
    print("=" * 98)

    # 基础检查：必须先存在 pending_plan.json
    if not PENDING_PLAN_FILE.exists():
        msg = f"未找到 {PENDING_PLAN_FILE.name}，请先在周五收盘后运行 --mode signal 生成执行计划！"
        print(f"{RED}❌ {msg}{RESET}")
        append_audit(run_id, mode_tag, "PLAN_MISSING", "ABORT", msg)
        return

    with open(PENDING_PLAN_FILE, "r", encoding="utf-8") as f:
        plan = json.load(f)

    intents: List[dict] = plan.get("intents") or []
    signal_date = pd.Timestamp(plan["signal_date"]).date()
    plan_age_days = (now_et.date() - signal_date).days
    print(f"读取计划: {plan['plan_id']} | 信号日: {plan['signal_date']} (距今 {plan_age_days} 天) | 拟执行指令: {len(intents)} 笔")

    if not intents:
        print(f"{GREEN}✅ 执行计划内无任何买卖指令，安全结束。{RESET}")
        append_audit(run_id, mode_tag, "NO_INTENTS", "OK", "本周无操作指令")
        return

    # -------------------------------------------------------------------------
    # 护栏 1 & 2 检查（实时评估；--live 下任一失败直接硬中止，--dry-run 下标黄提示以便演练）
    # -------------------------------------------------------------------------
    rth_ok, rth_msg = check_rth_window(now_et)
    week_already_done = week_key in (state.get("executed_weeks") or {})
    plan_too_stale = plan_age_days > 5

    print(f"\n{BOLD}【6 道保命护栏预检】{RESET}")
    print(f"  [护栏1 常规交易时段锁] {'✅ ' + rth_msg if rth_ok else '❌ ' + rth_msg}")
    if plan_too_stale:
        print(f"  [计划新鲜度检查]      ❌ 计划已超过 5 天（信号日 {plan['signal_date']}），禁止拿过期计划下单！")
    print(
        f"  [护栏2 本周幂等防重锁] "
        f"{'❌ 本周 ' + week_key + ' 已执行过，禁止重复下单！' if week_already_done else '✅ 本周 ' + week_key + ' 尚未执行'}"
    )
    print(
        f"  [护栏3 限价与点差保护] 仅发 LIMIT (RTH/DAY)，买=卖一×1.002，卖=买一×0.998，点差>{EXEC_SPREAD_BLOCK_PCT*100:.1f}%暂停"
    )
    print(
        f"  [护栏4 单笔/总单熔断]  单笔硬上限 ${settings.max_order_usd:,.2f} | 总买入硬上限 ${settings.max_total_order_usd:,.2f}"
    )

    if is_live:
        if offline_sim:
            raise RuntimeError("--live 实盘模式严禁与 --offline-sim 同时使用！")
        if not settings.has_credentials:
            msg = "实盘模式缺少有效的 BINANCE_API_KEY / BINANCE_API_SECRET，强制中止！"
            print(f"\n{RED}🛑 {msg}{RESET}")
            append_audit(run_id, mode_tag, "GUARDRAIL_CREDS", "BLOCKED", msg)
            send_webhook(settings.webhook_url, "美股实盘中止", msg, settings.proxies)
            return
        if not rth_ok:
            print(f"\n{RED}🛑 [护栏1拦截] {rth_msg}{RESET}")
            append_audit(run_id, mode_tag, "GUARDRAIL_RTH", "BLOCKED", rth_msg)
            send_webhook(settings.webhook_url, "美股实盘被RTH锁拦截", rth_msg, settings.proxies)
            return
        if plan_too_stale:
            msg = f"计划文件过于陈旧（信号日 {plan['signal_date']}，距今 {plan_age_days} 天），强制中止！"
            print(f"\n{RED}🛑 {msg}{RESET}")
            append_audit(run_id, mode_tag, "GUARDRAIL_STALE_PLAN", "BLOCKED", msg)
            send_webhook(settings.webhook_url, "美股实盘被过期计划拦截", msg, settings.proxies)
            return
        if week_already_done:
            msg = f"本周 ({week_key}) 已有执行记录，幂等防重锁拒绝重复运行！"
            print(f"\n{RED}🛑 [护栏2拦截] {msg}{RESET}")
            append_audit(run_id, mode_tag, "GUARDRAIL_IDEMPOTENCY", "BLOCKED", msg)
            send_webhook(settings.webhook_url, "美股实盘被防重锁拦截", msg, settings.proxies)
            return
    else:
        if not rth_ok or week_already_done or plan_too_stale:
            print(f"  {YELLOW}ℹ️  当前为 --dry-run 模拟模式，已展示上述护栏拦截状态并继续演练拟下单参数。{RESET}")

    # -------------------------------------------------------------------------
    # 连接币安查询真实余额 / 挂单 / 规则 / 实时盘口（--dry-run 无 Key 时允许离线模拟）
    # -------------------------------------------------------------------------
    use_mock = (not is_live) and (offline_sim or not settings.has_credentials)
    client: Optional[BinanceStocksClient] = None
    rules_map: Dict[str, dict] = {}
    free_usdc = Decimal(str(state.get("sim_cash_usd", settings.sim_init_cash_usd)))
    live_holdings: Dict[str, Decimal] = {
        s: Decimal(str(state["positions"][s].get("shares") or "0")) for s in get_pool_symbols()
    }

    if use_mock:
        print(
            f"\n{YELLOW}⚠️ [离线模拟模式] 当前未配置真实 API Key（或指定了 --offline-sim），"
            f"使用本地缓存收盘价构造模拟盘口（点差 0.05%）进行 --dry-run 全链路逻辑验证。{RESET}"
        )
        for s in get_pool_symbols():
            rules_map[s] = {
                "symbol": s,
                "tradability": "BUY_SELL",
                "fractionable": True,
                "stepSize": "0.0001",
                "minQty": "0.0001",
                "maxQty": "100000",
                "minNotional": "5",
                "maxNotional": "100000",
            }
    else:
        client = BinanceStocksClient(settings)
        # 护栏 2b：检查未成交挂单
        open_orders = client.get_open_orders()
        if open_orders:
            msg = f"检测到账户存在 {len(open_orders)} 笔未成交美股挂单，安全中止！请人工处理后再试。"
            print(f"\n{RED}🛑 [护栏2b拦截] {msg}{RESET}")
            append_audit(run_id, mode_tag, "GUARDRAIL_OPEN_ORDERS", "BLOCKED", msg)
            send_webhook(settings.webhook_url, "美股实盘被挂单锁拦截", msg, settings.proxies)
            if is_live:
                return

        bal = (
            client.get_funding_usdc_balance()
            if settings.wallet_type == "CARD"
            else client.get_spot_usdc_balance()
        )
        free_usdc = bal["free"]
        reconstructed = client.reconstruct_equity_holdings()
        live_holdings = {s: reconstructed.get(s, Decimal("0")) for s in get_pool_symbols()}
        rules_map = client.get_symbol_rules_map()
        print(
            f"\n  ✅ 已拉取币安实时状态 | {settings.wallet_type} 可用 USDC: ${free_usdc:,.2f} | "
            f"未成交挂单: {len(open_orders)} 笔"
        )

    def _get_live_or_mock_quote(sym: str, ref_close: float) -> Tuple[Decimal, Decimal, float]:
        if use_mock:
            mid = Decimal(str(ref_close))
            bid = (mid * Decimal("0.99975")).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
            ask = (mid * Decimal("1.00025")).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
            if ask <= bid:
                ask = bid + Decimal("0.01")
        else:
            assert client is not None
            q = client.get_quote(sym)
            if not q or not q.get("bidPrice") or not q.get("askPrice"):
                raise RuntimeError(f"{sym} 实时报价为空（可能处于非交易时段）")
            bid = Decimal(str(q["bidPrice"]))
            ask = Decimal(str(q["askPrice"]))
        if bid <= 0 or ask <= 0 or ask < bid:
            raise RuntimeError(f"{sym} 盘口异常: bid={bid}, ask={ask}")
        mid = (bid + ask) / Decimal("2")
        spread = float((ask - bid) / mid)
        return bid, ask, spread

    # -------------------------------------------------------------------------
    # 护栏 5：先卖后买（阶段一：执行全部 SELL 指令）
    # -------------------------------------------------------------------------
    sell_intents = [x for x in intents if x["side"] == "SELL"]
    buy_intents = [x for x in intents if x["side"] == "BUY"]
    now_bj_str = datetime.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M")
    now_et_str = now_et.strftime("%Y-%m-%d %H:%M")
    hold_summary = (
        ", ".join(f"{s}:{decimal_to_plain_str(q)}" for s, q in live_holdings.items() if q > Decimal("1e-9"))
        or "全空仓 (0)"
    )
    audit_summary_lines: List[str] = [
        f"**🕒 运行时间**：北京 `{now_bj_str}` ｜ 美东 `{now_et_str} ET`",
        f"**📋 计划信息**：`{plan['plan_id']}`（信号日 `{plan['signal_date']}`，周次 `{week_key}`，指令 `{len(intents)}` 笔）",
        f"**💰 币安实时账户**：`{settings.wallet_type}` 可用 USDC **${free_usdc:,.2f}** ｜ 当前持仓 `{hold_summary}`",
        "---",
        "**🛡️ 6 道安全护栏体检**：",
        f"• 护栏1 常规盘锁：{'✅ 通过' if rth_ok else '❌ 未通过'}（{rth_msg}）",
        f"• 护栏2 幂等防重：{'❌ 本周已执行' if week_already_done else '✅ 本周未执行'} ｜ 计划新鲜度：{'❌ 过期' if plan_too_stale else '✅ 正常'}",
        f"• 护栏3 限价点差：仅 LIMIT (RTH/DAY)，买=卖一×1.002 / 卖=买一×0.998，点差 > `{EXEC_SPREAD_BLOCK_PCT*100:.1f}%` 熔断",
        f"• 护栏4 资金熔断：单笔上限 `${settings.max_order_usd:,.0f}` ｜ 总买入上限 `${settings.max_total_order_usd:,.0f}`",
        "---",
        "**🎯 逐笔盘口与执行结果**：",
    ]
    executed_any_live_order = False

    if sell_intents:
        print(f"\n{BOLD}【阶段一：执行卖出指令（共 {len(sell_intents)} 笔）】{RESET}")
        for it in sell_intents:
            sym = it["symbol"]
            rule = rules_map.get(sym)
            if not rule or rule.get("tradability") not in {"BUY_SELL", "SELL"}:
                msg = f"{sym} 当前不可卖出 (tradability={(rule or {}).get('tradability')})，跳过"
                print(f"  {RED}🛑 {msg}{RESET}")
                append_audit(run_id, mode_tag, "ORDER_BLOCKED", "BLOCKED", msg, symbol=sym, side="SELL")
                audit_summary_lines.append(f"[拦截] {msg}")
                continue

            try:
                bid, ask, spread = _get_live_or_mock_quote(sym, float(it["ref_close"]))
            except Exception as exc:
                msg = f"{sym} 获取报价失败，暂停卖出: {exc}"
                print(f"  {RED}🛑 {msg}{RESET}")
                append_audit(run_id, mode_tag, "QUOTE_FAILED", "BLOCKED", msg, symbol=sym, side="SELL")
                audit_summary_lines.append(f"[报价异常] {msg}")
                continue

            if spread > EXEC_SPREAD_BLOCK_PCT:
                msg = f"{sym} 买卖点差 {spread*100:.3f}% 超过 {EXEC_SPREAD_BLOCK_PCT*100:.1f}% 熔断线，暂停卖出！"
                print(f"  {RED}🛑 [护栏3拦截] {msg}{RESET}")
                append_audit(
                    run_id, mode_tag, "GUARDRAIL_SPREAD", "BLOCKED", msg,
                    symbol=sym, side="SELL", spread_pct=f"{spread*100:.3f}%",
                )
                audit_summary_lines.append(f"[护栏3拦截] {msg}")
                continue

            limit_px_str = format_limit_price(bid * Decimal(str(1.0 - LIMIT_SELL_SLIPPAGE)), "SELL")
            limit_px = Decimal(limit_px_str)
            step_size = str(rule.get("stepSize") or "0.0001")
            held_qty = live_holdings.get(sym, Decimal("0"))
            if it.get("sell_all"):
                # 碎股清仓保护：向下对齐步长
                raw_qty = held_qty
            else:
                raw_qty = min(held_qty, Decimal(str(it["target_usd"])) / limit_px)

            qty_aligned = align_quantity_to_step(raw_qty, step_size)
            notional = float(qty_aligned * limit_px)
            min_notional = float(rule.get("minNotional") or 0)

            if qty_aligned <= 0 or notional < min_notional:
                msg = f"{sym} 拟卖出数量 {qty_aligned} (约 ${notional:.2f}) 低于最小金额 ${min_notional:.2f}，跳过"
                print(f"  {YELLOW}⚠️ {msg}{RESET}")
                append_audit(run_id, mode_tag, "ORDER_SKIPPED", "SKIPPED", msg, symbol=sym, side="SELL")
                audit_summary_lines.append(f"[跳过] {msg}")
                continue

            if notional > settings.max_order_usd:
                msg = f"{sym} 卖出金额 ${notional:,.2f} 超过单笔硬熔断上限 ${settings.max_order_usd:,.2f}，拒绝发单！"
                print(f"  {RED}🛑 [护栏4拦截] {msg}{RESET}")
                append_audit(
                    run_id, mode_tag, "GUARDRAIL_MAX_USD", "BLOCKED", msg,
                    symbol=sym, side="SELL", quantity=decimal_to_plain_str(qty_aligned),
                    limit_price=limit_px_str, notional_usd=f"{notional:.2f}",
                )
                audit_summary_lines.append(f"[护栏4拦截] {msg}")
                continue

            qty_str = decimal_to_plain_str(qty_aligned)
            if not is_live:
                print(
                    f"  [DRY-RUN 拟卖出] {sym} LIMIT SELL | 数量={qty_str} | 限价=${limit_px_str} "
                    f"(Bid=${bid:.2f}, 点差={spread*100:.3f}%) | 预计回款=${notional:,.2f} | 原因={it['reason']}"
                )
                append_audit(
                    run_id, mode_tag, "DRY_RUN_ORDER", "SIMULATED", it["reason"],
                    symbol=sym, side="SELL", quantity=qty_str, limit_price=limit_px_str,
                    notional_usd=f"{notional:.2f}", spread_pct=f"{spread*100:.3f}%",
                )
                audit_summary_lines.append(f"[模拟卖] {sym} qty={qty_str} @ ${limit_px_str} (${notional:,.2f})")
            else:
                assert client is not None
                cid = f"v2s_{uuid.uuid4().hex[:30]}"
                ack = client.place_limit_order(
                    symbol=sym,
                    side="SELL",
                    price_str=limit_px_str,
                    quantity_str=qty_str,
                    trading_session="RTH",
                    time_in_force="DAY",
                    quote_asset="USDC",
                    client_order_id=cid,
                )
                oid = str(ack.get("orderId", "-"))
                ack_status = str(ack.get("status", "UNKNOWN"))
                print(f"  🚀 [实盘已发卖单] {sym} qty={qty_str} @ ${limit_px_str} -> ack={ack_status}, orderId={oid}")
                if ack_status == "S" and oid != "-":
                    executed_any_live_order = True
                    detail = _poll_order_filled(client, oid, timeout_sec=45)
                    final_st = str(detail.get("status", "UNKNOWN"))
                    print(f"     -> 卖单轮询状态: {final_st}, filledQty={detail.get('filledQty')}, avgPrice={detail.get('avgFilledPrice')}")
                    append_audit(
                        run_id, mode_tag, "LIVE_ORDER_SELL", final_st, it["reason"],
                        symbol=sym, side="SELL", quantity=qty_str, limit_price=limit_px_str,
                        notional_usd=f"{notional:.2f}", spread_pct=f"{spread*100:.3f}%", order_id=oid,
                    )
                    audit_summary_lines.append(f"[实盘卖] {sym} {final_st} qty={qty_str} @ ${limit_px_str}")
                    if final_st == "FILLED" and it.get("sell_all"):
                        state["positions"][sym]["shares"] = "0"
                        state["positions"][sym]["peak_close"] = None
                        state["positions"][sym]["buy_date"] = None
                        if it.get("is_stop_loss"):
                            state["positions"][sym]["last_stop_date"] = now_et.strftime("%Y-%m-%d")
                else:
                    append_audit(
                        run_id, mode_tag, "LIVE_ORDER_SELL_FAILED", ack_status, str(ack),
                        symbol=sym, side="SELL", quantity=qty_str, limit_price=limit_px_str,
                        notional_usd=f"{notional:.2f}", order_id=oid,
                    )

        # 实盘卖出后重新查询可用已交割 USDC（防美股 T+1 交割未到账透支）
        if is_live and client is not None:
            bal_after = (
                client.get_funding_usdc_balance()
                if settings.wallet_type == "CARD"
                else client.get_spot_usdc_balance()
            )
            free_usdc = bal_after["free"]
            print(f"  🔄 卖出后重查可用已交割 USDC ({settings.wallet_type}): ${free_usdc:,.2f}")

    # -------------------------------------------------------------------------
    # 护栏 5：阶段二：在可用已交割余额内执行 BUY 指令（严禁透支/杠杆）
    # -------------------------------------------------------------------------
    if buy_intents:
        print(f"\n{BOLD}【阶段二：执行买入指令（共 {len(buy_intents)} 笔，当前可用 USDC=${free_usdc:,.2f}）】{RESET}")
        # 动态按执行时最新实时总权益重算 NEW_ENTRY 预算（兼容周末/周一早刚划入 USDC 的场景）
        ref_pos_usd = float((plan.get("valuation_snapshot") or {}).get("positions_usd", 0.0))
        live_est_equity = float(free_usdc) + ref_pos_usd
        for it in buy_intents:
            if it.get("action_type") == "NEW_ENTRY" and live_est_equity > 0 and float(it.get("target_weight") or 0) > 0:
                it["target_usd"] = round(live_est_equity * float(it["target_weight"]), 2)

        spendable_usd = float(free_usdc) * (1.0 - BUY_FEE_RESERVE_RATIO)
        total_desired_buy = sum(float(it["target_usd"]) for it in buy_intents)

        # 护栏 4b：总买入上限校验
        if total_desired_buy > settings.max_total_order_usd:
            msg = (
                f"本次总买入目标 ${total_desired_buy:,.2f} 超过总资金熔断上限 ${settings.max_total_order_usd:,.2f}，"
                f"拒绝执行买入阶段！"
            )
            print(f"  {RED}🛑 [护栏4拦截] {msg}{RESET}")
            append_audit(run_id, mode_tag, "GUARDRAIL_MAX_TOTAL_USD", "BLOCKED", msg, side="BUY")
            audit_summary_lines.append(f"[护栏4拦截] {msg}")
            buy_intents = []

        buy_scale = min(1.0, spendable_usd / total_desired_buy) if total_desired_buy > 1e-6 else 0.0
        if buy_intents and buy_scale < 0.999:
            msg_scale = (
                f"可用资金(${spendable_usd:,.2f})不足拟买总额(${total_desired_buy:,.2f})，按 {buy_scale*100:.1f}% 缩减"
            )
            print(f"  {YELLOW}⚠️ [护栏5资金校验] {msg_scale}（绝不透支）{RESET}")
            audit_summary_lines.append(f"[护栏5提示] {msg_scale}")

        for it in buy_intents:
            sym = it["symbol"]
            rule = rules_map.get(sym)
            if not rule or rule.get("tradability") not in {"BUY_SELL", "BUY"}:
                msg = f"{sym} 当前不可买入 (tradability={(rule or {}).get('tradability')})，跳过"
                print(f"  {RED}🛑 {msg}{RESET}")
                append_audit(run_id, mode_tag, "ORDER_BLOCKED", "BLOCKED", msg, symbol=sym, side="BUY")
                audit_summary_lines.append(f"[拦截] {msg}")
                continue

            try:
                bid, ask, spread = _get_live_or_mock_quote(sym, float(it["ref_close"]))
            except Exception as exc:
                msg = f"{sym} 获取报价失败，暂停买入: {exc}"
                print(f"  {RED}🛑 {msg}{RESET}")
                append_audit(run_id, mode_tag, "QUOTE_FAILED", "BLOCKED", msg, symbol=sym, side="BUY")
                audit_summary_lines.append(f"[报价异常] {msg}")
                continue

            if spread > EXEC_SPREAD_BLOCK_PCT:
                msg = f"{sym} 买卖点差 {spread*100:.3f}% 超过 {EXEC_SPREAD_BLOCK_PCT*100:.1f}% 熔断线，暂停买入！"
                print(f"  {RED}🛑 [护栏3拦截] {msg}{RESET}")
                append_audit(
                    run_id, mode_tag, "GUARDRAIL_SPREAD", "BLOCKED", msg,
                    symbol=sym, side="BUY", spread_pct=f"{spread*100:.3f}%",
                )
                audit_summary_lines.append(
                    f"• 🛑 **[BUY] {sym} 被护栏3拦截**：实时盘口 Bid=`${bid:.2f}` / Ask=`${ask:.2f}`，"
                    f"点差 **`{spread*100:.3f}%`** > `{EXEC_SPREAD_BLOCK_PCT*100:.1f}%`，已暂停买入"
                )
                continue

            limit_px_str = format_limit_price(ask * Decimal(str(1.0 + LIMIT_BUY_SLIPPAGE)), "BUY")
            limit_px = Decimal(limit_px_str)
            alloc_usd = float(it["target_usd"]) * buy_scale

            # 护栏 4a：单笔金额熔断上限
            if alloc_usd > settings.max_order_usd:
                msg = (
                    f"{sym} 单笔买入预算 ${alloc_usd:,.2f} 超过硬熔断上限 ${settings.max_order_usd:,.2f}，"
                    f"拒绝发单！（如确认本金已扩大，请调高 .env 中的 MAX_ORDER_USD）"
                )
                print(f"  {RED}🛑 [护栏4拦截] {msg}{RESET}")
                append_audit(
                    run_id, mode_tag, "GUARDRAIL_MAX_USD", "BLOCKED", msg,
                    symbol=sym, side="BUY", limit_price=limit_px_str, notional_usd=f"{alloc_usd:.2f}",
                )
                audit_summary_lines.append(f"[护栏4拦截] {sym} 超单笔上限 ${settings.max_order_usd:,.0f}")
                continue

            # 若标的常规盘不支持碎股，强制按 1 股整数步长向下取整
            step_size = str(rule.get("stepSize") or "0.0001") if rule.get("fractionable", True) else "1"
            qty_aligned = align_quantity_to_step(Decimal(str(alloc_usd)) / limit_px, step_size)
            notional = float(qty_aligned * limit_px)
            min_notional = float(rule.get("minNotional") or 5.0)
            min_qty = Decimal(str(rule.get("minQty") or "0"))

            if qty_aligned <= 0 or qty_aligned < min_qty or notional < min_notional:
                msg = f"{sym} 拟买入 {qty_aligned} 股 (约 ${notional:.2f}) 低于平台最小门槛 (${min_notional:.2f})，跳过"
                print(f"  {YELLOW}⚠️ {msg}{RESET}")
                append_audit(run_id, mode_tag, "ORDER_SKIPPED", "SKIPPED", msg, symbol=sym, side="BUY")
                audit_summary_lines.append(f"[跳过] {msg}")
                continue

            qty_str = decimal_to_plain_str(qty_aligned)
            if not is_live:
                print(
                    f"  [DRY-RUN 拟买入] {sym} LIMIT BUY  | 数量={qty_str} | 限价=${limit_px_str} "
                    f"(Ask=${ask:.2f}, 点差={spread*100:.3f}%) | 预计金额=${notional:,.2f} | "
                    f"session=RTH | TIF=DAY | quote=USDC | wallet={settings.wallet_type}"
                )
                print(f"                   原因: {it['reason']}")
                append_audit(
                    run_id, mode_tag, "DRY_RUN_ORDER", "SIMULATED", it["reason"],
                    symbol=sym, side="BUY", quantity=qty_str, limit_price=limit_px_str,
                    notional_usd=f"{notional:.2f}", spread_pct=f"{spread*100:.3f}%",
                )
                audit_summary_lines.append(
                    f"• 🟢 **[模拟买] {sym} LIMIT BUY**：数量 `{qty_str}` 股 @ 限价 `${limit_px_str}`"
                    f"（预计 **${notional:,.2f}**）\n"
                    f"  └ 实时盘口 Bid=`${bid:.2f}` / Ask=`${ask:.2f}`（点差 `{spread*100:.3f}%`）｜{it['reason']}"
                )
            else:
                assert client is not None
                cid = f"v2b_{uuid.uuid4().hex[:30]}"
                ack = client.place_limit_order(
                    symbol=sym,
                    side="BUY",
                    price_str=limit_px_str,
                    quantity_str=qty_str,
                    trading_session="RTH",
                    time_in_force="DAY",
                    quote_asset="USDC",
                    wallet_type=settings.wallet_type,
                    client_order_id=cid,
                )
                oid = str(ack.get("orderId", "-"))
                ack_status = str(ack.get("status", "UNKNOWN"))
                print(f"  🚀 [实盘已发买单] {sym} qty={qty_str} @ ${limit_px_str} -> ack={ack_status}, orderId={oid}")
                if ack_status == "S" and oid != "-":
                    executed_any_live_order = True
                    detail = _poll_order_filled(client, oid, timeout_sec=45)
                    final_st = str(detail.get("status", "UNKNOWN"))
                    print(f"     -> 买单轮询状态: {final_st}, filledQty={detail.get('filledQty')}, avgPrice={detail.get('avgFilledPrice')}")
                    append_audit(
                        run_id, mode_tag, "LIVE_ORDER_BUY", final_st, it["reason"],
                        symbol=sym, side="BUY", quantity=qty_str, limit_price=limit_px_str,
                        notional_usd=f"{notional:.2f}", spread_pct=f"{spread*100:.3f}%", order_id=oid,
                    )
                    audit_summary_lines.append(f"[实盘买] {sym} {final_st} qty={qty_str} @ ${limit_px_str}")
                    if final_st in {"FILLED", "PARTIALLY_FILLED"}:
                        filled_q = Decimal(str(detail.get("filledQty") or qty_str))
                        avg_p = float(detail.get("avgFilledPrice") or limit_px_str)
                        prev_q = Decimal(str(state["positions"][sym].get("shares") or "0"))
                        state["positions"][sym]["shares"] = decimal_to_plain_str(prev_q + filled_q)
                        if prev_q <= Decimal("1e-9"):
                            state["positions"][sym]["buy_date"] = now_et.strftime("%Y-%m-%d")
                            state["positions"][sym]["peak_close"] = round(avg_p, 4)
                            state["positions"][sym]["avg_cost"] = round(avg_p, 4)
                else:
                    append_audit(
                        run_id, mode_tag, "LIVE_ORDER_BUY_FAILED", ack_status, str(ack),
                        symbol=sym, side="BUY", quantity=qty_str, limit_price=limit_px_str,
                        notional_usd=f"{notional:.2f}", order_id=oid,
                    )

    # 实盘模式下记录本周已执行标记，触发护栏 2 幂等锁定
    if is_live and executed_any_live_order:
        state["executed_weeks"][week_key] = {
            "executed_at_et": now_et.strftime("%Y-%m-%d %H:%M:%S"),
            "plan_id": plan["plan_id"],
            "run_id": run_id,
        }
        save_state(state)

    pushed = send_webhook(
        settings.webhook_url,
        title=f"美股ETF v2.0 执行摘要 ({mode_tag})",
        body="\n".join(audit_summary_lines),
        proxies=settings.proxies,
    )
    print(f"\n  📝 审计日志已追加 -> {AUDIT_LOG_FILE}")
    if settings.webhook_url:
        print(f"  📢 Webhook 推送 -> {'✅ 成功' if pushed else '⚠️ 失败'}")
    print("=" * 98)


# =============================================================================
# 五、命令行入口（默认强锁 --dry-run）
# =============================================================================
def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Binance Stocks 美股 ETF v2.0 全自动执行引擎（默认安全模拟模式）"
    )
    parser.add_argument(
        "--mode",
        choices=["signal", "execute"],
        required=True,
        help="运行模式：signal（周五收盘生成计划）或 execute（周一开盘执行计划）",
    )
    exec_group = parser.add_mutually_exclusive_group()
    exec_group.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        default=True,
        help="安全模拟模式（默认开启，绝不发送真实订单）",
    )
    exec_group.add_argument(
        "--live",
        dest="dry_run",
        action="store_false",
        help="⚠️ 开启实盘真实下单模式（受 6 道保命护栏强制保护）",
    )
    parser.add_argument(
        "--offline-sim",
        action="store_true",
        help="仅用于 --dry-run 离线验证：跳过币安联网请求，用本地缓存收盘价模拟盘口",
    )
    parser.add_argument(
        "--no-refresh",
        action="store_true",
        help="仅用于 --mode signal 离线测试：复用本地 data/us/ 缓存，不强刷外部行情",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    settings = load_runtime_settings()
    run_id = uuid.uuid4().hex[:12]

    try:
        if args.mode == "signal":
            run_signal_mode(settings=settings, force_refresh=not args.no_refresh, run_id=run_id)
        else:
            is_live = not args.dry_run
            run_execute_mode(
                settings=settings,
                is_live=is_live,
                offline_sim=args.offline_sim,
                run_id=run_id,
            )
    except BinanceAPIError as exc:
        print(f"\n{RED}❌ 币安接口错误: {exc}{RESET}")
        append_audit(run_id, args.mode, "BINANCE_API_ERROR", "ERROR", str(exc))
        send_webhook(settings.webhook_url, "美股ETF脚本异常告警", str(exc), settings.proxies)
        sys.exit(1)
    except Exception as exc:
        print(f"\n{RED}❌ 运行异常: {exc}{RESET}")
        append_audit(run_id, args.mode, "UNHANDLED_ERROR", "ERROR", str(exc))
        send_webhook(settings.webhook_url, "美股ETF脚本异常告警", str(exc), settings.proxies)
        sys.exit(1)


if __name__ == "__main__":
    main()
