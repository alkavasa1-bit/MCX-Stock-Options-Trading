"""6-variant counterfactual shadow evaluator powered by shared strategy/exits.py math
(v4.1
Post-Exit Continuation).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import threading
from typing import Any, Dict, List, Optional, Set, Tuple

from core import clock
from core import config as cfg
from core.io_utils import append_jsonl_locked, atomic_write_json, get_path_lock
from core import models as m
from execution.execution_engine import compute_order_charges, round_to_tick
from strategy import exits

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
    floor_px: float = 0.0
    tgt_px: float = 0.0
    side: str = ""
    underlying_sl: float = 0.0

    def _profile(self) -> cfg.AssetProfile:
        return cfg.PROFILES[self.profile_key]

    def _unified_profile(self) -> cfg.AssetProfile:
        profile = self._profile()
        return replace(
            profile,
            unified_stage1_trigger_r=float(
                self.vspec.get("s1_r", profile.unified_stage1_trigger_r)
            ),
            unified_stage1_cap_inr_per_lot=float(
                self.vspec.get("s1_cap_inr", profile.unified_stage1_cap_inr_per_lot)
            ),
            unified_stage2_start_r=float(
                self.vspec.get("s2_r", profile.unified_stage2_start_r)
            ),
            unified_stage2_cap_inr_per_lot=float(
                self.vspec.get("s2_cap_inr", profile.unified_stage2_cap_inr_per_lot)
            ),
            unified_trail_base_keep=float(
                self.vspec.get("base_keep", profile.unified_trail_base_keep)
            ),
            unified_trail_slope=float(
                self.vspec.get("slope", profile.unified_trail_slope)
            ),
            unified_trail_max_keep=float(
                self.vspec.get("max_keep", profile.unified_trail_max_keep)
            ),
        )

    def _check_stop(
        self,
        bid: float,
        eff_sl: float,
        locked: bool,
        prev_bid: Optional[float],
        underlying_ltp: float = 0.0,
    ) -> bool:
        profile = self._profile()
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
            and exits.is_micro_stub_glitch(prev_bid, self.entry_fill, u_healthy)
        )
        if exits.is_catastrophic_opt_breach(
            bid, self.entry_fill, self.r_pts, u_healthy and not repeated_stub
        ):
            return True
        if bid <= eff_sl and not exits.is_micro_stub_glitch(
            bid, self.entry_fill, u_healthy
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
            )
            if self.sl_breach_ticks >= req_ticks or deep:
                return True
        else:
            self.sl_breach_ticks = max(0, self.sl_breach_ticks - 1)
        return False

    def is_profit_locked(self) -> bool:
        return self.active_rung >= 1 or self.floor_px > self.cur_sl

    def _update_confirmed_peak(self, bid: float) -> Optional[float]:
        prev_b = self.last_live
        conf_pk, self.last_live = exits.confirmed_peak(self.last_live, bid)
        if conf_pk > self.peak:
            self.peak = conf_pk
        return prev_b

    def _step_classic_3rung(
        self, bid: float, ts_iso: str, underlying_ltp: float, profile: Any, tick: float
    ) -> Optional[Tuple[float, str, str]]:
        prof_ovs = (self.vspec.get("profile_overrides") or {}).get(self.profile_key)
        if isinstance(prof_ovs, dict) and prof_ovs:
            profile = replace(profile, **prof_ovs)
        prev_b = self._update_confirmed_peak(bid)
        _, self.cur_sl, self.active_rung, r3_exit = exits.evaluate_classic_three_rung(
            self.entry_fill,
            self.peak,
            bid,
            self.r_pts,
            self.be_buf_pts,
            tick,
            profile,
            self.cur_sl,
            self.active_rung,
        )
        r15_arm = float(self.vspec.get("rung15_arm_r", 0.0) or 0.0)
        r15_floor = float(self.vspec.get("rung15_floor_r", 0.0) or 0.0)
        r15_active = (
            r15_arm > 0.0
            and r15_floor > 0.0
            and self.r_pts > 0.0
            and (self.peak - self.entry_fill) >= r15_arm * self.r_pts
        )
        if r15_active:
            r15_sl = round_to_tick(
                self.entry_fill + max(r15_floor * self.r_pts, self.be_buf_pts), tick
            )
            if r15_sl > self.cur_sl:
                self.cur_sl = r15_sl
            if self.active_rung < 1:
                self.active_rung = 1
        if r3_exit is not None:
            r3_px = round_to_tick(
                self.entry_fill + profile.rung3_target_r * self.r_pts, tick
            )
            exit_px = max(
                tick, round_to_tick(r3_px - profile.exit_slip_ticks * tick, tick)
            )
            return (exit_px, ts_iso, r3_exit)
        if self._check_stop(
            bid,
            self.cur_sl,
            self.active_rung >= 1,
            prev_b,
            underlying_ltp=underlying_ltp,
        ):
            exit_px = max(tick, round(bid - profile.exit_slip_ticks * tick, 4))
            if self.active_rung == 0:
                exit_rsn = "EXIT_OPT_SL"
            elif self.active_rung == 1 and r15_active:
                exit_rsn = "EXIT_RUNG15_FLOOR"
            else:
                exit_rsn = f"EXIT_RUNG{self.active_rung}_FLOOR"
            return (exit_px, ts_iso, exit_rsn)
        return None

    def _step_wide_runner(
        self, bid: float, ts_iso: str, underlying_ltp: float, profile: Any, tick: float
    ) -> Optional[Tuple[float, str, str]]:
        prev_b = self._update_confirmed_peak(bid)
        self.floor_px, _ = exits.compute_wide_runner_floor(
            self.entry_fill,
            self.peak,
            self.r_pts,
            self.be_buf_pts,
            tick,
            be_r=float(self.vspec.get("be_r", cfg.WIDE_RUNNER_BE_R)),
            be_lock_r=float(self.vspec.get("be_lock_r", cfg.WIDE_RUNNER_BE_LOCK_R)),
            trail_arm_r=float(
                self.vspec.get("trail_arm_r", cfg.WIDE_RUNNER_TRAIL_ARM_R)
            ),
            trail_dist_r=float(
                self.vspec.get("trail_dist_r", cfg.WIDE_RUNNER_TRAIL_DIST_R)
            ),
            trail_tight_at_r=float(
                self.vspec.get("trail_tight_at_r", cfg.WIDE_RUNNER_TRAIL_TIGHT_AT_R)
            ),
            trail_tight_dist_r=float(
                self.vspec.get("trail_tight_dist_r", cfg.WIDE_RUNNER_TRAIL_TIGHT_DIST_R)
            ),
            prev_floor=self.floor_px,
        )
        eff_sl = max(self.cur_sl, self.floor_px)
        if self._check_stop(
            bid,
            eff_sl,
            self.floor_px > self.cur_sl,
            prev_b,
            underlying_ltp=underlying_ltp,
        ):
            exit_px = max(tick, round(bid - profile.exit_slip_ticks * tick, 4))
            exit_rsn = (
                "EXIT_WIDE_TRAIL" if self.floor_px > self.cur_sl else "EXIT_OPT_SL"
            )
            return (exit_px, ts_iso, exit_rsn)
        return None

    def _step_unified_2stage(
        self, bid: float, ts_iso: str, underlying_ltp: float, tick: float
    ) -> Optional[Tuple[float, str, str]]:
        u_prof = self._unified_profile()
        prev_b = self._update_confirmed_peak(bid)
        _, self.floor_px, _ = exits.compute_unified_floor(
            self.entry_fill,
            self.peak,
            self.r_pts,
            self.be_buf_pts,
            self.lot_size,
            tick,
            u_prof,
            prev_floor=self.floor_px,
        )
        if self.tgt_px > 0 and self.peak >= self.tgt_px and bid >= self.tgt_px:
            exit_px = max(tick, round(bid - u_prof.exit_slip_ticks * tick, 4))
            return (exit_px, ts_iso, "EXIT_PROFIT_TARGET")
        eff_sl = max(self.cur_sl, self.floor_px)
        if self._check_stop(
            bid,
            eff_sl,
            self.floor_px > self.cur_sl,
            prev_b,
            underlying_ltp=underlying_ltp,
        ):
            exit_px = max(tick, round(bid - u_prof.exit_slip_ticks * tick, 4))
            exit_rsn = (
                "EXIT_PROFIT_LOCK" if self.floor_px > self.cur_sl else "EXIT_OPT_SL"
            )
            return (exit_px, ts_iso, exit_rsn)
        return None

    def _step_no_trail_or_fixed(
        self, bid: float, ts_iso: str, underlying_ltp: float, profile: Any, tick: float
    ) -> Optional[Tuple[float, str, str]]:
        prev_b = self.last_live
        self.last_live = bid
        if self._check_stop(
            bid, self.cur_sl, False, prev_b, underlying_ltp=underlying_ltp
        ):
            exit_px = max(tick, round(bid - profile.exit_slip_ticks * tick, 4))
            return (exit_px, ts_iso, "EXIT_OPT_SL")
        if self.mode == "FIXED_TARGET" and self.tgt_px > 0 and bid >= self.tgt_px:
            exit_px = max(
                tick, round_to_tick(self.tgt_px - profile.exit_slip_ticks * tick, tick)
            )
            return (exit_px, ts_iso, "EXIT_FIXED_TARGET")
        return None

    def step_tick(
        self, bid: float, ts_iso: str, underlying_ltp: float = 0.0
    ) -> Optional[Tuple[float, str, str]]:
        """Advances variant state by one option bid tick. Returns (exit_px, exit_ts,
        exit_reason) if exited.
        """
        if bid <= 0:
            return None
        profile = self._profile()
        tick = self.tick_size
        if self.mode == "CLASSIC_3RUNG":
            return self._step_classic_3rung(bid, ts_iso, underlying_ltp, profile, tick)
        if self.mode == "WIDE_RUNNER":
            return self._step_wide_runner(bid, ts_iso, underlying_ltp, profile, tick)
        if self.mode == "UNIFIED_2STAGE":
            return self._step_unified_2stage(bid, ts_iso, underlying_ltp, tick)
        if self.mode in ("NO_TRAIL_EOD", "FIXED_TARGET"):
            return self._step_no_trail_or_fixed(
                bid, ts_iso, underlying_ltp, profile, tick
            )
        return None

    def build_result(
        self, exit_px: float, exit_ts: str, exit_rsn: str
    ) -> Dict[str, object]:
        gross = round((exit_px - self.entry_fill) * self.units, 2)
        sell_chg = compute_order_charges(self.exchange, "SELL", self.units, exit_px)[
            "total"
        ]
        total_chg = round(self.entry_chg + sell_chg, 2)
        net = round(gross - total_chg, 2)
        return {
            "exit_time": exit_ts,
            "exit_price": exit_px,
            "exit_reason": exit_rsn,
            "gross_pnl_inr": gross,
            "charges_inr": total_chg,
            "net_pnl_inr": net,
            "net_r": round(net / max(1.0, self.r_pts * self.units), 4),
        }

    def finalize_at_mark(
        self, bid: float, ts_iso: str, reason: str
    ) -> Dict[str, object]:
        profile = self._profile()
        tick = self.tick_size
        ref_bid = bid if bid > 0 else (self.last_live or self.entry_fill)
        exit_px = max(tick, round(ref_bid - profile.exit_slip_ticks * tick, 4))
        return self.build_result(exit_px, ts_iso, reason)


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
        self._load_pending_state()

    def _build_tracker(
        self, trade: m.ClosedTrade, variant_id: str, vspec: Dict[str, Any]
    ) -> _PendingExitVariant:
        profile = cfg.PROFILES[trade.profile_key]
        tick = trade.tick_size or (0.10 if profile.lane == "MCX_CRUDE" else 0.05)
        exchange = profile.exchange
        r_pts = trade.initial_opt_risk_pts
        units = trade.lots * trade.lot_size
        entry_chg = compute_order_charges(exchange, "BUY", units, trade.entry_fill)[
            "total"
        ]
        est_sell_chg = compute_order_charges(exchange, "SELL", units, trade.entry_fill)[
            "total"
        ]
        be_buf_pts = exits.compute_be_buf_pts(
            entry_chg, est_sell_chg, units, tick, profile.exit_slip_ticks
        )
        cur_sl = round_to_tick(trade.entry_fill - r_pts, tick)
        mode = str(vspec.get("mode", "BASELINE"))

        tgt_px = 0.0
        if mode == "UNIFIED_2STAGE":
            u_prof = replace(
                profile,
                unified_stage1_trigger_r=float(
                    vspec.get("s1_r", profile.unified_stage1_trigger_r)
                ),
                unified_stage1_cap_inr_per_lot=float(
                    vspec.get("s1_cap_inr", profile.unified_stage1_cap_inr_per_lot)
                ),
                unified_stage2_start_r=float(
                    vspec.get("s2_r", profile.unified_stage2_start_r)
                ),
                unified_stage2_cap_inr_per_lot=float(
                    vspec.get("s2_cap_inr", profile.unified_stage2_cap_inr_per_lot)
                ),
                unified_trail_base_keep=float(
                    vspec.get("base_keep", profile.unified_trail_base_keep)
                ),
                unified_trail_slope=float(
                    vspec.get("slope", profile.unified_trail_slope)
                ),
                unified_trail_max_keep=float(
                    vspec.get("max_keep", profile.unified_trail_max_keep)
                ),
            )
            tgt_px = exits.compute_unified_target_px(
                trade.entry_fill,
                r_pts,
                trade.lot_size,
                tick,
                u_prof,
                symbol=trade.symbol,
            )
        elif mode == "FIXED_TARGET":
            tgt_px = round_to_tick(
                trade.entry_fill + float(vspec["target_r"]) * r_pts, tick
            )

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
            tgt_px=tgt_px,
            side=trade.side.value,
            underlying_sl=float(getattr(trade, "underlying_sl", 0.0) or 0.0),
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

    def _replay_variant(
        self, trade: m.ClosedTrade, vspec: Dict[str, object]
    ) -> Dict[str, object]:
        res, _ = self._replay_variant_with_state(
            trade, str(vspec.get("mode", "VARIANT")), vspec, track_open=False
        )
        return res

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
                self.pending_variants[(trade.trade_id, vid)] = pending
                added_pending = True

        rec = {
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
        return any(
            pv.contract_key == instrument_key for pv in self.pending_variants.values()
        )

    def on_tick(
        self,
        instrument_key: str,
        bid: float,
        now: datetime,
        underlying_ltp: float = 0.0,
    ) -> List[Tuple[str, str, Dict[str, object]]]:
        """Advances all post-exit pending variants on instrument_key and persists any
        completed exits.
        """
        if bid <= 0 or not self.pending_variants:
            return []
        ts_iso = now.isoformat()
        completed: List[Tuple[str, str, Dict[str, object]]] = []
        updates_by_trade: Dict[str, Dict[str, Dict[str, object]]] = {}

        for key, pv in list(self.pending_variants.items()):
            if pv.contract_key != instrument_key:
                continue
            exited = pv.step_tick(bid, ts_iso, underlying_ltp=underlying_ltp)
            if exited is not None:
                exit_px, exit_ts, exit_rsn = exited
                res = pv.build_result(exit_px, exit_ts, exit_rsn)
                self.pending_variants.pop(key, None)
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
            if not clock.is_eia_flatten_window(pv.symbol, now):
                continue
            q = md.latest_quote(pv.contract_key) if md is not None else None
            bid = (
                q.bid if (q and q.bid > 0) else (q.ltp if (q and q.ltp > 0) else 0.0)
            ) or (pv.last_live or pv.entry_fill)
            res = pv.finalize_at_mark(bid, now.isoformat(), "EXIT_EIA_FLATTEN")
            self.pending_variants.pop(key, None)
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
            fresh = bool(q and q.is_fresh(now, cfg.MAX_FEED_AGE_SEC))
            if fresh and q is not None:
                bid = (
                    q.bid
                    if q.bid > 0
                    else (q.ltp if q.ltp > 0 else (pv.last_live or pv.entry_fill))
                )
            elif force_mark or before_day or q is None:
                bid = (q.bid if (q and q.bid > 0) else 0.0) or (
                    pv.last_live or pv.entry_fill
                )
            else:
                bid = (
                    q.bid
                    if q.bid > 0
                    else (q.ltp if q.ltp > 0 else (pv.last_live or pv.entry_fill))
                )

            res = pv.finalize_at_mark(bid, now.isoformat(), reason)
            self.pending_variants.pop(key, None)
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
            except Exception:
                parsed.append(None)
        return parsed, last_idx

    def _write_shadow_lines_atomic(self, lines: List[str]) -> None:
        tmp = (
            self._shadow_file.parent
            / f".{self._shadow_file.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        try:
            with tmp.open("w", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self._shadow_file)
        except Exception:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            raise

    def _apply_shadow_updates(
        self, updates_by_trade: Dict[str, Dict[str, Dict[str, object]]]
    ) -> None:
        """Atomically updates finalized variant outcomes in shadow_trades.jsonl under
        per-path lock.
        """
        if not self._shadow_file.is_file() or not updates_by_trade:
            return
        try:
            lock = get_path_lock(self._shadow_file)
            with lock:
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
                    self._write_shadow_lines_atomic(lines)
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
            for item in raw:
                if not isinstance(item, dict):
                    continue
                if item.get("profile_key") not in cfg.PROFILES:
                    continue
                pv = _PendingExitVariant(**item)
                self.pending_variants[(pv.trade_id, pv.variant_id)] = pv
        except Exception as exc:
            log.warning("Failed loading pending_exit_variants.json: %s", exc)
