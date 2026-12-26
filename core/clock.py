"""Single source of truth for IST time, US DST detection, session windows, EIA
schedules,
and Upstox token expiry.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Optional, Tuple
from zoneinfo import ZoneInfo

from core import config as cfg

IST = timezone(timedelta(hours=5, minutes=30))
_US_EASTERN = ZoneInfo("America/New_York")


def now_ist() -> datetime:
    """Current timezone-aware IST datetime."""
    return datetime.now(IST)


def today_ist() -> date:
    """Current calendar date in IST (never host OS local timezone)."""
    return now_ist().date()


def to_ist(dt: Optional[datetime] = None) -> datetime:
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


def is_us_dst(dt: datetime) -> bool:
    """Return True when US Eastern Daylight Time (summer) is active."""
    aware = to_ist(dt)
    ny = aware.astimezone(_US_EASTERN)
    return bool(ny.dst() and ny.dst() != timedelta(0))


def mcx_close_hhmm(now: Optional[datetime] = None) -> int:
    """DST-aware MCX market close HHMM in IST (23:30 US summer, 23:55 US winter)."""
    dt = to_ist(now)
    return 2330 if is_us_dst(dt) else 2355


def is_exchange_market_open(
    exchange: str, now: Optional[datetime] = None, *, is_holiday: bool = False
) -> bool:
    """Returns True when the specified exchange ('MCX_FO' or 'NSE_FO'/'NSE_EQ') is
    within Dec 2026 regular trading hours in IST (and not a weekend/holiday).
    SEBI CAS 2.0 (eff. Dec 7, 2026): NSE F&O trades 09:15-15:45 IST; MCX trades
    09:00-23:30 IST (US summer) / 09:00-23:55 IST (US winter).
    """
    if is_holiday:
        return False
    dt = to_ist(now)
    if dt.weekday() >= 5:
        return False
    hm = hhmm(dt)
    if str(exchange or "").upper() == "MCX_FO":
        return 900 <= hm <= mcx_close_hhmm(dt)
    return 915 <= hm <= 1545


def mcx_shutdown_hhmm(now: Optional[datetime] = None) -> int:
    """DST-aware MCX nightly EOD summary / standby cutoff HHMM in IST."""
    dt = to_ist(now)
    return (
        cfg.AUTO_SHUTDOWN_HHMM_SUMMER
        if is_us_dst(dt)
        else cfg.AUTO_SHUTDOWN_HHMM_WINTER
    )


def mcx_eod_flatten_hhmm(
    now: Optional[datetime] = None, profile_key: str = "CRUDEOIL"
) -> int:
    """DST-aware MCX EOD flatten HHMM read directly from AssetProfile (SSOT)."""
    dt = to_ist(now)
    prof = cfg.PROFILES.get(profile_key) or cfg.PROFILES["CRUDEOIL"]
    return (
        prof.eod_flatten_hhmm_summer if is_us_dst(dt) else prof.eod_flatten_hhmm_winter
    )


def should_auto_shutdown(now: Optional[datetime] = None) -> bool:
    """Returns True when AUTO_SHUTDOWN_ENABLED and current IST time has passed MCX
    closing
    window.
    """
    if not cfg.AUTO_SHUTDOWN_ENABLED:
        return False
    dt = to_ist(now)
    return hhmm(dt) >= mcx_shutdown_hhmm(dt)


def effective_entry_window(profile: cfg.AssetProfile, now: datetime) -> Tuple[int, int]:
    """Return DST-aware (entry_start_hhmm, entry_end_hhmm) in IST.

    NSE stocks stay fixed year-round. MCX energy lanes shift +30m/+60m in US winter
    when configured for evening-only starts, and shift entry_end to winter cutoff.
    """
    now = to_ist(now)
    start_hm = profile.entry_start_hhmm
    end_hm = profile.entry_end_hhmm
    if profile.exchange != "MCX_FO":
        return start_hm, end_hm
    if not is_us_dst(now):
        if profile.lane == "MCX_CRUDE":
            if start_hm >= 1700:
                start_hm = cfg.MCX_WINTER_ENTRY_START_CRUDE
            end_hm = cfg.MCX_WINTER_ENTRY_END_CRUDE
        elif profile.lane == "MCX_NATGAS":
            if start_hm >= 1700:
                start_hm = cfg.MCX_WINTER_ENTRY_START_NATGAS
            end_hm = cfg.MCX_WINTER_ENTRY_END_NATGAS
    return start_hm, end_hm


def is_eia_blackout(symbol: str, now: datetime) -> bool:
    """Block MCX entries around weekly US EIA Crude (Wed) & Natural Gas (Thu) releases.
    """
    now = to_ist(now)
    sym = symbol.upper()
    hm = hhmm(now)
    summer = is_us_dst(now)
    if sym.startswith("CRUDE") and now.weekday() == 2:
        lo, hi = (
            cfg.EIA_CRUDE_BLACKOUT_SUMMER if summer else cfg.EIA_CRUDE_BLACKOUT_WINTER
        )
        return lo <= hm <= hi
    if sym.startswith("NATGAS") and now.weekday() == 3:
        lo, hi = (
            cfg.EIA_NATGAS_BLACKOUT_SUMMER if summer else cfg.EIA_NATGAS_BLACKOUT_WINTER
        )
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
    CRUDEOIL (Wed) and NATGASMINI (Thu).
    """
    if active_rung >= 1 or profit_locked:
        return False
    now = to_ist(now)
    sym = symbol.upper()
    hm = hhmm(now)
    summer = is_us_dst(now)
    if sym.startswith("CRUDE") and now.weekday() == 2:
        lo, hi = (
            cfg.EIA_CRUDE_FLATTEN_SUMMER if summer else cfg.EIA_CRUDE_FLATTEN_WINTER
        )
        return lo <= hm <= hi
    if sym.startswith("NATGAS") and now.weekday() == 3:
        lo, hi = (
            cfg.EIA_NATGAS_FLATTEN_SUMMER if summer else cfg.EIA_NATGAS_FLATTEN_WINTER
        )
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


def next_token_expiry_ist(now: Optional[datetime] = None) -> datetime:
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


def seconds_until_token_expiry(now: Optional[datetime] = None) -> int:
    """Seconds remaining until the next daily 03:30 AM IST Upstox token expiry."""
    dt = to_ist(now)
    return max(0, int((next_token_expiry_ist(dt) - dt).total_seconds()))
