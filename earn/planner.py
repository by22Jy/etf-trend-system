"""纯数学规划：连续阶梯分配、边际搬运、低息抽离与持仓加权年化。"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple, TYPE_CHECKING

if TYPE_CHECKING:
    from settings import RuntimeSettings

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


def compute_weighted_earn_apr(product: Optional[Dict[str, Any]], amount: float) -> float:
    """按实际持仓逐段加权，而非将最高阶梯年化套用到全部本金。"""
    if amount <= 0:
        return float((product or {}).get("total_top_apr") or 0.0)
    remaining = amount
    weighted_apr_sum = 0.0
    for segment in parse_product_segments(product) if product else []:
        take = min(remaining, segment.capacity)
        if take > 0:
            weighted_apr_sum += take * segment.effective_apr
            remaining -= take
        if remaining <= 1e-6:
            break
    return weighted_apr_sum / amount
