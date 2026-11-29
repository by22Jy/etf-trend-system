"""Offline regression tests for the extracted equity modules."""

from __future__ import annotations

import contextlib
import csv
import io
import json
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np
import pandas as pd

LIVE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(LIVE_DIR))
sys.path.insert(0, str(LIVE_DIR.parent))

from binance_client import BinanceAPIError
from common.store import ET_TZ
from equity import EquityContext, market_hours as mh, reconciler as rec, signal_job as sj
from settings import RuntimeSettings, get_pool_symbols


def settings(**overrides):
    return replace(RuntimeSettings(
        api_key="offline-test", api_secret="offline-test", base_url="https://example.invalid",
        proxy_url="", webhook_url="", wallet_type="MAIN", max_order_usd=1000,
        max_total_order_usd=4000, sim_init_cash_usd=5000,
    ), **overrides)


class TestMarketHours(unittest.TestCase):
    def test_holidays_and_new_year_observance(self):
        expected = {
            date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 4, 3),
            date(2026, 5, 25), date(2026, 6, 19), date(2026, 7, 3), date(2026, 9, 7),
            date(2026, 11, 26), date(2026, 12, 25),
        }
        self.assertEqual(mh.get_nyse_holidays(2026), expected)
        self.assertTrue(mh.is_nyse_trading_day(date(2027, 12, 31)))
        self.assertFalse(mh.is_nyse_trading_day(date(2023, 1, 2)))
        self.assertFalse(mh.is_nyse_trading_day(date(2026, 11, 28)))
        self.assertTrue(mh.is_nyse_trading_day(date(2026, 11, 27)))

    def test_session_boundaries_holiday_deferral_and_tuesday_resume(self):
        for stamp, resume, expected in [
            ("2026-11-30 09:34", False, False), ("2026-11-30 09:35", False, True),
            ("2026-11-30 11:00", False, True), ("2026-11-30 11:01", False, False),
            ("2026-12-01 09:40", False, False), ("2026-12-01 09:40", True, True),
            ("2026-12-02 09:40", True, False), ("2026-09-07 09:40", False, False),
            ("2026-09-08 09:40", False, True),
        ]:
            with self.subTest(stamp=stamp, resume=resume):
                now = datetime.fromisoformat(stamp).replace(tzinfo=ET_TZ)
                self.assertEqual(mh.check_us_rth_session(now, resume)[0], expected)
        self.assertIs(mh.check_us_rth_session, mh.check_rth_window)
        self.assertEqual(mh.get_et_week_key(date(2027, 1, 1)), "2026-W53")

    def test_cooldown_counts_trading_days_and_legacy_execution_date(self):
        start, end = date(2026, 11, 20), date(2026, 11, 27)
        self.assertEqual(mh._count_nyse_trading_days_between(start, end), 4)
        self.assertEqual(mh._count_nyse_trading_days_between(end, start), 0)
        self.assertEqual(mh._is_symbol_in_cooldown({"last_stop_signal_date": str(start)}, end), (True, 6))
        self.assertEqual(mh._is_symbol_in_cooldown({"last_stop_date": str(start)}, end), (True, 5))
        index = pd.DatetimeIndex(["2026-11-20", "2026-11-23", "2026-11-24", "2026-11-25", "2026-11-27"])
        self.assertEqual(mh._is_symbol_in_cooldown({"last_stop_signal_date": str(start)}, end, index), (True, 6))
        self.assertEqual(mh._is_symbol_in_cooldown({}, end), (False, 0))


class EquityTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.clock = Mock(wraps=datetime)
        self.clock.now.return_value = datetime(2026, 11, 30, 9, 40, tzinfo=ET_TZ)
        self.client = Mock()
        self.context = EquityContext(
            state_file=root / "state.json", pending_plan_file=root / "plan.json",
            audit_log_file=root / "audit.csv", logs_dir=root,
            clock=self.clock, client_factory=Mock(return_value=self.client), send_webhook=Mock(),
        )
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))


