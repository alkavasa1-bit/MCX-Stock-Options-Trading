"""Shared immutable dataclasses and active state enums (v4.7)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple


class Lane(str, Enum):
    MCX_CRUDE = "MCX_CRUDE"
    MCX_NATGAS = "MCX_NATGAS"
    NSE_STOCKS = "NSE_STOCKS"


class Side(str, Enum):
    CE = "CE"
    PE = "PE"


class OrderSide(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class OrderState(str, Enum):
    NEW = "NEW"
    FILLED = "FILLED"
    REJECTED = "REJECTED"


class PositionState(str, Enum):
    OPEN_ACTIVE = "OPEN_ACTIVE"
    OPEN_LOCKED = "OPEN_LOCKED"


class DecisionStatus(str, Enum):
    NO_SIGNAL = "NO_SIGNAL"
    REJECTED_ELIGIBILITY = "REJECTED_ELIGIBILITY"
    REJECTED_RISK = "REJECTED_RISK"
    SIGNAL_QUEUED = "SIGNAL_QUEUED"
    INVALIDATED_PRE_EXEC = "INVALIDATED_PRE_EXEC"


@dataclass(frozen=True)
class DepthLevel:
    price: float
    qty: int
    orders: int = 0


@dataclass(frozen=True)
class Quote:
    instrument_key: str
    ts: datetime
    ltp: float
    bid: float
    ask: float
    bid_depth: Tuple[DepthLevel, ...] = ()
    ask_depth: Tuple[DepthLevel, ...] = ()
    vtt: int = 0
    oi: int = 0
    delta: Optional[float] = None
    ltt_ms: int = 0
    ltq: int = 0
    cp: float = 0.0
    atp: float = 0.0
    iv: Optional[float] = None
    tbq: int = 0
    tsq: int = 0
    gamma: Optional[float] = None
    theta: Optional[float] = None
    vega: Optional[float] = None
    rho: Optional[float] = None
    is_snapshot: bool = False
    session_open: float = 0.0
    session_high: float = 0.0
    session_low: float = 0.0
    iep: Optional[float] = None
    cts_vwap: Optional[float] = None
    ieq: int = 0
    iiq_total: int = 0
    cas_eligible: bool = False

    @property
    def trade_ts(self) -> datetime:
        return (
            datetime.fromtimestamp(self.ltt_ms / 1000, self.ts.tzinfo)
            if self.ltt_ms
            else self.ts
        )

    def is_fresh(self, now: datetime, max_age: float) -> bool:
        if self.is_snapshot:
            return False
        ts = self.ts
        if ts.tzinfo is not None and now.tzinfo is None:
            now = now.replace(tzinfo=ts.tzinfo)
        elif ts.tzinfo is None and now.tzinfo is not None:
            ts = ts.replace(tzinfo=now.tzinfo)
        # Tolerate up to 5s of Upstox-ahead NTP clock skew while still rejecting
        # far-future bogus timestamps and stale quotes > max_age.
        return -5.0 <= (now - ts).total_seconds() <= max_age

    def same_market_state(self, other: Optional["Quote"]) -> bool:
        """Compares market-content fields only, excluding transport `ts` and
        `is_snapshot` so advancing-timestamp heartbeats do not bypass dedup.
        """
        if other is None:
            return False
        return (
            self.instrument_key == other.instrument_key
            and self.ltp == other.ltp
            and self.bid == other.bid
            and self.ask == other.ask
            and self.bid_depth == other.bid_depth
            and self.ask_depth == other.ask_depth
            and self.vtt == other.vtt
            and self.oi == other.oi
            and self.delta == other.delta
            and self.ltt_ms == other.ltt_ms
            and self.ltq == other.ltq
            and self.cp == other.cp
            and self.atp == other.atp
            and self.iv == other.iv
            and self.tbq == other.tbq
            and self.tsq == other.tsq
            and self.gamma == other.gamma
            and self.theta == other.theta
            and self.vega == other.vega
            and self.rho == other.rho
            and self.session_open == other.session_open
            and self.session_high == other.session_high
            and self.session_low == other.session_low
            and self.iep == other.iep
            and self.cts_vwap == other.cts_vwap
            and self.ieq == other.ieq
            and self.iiq_total == other.iiq_total
            and self.cas_eligible == other.cas_eligible
        )

    @property
    def mid(self) -> float:
        if self.bid > 0 and self.ask > 0:
            return (self.bid + self.ask) / 2.0
        return self.ltp

    @property
    def micro_price(self) -> float:
        """Volume-weighted L1 micro-price (Stoikov/DeepLOB zero-lag fair price)."""
        if self.bid > 0 and self.ask > 0 and self.bid_depth and self.ask_depth:
            bq = self.bid_depth[0].qty
            aq = self.ask_depth[0].qty
            tot = bq + aq
            if tot > 0:
                return (self.bid * aq + self.ask * bq) / float(tot)
        return self.mid

    @property
    def micro_skew(self) -> float:
        """Normalized micro-price skew in [-0.5, +0.5]; positive = immediate upward
        queue
        pressure.
        """
        sp = self.abs_spread
        if sp <= 0 or sp == float("inf"):
            return 0.0
        return max(-0.5, min(0.5, (self.micro_price - self.mid) / sp))

    @property
    def abs_spread(self) -> float:
        if 0 < self.bid <= self.ask:
            return self.ask - self.bid
        return float("inf")

    @property
    def rel_spread(self) -> float:
        m = self.mid
        if m <= 0 or self.bid <= 0 or self.ask <= 0:
            return float("inf")
        return self.abs_spread / m

    @property
    def top5_ask_qty(self) -> int:
        return sum(lvl.qty for lvl in self.ask_depth[:5])

    @property
    def top5_bid_qty(self) -> int:
        return sum(lvl.qty for lvl in self.bid_depth[:5])

    @property
    def top3_ask_qty(self) -> int:
        return sum(lvl.qty for lvl in self.ask_depth[:3])

    @property
    def top3_bid_qty(self) -> int:
        return sum(lvl.qty for lvl in self.bid_depth[:3])


@dataclass(frozen=True)
class Bar:
    instrument_key: str
    timeframe_min: int
    ts: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    oi: float = 0.0

    @property
    def bar_range(self) -> float:
        return max(0.0, self.high - self.low)

    @property
    def body_ratio(self) -> float:
        r = self.bar_range
        return abs(self.close - self.open) / r if r > 0 else 0.0


@dataclass(frozen=True)
class Contract:
    symbol: str
    exchange: str
    instrument_key: str
    trading_symbol: str
    side: Side
    strike: float
    expiry: date
    lot_size: int
    tick_size: float
    freeze_qty: int = 0


@dataclass(frozen=True)
class Signal:
    signal_id: str
    lane: Lane
    profile_key: str
    symbol: str
    side: Side
    bar_ts: datetime
    underlying_price: float
    atr_value: float
    setup_reason: str
    contract: Contract
    signal_ask: float
    delta_used: float
    opt_risk_pts: float
    underlying_sl: float
    shadow_tags: Tuple[str, ...] = ()
    entry_telemetry: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DecisionEvent:
    ts: datetime
    lane: Lane
    symbol: str
    bar_ts: datetime
    status: DecisionStatus
    reason_code: str
    detail: str = ""
    signal_id: Optional[str] = None
    shadow_tags: Tuple[str, ...] = ()


@dataclass(frozen=True)
class RiskVerdict:
    approved: bool
    lots: int
    reason_code: str
    est_risk_rs: float = 0.0
    est_charges_rs: float = 0.0


@dataclass
class Order:
    order_id: str
    client_tag: str
    lane: Lane
    symbol: str
    contract: Contract
    order_side: OrderSide
    lots: int
    limit_price: float
    state: OrderState = OrderState.NEW
    created_ts: Optional[datetime] = None
    filled_ts: Optional[datetime] = None
    filled_lots: int = 0
    avg_fill_price: float = 0.0
    charges_inr: float = 0.0


@dataclass(frozen=True)
class FillEvent:
    order_id: str
    client_tag: str
    lane: Lane
    symbol: str
    contract: Contract
    order_side: OrderSide
    filled_lots: int
    fill_price: float
    charges_inr: float
    fill_ts: datetime
    is_exit: bool = False
    exit_reason: str = ""


@dataclass
class Position:
    trade_id: str
    lane: Lane
    profile_key: str
    symbol: str
    contract: Contract
    lots: int
    entry_ts: datetime
    entry_fill: float
    initial_opt_sl: float
    current_opt_sl: float
    opt_risk_pts: float
    underlying_entry: float
    underlying_sl: float
    underlying_sl_active: bool = True
    state: PositionState = PositionState.OPEN_ACTIVE
    peak_bid: float = 0.0
    last_live_bid: Optional[float] = None
    exit_stage: str = "OPEN_RISK"
    active_rung: int = 0
    bars_held: int = 0
    bars_since_peak: int = 0
    mfe_r: float = 0.0
    mae_r: float = 0.0
    sl_breach_ticks: int = 0
    u_sl_breach_ticks: int = 0
    entry_charges_inr: float = 0.0
    entry_iv: Optional[float] = None
    setup_reason: str = ""
    shadow_tags: Tuple[str, ...] = ()
    tick_trail: List[Tuple[str, float, float]] = field(default_factory=list)
    pending_exit_reason: str = ""
    last_5m_eval_bucket_iso: str = ""
    tick_trail_complete: bool = True
    entry_telemetry: Dict[str, Any] = field(default_factory=dict)

    @property
    def tick_size(self) -> float:
        return self.contract.tick_size

    @property
    def total_units(self) -> int:
        return self.lots * self.contract.lot_size

    @property
    def position_1r_inr(self) -> float:
        return self.opt_risk_pts * self.total_units


@dataclass(frozen=True)
class ClosedTrade:
    trade_id: str
    lane: Lane
    profile_key: str
    symbol: str
    contract_key: str
    trading_symbol: str
    side: Side
    lot_size: int
    lots: int
    entry_ts: datetime
    exit_ts: datetime
    entry_fill: float
    exit_fill: float
    initial_opt_risk_pts: float
    exit_reason: str
    gross_pnl_inr: float
    charges_inr: float
    net_pnl_inr: float
    net_r: float
    mfe_r: float
    mae_r: float
    bars_held: int
    active_rung_reached: int
    exit_stage: str = "OPEN_RISK"
    setup_reason: str = ""
    shadow_tags: Tuple[str, ...] = ()
    tick_trail: Tuple[Tuple[str, float, float], ...] = ()
    tick_size: Optional[float] = None
    entry_telemetry: Dict[str, Any] = field(default_factory=dict)
    underlying_sl: float = 0.0
    underlying_entry: float = 0.0

    @classmethod
    def from_record(cls, rec: Dict[str, Any]) -> "ClosedTrade":
        lane = Lane(rec["lane"])
        raw_pk = str(rec.get("profile_key") or "").strip().upper()
        prof_key = raw_pk or (
            "CRUDEOIL"
            if lane == Lane.MCX_CRUDE
            else ("NATGASMINI" if lane == Lane.MCX_NATGAS else "NSE_STOCK")
        )
        raw_tick = rec.get("tick_size")
        tick_size = float(raw_tick) if raw_tick is not None else None
        raw_tel = rec.get("entry_telemetry")
        entry_telemetry = dict(raw_tel) if isinstance(raw_tel, dict) else {}
        raw_trail = rec.get("tick_trail") or ()
        tick_trail = tuple(
            (str(x[0]), float(x[1]), float(x[2]))
            for x in raw_trail
            if isinstance(x, (list, tuple)) and len(x) >= 3
        )
        return cls(
            trade_id=str(rec["trade_id"]),
            lane=lane,
            profile_key=prof_key,
            symbol=str(rec["symbol"]),
            contract_key=str(rec.get("contract_key", "")),
            trading_symbol=str(rec.get("trading_symbol", "")),
            side=Side(rec["side"]),
            lot_size=int(rec.get("lot_size", 1)),
            lots=int(rec.get("lots", 1)),
            entry_ts=datetime.fromisoformat(rec["entry_ts"]),
            exit_ts=datetime.fromisoformat(rec["exit_ts"]),
            entry_fill=float(rec.get("entry_fill", 0.0)),
            exit_fill=float(rec.get("exit_fill", 0.0)),
            initial_opt_risk_pts=float(rec.get("initial_opt_risk_pts", 0.0)),
            exit_reason=str(rec.get("exit_reason", "")),
            gross_pnl_inr=float(rec.get("gross_pnl_inr", 0.0)),
            charges_inr=float(rec.get("charges_inr", 0.0)),
            net_pnl_inr=float(rec.get("net_pnl_inr", 0.0)),
            net_r=float(rec.get("net_r", 0.0)),
            mfe_r=float(rec.get("mfe_r", 0.0)),
            mae_r=float(rec.get("mae_r", 0.0)),
            bars_held=int(rec.get("bars_held", 0)),
            active_rung_reached=int(rec.get("active_rung_reached", 0)),
            exit_stage=str(rec.get("exit_stage", "OPEN_RISK")),
            setup_reason=str(rec.get("setup_reason", "")),
            shadow_tags=tuple(rec.get("shadow_tags", ())),
            tick_trail=tick_trail,
            tick_size=tick_size,
            entry_telemetry=entry_telemetry,
            underlying_sl=float(rec.get("underlying_sl", 0.0)),
            underlying_entry=float(rec.get("underlying_entry", 0.0)),
        )
