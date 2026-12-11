"""Pure H2 indicators, signals and risk sizing."""
from dataclasses import dataclass
from math import floor, isfinite

BAR_MS = 4 * 60 * 60 * 1000


def latest_closed_open(now_ms):
    return (now_ms // BAR_MS - 1) * BAR_MS


@dataclass(frozen=True)
class Indicators:
    close: float
    prior_high_60: float
    prior_low_60: float
    exit_high_30: float
    exit_low_30: float
    ema20_4h: float
    atr14_4h: float
    vol_ratio_4h: float


def indicators(rows, now_ms, bar_ms):
    bars = sorted((k for k in rows if int(k[6]) < now_ms and int(k[0]) <= bar_ms),
                  key=lambda k: int(k[0]))
    if not bars or int(bars[-1][0]) != bar_ms:
        return None
    # Start at the latest contiguous segment; never bridge a missing 4H bar.
    start = len(bars) - 1
    while start and int(bars[start][0]) - int(bars[start - 1][0]) == BAR_MS:
        start -= 1
    if len(bars) - start < 61:
        return None
    highs, lows, closes, volumes = zip(*(tuple(float(k[i]) for i in (2, 3, 4, 5))
                                         for k in bars[start:]))
    if any(not all(map(isfinite, (h, l, c, v))) or not (0 < l <= c <= h and v >= 0)
           for h, l, c, v in zip(highs, lows, closes, volumes)):
        raise ValueError("invalid closed kline")
    ema = sum(closes[:20]) / 20
    for close in closes[20:]:
        ema += (close - ema) * (2 / 21)
    trs = [highs[0] - lows[0]] + [max(h - l, abs(h - prev), abs(l - prev))
                                   for h, l, prev in zip(highs[1:], lows[1:], closes)]
    atr = sum(trs[:14]) / 14
    for tr in trs[14:]:
        atr += (tr - atr) / 14
    mean_vol = sum(volumes[-21:-1]) / 20
    return Indicators(closes[-1], max(highs[-61:-1]), min(lows[-61:-1]),
                      max(highs[-31:-1]), min(lows[-31:-1]), ema, atr,
                      volumes[-1] / mean_vol if mean_vol else 0.0)


def universe(info, tickers, held, cfg):
    eligible = {r["symbol"] for r in info if (r["status"], r["contractType"], r["quoteAsset"])
                == ("TRADING", "PERPETUAL", "USDT")}
    volumes = [(float(r["quoteVolume"]), r["symbol"]) for r in tickers if r["symbol"] in eligible]
    ranked = sorted(((-v, s) for v, s in volumes if isfinite(v) and v >= cfg.min_quote_volume_24h))
    return {s for _, s in ranked[:cfg.rank_top_n]} | set(held)


def stop_distance(entry, atr):
    return max(2.5 * atr, 0.04 * entry)


def entry_signal(ind, bid, ask, funding):
    if not all(map(isfinite, (bid, ask, funding))) or not 0 < bid <= ask:
        return None
    if (ask - bid) / ((bid + ask) / 2) > 0.0025:
        return None
    if ind.close > ind.prior_high_60 and min(ind.close, bid) > ind.ema20_4h:
        direction = 1
    elif ind.close < ind.prior_low_60 and max(ind.close, ask) < ind.ema20_4h:
        direction = -1
    else:
        return None
    if direction * funding > 0.0005:
        return None
    return direction, -direction * funding * 10000 + ind.vol_ratio_4h


def market_fill(bid, ask, direction, slippage):
    return ask * (1 + slippage) if direction == 1 else bid * (1 - slippage)


def donchian_exit(ind, direction):
    return ind.close < ind.exit_low_30 if direction == 1 else ind.close > ind.exit_high_30


def trailing_stop(pos, mark, cfg):
    d, entry = pos["direction"], pos["entry"]
    peak = max(pos["peak"], mark) if d == 1 else min(pos["peak"], mark)
    if d * (peak - entry) < 1.5 * pos["initial_distance"]:
        return peak, pos["stop"]
    proposed = peak - d * 4.0 * pos["atr"]
    net = d * (proposed - entry) - (entry + proposed) * (cfg.fee + cfg.slippage)
    if proposed > 0 and d * (proposed - pos["stop"]) > 0 and net > 0:
        return peak, proposed
    return peak, pos["stop"]


def size(entry, distance, direction, balance, equity, positions, cfg):
    capital = max(0, min(balance, equity, cfg.max_capital_usd))
    lev = max(1, min(cfg.max_leverage, floor(0.4 * entry / distance)))
    if distance / entry > 0.15 or not capital:
        return 0.0, lev
    risks = [(p["direction"], p["qty"] * max(0, p["direction"] * (p["entry"] - p["stop"])))
             for p in positions]
    risk = min(capital * 0.015, capital * 0.06 - sum(r for _, r in risks),
               capital * 0.045 - sum(r for d, r in risks if d == direction))
    margin = min(capital * 0.15, capital * 0.40 - sum(p["qty"] * p["entry"] / p["leverage"]
                                                     for p in positions))
    return max(0, min(risk / distance, margin * lev / entry)), lev