class TestReconciler(EquityTestCase):
    def pending(self, **overrides):
        state = rec.load_or_init_state(settings(), context=self.context)
        record = {
            "symbol": "SPY", "side": "SELL", "status": "PENDING_RECONCILE",
            "client_order_id": "test-cid", "order_id": "test-oid", "requested_qty": "1",
            "filled_qty": "0", "limit_price": "100", "is_stop_loss": True,
        }
        record.update(overrides)
        state["positions"]["SPY"]["shares"] = "2"
        state["plan_executions"] = {"plan_20261120": {"intent": record}}
        self.client.get_order_detail.return_value = {
            "orderId": "test-oid", "status": "FILLED", "filledQty": "1", "avgFilledPrice": "100",
        }
        self.client.reconstruct_equity_holdings.return_value = {}
        return state, record

    def reconcile(self, state, context=None):
        return rec.reconcile_all_pending_orders(
            self.client, state, self.clock.now.return_value, "test-run", "execute:LIVE", [],
            context=context or self.context,
        )

    def test_state_migration_and_explicit_paths_are_isolated(self):
        self.context.state_file.write_text(json.dumps({"positions": {"SPY": {"shares": "2"}}}))
        state = rec.load_or_init_state(settings(), context=self.context)
        self.assertEqual(set(state["positions"]), set(get_pool_symbols()))
        self.assertEqual(state["positions"]["SPY"]["shares"], "2")
        self.assertIsNone(state["positions"]["SPY"]["last_stop_signal_date"])
        self.assertEqual(state["plan_executions"], {})
        other = self.context.state_file.with_name("other.json")
        rec.save_state(state, other, context=self.context)
        self.assertEqual(json.loads(other.read_text())["sim_cash_usd"], 5000)
        self.assertNotIn("updated_at", json.loads(self.context.state_file.read_text()))
        self.assertFalse(other.with_suffix(".json.tmp").exists())

    def test_audit_header_and_appended_rows_are_unchanged(self):
        for run in ["first", "second"]:
            rec.append_audit(run, "execute:LIVE", "TEST", "OK", "审计", context=self.context)
        with self.context.audit_log_file.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            rows = list(reader)
            self.assertEqual(reader.fieldnames, rec.AUDIT_HEADERS)
        self.assertEqual([row["run_id"] for row in rows], ["first", "second"])
        self.assertEqual(rows[0]["time_et"], "2026-11-30 09:40:00")
        self.assertEqual(rows[0]["quantity"], "-")
        self.assertEqual(rows[0]["detail"], "审计")

    def test_atomic_stop_cooldown_survives_audit_failure(self):
        state, record = self.pending(cum_notional_usd=50)
        context = replace(self.context, audit_writer=Mock(side_effect=OSError("disk full")))
        with self.assertRaisesRegex(OSError, "disk full"):
            self.reconcile(state, context)
        saved = json.loads(self.context.state_file.read_text())
        self.assertEqual(saved["positions"]["SPY"]["shares"], "0")
        self.assertEqual(saved["positions"]["SPY"]["last_stop_signal_date"], "2026-11-20")
        self.assertEqual(saved["positions"]["SPY"]["last_stop_date"], "2026-11-30")
        self.assertEqual(record["status"], "DONE")
        self.assertEqual(record["cum_notional_usd"], 150)
        self.assertTrue(self.reconcile(saved))
        self.client.get_order_detail.assert_called_once_with(order_id="test-oid", client_order_id=None)

    def test_authoritative_holdings_failure_keeps_order_pending(self):
        state, record = self.pending()
        self.client.reconstruct_equity_holdings.side_effect = RuntimeError("sync failed")
        self.assertFalse(self.reconcile(state))
        self.assertEqual(record["status"], "PENDING_RECONCILE")
        self.assertIsNone(state["positions"]["SPY"]["last_stop_signal_date"])
        self.assertEqual(json.loads(self.context.state_file.read_text())["positions"]["SPY"]["shares"], "2")

    def test_not_found_is_retryable_but_network_failure_is_not(self):
        state, record = self.pending(order_id=None)
        self.client.get_order_detail.side_effect = ConnectionError("offline")
        self.assertFalse(self.reconcile(state))
        self.assertEqual(record["status"], "PENDING_RECONCILE")
        self.client.get_order_detail.side_effect = BinanceAPIError(400, -2013, "not found", "/detail")
        self.assertTrue(self.reconcile(state))
        self.assertEqual(record["status"], "NOT_FOUND_SAFE_RETRY")
        self.client.get_order_detail.assert_called_with(order_id=None, client_order_id="test-cid")
        self.client.reconstruct_equity_holdings.assert_not_called()

    def test_zero_partial_and_constrained_fills(self):
        for filled, exchange_status, constraints, expected in [
            ("0", "CANCELED", {}, "FAILED_ZERO_FILL"),
            ("0.1", "CANCELED", {}, "PARTIAL_DONE"),
            ("0.99", "CANCELED", {}, "DONE"),
            ("1", "FILLED", {"was_cash_starved": True}, "PARTIAL_DONE"),
            ("1", "FILLED", {"was_qty_capped": True}, "PARTIAL_DONE"),
        ]:
            with self.subTest(filled=filled, constraints=constraints):
                state, record = self.pending(**constraints)
                self.client.get_order_detail.return_value.update(status=exchange_status, filledQty=filled)
                self.assertTrue(self.reconcile(state))
                self.assertEqual(record["status"], expected)

    def test_nonterminal_cancel_must_confirm_terminal_status(self):
        state, record = self.pending()
        self.client.get_order_detail.return_value["status"] = "NEW"
        with patch.object(rec, "_poll_until_terminal", return_value={"status": "NEW"}):
            self.assertFalse(self.reconcile(state))
        self.client.cancel_order.assert_called_once_with("test-oid")
        self.assertEqual(record["status"], "PENDING_RECONCILE")
        self.client.reconstruct_equity_holdings.assert_not_called()


