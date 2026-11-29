"""
Binance Stocks (美股 ETF) v2.2 生产级安全加固执行主程序（live_bot.py）

冻结策略规则（与 v2.0 回测引擎 100% 对齐）：
  SPY / SMH / SCHD / GLD | MA200 (±2% 缓冲带) | 4.5×ATR(20) 周五移动止损
  10 交易日冷静期（自信号日计） | 60 日波动率倒数配仓 | 每月首个评估周五偏离 > 5% 动态调仓

v2.2 安全加固（全面覆盖三模型多轮对抗复审全部发现）：
  1. 进程排他锁 (flock) + 原子落盘 + 下单前持久化确定性 clientOrderId；
  2. 全局跨计划启动对账（无视空计划/跨周，优先查 orderId，部分成交精准更新持仓与冷静期）；
  3. 5xx/-1007/非明确拒单 ACK 严格转 PENDING_RECONCILE 阻断后续发单，绝不误判零成交；
  4. 拆单采用持久单调递增 slice_seq，按实际剩余可交易仓位判定完成（不再按 99% 或下标复用误判 DONE）；
  5. 总权益核算计入 CARD 的 free+locked+freeze（防 T+1 在途回款蒸发误减仓），买入严格限制在 free 内，且资金不足缩买/跳过不锁周；
  6. 持仓同步单次拉取（避免 4× 重复请求限频），覆盖更新新周期 buy_date，校验 NaN 与周五已收盘，禁止改写执行中计划，买前二次复核冷静期；
  7. 周二自动先检查周完成锁再检查 RTH（已完静默退出不发误告警），配置加载纳入异常保护，补齐跨年元旦与耶稣受难日。
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import fcntl
import hashlib
import json
import os
import sys
import time
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_DOWN
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from tabulate import tabulate

LIVE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = LIVE_DIR.parent
sys.path.insert(0, str(LIVE_DIR))
sys.path.insert(0, str(PROJECT_ROOT))

from backtester import _compute_base_weights, _prepare_indicators  # noqa: E402
from binance_client import (  # noqa: E402
    BinanceAPIError,
    BinanceStocksClient,
    HoldingsReconstructionError,
    align_quantity_to_step,
    decimal_to_plain_str,
    format_limit_price,
)
from config import DEFAULT_STRATEGY_CONFIG  # noqa: E402
from market_data import load_us_etf_strict  # noqa: E402
from notifier import send_webhook  # noqa: E402
from settings import (  # noqa: E402
    ATR_STOP_MULT,
    ATR_WINDOW,
    AUDIT_LOG_FILE,
    BUFFER_PCT,
    BUY_FEE_RESERVE_RATIO,
    COOLDOWN_DAYS,
    DUST_POSITION_USD,
    EXEC_SPREAD_BLOCK_PCT,
    LIMIT_BUY_SLIPPAGE,
    LIMIT_SELL_SLIPPAGE,
    LOCK_FILE,
    LONG_MA,
    LOGS_DIR,
    MAX_SELL_CHUNKS,
    PENDING_PLAN_FILE,
    REBALANCE_DRIFT_THRESHOLD,
    RTH_END_HHMM,
    RTH_START_HHMM,
    RuntimeSettings,
    STATE_FILE,
    US_LIVE_POOL,
    VOL_WINDOW,
    get_pool_names,
    get_pool_symbols,
    load_runtime_settings,
)

ET_TZ = ZoneInfo("America/New_York")
LOCAL_TZ = ZoneInfo("Asia/Shanghai")

RED = "\033[1;31m"
YELLOW = "\033[1;33m"
GREEN = "\033[1;32m"
CYAN = "\033[1;36m"
BOLD = "\033[1m"
RESET = "\033[0m"

AUDIT_HEADERS = [
    "time_bj",
    "time_et",
    "run_id",
    "mode",
    "event",
    "symbol",
    "side",
    "quantity",
    "limit_price",
    "notional_usd",
    "spread_pct",
    "status",
    "order_id",
    "detail",
]

TERMINAL_STATUSES = {"FILLED", "CANCELED", "EXPIRED", "REJECTED"}


# =============================================================================
# 一、进程互斥锁、审计日志、原子状态读写
# =============================================================================
@contextlib.contextmanager
def acquire_process_lock(lock_path: Optional[Path] = None) -> Iterator[None]:
    """非阻塞排他文件锁，杜绝定时任务与人工命令并发执行导致重复下单。"""
    target_lock = lock_path or LOCK_FILE
    target_lock.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(target_lock), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(
                f"检测到另一个 live_bot 进程正在运行（锁文件 {target_lock.name} 被占用），已安全中止！"
            ) from exc
        os.ftruncate(fd, 0)
        os.write(fd, f"pid={os.getpid()} time={datetime.now(LOCAL_TZ).isoformat()}\n".encode("utf-8"))
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def append_audit(
    run_id: str,
    mode: str,
    event: str,
    status: str,
    detail: str,
    symbol: str = "-",
    side: str = "-",
    quantity: str = "-",
    limit_price: str = "-",
    notional_usd: str = "-",
    spread_pct: str = "-",
    order_id: str = "-",
) -> None:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    file_exists = AUDIT_LOG_FILE.exists()
    row = {
        "time_bj": datetime.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "time_et": datetime.now(ET_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "run_id": run_id,
        "mode": mode,
        "event": event,
        "symbol": symbol,
        "side": side,
        "quantity": quantity,
        "limit_price": limit_price,
        "notional_usd": notional_usd,
        "spread_pct": spread_pct,
        "status": status,
        "order_id": order_id,
        "detail": detail,
    }
    with open(AUDIT_LOG_FILE, "a", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=AUDIT_HEADERS)
        if not file_exists:
            writer.writeheader()
        writer.writerow(row)


def save_state(state: dict, path: Optional[Path] = None) -> None:
    target_path = path or STATE_FILE
    state["updated_at"] = datetime.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S")
    tmp_path = target_path.with_suffix(".json.tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, target_path)


def load_or_init_state(settings: RuntimeSettings, path: Optional[Path] = None) -> dict:
    target_path = path or STATE_FILE
    symbols = get_pool_symbols()
    names = get_pool_names()
    if not target_path.exists():
        state = {
            "schema_version": "2.2-binance-us",
            "updated_at": datetime.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S"),
            "sim_cash_usd": settings.sim_init_cash_usd,
            "executed_weeks": {},
            "plan_executions": {},
            "positions": {
                s: {
                    "name": names[s],
                    "shares": "0",
                    "avg_cost": None,
                    "buy_date": None,
                    "peak_close": None,
                    "last_stop_signal_date": None,
                    "last_stop_date": None,
                }
                for s in symbols
            },
        }
        save_state(state, target_path)
        return state

    with open(target_path, "r", encoding="utf-8") as f:
        state = json.load(f)

    state.setdefault("executed_weeks", {})
    state.setdefault("plan_executions", {})
    state.setdefault("positions", {})
    state.setdefault("sim_cash_usd", settings.sim_init_cash_usd)
    for s in symbols:
        if s not in state["positions"]:
            state["positions"][s] = {
                "name": names[s],
                "shares": "0",
                "avg_cost": None,
                "buy_date": None,
                "peak_close": None,
                "last_stop_signal_date": None,
                "last_stop_date": None,
            }
        else:
            state["positions"][s]["name"] = names[s]
            state["positions"][s].setdefault("last_stop_signal_date", None)
    return state


def make_deterministic_cid(plan_id: str, intent_key: str, attempt: int = 1) -> str:
    digest = hashlib.sha256(f"{plan_id}|{intent_key}|a{attempt}".encode("utf-8")).hexdigest()[:31]
    return f"v2_{digest}"


def is_effective_position(qty: Decimal, ref_price: float, min_usd: float = DUST_POSITION_USD) -> bool:
    return qty > Decimal("1e-9") and (float(qty) * ref_price >= min_usd)


# =============================================================================
# 二、美股常规交易时段锁（RTH Lock）与完整 NYSE 法定休市日历
# =============================================================================
def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    next_m = date(year + (1 if month == 12 else 0), 1 if month == 12 else month + 1, 1)
    last = next_m - timedelta(days=1)
    offset = (last.weekday() - weekday) % 7
    return last - timedelta(days=offset)


def _observed_fixed(year: int, month: int, day: int) -> date:
    d = date(year, month, day)
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def _good_friday(year: int) -> date:
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day) - timedelta(days=2)


def _observed_new_year(year: int) -> date:
    """NYSE 规则 7.2：元旦落周日顺延周一休市；元旦落周六（如 2028-01-01）不提前至上年 12-31 休市。"""
    d = date(year, 1, 1)
    if d.weekday() == 6:
        return date(year, 1, 2)
    return d


def is_nyse_holiday(d: date) -> bool:
    """完整覆盖 NYSE 全部 10 个法定休市日（含 Good Friday，严格遵守元旦落周六不补休规则）。"""
    y = d.year
    holidays = {
        _observed_new_year(y),
        _nth_weekday(y, 1, 0, 3),
        _nth_weekday(y, 2, 0, 3),
        _good_friday(y),
        _last_weekday(y, 5, 0),
        _observed_fixed(y, 6, 19),
        _observed_fixed(y, 7, 4),
        _nth_weekday(y, 9, 0, 1),
        _nth_weekday(y, 11, 3, 4),
        _observed_fixed(y, 12, 25),
    }
    return d in holidays


def check_rth_window(now_et: datetime, allow_tuesday_resume: bool = False) -> Tuple[bool, str]:
    d = now_et.date()
    wd = d.weekday()
    if is_nyse_holiday(d):
        return False, f"美东日期 {d} 为 NYSE 法定休市日，禁止下单"

    is_first_trading_day = (wd == 0) or (wd == 1 and is_nyse_holiday(d - timedelta(days=1)))
    is_tuesday_resume = (wd == 1) and allow_tuesday_resume
    if not (is_first_trading_day or is_tuesday_resume):
        wd_names = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
        return (
            False,
            f"当前美东时间为 {d} ({wd_names[wd]})，非周一（或休市顺延/PARTIAL 续跑周二），RTH 锁拒绝执行",
        )

    cur_hhmm = (now_et.hour, now_et.minute)
    if not (RTH_START_HHMM <= cur_hhmm <= RTH_END_HHMM):
        return (
            False,
            f"当前美东时间 {now_et.strftime('%H:%M')} ET 不在允许的常规盘执行窗口 "
            f"{RTH_START_HHMM[0]:02d}:{RTH_START_HHMM[1]:02d}~{RTH_END_HHMM[0]:02d}:{RTH_END_HHMM[1]:02d} ET 内",
        )

    tag = "（周二 PARTIAL T+1 续跑放行）" if is_tuesday_resume and not is_first_trading_day else ""
    return True, f"通过 RTH 常规交易时段锁（美东 {now_et.strftime('%Y-%m-%d %H:%M')} ET）{tag}"


def get_et_week_key(dt_et: datetime | date) -> str:
    d = dt_et.date() if hasattr(dt_et, "hour") else dt_et
    iso = d.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def _count_nyse_trading_days_between(start_d: date, end_d: date) -> int:
    """近似计算两个日期之间（不含 start_d、含 end_d）的 NYSE 交易日数（用于 execute 阶段冷静期复核）。"""
    if end_d <= start_d:
        return 0
    cnt = 0
    cur = start_d + timedelta(days=1)
    while cur <= end_d:
        if cur.weekday() < 5 and not is_nyse_holiday(cur):
            cnt += 1
        cur += timedelta(days=1)
    return cnt


def _is_symbol_in_cooldown(pos_rec: dict, eval_date: date, trading_index: Optional[pd.DatetimeIndex] = None) -> Tuple[bool, int]:
    """统一冷静期判定：支持精确交易日索引（signal 阶段）或 NYSE 日历估算（execute 买前二次复核）。"""
    sig_stop_str = pos_rec.get("last_stop_signal_date")
    exec_stop_str = pos_rec.get("last_stop_date")
    if sig_stop_str:
        ref_d = pd.Timestamp(sig_stop_str).date()
        need = COOLDOWN_DAYS
    elif exec_stop_str:
        ref_d = pd.Timestamp(exec_stop_str).date()
        need = COOLDOWN_DAYS - 1
    else:
        return False, 0

    if trading_index is not None:
        days_after = int((trading_index > pd.Timestamp(ref_d)).sum())
    else:
        days_after = _count_nyse_trading_days_between(ref_d, eval_date)
    left = max(0, need - days_after)
    return left > 0, left


# =============================================================================
# 三、模式 A：周五收盘信号计算（--mode signal）-> 生成 pending_plan.json
# =============================================================================
def _get_trading_usdc(client: Any, settings: RuntimeSettings) -> Dict[str, Decimal]:
    """按 settings.wallet_type（MAIN=现货钱包 / CARD=资金钱包）读取主交易钱包 USDC 余额。"""
    if hasattr(client, "get_trading_usdc_balance"):
        return client.get_trading_usdc_balance(settings.wallet_type)
    if settings.wallet_type == "MAIN" and hasattr(client, "get_spot_usdc_balance"):
        return client.get_spot_usdc_balance()
    return client.get_funding_usdc_balance()


def _get_other_whitelist_cash(client: Any, settings: RuntimeSettings) -> Decimal:
    """
    计算除“主交易钱包 USDC”和“活期 USDC”之外的所有白名单闲置稳定币（零重复计数）：
    - 始终计入非 USDC 活期；
    - MAIN(现货) 口径：计入非 USDC 现货 + 全部资金钱包白名单；
    - CARD(资金) 口径：计入全部现货白名单 + 非 USDC 资金钱包。
    """
    other = Decimal("0")
    if hasattr(client, "get_simple_earn_positions"):
        for a, info in client.get_simple_earn_positions(settings.earn_whitelist).items():
            if a != "USDC":
                other += Decimal(str(info.get("total_amount") or "0"))
    if hasattr(client, "get_spot_asset_balances"):
        spot_assets = [a for a in settings.earn_whitelist if not (settings.wallet_type == "MAIN" and a == "USDC")]
        if spot_assets:
            for a, info in client.get_spot_asset_balances(spot_assets).items():
                other += Decimal(str(info.get("total") or "0"))
    if hasattr(client, "get_funding_asset_balances"):
        fund_assets = [a for a in settings.earn_whitelist if not (settings.wallet_type == "CARD" and a == "USDC")]
        if fund_assets:
            for a, info in client.get_funding_asset_balances(fund_assets).items():
                other += Decimal(str(info.get("total") or "0"))
    return other


def _get_trading_usdc(client: Any, settings: RuntimeSettings) -> Dict[str, Decimal]:
    """按 settings.wallet_type（MAIN=现货钱包 / CARD=资金钱包）读取主交易钱包 USDC 余额。"""
    if hasattr(client, "get_trading_usdc_balance"):
        return client.get_trading_usdc_balance(settings.wallet_type)
    if settings.wallet_type == "MAIN" and hasattr(client, "get_spot_usdc_balance"):
        return client.get_spot_usdc_balance()
    return client.get_funding_usdc_balance()


def _get_other_whitelist_cash(client: Any, settings: RuntimeSettings) -> Decimal:
    """
    计算除“主交易钱包 USDC”和“活期 USDC”之外的所有白名单闲置稳定币（零重复计数）：
    - 始终计入非 USDC 活期；
    - MAIN(现货) 口径：计入非 USDC 现货 + 全部资金钱包白名单；
    - CARD(资金) 口径：计入全部现货白名单 + 非 USDC 资金钱包。
    """
    other = Decimal("0")
    if hasattr(client, "get_simple_earn_positions"):
        for a, info in client.get_simple_earn_positions(settings.earn_whitelist).items():
            if a != "USDC":
                other += Decimal(str(info.get("total_amount") or "0"))
    if hasattr(client, "get_spot_asset_balances"):
        spot_assets = [a for a in settings.earn_whitelist if not (settings.wallet_type == "MAIN" and a == "USDC")]
        if spot_assets:
            for a, info in client.get_spot_asset_balances(spot_assets).items():
                other += Decimal(str(info.get("total") or "0"))
    if hasattr(client, "get_funding_asset_balances"):
        fund_assets = [a for a in settings.earn_whitelist if not (settings.wallet_type == "CARD" and a == "USDC")]
        if fund_assets:
            for a, info in client.get_funding_asset_balances(fund_assets).items():
                other += Decimal(str(info.get("total") or "0"))
    return other


def run_signal_mode(settings: RuntimeSettings, force_refresh: bool, run_id: str) -> None:
    symbols = get_pool_symbols()
    names = get_pool_names()
    static_weights = {s: float(US_LIVE_POOL[s]["weight"]) for s in symbols}
    state = load_or_init_state(settings)

    print("=" * 98)
    print(f"{BOLD}{CYAN}📡 Binance US ETF v2.2 — 周五收盘信号扫描 (--mode signal){RESET}")
    print("=" * 98)

    # 1. 拉取严格复权外部日线
    us_data: Dict[str, pd.DataFrame] = {
        s: load_us_etf_strict(s, force_refresh=force_refresh) for s in symbols
    }

    # 2. 同步币安真实账户（CARD 总 USDC + 严格历史持仓与当前建仓周期）
    account_sync_ok = False
    account_sync_error: Optional[str] = None
    data_source_note = "本地模拟账本 (state.json，降级不可用于实盘)"
    cash_usd = float(state.get("sim_cash_usd", settings.sim_init_cash_usd))
    live_holdings: Dict[str, Decimal] = {
        s: Decimal(str(state["positions"][s].get("shares") or "0")) for s in symbols
    }

    if settings.has_credentials:
        try:
            client = BinanceStocksClient(settings)
            bal = _get_trading_usdc(client, settings)
            earn_usdc_pos = client.get_simple_earn_usdc_position()
            earn_usdc_val = float(earn_usdc_pos.get("total_amount") or 0.0)
            other_wl_val = float(_get_other_whitelist_cash(client, settings))
            detailed_pos = client.reconstruct_equity_positions_detailed(target_symbols=symbols)
            cash_usd = float(bal["total"]) + earn_usdc_val + other_wl_val
            live_holdings = {s: (detailed_pos[s]["shares"] if s in detailed_pos else Decimal("0")) for s in symbols}
            account_sync_ok = True
            data_source_note = (
                f"币安真实账户 ({settings.wallet_type}_USDC=${bal['total']:,.2f} + 活期USDC=${earn_usdc_val:,.2f}"
                f" + 其他白名单稳定币=${other_wl_val:,.2f} + 持仓)"
            )
            for s in symbols:
                pos_rec = state["positions"][s]
                qty = live_holdings[s]
                pos_rec["shares"] = decimal_to_plain_str(qty)
                if s in detailed_pos:
                    # 始终以历史重建的当前持仓周期校准 buy_date（避免沿用上一轮已清仓周期的旧高点！）
                    if detailed_pos[s].get("buy_date_et"):
                        pos_rec["buy_date"] = detailed_pos[s]["buy_date_et"]
                    if detailed_pos[s].get("avg_cost") is not None:
                        pos_rec["avg_cost"] = detailed_pos[s]["avg_cost"]
                else:
                    pos_rec["peak_close"] = None
                    pos_rec["buy_date"] = None
                    pos_rec["avg_cost"] = None
        except Exception as exc:
            account_sync_error = str(exc)
            print(f"{RED}⚠️ 同步币安真实账户失败（将标记为降级计划，禁止用于 --live 实盘）: {exc}{RESET}")

    # 3. 严格校验日期对齐、周五属性与美东收盘定格状态
    latest_dates = {s: us_data[s].index[-1] for s in symbols}
    min_latest = min(latest_dates.values())
    max_latest = max(latest_dates.values())
    dates_aligned = (min_latest == max_latest)
    is_friday_bar = (min_latest.weekday() == 4)
    now_et = datetime.now(ET_TZ)
    friday_intraday_unclosed = (min_latest.date() == now_et.date()) and (now_et.hour < 16)

    plan_id = f"plan_{min_latest.strftime('%Y%m%d')}"
    # 防护：如果该 plan_id 已经开始执行（plan_executions 非空），严禁重跑 signal 覆盖已执行中的计划！
    existing_plan_exec = (state.get("plan_executions") or {}).get(plan_id) or {}
    if PENDING_PLAN_FILE.exists() and existing_plan_exec:
        msg = f"计划 {plan_id} 已存在执行/对账记录（{len(existing_plan_exec)} 项），拒绝覆盖执行中的 pending_plan.json！"
        print(f"{RED}🛑 {msg}{RESET}")
        append_audit(run_id, "signal", "SIGNAL_OVERWRITE_BLOCKED", "BLOCKED", msg)
        send_webhook(settings.webhook_url, "⚠️ 拒绝覆盖执行中计划", msg, settings.proxies, template="orange")
        return

    print(f"\n  账户估值来源: {data_source_note}")
    print("  外部复权日线最新日期 -> " + " | ".join(f"{s}: {latest_dates[s].strftime('%Y-%m-%d')}" for s in symbols))

    ref_idx = us_data[symbols[0]].index
    prior_fridays_in_month = ref_idx[
        (ref_idx.year == min_latest.year)
        & (ref_idx.month == min_latest.month)
        & (ref_idx < min_latest)
        & (ref_idx.day_of_week == 4)
    ]
    is_first_friday = is_friday_bar and dates_aligned and (not friday_intraday_unclosed) and (len(prior_fridays_in_month) == 0)

    # 4. 计算指标并检查 NaN 完整性；同步更新高水位
    ind_map = {s: _prepare_indicators(us_data[s], DEFAULT_STRATEGY_CONFIG) for s in symbols}
    latest_closes = {s: float(ind_map[s]["close"].iloc[-1]) for s in symbols}
    has_nan_indicator = any(
        np.isnan(float(ind_map[s]["ma_long"].iloc[-1]))
        or np.isnan(float(ind_map[s]["atr"].iloc[-1]))
        or np.isnan(float(ind_map[s]["vol"].iloc[-1]))
        for s in symbols
    )

    for s in symbols:
        pos = state["positions"][s]
        qty = live_holdings[s]
        if is_effective_position(qty, latest_closes[s]):
            buy_date_str = pos.get("buy_date")
            old_peak = pos.get("peak_close")
            if buy_date_str:
                sub_df = ind_map[s].loc[ind_map[s].index >= pd.Timestamp(buy_date_str)]
                if not sub_df.empty:
                    new_peak = max(float(sub_df["open"].iloc[0]), float(sub_df["close"].max()))
                else:
                    new_peak = max(float(old_peak or 0.0), latest_closes[s])
            else:
                new_peak = max(float(old_peak or 0.0), latest_closes[s])
            pos["peak_close"] = round(new_peak, 4)
    save_state(state)

    # 5. 生成策略信号
    cur_vals = {s: float(live_holdings[s]) * latest_closes[s] for s in symbols}
    total_pos_val = sum(cur_vals.values())
    total_equity = cash_usd + total_pos_val
    vol_today = {s: float(ind_map[s]["vol"].iloc[-1]) for s in symbols}
    base_target_w = _compute_base_weights(
        symbols=symbols,
        static_weights=static_weights,
        vol_today=vol_today,
        weighting_mode="inv_vol",
    )

    intents: List[dict] = []
    desired_active_symbols: List[str] = []
    rows: List[dict] = []
    skip_reason: Optional[str] = None

    if not dates_aligned:
        skip_reason = f"各标的最新日线日期不一致（最早 {min_latest.strftime('%Y-%m-%d')}，最晚 {max_latest.strftime('%Y-%m-%d')}）"
    elif has_nan_indicator:
        skip_reason = "存在 NaN 指标（MA200 / ATR / Vol 数据不足），拒绝生成实盘信号"
    elif friday_intraday_unclosed:
        skip_reason = f"当前美东时间 {now_et.strftime('%Y-%m-%d %H:%M')} ET 尚未满 16:00 收盘，周五日线未定格！"
    elif not is_friday_bar:
        skip_reason = f"最新行情日期 {min_latest.strftime('%Y-%m-%d')} 非周五（可能遇美股周五休市如耶稣受难日），按规则跳过本周"

    if skip_reason:
        print(f"  {YELLOW}⚠️ {skip_reason}{RESET}")

    for s in symbols:
        df_s = ind_map[s]
        pos = state["positions"][s]
        c = latest_closes[s]
        ml = float(df_s["ma_long"].iloc[-1])
        av = float(df_s["atr"].iloc[-1])
        qty = live_holdings[s]
        effective_held = is_effective_position(qty, c)
        is_dust = (qty > Decimal("1e-9")) and (not effective_held)
        cur_w = (cur_vals[s] / total_equity) if total_equity > 0 else 0.0
        tgt_w = base_target_w[s]

        in_cd, cooldown_left = (False, 0) if effective_held else _is_symbol_in_cooldown(pos, min_latest.date(), df_s.index)

        if np.isnan(ml) or np.isnan(av):
            ma_str, atr_str, decision = "NaN", "NaN", "指标异常(跳过)"
        elif not effective_held:
            buy_line = ml * (1.0 + BUFFER_PCT)
            dist_ma = (c / buy_line - 1.0) * 100.0
            ma_str = f"距买线 {dist_ma:+.2f}%"
            atr_str = f"参考宽 -{ATR_STOP_MULT * av / c * 100:.1f}%"
            dust_tag = "(含微尘)" if is_dust else ""
            if skip_reason:
                decision = f"跳过本周{dust_tag}"
            elif in_cd:
                decision = f"空仓观望(冷静剩{cooldown_left}天){dust_tag}"
            elif c > buy_line:
                decision = f"【新买入】{dust_tag}"
                desired_active_symbols.append(s)
                intents.append(
                    {
                        "intent_key": f"BUY:{s}:NEW_ENTRY",
                        "symbol": s,
                        "name": names[s],
                        "side": "BUY",
                        "action_type": "NEW_ENTRY",
                        "target_weight": round(tgt_w, 6),
                        "target_usd": round(total_equity * tgt_w, 2),
                        "ref_close": round(c, 4),
                        "reason": f"站上 MA{LONG_MA}+2% 买入线({buy_line:.2f})",
                        "is_stop_loss": False,
                    }
                )
            else:
                decision = f"空仓观望{dust_tag}"
        else:
            sell_line = ml * (1.0 - BUFFER_PCT)
            peak = float(pos.get("peak_close") or c)
            stop_px = peak - ATR_STOP_MULT * av
            dist_ma = (c / sell_line - 1.0) * 100.0
            dist_atr = (c / stop_px - 1.0) * 100.0
            ma_str = f"距卖线 {dist_ma:+.2f}%"
            atr_str = f"{stop_px:.2f} ({dist_atr:+.2f}%)"

            if skip_reason:
                decision = "跳过本周(保持持仓)"
                desired_active_symbols.append(s)
            elif c < stop_px:
                decision = "【清仓卖出:ATR止损】"
                intents.append(
                    {
                        "intent_key": f"SELL:{s}:EXIT_STOP_LOSS",
                        "symbol": s,
                        "name": names[s],
                        "side": "SELL",
                        "action_type": "EXIT_STOP_LOSS",
                        "sell_all": True,
                        "est_shares": decimal_to_plain_str(qty),
                        "target_weight": 0.0,
                        "target_usd": round(cur_vals[s], 2),
                        "ref_close": round(c, 4),
                        "reason": f"跌破 4.5×ATR 移动止损 {stop_px:.2f}（最高价 {peak:.2f}）",
                        "is_stop_loss": True,
                    }
                )
            elif c < sell_line:
                decision = "【清仓卖出:跌破年线】"
                intents.append(
                    {
                        "intent_key": f"SELL:{s}:EXIT_MA_TREND",
                        "symbol": s,
                        "name": names[s],
                        "side": "SELL",
                        "action_type": "EXIT_MA_TREND",
                        "sell_all": True,
                        "est_shares": decimal_to_plain_str(qty),
                        "target_weight": 0.0,
                        "target_usd": round(cur_vals[s], 2),
                        "ref_close": round(c, 4),
                        "reason": f"跌破 MA{LONG_MA}-2% 卖出线({sell_line:.2f})",
                        "is_stop_loss": False,
                    }
                )
            else:
                desired_active_symbols.append(s)
                drift = cur_w - tgt_w
                if is_first_friday and abs(drift) > REBALANCE_DRIFT_THRESHOLD:
                    decision = "【首周五待动态减仓】" if drift > 0 else "【首周五待动态加仓】"
                else:
                    decision = "持仓不动"

        rows.append(
            {
                "标的": f"{s} {names[s]}",
                "最新收盘(USD)": f"{c:.2f}",
                "MA200±2%位置": ma_str,
                "4.5×ATR止损价": atr_str,
                "冷静期": f"剩{cooldown_left}天" if cooldown_left > 0 else "无",
                "目标权重": f"{tgt_w*100:.1f}%",
                "当前权重": f"{cur_w*100:.1f}%",
                "决策": decision,
            }
        )

    intents.sort(key=lambda x: (0 if x["side"] == "SELL" else 1, x["symbol"]))
    next_monday = min_latest.date() + timedelta(days=(7 - min_latest.weekday()) % 7 or 7)
    expected_exec_week = get_et_week_key(next_monday)
    signal_valid_for_live = bool(
        account_sync_ok and dates_aligned and is_friday_bar and (not friday_intraday_unclosed) and (not has_nan_indicator)
    )

    plan = {
        "schema_version": "2.2-binance-us",
        "plan_id": plan_id,
        "generated_at_bj": datetime.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "generated_at_et": now_et.strftime("%Y-%m-%d %H:%M:%S"),
        "signal_date": min_latest.strftime("%Y-%m-%d"),
        "expected_exec_week": expected_exec_week,
        "account_sync_ok": account_sync_ok,
        "account_sync_error": account_sync_error,
        "degraded": not account_sync_ok,
        "dates_aligned": dates_aligned,
        "is_friday_bar": is_friday_bar,
        "friday_intraday_unclosed": friday_intraday_unclosed,
        "has_nan_indicator": has_nan_indicator,
        "signal_valid_for_live": signal_valid_for_live,
        "skip_reason": skip_reason,
        "is_first_friday_of_month": is_first_friday,
        "valuation_snapshot": {
            "source": data_source_note,
            "cash_usd": round(cash_usd, 2),
            "positions_usd": round(total_pos_val, 2),
            "total_equity_usd": round(total_equity, 2),
        },
        "desired_active_symbols": desired_active_symbols,
        "target_weights_if_active": {s: round(base_target_w[s], 6) for s in symbols},
        "ref_closes": {s: round(latest_closes[s], 4) for s in symbols},
        "intents": intents,
    }
    tmp_plan = PENDING_PLAN_FILE.with_suffix(".json.tmp")
    with open(tmp_plan, "w", encoding="utf-8") as f:
        json.dump(plan, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_plan, PENDING_PLAN_FILE)

    print("\n" + "-" * 98)
    print(
        f"  总资产估值: {BOLD}${total_equity:,.2f}{RESET} | 持仓: ${total_pos_val:,.2f} | "
        f"USDC总计: ${cash_usd:,.2f} | 首周五调仓: {'开启(±5%)' if is_first_friday else '关闭'} | "
        f"实盘可执行: {'✅ 是' if signal_valid_for_live else '❌ 否'}"
    )
    print("-" * 98)
    print(tabulate(pd.DataFrame(rows), headers="keys", tablefmt="github", showindex=False))

    rebal_label = "开启（本月首个评估周五，周一偏离>5%动态调仓）" if is_first_friday else "关闭（普通周五，仅买卖/止损）"
    pos_pct = (total_pos_val / total_equity * 100.0) if total_equity > 0 else 0.0
    summary_lines = [
        f"**📅 信号基准日**：`{plan['signal_date']}`（计划 `{plan_id}`，目标执行周 `{expected_exec_week}`）",
        f"**💰 账户快照**：总资产 **${total_equity:,.2f}** ｜ 持仓 ${total_pos_val:,.2f}（{pos_pct:.1f}%）｜ USDC **${cash_usd:,.2f}**",
        f"**🔁 月度调仓**：{rebal_label}",
        f"**🔒 计划状态**：{'✅ 实盘校验就绪' if signal_valid_for_live else '⚠️ 仅观察（' + (skip_reason or account_sync_error or '未同步真实账户') + '）'}",
        "---",
        "**📊 4 只标的逐项体检**：",
    ]
    for r in rows:
        summary_lines.append(
            f"• **{r['标的']}**｜收 `{r['最新收盘(USD)']}`｜{r['MA200±2%位置']}｜ATR `{r['4.5×ATR止损价']}`｜"
            f"冷静 `{r['冷静期']}`｜权重 `{r['当前权重']} → {r['目标权重']}`｜**{r['决策']}**"
        )
    summary_lines.append("---")
    if not intents and not is_first_friday:
        summary_lines.append("**🎯 下周一操作计划**：✅ 本周无任何买卖操作，保持现状即可。")
    else:
        summary_lines.append(f"**🎯 下周一操作计划（明确买卖 {len(intents)} 笔{' + 首周五动态调仓' if is_first_friday else ''}）**：")
        for i, it in enumerate(intents, 1):
            w_pct = float(it.get("target_weight", 0.0)) * 100.0
            summary_lines.append(
                f"{i}. **[{it['side']}] {it['symbol']} {it['name']}**：目标占比 **{w_pct:.1f}%**（按当前余额约 `${it['target_usd']:,.2f}`）\n"
                f"   └ 理由：{it['reason']}"
            )

    append_audit(
        run_id=run_id,
        mode="signal",
        event="SIGNAL_PLAN_CREATED",
        status="OK" if signal_valid_for_live else "DEGRADED",
        detail=f"signal_date={plan['signal_date']}, intents={len(intents)}, valid_live={signal_valid_for_live}",
    )
    send_webhook(
        settings.webhook_url,
        title=f"📡 美股ETF v2.2 周五信号报告 ({plan['signal_date']})",
        body="\n".join(summary_lines),
        proxies=settings.proxies,
        template="blue" if signal_valid_for_live else "orange",
    )
    print("=" * 98)


# =============================================================================
# 四、全局跨计划启动对账 & 单笔安全持久化执行器
# =============================================================================
def _poll_until_terminal(
    client: BinanceStocksClient,
    order_id: str,
    timeout_sec: int = 45,
    poll_interval: float = 3.0,
) -> Dict[str, Any]:
    deadline = time.time() + timeout_sec
    last_detail: Dict[str, Any] = {}
    while time.time() < deadline:
        last_detail = client.get_order_detail(order_id=order_id) or {}
        st = str(last_detail.get("status", "")).upper()
        if st in TERMINAL_STATUSES:
            return last_detail
        time.sleep(poll_interval)
    return last_detail


def _apply_fill_to_local_position(
    state: dict,
    symbol: str,
    side: str,
    filled_qty: Decimal,
    avg_px: float,
    is_stop_loss: bool,
    signal_date_str: str,
    exec_date_str: str,
    authoritative_shares: Optional[Decimal] = None,
) -> None:
    """
    按真实成交数量同步更新本地 state['positions'][symbol]：
    若传入权威账户真实股数 authoritative_shares，直接以其为准（杜绝本地与真实账户偏差导致重复累加或漏记止损冷静期！）。
    """
    if filled_qty <= Decimal("0"):
        return
    pos_rec = state["positions"][symbol]
    prev_q = Decimal(str(pos_rec.get("shares") or "0"))
    ref_px = avg_px if avg_px > 0 else 1.0

    if side == "SELL":
        rem_q = authoritative_shares if authoritative_shares is not None else max(Decimal("0"), prev_q - filled_qty)
        pos_rec["shares"] = decimal_to_plain_str(rem_q)
        if not is_effective_position(rem_q, ref_px):
            pos_rec["peak_close"] = None
            pos_rec["buy_date"] = None
            pos_rec["avg_cost"] = None
            if is_stop_loss:
                pos_rec["last_stop_signal_date"] = signal_date_str
                pos_rec["last_stop_date"] = exec_date_str
    else:
        new_q = authoritative_shares if authoritative_shares is not None else (prev_q + filled_qty)
        pos_rec["shares"] = decimal_to_plain_str(new_q)
        if not is_effective_position(prev_q, ref_px) or not pos_rec.get("buy_date"):
            pos_rec["buy_date"] = exec_date_str
            pos_rec["peak_close"] = round(avg_px, 4) if avg_px > 0 else None
            pos_rec["avg_cost"] = round(avg_px, 4) if avg_px > 0 else None


def _reconcile_all_unfinished_intents(
    client: BinanceStocksClient,
    state: dict,
    now_et: datetime,
    run_id: str,
    mode_tag: str,
    audit_summary_lines: List[str],
) -> bool:
    """
    全局跨计划启动对账（不受新单时段锁与计划文件缺失限制！）：
    扫描 state['plan_executions'] 中所有未决订单，查单/撤单确认终态，并以权威重建持仓同步本地 shares 与止损冷静期。
    """
    all_plans = state.setdefault("plan_executions", {})
    all_resolved = True

    for pid, plan_exec in list(all_plans.items()):
        if not isinstance(plan_exec, dict):
            continue
        for ikey, rec in list(plan_exec.items()):
            if not isinstance(rec, dict):
                continue
            st = str(rec.get("status", ""))
            if st not in {"SUBMITTING", "OPEN", "PENDING_RECONCILE"}:
                continue

            cid = rec.get("client_order_id")
            oid = rec.get("order_id")
            sym = rec.get("symbol", "-")
            side = rec.get("side", "-")
            orig_sig_date = str(rec.get("signal_date") or pid.replace("plan_", ""))
            if len(orig_sig_date) == 8 and orig_sig_date.isdigit():
                orig_sig_date = f"{orig_sig_date[:4]}-{orig_sig_date[4:6]}-{orig_sig_date[6:8]}"

            print(f"  🔎 [全局对账] 发现未决订单 {pid}/{ikey} (status={st}, oid={oid}, cid={cid})，先查单确认...")
            try:
                detail = client.get_order_detail(order_id=oid, client_order_id=None if oid else cid) or {}
            except BinanceAPIError as exc:
                if exc.code == -2013 or exc.status_code == 404:
                    rec["status"] = "NOT_FOUND_SAFE_RETRY"
                    rec["detail"] = f"查单确认未落地({exc.code})"
                    save_state(state)
                    append_audit(run_id, mode_tag, "RECONCILE_NOT_FOUND", "SAFE_RETRY", rec["detail"], symbol=sym, side=side)
                    continue
                msg = f"对账查询 {pid}/{ikey} 失败，为防重复下单强制中止: {exc}"
                print(f"  {RED}🛑 {msg}{RESET}")
                append_audit(run_id, mode_tag, "RECONCILE_ERROR", "BLOCKED", msg, symbol=sym, side=side)
                audit_summary_lines.append(f"• 🛑 **[对账失败]** {msg}")
                all_resolved = False
                continue
            except Exception as exc:
                msg = f"对账查询 {pid}/{ikey} 网络异常，为防重复下单强制中止: {exc}"
                print(f"  {RED}🛑 {msg}{RESET}")
                append_audit(run_id, mode_tag, "RECONCILE_ERROR", "BLOCKED", msg, symbol=sym, side=side)
                audit_summary_lines.append(f"• 🛑 **[对账异常]** {msg}")
                all_resolved = False
                continue

            order_st = str(detail.get("status", "")).upper()
            found_oid = str(detail.get("orderId") or oid or "-")
            rec["order_id"] = found_oid if found_oid != "-" else oid

            if order_st not in TERMINAL_STATUSES and found_oid != "-":
                try:
                    client.cancel_order(found_oid)
                    detail = _poll_until_terminal(client, found_oid, timeout_sec=15, poll_interval=2.0)
                    order_st = str(detail.get("status", "")).upper()
                except Exception as exc:
                    msg = f"对账撤单 {pid}/{ikey} (orderId={found_oid}) 失败: {exc}"
                    print(f"  {RED}🛑 {msg}{RESET}")
                    append_audit(run_id, mode_tag, "RECONCILE_CANCEL_FAIL", "BLOCKED", msg, symbol=sym, side=side, order_id=found_oid)
                    audit_summary_lines.append(f"• 🛑 **[撤单失败]** {msg}")
                    all_resolved = False
                    continue

            if order_st not in TERMINAL_STATUSES:
                msg = f"订单 {pid}/{ikey} (orderId={found_oid}) 撤单后仍非终态 {order_st}，强制中止！"
                print(f"  {RED}🛑 {msg}{RESET}")
                rec["status"] = "PENDING_RECONCILE"
                save_state(state)
                append_audit(run_id, mode_tag, "RECONCILE_UNRESOLVED", "BLOCKED", msg, symbol=sym, side=side, order_id=found_oid)
                audit_summary_lines.append(f"• 🛑 **[未决阻断]** {msg}")
                all_resolved = False
                continue

            filled_qty = Decimal(str(detail.get("filledQty") or "0"))
            req_qty = Decimal(str(rec.get("requested_qty") or "0"))
            avg_px = float(detail.get("avgFilledPrice") or rec.get("limit_price") or 0.0)
            rec["filled_qty"] = decimal_to_plain_str(filled_qty)
            rec["avg_filled_price"] = avg_px
            rec["final_exchange_status"] = order_st

            if filled_qty <= Decimal("0"):
                rec["status"] = "FAILED_ZERO_FILL"
                save_state(state)
            else:
                # 先获取权威持仓，失败则严禁标 DONE、严禁回退脏本地股数（fail-closed）！
                try:
                    auth_holdings = client.reconstruct_equity_holdings(target_symbols=get_pool_symbols())
                except Exception as exc:
                    msg = f"对账结算 {pid}/{ikey} 时权威持仓重建失败，保持 PENDING_RECONCILE 并中止: {exc}"
                    print(f"  {RED}🛑 {msg}{RESET}")
                    rec["status"] = "PENDING_RECONCILE"
                    save_state(state)
                    append_audit(run_id, mode_tag, "RECONCILE_SYNC_FAIL", "BLOCKED", msg, symbol=sym, side=side, order_id=found_oid)
                    audit_summary_lines.append(f"• 🛑 **[对账持仓同步失败]** {msg}")
                    all_resolved = False
                    continue

                prev_cum_usd = float(rec.get("cum_notional_usd") or 0.0)
                rec["cum_notional_usd"] = round(prev_cum_usd + float(filled_qty) * avg_px, 4)
                exec_ts = detail.get("updatedAt") or detail.get("createdAt")
                exec_date_str = (
                    datetime.fromtimestamp(int(exec_ts) / 1000.0, tz=ET_TZ).strftime("%Y-%m-%d")
                    if exec_ts and int(exec_ts) > 0
                    else now_et.strftime("%Y-%m-%d")
                )
                unfilled_qty = max(Decimal("0"), req_qty - filled_qty)
                unfilled_is_dust = (avg_px > 0) and (float(unfilled_qty) * avg_px < DUST_POSITION_USD)
                was_constrained = bool(rec.get("was_cash_starved")) or bool(rec.get("was_qty_capped"))
                is_complete = (
                    (not was_constrained)
                    and ((order_st == "FILLED") or (req_qty > 0 and unfilled_qty <= Decimal("1e-9")) or unfilled_is_dust)
                )
                # 在同一次原子 save_state 中同步更新订单状态 + 权威股数 + 止损冷静期（杜绝崩溃割裂！）
                _apply_fill_to_local_position(
                    state=state,
                    symbol=sym,
                    side=side,
                    filled_qty=filled_qty,
                    avg_px=avg_px,
                    is_stop_loss=bool(rec.get("is_stop_loss", False)),
                    signal_date_str=orig_sig_date,
                    exec_date_str=exec_date_str,
                    authoritative_shares=auth_holdings.get(sym, Decimal("0")),
                )
                rec["status"] = "DONE" if is_complete else "PARTIAL_DONE"
                save_state(state)

            msg = f"对账结算 {pid}/{ikey}: exchange={order_st}, filled={rec['filled_qty']}/{rec.get('requested_qty')} -> {rec['status']}"
            print(f"  ✅ {msg}")
            append_audit(
                run_id, mode_tag, "RECONCILE_SETTLED", rec["status"], msg,
                symbol=sym, side=side, quantity=rec["filled_qty"], order_id=found_oid,
            )
            audit_summary_lines.append(f"• 🔎 **[全局对账]** {msg}")

    return all_resolved


def _execute_live_order_with_persistence(
    client: BinanceStocksClient,
    state: dict,
    plan_id: str,
    intent_key: str,
    symbol: str,
    side: str,
    limit_px_str: str,
    qty_str: str,
    notional: float,
    spread: float,
    reason: str,
    is_stop_loss: bool,
    signal_date_str: str,
    now_et: datetime,
    settings: RuntimeSettings,
    run_id: str,
    mode_tag: str,
    audit_summary_lines: List[str],
    allow_tuesday_resume: bool = False,
    was_cash_starved: bool = False,
    was_qty_capped: bool = False,
    pre_trade_real_shares: Optional[Decimal] = None,
) -> Tuple[str, Decimal, float]:
    """
    核心单笔下单状态机：
    - 每笔发单前复检当前时刻是否仍在 RTH 常规窗口内（防止长拆单跨过 11:00 ET 继续发新单）；
    - 累加历史 cum_notional_usd（绝不因多次重试覆盖丢失前序已买金额）；
    - 下单前先持久化 SUBMITTING + 确定性 clientOrderId + was_cash_starved/was_qty_capped；
    - 仅明确 4xx 业务拒单或 F/REJECTED ACK 标 FAILED_ZERO_FILL，其余一律 PENDING_RECONCILE -> UNRESOLVED。
    """
    cur_et = datetime.now(ET_TZ)
    rth_still_ok, rth_still_msg = check_rth_window(cur_et, allow_tuesday_resume=allow_tuesday_resume)
    if not rth_still_ok:
        msg = f"[{side}] {symbol} 发单前二次复检已超出常规盘执行窗口({rth_still_msg})，停止发送新单！"
        print(f"  {RED}🛑 [护栏1窗口截止] {msg}{RESET}")
        append_audit(run_id, mode_tag, "GUARDRAIL_RTH_EXPIRED", "BLOCKED", msg, symbol=symbol, side=side)
        audit_summary_lines.append(f"• 🛑 **[{side}] {symbol} 超出执行窗口停发**：{rth_still_msg}")
        return "FAILED_ZERO_FILL", Decimal("0"), 0.0

    plan_exec = state.setdefault("plan_executions", {}).setdefault(plan_id, {})
    prev_rec = plan_exec.get(intent_key) or {}
    attempt = int(prev_rec.get("attempt") or 0) + 1
    prev_cum_usd = float(prev_rec.get("cum_notional_usd") or 0.0)
    cid = make_deterministic_cid(plan_id, intent_key, attempt=attempt)

    plan_exec[intent_key] = {
        "symbol": symbol,
        "side": side,
        "status": "SUBMITTING",
        "attempt": attempt,
        "client_order_id": cid,
        "order_id": None,
        "limit_price": limit_px_str,
        "requested_qty": qty_str,
        "filled_qty": "0",
        "cum_notional_usd": prev_cum_usd,
        "was_cash_starved": was_cash_starved,
        "was_qty_capped": was_qty_capped,
        "is_stop_loss": is_stop_loss,
        "signal_date": signal_date_str,
        "reason": reason,
        "updated_at_et": cur_et.strftime("%Y-%m-%d %H:%M:%S"),
    }
    save_state(state)

    try:
        ack = client.place_limit_order(
            symbol=symbol,
            side=side,
            price_str=limit_px_str,
            quantity_str=qty_str,
            trading_session="RTH",
            time_in_force="DAY",
            quote_asset="USDC",
            wallet_type=settings.wallet_type if side == "BUY" else None,
            client_order_id=cid,
        )
    except BinanceAPIError as exc:
        if exc.is_definitive_rejection:
            plan_exec[intent_key]["status"] = "FAILED_ZERO_FILL"
            plan_exec[intent_key]["detail"] = str(exc)
            save_state(state)
            msg = f"[{side}] {symbol} 被交易所明确拒单: {exc}"
            print(f"  {RED}❌ {msg}{RESET}")
            append_audit(
                run_id, mode_tag, f"LIVE_ORDER_{side}_REJECTED", "FAILED_ZERO_FILL", str(exc),
                symbol=symbol, side=side, quantity=qty_str, limit_price=limit_px_str,
                notional_usd=f"{notional:.2f}", spread_pct=f"{spread*100:.3f}%",
            )
            audit_summary_lines.append(f"• ❌ **[{side}] {symbol} 被拒**：{exc}")
            return "FAILED_ZERO_FILL", Decimal("0"), 0.0

        # 5xx / -1007 超时 / -1000 未知：结果不确定！强制保留待对账并阻断后续所有订单！
        plan_exec[intent_key]["status"] = "PENDING_RECONCILE"
        plan_exec[intent_key]["detail"] = f"下单返回不确定服务端错误(需查单对账): {exc}"
        save_state(state)
        msg = f"[{side}] {symbol} 下单返回不确定错误(cid={cid})，强制转待对账并中止后续执行: {exc}"
        print(f"  {RED}🛑 {msg}{RESET}")
        append_audit(
            run_id, mode_tag, f"LIVE_ORDER_{side}_UNCERTAIN", "PENDING_RECONCILE", msg,
            symbol=symbol, side=side, quantity=qty_str, limit_price=limit_px_str,
            notional_usd=f"{notional:.2f}", spread_pct=f"{spread*100:.3f}%",
        )
        audit_summary_lines.append(f"• 🛑 **[{side}] {symbol} 结果未知待对账** (`{cid}`)")
        return "UNRESOLVED", Decimal("0"), 0.0
    except Exception as exc:
        plan_exec[intent_key]["status"] = "PENDING_RECONCILE"
        plan_exec[intent_key]["detail"] = f"下单网络异常(结果未知): {exc}"
        save_state(state)
        msg = f"[{side}] {symbol} 下单网络异常(cid={cid})，结果未知，已锁待对账并中止后续执行: {exc}"
        print(f"  {RED}🛑 {msg}{RESET}")
        append_audit(
            run_id, mode_tag, f"LIVE_ORDER_{side}_UNKNOWN", "PENDING_RECONCILE", msg,
            symbol=symbol, side=side, quantity=qty_str, limit_price=limit_px_str,
            notional_usd=f"{notional:.2f}", spread_pct=f"{spread*100:.3f}%",
        )
        audit_summary_lines.append(f"• 🛑 **[{side}] {symbol} 通信异常待对账** (`{cid}`)")
        return "UNRESOLVED", Decimal("0"), 0.0

    oid = str((ack or {}).get("orderId") or "-")
    ack_st = str((ack or {}).get("status") or "UNKNOWN").upper()
    print(f"  🚀 [实盘已发{side}] {symbol} qty={qty_str} @ ${limit_px_str} -> ack={ack_st}, orderId={oid}")

    if ack_st in {"F", "FAILED", "REJECTED"}:
        plan_exec[intent_key]["status"] = "FAILED_ZERO_FILL"
        plan_exec[intent_key]["detail"] = f"明确失败ACK: {ack}"
        save_state(state)
        append_audit(
            run_id, mode_tag, f"LIVE_ORDER_{side}_FAILED", ack_st, str(ack),
            symbol=symbol, side=side, quantity=qty_str, limit_price=limit_px_str,
            notional_usd=f"{notional:.2f}", order_id=oid,
        )
        audit_summary_lines.append(f"• ❌ **[{side}] {symbol} 未受理**：ack={ack_st}")
        return "FAILED_ZERO_FILL", Decimal("0"), 0.0

    if oid == "-":
        # 既非明确拒绝又缺 orderId -> 结果不确定，转待对账阻断
        plan_exec[intent_key]["status"] = "PENDING_RECONCILE"
        plan_exec[intent_key]["detail"] = f"不完整ACK缺少orderId: {ack}"
        save_state(state)
        append_audit(
            run_id, mode_tag, f"LIVE_ORDER_{side}_INCOMPLETE_ACK", "PENDING_RECONCILE", str(ack),
            symbol=symbol, side=side, quantity=qty_str, limit_price=limit_px_str,
        )
        audit_summary_lines.append(f"• 🛑 **[{side}] {symbol} ACK不完整待对账** (`{cid}`)")
        return "UNRESOLVED", Decimal("0"), 0.0

    # 只要拿到有效 orderId（无论 ack_st 为 S / P / NEW），一律落盘并进入轮询终态！
    plan_exec[intent_key]["order_id"] = oid
    plan_exec[intent_key]["status"] = "OPEN"
    save_state(state)

    try:
        detail = _poll_until_terminal(client, oid, timeout_sec=45, poll_interval=3.0)
        final_st = str(detail.get("status") or "UNKNOWN").upper()
        if final_st not in TERMINAL_STATUSES:
            print(f"     ⚠️ 45s 未终结 (status={final_st})，主动撤单 {oid} 并确认最终成交量...")
            try:
                client.cancel_order(oid)
            except Exception as cexc:
                print(f"     ⚠️ 撤单提示（可能刚好成交）: {cexc}")
            detail = _poll_until_terminal(client, oid, timeout_sec=15, poll_interval=2.0)
            final_st = str(detail.get("status") or "UNKNOWN").upper()
    except Exception as exc:
        plan_exec[intent_key]["status"] = "PENDING_RECONCILE"
        plan_exec[intent_key]["detail"] = f"轮询/撤单异常: {exc}"
        save_state(state)
        msg = f"[{side}] {symbol} (orderId={oid}) 轮询异常，已标待对账并中止后续执行: {exc}"
        print(f"  {RED}🛑 {msg}{RESET}")
        append_audit(
            run_id, mode_tag, f"LIVE_ORDER_{side}_POLL_ERR", "PENDING_RECONCILE", msg,
            symbol=symbol, side=side, quantity=qty_str, limit_price=limit_px_str, order_id=oid,
        )
        audit_summary_lines.append(f"• 🛑 **[{side}] {symbol} 查单异常待对账** (orderId=`{oid}`)")
        return "UNRESOLVED", Decimal("0"), 0.0

    if final_st not in TERMINAL_STATUSES:
        plan_exec[intent_key]["status"] = "PENDING_RECONCILE"
        plan_exec[intent_key]["detail"] = f"撤单后仍非终态: {final_st}"
        save_state(state)
        msg = f"[{side}] {symbol} (orderId={oid}) 撤单后仍为 {final_st}，强制中止！"
        print(f"  {RED}🛑 {msg}{RESET}")
        append_audit(
            run_id, mode_tag, f"LIVE_ORDER_{side}_UNRESOLVED", "PENDING_RECONCILE", msg,
            symbol=symbol, side=side, quantity=qty_str, limit_price=limit_px_str, order_id=oid,
        )
        audit_summary_lines.append(f"• 🛑 **[{side}] {symbol} 未终结({final_st})**，已阻断后续发单")
        return "UNRESOLVED", Decimal("0"), 0.0

    filled_qty = Decimal(str(detail.get("filledQty") or "0"))
    avg_px = float(detail.get("avgFilledPrice") or limit_px_str)
    filled_str = decimal_to_plain_str(filled_qty)
    print(f"     -> 订单终态: {final_st} | filledQty={filled_str} | avgFilledPrice={avg_px:.4f}")

    plan_exec[intent_key]["filled_qty"] = filled_str
    plan_exec[intent_key]["avg_filled_price"] = avg_px
    plan_exec[intent_key]["final_exchange_status"] = final_st

    if filled_qty <= Decimal("0"):
        plan_exec[intent_key]["status"] = "FAILED_ZERO_FILL"
        save_state(state)
        append_audit(
            run_id, mode_tag, f"LIVE_ORDER_{side}", final_st, f"0成交: {reason}",
            symbol=symbol, side=side, quantity="0", limit_price=limit_px_str,
            notional_usd="0.00", spread_pct=f"{spread*100:.3f}%", order_id=oid,
        )
        audit_summary_lines.append(f"• ⚠️ **[实盘{side}] {symbol} {final_st} (0 成交)**，不锁周，可窗口内重试")
        return "FAILED_ZERO_FILL", Decimal("0"), 0.0

    real_notional = float(filled_qty) * avg_px
    plan_exec[intent_key]["cum_notional_usd"] = round(prev_cum_usd + real_notional, 4)

    auth_rem: Optional[Decimal] = None
    if pre_trade_real_shares is not None:
        auth_rem = (
            max(Decimal("0"), pre_trade_real_shares - filled_qty)
            if side == "SELL"
            else (pre_trade_real_shares + filled_qty)
        )
    _apply_fill_to_local_position(
        state=state,
        symbol=symbol,
        side=side,
        filled_qty=filled_qty,
        avg_px=avg_px,
        is_stop_loss=is_stop_loss,
        signal_date_str=signal_date_str,
        exec_date_str=now_et.strftime("%Y-%m-%d"),
        authoritative_shares=auth_rem,
    )

    req_qty_d = Decimal(qty_str)
    unfilled_d = max(Decimal("0"), req_qty_d - filled_qty)
    # 精准判定：若因资金缩买或 maxQty 截量，绝不标 DONE！
    constrained = was_cash_starved or was_qty_capped
    order_done = (
        (not constrained)
        and ((final_st == "FILLED") or (unfilled_d <= Decimal("1e-9")) or (float(unfilled_d) * avg_px < DUST_POSITION_USD))
    )
    plan_exec[intent_key]["status"] = "DONE" if order_done else "PARTIAL_DONE"
    save_state(state)

    append_audit(
        run_id, mode_tag, f"LIVE_ORDER_{side}", final_st, reason,
        symbol=symbol, side=side, quantity=filled_str, limit_price=f"{avg_px:.4f}",
        notional_usd=f"{real_notional:.2f}", spread_pct=f"{spread*100:.3f}%", order_id=oid,
    )
    audit_summary_lines.append(
        f"• ✅ **[实盘{side}] {symbol} {final_st}**：成交 `{filled_str}` 股 @ `${avg_px:.2f}`"
        f"（实额 **${real_notional:,.2f}**，点差 `{spread*100:.3f}%`）"
    )
    return ("DONE" if order_done else "PARTIAL_DONE"), filled_qty, avg_px


# =============================================================================
# 五、模式 B/C：执行引擎（--mode execute --dry-run / --live）
# =============================================================================
def run_execute_mode(
    settings: RuntimeSettings,
    is_live: bool,
    offline_sim: bool,
    run_id: str,
) -> None:
    mode_tag = "execute:LIVE" if is_live else "execute:DRY_RUN"
    now_et = datetime.now(ET_TZ)
    week_key = get_et_week_key(now_et)
    state = load_or_init_state(settings)
    symbols = get_pool_symbols()
    names = get_pool_names()

    print("=" * 98)
    if is_live:
        print(f"{BOLD}{RED}🚨 Binance US ETF v2.2 — 实盘执行模式 (--mode execute --live) 🚨{RESET}")
    else:
        print(f"{BOLD}{CYAN}🛡️  Binance US ETF v2.2 — 安全模拟执行 (--mode execute --dry-run，绝不发真实订单){RESET}")
    print("=" * 98)

    # 兼容旧版 v2.0 周锁（旧版 dict 无 status 字段时默认视作 COMPLETED，避免升级后重下旧周订单）
    week_rec = (state.get("executed_weeks") or {}).get(week_key)
    week_completed = isinstance(week_rec, dict) and (week_rec.get("status", "COMPLETED") == "COMPLETED")
    allow_tuesday_resume = isinstance(week_rec, dict) and (week_rec.get("status") == "PARTIAL")
    has_any_unresolved_history = any(
        isinstance(rec, dict) and rec.get("status") in {"SUBMITTING", "OPEN", "PENDING_RECONCILE"}
        for pexec in (state.get("plan_executions") or {}).values()
        if isinstance(pexec, dict)
        for rec in pexec.values()
    )

    now_bj_str = datetime.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M")
    now_et_str = now_et.strftime("%Y-%m-%d %H:%M")
    audit_summary_lines: List[str] = [
        f"**🕒 运行时间**：北京 `{now_bj_str}` ｜ 美东 `{now_et_str} ET`",
    ]

    # 最高优先级：任何实盘启动，先对历史未决订单做全局对账（不受新单 RTH 时段或计划文件缺失限制！）
    client: Optional[BinanceStocksClient] = None
    if is_live:
        if offline_sim:
            raise RuntimeError("--live 实盘模式严禁与 --offline-sim 同时使用！")
        if not settings.has_credentials:
            msg = "实盘模式缺少有效的 BINANCE_API_KEY / BINANCE_API_SECRET，强制中止！"
            print(f"\n{RED}🛑 {msg}{RESET}")
            append_audit(run_id, mode_tag, "GUARDRAIL_CREDS", "BLOCKED", msg)
            send_webhook(settings.webhook_url, "🛑 美股实盘中止", msg, settings.proxies, template="red")
            return
        client = BinanceStocksClient(settings)
        if has_any_unresolved_history:
            reconciled_ok = _reconcile_all_unfinished_intents(
                client=client,
                state=state,
                now_et=now_et,
                run_id=run_id,
                mode_tag=mode_tag,
                audit_summary_lines=audit_summary_lines,
            )
            if not reconciled_ok:
                msg = "存在无法确认终态的历史遗留订单，为防重复下单已强制中止，请人工核查币安 App！"
                print(f"\n{RED}🛑 {msg}{RESET}")
                send_webhook(settings.webhook_url, "🛑 美股实盘对账中止", "\n".join(audit_summary_lines), settings.proxies, template="red")
                return

    if is_live and week_completed:
        msg = f"本周 ({week_key}) 计划已全部完成且历史未决单已清零，幂等静默跳过。"
        print(f"{GREEN}✅ {msg}{RESET}")
        append_audit(run_id, mode_tag, "GUARDRAIL_IDEMPOTENCY", "SKIPPED", msg)
        return

    if not PENDING_PLAN_FILE.exists():
        msg = f"未找到 {PENDING_PLAN_FILE.name}，请先在周五收盘后运行 --mode signal 生成执行计划！"
        print(f"{RED}❌ {msg}{RESET}")
        append_audit(run_id, mode_tag, "PLAN_MISSING", "ABORT", msg)
        return

    with open(PENDING_PLAN_FILE, "r", encoding="utf-8") as f:
        plan = json.load(f)

    plan_id = str(plan["plan_id"])
    signal_date_str = str(plan["signal_date"])
    signal_date = pd.Timestamp(signal_date_str).date()
    plan_age_days = (now_et.date() - signal_date).days
    is_first_friday = bool(plan.get("is_first_friday_of_month", False))
    desired_active: List[str] = list(plan.get("desired_active_symbols") or [])
    target_weights: Dict[str, float] = {k: float(v) for k, v in (plan.get("target_weights_if_active") or {}).items()}
    ref_closes: Dict[str, float] = {k: float(v) for k, v in (plan.get("ref_closes") or {}).items()}
    base_intents: List[dict] = list(plan.get("intents") or [])

    audit_summary_lines.append(f"**📋 计划信息**：`{plan_id}`（信号日 `{signal_date_str}`，周次 `{week_key}`）")
    print(
        f"读取计划: {plan_id} | 信号日: {signal_date_str} (距今 {plan_age_days} 天) | "
        f"基础指令: {len(base_intents)} 笔 | 首周五动态调仓: {'开启' if is_first_friday else '关闭'}"
    )

    effective_tuesday_resume = allow_tuesday_resume or (
        bool((state.get("plan_executions") or {}).get(plan_id)) and not week_completed
    )
    rth_ok, rth_msg = check_rth_window(now_et, allow_tuesday_resume=effective_tuesday_resume)
    plan_too_stale = plan_age_days > 4 or plan_age_days < 0
    plan_valid_live = bool(plan.get("signal_valid_for_live", False)) and (not bool(plan.get("degraded", False)))

    print(f"\n{BOLD}【6 道保命护栏预检】{RESET}")
    print(f"  [护栏1 常规交易时段锁] {'✅ ' + rth_msg if rth_ok else '❌ ' + rth_msg}")
    print(f"  [计划完整性与新鲜度]  {'✅ 通过' if (plan_valid_live and not plan_too_stale) else '❌ 降级/非周五/过期计划'}")
    print(f"  [护栏2 幂等与未决检查] ✅ 全局未决对账完成")
    print(f"  [护栏3 限价与点差保护] 仅发 LIMIT (RTH/DAY)，点差>{EXEC_SPREAD_BLOCK_PCT*100:.1f}%熔断")
    print(f"  [护栏4 资金熔断上限]  单笔买入上限 ${settings.max_order_usd:,.2f} | 总买入上限 ${settings.max_total_order_usd:,.2f}")

    if is_live and not rth_ok:
        print(f"\n{RED}🛑 [护栏1拦截] {rth_msg}{RESET}")
        append_audit(run_id, mode_tag, "GUARDRAIL_RTH", "BLOCKED", rth_msg)
        send_webhook(settings.webhook_url, "⚠️ 美股实盘被RTH锁拦截", rth_msg, settings.proxies, template="orange")
        return

    # -------------------------------------------------------------------------
    # 读取币安实时状态与挂单检查
    # -------------------------------------------------------------------------
    use_mock = (not is_live) and (offline_sim or not settings.has_credentials)
    rules_map: Dict[str, dict] = {}
    free_usdc = Decimal(str(state.get("sim_cash_usd", settings.sim_init_cash_usd)))
    total_usdc = free_usdc
    earn_usdc = Decimal("0")
    other_whitelist_cash_usd = Decimal("0")  # 非 USDC 活期 + 全白名单现货/资金钱包（与 signal 总权益口径 100% 统一！）
    earn_product_id = "USDC001"
    live_holdings: Dict[str, Decimal] = {
        s: Decimal(str(state["positions"][s].get("shares") or "0")) for s in symbols
    }

    if use_mock:
        print(f"\n{YELLOW}⚠️ [离线模拟模式] 使用本地缓存构造模拟盘口（点差 0.05%）进行 --dry-run 演练。{RESET}")
        for s in symbols:
            rules_map[s] = {
                "symbol": s,
                "tradability": "BUY_SELL",
                "fractionable": True,
                "stepSize": "0.0001",
                "minQty": "0.0001",
                "maxQty": "100000",
                "minNotional": "5",
                "maxNotional": "100000",
            }
    else:
        if client is None:
            client = BinanceStocksClient(settings)

        if is_live and not plan_valid_live:
            msg = f"计划 {plan_id} 为降级/非周五/未定格计划（degraded={plan.get('degraded')}, skip={plan.get('skip_reason')}），严禁用于 --live 实盘！"
            print(f"\n{RED}🛑 [计划拦截] {msg}{RESET}")
            append_audit(run_id, mode_tag, "GUARDRAIL_INVALID_PLAN", "BLOCKED", msg)
            send_webhook(settings.webhook_url, "🛑 美股实盘拒绝无效计划", msg, settings.proxies, template="red")
            return

        if is_live and plan_too_stale:
            msg = f"计划过期（信号日 {signal_date_str}，距今 {plan_age_days} 天 > 4 天），强制中止！"
            print(f"\n{RED}🛑 {msg}{RESET}")
            append_audit(run_id, mode_tag, "GUARDRAIL_STALE_PLAN", "BLOCKED", msg)
            send_webhook(settings.webhook_url, "🛑 美股实盘拦截过期计划", msg, settings.proxies, template="red")
            return

        if not base_intents and not is_first_friday:
            print(f"{GREEN}✅ 本周计划无任何买卖或调仓指令，安全结束。{RESET}")
            append_audit(run_id, mode_tag, "NO_INTENTS", "OK", "本周无操作指令")
            if is_live:
                state["executed_weeks"][week_key] = {
                    "status": "COMPLETED",
                    "executed_at_et": now_et.strftime("%Y-%m-%d %H:%M:%S"),
                    "plan_id": plan_id,
                    "run_id": run_id,
                }
                save_state(state)
            return

        open_orders = client.get_open_orders()
        if open_orders:
            msg = f"检测到账户存在 {len(open_orders)} 笔未成交美股挂单，安全中止！请先在币安 App 处理。"
            print(f"\n{RED}🛑 [护栏2b拦截] {msg}{RESET}")
            append_audit(run_id, mode_tag, "GUARDRAIL_OPEN_ORDERS", "BLOCKED", msg)
            audit_summary_lines.append(f"• 🛑 **[护栏2b拦截]** {msg}")
            if is_live:
                send_webhook(settings.webhook_url, "🛑 美股实盘被挂单锁拦截", "\n".join(audit_summary_lines), settings.proxies, template="red")
                return

        bal = _get_trading_usdc(client, settings)
        free_usdc = bal["free"]
        total_usdc = bal["total"]
        earn_pos = client.get_simple_earn_usdc_position()
        earn_usdc = Decimal(str(earn_pos.get("total_amount") or "0"))
        earn_product_id = str(earn_pos.get("product_id") or "USDC001")
        # 统一总权益口径：计入全部白名单其他钱包与非 USDC 活期（与 signal 完全对齐，零重复计数）
        other_whitelist_cash_usd = _get_other_whitelist_cash(client, settings)
        # 单次全量持仓重建（避免在循环中重复拉取 4 遍触发限频）
        reconstructed_once = client.reconstruct_equity_holdings(target_symbols=symbols)
        live_holdings = {s: reconstructed_once.get(s, Decimal("0")) for s in symbols}
        rules_map = client.get_symbol_rules_map()
        print(
            f"\n  ✅ 币安实时状态 | {settings.wallet_type} free=${free_usdc:,.2f}, total=${total_usdc:,.2f} | "
            f"活期USDC=${earn_usdc:,.2f} | 其他白名单稳定币=${other_whitelist_cash_usd:,.2f} | 未成交挂单: {len(open_orders)} 笔"
        )

    if use_mock and not base_intents and not is_first_friday:
        print(f"{GREEN}✅ 本周计划无任何买卖或调仓指令，安全结束。{RESET}")
        return

    hold_summary = (
        ", ".join(f"{s}:{decimal_to_plain_str(q)}" for s, q in live_holdings.items() if q > Decimal("1e-9"))
        or "全空仓 (0)"
    )
    audit_summary_lines.extend(
        [
            f"**💰 执行前账户**：`CARD` 可用 **${free_usdc:,.2f}**（总计 `${total_usdc:,.2f}`）｜ 活期 USDC **${earn_usdc:,.2f}** ｜ 持仓 `{hold_summary}`",
            "---",
            "**🛡️ 6 道安全护栏体检**：",
            f"• 护栏1 常规盘锁：{'✅ 通过' if rth_ok else '❌ 未通过'}（{rth_msg}）",
            f"• 护栏2 幂等对账：✅ 已完成全局对账 ｜ 计划有效：{'✅' if plan_valid_live else '❌ 降级/非周五'}",
            f"• 护栏3 限价点差：仅 LIMIT (RTH/DAY)，点差 > `{EXEC_SPREAD_BLOCK_PCT*100:.1f}%` 熔断",
            f"• 护栏4 资金熔断：单笔买入上限 `${settings.max_order_usd:,.0f}` ｜ 总买入上限 `${settings.max_total_order_usd:,.0f}`",
            f"• 💰 活期自动吃息：`{'开启 (USDC001)' if settings.auto_earn_idle_usdc else '关闭'}`",
            "---",
            "**🎯 逐笔盘口与执行结果**：",
        ]
    )

    def _sync_live_account_once() -> None:
        nonlocal free_usdc, total_usdc, earn_usdc, other_whitelist_cash_usd, live_holdings
        if is_live and client is not None:
            b = _get_trading_usdc(client, settings)
            free_usdc = b["free"]
            total_usdc = b["total"]
            ep = client.get_simple_earn_usdc_position()
            earn_usdc = Decimal(str(ep.get("total_amount") or "0"))
            other_whitelist_cash_usd = _get_other_whitelist_cash(client, settings)
            rec_map = client.reconstruct_equity_holdings(target_symbols=symbols)
            live_holdings = {s: rec_map.get(s, Decimal("0")) for s in symbols}

    def _fetch_quote(sym: str) -> Tuple[Decimal, Decimal, float]:
        ref_c = ref_closes.get(sym, 100.0)
        if use_mock:
            mid = Decimal(str(ref_c))
            bid = (mid * Decimal("0.99975")).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
            ask = (mid * Decimal("1.00025")).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
            if ask <= bid:
                ask = bid + Decimal("0.01")
        else:
            assert client is not None
            q = client.get_quote(sym)
            if not q or not q.get("bidPrice") or not q.get("askPrice"):
                raise RuntimeError(f"{sym} 实时报价为空（可能处于非交易时段）")
            bid = Decimal(str(q["bidPrice"]))
            ask = Decimal(str(q["askPrice"]))
        if bid <= 0 or ask <= 0 or ask < bid:
            raise RuntimeError(f"{sym} 盘口异常: bid={bid}, ask={ask}")
        mid = (bid + ask) / Decimal("2")
        spread = float((ask - bid) / mid)
        return bid, ask, spread

    def _compute_live_total_equity(sold_proceeds_floor: float = 0.0) -> Tuple[float, Dict[str, float], Dict[str, float]]:
        """
        基于【CARD 总 USDC (free+locked+freeze) + 当前剩余持仓实时市值】计算真实总权益；
        若刚卖出后交易所 T+1 资金暂未显示在 free/locked/freeze 中，则以 sold_proceeds_floor 保底避免权益凭空蒸发。
        """
        pos_vals: Dict[str, float] = {}
        prices: Dict[str, float] = {}
        for s in symbols:
            q = live_holdings.get(s, Decimal("0"))
            if q <= Decimal("1e-9"):
                pos_vals[s] = 0.0
                prices[s] = ref_closes.get(s, 0.0)
                continue
            try:
                bid, ask, _ = _fetch_quote(s)
                px = float((bid + ask) / Decimal("2"))
            except Exception:
                px = ref_closes.get(s, 0.0)
            prices[s] = px
            pos_vals[s] = float(q) * px
        eff_cash = max(float(total_usdc), sold_proceeds_floor) + float(earn_usdc) + float(other_whitelist_cash_usd)
        return eff_cash + sum(pos_vals.values()), pos_vals, prices

    def _run_sell_task(
        intent_key: str,
        sym: str,
        target_sell_qty: Decimal,
        is_full_exit: bool,
        is_stop_loss: bool,
        reason: str,
    ) -> Tuple[bool, bool, float]:
        """
        执行单只标的卖出（使用单调递增 slice_seq 永不复用旧下标；按实际剩余可交易仓位判定是否真正完成）。
        返回 (completed_or_skipped, has_unresolved_halt, realized_proceeds_usd)。
        """
        plan_exec = state.setdefault("plan_executions", {}).setdefault(plan_id, {})
        parent_rec = plan_exec.setdefault(
            intent_key,
            {"status": "PENDING", "symbol": sym, "side": "SELL", "next_slice": 0, "cum_filled_qty": "0"},
        )
        if parent_rec.get("status") == "DONE":
            print(f"  ⏭️  [幂等跳过] {intent_key} 已完成。")
            return True, False, 0.0

        rule = rules_map.get(sym)
        if not rule or rule.get("tradability") not in {"BUY_SELL", "SELL"}:
            msg = f"{sym} 当前不可卖出 (tradability={(rule or {}).get('tradability')})，跳过"
            print(f"  {RED}🛑 {msg}{RESET}")
            append_audit(run_id, mode_tag, "ORDER_BLOCKED", "BLOCKED", msg, symbol=sym, side="SELL")
            audit_summary_lines.append(f"• 🛑 **[SELL] {sym} 拦截**：{msg}")
            return False, False, 0.0

        try:
            bid, ask, spread = _fetch_quote(sym)
        except Exception as exc:
            msg = f"{sym} 获取报价失败，暂停卖出: {exc}"
            print(f"  {RED}🛑 {msg}{RESET}")
            append_audit(run_id, mode_tag, "QUOTE_FAILED", "BLOCKED", msg, symbol=sym, side="SELL")
            audit_summary_lines.append(f"• 🛑 **[SELL] {sym} 报价异常**：{exc}")
            return False, False, 0.0

        if spread > EXEC_SPREAD_BLOCK_PCT:
            msg = f"{sym} 买卖点差 {spread*100:.3f}% 超过 {EXEC_SPREAD_BLOCK_PCT*100:.1f}% 熔断线，暂停卖出！"
            print(f"  {RED}🛑 [护栏3拦截] {msg}{RESET}")
            append_audit(
                run_id, mode_tag, "GUARDRAIL_SPREAD", "BLOCKED", msg,
                symbol=sym, side="SELL", spread_pct=f"{spread*100:.3f}%",
            )
            audit_summary_lines.append(
                f"• 🛑 **[SELL] {sym} 被护栏3拦截**：Bid=`${bid:.2f}` / Ask=`${ask:.2f}`，"
                f"点差 **`{spread*100:.3f}%`** > `{EXEC_SPREAD_BLOCK_PCT*100:.1f}%`"
            )
            return False, False, 0.0

        limit_px_str = format_limit_price(bid * Decimal(str(1.0 - LIMIT_SELL_SLIPPAGE)), "SELL")
        limit_px = Decimal(limit_px_str)
        step_size = str(rule.get("stepSize") or "0.0001") if rule.get("fractionable", True) else "1"
        min_notional = max(float(rule.get("minNotional") or 5.0), DUST_POSITION_USD)
        min_qty = Decimal(str(rule.get("minQty") or "0"))
        max_qty = Decimal(str(rule.get("maxQty") or "1000000000"))
        max_notional_rule = float(rule.get("maxNotional") or 1e9)

        # target_sell_qty 已由调用方基于当前最新持仓算出，本轮仅扣减 sold_this_call（绝不重复扣减前次运行历史！）
        held_qty = live_holdings.get(sym, Decimal("0"))
        remaining_target = held_qty if is_full_exit else min(held_qty, max(Decimal("0"), target_sell_qty))
        remaining_aligned = align_quantity_to_step(remaining_target, step_size)

        if remaining_aligned <= 0 or remaining_aligned < min_qty or float(remaining_aligned * limit_px) < min_notional:
            msg = f"{sym} 剩余待卖 {remaining_aligned} 股 (约 ${float(remaining_aligned * limit_px):.2f}) 低于门槛 ${min_notional:.2f}（已清空/微尘）"
            print(f"  {YELLOW}⚠️ {msg}{RESET}")
            append_audit(run_id, mode_tag, "ORDER_SKIPPED", "SKIPPED", msg, symbol=sym, side="SELL")
            if is_live:
                parent_rec["status"] = "DONE"
                save_state(state)
            return True, False, 0.0

        # 计算每笔安全拆单上限（同时受 MAX_ORDER_USD、maxNotional 和 maxQty 约束）
        effective_slice_usd = min(settings.max_order_usd * 0.95, max_notional_rule * 0.95)
        max_slice_qty = min(
            max_qty,
            align_quantity_to_step(Decimal(str(effective_slice_usd)) / limit_px, step_size),
        )
        if max_slice_qty <= 0:
            msg = f"{sym} 单股价格超出单笔上限 ${settings.max_order_usd:,.0f}，无法拆单卖出！"
            print(f"  {RED}🛑 {msg}{RESET}")
            audit_summary_lines.append(f"• 🛑 **[SELL] {sym} 无法拆单**：{msg}")
            return False, False, 0.0

        realized_proceeds = 0.0
        sold_this_call = Decimal("0")
        slices_executed_this_run = 0
        nonlocal free_usdc, total_usdc

        while slices_executed_this_run < MAX_SELL_CHUNKS:
            cur_held = live_holdings.get(sym, Decimal("0"))
            to_sell = cur_held if is_full_exit else min(cur_held, max(Decimal("0"), target_sell_qty - sold_this_call))
            to_sell_aligned = align_quantity_to_step(to_sell, step_size)
            if to_sell_aligned <= 0 or to_sell_aligned < min_qty or float(to_sell_aligned * limit_px) < min_notional:
                break

            sqty = to_sell_aligned if float(to_sell_aligned * limit_px) <= min(settings.max_order_usd, max_notional_rule) and to_sell_aligned <= max_qty else min(to_sell_aligned, max_slice_qty)
            if sqty <= 0 or sqty < min_qty or float(sqty * limit_px) < min_notional:
                break

            slice_num = int(parent_rec.get("next_slice") or 0)
            parent_rec["next_slice"] = slice_num + 1
            sub_key = f"{intent_key}:s{slice_num}"
            sqty_str = decimal_to_plain_str(sqty)
            snotional = float(sqty * limit_px)
            slices_executed_this_run += 1

            if not is_live:
                print(
                    f"  [DRY-RUN 拟卖出 #{slice_num}] {sym} LIMIT SELL | 数量={sqty_str} | 限价=${limit_px_str} "
                    f"(Bid=${bid:.2f}, 点差={spread*100:.3f}%) | 预计回款=${snotional:,.2f}"
                )
                append_audit(
                    run_id, mode_tag, "DRY_RUN_ORDER", "SIMULATED", reason,
                    symbol=sym, side="SELL", quantity=sqty_str, limit_price=limit_px_str,
                    notional_usd=f"{snotional:.2f}", spread_pct=f"{spread*100:.3f}%",
                )
                audit_summary_lines.append(
                    f"• 🟡 **[模拟卖] {sym} LIMIT SELL**：数量 `{sqty_str}` 股 @ `${limit_px_str}`"
                    f"（预计 **${snotional:,.2f}**，点差 `{spread*100:.3f}%`）\n  └ {reason}"
                )
                live_holdings[sym] = max(Decimal("0"), live_holdings.get(sym, Decimal("0")) - sqty)
                sold_this_call += sqty
                est_net = snotional * 0.999
                free_usdc += Decimal(str(round(est_net, 4)))
                total_usdc += Decimal(str(round(est_net, 4)))
                realized_proceeds += est_net
            else:
                assert client is not None
                save_state(state)
                res_code, filled_q, avg_px = _execute_live_order_with_persistence(
                    client=client,
                    state=state,
                    plan_id=plan_id,
                    intent_key=sub_key,
                    symbol=sym,
                    side="SELL",
                    limit_px_str=limit_px_str,
                    qty_str=sqty_str,
                    notional=snotional,
                    spread=spread,
                    reason=reason,
                    is_stop_loss=is_stop_loss,
                    signal_date_str=signal_date_str,
                    now_et=now_et,
                    settings=settings,
                    run_id=run_id,
                    mode_tag=mode_tag,
                    audit_summary_lines=audit_summary_lines,
                    allow_tuesday_resume=effective_tuesday_resume,
                    pre_trade_real_shares=cur_held,
                )
                if filled_q > 0:
                    live_holdings[sym] = max(Decimal("0"), live_holdings.get(sym, Decimal("0")) - filled_q)
                    sold_this_call += filled_q
                    prev_cum = Decimal(str(parent_rec.get("cum_filled_qty") or "0"))
                    parent_rec["cum_filled_qty"] = decimal_to_plain_str(prev_cum + filled_q)
                    realized_proceeds += float(filled_q) * avg_px
                    save_state(state)
                if res_code == "UNRESOLVED":
                    return False, True, realized_proceeds
                if res_code != "DONE":
                    parent_rec["status"] = "PARTIAL_DONE"
                    save_state(state)
                    return False, False, realized_proceeds

        # 严格按实际剩余量判断是否真正卖完
        final_held = live_holdings.get(sym, Decimal("0"))
        still_left = final_held if is_full_exit else min(final_held, max(Decimal("0"), target_sell_qty - sold_this_call))
        still_left_aligned = align_quantity_to_step(still_left, step_size)
        has_tradable_remainder = (
            still_left_aligned > 0
            and still_left_aligned >= min_qty
            and float(still_left_aligned * limit_px) >= min_notional
        )

        if has_tradable_remainder:
            msg = f"{sym} 拆单达上限 {MAX_SELL_CHUNKS} 笔，仍有可交易剩余 {still_left_aligned} 股 (约 ${float(still_left_aligned*limit_px):,.2f})，保持 PARTIAL 待续跑！"
            print(f"  {YELLOW}⚠️ {msg}{RESET}")
            audit_summary_lines.append(f"• ⚠️ **[SELL] {sym} 未全清**：{msg}")
            if is_live:
                parent_rec["status"] = "PARTIAL_DONE"
                save_state(state)
            return False, False, realized_proceeds

        if is_live:
            parent_rec["status"] = "DONE"
            save_state(state)
        return True, False, realized_proceeds

    # -------------------------------------------------------------------------
    # 阶段一：清仓卖出（EXIT_STOP_LOSS / EXIT_MA_TREND）
    # -------------------------------------------------------------------------
    all_intents_completed = True
    pre_sell_total_usdc = float(total_usdc)
    cum_realized_sell_usd = 0.0

    exit_intents = [x for x in base_intents if x["side"] == "SELL"]
    if exit_intents:
        print(f"\n{BOLD}【阶段一：执行清仓卖出（共 {len(exit_intents)} 笔）】{RESET}")
        for it in exit_intents:
            ok, halt, proc = _run_sell_task(
                intent_key=it["intent_key"],
                sym=it["symbol"],
                target_sell_qty=Decimal("0"),
                is_full_exit=True,
                is_stop_loss=bool(it.get("is_stop_loss", False)),
                reason=it["reason"],
            )
            cum_realized_sell_usd += proc
            if halt:
                if is_live:
                    state["executed_weeks"][week_key] = {
                        "status": "PARTIAL",
                        "executed_at_et": now_et.strftime("%Y-%m-%d %H:%M:%S"),
                        "plan_id": plan_id,
                        "run_id": run_id,
                    }
                    save_state(state)
                send_webhook(settings.webhook_url, "🛑 美股实盘卖出未决阻断", "\n".join(audit_summary_lines), settings.proxies, template="red")
                return
            if not ok:
                all_intents_completed = False

        _sync_live_account_once()
        if is_live:
            print(f"  🔄 清仓后重同步 CARD: free=${free_usdc:,.2f}, total=${total_usdc:,.2f}")

    # -------------------------------------------------------------------------
    # 阶段二：本月首个评估周五 — 动态超重减仓（REBALANCE_TRIM）
    # -------------------------------------------------------------------------
    sold_cash_floor = pre_sell_total_usdc + cum_realized_sell_usd * 0.998
    live_equity, live_pos_vals, live_px_map = _compute_live_total_equity(sold_proceeds_floor=sold_cash_floor)

    if is_first_friday and live_equity > 0:
        trim_tasks: List[tuple[str, float, float, float]] = []
        for s in desired_active:
            if not is_effective_position(live_holdings.get(s, Decimal("0")), live_px_map.get(s, 0.0)):
                continue
            cur_w = live_pos_vals[s] / live_equity
            tgt_w = target_weights.get(s, 0.0)
            if cur_w - tgt_w > REBALANCE_DRIFT_THRESHOLD:
                trim_tasks.append((s, cur_w, tgt_w, (cur_w - tgt_w) * live_equity))

        if trim_tasks:
            print(f"\n{BOLD}【阶段二：首周五动态减仓（共 {len(trim_tasks)} 笔，实时总权益=${live_equity:,.2f}）】{RESET}")
            for s, cur_w, tgt_w, trim_usd in trim_tasks:
                px = max(live_px_map.get(s, 1.0), 0.01)
                ok, halt, proc = _run_sell_task(
                    intent_key=f"SELL:{s}:REBALANCE_TRIM",
                    sym=s,
                    target_sell_qty=Decimal(str(trim_usd / px)),
                    is_full_exit=False,
                    is_stop_loss=False,
                    reason=f"首周五实时偏离调仓：当前 {cur_w*100:.1f}% > 目标 {tgt_w*100:.1f}%",
                )
                cum_realized_sell_usd += proc
                if halt:
                    if is_live:
                        state["executed_weeks"][week_key] = {
                            "status": "PARTIAL",
                            "executed_at_et": now_et.strftime("%Y-%m-%d %H:%M:%S"),
                            "plan_id": plan_id,
                            "run_id": run_id,
                        }
                        save_state(state)
                    send_webhook(settings.webhook_url, "🛑 美股实盘减仓未决阻断", "\n".join(audit_summary_lines), settings.proxies, template="red")
                    return
                if not ok:
                    all_intents_completed = False

            _sync_live_account_once()
            sold_cash_floor = pre_sell_total_usdc + cum_realized_sell_usd * 0.998
            live_equity, live_pos_vals, live_px_map = _compute_live_total_equity(sold_proceeds_floor=sold_cash_floor)

    # -------------------------------------------------------------------------
    # 阶段三：买入（NEW_ENTRY + 首周五动态加仓 REBALANCE_ADD）
    # -------------------------------------------------------------------------
    buy_tasks: List[dict] = []
    plan_exec = state.setdefault("plan_executions", {}).setdefault(plan_id, {})

    for it in base_intents:
        if it["side"] != "BUY":
            continue
        s = it["symbol"]
        if plan_exec.get(it["intent_key"], {}).get("status") == "DONE":
            print(f"  ⏭️  [幂等跳过] {it['intent_key']} 已完成。")
            continue

        # 买前二次冷静期复核（防止同日对账刚恢复了止损冷静期却继续执行旧 BUY 意图！）
        in_cd_now, cd_left_now = _is_symbol_in_cooldown(state["positions"][s], signal_date, trading_index=None)
        if in_cd_now:
            msg = f"{s} 在对账后处于 10 日止损冷静期内（剩余约 {cd_left_now} 交易日），买前二次拦截拒绝买入！"
            print(f"  {RED}🛑 [冷静期二次拦截] {msg}{RESET}")
            append_audit(run_id, mode_tag, "GUARDRAIL_COOLDOWN_RECHECK", "BLOCKED", msg, symbol=s, side="BUY")
            audit_summary_lines.append(f"• 🛑 **[BUY] {s} 冷静期拦截**：{msg}")
            continue

        tgt_w = float(it.get("target_weight") or target_weights.get(s, 0.0))
        cur_val = live_pos_vals.get(s, 0.0)
        delta_usd = max(0.0, live_equity * tgt_w - cur_val)
        buy_tasks.append(
            {
                "intent_key": it["intent_key"],
                "symbol": s,
                "name": it["name"],
                "action_type": it["action_type"],
                "target_usd": round(delta_usd, 2),
                "reason": it["reason"],
            }
        )

    if is_first_friday and live_equity > 0:
        existing_buy_syms = {b["symbol"] for b in buy_tasks}
        for s in desired_active:
            if s in existing_buy_syms:
                continue
            if not is_effective_position(live_holdings.get(s, Decimal("0")), live_px_map.get(s, 0.0)):
                continue
            cur_w = live_pos_vals[s] / live_equity
            tgt_w = target_weights.get(s, 0.0)
            if tgt_w - cur_w > REBALANCE_DRIFT_THRESHOLD:
                ikey = f"BUY:{s}:REBALANCE_ADD"
                if plan_exec.get(ikey, {}).get("status") == "DONE":
                    continue
                # REBALANCE_ADD 同样强制过买前冷静期二次复核（防止止损微尘涨回 $5 绕过冷静期！）
                in_cd_reb, cd_left_reb = _is_symbol_in_cooldown(state["positions"][s], signal_date, trading_index=None)
                if in_cd_reb:
                    msg = f"{s} 处于 10 日止损冷静期内（剩余约 {cd_left_reb} 交易日），拦截月度加仓 REBALANCE_ADD！"
                    print(f"  {RED}🛑 [冷静期二次拦截] {msg}{RESET}")
                    append_audit(run_id, mode_tag, "GUARDRAIL_COOLDOWN_RECHECK", "BLOCKED", msg, symbol=s, side="BUY")
                    audit_summary_lines.append(f"• 🛑 **[BUY] {s} 冷静期拦截**：{msg}")
                    continue
                buy_tasks.append(
                    {
                        "intent_key": ikey,
                        "symbol": s,
                        "name": names[s],
                        "action_type": "REBALANCE_ADD",
                        "target_usd": round((tgt_w - cur_w) * live_equity, 2),
                        "reason": f"首周五实时偏离调仓：当前 {cur_w*100:.1f}% < 目标 {tgt_w*100:.1f}%",
                    }
                )

    if buy_tasks:
        print(
            f"\n{BOLD}【阶段三：执行买入指令（共 {len(buy_tasks)} 笔，实时总权益=${live_equity:,.2f}，可用 free=${free_usdc:,.2f}）】{RESET}"
        )
        # 累计本计划全部历史重试中已成交的买入总额（使用持久化的 cum_notional_usd，绝不因多次重试覆盖漏算！）
        already_bought_usd = sum(
            float(
                r.get("cum_notional_usd")
                if r.get("cum_notional_usd") is not None
                else (float(Decimal(str(r.get("filled_qty") or "0"))) * float(r.get("avg_filled_price") or 0.0))
            )
            for r in plan_exec.values()
            if isinstance(r, dict) and r.get("side") == "BUY"
        )
        total_desired_buy = sum(float(b["target_usd"]) for b in buy_tasks)

        # 若有非 USDC 白名单资金且 CARD+USDC活期 仍不足覆盖买入，输出明确备钱提示
        if other_whitelist_cash_usd >= Decimal("10") and total_desired_buy > 1e-6:
            max_headroom_chk = max(0.0, settings.max_total_order_usd - already_bought_usd)
            need_chk = min(total_desired_buy, max_headroom_chk) / max(1e-6, (1.0 - BUY_FEE_RESERVE_RATIO))
            if float(free_usdc + earn_usdc) < need_chk - 1.0:
                warn_prep = (
                    f"⚠️ CARD+活期USDC (${float(free_usdc + earn_usdc):,.2f}) 低于买入需求 ${need_chk:,.2f}，"
                    f"另有 ${float(other_whitelist_cash_usd):,.2f} 位于其他白名单稳定币，请确认 binance-us-etf-prepare-cash 定时任务已执行！"
                )
                print(f"  {YELLOW}{warn_prep}{RESET}")
                audit_summary_lines.append(f"• {warn_prep}")

        # 若开启活期自动吃息且资金钱包可用 USDC 不足本次买入，先从 Simple Earn 精确秒级赎回差额到 CARD！
        if settings.auto_earn_idle_usdc and earn_usdc > Decimal("0") and total_desired_buy > 1e-6:
            max_headroom = max(0.0, settings.max_total_order_usd - already_bought_usd)
            target_cash_need = min(total_desired_buy, max_headroom) / max(1e-6, (1.0 - BUY_FEE_RESERVE_RATIO))
            if float(free_usdc) < target_cash_need:
                raw_shortfall = target_cash_need - float(free_usdc) + 1.0  # 多留 $1 防小数舍入差
                shortfall = min(earn_usdc, Decimal(str(round(raw_shortfall, 2))))
                if shortfall >= Decimal("0.01"):
                    if not is_live:
                        print(f"  [DRY-RUN 拟活期赎回] 将从 {earn_product_id} 秒级赎回 ${shortfall:,.2f} USDC -> CARD 资金钱包")
                        audit_summary_lines.append(f"• 💧 **[模拟活期赎回]** 从 `{earn_product_id}` 赎回 `${shortfall:,.2f}` USDC → `CARD`")
                        free_usdc += shortfall
                        total_usdc += shortfall
                        earn_usdc = max(Decimal("0"), earn_usdc - shortfall)
                    else:
                        assert client is not None
                        try:
                            redeem_all_flag = shortfall >= earn_usdc - Decimal("0.05")
                            pre_free = free_usdc
                            client.redeem_simple_earn_usdc(
                                amount_usd=None if redeem_all_flag else shortfall,
                                product_id=earn_product_id,
                                redeem_all=redeem_all_flag,
                            )
                            print(f"  💧 [实盘活期赎回] 已申请从 {earn_product_id} 赎回 ${shortfall:,.2f} USDC -> CARD，等待秒级到账...")
                            # 轮询最多 15 秒等待资金到账主交易钱包 free
                            deadline = time.time() + 15
                            while time.time() < deadline:
                                b_now = _get_trading_usdc(client, settings)
                                free_usdc = b_now["free"]
                                total_usdc = b_now["total"]
                                if free_usdc >= pre_free + shortfall * Decimal("0.98"):
                                    break
                                time.sleep(2.0)
                            ep_now = client.get_simple_earn_usdc_position()
                            earn_usdc = Decimal(str(ep_now.get("total_amount") or "0"))
                            print(f"     -> 活期赎回到账完成 | CARD free=${free_usdc:,.2f} | 活期剩余=${earn_usdc:,.2f}")
                            append_audit(
                                run_id, mode_tag, "EARN_REDEEM", "OK",
                                f"从 {earn_product_id} 赎回 ${shortfall:,.2f} 到 CARD",
                                symbol="USDC", side="REDEEM", notional_usd=f"{shortfall:.2f}",
                            )
                            audit_summary_lines.append(
                                f"• 💧 **[活期赎回成功]** `${shortfall:,.2f}` USDC → `CARD`（当前可用 `${free_usdc:,.2f}`）"
                            )
                        except Exception as exc:
                            msg_r = f"从活期 {earn_product_id} 赎回 ${shortfall:,.2f} 失败（将仅用现有 CARD 余额）: {exc}"
                            print(f"  {RED}⚠️ {msg_r}{RESET}")
                            append_audit(run_id, mode_tag, "EARN_REDEEM_FAIL", "ERROR", msg_r, symbol="USDC", side="REDEEM")
                            audit_summary_lines.append(f"• ⚠️ **[活期赎回异常]** {msg_r}")

        spendable_usd = float(free_usdc) * (1.0 - BUY_FEE_RESERVE_RATIO)
        buy_scale = min(1.0, spendable_usd / total_desired_buy) if total_desired_buy > 1e-6 else 0.0
        actual_planned_buy = total_desired_buy * buy_scale

        if already_bought_usd + actual_planned_buy > settings.max_total_order_usd:
            msg = (
                f"本计划累计买入(${already_bought_usd:,.2f}) + 本次拟买(${actual_planned_buy:,.2f}) "
                f"超过总买入硬熔断上限 ${settings.max_total_order_usd:,.2f}，拒绝执行买入阶段！"
            )
            print(f"  {RED}🛑 [护栏4拦截] {msg}{RESET}")
            append_audit(run_id, mode_tag, "GUARDRAIL_MAX_TOTAL_USD", "BLOCKED", msg, side="BUY")
            audit_summary_lines.append(f"• 🛑 **[护栏4拦截]** {msg}")
            all_intents_completed = False
            buy_tasks = []

        cash_starved = bool(buy_tasks) and (total_desired_buy > 1e-6) and (buy_scale < 0.999)
        if cash_starved:
            msg_scale = f"可用已交割 free(${spendable_usd:,.2f}) 不足拟买总额(${total_desired_buy:,.2f})，按 {buy_scale*100:.1f}% 缩减（本周将保持 PARTIAL）"
            print(f"  {YELLOW}⚠️ [护栏5资金校验] {msg_scale}{RESET}")
            audit_summary_lines.append(f"• ⚠️ **[护栏5提示]** {msg_scale}")
            all_intents_completed = False

        for bt in buy_tasks:
            sym = bt["symbol"]
            ikey = bt["intent_key"]
            raw_target_usd = float(bt["target_usd"])
            rule = rules_map.get(sym)
            if not rule or rule.get("tradability") not in {"BUY_SELL", "BUY"}:
                msg = f"{sym} 当前不可买入 (tradability={(rule or {}).get('tradability')})，跳过"
                print(f"  {RED}🛑 {msg}{RESET}")
                append_audit(run_id, mode_tag, "ORDER_BLOCKED", "BLOCKED", msg, symbol=sym, side="BUY")
                audit_summary_lines.append(f"• 🛑 **[BUY] {sym} 拦截**：{msg}")
                all_intents_completed = False
                continue

            try:
                bid, ask, spread = _fetch_quote(sym)
            except Exception as exc:
                msg = f"{sym} 获取报价失败，暂停买入: {exc}"
                print(f"  {RED}🛑 {msg}{RESET}")
                append_audit(run_id, mode_tag, "QUOTE_FAILED", "BLOCKED", msg, symbol=sym, side="BUY")
                audit_summary_lines.append(f"• 🛑 **[BUY] {sym} 报价异常**：{exc}")
                all_intents_completed = False
                continue

            if spread > EXEC_SPREAD_BLOCK_PCT:
                msg = f"{sym} 买卖点差 {spread*100:.3f}% 超过 {EXEC_SPREAD_BLOCK_PCT*100:.1f}% 熔断线，暂停买入！"
                print(f"  {RED}🛑 [护栏3拦截] {msg}{RESET}")
                append_audit(
                    run_id, mode_tag, "GUARDRAIL_SPREAD", "BLOCKED", msg,
                    symbol=sym, side="BUY", spread_pct=f"{spread*100:.3f}%",
                )
                audit_summary_lines.append(
                    f"• 🛑 **[BUY] {sym} 被护栏3拦截**：Bid=`${bid:.2f}` / Ask=`${ask:.2f}`，"
                    f"点差 **`{spread*100:.3f}%`** > `{EXEC_SPREAD_BLOCK_PCT*100:.1f}%`"
                )
                all_intents_completed = False
                continue

            limit_px_str = format_limit_price(ask * Decimal(str(1.0 + LIMIT_BUY_SLIPPAGE)), "BUY")
            limit_px = Decimal(limit_px_str)
            alloc_usd = raw_target_usd * buy_scale
            max_notional_rule = float(rule.get("maxNotional") or 1e9)
            max_qty_rule = Decimal(str(rule.get("maxQty") or "1000000000"))

            if alloc_usd > min(settings.max_order_usd, max_notional_rule):
                msg = f"{sym} 单笔买入预算 ${alloc_usd:,.2f} 超过硬熔断上限 ${min(settings.max_order_usd, max_notional_rule):,.2f}，拒绝发单！"
                print(f"  {RED}🛑 [护栏4拦截] {msg}{RESET}")
                append_audit(
                    run_id, mode_tag, "GUARDRAIL_MAX_USD", "BLOCKED", msg,
                    symbol=sym, side="BUY", limit_price=limit_px_str, notional_usd=f"{alloc_usd:.2f}",
                )
                audit_summary_lines.append(f"• 🛑 **[护栏4拦截]** {msg}")
                all_intents_completed = False
                continue

            step_size = str(rule.get("stepSize") or "0.0001") if rule.get("fractionable", True) else "1"
            uncapped_qty = align_quantity_to_step(Decimal(str(alloc_usd)) / limit_px, step_size)
            qty_capped = uncapped_qty > max_qty_rule
            qty_aligned = min(max_qty_rule, uncapped_qty)
            notional = float(qty_aligned * limit_px)
            min_notional = max(float(rule.get("minNotional") or 5.0), DUST_POSITION_USD)
            min_qty = Decimal(str(rule.get("minQty") or "0"))

            if qty_aligned <= 0 or qty_aligned < min_qty or notional < min_notional:
                if raw_target_usd >= min_notional and buy_scale < 0.999:
                    all_intents_completed = False
                    msg = f"{sym} 原目标 ${raw_target_usd:,.2f} 因当前可用资金不足缩至 ${notional:.2f} (<${min_notional:.2f})，暂跳过并保持 PARTIAL 待资金到账补买"
                else:
                    msg = f"{sym} 拟买入 {qty_aligned} 股 (约 ${notional:.2f}) 低于平台最小门槛 (${min_notional:.2f})，跳过"
                print(f"  {YELLOW}⚠️ {msg}{RESET}")
                append_audit(run_id, mode_tag, "ORDER_SKIPPED", "SKIPPED", msg, symbol=sym, side="BUY")
                audit_summary_lines.append(f"• ⚠️ **[BUY] {sym} 跳过**：{msg}")
                continue

            if qty_capped:
                all_intents_completed = False
                print(f"  {YELLOW}⚠️ {sym} 拟买 {uncapped_qty} 股超出交易所单笔 maxQty={max_qty_rule}，截断为 {qty_aligned} 股并保持 PARTIAL{RESET}")

            qty_str = decimal_to_plain_str(qty_aligned)
            if not is_live:
                print(
                    f"  [DRY-RUN 拟买入] {sym} LIMIT BUY  | 数量={qty_str} | 限价=${limit_px_str} "
                    f"(Ask=${ask:.2f}, 点差={spread*100:.3f}%) | 预计金额=${notional:,.2f}"
                )
                append_audit(
                    run_id, mode_tag, "DRY_RUN_ORDER", "SIMULATED", bt["reason"],
                    symbol=sym, side="BUY", quantity=qty_str, limit_price=limit_px_str,
                    notional_usd=f"{notional:.2f}", spread_pct=f"{spread*100:.3f}%",
                )
                audit_summary_lines.append(
                    f"• 🟢 **[模拟买] {sym} LIMIT BUY**：数量 `{qty_str}` 股 @ `${limit_px_str}`"
                    f"（预计 **${notional:,.2f}**，点差 `{spread*100:.3f}%`）\n  └ {bt['reason']}"
                )
                free_usdc = max(Decimal("0"), free_usdc - Decimal(str(round(notional * 1.001, 4))))
            else:
                assert client is not None
                res_code, filled_q, _ = _execute_live_order_with_persistence(
                    client=client,
                    state=state,
                    plan_id=plan_id,
                    intent_key=ikey,
                    symbol=sym,
                    side="BUY",
                    limit_px_str=limit_px_str,
                    qty_str=qty_str,
                    notional=notional,
                    spread=spread,
                    reason=bt["reason"],
                    is_stop_loss=False,
                    signal_date_str=signal_date_str,
                    now_et=now_et,
                    settings=settings,
                    run_id=run_id,
                    mode_tag=mode_tag,
                    audit_summary_lines=audit_summary_lines,
                    allow_tuesday_resume=effective_tuesday_resume,
                    was_cash_starved=cash_starved,
                    was_qty_capped=qty_capped,
                    pre_trade_real_shares=live_holdings.get(sym, Decimal("0")),
                )
                if filled_q > 0:
                    live_holdings[sym] = live_holdings.get(sym, Decimal("0")) + filled_q
                if res_code == "UNRESOLVED":
                    all_intents_completed = False
                    break
                if res_code != "DONE":
                    all_intents_completed = False

    # -------------------------------------------------------------------------
    # 阶段四（尾声）：将闲置 CARD USDC 自动存入币安活期理财 USDC001 吃息（非致命，绝不影响股票状态）
    # -------------------------------------------------------------------------
    if settings.auto_earn_idle_usdc:
        if is_live and client is not None:
            try:
                b_end = _get_trading_usdc(client, settings)
                free_usdc = b_end["free"]
            except Exception:
                pass
        idle_to_park = free_usdc - Decimal(str(settings.earn_keep_cash_buffer_usd))
        if idle_to_park >= Decimal(str(settings.earn_min_subscribe_usd)):
            park_q = idle_to_park.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
            if not is_live:
                print(f"\n  [DRY-RUN 拟活期存入] 交易结束后将闲置 ${park_q:,.2f} USDC 从 CARD 存入活期 {earn_product_id} 吃息")
                audit_summary_lines.append(f"• 💰 **[模拟活期存入]** 闲置 `${park_q:,.2f}` USDC → `{earn_product_id}`")
            elif client is not None:
                try:
                    prod = client.get_simple_earn_usdc_product()
                    if prod.get("can_purchase") and not prod.get("is_sold_out") and park_q >= prod["min_purchase"]:
                        client.subscribe_simple_earn_usdc(park_q, product_id=prod["product_id"])
                        apr_pct = float(prod.get("total_top_apr", 0.0)) * 100.0
                        print(f"\n  💰 [实盘活期存入] 已将闲置 ${park_q:,.2f} USDC 存入 {prod['product_id']}（前5000U综合年化约 {apr_pct:.2f}%）")
                        append_audit(
                            run_id, mode_tag, "EARN_SUBSCRIBE", "OK",
                            f"存入 {prod['product_id']} 年化约 {apr_pct:.2f}%",
                            symbol="USDC", side="SUBSCRIBE", notional_usd=f"{park_q:.2f}",
                        )
                        audit_summary_lines.append(
                            f"• 💰 **[活期自动存入]** `${park_q:,.2f}` USDC → `{prod['product_id']}`（综合年化约 **{apr_pct:.2f}%**）"
                        )
                    else:
                        print(f"\n  ⚠️ 活期产品 {prod.get('product_id')} 当前不可申购/已售罄，闲置资金暂留 CARD。")
                except Exception as exc:
                    msg_s = f"闲置 ${park_q:,.2f} 存入活期失败（不影响已完成的股票交易，资金安全留在 CARD）: {exc}"
                    print(f"\n  {YELLOW}⚠️ {msg_s}{RESET}")
                    append_audit(run_id, mode_tag, "EARN_SUBSCRIBE_FAIL", "WARN", msg_s, symbol="USDC", side="SUBSCRIBE")
                    audit_summary_lines.append(f"• ⚠️ **[活期存入跳过]** {msg_s}")

    if is_live:
        state["executed_weeks"][week_key] = {
            "status": "COMPLETED" if all_intents_completed else "PARTIAL",
            "executed_at_et": now_et.strftime("%Y-%m-%d %H:%M:%S"),
            "plan_id": plan_id,
            "run_id": run_id,
        }
        save_state(state)

    pushed = send_webhook(
        settings.webhook_url,
        title=f"{'🚀 美股ETF v2.3 实盘执行报告' if is_live else '🛡️ 美股ETF v2.3 模拟演练报告'} ({week_key})",
        body="\n".join(audit_summary_lines),
        proxies=settings.proxies,
    )
    print(f"\n  📝 审计日志已追加 -> {AUDIT_LOG_FILE}")
    if settings.webhook_url:
        print(f"  📢 Webhook 推送 -> {'✅ 成功' if pushed else '⚠️ 失败'}")
    print("=" * 98)


def run_earn_sweep_mode(settings: RuntimeSettings, is_live: bool, run_id: str) -> None:
    """独立快捷命令：手动/随时将资金钱包(CARD)里的闲置 USDC 存入币安活期 USDC001 吃息（默认 --dry-run）。"""
    mode_tag = "earn-sweep:LIVE" if is_live else "earn-sweep:DRY_RUN"
    print("=" * 98)
    print(f"{BOLD}{CYAN}💰 Binance Simple Earn — 闲置 USDC 一键存活期 ({mode_tag}){RESET}")
    print("=" * 98)
    if not settings.has_credentials:
        raise RuntimeError("缺少有效的 BINANCE_API_KEY / BINANCE_API_SECRET")
    client = BinanceStocksClient(settings)
    bal = _get_trading_usdc(client, settings)
    prod = client.get_simple_earn_usdc_product()
    pos = client.get_simple_earn_usdc_position()
    free_usdc = bal["free"]
    idle = free_usdc - Decimal(str(settings.earn_keep_cash_buffer_usd))
    park_q = idle.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    apr_pct = float(prod.get("total_top_apr", 0.0)) * 100.0

    print(f"  {settings.wallet_type} 可用 USDC: ${free_usdc:,.2f} | 当前活期持仓: ${pos['total_amount']:,.2f}")
    print(f"  目标产品: {prod['product_id']} | 基础年化 {prod['base_apr']*100:.2f}% + 阶梯加息 {prod['tier_apr']*100:.2f}% = {apr_pct:.2f}%")

    if park_q < Decimal(str(settings.earn_min_subscribe_usd)):
        print(f"  {YELLOW}⚠️ 可存金额 ${park_q:,.2f} 低于最小阈值 ${settings.earn_min_subscribe_usd:.2f}，跳过。{RESET}")
        return
    if not is_live:
        print(f"  {GREEN}[DRY-RUN] 拟将 ${park_q:,.2f} USDC 从 CARD 存入活期 {prod['product_id']}（确认请加 --live）{RESET}")
        return
    if not prod.get("can_purchase") or prod.get("is_sold_out"):
        print(f"  {RED}❌ 活期产品当前不可申购或已售罄。{RESET}")
        return

    resp = client.subscribe_simple_earn_usdc(park_q, product_id=prod["product_id"])
    print(f"  {GREEN}✅ 已成功存入 ${park_q:,.2f} USDC 到活期 {prod['product_id']}！回执: {resp}{RESET}")
    append_audit(run_id, mode_tag, "EARN_SUBSCRIBE", "OK", f"手动存活期 {prod['product_id']}", symbol="USDC", side="SUBSCRIBE", notional_usd=f"{park_q:.2f}")
    send_webhook(
        settings.webhook_url,
        title="💰 闲置 USDC 已存入活期理财",
        body=f"已将 `${park_q:,.2f}` USDC 从资金钱包存入 `{prod['product_id']}`\n实时综合年化（前5000U）：**{apr_pct:.2f}%**",
        proxies=settings.proxies,
        template="green",
    )


# =============================================================================
# 六、命令行入口（配置加载纳入异常保护 + 进程互斥锁 + 默认强锁 --dry-run）
# =============================================================================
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
            send_webhook(settings.webhook_url, "🛑 美股ETF脚本安全告警", str(exc), settings.proxies, template="red")
        sys.exit(1)
    except Exception as exc:
        print(f"\n{RED}❌ 运行异常: {exc}{RESET}")
        append_audit(run_id, args.mode, "UNHANDLED_ERROR", "ERROR", str(exc))
        if settings is not None:
            send_webhook(settings.webhook_url, "🛑 美股ETF脚本异常告警", str(exc), settings.proxies, template="red")
        sys.exit(1)


if __name__ == "__main__":
    main()
