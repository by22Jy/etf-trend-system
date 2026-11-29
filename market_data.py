"""
美股 ETF 复权日线独立拉取模块（binance_us_live 专用，v2.2 安全加固版）

严格防污染保障：
1. 主源 yfinance(auto_adjust=True)：包含分红再投资与拆股比例复权；
2. 备源腾讯美股前复权（usfqkline）：
   - 动态计算拉取年份至当前年份+1（无 2027 硬编码过期风险）；
   - 严格只接受 qfqday 字段，绝不静默降级为未复权 day；
   - 严格校验 HTTP 状态码、业务 code==0，且在标的上市后的任意历史分片缺失/空返回均直接报错（杜绝中间缺口）；
3. 严格校验 OHLC 全为有限正数（拒绝 inf / NaN）、OHLC 逻辑自洽、无 >40% 疑似未复权跳变、近 250 交易日无 >15 天异常断档；
4. 缓存 CSV 采用原子写（tmp + fsync + os.replace），防止写入中断损坏旧缓存。
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np
import pandas as pd
import requests

from settings import PROJECT_ROOT

US_CACHE_DIR: Path = PROJECT_ROOT / "data" / "us"
STANDARD_COLUMNS = ["open", "high", "low", "close", "volume"]

TENCENT_US_CODES: Dict[str, str] = {
    "SPY": "usSPY.AM",
    "SMH": "usSMH.OQ",
    "SCHD": "usSCHD.AM",
    "GLD": "usGLD.AM",
    "TLT": "usTLT.OQ",
    "SGOV": "usSGOV.AM",
}


def _atomic_write_csv(df: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".csv.tmp")
    df.to_csv(tmp, index=True, date_format="%Y-%m-%d")
    with open(tmp, "rb+") as f:
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _standardize_and_validate_df(df: pd.DataFrame, ticker: str) -> pd.DataFrame:
    if df is None or df.empty:
        raise ValueError(f"美股标的 {ticker} 返回数据为空")

    out = df.copy()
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

    if getattr(out.index, "tz", None) is not None:
        out.index = out.index.tz_localize(None)

    missing = [c for c in STANDARD_COLUMNS if c not in out.columns]
    if missing:
        raise ValueError(f"美股标的 {ticker} 缺少字段 {missing}")

    for c in STANDARD_COLUMNS:
        out[c] = pd.to_numeric(out[c], errors="coerce")

    # 拒绝任何 NaN / Inf / -Inf / 非正 OHLC 污染数据
    ohlc = out[["open", "high", "low", "close"]]
    if not np.isfinite(ohlc.to_numpy(dtype=np.float64)).all():
        raise ValueError(f"美股标的 {ticker} 存在非有限 OHLC 值（NaN 或 Inf），拒绝使用污染行情！")
    if not (ohlc > 0).all().all():
        raise ValueError(f"美股标的 {ticker} 存在非正 OHLC 价格，拒绝使用污染行情！")
    if ((out["high"] + 1e-6) < out[["open", "close", "low"]].max(axis=1)).any():
        raise ValueError(f"美股标的 {ticker} 存在 high < max(open, close, low) 异常 K 线！")
    if ((out["low"] - 1e-6) > out[["open", "close", "high"]].min(axis=1)).any():
        raise ValueError(f"美股标的 {ticker} 存在 low > min(open, close, high) 异常 K 线！")

    out = out[~out.index.duplicated(keep="last")].sort_index()
    if len(out) < 250:
        raise ValueError(f"美股标的 {ticker} 历史交易日过少 ({len(out)} 天)，不足以计算 MA200")

    # 近 250 个交易日连续性检查：正常美股最长休市不超过 5~6 天，若出现 >15 天断档说明存在中间数据缺失
    recent_idx = out.index[-250:]
    gaps = recent_idx.to_series().diff().dt.days.dropna()
    if (gaps > 15).any():
        bad_dt = gaps[gaps > 15].index[0]
        raise ValueError(
            f"美股标的 {ticker} 近一年行情存在异常断档（{bad_dt.strftime('%Y-%m-%d')} 前缺少 {int(gaps.loc[bad_dt])} 天），拒绝使用残缺行情！"
        )

    # 复权完整性自检：宽基/行业 ETF 单日涨跌幅超过 40% 极可能是未复权拆股跳变
    pct = out["close"].pct_change().abs()
    bad_jumps = out.index[pct > 0.40]
    if len(bad_jumps) > 0:
        raise ValueError(
            f"美股标的 {ticker} 检测到疑似未复权拆股跳变（单日涨跌 >40%，日期示例: {bad_jumps[-1].strftime('%Y-%m-%d')}），"
            f"拒绝使用污染行情！"
        )

    return out[STANDARD_COLUMNS].astype(float)


def _fetch_tencent_qfq_strict(
    ticker: str,
    start_year: int = 2000,
    end_year: Optional[int] = None,
) -> pd.DataFrame:
    """
    严格拉取腾讯美股比例前复权：
    - 仅接受 qfqday，绝不回退未复权 day；
    - 校验 HTTP 200 与业务 code==0；
    - 标的上市后的每一个后续分片都必须返回非空 qfqday，杜绝中间缺口。
    """
    code = TENCENT_US_CODES.get(ticker.upper())
    if not code:
        raise ValueError(f"腾讯美股严格白名单未配置标的 {ticker}")

    cur_year = datetime.now().year
    eff_end_year = end_year if end_year is not None else (cur_year + 1)

    records: List[dict] = []
    session = requests.Session()
    seen_started = False

    for y in range(start_year, eff_end_year, 2):
        d1 = f"{y}-01-01"
        d2 = f"{min(y + 1, cur_year)}-12-31"
        url = f"https://web.ifzq.gtimg.cn/appstock/app/usfqkline/get?param={code},day,{d1},{d2},640,qfq"
        http_resp = session.get(url, timeout=12)
        http_resp.raise_for_status()
        resp = http_resp.json()

        if not isinstance(resp, dict) or resp.get("code") not in (0, "0", None):
            raise RuntimeError(f"腾讯接口 {code} ({d1}~{d2}) 返回错误码: {resp.get('code') if isinstance(resp, dict) else resp}")

        node = (resp.get("data") or {}).get(code) or {}
        if "qfqday" in node and node["qfqday"]:
            arr = node["qfqday"]
            seen_started = True
        elif "day" in node and node["day"]:
            raise RuntimeError(
                f"腾讯接口 {code} ({d1}~{d2}) 缺失 qfqday 前复权字段，拒绝降级使用未复权 day！"
            )
        else:
            if seen_started and y <= cur_year:
                raise RuntimeError(
                    f"腾讯接口 {code} 已上市后的中间分片 ({d1}~{d2}) 返回空数据，疑似分片丢失，拒绝使用残缺历史！"
                )
            continue

        for row in arr:
            if len(row) < 6:
                raise RuntimeError(f"腾讯接口 {code} ({d1}~{d2}) 存在字段不全的脏记录: {row}")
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
        raise RuntimeError(f"腾讯美股前复权接口 {code} 未返回任何有效 qfqday 记录")
    return _standardize_and_validate_df(pd.DataFrame(records), ticker)


def load_us_etf_strict(ticker: str, force_refresh: bool = True) -> pd.DataFrame:
    """加载严格复权的美股 ETF 日线数据（优先 yfinance auto_adjust=True，失败仅回退严格 qfqday）。"""
    US_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    path = US_CACHE_DIR / f"{ticker.upper()}_adj.csv"

    if path.exists() and not force_refresh:
        df = pd.read_csv(path, index_col="date", parse_dates=["date"]).sort_index()
        return _standardize_and_validate_df(df, ticker)

    errors: List[str] = []
    try:
        import yfinance as yf

        raw = yf.download(
            ticker.upper(),
            start="2000-01-01",
            auto_adjust=True,
            progress=False,
            threads=False,
        )
        df = _standardize_and_validate_df(raw, ticker)
        _atomic_write_csv(df, path)
        print(
            f"[复权日线] {ticker.upper():4s}: {len(df)} 天 "
            f"({df.index[0].strftime('%Y-%m-%d')} ~ {df.index[-1].strftime('%Y-%m-%d')}) [yfinance]"
        )
        return df
    except Exception as exc:
        errors.append(f"yfinance 失败: {exc}")

    try:
        df = _fetch_tencent_qfq_strict(ticker)
        _atomic_write_csv(df, path)
        print(
            f"[复权日线] {ticker.upper():4s}: {len(df)} 天 "
            f"({df.index[0].strftime('%Y-%m-%d')} ~ {df.index[-1].strftime('%Y-%m-%d')}) [腾讯严格qfq]"
        )
        return df
    except Exception as exc:
        errors.append(f"腾讯严格qfq失败: {exc}")

    raise RuntimeError(f"美股 {ticker} 严格复权行情拉取失败: {' | '.join(errors)}")
