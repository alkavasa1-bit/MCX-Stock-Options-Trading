"""
shadow/shadow_lab.py — Live 3-Pillar Market-Native Shadow Research Engine (v4.0 Parity).

Pillar A (Market-Native Entry Strategies -> reports/shadow_entries.jsonl)
Pillar B (Blocked-Filter Ghost Lab -> reports/shadow_ghosts.jsonl)
Exit management has full parity with PositionManager (hard target, 1-tick profit-lock,
deep-SL breach, dynamic OFI floor, IV-crush stall, dead-trade, EIA flatten).
Zero impact on the primary paper book; zero live broker calls.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
import json
import logging
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple
import uuid

from core import clock
from core import config as cfg
from core.io_utils import append_jsonl_locked, atomic_write_json
from core import models as m
from execution.execution_engine import book_price, compute_order_charges, round_to_tick
from feed.instrument_resolver import InstrumentResolver
from feed.market_data import MarketDataStore, analyze_orderbook
from strategy import exits
log = logging.getLogger(__name__)

try:
    from shadow.cartridges import discover_cartridges
except Exception as exc:
    log.warning("Shadow cartridges unavailable: %s", exc)
    def discover_cartridges(cartridges_dir=None):  # type: ignore[misc]
        return []

# Re-export shared session classifier for backward compatibility
classify_session_bucket = clock.classify_session_bucket


def shadow_entry_price(profile: cfg.AssetProfile, contract: m.Contract, quote: m.Quote, now: datetime) -> Optional[float]:
    if (
        not quote.is_fresh(now, cfg.MAX_FEED_AGE_SEC)
        or quote.ask < profile.min_premium
        or quote.abs_spread > profile.max_abs_spread
        or quote.rel_spread > profile.max_rel_spread
    ):
        return None
    if book_price(quote, contract, m.OrderSide.SELL, 1) is None:
        return None
    return book_price(quote, contract, m.OrderSide.BUY, 1)


def _journal_rows(path: Path) -> Iterator[dict]:
    if path.is_file():
        with path.open(encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError as exc:
                    log.warning("Skipping malformed JSONL row in %s: %s", path, exc)
                    continue
                if isinstance(row, dict):
                    yield row


@dataclass
class ShadowPosition:
    shadow_id: str
    category: str                                          # "STRATEGY" | "GHOST"
    tag: str                                               # e.g. "MCX_CRUDE_OFI_IGNITION" or "GHOST:OVEREXTENDED"
    lane: m.Lane
    profile_key: str
    symbol: str
    contract: m.Contract
    entry_ts: datetime
    entry_fill: float
    initial_opt_sl: float
    current_opt_sl: float
    opt_risk_pts: float
    underlying_entry: float
    underlying_sl: float
    peak_bid: float
    last_live_bid: float
    entry_charges_inr: float
    session_bucket: str = "US"
    active_rung: int = 0
    exit_stage: str = "OPEN_RISK"
    mfe_r: float = 0.0
    mae_r: float = 0.0
    bars_held: int = 0
    bars_since_peak: int = 0
    sl_breach_ticks: int = 0
    u_sl_breach_ticks: int = 0
    entry_iv: Optional[float] = None
    detail: str = ""
    pending_exit_reason: str = ""


class ShadowStrategyLab:
    """Runs passive market-native shadow strategies and blocked-filter ghosts in parallel with the paper desk."""

    def __init__(self, reports_dir: Optional[Path] = None) -> None:
        self.reports_dir = reports_dir or cfg.REPORTS_DIR
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        self._entries_file = self.reports_dir / "shadow_entries.jsonl"
        self._ghosts_file = self.reports_dir / "shadow_ghosts.jsonl"
        self.open_shadows: Dict[str, ShadowPosition] = {}
        self._day: Optional[date] = None
        self._daily_counts: Dict[Tuple[str, str], int] = {}
        self._seen_signals: Set[str] = set()
        self._nse_orb30: Dict[Tuple[str, date], Tuple[float, float]] = {}
        self._nse_first15: Dict[Tuple[str, date], Tuple[float, float, float]] = {}
        self._mcx_asia_range: Dict[Tuple[str, date], Tuple[float, float]] = {}
        self._cartridges: Dict[str, Any] = {}
        for cart in discover_cartridges():
            self._cartridges[str(cart.name)] = cart
        self._state_file = self.reports_dir / "open_shadows.json"
        if self._state_file.is_file():
            self._restore_state()

    def _restore_state(self) -> None:
        try:
            state = json.loads(self._state_file.read_text(encoding="utf-8"))
        except Exception as exc:
            log.warning("Corrupt open_shadows.json (%s); starting with empty shadow state", exc)
            return
        if not isinstance(state, dict):
            log.warning("Invalid open_shadows.json root type %s; ignoring", type(state).__name__)
            return
        try:
            raw_day = state.get("day")
            self._day = date.fromisoformat(raw_day) if raw_day else None
        except Exception as exc:
            log.warning("Invalid day in open_shadows.json (%s); resetting day", exc)
            self._day = None
        seen = state.get("seen")
        if isinstance(seen, list):
            self._seen_signals.update(str(s) for s in seen)
        counts = state.get("counts")
        if isinstance(counts, list):
            for item in counts:
                try:
                    tag, symbol, n = item
                    self._daily_counts[(str(tag), str(symbol))] = int(n)
                except Exception:
                    continue
        closed_ids = {r.get("shadow_id") for path in (self._entries_file, self._ghosts_file) for r in _journal_rows(path)}
        positions = state.get("positions")
        if not isinstance(positions, list):
            return
        for row in positions:
            if not isinstance(row, dict) or row.get("shadow_id") in closed_ids:
                continue
            try:
                row = dict(row)
                contract = dict(row["contract"])
                contract["expiry"] = date.fromisoformat(contract["expiry"])
                contract["side"] = m.Side(contract["side"])
                row["contract"] = m.Contract(**contract)
                row["entry_ts"] = datetime.fromisoformat(row["entry_ts"])
                row["lane"] = m.Lane(row["lane"])
                row.setdefault("entry_iv", None)
                row.setdefault("bars_since_peak", 0)
                sp = ShadowPosition(**row)
                self.open_shadows[sp.shadow_id] = sp
            except Exception as exc:
                log.warning("Skipping corrupt shadow position record %s: %s", row.get("shadow_id"), exc)

    def persist_state(self) -> None:
        state = {
            "day": self._day,
            "counts": [(tag, sym, n) for (tag, sym), n in self._daily_counts.items()],
            "seen": sorted(self._seen_signals),
            "positions": [asdict(p) for p in self.open_shadows.values()],
        }
        atomic_write_json(self._state_file, state)

    def _roll_day(self, today: date) -> None:
        if self._day == today:
            return
        self._day = today
        self._daily_counts.clear()
        for row in _journal_rows(self._entries_file):
            if str(row.get("entry_ts", ""))[:10] == today.isoformat():
                key = (row["tag"], row["symbol"])
                self._daily_counts[key] = self._daily_counts.get(key, 0) + 1
        self._seen_signals.clear()
        self._nse_orb30.clear()
        self._nse_first15.clear()
        self._mcx_asia_range.clear()

    def _has_open(self, tag: str, symbol: str) -> bool:
        return any(p.tag == tag and p.symbol == symbol for p in self.open_shadows.values())

    def _update_session_ranges(
        self,
        profile_key: str,
        symbol: str,
        bar: m.Bar,
        series_bars: Optional[List[m.Bar]] = None,
    ) -> None:
        """Tracks market-specific intraday reference ranges (restart-safe backfill from seeded intraday bars)."""
        day = bar.ts.date()
        key = (symbol, day)
        source_bars = [b for b in (series_bars or []) if b.ts.date() == day and b.ts <= bar.ts]
        if not source_bars or source_bars[-1].ts != bar.ts:
            source_bars.append(bar)

        if profile_key == "CRUDEOIL":
            asia_end = (
                cfg.MCX_ASIA_RANGE_END_HHMM_SUMMER
                if clock.is_us_dst(bar.ts)
                else cfg.MCX_ASIA_RANGE_END_HHMM_WINTER
            )
            asia_bars = [b for b in source_bars if 900 <= clock.hhmm(b.ts) < asia_end]
            if asia_bars:
                self._mcx_asia_range[key] = (
                    max(b.high for b in asia_bars),
                    min(b.low for b in asia_bars),
                )
        elif profile_key == "NSE_STOCK":
            bar_end_hm = clock.hhmm(bar.ts + timedelta(minutes=bar.timeframe_min))
            f15_bars = [b for b in source_bars if 915 <= clock.hhmm(b.ts) < 930]
            if f15_bars and bar_end_hm >= 930:
                self._nse_first15[key] = (
                    max(b.high for b in f15_bars),
                    min(b.low for b in f15_bars),
                    f15_bars[0].open,
                )
            orb_bars = [b for b in source_bars if 915 <= clock.hhmm(b.ts) < 945]
            if orb_bars and bar_end_hm >= 945:
                self._nse_orb30[key] = (
                    max(b.high for b in orb_bars),
                    min(b.low for b in orb_bars),
                )

    def _spawn_shadow(
        self,
        category: str,
        tag: str,
        profile_key: str,
        symbol: str,
        side: m.Side,
        underlying_px: float,
        atr_val: float,
        contract: m.Contract,
        quote: m.Quote,
        now: datetime,
        detail: str = "",
    ) -> Optional[ShadowPosition]:
        self._roll_day(now.date())
        profile = cfg.PROFILES[profile_key]
        if self._has_open(tag, symbol):
            return None
        if category == "STRATEGY" and self._daily_counts.get((tag, symbol), 0) >= cfg.SHADOW_MAX_TRADES_PER_STRAT_SYM_DAY:
            return None
        price = shadow_entry_price(profile, contract, quote, now)
        if price is None or atr_val <= 0:
            return None

        entry_fill = round(price + profile.entry_slip_ticks * contract.tick_size, 4)
        delta_used = abs(quote.delta) if (quote.delta is not None and abs(quote.delta) > 0) else 0.55
        u_sl_dist = profile.sl_atr_mult * atr_val
        u_sl = (underlying_px - u_sl_dist) if side == m.Side.CE else (underlying_px + u_sl_dist)
        entry_chg = compute_order_charges(contract.exchange, "BUY", contract.lot_size, entry_fill)["total"]
        min_fee_r_pts = (entry_chg * 4.0) / max(1, contract.lot_size)
        min_opt_pct = float(getattr(profile, "min_opt_risk_pct", cfg.MIN_OPT_RISK_PCT))
        min_opt_risk = max(4.0 * contract.tick_size, min_opt_pct * entry_fill)
        raw_r = max(min_opt_risk, min_fee_r_pts, min(delta_used * u_sl_dist, profile.max_opt_risk_pct * entry_fill))
        opt_risk_pts = round_to_tick(raw_r, contract.tick_size)
        init_sl = max(contract.tick_size, round_to_tick(entry_fill - opt_risk_pts, contract.tick_size))

        sid = f"SHD_{uuid.uuid4().hex[:10].upper()}"
        pos = ShadowPosition(
            shadow_id=sid,
            category=category,
            tag=tag,
            lane=m.Lane(profile.lane),
            profile_key=profile_key,
            symbol=symbol,
            contract=contract,
            entry_ts=now,
            entry_fill=entry_fill,
            initial_opt_sl=init_sl,
            current_opt_sl=init_sl,
            opt_risk_pts=opt_risk_pts,
            underlying_entry=underlying_px,
            underlying_sl=u_sl,
            peak_bid=entry_fill,
            last_live_bid=entry_fill,
            entry_charges_inr=entry_chg,
            session_bucket=clock.classify_session_bucket(profile.exchange, now),
            entry_iv=float(quote.iv) if quote.iv else None,
            detail=detail,
        )
        self.open_shadows[sid] = pos
        self._daily_counts[(tag, symbol)] = self._daily_counts.get((tag, symbol), 0) + 1
        self.persist_state()
        return pos

    def spawn_blocked_ghost(
        self,
        filter_reason: str,
        profile_key: str,
        symbol: str,
        side: m.Side,
        bar_ts: datetime,
        underlying_px: float,
        atr_val: float,
        contract: m.Contract,
        quote: m.Quote,
        now: datetime,
    ) -> Optional[ShadowPosition]:
        """Pillar B: Tracks a live-tick Ghost trade whenever a primary setup is blocked by a LIVE filter or risk gate."""
        if not cfg.SHADOW_GHOST_LAB_ENABLED:
            return None
        self._roll_day(now.date())
        dedupe_key = f"GHOST:{filter_reason}:{symbol}:{side.value}:{bar_ts.isoformat()}"
        if dedupe_key in self._seen_signals:
            return None
        pos = self._spawn_shadow(
            category="GHOST",
            tag=f"GHOST:{filter_reason}",
            profile_key=profile_key,
            symbol=symbol,
            side=side,
            underlying_px=underlying_px,
            atr_val=atr_val,
            contract=contract,
            quote=quote,
            now=now,
            detail=f"Blocked by {filter_reason}",
        )
        if pos is not None:
            self._seen_signals.add(dedupe_key)
            self.persist_state()
        return pos

    def evaluate_intrabar_ignition(
        self,
        profile_key: str,
        symbol: str,
        underlying_key: str,
        quote: m.Quote,
        md: MarketDataStore,
        resolver: InstrumentResolver,
        now: datetime,
    ) -> Optional[ShadowPosition]:
        """Zero-Lag Intrabar Early-Ignition (aligned to signal_timeframe_min bucket)."""
        if not cfg.SHADOW_STRATEGY_LAB_ENABLED:
            return None
        self._roll_day(now.date())
        profile = cfg.PROFILES[profile_key]
        hm = clock.hhmm(now)
        start_hm, end_hm = clock.effective_entry_window(profile, now)
        if profile.exchange == "MCX_FO" and cfg.SHADOW_MCX_FULL_DAY_ENABLED:
            start_hm = cfg.SHADOW_MCX_FULL_DAY_START_HHMM
        if hm < start_hm or hm > end_hm:
            return None

        strat_tag = (
            "MCX_CRUDE_OFI_IGNITION"
            if profile_key == "CRUDEOIL"
            else ("MCX_NG_OFI_IGNITION" if profile_key == "NATGASMINI" else "NSE_OFI_EARLY_IGNITION")
        )
        if self._has_open(strat_tag, symbol):
            return None

        snap = md.snapshot(underlying_key, profile.signal_timeframe_min)
        if snap.atr14 <= 0 or snap.bars_count < 15:
            return None
        if (snap.adx14 > 0 and snap.adx14 < profile.adx_min) or (
            profile_key == "NSE_STOCK" and snap.er_13 < cfg.IGNITION_ER_MIN
        ):
            return None
        micro = md.microstructure(underlying_key)
        if micro.ticks_seen < 5:
            return None

        ltp = quote.ltp
        ref_vwap = micro.atp if micro.atp > 0 else snap.vwap
        if ltp <= 0 or ref_vwap <= 0 or abs(ltp - ref_vwap) > profile.max_vwap_ext_atr * snap.atr14:
            return None

        key = (symbol, now.date())
        hi_levels = [v for v in (snap.pdh,) if v > 0]
        lo_levels = [v for v in (snap.pdl,) if v > 0]
        if profile_key == "CRUDEOIL" and key in self._mcx_asia_range:
            hi_levels.append(self._mcx_asia_range[key][0])
            lo_levels.append(self._mcx_asia_range[key][1])
        elif profile_key == "NSE_STOCK" and key in self._nse_orb30:
            hi_levels.append(self._nse_orb30[key][0])
            lo_levels.append(self._nse_orb30[key][1])
        dh, dl = md.donchian_levels(underlying_key, profile.signal_timeframe_min, profile.breakout_lookback, include_latest=True)
        if dh > 0:
            hi_levels.append(dh)
        if dl > 0:
            lo_levels.append(dl)

        side: Optional[m.Side] = None
        lvl_hit = 0.0
        max_ext = cfg.EARLY_IGNITION_MAX_EXT_ATR * snap.atr14

        if (
            micro.ofi_z >= cfg.OFI_IGNITION_Z_MIN
            and micro.tape_delta_60s > 0
            and micro.micro_skew_avg >= cfg.MICRO_SKEW_IGNITION_MIN
            and ltp > ref_vwap
        ):
            for lvl in hi_levels:
                ext = ltp - lvl
                if 0.0 < ext <= max_ext:
                    side = m.Side.CE
                    lvl_hit = lvl
                    break
        elif (
            micro.ofi_z <= -cfg.OFI_IGNITION_Z_MIN
            and micro.tape_delta_60s < 0
            and micro.micro_skew_avg <= -cfg.MICRO_SKEW_IGNITION_MIN
            and ltp < ref_vwap
        ):
            for lvl in lo_levels:
                ext = lvl - ltp
                if 0.0 < ext <= max_ext:
                    side = m.Side.PE
                    lvl_hit = lvl
                    break

        if side is None:
            return None

        if profile_key == "NSE_STOCK":
            rs = md.relative_strength_vs(underlying_key, cfg.NIFTY_SPOT_KEY, 15)
            if rs is None or (side == m.Side.CE and rs < cfg.NSE_RS_MIN_DIFF_PCT) or (side == m.Side.PE and rs > -cfg.NSE_RS_MIN_DIFF_PCT):
                return None

        tf = max(1, profile.signal_timeframe_min)
        bucket_min = (now.minute // tf) * tf
        dedupe = f"{strat_tag}:{symbol}:{side.value}:{now.date().isoformat()}:{now.hour:02d}{bucket_min:02d}"
        if dedupe in self._seen_signals:
            return None

        expiry = resolver.nearest_valid_expiry(symbol, profile.min_dte_trading_days, now.date())
        if expiry is None:
            return None
        atm, itm1 = resolver.resolve_strikes(symbol, ltp, side, expiry)
        for cand in (atm, itm1):
            if cand is None:
                continue
            oq = md.latest_quote(cand.instrument_key)
            if oq is None or shadow_entry_price(profile, cand, oq, now) is None:
                continue
            if oq.atp > 0 and oq.ltp > 0 and oq.ltp < oq.atp * 0.98:
                continue
            flow = analyze_orderbook(oq)
            if flow.has_depth and (flow.is_spoofed_book or flow.is_evaporating_bid):
                continue
            self._seen_signals.add(dedupe)
            return self._spawn_shadow(
                category="STRATEGY",
                tag=strat_tag,
                profile_key=profile_key,
                symbol=symbol,
                side=side,
                underlying_px=ltp,
                atr_val=snap.atr14,
                contract=cand,
                quote=oq,
                now=now,
                detail=f"ofi_z={micro.ofi_z:+.2f} skew={micro.micro_skew_avg:+.2f} lvl={lvl_hit:.1f}",
            )
        return None

    def evaluate_alternative_strategies(
        self,
        profile_key: str,
        symbol: str,
        underlying_key: str,
        bar: m.Bar,
        md: MarketDataStore,
        resolver: InstrumentResolver,
        now: datetime,
    ) -> List[ShadowPosition]:
        """Pillar A: Evaluates market-native shadow strategies strictly matched to CRUDEOIL, NATGASMINI, or NSE_STOCK."""
        if not cfg.SHADOW_STRATEGY_LAB_ENABLED:
            return []
        self._roll_day(now.date())
        profile = cfg.PROFILES[profile_key]
        if bar.timeframe_min != profile.signal_timeframe_min:
            return []
        series = md._series.get((underlying_key, bar.timeframe_min))
        self._update_session_ranges(profile_key, symbol, bar, list(series.bars) if series is not None else None)

        hm = clock.hhmm(now)
        entry_start, entry_end = clock.effective_entry_window(profile, now)
        if profile.exchange == "MCX_FO" and cfg.SHADOW_MCX_FULL_DAY_ENABLED:
            entry_start = cfg.SHADOW_MCX_FULL_DAY_START_HHMM
        if hm < entry_start or hm > entry_end:
            return []

        snap = md.snapshot(underlying_key, bar.timeframe_min, closed=True)
        if snap.atr14 <= 0 or snap.prev_bar is None or snap.bars_count < 15:
            return []

        allowed = set(cfg.SHADOW_STRATEGIES_BY_PROFILE.get(profile_key, ()))
        if not allowed:
            return []

        triggers: List[Tuple[str, m.Side, str]] = []
        recent = list(series.bars)[-16:] if series is not None else []
        key = (symbol, bar.ts.date())
        lookback = profile.breakout_lookback

        # A1. MCX CRUDE OIL NATIVE STRATEGIES
        if profile_key == "CRUDEOIL":
            if "MCX_ASIA_RANGE_BO" in allowed:
                asia = self._mcx_asia_range.get(key)
                if asia is not None and bar.body_ratio >= 0.45 and snap.vol_ratio >= 1.25:
                    a_hi, a_lo = asia
                    if bar.close > a_hi and snap.prev_bar.close <= a_hi and bar.close > snap.vwap:
                        triggers.append(("MCX_ASIA_RANGE_BO", m.Side.CE, f"asia_hi={a_hi:.1f} vol={snap.vol_ratio:.1f}x"))
                    elif bar.close < a_lo and snap.prev_bar.close >= a_lo and bar.close < snap.vwap:
                        triggers.append(("MCX_ASIA_RANGE_BO", m.Side.PE, f"asia_lo={a_lo:.1f} vol={snap.vol_ratio:.1f}x"))

            open_time = now.replace(hour=entry_start // 100, minute=entry_start % 100, second=0, microsecond=0)
            if "MCX_US_VWAP_PULLBACK" in allowed and now >= open_time + timedelta(minutes=30):
                s60 = md.snapshot(underlying_key, 60)
                htf_up = s60.bars_count >= 10 and s60.ema_fast >= s60.ema_slow
                htf_dn = s60.bars_count >= 10 and s60.ema_fast <= s60.ema_slow
                if snap.ema_fast > snap.ema_slow and htf_up and bar.low <= max(snap.vwap, snap.ema_fast) and bar.close > max(snap.vwap, snap.ema_fast) and bar.close > bar.open and bar.body_ratio >= 0.45:
                    triggers.append(("MCX_US_VWAP_PULLBACK", m.Side.CE, f"vwap={snap.vwap:.1f} ema9={snap.ema_fast:.1f}"))
                elif snap.ema_fast < snap.ema_slow and htf_dn and bar.high >= min(snap.vwap, snap.ema_fast) and bar.close < min(snap.vwap, snap.ema_fast) and bar.close < bar.open and bar.body_ratio >= 0.45:
                    triggers.append(("MCX_US_VWAP_PULLBACK", m.Side.PE, f"vwap={snap.vwap:.1f} ema9={snap.ema_fast:.1f}"))

            if "MCX_COIL_IGNITION" in allowed:
                dh, dl = md.donchian_levels(underlying_key, bar.timeframe_min, lookback)
                if dh > dl > 0 and snap.er_13 >= cfg.IGNITION_ER_MIN and (dh - dl) <= 2.2 * snap.atr14 and bar.body_ratio >= 0.45:
                    if bar.close > dh and bar.close > snap.vwap:
                        triggers.append(("MCX_COIL_IGNITION", m.Side.CE, f"er={snap.er_13:.2f} dh={dh:.1f}"))
                    elif bar.close < dl and bar.close < snap.vwap:
                        triggers.append(("MCX_COIL_IGNITION", m.Side.PE, f"er={snap.er_13:.2f} dl={dl:.1f}"))

        # A2. MCX NATURAL GAS MINI NATIVE STRATEGIES
        elif profile_key == "NATGASMINI":
            if "MCX_NG_VWAP_SWEEP" in allowed and len(recent) >= 5 and bar.body_ratio >= 0.45 and snap.vol_ratio >= 1.35 and snap.vwap > 0:
                prior3 = recent[-4:-1]
                if bar.close > snap.vwap and all(b.close < snap.vwap for b in prior3):
                    triggers.append(("MCX_NG_VWAP_SWEEP", m.Side.CE, f"vwap={snap.vwap:.2f} vol={snap.vol_ratio:.1f}x"))
                elif bar.close < snap.vwap and all(b.close > snap.vwap for b in prior3):
                    triggers.append(("MCX_NG_VWAP_SWEEP", m.Side.PE, f"vwap={snap.vwap:.2f} vol={snap.vol_ratio:.1f}x"))

            if "MCX_NG_RANGE_IGNITION" in allowed and snap.vol_ratio >= 1.50:
                dh5, dl5 = md.donchian_levels(underlying_key, bar.timeframe_min, lookback)
                if dh5 > dl5 > 0 and (dh5 - dl5) <= 2.0 * snap.atr14 and bar.body_ratio >= 0.45:
                    if bar.close > dh5 and bar.close > snap.vwap:
                        triggers.append(("MCX_NG_RANGE_IGNITION", m.Side.CE, f"dh5={dh5:.2f} vol={snap.vol_ratio:.1f}x"))
                    elif bar.close < dl5 and bar.close < snap.vwap:
                        triggers.append(("MCX_NG_RANGE_IGNITION", m.Side.PE, f"dl5={dl5:.2f} vol={snap.vol_ratio:.1f}x"))

            if "MCX_NG_EMA_PULLBACK" in allowed:
                if snap.ema_fast > snap.ema_slow and bar.low <= snap.ema_fast and bar.close > snap.ema_fast and bar.close > bar.open and bar.body_ratio >= 0.45:
                    triggers.append(("MCX_NG_EMA_PULLBACK", m.Side.CE, f"ema={snap.ema_fast:.2f}"))
                elif snap.ema_fast < snap.ema_slow and bar.high >= snap.ema_fast and bar.close < snap.ema_fast and bar.close < bar.open and bar.body_ratio >= 0.45:
                    triggers.append(("MCX_NG_EMA_PULLBACK", m.Side.PE, f"ema={snap.ema_fast:.2f}"))

        # A3. NSE TOP-10 SINGLE-STOCK NATIVE STRATEGIES
        elif profile_key == "NSE_STOCK":
            nif = md.snapshot(cfg.NIFTY_SPOT_KEY, 15)
            nif_ready = nif.bars_count >= 10
            nif_up = nif_ready and nif.ema_fast >= nif.ema_slow
            nif_dn = nif_ready and nif.ema_fast <= nif.ema_slow
            lunch_lo, lunch_hi = cfg.NSE_LUNCH_WINDOW_HHMM
            in_lunch = lunch_lo <= hm < lunch_hi

            if "NSE_RS_LEADER_BO" in allowed and not in_lunch:
                rs = md.relative_strength_vs(underlying_key, cfg.NIFTY_SPOT_KEY, bar.timeframe_min)
                dh, dl = md.donchian_levels(underlying_key, bar.timeframe_min, lookback)
                if rs is not None and bar.body_ratio >= 0.45 and snap.vol_ratio >= 1.30:
                    if rs >= cfg.NSE_RS_MIN_DIFF_PCT and nif_up and dh > 0 and bar.close > dh and bar.close > snap.vwap:
                        triggers.append(("NSE_RS_LEADER_BO", m.Side.CE, f"rs=+{rs:.2f}% dh={dh:.1f}"))
                    elif rs <= -cfg.NSE_RS_MIN_DIFF_PCT and nif_dn and dl > 0 and bar.close < dl and bar.close < snap.vwap:
                        triggers.append(("NSE_RS_LEADER_BO", m.Side.PE, f"rs={rs:.2f}% dl={dl:.1f}"))

            if "NSE_ORB_30M" in allowed and hm >= 945:
                orb = self._nse_orb30.get(key)
                if orb is not None and bar.body_ratio >= 0.45 and snap.vol_ratio >= 1.30:
                    orb_hi, orb_lo = orb
                    if bar.close > orb_hi and snap.prev_bar.close <= orb_hi and bar.close > snap.vwap and nif_up:
                        triggers.append(("NSE_ORB_30M", m.Side.CE, f"orb_hi={orb_hi:.1f}"))
                    elif bar.close < orb_lo and snap.prev_bar.close >= orb_lo and bar.close < snap.vwap and nif_dn:
                        triggers.append(("NSE_ORB_30M", m.Side.PE, f"orb_lo={orb_lo:.1f}"))

            if "NSE_GAP_AND_GO" in allowed and 930 <= hm <= 1130 and snap.daily_close > 0:
                f15 = self._nse_first15.get(key)
                if f15 is not None and bar.body_ratio >= 0.45:
                    f_hi, f_lo, f_open = f15
                    gap_pct = ((f_open - snap.daily_close) / snap.daily_close) * 100.0
                    if gap_pct >= cfg.NSE_GAP_MIN_PCT and bar.close > f_hi and bar.close > snap.vwap and nif_up:
                        triggers.append(("NSE_GAP_AND_GO", m.Side.CE, f"gap=+{gap_pct:.2f}% f15_hi={f_hi:.1f}"))
                    elif gap_pct <= -cfg.NSE_GAP_MIN_PCT and bar.close < f_lo and bar.close < snap.vwap and nif_dn:
                        triggers.append(("NSE_GAP_AND_GO", m.Side.PE, f"gap={gap_pct:.2f}% f15_lo={f_lo:.1f}"))

            if "NSE_VWAP_PULLBACK" in allowed and not in_lunch and hm >= 945:
                if snap.ema_fast > snap.ema_slow and nif_up and bar.low <= max(snap.vwap, snap.ema_fast) and bar.close > max(snap.vwap, snap.ema_fast) and bar.close > bar.open and bar.body_ratio >= 0.45:
                    triggers.append(("NSE_VWAP_PULLBACK", m.Side.CE, f"vwap={snap.vwap:.1f} ema9={snap.ema_fast:.1f}"))
                elif snap.ema_fast < snap.ema_slow and nif_dn and bar.high >= min(snap.vwap, snap.ema_fast) and bar.close < min(snap.vwap, snap.ema_fast) and bar.close < bar.open and bar.body_ratio >= 0.45:
                    triggers.append(("NSE_VWAP_PULLBACK", m.Side.PE, f"vwap={snap.vwap:.1f} ema9={snap.ema_fast:.1f}"))

        expiry = resolver.nearest_valid_expiry(symbol, profile.min_dte_trading_days, now.date())
        if expiry is None:
            return []

        spawned: List[ShadowPosition] = []
        for strat_tag, side, detail in triggers:
            dedupe = f"{strat_tag}:{symbol}:{side.value}:{bar.ts.isoformat()}"
            if dedupe in self._seen_signals:
                continue
            atm, itm1 = resolver.resolve_strikes(symbol, bar.close, side, expiry)
            chosen_c: Optional[m.Contract] = None
            chosen_q: Optional[m.Quote] = None
            for cand in (atm, itm1):
                if cand is None:
                    continue
                q = md.latest_quote(cand.instrument_key)
                if q is not None and shadow_entry_price(profile, cand, q, now) is not None:
                    chosen_c, chosen_q = cand, q
                    break
            if chosen_c is None or chosen_q is None:
                continue
            self._seen_signals.add(dedupe)
            sp = self._spawn_shadow(
                category="STRATEGY",
                tag=strat_tag,
                profile_key=profile_key,
                symbol=symbol,
                side=side,
                underlying_px=bar.close,
                atr_val=snap.atr14,
                contract=chosen_c,
                quote=chosen_q,
                now=now,
                detail=detail,
            )
            if sp is not None:
                spawned.append(sp)

        # Pillar A+: Plug-and-Play Shadow Challenger Cartridges (Delete-File Isolated)
        if self._cartridges:
            umicro = md.microstructure(underlying_key)
            dh_c, dl_c = md.donchian_levels(underlying_key, bar.timeframe_min, lookback)
            rs_c = md.relative_strength_vs(underlying_key, cfg.NIFTY_SPOT_KEY, 15) if profile.exchange == "NSE_FO" else None
            ema_bias = "BULL" if snap.ema_fast > snap.ema_slow else ("BEAR" if snap.ema_fast < snap.ema_slow else "FLAT")
            vwap_bias = "ABOVE" if (snap.vwap > 0 and bar.close > snap.vwap) else ("BELOW" if (snap.vwap > 0 and bar.close < snap.vwap) else "FLAT")
            vwap_ext = abs(bar.close - snap.vwap) / snap.atr14 if (snap.vwap > 0 and snap.atr14 > 0) else 0.0
            for cart_name, cart in list(self._cartridges.items()):
                if profile.lane not in getattr(cart, "lanes", ()):
                    continue
                if self._has_open(cart_name, symbol):
                    continue
                # Pre-resolve candidate option quote for the bar's directional bias
                pref_side = m.Side.CE if (bar.close >= snap.vwap and bar.close >= bar.open) else m.Side.PE
                atm_c, itm1_c = resolver.resolve_strikes(symbol, bar.close, pref_side, expiry)
                cand_c, cand_q = None, None
                for cand in (atm_c, itm1_c):
                    if cand is None:
                        continue
                    q = md.latest_quote(cand.instrument_key)
                    if q is not None and shadow_entry_price(profile, cand, q, now) is not None:
                        cand_c, cand_q = cand, q
                        break
                if cand_c is None or cand_q is None:
                    continue
                flow_c = analyze_orderbook(cand_q)
                c_state = {
                    "lane": profile.lane,
                    "profile_key": profile_key,
                    "symbol": symbol,
                    "er_13": snap.er_13,
                    "adx14": snap.adx14,
                    "atr14": snap.atr14,
                    "vwap": snap.vwap,
                    "vwap_ext_atr": vwap_ext,
                    "vol_ratio": snap.vol_ratio,
                    "body_ratio": bar.body_ratio,
                    "bar_open": bar.open,
                    "bar_close": bar.close,
                    "prev_close": snap.prev_bar.close if snap.prev_bar else bar.open,
                    "donchian_high": dh_c,
                    "donchian_low": dl_c,
                    "rs_vs_nifty_pct": rs_c,
                    "ofi_z": umicro.ofi_z,
                    "tape_delta_60s": umicro.tape_delta_60s,
                    "micro_skew": umicro.micro_skew_avg,
                    "ema_bias": ema_bias,
                    "vwap_bias": vwap_bias,
                    "opt_ltp": cand_q.ltp,
                    "opt_atp": cand_q.atp,
                    "bid_ask_ratio": flow_c.top3_flow_ratio if flow_c.has_depth else 1.0,
                    "is_spoofed_book": flow_c.is_spoofed_book,
                    "is_evaporating_bid": flow_c.is_evaporating_bid,
                    "cancel_ratio": 0.80 if flow_c.is_spoofed_book else 0.0,
                    "spread_pct": cand_q.rel_spread * 100.0,
                }
                try:
                    dec = cart.evaluate_entry(c_state)
                except Exception as exc:
                    log.warning("Shadow cartridge %s evaluate_entry failed for %s: %s", cart_name, symbol, exc)
                    continue
                if dec.action not in ("ENTER_CE", "ENTER_PE"):
                    continue
                c_side = m.Side.CE if dec.action == "ENTER_CE" else m.Side.PE
                if c_side != pref_side:
                    atm_s, itm1_s = resolver.resolve_strikes(symbol, bar.close, c_side, expiry)
                    cand_c, cand_q = None, None
                    for cand in (atm_s, itm1_s):
                        if cand is None:
                            continue
                        q = md.latest_quote(cand.instrument_key)
                        if q is not None and shadow_entry_price(profile, cand, q, now) is not None:
                            cand_c, cand_q = cand, q
                            break
                    if cand_c is None or cand_q is None:
                        continue
                dedupe = f"{cart_name}:{symbol}:{c_side.value}:{bar.ts.isoformat()}"
                if dedupe in self._seen_signals:
                    continue
                self._seen_signals.add(dedupe)
                sp = self._spawn_shadow(
                    category="STRATEGY",
                    tag=cart_name,
                    profile_key=profile_key,
                    symbol=symbol,
                    side=c_side,
                    underlying_px=bar.close,
                    atr_val=snap.atr14,
                    contract=cand_c,
                    quote=cand_q,
                    now=now,
                    detail=f"{dec.reason} conf={dec.confidence:.2f}",
                )
                if sp is not None:
                    spawned.append(sp)
        return spawned

    def _close_shadow(self, shadow_id: str, exit_bid: float, exit_reason: str, now: datetime) -> Dict[str, Any]:
        pos = self.open_shadows[shadow_id]
        profile = cfg.PROFILES[pos.profile_key]
        tick = pos.contract.tick_size
        exit_fill = max(tick, round(exit_bid - profile.exit_slip_ticks * tick, 4))
        units = pos.contract.lot_size
        sell_chg = compute_order_charges(pos.contract.exchange, "SELL", units, exit_fill)["total"]
        total_chg = round(pos.entry_charges_inr + sell_chg, 2)
        gross = round((exit_fill - pos.entry_fill) * units, 2)
        net = round(gross - total_chg, 2)
        net_r = round(net / max(1.0, pos.opt_risk_pts * units), 4)

        rec = {
            "shadow_id": pos.shadow_id,
            "category": pos.category,
            "tag": pos.tag,
            "lane": pos.lane.value,
            "session_bucket": pos.session_bucket,
            "profile_key": pos.profile_key,
            "symbol": pos.symbol,
            "trading_symbol": pos.contract.trading_symbol,
            "side": pos.contract.side.value,
            "entry_ts": pos.entry_ts.isoformat(),
            "exit_ts": now.isoformat(),
            "entry_fill": pos.entry_fill,
            "exit_fill": exit_fill,
            "opt_risk_pts": pos.opt_risk_pts,
            "exit_reason": exit_reason,
            "exit_stage": pos.exit_stage,
            "gross_pnl_inr": gross,
            "charges_inr": total_chg,
            "net_pnl_inr": net,
            "net_r": net_r,
            "mfe_r": round(pos.mfe_r, 4),
            "mae_r": round(pos.mae_r, 4),
            "bars_held": pos.bars_held,
            "detail": pos.detail,
            "strategy_version": cfg.STRATEGY_VERSION,
            "checkpoint": cfg.STRATEGY_CHECKPOINT,
        }
        target = self._entries_file if pos.category == "STRATEGY" else self._ghosts_file
        append_jsonl_locked(target, rec)
        cart = self._cartridges.get(pos.tag)
        if cart is not None:
            try:
                cart.record_outcome(net_r)
            except Exception as exc:
                log.warning("Shadow cartridge %s record_outcome failed: %s", pos.tag, exc)
        del self.open_shadows[shadow_id]
        self.persist_state()
        return rec

    def on_tick(
        self,
        instrument_key: str,
        live_bid: float,
        underlying_ltp: float,
        now: datetime,
        *,
        opt_micro: Optional[object] = None,
    ) -> List[Dict[str, Any]]:
        """Updates all open shadow positions watching instrument_key with full PositionManager exit parity."""
        if live_bid <= 0:
            return []
        closed_recs: List[Dict[str, Any]] = []
        for sid, pos in list(self.open_shadows.items()):
            if pos.contract.instrument_key != instrument_key:
                continue
            if pos.pending_exit_reason:
                closed_recs.append(self._close_shadow(sid, live_bid, pos.pending_exit_reason, now))
                continue
            profile = cfg.PROFILES[pos.profile_key]
            units = pos.contract.lot_size
            prior_floor = pos.current_opt_sl
            if pos.entry_iv is None and opt_micro is not None and getattr(opt_micro, "iv", None):
                pos.entry_iv = float(opt_micro.iv)

            est_sell = compute_order_charges(pos.contract.exchange, "SELL", units, live_bid)["total"]
            be_buf = exits.compute_be_buf_pts(
                pos.entry_charges_inr, est_sell, units, pos.contract.tick_size, profile.exit_slip_ticks
            )

            pos.mae_r = min(pos.mae_r, (live_bid - pos.entry_fill) / pos.opt_risk_pts)
            prev_bid = pos.last_live_bid
            conf_pk, new_last = exits.confirmed_peak(prev_bid, live_bid)
            pos.last_live_bid = new_last
            if conf_pk > pos.peak_bid:
                pos.peak_bid = conf_pk
                pos.bars_since_peak = 0
            pos.mfe_r = max(pos.mfe_r, (pos.peak_bid - pos.entry_fill) / pos.opt_risk_pts)

            if profile.use_unified_exit:
                stg, fl, rng = exits.compute_unified_floor(
                    pos.entry_fill, pos.peak_bid, pos.opt_risk_pts, be_buf, units, pos.contract.tick_size, profile,
                    prev_floor=pos.current_opt_sl if pos.active_rung >= 1 else 0.0,
                )
                if fl > pos.current_opt_sl:
                    pos.current_opt_sl = fl
                    pos.exit_stage = stg
                elif pos.exit_stage != "STAGE2_OFI_LOCK" and rng >= pos.active_rung:
                    pos.exit_stage = stg
                pos.active_rung = max(pos.active_rung, rng)
                tgt_px = exits.compute_unified_target_px(
                    pos.entry_fill, pos.opt_risk_pts, units, pos.contract.tick_size, profile, symbol=pos.symbol
                )
                if tgt_px > 0 and pos.peak_bid >= tgt_px and live_bid >= tgt_px:
                    pos.exit_stage = "STAGE3_PROFIT_TARGET"
                    closed_recs.append(self._close_shadow(sid, live_bid, "EXIT_PROFIT_TARGET", now))
                    continue
            else:
                stg, new_sl, new_rng, r3_exit = exits.evaluate_classic_three_rung(
                    pos.entry_fill, pos.peak_bid, live_bid, pos.opt_risk_pts, be_buf, pos.contract.tick_size, profile, pos.current_opt_sl, pos.active_rung
                )
                pos.exit_stage = stg
                pos.current_opt_sl = max(pos.current_opt_sl, new_sl)
                pos.active_rung = max(pos.active_rung, new_rng)
                if r3_exit is not None:
                    closed_recs.append(self._close_shadow(sid, live_bid, r3_exit, now))
                    continue

            # Dynamic Microstructure-Aware Profit Lock (Stage-2 85% lock >=1.50R + Mid-Zone G2R Shield >=0.70R & bid >= BE)
            if opt_micro is not None and ((pos.active_rung >= 2 and pos.mfe_r >= 1.50) or (pos.active_rung == 0 and pos.mfe_r >= 0.70)):
                dyn_stage, dyn_sl = exits.compute_dynamic_microstructure_floor(
                    entry_fill=pos.entry_fill,
                    confirmed_peak_bid=pos.peak_bid,
                    be_buf_pts=be_buf,
                    tick_size=pos.contract.tick_size,
                    active_rung=pos.active_rung,
                    prev_floor=pos.current_opt_sl,
                    ofi_z=float(getattr(opt_micro, "ofi_z", 0.0)),
                    micro_skew_avg=float(getattr(opt_micro, "micro_skew_avg", 0.0)),
                    top3_flow_ratio=float(getattr(opt_micro, "top3_flow_ratio", 1.0)),
                    mfe_r=pos.mfe_r,
                    executable_bid=live_bid,
                )
                if dyn_stage is not None and dyn_sl > pos.current_opt_sl:
                    pos.exit_stage = dyn_stage
                    pos.current_opt_sl = dyn_sl
                    if dyn_stage == "STAGE1_OFI_SHIELD":
                        pos.active_rung = max(pos.active_rung, 1)

            # Closed-loop Cartridge Exit Controller (if this shadow position belongs to a plug-and-play cartridge)
            cart = self._cartridges.get(pos.tag)
            if cart is not None:
                try:
                    unr_r = (live_bid - pos.entry_fill) / max(1e-6, pos.opt_risk_pts)
                    fee_r = be_buf / max(1e-6, pos.opt_risk_pts)
                    c_exit = cart.evaluate_exit({
                        "side": pos.contract.side.value,
                        "unrealized_r": unr_r,
                        "mfe_r": pos.mfe_r,
                        "bars_held": pos.bars_held,
                        "ofi_z": float(getattr(opt_micro, "ofi_z", 0.0)) if opt_micro is not None else 0.0,
                        "bid_ask_ratio": float(getattr(opt_micro, "top3_flow_ratio", 1.0)) if opt_micro is not None else 1.0,
                        "fee_r": fee_r,
                    })
                    if c_exit.action == "EXIT":
                        closed_recs.append(self._close_shadow(sid, live_bid, c_exit.reason or "EXIT_CARTRIDGE", now))
                        continue
                except Exception as exc:
                    log.warning("Shadow cartridge %s evaluate_exit failed for %s: %s", pos.tag, pos.symbol, exc)

            u_breached = underlying_ltp > 0 and (
                (pos.contract.side == m.Side.CE and underlying_ltp <= pos.underlying_sl)
                or (pos.contract.side == m.Side.PE and underlying_ltp >= pos.underlying_sl)
            )
            u_healthy = (underlying_ltp > 0) and (not u_breached)

            if underlying_ltp > 0 and exits.is_catastrophic_underlying_breach(
                pos.contract.side, underlying_ltp, pos.underlying_entry, pos.underlying_sl
            ):
                closed_recs.append(self._close_shadow(sid, live_bid, "EXIT_UNDERLYING_SL", now))
                continue

            repeated_stub = exits.is_micro_stub_glitch(prev_bid, pos.entry_fill, u_healthy)
            if exits.is_catastrophic_opt_breach(live_bid, pos.entry_fill, pos.opt_risk_pts, u_healthy and not repeated_stub):
                closed_recs.append(self._close_shadow(sid, live_bid, "EXIT_OPT_SL", now))
                continue

            if live_bid <= pos.current_opt_sl and not exits.is_micro_stub_glitch(live_bid, pos.entry_fill, u_healthy):
                pos.sl_breach_ticks += 1
                req_ticks = (
                    int(getattr(cfg, "PROFIT_LOCK_CONFIRM_TICKS", 1))
                    if pos.active_rung >= 1
                    else profile.opt_stop_confirm_ticks
                )
                deep_breach = exits.is_deep_sl_breach(
                    live_bid, pos.current_opt_sl, pos.opt_risk_pts, pos.entry_fill, u_healthy and not repeated_stub
                )
                if pos.sl_breach_ticks >= req_ticks or deep_breach:
                    if pos.active_rung == 0:
                        rsn = "EXIT_OPT_SL"
                    elif pos.exit_stage == "STAGE2_OFI_LOCK":
                        rsn = "EXIT_OFI_PROFIT_LOCK"
                    elif profile.use_unified_exit:
                        rsn = "EXIT_PROFIT_LOCK" if pos.exit_stage == "STAGE2_UNIFIED_TRAIL" else "EXIT_GREEN_SHIELD"
                    else:
                        rsn = f"EXIT_RUNG{pos.active_rung}_FLOOR"
                    closed_recs.append(self._close_shadow(sid, live_bid, rsn, now))
                    continue
            else:
                pos.sl_breach_ticks = max(0, pos.sl_breach_ticks - 1)

            if pos.active_rung == 0 and u_breached and live_bid < pos.entry_fill:
                pos.u_sl_breach_ticks += 1
                if pos.u_sl_breach_ticks >= 2:
                    closed_recs.append(self._close_shadow(sid, live_bid, "EXIT_UNDERLYING_SL", now))
            else:
                pos.u_sl_breach_ticks = 0
            if sid in self.open_shadows and pos.current_opt_sl > prior_floor:
                self.persist_state()
        return closed_recs

    def on_5m_bar_close(
        self,
        instrument_key: str,
        live_bid: float,
        now: datetime,
        *,
        live_iv: Optional[float] = None,
        shadow_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        closed_recs: List[Dict[str, Any]] = []
        if live_bid <= 0:
            return closed_recs
        for sid, pos in list(self.open_shadows.items()):
            if shadow_id is not None and sid != shadow_id:
                continue
            if pos.contract.instrument_key != instrument_key:
                continue
            profile = cfg.PROFILES[pos.profile_key]
            pos.bars_held += 1
            if pos.active_rung == 0:
                dt_rsn = exits.check_dead_trade_guard(
                    pos.bars_held, pos.mfe_r, live_bid, pos.entry_fill, pos.opt_risk_pts, profile
                )
                if dt_rsn:
                    closed_recs.append(self._close_shadow(sid, live_bid, dt_rsn, now))
                    continue
                iv_rsn = exits.check_iv_crush_stall(pos.bars_held, pos.mfe_r, pos.entry_iv, live_iv)
                if iv_rsn:
                    closed_recs.append(self._close_shadow(sid, live_bid, iv_rsn, now))
                    continue
                if pos.bars_held >= profile.stall_max_bars and (
                    pos.mfe_r < profile.stall_min_mfe_r or live_bid <= pos.entry_fill
                ):
                    closed_recs.append(self._close_shadow(sid, live_bid, "EXIT_STALL_TIME", now))
                    continue
            pos.bars_since_peak += 1
            if (
                profile.stagnation_tighten_bars > 0
                and pos.active_rung >= 1
                and pos.bars_since_peak >= profile.stagnation_tighten_bars
                and live_bid > pos.current_opt_sl
            ):
                cand_sl = round_to_tick((pos.current_opt_sl + live_bid) / 2.0, pos.contract.tick_size)
                if cand_sl > pos.current_opt_sl:
                    pos.current_opt_sl = cand_sl
            if sid in self.open_shadows:
                self.persist_state()
        return closed_recs

    def check_clock_exits(self, md: MarketDataStore, now: datetime) -> int:
        """Flattens shadow positions that hit EIA flatten window (PositionManager parity)."""
        closed = 0
        for sid, pos in list(self.open_shadows.items()):
            if clock.is_eia_flatten_window(pos.symbol, now, active_rung=pos.active_rung):
                q = md.latest_quote(pos.contract.instrument_key)
                px = book_price(q, pos.contract, m.OrderSide.SELL, 1) if q and q.is_fresh(now, cfg.MAX_FEED_AGE_SEC) else None
                if px is None:
                    pos.pending_exit_reason = "EXIT_EIA_FLATTEN"
                    self.persist_state()
                    continue
                self._close_shadow(sid, px, "EXIT_EIA_FLATTEN", now)
                closed += 1
        return closed

    def flatten_all(
        self,
        reason: str,
        md: MarketDataStore,
        now: datetime,
        lane_filter: Optional[m.Lane] = None,
        *,
        force_mark: bool = False,
    ) -> int:
        closed = 0
        for sid, pos in list(self.open_shadows.items()):
            if lane_filter is not None and pos.lane != lane_filter:
                continue
            q = md.latest_quote(pos.contract.instrument_key)
            px = book_price(q, pos.contract, m.OrderSide.SELL, 1) if q and q.is_fresh(now, cfg.MAX_FEED_AGE_SEC) else None
            if px is None:
                if force_mark and pos.last_live_bid > 0:
                    px = pos.last_live_bid
                else:
                    pos.pending_exit_reason = reason
                    self.persist_state()
                    continue
            self._close_shadow(sid, px, reason, now)
            closed += 1
        return closed


def _summarize_jsonl_by_tag(path: Path, lane_filter: str = "", *, exit_day: str = "") -> Dict[str, Dict[str, Any]]:
    if not path.is_file():
        return {}
    buckets: Dict[str, List[Dict[str, Any]]] = {}
    lf = lane_filter.strip().upper()
    for ln in path.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        try:
            rec = json.loads(ln)
            if exit_day and str(rec.get("exit_ts", ""))[:10] != exit_day:
                continue
            if lf and lf != "ALL" and str(rec.get("lane", "")).upper() != lf:
                continue
            buckets.setdefault(str(rec.get("tag", "UNKNOWN")), []).append(rec)
        except Exception as exc:
            log.warning("Skipping malformed shadow record in %s: %s", path, exc)
            continue
    out: Dict[str, Dict[str, Any]] = {}
    for tag, rows in sorted(buckets.items()):
        n = len(rows)
        wins = sum(1 for r in rows if float(r.get("net_pnl_inr", 0.0)) > 0)
        net_sum = sum(float(r.get("net_pnl_inr", 0.0)) for r in rows)
        gw = sum(float(r.get("net_pnl_inr", 0.0)) for r in rows if float(r.get("net_pnl_inr", 0.0)) > 0)
        gl = sum(abs(float(r.get("net_pnl_inr", 0.0))) for r in rows if float(r.get("net_pnl_inr", 0.0)) < 0)
        avg_r = sum(float(r.get("net_r", 0.0)) for r in rows) / max(1, n)
        avg_mfe = sum(float(r.get("mfe_r", 0.0)) for r in rows) / max(1, n)
        pf = round(gw / gl, 2) if gl > 0 else (99.0 if gw > 0 else 0.0)
        lanes = sorted({str(r.get("lane", "")) for r in rows if r.get("lane")})
        out[tag] = {
            "lane": lanes[0] if len(lanes) == 1 else ", ".join(lanes),
            "trades": n,
            "wins": wins,
            "win_rate_pct": round((wins / max(1, n)) * 100.0, 1),
            "net_pnl_inr": round(net_sum, 2),
            "avg_r": round(avg_r, 3),
            "avg_mfe_r": round(avg_mfe, 2),
            "profit_factor": pf,
        }
    return out


def summarize_shadow_strategies(reports_dir: Optional[Path] = None, lane_filter: str = "", *, exit_day: str = "") -> Dict[str, Dict[str, Any]]:
    rdir = reports_dir or cfg.REPORTS_DIR
    return _summarize_jsonl_by_tag(rdir / "shadow_entries.jsonl", lane_filter=lane_filter, exit_day=exit_day)


def summarize_shadow_ghosts(reports_dir: Optional[Path] = None, lane_filter: str = "", *, exit_day: str = "") -> Dict[str, Dict[str, Any]]:
    rdir = reports_dir or cfg.REPORTS_DIR
    return _summarize_jsonl_by_tag(rdir / "shadow_ghosts.jsonl", lane_filter=lane_filter, exit_day=exit_day)


def summarize_shadow_sessions(reports_dir: Optional[Path] = None, lane_filter: str = "", *, exit_day: str = "") -> Dict[str, Dict[str, Any]]:
    """Groups closed Shadow Lab entries by (lane, session_bucket)."""
    rdir = reports_dir or cfg.REPORTS_DIR
    path = rdir / "shadow_entries.jsonl"
    if not path.is_file():
        return {}
    buckets: Dict[str, List[Dict[str, Any]]] = {}
    lf = lane_filter.strip().upper()
    for ln in path.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        try:
            rec = json.loads(ln)
            if exit_day and str(rec.get("exit_ts", ""))[:10] != exit_day:
                continue
            lane = str(rec.get("lane", "UNKNOWN")).upper()
            if lf and lf != "ALL" and lane != lf:
                continue
            sess = str(rec.get("session_bucket", "UNKNOWN")).upper()
            buckets.setdefault(f"{lane} | {sess}", []).append(rec)
        except Exception as exc:
            log.warning("Skipping malformed shadow session record in %s: %s", path, exc)
            continue
    out: Dict[str, Dict[str, Any]] = {}
    for key, rows in sorted(buckets.items()):
        n = len(rows)
        wins = sum(1 for r in rows if float(r.get("net_pnl_inr", 0.0)) > 0)
        net_sum = sum(float(r.get("net_pnl_inr", 0.0)) for r in rows)
        gw = sum(float(r.get("net_pnl_inr", 0.0)) for r in rows if float(r.get("net_pnl_inr", 0.0)) > 0)
        gl = sum(abs(float(r.get("net_pnl_inr", 0.0))) for r in rows if float(r.get("net_pnl_inr", 0.0)) < 0)
        avg_r = sum(float(r.get("net_r", 0.0)) for r in rows) / max(1, n)
        avg_mfe = sum(float(r.get("mfe_r", 0.0)) for r in rows) / max(1, n)
        pf = round(gw / gl, 2) if gl > 0 else (99.0 if gw > 0 else 0.0)
        lane_part, sess_part = key.split(" | ", 1)
        out[key] = {
            "lane": lane_part,
            "session_bucket": sess_part,
            "trades": n,
            "wins": wins,
            "win_rate_pct": round((wins / max(1, n)) * 100.0, 1),
            "net_pnl_inr": round(net_sum, 2),
            "avg_r": round(avg_r, 3),
            "avg_mfe_r": round(avg_mfe, 2),
            "profit_factor": pf,
        }
    return out
