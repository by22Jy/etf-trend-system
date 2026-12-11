import csv
import os
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from decimal import Decimal as D
from functools import partial
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, call, create_autospec, patch

import requests

import live_bot
from common.store import acquire_account_lock, atomic_write_json, read_json_safe
from exchange.binance_spot import BinanceApiError, BinanceSpotClient, build_client_order_id
from notifier import send_webhook
from settings import BAR_MS, SYMBOLS, Settings, load_settings
from strategy import runner
from tests.test_strategy import kline

BTC, ETH, SOL, BNB = SYMBOLS
BAR = 245 * BAR_MS
MARKET = {"step_size": D("0.05"), "tick_size": D("0.05"), "min_qty": D("0.05"),
          "min_notional": D("5"), "status": "TRADING"}
SUPPORTED_EARN = {"supported": True, "product_id": "test-product", "position_usdt": 390}


def balances(cash, *, locked=0, **coins):
    return {"USDT": {"free": cash, "total": cash + locked, "locked": locked},
            **{asset: {"free": qty, "total": qty} for asset, qty in coins.items()}}


def read_rows(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


class RunnerTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.state = root / "state.json"
        self.audit = root / "logs/execution_audit.csv"
        self.skim_audit = root / "logs/skim_audit.csv"
        self.lock = root / "account.lock"
        self.settings = Settings()
        self.client = create_autospec(BinanceSpotClient, instance=True, spec_set=True)
        self.client.get_exchange_filters.return_value = dict.fromkeys(SYMBOLS, MARKET)
        self.client.get_book_ticker.return_value = {"bid": 100.01, "ask": 100.03, "mid": 100.02, "spread_pct": 0.0002}
        self.client.get_account_balances.return_value = balances(400)
        self.client.get_order_by_client_id.return_value = None
        self.client.place_ioc_limit_order.return_value = {"status": "FILLED"}
        self.notice = self.enterContext(patch.object(runner, "send_webhook", return_value=True))
        self.enterContext(patch.object(requests.Session, "request", side_effect=AssertionError("No network in these tests")))
        self.candles()

    def candles(self, *, bar=BAR, **closes):
        self.bars = {sym: [kline(i, 100) for i in range(bar // BAR_MS - 244, bar // BAR_MS)] +
                     [kline(bar // BAR_MS, closes.get(sym, 101 if sym == BTC else 100))] for sym in SYMBOLS}
        self.client.get_klines_4h.side_effect = lambda symbol, **_: self.bars[symbol]

    def cycle(self, *, live=True):
        return runner.run_cycle(self.client, self.settings, live=live, state_path=self.state,
                                audit_path=self.audit, lock_path=self.lock)

    def cli(self, *args):
        with (patch.object(live_bot, "load_settings", return_value=self.settings),
              patch.object(live_bot, "BinanceSpotClient", return_value=self.client),
              patch.object(live_bot, "run_cycle", partial(runner.run_cycle, state_path=self.state,
                                                        audit_path=self.audit, lock_path=self.lock)),
              patch.object(live_bot, "ack_skim", partial(runner.ack_skim, state_path=self.state,
                                                       skim_audit_path=self.skim_audit, lock_path=self.lock)),
              patch.object(live_bot, "show_status", partial(runner.show_status, state_path=self.state)),
              redirect_stdout(StringIO()) as stdout):
            self.assertEqual(live_bot.main(list(args)), 0)
        return stdout.getvalue()

    def assert_no_earn_writes(self):
        self.client.redeem_simple_earn_usdt.assert_not_called()
        self.client.subscribe_simple_earn_usdt.assert_not_called()

    def test_cli_defaults_to_dry_run_with_no_order_or_earn_writes(self):
        self.settings = replace(self.settings, enable_simple_earn=True)
        self.candles(SOLUSDT=110)
        self.client.get_account_balances.return_value = balances(10)
        self.client.probe_simple_earn_usdt.return_value = SUPPORTED_EARN
        output = self.cli()
        self.assertIn("DRY_RUN", output)
        self.assertIn("COMPLETED", output)
        self.client.get_order_by_client_id.assert_not_called()
        self.client.place_ioc_limit_order.assert_not_called()
        self.assert_no_earn_writes()
        state = read_json_safe(self.state)
        self.assertEqual(state["last_dry_run_bar_ms"], BAR)
        self.assertNotIn("last_completed_bar_ms", state)
        self.assertEqual([(r["side"], r["mode"], r["status"]) for r in read_rows(self.audit)],
                         [("REDEEM", "DRY_RUN", "DRY_RUN"), ("BUY", "DRY_RUN", "DRY_RUN")])
        status = self.cli("--mode", "status")
        for text in ("权益 400.00 USDT", "BTC 40日门控：开启", "vs MA240", "SOLUSDT 空仓", "0.00%/25.00%",
                     "三速趋势 3/3", "20 日年化波动率", "涨至突破线", "跌至止损线", "抽水高水位 400.00"):
            self.assertIn(text, status)

    def test_cli_live_sells_then_refreshes_on_partial_fill_before_buy_with_ioc_precision(self):
        self.settings = replace(self.settings, max_order_usd=90)
        self.candles(ETHUSDT=90, SOLUSDT=110)
        self.client.get_account_balances.side_effect = [balances(3, ETH=2.677), balances(105, ETH=1.677),
                                                        balances(44.85, ETH=1.677, SOL=0.60)]
        self.client.place_ioc_limit_order.side_effect = [{"status": "EXPIRED", "executedQty": "1"}, {"status": "FILLED"}]
        self.cli("--live")
        eth_id, sol_id = build_client_order_id(BAR, ETH, "SELL"), build_client_order_id(BAR, SOL, "BUY")
        operations = [c for c in self.client.mock_calls if c[0] in
                      {"get_account_balances", "place_ioc_limit_order", "get_order_by_client_id"}]
        self.assertEqual(operations, [
            call.get_account_balances(),
            call.get_order_by_client_id(ETH, eth_id),
            call.place_ioc_limit_order(ETH, "SELL", D("2.65"), D("99.50"), eth_id),
            call.get_account_balances(),
            call.get_order_by_client_id(SOL, sol_id),
            call.place_ioc_limit_order(SOL, "BUY", D("0.60"), D("100.25"), sol_id),
            call.get_account_balances(),
        ])
        self.assertGreater(D("2.65") * D("99.50"), self.settings.max_order_usd)
        self.assertEqual([r["executed_qty"] for r in read_rows(self.audit)], ["1", ""])
        self.client.probe_simple_earn_usdt.assert_not_called()
        self.assert_no_earn_writes()

    def test_unsynchronized_candles_abort_before_account_or_order_calls(self):
        self.candles(SOLUSDT=110)
        self.bars[BNB][-1]["close_time"] -= 1  # same open_time cannot hide a different close_time
        with self.assertRaisesRegex(ValueError, "不同步"):
            self.cycle()
        self.client.get_account_balances.assert_not_called()
        self.client.place_ioc_limit_order.assert_not_called()
        self.assertFalse(self.state.exists())
        self.assertEqual(read_rows(self.audit)[0]["status"], "ERROR")

    def test_same_bar_repeat_skips_and_does_not_lookup_or_place_again(self):
        self.candles(SOLUSDT=110)
        self.assertEqual(self.cycle()["status"], "COMPLETED")
        self.assertEqual(self.cycle()["status"], "SKIPPED")
        self.assertEqual(read_json_safe(self.state)["last_completed_bar_ms"], BAR)
        self.assertEqual(len(read_rows(self.audit)), 1)
        self.client.get_order_by_client_id.assert_called_once()
        self.client.place_ioc_limit_order.assert_called_once()

    def test_recovery_reuses_terminal_orders_without_resubmitting(self):
        self.candles(SOLUSDT=110, BTCUSDT=110, ETHUSDT=110)
        states = {BTC: "FILLED", ETH: "CANCELED", SOL: "EXPIRED"}
        self.client.get_order_by_client_id.side_effect = lambda sym, _: {"status": states[sym], "executedQty": "0.1"}
        result = self.cycle()
        self.assertEqual(result["status"], "COMPLETED")
        self.assertEqual([(r["symbol"], r["status"], r["detail"], r["executed_qty"]) for r in read_rows(self.audit)],
                         [(sym, state, "REUSED", "0.1") for sym, state in states.items()])
        self.client.place_ioc_limit_order.assert_not_called()
        self.assertNotIn("pending_cycle", read_json_safe(self.state))

    def test_existing_open_or_unknown_order_aborts_before_other_symbols(self):
        self.candles(BTCUSDT=110, ETHUSDT=110)
        for order in ({"status": "NEW"}, {"status": "PARTIALLY_FILLED"}, {}):
            with self.subTest(order=order):
                self.client.get_order_by_client_id.reset_mock()
                self.client.get_order_by_client_id.return_value = order
                with self.assertRaisesRegex(RuntimeError, "尚未确认结束"):
                    self.cycle()
                self.client.get_order_by_client_id.assert_called_once_with(BTC, build_client_order_id(BAR, BTC, "BUY"))
                self.client.place_ioc_limit_order.assert_not_called()
                self.assertNotIn("last_completed_bar_ms", read_json_safe(self.state))
        self.candles(bar=BAR + BAR_MS, BTCUSDT=110, ETHUSDT=110)
        self.client.get_order_by_client_id.return_value = {"status": "NEW"}
        with self.assertRaisesRegex(RuntimeError, "上一根 K 线"):
            self.cycle()
        self.client.place_ioc_limit_order.assert_not_called()

    def test_ambiguous_submit_persists_add_reason_and_blocks_same_and_later_bar_until_reconciled(self):
        self.candles(SOLUSDT=110)
        self.client.get_account_balances.return_value = balances(389, SOL=0.1)
        cid = build_client_order_id(BAR, SOL, "BUY")

        def timed_out(*args):
            plan = read_json_safe(self.state)["pending_cycle"]
            self.assertEqual(plan["attempted"], [cid])
            self.assertEqual(plan["buys"], [[SOL, "89", "REBALANCE_ADD"]])
            raise BinanceApiError("timeout")

        self.client.place_ioc_limit_order.side_effect = timed_out
        with self.assertRaisesRegex(BinanceApiError, "timeout"):
            self.cycle()
        with self.assertRaisesRegex(RuntimeError, "不重发"):
            self.cycle()
        self.candles(bar=BAR + BAR_MS, SOLUSDT=110)
        with self.assertRaisesRegex(RuntimeError, "不重发"):
            self.cycle()
        self.client.place_ioc_limit_order.assert_called_once()
        self.assertNotIn("last_completed_bar_ms", read_json_safe(self.state))
        self.assertEqual(read_json_safe(self.state)["pending_cycle"]["attempted"], [cid])

        self.client.get_order_by_client_id.return_value = {"status": "FILLED", "executedQty": "0.85"}
        self.client.get_account_balances.return_value = balances(304, SOL=0.95)
        self.assertEqual(self.cycle()["status"], "COMPLETED")
        self.client.place_ioc_limit_order.assert_called_once()
        self.assertNotIn("pending_cycle", read_json_safe(self.state))

    def test_same_bar_resume_reuses_budget_and_preserves_rebalance_add_in_audit(self):
        cid = build_client_order_id(BAR, SOL, "BUY")
        atomic_write_json(self.state, {"pending_cycle": {"bar_open_ms": BAR, "peaks": {SOL: 110},
                                                       "buys": [(SOL, "89", "REBALANCE_ADD")], "attempted": [cid]}})
        self.client.get_order_by_client_id.return_value = {"status": "FILLED", "executedQty": "0.85"}
        self.client.get_account_balances.return_value = balances(304, SOL=0.95)
        self.assertEqual(self.cycle()["status"], "COMPLETED")
        row, = read_rows(self.audit)
        self.assertEqual((row["reason"], row["status"], row["detail"]), ("REBALANCE_ADD", "FILLED", "REUSED"))
        self.client.get_order_by_client_id.assert_called_once_with(SOL, cid)
        self.client.place_ioc_limit_order.assert_not_called()

    def test_v1_pending_buy_plans_resume_with_original_entry_reason(self):
        for extra, qty in [({}, "0.95"), ({"buys": {SOL: "70"}}, "0.65")]:
            with self.subTest(extra=extra):
                plan = {"bar_open_ms": BAR, "sells": [], "candidates": [SOL], "peaks": {}, "attempted": [], **extra}
                atomic_write_json(self.state, {"pending_cycle": plan})
                self.client.place_ioc_limit_order.reset_mock()
                row, = self.cycle()["actions"]
                self.assertEqual((row["symbol"], row["reason"]), (SOL, "DONCHIAN_42_HIGH_MA120"))
                self.client.place_ioc_limit_order.assert_called_once_with(
                    SOL, "BUY", D(qty), D("100.25"), build_client_order_id(BAR, SOL, "BUY"),
                )

    def test_rebalance_trim_refreshes_cash_before_rebalance_add(self):
        self.candles(ETHUSDT=110, SOLUSDT=110)
        self.client.get_account_balances.side_effect = [balances(10, locked=148, ETH=0.2, SOL=2),
                                                        balances(110, locked=148, ETH=0.2, SOL=0.95),
                                                        balances(35, locked=148, ETH=0.95, SOL=0.95)]
        result = self.cycle()
        self.assertEqual([(r["symbol"], r["reason"]) for r in result["actions"]],
                         [(SOL, "REBALANCE_TRIM"), (ETH, "REBALANCE_ADD")])
        self.assertEqual(self.client.place_ioc_limit_order.call_args_list, [
            call(SOL, "SELL", D("1.05"), D("99.80"), build_client_order_id(BAR, SOL, "SELL")),
            call(ETH, "BUY", D("0.75"), D("100.25"), build_client_order_id(BAR, ETH, "BUY")),
        ])

    def test_wide_spread_blocks_only_its_symbol_without_taking_other_candidates_budget(self):
        self.candles(BTCUSDT=110, SOLUSDT=110)
        self.client.get_account_balances.return_value = balances(60, locked=340)
        self.client.get_book_ticker.side_effect = lambda sym: {**self.client.get_book_ticker.return_value,
                                                              "spread_pct": 0.00301 if sym == BTC else 0.003}
        result = self.cycle()
        blocked, filled = result["actions"]
        self.assertEqual((blocked["symbol"], blocked["status"]), (BTC, "BLOCKED"))
        self.assertIn("SPREAD_TOO_WIDE", blocked["detail"])
        self.assertEqual((filled["symbol"], filled["status"]), (SOL, "FILLED"))
        self.client.place_ioc_limit_order.assert_called_once_with(SOL, "BUY", D("0.55"), D("100.25"),
                                                                 build_client_order_id(BAR, SOL, "BUY"))

    def test_exit_sell_allows_moderate_wide_spread_while_trim_and_extreme_spread_block(self):
        # 0.8% 点差（>0.3% 且 <=1.5%）：清仓卖出放行，常规减仓 REBALANCE_TRIM 仍被拦
        self.candles(BTCUSDT=90, SOLUSDT=110)
        self.client.get_account_balances.return_value = balances(100, BTC=1, SOL=2)
        self.client.get_book_ticker.side_effect = lambda sym: {
            "bid": 100.0, "ask": 100.8, "mid": 100.4, "spread_pct": 0.008,
        }
        result = self.cycle()
        by_sym = {r["symbol"]: r for r in result["actions"]}
        self.assertEqual(by_sym[BTC]["status"], "FILLED")
        self.assertEqual(by_sym[SOL]["status"], "BLOCKED")
        self.assertIn("SPREAD_TOO_WIDE", by_sym[SOL]["detail"])

        # 2.0% 极端点差（>1.5%）：清仓卖出亦被极端保护线拦截
        self.state.unlink()
        self.client.place_ioc_limit_order.reset_mock()
        self.candles(BTCUSDT=90)
        self.client.get_account_balances.return_value = balances(100, BTC=1)
        self.client.get_book_ticker.side_effect = lambda sym: {
            "bid": 100.0, "ask": 102.0, "mid": 101.0, "spread_pct": 0.02,
        }
        result2 = self.cycle()
        self.assertEqual(result2["actions"][0]["status"], "BLOCKED")
        self.assertIn("SPREAD_TOO_WIDE", result2["actions"][0]["detail"])
        self.client.place_ioc_limit_order.assert_not_called()

    def test_exit_sell_uses_exit_limit_slippage_while_trim_and_buy_keep_default(self):
        book = {"bid": 100.0, "ask": 100.0, "mid": 100.0, "spread_pct": 0.0}
        self.client.get_book_ticker.return_value = book
        # 实盘周期：ETH 清仓（DONCHIAN_21_LOW）按 0.5% 报价 99.50，SOL 常规减仓按 0.2% 报价 99.80，BNB 买入按 0.2% 报价 100.20
        self.candles(ETHUSDT=90, SOLUSDT=110, BNBUSDT=110)
        self.client.get_account_balances.side_effect = [
            balances(100, ETH=1, SOL=2),
            balances(300, SOL=1),
            balances(200, SOL=1, BNB=1),
        ]
        result = self.cycle()
        by_sym = {r["symbol"]: r for r in result["actions"]}
        self.assertEqual(by_sym[ETH]["reason"], "DONCHIAN_21_LOW")
        self.assertEqual(by_sym[SOL]["reason"], "REBALANCE_TRIM")
        self.assertEqual(by_sym[BNB]["reason"], "DONCHIAN_42_HIGH_MA120")
        self.assertEqual(self.client.place_ioc_limit_order.call_args_list, [
            call(ETH, "SELL", D("1.00"), D("99.50"), build_client_order_id(BAR, ETH, "SELL")),
            call(SOL, "SELL", D("1.05"), D("99.80"), build_client_order_id(BAR, SOL, "SELL")),
            call(BNB, "BUY", D("1.00"), D("100.20"), build_client_order_id(BAR, BNB, "BUY")),
        ])

        # 验证 ATR_TRAILING_STOP 与 TREND_SPEED_ZERO 同样按 0.5% 报价 99.50
        for reason in ("ATR_TRAILING_STOP", "TREND_SPEED_ZERO"):
            with self.subTest(reason=reason):
                self.state.unlink()
                self.client.place_ioc_limit_order.reset_mock()
                self.client.get_account_balances.side_effect = None
                self.client.get_account_balances.return_value = balances(100, ETH=1)
                atomic_write_json(self.state, {"pending_cycle": {
                    "bar_open_ms": BAR, "sells": [(ETH, "1", reason)], "candidates": [], "peaks": {}, "attempted": [],
                }})
                self.cycle()
                self.client.place_ioc_limit_order.assert_called_once_with(
                    ETH, "SELL", D("1.00"), D("99.50"), build_client_order_id(BAR, ETH, "SELL"),
                )

    def test_settings_exit_limit_slippage_override_and_floor(self):
        env_file = self.state.parent / ".env"
        env_file.write_text("LIMIT_SLIPPAGE_PCT=0.002\nEXIT_LIMIT_SLIPPAGE_PCT=0.008\n", encoding="utf-8")
        with patch.dict(os.environ, {}, clear=True):
            cfg = load_settings(env_file)
        self.assertEqual(cfg.exit_limit_slippage_pct, 0.008)
        book = {"bid": 100.0, "ask": 100.0, "mid": 100.0, "spread_pct": 0.0}
        price_exit, _, blocked_exit = runner._terms("SELL", D("1"), book, MARKET, cfg, is_exit=True)
        price_trim, _, blocked_trim = runner._terms("SELL", D("1"), book, MARKET, cfg, is_exit=False)
        price_buy, _, blocked_buy = runner._terms("BUY", D("100"), book, MARKET, cfg, is_exit=False)
        self.assertEqual((blocked_exit, blocked_trim, blocked_buy), ("", "", ""))
        self.assertEqual(price_exit, D("99.20"))
        self.assertEqual(price_trim, D("99.80"))
        self.assertEqual(price_buy, D("100.20"))

        # 环境变量覆盖 .env；若 exit_limit_slippage_pct 小于 limit_slippage_pct，取较大值
        with patch.dict(os.environ, {"EXIT_LIMIT_SLIPPAGE_PCT": "0.001"}, clear=True):
            cfg_env = load_settings(env_file)
        self.assertEqual(cfg_env.exit_limit_slippage_pct, 0.001)
        price_floor, _, _ = runner._terms("SELL", D("1"), book, MARKET, cfg_env, is_exit=True)
        self.assertEqual(price_floor, D("99.80"))

    def test_enabled_earn_degrades_to_spot_when_subaccount_unsupported(self):
        self.settings = replace(self.settings, enable_simple_earn=True)
        self.candles(SOLUSDT=110)
        self.client.probe_simple_earn_usdt.return_value = {"supported": False, "reason": "subaccount"}
        self.assertEqual(self.cycle()["status"], "COMPLETED")
        self.client.probe_simple_earn_usdt.assert_called_once()
        self.client.place_ioc_limit_order.assert_called_once()
        self.assert_no_earn_writes()

    def test_supported_earn_redeems_before_buy_and_subscribes_leftover_after_fill(self):
        self.settings = replace(self.settings, enable_simple_earn=True)
        self.candles(SOLUSDT=110)
        self.client.probe_simple_earn_usdt.side_effect = [SUPPORTED_EARN, {**SUPPORTED_EARN, "position_usdt": 299.49748743}]
        self.client.get_account_balances.side_effect = [balances(10), balances(100.50251257), balances(40.35251257, SOL=0.60)]
        self.client.redeem_simple_earn_usdt.return_value = {"success": True}
        self.client.subscribe_simple_earn_usdt.return_value = {"success": True}
        self.client.place_ioc_limit_order.return_value = {"status": "EXPIRED", "executedQty": "0.6"}
        result = self.cycle()
        operations = [c for c in self.client.mock_calls if c[0] in {"get_account_balances", "redeem_simple_earn_usdt",
                                                                  "place_ioc_limit_order", "subscribe_simple_earn_usdt"}]
        self.assertEqual(operations, [call.get_account_balances(), call.redeem_simple_earn_usdt("test-product", 90.50251257),
                                     call.get_account_balances(),
                                     call.place_ioc_limit_order(SOL, "BUY", D("0.95"), D("100.25"),
                                                                build_client_order_id(BAR, SOL, "BUY")),
                                     call.get_account_balances(), call.subscribe_simple_earn_usdt("test-product", 35.35251257)])
        self.assertEqual([(r["side"], r["status"]) for r in result["actions"]],
                         [("REDEEM", "CONFIRMED"), ("BUY", "EXPIRED"), ("SUBSCRIBE", "SUBMITTED")])

    def test_earn_redeem_not_credited_does_not_force_unfunded_buy_or_subscribe(self):
        self.settings = replace(self.settings, enable_simple_earn=True)
        self.candles(SOLUSDT=110)
        self.client.probe_simple_earn_usdt.return_value = SUPPORTED_EARN
        self.client.get_account_balances.return_value = balances(3)
        self.client.redeem_simple_earn_usdt.return_value = {"success": True}
        result = self.cycle()
        self.client.redeem_simple_earn_usdt.assert_called_once()
        self.client.place_ioc_limit_order.assert_not_called()
        self.client.subscribe_simple_earn_usdt.assert_not_called()
        self.assertEqual([(r["side"], r["status"]) for r in result["actions"]],
                         [("REDEEM", "WARNING"), ("BUY", "BLOCKED")])
        self.assertEqual(result["actions"][-1]["detail"], "BELOW_MIN_NOTIONAL")

    def test_skim_alert_at_threshold_and_at_most_once_per_24_hours_for_same_hwm(self):
        self.client.get_account_balances.return_value = balances(520)
        for hours in (0, 4, 20, 24):
            self.candles(bar=BAR + hours // 4 * BAR_MS)
            self.cycle()
        alerts = [c for c in self.notice.call_args_list if "抽水提醒" in c.args[1]]
        self.assertEqual(len(alerts), 2)
        for notice in alerts:
            self.assertEqual(notice.kwargs["template"], "orange")
            self.assertIn("--amount 60.00", notice.args[2])
        self.assertEqual(read_json_safe(self.state)["last_skim_alert_bar_ms"], BAR + 6 * BAR_MS)

    def test_ack_skim_cli_persists_state_and_appends_audit(self):
        atomic_write_json(self.state, {"skim_hwm_usd": 400, "skim_count": 1, "skim_total_usd": 10,
                                      "last_skim_alert_bar_ms": BAR, "last_skim_alert_hwm": 400,
                                      "last_completed_bar_ms": BAR})
        self.client.get_account_balances.return_value = balances(460)
        output = self.cli("--mode", "ack-skim", "--amount", "60")
        self.assertIn("60.00 USDT", output)
        self.assertEqual(read_json_safe(self.state), {"last_completed_bar_ms": BAR,
                                                     "skim_hwm_usd": 460, "skim_count": 2, "skim_total_usd": 70})
        row, = read_rows(self.skim_audit)
        self.assertTrue(row.pop("timestamp_utc"))
        self.assertEqual(row, {"actual_amount_usd": "60.0", "current_equity_usd": "460.0", "previous_hwm_usd": "400.0",
                               "skim_hwm_usd": "460.0", "skim_count": "2", "skim_total_usd": "70.0"})
        self.client.place_ioc_limit_order.assert_not_called()
        self.assert_no_earn_writes()

    def test_account_lock_is_exclusive_and_released(self):
        with acquire_account_lock(self.lock):
            with self.assertRaisesRegex(RuntimeError, "共享锁"):
                self.cycle()
        self.client.get_klines_4h.assert_not_called()
        self.assertEqual(self.cycle()["status"], "COMPLETED")

    def test_atomic_replace_failure_does_not_corrupt_previous_state(self):
        self.assertEqual(read_json_safe(self.state), {})
        atomic_write_json(self.state, {"marker": "前一根"})
        with patch("common.store.os.replace", side_effect=OSError("simulated replacement failure")):
            with self.assertRaises(OSError):
                atomic_write_json(self.state, {"marker": "下一根"})
        self.assertEqual(read_json_safe(self.state), {"marker": "前一根"})
        atomic_write_json(self.state, {"marker": "下一根"})
        self.assertEqual(read_json_safe(self.state), {"marker": "下一根"})


class NotifierTests(unittest.TestCase):
    def test_feishu_card_has_header_sections_and_deduplicated_mentions(self):
        url = "https://open.feishu.cn/open-apis/bot/v2/hook/test-token"
        response = Mock(status_code=200, json=Mock(return_value={"code": 0}))
        with patch("notifier.requests.post", return_value=response) as post:
            self.assertTrue(send_webhook(url, "抽水提醒", "权益 520\n---\n建议 **60 USDT**",
                                         mentions=("id:ou_test", "id:ou_test"), mention_level="alert"))
        post.assert_called_once_with(url, timeout=10, proxies=None, json={
            "msg_type": "interactive", "card": {"config": {"wide_screen_mode": True},
            "header": {"title": {"tag": "plain_text", "content": "抽水提醒"}, "template": "orange"},
            "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": "权益 520"}}, {"tag": "hr"},
                         {"tag": "div", "text": {"tag": "lark_md", "content": "建议 **60 USDT**"}}, {"tag": "hr"},
                         {"tag": "div", "text": {"tag": "lark_md", "content": "🔔 提醒：<at id=ou_test></at>"}}]},
        })

    def test_missing_webhook_url_is_silent_and_never_posts(self):
        with patch("notifier.requests.post") as post, redirect_stdout(StringIO()) as stdout:
            self.assertFalse(send_webhook(Settings().webhook_url, "title", "body"))
        post.assert_not_called()
        self.assertEqual(stdout.getvalue(), "")
