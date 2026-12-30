"""4-variant counterfactual shadow evaluator powered by shared execution/exits.py math
(v4.7 Post-Exit Continuation).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields, replace
from datetime import datetime
import json
import logging
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from core import clock
from core import config as cfg
from core.io_utils import (
    append_jsonl_locked,
    atomic_write_json,
    atomic_write_text,
    file_lock,
)
from core import models as m
from core.pricing import (
    book_price,
    compute_order_charges,
    effective_quote_max_age,
    round_to_tick,
)
from core.provenance import provenance_fields
from execution import exits

log = logging.getLogger("shadow.evaluator")


@dataclass
class _PendingExitVariant:
    """Mutable state of an alternative exit variant that remained open when the live
    trade
    closed.
    """

    trade_id: str
    variant_id: str
    mode: str
    vspec: Dict[str, Any]
    lane: str
    profile_key: str
    symbol: str
    contract_key: str
    entry_day: str
    entry_fill: float
    r_pts: float
    tick_size: float
    exchange: str
    lots: int
    lot_size: int
    units: int
    entry_chg: float
    be_buf_pts: float
    cur_sl: float
    peak: float
    last_live: Optional[float]
    active_rung: int = 0
    sl_breach_ticks: int = 0
    side: str = ""
    underlying_sl: float = 0.0
    underlying_entry: float = 0.0
    u_sl_breach_ticks: int = 0
    entry_ts_iso: str = ""
    bars_held: int = 0
    bars_since_peak: int = 0
    last_5m_eval_bucket_iso: str = ""
    exit_stage: str = "OPEN_RISK"
    mfe_r: float = 0.0

    @property
    def current_opt_sl(self) -> float:
        return self.cur_sl

    @current_opt_sl.setter
    def current_opt_sl(self, val: float) -> None:
        self.cur_sl = float(val)

    @property
    def peak_bid(self) -> float:
        return self.peak

    @property
    def opt_risk_pts(self) -> float:
        return self.r_pts

    def _profile(self) -> cfg.AssetProfile:
        return cfg.get_symbol_profile(self.symbol, self.profile_key)


    def _check_stop(
        self,
        bid: float,
        eff_sl: float,
        locked: bool,
        prev_bid: Optional[float],
        underlying_ltp: float = 0.0,
    ) -> bool:
        profile = self._profile()
        u_stale = underlying_ltp <= 0
        if underlying_ltp > 0 and self.underlying_sl > 0 and self.side:
            u_breached = (
                self.side == "CE" and underlying_ltp <= self.underlying_sl
            ) or (self.side == "PE" and underlying_ltp >= self.underlying_sl)
            u_healthy = not u_breached
        elif underlying_ltp > 0:
            u_healthy = True
        else:
            u_healthy = False
        repeated_stub = bool(
            prev_bid
            and exits.is_micro_stub_glitch(
                prev_bid, self.entry_fill, u_healthy, underlying_stale=u_stale
            )
        )
        if exits.is_catastrophic_opt_breach(
            bid,
            self.entry_fill,
            self.r_pts,
            u_healthy and not repeated_stub,
            underlying_stale=u_stale and not repeated_stub,
        ):
            return True
        if bid <= eff_sl and not exits.is_micro_stub_glitch(
            bid, self.entry_fill, u_healthy, underlying_stale=u_stale
        ):
            self.sl_breach_ticks += 1
            req_ticks = (
                int(getattr(cfg, "PROFIT_LOCK_CONFIRM_TICKS", 1))
                if locked
                else profile.opt_stop_confirm_ticks
            )
            deep = exits.is_deep_sl_breach(
                bid,
                eff_sl,
                self.r_pts,
                self.entry_fill,
                u_healthy and not repeated_stub,
                underlying_stale=u_stale and not repeated_stub,
            )
            if self.sl_breach_ticks >= req_ticks or deep:
                return True
        else:
            self.sl_breach_ticks = max(0, self.sl_breach_ticks - 1)
        return False

    def is_profit_locked(self) -> bool:
        return exits.is_profit_locked(self)

    def _update_confirmed_peak(self, bid: float) -> Tuple[Optional[float], float]:
        prev_b = self.last_live
        conf_pk, self.last_live = exits.confirmed_peak(self.last_live, bid)
        if conf_pk > self.peak:
            prev_peak = self.peak
            self.peak = conf_pk
            if exits.is_meaningful_new_peak(
                conf_pk, prev_peak, self.tick_size, self.r_pts
            ):
                self.bars_since_peak = 0
        if self.r_pts > 0.0:
            self.mfe_r = max(self.mfe_r, (self.peak - self.entry_fill) / self.r_pts)
        return prev_b, conf_pk

    def _step_classic_3rung(
        self,
        bid: float,
        ts_iso: str,
        underlying_ltp: float,
        profile: Any,
        tick: float,
        opt_micro: Optional[Any] = None,
    ) -> Optional[Tuple[float, str, str]]:
        prof_ovs = (self.vspec.get("profile_overrides") or {}).get(self.profile_key)
        if isinstance(prof_ovs, dict) and prof_ovs:
            profile = replace(profile, **prof_ovs)
        scalar_ovs: Dict[str, Any] = {}
        for k in (
            "rung03_arm_r",
            "rung03_floor_r",
            "rung3_target_r",
            "post_rung2_trail_r",
        ):
            if k in self.vspec and self.vspec[k] is not None:
                scalar_ovs[k] = float(self.vspec[k])
        if "extra_rungs" in self.vspec:
            raw_ex = self.vspec.get("extra_rungs") or ()
            norm_ex: List[Tuple[float, float]] = []
            for item in raw_ex:
                try:
                    norm_ex.append((float(item[0]), float(item[1])))
                except (TypeError, ValueError, IndexError) as exc:
                    log.debug("Skipping malformed variant extra_rungs item %r: %s", item, exc)
                    continue
            scalar_ovs["extra_rungs"] = tuple(norm_ex)
        if scalar_ovs:
            profile = replace(profile, **scalar_ovs)
        prev_b, conf_pk = self._update_confirmed_peak(bid)
        eval_bid = conf_pk if conf_pk > 0 else self.peak
        stage, self.cur_sl, self.active_rung, r3_exit = exits.evaluate_classic_three_rung(
            self.entry_fill,
            self.peak,
            eval_bid,
            self.r_pts,
            self.be_buf_pts,
            tick,
            profile,
            self.cur_sl,
            self.active_rung,
            target_bid=bid,
            units=self.units,
        )
        self.exit_stage = stage

        bw_step_inr = float(self.vspec.get("big_winner_step_inr", 0.0) or 0.0)
        if bw_step_inr > 0.0 and self.units > 0 and self.r_pts > 0.0:
            peak_gain_inr = (self.peak - self.entry_fill) * float(self.units)
            mfe_r = (self.peak - self.entry_fill) / self.r_pts
            bw_arm_inr = float(self.vspec.get("big_winner_arm_inr", 0.0) or 0.0)
            bw_arm_r = float(self.vspec.get("big_winner_arm_r", 0.0) or 0.0)
            arm_inr_ok = (bw_arm_inr <= 0.0) or (peak_gain_inr >= bw_arm_inr)
            arm_r_ok = (bw_arm_r <= 0.0) or (mfe_r >= bw_arm_r)
            if (bw_arm_inr > 0.0 or bw_arm_r > 0.0) and arm_inr_ok and arm_r_ok:
                step_floor_inr = (
                    int(peak_gain_inr // bw_step_inr) * bw_step_inr
                ) - bw_step_inr
                step_floor_px = self.entry_fill + (step_floor_inr / float(self.units))
                min_trail_r = float(
                    self.vspec.get("big_winner_min_trail_r", 0.15) or 0.0
                )
                min_trail_pts = max(
                    bw_step_inr / float(self.units), min_trail_r * self.r_pts
                )
                g2_sl = round_to_tick(
                    min(step_floor_px, self.peak - min_trail_pts), tick
                )
                if g2_sl > self.cur_sl:
                    self.cur_sl = g2_sl

        if r3_exit is not None:
            exit_px = self._apply_exit_slippage(bid, r3_exit)
            return (exit_px, ts_iso, r3_exit)
        del opt_micro
        if self._check_stop(
            bid,
            self.cur_sl,
            self.is_profit_locked(),
            prev_b,
            underlying_ltp=underlying_ltp,
        ):
            exit_rsn = exits.resolve_sl_exit_reason(self, profile)
            exit_px = self._apply_exit_slippage(bid, exit_rsn)
            return (exit_px, ts_iso, exit_rsn)
        if (
            not self.is_profit_locked()
            and underlying_ltp > 0
            and self.underlying_sl > 0
            and self.side in ("CE", "PE")
        ):
            side_enum = m.Side(self.side)
            if self.underlying_entry > 0 and exits.is_catastrophic_underlying_breach(
                side_enum, underlying_ltp, self.underlying_entry, self.underlying_sl
            ):
                exit_px = self._apply_exit_slippage(bid, "EXIT_UNDERLYING_SL")
                return (exit_px, ts_iso, "EXIT_UNDERLYING_SL")
            u_breached = (
                self.side == "CE" and underlying_ltp <= self.underlying_sl
            ) or (self.side == "PE" and underlying_ltp >= self.underlying_sl)
            if u_breached:
                self.u_sl_breach_ticks += 1
                if self.u_sl_breach_ticks >= 2:
                    exit_px = self._apply_exit_slippage(bid, "EXIT_UNDERLYING_SL")
                    return (exit_px, ts_iso, "EXIT_UNDERLYING_SL")
            else:
                self.u_sl_breach_ticks = 0
        else:
            self.u_sl_breach_ticks = 0
        return None

    def step_5m_bar_close(
        self,
        live_bid: float,
        ts_iso: str,
        *,
        holding_trend: bool = False,
        u_ofi_z: Optional[float] = None,
    ) -> Optional[Tuple[float, str, str]]:
        """Advances 5m bar counters and mirrors live EXIT_DEAD_TRADE."""
        del u_ofi_z
        self.bars_held += 1
        self.bars_since_peak += 1
        dead_max_bars = int(getattr(cfg, "DEAD_TRADE_MAX_BARS", 6))
        stag_bars = int(getattr(cfg, "STAGNATION_BARS_SINCE_PEAK", 4))
        dead_max_peak_r = float(getattr(cfg, "DEAD_TRADE_MAX_PEAK_R", 0.50))
        if (
            live_bid > 0
            and not self.is_profit_locked()
            and not holding_trend
            and self.bars_held >= dead_max_bars
            and self.bars_since_peak >= stag_bars
            and self.mfe_r < dead_max_peak_r
        ):
            exit_px = self._apply_exit_slippage(live_bid, "EXIT_DEAD_TRADE")
            return (exit_px, ts_iso, "EXIT_DEAD_TRADE")
        return None

    def _apply_exit_slippage(self, px: float, exit_rsn: str) -> float:
        """Applies paper MPP exit slippage parity with ExecutionEngine (non-BASELINE)."""
        if self.mode == "BASELINE" or px <= 0.0:
            return max(self.tick_size, round(px, 4))
        if exit_rsn == "EXIT_RUNG3_TARGET":
            slip_ticks = int(getattr(cfg, "PAPER_SLIPPAGE_TICKS_EXIT_TARGET", 1))
        else:
            slip_ticks = int(getattr(cfg, "PAPER_SLIPPAGE_TICKS_EXIT_SL", 2))
        slip_pts = max(0, slip_ticks) * max(0.01, float(self.tick_size))
        return round(
            max(self.tick_size, round_to_tick(px - slip_pts, self.tick_size)), 4
        )

    def _inr_ladder_spec(self) -> Dict[str, Any]:
        ladders = self.vspec.get("ladders") or {}
        if not isinstance(ladders, dict):
            return {}
        sym_u = str(self.symbol or "").upper()
        if sym_u in ladders and isinstance(ladders[sym_u], dict):
            return ladders[sym_u]
        if self.profile_key in ladders and isinstance(ladders[self.profile_key], dict):
            return ladders[self.profile_key]
        return ladders.get("NSE_STOCK", {}) if isinstance(ladders.get("NSE_STOCK"), dict) else {}

    def _step_inr_step_ladder(
        self,
        bid: float,
        ts_iso: str,
        underlying_ltp: float,
        tick: float,
    ) -> Optional[Tuple[float, str, str]]:
        spec = self._inr_ladder_spec()
        prev_b, _conf_pk = self._update_confirmed_peak(bid)
        units = max(1, int(self.units))
        lots = max(1, int(self.lots))
        peak_gain_inr = (self.peak - self.entry_fill) * float(units)
        raw_steps = spec.get("steps") or ()
        steps: List[Tuple[float, float]] = []
        for item in raw_steps:
            try:
                steps.append((float(item[0]) * lots, float(item[1]) * lots))
            except (TypeError, ValueError, IndexError):
                continue
        steps.sort(key=lambda pair: pair[0])

        best_floor_inr: Optional[float] = None
        reached_top = False
        for arm_inr, fl_inr in steps:
            if peak_gain_inr >= arm_inr:
                best_floor_inr = fl_inr if best_floor_inr is None else max(best_floor_inr, fl_inr)
        if steps and peak_gain_inr >= steps[-1][0]:
            reached_top = True
            step_inc = float(spec.get("step_inc_inr", 0.0) or 0.0) * lots
            if step_inc > 0.0:
                extra_steps = int((peak_gain_inr - steps[-1][0]) // step_inc)
                if extra_steps > 0:
                    trail_floor_inr = steps[-1][1] + extra_steps * step_inc
                    best_floor_inr = (
                        trail_floor_inr
                        if best_floor_inr is None
                        else max(best_floor_inr, trail_floor_inr)
                    )

        if best_floor_inr is not None:
            cand_sl = round_to_tick(self.entry_fill + (best_floor_inr / float(units)), tick)
            if best_floor_inr > 0.0:
                min_green_px = round_to_tick(
                    self.entry_fill + self.be_buf_pts + 2.0 * tick, tick
                )
                cand_sl = max(cand_sl, min_green_px)
            cand_sl = max(tick, cand_sl)
            if cand_sl > self.cur_sl:
                self.cur_sl = cand_sl
            if reached_top and self.cur_sl >= self.entry_fill:
                self.active_rung = max(self.active_rung, 2)
                self.exit_stage = "INR_TRAIL"
            elif best_floor_inr > 0.0 or self.cur_sl >= self.entry_fill:
                self.active_rung = max(self.active_rung, 1)
                self.exit_stage = "INR_LOCK"
            else:
                self.exit_stage = "INR_SHIELD"

        if self._check_stop(
            bid,
            self.cur_sl,
            self.is_profit_locked(),
            prev_b,
            underlying_ltp=underlying_ltp,
        ):
            if self.active_rung >= 2:
                exit_rsn = "EXIT_INR_TRAIL"
            elif self.active_rung >= 1 or self.is_profit_locked():
                exit_rsn = "EXIT_INR_LOCK"
            elif self.exit_stage == "INR_SHIELD":
                exit_rsn = "EXIT_INR_SHIELD"
            else:
                exit_rsn = "EXIT_INR_SL"
            exit_px = self._apply_exit_slippage(bid, exit_rsn)
            return (exit_px, ts_iso, exit_rsn)
        return None

    def step_tick(
        self,
        bid: float,
        ts_iso: str,
        underlying_ltp: float = 0.0,
        *,
        opt_micro: Optional[Any] = None,
    ) -> Optional[Tuple[float, str, str]]:
        """Advances variant state by one option bid tick. Returns (exit_px, exit_ts,
        exit_reason) if exited.
        """
        if bid <= 0:
            return None
        profile = self._profile()
        tick = self.tick_size
        if self.mode == "CLASSIC_3RUNG":
            return self._step_classic_3rung(
                bid, ts_iso, underlying_ltp, profile, tick, opt_micro=opt_micro
            )
        if self.mode == "INR_STEP_LADDER":
            return self._step_inr_step_ladder(bid, ts_iso, underlying_ltp, tick)
        return None

    def build_result(
        self,
        exit_px: float,
        exit_ts: str,
        exit_rsn: str,
        *,
        exit_mark_source: Optional[str] = None,
    ) -> Dict[str, object]:
        gross = round((exit_px - self.entry_fill) * self.units, 2)
        sell_chg = compute_order_charges(self.exchange, "SELL", self.units, exit_px)[
            "total"
        ]
        total_chg = round(self.entry_chg + sell_chg, 2)
        net = round(gross - total_chg, 2)
        out: Dict[str, object] = {
            "exit_time": exit_ts,
            "exit_price": exit_px,
            "exit_reason": exit_rsn,
            "gross_pnl_inr": gross,
            "charges_inr": total_chg,
            "net_pnl_inr": net,
            "net_r": round(net / max(1.0, self.r_pts * self.units), 4),
        }
        if exit_mark_source:
            out["exit_mark_source"] = exit_mark_source
        return out

    def finalize_at_mark(
        self,
        bid: float,
        ts_iso: str,
        reason: str,
        *,
        exit_mark_source: Optional[str] = None,
    ) -> Dict[str, object]:
        tick = self.tick_size
        ref_bid = bid if bid > 0 else (self.last_live or self.entry_fill)
        exit_px = (
            max(tick, round(ref_bid, 4))
            if exit_mark_source == "STALE_LAST_KNOWN"
            else self._apply_exit_slippage(ref_bid, reason)
        )
        return self.build_result(
            exit_px, ts_iso, reason, exit_mark_source=exit_mark_source
        )


class ShadowEvaluator:
    """Replays all configured shadow exit variants on identical tick trail + post-exit
    live
    ticks.
    """

    def __init__(self, reports_dir: Optional[Path] = None) -> None:
        self.reports_dir = reports_dir or cfg.REPORTS_DIR
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        self._shadow_file = self.reports_dir / "shadow_trades.jsonl"
        self._pending_file = self.reports_dir / "pending_exit_variants.json"
        # key: (trade_id, variant_id) -> _PendingExitVariant
        self.pending_variants: Dict[Tuple[str, str], _PendingExitVariant] = {}
        self._by_contract: Dict[str, Set[Tuple[str, str]]] = {}
        self._load_pending_state()

    def _add_pending(self, key: Tuple[str, str], pv: _PendingExitVariant) -> None:
        self.pending_variants[key] = pv
        if pv.contract_key:
            self._by_contract.setdefault(pv.contract_key, set()).add(key)

    def _pop_pending(self, key: Tuple[str, str]) -> Optional[_PendingExitVariant]:
        pv = self.pending_variants.pop(key, None)
        if pv is not None and pv.contract_key:
            bucket = self._by_contract.get(pv.contract_key)
            if bucket is not None:
                bucket.discard(key)
                if not bucket:
                    self._by_contract.pop(pv.contract_key, None)
        return pv

    def _build_tracker(
        self, trade: m.ClosedTrade, variant_id: str, vspec: Dict[str, Any]
    ) -> _PendingExitVariant:
        profile = cfg.get_symbol_profile(trade.symbol, trade.profile_key)
        tick = trade.tick_size or (0.10 if profile.lane == "MCX_CRUDE" else 0.05)
        exchange = profile.exchange
        r_pts = trade.initial_opt_risk_pts
        if bool(vspec.get("use_structural_r")):
            struct_pts = float(
                (trade.entry_telemetry or {}).get("structural_risk_pts") or 0.0
            )
            if struct_pts > 0.0:
                r_pts = struct_pts
        units = trade.lots * trade.lot_size
        entry_chg = compute_order_charges(exchange, "BUY", units, trade.entry_fill)[
            "total"
        ]
        est_sell_chg = compute_order_charges(exchange, "SELL", units, trade.entry_fill)[
            "total"
        ]
        be_buf_pts = exits.compute_be_buf_pts(
            entry_chg,
            est_sell_chg,
            units,
            tick,
            lots=trade.lots,
        )
        # Keep initial hard SL aligned to live initial_opt_risk_pts so use_structural_r
        # isolates R-rung scaling distortion without changing initial downside risk.
        mode = str(vspec.get("mode", "BASELINE"))
        cur_sl = max(
            tick, round_to_tick(trade.entry_fill - trade.initial_opt_risk_pts, tick)
        )
        if mode == "INR_STEP_LADDER" and units > 0:
            ladders = vspec.get("ladders") or {}
            spec = (
                ladders.get(str(trade.symbol).upper())
                or ladders.get(trade.profile_key)
                or ladders.get("NSE_STOCK")
                or {}
            ) if isinstance(ladders, dict) else {}
            init_sl_per_lot = float(spec.get("init_sl_inr", 0.0) or 0.0)
            if init_sl_per_lot < 0.0:
                sl_pts = abs(init_sl_per_lot) * max(1, int(trade.lots)) / float(units)
                cur_sl = max(tick, round_to_tick(trade.entry_fill - sl_pts, tick))
                r_pts = max(tick, sl_pts)

        return _PendingExitVariant(
            trade_id=trade.trade_id,
            variant_id=variant_id,
            mode=mode,
            vspec=dict(vspec),
            lane=trade.lane.value,
            profile_key=trade.profile_key,
            symbol=trade.symbol,
            contract_key=trade.contract_key,
            entry_day=trade.entry_ts.date().isoformat(),
            entry_fill=trade.entry_fill,
            r_pts=r_pts,
            tick_size=tick,
            exchange=exchange,
            lots=trade.lots,
            lot_size=trade.lot_size,
            units=units,
            entry_chg=entry_chg,
            be_buf_pts=be_buf_pts,
            cur_sl=cur_sl,
            peak=trade.entry_fill,
            last_live=trade.entry_fill,
            side=trade.side.value,
            underlying_sl=float(trade.underlying_sl or 0.0),
            underlying_entry=float(trade.underlying_entry or 0.0),
            entry_ts_iso=trade.entry_ts.isoformat(),
        )

    def _replay_variant_with_state(
        self,
        trade: m.ClosedTrade,
        variant_id: str,
        vspec: Dict[str, object],
        *,
        track_open: bool = False,
    ) -> Tuple[Dict[str, object], Optional[_PendingExitVariant]]:
        mode = str(vspec.get("mode", "BASELINE"))
        if mode == "BASELINE" or not trade.tick_trail:
            return (
                {
                    "exit_time": trade.exit_ts.isoformat(),
                    "exit_price": trade.exit_fill,
                    "exit_reason": trade.exit_reason
                    if mode == "BASELINE"
                    else "NO_TICK_TRAIL",
                    "gross_pnl_inr": trade.gross_pnl_inr,
                    "charges_inr": trade.charges_inr,
                    "net_pnl_inr": trade.net_pnl_inr,
                    "net_r": trade.net_r,
                },
                None,
            )

        tracker = self._build_tracker(trade, variant_id, vspec)
        exited: Optional[Tuple[float, str, str]] = None
        for ts_iso, bid, u_ltp in trade.tick_trail:
            try:
                dt = datetime.fromisoformat(ts_iso)
                bucket = dt.replace(minute=(dt.minute // 5) * 5, second=0, microsecond=0)
                bucket_iso = bucket.isoformat()
                if (
                    bucket > trade.entry_ts
                    and (dt - trade.entry_ts).total_seconds() >= 240.0
                    and tracker.last_5m_eval_bucket_iso != bucket_iso
                ):
                    tracker.last_5m_eval_bucket_iso = bucket_iso
                    exited = tracker.step_5m_bar_close(bid, ts_iso)
                    if exited is not None:
                        break
            except (ValueError, TypeError) as exc:
                log.debug("Invalid tick timestamp %r during replay: %s", ts_iso, exc)
            exited = tracker.step_tick(bid, ts_iso, underlying_ltp=float(u_ltp or 0.0))
            if exited is not None:
                break

        if exited is not None:
            exit_px, exit_ts, exit_rsn = exited
            return (tracker.build_result(exit_px, exit_ts, exit_rsn), None)

        # Variant did not exit during live trade's tick trail
        if trade.exit_reason in ("EXIT_EOD", "EXIT_EIA_FLATTEN"):
            return (
                tracker.build_result(
                    trade.exit_fill, trade.exit_ts.isoformat(), trade.exit_reason
                ),
                None,
            )

        if track_open:
            return (
                tracker.build_result(
                    trade.exit_fill, trade.exit_ts.isoformat(), "TRACKING_POST_EXIT"
                ),
                tracker,
            )

        return (
            tracker.build_result(
                trade.exit_fill, trade.exit_ts.isoformat(), "MARK_AT_BASE_EXIT"
            ),
            None,
        )


    def evaluate_closed_trade(
        self, trade: m.ClosedTrade, *, track_open: bool = False
    ) -> Dict[str, object]:
        variants_out: Dict[str, Dict[str, object]] = {}
        added_pending = False
        for vid, spec in cfg.SHADOW_VARIANTS.items():
            res, pending = self._replay_variant_with_state(
                trade, vid, spec, track_open=track_open
            )
            variants_out[vid] = res
            if pending is not None:
                self._add_pending((trade.trade_id, vid), pending)
                added_pending = True

        rec: Dict[str, object] = {
            "trade_id": trade.trade_id,
            "lane": trade.lane.value,
            "symbol": trade.symbol,
            "contract_key": trade.contract_key,
            "side": trade.side.value,
            "entry_time": trade.entry_ts.isoformat(),
            "exit_time": trade.exit_ts.isoformat(),
            "entry_fill": trade.entry_fill,
            "lot_size": trade.lot_size,
            "lots": trade.lots,
            "initial_opt_risk_pts": trade.initial_opt_risk_pts,
            "charges_inr": trade.charges_inr,
            "mfe_r": trade.mfe_r,
            "mae_r": trade.mae_r,
            "bars_held": trade.bars_held,
            "exit_stage": trade.exit_stage,
            "shadow_tags": list(trade.shadow_tags),
            "variants": variants_out,
            **provenance_fields(
                entry_params_snapshot=trade.entry_telemetry.get("entry_params_snapshot")
            ),
        }
        append_jsonl_locked(self._shadow_file, rec)
        if added_pending:
            self.persist_state()
        return rec

    def active_contract_keys(self) -> Set[str]:
        return {
            pv.contract_key for pv in self.pending_variants.values() if pv.contract_key
        }

    def has_pending_for(self, instrument_key: str) -> bool:
        bucket = self._by_contract.get(instrument_key)
        if bucket:
            return True
        return any(
            pv.contract_key == instrument_key for pv in self.pending_variants.values()
        )

    @staticmethod
    def _sized_exit_bid(
        pv: _PendingExitVariant, quote: m.Quote, now: datetime
    ) -> Optional[float]:
        if pv.lots <= 0 or pv.lot_size <= 0:
            return None
        stub_c = m.Contract(
            symbol=pv.symbol,
            exchange=pv.exchange,
            instrument_key=pv.contract_key,
            trading_symbol=pv.symbol,
            side=m.Side(pv.side) if pv.side in ("CE", "PE") else m.Side.CE,
            strike=0.0,
            expiry=now.date(),
            lot_size=pv.lot_size,
            tick_size=pv.tick_size,
        )
        sized = book_price(quote, stub_c, m.OrderSide.SELL, pv.lots, is_exit=True)
        return sized if (sized is not None and sized > 0) else None

    def on_tick(
        self,
        instrument_key: str,
        bid: float,
        now: datetime,
        underlying_ltp: float = 0.0,
        *,
        quote: Optional[m.Quote] = None,
        opt_micro: Optional[Any] = None,
    ) -> List[Tuple[str, str, Dict[str, object]]]:
        """Advances all post-exit pending variants on instrument_key and persists any
        completed exits.
        """
        if bid <= 0 or not self.pending_variants:
            return []
        ts_iso = now.isoformat()
        completed: List[Tuple[str, str, Dict[str, object]]] = []
        updates_by_trade: Dict[str, Dict[str, Dict[str, object]]] = {}

        keys = list(self._by_contract.get(instrument_key, ()))
        if not keys:
            keys = [
                k
                for k, pv in self.pending_variants.items()
                if pv.contract_key == instrument_key
            ]
        for key in keys:
            pv = self.pending_variants.get(key)
            if pv is None or pv.contract_key != instrument_key:
                continue
            eff_bid = bid
            if quote is not None:
                sized = self._sized_exit_bid(pv, quote, now)
                if sized is not None:
                    eff_bid = sized
            exited = pv.step_tick(
                eff_bid, ts_iso, underlying_ltp=underlying_ltp, opt_micro=opt_micro
            )
            if exited is not None:
                exit_px, exit_ts, exit_rsn = exited
                res = pv.build_result(exit_px, exit_ts, exit_rsn)
                self._pop_pending(key)
                updates_by_trade.setdefault(pv.trade_id, {})[pv.variant_id] = res
                completed.append((pv.trade_id, pv.variant_id, res))

        if updates_by_trade:
            self._apply_shadow_updates(updates_by_trade)
            self.persist_state()
        return completed

    def on_5m_bar_close(
        self,
        now: datetime,
        md: Any,
        *,
        trend_ctx_fn: Optional[
            Callable[[str, str, m.Side, datetime], Tuple[bool, Optional[float]]]
        ] = None,
    ) -> List[Tuple[str, str, Dict[str, object]]]:
        """Drives 5m Dead-Trade and Stagnation guards on post-exit pending variants
        (parity with PositionManager.on_5m_bar_close).
        """
        if not self.pending_variants:
            return []
        bucket = now.replace(minute=(now.minute // 5) * 5, second=0, microsecond=0)
        bucket_iso = bucket.isoformat()
        ts_iso = now.isoformat()
        completed: List[Tuple[str, str, Dict[str, object]]] = []
        updates_by_trade: Dict[str, Dict[str, Dict[str, object]]] = {}
        changed = False
        for key, pv in list(self.pending_variants.items()):
            if pv.last_5m_eval_bucket_iso == bucket_iso:
                continue
            if pv.entry_ts_iso:
                try:
                    entry_dt = datetime.fromisoformat(pv.entry_ts_iso)
                    if bucket <= entry_dt or (now - entry_dt).total_seconds() < 240.0:
                        continue
                except ValueError as exc:
                    log.debug("Invalid entry_ts_iso %r: %s", pv.entry_ts_iso, exc)
            pv.last_5m_eval_bucket_iso = bucket_iso
            changed = True
            q = md.latest_quote(pv.contract_key) if md is not None else None
            q_max_age = (
                effective_quote_max_age(q)
                if q is not None
                else float(cfg.MAX_FEED_AGE_SEC)
            )
            if q is not None and q.is_fresh(now, q_max_age) and q.bid > 0:
                sized = self._sized_exit_bid(pv, q, now)
                live_bid = float(sized) if sized is not None else float(q.bid)
            else:
                live_bid = (
                    float(pv.last_live)
                    if (pv.last_live is not None and pv.last_live > 0)
                    else 0.0
                )
            holding_trend, u_ofi_z = False, None
            if trend_ctx_fn is not None and pv.side in ("CE", "PE"):
                holding_trend, u_ofi_z = trend_ctx_fn(
                    pv.symbol, pv.profile_key, m.Side(pv.side), now
                )
            exited = pv.step_5m_bar_close(
                live_bid,
                ts_iso,
                holding_trend=holding_trend,
                u_ofi_z=u_ofi_z,
            )
            if exited is not None:
                exit_px, exit_ts, exit_rsn = exited
                res = pv.build_result(exit_px, exit_ts, exit_rsn)
                self._pop_pending(key)
                updates_by_trade.setdefault(pv.trade_id, {})[pv.variant_id] = res
                completed.append((pv.trade_id, pv.variant_id, res))
        if updates_by_trade:
            self._apply_shadow_updates(updates_by_trade)
        if changed or updates_by_trade:
            self.persist_state()
        return completed

    def on_underlying_tick(
        self,
        symbol: str,
        underlying_ltp: float,
        md: Any,
        now: datetime,
    ) -> List[Tuple[str, str, Dict[str, object]]]:
        """Evaluates underlying SL breaches on live underlying ticks for post-exit
        pending variants (parity with PositionManager and ShadowLab).
        """
        if underlying_ltp <= 0 or not self.pending_variants:
            return []
        ts_iso = now.isoformat()
        completed: List[Tuple[str, str, Dict[str, object]]] = []
        updates_by_trade: Dict[str, Dict[str, Dict[str, object]]] = {}
        for key, pv in list(self.pending_variants.items()):
            if (
                pv.symbol != symbol
                or pv.mode == "INR_STEP_LADDER"
                or pv.is_profit_locked()
                or pv.underlying_sl <= 0
                or pv.side not in ("CE", "PE")
            ):
                continue
            side_enum = m.Side(pv.side)
            triggered = False
            if pv.underlying_entry > 0 and exits.is_catastrophic_underlying_breach(
                side_enum, underlying_ltp, pv.underlying_entry, pv.underlying_sl
            ):
                triggered = True
            else:
                u_breached = (
                    pv.side == "CE" and underlying_ltp <= pv.underlying_sl
                ) or (pv.side == "PE" and underlying_ltp >= pv.underlying_sl)
                if u_breached:
                    pv.u_sl_breach_ticks += 1
                    if pv.u_sl_breach_ticks >= 2:
                        triggered = True
                else:
                    pv.u_sl_breach_ticks = 0
            if triggered:
                q = md.latest_quote(pv.contract_key) if md is not None else None
                fresh = bool(q and q.is_fresh(now, effective_quote_max_age(q)))
                fresh_bid = (
                    q.bid
                    if (q and fresh and q.bid > 0)
                    else (q.ltp if (q and fresh and q.ltp > 0) else 0.0)
                )
                if fresh_bid > 0:
                    bid, mark_src = fresh_bid, None
                else:
                    bid, mark_src = (pv.last_live or pv.entry_fill), "STALE_LAST_KNOWN"
                res = pv.finalize_at_mark(
                    bid, ts_iso, "EXIT_UNDERLYING_SL", exit_mark_source=mark_src
                )
                self._pop_pending(key)
                updates_by_trade.setdefault(pv.trade_id, {})[pv.variant_id] = res
                completed.append((pv.trade_id, pv.variant_id, res))
        if updates_by_trade:
            self._apply_shadow_updates(updates_by_trade)
            self.persist_state()
        return completed

    def check_clock_exits(self, md: Any, now: datetime) -> int:
        """Flattens un-locked MCX post-exit variants during EIA blackout windows (parity
        with live/ShadowLab).
        """
        if not self.pending_variants:
            return 0
        updates_by_trade: Dict[str, Dict[str, Dict[str, object]]] = {}
        closed = 0
        for key, pv in list(self.pending_variants.items()):
            if pv.exchange != "MCX_FO" or pv.is_profit_locked():
                continue
            if not clock.is_eia_flatten_window(
                pv.symbol,
                now,
                active_rung=pv.active_rung,
                profit_locked=pv.is_profit_locked(),
            ):
                continue
            q = md.latest_quote(pv.contract_key) if md is not None else None
            fresh = bool(q and q.is_fresh(now, effective_quote_max_age(q)))
            fresh_bid = (
                q.bid
                if (q and fresh and q.bid > 0)
                else (q.ltp if (q and fresh and q.ltp > 0) else 0.0)
            )
            if fresh_bid > 0:
                bid, mark_src = fresh_bid, None
            else:
                bid, mark_src = (pv.last_live or pv.entry_fill), "STALE_LAST_KNOWN"
            res = pv.finalize_at_mark(
                bid, now.isoformat(), "EXIT_EIA_FLATTEN", exit_mark_source=mark_src
            )
            self._pop_pending(key)
            updates_by_trade.setdefault(pv.trade_id, {})[pv.variant_id] = res
            closed += 1

        if updates_by_trade:
            self._apply_shadow_updates(updates_by_trade)
            self.persist_state()
        return closed

    def flatten_all(
        self,
        reason: str,
        md: Any,
        now: datetime,
        *,
        lane_filter: Optional[m.Lane] = None,
        before_day: Optional[str] = None,
        force_mark: bool = False,
    ) -> int:
        """Flattens open post-exit variants (at EOD, prior-day recovery, or shutdown)
        and
        updates shadow_trades.jsonl.
        """
        if not self.pending_variants:
            return 0
        updates_by_trade: Dict[str, Dict[str, Dict[str, object]]] = {}
        closed = 0
        lane_val = lane_filter.value if lane_filter is not None else None

        for key, pv in list(self.pending_variants.items()):
            if lane_val and pv.lane != lane_val:
                continue
            if before_day and pv.entry_day >= before_day:
                continue
            q = md.latest_quote(pv.contract_key) if md is not None else None
            fresh = bool(q and q.is_fresh(now, effective_quote_max_age(q)))
            mark_src: Optional[str] = None
            if fresh and q is not None and (q.bid > 0 or q.ltp > 0):
                bid = q.bid if q.bid > 0 else q.ltp
            elif force_mark:
                log.debug(
                    "ShadowEvaluator flatten_all using fallback mark for %s/%s (fresh=%s, force_mark=%s)",
                    pv.trade_id,
                    pv.variant_id,
                    fresh,
                    force_mark,
                )
                bid = pv.last_live or pv.entry_fill
                mark_src = "STALE_LAST_KNOWN"
            else:
                continue

            res = pv.finalize_at_mark(
                bid, now.isoformat(), reason, exit_mark_source=mark_src
            )
            self._pop_pending(key)
            updates_by_trade.setdefault(pv.trade_id, {})[pv.variant_id] = res
            closed += 1

        if updates_by_trade:
            self._apply_shadow_updates(updates_by_trade)
            self.persist_state()
        return closed

    def _parse_shadow_lines(
        self, lines: List[str], target_tids: Dict[str, Dict[str, Dict[str, object]]]
    ) -> Tuple[List[Optional[Dict[str, Any]]], Dict[str, int]]:
        last_idx: Dict[str, int] = {}
        parsed: List[Optional[Dict[str, Any]]] = []
        for idx, ln in enumerate(lines):
            if not ln.strip():
                parsed.append(None)
                continue
            try:
                rec = json.loads(ln)
                parsed.append(rec)
                tid = str(rec.get("trade_id") or "")
                if tid in target_tids:
                    last_idx[tid] = idx
            except ValueError as exc:
                log.debug("Skipping malformed shadow_trades.jsonl line %d: %s", idx, exc)
                parsed.append(None)
        return parsed, last_idx

    def _apply_shadow_updates(
        self, updates_by_trade: Dict[str, Dict[str, Dict[str, object]]]
    ) -> None:
        """Atomically updates finalized variant outcomes in shadow_trades.jsonl under
        per-path lock.
        """
        if not self._shadow_file.is_file() or not updates_by_trade:
            return
        try:
            with file_lock(self._shadow_file):
                if not self._shadow_file.is_file():
                    return
                lines = self._shadow_file.read_text(encoding="utf-8").splitlines()
                parsed, last_idx = self._parse_shadow_lines(lines, updates_by_trade)
                changed = False
                for tid, var_updates in updates_by_trade.items():
                    idx = last_idx.get(tid)
                    if idx is None:
                        continue
                    rec = parsed[idx]
                    if rec is None:
                        continue
                    variants = rec.setdefault("variants", {})
                    for vid, vres in var_updates.items():
                        variants[vid] = vres
                    lines[idx] = json.dumps(rec)
                    changed = True
                if changed:
                    atomic_write_text(self._shadow_file, "\n".join(lines) + "\n")
        except Exception as exc:
            log.warning(
                "Failed to update shadow_trades.jsonl with post-exit variants: %s", exc
            )

    def persist_state(self) -> None:
        try:
            payload = [asdict(pv) for pv in self.pending_variants.values()]
            atomic_write_json(self._pending_file, payload, indent=2)
        except Exception as exc:
            log.warning("Failed persisting pending_exit_variants.json: %s", exc)

    def _load_pending_state(self) -> None:
        if not self._pending_file.is_file():
            return
        try:
            raw = json.loads(self._pending_file.read_text(encoding="utf-8"))
            if not isinstance(raw, list):
                return
            valid_keys = {f.name for f in fields(_PendingExitVariant)}
            for item in raw:
                if not isinstance(item, dict):
                    continue
                if item.get("profile_key") not in cfg.PROFILES:
                    continue
                filtered = {k: v for k, v in item.items() if k in valid_keys}
                pv = _PendingExitVariant(**filtered)
                self._add_pending((pv.trade_id, pv.variant_id), pv)
        except Exception as exc:
            log.warning("Failed loading pending_exit_variants.json: %s", exc)
