"""Simple Earn CLI 与兼容入口；实现位于 earn/，持久化/钱包/计划契约复用 common/。"""

from __future__ import annotations

import argparse
import sys
import time
import uuid
from datetime import datetime
from functools import wraps
from pathlib import Path
from typing import Optional

LIVE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = LIVE_DIR
if str(LIVE_DIR) not in sys.path:
    sys.path.insert(0, str(LIVE_DIR))

from binance_client import BinanceAPIError, BinanceStocksClient, align_quantity_to_step, decimal_to_plain_str
from common import wallet
from common.store import EARN_STATE_FILE, ET_TZ, LOCAL_TZ, acquire_account_lock as _account_lock
from notifier import send_webhook
from settings import (
    EARN_AUDIT_LOG_FILE, LOCK_FILE, LOGS_DIR, PENDING_PLAN_FILE, STATE_FILE,
    REBALANCE_DRIFT_THRESHOLD, US_LIVE_POOL, RuntimeSettings, load_runtime_settings,
)
from earn import BOLD, CYAN, GREEN, RED, RESET, YELLOW, jobs, spot_router
from earn.jobs import EARN_AUDIT_HEADERS
from earn.planner import (
    TierSegment, RebalanceMove, parse_product_segments, marginal_add_segment,
    marginal_withdraw_segment, compute_optimal_earn_allocation, plan_rebalance_moves,
    plan_cash_drain_order, compute_weighted_earn_apr,
)
from earn.spot_router import STABLE_SWAP_ROUTES, PEG_REF_PAIRS, TERMINAL_SPOT_STATUSES, SIMPLE_EARN_PACE_SEC

_RUNTIME_GLOBALS = (
    "EARN_STATE_FILE", "EARN_AUDIT_LOG_FILE", "LOGS_DIR", "PENDING_PLAN_FILE", "STATE_FILE",
    "SIMPLE_EARN_PACE_SEC", "BinanceStocksClient", "send_webhook", "datetime", "time",
)


def _forward(function):
    @wraps(function)
    def call(*args, **kwargs):
        # 旧调用方在本模块打补丁；仅在调用期间转发，避免补丁泄漏到独立模块调用。
        saved = [(module, {name: getattr(module, name) for name in _RUNTIME_GLOBALS if hasattr(module, name)})
                 for module in (jobs, spot_router, wallet)]
        try:
            for module, values in saved:
                for name in values:
                    setattr(module, name, globals()[name])
            return function(*args, **kwargs)
        finally:
            for module, values in saved:
                for name, value in values.items():
                    setattr(module, name, value)
    return call


for _module, _names in (
    (jobs, ("append_earn_audit", "_load_live_snapshot", "_compute_required_usdc_from_plan",
            "_print_dashboard", "run_optimize_mode", "run_prepare_cash_mode")),
    (spot_router, ("_save_earn_state", "_load_earn_state", "_wait_for_balance", "get_swap_route",
                   "fetch_all_pegs_to_usdc", "_align_price_to_tick", "_assert_live_peg_safe",
                   "_validate_and_price_hop", "reconcile_pending_spot_orders", "check_route_tradable",
                   "compute_safe_slice_cap", "execute_spot_swap_route", "_bridge_usdc_spot_to_fund_via_earn",
                   "_bridge_asset_fund_to_spot_via_earn", "_bridge_usdc_fund_to_spot_via_earn")),
):
    for _name in _names:
        globals()[_name] = _forward(getattr(_module, _name))
del _module, _names, _name


def acquire_account_lock(lock_path: Optional[Path] = None):
    return _account_lock(lock_path or LOCK_FILE, owner_label="earn_optimizer")


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Binance Simple Earn 多稳定币动态阶梯活期优化器 v2.0")
    p.add_argument("--mode", choices=["status", "optimize", "prepare-cash"], required=True)
    g = p.add_mutually_exclusive_group()
    g.add_argument("--dry-run", dest="dry_run", action="store_true", default=True)
    g.add_argument("--live", dest="dry_run", action="store_false")
    p.add_argument("--need-usd", type=float, default=None, help="仅 prepare-cash 可选：手动指定需备齐的 USDC 总额")
    return p.parse_args()


def main() -> None:
    args = parse_args()
    run_id = uuid.uuid4().hex[:12]
    settings: Optional[RuntimeSettings] = None
    try:
        settings = load_runtime_settings()
        with acquire_account_lock():
            if args.mode == "status":
                run_optimize_mode(settings, is_live=False, status_only=True, run_id=run_id)
            elif args.mode == "optimize":
                run_optimize_mode(settings, is_live=not args.dry_run, status_only=False, run_id=run_id)
            else:
                run_prepare_cash_mode(settings, is_live=not args.dry_run, explicit_need_usd=args.need_usd, run_id=run_id)
    except (BinanceAPIError, Exception) as exc:
        print(f"\n{RED}❌ 活期优化器异常: {exc}{RESET}")
        append_earn_audit(run_id, args.mode, "ERROR", "ERROR", str(exc))
        if settings is not None:
            send_webhook(
                settings.webhook_url,
                "🛑 活期优化器异常告警",
                str(exc),
                settings.proxies,
                template="red",
                mentions=settings.webhook_mentions,
                mention_level=settings.webhook_mention_level,
            )
        sys.exit(1)


if __name__ == "__main__":
    main()
