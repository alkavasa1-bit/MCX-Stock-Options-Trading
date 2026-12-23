"""
execution/exits.py — Pure stateless exit, profit-lock, day-floor, and micro-stub math
shared identically
by PositionManager, RiskManager, ShadowLab, ShadowEvaluator, and the Dashboard (zero
import cycles).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from core import config as cfg
from core import models as m
from core.pricing import compute_order_charges, round_down_to_tick, round_to_tick


def compute_cost_slip_pts(
    entry_charges_inr: float,
    est_sell_charges_inr: float,
    total_units: int,
    tick_size: float,
    exit_slip_ticks: int,
    *,
    book_walk_pts: float = 0.0,
) -> float:
    """Per-unit round-trip charges + exit slippage + multi-lot book-walk points
    added on top of gross R-rung floors so realized net R matches the labeled floor.
    """
    rt_chg = max(0.0, float(entry_charges_inr) + float(est_sell_charges_inr))
    chg_pts = rt_chg / max(1, int(total_units))
    slip_pts = max(0, int(exit_slip_ticks)) * float(tick_size)
    walk_pts = max(0.0, float(book_walk_pts))
    return chg_pts + slip_pts + walk_pts


def compute_be_buf_pts(
    entry_charges_inr: float,
    est_sell_charges_inr: float,
    total_units: int,
    tick_size: float,
    exit_slip_ticks: int,
    *,
    lots: int = 1,
    book_walk_pts: float = 0.0,
) -> float:
    """Single source of truth for cost-aware breakeven buffer (charges + exit slippage +
    multi-lot bid-walk cushion).
    """
    rt_chg = max(0.0, float(entry_charges_inr) + float(est_sell_charges_inr))
    chg_pts = rt_chg / max(1, total_units)
    extra_lot_ticks = max(0, int(lots) - 1) * 2
    walk_pts = max(0.0, float(book_walk_pts))
    return max(
        (4.0 + exit_slip_ticks + extra_lot_ticks) * tick_size + walk_pts,
        chg_pts + (3.0 + exit_slip_ticks + extra_lot_ticks) * tick_size + walk_pts,
    )


def is_profit_locked(pos: Any) -> bool:
    """Single source of truth for whether a position's stop is locked at or above
    entry (Rung 0.5 BE shield, OFI shield, or Rung >= 1).
    """
    if int(getattr(pos, "active_rung", 0)) >= 1:
        return True
    if bool(getattr(pos, "ofi_shield_armed", False)):
        return True
    entry = float(getattr(pos, "entry_fill", 0.0))
    cur_sl = float(getattr(pos, "current_opt_sl", 0.0))
    return entry > 0.0 and cur_sl >= entry


def is_meaningful_new_peak(
    new_bid: float,
    prev_peak: float,
    tick_size: float,
    opt_risk_pts: float,
) -> bool:
    """Returns True only when new_bid advances meaningfully past prev_peak so
    1-tick micro-noise cannot indefinitely reset stagnation bars_since_peak.
    """
    if prev_peak <= 0.0:
        return new_bid > 0.0
    min_step = max(2.0 * tick_size, 0.05 * max(0.0, opt_risk_pts))
    return new_bid >= prev_peak + min_step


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
    live_bid: float,
    entry_fill: float,
    underlying_healthy: bool,
    *,
    underlying_stale: bool = False,
) -> bool:
    """Guards catastrophic option SL against a single-tick micro-stub bid glitch when
    the underlying has NOT breached its structural stop, or against an absolute
    micro-stub (<= MICRO_STUB_ABS_PX, e.g. Rs 0.05) when the underlying quote is stale.
    """
    if not underlying_healthy:
        return bool(underlying_stale and live_bid <= cfg.MICRO_STUB_ABS_PX)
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
    *,
    underlying_stale: bool = False,
) -> bool:
    """Instant exit bypass if option drops >= OPT_STOP_CATASTROPHIC_R (1.35R) below
    entry, excluding single-tick micro-stub glitches when the underlying is healthy
    (or absolute micro-stub when underlying is stale).
    """
    if live_bid <= 0 or opt_risk_pts <= 0:
        return False
    if live_bid > entry_fill - cfg.OPT_STOP_CATASTROPHIC_R * opt_risk_pts:
        return False
    return not is_micro_stub_glitch(
        live_bid, entry_fill, underlying_healthy, underlying_stale=underlying_stale
    )


def is_deep_sl_breach(
    live_bid: float,
    current_opt_sl: float,
    opt_risk_pts: float,
    entry_fill: float,
    underlying_healthy: bool,
    *,
    underlying_stale: bool = False,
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
    return not is_micro_stub_glitch(
        live_bid, entry_fill, underlying_healthy, underlying_stale=underlying_stale
    )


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
    *,
    target_bid: Optional[float] = None,
    cost_slip_pts: float = 0.0,
) -> Tuple[str, float, int, Optional[str]]:
    """Retail all-lots-together 8-rung R-ladder (R0.3 Loss Shield -> R0.5 Loss Shield ->
    R1 -> R1.5 -> R2 -> R2.5 -> R2.75 -> R3 1-tick full-size target).
    Always ratchets floors BEFORE checking Rung 3 so a target spike or unfilled
    target order can never skip locking intermediate rungs.
    """
    if opt_risk_pts <= 0 or live_bid <= 0:
        if active_rung > 0:
            stage0 = f"RUNG_{active_rung}"
        elif entry_fill > 0.0 and cur_sl >= entry_fill:
            stage0 = "RUNG_05"
        else:
            stage0 = "OPEN_RISK"
        return stage0, cur_sl, active_rung, None

    mfe_r = max(0.0, (peak_bid - entry_fill) / opt_risk_pts)
    cs = max(0.0, float(cost_slip_pts))
    new_sl = cur_sl
    new_rung = active_rung
    r03_armed = False
    r05_armed = False
    r15_armed = False
    r25_armed = False
    r275_armed = False

    r03_arm = float(getattr(profile, "rung03_arm_r", 0.30))
    r03_fl = float(getattr(profile, "rung03_floor_r", -0.30))
    r05_arm = float(getattr(profile, "rung05_arm_r", 0.50))
    r05_fl = float(getattr(profile, "rung05_floor_r", -0.10))
    r15_arm = float(getattr(profile, "rung15_arm_r", 1.15))
    r15_fl = float(getattr(profile, "rung15_floor_r", 0.65))
    r25_arm = float(getattr(profile, "rung25_arm_r", 2.00))
    r25_fl = float(getattr(profile, "rung25_floor_r", 1.55))
    r275_arm = float(getattr(profile, "rung275_arm_r", 2.50))
    r275_fl = float(getattr(profile, "rung275_floor_r", 2.10))
    trail_r = float(getattr(profile, "post_rung2_trail_r", 0.0))

    # Rung 0.3: Early loss-reduction shield (+0.30R -> -0.30R)
    if r03_arm > 0.0 and mfe_r >= r03_arm and new_rung < 1:
        if r03_fl < 0.0:
            cand03 = max(tick_size, round_to_tick(entry_fill + r03_fl * opt_risk_pts, tick_size))
            if peak_bid >= cand03 + tick_size:
                if cand03 > new_sl:
                    new_sl = cand03
                r03_armed = True
        else:
            r03_cushion = max(2.0 * tick_size, 0.10 * opt_risk_pts)
            lock03 = max(be_buf_pts, r03_fl * opt_risk_pts + cs)
            if peak_bid >= entry_fill + max(be_buf_pts + r03_cushion, lock03 + tick_size):
                cand03 = round_to_tick(entry_fill + lock03, tick_size)
                if cand03 > new_sl:
                    new_sl = cand03
                r03_armed = True

    # Rung 0.5: Loss-reduction shield (+0.50R -> -0.10R) or BE shield if floor >= 0
    if r05_arm > 0.0 and mfe_r >= r05_arm and new_rung < 1:
        if r05_fl < 0.0:
            cand05 = max(tick_size, round_to_tick(entry_fill + r05_fl * opt_risk_pts, tick_size))
            if peak_bid >= cand05 + tick_size:
                if cand05 > new_sl:
                    new_sl = cand05
                r05_armed = True
        else:
            r05_cushion = max(2.0 * tick_size, 0.10 * opt_risk_pts)
            lock05 = max(be_buf_pts, r05_fl * opt_risk_pts + cs)
            if peak_bid >= entry_fill + max(be_buf_pts + r05_cushion, lock05 + tick_size):
                cand05 = round_to_tick(entry_fill + lock05, tick_size)
                if cand05 > new_sl:
                    new_sl = cand05
                r05_armed = True

    # Rung 1: Net-R base profit lock (+0.85R -> +0.35R)
    if mfe_r >= profile.rung1_arm_r and new_rung < 1:
        lock_pts = max(be_buf_pts, profile.rung1_floor_r * opt_risk_pts + cs)
        if peak_bid >= entry_fill + lock_pts + tick_size:
            cand1 = round_to_tick(entry_fill + lock_pts, tick_size)
            if cand1 > new_sl:
                new_sl = cand1
            new_rung = 1

    # Rung 1.5: Mid-runner lock (+1.15R -> +0.65R)
    if r15_arm > 0.0 and r15_fl > 0.0 and mfe_r >= r15_arm and new_rung < 2:
        lock15 = max(be_buf_pts, r15_fl * opt_risk_pts + cs)
        if peak_bid >= entry_fill + lock15 + tick_size:
            cand15 = round_to_tick(entry_fill + lock15, tick_size)
            if cand15 > new_sl:
                new_sl = cand15
            new_rung = max(new_rung, 1)
            r15_armed = True

    # Rung 2: Runner lock (+1.50R -> +1.00R) + optional continuous trail
    if mfe_r >= profile.rung2_arm_r:
        lock2 = max(be_buf_pts, profile.rung2_floor_r * opt_risk_pts + cs)
        if peak_bid >= entry_fill + lock2 + tick_size:
            cand2 = round_to_tick(entry_fill + lock2, tick_size)
            if trail_r > 0.0:
                trail_cand = round_to_tick(peak_bid - trail_r * opt_risk_pts, tick_size)
                cand2 = max(cand2, trail_cand)
            if cand2 > new_sl:
                new_sl = cand2
            new_rung = max(new_rung, 2)

    # Rung 2.5: Extended runner lock (+2.00R -> +1.55R)
    if r25_arm > 0.0 and r25_fl > 0.0 and mfe_r >= r25_arm:
        lock25 = max(be_buf_pts, r25_fl * opt_risk_pts + cs)
        if peak_bid >= entry_fill + lock25 + tick_size:
            cand25 = round_to_tick(entry_fill + lock25, tick_size)
            if cand25 > new_sl:
                new_sl = cand25
            new_rung = max(new_rung, 2)
            r25_armed = True

    # Rung 2.75: Pre-target runner lock (+2.50R -> +2.10R)
    if r275_arm > 0.0 and r275_fl > 0.0 and mfe_r >= r275_arm:
        lock275 = max(be_buf_pts, r275_fl * opt_risk_pts + cs)
        if peak_bid >= entry_fill + lock275 + tick_size:
            cand275 = round_to_tick(entry_fill + lock275, tick_size)
            if cand275 > new_sl:
                new_sl = cand275
            new_rung = max(new_rung, 2)
            r275_armed = True

    # Rung 3: Optional 1-tick full-size executable target (+3.00R)
    r3_target = float(getattr(profile, "rung3_target_r", 0.0) or 0.0)
    if r3_target > 0.0:
        tgt_check = live_bid if target_bid is None else float(target_bid)
        rung3_px = round_down_to_tick(
            entry_fill + r3_target * opt_risk_pts, tick_size
        )
        if tgt_check > 0.0 and tgt_check >= rung3_px:
            return "RUNG_3", new_sl, max(new_rung, 2), "EXIT_RUNG3_TARGET"

    if new_rung >= 2 and r275_armed:
        stage = "RUNG_275"
    elif new_rung >= 2 and r25_armed:
        stage = "RUNG_25"
    elif new_rung >= 2:
        stage = "RUNG_2"
    elif new_rung == 1 and r15_armed:
        stage = "RUNG_15"
    elif new_rung == 1:
        stage = "RUNG_1"
    elif r05_armed or (entry_fill > 0.0 and new_sl >= entry_fill):
        stage = "RUNG_05"
    elif r03_armed:
        stage = "RUNG_03"
    else:
        stage = "OPEN_RISK"
    return stage, new_sl, new_rung, None


def check_dead_trade_guard(
    bars_held: int,
    mfe_r: float,
    live_bid: float,
    entry_fill: float,
    opt_risk_pts: float,
    profile: cfg.AssetProfile,
) -> Optional[str]:
    """Unified Dead-Trade Time Guard (disabled when dead_trade_max_bars <= 0)."""
    if (
        profile.dead_trade_max_bars <= 0
        or opt_risk_pts <= 0
        or bars_held < profile.dead_trade_max_bars
    ):
        return None
    if (
        mfe_r < cfg.DEAD_TRADE_MAX_PEAK_R
        and live_bid <= entry_fill - cfg.DEAD_TRADE_LOSS_R * opt_risk_pts
    ):
        return "EXIT_DEAD_TRADE"
    if (
        bars_held >= profile.dead_trade_max_bars + 2
        and mfe_r < cfg.DEAD_TRADE_MAX_PEAK_R
        and live_bid < entry_fill + 0.10 * opt_risk_pts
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
    opt_risk_pts: float = 0.0,
) -> Tuple[Optional[str], float]:
    """Dynamic Microstructure-Aware Profit Lock:
    Only engages on mature Stage 2 runners (active_rung >= 2 and mfe_r >= OFI_EXIT_MIN_MFE_R,
    default 2.50R) so transient bearish OFI blips never choke developing trends below +2.5R.
    Locks OFI_EXIT_TIGHT_KEEP (0.70) strictly below executable_bid.
    """
    if confirmed_peak_bid <= entry_fill:
        return None, prev_floor
    min_ofi_mfe = float(getattr(cfg, "OFI_EXIT_MIN_MFE_R", 2.50))
    if active_rung < 2 or mfe_r < min_ofi_mfe:
        return None, prev_floor
    exhausted = ofi_z <= cfg.OFI_EXIT_EXHAUST_Z and (
        micro_skew_avg <= -0.15 or top3_flow_ratio < 0.55
    )
    if not exhausted:
        return None, prev_floor
    gain = confirmed_peak_bid - entry_fill
    keep_frac = float(getattr(cfg, "OFI_EXIT_TIGHT_KEEP", 0.70))
    stage_name = "STAGE2_OFI_LOCK"
    tight_px = round_to_tick(
        entry_fill + max(be_buf_pts, keep_frac * gain), tick_size
    )
    if executable_bid is not None:
        if executable_bid <= 0:
            return None, prev_floor
        max_safe_sl = round_to_tick(executable_bid - tick_size, tick_size)
        tight_px = min(tight_px, max_safe_sl)
    if tight_px > prev_floor:
        return stage_name, tight_px
    return None, prev_floor


def check_iv_crush_stall(
    bars_held: int,
    mfe_r: float,
    entry_iv: Optional[float],
    live_iv: Optional[float],
    *,
    vega: Optional[float] = None,
    opt_risk_pts: float = 0.0,
) -> Optional[str]:
    """Exits stagnant pre-Rung-1 trades early when live Implied Volatility collapses
    (disabled when IV_CRUSH_EXIT_DROP_PCT <= 0).
    """
    if float(getattr(cfg, "IV_CRUSH_EXIT_DROP_PCT", 0.0) or 0.0) <= 0.0:
        return None
    max_peak_r = float(getattr(cfg, "DEAD_TRADE_MAX_PEAK_R", 0.50))
    if bars_held < 2 or mfe_r >= max_peak_r:
        return None
    if entry_iv is None or live_iv is None or entry_iv <= 0 or live_iv <= 0:
        return None
    if live_iv >= entry_iv:
        return None
    scale = 100.0 if entry_iv <= 1.0 else 1.0
    abs_drop_pts = (entry_iv - live_iv) * scale
    if vega is not None and vega > 0 and opt_risk_pts > 0:
        if abs_drop_pts * float(vega) >= 0.25 * opt_risk_pts:
            return "EXIT_IV_CRUSH_STALL"
        return None
    drop_pct = ((entry_iv - live_iv) / entry_iv) * 100.0
    if (drop_pct >= cfg.IV_CRUSH_EXIT_DROP_PCT and abs_drop_pts >= 2.0) or (
        abs_drop_pts >= 4.0
    ):
        return "EXIT_IV_CRUSH_STALL"
    return None


def describe_exit_milestones(
    pos: m.Position,
    profile: cfg.AssetProfile,
    be_buf_pts: float,
    *,
    cost_slip_pts: float = 0.0,
) -> Dict[str, Any]:
    """Builds exact SSOT exit milestones with hit state and net-after-charges locked INR
    for UI display.
    """
    ep = pos.entry_fill
    rk = pos.opt_risk_pts
    units = pos.total_units
    tick = pos.tick_size
    cs = max(0.0, float(cost_slip_pts))
    items: List[Dict[str, object]] = []

    def _net_locked(floor_px: float) -> float:
        if floor_px <= 0 or units <= 0:
            return 0.0
        fill_px = max(
            tick,
            round_to_tick(floor_px - profile.exit_slip_ticks * tick, tick),
        )
        gross = (fill_px - ep) * units
        sell_chg = compute_order_charges(
            pos.contract.exchange, "SELL", units, fill_px
        )["total"]
        return round(gross - (pos.entry_charges_inr + sell_chg), 2)

    r03_arm = float(getattr(profile, "rung03_arm_r", 0.0) or 0.0)
    r03_fl_r = float(getattr(profile, "rung03_floor_r", -0.30))
    r05_arm = float(getattr(profile, "rung05_arm_r", 0.0) or 0.0)
    r05_fl_r = float(getattr(profile, "rung05_floor_r", -0.10))
    r15_arm = float(getattr(profile, "rung15_arm_r", 0.0) or 0.0)
    r15_fl_r = float(getattr(profile, "rung15_floor_r", 0.0) or 0.0)
    r25_arm = float(getattr(profile, "rung25_arm_r", 0.0) or 0.0)
    r25_fl_r = float(getattr(profile, "rung25_floor_r", 0.0) or 0.0)
    r275_arm = float(getattr(profile, "rung275_arm_r", 0.0) or 0.0)
    r275_fl_r = float(getattr(profile, "rung275_floor_r", 0.0) or 0.0)
    r3_target = float(getattr(profile, "rung3_target_r", 0.0) or 0.0)
    r1_lock = max(be_buf_pts, profile.rung1_floor_r * rk + cs)
    r15_lock = max(be_buf_pts, r15_fl_r * rk + cs)
    r2_lock = max(be_buf_pts, profile.rung2_floor_r * rk + cs)
    r25_lock = max(be_buf_pts, r25_fl_r * rk + cs)
    r275_lock = max(be_buf_pts, r275_fl_r * rk + cs)
    if r03_fl_r < 0.0:
        r03_fl = max(tick, round_to_tick(ep + r03_fl_r * rk, tick))
        s03_trg = round_to_tick(ep + r03_arm * rk, tick)
        r03_lbl = f"Rung 0.3 Shield ({r03_fl_r:+.2f}R)"
    else:
        r03_lock = max(be_buf_pts, r03_fl_r * rk + cs)
        r03_fl = round_to_tick(ep + r03_lock, tick)
        s03_trg = round_to_tick(max(ep + r03_arm * rk, ep + r03_lock + tick), tick)
        r03_lbl = "Rung 0.3 BE Shield"
    if r05_fl_r < 0.0:
        r05_fl = max(tick, round_to_tick(ep + r05_fl_r * rk, tick))
        s05_trg = round_to_tick(ep + r05_arm * rk, tick)
        r05_lbl = f"Rung 0.5 Shield ({r05_fl_r:+.2f}R)"
    else:
        r05_lock = max(be_buf_pts, r05_fl_r * rk + cs)
        r05_fl = round_to_tick(ep + r05_lock, tick)
        s05_trg = round_to_tick(max(ep + r05_arm * rk, ep + r05_lock + tick), tick)
        r05_lbl = "Rung 0.5 BE Shield"
    s1_trg = round_to_tick(max(ep + profile.rung1_arm_r * rk, ep + r1_lock + tick), tick)
    s15_trg = round_to_tick(max(ep + r15_arm * rk, ep + r15_lock + tick), tick)
    s2_trg = round_to_tick(max(ep + profile.rung2_arm_r * rk, ep + r2_lock + tick), tick)
    s25_trg = round_to_tick(max(ep + r25_arm * rk, ep + r25_lock + tick), tick)
    s275_trg = round_to_tick(max(ep + r275_arm * rk, ep + r275_lock + tick), tick)
    tgt_px = round_down_to_tick(ep + r3_target * rk, tick) if r3_target > 0.0 else 0.0
    r1_fl = round_to_tick(ep + r1_lock, tick)
    r15_fl = round_to_tick(ep + r15_lock, tick)
    r2_fl = round_to_tick(ep + r2_lock, tick)
    r25_fl = round_to_tick(ep + r25_lock, tick)
    r275_fl = round_to_tick(ep + r275_lock, tick)
    r3_fl = round_down_to_tick(ep + max(be_buf_pts, r3_target * rk), tick) if r3_target > 0.0 else 0.0
    hit_map = {
        "R0.3": (
            is_profit_locked(pos)
            or pos.exit_stage in ("RUNG_03", "RUNG_05", "RUNG_1", "RUNG_15", "RUNG_2", "RUNG_25", "RUNG_275", "RUNG_3")
            or (r03_fl > 0 and pos.current_opt_sl + 1e-9 >= r03_fl)
        ),
        "R0.5": (
            is_profit_locked(pos)
            or pos.exit_stage in ("RUNG_05", "RUNG_1", "RUNG_15", "RUNG_2", "RUNG_25", "RUNG_275", "RUNG_3")
            or (r05_fl > 0 and pos.current_opt_sl + 1e-9 >= r05_fl)
        ),
        "R1": int(pos.active_rung) >= 1,
        "R1.5": (
            int(pos.active_rung) >= 2
            or pos.exit_stage in ("RUNG_15", "RUNG_2", "RUNG_25", "RUNG_275", "RUNG_3")
            or (int(pos.active_rung) >= 1 and pos.current_opt_sl + 1e-9 >= r15_fl)
        ),
        "R2": int(pos.active_rung) >= 2,
        "R2.5": (
            pos.exit_stage in ("RUNG_25", "RUNG_275", "RUNG_3")
            or (int(pos.active_rung) >= 2 and pos.current_opt_sl + 1e-9 >= r25_fl)
        ),
        "R2.75": (
            pos.exit_stage in ("RUNG_275", "RUNG_3")
            or (int(pos.active_rung) >= 2 and pos.current_opt_sl + 1e-9 >= r275_fl)
        ),
        "R3": int(pos.active_rung) >= 3 or pos.exit_stage == "RUNG_3",
    }
    specs = []
    if r03_arm > 0.0:
        specs.append(("R0.3", r03_lbl, r03_arm, s03_trg, r03_fl))
    if r05_arm > 0.0:
        specs.append(("R0.5", r05_lbl, r05_arm, s05_trg, r05_fl))
    specs.append(("R1", "Rung 1 Floor", profile.rung1_arm_r, s1_trg, r1_fl))
    if r15_arm > 0.0 and r15_fl_r > 0.0:
        specs.append(("R1.5", "Rung 1.5 Floor", r15_arm, s15_trg, r15_fl))
    specs.append(("R2", "Rung 2 Floor", profile.rung2_arm_r, s2_trg, r2_fl))
    if r25_arm > 0.0 and r25_fl_r > 0.0:
        specs.append(("R2.5", "Rung 2.5 Floor", r25_arm, s25_trg, r25_fl))
    if r275_arm > 0.0 and r275_fl_r > 0.0:
        specs.append(("R2.75", "Rung 2.75 Floor", r275_arm, s275_trg, r275_fl))
    if r3_target > 0.0:
        specs.append(("R3", "Rung 3 Target", r3_target, tgt_px, r3_fl))
    for key, lbl, trig_r, trg, fl in specs:
        items.append(
            {
                "key": key,
                "label": lbl,
                "trigger_r": round(trig_r, 2),
                "trigger_px": trg,
                "floor_px": fl,
                "lock_net_inr": _net_locked(fl),
                "hit": bool(hit_map[key]),
            }
        )
    mode = "CONVEX_RUNNER" if r3_target <= 0.0 else "CLASSIC_3RUNG"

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
    objects. STAGE1_OFI_SHIELD sets ofi_shield_armed without incrementing active_rung
    so evaluate_classic_three_rung can still upgrade to rung1_floor_r (+0.25R).
    """
    if not bool(getattr(opt_micro, "ofi_ready", True)):
        return None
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
        opt_risk_pts=float(getattr(pos, "opt_risk_pts", 0.0)),
    )
    if dyn_stage is not None and dyn_sl > float(getattr(pos, "current_opt_sl", 0.0)):
        pos.exit_stage = dyn_stage
        pos.current_opt_sl = dyn_sl
        pos.ofi_shield_armed = True
        return dyn_stage
    return None


