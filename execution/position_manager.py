"""Single-writer position lifecycle: 2-tick confirmed peak, Unified/3-Rung exits,
micro-stub guard, and atomic persistence.
"""

from __future__ import annotations

from datetime import date, datetime
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Set
import uuid

from core import clock
from core import config as cfg
from core.io_utils import append_jsonl_locked, atomic_write_json
from core import models as m
from execution.execution_engine import compute_order_charges, round_to_tick
from strategy import exits

log = logging.getLogger("expansion.position_manager")


def _apply_unified_exit_floor(
    pos: m.Position,
    live_bid: float,
    profile: cfg.AssetProfile,
    be_buf_pts: float,
) -> Optional[str]:
    stage, floor_px, rung = exits.compute_unified_floor(
        entry_fill=pos.entry_fill,
        confirmed_peak_bid=pos.peak_bid,
        opt_risk_pts=pos.opt_risk_pts,
        be_buf_pts=be_buf_pts,
        lot_size=pos.contract.lot_size,
        tick_size=pos.tick_size,
        profile=profile,
        prev_floor=pos.current_opt_sl if pos.active_rung >= 1 else 0.0,
    )
    if floor_px > pos.current_opt_sl:
        pos.current_opt_sl = floor_px
        pos.exit_stage = stage
    elif pos.exit_stage != "STAGE2_OFI_LOCK" and rung >= pos.active_rung:
        pos.exit_stage = stage
    if rung > pos.active_rung:
        pos.active_rung = rung
    if pos.active_rung >= 1:
        pos.underlying_sl_active = False
        pos.state = m.PositionState.OPEN_LOCKED
    return exits.check_unified_target_hit(
        pos, live_bid, pos.contract.lot_size, pos.tick_size, profile
    )


def evaluate_three_rung_management(
    pos: m.Position,
    live_bid: float,
    profile: cfg.AssetProfile,
    be_buf_pts: float,
) -> Optional[str]:
    """Updates MFE/MAE and evaluates either Unified 2-Stage Convexity Exit or Classic
    3-Rung Floor.
    """
    if live_bid <= 0:
        return None
    if live_bid > pos.peak_bid:
        pos.peak_bid = live_bid
        pos.bars_since_peak = 0

    gain_pts = pos.peak_bid - pos.entry_fill
    pos.mfe_r = max(pos.mfe_r, gain_pts / pos.opt_risk_pts)
    pos.mae_r = min(pos.mae_r, (live_bid - pos.entry_fill) / pos.opt_risk_pts)

    if profile.use_unified_exit:
        return _apply_unified_exit_floor(pos, live_bid, profile, be_buf_pts)

    stage, new_sl, new_rung, r3_exit = exits.evaluate_classic_three_rung(
        entry_fill=pos.entry_fill,
        peak_bid=pos.peak_bid,
        live_bid=live_bid,
        opt_risk_pts=pos.opt_risk_pts,
        be_buf_pts=be_buf_pts,
        tick_size=pos.tick_size,
        profile=profile,
        cur_sl=pos.current_opt_sl,
        active_rung=pos.active_rung,
    )
    if pos.exit_stage != "STAGE2_OFI_LOCK" or r3_exit:
        pos.exit_stage = stage
    if new_sl > pos.current_opt_sl:
        pos.current_opt_sl = new_sl
    if new_rung > pos.active_rung:
        pos.active_rung = new_rung
    if pos.active_rung >= 1:
        pos.underlying_sl_active = False
        pos.state = m.PositionState.OPEN_LOCKED
    return r3_exit


def apply_stagnation_tighten(
    pos: m.Position, live_bid: float, profile: cfg.AssetProfile
) -> None:
    """Called on 5m bar close: if Rung >= 1 (Unified or Classic) and no new peak for N
    bars, tighten SL to midpoint.
    """
    exits.apply_stagnation_tighten_to_pos(pos, live_bid, profile)


def _format_sl_exit_reason(pos: m.Position, profile: cfg.AssetProfile) -> str:
    return exits.resolve_sl_exit_reason(pos, profile)


