"""
execution/exits.py — Pure stateless exit, profit-lock, day-floor, and micro-stub math
shared identically
by PositionManager, RiskManager, ShadowLab, ShadowEvaluator, and the Dashboard (zero
import cycles).
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Tuple

from core import config as cfg
from core import models as m
from core.pricing import (
    compute_order_charges,
    round_down_to_tick,
    round_to_tick,
    round_up_to_tick,
)

log = logging.getLogger("expansion.exits")


def compute_be_buf_pts(
    entry_charges_inr: float,
    est_sell_charges_inr: float,
    total_units: int,
    tick_size: float,
    *,
    lots: int = 1,
    book_walk_pts: float = 0.0,
) -> float:
    """Single source of truth for exact cost-aware breakeven buffer:
    round-trip charges + depth book-walk + additive exit SL slippage buffer,
    rounded UP to the nearest valid tick so BE floors never round down into a loss.
    """
    del lots
    rt_chg = max(0.0, float(entry_charges_inr) + float(est_sell_charges_inr))
    chg_pts = rt_chg / max(1, int(total_units))
    walk_pts = max(0.0, float(book_walk_pts))
    t = max(0.0, float(tick_size))
    slip_ticks = max(0, int(getattr(cfg, "PAPER_SLIPPAGE_TICKS_EXIT_SL", 2)))
    slip_pts = float(slip_ticks) * t
    raw_buf = chg_pts + walk_pts + slip_pts
    if t > 0.0:
        return round_up_to_tick(max(2.0 * t, raw_buf), t)
    return raw_buf


def evaluate_ofi_profit_lock(
    entry_fill: float,
    peak_bid: float,
    opt_risk_pts: float,
    opt_ofi_z: Optional[float],
    top3_flow_ratio: Optional[float],
    evap_ratio: float,
    cur_sl: float,
    tick_size: float,
    *,
    arm_r: Optional[float] = None,
    ofi_thresh: float = -0.50,
    trail_r: float = 0.25,
    ofi_ready: bool = True,
) -> Optional[float]:
    """Pure profit-lock helper: returns a tightened SL price when MFE >= arm_r and live
    option orderbook flow turns hostile (negative OFI z-score + thin top-3 bid/ask ratio).
    """
    if opt_risk_pts <= 0.0 or entry_fill <= 0.0 or peak_bid <= entry_fill or tick_size <= 0.0:
        return None
    if not ofi_ready or opt_ofi_z is None or top3_flow_ratio is None:
        return None
    eff_arm = (
        float(getattr(cfg, "OFI_PROFIT_LOCK_ARM_R", 0.90))
        if arm_r is None
        else float(arm_r)
    )
    mfe_r = (peak_bid - entry_fill) / opt_risk_pts
    if mfe_r < eff_arm:
        return None
    if float(opt_ofi_z) >= float(ofi_thresh) or float(top3_flow_ratio) >= float(evap_ratio):
        return None
    raw_sl = min(peak_bid - tick_size, peak_bid - float(trail_r) * opt_risk_pts)
    if raw_sl <= tick_size:
        return None
    cand = round_to_tick(raw_sl, tick_size)
    return cand if cand > cur_sl + 1e-9 else None


def is_profit_locked(pos: Any) -> bool:
    """Single source of truth for whether a position's stop is locked at or above
    entry (Rung >= 1 or stop at/above entry fill).
    """
    if int(getattr(pos, "active_rung", 0)) >= 1:
        return True
    entry = float(getattr(pos, "entry_fill", 0.0))
    cur_sl = float(getattr(pos, "current_opt_sl", getattr(pos, "cur_sl", 0.0)))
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
    units: int = 0,
) -> Tuple[str, float, int, Optional[str]]:
    """Retail all-lots-together monotonic R-ladder:
    R0.3 Loss Shield -> optional bridged extra_rungs (e.g. R0.55 BE, R1.15, R1.30)
    -> R1 Floor -> R2 Floor + optional pure R-multiple Gear-1 trail -> R3 target.
    Always ratchets floors BEFORE checking Rung 3 so a target spike or unfilled
    target order can never skip locking intermediate rungs.
    """
    if opt_risk_pts <= 0 or live_bid <= 0:
        stage0 = f"RUNG_{active_rung}" if active_rung > 0 else "OPEN_RISK"
        return stage0, cur_sl, active_rung, None

    mfe_r = max(0.0, (peak_bid - entry_fill) / opt_risk_pts)
    new_sl = cur_sl
    new_rung = active_rung
    r03_armed = False
    extra_be_armed = False

    r03_arm = float(getattr(profile, "rung03_arm_r", 0.0) or 0.0)
    r03_fl = float(getattr(profile, "rung03_floor_r", -0.30))
    trail_r = float(getattr(profile, "post_rung2_trail_r", 0.0))
    raw_extra = getattr(profile, "extra_rungs", ()) or ()
    sorted_extra: List[Tuple[float, float]] = []
    for item in raw_extra:
        try:
            arm_r, fl_r = float(item[0]), float(item[1])
        except (TypeError, ValueError, IndexError) as exc:
            log.debug("Skipping malformed extra_rungs item %r: %s", item, exc)
            continue
        if arm_r > 0.0:
            sorted_extra.append((arm_r, fl_r))
    sorted_extra.sort(key=lambda pair: pair[0])

    # Guaranteed net-positive minimum lock for any positive floor (charges + exit slip + 2-tick cushion)
    min_green_lock_pts = be_buf_pts + 2.0 * tick_size

    # Rung 0.3: Early loss-reduction shield (e.g. +0.30R -> -0.30R or positive BE lock)
    if r03_arm > 0.0 and mfe_r >= r03_arm and new_rung < 1:
        if r03_fl < 0.0:
            cand03 = max(tick_size, round_to_tick(entry_fill + r03_fl * opt_risk_pts, tick_size))
            if peak_bid >= cand03 + tick_size:
                if cand03 > new_sl:
                    new_sl = cand03
                r03_armed = True
        else:
            r03_cushion = max(2.0 * tick_size, 0.10 * opt_risk_pts)
            lock03 = max(min_green_lock_pts, r03_fl * opt_risk_pts)
            if peak_bid >= entry_fill + max(min_green_lock_pts + r03_cushion, lock03 + tick_size):
                cand03 = round_to_tick(entry_fill + lock03, tick_size)
                if cand03 > new_sl:
                    new_sl = cand03
                extra_be_armed = True

    # Rung 1: Base profit lock (do not gate on new_rung < 1 so pre-R1 extra rungs
    # can never prevent R1 promotion and floor ratchet).
    if mfe_r >= profile.rung1_arm_r:
        lock_pts = max(min_green_lock_pts, profile.rung1_floor_r * opt_risk_pts)
        if peak_bid >= entry_fill + lock_pts + tick_size:
            cand1 = round_to_tick(entry_fill + lock_pts, tick_size)
            if cand1 > new_sl:
                new_sl = cand1
            new_rung = max(new_rung, 1)

    # Rung 2: Runner lock + pure R-multiple Gear-1 trail (0.35R -> 0.20R >= 2.0R -> 0.15R >= 3.0R MFE)
    if mfe_r >= profile.rung2_arm_r:
        lock2 = max(min_green_lock_pts, profile.rung2_floor_r * opt_risk_pts)
        if peak_bid >= entry_fill + lock2 + tick_size:
            cand2 = round_to_tick(entry_fill + lock2, tick_size)
            if trail_r > 0.0:
                tight_mfe = float(getattr(cfg, "POST_RUNG2_TRAIL_TIGHT_MFE_R", 2.00))
                tight_r = float(getattr(cfg, "POST_RUNG2_TRAIL_TIGHT_R", 0.20))
                ultra_mfe = float(getattr(cfg, "POST_RUNG2_TRAIL_ULTRA_MFE_R", 3.00))
                ultra_r = float(getattr(cfg, "POST_RUNG2_TRAIL_ULTRA_TIGHT_R", 0.15))
                if mfe_r >= ultra_mfe:
                    eff_trail_r = min(trail_r, tight_r, ultra_r)
                elif mfe_r >= tight_mfe:
                    eff_trail_r = min(trail_r, tight_r)
                else:
                    eff_trail_r = trail_r
                trail_dist = eff_trail_r * opt_risk_pts
                trail_cand = round_to_tick(peak_bid - trail_dist, tick_size)
                cand2 = max(cand2, trail_cand)
            if cand2 > new_sl:
                new_sl = cand2
            new_rung = max(new_rung, 2)

    # Intermediate bridged rungs (monotonic ratchet; positive floors lock strictly
    # net-positive profit via min_green_lock_pts without advancing active_rung past R1/R2).
    for arm_r, fl_r in sorted_extra:
        if mfe_r < arm_r:
            continue
        if fl_r >= 0.0:
            lock_ex = max(min_green_lock_pts, fl_r * opt_risk_pts)
            if peak_bid >= entry_fill + lock_ex + tick_size:
                cand_ex = round_to_tick(entry_fill + lock_ex, tick_size)
                if cand_ex > new_sl:
                    new_sl = cand_ex
                extra_be_armed = True
        else:
            cand_ex = max(tick_size, round_to_tick(entry_fill + fl_r * opt_risk_pts, tick_size))
            if peak_bid >= cand_ex + tick_size:
                if cand_ex > new_sl:
                    new_sl = cand_ex
                r03_armed = True

    if new_rung >= 2:
        stage = "RUNG_2"
    elif new_rung == 1:
        stage = "RUNG_1"
    elif extra_be_armed or (entry_fill > 0.0 and new_sl >= entry_fill):
        stage = "RUNG_05"
    elif r03_armed:
        stage = "RUNG_03"
    else:
        stage = "OPEN_RISK"

    # Rung 3: Optional 1-tick full-size executable target (do not promote active_rung
    # to 3 until the closing fill completes, so an unfilled touch never mislabels a
    # subsequent R2 floor stop as EXIT_RUNG3_FLOOR).
    r3_target = float(getattr(profile, "rung3_target_r", 0.0) or 0.0)
    if r3_target > 0.0:
        tgt_check = live_bid if target_bid is None else float(target_bid)
        rung3_px = round_down_to_tick(
            entry_fill + r3_target * opt_risk_pts, tick_size
        )
        if tgt_check > 0.0 and tgt_check >= rung3_px:
            return stage, new_sl, new_rung, "EXIT_RUNG3_TARGET"

    return stage, new_sl, new_rung, None



def describe_exit_milestones(
    pos: m.Position,
    profile: cfg.AssetProfile,
    be_buf_pts: float,
) -> Dict[str, Any]:
    """Builds exact SSOT 4-stage exit milestones with hit state and net-after-charges
    locked INR for UI display.
    """
    ep = pos.entry_fill
    rk = pos.opt_risk_pts
    units = pos.total_units
    tick = pos.tick_size
    items: List[Dict[str, object]] = []

    def _net_locked(floor_px: float) -> float:
        if floor_px <= 0 or units <= 0:
            return 0.0
        fill_px = max(tick, round_to_tick(floor_px, tick))
        gross = (fill_px - ep) * units
        sell_chg = compute_order_charges(
            pos.contract.exchange, "SELL", units, fill_px
        )["total"]
        return round(gross - (pos.entry_charges_inr + sell_chg), 2)

    r03_arm = float(getattr(profile, "rung03_arm_r", 0.0) or 0.0)
    r03_fl_r = float(getattr(profile, "rung03_floor_r", -0.30))
    r3_target = float(getattr(profile, "rung3_target_r", 0.0) or 0.0)
    trail_r = float(getattr(profile, "post_rung2_trail_r", 0.0) or 0.0)
    r2_eff_r = (
        max(profile.rung2_floor_r, profile.rung2_arm_r - trail_r)
        if trail_r > 0.0
        else profile.rung2_floor_r
    )
    min_green_lock = be_buf_pts + 2.0 * tick
    r1_lock = max(min_green_lock, profile.rung1_floor_r * rk)
    r2_lock = max(min_green_lock, r2_eff_r * rk)
    if r03_fl_r < 0.0:
        r03_fl = max(tick, round_to_tick(ep + r03_fl_r * rk, tick))
        s03_trg = round_to_tick(ep + r03_arm * rk, tick)
        r03_lbl = f"Rung 0.3 Shield ({r03_fl_r:+.2f}R)"
    else:
        r03_lock = max(min_green_lock, r03_fl_r * rk)
        r03_fl = round_to_tick(ep + r03_lock, tick)
        s03_trg = round_to_tick(max(ep + r03_arm * rk, ep + r03_lock + tick), tick)
        r03_lbl = "Rung 0.3 BE Shield"
    s1_trg = round_to_tick(max(ep + profile.rung1_arm_r * rk, ep + r1_lock + tick), tick)
    s2_trg = round_to_tick(max(ep + profile.rung2_arm_r * rk, ep + r2_lock + tick), tick)
    tgt_px = round_down_to_tick(ep + r3_target * rk, tick) if r3_target > 0.0 else 0.0
    r1_fl = round_to_tick(ep + r1_lock, tick)
    r2_fl = round_to_tick(ep + r2_lock, tick)
    r3_fl = round_down_to_tick(ep + max(min_green_lock, r3_target * rk), tick) if r3_target > 0.0 else 0.0
    hit_map: Dict[str, bool] = {
        "R0.3": (
            is_profit_locked(pos)
            or pos.exit_stage in ("RUNG_03", "RUNG_05", "RUNG_1", "RUNG_2", "RUNG_3")
            or (r03_fl > 0 and pos.current_opt_sl + 1e-9 >= r03_fl)
        ),
        "R1": int(pos.active_rung) >= 1,
        "R2": int(pos.active_rung) >= 2,
        "R3": int(pos.active_rung) >= 3 or pos.exit_stage == "RUNG_3",
    }
    specs: List[Tuple[str, str, float, float, float]] = []
    if r03_arm > 0.0:
        specs.append(("R0.3", r03_lbl, r03_arm, s03_trg, r03_fl))
    specs.append(("R1", "Rung 1 Floor", profile.rung1_arm_r, s1_trg, r1_fl))
    specs.append(("R2", "Rung 2 Floor", profile.rung2_arm_r, s2_trg, r2_fl))
    for item in getattr(profile, "extra_rungs", ()) or ():
        try:
            arm_r, fl_r = float(item[0]), float(item[1])
        except (TypeError, ValueError, IndexError) as exc:
            log.debug("Skipping malformed extra_rungs milestone %r: %s", item, exc)
            continue
        if arm_r <= 0.0:
            continue
        ex_key = f"R{arm_r:g}"
        if fl_r >= 0.0:
            ex_lock = max(min_green_lock, fl_r * rk)
            ex_fl = round_to_tick(ep + ex_lock, tick)
            ex_trg = round_to_tick(max(ep + arm_r * rk, ep + ex_lock + tick), tick)
            ex_lbl = (
                f"Rung {arm_r:g} BE Shield"
                if arm_r < profile.rung1_arm_r
                else f"Rung {arm_r:g} Mid Lock"
            )
        else:
            ex_fl = max(tick, round_to_tick(ep + fl_r * rk, tick))
            ex_trg = round_to_tick(ep + arm_r * rk, tick)
            ex_lbl = f"Rung {arm_r:g} Shield ({fl_r:+.2f}R)"
        hit_map[ex_key] = bool(
            int(pos.active_rung) >= 2
            or (
                pos.mfe_r + 1e-9 >= arm_r
                and ex_fl > 0
                and pos.current_opt_sl + 1e-9 >= ex_fl
            )
        )
        specs.append((ex_key, ex_lbl, arm_r, ex_trg, ex_fl))
    specs.sort(key=lambda sp: sp[2])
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
                "hit": bool(hit_map.get(key, False)),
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



def resolve_sl_exit_reason(pos: Any, profile: cfg.AssetProfile) -> str:
    """Shared stop-loss exit reason classifier for live and shadow positions."""
    del profile
    active_rung = int(getattr(pos, "active_rung", 0))
    stage = str(getattr(pos, "exit_stage", ""))
    if active_rung == 0:
        if stage == "RUNG_05":
            return "EXIT_RUNG05_FLOOR"
        if stage == "RUNG_03":
            return "EXIT_RUNG03_FLOOR"
        return "EXIT_OPT_SL"
    return f"EXIT_RUNG{active_rung}_FLOOR"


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


def evaluate_shadow_ofi_profit_lock(
    pos: Any,
    live_bid: float,
    now: Any,
    *,
    opt_micro: Optional[Any],
    profile: cfg.AssetProfile,
    arm_r: Optional[float] = None,
) -> bool:
    """Read-only shadow counterfactual logger for EXIT_OFI_PROFIT_LOCK across all 10
    instruments. Records the first trigger into pos.entry_telemetry["shadow_ofi_lock"]
    without ever mutating current_opt_sl or live exits.
    """
    if live_bid <= 0.0 or opt_micro is None:
        return False
    telem = getattr(pos, "entry_telemetry", None)
    if not isinstance(telem, dict) or isinstance(telem.get("shadow_ofi_lock"), dict):
        return False
    cand_sl = evaluate_ofi_profit_lock(
        entry_fill=float(getattr(pos, "entry_fill", 0.0)),
        peak_bid=float(getattr(pos, "peak_bid", 0.0)),
        opt_risk_pts=float(getattr(pos, "opt_risk_pts", 0.0)),
        opt_ofi_z=getattr(opt_micro, "ofi_z", None),
        top3_flow_ratio=getattr(opt_micro, "top3_flow_ratio", None),
        evap_ratio=float(getattr(profile, "evaporating_bid_ratio", 0.40)),
        cur_sl=float(getattr(pos, "current_opt_sl", 0.0)),
        tick_size=float(getattr(pos, "tick_size", 0.05)),
        arm_r=arm_r,
        ofi_ready=bool(getattr(opt_micro, "ofi_ready", False)),
    )
    if cand_sl is None:
        return False
    ts_iso = now.isoformat() if hasattr(now, "isoformat") else str(now)
    telem["shadow_ofi_lock"] = {
        "trigger_ts": ts_iso,
        "trigger_bid": round(float(live_bid), 4),
        "tightened_sl": round(float(cand_sl), 4),
        "mfe_r": round(float(getattr(pos, "mfe_r", 0.0)), 4),
        "opt_ofi_z": round(float(getattr(opt_micro, "ofi_z", 0.0)), 3),
        "top3_flow_ratio": round(float(getattr(opt_micro, "top3_flow_ratio", 0.0)), 3),
        "arm_r": round(
            float(getattr(cfg, "OFI_PROFIT_LOCK_ARM_R", 0.90))
            if arm_r is None
            else float(arm_r),
            2,
        ),
    }
    return True

