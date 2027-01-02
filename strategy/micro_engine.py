"""V5.1 Dual-Cartridge Microstructure Signal Engine (Frozen Parallel Shadow).

Pure price/liquidity-structure + live multi-window option-book coherence engine:
- ZERO VWAP, EMA, ADX, or ER13 in any entry decision gate.
- Runs both `MICRO_LEVEL_IGNITION` and `MICRO_SWEEP_REVERSAL` across all 10 symbols
  so Phase 3 evaluates both cartridges unbiased out-of-sample.
- Uses strictly WS-only option Greeks (`quote.delta`) — ZERO REST API calls on the
  2s tick loop — and ranks [ATM, ITM-1, OTM-1] with dimensionless
  `core.pricing.score_strike_candidate()`.
- Stamps read-only baseline context telemetry (`ctx_er_13`, `ctx_adx14`,
  `ctx_vwap_dist_atr`) for offline comparison only.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime
from typing import Any

from core import clock
from core import config as cfg
from core import models as m
from core.pricing import (
    compute_opt_risk_pts,
    compute_order_charges,
    effective_quote_max_age,
    score_strike_candidate,
)
from feed.instrument_resolver import InstrumentResolver
from feed.market_data import IndicatorSnapshot, MarketDataStore, MicrostructureSnapshot

log = logging.getLogger("expansion.micro_engine")

_SWEEP_LEVEL_KEYS = frozenset(
    {"PDH", "PDL", "SWING_30M_HI", "SWING_30M_LO", "SESS_HI", "SESS_LO", "PRE_US_HI", "PRE_US_LO"}
)


class MicroEngine:
    """Evaluates live underlying ticks against Horizon-1 structure & Horizon-2 option flow."""

    def __init__(
        self,
        md: MarketDataStore,
        resolver: InstrumentResolver,
        *,
        shadow_lab: Any | None = None,
    ) -> None:
        self.md = md
        self.resolver = resolver
        self.shadow_lab = shadow_lab
        self._day_iso: str = ""
        self._last_eval_ts: dict[str, float] = {}
        self._break_hold: dict[tuple[str, str, str], tuple[float, int]] = {}
        self._sweep_state: dict[tuple[str, str, str], float] = {}
        self._seen_keys: set[tuple[str, str, str, str, str, str]] = set()

    def _roll_day(self, day_iso: str) -> None:
        if self._day_iso == day_iso:
            return
        self._day_iso = day_iso
        self._last_eval_ts.clear()
        self._break_hold.clear()
        self._sweep_state.clear()
        self._seen_keys.clear()

    def _in_micro_window(
        self,
        symbol: str,
        profile: cfg.AssetProfile,
        mp: cfg.MicroSymbolProfile,
        now: datetime,
    ) -> bool:
        if getattr(self.resolver, "is_bod_stale", lambda: False)():
            return False
        is_hol = (
            self.resolver.is_exchange_holiday(now.date(), profile.exchange)
            if hasattr(self.resolver, "is_exchange_holiday")
            else False
        )
        ex_open = clock.is_exchange_market_open(
            profile.exchange,
            now,
            is_holiday=is_hol,
            session_window=(
                self.resolver.session_window_for(now.date(), profile.exchange)
                if hasattr(self.resolver, "session_window_for")
                else None
            ),
        )
        if not ex_open:
            return False
        hm = clock.hhmm(now)
        if not (int(mp.entry_start_hhmm) <= hm <= int(mp.entry_end_hhmm)):
            return False
        if profile.exchange == "MCX_FO" and clock.is_eia_blackout(symbol, now):
            return False
        if profile.exchange == "NSE_FO":
            if hasattr(self.resolver, "is_in_fo_ban") and self.resolver.is_in_fo_ban(symbol):
                return False
            if (
                hasattr(self.resolver, "is_in_earnings_blackout")
                and self.resolver.is_in_earnings_blackout(symbol, now.date())
            ):
                return False
        return True

    def _horizon1_levels(
        self,
        underlying_key: str,
        profile: cfg.AssetProfile,
        snap: IndicatorSnapshot,
        now: datetime,
    ) -> list[tuple[str, m.Side, float]]:
        """Returns pure structural (level_key, break_side, level_px) tuples.

        Resistance levels pair with CE on break (PE on sweep-reversal);
        support levels pair with PE on break (CE on sweep-reversal).
        """
        levels: list[tuple[str, m.Side, float]] = []
        if snap.pdh > 0:
            levels.append(("PDH", m.Side.CE, float(snap.pdh)))
        if snap.pdl > 0:
            levels.append(("PDL", m.Side.PE, float(snap.pdl)))

        s_hi, s_lo = self.md.session_high_low(underlying_key, tf_min=5)
        if s_hi > 0:
            levels.append(("SESS_HI", m.Side.CE, float(s_hi)))
        if s_lo > 0:
            levels.append(("SESS_LO", m.Side.PE, float(s_lo)))

        r15_hi, r15_lo, _ = self.md.recent_bars_stats(
            underlying_key, 5, lookback=3, skip_latest=0
        )
        if r15_hi > 0:
            levels.append(("SWING_15M_HI", m.Side.CE, float(r15_hi)))
        if r15_lo > 0:
            levels.append(("SWING_15M_LO", m.Side.PE, float(r15_lo)))

        r30_hi, r30_lo, _ = self.md.recent_bars_stats(
            underlying_key, 5, lookback=6, skip_latest=0
        )
        if r30_hi > 0:
            levels.append(("SWING_30M_HI", m.Side.CE, float(r30_hi)))
        if r30_lo > 0:
            levels.append(("SWING_30M_LO", m.Side.PE, float(r30_lo)))

        if profile.exchange == "MCX_FO":
            us_open_hm = (
                int(getattr(cfg, "MCX_ASIA_RANGE_END_HHMM_SUMMER", 1700))
                if clock.is_us_dst(now)
                else int(getattr(cfg, "MCX_ASIA_RANGE_END_HHMM_WINTER", 1730))
            )
            pre_hi, pre_lo, _cnt = self.md.session_time_range(
                underlying_key, 5, now.date(), 900, us_open_hm, min_bars=6
            )
            if pre_hi > 0:
                levels.append(("PRE_US_HI", m.Side.CE, float(pre_hi)))
            if pre_lo > 0:
                levels.append(("PRE_US_LO", m.Side.PE, float(pre_lo)))

        return levels

    def _update_level_triggers(
        self,
        symbol: str,
        u_ltp: float,
        atr14: float,
        levels: list[tuple[str, m.Side, float]],
        mp: cfg.MicroSymbolProfile,
        now_ts: float,
    ) -> list[tuple[str, m.Side, str, float]]:
        """Updates break+hold and sweep+reclaim state machines; returns triggered tuples
        `(setup_name, side, level_key, level_px)`.
        """
        eff_atr = atr14 if atr14 > 0.0 else (0.005 * u_ltp)
        break_buf = max(0.05, float(mp.break_buf_atr_frac) * eff_atr)
        max_break_exc = float(mp.max_break_exc_atr) * eff_atr
        sweep_min_exc = max(0.05, float(mp.sweep_min_exc_atr) * eff_atr)
        sweep_max_exc = float(mp.sweep_max_exc_atr) * eff_atr
        reclaim_buf = max(0.02, float(mp.sweep_reclaim_buf_atr) * eff_atr)

        triggers: list[tuple[str, m.Side, str, float]] = []
        allowed = set(mp.allowed_micro_setups)

        for lvl_key, break_side, lvl_px in levels:
            # --- Cartridge 1: MICRO_LEVEL_IGNITION (break & hold) ---
            if "MICRO_LEVEL_IGNITION" in allowed:
                exc = (u_ltp - lvl_px) if break_side == m.Side.CE else (lvl_px - u_ltp)
                b_state_key = (symbol, break_side.value, lvl_key)
                if break_buf <= exc <= max_break_exc:
                    prev = self._break_hold.get(b_state_key)
                    if prev is None:
                        first_ts, cnt = now_ts, 1
                    else:
                        first_ts, cnt = prev[0], prev[1] + 1
                    self._break_hold[b_state_key] = (first_ts, cnt)
                    if (now_ts - first_ts) >= float(mp.break_hold_sec) and cnt >= int(
                        mp.break_hold_ticks
                    ):
                        triggers.append(("MICRO_LEVEL_IGNITION", break_side, lvl_key, lvl_px))
                else:
                    self._break_hold.pop(b_state_key, None)

            # --- Cartridge 2: MICRO_SWEEP_REVERSAL (sweep beyond liquidity & reclaim) ---
            if "MICRO_SWEEP_REVERSAL" in allowed and lvl_key in _SWEEP_LEVEL_KEYS:
                rev_side = m.Side.PE if break_side == m.Side.CE else m.Side.CE
                s_state_key = (symbol, rev_side.value, lvl_key)
                out_exc = (u_ltp - lvl_px) if break_side == m.Side.CE else (lvl_px - u_ltp)
                if sweep_min_exc <= out_exc <= sweep_max_exc:
                    self._sweep_state.setdefault(s_state_key, now_ts)
                else:
                    swept_ts = self._sweep_state.get(s_state_key)
                    if swept_ts is not None:
                        if (now_ts - swept_ts) > float(mp.sweep_reclaim_sec) or out_exc > sweep_max_exc:
                            self._sweep_state.pop(s_state_key, None)
                        elif out_exc <= -reclaim_buf:
                            self._sweep_state.pop(s_state_key, None)
                            triggers.append(("MICRO_SWEEP_REVERSAL", rev_side, lvl_key, lvl_px))

        return triggers

    def _check_oi_wall_clear(
        self,
        side: m.Side,
        u_ltp: float,
        wall_strike: float | None,
        mp: cfg.MicroSymbolProfile,
    ) -> bool:
        if wall_strike is None or wall_strike <= 0.0 or u_ltp <= 0.0:
            return True
        dist = (
            (float(wall_strike) - u_ltp)
            if side == m.Side.CE
            else (u_ltp - float(wall_strike))
        )
        if dist < 0.0:
            return True
        return (dist / u_ltp) >= float(mp.oi_wall_min_dist_pct)

    def _select_ws_option_candidate(
        self,
        symbol: str,
        profile: cfg.AssetProfile,
        u_ltp: float,
        side: m.Side,
        now: datetime,
        oi_wall_ahead: float | None,
    ) -> tuple[m.Contract, m.Quote, float, float] | None:
        """Selects best [ATM, ITM-1, OTM-1] candidate using WS-only Greeks (zero REST)."""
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
            return None

        atm, itm1 = self.resolver.resolve_strikes(symbol, u_ltp, side, expiry)
        otm1: m.Contract | None = None
        if atm is not None and hasattr(self.resolver, "resolve_strike_band"):
            band = self.resolver.resolve_strike_band(symbol, u_ltp, side, expiry, width=1)
            for c in band:
                is_otm = (side == m.Side.CE and c.strike > atm.strike) or (
                    side == m.Side.PE and c.strike < atm.strike
                )
                if is_otm and (
                    otm1 is None
                    or abs(c.strike - atm.strike) < abs(otm1.strike - atm.strike)
                ):
                    otm1 = c

        candidates: list[m.Contract] = []
        seen: set[str] = set()
        for c in (atm, itm1, otm1):
            if c is not None and c.instrument_key not in seen:
                candidates.append(c)
                seen.add(c.instrument_key)

        best: tuple[float, m.Contract, m.Quote, float] | None = None
        qty_mult = 1 if profile.exchange == "MCX_FO" else 0
        for cand in candidates:
            q = self.md.latest_quote(cand.instrument_key)
            if q is None:
                continue
            # Strictly 10s quote freshness for entries (zero 45s stale loophole)
            if not q.is_fresh(now, effective_quote_max_age(q, is_exit=False)):
                continue
            if q.ask < profile.min_premium:
                continue
            if q.rel_spread > profile.max_rel_spread or q.abs_spread > profile.max_abs_spread:
                continue
            mult = qty_mult or max(1, cand.lot_size)
            min_depth = profile.min_depth_lots_mult * mult
            if q.top5_ask_qty < min_depth or q.top5_bid_qty < min_depth:
                continue
            if q.vtt < profile.min_day_vol_lots * mult:
                continue
            if q.delta is None or abs(q.delta) <= 0.0:
                continue
            live_delta = abs(float(q.delta))
            if not (profile.delta_bounds[0] <= live_delta <= profile.delta_bounds[1]):
                continue
            score = score_strike_candidate(
                cand,
                q,
                delta=live_delta,
                underlying_ltp=u_ltp,
                oi_wall_ahead=oi_wall_ahead,
                lot_size_mult=mult,
            )
            if best is None or score > best[0]:
                best = (score, cand, q, live_delta)
        if best is None:
            return None
        return best[1], best[2], best[3], best[0]

    def _option_flow_coherent(
        self,
        setup_name: str,
        contract: m.Contract,
        opt_q: m.Quote,
        opt_ms: MicrostructureSnapshot,
        opt_risk_pts: float,
        mp: cfg.MicroSymbolProfile,
        now: datetime,
    ) -> tuple[bool, float | None, float | None]:
        """Horizon-2 coherence check with explicit readiness guards for new strikes."""
        min_ticks = int(getattr(cfg, "EVAP_BID_MIN_TICKS", 5))
        if opt_ms.ticks_seen < min_ticks:
            return False, None, None
        if not opt_ms.ofi_ready or float(opt_ms.ofi_z) < float(mp.min_opt_ofi_z):
            return False, None, None
        if float(opt_ms.top3_flow_ratio) < float(mp.evap_ratio):
            return False, None, None
        if float(opt_ms.tape_delta_15s) <= 0.0:
            return False, None, None
        if mp.require_cvd_180s_ready and not opt_ms.cvd_180s_ready:
            return False, None, None
        if opt_ms.cvd_180s_ready and float(opt_ms.cvd_delta_180s) <= 0.0:
            return False, None, None
        if opt_q.micro_price <= opt_q.mid or opt_q.micro_skew <= 0.0:
            return False, None, None

        px_1m = self.md.price_ago(contract.instrument_key, 60.0, now=now)
        px_5m = self.md.price_ago(contract.instrument_key, 300.0, now=now)
        drift_1m_pct: float | None = (
            round(((opt_q.mid - px_1m) / px_1m) * 100.0, 3)
            if (px_1m is not None and px_1m > 0.0 and opt_q.mid > 0.0)
            else None
        )
        drift_5m_r: float | None = (
            round((opt_q.mid - px_5m) / max(0.01, opt_risk_pts), 3)
            if (px_5m is not None and px_5m > 0.0 and opt_risk_pts > 0.0)
            else None
        )
        if setup_name == "MICRO_LEVEL_IGNITION":
            if drift_1m_pct is not None and drift_1m_pct <= 0.0:
                return False, drift_1m_pct, drift_5m_r
            if drift_5m_r is not None and drift_5m_r > float(mp.max_opt_drift_5m_r):
                return False, drift_1m_pct, drift_5m_r
        return True, drift_1m_pct, drift_5m_r

    def on_underlying_tick(
        self,
        profile_key: str,
        symbol: str,
        underlying_key: str,
        quote: m.Quote,
        now: datetime,
        *,
        fut_key: str | None = None,
    ) -> list[m.Signal]:
        """Throttled per-symbol evaluation (max once per `eval_interval_sec`)."""
        if quote.ltp <= 0.0 or quote.is_snapshot:
            return []
        day_iso = now.date().isoformat()
        self._roll_day(day_iso)

        now_ts = now.timestamp()
        mp = cfg.get_micro_profile(symbol)
        last_ts = self._last_eval_ts.get(symbol)
        if last_ts is not None and (now_ts - last_ts) < float(mp.eval_interval_sec):
            return []
        self._last_eval_ts[symbol] = now_ts

        profile = cfg.get_symbol_profile(symbol, profile_key)
        if not self._in_micro_window(symbol, profile, mp, now):
            return []

        snap = self.md.snapshot(underlying_key, 5)
        u_ltp = float(quote.ltp)
        atr14 = float(snap.atr14) if snap.atr14 > 0.0 else (0.005 * u_ltp)
        levels = self._horizon1_levels(underlying_key, profile, snap, now)
        if not levels:
            return []

        triggers = self._update_level_triggers(symbol, u_ltp, atr14, levels, mp, now_ts)
        if not triggers:
            return []

        bucket_15m = f"{now.hour:02d}:{(now.minute // 15) * 15:02d}"
        flow_key = fut_key or underlying_key
        u_ms = self.md.microstructure(flow_key, now=now)
        emitted: list[m.Signal] = []

        expiry = (
            self.resolver.resolve_aligned_expiry(
                symbol, profile.min_dte_trading_days, now.date()
            )
            if hasattr(self.resolver, "resolve_aligned_expiry")
            else self.resolver.nearest_valid_expiry(
                symbol, profile.min_dte_trading_days, now.date()
            )
        )
        ce_band: list[m.Contract] = []
        pe_band: list[m.Contract] = []
        if expiry is not None and hasattr(self.resolver, "resolve_strike_band"):
            ce_band = self.resolver.resolve_strike_band(
                symbol, u_ltp, m.Side.CE, expiry, width=3
            )
            pe_band = self.resolver.resolve_strike_band(
                symbol, u_ltp, m.Side.PE, expiry, width=3
            )

        for setup_name, side, lvl_key, lvl_px in triggers:
            dedup_key = (symbol, side.value, setup_name, lvl_key, day_iso, bucket_15m)
            if dedup_key in self._seen_keys:
                continue

            oi_sum = self.md.option_band_oi_summary(ce_band, pe_band, u_ltp, side)
            wall_strike = oi_sum.get("oi_wall_ahead")
            if not self._check_oi_wall_clear(side, u_ltp, wall_strike, mp):
                continue

            picked = self._select_ws_option_candidate(
                symbol, profile, u_ltp, side, now, wall_strike
            )
            if picked is None:
                continue
            cand, opt_q, live_delta, strike_score = picked
            u_sl_dist = profile.sl_atr_mult * atr14
            opt_risk_pts = compute_opt_risk_pts(
                profile, cand.tick_size, opt_q.ask, live_delta, u_sl_dist
            )
            min_opt_pct = float(getattr(profile, "min_opt_risk_pct", cfg.MIN_OPT_RISK_PCT))
            min_opt_risk = max(4.0 * cand.tick_size, min_opt_pct * opt_q.ask)
            raw_struct = live_delta * u_sl_dist
            max_infl = float(getattr(cfg, "MAX_1R_FLOOR_INFLATION_RATIO", 1.50))
            if raw_struct < min_opt_risk and raw_struct > 0.0 and (opt_risk_pts / raw_struct) > max_infl:
                continue
            opt_ms = self.md.microstructure(cand.instrument_key, now=now)
            coherent, drift_1m_pct, drift_5m_r = self._option_flow_coherent(
                setup_name, cand, opt_q, opt_ms, opt_risk_pts, mp, now
            )
            if not coherent:
                continue

            lots = max(
                1,
                int((getattr(cfg, "FIXED_LOTS_BY_SYMBOL", {}) or {}).get(symbol.upper(), 1)),
            )
            units = lots * cand.lot_size
            stop_px = max(cand.tick_size, opt_q.ask - opt_risk_pts)
            est_rt_chg = (
                compute_order_charges(profile.exchange, "BUY", units, opt_q.ask)["total"]
                + compute_order_charges(profile.exchange, "SELL", units, stop_px)["total"]
            )
            total_1r_inr = opt_risk_pts * units
            fee_drag_pct_1r = round((est_rt_chg / max(1.0, total_1r_inr)) * 100.0, 2)
            u_sl = (u_ltp - u_sl_dist) if side == m.Side.CE else (u_ltp + u_sl_dist)

            # Read-only baseline context tags (NOT used in any entry gate)
            ctx_vwap_dist_atr = (
                round((u_ltp - snap.vwap) / atr14, 3)
                if (snap.vwap > 0.0 and atr14 > 0.0)
                else None
            )
            u_cvd_aligned = (
                bool(u_ms.cvd_delta_180s > 0.0 if side == m.Side.CE else u_ms.cvd_delta_180s < 0.0)
                if u_ms.cvd_180s_ready
                else None
            )
            telem: dict[str, Any] = {
                "engine": "MICRO_V5_SHADOW",
                "level_key": lvl_key,
                "level_px": round(lvl_px, 4),
                "opt_ofi_z": opt_ms.ofi_z,
                "opt_ofi_180s": opt_ms.ofi_180s,
                "opt_tape_delta_15s": opt_ms.tape_delta_15s,
                "opt_tape_delta_60s": opt_ms.tape_delta_60s,
                "opt_tape_delta_180s": opt_ms.tape_delta_180s,
                "opt_cvd_delta_180s": opt_ms.cvd_delta_180s,
                "opt_top3_flow_ratio": opt_ms.top3_flow_ratio,
                "opt_micro_skew": round(opt_q.micro_skew, 4),
                "opt_drift_1m_pct": drift_1m_pct,
                "opt_drift_5m_r": drift_5m_r,
                "u_ofi_z": u_ms.ofi_z,
                "u_cvd_aligned": u_cvd_aligned,
                "oi_wall_ahead": wall_strike,
                "band_ce_oi_delta_15m": oi_sum.get("band_ce_oi_delta_15m"),
                "band_pe_oi_delta_15m": oi_sum.get("band_pe_oi_delta_15m"),
                "band_pcr_delta": oi_sum.get("band_pcr_delta"),
                "strike_score_v5": strike_score,
                "fee_drag_pct_1r": fee_drag_pct_1r,
                "fee_drag_high_flag": fee_drag_pct_1r > float(mp.max_fee_drag_pct_1r),
                "ctx_er_13": snap.er_13,
                "ctx_adx14": round(snap.adx14, 2),
                "ctx_vwap_dist_atr": ctx_vwap_dist_atr,
            }
            self._seen_keys.add(dedup_key)
            sig = m.Signal(
                signal_id=f"MIC_{uuid.uuid4().hex[:10].upper()}",
                lane=m.Lane(profile.lane),
                profile_key=profile_key,
                symbol=symbol,
                side=side,
                bar_ts=now,
                underlying_price=u_ltp,
                atr_value=atr14,
                setup_reason=setup_name,
                contract=cand,
                signal_ask=opt_q.ask,
                delta_used=live_delta,
                opt_risk_pts=opt_risk_pts,
                underlying_sl=u_sl,
                shadow_tags=("MICRO_SHADOW",),
                entry_telemetry=telem,
            )
            emitted.append(sig)
            if self.shadow_lab is not None:
                try:
                    self.shadow_lab.spawn_micro_shadow(
                        setup_name=setup_name,
                        profile_key=profile_key,
                        symbol=symbol,
                        side=side,
                        underlying_px=u_ltp,
                        atr_val=atr14,
                        contract=cand,
                        quote=opt_q,
                        now=now,
                        detail=json.dumps(telem, separators=(",", ":")),
                        fallback_delta=live_delta,
                    )
                except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError) as exc:
                    log.debug("Micro shadow spawn failed for %s: %s", symbol, exc)

        return emitted
