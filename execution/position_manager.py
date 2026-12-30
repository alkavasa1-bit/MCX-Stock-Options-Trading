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
from core.io_utils import append_jsonl_locked, atomic_write_json, read_jsonl
from core import models as m
from core.pricing import compute_opt_risk_pts, compute_order_charges, round_to_tick
from core.provenance import provenance_fields
from execution import exits

log = logging.getLogger("expansion.position_manager")
_MAX_TICK_TRAIL_LEN = 25_000


def _compact_tick_trail(
    trail: List[tuple[str, float, float]],
) -> List[tuple[str, float, float]]:
    """Stride-2 downsampling when tick_trail exceeds _MAX_TICK_TRAIL_LEN, preserving
    first tick, peak-bid tick, trough-bid tick, and latest tick.
    """
    if len(trail) <= _MAX_TICK_TRAIL_LEN:
        return trail
    peak_idx = max(range(len(trail)), key=lambda i: trail[i][1])
    trough_idx = min(range(len(trail)), key=lambda i: trail[i][1])
    keep = {0, len(trail) - 1, peak_idx, trough_idx}
    return [t for i, t in enumerate(trail) if (i % 2 == 0) or (i in keep)]


def evaluate_three_rung_management(
    pos: m.Position,
    live_bid: float,
    profile: cfg.AssetProfile,
    be_buf_pts: float,
    *,
    target_bid: Optional[float] = None,
    update_mae: bool = True,
) -> Optional[str]:
    """Updates MFE/MAE and evaluates the retail R-Rung Floor + Trail."""
    if live_bid <= 0:
        return None
    if live_bid > pos.peak_bid:
        prev_peak = pos.peak_bid
        pos.peak_bid = live_bid
        if exits.is_meaningful_new_peak(
            live_bid, prev_peak, pos.tick_size, pos.opt_risk_pts
        ):
            pos.bars_since_peak = 0

    gain_pts = pos.peak_bid - pos.entry_fill
    pos.mfe_r = max(pos.mfe_r, gain_pts / pos.opt_risk_pts)
    if update_mae:
        pos.mae_r = min(pos.mae_r, (live_bid - pos.entry_fill) / pos.opt_risk_pts)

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
        target_bid=target_bid,
        units=pos.total_units,
    )
    pos.exit_stage = stage
    if new_sl > pos.current_opt_sl:
        pos.current_opt_sl = new_sl
    if new_rung > pos.active_rung:
        pos.active_rung = new_rung
    if exits.is_profit_locked(pos):
        pos.underlying_sl_active = False
        pos.state = m.PositionState.OPEN_LOCKED
    return r3_exit


