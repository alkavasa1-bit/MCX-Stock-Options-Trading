"""Upstox BOD JSON instrument resolver, per-exchange live holidays, DTE calculator, and
NSE F&O ban/earnings loader (v4.9).
"""

from __future__ import annotations

import gzip
import http.cookiejar
import json
import logging
import re
import urllib.error
import urllib.request
from collections.abc import Iterable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from core import config as cfg
from core import models as m
from core.clock import IST, now_ist, today_ist
from core.io_utils import (
    atomic_write_bytes,
    atomic_write_json,
    atomic_write_text,
    https_request,
    https_urlopen,
)

log = logging.getLogger("expansion.instrument_resolver")

BOD_JSON_URL = (
    "https://assets.upstox.com/market-quote/instruments/exchange/complete.json.gz"
)
NSE_BAN_URL = "https://nsearchives.nseindia.com/content/fo/fo_secban.csv"
NSE_HOME_URL = "https://www.nseindia.com"
NSE_EVENT_CALENDAR_URL = "https://www.nseindia.com/api/event-calendar"
UPSTOX_HOLIDAYS_URL = "https://api.upstox.com/v2/market/holidays"
_EARNINGS_PURPOSE_RE = re.compile(
    r"\b(financial\s+results?|quarterly\s+results?|audited\s+results?|unaudited\s+results?|earnings)\b",
    re.IGNORECASE,
)


def trading_days_between(
    start_dt: date, end_dt: date, holidays: set[date] | None = None
) -> int:
    """Counts trading days strictly after start_dt up to and including end_dt (excludes
    weekends & holidays).
    """
    if end_dt <= start_dt:
        return 0
    hols = holidays or set()
    cur = start_dt + timedelta(days=1)
    count = 0
    while cur <= end_dt:
        if cur.weekday() < 5 and cur not in hols:
            count += 1
        cur += timedelta(days=1)
    return count


def _parse_expiry(raw_exp: object) -> date | None:
    """Parses Upstox expiry timestamps/strings strictly in IST."""
    if raw_exp is None:
        return None
    if isinstance(raw_exp, (int, float)):
        ts_sec = raw_exp / 1000.0 if raw_exp > 1e11 else float(raw_exp)
        try:
            return datetime.fromtimestamp(ts_sec, IST).date()
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(raw_exp, str) and raw_exp.strip():
        try:
            return date.fromisoformat(raw_exp.strip()[:10])
        except ValueError:
            return None
    return None


def _normalize_tick_size(
    raw_tick: Any, default_rs: float | None = None
) -> float | None:
    """Normalizes Upstox BOD & /v2/option/contract tick_size from paise to rupees
    (1.0 -> 0.01, 5.0 -> 0.05, 10.0 -> 0.10, 50.0 -> 0.50, 100.0 -> 1.00).
    Verified live across MCX_FO, NSE_FO, and NSE_EQ (all 131k BOD records).
    Returns default_rs (None when strict) if missing or non-positive.
    """
    if raw_tick is None:
        return default_rs
    try:
        val = float(raw_tick)
    except (TypeError, ValueError):
        return default_rs
    if val <= 0:
        return default_rs
    return round(val / 100.0, 4)


