"""
中长线 ETF 趋势跟踪系统 (v2.0 方案 A) — 压力体检与跨品种盲测脚本

严格锁定全部核心策略参数不变：
  MA200 (±2% 缓冲带) | 4.5×ATR(20) 移动止损 | 10 日冷却期 | 60 日波动率倒数配仓 | 周五评估

测试清单：
  任务 1：审计 ATR 止损频率（仅周五 vs 每日） + 严苛摩擦条件（0.15%单边成本 / 1.2%空仓利率 / 取消持仓期月度微调）
  任务 2：剔除纳指 ETF(513100) 后的候选主池对比（纯 3 只 vs 黄金补位 4 只）
  任务 3：完全样本外跨品种盲测（沪深300 / 黄金 / 恒生科技 / 创业板）
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Dict, List

import matplotlib
matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import pandas as pd
from tabulate import tabulate

from backtester import BacktestResult, run_backtest
from config import DEFAULT_STRATEGY_CONFIG, OUTPUT_DIR, StrategyConfig
from data_loader import get_common_date_range, load_etf_pool
from metrics import compute_drawdown, configure_chinese_font, evaluate_performance


ALL_NAMES: Dict[str, str] = {
    "513100": "纳指ETF",
    "588000": "科创50ETF",
    "512480": "半导体ETF",
    "512890": "红利低波ETF",
    "518880": "黄金ETF",
    "510300": "沪深300ETF",
    "513180": "恒生科技ETF",
    "159915": "创业板ETF",
}


def _fmt_pct(v) -> str:
    return "-" if (v is None or pd.isna(v)) else f"{v * 100:.2f}%"


def _fmt_num(v) -> str:
    return "-" if (v is None or pd.isna(v)) else f"{v:.2f}"


def _row(label: str, mode: str, res: BacktestResult, is_bh: bool, rf: float) -> dict:
    period = f"{res.start_date.strftime('%Y-%m-%d')}~{res.end_date.strftime('%Y-%m-%d')}"
    m = evaluate_performance(
        res.bh_nav_curve if is_bh else res.nav_curve,
        None if is_bh else res.trades,
        cash_annual_rate=rf,
    )
    avg_pos = 1.0 if is_bh else float(res.position_ratio.mean())
    return {
        "测试组合/标的": label,
        "模式": mode,
        "回测区间": period,
        "年化收益(CAGR)": _fmt_pct(m["cagr"]),
        "最大回撤": _fmt_pct(m["max_dd"]),
        "卡玛比率": _fmt_num(m["calmar"]),
        "夏普比率": _fmt_num(m["sharpe"]),
        "胜率": _fmt_pct(m["win_rate"]),
        "盈亏比": _fmt_num(m["pl_ratio"]),
        "年均交易(次)": _fmt_num(m["annual_trades"]),
        "平均仓位": _fmt_pct(avg_pos),
    }


def _equal_weights(symbols: List[str]) -> Dict[str, float]:
    w = 1.0 / len(symbols)
    return {s: w for s in symbols}


def plot_stress_results(
    pool1_res: BacktestResult,
    pool2_res: BacktestResult,
    blind_res: BacktestResult,
    rf: float,
    output_dir: Path,
) -> Path:
    """绘制候选主池对比与跨品种盲测净值/回撤对比图。"""
    configure_chinese_font()
    output_dir.mkdir(parents=True, exist_ok=True)

    fig, axes = plt.subplots(
        2, 2, figsize=(15, 9), gridspec_kw={"height_ratios": [2.2, 1.3]}
    )
    fig.patch.set_facecolor("white")

    # 左列：任务 2 候选池 1 vs 候选池 2（严苛摩擦版）
    p1_m = evaluate_performance(pool1_res.nav_curve, pool1_res.trades, rf)
    p2_m = evaluate_performance(pool2_res.nav_curve, pool2_res.trades, rf)
    p1_bh = evaluate_performance(pool1_res.bh_nav_curve, None, rf)
    p2_bh = evaluate_performance(pool2_res.bh_nav_curve, None, rf)

    ax00 = axes[0, 0]
    ax00.plot(
        pool2_res.nav_curve.index, pool2_res.nav_curve.values,
        color="#1f77b4", linewidth=2.2,
        label=f"候选池2(+黄金) 策略 | 年化{p2_m['cagr']*100:.2f}%, 回撤{p2_m['max_dd']*100:.2f}%, 卡玛{p2_m['calmar']:.2f}",
    )
    ax00.plot(
        pool1_res.nav_curve.index, pool1_res.nav_curve.values,
        color="#2ca02c", linewidth=1.9,
        label=f"候选池1(纯3只) 策略 | 年化{p1_m['cagr']*100:.2f}%, 回撤{p1_m['max_dd']*100:.2f}%, 卡玛{p1_m['calmar']:.2f}",
    )
    ax00.plot(
        pool2_res.bh_nav_curve.index, pool2_res.bh_nav_curve.values,
        color="#7f7f7f", linewidth=1.3, linestyle="--",
        label=f"候选池2 等权持有 | 年化{p2_bh['cagr']*100:.2f}%, 回撤{p2_bh['max_dd']*100:.2f}%",
    )
    ax00.plot(
        pool1_res.bh_nav_curve.index, pool1_res.bh_nav_curve.values,
        color="#bcbd22", linewidth=1.2, linestyle=":",
        label=f"候选池1 等权持有 | 年化{p1_bh['cagr']*100:.2f}%, 回撤{p1_bh['max_dd']*100:.2f}%",
    )
    ax00.set_title("任务2：剔除纳指后的候选主池对比（严苛版：成本0.15%/货基1.2%/不月度微调）", fontsize=11, fontweight="bold")
    ax00.set_ylabel("归一化净值")
    ax00.grid(True, linestyle=":", alpha=0.5)
    ax00.legend(loc="upper left", fontsize=8.2, frameon=True, facecolor="white", framealpha=0.92)

    ax10 = axes[1, 0]
    ax10.fill_between(pool2_res.bh_nav_curve.index, compute_drawdown(pool2_res.bh_nav_curve) * 100, 0, color="#cccccc", alpha=0.45, label="候选池2 等权持有回撤")
    ax10.plot(pool1_res.nav_curve.index, compute_drawdown(pool1_res.nav_curve) * 100, color="#2ca02c", linewidth=1.4, label="候选池1 策略回撤")
    ax10.fill_between(pool2_res.nav_curve.index, compute_drawdown(pool2_res.nav_curve) * 100, 0, color="#1f77b4", alpha=0.28)
    ax10.plot(pool2_res.nav_curve.index, compute_drawdown(pool2_res.nav_curve) * 100, color="#1f77b4", linewidth=1.5, label="候选池2(+黄金) 策略回撤")
    ax10.set_ylabel("回撤 (%)")
    ax10.grid(True, linestyle=":", alpha=0.5)
    ax10.legend(loc="lower left", fontsize=8.5, frameon=True, facecolor="white", framealpha=0.92)
    ax10.xaxis.set_major_locator(mdates.YearLocator())
    ax10.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))

    # 右列：任务 3 跨品种盲测（沪深300 + 黄金 + 恒生科技 + 创业板）
    bm = evaluate_performance(blind_res.nav_curve, blind_res.trades, rf)
    bbh = evaluate_performance(blind_res.bh_nav_curve, None, rf)

    ax01 = axes[0, 1]
    ax01.plot(
        blind_res.nav_curve.index, blind_res.nav_curve.values,
        color="#d62728", linewidth=2.2,
        label=f"跨品种盲测 策略 | 年化{bm['cagr']*100:.2f}%, 回撤{bm['max_dd']*100:.2f}%, 卡玛{bm['calmar']:.2f}",
    )
    ax01.plot(
        blind_res.bh_nav_curve.index, blind_res.bh_nav_curve.values,
        color="#7f7f7f", linewidth=1.4, linestyle="--",
        label=f"盲测4只 等权持有 | 年化{bbh['cagr']*100:.2f}%, 回撤{bbh['max_dd']*100:.2f}%, 卡玛{bbh['calmar']:.2f}",
    )
    ax01.set_title(
        f"任务3：完全样本外跨品种盲测（沪深300/黄金/恒生科技/创业板，"
        f"{blind_res.start_date.strftime('%Y-%m')}~{blind_res.end_date.strftime('%Y-%m')}）",
        fontsize=11, fontweight="bold",
    )
    ax01.set_ylabel("归一化净值")
    ax01.grid(True, linestyle=":", alpha=0.5)
    ax01.legend(loc="upper left", fontsize=8.5, frameon=True, facecolor="white", framealpha=0.92)

    ax11 = axes[1, 1]
    ax11.fill_between(blind_res.bh_nav_curve.index, compute_drawdown(blind_res.bh_nav_curve) * 100, 0, color="#cccccc", alpha=0.45, label="等权持有回撤")
    ax11.fill_between(blind_res.nav_curve.index, compute_drawdown(blind_res.nav_curve) * 100, 0, color="#d62728", alpha=0.28)
    ax11.plot(blind_res.nav_curve.index, compute_drawdown(blind_res.nav_curve) * 100, color="#d62728", linewidth=1.5, label="盲测策略回撤")
    ax11.set_ylabel("回撤 (%)")
    ax11.grid(True, linestyle=":", alpha=0.5)
    ax11.legend(loc="lower left", fontsize=8.5, frameon=True, facecolor="white", framealpha=0.92)
    ax11.xaxis.set_major_locator(mdates.YearLocator())
    ax11.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))

    plt.tight_layout()
    out_path = output_dir / "stress_test_comparison.png"
    fig.savefig(out_path, dpi=160, bbox_inches="tight")
    plt.close(fig)
    return out_path


def main() -> None:
    print("=" * 96)
    print("中长线 ETF 趋势跟踪系统 (v2.0 方案 A) — 压力体检 + 主池调整 + 跨品种盲测")
    print("=" * 96)
    print("核心参数完全锁定不变: MA200 (±2%缓冲带) | 4.5×ATR(20) | 10日冷却期 | 60日波动率倒数配仓")
    print("-" * 96)

    # 1. 拉取并缓存全部 8 只 ETF 数据
    all_data = load_etf_pool(list(ALL_NAMES.keys()))

    # 严苛版配置（任务 1~3 统一基准）
    strict_fri_cfg = replace(
        DEFAULT_STRATEGY_CONFIG,
        one_way_cost=0.0015,
        cash_annual_rate=0.012,
        enable_rebalance=False,
        atr_check_freq="eval_day",
    )
    strict_daily_atr_cfg = replace(strict_fri_cfg, atr_check_freq="daily")

    # =========================================================================
    # 任务 1：审计 ATR 止损频率 & 去美颜严苛摩擦对比（基于原 4 只标的池）
    # =========================================================================
    orig_syms = ["513100", "588000", "512480", "512890"]
    orig_data = {s: all_data[s] for s in orig_syms}
    orig_w = _equal_weights(orig_syms)
    orig_start, orig_end = get_common_date_range(orig_data)

    r_base_fri = run_backtest(orig_data, orig_w, ALL_NAMES, DEFAULT_STRATEGY_CONFIG, orig_start, orig_end)
    r_base_day = run_backtest(
        orig_data, orig_w, ALL_NAMES,
        replace(DEFAULT_STRATEGY_CONFIG, atr_check_freq="daily"),
        orig_start, orig_end,
    )
    r_strict_fri_rebal = run_backtest(
        orig_data, orig_w, ALL_NAMES,
        replace(strict_fri_cfg, enable_rebalance=True),
        orig_start, orig_end,
    )
    r_strict_fri = run_backtest(orig_data, orig_w, ALL_NAMES, strict_fri_cfg, orig_start, orig_end)
    r_strict_day = run_backtest(orig_data, orig_w, ALL_NAMES, strict_daily_atr_cfg, orig_start, orig_end)

    t1_rows = [
        _row("原4只(基准条件: 0.08%/2.0%/月调)", "ATR仅周五检查(原代码默认)", r_base_fri, False, 0.02),
        _row("原4只(基准条件: 0.08%/2.0%/月调)", "ATR每日收盘检查", r_base_day, False, 0.02),
        _row("原4只(严苛成本: 0.15%/1.2%/保留月调)", "ATR仅周五检查", r_strict_fri_rebal, False, 0.012),
        _row("原4只(全严苛去美颜: 0.15%/1.2%/不月调)", "ATR仅周五检查(极简版)", r_strict_fri, False, 0.012),
        _row("原4只(全严苛去美颜: 0.15%/1.2%/不月调)", "ATR每日收盘检查", r_strict_day, False, 0.012),
        _row("原4只 等权买入并持有基准", "一直拿不动", r_strict_fri, True, 0.012),
    ]
    print("\n" + "=" * 96)
    print("任务 1：ATR 止损检查频率对比 & 严苛摩擦“去美颜”测试（原 4 只标的池）")
    print("=" * 96)
    print(tabulate(pd.DataFrame(t1_rows), headers="keys", tablefmt="github", showindex=False))
    print(
        f"[年均换手对比] 保留月度微调: {r_strict_fri_rebal.annual_turnover:.2f}x -> "
        f"取消月度微调(仅开仓定仓): {r_strict_fri.annual_turnover:.2f}x | "
        f"ATR改每日检查: {r_strict_day.annual_turnover:.2f}x"
    )

    # =========================================================================
    # 任务 2：剔除纳指 ETF(513100) 后的主标的池对比（全严苛版，ATR仅周五）
    # =========================================================================
    pool1_syms = ["588000", "512480", "512890"]
    pool2_syms = ["588000", "512480", "512890", "518880"]

    p1_data = {s: all_data[s] for s in pool1_syms}
    p2_data = {s: all_data[s] for s in pool2_syms}
    p1_s, p1_e = get_common_date_range(p1_data)
    p2_s, p2_e = get_common_date_range(p2_data)

    r_p1 = run_backtest(p1_data, _equal_weights(pool1_syms), ALL_NAMES, strict_fri_cfg, p1_s, p1_e)
    r_p1_day = run_backtest(p1_data, _equal_weights(pool1_syms), ALL_NAMES, strict_daily_atr_cfg, p1_s, p1_e)
    r_p2 = run_backtest(p2_data, _equal_weights(pool2_syms), ALL_NAMES, strict_fri_cfg, p2_s, p2_e)
    r_p2_day = run_backtest(p2_data, _equal_weights(pool2_syms), ALL_NAMES, strict_daily_atr_cfg, p2_s, p2_e)

    # 也输出黄金 ETF 单标的全历史表现供参考
    r_gold = run_backtest({"518880": all_data["518880"]}, {"518880": 1.0}, ALL_NAMES, strict_fri_cfg)

    t2_rows = [
        _row("候选池1 (科创50+半导体+红利低波)", "严苛v2.0 (ATR周五)", r_p1, False, 0.012),
        _row("候选池1 (科创50+半导体+红利低波)", "严苛v2.0 (ATR每日)", r_p1_day, False, 0.012),
        _row("候选池1 (科创50+半导体+红利低波)", "等权买入并持有", r_p1, True, 0.012),
        _row("候选池2 (科创50+半导体+红利+黄金)", "严苛v2.0 (ATR周五)", r_p2, False, 0.012),
        _row("候选池2 (科创50+半导体+红利+黄金)", "严苛v2.0 (ATR每日)", r_p2_day, False, 0.012),
        _row("候选池2 (科创50+半导体+红利+黄金)", "等权买入并持有", r_p2, True, 0.012),
        _row("附：518880 黄金ETF (单标的全历史)", "严苛v2.0 (ATR周五)", r_gold, False, 0.012),
        _row("附：518880 黄金ETF (单标的全历史)", "买入并持有", r_gold, True, 0.012),
    ]
    print("\n" + "=" * 96)
    print("任务 2：剔除纳指 ETF(513100) 后的候选主池对比（严苛摩擦版：0.15%成本 / 1.2%货基 / 不月调）")
    print("=" * 96)
    print(tabulate(pd.DataFrame(t2_rows), headers="keys", tablefmt="github", showindex=False))

    # =========================================================================
    # 任务 3：跨品种“盲测”（沪深300 / 黄金 / 恒生科技 / 创业板，一行参数不改）
    # =========================================================================
    blind_syms = ["510300", "518880", "513180", "159915"]
    blind_data = {s: all_data[s] for s in blind_syms}
    b_s, b_e = get_common_date_range(blind_data)

    t3_rows = []
    for sym in blind_syms:
        rs = run_backtest({sym: all_data[sym]}, {sym: 1.0}, ALL_NAMES, strict_fri_cfg)
        t3_rows.append(_row(f"{sym} {ALL_NAMES[sym]}", "严苛v2.0 (ATR周五)", rs, False, 0.012))
        t3_rows.append(_row(f"{sym} {ALL_NAMES[sym]}", "买入并持有", rs, True, 0.012))

    r_blind = run_backtest(blind_data, _equal_weights(blind_syms), ALL_NAMES, strict_fri_cfg, b_s, b_e)
    r_blind_day = run_backtest(blind_data, _equal_weights(blind_syms), ALL_NAMES, strict_daily_atr_cfg, b_s, b_e)
    r_blind_rebal = run_backtest(
        blind_data, _equal_weights(blind_syms), ALL_NAMES,
        replace(strict_fri_cfg, enable_rebalance=True), b_s, b_e,
    )

    t3_rows.append(_row("【盲测组合整体】4只", "严苛v2.0 (ATR周五/不月调)", r_blind, False, 0.012))
    t3_rows.append(_row("【盲测组合整体】4只", "严苛v2.0 (ATR每日/不月调)", r_blind_day, False, 0.012))
    t3_rows.append(_row("【盲测组合整体】4只", "严苛v2.0 (ATR周五/含月调)", r_blind_rebal, False, 0.012))
    t3_rows.append(_row("【盲测组合整体】4只", "等权买入并持有", r_blind, True, 0.012))

    print("\n" + "=" * 96)
    print(f"任务 3：跨品种样本外盲测（组合共同区间 {b_s.strftime('%Y-%m-%d')} ~ {b_e.strftime('%Y-%m-%d')}，严苛版）")
    print("=" * 96)
    print(tabulate(pd.DataFrame(t3_rows), headers="keys", tablefmt="github", showindex=False))

    chart_path = plot_stress_results(r_p1, r_p2, r_blind, rf=0.012, output_dir=OUTPUT_DIR)
    print(f"\n[图表已保存] {chart_path}")


if __name__ == "__main__":
    main()
