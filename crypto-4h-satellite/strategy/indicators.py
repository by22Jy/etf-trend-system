"""仅用交易所返回的已收盘 K 线计算信号。"""

from __future__ import annotations

from dataclasses import dataclass
from math import fsum, isfinite, sqrt
from operator import itemgetter
from typing import TYPE_CHECKING

from settings import (
    ATR_WINDOW, BARS_PER_YEAR, ENTRY_CHANNEL, EXIT_CHANNEL, MA_FAST_WINDOW, MA_SLOW_WINDOW, MA_WINDOW, VOL_WINDOW,
)

if TYPE_CHECKING:
    import pandas as pd


@dataclass(frozen=True)
class BarSnapshot:
    symbol: str
    open_time: int
    close_time: int
    open: float
    high: float
    low: float
    close: float
    ma60: float
    ma120: float
    ma240: float
    hh42: float
    ll21: float
    atr20: float
    vol20d: float
    trend_speed: float


def compute_snapshot(symbol: str, klines: list[dict] | pd.DataFrame) -> BarSnapshot:
    if len(klines) < 245:
        raise ValueError(f"{symbol} 已收盘 K 线不足 245 根（{len(klines)} 根）")
    fields = itemgetter("open_time", "close_time", "open", "high", "low", "close")
    records = klines.to_dict(orient="records") if not isinstance(klines, list) else klines
    bars = sorted((tuple(map(float, fields(row))) for row in records), key=itemgetter(0))
    opens, _, _, high, low, close = zip(*bars)
    if len(set(opens)) != len(bars) or not all(isfinite(value) for row in bars for value in row):
        raise ValueError(f"{symbol} 已收盘 K 线有重复时间或非有限数")

    tr = [high[0] - low[0]]
    tr.extend(max(h - lo, abs(h - prev), abs(lo - prev)) for h, lo, prev in zip(high[1:], low[1:], close))
    atr = fsum(tr[:ATR_WINDOW]) / ATR_WINDOW
    alpha = 1 / ATR_WINDOW
    for value in tr[ATR_WINDOW:]:
        atr = (1 - alpha) * atr + alpha * value
    ma60, ma120, ma240 = (fsum(close[-window:]) / window for window in (MA_FAST_WINDOW, MA_WINDOW, MA_SLOW_WINDOW))
    previous = close[-VOL_WINDOW - 1:-1]
    if 0 in previous:
        raise ValueError(f"{symbol} 波动率窗口内有零收盘价，无法计算收益率")
    returns = [current / prev - 1 for prev, current in zip(previous, close[-VOL_WINDOW:])]
    mean_return = fsum(returns) / VOL_WINDOW
    variance = fsum((r - mean_return) * (r - mean_return) for r in returns) / (VOL_WINDOW - 1)
    vol20d = sqrt(variance) * sqrt(BARS_PER_YEAR)
    trend_speed = sum(close[-1] > ma for ma in (ma60, ma120, ma240)) / 3.0
    indicators = (ma60, ma120, ma240, max(high[-ENTRY_CHANNEL - 1:-1]),
                  min(low[-EXIT_CHANNEL - 1:-1]), atr, vol20d, trend_speed)
    if not all(map(isfinite, indicators)) or vol20d < 0:
        raise ValueError(f"{symbol} 最新已收盘 K 线的指标无效")
    open_time, close_time, *ohlc = bars[-1]
    return BarSnapshot(symbol, int(open_time), int(close_time), *ohlc, *indicators)
