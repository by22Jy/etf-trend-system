"""活期 status / optimize / prepare-cash 编排、审计与通知。"""

from __future__ import annotations

import math
import time
from datetime import datetime
from decimal import Decimal, ROUND_DOWN
from typing import Dict, List, Optional, Tuple

import pandas as pd
from tabulate import tabulate

from binance_client import BinanceStocksClient
from common.plan_contract import compute_required_usdc_from_plan
from common.store import ET_TZ, LOCAL_TZ, append_csv_row
from common.wallet import load_idle_snapshot
from notifier import send_webhook
from settings import EARN_AUDIT_LOG_FILE, LOGS_DIR, PENDING_PLAN_FILE, STATE_FILE, RuntimeSettings
from . import BOLD, CYAN, GREEN, RED, RESET, YELLOW
from .planner import (
    compute_optimal_earn_allocation, compute_weighted_earn_apr, plan_cash_drain_order,
    plan_rebalance_moves,
)
from .spot_router import (
    SIMPLE_EARN_PACE_SEC, _bridge_asset_fund_to_spot_via_earn,
    _bridge_usdc_spot_to_fund_via_earn, _wait_for_balance, check_route_tradable,
    compute_safe_slice_cap, execute_spot_swap_route, fetch_all_pegs_to_usdc,
    get_swap_route, reconcile_pending_spot_orders,
)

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
    append_csv_row(EARN_AUDIT_LOG_FILE, EARN_AUDIT_HEADERS, row, logs_dir=LOGS_DIR)


def _load_live_snapshot(client: BinanceStocksClient, settings: RuntimeSettings) -> dict:
    return load_idle_snapshot(client, settings, fetch_all_pegs_to_usdc)


