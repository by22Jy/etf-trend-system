"""Offline tests for the shared cash ledger and US equity reserve."""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

import pandas as pd

import settings as st
import test_equity_modules as fixtures
from common.plan_contract import compute_required_usdc_from_plan
from common.shared_ledger import (
    SHARED_LEDGER_FILE,
    apply_auto_skim_to_ledger,
    apply_satellite_fill,
    get_satellite_reserved_cash,
    init_shared_ledger,
    read_shared_ledger,
    record_shared_deposit,
)
from common.store import ET_TZ
from equity import execute_job, signal_job
from test_live_bot import FakeBinanceClient


class TestSharedLedger(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(tmp) / "shared_cash_ledger.json"

    def test_init_targets_and_persists_version_one(self):
        for holdings, cash, hwm in [(74, 426, 500), (600, 0, 600)]:
            with self.subTest(holdings=holdings):
                ledger = init_shared_ledger(self.path, 2500, holdings)
                self.assertEqual(ledger, read_shared_ledger(self.path))
                self.assertEqual(ledger["version"], 1)
                self.assertEqual(ledger["satellite_cash_usd"], cash)
                self.assertEqual(ledger["skim_hwm_usd"], hwm)
                self.assertEqual(datetime.fromisoformat(ledger["updated_utc"]).utcoffset(), timedelta(0))
                self.assertFalse(self.path.with_suffix(".json.tmp").exists())

    def test_deposit_splits_cash_and_raises_high_water_mark(self):
        init_shared_ledger(self.path, 2500, 74)
        deposit = record_shared_deposit(self.path, Decimal("1000"))
        self.assertEqual(deposit["sat_added_usd"], 200)
        self.assertEqual(deposit["us_added_usd"], 800)
        self.assertEqual(deposit["satellite_cash_usd"], 626)
        self.assertEqual(deposit["skim_hwm_usd"], 700)
        self.assertEqual(read_shared_ledger(self.path)["total_deposits_usd"], 1000)
        self.assertIsNone(apply_auto_skim_to_ledger(self.path, 700)[1])

    def test_fill_is_idempotent_for_buy_and_sell_and_never_negative(self):
        init_shared_ledger(self.path, 2500, 74)
        for cid, side, net, expected in [("buy", "BUY", "400.12", 25.88), ("sell", "SELL", "74.12", 100), ("buy2", "BUY", "200", 0)]:
            with self.subTest(cid=cid):
                ledger, applied = apply_satellite_fill(self.path, cid, side, Decimal(net))
                self.assertTrue(applied)
                self.assertEqual(ledger["satellite_cash_usd"], expected)
                data = self.path.read_bytes()
                self.assertEqual(apply_satellite_fill(self.path, cid, side, Decimal(net)), (ledger, False))
                self.assertEqual(self.path.read_bytes(), data)
        self.assertEqual(read_shared_ledger(self.path)["applied_cids"], ["buy", "sell", "buy2"])

    def test_fill_history_keeps_the_latest_500_ids(self):
        ledger = init_shared_ledger(self.path, 2500, 74)
        ledger["applied_cids"] = [f"fill-{i}" for i in range(500)]
        self.path.write_text(json.dumps(ledger))
        updated, applied = apply_satellite_fill(self.path, "fill-500", "SELL", "1")
        self.assertTrue(applied)
        self.assertEqual(updated["applied_cids"], [f"fill-{i}" for i in range(1, 501)])
        self.assertFalse(apply_satellite_fill(self.path, "fill-1", "SELL", "1")[1])

    def test_skim_exact_trigger_caps_cash_and_hwm_never_falls(self):
        before = init_shared_ledger(self.path, 2500, 74)
        self.assertEqual(apply_auto_skim_to_ledger(self.path, "649.99"), (before, None))
        skimmed, event = apply_auto_skim_to_ledger(self.path, 650)
        self.assertEqual(event["actual_skim_usd"], 75)
        self.assertEqual(skimmed["satellite_cash_usd"], 351)
        self.assertEqual(skimmed["skim_hwm_usd"], 575)
        self.assertEqual(apply_auto_skim_to_ledger(self.path, 510), (skimmed, None))
        apply_satellite_fill(self.path, "cash-use", "BUY", 347)
        data = self.path.read_bytes()
        self.assertIsNone(apply_auto_skim_to_ledger(self.path, 1000)[1])
        self.assertEqual(self.path.read_bytes(), data)
        apply_satellite_fill(self.path, "more-cash", "SELL", 1)
        skimmed, event = apply_auto_skim_to_ledger(self.path, 1000)
        self.assertEqual(event["actual_skim_usd"], 5)
        self.assertEqual(skimmed["satellite_cash_usd"], 0)
        self.assertEqual(skimmed["skim_hwm_usd"], 995)
        self.assertEqual(skimmed["skim_total_usd"], 80)
        self.assertEqual(skimmed["skim_count"], 2)

    def test_get_reserve_fails_closed_on_missing_or_bad_schema(self):
        self.assertEqual(get_satellite_reserved_cash(None), Decimal("0"))
        self.assertIsNone(read_shared_ledger(self.path))
        with self.assertRaises(FileNotFoundError):
            get_satellite_reserved_cash(self.path)
        self.path.write_text("invalid JSON")
        with self.assertRaises(ValueError):
            get_satellite_reserved_cash(self.path)
        ledger = init_shared_ledger(self.path, 2500, 74)
        for value in (-1, float("nan"), float("inf"), True, "426", None):
            with self.subTest(value=value):
                self.path.write_text(json.dumps({**ledger, "satellite_cash_usd": value}))
                with self.assertRaises(ValueError):
                    get_satellite_reserved_cash(self.path)
        del ledger["satellite_cash_usd"]
        self.path.write_text(json.dumps(ledger))
        with self.assertRaises(ValueError):
            get_satellite_reserved_cash(self.path)

    def test_invalid_numeric_inputs_do_not_write(self):
        for kwargs in ({"allocation_pct": 0}, {"allocation_pct": 1}, {"skim_trigger_pct": -1}, {"skim_fraction": 1.1}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                init_shared_ledger(self.path, 2500, 74, **kwargs)
        self.assertFalse(self.path.exists())
        init_shared_ledger(self.path, 2500, 74)
        data = self.path.read_bytes()
        for operation, args in (
            (record_shared_deposit, (0,)), (record_shared_deposit, (float("inf"),)),
            (apply_satellite_fill, ("cid", "SELL", -1)), (apply_satellite_fill, ("cid", "HOLD", 1)),
            (apply_auto_skim_to_ledger, (float("nan"),)),
        ):
            with self.subTest(operation=operation.__name__, args=args), self.assertRaises(ValueError):
                operation(self.path, *args)
        self.assertEqual(self.path.read_bytes(), data)

    @patch.object(st, "_load_dotenv_file")
    def test_setting_resolves_relative_and_absolute_paths(self, _):
        with patch.dict("os.environ", {}, clear=True):
            self.assertIsNone(st.load_runtime_settings().shared_ledger_path)
        with patch.dict("os.environ", {"SHARED_LEDGER_FILE": "shared_cash_ledger.json"}, clear=True):
            self.assertEqual(st.load_runtime_settings().shared_ledger_path, SHARED_LEDGER_FILE)
        with patch.dict("os.environ", {"SHARED_LEDGER_FILE": str(self.path)}, clear=True):
            self.assertEqual(st.load_runtime_settings().shared_ledger_path, self.path)


class TestEquitySharedReserve(fixtures.EquityTestCase):
    def setUp(self):
        super().setUp()
        self.ledger_path = self.context.state_file.with_name("shared_cash_ledger.json")
        self.settings = fixtures.settings(shared_ledger_file=str(self.ledger_path))

    def run_signal(self, settings):
        self.client.get_trading_usdc_balance.return_value = {"free": Decimal("200"), "total": Decimal("200")}
        self.client.get_simple_earn_usdc_position.return_value = {"total_amount": Decimal("800")}
        self.client.get_simple_earn_positions.return_value = {}
        self.client.get_spot_asset_balances.return_value = {}
        self.client.get_funding_asset_balances.return_value = {}
        self.client.reconstruct_equity_positions_detailed.return_value = {}
        data = pd.DataFrame(
            {"open": 110.0, "close": 110.0, "ma_long": 100.0, "atr": 2.0, "vol": 0.01},
            index=pd.DatetimeIndex(["2026-11-20", "2026-11-27"]),
        )
        with patch.object(signal_job, "load_us_etf_strict", return_value=data), patch.object(signal_job, "_prepare_indicators", return_value=data):
            signal_job.run_signal_mode(settings, False, "signal-shared", context=self.context)
        return json.loads(self.context.pending_plan_file.read_text())

    def test_signal_excludes_reserve_and_preserves_unconfigured_plan(self):
        init_shared_ledger(self.ledger_path, 2500, 74)
        plan = self.run_signal(self.settings)
        self.assertTrue(plan["signal_valid_for_live"])
        self.assertEqual(plan["valuation_snapshot"]["cash_usd"], 574)
        self.assertEqual(plan["valuation_snapshot"]["total_equity_usd"], 574)
        self.assertEqual(plan["valuation_snapshot"]["satellite_reserved_cash_usd"], 426)
        self.assertTrue(all(intent["target_usd"] == 143.50 for intent in plan["intents"]))
        self.assertIn("satellite_reserved_cash_usd", self.context.send_webhook.call_args.kwargs["body"])
        legacy = self.run_signal(fixtures.settings())
        self.assertEqual(legacy["valuation_snapshot"]["cash_usd"], 1000)
        self.assertNotIn("satellite_reserved_cash_usd", legacy["valuation_snapshot"])
        self.assertTrue(all(intent["target_usd"] == 250 for intent in legacy["intents"]))

    def test_signal_with_missing_ledger_is_degraded(self):
        plan = self.run_signal(self.settings)
        self.assertFalse(plan["signal_valid_for_live"])
        self.assertTrue(plan["degraded"])
        self.assertIn("尚未初始化", plan["account_sync_error"])
        self.assertEqual(self.context.send_webhook.call_args.kwargs["template"], "orange")

    def write_plan(self, *intents, **overrides):
        plan = {
            "plan_id": "plan_20261127", "signal_date": "2026-11-27", "signal_valid_for_live": True,
            "intents": list(intents), **overrides,
        }
        self.context.pending_plan_file.write_text(json.dumps(plan))

    @staticmethod
    def buy(symbol="SPY", weight=0.25):
        return {
            "intent_key": f"BUY:{symbol}:NEW_ENTRY", "symbol": symbol, "name": symbol,
            "side": "BUY", "action_type": "NEW_ENTRY", "reason": "test", "target_weight": weight,
        }

    def execute(self, client, **overrides):
        self.context.client_factory.return_value = client
        execute_job.run_execute_mode(replace(self.settings, **overrides), True, False, "execute-shared", context=self.context)

    @staticmethod
    def bought_usd(client):
        return sum(Decimal(order["price"]) * Decimal(order["qty"]) for order in client.placed_orders if order["side"] == "BUY")

    def test_execute_uses_net_equity_when_cash_is_not_the_binding_limit(self):
        init_shared_ledger(self.ledger_path, 2500, 74)
        self.write_plan(self.buy())
        client = FakeBinanceClient(cash_usdc="1000")
        self.execute(client, auto_earn_idle_usdc=False)
        self.assertEqual(len(client.placed_orders), 1)
        self.assertLessEqual(self.bought_usd(client), Decimal("143.50"))
        self.assertGreater(self.bought_usd(client), Decimal("143.44"))

    def test_execute_caps_cumulative_buys_and_redeems_only_us_shortfall(self):
        init_shared_ledger(self.ledger_path, 2500, 74)
        self.write_plan(self.buy(weight=0.5), self.buy("SMH", 0.5))
        client = FakeBinanceClient(cash_usdc="200", earn_usdc="800", holdings={"GLD": "2"})
        self.execute(client, earn_min_subscribe_usd=1)
        self.assertEqual(len(client.placed_orders), 2)
        self.assertEqual(client.earn_redeems, [{"product_id": "USDC001", "amount": Decimal("374"), "redeem_all": False}])
        self.assertGreater(self.bought_usd(client), Decimal("571.05"))
        self.assertLessEqual(self.bought_usd(client), Decimal("574") * Decimal("0.995"))
        self.assertGreaterEqual(client.cash + client.earn, Decimal("426"))
        self.assertGreaterEqual(client.earn, Decimal("426"))
        self.assertEqual(client.earn_subscribes[0]["product_id"], "USDC001")

    def test_execute_offsets_usdc_reserve_only_by_other_whitelist_cash(self):
        init_shared_ledger(self.ledger_path, 2500, 74)
        self.write_plan(self.buy(weight=1))
        client = FakeBinanceClient(cash_usdc="200", earn_usdc="800", holdings={"GLD": "2"})
        client.get_simple_earn_positions = Mock(return_value={"USDT": {"total_amount": Decimal("200")}})
        self.execute(client)
        self.assertEqual(client.earn_redeems[0]["amount"], Decimal("574"))
        self.assertFalse(client.earn_redeems[0]["redeem_all"])
        self.assertLessEqual(self.bought_usd(client), Decimal("774") * Decimal("0.995"))
        self.assertGreaterEqual(client.cash + client.earn + Decimal("200"), Decimal("426"))

    def test_execute_does_not_redeem_all_when_reserve_is_close_to_zero(self):
        init_shared_ledger(self.ledger_path, Decimal("0.125"), 0)
        self.write_plan(self.buy(weight=1))
        client = FakeBinanceClient(cash_usdc="0", earn_usdc="1000", holdings={"GLD": "2"})
        self.execute(client)
        self.assertEqual(client.earn_redeems[0]["amount"], Decimal("999.97"))
        self.assertFalse(client.earn_redeems[0]["redeem_all"])
        self.assertGreaterEqual(client.earn, Decimal("0.025"))

    def test_execute_does_not_spend_locked_cash_and_still_parks_idle_spot(self):
        init_shared_ledger(self.ledger_path, 2500, 74)
        self.write_plan(self.buy(weight=1))
        client = FakeBinanceClient(cash_usdc="125", locked_usdc="900", earn_usdc="200")
        self.execute(client)
        self.assertFalse(client.earn_redeems)
        self.assertFalse(client.placed_orders)
        self.assertEqual(client.earn_subscribes, [{"product_id": "USDC001", "amount": Decimal("125")}])

    def test_execute_missing_ledger_blocks_orders_and_alerts(self):
        self.write_plan(self.buy())
        client = FakeBinanceClient(cash_usdc="0", earn_usdc="1000")
        self.execute(client)
        self.assertFalse(client.placed_orders)
        self.assertFalse(client.earn_redeems)
        self.assertEqual(self.context.send_webhook.call_args.kwargs["template"], "red")
        self.assertIn("尚未初始化", self.context.send_webhook.call_args.args[2])

    def test_execute_resync_error_after_sale_blocks_buys_and_alerts(self):
        self.write_plan({"side": "SELL", "symbol": "GLD", "intent_key": "SELL:GLD:EXIT", "reason": "test"}, self.buy())
        client = FakeBinanceClient(cash_usdc="0", earn_usdc="1000", holdings={"GLD": "2"})
        with patch.object(execute_job, "get_satellite_reserved_cash", side_effect=[Decimal("426"), ValueError("账本损坏")]) as reserve:
            self.execute(client)
        self.assertEqual(reserve.call_count, 2)
        self.assertEqual([order["side"] for order in client.placed_orders], ["SELL"])
        self.assertFalse(client.earn_redeems)
        self.assertEqual(self.context.send_webhook.call_args.kwargs["template"], "red")

    def test_prepare_cash_uses_net_equity_for_dynamic_rebalance(self):
        init_shared_ledger(self.ledger_path, 2500, 74)
        self.write_plan(
            valuation_snapshot={"satellite_reserved_cash_usd": 426, "total_equity_usd": 648},
            is_first_friday_of_month=True, desired_active_symbols=["SPY"],
            target_weights_if_active={"SPY": 0.5}, ref_closes={"SPY": 37},
        )
        client = FakeBinanceClient(holdings={"SPY": "2"})
        need = compute_required_usdc_from_plan(client, {"total_idle": 1000}, self.settings,
                                               self.clock.now.return_value, self.context.pending_plan_file, self.context.state_file)
        self.assertEqual(need, (253.75, None))

    def test_prepare_cash_returns_zero_without_buy_and_caps_buffer(self):
        init_shared_ledger(self.ledger_path, Decimal("2130.015"), 0)
        val = {"satellite_reserved_cash_usd": 426.003, "total_equity_usd": 574}
        for intents, need in [((), 0), ((self.buy(),), 145.65), ((self.buy(weight=1),), 573.99)]:
            with self.subTest(intents=intents):
                self.write_plan(*intents, valuation_snapshot=val)
                self.assertEqual(compute_required_usdc_from_plan(
                    self.client, {"total_idle": 1000}, self.settings, self.clock.now.return_value,
                    self.context.pending_plan_file, self.context.state_file,
                ), (need, None))
