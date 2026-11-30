"""Backward-compatible CLI facade for the equity signal and execution jobs."""

from __future__ import annotations

import argparse
import sys
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional

LIVE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = LIVE_DIR
if str(LIVE_DIR) not in sys.path:
    sys.path.insert(0, str(LIVE_DIR))

from binance_client import BinanceAPIError, BinanceStocksClient, HoldingsReconstructionError
from common.store import ET_TZ, LOCAL_TZ, acquire_account_lock
from common.wallet import get_other_whitelist_cash as _get_other_whitelist_cash, get_trading_usdc as _get_trading_usdc
from equity import BOLD, CYAN, GREEN, RED, RESET, YELLOW, EquityContext
from equity import execute_job, reconciler, signal_job
from equity.market_hours import (
    _count_nyse_trading_days_between, _good_friday, _is_symbol_in_cooldown,
    _last_weekday, _nth_weekday, _observed_fixed, _observed_new_year,
    check_rth_window, check_us_rth_session, get_et_week_key, get_nyse_holidays,
    is_nyse_holiday, is_nyse_trading_day,
)
from equity.reconciler import (
    AUDIT_HEADERS, TERMINAL_STATUSES, _apply_fill_to_local_position,
    _poll_until_terminal, is_effective_position, make_deterministic_cid,
)
from notifier import send_webhook
from settings import AUDIT_LOG_FILE, LOCK_FILE, LOGS_DIR, PENDING_PLAN_FILE, RuntimeSettings, STATE_FILE, load_runtime_settings


def _context() -> EquityContext:
    return EquityContext(
        state_file=STATE_FILE, pending_plan_file=PENDING_PLAN_FILE,
        audit_log_file=AUDIT_LOG_FILE, logs_dir=LOGS_DIR, clock=datetime,
        client_factory=BinanceStocksClient, send_webhook=send_webhook,
        audit_writer=append_audit,
    )


def acquire_process_lock(lock_path: Optional[Path] = None):
    return acquire_account_lock(lock_path or LOCK_FILE)


def append_audit(*args, **kwargs) -> None:
    reconciler.append_audit(*args, **kwargs, context=_context())


def save_state(state: dict, path: Optional[Path] = None) -> None:
    reconciler.save_state(state, path, context=_context())


def load_or_init_state(settings: RuntimeSettings, path: Optional[Path] = None) -> dict:
    return reconciler.load_or_init_state(settings, path, context=_context())


def _reconcile_all_unfinished_intents(*args, **kwargs) -> bool:
    return reconciler.reconcile_all_pending_orders(*args, **kwargs, context=_context())


reconcile_all_pending_orders = _reconcile_all_unfinished_intents


def _execute_live_order_with_persistence(*args, **kwargs):
    return execute_job._execute_live_order_with_persistence(*args, **kwargs, context=_context())


def run_signal_mode(settings: RuntimeSettings, force_refresh: bool, run_id: str) -> None:
    signal_job.run_signal_mode(settings, force_refresh, run_id, context=_context())


def run_execute_mode(settings: RuntimeSettings, is_live: bool, offline_sim: bool, run_id: str) -> None:
    execute_job.run_execute_mode(settings, is_live, offline_sim, run_id, context=_context())


def run_earn_sweep_mode(settings: RuntimeSettings, is_live: bool, run_id: str) -> None:
    execute_job.run_earn_sweep_mode(settings, is_live, run_id, context=_context())


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Binance Stocks 美股 ETF v2.3 生产级全自动执行引擎（默认安全模拟模式）"
    )
    parser.add_argument("--mode", choices=["signal", "execute", "earn-sweep"], required=True)
    exec_group = parser.add_mutually_exclusive_group()
    exec_group.add_argument("--dry-run", dest="dry_run", action="store_true", default=True)
    exec_group.add_argument("--live", dest="dry_run", action="store_false")
    parser.add_argument("--offline-sim", action="store_true")
    parser.add_argument("--no-refresh", action="store_true")
    return parser.parse_args()



def main() -> None:
    args = parse_args()
    run_id = uuid.uuid4().hex[:12]
    settings: Optional[RuntimeSettings] = None

    try:
        settings = load_runtime_settings()
        with acquire_process_lock():
            if args.mode == "signal":
                run_signal_mode(settings=settings, force_refresh=not args.no_refresh, run_id=run_id)
            elif args.mode == "earn-sweep":
                run_earn_sweep_mode(settings=settings, is_live=not args.dry_run, run_id=run_id)
            else:
                run_execute_mode(
                    settings=settings,
                    is_live=not args.dry_run,
                    offline_sim=args.offline_sim,
                    run_id=run_id,
                )
    except (BinanceAPIError, HoldingsReconstructionError) as exc:
        print(f"\n{RED}❌ 币安/持仓安全异常: {exc}{RESET}")
        append_audit(run_id, args.mode, "BINANCE_OR_HOLDINGS_ERROR", "ERROR", str(exc))
        if settings is not None:
            send_webhook(
                settings.webhook_url,
                "🛑 美股ETF脚本安全告警",
                str(exc),
                settings.proxies,
                template="red",
                mentions=settings.webhook_mentions,
                mention_level=settings.webhook_mention_level,
            )
        sys.exit(1)
    except Exception as exc:
        print(f"\n{RED}❌ 运行异常: {exc}{RESET}")
        append_audit(run_id, args.mode, "UNHANDLED_ERROR", "ERROR", str(exc))
        if settings is not None:
            send_webhook(
                settings.webhook_url,
                "🛑 美股ETF脚本异常告警",
                str(exc),
                settings.proxies,
                template="red",
                mentions=settings.webhook_mentions,
                mention_level=settings.webhook_mention_level,
            )
        sys.exit(1)



if __name__ == "__main__":
    main()