def check_sl_breach_tick(
    pos: Any,
    live_bid: float,
    profile: cfg.AssetProfile,
    underlying_healthy: bool,
    repeated_stub: bool,
    *,
    underlying_stale: bool = False,
) -> bool:
    """Increments sl_breach_ticks on non-stub breach and returns True when stop
    triggers.
    """
    cur_ticks = int(getattr(pos, "sl_breach_ticks", 0)) + 1
    pos.sl_breach_ticks = cur_ticks
    is_locked = is_profit_locked(pos)
    req_ticks = (
        int(getattr(cfg, "PROFIT_LOCK_CONFIRM_TICKS", 1))
        if is_locked
        else profile.opt_stop_confirm_ticks
    )
    deep_breach = is_deep_sl_breach(
        live_bid,
        float(getattr(pos, "current_opt_sl", 0.0)),
        float(getattr(pos, "opt_risk_pts", 0.0)),
        float(getattr(pos, "entry_fill", 0.0)),
        underlying_healthy and not repeated_stub,
        underlying_stale=underlying_stale and not repeated_stub,
    )
    return cur_ticks >= req_ticks or deep_breach


def apply_stagnation_tighten_to_pos(
    pos: Any,
    live_bid: float,
    profile: cfg.AssetProfile,
    *,
    holding_trend: bool = False,
    u_ofi_z: Optional[float] = None,
) -> bool:
    """Shared 5m bar-close stagnation SL tighten for live Position and ShadowPosition,
    preserving >= 0.30R breathing room below live_bid and pausing while trend holds.
    """
    bars_since_peak = int(getattr(pos, "bars_since_peak", 0)) + 1
    pos.bars_since_peak = bars_since_peak
    if holding_trend and (u_ofi_z is None or u_ofi_z >= 0.0):
        return False
    active_rung = int(getattr(pos, "active_rung", 0))
    cur_sl = float(getattr(pos, "current_opt_sl", 0.0))
    tick_size = float(getattr(pos, "tick_size", 0.05))
    opt_risk_pts = float(getattr(pos, "opt_risk_pts", 0.0))
    if (
        profile.stagnation_tighten_bars > 0
        and active_rung >= 1
        and bars_since_peak >= profile.stagnation_tighten_bars
        and live_bid > cur_sl
    ):
        cand_sl = round_to_tick((cur_sl + live_bid) / 2.0, tick_size)
        if opt_risk_pts > 0:
            max_allowed = round_to_tick(live_bid - 0.30 * opt_risk_pts, tick_size)
            cand_sl = min(cand_sl, max_allowed)
        if cand_sl > cur_sl:
            pos.current_opt_sl = cand_sl
            return True
    return False


