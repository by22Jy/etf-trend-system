"""Earn 纯规划及共享持久化、钱包、计划契约回归；无网络和真实资金操作。"""

from __future__ import annotations

import csv
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

LIVE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(LIVE_DIR))
sys.path.insert(0, str(LIVE_DIR.parent))

import earn_optimizer as eo
from common import plan_contract, store, wallet
from earn import jobs, planner, spot_router
from test_earn_optimizer import FakeEarnClient, _cfg, _sample_products


class TestEarnPlanner(unittest.TestCase):
    def test_tiers_fill_gaps_clip_overlaps_and_ignore_invalid_ranges(self):
        product = {"asset": "u", "base_apr": 0.01, "tiers": {
            "200-400U": "0.08", "100-300U": "0.04", "bad": "0.9",
            "20-10U": "0.8", "0-50U": "-0.01",
        }}
        segments = planner.parse_product_segments(product)
        self.assertEqual([(s.lo, s.hi) for s in segments],
                         [(0, 100), (100, 300), (300, 400), (400, float("inf"))])
        self.assertEqual([s.effective_apr for s in segments], [0.01, 0.05, 0.09, 0.01])
        self.assertTrue(all(s.asset == "U" and s.product_id == "U001" for s in segments))
        self.assertEqual(segments[-1].capacity, float("inf"))

    def test_marginal_rates_use_opposite_sides_of_tier_boundary(self):
        product = _sample_products()["USDC"]
        self.assertEqual(planner.marginal_add_segment(product, 500), (float("inf"), 0.0188))
        capacity, apr = planner.marginal_withdraw_segment(product, 500)
        self.assertEqual(capacity, 500)
        self.assertAlmostEqual(apr, 0.0488)
        self.assertEqual(planner.marginal_withdraw_segment(product, 0), (0, 0))
        self.assertEqual(planner.marginal_add_segment(None, 10), (float("inf"), 0))
        self.assertEqual(planner.marginal_withdraw_segment(None, 10), (10, 0))

    def test_allocation_respects_caps_and_preserves_locked_holdings(self):
        cfg = _cfg(earn_coin_caps={"USDC": 1.0, "USD1": 0.25, "U": 0.35})
        allocation = planner.compute_optimal_earn_allocation(
            1000, ("USDC", "USD1", "U"), _sample_products(),
            {"USDC": 1.0, "USD1": 1.0, "U": 0.94}, cfg,
            existing_locked_usd={"U": 400}, total_portfolio_idle_for_cap=1000,
        )
        self.assertEqual(allocation, {"USDC": 350, "USD1": 250, "U": 400})

    def test_unavailable_products_leave_remaining_allocation_in_usdc(self):
        products = _sample_products()
        products["USD1"]["is_sold_out"] = True
        products["USDT"]["can_purchase"] = False
        allocation = planner.compute_optimal_earn_allocation(
            1000, ("USDC", "USD1", "USDT", "U"), products, {"U": None}, _cfg(),
        )
        self.assertEqual(allocation, {"USDC": 1000, "USD1": 0, "USDT": 0, "U": 0})
        self.assertEqual(planner.compute_optimal_earn_allocation(
            0, ("USDC",), {}, {}, _cfg()), {"USDC": 0})

    def test_equal_apr_prefers_usdc(self):
        products = {a: {"asset": a, "base_apr": 0.03, "can_purchase": True}
                    for a in ("U", "USDC")}
        self.assertEqual(planner.compute_optimal_earn_allocation(
            100, ("U", "USDC"), products, {"U": 1.0}, _cfg()), {"U": 0, "USDC": 100})

    def test_rebalance_blocks_depeg_and_small_moves(self):
        products = _sample_products()
        for current, target, pegs, expected_warnings in (
            ({"USD1": 1000, "USDC": 0}, {"USD1": 0, "USDC": 1000}, {"USD1": 0.94}, 1),
            ({"USD1": 0, "USDC": 1000}, {"USD1": 1000, "USDC": 0}, {"USD1": None}, 1),
            ({"USD1": 0, "USDC": 50}, {"USD1": 50, "USDC": 0}, {"USD1": 1.0}, 0),
        ):
            with self.subTest(current=current, pegs=pegs):
                moves, warnings = planner.plan_rebalance_moves(current, target, products, pegs, _cfg())
                self.assertEqual(moves, [])
                self.assertEqual(len(warnings), expected_warnings)

    def test_cash_drain_preserves_depegged_holdings(self):
        drain, alerts = planner.plan_cash_drain_order(
            1000, _sample_products(), {"USDC": 50, "USD1": 1000},
            {"USDC": 1.0, "USD1": 0.94}, _cfg(),
        )
        self.assertEqual([(asset, amount) for asset, amount, _ in drain], [("USDC", 50)])
        self.assertEqual(len(alerts), 1)

    def test_weighted_apr_integrates_gap_bonus_and_base_tail(self):
        product = {"asset": "U", "base_apr": 0.01, "tiers": {"500-2000U": "0.09"}}
        for amount, expected in ((250, 0.01), (1000, 0.055), (2500, 0.064)):
            with self.subTest(amount=amount):
                self.assertAlmostEqual(planner.compute_weighted_earn_apr(product, amount), expected)
        self.assertEqual(planner.compute_weighted_earn_apr(None, 100), 0)
        self.assertEqual(planner.compute_weighted_earn_apr(product, 0), 0)


