"""Shared test factories for the MCX & Stock Options test suite."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from core import clock
from core import models as m
from feed.market_data import MarketDataStore


class FakeResolver:
    def __init__(self, contracts: list[m.Contract]) -> None:
        self._contracts = list(contracts)
        self.ban_symbols: set[str] = set()

    def nearest_valid_expiry(
        self, symbol: str, min_dte: int, as_of: date | None = None
    ) -> date | None:
        for c in self._contracts:
            if c.symbol == symbol:
                return c.expiry
        return date(2027, 1, 15)

    def resolve_strike_band(
        self,
        symbol: str,
        underlying_ltp: float,
        side: m.Side,
        expiry: date,
        width: int = 2,
    ) -> list[m.Contract]:
        return [c for c in self._contracts if c.symbol == symbol and c.side == side]

    def resolve_strikes(
        self, symbol: str, underlying_ltp: float, side: m.Side, expiry: date
    ) -> tuple[m.Contract | None, m.Contract | None]:
        band = self.resolve_strike_band(symbol, underlying_ltp, side, expiry)
        return (band[0] if band else None, band[1] if len(band) > 1 else None)

    def is_in_fo_ban(self, symbol: str) -> bool:
        return symbol in self.ban_symbols

    def is_in_earnings_blackout(self, symbol: str, today: date) -> bool:
        return False


def mk_contract(
    symbol: str = "CRUDEOIL",
    ikey: str = "MCX_FO|CRUDE_6000CE",
    strike: float = 6000.0,
    side: m.Side = m.Side.CE,
    lot_size: int = 100,
    exchange: str = "MCX_FO",
    freeze_qty: int = 10000,
) -> m.Contract:
    return m.Contract(
        symbol=symbol,
        exchange=exchange,
        instrument_key=ikey,
        trading_symbol=f"{symbol}_{int(strike)}{side.value}",
        side=side,
        strike=strike,
        expiry=date(2027, 1, 15),
        lot_size=lot_size,
        tick_size=0.10 if exchange == "MCX_FO" else 0.05,
        freeze_qty=freeze_qty,
    )


def mk_quote(
    ikey: str = "MCX_FO|CRUDE_OPT",
    ltp: float = 100.0,
    bid: float = 99.5,
    ask: float = 100.5,
    ts: datetime | None = None,
    *,
    bid_qty: int = 1000,
    ask_qty: int = 1000,
    vtt: int = 5000,
    oi: int = 10000,
    atp: float = 0.0,
    delta: float | None = 0.50,
    iv: float | None = 30.0,
    vega: float | None = 4.0,
    ltt_ms: int | None = None,
    is_snapshot: bool = False,
    session_high: float = 0.0,
    session_low: float = 0.0,
) -> m.Quote:
    t = ts or datetime(2026, 12, 22, 15, 0, 0, tzinfo=clock.IST)
    return m.Quote(
        instrument_key=ikey,
        ts=t,
        ltp=ltp,
        bid=bid,
        ask=ask,
        bid_depth=[m.DepthLevel(bid, bid_qty, 2)] if bid > 0 and bid_qty > 0 else [],
        ask_depth=[m.DepthLevel(ask, ask_qty, 2)] if ask > 0 and ask_qty > 0 else [],
        vtt=vtt,
        oi=oi,
        atp=atp if atp > 0 else ltp,
        delta=delta,
        iv=iv,
        vega=vega,
        ltt_ms=ltt_ms if ltt_ms is not None else int(t.timestamp() * 1000),
        is_snapshot=is_snapshot,
        session_high=session_high,
        session_low=session_low,
    )


def mk_signal(
    profile_key: str = "CRUDEOIL",
    lane: m.Lane = m.Lane.MCX_CRUDE,
    symbol: str = "CRUDEOIL",
    opt_entry: float = 150.0,
    opt_risk_pts: float = 20.0,
    u_px: float = 6000.0,
    u_sl: float = 5960.0,
    now: datetime | None = None,
    lot_size: int = 100,
    exchange: str = "MCX_FO",
    contract: m.Contract | None = None,
    entry_telemetry: dict | None = None,
) -> m.Signal:
    t = now or datetime(2026, 12, 22, 16, 0, 0, tzinfo=clock.IST)
    c = contract or mk_contract(symbol=symbol, lot_size=lot_size, exchange=exchange)
    return m.Signal(
        signal_id=f"SIG_{symbol}_{int(t.timestamp())}",
        lane=lane,
        profile_key=profile_key,
        symbol=symbol,
        side=m.Side.CE,
        bar_ts=t - timedelta(minutes=5),
        underlying_price=u_px,
        atr_value=25.0,
        setup_reason="DONCHIAN_5M",
        contract=c,
        signal_ask=opt_entry,
        delta_used=0.50,
        opt_risk_pts=opt_risk_pts,
        underlying_sl=u_sl,
        entry_telemetry=dict(entry_telemetry) if entry_telemetry is not None else {},
    )


def mk_fill(
    sig: m.Signal,
    fill_price: float,
    order_id: str = "O1",
    lots: int = 1,
    charges_inr: float = 40.0,
) -> m.FillEvent:
    return m.FillEvent(
        order_id=order_id,
        client_tag=f"TAG_{order_id}",
        lane=sig.lane,
        symbol=sig.symbol,
        contract=sig.contract,
        order_side=m.OrderSide.BUY,
        filled_lots=lots,
        fill_price=fill_price,
        charges_inr=charges_inr,
        fill_ts=sig.bar_ts + timedelta(minutes=5),
    )


def mk_closed_trade(
    lane: m.Lane = m.Lane.MCX_CRUDE,
    profile_key: str = "CRUDEOIL",
    symbol: str = "CRUDEOIL",
    net_pnl_inr: float = -2000.0,
    net_r: float = -1.0,
    exit_ts: datetime | None = None,
    *,
    entry_fill: float = 150.0,
    exit_fill: float | None = None,
    opt_risk_pts: float = 20.0,
    exit_reason: str | None = None,
    lots: int = 1,
    tick_trail: list | None = None,
) -> m.ClosedTrade:
    t = exit_ts or datetime(2026, 12, 22, 16, 10, 0, tzinfo=clock.IST)
    entry_ts = t - timedelta(minutes=10)
    ef = exit_fill if exit_fill is not None else (130.0 if net_pnl_inr < 0 else 170.0)
    rsn = exit_reason or ("EXIT_OPT_SL" if net_pnl_inr < 0 else "EXIT_RUNG1_LOCK")
    return m.ClosedTrade(
        trade_id=f"T_{int(t.timestamp())}_{abs(int(net_pnl_inr))}",
        lane=lane,
        profile_key=profile_key,
        symbol=symbol,
        contract_key="MCX_FO|CRUDE_6000CE",
        trading_symbol=f"{symbol}_6000CE",
        side=m.Side.CE,
        lot_size=100,
        lots=lots,
        entry_ts=entry_ts,
        exit_ts=t,
        entry_fill=entry_fill,
        exit_fill=ef,
        initial_opt_risk_pts=opt_risk_pts,
        exit_reason=rsn,
        gross_pnl_inr=net_pnl_inr + 80.0,
        charges_inr=80.0,
        net_pnl_inr=net_pnl_inr,
        net_r=net_r,
        mfe_r=0.5 if net_pnl_inr > 0 else 0.1,
        mae_r=1.0 if net_pnl_inr < 0 else 0.2,
        bars_held=2,
        active_rung_reached=1 if net_pnl_inr > 0 else 0,
        exit_stage="RUNG1_LOCK" if net_pnl_inr > 0 else "OPEN_RISK",
        setup_reason="DONCHIAN_5M",
        tick_trail=tick_trail if tick_trail is not None else [],
        tick_size=0.10,
        underlying_sl=5960.0,
        underlying_entry=6000.0,
    )


def seed_breakout_5m_bars(
    md: MarketDataStore,
    ikey: str,
    start_ts: datetime,
    *,
    base_px: float = 6000.0,
    count: int = 28,
    step: float = 1.0,
    bar_pad: float = 4.0,
    breakout_jump: float = 12.0,
    final_vol: float = 2500.0,
) -> m.Bar:
    """Seeds steady 5m trend bars followed by one clean Donchian breakout bar."""
    bars: list[m.Bar] = []
    px = base_px
    for i in range(count):
        ts = start_ts + timedelta(minutes=5 * i)
        if i < count - 1:
            o, c = px, px + step
            h, lo, vol = c + bar_pad, o - bar_pad, 1000.0
        else:
            o, c = px, px + breakout_jump
            h, lo, vol = c + bar_pad * 0.2, o - bar_pad * 0.2, final_vol
        bars.append(m.Bar(ikey, 5, ts, o, h, lo, c, vol))
        px = c
    md.seed_bars(ikey, 5, bars[:-1], ema_fast=9, ema_slow=21)
    ser = md.ensure_series(ikey, 5, ema_fast=9, ema_slow=21)
    ser.ingest_closed_bar(bars[-1])
    return bars[-1]
