"""
Binance US ETF v2.2 生产级安全加固离线单元测试（零网络、零真实下单）

全面覆盖三模型多轮对抗复审的全部 24 项资金安全、状态机恢复、API 契约与行情防污染场景。
运行：
    .venv/bin/python -m unittest discover -s binance_us_live -p "test_*.py" -v
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

LIVE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(LIVE_DIR))
sys.path.insert(0, str(LIVE_DIR.parent))

import binance_client as bc  # noqa: E402
import live_bot as lb  # noqa: E402
import market_data as md  # noqa: E402
import notifier  # noqa: E402
import settings as st  # noqa: E402

ET_TZ = ZoneInfo("America/New_York")


def _dummy_settings(**overrides) -> st.RuntimeSettings:
    base = dict(
        api_key="test_api_key_1234567890",
        api_secret="test_api_secret_1234567890",
        base_url="https://api.binance.com",
        proxy_url="",
        webhook_url="",
        wallet_type="CARD",
        max_order_usd=1000.0,
        max_total_order_usd=4000.0,
        sim_init_cash_usd=5000.0,
    )
    base.update(overrides)
    return st.RuntimeSettings(**base)


class FakeBinanceClient:
    def __init__(self, cash_usdc: str = "1500", locked_usdc: str = "0", freeze_usdc: str = "0", earn_usdc: str = "0", holdings: dict | None = None, quotes: dict | None = None):
        self.cash = Decimal(cash_usdc)
        self.locked = Decimal(locked_usdc)
        self.freeze = Decimal(freeze_usdc)
        self.earn = Decimal(earn_usdc)
        self.earn_redeems: list[dict] = []
        self.earn_subscribes: list[dict] = []
        self.holdings: dict[str, Decimal] = {k: Decimal(str(v)) for k, v in (holdings or {}).items()}
        self.quotes = quotes or {
            "SPY": {"bidPrice": "500.00", "askPrice": "500.10"},
            "SMH": {"bidPrice": "200.00", "askPrice": "200.04"},
            "SCHD": {"bidPrice": "35.60", "askPrice": "35.62"},
            "GLD": {"bidPrice": "250.00", "askPrice": "250.05"},
        }
        self.open_orders: list = []
        self.placed_orders: list[dict] = []
        self.order_details: dict[str, dict] = {}
        self.canceled_ids: list[str] = []
        self.on_place_hook = None
        self.on_detail_hook = None
        self.reconstruct_calls = 0
        self._seq = 0

    def get_funding_usdc_balance(self):
        return {
            "free": self.cash,
            "locked": self.locked,
            "freeze": self.freeze,
            "total": self.cash + self.locked + self.freeze,
        }

    def get_simple_earn_usdc_position(self):
        return {"total_amount": self.earn, "product_id": "USDC001", "can_redeem": True}

    def get_simple_earn_usdc_product(self):
        return {
            "product_id": "USDC001",
            "base_apr": 0.0188,
            "tier_apr": 0.03,
            "total_top_apr": 0.0488,
            "can_purchase": True,
            "can_redeem": True,
            "is_sold_out": False,
            "min_purchase": Decimal("0.01"),
        }

    def redeem_simple_earn_usdc(self, amount_usd=None, product_id="USDC001", redeem_all=False):
        amt = self.earn if redeem_all else min(self.earn, Decimal(str(amount_usd)))
        self.earn -= amt
        self.cash += amt
        self.earn_redeems.append({"product_id": product_id, "amount": amt, "redeem_all": redeem_all})
        return {"redeemId": 1, "success": True}

    def subscribe_simple_earn_usdc(self, amount_usd, product_id="USDC001"):
        amt = min(self.cash, Decimal(str(amount_usd)))
        self.cash -= amt
        self.earn += amt
        self.earn_subscribes.append({"product_id": product_id, "amount": amt})
        return {"purchaseId": 1, "success": True}

    def get_open_orders(self):
        return list(self.open_orders)

    def reconstruct_equity_holdings(self, target_symbols=None):
        self.reconstruct_calls += 1
        return {k: v for k, v in self.holdings.items() if v > Decimal("1e-9")}

    def get_symbol_rules_map(self):
        return {
            s: {
                "symbol": s,
                "tradability": "BUY_SELL",
                "fractionable": True,
                "stepSize": "0.0001",
                "minQty": "0.0001",
                "maxQty": "100000",
                "minNotional": "5",
                "maxNotional": "100000",
            }
            for s in ["SPY", "SMH", "SCHD", "GLD"]
        }

    def get_quote(self, symbol):
        return self.quotes[symbol]

    def place_limit_order(self, symbol, side, price_str, quantity_str, **kwargs):
        self._seq += 1
        oid = f"ord_{self._seq}"
        cid = kwargs.get("client_order_id", "")
        rec = {"orderId": oid, "clientOrderId": cid, "symbol": symbol, "side": side, "price": price_str, "qty": quantity_str}
        self.placed_orders.append(rec)
        if self.on_place_hook:
            return self.on_place_hook(self, rec)

        qty_d = Decimal(quantity_str)
        px_d = Decimal(price_str)
        if side == "SELL":
            self.holdings[symbol] = max(Decimal("0"), self.holdings.get(symbol, Decimal("0")) - qty_d)
            self.cash += qty_d * px_d * Decimal("0.999")
        else:
            self.holdings[symbol] = self.holdings.get(symbol, Decimal("0")) + qty_d
            self.cash -= qty_d * px_d * Decimal("1.001")

        detail = {"orderId": oid, "clientOrderId": cid, "status": "FILLED", "filledQty": quantity_str, "avgFilledPrice": price_str}
        self.order_details[oid] = detail
        self.order_details[cid] = detail
        return {"status": "S", "orderId": oid, "clientOrderId": cid}

    def get_order_detail(self, order_id=None, client_order_id=None):
        if self.on_detail_hook:
            return self.on_detail_hook(self, order_id, client_order_id)
        if order_id and order_id in self.order_details:
            return self.order_details[order_id]
        if client_order_id and client_order_id in self.order_details:
            return self.order_details[client_order_id]
        raise bc.BinanceAPIError(400, -2013, "Order does not exist.", "/sapi/v1/equity/order/detail")

    def cancel_order(self, order_id):
        self.canceled_ids.append(order_id)
        if order_id in self.order_details and self.order_details[order_id]["status"] not in lb.TERMINAL_STATUSES:
            self.order_details[order_id]["status"] = "CANCELED"
        return {"orderId": order_id, "status": "S"}


class TestV22ProductionHardening(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self.state_path = self.tmp / "state.json"
        self.plan_path = self.tmp / "pending_plan.json"
        self.audit_path = self.tmp / "audit.csv"
        self.lock_path = self.tmp / ".lock"

        self.patches = [
            patch.object(lb, "STATE_FILE", self.state_path),
            patch.object(lb, "PENDING_PLAN_FILE", self.plan_path),
            patch.object(lb, "AUDIT_LOG_FILE", self.audit_path),
            patch.object(lb, "LOGS_DIR", self.tmp),
            patch.object(lb, "LOCK_FILE", self.lock_path),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmpdir.cleanup()

    def _write_plan(self, **overrides):
        plan = {
            "schema_version": "2.2-binance-us",
            "plan_id": "plan_20261127",
            "signal_date": "2026-11-27",
            "expected_exec_week": "2026-W49",
            "account_sync_ok": True,
            "degraded": False,
            "dates_aligned": True,
            "is_friday_bar": True,
            "signal_valid_for_live": True,
            "is_first_friday_of_month": False,
            "valuation_snapshot": {"cash_usd": 500.0, "positions_usd": 1000.0, "total_equity_usd": 1500.0},
            "desired_active_symbols": ["SCHD"],
            "target_weights_if_active": {"SPY": 0.25, "SMH": 0.25, "SCHD": 0.25, "GLD": 0.25},
            "ref_closes": {"SPY": 500.0, "SMH": 200.0, "SCHD": 35.61, "GLD": 250.0},
            "intents": [],
        }
        plan.update(overrides)
        self.plan_path.write_text(json.dumps(plan), encoding="utf-8")
        return plan

    # 1. 成交后查单断网 -> 重跑先对账，绝不重复买入
    def test_01_post_fill_crash_no_duplicate_buy(self):
        self._write_plan(intents=[{
            "intent_key": "BUY:SCHD:NEW_ENTRY", "symbol": "SCHD", "name": "美股红利低波ETF",
            "side": "BUY", "action_type": "NEW_ENTRY", "target_weight": 0.25,
            "target_usd": 375.0, "ref_close": 35.61, "reason": "站上MA200+2%", "is_stop_loss": False,
        }])
        fake = FakeBinanceClient(cash_usdc="1500")
        n = {"c": 0}
        def flaky(cli, oid, cid):
            n["c"] += 1
            if n["c"] == 1:
                raise ConnectionError("network drop")
            return cli.order_details[oid or cid]
        fake.on_detail_hook = flaky
        mon_et = datetime(2026, 11, 30, 9, 40, tzinfo=ET_TZ)
        with patch.object(lb, "BinanceStocksClient", return_value=fake), patch.object(lb, "datetime") as mdt:
            mdt.now.return_value = mon_et
            lb.run_execute_mode(_dummy_settings(), True, False, "r1")
            lb.run_execute_mode(_dummy_settings(), True, False, "r2")
        self.assertEqual(len(fake.placed_orders), 1)
        self.assertLessEqual(fake.reconstruct_calls, 3)  # 单次重建+对账后权威同步，杜绝循环 4× 拉取！

    # 2. HTTP 504 / -1007 卖单不确定 -> 必须转 PENDING_RECONCILE 并阻断后续 BUY！
    def test_02_http_504_uncertain_sell_blocks_subsequent_buy(self):
        self._write_plan(intents=[
            {"intent_key": "SELL:SPY:EXIT_MA_TREND", "symbol": "SPY", "name": "标普500ETF", "side": "SELL", "action_type": "EXIT_MA_TREND", "sell_all": True, "target_weight": 0.0, "target_usd": 500.0, "ref_close": 500.0, "reason": "跌破年线", "is_stop_loss": False},
            {"intent_key": "BUY:SCHD:NEW_ENTRY", "symbol": "SCHD", "name": "美股红利低波ETF", "side": "BUY", "action_type": "NEW_ENTRY", "target_weight": 0.25, "target_usd": 375.0, "ref_close": 35.61, "reason": "站上MA200+2%", "is_stop_loss": False},
        ])
        fake = FakeBinanceClient(cash_usdc="1000", holdings={"SPY": "1"})
        def timeout_err(cli, rec):
            raise bc.BinanceAPIError(504, -1007, "TIMEOUT", "/sapi/v1/equity/order/place")
        fake.on_place_hook = timeout_err
        mon_et = datetime(2026, 11, 30, 9, 40, tzinfo=ET_TZ)
        with patch.object(lb, "BinanceStocksClient", return_value=fake), patch.object(lb, "datetime") as mdt:
            mdt.now.return_value = mon_et
            lb.run_execute_mode(_dummy_settings(), True, False, "r504")
        self.assertEqual([o["side"] for o in fake.placed_orders], ["SELL"])  # 绝未发 BUY！

    # 3. 卖后总权益不双算 + 计入 T+1 locked/freeze 防首周五误减仓
    def test_03_post_sell_equity_no_double_count_and_t1_locked_preserved(self):
        self._write_plan(
            is_first_friday_of_month=True,
            desired_active_symbols=["GLD", "SCHD"],
            target_weights_if_active={"SPY": 0.25, "SMH": 0.25, "SCHD": 0.25, "GLD": 0.25},
            intents=[{
                "intent_key": "SELL:SPY:EXIT_MA_TREND", "symbol": "SPY", "name": "标普500ETF",
                "side": "SELL", "action_type": "EXIT_MA_TREND", "sell_all": True,
                "target_weight": 0.0, "target_usd": 1000.0, "ref_close": 500.0, "reason": "跌破年线", "is_stop_loss": False,
            }],
        )
        # 卖 SPY(2股=$1000) 后，资金进 locked（T+1 未进 free），持有 GLD(2股=$500)，总权益 $2000，GLD 恰好 25%，绝不应误减仓！
        fake = FakeBinanceClient(cash_usdc="500", holdings={"SPY": "2", "GLD": "2"})
        def sell_to_locked(cli, rec):
            oid, cid = rec["orderId"], rec["clientOrderId"]
            q = Decimal(rec["qty"]); p = Decimal(rec["price"])
            cli.holdings["SPY"] = max(Decimal("0"), cli.holdings["SPY"] - q)
            cli.locked += q * p * Decimal("0.999")  # 进 locked 不进 free
            cli.order_details[oid] = {"orderId": oid, "status": "FILLED", "filledQty": rec["qty"], "avgFilledPrice": rec["price"]}
            return {"status": "S", "orderId": oid, "clientOrderId": cid}
        fake.on_place_hook = sell_to_locked
        mon_et = datetime(2026, 11, 30, 9, 40, tzinfo=ET_TZ)
        with patch.object(lb, "BinanceStocksClient", return_value=fake), patch.object(lb, "datetime") as mdt:
            mdt.now.return_value = mon_et
            lb.run_execute_mode(_dummy_settings(max_order_usd=1200.0), True, False, "rt1")
        # 仅卖 SPY，绝没有误减仓 GLD！
        self.assertEqual([o["symbol"] for o in fake.placed_orders], ["SPY"])

    # 4. 拆单中途失败重跑：单调递增 slice_seq，绝不跳过剩余仓位！
    def test_04_sell_slice_retry_monotonic_no_skipped_shares(self):
        self._write_plan(desired_active_symbols=[], intents=[{
            "intent_key": "SELL:SPY:EXIT_STOP_LOSS", "symbol": "SPY", "name": "标普500ETF",
            "side": "SELL", "action_type": "EXIT_STOP_LOSS", "sell_all": True,
            "target_weight": 0.0, "target_usd": 2500.0, "ref_close": 500.0, "reason": "ATR止损", "is_stop_loss": True,
        }])
        fake = FakeBinanceClient(cash_usdc="100", holdings={"SPY": "5"})
        fail_second = {"hit": False}
        def hook(cli, rec):
            if len(cli.placed_orders) == 2 and not fail_second["hit"]:
                fail_second["hit"] = True
                raise bc.BinanceAPIError(400, -1015, "Too many orders", "/sapi/v1/equity/order/place")
            q = Decimal(rec["qty"]); p = Decimal(rec["price"])
            cli.holdings["SPY"] = max(Decimal("0"), cli.holdings["SPY"] - q)
            cli.cash += q * p * Decimal("0.999")
            d = {"orderId": rec["orderId"], "status": "FILLED", "filledQty": rec["qty"], "avgFilledPrice": rec["price"]}
            cli.order_details[rec["orderId"]] = d
            return {"status": "S", "orderId": rec["orderId"], "clientOrderId": rec["clientOrderId"]}
        fake.on_place_hook = hook
        mon_et = datetime(2026, 11, 30, 9, 40, tzinfo=ET_TZ)
        with patch.object(lb, "BinanceStocksClient", return_value=fake), patch.object(lb, "datetime") as mdt:
            mdt.now.return_value = mon_et
            lb.run_execute_mode(_dummy_settings(max_order_usd=1000.0), True, False, "rs1")
            st1 = json.loads(self.state_path.read_text())
            self.assertEqual(st1["executed_weeks"]["2026-W49"]["status"], "PARTIAL")
            # 重跑续卖剩余全部仓位
            lb.run_execute_mode(_dummy_settings(max_order_usd=1000.0), True, False, "rs2")
            st2 = json.loads(self.state_path.read_text())
        self.assertLess(fake.holdings["SPY"], Decimal("0.01"))
        self.assertEqual(st2["executed_weeks"]["2026-W49"]["status"], "COMPLETED")

    # 5. 超过 6 笔拆单上限仍有可交易残仓 -> 不得标 DONE/COMPLETED！
    def test_05_sell_slice_cap_hit_keeps_partial(self):
        self._write_plan(desired_active_symbols=[], intents=[{
            "intent_key": "SELL:SPY:EXIT_STOP_LOSS", "symbol": "SPY", "name": "标普500ETF",
            "side": "SELL", "action_type": "EXIT_STOP_LOSS", "sell_all": True,
            "target_weight": 0.0, "target_usd": 10000.0, "ref_close": 500.0, "reason": "ATR止损", "is_stop_loss": True,
        }])
        fake = FakeBinanceClient(cash_usdc="100", holdings={"SPY": "20"})
        mon_et = datetime(2026, 11, 30, 9, 40, tzinfo=ET_TZ)
        with patch.object(lb, "BinanceStocksClient", return_value=fake), patch.object(lb, "datetime") as mdt:
            mdt.now.return_value = mon_et
            lb.run_execute_mode(_dummy_settings(max_order_usd=1000.0), True, False, "rcap")
        st_saved = json.loads(self.state_path.read_text())
        self.assertEqual(len(fake.placed_orders), 6)
        self.assertGreater(fake.holdings["SPY"], Decimal("8"))
        self.assertEqual(st_saved["executed_weeks"]["2026-W49"]["status"], "PARTIAL")
        self.assertEqual(st_saved["plan_executions"]["plan_20261127"]["SELL:SPY:EXIT_STOP_LOSS"]["status"], "PARTIAL_DONE")

    # 6. 99% 部分成交但残仓仍 >=$5 -> 不得标 DONE，必须继续卖！
    def test_06_99pct_fill_leaving_tradable_remainder_stays_partial(self):
        self._write_plan(desired_active_symbols=[], intents=[{
            "intent_key": "SELL:SPY:EXIT_STOP_LOSS", "symbol": "SPY", "name": "标普500ETF",
            "side": "SELL", "action_type": "EXIT_STOP_LOSS", "sell_all": True,
            "target_weight": 0.0, "target_usd": 1000.0, "ref_close": 500.0, "reason": "ATR止损", "is_stop_loss": True,
        }])
        fake = FakeBinanceClient(cash_usdc="100", holdings={"SPY": "2"})
        def partial99(cli, rec):
            oid, cid = rec["orderId"], rec["clientOrderId"]
            cli.holdings["SPY"] = Decimal("0.015")  # 剩余 $7.50 >= $5！
            cli.order_details[oid] = {"orderId": oid, "status": "CANCELED", "filledQty": "1.985", "avgFilledPrice": "499.00"}
            return {"status": "S", "orderId": oid, "clientOrderId": cid}
        fake.on_place_hook = partial99
        mon_et = datetime(2026, 11, 30, 9, 40, tzinfo=ET_TZ)
        with patch.object(lb, "BinanceStocksClient", return_value=fake), patch.object(lb, "datetime") as mdt:
            mdt.now.return_value = mon_et
            lb.run_execute_mode(_dummy_settings(max_order_usd=1200.0), True, False, "r99")
        st_saved = json.loads(self.state_path.read_text())
        self.assertEqual(st_saved["executed_weeks"]["2026-W49"]["status"], "PARTIAL")

    # 7. 全局跨计划对账：上周未决止损在本周新计划启动时被结算并恢复冷静期，从而阻断本周 BUY！
    def test_07_cross_plan_reconcile_restores_cooldown_and_blocks_buy(self):
        # 预置上周未决止损记录
        prev_state = lb.load_or_init_state(_dummy_settings())
        prev_state["positions"]["SPY"]["shares"] = "1"
        prev_state["plan_executions"]["plan_20261120"] = {
            "SELL:SPY:EXIT_STOP_LOSS:s0": {
                "symbol": "SPY", "side": "SELL", "status": "PENDING_RECONCILE",
                "client_order_id": "v2_old_cid_12345678901234567890123", "order_id": "ord_old_1",
                "limit_price": "499.00", "requested_qty": "1", "filled_qty": "0",
                "is_stop_loss": True, "signal_date": "2026-11-20",
            }
        }
        lb.save_state(prev_state)

        self._write_plan(
            plan_id="plan_20261127",
            signal_date="2026-11-27",
            intents=[{
                "intent_key": "BUY:SPY:NEW_ENTRY", "symbol": "SPY", "name": "标普500ETF",
                "side": "BUY", "action_type": "NEW_ENTRY", "target_weight": 0.25,
                "target_usd": 375.0, "ref_close": 500.0, "reason": "站上MA200+2%", "is_stop_loss": False,
            }],
        )
        fake = FakeBinanceClient(cash_usdc="1500", holdings={})
        fake.order_details["ord_old_1"] = {
            "orderId": "ord_old_1", "status": "FILLED", "filledQty": "1", "avgFilledPrice": "499.00",
        }
        mon_et = datetime(2026, 11, 30, 9, 40, tzinfo=ET_TZ)
        with patch.object(lb, "BinanceStocksClient", return_value=fake), patch.object(lb, "datetime") as mdt:
            mdt.now.return_value = mon_et
            lb.run_execute_mode(_dummy_settings(), True, False, "rcross")
        # 冷静期（2026-11-20 -> 2026-11-27 仅 4 个交易日 < 10）应拦截本周 BUY！
        self.assertEqual(len(fake.placed_orders), 0)
        st_saved = json.loads(self.state_path.read_text())
        self.assertEqual(st_saved["positions"]["SPY"]["last_stop_signal_date"], "2026-11-20")

    # 8. 恢复对账中仅 10% 部分成交不得标 DONE！
    def test_08_reconcile_partial_10pct_marks_partial_done_not_done(self):
        prev_state = lb.load_or_init_state(_dummy_settings())
        prev_state["plan_executions"]["plan_20261127"] = {
            "BUY:SCHD:NEW_ENTRY": {
                "symbol": "SCHD", "side": "BUY", "status": "PENDING_RECONCILE",
                "client_order_id": "v2_p10_cid_12345678901234567890123", "order_id": "ord_p10",
                "limit_price": "35.69", "requested_qty": "10", "filled_qty": "0",
                "is_stop_loss": False, "signal_date": "2026-11-27",
            }
        }
        lb.save_state(prev_state)
        fake = FakeBinanceClient(cash_usdc="1464", holdings={"SCHD": "1"})
        fake.order_details["ord_p10"] = {"orderId": "ord_p10", "status": "CANCELED", "filledQty": "1", "avgFilledPrice": "35.69"}
        ok = lb._reconcile_all_unfinished_intents(fake, prev_state, datetime(2026, 11, 30, 9, 40, tzinfo=ET_TZ), "rp", "execute:LIVE", [])
        self.assertTrue(ok)
        self.assertEqual(prev_state["plan_executions"]["plan_20261127"]["BUY:SCHD:NEW_ENTRY"]["status"], "PARTIAL_DONE")

    # 9. 可用资金不足导致跳过买入 -> 保持 PARTIAL 不锁周！
    def test_09_cash_starved_buy_skip_keeps_week_partial(self):
        self._write_plan(intents=[{
            "intent_key": "BUY:SCHD:NEW_ENTRY", "symbol": "SCHD", "name": "美股红利低波ETF",
            "side": "BUY", "action_type": "NEW_ENTRY", "target_weight": 0.25,
            "target_usd": 250.0, "ref_close": 35.61, "reason": "站上MA200+2%", "is_stop_loss": False,
        }])
        fake = FakeBinanceClient(cash_usdc="1", holdings={"SPY": "2"})
        mon_et = datetime(2026, 11, 30, 9, 40, tzinfo=ET_TZ)
        with patch.object(lb, "BinanceStocksClient", return_value=fake), patch.object(lb, "datetime") as mdt:
            mdt.now.return_value = mon_et
            lb.run_execute_mode(_dummy_settings(), True, False, "rstarve")
        st_saved = json.loads(self.state_path.read_text())
        self.assertEqual(len(fake.placed_orders), 0)
        self.assertEqual(st_saved["executed_weeks"]["2026-W49"]["status"], "PARTIAL")

    # 10. 周一已完成后，普通周二定时触发应先静默跳过，不发 RTH 拦截告警！
    def test_10_tuesday_after_completed_monday_skips_silently_without_rth_alert(self):
        prev_state = lb.load_or_init_state(_dummy_settings())
        prev_state["executed_weeks"]["2026-W49"] = {"status": "COMPLETED", "plan_id": "plan_20261127"}
        lb.save_state(prev_state)
        self._write_plan()
        tue_et = datetime(2026, 12, 1, 9, 38, tzinfo=ET_TZ)
        with patch.object(lb, "datetime") as mdt, patch.object(lb, "send_webhook") as mock_wh:
            mdt.now.return_value = tue_et
            lb.run_execute_mode(_dummy_settings(webhook_url="https://open.larkoffice.com/open-apis/bot/v2/hook/x"), True, False, "rtue")
        mock_wh.assert_not_called()

    # 11. 公司行动：现金分红(DIVIDEND无CASH字样)跳过 + 合股保留总成本 + 满页截断抛异常
    def test_11_corp_action_dividend_ignored_reverse_split_preserves_cost_and_cursor_strict(self):
        cli = bc.BinanceStocksClient(_dummy_settings())
        with patch.object(cli, "get_trade_history_page", return_value={
            "total": 1, "page": 1, "size": 100,
            "rows": [{"executionId": "e1", "symbol": "SPY", "side": "BUY", "qty": "10", "price": "100", "executionAt": 1735736400000}],
        }), patch.object(cli, "get_all_corp_actions", return_value=[
            {"id": "d1", "symbol": "SPY", "type": "DIVIDEND", "amount": "1.75", "status": "COMPLETED", "createTime": 1735800000000},
            {"id": "s1", "symbol": "SPY", "type": "REVERSE_SPLIT", "deltaQty": "-9", "status": "COMPLETED", "createTime": 1735900000000},
        ]), patch.object(cli, "get_all_tokenized_history", return_value=[]):
            res = cli.reconstruct_equity_positions_detailed(target_symbols=["SPY"])
            self.assertEqual(res["SPY"]["shares"], Decimal("1"))
            self.assertEqual(res["SPY"]["avg_cost"], 1000.0)  # 合股保留总成本 $1000 -> 均价 $1000！

        # 游标满页耗尽 max_pages=1 -> 必须抛 HoldingsReconstructionError
        with patch.object(cli, "_request", return_value={"rows": [{"id": "1", "createTime": 100}]}):
            with self.assertRaises(bc.HoldingsReconstructionError):
                cli.get_all_corp_actions(limit=1, max_pages=1)

    # 12. 成交记录缺少 executionId 时，仍严格校验 len == total！
    def test_12_trade_history_missing_ids_still_checks_total_count(self):
        cli = bc.BinanceStocksClient(_dummy_settings())
        with patch.object(cli, "get_trade_history_page", return_value={
            "total": 50, "page": 1, "size": 100,
            "rows": [{"symbol": "SPY", "side": "BUY", "qty": "1", "price": "500", "executionAt": 1735736400000}],
        }):
            with self.assertRaises(bc.HoldingsReconstructionError):
                cli.reconstruct_equity_positions_detailed(target_symbols=["SPY"])

    # 13. 行情防污染：非有限 inf、腾讯中间分片丢失、未复权 day 均拒绝！
    def test_13_market_data_rejects_inf_gap_and_unadjusted_day(self):
        dates = pd.bdate_range("2025-01-02", periods=260)
        df = pd.DataFrame({"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1000.0}, index=dates)
        df.iloc[-1, df.columns.get_loc("high")] = np.inf
        with self.assertRaises(ValueError):
            md._standardize_and_validate_df(df, "SPY")

        # 腾讯中间分片返回空（已上市后缺 2024-2025）-> 必须抛异常
        calls = {"i": 0}
        def fake_get(url, timeout=12):
            calls["i"] += 1
            r = MagicMock()
            r.raise_for_status.return_value = None
            if calls["i"] == 1:
                r.json.return_value = {"code": 0, "data": {"usSPY.AM": {"qfqday": [["2022-01-03", "100", "101", "102", "99", "1000"]]}}}
            else:
                r.json.return_value = {"code": 0, "data": {"usSPY.AM": {}}}
            return r
        with patch("requests.Session.get", side_effect=fake_get):
            with self.assertRaises(RuntimeError):
                md._fetch_tencent_qfq_strict("SPY", start_year=2022, end_year=2026)

    # 14. 节假日补齐：耶稣受难日 + NYSE 规则 7.2（2028-01-01 周六时 2027-12-31 不补休；2023-01-01 周日时 2023-01-02 补休）
    def test_14_nyse_holidays_good_friday_and_new_year_rules(self):
        self.assertTrue(lb.is_nyse_holiday(date(2026, 4, 3)))     # Good Friday 2026
        self.assertFalse(lb.is_nyse_holiday(date(2027, 12, 31)))  # 2028-01-01 is Saturday -> NYSE open on 2027-12-31!
        self.assertTrue(lb.is_nyse_holiday(date(2023, 1, 2)))     # 2023-01-01 is Sunday -> Monday 01-02 observed!

    # 15. 非法钱包被拒绝 (MAIN/CARD 合法) & 飞书非 JSON 200 判失败
    def test_15_main_wallet_and_feishu_non_json(self):
        with patch.dict(os.environ, {"BINANCE_WALLET_TYPE": "MAIN"}):
            self.assertEqual(st.load_runtime_settings().wallet_type, "MAIN")
        with patch.dict(os.environ, {"BINANCE_WALLET_TYPE": "FUTURES"}):
            with self.assertRaises(ValueError):
                st.load_runtime_settings()
        fake_resp = MagicMock(status_code=200, text="<html>err</html>")
        fake_resp.json.side_effect = ValueError("not json")
        with patch("requests.post", return_value=fake_resp):
            self.assertFalse(notifier.send_webhook("https://open.larkoffice.com/open-apis/bot/v2/hook/x", "T", "B"))

    # 16. 买单 3 次重试累计金额不覆盖，第 3 次被 MAX_TOTAL_ORDER_USD=$1000 精准拦截！
    def test_16_cumulative_buy_cap_persists_across_three_retries(self):
        self._write_plan(
            target_weights_if_active={"SPY": 0.9, "SMH": 0.0, "SCHD": 0.0, "GLD": 0.0},
            intents=[{
                "intent_key": "BUY:SPY:NEW_ENTRY", "symbol": "SPY", "name": "标普500ETF",
                "side": "BUY", "action_type": "NEW_ENTRY", "target_weight": 0.9,
                "target_usd": 1440.0, "ref_close": 500.0, "reason": "站上买线", "is_stop_loss": False,
            }],
        )
        # free=$405 + locked=$1200 -> 总权益 $1605，目标买 $1444，因资金不足每次缩买 ~$400 保持 PARTIAL
        fake = FakeBinanceClient(cash_usdc="405", locked_usdc="1200")
        mon_et = datetime(2026, 11, 30, 9, 40, tzinfo=ET_TZ)
        cfg = _dummy_settings(max_order_usd=1000.0, max_total_order_usd=1000.0)
        with patch.object(lb, "BinanceStocksClient", return_value=fake), patch.object(lb, "datetime") as mdt:
            mdt.now.return_value = mon_et
            lb.run_execute_mode(cfg, True, False, "b1")  # 买 ~$400 (PARTIAL)
            fake.cash += Decimal("405")
            fake.locked -= Decimal("405")
            lb.run_execute_mode(cfg, True, False, "b2")  # 再买 ~$400 (累计 ~$800, PARTIAL)
            fake.cash += Decimal("795")
            fake.locked = Decimal("0")
            lb.run_execute_mode(cfg, True, False, "b3")  # 再买将超 $1000 -> 必须被护栏4拦死！
        self.assertEqual(len(fake.placed_orders), 2)

    # 17. 本地持仓 2 股但真实仅 1 股：止损卖光真实 1 股后，仍正确记录冷静期！
    def test_17_stale_local_shares_does_not_lose_stop_loss_cooldown(self):
        prev_state = lb.load_or_init_state(_dummy_settings())
        prev_state["positions"]["SPY"]["shares"] = "2"  # 本地脏旧值
        lb.save_state(prev_state)
        self._write_plan(desired_active_symbols=[], intents=[{
            "intent_key": "SELL:SPY:EXIT_STOP_LOSS", "symbol": "SPY", "name": "标普500ETF",
            "side": "SELL", "action_type": "EXIT_STOP_LOSS", "sell_all": True,
            "target_weight": 0.0, "target_usd": 500.0, "ref_close": 500.0, "reason": "ATR止损", "is_stop_loss": True,
        }])
        fake = FakeBinanceClient(cash_usdc="100", holdings={"SPY": "1"})  # 真实仅 1 股
        mon_et = datetime(2026, 11, 30, 9, 40, tzinfo=ET_TZ)
        with patch.object(lb, "BinanceStocksClient", return_value=fake), patch.object(lb, "datetime") as mdt:
            mdt.now.return_value = mon_et
            lb.run_execute_mode(_dummy_settings(), True, False, "rdesync")
        st_saved = json.loads(self.state_path.read_text())
        self.assertEqual(st_saved["positions"]["SPY"]["shares"], "0")
        self.assertEqual(st_saved["positions"]["SPY"]["last_stop_signal_date"], "2026-11-27")

    # 18. REBALANCE_ADD 不得绕过止损冷静期！
    def test_18_rebalance_add_blocked_during_cooldown(self):
        prev_state = lb.load_or_init_state(_dummy_settings())
        prev_state["positions"]["SPY"]["last_stop_signal_date"] = "2026-11-20"  # 仍在 10 日冷静期内
        lb.save_state(prev_state)
        self._write_plan(
            is_first_friday_of_month=True,
            desired_active_symbols=["SPY"],
            target_weights_if_active={"SPY": 0.5, "SMH": 0.0, "SCHD": 0.0, "GLD": 0.0},
            intents=[],
        )
        # 微尘涨过 $5（0.011 * 500 = $5.50），占比极低触发 REBALANCE_ADD -> 必须被冷静期拦截！
        fake = FakeBinanceClient(cash_usdc="1000", holdings={"SPY": "0.011"})
        mon_et = datetime(2026, 11, 30, 9, 40, tzinfo=ET_TZ)
        with patch.object(lb, "BinanceStocksClient", return_value=fake), patch.object(lb, "datetime") as mdt:
            mdt.now.return_value = mon_et
            lb.run_execute_mode(_dummy_settings(), True, False, "rcd_reb")
        self.assertEqual(len(fake.placed_orders), 0)

    # 19. 首周五 REBALANCE_TRIM 拆单续跑绝不重复扣减历史成交！
    def test_19_rebalance_trim_retry_does_not_double_subtract(self):
        self._write_plan(
            is_first_friday_of_month=True,
            desired_active_symbols=["SPY"],
            target_weights_if_active={"SPY": 0.25, "SMH": 0.25, "SCHD": 0.25, "GLD": 0.25},
            intents=[],
        )
        # 持仓 4 股 SPY ($2000), 现金 $0 -> 目标 25% = $500(1股), 应减 3 股 ($1500)
        fake = FakeBinanceClient(cash_usdc="0", holdings={"SPY": "4"})
        fail_2nd = {"done": False}
        def hook(cli, rec):
            if len(cli.placed_orders) == 2 and not fail_2nd["done"]:
                fail_2nd["done"] = True
                raise bc.BinanceAPIError(400, -1015, "rate limit", "/sapi/v1/equity/order/place")
            q = Decimal(rec["qty"]); p = Decimal(rec["price"])
            cli.holdings["SPY"] = max(Decimal("0"), cli.holdings["SPY"] - q)
            cli.cash += q * p * Decimal("0.999")
            cli.order_details[rec["orderId"]] = {"orderId": rec["orderId"], "status": "FILLED", "filledQty": rec["qty"], "avgFilledPrice": rec["price"]}
            return {"status": "S", "orderId": rec["orderId"], "clientOrderId": rec["clientOrderId"]}
        fake.on_place_hook = hook
        mon_et = datetime(2026, 11, 30, 9, 40, tzinfo=ET_TZ)
        with patch.object(lb, "BinanceStocksClient", return_value=fake), patch.object(lb, "datetime") as mdt:
            mdt.now.return_value = mon_et
            lb.run_execute_mode(_dummy_settings(max_order_usd=1000.0), True, False, "rt1")
            lb.run_execute_mode(_dummy_settings(max_order_usd=1000.0), True, False, "rt2")
        # 两轮合起来应精准减到约 1 股（绝不是剩 2 股多！）
        self.assertLess(fake.holdings["SPY"], Decimal("1.15"))

    # 20. 窗口外（11:02 ET）或缺计划文件时，全局对账仍必须执行！
    def test_20_global_reconcile_runs_even_outside_rth_or_without_plan(self):
        prev_state = lb.load_or_init_state(_dummy_settings())
        prev_state["plan_executions"]["plan_20261127"] = {
            "BUY:SCHD:NEW_ENTRY": {
                "symbol": "SCHD", "side": "BUY", "status": "PENDING_RECONCILE",
                "client_order_id": "v2_late_cid_1234567890123456789012", "order_id": "ord_late",
                "limit_price": "35.69", "requested_qty": "10", "filled_qty": "0",
                "is_stop_loss": False, "signal_date": "2026-11-27",
            }
        }
        lb.save_state(prev_state)
        # 刻意不写 pending_plan.json，且时间是周一 11:02 ET（RTH 窗口外）
        fake = FakeBinanceClient(cash_usdc="1143", holdings={"SCHD": "10"})
        fake.order_details["ord_late"] = {"orderId": "ord_late", "status": "FILLED", "filledQty": "10", "avgFilledPrice": "35.69"}
        late_et = datetime(2026, 11, 30, 11, 2, tzinfo=ET_TZ)
        with patch.object(lb, "BinanceStocksClient", return_value=fake), patch.object(lb, "datetime") as mdt:
            mdt.now.return_value = late_et
            lb.run_execute_mode(_dummy_settings(), True, False, "rlate")
        st_saved = json.loads(self.state_path.read_text())
        self.assertEqual(st_saved["plan_executions"]["plan_20261127"]["BUY:SCHD:NEW_ENTRY"]["status"], "DONE")

    # 21. 待处理现金分红(PENDING DIVIDEND)绝不阻塞持仓重建与止损！
    def test_21_pending_cash_dividend_does_not_block_reconstruction(self):
        cli = bc.BinanceStocksClient(_dummy_settings())
        with patch.object(cli, "get_trade_history_page", return_value={
            "total": 1, "page": 1, "size": 100,
            "rows": [{"executionId": "e1", "symbol": "SPY", "side": "BUY", "qty": "2", "price": "500", "executionAt": 1735736400000}],
        }), patch.object(cli, "get_all_corp_actions", return_value=[
            {"id": "d_pend", "symbol": "SPY", "type": "DIVIDEND", "amount": "1.75", "status": "PENDING", "createTime": 1735800000000},
        ]), patch.object(cli, "get_all_tokenized_history", return_value=[]):
            res = cli.reconstruct_equity_positions_detailed(target_symbols=["SPY"])
            self.assertEqual(res["SPY"]["shares"], Decimal("2"))

    # 22. 周一 PARTIAL 后周二 09:38 允许 T+1 续买 + 旧版 v2.0 无 status 周锁默认按 COMPLETED 拦截
    def test_22_tuesday_partial_resume_and_legacy_v20_week_lock(self):
        # 场景 A：旧版 v2.0 周锁（无 status 字段）应直接跳过不发单
        s_old = lb.load_or_init_state(_dummy_settings())
        s_old["executed_weeks"]["2026-W49"] = {"executed_at_et": "2026-11-30 09:38:00", "plan_id": "plan_20261127"}
        lb.save_state(s_old)
        self._write_plan(intents=[{
            "intent_key": "BUY:SCHD:NEW_ENTRY", "symbol": "SCHD", "name": "美股红利低波ETF",
            "side": "BUY", "action_type": "NEW_ENTRY", "target_weight": 0.25,
            "target_usd": 375.0, "ref_close": 35.61, "reason": "站上买线", "is_stop_loss": False,
        }])
        fake = FakeBinanceClient(cash_usdc="1500")
        mon_et = datetime(2026, 11, 30, 9, 40, tzinfo=ET_TZ)
        with patch.object(lb, "BinanceStocksClient", return_value=fake), patch.object(lb, "datetime") as mdt:
            mdt.now.return_value = mon_et
            lb.run_execute_mode(_dummy_settings(), True, False, "rlegacy")
        self.assertEqual(len(fake.placed_orders), 0)

        # 场景 B：周一 PARTIAL -> 周二 09:38 现金到账后允许续买完成！
        s_part = lb.load_or_init_state(_dummy_settings())
        s_part["executed_weeks"]["2026-W49"] = {"status": "PARTIAL", "plan_id": "plan_20261127"}
        lb.save_state(s_part)
        tue_et = datetime(2026, 12, 1, 9, 38, tzinfo=ET_TZ)
        with patch.object(lb, "BinanceStocksClient", return_value=fake), patch.object(lb, "datetime") as mdt:
            mdt.now.return_value = tue_et
            lb.run_execute_mode(_dummy_settings(), True, False, "rtue_resume")
        self.assertEqual(len(fake.placed_orders), 1)

    # 23. 拆单跨过 11:00 ET 时每笔发单前复检立刻停发！
    def test_23_slicing_stops_when_clock_passes_1100_et(self):
        self._write_plan(desired_active_symbols=[], intents=[{
            "intent_key": "SELL:SPY:EXIT_STOP_LOSS", "symbol": "SPY", "name": "标普500ETF",
            "side": "SELL", "action_type": "EXIT_STOP_LOSS", "sell_all": True,
            "target_weight": 0.0, "target_usd": 2500.0, "ref_close": 500.0, "reason": "ATR止损", "is_stop_loss": True,
        }])
        fake = FakeBinanceClient(cash_usdc="100", holdings={"SPY": "5"})
        cur_time = {"dt": datetime(2026, 11, 30, 10, 59, tzinfo=ET_TZ)}
        def hook_advance_clock(cli, rec):
            # 第 1 笔发完后，时钟跳到 11:02 ET（超出 11:00 窗口）
            q = Decimal(rec["qty"]); p = Decimal(rec["price"])
            cli.holdings["SPY"] = max(Decimal("0"), cli.holdings["SPY"] - q)
            cli.cash += q * p * Decimal("0.999")
            cli.order_details[rec["orderId"]] = {"orderId": rec["orderId"], "status": "FILLED", "filledQty": rec["qty"], "avgFilledPrice": rec["price"]}
            cur_time["dt"] = datetime(2026, 11, 30, 11, 2, tzinfo=ET_TZ)
            return {"status": "S", "orderId": rec["orderId"], "clientOrderId": rec["clientOrderId"]}
        fake.on_place_hook = hook_advance_clock
        with patch.object(lb, "BinanceStocksClient", return_value=fake), patch.object(lb, "datetime") as mdt:
            mdt.now.side_effect = lambda tz=None: cur_time["dt"]
            lb.run_execute_mode(_dummy_settings(max_order_usd=1000.0), True, False, "r1102")
        # 仅发了第 1 笔，跨过 11:00 后立即停发第 2/3 笔！
        self.assertEqual(len(fake.placed_orders), 1)

    # 24. P1#1: 对账写完状态后审计写入异常，冷静期与股数已原子落盘，绝不丢失冷静期！
    def test_24_reconcile_atomic_cooldown_survives_audit_crash(self):
        prev_state = lb.load_or_init_state(_dummy_settings())
        prev_state["positions"]["SPY"]["shares"] = "2"
        prev_state["plan_executions"]["plan_20261120"] = {
            "SELL:SPY:EXIT_STOP_LOSS:s0": {
                "symbol": "SPY", "side": "SELL", "status": "PENDING_RECONCILE",
                "client_order_id": "v2_atom_cid_1234567890123456789012", "order_id": "ord_atom",
                "limit_price": "499.00", "requested_qty": "1", "filled_qty": "0",
                "is_stop_loss": True, "signal_date": "2026-11-20",
            }
        }
        lb.save_state(prev_state)
        fake = FakeBinanceClient(cash_usdc="1500", holdings={})
        fake.order_details["ord_atom"] = {"orderId": "ord_atom", "status": "FILLED", "filledQty": "1", "avgFilledPrice": "499.00"}
        with patch.object(lb, "append_audit", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                lb._reconcile_all_unfinished_intents(fake, prev_state, datetime(2026, 11, 30, 9, 40, tzinfo=ET_TZ), "ra", "execute:LIVE", [])
        st_saved = json.loads(self.state_path.read_text())
        self.assertEqual(st_saved["positions"]["SPY"]["shares"], "0")
        self.assertEqual(st_saved["positions"]["SPY"]["last_stop_signal_date"], "2026-11-20")

    # 25. P1#2: 对账时权威持仓重建失败 -> 必须 fail-closed 保持 PENDING_RECONCILE，绝不回退脏本地股数！
    def test_25_reconcile_fails_closed_when_holdings_sync_fails(self):
        prev_state = lb.load_or_init_state(_dummy_settings())
        prev_state["positions"]["SPY"]["shares"] = "2"  # 脏本地
        prev_state["plan_executions"]["plan_20261120"] = {
            "SELL:SPY:EXIT_STOP_LOSS:s0": {
                "symbol": "SPY", "side": "SELL", "status": "PENDING_RECONCILE",
                "client_order_id": "v2_fail_cid_1234567890123456789012", "order_id": "ord_f",
                "limit_price": "499.00", "requested_qty": "1", "filled_qty": "0",
                "is_stop_loss": True, "signal_date": "2026-11-20",
            }
        }
        lb.save_state(prev_state)
        fake = FakeBinanceClient(cash_usdc="1500", holdings={})
        fake.order_details["ord_f"] = {"orderId": "ord_f", "status": "FILLED", "filledQty": "1", "avgFilledPrice": "499.00"}
        with patch.object(fake, "reconstruct_equity_holdings", side_effect=RuntimeError("API 500")):
            ok = lb._reconcile_all_unfinished_intents(fake, prev_state, datetime(2026, 11, 30, 9, 40, tzinfo=ET_TZ), "rf", "execute:LIVE", [])
        self.assertFalse(ok)
        st_saved = json.loads(self.state_path.read_text())
        self.assertEqual(st_saved["plan_executions"]["plan_20261120"]["SELL:SPY:EXIT_STOP_LOSS:s0"]["status"], "PENDING_RECONCILE")

    # 26. P1#3: 周一拆卖首笔查单断网退出 -> 保存 PARTIAL，周二 09:38 成功对账并续卖剩余 3.0962 股！
    def test_26_monday_unresolved_sell_saves_partial_and_tuesday_resumes(self):
        self._write_plan(desired_active_symbols=[], intents=[{
            "intent_key": "SELL:SPY:EXIT_STOP_LOSS", "symbol": "SPY", "name": "标普500ETF",
            "side": "SELL", "action_type": "EXIT_STOP_LOSS", "sell_all": True,
            "target_weight": 0.0, "target_usd": 2500.0, "ref_close": 500.0, "reason": "ATR止损", "is_stop_loss": True,
        }])
        fake = FakeBinanceClient(cash_usdc="100", holdings={"SPY": "5"})
        drop_first = {"hit": False}
        def flaky_detail(cli, oid, cid):
            if not drop_first["hit"]:
                drop_first["hit"] = True
                raise ConnectionError("poll dropped on Monday")
            return cli.order_details[oid or cid]
        fake.on_detail_hook = flaky_detail
        mon_et = datetime(2026, 11, 30, 10, 15, tzinfo=ET_TZ)
        tue_et = datetime(2026, 12, 1, 9, 38, tzinfo=ET_TZ)
        with patch.object(lb, "BinanceStocksClient", return_value=fake), patch.object(lb, "datetime") as mdt:
            mdt.now.return_value = mon_et
            lb.run_execute_mode(_dummy_settings(max_order_usd=1000.0), True, False, "rmon")
            st1 = json.loads(self.state_path.read_text())
            self.assertEqual(st1["executed_weeks"]["2026-W49"]["status"], "PARTIAL")
            # 周二 09:38 续跑：先对账第 1 笔，再继续卖完剩余 3.0962 股！
            mdt.now.return_value = tue_et
            lb.run_execute_mode(_dummy_settings(max_order_usd=1000.0), True, False, "rtue")
        self.assertLess(fake.holdings["SPY"], Decimal("0.01"))
        st2 = json.loads(self.state_path.read_text())
        self.assertEqual(st2["executed_weeks"]["2026-W49"]["status"], "COMPLETED")

    # 27. P2#4: probe_binance.py 对空报价或倒挂盘口(Bid=500, Ask=499)必须非零退出！
    def test_27_probe_exits_nonzero_on_crossed_or_empty_quote(self):
        import probe_binance as pb
        fake = FakeBinanceClient(
            cash_usdc="1500",
            quotes={
                "SPY": {"bidPrice": "500.00", "askPrice": "499.00"},  # 倒挂！
                "SMH": None,                                         # 空报价！
                "SCHD": {"bidPrice": "0", "askPrice": "0"},          # 零价！
                "GLD": {"bidPrice": "250.00", "askPrice": "250.05"},
                "SGOV": {"bidPrice": "100.70", "askPrice": "100.75"},
            },
        )
        fake.get_server_time = lambda: int(datetime.now().timestamp() * 1000)
        fake.get_spot_usdc_balance = lambda: {"free": Decimal("0"), "locked": Decimal("0"), "total": Decimal("0")}
        fake.reconstruct_equity_positions_detailed = lambda target_symbols=None: {}
        with patch.object(pb, "load_runtime_settings", return_value=_dummy_settings()), \
             patch.object(pb, "BinanceStocksClient", return_value=fake):
            with self.assertRaises(SystemExit) as cm:
                pb.main()
            self.assertEqual(cm.exception.code, 1)

    # 28. Simple Earn 自动存取闭环：全额在活期 -> 买入前精确赎回差额 -> 买完剩余闲置自动存回活期！
    def test_28_simple_earn_auto_redeem_before_buy_and_sweep_after(self):
        self._write_plan(intents=[{
            "intent_key": "BUY:SCHD:NEW_ENTRY", "symbol": "SCHD", "name": "美股红利低波ETF",
            "side": "BUY", "action_type": "NEW_ENTRY", "target_weight": 0.40,
            "target_usd": 600.0, "ref_close": 35.61, "reason": "站上MA200+2%", "is_stop_loss": False,
        }])
        # 钱全部在活期里 ($1500), CARD 可用 $0 -> 应自动赎回 ~$604 到 CARD 买 SCHD (~$600)，不把活期剩余 $896 误判缺失
        fake = FakeBinanceClient(cash_usdc="0", earn_usdc="1500")
        mon_et = datetime(2026, 11, 30, 9, 40, tzinfo=ET_TZ)
        with patch.object(lb, "BinanceStocksClient", return_value=fake), patch.object(lb, "datetime") as mdt:
            mdt.now.return_value = mon_et
            lb.run_execute_mode(_dummy_settings(auto_earn_idle_usdc=True), True, False, "rearn1")
        self.assertEqual(len(fake.earn_redeems), 1)
        self.assertEqual(len(fake.placed_orders), 1)
        # 买入后 CARD 剩余很少（<$10）不会误申购；若本来 CARD 有 $1500，则剩余 ~$900 自动存入活期！
        fake2 = FakeBinanceClient(cash_usdc="1500", earn_usdc="0")
        self.state_path.unlink()
        with patch.object(lb, "BinanceStocksClient", return_value=fake2), patch.object(lb, "datetime") as mdt:
            mdt.now.return_value = mon_et
            lb.run_execute_mode(_dummy_settings(auto_earn_idle_usdc=True), True, False, "rearn2")
        self.assertEqual(len(fake2.earn_redeems), 0)
        self.assertEqual(len(fake2.earn_subscribes), 1)
        self.assertGreater(float(fake2.earn), 850.0)

    # 29. AUTO_EARN_IDLE_USDC=False 时绝不自动赎回或申购活期
    def test_29_auto_earn_disabled_never_touches_simple_earn(self):
        self._write_plan(intents=[{
            "intent_key": "BUY:SCHD:NEW_ENTRY", "symbol": "SCHD", "name": "美股红利低波ETF",
            "side": "BUY", "action_type": "NEW_ENTRY", "target_weight": 0.40,
            "target_usd": 600.0, "ref_close": 35.61, "reason": "站上MA200+2%", "is_stop_loss": False,
        }])
        fake = FakeBinanceClient(cash_usdc="1500", earn_usdc="0")
        mon_et = datetime(2026, 11, 30, 9, 40, tzinfo=ET_TZ)
        with patch.object(lb, "BinanceStocksClient", return_value=fake), patch.object(lb, "datetime") as mdt:
            mdt.now.return_value = mon_et
            lb.run_execute_mode(_dummy_settings(auto_earn_idle_usdc=False), True, False, "rearn_off")
        self.assertEqual(len(fake.earn_redeems), 0)
        self.assertEqual(len(fake.earn_subscribes), 0)

    # 30. DRY-RUN 模式下绝不调用真实活期赎回/申购接口
    def test_30_dry_run_never_calls_real_earn_apis(self):
        self._write_plan(intents=[{
            "intent_key": "BUY:SCHD:NEW_ENTRY", "symbol": "SCHD", "name": "美股红利低波ETF",
            "side": "BUY", "action_type": "NEW_ENTRY", "target_weight": 0.40,
            "target_usd": 600.0, "ref_close": 35.61, "reason": "站上MA200+2%", "is_stop_loss": False,
        }])
        fake = FakeBinanceClient(cash_usdc="100", earn_usdc="1400")
        mon_et = datetime(2026, 11, 30, 9, 40, tzinfo=ET_TZ)
        with patch.object(lb, "BinanceStocksClient", return_value=fake), patch.object(lb, "datetime") as mdt:
            mdt.now.return_value = mon_et
            lb.run_execute_mode(_dummy_settings(auto_earn_idle_usdc=True), False, False, "rearn_dry")
        self.assertEqual(len(fake.earn_redeems), 0)
        self.assertEqual(len(fake.earn_subscribes), 0)
        self.assertEqual(len(fake.placed_orders), 0)

    # 31. 点差护栏买卖分离：0.8% 宽点差下拦截 BUY 与 REBALANCE_TRIM，但放行止损/清仓 SELL；>1.5% 极端坏报价仍拦截
    def test_31_spread_guardrail_allows_exit_sell_but_blocks_buy_and_extreme_bad_quote(self):
        mon_et = datetime(2026, 11, 30, 9, 40, tzinfo=ET_TZ)
        # (a) 0.8% 点差：止损清仓放行，买入被拦
        self._write_plan(intents=[
            {
                "intent_key": "SELL:SMH:EXIT_STOP_LOSS", "symbol": "SMH", "name": "美国半导体ETF",
                "side": "SELL", "action_type": "EXIT_STOP_LOSS", "target_weight": 0.0,
                "target_usd": 400.0, "ref_close": 200.0, "reason": "触发4.5xATR移动止损", "is_stop_loss": True,
            },
            {
                "intent_key": "BUY:SPY:NEW_ENTRY", "symbol": "SPY", "name": "标普500ETF",
                "side": "BUY", "action_type": "NEW_ENTRY", "target_weight": 0.40,
                "target_usd": 600.0, "ref_close": 500.0, "reason": "站上MA200+2%", "is_stop_loss": False,
            },
        ])
        fake = FakeBinanceClient(
            cash_usdc="1500",
            holdings={"SMH": "2"},
            quotes={
                "SMH": {"bidPrice": "199.20", "askPrice": "200.80"},  # spread = 0.80%
                "SPY": {"bidPrice": "498.00", "askPrice": "502.00"},  # spread = 0.80%
                "SCHD": {"bidPrice": "35.60", "askPrice": "35.62"},
                "GLD": {"bidPrice": "250.00", "askPrice": "250.05"},
            },
        )
        with patch.object(lb, "BinanceStocksClient", return_value=fake), patch.object(lb, "datetime") as mdt:
            mdt.now.return_value = mon_et
            lb.run_execute_mode(_dummy_settings(auto_earn_idle_usdc=False), True, False, "rspread1")
        self.assertEqual([(o["symbol"], o["side"]) for o in fake.placed_orders], [("SMH", "SELL")])

        # (b) 2.0% 极端坏报价：止损清仓亦受 1.5% 极端保护线拦截
        self.state_path.unlink()
        self._write_plan(intents=[{
            "intent_key": "SELL:SMH:EXIT_STOP_LOSS", "symbol": "SMH", "name": "美国半导体ETF",
            "side": "SELL", "action_type": "EXIT_STOP_LOSS", "target_weight": 0.0,
            "target_usd": 400.0, "ref_close": 200.0, "reason": "触发4.5xATR移动止损", "is_stop_loss": True,
        }])
        fake2 = FakeBinanceClient(
            cash_usdc="1500",
            holdings={"SMH": "2"},
            quotes={
                "SMH": {"bidPrice": "198.00", "askPrice": "202.00"},  # spread = 2.00%
                "SPY": {"bidPrice": "500.00", "askPrice": "500.10"},
                "SCHD": {"bidPrice": "35.60", "askPrice": "35.62"},
                "GLD": {"bidPrice": "250.00", "askPrice": "250.05"},
            },
        )
        with patch.object(lb, "BinanceStocksClient", return_value=fake2), patch.object(lb, "datetime") as mdt:
            mdt.now.return_value = mon_et
            lb.run_execute_mode(_dummy_settings(auto_earn_idle_usdc=False), True, False, "rspread2")
        self.assertEqual(fake2.placed_orders, [])


if __name__ == "__main__":
    unittest.main()
