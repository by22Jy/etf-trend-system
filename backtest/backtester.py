"""
中长线 ETF 趋势跟踪系统 (v2.0) — 回测引擎模块

核心防未来函数保障：
1. 所有技术指标（均线 MA、平均真实波幅 ATR、历史波动率 Vol）均仅使用当日及历史行情 rolling 计算；
2. T 日收盘（Close[T]）产生的买卖与调仓指令仅作为挂单，统一在 T+1 日开盘价（Open[T+1]）成交；
3. 每次买入、卖出及月初风险再平衡均按单边成本（手续费 + 滑点）扣减；
4. 空仓闲置资金按日历天数以年化 2.0%（可配置）复利计息；
5. 支持两种策略引擎：
   - v2_trend_atr（方案 A）：长周期均线 + 缓冲带 + ATR 移动止损 + 冷却期 + 波动率倒数配仓
   - v1_ma_cross（原版对照）：双均线交叉 + 固定成本硬止损
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional

import numpy as np
import pandas as pd

from config import StrategyConfig


@dataclass
class BacktestResult:
    """单标的或组合回测结果容器"""

    equity_curve: pd.Series          # 策略总资产净值（绝对金额）
    nav_curve: pd.Series             # 策略归一化净值（起点 = 1.0）
    bh_equity_curve: pd.Series       # 买入并持有基准总资产（绝对金额）
    bh_nav_curve: pd.Series          # 买入并持有基准归一化净值（起点 = 1.0）
    position_ratio: pd.Series        # 每日持仓市值占总资产比例
    trades: pd.DataFrame             # 完整已平仓逐笔交易明细
    open_positions: List[dict]       # 回测结束时仍持有的未平仓仓位信息
    start_date: pd.Timestamp
    end_date: pd.Timestamp
    annual_turnover: float = 0.0     # 年均单边换手率（倍/年）


TRADE_COLUMNS = [
    "标的",
    "标的名称",
    "买入日期",
    "买入价格",
    "卖出日期",
    "卖出价格",
    "离场原因",
    "持仓天数",
    "单笔收益率",
]


def _prepare_indicators(df: pd.DataFrame, config: StrategyConfig) -> pd.DataFrame:
    """在单只 ETF 的完整历史上计算均线、ATR 与历史波动率（严格无未来函数）。"""
    out = df[["open", "high", "low", "close", "volume"]].copy()
    out["ma_short"] = (
        out["close"]
        .rolling(window=config.short_ma, min_periods=config.short_ma)
        .mean()
    )
    out["ma_long"] = (
        out["close"]
        .rolling(window=config.long_ma, min_periods=config.long_ma)
        .mean()
    )

    prev_close = out["close"].shift(1)
    tr = pd.concat(
        [
            out["high"] - out["low"],
            (out["high"] - prev_close).abs(),
            (out["low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    out["atr"] = tr.rolling(window=config.atr_window, min_periods=config.atr_window).mean()

    daily_ret = out["close"].pct_change()
    out["vol"] = daily_ret.rolling(
        window=config.vol_window, min_periods=config.vol_window
    ).std(ddof=1)
    return out


def _is_eval_day(dt: pd.Timestamp, signal_freq: str) -> bool:
    """判断当日是否为允许触发趋势评估的交易日。"""
    if signal_freq == "daily":
        return True
    if signal_freq == "weekly_friday":
        return dt.weekday() == 4
    raise ValueError(f"不支持的 signal_freq 配置: {signal_freq}")


def _compute_base_weights(
    symbols: List[str],
    static_weights: Dict[str, float],
    vol_today: Dict[str, float],
    weighting_mode: str,
) -> Dict[str, float]:
    """
    计算当日各标的的目标资金预算上限（之和 <= static_weights 之和）：
    - equal:   直接使用配置中的固定权重（如各 25%）
    - inv_vol: 按 60 日波动率倒数分配权重（波动越小分得越多，让每只标的承担相近的风险）
    """
    total_cap = sum(static_weights[s] for s in symbols)
    if weighting_mode == "equal" or len(symbols) == 1:
        return {s: static_weights[s] for s in symbols}

    inv_vols: Dict[str, float] = {}
    for s in symbols:
        v = vol_today[s]
        inv_vols[s] = (1.0 / v) if (not np.isnan(v) and v > 1e-8) else 0.0

    inv_sum = sum(inv_vols.values())
    if inv_sum <= 0.0:
        return {s: static_weights[s] for s in symbols}

    return {s: total_cap * (inv_vols[s] / inv_sum) for s in symbols}


def run_backtest(
    data_dict: Dict[str, pd.DataFrame],
    weights: Dict[str, float],
    names: Dict[str, str],
    config: StrategyConfig,
    start_date: Optional[pd.Timestamp] = None,
    end_date: Optional[pd.Timestamp] = None,
) -> BacktestResult:
    """
    通用回测引擎：同时支持单标的独立回测与多标的组合回测。
    """
    symbols = list(data_dict.keys())
    if not symbols:
        raise ValueError("data_dict 不能为空")
    total_weight = sum(weights[s] for s in symbols)
    if total_weight <= 0 or total_weight > 1.0 + 1e-9:
        raise ValueError(f"标的权重之和必须在 (0, 1] 范围内，当前为 {total_weight:.4f}")

    # 1. 在完整历史上预热技术指标，避免切片丢失均线/波动率历史
    prepared: Dict[str, pd.DataFrame] = {
        s: _prepare_indicators(data_dict[s], config) for s in symbols
    }

    # 2. 对齐统一交易日历
    common_start = max(df.index.min() for df in prepared.values())
    common_end = min(df.index.max() for df in prepared.values())
    eff_start = max(common_start, start_date) if start_date is not None else common_start
    eff_end = min(common_end, end_date) if end_date is not None else common_end

    union_dates = pd.Index([])
    for df in prepared.values():
        sub_idx = df.loc[(df.index >= eff_start) & (df.index <= eff_end)].index
        union_dates = union_dates.union(sub_idx)
    dates = union_dates.sort_values()
    n_days = len(dates)
    if n_days < 2:
        raise ValueError(f"有效交易日数量不足 ({n_days} 天)，无法回测")

    # 3. 提取对齐后的 numpy 数组
    open_arr: Dict[str, np.ndarray] = {}
    close_arr: Dict[str, np.ndarray] = {}
    ma_s_arr: Dict[str, np.ndarray] = {}
    ma_l_arr: Dict[str, np.ndarray] = {}
    atr_arr: Dict[str, np.ndarray] = {}
    vol_arr: Dict[str, np.ndarray] = {}
    tradable_arr: Dict[str, np.ndarray] = {}

    for s in symbols:
        reindexed = prepared[s].reindex(dates)
        tradable = reindexed["open"].notna() & reindexed["close"].notna()
        tradable_arr[s] = tradable.to_numpy(dtype=bool)
        open_arr[s] = reindexed["open"].ffill().bfill().to_numpy(dtype=np.float64)
        close_arr[s] = reindexed["close"].ffill().bfill().to_numpy(dtype=np.float64)
        ma_s_arr[s] = reindexed["ma_short"].to_numpy(dtype=np.float64)
        ma_l_arr[s] = reindexed["ma_long"].to_numpy(dtype=np.float64)
        atr_arr[s] = reindexed["atr"].to_numpy(dtype=np.float64)
        vol_arr[s] = reindexed["vol"].to_numpy(dtype=np.float64)

    eval_flags = np.array(
        [_is_eval_day(dt, config.signal_freq) for dt in dates],
        dtype=bool,
    )
    delta_days = np.zeros(n_days, dtype=np.float64)
    if n_days > 1:
        delta_days[1:] = np.diff(dates.values).astype("timedelta64[D]").astype(np.float64)

    # 4. 初始化账户与策略状态
    cost = config.one_way_cost
    cash = float(config.initial_capital)
    shares: Dict[str, float] = {s: 0.0 for s in symbols}
    entry_price: Dict[str, Optional[float]] = {s: None for s in symbols}
    buy_date: Dict[str, Optional[pd.Timestamp]] = {s: None for s in symbols}
    peak_price: Dict[str, float] = {s: 0.0 for s in symbols}
    cooldown: Dict[str, int] = {s: 0 for s in symbols}
    trend_state: Dict[str, int] = {s: 0 for s in symbols}  # 0=空仓, 1=趋势持有

    # 待执行挂单（按标的独立维护，停牌日未成交则顺延至复牌首日开盘成交，绝不丢单）
    pending_target_w: Dict[str, Optional[float]] = {s: None for s in symbols}
    pending_exit_reasons: Dict[str, Optional[str]] = {s: None for s in symbols}
    pending_allow_rebal: Dict[str, bool] = {s: False for s in symbols}
    last_eval_ym: Optional[tuple[int, int]] = None

    equity = np.empty(n_days, dtype=np.float64)
    pos_ratio = np.empty(n_days, dtype=np.float64)
    trades_records: List[dict] = []
    total_turnover = 0.0

    # 5. 逐日回测循环
    for i in range(n_days):
        dt = dates[i]

        # Step 0: 空仓闲置资金按日历天复利计息
        if i > 0 and cash > 0.0 and config.cash_annual_rate > 0.0:
            cash *= (1.0 + config.cash_annual_rate) ** (delta_days[i] / 365.0)

        # Step 1a: 在 T 日开盘价先处理清仓与超重减仓（释放现金）
        has_any_pending = any(pending_target_w[s] is not None for s in symbols)
        if has_any_pending:
            total_equity_before_sell = cash + sum(shares[s] * open_arr[s][i] for s in symbols)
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
                des_val = total_equity_before_sell * des_w

                if des_w <= 1e-12:
                    # 全部清仓离场
                    net_proceeds = cur_val * (1.0 - cost)
                    cash += net_proceeds
                    total_turnover += cur_val / max(total_equity_before_sell, 1.0)

                    b_px = entry_price[s]
                    assert b_px is not None
                    trade_ret = (op_px * (1.0 - cost)) / (b_px * (1.0 + cost)) - 1.0
                    hold_days = (dt - buy_date[s]).days if buy_date[s] is not None else 0
                    trades_records.append(
                        {
                            "标的": s,
                            "标的名称": names.get(s, s),
                            "买入日期": buy_date[s].strftime("%Y-%m-%d"),
                            "买入价格": round(float(b_px), 4),
                            "卖出日期": dt.strftime("%Y-%m-%d"),
                            "卖出价格": round(float(op_px), 4),
                            "离场原因": pending_exit_reasons[s] or "均线趋势",
                            "持仓天数": int(hold_days),
                            "单笔收益率": float(trade_ret),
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
                    config.strategy_mode == "v2_trend_atr"
                    and config.weighting_mode == "inv_vol"
                    and config.enable_rebalance
                    and pending_allow_rebal[s]
                    and cur_val - des_val > total_equity_before_sell * drift_thr
                ):
                    # 月度首次评估调仓：某标的涨多或波动放大导致偏离超过阈值，温和减回目标权重
                    sell_val = cur_val - des_val
                    shares[s] -= sell_val / op_px
                    cash += sell_val * (1.0 - cost)
                    total_turnover += sell_val / max(total_equity_before_sell, 1.0)
                    pending_target_w[s] = None
                    pending_exit_reasons[s] = None
                    pending_allow_rebal[s] = False

            # Step 1b: 再处理新建仓与超轻补仓（以卖出后的实时总资产计算目标金额）
            total_equity_open = cash + sum(shares[s] * open_arr[s][i] for s in symbols)
            buy_orders: List[tuple[str, float, bool]] = []
            for s in symbols:
                des_w = pending_target_w[s]
                if des_w is None or not tradable_arr[s][i]:
                    continue
                op_px = open_arr[s][i]
                cur_val = shares[s] * op_px
                des_val = total_equity_open * des_w

                if shares[s] <= 0.0 and des_w > 1e-12:
                    buy_orders.append((s, des_val, True))
                elif (
                    shares[s] > 0.0
                    and config.strategy_mode == "v2_trend_atr"
                    and config.weighting_mode == "inv_vol"
                    and config.enable_rebalance
                    and pending_allow_rebal[s]
                    and des_val - cur_val > total_equity_open * drift_thr
                ):
                    buy_orders.append((s, des_val - cur_val, False))
                else:
                    # 无需调仓（未超漂移阈值），清除该标的挂单
                    pending_target_w[s] = None
                    pending_exit_reasons[s] = None
                    pending_allow_rebal[s] = False

            total_desired_buy = sum(x[1] for x in buy_orders)
            if total_desired_buy > 1e-6 and cash > 1e-6:
                scale = min(1.0, cash / total_desired_buy)
                for s, desired_amt, is_new_entry in buy_orders:
                    alloc = desired_amt * scale
                    if alloc <= 1e-6:
                        pending_target_w[s] = None
                        pending_exit_reasons[s] = None
                        pending_allow_rebal[s] = False
                        continue
                    op_px = open_arr[s][i]
                    shares[s] += alloc / (op_px * (1.0 + cost))
                    cash -= alloc
                    total_turnover += alloc / max(total_equity_open, 1.0)
                    if is_new_entry:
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

        # Step 2: T 日收盘盯市估值
        pos_val = sum(shares[s] * close_arr[s][i] for s in symbols)
        cur_equity = cash + pos_val
        equity[i] = cur_equity
        pos_ratio[i] = pos_val / cur_equity if cur_equity > 0 else 0.0

        # Step 3: T 日收盘后生成信号（仅用 <= T 日数据，留待 T+1 日开盘成交）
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

            if config.strategy_mode == "v1_ma_cross":
                if is_eval:
                    for s in symbols:
                        if not tradable_arr[s][i]:
                            continue
                        ms = ma_s_arr[s][i]
                        ml = ma_l_arr[s][i]
                        if np.isnan(ms) or np.isnan(ml):
                            continue
                        c = close_arr[s][i]
                        if trend_state[s] == 0:
                            if c > ml and ms > ml:
                                trend_state[s] = 1
                                state_changed = True
                        else:
                            b_px = entry_price[s]
                            hit_sl = (
                                b_px is not None
                                and (c / b_px - 1.0) <= (-config.stop_loss_pct + 1e-12)
                            )
                            hit_ma = ms < ml
                            if hit_sl:
                                trend_state[s] = 0
                                exit_reasons_today[s] = "止损"
                                state_changed = True
                            elif hit_ma:
                                trend_state[s] = 0
                                exit_reasons_today[s] = "均线"
                                state_changed = True
            else:
                # v2.0 方案 A：长周期均线 ± 缓冲带 + ATR 移动止损 + 冷却期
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
                        # 空仓状态：仅在评估日（默认周五）且不在冷却期内，收盘站上均线*(1+缓冲带) 触发入场
                        if is_eval and cooldown[s] == 0 and c > ml * (1.0 + buf):
                            trend_state[s] = 1
                            peak_price[s] = c
                            state_changed = True
                    else:
                        # 持仓状态：每日更新持仓以来最高收盘价
                        peak_price[s] = max(peak_price[s], c)
                        check_atr = True if config.atr_check_freq == "daily" else is_eval
                        hit_atr = (
                            check_atr
                            and atr_mult is not None
                            and not np.isnan(av)
                            and c < peak_price[s] - atr_mult * av
                        )
                        hit_ma = is_eval and (c < ml * (1.0 - buf))
                        if hit_atr:
                            trend_state[s] = 0
                            peak_price[s] = 0.0
                            cooldown[s] = config.cooldown_days
                            exit_reasons_today[s] = "ATR移动止损"
                            state_changed = True
                        elif hit_ma:
                            trend_state[s] = 0
                            peak_price[s] = 0.0
                            exit_reasons_today[s] = "均线趋势"
                            state_changed = True

            # 决定是否下发 T+1 开盘调仓指令（仅每月首个评估周五开启持仓偏离调仓检查）
            need_monthly_rebal = (
                config.strategy_mode == "v2_trend_atr"
                and config.weighting_mode == "inv_vol"
                and config.enable_rebalance
                and len(symbols) > 1
                and is_first_eval_of_month
            )
            if state_changed or need_monthly_rebal:
                vol_today = {s: float(vol_arr[s][i]) for s in symbols}
                base_w = _compute_base_weights(
                    symbols=symbols,
                    static_weights=weights,
                    vol_today=vol_today,
                    weighting_mode=config.weighting_mode,
                )
                for s in symbols:
                    if trend_state[s] == 1:
                        if need_monthly_rebal or shares[s] <= 0.0:
                            pending_target_w[s] = base_w[s]
                            pending_exit_reasons[s] = None
                            pending_allow_rebal[s] = bool(need_monthly_rebal)
                    else:
                        if s in exit_reasons_today or shares[s] > 0.0:
                            pending_target_w[s] = 0.0
                            pending_allow_rebal[s] = False
                            if s in exit_reasons_today:
                                pending_exit_reasons[s] = exit_reasons_today[s]

    # 6. 记录期末仍持有的未平仓标的
    open_positions: List[dict] = []
    last_dt = dates[-1]
    for s in symbols:
        if shares[s] > 0.0 and entry_price[s] is not None:
            last_close = close_arr[s][-1]
            unrealized = (last_close * (1.0 - cost)) / (entry_price[s] * (1.0 + cost)) - 1.0
            open_positions.append(
                {
                    "标的": s,
                    "标的名称": names.get(s, s),
                    "买入日期": buy_date[s].strftime("%Y-%m-%d"),
                    "买入价格": round(float(entry_price[s]), 4),
                    "最新收盘日期": last_dt.strftime("%Y-%m-%d"),
                    "最新收盘价": round(float(last_close), 4),
                    "浮盈率": float(unrealized),
                }
            )

    # 7. 构建等权/对应权重买入并持有（Buy & Hold）基准
    bh_cash = float(config.initial_capital) * max(0.0, 1.0 - total_weight)
    bh_shares: Dict[str, float] = {}
    for s in symbols:
        alloc = float(config.initial_capital) * weights[s]
        bh_shares[s] = alloc / (open_arr[s][0] * (1.0 + cost))

    bh_equity = np.empty(n_days, dtype=np.float64)
    cur_bh_cash = bh_cash
    for i in range(n_days):
        if i > 0 and cur_bh_cash > 0.0 and config.cash_annual_rate > 0.0:
            cur_bh_cash *= (1.0 + config.cash_annual_rate) ** (delta_days[i] / 365.0)
        bh_equity[i] = cur_bh_cash + sum(bh_shares[s] * close_arr[s][i] for s in symbols)

    total_years = (dates[-1] - dates[0]).days / 365.25
    annual_turnover = float(total_turnover / total_years) if total_years > 0 else 0.0

    equity_series = pd.Series(equity, index=dates, name="strategy_equity")
    nav_series = pd.Series(equity / config.initial_capital, index=dates, name="strategy_nav")
    bh_equity_series = pd.Series(bh_equity, index=dates, name="bh_equity")
    bh_nav_series = pd.Series(bh_equity / config.initial_capital, index=dates, name="bh_nav")
    pos_ratio_series = pd.Series(pos_ratio, index=dates, name="position_ratio")
    trades_df = pd.DataFrame(trades_records, columns=TRADE_COLUMNS)

    return BacktestResult(
        equity_curve=equity_series,
        nav_curve=nav_series,
        bh_equity_curve=bh_equity_series,
        bh_nav_curve=bh_nav_series,
        position_ratio=pos_ratio_series,
        trades=trades_df,
        open_positions=open_positions,
        start_date=dates[0],
        end_date=dates[-1],
        annual_turnover=annual_turnover,
    )
