"""Central lane, sector, daily loss, day profit lock, rolling R guard, freeze-qty, and
risk-distance sizing authority.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, Iterable, Optional, Set, Tuple

from core import clock
from core import config as cfg
from core import models as m
from core.pricing import compute_order_charges


class RiskManager:
    """Pure risk authority — never touches network or mutates open positions."""

    def __init__(self) -> None:
        self._day: Optional[date] = None
        self._lane_pnl: Dict[str, float] = {}
        self._lane_booked_high: Dict[str, float] = {}
        self._lane_day_r: Dict[str, float] = {}
        self._lane_trades: Dict[str, int] = {}
        self._lane_wins: Dict[str, int] = {}
        self._lane_losses: Dict[str, int] = {}
        self._lane_win_inr: Dict[str, float] = {}
        self._lane_win_gross_inr: Dict[str, float] = {}
        self._lane_loss_inr: Dict[str, float] = {}
        self._lane_max_dd_inr: Dict[str, float] = {}
        self._lane_charges_inr: Dict[str, float] = {}
        self._lane_consec_losses: Dict[str, int] = {}
        self._lane_pause_until: Dict[str, datetime] = {}
        self._symbol_trades_today: Dict[str, int] = {}
        self._symbol_cooldown_until: Dict[str, datetime] = {}
        self._manual_lane_paused: Set[str] = set()
        self._recovery_lane_paused: Set[str] = set()
        self._prior_realized_pnl_inr: float = 0.0

    def set_prior_realized_pnl(self, pnl_inr: float) -> None:
        self._prior_realized_pnl_inr = float(pnl_inr or 0.0)

    def rolling_capital_rs(self) -> float:
        return round(max(0.0, float(cfg.ACCOUNT_CAPITAL_RS)), 2)

    def effective_account_max_daily_loss_rs(self) -> float:
        return cfg.compute_account_max_daily_loss_rs(self.rolling_capital_rs())

    def set_lane_paused(self, lane_key: str, paused: bool) -> None:
        lk = str(lane_key or "").upper()
        if paused:
            self._manual_lane_paused.add(lk)
        else:
            self._manual_lane_paused.discard(lk)

    def is_lane_paused(self, lane_key: str) -> bool:
        return str(lane_key or "").upper() in self._manual_lane_paused

    def set_recovery_lane_paused(self, lane_key: str, paused: bool) -> None:
        lk = str(lane_key or "").upper()
        if paused:
            self._recovery_lane_paused.add(lk)
        else:
            self._recovery_lane_paused.discard(lk)

    def is_recovery_lane_paused(self, lane_key: str) -> bool:
        return str(lane_key or "").upper() in self._recovery_lane_paused

    def reset_for_day(self, trading_day: date) -> None:
        if self._day == trading_day:
            return
        if self._day is not None:
            self._prior_realized_pnl_inr += sum(self._lane_pnl.values())
            self._recovery_lane_paused.clear()
        self._day = trading_day
        self._lane_pnl.clear()
        self._lane_booked_high.clear()
        self._lane_day_r.clear()
        self._lane_trades.clear()
        self._lane_wins.clear()
        self._lane_losses.clear()
        self._lane_win_inr.clear()
        self._lane_win_gross_inr.clear()
        self._lane_loss_inr.clear()
        self._lane_max_dd_inr.clear()
        self._lane_charges_inr.clear()
        self._lane_consec_losses.clear()
        self._lane_pause_until.clear()
        self._symbol_trades_today.clear()
        self._symbol_cooldown_until.clear()

    def record_closed_trade(
        self, trade: m.ClosedTrade, profile: cfg.AssetProfile
    ) -> None:
        self.reset_for_day(trade.exit_ts.date())
        lane_key = trade.lane.value
        new_pnl = self._lane_pnl.get(lane_key, 0.0) + trade.net_pnl_inr
        self._lane_pnl[lane_key] = round(new_pnl, 2)
        booked_high = round(max(self._lane_booked_high.get(lane_key, 0.0), new_pnl), 2)
        self._lane_booked_high[lane_key] = booked_high
        dd_now = max(0.0, booked_high - new_pnl)
        self._lane_max_dd_inr[lane_key] = round(
            max(self._lane_max_dd_inr.get(lane_key, 0.0), dd_now), 2
        )
        self._lane_day_r[lane_key] = round(
            self._lane_day_r.get(lane_key, 0.0) + trade.net_r, 4
        )
        self._lane_trades[lane_key] = self._lane_trades.get(lane_key, 0) + 1
        self._lane_charges_inr[lane_key] = round(
            self._lane_charges_inr.get(lane_key, 0.0) + float(trade.charges_inr or 0.0),
            2,
        )
        if trade.net_pnl_inr > 0:
            self._lane_wins[lane_key] = self._lane_wins.get(lane_key, 0) + 1
            self._lane_win_inr[lane_key] = round(
                self._lane_win_inr.get(lane_key, 0.0) + trade.net_pnl_inr, 2
            )
            gross_win_val = (
                float(trade.gross_pnl_inr)
                if float(trade.gross_pnl_inr or 0.0) > 0
                else (float(trade.net_pnl_inr) + float(trade.charges_inr or 0.0))
            )
            self._lane_win_gross_inr[lane_key] = round(
                self._lane_win_gross_inr.get(lane_key, 0.0) + gross_win_val, 2
            )
        elif trade.net_pnl_inr < 0:
            self._lane_losses[lane_key] = self._lane_losses.get(lane_key, 0) + 1
            self._lane_loss_inr[lane_key] = round(
                self._lane_loss_inr.get(lane_key, 0.0) + abs(trade.net_pnl_inr), 2
            )
        self._symbol_trades_today[trade.symbol] = (
            self._symbol_trades_today.get(trade.symbol, 0) + 1
        )

        if trade.net_pnl_inr < 0:
            new_consec = self._lane_consec_losses.get(lane_key, 0) + 1
            self._lane_consec_losses[lane_key] = new_consec
            if profile.post_loss_cooldown_bars > 0:
                cd_min = max(1, profile.signal_timeframe_min) * profile.post_loss_cooldown_bars
                self._symbol_cooldown_until[trade.symbol] = trade.exit_ts + timedelta(
                    minutes=cd_min
                )
            if (
                profile.consec_loss_limit > 0
                and profile.consec_loss_cooldown_min > 0
                and new_consec >= profile.consec_loss_limit
            ):
                self._lane_pause_until[lane_key] = trade.exit_ts + timedelta(
                    minutes=profile.consec_loss_cooldown_min
                )
        elif trade.net_pnl_inr > cfg.MIN_WIN_RESET_INR and trade.net_r >= 0.20:
            self._lane_consec_losses[lane_key] = 0
            self._lane_pause_until.pop(lane_key, None)

    def lane_status(
        self,
        lane: m.Lane,
        profile: cfg.AssetProfile,
        now: Optional[datetime] = None,
        open_count: int = 0,
        *,
        is_holiday: bool = False,
    ) -> Dict[str, Any]:
        """Structured risk telemetry per lane for the dashboard & audit logs."""
        lk = lane.value
        pnl = self._lane_pnl.get(lk, 0.0)
        b_high = self._lane_booked_high.get(lk, 0.0)
        day_r = self._lane_day_r.get(lk, 0.0)
        consec = self._lane_consec_losses.get(lk, 0)
        closed_trades = self._lane_trades.get(lk, 0)
        wins_today = self._lane_wins.get(lk, 0)
        losses_today = self._lane_losses.get(lk, 0)
        win_total_inr = round(self._lane_win_inr.get(lk, 0.0), 2)
        loss_total_inr = round(self._lane_loss_inr.get(lk, 0.0), 2)
        charges_today_inr = round(self._lane_charges_inr.get(lk, 0.0), 2)
        win_gross_total_inr = round(self._lane_win_gross_inr.get(lk, 0.0), 2)
        fee_drag_pct = (
            round((charges_today_inr / win_gross_total_inr) * 100.0, 2)
            if win_gross_total_inr > 0
            else 0.0
        )
        avg_win_inr = round(win_total_inr / wins_today, 2) if wins_today > 0 else 0.0
        avg_loss_inr = (
            round(loss_total_inr / losses_today, 2) if losses_today > 0 else 0.0
        )
        payoff_ratio = (
            round(avg_win_inr / avg_loss_inr, 2)
            if (avg_win_inr > 0 and avg_loss_inr > 0)
            else None
        )
        giveback_inr = round(max(0.0, b_high - pnl), 2)
        max_dd_inr = round(self._lane_max_dd_inr.get(lk, 0.0), 2)
        max_dd_pct_of_cap = round(
            (max_dd_inr / max(1.0, float(profile.max_daily_loss_rs))) * 100.0, 2
        )
        acct_cap = float(cfg.ACCOUNT_CAPITAL_RS)
        max_dd_pct_of_equity = round(
            (max_dd_inr / max(1.0, acct_cap)) * 100.0, 2
        )
        recovery_factor = round(pnl / max_dd_inr, 2) if max_dd_inr > 0 else None
        win_rate_pct = (
            round((wins_today / closed_trades) * 100.0, 1) if closed_trades > 0 else 0.0
        )
        total_trades = closed_trades + max(0, int(open_count))
        manual_paused = self.is_lane_paused(lk)
        recovery_paused = self.is_recovery_lane_paused(lk)
        status_reason = ""
        if manual_paused:
            status_reason = "LANE_PAUSED"
        elif recovery_paused:
            status_reason = "RECOVERY_LANE_PAUSED"
        elif pnl <= -profile.max_daily_loss_rs:
            status_reason = "DAILY_LOSS"
        elif total_trades >= profile.max_daily_trades:
            status_reason = "MAX_DAILY_TRADES"

        cooldown_remaining_min = 0.0
        pause_until = self._lane_pause_until.get(lk)
        if pause_until is not None and now is not None and now < pause_until:
            cooldown_remaining_min = round(
                (pause_until - now).total_seconds() / 60.0, 1
            )
            if not status_reason:
                status_reason = "CONSEC_LOSS_PAUSE"

        if now is not None:
            e_start, e_end = clock.effective_entry_window(profile, now)
            hm_now = clock.hhmm(now)
            is_open = clock.is_exchange_market_open(
                profile.exchange, now, is_holiday=is_holiday
            )
            in_entry_window = is_open and (e_start <= hm_now <= e_end)
            market_closed = not is_open
        else:
            e_start, e_end = profile.entry_start_hhmm, profile.entry_end_hhmm
            in_entry_window = False
            market_closed = False

        loss_used = round(abs(min(0.0, pnl)), 2)
        loss_remaining = round(max(0.0, profile.max_daily_loss_rs - loss_used), 2)

        return {
            "lane": lk,
            "capital_rs": round(acct_cap, 2),
            "max_daily_loss_rs": round(profile.max_daily_loss_rs, 2),
            "daily_loss_used_rs": loss_used,
            "daily_loss_remaining_rs": loss_remaining,
            "day_pnl_inr": round(pnl, 2),
            "booked_high_inr": round(b_high, 2),
            "giveback_inr": giveback_inr,
            "profit_floor_inr": None,
            "day_r": round(day_r, 2),
            "trades_today": total_trades,
            "closed_today": closed_trades,
            "wins_today": wins_today,
            "losses_today": losses_today,
            "win_total_inr": win_total_inr,
            "loss_total_inr": loss_total_inr,
            "avg_win_inr": avg_win_inr,
            "avg_loss_inr": avg_loss_inr,
            "payoff_ratio": payoff_ratio,
            "charges_today_inr": charges_today_inr,
            "fee_drag_pct": fee_drag_pct,
            "max_dd_inr": max_dd_inr,
            "max_dd_pct_of_cap": max_dd_pct_of_cap,
            "max_dd_pct_of_equity": max_dd_pct_of_equity,
            "recovery_factor": recovery_factor,
            "win_rate_pct": win_rate_pct,
            "max_daily_trades": profile.max_daily_trades,
            "consec_losses": consec,
            "stepdown_active": False,
            "cooldown_remaining_min": cooldown_remaining_min,
            "entry_start_hhmm": e_start,
            "entry_end_hhmm": e_end,
            "entry_window": f"{e_start:04d}-{e_end:04d}",
            "in_entry_window": in_entry_window,
            "market_closed": market_closed,
            "lock_reason": status_reason,
            "manual_paused": manual_paused,
            "recovery_paused": recovery_paused,
            "exit_mode": "CLASSIC_3RUNG",
        }


    def _check_entry_gates(
        self,
        signal: m.Signal,
        profile: cfg.AssetProfile,
        lane_open: list[m.Position],
        open_positions: Dict[str, m.Position],
        day_pnl: float,
        total_day_pnl: float,
        max_acct_loss: float,
        now: datetime,
    ) -> Optional[m.RiskVerdict]:
        lane_key = signal.lane.value
        if self.is_lane_paused(lane_key):
            return m.RiskVerdict(False, 0, "LANE_PAUSED")
        if self.is_recovery_lane_paused(lane_key):
            return m.RiskVerdict(False, 0, "RECOVERY_LANE_PAUSED")
        if total_day_pnl <= -max_acct_loss:
            return m.RiskVerdict(False, 0, "ACCOUNT_DAILY_LOSS")
        if day_pnl <= -profile.max_daily_loss_rs:
            return m.RiskVerdict(False, 0, "DAILY_LOSS")
        pause_until = self._lane_pause_until.get(lane_key)
        if pause_until is not None and now < pause_until:
            return m.RiskVerdict(False, 0, "CONSEC_LOSS_PAUSE")
        return self._check_caps_and_slots(
            signal, profile, lane_open, open_positions, now
        )

    def _check_caps_and_slots(
        self,
        signal: m.Signal,
        profile: cfg.AssetProfile,
        lane_open: list[m.Position],
        open_positions: Dict[str, m.Position],
        now: datetime,
    ) -> Optional[m.RiskVerdict]:
        sym_cd = self._symbol_cooldown_until.get(signal.symbol)
        if sym_cd is not None and now < sym_cd:
            return m.RiskVerdict(False, 0, "COOLDOWN")
        lane_key = signal.lane.value
        if (
            self._lane_trades.get(lane_key, 0) + len(lane_open)
            >= profile.max_daily_trades
        ):
            return m.RiskVerdict(False, 0, "MAX_DAILY_TRADES")
        sym_open_cnt = sum(
            1 for p in open_positions.values() if p.symbol == signal.symbol
        )
        if (
            self._symbol_trades_today.get(signal.symbol, 0) + sym_open_cnt
            >= profile.max_trades_per_symbol_day
        ):
            return m.RiskVerdict(False, 0, "SYMBOL_DAILY_CAP")
        if len(lane_open) >= profile.max_concurrent:
            return m.RiskVerdict(False, 0, "SLOT_FULL")
        if any(p.symbol == signal.symbol for p in lane_open):
            return m.RiskVerdict(False, 0, "SYMBOL_ALREADY_OPEN")
        return None

    @staticmethod
    def _compute_open_risk(
        signal: m.Signal,
        open_positions: Dict[str, m.Position],
    ) -> tuple[float, float]:
        lane_open_risk = 0.0
        account_open_risk = 0.0
        for p in open_positions.values():
            stop_px = max(p.tick_size, p.current_opt_sl)
            costs = (
                p.entry_charges_inr
                + compute_order_charges(
                    p.contract.exchange, "SELL", p.total_units, stop_px
                )["total"]
            )
            at_risk = max(0.0, (p.entry_fill - stop_px) * p.total_units + costs)
            account_open_risk += at_risk
            if p.lane == signal.lane:
                lane_open_risk += at_risk
        return lane_open_risk, account_open_risk

    def _apply_lot_caps(
        self,
        lots: int,
        signal: m.Signal,
        profile: cfg.AssetProfile,
        open_positions: Dict[str, m.Position],
        total_day_pnl: float,
        base_risk_1lot: float,
    ) -> tuple[int, float, Optional[m.RiskVerdict]]:
        total_deployed = sum(
            p.entry_fill * p.total_units + p.entry_charges_inr
            for p in open_positions.values()
        )
        avail_cap = max(
            0.0, float(cfg.ACCOUNT_CAPITAL_RS) + min(0.0, total_day_pnl) - total_deployed
        )
        total_units = lots * signal.contract.lot_size
        est_rt_chg_lots = (
            compute_order_charges(
                profile.exchange, "BUY", total_units, signal.signal_ask
            )["total"]
            + compute_order_charges(
                profile.exchange, "SELL", total_units, signal.signal_ask
            )["total"]
        )
        worst_ask = signal.signal_ask + cfg.MAX_CHASE_TICKS * signal.contract.tick_size
        total_cost = worst_ask * total_units + est_rt_chg_lots
        if total_cost > avail_cap + 1e-6:
            return 0, est_rt_chg_lots, m.RiskVerdict(
                False,
                0,
                "INSUFFICIENT_CAPITAL",
                est_risk_rs=round(base_risk_1lot * lots, 2),
                est_charges_rs=round(est_rt_chg_lots, 2),
            )
        return lots, est_rt_chg_lots, None

    def evaluate(
        self,
        signal: m.Signal,
        profile: cfg.AssetProfile,
        open_positions: Dict[str, m.Position],
        now: datetime,
    ) -> m.RiskVerdict:
        """Gate G8: validates lane pause, account/lane daily loss, slots,
        fixed per-symbol sizing, and unrestricted shared capital pool.
        """
        self.reset_for_day(now.date())
        lane_key = signal.lane.value
        day_pnl = self._lane_pnl.get(lane_key, 0.0)
        total_day_pnl = sum(self._lane_pnl.values())
        max_acct_loss = self.effective_account_max_daily_loss_rs()
        lane_open = [p for p in open_positions.values() if p.lane == signal.lane]

        blocked = self._check_entry_gates(
            signal,
            profile,
            lane_open,
            open_positions,
            day_pnl,
            total_day_pnl,
            max_acct_loss,
            now,
        )
        if blocked is not None:
            return blocked

        lot_size = int(getattr(signal.contract, "lot_size", 0) or 0)
        if lot_size <= 0 or signal.opt_risk_pts <= 0 or signal.signal_ask <= 0:
            return m.RiskVerdict(False, 0, "INVALID_CONTRACT_SPEC")
        if signal.contract.expiry < clock.to_ist(now).date():
            return m.RiskVerdict(False, 0, "EXPIRED_CONTRACT")
        base_risk_1lot = signal.opt_risk_pts * lot_size
        fixed_lots = int(
            getattr(cfg, "FIXED_LOTS_BY_SYMBOL", {}).get(
                signal.symbol, profile.max_lots_cap
            )
        )
        target_lots = max(1, min(profile.max_lots_cap, fixed_lots))
        freeze_qty = int(getattr(signal.contract, "freeze_qty", 0) or 0)
        if freeze_qty > 0:
            max_freeze_lots = (
                freeze_qty
                if (profile.exchange == "MCX_FO" and freeze_qty < lot_size)
                else freeze_qty // max(1, lot_size)
            )
            if max_freeze_lots < 1:
                return m.RiskVerdict(False, 0, "FREEZE_QTY_EXCEEDED")
            target_lots = min(target_lots, max_freeze_lots)
        lots, est_rt_chg_total, cap_err = self._apply_lot_caps(
            target_lots,
            signal,
            profile,
            open_positions,
            total_day_pnl,
            base_risk_1lot,
        )
        if cap_err is not None:
            return cap_err

        lane_open_risk, account_open_risk = self._compute_open_risk(
            signal, open_positions
        )
        account_room = max_acct_loss + total_day_pnl - account_open_risk
        lane_room = profile.max_daily_loss_rs + day_pnl - lane_open_risk
        total_units = lots * lot_size
        est_total_risk = signal.opt_risk_pts * total_units + est_rt_chg_total
        if est_total_risk > account_room + 1e-6:
            return m.RiskVerdict(False, 0, "ACCOUNT_OPEN_RISK_ROOM")
        if est_total_risk > lane_room + 1e-6:
            return m.RiskVerdict(False, 0, "LANE_OPEN_RISK_ROOM")
        return m.RiskVerdict(
            approved=True,
            lots=lots,
            reason_code="APPROVED",
            est_risk_rs=round(est_total_risk, 2),
            est_charges_rs=round(est_rt_chg_total, 2),
        )


def restore_risk_manager(
    trades: Iterable[Dict[str, Any]],
    today_iso: str,
    *,
    prev_paused: Optional[Set[str]] = None,
    on_error: Optional[Callable[[Exception], None]] = None,
) -> Tuple[RiskManager, int]:
    """Shared deterministic RiskManager restoration from closed-trade records.

    Deduplicates by trade_id, restores prior realized PnL, and replays today's closed trades.
    """
    risk = RiskManager()
    for lk in prev_paused or ():
        risk.set_lane_paused(lk, True)
    replayed = 0
    prior_pnl = 0.0
    seen_trade_ids: Set[str] = set()
    for rec in trades:
        try:
            tid = str(rec.get("trade_id") or "").strip()
            if tid and tid in seen_trade_ids:
                continue
            if tid:
                seen_trade_ids.add(tid)
            exit_day = str(rec.get("exit_ts") or rec.get("entry_ts") or "")[:10]
            if len(exit_day) == 10 and exit_day < today_iso:
                prior_pnl += float(rec.get("net_pnl_inr", 0.0) or 0.0)
                continue
            if not str(rec.get("exit_ts", "")).startswith(today_iso):
                continue
            ct = m.ClosedTrade.from_record(rec)
            risk.record_closed_trade(ct, cfg.PROFILES[ct.profile_key])
            replayed += 1
        except Exception as exc:
            if on_error is not None:
                on_error(exc)
    risk.set_prior_realized_pnl(prior_pnl)
    return risk, replayed
