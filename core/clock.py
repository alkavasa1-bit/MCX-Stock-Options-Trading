"""Single source of truth for IST time, US DST detection, session windows, EIA
schedules,
and Upstox token expiry.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo

from core import config as cfg

log = logging.getLogger("expansion.clock")
IST = timezone(timedelta(hours=5, minutes=30))
_US_EASTERN = ZoneInfo("America/New_York")


def now_ist() -> datetime:
    """Current timezone-aware IST datetime."""
    return datetime.now(IST)


def today_ist() -> date:
    """Current calendar date in IST (never host OS local timezone)."""
    return now_ist().date()


def to_ist(dt: datetime | None = None) -> datetime:
    """Normalize a datetime to IST (treating naive datetimes as IST)."""
    if dt is None:
        return now_ist()
    if dt.tzinfo is None:
        return dt.replace(tzinfo=IST)
    return dt.astimezone(IST)


def hhmm(dt: datetime) -> int:
    """Return HHMM integer (e.g. 930, 1525, 2335) normalized to IST."""
    dt = to_ist(dt)
    return dt.hour * 100 + dt.minute


def _add_hhmm_minutes(hm: int, delta_min: int) -> int:
    total = (hm // 100) * 60 + (hm % 100) + delta_min
    total = max(0, min(23 * 60 + 59, total))
    return (total // 60) * 100 + (total % 60)


def is_us_dst(dt: datetime) -> bool:
    """Return True when US Eastern Daylight Time (summer) is active."""
    aware = to_ist(dt)
    ny = aware.astimezone(_US_EASTERN)
    return bool(ny.dst() and ny.dst() != timedelta(0))


def mcx_close_hhmm(now: datetime | None = None) -> int:
    """DST-aware MCX market close HHMM in IST (23:30 US summer, 23:55 US winter)."""
    dt = to_ist(now)
    return 2330 if is_us_dst(dt) else 2355


_BROKER_EXCHANGE_TO_SEG: dict[str, str] = {
    "MCX": "MCX_FO",
    "NSE": "NSE_EQ",
    "NFO": "NSE_FO",
}


def parse_broker_market_timings(
    timings_payload: Any, target_date: date | None = None
) -> dict[str, tuple[int, int]]:
    """Parses live Upstox `GET /v2/market/timings/{date}` payload into
    `{exchange_seg: (start_hhmm, end_hhmm)}` IST tuples for MCX_FO, NSE_EQ, and NSE_FO.
    """
    rows = (
        timings_payload.get("data", [])
        if isinstance(timings_payload, dict)
        else timings_payload
    )
    if not isinstance(rows, list):
        return {}
    out: dict[str, tuple[int, int]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        seg = _BROKER_EXCHANGE_TO_SEG.get(str(row.get("exchange") or "").upper())
        if not seg:
            continue
        raw_s, raw_e = row.get("start_time"), row.get("end_time")
        if raw_s is None or raw_e is None:
            continue
        try:
            s_val, e_val = float(raw_s), float(raw_e)
            s_dt = datetime.fromtimestamp(s_val / 1000.0 if s_val > 1e11 else s_val, IST)
            e_dt = datetime.fromtimestamp(e_val / 1000.0 if e_val > 1e11 else e_val, IST)
        except (TypeError, ValueError, OSError) as exc:
            log.debug("Skipping malformed Upstox market timing row %r: %s", row, exc)
            continue
        if target_date is not None and s_dt.date() != target_date:
            continue
        s_hm, e_hm = hhmm(s_dt), hhmm(e_dt)
        if 0 <= s_hm < e_hm <= 2359:
            out[seg] = (s_hm, e_hm)
    return out


def is_exchange_market_open(
    exchange: str,
    now: datetime | None = None,
    *,
    is_holiday: bool = False,
    session_window: tuple[int, int] | None = None,
) -> bool:
    """Returns True when the specified exchange ('MCX_FO', 'NSE_EQ', or 'NSE_FO') is
    within Dec 2026 regular trading hours in IST (and not a weekend/holiday).
    SEBI CAS 2.0 (eff. Dec 7, 2026): NSE_EQ cash closes strictly at 15:30 IST (CAS
    15:30-15:40 excluded via `< 1530`), NSE_FO trades 09:15-15:45 IST; MCX trades
    09:00-23:30 IST (US summer) / 09:00-23:55 IST (US winter), or `session_window`
    on partial-session holiday dates.
    """
    if is_holiday:
        return False
    dt = to_ist(now)
    if dt.weekday() >= 5:
        return False
    hm = hhmm(dt)
    ex = str(exchange or "").upper()
    if session_window is not None:
        s_hm, e_hm = int(session_window[0]), int(session_window[1])
        if ex == "NSE_EQ":
            return s_hm <= hm < e_hm
        return s_hm <= hm <= e_hm
    if ex == "MCX_FO":
        return 900 <= hm <= mcx_close_hhmm(dt)
    if ex == "NSE_EQ":
        return 915 <= hm < 1530
    return 915 <= hm <= 1545


def mcx_shutdown_hhmm(now: datetime | None = None) -> int:
    """DST-aware MCX nightly EOD summary / standby cutoff HHMM in IST."""
    dt = to_ist(now)
    return (
        cfg.AUTO_SHUTDOWN_HHMM_SUMMER
        if is_us_dst(dt)
        else cfg.AUTO_SHUTDOWN_HHMM_WINTER
    )


def mcx_eod_flatten_hhmm(
    now: datetime | None = None, profile_key: str = "CRUDEOIL", symbol: str = ""
) -> int:
    """DST-aware MCX EOD flatten HHMM read directly from AssetProfile (SSOT)."""
    dt = to_ist(now)
    fb_key = profile_key if profile_key in cfg.PROFILES else "CRUDEOIL"
    prof = cfg.get_symbol_profile(symbol or fb_key, fb_key)
    return (
        prof.eod_flatten_hhmm_summer if is_us_dst(dt) else prof.eod_flatten_hhmm_winter
    )


def should_auto_shutdown(now: datetime | None = None) -> bool:
    """Returns True when AUTO_SHUTDOWN_ENABLED and current IST time has passed MCX
    closing
    window.
    """
    if not cfg.AUTO_SHUTDOWN_ENABLED:
        return False
    dt = to_ist(now)
    return hhmm(dt) >= mcx_shutdown_hhmm(dt)


def effective_entry_window(
    profile: cfg.AssetProfile, now: datetime, symbol: str | None = None
) -> tuple[int, int]:
    """Return DST-aware (entry_start_hhmm, entry_end_hhmm) in IST.

    Per-symbol overrides in SYMBOL_ENTRY_WINDOWS take precedence when specified.
    MCX energy lanes shift entry_end to winter cutoff during US EST.
    """
    now = to_ist(now)
    sym_u = str(symbol or "").upper()
    sym_win = (getattr(cfg, "SYMBOL_ENTRY_WINDOWS", {}) or {}).get(sym_u)
    if sym_win is not None and len(sym_win) == 2:
        return int(sym_win[0]), int(sym_win[1])
    start_hm = profile.entry_start_hhmm
    end_hm = profile.entry_end_hhmm
    if profile.exchange != "MCX_FO":
        return start_hm, end_hm
    if not is_us_dst(now):
        if profile.lane == "MCX_CRUDE":
            end_hm = cfg.MCX_WINTER_ENTRY_END_CRUDE
        elif profile.lane == "MCX_NATGAS":
            end_hm = cfg.MCX_WINTER_ENTRY_END_NATGAS
    return start_hm, end_hm


def _observed_us_holiday(d: date) -> date:
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def _nth_weekday_of_month(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


def _last_weekday_of_month(year: int, month: int, weekday: int) -> date:
    nxt = date(year + (1 if month == 12 else 0), 1 if month == 12 else month + 1, 1)
    last = nxt - timedelta(days=1)
    offset = (last.weekday() - weekday) % 7
    return last - timedelta(days=offset)


@lru_cache(maxsize=16)
def _us_federal_holidays(year: int) -> set[date]:
    """US Federal holidays that shift EIA Weekly Petroleum / Natural Gas releases."""
    hols: set[date] = {
        _observed_us_holiday(date(year, 1, 1)),         # New Year's Day
        _nth_weekday_of_month(year, 1, 0, 3),           # MLK Day (3rd Mon Jan)
        _nth_weekday_of_month(year, 2, 0, 3),           # Presidents' Day (3rd Mon Feb)
        _last_weekday_of_month(year, 5, 0),             # Memorial Day (last Mon May)
        _observed_us_holiday(date(year, 6, 19)),        # Juneteenth
        _observed_us_holiday(date(year, 7, 4)),         # Independence Day
        _nth_weekday_of_month(year, 9, 0, 1),           # Labor Day (1st Mon Sep)
        _nth_weekday_of_month(year, 11, 3, 4),          # Thanksgiving (4th Thu Nov)
        _observed_us_holiday(date(year, 12, 25)),       # Christmas Day
    }
    # Include observed Jan 1 of next year if it falls on Dec 31 of `year`
    next_nyd = _observed_us_holiday(date(year + 1, 1, 1))
    if next_nyd.year == year:
        hols.add(next_nyd)
    return hols


def _eia_crude_release_info(d: date) -> tuple[int, bool]:
    """Returns (release_weekday, shifted_to_thursday) for EIA Weekly Petroleum Status.
    Normally Wednesday (2) at 10:30 ET; shifts to Thursday (3) at 11:00 ET (+30m) when
    any US federal holiday falls on Monday, Tuesday, or Wednesday of that week.
    """
    week_mon = d - timedelta(days=d.weekday())
    hols = _us_federal_holidays(week_mon.year) | _us_federal_holidays(
        (week_mon + timedelta(days=6)).year
    )
    if any((week_mon + timedelta(days=offset)) in hols for offset in (0, 1, 2)):
        return 3, True
    return 2, False


def _eia_natgas_release_weekday(d: date) -> int:
    """Returns release weekday for EIA Weekly Natural Gas Storage.
    Normally Thursday (3) at 10:30 ET; shifts to Wednesday (2) at 12:00 ET on US
    Thanksgiving week (4th Thursday of November).
    """
    week_mon = d - timedelta(days=d.weekday())
    week_thu = week_mon + timedelta(days=3)
    thanksgiving = _nth_weekday_of_month(week_thu.year, 11, 3, 4)
    if week_thu == thanksgiving:
        return 2
    return 3


def is_eia_blackout(symbol: str, now: datetime) -> bool:
    """Block MCX entries around weekly US EIA Crude & Natural Gas releases (US-holiday
    shift aware).
    """
    now = to_ist(now)
    sym = symbol.upper()
    hm = hhmm(now)
    summer = is_us_dst(now)
    if sym.startswith("CRUDE"):
        rel_wd, shifted = _eia_crude_release_info(now.date())
        if now.weekday() != rel_wd:
            return False
        lo, hi = (
            cfg.EIA_CRUDE_BLACKOUT_SUMMER if summer else cfg.EIA_CRUDE_BLACKOUT_WINTER
        )
        if shifted:
            # Holiday-shifted EIA Petroleum releases at 11:00 ET (+30m vs 10:30 ET)
            lo, hi = _add_hhmm_minutes(lo, 30), _add_hhmm_minutes(hi, 30)
        return lo <= hm <= hi
    if sym.startswith("NATGAS"):
        rel_wd = _eia_natgas_release_weekday(now.date())
        if now.weekday() != rel_wd:
            return False
        lo, hi = (
            cfg.EIA_NATGAS_BLACKOUT_SUMMER if summer else cfg.EIA_NATGAS_BLACKOUT_WINTER
        )
        if rel_wd == 2:
            # Thanksgiving-week EIA Natural Gas releases Wed 12:00 ET (+90m vs Thu 10:30 ET)
            lo, hi = _add_hhmm_minutes(lo, 90), _add_hhmm_minutes(hi, 90)
        return lo <= hm <= hi
    return False


def is_eia_flatten_window(
    symbol: str,
    now: datetime,
    *,
    active_rung: int = 0,
    profit_locked: bool = False,
) -> bool:
    """Return True during the weekly EIA pre-release flatten window for unlocked
    CRUDEOIL and NATGASMINI (US-holiday shift aware).
    """
    if active_rung >= 1 or profit_locked:
        return False
    now = to_ist(now)
    sym = symbol.upper()
    hm = hhmm(now)
    summer = is_us_dst(now)
    if sym.startswith("CRUDE"):
        rel_wd, shifted = _eia_crude_release_info(now.date())
        if now.weekday() != rel_wd:
            return False
        lo, hi = (
            cfg.EIA_CRUDE_FLATTEN_SUMMER if summer else cfg.EIA_CRUDE_FLATTEN_WINTER
        )
        if shifted:
            lo, hi = _add_hhmm_minutes(lo, 30), _add_hhmm_minutes(hi, 30)
        return lo <= hm <= hi
    if sym.startswith("NATGAS"):
        rel_wd = _eia_natgas_release_weekday(now.date())
        if now.weekday() != rel_wd:
            return False
        lo, hi = (
            cfg.EIA_NATGAS_FLATTEN_SUMMER if summer else cfg.EIA_NATGAS_FLATTEN_WINTER
        )
        if rel_wd == 2:
            # Thanksgiving-week EIA Natural Gas releases Wed 12:00 ET (+90m vs Thu 10:30 ET)
            lo, hi = _add_hhmm_minutes(lo, 90), _add_hhmm_minutes(hi, 90)
        return lo <= hm <= hi
    return False


def classify_session_bucket(exchange: str, dt: datetime) -> str:
    """Label intraday session regimes for analytics & Shadow Lab expectancy tracking."""
    dt = to_ist(dt)
    hm = hhmm(dt)
    if exchange == "MCX_FO":
        us_open = (
            cfg.MCX_ASIA_RANGE_END_HHMM_SUMMER
            if is_us_dst(dt)
            else cfg.MCX_ASIA_RANGE_END_HHMM_WINTER
        )
        if hm < 1330:
            return "ASIA"
        if hm < us_open:
            return "EUROPE"
        return "US"
    if hm < 1030:
        return "OPEN_DRIVE"
    if hm < 1300:
        return "MIDDAY"
    if hm < 1415:
        return "POST_LUNCH"
    return "POWER_HOUR"


def next_token_expiry_ist(now: datetime | None = None) -> datetime:
    """Return the next daily Upstox 03:30 AM IST token expiry timestamp."""
    dt = to_ist(now)
    expiry = dt.replace(
        hour=int(cfg.FEED_TOKEN_EXPIRY_HOUR_IST),
        minute=int(cfg.FEED_TOKEN_EXPIRY_MINUTE_IST),
        second=0,
        microsecond=0,
    )
    if dt >= expiry:
        expiry = expiry + timedelta(days=1)
    return expiry


def seconds_until_token_expiry(now: datetime | None = None) -> int:
    """Seconds remaining until the next daily 03:30 AM IST Upstox token expiry."""
    dt = to_ist(now)
    return max(0, int((next_token_expiry_ist(dt) - dt).total_seconds()))
