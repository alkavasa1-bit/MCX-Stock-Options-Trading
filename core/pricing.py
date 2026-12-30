"""Pure pricing, tick-rounding, statutory charge, and order-book valuation helpers."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
import math
from typing import Dict, Optional

from core import config as cfg
from core import models as m


def round_to_tick(price: float, tick_size: float) -> float:
    if not (math.isfinite(price) and math.isfinite(tick_size)) or tick_size <= 0:
        raise ValueError(f"Invalid price={price}, tick_size={tick_size}")
    p = Decimal(str(price))
    t = Decimal(str(tick_size))
    ticks = (p / t).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return float((ticks * t).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))


def round_down_to_tick(price: float, tick_size: float) -> float:
    """Floors price to the nearest valid tick (with 1e-9 epsilon for exact multiples)."""
    if not (math.isfinite(price) and math.isfinite(tick_size)) or tick_size <= 0:
        raise ValueError(f"Invalid price={price}, tick_size={tick_size}")
    p = Decimal(str(price)) + Decimal("1e-9")
    t = Decimal(str(tick_size))
    ticks = (p / t).quantize(Decimal("1"), rounding=ROUND_FLOOR)
    return float(max(t, ticks * t).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))


def round_up_to_tick(price: float, tick_size: float) -> float:
    """Ceils price to the nearest valid tick (with 1e-9 epsilon for exact multiples)."""
    if not (math.isfinite(price) and math.isfinite(tick_size)) or tick_size <= 0:
        raise ValueError(f"Invalid price={price}, tick_size={tick_size}")
    p = Decimal(str(price)) - Decimal("1e-9")
    t = Decimal(str(tick_size))
    ticks = (p / t).quantize(Decimal("1"), rounding=ROUND_CEILING)
    return float(max(t, ticks * t).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))


def compute_order_charges(
    exchange: str, side: str, total_units: int, price: float
) -> Dict[str, float]:
    """Exact 2026 Upstox Plus option charges for one leg (BUY or SELL)."""
    if total_units <= 0 or not math.isfinite(price) or price <= 0.0:
        return {
            "brokerage": 0.0,
            "stt_ctt": 0.0,
            "txn": 0.0,
            "sebi": 0.0,
            "stamp": 0.0,
            "gst": 0.0,
            "total": 0.0,
        }
    q2 = Decimal("0.01")
    turnover = max(Decimal("0"), Decimal(str(total_units)) * Decimal(str(price)))
    brokerage = Decimal(str(cfg.BROKERAGE_PER_ORDER_RS))
    if exchange == "MCX_FO":
        stt_ctt = (
            turnover * Decimal(str(cfg.MCX_OPT_CTT_SELL))
            if side.upper() == "SELL"
            else Decimal("0")
        )
        txn = turnover * Decimal(str(cfg.MCX_OPT_TXN_RATE))
    else:
        stt_ctt = (
            turnover * Decimal(str(cfg.NSE_OPT_STT_SELL))
            if side.upper() == "SELL"
            else Decimal("0")
        )
        txn = turnover * Decimal(str(cfg.NSE_OPT_TXN_RATE))
    sebi = turnover * Decimal(str(cfg.SEBI_TURNOVER_RATE))
    stamp = (
        turnover * Decimal(str(cfg.OPT_STAMP_BUY))
        if side.upper() == "BUY"
        else Decimal("0")
    )
    gst = (brokerage + txn + sebi) * Decimal(str(cfg.GST_RATE))
    total = (brokerage + stt_ctt + txn + sebi + stamp + gst).quantize(
        q2, rounding=ROUND_HALF_UP
    )
    return {
        "brokerage": float(brokerage),
        "stt_ctt": float(stt_ctt.quantize(q2, rounding=ROUND_HALF_UP)),
        "txn": float(txn.quantize(q2, rounding=ROUND_HALF_UP)),
        "sebi": float(sebi.quantize(q2, rounding=ROUND_HALF_UP)),
        "stamp": float(stamp.quantize(q2, rounding=ROUND_HALF_UP)),
        "gst": float(gst.quantize(q2, rounding=ROUND_HALF_UP)),
        "total": float(total),
    }


def upstox_order_quantity(exchange: str, lots: int, lot_size: int) -> int:
    """CRITICAL UPSTOX V3 RULE: MCX accepts number of LOTS; NSE_FO accepts number of
    UNITS.
    """
    if lots <= 0 or lot_size <= 0:
        raise ValueError(f"Invalid lots={lots}, lot_size={lot_size}")
    return int(lots) if exchange == "MCX_FO" else int(lots * lot_size)


def max_chase_pts(
    ref_px: float,
    tick_size: float,
    *,
    lane: str = "",
    opt_risk_pts: Optional[float] = None,
) -> float:
    """Relative orderbook chase band in price points (replaces unit-blind MAX_CHASE_TICKS).

    Scales proportionally to premium (1.5%-2.0% by lane) and is optionally capped by
    MAX_CHASE_R_FRAC * opt_risk_pts when 1R is known, with a floor of 2 ticks.
    """
    t = max(0.01, float(tick_size))
    px = max(0.0, float(ref_px))
    pct_map = getattr(cfg, "MAX_CHASE_PREM_PCT_BY_LANE", {})
    pct = float(pct_map.get(str(lane or "").upper(), 0.015))
    cap_pts = max(2.0 * t, px * pct)
    if opt_risk_pts is not None and float(opt_risk_pts) > 0.0:
        r_frac = float(getattr(cfg, "MAX_CHASE_R_FRAC", 0.15))
        cap_pts = min(cap_pts, max(2.0 * t, float(opt_risk_pts) * r_frac))
    return round_to_tick(cap_pts, t)


def book_price_with_depth(
    quote: m.Quote,
    contract: m.Contract,
    side: m.OrderSide,
    lots: int,
    *,
    is_exit: bool = False,
    allow_thin_fill: bool = False,
    lane: str = "",
    opt_risk_pts: Optional[float] = None,
) -> tuple[Optional[float], bool, float]:
    """Volume-weighted displayed price plus thin-depth liquidity telemetry.

    Returns `(vwap_price, thin_depth_fill, depth_coverage_pct)`.
    - For entries (`is_exit=False`), enforces relative `max_chase_pts()`.
    - When `allow_thin_fill=True` (fixed-lot paper data-collection policy), if visible
      depth within the chase band is thinner than `lots`, fills the shortfall at the
      worst valid level seen (or top quote) and returns `thin_depth_fill=True` with
      honest `depth_coverage_pct` (0..100).
    - For exits (`is_exit=True`), walks all displayed depth levels without the chase cap
      and fills any residual size at the worst displayed level (or top quote).
    """
    buying = side == m.OrderSide.BUY
    if quote.instrument_key != contract.instrument_key or (
        quote.ask > 0 and quote.bid > quote.ask
    ):
        return None, False, 0.0
    levels = quote.ask_depth if buying else quote.bid_depth
    quantity = upstox_order_quantity(contract.exchange, lots, contract.lot_size)
    remaining = quantity
    covered = 0
    value = 0.0
    ref_px = quote.ask if buying else quote.bid
    last_px = 0.0
    chase_pts = (
        max_chase_pts(ref_px, contract.tick_size, lane=lane, opt_risk_pts=opt_risk_pts)
        if ref_px > 0
        else 0.0
    )
    for level in levels[:5]:
        if level.price <= 0 or level.qty <= 0:
            continue
        if (
            is_exit
            and (not buying)
            and (
                level.price <= cfg.MICRO_STUB_ABS_PX
                or (ref_px > 0 and level.price < ref_px * 0.50 and last_px > 0)
            )
        ):
            break
        if ref_px <= 0:
            ref_px = level.price
            chase_pts = max_chase_pts(
                ref_px, contract.tick_size, lane=lane, opt_risk_pts=opt_risk_pts
            )
        if not is_exit:
            if buying and ref_px > 0 and level.price > ref_px + chase_pts + 1e-9:
                break
            if (not buying) and ref_px > 0 and level.price < ref_px - chase_pts - 1e-9:
                break
        last_px = level.price
        taken = min(remaining, level.qty)
        value += taken * level.price
        covered += taken
        remaining -= taken
        if not remaining:
            return value / quantity, False, 100.0
    if is_exit or allow_thin_fill:
        safe_ref = (
            0.0
            if (is_exit and (not buying) and ref_px <= cfg.MICRO_STUB_ABS_PX)
            else ref_px
        )
        fallback_px = last_px if last_px > 0 else safe_ref
        if fallback_px > 0:
            value += remaining * fallback_px
            cov_pct = round((covered / quantity) * 100.0, 2) if quantity > 0 else 0.0
            return value / quantity, True, cov_pct
    return None, False, round((covered / quantity) * 100.0, 2) if quantity > 0 else 0.0


def book_price(
    quote: m.Quote,
    contract: m.Contract,
    side: m.OrderSide,
    lots: int,
    *,
    is_exit: bool = False,
    allow_thin_fill: bool = False,
    lane: str = "",
    opt_risk_pts: Optional[float] = None,
) -> Optional[float]:
    """Volume-weighted displayed price for a whole order, before slippage."""
    px, _, _ = book_price_with_depth(
        quote,
        contract,
        side,
        lots,
        is_exit=is_exit,
        allow_thin_fill=allow_thin_fill,
        lane=lane,
        opt_risk_pts=opt_risk_pts,
    )
    return px


def effective_quote_max_age(quote: m.Quote, *, is_exit: bool = True) -> float:
    """Single source of truth for quote staleness tolerance.

    Exits/monitoring on options with an active two-way order book (valid bid <= ask
    with populated depth) are allowed up to 30s between ticks; new entries
    (`is_exit=False`) and thin/one-sided quotes enforce strict MAX_FEED_AGE_SEC.
    """
    if not is_exit:
        return float(cfg.MAX_FEED_AGE_SEC)
    has_two_way_book = bool(
        0 < quote.bid <= quote.ask and quote.bid_depth and quote.ask_depth
    )
    return (
        max(float(cfg.MAX_FEED_AGE_SEC), 30.0)
        if has_two_way_book
        else float(cfg.MAX_FEED_AGE_SEC)
    )


def shadow_entry_price(
    profile: cfg.AssetProfile, contract: m.Contract, quote: m.Quote, now: datetime
) -> Optional[float]:
    max_age = effective_quote_max_age(quote, is_exit=False)
    if (
        not quote.is_fresh(now, max_age)
        or quote.ask < profile.min_premium
        or quote.abs_spread > profile.max_abs_spread
        or quote.rel_spread > profile.max_rel_spread
    ):
        return None
    if book_price(quote, contract, m.OrderSide.SELL, 1) is None:
        return None
    return book_price(quote, contract, m.OrderSide.BUY, 1)


def compute_structural_risk_pts(
    tick_size: float,
    delta_used: float,
    u_sl_dist: float,
) -> float:
    """Unclamped structural option risk points (delta * underlying SL distance)."""
    raw_struct = max(tick_size, abs(float(delta_used)) * max(0.0, float(u_sl_dist)))
    return round_to_tick(raw_struct, tick_size)


def compute_opt_risk_pts(
    profile: cfg.AssetProfile,
    tick_size: float,
    ref_price: float,
    delta_used: float,
    u_sl_dist: float,
) -> float:
    """Shared structural option risk-points formula (live & shadow parity, zero fee-floor inflation)."""
    min_opt_pct = float(getattr(profile, "min_opt_risk_pct", cfg.MIN_OPT_RISK_PCT))
    min_opt_risk = max(4.0 * tick_size, min_opt_pct * ref_price)
    raw_r = max(
        min_opt_risk,
        min(delta_used * u_sl_dist, profile.max_opt_risk_pct * ref_price),
    )
    return round_to_tick(raw_r, tick_size)


def score_strike_candidate(
    contract: m.Contract,
    quote: m.Quote,
    *,
    delta: Optional[float],
    underlying_ltp: float,
    oi_wall_ahead: Optional[float] = None,
    lot_size_mult: int = 1,
) -> float:
    """Dimensionless strike ranking score safe across asset price scales and missing Greeks.

    Combines relative-spread cost, top-5 ask depth, delta sweet-spot (~0.55),
    1%-move convexity-to-spread efficiency (when gamma is available), daily theta
    burn ratio (when theta is available), and optional OI-wall pin penalty.
    """
    qty_mult = max(1, int(lot_size_mult))
    depth_lots = quote.top5_ask_qty / float(qty_mult)
    rel_sp = float(quote.rel_spread) if math.isfinite(quote.rel_spread) else 1.0
    score = -25.0 * rel_sp + 0.25 * math.log1p(max(0.0, depth_lots))

    if delta is not None and math.isfinite(delta):
        d = abs(float(delta))
        score -= 2.0 * abs(d - 0.55)
        if d < 0.35:
            score -= 1.5

    mid = float(quote.mid)
    tick = max(0.01, float(contract.tick_size))
    if (
        quote.gamma is not None
        and math.isfinite(quote.gamma)
        and quote.gamma > 0.0
        and underlying_ltp > 0.0
        and mid > 0.0
    ):
        conv_1pct = 0.5 * float(quote.gamma) * ((0.01 * float(underlying_ltp)) ** 2)
        sp_pts = max(rel_sp * mid, tick)
        score += 0.15 * min(5.0, conv_1pct / sp_pts)

    if (
        quote.theta is not None
        and math.isfinite(quote.theta)
        and quote.theta < 0.0
        and mid > 0.0
    ):
        score -= 0.50 * min(1.0, abs(float(quote.theta)) / max(mid, 1.0))

    if (
        oi_wall_ahead is not None
        and math.isfinite(oi_wall_ahead)
        and oi_wall_ahead > 0.0
        and underlying_ltp > 0.0
    ):
        wall = float(oi_wall_ahead)
        if contract.side == m.Side.CE and underlying_ltp <= wall <= contract.strike:
            score -= 0.35 if abs(contract.strike - wall) <= 1e-6 else 0.20
        elif contract.side == m.Side.PE and contract.strike <= wall <= underlying_ltp:
            score -= 0.35 if abs(contract.strike - wall) <= 1e-6 else 0.20

    return round(score, 4)
