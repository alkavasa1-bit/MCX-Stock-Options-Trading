"""
strategy/exits.py — Pure stateless exit, profit-lock, day-floor, and micro-stub math
shared identically
by PositionManager, RiskManager, ShadowLab, ShadowEvaluator, and the Dashboard (zero
import cycles).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from core import config as cfg
from core import models as m
from execution.execution_engine import compute_order_charges, round_to_tick


def compute_be_buf_pts(
    entry_charges_inr: float,
    est_sell_charges_inr: float,
    total_units: int,
    tick_size: float,
    exit_slip_ticks: int,
) -> float:
    """Single source of truth for cost-aware breakeven buffer (charges + exit slippage +
    rounding safety).
    """
    rt_chg = max(0.0, float(entry_charges_inr) + float(est_sell_charges_inr))
    chg_pts = rt_chg / max(1, total_units)
    return max(
        (4.0 + exit_slip_ticks) * tick_size,
        chg_pts + (3.0 + exit_slip_ticks) * tick_size,
    )


def confirmed_peak(
    prev_live_bid: Optional[float], cur_bid: float
) -> Tuple[float, float]:
    """2-tick confirmed peak (lower of two consecutive live readings) so a 1-tick
    stacked/pulled bid never prematurely arms a profit-lock floor.

    Returns `(confirmed_peak_candidate, new_last_live_bid)`.
    """
    if cur_bid <= 0:
        return 0.0, float(prev_live_bid or 0.0)
    if prev_live_bid is None or prev_live_bid <= 0:
        return 0.0, cur_bid
    return min(float(prev_live_bid), float(cur_bid)), cur_bid


def is_micro_stub_glitch(
    live_bid: float, entry_fill: float, underlying_healthy: bool
) -> bool:
    """Guards catastrophic option SL against a single-tick micro-stub bid glitch when
    the
    underlying has NOT breached its structural stop.
    """
    if not underlying_healthy:
        return False
    if live_bid <= cfg.MICRO_STUB_ABS_PX:
        return True
    if entry_fill > 15.0 and live_bid < cfg.MICRO_STUB_ENTRY_FRAC * entry_fill:
        return True
    return False


def is_catastrophic_opt_breach(
    live_bid: float,
    entry_fill: float,
    opt_risk_pts: float,
    underlying_healthy: bool,
) -> bool:
    """Instant exit bypass if option drops >= OPT_STOP_CATASTROPHIC_R (1.35R) below
    entry,
    excluding single-tick micro-stub glitches when the underlying is healthy.
    """
    if live_bid <= 0 or opt_risk_pts <= 0:
        return False
    if live_bid > entry_fill - cfg.OPT_STOP_CATASTROPHIC_R * opt_risk_pts:
        return False
    return not is_micro_stub_glitch(live_bid, entry_fill, underlying_healthy)


def is_deep_sl_breach(
    live_bid: float,
    current_opt_sl: float,
    opt_risk_pts: float,
    entry_fill: float,
    underlying_healthy: bool,
) -> bool:
    """Instant 1-tick bypass when bid drops >= OPT_STOP_DEEP_BREACH_R (0.15R) below
    current_opt_sl, preventing multi-tick bleed past an active stop while still
    filtering micro-stub glitches.
    """
    if live_bid <= 0 or current_opt_sl <= 0 or opt_risk_pts <= 0:
        return False
    deep_r = float(getattr(cfg, "OPT_STOP_DEEP_BREACH_R", 0.15) or 0.0)
    if deep_r <= 0.0:
        return False
    if live_bid > current_opt_sl - deep_r * opt_risk_pts:
        return False
    return not is_micro_stub_glitch(live_bid, entry_fill, underlying_healthy)


def is_catastrophic_underlying_breach(
    side: m.Side,
    underlying_ltp: float,
    underlying_entry: float,
    underlying_sl: float,
) -> bool:
    """Instant exit bypass if underlying crashes >= UNDERLYING_STOP_CATASTROPHIC_R
    (1.50R)
    past SL.
    """
    if underlying_ltp <= 0 or underlying_entry <= 0 or underlying_sl <= 0:
        return False
    spot_risk = abs(underlying_entry - underlying_sl)
    if spot_risk <= 0:
        return False
    breach = (
        (underlying_sl - underlying_ltp)
        if side == m.Side.CE
        else (underlying_ltp - underlying_sl)
    )
    return breach >= cfg.UNDERLYING_STOP_CATASTROPHIC_R * spot_risk


def compute_unified_floor(
    entry_fill: float,
    confirmed_peak_bid: float,
    opt_risk_pts: float,
    be_buf_pts: float,
    lot_size: int,
    tick_size: float,
    profile: cfg.AssetProfile,
    prev_floor: float = 0.0,
) -> Tuple[str, float, int]:
    """Two-Stage Unified Convexity Exit Kernel (zero-dip slope anchoring).

    States: OPEN_RISK (rung 0) -> STAGE1_GREEN_SHIELD (rung 1) -> STAGE2_UNIFIED_TRAIL
    (rung 2).
    Monotonic invariant: returned floor never drops below prev_floor.
    """
    prev = round_to_tick(max(0.0, prev_floor), tick_size) if prev_floor > 0 else 0.0
    if opt_risk_pts <= 0 or confirmed_peak_bid <= entry_fill:
        return (
            "STAGE2_UNIFIED_TRAIL"
            if prev > entry_fill + be_buf_pts + tick_size
            else ("STAGE1_GREEN_SHIELD" if prev > 0 else "OPEN_RISK"),
            prev,
            2 if prev > entry_fill + be_buf_pts + tick_size else (1 if prev > 0 else 0),
        )

    gain = max(0.0, confirmed_peak_bid - entry_fill)
    gain_r = gain / opt_risk_pts

    s1_pts = profile.unified_stage1_trigger_r * opt_risk_pts
    if profile.unified_stage1_cap_inr_per_lot > 0 and lot_size > 0:
        s1_pts = min(s1_pts, profile.unified_stage1_cap_inr_per_lot / float(lot_size))
    if gain + 1e-9 < max(s1_pts, be_buf_pts):
        if prev > 0:
            is_s2 = prev > entry_fill + be_buf_pts + tick_size
            return (
                ("STAGE2_UNIFIED_TRAIL" if is_s2 else "STAGE1_GREEN_SHIELD"),
                prev,
                (2 if is_s2 else 1),
            )
        return "OPEN_RISK", prev, 0

    green_shield = round_to_tick(entry_fill + be_buf_pts, tick_size)
    s2_pts = profile.unified_stage2_start_r * opt_risk_pts
    if profile.unified_stage2_cap_inr_per_lot > 0 and lot_size > 0:
        s2_pts = max(
            s1_pts + 0.15 * opt_risk_pts,
            min(s2_pts, profile.unified_stage2_cap_inr_per_lot / float(lot_size)),
        )

    if gain + 1e-9 < s2_pts:
        fl = max(prev, green_shield)
        return "STAGE1_GREEN_SHIELD", round_to_tick(fl, tick_size), 1

    # Stage 2: Zero-dip slope anchored at effective Stage-2 R trigger (s2_eff_r)
    s2_eff_r = s2_pts / opt_risk_pts
    keep = min(
        profile.unified_trail_max_keep,
        profile.unified_trail_base_keep
        + profile.unified_trail_slope * max(0.0, gain_r - s2_eff_r),
    )
    trail_px = round_to_tick(entry_fill + max(be_buf_pts, keep * gain), tick_size)
    fl = max(prev, green_shield, trail_px)
    return "STAGE2_UNIFIED_TRAIL", round_to_tick(fl, tick_size), 2


def compute_unified_target_px(
    entry_fill: float,
    opt_risk_pts: float,
    lot_size: int,
    tick_size: float,
    profile: cfg.AssetProfile,
    symbol: str = "",
) -> float:
    """Hard profit-booking target price for Unified Exit profiles (returns 0.0 when
    uncapped).
    """
    if not profile.use_unified_exit or entry_fill <= 0 or opt_risk_pts <= 0:
        return 0.0
    hard_r = float(getattr(profile, "unified_hard_target_r", 0.0) or 0.0)
    cap_inr = float(getattr(profile, "unified_hard_target_cap_inr_per_lot", 0.0) or 0.0)
    sym_map = getattr(cfg, "SYMBOL_HARD_TARGET_PTS", None) or {}
    sym_pts = float(sym_map.get(str(symbol or "").upper(), 0.0) or 0.0)
    if hard_r <= 0.0 and cap_inr <= 0.0:
        return 0.0

    s1_pts = profile.unified_stage1_trigger_r * opt_risk_pts
    if profile.unified_stage1_cap_inr_per_lot > 0 and lot_size > 0:
        s1_pts = min(s1_pts, profile.unified_stage1_cap_inr_per_lot / float(lot_size))
    s2_pts = profile.unified_stage2_start_r * opt_risk_pts
    if profile.unified_stage2_cap_inr_per_lot > 0 and lot_size > 0:
        s2_pts = max(
            s1_pts + 0.15 * opt_risk_pts,
            min(s2_pts, profile.unified_stage2_cap_inr_per_lot / float(lot_size)),
        )

    min_r = float(getattr(profile, "unified_hard_target_min_r", 1.50) or 0.0)
    eff_min_r = min(min_r, hard_r) if hard_r > 0.0 else min_r
    min_r_pts = max(0.0, eff_min_r * opt_risk_pts)

    if sym_pts > 0.0:
        tgt_pts = max(sym_pts, min_r_pts, s2_pts + 0.25 * opt_risk_pts)
        return round_to_tick(entry_fill + tgt_pts, tick_size)

    pts_candidates: List[float] = []
    if hard_r > 0.0:
        pts_candidates.append(hard_r * opt_risk_pts)
    if cap_inr > 0.0 and lot_size > 0:
        pts_candidates.append(cap_inr / float(lot_size))
    if not pts_candidates:
        return 0.0
    tgt_pts = min(pts_candidates)

    tgt_pts = max(tgt_pts, min_r_pts, s2_pts + 0.25 * opt_risk_pts)
    return round_to_tick(entry_fill + tgt_pts, tick_size)


def compute_wide_runner_floor(
    entry_fill: float,
    confirmed_peak_bid: float,
    opt_risk_pts: float,
    be_buf_pts: float,
    tick_size: float,
    *,
    be_r: Optional[float] = None,
    be_lock_r: Optional[float] = None,
    trail_arm_r: Optional[float] = None,
    trail_dist_r: Optional[float] = None,
    trail_tight_at_r: Optional[float] = None,
    trail_tight_dist_r: Optional[float] = None,
    prev_floor: float = 0.0,
) -> Tuple[float, bool]:
    """Single SSOT Wide-Runner continuous floor shared across Shadow Lab & optional live
    profiles.
    """
    if opt_risk_pts <= 0:
        return prev_floor, False
    c_be_r = cfg.WIDE_RUNNER_BE_R if be_r is None else be_r
    c_be_lock_r = cfg.WIDE_RUNNER_BE_LOCK_R if be_lock_r is None else be_lock_r
    c_arm_r = cfg.WIDE_RUNNER_TRAIL_ARM_R if trail_arm_r is None else trail_arm_r
    c_dist_r = cfg.WIDE_RUNNER_TRAIL_DIST_R if trail_dist_r is None else trail_dist_r
    c_tight_at = (
        cfg.WIDE_RUNNER_TRAIL_TIGHT_AT_R
        if trail_tight_at_r is None
        else trail_tight_at_r
    )
    c_tight_dist = (
        cfg.WIDE_RUNNER_TRAIL_TIGHT_DIST_R
        if trail_tight_dist_r is None
        else trail_tight_dist_r
    )

    gain = max(0.0, confirmed_peak_bid - entry_fill)
    gain_r = gain / opt_risk_pts
    fl = prev_floor
    trailing = False
    if c_be_r > 0 and gain_r >= c_be_r and gain >= be_buf_pts:
        cand = round_to_tick(
            entry_fill + max(be_buf_pts, c_be_lock_r * opt_risk_pts), tick_size
        )
        fl = max(fl, cand)
    if c_arm_r > 0 and gain_r >= c_arm_r:
        trailing = True
        dist_r = c_tight_dist if (c_tight_at > 0 and gain_r >= c_tight_at) else c_dist_r
        cand = round_to_tick(confirmed_peak_bid - dist_r * opt_risk_pts, tick_size)
        fl = max(fl, cand)
    return fl, trailing


def evaluate_classic_three_rung(
    entry_fill: float,
    peak_bid: float,
    live_bid: float,
    opt_risk_pts: float,
    be_buf_pts: float,
    tick_size: float,
    profile: cfg.AssetProfile,
    cur_sl: float,
    active_rung: int,
) -> Tuple[str, float, int, Optional[str]]:
    """Classic 3-rung floor + Rung 3 final target (100% exit)."""
    if opt_risk_pts <= 0 or live_bid <= 0:
        return (
            f"RUNG_{active_rung}" if active_rung > 0 else "OPEN_RISK",
            cur_sl,
            active_rung,
            None,
        )

    mfe_r = max(0.0, (peak_bid - entry_fill) / opt_risk_pts)
    new_sl = cur_sl
    new_rung = active_rung

    rung3_px = round_to_tick(
        entry_fill + profile.rung3_target_r * opt_risk_pts, tick_size
    )
    if live_bid >= rung3_px:
        return "RUNG_3", new_sl, 3, "EXIT_RUNG3_TARGET"

    if mfe_r >= profile.rung2_arm_r and new_rung < 2:
        cand = round_to_tick(
            entry_fill + profile.rung2_floor_r * opt_risk_pts, tick_size
        )
        if cand > new_sl:
            new_sl = cand
        new_rung = 2
    elif (
        mfe_r >= profile.rung1_arm_r
        and new_rung < 1
        and peak_bid >= entry_fill + be_buf_pts
    ):
        lock_pts = max(be_buf_pts, profile.rung1_floor_r * opt_risk_pts)
        cand = round_to_tick(entry_fill + lock_pts, tick_size)
        if cand > new_sl:
            new_sl = cand
        new_rung = 1

    stage = f"RUNG_{new_rung}" if new_rung > 0 else "OPEN_RISK"
    return stage, new_sl, new_rung, None


def check_dead_trade_guard(
    bars_held: int,
    mfe_r: float,
    live_bid: float,
    entry_fill: float,
    opt_risk_pts: float,
    profile: cfg.AssetProfile,
) -> Optional[str]:
    """Unified Dead-Trade Time Guard: exits stagnant losers before theta bleed
    compounds.
    """
    if opt_risk_pts <= 0 or bars_held < profile.dead_trade_max_bars:
        return None
    if (
        mfe_r < cfg.DEAD_TRADE_MAX_PEAK_R
        and live_bid <= entry_fill - cfg.DEAD_TRADE_LOSS_R * opt_risk_pts
    ):
        return "EXIT_DEAD_TRADE"
    return None


def evaluate_day_lock(
    day_realised: float,
    day_booked_high: float,
    start_rs: float,
    keep_pct: float,
    halt_rs: float,
) -> Tuple[Optional[float], bool, str]:
    """Single-authority Account-Level Day Profit Lock (booked peak only; never
    force-squares open runners).
    """
    floor: Optional[float] = None
    if keep_pct > 0 and day_booked_high > 0 and day_booked_high >= start_rs:
        floor = round(keep_pct * day_booked_high, 2)
    if halt_rs > 0 and max(day_booked_high, day_realised) >= halt_rs:
        fl_h = round(max(halt_rs, float(floor or 0.0)), 2)
        return fl_h, True, "DAILY_PROFIT_HALT"
    if floor is not None and day_realised <= floor:
        return floor, True, "DAY_PROFIT_LOCK"
    return floor, False, ""


def compute_dynamic_microstructure_floor(
    entry_fill: float,
    confirmed_peak_bid: float,
    be_buf_pts: float,
    tick_size: float,
    active_rung: int,
    prev_floor: float,
    *,
    ofi_z: float,
    micro_skew_avg: float,
    top3_flow_ratio: float,
    mfe_r: float = 0.0,
    executable_bid: Optional[float] = None,
) -> Tuple[Optional[str], float]:
    """Dynamic Microstructure-Aware Profit Lock:
    - Stage 2 runners (active_rung >= 1): tightens stop floor to OFI_EXIT_TIGHT_KEEP
      (85%) on OFI exhaustion.
    - Mid-zone G2R Shield (active_rung == 0 and mfe_r >= 0.70): arms cost-aware
      breakeven floor ONLY when
      executable_bid >= entry_fill + be_buf_pts so thin-bid books cannot lock in net red
      exits.
    """
    if confirmed_peak_bid <= entry_fill:
        return None, prev_floor
    exhausted = ofi_z <= cfg.OFI_EXIT_EXHAUST_Z and (
        micro_skew_avg <= -0.15 or top3_flow_ratio < 0.55
    )
    if not exhausted:
        return None, prev_floor
    gain = confirmed_peak_bid - entry_fill
    if active_rung < 1:
        shield_px = round_to_tick(entry_fill + be_buf_pts, tick_size)
        if mfe_r < 0.70 or gain < be_buf_pts:
            return None, prev_floor
        if (
            executable_bid is not None
            and executable_bid > 0
            and executable_bid < shield_px
        ):
            return None, prev_floor
        if shield_px > prev_floor:
            return "STAGE1_OFI_SHIELD", shield_px
        return None, prev_floor
    tight_px = round_to_tick(
        entry_fill + max(be_buf_pts, cfg.OFI_EXIT_TIGHT_KEEP * gain), tick_size
    )
    if tight_px > prev_floor:
        return "STAGE2_OFI_LOCK", tight_px
    return None, prev_floor


def check_iv_crush_stall(
    bars_held: int,
    mfe_r: float,
    entry_iv: Optional[float],
    live_iv: Optional[float],
) -> Optional[str]:
    """Exits stagnant pre-Rung-1 trades early when live Implied Volatility collapses >=
    IV_CRUSH_EXIT_DROP_PCT.
    """
    if bars_held < 2 or mfe_r >= 0.35:
        return None
    if entry_iv is None or live_iv is None or entry_iv <= 0 or live_iv <= 0:
        return None
    drop_pct = ((entry_iv - live_iv) / entry_iv) * 100.0
    if drop_pct >= cfg.IV_CRUSH_EXIT_DROP_PCT:
        return "EXIT_IV_CRUSH_STALL"
    return None


def describe_exit_milestones(
    pos: m.Position,
    profile: cfg.AssetProfile,
    be_buf_pts: float,
) -> Dict[str, Any]:
    """Builds exact SSOT exit milestones with hit state and net-after-charges locked INR
    for UI display.
    """
    ep = pos.entry_fill
    rk = pos.opt_risk_pts
    units = pos.total_units
    tick = pos.tick_size
    items: List[Dict[str, object]] = []

    def _net_locked(floor_px: float) -> float:
        if floor_px <= 0 or units <= 0:
            return 0.0
        gross = (floor_px - ep) * units
        sell_chg = compute_order_charges(
            pos.contract.exchange, "SELL", units, floor_px
        )["total"]
        return round(gross - (pos.entry_charges_inr + sell_chg), 2)

    s1_trg = 0.0
    s2_trg = 0.0
    tgt_px = 0.0
    if profile.use_unified_exit:
        s1_pts = profile.unified_stage1_trigger_r * rk
        if profile.unified_stage1_cap_inr_per_lot > 0 and pos.contract.lot_size > 0:
            s1_pts = min(
                s1_pts,
                profile.unified_stage1_cap_inr_per_lot / float(pos.contract.lot_size),
            )
        s2_pts = profile.unified_stage2_start_r * rk
        if profile.unified_stage2_cap_inr_per_lot > 0 and pos.contract.lot_size > 0:
            s2_pts = max(
                s1_pts + 0.15 * rk,
                min(
                    s2_pts,
                    profile.unified_stage2_cap_inr_per_lot
                    / float(pos.contract.lot_size),
                ),
            )

        s1_trg = round_to_tick(ep + s1_pts, tick)
        s2_trg = round_to_tick(ep + s2_pts, tick)
        tgt_px = compute_unified_target_px(
            ep, rk, pos.contract.lot_size, tick, profile, symbol=pos.symbol
        )
        gain = max(0.0, pos.peak_bid - ep)
        for key, lbl, pts in (
            ("S1", "S1 Green Shield", s1_pts),
            (
                "S2",
                f"S2 Trail ({round(profile.unified_trail_base_keep * 100)}%)",
                s2_pts,
            ),
        ):
            trg = round_to_tick(ep + pts, tick)
            _, fl, _ = compute_unified_floor(
                ep, trg, rk, be_buf_pts, pos.contract.lot_size, tick, profile
            )
            items.append(
                {
                    "key": key,
                    "label": lbl,
                    "trigger_r": round(pts / max(1e-9, rk), 2),
                    "trigger_px": trg,
                    "floor_px": fl,
                    "lock_net_inr": _net_locked(fl),
                    "hit": gain + 1e-9 >= pts,
                }
            )
        if tgt_px > ep:
            tgt_pts = tgt_px - ep
            items.append(
                {
                    "key": "TP",
                    "label": "Hard Profit Target",
                    "trigger_r": round(tgt_pts / max(1e-9, rk), 2),
                    "trigger_px": tgt_px,
                    "floor_px": tgt_px,
                    "lock_net_inr": _net_locked(tgt_px),
                    "hit": pos.peak_bid + 1e-9 >= tgt_px,
                }
            )
        else:
            pts_2r = 2.0 * rk
            trg_2r = round_to_tick(ep + pts_2r, tick)
            _, fl_2r, _ = compute_unified_floor(
                ep, trg_2r, rk, be_buf_pts, pos.contract.lot_size, tick, profile
            )
            items.append(
                {
                    "key": "R2",
                    "label": "Trail 2.0R",
                    "trigger_r": 2.0,
                    "trigger_px": trg_2r,
                    "floor_px": fl_2r,
                    "lock_net_inr": _net_locked(fl_2r),
                    "hit": gain + 1e-9 >= pts_2r,
                }
            )
        mode = "UNIFIED"
    else:
        s1_trg = round_to_tick(ep + profile.rung1_arm_r * rk, tick)
        s2_trg = round_to_tick(ep + profile.rung2_arm_r * rk, tick)
        tgt_px = round_to_tick(ep + profile.rung3_target_r * rk, tick)
        for key, lbl, trig_r, fl_r in (
            ("R1", "Rung 1 Floor", profile.rung1_arm_r, profile.rung1_floor_r),
            ("R2", "Rung 2 Floor", profile.rung2_arm_r, profile.rung2_floor_r),
            ("R3", "Rung 3 Target", profile.rung3_target_r, profile.rung3_target_r),
        ):
            trg = round_to_tick(ep + trig_r * rk, tick)
            fl = round_to_tick(ep + max(be_buf_pts, fl_r * rk), tick)
            items.append(
                {
                    "key": key,
                    "label": lbl,
                    "trigger_r": round(trig_r, 2),
                    "trigger_px": trg,
                    "floor_px": fl,
                    "lock_net_inr": _net_locked(fl),
                    "hit": pos.mfe_r + 1e-9 >= trig_r,
                }
            )
        mode = "CLASSIC_3RUNG"

    return {
        "mode": mode,
        "exit_stage": pos.exit_stage,
        "stage1_trigger_px": s1_trg,
        "stage2_trigger_px": s2_trg,
        "target_px": tgt_px,
        "target_net_inr": _net_locked(tgt_px) if tgt_px > ep else 0.0,
        "cur_locked_net_inr": _net_locked(pos.current_opt_sl)
        if pos.current_opt_sl > ep
        else 0.0,
        "cur_sl_net_inr": _net_locked(pos.current_opt_sl)
        if pos.current_opt_sl > 0
        else 0.0,
        "milestones": items,
    }


def apply_dynamic_ofi_floor_to_pos(
    pos: Any,
    opt_micro: Any,
    be_buf_pts: float,
    executable_bid: Optional[float],
) -> Optional[str]:
    """Shared dynamic OFI floor update for both live Position and ShadowPosition
    objects.
    """
    dyn_stage, dyn_sl = compute_dynamic_microstructure_floor(
        entry_fill=float(getattr(pos, "entry_fill", 0.0)),
        confirmed_peak_bid=float(getattr(pos, "peak_bid", 0.0)),
        be_buf_pts=be_buf_pts,
        tick_size=float(getattr(pos, "tick_size", 0.05)),
        active_rung=int(getattr(pos, "active_rung", 0)),
        prev_floor=float(getattr(pos, "current_opt_sl", 0.0)),
        ofi_z=float(getattr(opt_micro, "ofi_z", 0.0)),
        micro_skew_avg=float(getattr(opt_micro, "micro_skew_avg", 0.0)),
        top3_flow_ratio=float(getattr(opt_micro, "top3_flow_ratio", 1.0)),
        mfe_r=float(getattr(pos, "mfe_r", 0.0)),
        executable_bid=executable_bid,
    )
    if dyn_stage is not None and dyn_sl > float(getattr(pos, "current_opt_sl", 0.0)):
        pos.exit_stage = dyn_stage
        pos.current_opt_sl = dyn_sl
        if dyn_stage == "STAGE1_OFI_SHIELD":
            pos.active_rung = max(int(getattr(pos, "active_rung", 0)), 1)
        return dyn_stage
    return None


def check_sl_breach_tick(
    pos: Any,
    live_bid: float,
    profile: cfg.AssetProfile,
    underlying_healthy: bool,
    repeated_stub: bool,
) -> bool:
    """Increments sl_breach_ticks on non-stub breach and returns True when stop
    triggers.
    """
    cur_ticks = int(getattr(pos, "sl_breach_ticks", 0)) + 1
    pos.sl_breach_ticks = cur_ticks
    active_rung = int(getattr(pos, "active_rung", 0))
    req_ticks = (
        int(getattr(cfg, "PROFIT_LOCK_CONFIRM_TICKS", 1))
        if active_rung >= 1
        else profile.opt_stop_confirm_ticks
    )
    deep_breach = is_deep_sl_breach(
        live_bid,
        float(getattr(pos, "current_opt_sl", 0.0)),
        float(getattr(pos, "opt_risk_pts", 0.0)),
        float(getattr(pos, "entry_fill", 0.0)),
        underlying_healthy and not repeated_stub,
    )
    return cur_ticks >= req_ticks or deep_breach


def apply_stagnation_tighten_to_pos(
    pos: Any,
    live_bid: float,
    profile: cfg.AssetProfile,
) -> bool:
    """Shared 5m bar-close stagnation SL tighten for live Position and ShadowPosition.
    """
    bars_since_peak = int(getattr(pos, "bars_since_peak", 0)) + 1
    pos.bars_since_peak = bars_since_peak
    active_rung = int(getattr(pos, "active_rung", 0))
    cur_sl = float(getattr(pos, "current_opt_sl", 0.0))
    tick_size = float(getattr(pos, "tick_size", 0.05))
    if (
        profile.stagnation_tighten_bars > 0
        and active_rung >= 1
        and bars_since_peak >= profile.stagnation_tighten_bars
        and live_bid > cur_sl
    ):
        cand_sl = round_to_tick((cur_sl + live_bid) / 2.0, tick_size)
        if cand_sl > cur_sl:
            pos.current_opt_sl = cand_sl
            return True
    return False


def resolve_sl_exit_reason(pos: Any, profile: cfg.AssetProfile) -> str:
    """Shared stop-loss exit reason classifier for live and shadow positions."""
    if pos.active_rung == 0:
        return "EXIT_OPT_SL"
    if pos.exit_stage == "STAGE2_OFI_LOCK":
        return "EXIT_OFI_PROFIT_LOCK"
    if profile.use_unified_exit:
        return (
            "EXIT_PROFIT_LOCK"
            if pos.exit_stage == "STAGE2_UNIFIED_TRAIL"
            else "EXIT_GREEN_SHIELD"
        )
    return f"EXIT_RUNG{pos.active_rung}_FLOOR"


def check_unified_target_hit(
    pos: Any,
    live_bid: float,
    units: int,
    tick_size: float,
    profile: cfg.AssetProfile,
) -> Optional[str]:
    """Checks unified hard profit-target hit and updates exit_stage if triggered."""
    tgt_px = compute_unified_target_px(
        pos.entry_fill,
        pos.opt_risk_pts,
        units,
        tick_size,
        profile,
        symbol=pos.symbol,
    )
    if tgt_px > 0 and pos.peak_bid >= tgt_px and live_bid >= tgt_px:
        pos.exit_stage = "STAGE3_PROFIT_TARGET"
        return "EXIT_PROFIT_TARGET"
    return None


def capture_entry_iv(pos: Any, opt_micro: Any) -> None:
    """Populates pos.entry_iv once from option microstructure when available."""
    if (
        pos.entry_iv is None
        and opt_micro is not None
        and getattr(opt_micro, "iv", None)
    ):
        pos.entry_iv = float(opt_micro.iv)


def check_pos_dead_trade(
    pos: Any, live_bid: float, profile: cfg.AssetProfile
) -> Optional[str]:
    """Position-object wrapper around check_dead_trade_guard."""
    return check_dead_trade_guard(
        pos.bars_held,
        pos.mfe_r,
        live_bid,
        pos.entry_fill,
        pos.opt_risk_pts,
        profile,
    )
