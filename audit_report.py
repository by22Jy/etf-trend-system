#!/usr/bin/env python3
"""
纯只读实盘复盘与样本外净值账本工具 (v1.0)

职责边界：
- 严格只读：绝不调用任何下单或活期申赎接口，绝不修改 state.json / pending_plan.json / shared_cash_ledger.json。
- 唯一可选写操作：当显式传入 --record-snapshot 时，按日期去重追加一条净值快照到 logs/oos_ledger.csv。
- 覆盖 4 块实盘复盘维度：
  1. 美股 ETF 主仓实盘滑点与执行归因（logs/execution_audit.csv + 可选 pending_plan.json）
  2. Crypto 4H 卫星实盘执行与自动抽水归因（crypto-4h-satellite/logs/{execution_audit,skim_audit}.csv）
  3. 多稳定币活期优化审计（logs/earn_audit.csv）
  4. 样本外净值账本（logs/oos_ledger.csv）
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from common.store import ET_TZ, LOCAL_TZ
from notifier import send_webhook
from settings import LIVE_DIR, _load_dotenv_file, load_runtime_settings

BACKTEST_SLIPPAGE_ASSUMPTION: float = 0.0015  # 0.15%

CRYPTO_EXIT_REASONS: Tuple[str, ...] = (
    "DONCHIAN_21_LOW",
    "ATR_TRAILING_STOP",
    "TREND_SPEED_ZERO",
    "REBALANCE_TRIM",
)

OOS_LEDGER_HEADERS: List[str] = [
    "date_bj",
    "equity_usd",
    "us_equity_usd",
    "crypto_equity_usd",
    "earn_usd",
    "benchmark_nav",
    "note",
    "recorded_at_bj",
]

_REF_PRICE_RE = re.compile(
    r"(?:ref_close|ref_price|ref)\s*[=:]\s*\$?([0-9]+(?:\.[0-9]+)?)",
    re.IGNORECASE,
)


def _now_utc(now: Optional[datetime] = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _parse_float(raw: Any) -> Optional[float]:
    if raw is None:
        return None
    s = str(raw).strip().replace(",", "").replace("$", "")
    if not s or s == "-":
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _parse_pct(raw: Any) -> Optional[float]:
    """将 '0.125%' 解析为 0.00125；将纯小数 '0.00125' 保持为 0.00125。"""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s or s == "-":
        return None
    is_pct = s.endswith("%")
    if is_pct:
        s = s[:-1].strip()
    val = _parse_float(s)
    if val is None:
        return None
    return val / 100.0 if is_pct else val


def _parse_bj_or_et_ts(time_bj: str, time_et: str = "") -> Optional[datetime]:
    for raw, tz in ((time_bj, LOCAL_TZ), (time_et, ET_TZ)):
        s = (raw or "").strip()
        if not s or s == "-":
            continue
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
            try:
                return datetime.strptime(s, fmt).replace(tzinfo=tz).astimezone(timezone.utc)
            except ValueError:
                continue
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=tz)
            return dt.astimezone(timezone.utc)
        except ValueError:
            continue
    return None


def _parse_utc_ts(raw: str) -> Optional[datetime]:
    s = (raw or "").strip()
    if not s or s == "-":
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _read_csv_rows(path: Path) -> Tuple[bool, List[Dict[str, str]]]:
    if not path.exists():
        return False, []
    try:
        with open(path, "r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            if not reader.fieldnames:
                return True, []
            rows: List[Dict[str, str]] = []
            for row in reader:
                if not row:
                    continue
                cleaned = {(k or "").strip(): (v or "").strip() for k, v in row.items() if k is not None}
                if any(cleaned.values()):
                    rows.append(cleaned)
            return True, rows
    except Exception:
        return True, []


def _load_pending_plan_refs(plan_path: Optional[Path]) -> Tuple[Dict[str, float], set[str], str]:
    """读取 pending_plan.json 中的 ref_closes 及可匹配日期/执行周。"""
    if plan_path is None or not plan_path.exists():
        return {}, set(), ""
    try:
        data = json.loads(plan_path.read_text(encoding="utf-8"))
    except Exception:
        return {}, set(), ""
    if not isinstance(data, dict):
        return {}, set(), ""

    ref_closes: Dict[str, float] = {}
    for sym, px in (data.get("ref_closes") or {}).items():
        val = _parse_float(px)
        if val is not None and val > 0:
            ref_closes[str(sym).strip().upper()] = val

    match_dates: set[str] = set()
    for field in ("generated_at_et", "generated_at_bj", "signal_date"):
        raw = str(data.get(field) or "").strip()
        if len(raw) >= 10:
            match_dates.add(raw[:10])
    exec_week = str(data.get("expected_exec_week") or "").strip()
    return ref_closes, match_dates, exec_week


def _row_matches_plan(row: Dict[str, str], ts_utc: Optional[datetime], match_dates: set[str], exec_week: str) -> bool:
    for field in ("time_et", "time_bj"):
        raw = (row.get(field) or "").strip()
        if len(raw) >= 10 and raw[:10] in match_dates:
            return True
    if exec_week and ts_utc is not None:
        iso = ts_utc.astimezone(ET_TZ).isocalendar()
        if f"{iso[0]}-W{iso[1]:02d}" == exec_week:
            return True
    return False


def _extract_ref_price(
    row: Dict[str, str],
    ts_utc: Optional[datetime],
    plan_refs: Dict[str, float],
    plan_dates: set[str],
    plan_week: str,
) -> Optional[float]:
    # 1. 优先读取日志内自带参考价（可选列或 detail 中的 ref=/ref_price=/ref_close=）
    for col in ("ref_price", "ref_close"):
        v = _parse_float(row.get(col))
        if v is not None and v > 0:
            return v
    m = _REF_PRICE_RE.search(row.get("detail") or "")
    if m:
        v = _parse_float(m.group(1))
        if v is not None and v > 0:
            return v

    # 2. 同日或同执行周匹配 pending_plan.json 的 ref_closes
    sym = (row.get("symbol") or "").strip().upper()
    if sym and sym in plan_refs and _row_matches_plan(row, ts_utc, plan_dates, plan_week):
        return plan_refs[sym]
    return None


def analyze_us_execution(
    audit_csv: Path,
    pending_plan_path: Optional[Path] = None,
    *,
    days: int = 90,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """解析美股 logs/execution_audit.csv，输出实盘滑点与护栏归因。"""
    exists, rows = _read_csv_rows(audit_csv)
    if not exists:
        return {"available": False, "path": str(audit_csv)}

    cutoff = _now_utc(now) - timedelta(days=days)
    plan_refs, plan_dates, plan_week = _load_pending_plan_refs(pending_plan_path)

    live_rows = 0
    fill_count = 0
    zero_fill_count = 0
    total_notional_usd = 0.0
    fill_spreads: List[float] = []
    guardrail_blocked_count = 0
    guardrail_breakdown: Counter[str] = Counter()
    wide_spread_exit_allow_count = 0
    signed_slippages: List[float] = []
    abs_deviations: List[float] = []

    for row in rows:
        ts = _parse_bj_or_et_ts(row.get("time_bj", ""), row.get("time_et", ""))
        if ts is not None and ts < cutoff:
            continue

        mode = (row.get("mode") or "").strip()
        if mode != "execute:LIVE":
            continue
        live_rows += 1

        event = (row.get("event") or "").strip()
        status = (row.get("status") or "").strip().upper()
        side = (row.get("side") or "").strip().upper()

        if event == "GUARDRAIL_SPREAD_EXIT_ALLOW":
            wide_spread_exit_allow_count += 1
        elif event.startswith("GUARDRAIL_"):
            if status in {"BLOCKED", "SKIPPED"} or status != "WARNING":
                guardrail_blocked_count += 1
                guardrail_breakdown[event] += 1

        if event in {"LIVE_ORDER_BUY", "LIVE_ORDER_SELL"}:
            qty = _parse_float(row.get("quantity")) or 0.0
            notional = _parse_float(row.get("notional_usd")) or 0.0
            if qty > 0 and status in {"FILLED", "PARTIALLY_FILLED"}:
                fill_count += 1
                total_notional_usd += notional
                sp = _parse_pct(row.get("spread_pct"))
                if sp is not None:
                    fill_spreads.append(sp)

                fill_px = _parse_float(row.get("limit_price"))
                ref_px = _extract_ref_price(row, ts, plan_refs, plan_dates, plan_week)
                if fill_px is not None and fill_px > 0 and ref_px is not None and ref_px > 0:
                    if side == "SELL":
                        signed_slip = (ref_px - fill_px) / ref_px
                    else:
                        signed_slip = (fill_px - ref_px) / ref_px
                    signed_slippages.append(signed_slip)
                    abs_deviations.append(abs(fill_px - ref_px) / ref_px)
            else:
                zero_fill_count += 1

    avg_spread = (sum(fill_spreads) / len(fill_spreads)) if fill_spreads else None
    max_spread = max(fill_spreads) if fill_spreads else None
    avg_signed_slip = (sum(signed_slippages) / len(signed_slippages)) if signed_slippages else None
    avg_abs_dev = (sum(abs_deviations) / len(abs_deviations)) if abs_deviations else None

    return {
        "available": True,
        "path": str(audit_csv),
        "live_rows": live_rows,
        "fill_count": fill_count,
        "zero_fill_count": zero_fill_count,
        "total_notional_usd": round(total_notional_usd, 2),
        "avg_spread_pct": avg_spread,
        "max_spread_pct": max_spread,
        "guardrail_blocked_count": guardrail_blocked_count,
        "guardrail_breakdown": dict(guardrail_breakdown),
        "wide_spread_exit_allow_count": wide_spread_exit_allow_count,
        "slippage_sample_count": len(signed_slippages),
        "avg_signed_slippage_pct": avg_signed_slip,
        "avg_abs_deviation_pct": avg_abs_dev,
        "backtest_slippage_assumption_pct": BACKTEST_SLIPPAGE_ASSUMPTION,
    }


def analyze_crypto_execution(
    audit_csv: Path,
    skim_csv: Path,
    *,
    days: int = 90,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """解析 Crypto 4H 卫星执行日志与自动抽水日志。"""
    audit_exists, audit_rows = _read_csv_rows(audit_csv)
    skim_exists, skim_rows = _read_csv_rows(skim_csv)
    if not audit_exists and not skim_exists:
        return {"available": False, "audit_path": str(audit_csv), "skim_path": str(skim_csv)}

    cutoff = _now_utc(now) - timedelta(days=days)

    live_rows = 0
    live_fill_count = 0
    live_quote_volume_usd = 0.0
    status_counts: Counter[str] = Counter()
    exit_reason_counts: Counter[str] = Counter({r: 0 for r in CRYPTO_EXIT_REASONS})

    for row in audit_rows:
        ts = _parse_utc_ts(row.get("timestamp_utc", ""))
        if ts is not None and ts < cutoff:
            continue
        if (row.get("mode") or "").strip().upper() != "LIVE":
            continue
        live_rows += 1

        status = (row.get("status") or "").strip().upper()
        side = (row.get("side") or "").strip().upper()
        reason = (row.get("reason") or "").strip().upper()

        if status:
            norm_status = "EXPIRED" if status == "EXPIRED_IN_MATCH" else status
            status_counts[norm_status] += 1

        if status in {"FILLED", "PARTIALLY_FILLED"} and side in {"BUY", "SELL"}:
            live_fill_count += 1
            q = _parse_float(row.get("quote_qty"))
            if q is not None:
                live_quote_volume_usd += q
            if side == "SELL" and reason in exit_reason_counts:
                exit_reason_counts[reason] += 1

    window_skim_count = 0
    window_skim_usd = 0.0
    all_skim_sum_usd = 0.0
    latest_skim_total_usd: Optional[float] = None
    for row in skim_rows:
        amt = _parse_float(row.get("actual_amount_usd")) or 0.0
        all_skim_sum_usd += amt
        tot = _parse_float(row.get("skim_total_usd"))
        if tot is not None:
            latest_skim_total_usd = tot
        ts = _parse_utc_ts(row.get("timestamp_utc", ""))
        if ts is None or ts >= cutoff:
            window_skim_count += 1
            window_skim_usd += amt

    cumulative_skim_usd = latest_skim_total_usd if latest_skim_total_usd is not None else all_skim_sum_usd

    return {
        "available": True,
        "audit_available": audit_exists,
        "skim_available": skim_exists,
        "audit_path": str(audit_csv),
        "skim_path": str(skim_csv),
        "live_rows": live_rows,
        "live_fill_count": live_fill_count,
        "live_quote_volume_usd": round(live_quote_volume_usd, 2),
        "status_counts": {
            "FILLED": status_counts.get("FILLED", 0),
            "EXPIRED": status_counts.get("EXPIRED", 0),
            "BLOCKED": status_counts.get("BLOCKED", 0),
            "WARNING": status_counts.get("WARNING", 0),
            **{k: v for k, v in status_counts.items() if k not in {"FILLED", "EXPIRED", "BLOCKED", "WARNING"}},
        },
        "exit_reason_counts": dict(exit_reason_counts),
        "window_skim_count": window_skim_count,
        "window_skim_usd": round(window_skim_usd, 2),
        "cumulative_skim_usd": round(cumulative_skim_usd, 2),
    }


def analyze_earn_audit(
    earn_csv: Path,
    *,
    days: int = 90,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """解析 logs/earn_audit.csv，统计申购/赎回/跨币搬运及告警/脱锚拦截。"""
    exists, rows = _read_csv_rows(earn_csv)
    if not exists:
        return {"available": False, "path": str(earn_csv)}

    cutoff = _now_utc(now) - timedelta(days=days)

    subscribe_count = 0
    subscribe_usd = 0.0
    redeem_count = 0
    redeem_usd = 0.0
    swap_count = 0
    swap_usd = 0.0
    alert_block_count = 0
    depeg_block_count = 0

    for row in rows:
        ts = _parse_bj_or_et_ts(row.get("time_bj", ""), row.get("time_et", ""))
        if ts is not None and ts < cutoff:
            continue

        mode = (row.get("mode") or "").strip().upper()
        if "DRY_RUN" in mode:
            continue

        action = (row.get("action") or "").strip().upper()
        status = (row.get("status") or "").strip().upper()
        detail = (row.get("detail") or "").strip()
        detail_low = detail.lower()
        amt = _parse_float(row.get("amount_usd")) or 0.0

        is_depeg = ("DEPEG" in action) or ("DEPEG" in status) or ("脱锚" in detail) or ("depeg" in detail_low)
        is_alert_or_block = (
            is_depeg
            or status in {"BLOCKED", "WARNING", "ERROR", "FAILED", "REJECTED"}
            or action in {"ERROR", "ALERT", "GUARDRAIL_DEPEG"}
            or "BLOCK" in action
            or any(k in detail for k in ("拒买", "拒割肉", "拒换", "拦截", "告警"))
        )

        if is_alert_or_block:
            alert_block_count += 1
            if is_depeg:
                depeg_block_count += 1
            continue

        ok_status = status in {"OK", "FILLED", "PARTIAL", "PARTIALLY_FILLED"}
        if not ok_status:
            continue

        if "SUBSCRIBE" in action:
            subscribe_count += 1
            subscribe_usd += amt
        elif "REDEEM" in action:
            redeem_count += 1
            redeem_usd += amt
        elif action.startswith("SPOT_") or "SWAP" in action or "MOVE" in action or "REBALANCE" in action:
            swap_count += 1
            swap_usd += amt

    return {
        "available": True,
        "path": str(earn_csv),
        "subscribe_count": subscribe_count,
        "subscribe_usd": round(subscribe_usd, 2),
        "redeem_count": redeem_count,
        "redeem_usd": round(redeem_usd, 2),
        "swap_count": swap_count,
        "swap_usd": round(swap_usd, 2),
        "alert_block_count": alert_block_count,
        "depeg_block_count": depeg_block_count,
    }


def record_oos_snapshot(
    ledger_csv: Path,
    *,
    equity_usd: float,
    us_equity_usd: Optional[float] = None,
    crypto_equity_usd: Optional[float] = None,
    earn_usd: Optional[float] = None,
    benchmark_nav: Optional[float] = None,
    date_bj: Optional[str] = None,
    note: str = "",
    now: Optional[datetime] = None,
) -> Dict[str, str]:
    """按北京时间日期去重写入/更新 logs/oos_ledger.csv（原子落盘）。"""
    if equity_usd <= 0:
        raise ValueError("equity_usd 必须大于 0")

    now_bj = _now_utc(now).astimezone(LOCAL_TZ)
    target_date = (date_bj or now_bj.strftime("%Y-%m-%d")).strip()
    try:
        datetime.strptime(target_date, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(f"无效日期格式 '{target_date}'，应为 YYYY-MM-DD") from exc

    def _fmt_opt(v: Optional[float], decimals: int = 2) -> str:
        return "" if v is None else f"{v:.{decimals}f}"

    new_row: Dict[str, str] = {
        "date_bj": target_date,
        "equity_usd": f"{equity_usd:.2f}",
        "us_equity_usd": _fmt_opt(us_equity_usd, 2),
        "crypto_equity_usd": _fmt_opt(crypto_equity_usd, 2),
        "earn_usd": _fmt_opt(earn_usd, 2),
        "benchmark_nav": _fmt_opt(benchmark_nav, 4),
        "note": (note or "").strip(),
        "recorded_at_bj": now_bj.strftime("%Y-%m-%d %H:%M:%S"),
    }

    _, existing_rows = _read_csv_rows(ledger_csv)
    by_date: Dict[str, Dict[str, str]] = {}
    for r in existing_rows:
        d = (r.get("date_bj") or "").strip()
        if d:
            by_date[d] = {h: r.get(h, "") for h in OOS_LEDGER_HEADERS}
    by_date[target_date] = new_row

    ordered_rows = [by_date[d] for d in sorted(by_date.keys())]
    ledger_csv.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = ledger_csv.with_suffix(ledger_csv.suffix + ".tmp")
    with open(tmp_path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=OOS_LEDGER_HEADERS)
        writer.writeheader()
        writer.writerows(ordered_rows)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, ledger_csv)
    return new_row


def analyze_oos_ledger(ledger_csv: Path) -> Dict[str, Any]:
    """解析 logs/oos_ledger.csv，计算样本外累计收益、最大回撤与对基准超额。"""
    exists, rows = _read_csv_rows(ledger_csv)
    if not exists:
        return {"available": False, "path": str(ledger_csv), "snapshot_count": 0}

    parsed: List[Dict[str, Any]] = []
    for r in rows:
        d = (r.get("date_bj") or "").strip()
        eq = _parse_float(r.get("equity_usd"))
        if not d or eq is None or eq <= 0:
            continue
        parsed.append(
            {
                "date_bj": d,
                "equity_usd": eq,
                "us_equity_usd": _parse_float(r.get("us_equity_usd")),
                "crypto_equity_usd": _parse_float(r.get("crypto_equity_usd")),
                "earn_usd": _parse_float(r.get("earn_usd")),
                "benchmark_nav": _parse_float(r.get("benchmark_nav")),
            }
        )

    parsed.sort(key=lambda x: x["date_bj"])
    if not parsed:
        return {"available": True, "path": str(ledger_csv), "snapshot_count": 0}

    start = parsed[0]
    end = parsed[-1]
    cum_ret = (end["equity_usd"] / start["equity_usd"]) - 1.0 if len(parsed) >= 2 else 0.0

    peak = parsed[0]["equity_usd"]
    max_dd = 0.0
    for item in parsed:
        eq = item["equity_usd"]
        if eq > peak:
            peak = eq
        dd = (eq / peak) - 1.0
        if dd < max_dd:
            max_dd = dd

    bench_rows = [p for p in parsed if p["benchmark_nav"] is not None and p["benchmark_nav"] > 0]
    benchmark_return: Optional[float] = None
    excess_return: Optional[float] = None
    if len(bench_rows) >= 2:
        b_start, b_end = bench_rows[0], bench_rows[-1]
        benchmark_return = (b_end["benchmark_nav"] / b_start["benchmark_nav"]) - 1.0
        port_span_ret = (b_end["equity_usd"] / b_start["equity_usd"]) - 1.0
        excess_return = port_span_ret - benchmark_return

    return {
        "available": True,
        "path": str(ledger_csv),
        "snapshot_count": len(parsed),
        "start_date": start["date_bj"],
        "end_date": end["date_bj"],
        "start_equity_usd": round(start["equity_usd"], 2),
        "end_equity_usd": round(end["equity_usd"], 2),
        "cumulative_return": cum_ret,
        "max_drawdown": max_dd,
        "benchmark_return": benchmark_return,
        "excess_return": excess_return,
    }


def build_audit_report(
    base_dir: Path = LIVE_DIR,
    *,
    days: int = 90,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """汇总 4 个只读审计模块结果。"""
    base = Path(base_dir)
    now_utc = _now_utc(now)
    return {
        "generated_at_bj": now_utc.astimezone(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "days": days,
        "base_dir": str(base),
        "us_equity": analyze_us_execution(
            base / "logs" / "execution_audit.csv",
            base / "pending_plan.json",
            days=days,
            now=now_utc,
        ),
        "crypto_4h": analyze_crypto_execution(
            base / "crypto-4h-satellite" / "logs" / "execution_audit.csv",
            base / "crypto-4h-satellite" / "logs" / "skim_audit.csv",
            days=days,
            now=now_utc,
        ),
        "earn": analyze_earn_audit(
            base / "logs" / "earn_audit.csv",
            days=days,
            now=now_utc,
        ),
        "oos_ledger": analyze_oos_ledger(
            base / "logs" / "oos_ledger.csv",
        ),
    }


def _fmt_pct(val: Optional[float], signed: bool = False) -> str:
    if val is None:
        return "N/A"
    return f"{val:+.2%}" if signed else f"{val:.3%}"


def _format_sections(report: Dict[str, Any]) -> List[str]:
    days = report["days"]
    us = report["us_equity"]
    cr = report["crypto_4h"]
    ea = report["earn"]
    oos = report["oos_ledger"]

    sections: List[str] = [
        f"**🕒 复盘时间**：{report['generated_at_bj']}（北京时间）｜ **统计窗口**：近 {days} 天"
    ]

    # 1. 美股实盘
    if not us["available"]:
        sections.append("**1. 美股主仓执行归因**：未找到 `logs/execution_audit.csv`（尚无实盘日志）")
    else:
        lines = [
            "**1. 美股主仓执行归因（execute:LIVE）**",
            f"• 实盘成交：{us['fill_count']} 笔（总额 ${us['total_notional_usd']:,.2f}，零成交 {us['zero_fill_count']} 笔）",
            f"• 盘口点差：平均 {_fmt_pct(us['avg_spread_pct'])} ｜ 最大 {_fmt_pct(us['max_spread_pct'])}",
            f"• 护栏拦截：{us['guardrail_blocked_count']} 次"
            + (
                "（" + ", ".join(f"{k}={v}" for k, v in sorted(us["guardrail_breakdown"].items())) + "）"
                if us["guardrail_breakdown"]
                else ""
            ),
            f"• 宽点差止损放行（GUARDRAIL_SPREAD_EXIT_ALLOW）：{us['wide_spread_exit_allow_count']} 次",
        ]
        if us["slippage_sample_count"] > 0:
            bt = us["backtest_slippage_assumption_pct"]
            avg_s = us["avg_signed_slippage_pct"]
            verdict = "优于回测假设" if avg_s <= bt else "高于回测假设"
            lines.append(
                f"• 参考价滑点（{us['slippage_sample_count']} 笔匹配）：平均方向滑点 {avg_s:+.3%}"
                f" ｜ 平均绝对偏离 {us['avg_abs_deviation_pct']:.3%}（回测假设 {bt:.2%}，{verdict}）"
            )
        else:
            lines.append(
                f"• 参考价滑点：无同日参考价匹配（回测假设 {us['backtest_slippage_assumption_pct']:.2%}）"
            )
        sections.append("\n".join(lines))

    # 2. Crypto 4H 卫星
    if not cr["available"]:
        sections.append("**2. Crypto 4H 卫星归因**：未找到 `crypto-4h-satellite/logs/` 审计日志")
    else:
        st = cr["status_counts"]
        ex = cr["exit_reason_counts"]
        lines = [
            "**2. Crypto 4H 卫星执行归因（LIVE）**",
            f"• 实盘成交：{cr['live_fill_count']} 笔（成交额 ${cr['live_quote_volume_usd']:,.2f}）",
            f"• 状态分布：FILLED={st.get('FILLED', 0)} ｜ EXPIRED={st.get('EXPIRED', 0)}"
            f" ｜ BLOCKED={st.get('BLOCKED', 0)} ｜ WARNING={st.get('WARNING', 0)}",
            "• 离场原因："
            + " ｜ ".join(f"{k}={ex.get(k, 0)}" for k in CRYPTO_EXIT_REASONS),
            f"• 自动抽水：窗口内 {cr['window_skim_count']} 次（${cr['window_skim_usd']:,.2f}）"
            f" ｜ 累计抽水 ${cr['cumulative_skim_usd']:,.2f}",
        ]
        sections.append("\n".join(lines))

    # 3. 稳定币活期优化
    if not ea["available"]:
        sections.append("**3. 稳定币活期优化审计**：未找到 `logs/earn_audit.csv`")
    else:
        lines = [
            "**3. 稳定币活期优化审计**",
            f"• 活期申购：{ea['subscribe_count']} 次（${ea['subscribe_usd']:,.2f}）"
            f" ｜ 活期赎回：{ea['redeem_count']} 次（${ea['redeem_usd']:,.2f}）",
            f"• 跨币搬运：{ea['swap_count']} 次（${ea['swap_usd']:,.2f}）"
            f" ｜ 告警/脱锚拦截：{ea['alert_block_count']} 次（其中脱锚 {ea['depeg_block_count']} 次）",
        ]
        sections.append("\n".join(lines))

    # 4. 样本外净值账本
    if not oos["available"] or oos["snapshot_count"] == 0:
        sections.append(
            "**4. 样本外净值账本（OOS Ledger）**：尚无净值快照。"
            "可使用 `python3 audit_report.py --record-snapshot --equity <USD>` 记录首笔样本外净值。"
        )
    else:
        lines = [
            "**4. 样本外净值账本（OOS Ledger）**",
            f"• 记录区间：{oos['start_date']} ~ {oos['end_date']}（共 {oos['snapshot_count']} 笔快照）",
            f"• 总净值：${oos['start_equity_usd']:,.2f} → ${oos['end_equity_usd']:,.2f}"
            f" ｜ 累计收益 {oos['cumulative_return']:+.2%} ｜ 最大回撤 {oos['max_drawdown']:.2%}",
        ]
        if oos["benchmark_return"] is not None and oos["excess_return"] is not None:
            lines.append(
                f"• 基准对比：基准收益 {oos['benchmark_return']:+.2%} ｜ 超额收益 {oos['excess_return']:+.2%}"
            )
        else:
            lines.append("• 基准对比：暂未提供足够 `--benchmark-nav` 快照（需至少 2 笔）")
        sections.append("\n".join(lines))

    return sections


def format_terminal_report(report: Dict[str, Any]) -> str:
    header = "=" * 72
    title = f"实盘复盘与样本外账本报告（近 {report['days']} 天 · 纯只读）"
    sections = _format_sections(report)
    plain_sections = [s.replace("**", "") for s in sections]
    return "\n".join([header, title, header, "", "\n\n".join(plain_sections), "", header])


def format_feishu_report(report: Dict[str, Any]) -> Tuple[str, str]:
    title = f"📊 实盘复盘与样本外账本（近 {report['days']} 天）"
    body = "\n---\n".join(_format_sections(report))
    return title, body


def _build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="纯只读实盘复盘与样本外净值账本工具（绝不触碰下单或资金接口）",
    )
    p.add_argument("--days", type=int, default=90, help="审计日志回看天数（默认 90）")
    p.add_argument("--notify", action="store_true", help="推送飞书复盘卡片（需 .env 配置 WEBHOOK_URL）")
    p.add_argument("--base-dir", type=Path, default=LIVE_DIR, help="系统根目录（默认当前项目目录）")

    snap = p.add_argument_group("样本外净值快照记录（仅追加到 logs/oos_ledger.csv）")
    snap.add_argument("--record-snapshot", action="store_true", help="追加/更新一条样本外净值快照")
    snap.add_argument("--equity", type=float, default=None, help="账户总净值 USD（--record-snapshot 必填）")
    snap.add_argument("--us-equity", type=float, default=None, help="美股主仓净值 USD（可选）")
    snap.add_argument("--crypto-equity", type=float, default=None, help="Crypto 4H 卫星净值 USD（可选）")
    snap.add_argument("--earn-usd", type=float, default=None, help="稳定币活期余额 USD（可选）")
    snap.add_argument("--benchmark-nav", type=float, default=None, help="基准净值，如 SPY 收盘价（可选）")
    snap.add_argument("--date", type=str, default=None, help="快照日期 YYYY-MM-DD（默认今日北京时间）")
    snap.add_argument("--note", type=str, default="", help="快照备注（可选）")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    if args.days <= 0:
        parser.error("--days 必须为正整数")

    base_dir = Path(args.base_dir)

    if args.record_snapshot:
        if args.equity is None or args.equity <= 0:
            parser.error("--record-snapshot 必须配合正数 --equity <USD> 使用")
        ledger_path = base_dir / "logs" / "oos_ledger.csv"
        saved = record_oos_snapshot(
            ledger_path,
            equity_usd=args.equity,
            us_equity_usd=args.us_equity,
            crypto_equity_usd=args.crypto_equity,
            earn_usd=args.earn_usd,
            benchmark_nav=args.benchmark_nav,
            date_bj=args.date,
            note=args.note,
        )
        print(f"✅ 已记录样本外快照：{saved['date_bj']} equity=${saved['equity_usd']} -> {ledger_path}")

    report = build_audit_report(base_dir=base_dir, days=args.days)
    print(format_terminal_report(report))

    if args.notify:
        _load_dotenv_file(base_dir / ".env")
        try:
            rt = load_runtime_settings()
            webhook_url = rt.webhook_url
            proxies = rt.proxies
            mentions = rt.webhook_mentions
            mention_level = rt.webhook_mention_level
        except Exception:
            webhook_url = os.environ.get("WEBHOOK_URL", "").strip()
            proxy = os.environ.get("PROXY_URL", "").strip()
            proxies = {"http": proxy, "https": proxy} if proxy else None
            mentions = ()
            mention_level = "none"

        if not webhook_url:
            print("⚠️  未配置 WEBHOOK_URL，跳过飞书卡片推送。")
        else:
            title, body = format_feishu_report(report)
            ok = send_webhook(
                webhook_url,
                title,
                body,
                proxies=proxies,
                template="blue",
                mentions=mentions,
                mention_level=mention_level,
            )
            print("📨 飞书复盘卡片已推送。" if ok else "⚠️  飞书复盘卡片推送失败。")

    return 0


if __name__ == "__main__":
    sys.exit(main())
