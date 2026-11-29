"""
中长线 ETF 趋势跟踪系统 (v2.0 方案 A 正式冻结版) — 美股 ETF 15 年跨市场盲测脚本

说明：
- 独立脚本，不修改任何 A 股实盘配置（config.py / live_signal.py）；
- 100% 复用 backtester.py 的 v2.0 正式冻结规则，零参数调优：
    MA200 (±2% 缓冲带) | 4.5×ATR(20) 周五移动止损 | 10 日冷却期
    60 日波动率倒数配仓 | 每月首个评估周五偏离 > 5% 调仓 | T+1 开盘成交 | 支持碎股
- 贴合币安美股实盘摩擦：单边成本 0.15%，对比空仓年化 0.0%（纯策略Alpha）与 3.0%（SGOV/理财停泊）双口径；
- 数据优先通过 yfinance (auto_adjust=True 复权含分红再投资) 拉取并缓存至 data/us/，失败自动回退 akshare。
"""

from __future__ import annotations

import argparse
from dataclasses import replace
from pathlib import Path
from typing import Dict, List, Tuple

import matplotlib
matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import pandas as pd
from tabulate import tabulate

from backtester import BacktestResult, run_backtest
from config import BASE_DIR, DEFAULT_STRATEGY_CONFIG, OUTPUT_DIR, StrategyConfig
from data_loader import get_common_date_range
from metrics import compute_drawdown, configure_chinese_font, evaluate_performance

US_CACHE_DIR: Path = BASE_DIR / "data" / "us"
STANDARD_COLUMNS = ["open", "high", "low", "close", "volume"]

US_TICKER_NAMES: Dict[str, str] = {
    "SPY": "标普500",
    "SMH": "美国半导体",
    "SCHD": "美股红利低波",
    "GLD": "美股黄金",
    "TLT": "20年+美债",
}

POOL_1_SYMS: List[str] = ["SPY", "SMH", "SCHD", "GLD"]
POOL_2_SYMS: List[str] = ["SMH", "SCHD", "GLD", "TLT"]

US_ONE_WAY_COST: float = 0.0015  # 币安美股 0.10% 平台费 + 0.05% 开盘滑点


# =============================================================================
# 一、美股复权日线数据拉取与本地缓存（data/us/）
# =============================================================================
def _standardize_us_df(df: pd.DataFrame, ticker: str) -> pd.DataFrame:
    """将 yfinance / akshare 返回的美股日线统一规范化为 DatetimeIndex + OHLCV float64。"""
    if df is None or df.empty:
        raise ValueError(f"美股标的 {ticker} 返回数据为空")

    out = df.copy()
    # 兼容 yfinance 新版 MultiIndex 列名，如 ('Close', 'SPY')
    if isinstance(out.columns, pd.MultiIndex):
        out.columns = [str(col[0]).strip().lower() for col in out.columns]
    else:
        out.columns = [str(col).strip().lower() for col in out.columns]

    if "date" in out.columns:
        out["date"] = pd.to_datetime(out["date"])
        out = out.set_index("date")
    else:
        out.index = pd.to_datetime(out.index)
        out.index.name = "date"

    # 去除时区信息，确保与 pandas Timestamp 切片完全兼容
    if getattr(out.index, "tz", None) is not None:
        out.index = out.index.tz_localize(None)

    missing = [c for c in STANDARD_COLUMNS if c not in out.columns]
    if missing:
        raise ValueError(f"美股标的 {ticker} 缺少字段 {missing}，实际列: {list(out.columns)}")

    for c in STANDARD_COLUMNS:
        out[c] = pd.to_numeric(out[c], errors="coerce")

    out = out.dropna(subset=["open", "high", "low", "close"])
    out = out[(out["open"] > 0) & (out["high"] > 0) & (out["low"] > 0) & (out["close"] > 0)]
    out = out[~out.index.duplicated(keep="last")].sort_index()
    return out[STANDARD_COLUMNS].astype(float)


