"""Pure 1H breakout indicators, signals and risk sizing."""
from dataclasses import dataclass
from math import floor, isfinite

BAR_MS = 60 * 60 * 1000
FOUR_HOUR_MS = 4 * BAR_MS
DAY_MS = 24 * BAR_MS


def latest_closed_open(now_ms):
    return (now_ms // BAR_MS - 1) * BAR_MS


@dataclass(frozen=True)
class Indicators:
    close: float
    prior_high_240: float
    prior_low_240: float
    exit_high_120: float
    exit_low_120: float
    ema20_4h: float
    atr14_4h: float
    ema50_1d: float
    vol_ratio_1h: float


def _closed_contiguous(rows, now_ms, step, min_len, max_open_ms=None):
    bars = sorted(
        (k for k in rows if int(k[6]) < now_ms and (max_open_ms is None or int(k[0]) <= max_open_ms)),
        key=lambda k: int(k[0]),
    )
    if not bars:
        return None
    if max_open_ms is not None and int(bars[-1][0]) != max_open_ms:
        return None
    # Start at the latest contiguous segment; never bridge a missing bar.
    start = len(bars) - 1
    while start and int(bars[start][0]) - int(bars[start - 1][0]) == step:
        start -= 1
    if len(bars) - start < min_len:
        return None
    highs, lows, closes, volumes = zip(*(tuple(float(k[i]) for i in (2, 3, 4, 5))
                                         for k in bars[start:]))
    if any(not all(map(isfinite, (h, l, c, v))) or not (0 < l <= c <= h and v >= 0)
           for h, l, c, v in zip(highs, lows, closes, volumes)):
        raise ValueError("invalid closed kline")
    return highs, lows, closes, volumes


def _ema(closes, period):
    ema = sum(closes[:period]) / period
    alpha = 2 / (period + 1)
    for close in closes[period:]:
        ema += (close - ema) * alpha
    return ema


def indicators(rows_1h, rows_4h, rows_1d, now_ms, bar_ms):
    seg_1h = _closed_contiguous(rows_1h, now_ms, BAR_MS, 241, max_open_ms=bar_ms)
    if seg_1h is None:
        return None
    seg_4h = _closed_contiguous(rows_4h, now_ms, FOUR_HOUR_MS, 20)
    if seg_4h is None:
        return None
    seg_1d = _closed_contiguous(rows_1d, now_ms, DAY_MS, 50)
    if seg_1d is None:
        return None

    highs_1h, lows_1h, closes_1h, volumes_1h = seg_1h
    highs_4h, lows_4h, closes_4h, _ = seg_4h
    _, _, closes_1d, _ = seg_1d

    ema20_4h = _ema(closes_4h, 20)
    trs = [highs_4h[0] - lows_4h[0]] + [max(h - l, abs(h - prev), abs(l - prev))
                                        for h, l, prev in zip(highs_4h[1:], lows_4h[1:], closes_4h)]
    atr14_4h = sum(trs[:14]) / 14
    for tr in trs[14:]:
        atr14_4h += (tr - atr14_4h) / 14
    ema50_1d = _ema(closes_1d, 50)

    mean_vol = sum(volumes_1h[-21:-1]) / 20
    return Indicators(
        close=closes_1h[-1],
        prior_high_240=max(highs_1h[-241:-1]),
        prior_low_240=min(lows_1h[-241:-1]),
        exit_high_120=max(highs_1h[-121:-1]),
        exit_low_120=min(lows_1h[-121:-1]),
        ema20_4h=ema20_4h,
        atr14_4h=atr14_4h,
        ema50_1d=ema50_1d,
        vol_ratio_1h=volumes_1h[-1] / mean_vol if mean_vol else 0.0,
    )


def universe(info, tickers, held, cfg, now_ms=None):
    eligible = {r["symbol"] for r in info if (r["status"], r["contractType"], r["quoteAsset"])
                == ("TRADING", "PERPETUAL", "USDT")}
    rows = []
    for r in tickers:
        sym = r.get("symbol")
        if sym not in eligible:
            continue
        try:
            vol = float(r["quoteVolume"])
            chg = float(r.get("priceChangePercent", 0.0))
            last = float(r.get("lastPrice", 1.0))
            close_ms = float(r["closeTime"]) if "closeTime" in r and r["closeTime"] is not None else None
        except (KeyError, TypeError, ValueError):
            continue
        if not (isfinite(vol) and isfinite(chg) and isfinite(last) and last > 0 and vol >= cfg.min_quote_volume_24h):
            continue
        if now_ms is not None and close_ms is not None and (not isfinite(close_ms) or abs(now_ms - close_ms) > 120_000):
            continue
        rows.append((sym, vol, chg))

    selected = []
    if cfg.rank_change_size > 0:
        gainers = sorted((r for r in rows if r[2] > 0), key=lambda r: (-r[2], r[0]))[:cfg.rank_change_size]
        losers = sorted((r for r in rows if r[2] < 0), key=lambda r: (r[2], r[0]))[:cfg.rank_change_size]
        selected.extend(r[0] for r in gainers)
        selected.extend(r[0] for r in losers)
    seen = set(selected)
    if cfg.rank_volume_size > 0:
        added = 0
        for sym, _, _ in sorted(rows, key=lambda r: (-r[1], r[0])):
            if sym in seen:
                continue
            selected.append(sym)
            seen.add(sym)
            added += 1
            if added >= cfg.rank_volume_size:
                break
    return seen | set(held)


def stop_distance(entry, atr):
    return max(2.5 * atr, 0.04 * entry)


def entry_signal(ind, bid, ask, funding, slippage=0.0005, direction_mode="both", max_adverse_funding=0.0):
    if direction_mode not in ("both", "long_only", "short_only"):
        raise ValueError(f"invalid direction_mode: {direction_mode!r}")
    if not all(map(isfinite, (bid, ask, funding, slippage, max_adverse_funding))) or not 0 < bid <= ask or max_adverse_funding < 0:
        return None
    if (ask - bid) / ((bid + ask) / 2) > 0.0025:
        return None
    if min(ind.close, bid) > max(ind.prior_high_240, ind.ema20_4h, ind.ema50_1d):
        direction = 1
    elif max(ind.close, ask) < min(ind.prior_low_240, ind.ema20_4h, ind.ema50_1d):
        direction = -1
    else:
        return None
    if (direction_mode == "short_only" and direction != -1) or (direction_mode == "long_only" and direction != 1):
        return None
    if max_adverse_funding > 0 and direction * funding > max_adverse_funding:
        return None
    fill = market_fill(bid, ask, direction, slippage)
    if abs(fill - ind.close) > 0.75 * ind.atr14_4h:
        return None
    return direction, -direction * funding * 10000 + ind.vol_ratio_1h


def market_fill(bid, ask, direction, slippage):
    return ask * (1 + slippage) if direction == 1 else bid * (1 - slippage)


def donchian_exit(ind, direction):
    return ind.close < ind.exit_low_120 if direction == 1 else ind.close > ind.exit_high_120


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
