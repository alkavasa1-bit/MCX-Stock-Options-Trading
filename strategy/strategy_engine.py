"""Deterministic 9-gate entry decision engine with Filter Governance (LIVE / SHADOW /
OFF).
Primary entry logic FROZEN.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from core import clock
from core import config as cfg
from core.io_utils import append_jsonl_locked
from core import models as m
from core.pricing import (
    book_price,
    compute_opt_risk_pts,
    compute_order_charges,
    compute_structural_risk_pts,
    round_to_tick,
    shadow_entry_price,
)
from execution.risk_manager import RiskManager
from feed.instrument_resolver import InstrumentResolver
from feed.market_data import IndicatorSnapshot, MarketDataStore, analyze_orderbook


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
    ) -> None:
        self.md = market_data
        self.resolver = resolver
        self.risk = risk_manager
        self.reports_dir = reports_dir or cfg.REPORTS_DIR
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        self.shadow_lab = shadow_lab
        self._seen_keys: Set[str] = set()
        self._seen_intrabar_rejects: Set[Tuple[str, str]] = set()
        self._armed_setups: Dict[str, Dict[str, Any]] = {}

    def prune_seen_keys(self, keep_date_iso: str) -> None:
        """Clears prior-day deduplication keys during daily rollover."""
        self._seen_keys = {k for k in self._seen_keys if keep_date_iso in k}
        self._seen_intrabar_rejects = {
            pair for pair in self._seen_intrabar_rejects if keep_date_iso in pair[0]
        }
        self._armed_setups = {
            k: v
            for k, v in self._armed_setups.items()
            if keep_date_iso in v["bar_ts"].isoformat()
        }

    def confirm_signal_executed(self, sig_id: str, underlying_key: str = "") -> None:
        """Marks a deferred signal as executed after fill succeeds."""
        if sig_id:
            self._seen_keys.add(sig_id)
        if underlying_key:
            self._armed_setups.pop(underlying_key, None)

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
    ) -> None:
        """Pillar B hook: spawns a live-tick Ghost trade when a valid setup is blocked
        by a
        LIVE filter/risk gate.
        """
        if self.shadow_lab is None or not cfg.SHADOW_GHOST_LAB_ENABLED:
            return
        profile = cfg.PROFILES[profile_key]
        c_use, q_use = contract, quote
        delta_fb = fallback_delta
        if c_use is None or q_use is None:
            exp = self.resolver.nearest_valid_expiry(
                symbol, profile.min_dte_trading_days, now.date()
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
                    delta_fb = 0.52 if cand == atm else 0.64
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
        )

    _DIAGNOSTIC_NO_SIGNAL_REASONS = frozenset(
        {
            "INDICATORS_UNREADY",
            "HTF_UNREADY",
            "REGIME_MISMATCH",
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
        entry_start, entry_end = clock.effective_entry_window(profile, now)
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
    def _detect_donchian(
        bar: m.Bar, snap: IndicatorSnapshot, dh: float, dl: float
    ) -> Optional[m.Side]:
        if snap.vwap <= 0:
            return None
        br = bar.bar_range
        ce_close_strong = br <= 0 or ((bar.close - bar.low) / br) >= 0.55
        pe_close_strong = br <= 0 or ((bar.high - bar.close) / br) >= 0.55
        if (
            bar.close > bar.open
            and ce_close_strong
            and snap.ema_fast > snap.ema_slow
            and bar.close > snap.vwap
            and dh > 0
            and bar.close > dh
        ):
            return m.Side.CE
        if (
            bar.close < bar.open
            and pe_close_strong
            and snap.ema_fast < snap.ema_slow
            and bar.close < snap.vwap
            and dl > 0
            and bar.close < dl
        ):
            return m.Side.PE
        return None

    @staticmethod
    def _detect_ema_pullback(
        bar: m.Bar, ref_prev: m.Bar, snap: IndicatorSnapshot
    ) -> Optional[m.Side]:
        if snap.vwap <= 0:
            return None
        if (
            snap.ema_fast > snap.ema_slow
            and bar.close > bar.open
            and bar.close > snap.ema_fast
            and bar.close > snap.vwap
            and bar.close > ref_prev.high
            and ref_prev.low <= max(snap.ema_fast, snap.vwap) + 0.15 * snap.atr14
        ):
            return m.Side.CE
        if (
            snap.ema_fast < snap.ema_slow
            and bar.close < bar.open
            and bar.close < snap.ema_fast
            and bar.close < snap.vwap
            and bar.close < ref_prev.low
            and ref_prev.high >= min(snap.ema_fast, snap.vwap) - 0.15 * snap.atr14
        ):
            return m.Side.PE
        return None

    @staticmethod
    def _detect_vwap_reclaim(
        profile: cfg.AssetProfile, bar: m.Bar, ref_prev: m.Bar, snap: IndicatorSnapshot
    ) -> Optional[m.Side]:
        rev_body_min = max(0.40, profile.min_body_ratio)
        rev_vol_min = max(1.15, profile.min_vol_ratio)
        dead_chop = (
            (snap.er_13 < 0.22 and snap.prev_er_13 < 0.25)
            or (snap.er_13 < 0.25 and snap.adx14 < 18.0)
        )
        if (
            bar.body_ratio < rev_body_min
            or snap.vol_ratio < rev_vol_min
            or dead_chop
        ):
            return None
        if snap.vwap <= 0:
            return None
        prev_vwap = snap.prev_vwap if snap.prev_vwap > 0 else snap.vwap
        if (
            ref_prev.close <= prev_vwap
            and bar.close > snap.vwap
            and bar.close > bar.open
            and bar.close > ref_prev.high
        ):
            return m.Side.CE
        if (
            ref_prev.close >= prev_vwap
            and bar.close < snap.vwap
            and bar.close < bar.open
            and bar.close < ref_prev.low
        ):
            return m.Side.PE
        return None

    @staticmethod
    def _detect_failed_breakout(
        profile: cfg.AssetProfile,
        bar: m.Bar,
        ref_prev: m.Bar,
        snap: IndicatorSnapshot,
        dh: float,
        dl: float,
    ) -> Optional[m.Side]:
        rev_body_min = max(0.40, profile.min_body_ratio)
        rev_vol_min = max(1.15, profile.min_vol_ratio)
        dead_chop = (
            (snap.er_13 < 0.22 and snap.prev_er_13 < 0.25)
            or (snap.er_13 < 0.25 and snap.adx14 < 18.0)
        )
        if (
            bar.body_ratio < rev_body_min
            or snap.vol_ratio < rev_vol_min
            or dead_chop
        ):
            return None
        sweep_low = (
            snap.pdl
            if (snap.pdl > 0 and min(bar.low, ref_prev.low) < snap.pdl)
            else (dl if (dl > 0 and min(bar.low, ref_prev.low) < dl) else 0.0)
        )
        sweep_high = (
            snap.pdh
            if (snap.pdh > 0 and max(bar.high, ref_prev.high) > snap.pdh)
            else (dh if (dh > 0 and max(bar.high, ref_prev.high) > dh) else 0.0)
        )
        if (
            sweep_low > 0
            and bar.close > sweep_low
            and (snap.vwap <= 0 or bar.close > snap.vwap)
            and bar.close > bar.open
            and bar.close > ref_prev.high
        ):
            return m.Side.CE
        if (
            sweep_high > 0
            and bar.close < sweep_high
            and (snap.vwap <= 0 or bar.close < snap.vwap)
            and bar.close < bar.open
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
        dh: float,
        dl: float,
        adx_min: float,
        sweep_dh: float = 0.0,
        sweep_dl: float = 0.0,
    ) -> Optional[m.Side]:
        if setup_name.startswith("PDHL_"):
            if snap.adx14 < adx_min:
                return None
            return self._detect_pdhl(bar, ref_prev, snap)
        if setup_name.startswith("DONCHIAN_"):
            if snap.adx14 < adx_min:
                return None
            return self._detect_donchian(bar, snap, dh, dl)
        if setup_name == "EMA_PULLBACK":
            if snap.adx14 < adx_min:
                return None
            return self._detect_ema_pullback(bar, ref_prev, snap)
        if setup_name == "VWAP_RECLAIM_REV":
            return self._detect_vwap_reclaim(profile, bar, ref_prev, snap)
        if setup_name == "FAILED_BO_REV":
            return self._detect_failed_breakout(
                profile,
                bar,
                ref_prev,
                snap,
                sweep_dh if sweep_dh > 0 else dh,
                sweep_dl if sweep_dl > 0 else dl,
            )
        return None

    def _detect_all_eligible_setups(
        self,
        profile: cfg.AssetProfile,
        symbol: str,
        bar: m.Bar,
        ref_prev: m.Bar,
        snap: IndicatorSnapshot,
        dh: float,
        dl: float,
        adx_min: Optional[float] = None,
        sweep_dh: float = 0.0,
        sweep_dl: float = 0.0,
    ) -> Tuple[List[Tuple[m.Side, str]], bool, Optional[Tuple[str, str]]]:
        """Market-first setup routing: returns ALL enabled, non-symbol-blocked
        setups matching this candle in deterministic priority order so a gated
        higher-priority setup cannot suppress a valid lower-priority setup.
        """
        adx_min = float(profile.adx_min if adx_min is None else adx_min)
        tf = profile.signal_timeframe_min
        pdhl_name = f"PDHL_{tf}M"
        donchian_name = f"DONCHIAN_{tf}M"
        ordered_setups = (
            pdhl_name,
            donchian_name,
            "EMA_PULLBACK",
            "VWAP_RECLAIM_REV",
            "FAILED_BO_REV",
        )
        allowed = set(profile.allowed_setups)
        blocked_for_sym = set(
            getattr(cfg, "SYMBOL_BLOCKED_SETUPS", {}).get(symbol, ())
        )

        matches: List[Tuple[m.Side, str]] = []
        low_adx_breakout = False
        for setup_name in ordered_setups:
            if (allowed and setup_name not in allowed) or setup_name in blocked_for_sym:
                continue
            if setup_name == pdhl_name and snap.adx14 < adx_min:
                if self._detect_pdhl(bar, ref_prev, snap) is not None:
                    low_adx_breakout = True
                continue
            if setup_name == donchian_name and snap.adx14 < adx_min:
                if (dh > 0 and bar.close > dh) or (dl > 0 and bar.close < dl):
                    low_adx_breakout = True
                continue
            side = self._eval_single_setup(
                setup_name,
                profile,
                bar,
                ref_prev,
                snap,
                dh,
                dl,
                adx_min,
                sweep_dh=sweep_dh,
                sweep_dl=sweep_dl,
            )
            if side is not None:
                matches.append((side, setup_name))

        if matches:
            return matches, False, None

        if low_adx_breakout:
            return [], True, None

        # Diagnostic classification only when zero eligible setups fired
        for setup_name in ordered_setups:
            is_disabled = bool(allowed and setup_name not in allowed)
            is_sym_blocked = setup_name in blocked_for_sym
            if not (is_disabled or is_sym_blocked):
                continue
            side = self._eval_single_setup(
                setup_name,
                profile,
                bar,
                ref_prev,
                snap,
                dh,
                dl,
                adx_min,
                sweep_dh=sweep_dh,
                sweep_dl=sweep_dl,
            )
            if side is not None:
                reason = "SETUP_DISABLED" if is_disabled else "SYMBOL_SETUP_BLOCKED"
                return [], False, (reason, setup_name)
        return [], False, None

    def _detect_eligible_setup(
        self,
        profile: cfg.AssetProfile,
        symbol: str,
        bar: m.Bar,
        ref_prev: m.Bar,
        snap: IndicatorSnapshot,
        dh: float,
        dl: float,
        adx_min: Optional[float] = None,
        sweep_dh: float = 0.0,
        sweep_dl: float = 0.0,
    ) -> Tuple[Optional[m.Side], str, bool, Optional[Tuple[str, str]]]:
        matches, low_adx, disabled_match = self._detect_all_eligible_setups(
            profile,
            symbol,
            bar,
            ref_prev,
            snap,
            dh,
            dl,
            adx_min,
            sweep_dh=sweep_dh,
            sweep_dl=sweep_dl,
        )
        if matches:
            return matches[0][0], matches[0][1], False, None
        return None, "", low_adx, disabled_match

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
        self._maybe_spawn_ghost(
            "COUNTER_NIFTY_WEAK_RS", profile_key, symbol, side, bar, snap, now
        )
        detail = (
            f"side=CE rs={rs_val:+.2f}%<{cfg.NSE_RS_MIN_DIFF_PCT:.2f}%"
            if weak_ce
            else f"side=PE rs={rs_val:+.2f}%>-{cfg.NSE_RS_MIN_DIFF_PCT:.2f}%"
        )
        return self._emit(
            m.DecisionEvent(
                now,
                lane,
                symbol,
                bar.ts,
                m.DecisionStatus.NO_SIGNAL,
                "COUNTER_NIFTY_WEAK_RS",
                detail=detail,
            )
        )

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
    ) -> Optional[m.DecisionEvent]:
        if profile.exchange == "NSE_FO" and setup_reason not in (
            "VWAP_RECLAIM_REV",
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
            )
            if rs_ev is not None:
                return rs_ev
        if bar.body_ratio < profile.min_body_ratio:
            return self._emit(
                m.DecisionEvent(
                    now,
                    lane,
                    symbol,
                    bar.ts,
                    m.DecisionStatus.NO_SIGNAL,
                    "WEAK_BODY",
                    detail=f"body={bar.body_ratio:.2f}<{profile.min_body_ratio:.2f}",
                )
            )
        if snap.vol_ratio < profile.min_vol_ratio:
            self._maybe_spawn_ghost(
                "LOW_VOL", profile_key, symbol, side, bar, snap, now
            )
            return self._emit(
                m.DecisionEvent(
                    now,
                    lane,
                    symbol,
                    bar.ts,
                    m.DecisionStatus.NO_SIGNAL,
                    "LOW_VOL",
                    detail=f"vol={snap.vol_ratio:.2f}<{profile.min_vol_ratio:.2f}",
                )
            )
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
        profile = cfg.PROFILES[profile_key]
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
        dh, dl = self.md.donchian_levels(
            underlying_key,
            profile.signal_timeframe_min,
            profile.breakout_lookback,
            include_latest=False,
        )
        sweep_dh, sweep_dl = self.md.donchian_levels(
            underlying_key,
            profile.signal_timeframe_min,
            profile.breakout_lookback,
            skip_latest=2,
        )
        matches, low_adx_breakout, disabled_match = (
            self._detect_all_eligible_setups(
                profile,
                symbol,
                bar,
                ref_prev,
                snap,
                dh,
                dl,
                eff_adx_min,
                sweep_dh=sweep_dh,
                sweep_dl=sweep_dl,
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
            )
            if post_ev is not None:
                if first_reject_ev is None:
                    first_reject_ev = post_ev
                continue

            drift_ev, cand_drift = self._check_pre_entry_drift(
                profile_key,
                lane,
                symbol,
                cand_side,
                bar,
                ref_prev,
                snap,
                cand_tags,
                now,
            )
            if drift_ev is not None:
                if first_reject_ev is None:
                    first_reject_ev = drift_ev
                continue

            side = cand_side
            setup_reason = cand_setup
            shadow_tags = cand_tags
            u_drift_5m_atr = cand_drift
            break

        if side is None:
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

    def _should_emit_reject(
        self, sig_id: str, reason_code: str, dedupe_rejects: bool
    ) -> bool:
        if not dedupe_rejects:
            return True
        key = (sig_id, reason_code)
        if key in self._seen_intrabar_rejects:
            return False
        if len(self._seen_intrabar_rejects) > 2000:
            self._seen_intrabar_rejects.clear()
        self._seen_intrabar_rejects.add(key)
        return True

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
        profile = cfg.PROFILES[profile_key]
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
        opt_max_age = (
            max(float(cfg.MAX_FEED_AGE_SEC), 30.0)
            if has_live_two_way_book
            else float(cfg.MAX_FEED_AGE_SEC)
        )
        if not q.is_fresh(now, opt_max_age):
            return "OPT_QUOTE_STALE", False
        if q.ltt_ms > 0:
            max_trade_age = float(getattr(profile, "max_opt_ltt_age_sec", 20.0))
            if (now - q.trade_ts).total_seconds() > max_trade_age:
                return "OPT_QUOTE_STALE", False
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
        if q.top5_ask_qty < profile.min_depth_lots_mult * qty_mult:
            return "THIN_BOOK", False
        if q.vtt < profile.min_day_vol_lots * qty_mult:
            return "LOW_OPT_DAY_VOL", False
        if q.delta is not None and not (
            profile.delta_bounds[0] <= abs(q.delta) <= profile.delta_bounds[1]
        ):
            return "DELTA_OUT_OF_BOUNDS", False
        return self._check_candidate_flow_and_demand(
            cand, q, profile, profile_key, bar, cand_tags, now=now
        )

    def _check_pre_entry_drift(
        self,
        profile_key: str,
        lane: m.Lane,
        symbol: str,
        side: m.Side,
        bar: m.Bar,
        ref_prev: m.Bar,
        snap: IndicatorSnapshot,
        shadow_tags: List[str],
        now: datetime,
    ) -> Tuple[Optional[m.DecisionEvent], float]:
        signed_drift_pts = (
            (bar.close - ref_prev.close)
            if side == m.Side.CE
            else (ref_prev.close - bar.close)
        )
        u_drift_5m_atr = (
            round(signed_drift_pts / snap.atr14, 4) if snap.atr14 > 0 else 0.0
        )
        min_drift_atr = float(cfg.MIN_PRE_ENTRY_DRIFT_5M_ATR)
        if self._apply_filter(
            "LOW_PRE_ENTRY_DRIFT",
            profile_key,
            u_drift_5m_atr < min_drift_atr,
            shadow_tags,
        ):
            self._maybe_spawn_ghost(
                "LOW_PRE_ENTRY_DRIFT", profile_key, symbol, side, bar, snap, now
            )
            return (
                self._emit(
                    m.DecisionEvent(
                        now,
                        lane,
                        symbol,
                        bar.ts,
                        m.DecisionStatus.REJECTED_ELIGIBILITY,
                        "LOW_PRE_ENTRY_DRIFT",
                        detail=f"u_drift_5m_atr={u_drift_5m_atr:.2f}<{min_drift_atr:.2f}",
                        shadow_tags=tuple(shadow_tags),
                    )
                ),
                u_drift_5m_atr,
            )
        return None, u_drift_5m_atr

    def _check_candidate_flow_and_demand(
        self,
        cand: m.Contract,
        q: m.Quote,
        profile: cfg.AssetProfile,
        profile_key: str,
        bar: m.Bar,
        cand_tags: List[str],
        now: Optional[datetime] = None,
    ) -> Tuple[Optional[str], bool]:
        del bar
        flow = analyze_orderbook(q, evap_ratio=profile.evaporating_bid_ratio)
        if flow.has_depth and self._apply_filter(
            "EVAPORATING_BID", profile_key, flow.is_evaporating_bid, cand_tags
        ):
            return "EVAPORATING_BID", True
        opt_ms = self.md.microstructure(cand.instrument_key, now=now)
        active_buyer_flow = (
            opt_ms.ofi_ready
            and opt_ms.ofi_z > 0.0
            and opt_ms.tape_delta_60s > 0.0
        )
        if (
            q.atp > 0
            and q.ltp > 0
            and not active_buyer_flow
            and self._apply_filter(
                "OPT_BELOW_ATP", profile_key, q.ltp < q.atp * 0.98, cand_tags
            )
        ):
            return "OPT_BELOW_ATP", True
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
        atr14: float = 0.0,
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
        for idx, cand in enumerate(candidates):
            cand_tags = list(shadow_tags)
            q = self.md.latest_quote(cand.instrument_key)
            reason, ghostable = self._check_candidate_liquidity(
                cand, q, profile, profile_key, bar, now, cand_tags
            )
            if reason is not None or q is None:
                last_g7_reason = reason or "NO_QUOTE"
                if ghostable and q is not None:
                    last_g7_blocked = (last_g7_reason, cand, q)
                continue
            qty_mult = 1 if profile.exchange == "MCX_FO" else max(1, cand.lot_size)
            depth_lots = q.top5_ask_qty / float(qty_mult)
            score = -25.0 * float(q.rel_spread) + 0.25 * math.log1p(max(0.0, depth_lots))
            if q.delta is not None:
                d = abs(float(q.delta))
                score -= 2.0 * abs(d - 0.55)
                if d < 0.35:
                    score -= 1.5
            if atr14 > 0 and profile.max_trade_risk_rs > 0:
                d_est = abs(float(q.delta)) if q.delta is not None else (0.52 if idx == 0 else 0.64)
                est_r_pts = compute_opt_risk_pts(
                    profile, cand.tick_size, q.ask, d_est, profile.sl_atr_mult * atr14
                )
                if est_r_pts * cand.lot_size > profile.max_trade_risk_rs:
                    score -= 100.0
            passing.append((score, -idx, cand, q, cand_tags))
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
        dedupe_rejects: bool = False,
        underlying_key: str = "",
        fut_key: Optional[str] = None,
        u_drift_5m_atr: Optional[float] = None,
        defer_commit: bool = False,
    ) -> Tuple[Optional[m.DecisionEvent], Optional[m.Signal], Optional[m.RiskVerdict]]:
        profile = cfg.PROFILES[profile_key]
        lane = m.Lane(profile.lane)
        expiry = self.resolver.nearest_valid_expiry(
            symbol, profile.min_dte_trading_days, now.date()
        )
        if expiry is None:
            if not self._should_emit_reject(sig_id, "DTE_CUTOFF", dedupe_rejects):
                return None, None, None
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
        candidates = [c for c in (atm, itm1) if c is not None]
        if not candidates:
            if not self._should_emit_reject(sig_id, "NO_CONTRACT", dedupe_rejects):
                return None, None, None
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

        (
            chosen_contract,
            chosen_quote,
            chosen_shadow_tags,
            last_g7_reason,
            last_g7_blocked,
        ) = self._select_candidate_contract(
            candidates, profile, profile_key, bar, now, shadow_tags, atr14=snap.atr14
        )
        if chosen_contract is None or chosen_quote is None:
            if not self._should_emit_reject(sig_id, last_g7_reason, dedupe_rejects):
                return None, None, None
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

        delta_fb = 0.52 if chosen_contract == atm else 0.64
        delta_used = (
            abs(chosen_quote.delta)
            if chosen_quote.delta is not None
            else delta_fb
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
        if risk_clamp_mode == "FLOOR" and delta_used > 0:
            u_sl_dist = max(u_sl_dist, opt_risk_pts / max(0.25, delta_used))
            u_sl = (
                (bar.close - u_sl_dist)
                if side == m.Side.CE
                else (bar.close + u_sl_dist)
            )
        elif risk_clamp_mode == "CAP" and delta_used > 0:
            u_sl_dist = min(u_sl_dist, opt_risk_pts / max(0.25, delta_used))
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
        entry_telemetry["u_drift_5m_atr"] = u_drift_5m_atr
        entry_telemetry["structural_risk_pts"] = structural_risk_pts
        entry_telemetry["opt_risk_pts"] = opt_risk_pts
        entry_telemetry["risk_clamp_mode"] = risk_clamp_mode
        entry_telemetry["structural_1r_inr"] = round(
            structural_risk_pts * chosen_contract.lot_size, 2
        )

        max_vwap_atr = float(cfg.MAX_ENTRY_VWAP_DIST_ATR)
        max_range_pos = float(cfg.MAX_ENTRY_DAY_RANGE_POS)
        max_opt_drift_r = float(cfg.MAX_ENTRY_OPT_DRIFT_5M_R)
        u_vwap_dist = entry_telemetry.get("u_vwap_dist_atr")
        u_range_pos = entry_telemetry.get("u_day_range_pos")
        opt_drift_r = entry_telemetry.get("opt_drift_5m_r")
        entry_telemetry["opt_history_ready_5m"] = opt_drift_r is not None
        vwap_extended = (
            u_vwap_dist is not None and float(u_vwap_dist) >= max_vwap_atr
        )
        drift_extreme = (
            (opt_drift_r is not None and float(opt_drift_r) >= max_opt_drift_r)
            or (
                opt_drift_r is None
                and u_drift_5m_atr is not None
                and float(u_drift_5m_atr) >= 1.0 * profile.sl_atr_mult
            )
        )
        side_range_pos = (
            (float(u_range_pos) if side == m.Side.CE else (1.0 - float(u_range_pos)))
            if u_range_pos is not None
            else None
        )
        slow_grind_extreme = (
            side_range_pos is not None
            and side_range_pos >= 0.90
            and u_vwap_dist is not None
            and (
                float(u_vwap_dist) >= 3.2
                or (
                    float(u_vwap_dist) >= 2.5
                    and (opt_drift_r is None or float(opt_drift_r) >= 0.35)
                )
            )
        )
        range_extreme = bool(
            slow_grind_extreme
            or (
                side_range_pos is not None
                and drift_extreme
                and side_range_pos >= max_range_pos
            )
        )
        if self._apply_filter(
            "EXHAUSTION_EXTENDED",
            profile_key,
            bool(vwap_extended or range_extreme),
            chosen_shadow_tags,
        ):
            if not self._should_emit_reject(
                sig_id, "EXHAUSTION_EXTENDED", dedupe_rejects
            ):
                return None, None, None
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
                fallback_delta=delta_fb,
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
        opt_iv_delta_5m = entry_telemetry.get("opt_iv_delta_5m")
        iv_abs_spike_ok = (
            opt_iv_delta_5m is not None and float(opt_iv_delta_5m) >= 0.50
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
            if not self._should_emit_reject(
                sig_id, "IV_SPIKE_PRE5M", dedupe_rejects
            ):
                return None, None, None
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
                fallback_delta=delta_fb,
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
            dedupe_rejects,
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
        dedupe_rejects: bool,
        defer_commit: bool = False,
    ) -> Tuple[Optional[m.DecisionEvent], Optional[m.Signal], Optional[m.RiskVerdict]]:
        buy_chg = compute_order_charges(
            profile.exchange, "BUY", chosen_contract.lot_size, chosen_quote.ask
        )["total"]
        sell_chg = compute_order_charges(
            profile.exchange, "SELL", chosen_contract.lot_size, chosen_quote.ask
        )["total"]
        verdict = self.risk.evaluate(
            sig, profile, open_positions, buy_chg + sell_chg, now
        )
        if not verdict.approved:
            if not self._should_emit_reject(
                sig_id, verdict.reason_code, dedupe_rejects
            ):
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

        if (
            sig.opt_risk_pts > 0
            and chosen_quote.abs_spread > 0
            and (chosen_quote.abs_spread / sig.opt_risk_pts) > 0.35
        ):
            if not self._should_emit_reject(
                sig_id, "FRICTION_SPREAD_HIGH", dedupe_rejects
            ):
                return None, None, verdict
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
                            f"spread={chosen_quote.abs_spread:.2f} > 35% of "
                            f"1R={sig.opt_risk_pts:.2f}"
                        ),
                        signal_id=sig_id,
                        shadow_tags=tuple(chosen_shadow_tags),
                    )
                ),
                None,
                verdict,
            )
        total_1r_inr = sig.opt_risk_pts * verdict.lots * chosen_contract.lot_size
        spread_frac = (
            (chosen_quote.abs_spread / sig.opt_risk_pts)
            if (sig.opt_risk_pts > 0 and chosen_quote.abs_spread > 0)
            else 0.0
        )
        fee_frac = (verdict.est_charges_rs / total_1r_inr) if total_1r_inr > 0 else 0.0
        if fee_frac > 0.20:
            if not self._should_emit_reject(
                sig_id, "FRICTION_FEE_HIGH", dedupe_rejects
            ):
                return None, None, verdict
            return (
                self._emit(
                    m.DecisionEvent(
                        now,
                        lane,
                        symbol,
                        bar.ts,
                        m.DecisionStatus.REJECTED_RISK,
                        "FRICTION_FEE_HIGH",
                        detail=(
                            f"charges={verdict.est_charges_rs:.2f} > 20% of "
                            f"1R={total_1r_inr:.2f}"
                        ),
                        signal_id=sig_id,
                        shadow_tags=tuple(chosen_shadow_tags),
                    )
                ),
                None,
                verdict,
            )
        if (spread_frac + fee_frac) > 0.42:
            if not self._should_emit_reject(
                sig_id, "FRICTION_TOTAL_HIGH", dedupe_rejects
            ):
                return None, None, verdict
            return (
                self._emit(
                    m.DecisionEvent(
                        now,
                        lane,
                        symbol,
                        bar.ts,
                        m.DecisionStatus.REJECTED_RISK,
                        "FRICTION_TOTAL_HIGH",
                        detail=(
                            f"spread+fee={(spread_frac + fee_frac) * 100.0:.1f}% > 42% of "
                            f"1R (sprd={spread_frac * 100.0:.1f}%, fee={fee_frac * 100.0:.1f}%)"
                        ),
                        signal_id=sig_id,
                        shadow_tags=tuple(chosen_shadow_tags),
                    )
                ),
                None,
                verdict,
            )

        live_q = self.md.latest_quote(chosen_contract.instrument_key)
        max_chase_px = sig.signal_ask + cfg.MAX_CHASE_TICKS * chosen_contract.tick_size
        price_ran_away = live_q is None or live_q.ask > max_chase_px
        if not price_ran_away and live_q is not None and live_q.ask_depth:
            def _vwap_ok(cand_lots: int) -> bool:
                vwap = book_price(
                    live_q, chosen_contract, m.OrderSide.BUY, cand_lots
                )
                if vwap is None or vwap > max_chase_px:
                    return False
                if (
                    live_q.bid > 0
                    and sig.opt_risk_pts > 0
                    and (vwap - live_q.bid) > 0.40 * sig.opt_risk_pts
                ):
                    return False
                return True

            if not _vwap_ok(verdict.lots):
                downsized_verdict: Optional[m.RiskVerdict] = None
                for cand_lots in range(verdict.lots - 1, 0, -1):
                    if not _vwap_ok(cand_lots):
                        continue
                    cand_units = cand_lots * chosen_contract.lot_size
                    cand_1r = sig.opt_risk_pts * cand_units
                    if cand_1r < profile.min_trade_risk_rs or cand_1r <= 0:
                        continue
                    cand_buy_chg = compute_order_charges(
                        profile.exchange, "BUY", cand_units, chosen_quote.ask
                    )["total"]
                    cand_sell_chg = compute_order_charges(
                        profile.exchange, "SELL", cand_units, chosen_quote.ask
                    )["total"]
                    cand_chg = round(cand_buy_chg + cand_sell_chg, 2)
                    cand_fee_frac = cand_chg / cand_1r
                    if cand_fee_frac > 0.20 or (spread_frac + cand_fee_frac) > 0.42:
                        continue
                    slip_pts = (
                        profile.entry_slip_ticks + profile.exit_slip_ticks
                    ) * chosen_contract.tick_size
                    cand_max_risk = round(
                        (sig.opt_risk_pts + slip_pts) * cand_units + cand_chg, 2
                    )
                    downsized_verdict = m.RiskVerdict(
                        approved=True,
                        reason_code=verdict.reason_code,
                        lots=cand_lots,
                        est_risk_rs=cand_max_risk,
                        est_charges_rs=cand_chg,
                    )
                    break
                if downsized_verdict is not None:
                    verdict = downsized_verdict
                else:
                    price_ran_away = True
        if price_ran_away:
            if not self._should_emit_reject(sig_id, "PRICE_RAN_AWAY", dedupe_rejects):
                return None, None, verdict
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

    def arm_from_closed_bar(
        self,
        profile_key: str,
        symbol: str,
        underlying_key: str,
        bar: m.Bar,
        now: datetime,
        ws_connected: bool,
        last_tick_ts: Optional[datetime],
        *,
        feed_paused: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Stage 1 of Two-Stage ARMED -> FIRING intrabar trigger.
        Arms on a closed pullback/coil 5m bar that is trend-aligned and non-extended,
        setting an exact live underlying trigger level for immediate intrabar firing.
        """
        self._armed_setups.pop(underlying_key, None)
        if not bool(getattr(cfg, "ARMED_INTRABAR_ENABLED", True)):
            return None
        profile = cfg.PROFILES[profile_key]
        lane = m.Lane(profile.lane)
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
        if elig_ev is not None or snap is None or snap.atr14 <= 0 or snap.vwap <= 0:
            return None

        tf = profile.signal_timeframe_min
        allowed = set(profile.allowed_setups)
        blocked_for_sym = set(
            getattr(cfg, "SYMBOL_BLOCKED_SETUPS", {}).get(symbol, ())
        )
        eff_adx_min = self._effective_adx_min(profile, now)
        max_vwap_atr = float(cfg.ARMED_INTRABAR_MAX_VWAP_ATR)
        min_break_atr = float(cfg.ARMED_INTRABAR_MIN_BREAK_ATR)
        break_buf = min_break_atr * snap.atr14

        armed_side: Optional[m.Side] = None
        armed_setup = ""
        trigger_px = 0.0

        pdhl_name = f"PDHL_{tf}M"
        if (
            (not allowed or pdhl_name in allowed)
            and pdhl_name not in blocked_for_sym
            and snap.adx14 >= eff_adx_min
        ):
            if (
                snap.pdh > 0
                and snap.ema_fast > snap.ema_slow
                and bar.close <= snap.pdh
                and (snap.pdh - bar.close) <= 0.60 * snap.atr14
                and bar.close >= snap.vwap
                and ((snap.pdh - snap.vwap) / snap.atr14) <= max_vwap_atr
            ):
                armed_side = m.Side.CE
                armed_setup = "INTRABAR_PDHL"
                trigger_px = snap.pdh + break_buf
            elif (
                snap.pdl > 0
                and snap.ema_fast < snap.ema_slow
                and bar.close >= snap.pdl
                and (bar.close - snap.pdl) <= 0.60 * snap.atr14
                and bar.close <= snap.vwap
                and ((snap.vwap - snap.pdl) / snap.atr14) <= max_vwap_atr
            ):
                armed_side = m.Side.PE
                armed_setup = "INTRABAR_PDHL"
                trigger_px = snap.pdl - break_buf

        if (
            armed_side is None
            and (not allowed or "EMA_PULLBACK" in allowed)
            and "EMA_PULLBACK" not in blocked_for_sym
            and snap.adx14 >= eff_adx_min
            and bar.bar_range <= 1.8 * snap.atr14
        ):
            if (
                snap.ema_fast > snap.ema_slow
                and bar.low <= max(snap.ema_fast, snap.vwap) + 0.15 * snap.atr14
                and bar.close >= snap.vwap
                and (bar.high + break_buf) > max(snap.ema_fast, snap.vwap)
                and ((bar.high - snap.vwap) / snap.atr14) <= max_vwap_atr
            ):
                armed_side = m.Side.CE
                armed_setup = "INTRABAR_EMA_PB"
                trigger_px = bar.high + break_buf
            elif (
                snap.ema_fast < snap.ema_slow
                and bar.high >= min(snap.ema_fast, snap.vwap) - 0.15 * snap.atr14
                and bar.close <= snap.vwap
                and (bar.low - break_buf) < min(snap.ema_fast, snap.vwap)
                and ((snap.vwap - bar.low) / snap.atr14) <= max_vwap_atr
            ):
                armed_side = m.Side.PE
                armed_setup = "INTRABAR_EMA_PB"
                trigger_px = bar.low - break_buf

        donchian_name = f"DONCHIAN_{tf}M"
        if (
            armed_side is None
            and (not allowed or donchian_name in allowed)
            and donchian_name not in blocked_for_sym
            and snap.adx14 >= eff_adx_min
        ):
            dh, dl = self.md.donchian_levels(
                underlying_key, tf, profile.breakout_lookback, include_latest=False
            )
            if (
                snap.ema_fast > snap.ema_slow
                and dh > 0
                and bar.close >= snap.vwap
                and dh > snap.vwap
                and bar.close <= dh
                and (dh - bar.close) <= 0.60 * snap.atr14
                and ((dh - snap.vwap) / snap.atr14) <= max_vwap_atr
            ):
                armed_side = m.Side.CE
                armed_setup = "INTRABAR_DONCHIAN"
                trigger_px = dh + break_buf
            elif (
                snap.ema_fast < snap.ema_slow
                and dl > 0
                and bar.close <= snap.vwap
                and dl < snap.vwap
                and bar.close >= dl
                and (bar.close - dl) <= 0.60 * snap.atr14
                and ((snap.vwap - dl) / snap.atr14) <= max_vwap_atr
            ):
                armed_side = m.Side.PE
                armed_setup = "INTRABAR_DONCHIAN"
                trigger_px = dl - break_buf

        if armed_side is None or trigger_px <= 0:
            return None
        armed = {
            "profile_key": profile_key,
            "symbol": symbol,
            "underlying_key": underlying_key,
            "side": armed_side,
            "setup_reason": armed_setup,
            "trigger_px": round(trigger_px, 4),
            "bar_ts": bar.ts,
            "expires_ts": bar.ts + timedelta(minutes=2 * tf),
            "atr14": snap.atr14,
            "ref_close": bar.close,
            "snap": snap,
        }
        self._armed_setups[underlying_key] = armed
        return armed

    def evaluate_armed_intrabar_trigger(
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
        fut_key: Optional[str] = None,
        defer_commit: bool = False,
    ) -> Tuple[Optional[m.DecisionEvent], Optional[m.Signal], Optional[m.RiskVerdict]]:
        """Stage 2 of Two-Stage ARMED -> FIRING intrabar trigger.
        Fires immediately on live underlying ticks breaking the armed level with
        active traded volume and non-negative 60s underlying tape delta.
        """
        if not bool(getattr(cfg, "ARMED_INTRABAR_ENABLED", True)):
            return None, None, None
        armed = self._armed_setups.get(underlying_key)
        if armed is None:
            return None, None, None
        if now >= armed["expires_ts"]:
            self._armed_setups.pop(underlying_key, None)
            return None, None, None
        if (
            feed_paused
            or not ws_connected
            or quote.ltp <= 0
            or not quote.is_fresh(now, cfg.MAX_FEED_AGE_SEC)
        ):
            return None, None, None
        feed_age = (now - last_tick_ts).total_seconds() if last_tick_ts else 999.0
        if feed_age > cfg.MAX_FEED_AGE_SEC:
            return None, None, None

        profile = cfg.PROFILES[profile_key]
        lane = m.Lane(profile.lane)
        hm = clock.hhmm(now)
        entry_start, entry_end = clock.effective_entry_window(profile, now)
        if hm < entry_start or hm > entry_end:
            return None, None, None

        side: m.Side = armed["side"]
        trigger_px = float(armed["trigger_px"])
        if side == m.Side.CE and quote.ltp < trigger_px:
            return None, None, None
        if side == m.Side.PE and quote.ltp > trigger_px:
            return None, None, None

        u_ms = self.md.microstructure(underlying_key, now=now)
        trade_age_sec = (
            (now - quote.trade_ts).total_seconds() if quote.ltt_ms > 0 else 0.0
        )
        fresh_ltt_trade = quote.ltq > 0 and (quote.ltt_ms == 0 or trade_age_sec <= 5.0)
        if u_ms.ticks_seen >= 2:
            has_trade_activity = fresh_ltt_trade and (
                u_ms.last_trade_qty > 0 or u_ms.tape_delta_15s != 0.0
            )
        else:
            has_trade_activity = fresh_ltt_trade
        if not has_trade_activity:
            return None, None, None

        if u_ms.ticks_seen >= 2:
            # Allow early coil ignition when 15s tape or OFI confirms breakout direction;
            # only block when both short-window (15s) and 60s tape oppose the breakout.
            if side == m.Side.CE:
                short_ok = u_ms.tape_delta_15s > 0.0 or (
                    u_ms.ofi_ready and u_ms.ofi_z >= 0.5
                )
                if not short_ok and u_ms.tape_delta_60s < 0.0:
                    return None, None, None
                if u_ms.ofi_ready and u_ms.ofi_z <= -1.0:
                    return None, None, None
            else:
                short_ok = u_ms.tape_delta_15s < 0.0 or (
                    u_ms.ofi_ready and u_ms.ofi_z <= -0.5
                )
                if not short_ok and u_ms.tape_delta_60s > 0.0:
                    return None, None, None
                if u_ms.ofi_ready and u_ms.ofi_z >= 1.0:
                    return None, None, None

        tf = max(1, profile.signal_timeframe_min)
        bucket_ts = now.replace(
            minute=(now.minute // tf) * tf, second=0, microsecond=0
        )
        ref_close = float(armed["ref_close"])
        synth_bar = m.Bar(
            instrument_key=underlying_key,
            timeframe_min=tf,
            ts=bucket_ts,
            open=ref_close,
            high=max(ref_close, quote.ltp),
            low=min(ref_close, quote.ltp),
            close=quote.ltp,
            volume=0.0,
        )
        if self._check_event_blackouts(profile, lane, symbol, synth_bar, now) is not None:
            self._armed_setups.pop(underlying_key, None)
            return None, None, None

        live_snap = self.md.snapshot(underlying_key, tf, closed=False)
        snap: IndicatorSnapshot = (
            live_snap
            if (live_snap is not None and live_snap.atr14 > 0 and live_snap.vwap > 0)
            else armed["snap"]
        )
        if snap.vwap > 0:
            if side == m.Side.CE and quote.ltp <= snap.vwap:
                return None, None, None
            if side == m.Side.PE and quote.ltp >= snap.vwap:
                return None, None, None
        intrabar_shadow_tags: List[str] = []
        if profile.exchange == "NSE_FO":
            rs_ev = self._check_nse_relative_strength(
                profile_key,
                lane,
                symbol,
                underlying_key,
                side,
                synth_bar,
                snap,
                now,
                shadow_tags=intrabar_shadow_tags,
            )
            if rs_ev is not None:
                self._armed_setups.pop(underlying_key, None)
                return rs_ev, None, None

        ref_prev_bar = m.Bar(
            instrument_key=underlying_key,
            timeframe_min=tf,
            ts=armed["bar_ts"],
            open=ref_close,
            high=ref_close,
            low=ref_close,
            close=ref_close,
            volume=0.0,
        )
        drift_ev, u_drift_5m_atr = self._check_pre_entry_drift(
            profile_key,
            lane,
            symbol,
            side,
            synth_bar,
            ref_prev_bar,
            snap,
            intrabar_shadow_tags,
            now,
        )
        if drift_ev is not None:
            self._armed_setups.pop(underlying_key, None)
            return drift_ev, None, None

        sig_id = f"{lane.value}:{symbol}:{side.value}:{bucket_ts.isoformat()}"
        if sig_id in self._seen_keys:
            self._armed_setups.pop(underlying_key, None)
            return None, None, None
        ev, sig, verdict = self._finalize_entry(
            profile_key,
            symbol,
            side,
            synth_bar,
            snap,
            str(armed["setup_reason"]),
            sig_id,
            intrabar_shadow_tags,
            open_positions,
            now,
            dedupe_rejects=True,
            underlying_key=underlying_key,
            fut_key=fut_key,
            u_drift_5m_atr=u_drift_5m_atr,
            defer_commit=defer_commit,
        )
        if (sig is not None and not defer_commit) or (
            ev is not None
            and ev.reason_code
            in ("EXHAUSTION_EXTENDED", "IV_SPIKE_PRE5M", "DTE_CUTOFF", "NO_CONTRACT")
        ):
            self._armed_setups.pop(underlying_key, None)
        return ev, sig, verdict