TENCENT_US_CODES: Dict[str, str] = {
    "SPY": "usSPY.AM",
    "SMH": "usSMH.OQ",
    "SCHD": "usSCHD.AM",
    "GLD": "usGLD.AM",
    "TLT": "usTLT.OQ",
}


def _fetch_from_tencent_us(ticker: str, start_year: int = 2000, end_year: int = 2027) -> pd.DataFrame:
    """
    通过腾讯美股前复权接口（usfqkline）按 2 年分片拉取完整比例前复权（含分红拆股）日线。
    腾讯字段顺序为：[date, open, close, high, low, volume, ...]。
    """
    import requests

    code = TENCENT_US_CODES.get(ticker.upper())
    if not code:
        # 自动通过 smartbox 查询交易所后缀（.AM / .OQ / .N）
        sb = requests.get(
            f"https://smartbox.gtimg.cn/s3/?v=2&q={ticker}&t=us", timeout=8
        ).text
        for item in sb.split("^"):
            parts = item.split("~")
            if len(parts) >= 2 and parts[1].lower().startswith(f"{ticker.lower()}."):
                code = f"us{parts[1].upper()}"
                break
        if not code:
            raise ValueError(f"腾讯美股未找到标的 {ticker} 的交易所代码")

    records: List[dict] = []
    session = requests.Session()
    for y in range(start_year, end_year, 2):
        d1 = f"{y}-01-01"
        d2 = f"{y + 1}-12-31"
        url = f"https://web.ifzq.gtimg.cn/appstock/app/usfqkline/get?param={code},day,{d1},{d2},640,qfq"
        resp = session.get(url, timeout=12).json()
        node = (resp.get("data") or {}).get(code) or {}
        arr = node.get("qfqday") or node.get("day") or []
        for row in arr:
            if len(row) < 6:
                continue
            records.append(
                {
                    "date": row[0],
                    "open": row[1],
                    "close": row[2],
                    "high": row[3],
                    "low": row[4],
                    "volume": row[5],
                }
            )

    if not records:
        raise ValueError(f"腾讯美股接口 {code} 返回为空")
    return _standardize_us_df(pd.DataFrame(records), ticker)


def _fetch_us_etf(ticker: str) -> pd.DataFrame:
    """优先使用 yfinance(auto_adjust=True) 拉取复权日线，限流/失败时自动回退腾讯美股比例前复权接口。"""
    errors: List[str] = []

    # 1. 主数据源：yfinance（auto_adjust=True 包含分红再投资与拆股复权）
    try:
        import yfinance as yf

        raw = yf.download(
            ticker,
            start="2000-01-01",
            auto_adjust=True,
            progress=False,
            threads=False,
        )
        df = _standardize_us_df(raw, ticker)
        print(f"   -> 数据源: yfinance (auto_adjust=True)")
        return df
    except Exception as exc:
        errors.append(f"yfinance 失败: {exc}")

    # 2. 备用数据源：腾讯美股比例前复权（含分红再投资与拆股，无负价且不限流）
    try:
        df = _fetch_from_tencent_us(ticker)
        print(f"   -> yfinance 限流，已自动切换备用源: 腾讯美股前复权 (usfqkline)")
        return df
    except Exception as exc:
        errors.append(f"腾讯美股(usfqkline) 失败: {exc}")

    raise RuntimeError(
        f"美股 {ticker} 所有数据源拉取均失败（可检查网络或配置代理）: {' | '.join(errors)}"
    )


