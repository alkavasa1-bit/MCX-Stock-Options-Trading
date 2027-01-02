"""
shadow/shadow_lab.py — Live Blocked-Filter Ghost Lab (Pillar B).

Tracks live-tick Ghost trades (reports/shadow_ghosts.jsonl) whenever a primary setup
is blocked by a live filter or risk gate.
Exit management has full parity with PositionManager (hard target, 1-tick profit-lock,
deep-SL breach, dynamic OFI floor, IV-crush stall, dead-trade, EIA flatten).
Zero impact on the primary paper book; zero live broker calls.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

from core import clock
from core import config as cfg
from core import models as m
from core.io_utils import append_jsonl_locked, atomic_write_json, read_jsonl
from core.pricing import (
    book_price,
    compute_opt_risk_pts,
    compute_order_charges,
    effective_quote_max_age,
    round_to_tick,
    shadow_entry_price,
)
from core.provenance import provenance_fields
from execution import exits
from feed.market_data import MarketDataStore

log = logging.getLogger(__name__)


def _journal_rows(path: Path) -> Iterator[dict]:
    yield from read_jsonl(
        path,
        dict_only=True,
        on_error=lambda p, exc: log.warning(
            "Skipping malformed JSONL row in %s: %s", p, exc
        ),
    )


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
    entry_iv: float | None = None
    entry_vega: float | None = None
    detail: str = ""
    pending_exit_reason: str = ""
    last_5m_eval_bucket_iso: str = ""
    bar_ts_iso: str = ""
    setup_reason: str = ""
    lots: int = 1

    @property
    def tick_size(self) -> float:
        return self.contract.tick_size

    @property
    def total_units(self) -> int:
        return max(1, int(self.lots)) * self.contract.lot_size


class ShadowStrategyLab:
    """Runs passive blocked-filter ghosts (Pillar B) in parallel with the paper desk."""

    def __init__(
        self,
        reports_dir: Path | None = None,
        *,
        ghosts_filename: str = "shadow_ghosts.jsonl",
        state_filename: str = "open_shadows.json",
    ) -> None:
        self.reports_dir = reports_dir or cfg.REPORTS_DIR
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        self._ghosts_file = self.reports_dir / str(ghosts_filename)
        self.open_shadows: dict[str, ShadowPosition] = {}
        self._day: date | None = None
        self._daily_counts: dict[tuple[str, str], int] = {}
        self._seen_signals: set[str] = set()
        self._state_file = self.reports_dir / str(state_filename)
        if self._state_file.is_file():
            self._restore_state()

    def _restore_counts(self, counts: Any) -> None:
        if not isinstance(counts, list):
            return
        for item in counts:
            try:
                tag, symbol, n = item
                self._daily_counts[(str(tag), str(symbol))] = int(n)
            except (TypeError, ValueError) as exc:
                log.debug("Skipping malformed shadow count entry %r: %s", item, exc)

    def _restore_positions(self, positions: Any) -> None:
        if not isinstance(positions, list):
            return
        closed_ids = {
            r.get("shadow_id") for r in _journal_rows(self._ghosts_file)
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
                rec.setdefault("entry_vega", None)
                rec.pop("ofi_shield_armed", None)
                rec.setdefault("bars_since_peak", 0)
                rec.setdefault("last_5m_eval_bucket_iso", "")
                rec.setdefault("bar_ts_iso", "")
                rec.setdefault("setup_reason", "")
                rec.setdefault("lots", 1)
                sp = ShadowPosition(**rec)
                if sp.opt_risk_pts <= 0:
                    raise ValueError(f"non-positive opt_risk_pts={sp.opt_risk_pts}")
                self.open_shadows[sp.shadow_id] = sp
            except (KeyError, TypeError, ValueError) as exc:
                log.warning(
                    "Skipping corrupt shadow position record %s: %s",
                    row.get("shadow_id"),
                    exc,
                )

    def _restore_state(self) -> None:
        try:
            state = json.loads(self._state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError) as exc:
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
        except (TypeError, ValueError) as exc:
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
        fallback_delta: float | None = None,
        bar_ts: datetime | None = None,
        setup_reason: str = "",
    ) -> ShadowPosition | None:
        self._roll_day(now.date())
        profile = cfg.get_symbol_profile(symbol, profile_key)
        if self._has_open(tag, symbol):
            return None
        price = shadow_entry_price(profile, contract, quote, now)
        if price is None or atr_val <= 0:
            return None

        lots = max(
            1,
            int((getattr(cfg, "FIXED_LOTS_BY_SYMBOL", {}) or {}).get(symbol.upper(), 1)),
        )
        entry_slip = max(0, int(getattr(cfg, "PAPER_SLIPPAGE_TICKS_ENTRY", 1))) * max(
            0.01, float(contract.tick_size)
        )
        entry_fill = round(
            max(
                contract.tick_size,
                round_to_tick(price + entry_slip, contract.tick_size),
            ),
            4,
        )
        if quote.delta is not None and abs(quote.delta) > 0:
            delta_used = abs(quote.delta)
        elif fallback_delta is not None and abs(float(fallback_delta)) > 0:
            delta_used = abs(float(fallback_delta))
        else:
            return None
        u_sl_dist = profile.sl_atr_mult * atr_val
        units = lots * contract.lot_size
        entry_chg = compute_order_charges(
            contract.exchange, "BUY", units, entry_fill
        )["total"]
        opt_risk_pts = compute_opt_risk_pts(
            profile, contract.tick_size, entry_fill, delta_used, u_sl_dist
        )
        min_opt_pct = float(getattr(profile, "min_opt_risk_pct", cfg.MIN_OPT_RISK_PCT))
        min_opt_risk = max(4.0 * contract.tick_size, min_opt_pct * entry_fill)
        raw_struct = delta_used * u_sl_dist
        max_infl = float(getattr(cfg, "MAX_1R_FLOOR_INFLATION_RATIO", 1.50))
        if raw_struct < min_opt_risk and raw_struct > 0.0 and (opt_risk_pts / raw_struct) > max_infl:
            return None
        if raw_struct < min_opt_risk and delta_used > 0:
            u_sl_dist = max(u_sl_dist, opt_risk_pts / max(0.25, delta_used))
        u_sl = (
            (underlying_px - u_sl_dist)
            if side == m.Side.CE
            else (underlying_px + u_sl_dist)
        )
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
            entry_vega=float(quote.vega) if quote.vega is not None else None,
            detail=detail,
            bar_ts_iso=bar_ts.isoformat() if bar_ts is not None else "",
            setup_reason=str(setup_reason or ""),
            lots=lots,
        )
        self.open_shadows[sid] = pos
        self._daily_counts[(tag, symbol)] = self._daily_counts.get((tag, symbol), 0) + 1
        self.persist_state()
        return pos

    def spawn_micro_shadow(
        self,
        setup_name: str,
        profile_key: str,
        symbol: str,
        side: m.Side,
        underlying_px: float,
        atr_val: float,
        contract: m.Contract,
        quote: m.Quote,
        now: datetime,
        *,
        detail: str = "",
        fallback_delta: float | None = None,
    ) -> ShadowPosition | None:
        """Tracks a frozen parallel-shadow entry from strategy/micro_engine.py."""
        tag = f"MICRO:{setup_name}:{side.value}"
        return self._spawn_shadow(
            category="MICRO",
            tag=tag,
            profile_key=profile_key,
            symbol=symbol,
            side=side,
            underlying_px=underlying_px,
            atr_val=atr_val,
            contract=contract,
            quote=quote,
            now=now,
            detail=detail,
            fallback_delta=fallback_delta,
            bar_ts=now,
            setup_reason=setup_name,
        )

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
        *,
        fallback_delta: float | None = None,
        setup_reason: str = "",
    ) -> ShadowPosition | None:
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
            fallback_delta=fallback_delta,
            bar_ts=bar_ts,
            setup_reason=setup_reason,
        )
        if pos is not None:
            self._seen_signals.add(dedupe_key)
            self.persist_state()
        return pos

    def _close_shadow(
        self,
        shadow_id: str,
        exit_bid: float,
        exit_reason: str,
        now: datetime,
        *,
        exit_mark_source: str | None = None,
    ) -> dict[str, Any]:
        pos = self.open_shadows[shadow_id]
        tick = pos.contract.tick_size
        slip_ticks = (
            int(getattr(cfg, "PAPER_SLIPPAGE_TICKS_EXIT_TARGET", 1))
            if exit_reason == "EXIT_RUNG3_TARGET"
            else int(getattr(cfg, "PAPER_SLIPPAGE_TICKS_EXIT_SL", 2))
        )
        exit_slip = max(0, slip_ticks) * max(0.01, float(tick))
        exit_fill = round(
            max(tick, round_to_tick(exit_bid - exit_slip, tick)),
            4,
        )
        units = pos.total_units
        sell_chg = compute_order_charges(
            pos.contract.exchange, "SELL", units, exit_fill
        )["total"]
        total_chg = round(pos.entry_charges_inr + sell_chg, 2)
        gross = round((exit_fill - pos.entry_fill) * units, 2)
        net = round(gross - total_chg, 2)
        net_r = round(net / max(1.0, pos.opt_risk_pts * units), 4)

        rec: dict[str, Any] = {
            "shadow_id": pos.shadow_id,
            "category": pos.category,
            "tag": pos.tag,
            "lane": pos.lane.value,
            "session_bucket": pos.session_bucket,
            "profile_key": pos.profile_key,
            "symbol": pos.symbol,
            "contract_key": pos.contract.instrument_key,
            "trading_symbol": pos.contract.trading_symbol,
            "side": pos.contract.side.value,
            "lots": pos.lots,
            "lot_size": pos.contract.lot_size,
            "tick_size": pos.contract.tick_size,
            "entry_ts": pos.entry_ts.isoformat(),
            "exit_ts": now.isoformat(),
            "entry_fill": pos.entry_fill,
            "exit_fill": exit_fill,
            "opt_risk_pts": pos.opt_risk_pts,
            "exit_reason": exit_reason,
            "exit_stage": pos.exit_stage,
            "setup_reason": pos.setup_reason,
            "bar_ts": pos.bar_ts_iso,
            "gross_pnl_inr": gross,
            "charges_inr": total_chg,
            "net_pnl_inr": net,
            "net_r": net_r,
            "mfe_r": round(pos.mfe_r, 4),
            "mae_r": round(pos.mae_r, 4),
            "bars_held": pos.bars_held,
            "detail": pos.detail,
            **provenance_fields(),
        }
        if exit_mark_source:
            rec["exit_mark_source"] = exit_mark_source
        append_jsonl_locked(self._ghosts_file, rec)
        del self.open_shadows[shadow_id]
        self.persist_state()
        return rec

    def _update_shadow_floor(
        self,
        pos: ShadowPosition,
        profile: cfg.AssetProfile,
        live_bid: float,
        be_buf: float,
        *,
        target_bid: float | None = None,
    ) -> str | None:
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
            target_bid=target_bid,
            units=pos.total_units,
        )
        pos.exit_stage = stg
        pos.current_opt_sl = max(pos.current_opt_sl, new_sl)
        pos.active_rung = max(pos.active_rung, new_rng)
        return r3_exit

    def _check_shadow_stop_breach(
        self,
        pos: ShadowPosition,
        profile: cfg.AssetProfile,
        live_bid: float,
        prev_bid: float,
        underlying_ltp: float,
        *,
        count_underlying_breach: bool = True,
    ) -> str | None:
        u_breached = underlying_ltp > 0 and (
            (pos.contract.side == m.Side.CE and underlying_ltp <= pos.underlying_sl)
            or (pos.contract.side == m.Side.PE and underlying_ltp >= pos.underlying_sl)
        )
        u_healthy = (underlying_ltp > 0) and (not u_breached)
        u_stale = underlying_ltp <= 0
        if (
            not exits.is_profit_locked(pos)
            and underlying_ltp > 0
            and exits.is_catastrophic_underlying_breach(
                pos.contract.side, underlying_ltp, pos.underlying_entry, pos.underlying_sl
            )
        ):
            return "EXIT_UNDERLYING_SL"
        repeated_stub = exits.is_micro_stub_glitch(
            prev_bid, pos.entry_fill, u_healthy, underlying_stale=u_stale
        )
        if exits.is_catastrophic_opt_breach(
            live_bid,
            pos.entry_fill,
            pos.opt_risk_pts,
            u_healthy and not repeated_stub,
            underlying_stale=u_stale and not repeated_stub,
        ):
            return "EXIT_OPT_SL"
        if live_bid <= pos.current_opt_sl and not exits.is_micro_stub_glitch(
            live_bid, pos.entry_fill, u_healthy, underlying_stale=u_stale
        ):
            if exits.check_sl_breach_tick(
                pos,
                live_bid,
                profile,
                u_healthy,
                repeated_stub,
                underlying_stale=u_stale,
            ):
                return exits.resolve_sl_exit_reason(pos, profile)
        else:
            pos.sl_breach_ticks = max(0, pos.sl_breach_ticks - 1)
        if count_underlying_breach:
            if not exits.is_profit_locked(pos) and u_breached:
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
        opt_micro: Any | None,
        *,
        count_underlying_breach: bool = True,
    ) -> dict[str, Any] | None:
        if pos.pending_exit_reason:
            return self._close_shadow(sid, live_bid, pos.pending_exit_reason, now)
        profile = cfg.get_symbol_profile(pos.symbol, pos.profile_key)
        units = pos.total_units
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
            lots=pos.lots,
        )
        u_breached_mae = underlying_ltp > 0 and (
            (pos.contract.side == m.Side.CE and underlying_ltp <= pos.underlying_sl)
            or (pos.contract.side == m.Side.PE and underlying_ltp >= pos.underlying_sl)
        )
        u_healthy_mae = (underlying_ltp > 0) and (not u_breached_mae)
        u_stale_mae = underlying_ltp <= 0
        if not exits.is_micro_stub_glitch(
            live_bid, pos.entry_fill, u_healthy_mae, underlying_stale=u_stale_mae
        ):
            pos.mae_r = min(pos.mae_r, (live_bid - pos.entry_fill) / pos.opt_risk_pts)
        prev_bid = pos.last_live_bid
        conf_pk, new_last = exits.confirmed_peak(prev_bid, live_bid)
        pos.last_live_bid = new_last
        if conf_pk > pos.peak_bid:
            prev_peak = pos.peak_bid
            pos.peak_bid = conf_pk
            if exits.is_meaningful_new_peak(
                conf_pk, prev_peak, pos.contract.tick_size, pos.opt_risk_pts
            ):
                pos.bars_since_peak = 0
        pos.mfe_r = max(pos.mfe_r, (pos.peak_bid - pos.entry_fill) / pos.opt_risk_pts)
        eval_bid = conf_pk if conf_pk > 0 else pos.peak_bid
        floor_exit = self._update_shadow_floor(
            pos,
            profile,
            eval_bid,
            be_buf,
            target_bid=live_bid,
        )
        if floor_exit is not None:
            if floor_exit == "EXIT_RUNG3_TARGET":
                pos.active_rung = max(pos.active_rung, 3)
                pos.exit_stage = "RUNG_3"
            return self._close_shadow(sid, live_bid, floor_exit, now)

        stop_exit = self._check_shadow_stop_breach(
            pos,
            profile,
            live_bid,
            prev_bid,
            underlying_ltp,
            count_underlying_breach=count_underlying_breach,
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
        opt_micro: Any | None = None,
        shadow_id: str | None = None,
        count_underlying_breach: bool = True,
    ) -> list[dict[str, Any]]:
        """Updates all open shadow positions watching instrument_key with full
        PositionManager exit parity.
        """
        if live_bid <= 0:
            return []
        closed_recs: list[dict[str, Any]] = []
        for sid, pos in list(self.open_shadows.items()):
            if shadow_id is not None and sid != shadow_id:
                continue
            if pos.contract.instrument_key != instrument_key:
                continue
            rec = self._process_shadow_tick(
                sid,
                pos,
                live_bid,
                underlying_ltp,
                now,
                opt_micro,
                count_underlying_breach=count_underlying_breach,
            )
            if rec is not None:
                closed_recs.append(rec)
        return closed_recs

    def on_underlying_tick(
        self,
        symbol: str,
        underlying_ltp: float,
        md: MarketDataStore,
        now: datetime,
    ) -> list[dict[str, Any]]:
        """Evaluates underlying SL breaches on live underlying ticks (parity with primary desk)."""
        if underlying_ltp <= 0 or not self.open_shadows:
            return []
        closed_recs: list[dict[str, Any]] = []
        for sid, pos in list(self.open_shadows.items()):
            if pos.symbol != symbol:
                continue
            q = md.latest_quote(pos.contract.instrument_key)
            fresh_px: float | None = None
            if q and q.is_fresh(now, effective_quote_max_age(q)):
                sized_px = book_price(
                    q, pos.contract, m.OrderSide.SELL, pos.lots, is_exit=True
                )
                if sized_px is not None and sized_px > 0:
                    fresh_px = sized_px
                elif q.bid > 0:
                    fresh_px = q.bid
            if not exits.is_profit_locked(pos) and exits.is_catastrophic_underlying_breach(
                pos.contract.side, underlying_ltp, pos.underlying_entry, pos.underlying_sl
            ):
                if fresh_px is not None:
                    closed_recs.append(
                        self._close_shadow(sid, fresh_px, "EXIT_UNDERLYING_SL", now)
                    )
                else:
                    pos.pending_exit_reason = "EXIT_UNDERLYING_SL"
                    self.persist_state()
                continue
            u_breached = (
                pos.contract.side == m.Side.CE and underlying_ltp <= pos.underlying_sl
            ) or (
                pos.contract.side == m.Side.PE and underlying_ltp >= pos.underlying_sl
            )
            if not exits.is_profit_locked(pos) and u_breached:
                pos.u_sl_breach_ticks += 1
                if pos.u_sl_breach_ticks >= 2:
                    if fresh_px is not None:
                        closed_recs.append(
                            self._close_shadow(sid, fresh_px, "EXIT_UNDERLYING_SL", now)
                        )
                    else:
                        pos.pending_exit_reason = "EXIT_UNDERLYING_SL"
                        self.persist_state()
            else:
                pos.u_sl_breach_ticks = 0
        return closed_recs

    def on_5m_bar_close(
        self,
        instrument_key: str,
        live_bid: float,
        now: datetime,
        *,
        live_iv: float | None = None,
        shadow_id: str | None = None,
        holding_trend: bool = False,
        u_ofi_z: float | None = None,
    ) -> list[dict[str, Any]]:
        del live_iv, u_ofi_z
        closed_recs: list[dict[str, Any]] = []
        if live_bid < 0:
            return closed_recs
        dead_max_bars = int(getattr(cfg, "DEAD_TRADE_MAX_BARS", 6))
        stag_bars = int(getattr(cfg, "STAGNATION_BARS_SINCE_PEAK", 4))
        dead_max_peak_r = float(getattr(cfg, "DEAD_TRADE_MAX_PEAK_R", 0.50))
        for sid, pos in list(self.open_shadows.items()):
            if shadow_id is not None and sid != shadow_id:
                continue
            if pos.contract.instrument_key != instrument_key:
                continue
            pos.bars_held += 1
            pos.bars_since_peak += 1
            if (
                live_bid > 0
                and not exits.is_profit_locked(pos)
                and not holding_trend
                and pos.bars_held >= dead_max_bars
                and pos.bars_since_peak >= stag_bars
                and pos.mfe_r < dead_max_peak_r
            ):
                closed_recs.append(
                    self._close_shadow(sid, live_bid, "EXIT_DEAD_TRADE", now)
                )
                continue
            if sid in self.open_shadows:
                self.persist_state()
        return closed_recs

    def check_clock_exits(self, md: MarketDataStore, now: datetime) -> int:
        """Flattens shadow positions on EOD cutoff or EIA flatten window
        (PositionManager parity).
        """
        closed = 0
        hm = clock.hhmm(now)
        is_summer = clock.is_us_dst(now)
        for sid, pos in list(self.open_shadows.items()):
            profile = cfg.get_symbol_profile(pos.symbol, pos.profile_key)
            eod_hm = (
                profile.eod_flatten_hhmm_summer
                if is_summer
                else profile.eod_flatten_hhmm_winter
            )
            exit_reason: str | None = None
            if pos.entry_ts.date() < now.date() or hm >= eod_hm:
                exit_reason = "EXIT_EOD"
            elif clock.is_eia_flatten_window(
                pos.symbol,
                now,
                active_rung=pos.active_rung,
                profit_locked=exits.is_profit_locked(pos),
            ):
                exit_reason = "EXIT_EIA_FLATTEN"
            if exit_reason is None:
                continue
            q = md.latest_quote(pos.contract.instrument_key)
            px = (
                book_price(q, pos.contract, m.OrderSide.SELL, pos.lots, is_exit=True)
                if q and q.is_fresh(now, effective_quote_max_age(q))
                else None
            )
            if px is None:
                pos.pending_exit_reason = exit_reason
                self.persist_state()
                continue
            self._close_shadow(sid, px, exit_reason, now)
            closed += 1
        return closed

    def flatten_all(
        self,
        reason: str,
        md: MarketDataStore,
        now: datetime,
        lane_filter: m.Lane | None = None,
        *,
        force_mark: bool = False,
    ) -> int:
        closed = 0
        for sid, pos in list(self.open_shadows.items()):
            if lane_filter is not None and pos.lane != lane_filter:
                continue
            q = md.latest_quote(pos.contract.instrument_key)
            px = (
                book_price(q, pos.contract, m.OrderSide.SELL, pos.lots, is_exit=True)
                if q and q.is_fresh(now, effective_quote_max_age(q))
                else None
            )
            mark_src: str | None = None
            if px is None:
                if force_mark and pos.last_live_bid > 0:
                    px = pos.last_live_bid
                    mark_src = "STALE_LAST_KNOWN"
                else:
                    pos.pending_exit_reason = reason
                    self.persist_state()
                    continue
            self._close_shadow(sid, px, reason, now, exit_mark_source=mark_src)
            closed += 1
        return closed


def _summarize_jsonl_by_tag(
    path: Path, lane_filter: str = "", *, exit_day: str = ""
) -> dict[str, dict[str, Any]]:
    buckets: dict[str, list[dict[str, Any]]] = {}
    lf = lane_filter.strip().upper()
    for rec in read_jsonl(
        path,
        dict_only=True,
        on_error=lambda p, exc: log.warning(
            "Skipping malformed shadow record in %s: %s", p, exc
        ),
    ):
        if rec.get("exit_mark_source") == "STALE_LAST_KNOWN":
            continue
        if exit_day and str(rec.get("exit_ts", ""))[:10] != exit_day:
            continue
        if lf and lf != "ALL" and str(rec.get("lane", "")).upper() != lf:
            continue
        buckets.setdefault(str(rec.get("tag", "UNKNOWN")), []).append(rec)
    if not buckets:
        return {}
    out: dict[str, dict[str, Any]] = {}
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


def summarize_shadow_ghosts(
    reports_dir: Path | None = None, lane_filter: str = "", *, exit_day: str = ""
) -> dict[str, dict[str, Any]]:
    rdir = reports_dir or cfg.REPORTS_DIR
    return _summarize_jsonl_by_tag(
        rdir / "shadow_ghosts.jsonl", lane_filter=lane_filter, exit_day=exit_day
    )