def resolve_sl_exit_reason(pos: Any, profile: cfg.AssetProfile) -> str:
    """Shared stop-loss exit reason classifier for live and shadow positions."""
    del profile
    if pos.active_rung == 0:
        if bool(getattr(pos, "ofi_shield_armed", False)):
            return "EXIT_OFI_SHIELD"
        if is_profit_locked(pos) or getattr(pos, "exit_stage", "") == "RUNG_05":
            return "EXIT_RUNG05_FLOOR"
        if getattr(pos, "exit_stage", "") == "RUNG_03":
            return "EXIT_RUNG03_FLOOR"
        return "EXIT_OPT_SL"
    if pos.exit_stage in ("STAGE2_OFI_LOCK", "STAGE1_OFI_TRAIL"):
        return "EXIT_OFI_PROFIT_LOCK"
    if pos.active_rung == 1 and pos.exit_stage == "RUNG_15":
        return "EXIT_RUNG15_FLOOR"
    if pos.active_rung >= 2 and pos.exit_stage == "RUNG_275":
        return "EXIT_RUNG275_FLOOR"
    if pos.active_rung >= 2 and pos.exit_stage == "RUNG_25":
        return "EXIT_RUNG25_FLOOR"
    return f"EXIT_RUNG{pos.active_rung}_FLOOR"