def load_us_etf(ticker: str, force_refresh: bool = False) -> pd.DataFrame:
    US_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    path = US_CACHE_DIR / f"{ticker}_adj.csv"

    if path.exists() and not force_refresh:
        df = pd.read_csv(path, index_col="date", parse_dates=["date"]).sort_index()
        df = df[STANDARD_COLUMNS].astype(float)
        print(
            f"[美股缓存] {ticker:4s} ({US_TICKER_NAMES.get(ticker, ticker):6s}): "
            f"{len(df):4d} 个交易日 ({df.index[0].strftime('%Y-%m-%d')} ~ {df.index[-1].strftime('%Y-%m-%d')}) -> {path.name}"
        )
        return df

    print(f"[在线拉取] 正在通过 yfinance(auto_adjust=True) 获取 {ticker} 复权全历史日线...")
    df = _fetch_us_etf(ticker)
    df.to_csv(path, index=True, date_format="%Y-%m-%d")
    print(
        f"[已缓存]   {ticker:4s} ({US_TICKER_NAMES.get(ticker, ticker):6s}): "
        f"{len(df):4d} 个交易日 ({df.index[0].strftime('%Y-%m-%d')} ~ {df.index[-1].strftime('%Y-%m-%d')}) -> {path.name}"
    )
    return df


# =============================================================================
# 二、表格格式化与图表输出
# =============================================================================
def _fmt_pct(v) -> str:
    return "-" if (v is None or pd.isna(v)) else f"{v * 100:.2f}%"


def _fmt_num(v) -> str:
    return "-" if (v is None or pd.isna(v)) else f"{v:.2f}"


