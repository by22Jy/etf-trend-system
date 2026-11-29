"""
中长线 ETF 趋势跟踪系统 (v1.0) — 数据拉取与本地缓存模块

功能：
1. 优先通过 akshare 拉取 A 股场内 ETF 的前复权（qfq）日线 OHLCV 数据；
   - 主数据源：ak.stock_zh_a_hist_tx（腾讯前复权日线，稳定且支持 ETF 复权）
   - 备用数据源：ak.fund_etf_hist_em（东方财富前复权日线，限流时自动回退）
2. 自动将拉取到的标准化数据缓存到本地 CSV / Parquet，避免重复请求接口；
3. 对齐、清洗日期与 OHLCV 字段，确保无缺失值或异常非正价格。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Dict, Iterable, Optional

import akshare as ak
import pandas as pd

from config import ADJUST, CACHE_DIR, CACHE_FORMAT, END_DATE, START_DATE

logger = logging.getLogger(__name__)

STANDARD_COLUMNS = ["open", "high", "low", "close", "volume"]


def _add_exchange_prefix(symbol: str) -> str:
    """为 6 位 ETF 代码补全交易所前缀（供腾讯/新浪接口使用）。"""
    code = symbol.strip().lower()
    if code.startswith(("sh", "sz")):
        return code
    # 上交所 ETF 一般为 5xxxxx；深交所 ETF 一般为 1xxxxx
    if code.startswith(("5", "6")):
        return f"sh{code}"
    return f"sz{code}"


def _cache_path(symbol: str, adjust: str = ADJUST, cache_dir: Path = CACHE_DIR) -> Path:
    cache_dir.mkdir(parents=True, exist_ok=True)
    ext = "parquet" if CACHE_FORMAT == "parquet" else "csv"
    return cache_dir / f"{symbol}_{adjust}.{ext}"


def _standardize_dataframe(df: pd.DataFrame, symbol: str) -> pd.DataFrame:
    """将不同接口返回的日线表统一规范化为 DatetimeIndex + OHLCV float64。"""
    if df is None or df.empty:
        raise ValueError(f"标的 {symbol} 返回数据为空")

    rename_map = {
        "日期": "date",
        "开盘": "open",
        "最高": "high",
        "最低": "low",
        "收盘": "close",
        "成交量": "volume",
        "成交额": "amount",
    }
    df = df.rename(columns=rename_map).copy()

    required = ["date", "open", "high", "low", "close", "volume"]
    missing = [col for col in required if col not in df.columns]
    if missing:
        raise ValueError(f"标的 {symbol} 缺少必要字段: {missing}，实际列为: {list(df.columns)}")

    df["date"] = pd.to_datetime(df["date"])
    for col in STANDARD_COLUMNS:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    df = df.dropna(subset=["date", "open", "high", "low", "close"])
    df = df[(df["open"] > 0) & (df["high"] > 0) & (df["low"] > 0) & (df["close"] > 0)]
    df = df.drop_duplicates(subset=["date"], keep="last").sort_values("date")
    df = df.set_index("date")[STANDARD_COLUMNS]

    if df.empty:
        raise ValueError(f"标的 {symbol} 清洗后无有效行情记录")
    return df


def _fetch_from_akshare(
    symbol: str,
    start_date: str = START_DATE,
    end_date: str = END_DATE,
    adjust: str = ADJUST,
) -> pd.DataFrame:
    """通过 akshare 拉取 ETF 前复权日线数据（主源腾讯，备源东财）。"""
    errors: list[str] = []

    # 1. 主数据源：腾讯前复权接口（支持场内 ETF，且不易触发东财 push2 限流）
    tx_symbol = _add_exchange_prefix(symbol)
    try:
        raw_tx = ak.stock_zh_a_hist_tx(
            symbol=tx_symbol,
            start_date=start_date,
            end_date=end_date,
            adjust=adjust,
        )
        df = _standardize_dataframe(raw_tx, symbol)
        logger.info("已通过 akshare(tx) 拉取 %s 前复权数据，共 %d 条", symbol, len(df))
        return df
    except Exception as exc:
        errors.append(f"stock_zh_a_hist_tx 失败: {exc}")

    # 2. 备用数据源：东方财富 ETF 历史行情接口
    try:
        raw_em = ak.fund_etf_hist_em(
            symbol=symbol,
            period="daily",
            start_date=start_date,
            end_date=end_date,
            adjust=adjust,
        )
        df = _standardize_dataframe(raw_em, symbol)
        logger.info("已通过 akshare(em) 拉取 %s 前复权数据，共 %d 条", symbol, len(df))
        return df
    except Exception as exc:
        errors.append(f"fund_etf_hist_em 失败: {exc}")

    raise RuntimeError(f"标的 {symbol} 所有数据源拉取均失败: {' | '.join(errors)}")


def _save_cache(df: pd.DataFrame, path: Path) -> None:
    if path.suffix == ".parquet":
        df.to_parquet(path, index=True)
    else:
        df.to_csv(path, index=True, date_format="%Y-%m-%d")


def _load_cache(path: Path) -> pd.DataFrame:
    if path.suffix == ".parquet":
        df = pd.read_parquet(path)
        df.index = pd.to_datetime(df.index)
    else:
        df = pd.read_csv(path, index_col="date", parse_dates=["date"])
    df = df.sort_index()
    return df[STANDARD_COLUMNS].astype(float)


def load_etf_data(
    symbol: str,
    start_date: str = START_DATE,
    end_date: str = END_DATE,
    adjust: str = ADJUST,
    force_refresh: bool = False,
    cache_dir: Path = CACHE_DIR,
) -> pd.DataFrame:
    """
    获取单只 ETF 的前复权日线 DataFrame（优先读本地缓存，未命中则通过 akshare 拉取并落盘）。
    """
    path = _cache_path(symbol, adjust=adjust, cache_dir=cache_dir)
    if path.exists() and not force_refresh:
        df = _load_cache(path)
        print(
            f"[缓存命中] {symbol}: {len(df)} 个交易日 "
            f"({df.index[0].strftime('%Y-%m-%d')} ~ {df.index[-1].strftime('%Y-%m-%d')}) -> {path.name}"
        )
        return df

    print(f"[在线拉取] 正在通过 akshare 获取 {symbol} ({adjust}) 历史日线数据...")
    df = _fetch_from_akshare(
        symbol=symbol,
        start_date=start_date,
        end_date=end_date,
        adjust=adjust,
    )
    _save_cache(df, path)
    print(
        f"[已缓存]   {symbol}: {len(df)} 个交易日 "
        f"({df.index[0].strftime('%Y-%m-%d')} ~ {df.index[-1].strftime('%Y-%m-%d')}) -> {path.name}"
    )
    return df


def load_etf_pool(
    symbols: Iterable[str],
    start_date: str = START_DATE,
    end_date: str = END_DATE,
    adjust: str = ADJUST,
    force_refresh: bool = False,
    cache_dir: Path = CACHE_DIR,
) -> Dict[str, pd.DataFrame]:
    """批量加载标的池中所有 ETF 的前复权日线数据。"""
    result: Dict[str, pd.DataFrame] = {}
    for sym in symbols:
        result[sym] = load_etf_data(
            symbol=sym,
            start_date=start_date,
            end_date=end_date,
            adjust=adjust,
            force_refresh=force_refresh,
            cache_dir=cache_dir,
        )
    return result


def get_common_date_range(data_dict: Dict[str, pd.DataFrame]) -> tuple[pd.Timestamp, pd.Timestamp]:
    """返回多只标的共同有数据的起始日期与结束日期。"""
    if not data_dict:
        raise ValueError("data_dict 不能为空")
    common_start = max(df.index.min() for df in data_dict.values())
    common_end = min(df.index.max() for df in data_dict.values())
    if common_start >= common_end:
        raise ValueError(f"标的池无重叠交易区间: start={common_start}, end={common_end}")
    return common_start, common_end