def load_open_positions_from_disk(reports_dir: Path) -> Dict[str, m.Position]:
    """Shared SSOT loader for open_positions.json (excludes trades already closed on disk)."""
    state_file = reports_dir / "open_positions.json"
    trades_file = reports_dir / "trades.jsonl"
    if not state_file.is_file():
        return {}
    try:
        raw = json.loads(state_file.read_text(encoding="utf-8"))
    except Exception as exc:
        log.warning(
            "Corrupt open_positions.json (%s); starting with empty open positions",
            exc,
        )
        return {}
    if not isinstance(raw, dict):
        log.warning(
            "Invalid open_positions.json root type %s; ignoring", type(raw).__name__
        )
        return {}
    closed_ids: Set[str] = set()
    for rec in read_jsonl(
        trades_file,
        dict_only=True,
        on_error=lambda _p, exc: log.debug(
            "Skipping malformed closed trade line: %s", exc
        ),
    ):
        tid = rec.get("trade_id")
        if tid:
            closed_ids.add(str(tid))
    positions: Dict[str, m.Position] = {}
    for tid, d in raw.items():
        if str(tid) in closed_ids:
            continue
        try:
            cd = d.get("contract") or {}
            prof_key = str(d.get("profile_key") or "")
            prof_def = cfg.PROFILES.get(prof_key)
            entry_fill_v = float(d.get("entry_fill", 0.0))
            peak_bid_v = float(d.get("peak_bid", entry_fill_v))
            c = m.Contract(
                symbol=str(cd.get("symbol", d.get("symbol", ""))),
                exchange=str(cd.get("exchange", prof_def.exchange if prof_def else "MCX_FO")),
                instrument_key=str(cd.get("instrument_key", "")),
                trading_symbol=str(cd.get("trading_symbol", d.get("symbol", ""))),
                side=m.Side(str(cd.get("side", "CE"))),
                strike=float(cd.get("strike", 0.0)),
                expiry=date.fromisoformat(str(cd["expiry"]))
                if cd.get("expiry")
                else clock.today_ist(),
                lot_size=int(cd.get("lot_size", 0)),
                tick_size=float(cd.get("tick_size", 0.05)),
                freeze_qty=int(cd.get("freeze_qty", 0)),
            )
            lots_v = int(d.get("lots", 0))
            opt_risk_v = float(d.get("opt_risk_pts", 0.0))
            if (
                prof_def is None
                or lots_v <= 0
                or c.lot_size <= 0
                or entry_fill_v <= 0
                or opt_risk_v <= 0
                or c.tick_size <= 0
            ):
                log.warning(
                    "Skipping corrupted recovered position %s (profile=%s lots=%s lot_size=%s entry=%s risk=%s tick=%s)",
                    tid,
                    prof_key,
                    lots_v,
                    c.lot_size,
                    entry_fill_v,
                    opt_risk_v,
                    c.tick_size,
                )
                continue
            positions[tid] = m.Position(
                trade_id=str(d.get("trade_id", tid)),
                lane=m.Lane(str(d["lane"])),
                profile_key=prof_key,
                symbol=str(d.get("symbol", c.symbol)),
                contract=c,
                lots=lots_v,
                entry_ts=datetime.fromisoformat(str(d["entry_ts"])),
                entry_fill=entry_fill_v,
                initial_opt_sl=float(d.get("initial_opt_sl", 0.0)),
                current_opt_sl=float(d.get("current_opt_sl", 0.0)),
                opt_risk_pts=opt_risk_v,
                underlying_entry=float(d.get("underlying_entry", 0.0)),
                underlying_sl=float(d.get("underlying_sl", 0.0)),
                underlying_sl_active=bool(d.get("underlying_sl_active", True)),
                state=m.PositionState(str(d.get("state", m.PositionState.OPEN_ACTIVE.value))),
                peak_bid=peak_bid_v,
                last_live_bid=float(d["last_live_bid"])
                if d.get("last_live_bid") is not None
                else peak_bid_v,
                exit_stage=str(d.get("exit_stage", "OPEN_RISK")),
                active_rung=int(d.get("active_rung", 0)),
                bars_held=int(d.get("bars_held", 0)),
                bars_since_peak=int(d.get("bars_since_peak", 0)),
                mfe_r=float(d.get("mfe_r", 0.0)),
                mae_r=float(d.get("mae_r", 0.0)),
                sl_breach_ticks=int(d.get("sl_breach_ticks", 0)),
                u_sl_breach_ticks=int(d.get("u_sl_breach_ticks", 0)),
                entry_charges_inr=float(d.get("entry_charges_inr", 0.0)),
                entry_iv=float(d["entry_iv"])
                if d.get("entry_iv") is not None
                else None,
                setup_reason=str(d.get("setup_reason", "")),
                pending_exit_reason=str(d.get("pending_exit_reason", "")),
                last_5m_eval_bucket_iso=str(d.get("last_5m_eval_bucket_iso", "")),
                tick_trail=[
                    (str(x[0]), float(x[1]), float(x[2]))
                    for x in (d.get("tick_trail") or [])
                    if isinstance(x, (list, tuple)) and len(x) >= 3
                ],
                tick_trail_complete=bool(d.get("tick_trail_complete", False)),
                shadow_tags=tuple(d.get("shadow_tags", ())),
                entry_telemetry=dict(d.get("entry_telemetry") or {}),
            )
        except Exception as exc:
            log.warning("Skipping corrupt open position record %s: %s", tid, exc)
    return positions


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
        self._shadow_exits_file = self.reports_dir / "shadow_exits.jsonl"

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
        eff_opt_risk_pts = sig.opt_risk_pts
        eff_u_sl = sig.underlying_sl
        telem = dict(sig.entry_telemetry)
        if (
            abs(fill.fill_price - sig.signal_ask) > 1e-6
            and sig.delta_used > 0
            and sig.underlying_price > 0
            and sig.underlying_sl > 0
            and sig.profile_key in cfg.PROFILES
        ):
            prof = cfg.get_symbol_profile(sig.symbol, sig.profile_key)
            u_sl_dist = abs(sig.underlying_price - sig.underlying_sl)
            orig_struct_pts = float(telem.get("structural_risk_pts") or 0.0)
            struct_u_sl_dist = (
                orig_struct_pts / sig.delta_used
                if orig_struct_pts > 0.0
                else u_sl_dist
            )
            eff_opt_risk_pts = compute_opt_risk_pts(
                prof,
                sig.contract.tick_size,
                fill.fill_price,
                sig.delta_used,
                struct_u_sl_dist,
            )
            min_opt_pct = float(
                getattr(prof, "min_opt_risk_pct", cfg.MIN_OPT_RISK_PCT)
            )
            min_opt_risk = max(
                4.0 * sig.contract.tick_size, min_opt_pct * fill.fill_price
            )
            max_opt_risk = prof.max_opt_risk_pct * fill.fill_price
            raw_struct = (
                orig_struct_pts
                if orig_struct_pts > 0.0
                else (sig.delta_used * u_sl_dist)
            )
            clamp_mode = (
                "FLOOR"
                if raw_struct < min_opt_risk
                else ("CAP" if raw_struct > max_opt_risk else "STRUCTURAL")
            )
            if clamp_mode == "FLOOR":
                u_sl_dist = max(
                    u_sl_dist, eff_opt_risk_pts / max(0.25, sig.delta_used)
                )
                eff_u_sl = (
                    (sig.underlying_price - u_sl_dist)
                    if sig.contract.side == m.Side.CE
                    else (sig.underlying_price + u_sl_dist)
                )
            telem["opt_risk_pts"] = eff_opt_risk_pts
            telem["risk_clamp_mode"] = clamp_mode
        prof_for_floor = (
            cfg.get_symbol_profile(sig.symbol, sig.profile_key)
            if sig.profile_key in cfg.PROFILES
            else None
        )
        min_opt_pct = float(
            getattr(prof_for_floor, "min_opt_risk_pct", cfg.MIN_OPT_RISK_PCT)
            if prof_for_floor is not None
            else cfg.MIN_OPT_RISK_PCT
        )
        min_opt_floor = round_to_tick(
            max(4.0 * sig.contract.tick_size, min_opt_pct * fill.fill_price),
            sig.contract.tick_size,
        )
        if eff_opt_risk_pts < min_opt_floor:
            log.warning(
                "Clamping undersized opt_risk_pts %.4f -> %.4f for %s (entry=%.2f)",
                eff_opt_risk_pts,
                min_opt_floor,
                sig.symbol,
                fill.fill_price,
            )
            eff_opt_risk_pts = min_opt_floor
            telem["opt_risk_pts"] = eff_opt_risk_pts
            telem["risk_clamp_mode"] = "FLOOR"
        init_sl = max(
            sig.contract.tick_size,
            round_to_tick(fill.fill_price - eff_opt_risk_pts, sig.contract.tick_size),
        )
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
            opt_risk_pts=eff_opt_risk_pts,
            underlying_entry=sig.underlying_price,
            underlying_sl=eff_u_sl,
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
        underlying_stale = underlying_ltp <= 0

        if (
            pos.underlying_sl_active
            and not exits.is_profit_locked(pos)
            and underlying_ltp > 0
            and exits.is_catastrophic_underlying_breach(
                pos.contract.side, underlying_ltp, pos.underlying_entry, pos.underlying_sl
            )
        ):
            return "EXIT_UNDERLYING_SL"

        repeated_stub = bool(
            previous_bid
            and exits.is_micro_stub_glitch(
                previous_bid,
                pos.entry_fill,
                underlying_healthy,
                underlying_stale=underlying_stale,
            )
        )
        if exits.is_catastrophic_opt_breach(
            live_bid,
            pos.entry_fill,
            pos.opt_risk_pts,
            underlying_healthy and not repeated_stub,
            underlying_stale=underlying_stale and not repeated_stub,
        ):
            return "EXIT_OPT_SL"

        prev_breach = (pos.sl_breach_ticks, pos.u_sl_breach_ticks)
        if live_bid <= pos.current_opt_sl:
            if not exits.is_micro_stub_glitch(
                live_bid,
                pos.entry_fill,
                underlying_healthy,
                underlying_stale=underlying_stale,
            ):
                if exits.check_sl_breach_tick(
                    pos,
                    live_bid,
                    profile,
                    underlying_healthy,
                    repeated_stub,
                    underlying_stale=underlying_stale,
                ):
                    return exits.resolve_sl_exit_reason(pos, profile)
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
        del live_bid
        if not (
            count_underlying_breach
            and pos.underlying_sl_active
            and not exits.is_profit_locked(pos)
            and underlying_ltp > 0
        ):
            return False
        if u_breached:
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
        profile = cfg.get_symbol_profile(pos.symbol, pos.profile_key)
        replay_bid = live_bid if executable_bid is None else executable_bid
        if pos.tick_trail_complete and replay_bid > 0:
            keep_dup = max(2, int(profile.opt_stop_confirm_ticks))
            if (
                len(pos.tick_trail) >= keep_dup
                and all(
                    pos.tick_trail[-k][1] == replay_bid
                    and pos.tick_trail[-k][2] == underlying_ltp
                    for k in range(1, keep_dup + 1)
                )
            ):
                pos.tick_trail[-1] = (now.isoformat(), replay_bid, underlying_ltp)
            else:
                pos.tick_trail.append((now.isoformat(), replay_bid, underlying_ltp))
                if len(pos.tick_trail) > _MAX_TICK_TRAIL_LEN:
                    pos.tick_trail = _compact_tick_trail(pos.tick_trail)
        previous_bid = pos.last_live_bid

        exits.capture_entry_iv(pos, opt_micro)
        if opt_micro is not None:
            live_iv = getattr(opt_micro, "iv", None)
            if live_iv is not None and float(live_iv) > 0:
                pos.entry_telemetry["last_observed_iv"] = round(float(live_iv), 4)

        est_sell_chg = compute_order_charges(
            pos.contract.exchange, "SELL", pos.total_units, live_bid
        )["total"]
        book_walk = (
            max(0.0, float(live_bid) - float(executable_bid))
            if (executable_bid is not None and executable_bid > 0)
            else 0.0
        )
        be_buf_pts = exits.compute_be_buf_pts(
            pos.entry_charges_inr,
            est_sell_chg,
            pos.total_units,
            pos.tick_size,
            lots=pos.lots,
            book_walk_pts=book_walk,
        )

        u_breached_mae = (
            (pos.contract.side == m.Side.CE and underlying_ltp <= pos.underlying_sl)
            or (pos.contract.side == m.Side.PE and underlying_ltp >= pos.underlying_sl)
        ) if underlying_ltp > 0 else False
        u_healthy_mae = (underlying_ltp > 0) and (not u_breached_mae)
        u_stale_mae = underlying_ltp <= 0
        is_stub_tick = exits.is_micro_stub_glitch(
            live_bid, pos.entry_fill, u_healthy_mae, underlying_stale=u_stale_mae
        )
        if not is_stub_tick:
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
        can_execute = executable_bid is None or executable_bid > 0
        if can_execute:
            r3_exit = evaluate_three_rung_management(
                pos,
                eval_bid,
                profile,
                be_buf_pts,
                target_bid=replay_bid,
                update_mae=not is_stub_tick,
            )
            if pos.peak_bid > prev_peak:
                pos.entry_telemetry["peak_ts"] = now.isoformat()
                pos.entry_telemetry["time_to_mfe_sec"] = round(
                    max(0.0, (now - pos.entry_ts).total_seconds()), 1
                )
            if r3_exit is not None:
                return r3_exit



        shadow_exit_triggered = False
        if profile.exchange == "MCX_FO" and replay_bid > 0:
            newly_shadow = exits.evaluate_mcx_shadow_exits(
                pos, replay_bid, now, opt_micro=opt_micro
            )
            shadow_exit_triggered = bool(newly_shadow)
        if opt_micro is not None and replay_bid > 0:
            if exits.evaluate_shadow_ofi_profit_lock(
                pos, replay_bid, now, opt_micro=opt_micro, profile=profile
            ):
                shadow_exit_triggered = True

        if (
            pos.active_rung != prev_rung
            or pos.current_opt_sl > prev_sl
            or shadow_exit_triggered
        ):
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
        self,
        trade_id: str,
        live_bid: float,
        *,
        now: Optional[datetime] = None,
        live_iv: Optional[float] = None,
        holding_trend: bool = False,
        u_ofi_z: Optional[float] = None,
    ) -> Optional[str]:
        """Advances 5m bar-held counter, evaluates MCX shadow diagnostics, and fires live EXIT_DEAD_TRADE."""
        del u_ofi_z
        pos = self.open_positions.get(trade_id)
        if pos is None:
            return None
        profile = cfg.get_symbol_profile(pos.symbol, pos.profile_key)
        pos.bars_held += 1
        pos.bars_since_peak = int(getattr(pos, "bars_since_peak", 0)) + 1

        if profile.exchange == "MCX_FO" and live_bid > 0:
            exits.evaluate_mcx_shadow_exits(
                pos, live_bid, now or clock.now_ist(), live_iv=live_iv
            )

        dead_max_bars = int(getattr(cfg, "DEAD_TRADE_MAX_BARS", 6))
        stag_bars = int(getattr(cfg, "STAGNATION_BARS_SINCE_PEAK", 4))
        dead_max_peak_r = float(getattr(cfg, "DEAD_TRADE_MAX_PEAK_R", 0.50))
        if (
            not exits.is_profit_locked(pos)
            and not holding_trend
            and pos.bars_held >= dead_max_bars
            and pos.bars_since_peak >= stag_bars
            and pos.mfe_r < dead_max_peak_r
        ):
            self.persist_open_positions()
            return "EXIT_DEAD_TRADE"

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
        profile = cfg.get_symbol_profile(pos.symbol, pos.profile_key)
        hm = clock.hhmm(now)
        is_summer = clock.is_us_dst(now)
        eod_hm = (
            profile.eod_flatten_hhmm_summer
            if is_summer
            else profile.eod_flatten_hhmm_winter
        )
        if pos.entry_ts.date() < now.date():
            return "EXIT_EOD"
        if hm >= eod_hm:
            return "EXIT_EOD"
        if clock.is_eia_flatten_window(
            pos.symbol,
            now,
            active_rung=pos.active_rung,
            profit_locked=exits.is_profit_locked(pos),
        ):
            return "EXIT_EIA_FLATTEN"
        return None

    def close_position(
        self,
        trade_id: str,
        exit_fill: m.FillEvent,
        *,
        underlying_exit_px: Optional[float] = None,
        exit_top5_bid_qty: Optional[int] = None,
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
            pos.mae_r = min(pos.mae_r, fill_r)
            pos.mfe_r = max(pos.mfe_r, fill_r)

        telem = dict(pos.entry_telemetry)
        if exit_top5_bid_qty is not None and int(exit_top5_bid_qty) > 0:
            telem["exit_top5_bid_qty"] = int(exit_top5_bid_qty)
        struct_r_pts = float(telem.get("structural_risk_pts") or 0.0)
        if struct_r_pts > 0 and pos.total_units > 0:
            telem["structural_net_r"] = round(
                net / max(1.0, struct_r_pts * pos.total_units), 4
            )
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

        raw_ofi_lock = telem.get("shadow_ofi_lock")
        if isinstance(raw_ofi_lock, dict):
            trig_bid = float(raw_ofi_lock.get("trigger_bid") or 0.0)
            if trig_bid > 0.0:
                cf_gross = round((trig_bid - pos.entry_fill) * pos.total_units, 2)
                cf_sell_chg = compute_order_charges(
                    pos.contract.exchange, "SELL", pos.total_units, trig_bid
                )["total"]
                cf_total_chg = round(pos.entry_charges_inr + cf_sell_chg, 2)
                cf_net = round(cf_gross - cf_total_chg, 2)
                ofi_cf = dict(raw_ofi_lock)
                ofi_cf["cf_gross_pnl_inr"] = cf_gross
                ofi_cf["cf_charges_inr"] = cf_total_chg
                ofi_cf["cf_net_pnl_inr"] = cf_net
                ofi_cf["actual_net_pnl_inr"] = net
                ofi_cf["alpha_inr"] = round(cf_net - net, 2)
                telem["shadow_ofi_lock"] = ofi_cf

        raw_shadow_exits = telem.get("mcx_shadow_exits")
        if (
            pos.contract.exchange == "MCX_FO"
            and isinstance(raw_shadow_exits, dict)
            and raw_shadow_exits
        ):
            cf_summary: Dict[str, Dict[str, Any]] = {}
            for rule_name, rec in raw_shadow_exits.items():
                if not isinstance(rec, dict):
                    continue
                trig_bid = float(rec.get("trigger_bid") or 0.0)
                if trig_bid <= 0.0:
                    continue
                cf_gross = round((trig_bid - pos.entry_fill) * pos.total_units, 2)
                cf_sell_chg = compute_order_charges(
                    pos.contract.exchange, "SELL", pos.total_units, trig_bid
                )["total"]
                cf_total_chg = round(pos.entry_charges_inr + cf_sell_chg, 2)
                cf_net = round(cf_gross - cf_total_chg, 2)
                alpha_inr = round(cf_net - net, 2)
                enriched = dict(rec)
                enriched["cf_gross_pnl_inr"] = cf_gross
                enriched["cf_charges_inr"] = cf_total_chg
                enriched["cf_net_pnl_inr"] = cf_net
                enriched["actual_net_pnl_inr"] = net
                enriched["alpha_inr"] = alpha_inr
                cf_summary[rule_name] = enriched
            if cf_summary:
                telem["mcx_shadow_exits"] = cf_summary
                append_jsonl_locked(
                    self._shadow_exits_file,
                    {
                        "trade_id": pos.trade_id,
                        "lane": pos.lane.value,
                        "profile_key": pos.profile_key,
                        "symbol": pos.symbol,
                        "trading_symbol": pos.contract.trading_symbol,
                        "side": pos.contract.side.value,
                        "setup_reason": pos.setup_reason,
                        "entry_ts": pos.entry_ts.isoformat(),
                        "exit_ts": exit_fill.fill_ts.isoformat(),
                        "entry_fill": pos.entry_fill,
                        "actual_exit_fill": exit_fill.fill_price,
                        "actual_exit_reason": exit_fill.exit_reason or "EXIT_MANUAL",
                        "actual_net_pnl_inr": net,
                        "actual_net_r": net_r,
                        "mfe_r": round(pos.mfe_r, 4),
                        "rules": cf_summary,
                        **provenance_fields(),
                    },
                )

        if exit_fill.exit_reason == "EXIT_RUNG3_TARGET":
            pos.active_rung = max(pos.active_rung, 3)
            pos.exit_stage = "RUNG_3"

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
            underlying_sl=pos.underlying_sl,
            underlying_entry=pos.underlying_entry,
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
                "last_5m_eval_bucket_iso": p.last_5m_eval_bucket_iso,
                "tick_trail": [
                    list(t) for t in _compact_tick_trail(p.tick_trail)
                ],
                "tick_trail_complete": bool(p.tick_trail_complete),
                "shadow_tags": list(p.shadow_tags),
                "entry_telemetry": dict(p.entry_telemetry),
            }
        atomic_write_json(self._state_file, payload, indent=2)

    def load_open_positions(self, *, merge_only: bool = False) -> int:
        loaded = load_open_positions_from_disk(self.reports_dir)
        if merge_only:
            for tid, pos in loaded.items():
                if tid not in self.open_positions:
                    self.open_positions[tid] = pos
        else:
            self.open_positions = loaded
        return len(self.open_positions)

    def _append_closed_trade(self, t: m.ClosedTrade) -> None:
        rec = {
            "trade_id": t.trade_id,
            "lane": t.lane.value,
            "profile_key": t.profile_key,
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
            "underlying_sl": t.underlying_sl,
            "underlying_entry": t.underlying_entry,
            "tick_size": t.tick_size,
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
            "tick_trail": [list(pt) for pt in t.tick_trail],
            "entry_telemetry": dict(t.entry_telemetry),
            **provenance_fields(
                entry_params_snapshot=t.entry_telemetry.get("entry_params_snapshot")
            ),
        }
        append_jsonl_locked(self._trades_file, rec)
