import os
import unittest
from collections import Counter
from dataclasses import replace
from decimal import Decimal as D
from math import fsum, sqrt
from pathlib import Path
from statistics import stdev

from settings import BAR_MS, KLINE_FETCH_LIMIT, SYMBOLS, Settings
from strategy.engine import (
    Buy, Sell, account_equity, apply_ack_skim, btc_regime_open, buy_budgets, evaluate_profit_skim,
    evaluate_signals, raw_target_weight,
)
from strategy.indicators import BarSnapshot, compute_snapshot

BTC, ETH, SOL, BNB = SYMBOLS
DATA_DIR = Path(os.environ.get("CRYPTO_4H_PARQUET_DIR", Path(__file__).resolve().parents[2] / "satellite_arena/data/crypto_4h"))
MARKET = {"step_size": D("0.05"), "min_notional": D("5")}
ENTRY = "DONCHIAN_42_HIGH_MA120"


def kline(i, close, high=None, low=None):
    return {"open_time": i * BAR_MS, "close_time": (i + 1) * BAR_MS - 1,
            "open": close, "high": close + 2 if high is None else high,
            "low": close - 2 if low is None else low, "close": close}


class IndicatorTests(unittest.TestCase):
    def test_synthetic_indicators_without_pandas(self):
        bars = [kline(i, 100 + 2 * (i % 13), 127 + i % 7, 98 - i % 5) for i in range(300)]
        bars[8] = kline(8, 150, 151, 149)  # gap: TR is not just high - low
        tr = [bars[0]["high"] - bars[0]["low"]]
        for previous, current in zip(bars, bars[1:]):
            tr.append(max(current["high"], previous["close"]) - min(current["low"], previous["close"]))
        with self.assertRaisesRegex(ValueError, "不足 245 根"):
            compute_snapshot(BTC, bars[:244])
        for i in (244, 249, 299):
            with self.subTest(i=i):
                # Closed-form weighted seed and subsequent true ranges, independent of the recurrence.
                atr = fsum(tr[:20]) / 20 * 0.95 ** (i - 19) + fsum(tr[j] * 0.95 ** (i - j) / 20 for j in range(20, i + 1))
                close = [row["close"] for row in bars[:i+1]]
                averages = {f"ma{w}": sum(close[-w:]) / w for w in (60, 120, 240)}
                expected = averages | {"hh42": max(row["high"] for row in bars[i-42:i]),
                                       "ll21": min(row["low"] for row in bars[i-21:i]), "atr20": atr,
                                       "vol20d": stdev(close[j] / close[j-1] - 1 for j in range(i-119, i+1)) * sqrt(2191.5),
                                       "trend_speed": sum(close[-1] > ma for ma in averages.values()) / 3}
                snapshot = compute_snapshot(BTC, list(reversed(bars[:i+1])))
                self.assertEqual(snapshot.close_time, bars[i]["close_time"])
                for field, value in expected.items():
                    self.assertLess(abs(getattr(snapshot, field) - value), 1e-9, field)

    def test_channels_exclude_current_bars_high_and_low(self):
        bars = [kline(i, 100) for i in range(245)]
        before = compute_snapshot(BTC, bars)
        bars[-1] = kline(244, 100, 10_000, 1)
        after = compute_snapshot(BTC, bars)
        self.assertEqual((after.hh42, after.ll21), (before.hh42, before.ll21))
        self.assertEqual((after.hh42, after.ll21, after.vol20d, after.trend_speed), (102, 98, 0, 0))
        self.assertGreater(after.atr20, before.atr20)

    def test_real_parquet_matches_pandas_per_bar(self):
        paths = [DATA_DIR / f"{symbol}.parquet" for symbol in (BTC, SOL)]
        if not all(path.exists() for path in paths):
            self.skipTest("设置 CRYPTO_4H_PARQUET_DIR 指向 BTCUSDT/SOLUSDT 4H parquet 所在目录")
        try:
            import pandas as pd
            import pyarrow  # noqa: F401
        except ImportError as exc:
            self.skipTest(f"parquet 对照依赖缺失：{exc}")

        snapshots, expected = {}, {}
        for path in paths:
            frame = pd.read_parquet(path).sort_index()
            c, h, l = frame["close"], frame["high"], frame["low"]
            tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
            atr_seed = tr.iloc[19:].copy()
            atr_seed.iloc[0] = tr.iloc[:20].mean()
            ma = {f"ma{w}": c.rolling(w).mean() for w in (60, 120, 240)}
            ref = pd.DataFrame(ma | {"close": c, "hh42": h.shift().rolling(42).max(),
                                    "ll21": l.shift().rolling(21).min(),
                                    "atr20": atr_seed.ewm(alpha=1/20, adjust=False).mean(),
                                    "vol20d": c.pct_change().rolling(120).std(ddof=1) * sqrt(6 * 365.25),
                                    "trend_speed": sum((c > avg).astype(int) for avg in ma.values()) / 3})
            ref["target"] = (0.15 / ref["vol20d"].clip(lower=1e-12)).clip(upper=0.25) * ref["trend_speed"]
            bars = [kline(ts.value // (BAR_MS * 10**6), close, high, low) | {"open": open_}
                    for ts, open_, high, low, close in frame[["open", "high", "low", "close"]].itertuples()]
            symbol = path.stem
            snapshots[symbol] = {}
            expected[symbol] = ref = ref.iloc[244:]
            for i, row in enumerate(ref.itertuples(), start=244):
                bar = compute_snapshot(symbol, bars[max(0, i + 1 - KLINE_FETCH_LIMIT):i + 1])
                snapshots[symbol][row.Index] = bar
                for field in (*ma, "hh42", "ll21", "atr20", "vol20d", "trend_speed"):
                    self.assertLess(abs(getattr(bar, field) - getattr(row, field)), 1e-9, (symbol, row.Index, field))
                self.assertLess(abs(raw_target_weight(bar) - row.target), 1e-9, (symbol, row.Index, "target"))
            self.assertEqual(compute_snapshot(symbol, pd.DataFrame(bars)).open_time, bars[-1]["open_time"])

        equity, minimum, step = D("100000"), D("5"), D("0.000001")
        filters = dict.fromkeys((BTC, SOL), {"min_notional": minimum, "step_size": step})
        rows = {sym: {row.Index: row for row in ref.itertuples()} for sym, ref in expected.items()}
        prior, seen = {}, Counter()
        for ts in sorted(rows[BTC].keys() & rows[SOL].keys()):
            marks = {sym: rows[sym][ts] for sym in (BTC, SOL)}
            bars = {sym: snapshots[sym][ts] for sym in marks}
            bull = marks[BTC].close > marks[BTC].ma240
            self.assertEqual(btc_regime_open(bars), bull, ts)
            seen["bull" if bull else "bear"] += 1
            _, entries, _ = evaluate_signals(bars, {}, filters, {}, equity)
            expected_entries = {sym: float(equity) * row.target for sym, row in marks.items()
                                if row.close > max(row.ma120, row.hh42) and row.trend_speed > 0
                                and (sym == BTC or bull)}
            self.assertEqual([(buy.symbol, buy.reason) for buy in entries], [(sym, ENTRY) for sym in expected_entries], ts)
            for buy in entries:
                self.assertAlmostEqual(float(buy.desired_usd), expected_entries[buy.symbol], delta=1e-7)
                seen[f"entry_{buy.symbol}"] += 1

            peaks = {sym: max(prior.get(sym, row.close), row.close) for sym, row in marks.items()}
            for weight in (D("0.045"), None, D("0.36")):
                expected_sells, expected_buys, holdings = [], {}, {}
                for sym, row in marks.items():
                    close, target = D(str(row.close)), D(str(row.target))
                    cur = weight if weight is not None else max(D("0.01"), target)
                    qty = cur * equity / close
                    holdings[sym.removesuffix("USDT")] = {"total": qty, "free": qty}
                    hard = ("DONCHIAN_21_LOW" if row.close < row.ll21 else
                            "ATR_TRAILING_STOP" if row.close < peaks[sym] - 3.5 * row.atr20 else
                            "TREND_SPEED_ZERO" if row.trend_speed == 0 else None)
                    if hard:
                        expected_sells.append(Sell(sym, qty // step * step, hard))
                        seen[hard] += 1
                    elif cur - target >= D("0.05"):
                        trim = qty if target * equity < minimum else (cur - target) * equity / close
                        expected_sells.append(Sell(sym, trim // step * step, "REBALANCE_TRIM"))
                        seen["REBALANCE_TRIM"] += 1
                    elif target - cur >= D("0.05"):
                        expected_buys[sym] = (target - cur) * equity
                        seen["REBALANCE_ADD"] += 1
                    else:
                        seen["HOLD"] += 1
                sells, adds, actual_peaks = evaluate_signals(bars, holdings, filters, prior, equity)
                self.assertEqual(actual_peaks, peaks, ts)
                self.assertEqual(sells, expected_sells, (ts, weight))
                self.assertEqual([(buy.symbol, buy.reason) for buy in adds],
                                 [(sym, "REBALANCE_ADD") for sym in expected_buys], (ts, weight))
                for buy in adds:
                    self.assertAlmostEqual(buy.desired_usd, expected_buys[buy.symbol], delta=D("0.0000001"))
            prior = {sym: peak for sym, peak in peaks.items()
                     if not any(s.symbol == sym and s.reason != "REBALANCE_TRIM" for s in expected_sells)}
        for case in ("bull", "bear", f"entry_{BTC}", f"entry_{SOL}", "HOLD", "REBALANCE_TRIM", "REBALANCE_ADD",
                     "DONCHIAN_21_LOW", "ATR_TRAILING_STOP", "TREND_SPEED_ZERO"):
            self.assertGreater(seen[case], 0, case)


class EngineTests(unittest.TestCase):
    bar = BarSnapshot(BTC, 0, BAR_MS - 1, 100, 102, 98, 100, 90, 90, 90, 95, 85, 2, 0.4, 1.0)
    filters = {BTC: MARKET}

    def test_dust_is_flat_and_can_enter_even_with_stale_high_peak(self):
        for close in (100, 84, 95):
            with self.subTest(close=close):
                bar = replace(self.bar, close=close, trend_speed=1.0 if close > 90 else 0)
                sells, candidates, peaks = evaluate_signals({BTC: bar}, {"BTC": {"free": 0.04, "total": 0.049}},
                                                           self.filters, {BTC: 200}, D("400"))
                self.assertEqual(sells, [])
                self.assertEqual(candidates, [Buy(BTC, D("100"), ENTRY)] if close == 100 else [])
                self.assertEqual(peaks, {})

    def test_btc_enters_below_ma240_and_gate_only_blocks_new_alt_positions(self):
        bars = {BTC: replace(self.bar, ma240=100, trend_speed=2/3), SOL: replace(self.bar, symbol=SOL)}
        filters = dict.fromkeys(bars, MARKET)
        _, buys, _ = evaluate_signals(bars, {}, filters, {}, D("400"))
        self.assertEqual([buy.symbol for buy in buys], [BTC])
        for qty, expected in [(1, []), (0.2, [Buy(SOL, D("80"), "REBALANCE_ADD")])]:
            sells, buys, peaks = evaluate_signals(bars, {"SOL": {"free": qty, "total": qty}}, filters, {}, D("400"))
            self.assertEqual(sells, [])
            self.assertEqual(buys[1:], expected)
            self.assertEqual(peaks, {SOL: 100})

    def test_exit_conditions_are_strict_and_peak_only_ratchets_up(self):
        holdings = {"BTC": {"free": 2.149, "total": 2.25}}
        for close, prior, speed, expected in [(84, 100, 0, "DONCHIAN_21_LOW"), (85, 85, 2/3, None),
                                             (92, 100, 0, "ATR_TRAILING_STOP"), (93, 100, 2/3, None),
                                             (101, 100, 2/3, None), (99, 100, 0, "TREND_SPEED_ZERO")]:
            with self.subTest(close=close, prior=prior):
                bar = replace(self.bar, close=close, trend_speed=speed)
                sells, candidates, peaks = evaluate_signals({BTC: bar}, holdings, self.filters, {BTC: prior}, D("1300"))
                self.assertEqual(sells, [Sell(BTC, D("2.10"), expected)] if expected else [])
                self.assertEqual(candidates, [])
                self.assertEqual(peaks, {BTC: max(close, prior)})

    def test_target_caps_low_or_zero_volatility_and_scales_high_vol_by_trend(self):
        for vol, trend, target in [(0, 0, 0), (0, 1, 0.25), (0.3, 1/3, 0.25/3), (1, 2/3, 0.1), (1.5, 1, 0.1)]:
            with self.subTest(vol=vol, trend=trend):
                self.assertAlmostEqual(raw_target_weight(replace(self.bar, vol20d=vol, trend_speed=trend)), target)

    def test_rebalance_deadband_is_absolute_and_includes_boundary(self):
        for total, sell_qty, buy_usd in [(0.81, None, None), (1.19, None, None), (0.8, None, "20"),
                                          (1.2, "0.20", None), (1.44, "0.40", None), (0.2, None, "80")]:
            with self.subTest(total=total):
                holdings = {"BTC": {"free": total - 0.1, "total": total}}
                sells, buys, _ = evaluate_signals({BTC: self.bar}, holdings, self.filters, {}, D("400"))
                self.assertEqual(sells, [Sell(BTC, D(sell_qty), "REBALANCE_TRIM")] if sell_qty else [])
                self.assertEqual(buys, [Buy(BTC, D(buy_usd), "REBALANCE_ADD")] if buy_usd else [])

    def test_trim_flattens_target_dust_and_skips_subminimum_partial_order(self):
        bar = replace(self.bar, vol20d=5)
        holdings = {"BTC": {"free": 0.549, "total": 0.65}}
        sells, buys, _ = evaluate_signals({BTC: bar}, holdings, self.filters, {}, D("100"))
        self.assertEqual((sells, buys), ([Sell(BTC, D("0.50"), "REBALANCE_TRIM")], []))
        holdings["BTC"]["free"] = 0.049
        sells, buys, _ = evaluate_signals({BTC: self.bar}, holdings, self.filters, {}, D("100"))
        self.assertEqual((sells, buys), ([], []))

    def test_account_equity_includes_locked_cash_and_positions(self):
        balances = {"USDQ": {"free": 20, "locked": 7, "total": 27}, "USDT": {"total": 999},
                    "BTC": {"free": 0.1, "total": 0.25}, "ETH": {"total": 2},
                    "SOL": {"total": 3}, "BNB": {"total": 4}}
        marks = dict(zip(SYMBOLS, (400, 30, 10, 5)))
        self.assertEqual(account_equity(balances, marks, "USDQ", earn_usdt=63), D("300"))

    def test_buy_budgets_cap_per_symbol_before_proportional_scaling(self):
        demand = [Buy(BTC, D("200"), ENTRY), Buy(SOL, D("50"), "REBALANCE_ADD")]
        for cash, settings, expected in [(500, Settings(), ("150", "50")),
                                         (200, Settings(), ("149.25", "49.75")),
                                         (500, Settings(max_total_order_usd=100), ("75", "25")),
                                         (0, Settings(), ("0", "0"))]:
            with self.subTest(cash=cash, total=settings.max_total_order_usd):
                self.assertEqual(buy_budgets(demand, D(cash), settings), dict(zip((BTC, SOL), map(D, expected))))
        self.assertEqual(buy_budgets([], D("400"), Settings()), {})

    def test_profit_skim_trigger_and_hwm_does_not_fall_on_losses(self):
        settings = Settings()
        self.assertFalse(evaluate_profit_skim("519.99", {}, settings)["should_skim"])
        trigger = evaluate_profit_skim(520, {}, settings)
        self.assertTrue(trigger["should_skim"])
        self.assertEqual(trigger["recommended_skim_usd"], 60)
        self.assertIn("--mode ack-skim --amount 60.00", trigger["message"])
        state = {"skim_hwm_usd": 600}
        drawdown = evaluate_profit_skim(400, state, settings)
        self.assertFalse(drawdown["should_skim"])
        self.assertEqual(drawdown["hwm_usd"], 600)
        self.assertEqual(state, {"skim_hwm_usd": 600})

    def test_ack_skim_updates_totals_and_respects_initial_floor(self):
        state = {"skim_hwm_usd": 550, "skim_total_usd": 25, "skim_count": 1}
        for equity, hwm in [(490, 490), (350, 400)]:
            with self.subTest(equity=equity):
                self.assertEqual(apply_ack_skim(state, 60, equity, Settings()), {
                    "actual_amount_usd": 60, "current_equity_usd": equity, "previous_hwm_usd": 550,
                    "skim_hwm_usd": hwm, "skim_total_usd": 85, "skim_count": 2,
                })
