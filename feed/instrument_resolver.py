"""Upstox BOD JSON instrument resolver, per-exchange live holidays, DTE calculator, and
NSE F&O ban/earnings loader (v4.7).
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
import gzip
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from core.clock import IST, now_ist, today_ist
from core import config as cfg
from core.io_utils import (
    atomic_write_bytes,
    atomic_write_json,
    atomic_write_text,
    https_request,
    https_urlopen,
)
from core import models as m

log = logging.getLogger("expansion.instrument_resolver")

BOD_JSON_URL = (
    "https://assets.upstox.com/market-quote/instruments/exchange/complete.json.gz"
)
NSE_BAN_URL = "https://nsearchives.nseindia.com/content/fo/fo_secban.csv"
UPSTOX_HOLIDAYS_URL = "https://api.upstox.com/v2/market/holidays"


def trading_days_between(
    start_dt: date, end_dt: date, holidays: Optional[Set[date]] = None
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


def _parse_expiry(raw_exp: object) -> Optional[date]:
    """Parses Upstox expiry timestamps/strings strictly in IST."""
    if raw_exp is None:
        return None
    if isinstance(raw_exp, (int, float)):
        ts_sec = raw_exp / 1000.0 if raw_exp > 1e11 else float(raw_exp)
        return datetime.fromtimestamp(ts_sec, IST).date()
    if isinstance(raw_exp, str) and raw_exp.strip():
        try:
            return date.fromisoformat(raw_exp.strip()[:10])
        except ValueError:
            return None
    return None


def _normalize_tick_size(
    raw_tick: Any, default_rs: Optional[float] = None
) -> Optional[float]:
    """Normalizes Upstox BOD tick_size from paise to rupees (5.0 -> 0.05, 10.0 -> 0.10,
    100.0 -> 1.00). Returns default_rs (None when strict) if missing or non-positive.
    """
    if raw_tick is None:
        return default_rs
    try:
        val = float(raw_tick)
    except (TypeError, ValueError):
        return default_rs
    if val <= 0:
        return default_rs
    return round(val / 100.0, 4) if val >= 5.0 else val


class InstrumentResolver:
    """Resolves MCX/NSE futures, cash equities, listed option strikes, and per-exchange
    holiday calendars.
    """

    def __init__(self, cache_dir: Optional[Path] = None) -> None:
        self.cache_dir = cache_dir or cfg.CACHE_DIR
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._options_by_sym: Dict[str, List[m.Contract]] = {}
        self._futures_by_sym: Dict[str, List[Tuple[date, str, str, int, float]]] = {}
        self._equity_keys: Dict[str, str] = {}
        self._ban_set: Set[str] = set()
        self._earnings_blackout: Dict[str, List[date]] = {}
        self._holidays_by_exchange: Dict[str, Set[date]] = {
            "NSE_FO": set(),
            "MCX_FO": set(),
        }
        self._holidays: Set[date] = set()
        self._load_holidays_upstox_first()

    @staticmethod
    def _parse_iso_date_set(items: Any) -> Set[date]:
        out: Set[date] = set()
        if not isinstance(items, list):
            return out
        for ds in items:
            try:
                out.add(date.fromisoformat(str(ds)[:10]))
            except ValueError:
                continue
        return out

    def _parse_holiday_payload(self, loaded: Any) -> Tuple[Set[date], Set[date]]:
        if isinstance(loaded, dict) and ("NSE_FO" in loaded or "MCX_FO" in loaded):
            return self._parse_iso_date_set(
                loaded.get("NSE_FO", [])
            ), self._parse_iso_date_set(loaded.get("MCX_FO", []))
        dates_iter = loaded.get("dates", []) if isinstance(loaded, dict) else loaded
        parsed = self._parse_iso_date_set(dates_iter)
        return set(parsed), set(parsed)

    def _load_holidays_upstox_first(self) -> Set[date]:
        """Reads local cache/upstox_holidays.json (supports both v4 per-exchange dict
        and
        legacy flat date list).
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
                if nse_set or mcx_set:
                    self._holidays_by_exchange["NSE_FO"] = nse_set
                    self._holidays_by_exchange["MCX_FO"] = mcx_set
                    self._holidays = nse_set | mcx_set
                    return self._holidays
            except Exception as exc:
                log.warning("Failed reading holiday cache %s: %s", hol_file, exc)
        return self._holidays

    def holidays_for(self, exchange: Optional[str] = None) -> Set[date]:
        """Return holiday set for a specific exchange ('NSE_FO' | 'MCX_FO'), or combined
        fallback.
        """
        if exchange and exchange in self._holidays_by_exchange:
            ex_set = self._holidays_by_exchange[exchange]
            if ex_set:
                return ex_set
        return self._holidays

    def is_exchange_holiday(self, day: date, exchange: str) -> bool:
        """Returns True if `day` is a holiday on the specified exchange."""
        ex_set = self._holidays_by_exchange.get(exchange, set())
        other_union = self._holidays_by_exchange.get(
            "NSE_FO", set()
        ) | self._holidays_by_exchange.get("MCX_FO", set())
        if ex_set:
            if day in ex_set:
                return True
            return day in self._holidays and day not in other_union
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
    def _extract_upstox_holidays(payload: Dict[str, Any]) -> Tuple[Set[str], Set[str]]:
        nse_dates: Set[str] = set()
        mcx_dates: Set[str] = set()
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

    def refresh_holidays_from_upstox(self) -> int:
        """Refreshes Upstox market holidays per exchange into local
        cache/upstox_holidays.json (7-day TTL).
        """
        local_hol = self.cache_dir / "upstox_holidays.json"
        if local_hol.is_file():
            age_days = (now_ist().timestamp() - local_hol.stat().st_mtime) / 86400.0
            try:
                raw = json.loads(local_hol.read_text(encoding="utf-8"))
                has_per_ex = (
                    isinstance(raw, dict) and "NSE_FO" in raw and "MCX_FO" in raw
                )
            except Exception:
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
            if nse_dates or mcx_dates:
                stored = {
                    "NSE_FO": sorted(nse_dates),
                    "MCX_FO": sorted(mcx_dates),
                    "dates": sorted(nse_dates | mcx_dates),
                }
                atomic_write_json(local_hol, stored, indent=2)
                self._holidays_by_exchange["NSE_FO"] = {
                    date.fromisoformat(d) for d in nse_dates
                }
                self._holidays_by_exchange["MCX_FO"] = {
                    date.fromisoformat(d) for d in mcx_dates
                }
                self._holidays = (
                    self._holidays_by_exchange["NSE_FO"]
                    | self._holidays_by_exchange["MCX_FO"]
                )
                log.info(
                    "Refreshed Upstox holidays (NSE=%d, MCX=%d) -> %s",
                    len(nse_dates),
                    len(mcx_dates),
                    local_hol.name,
                )
        except Exception as exc:
            log.warning(
                "Upstox holiday refresh failed (%s); keeping cached set (%d dates)",
                exc,
                len(self._holidays),
            )
        return len(self._holidays)

    def cache_status(self) -> Dict[str, Any]:
        """Returns freshness telemetry for BOD, Holiday, and NSE Ban caches (Tab 6
        System
        Ops).
        """
        bod_files = sorted(self.cache_dir.glob("bod_complete_*.json.gz"))
        ban_files = sorted(self.cache_dir.glob("nse_fo_ban_*.txt"))
        hol_file = self.cache_dir / "upstox_holidays.json"
        today = today_ist()
        bod_age_days: Optional[int] = None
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
        self, row: Dict[str, Any], target_stocks: Set[str], target_mcx: Set[str]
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
        row: Dict[str, Any],
        seg: str,
        itype: str,
        ikey: str,
        tsym: str,
        name: str,
        target_stocks: Set[str],
        target_mcx: Set[str],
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

    def load_records(self, records: List[Dict[str, Any]]) -> int:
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

    def refresh_bod_master(self, today: Optional[date] = None) -> int:
        """Downloads Upstox BOD complete.json.gz once daily into local cache/ with
        offline
        fallback.
        """
        today = today or today_ist()
        today_file = self.cache_dir / f"bod_complete_{today.isoformat()}.json.gz"
        records: Optional[List[Dict[str, object]]] = None
        if not today_file.is_file():
            try:
                req = https_request(BOD_JSON_URL, headers={"User-Agent": cfg.HTTP_USER_AGENT})
                with https_urlopen(req, timeout=30) as resp:
                    raw_gz = resp.read()
                parsed = json.loads(gzip.decompress(raw_gz).decode("utf-8"))
                if not isinstance(parsed, list) or len(parsed) == 0:
                    raise ValueError("Upstox BOD JSON payload is empty or not a list")
                atomic_write_bytes(today_file, raw_gz)
                records = parsed
                log.info("Downloaded Upstox BOD JSON -> %s", today_file.name)
            except Exception as exc:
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
                    if age_days > 3:
                        log.warning(
                            "Using stale Upstox BOD cache %s (%d days old) — lot sizes/expiries may be outdated",
                            today_file.name,
                            age_days,
                        )
                except ValueError:
                    pass

        if records is None:
            with gzip.open(today_file, "rt", encoding="utf-8") as fh:
                records = json.load(fh)
        return self.load_records(records)

    def refresh_ban_and_earnings(self, today: Optional[date] = None) -> None:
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
            except Exception as exc:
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
            for line in ban_file.read_text(encoding="utf-8").splitlines():
                parts = [p.strip().upper() for p in line.split(",")]
                if len(parts) >= 2 and parts[0].isdigit():
                    self._ban_set.add(parts[1])

        earn_file = self.cache_dir / "earnings_blackout.json"
        self._earnings_blackout.clear()
        if earn_file.is_file():
            try:
                raw = json.loads(earn_file.read_text(encoding="utf-8"))
                for sym, dates_list in raw.items():
                    self._earnings_blackout[sym.upper()] = [
                        date.fromisoformat(d) for d in dates_list
                    ]
            except Exception as exc:
                log.warning("Failed reading earnings_blackout.json: %s", exc)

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

    def equity_key(self, symbol: str) -> Optional[str]:
        return self._equity_keys.get(symbol.upper())

    def nearest_future(
        self, symbol: str, as_of: Optional[date] = None, min_dte: int = 2
    ) -> Optional[Tuple[date, str, str, int, float]]:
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
        as_of: Optional[date] = None,
        *,
        min_expiry: Optional[date] = None,
    ) -> Optional[date]:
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
        as_of: Optional[date] = None,
        *,
        fut_min_dte: int = 2,
    ) -> Optional[date]:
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
    ) -> Tuple[Optional[m.Contract], Optional[m.Contract]]:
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
    ) -> List[m.Contract]:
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
