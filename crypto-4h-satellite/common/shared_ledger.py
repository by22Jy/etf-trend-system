"""共享现金账本 v1；调用方须持有同一账户锁，串行化读改写。"""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Optional

from common.store import atomic_write_json
from settings import PROJECT_ROOT

SHARED_LEDGER_FILE = PROJECT_ROOT / "shared_cash_ledger.json"
_CID_LIMIT = 500
_ZERO = Decimal("0")
_Number = Decimal | int | float | str


def _nonnegative(value: _Number, field: str) -> Decimal:
    try:
        amount = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"{field} 必须为有限非负数") from exc
    if not amount.is_finite() or amount < 0 or not math.isfinite(float(amount)):
        raise ValueError(f"{field} 必须为有限非负数")
    return amount


def _validate(ledger: dict) -> None:
    if not isinstance(ledger, dict) or type(ledger.get("version")) is not int or ledger["version"] != 1:
        raise ValueError("共享账本必须为 version 1 JSON 对象")
    for field in (
        "satellite_allocation_pct", "satellite_cash_usd", "skim_hwm_usd", "skim_trigger_pct",
        "skim_fraction", "skim_total_usd", "total_deposits_usd",
    ):
        value = ledger.get(field)
        if type(value) not in (int, float):
            raise ValueError(f"{field} 必须为 JSON 数值")
        _nonnegative(value, field)
    if not 0 < ledger["satellite_allocation_pct"] < 1:
        raise ValueError("satellite_allocation_pct 必须在 (0, 1) 内")
    if ledger["skim_fraction"] > 1:
        raise ValueError("skim_fraction 必须在 [0, 1] 内")
    count = ledger.get("skim_count")
    if type(count) is not int or count < 0:
        raise ValueError("skim_count 必须为非负整数")
    cids = ledger.get("applied_cids")
    if (not isinstance(cids, list) or len(cids) > _CID_LIMIT
            or any(not isinstance(cid, str) or not cid.strip() for cid in cids)
            or len(cids) != len(set(cids))):
        raise ValueError("applied_cids 必须为最多 500 条去重的非空字符串")
    stamp = ledger.get("updated_utc")
    if not isinstance(stamp, str) or datetime.fromisoformat(stamp).utcoffset() != timedelta(0):
        raise ValueError("updated_utc 必须为 ISO8601 UTC 时间戳")


def read_shared_ledger(path: Path) -> Optional[dict]:
    """不存在时返回 None；损坏或契约不符时拒绝使用。"""
    try:
        ledger = json.loads(path.read_text(encoding="utf-8"))
        _validate(ledger)
    except FileNotFoundError:
        return None
    except ValueError as exc:
        raise ValueError(f"共享账本 {path} 无效: {exc}") from exc
    return ledger


def _require_ledger(path: Path) -> dict:
    ledger = read_shared_ledger(path)
    if ledger is None:
        raise FileNotFoundError(f"共享账本尚未初始化: {path}")
    return ledger


def _write_ledger(path: Path, ledger: dict) -> None:
    ledger["updated_utc"] = datetime.now(timezone.utc).isoformat()
    _validate(ledger)
    atomic_write_json(path, ledger)


def get_satellite_reserved_cash(path: Optional[Path]) -> Decimal:
    return _ZERO if path is None else Decimal(str(_require_ledger(path)["satellite_cash_usd"]))


def init_shared_ledger(
    path: Path,
    total_master_equity_usd: _Number,
    crypto_holdings_usd: _Number,
    allocation_pct: _Number = 0.20,
    skim_trigger_pct: _Number = 0.30,
    skim_fraction: _Number = 0.50,
) -> dict:
    master = _nonnegative(total_master_equity_usd, "total_master_equity_usd")
    holdings = _nonnegative(crypto_holdings_usd, "crypto_holdings_usd")
    allocation = _nonnegative(allocation_pct, "allocation_pct")
    if not 0 < allocation < 1:
        raise ValueError("allocation_pct 必须在 (0, 1) 内")
    fraction = _nonnegative(skim_fraction, "skim_fraction")
    if fraction > 1:
        raise ValueError("skim_fraction 必须在 [0, 1] 内")
    target = master * allocation
    ledger = {
        "version": 1,
        "satellite_allocation_pct": float(allocation),
        "satellite_cash_usd": float(max(_ZERO, target - holdings)),
        "skim_hwm_usd": float(max(target, holdings)),
        "skim_trigger_pct": float(_nonnegative(skim_trigger_pct, "skim_trigger_pct")),
        "skim_fraction": float(fraction),
        "skim_total_usd": 0.0,
        "skim_count": 0,
        "total_deposits_usd": 0.0,
        "applied_cids": [],
    }
    _write_ledger(path, ledger)
    return ledger


