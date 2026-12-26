"""Paper-only order state machine."""

from __future__ import annotations

from datetime import date, datetime
import logging
from pathlib import Path
from typing import Callable, Dict, Optional
import uuid

from core import clock
from core import config as cfg
from core.io_utils import append_jsonl_locked
from core import models as m
from core.pricing import book_price, compute_order_charges, effective_quote_max_age

log = logging.getLogger("expansion.execution")


class ExecutionEngine:
    """Owns the Order state machine. Strictly simulates fills in PAPER mode; zero live
    broker calls.
    """

    def __init__(
        self,
        reports_dir: Optional[Path] = None,
        brokerage_fn: Optional[
            Callable[[m.Contract, str, int, float], Optional[float]]
        ] = None,
    ) -> None:
        self.reports_dir = reports_dir or cfg.REPORTS_DIR
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        self._brokerage_fn = brokerage_fn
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

    def _log_order(
        self,
        order: m.Order,
        *,
        top_of_book_px: float = 0.0,
        book_vwap_px: float = 0.0,
        slippage_pts: float = 0.0,
        slippage_inr: float = 0.0,
    ) -> None:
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
            "top_of_book_px": round(top_of_book_px, 4),
            "book_vwap_px": round(book_vwap_px, 4),
            "avg_fill_price": order.avg_fill_price,
            "slippage_pts": round(slippage_pts, 4),
            "slippage_inr": round(slippage_inr, 2),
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
        slippage ticks. Entries enforce strict MAX_FEED_AGE_SEC quote freshness.
        """
        oid = f"PAPER_{uuid.uuid4().hex[:10].upper()}"
        tag = f"EXP_{symbol[:8]}_{now.strftime('%H%M%S')}"[:40]
        max_quote_age = effective_quote_max_age(quote, is_exit=is_exit)
        raw_px = (
            book_price(quote, contract, order_side, lots, is_exit=is_exit)
            if quote.is_fresh(now, max_quote_age)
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
        top_px = (
            float(quote.ask)
            if order_side == m.OrderSide.BUY
            else float(quote.bid)
        )
        total_units = lots * contract.lot_size
        slip_pts = 0.0
        slip_inr = 0.0
        if filled_lots and top_px > 0:
            slip_pts = (
                (fill_px - top_px)
                if order_side == m.OrderSide.BUY
                else (top_px - fill_px)
            )
            slip_inr = slip_pts * total_units
        chg = 0.0
        if filled_lots:
            api_chg: Optional[float] = None
            if self._brokerage_fn is not None:
                try:
                    val = self._brokerage_fn(contract, order_side.value, lots, fill_px)
                    if val is not None and float(val) >= 0.0:
                        api_chg = round(float(val), 2)
                except Exception as exc:
                    log.warning(
                        "Upstox brokerage API call failed for %s (%s): %s",
                        contract.trading_symbol,
                        order_side.value,
                        exc,
                    )
            chg = (
                api_chg
                if api_chg is not None
                else compute_order_charges(
                    contract.exchange, order_side.value, total_units, fill_px
                )["total"]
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
        self._log_order(
            order,
            top_of_book_px=top_px,
            book_vwap_px=float(raw_px or 0.0),
            slippage_pts=slip_pts,
            slippage_inr=slip_inr,
        )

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
