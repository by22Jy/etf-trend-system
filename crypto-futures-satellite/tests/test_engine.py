import unittest
from dataclasses import replace

from exchange.binance_futures import market_quantity, stop_trigger
from settings import Settings
from strategy import engine as e

B = e.BAR_MS
B4 = e.FOUR_HOUR_MS
BD = e.DAY_MS
META = {"symbol": "XUSDT", "quoteAsset": "USDT", "contractType": "PERPETUAL", "status": "TRADING", "filters": [
    {"filterType": "MARKET_LOT_SIZE", "minQty": "0.001", "maxQty": "100", "stepSize": "0.001"},
    {"filterType": "MIN_NOTIONAL", "notional": "5"},
    {"filterType": "PRICE_FILTER", "tickSize": "0.01", "minPrice": "0.01", "maxPrice": "1000000"},
]}


def bars_1h(bar, *, close=105, old_high=101, old_low=99):
    rows = [[bar - (240 - i) * B, "100", str(old_high), str(old_low), "100", "10",
             bar - (239 - i) * B - 1] for i in range(240)]
    rows.append([bar, "100", str(max(old_high, close)), str(min(old_low, close)), str(close), "30", bar + B - 1])
    rows.append([bar + B, "100", "9999", "1", "8000", "10000", bar + 2 * B - 1])
    return rows


