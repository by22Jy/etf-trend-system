"""离线单元测试：audit_report.py（纯只读实盘复盘与样本外净值账本）。"""

from __future__ import annotations

import csv
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import audit_report as ar


def _write_csv(path: Path, headers: list[str], rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=headers)
        writer.writeheader()
        for r in rows:
            writer.writerow({h: r.get(h, "") for h in headers})


class TestAuditReport(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.now = datetime(2026, 4, 20, 12, 0, 0, tzinfo=timezone.utc)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_empty_dir_graceful_degradation(self) -> None:
        report = ar.build_audit_report(base_dir=self.root, days=90, now=self.now)
        self.assertFalse(report["us_equity"]["available"])
        self.assertFalse(report["crypto_4h"]["available"])
        self.assertFalse(report["earn"]["available"])
        self.assertFalse(report["oos_ledger"]["available"])
        self.assertEqual(report["oos_ledger"]["snapshot_count"], 0)

        text = ar.format_terminal_report(report)
        self.assertIn("未找到", text)
        self.assertIn("--record-snapshot", text)

        title, body = ar.format_feishu_report(report)
        self.assertIn("近 90 天", title)
        self.assertIn("\n---\n", body)

    def test_us_execution_spread_guardrails_and_slippage(self) -> None:
        headers = [
            "time_bj", "time_et", "run_id", "mode", "event", "symbol", "side",
            "quantity", "limit_price", "notional_usd", "spread_pct", "status", "order_id", "detail",
        ]
        # pending_plan.json generated 2026-04-17 (Friday), expected_exec_week=2026-W16
        plan_path = self.root / "pending_plan.json"
        plan_payload = {
            "generated_at_et": "2026-04-17 16:05:00",
            "generated_at_bj": "2026-04-18 04:05:00",
            "signal_date": "2026-04-17",
            "expected_exec_week": "2026-W17",
            "ref_closes": {"SPY": 500.0, "SMH": 200.0},
        }
        plan_path.write_text(json.dumps(plan_payload), encoding="utf-8")
        plan_bytes_before = plan_path.read_bytes()

        rows = [
            # Window-in LIVE BUY matching pending_plan.json ref_closes (500.0 -> 500.50 => +0.10% slippage)
            {
                "time_bj": "2026-04-20 21:36:00", "time_et": "2026-04-20 09:36:00",
                "run_id": "r1", "mode": "execute:LIVE", "event": "LIVE_ORDER_BUY",
                "symbol": "SPY", "side": "BUY", "quantity": "2", "limit_price": "500.50",
                "notional_usd": "1001.00", "spread_pct": "0.100%", "status": "FILLED",
                "order_id": "101", "detail": "NEW_ENTRY",
            },
            # Window-in LIVE SELL with inline ref price in detail (ref=200.0 -> sold at 199.60 => +0.20% slippage)
            {
                "time_bj": "2026-04-14 21:40:00", "time_et": "2026-04-14 09:40:00",
                "run_id": "r0", "mode": "execute:LIVE", "event": "LIVE_ORDER_SELL",
                "symbol": "SMH", "side": "SELL", "quantity": "5", "limit_price": "199.60",
                "notional_usd": "998.00", "spread_pct": "0.800%", "status": "FILLED",
                "order_id": "102", "detail": "STOP_LOSS ref=200.0",
            },
            # Wide spread exit allow (should NOT be counted in guardrail_blocked_count)
            {
                "time_bj": "2026-04-14 21:39:55", "time_et": "2026-04-14 09:39:55",
                "run_id": "r0", "mode": "execute:LIVE", "event": "GUARDRAIL_SPREAD_EXIT_ALLOW",
                "symbol": "SMH", "side": "SELL", "quantity": "-", "limit_price": "-",
                "notional_usd": "-", "spread_pct": "0.800%", "status": "WARNING",
                "order_id": "-", "detail": "宽点差放行止损",
            },
            # Guardrail blocks
            {
                "time_bj": "2026-04-13 21:36:00", "time_et": "2026-04-13 09:36:00",
                "run_id": "r2", "mode": "execute:LIVE", "event": "GUARDRAIL_SPREAD",
                "symbol": "GLD", "side": "BUY", "spread_pct": "0.450%", "status": "BLOCKED",
                "detail": "点差超限",
            },
            {
                "time_bj": "2026-04-13 21:37:00", "time_et": "2026-04-13 09:37:00",
                "run_id": "r2", "mode": "execute:LIVE", "event": "GUARDRAIL_MAX_USD",
                "symbol": "SCHD", "side": "BUY", "status": "BLOCKED", "detail": "超单笔上限",
            },
            # DRY_RUN row (must be ignored)
            {
                "time_bj": "2026-04-20 21:36:00", "time_et": "2026-04-20 09:36:00",
                "run_id": "r3", "mode": "execute:DRY_RUN", "event": "LIVE_ORDER_BUY",
                "symbol": "SPY", "side": "BUY", "quantity": "10", "limit_price": "510.0",
                "notional_usd": "5100.00", "spread_pct": "2.000%", "status": "FILLED",
            },
            # Out-of-window row (> 90 days ago, must be ignored)
            {
                "time_bj": "2025-10-01 21:36:00", "time_et": "2025-10-01 09:36:00",
                "run_id": "r_old", "mode": "execute:LIVE", "event": "LIVE_ORDER_BUY",
                "symbol": "SPY", "side": "BUY", "quantity": "1", "limit_price": "450.0",
                "notional_usd": "450.00", "spread_pct": "0.050%", "status": "FILLED",
            },
        ]
        _write_csv(self.root / "logs" / "execution_audit.csv", headers, rows)

        us = ar.analyze_us_execution(
            self.root / "logs" / "execution_audit.csv", plan_path, days=90, now=self.now
        )
        self.assertTrue(us["available"])
        self.assertEqual(us["fill_count"], 2)
        self.assertAlmostEqual(us["total_notional_usd"], 1999.0, places=2)
        self.assertAlmostEqual(us["avg_spread_pct"], 0.0045, places=6)
        self.assertAlmostEqual(us["max_spread_pct"], 0.008, places=6)
        self.assertEqual(us["guardrail_blocked_count"], 2)
        self.assertEqual(us["guardrail_breakdown"], {"GUARDRAIL_SPREAD": 1, "GUARDRAIL_MAX_USD": 1})
        self.assertEqual(us["wide_spread_exit_allow_count"], 1)
        self.assertEqual(us["slippage_sample_count"], 2)
        self.assertAlmostEqual(us["avg_signed_slippage_pct"], 0.0015, places=6)
        self.assertAlmostEqual(us["avg_abs_deviation_pct"], 0.0015, places=6)
        # Verify pending_plan.json was never modified
        self.assertEqual(plan_path.read_bytes(), plan_bytes_before)

    def test_crypto_4h_execution_and_skim_audit(self) -> None:
        exec_headers = [
            "timestamp_utc", "bar_open_ms", "mode", "symbol", "side", "reason", "status",
            "client_order_id", "price", "quantity", "executed_qty", "quote_qty", "detail",
        ]
        exec_rows = [
            {
                "timestamp_utc": "2026-04-18T08:00:05+00:00", "mode": "LIVE", "symbol": "BTCUSDC",
                "side": "BUY", "reason": "DONCHIAN_42_HIGH_MA120", "status": "FILLED", "quote_qty": "600.0",
            },
            {
                "timestamp_utc": "2026-04-18T12:00:05+00:00", "mode": "LIVE", "symbol": "ETHUSDC",
                "side": "SELL", "reason": "DONCHIAN_21_LOW", "status": "FILLED", "quote_qty": "400.0",
            },
            {
                "timestamp_utc": "2026-04-19T00:00:05+00:00", "mode": "LIVE", "symbol": "SOLUSDC",
                "side": "SELL", "reason": "ATR_TRAILING_STOP", "status": "FILLED", "quote_qty": "300.0",
            },
            {
                "timestamp_utc": "2026-04-19T04:00:05+00:00", "mode": "LIVE", "symbol": "BNBUSDC",
                "side": "SELL", "reason": "TREND_SPEED_ZERO", "status": "FILLED", "quote_qty": "250.0",
            },
            {
                "timestamp_utc": "2026-04-19T08:00:05+00:00", "mode": "LIVE", "symbol": "BTCUSDC",
                "side": "SELL", "reason": "REBALANCE_TRIM", "status": "FILLED", "quote_qty": "150.0",
            },
            {
                "timestamp_utc": "2026-04-19T12:00:05+00:00", "mode": "LIVE", "symbol": "ETHUSDC",
                "side": "BUY", "reason": "DONCHIAN_42_HIGH_MA120", "status": "EXPIRED_IN_MATCH", "quote_qty": "0",
            },
            {
                "timestamp_utc": "2026-04-19T16:00:05+00:00", "mode": "LIVE", "symbol": "SOLUSDC",
                "side": "BUY", "reason": "DONCHIAN_42_HIGH_MA120", "status": "BLOCKED", "detail": "SPREAD_TOO_WIDE",
            },
            {
                "timestamp_utc": "2026-04-19T20:00:05+00:00", "mode": "LIVE", "symbol": "",
                "side": "REDEEM", "reason": "EARN_BALANCE_UNAVAILABLE", "status": "WARNING",
            },
            # DRY_RUN ignored
            {
                "timestamp_utc": "2026-04-19T20:00:05+00:00", "mode": "DRY_RUN", "symbol": "BTCUSDC",
                "side": "SELL", "reason": "DONCHIAN_21_LOW", "status": "FILLED", "quote_qty": "9999.0",
            },
        ]
        skim_headers = [
            "timestamp_utc", "actual_amount_usd", "current_equity_usd",
            "previous_hwm_usd", "skim_hwm_usd", "skim_total_usd", "skim_count",
        ]
        skim_rows = [
            {
                "timestamp_utc": "2025-12-01T00:00:00+00:00", "actual_amount_usd": "100.00",
                "current_equity_usd": "1300.00", "previous_hwm_usd": "1000.00",
                "skim_hwm_usd": "1200.00", "skim_total_usd": "100.00", "skim_count": "1",
            },
            {
                "timestamp_utc": "2026-04-15T00:00:00+00:00", "actual_amount_usd": "150.50",
                "current_equity_usd": "1500.00", "previous_hwm_usd": "1200.00",
                "skim_hwm_usd": "1349.50", "skim_total_usd": "250.50", "skim_count": "2",
            },
        ]
        audit_path = self.root / "crypto-4h-satellite" / "logs" / "execution_audit.csv"
        skim_path = self.root / "crypto-4h-satellite" / "logs" / "skim_audit.csv"
        _write_csv(audit_path, exec_headers, exec_rows)
        _write_csv(skim_path, skim_headers, skim_rows)

        cr = ar.analyze_crypto_execution(audit_path, skim_path, days=90, now=self.now)
        self.assertTrue(cr["available"])
        self.assertEqual(cr["live_fill_count"], 5)
        self.assertAlmostEqual(cr["live_quote_volume_usd"], 1700.0, places=2)
        self.assertEqual(cr["status_counts"]["FILLED"], 5)
        self.assertEqual(cr["status_counts"]["EXPIRED"], 1)
        self.assertEqual(cr["status_counts"]["BLOCKED"], 1)
        self.assertEqual(cr["status_counts"]["WARNING"], 1)
        self.assertEqual(
            cr["exit_reason_counts"],
            {
                "DONCHIAN_21_LOW": 1,
                "ATR_TRAILING_STOP": 1,
                "TREND_SPEED_ZERO": 1,
                "REBALANCE_TRIM": 1,
            },
        )
        self.assertEqual(cr["window_skim_count"], 1)
        self.assertAlmostEqual(cr["window_skim_usd"], 150.50, places=2)
        self.assertAlmostEqual(cr["cumulative_skim_usd"], 250.50, places=2)

    def test_earn_audit_parsing(self) -> None:
        headers = [
            "time_bj", "time_et", "run_id", "mode", "action", "from_asset",
            "to_asset", "amount_usd", "rate", "status", "detail",
        ]
        rows = [
            {
                "time_bj": "2026-04-10 10:00:00", "mode": "optimize:LIVE",
                "action": "EARN_SUBSCRIBE", "amount_usd": "1200.00", "status": "OK",
            },
            {
                "time_bj": "2026-04-12 10:00:00", "mode": "prepare-cash:LIVE",
                "action": "PREPARE_REDEEM_USDC", "amount_usd": "500.00", "status": "OK",
            },
            {
                "time_bj": "2026-04-13 10:00:00", "mode": "optimize:LIVE",
                "action": "SPOT_BUY", "amount_usd": "800.00", "status": "FILLED",
            },
            {
                "time_bj": "2026-04-14 10:00:00", "mode": "optimize:LIVE",
                "action": "GUARDRAIL_DEPEG", "amount_usd": "0", "status": "BLOCKED",
                "detail": "USD1 脱锚偏离 -0.45%，拒买",
            },
            {
                "time_bj": "2026-04-15 10:00:00", "mode": "optimize:LIVE",
                "action": "ERROR", "amount_usd": "-", "status": "ERROR",
                "detail": "API timeout",
            },
            # DRY_RUN ignored
            {
                "time_bj": "2026-04-16 10:00:00", "mode": "optimize:DRY_RUN",
                "action": "EARN_SUBSCRIBE", "amount_usd": "9999.00", "status": "OK",
            },
        ]
        earn_path = self.root / "logs" / "earn_audit.csv"
        _write_csv(earn_path, headers, rows)

        ea = ar.analyze_earn_audit(earn_path, days=90, now=self.now)
        self.assertTrue(ea["available"])
        self.assertEqual(ea["subscribe_count"], 1)
        self.assertAlmostEqual(ea["subscribe_usd"], 1200.0, places=2)
        self.assertEqual(ea["redeem_count"], 1)
        self.assertAlmostEqual(ea["redeem_usd"], 500.0, places=2)
        self.assertEqual(ea["swap_count"], 1)
        self.assertAlmostEqual(ea["swap_usd"], 800.0, places=2)
        self.assertEqual(ea["alert_block_count"], 2)
        self.assertEqual(ea["depeg_block_count"], 1)

    def test_oos_ledger_record_dedup_and_metrics(self) -> None:
        ledger_path = self.root / "logs" / "oos_ledger.csv"

        ar.record_oos_snapshot(
            ledger_path, equity_usd=10000.0, us_equity_usd=7000.0, crypto_equity_usd=2000.0,
            earn_usd=1000.0, benchmark_nav=500.0, date_bj="2026-01-05", now=self.now,
        )
        # Peak
        ar.record_oos_snapshot(
            ledger_path, equity_usd=12000.0, benchmark_nav=525.0, date_bj="2026-02-05", now=self.now,
        )
        # Drawdown: 10200 / 12000 - 1 = -15%
        ar.record_oos_snapshot(
            ledger_path, equity_usd=10200.0, benchmark_nav=510.0, date_bj="2026-03-05", now=self.now,
        )
        # Same-date update (dedup) -> 10800 / 12000 - 1 = -10%
        ar.record_oos_snapshot(
            ledger_path, equity_usd=10800.0, benchmark_nav=510.0, date_bj="2026-03-05", now=self.now,
        )
        # Final: 11500 (+15% vs start), benchmark 550 (+10% vs start) => excess +5%
        ar.record_oos_snapshot(
            ledger_path, equity_usd=11500.0, benchmark_nav=550.0, date_bj="2026-04-20", now=self.now,
        )

        oos = ar.analyze_oos_ledger(ledger_path)
        self.assertTrue(oos["available"])
        self.assertEqual(oos["snapshot_count"], 4)
        self.assertEqual(oos["start_date"], "2026-01-05")
        self.assertEqual(oos["end_date"], "2026-04-20")
        self.assertAlmostEqual(oos["cumulative_return"], 0.15, places=6)
        self.assertAlmostEqual(oos["max_drawdown"], -0.10, places=6)
        self.assertAlmostEqual(oos["benchmark_return"], 0.10, places=6)
        self.assertAlmostEqual(oos["excess_return"], 0.05, places=6)

    def test_cli_record_snapshot_and_notify_feishu_card(self) -> None:
        # Ensure existing state.json & shared_cash_ledger.json remain untouched
        state_file = self.root / "state.json"
        shared_file = self.root / "shared_cash_ledger.json"
        state_file.write_text('{"untouched": true}', encoding="utf-8")
        shared_file.write_text('{"untouched": true}', encoding="utf-8")
        state_before = state_file.read_bytes()
        shared_before = shared_file.read_bytes()

        env_patch = {
            "WEBHOOK_URL": "https://open.feishu.cn/open-apis/bot/v2/hook/test-hook",
            "BINANCE_WALLET_TYPE": "MAIN",
        }
        buf = io.StringIO()
        with patch.dict(os.environ, env_patch, clear=False), \
             patch.object(ar, "send_webhook", return_value=True) as mock_send, \
             redirect_stdout(buf):
            rc = ar.main([
                "--base-dir", str(self.root),
                "--days", "30",
                "--record-snapshot",
                "--equity", "10500.50",
                "--us-equity", "7500",
                "--crypto-equity", "2000.5",
                "--earn-usd", "1000",
                "--benchmark-nav", "512.34",
                "--date", "2026-04-20",
                "--notify",
            ])

        self.assertEqual(rc, 0)
        mock_send.assert_called_once()
        args, kwargs = mock_send.call_args
        self.assertEqual(args[0], "https://open.feishu.cn/open-apis/bot/v2/hook/test-hook")
        self.assertIn("近 30 天", args[1])
        self.assertIn("样本外净值账本", args[2])
        self.assertIn("10,500.50", args[2])
        self.assertIn("\n---\n", args[2])
        self.assertEqual(kwargs.get("template"), "blue")

        # Verify read-only files were untouched
        self.assertEqual(state_file.read_bytes(), state_before)
        self.assertEqual(shared_file.read_bytes(), shared_before)


if __name__ == "__main__":
    unittest.main()
