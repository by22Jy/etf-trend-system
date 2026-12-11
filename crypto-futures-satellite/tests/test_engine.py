import unittest
from dataclasses import replace

from exchange.binance_futures import market_quantity, stop_trigger
from settings import Settings
from strategy import engine as e

B = e.BAR_MS
META = {"symbol": "XUSDT", "quoteAsset": "USDT", "contractType": "PERPETUAL", "status": "TRADING", "filters": [
    {"filterType": "MARKET_LOT_SIZE", "minQty": "0.001", "maxQty": "100", "stepSize": "0.001"},
    {"filterType": "MIN_NOTIONAL", "notional": "5"},
    {"filterType": "PRICE_FILTER", "tickSize": "0.01", "minPrice": "0.01", "maxPrice": "1000000"},
]}


def bars(bar, *, close=105, old_high=101, old_low=99):
    rows = [[bar - (60 - i) * B, "100", str(old_high), str(old_low), "100", "10",
             bar - (59 - i) * B - 1] for i in range(60)]
    rows.append([bar, "100", str(max(old_high, close)), str(min(old_low, close)), str(close), "30", bar + B - 1])
    rows.append([bar + B, "100", "9999", "1", "8000", "10000", bar + 2 * B - 1])
    return rows


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.cfg = Settings()
        self.ind = e.indicators(bars(60 * B), 61 * B, 60 * B)

    def test_latest_utc_boundary_and_strict_close(self):
        self.assertEqual(e.latest_closed_open(61 * B), 60 * B)
        self.assertEqual(e.latest_closed_open(61 * B - 1), 59 * B)
        self.assertIsNone(e.indicators(bars(60 * B), 61 * B - 1, 60 * B))
        self.assertEqual(self.ind.close, 105)
        self.assertEqual(self.ind.prior_high_60, 101)

    def test_different_windows_ema_wilder_and_previous_volume(self):
        rows = bars(60 * B)
        rows[0][2], rows[0][3] = "111", "89"
        ind = e.indicators(rows, 61 * B, 60 * B)
        self.assertEqual((ind.prior_high_60, ind.prior_low_60, ind.exit_high_30, ind.exit_low_30), (111, 89, 101, 99))
        self.assertAlmostEqual(self.ind.ema20_4h, 100 + 5 * 2 / 21)
        self.assertAlmostEqual(self.ind.atr14_4h, 2 + 4 / 14)
        self.assertEqual(self.ind.vol_ratio_4h, 3)

    def test_missing_bar(self):
        rows = bars(60 * B)
        self.assertIsNone(e.indicators(rows[:15] + rows[16:], 61 * B, 60 * B))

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
        self.assertIsNone(e.entry_signal(self.ind, 105, 105.1, 0.00050001))
        self.assertIsNone(e.entry_signal(self.ind, 100.4, 100.5, 0))
        self.assertIsNone(e.entry_signal(self.ind, 105, 105.3, 0))
        self.assertIsNone(e.entry_signal(self.ind, 105.1, 105, 0))
        self.assertIsNone(e.entry_signal(replace(self.ind, close=101), 105, 105, 0))

    def test_short_entry_and_reverse_channels(self):
        ind = e.indicators(bars(60 * B, close=95), 61 * B, 60 * B)
        self.assertEqual(e.entry_signal(ind, 95, 95.1, -0.0005), (-1, -2.0))
        self.assertIsNone(e.entry_signal(ind, 95, 95.1, -0.0006))
        self.assertIsNone(e.entry_signal(ind, 99.5, 99.6, 0))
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