def capture_entry_iv(pos: Any, opt_micro: Any) -> None:
    """Populates pos.entry_iv once from option microstructure when available."""
    if (
        pos.entry_iv is None
        and opt_micro is not None
        and getattr(opt_micro, "iv", None)
    ):
        pos.entry_iv = float(opt_micro.iv)


def evaluate_mcx_shadow_exits(
    pos: Any,
    live_bid: float,
    now: Any,
    *,
    opt_micro: Optional[Any] = None,
    live_iv: Optional[float] = None,
) -> Dict[str, Dict[str, Any]]:
    """MCX-only read-only SHADOW counterfactual exit evaluator (Pillar 1).

    Records first-trigger snapshots into pos.entry_telemetry["mcx_shadow_exits"]
    strictly when mfe_r < DEAD_TRADE_MAX_PEAK_R (0.50R) and not profit-locked.
    Never mutates current_opt_sl, active_rung, exit_stage, or live exit decisions.
    Returns only the newly triggered rules on this evaluation.
    """
    if live_bid <= 0.0 or is_profit_locked(pos):
        return {}
    max_peak_r = float(getattr(cfg, "DEAD_TRADE_MAX_PEAK_R", 0.50))
    mfe_r = float(getattr(pos, "mfe_r", 0.0))
    if mfe_r >= max_peak_r:
        return {}

    telem = getattr(pos, "entry_telemetry", None)
    if not isinstance(telem, dict):
        return {}
    existing = telem.get("mcx_shadow_exits")
    if not isinstance(existing, dict):
        existing = {}

    raw_entry_iv = telem.get("opt_iv")
    if raw_entry_iv is None or float(raw_entry_iv) <= 0.0:
        raw_entry_iv = getattr(pos, "entry_iv", None)
    entry_iv = float(raw_entry_iv) if (raw_entry_iv is not None and float(raw_entry_iv) > 0.0) else None

    cur_iv: Optional[float] = None
    if live_iv is not None and float(live_iv) > 0.0:
        cur_iv = float(live_iv)
    elif opt_micro is not None:
        m_iv = getattr(opt_micro, "iv", None)
        if m_iv is not None and float(m_iv) > 0.0:
            cur_iv = float(m_iv)

    iv_drop_pp: Optional[float] = None
    iv_drop_pct: Optional[float] = None
    triggered_rules: List[str] = []

    if entry_iv is not None and cur_iv is not None and cur_iv < entry_iv:
        scale = 100.0 if entry_iv <= 1.0 else 1.0
        iv_drop_pp = (entry_iv - cur_iv) * scale
        iv_drop_pct = ((entry_iv - cur_iv) / entry_iv) * 100.0
        for pp_tier in getattr(cfg, "MCX_SHADOW_IV_CRUSH_PP_TIERS", (0.50, 1.00)):
            if iv_drop_pp >= float(pp_tier):
                triggered_rules.append(
                    f"SHADOW_IV_CRUSH_{int(round(float(pp_tier) * 10)):02d}PP"
                )
        for pct_tier in getattr(cfg, "MCX_SHADOW_IV_CRUSH_PCT_TIERS", (2.0, 3.0)):
            if iv_drop_pct >= float(pct_tier):
                triggered_rules.append(
                    f"SHADOW_IV_CRUSH_{int(round(float(pct_tier)))}PCT"
                )

    ofi_z: Optional[float] = None
    if opt_micro is not None and bool(getattr(opt_micro, "ofi_ready", False)):
        ofi_z = float(getattr(opt_micro, "ofi_z", 0.0))
        ofi_thresh = float(getattr(cfg, "MCX_SHADOW_FLOW_OFI_Z", -1.50))
        if ofi_z <= ofi_thresh:
            triggered_rules.append("SHADOW_FLOW_OFI_EXHAUST")

    if not triggered_rules:
        return {}

    ts_iso = now.isoformat() if hasattr(now, "isoformat") else str(now)
    bars_held = int(getattr(pos, "bars_held", 0))
    newly_triggered: Dict[str, Dict[str, Any]] = {}
    for rule_name in triggered_rules:
        if rule_name in existing:
            continue
        snap_rec: Dict[str, Any] = {
            "trigger_ts": ts_iso,
            "trigger_bid": round(float(live_bid), 4),
            "mfe_r": round(mfe_r, 4),
            "bars_held": bars_held,
            "entry_iv": round(entry_iv, 4) if entry_iv is not None else None,
            "live_iv": round(cur_iv, 4) if cur_iv is not None else None,
            "iv_drop_pp": round(iv_drop_pp, 4) if iv_drop_pp is not None else None,
            "iv_drop_pct": round(iv_drop_pct, 2) if iv_drop_pct is not None else None,
            "ofi_z": round(ofi_z, 3) if ofi_z is not None else None,
        }
        existing[rule_name] = snap_rec
        newly_triggered[rule_name] = snap_rec

    if newly_triggered:
        telem["mcx_shadow_exits"] = existing
    return newly_triggered

