"""Pure pricing, tick-rounding, statutory charge, and order-book valuation helpers."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal, ROUND_FLOOR, ROUND_HALF_UP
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


def book_price(
    quote: m.Quote,
    contract: m.Contract,
    side: m.OrderSide,
    lots: int,
    *,
    is_exit: bool = False,
) -> Optional[float]:
    """Volume-weighted displayed price for a whole order, before slippage.

    For entries (`is_exit=False`), enforces MAX_CHASE_TICKS and returns None if full
    size is unavailable within the chase band. For exits (`is_exit=True`), walks all
    displayed depth levels without the chase cap and fills any residual size at the
    worst displayed level (or top quote) so stop/rung exits never stall on thin books.
    """
    buying = side == m.OrderSide.BUY
    if quote.instrument_key != contract.instrument_key or (
        quote.ask > 0 and quote.bid > quote.ask
    ):
        return None
    levels = quote.ask_depth if buying else quote.bid_depth
    quantity = upstox_order_quantity(contract.exchange, lots, contract.lot_size)
    remaining = quantity
    value = 0.0
    ref_px = quote.ask if buying else quote.bid
    last_px = 0.0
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
        if not is_exit:
            if (
                buying
                and ref_px > 0
                and level.price > ref_px + cfg.MAX_CHASE_TICKS * contract.tick_size
            ):
                break
            if (
                (not buying)
                and ref_px > 0
                and level.price < ref_px - cfg.MAX_CHASE_TICKS * contract.tick_size
            ):
                break
        last_px = level.price
        taken = min(remaining, level.qty)
        value += taken * level.price
        remaining -= taken
        if not remaining:
            return value / quantity
    if is_exit:
        fallback_px = last_px if last_px > 0 else ref_px
        if fallback_px > 0:
            value += remaining * fallback_px
            return value / quantity
    return None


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
