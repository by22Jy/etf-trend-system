"""
中长线 ETF 趋势跟踪系统 (v2.0 方案 A) — 主入口

运行方式：
    python main.py                        # 默认运行 v2.0 方案 A（带 v1.0 历史对照）
    python main.py --weighting equal      # v2.0 切换为等权配仓（对比波动率倒数配仓）
    python main.py --version v1           # 切回 v1.0 原版
    python main.py --refresh              # 强制重新拉取最新行情数据
"""

from __future__ import annotations

import argparse
from dataclasses import replace
from typing import Dict

from tabulate import tabulate

from backtester import BacktestResult, run_backtest
from config import (
    DEFAULT_ETF_POOL,
    DEFAULT_STRATEGY_CONFIG,
    LONG_MA_GRID,
    OUTPUT_DIR,
    SHORT_MA_GRID,
    V1_STRATEGY_CONFIG,
    V2_ATR_MULT_GRID,
    V2_LONG_MA_GRID,
)
from data_loader import get_common_date_range, load_etf_pool
from metrics import (
    build_summary_table,
    format_plateau_table,
    plot_equity_and_drawdown,
    plot_parameter_plateau,
    run_parameter_plateau,
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="中长线 ETF 趋势跟踪系统 (v2.0) 回测程序")
    parser.add_argument(
        "--version",
        choices=["v2", "v1"],
        default="v2",
        help="策略版本：v2（方案 A：长周期均线+缓冲带+ATR移动止损+波动率倒数配仓）或 v1（原版）",
    )
    parser.add_argument(
        "--weighting",
        choices=["inv_vol", "equal"],
        default=None,
        help="组合配仓方式：inv_vol（波动率倒数配仓）或 equal（固定等权）",
    )
    parser.add_argument(
        "--freq",
        choices=["daily", "weekly_friday"],
        default=None,
        help="信号评估频率：weekly_friday（仅每周五收盘）或 daily（每日收盘）",
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="忽略本地缓存，强制通过 akshare 重新拉取行情数据",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    base_cfg = DEFAULT_STRATEGY_CONFIG if args.version == "v2" else V1_STRATEGY_CONFIG
    config = replace(
        base_cfg,
        weighting_mode=args.weighting or base_cfg.weighting_mode,
        signal_freq=args.freq or base_cfg.signal_freq,
    )
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    symbols = list(DEFAULT_ETF_POOL.keys())
    names: Dict[str, str] = {s: str(meta["name"]) for s, meta in DEFAULT_ETF_POOL.items()}
    weights: Dict[str, float] = {s: float(meta["weight"]) for s, meta in DEFAULT_ETF_POOL.items()}

    is_v2 = config.strategy_mode == "v2_trend_atr"
    ver_title = "v2.0 方案 A" if is_v2 else "v1.0 原版"

    print("=" * 92)
    print(f"中长线 ETF 趋势跟踪系统 ({ver_title}) — 回测启动")
    print("=" * 92)
    if is_v2:
        w_text = "波动率倒数配仓(60日)" if config.weighting_mode == "inv_vol" else "固定等权配仓"
        atr_text = f"{config.atr_stop_mult:.1f}×ATR({config.atr_window})" if config.atr_stop_mult else "关闭"
        print(
            f"参数配置: MA{config.long_ma} (±{config.buffer_pct*100:.0f}%缓冲带) | "
            f"移动止损 {atr_text} | 止损冷却 {config.cooldown_days}交易日 | "
            f"配仓: {w_text} | 评估频率: {config.signal_freq}"
        )
    else:
        print(
            f"参数配置: MA({config.short_ma}/{config.long_ma}) | 硬止损 {config.stop_loss_pct*100:.1f}% | "
            f"评估频率: {config.signal_freq}"
        )
    print(
        f"交易摩擦: 单边成本 {config.one_way_cost*100:.2f}% | 空仓年化 {config.cash_annual_rate*100:.1f}% | "
        "标的池: " + ", ".join(f"{s} {names[s]}" for s in symbols)
    )
    print("-" * 92)

    # 1. 加载数据（优先读本地缓存）
    data_dict = load_etf_pool(symbols, force_refresh=args.refresh)
    common_start, common_end = get_common_date_range(data_dict)
    print(
        f"[组合对齐区间] {common_start.strftime('%Y-%m-%d')} ~ {common_end.strftime('%Y-%m-%d')} "
        f"(约 {(common_end - common_start).days / 365.25:.2f} 年)"
    )

    # 2. 单标的独立回测（各标的取完整历史）
    single_results: Dict[str, BacktestResult] = {}
    for sym in symbols:
        single_results[sym] = run_backtest(
            data_dict={sym: data_dict[sym]},
            weights={sym: 1.0},
            names=names,
            config=config,
        )

    # 3. 组合整体回测（共同起始日开始）
    portfolio_result = run_backtest(
        data_dict=data_dict,
        weights=weights,
        names=names,
        config=config,
        start_date=common_start,
        end_date=common_end,
    )

    # 如果当前跑的是 v2.0，额外跑一次 v1.0 原版作为直观对照
    v1_portfolio_result = (
        run_backtest(
            data_dict=data_dict,
            weights=weights,
            names=names,
            config=V1_STRATEGY_CONFIG,
            start_date=common_start,
            end_date=common_end,
        )
        if is_v2
        else None
    )

    # 4. 打印终端绩效汇总表
    summary_df = build_summary_table(
        single_results=single_results,
        portfolio_result=portfolio_result,
        names=names,
        strategy_label=f"趋势策略 {ver_title}",
        v1_portfolio_result=v1_portfolio_result,
        cash_annual_rate=config.cash_annual_rate,
    )
    print("\n" + "=" * 92)
    print(f"一、核心绩效汇总表（{ver_title} vs 买入并持有基准）")
    print("=" * 92)
    print(tabulate(summary_df, headers="keys", tablefmt="github", showindex=False))

    # 离场原因拆解与期末持仓
    trades_df = portfolio_result.trades
    if not trades_df.empty:
        reason_counts = trades_df["离场原因"].value_counts().to_dict()
        reason_str = " | ".join(f"{k}: {v} 笔" for k, v in reason_counts.items())
    else:
        reason_str = "无已平仓交易"
    print(
        f"\n[组合已平仓统计] 共 {len(trades_df)} 笔完整交易 | {reason_str} | "
        f"年均单边换手: {portfolio_result.annual_turnover:.2f} 倍"
    )
    if portfolio_result.open_positions:
        print("[回测期末仍持仓标的（已计入净值曲线，未计入已平仓胜率）]:")
        open_display = [
            {
                "标的": p["标的"],
                "标的名称": p["标的名称"],
                "买入日期": p["买入日期"],
                "买入价格": f"{p['买入价格']:.4f}",
                "期末收盘价": f"{p['最新收盘价']:.4f}",
                "当前浮盈": f"{p['浮盈率']*100:.2f}%",
            }
            for p in portfolio_result.open_positions
        ]
        print(tabulate(open_display, headers="keys", tablefmt="github"))

    # 5. 保存组合逐笔交易明细 CSV
    trades_csv_path = OUTPUT_DIR / "trades.csv"
    export_trades = trades_df.copy()
    if not export_trades.empty:
        export_trades["单笔收益率"] = export_trades["单笔收益率"].map(lambda x: f"{x * 100:.2f}%")
    export_trades.to_csv(trades_csv_path, index=False, encoding="utf-8-sig")

    # 6. 参数高原测试（防过拟合）
    print("\n" + "=" * 92)
    if is_v2:
        print(
            f"二、参数高原测试（长期均线 {V2_LONG_MA_GRID} × ATR 止损倍数 {V2_ATR_MULT_GRID}，基于组合回测）"
        )
    else:
        print(
            f"二、参数高原测试（短期均线 {SHORT_MA_GRID} × 长期均线 {LONG_MA_GRID}，基于组合回测）"
        )
    print("=" * 92)
    plateau_df = run_parameter_plateau(
        data_dict=data_dict,
        weights=weights,
        names=names,
        base_config=config,
        start_date=common_start,
        end_date=common_end,
    )
    print(format_plateau_table(plateau_df))
    print(
        f"\n[高原稳健性概览] 共 {len(plateau_df)} 组参数 | "
        f"年化收益区间: {plateau_df['cagr'].min()*100:.2f}% ~ {plateau_df['cagr'].max()*100:.2f}% "
        f"(中位数 {plateau_df['cagr'].median()*100:.2f}%) | "
        f"最大回撤区间: {plateau_df['max_dd'].min()*100:.2f}% ~ {plateau_df['max_dd'].max()*100:.2f}% | "
        f"卡玛比率区间: {plateau_df['calmar'].min():.2f} ~ {plateau_df['calmar'].max():.2f} "
        f"(中位数 {plateau_df['calmar'].median():.2f})"
    )

    # 7. 生成可视化图表
    portfolio_chart, single_chart = plot_equity_and_drawdown(
        portfolio_result=portfolio_result,
        single_results=single_results,
        names=names,
        config=config,
        output_dir=OUTPUT_DIR,
        v1_portfolio_result=v1_portfolio_result,
    )
    plateau_chart = plot_parameter_plateau(plateau_df, config=config, output_dir=OUTPUT_DIR)

    print("\n" + "=" * 92)
    print("三、输出产物清单")
    print("=" * 92)
    print(f"- 组合净值与回撤对比图: {portfolio_chart}")
    print(f"- 单标的策略对比图:     {single_chart}")
    print(f"- 参数高原热力图:       {plateau_chart}")
    print(f"- 完整逐笔交易明细表:   {trades_csv_path}")
    print("=" * 92)


if __name__ == "__main__":
    main()
