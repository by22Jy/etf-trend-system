"""统一账户钱包估值与到账轮询底座（全系统唯一现金核算真相源，零重复计数）。"""

from __future__ import annotations

import time
from decimal import Decimal
from typing import Any, Callable, Dict, Optional, Tuple

from settings import RuntimeSettings


def get_trading_usdc(client: Any, settings: RuntimeSettings) -> Dict[str, Decimal]:
    """按 settings.wallet_type（MAIN=现货钱包 / CARD=资金钱包）读取主交易钱包 USDC 余额。"""
    if hasattr(client, "get_trading_usdc_balance"):
        return client.get_trading_usdc_balance(settings.wallet_type)
    if settings.wallet_type == "MAIN" and hasattr(client, "get_spot_usdc_balance"):
        return client.get_spot_usdc_balance()
    return client.get_funding_usdc_balance()


def get_other_whitelist_cash(client: Any, settings: RuntimeSettings) -> Decimal:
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


def wait_for_balance(
    fetch_fn: Callable[[], Decimal],
    expected_min: Decimal,
    timeout_sec: float = 15.0,
    poll_interval: float = 2.0,
    sleep_fn: Optional[Callable[[float], None]] = None,
) -> Decimal:
    """将限频间隔与资金到账确认分离：轮询目标钱包可用余额直至到达 expected_min 或超时。"""
    do_sleep = sleep_fn or time.sleep
    deadline = time.time() + timeout_sec
    last_val = fetch_fn()
    while last_val < expected_min and time.time() < deadline:
        do_sleep(poll_interval)
        last_val = fetch_fn()
    return last_val


def load_idle_snapshot(
    client: Any,
    settings: RuntimeSettings,
    fetch_pegs_fn: Callable[[Any, Tuple[str, ...]], Tuple[Dict[str, Optional[float]], Dict[str, Dict[str, Any]]]],
) -> Dict[str, Any]:
    """一次性拉取所有白名单稳定币的活期产品、活期/资金/现货余额及对 USDC 实时锚定汇率。"""
    wl = settings.earn_whitelist
    products: Dict[str, Dict[str, Any]] = {}
    for a in wl:
        p = client.get_simple_earn_product(a)
        if p:
            products[a] = p
    earn_pos = client.get_simple_earn_positions(wl)
    fund_bal = client.get_funding_asset_balances(wl)
    spot_bal = client.get_spot_asset_balances(wl)
    pegs, tickers = fetch_pegs_fn(client, wl)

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
