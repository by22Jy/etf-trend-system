"""
中长线 ETF 趋势跟踪系统 (v2.0 方案 A) — 止损冷静期机制对照实验（experiment_cooldown.py）

严格控制变量（与 backtester.py 冻结版 v2.0 逻辑 100% 对齐，绝不修改任何现有模块）：
  MA200 (±2% 缓冲带) | 4.5×ATR(20) 周五移动止损 | 60日波动率倒数配仓
  每月首个评估周五偏离 > 5% 调仓 | 单边成本 0.15% | T+1 开盘成交

对比 4 种冷静期方案：
  1. fixed_10      : 基准（v2.0 现行：固定 10 个交易日）
  2. none_0        : 无冷静期（0 天，下限对照）
  3. dynamic_price : 动态方案 A（价格强势解锁：创近 20 交易日收盘新高 或 重新站上上次止损卖出价）
  4. dynamic_vol   : 动态方案 B（波动降温解锁：ATR(5) < ATR(20)）

双市场同时验证（纯本地缓存，不发起网络请求）：
  - 美股候选池 1（约 15 年）：SPY + SMH + SCHD + GLD（空仓利率 3.0%）
  - A 股候选池 2（约 6 年）：588000 + 512480 + 512890 + 518880（空仓利率 1.2%）
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Literal, Optional

import numpy as np
import pandas as pd
from tabulate import tabulate

from backtester import _compute_base_weights, run_backtest
from config import BASE_DIR, CACHE_DIR, DEFAULT_STRATEGY_CONFIG, StrategyConfig
from data_loader import get_common_date_range
from metrics import evaluate_performance

CooldownMode = Literal["fixed_10", "none_0", "dynamic_price", "dynamic_vol"]

US_CACHE_DIR: Path = BASE_DIR / "data" / "us"

US_POOL = {
    "SPY": "标普500ETF",
    "SMH": "美国半导体ETF",
    "SCHD": "美股红利低波ETF",
    "GLD": "美股黄金ETF",
}

CN_POOL = {
    "588000": "科创50ETF",
    "512480": "半导体ETF",
    "512890": "红利低波ETF",
    "518880": "黄金ETF",
}


@dataclass
class CooldownExperimentResult:
    mode: CooldownMode
    label: str
    nav_curve: pd.Series
    bh_nav_curve: pd.Series
    trades: pd.DataFrame
    atr_stop_count: int
    blocked_fridays: int        # 周五满足 MA200+2% 但被冷静期拦下的总周次
    blocked_episodes: int       # 至少拦下过一次买点的独立止损事件数
    avg_pos: float
    annual_turnover: float


def _load_local_csv(path: Path) -> pd.DataFrame:
    if not path.exists():
        raise FileNotFoundError(f"缺少本地缓存文件: {path}")
    df = pd.read_csv(path, index_col="date", parse_dates=["date"]).sort_index()
    return df[["open", "high", "low", "close", "volume"]].astype(float)


def _prepare_exp_indicators(df: pd.DataFrame, cfg: StrategyConfig) -> pd.DataFrame:
    """严格无未来函数计算 MA200、ATR(20)、ATR(5)、近 20 日最高收盘价、60 日波动率。"""
    out = df[["open", "high", "low", "close", "volume"]].copy()
    out["ma_long"] = out["close"].rolling(window=cfg.long_ma, min_periods=cfg.long_ma).mean()
    prev_close = out["close"].shift(1)
    tr = pd.concat(
        [
            out["high"] - out["low"],
            (out["high"] - prev_close).abs(),
            (out["low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    out["atr20"] = tr.rolling(window=cfg.atr_window, min_periods=cfg.atr_window).mean()
    out["atr5"] = tr.rolling(window=5, min_periods=5).mean()
    out["high20_close"] = out["close"].rolling(window=20, min_periods=20).max()
    out["vol"] = out["close"].pct_change().rolling(window=cfg.vol_window, min_periods=cfg.vol_window).std(ddof=1)
    return out


def run_cooldown_experiment(
    data_dict: Dict[str, pd.DataFrame],
    names: Dict[str, str],
    cfg: StrategyConfig,
    cooldown_mode: CooldownMode,
    label: str,
) -> CooldownExperimentResult:
    """
    与 backtester.py (v2.0 方案 A) 保持 100% 逐日逐单一致的对照引擎，
    仅替换“ATR 移动止损后的冷静期解除条件”，并精确统计拦截次数。
    """
    symbols = list(data_dict.keys())
    weights = {s: 1.0 / len(symbols) for s in symbols}

    prepared = {s: _prepare_exp_indicators(data_dict[s], cfg) for s in symbols}
    eff_start, eff_end = get_common_date_range(prepared)

    union_dates = pd.Index([])
    for df in prepared.values():
        union_dates = union_dates.union(df.loc[(df.index >= eff_start) & (df.index <= eff_end)].index)
    dates = union_dates.sort_values()
    n_days = len(dates)

    open_arr: Dict[str, np.ndarray] = {}
    close_arr: Dict[str, np.ndarray] = {}
    ma_l_arr: Dict[str, np.ndarray] = {}
    atr20_arr: Dict[str, np.ndarray] = {}
    atr5_arr: Dict[str, np.ndarray] = {}
    h20_arr: Dict[str, np.ndarray] = {}
    vol_arr: Dict[str, np.ndarray] = {}
    tradable_arr: Dict[str, np.ndarray] = {}

    for s in symbols:
        re = prepared[s].reindex(dates)
        tradable_arr[s] = (re["open"].notna() & re["close"].notna()).to_numpy(dtype=bool)
        open_arr[s] = re["open"].ffill().bfill().to_numpy(dtype=np.float64)
        close_arr[s] = re["close"].ffill().bfill().to_numpy(dtype=np.float64)
        ma_l_arr[s] = re["ma_long"].to_numpy(dtype=np.float64)
        atr20_arr[s] = re["atr20"].to_numpy(dtype=np.float64)
        atr5_arr[s] = re["atr5"].to_numpy(dtype=np.float64)
        h20_arr[s] = re["high20_close"].to_numpy(dtype=np.float64)
        vol_arr[s] = re["vol"].to_numpy(dtype=np.float64)

    eval_flags = np.array([dt.weekday() == 4 for dt in dates], dtype=bool)
    delta_days = np.zeros(n_days, dtype=np.float64)
    delta_days[1:] = np.diff(dates.values).astype("timedelta64[D]").astype(np.float64)

    cost = cfg.one_way_cost
    cash = float(cfg.initial_capital)
    shares: Dict[str, float] = {s: 0.0 for s in symbols}
    entry_price: Dict[str, Optional[float]] = {s: None for s in symbols}
    buy_date: Dict[str, Optional[pd.Timestamp]] = {s: None for s in symbols}
    peak_price: Dict[str, float] = {s: 0.0 for s in symbols}
    trend_state: Dict[str, int] = {s: 0 for s in symbols}

    # 冷静期状态变量（按标的独立跟踪）
    fixed_cd: Dict[str, int] = {s: 0 for s in symbols}
    in_dyn_cd: Dict[str, bool] = {s: False for s in symbols}
    last_stop_sell_px: Dict[str, Optional[float]] = {s: None for s in symbols}
    episode_already_blocked: Dict[str, bool] = {s: False for s in symbols}

    pending_target_w: Dict[str, Optional[float]] = {s: None for s in symbols}
    pending_exit_reasons: Dict[str, Optional[str]] = {s: None for s in symbols}
    pending_allow_rebal: Dict[str, bool] = {s: False for s in symbols}
    last_eval_ym: Optional[tuple[int, int]] = None

    equity = np.empty(n_days, dtype=np.float64)
    pos_ratio = np.empty(n_days, dtype=np.float64)
    trades_records: List[dict] = []
    total_turnover = 0.0

    atr_stop_count = 0
    blocked_fridays = 0
    blocked_episodes = 0

    for i in range(n_days):
        dt = dates[i]
        if i > 0 and cash > 0.0 and cfg.cash_annual_rate > 0.0:
            cash *= (1.0 + cfg.cash_annual_rate) ** (delta_days[i] / 365.0)

        # Step 1: 执行 T-1 收盘挂单
        if any(pending_target_w[s] is not None for s in symbols):
            tot_before_sell = cash + sum(shares[s] * open_arr[s][i] for s in symbols)
            drift_thr = cfg.rebalance_drift_threshold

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
                des_val = tot_before_sell * des_w

                if des_w <= 1e-12:
                    cash += cur_val * (1.0 - cost)
                    total_turnover += cur_val / max(tot_before_sell, 1.0)
                    b_px = entry_price[s]
                    assert b_px is not None
                    trade_ret = (op_px * (1.0 - cost)) / (b_px * (1.0 + cost)) - 1.0
                    rsn = pending_exit_reasons[s] or "均线趋势"
                    trades_records.append(
                        {
                            "标的": s,
                            "离场原因": rsn,
                            "单笔收益率": float(trade_ret),
                        }
                    )
                    if rsn == "ATR移动止损":
                        # 记录真实止损卖出成交价（供动态方案 A 使用）
                        last_stop_sell_px[s] = float(op_px)
                    shares[s] = 0.0
                    entry_price[s] = None
                    buy_date[s] = None
                    peak_price[s] = 0.0
                    pending_target_w[s] = None
                    pending_exit_reasons[s] = None
                    pending_allow_rebal[s] = False
                elif pending_allow_rebal[s] and cur_val - des_val > tot_before_sell * drift_thr:
                    sell_val = cur_val - des_val
                    shares[s] -= sell_val / op_px
                    cash += sell_val * (1.0 - cost)
                    total_turnover += sell_val / max(tot_before_sell, 1.0)
                    pending_target_w[s] = None
                    pending_exit_reasons[s] = None
                    pending_allow_rebal[s] = False

            tot_open = cash + sum(shares[s] * open_arr[s][i] for s in symbols)
            buy_orders: List[tuple[str, float, bool]] = []
            for s in symbols:
                des_w = pending_target_w[s]
                if des_w is None or not tradable_arr[s][i]:
                    continue
                op_px = open_arr[s][i]
                cur_val = shares[s] * op_px
                des_val = tot_open * des_w
                if shares[s] <= 0.0 and des_w > 1e-12:
                    buy_orders.append((s, des_val, True))
                elif shares[s] > 0.0 and pending_allow_rebal[s] and des_val - cur_val > tot_open * drift_thr:
                    buy_orders.append((s, des_val - cur_val, False))
                else:
                    pending_target_w[s] = None
                    pending_exit_reasons[s] = None
                    pending_allow_rebal[s] = False

            tot_des_buy = sum(x[1] for x in buy_orders)
            if tot_des_buy > 1e-6 and cash > 1e-6:
                sc = min(1.0, cash / tot_des_buy)
                for s, amt, is_new in buy_orders:
                    alloc = amt * sc
                    if alloc <= 1e-6:
                        pending_target_w[s] = None
                        pending_exit_reasons[s] = None
                        pending_allow_rebal[s] = False
                        continue
                    op_px = open_arr[s][i]
                    shares[s] += alloc / (op_px * (1.0 + cost))
                    cash -= alloc
                    total_turnover += alloc / max(tot_open, 1.0)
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

        # Step 2: 盯市估值
        pos_val = sum(shares[s] * close_arr[s][i] for s in symbols)
        equity[i] = cash + pos_val
        pos_ratio[i] = pos_val / equity[i] if equity[i] > 0 else 0.0

        # Step 3: 生成收盘信号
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
            buf = cfg.buffer_pct
            atr_mult = cfg.atr_stop_mult
            assert atr_mult is not None

            for s in symbols:
                if fixed_cd[s] > 0:
                    fixed_cd[s] -= 1
                if not tradable_arr[s][i]:
                    continue
                ml = ma_l_arr[s][i]
                av20 = atr20_arr[s][i]
                av5 = atr5_arr[s][i]
                h20 = h20_arr[s][i]
                if np.isnan(ml):
                    continue
                c = close_arr[s][i]

                if trend_state[s] == 0:
                    if is_eval:
                        # 判断是否被冷静期拦截
                        is_blocked = False
                        if cooldown_mode == "fixed_10":
                            is_blocked = fixed_cd[s] > 0
                        elif cooldown_mode == "none_0":
                            is_blocked = False
                        elif cooldown_mode == "dynamic_price":
                            if in_dyn_cd[s]:
                                hit_new_high = (not np.isnan(h20)) and (c >= h20 - 1e-12)
                                hit_above_sell = (
                                    last_stop_sell_px[s] is not None and c > last_stop_sell_px[s]
                                )
                                if hit_new_high or hit_above_sell:
                                    in_dyn_cd[s] = False
                                else:
                                    is_blocked = True
                        elif cooldown_mode == "dynamic_vol":
                            if in_dyn_cd[s]:
                                vol_cooled = (
                                    not np.isnan(av5) and not np.isnan(av20) and av5 < av20
                                )
                                if vol_cooled:
                                    in_dyn_cd[s] = False
                                else:
                                    is_blocked = True

                        # 正常趋势买入条件
                        if c > ml * (1.0 + buf):
                            if is_blocked:
                                blocked_fridays += 1
                                if not episode_already_blocked[s]:
                                    blocked_episodes += 1
                                    episode_already_blocked[s] = True
                            else:
                                trend_state[s] = 1
                                peak_price[s] = c
                                state_changed = True
                else:
                    peak_price[s] = max(peak_price[s], c)
                    if is_eval:
                        hit_atr = (not np.isnan(av20)) and (c < peak_price[s] - atr_mult * av20)
                        hit_ma = c < ml * (1.0 - buf)
                        if hit_atr:
                            trend_state[s] = 0
                            peak_price[s] = 0.0
                            exit_reasons_today[s] = "ATR移动止损"
                            state_changed = True
                            atr_stop_count += 1
                            episode_already_blocked[s] = False
                            if cooldown_mode == "fixed_10":
                                fixed_cd[s] = cfg.cooldown_days
                            elif cooldown_mode in ("dynamic_price", "dynamic_vol"):
                                in_dyn_cd[s] = True
                                last_stop_sell_px[s] = float(c)  # 待次日开盘成交后覆盖为精确成交价
                        elif hit_ma:
                            trend_state[s] = 0
                            peak_price[s] = 0.0
                            exit_reasons_today[s] = "均线趋势"
                            state_changed = True

            need_monthly_rebal = len(symbols) > 1 and is_first_eval_of_month
            if state_changed or need_monthly_rebal:
                vol_today = {s: float(vol_arr[s][i]) for s in symbols}
                base_w = _compute_base_weights(
                    symbols=symbols,
                    static_weights=weights,
                    vol_today=vol_today,
                    weighting_mode="inv_vol",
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

    # 等权 B&H 基准
    bh_shares = {s: (float(cfg.initial_capital) * weights[s]) / (open_arr[s][0] * (1.0 + cost)) for s in symbols}
    bh_eq = np.array([sum(bh_shares[s] * close_arr[s][i] for s in symbols) for i in range(n_days)], dtype=np.float64)

    yrs = (dates[-1] - dates[0]).days / 365.25
    return CooldownExperimentResult(
        mode=cooldown_mode,
        label=label,
        nav_curve=pd.Series(equity / cfg.initial_capital, index=dates),
        bh_nav_curve=pd.Series(bh_eq / cfg.initial_capital, index=dates),
        trades=pd.DataFrame(trades_records, columns=["标的", "离场原因", "单笔收益率"]),
        atr_stop_count=atr_stop_count,
        blocked_fridays=blocked_fridays,
        blocked_episodes=blocked_episodes,
        avg_pos=float(pos_ratio.mean()),
        annual_turnover=float(total_turnover / yrs) if yrs > 0 else 0.0,
    )


def _format_market_table(
    market_title: str,
    data_dict: Dict[str, pd.DataFrame],
    names: Dict[str, str],
    cash_rate: float,
) -> None:
    from dataclasses import replace

    cfg = replace(DEFAULT_STRATEGY_CONFIG, one_way_cost=0.0015, cash_annual_rate=cash_rate)

    # 先做一致性核验：确认 fixed_10 与原 backtester.py 误差为 0.0000%
    weights = {s: 1.0 / len(data_dict) for s in data_dict}
    cs, ce = get_common_date_range(data_dict)
    ref_res = run_backtest(data_dict, weights, names, cfg, cs, ce)
    ref_m = evaluate_performance(ref_res.nav_curve, ref_res.trades, cash_rate)

    modes: List[tuple[CooldownMode, str]] = [
        ("fixed_10", "1. 基准 v2.0 (固定 10 交易日)"),
        ("none_0", "2. 无冷静期 (0 天下限对照)"),
        ("dynamic_price", "3. 动态方案 A (20日新高 或 站上止损价)"),
        ("dynamic_vol", "4. 动态方案 B (波动降温 ATR5 < ATR20)"),
    ]

    rows: List[dict] = []
    for mode, label in modes:
        res = run_cooldown_experiment(data_dict, names, cfg, mode, label)
        m = evaluate_performance(res.nav_curve, res.trades, cash_rate)

        if mode == "fixed_10":
            cagr_diff = abs(m["cagr"] - ref_m["cagr"])
            dd_diff = abs(m["max_dd"] - ref_m["max_dd"])
            assert cagr_diff < 1e-9 and dd_diff < 1e-9, (
                f"基准一致性校验失败！cagr_diff={cagr_diff}, dd_diff={dd_diff}"
            )

        rows.append(
            {
                "冷静期方案": label,
                "年化收益(CAGR)": f"{m['cagr']*100:.2f}%",
                "最大回撤": f"{m['max_dd']*100:.2f}%",
                "卡玛比率": f"{m['calmar']:.2f}",
                "夏普比率": f"{m['sharpe']:.2f}",
                "胜率": f"{m['win_rate']*100:.2f}%",
                "盈亏比": f"{m['pl_ratio']:.2f}",
                "总交易(笔)": int(m["trade_count"] or 0),
                "ATR止损(次)": res.atr_stop_count,
                "实际拦截买点(周次/独立事件)": f"{res.blocked_fridays} 周 / {res.blocked_episodes} 次",
            }
        )

    print("\n" + "=" * 114)
    print(
        f"{market_title} | 区间: {cs.strftime('%Y-%m-%d')} ~ {ce.strftime('%Y-%m-%d')} "
        f"| 单边成本 0.15% | 空仓年化 {cash_rate*100:.1f}% | [已通过原引擎 0 误差校验]"
    )
    print("=" * 114)
    print(tabulate(pd.DataFrame(rows), headers="keys", tablefmt="github", showindex=False))


def main() -> None:
    us_data = {s: _load_local_csv(US_CACHE_DIR / f"{s}_adj.csv") for s in US_POOL}
    cn_data = {s: _load_local_csv(CACHE_DIR / f"{s}_qfq.csv") for s in CN_POOL}

    _format_market_table(
        "一、美股候选池 1（SPY + SMH + SCHD + GLD，约 15 年）",
        us_data,
        US_POOL,
        cash_rate=0.03,
    )
    _format_market_table(
        "二、A 股候选池 2（科创50 + 半导体 + 红利低波 + 黄金，约 6 年）",
        cn_data,
        CN_POOL,
        cash_rate=0.012,
    )


if __name__ == "__main__":
    main()
