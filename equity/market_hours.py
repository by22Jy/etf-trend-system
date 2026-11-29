"""NYSE holidays, execution sessions and stop-loss cooldown dates."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Optional, Tuple

import pandas as pd

from common.store import ET_TZ, LOCAL_TZ
from settings import COOLDOWN_DAYS, RTH_END_HHMM, RTH_START_HHMM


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


def get_nyse_holidays(year: int) -> set[date]:
    """完整覆盖 NYSE 全部 10 个法定休市日（含 Good Friday，严格遵守元旦落周六不补休规则）。"""
    y = year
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
    return holidays


def is_nyse_holiday(d: date) -> bool:
    return d in get_nyse_holidays(d.year)

def is_nyse_trading_day(d: date) -> bool:
    return d.weekday() < 5 and not is_nyse_holiday(d)


def check_us_rth_session(now_et: datetime, allow_tuesday_resume: bool = False) -> Tuple[bool, str]:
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


check_rth_window = check_us_rth_session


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
        if is_nyse_trading_day(cur):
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
