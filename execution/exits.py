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
from core.pricing import compute_order_charges, round_to_tick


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
        (2.0 + exit_slip_ticks) * tick_size,
        chg_pts + (1.0 + exit_slip_ticks) * tick_size,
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
) -> Tuple[str, float, int, Optional[str]]:
    """Retail all-lots-together R-rung ladder (R0.5 BE Shield -> R1 -> R1.5 ->
    R2 + continuous trail -> R3 1-tick full-size target).
    Always ratchets floors BEFORE checking Rung 3 so a target spike or unfilled
    target order can never skip locking R1/R1.5/R2.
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
    new_sl = cur_sl
    new_rung = active_rung
    r05_armed = False
    r15_armed = False

    r05_arm = float(getattr(profile, "rung05_arm_r", 0.50))
    r15_arm = float(getattr(profile, "rung15_arm_r", 1.15))
    r15_fl = float(getattr(profile, "rung15_floor_r", 0.70))
    trail_r = float(getattr(profile, "post_rung2_trail_r", 0.45))

    # Rung 0.5: Cost-aware breakeven shield (closes Zone A dead zone)
    if mfe_r >= r05_arm and new_rung < 1:
        r05_cushion = max(2.0 * tick_size, 0.10 * opt_risk_pts)
        if peak_bid >= entry_fill + be_buf_pts + r05_cushion:
            cand05 = round_to_tick(entry_fill + be_buf_pts, tick_size)
            if cand05 > new_sl:
                new_sl = cand05
            r05_armed = True

    # Rung 1: Base profit lock
    if mfe_r >= profile.rung1_arm_r and new_rung < 1:
        r1_cushion = max(2.0 * tick_size, 0.15 * opt_risk_pts)
        if peak_bid >= entry_fill + be_buf_pts + r1_cushion:
            lock_pts = max(be_buf_pts, profile.rung1_floor_r * opt_risk_pts)
            cand1 = round_to_tick(entry_fill + lock_pts, tick_size)
            if cand1 > new_sl:
                new_sl = cand1
            new_rung = 1

    # Rung 1.5: Mid-runner lock (closes Zone B dead zone)
    if mfe_r >= r15_arm and new_rung < 2:
        lock15 = max(be_buf_pts, r15_fl * opt_risk_pts)
        cand15 = round_to_tick(entry_fill + lock15, tick_size)
        if cand15 > new_sl:
            new_sl = cand15
        new_rung = max(new_rung, 1)
        r15_armed = True

    # Rung 2 + continuous post-Rung-2 trail (closes Zone C dead zone)
    if mfe_r >= profile.rung2_arm_r:
        lock2 = max(be_buf_pts, profile.rung2_floor_r * opt_risk_pts)
        cand2 = round_to_tick(entry_fill + lock2, tick_size)
        if trail_r > 0.0:
            trail_cand = round_to_tick(peak_bid - trail_r * opt_risk_pts, tick_size)
            cand2 = max(cand2, trail_cand)
        if cand2 > new_sl:
            new_sl = cand2
        new_rung = max(new_rung, 2)

    # Rung 3: 1-tick full-size executable target (never skips floor ratcheting)
    tgt_check = live_bid if target_bid is None else float(target_bid)
    rung3_px = round_to_tick(
        entry_fill + profile.rung3_target_r * opt_risk_pts, tick_size
    )
    if tgt_check > 0.0 and tgt_check >= rung3_px:
        return "RUNG_3", new_sl, max(new_rung, 2), "EXIT_RUNG3_TARGET"

    if new_rung >= 2:
        stage = "RUNG_2"
    elif new_rung == 1 and r15_armed:
        stage = "RUNG_15"
    elif new_rung == 1:
        stage = "RUNG_1"
    elif r05_armed or (entry_fill > 0.0 and new_sl >= entry_fill):
        stage = "RUNG_05"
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
    """Unified Dead-Trade Time Guard: exits stagnant losers and slow-bleed rot
    before theta bleed compounds.
    """
    if opt_risk_pts <= 0 or bars_held < profile.dead_trade_max_bars:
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
    - Mid-zone G2R Shield (active_rung == 0 and mfe_r >= 0.45): arms cost-aware
      breakeven floor with min_cushion and executable_bid guard.
    - Rung-1 runner trail (active_rung == 1 and mfe_r >= 1.05): locks 65% of gain
      strictly below executable_bid so Rung-1->Rung-2 dead zone cannot give back 0.95R.
    - Stage 2 runners (active_rung >= 2): tightens stop floor to OFI_EXIT_TIGHT_KEEP
      (85%) strictly below executable_bid so it never triggers an instant 1-tick dump.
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
        min_cushion = (
            max(2.0 * tick_size, 0.15 * opt_risk_pts)
            if opt_risk_pts > 0
            else 2.0 * tick_size
        )
        if mfe_r < 0.45 or confirmed_peak_bid < entry_fill + be_buf_pts + min_cushion:
            return None, prev_floor
        if executable_bid is not None and (
            executable_bid <= 0 or executable_bid < shield_px + tick_size
        ):
            return None, prev_floor
        if shield_px > prev_floor:
            return "STAGE1_OFI_SHIELD", shield_px
        return None, prev_floor
    if active_rung == 1:
        if mfe_r < 1.05:
            return None, prev_floor
        keep_frac = min(0.65, cfg.OFI_EXIT_TIGHT_KEEP)
        stage_name = "STAGE1_OFI_TRAIL"
    else:
        keep_frac = cfg.OFI_EXIT_TIGHT_KEEP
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
    materially (vega-scaled when available, or percentage + absolute vol-point drop).
    """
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
        fill_px = max(
            tick,
            round_to_tick(floor_px - profile.exit_slip_ticks * tick, tick),
        )
        gross = (fill_px - ep) * units
        sell_chg = compute_order_charges(
            pos.contract.exchange, "SELL", units, fill_px
        )["total"]
        return round(gross - (pos.entry_charges_inr + sell_chg), 2)

    r05_arm = float(getattr(profile, "rung05_arm_r", 0.50))
    r15_arm = float(getattr(profile, "rung15_arm_r", 1.15))
    r15_fl_r = float(getattr(profile, "rung15_floor_r", 0.70))
    r05_cushion = max(2.0 * tick, 0.10 * rk)
    r1_cushion = max(2.0 * tick, 0.15 * rk)
    s05_trg = round_to_tick(
        max(ep + r05_arm * rk, ep + be_buf_pts + r05_cushion), tick
    )
    s1_trg = round_to_tick(
        max(ep + profile.rung1_arm_r * rk, ep + be_buf_pts + r1_cushion), tick
    )
    s15_trg = round_to_tick(ep + r15_arm * rk, tick)
    s2_trg = round_to_tick(ep + profile.rung2_arm_r * rk, tick)
    tgt_px = round_to_tick(ep + profile.rung3_target_r * rk, tick)
    r05_fl = round_to_tick(ep + be_buf_pts, tick)
    r1_fl = round_to_tick(ep + max(be_buf_pts, profile.rung1_floor_r * rk), tick)
    r15_fl = round_to_tick(ep + max(be_buf_pts, r15_fl_r * rk), tick)
    r2_fl = round_to_tick(ep + max(be_buf_pts, profile.rung2_floor_r * rk), tick)
    r3_fl = round_to_tick(ep + max(be_buf_pts, profile.rung3_target_r * rk), tick)
    hit_map = {
        "R0.5": is_profit_locked(pos),
        "R1": int(pos.active_rung) >= 1,
        "R1.5": (
            int(pos.active_rung) >= 2
            or pos.exit_stage in ("RUNG_15", "RUNG_2", "RUNG_3")
            or (int(pos.active_rung) >= 1 and pos.current_opt_sl + 1e-9 >= r15_fl)
        ),
        "R2": int(pos.active_rung) >= 2,
        "R3": int(pos.active_rung) >= 3 or pos.exit_stage == "RUNG_3",
    }
    for key, lbl, trig_r, trg, fl in (
        ("R0.5", "Rung 0.5 BE Shield", r05_arm, s05_trg, r05_fl),
        ("R1", "Rung 1 Floor", profile.rung1_arm_r, s1_trg, r1_fl),
        ("R1.5", "Rung 1.5 Floor", r15_arm, s15_trg, r15_fl),
        ("R2", "Rung 2 + Trail", profile.rung2_arm_r, s2_trg, r2_fl),
        ("R3", "Rung 3 Target", profile.rung3_target_r, tgt_px, r3_fl),
    ):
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
        if dyn_stage == "STAGE1_OFI_SHIELD":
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
    if pos.active_rung == 0:
        if bool(getattr(pos, "ofi_shield_armed", False)):
            return "EXIT_OFI_SHIELD"
        if is_profit_locked(pos):
            return "EXIT_RUNG05_FLOOR"
        return "EXIT_OPT_SL"
    if pos.exit_stage in ("STAGE2_OFI_LOCK", "STAGE1_OFI_TRAIL"):
        return "EXIT_OFI_PROFIT_LOCK"
    if pos.active_rung == 1 and pos.exit_stage == "RUNG_15":
        return "EXIT_RUNG15_FLOOR"
    return f"EXIT_RUNG{pos.active_rung}_FLOOR"


def capture_entry_iv(pos: Any, opt_micro: Any) -> None:
    """Populates pos.entry_iv once from option microstructure when available."""
    if (
        pos.entry_iv is None
        and opt_micro is not None
        and getattr(opt_micro, "iv", None)
    ):
        pos.entry_iv = float(opt_micro.iv)