class TestSignalJob(EquityTestCase):
    def setUp(self):
        super().setUp()
        self.clock.now.return_value = datetime(2026, 11, 27, 17, tzinfo=ET_TZ)
        self.data = {
            symbol: pd.DataFrame({
                "open": 110.0, "high": 111.0, "low": 109.0, "close": 110.0, "volume": 1000.0,
                "ma_long": 100.0, "atr": 2.0, "vol": 0.01 * (2 ** i),
            }, index=pd.DatetimeIndex(["2026-11-13", "2026-11-20", "2026-11-27"]))
            for i, symbol in enumerate(get_pool_symbols())
        }
        self.client.get_trading_usdc_balance.side_effect = lambda wallet: {
            "free": Decimal("100") if wallet == "MAIN" else Decimal("60"),
            "total": Decimal("110") if wallet == "MAIN" else Decimal("70"),
        }
        self.client.get_simple_earn_usdc_position.return_value = {"total_amount": Decimal("200")}
        self.client.get_simple_earn_positions.return_value = {
            "USDC": {"total_amount": Decimal("200")}, "USDT": {"total_amount": Decimal("30")},
        }
        self.client.get_spot_asset_balances.side_effect = lambda assets: {
            key: {"total": Decimal({"USDC": "110", "USDT": "20"}.get(key, "0"))} for key in assets
        }
        self.client.get_funding_asset_balances.side_effect = lambda assets: {
            key: {"total": Decimal({"USDC": "70", "USDT": "40"}.get(key, "0"))} for key in assets
        }
        self.client.reconstruct_equity_positions_detailed.return_value = {}

    def run_signal(self, cfg=None, *, real_indicators=False):
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(sj, "load_us_etf_strict", side_effect=lambda symbol, **kwargs: self.data[symbol]))
            if not real_indicators:
                stack.enter_context(patch.object(sj, "_prepare_indicators", side_effect=lambda frame, *args: frame.copy()))
            sj.run_signal_mode(cfg or settings(), False, "signal-test", context=self.context)
        return json.loads(self.context.pending_plan_file.read_text())

    def test_inverse_vol_weights_and_main_card_accounting_match(self):
        for wallet in ["MAIN", "CARD"]:
            with self.subTest(wallet=wallet):
                plan = self.run_signal(settings(wallet_type=wallet))
                self.assertTrue(plan["signal_valid_for_live"])
                self.assertEqual(plan["valuation_snapshot"]["cash_usd"], 470)
                self.assertEqual(plan["expected_exec_week"], "2026-W49")
                self.assertFalse(plan["is_first_friday_of_month"])
                self.assertEqual(len(plan["intents"]), 4)
                for symbol, numerator in zip(get_pool_symbols(), [8, 4, 2, 1]):
                    self.assertAlmostEqual(plan["target_weights_if_active"][symbol], numerator / 15, places=6)
                self.assertEqual(self.context.send_webhook.call_args.kwargs["template"], "blue")
                self.assertIn("**📊 4 只标的逐项体检**", self.context.send_webhook.call_args.kwargs["body"])

    def test_real_indicators_and_first_friday_plan(self):
        index = pd.bdate_range(end="2026-12-04", periods=260)
        close = np.linspace(80, 120, len(index))
        self.data = {symbol: pd.DataFrame({
            "open": close, "high": close + 1, "low": close - 1, "close": close, "volume": 1000,
        }, index=index) for symbol in get_pool_symbols()}
        self.clock.now.return_value = datetime(2026, 12, 4, 17, tzinfo=ET_TZ)
        plan = self.run_signal(real_indicators=True)
        self.assertTrue(plan["signal_valid_for_live"])
        self.assertTrue(plan["is_first_friday_of_month"])
        self.assertFalse(plan["has_nan_indicator"])
        self.assertEqual(plan["target_weights_if_active"], dict.fromkeys(get_pool_symbols(), 0.25))
        self.assertTrue(all(intent["action_type"] == "NEW_ENTRY" for intent in plan["intents"]))
        self.assertEqual(len(plan["intents"]), 4)

    def test_sell_ordering_peak_reconstruction_and_cooldown(self):
        state = rec.load_or_init_state(settings(), context=self.context)
        state["positions"]["SCHD"]["last_stop_signal_date"] = "2026-11-20"
        rec.save_state(state, context=self.context)
        self.client.reconstruct_equity_positions_detailed.return_value = {
            symbol: {"shares": Decimal("2"), "buy_date_et": "2026-11-13", "avg_cost": 100.0}
            for symbol in ["SPY", "SMH"]
        }
        self.data["SPY"].iloc[0, self.data["SPY"].columns.get_loc("open")] = 140
        self.data["SMH"]["close"] = 90.0
        self.data["SMH"]["atr"] = 100.0
        plan = self.run_signal()
        self.assertEqual([intent["intent_key"] for intent in plan["intents"]], [
            "SELL:SMH:EXIT_MA_TREND", "SELL:SPY:EXIT_STOP_LOSS", "BUY:GLD:NEW_ENTRY",
        ])
        saved = json.loads(self.context.state_file.read_text())
        self.assertEqual(saved["positions"]["SPY"]["peak_close"], 140)
        self.assertEqual(saved["positions"]["SPY"]["buy_date"], "2026-11-13")

    def test_unaligned_nan_unclosed_and_nonfriday_plans_are_not_live(self):
        original = self.data
        for scenario in ["unaligned", "nan", "unclosed", "nonfriday"]:
            with self.subTest(scenario=scenario):
                self.data = {symbol: frame.copy() for symbol, frame in original.items()}
                self.clock.now.return_value = datetime(2026, 11, 27, 17, tzinfo=ET_TZ)
                if scenario == "unaligned":
                    self.data["SPY"] = self.data["SPY"].iloc[:-1]
                elif scenario == "nan":
                    self.data["SPY"]["vol"] = np.nan
                elif scenario == "unclosed":
                    self.clock.now.return_value = datetime(2026, 11, 27, 15, 59, tzinfo=ET_TZ)
                else:
                    for frame in self.data.values():
                        frame.index = pd.DatetimeIndex(["2026-11-13", "2026-11-20", "2026-11-25"])
                plan = self.run_signal()
                self.assertFalse(plan["signal_valid_for_live"])
                self.assertTrue(plan["skip_reason"])
                self.assertEqual(plan["intents"], [])

    def test_sync_failure_marks_plan_degraded(self):
        self.client.reconstruct_equity_positions_detailed.side_effect = RuntimeError("sync unavailable")
        plan = self.run_signal()
        self.assertTrue(plan["degraded"])
        self.assertFalse(plan["signal_valid_for_live"])
        self.assertEqual(plan["account_sync_error"], "sync unavailable")
        self.assertEqual(self.context.send_webhook.call_args.kwargs["template"], "orange")

    def test_started_plan_cannot_be_overwritten(self):
        plan = self.run_signal()
        original = self.context.pending_plan_file.read_bytes()
        state = rec.load_or_init_state(settings(), context=self.context)
        state["plan_executions"][plan["plan_id"]] = {"intent": {"status": "SUBMITTING"}}
        rec.save_state(state, context=self.context)
        self.run_signal()
        self.assertEqual(self.context.pending_plan_file.read_bytes(), original)
        self.assertEqual(self.context.send_webhook.call_args.args[1], "⚠️ 拒绝覆盖执行中计划")


if __name__ == "__main__":
    unittest.main()