def bars_4h(now_ms, *, close=100, high=101, low=99, count=25, last_close=None):
    last_open = (now_ms // B4 - 1) * B4
    rows = [[last_open - (count - 1 - i) * B4, "100", str(high), str(low), str(close), "100",
             last_open - (count - 2 - i) * B4 - 1] for i in range(count)]
    if last_close is not None:
        rows[-1][2] = str(max(high, last_close))
        rows[-1][3] = str(min(low, last_close))
        rows[-1][4] = str(last_close)
    rows.append([last_open + B4, "100", "9999", "1", "8000", "10000", last_open + 2 * B4 - 1])
    return rows


def bars_1d(now_ms, *, close=100, high=101, low=99, count=55, last_close=None):
    last_open = (now_ms // BD - 1) * BD
    rows = [[last_open - (count - 1 - i) * BD, "100", str(high), str(low), str(close), "1000",
             last_open - (count - 2 - i) * BD - 1] for i in range(count)]
    if last_close is not None:
        rows[-1][2] = str(max(high, last_close))
        rows[-1][3] = str(min(low, last_close))
        rows[-1][4] = str(last_close)
    rows.append([last_open + BD, "100", "9999", "1", "8000", "10000", last_open + 2 * BD - 1])
    return rows


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.cfg = Settings()
        self.now = 60 * BD + B
        self.bar = e.latest_closed_open(self.now)
        self.ind = e.indicators(bars_1h(self.bar), bars_4h(self.now), bars_1d(self.now), self.now, self.bar)

    def test_latest_utc_boundary_and_strict_close(self):
        self.assertEqual(e.latest_closed_open(241 * B), 240 * B)
        self.assertEqual(e.latest_closed_open(241 * B - 1), 239 * B)
        self.assertIsNone(e.indicators(bars_1h(self.bar), bars_4h(self.now), bars_1d(self.now), self.now - 1, self.bar))
        self.assertEqual(self.ind.close, 105)
        self.assertEqual(self.ind.prior_high_240, 101)

    def test_different_windows_ema_wilder_and_previous_volume(self):
        rows1h = bars_1h(self.bar)
        rows1h[0][2], rows1h[0][3] = "111", "89"
        rows4h = bars_4h(self.now, count=21, last_close=105)
        rows1d = bars_1d(self.now, count=51, last_close=105)
        ind = e.indicators(rows1h, rows4h, rows1d, self.now, self.bar)
        self.assertEqual((ind.prior_high_240, ind.prior_low_240, ind.exit_high_120, ind.exit_low_120),
                         (111, 89, 101, 99))
        self.assertAlmostEqual(ind.ema20_4h, 100 + 5 * 2 / 21)
        self.assertAlmostEqual(ind.atr14_4h, 2 + 4 / 14)
        self.assertAlmostEqual(ind.ema50_1d, 100 + 5 * 2 / 51)
        self.assertEqual(ind.vol_ratio_1h, 3)

    def test_missing_bar_or_insufficient_history(self):
        rows1h = bars_1h(self.bar)
        self.assertIsNone(e.indicators(rows1h[:15] + rows1h[16:], bars_4h(self.now), bars_1d(self.now), self.now, self.bar))
        self.assertIsNone(e.indicators(rows1h, bars_4h(self.now, count=19), bars_1d(self.now), self.now, self.bar))
        self.assertIsNone(e.indicators(rows1h, bars_4h(self.now), bars_1d(self.now, count=49), self.now, self.bar))

    def test_universe_three_board_union_gainers_losers_volume_plus_held(self):
        names = [
            META,
            dict(META, symbol="GOLDUSDT"),
            dict(META, symbol="PUMPUSDT"),
            dict(META, symbol="DUMPUSDT"),
            dict(META, symbol="MIDUSDT"),
            dict(META, symbol="STALEUSDT"),
            dict(META, symbol="DEADUSDT", status="BREAK"),
            dict(META, symbol="USDC", quoteAsset="USDC"),
            dict(META, symbol="DELIVERY", contractType="CURRENT_QUARTER"),
        ]
        now_ms = 1_700_000_000_000
        tickers = [
            {"symbol": "XUSDT", "quoteVolume": "100000000", "priceChangePercent": "0.5", "lastPrice": "10", "closeTime": now_ms},
            {"symbol": "GOLDUSDT", "quoteVolume": "80000000", "priceChangePercent": "0.1", "lastPrice": "2500", "closeTime": now_ms},
            {"symbol": "PUMPUSDT", "quoteVolume": "6000000", "priceChangePercent": "25.0", "lastPrice": "1.2", "closeTime": now_ms},
            {"symbol": "DUMPUSDT", "quoteVolume": "6000000", "priceChangePercent": "-18.0", "lastPrice": "0.8", "closeTime": now_ms},
            {"symbol": "MIDUSDT", "quoteVolume": "4999999", "priceChangePercent": "40.0", "lastPrice": "2.0", "closeTime": now_ms},
            {"symbol": "STALEUSDT", "quoteVolume": "99000000", "priceChangePercent": "30.0", "lastPrice": "5.0", "closeTime": now_ms - 180_000},
            {"symbol": "DEADUSDT", "quoteVolume": "99000000", "priceChangePercent": "30.0", "lastPrice": "5.0", "closeTime": now_ms},
            {"symbol": "USDC", "quoteVolume": "99000000", "priceChangePercent": "30.0", "lastPrice": "5.0", "closeTime": now_ms},
            {"symbol": "DELIVERY", "quoteVolume": "99000000", "priceChangePercent": "30.0", "lastPrice": "5.0", "closeTime": now_ms},
        ]
        # 涨幅 Top1 (PUMPUSDT) + 跌幅 Top1 (DUMPUSDT) + 成交额补齐 Top1 (XUSDT) + 已持仓 (OLD)
        narrow = replace(self.cfg, rank_change_size=1, rank_volume_size=1)
        self.assertEqual(e.universe(names, tickers, ["OLD"], narrow, now_ms=now_ms),
                         {"PUMPUSDT", "DUMPUSDT", "XUSDT", "OLD"})
        # 默认 $5M 门槛下：剔除 MIDUSDT (<$5M) 与 STALEUSDT (超时)，保留其余 4 个（含非 Crypto 的 GOLDUSDT）
        self.assertEqual(e.universe(names, tickers, [], self.cfg, now_ms=now_ms),
                         {"PUMPUSDT", "DUMPUSDT", "XUSDT", "GOLDUSDT"})

    def test_long_entry_guards_and_score(self):
        self.assertEqual(e.entry_signal(self.ind, 105, 105.1, 0.0005), (1, -2.0))
        self.assertEqual(e.entry_signal(self.ind, 105, 105.1, -0.001), (1, 13.0))
        # High positive funding is NOT hard-blocked, only reduces score.
        self.assertEqual(e.entry_signal(self.ind, 105, 105.1, 0.005), (1, -47.0))
        # Dual EMA & breakout confirmation on bid/close
        self.assertIsNone(e.entry_signal(self.ind, 101.0, 101.1, 0))
        self.assertIsNone(e.entry_signal(replace(self.ind, ema20_4h=105.0), 105, 105.1, 0))
        self.assertIsNone(e.entry_signal(replace(self.ind, ema50_1d=105.0), 105, 105.1, 0))
        # Spread > 0.25% and crossed book
        self.assertIsNone(e.entry_signal(self.ind, 105, 105.3, 0))
        self.assertIsNone(e.entry_signal(self.ind, 105.1, 105, 0))
        self.assertIsNone(e.entry_signal(replace(self.ind, close=101), 105, 105, 0))
        # Chase guard: atr14_4h == 2.0 => 0.75 * atr == 1.5; fill at ask=106.5 exceeds 105 + 1.5
        self.assertIsNone(e.entry_signal(self.ind, 106.4, 106.5, 0))
        self.assertIsNotNone(e.entry_signal(self.ind, 106.2, 106.3, 0))

    def test_short_entry_and_reverse_channels(self):
        ind = e.indicators(bars_1h(self.bar, close=95), bars_4h(self.now), bars_1d(self.now), self.now, self.bar)
        self.assertEqual(e.entry_signal(ind, 95, 95.1, -0.0005), (-1, -2.0))
        # Extreme negative funding is NOT hard-blocked for shorts either.
        self.assertEqual(e.entry_signal(ind, 95, 95.1, -0.005), (-1, -47.0))
        self.assertIsNone(e.entry_signal(ind, 98.9, 99.0, 0))
        self.assertIsNone(e.entry_signal(replace(ind, ema20_4h=95.0), 95, 95.1, 0))
        self.assertIsNone(e.entry_signal(replace(ind, ema50_1d=95.0), 95, 95.1, 0))
        # Chase guard for short: fill at bid=93.4 => abs(93.3533 - 95) > 1.5
        self.assertIsNone(e.entry_signal(ind, 93.4, 93.5, 0))
        self.assertTrue(e.donchian_exit(ind, 1))
        self.assertTrue(e.donchian_exit(self.ind, -1))
        self.assertFalse(e.donchian_exit(replace(ind, close=99), 1))

    def test_stop_distance_risk_base_and_dynamic_leverage(self):
        self.assertEqual(e.stop_distance(100, 1), 4)
        self.assertEqual(e.stop_distance(100, 4), 10)
        self.assertEqual(e.size(100, 4, 1, 950, 2000, [], self.cfg), (1.875, 8))
        self.assertEqual(e.size(100, 10, 1, 100, 200, [], self.cfg), (.15, 4))
        self.assertEqual(e.size(100, 10, 1, 200, 100, [], self.cfg), (.15, 4))
        self.assertEqual(e.size(100, 15.01, 1, 500, 500, [], self.cfg)[0], 0)
        self.assertGreater(e.size(100, 15, 1, 500, 500, [], self.cfg)[0], 0)
        self.assertEqual(e.size(100, 4, 1, 500, -1, [], self.cfg)[0], 0)

    def test_combined_risk_and_margin_limits_do_not_net(self):
        long = dict(qty=2.0, entry=100, stop=90, direction=1, leverage=8)
        short = dict(long, qty=0.9, stop=110, direction=-1)
        self.assertEqual(e.size(100, 4, 1, 500, 500, [long], self.cfg)[0], .625)
        self.assertEqual(e.size(100, 4, -1, 500, 500, [long, short], self.cfg)[0], .25)
        low_lev = replace(self.cfg, max_leverage=1)
        self.assertEqual(e.size(100, 4, 1, 500, 500, [], low_lev)[0], .75)
        safe = dict(long, qty=1.9, leverage=1, stop=105)
        self.assertEqual(e.size(100, 4, -1, 500, 500, [safe], low_lev)[0], .1)

    def test_trailing_activation_cost_guard_and_monotonicity(self):
        for d in (1, -1):
            pos = dict(direction=d, entry=100, peak=100, stop=100 - d * 5, initial_distance=5, atr=2)
            self.assertEqual(e.trailing_stop(pos, 100 + d * 7.4, self.cfg)[1], pos["stop"])
            self.assertEqual(e.trailing_stop(pos, 100 + d * 8.175, self.cfg)[1], pos["stop"])
            mark, stop = e.trailing_stop(pos, 100 + d * 10, self.cfg)
            self.assertEqual(stop, 100 + d * 2)
            pos.update(peak=mark, stop=stop, atr=3)
            self.assertEqual(e.trailing_stop(pos, 100 + d * 9, self.cfg), (mark, stop))

    def test_order_filters_round_in_safe_direction(self):
        self.assertEqual(market_quantity(META, 0.12398, 100), "0.123")
        self.assertEqual(market_quantity(META, 0.0499, 100), "0")
        self.assertEqual(stop_trigger(META, 95.111, 1), "95.12")
        self.assertEqual(stop_trigger(META, 104.999, -1), "104.99")
        self.assertAlmostEqual(e.market_fill(99, 100, 1, .0005), 100.05)
        self.assertAlmostEqual(e.market_fill(99, 100, -1, .0005), 98.9505)

    def test_direction_mode_and_adverse_funding_guard(self):
        short_ind = e.indicators(bars_1h(self.bar, close=95), bars_4h(self.now), bars_1d(self.now), self.now, self.bar)
        # short_only blocks long signals and allows short signals
        self.assertIsNone(e.entry_signal(self.ind, 105, 105.1, 0.0, direction_mode="short_only"))
        self.assertIsNotNone(e.entry_signal(short_ind, 95, 95.1, 0.0, direction_mode="short_only"))
        # long_only blocks short signals and allows long signals
        self.assertIsNone(e.entry_signal(short_ind, 95, 95.1, 0.0, direction_mode="long_only"))
        self.assertIsNotNone(e.entry_signal(self.ind, 105, 105.1, 0.0, direction_mode="long_only"))
        # Adverse funding hard-block: long paying > 0.0005 blocked, long receiving (-0.001) allowed
        self.assertIsNone(e.entry_signal(self.ind, 105, 105.1, 0.0006, max_adverse_funding=0.0005))
        self.assertIsNotNone(e.entry_signal(self.ind, 105, 105.1, -0.001, max_adverse_funding=0.0005))
        # Short paying (negative funding < -0.0005) blocked, short receiving (+0.001) allowed
        self.assertIsNone(e.entry_signal(short_ind, 95, 95.1, -0.0006, max_adverse_funding=0.0005))
        self.assertIsNotNone(e.entry_signal(short_ind, 95, 95.1, 0.001, max_adverse_funding=0.0005))
        # Invalid direction_mode raises; negative max_adverse_funding rejected
        with self.assertRaises(ValueError):
            e.entry_signal(self.ind, 105, 105.1, 0.0, direction_mode="short")
        self.assertIsNone(e.entry_signal(self.ind, 105, 105.1, 0.0, max_adverse_funding=-0.001))
        # Settings validation
        with self.assertRaises(ValueError):
            Settings(direction_mode="short")
        with self.assertRaises(ValueError):
            Settings(max_adverse_funding_rate=-0.01)
        with self.assertRaises(ValueError):
            Settings(dynamic_atr_trailing="false")  # type: ignore[arg-type]