def _compute_required_usdc_from_plan(
    client: BinanceStocksClient,
    snap: dict,
    settings: RuntimeSettings,
    now_et: datetime,
) -> Tuple[float, Optional[str]]:
    return compute_required_usdc_from_plan(
        client, snap, settings, now_et, pending_plan_file=PENDING_PLAN_FILE, state_file=STATE_FILE,
    )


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
    fund_transfer_notes: List[str] = []
    if is_spot_unified and not status_only:
        # MAIN 模式下若资金账户（FUND）收到美股分红/闲置稳定币，先经万向划转（FUNDING_MAIN）归集到 SPOT 再参与活期优化
        min_fund_sweep = max(0.01, float(settings.earn_min_subscribe_usd))
        transferred_any = False
        for a in wl:
            f_amt = snap["held_fund"].get(a, 0.0)
            if f_amt < min_fund_sweep:
                continue
            if not is_live:
                print(f"  [DRY-RUN 拟划转] FUND ${f_amt:,.2f} {a} -> SPOT（归集分红/闲置入池）")
                fund_transfer_notes.append(f"• 🟡 **[模拟归集]** FUND `${f_amt:,.2f} {a}` → `SPOT`")
                continue
            try:
                fund_free = client.get_funding_asset_balances([a])[a]["free"]
                if float(fund_free) < min_fund_sweep:
                    continue
                pre_sp = client.get_spot_asset_balances([a])[a]["free"]
                client.transfer_funding_to_spot(a, fund_free)
                _wait_for_balance(
                    lambda asset=a: client.get_spot_asset_balances([asset])[asset]["free"],
                    pre_sp + fund_free * Decimal("0.98"),
                    timeout_sec=10.0,
                )
                transferred_any = True
                print(f"  ✅ [实盘归集] FUND ${fund_free:,.2f} {a} -> SPOT")
                append_earn_audit(
                    run_id, mode_tag, "FUND_TO_SPOT", "OK",
                    f"FUNDING_MAIN {a} ${fund_free:.2f}",
                    from_asset=f"{a}(FUND)", to_asset=f"{a}(SPOT)", amount_usd=f"{fund_free:.2f}",
                )
                fund_transfer_notes.append(f"• 🔄 **[实盘归集]** 资金账户 `${float(fund_free):,.2f} {a}` → `SPOT`")
            except Exception as exc:
                msg_f = f"FUND ${f_amt:,.2f} {a} → SPOT 划转失败（请确认 API 万向划转权限）: {exc}"
                print(f"  {YELLOW}⚠️ {msg_f}{RESET}")
                append_earn_audit(
                    run_id, mode_tag, "FUND_TO_SPOT", "WARNING", str(exc),
                    from_asset=f"{a}(FUND)", to_asset=f"{a}(SPOT)", amount_usd=f"{f_amt:.2f}",
                )
                fund_transfer_notes.append(f"• ⚠️ **[归集跳过]** {msg_f}")
        if transferred_any:
            snap = _load_live_snapshot(client, settings)

    # 扣除保留在主交易钱包里的现金缓冲，不让跨币搬运把 buffer 也转走！
    if is_spot_unified:
        # 实测币安 Simple Earn API 仅接受 sourceAccount=SPOT：统一现货模式仅优化 SPOT + Earn（FUND 分红已在上方自动归集）
        reserved_buf = min(snap["held_spot"].get("USDC", 0.0), settings.earn_keep_cash_buffer_usd)
        allocatable_by_asset = {a: snap["held_earn"][a] + snap["held_spot"][a] for a in wl}
        fund_leftover = sum(snap["held_fund"].values())
        if fund_leftover >= max(0.01, float(settings.earn_min_subscribe_usd)):
            print(f"  {YELLOW}ℹ️  资金钱包(FUND)另有 ${fund_leftover:,.2f} 闲置稳定币；optimize --live 将尝试自动划转至 SPOT 参与吃息。{RESET}")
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
    ] + fund_transfer_notes + [f"• {w}" for w in all_warnings]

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
            parked_note = ""
            if received_qty >= Decimal(str(to_prod.get("min_purchase") or "0.01")):
                client.subscribe_simple_earn_flexible(received_qty, product_id=to_prod["product_id"], source_account="SPOT")
                time.sleep(SIMPLE_EARN_PACE_SEC)
                parked_note = f"，已自动存入 {to_prod['product_id']}"
            tag = "✅" if full_ok else "⚠️(部分成交)"
            summary_lines.append(
                f"• {tag} **[实盘搬运]** ${actual_swap_in:,.2f} {mv.from_asset} → {mv.to_asset}"
                f"（实得 **{float(received_qty):,.2f} {mv.to_asset}**{parked_note}）"
            )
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
                summary_lines.append(f"• 🟡 **[模拟存入]** {src_name} ${park_d:,.2f} {a} → {prod['product_id']}")
            else:
                client.subscribe_simple_earn_flexible(park_d, product_id=prod["product_id"], source_account=src_name)
                time.sleep(SIMPLE_EARN_PACE_SEC)
                print(f"  ✅ [实盘已存入] {src_name} ${park_d:,.2f} {a} -> {prod['product_id']}")
                append_earn_audit(run_id, mode_tag, "EARN_SUBSCRIBE", "OK", f"{src_name}->{prod['product_id']}", from_asset=a, to_asset=prod["product_id"], amount_usd=f"{park_d:.2f}")
                summary_lines.append(f"• 💰 **[实盘存入]** {src_name} ${park_d:,.2f} {a} → {prod['product_id']}")

    if not swept_any:
        print("  ℹ️  各钱包已无超过最小阈值的未存活期闲置余额。")

    if is_live and (moves or swept_any):
        snap = _load_live_snapshot(client, settings)
    held_parts: List[str] = []
    for a in wl:
        amt = snap["held_earn"].get(a, 0.0)
        if amt >= 0.01:
            p = snap["products"].get(a) or {}
            pid = str(p.get("product_id") or f"{a}001")
            eff_apr = compute_weighted_earn_apr(p, amt)
            held_parts.append(f"{pid}: **${amt:,.2f}** @ {eff_apr*100:.2f}%")
    held_desc = "、".join(held_parts) if held_parts else "当前暂无活期持仓"
    if not moves and not swept_any:
        summary_lines.append(f"• ✅ **当前配置已是最优**（{held_desc}），本次无操作")
    else:
        summary_lines.append(f"• 📈 **当前活期总持仓**：{held_desc}")

    send_webhook(
        settings.webhook_url,
        title=f"💰 多稳定币活期优化报告 ({mode_tag})",
        body="\n".join(summary_lines),
        proxies=settings.proxies,
        template="red" if all_warnings else ("green" if is_live else "blue"),
        mentions=settings.webhook_mentions,
        mention_level=settings.webhook_mention_level,
    )
    print("=" * 106)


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
        mentions=settings.webhook_mentions,
        mention_level=settings.webhook_mention_level,
    )
    print("=" * 106)
