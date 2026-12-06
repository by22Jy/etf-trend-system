import importlib.util
import sys
import unittest
from dataclasses import replace
from decimal import Decimal as D
from math import fsum
from pathlib import Path
from unittest.mock import patch

from settings import ASSET_BY_SYMBOL, BAR_MS, KLINE_FETCH_LIMIT, SYMBOLS, Settings
from strategy.engine import account_equity, apply_ack_skim, buy_budgets, evaluate_profit_skim, evaluate_signals
from strategy.indicators import BarSnapshot, compute_snapshot

ARENA = Path(__file__).resolve().parents[2] / "satellite_arena"
FIELDS = {"ma120": "ma", "hh42": "hh", "ll21": "ll", "atr20": "atr"}
MARKET = {"step_size": D("0.05"), "min_notional": D("5")}


def kline(i, close, high=None, low=None):
    return {"open_time": i * BAR_MS, "close_time": (i + 1) * BAR_MS - 1,
            "open": close, "high": close + 2 if high is None else high,
            "low": close - 2 if low is None else low, "close": close}


class IndicatorTests(unittest.TestCase):
    def test_synthetic_indicators_without_pandas(self):
        bars = [kline(i, 100 + 2 * (i % 13), 127 + i % 7, 98 - i % 5) for i in range(180)]
        bars[8] = kline(8, 150, 151, 149)  # gap: TR is not just high - low
        tr = [bars[0]["high"] - bars[0]["low"]]
        for previous, current in zip(bars, bars[1:]):
            tr.append(max(current["high"], previous["close"]) - min(current["low"], previous["close"]))
        for i in (124, 149, 179):
            with self.subTest(i=i):
                # Closed-form weighted seed and subsequent true ranges, independent of the recurrence.
                atr = fsum(tr[:20]) / 20 * 0.95 ** (i - 19) + fsum(tr[j] * 0.95 ** (i - j) / 20 for j in range(20, i + 1))
                expected = {"ma120": fsum(row["close"] for row in bars[i-119:i+1]) / 120,
                            "hh42": max(row["high"] for row in bars[i-42:i]),
                            "ll21": min(row["low"] for row in bars[i-21:i]), "atr20": atr}
                snapshot = compute_snapshot("BTCUSDT", list(reversed(bars[:i+1])))
                self.assertEqual(snapshot.close_time, bars[i]["close_time"])
                for field, value in expected.items():
                    self.assertLess(abs(getattr(snapshot, field) - value), 1e-9, field)

    def test_channels_exclude_current_bars_high_and_low(self):
        bars = [kline(i, 100) for i in range(125)]
        before = compute_snapshot("BTCUSDT", bars)
        bars[-1] = kline(124, 100, 10_000, 1)
        after = compute_snapshot("BTCUSDT", bars)
        self.assertEqual((after.hh42, after.ll21), (before.hh42, before.ll21))
        self.assertEqual((after.hh42, after.ll21), (102, 98))
        self.assertGreater(after.atr20, before.atr20)

    def test_real_parquet_matches_arena_per_bar(self):
        paths = [ARENA / "data/crypto_4h" / f"{symbol}.parquet" for symbol in ("BTCUSDT", "SOLUSDT")]
        if not all(path.exists() for path in paths):
            self.skipTest("Satellite Arena BTCUSDT/SOLUSDT 4H parquet 不在本机")
        try:
            import pandas as pd
            import pyarrow  # noqa: F401
        except ImportError as exc:
            self.skipTest(f"parquet 对照依赖缺失：{exc}")

        # Load the reference in place without writing bytecode or retaining its import-path changes.
        spec = importlib.util.spec_from_file_location("experiment_tf_and_skim", ARENA / "experiment_tf_and_skim.py")
        reference = importlib.util.module_from_spec(spec)
        with (patch.object(sys, "path", sys.path.copy()), patch.object(sys, "dont_write_bytecode", True),
              patch.dict(sys.modules, {spec.name: reference})):
            spec.loader.exec_module(reference)
        tf = next(spec for spec in reference.SPECS if spec.key == "tf_4h_base")
        for path in paths:
            with self.subTest(symbol=path.stem):
                frame = pd.read_parquet(path).sort_index()
                expected = reference.compute_tf_indicators(frame, tf)
                bars = [kline(ts.value // (BAR_MS * 10**6), close, high, low) | {"open": open_}
                        for ts, open_, high, low, close in frame[["open", "high", "low", "close"]].itertuples()]
                symbol = path.stem
                filters = {symbol: MARKET}
                holdings = {ASSET_BY_SYMBOL[symbol]: {"free": 100, "total": 100}}
                peak = None
                entry_count = exit_count = 0
                for i, row in enumerate(expected.itertuples(index=False)):
                    if i < 124:
                        continue
                    bar = compute_snapshot(symbol, bars[max(0, i + 1 - KLINE_FETCH_LIMIT):i + 1])
                    for field, ref_field in FIELDS.items():
                        self.assertLess(abs(getattr(bar, field) - getattr(row, ref_field)), 1e-9, (symbol, i, field))
                    _, candidates, _ = evaluate_signals({symbol: bar}, {}, filters, {})
                    entry = row.close > row.hh and row.close > row.ma
                    self.assertEqual(candidates, [symbol] if entry else [], (symbol, i, "entry"))
                    prior = peak or row.close
                    peak = max(prior, row.close)
                    sells, _, peaks = evaluate_signals({symbol: bar}, holdings, filters, {symbol: prior})
                    self.assertEqual(peaks, {symbol: peak})
                    exit_reason = ("DONCHIAN_21_LOW" if row.close < row.ll else
                                   "ATR_TRAILING_STOP" if row.close < peak - tf.atr_mult * row.atr else None)
                    self.assertEqual([sell.reason for sell in sells], [exit_reason] if exit_reason else [],
                                     (symbol, i, "exit"))
                    entry_count += entry
                    exit_count += bool(exit_reason)
                    if exit_reason:
                        peak = None
                self.assertGreater(entry_count, 0)
                self.assertGreater(exit_count, 0)
                full = compute_snapshot(symbol, pd.DataFrame(bars))
                for field, ref_field in FIELDS.items():
                    self.assertLess(abs(getattr(full, field) - expected[ref_field].iat[-1]), 1e-9, field)


class EngineTests(unittest.TestCase):
    symbol = "BTCUSDT"
    bar = BarSnapshot(symbol, 0, BAR_MS - 1, 100, 102, 98, 100, 90, 95, 85, 2)
    filters = {symbol: MARKET}

    def test_dust_is_flat_and_can_enter_even_with_stale_high_peak(self):
        bars = {self.symbol: self.bar}
        for close in (100, 84):
            with self.subTest(close=close):
                bars[self.symbol] = replace(self.bar, close=close)
                sells, candidates, peaks = evaluate_signals(bars, {"BTC": {"free": 0.04, "total": 0.049}},
                                                           self.filters, {self.symbol: 200})
                self.assertEqual(sells, [])
                self.assertEqual(candidates, [self.symbol] if close == 100 else [])
                self.assertEqual(peaks, {})

    def test_exit_conditions_are_strict_and_peak_only_ratchets_up(self):
        holdings = {"BTC": {"free": 2.149, "total": 2.25}}
        for close, prior, ll, expected in [(84, 84, 85, "DONCHIAN_21_LOW"), (85, 85, 85, None),
                                           (92, 100, 85, "ATR_TRAILING_STOP"), (93, 100, 85, None),
                                           (101, 100, 85, None)]:
            with self.subTest(close=close, prior=prior):
                bars = {self.symbol: replace(self.bar, close=close, ll21=ll)}
                sells, candidates, peaks = evaluate_signals(bars, holdings, self.filters, {self.symbol: prior})
                self.assertEqual([(sell.quantity, sell.reason) for sell in sells],
                                 [(D("2.10"), expected)] if expected else [])
                self.assertEqual(candidates, [])
                self.assertEqual(peaks, {self.symbol: max(close, prior)})

    def test_account_equity_includes_locked_cash_and_positions(self):
        balances = {"USDQ": {"free": 20, "locked": 7, "total": 27}, "USDT": {"total": 999},
                    "BTC": {"free": 0.1, "total": 0.25}, "ETH": {"total": 2},
                    "SOL": {"total": 3}, "BNB": {"total": 4}}
        marks = dict(zip(SYMBOLS, (400, 30, 10, 5)))
        self.assertEqual(account_equity(balances, marks, "USDQ", earn_usdt=63), D("300"))

    def test_buy_budget_uses_quarter_equity_and_single_order_cap(self):
        demand = [self.symbol]
        for equity, settings, expected in [("400", Settings(), "100"),
                                           ("400", Settings(max_order_usd=85), "85"),
                                           ("800", Settings(), "150")]:
            with self.subTest(equity=equity, cap=settings.max_order_usd):
                self.assertEqual(buy_budgets(demand, D(equity), D("500"), settings), {self.symbol: D(expected)})

    def test_buy_budgets_reserve_cash_scale_equally_and_honor_total_cap(self):
        demand = list(SYMBOLS)
        budgets = buy_budgets(demand, D("400"), D("400"), Settings())
        self.assertEqual(budgets, dict.fromkeys(demand, D("99.50")))
        budgets = buy_budgets(demand, D("400"), D("200"), Settings())
        self.assertEqual(budgets, dict.fromkeys(demand, D("49.75")))
        budgets = buy_budgets(demand, D("1000"), D("1000"), Settings())
        self.assertEqual(budgets, dict.fromkeys(demand, D("125")))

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