def record_shared_deposit(path: Path, amount_usd: _Number) -> dict:
    ledger = _require_ledger(path)
    amount = _nonnegative(amount_usd, "amount_usd")
    if amount == 0:
        raise ValueError("amount_usd 必须为正")
    sat_added = amount * Decimal(str(ledger["satellite_allocation_pct"]))
    for field in ("satellite_cash_usd", "skim_hwm_usd"):
        ledger[field] = float(Decimal(str(ledger[field])) + sat_added)
    ledger["total_deposits_usd"] = float(Decimal(str(ledger["total_deposits_usd"])) + amount)
    _write_ledger(path, ledger)
    return {
        "amount_usd": float(amount),
        "sat_added_usd": float(sat_added),
        "us_added_usd": float(amount - sat_added),
        "satellite_cash_usd": ledger["satellite_cash_usd"],
        "skim_hwm_usd": ledger["skim_hwm_usd"],
        "total_deposits_usd": ledger["total_deposits_usd"],
    }


def apply_satellite_fill(path: Path, client_order_id: str, side: str, net_quote_usd: _Number) -> tuple[dict, bool]:
    ledger = _require_ledger(path)
    if client_order_id in ledger["applied_cids"]:
        return ledger, False
    if not isinstance(client_order_id, str) or not client_order_id.strip():
        raise ValueError("client_order_id 必须为非空字符串")
    if side not in ("BUY", "SELL"):
        raise ValueError("side 必须为 BUY 或 SELL")
    amount = _nonnegative(net_quote_usd, "net_quote_usd")
    cash = Decimal(str(ledger["satellite_cash_usd"]))
    ledger["satellite_cash_usd"] = float(max(_ZERO, cash - amount) if side == "BUY" else cash + amount)
    ledger["applied_cids"] = (ledger["applied_cids"] + [client_order_id])[-_CID_LIMIT:]
    _write_ledger(path, ledger)
    return ledger, True


def preview_auto_skim_amount(ledger: dict, crypto_equity_usd: _Number) -> Decimal:
    equity = _nonnegative(crypto_equity_usd, "crypto_equity_usd")
    hwm = Decimal(str(ledger["skim_hwm_usd"]))
    if equity <= hwm or equity < hwm * (1 + Decimal(str(ledger["skim_trigger_pct"]))):
        return _ZERO
    cash = Decimal(str(ledger["satellite_cash_usd"]))
    actual_skim = min((equity - hwm) * Decimal(str(ledger["skim_fraction"])), cash)
    return actual_skim if actual_skim >= Decimal("5.00") else _ZERO


def apply_auto_skim_to_ledger(path: Path, crypto_equity_usd: _Number) -> tuple[dict, Optional[dict]]:
    ledger = _require_ledger(path)
    equity = _nonnegative(crypto_equity_usd, "crypto_equity_usd")
    actual_skim = preview_auto_skim_amount(ledger, equity)
    if not actual_skim:
        return ledger, None
    cash = Decimal(str(ledger["satellite_cash_usd"]))
    hwm = Decimal(str(ledger["skim_hwm_usd"]))
    ledger["satellite_cash_usd"] = float(cash - actual_skim)
    ledger["skim_hwm_usd"] = float(max(hwm, equity - actual_skim))
    ledger["skim_total_usd"] = float(Decimal(str(ledger["skim_total_usd"])) + actual_skim)
    ledger["skim_count"] += 1
    _write_ledger(path, ledger)
    return ledger, {
        "crypto_equity_usd": float(equity), "actual_skim_usd": float(actual_skim),
        "satellite_cash_usd": ledger["satellite_cash_usd"], "skim_hwm_usd": ledger["skim_hwm_usd"],
        "skim_total_usd": ledger["skim_total_usd"], "skim_count": ledger["skim_count"],
    }
