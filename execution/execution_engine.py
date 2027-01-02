"""Paper-only order state machine with non-blocking latency + MPP slippage simulator
and automatic trade provenance stamping.
"""

from __future__ import annotations

import logging
import secrets
import uuid
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path
from typing import Any

from core import clock
from core import config as cfg
from core import models as m
from core.io_utils import append_jsonl_locked
from core.pricing import (
    book_price_with_depth,
    compute_order_charges,
    effective_quote_max_age,
    round_to_tick,
)
from core.provenance import assert_paper_only_mode, provenance_fields

log = logging.getLogger("expansion.execution")
_SYS_RNG = secrets.SystemRandom()


class ExecutionEngine:
    """Owns the Order state machine. Strictly simulates fills in PAPER mode; zero live
    broker calls and zero blocking sleep calls on the event loop.
    """

    def __init__(
        self,
        reports_dir: Path | None = None,
        brokerage_fn: Callable[[m.Contract, str, int, float], float | None] | None = None,
    ) -> None:
        assert_paper_only_mode()
        self.reports_dir = reports_dir or cfg.REPORTS_DIR
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        self._brokerage_fn = brokerage_fn
        self.orders: dict[str, m.Order] = {}

    def prune_old_orders(self, keep_date: date) -> int:
        """Drops prior-day orders from memory during daily rollover so RAM stays bounded
        in 24/7 mode.
        """
        stale_ids = []
        for oid, o in self.orders.items():
            ts = o.filled_ts or o.created_ts
            if ts is not None and ts.date() < keep_date:
                stale_ids.append(oid)
        for oid in stale_ids:
            self.orders.pop(oid, None)
        return len(stale_ids)

    @staticmethod
    def _simulate_latency_and_mpp_slippage(
        exchange: str,
        order_side: m.OrderSide,
        tick_size: float,
        *,
        is_exit: bool = False,
        exit_reason: str = "",
    ) -> tuple[int, float]:
        """Non-blocking paper latency + MPP slippage model (never calls time.sleep)."""
        lat_map = getattr(cfg, "PAPER_EXEC_LATENCY_MS", {})
        lo_ms, hi_ms = lat_map.get(str(exchange or "").upper(), (60, 150))
        lo_i = max(0, int(lo_ms))
        hi_i = max(lo_i, int(hi_ms))
        sim_latency_ms = _SYS_RNG.randint(lo_i, hi_i) if hi_i > lo_i else lo_i

        if not is_exit and order_side == m.OrderSide.BUY:
            slip_ticks = int(getattr(cfg, "PAPER_SLIPPAGE_TICKS_ENTRY", 1))
        elif exit_reason == "EXIT_RUNG3_TARGET":
            slip_ticks = int(getattr(cfg, "PAPER_SLIPPAGE_TICKS_EXIT_TARGET", 1))
        else:
            slip_ticks = int(getattr(cfg, "PAPER_SLIPPAGE_TICKS_EXIT_SL", 2))
        mpp_slip_pts = max(0, slip_ticks) * max(0.01, float(tick_size))
        return sim_latency_ms, mpp_slip_pts

    def _log_order(
        self,
        order: m.Order,
        *,
        top_of_book_px: float = 0.0,
        book_vwap_px: float = 0.0,
        slippage_pts: float = 0.0,
        slippage_inr: float = 0.0,
        sim_latency_ms: int = 0,
        mpp_slip_pts: float = 0.0,
        thin_depth_fill: bool = False,
        depth_coverage_pct: float = 100.0,
        entry_params_snapshot: dict[str, Any] | None = None,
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
            "sim_latency_ms": int(sim_latency_ms),
            "mpp_slip_pts": round(mpp_slip_pts, 4),
            "thin_depth_fill": bool(thin_depth_fill),
            "depth_coverage_pct": round(float(depth_coverage_pct), 2),
            "charges_inr": order.charges_inr,
            "state": order.state.value,
            "ts": ts.isoformat(),
            **provenance_fields(entry_params_snapshot=entry_params_snapshot),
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
        *,
        allow_thin_fill: bool | None = None,
        opt_risk_pts: float | None = None,
        entry_params_snapshot: dict[str, Any] | None = None,
    ) -> m.FillEvent:
        """Executes a realistic 5-depth paper fill against live Ask/Bid + non-blocking
        MPP slippage. Rejects thin-depth entries by default while allowing thin-depth
        exits (stamping thin_depth_fill + depth_coverage_pct).
        """
        assert_paper_only_mode()
        eff_allow_thin = bool(is_exit) if allow_thin_fill is None else bool(allow_thin_fill)
        oid = f"PAPER_{uuid.uuid4().hex[:10].upper()}"
        tag = f"EXP_{symbol[:8]}_{now.strftime('%H%M%S')}"[:40]
        max_quote_age = effective_quote_max_age(quote, is_exit=is_exit)
        if quote.is_fresh(now, max_quote_age):
            raw_px, thin_depth_fill, depth_cov_pct = book_price_with_depth(
                quote,
                contract,
                order_side,
                lots,
                is_exit=is_exit,
                allow_thin_fill=eff_allow_thin,
                lane=lane.value,
                opt_risk_pts=opt_risk_pts,
            )
        else:
            raw_px, thin_depth_fill, depth_cov_pct = None, False, 0.0

        sim_latency_ms, mpp_slip_pts = self._simulate_latency_and_mpp_slippage(
            contract.exchange,
            order_side,
            contract.tick_size,
            is_exit=is_exit,
            exit_reason=exit_reason,
        )
        filled_lots = lots if raw_px is not None else 0
        if raw_px is not None:
            adverse_px = (
                raw_px + mpp_slip_pts
                if order_side == m.OrderSide.BUY
                else max(contract.tick_size, raw_px - mpp_slip_pts)
            )
            fill_px = round(
                max(contract.tick_size, round_to_tick(adverse_px, contract.tick_size)),
                4,
            )
        else:
            fill_px = 0.0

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
            api_chg: float | None = None
            if self._brokerage_fn is not None:
                try:
                    val = self._brokerage_fn(contract, order_side.value, lots, fill_px)
                    if val is not None and float(val) >= 0.0:
                        api_chg = round(float(val), 2)
                except (OSError, RuntimeError, ValueError, TypeError, KeyError) as exc:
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
            sim_latency_ms=sim_latency_ms,
            mpp_slip_pts=mpp_slip_pts,
            thin_depth_fill=thin_depth_fill,
            depth_coverage_pct=depth_cov_pct,
            entry_params_snapshot=entry_params_snapshot,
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
