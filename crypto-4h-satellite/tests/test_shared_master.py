import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from decimal import Decimal as D
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import call, create_autospec, patch

import requests

import live_bot
from common.shared_ledger import get_satellite_reserved_cash, init_shared_ledger, read_shared_ledger
from common.store import acquire_account_lock, atomic_write_json
from exchange.binance_spot import BinanceSpotClient, build_client_order_id
from settings import BAR_MS, PROJECT_ROOT, Settings, load_settings
from strategy import runner
from strategy.engine import btc_regime_open, evaluate_signals
from strategy.indicators import compute_snapshot
from tests.test_runner import BAR, MARKET, read_rows
from tests.test_strategy import kline

BTC, ETH, SOL, BNB = USDC_SYMBOLS = ("BTCUSDC", "ETHUSDC", "SOLUSDC", "BNBUSDC")
EARN = {"supported": True, "product_id": "USDC001", "position_usdt": 1426}


def balances(cash, **coins):
    return {"USDC": {"free": cash, "total": cash},
            **{asset: {"free": qty, "total": qty} for asset, qty in coins.items()}}


class SharedMasterTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.path = root / "shared_cash_ledger.json"
        self.lock = root / ".live_bot.lock"
        self.state = root / "state.json"
        self.audit = root / "logs/execution_audit.csv"
        self.skim_audit = root / "logs/skim_audit.csv"
        self.settings = Settings(quote_asset="USDC", shared_ledger_file=str(self.path), shared_lock_file=str(self.lock))
        self.client = create_autospec(BinanceSpotClient, instance=True, spec_set=True)
        self.client.get_exchange_filters.return_value = dict.fromkeys(USDC_SYMBOLS, MARKET)
        self.client.get_book_ticker.return_value = {"bid": 100.01, "ask": 100.03, "mid": 100, "spread_pct": 0.0002}
        self.client.get_account_balances.return_value = balances(1426)
        self.client.get_order_by_client_id.return_value = None
        self.notice = self.enterContext(patch.object(runner, "send_webhook", return_value=True))
        self.enterContext(patch.object(requests.Session, "request", side_effect=AssertionError("No network")))
        self.candles()

    def candles(self, *, bar=BAR, **closes):
        self.bars = {sym: [kline(i, 100) for i in range(bar // BAR_MS - 244, bar // BAR_MS)] +
                     [kline(bar // BAR_MS, closes.get(sym, 101 if sym == BTC else 100))] for sym in USDC_SYMBOLS}
        self.client.get_klines_4h.side_effect = lambda symbol, **_: self.bars[symbol]

    def cycle(self, *, live=True, **kwargs):
        return runner.run_cycle(self.client, self.settings, live, self.state, self.audit,
                                skim_audit_path=self.skim_audit, **kwargs)

    def ledger(self):
        return read_shared_ledger(self.path)

    def cli(self, *args, expected=0):
        with (patch.object(live_bot, "load_settings", return_value=self.settings),
              patch.object(live_bot, "BinanceSpotClient", return_value=self.client),
              redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err):
            self.assertEqual(live_bot.main(list(args)), expected, err.getvalue())
        return out.getvalue() if expected == 0 else err.getvalue()

    def pending(self, *, sells=(), candidates=(), **fields):
        plan = {"bar_open_ms": BAR, "sells": sells, "candidates": candidates, "peaks": {}, "attempted": [], **fields}
        atomic_write_json(self.state, {"pending_cycle": plan})

    def test_quote_config_and_btc_gate(self):
        config = self.path.with_suffix(".example")
        config.write_text("QUOTE_ASSET=USDC\nSHARED_LEDGER_FILE=../shared_cash_ledger.json\n"
                          "SHARED_LOCK_FILE=../.live_bot.lock\n")
        with patch.dict("os.environ", {}, clear=True):
            settings = load_settings(config)
        self.assertEqual(settings.symbols, USDC_SYMBOLS)
        self.assertEqual(settings.shared_ledger_path, PROJECT_ROOT.parent / "shared_cash_ledger.json")
        self.assertEqual(settings.effective_lock_path, PROJECT_ROOT.parent / ".live_bot.lock")
        for close, expected in [(100, []), (101, [SOL])]:
            with self.subTest(btc_close=close):
                self.candles(BTCUSDC=close, SOLUSDC=110)
                bars = {sym: compute_snapshot(sym, rows) for sym, rows in self.bars.items()}
                self.assertEqual(btc_regime_open(bars), bool(expected))
                _, buys, _ = evaluate_signals(bars, {}, dict.fromkeys(USDC_SYMBOLS, MARKET), {}, D(400))
                self.assertEqual([buy.symbol for buy in buys], expected)

    def test_usdc_earn_endpoints_and_tracked_balances(self):
        client = BinanceSpotClient(self.settings)
        with patch.object(client, "_request", side_effect=[
            {"balances": []},
            {"rows": [{"asset": "USDC", "productId": "OTHER", "canPurchase": True},
                      {"asset": "USDC", "productId": "USDC001", "latestAnnualPercentageRate": "0.0509"}]},
            {"rows": [{"totalAmount": "1426"}]}, {"success": True}, {"success": True},
        ]) as request:
            self.assertEqual(set(client.get_account_balances()), {"USDC", "BTC", "ETH", "SOL", "BNB"})
            earn = client.probe_simple_earn("USDC")
            self.assertEqual((earn["product_id"], earn["apr"], earn["position_usdt"]), ("USDC001", 0.0509, 1426))
            client.redeem_simple_earn(earn["product_id"], 42)
            client.subscribe_simple_earn(earn["product_id"], 10)
            prefix = "/sapi/v1/simple-earn/flexible/"
            self.assertEqual(request.call_args_list[1:], [
                call("GET", prefix + "list", {"asset": "USDC"}, signed=True),
                call("GET", prefix + "position", {"asset": "USDC"}, signed=True),
                call("POST", prefix + "redeem", {"productId": "USDC001", "amount": "42"}, signed=True),
                call("POST", prefix + "subscribe", {"productId": "USDC001", "amount": "10"}, signed=True),
            ])

    def test_1426_earn_pool_only_funds_satellites_426_and_resubscribes_idle(self):
        init_shared_ledger(self.path, 2130, 0)
        self.settings = replace(self.settings, enable_simple_earn=True)
        self.pending(candidates=[(sym, "400", "ENTRY") for sym in USDC_SYMBOLS])
        self.client.get_account_balances.side_effect = [balances(0), balances(423.87), balances(23.87)]
        self.client.probe_simple_earn.side_effect = [EARN, {**EARN, "position_usdt": 1002.13}]
        self.client.redeem_simple_earn.return_value = {"success": True}
        self.client.subscribe_simple_earn.return_value = {"success": True}
        self.client.place_ioc_limit_order.return_value = {"status": "EXPIRED", "cummulativeQuoteQty": "100"}
        self.cycle()
        self.client.redeem_simple_earn.assert_called_once_with("USDC001", 423.87)
        self.client.subscribe_simple_earn.assert_called_once_with("USDC001", 18.87)
        orders = self.client.place_ioc_limit_order.call_args_list
        self.assertEqual(len(orders), 4)
        self.assertLessEqual(sum(order.args[2] * order.args[3] for order in orders), D(426))
        self.assertEqual(self.ledger()["satellite_cash_usd"], 26)

    def test_sell_funds_buy_net_of_quote_fees_and_reused_is_idempotent(self):
        init_shared_ledger(self.path, 1000, 200)
        plan = {"sells": [(ETH, "2", "EXIT")], "candidates": [(SOL, "300", "ENTRY")]}
        self.pending(**plan)
        sale = {"status": "EXPIRED", "cummulativeQuoteQty": "100",
                "fills": [{"commissionAsset": "USDC", "commission": "0.1"}]}
        buy = {"status": "FILLED", "cummulativeQuoteQty": "85",
               "fills": [{"commissionAsset": "USDC", "commission": "0.2"},
                         {"commissionAsset": "BNB", "commission": "0.1"}]}
        self.client.get_account_balances.side_effect = [balances(1000, ETH=2), balances(1099.9), balances(1014.7)]
        self.client.place_ioc_limit_order.side_effect = [sale, buy]
        self.cycle()
        self.assertEqual(self.ledger()["satellite_cash_usd"], 14.7)
        sell_cid, buy_cid = build_client_order_id(BAR, ETH, "SELL"), build_client_order_id(BAR, SOL, "BUY")
        self.assertEqual(self.ledger()["applied_cids"], [sell_cid, buy_cid])
        buy_call = self.client.place_ioc_limit_order.call_args.args
        self.assertEqual((buy_call[0], buy_call[1], buy_call[2]), (SOL, "BUY", D("0.95")))
        before = self.path.read_bytes()
        self.pending(**plan)
        self.client.reset_mock()
        self.client.get_account_balances.side_effect = None
        self.client.get_account_balances.return_value = balances(1014.7)
        self.client.get_order_by_client_id.side_effect = lambda _, cid: {sell_cid: sale, buy_cid: buy}[cid]
        actions = self.cycle()["actions"]
        self.assertEqual([row["detail"] for row in actions], ["REUSED", "REUSED"])
        self.client.place_ioc_limit_order.assert_not_called()
        self.assertEqual(self.path.read_bytes(), before)

    def test_previous_bar_recovery_books_missing_quote_fee_before_new_signal(self):
        init_shared_ledger(self.path, 2130, 0)
        cid = build_client_order_id(BAR, SOL, "BUY")
        self.pending(attempted=[cid])
        self.candles(bar=BAR + BAR_MS)
        self.client.get_order_by_client_id.return_value = {"status": "FILLED", "orderId": 9, "executedQty": "1",
                                                          "cummulativeQuoteQty": "100"}
        self.client.get_order_fills.return_value = [{"qty": "1", "commissionAsset": "USDC", "commission": "0.3"}]
        self.cycle()
        self.client.get_order_fills.assert_called_once_with(SOL, 9)
        self.assertEqual((self.ledger()["satellite_cash_usd"], self.ledger()["applied_cids"]), (325.7, [cid]))

    def test_resume_caps_unsent_buy_to_current_ledger_and_spot(self):
        init_shared_ledger(self.path, 1000, 190)  # 10 USDC remains, versus stale planned 150.
        self.client.place_ioc_limit_order.return_value = {"status": "EXPIRED"}
        for spot, limit in [(1426, D("9.95")), (6, D(6))]:
            with self.subTest(spot=spot):
                self.pending(buys=[(SOL, "150", "ENTRY")])
                self.client.place_ioc_limit_order.reset_mock()
                self.client.get_account_balances.return_value = balances(spot)
                self.cycle()
                self.client.place_ioc_limit_order.assert_called_once()
                _, _, qty, price, _ = self.client.place_ioc_limit_order.call_args.args
                self.assertLessEqual(qty * price, limit)

    def test_live_skim_audits_and_notifies_while_dry_run_only_previews(self):
        init_shared_ledger(self.path, 2000, 0)
        self.client.get_account_balances.return_value = balances(1426, BTC=1.2)
        before = self.path.read_bytes()
        preview = self.cycle(live=False)
        self.assertEqual((preview["total_equity"], preview["skim_preview_usd"]), (521.2, 60.6))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(self.skim_audit.exists())
        self.assertEqual(self.cycle()["total_equity"], 460.6)
        ledger = self.ledger()
        self.assertEqual((ledger["satellite_cash_usd"], ledger["skim_hwm_usd"], ledger["skim_count"]), (339.4, 460.6, 1))
        row, = read_rows(self.skim_audit)
        self.assertEqual((row["actual_amount_usd"], row["previous_hwm_usd"]), ("60.6", "400.0"))
        notice, = [item for item in self.notice.call_args_list if "自动抽水" in item.args[1]]
        self.assertEqual(notice.kwargs["template"], "orange")
        self.assertIn("60.60 USDC", notice.args[2])
        self.assertIn("无需手动操作", notice.args[2])

    def test_cli_init_deposit_and_status_and_refuses_reinit(self):
        self.client.get_account_balances.return_value = balances(1426, ETH=1.25)
        output = self.cli("--mode", "init-ledger", "--total-equity", "2130")
        self.assertIn("美股 80% / 币圈 20%", output)
        self.assertEqual((self.ledger()["satellite_cash_usd"], self.ledger()["skim_hwm_usd"]), (301, 426))
        output = self.cli("--mode", "record-deposit", "--amount", "500")
        self.assertIn("新充值按 80/20 分配", output)
        self.assertIn("美股 +80%（400.00 USD） / 币圈 +20%（100.00 USD）", output)
        self.assertEqual((self.ledger()["satellite_cash_usd"], self.ledger()["skim_hwm_usd"]), (401, 526))
        output = self.cli("--mode", "status")
        for text in ("主账户共享池模式", "卫星账本现金 401.00", "主账户真实 USDC 池 1426.00", "卫星权益 526.00",
                     "BTC 40日门控", *USDC_SYMBOLS, "自动抽水高水位 526.00", "当前进度"):
            self.assertIn(text, output)
        self.assertIn("拒绝覆盖", self.cli("--mode", "init-ledger", "--total-equity", "2130", expected=1))
        self.assertEqual([item.args[1] for item in self.notice.call_args_list],
                         ["4H 卫星 · 共享账本初始化", "4H 卫星 · 新充值分账"])

    def test_missing_or_corrupt_ledger_stops_without_contacting_binance(self):
        for blob, error in [(None, FileNotFoundError), ('{"version": 2}', ValueError)]:
            if blob is not None:
                self.path.write_text(blob)
            for live in (False, True):
                with self.subTest(content=blob, live=live), self.assertRaises(error):
                    self.cycle(live=live)
        self.assertEqual(self.client.mock_calls, [])
        self.assertFalse(self.state.exists())

    def test_cycle_and_maintenance_use_account_lock(self):
        with acquire_account_lock(self.lock):
            for run in (self.cycle, lambda: runner.init_ledger_cmd(self.client, self.settings, 2130),
                        lambda: runner.record_deposit_cmd(self.settings, 500),
                        lambda: runner.ack_skim(self.client, self.settings, 50)):
                with self.assertRaisesRegex(RuntimeError, "共享锁"):
                    run()
            self.assertEqual(self.client.mock_calls, [])
            alt_lock = self.lock.with_suffix(".override")
            with redirect_stdout(StringIO()):
                runner.init_ledger_cmd(self.client, self.settings, 2130, lock_path=alt_lock)
        self.assertEqual(self.ledger()["satellite_cash_usd"], 426)

    def test_outer_ledger_reads_the_same_satellite_reservation(self):
        outer = PROJECT_ROOT.parent
        if not (outer / "common/shared_ledger.py").exists():
            self.skipTest("跨仓账本对照需要完整美股主仓目录")
        self.cli("--mode", "init-ledger", "--total-equity", "2130", "--allocation", "0.25")
        self.cli("--mode", "record-deposit", "--amount", "100")
        expected = get_satellite_reserved_cash(self.path)
        code = """
import sys
from pathlib import Path
outer = Path(sys.argv[1])
sys.path.insert(0, str(outer))
from common import shared_ledger
assert Path(shared_ledger.__file__).resolve().parent == outer / 'common'
ledger_path = Path(sys.argv[2])
assert shared_ledger.read_shared_ledger(ledger_path)['version'] == 1
print(shared_ledger.get_satellite_reserved_cash(ledger_path))
"""
        result = subprocess.run([sys.executable, "-I", "-c", code, str(outer), str(self.path)],
                                cwd=outer, check=True, text=True, capture_output=True)
        self.assertEqual(D(result.stdout.strip()), expected)
        self.assertEqual(expected, D("557.5"))
