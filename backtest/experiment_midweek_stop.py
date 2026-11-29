"""
独立对照实验：美股 ETF 15 年黑天鹅周中止损 vs 原版纯周频（SPY / SMH / SCHD / GLD）
不修改任何既有策略或实盘代码，100% 严格复现 v2.0 冻结基准并对比 7 组止损变体（含 4 次历史黑天鹅区间专项回撤）。
"""

from __future__ import annotations

from dataclasses import replace
from typing import Dict, List, Optional

import numpy as np
import pandas as pd
from tabulate import tabulate

from backtester import (
    BacktestResult,
    TRADE_COLUMNS,
    _compute_base_weights,
    _is_eval_day,
    _prepare_indicators,
    run_backtest,
)
from config import DEFAULT_STRATEGY_CONFIG, StrategyConfig
from data_loader import get_common_date_range
from metrics import compute_drawdown, evaluate_performance
from us_etf_backtest import POOL_1_SYMS, US_ONE_WAY_COST, US_TICKER_NAMES, load_us_etf


def run_with_midweek_fuse(
    data_dict: Dict[str, pd.DataFrame],
    weights: Dict[str, float],
    names: Dict[str, str],
    config: StrategyConfig,
    start_date: pd.Timestamp,
    end_date: pd.Timestamp,
    midweek_atr_mult: Optional[float] = None,
    midweek_drop1d_pct: Optional[float] = None,
    midweek_dd_from_peak_pct: Optional[float] = None,
) -> BacktestResult:
    """
    在原版 v2.0 纯周频框架上，额外叠加可选的“周中黑天鹅日频保险丝”（T 日收盘触发，T+1 开盘卖出，进入冷却期）。
    当三个 midweek_* 参数全为 None 时，与 backtester.run_backtest 逐日完全等价。
    """
    symbols = list(data_dict.keys())
    prepared = {s: _prepare_indicators(data_dict[s], config) for s in symbols}

    common_start = max(df.index.min() for df in prepared.values())
    common_end = min(df.index.max() for df in prepared.values())
    eff_start = max(common_start, start_date)
    eff_end = min(common_end, end_date)

    union_dates = pd.Index([])
    for df in prepared.values():
        sub_idx = df.loc[(df.index >= eff_start) & (df.index <= eff_end)].index
        union_dates = union_dates.union(sub_idx)
    dates = union_dates.sort_values()
    n_days = len(dates)

    open_arr, close_arr, ma_l_arr, atr_arr, vol_arr, tradable_arr, ret1d_arr = {}, {}, {}, {}, {}, {}, {}
    for s in symbols:
        reindexed = prepared[s].reindex(dates)
        tradable_arr[s] = (reindexed["open"].notna() & reindexed["close"].notna()).to_numpy(dtype=bool)
        open_arr[s] = reindexed["open"].ffill().bfill().to_numpy(dtype=np.float64)
        close_arr[s] = reindexed["close"].ffill().bfill().to_numpy(dtype=np.float64)
        ma_l_arr[s] = reindexed["ma_long"].to_numpy(dtype=np.float64)
        atr_arr[s] = reindexed["atr"].to_numpy(dtype=np.float64)
        vol_arr[s] = reindexed["vol"].to_numpy(dtype=np.float64)
        ret1d_arr[s] = reindexed["close"].pct_change().to_numpy(dtype=np.float64)

    eval_flags = np.array([_is_eval_day(dt, config.signal_freq) for dt in dates], dtype=bool)
    delta_days = np.zeros(n_days, dtype=np.float64)
    if n_days > 1:
        delta_days[1:] = np.diff(dates.values).astype("timedelta64[D]").astype(np.float64)

    cost = config.one_way_cost
    cash = float(config.initial_capital)
    shares = {s: 0.0 for s in symbols}
    entry_price: Dict[str, Optional[float]] = {s: None for s in symbols}
    buy_date: Dict[str, Optional[pd.Timestamp]] = {s: None for s in symbols}
    peak_price = {s: 0.0 for s in symbols}
    cooldown = {s: 0 for s in symbols}
    trend_state = {s: 0 for s in symbols}

    pending_target_w: Dict[str, Optional[float]] = {s: None for s in symbols}
    pending_exit_reasons: Dict[str, Optional[str]] = {s: None for s in symbols}
    pending_allow_rebal = {s: False for s in symbols}
    last_eval_ym: Optional[tuple[int, int]] = None

    equity = np.empty(n_days, dtype=np.float64)
    pos_ratio = np.empty(n_days, dtype=np.float64)
    trades_records: List[dict] = []
    total_turnover = 0.0

    for i in range(n_days):
        dt = dates[i]
        if i > 0 and cash > 0.0 and config.cash_annual_rate > 0.0:
            cash *= (1.0 + config.cash_annual_rate) ** (delta_days[i] / 365.0)

        if any(pending_target_w[s] is not None for s in symbols):
            total_eq_before_sell = cash + sum(shares[s] * open_arr[s][i] for s in symbols)
            drift_thr = config.rebalance_drift_threshold
            for s in symbols:
                des_w = pending_target_w[s]
                if des_w is None or not tradable_arr[s][i]:
                    continue
                if shares[s] <= 0.0:
                    if des_w <= 1e-12:
                        pending_target_w[s] = None
                        pending_exit_reasons[s] = None
                        pending_allow_rebal[s] = False
                    continue
                op_px = open_arr[s][i]
                cur_val = shares[s] * op_px
                des_val = total_eq_before_sell * des_w
                if des_w <= 1e-12:
                    cash += cur_val * (1.0 - cost)
                    total_turnover += cur_val / max(total_eq_before_sell, 1.0)
                    b_px = entry_price[s]
                    assert b_px is not None
                    trades_records.append(
                        {
                            "标的": s,
                            "标的名称": names.get(s, s),
                            "买入日期": buy_date[s].strftime("%Y-%m-%d"),
                            "买入价格": round(float(b_px), 4),
                            "卖出日期": dt.strftime("%Y-%m-%d"),
                            "卖出价格": round(float(op_px), 4),
                            "离场原因": pending_exit_reasons[s] or "均线趋势",
                            "持仓天数": int((dt - buy_date[s]).days),
                            "单笔收益率": float((op_px * (1.0 - cost)) / (b_px * (1.0 + cost)) - 1.0),
                        }
                    )
                    shares[s] = 0.0
                    entry_price[s] = None
                    buy_date[s] = None
                    peak_price[s] = 0.0
                    pending_target_w[s] = None
                    pending_exit_reasons[s] = None
                    pending_allow_rebal[s] = False
                elif (
                    config.enable_rebalance
                    and pending_allow_rebal[s]
                    and cur_val - des_val > total_eq_before_sell * drift_thr
                ):
                    sell_val = cur_val - des_val
                    shares[s] -= sell_val / op_px
                    cash += sell_val * (1.0 - cost)
                    total_turnover += sell_val / max(total_eq_before_sell, 1.0)
                    pending_target_w[s] = None
                    pending_exit_reasons[s] = None
                    pending_allow_rebal[s] = False

            total_eq_open = cash + sum(shares[s] * open_arr[s][i] for s in symbols)
            buy_orders = []
            for s in symbols:
                des_w = pending_target_w[s]
                if des_w is None or not tradable_arr[s][i]:
                    continue
                op_px = open_arr[s][i]
                cur_val = shares[s] * op_px
                des_val = total_eq_open * des_w
                if shares[s] <= 0.0 and des_w > 1e-12:
                    buy_orders.append((s, des_val, True))
                elif (
                    shares[s] > 0.0
                    and config.enable_rebalance
                    and pending_allow_rebal[s]
                    and des_val - cur_val > total_eq_open * drift_thr
                ):
                    buy_orders.append((s, des_val - cur_val, False))
                else:
                    pending_target_w[s] = None
                    pending_exit_reasons[s] = None
                    pending_allow_rebal[s] = False

            tot_buy = sum(x[1] for x in buy_orders)
            if tot_buy > 1e-6 and cash > 1e-6:
                scale = min(1.0, cash / tot_buy)
                for s, des_amt, is_new in buy_orders:
                    alloc = des_amt * scale
                    if alloc > 1e-6:
                        op_px = open_arr[s][i]
                        shares[s] += alloc / (op_px * (1.0 + cost))
                        cash -= alloc
                        total_turnover += alloc / max(total_eq_open, 1.0)
                        if is_new:
                            entry_price[s] = float(op_px)
                            buy_date[s] = dt
                            peak_price[s] = float(op_px)
                    pending_target_w[s] = None
                    pending_exit_reasons[s] = None
                    pending_allow_rebal[s] = False
            else:
                for s, _, _ in buy_orders:
                    pending_target_w[s] = None
                    pending_exit_reasons[s] = None
                    pending_allow_rebal[s] = False

        pos_val = sum(shares[s] * close_arr[s][i] for s in symbols)
        cur_eq = cash + pos_val
        equity[i] = cur_eq
        pos_ratio[i] = pos_val / cur_eq if cur_eq > 0 else 0.0

        if i < n_days - 1:
            is_eval = bool(eval_flags[i])
            is_first_eval_of_month = False
            if is_eval:
                cur_ym = (dt.year, dt.month)
                if last_eval_ym != cur_ym:
                    is_first_eval_of_month = True
                    last_eval_ym = cur_ym

            state_changed = False
            exit_reasons_today: Dict[str, str] = {}
            buf = config.buffer_pct
            atr_mult = config.atr_stop_mult

            for s in symbols:
                if cooldown[s] > 0:
                    cooldown[s] -= 1
                if not tradable_arr[s][i]:
                    continue
                ml = ma_l_arr[s][i]
                av = atr_arr[s][i]
                if np.isnan(ml):
                    continue
                c = close_arr[s][i]

                if trend_state[s] == 0:
                    if is_eval and cooldown[s] == 0 and c > ml * (1.0 + buf):
                        trend_state[s] = 1
                        peak_price[s] = c
                        state_changed = True
                else:
                    peak_price[s] = max(peak_price[s], c)
                    check_atr = True if config.atr_check_freq == "daily" else is_eval
                    hit_atr = check_atr and atr_mult is not None and not np.isnan(av) and c < peak_price[s] - atr_mult * av
                    hit_ma = is_eval and (c < ml * (1.0 - buf))

                    hit_fuse = False
                    fuse_reason = ""
                    if not is_eval:
                        if midweek_atr_mult is not None and not np.isnan(av) and c < peak_price[s] - midweek_atr_mult * av:
                            hit_fuse = True
                            fuse_reason = f"周中{midweek_atr_mult}xATR熔断"
                        elif midweek_drop1d_pct is not None and not np.isnan(ret1d_arr[s][i]) and ret1d_arr[s][i] <= -midweek_drop1d_pct:
                            hit_fuse = True
                            fuse_reason = f"周中单日暴跌{midweek_drop1d_pct*100:.0f}%"
                        elif midweek_dd_from_peak_pct is not None and peak_price[s] > 0 and (c / peak_price[s] - 1.0) <= -midweek_dd_from_peak_pct:
                            hit_fuse = True
                            fuse_reason = f"周中回撤{midweek_dd_from_peak_pct*100:.0f}%熔断"

                    if hit_atr:
                        trend_state[s] = 0
                        cooldown[s] = config.cooldown_days
                        exit_reasons_today[s] = "ATR移动止损"
                        state_changed = True
                    elif hit_fuse:
                        trend_state[s] = 0
                        cooldown[s] = config.cooldown_days
                        exit_reasons_today[s] = fuse_reason
                        state_changed = True
                    elif hit_ma:
                        trend_state[s] = 0
                        exit_reasons_today[s] = "均线跌破缓冲"
                        state_changed = True

            if state_changed or (is_first_eval_of_month and config.enable_rebalance):
                vol_today = {s: vol_arr[s][i] for s in symbols}
                base_w = _compute_base_weights(symbols, weights, vol_today, config.weighting_mode)
                for s in symbols:
                    if trend_state[s] == 1:
                        pending_target_w[s] = base_w[s]
                        pending_exit_reasons[s] = None
                        pending_allow_rebal[s] = is_first_eval_of_month
                    else:
                        if shares[s] > 0.0 or pending_target_w[s] is not None:
                            pending_target_w[s] = 0.0
                            pending_exit_reasons[s] = exit_reasons_today.get(s, pending_exit_reasons[s] or "均线跌破缓冲")
                            pending_allow_rebal[s] = False

    eq_s = pd.Series(equity, index=dates)
    nav_s = eq_s / eq_s.iloc[0]
    pos_s = pd.Series(pos_ratio, index=dates)
    trades_df = pd.DataFrame(trades_records, columns=TRADE_COLUMNS)
    years = max((dates[-1] - dates[0]).days / 365.25, 1e-6)
    return BacktestResult(
        equity_curve=eq_s,
        nav_curve=nav_s,
        bh_equity_curve=eq_s,
        bh_nav_curve=nav_s,
        position_ratio=pos_s,
        trades=trades_df,
        open_positions=[],
        start_date=dates[0],
        end_date=dates[-1],
        annual_turnover=total_turnover / years,
    )


