"""Deterministic 2026 statutory charge calculator and Paper/Live order state machine."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Dict, Optional
import uuid

from core import clock
from core import config as cfg
from core.io_utils import append_jsonl_locked
from core import models as m


def round_to_tick(price: float, tick_size: float) -> float:
    if tick_size <= 0:
        raise ValueError(f"Invalid tick_size: {tick_size}")
    p = Decimal(str(price))
    t = Decimal(str(tick_size))
    ticks = (p / t).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return float((ticks * t).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))


def compute_order_charges(
    exchange: str, side: str, total_units: int, price: float
) -> Dict[str, float]:
    """Exact 2026 Upstox Plus option charges for one leg (BUY or SELL)."""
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
    quote: m.Quote, contract: m.Contract, side: m.OrderSide, lots: int
) -> Optional[float]:
    """Volume-weighted displayed price for a whole order, before slippage."""
    buying = side == m.OrderSide.BUY
    if quote.instrument_key != contract.instrument_key or (
        quote.ask > 0 and quote.bid > quote.ask
    ):
        return None
    levels = quote.ask_depth if buying else quote.bid_depth
    quantity = upstox_order_quantity(contract.exchange, lots, contract.lot_size)
    remaining = quantity
    value = 0.0
    for level in levels[:5]:
        if level.price <= 0 or level.qty <= 0:
            continue
        if (
            buying
            and level.price > quote.ask + cfg.MAX_CHASE_TICKS * contract.tick_size
        ):
            break
        taken = min(remaining, level.qty)
        value += taken * level.price
        remaining -= taken
        if not remaining:
            return value / quantity
    return None


class ExecutionEngine:
    """Owns the Order state machine. Strictly simulates fills in PAPER mode; zero live
    broker calls.
    """

    def __init__(
        self,
        reports_dir: Optional[Path] = None,
        execution_mode: Optional[str] = None,
        broker_api: Optional[object] = None,
    ) -> None:
        self.reports_dir = reports_dir or cfg.REPORTS_DIR
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        self.execution_mode = (execution_mode or cfg.EXECUTION_MODE).upper()
        self.broker_api = broker_api
        self.orders: Dict[str, m.Order] = {}

    def prune_old_orders(self, keep_date: date) -> int:
        """Drops prior-day orders from memory during daily rollover so RAM stays bounded
        in
        24/7 mode.
        """
        stale_ids = []
        for oid, o in self.orders.items():
            ts = o.filled_ts or o.created_ts
            if ts is not None and ts.date() < keep_date:
                stale_ids.append(oid)
        for oid in stale_ids:
            self.orders.pop(oid, None)
        return len(stale_ids)

    def _log_order(self, order: m.Order) -> None:
        ts = order.filled_ts or order.created_ts or clock.now_ist()
        fp = self.reports_dir / f"orders_{ts.date().isoformat()}.jsonl"
        rec = {
            "order_id": order.order_id,
            "client_tag": order.client_tag,
            "lane": order.lane.value,
            "symbol": order.symbol,
            "trading_symbol": order.contract.trading_symbol,
            "side": order.order_side.value,
            "lots": order.lots,
            "filled_lots": order.filled_lots,
            "avg_fill_price": order.avg_fill_price,
            "charges_inr": order.charges_inr,
            "state": order.state.value,
            "ts": ts.isoformat(),
        }
        append_jsonl_locked(fp, rec)

    def submit_paper_order(
        self,
        lane: m.Lane,
        profile: cfg.AssetProfile,
        symbol: str,
        contract: m.Contract,
        order_side: m.OrderSide,
        lots: int,
        quote: m.Quote,
        now: datetime,
        is_exit: bool = False,
        exit_reason: str = "",
    ) -> m.FillEvent:
        """Executes a realistic 5-depth paper fill against live Ask/Bid + configured
        slippage ticks.
        """
        if self.execution_mode != "PAPER" and not profile.paper_only:
            raise RuntimeError(
                "Live V3 order routing is disabled in Phase 1 PAPER build."
            )

        oid = f"PAPER_{uuid.uuid4().hex[:10].upper()}"
        tag = f"EXP_{symbol[:8]}_{now.strftime('%H%M%S')}"[:40]
        raw_px = (
            book_price(quote, contract, order_side, lots)
            if quote.is_fresh(now, cfg.MAX_FEED_AGE_SEC)
            else None
        )
        filled_lots = lots if raw_px is not None else 0
        slip = (
            profile.entry_slip_ticks
            if order_side == m.OrderSide.BUY
            else -profile.exit_slip_ticks
        )
        fill_px = (
            round(max(contract.tick_size, raw_px + slip * contract.tick_size), 4)
            if raw_px is not None
            else 0.0
        )
        total_units = lots * contract.lot_size
        chg = (
            compute_order_charges(
                contract.exchange, order_side.value, total_units, fill_px
            )["total"]
            if filled_lots
            else 0.0
        )

        order = m.Order(
            order_id=oid,
            client_tag=tag,
            lane=lane,
            symbol=symbol,
            contract=contract,
            order_side=order_side,
            lots=lots,
            limit_price=fill_px,
            state=m.OrderState.FILLED if filled_lots else m.OrderState.REJECTED,
            created_ts=now,
            filled_ts=now if filled_lots else None,
            filled_lots=filled_lots,
            avg_fill_price=fill_px,
            charges_inr=chg,
        )
        self.orders[oid] = order
        self._log_order(order)

        return m.FillEvent(
            order_id=oid,
            client_tag=tag,
            lane=lane,
            symbol=symbol,
            contract=contract,
            order_side=order_side,
            filled_lots=filled_lots,
            fill_price=fill_px,
            charges_inr=chg,
            fill_ts=now,
            is_exit=is_exit,
            exit_reason=exit_reason,
        )

    def submit_paper_limit_fill(
        self,
        lane: m.Lane,
        profile: cfg.AssetProfile,
        symbol: str,
        contract: m.Contract,
        order_side: m.OrderSide,
        lots: int,
        limit_price: float,
        now: datetime,
        is_exit: bool = False,
        exit_reason: str = "",
    ) -> m.FillEvent:
        """Executes a resting paper limit fill at exact limit_price (zero adverse slip +
        exact statutory charges).
        """
        if self.execution_mode != "PAPER" and not profile.paper_only:
            raise RuntimeError(
                "Live V3 order routing is disabled in Phase 1 PAPER build."
            )

        oid = f"PAPERLMT_{uuid.uuid4().hex[:10].upper()}"
        tag = f"EXPLMT_{symbol[:8]}_{now.strftime('%H%M%S')}"[:40]
        fill_px = round_to_tick(
            max(contract.tick_size, float(limit_price)), contract.tick_size
        )
        filled_lots = lots if fill_px > 0 else 0
        total_units = lots * contract.lot_size
        chg = (
            compute_order_charges(
                contract.exchange, order_side.value, total_units, fill_px
            )["total"]
            if filled_lots
            else 0.0
        )

        order = m.Order(
            order_id=oid,
            client_tag=tag,
            lane=lane,
            symbol=symbol,
            contract=contract,
            order_side=order_side,
            lots=lots,
            limit_price=fill_px,
            state=m.OrderState.FILLED if filled_lots else m.OrderState.REJECTED,
            created_ts=now,
            filled_ts=now if filled_lots else None,
            filled_lots=filled_lots,
            avg_fill_price=fill_px,
            charges_inr=chg,
        )
        self.orders[oid] = order
        self._log_order(order)

        return m.FillEvent(
            order_id=oid,
            client_tag=tag,
            lane=lane,
            symbol=symbol,
            contract=contract,
            order_side=order_side,
            filled_lots=filled_lots,
            fill_price=fill_px,
            charges_inr=chg,
            fill_ts=now,
            is_exit=is_exit,
            exit_reason=exit_reason,
        )
