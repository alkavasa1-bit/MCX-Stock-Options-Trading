"""
shadow/shadow_lab.py — Live Blocked-Filter Ghost Lab (Pillar B).

Tracks live-tick Ghost trades (reports/shadow_ghosts.jsonl) whenever a primary setup
is blocked by a live filter or risk gate.
Exit management has full parity with PositionManager (hard target, 1-tick profit-lock,
deep-SL breach, dynamic OFI floor, IV-crush stall, dead-trade, EIA flatten).
Zero impact on the primary paper book; zero live broker calls.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime
import json
import logging
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple
import uuid

from core import clock
from core import config as cfg
from core.io_utils import append_jsonl_locked, atomic_write_json
from core import models as m
from execution.execution_engine import book_price, compute_order_charges, round_to_tick
from feed.market_data import MarketDataStore
from strategy import exits

log = logging.getLogger(__name__)

# Re-export shared session classifier for backward compatibility
classify_session_bucket = clock.classify_session_bucket


def shadow_entry_price(
    profile: cfg.AssetProfile, contract: m.Contract, quote: m.Quote, now: datetime
) -> Optional[float]:
    if (
        not quote.is_fresh(now, cfg.MAX_FEED_AGE_SEC)
        or quote.ask < profile.min_premium
        or quote.abs_spread > profile.max_abs_spread
        or quote.rel_spread > profile.max_rel_spread
    ):
        return None
    if book_price(quote, contract, m.OrderSide.SELL, 1) is None:
        return None
    return book_price(quote, contract, m.OrderSide.BUY, 1)


def _journal_rows(path: Path) -> Iterator[dict]:
    if path.is_file():
        with path.open(encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError as exc:
                    log.warning("Skipping malformed JSONL row in %s: %s", path, exc)
                    continue
                if isinstance(row, dict):
                    yield row


@dataclass
class ShadowPosition:
    shadow_id: str
    category: str  # "GHOST"
    tag: str  # e.g. "GHOST:OVEREXTENDED"
    lane: m.Lane
    profile_key: str
    symbol: str
    contract: m.Contract
    entry_ts: datetime
    entry_fill: float
    entry_charges_inr: float
    peak_bid: float
    last_live_bid: float
    opt_risk_pts: float
    initial_opt_sl: float
    current_opt_sl: float
    underlying_entry: float
    underlying_sl: float
    session_bucket: str = "US"
    active_rung: int = 0
    exit_stage: str = "OPEN_RISK"
    mfe_r: float = 0.0
    mae_r: float = 0.0
    bars_held: int = 0
    bars_since_peak: int = 0
    sl_breach_ticks: int = 0
    u_sl_breach_ticks: int = 0
    entry_iv: Optional[float] = None
    detail: str = ""
    pending_exit_reason: str = ""

    @property
    def tick_size(self) -> float:
        return self.contract.tick_size


class ShadowStrategyLab:
    """Runs passive blocked-filter ghosts (Pillar B) in parallel with the paper desk."""

    def __init__(self, reports_dir: Optional[Path] = None) -> None:
        self.reports_dir = reports_dir or cfg.REPORTS_DIR
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        self._entries_file = self.reports_dir / "shadow_entries.jsonl"
        self._ghosts_file = self.reports_dir / "shadow_ghosts.jsonl"
        self.open_shadows: Dict[str, ShadowPosition] = {}
        self._day: Optional[date] = None
        self._daily_counts: Dict[Tuple[str, str], int] = {}
        self._seen_signals: Set[str] = set()
        self._state_file = self.reports_dir / "open_shadows.json"
        if self._state_file.is_file():
            self._restore_state()

    def _restore_counts(self, counts: Any) -> None:
        if not isinstance(counts, list):
            return
        for item in counts:
            try:
                tag, symbol, n = item
                self._daily_counts[(str(tag), str(symbol))] = int(n)
            except Exception as exc:
                log.debug("Skipping malformed shadow count entry %r: %s", item, exc)

    def _restore_positions(self, positions: Any) -> None:
        if not isinstance(positions, list):
            return
        closed_ids = {
            r.get("shadow_id")
            for path in (self._entries_file, self._ghosts_file)
            for r in _journal_rows(path)
        }
        for row in positions:
            if not isinstance(row, dict) or row.get("shadow_id") in closed_ids:
                continue
            try:
                rec = dict(row)
                contract = dict(rec["contract"])
                contract["expiry"] = date.fromisoformat(contract["expiry"])
                contract["side"] = m.Side(contract["side"])
                rec["contract"] = m.Contract(**contract)
                rec["entry_ts"] = datetime.fromisoformat(rec["entry_ts"])
                rec["lane"] = m.Lane(rec["lane"])
                rec.setdefault("entry_iv", None)
                rec.setdefault("bars_since_peak", 0)
                sp = ShadowPosition(**rec)
                self.open_shadows[sp.shadow_id] = sp
            except Exception as exc:
                log.warning(
                    "Skipping corrupt shadow position record %s: %s",
                    row.get("shadow_id"),
                    exc,
                )

    def _restore_state(self) -> None:
        try:
            state = json.loads(self._state_file.read_text(encoding="utf-8"))
        except Exception as exc:
            log.warning(
                "Corrupt open_shadows.json (%s); starting with empty shadow state", exc
            )
            return
        if not isinstance(state, dict):
            log.warning(
                "Invalid open_shadows.json root type %s; ignoring", type(state).__name__
            )
            return
        try:
            raw_day = state.get("day")
            self._day = date.fromisoformat(raw_day) if raw_day else None
        except Exception as exc:
            log.warning("Invalid day in open_shadows.json (%s); resetting day", exc)
            self._day = None
        seen = state.get("seen")
        if isinstance(seen, list):
            self._seen_signals.update(str(s) for s in seen)
        self._restore_counts(state.get("counts"))
        self._restore_positions(state.get("positions"))

    def persist_state(self) -> None:
        state = {
            "day": self._day,
            "counts": [(tag, sym, n) for (tag, sym), n in self._daily_counts.items()],
            "seen": sorted(self._seen_signals),
            "positions": [asdict(p) for p in self.open_shadows.values()],
        }
        atomic_write_json(self._state_file, state)

    def _roll_day(self, today: date) -> None:
        if self._day == today:
            return
        self._day = today
        self._daily_counts.clear()
        for row in _journal_rows(self._entries_file):
            if str(row.get("entry_ts", ""))[:10] == today.isoformat():
                key = (row["tag"], row["symbol"])
                self._daily_counts[key] = self._daily_counts.get(key, 0) + 1
        self._seen_signals.clear()

    def _has_open(self, tag: str, symbol: str) -> bool:
        return any(
            p.tag == tag and p.symbol == symbol for p in self.open_shadows.values()
        )

    def _spawn_shadow(
        self,
        category: str,
        tag: str,
        profile_key: str,
        symbol: str,
        side: m.Side,
        underlying_px: float,
        atr_val: float,
        contract: m.Contract,
        quote: m.Quote,
        now: datetime,
        detail: str = "",
    ) -> Optional[ShadowPosition]:
        self._roll_day(now.date())
        profile = cfg.PROFILES[profile_key]
        if self._has_open(tag, symbol):
            return None
        price = shadow_entry_price(profile, contract, quote, now)
        if price is None or atr_val <= 0:
            return None

        entry_fill = round(price + profile.entry_slip_ticks * contract.tick_size, 4)
        delta_used = (
            abs(quote.delta)
            if (quote.delta is not None and abs(quote.delta) > 0)
            else 0.55
        )
        u_sl_dist = profile.sl_atr_mult * atr_val
        u_sl = (
            (underlying_px - u_sl_dist)
            if side == m.Side.CE
            else (underlying_px + u_sl_dist)
        )
        entry_chg = compute_order_charges(
            contract.exchange, "BUY", contract.lot_size, entry_fill
        )["total"]
        min_fee_r_pts = (entry_chg * 4.0) / max(1, contract.lot_size)
        min_opt_pct = float(getattr(profile, "min_opt_risk_pct", cfg.MIN_OPT_RISK_PCT))
        min_opt_risk = max(4.0 * contract.tick_size, min_opt_pct * entry_fill)
        raw_r = max(
            min_opt_risk,
            min_fee_r_pts,
            min(delta_used * u_sl_dist, profile.max_opt_risk_pct * entry_fill),
        )
        opt_risk_pts = round_to_tick(raw_r, contract.tick_size)
        init_sl = max(
            contract.tick_size,
            round_to_tick(entry_fill - opt_risk_pts, contract.tick_size),
        )

        sid = f"SHD_{uuid.uuid4().hex[:10].upper()}"
        pos = ShadowPosition(
            shadow_id=sid,
            category=category,
            tag=tag,
            lane=m.Lane(profile.lane),
            profile_key=profile_key,
            symbol=symbol,
            contract=contract,
            entry_ts=now,
            entry_fill=entry_fill,
            initial_opt_sl=init_sl,
            current_opt_sl=init_sl,
            opt_risk_pts=opt_risk_pts,
            underlying_entry=underlying_px,
            underlying_sl=u_sl,
            peak_bid=entry_fill,
            last_live_bid=entry_fill,
            entry_charges_inr=entry_chg,
            session_bucket=clock.classify_session_bucket(profile.exchange, now),
            entry_iv=float(quote.iv) if quote.iv else None,
            detail=detail,
        )
        self.open_shadows[sid] = pos
        self._daily_counts[(tag, symbol)] = self._daily_counts.get((tag, symbol), 0) + 1
        self.persist_state()
        return pos

    def spawn_blocked_ghost(
        self,
        filter_reason: str,
        profile_key: str,
        symbol: str,
        side: m.Side,
        bar_ts: datetime,
        underlying_px: float,
        atr_val: float,
        contract: m.Contract,
        quote: m.Quote,
        now: datetime,
    ) -> Optional[ShadowPosition]:
        """Pillar B: Tracks a live-tick Ghost trade whenever a primary setup is blocked
        by a LIVE filter or risk gate.
        """
        if not cfg.SHADOW_GHOST_LAB_ENABLED:
            return None
        self._roll_day(now.date())
        dedupe_key = f"GHOST:{filter_reason}:{symbol}:{side.value}:{bar_ts.isoformat()}"
        if dedupe_key in self._seen_signals:
            return None
        pos = self._spawn_shadow(
            category="GHOST",
            tag=f"GHOST:{filter_reason}",
            profile_key=profile_key,
            symbol=symbol,
            side=side,
            underlying_px=underlying_px,
            atr_val=atr_val,
            contract=contract,
            quote=quote,
            now=now,
            detail=f"Blocked by {filter_reason}",
        )
        if pos is not None:
            self._seen_signals.add(dedupe_key)
            self.persist_state()
        return pos

    def _close_shadow(
        self, shadow_id: str, exit_bid: float, exit_reason: str, now: datetime
    ) -> Dict[str, Any]:
        pos = self.open_shadows[shadow_id]
        profile = cfg.PROFILES[pos.profile_key]
        tick = pos.contract.tick_size
        exit_fill = max(tick, round(exit_bid - profile.exit_slip_ticks * tick, 4))
        units = pos.contract.lot_size
        sell_chg = compute_order_charges(
            pos.contract.exchange, "SELL", units, exit_fill
        )["total"]
        total_chg = round(pos.entry_charges_inr + sell_chg, 2)
        gross = round((exit_fill - pos.entry_fill) * units, 2)
        net = round(gross - total_chg, 2)
        net_r = round(net / max(1.0, pos.opt_risk_pts * units), 4)

        rec = {
            "shadow_id": pos.shadow_id,
            "category": pos.category,
            "tag": pos.tag,
            "lane": pos.lane.value,
            "session_bucket": pos.session_bucket,
            "profile_key": pos.profile_key,
            "symbol": pos.symbol,
            "trading_symbol": pos.contract.trading_symbol,
            "side": pos.contract.side.value,
            "entry_ts": pos.entry_ts.isoformat(),
            "exit_ts": now.isoformat(),
            "entry_fill": pos.entry_fill,
            "exit_fill": exit_fill,
            "opt_risk_pts": pos.opt_risk_pts,
            "exit_reason": exit_reason,
            "exit_stage": pos.exit_stage,
            "gross_pnl_inr": gross,
            "charges_inr": total_chg,
            "net_pnl_inr": net,
            "net_r": net_r,
            "mfe_r": round(pos.mfe_r, 4),
            "mae_r": round(pos.mae_r, 4),
            "bars_held": pos.bars_held,
            "detail": pos.detail,
            "strategy_version": cfg.STRATEGY_VERSION,
            "checkpoint": cfg.STRATEGY_CHECKPOINT,
        }
        target = self._entries_file if pos.category == "STRATEGY" else self._ghosts_file
        append_jsonl_locked(target, rec)
        del self.open_shadows[shadow_id]
        self.persist_state()
        return rec

    def _update_shadow_floor(
        self,
        pos: ShadowPosition,
        profile: cfg.AssetProfile,
        live_bid: float,
        be_buf: float,
        units: int,
    ) -> Optional[str]:
        if profile.use_unified_exit:
            stg, fl, rng = exits.compute_unified_floor(
                pos.entry_fill,
                pos.peak_bid,
                pos.opt_risk_pts,
                be_buf,
                units,
                pos.contract.tick_size,
                profile,
                prev_floor=pos.current_opt_sl if pos.active_rung >= 1 else 0.0,
            )
            if fl > pos.current_opt_sl:
                pos.current_opt_sl = fl
                pos.exit_stage = stg
            elif pos.exit_stage != "STAGE2_OFI_LOCK" and rng >= pos.active_rung:
                pos.exit_stage = stg
            pos.active_rung = max(pos.active_rung, rng)
            return exits.check_unified_target_hit(
                pos, live_bid, units, pos.contract.tick_size, profile
            )
        stg, new_sl, new_rng, r3_exit = exits.evaluate_classic_three_rung(
            pos.entry_fill,
            pos.peak_bid,
            live_bid,
            pos.opt_risk_pts,
            be_buf,
            pos.contract.tick_size,
            profile,
            pos.current_opt_sl,
            pos.active_rung,
        )
        pos.exit_stage = stg
        pos.current_opt_sl = max(pos.current_opt_sl, new_sl)
        pos.active_rung = max(pos.active_rung, new_rng)
        return r3_exit

    @staticmethod
    def _resolve_sl_exit_reason(pos: ShadowPosition, profile: cfg.AssetProfile) -> str:
        return exits.resolve_sl_exit_reason(pos, profile)

    def _check_shadow_stop_breach(
        self,
        pos: ShadowPosition,
        profile: cfg.AssetProfile,
        live_bid: float,
        prev_bid: float,
        underlying_ltp: float,
    ) -> Optional[str]:
        u_breached = underlying_ltp > 0 and (
            (pos.contract.side == m.Side.CE and underlying_ltp <= pos.underlying_sl)
            or (pos.contract.side == m.Side.PE and underlying_ltp >= pos.underlying_sl)
        )
        u_healthy = (underlying_ltp > 0) and (not u_breached)
        if underlying_ltp > 0 and exits.is_catastrophic_underlying_breach(
            pos.contract.side, underlying_ltp, pos.underlying_entry, pos.underlying_sl
        ):
            return "EXIT_UNDERLYING_SL"
        repeated_stub = exits.is_micro_stub_glitch(prev_bid, pos.entry_fill, u_healthy)
        if exits.is_catastrophic_opt_breach(
            live_bid, pos.entry_fill, pos.opt_risk_pts, u_healthy and not repeated_stub
        ):
            return "EXIT_OPT_SL"
        if live_bid <= pos.current_opt_sl and not exits.is_micro_stub_glitch(
            live_bid, pos.entry_fill, u_healthy
        ):
            if exits.check_sl_breach_tick(
                pos, live_bid, profile, u_healthy, repeated_stub
            ):
                return self._resolve_sl_exit_reason(pos, profile)
        else:
            pos.sl_breach_ticks = max(0, pos.sl_breach_ticks - 1)
        if pos.active_rung == 0 and u_breached and live_bid < pos.entry_fill:
            pos.u_sl_breach_ticks += 1
            if pos.u_sl_breach_ticks >= 2:
                return "EXIT_UNDERLYING_SL"
        else:
            pos.u_sl_breach_ticks = 0
        return None

    def _process_shadow_tick(
        self,
        sid: str,
        pos: ShadowPosition,
        live_bid: float,
        underlying_ltp: float,
        now: datetime,
        opt_micro: Optional[Any],
    ) -> Optional[Dict[str, Any]]:
        if pos.pending_exit_reason:
            return self._close_shadow(sid, live_bid, pos.pending_exit_reason, now)
        profile = cfg.PROFILES[pos.profile_key]
        units = pos.contract.lot_size
        prior_floor = pos.current_opt_sl
        exits.capture_entry_iv(pos, opt_micro)
        est_sell = compute_order_charges(
            pos.contract.exchange, "SELL", units, live_bid
        )["total"]
        be_buf = exits.compute_be_buf_pts(
            pos.entry_charges_inr,
            est_sell,
            units,
            pos.contract.tick_size,
            profile.exit_slip_ticks,
        )
        pos.mae_r = min(pos.mae_r, (live_bid - pos.entry_fill) / pos.opt_risk_pts)
        prev_bid = pos.last_live_bid
        conf_pk, new_last = exits.confirmed_peak(prev_bid, live_bid)
        pos.last_live_bid = new_last
        if conf_pk > pos.peak_bid:
            pos.peak_bid = conf_pk
            pos.bars_since_peak = 0
        pos.mfe_r = max(pos.mfe_r, (pos.peak_bid - pos.entry_fill) / pos.opt_risk_pts)
        floor_exit = self._update_shadow_floor(pos, profile, live_bid, be_buf, units)
        if floor_exit is not None:
            return self._close_shadow(sid, live_bid, floor_exit, now)
        if opt_micro is not None and (
            (pos.active_rung >= 2 and pos.mfe_r >= 1.50)
            or (pos.active_rung == 0 and pos.mfe_r >= 0.70)
        ):
            exits.apply_dynamic_ofi_floor_to_pos(pos, opt_micro, be_buf, live_bid)
        stop_exit = self._check_shadow_stop_breach(
            pos, profile, live_bid, prev_bid, underlying_ltp
        )
        if stop_exit is not None:
            return self._close_shadow(sid, live_bid, stop_exit, now)
        if sid in self.open_shadows and pos.current_opt_sl > prior_floor:
            self.persist_state()
        return None

    def on_tick(
        self,
        instrument_key: str,
        live_bid: float,
        underlying_ltp: float,
        now: datetime,
        *,
        opt_micro: Optional[Any] = None,
    ) -> List[Dict[str, Any]]:
        """Updates all open shadow positions watching instrument_key with full
        PositionManager exit parity.
        """
        if live_bid <= 0:
            return []
        closed_recs: List[Dict[str, Any]] = []
        for sid, pos in list(self.open_shadows.items()):
            if pos.contract.instrument_key != instrument_key:
                continue
            rec = self._process_shadow_tick(
                sid, pos, live_bid, underlying_ltp, now, opt_micro
            )
            if rec is not None:
                closed_recs.append(rec)
        return closed_recs

    @staticmethod
    def _check_shadow_bar_stall(
        pos: ShadowPosition,
        live_bid: float,
        profile: cfg.AssetProfile,
        live_iv: Optional[float],
    ) -> Optional[str]:
        if pos.active_rung != 0:
            return None
        dt_rsn = exits.check_pos_dead_trade(pos, live_bid, profile)
        if dt_rsn:
            return dt_rsn
        iv_rsn = exits.check_iv_crush_stall(
            pos.bars_held, pos.mfe_r, pos.entry_iv, live_iv
        )
        if iv_rsn:
            return iv_rsn
        if (
            profile.stall_max_bars > 0
            and pos.bars_held >= profile.stall_max_bars
            and (pos.mfe_r < profile.stall_min_mfe_r or live_bid <= pos.entry_fill)
        ):
            return "EXIT_STALL_TIME"
        return None

    def on_5m_bar_close(
        self,
        instrument_key: str,
        live_bid: float,
        now: datetime,
        *,
        live_iv: Optional[float] = None,
        shadow_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        closed_recs: List[Dict[str, Any]] = []
        if live_bid <= 0:
            return closed_recs
        for sid, pos in list(self.open_shadows.items()):
            if shadow_id is not None and sid != shadow_id:
                continue
            if pos.contract.instrument_key != instrument_key:
                continue
            profile = cfg.PROFILES[pos.profile_key]
            pos.bars_held += 1
            stall_rsn = self._check_shadow_bar_stall(pos, live_bid, profile, live_iv)
            if stall_rsn is not None:
                closed_recs.append(self._close_shadow(sid, live_bid, stall_rsn, now))
                continue
            exits.apply_stagnation_tighten_to_pos(pos, live_bid, profile)
            if sid in self.open_shadows:
                self.persist_state()
        return closed_recs

    def check_clock_exits(self, md: MarketDataStore, now: datetime) -> int:
        """Flattens shadow positions that hit EIA flatten window (PositionManager
        parity).
        """
        closed = 0
        for sid, pos in list(self.open_shadows.items()):
            if clock.is_eia_flatten_window(
                pos.symbol, now, active_rung=pos.active_rung
            ):
                q = md.latest_quote(pos.contract.instrument_key)
                px = (
                    book_price(q, pos.contract, m.OrderSide.SELL, 1)
                    if q and q.is_fresh(now, cfg.MAX_FEED_AGE_SEC)
                    else None
                )
                if px is None:
                    pos.pending_exit_reason = "EXIT_EIA_FLATTEN"
                    self.persist_state()
                    continue
                self._close_shadow(sid, px, "EXIT_EIA_FLATTEN", now)
                closed += 1
        return closed

    def flatten_all(
        self,
        reason: str,
        md: MarketDataStore,
        now: datetime,
        lane_filter: Optional[m.Lane] = None,
        *,
        force_mark: bool = False,
    ) -> int:
        closed = 0
        for sid, pos in list(self.open_shadows.items()):
            if lane_filter is not None and pos.lane != lane_filter:
                continue
            q = md.latest_quote(pos.contract.instrument_key)
            px = (
                book_price(q, pos.contract, m.OrderSide.SELL, 1)
                if q and q.is_fresh(now, cfg.MAX_FEED_AGE_SEC)
                else None
            )
            if px is None:
                if force_mark and pos.last_live_bid > 0:
                    px = pos.last_live_bid
                else:
                    pos.pending_exit_reason = reason
                    self.persist_state()
                    continue
            self._close_shadow(sid, px, reason, now)
            closed += 1
        return closed


def _summarize_jsonl_by_tag(
    path: Path, lane_filter: str = "", *, exit_day: str = ""
) -> Dict[str, Dict[str, Any]]:
    if not path.is_file():
        return {}
    buckets: Dict[str, List[Dict[str, Any]]] = {}
    lf = lane_filter.strip().upper()
    for ln in path.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        try:
            rec = json.loads(ln)
            if exit_day and str(rec.get("exit_ts", ""))[:10] != exit_day:
                continue
            if lf and lf != "ALL" and str(rec.get("lane", "")).upper() != lf:
                continue
            buckets.setdefault(str(rec.get("tag", "UNKNOWN")), []).append(rec)
        except Exception as exc:
            log.warning("Skipping malformed shadow record in %s: %s", path, exc)
            continue
    out: Dict[str, Dict[str, Any]] = {}
    for tag, rows in sorted(buckets.items()):
        n = len(rows)
        wins = sum(1 for r in rows if float(r.get("net_pnl_inr", 0.0)) > 0)
        net_sum = sum(float(r.get("net_pnl_inr", 0.0)) for r in rows)
        gw = sum(
            float(r.get("net_pnl_inr", 0.0))
            for r in rows
            if float(r.get("net_pnl_inr", 0.0)) > 0
        )
        gl = sum(
            abs(float(r.get("net_pnl_inr", 0.0)))
            for r in rows
            if float(r.get("net_pnl_inr", 0.0)) < 0
        )
        avg_r = sum(float(r.get("net_r", 0.0)) for r in rows) / max(1, n)
        avg_mfe = sum(float(r.get("mfe_r", 0.0)) for r in rows) / max(1, n)
        pf = round(gw / gl, 2) if gl > 0 else (99.0 if gw > 0 else 0.0)
        lanes = sorted({str(r.get("lane", "")) for r in rows if r.get("lane")})
        out[tag] = {
            "lane": lanes[0] if len(lanes) == 1 else ", ".join(lanes),
            "trades": n,
            "wins": wins,
            "win_rate_pct": round((wins / max(1, n)) * 100.0, 1),
            "net_pnl_inr": round(net_sum, 2),
            "avg_r": round(avg_r, 3),
            "avg_mfe_r": round(avg_mfe, 2),
            "profit_factor": pf,
        }
    return out


def summarize_shadow_strategies(
    reports_dir: Optional[Path] = None, lane_filter: str = "", *, exit_day: str = ""
) -> Dict[str, Dict[str, Any]]:
    rdir = reports_dir or cfg.REPORTS_DIR
    return _summarize_jsonl_by_tag(
        rdir / "shadow_entries.jsonl", lane_filter=lane_filter, exit_day=exit_day
    )


def summarize_shadow_ghosts(
    reports_dir: Optional[Path] = None, lane_filter: str = "", *, exit_day: str = ""
) -> Dict[str, Dict[str, Any]]:
    rdir = reports_dir or cfg.REPORTS_DIR
    return _summarize_jsonl_by_tag(
        rdir / "shadow_ghosts.jsonl", lane_filter=lane_filter, exit_day=exit_day
    )


def summarize_shadow_sessions(
    reports_dir: Optional[Path] = None, lane_filter: str = "", *, exit_day: str = ""
) -> Dict[str, Dict[str, Any]]:
    """Groups closed Shadow Lab entries by (lane, session_bucket)."""
    rdir = reports_dir or cfg.REPORTS_DIR
    path = rdir / "shadow_entries.jsonl"
    if not path.is_file():
        return {}
    buckets: Dict[str, List[Dict[str, Any]]] = {}
    lf = lane_filter.strip().upper()
    for ln in path.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        try:
            rec = json.loads(ln)
            if exit_day and str(rec.get("exit_ts", ""))[:10] != exit_day:
                continue
            lane = str(rec.get("lane", "UNKNOWN")).upper()
            if lf and lf != "ALL" and lane != lf:
                continue
            sess = str(rec.get("session_bucket", "UNKNOWN")).upper()
            buckets.setdefault(f"{lane} | {sess}", []).append(rec)
        except Exception as exc:
            log.warning("Skipping malformed shadow session record in %s: %s", path, exc)
            continue
    out: Dict[str, Dict[str, Any]] = {}
    for key, rows in sorted(buckets.items()):
        n = len(rows)
        wins = sum(1 for r in rows if float(r.get("net_pnl_inr", 0.0)) > 0)
        net_sum = sum(float(r.get("net_pnl_inr", 0.0)) for r in rows)
        gw = sum(
            float(r.get("net_pnl_inr", 0.0))
            for r in rows
            if float(r.get("net_pnl_inr", 0.0)) > 0
        )
        gl = sum(
            abs(float(r.get("net_pnl_inr", 0.0)))
            for r in rows
            if float(r.get("net_pnl_inr", 0.0)) < 0
        )
        avg_r = sum(float(r.get("net_r", 0.0)) for r in rows) / max(1, n)
        avg_mfe = sum(float(r.get("mfe_r", 0.0)) for r in rows) / max(1, n)
        pf = round(gw / gl, 2) if gl > 0 else (99.0 if gw > 0 else 0.0)
        lane_part, sess_part = key.split(" | ", 1)
        out[key] = {
            "lane": lane_part,
            "session_bucket": sess_part,
            "trades": n,
            "wins": wins,
            "win_rate_pct": round((wins / max(1, n)) * 100.0, 1),
            "net_pnl_inr": round(net_sum, 2),
            "avg_r": round(avg_r, 3),
            "avg_mfe_r": round(avg_mfe, 2),
            "profit_factor": pf,
        }
    return out