class TestEarnSharedHelpers(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.plan_path = self.tmp / "pending_plan.json"
        self.state_path = self.tmp / "state.json"
        self.now = datetime(2026, 11, 30, 9, 15, tzinfo=ZoneInfo("America/New_York"))

    def test_json_atomic_write_default_and_corruption(self):
        path = self.tmp / "nested" / "state.json"
        default = {"ready": True}
        self.assertEqual(store.read_json_safe(path, default), default)
        self.assertIsNot(store.read_json_safe(path, default), default)
        store.atomic_write_json(path, {"status": "已完成"})
        self.assertEqual(store.read_json_safe(path), {"status": "已完成"})
        self.assertFalse(path.with_suffix(".json.tmp").exists())
        with patch.object(store.os, "replace", side_effect=OSError("replace failed")):
            with self.assertRaises(OSError):
                store.atomic_write_json(path, {"status": "new"})
        self.assertEqual(store.read_json_safe(path), {"status": "已完成"})
        path.write_text("{bad json", encoding="utf-8")
        with self.assertRaises(json.JSONDecodeError):
            store.read_json_safe(path)

    def test_csv_appends_one_header(self):
        path = self.tmp / "logs" / "audit.csv"
        for action in ("START", "DONE"):
            store.append_csv_row(path, ["action"], {"action": action})
        with path.open(encoding="utf-8-sig", newline="") as handle:
            self.assertEqual(list(csv.reader(handle)), [["action"], ["START"], ["DONE"]])

    def test_account_lock_excludes_overlap_and_releases_after_error(self):
        path = self.tmp / "account.lock"
        with self.assertRaisesRegex(ValueError, "body failed"):
            with store.acquire_account_lock(path, owner_label="earn-test"):
                with self.assertRaises(RuntimeError):
                    with store.acquire_account_lock(path):
                        self.fail("overlapping lock acquired")
                raise ValueError("body failed")
        with store.acquire_account_lock(path):
            self.assertTrue(path.exists())

    def test_wait_for_balance_retries_and_times_out_without_fabricating_funds(self):
        fetch = Mock(side_effect=[Decimal("0"), Decimal("10")])
        sleep = Mock()
        self.assertEqual(wallet.wait_for_balance(fetch, Decimal("10"), sleep_fn=sleep), Decimal("10"))
        sleep.assert_called_once_with(2.0)
        fetch = Mock(return_value=Decimal("3"))
        with patch.object(wallet.time, "time", side_effect=[0, 0.5, 2]):
            self.assertEqual(wallet.wait_for_balance(fetch, Decimal("10"), timeout_sec=2,
                                                     sleep_fn=sleep), Decimal("3"))
        self.assertEqual(fetch.call_count, 2)

    def test_wallet_cash_and_snapshot_do_not_double_count_main_or_card(self):
        client = FakeEarnClient(spot={"USDC": 200, "USD1": 7}, fund={"USDC": 100, "USD1": 11},
                                earn={"USDC": 50, "USD1": 3})
        client.get_spot_usdc_balance = lambda: client.get_spot_asset_balances(["USDC"])["USDC"]
        for mode in ("MAIN", "CARD"):
            cfg = _cfg(wallet_type=mode, earn_whitelist=("USDC", "USD1"))
            with self.subTest(wallet=mode):
                trading = wallet.get_trading_usdc(client, cfg)["free"]
                other = wallet.get_other_whitelist_cash(client, cfg)
                self.assertEqual(trading + other + Decimal("50"), Decimal("371"))
                pegs = Mock(return_value=({"USDC": 1, "USD1": 1}, {}))
                snapshot = wallet.load_idle_snapshot(client, cfg, pegs)
                self.assertEqual(snapshot["total_idle"], 371)
                self.assertEqual(snapshot["total_by_asset"], {"USDC": 350, "USD1": 21})
                pegs.assert_called_once_with(client, cfg.earn_whitelist)
        direct = SimpleNamespace(get_trading_usdc_balance=Mock(return_value={"free": Decimal("25")}))
        self.assertEqual(wallet.get_trading_usdc(direct, _cfg())["free"], Decimal("25"))
        direct.get_trading_usdc_balance.assert_called_once_with("CARD")

    def write_plan(self, **overrides):
        plan = {"plan_id": "p1", "signal_date": "2026-11-27", "signal_valid_for_live": True,
                "intents": [{"side": "BUY", "symbol": "SPY", "target_usd": 1000}]}
        plan.update(overrides)
        store.atomic_write_json(self.plan_path, plan)

    def required(self, client=None):
        return plan_contract.compute_required_usdc_from_plan(
            client or FakeEarnClient(), {"total_idle": 2000}, _cfg(), self.now,
            pending_plan_file=self.plan_path, state_file=self.state_path,
        )

    def test_plan_missing_invalid_stale_future_and_completed_are_skipped(self):
        self.assertEqual(self.required(), (0, "未找到 pending_plan.json"))
        for overrides in ({"degraded": True}, {"signal_valid_for_live": False},
                          {"signal_date": "2026-11-25"}, {"signal_date": "2026-12-01"}):
            with self.subTest(overrides=overrides):
                self.write_plan(**overrides)
                required, reason = self.required()
                self.assertEqual(required, 0)
                self.assertTrue(reason)
        self.write_plan()
        store.atomic_write_json(self.state_path, {"executed_weeks": {"2026-W49": {"status": "COMPLETED"}}})
        self.assertIn("COMPLETED", self.required()[1])

    def test_plan_subtracts_partial_fills_and_skips_done_intents(self):
        self.write_plan(intents=[
            {"side": "BUY", "symbol": "SPY", "target_usd": 1000},
            {"side": "BUY", "symbol": "GLD", "target_weight": 0.5},
            {"side": "BUY", "symbol": "SMH", "target_usd": 1000},
            {"side": "SELL", "symbol": "SCHD", "target_usd": 900},
        ])
        store.atomic_write_json(self.state_path, {"plan_executions": {"p1": {
            "BUY:SPY:NEW_ENTRY": {"status": "DONE"},
            "BUY:GLD:NEW_ENTRY": {"status": "PARTIAL", "cum_notional_usd": 200},
            "BUY:SMH:NEW_ENTRY": {"status": "PARTIAL", "cum_notional_usd": 1100},
        }}})
        self.assertEqual(self.required(), (812, None))

    def test_first_friday_rebalance_and_holdings_failure(self):
        self.write_plan(intents=[], is_first_friday_of_month=True, desired_active_symbols=["SPY"],
                        target_weights_if_active={"SPY": 0.5}, ref_closes={"SPY": 500})
        client = FakeEarnClient(stocks={"SPY": "0.2"})
        self.assertEqual(self.required(client), (964.25, None))
        store.atomic_write_json(self.state_path, {"plan_executions": {"p1": {
            "BUY:SPY:REBALANCE_ADD": {"status": "DONE"},
        }}})
        self.assertEqual(self.required(client), (0, None))
        client.fail_holdings = True
        with self.assertRaisesRegex(RuntimeError, "REBALANCE_ADD"):
            self.required(client)

    def test_facade_forwards_runtime_paths_clock_and_restores_modules(self):
        state_path = self.tmp / "earn_state.json"
        clock = Mock()
        clock.time.side_effect = [0, 0.5, 2]
        original_router_path, original_wallet_time = spot_router.EARN_STATE_FILE, wallet.time
        with patch.object(eo, "EARN_STATE_FILE", state_path), patch.object(eo, "datetime") as dates:
            dates.now.return_value = self.now
            eo._save_earn_state({"pending_spot_orders": {}})
            self.assertEqual(eo._load_earn_state()["updated_at"], "2026-11-30 09:15:00")
        with patch.object(eo, "time", clock):
            self.assertEqual(eo._wait_for_balance(lambda: Decimal("3"), Decimal("10"), timeout_sec=2), Decimal("3"))
        clock.sleep.assert_called_once_with(2.0)
        self.assertIs(wallet.time, original_wallet_time)
        self.assertEqual(spot_router.EARN_STATE_FILE, original_router_path)
        self.assertIs(jobs.datetime, datetime)
        self.assertIs(spot_router.datetime, datetime)

    def test_noop_report_retains_holding_and_weighted_apr(self):
        client = FakeEarnClient(earn={"USDC": 600})
        with patch.object(eo, "EARN_STATE_FILE", self.tmp / "earn_state.json"), \
                patch.object(eo, "BinanceStocksClient", return_value=client), \
                patch.object(eo, "send_webhook") as webhook, redirect_stdout(io.StringIO()):
            eo.run_optimize_mode(_cfg(wallet_type="MAIN", earn_whitelist=("USDC",)),
                                 is_live=True, status_only=False, run_id="noop")
        self.assertIn("USDC001: **$600.00** @ 4.38%", webhook.call_args.kwargs["body"])
        self.assertIn("本次无操作", webhook.call_args.kwargs["body"])
        self.assertEqual(client.subscribes + client.redeems + client.spot_orders, [])


if __name__ == "__main__":
    unittest.main()
