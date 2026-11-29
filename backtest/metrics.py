"""
中长线 ETF 趋势跟踪系统 (v2.0) — 绩效评估、参数高原测试与可视化模块
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import matplotlib
matplotlib.use("Agg")  # 非交互后端，确保无 GUI 环境下稳定出图
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import seaborn as sns
from tabulate import tabulate

from backtester import BacktestResult, run_backtest
from config import (
    LONG_MA_GRID,
    SHORT_MA_GRID,
    V2_ATR_MULT_GRID,
    V2_LONG_MA_GRID,
    StrategyConfig,
)


def configure_chinese_font() -> None:
    """配置 Matplotlib 中文字体与负号显示。"""
    plt.rcParams["font.sans-serif"] = [
        "Songti SC",
        "STHeiti",
        "Heiti TC",
        "PingFang SC",
        "Arial Unicode MS",
        "SimHei",
        "DejaVu Sans",
    ]
    plt.rcParams["axes.unicode_minus"] = False


def compute_drawdown(nav: pd.Series) -> pd.Series:
    """计算回撤序列（非正值，如 -0.15 表示较历史高点回落 15%）。"""
    running_max = nav.cummax()
    return nav / running_max - 1.0


def evaluate_performance(
    nav: pd.Series,
    trades: Optional[pd.DataFrame],
    cash_annual_rate: float = 0.02,
) -> Dict[str, Optional[float]]:
    """
    计算标准量化绩效指标：
    - 年化收益率 (CAGR)
    - 最大回撤 (Max Drawdown)
    - 卡玛比率 (Calmar Ratio = 年化收益 / 最大回撤幅度)
    - 夏普比率 (Sharpe Ratio = 超额年化收益 / 年化波动率)
    - 胜率 (Win Rate)
    - 盈亏比 (Profit/Loss Ratio)
    - 年均交易次数 (Annual Trades)
    """
    total_days = (nav.index[-1] - nav.index[0]).days
    total_years = total_days / 365.25 if total_days > 0 else len(nav) / 252.0

    total_return = float(nav.iloc[-1] / nav.iloc[0] - 1.0)
    cagr = (
        float((nav.iloc[-1] / nav.iloc[0]) ** (1.0 / total_years) - 1.0)
        if total_years > 0
        else 0.0
    )

    dd = compute_drawdown(nav)
    max_dd = float(dd.min())  # <= 0
    calmar = float(cagr / abs(max_dd)) if abs(max_dd) > 1e-12 else np.nan

    daily_ret = nav.pct_change().dropna()
    rf_daily = (1.0 + cash_annual_rate) ** (1.0 / 252.0) - 1.0
    if len(daily_ret) > 1 and daily_ret.std(ddof=1) > 1e-12:
        sharpe = float(((daily_ret - rf_daily).mean() / daily_ret.std(ddof=1)) * np.sqrt(252.0))
    else:
        sharpe = 0.0

    if trades is None:
        win_rate = None
        pl_ratio = None
        annual_trades = None
        trade_count = None
        stop_loss_count = None
    elif trades.empty:
        win_rate = 0.0
        pl_ratio = 0.0
        annual_trades = 0.0
        trade_count = 0
        stop_loss_count = 0
    else:
        rets = trades["单笔收益率"].astype(float)
        wins = rets[rets > 0]
        losses = rets[rets <= 0]
        win_rate = float(len(wins) / len(rets))
        avg_win = float(wins.mean()) if len(wins) > 0 else 0.0
        avg_loss = float(abs(losses.mean())) if len(losses) > 0 else 0.0
        if avg_loss > 1e-12:
            pl_ratio = avg_win / avg_loss
        elif avg_win > 0:
            pl_ratio = float("inf")
        else:
            pl_ratio = 0.0
        trade_count = int(len(rets))
        annual_trades = float(trade_count / total_years) if total_years > 0 else 0.0
        stop_loss_count = int(trades["离场原因"].astype(str).str.contains("止损").sum())

    return {
        "total_return": total_return,
        "cagr": cagr,
        "max_dd": max_dd,
        "calmar": calmar,
        "sharpe": sharpe,
        "win_rate": win_rate,
        "pl_ratio": pl_ratio,
        "annual_trades": annual_trades,
        "trade_count": trade_count,
        "stop_loss_count": stop_loss_count,
    }


def _fmt_pct(val: Optional[float]) -> str:
    if val is None or pd.isna(val):
        return "-"
    return f"{val * 100:.2f}%"


def _fmt_num(val: Optional[float], digits: int = 2) -> str:
    if val is None or pd.isna(val):
        return "-"
    if np.isinf(val):
        return "∞"
    return f"{val:.{digits}f}"


def build_summary_table(
    single_results: Dict[str, BacktestResult],
    portfolio_result: BacktestResult,
    names: Dict[str, str],
    strategy_label: str = "趋势策略 v2.0",
    v1_portfolio_result: Optional[BacktestResult] = None,
    cash_annual_rate: float = 0.02,
) -> pd.DataFrame:
    """组装包含单标的明细与组合整体的策略 vs (v1.0对照) vs Buy & Hold 绩效汇总表。"""
    rows: List[dict] = []

    def _make_row(
        label: str,
        mode: str,
        period_str: str,
        m: Dict[str, Optional[float]],
        avg_pos: float,
    ) -> dict:
        return {
            "标的/组合": label,
            "模式": mode,
            "回测区间": period_str,
            "年化收益(CAGR)": _fmt_pct(m["cagr"]),
            "最大回撤": _fmt_pct(m["max_dd"]),
            "卡玛比率": _fmt_num(m["calmar"]),
            "夏普比率": _fmt_num(m["sharpe"]),
            "胜率": _fmt_pct(m["win_rate"]),
            "盈亏比": _fmt_num(m["pl_ratio"]),
            "年均交易(次)": _fmt_num(m["annual_trades"]),
            "平均仓位": _fmt_pct(avg_pos),
        }

    for sym, res in single_results.items():
        label = f"{sym} {names.get(sym, '')}"
        period_str = f"{res.start_date.strftime('%Y-%m-%d')}~{res.end_date.strftime('%Y-%m-%d')}"
        strat_m = evaluate_performance(res.nav_curve, res.trades, cash_annual_rate)
        bh_m = evaluate_performance(res.bh_nav_curve, None, cash_annual_rate)
        rows.append(_make_row(label, strategy_label, period_str, strat_m, float(res.position_ratio.mean())))
        rows.append(_make_row(label, "买入并持有", period_str, bh_m, 1.0))

    # 组合对比行
    p_period = (
        f"{portfolio_result.start_date.strftime('%Y-%m-%d')}~"
        f"{portfolio_result.end_date.strftime('%Y-%m-%d')}"
    )
    p_strat_m = evaluate_performance(portfolio_result.nav_curve, portfolio_result.trades, cash_annual_rate)
    rows.append(
        _make_row("【组合整体】", strategy_label, p_period, p_strat_m, float(portfolio_result.position_ratio.mean()))
    )
    if v1_portfolio_result is not None:
        v1_m = evaluate_performance(
            v1_portfolio_result.nav_curve, v1_portfolio_result.trades, cash_annual_rate
        )
        rows.append(
            _make_row(
                "【组合整体】",
                "v1.0 原版对照",
                p_period,
                v1_m,
                float(v1_portfolio_result.position_ratio.mean()),
            )
        )
    p_bh_m = evaluate_performance(portfolio_result.bh_nav_curve, None, cash_annual_rate)
    rows.append(_make_row("【组合整体】", "等权买入并持有", p_period, p_bh_m, 1.0))

    return pd.DataFrame(rows)


def run_parameter_plateau(
    data_dict: Dict[str, pd.DataFrame],
    weights: Dict[str, float],
    names: Dict[str, str],
    base_config: StrategyConfig,
    start_date: Optional[pd.Timestamp] = None,
    end_date: Optional[pd.Timestamp] = None,
) -> pd.DataFrame:
    """
    参数高原测试（防过拟合）：
    - v2.0 方案 A：遍历 长期均线 [100,120,150,180,200] × ATR止损倍数 [3.5,4.0,4.5,5.0,5.5]
    - v1.0 原版：  遍历 短期均线 [15,20,25] × 长期均线 [50,55,60,65,70]
    """
    records: List[dict] = []

    if base_config.strategy_mode == "v2_trend_atr":
        for l_ma in V2_LONG_MA_GRID:
            for atr_m in V2_ATR_MULT_GRID:
                cfg = replace(base_config, long_ma=l_ma, atr_stop_mult=atr_m)
                res = run_backtest(
                    data_dict=data_dict,
                    weights=weights,
                    names=names,
                    config=cfg,
                    start_date=start_date,
                    end_date=end_date,
                )
                m = evaluate_performance(res.nav_curve, res.trades, cfg.cash_annual_rate)
                records.append(
                    {
                        "row_val": l_ma,
                        "col_val": atr_m,
                        "param": f"MA{l_ma} / ATR×{atr_m:.1f}",
                        "cagr": m["cagr"],
                        "max_dd": m["max_dd"],
                        "calmar": m["calmar"],
                        "sharpe": m["sharpe"],
                        "win_rate": m["win_rate"],
                        "pl_ratio": m["pl_ratio"],
                        "annual_trades": m["annual_trades"],
                    }
                )
    else:
        for s_ma in SHORT_MA_GRID:
            for l_ma in LONG_MA_GRID:
                if s_ma >= l_ma:
                    continue
                cfg = replace(base_config, short_ma=s_ma, long_ma=l_ma)
                res = run_backtest(
                    data_dict=data_dict,
                    weights=weights,
                    names=names,
                    config=cfg,
                    start_date=start_date,
                    end_date=end_date,
                )
                m = evaluate_performance(res.nav_curve, res.trades, cfg.cash_annual_rate)
                records.append(
                    {
                        "row_val": s_ma,
                        "col_val": l_ma,
                        "param": f"MA({s_ma},{l_ma})",
                        "cagr": m["cagr"],
                        "max_dd": m["max_dd"],
                        "calmar": m["calmar"],
                        "sharpe": m["sharpe"],
                        "win_rate": m["win_rate"],
                        "pl_ratio": m["pl_ratio"],
                        "annual_trades": m["annual_trades"],
                    }
                )

    return pd.DataFrame(records)


def format_plateau_table(plateau_df: pd.DataFrame) -> str:
    """生成参数高原测试的终端对比表格。"""
    display = pd.DataFrame(
        {
            "参数组合": plateau_df["param"],
            "年化收益(CAGR)": plateau_df["cagr"].map(_fmt_pct),
            "最大回撤": plateau_df["max_dd"].map(_fmt_pct),
            "卡玛比率": plateau_df["calmar"].map(_fmt_num),
            "夏普比率": plateau_df["sharpe"].map(_fmt_num),
            "胜率": plateau_df["win_rate"].map(_fmt_pct),
            "盈亏比": plateau_df["pl_ratio"].map(_fmt_num),
            "年均交易(次)": plateau_df["annual_trades"].map(_fmt_num),
        }
    )
    return tabulate(display, headers="keys", tablefmt="github", showindex=False)


def plot_equity_and_drawdown(
    portfolio_result: BacktestResult,
    single_results: Dict[str, BacktestResult],
    names: Dict[str, str],
    config: StrategyConfig,
    output_dir: Path,
    v1_portfolio_result: Optional[BacktestResult] = None,
) -> Tuple[Path, Path]:
    """
    绘制并保存：
    1. output/equity_drawdown_comparison.png：组合净值曲线、回撤对比与仓位占比（含 v2.0 / v1.0 / B&H 三线对比）
    2. output/single_etf_comparison.png：各单标的策略 vs Buy & Hold 净值对比
    """
    configure_chinese_font()
    output_dir.mkdir(parents=True, exist_ok=True)

    is_v2 = config.strategy_mode == "v2_trend_atr"
    ver_tag = "v2.0 方案 A" if is_v2 else "v1.0 原版"

    # --- 图 1：组合净值 + 回撤 + 仓位占比 ---
    fig, axes = plt.subplots(
        3,
        1,
        figsize=(13, 10.2),
        sharex=True,
        gridspec_kw={"height_ratios": [3.3, 1.9, 1.2]},
    )
    fig.patch.set_facecolor("white")

    strat_nav = portfolio_result.nav_curve
    bh_nav = portfolio_result.bh_nav_curve
    strat_dd = compute_drawdown(strat_nav) * 100.0
    bh_dd = compute_drawdown(bh_nav) * 100.0
    pos_pct = portfolio_result.position_ratio * 100.0

    sm = evaluate_performance(strat_nav, portfolio_result.trades, config.cash_annual_rate)
    bm = evaluate_performance(bh_nav, None, config.cash_annual_rate)

    # Panel 1: 归一化净值曲线
    ax0 = axes[0]
    if is_v2:
        w_desc = "波动率倒数配仓" if config.weighting_mode == "inv_vol" else "等权配仓"
        atr_desc = f"ATR×{config.atr_stop_mult:.1f}" if config.atr_stop_mult else "无ATR止损"
        strat_legend = (
            f"趋势策略 {ver_tag} (MA{config.long_ma}±{int(config.buffer_pct*100)}%, {atr_desc}, {w_desc}) | "
            f"年化 {sm['cagr']*100:.2f}%, 最大回撤 {sm['max_dd']*100:.2f}%, 卡玛 {sm['calmar']:.2f}"
        )
    else:
        strat_legend = (
            f"趋势策略 {ver_tag} (MA{config.short_ma}/{config.long_ma}, 止损{int(config.stop_loss_pct*100)}%) | "
            f"年化 {sm['cagr']*100:.2f}%, 最大回撤 {sm['max_dd']*100:.2f}%, 卡玛 {sm['calmar']:.2f}"
        )

    ax0.plot(strat_nav.index, strat_nav.values, color="#1f77b4", linewidth=2.2, label=strat_legend)

    if v1_portfolio_result is not None:
        v1_nav = v1_portfolio_result.nav_curve
        v1_m = evaluate_performance(v1_nav, v1_portfolio_result.trades, config.cash_annual_rate)
        ax0.plot(
            v1_nav.index,
            v1_nav.values,
            color="#ff7f0e",
            linewidth=1.4,
            linestyle="-.",
            alpha=0.85,
            label=(
                f"v1.0 原版对照 (MA20/60, 8%硬止损) | "
                f"年化 {v1_m['cagr']*100:.2f}%, 最大回撤 {v1_m['max_dd']*100:.2f}%, 卡玛 {v1_m['calmar']:.2f}"
            ),
        )

    ax0.plot(
        bh_nav.index,
        bh_nav.values,
        color="#7f7f7f",
        linewidth=1.5,
        linestyle="--",
        alpha=0.9,
        label=(
            f"等权买入并持有基准 | "
            f"年化 {bm['cagr']*100:.2f}%, 最大回撤 {bm['max_dd']*100:.2f}%, 卡玛 {bm['calmar']:.2f}"
        ),
    )
    ax0.set_title(
        f"中长线 ETF 趋势跟踪系统 ({ver_tag}) — 组合净值与回撤对比 "
        f"({portfolio_result.start_date.strftime('%Y-%m-%d')} ~ {portfolio_result.end_date.strftime('%Y-%m-%d')})",
        fontsize=13,
        fontweight="bold",
        pad=12,
    )
    ax0.set_ylabel("归一化净值 (起点=1.0)", fontsize=10)
    ax0.grid(True, linestyle=":", alpha=0.5)
    ax0.legend(loc="upper left", frameon=True, facecolor="white", framealpha=0.92, fontsize=9)

    # Panel 2: 动态回撤对比
    ax1 = axes[1]
    ax1.fill_between(bh_dd.index, bh_dd.values, 0.0, color="#cccccc", alpha=0.45, label="买入并持有回撤")
    ax1.plot(bh_dd.index, bh_dd.values, color="#888888", linewidth=1.0, linestyle="--")
    if v1_portfolio_result is not None:
        v1_dd = compute_drawdown(v1_portfolio_result.nav_curve) * 100.0
        ax1.plot(v1_dd.index, v1_dd.values, color="#ff7f0e", linewidth=1.1, linestyle="-.", alpha=0.8, label="v1.0 原版回撤")
    ax1.fill_between(strat_dd.index, strat_dd.values, 0.0, color="#1f77b4", alpha=0.30, label=f"{ver_tag} 回撤")
    ax1.plot(strat_dd.index, strat_dd.values, color="#1f77b4", linewidth=1.4)
    ax1.set_ylabel("回撤 (%)", fontsize=10)
    ax1.grid(True, linestyle=":", alpha=0.5)
    ax1.legend(loc="lower left", frameon=True, facecolor="white", framealpha=0.9, fontsize=9)

    # Panel 3: 组合权益仓位占比
    ax2 = axes[2]
    ax2.fill_between(pos_pct.index, pos_pct.values, 0.0, color="#2ca02c", alpha=0.35)
    ax2.plot(
        pos_pct.index,
        pos_pct.values,
        color="#2ca02c",
        linewidth=1.1,
        label=f"{ver_tag} 实际持仓比例（剩余买货基吃{config.cash_annual_rate*100:.1f}%）",
    )
    ax2.set_ylim(-5, 108)
    ax2.set_ylabel("仓位 (%)", fontsize=10)
    ax2.set_xlabel("交易日期", fontsize=10)
    ax2.grid(True, linestyle=":", alpha=0.5)
    ax2.legend(loc="upper left", frameon=True, facecolor="white", framealpha=0.9, fontsize=9)
    ax2.xaxis.set_major_locator(mdates.YearLocator())
    ax2.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))

    plt.tight_layout()
    portfolio_chart_path = output_dir / "equity_drawdown_comparison.png"
    fig.savefig(portfolio_chart_path, dpi=160, bbox_inches="tight")
    plt.close(fig)

    # --- 图 2：单标的独立回测对比 (2x2 子图) ---
    n_etfs = len(single_results)
    ncols = 2
    nrows = int(np.ceil(n_etfs / ncols))
    fig2, axes2 = plt.subplots(nrows, ncols, figsize=(14, 4.4 * nrows))
    axes_flat = np.atleast_1d(axes2).ravel()

    for idx, (sym, res) in enumerate(single_results.items()):
        ax = axes_flat[idx]
        s_m = evaluate_performance(res.nav_curve, res.trades, config.cash_annual_rate)
        b_m = evaluate_performance(res.bh_nav_curve, None, config.cash_annual_rate)
        ax.plot(
            res.nav_curve.index,
            res.nav_curve.values,
            color="#1f77b4",
            linewidth=1.9,
            label=f"{ver_tag} | 年化 {s_m['cagr']*100:.1f}%, 回撤 {s_m['max_dd']*100:.1f}%",
        )
        ax.plot(
            res.bh_nav_curve.index,
            res.bh_nav_curve.values,
            color="#888888",
            linewidth=1.3,
            linestyle="--",
            label=f"一直持有 | 年化 {b_m['cagr']*100:.1f}%, 回撤 {b_m['max_dd']*100:.1f}%",
        )
        ax.set_title(
            f"{sym} {names.get(sym, '')} ({res.start_date.strftime('%Y-%m')} ~ {res.end_date.strftime('%Y-%m')})",
            fontsize=11,
            fontweight="bold",
        )
        ax.set_ylabel("净值", fontsize=9.5)
        ax.grid(True, linestyle=":", alpha=0.5)
        ax.legend(loc="upper left", fontsize=8.5, frameon=True, facecolor="white", framealpha=0.88)
        ax.xaxis.set_major_locator(mdates.YearLocator(2))
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))

    for idx in range(n_etfs, len(axes_flat)):
        axes_flat[idx].axis("off")

    fig2.suptitle(
        f"单标的独立回测：{ver_tag} vs 买入并持有（全历史前复权）",
        fontsize=13,
        fontweight="bold",
        y=1.01,
    )
    plt.tight_layout()
    single_chart_path = output_dir / "single_etf_comparison.png"
    fig2.savefig(single_chart_path, dpi=160, bbox_inches="tight")
    plt.close(fig2)

    return portfolio_chart_path, single_chart_path


def plot_parameter_plateau(
    plateau_df: pd.DataFrame,
    config: StrategyConfig,
    output_dir: Path,
) -> Path:
    """绘制参数高原热力图（年化收益、最大回撤、卡玛比率三联图）。"""
    configure_chinese_font()
    output_dir.mkdir(parents=True, exist_ok=True)

    piv_cagr = plateau_df.pivot(index="row_val", columns="col_val", values="cagr") * 100.0
    piv_dd = plateau_df.pivot(index="row_val", columns="col_val", values="max_dd") * 100.0
    piv_calmar = plateau_df.pivot(index="row_val", columns="col_val", values="calmar")

    is_v2 = config.strategy_mode == "v2_trend_atr"
    ylabel = "长期均线周期 (日)" if is_v2 else "短期均线 (日)"
    xlabel = "ATR 移动止损倍数" if is_v2 else "长期均线 (日)"
    title_suffix = "v2.0 方案 A（均线周期 × ATR 止损倍数）" if is_v2 else "v1.0 原版（短均线 × 长均线）"

    fig, axes = plt.subplots(1, 3, figsize=(16.5, 4.9))
    fig.patch.set_facecolor("white")

    sns.heatmap(piv_cagr, annot=True, fmt=".2f", cmap="YlGn", ax=axes[0], linewidths=0.5)
    axes[0].set_title("年化收益率 CAGR (%)", fontsize=11, fontweight="bold")
    axes[0].set_xlabel(xlabel)
    axes[0].set_ylabel(ylabel)

    sns.heatmap(piv_dd, annot=True, fmt=".2f", cmap="RdYlGn", ax=axes[1], linewidths=0.5)
    axes[1].set_title("最大回撤 MaxDD (%)", fontsize=11, fontweight="bold")
    axes[1].set_xlabel(xlabel)
    axes[1].set_ylabel("")

    sns.heatmap(piv_calmar, annot=True, fmt=".2f", cmap="YlGnBu", ax=axes[2], linewidths=0.5)
    axes[2].set_title("卡玛比率 (收益÷回撤)", fontsize=11, fontweight="bold")
    axes[2].set_xlabel(xlabel)
    axes[2].set_ylabel("")

    fig.suptitle(f"参数稳健性检验（防过拟合）：{title_suffix}", fontsize=13, fontweight="bold", y=1.03)
    plt.tight_layout()
    out_path = output_dir / "param_plateau_heatmap.png"
    fig.savefig(out_path, dpi=160, bbox_inches="tight")
    plt.close(fig)
    return out_path
