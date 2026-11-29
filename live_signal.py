"""
中长线 ETF 趋势跟踪系统 (v2.0 方案 A 正式冻结版) — 每周五实盘信号与账本工具

使用方式：
    python live_signal.py                # 每周五收盘后一键运行：强刷行情 -> 防呆校验 -> 输出《下周一开盘操作清单》
    python live_signal.py --fill         # 周一实际成交后录入真实成交价与股数，更新账本并写入实盘交易日志
    python live_signal.py --init-cash 50000  # 将空仓账本的初始可用现金设为指定金额（元）
"""

from __future__ import annotations

import argparse
import csv
import json
import math
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from tabulate import tabulate

from backtester import _compute_base_weights, _prepare_indicators
from config import (
    DEFAULT_ETF_POOL,
    DEFAULT_STRATEGY_CONFIG,
    LIVE_TRADES_LOG,
    OUTPUT_DIR,
    STATE_FILE,
    StrategyConfig,
)
from data_loader import load_etf_pool

# ANSI 终端颜色（醒目防呆提示）
RED = "\033[1;31m"
YELLOW = "\033[1;33m"
GREEN = "\033[1;32m"
CYAN = "\033[1;36m"
BOLD = "\033[1m"
RESET = "\033[0m"

DEFAULT_INIT_CASH = 50_000.0
GAP_UP_RESERVE_RATIO = 0.01  # 预留 1% 现金缓冲，防止周一开盘高开导致资金不够买 1 手

LIVE_LOG_HEADERS = [
    "记录时间",
    "成交日期",
    "标的",
    "标的名称",
    "操作类型",
    "成交股数",
    "成交价格",
    "成交金额",
    "手续费",
    "原因备注",
    "单笔收益率",
]


# =============================================================================
# 一、实盘账本读写（portfolio_state.json）
# =============================================================================
def create_default_state(init_cash: float = DEFAULT_INIT_CASH) -> dict:
    """生成全空仓初始化账本模板。"""
    positions = {}
    for sym, meta in DEFAULT_ETF_POOL.items():
        positions[sym] = {
            "name": str(meta["name"]),
            "shares": 0,
            "avg_cost": None,
            "buy_date": None,
            "peak_close": None,
            "last_stop_date": None,
        }
    return {
        "schema_version": "2.0",
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "cash": round(float(init_cash), 2),
        "positions": positions,
    }