def _make_row(label: str, mode: str, res: BacktestResult, is_bh: bool, rf: float) -> dict:
    period = f"{res.start_date.strftime('%Y-%m-%d')}~{res.end_date.strftime('%Y-%m-%d')}"
    m = evaluate_performance(
        res.bh_nav_curve if is_bh else res.nav_curve,
        None if is_bh else res.trades,
        cash_annual_rate=rf,
    )
    avg_pos = 1.0 if is_bh else float(res.position_ratio.mean())
    return {
        "组合/标的": label,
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


def _equal_weights(syms: List[str]) -> Dict[str, float]:
    w = 1.0 / len(syms)
    return {s: w for s in syms}


def plot_us_comparison(
    p1_r0: BacktestResult,
    p1_r3: BacktestResult,
    p2_r0: BacktestResult,
    p2_r3: BacktestResult,
    output_dir: Path = OUTPUT_DIR,
) -> Path:
    """绘制美股候选池 1 与候选池 2 的 15 年净值与回撤对比图（含 0% / 3% 空仓利率与 B&H）。"""
    configure_chinese_font()
    output_dir.mkdir(parents=True, exist_ok=True)

    fig, axes = plt.subplots(
        2, 2, figsize=(15.5, 9.2), gridspec_kw={"height_ratios": [2.3, 1.3]}
    )
    fig.patch.set_facecolor("white")

    panels = [
        (
            0,
            "美股候选池 1（SPY + SMH + SCHD + GLD）",
            p1_r0,
            p1_r3,
            "#1f77b4",
            "#2ca02c",
        ),
        (
            1,
            "美股候选池 2（SMH + SCHD + GLD + TLT）",
            p2_r0,
            p2_r3,
            "#d62728",
            "#ff7f0e",
        ),
    ]

    for col_idx, title, r0, r3, c_main, c_zero in panels:
        m3 = evaluate_performance(r3.nav_curve, r3.trades, cash_annual_rate=0.03)
        m0 = evaluate_performance(r0.nav_curve, r0.trades, cash_annual_rate=0.0)
        mb = evaluate_performance(r0.bh_nav_curve, None, cash_annual_rate=0.0)

        ax_top = axes[0, col_idx]
        ax_top.plot(
            r3.nav_curve.index, r3.nav_curve.values,
            color=c_main, linewidth=2.1,
            label=(
                f"v2.0 (空仓3%理财) | 年化{m3['cagr']*100:.2f}%, 回撤{m3['max_dd']*100:.2f}%, 卡玛{m3['calmar']:.2f}"
            ),
        )
        ax_top.plot(
            r0.nav_curve.index, r0.nav_curve.values,
            color=c_zero, linewidth=1.7, linestyle="-.",
            label=(
                f"v2.0 (空仓0%纯Alpha) | 年化{m0['cagr']*100:.2f}%, 回撤{m0['max_dd']*100:.2f}%, 卡玛{m0['calmar']:.2f}"
            ),
        )
        ax_top.plot(
            r0.bh_nav_curve.index, r0.bh_nav_curve.values,
            color="#7f7f7f", linewidth=1.4, linestyle="--", alpha=0.9,
            label=(
                f"等权买入并持有 | 年化{mb['cagr']*100:.2f}%, 回撤{mb['max_dd']*100:.2f}%, 卡玛{mb['calmar']:.2f}"
            ),
        )
        # 标出 2020-01-01 分界线（低利率慢牛 vs 高波动加息周期）
        ax_top.axvline(pd.Timestamp("2020-01-01"), color="#9467bd", linestyle=":", linewidth=1.1, alpha=0.8)
        ax_top.set_title(
            f"{title}\n({r0.start_date.strftime('%Y-%m-%d')} ~ {r0.end_date.strftime('%Y-%m-%d')}，单边成本 0.15%)",
            fontsize=11,
            fontweight="bold",
        )
        ax_top.set_ylabel("归一化净值 (对数刻度，起点=1.0)")
        ax_top.set_yscale("log")
        ax_top.grid(True, which="both", linestyle=":", alpha=0.45)
        ax_top.legend(loc="upper left", fontsize=8.2, frameon=True, facecolor="white", framealpha=0.92)

        ax_bot = axes[1, col_idx]
        dd_bh = compute_drawdown(r0.bh_nav_curve) * 100.0
        dd_r3 = compute_drawdown(r3.nav_curve) * 100.0
        dd_r0 = compute_drawdown(r0.nav_curve) * 100.0
        ax_bot.fill_between(dd_bh.index, dd_bh.values, 0.0, color="#cccccc", alpha=0.45, label="等权买入并持有回撤")
        ax_bot.plot(dd_bh.index, dd_bh.values, color="#888888", linewidth=1.0, linestyle="--")
        ax_bot.fill_between(dd_r3.index, dd_r3.values, 0.0, color=c_main, alpha=0.25)
        ax_bot.plot(dd_r3.index, dd_r3.values, color=c_main, linewidth=1.4, label="v2.0 (空仓3%) 回撤")
        ax_bot.plot(dd_r0.index, dd_r0.values, color=c_zero, linewidth=1.1, linestyle="-.", label="v2.0 (空仓0%) 回撤")
        ax_bot.axvline(pd.Timestamp("2020-01-01"), color="#9467bd", linestyle=":", linewidth=1.1, alpha=0.8)
        ax_bot.set_ylabel("回撤 (%)")
        ax_bot.set_xlabel("交易年份（紫虚线为 2020 年分界）")
        ax_bot.grid(True, linestyle=":", alpha=0.5)
        ax_bot.legend(loc="lower left", fontsize=8.3, frameon=True, facecolor="white", framealpha=0.92)
        ax_bot.xaxis.set_major_locator(mdates.YearLocator(2))
        ax_bot.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))

    fig.suptitle(
        "美股 ETF 15 年跨市场盲测：v2.0 方案 A（零调参）vs 等权买入并持有",
        fontsize=13.5,
        fontweight="bold",
        y=1.01,
    )
    plt.tight_layout()
    out_path = output_dir / "us_equity_drawdown.png"
    fig.savefig(out_path, dpi=160, bbox_inches="tight")
    plt.close(fig)
    return out_path


