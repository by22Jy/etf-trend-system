"""
Binance Simple Earn 多稳定币动态阶梯活期优化器（earn_optimizer.py，v2.0 安全加固版）

独立解耦模块（与 live_bot.py 共享同一账户排他锁 .live_bot.lock，杜绝资金竞态）：
1. 精确连续阶梯数学：自动补齐基础利率空档（如 0-500 基础 + 500-2000 加息），分配遵守前缀顺序、
   赎回按尾部边际年化从低到高抽离、跨币利差按阶梯边界分段核算；
2. 执行级双向脱锚保护：每一跳现货下单前实时重算锚定汇率并把限价本身钳制在脱锚边界内；
   已脱锚现有持仓锁死不割肉并强制发送红卡告警；
3. 资金闭环与故障自愈：
   - 下单前持久化现货 CID 到 earn_state.json，超时自动查单对账；
   - 赎回/申购后轮询真实余额到账（不再依赖固定 3.2s 盲等），每笔搬运前刷新实时余额；
   - prepare-cash 校验 pending_plan.json 有效性/新鲜度/已执行进度并覆盖首周五动态加仓，
     先自愈消耗 SPOT 滞留资金，大额赎回前先按单笔上限拆片，末尾核验 CARD 真实可用余额！
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import fcntl
import hashlib
import json
import math
import os
import re
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple
from zoneinfo import ZoneInfo

import pandas as pd
from tabulate import tabulate

LIVE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = LIVE_DIR.parent
sys.path.insert(0, str(LIVE_DIR))
sys.path.insert(0, str(PROJECT_ROOT))

from binance_client import (  # noqa: E402
    BinanceAPIError,
    BinanceStocksClient,
    align_quantity_to_step,
    decimal_to_plain_str,
)
from notifier import send_webhook  # noqa: E402
from settings import (  # noqa: E402
    EARN_AUDIT_LOG_FILE,
    LOCK_FILE,
    LOGS_DIR,
    PENDING_PLAN_FILE,
    REBALANCE_DRIFT_THRESHOLD,
    RuntimeSettings,
    STATE_FILE,
    US_LIVE_POOL,
    load_runtime_settings,
)

ET_TZ = ZoneInfo("America/New_York")
LOCAL_TZ = ZoneInfo("Asia/Shanghai")
EARN_STATE_FILE: Path = LIVE_DIR / "earn_state.json"

RED = "\033[1;31m"
YELLOW = "\033[1;33m"
GREEN = "\033[1;32m"
CYAN = "\033[1;36m"
BOLD = "\033[1m"
RESET = "\033[0m"

STABLE_SWAP_ROUTES: Dict[Tuple[str, str], List[Tuple[str, str]]] = {
    ("USDC", "USDT"): [("USDCUSDT", "SELL")],
    ("USDT", "USDC"): [("USDCUSDT", "BUY")],
    ("USDC", "U"): [("UUSDC", "BUY")],
    ("U", "USDC"): [("UUSDC", "SELL")],
    ("USDC", "USD1"): [("USD1USDC", "BUY")],
    ("USD1", "USDC"): [("USD1USDC", "SELL")],
    ("USDC", "RLUSD"): [("USDCUSDT", "SELL"), ("RLUSDUSDT", "BUY")],
    ("RLUSD", "USDC"): [("RLUSDUSDT", "SELL"), ("USDCUSDT", "BUY")],
    ("USDT", "U"): [("UUSDT", "BUY")],
    ("U", "USDT"): [("UUSDT", "SELL")],
    ("USDT", "USD1"): [("USD1USDT", "BUY")],
    ("USD1", "USDT"): [("USD1USDT", "SELL")],
    ("USDT", "RLUSD"): [("RLUSDUSDT", "BUY")],
    ("RLUSD", "USDT"): [("RLUSDUSDT", "SELL")],
}

PEG_REF_PAIRS: Dict[str, List[Tuple[str, str]]] = {
    "USDT": [("USDCUSDT", "INV")],
    "U": [("UUSDC", "DIRECT")],
    "USD1": [("USD1USDC", "DIRECT")],
    "RLUSD": [("RLUSDUSDT", "DIRECT"), ("USDCUSDT", "INV")],
}

SIMPLE_EARN_PACE_SEC: float = 3.2  # 限频间隔（到账确认另用余额轮询！）

EARN_AUDIT_HEADERS = [
    "time_bj",
    "time_et",
    "run_id",
    "mode",
    "action",
    "from_asset",
    "to_asset",
    "amount_usd",
    "rate",
    "status",
    "detail",
]


@dataclass(frozen=True)
class TierSegment:
    """连续不重叠的阶梯区间 [lo, hi)，保证从 0 起连续覆盖到 +inf。"""
    asset: str
    product_id: str
    lo: float
    hi: float
    effective_apr: float

    @property
    def capacity(self) -> float:
        return self.hi - self.lo if not math.isinf(self.hi) else float("inf")


@dataclass(frozen=True)
class RebalanceMove:
    from_asset: str
    to_asset: str
    amount_usd: float
    from_apr: float
    to_apr: float
    reason: str


# =============================================================================
# 一、共享账户互斥锁、状态持久化与审计日志
# =============================================================================
@contextlib.contextmanager
def acquire_account_lock(lock_path: Optional[Path] = None) -> Iterator[None]:
    """与 live_bot.py 共用同一 .live_bot.lock 账户锁，彻底杜绝 ETF 执行与活期搬运并发抢资金！"""
    target = lock_path or LOCK_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(target), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(f"账户互斥锁 {target.name} 正被 live_bot 或另一进程占用，已安全中止！") from exc
        os.ftruncate(fd, 0)
        os.write(fd, f"pid={os.getpid()} proc=earn_optimizer time={datetime.now(LOCAL_TZ).isoformat()}\n".encode("utf-8"))
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _save_earn_state(st_obj: dict, path: Optional[Path] = None) -> None:
    target = path or EARN_STATE_FILE
    st_obj["updated_at"] = datetime.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S")
    tmp = target.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st_obj, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, target)


def _load_earn_state(path: Optional[Path] = None) -> dict:
    target = path or EARN_STATE_FILE
    if not target.exists():
        return {"pending_spot_orders": {}}
    with open(target, "r", encoding="utf-8") as f:
        d = json.load(f)
    d.setdefault("pending_spot_orders", {})
    return d


def append_earn_audit(
    run_id: str,
    mode: str,
    action: str,
    status: str,
    detail: str,
    from_asset: str = "-",
    to_asset: str = "-",
    amount_usd: str = "-",
    rate: str = "-",
) -> None:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    exists = EARN_AUDIT_LOG_FILE.exists()
    row = {
        "time_bj": datetime.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "time_et": datetime.now(ET_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "run_id": run_id,
        "mode": mode,
        "action": action,
        "from_asset": from_asset,
        "to_asset": to_asset,
        "amount_usd": amount_usd,
        "rate": rate,
        "status": status,
        "detail": detail,
    }
    with open(EARN_AUDIT_LOG_FILE, "a", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=EARN_AUDIT_HEADERS)
        if not exists:
            writer.writeheader()
        writer.writerow(row)


# =============================================================================
# 二、精确连续分段阶梯算法（尊重前缀约束 + 尾部边际赎回 + 跨阶梯分段抗折腾）
# =============================================================================
_TIER_RANGE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*-\s*(\d+(?:\.\d+)?)\s*[A-Za-z0-9]*\s*$")


def parse_product_segments(product: Dict[str, Any]) -> List[TierSegment]:
    """
    将币安 Simple Earn 产品解析为从 0 到 +inf 的**连续、有序分段**。
    自动补齐空档（如仅配置 500-2000 加息时，0-500 明确补为基础利率，绝不让前 500 提前享受第二档！）。
    """
    asset = str(product["asset"]).upper()
    pid = str(product.get("product_id") or f"{asset}001")
    base_apr = float(product.get("base_apr") or 0.0)
    raw_tiers = product.get("tiers") or {}

    parsed: List[Tuple[float, float, float]] = []
    for k, v in raw_tiers.items():
        m = _TIER_RANGE_RE.match(str(k))
        if not m:
            continue
        lo, hi, bonus = float(m.group(1)), float(m.group(2)), float(v)
        if hi > lo and bonus > 0:
            parsed.append((lo, hi, bonus))
    parsed.sort(key=lambda x: x[0])

    segments: List[TierSegment] = []
    cursor = 0.0
    for lo, hi, bonus in parsed:
        eff_lo = max(cursor, lo)
        if eff_lo > cursor + 1e-6:
            segments.append(TierSegment(asset, pid, cursor, eff_lo, base_apr))
        if hi > eff_lo + 1e-6:
            segments.append(TierSegment(asset, pid, eff_lo, hi, base_apr + bonus))
            cursor = hi

    segments.append(TierSegment(asset, pid, cursor, float("inf"), base_apr))
    return segments


def marginal_add_segment(product: Optional[Dict[str, Any]], current_usd: float) -> Tuple[float, float]:
    """返回某币种在 current_usd 上继续存入时的 (下一段可用容量, 边际年化)。"""
    if not product:
        return float("inf"), 0.0
    for seg in parse_product_segments(product):
        if current_usd < seg.hi - 1e-6:
            cap = float("inf") if math.isinf(seg.hi) else (seg.hi - current_usd)
            return cap, seg.effective_apr
    return float("inf"), float(product.get("base_apr") or 0.0)


def marginal_withdraw_segment(product: Optional[Dict[str, Any]], current_usd: float) -> Tuple[float, float]:
    """返回某币种在 current_usd 上从尾部取出时的 (当前尾部段可取容量, 尾部边际年化)。"""
    if current_usd <= 1e-6:
        return 0.0, 0.0
    if not product:
        return current_usd, 0.0
    for seg in reversed(parse_product_segments(product)):
        if current_usd > seg.lo + 1e-6:
            return current_usd - seg.lo, seg.effective_apr
    return current_usd, float(product.get("base_apr") or 0.0)


def compute_optimal_earn_allocation(
    allocatable_usd: float,
    whitelist: Tuple[str, ...],
    products: Dict[str, Dict[str, Any]],
    pegs_to_usdc: Dict[str, Optional[float]],
    settings: RuntimeSettings,
    existing_locked_usd: Optional[Dict[str, float]] = None,
    total_portfolio_idle_for_cap: Optional[float] = None,
) -> Dict[str, float]:
    """
    严格遵守前缀阶梯顺序的动态贪心分配：
    - 每一步只考察各合格币种在当前水位上的**下一个真实可达阶梯段**（绝不允许跳过 0-500 提前吃 500-2000！）；
    - 同年化（误差 < 0.05%）优先 USDC；
    - 严格遵守单币上限 cap 与锁定脱锚持仓。
    """
    alloc: Dict[str, float] = {a: 0.0 for a in whitelist}
    locked = existing_locked_usd or {}
    used_locked = 0.0
    for a in whitelist:
        lk = max(0.0, float(locked.get(a, 0.0)))
        alloc[a] = lk
        used_locked += lk

    cap_base = total_portfolio_idle_for_cap if total_portfolio_idle_for_cap is not None else allocatable_usd
    remaining = max(0.0, allocatable_usd - used_locked)
    if remaining <= 1e-6:
        return {a: round(v, 2) for a, v in alloc.items()}

    eligible: List[str] = []
    for a in whitelist:
        prod = products.get(a)
        if not prod or (not prod.get("can_purchase")) or prod.get("is_sold_out"):
            continue
        if a != "USDC":
            peg = pegs_to_usdc.get(a)
            if peg is None or abs(peg - 1.0) > settings.earn_max_buy_depeg_pct:
                continue
        eligible.append(a)

    # 逐步灌入当前最高边际年化的真实可达前缀段
    guard_iters = 0
    while remaining > 1e-6 and guard_iters < 500:
        guard_iters += 1
        candidates: List[Tuple[float, int, str, float]] = []
        for a in eligible:
            cap_usd = cap_base * settings.get_earn_cap(a)
            headroom = cap_usd - alloc[a]
            if headroom <= 1e-6:
                continue
            seg_cap, seg_apr = marginal_add_segment(products.get(a), alloc[a])
            take = min(remaining, headroom, seg_cap)
            if take > 1e-6:
                # 排序键：年化高优先，同年化优先 USDC
                candidates.append((-round(seg_apr, 4), 0 if a == "USDC" else 1, a, take))
        if not candidates:
            break
        candidates.sort()
        _, _, best_asset, take = candidates[0]
        alloc[best_asset] += take
        remaining -= take

    if remaining > 1e-6 and "USDC" in alloc:
        alloc["USDC"] += remaining

    return {a: round(v, 2) for a, v in alloc.items()}


def plan_rebalance_moves(
    current_total_by_asset: Dict[str, float],
    target_alloc: Dict[str, float],
    products: Dict[str, Dict[str, Any]],
    pegs_to_usdc: Dict[str, Optional[float]],
    settings: RuntimeSettings,
) -> Tuple[List[RebalanceMove], List[str]]:
    """
    跨阶梯边界分段核算的抗折腾搬运规划：
    - 每次推进到来源币/目标币的下一个阶梯边界，实时重算尾部抽出年化与前沿存入年化；
    - 只有当每一段真实边际利差都 >= earn_min_apr_advantage (+1.5%) 时才纳入搬运；
    - 汇总同一对 (from -> to) 达标的连续搬运金额，满足 >= earn_min_move_usd ($100) 后按单笔上限拆片。
    """
    warnings: List[str] = []
    sim_cur = {a: float(current_total_by_asset.get(a, 0.0)) for a in target_alloc}
    sell_blocked: set[str] = set()
    buy_blocked: set[str] = set()

    for a, tgt in target_alloc.items():
        if a == "USDC":
            continue
        peg = pegs_to_usdc.get(a)
        cur = sim_cur[a]
        if cur > 1.0 and (peg is None or abs(peg - 1.0) > settings.earn_max_sell_depeg_pct):
            sell_blocked.add(a)
            warnings.append(
                f"🛑 [{a} 卖侧脱锚保护] {a} (持有 ${cur:,.2f}) 当前对 USDC 汇率 {peg} 偏离超 ±{settings.earn_max_sell_depeg_pct*100:.2f}%，已锁定不割肉！"
            )
        if tgt > cur + 1.0 and (peg is None or abs(peg - 1.0) > settings.earn_max_buy_depeg_pct):
            buy_blocked.add(a)
            warnings.append(
                f"⚠️ [{a} 买侧脱锚保护] {a} 当前对 USDC 汇率 {peg} 偏离超 ±{settings.earn_max_buy_depeg_pct*100:.2f}%，拒绝换入！"
            )

    # 分段撮合 (from_asset, to_asset) -> [total_amt, weighted_from_apr_sum, weighted_to_apr_sum]
    pair_acc: Dict[Tuple[str, str], List[float]] = {}

    for _ in range(500):
        surpluses = [
            (a, sim_cur[a] - target_alloc[a])
            for a in target_alloc
            if (sim_cur[a] - target_alloc[a]) > 1.0 and a not in sell_blocked
        ]
        deficits = [
            (a, target_alloc[a] - sim_cur[a])
            for a in target_alloc
            if (target_alloc[a] - sim_cur[a]) > 1.0 and a not in buy_blocked
        ]
        if not surpluses or not deficits:
            break

        # 挑选当前尾部抽出年化最低的盈余币 与 前沿存入年化最高的目标币
        best_src = min(surpluses, key=lambda x: marginal_withdraw_segment(products.get(x[0]), sim_cur[x[0]])[1])
        best_dst = max(deficits, key=lambda x: marginal_add_segment(products.get(x[0]), sim_cur[x[0]])[1])

        f_asset, f_excess = best_src
        t_asset, t_need = best_dst
        f_seg_cap, f_apr = marginal_withdraw_segment(products.get(f_asset), sim_cur[f_asset])
        t_seg_cap, t_apr = marginal_add_segment(products.get(t_asset), sim_cur[t_asset])

        if t_apr - f_apr < settings.earn_min_apr_advantage - 1e-9:
            break  # 最高边际利差都不达标，立即停止（绝不跨越阶梯做低利差搬运！）

        step_amt = min(f_excess, t_need, f_seg_cap, t_seg_cap)
        if step_amt <= 1e-6:
            break

        sim_cur[f_asset] -= step_amt
        sim_cur[t_asset] += step_amt
        acc = pair_acc.setdefault((f_asset, t_asset), [0.0, 0.0, 0.0])
        acc[0] += step_amt
        acc[1] += step_amt * f_apr
        acc[2] += step_amt * t_apr

    moves: List[RebalanceMove] = []
    # 预留 5% 空间（如 $2000 上限按 $1900 拆片），避免健康小幅溢价（如 1.001）导致 SELL 名义金额超上限！
    slice_cap = max(10.0, math.floor(settings.earn_max_single_swap_usd * 0.95))
    for (f_asset, t_asset), (tot_amt, w_f, w_t) in pair_acc.items():
        if tot_amt < settings.earn_min_move_usd:
            continue
        avg_f = w_f / tot_amt
        avg_t = w_t / tot_amt
        rem = tot_amt
        while rem >= settings.earn_min_move_usd or (rem >= 10.0 and len(moves) > 0 and rem < slice_cap):
            chunk = min(rem, slice_cap)
            if chunk < 10.0:
                break
            moves.append(
                RebalanceMove(
                    from_asset=f_asset,
                    to_asset=t_asset,
                    amount_usd=round(chunk, 2),
                    from_apr=avg_f,
                    to_apr=avg_t,
                    reason=f"边际年化提升 +{(avg_t-avg_f)*100:.2f}% ({avg_f*100:.2f}% → {avg_t*100:.2f}%)",
                )
            )
            rem -= chunk
            if rem < settings.earn_min_move_usd:
                break

    return moves, warnings


def plan_cash_drain_order(
    need_usd: float,
    products: Dict[str, Dict[str, Any]],
    held_earn_usd: Dict[str, float],
    pegs_to_usdc: Dict[str, Optional[float]],
    settings: RuntimeSettings,
) -> Tuple[List[Tuple[str, float, float]], List[str]]:
    """
    严格按**尾部真实边际年化从低到高**抽离活期（绝不把高息尾部误当低息前段！）；
    支持穿透阶梯边界上的分厘利息尾巴（如 500.005 穿过 500 档位），绝不卡死整笔可赎回仓位；
    任何脱锚非 USDC 现有持仓立即锁定跳过并产生防割肉告警。
    """
    alerts: List[str] = []
    skipped_depeg: set[str] = set()
    for asset, amt in held_earn_usd.items():
        if asset == "USDC" or amt <= 1.0:
            continue
        peg = pegs_to_usdc.get(asset)
        if peg is None or abs(peg - 1.0) > settings.earn_max_sell_depeg_pct:
            skipped_depeg.add(asset)
            alerts.append(
                f"🛑 [防割肉保护] {asset} (持有 ${amt:,.2f}) 当前对 USDC 汇率 {peg} 偏离超 ±{settings.earn_max_sell_depeg_pct*100:.2f}%，"
                f"已锁定跳过不予割肉赎回，请人工关注！"
            )

    sim_held = {a: float(v) for a, v in held_earn_usd.items() if float(v) > 1e-6 and a not in skipped_depeg}
    agg_drain: Dict[str, Tuple[float, float]] = {}
    rem = float(need_usd)

    for _ in range(500):
        if rem <= 1e-6:
            break
        candidates: List[Tuple[float, int, str, float, float]] = []
        for a, amt in sim_held.items():
            if amt <= 1e-6:
                continue
            seg_cap, tail_apr = marginal_withdraw_segment(products.get(a), amt)
            take = min(rem, amt, seg_cap)
            # 使用与 marginal_withdraw_segment 一致的 1e-6 精度，确保 0.005 利息尾巴被平滑吸收而不锁死下方仓位！
            if take > 1e-6:
                candidates.append((round(tail_apr, 4), 0 if a == "USDC" else 1, a, take, tail_apr))
        if not candidates:
            break
        candidates.sort()
        _, _, best_a, take, tail_apr = candidates[0]
        sim_held[best_a] -= take
        rem -= take
        prev_amt, prev_apr = agg_drain.get(best_a, (0.0, tail_apr))
        agg_drain[best_a] = (prev_amt + take, max(prev_apr, tail_apr))

    plan = [(a, round(v[0], 2), v[1]) for a, v in agg_drain.items() if round(v[0], 2) >= 0.01]
    return plan, alerts


# =============================================================================
# 三、实时锚定校验、到账轮询、现货 CID 持久化换币与零权限桥接
# =============================================================================
def get_swap_route(from_asset: str, to_asset: str) -> List[Tuple[str, str]]:
    a, b = from_asset.upper(), to_asset.upper()
    if a == b:
        return []
    if (a, b) in STABLE_SWAP_ROUTES:
        return STABLE_SWAP_ROUTES[(a, b)]
    if (a, "USDC") in STABLE_SWAP_ROUTES and ("USDC", b) in STABLE_SWAP_ROUTES:
        return STABLE_SWAP_ROUTES[(a, "USDC")] + STABLE_SWAP_ROUTES[("USDC", b)]
    raise ValueError(f"未配置从 {a} 到 {b} 的 0 费率稳定币现货路由")


TERMINAL_SPOT_STATUSES = {"FILLED", "CANCELED", "EXPIRED", "REJECTED", "NOT_FOUND"}


def fetch_all_pegs_to_usdc(
    client: BinanceStocksClient,
    assets: Tuple[str, ...] | List[str],
    pre_fetched_tickers: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Tuple[Dict[str, Optional[float]], Dict[str, Dict[str, Any]]]:
    needed_pairs: set[str] = set()
    for a in assets:
        for sym, _ in PEG_REF_PAIRS.get(a.upper(), []):
            needed_pairs.add(sym)

    tickers: Dict[str, Dict[str, Any]] = dict(pre_fetched_tickers or {})
    for sym in sorted(needed_pairs):
        if sym in tickers:
            continue
        try:
            tickers[sym] = client.get_spot_book_ticker(sym)
        except Exception:
            pass

    pegs: Dict[str, Optional[float]] = {"USDC": 1.0}
    for a in assets:
        au = a.upper()
        if au == "USDC":
            continue
        legs = PEG_REF_PAIRS.get(au)
        if not legs:
            pegs[au] = None
            continue
        val = Decimal("1")
        ok = True
        for sym, mode in legs:
            tk = tickers.get(sym)
            if not tk or tk["mid"] <= 0:
                ok = False
                break
            val = (val * tk["mid"]) if mode == "DIRECT" else (val / tk["mid"])
        pegs[au] = round(float(val), 6) if ok else None

    return pegs, tickers


def _align_price_to_tick(raw_px: Decimal, tick_size: str, side: str) -> str:
    tick_d = Decimal(str(tick_size))
    rounding = ROUND_UP if side.upper() == "BUY" else ROUND_DOWN
    q = (raw_px / tick_d).to_integral_value(rounding=rounding) * tick_d
    return decimal_to_plain_str(q)


def _wait_for_balance(
    fetch_fn: Callable[[], Decimal],
    expected_min: Decimal,
    timeout_sec: float = 15.0,
    poll_interval: float = 2.0,
) -> Decimal:
    """将限频间隔与资金到账确认分离：轮询目标钱包可用余额直至到达 expected_min 或超时。"""
    deadline = time.time() + timeout_sec
    last_val = fetch_fn()
    while last_val < expected_min and time.time() < deadline:
        time.sleep(poll_interval)
        last_val = fetch_fn()
    return last_val


def _assert_live_peg_safe(
    client: BinanceStocksClient,
    from_asset: str,
    to_asset: str,
    settings: RuntimeSettings,
    pre_fetched_tickers: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Optional[float]]:
    """每一跳现货下单前复用同一份执行盘口行情实时重算买卖双向对 USDC 锚定汇率，防止行情突跌绕过脱锚熔断！"""
    check_list = [a for a in {from_asset.upper(), to_asset.upper()} if a != "USDC"]
    pegs, _ = fetch_all_pegs_to_usdc(client, check_list, pre_fetched_tickers=pre_fetched_tickers)
    if from_asset.upper() != "USDC":
        p_from = pegs.get(from_asset.upper())
        if p_from is None or abs(p_from - 1.0) > settings.earn_max_sell_depeg_pct:
            raise RuntimeError(
                f"[执行前脱锚熔断] 卖出币 {from_asset} 最新对 USDC 汇率 {p_from} 偏离超 ±{settings.earn_max_sell_depeg_pct*100:.2f}%，拒绝割肉卖出！"
            )
    if to_asset.upper() != "USDC":
        p_to = pegs.get(to_asset.upper())
        if p_to is None or abs(p_to - 1.0) > settings.earn_max_buy_depeg_pct:
            raise RuntimeError(
                f"[执行前脱锚熔断] 买入币 {to_asset} 最新对 USDC 汇率 {p_to} 偏离超 ±{settings.earn_max_buy_depeg_pct*100:.2f}%，拒绝接刀换入！"
            )
    return pegs


def _validate_and_price_hop(
    client: BinanceStocksClient,
    cur_asset: str,
    next_asset: str,
    sym: str,
    side: str,
    flt: Dict[str, Any],
    settings: RuntimeSettings,
) -> Tuple[Dict[str, Any], Decimal, str]:
    """
    单一执行盘口原子校验 + 双向脱锚边界限价计算：
    1) 只拉取一次 sym 执行盘口 tk，并直接喂给 _assert_live_peg_safe（消除校验盘口与下单盘口二次拉取竞态）；
    2) 严格校核 tk['bid'] 与 tk['ask'] 均落在精确双向锚定区间 [band_lo, band_hi] 内，杜绝 0.94 接刀或 1.06 异常成交；
    3) 将 ±0.05% IOC 激进限价钳制并按 tick_size 对齐至 [band_lo, band_hi] 内后二次复核。
    """
    tk = client.get_spot_book_ticker(sym)
    pegs = _assert_live_peg_safe(client, cur_asset, next_asset, settings, pre_fetched_tickers={sym: tk})

    if tk["spread"] > settings.earn_max_swap_spread_pct:
        raise RuntimeError(
            f"现货 {sym} 买卖点差 {tk['spread']*100:.3f}% 超过上限 {settings.earn_max_swap_spread_pct*100:.2f}%，暂停换币！"
        )

    base_a = str(flt["base_asset"]).upper()
    quote_a = str(flt["quote_asset"]).upper()
    buy_tol = Decimal(str(settings.earn_max_buy_depeg_pct))
    sell_tol = Decimal(str(settings.earn_max_sell_depeg_pct))

    if quote_a == "USDC":
        tol = buy_tol if side == "BUY" else sell_tol
        band_lo = Decimal("1") - tol
        band_hi = Decimal("1") + tol
    elif base_a == "USDC":
        # 交易对价格 = 1 / (quote 对 USDC 汇率)：BUY 表示卖出 quote 买 USDC，SELL 表示卖出 USDC 买 quote
        tol = sell_tol if side == "BUY" else buy_tol
        band_lo = Decimal("1") / (Decimal("1") + tol)
        band_hi = Decimal("1") / (Decimal("1") - tol)
    else:
        p_quote = pegs.get(quote_a)
        if p_quote is None or p_quote <= 0:
            raise RuntimeError(f"[执行盘口脱锚熔断] 无法确认计价币 {quote_a} 对 USDC 汇率，拒绝下单 {sym}")
        p_q = Decimal(str(p_quote))
        tol = buy_tol if side == "BUY" else sell_tol
        band_lo = (Decimal("1") - tol) / p_q
        band_hi = (Decimal("1") + tol) / p_q

    if tk["bid"] < band_lo or tk["bid"] > band_hi or tk["ask"] < band_lo or tk["ask"] > band_hi:
        raise RuntimeError(
            f"[执行盘口脱锚熔断] {sym} {side} 实时盘口 bid={tk['bid']}/ask={tk['ask']} 越出双向保护区间 "
            f"[{band_lo:.6f}, {band_hi:.6f}]，严禁成交！"
        )

    raw_lim = (tk["ask"] * Decimal("1.0005")) if side == "BUY" else (tk["bid"] * Decimal("0.9995"))
    clamped_lim = min(max(raw_lim, band_lo), band_hi)
    lim_px_str = _align_price_to_tick(clamped_lim, flt["tick_size"], side)
    lim_px = Decimal(lim_px_str)
    # 若 tick 向上/向下取整刚好越界，退回区间的向内取整端
    if lim_px > band_hi:
        lim_px_str = _align_price_to_tick(band_hi, flt["tick_size"], "SELL")
        lim_px = Decimal(lim_px_str)
    elif lim_px < band_lo:
        lim_px_str = _align_price_to_tick(band_lo, flt["tick_size"], "BUY")
        lim_px = Decimal(lim_px_str)

    if lim_px < band_lo or lim_px > band_hi:
        raise RuntimeError(
            f"[执行限价越界熔断] {sym} {side} 对齐限价 {lim_px} 超出双向保护区间 [{band_lo:.6f}, {band_hi:.6f}]"
        )
    return tk, lim_px, lim_px_str


def reconcile_pending_spot_orders(
    client: BinanceStocksClient,
    settings: RuntimeSettings,
    run_id: str,
    mode_tag: str,
    is_live: bool,
) -> None:
    """
    启动/下单前强制对账 earn_state.json 中遗留的 SUBMITTING / UNKNOWN / 非终态现货订单：
    - 实盘模式：逐笔调用 get_spot_order(origClientOrderId) 确认最终态；-2013 标记为 NOT_FOUND；
      若仍查单失败或仍处于非终态，fail-closed 抛异常阻断一切后续资金动作，严防超额重复换汇！
    - 模拟模式：仅打印告警，不修改实盘状态。
    """
    earn_state = _load_earn_state()
    pending = earn_state.get("pending_spot_orders") or {}
    unresolved = [
        (cid, rec)
        for cid, rec in pending.items()
        if str((rec or {}).get("status") or "").upper() not in TERMINAL_SPOT_STATUSES
    ]
    if not unresolved:
        # 清理过旧终态记录，只保留最近 50 条
        if len(pending) > 50:
            keys_to_keep = list(pending.keys())[-50:]
            earn_state["pending_spot_orders"] = {k: pending[k] for k in keys_to_keep}
            _save_earn_state(earn_state)
        return

    if not is_live:
        print(f"  {YELLOW}⚠️ [DRY-RUN 提醒] earn_state.json 中存在 {len(unresolved)} 笔历史未决现货订单（实盘运行前将强制查单对账）{RESET}")
        return

    print(f"  🔍 [现货对账] 发现 {len(unresolved)} 笔历史未决现货订单，正在逐笔向币安查单核实...")
    for cid, rec in unresolved:
        sym = str((rec or {}).get("symbol") or "").upper()
        if not sym:
            raise RuntimeError(f"历史未决现货订单缺少 symbol 字段 (cid={cid})，拒绝继续资金操作！")
        try:
            resp = client.get_spot_order(sym, orig_client_order_id=cid)
        except BinanceAPIError as exc:
            if exc.code == -2013:
                rec["status"] = "NOT_FOUND"
                _save_earn_state(earn_state)
                append_earn_audit(run_id, mode_tag, "RECONCILE_SPOT", "NOT_FOUND", f"cid={cid} sym={sym} 交易所无此单(-2013)")
                print(f"    ✅ [现货对账] cid={cid} ({sym}) 确认未落地 (-2013 -> NOT_FOUND)")
                continue
            raise RuntimeError(f"历史未决现货订单对账失败 (cid={cid}, sym={sym})，阻断后续操作: {exc}") from exc
        except Exception as exc:
            raise RuntimeError(f"历史未决现货订单对账异常 (cid={cid}, sym={sym})，阻断后续操作: {exc}") from exc

        st = str(resp.get("status") or "UNKNOWN").upper()
        rec["status"] = st
        rec["executedQty"] = str(resp.get("executedQty") or "0")
        rec["cummulativeQuoteQty"] = str(resp.get("cummulativeQuoteQty") or "0")
        _save_earn_state(earn_state)
        append_earn_audit(
            run_id, mode_tag, "RECONCILE_SPOT", st,
            f"cid={cid} sym={sym} exec={rec['executedQty']} quote={rec['cummulativeQuoteQty']}",
        )
        print(f"    ✅ [现货对账] cid={cid} ({sym}) -> status={st}, exec={rec['executedQty']}")
        if st not in TERMINAL_SPOT_STATUSES:
            raise RuntimeError(f"历史未决现货订单仍处于非终态 status={st} (cid={cid}, sym={sym})，阻断后续资金操作！")


def check_route_tradable(
    client: BinanceStocksClient,
    from_asset: str,
    to_asset: str,
    amount_in: Decimal,
    spot_filters: Dict[str, Dict[str, Any]],
    settings: RuntimeSettings,
) -> Tuple[bool, str]:
    """
    在赎回或换汇前预检整条 1~2 跳路由按 stepSize 取整后的可执行性：
    避免 5 USDT 这类取整后为 4 (< minNotional $5) 的零碎粉尘阻断后续主资金操作，也避免赎回后滞留 SPOT。
    """
    route = get_swap_route(from_asset, to_asset)
    cur_asset = from_asset.upper()
    cur_qty = Decimal(str(amount_in))
    for sym, side in route:
        flt = spot_filters.get(sym)
        if not flt or flt.get("status") != "TRADING":
            return False, f"交易对 {sym} 不可交易"
        next_asset = flt["base_asset"] if side == "BUY" else flt["quote_asset"]
        try:
            _, lim_px, _ = _validate_and_price_hop(client, cur_asset, next_asset, sym, side, flt, settings)
        except Exception as exc:
            return False, str(exc)
        qty_aligned = align_quantity_to_step(cur_qty / lim_px, flt["step_size"]) if side == "BUY" else align_quantity_to_step(cur_qty, flt["step_size"])
        notional = qty_aligned * lim_px
        if qty_aligned < flt["min_qty"] or notional < flt["min_notional"]:
            return False, f"{sym} {side} 取整数量 {qty_aligned} (约 ${notional:.2f}) 低于最小门槛 ${flt['min_notional']}"
        cur_qty = qty_aligned if side == "BUY" else notional
        cur_asset = next_asset
    return True, ""


def compute_safe_slice_cap(
    client: BinanceStocksClient,
    from_asset: str,
    to_asset: str,
    spot_filters: Dict[str, Dict[str, Any]],
    settings: RuntimeSettings,
) -> float:
    """
    结合实时可执行价格与单笔上限计算安全切片上限，确保即便健康小幅溢价（如 1.001~1.003）
    也不会出现赎回后因 notional > earn_max_single_swap_usd 而中止滞留 SPOT。
    """
    base_cap = max(10.0, math.floor(settings.earn_max_single_swap_usd * 0.95))
    try:
        route = get_swap_route(from_asset, to_asset)
        if not route:
            return base_cap
        sym0, side0 = route[0]
        flt0 = spot_filters.get(sym0)
        if flt0:
            tk0 = client.get_spot_book_ticker(sym0)
            est_px = float(tk0["bid"] if side0 == "SELL" else tk0["ask"])
            if est_px > 0:
                px_cap = math.floor(settings.earn_max_single_swap_usd / max(1.0, est_px * 1.005))
                return max(10.0, min(base_cap, float(px_cap)))
    except Exception:
        pass
    return base_cap


def execute_spot_swap_route(
    client: BinanceStocksClient,
    from_asset: str,
    to_asset: str,
    amount_in: Decimal,
    spot_filters: Dict[str, Dict[str, Any]],
    settings: RuntimeSettings,
    run_id: str,
    mode_tag: str,
    is_live: bool,
) -> Tuple[Decimal, bool]:
    """
    在现货账户（SPOT）内执行 1~2 跳稳定币限价 IOC 互换：
    - 实盘下单前先对账所有历史未决 CID，存在未决异常直接 fail-closed 拒绝下新单；
    - 每跳仅拉取一次执行盘口，严格执行双向脱锚边界校验 + 限价钳位；
    - 发单前持久化 CID 至 earn_state.json，若网络超时自动调 get_spot_order 对账；
    - 实盘按“扣除 fills 输出币手续费 + 核对真实 SPOT 余额增量”计算净到手金额，绝不用毛成交额透支下一跳！
    """
    if is_live:
        reconcile_pending_spot_orders(client, settings, run_id, mode_tag, is_live=True)

    route = get_swap_route(from_asset, to_asset)
    cur_asset = from_asset.upper()
    cur_qty = amount_in
    fully_filled_all = True
    earn_state = _load_earn_state()

    for hop_idx, (sym, side) in enumerate(route):
        flt = spot_filters.get(sym)
        if not flt or flt.get("status") != "TRADING":
            raise RuntimeError(f"现货交易对 {sym} 当前不可交易")

        next_asset = flt["base_asset"] if side == "BUY" else flt["quote_asset"]
        # 原子化单盘口校验 + 双向脱锚限价计算（零 TOCTOU 漂移！）
        tk, lim_px, lim_px_str = _validate_and_price_hop(
            client, cur_asset, next_asset, sym, side, flt, settings
        )

        if side == "BUY":
            qty_aligned = align_quantity_to_step(cur_qty / lim_px, flt["step_size"])
        else:
            qty_aligned = align_quantity_to_step(cur_qty, flt["step_size"])

        notional = qty_aligned * lim_px
        if qty_aligned < flt["min_qty"] or notional < flt["min_notional"]:
            raise RuntimeError(
                f"现货 {sym} {side} 换算数量 {qty_aligned} (约 ${notional:.2f}) 低于最小门槛 ${flt['min_notional']}"
            )
        if float(notional) > settings.earn_max_single_swap_usd:
            raise RuntimeError(
                f"现货 {sym} {side} 金额 ${notional:,.2f} 超过单笔换币上限 ${settings.earn_max_single_swap_usd:,.2f}"
            )

        qty_str = decimal_to_plain_str(qty_aligned)
        if not is_live:
            print(f"    [DRY-RUN 现货换币] {sym} LIMIT IOC {side} qty={qty_str} @ {lim_px_str} (点差 {tk['spread']*100:.4f}%)")
            cur_qty = qty_aligned if side == "BUY" else (qty_aligned * lim_px)
            cur_asset = next_asset
            continue

        # 实盘：下单前记录目标币 SPOT 基准余额 + 持久化 CID，超时立刻用 get_spot_order 对账！
        pre_next_bal = client.get_spot_asset_balances([next_asset])[next_asset]["free"]
        cid = f"eo_{hashlib.sha256(f'{run_id}|{sym}|{hop_idx}|{uuid.uuid4().hex}'.encode()).hexdigest()[:28]}"
        earn_state["pending_spot_orders"][cid] = {
            "symbol": sym, "side": side, "qty": qty_str, "price": lim_px_str, "status": "SUBMITTING",
        }
        _save_earn_state(earn_state)

        used_timeout_reconcile = False
        try:
            resp = client.place_spot_limit_ioc(sym, side, qty_str, lim_px_str, client_order_id=cid)
        except Exception as exc:
            # 超时/不确定异常：立刻通过 origClientOrderId 查单对账
            used_timeout_reconcile = True
            try:
                resp = client.get_spot_order(sym, orig_client_order_id=cid)
            except Exception:
                earn_state["pending_spot_orders"][cid]["status"] = "UNKNOWN"
                _save_earn_state(earn_state)
                raise RuntimeError(f"现货 {sym} 下单异常且查单对账失败 (cid={cid}): {exc}") from exc

        exec_base = Decimal(str(resp.get("executedQty") or "0"))
        cum_quote = Decimal(str(resp.get("cummulativeQuoteQty") or "0"))
        st_str = str(resp.get("status") or "UNKNOWN").upper()
        earn_state["pending_spot_orders"][cid]["status"] = st_str
        earn_state["pending_spot_orders"][cid]["executedQty"] = str(exec_base)
        earn_state["pending_spot_orders"][cid]["cummulativeQuoteQty"] = str(cum_quote)
        _save_earn_state(earn_state)

        if st_str not in TERMINAL_SPOT_STATUSES:
            raise RuntimeError(f"现货 {sym} LIMIT IOC {side} 返回非终态 status={st_str} (cid={cid})，阻断后续资金流转！")

        gross_proceeds = exec_base if side == "BUY" else cum_quote
        if exec_base <= 0 or gross_proceeds <= 0:
            append_earn_audit(
                run_id, mode_tag, f"SPOT_{side}", st_str, f"{sym} qty={qty_str}@{lim_px_str} exec=0",
                from_asset=cur_asset, to_asset=next_asset, amount_usd="0.00", rate=lim_px_str,
            )
            raise RuntimeError(f"现货 {sym} LIMIT IOC {side} 零成交 (status={st_str})")

        # 精确计算净到手余额：优先扣除 fills 中输出币手续费，并结合真实 SPOT 余额增量（特别是超时查单无 fills 时！）
        fills = resp.get("fills")
        post_next_bal = client.get_spot_asset_balances([next_asset])[next_asset]["free"]
        bal_delta = max(Decimal("0"), post_next_bal - pre_next_bal)

        if isinstance(fills, list) and len(fills) > 0 and not used_timeout_reconcile:
            comm_in_next = sum(
                (
                    Decimal(str(f.get("commission") or "0"))
                    for f in fills
                    if str(f.get("commissionAsset") or "").upper() == next_asset
                ),
                Decimal("0"),
            )
            net_from_fills = max(Decimal("0"), gross_proceeds - comm_in_next)
            # 实盘 SAPI getUserAsset 存在约 0.5~1.5s 缓存延迟：若初次读取未见新增余额，先轮询等待入账！
            if bal_delta <= Decimal("0") and net_from_fills > Decimal("0"):
                post_next_bal = _wait_for_balance(
                    lambda a=next_asset: client.get_spot_asset_balances([a])[a]["free"],
                    pre_next_bal + net_from_fills * Decimal("0.98"),
                    timeout_sec=8.0,
                    poll_interval=1.0,
                )
                bal_delta = max(Decimal("0"), post_next_bal - pre_next_bal)
            if bal_delta > Decimal("0"):
                net_proceeds = min(net_from_fills, bal_delta, post_next_bal)
            elif post_next_bal >= net_from_fills and net_from_fills > Decimal("0"):
                net_proceeds = net_from_fills
            else:
                raise RuntimeError(
                    f"现货 {sym} {side} 成交回执净额 {net_from_fills} {next_asset}，但 SPOT 实际余额仅 {post_next_bal}，拒绝继续！"
                )
        else:
            # 超时通过 get_spot_order 对账（或无 fills 字段）：必须以真实 SPOT 余额增量确认可用净额，绝不挪用原有余额！
            if bal_delta <= Decimal("0"):
                post_next_bal = _wait_for_balance(
                    lambda a=next_asset: client.get_spot_asset_balances([a])[a]["free"],
                    pre_next_bal + gross_proceeds * Decimal("0.95"),
                    timeout_sec=6.0,
                    poll_interval=1.5,
                )
                bal_delta = max(Decimal("0"), post_next_bal - pre_next_bal)
            if bal_delta <= Decimal("0"):
                raise RuntimeError(
                    f"现货 {sym} {side} 对账后缺少 fills 且 SPOT {next_asset} 未观测到新增到账余额 (pre={pre_next_bal}, post={post_next_bal})，拒绝按毛成交额 {gross_proceeds} 继续！"
                )
            net_proceeds = min(gross_proceeds, bal_delta, post_next_bal)

        if net_proceeds <= Decimal("0"):
            raise RuntimeError(f"现货 {sym} {side} 扣费/余额核验后净到手 {next_asset} 为 0！")

        print(
            f"    ✅ [现货回执] {sym} {side} status={st_str} executedBase={exec_base}/{qty_aligned} "
            f"gross={gross_proceeds} net={net_proceeds} {next_asset}"
        )
        append_earn_audit(
            run_id, mode_tag, f"SPOT_{side}", st_str,
            f"{sym} qty={qty_str}@{lim_px_str} exec={exec_base} net={net_proceeds}",
            from_asset=cur_asset, to_asset=next_asset,
            amount_usd=f"{float(cum_quote if cum_quote > 0 else notional):.2f}", rate=lim_px_str,
        )
        if exec_base < qty_aligned * Decimal("0.98"):
            fully_filled_all = False

        cur_qty = net_proceeds
        cur_asset = next_asset

    return cur_qty, fully_filled_all


def _bridge_usdc_spot_to_fund_via_earn(
    client: BinanceStocksClient,
    amount: Decimal,
    usdc_product_id: str,
    run_id: str,
    mode_tag: str,
    is_live: bool,
) -> Decimal:
    """零万向划转权限桥梁：SPOT USDC -> 存 USDC001 -> 轮询确认后赎回到 FUND(CARD) 并确认到账！"""
    amt_q = amount.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    if amt_q < Decimal("0.01"):
        return Decimal("0")
    if not is_live:
        print(f"    [DRY-RUN 零权限回流] SPOT ${amt_q:,.2f} USDC -> 经 {usdc_product_id} 免费转回 CARD(FUND)")
        return amt_q

    pre_fund = client.get_funding_usdc_balance()["free"]
    pre_earn = client.get_simple_earn_usdc_position()["total_amount"]
    client.subscribe_simple_earn_flexible(amt_q, product_id=usdc_product_id, source_account="SPOT")
    time.sleep(SIMPLE_EARN_PACE_SEC)
    _wait_for_balance(
        lambda: client.get_simple_earn_usdc_position()["total_amount"],
        pre_earn + amt_q * Decimal("0.99"),
        timeout_sec=15.0,
    )
    client.redeem_simple_earn_flexible(amt_q, product_id=usdc_product_id, dest_account="FUND")
    post_fund = _wait_for_balance(
        lambda: client.get_funding_usdc_balance()["free"],
        pre_fund + amt_q * Decimal("0.99"),
        timeout_sec=15.0,
    )
    arrived = max(Decimal("0"), post_fund - pre_fund)
    append_earn_audit(
        run_id, mode_tag, "BRIDGE_SPOT_TO_FUND", "OK" if arrived >= amt_q * Decimal("0.98") else "PARTIAL",
        f"请求 ${amt_q:.2f}, 实际到账 CARD ${arrived:.2f}",
        from_asset="USDC(SPOT)", to_asset="USDC(CARD)", amount_usd=f"{arrived:.2f}",
    )
    return arrived


def _bridge_asset_fund_to_spot_via_earn(
    client: BinanceStocksClient,
    asset: str,
    amount: Decimal,
    product_id: str,
    run_id: str,
    mode_tag: str,
    is_live: bool,
) -> Decimal:
    """通用零万向划转权限桥梁：FUND(CARD) 任意白名单稳定币 -> 存活期 -> 轮询确认后赎回到 SPOT 并确认到账！"""
    asset_up = asset.upper()
    amt_q = amount.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    if amt_q < Decimal("0.01"):
        return Decimal("0")
    if not is_live:
        print(f"    [DRY-RUN 零权限出流] FUND ${amt_q:,.2f} {asset_up} -> 经 {product_id} 免费转至 SPOT")
        return amt_q

    pre_spot = client.get_spot_asset_balances([asset_up])[asset_up]["free"]
    pre_earn = client.get_simple_earn_positions([asset_up])[asset_up]["total_amount"]
    client.subscribe_simple_earn_flexible(amt_q, product_id=product_id, source_account="FUND")
    time.sleep(SIMPLE_EARN_PACE_SEC)
    _wait_for_balance(
        lambda a=asset_up: client.get_simple_earn_positions([a])[a]["total_amount"],
        pre_earn + amt_q * Decimal("0.99"),
        timeout_sec=15.0,
    )
    client.redeem_simple_earn_flexible(amt_q, product_id=product_id, dest_account="SPOT")
    post_spot = _wait_for_balance(
        lambda a=asset_up: client.get_spot_asset_balances([a])[a]["free"],
        pre_spot + amt_q * Decimal("0.99"),
        timeout_sec=15.0,
    )
    arrived = max(Decimal("0"), post_spot - pre_spot)
    append_earn_audit(
        run_id, mode_tag, "BRIDGE_FUND_TO_SPOT", "OK" if arrived >= amt_q * Decimal("0.98") else "PARTIAL",
        f"请求 ${amt_q:.2f} {asset_up}, 实际到账 SPOT ${arrived:.2f}",
        from_asset=f"{asset_up}(FUND)", to_asset=f"{asset_up}(SPOT)", amount_usd=f"{arrived:.2f}",
    )
    return arrived


def _bridge_usdc_fund_to_spot_via_earn(
    client: BinanceStocksClient,
    amount: Decimal,
    usdc_product_id: str,
    run_id: str,
    mode_tag: str,
    is_live: bool,
) -> Decimal:
    return _bridge_asset_fund_to_spot_via_earn(client, "USDC", amount, usdc_product_id, run_id, mode_tag, is_live)


# =============================================================================
# 四、三种运行模式：status / optimize / prepare-cash
# =============================================================================
def _load_live_snapshot(client: BinanceStocksClient, settings: RuntimeSettings) -> dict:
    wl = settings.earn_whitelist
    products: Dict[str, Dict[str, Any]] = {}
    for a in wl:
        p = client.get_simple_earn_product(a)
        if p:
            products[a] = p
    earn_pos = client.get_simple_earn_positions(wl)
    fund_bal = client.get_funding_asset_balances(wl)
    spot_bal = client.get_spot_asset_balances(wl)
    pegs, tickers = fetch_all_pegs_to_usdc(client, wl)

    held_earn = {a: float(earn_pos[a]["total_amount"]) for a in wl}
    held_fund = {a: float(fund_bal[a]["free"]) for a in wl}
    held_spot = {a: float(spot_bal[a]["free"]) for a in wl}
    total_by_asset = {a: held_earn[a] + held_fund[a] + held_spot[a] for a in wl}
    total_idle = sum(total_by_asset.values())

    return {
        "products": products,
        "earn_pos": earn_pos,
        "fund_bal": fund_bal,
        "spot_bal": spot_bal,
        "pegs": pegs,
        "tickers": tickers,
        "held_earn": held_earn,
        "held_fund": held_fund,
        "held_spot": held_spot,
        "total_by_asset": total_by_asset,
        "total_idle": total_idle,
    }


def _print_dashboard(snap: dict, target_alloc: Dict[str, float], settings: RuntimeSettings) -> None:
    rows = []
    for a in settings.earn_whitelist:
        p = snap["products"].get(a)
        peg = snap["pegs"].get(a)
        peg_str = f"{peg:.4f} ({(peg-1)*100:+.2f}%)" if peg is not None else "N/A"
        tier_desc = ", ".join(f"{k}:+{float(v)*100:.1f}%" for k, v in (p.get("tiers") or {}).items()) if p else "-"
        rows.append(
            {
                "稳定币": a,
                "对USDC汇率": peg_str,
                "基础年化": f"{p['base_apr']*100:.2f}%" if p else "-",
                "阶梯加息": tier_desc or "无",
                "最高年化": f"{p['total_top_apr']*100:.2f}%" if p else "-",
                "上限": f"{settings.get_earn_cap(a)*100:.0f}%",
                "当前(活期/资金/现货)": f"${snap['held_earn'][a]:,.1f} / ${snap['held_fund'][a]:,.1f} / ${snap['held_spot'][a]:,.1f}",
                "最优目标": f"${target_alloc.get(a, 0.0):,.2f}",
            }
        )
    print(tabulate(pd.DataFrame(rows), headers="keys", tablefmt="github", showindex=False))


def run_optimize_mode(settings: RuntimeSettings, is_live: bool, status_only: bool, run_id: str) -> None:
    mode_tag = "status" if status_only else ("optimize:LIVE" if is_live else "optimize:DRY_RUN")
    print("=" * 106)
    print(f"{BOLD}{CYAN}💰 Binance 多稳定币动态阶梯活期优化器 v2.0 ({mode_tag}){RESET}")
    print("=" * 106)
    if not settings.has_credentials:
        raise RuntimeError("缺少有效的 BINANCE_API_KEY / BINANCE_API_SECRET")

    client = BinanceStocksClient(settings)
    if not status_only:
        reconcile_pending_spot_orders(client, settings, run_id, mode_tag, is_live=is_live)
    snap = _load_live_snapshot(client, settings)
    wl = settings.earn_whitelist

    is_spot_unified = (settings.wallet_type == "MAIN")
    # 扣除保留在主交易钱包里的现金缓冲，不让跨币搬运把 buffer 也转走！
    if is_spot_unified:
        # 实测币安 Simple Earn API 仅接受 sourceAccount=SPOT：统一现货模式仅优化 SPOT + Earn（若 FUND 有残留则提示手动转入 SPOT）
        reserved_buf = min(snap["held_spot"].get("USDC", 0.0), settings.earn_keep_cash_buffer_usd)
        allocatable_by_asset = {a: snap["held_earn"][a] + snap["held_spot"][a] for a in wl}
        fund_leftover = sum(snap["held_fund"].values())
        if fund_leftover > 1.0:
            print(f"  {YELLOW}ℹ️  资金钱包(FUND)另有 ${fund_leftover:,.2f} 闲置稳定币；因币安活期 API 仅支持 SPOT，建议在 App 手动转入现货账户参与自动吃息。{RESET}")
    else:
        reserved_buf = min(snap["held_fund"].get("USDC", 0.0), settings.earn_keep_cash_buffer_usd)
        allocatable_by_asset = dict(snap["total_by_asset"])
    allocatable_by_asset["USDC"] = max(0.0, allocatable_by_asset.get("USDC", 0.0) - reserved_buf)
    allocatable_total = sum(allocatable_by_asset.values())

    # 锁定已脱锚非 USDC 持仓并强制生成红卡告警（绝不静默丢告警！）
    locked_depeg: Dict[str, float] = {}
    depeg_alerts: List[str] = []
    for a in wl:
        if a == "USDC":
            continue
        peg = snap["pegs"].get(a)
        cur = allocatable_by_asset[a]
        if cur > 1.0 and (peg is None or abs(peg - 1.0) > settings.earn_max_sell_depeg_pct):
            locked_depeg[a] = cur
            depeg_alerts.append(
                f"🛑 [{a} 脱锚锁定告警] 持有 ${cur:,.2f} {a}，当前对 USDC 汇率 {peg} 偏离超 ±{settings.earn_max_sell_depeg_pct*100:.2f}%，已锁定绝不割肉！"
            )

    target_alloc = compute_optimal_earn_allocation(
        allocatable_usd=allocatable_total,
        whitelist=wl,
        products=snap["products"],
        pegs_to_usdc=snap["pegs"],
        settings=settings,
        existing_locked_usd=locked_depeg,
        total_portfolio_idle_for_cap=allocatable_total,
    )
    moves, plan_warnings = plan_rebalance_moves(
        current_total_by_asset=allocatable_by_asset,
        target_alloc=target_alloc,
        products=snap["products"],
        pegs_to_usdc=snap["pegs"],
        settings=settings,
    )
    all_warnings = list(dict.fromkeys(depeg_alerts + plan_warnings))

    print(
        f"总闲置: ${snap['total_idle']:,.2f} (保留{settings.wallet_type}缓冲 ${reserved_buf:,.2f}, 可分配 ${allocatable_total:,.2f}) | "
        f"白名单: {', '.join(wl)}"
    )
    _print_dashboard(snap, target_alloc, settings)
    for w in all_warnings:
        print(f"  {RED}{w}{RESET}")

    if status_only:
        print("=" * 106)
        return

    summary_lines = [
        f"**模式**：`{mode_tag}` ｜ **总闲置**：`${snap['total_idle']:,.2f}`（可分配 `${allocatable_total:,.2f}`）",
        f"**白名单**：`{', '.join(wl)}`",
    ] + [f"• {w}" for w in all_warnings]

    if moves:
        print(f"\n{BOLD}【步骤 1：跨稳定币高息搬运（共 {len(moves)} 笔，每笔前实时刷新余额）】{RESET}")
        all_route_syms = {sym for mv in moves for sym, _ in get_swap_route(mv.from_asset, mv.to_asset)}
        spot_filters = client.get_spot_exchange_filters(all_route_syms)

        for mv in moves:
            safe_cap = compute_safe_slice_cap(client, mv.from_asset, mv.to_asset, spot_filters, settings)
            planned_amt = round(min(mv.amount_usd, safe_cap), 2)
            amt_d = Decimal(str(planned_amt))
            tradable, nt_reason = check_route_tradable(client, mv.from_asset, mv.to_asset, amt_d, spot_filters, settings)
            if not tradable:
                msg_sk = f"{mv.from_asset}→{mv.to_asset} ${planned_amt:,.2f} 不可交易（{nt_reason}），跳过本笔"
                print(f"    {YELLOW}⚠️ {msg_sk}{RESET}")
                summary_lines.append(f"• ⚠️ **[搬运跳过]** {msg_sk}")
                continue

            print(f"  -> 搬运 ${planned_amt:,.2f}: {mv.from_asset} -> {mv.to_asset} ({mv.reason})")
            if not is_live:
                execute_spot_swap_route(
                    client, mv.from_asset, mv.to_asset, amt_d,
                    spot_filters, settings, run_id, mode_tag, is_live=False,
                )
                summary_lines.append(f"• 🟢 **[模拟搬运]** `${planned_amt:,.2f}` `{mv.from_asset} → {mv.to_asset}`（{mv.reason}）")
                continue

            # 每笔实盘搬运前实时刷新来源币在 SPOT / Earn / FUND 的最新余额（绝不复用过期 snap！）
            cur_spot_avail = client.get_spot_asset_balances([mv.from_asset])[mv.from_asset]["free"]
            cur_earn_info = client.get_simple_earn_positions([mv.from_asset])[mv.from_asset]
            cur_earn_avail = cur_earn_info["total_amount"]
            from_pid = cur_earn_info["product_id"]

            need_to_spot = max(Decimal("0"), amt_d - cur_spot_avail)
            if need_to_spot > Decimal("0.01"):
                if cur_earn_avail > Decimal("0.01"):
                    redeem_all_flag = need_to_spot >= cur_earn_avail - Decimal("0.02")
                    redeem_amt = cur_earn_avail if redeem_all_flag else min(cur_earn_avail, need_to_spot)
                    pre_sp = cur_spot_avail
                    client.redeem_simple_earn_flexible(
                        None if redeem_all_flag else redeem_amt,
                        product_id=from_pid,
                        dest_account="SPOT",
                        redeem_all=redeem_all_flag,
                    )
                    cur_spot_avail = _wait_for_balance(
                        lambda a=mv.from_asset: client.get_spot_asset_balances([a])[a]["free"],
                        pre_sp + redeem_amt * Decimal("0.98"),
                        timeout_sec=15.0,
                    )
                    need_to_spot = max(Decimal("0"), amt_d - cur_spot_avail)

                if need_to_spot >= Decimal("0.01") and not is_spot_unified:
                    from_prod = snap["products"].get(mv.from_asset)
                    if from_prod and from_prod.get("can_purchase") and not from_prod.get("is_sold_out"):
                        fund_free = client.get_funding_asset_balances([mv.from_asset])[mv.from_asset]["free"]
                        buf_d = Decimal(str(settings.earn_keep_cash_buffer_usd)) if mv.from_asset == "USDC" else Decimal("0")
                        avail_fund_after_buf = max(Decimal("0"), fund_free - buf_d)
                        bridge_amt = min(avail_fund_after_buf, need_to_spot)
                        if bridge_amt >= Decimal(str(from_prod.get("min_purchase") or "0.01")):
                            _bridge_asset_fund_to_spot_via_earn(
                                client, mv.from_asset, bridge_amt, from_pid, run_id, mode_tag, is_live=True
                            )
                            cur_spot_avail = client.get_spot_asset_balances([mv.from_asset])[mv.from_asset]["free"]

            actual_swap_in = min(amt_d, cur_spot_avail)
            ok_live, nt_live_reason = check_route_tradable(client, mv.from_asset, mv.to_asset, actual_swap_in, spot_filters, settings)
            if not ok_live:
                msg_sk = f"{mv.from_asset}→{mv.to_asset} 实际到账 SPOT ${actual_swap_in:.2f} 不可交易（{nt_live_reason}），跳过本笔"
                print(f"    {YELLOW}⚠️ {msg_sk}{RESET}")
                summary_lines.append(f"• ⚠️ **[搬运跳过]** {msg_sk}")
                continue

            received_qty, full_ok = execute_spot_swap_route(
                client, mv.from_asset, mv.to_asset, actual_swap_in,
                spot_filters, settings, run_id, mode_tag, is_live=True,
            )
            to_prod = snap["products"][mv.to_asset]
            if received_qty >= Decimal(str(to_prod.get("min_purchase") or "0.01")):
                client.subscribe_simple_earn_flexible(received_qty, product_id=to_prod["product_id"], source_account="SPOT")
                time.sleep(SIMPLE_EARN_PACE_SEC)
            tag = "✅" if full_ok else "⚠️(部分成交)"
            summary_lines.append(f"• {tag} **[实盘搬运]** `${actual_swap_in:,.2f}` `{mv.from_asset} → {mv.to_asset}`（实得 `{received_qty}`）")
    else:
        print(f"\n  {GREEN}✅ 当前各币种分配已接近最优，无需跨币换汇。{RESET}")

    print(f"\n{BOLD}【步骤 2：闲置未存活期资金自动入池】{RESET}")
    if is_live:
        snap = _load_live_snapshot(client, settings)
    swept_any = False
    sweep_sources = ("SPOT",) if is_spot_unified else ("FUND", "SPOT")
    for a in wl:
        prod = snap["products"].get(a)
        if not prod or (not prod.get("can_purchase")) or prod.get("is_sold_out"):
            continue
        for src_name in sweep_sources:
            avail = snap["held_spot"][a] if src_name == "SPOT" else snap["held_fund"][a]
            buf = settings.earn_keep_cash_buffer_usd if (
                a == "USDC" and ((is_spot_unified and src_name == "SPOT") or (not is_spot_unified and src_name == "FUND"))
            ) else 0.0
            to_park = avail - buf
            if to_park < settings.earn_min_subscribe_usd:
                continue
            swept_any = True
            park_d = Decimal(str(to_park)).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
            if not is_live:
                print(f"  [DRY-RUN 拟存入] {src_name} ${park_d:,.2f} {a} -> {prod['product_id']}")
                summary_lines.append(f"• 🟡 **[模拟存入]** `{src_name}` `${park_d:,.2f}` `{a}` → `{prod['product_id']}`")
            else:
                client.subscribe_simple_earn_flexible(park_d, product_id=prod["product_id"], source_account=src_name)
                time.sleep(SIMPLE_EARN_PACE_SEC)
                print(f"  ✅ [实盘已存入] {src_name} ${park_d:,.2f} {a} -> {prod['product_id']}")
                append_earn_audit(run_id, mode_tag, "EARN_SUBSCRIBE", "OK", f"{src_name}->{prod['product_id']}", from_asset=a, to_asset=prod["product_id"], amount_usd=f"{park_d:.2f}")
                summary_lines.append(f"• 💰 **[实盘存入]** `{src_name}` `${park_d:,.2f}` `{a}` → `{prod['product_id']}`")

    if not swept_any:
        print("  ℹ️  各钱包已无超过最小阈值的未存活期闲置余额。")

    if not moves and not swept_any:
        held_parts: List[str] = []
        for a in wl:
            amt = snap["held_earn"].get(a, 0.0)
            if amt >= 0.01:
                p = snap["products"].get(a) or {}
                pid = str(p.get("product_id") or f"{a}001")
                # 按实际持仓水位计算加权真实年化（而非仅看最高阶梯）
                rem_w = amt
                weighted_apr_sum = 0.0
                for seg in parse_product_segments(p) if p else []:
                    seg_len = float("inf") if math.isinf(seg.hi) else (seg.hi - seg.lo)
                    take = min(rem_w, seg_len)
                    if take > 0:
                        weighted_apr_sum += take * seg.effective_apr
                        rem_w -= take
                    if rem_w <= 1e-6:
                        break
                eff_apr = (weighted_apr_sum / amt) if amt > 0 else float(p.get("total_top_apr") or 0.0)
                held_parts.append(f"{pid}: ${amt:,.2f} @ {eff_apr*100:.2f}%")
        held_desc = "、".join(held_parts) if held_parts else "当前暂无活期持仓"
        summary_lines.append(f"• ✅ **当前配置已是最优**（{held_desc}），本次无操作")

    send_webhook(
        settings.webhook_url,
        title=f"💰 多稳定币活期优化报告 ({mode_tag})",
        body="\n".join(summary_lines),
        proxies=settings.proxies,
        template="red" if all_warnings else ("green" if is_live else "blue"),
    )
    print("=" * 106)


def _compute_required_usdc_from_plan(
    client: BinanceStocksClient,
    snap: dict,
    settings: RuntimeSettings,
    now_et: datetime,
) -> Tuple[float, Optional[str]]:
    """
    严格复用 live_bot 的计划有效性与执行进度契约，计算周一备钱真实需求：
    - 拦截过期 (>4 天)、降级、非实盘有效或本周已 COMPLETED 的计划；
    - 扣除已在 state.json 中 DONE 的买单，并涵盖本月首周五动态加仓 REBALANCE_ADD 需求！
    """
    if not PENDING_PLAN_FILE.exists():
        return 0.0, "未找到 pending_plan.json"

    plan = json.loads(PENDING_PLAN_FILE.read_text(encoding="utf-8"))
    if plan.get("degraded") or not plan.get("signal_valid_for_live", False):
        return 0.0, f"计划 {plan.get('plan_id')} 为降级/非实盘有效计划，拒绝盲目备钱"

    sig_dt = pd.Timestamp(str(plan["signal_date"])).date()
    age_days = (now_et.date() - sig_dt).days
    if age_days > 4 or age_days < 0:
        return 0.0, f"计划 {plan.get('plan_id')} 已过期（距今 {age_days} 天），拒绝备钱"

    plan_id = str(plan["plan_id"])
    iso = now_et.date().isocalendar()
    week_key = f"{iso.year}-W{iso.week:02d}"
    bot_state = json.loads(STATE_FILE.read_text(encoding="utf-8")) if STATE_FILE.exists() else {}
    week_rec = (bot_state.get("executed_weeks") or {}).get(week_key)
    if isinstance(week_rec, dict) and week_rec.get("status", "COMPLETED") == "COMPLETED":
        return 0.0, f"本周 {week_key} 交易计划已全部 COMPLETED，无需重复备钱"

    plan_exec = (bot_state.get("plan_executions") or {}).get(plan_id) or {}
    val_snap = plan.get("valuation_snapshot") or {}
    est_equity = float(val_snap.get("total_equity_usd") or snap["total_idle"])

    # 1. 累加尚未 DONE 的显式 BUY 意图（扣除已有成交额）
    need = 0.0
    explicit_buy_syms: set[str] = set()
    for it in plan.get("intents") or []:
        if it.get("side") != "BUY":
            continue
        ikey = it.get("intent_key") or f"BUY:{it.get('symbol')}:NEW_ENTRY"
        rec = plan_exec.get(ikey) or {}
        if rec.get("status") == "DONE":
            continue
        explicit_buy_syms.add(str(it.get("symbol", "")).upper())
        already = float(rec.get("cum_notional_usd") or 0.0)
        tgt_usd = float(it.get("target_usd") or (est_equity * float(it.get("target_weight") or 0.0)))
        need += max(0.0, tgt_usd - already)

    # 2. 若为本月首个周五，同时估算动态加仓 REBALANCE_ADD 的现金需求（持仓查询失败必须 fail-closed 告警！）
    if bool(plan.get("is_first_friday_of_month", False)):
        ref_closes = {k: float(v) for k, v in (plan.get("ref_closes") or {}).items()}
        tgt_weights = {k: float(v) for k, v in (plan.get("target_weights_if_active") or {}).items()}
        desired_active = list(plan.get("desired_active_symbols") or [])
        try:
            held_stocks = client.reconstruct_equity_holdings(target_symbols=list(US_LIVE_POOL.keys()))
        except Exception as exc:
            raise RuntimeError(
                f"首周五备钱重建美股持仓失败，拒绝静默忽略月度动态加仓 (REBALANCE_ADD) 需求: {exc}"
            ) from exc
        stock_vals = {s: float(held_stocks.get(s, Decimal("0"))) * ref_closes.get(s, 0.0) for s in US_LIVE_POOL}
        tot_eq = snap["total_idle"] + sum(stock_vals.values())
        if tot_eq > 0:
            for s in desired_active:
                if s in explicit_buy_syms or stock_vals.get(s, 0.0) < 5.0:
                    continue
                cur_w = stock_vals[s] / tot_eq
                tw = tgt_weights.get(s, 0.0)
                if tw - cur_w > REBALANCE_DRIFT_THRESHOLD:
                    ikey = f"BUY:{s}:REBALANCE_ADD"
                    if (plan_exec.get(ikey) or {}).get("status") == "DONE":
                        continue
                    need += (tw - cur_w) * tot_eq

    return round(need * 1.015, 2), None  # 预留 1.5% 缓冲覆盖周一高开与手续费


def run_prepare_cash_mode(
    settings: RuntimeSettings,
    is_live: bool,
    explicit_need_usd: Optional[float],
    run_id: str,
) -> None:
    mode_tag = "prepare-cash:LIVE" if is_live else "prepare-cash:DRY_RUN"
    now_et = datetime.now(ET_TZ)
    print("=" * 106)
    print(f"{BOLD}{CYAN}💧 美股开盘前自动备钱 v2.1 — 现货对账 + SPOT/FUND 自愈 + 低息优先回流 CARD ({mode_tag}){RESET}")
    print("=" * 106)
    if not settings.has_credentials:
        raise RuntimeError("缺少有效的 BINANCE_API_KEY / BINANCE_API_SECRET")

    client = BinanceStocksClient(settings)
    reconcile_pending_spot_orders(client, settings, run_id, mode_tag, is_live=is_live)
    snap = _load_live_snapshot(client, settings)

    if explicit_need_usd is not None:
        need_usd = float(explicit_need_usd)
    else:
        need_usd, skip_msg = _compute_required_usdc_from_plan(client, snap, settings, now_et)
        if skip_msg:
            print(f"  {YELLOW}⚠️ {skip_msg}{RESET}")
            return

    is_spot_unified = (settings.wallet_type == "MAIN")
    target_wallet_label = "SPOT(现货)" if is_spot_unified else "CARD(资金)"
    ready_usdc = snap["held_spot"].get("USDC", 0.0) if is_spot_unified else snap["held_fund"].get("USDC", 0.0)
    shortfall = max(0.0, need_usd - ready_usdc)
    print(f"  目标备钱 USDC: ${need_usd:,.2f} | 当前 {target_wallet_label} 可用: ${ready_usdc:,.2f} | 缺口: ${shortfall:,.2f}")
    if shortfall < 1.0:
        print(f"  {GREEN}✅ {target_wallet_label} USDC 已充足，无需从活期赎回！{RESET}")
        return

    summary_lines = [f"**模式**：`{mode_tag}` ｜ **目标钱包**：`{target_wallet_label}` ｜ **目标备钱**：`${need_usd:,.2f}` ｜ **初始缺口**：`${shortfall:,.2f}`"]
    usdc_pid = snap["earn_pos"]["USDC"]["product_id"]
    all_depeg_alerts: List[str] = []

    # Step 1: 优先自愈消耗 SPOT 中滞留的健康资金（取整后粉尘跳过不阻断！）
    if not is_spot_unified:
        spot_usdc_avail = snap["held_spot"].get("USDC", 0.0)
        if shortfall >= 1.0 and spot_usdc_avail >= 1.0:
            move_sp_u = min(shortfall, spot_usdc_avail)
            print(f"  -> [SPOT自愈] 发现现货滞留 ${spot_usdc_avail:,.2f} USDC，先回流 ${move_sp_u:,.2f} 到 CARD")
            arrived = _bridge_usdc_spot_to_fund_via_earn(client, Decimal(str(move_sp_u)), usdc_pid, run_id, mode_tag, is_live)
            shortfall = max(0.0, shortfall - float(arrived))
            summary_lines.append(f"• 🔄 **[SPOT自愈]** `USDC` `${float(arrived):,.2f}` → `CARD`")

    for a in settings.earn_whitelist:
        if a == "USDC":
            continue
        sp_amt = snap["held_spot"].get(a, 0.0)
        if sp_amt <= 1.0:
            continue
        peg = snap["pegs"].get(a)
        if peg is None or abs(peg - 1.0) > settings.earn_max_sell_depeg_pct:
            al = f"🛑 [防割肉保护] SPOT 滞留 {a} (${sp_amt:,.2f}) 汇率 {peg} 脱锚，跳过不割肉！"
            all_depeg_alerts.append(al)
            print(f"  {RED}{al}{RESET}")
            continue
        if shortfall < 5.0 or sp_amt < 5.0:
            continue
        route_syms = {sym for sym, _ in get_swap_route(a, "USDC")}
        flts = client.get_spot_exchange_filters(route_syms)
        slice_cap = compute_safe_slice_cap(client, a, "USDC", flts, settings)
        rem_sp = min(shortfall, sp_amt)
        while rem_sp >= 5.0 and shortfall >= 5.0:
            ch = min(rem_sp, slice_cap)
            if rem_sp > slice_cap and (rem_sp - slice_cap) < 10.0:
                ch = math.floor(rem_sp / 2.0)
            ch_d = Decimal(str(round(ch, 2)))
            ok_tr, nt_reason = check_route_tradable(client, a, "USDC", ch_d, flts, settings)
            if not ok_tr:
                print(f"  ℹ️  [SPOT自愈跳过] 滞留 {a} ${ch_d:,.2f} 取整后不可交易（{nt_reason}），跳过零碎粉尘")
                break
            print(f"  -> [SPOT自愈] 换回滞留 {a} ${ch_d:,.2f} -> USDC ({target_wallet_label})")
            got_u, _ = execute_spot_swap_route(client, a, "USDC", ch_d, flts, settings, run_id, mode_tag, is_live)
            arrived = got_u if is_spot_unified else _bridge_usdc_spot_to_fund_via_earn(client, got_u, usdc_pid, run_id, mode_tag, is_live)
            shortfall = max(0.0, shortfall - float(arrived))
            rem_sp -= ch
            summary_lines.append(f"• 🔄 **[SPOT自愈]** `{a}` `${ch_d:,.2f}` → `${float(arrived):,.2f} USDC` → `{target_wallet_label}`")

    # Step 1.5: CARD 模式下吸收 FUND 闲置非 USDC（MAIN 模式下仅提示，绝不调非法 sourceAccount=FUND）
    if not is_spot_unified:
        for a in settings.earn_whitelist:
            if a == "USDC":
                continue
            fd_amt = snap["held_fund"].get(a, 0.0)
            if fd_amt <= 1.0:
                continue
            peg = snap["pegs"].get(a)
            if peg is None or abs(peg - 1.0) > settings.earn_max_sell_depeg_pct:
                al = f"🛑 [防割肉保护] FUND 持有 {a} (${fd_amt:,.2f}) 汇率 {peg} 脱锚，跳过不割肉！"
                all_depeg_alerts.append(al)
                print(f"  {RED}{al}{RESET}")
                continue
            if shortfall < 5.0 or fd_amt < 5.0:
                continue
            prod_a = snap["products"].get(a)
            if not prod_a or (not prod_a.get("can_purchase")) or prod_a.get("is_sold_out"):
                print(f"  {YELLOW}⚠️ [FUND桥接跳过] {a} 当前活期不可申购，无法执行零权限 FUND→Earn→SPOT 桥接{RESET}")
                continue
            route_syms = {sym for sym, _ in get_swap_route(a, "USDC")}
            flts = client.get_spot_exchange_filters(route_syms)
            slice_cap = compute_safe_slice_cap(client, a, "USDC", flts, settings)
            rem_fd = min(shortfall, fd_amt)
            min_pur = float(prod_a.get("min_purchase") or 0.01)
            while rem_fd >= max(5.0, min_pur) and shortfall >= 5.0:
                ch = min(rem_fd, slice_cap)
                if rem_fd > slice_cap and (rem_fd - slice_cap) < 10.0:
                    ch = math.floor(rem_fd / 2.0)
                ch_d = Decimal(str(round(ch, 2)))
                ok_tr, nt_reason = check_route_tradable(client, a, "USDC", ch_d, flts, settings)
                if not ok_tr:
                    print(f"  ℹ️  [FUND桥接跳过] {a} ${ch_d:,.2f} 取整后不可交易（{nt_reason}），跳过零碎粉尘")
                    break
                print(f"  -> [FUND桥接] {a} ${ch_d:,.2f} FUND -> {prod_a['product_id']} -> SPOT -> USDC -> CARD")
                arr_sp = _bridge_asset_fund_to_spot_via_earn(client, a, ch_d, prod_a["product_id"], run_id, mode_tag, is_live)
                if is_live:
                    ok_sp, nt_sp = check_route_tradable(client, a, "USDC", arr_sp, flts, settings)
                    if not ok_sp:
                        print(f"  {YELLOW}⚠️ [FUND桥接] 到账 SPOT ${arr_sp:,.2f} {a} 不可交易（{nt_sp}），停止本币桥接{RESET}")
                        break
                got_u, _ = execute_spot_swap_route(client, a, "USDC", arr_sp, flts, settings, run_id, mode_tag, is_live)
                arrived = _bridge_usdc_spot_to_fund_via_earn(client, got_u, usdc_pid, run_id, mode_tag, is_live)
                shortfall = max(0.0, shortfall - float(arrived))
                rem_fd -= ch
                summary_lines.append(f"• 🌉 **[FUND桥接]** `{a}` `${ch_d:,.2f}` → `${float(arrived):,.2f} USDC` → `CARD`")

    # Step 2: 仍有缺口则按“尾部低息优先、脱锚绝不割肉”规划活期抽离，且赎回前先按可执行价格拆片并校验可交易性！
    if shortfall >= 1.0:
        if is_live:
            snap = _load_live_snapshot(client, settings)
        drain_plan, depeg_alerts = plan_cash_drain_order(
            need_usd=shortfall,
            products=snap["products"],
            held_earn_usd=snap["held_earn"],
            pegs_to_usdc=snap["pegs"],
            settings=settings,
        )
        all_depeg_alerts.extend(depeg_alerts)
        for a_msg in depeg_alerts:
            print(f"  {RED}{a_msg}{RESET}")

        non_usdc_syms = {sym for a, _, _ in drain_plan if a != "USDC" for sym, _ in get_swap_route(a, "USDC")}
        spot_filters = client.get_spot_exchange_filters(non_usdc_syms) if non_usdc_syms else {}

        for asset, drain_amt, slice_apr in drain_plan:
            pid = snap["earn_pos"][asset]["product_id"]
            print(f"  -> 抽离低息活期: {asset} ${drain_amt:,.2f} (尾部年化 {slice_apr*100:.2f}%)")
            if asset == "USDC":
                amt_d = Decimal(str(drain_amt))
                dst_acc = "SPOT" if is_spot_unified else "FUND"
                if not is_live:
                    print(f"    [DRY-RUN] 从 {pid} 赎回 ${drain_amt:,.2f} USDC 直达 {target_wallet_label}")
                    shortfall = max(0.0, shortfall - drain_amt)
                    summary_lines.append(f"• 🟡 **[模拟备钱]** 赎回 `${drain_amt:,.2f}` `USDC` → `{target_wallet_label}`")
                else:
                    fetch_usdc = (
                        (lambda: client.get_spot_asset_balances(["USDC"])["USDC"]["free"])
                        if is_spot_unified
                        else (lambda: client.get_funding_usdc_balance()["free"])
                    )
                    pre_u = fetch_usdc()
                    earn_tot = client.get_simple_earn_usdc_position()["total_amount"]
                    redeem_all = amt_d >= earn_tot - Decimal("0.02")
                    client.redeem_simple_earn_flexible(None if redeem_all else amt_d, product_id=pid, dest_account=dst_acc, redeem_all=redeem_all)
                    post_u = _wait_for_balance(fetch_usdc, pre_u + amt_d * Decimal("0.98"), timeout_sec=15.0)
                    arr = max(Decimal("0"), post_u - pre_u)
                    shortfall = max(0.0, shortfall - float(arr))
                    append_earn_audit(run_id, mode_tag, "PREPARE_REDEEM_USDC", "OK", f"{pid}->{dst_acc} 到账 ${arr:.2f}", from_asset="USDC", to_asset=f"USDC({dst_acc})", amount_usd=f"{arr:.2f}")
                    summary_lines.append(f"• ✅ **[实盘备钱]** 赎回 `${float(arr):,.2f}` `USDC` → `{target_wallet_label}`")
            else:
                # 赎回前先按实时价格与上限拆片，并预检每片取整后可交易性（避免粉尘尾巴被赎回滞留 SPOT！）
                slice_cap = compute_safe_slice_cap(client, asset, "USDC", spot_filters, settings)
                rem_asset = drain_amt
                while rem_asset >= 5.0 and shortfall >= 1.0:
                    ch = min(rem_asset, slice_cap)
                    if rem_asset > slice_cap and (rem_asset - slice_cap) < 10.0:
                        ch = math.floor(rem_asset / 2.0)
                    ch_d = Decimal(str(round(ch, 2)))
                    ok_tr, nt_reason = check_route_tradable(client, asset, "USDC", ch_d, spot_filters, settings)
                    if not ok_tr:
                        print(f"    ℹ️  [活期抽离跳过尾巴] {asset} ${ch_d:,.2f} 取整后不可交易（{nt_reason}），不赎回以免滞留 SPOT")
                        break
                    if not is_live:
                        print(f"    [DRY-RUN 拆片] 1) 从 {pid} 赎回 ${ch_d:,.2f} {asset} -> SPOT")
                        got, _ = execute_spot_swap_route(client, asset, "USDC", ch_d, spot_filters, settings, run_id, mode_tag, is_live=False)
                        if not is_spot_unified:
                            _bridge_usdc_spot_to_fund_via_earn(client, got, usdc_pid, run_id, mode_tag, is_live=False)
                        shortfall = max(0.0, shortfall - float(got))
                        summary_lines.append(f"• 🟡 **[模拟备钱]** `{asset}` `${ch_d:,.2f}` → 换 `USDC` → `{target_wallet_label}`")
                    else:
                        pre_sp = client.get_spot_asset_balances([asset])[asset]["free"]
                        earn_now = client.get_simple_earn_positions([asset])[asset]["total_amount"]
                        redeem_all = ch_d >= earn_now - Decimal("0.02")
                        exp_add = earn_now if redeem_all else ch_d
                        client.redeem_simple_earn_flexible(None if redeem_all else ch_d, product_id=pid, dest_account="SPOT", redeem_all=redeem_all)
                        post_sp = _wait_for_balance(
                            lambda a=asset: client.get_spot_asset_balances([a])[a]["free"],
                            pre_sp + exp_add * Decimal("0.98"),
                            timeout_sec=15.0,
                        )
                        swap_in = min(exp_add, post_sp)
                        ok_sp, nt_sp = check_route_tradable(client, asset, "USDC", swap_in, spot_filters, settings)
                        if not ok_sp:
                            print(f"    {YELLOW}⚠️ 到账 SPOT ${swap_in:,.2f} {asset} 不可交易（{nt_sp}），停止该币抽离{RESET}")
                            break
                        got_u, _ = execute_spot_swap_route(client, asset, "USDC", swap_in, spot_filters, settings, run_id, mode_tag, is_live=True)
                        arr = got_u if is_spot_unified else _bridge_usdc_spot_to_fund_via_earn(client, got_u, usdc_pid, run_id, mode_tag, is_live=True)
                        shortfall = max(0.0, shortfall - float(arr))
                        summary_lines.append(f"• ✅ **[实盘备钱]** `{asset}` `${swap_in:,.2f}` → `${float(arr):,.2f} USDC` → `{target_wallet_label}`")
                    rem_asset -= ch

    # Step 3: 最终真实核验主交易钱包 free USDC 是否达标（部分成交或整数零钱导致不足绝不发绿色成功！）
    if is_live:
        final_ready_free = float(
            client.get_spot_asset_balances(["USDC"])["USDC"]["free"]
            if is_spot_unified
            else client.get_funding_usdc_balance()["free"]
        )
    else:
        final_ready_free = max(ready_usdc, need_usd - shortfall)

    met_target = final_ready_free >= need_usd * 0.99
    if met_target:
        status_note = f"✅ **备钱完成**：当前 {target_wallet_label} 可用 USDC **${final_ready_free:,.2f}**（满足目标 `${need_usd:,.2f}`）"
        print(f"\n  {GREEN}{status_note}{RESET}")
    else:
        rem_gap = max(0.0, need_usd - final_ready_free)
        status_note = f"⚠️ **备钱未完全达标**：当前 {target_wallet_label} 可用 **${final_ready_free:,.2f}**，仍缺 **${rem_gap:,.2f}**（请检查部分成交/脱锚锁定/整数零钱）"
        print(f"\n  {RED}{status_note}{RESET}")

    summary_lines.extend(all_depeg_alerts)
    summary_lines.append("---")
    summary_lines.append(status_note)
    card_color = "red" if (all_depeg_alerts or not met_target) else ("green" if is_live else "blue")
    send_webhook(
        settings.webhook_url,
        title=f"💧 美股开盘前备钱报告 ({mode_tag})",
        body="\n".join(summary_lines),
        proxies=settings.proxies,
        template=card_color,
    )
    print("=" * 106)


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
            send_webhook(settings.webhook_url, "🛑 活期优化器异常告警", str(exc), settings.proxies, template="red")
        sys.exit(1)


if __name__ == "__main__":
    main()