def save_state(state: dict, path: Path = STATE_FILE) -> None:
    state["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def load_or_init_state(path: Path = STATE_FILE, init_cash: float = DEFAULT_INIT_CASH) -> Tuple[dict, bool]:
    """加载实盘账本；若文件不存在则自动初始化并落盘。返回 (state, is_newly_created)。"""
    if not path.exists():
        state = create_default_state(init_cash=init_cash)
        save_state(state, path)
        return state, True

    with open(path, "r", encoding="utf-8") as f:
        state = json.load(f)

    # 补齐标的池中可能新增的 ETF 字段，确保结构完整
    state.setdefault("positions", {})
    for sym, meta in DEFAULT_ETF_POOL.items():
        if sym not in state["positions"]:
            state["positions"][sym] = {
                "name": str(meta["name"]),
                "shares": 0,
                "avg_cost": None,
                "buy_date": None,
                "peak_close": None,
                "last_stop_date": None,
            }
        else:
            state["positions"][sym]["name"] = str(meta["name"])
    return state, False


# =============================================================================
# 二、防呆校验（数据新鲜度 + 周五时间检查）
# =============================================================================
def _expected_latest_weekday(now: datetime) -> pd.Timestamp:
    """推算理论上最近一个已收盘工作日的日期（不考虑法定节假日，用于防呆比对）。"""
    wd = now.weekday()  # 0=周一 ... 4=周五, 5=周六, 6=周日
    if wd == 5:  # 周六 -> 周五
        target = now.date() - timedelta(days=1)
    elif wd == 6:  # 周日 -> 周五
        target = now.date() - timedelta(days=2)
    else:
        # 工作日 15:15 之前，当日尚未收盘，最近已收盘日应为上一工作日
        if now.hour < 15 or (now.hour == 15 and now.minute < 15):
            delta = 3 if wd == 0 else 1
            target = now.date() - timedelta(days=delta)
        else:
            target = now.date()
    return pd.Timestamp(target)


def run_foolproof_checks(
    data_dict: Dict[str, pd.DataFrame],
    names: Dict[str, str],
    now: datetime,
) -> Tuple[pd.Timestamp, bool, List[str]]:
    """
    执行强制防呆检查：
    1. 打印每只 ETF 最新交易日；
    2. 校验多标的日期是否一致、是否落后于最近一个交易日；
    3. 校验今天是否为周五收盘后、最新行情日期是否为周五；
    4. 判断最新交易日是否为本月首个评估周五（决定是否开启 ±5% 偏离调仓）。
    """
    warnings: List[str] = []
    weekday_cn = ["一", "二", "三", "四", "五", "六", "日"]

    latest_dates = {sym: df.index[-1] for sym, df in data_dict.items()}
    min_latest = min(latest_dates.values())
    max_latest = max(latest_dates.values())
    expected_dt = _expected_latest_weekday(now)

    print(f"\n{BOLD}【防呆自检】当前系统时间：{now.strftime('%Y-%m-%d %H:%M')}（星期{weekday_cn[now.weekday()]}）{RESET}")
    date_parts = [f"{sym} {names[sym]}: {latest_dates[sym].strftime('%Y-%m-%d')}" for sym in data_dict]
    print("  最新行情日期 -> " + " | ".join(date_parts))

    # 检查 1：各标的最新日期是否对齐
    if min_latest != max_latest:
        warnings.append(
            f"{RED}⚠️ [严重警告] 标的池行情日期不一致（最早 {min_latest.strftime('%Y-%m-%d')}，最晚 {max_latest.strftime('%Y-%m-%d')}），"
            f"可能有标的数据未更新或当日停牌，请核实后再下单！{RESET}"
        )

    # 检查 2：数据新鲜度校验（是否落后于最近一个已收盘工作日）
    if min_latest < expected_dt:
        warnings.append(
            f"{RED}⚠️ [数据滞后警告] 最新行情日期为 {min_latest.strftime('%Y-%m-%d')}，落后于最近工作日 {expected_dt.strftime('%Y-%m-%d')}！"
            f"（若当日为法定节假日可忽略，否则请勿使用过时数据下单！）{RESET}"
        )

    # 检查 3：当前运行时间是否为周五收盘后
    if now.weekday() != 4:
        if now.weekday() in (5, 6) and min_latest.weekday() == 4 and min_latest >= expected_dt:
            warnings.append(
                f"{YELLOW}⚠️ [提示] 今天是星期{weekday_cn[now.weekday()]}（非周五），但已核验最新行情为本周五 "
                f"{min_latest.strftime('%Y-%m-%d')} 收盘数据，可用于下周一开盘备单。{RESET}"
            )
        else:
            warnings.append(
                f"{YELLOW}⚠️ [非周五警告] 今天是星期{weekday_cn[now.weekday()]}，不是周五收盘后！"
                f"本策略规则仅在每周五收盘评估，周中运行仅供观察，切勿随意提前下单！{RESET}"
            )
    else:
        if now.hour < 15 or (now.hour == 15 and now.minute < 15):
            warnings.append(
                f"{RED}⚠️ [尚未收盘警告] 今天是周五，但当前时间尚未过 15:15，收盘价尚未定格，请收盘后重新运行！{RESET}"
            )

    # 检查 4：最新行情日期本身是否为周五
    if min_latest.weekday() != 4:
        warnings.append(
            f"{RED}⚠️ [交易日历警告] 最新数据日期 {min_latest.strftime('%Y-%m-%d')} 是星期{weekday_cn[min_latest.weekday()]}（不是周五）！"
            f"若周五休市则按本周最后一个交易日参考，否则请等到周五收盘再生成正式信号！{RESET}"
        )

    # 判断最新数据日是否为“本月首个评估周五”
    # 逻辑：在任意标的当月历史交易日中，此前没有出现过其他周五
    ref_df = next(iter(data_dict.values()))
    same_month_prior_fridays = ref_df.index[
        (ref_df.index.year == min_latest.year)
        & (ref_df.index.month == min_latest.month)
        & (ref_df.index < min_latest)
        & (ref_df.index.day_of_week == 4)
    ]
    is_first_friday = (min_latest.weekday() == 4) and (len(same_month_prior_fridays) == 0)

    if warnings:
        for w in warnings:
            print(f"  {w}")
    else:
        print(f"  {GREEN}✅ 数据新鲜度与周五时间校验全部通过！{RESET}")

    return min_latest, is_first_friday, warnings


# =============================================================================
# 三、核心信号计算与《下周一开盘操作清单》生成
# =============================================================================
def _calc_lots_down(amount: float, ref_price: float, reserve_ratio: float = GAP_UP_RESERVE_RATIO) -> int:
    """将目标买入金额扣除高开缓冲后，向下取整换算为 A 股 100 股整数倍。"""
    if amount <= 0 or ref_price <= 0:
        return 0
    usable = amount * (1.0 - reserve_ratio)
    lots = int(math.floor(usable / (ref_price * 100.0)))
    return max(0, lots * 100)


def generate_live_checklist(
    state: dict,
    data_dict: Dict[str, pd.DataFrame],
    config: StrategyConfig,
    latest_date: pd.Timestamp,
    is_first_friday: bool,
) -> None:
    """结合账本与最新行情，更新最高价并打印极简人话版《下周一开盘操作清单》。"""
    symbols = list(DEFAULT_ETF_POOL.keys())
    names = {s: str(DEFAULT_ETF_POOL[s]["name"]) for s in symbols}
    static_weights = {s: float(DEFAULT_ETF_POOL[s]["weight"]) for s in symbols}

    # 1. 计算各标的指标（与回测引擎 100% 同源）
    ind_map: Dict[str, pd.DataFrame] = {
        s: _prepare_indicators(data_dict[s], config) for s in symbols
    }

    # 2. 自动更新当前持仓标的的“持仓期间最高收盘价”并写回账本
    state_dirty = False
    for s in symbols:
        pos = state["positions"][s]
        sh = int(pos.get("shares") or 0)
        df_s = ind_map[s]
        latest_close = float(df_s["close"].iloc[-1])

        if sh > 0:
            buy_date_str = pos.get("buy_date")
            old_peak = pos.get("peak_close")
            if buy_date_str:
                sub = df_s.loc[df_s.index >= pd.Timestamp(buy_date_str), "close"]
                if not sub.empty:
                    # 直接基于最新前复权序列重算持仓期最高收盘价，天然免疫分红复权漂移
                    new_peak = float(sub.max())
                else:
                    new_peak = max(float(old_peak or 0.0), latest_close)
            else:
                new_peak = max(float(old_peak or 0.0), latest_close)

            if old_peak is None or abs(new_peak - float(old_peak)) > 1e-6:
                pos["peak_close"] = round(new_peak, 4)
                state_dirty = True

    if state_dirty:
        save_state(state)

    # 3. 计算账户总资产、当前权重与 60 日波动率倒数目标权重
    cash = float(state.get("cash", 0.0))
    latest_closes = {s: float(ind_map[s]["close"].iloc[-1]) for s in symbols}
    cur_shares = {s: int(state["positions"][s].get("shares") or 0) for s in symbols}
    cur_values = {s: cur_shares[s] * latest_closes[s] for s in symbols}
    total_pos_val = sum(cur_values.values())
    total_equity = cash + total_pos_val
    cur_pos_ratio = (total_pos_val / total_equity) if total_equity > 0 else 0.0

    vol_today = {s: float(ind_map[s]["vol"].iloc[-1]) for s in symbols}
    base_target_w = _compute_base_weights(
        symbols=symbols,
        static_weights=static_weights,
        vol_today=vol_today,
        weighting_mode=config.weighting_mode,
    )

    # 4. 逐只标的判断本周五收盘后的状态与动作
    buf = config.buffer_pct
    atr_mult = config.atr_stop_mult
    drift_thr = config.rebalance_drift_threshold

    status_rows: List[dict] = []
    sell_actions: List[dict] = []
    buy_actions: List[dict] = []
    hold_notes: List[str] = []

    for s in symbols:
        df_s = ind_map[s]
        pos = state["positions"][s]
        c = latest_closes[s]
        ml = float(df_s["ma_long"].iloc[-1])
        av = float(df_s["atr"].iloc[-1])
        sh = cur_shares[s]
        cur_w = (cur_values[s] / total_equity) if total_equity > 0 else 0.0
        tgt_w_if_in = base_target_w[s]

        buy_line = ml * (1.0 + buf)
        sell_line = ml * (1.0 - buf)

        # 计算 10 日冷静期剩余天数（按最近止损卖出日后的交易日数计算）
        last_stop_str = pos.get("last_stop_date")
        cooldown_left = 0
        if last_stop_str and sh == 0:
            days_after = int((df_s.index > pd.Timestamp(last_stop_str)).sum())
            cooldown_left = max(0, config.cooldown_days - days_after)

        cooldown_text = f"冷静中(剩{cooldown_left}天)" if cooldown_left > 0 else "无"

        if sh == 0:
            # --- 当前空仓 ---
            dist_ma_pct = (c / buy_line - 1.0) * 100.0
            ma_desc = f"距买线 {dist_ma_pct:+.2f}%"
            atr_desc = f"参考宽 -{atr_mult * av / c * 100:.1f}%" if (atr_mult and not np.isnan(av)) else "-"

            if cooldown_left > 0:
                decision = f"空仓观望(冷静期)"
                eff_tgt_w = 0.0
            elif c > buy_line:
                decision = "【新买入】"
                eff_tgt_w = tgt_w_if_in
                buy_actions.append(
                    {
                        "symbol": s,
                        "name": names[s],
                        "type": "新开仓买入",
                        "target_amount": total_equity * eff_tgt_w,
                        "ref_price": c,
                        "target_w": eff_tgt_w,
                        "reason": f"站上 MA{config.long_ma}+2% 买入线({buy_line:.3f})",
                    }
                )
            else:
                decision = "空仓观望"
                eff_tgt_w = 0.0
        else:
            # --- 当前持仓 ---
            peak = float(pos.get("peak_close") or c)
            stop_price = peak - atr_mult * av if (atr_mult and not np.isnan(av)) else None
            dist_ma_pct = (c / sell_line - 1.0) * 100.0
            ma_desc = f"距卖线 {dist_ma_pct:+.2f}%"

            if stop_price is not None:
                dist_atr_pct = (c / stop_price - 1.0) * 100.0
                atr_desc = f"{stop_price:.3f} ({dist_atr_pct:+.2f}%)"
            else:
                atr_desc = "-"

            hit_atr = stop_price is not None and c < stop_price
            hit_ma = c < sell_line

            if hit_atr:
                decision = "【清仓卖出:ATR止损】"
                eff_tgt_w = 0.0
                sell_actions.append(
                    {
                        "symbol": s,
                        "name": names[s],
                        "type": "清仓卖出",
                        "shares": sh,
                        "ref_price": c,
                        "est_proceeds": sh * c,
                        "reason": f"跌破 4.5×ATR 移动止损线 {stop_price:.3f}（最高价 {peak:.3f}）",
                        "is_stop_loss": True,
                    }
                )
            elif hit_ma:
                decision = "【清仓卖出:跌破年线】"
                eff_tgt_w = 0.0
                sell_actions.append(
                    {
                        "symbol": s,
                        "name": names[s],
                        "type": "清仓卖出",
                        "shares": sh,
                        "ref_price": c,
                        "est_proceeds": sh * c,
                        "reason": f"跌破 MA{config.long_ma}-2% 卖出线 {sell_line:.3f}",
                        "is_stop_loss": False,
                    }
                )
            else:
                eff_tgt_w = tgt_w_if_in
                drift = cur_w - eff_tgt_w
                if is_first_friday and config.enable_rebalance and abs(drift) > drift_thr:
                    if drift > drift_thr:
                        trim_amt = (cur_w - eff_tgt_w) * total_equity
                        trim_shares = int(math.floor(trim_amt / (c * 100.0))) * 100
                        trim_shares = min(trim_shares, sh)
                        if trim_shares > 0:
                            decision = "【月度调仓减仓】"
                            sell_actions.append(
                                {
                                    "symbol": s,
                                    "name": names[s],
                                    "type": "月度调仓减仓",
                                    "shares": trim_shares,
                                    "ref_price": c,
                                    "est_proceeds": trim_shares * c,
                                    "reason": f"本月首周五检查：实际仓位 {cur_w*100:.1f}% 超目标 {eff_tgt_w*100:.1f}% 逾 5%",
                                    "is_stop_loss": False,
                                }
                            )
                        else:
                            decision = "持仓不动(不足1手)"
                    else:
                        add_amt = (eff_tgt_w - cur_w) * total_equity
                        decision = "【月度调仓加仓】"
                        buy_actions.append(
                            {
                                "symbol": s,
                                "name": names[s],
                                "type": "月度调仓加仓",
                                "target_amount": add_amt,
                                "ref_price": c,
                                "target_w": eff_tgt_w,
                                "reason": f"本月首周五检查：实际仓位 {cur_w*100:.1f}% 低于目标 {eff_tgt_w*100:.1f}% 逾 5%",
                            }
                        )
                else:
                    decision = "持仓不动"
                    hold_notes.append(f"{s} {names[s]}（当前 {sh} 股，占比 {cur_w*100:.1f}%）")

        status_rows.append(
            {
                "标的": f"{s} {names[s]}",
                "最新收盘": f"{c:.3f}",
                "MA200±2%位置": ma_desc,
                "4.5×ATR止损价(安全垫)": atr_desc,
                "10日冷静期": cooldown_text,
                "目标权重(若持有)": f"{tgt_w_if_in*100:.1f}%",
                "当前实际权重": f"{cur_w*100:.1f}%",
                "下周一决策": decision,
            }
        )

    # 5. 估算卖出后可用现金，并换算买入指令为 A 股 100 股整数倍（预留 1% 防周一高开）
    est_sell_cash = sum(a["est_proceeds"] * (1.0 - config.one_way_cost) for a in sell_actions)
    avail_cash_after_sell = cash + est_sell_cash
    total_buy_desired = sum(a["target_amount"] for a in buy_actions)
    buy_scale = (
        min(1.0, avail_cash_after_sell / total_buy_desired)
        if total_buy_desired > 1e-6
        else 1.0
    )

    final_buy_orders: List[dict] = []
    for a in buy_actions:
        alloc = a["target_amount"] * buy_scale
        lots_shares = _calc_lots_down(alloc, a["ref_price"], reserve_ratio=GAP_UP_RESERVE_RATIO)
        est_amt = lots_shares * a["ref_price"]
        final_buy_orders.append(
            {
                **a,
                "alloc_budget": alloc,
                "order_shares": lots_shares,
                "order_hands": lots_shares // 100,
                "est_amount": est_amt,
                "scaled": buy_scale < 0.999,
            }
        )

    # 6. 打印《下周一开盘操作清单》
    print("\n" + "=" * 98)
    print(f"{BOLD}{CYAN}📋 《下周一开盘操作清单》 — v2.0 方案 A 正式冻结版（行情基准日: {latest_date.strftime('%Y-%m-%d')}）{RESET}")
    print("=" * 98)
    rebal_tag = (
        f"{YELLOW}本月首个评估周五（已开启 ±{int(drift_thr*100)}% 偏离调仓检查）{RESET}"
        if is_first_friday
        else "普通评估周五（仅检查新买/卖出/移动止损，不做持仓微调）"
    )
    print(
        f"  账户总资产估值: {BOLD}{total_equity:,.2f} 元{RESET}  |  "
        f"持仓市值: {total_pos_val:,.2f} 元  |  "
        f"可用现金: {cash:,.2f} 元  |  "
        f"当前总仓位: {BOLD}{cur_pos_ratio*100:.1f}%{RESET}"
    )
    print(f"  本周评估属性:   {rebal_tag}")
    print("-" * 98)
    print(tabulate(pd.DataFrame(status_rows), headers="keys", tablefmt="github", showindex=False))

    print("\n" + "-" * 98)
    print(f"{BOLD}🎯 下周一 09:30 开盘具体操作指令（严格按“先卖后买”顺序执行）{RESET}")
    print("-" * 98)

    has_real_order = False
    if sell_actions:
        has_real_order = True
        print(f"{RED}【第一步：卖出指令】{RESET}")
        for idx, o in enumerate(sell_actions, 1):
            stop_tip = "  ← 成交后记入 10 日冷静期！" if o["is_stop_loss"] else ""
            print(
                f"  {idx}. {BOLD}{o['type']} {o['symbol']} {o['name']}{RESET}："
                f"卖出 {BOLD}{o['shares']:,} 股{RESET} | 参考价 {o['ref_price']:.3f} | "
                f"预计回笼约 {o['est_proceeds']:,.2f} 元"
            )
            print(f"     原因：{o['reason']}{stop_tip}")

    if final_buy_orders:
        print(f"{GREEN}【第二步：买入指令（已按最新收盘价预留 1% 高开缓冲，向下取整为 100 股整数倍）】{RESET}")
        for idx, o in enumerate(final_buy_orders, 1):
            if o["order_shares"] > 0:
                has_real_order = True
                scale_note = "（已按可用现金等比缩减）" if o["scaled"] else ""
                print(
                    f"  {idx}. {BOLD}{o['type']} {o['symbol']} {o['name']}{RESET}："
                    f"买入 {BOLD}{o['order_shares']:,} 股（{o['order_hands']} 手）{RESET} | "
                    f"参考价 {o['ref_price']:.3f} | 预计成交金额 {BOLD}{o['est_amount']:,.2f} 元{RESET}"
                    f"（预算上限 {o['alloc_budget']:,.2f} 元{scale_note}）"
                )
                print(f"     原因：{o['reason']}")
            else:
                print(
                    f"  {idx}. {o['type']} {o['symbol']} {o['name']}："
                    f"预算 {o['alloc_budget']:,.2f} 元不足买满 1 手（100 股 ≈ {o['ref_price']*100:,.2f} 元），本次跳过。"
                )

    if not has_real_order:
        print(f"  {GREEN}{BOLD}✅ 本周无任何买卖操作！下周一继续保持现状，闲置资金放货基/国债逆回购即可。{RESET}")
    else:
        print(
            f"\n  {CYAN}💡 成交后请运行：{RESET}.venv/bin/python live_signal.py --fill"
            f"  录入你的真实成交价和股数，自动更新账本并记入实盘日志。"
        )
    print("=" * 98)


# =============================================================================
# 四、实盘成交交互录入（--fill）与交易日志追加（output/live_trades_log.csv）
# =============================================================================
def _append_live_trade_log(row: dict, log_path: Path = LIVE_TRADES_LOG) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    file_exists = log_path.exists()
    with open(log_path, "a", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=LIVE_LOG_HEADERS)
        if not file_exists:
            writer.writeheader()
        writer.writerow(row)


def interactive_fill(state: dict) -> None:
    """交互式录入周一真实成交记录，自动更新 portfolio_state.json 与 output/live_trades_log.csv。"""
    symbols = list(DEFAULT_ETF_POOL.keys())
    print("\n" + "=" * 76)
    print(f"{BOLD}{CYAN}✍️  实盘成交记录录入向导{RESET}")
    print("=" * 76)
    print(f"当前可用现金：{state['cash']:,.2f} 元")
    for idx, s in enumerate(symbols, 1):
        p = state["positions"][s]
        cost_str = f"{p['avg_cost']:.4f}" if p["avg_cost"] else "-"
        print(f"  {idx}. {s} {p['name']:8s} | 当前持仓: {p['shares']:>7d} 股 | 成本价: {cost_str}")
    print("  5. 仅调整可用现金（例如转入/转出资金、货基利息到账）")
    print("  0. 退出")

    choice = input("\n请选择编号 [0-5]: ").strip()
    if choice == "0" or not choice:
        print("已取消录入。")
        return

    if choice == "5":
        new_cash_str = input(f"请输入最新可用现金金额（当前 {state['cash']:.2f}）: ").strip()
        new_cash = float(new_cash_str)
        state["cash"] = round(new_cash, 2)
        save_state(state)
        print(f"{GREEN}✅ 已将可用现金更新为 {state['cash']:,.2f} 元 -> {STATE_FILE.name}{RESET}")
        return

    if choice not in {"1", "2", "3", "4"}:
        print(f"{RED}无效选项，已退出。{RESET}")
        return

    sym = symbols[int(choice) - 1]
    pos = state["positions"][sym]
    name = pos["name"]

    print(f"\n已选择：{sym} {name}（当前持有 {pos['shares']} 股）")
    print("操作类型：")
    print("  1. 新开仓买入")
    print("  2. 月度调仓加仓")
    print("  3. 月度调仓减仓")
    print("  4. 清仓卖出（ATR移动止损，将自动记录10日冷静期）")
    print("  5. 清仓卖出（跌破均线趋势）")
    op_choice = input("请选择操作类型 [1-5]: ").strip()
    op_map = {
        "1": ("买入", "新开仓"),
        "2": ("买入", "月度调仓加仓"),
        "3": ("卖出", "月度调仓减仓"),
        "4": ("卖出", "ATR移动止损"),
        "5": ("卖出", "均线趋势"),
    }
    if op_choice not in op_map:
        print(f"{RED}无效操作类型，已退出。{RESET}")
        return

    direction, reason = op_map[op_choice]
    default_date = datetime.now().strftime("%Y-%m-%d")
    trade_date = input(f"成交日期 [默认 {default_date}]: ").strip() or default_date
    fill_price = float(input("实际成交均价（元）: ").strip())
    fill_shares = int(input("实际成交股数（如 1000）: ").strip())
    if fill_shares <= 0 or fill_price <= 0:
        print(f"{RED}价格与股数必须为正数，已退出。{RESET}")
        return
    if direction == "买入" and fill_shares % 100 != 0:
        print(f"{YELLOW}⚠️ 提示：A股 ETF 买入通常为 100 股整数倍，你输入了 {fill_shares} 股，仍按实际录入。{RESET}")

    est_amt = fill_price * fill_shares
    default_fee = round(max(0.10, est_amt * 0.0001), 2)
    fee_str = input(f"手续费（元，回车默认 {default_fee:.2f}）: ").strip()
    fee = float(fee_str) if fee_str else default_fee

    realized_ret_str = "-"
    if direction == "买入":
        total_out = est_amt + fee
        old_sh = int(pos["shares"] or 0)
        old_cost = float(pos["avg_cost"] or 0.0)
        new_sh = old_sh + fill_shares
        new_avg_cost = (old_sh * old_cost + est_amt) / new_sh
        pos["shares"] = new_sh
        pos["avg_cost"] = round(new_avg_cost, 4)
        if old_sh == 0:
            pos["buy_date"] = trade_date
            pos["peak_close"] = round(fill_price, 4)
        else:
            pos["peak_close"] = round(max(float(pos["peak_close"] or fill_price), fill_price), 4)
        state["cash"] = round(float(state["cash"]) - total_out, 2)
    else:
        old_sh = int(pos["shares"] or 0)
        if fill_shares > old_sh:
            print(f"{RED}错误：卖出股数({fill_shares})大于当前持仓({old_sh})，已取消。{RESET}")
            return
        old_cost = float(pos["avg_cost"] or fill_price)
        total_in = est_amt - fee
        state["cash"] = round(float(state["cash"]) + total_in, 2)
        remain_sh = old_sh - fill_shares
        pos["shares"] = remain_sh
        if remain_sh == 0:
            net_ret = (fill_price * fill_shares - fee) / (old_cost * fill_shares) - 1.0
            realized_ret_str = f"{net_ret * 100:+.2f}%"
            pos["avg_cost"] = None
            pos["buy_date"] = None
            pos["peak_close"] = None
            if op_choice == "4":
                pos["last_stop_date"] = trade_date

    save_state(state)
    _append_live_trade_log(
        {
            "记录时间": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "成交日期": trade_date,
            "标的": sym,
            "标的名称": name,
            "操作类型": direction,
            "成交股数": fill_shares,
            "成交价格": f"{fill_price:.4f}",
            "成交金额": f"{est_amt:.2f}",
            "手续费": f"{fee:.2f}",
            "原因备注": reason,
            "单笔收益率": realized_ret_str,
        }
    )
    print(
        f"\n{GREEN}✅ 成交录入成功！已更新账本 {STATE_FILE.name} 并追加日志 {LIVE_TRADES_LOG.name}{RESET}"
    )
    print(f"   最新可用现金：{state['cash']:,.2f} 元 | {sym} {name} 最新持仓：{pos['shares']:,} 股")


# =============================================================================
# 五、主入口
# =============================================================================
def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="中长线 ETF 趋势跟踪系统 (v2.0 方案 A) — 每周五实盘信号与账本工具"
    )
    parser.add_argument(
        "--fill",
        action="store_true",
        help="交互式录入实际成交记录，自动更新 portfolio_state.json 与实盘交易日志",
    )
    parser.add_argument(
        "--init-cash",
        type=float,
        default=None,
        help="将实盘账本可用现金初始化/重置为指定金额（仅空仓初始化或改现金时使用）",
    )
    parser.add_argument(
        "--no-refresh",
        action="store_true",
        help="（仅离线调试用）跳过强刷，读取本地缓存行情",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    config = DEFAULT_STRATEGY_CONFIG

    init_cash = args.init_cash if args.init_cash is not None else DEFAULT_INIT_CASH
    state, newly_created = load_or_init_state(STATE_FILE, init_cash=init_cash)

    if newly_created:
        print(
            f"{CYAN}[首次初始化] 已生成默认空仓实盘账本（初始资金 {init_cash:,.2f} 元）：{STATE_FILE}{RESET}\n"
            f"             如需修改为你的真实试跑金额，直接编辑该 JSON 文件里的 \"cash\" 字段，"
            f"或运行 --init-cash <金额>。"
        )
    elif args.init_cash is not None:
        state["cash"] = round(float(args.init_cash), 2)
        save_state(state)
        print(f"{GREEN}[已更新现金] 可用现金已设为 {state['cash']:,.2f} 元 -> {STATE_FILE}{RESET}")

    if args.fill:
        interactive_fill(state)
        return

    symbols = list(DEFAULT_ETF_POOL.keys())
    names = {s: str(DEFAULT_ETF_POOL[s]["name"]) for s in symbols}

    print("=" * 98)
    print(f"{BOLD}中长线 ETF 趋势跟踪系统 (v2.0 方案 A 正式冻结版) — 实盘信号扫描{RESET}")
    print("=" * 98)
    print(
        f"冻结规则: MA{config.long_ma} (±{int(config.buffer_pct*100)}%缓冲) | "
        f"{config.atr_stop_mult}×ATR({config.atr_window})移动止损 | "
        f"{config.cooldown_days}日冷静期 | 60日波动率倒数配仓 | 首周五偏离>{int(config.rebalance_drift_threshold*100)}%调仓"
    )

    # 强制在线拉取最新前复权行情，不读旧缓存
    force_refresh = not args.no_refresh
    data_dict = load_etf_pool(symbols, force_refresh=force_refresh)

    now = datetime.now()
    latest_date, is_first_friday, _ = run_foolproof_checks(data_dict, names, now)

    generate_live_checklist(
        state=state,
        data_dict=data_dict,
        config=config,
        latest_date=latest_date,
        is_first_friday=is_first_friday,
    )


if __name__ == "__main__":
    main()
