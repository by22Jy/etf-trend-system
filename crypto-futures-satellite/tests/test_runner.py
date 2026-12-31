import contextlib
import csv
from dataclasses import replace
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock, patch

from exchange.binance_futures import BinanceError, BinanceFutures
from live_bot import _run_loop, main
from notifier import HOSTS, send_card
from settings import LIVE, PAPER, Settings
from strategy import engine
from strategy.runner import Runner, SCHEMA, Store, ack_skim
from tests.test_engine import B, BD, META, bars_1d, bars_1h, bars_4h

S = META["symbol"]


class FakeAPI:
    def __init__(self):
        self.now = 60 * BD + B
        self.calls = []
        self.mark = 105
        self.bid, self.ask = 105, 105.1
        self.close = 105
        self.funding_rate = 0
        self.funding_rows = []
        self.held, self.stops, self.orders = {}, {}, {}
        self.stop_fail = self.funding_fail = self.open_timeout = self.close_timeout = False
        self.stop_timeout = self.partial_close = False
        self.wallet = (500, 500, 500)
        self.other = {}
        self.regular_orders = {}
        self.closed_algo = {}
        self.fail_bars = set()

    def server_time(self):
        return self.now

    def premiums(self):
        return [dict(symbol=S, markPrice=self.mark, lastFundingRate=self.funding_rate)] + [m[1] for m in self.other.values()]

    def books(self):
        return [dict(symbol=S, bidPrice=self.bid, askPrice=self.ask)] + [m[2] for m in self.other.values()]

    def symbols(self):
        return [META] + [m[0] for m in self.other.values()]

    def tickers(self):
        return [dict(symbol=m["symbol"], quoteVolume="70000000") for m in self.symbols()]

    def bars(self, symbol, now, interval="1h", limit=260):
        self.calls.append(("bars", symbol, now, interval, limit))
        if symbol in self.fail_bars:
            raise BinanceError("GET", "/fapi/v1/klines", -1001, uncertain=True)
        if interval == "1h":
            return bars_1h(engine.latest_closed_open(now), close=self.close)
        if interval == "4h":
            return bars_4h(now)
        if interval == "1d":
            return bars_1d(now)
        raise ValueError(f"unexpected interval: {interval}")

    def funding(self, symbol, start, end):
        if self.funding_fail:
            raise BinanceError("GET", "funding")
        return (r for r in self.funding_rows if start <= r["fundingTime"] <= end)

    def require_account_mode(self):
        self.calls.append(("account_mode",))

    def balances(self):
        return self.wallet

    @staticmethod
    def remote(qty, price):
        return dict(positionAmt=str(qty), entryPrice=str(price), positionSide="BOTH", marginType="isolated", markPrice="105")

    def positions(self):
        return self.held.copy()

    def open_orders(self, symbol):
        return self.regular_orders.get(symbol, [])

    def ensure_isolated_and_leverage(self, symbol, leverage):
        self.calls.append(("isolate", symbol, leverage))

    def market(self, symbol, direction, quantity, client_id, *, reduce_only=False):
        self.calls.append(("market", symbol, direction, reduce_only, float(quantity)))
        qty = float(quantity)
        status = "FILLED"
        if reduce_only:
            if self.partial_close:
                qty /= 2
                self.held[symbol] = self.remote(-direction * qty, self.held[symbol]["entryPrice"])
                status = "EXPIRED"
            else:
                self.held.pop(symbol)
            price = self.mark
        else:
            price = engine.market_fill(self.bid, self.ask, direction, .0005)
            self.held[symbol] = self.remote(direction * qty, price)
        result = {"status": status, "avgPrice": str(price), "executedQty": str(qty)}
        self.orders[client_id] = result
        if (reduce_only and self.close_timeout) or (not reduce_only and self.open_timeout):
            raise BinanceError("POST", "market", uncertain=True)
        return result

    def order(self, symbol, *, client_id=None, order_id=None):
        return self.orders.get(client_id or order_id)

    def open_stops(self, symbol):
        return [row for row in self.stops.values() if row["symbol"] == symbol]

    def place_stop(self, symbol, direction, trigger, client_id):
        self.calls.append(("stop", symbol, direction, trigger, client_id))
        if self.stop_fail:
            raise BinanceError("POST", "stop", -1013)
        if len(client_id) > 36:
            raise AssertionError("Binance clientAlgoId max length is 36")
        row = dict(symbol=symbol, clientAlgoId=client_id, workingType="MARK_PRICE", algoStatus="NEW",
                   orderType="STOP_MARKET", side="SELL" if direction == 1 else "BUY", positionSide="BOTH",
                   closePosition=True, triggerPrice=trigger)
        self.stops[client_id] = row
        if self.stop_timeout:
            raise BinanceError("POST", "stop", uncertain=True)
        return row

    def stop_order(self, client_id):
        return self.closed_algo.get(client_id)

    def cancel_stop(self, client_id):
        self.calls.append(("cancel", client_id))
        del self.stops[client_id]


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.cfg = Settings(data_dir=root / "data", log_dir=root / "logs", api_key="fake", api_secret="test")
        self.api = FakeAPI()
        self.notify = Mock(return_value=True)
        self.offline = patch("requests.sessions.Session.request", side_effect=AssertionError("network access"))
        self.offline.start()
        self.addCleanup(self.offline.stop)

    def run_cycle(self, mode=PAPER, force=False):
        store = Store(self.cfg, mode)
        with store.lock():
            runner = Runner(self.cfg, store, self.api, self.notify)
            runner.run(force)
            return runner.state

    def rows(self, label):
        with (self.cfg.log_dir / f"{label}.csv").open(newline="") as stream:
            return list(csv.DictReader(stream))

    def test_paper_scan_once_but_stop_and_funding_every_cycle(self):
        state = self.run_cycle()
        pos = state["positions"][S]
        start = self.api.now
        self.api.now += 300_000
        self.api.funding_rows = [dict(fundingTime=start + 1, markPrice=106, fundingRate=.0001)]
        state = self.run_cycle()
        self.assertEqual(state["positions"][S]["funding_ms"], start + 1)
        balance = state["balance"]
        self.assertAlmostEqual(balance, 500 - pos["qty"] * (pos["entry"] * self.cfg.fee + 106 * .0001))
        self.assertEqual(self.run_cycle()["balance"], balance)
        self.api.mark = pos["stop"]
        state = self.run_cycle()
        self.assertFalse(state["positions"])
        self.assertEqual([r["reason"] for r in self.rows("paper_trades")],
                         ["DONCHIAN_10D_BREAKOUT", "HISTORIC_FUNDING_RATE", "STOP_LOSS"])
        bar_calls = [call for call in self.api.calls if call[0] == "bars"]
        self.assertEqual([(c[3], c[4]) for c in bar_calls], [("1h", 260), ("4h", 100), ("1d", 99)])
        self.assertFalse(any(c[0] in ("market", "isolate", "account_mode") for c in self.api.calls))

    def test_funding_outage_does_not_block_stop_and_is_replayed(self):
        pos = self.run_cycle()["positions"][S]
        self.api.now += 300_000
        self.api.mark = pos["stop"]
        self.api.funding_fail = True
        with self.assertRaisesRegex(RuntimeError, "funding"):
            self.run_cycle()
        state = Store(self.cfg, PAPER).load()
        self.assertFalse(state["positions"])
        self.assertEqual(len(state["pending_funding"]), 1)
        self.api.funding_fail = False
        self.api.funding_rows = [dict(fundingTime=self.api.now, markPrice=100, fundingRate=-.001),
                                 dict(fundingTime=self.api.now + 1, markPrice=100, fundingRate=.7)]
        self.api.now += 300_000
        self.assertFalse(self.run_cycle()["pending_funding"])
        self.assertEqual(self.rows("paper_trades")[-1]["event"], "FUNDING")
        self.assertAlmostEqual(float(self.rows("paper_trades")[-1]["cash_delta"]), pos["qty"] * .1)

    def test_paper_trailing_and_donchian_exit(self):
        pos = self.run_cycle()["positions"][S]
        self.api.now += 300_000
        self.api.mark = pos["entry"] + 16
        pos = self.run_cycle()["positions"][S]
        self.assertTrue(pos["trailing"])
        self.api.mark = pos["stop"]
        self.assertFalse(self.run_cycle()["positions"])
        self.assertEqual(self.rows("paper_trades")[-1]["reason"], "TRAILING_STOP")
        self.api.mark = 105
        self.api.now += B
        self.assertIn(S, self.run_cycle()["positions"])
        self.api.now += B
        self.api.close = 98
        self.assertFalse(self.run_cycle()["positions"])
        self.assertEqual(self.rows("paper_trades")[-1]["reason"], "DONCHIAN_5D_EXIT")

    def test_paper_candidates_sorted_by_funding_and_volume_score(self):
        other = "GOLDUSDT"
        self.api.other[other] = (dict(META, symbol=other), dict(symbol=other, markPrice=105, lastFundingRate=-.001),
                                 dict(symbol=other, bidPrice=105, askPrice=105.1))
        self.run_cycle()
        self.assertEqual([r["symbol"] for r in self.rows("paper_trades")], [other, S])

    def test_scan_single_symbol_failure_does_not_abort_other_candidates(self):
        bad = "BADUSDT"
        self.api.other[bad] = (dict(META, symbol=bad), dict(symbol=bad, markPrice=105, lastFundingRate=0),
                               dict(symbol=bad, bidPrice=105, askPrice=105.1))
        self.api.fail_bars.add(bad)
        state = self.run_cycle()
        self.assertEqual(set(state["positions"]), {S})

    def test_daily_breaker_flattens_and_stays_latched_until_utc_rollover(self):
        self.run_cycle()
        store = Store(self.cfg, PAPER)
        state = store.load()
        state["balance"] = 449
        store.save(state)
        self.api.now += 300_000
        state = self.run_cycle()
        self.assertTrue(state["breaker"])
        self.assertFalse(state["positions"])
        self.assertEqual(self.rows("paper_trades")[-1]["reason"], "DAILY_LOSS_LIMIT")
        state["balance"] = 520
        store.save(state)
        self.api.now += B
        self.assertTrue(self.run_cycle()["breaker"])
        self.api.now = (self.api.now // BD + 1) * BD
        state = self.run_cycle()
        self.assertFalse(state["breaker"])
        self.assertEqual(state["day_start_equity"], 520)
        self.assertIn(S, state["positions"])

    def test_skim_reminder_retry_ack_and_audit(self):
        self.api.close = 100
        self.run_cycle()
        store = Store(self.cfg, PAPER)
        state = store.load()
        state["balance"] = 650
        store.save(state)
        self.notify.return_value = False
        self.assertFalse(self.run_cycle()["skim"]["notified"])
        self.notify.return_value = True
        self.assertTrue(self.run_cycle()["skim"]["notified"])
        self.assertEqual(self.notify.call_count, 2)
        self.assertIn("75.00", self.notify.call_args.args[1])
        self.run_cycle()
        self.assertEqual(self.notify.call_count, 2)
        with store.lock():
            with self.assertRaises(ValueError):
                ack_skim(store, float("nan"), self.api.now)
            self.assertEqual(ack_skim(store, 75, self.api.now), 575)
        state = store.load()
        self.assertEqual((state["balance"], state["last_equity"], state["day_start_equity"]), (575, 575, 425))
        self.assertEqual(self.rows("skim_audit")[0]["cash_delta"], "-75.0")

    def test_lock_schema_and_separate_journals(self):
        paper, live = Store(self.cfg, PAPER), Store(self.cfg, LIVE)
        with paper.lock():
            with self.assertRaisesRegex(RuntimeError, "already running"), live.lock():
                self.fail("exclusive lock must deny the second worker")
        p_state = self.run_cycle(PAPER)
        self.assertEqual(p_state["schema"], SCHEMA)
        self.assertEqual(SCHEMA, "futures-1h/v1")
        self.assertEqual(self.run_cycle(LIVE)["mode"], LIVE)
        self.assertEqual(self.rows("live_trades")[0]["mode"], LIVE)
        self.assertEqual(self.rows("paper_trades")[0]["mode"], PAPER)
        self.assertNotEqual(paper.path, live.path)
        live.save(p_state)
        with self.assertRaisesRegex(ValueError, "schema/mode"):
            live.load()
        p_state["schema"] = "unknown"
        paper.save(p_state)
        with self.assertRaisesRegex(ValueError, "schema/mode"):
            paper.load()

    def test_live_stop_lifecycle_mismatch_and_manual_held_is_ignored(self):
        self.api.held["MANUAL"] = self.api.remote(2, 100)
        state = self.run_cycle(LIVE)
        pos = state["positions"][S]
        self.assertEqual([c[0] for c in self.api.calls if c[0] != "bars"],
                         ["account_mode", "isolate", "market", "stop"])
        old = pos["stop_id"]
        self.api.mark = pos["entry"] + 16
        current = self.run_cycle(LIVE)["positions"][S]["stop_id"]
        self.assertNotEqual(old, current)
        self.assertEqual(self.api.calls[-2][0], "stop")
        self.assertEqual(self.api.calls[-1], ("cancel", old))
        del self.api.stops[current]
        self.assertEqual(self.run_cycle(LIVE)["positions"][S]["stop_id"], current)
        self.assertIn(current, self.api.stops)
        self.api.held[S] = self.api.remote(pos["qty"] + 1, pos["entry"])
        self.api.mark = 1
        with self.assertRaisesRegex(RuntimeError, "differs from owned"):
            self.run_cycle(LIVE)
        self.assertEqual(len([c for c in self.api.calls if c[0] == "market"]), 1)
        self.assertIn("MANUAL", self.api.held)

    def test_live_never_enters_symbols_with_manual_position_or_orders(self):
        for reserved in ("position", "order", "stop"):
            with self.subTest(reserved=reserved):
                self.api.now += B
                self.api.held = {S: self.api.remote(2, 100)} if reserved == "position" else {}
                self.api.regular_orders = {S: [object()]} if reserved == "order" else {}
                self.api.stops = {"manual": {"symbol": S}} if reserved == "stop" else {}
                self.assertFalse(self.run_cycle(LIVE)["positions"])
        self.assertFalse(any(c[0] in ("market", "isolate") for c in self.api.calls))

    def test_live_three_stop_failures_immediately_reduce_only_close(self):
        self.api.stop_fail = True
        state = self.run_cycle(LIVE)
        calls = [c for c in self.api.calls if c[0] in ("market", "stop")]
        self.assertEqual([c[0] for c in calls], ["market", "stop", "stop", "stop", "market"])
        self.assertEqual(calls[-1][2:4], (-1, True))
        self.assertFalse(state["positions"])
        self.assertEqual(self.rows("live_trades")[-1]["reason"], "PROTECTION_FAILED")

    def test_live_protection_is_attempted_even_if_post_fill_state_write_fails(self):
        store = Store(self.cfg, LIVE)
        save = store.save

        def fail_after_entry(state):
            if S in self.api.held:
                raise OSError("disk unavailable")
            save(state)

        with store.lock(), patch.object(store, "save", side_effect=fail_after_entry):
            with self.assertRaisesRegex(OSError, "disk unavailable"):
                Runner(self.cfg, store, self.api, self.notify).run()
        self.assertTrue(store.load()["positions"][S]["opening"])
        self.assertTrue(self.api.stops)

    def test_live_stop_timeout_confirmed_by_listing_no_duplicate(self):
        self.api.stop_timeout = True
        state = self.run_cycle(LIVE)
        self.assertIn(state["positions"][S]["stop_id"], self.api.stops)
        self.assertEqual(len([c for c in self.api.calls if c[0] == "stop"]), 1)

    def test_live_entry_timeout_resolves_in_same_cycle_when_order_is_visible(self):
        self.api.open_timeout = True
        state = self.run_cycle(LIVE)
        self.assertIn(state["positions"][S]["stop_id"], self.api.stops)
        self.assertEqual(len([c for c in self.api.calls if c[0] == "market"]), 1)

    def test_live_entry_timeout_reconciles_order_without_resending(self):
        self.api.open_timeout = True
        with patch.object(self.api, "order", return_value=None):
            with self.assertRaisesRegex(BinanceError, "execution unknown"):
                self.run_cycle(LIVE)
        state = Store(self.cfg, LIVE).load()
        self.assertTrue(state["positions"][S]["opening"])
        self.assertIn(S, self.api.held)
        self.assertIn(self.run_cycle(LIVE)["positions"][S]["stop_id"], self.api.stops)
        self.assertEqual(len([c for c in self.api.calls if c[0] == "market"]), 1)

    def test_live_close_timeout_and_server_stop_reconcile(self):
        state = self.run_cycle(LIVE)
        self.api.mark = state["positions"][S]["stop"]
        self.api.close_timeout = True
        with self.assertRaisesRegex(RuntimeError, "execution unknown"):
            self.run_cycle(LIVE)
        self.assertFalse(self.run_cycle(LIVE)["positions"])
        self.assertEqual(len([c for c in self.api.calls if c[0] == "market"]), 2)
        self.assertEqual(self.rows("live_trades")[-1]["reason"], "STOP_LOSS")
        self.api.now += B
        self.api.mark = 105
        pos = self.run_cycle(LIVE)["positions"][S]
        del self.api.held[S]
        del self.api.stops[pos["stop_id"]]
        self.api.closed_algo[pos["stop_id"]] = {"actualOrderId": "12345"}
        self.api.orders["12345"] = {"status": "FILLED", "avgPrice": "99", "executedQty": pos["qty"]}
        self.assertFalse(self.run_cycle(LIVE)["positions"])
        self.assertEqual(self.rows("live_trades")[-1]["price"], "99.0")
        self.assertEqual(self.rows("live_trades")[-1]["reason"], "STOP_LOSS")

    def test_live_partial_reduce_only_preserves_protection_and_retries(self):
        pos = self.run_cycle(LIVE)["positions"][S]
        self.api.mark = pos["stop"]
        self.api.partial_close = True
        with self.assertRaisesRegex(RuntimeError, "partially closed"):
            self.run_cycle(LIVE)
        self.assertIn(pos["stop_id"], self.api.stops)
        self.api.partial_close = False
        self.assertFalse(self.run_cycle(LIVE)["positions"])
        self.assertEqual([r["event"] for r in self.rows("live_trades")], ["ENTRY", "PARTIAL_EXIT", "EXIT"])

    def test_live_key_change_refused(self):
        self.run_cycle(LIVE)
        self.cfg = replace(self.cfg, api_key="other")
        with self.assertRaisesRegex(ValueError, "different API key"):
            self.run_cycle(LIVE)

    def test_runner_direction_mode_funding_guard_and_static_atr_toggle(self):
        # short_only blocks long breakout entry
        self.cfg = replace(self.cfg, direction_mode="short_only")
        self.assertFalse(self.run_cycle(PAPER)["positions"])
        # max_adverse_funding_rate blocks high positive funding on long entry
        self.cfg = replace(self.cfg, direction_mode="both", max_adverse_funding_rate=0.0005)
        self.api.funding_rate = 0.001
        self.api.now += B
        self.assertFalse(self.run_cycle(PAPER)["positions"])
        # dynamic_atr_trailing=False freezes entry ATR across subsequent 1H scans
        self.cfg = replace(self.cfg, max_adverse_funding_rate=0.0, dynamic_atr_trailing=False)
        self.api.funding_rate = 0.0
        self.api.now += B
        pos = self.run_cycle(PAPER)["positions"][S]
        entry_atr = pos["atr"]
        self.api.now += B
        with patch.object(self.api, "bars", side_effect=lambda sym, now, interval, limit: (
            [[now - (limit - i) * 4 * B, "100", "120", "80", "100", "10", now - (limit - i - 1) * 4 * B - 1]
             for i in range(limit)] if interval == "4h" else self.api.__class__.bars(self.api, sym, now, interval, limit)
        )):
            pos2 = self.run_cycle(PAPER)["positions"][S]
        self.assertEqual(pos2["atr"], entry_atr)

    def test_cli_default_paper_and_requires_live_confirmation(self):
        with patch("live_bot.Settings.load", return_value=self.cfg), patch("live_bot.BinanceFutures", return_value=self.api) as factory:
            with contextlib.redirect_stderr(StringIO()), self.assertRaises(SystemExit) as error:
                main(["--mode", "live"])
            self.assertEqual(error.exception.code, 2)
            factory.assert_not_called()
            with contextlib.redirect_stdout(StringIO()) as output:
                self.assertEqual(main([]), 0)
                self.assertEqual(main(["--mode", "status"]), 0)
            factory.assert_called_once_with()
            self.assertIn(PAPER, output.getvalue())
            self.assertIn(LIVE, output.getvalue())
            with contextlib.redirect_stdout(StringIO()):
                self.assertEqual(main(["--mode", "live", "--i-understand-real-money", "--force-notify"]), 0)
            factory.assert_called_with("fake", "test")

    def test_cli_loop_polls_recovers_from_error_and_stops_cleanly(self):
        store = Store(self.cfg, PAPER)
        stop_event = threading.Event()
        calls = 0

        def flaky_server_time():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise BinanceError("GET", "/fapi/v1/time", uncertain=True)
            if calls >= 3:
                stop_event.set()
            return self.api.now

        with patch.object(self.api, "server_time", side_effect=flaky_server_time):
            with store.lock(), contextlib.redirect_stdout(StringIO()), contextlib.redirect_stderr(StringIO()):
                _run_loop(self.cfg, store, self.api, self.notify, PAPER, 0.001, False, stop_event=stop_event)
        self.assertEqual(calls, 3)
        self.assertIn(S, store.load()["positions"])
        self.assertTrue(any("巡检异常" in c.args[0] for c in self.notify.call_args_list))

    def test_audit_replay_is_idempotent(self):
        self.run_cycle()
        store = Store(self.cfg, PAPER)
        state = store.load()
        replay = dict(self.rows("paper_trades")[0])
        state["pending_audit"] = [replay]
        store.save(state)
        store.flush(state)
        self.assertEqual(len(self.rows("paper_trades")), 1)
        self.assertFalse(store.load()["pending_audit"])


class TransportTests(unittest.TestCase):
    def test_signed_algo_and_reduce_only_wire_fields(self):
        session = Mock()
        session.request.return_value = Mock(status_code=200, **{"json.return_value": {"algoId": 1}})
        api = BinanceFutures("key", "secret", session=session)
        api.place_stop(S, 1, "95.00", "h2-test")
        method, url = session.request.call_args.args
        kw = session.request.call_args.kwargs
        self.assertEqual((method, url.rsplit("/", 1)[-1]), ("POST", "algoOrder"))
        self.assertEqual(kw["headers"]["X-MBX-APIKEY"], "key")
        self.assertFalse(kw["allow_redirects"])
        params = kw["params"]
        self.assertEqual({k: params[k] for k in ("side", "type", "workingType", "closePosition", "triggerPrice")},
                         dict(side="SELL", type="STOP_MARKET", workingType="MARK_PRICE", closePosition="true", triggerPrice="95.00"))
        self.assertNotIn("quantity", params)
        self.assertNotIn("reduceOnly", params)
        self.assertEqual(len(params["signature"]), 64)
        api.market(S, -1, 1e-7, "h2-close", reduce_only=True)
        params = session.request.call_args.kwargs["params"]
        self.assertEqual((params["reduceOnly"], params["quantity"]), ("true", "0.0000001"))

    def test_bars_passes_interval_and_limit(self):
        session = Mock()
        session.request.return_value = Mock(status_code=200, **{"json.return_value": []})
        api = BinanceFutures(session=session)
        api.bars(S, 123456, interval="1d", limit=99)
        params = session.request.call_args.kwargs["params"]
        self.assertEqual(params, dict(symbol=S, interval="1d", endTime=123455, limit=99))

    def test_transport_uncertain_does_not_expose_signed_url(self):
        import requests
        session = Mock()
        session.request.side_effect = requests.Timeout("https://host/?signature=do-not-leak")
        with self.assertRaises(BinanceError) as error:
            BinanceFutures("key", "secret", session=session).market(S, 1, 1, "h2")
        self.assertTrue(error.exception.uncertain)
        self.assertNotIn("do-not-leak", str(error.exception))
        session.request.assert_called_once()

    def test_feishu_card_hosts_and_no_redirect(self):
        with patch("notifier.requests.post") as post:
            post.return_value = Mock(status_code=200, **{"json.return_value": {"code": 0}})
            for host in HOSTS:
                url = f"https://{host}/open-apis/bot/v2/hook/token"
                self.assertTrue(send_card(url, "secret", "title", "body"))
                payload = post.call_args.kwargs["json"]
                self.assertEqual(payload["msg_type"], "interactive")
                self.assertIn("sign", payload)
                self.assertFalse(post.call_args.kwargs["allow_redirects"])
            self.assertFalse(send_card("https://open.feishu.cn.evil.test/open-apis/bot/v2/hook/token", "", "t", "b"))
            self.assertEqual(post.call_count, 3)