class PositionManager:
    """Sole writer of open_positions with atomic JSON persistence and JSONL closed-trade
    ledger.
    """

    def __init__(self, reports_dir: Optional[Path] = None) -> None:
        self.reports_dir = reports_dir or cfg.REPORTS_DIR
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        self.open_positions: Dict[str, m.Position] = {}
        self.closed_trades: List[m.ClosedTrade] = []
        self._state_file = self.reports_dir / "open_positions.json"
        self._trades_file = self.reports_dir / "trades.jsonl"

    def open_position(
        self,
        sig: m.Signal,
        fill: m.FillEvent,
        *,
        extra_telemetry: Optional[Dict[str, Any]] = None,
    ) -> m.Position:
        if fill.filled_lots <= 0 or fill.fill_price <= 0:
            raise ValueError("Cannot open a position without an entry fill")
        trade_id = f"TRD_{uuid.uuid4().hex[:10].upper()}"
        init_sl = max(
            sig.contract.tick_size,
            round_to_tick(fill.fill_price - sig.opt_risk_pts, sig.contract.tick_size),
        )
        telem = dict(sig.entry_telemetry)
        if extra_telemetry:
            telem.update(extra_telemetry)
        pos = m.Position(
            trade_id=trade_id,
            lane=sig.lane,
            profile_key=sig.profile_key,
            symbol=sig.symbol,
            contract=sig.contract,
            lots=fill.filled_lots,
            entry_ts=fill.fill_ts,
            entry_fill=fill.fill_price,
            initial_opt_sl=init_sl,
            current_opt_sl=init_sl,
            opt_risk_pts=sig.opt_risk_pts,
            underlying_entry=sig.underlying_price,
            underlying_sl=sig.underlying_sl,
            underlying_sl_active=True,
            state=m.PositionState.OPEN_ACTIVE,
            peak_bid=fill.fill_price,
            last_live_bid=fill.fill_price,
            exit_stage="OPEN_RISK",
            entry_charges_inr=fill.charges_inr,
            setup_reason=sig.setup_reason,
            shadow_tags=sig.shadow_tags,
            entry_telemetry=telem,
        )
        self.open_positions[trade_id] = pos
        self.persist_open_positions()
        return pos

    def _evaluate_tick_stops(
        self,
        pos: m.Position,
        profile: cfg.AssetProfile,
        live_bid: float,
        previous_bid: Optional[float],
        underlying_ltp: float,
        count_underlying_breach: bool,
    ) -> Optional[str]:
        u_breached = False
        if underlying_ltp > 0:
            u_breached = (
                pos.contract.side == m.Side.CE and underlying_ltp <= pos.underlying_sl
            ) or (
                pos.contract.side == m.Side.PE and underlying_ltp >= pos.underlying_sl
            )
        underlying_healthy = (underlying_ltp > 0) and (not u_breached)

        if underlying_ltp > 0 and exits.is_catastrophic_underlying_breach(
            pos.contract.side, underlying_ltp, pos.underlying_entry, pos.underlying_sl
        ):
            return "EXIT_UNDERLYING_SL"

        repeated_stub = bool(
            previous_bid
            and exits.is_micro_stub_glitch(
                previous_bid, pos.entry_fill, underlying_healthy
            )
        )
        if exits.is_catastrophic_opt_breach(
            live_bid,
            pos.entry_fill,
            pos.opt_risk_pts,
            underlying_healthy and not repeated_stub,
        ):
            return "EXIT_OPT_SL"

        prev_breach = (pos.sl_breach_ticks, pos.u_sl_breach_ticks)
        if live_bid <= pos.current_opt_sl:
            if not exits.is_micro_stub_glitch(
                live_bid, pos.entry_fill, underlying_healthy
            ):
                if exits.check_sl_breach_tick(
                    pos, live_bid, profile, underlying_healthy, repeated_stub
                ):
                    return _format_sl_exit_reason(pos, profile)
        else:
            pos.sl_breach_ticks = max(0, pos.sl_breach_ticks - 1)

        if self._check_underlying_sl_tick(
            pos, live_bid, underlying_ltp, u_breached, count_underlying_breach
        ):
            return "EXIT_UNDERLYING_SL"

        if (pos.sl_breach_ticks, pos.u_sl_breach_ticks) != prev_breach:
            self.persist_open_positions()
        return None

    @staticmethod
    def _check_underlying_sl_tick(
        pos: m.Position,
        live_bid: float,
        underlying_ltp: float,
        u_breached: bool,
        count_underlying_breach: bool,
    ) -> bool:
        if not (
            count_underlying_breach
            and pos.underlying_sl_active
            and pos.active_rung == 0
            and underlying_ltp > 0
        ):
            return False
        if u_breached and live_bid < pos.entry_fill:
            pos.u_sl_breach_ticks += 1
            return pos.u_sl_breach_ticks >= 2
        pos.u_sl_breach_ticks = 0
        return False

    def on_tick(
        self,
        trade_id: str,
        live_bid: float,
        underlying_ltp: float,
        now: datetime,
        *,
        require_2tick_peak: bool = True,
        opt_micro: Optional[Any] = None,
        executable_bid: Optional[float] = None,
        count_underlying_breach: bool = True,
    ) -> Optional[str]:
        """Evaluates live tick for 2-tick confirmed peak, Unified/3-Rung + dynamic OFI
        floors, catastrophic SL, and underlying SL.
        """
        pos = self.open_positions.get(trade_id)
        if pos is None or live_bid <= 0:
            return None
        profile = cfg.PROFILES[pos.profile_key]
        replay_bid = live_bid if executable_bid is None else executable_bid
        if pos.tick_trail_complete and replay_bid > 0:
            pos.tick_trail.append((now.isoformat(), replay_bid, underlying_ltp))
        previous_bid = pos.last_live_bid

        exits.capture_entry_iv(pos, opt_micro)
        if opt_micro is not None:
            live_iv = getattr(opt_micro, "iv", None)
            if live_iv is not None and float(live_iv) > 0:
                pos.entry_telemetry["last_observed_iv"] = round(float(live_iv), 4)

        est_sell_chg = compute_order_charges(
            pos.contract.exchange, "SELL", pos.total_units, live_bid
        )["total"]
        be_buf_pts = exits.compute_be_buf_pts(
            pos.entry_charges_inr,
            est_sell_chg,
            pos.total_units,
            pos.tick_size,
            profile.exit_slip_ticks,
        )

        pos.mae_r = min(pos.mae_r, (live_bid - pos.entry_fill) / pos.opt_risk_pts)
        if require_2tick_peak:
            conf_pk, new_last = exits.confirmed_peak(pos.last_live_bid, live_bid)
            pos.last_live_bid = new_last
            eval_bid = conf_pk if conf_pk > 0 else pos.peak_bid
        else:
            pos.last_live_bid = live_bid
            eval_bid = live_bid

        prev_rung = pos.active_rung
        prev_sl = pos.current_opt_sl
        prev_peak = pos.peak_bid
        r3_exit = evaluate_three_rung_management(pos, eval_bid, profile, be_buf_pts)
        if pos.peak_bid > prev_peak:
            pos.entry_telemetry["peak_ts"] = now.isoformat()
            pos.entry_telemetry["time_to_mfe_sec"] = round(
                max(0.0, (now - pos.entry_ts).total_seconds()), 1
            )
        if r3_exit is not None:
            return r3_exit

        if opt_micro is not None and (
            (pos.active_rung >= 2 and pos.mfe_r >= 1.50)
            or (pos.active_rung == 0 and pos.mfe_r >= 0.70)
        ):
            dyn_stage = exits.apply_dynamic_ofi_floor_to_pos(
                pos, opt_micro, be_buf_pts, replay_bid
            )
            if dyn_stage == "STAGE1_OFI_SHIELD":
                pos.underlying_sl_active = False
                pos.state = m.PositionState.OPEN_LOCKED

        if pos.active_rung != prev_rung or pos.current_opt_sl > prev_sl:
            self.persist_open_positions()

        return self._evaluate_tick_stops(
            pos,
            profile,
            live_bid,
            previous_bid,
            underlying_ltp,
            count_underlying_breach,
        )

    def on_5m_bar_close(
        self, trade_id: str, live_bid: float, *, live_iv: Optional[float] = None
    ) -> Optional[str]:
        """Handles unified Dead-Trade Guard, dynamic IV-Crush stall guard, pre-Rung-1
        stall, and stagnation tighten.
        """
        pos = self.open_positions.get(trade_id)
        if pos is None:
            return None
        profile = cfg.PROFILES[pos.profile_key]
        pos.bars_held += 1

        # Unified Dead-Trade Time Guard
        if pos.active_rung == 0:
            dt_exit = exits.check_pos_dead_trade(pos, live_bid, profile)
            if dt_exit is not None:
                return dt_exit
            iv_exit = exits.check_iv_crush_stall(
                pos.bars_held, pos.mfe_r, pos.entry_iv, live_iv
            )
            if iv_exit is not None:
                return iv_exit

        if (
            pos.active_rung == 0
            and profile.stall_max_bars > 0
            and pos.bars_held >= profile.stall_max_bars
            and (pos.mfe_r < profile.stall_min_mfe_r or live_bid <= pos.entry_fill)
        ):
            return "EXIT_STALL_TIME"

        apply_stagnation_tighten(pos, live_bid, profile)
        self.persist_open_positions()
        return None

    def check_clock_exit(self, trade_id: str, now: datetime) -> Optional[str]:
        """Checks hard EOD flatten (CAS 2.0 for NSE; US-DST summer/winter for MCX) and
        Wed
        Crude / Thu NatGas EIA flatten.
        """
        pos = self.open_positions.get(trade_id)
        if pos is None:
            return None
        profile = cfg.PROFILES[pos.profile_key]
        hm = clock.hhmm(now)
        is_summer = clock.is_us_dst(now)
        eod_hm = (
            profile.eod_flatten_hhmm_summer
            if is_summer
            else profile.eod_flatten_hhmm_winter
        )
        if hm >= eod_hm:
            return "EXIT_EOD"
        if clock.is_eia_flatten_window(pos.symbol, now, active_rung=pos.active_rung):
            return "EXIT_EIA_FLATTEN"
        return None

    def close_position(
        self,
        trade_id: str,
        exit_fill: m.FillEvent,
        *,
        underlying_exit_px: Optional[float] = None,
    ) -> m.ClosedTrade:
        pos = self.open_positions[trade_id]
        if exit_fill.filled_lots != pos.lots or exit_fill.fill_price <= 0:
            raise ValueError("Closing fill must cover the open position")
        gross = round((exit_fill.fill_price - pos.entry_fill) * pos.total_units, 2)
        total_chg = round(pos.entry_charges_inr + exit_fill.charges_inr, 2)
        net = round(gross - total_chg, 2)
        net_r = round(net / max(1.0, pos.position_1r_inr), 4)
        if pos.opt_risk_pts > 0 and exit_fill.fill_price > 0:
            fill_r = (exit_fill.fill_price - pos.entry_fill) / pos.opt_risk_pts
            pos.mfe_r = max(pos.mfe_r, fill_r)
            pos.mae_r = min(pos.mae_r, fill_r)

        telem = dict(pos.entry_telemetry)
        hold_sec = round(max(0.0, (exit_fill.fill_ts - pos.entry_ts).total_seconds()), 1)
        telem["hold_duration_sec"] = hold_sec
        telem["giveback_r"] = round(max(0.0, pos.mfe_r - net_r), 3)
        if telem.get("time_to_mfe_sec") is None:
            telem["time_to_mfe_sec"] = hold_sec if pos.mfe_r > 0 else 0.0
        last_iv = telem.pop("last_observed_iv", None)
        entry_iv = telem.get("opt_iv") or pos.entry_iv
        if last_iv is not None and float(last_iv) > 0:
            telem["exit_iv"] = round(float(last_iv), 4)
            if entry_iv is not None and float(entry_iv) > 0:
                telem["iv_change_in_trade_pct"] = round(
                    ((float(last_iv) - float(entry_iv)) / float(entry_iv)) * 100.0, 2
                )
        if underlying_exit_px is not None and float(underlying_exit_px) > 0:
            u_ex = float(underlying_exit_px)
            telem["u_exit_price"] = round(u_ex, 2)
            u_atr = telem.get("u_atr14")
            if u_atr is not None and float(u_atr) > 0 and pos.underlying_entry > 0:
                signed_u = (
                    (u_ex - pos.underlying_entry)
                    if pos.contract.side == m.Side.CE
                    else (pos.underlying_entry - u_ex)
                )
                telem["u_move_in_trade_atr"] = round(signed_u / float(u_atr), 3)

        closed = m.ClosedTrade(
            trade_id=pos.trade_id,
            lane=pos.lane,
            profile_key=pos.profile_key,
            symbol=pos.symbol,
            contract_key=pos.contract.instrument_key,
            trading_symbol=pos.contract.trading_symbol,
            side=pos.contract.side,
            lot_size=pos.contract.lot_size,
            lots=pos.lots,
            entry_ts=pos.entry_ts,
            exit_ts=exit_fill.fill_ts,
            entry_fill=pos.entry_fill,
            exit_fill=exit_fill.fill_price,
            initial_opt_risk_pts=pos.opt_risk_pts,
            exit_reason=exit_fill.exit_reason or "EXIT_MANUAL",
            gross_pnl_inr=gross,
            charges_inr=total_chg,
            net_pnl_inr=net,
            net_r=net_r,
            mfe_r=round(pos.mfe_r, 4),
            mae_r=round(pos.mae_r, 4),
            bars_held=pos.bars_held,
            active_rung_reached=pos.active_rung,
            exit_stage=pos.exit_stage,
            setup_reason=pos.setup_reason,
            shadow_tags=pos.shadow_tags,
            entry_telemetry=telem,
            tick_trail=tuple(pos.tick_trail) if pos.tick_trail_complete else (),
            tick_size=pos.tick_size,
        )
        # Write-ahead to durable closed-trade ledger BEFORE removing from open_positions
        self._append_closed_trade(closed)
        self.open_positions.pop(trade_id, None)
        self.closed_trades.append(closed)
        self.persist_open_positions()
        return closed

    def persist_open_positions(self) -> None:
        """Atomic JSON persistence (write tmp -> fsync -> os.replace) for crash/restart
        recovery.
        """
        payload = {}
        for tid, p in self.open_positions.items():
            payload[tid] = {
                "trade_id": p.trade_id,
                "lane": p.lane.value,
                "profile_key": p.profile_key,
                "symbol": p.symbol,
                "contract": {
                    "symbol": p.contract.symbol,
                    "exchange": p.contract.exchange,
                    "instrument_key": p.contract.instrument_key,
                    "trading_symbol": p.contract.trading_symbol,
                    "side": p.contract.side.value,
                    "strike": p.contract.strike,
                    "expiry": p.contract.expiry.isoformat(),
                    "lot_size": p.contract.lot_size,
                    "tick_size": p.contract.tick_size,
                    "freeze_qty": p.contract.freeze_qty,
                },
                "lots": p.lots,
                "entry_ts": p.entry_ts.isoformat(),
                "entry_fill": p.entry_fill,
                "initial_opt_sl": p.initial_opt_sl,
                "current_opt_sl": p.current_opt_sl,
                "opt_risk_pts": p.opt_risk_pts,
                "underlying_entry": p.underlying_entry,
                "underlying_sl": p.underlying_sl,
                "underlying_sl_active": p.underlying_sl_active,
                "state": p.state.value,
                "peak_bid": p.peak_bid,
                "last_live_bid": p.last_live_bid,
                "exit_stage": p.exit_stage,
                "active_rung": p.active_rung,
                "bars_held": p.bars_held,
                "bars_since_peak": p.bars_since_peak,
                "mfe_r": p.mfe_r,
                "mae_r": p.mae_r,
                "sl_breach_ticks": p.sl_breach_ticks,
                "u_sl_breach_ticks": p.u_sl_breach_ticks,
                "entry_charges_inr": p.entry_charges_inr,
                "entry_iv": p.entry_iv,
                "setup_reason": p.setup_reason,
                "pending_exit_reason": p.pending_exit_reason,
                "shadow_tags": list(p.shadow_tags),
                "entry_telemetry": dict(p.entry_telemetry),
            }
        atomic_write_json(self._state_file, payload, indent=2)

    def _closed_trade_ids_on_disk(self) -> Set[str]:
        closed_ids: Set[str] = set()
        if not self._trades_file.is_file():
            return closed_ids
        try:
            for line in self._trades_file.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                    tid = rec.get("trade_id") if isinstance(rec, dict) else None
                    if tid:
                        closed_ids.add(str(tid))
                except Exception as exc:
                    log.debug("Skipping malformed closed trade line: %s", exc)
                    continue
        except Exception as exc:
            log.warning("Failed scanning trades ledger for closed IDs: %s", exc)
        return closed_ids

    def load_open_positions(self) -> int:
        if not self._state_file.is_file():
            return 0
        try:
            raw = json.loads(self._state_file.read_text(encoding="utf-8"))
        except Exception as exc:
            log.warning(
                "Corrupt open_positions.json (%s); starting with empty open positions",
                exc,
            )
            return 0
        if not isinstance(raw, dict):
            log.warning(
                "Invalid open_positions.json root type %s; ignoring", type(raw).__name__
            )
            return 0
        closed_ids = self._closed_trade_ids_on_disk()
        self.open_positions.clear()
        for tid, d in raw.items():
            if str(tid) in closed_ids:
                continue
            try:
                cd = d["contract"]
                c = m.Contract(
                    symbol=cd["symbol"],
                    exchange=cd["exchange"],
                    instrument_key=cd["instrument_key"],
                    trading_symbol=cd["trading_symbol"],
                    side=m.Side(cd["side"]),
                    strike=float(cd["strike"]),
                    expiry=date.fromisoformat(cd["expiry"]),
                    lot_size=int(cd["lot_size"]),
                    tick_size=float(cd["tick_size"]),
                    freeze_qty=int(cd.get("freeze_qty", 0)),
                )
                self.open_positions[tid] = m.Position(
                    trade_id=d["trade_id"],
                    lane=m.Lane(d["lane"]),
                    profile_key=d["profile_key"],
                    symbol=d["symbol"],
                    contract=c,
                    lots=int(d["lots"]),
                    entry_ts=datetime.fromisoformat(d["entry_ts"]),
                    entry_fill=float(d["entry_fill"]),
                    initial_opt_sl=float(d["initial_opt_sl"]),
                    current_opt_sl=float(d["current_opt_sl"]),
                    opt_risk_pts=float(d["opt_risk_pts"]),
                    underlying_entry=float(d["underlying_entry"]),
                    underlying_sl=float(d["underlying_sl"]),
                    underlying_sl_active=bool(d["underlying_sl_active"]),
                    state=m.PositionState(d["state"]),
                    peak_bid=float(d["peak_bid"]),
                    last_live_bid=float(d["last_live_bid"])
                    if d.get("last_live_bid") is not None
                    else float(d["peak_bid"]),
                    exit_stage=str(d.get("exit_stage", "OPEN_RISK")),
                    active_rung=int(d["active_rung"]),
                    bars_held=int(d["bars_held"]),
                    bars_since_peak=int(d["bars_since_peak"]),
                    mfe_r=float(d["mfe_r"]),
                    mae_r=float(d["mae_r"]),
                    sl_breach_ticks=int(d.get("sl_breach_ticks", 0)),
                    u_sl_breach_ticks=int(d.get("u_sl_breach_ticks", 0)),
                    entry_charges_inr=float(d["entry_charges_inr"]),
                    entry_iv=float(d["entry_iv"])
                    if d.get("entry_iv") is not None
                    else None,
                    setup_reason=str(d.get("setup_reason", "")),
                    pending_exit_reason=str(d.get("pending_exit_reason", "")),
                    tick_trail_complete=False,
                    shadow_tags=tuple(d.get("shadow_tags", ())),
                    entry_telemetry=dict(d.get("entry_telemetry") or {}),
                )
            except Exception as exc:
                log.warning("Skipping corrupt open position record %s: %s", tid, exc)
        return len(self.open_positions)

    def _append_closed_trade(self, t: m.ClosedTrade) -> None:
        rec = {
            "trade_id": t.trade_id,
            "lane": t.lane.value,
            "symbol": t.symbol,
            "contract_key": t.contract_key,
            "trading_symbol": t.trading_symbol,
            "side": t.side.value,
            "lot_size": t.lot_size,
            "lots": t.lots,
            "entry_ts": t.entry_ts.isoformat(),
            "exit_ts": t.exit_ts.isoformat(),
            "entry_fill": t.entry_fill,
            "exit_fill": t.exit_fill,
            "initial_opt_risk_pts": t.initial_opt_risk_pts,
            "exit_reason": t.exit_reason,
            "exit_stage": t.exit_stage,
            "gross_pnl_inr": t.gross_pnl_inr,
            "charges_inr": t.charges_inr,
            "net_pnl_inr": t.net_pnl_inr,
            "net_r": t.net_r,
            "mfe_r": t.mfe_r,
            "mae_r": t.mae_r,
            "bars_held": t.bars_held,
            "active_rung_reached": t.active_rung_reached,
            "setup_reason": t.setup_reason,
            "shadow_tags": list(t.shadow_tags),
            "entry_telemetry": dict(t.entry_telemetry),
            "strategy_version": cfg.STRATEGY_VERSION,
            "checkpoint": cfg.STRATEGY_CHECKPOINT,
        }
        append_jsonl_locked(self._trades_file, rec)