def period_max_dd(nav: pd.Series, start: str, end: str) -> float:
    sub = nav.loc[(nav.index >= start) & (nav.index <= end)]
    if len(sub) < 2:
        return 0.0
    return float(compute_drawdown(sub).min())


def main() -> None:
    us_data = {t: load_us_etf(t, force_refresh=False) for t in POOL_1_SYMS}
    start_dt, end_dt = get_common_date_range(us_data)
    w = {s: 0.25 for s in POOL_1_SYMS}

    cfg_base = replace(DEFAULT_STRATEGY_CONFIG, one_way_cost=US_ONE_WAY_COST, cash_annual_rate=0.03)

    # 先验证复刻引擎与原版 backtester 100% 数值一致
    ref = run_backtest(us_data, w, US_TICKER_NAMES, cfg_base, start_dt, end_dt)
    chk = run_with_midweek_fuse(us_data, w, US_TICKER_NAMES, cfg_base, start_dt, end_dt)
    max_diff = float((ref.nav_curve - chk.nav_curve).abs().max())
    assert max_diff < 1e-9, f"基准复刻存在误差: {max_diff}"

    variants = [
        ("0. 原版纯周频（现行实盘）", cfg_base, None, None, None),
        ("1. 周频买 + 每日4.5×ATR止损", replace(cfg_base, atr_check_freq="daily"), None, None, None),
        ("2. 全策略改日频（MA+ATR全每日）", replace(cfg_base, signal_freq="daily", atr_check_freq="daily"), None, None, None),
        ("3. 周频 + 周中5.5×ATR保险丝", cfg_base, 5.5, None, None),
        ("4. 周频 + 周中6.5×ATR保险丝", cfg_base, 6.5, None, None),
        ("5. 周频 + 周中单日暴跌-6%保险丝", cfg_base, None, 0.06, None),
        ("6. 周频 + 周中单日暴跌-8%保险丝", cfg_base, None, 0.08, None),
        ("7. 周频 + 周中回撤-12%硬熔断", cfg_base, None, None, 0.12),
    ]

    summary_rows = []
    crisis_rows = []
    for label, cfg_v, mw_atr, mw_drop, mw_dd in variants:
        res = run_with_midweek_fuse(
            us_data, w, US_TICKER_NAMES, cfg_v, start_dt, end_dt,
            midweek_atr_mult=mw_atr, midweek_drop1d_pct=mw_drop, midweek_dd_from_peak_pct=mw_dd,
        )
        m = evaluate_performance(res.nav_curve, res.trades, cash_annual_rate=0.03)
        fuse_cnt = int(res.trades["离场原因"].str.contains("周中|熔断|暴跌", na=False).sum()) if not res.trades.empty else 0
        summary_rows.append(
            {
                "实验版本": label,
                "年化(3%息)": f"{m['cagr']*100:.2f}%",
                "最大回撤": f"{m['max_dd']*100:.2f}%",
                "卡玛": f"{m['calmar']:.2f}",
                "夏普": f"{m['sharpe']:.2f}",
                "胜率": f"{m['win_rate']*100:.1f}%",
                "总交易数": len(res.trades),
                "年换手": f"{res.annual_turnover:.2f}x",
                "周中触发": fuse_cnt,
            }
        )
        crisis_rows.append(
            {
                "实验版本": label,
                "2018 Q4急跌": f"{period_max_dd(res.nav_curve, '2018-09-01', '2019-01-31')*100:.2f}%",
                "2020 COVID熔断": f"{period_max_dd(res.nav_curve, '2020-02-01', '2020-05-31')*100:.2f}%",
                "2022 加息熊市": f"{period_max_dd(res.nav_curve, '2022-01-01', '2022-12-31')*100:.2f}%",
                "2025 关税急跌": f"{period_max_dd(res.nav_curve, '2025-02-01', '2025-05-31')*100:.2f}%",
            }
        )

    print("\n" + "=" * 112)
    print(f"美股 ETF（SPY+SMH+SCHD+GLD）15 年黑天鹅周中止损对照实验 ({start_dt.strftime('%Y-%m-%d')} ~ {end_dt.strftime('%Y-%m-%d')})")
    print("单边成本 0.15% | 空仓利率 3.0% | 基准误差校验 = 0.000000000")
    print("=" * 112)
    print("\n【一、15 年全周期综合指标对比】")
    print(tabulate(pd.DataFrame(summary_rows), headers="keys", tablefmt="github", showindex=False))
    print("\n【二、4 次历史真实黑天鹅/股灾区间最大回撤对比】")
    print(tabulate(pd.DataFrame(crisis_rows), headers="keys", tablefmt="github", showindex=False))
    print("=" * 112)


if __name__ == "__main__":
    main()
