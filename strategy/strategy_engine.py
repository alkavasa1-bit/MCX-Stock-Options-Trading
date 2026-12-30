"""Deterministic 9-gate entry decision engine with Filter Governance (LIVE / SHADOW /
OFF), orthogonal v4.9 setups, and automatic trade provenance tracking.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
import logging
from pathlib import Path
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from core import clock
from core import config as cfg
from core.io_utils import append_jsonl_locked
from core import models as m
from core.pricing import (
    compute_opt_risk_pts,
    compute_structural_risk_pts,
    effective_quote_max_age,
    max_chase_pts,
    score_strike_candidate,
    shadow_entry_price,
    upstox_order_quantity,
)
from core.provenance import build_entry_params_snapshot, provenance_fields
from execution.risk_manager import RiskManager
from feed.instrument_resolver import InstrumentResolver
from feed.market_data import IndicatorSnapshot, MarketDataStore


log = logging.getLogger("expansion.strategy")


class StrategyEngine:
    """Evaluates G1..G9 + Filter Governance (LIVE/SHADOW/OFF) sequentially on completed
    15m/5m bars.
    """

    def __init__(
        self,
        market_data: MarketDataStore,
        resolver: InstrumentResolver,
        risk_manager: RiskManager,
        reports_dir: Optional[Path] = None,
        shadow_lab: Optional[Any] = None,
        broker_api: Optional[Any] = None,
    ) -> None:
        self.md = market_data
        self.resolver = resolver
        self.risk = risk_manager
        self.reports_dir = reports_dir or cfg.REPORTS_DIR
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        self.shadow_lab = shadow_lab
        self.broker_api = broker_api
        self._seen_keys: Set[str] = set()
        self._greek_lock = threading.Lock()
        self._greek_forbidden: bool = False
        self._greek_backoff_until_mono: float = 0.0
        self._greek_miss_cache: Dict[str, float] = {}
        self._greek_cache: Dict[str, Tuple[float, float]] = {}
        self._greek_inflight: Set[str] = set()

    def _prefetch_option_greeks_async(self, instrument_keys: List[str]) -> None:
        """Fetches Upstox V3 option Greeks in non-blocking batches of up to 50 keys
        outside `_state_lock`, populating `_greek_cache` (15s TTL) for subsequent ticks.
        """
        if self.broker_api is None or not hasattr(self.broker_api, "get_option_greek"):
            return
        now_m = time.monotonic()
        with self._greek_lock:
            if self._greek_forbidden or now_m < self._greek_backoff_until_mono:
                return
            to_fetch = [
                k
                for k in dict.fromkeys(instrument_keys)
                if k
                and k not in self._greek_inflight
                and now_m >= self._greek_miss_cache.get(k, 0.0)
                and now_m >= self._greek_cache.get(k, (0.0, 0.0))[1]
            ]
            if not to_fetch:
                return
            self._greek_inflight.update(to_fetch)

        def _worker(keys: List[str]) -> None:
            try:
                for idx in range(0, len(keys), 50):
                    batch = keys[idx : idx + 50]
                    try:
                        resp = self.broker_api.get_option_greek(
                            batch, max_attempts=1, timeout_sec=2.5
                        )
                    except TypeError:
                        resp = self.broker_api.get_option_greek(batch)
                    data = resp.get("data", {}) if isinstance(resp, dict) else {}
                    done_m = time.monotonic()
                    with self._greek_lock:
                        if len(self._greek_cache) > 512:
                            self._greek_cache.clear()
                        if len(self._greek_miss_cache) > 512:
                            self._greek_miss_cache.clear()
                        for k in batch:
                            entry = data.get(k) if isinstance(data, dict) else None
                            if (
                                entry is None
                                and isinstance(data, dict)
                                and len(batch) == 1
                                and data
                            ):
                                entry = next(iter(data.values()), None)
                            if isinstance(entry, dict) and entry.get("delta") is not None:
                                d_val = abs(float(entry["delta"]))
                                if d_val > 0:
                                    self._greek_cache[k] = (d_val, done_m + 15.0)
                                    self._greek_miss_cache.pop(k, None)
                                    continue
                            self._greek_miss_cache[k] = done_m + 30.0
            except Exception as exc:
                err_m = time.monotonic()
                with self._greek_lock:
                    if type(exc).__name__ == "BrokerForbiddenError" or getattr(
                        exc, "status_code", None
                    ) == 403:
                        self._greek_forbidden = True
                        log.warning(
                            "Upstox /v3/market-quote/option-greek returned HTTP 403; "
                            "disabling REST greek lookups for session"
                        )
                    else:
                        self._greek_backoff_until_mono = err_m + 60.0
                        log.debug(
                            "Option greek batch prefetch failed for %d keys (60s backoff): %s",
                            len(keys),
                            exc,
                        )
            finally:
                with self._greek_lock:
                    self._greek_inflight.difference_update(keys)

        threading.Thread(
            target=_worker, args=(to_fetch,), name="greek_prefetch", daemon=True
        ).start()

    def _resolve_live_delta(
        self,
        cand: m.Contract,
        q: m.Quote,
        *,
        allow_rest: bool = True,
    ) -> Optional[float]:
        """Returns live option abs(delta) from WS feed or async-cached Upstox V3 Option
        Greek API (never blocks `_state_lock` or the asyncio event loop with sync HTTP).
        """
        if q.delta is not None and abs(float(q.delta)) > 0:
            return abs(float(q.delta))
        now_m = time.monotonic()
        with self._greek_lock:
            cached = self._greek_cache.get(cand.instrument_key)
            if cached is not None and now_m < cached[1]:
                return cached[0]
        if allow_rest:
            self._prefetch_option_greeks_async([cand.instrument_key])
        return None

    def prune_seen_keys(self, keep_date_iso: str) -> None:
        """Clears prior-day deduplication keys during daily rollover."""
        self._seen_keys = {k for k in self._seen_keys if keep_date_iso in k}

    def confirm_signal_executed(self, sig_id: str) -> None:
        """Marks a deferred signal as executed after fill succeeds."""
        if sig_id:
            self._seen_keys.add(sig_id)

    def _maybe_spawn_ghost(
        self,
        filter_reason: str,
        profile_key: str,
        symbol: str,
        side: m.Side,
        bar: m.Bar,
        snap: IndicatorSnapshot,
        now: datetime,
        contract: Optional[m.Contract] = None,
        quote: Optional[m.Quote] = None,
        fallback_delta: Optional[float] = None,
        setup_reason: str = "",
    ) -> None:
        """Pillar B hook: spawns a live-tick Ghost trade when a valid setup is blocked
        by a
        LIVE filter/risk gate.
        """
        if self.shadow_lab is None or not cfg.SHADOW_GHOST_LAB_ENABLED:
            return
        profile = cfg.get_symbol_profile(symbol, profile_key)
        c_use, q_use = contract, quote
        delta_fb = fallback_delta
        if c_use is None or q_use is None:
            exp = (
                self.resolver.resolve_aligned_expiry(
                    symbol, profile.min_dte_trading_days, now.date()
                )
                if hasattr(self.resolver, "resolve_aligned_expiry")
                else self.resolver.nearest_valid_expiry(
                    symbol, profile.min_dte_trading_days, now.date()
                )
            )
            if exp is None:
                return
            atm, itm1 = self.resolver.resolve_strikes(symbol, bar.close, side, exp)
            for cand in (atm, itm1):
                if cand is None:
                    continue
                q = self.md.latest_quote(cand.instrument_key)
                if (
                    q is not None
                    and shadow_entry_price(profile, cand, q, now) is not None
                ):
                    c_use, q_use = cand, q
                    delta_fb = self._resolve_live_delta(cand, q, allow_rest=False)
                    break
        if c_use is None or q_use is None:
            return
        self.shadow_lab.spawn_blocked_ghost(
            filter_reason=filter_reason,
            profile_key=profile_key,
            symbol=symbol,
            side=side,
            bar_ts=bar.ts,
            underlying_px=bar.close,
            atr_val=snap.atr14,
            contract=c_use,
            quote=q_use,
            now=now,
            fallback_delta=delta_fb,
            setup_reason=setup_reason,
        )

    _DIAGNOSTIC_NO_SIGNAL_REASONS = frozenset(
        {
            "INDICATORS_UNREADY",
            "COUNTER_NIFTY_WEAK_RS",
            "WEAK_BODY",
            "LOW_VOL",
            "LOW_ADX",
        }
    )

    def _emit(self, ev: m.DecisionEvent) -> m.DecisionEvent:
        if (
            ev.status != m.DecisionStatus.NO_SIGNAL
            or ev.reason_code in self._DIAGNOSTIC_NO_SIGNAL_REASONS
        ):
            fp = self.reports_dir / f"decisions_{ev.ts.date().isoformat()}.jsonl"
            rec = {
                "ts": ev.ts.isoformat(),
                "lane": ev.lane.value,
                "symbol": ev.symbol,
                "bar_ts": ev.bar_ts.isoformat(),
                "status": ev.status.value,
                "reason_code": ev.reason_code,
                "detail": ev.detail,
                "signal_id": ev.signal_id,
                "shadow_tags": list(ev.shadow_tags),
                **provenance_fields(),
            }
            append_jsonl_locked(fp, rec)
        return ev

    @staticmethod
    def _apply_filter(
        filter_name: str,
        profile_key: str,
        triggered: bool,
        shadow_tags: List[str],
    ) -> bool:
        """Applies LIVE/SHADOW/OFF filter governance. Returns True if entry MUST be
        blocked.
        """
        if not triggered:
            return False
        mode = cfg.filter_action(filter_name, profile_key)
        if mode == "LIVE":
            return True
        if mode == "SHADOW":
            shadow_tags.append(filter_name)
        return False

    def _check_eligibility_gates(
        self,
        profile: cfg.AssetProfile,
        lane: m.Lane,
        symbol: str,
        underlying_key: str,
        bar: m.Bar,
        now: datetime,
        ws_connected: bool,
        last_tick_ts: Optional[datetime],
        feed_paused: bool,
    ) -> Tuple[Optional[m.DecisionEvent], Optional[IndicatorSnapshot]]:
        if bar.timeframe_min != profile.signal_timeframe_min:
            return (
                m.DecisionEvent(
                    now, lane, symbol, bar.ts, m.DecisionStatus.NO_SIGNAL, "WRONG_TF"
                ),
                None,
            )
        if feed_paused:
            return (
                self._emit(
                    m.DecisionEvent(
                        now,
                        lane,
                        symbol,
                        bar.ts,
                        m.DecisionStatus.REJECTED_ELIGIBILITY,
                        "FEED_PAUSED",
                    )
                ),
                None,
            )
        paused_syms = {str(s).upper() for s in getattr(cfg, "PAUSED_SYMBOLS", ())}
        if symbol.upper() in paused_syms:
            return (
                m.DecisionEvent(
                    now,
                    lane,
                    symbol,
                    bar.ts,
                    m.DecisionStatus.REJECTED_ELIGIBILITY,
                    "SYMBOL_PAUSED",
                ),
                None,
            )
        snap = self.md.snapshot(
            underlying_key, profile.signal_timeframe_min, closed=True
        )
        feed_age = (now - last_tick_ts).total_seconds() if last_tick_ts else 999.0
        u_quote = self.md.latest_quote(underlying_key)
        u_max_age = max(
            float(cfg.MAX_FEED_AGE_SEC),
            float(getattr(cfg, "BAR_CLOSE_MAX_LATE_SEC", 45.0)),
        )
        u_stale = u_quote is None or not u_quote.is_fresh(now, u_max_age)
        min_bars = (
            cfg.WARMUP_15M_BARS
            if profile.signal_timeframe_min == 15
            else cfg.WARMUP_5M_BARS
        )
        if (
            (not ws_connected)
            or feed_age > cfg.MAX_FEED_AGE_SEC
            or u_stale
            or snap.bars_count < min_bars
        ):
            u_age = (
                (now - u_quote.ts).total_seconds()
                if u_quote is not None
                else 999.0
            )
            stale_detail = (
                f"ws={int(ws_connected)} feed_age={feed_age:.1f}s "
                f"u_age={u_age:.1f}s u_snap={int(bool(u_quote and u_quote.is_snapshot))} "
                f"bars={snap.bars_count}/{min_bars}"
            )
            return (
                self._emit(
                    m.DecisionEvent(
                        now,
                        lane,
                        symbol,
                        bar.ts,
                        m.DecisionStatus.REJECTED_ELIGIBILITY,
                        "FEED_STALE",
                        detail=stale_detail,
                    )
                ),
                None,
            )
        hm = clock.hhmm(now)
        entry_start, entry_end = clock.effective_entry_window(profile, now, symbol=symbol)
        if hm < entry_start or hm > entry_end:
            return (
                m.DecisionEvent(
                    now,
                    lane,
                    symbol,
                    bar.ts,
                    m.DecisionStatus.REJECTED_ELIGIBILITY,
                    "OUTSIDE_WINDOW",
                ),
                None,
            )
        blackout = self._check_event_blackouts(profile, lane, symbol, bar, now)
        if blackout is not None:
            return blackout, None
        return None, snap

    def _check_event_blackouts(
        self,
        profile: cfg.AssetProfile,
        lane: m.Lane,
        symbol: str,
        bar: m.Bar,
        now: datetime,
    ) -> Optional[m.DecisionEvent]:
        if getattr(self.resolver, "is_bod_stale", lambda: False)():
            return self._emit(
                m.DecisionEvent(
                    now,
                    lane,
                    symbol,
                    bar.ts,
                    m.DecisionStatus.REJECTED_ELIGIBILITY,
                    "BOD_STALE",
                )
            )
        if profile.exchange == "MCX_FO" and clock.is_eia_blackout(symbol, now):
            return self._emit(
                m.DecisionEvent(
                    now,
                    lane,
                    symbol,
                    bar.ts,
                    m.DecisionStatus.REJECTED_ELIGIBILITY,
                    "EVENT_BLACKOUT",
                )
            )
        if profile.exchange == "NSE_FO":
            if self.resolver.is_in_fo_ban(symbol):
                return self._emit(
                    m.DecisionEvent(
                        now,
                        lane,
                        symbol,
                        bar.ts,
                        m.DecisionStatus.REJECTED_ELIGIBILITY,
                        "FNO_BAN",
                    )
                )
            if self.resolver.is_in_earnings_blackout(symbol, now.date()):
                return self._emit(
                    m.DecisionEvent(
                        now,
                        lane,
                        symbol,
                        bar.ts,
                        m.DecisionStatus.REJECTED_ELIGIBILITY,
                        "EARNINGS_BLACKOUT",
                    )
                )
        return None

    @staticmethod
    def _detect_pdhl(
        bar: m.Bar, ref_prev: m.Bar, snap: IndicatorSnapshot
    ) -> Optional[m.Side]:
        if snap.vwap <= 0 or snap.pdh <= 0 or snap.pdl <= 0:
            return None
        br = bar.bar_range
        ce_close_strong = br <= 0 or ((bar.close - bar.low) / br) >= 0.55
        pe_close_strong = br <= 0 or ((bar.high - bar.close) / br) >= 0.55
        if (
            bar.close > bar.open
            and ce_close_strong
            and bar.close > snap.pdh
            and ref_prev.close <= snap.pdh
            and bar.close > snap.vwap
        ):
            return m.Side.CE
        if (
            bar.close < bar.open
            and pe_close_strong
            and bar.close < snap.pdl
            and ref_prev.close >= snap.pdl
            and bar.close < snap.vwap
        ):
            return m.Side.PE
        return None

    @staticmethod
    def _detect_ema_pullback(
        bar: m.Bar, ref_prev: m.Bar, snap: IndicatorSnapshot
    ) -> Optional[m.Side]:
        """Controlled-body 2-bar anticipation pullback trigger (avoids chasing climax
        breakout bars above ref_prev.high / below ref_prev.low).
        """
        if snap.vwap <= 0 or snap.atr14 <= 0:
            return None
        br = bar.bar_range
        max_body = float(getattr(cfg, "EMA_PULLBACK_MAX_BODY_RATIO", 0.55))
        max_rng_atr = float(getattr(cfg, "EMA_PULLBACK_MAX_RANGE_ATR", 1.35))
        if br > max_rng_atr * snap.atr14 or bar.body_ratio >= max_body:
            return None
        prev_mid = (ref_prev.open + ref_prev.close) * 0.5
        ce_close_strong = br <= 0 or ((bar.close - bar.low) / br) >= 0.55
        pe_close_strong = br <= 0 or ((bar.high - bar.close) / br) >= 0.55
        ce_zone = max(snap.ema_fast, snap.vwap) + 0.15 * snap.atr14
        pe_zone = min(snap.ema_fast, snap.vwap) - 0.15 * snap.atr14
        if (
            snap.ema_fast > snap.ema_slow
            and bar.close > bar.open
            and ce_close_strong
            and bar.close > snap.ema_fast
            and bar.close > snap.vwap
            and bar.close > ref_prev.close
            and bar.close > prev_mid
            and (ref_prev.low <= ce_zone or bar.low <= ce_zone)
        ):
            return m.Side.CE
        if (
            snap.ema_fast < snap.ema_slow
            and bar.close < bar.open
            and pe_close_strong
            and bar.close < snap.ema_fast
            and bar.close < snap.vwap
            and bar.close < ref_prev.close
            and bar.close < prev_mid
            and (ref_prev.high >= pe_zone or bar.high >= pe_zone)
        ):
            return m.Side.PE
        return None

    def _detect_orb_5m(
        self,
        profile: cfg.AssetProfile,
        underlying_key: str,
        bar: m.Bar,
        ref_prev: m.Bar,
        snap: IndicatorSnapshot,
    ) -> Optional[m.Side]:
        """Opening Range Breakout (09:15-09:45 IST range, triggers 09:45-11:30 IST)."""
        if not underlying_key or snap.vwap <= 0 or snap.atr14 <= 0:
            return None
        hm = clock.hhmm(bar.ts)
        if not (945 <= hm <= 1130):
            return None
        or_h, or_l, n_bars = self.md.session_time_range(
            underlying_key,
            profile.signal_timeframe_min,
            bar.ts.date(),
            915,
            945,
            min_bars=4,
        )
        or_w = or_h - or_l
        if n_bars < 4 or or_w < 0.5 * snap.atr14 or or_w > 4.0 * snap.atr14:
            return None
        if snap.vol_ratio < max(1.15, profile.min_vol_ratio):
            return None
        br = bar.bar_range
        ce_strong = br <= 0 or ((bar.close - bar.low) / br) >= 0.55
        pe_strong = br <= 0 or ((bar.high - bar.close) / br) >= 0.55
        if (
            bar.close > bar.open
            and ce_strong
            and bar.close > or_h
            and ref_prev.close <= or_h
            and bar.close > snap.vwap
        ):
            return m.Side.CE
        if (
            bar.close < bar.open
            and pe_strong
            and bar.close < or_l
            and ref_prev.close >= or_l
            and bar.close < snap.vwap
        ):
            return m.Side.PE
        return None

    def _detect_nr_squeeze_bo(
        self,
        profile: cfg.AssetProfile,
        underlying_key: str,
        bar: m.Bar,
        snap: IndicatorSnapshot,
    ) -> Optional[m.Side]:
        """Volatility-compression box breakout (tight 6-bar coil -> expansion bar)."""
        if not underlying_key or snap.vwap <= 0 or snap.atr14 <= 0:
            return None
        max_sq_er = float(getattr(cfg, "NR_SQUEEZE_MAX_ER_13", 0.30))
        if float(snap.er_13) > max_sq_er:
            return None
        box_h, box_l, avg_rng = self.md.recent_bars_stats(
            underlying_key,
            profile.signal_timeframe_min,
            lookback=6,
            skip_latest=1,
            avg_range_n=4,
        )
        box_w = box_h - box_l
        if (
            box_w <= 0
            or box_w > 2.4 * snap.atr14
            or avg_rng <= 0
            or avg_rng > 0.90 * snap.atr14
        ):
            return None
        br = bar.bar_range
        if br < 0.90 * snap.atr14 or snap.vol_ratio < max(1.25, profile.min_vol_ratio):
            return None
        ce_strong = br <= 0 or ((bar.close - bar.low) / br) >= 0.55
        pe_strong = br <= 0 or ((bar.high - bar.close) / br) >= 0.55
        if (
            bar.close > bar.open
            and ce_strong
            and bar.close > box_h
            and bar.close > snap.vwap
            and snap.ema_fast >= snap.ema_slow
        ):
            return m.Side.CE
        if (
            bar.close < bar.open
            and pe_strong
            and bar.close < box_l
            and bar.close < snap.vwap
            and snap.ema_fast <= snap.ema_slow
        ):
            return m.Side.PE
        return None

    def _detect_us_range_bo(
        self,
        profile: cfg.AssetProfile,
        underlying_key: str,
        bar: m.Bar,
        ref_prev: m.Bar,
        snap: IndicatorSnapshot,
    ) -> Optional[m.Side]:
        """MCX Crude Oil DST-aware Pre-US (Asia+Europe) Range -> NYMEX/US Open breakout."""
        if not underlying_key or snap.vwap <= 0 or snap.atr14 <= 0:
            return None
        us_open = (
            cfg.MCX_ASIA_RANGE_END_HHMM_SUMMER
            if clock.is_us_dst(bar.ts)
            else cfg.MCX_ASIA_RANGE_END_HHMM_WINTER
        )
        hm = clock.hhmm(bar.ts)
        if not (us_open <= hm <= 2030):
            return None
        rng_h, rng_l, n_bars = self.md.session_time_range(
            underlying_key,
            profile.signal_timeframe_min,
            bar.ts.date(),
            900,
            us_open,
            min_bars=12,
        )
        if n_bars < 12 or (rng_h - rng_l) < 1.0 * snap.atr14:
            return None
        if snap.vol_ratio < max(1.15, profile.min_vol_ratio):
            return None
        br = bar.bar_range
        ce_strong = br <= 0 or ((bar.close - bar.low) / br) >= 0.55
        pe_strong = br <= 0 or ((bar.high - bar.close) / br) >= 0.55
        if (
            bar.close > bar.open
            and ce_strong
            and bar.close > rng_h
            and ref_prev.close <= rng_h
            and bar.close > snap.vwap
        ):
            return m.Side.CE
        if (
            bar.close < bar.open
            and pe_strong
            and bar.close < rng_l
            and ref_prev.close >= rng_l
            and bar.close < snap.vwap
        ):
            return m.Side.PE
        return None

    def _detect_sweep_vwap_trap(
        self,
        profile: cfg.AssetProfile,
        underlying_key: str,
        bar: m.Bar,
        snap: IndicatorSnapshot,
    ) -> Optional[m.Side]:
        """MCX NatGas 1-hour swing liquidity sweep + long-wick trap reversal."""
        if not underlying_key or snap.vwap <= 0 or snap.atr14 <= 0:
            return None
        if profile.adx_min > 0 and snap.er_13 < 0.22 and snap.adx14 < 12.0:
            return None
        sw_h, sw_l, _ = self.md.recent_bars_stats(
            underlying_key,
            profile.signal_timeframe_min,
            lookback=12,
            skip_latest=1,
        )
        br = bar.bar_range
        if sw_h <= sw_l or br <= 0 or snap.vol_ratio < max(1.20, profile.min_vol_ratio):
            return None
        lower_wick = (min(bar.open, bar.close) - bar.low) / br
        upper_wick = (bar.high - max(bar.open, bar.close)) / br
        ce_strong = ((bar.close - bar.low) / br) >= 0.55
        pe_strong = ((bar.high - bar.close) / br) >= 0.55
        max_vwap_atr = float(getattr(cfg, "SWEEP_TRAP_MAX_VWAP_ATR", 0.50))
        ce_reclaim = (
            bar.close >= snap.ema_fast
            or bar.close >= snap.vwap - max_vwap_atr * snap.atr14
        )
        pe_reclaim = (
            bar.close <= snap.ema_fast
            or bar.close <= snap.vwap + max_vwap_atr * snap.atr14
        )
        if (
            bar.low < sw_l
            and bar.close > sw_l
            and bar.close > bar.open
            and ce_strong
            and lower_wick >= 0.40
            and ce_reclaim
        ):
            return m.Side.CE
        if (
            bar.high > sw_h
            and bar.close < sw_h
            and bar.close < bar.open
            and pe_strong
            and upper_wick >= 0.40
            and pe_reclaim
        ):
            return m.Side.PE
        return None

    def _detect_failed_bo_rev(
        self,
        profile: cfg.AssetProfile,
        underlying_key: str,
        bar: m.Bar,
        ref_prev: m.Bar,
        snap: IndicatorSnapshot,
    ) -> Optional[m.Side]:
        """Failed-breakout reversal: sweeps PDL/PDH or 6-bar extreme and reclaims
        above/below the swept level, VWAP, and ref_prev extreme.
        """
        if not underlying_key or snap.vwap <= 0 or snap.atr14 <= 0:
            return None
        br = bar.bar_range
        if br <= 0 or snap.vol_ratio < max(1.10, profile.min_vol_ratio):
            return None
        box_h, box_l, _ = self.md.recent_bars_stats(
            underlying_key,
            profile.signal_timeframe_min,
            lookback=6,
            skip_latest=1,
        )
        ce_strong = ((bar.close - bar.low) / br) >= 0.55
        pe_strong = ((bar.high - bar.close) / br) >= 0.55
        low_levels = [lvl for lvl in (snap.pdl, box_l) if lvl > 0]
        high_levels = [lvl for lvl in (snap.pdh, box_h) if lvl > 0]
        ce_swept = any(bar.low < lvl and bar.close > lvl for lvl in low_levels)
        pe_swept = any(bar.high > lvl and bar.close < lvl for lvl in high_levels)
        if (
            ce_swept
            and bar.close > bar.open
            and ce_strong
            and bar.close > snap.vwap
            and bar.close > ref_prev.high
        ):
            return m.Side.CE
        if (
            pe_swept
            and bar.close < bar.open
            and pe_strong
            and bar.close < snap.vwap
            and bar.close < ref_prev.low
        ):
            return m.Side.PE
        return None

    @staticmethod
    def _effective_adx_min(profile: cfg.AssetProfile, now: datetime) -> float:
        hm = clock.hhmm(now)
        if profile.adx_lunch_min > 0 and 1130 <= hm < 1330:
            return max(profile.adx_min, profile.adx_lunch_min)
        return profile.adx_min

    def _eval_single_setup(
        self,
        setup_name: str,
        profile: cfg.AssetProfile,
        bar: m.Bar,
        ref_prev: m.Bar,
        snap: IndicatorSnapshot,
        adx_min: float,
        underlying_key: str = "",
    ) -> Optional[m.Side]:
        if setup_name == "ORB_SQUEEZE_BO":
            return self._detect_us_range_bo(
                profile, underlying_key, bar, ref_prev, snap
            ) or self._detect_nr_squeeze_bo(profile, underlying_key, bar, snap)
        if setup_name == "ORB_PDHL_BO":
            orb_side = self._detect_orb_5m(
                profile, underlying_key, bar, ref_prev, snap
            )
            if orb_side is not None:
                return orb_side
            if adx_min > 0 and snap.adx14 < adx_min:
                return None
            return self._detect_pdhl(bar, ref_prev, snap)
        if setup_name == "SWEEP_VWAP_TRAP":
            return self._detect_sweep_vwap_trap(profile, underlying_key, bar, snap)
        if setup_name == "FAILED_BO_REV":
            return self._detect_failed_bo_rev(
                profile, underlying_key, bar, ref_prev, snap
            )
        if setup_name == "EMA_PULLBACK":
            if adx_min > 0 and snap.adx14 < adx_min:
                return None
            return self._detect_ema_pullback(bar, ref_prev, snap)
        return None

    def _detect_all_eligible_setups(
        self,
        profile: cfg.AssetProfile,
        symbol: str,
        bar: m.Bar,
        ref_prev: m.Bar,
        snap: IndicatorSnapshot,
        adx_min: Optional[float] = None,
        underlying_key: str = "",
    ) -> Tuple[List[Tuple[m.Side, str]], bool, Optional[Tuple[str, str]]]:
        """Market-first setup routing across the 5 orthogonal v4.9 setups:
        ORB_SQUEEZE_BO, ORB_PDHL_BO, SWEEP_VWAP_TRAP, FAILED_BO_REV, EMA_PULLBACK.
        """
        adx_min = float(profile.adx_min if adx_min is None else adx_min)
        ordered_setups = (
            "ORB_SQUEEZE_BO",
            "ORB_PDHL_BO",
            "SWEEP_VWAP_TRAP",
            "FAILED_BO_REV",
            "EMA_PULLBACK",
        )
        sym_allowed = getattr(cfg, "SYMBOL_ALLOWED_SETUPS", {}).get(symbol)
        allowed = set(sym_allowed) if sym_allowed else set(profile.allowed_setups)

        matches: List[Tuple[m.Side, str]] = []
        low_adx_breakout = False
        for setup_name in ordered_setups:
            if allowed and setup_name not in allowed:
                continue
            side = self._eval_single_setup(
                setup_name,
                profile,
                bar,
                ref_prev,
                snap,
                adx_min,
                underlying_key=underlying_key,
            )
            if side is not None:
                matches.append((side, setup_name))
            elif (
                setup_name == "ORB_PDHL_BO"
                and adx_min > 0
                and snap.adx14 < adx_min
                and self._detect_pdhl(bar, ref_prev, snap) is not None
            ):
                low_adx_breakout = True

        if matches:
            return matches, False, None

        if low_adx_breakout:
            return [], True, None

        # Diagnostic classification only when zero eligible setups fired
        for setup_name in ordered_setups:
            if not (allowed and setup_name not in allowed):
                continue
            side = self._eval_single_setup(
                setup_name,
                profile,
                bar,
                ref_prev,
                snap,
                adx_min,
                underlying_key=underlying_key,
            )
            if side is not None:
                return [], False, ("SETUP_DISABLED", setup_name)
        return [], False, None

    def _check_nse_relative_strength(
        self,
        profile_key: str,
        lane: m.Lane,
        symbol: str,
        underlying_key: str,
        side: m.Side,
        bar: m.Bar,
        snap: IndicatorSnapshot,
        now: datetime,
        shadow_tags: Optional[List[str]] = None,
        emit_on_reject: bool = True,
        setup_reason: str = "",
    ) -> Optional[m.DecisionEvent]:
        nif = self.md.snapshot(cfg.NIFTY_SPOT_KEY, 15)
        if nif.bars_count < 21 or nif.ema_fast <= 0 or nif.ema_slow <= 0:
            return None
        rs_val = self.md.relative_strength_vs(underlying_key, cfg.NIFTY_SPOT_KEY, 15)
        if rs_val is None:
            return None
        tags = shadow_tags if shadow_tags is not None else []
        weak_ce = (
            side == m.Side.CE
            and nif.ema_fast < nif.ema_slow
            and rs_val < cfg.NSE_RS_MIN_DIFF_PCT
        )
        weak_pe = (
            side == m.Side.PE
            and nif.ema_fast > nif.ema_slow
            and rs_val > -cfg.NSE_RS_MIN_DIFF_PCT
        )
        if not (weak_ce or weak_pe):
            return None
        if not self._apply_filter("COUNTER_NIFTY_WEAK_RS", profile_key, True, tags):
            return None
        detail = (
            f"side=CE rs={rs_val:+.2f}%<{cfg.NSE_RS_MIN_DIFF_PCT:.2f}%"
            if weak_ce
            else f"side=PE rs={rs_val:+.2f}%>-{cfg.NSE_RS_MIN_DIFF_PCT:.2f}%"
        )
        ev = m.DecisionEvent(
            now,
            lane,
            symbol,
            bar.ts,
            m.DecisionStatus.NO_SIGNAL,
            "COUNTER_NIFTY_WEAK_RS",
            detail=detail,
        )
        if emit_on_reject:
            self._maybe_spawn_ghost(
                "COUNTER_NIFTY_WEAK_RS",
                profile_key,
                symbol,
                side,
                bar,
                snap,
                now,
                setup_reason=setup_reason,
            )
            return self._emit(ev)
        return ev

    def _check_post_setup_gates(
        self,
        profile_key: str,
        profile: cfg.AssetProfile,
        lane: m.Lane,
        symbol: str,
        underlying_key: str,
        side: m.Side,
        setup_reason: str,
        bar: m.Bar,
        snap: IndicatorSnapshot,
        now: datetime,
        shadow_tags: Optional[List[str]] = None,
        emit_on_reject: bool = True,
    ) -> Optional[m.DecisionEvent]:
        if profile.exchange == "NSE_FO" and setup_reason not in (
            "SWEEP_VWAP_TRAP",
            "FAILED_BO_REV",
        ):
            rs_ev = self._check_nse_relative_strength(
                profile_key,
                lane,
                symbol,
                underlying_key,
                side,
                bar,
                snap,
                now,
                shadow_tags=shadow_tags,
                emit_on_reject=emit_on_reject,
                setup_reason=setup_reason,
            )
            if rs_ev is not None:
                return rs_ev
        if setup_reason != "SWEEP_VWAP_TRAP" and bar.body_ratio < profile.min_body_ratio:
            ev = m.DecisionEvent(
                now,
                lane,
                symbol,
                bar.ts,
                m.DecisionStatus.NO_SIGNAL,
                "WEAK_BODY",
                detail=f"body={bar.body_ratio:.2f}<{profile.min_body_ratio:.2f}",
            )
            return self._emit(ev) if emit_on_reject else ev
        if snap.vol_ratio < profile.min_vol_ratio:
            ev = m.DecisionEvent(
                now,
                lane,
                symbol,
                bar.ts,
                m.DecisionStatus.NO_SIGNAL,
                "LOW_VOL",
                detail=f"vol={snap.vol_ratio:.2f}<{profile.min_vol_ratio:.2f}",
            )
            if emit_on_reject:
                self._maybe_spawn_ghost(
                    "LOW_VOL",
                    profile_key,
                    symbol,
                    side,
                    bar,
                    snap,
                    now,
                    setup_reason=setup_reason,
                )
                return self._emit(ev)
            return ev
        return None

    def evaluate_bar_close(
        self,
        profile_key: str,
        symbol: str,
        underlying_key: str,
        bar: m.Bar,
        now: datetime,
        ws_connected: bool,
        last_tick_ts: Optional[datetime],
        open_positions: Dict[str, m.Position],
        *,
        feed_paused: bool = False,
        fut_key: Optional[str] = None,
        defer_commit: bool = False,
    ) -> Tuple[Optional[m.DecisionEvent], Optional[m.Signal], Optional[m.RiskVerdict]]:
        profile = cfg.get_symbol_profile(symbol, profile_key)
        lane = m.Lane(profile.lane)
        shadow_tags: List[str] = []

        elig_ev, snap = self._check_eligibility_gates(
            profile,
            lane,
            symbol,
            underlying_key,
            bar,
            now,
            ws_connected,
            last_tick_ts,
            feed_paused,
        )
        if elig_ev is not None or snap is None:
            return elig_ev, None, None

        ref_prev = snap.prev_bar
        if snap.atr14 <= 0 or ref_prev is None:
            return (
                self._emit(
                    m.DecisionEvent(
                        now,
                        lane,
                        symbol,
                        bar.ts,
                        m.DecisionStatus.NO_SIGNAL,
                        "INDICATORS_UNREADY",
                        detail=f"bars={snap.bars_count} atr={snap.atr14:.2f}",
                    )
                ),
                None,
                None,
            )

        eff_adx_min = self._effective_adx_min(profile, now)
        matches, low_adx_breakout, disabled_match = (
            self._detect_all_eligible_setups(
                profile,
                symbol,
                bar,
                ref_prev,
                snap,
                eff_adx_min,
                underlying_key=underlying_key,
            )
        )
        if not matches:
            if low_adx_breakout:
                return (
                    self._emit(
                        m.DecisionEvent(
                            now,
                            lane,
                            symbol,
                            bar.ts,
                            m.DecisionStatus.NO_SIGNAL,
                            "LOW_ADX",
                            detail=f"adx={snap.adx14:.1f}<{eff_adx_min:.1f}",
                        )
                    ),
                    None,
                    None,
                )
            if disabled_match is not None:
                rsn_code, matched_setup = disabled_match
                return (
                    m.DecisionEvent(
                        now,
                        lane,
                        symbol,
                        bar.ts,
                        m.DecisionStatus.NO_SIGNAL,
                        rsn_code,
                        detail=matched_setup,
                    ),
                    None,
                    None,
                )
            return (
                m.DecisionEvent(
                    now, lane, symbol, bar.ts, m.DecisionStatus.NO_SIGNAL, "NO_TRIGGER"
                ),
                None,
                None,
            )

        side: Optional[m.Side] = None
        setup_reason = ""
        u_drift_5m_atr = 0.0
        first_reject_ev: Optional[m.DecisionEvent] = None
        first_reject_side: Optional[m.Side] = None
        first_reject_setup: str = ""
        for cand_side, cand_setup in matches:
            cand_tags: List[str] = []
            post_ev = self._check_post_setup_gates(
                profile_key,
                profile,
                lane,
                symbol,
                underlying_key,
                cand_side,
                cand_setup,
                bar,
                snap,
                now,
                shadow_tags=cand_tags,
                emit_on_reject=False,
            )
            if post_ev is not None:
                if first_reject_ev is None:
                    first_reject_ev = post_ev
                    first_reject_side = cand_side
                    first_reject_setup = cand_setup
                continue

            side = cand_side
            setup_reason = cand_setup
            shadow_tags = cand_tags
            u_drift_5m_atr = self._compute_pre_entry_drift(
                cand_side, bar, ref_prev, snap, setup_reason=cand_setup
            )
            break

        if side is None:
            if first_reject_ev is not None:
                if (
                    first_reject_side is not None
                    and first_reject_ev.reason_code
                    in ("COUNTER_NIFTY_WEAK_RS", "LOW_VOL")
                ):
                    self._maybe_spawn_ghost(
                        first_reject_ev.reason_code,
                        profile_key,
                        symbol,
                        first_reject_side,
                        bar,
                        snap,
                        now,
                        setup_reason=first_reject_setup,
                    )
                self._emit(first_reject_ev)
            return first_reject_ev, None, None

        tf_bucket = max(1, profile.signal_timeframe_min)
        norm_ts = bar.ts.replace(
            minute=(bar.ts.minute // tf_bucket) * tf_bucket, second=0, microsecond=0
        )
        sig_id = f"{lane.value}:{symbol}:{side.value}:{norm_ts.isoformat()}"
        if sig_id in self._seen_keys:
            return (
                m.DecisionEvent(
                    now,
                    lane,
                    symbol,
                    bar.ts,
                    m.DecisionStatus.NO_SIGNAL,
                    "DUPLICATE_BAR",
                ),
                None,
                None,
            )

        return self._finalize_entry(
            profile_key,
            symbol,
            side,
            bar,
            snap,
            setup_reason,
            sig_id,
            shadow_tags,
            open_positions,
            now,
            underlying_key=underlying_key,
            fut_key=fut_key,
            u_drift_5m_atr=u_drift_5m_atr,
            defer_commit=defer_commit,
        )

    def _build_entry_telemetry(
        self,
        profile_key: str,
        symbol: str,
        side: m.Side,
        underlying_key: str,
        fut_key: Optional[str],
        expiry: Any,
        underlying_ltp: float,
        chosen_contract: m.Contract,
        chosen_quote: m.Quote,
        *,
        now: Optional[datetime] = None,
        atr14: float = 0.0,
        opt_risk_pts: float = 0.0,
        snap: Optional[IndicatorSnapshot] = None,
        bar: Optional[m.Bar] = None,
    ) -> Dict[str, Any]:
        """Captures strictly observed OI, option-band, IV/Greeks, RS, and 1m/3m/5m
        pre-entry price-drift & microstructure telemetry (log-only, zero fabrication).
        """
        profile = cfg.get_symbol_profile(symbol, profile_key)
        oi_key = fut_key or (
            underlying_key if profile.exchange == "MCX_FO" and underlying_key else None
        )
        fut_oi: Optional[int] = None
        fut_oi_delta_5m: Optional[int] = None
        fut_oi_delta_15m: Optional[int] = None
        oi_regime: Optional[str] = None
        if oi_key:
            f_ms = self.md.microstructure(oi_key, now=now)
            f_q = self.md.latest_quote(oi_key)
            raw_foi = f_q.oi if (f_q is not None and f_q.oi > 0) else f_ms.oi
            if raw_foi > 0:
                fut_oi = int(raw_foi)
                if f_ms.ticks_seen >= 2 and f_ms.oi_delta_5m is not None:
                    fut_oi_delta_5m = int(f_ms.oi_delta_5m)
            fut_oi_delta_15m = f_ms.oi_delta_15m
            oi_regime = f_ms.oi_regime

        ce_band = self.resolver.resolve_strike_band(
            symbol, underlying_ltp, m.Side.CE, expiry, width=2
        )
        pe_band = self.resolver.resolve_strike_band(
            symbol, underlying_ltp, m.Side.PE, expiry, width=2
        )
        band = self.md.option_band_oi_summary(ce_band, pe_band, underlying_ltp, side)

        opt_ms = self.md.microstructure(chosen_contract.instrument_key, now=now)
        raw_opt_oi = chosen_quote.oi if chosen_quote.oi > 0 else opt_ms.oi
        opt_oi: Optional[int] = int(raw_opt_oi) if raw_opt_oi > 0 else None
        opt_oi_delta_5m: Optional[int] = (
            int(opt_ms.oi_delta_5m)
            if (
                opt_oi is not None
                and opt_ms.ticks_seen >= 2
                and opt_ms.oi_delta_5m is not None
            )
            else None
        )
        opt_iv: Optional[float] = (
            round(chosen_quote.iv, 4)
            if (chosen_quote.iv is not None and chosen_quote.iv > 0)
            else opt_ms.iv
        )
        opt_iv_delta_5m: Optional[float] = (
            round(opt_ms.iv_delta_5m, 4)
            if (opt_iv is not None and opt_ms.ticks_seen >= 2 and opt_ms.iv_5m_ready)
            else None
        )
        rs_vs_nifty = (
            self.md.relative_strength_vs(underlying_key, cfg.NIFTY_SPOT_KEY, 15)
            if (profile.exchange == "NSE_FO" and underlying_key)
            else None
        )

        # Option pre-entry 1m / 3m / 5m price lookbacks & drifts (mid-vs-mid)
        opt_key = chosen_contract.instrument_key
        opt_ref_px = chosen_quote.ask if chosen_quote.ask > 0 else chosen_quote.ltp
        opt_mid_px = (
            (chosen_quote.bid + chosen_quote.ask) * 0.5
            if (
                chosen_quote.bid > 0
                and chosen_quote.ask > 0
                and chosen_quote.ask >= chosen_quote.bid
            )
            else opt_ref_px
        )
        opt_px_1m = self.md.price_ago(opt_key, 60.0, now=now)
        opt_px_3m = self.md.price_ago(opt_key, 180.0, now=now)
        opt_px_5m = self.md.price_ago(opt_key, 300.0, now=now)

        def _pct_drift(cur: float, prev: Optional[float]) -> Optional[float]:
            if prev is None or prev <= 0 or cur <= 0:
                return None
            return round(((cur - prev) / prev) * 100.0, 2)

        opt_drift_1m_pct = _pct_drift(opt_mid_px, opt_px_1m)
        opt_drift_3m_pct = _pct_drift(opt_mid_px, opt_px_3m)
        opt_drift_5m_pct = _pct_drift(opt_mid_px, opt_px_5m)
        opt_drift_5m_r = (
            round((opt_mid_px - opt_px_5m) / opt_risk_pts, 3)
            if (opt_px_5m is not None and opt_mid_px > 0 and opt_risk_pts > 0)
            else None
        )

        # Underlying 1m / 3m ATR-normalized drifts (mid-vs-mid, paired with u_drift_5m_atr)
        u_q = self.md.latest_quote(underlying_key) if underlying_key else None
        u_mid_px = (
            (u_q.bid + u_q.ask) * 0.5
            if (u_q is not None and u_q.bid > 0 and u_q.ask > 0 and u_q.ask >= u_q.bid)
            else underlying_ltp
        )

        def _u_atr_drift(secs: float) -> Optional[float]:
            if not underlying_key or atr14 <= 0 or u_mid_px <= 0:
                return None
            u_prev = self.md.price_ago(underlying_key, secs, now=now)
            if u_prev is None or u_prev <= 0:
                return None
            signed = (
                (u_mid_px - u_prev)
                if side == m.Side.CE
                else (u_prev - u_mid_px)
            )
            return round(signed / atr14, 4)

        u_drift_1m_atr = _u_atr_drift(60.0)
        u_drift_3m_atr = _u_atr_drift(180.0)

        # Execution, spread, ATP, book flow, day-range, Greeks & setup context at signal
        has_book_px = chosen_quote.bid > 0 and chosen_quote.ask > 0
        entry_spread_pts = round(chosen_quote.abs_spread, 2) if has_book_px else None
        entry_spread_pct = (
            round(chosen_quote.rel_spread * 100.0, 3) if has_book_px else None
        )
        raw_atp = chosen_quote.atp if chosen_quote.atp > 0 else opt_ms.atp
        opt_atp = round(raw_atp, 2) if raw_atp > 0 else None
        opt_atp_dist_pct = _pct_drift(opt_ref_px, opt_atp)
        opt_day_chg_pct = (
            _pct_drift(opt_ref_px, chosen_quote.cp) if chosen_quote.cp > 0 else None
        )

        def _range_pos(px: float, lo: float, hi: float) -> Optional[float]:
            if px > 0 and hi > lo > 0:
                return round(max(0.0, min(1.0, (px - lo) / (hi - lo))), 3)
            return None

        opt_day_range_pos = _range_pos(
            opt_ref_px, chosen_quote.session_low, chosen_quote.session_high
        )
        u_ms = (
            self.md.microstructure(underlying_key, now=now) if underlying_key else None
        )
        u_sess_hi, u_sess_lo = (
            (u_q.session_high, u_q.session_low)
            if (u_q is not None and u_q.session_high > u_q.session_low > 0)
            else (
                self.md.session_high_low(underlying_key, profile.signal_timeframe_min)
                if underlying_key
                else (0.0, 0.0)
            )
        )
        u_day_range_pos = _range_pos(underlying_ltp, u_sess_lo, u_sess_hi)
        u_vwap_dist_atr: Optional[float] = None
        if snap is not None and snap.vwap > 0 and atr14 > 0 and underlying_ltp > 0:
            signed_vwap = (
                (underlying_ltp - snap.vwap)
                if side == m.Side.CE
                else (snap.vwap - underlying_ltp)
            )
            u_vwap_dist_atr = round(signed_vwap / atr14, 3)
        opt_last_trade_age_sec = (
            round(max(0.0, (now - chosen_quote.trade_ts).total_seconds()), 2)
            if (now is not None and chosen_quote.ltt_ms > 0)
            else None
        )
        dte_days = (
            int((expiry - now.date()).days)
            if (expiry is not None and now is not None)
            else None
        )
        return {
            "fut_key": oi_key,
            "fut_oi": fut_oi,
            "fut_oi_delta_5m": fut_oi_delta_5m,
            "fut_oi_delta_15m": fut_oi_delta_15m,
            "oi_regime": oi_regime,
            "band_ce_oi_delta_15m": band["band_ce_oi_delta_15m"],
            "band_pe_oi_delta_15m": band["band_pe_oi_delta_15m"],
            "band_pcr_delta": band["band_pcr_delta"],
            "oi_wall_ahead": band["oi_wall_ahead"],
            "oi_wall_ahead_oi": band["oi_wall_ahead_oi"],
            "opt_oi": opt_oi,
            "opt_oi_delta_5m": opt_oi_delta_5m,
            "opt_iv": opt_iv,
            "opt_iv_delta_5m": opt_iv_delta_5m,
            "opt_theta": chosen_quote.theta,
            "opt_delta": (
                round(chosen_quote.delta, 4)
                if chosen_quote.delta is not None
                else None
            ),
            "opt_gamma": (
                round(chosen_quote.gamma, 6)
                if chosen_quote.gamma is not None
                else None
            ),
            "opt_vega": (
                round(chosen_quote.vega, 4) if chosen_quote.vega is not None else None
            ),
            "rs_vs_nifty_pct": rs_vs_nifty,
            "signal_ask": round(chosen_quote.ask, 2) if chosen_quote.ask > 0 else None,
            "opt_px_1m_ago": opt_px_1m,
            "opt_px_3m_ago": opt_px_3m,
            "opt_px_5m_ago": opt_px_5m,
            "opt_drift_1m_pct": opt_drift_1m_pct,
            "opt_drift_3m_pct": opt_drift_3m_pct,
            "opt_drift_5m_pct": opt_drift_5m_pct,
            "opt_drift_5m_r": opt_drift_5m_r,
            "opt_day_chg_pct": opt_day_chg_pct,
            "opt_day_range_pos": opt_day_range_pos,
            "u_drift_1m_atr": u_drift_1m_atr,
            "u_drift_3m_atr": u_drift_3m_atr,
            "u_day_range_pos": u_day_range_pos,
            "u_vwap_dist_atr": u_vwap_dist_atr,
            "u_atr14": round(atr14, 4) if atr14 > 0 else None,
            "u_adx14": (
                round(snap.adx14, 2) if (snap is not None and snap.adx14 > 0) else None
            ),
            "u_er_13": round(snap.er_13, 4) if snap is not None else None,
            "u_vol_ratio": (
                round(snap.vol_ratio, 3)
                if (snap is not None and snap.vol_ratio > 0)
                else None
            ),
            "u_bar_body_ratio": round(bar.body_ratio, 3) if bar is not None else None,
            "u_ofi_z": (
                u_ms.ofi_z if (u_ms is not None and u_ms.ofi_ready) else None
            ),
            "u_tape_delta_60s": (
                u_ms.tape_delta_60s
                if (u_ms is not None and u_ms.ticks_seen >= 2)
                else None
            ),
            "entry_spread_pts": entry_spread_pts,
            "entry_spread_pct": entry_spread_pct,
            "opt_atp": opt_atp,
            "opt_atp_dist_pct": opt_atp_dist_pct,
            "opt_ofi_z": opt_ms.ofi_z if opt_ms.ofi_ready else None,
            "opt_tape_delta_60s": (
                opt_ms.tape_delta_60s if opt_ms.ticks_seen >= 2 else None
            ),
            "opt_micro_skew": (
                opt_ms.micro_skew_avg if opt_ms.ticks_seen >= 1 else None
            ),
            "opt_tbq_tsq_ratio": (
                opt_ms.tbq_tsq_ratio
                if (chosen_quote.tbq > 0 and chosen_quote.tsq > 0)
                else None
            ),
            "opt_top3_flow_ratio": (
                opt_ms.top3_flow_ratio if opt_ms.ticks_seen >= 1 else None
            ),
            "opt_top5_bid_qty": (
                int(chosen_quote.top5_bid_qty) if chosen_quote.bid_depth else None
            ),
            "opt_top5_ask_qty": (
                int(chosen_quote.top5_ask_qty) if chosen_quote.ask_depth else None
            ),
            "opt_vtt": int(chosen_quote.vtt) if chosen_quote.vtt > 0 else None,
            "opt_last_trade_age_sec": opt_last_trade_age_sec,
            "dte_days": dte_days,
        }

    def _check_candidate_liquidity(
        self,
        cand: m.Contract,
        q: Optional[m.Quote],
        profile: cfg.AssetProfile,
        profile_key: str,
        bar: m.Bar,
        now: datetime,
        cand_tags: List[str],
        resolved_deltas: Optional[Dict[str, float]] = None,
    ) -> Tuple[Optional[str], bool]:
        """Evaluates G7 liquidity, spread, depth, delta, and option-side demand for one
        candidate. Returns `(reject_reason, spawn_ghost_on_block)` or `(None, False)`
        when accepted.
        """
        if q is None:
            return "OPT_QUOTE_STALE", False
        has_live_two_way_book = bool(
            0 < q.bid <= q.ask and q.bid_depth and q.ask_depth
        )
        opt_max_age = effective_quote_max_age(q, is_exit=False)
        if not q.is_fresh(now, opt_max_age):
            return "OPT_QUOTE_STALE", False
        if q.ltt_ms > 0:
            cfg_ltt_age = float(getattr(profile, "max_opt_ltt_age_sec", 60.0))
            max_trade_age = (
                cfg_ltt_age if has_live_two_way_book else min(20.0, cfg_ltt_age)
            )
            if (now - q.trade_ts).total_seconds() > max_trade_age:
                return "OPT_QUOTE_STALE", has_live_two_way_book
        if q.ask < profile.min_premium:
            return "LOW_PREM", False
        if (
            q.rel_spread > profile.max_rel_spread
            or q.abs_spread > profile.max_abs_spread
        ):
            return "SPRD_WIDE", False
        sprd_100 = float(getattr(cfg, "SPRD_TIGHT_SHADOW_100_PCT", 0.010))
        sprd_150 = float(getattr(cfg, "SPRD_TIGHT_SHADOW_150_PCT", 0.015))
        if self._apply_filter(
            "SPRD_TIGHT_SHADOW", profile_key, q.rel_spread > sprd_100, cand_tags
        ):
            return "SPRD_TIGHT_SHADOW", True
        if (
            q.rel_spread > sprd_150
            and cfg.filter_action("SPRD_TIGHT_SHADOW", profile_key) == "SHADOW"
        ):
            cand_tags.append("SPRD_TIGHT_150")
        qty_mult = 1 if profile.exchange == "MCX_FO" else cand.lot_size
        min_depth_qty = profile.min_depth_lots_mult * qty_mult
        if q.top5_ask_qty < min_depth_qty or q.top5_bid_qty < min_depth_qty:
            return "THIN_BOOK", False
        if q.vtt < profile.min_day_vol_lots * qty_mult:
            return "LOW_OPT_DAY_VOL", False
        live_delta = self._resolve_live_delta(cand, q, allow_rest=False)
        if live_delta is None:
            return "DELTA_UNAVAILABLE", False
        if resolved_deltas is not None:
            resolved_deltas[cand.instrument_key] = live_delta
        if not (profile.delta_bounds[0] <= live_delta <= profile.delta_bounds[1]):
            return "DELTA_OUT_OF_BOUNDS", False
        return self._check_candidate_flow_and_demand(
            cand, q, profile, profile_key, cand_tags, now=now
        )

    @staticmethod
    def _compute_pre_entry_drift(
        side: m.Side,
        bar: m.Bar,
        ref_prev: m.Bar,
        snap: IndicatorSnapshot,
        setup_reason: str = "",
    ) -> float:
        if setup_reason == "SWEEP_VWAP_TRAP":
            signed_drift_pts = (
                (bar.close - bar.low)
                if side == m.Side.CE
                else (bar.high - bar.close)
            )
        else:
            signed_drift_pts = (
                (bar.close - ref_prev.close)
                if side == m.Side.CE
                else (ref_prev.close - bar.close)
            )
        return round(signed_drift_pts / snap.atr14, 4) if snap.atr14 > 0 else 0.0

    def _check_candidate_flow_and_demand(
        self,
        cand: m.Contract,
        q: m.Quote,
        profile: cfg.AssetProfile,
        profile_key: str,
        cand_tags: List[str],
        now: Optional[datetime] = None,
    ) -> Tuple[Optional[str], bool]:
        opt_ms = self.md.microstructure(cand.instrument_key, now=now)
        min_ticks = int(getattr(cfg, "EVAP_BID_MIN_TICKS", 5))
        evap_triggered = (
            opt_ms.ticks_seen >= min_ticks
            and opt_ms.top3_flow_ratio is not None
            and float(opt_ms.top3_flow_ratio) < float(profile.evaporating_bid_ratio)
        )
        if self._apply_filter(
            "EVAPORATING_BID", profile_key, evap_triggered, cand_tags
        ):
            return "EVAPORATING_BID", True
        return None, False

    def _select_candidate_contract(
        self,
        candidates: List[m.Contract],
        profile: cfg.AssetProfile,
        profile_key: str,
        bar: m.Bar,
        now: datetime,
        shadow_tags: List[str],
        *,
        resolved_deltas: Optional[Dict[str, float]] = None,
    ) -> Tuple[
        Optional[m.Contract],
        Optional[m.Quote],
        List[str],
        str,
        Optional[Tuple[str, m.Contract, m.Quote]],
    ]:
        last_g7_reason = "NO_QUOTE"
        last_g7_blocked: Optional[Tuple[str, m.Contract, m.Quote]] = None
        passing: List[Tuple[float, int, m.Contract, m.Quote, List[str]]] = []
        missing_greek_keys: List[str] = []
        deltas_map = resolved_deltas if resolved_deltas is not None else {}
        for idx, cand in enumerate(candidates):
            cand_tags = list(shadow_tags)
            q = self.md.latest_quote(cand.instrument_key)
            reason, ghostable = self._check_candidate_liquidity(
                cand,
                q,
                profile,
                profile_key,
                bar,
                now,
                cand_tags,
                resolved_deltas=deltas_map,
            )
            if reason is not None or q is None:
                last_g7_reason = reason or "NO_QUOTE"
                if last_g7_reason == "DELTA_UNAVAILABLE":
                    missing_greek_keys.append(cand.instrument_key)
                if ghostable and q is not None:
                    last_g7_blocked = (last_g7_reason, cand, q)
                continue
            qty_mult = 1 if profile.exchange == "MCX_FO" else max(1, cand.lot_size)
            score = score_strike_candidate(
                cand,
                q,
                delta=deltas_map.get(cand.instrument_key),
                underlying_ltp=bar.close,
                lot_size_mult=qty_mult,
            )
            passing.append((score, -idx, cand, q, cand_tags))
        if missing_greek_keys:
            self._prefetch_option_greeks_async(missing_greek_keys)
        if passing:
            passing.sort(key=lambda item: (item[0], item[1]), reverse=True)
            _, _, best_cand, best_q, best_tags = passing[0]
            return best_cand, best_q, best_tags, "", None
        return None, None, list(shadow_tags), last_g7_reason, last_g7_blocked

    @staticmethod
    def _compute_iv_pre5m_chg_pct(entry_telemetry: Dict[str, Any]) -> Optional[float]:
        opt_iv = entry_telemetry.get("opt_iv")
        opt_iv_delta_5m = entry_telemetry.get("opt_iv_delta_5m")
        if opt_iv is None or opt_iv_delta_5m is None:
            return None
        prev_iv = float(opt_iv) - float(opt_iv_delta_5m)
        if prev_iv <= 0:
            return None
        return round((float(opt_iv_delta_5m) / prev_iv) * 100.0, 2)

    def _finalize_entry(
        self,
        profile_key: str,
        symbol: str,
        side: m.Side,
        bar: m.Bar,
        snap: IndicatorSnapshot,
        setup_reason: str,
        sig_id: str,
        shadow_tags: List[str],
        open_positions: Dict[str, m.Position],
        now: datetime,
        *,
        underlying_key: str = "",
        fut_key: Optional[str] = None,
        u_drift_5m_atr: Optional[float] = None,
        defer_commit: bool = False,
    ) -> Tuple[Optional[m.DecisionEvent], Optional[m.Signal], Optional[m.RiskVerdict]]:
        profile = cfg.get_symbol_profile(symbol, profile_key)
        lane = m.Lane(profile.lane)
        expiry = (
            self.resolver.resolve_aligned_expiry(
                symbol, profile.min_dte_trading_days, now.date()
            )
            if hasattr(self.resolver, "resolve_aligned_expiry")
            else self.resolver.nearest_valid_expiry(
                symbol, profile.min_dte_trading_days, now.date()
            )
        )
        if expiry is None:
            return (
                self._emit(
                    m.DecisionEvent(
                        now,
                        lane,
                        symbol,
                        bar.ts,
                        m.DecisionStatus.REJECTED_ELIGIBILITY,
                        "DTE_CUTOFF",
                    )
                ),
                None,
                None,
            )
        atm, itm1 = self.resolver.resolve_strikes(symbol, bar.close, side, expiry)
        otm1: Optional[m.Contract] = None
        if atm is not None and hasattr(self.resolver, "resolve_strike_band"):
            band = self.resolver.resolve_strike_band(
                symbol, bar.close, side, expiry, width=1
            )
            for c in band:
                if (side == m.Side.CE and c.strike > atm.strike) or (
                    side == m.Side.PE and c.strike < atm.strike
                ):
                    if otm1 is None or abs(c.strike - atm.strike) < abs(
                        otm1.strike - atm.strike
                    ):
                        otm1 = c
        candidates: List[m.Contract] = []
        seen_ckeys: Set[str] = set()
        for cand in (atm, itm1, otm1):
            if cand is not None and cand.instrument_key not in seen_ckeys:
                candidates.append(cand)
                seen_ckeys.add(cand.instrument_key)
        if not candidates:
            return (
                self._emit(
                    m.DecisionEvent(
                        now,
                        lane,
                        symbol,
                        bar.ts,
                        m.DecisionStatus.REJECTED_ELIGIBILITY,
                        "NO_CONTRACT",
                    )
                ),
                None,
                None,
            )

        resolved_deltas: Dict[str, float] = {}
        (
            chosen_contract,
            chosen_quote,
            chosen_shadow_tags,
            last_g7_reason,
            last_g7_blocked,
        ) = self._select_candidate_contract(
            candidates,
            profile,
            profile_key,
            bar,
            now,
            shadow_tags,
            resolved_deltas=resolved_deltas,
        )
        if chosen_contract is None or chosen_quote is None:
            if last_g7_blocked is not None:
                b_rsn, b_c, b_q = last_g7_blocked
                self._maybe_spawn_ghost(
                    b_rsn,
                    profile_key,
                    symbol,
                    side,
                    bar,
                    snap,
                    now,
                    contract=b_c,
                    quote=b_q,
                    fallback_delta=resolved_deltas.get(b_c.instrument_key),
                    setup_reason=setup_reason,
                )
            g7_detail = ""
            if last_g7_reason == "OPT_QUOTE_STALE":
                parts: List[str] = []
                for cand in candidates:
                    cq = self.md.latest_quote(cand.instrument_key)
                    if cq is None:
                        parts.append(f"{cand.trading_symbol}:none")
                    else:
                        q_age = (now - cq.ts).total_seconds()
                        ltt_age = (
                            (now - cq.trade_ts).total_seconds()
                            if cq.ltt_ms > 0
                            else 0.0
                        )
                        parts.append(
                            f"{cand.trading_symbol}:age={q_age:.1f}s "
                            f"ltt={ltt_age:.0f}s snap={int(cq.is_snapshot)}"
                        )
                g7_detail = "; ".join(parts)
            return (
                self._emit(
                    m.DecisionEvent(
                        now,
                        lane,
                        symbol,
                        bar.ts,
                        m.DecisionStatus.REJECTED_ELIGIBILITY,
                        last_g7_reason,
                        detail=g7_detail,
                        shadow_tags=tuple(shadow_tags),
                    )
                ),
                None,
                None,
            )

        delta_used = resolved_deltas.get(chosen_contract.instrument_key)
        if delta_used is None or delta_used <= 0:
            return (
                self._emit(
                    m.DecisionEvent(
                        now,
                        lane,
                        symbol,
                        bar.ts,
                        m.DecisionStatus.REJECTED_ELIGIBILITY,
                        "DELTA_UNAVAILABLE",
                        shadow_tags=tuple(chosen_shadow_tags),
                    )
                ),
                None,
                None,
            )
        u_sl_dist = profile.sl_atr_mult * snap.atr14
        u_sl = (bar.close - u_sl_dist) if side == m.Side.CE else (bar.close + u_sl_dist)
        opt_risk_pts = compute_opt_risk_pts(
            profile,
            chosen_contract.tick_size,
            chosen_quote.ask,
            delta_used,
            u_sl_dist,
        )
        structural_risk_pts = compute_structural_risk_pts(
            chosen_contract.tick_size,
            delta_used,
            u_sl_dist,
        )
        min_opt_pct = float(getattr(profile, "min_opt_risk_pct", cfg.MIN_OPT_RISK_PCT))
        min_opt_risk = max(4.0 * chosen_contract.tick_size, min_opt_pct * chosen_quote.ask)
        max_opt_risk = profile.max_opt_risk_pct * chosen_quote.ask
        raw_struct = delta_used * u_sl_dist
        risk_clamp_mode = (
            "FLOOR"
            if raw_struct < min_opt_risk
            else ("CAP" if raw_struct > max_opt_risk else "STRUCTURAL")
        )
        risk_inflation_ratio = round(
            opt_risk_pts / max(chosen_contract.tick_size, raw_struct), 3
        )
        max_floor_inf = float(getattr(cfg, "MAX_1R_FLOOR_INFLATION_RATIO", 1.50))
        if (
            risk_clamp_mode == "FLOOR"
            and raw_struct > 0.0
            and (opt_risk_pts / raw_struct) > max_floor_inf
        ):
            return (
                self._emit(
                    m.DecisionEvent(
                        now,
                        lane,
                        symbol,
                        bar.ts,
                        m.DecisionStatus.REJECTED_RISK,
                        "RISK_FLOOR_INFLATED",
                        detail=(
                            f"opt_risk_pts={opt_risk_pts:.2f} / struct={raw_struct:.2f} "
                            f"= {risk_inflation_ratio:.2f}x > {max_floor_inf:.2f}x"
                        ),
                        signal_id=sig_id,
                        shadow_tags=tuple(chosen_shadow_tags),
                    )
                ),
                None,
                None,
            )
        if risk_clamp_mode == "FLOOR" and delta_used > 0:
            u_sl_dist = max(u_sl_dist, opt_risk_pts / max(0.25, delta_used))
            u_sl = (
                (bar.close - u_sl_dist)
                if side == m.Side.CE
                else (bar.close + u_sl_dist)
            )

        entry_telemetry = self._build_entry_telemetry(
            profile_key=profile_key,
            symbol=symbol,
            side=side,
            underlying_key=underlying_key,
            fut_key=fut_key,
            expiry=expiry,
            underlying_ltp=bar.close,
            chosen_contract=chosen_contract,
            chosen_quote=chosen_quote,
            now=now,
            atr14=snap.atr14,
            opt_risk_pts=opt_risk_pts,
            snap=snap,
            bar=bar,
        )
        if not entry_telemetry.get("opt_delta"):
            entry_telemetry["opt_delta"] = round(delta_used, 4)
        entry_telemetry["u_drift_5m_atr"] = u_drift_5m_atr
        entry_telemetry["structural_risk_pts"] = structural_risk_pts
        entry_telemetry["opt_risk_pts"] = opt_risk_pts
        entry_telemetry["risk_clamp_mode"] = risk_clamp_mode
        entry_telemetry["risk_inflation_ratio"] = risk_inflation_ratio
        entry_telemetry["structural_1r_inr"] = round(
            structural_risk_pts * chosen_contract.lot_size, 2
        )

        oi_regime_val = entry_telemetry.get("oi_regime")

        if profile.exchange == "MCX_FO":
            tbq_tsq = entry_telemetry.get("opt_tbq_tsq_ratio")
            dead_min = float(getattr(cfg, "MCX_BOOK_DEAD_BAND_MIN", 0.70))
            dead_max = float(getattr(cfg, "MCX_BOOK_DEAD_BAND_MAX", 1.30))
            in_dead_band = (
                tbq_tsq is not None
                and dead_min <= float(tbq_tsq) <= dead_max
            )
            if self._apply_filter(
                "MCX_BOOK_FLOW_DEAD_BAND",
                profile_key,
                in_dead_band,
                chosen_shadow_tags,
            ):
                self._maybe_spawn_ghost(
                    "MCX_BOOK_FLOW_DEAD_BAND",
                    profile_key,
                    symbol,
                    side,
                    bar,
                    snap,
                    now,
                    contract=chosen_contract,
                    quote=chosen_quote,
                    fallback_delta=delta_used,
                    setup_reason=setup_reason,
                )
                return (
                    self._emit(
                        m.DecisionEvent(
                            now,
                            lane,
                            symbol,
                            bar.ts,
                            m.DecisionStatus.REJECTED_ELIGIBILITY,
                            "MCX_BOOK_FLOW_DEAD_BAND",
                            detail=(
                                f"opt_tbq_tsq_ratio={tbq_tsq} "
                                f"in [{dead_min:.2f},{dead_max:.2f}]"
                            ),
                            signal_id=sig_id,
                            shadow_tags=tuple(chosen_shadow_tags),
                        )
                    ),
                    None,
                    None,
                )

            if side == m.Side.PE and oi_regime_val == "SHORT_BUILDUP":
                chosen_shadow_tags.append("MCX_PE_SHORT_BUILDUP")

        hostile_oi = (
            (
                side == m.Side.CE
                and oi_regime_val in ("SHORT_BUILDUP", "LONG_UNWINDING")
            )
            or (
                side == m.Side.PE
                and oi_regime_val in ("LONG_BUILDUP", "SHORT_COVERING")
            )
        )
        if self._apply_filter(
            "OI_QUADRANT_HOSTILE",
            profile_key,
            hostile_oi,
            chosen_shadow_tags,
        ):
            self._maybe_spawn_ghost(
                "OI_QUADRANT_HOSTILE",
                profile_key,
                symbol,
                side,
                bar,
                snap,
                now,
                contract=chosen_contract,
                quote=chosen_quote,
                fallback_delta=delta_used,
                setup_reason=setup_reason,
            )
            return (
                self._emit(
                    m.DecisionEvent(
                        now,
                        lane,
                        symbol,
                        bar.ts,
                        m.DecisionStatus.REJECTED_ELIGIBILITY,
                        "OI_QUADRANT_HOSTILE",
                        detail=f"side={side.value} oi_regime={oi_regime_val}",
                        signal_id=sig_id,
                        shadow_tags=tuple(chosen_shadow_tags),
                    )
                ),
                None,
                None,
            )

        max_er_13 = float(getattr(cfg, "MAX_ENTRY_ER_13", 0.40))
        er13_exhausted = float(snap.er_13) >= max_er_13
        if self._apply_filter(
            "ER13_EXHAUSTED",
            profile_key,
            er13_exhausted,
            chosen_shadow_tags,
        ):
            self._maybe_spawn_ghost(
                "ER13_EXHAUSTED",
                profile_key,
                symbol,
                side,
                bar,
                snap,
                now,
                contract=chosen_contract,
                quote=chosen_quote,
                fallback_delta=delta_used,
                setup_reason=setup_reason,
            )
            return (
                self._emit(
                    m.DecisionEvent(
                        now,
                        lane,
                        symbol,
                        bar.ts,
                        m.DecisionStatus.REJECTED_ELIGIBILITY,
                        "ER13_EXHAUSTED",
                        detail=f"er_13={snap.er_13:.4f}>={max_er_13:.2f}",
                        signal_id=sig_id,
                        shadow_tags=tuple(chosen_shadow_tags),
                    )
                ),
                None,
                None,
            )

        max_entry_adx = float(getattr(cfg, "MAX_ENTRY_ADX_EXHAUSTED", 25.0))
        adx_exhausted = float(snap.adx14) >= max_entry_adx
        if self._apply_filter(
            "ADX_EXHAUSTED",
            profile_key,
            adx_exhausted,
            chosen_shadow_tags,
        ):
            self._maybe_spawn_ghost(
                "ADX_EXHAUSTED",
                profile_key,
                symbol,
                side,
                bar,
                snap,
                now,
                contract=chosen_contract,
                quote=chosen_quote,
                fallback_delta=delta_used,
                setup_reason=setup_reason,
            )
            return (
                self._emit(
                    m.DecisionEvent(
                        now,
                        lane,
                        symbol,
                        bar.ts,
                        m.DecisionStatus.REJECTED_ELIGIBILITY,
                        "ADX_EXHAUSTED",
                        detail=f"adx14={snap.adx14:.2f}>={max_entry_adx:.1f}",
                        signal_id=sig_id,
                        shadow_tags=tuple(chosen_shadow_tags),
                    )
                ),
                None,
                None,
            )

        min_opt_ofi = float(getattr(cfg, "MIN_ENTRY_OPT_OFI_Z", 0.0))
        opt_ofi_val = entry_telemetry.get("opt_ofi_z")
        ofi_hostile = opt_ofi_val is not None and float(opt_ofi_val) < min_opt_ofi
        if self._apply_filter(
            "OPT_OFI_HOSTILE",
            profile_key,
            ofi_hostile,
            chosen_shadow_tags,
        ):
            self._maybe_spawn_ghost(
                "OPT_OFI_HOSTILE",
                profile_key,
                symbol,
                side,
                bar,
                snap,
                now,
                contract=chosen_contract,
                quote=chosen_quote,
                fallback_delta=delta_used,
                setup_reason=setup_reason,
            )
            return (
                self._emit(
                    m.DecisionEvent(
                        now,
                        lane,
                        symbol,
                        bar.ts,
                        m.DecisionStatus.REJECTED_ELIGIBILITY,
                        "OPT_OFI_HOSTILE",
                        detail=f"opt_ofi_z={float(opt_ofi_val) if opt_ofi_val is not None else 0.0:.3f}<{min_opt_ofi:.2f}",
                        signal_id=sig_id,
                        shadow_tags=tuple(chosen_shadow_tags),
                    )
                ),
                None,
                None,
            )

        max_body_shadow = float(getattr(cfg, "MAX_ENTRY_BODY_RATIO_SHADOW", 0.50))
        climax_body = float(bar.body_ratio) >= max_body_shadow
        if self._apply_filter(
            "CLIMAX_BODY_BAR",
            profile_key,
            climax_body,
            chosen_shadow_tags,
        ):
            self._maybe_spawn_ghost(
                "CLIMAX_BODY_BAR",
                profile_key,
                symbol,
                side,
                bar,
                snap,
                now,
                contract=chosen_contract,
                quote=chosen_quote,
                fallback_delta=delta_used,
                setup_reason=setup_reason,
            )
            return (
                self._emit(
                    m.DecisionEvent(
                        now,
                        lane,
                        symbol,
                        bar.ts,
                        m.DecisionStatus.REJECTED_ELIGIBILITY,
                        "CLIMAX_BODY_BAR",
                        detail=f"body_ratio={bar.body_ratio:.3f}>={max_body_shadow:.2f}",
                        signal_id=sig_id,
                        shadow_tags=tuple(chosen_shadow_tags),
                    )
                ),
                None,
                None,
            )

        max_opt_drift_r = float(cfg.MAX_ENTRY_OPT_DRIFT_5M_R)
        u_vwap_dist = entry_telemetry.get("u_vwap_dist_atr")
        u_range_pos = entry_telemetry.get("u_day_range_pos")
        opt_drift_r = entry_telemetry.get("opt_drift_5m_r")
        entry_telemetry["opt_history_ready_5m"] = opt_drift_r is not None
        drift_extreme = (
            (opt_drift_r is not None and float(opt_drift_r) >= max_opt_drift_r)
            or (
                opt_drift_r is None
                and u_drift_5m_atr is not None
                and float(u_drift_5m_atr) >= 1.5 * profile.sl_atr_mult
            )
        )
        if self._apply_filter(
            "EXHAUSTION_EXTENDED",
            profile_key,
            bool(drift_extreme),
            chosen_shadow_tags,
        ):
            self._maybe_spawn_ghost(
                "EXHAUSTION_EXTENDED",
                profile_key,
                symbol,
                side,
                bar,
                snap,
                now,
                contract=chosen_contract,
                quote=chosen_quote,
                fallback_delta=delta_used,
                setup_reason=setup_reason,
            )
            return (
                self._emit(
                    m.DecisionEvent(
                        now,
                        lane,
                        symbol,
                        bar.ts,
                        m.DecisionStatus.REJECTED_ELIGIBILITY,
                        "EXHAUSTION_EXTENDED",
                        detail=(
                            f"vwap_atr={u_vwap_dist} range_pos={u_range_pos} "
                            f"opt_drift_5m_r={opt_drift_r}"
                        ),
                        signal_id=sig_id,
                        shadow_tags=tuple(chosen_shadow_tags),
                    )
                ),
                None,
                None,
            )

        opt_drift_1m = entry_telemetry.get("opt_drift_1m_pct")
        no_1m_ign = (
            setup_reason == "EMA_PULLBACK"
            and opt_drift_1m is not None
            and float(opt_drift_1m) <= 0.0
        )
        if self._apply_filter(
            "NO_1M_IGNITION",
            profile_key,
            no_1m_ign,
            chosen_shadow_tags,
        ):
            self._maybe_spawn_ghost(
                "NO_1M_IGNITION",
                profile_key,
                symbol,
                side,
                bar,
                snap,
                now,
                contract=chosen_contract,
                quote=chosen_quote,
                fallback_delta=delta_used,
                setup_reason=setup_reason,
            )
            return (
                self._emit(
                    m.DecisionEvent(
                        now,
                        lane,
                        symbol,
                        bar.ts,
                        m.DecisionStatus.REJECTED_ELIGIBILITY,
                        "NO_1M_IGNITION",
                        detail=f"opt_drift_1m_pct={float(opt_drift_1m) if opt_drift_1m is not None else 0.0:+.2f}%<=0",
                        signal_id=sig_id,
                        shadow_tags=tuple(chosen_shadow_tags),
                    )
                ),
                None,
                None,
            )

        iv_pre5m_chg_pct = self._compute_iv_pre5m_chg_pct(entry_telemetry)
        entry_telemetry["iv_pre5m_chg_pct"] = iv_pre5m_chg_pct
        entry_telemetry["opt_iv_ready_5m"] = iv_pre5m_chg_pct is not None
        warmup_blind_filters: List[str] = []
        if (
            opt_drift_r is None
            and cfg.filter_action("EXHAUSTION_EXTENDED", profile_key) == "LIVE"
        ):
            warmup_blind_filters.append("EXHAUSTION_EXTENDED")
        if (
            iv_pre5m_chg_pct is None
            and cfg.filter_action("IV_SPIKE_PRE5M", profile_key) == "LIVE"
        ):
            warmup_blind_filters.append("IV_SPIKE_PRE5M")
        entry_telemetry["filter_warmup_blind"] = bool(warmup_blind_filters)
        if warmup_blind_filters:
            entry_telemetry["filter_warmup_blind_list"] = warmup_blind_filters

        max_iv_spike_pct = float(cfg.MAX_PRE_ENTRY_IV_SPIKE_5M_PCT)
        opt_iv_val = entry_telemetry.get("opt_iv")
        opt_iv_delta_5m = entry_telemetry.get("opt_iv_delta_5m")
        iv_scale = (
            100.0 if (opt_iv_val is not None and float(opt_iv_val) <= 1.0) else 1.0
        )
        iv_abs_spike_ok = (
            opt_iv_delta_5m is not None
            and (float(opt_iv_delta_5m) * iv_scale) >= 0.50
        )
        opt_micro_skew = entry_telemetry.get("opt_micro_skew")
        skew_confirms_blowoff = (
            profile_key != "NSE_STOCK"
            or opt_micro_skew is None
            or float(opt_micro_skew) < 0.0
        )
        iv_blowoff_triggered = (
            iv_pre5m_chg_pct is not None
            and iv_abs_spike_ok
            and (
                iv_pre5m_chg_pct >= 2.5 * max_iv_spike_pct
                or (iv_pre5m_chg_pct >= max_iv_spike_pct and skew_confirms_blowoff)
            )
        )
        if iv_blowoff_triggered and self._apply_filter(
            "IV_SPIKE_PRE5M",
            profile_key,
            True,
            chosen_shadow_tags,
        ):
            self._maybe_spawn_ghost(
                "IV_SPIKE_PRE5M",
                profile_key,
                symbol,
                side,
                bar,
                snap,
                now,
                contract=chosen_contract,
                quote=chosen_quote,
                fallback_delta=delta_used,
                setup_reason=setup_reason,
            )
            return (
                self._emit(
                    m.DecisionEvent(
                        now,
                        lane,
                        symbol,
                        bar.ts,
                        m.DecisionStatus.REJECTED_ELIGIBILITY,
                        "IV_SPIKE_PRE5M",
                        detail=(
                            f"iv_pre5m_chg_pct={iv_pre5m_chg_pct:+.2f}%"
                            f">={max_iv_spike_pct:.2f}%"
                        ),
                        signal_id=sig_id,
                        shadow_tags=tuple(chosen_shadow_tags),
                    )
                ),
                None,
                None,
            )

        # Enriched non-blocking shadow tags for data collection
        if 0.0 < snap.adx14 < 15.0:
            chosen_shadow_tags.append("LOW_ADX_12_15")
        if snap.adx14 >= 20.0:
            chosen_shadow_tags.append("ADX_HIGH_20")
        if snap.adx14 >= max_entry_adx and float(snap.er_13) >= max_er_13:
            chosen_shadow_tags.append("ADX_ER_EXHAUSTED")
        dte_val = entry_telemetry.get("dte_days")
        if dte_val is not None and int(dte_val) <= 5:
            chosen_shadow_tags.append("EXPIRY_WEEK_DTE")
        if u_vwap_dist is not None and float(u_vwap_dist) >= 2.25:
            chosen_shadow_tags.append("HIGH_VWAP_EXT")
        if opt_drift_r is not None and float(opt_drift_r) >= 0.50:
            chosen_shadow_tags.append("OPT_DRIFT_EXT")
        if (
            (side == m.Side.CE and oi_regime_val == "LONG_BUILDUP")
            or (side == m.Side.PE and oi_regime_val == "SHORT_BUILDUP")
        ):
            chosen_shadow_tags.append("OI_BUILDUP_ALIGNED")

        sig = m.Signal(
            signal_id=sig_id,
            lane=lane,
            profile_key=profile_key,
            symbol=symbol,
            side=side,
            bar_ts=bar.ts,
            underlying_price=bar.close,
            atr_value=snap.atr14,
            setup_reason=setup_reason,
            contract=chosen_contract,
            signal_ask=chosen_quote.ask,
            delta_used=delta_used,
            opt_risk_pts=opt_risk_pts,
            underlying_sl=u_sl,
            shadow_tags=tuple(chosen_shadow_tags),
            entry_telemetry=entry_telemetry,
        )
        return self._evaluate_risk_and_chase(
            sig,
            profile,
            profile_key,
            lane,
            symbol,
            side,
            bar,
            snap,
            sig_id,
            chosen_contract,
            chosen_quote,
            chosen_shadow_tags,
            open_positions,
            now,
            defer_commit=defer_commit,
        )

    def _evaluate_risk_and_chase(
        self,
        sig: m.Signal,
        profile: cfg.AssetProfile,
        profile_key: str,
        lane: m.Lane,
        symbol: str,
        side: m.Side,
        bar: m.Bar,
        snap: IndicatorSnapshot,
        sig_id: str,
        chosen_contract: m.Contract,
        chosen_quote: m.Quote,
        chosen_shadow_tags: List[str],
        open_positions: Dict[str, m.Position],
        now: datetime,
        defer_commit: bool = False,
    ) -> Tuple[Optional[m.DecisionEvent], Optional[m.Signal], Optional[m.RiskVerdict]]:
        verdict = self.risk.evaluate(sig, profile, open_positions, now)
        if not verdict.approved:
            self._maybe_spawn_ghost(
                f"RISK_{verdict.reason_code}",
                profile_key,
                symbol,
                side,
                bar,
                snap,
                now,
                contract=chosen_contract,
                quote=chosen_quote,
                fallback_delta=sig.delta_used,
                setup_reason=sig.setup_reason,
            )
            return (
                self._emit(
                    m.DecisionEvent(
                        now,
                        lane,
                        symbol,
                        bar.ts,
                        m.DecisionStatus.REJECTED_RISK,
                        verdict.reason_code,
                        signal_id=sig_id,
                        shadow_tags=tuple(chosen_shadow_tags),
                    )
                ),
                None,
                verdict,
            )

        max_sprd_r = float(getattr(cfg, "MAX_FRICTION_SPREAD_R", 0.20))
        max_fee_drag_pct = float(getattr(cfg, "MAX_FEE_DRAG_PCT_1R", 12.0))
        total_1r_inr = sig.opt_risk_pts * verdict.lots * chosen_contract.lot_size
        spread_frac = (
            (chosen_quote.abs_spread / sig.opt_risk_pts)
            if (sig.opt_risk_pts > 0 and chosen_quote.abs_spread > 0)
            else 0.0
        )
        fee_frac = (verdict.est_charges_rs / total_1r_inr) if total_1r_inr > 0 else 0.0
        fee_drag_pct_1r = round(fee_frac * 100.0, 2)
        if spread_frac > max_sprd_r:
            return (
                self._emit(
                    m.DecisionEvent(
                        now,
                        lane,
                        symbol,
                        bar.ts,
                        m.DecisionStatus.REJECTED_RISK,
                        "FRICTION_SPREAD_HIGH",
                        detail=(
                            f"spread={chosen_quote.abs_spread:.2f} > "
                            f"{max_sprd_r * 100.0:.0f}% of 1R={sig.opt_risk_pts:.2f}"
                        ),
                        signal_id=sig_id,
                        shadow_tags=tuple(chosen_shadow_tags),
                    )
                ),
                None,
                verdict,
            )

        if self._apply_filter(
            "FEE_DRAG_HIGH",
            profile_key,
            fee_drag_pct_1r > max_fee_drag_pct,
            chosen_shadow_tags,
        ):
            self._maybe_spawn_ghost(
                "FEE_DRAG_HIGH",
                profile_key,
                symbol,
                side,
                bar,
                snap,
                now,
                contract=chosen_contract,
                quote=chosen_quote,
                fallback_delta=sig.delta_used,
                setup_reason=sig.setup_reason,
            )
            return (
                self._emit(
                    m.DecisionEvent(
                        now,
                        lane,
                        symbol,
                        bar.ts,
                        m.DecisionStatus.REJECTED_RISK,
                        "FEE_DRAG_HIGH",
                        detail=(
                            f"fee_drag_pct_1r={fee_drag_pct_1r:.2f}% > "
                            f"{max_fee_drag_pct:.1f}%"
                        ),
                        signal_id=sig_id,
                        shadow_tags=tuple(chosen_shadow_tags),
                    )
                ),
                None,
                verdict,
            )
        if tuple(chosen_shadow_tags) != sig.shadow_tags:
            sig = replace(sig, shadow_tags=tuple(chosen_shadow_tags))

        live_q = self.md.latest_quote(chosen_contract.instrument_key)
        chase_pts = max_chase_pts(
            sig.signal_ask,
            chosen_contract.tick_size,
            lane=lane.value,
            opt_risk_pts=sig.opt_risk_pts,
        )
        max_chase_px = sig.signal_ask + chase_pts
        price_ran_away = live_q is None or live_q.ask > max_chase_px
        if price_ran_away:
            self._maybe_spawn_ghost(
                "PRICE_RAN_AWAY",
                profile_key,
                symbol,
                side,
                bar,
                snap,
                now,
                contract=chosen_contract,
                quote=live_q or chosen_quote,
                fallback_delta=sig.delta_used,
                setup_reason=sig.setup_reason,
            )
            return (
                self._emit(
                    m.DecisionEvent(
                        now,
                        lane,
                        symbol,
                        bar.ts,
                        m.DecisionStatus.INVALIDATED_PRE_EXEC,
                        "PRICE_RAN_AWAY",
                        signal_id=sig_id,
                        shadow_tags=tuple(chosen_shadow_tags),
                    )
                ),
                None,
                verdict,
            )

        if sig.entry_telemetry is not None:
            sig.entry_telemetry["fee_drag_pct_1r"] = fee_drag_pct_1r
            sig.entry_telemetry["spread_frac_1r"] = round(spread_frac * 100.0, 2)
            sig.entry_telemetry["entry_params_snapshot"] = build_entry_params_snapshot(
                profile=profile,
                symbol=symbol,
                fixed_lots=verdict.lots,
                lot_size=chosen_contract.lot_size,
                spread_at_entry=chosen_quote.abs_spread,
                fee_drag_pct_1r=fee_drag_pct_1r,
            )
            struct_pts = sig.entry_telemetry.get("structural_risk_pts")
            if struct_pts is not None:
                sig.entry_telemetry["structural_1r_inr"] = round(
                    float(struct_pts) * verdict.lots * chosen_contract.lot_size, 2
                )
            top5_bid_qty = sig.entry_telemetry.get("opt_top5_bid_qty")
            if top5_bid_qty is not None and int(top5_bid_qty) > 0:
                order_qty = upstox_order_quantity(
                    profile.exchange, verdict.lots, chosen_contract.lot_size
                )
                sig.entry_telemetry["entry_order_qty_pct_of_top5_bid"] = round(
                    (float(order_qty) / float(top5_bid_qty)) * 100.0, 1
                )
        if not defer_commit:
            self._seen_keys.add(sig_id)
        ev = self._emit(
            m.DecisionEvent(
                now,
                lane,
                symbol,
                bar.ts,
                m.DecisionStatus.SIGNAL_QUEUED,
                "ALL_GATES_PASSED",
                detail= (
                    f"{chosen_contract.trading_symbol} ask={chosen_quote.ask:.2f} "
                    f"1R={sig.opt_risk_pts:.2f}"
                ),
                signal_id=sig_id,
                shadow_tags=tuple(chosen_shadow_tags),
            )
        )
        return ev, sig, verdict