# =============================================================================
# 三、主回测与分阶段体检入口
# =============================================================================
def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="美股 ETF 15 年跨市场盲测（v2.0 方案 A 冻结版）")
    parser.add_argument("--refresh", action="store_true", help="强制重新在线拉取美股复权行情")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    print("=" * 98)
    print("中长线 ETF 趋势跟踪系统 (v2.0 方案 A 冻结版) — 美股 ETF 15 年跨市场盲测")
    print("=" * 98)
    print(
        "锁定规则: MA200 (±2%缓冲带) | 4.5×ATR(20) 周五移动止损 | 10日冷静期 | "
        "60日波动率倒数配仓 | 首周五偏离>5%调仓 | T+1开盘成交(碎股)"
    )
    print(f"币安美股摩擦口径: 单边成本 {US_ONE_WAY_COST*100:.2f}% | 空仓利率双口径: 0.0% vs 3.0%")
    print("-" * 98)

    # 1. 加载并缓存全部 5 只美股 ETF 复权数据
    all_tickers = ["SPY", "SMH", "SCHD", "GLD", "TLT"]
    us_data: Dict[str, pd.DataFrame] = {
        t: load_us_etf(t, force_refresh=args.refresh) for t in all_tickers
    }

    # 构造 0% 与 3% 空仓利率的严格冻结配置（仅改摩擦参数，核心策略参数一行不动）
    cfg_0: StrategyConfig = replace(
        DEFAULT_STRATEGY_CONFIG,
        one_way_cost=US_ONE_WAY_COST,
        cash_annual_rate=0.0,
    )
    cfg_3: StrategyConfig = replace(
        DEFAULT_STRATEGY_CONFIG,
        one_way_cost=US_ONE_WAY_COST,
        cash_annual_rate=0.03,
    )

    p1_data = {t: us_data[t] for t in POOL_1_SYMS}
    p2_data = {t: us_data[t] for t in POOL_2_SYMS}
    p1_start, p1_end = get_common_date_range(p1_data)
    p2_start, p2_end = get_common_date_range(p2_data)

    # =========================================================================
    # 一、完整周期（约 15 年）组合整体绩效汇总
    # =========================================================================
    p1_r0 = run_backtest(p1_data, _equal_weights(POOL_1_SYMS), US_TICKER_NAMES, cfg_0, p1_start, p1_end)
    p1_r3 = run_backtest(p1_data, _equal_weights(POOL_1_SYMS), US_TICKER_NAMES, cfg_3, p1_start, p1_end)
    p2_r0 = run_backtest(p2_data, _equal_weights(POOL_2_SYMS), US_TICKER_NAMES, cfg_0, p2_start, p2_end)
    p2_r3 = run_backtest(p2_data, _equal_weights(POOL_2_SYMS), US_TICKER_NAMES, cfg_3, p2_start, p2_end)

    port_rows = [
        _make_row("候选池1 (SPY+SMH+SCHD+GLD)", "v2.0 (空仓0.0%)", p1_r0, False, 0.0),
        _make_row("候选池1 (SPY+SMH+SCHD+GLD)", "v2.0 (空仓3.0%)", p1_r3, False, 0.03),
        _make_row("候选池1 (SPY+SMH+SCHD+GLD)", "等权买入并持有(rf=0%)", p1_r0, True, 0.0),
        _make_row("候选池1 (SPY+SMH+SCHD+GLD)", "等权买入并持有(rf=3%)", p1_r3, True, 0.03),
        _make_row("候选池2 (SMH+SCHD+GLD+TLT)", "v2.0 (空仓0.0%)", p2_r0, False, 0.0),
        _make_row("候选池2 (SMH+SCHD+GLD+TLT)", "v2.0 (空仓3.0%)", p2_r3, False, 0.03),
        _make_row("候选池2 (SMH+SCHD+GLD+TLT)", "等权买入并持有(rf=0%)", p2_r0, True, 0.0),
        _make_row("候选池2 (SMH+SCHD+GLD+TLT)", "等权买入并持有(rf=3%)", p2_r3, True, 0.03),
    ]

    print("\n" + "=" * 98)
    print("一、美股组合完整周期（约 15 年）绩效汇总对比")
    print("=" * 98)
    print(tabulate(pd.DataFrame(port_rows), headers="keys", tablefmt="github", showindex=False))
    print(
        f"[换手率] 候选池1 年均单边换手: {p1_r3.annual_turnover:.2f}x | "
        f"候选池2 年均单边换手: {p2_r3.annual_turnover:.2f}x"
    )

    # =========================================================================
    # 二、各单只美股 ETF 全历史表现对比
    # =========================================================================
    single_rows = []
    for t in all_tickers:
        r0 = run_backtest({t: us_data[t]}, {t: 1.0}, US_TICKER_NAMES, cfg_0)
        r3 = run_backtest({t: us_data[t]}, {t: 1.0}, US_TICKER_NAMES, cfg_3)
        lbl = f"{t} {US_TICKER_NAMES[t]}"
        single_rows.append(_make_row(lbl, "v2.0 (空仓0.0%)", r0, False, 0.0))
        single_rows.append(_make_row(lbl, "v2.0 (空仓3.0%)", r3, False, 0.03))
        single_rows.append(_make_row(lbl, "买入并持有(rf=0%)", r0, True, 0.0))

    print("\n" + "=" * 98)
    print("二、各单只美股 ETF 全历史独立回测（复权含分红再投资）")
    print("=" * 98)
    print(tabulate(pd.DataFrame(single_rows), headers="keys", tablefmt="github", showindex=False))

    # =========================================================================
    # 三、分阶段体检：2012~2019（低利率慢牛） vs 2020~2026（高波动加息周期）
    # =========================================================================
    stages: List[Tuple[str, pd.Timestamp, pd.Timestamp]] = [
        ("2012~2019 (低利率慢牛)", pd.Timestamp("2012-01-01"), pd.Timestamp("2019-12-31")),
        ("2020~2026 (高波动加息周期)", pd.Timestamp("2020-01-01"), p1_end),
    ]
    stage_rows = []
    for stage_name, st, ed in stages:
        for pool_label, syms, pdata in [
            ("候选池1 (SPY+SMH+SCHD+GLD)", POOL_1_SYMS, p1_data),
            ("候选池2 (SMH+SCHD+GLD+TLT)", POOL_2_SYMS, p2_data),
        ]:
            rs0 = run_backtest(pdata, _equal_weights(syms), US_TICKER_NAMES, cfg_0, st, ed)
            rs3 = run_backtest(pdata, _equal_weights(syms), US_TICKER_NAMES, cfg_3, st, ed)
            m0 = evaluate_performance(rs0.nav_curve, rs0.trades, 0.0)
            m3 = evaluate_performance(rs3.nav_curve, rs3.trades, 0.03)
            mb = evaluate_performance(rs0.bh_nav_curve, None, 0.0)
            stage_rows.append(
                {
                    "阶段": stage_name,
                    "组合": pool_label,
                    "v2.0(0%)年化": _fmt_pct(m0["cagr"]),
                    "v2.0(0%)最大回撤": _fmt_pct(m0["max_dd"]),
                    "v2.0(3%)年化": _fmt_pct(m3["cagr"]),
                    "v2.0(3%)最大回撤": _fmt_pct(m3["max_dd"]),
                    "v2.0(3%)卡玛": _fmt_num(m3["calmar"]),
                    "B&H年化": _fmt_pct(mb["cagr"]),
                    "B&H最大回撤": _fmt_pct(mb["max_dd"]),
                    "B&H卡玛": _fmt_num(mb["calmar"]),
                }
            )

    print("\n" + "=" * 98)
    print("三、分阶段体检（防单一时代红利：2012~2019 慢牛 vs 2020~2026 高波动周期）")
    print("=" * 98)
    print(tabulate(pd.DataFrame(stage_rows), headers="keys", tablefmt="github", showindex=False))

    # =========================================================================
    # 四、保存美股对比图表
    # =========================================================================
    chart_path = plot_us_comparison(p1_r0, p1_r3, p2_r0, p2_r3, output_dir=OUTPUT_DIR)
    print("\n" + "=" * 98)
    print(f"[图表已保存] {chart_path}")
    print("=" * 98)


if __name__ == "__main__":
    main()
