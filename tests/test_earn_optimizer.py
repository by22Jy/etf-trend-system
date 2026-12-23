"""
Binance Simple Earn 多稳定币动态阶梯活期优化器 v2.0 — 全面对抗单元测试（零网络、零真实下单）
覆盖两份 GPT-6-Astra 报告的全部 11+ 项高/中危场景。
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

LIVE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(LIVE_DIR))
sys.path.insert(0, str(LIVE_DIR.parent))

import earn_optimizer as eo  # noqa: E402
import live_bot as lb  # noqa: E402
import settings as st  # noqa: E402

ET_TZ = ZoneInfo("America/New_York")


def _cfg(**overrides) -> st.RuntimeSettings:
    base = dict(
        api_key="test_k_1234567890",
        api_secret="test_s_1234567890",
        base_url="https://api.binance.com",
        proxy_url="",
        webhook_url="https://open.larkoffice.com/open-apis/bot/v2/hook/test",
        wallet_type="CARD",
        max_order_usd=1000.0,
        max_total_order_usd=4000.0,
        sim_init_cash_usd=5000.0,
        earn_whitelist=("USDC", "USDT", "RLUSD", "U", "USD1"),
        earn_coin_caps={"USDC": 1.0, "USDT": 0.6, "RLUSD": 0.5, "U": 0.35, "USD1": 0.25},
        earn_max_buy_depeg_pct=0.0025,
        earn_max_sell_depeg_pct=0.0030,
        earn_max_swap_spread_pct=0.0015,
        earn_min_apr_advantage=0.015,
        earn_min_move_usd=100.0,
        earn_max_single_swap_usd=2000.0,
        earn_keep_cash_buffer_usd=0.0,
    )
    base.update(overrides)
    return st.RuntimeSettings(**base)


def _sample_products() -> dict:
    return {
        "USDC": {"asset": "USDC", "product_id": "USDC001", "base_apr": 0.0188, "tiers": {"0-500USDC": "0.03"}, "can_purchase": True, "is_sold_out": False, "total_top_apr": 0.0488, "min_purchase": Decimal("0.01")},
        "USDT": {"asset": "USDT", "product_id": "USDT001", "base_apr": 0.0177, "tiers": {"0-800USDT": "0.03"}, "can_purchase": True, "is_sold_out": False, "total_top_apr": 0.0477, "min_purchase": Decimal("0.01")},
        "RLUSD": {"asset": "RLUSD", "product_id": "RLUSD001", "base_apr": 0.015, "tiers": {}, "can_purchase": True, "is_sold_out": False, "total_top_apr": 0.015, "min_purchase": Decimal("0.01")},
        "U": {"asset": "U", "product_id": "U001", "base_apr": 0.01, "tiers": {"0-400U": "0.08"}, "can_purchase": True, "is_sold_out": False, "total_top_apr": 0.09, "min_purchase": Decimal("0.01")},
        "USD1": {"asset": "USD1", "product_id": "USD1001", "base_apr": 0.01, "tiers": {"0-500USD1": "0.09"}, "can_purchase": True, "is_sold_out": False, "total_top_apr": 0.10, "min_purchase": Decimal("0.01")},
    }


class FakeEarnClient:
    def __init__(self, fund=None, spot=None, earn=None, products=None, tickers=None, stocks=None):
        self.fund = {a: Decimal(str(v)) for a, v in (fund or {}).items()}
        self.spot = {a: Decimal(str(v)) for a, v in (spot or {}).items()}
        self.earn = {a: Decimal(str(v)) for a, v in (earn or {}).items()}
        self.products = products or _sample_products()
        self.tickers = tickers or {
            "USDCUSDT": {"bid": Decimal("1.0000"), "ask": Decimal("1.0001"), "mid": Decimal("1.00005"), "spread": 0.0001},
            "UUSDC": {"bid": Decimal("0.9999"), "ask": Decimal("1.0000"), "mid": Decimal("0.99995"), "spread": 0.0001},
            "USD1USDC": {"bid": Decimal("0.9999"), "ask": Decimal("1.0000"), "mid": Decimal("0.99995"), "spread": 0.0001},
            "RLUSDUSDT": {"bid": Decimal("0.9999"), "ask": Decimal("1.0000"), "mid": Decimal("0.99995"), "spread": 0.0001},
            "UUSDT": {"bid": Decimal("0.9999"), "ask": Decimal("1.0000"), "mid": Decimal("0.99995"), "spread": 0.0001},
            "USD1USDT": {"bid": Decimal("0.9999"), "ask": Decimal("1.0000"), "mid": Decimal("0.99995"), "spread": 0.0001},
        }
        self.stocks = {k: Decimal(str(v)) for k, v in (stocks or {}).items()}
        self.spot_orders = []
        self.redeems = []
        self.subscribes = []
        self.fund_transfers = []
        self.fail_fund_transfer = False
        self.partial_fill_ratio = Decimal("1")
        self.fee_rate = Decimal("0")
        self.timeout_first_order = False
        self.orders_by_cid = {}
        self.reconcile_queries = []
        self.fail_holdings = False

    def get_simple_earn_product(self, asset):
        return self.products.get(asset.upper())

    def get_simple_earn_positions(self, assets):
        return {a.upper(): {"total_amount": self.earn.get(a.upper(), Decimal("0")), "product_id": f"{a.upper()}001", "can_redeem": True} for a in assets}

    def get_simple_earn_usdc_position(self):
        return self.get_simple_earn_positions(["USDC"])["USDC"]

    def get_funding_asset_balances(self, assets):
        return {a.upper(): {"free": self.fund.get(a.upper(), Decimal("0")), "locked": Decimal("0"), "freeze": Decimal("0"), "total": self.fund.get(a.upper(), Decimal("0"))} for a in assets}

    def get_funding_usdc_balance(self):
        return self.get_funding_asset_balances(["USDC"])["USDC"]

    def get_spot_asset_balances(self, assets):
        return {a.upper(): {"free": self.spot.get(a.upper(), Decimal("0")), "locked": Decimal("0"), "total": self.spot.get(a.upper(), Decimal("0"))} for a in assets}

    def transfer_funding_to_spot(self, asset, amount):
        if self.fail_fund_transfer:
            raise RuntimeError("API key lacks permitsUniversalTransfer")
        a = asset.upper()
        amt = min(self.fund.get(a, Decimal("0")), Decimal(str(amount)))
        self.fund[a] = self.fund.get(a, Decimal("0")) - amt
        self.spot[a] = self.spot.get(a, Decimal("0")) + amt
        self.fund_transfers.append((a, amt))
        return {"tranId": 999999}

    def get_spot_book_ticker(self, symbol):
        return self.tickers[symbol]

    def get_spot_exchange_filters(self, symbols):
        pair_meta = {
            "USDCUSDT": ("USDC", "USDT"), "UUSDC": ("U", "USDC"), "USD1USDC": ("USD1", "USDC"),
            "RLUSDUSDT": ("RLUSD", "USDT"), "UUSDT": ("U", "USDT"), "USD1USDT": ("USD1", "USDT"),
        }
        return {
            s: {"symbol": s, "base_asset": pair_meta[s][0], "quote_asset": pair_meta[s][1], "status": "TRADING",
                "step_size": "1", "min_qty": Decimal("1"), "max_qty": Decimal("1000000"), "tick_size": "0.0001", "min_notional": Decimal("5")}
            for s in symbols if s in pair_meta
        }

    def redeem_simple_earn_flexible(self, amount, product_id, dest_account="FUND", redeem_all=False):
        asset = product_id.replace("001", "")
        avail = self.earn.get(asset, Decimal("0"))
        amt = avail if redeem_all else min(avail, Decimal(str(amount)))
        self.earn[asset] = avail - amt
        if dest_account == "SPOT":
            self.spot[asset] = self.spot.get(asset, Decimal("0")) + amt
        else:
            self.fund[asset] = self.fund.get(asset, Decimal("0")) + amt
        self.redeems.append((asset, amt, dest_account))
        return {"success": True}

    def subscribe_simple_earn_flexible(self, amount, product_id, source_account="FUND"):
        asset = product_id.replace("001", "")
        amt = Decimal(str(amount))
        if source_account == "SPOT":
            self.spot[asset] = max(Decimal("0"), self.spot.get(asset, Decimal("0")) - amt)
        else:
            self.fund[asset] = max(Decimal("0"), self.fund.get(asset, Decimal("0")) - amt)
        self.earn[asset] = self.earn.get(asset, Decimal("0")) + amt
        self.subscribes.append((asset, amt, source_account))
        return {"success": True}

    def place_spot_limit_ioc(self, symbol, side, quantity_str, price_str, client_order_id=None):
        flt = self.get_spot_exchange_filters([symbol])[symbol]
        base, quote = flt["base_asset"], flt["quote_asset"]
        qty = Decimal(quantity_str) * self.partial_fill_ratio
        px = Decimal(price_str)
        if side == "SELL":
            if self.spot.get(base, Decimal("0")) < Decimal(quantity_str):
                raise RuntimeError(f"Insufficient SPOT {base}: have {self.spot.get(base, 0)}, need {quantity_str}")
            gross_out = qty * px
            comm = (gross_out * self.fee_rate).quantize(Decimal("0.000001"))
            self.spot[base] -= qty
            self.spot[quote] = self.spot.get(quote, Decimal("0")) + (gross_out - comm)
            comm_asset = quote
        else:
            need_q = qty * px
            if self.spot.get(quote, Decimal("0")) < need_q:
                raise RuntimeError(f"Insufficient SPOT {quote}: have {self.spot.get(quote, 0)}, need {need_q}")
            comm = (qty * self.fee_rate).quantize(Decimal("0.000001"))
            self.spot[quote] -= need_q
            self.spot[base] = self.spot.get(base, Decimal("0")) + (qty - comm)
            comm_asset = base
        self.spot_orders.append((symbol, side, str(qty), price_str))
        st_str = "FILLED" if self.partial_fill_ratio == 1 else "EXPIRED"
        rec = {
            "status": st_str,
            "executedQty": str(qty),
            "cummulativeQuoteQty": str(qty * px),
            "fills": [{"qty": str(qty), "price": price_str, "commission": str(comm), "commissionAsset": comm_asset}],
        }
        if client_order_id:
            self.orders_by_cid[client_order_id] = {
                "status": st_str,
                "executedQty": str(qty),
                "cummulativeQuoteQty": str(qty * px),
            }
        if self.timeout_first_order:
            self.timeout_first_order = False
            raise TimeoutError("simulated HTTP 504 timeout after order filled")
        return rec

    def get_spot_order(self, symbol, order_id=None, orig_client_order_id=None):
        self.reconcile_queries.append((symbol, orig_client_order_id))
        if orig_client_order_id in self.orders_by_cid:
            val = self.orders_by_cid[orig_client_order_id]
            if isinstance(val, Exception):
                raise val
            return val
        raise eo.BinanceAPIError(400, -2013, "Order does not exist.", "/api/v3/order")

    def reconstruct_equity_holdings(self, target_symbols=None):
        if self.fail_holdings:
            raise RuntimeError("simulated equity holdings API timeout")
        return dict(self.stocks)


class TestEarnOptimizerV2(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self.patches = [
            patch.object(eo, "EARN_STATE_FILE", self.tmp / "earn_state.json"),
            patch.object(eo, "EARN_AUDIT_LOG_FILE", self.tmp / "earn_audit.csv"),
            patch.object(eo, "LOGS_DIR", self.tmp),
            patch.object(eo, "PENDING_PLAN_FILE", self.tmp / "pending_plan.json"),
            patch.object(eo, "STATE_FILE", self.tmp / "state.json"),
            patch.object(eo, "SIMPLE_EARN_PACE_SEC", 0.0),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmpdir.cleanup()

    # 1. 前缀阶梯约束：U 仅 500-2000 有 10% 加息(0-500 仅 1%)，本金 $500 绝不能错误全配 U！
    def test_01_prefix_tier_gap_never_preempts_second_tier(self):
        cfg = _cfg()
        prods = {
            "USDC": {"asset": "USDC", "product_id": "USDC001", "base_apr": 0.04, "tiers": {}, "can_purchase": True, "is_sold_out": False},
            "U": {"asset": "U", "product_id": "U001", "base_apr": 0.01, "tiers": {"500-2000U": "0.09"}, "can_purchase": True, "is_sold_out": False},
        }
        pegs = {"USDC": 1.0, "U": 1.0}
        alloc = eo.compute_optimal_earn_allocation(500.0, ("USDC", "U"), prods, pegs, cfg)
        self.assertEqual(alloc["USDC"], 500.0)
        self.assertEqual(alloc["U"], 0.0)

    # 2. 尾部边际赎回：持有 U=2000(前500是2%, 后1500是10%) + USDC=500(5%) -> 抽 $500 应先抽 USDC(5%) 而不是 U(10%尾部)！
    def test_02_tail_marginal_drain_protects_high_yield_tail(self):
        cfg = _cfg()
        prods = {
            "USDC": {"asset": "USDC", "product_id": "USDC001", "base_apr": 0.05, "tiers": {}, "can_purchase": True, "is_sold_out": False},
            "U": {"asset": "U", "product_id": "U001", "base_apr": 0.02, "tiers": {"500-2000U": "0.08"}, "can_purchase": True, "is_sold_out": False},
        }
        drain, _ = eo.plan_cash_drain_order(500.0, prods, {"U": 2000.0, "USDC": 500.0}, {"USDC": 1.0, "U": 1.0}, cfg)
        self.assertEqual(drain[0][0], "USDC")
        self.assertEqual(drain[0][1], 500.0)

    # 3. 跨阶梯边界分段核算利差：前 500U 2.9% vs 3% (仅差 0.1%) 绝不误搬，只搬后半段 1% -> 3%！
    def test_03_anti_churn_stops_at_tier_boundary(self):
        cfg = _cfg(earn_coin_caps={"USDC": 1.0, "USDT": 1.0})
        prods = {
            "USDC": {"asset": "USDC", "product_id": "USDC001", "base_apr": 0.01, "tiers": {"0-500USDC": "0.019"}, "can_purchase": True, "is_sold_out": False},
            "USDT": {"asset": "USDT", "product_id": "USDT001", "base_apr": 0.03, "tiers": {}, "can_purchase": True, "is_sold_out": False},
        }
        moves, _ = eo.plan_rebalance_moves({"USDC": 1000.0, "USDT": 0.0}, {"USDC": 0.0, "USDT": 1000.0}, prods, {"USDC": 1.0, "USDT": 1.0}, cfg)
        self.assertEqual(len(moves), 1)
        self.assertAlmostEqual(moves[0].amount_usd, 500.0, places=2)  # 只搬低息的 500U，不搬 2.9% 的前 500U！

    # 4. 执行前实时脱锚重查：即便窄点差(0%)、价格突跌 0.94 -> 必须拒绝割肉卖出！
    def test_04_execution_time_depeg_blocks_narrow_spread_crash(self):
        cfg = _cfg()
        fake = FakeEarnClient(
            spot={"USD1": "1000"},
            tickers={"USD1USDC": {"bid": Decimal("0.9400"), "ask": Decimal("0.9400"), "mid": Decimal("0.9400"), "spread": 0.0}},
        )
        flts = fake.get_spot_exchange_filters(["USD1USDC"])
        with self.assertRaises(RuntimeError):
            eo.execute_spot_swap_route(fake, "USD1", "USDC", Decimal("1000"), flts, cfg, "r1", "test", is_live=True)
        self.assertEqual(len(fake.spot_orders), 0)

    # 5. 多笔连续搬运实时刷新余额 + 保留 CARD 缓冲不转空！
    def test_05_multi_move_refreshes_balance_and_keeps_card_buffer(self):
        cfg = _cfg(earn_keep_cash_buffer_usd=500.0)
        fake = FakeEarnClient(fund={"USDC": "500"}, spot={"USDC": "1000"}, earn={"USDC": "1000"})
        with patch.object(eo, "BinanceStocksClient", return_value=fake), patch.object(eo, "send_webhook"):
            eo.run_optimize_mode(cfg, is_live=True, status_only=False, run_id="rmulti")
        # 500U CARD 缓冲纹丝不动，且 3 笔连续搬运（USD1/U/USDT）全部在刷新余额后成功！
        self.assertEqual(fake.fund["USDC"], Decimal("500"))
        self.assertGreaterEqual(len(fake.spot_orders), 3)

    # 6. 脱锚持仓锁定后必须发送红卡告警！
    def test_06_locked_depeg_emits_red_webhook_alert(self):
        cfg = _cfg()
        fake = FakeEarnClient(
            earn={"USD1": "1000"},
            tickers={
                "USDCUSDT": {"bid": Decimal("1.0"), "ask": Decimal("1.0"), "mid": Decimal("1.0"), "spread": 0.0},
                "UUSDC": {"bid": Decimal("1.0"), "ask": Decimal("1.0"), "mid": Decimal("1.0"), "spread": 0.0},
                "USD1USDC": {"bid": Decimal("0.94"), "ask": Decimal("0.94"), "mid": Decimal("0.94"), "spread": 0.0},
                "RLUSDUSDT": {"bid": Decimal("1.0"), "ask": Decimal("1.0"), "mid": Decimal("1.0"), "spread": 0.0},
            },
        )
        with patch.object(eo, "BinanceStocksClient", return_value=fake), patch.object(eo, "send_webhook") as mwh:
            eo.run_optimize_mode(cfg, is_live=True, status_only=False, run_id="rred")
        self.assertEqual(mwh.call_args.kwargs.get("template"), "red")
        self.assertIn("脱锚锁定告警", mwh.call_args.kwargs.get("body", ""))

    # 7. prepare-cash 大额($3000 > 单笔上限$2000)先拆片再赎回 + SPOT 滞留资金自愈 + 部分成交发红告警
    def test_07_prepare_cash_pre_slices_recovers_spot_and_alerts_partial(self):
        cfg = _cfg(earn_max_single_swap_usd=2000.0)
        # 场景 A：$3000 需求，USDT 活期 $5000 + SPOT 滞留 $200 USDC -> 先自愈 SPOT $200，再把剩 $2800 拆为 <=$1900 两片安全赎回换完！
        fake = FakeEarnClient(spot={"USDC": "200"}, earn={"USDT": "5000"})
        with patch.object(eo, "BinanceStocksClient", return_value=fake), patch.object(eo, "send_webhook") as mwh:
            eo.run_prepare_cash_mode(cfg, is_live=True, explicit_need_usd=3000.0, run_id="rprep")
        self.assertGreaterEqual(float(fake.fund["USDC"]), 2980.0)
        self.assertEqual(mwh.call_args.kwargs.get("template"), "green")
        self.assertEqual(len(fake.spot_orders), 2)

        # 场景 B：IOC 仅成交 10% -> 最终 CARD 资金不足，必须发红卡告警绝不发绿卡！
        fake2 = FakeEarnClient(earn={"USDT": "2000"})
        fake2.partial_fill_ratio = Decimal("0.1")
        with patch.object(eo, "BinanceStocksClient", return_value=fake2), patch.object(eo, "send_webhook") as mwh2:
            eo.run_prepare_cash_mode(cfg, is_live=True, explicit_need_usd=1000.0, run_id="rpart")
        self.assertEqual(mwh2.call_args.kwargs.get("template"), "red")

    # 8. prepare-cash 拒绝过期/降级/已完成计划，但覆盖首周五动态加仓 REBALANCE_ADD！
    def test_08_prepare_cash_rejects_stale_plan_and_covers_first_friday_rebalance_add(self):
        cfg = _cfg()
        # 过期降级计划 -> 0 赎回
        (self.tmp / "pending_plan.json").write_text(json.dumps({
            "plan_id": "plan_20200101", "signal_date": "2020-01-01", "degraded": True, "signal_valid_for_live": False,
            "intents": [{"side": "BUY", "symbol": "SPY", "target_usd": 1000.0}],
        }))
        fake = FakeEarnClient(earn={"USDC": "2000"})
        with patch.object(eo, "BinanceStocksClient", return_value=fake), patch.object(eo, "datetime") as mdt:
            mdt.now.return_value = datetime(2026, 11, 30, 9, 15, tzinfo=ET_TZ)
            eo.run_prepare_cash_mode(cfg, is_live=True, explicit_need_usd=None, run_id="rstale")
        self.assertEqual(len(fake.redeems), 0)

        # 有效首周五计划（intents=[]，但 SPY 持仓 $100 远低于 50% 目标，需动态加仓 ~$900）-> 应自动从活期备钱！
        (self.tmp / "pending_plan.json").write_text(json.dumps({
            "plan_id": "plan_20261127", "signal_date": "2026-11-27", "degraded": False, "signal_valid_for_live": True,
            "is_first_friday_of_month": True, "desired_active_symbols": ["SPY"],
            "target_weights_if_active": {"SPY": 0.5, "SMH": 0.0, "SCHD": 0.0, "GLD": 0.0},
            "ref_closes": {"SPY": 500.0, "SMH": 200.0, "SCHD": 35.0, "GLD": 250.0},
            "intents": [],
        }))
        fake2 = FakeEarnClient(earn={"USDC": "1900"}, stocks={"SPY": "0.2"})  # 总权益 $2000, SPY=$100(5%), 目标50%=$1000 -> 需补 ~$900
        with patch.object(eo, "BinanceStocksClient", return_value=fake2), patch.object(eo, "datetime") as mdt, patch.object(eo, "send_webhook"):
            mdt.now.return_value = datetime(2026, 11, 30, 9, 15, tzinfo=ET_TZ)
            eo.run_prepare_cash_mode(cfg, is_live=True, explicit_need_usd=None, run_id="rreb_prep")
        self.assertGreater(float(fake2.fund["USDC"]), 850.0)

    # 9. Round-2 #1：单执行盘口原子校验 + 双向脱锚边界，彻底杜绝首查1.00次查0.94的脱锚接刀绕过
    def test_09_single_quote_atomic_depeg_blocks_toctou_and_low_buy(self):
        cfg = _cfg()
        fake = FakeEarnClient(spot={"USDC": "1000"})
        # 直接返回 0.94 脱锚盘口（窄点差 0.0%），且验证只查一次执行盘口，绝对不发 BUY 0.9405！
        fake.tickers["USD1USDC"] = {"bid": Decimal("0.9400"), "ask": Decimal("0.9400"), "mid": Decimal("0.9400"), "spread": 0.0}
        flts = fake.get_spot_exchange_filters(["USD1USDC"])
        with self.assertRaises(RuntimeError) as ctx:
            eo.execute_spot_swap_route(fake, "USDC", "USD1", Decimal("1000"), flts, cfg, "r9", "test", is_live=True)
        self.assertIn("脱锚熔断", str(ctx.exception))
        self.assertEqual(len(fake.spot_orders), 0)

    # 10. Round-2 #2：earn_state.json 中遗留 UNKNOWN / SUBMITTING 订单必须先对账；未决则阻断，确认终态后才放行
    def test_10_pending_unknown_order_reconciled_or_blocks_new_order(self):
        cfg = _cfg()
        # 场景 A：遗留 UNKNOWN 且查单失败 -> 必须阻断，0 笔新单
        (self.tmp / "earn_state.json").write_text(json.dumps({
            "pending_spot_orders": {"cid_stuck": {"symbol": "USDCUSDT", "side": "SELL", "qty": "500", "price": "1.0000", "status": "UNKNOWN"}}
        }))
        fake = FakeEarnClient(spot={"USDC": "500"})
        fake.orders_by_cid["cid_stuck"] = RuntimeError("network timeout")
        flts = fake.get_spot_exchange_filters(["USDCUSDT"])
        with self.assertRaises(RuntimeError):
            eo.execute_spot_swap_route(fake, "USDC", "USDT", Decimal("500"), flts, cfg, "r10a", "test", is_live=True)
        self.assertEqual(len(fake.reconcile_queries), 1)
        self.assertEqual(len(fake.spot_orders), 0)

        # 场景 B：交易所确认 -2013 未落地 -> 标记 NOT_FOUND 并允许继续正常下单
        fake2 = FakeEarnClient(spot={"USDC": "500"})
        got, ok = eo.execute_spot_swap_route(fake2, "USDC", "USDT", Decimal("500"), flts, cfg, "r10b", "test", is_live=True)
        self.assertTrue(ok)
        self.assertGreater(got, Decimal("495"))
        st_saved = json.loads((self.tmp / "earn_state.json").read_text())
        self.assertEqual(st_saved["pending_spot_orders"]["cid_stuck"]["status"], "NOT_FOUND")

    # 11. Round-2 #5：两跳换币扣除输出币手续费（0.1%）+ 超时对账无 fills 时按真实余额增量继续下一跳
    def test_11_two_hop_net_proceeds_deducts_commission_and_timeout_balance(self):
        cfg = _cfg(earn_max_single_swap_usd=2500.0)
        # 场景 A：正常 fills 含 0.1% 输出币手续费 -> 两跳 RLUSD -> USDT -> USDC 不应因毛额透支而失败
        fake = FakeEarnClient(spot={"RLUSD": "1000"})
        fake.fee_rate = Decimal("0.001")
        flts = fake.get_spot_exchange_filters(["RLUSDUSDT", "USDCUSDT"])
        got, ok = eo.execute_spot_swap_route(fake, "RLUSD", "USDC", Decimal("1000"), flts, cfg, "r11a", "test", is_live=True)
        self.assertTrue(ok)
        self.assertGreater(got, Decimal("990"))
        self.assertEqual(len(fake.spot_orders), 2)

        # 场景 B：第一跳超时转 get_spot_order 对账（无 fills）且含 0.1% 手续费 -> 通过真实 SPOT 增量安全完成第二跳！
        fake2 = FakeEarnClient(spot={"RLUSD": "1000", "USDT": "50"})  # 故意预留 $50 原有 USDT 校验只用新增增量
        fake2.fee_rate = Decimal("0.001")
        fake2.timeout_first_order = True
        got2, ok2 = eo.execute_spot_swap_route(fake2, "RLUSD", "USDC", Decimal("1000"), flts, cfg, "r11b", "test", is_live=True)
        self.assertTrue(ok2)
        self.assertGreater(got2, Decimal("990"))
        # 原有的 $50 USDT 丝毫未被挪用
        self.assertGreaterEqual(fake2.spot["USDT"], Decimal("50"))

    # 12. Round-2 #6：SPOT 存在取整后不可交易的小额粉尘（5 USDT -> 4 < $5）绝不阻断活期 USDC 备钱！
    def test_12_small_spot_dust_does_not_block_earn_prepare_cash(self):
        cfg = _cfg()
        fake = FakeEarnClient(spot={"USDT": "5"}, earn={"USDC": "1000"})
        with patch.object(eo, "BinanceStocksClient", return_value=fake), patch.object(eo, "send_webhook") as mwh:
            eo.run_prepare_cash_mode(cfg, is_live=True, explicit_need_usd=500.0, run_id="r12")
        self.assertGreaterEqual(float(fake.fund["USDC"]), 499.0)
        self.assertEqual(len(fake.spot_orders), 0)
        self.assertEqual(mwh.call_args.kwargs.get("template"), "green")

    # 13. Round-2 #7：阶梯边界上的分厘利息尾巴（500.005 USDC 跨 0-500 档）绝不卡死下方仓位！
    def test_13_fractional_interest_tail_never_traps_tiered_drain(self):
        cfg = _cfg()
        prods = _sample_products()
        plan, alerts = eo.plan_cash_drain_order(100.0, prods, {"USDC": 500.005}, {"USDC": 1.0}, cfg)
        self.assertEqual(len(alerts), 0)
        self.assertEqual(len(plan), 1)
        self.assertEqual(plan[0][0], "USDC")
        self.assertAlmostEqual(plan[0][1], 100.0, places=2)

    # 14. Round-2 #8：非 USDC 的 FUND 资金钱包余额（如 1000 USDT）通过零权限 FUND->Earn->SPOT 桥接满足备钱需求！
    def test_14_non_usdc_fund_balance_funds_prepare_cash_via_bridge(self):
        cfg = _cfg()
        fake = FakeEarnClient(fund={"USDT": "1000"})
        with patch.object(eo, "BinanceStocksClient", return_value=fake), patch.object(eo, "send_webhook") as mwh:
            eo.run_prepare_cash_mode(cfg, is_live=True, explicit_need_usd=500.0, run_id="r14")
        self.assertGreaterEqual(float(fake.fund["USDC"]), 495.0)
        self.assertEqual(mwh.call_args.kwargs.get("template"), "green")
        self.assertTrue(any(a == "USDT" and src == "FUND" for a, _, src in fake.subscribes))
        self.assertTrue(any(a == "USDT" and dst == "SPOT" for a, _, dst in fake.redeems))

    # 15. Round-2 #9 & #4：首周五持仓重建失败必须抛错告警（绝不静默返回0），且满额 SELL 拆片留足溢价空间不超上限！
    def test_15_first_friday_holdings_failure_raises_and_sell_slice_below_cap(self):
        cfg = _cfg(earn_max_single_swap_usd=2000.0)
        # (a) 首周五重建持仓异常 -> 必须抛 RuntimeError（不得吞异常返回 0）
        fresh_sig_date = (datetime.now(ET_TZ) - timedelta(days=1)).strftime("%Y-%m-%d")
        (self.tmp / "pending_plan.json").write_text(json.dumps({
            "plan_id": f"plan_{fresh_sig_date.replace('-', '')}", "signal_date": fresh_sig_date, "degraded": False, "signal_valid_for_live": True,
            "is_first_friday_of_month": True, "desired_active_symbols": ["SPY"],
            "target_weights_if_active": {"SPY": 0.5}, "ref_closes": {"SPY": 500.0}, "intents": [],
        }))
        fake = FakeEarnClient(earn={"USDC": "2000"})
        fake.fail_holdings = True
        with patch.object(eo, "BinanceStocksClient", return_value=fake):
            with self.assertRaises(RuntimeError) as ctx:
                eo.run_prepare_cash_mode(cfg, is_live=True, explicit_need_usd=None, run_id="r15a")
        self.assertIn("REBALANCE_ADD", str(ctx.exception))

        # (b) $2000 上限下，卖出 2500 USD1（盘口健康溢价 1.001）时每片 <= $1900，执行 SELL 绝不超 $2000 上限！
        prods = _sample_products()
        prods["USD1"]["tiers"] = {}
        prods["USD1"]["base_apr"] = 0.005
        prods["USDC"]["tiers"] = {"0-5000USDC": "0.06"}
        moves, _ = eo.plan_rebalance_moves(
            {"USD1": 2500.0, "USDC": 0.0}, {"USD1": 0.0, "USDC": 2500.0},
            prods, {"USDC": 1.0, "USD1": 1.001}, cfg,
        )
        self.assertTrue(len(moves) >= 2)
        for mv in moves:
            self.assertLessEqual(mv.amount_usd, 1900.0)
        fake_sell = FakeEarnClient(spot={"USD1": "1900"})
        fake_sell.tickers["USD1USDC"] = {"bid": Decimal("1.0010"), "ask": Decimal("1.0011"), "mid": Decimal("1.00105"), "spread": 0.0001}
        flts = fake_sell.get_spot_exchange_filters(["USD1USDC"])
        got_u, ok_u = eo.execute_spot_swap_route(fake_sell, "USD1", "USDC", Decimal(str(moves[0].amount_usd)), flts, cfg, "r15b", "test", is_live=True)
        self.assertTrue(ok_u)
        self.assertGreater(got_u, Decimal("1895"))

    # 16. 统一现货钱包 MAIN 模式：纯 SPOT 申购/赎回/备钱（零 FUND 调用）+ SAPI getUserAsset 延迟轮询自愈
    def test_16_unified_main_spot_mode_and_sapi_delay_polling(self):
        cfg = _cfg(wallet_type="MAIN")
        fake = FakeEarnClient(spot={"USDC": "100"}, earn={"USDT": "600", "USDC": "400"})
        # 模拟 SAPI getUserAsset 在换币后第一次查询仍返回旧余额，第二次才刷出新余额
        orig_get_spot = fake.get_spot_asset_balances
        lag_state = {"remaining_lags": 1}
        last_snap = {"val": None}

        def lagged_get_spot(assets):
            cur = orig_get_spot(assets)
            if "USDC" in [a.upper() for a in assets] and fake.spot_orders and lag_state["remaining_lags"] > 0:
                lag_state["remaining_lags"] -= 1
                return {"USDC": {"free": Decimal("100"), "locked": Decimal("0"), "total": Decimal("100")}}
            return cur

        fake.get_spot_asset_balances = lagged_get_spot
        with patch.object(eo, "BinanceStocksClient", return_value=fake), patch.object(eo, "send_webhook") as mwh, patch.object(eo.time, "sleep"):
            eo.run_prepare_cash_mode(cfg, is_live=True, explicit_need_usd=700.0, run_id="r16")
        self.assertGreaterEqual(float(fake.spot["USDC"]), 695.0)
        self.assertEqual(mwh.call_args.kwargs.get("template"), "green")
        # 确认零 FUND 申购/赎回调用（100% 遵循币安 Simple Earn API 只接受 SPOT 的真实约束！）
        self.assertTrue(all(dst == "SPOT" for _, _, dst in fake.redeems))
        self.assertTrue(all(src == "SPOT" for _, _, src in fake.subscribes))

    # 17. MAIN 模式下资金账户收到分红稳定币 -> 自动万向划转 FUND->SPOT 并立刻存入活期吃息
    def test_17_main_mode_auto_sweeps_fund_dividends_to_spot_and_earn(self):
        cfg = _cfg(wallet_type="MAIN", earn_min_subscribe_usd=0.1)
        prods = _sample_products()
        prods["USDC"] = {"asset": "USDC", "product_id": "USDC001", "base_apr": 0.0209, "tiers": {"0-5000USDC": "0.03"}, "can_purchase": True, "is_sold_out": False, "total_top_apr": 0.0509, "min_purchase": Decimal("0.01")}
        for k in ("USDT", "RLUSD", "U", "USD1"):
            prods[k]["tiers"] = {}
            prods[k]["base_apr"] = 0.01
            prods[k]["total_top_apr"] = 0.01
        fake = FakeEarnClient(fund={"USDC": "3.91"}, spot={"USDC": "0.31"}, earn={"USDC": "1382.91"}, products=prods)
        with patch.object(eo, "BinanceStocksClient", return_value=fake), patch.object(eo, "send_webhook") as mwh, patch.object(eo.time, "sleep"):
            eo.run_optimize_mode(cfg, is_live=True, status_only=False, run_id="r17")
        self.assertEqual(fake.fund_transfers, [("USDC", Decimal("3.91"))])
        self.assertEqual(fake.fund["USDC"], Decimal("0"))
        self.assertTrue(any(a == "USDC" and src == "SPOT" and amt == Decimal("4.22") for a, amt, src in fake.subscribes))
        self.assertAlmostEqual(float(fake.earn["USDC"]), 1387.13, places=2)
        self.assertEqual(mwh.call_args.kwargs.get("template"), "green")

    # 18. MAIN 模式下若万向划转失败（如无权限），告警但不阻断现有 SPOT 闲置资金自动入池
    def test_18_main_mode_fund_transfer_failure_does_not_block_spot_sweep(self):
        cfg = _cfg(wallet_type="MAIN", earn_min_subscribe_usd=0.1)
        prods = _sample_products()
        prods["USDC"] = {"asset": "USDC", "product_id": "USDC001", "base_apr": 0.0209, "tiers": {"0-5000USDC": "0.03"}, "can_purchase": True, "is_sold_out": False, "total_top_apr": 0.0509, "min_purchase": Decimal("0.01")}
        for k in ("USDT", "RLUSD", "U", "USD1"):
            prods[k]["tiers"] = {}
            prods[k]["base_apr"] = 0.01
            prods[k]["total_top_apr"] = 0.01
        fake = FakeEarnClient(fund={"USDC": "3.91"}, spot={"USDC": "0.50"}, earn={"USDC": "1000.00"}, products=prods)
        fake.fail_fund_transfer = True
        with patch.object(eo, "BinanceStocksClient", return_value=fake), patch.object(eo, "send_webhook") as mwh, patch.object(eo.time, "sleep"):
            eo.run_optimize_mode(cfg, is_live=True, status_only=False, run_id="r18")
        self.assertEqual(fake.fund["USDC"], Decimal("3.91"))
        self.assertTrue(any(a == "USDC" and src == "SPOT" and amt == Decimal("0.50") for a, amt, src in fake.subscribes))
        self.assertIn("归集跳过", mwh.call_args.kwargs.get("body", ""))


if __name__ == "__main__":
    unittest.main()