class InstrumentResolver:
    """Resolves MCX/NSE futures, cash equities, listed option strikes, and per-exchange
    holiday calendars.
    """

    def __init__(self, cache_dir: Path | None = None) -> None:
        self.cache_dir = cache_dir or cfg.CACHE_DIR
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._options_by_sym: dict[str, list[m.Contract]] = {}
        self._futures_by_sym: dict[str, list[tuple[date, str, str, int, float]]] = {}
        self._equity_keys: dict[str, str] = {}
        self._ban_set: set[str] = set()
        self._earnings_blackout: dict[str, list[date]] = {}
        self._holidays_by_exchange: dict[str, set[date]] = {
            "NSE_FO": set(),
            "MCX_FO": set(),
        }
        self._session_windows_by_exchange: dict[str, dict[date, tuple[int, int]]] = {
            "NSE_FO": {},
            "MCX_FO": {},
        }
        self._holidays: set[date] = set()
        self._bod_age_days: int | None = None
        self._bod_stale: bool = False
        self._load_holidays_upstox_first()

    def is_bod_stale(self) -> bool:
        """True when loaded BOD master came from a fallback cache older than 3 days."""
        return bool(self._bod_stale)

    @staticmethod
    def _parse_iso_date_set(items: Any) -> set[date]:
        out: set[date] = set()
        if not isinstance(items, list):
            return out
        for ds in items:
            try:
                out.add(date.fromisoformat(str(ds)[:10]))
            except ValueError as exc:
                log.debug("Skipping invalid holiday date %r: %s", ds, exc)
                continue
        return out

    def _parse_holiday_payload(self, loaded: Any) -> tuple[set[date], set[date]]:
        if isinstance(loaded, dict) and ("NSE_FO" in loaded or "MCX_FO" in loaded):
            return self._parse_iso_date_set(
                loaded.get("NSE_FO", [])
            ), self._parse_iso_date_set(loaded.get("MCX_FO", []))
        dates_iter = loaded.get("dates", []) if isinstance(loaded, dict) else loaded
        parsed = self._parse_iso_date_set(dates_iter)
        return set(parsed), set(parsed)

    @staticmethod
    def _parse_session_windows_payload(
        loaded: Any,
    ) -> tuple[dict[date, tuple[int, int]], dict[date, tuple[int, int]]]:
        nse_win: dict[date, tuple[int, int]] = {}
        mcx_win: dict[date, tuple[int, int]] = {}
        if not isinstance(loaded, dict):
            return nse_win, mcx_win
        raw_sw = loaded.get("session_windows")
        if not isinstance(raw_sw, dict):
            return nse_win, mcx_win
        for ex_key, target in (("NSE_FO", nse_win), ("MCX_FO", mcx_win)):
            entries = raw_sw.get(ex_key)
            if not isinstance(entries, dict):
                continue
            for ds, win in entries.items():
                if not isinstance(win, (list, tuple)) or len(win) != 2:
                    continue
                try:
                    d_obj = date.fromisoformat(str(ds)[:10])
                    s_hm, e_hm = int(win[0]), int(win[1])
                    if 0 <= s_hm < e_hm <= 2359:
                        target[d_obj] = (s_hm, e_hm)
                except (TypeError, ValueError) as exc:
                    log.debug("Skipping invalid session window %s=%r: %s", ds, win, exc)
                    continue
        return nse_win, mcx_win

    def _load_holidays_upstox_first(self) -> set[date]:
        """Reads local cache/upstox_holidays.json (supports both v4 per-exchange dict
        with partial session_windows and legacy flat date list).
        """
        candidates = [
            self.cache_dir / "upstox_holidays.json",
        ]
        for hol_file in candidates:
            if not hol_file.is_file():
                continue
            try:
                loaded = json.loads(hol_file.read_text(encoding="utf-8"))
                nse_set, mcx_set = self._parse_holiday_payload(loaded)
                nse_win, mcx_win = self._parse_session_windows_payload(loaded)
                if nse_win or mcx_win:
                    self._session_windows_by_exchange["NSE_FO"] = nse_win
                    self._session_windows_by_exchange["MCX_FO"] = mcx_win
                if nse_set or mcx_set:
                    self._holidays_by_exchange["NSE_FO"] = nse_set
                    self._holidays_by_exchange["MCX_FO"] = mcx_set
                    self._holidays = nse_set | mcx_set
                    return self._holidays
            except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
                log.warning("Failed reading holiday cache %s: %s", hol_file, exc)
        return self._holidays

    def session_window_for(self, day: date, exchange: str) -> tuple[int, int] | None:
        """Returns (start_hhmm, end_hhmm) in IST if `day` has a partial/special session
        window on `exchange` (e.g. MCX morning-only 09:00-17:00 on Jan 1), else None.
        """
        ex = str(exchange or "").upper()
        if ex == "NSE_EQ":
            ex = "NSE_FO"
        return self._session_windows_by_exchange.get(ex, {}).get(day)

    def holidays_for(self, exchange: str | None = None) -> set[date]:
        """Return holiday set for a specific exchange ('NSE_FO' | 'NSE_EQ' | 'MCX_FO'), or
        combined fallback.
        """
        norm_ex = str(exchange or "").upper()
        if norm_ex == "NSE_EQ":
            norm_ex = "NSE_FO"
        if norm_ex and norm_ex in self._holidays_by_exchange:
            return self._holidays_by_exchange[norm_ex]
        return self._holidays

    def is_exchange_holiday(self, day: date, exchange: str) -> bool:
        """Returns True if `day` is a holiday on the specified exchange."""
        norm_ex = str(exchange or "").upper()
        if norm_ex == "NSE_EQ":
            norm_ex = "NSE_FO"
        if norm_ex in self._holidays_by_exchange:
            return day in self._holidays_by_exchange[norm_ex]
        return day in self._holidays

    def is_all_exchanges_holiday(self, day: date) -> bool:
        """Returns True only when BOTH NSE_FO and MCX_FO are closed on `day`."""
        nse_h = self._holidays_by_exchange.get("NSE_FO", set())
        mcx_h = self._holidays_by_exchange.get("MCX_FO", set())
        if nse_h or mcx_h:
            if (day in nse_h) and (day in mcx_h):
                return True
            return day in self._holidays and day not in (nse_h | mcx_h)
        return day in self._holidays

    @staticmethod
    def _extract_upstox_holidays(payload: dict[str, Any]) -> tuple[set[str], set[str]]:
        nse_dates: set[str] = set()
        mcx_dates: set[str] = set()
        for item in payload.get("data", []):
            if str(item.get("holiday_type", "")).upper() != "TRADING_HOLIDAY":
                continue
            ds = str(item.get("date", ""))[:10]
            if not ds:
                continue
            closed_ex = {str(e).upper() for e in (item.get("closed_exchanges") or [])}
            if closed_ex & {"NSE", "NFO"}:
                nse_dates.add(ds)
            if "MCX" in closed_ex:
                mcx_dates.add(ds)
        return nse_dates, mcx_dates

    @staticmethod
    def _extract_upstox_session_windows(
        payload: dict[str, Any],
    ) -> dict[str, dict[str, list[int]]]:
        """Extracts partial/special session windows from Upstox holiday `open_exchanges`
        entries (e.g. MCX morning-only 09:00-17:00 or evening-only 17:00-23:55).
        """
        windows: dict[str, dict[str, list[int]]] = {"NSE_FO": {}, "MCX_FO": {}}
        for item in payload.get("data", []):
            if str(item.get("holiday_type", "")).upper() != "TRADING_HOLIDAY":
                continue
            ds = str(item.get("date", ""))[:10]
            if not ds:
                continue
            for oe in item.get("open_exchanges") or []:
                if not isinstance(oe, dict):
                    continue
                ex_raw = str(oe.get("exchange", "")).upper()
                if ex_raw in ("NSE", "NFO"):
                    ex_key = "NSE_FO"
                elif ex_raw == "MCX":
                    ex_key = "MCX_FO"
                else:
                    continue
                raw_start = oe.get("start_time")
                raw_end = oe.get("end_time")
                if raw_start is None or raw_end is None:
                    continue
                try:
                    s_val = float(raw_start)
                    e_val = float(raw_end)
                    s_dt = datetime.fromtimestamp(
                        s_val / 1000.0 if s_val > 1e11 else s_val, IST
                    )
                    e_dt = datetime.fromtimestamp(
                        e_val / 1000.0 if e_val > 1e11 else e_val, IST
                    )
                    s_hm = s_dt.hour * 100 + s_dt.minute
                    e_hm = e_dt.hour * 100 + e_dt.minute
                    if 0 <= s_hm < e_hm <= 2359:
                        windows[ex_key][ds] = [s_hm, e_hm]
                except (TypeError, ValueError, OSError) as exc:
                    log.debug("Skipping invalid partial session holiday entry %s: %s", ds, exc)
                    continue
        return windows

    def refresh_holidays_from_upstox(self) -> int:
        """Refreshes Upstox market holidays & partial session windows per exchange into
        local cache/upstox_holidays.json (7-day TTL).
        """
        local_hol = self.cache_dir / "upstox_holidays.json"
        if local_hol.is_file():
            age_days = (now_ist().timestamp() - local_hol.stat().st_mtime) / 86400.0
            try:
                raw = json.loads(local_hol.read_text(encoding="utf-8"))
                has_per_ex = (
                    isinstance(raw, dict)
                    and "NSE_FO" in raw
                    and "MCX_FO" in raw
                    and "session_windows" in raw
                )
            except (OSError, json.JSONDecodeError, ValueError):
                has_per_ex = False
            if age_days < 7.0 and has_per_ex and self._holidays:
                return len(self._holidays)
        try:
            req = https_request(
                UPSTOX_HOLIDAYS_URL,
                headers={
                    "Accept": "application/json",
                    "User-Agent": cfg.HTTP_USER_AGENT,
                },
            )
            with https_urlopen(req, timeout=15) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            nse_dates, mcx_dates = self._extract_upstox_holidays(payload)
            sess_windows = self._extract_upstox_session_windows(payload)
            if nse_dates or mcx_dates or sess_windows["NSE_FO"] or sess_windows["MCX_FO"]:
                stored = {
                    "NSE_FO": sorted(nse_dates),
                    "MCX_FO": sorted(mcx_dates),
                    "dates": sorted(nse_dates | mcx_dates),
                    "session_windows": sess_windows,
                }
                atomic_write_json(local_hol, stored, indent=2)
                self._holidays_by_exchange["NSE_FO"] = {
                    date.fromisoformat(d) for d in nse_dates
                }
                self._holidays_by_exchange["MCX_FO"] = {
                    date.fromisoformat(d) for d in mcx_dates
                }
                nse_win, mcx_win = self._parse_session_windows_payload(stored)
                self._session_windows_by_exchange["NSE_FO"] = nse_win
                self._session_windows_by_exchange["MCX_FO"] = mcx_win
                self._holidays = (
                    self._holidays_by_exchange["NSE_FO"]
                    | self._holidays_by_exchange["MCX_FO"]
                )
                log.info(
                    "Refreshed Upstox holidays (NSE=%d, MCX=%d, partial_windows=%d) -> %s",
                    len(nse_dates),
                    len(mcx_dates),
                    len(nse_win) + len(mcx_win),
                    local_hol.name,
                )
        except (
            urllib.error.URLError,
            OSError,
            TimeoutError,
            json.JSONDecodeError,
            ValueError,
            TypeError,
        ) as exc:
            log.warning(
                "Upstox holiday refresh failed (%s); keeping cached set (%d dates)",
                exc,
                len(self._holidays),
            )
        return len(self._holidays)

    def cache_status(self) -> dict[str, Any]:
        """Returns freshness telemetry for BOD, Holiday, and NSE Ban caches (Tab 6
        System
        Ops).
        """
        bod_files = sorted(self.cache_dir.glob("bod_complete_*.json.gz"))
        ban_files = sorted(self.cache_dir.glob("nse_fo_ban_*.txt"))
        hol_file = self.cache_dir / "upstox_holidays.json"
        today = today_ist()
        bod_age_days: int | None = None
        if bod_files:
            try:
                bod_dt = date.fromisoformat(
                    bod_files[-1].name.replace("bod_complete_", "").replace(".json.gz", "")
                )
                bod_age_days = max(0, (today - bod_dt).days)
            except ValueError:
                bod_age_days = None
        return {
            "bod_latest": bod_files[-1].name if bod_files else "none",
            "bod_age_days": bod_age_days,
            "bod_stale": bool(bod_age_days is None or bod_age_days > 3),
            "ban_latest": ban_files[-1].name if ban_files else "none",
            "ban_count": len(self._ban_set),
            "ban_symbols": sorted(self._ban_set),
            "holidays_cached": hol_file.is_file(),
            "nse_holiday_today": self.is_exchange_holiday(today, "NSE_FO"),
            "mcx_holiday_today": self.is_exchange_holiday(today, "MCX_FO"),
            "nse_holidays_count": len(self._holidays_by_exchange.get("NSE_FO", set())),
            "mcx_holidays_count": len(self._holidays_by_exchange.get("MCX_FO", set())),
        }

    def _index_bod_row(
        self, row: dict[str, Any], target_stocks: set[str], target_mcx: set[str]
    ) -> int:
        seg = str(row.get("segment") or "").upper()
        itype = str(row.get("instrument_type") or "").upper()
        ikey = str(row.get("instrument_key") or "")
        tsym = str(row.get("trading_symbol") or "")
        name = str(
            row.get("asset_symbol")
            or row.get("underlying_symbol")
            or row.get("name")
            or ""
        ).upper()
        if not ikey:
            return 0
        if seg == "NSE_EQ" and itype == "EQ" and tsym.upper() in target_stocks:
            self._equity_keys[tsym.upper()] = ikey
            return 1
        if (seg == "MCX_FO" and itype in ("FUT", "FUTCOM") and name in target_mcx) or (
            seg == "NSE_FO" and itype in ("FUT", "FUTSTK") and name in target_stocks
        ):
            exp = _parse_expiry(row.get("expiry"))
            if not exp:
                return 0
            raw_lot = row.get("lot_size")
            try:
                lot = int(raw_lot) if raw_lot is not None else 0
            except (TypeError, ValueError):
                lot = 0
            if lot <= 0:
                log.warning(
                    "Skipping BOD future %s: missing/invalid lot_size=%r", ikey, raw_lot
                )
                return 0
            tick = _normalize_tick_size(row.get("tick_size"), None)
            if tick is None or tick <= 0:
                log.warning(
                    "Skipping BOD future %s: missing/invalid tick_size=%r",
                    ikey,
                    row.get("tick_size"),
                )
                return 0
            self._futures_by_sym.setdefault(name, []).append(
                (exp, ikey, tsym, lot, tick)
            )
            return 1
        if seg in ("NSE_FO", "MCX_FO") and itype in ("CE", "PE"):
            return self._index_option_row(
                row, seg, itype, ikey, tsym, name, target_stocks, target_mcx
            )
        return 0

    def _index_option_row(
        self,
        row: dict[str, Any],
        seg: str,
        itype: str,
        ikey: str,
        tsym: str,
        name: str,
        target_stocks: set[str],
        target_mcx: set[str],
    ) -> int:
        sym = name if name in target_stocks or name in target_mcx else ""
        if not sym:
            return 0
        exp = _parse_expiry(row.get("expiry"))
        strike = row.get("strike_price")
        if exp is None or strike is None:
            return 0
        raw_lot = row.get("lot_size")
        try:
            lot = int(raw_lot) if raw_lot is not None else 0
        except (TypeError, ValueError):
            lot = 0
        if lot <= 0:
            log.warning(
                "Skipping BOD option %s: missing/invalid lot_size=%r", ikey, raw_lot
            )
            return 0
        tick = _normalize_tick_size(row.get("tick_size"), None)
        if tick is None or tick <= 0:
            log.warning(
                "Skipping BOD option %s: missing/invalid tick_size=%r",
                ikey,
                row.get("tick_size"),
            )
            return 0
        freeze = int(row.get("freeze_quantity") or 0)
        c = m.Contract(
            symbol=sym,
            exchange=seg,
            instrument_key=ikey,
            trading_symbol=tsym,
            side=m.Side.CE if itype == "CE" else m.Side.PE,
            strike=float(strike),
            expiry=exp,
            lot_size=lot,
            tick_size=tick,
            freeze_qty=freeze,
        )
        self._options_by_sym.setdefault(sym, []).append(c)
        return 1

    def load_records(self, records: list[dict[str, Any]]) -> int:
        """Indexes raw Upstox BOD JSON records in memory (pure, deterministic, testable
        offline).
        """
        self._options_by_sym.clear()
        self._futures_by_sym.clear()
        self._equity_keys.clear()

        target_stocks = set(cfg.STOCK_UNIVERSE)
        target_mcx = {"CRUDEOIL", "CRUDEOILM", "NATURALGAS", "NATGASMINI"}
        loaded = sum(
            self._index_bod_row(row, target_stocks, target_mcx) for row in records
        )

        for sym in self._futures_by_sym:
            self._futures_by_sym[sym].sort(key=lambda x: x[0])
        for sym in self._options_by_sym:
            self._options_by_sym[sym].sort(
                key=lambda c: (c.expiry, c.strike, c.side.value)
            )
        return loaded

    def refresh_bod_master(self, today: date | None = None) -> int:
        """Downloads Upstox BOD complete.json.gz once daily into local cache/ with
        offline
        fallback.
        """
        today = today or today_ist()
        today_file = self.cache_dir / f"bod_complete_{today.isoformat()}.json.gz"
        records: list[dict[str, object]] | None = None
        if today_file.is_file():
            self._bod_age_days = 0
            self._bod_stale = False
        else:
            try:
                req = https_request(BOD_JSON_URL, headers={"User-Agent": cfg.HTTP_USER_AGENT})
                with https_urlopen(req, timeout=30) as resp:
                    raw_gz = resp.read()
                parsed = json.loads(gzip.decompress(raw_gz).decode("utf-8"))
                if not isinstance(parsed, list) or len(parsed) == 0:
                    raise ValueError("Upstox BOD JSON payload is empty or not a list")
                atomic_write_bytes(today_file, raw_gz)
                self._bod_age_days = 0
                self._bod_stale = False
                records = parsed
                log.info("Downloaded Upstox BOD JSON -> %s", today_file.name)
            except (
                urllib.error.URLError,
                OSError,
                TimeoutError,
                gzip.BadGzipFile,
                json.JSONDecodeError,
                ValueError,
            ) as exc:
                log.warning(
                    "BOD JSON download/validation failed (%s); falling back to latest "
                    "cached file",
                    exc,
                )
                cached = sorted(self.cache_dir.glob("bod_complete_*.json.gz"))
                if not cached:
                    raise RuntimeError(
                        "No cached Upstox BOD JSON available and download failed"
                    ) from exc
                today_file = cached[-1]
                try:
                    cached_dt = date.fromisoformat(
                        today_file.name.replace("bod_complete_", "").replace(".json.gz", "")
                    )
                    age_days = (today - cached_dt).days
                    self._bod_age_days = max(0, age_days)
                    self._bod_stale = age_days > 3
                    if age_days > 3:
                        log.warning(
                            "Using stale Upstox BOD cache %s (%d days old) — blocking new entries until BOD refreshes",
                            today_file.name,
                            age_days,
                        )
                except ValueError as exc:
                    log.debug("Could not parse BOD cache date from %s: %s", today_file.name, exc)

        if records is None:
            with gzip.open(today_file, "rt", encoding="utf-8") as fh:
                loaded = json.load(fh)
            records = loaded if isinstance(loaded, list) else []
        return self.load_records(records)

    def refresh_ban_and_earnings(self, today: date | None = None) -> None:
        """Loads NSE F&O ban list (cached locally) and optional
        earnings_blackout.json.
        """
        today = today or today_ist()
        ban_file = self.cache_dir / f"nse_fo_ban_{today.isoformat()}.txt"
        if not ban_file.is_file():
            try:
                req = https_request(NSE_BAN_URL, headers={"User-Agent": cfg.HTTP_USER_AGENT})
                with https_urlopen(req, timeout=15) as resp:
                    text = resp.read().decode("utf-8", errors="ignore")
                low = text.lower()
                if "<html" in low or "<!doctype" in low or "securities in ban" not in low:
                    raise ValueError("Invalid NSE F&O ban CSV payload (HTML or missing header)")
                atomic_write_text(ban_file, text, encoding="utf-8")
            except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
                log.warning("NSE F&O ban fetch failed (%s); checking cache", exc)
                cached = sorted(self.cache_dir.glob("nse_fo_ban_*.txt"))
                if cached:
                    ban_file = cached[-1]
                    try:
                        cached_date = date.fromisoformat(
                            ban_file.stem.replace("nse_fo_ban_", "")
                        )
                        if (today - cached_date).days > 1:
                            log.warning(
                                "Using stale NSE F&O ban cache %s (%d days old)",
                                ban_file.name,
                                (today - cached_date).days,
                            )
                    except ValueError as exc:
                        log.debug("Could not parse ban cache filename date %s: %s", ban_file.name, exc)

        self._ban_set.clear()
        if ban_file.is_file():
            try:
                ban_text = ban_file.read_text(encoding="utf-8")
            except OSError as exc:
                log.warning("Failed reading NSE F&O ban cache %s: %s", ban_file, exc)
                ban_text = ""
            for line in ban_text.splitlines():
                parts = [p.strip().upper() for p in line.split(",")]
                if len(parts) >= 2 and parts[0].isdigit():
                    self._ban_set.add(parts[1])

        earn_file = self.cache_dir / "earnings_blackout.json"
        sync_marker = self.cache_dir / f"nse_earnings_sync_{today.isoformat()}.ok"
        if not sync_marker.is_file():
            fetched = self._fetch_nse_earnings_dates(cfg.STOCK_UNIVERSE)
            if fetched is not None:
                merged = self._merge_earnings_dates(earn_file, fetched, today)
                try:
                    atomic_write_json(earn_file, merged)
                    atomic_write_text(sync_marker, today.isoformat(), encoding="utf-8")
                except (OSError, TypeError, ValueError) as exc:
                    log.warning("Failed persisting earnings_blackout.json: %s", exc)

        self._earnings_blackout.clear()
        if earn_file.is_file():
            try:
                raw = json.loads(earn_file.read_text(encoding="utf-8"))
                for sym, dates_list in raw.items():
                    if not isinstance(dates_list, list):
                        continue
                    parsed_dates: list[date] = []
                    for d in dates_list:
                        try:
                            parsed_dates.append(date.fromisoformat(str(d)[:10]))
                        except ValueError as exc:
                            log.debug("Skipping invalid earnings date %r for %s: %s", d, sym, exc)
                            continue
                    if parsed_dates:
                        self._earnings_blackout[sym.upper()] = sorted(set(parsed_dates))
            except (OSError, json.JSONDecodeError, ValueError, TypeError, AttributeError) as exc:
                log.warning("Failed reading earnings_blackout.json: %s", exc)

    @staticmethod
    def _parse_nse_event_date(raw_dt: Any) -> date | None:
        s = str(raw_dt or "").strip()
        if not s:
            return None
        for fmt in ("%d-%b-%Y", "%d-%B-%Y", "%Y-%m-%d", "%d/%m/%Y"):
            try:
                return datetime.strptime(s[:20], fmt).replace(tzinfo=IST).date()
            except ValueError as exc:
                log.debug("Date format %s did not match %r: %s", fmt, s[:20], exc)
                continue
        return None

    @classmethod
    def _parse_nse_event_calendar(
        cls, payload: Any, universe: Iterable[str]
    ) -> dict[str, list[str]]:
        """Extracts financial-results dates for `universe` from NSE event-calendar JSON."""
        want = {str(s).strip().upper() for s in universe if str(s).strip()}
        rows = payload.get("data", []) if isinstance(payload, dict) else payload
        if not isinstance(rows, list):
            return {}
        out: dict[str, set[str]] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            sym = str(row.get("symbol") or "").strip().upper()
            if sym not in want:
                continue
            purpose = " ".join(
                str(row.get(k) or "") for k in ("purpose", "bm_desc", "description")
            )
            if not _EARNINGS_PURPOSE_RE.search(purpose):
                continue
            dt = cls._parse_nse_event_date(row.get("date") or row.get("bm_date"))
            if dt is not None:
                out.setdefault(sym, set()).add(dt.isoformat())
        return {sym: sorted(ds) for sym, ds in sorted(out.items())}

    @classmethod
    def _fetch_nse_earnings_dates(
        cls, universe: Iterable[str]
    ) -> dict[str, list[str]] | None:
        """Fetches NSE public event-calendar with session cookie warm-up (best-effort)."""
        headers = {
            "User-Agent": cfg.HTTP_USER_AGENT,
            "Accept": "application/json,text/plain,*/*",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": f"{NSE_HOME_URL}/companies-listing/corporate-filings-event-calendar",
        }
        try:
            jar = http.cookiejar.CookieJar()
            opener = urllib.request.build_opener(
                urllib.request.HTTPCookieProcessor(jar)
            )
            warm_req = https_request(NSE_HOME_URL, headers=headers)
            with opener.open(warm_req, timeout=10):
                pass
            api_req = https_request(NSE_EVENT_CALENDAR_URL, headers=headers)
            with opener.open(api_req, timeout=12) as resp:
                raw_bytes = resp.read()
            if raw_bytes[:2] == b"\x1f\x8b":
                raw_bytes = gzip.decompress(raw_bytes)
            payload = json.loads(raw_bytes.decode("utf-8", errors="ignore"))
            return cls._parse_nse_event_calendar(payload, universe)
        except (
            urllib.error.URLError,
            OSError,
            TimeoutError,
            gzip.BadGzipFile,
            json.JSONDecodeError,
            ValueError,
        ) as exc:
            log.warning("NSE event-calendar fetch failed (%s); keeping local cache", exc)
            return None

    @staticmethod
    def _merge_earnings_dates(
        earn_file: Path, fetched: dict[str, list[str]], today: date
    ) -> dict[str, list[str]]:
        cutoff = (today - timedelta(days=30)).isoformat()
        merged: dict[str, set[str]] = {}
        if earn_file.is_file():
            try:
                existing = json.loads(earn_file.read_text(encoding="utf-8"))
                if isinstance(existing, dict):
                    for sym, ds in existing.items():
                        if isinstance(ds, list):
                            kept = {str(d)[:10] for d in ds if str(d)[:10] >= cutoff}
                            if kept:
                                merged[str(sym).upper()] = kept
            except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
                log.debug("Ignoring unreadable prior earnings_blackout.json: %s", exc)
        for sym, ds in fetched.items():
            kept = {str(d)[:10] for d in ds if str(d)[:10] >= cutoff}
            if kept:
                merged.setdefault(sym.upper(), set()).update(kept)
        return {sym: sorted(ds) for sym, ds in sorted(merged.items())}

    def is_in_fo_ban(self, symbol: str) -> bool:
        return symbol.upper() in self._ban_set

    def is_in_earnings_blackout(self, symbol: str, as_of: date) -> bool:
        hols = self.holidays_for("NSE_FO")
        for ed in self._earnings_blackout.get(symbol.upper(), []):
            if as_of == ed:
                return True
            if as_of < ed:
                if trading_days_between(as_of, ed, hols) <= 2:
                    return True
            else:
                if trading_days_between(ed, as_of, hols) <= 1:
                    return True
        return False

    def equity_key(self, symbol: str) -> str | None:
        return self._equity_keys.get(symbol.upper())

    def nearest_future(
        self, symbol: str, as_of: date | None = None, min_dte: int = 2
    ) -> tuple[date, str, str, int, float] | None:
        as_of = as_of or today_ist()
        sym = symbol.upper()
        ex = (
            "MCX_FO"
            if sym in ("CRUDEOIL", "CRUDEOILM", "NATURALGAS", "NATGASMINI")
            else "NSE_FO"
        )
        hols = self.holidays_for(ex)
        for item in self._futures_by_sym.get(sym, []):
            if item[0] < as_of:
                continue
            if trading_days_between(as_of, item[0], hols) >= min_dte:
                return item
        return None

    def nearest_valid_expiry(
        self,
        symbol: str,
        min_dte: int,
        as_of: date | None = None,
        *,
        min_expiry: date | None = None,
    ) -> date | None:
        as_of = as_of or today_ist()
        opts = self._options_by_sym.get(symbol.upper(), [])
        ex = opts[0].exchange if opts else None
        hols = self.holidays_for(ex)
        expiries = sorted({c.expiry for c in opts})
        for exp in expiries:
            if exp < as_of:
                continue
            if min_expiry is not None and exp < min_expiry:
                continue
            if trading_days_between(as_of, exp, hols) >= min_dte:
                return exp
        return None

    def resolve_aligned_expiry(
        self,
        symbol: str,
        min_dte: int,
        as_of: date | None = None,
        *,
        fut_min_dte: int = 2,
    ) -> date | None:
        """Returns nearest valid option expiry aligned with the active MCX future
        cycle so strikes and underlying_sl never reference a rolled next-month future.
        """
        as_of = as_of or today_ist()
        exp = self.nearest_valid_expiry(symbol, min_dte, as_of)
        sym = symbol.upper()
        if exp is None or sym not in (
            "CRUDEOIL",
            "CRUDEOILM",
            "NATURALGAS",
            "NATGASMINI",
        ):
            return exp
        fut_sym = "NATURALGAS" if sym == "NATGASMINI" else sym
        fut_info = self.nearest_future(fut_sym, as_of=as_of, min_dte=fut_min_dte)
        if fut_info is not None and (fut_info[0] - exp).days > 14:
            aligned = self.nearest_valid_expiry(
                symbol,
                min_dte,
                as_of,
                min_expiry=fut_info[0] - timedelta(days=10),
            )
            if aligned is not None:
                return aligned
        return exp

    def resolve_strikes(
        self,
        symbol: str,
        underlying_ltp: float,
        side: m.Side,
        expiry: date,
    ) -> tuple[m.Contract | None, m.Contract | None]:
        """Returns (ATM, ITM-1) strictly snapped to actual listed strikes."""
        cands = [
            c
            for c in self._options_by_sym.get(symbol.upper(), [])
            if c.expiry == expiry and c.side == side
        ]
        if not cands:
            return None, None
        cands.sort(key=lambda c: c.strike)
        atm_idx = min(
            range(len(cands)), key=lambda i: abs(cands[i].strike - underlying_ltp)
        )
        atm = cands[atm_idx]
        itm_idx = (
            max(0, atm_idx - 1)
            if side == m.Side.CE
            else min(len(cands) - 1, atm_idx + 1)
        )
        itm1 = cands[itm_idx] if itm_idx != atm_idx else None
        return atm, itm1

    def resolve_strike_band(
        self,
        symbol: str,
        underlying_ltp: float,
        side: m.Side,
        expiry: date,
        width: int = 2,
    ) -> list[m.Contract]:
        """Returns listed strikes in [ATM - width .. ATM + width]
        around underlying_ltp.
        """
        cands = [
            c
            for c in self._options_by_sym.get(symbol.upper(), [])
            if c.expiry == expiry and c.side == side
        ]
        if not cands:
            return []
        cands.sort(key=lambda c: c.strike)
        atm_idx = min(
            range(len(cands)), key=lambda i: abs(cands[i].strike - underlying_ltp)
        )
        lo = max(0, atm_idx - width)
        hi = min(len(cands), atm_idx + width + 1)
        return cands[lo:hi]
