"""Deterministic 9-gate entry decision engine with Filter Governance (LIVE / SHADOW / OFF). Primary entry logic FROZEN."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from core import clock
from core import config as cfg
from core.io_utils import append_jsonl_locked
from core import models as m
from execution.execution_engine import compute_order_charges, round_to_tick
from execution.risk_manager import RiskManager
from feed.instrument_resolver import InstrumentResolver
from feed.market_data import MarketDataStore, analyze_orderbook
from shadow.shadow_lab import shadow_entry_price

# Re-export shared clock helper for backward compatibility
effective_entry_window = clock.effective_entry_window


class StrategyEngine:
    """Evaluates G1..G9 + Filter Governance (LIVE/SHADOW/OFF) sequentially on completed 15m/5m bars."""

    def __init__(
        self,
        market_data: MarketDataStore,
        resolver: InstrumentResolver,
        risk_manager: RiskManager,
        reports_dir: Optional[Path] = None,
        shadow_lab: Optional[object] = None,
    ) -> None:
        self.md = market_data
        self.resolver = resolver
        self.risk = risk_manager
        self.reports_dir = reports_dir or cfg.REPORTS_DIR
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        self.shadow_lab = shadow_lab
        self._seen_keys: Set[str] = set()
        self._seen_intrabar_rejects: Set[Tuple[str, str]] = set()

    def prune_seen_keys(self, keep_date_iso: str) -> None:
        """Clears prior-day deduplication keys during daily rollover."""
        self._seen_keys = {k for k in self._seen_keys if keep_date_iso in k}
        self._seen_intrabar_rejects = {pair for pair in self._seen_intrabar_rejects if keep_date_iso in pair[0]}

    def _maybe_spawn_ghost(
        self,
        filter_reason: str,
        profile_key: str,
        symbol: str,
        side: m.Side,
        bar: m.Bar,
        snap: m.IndicatorSnapshot,
        now: datetime,
        contract: Optional[m.Contract] = None,
        quote: Optional[m.Quote] = None,
    ) -> None:
        """Pillar B hook: spawns a live-tick Ghost trade when a valid setup is blocked by a LIVE filter/risk gate."""
        if self.shadow_lab is None or not cfg.SHADOW_GHOST_LAB_ENABLED:
            return
        profile = cfg.PROFILES[profile_key]
        c_use, q_use = contract, quote
        if c_use is None or q_use is None:
            exp = self.resolver.nearest_valid_expiry(symbol, profile.min_dte_trading_days, now.date())
            if exp is None:
                return
            atm, itm1 = self.resolver.resolve_strikes(symbol, bar.close, side, exp)
            for cand in (atm, itm1):
                if cand is None:
                    continue
                q = self.md.latest_quote(cand.instrument_key)
                if q is not None and shadow_entry_price(profile, cand, q, now) is not None:
                    c_use, q_use = cand, q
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
        )

    _DIAGNOSTIC_NO_SIGNAL_REASONS = frozenset({
        "INDICATORS_UNREADY",
        "HTF_UNREADY",
        "REGIME_MISMATCH",
        "COUNTER_NIFTY_WEAK_RS",
        "WEAK_BODY",
        "LOW_VOL",
        "LOW_ADX",
    })

    def _emit(self, ev: m.DecisionEvent) -> m.DecisionEvent:
        if ev.status != m.DecisionStatus.NO_SIGNAL or ev.reason_code in self._DIAGNOSTIC_NO_SIGNAL_REASONS:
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
                "strategy_version": cfg.STRATEGY_VERSION,
                "checkpoint": cfg.STRATEGY_CHECKPOINT,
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
        """Applies LIVE/SHADOW/OFF filter governance. Returns True if entry MUST be blocked."""
        if not triggered:
            return False
        mode = cfg.filter_action(filter_name, profile_key)
        if mode == "LIVE":
            return True
        if mode == "SHADOW":
            shadow_tags.append(filter_name)
        return False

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
    ) -> Tuple[m.DecisionEvent, Optional[m.Signal], Optional[m.RiskVerdict]]:
        profile = cfg.PROFILES[profile_key]
        lane = m.Lane(profile.lane)
        shadow_tags: List[str] = []

        if bar.timeframe_min != profile.signal_timeframe_min:
            return (
                m.DecisionEvent(now, lane, symbol, bar.ts, m.DecisionStatus.NO_SIGNAL, "WRONG_TF"),
                None,
                None,
            )

        # G1: Feed, 30s Circuit Breaker & Data Health
        if feed_paused:
            return self._emit(
                m.DecisionEvent(now, lane, symbol, bar.ts, m.DecisionStatus.REJECTED_ELIGIBILITY, "FEED_PAUSED")
            ), None, None

        snap = self.md.snapshot(underlying_key, profile.signal_timeframe_min, closed=True)
        feed_age = (now - last_tick_ts).total_seconds() if last_tick_ts else 999.0
        u_quote = self.md.latest_quote(underlying_key)
        u_stale = u_quote is not None and not u_quote.is_fresh(now, cfg.MAX_FEED_AGE_SEC)
        min_bars = cfg.WARMUP_15M_BARS if profile.signal_timeframe_min == 15 else cfg.WARMUP_5M_BARS
        if (not ws_connected) or feed_age > cfg.MAX_FEED_AGE_SEC or u_stale or snap.bars_count < min_bars:
            return self._emit(
                m.DecisionEvent(now, lane, symbol, bar.ts, m.DecisionStatus.REJECTED_ELIGIBILITY, "FEED_STALE")
            ), None, None

        # G2: Session Window (DST-aware for MCX NYMEX open) & Event Blackouts
        hm = clock.hhmm(now)
        entry_start, entry_end = clock.effective_entry_window(profile, now)
        if hm < entry_start or hm > entry_end:
            return m.DecisionEvent(now, lane, symbol, bar.ts, m.DecisionStatus.REJECTED_ELIGIBILITY, "OUTSIDE_WINDOW"), None, None

        if profile.exchange == "MCX_FO" and clock.is_eia_blackout(symbol, now):
            return self._emit(
                m.DecisionEvent(now, lane, symbol, bar.ts, m.DecisionStatus.REJECTED_ELIGIBILITY, "EVENT_BLACKOUT")
            ), None, None

        if profile.exchange == "NSE_FO":
            if self.resolver.is_in_fo_ban(symbol):
                return self._emit(
                    m.DecisionEvent(now, lane, symbol, bar.ts, m.DecisionStatus.REJECTED_ELIGIBILITY, "FNO_BAN")
                ), None, None
            if self.resolver.is_in_earnings_blackout(symbol, now.date()):
                return self._emit(
                    m.DecisionEvent(now, lane, symbol, bar.ts, m.DecisionStatus.REJECTED_ELIGIBILITY, "EARNINGS_BLACKOUT")
                ), None, None

        # G3: HTF Trend & Regime Filter (handles both closed 5m bars and rolling 5m bars without stale vol/prev_bar desync)
        is_rolling = snap.last_bar is not None and bar.ts > snap.last_bar.ts
        ref_prev = snap.last_bar if is_rolling else snap.prev_bar
        if is_rolling:
            minute = self.md.snapshot(underlying_key, 1, closed=True)
            if minute.last_bar is not None and minute.last_bar.ts == bar.ts and minute.vwap > 0:
                snap.vwap = minute.vwap
            s_tf = self.md._series.get((underlying_key, profile.signal_timeframe_min))
            prior_vols = [b.volume for b in list(s_tf.bars)[-20:]] if (s_tf is not None and s_tf.bars) else []
            avg_v = (sum(prior_vols) / len(prior_vols)) if prior_vols else 0.0
            eff_vol_ratio = (bar.volume / avg_v) if avg_v > 0 else 1.0
        else:
            eff_vol_ratio = snap.vol_ratio

        if snap.atr14 <= 0 or ref_prev is None:
            return self._emit(
                m.DecisionEvent(now, lane, symbol, bar.ts, m.DecisionStatus.NO_SIGNAL, "INDICATORS_UNREADY", detail=f"bars={snap.bars_count} atr={snap.atr14:.2f}")
            ), None, None

        side: Optional[m.Side] = None
        breakout_lvl = 0.0
        setup_reason = f"PDHL_{profile.signal_timeframe_min}M"
        if profile.setup_mode in ("PDHL", "PDHL_15M"):
            has_pdhl = snap.pdh > 0 and snap.pdl > 0
            if has_pdhl and bar.close > snap.pdh and ref_prev.close <= snap.pdh and bar.close > snap.vwap:
                side = m.Side.CE
                breakout_lvl = snap.pdh
            elif has_pdhl and bar.close < snap.pdl and ref_prev.close >= snap.pdl and bar.close < snap.vwap:
                side = m.Side.PE
                breakout_lvl = snap.pdl

        if side is None:
            dh, dl = self.md.donchian_levels(underlying_key, profile.signal_timeframe_min, profile.breakout_lookback, include_latest=is_rolling)
            low_adx_breakout = False
            if snap.adx14 >= profile.adx_min:
                if snap.ema_fast > snap.ema_slow and bar.close > snap.vwap and dh > 0 and bar.close > dh:
                    side = m.Side.CE
                    breakout_lvl = dh
                    setup_reason = f"DONCHIAN_{profile.signal_timeframe_min}M"
                elif snap.ema_fast < snap.ema_slow and bar.close < snap.vwap and dl > 0 and bar.close < dl:
                    side = m.Side.PE
                    breakout_lvl = dl
                    setup_reason = f"DONCHIAN_{profile.signal_timeframe_min}M"
                elif (
                    snap.ema_fast > snap.ema_slow
                    and bar.close > bar.open
                    and bar.close > snap.ema_fast
                    and bar.close > snap.vwap
                    and bar.close > ref_prev.high
                    and ref_prev.low <= max(snap.ema_fast, snap.vwap) + 0.15 * snap.atr14
                ):
                    side = m.Side.CE
                    breakout_lvl = max(snap.ema_fast, snap.vwap)
                    setup_reason = "EMA_PULLBACK"
                elif (
                    snap.ema_fast < snap.ema_slow
                    and bar.close < bar.open
                    and bar.close < snap.ema_fast
                    and bar.close < snap.vwap
                    and bar.close < ref_prev.low
                    and ref_prev.high >= min(snap.ema_fast, snap.vwap) - 0.15 * snap.atr14
                ):
                    side = m.Side.PE
                    breakout_lvl = min(snap.ema_fast, snap.vwap)
                    setup_reason = "EMA_PULLBACK"
            elif (dh > 0 and bar.close > dh) or (dl > 0 and bar.close < dl):
                low_adx_breakout = True

            # Intraday Reversal Setups (zero EMA-lag): VWAP reclaims & failed-breakout liquidity sweeps
            rev_body_min = max(0.40, profile.min_body_ratio)
            rev_vol_min = max(1.15, profile.min_vol_ratio)
            if side is None and snap.vwap > 0 and bar.body_ratio >= rev_body_min and eff_vol_ratio >= rev_vol_min:
                if (
                    ref_prev.close <= snap.vwap
                    and bar.close > snap.vwap
                    and bar.close > bar.open
                    and bar.close > ref_prev.high
                ):
                    side = m.Side.CE
                    breakout_lvl = snap.vwap
                    setup_reason = "VWAP_RECLAIM_REV"
                elif (
                    ref_prev.close >= snap.vwap
                    and bar.close < snap.vwap
                    and bar.close < bar.open
                    and bar.close < ref_prev.low
                ):
                    side = m.Side.PE
                    breakout_lvl = snap.vwap
                    setup_reason = "VWAP_RECLAIM_REV"

            if side is None and eff_vol_ratio >= rev_vol_min and bar.body_ratio >= rev_body_min:
                sweep_low = (
                    snap.pdl if (snap.pdl > 0 and min(bar.low, ref_prev.low) < snap.pdl)
                    else (dl if (dl > 0 and min(bar.low, ref_prev.low) < dl) else 0.0)
                )
                sweep_high = (
                    snap.pdh if (snap.pdh > 0 and max(bar.high, ref_prev.high) > snap.pdh)
                    else (dh if (dh > 0 and max(bar.high, ref_prev.high) > dh) else 0.0)
                )
                if sweep_low > 0 and bar.close > sweep_low and bar.close > bar.open and bar.close > ref_prev.high:
                    side = m.Side.CE
                    breakout_lvl = sweep_low
                    setup_reason = "FAILED_BO_REV"
                elif sweep_high > 0 and bar.close < sweep_high and bar.close < bar.open and bar.close < ref_prev.low:
                    side = m.Side.PE
                    breakout_lvl = sweep_high
                    setup_reason = "FAILED_BO_REV"

            if side is None:
                if low_adx_breakout:
                    return self._emit(
                        m.DecisionEvent(
                            now, lane, symbol, bar.ts, m.DecisionStatus.NO_SIGNAL, "LOW_ADX",
                            detail=f"adx={snap.adx14:.1f}<{profile.adx_min:.1f}",
                        )
                    ), None, None
                return m.DecisionEvent(now, lane, symbol, bar.ts, m.DecisionStatus.NO_SIGNAL, "NO_TRIGGER"), None, None

        if profile.require_nifty_15m_ema:
            nif = self.md.snapshot(cfg.NIFTY_SPOT_KEY, 15)
            if nif.bars_count < 21:
                return self._emit(
                    m.DecisionEvent(now, lane, symbol, bar.ts, m.DecisionStatus.REJECTED_ELIGIBILITY, "NIFTY_UNREADY")
                ), None, None
            if side == m.Side.CE and not (nif.ema_fast > nif.ema_slow):
                return self._emit(
                    m.DecisionEvent(now, lane, symbol, bar.ts, m.DecisionStatus.NO_SIGNAL, "REGIME_MISMATCH", detail=f"side=CE nifty_ema={nif.ema_fast:.1f}<={nif.ema_slow:.1f}")
                ), None, None
            if side == m.Side.PE and not (nif.ema_fast < nif.ema_slow):
                return self._emit(
                    m.DecisionEvent(now, lane, symbol, bar.ts, m.DecisionStatus.NO_SIGNAL, "REGIME_MISMATCH", detail=f"side=PE nifty_ema={nif.ema_fast:.1f}>={nif.ema_slow:.1f}")
                ), None, None
        elif profile.exchange == "NSE_FO" and setup_reason not in ("VWAP_RECLAIM_REV", "FAILED_BO_REV"):
            nif = self.md.snapshot(cfg.NIFTY_SPOT_KEY, 15)
            if nif.bars_count >= 21 and nif.ema_fast > 0 and nif.ema_slow > 0:
                rs_val = self.md.relative_strength_vs(underlying_key, cfg.NIFTY_SPOT_KEY, 15)
                if rs_val is not None:
                    if side == m.Side.CE and nif.ema_fast < nif.ema_slow and rs_val < cfg.NSE_RS_MIN_DIFF_PCT:
                        return self._emit(
                            m.DecisionEvent(
                                now, lane, symbol, bar.ts, m.DecisionStatus.NO_SIGNAL, "COUNTER_NIFTY_WEAK_RS",
                                detail=f"side=CE rs={rs_val:+.2f}%<{cfg.NSE_RS_MIN_DIFF_PCT:.2f}%",
                            )
                        ), None, None
                    if side == m.Side.PE and nif.ema_fast > nif.ema_slow and rs_val > -cfg.NSE_RS_MIN_DIFF_PCT:
                        return self._emit(
                            m.DecisionEvent(
                                now, lane, symbol, bar.ts, m.DecisionStatus.NO_SIGNAL, "COUNTER_NIFTY_WEAK_RS",
                                detail=f"side=PE rs={rs_val:+.2f}%>-{cfg.NSE_RS_MIN_DIFF_PCT:.2f}%",
                            )
                        ), None, None

        if profile.require_daily_trend:
            s60 = self.md.snapshot(underlying_key, 60)
            if s60.bars_count < 21 or snap.daily_ema20 <= 0:
                return self._emit(
                    m.DecisionEvent(now, lane, symbol, bar.ts, m.DecisionStatus.NO_SIGNAL, "HTF_UNREADY", detail=f"bars60={s60.bars_count} dema20={snap.daily_ema20:.2f}")
                ), None, None
            if side == m.Side.CE and not (s60.ema_fast > s60.ema_slow and snap.daily_close > snap.daily_ema20):
                return self._emit(
                    m.DecisionEvent(now, lane, symbol, bar.ts, m.DecisionStatus.NO_SIGNAL, "REGIME_MISMATCH", detail=f"side=CE htf60={s60.ema_fast:.1f}/{s60.ema_slow:.1f} d={snap.daily_close:.1f}/{snap.daily_ema20:.1f}")
                ), None, None
            if side == m.Side.PE and not (s60.ema_fast < s60.ema_slow and snap.daily_close < snap.daily_ema20):
                return self._emit(
                    m.DecisionEvent(now, lane, symbol, bar.ts, m.DecisionStatus.NO_SIGNAL, "REGIME_MISMATCH", detail=f"side=PE htf60={s60.ema_fast:.1f}/{s60.ema_slow:.1f} d={snap.daily_close:.1f}/{snap.daily_ema20:.1f}")
                ), None, None

        # G4: Candle Body & Volume Confirmation
        if bar.body_ratio < profile.min_body_ratio:
            return self._emit(
                m.DecisionEvent(now, lane, symbol, bar.ts, m.DecisionStatus.NO_SIGNAL, "WEAK_BODY", detail=f"body={bar.body_ratio:.2f}<{profile.min_body_ratio:.2f}")
            ), None, None
        if eff_vol_ratio < profile.min_vol_ratio:
            return self._emit(
                m.DecisionEvent(now, lane, symbol, bar.ts, m.DecisionStatus.NO_SIGNAL, "LOW_VOL", detail=f"vol={eff_vol_ratio:.2f}<{profile.min_vol_ratio:.2f}")
            ), None, None

        # Idempotency key normalized to signal timeframe bucket (prevents rolling-5m duplicate signal/ghost storms)
        tf_bucket = max(1, profile.signal_timeframe_min)
        norm_ts = bar.ts.replace(minute=(bar.ts.minute // tf_bucket) * tf_bucket, second=0, microsecond=0)
        sig_id = f"{lane.value}:{symbol}:{side.value}:{norm_ts.isoformat()}"
        if sig_id in self._seen_keys:
            return m.DecisionEvent(now, lane, symbol, bar.ts, m.DecisionStatus.NO_SIGNAL, "DUPLICATE_BAR"), None, None

        # G5: Extension & Ignition / Regime Filter Funnel (LIVE / SHADOW / OFF)
        lunch_lo, lunch_hi = cfg.NSE_LUNCH_WINDOW_HHMM
        in_lunch = (
            profile.exchange == "NSE_FO"
            and (lunch_lo <= hm < lunch_hi)
            and (snap.adx14 < profile.adx_lunch_min)
            and (snap.er_13 < 0.35)
        )
        if self._apply_filter("LUNCH_CHOP", profile_key, in_lunch, shadow_tags):
            self._maybe_spawn_ghost("LUNCH_CHOP", profile_key, symbol, side, bar, snap, now)
            return self._emit(
                m.DecisionEvent(now, lane, symbol, bar.ts, m.DecisionStatus.REJECTED_ELIGIBILITY, "LUNCH_CHOP", shadow_tags=tuple(shadow_tags))
            ), None, None

        if snap.er_13 < cfg.IGNITION_ER_MIN:
            if setup_reason in ("VWAP_RECLAIM_REV", "FAILED_BO_REV"):
                shadow_tags.append("LOW_EFFICIENCY")
            elif self._apply_filter("LOW_EFFICIENCY", profile_key, True, shadow_tags):
                self._maybe_spawn_ghost("LOW_EFFICIENCY", profile_key, symbol, side, bar, snap, now)
                return self._emit(
                    m.DecisionEvent(now, lane, symbol, bar.ts, m.DecisionStatus.REJECTED_ELIGIBILITY, "LOW_EFFICIENCY", detail=f"er={snap.er_13:.2f}", shadow_tags=tuple(shadow_tags))
                ), None, None

        if self._apply_filter("ADX_EXHAUSTION", profile_key, snap.adx14 > cfg.IGNITION_ADX_MAX, shadow_tags):
            self._maybe_spawn_ghost("ADX_EXHAUSTION", profile_key, symbol, side, bar, snap, now)
            return self._emit(
                m.DecisionEvent(now, lane, symbol, bar.ts, m.DecisionStatus.REJECTED_ELIGIBILITY, "ADX_EXHAUSTION", detail=f"adx={snap.adx14:.1f}", shadow_tags=tuple(shadow_tags))
            ), None, None

        ext_cap_atr = profile.max_break_ext_atr + (cfg.PE_BREAK_EXT_BONUS_ATR if side == m.Side.PE else 0.0)
        if abs(bar.close - breakout_lvl) > ext_cap_atr * snap.atr14:
            if setup_reason in ("VWAP_RECLAIM_REV", "FAILED_BO_REV"):
                shadow_tags.append("OVEREXTENDED")
            elif self._apply_filter("OVEREXTENDED", profile_key, True, shadow_tags):
                self._maybe_spawn_ghost("OVEREXTENDED", profile_key, symbol, side, bar, snap, now)
                return self._emit(
                    m.DecisionEvent(now, lane, symbol, bar.ts, m.DecisionStatus.REJECTED_ELIGIBILITY, "OVEREXTENDED", shadow_tags=tuple(shadow_tags))
                ), None, None

        if self._apply_filter("VWAP_EXTENDED", profile_key, abs(bar.close - snap.vwap) > profile.max_vwap_ext_atr * snap.atr14, shadow_tags):
            self._maybe_spawn_ghost("VWAP_EXTENDED", profile_key, symbol, side, bar, snap, now)
            return self._emit(
                m.DecisionEvent(now, lane, symbol, bar.ts, m.DecisionStatus.REJECTED_ELIGIBILITY, "VWAP_EXTENDED", shadow_tags=tuple(shadow_tags))
            ), None, None

        return self._finalize_entry(
            profile_key, symbol, side, bar, snap, setup_reason, sig_id, shadow_tags, open_positions, now
        )

    def evaluate_intrabar_ignition(
        self,
        profile_key: str,
        symbol: str,
        underlying_key: str,
        quote: m.Quote,
        now: datetime,
        ws_connected: bool,
        last_tick_ts: Optional[datetime],
        open_positions: Dict[str, m.Position],
        *,
        feed_paused: bool = False,
    ) -> Tuple[Optional[m.DecisionEvent], Optional[m.Signal], Optional[m.RiskVerdict]]:
        """Zero-lag intrabar early-ignition using Upstox V3 live OFI Z-score + Tape Delta + Micro-Price Skew + ATP."""
        profile = cfg.PROFILES[profile_key]
        lane = m.Lane(profile.lane)
        if feed_paused or not ws_connected:
            return None, None, None
        feed_age = (now - last_tick_ts).total_seconds() if last_tick_ts else 999.0
        if feed_age > cfg.MAX_FEED_AGE_SEC or not quote.is_fresh(now, cfg.MAX_FEED_AGE_SEC):
            return None, None, None

        hm = clock.hhmm(now)
        entry_start, entry_end = clock.effective_entry_window(profile, now)
        if hm < entry_start or hm > entry_end:
            return None, None, None
        if profile.exchange == "MCX_FO" and clock.is_eia_blackout(symbol, now):
            return None, None, None
        if profile.exchange == "NSE_FO":
            if self.resolver.is_in_fo_ban(symbol) or self.resolver.is_in_earnings_blackout(symbol, now.date()):
                return None, None, None

        snap = self.md.snapshot(underlying_key, profile.signal_timeframe_min)
        min_bars = cfg.WARMUP_15M_BARS if profile.signal_timeframe_min == 15 else cfg.WARMUP_5M_BARS
        if snap.atr14 <= 0 or snap.bars_count < min_bars:
            return None, None, None

        micro = self.md.microstructure(underlying_key)
        if micro.ticks_seen < 5:
            return None, None, None
        ltp = quote.ltp
        ref_vwap = micro.atp if micro.atp > 0 else snap.vwap
        if ltp <= 0 or ref_vwap <= 0:
            return None, None, None

        dh, dl = self.md.donchian_levels(underlying_key, profile.signal_timeframe_min, profile.breakout_lookback, include_latest=True)
        hi_levels = [v for v in (snap.pdh, dh) if v > 0]
        lo_levels = [v for v in (snap.pdl, dl) if v > 0]
        max_ext = cfg.EARLY_IGNITION_MAX_EXT_ATR * snap.atr14

        side: Optional[m.Side] = None
        if (
            micro.ofi_z >= cfg.OFI_IGNITION_Z_MIN
            and micro.tape_delta_60s > 0
            and micro.micro_skew_avg >= cfg.MICRO_SKEW_IGNITION_MIN
            and ltp > ref_vwap
            and any(0.0 < (ltp - lvl) <= max_ext for lvl in hi_levels)
        ):
            side = m.Side.CE
        elif (
            micro.ofi_z <= -cfg.OFI_IGNITION_Z_MIN
            and micro.tape_delta_60s < 0
            and micro.micro_skew_avg <= -cfg.MICRO_SKEW_IGNITION_MIN
            and ltp < ref_vwap
            and any(0.0 < (lvl - ltp) <= max_ext for lvl in lo_levels)
        ):
            side = m.Side.PE

        if side is None:
            return None, None, None

        # Align intrabar early-ignition with core trend, ADX, and NIFTY relative-strength gates
        if snap.ema_fast > 0 and snap.ema_slow > 0:
            if side == m.Side.CE and not (snap.ema_fast > snap.ema_slow):
                return None, None, None
            if side == m.Side.PE and not (snap.ema_fast < snap.ema_slow):
                return None, None, None
        if snap.adx14 < profile.adx_min:
            return None, None, None

        tf = max(1, profile.signal_timeframe_min)
        bucket_ts = now.replace(minute=(now.minute // tf) * tf, second=0, microsecond=0)
        sig_id = f"{lane.value}:{symbol}:{side.value}:{bucket_ts.isoformat()}"
        if sig_id in self._seen_keys:
            return None, None, None

        if profile.require_nifty_15m_ema:
            nif = self.md.snapshot(cfg.NIFTY_SPOT_KEY, 15)
            if nif.bars_count < 21:
                return None, None, None
            if (side == m.Side.CE and not (nif.ema_fast > nif.ema_slow)) or (
                side == m.Side.PE and not (nif.ema_fast < nif.ema_slow)
            ):
                return None, None, None
        elif profile.exchange == "NSE_FO":
            nif = self.md.snapshot(cfg.NIFTY_SPOT_KEY, 15)
            if nif.bars_count >= 21 and nif.ema_fast > 0 and nif.ema_slow > 0:
                rs_val = self.md.relative_strength_vs(underlying_key, cfg.NIFTY_SPOT_KEY, 15)
                if rs_val is not None:
                    if side == m.Side.CE and nif.ema_fast < nif.ema_slow and rs_val < cfg.NSE_RS_MIN_DIFF_PCT:
                        return None, None, None
                    if side == m.Side.PE and nif.ema_fast > nif.ema_slow and rs_val > -cfg.NSE_RS_MIN_DIFF_PCT:
                        return None, None, None

        if profile.require_daily_trend:
            s60 = self.md.snapshot(underlying_key, 60)
            if s60.bars_count < 21 or snap.daily_ema20 <= 0:
                return None, None, None
            if side == m.Side.CE and not (s60.ema_fast > s60.ema_slow and snap.daily_close > snap.daily_ema20):
                return None, None, None
            if side == m.Side.PE and not (s60.ema_fast < s60.ema_slow and snap.daily_close < snap.daily_ema20):
                return None, None, None

        syn_bar = m.Bar(underlying_key, profile.signal_timeframe_min, bucket_ts, ltp, ltp, ltp, ltp, 0.0)
        ign_tags: List[str] = []
        lunch_lo, lunch_hi = cfg.NSE_LUNCH_WINDOW_HHMM
        in_lunch = (
            profile.exchange == "NSE_FO"
            and (lunch_lo <= hm < lunch_hi)
            and (snap.adx14 < profile.adx_lunch_min)
            and (snap.er_13 < 0.35)
        )
        if self._apply_filter("LUNCH_CHOP", profile_key, in_lunch, ign_tags):
            if not self._should_emit_reject(sig_id, "LUNCH_CHOP", True):
                return None, None, None
            self._maybe_spawn_ghost("LUNCH_CHOP", profile_key, symbol, side, syn_bar, snap, now)
            return self._emit(
                m.DecisionEvent(now, lane, symbol, bucket_ts, m.DecisionStatus.REJECTED_ELIGIBILITY, "LUNCH_CHOP", shadow_tags=tuple(ign_tags))
            ), None, None
        if self._apply_filter("LOW_EFFICIENCY", profile_key, snap.er_13 < cfg.IGNITION_ER_MIN, ign_tags):
            if not self._should_emit_reject(sig_id, "LOW_EFFICIENCY", True):
                return None, None, None
            self._maybe_spawn_ghost("LOW_EFFICIENCY", profile_key, symbol, side, syn_bar, snap, now)
            return self._emit(
                m.DecisionEvent(now, lane, symbol, bucket_ts, m.DecisionStatus.REJECTED_ELIGIBILITY, "LOW_EFFICIENCY", detail=f"er={snap.er_13:.2f}", shadow_tags=tuple(ign_tags))
            ), None, None
        if self._apply_filter("ADX_EXHAUSTION", profile_key, snap.adx14 > cfg.IGNITION_ADX_MAX, ign_tags):
            if not self._should_emit_reject(sig_id, "ADX_EXHAUSTION", True):
                return None, None, None
            self._maybe_spawn_ghost("ADX_EXHAUSTION", profile_key, symbol, side, syn_bar, snap, now)
            return self._emit(
                m.DecisionEvent(now, lane, symbol, bucket_ts, m.DecisionStatus.REJECTED_ELIGIBILITY, "ADX_EXHAUSTION", detail=f"adx={snap.adx14:.1f}", shadow_tags=tuple(ign_tags))
            ), None, None
        if self._apply_filter("VWAP_EXTENDED", profile_key, abs(ltp - ref_vwap) > profile.max_vwap_ext_atr * snap.atr14, ign_tags):
            if not self._should_emit_reject(sig_id, "VWAP_EXTENDED", True):
                return None, None, None
            self._maybe_spawn_ghost("VWAP_EXTENDED", profile_key, symbol, side, syn_bar, snap, now)
            return self._emit(
                m.DecisionEvent(now, lane, symbol, bucket_ts, m.DecisionStatus.REJECTED_ELIGIBILITY, "VWAP_EXTENDED", shadow_tags=tuple(ign_tags))
            ), None, None

        return self._finalize_entry(
            profile_key, symbol, side, syn_bar, snap, "OFI_EARLY_IGNITION", sig_id, ign_tags, open_positions, now,
            dedupe_rejects=True,
        )

    def _should_emit_reject(self, sig_id: str, reason_code: str, dedupe_rejects: bool) -> bool:
        if not dedupe_rejects:
            return True
        key = (sig_id, reason_code)
        if key in self._seen_intrabar_rejects:
            return False
        if len(self._seen_intrabar_rejects) > 2000:
            self._seen_intrabar_rejects.clear()
        self._seen_intrabar_rejects.add(key)
        return True

    def _finalize_entry(
        self,
        profile_key: str,
        symbol: str,
        side: m.Side,
        bar: m.Bar,
        snap: m.IndicatorSnapshot,
        setup_reason: str,
        sig_id: str,
        shadow_tags: List[str],
        open_positions: Dict[str, m.Position],
        now: datetime,
        *,
        dedupe_rejects: bool = False,
    ) -> Tuple[Optional[m.DecisionEvent], Optional[m.Signal], Optional[m.RiskVerdict]]:
        profile = cfg.PROFILES[profile_key]
        lane = m.Lane(profile.lane)
        # G6: Contract & DTE Selection (ATM fallback ITM-1)
        expiry = self.resolver.nearest_valid_expiry(symbol, profile.min_dte_trading_days, now.date())
        if expiry is None:
            if not self._should_emit_reject(sig_id, "DTE_CUTOFF", dedupe_rejects):
                return None, None, None
            return self._emit(
                m.DecisionEvent(now, lane, symbol, bar.ts, m.DecisionStatus.REJECTED_ELIGIBILITY, "DTE_CUTOFF")
            ), None, None
        atm, itm1 = self.resolver.resolve_strikes(symbol, bar.close, side, expiry)
        candidates = [c for c in (atm, itm1) if c is not None]
        if not candidates:
            if not self._should_emit_reject(sig_id, "NO_CONTRACT", dedupe_rejects):
                return None, None, None
            return self._emit(
                m.DecisionEvent(now, lane, symbol, bar.ts, m.DecisionStatus.REJECTED_ELIGIBILITY, "NO_CONTRACT")
            ), None, None

        # G7: Liquidity, Spread, Depth, Anti-Spoof & Option-Side Demand Confirmation
        chosen_contract: Optional[m.Contract] = None
        chosen_quote: Optional[m.Quote] = None
        chosen_shadow_tags: List[str] = list(shadow_tags)
        last_g7_reason = "NO_QUOTE"
        last_g7_blocked: Optional[Tuple[str, m.Contract, m.Quote]] = None

        for cand in candidates:
            cand_tags = list(shadow_tags)
            q = self.md.latest_quote(cand.instrument_key)
            if q is None or not q.is_fresh(now, cfg.MAX_FEED_AGE_SEC):
                last_g7_reason = "OPT_QUOTE_STALE"
                continue
            if q.ask < profile.min_premium:
                last_g7_reason = "LOW_PREM"
                continue
            if q.rel_spread > profile.max_rel_spread or q.abs_spread > profile.max_abs_spread:
                last_g7_reason = "SPRD_WIDE"
                continue
            qty_mult = 1 if profile.exchange == "MCX_FO" else cand.lot_size
            if q.top5_ask_qty < profile.min_depth_lots_mult * qty_mult:
                last_g7_reason = "THIN_BOOK"
                continue
            if q.vtt < profile.min_day_vol_lots * qty_mult:
                last_g7_reason = "LOW_OPT_DAY_VOL"
                continue
            if q.delta is not None and not (profile.delta_bounds[0] <= abs(q.delta) <= profile.delta_bounds[1]):
                last_g7_reason = "DELTA_OUT_OF_BOUNDS"
                continue

            flow = analyze_orderbook(q)
            if flow.has_depth:
                if self._apply_filter("SPOOFED_BOOK", profile_key, flow.is_spoofed_book, cand_tags):
                    last_g7_reason = f"SPOOFED_BOOK:{flow.spoof_reason}"
                    last_g7_blocked = ("SPOOFED_BOOK", cand, q)
                    continue
                if self._apply_filter("EVAPORATING_BID", profile_key, flow.is_evaporating_bid, cand_tags):
                    last_g7_reason = "EVAPORATING_BID"
                    last_g7_blocked = ("EVAPORATING_BID", cand, q)
                    continue

            if setup_reason not in ("VWAP_RECLAIM_REV", "FAILED_BO_REV") and q.atp > 0 and q.ltp > 0:
                if self._apply_filter("OPT_BELOW_ATP", profile_key, q.ltp < q.atp * 0.98, cand_tags):
                    last_g7_reason = "OPT_BELOW_ATP"
                    last_g7_blocked = ("OPT_BELOW_ATP", cand, q)
                    continue

            if profile.require_opt_vwap_confirm:
                ok_opt, opt_rsn = self.md.option_demand_check(cand.instrument_key, profile.min_opt_vol_ratio, bar_ts=bar.ts)
                if not ok_opt:
                    last_g7_reason = opt_rsn
                    continue

            chosen_contract = cand
            chosen_quote = q
            chosen_shadow_tags = cand_tags
            break

        if chosen_contract is None or chosen_quote is None:
            if not self._should_emit_reject(sig_id, last_g7_reason, dedupe_rejects):
                return None, None, None
            if last_g7_blocked is not None:
                b_rsn, b_c, b_q = last_g7_blocked
                self._maybe_spawn_ghost(b_rsn, profile_key, symbol, side, bar, snap, now, contract=b_c, quote=b_q)
            return self._emit(
                m.DecisionEvent(now, lane, symbol, bar.ts, m.DecisionStatus.REJECTED_ELIGIBILITY, last_g7_reason, shadow_tags=tuple(shadow_tags))
            ), None, None

        # Compute immutable 1R option risk & structural underlying SL
        delta_used = abs(chosen_quote.delta) if chosen_quote.delta is not None else (0.52 if chosen_contract == atm else 0.64)
        u_sl_dist = profile.sl_atr_mult * snap.atr14
        u_sl = (bar.close - u_sl_dist) if side == m.Side.CE else (bar.close + u_sl_dist)
        min_opt_pct = float(getattr(profile, "min_opt_risk_pct", cfg.MIN_OPT_RISK_PCT))
        min_opt_risk = max(4.0 * chosen_contract.tick_size, min_opt_pct * chosen_quote.ask)
        raw_opt_risk = max(min_opt_risk, min(delta_used * u_sl_dist, profile.max_opt_risk_pct * chosen_quote.ask))
        opt_risk_pts = round_to_tick(raw_opt_risk, chosen_contract.tick_size)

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
        )

        # G8: Risk Authority Gate
        buy_chg = compute_order_charges(profile.exchange, "BUY", chosen_contract.lot_size, chosen_quote.ask)["total"]
        sell_chg = compute_order_charges(profile.exchange, "SELL", chosen_contract.lot_size, chosen_quote.ask)["total"]
        verdict = self.risk.evaluate(sig, profile, open_positions, buy_chg + sell_chg, now)
        if not verdict.approved:
            if not self._should_emit_reject(sig_id, verdict.reason_code, dedupe_rejects):
                return None, None, verdict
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
            )
            return self._emit(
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
            ), None, verdict

        # G9: Pre-Exec Price Chase Check
        live_q = self.md.latest_quote(chosen_contract.instrument_key)
        if live_q is None or live_q.ask > sig.signal_ask + cfg.MAX_CHASE_TICKS * chosen_contract.tick_size:
            if not self._should_emit_reject(sig_id, "PRICE_RAN_AWAY", dedupe_rejects):
                return None, None, verdict
            return self._emit(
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
            ), None, verdict

        self._seen_keys.add(sig_id)
        ev = self._emit(
            m.DecisionEvent(
                now,
                lane,
                symbol,
                bar.ts,
                m.DecisionStatus.SIGNAL_QUEUED,
                "ALL_GATES_PASSED",
                detail=f"{chosen_contract.trading_symbol} ask={chosen_quote.ask:.2f} 1R={opt_risk_pts:.2f}",
                signal_id=sig_id,
                shadow_tags=tuple(chosen_shadow_tags),
            )
        )
        return ev, sig, verdict
