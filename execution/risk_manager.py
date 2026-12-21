"""Central lane, sector, daily loss, day profit lock, rolling R guard, freeze-qty, and
risk-distance sizing authority.
"""

from __future__ import annotations

from collections import deque
from datetime import date, datetime, timedelta
from typing import Any, Deque, Dict, Optional, Set

from core import clock
from core import config as cfg
from core import models as m
from core.pricing import compute_order_charges
from execution import exits


class RiskManager:
    """Pure risk authority — never touches network or mutates open positions."""

    def __init__(self) -> None:
        self._day: Optional[date] = None
        self._lane_pnl: Dict[str, float] = {}
        self._lane_booked_high: Dict[str, float] = {}
        self._lane_day_r: Dict[str, float] = {}
        self._lane_recent_r: Dict[str, Deque[float]] = {}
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
        return round(
            max(0.0, float(cfg.ACCOUNT_CAPITAL_RS) + self._prior_realized_pnl_inr), 2
        )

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
        self._lane_recent_r.clear()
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

        dq = self._lane_recent_r.setdefault(
            lane_key, deque(maxlen=cfg.ROLLING_LOSS_WINDOW)
        )
        dq.append(trade.net_r)

        if trade.net_pnl_inr < 0:
            c = self._lane_consec_losses.get(lane_key, 0) + 1
            self._lane_consec_losses[lane_key] = c
            if profile.consec_loss_limit > 0 and c >= profile.consec_loss_limit:
                if profile.consec_loss_cooldown_min >= 999:
                    self._lane_pause_until[lane_key] = trade.exit_ts.replace(
                        hour=23, minute=59, second=59
                    )
                else:
                    self._lane_pause_until[lane_key] = trade.exit_ts + timedelta(
                        minutes=profile.consec_loss_cooldown_min
                    )
            cd_bars = profile.post_loss_cooldown_bars
        else:
            if trade.net_pnl_inr > cfg.MIN_WIN_RESET_INR and trade.net_r >= 0.20:
                self._lane_consec_losses[lane_key] = 0
            cd_bars = profile.post_win_cooldown_bars

        # Rolling R-loss guard: apply a time-boxed cooldown & reset window (never
        # permanent deadlock; DAILY_LOSS is the hard kill switch)
        if (
            len(dq) >= cfg.ROLLING_LOSS_MIN_TRADES
            and sum(dq) <= -cfg.ROLLING_LOSS_MAX_R
        ):
            cooldown_min = (
                min(profile.consec_loss_cooldown_min, 30)
                if profile.consec_loss_cooldown_min < 999
                else 30
            )
            pause_end = trade.exit_ts + timedelta(minutes=cooldown_min)
            prev_pause = self._lane_pause_until.get(lane_key)
            if prev_pause is None or pause_end > prev_pause:
                self._lane_pause_until[lane_key] = pause_end
            dq.clear()

        self._symbol_cooldown_until[trade.symbol] = trade.exit_ts + timedelta(
            minutes=profile.signal_timeframe_min * cd_bars
        )

    def lane_status(
        self,
        lane: m.Lane,
        profile: cfg.AssetProfile,
        now: Optional[datetime] = None,
        open_count: int = 0,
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
        max_dd_pct_of_equity = round(
            (max_dd_inr / max(1.0, float(profile.capital_rs))) * 100.0, 2
        )
        recovery_factor = round(pnl / max_dd_inr, 2) if max_dd_inr > 0 else None
        win_rate_pct = (
            round((wins_today / closed_trades) * 100.0, 1) if closed_trades > 0 else 0.0
        )
        total_trades = closed_trades + max(0, int(open_count))
        manual_paused = self.is_lane_paused(lk)
        floor, lock_blocked, lock_reason = exits.evaluate_day_lock(
            day_realised=pnl,
            day_booked_high=b_high,
            start_rs=profile.day_lock_start_rs,
            keep_pct=profile.day_lock_keep_pct,
            halt_rs=profile.daily_profit_halt_rs,
        )
        stepdown = (day_r <= cfg.INTRADAY_R_STEPDOWN_THRESH) or (
            consec >= cfg.INTRADAY_CONSEC_LOSS_STEPDOWN
        )
        recovery_paused = self.is_recovery_lane_paused(lk)
        status_reason = ""
        if manual_paused:
            status_reason = "LANE_PAUSED"
        elif recovery_paused:
            status_reason = "RECOVERY_LANE_PAUSED"
        elif pnl <= -profile.max_daily_loss_rs:
            status_reason = "DAILY_LOSS"
        elif lock_blocked:
            status_reason = lock_reason
        elif total_trades >= profile.max_daily_trades:
            status_reason = "MAX_DAILY_TRADES"

        cooldown_remaining_min = 0.0
        pause_until = self._lane_pause_until.get(lk)
        if pause_until is not None and now is not None and now < pause_until:
            cooldown_remaining_min = round(
                (pause_until - now).total_seconds() / 60.0, 1
            )

        if now is not None:
            e_start, e_end = clock.effective_entry_window(profile, now)
            hm_now = clock.hhmm(now)
            is_weekend = now.weekday() >= 5
            in_entry_window = (not is_weekend) and (e_start <= hm_now <= e_end)
            market_closed = is_weekend or not (855 <= hm_now <= 2355)
        else:
            e_start, e_end = profile.entry_start_hhmm, profile.entry_end_hhmm
            in_entry_window = False
            market_closed = False

        loss_used = round(abs(min(0.0, pnl)), 2)
        loss_remaining = round(max(0.0, profile.max_daily_loss_rs - loss_used), 2)

        return {
            "lane": lk,
            "capital_rs": round(profile.capital_rs, 2),
            "max_daily_loss_rs": round(profile.max_daily_loss_rs, 2),
            "daily_loss_used_rs": loss_used,
            "daily_loss_remaining_rs": loss_remaining,
            "day_pnl_inr": round(pnl, 2),
            "booked_high_inr": round(b_high, 2),
            "giveback_inr": giveback_inr,
            "profit_floor_inr": floor,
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
            "stepdown_active": stepdown,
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

    @staticmethod
    def effective_lane_capital(profile: cfg.AssetProfile, now: datetime) -> float:
        """Time-aware dynamic capital ceiling within the shared account pool. Before NSE
        session end: NSE Stock Options get priority while MCX morning is soft-capped.
        After NSE session end: MCX Crude & NatGas unlock the full shared account pool.
        """
        hm = clock.hhmm(now)
        if hm < cfg.NSE_SESSION_END_HHMM:
            if profile.lane == "MCX_CRUDE":
                return min(profile.capital_rs, float(cfg.MCX_CRUDE_MORNING_CAP_RS))
            if profile.lane == "MCX_NATGAS":
                return min(profile.capital_rs, float(cfg.MCX_NATGAS_MORNING_CAP_RS))
        return min(profile.capital_rs, float(cfg.ACCOUNT_CAPITAL_RS))

    @staticmethod
    def _freeze_max_lots(contract: m.Contract) -> Optional[int]:
        """Returns maximum single-order lots permitted by exchange freeze_qty, or None
        if
        unconstrained.
        """
        fq = int(contract.freeze_qty or 0)
        if fq <= 0:
            return None
        return fq // max(1, contract.lot_size)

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
        _, profit_locked, lock_rsn = exits.evaluate_day_lock(
            day_realised=day_pnl,
            day_booked_high=self._lane_booked_high.get(lane_key, 0.0),
            start_rs=profile.day_lock_start_rs,
            keep_pct=profile.day_lock_keep_pct,
            halt_rs=profile.daily_profit_halt_rs,
        )
        if profit_locked:
            return m.RiskVerdict(False, 0, lock_rsn)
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
        sym_cd = self._symbol_cooldown_until.get(signal.symbol)
        if sym_cd is not None and now < sym_cd:
            return m.RiskVerdict(False, 0, "COOLDOWN")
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
            exit_slip = cfg.PROFILES[p.profile_key].exit_slip_ticks * p.tick_size
            stop_px = max(p.tick_size, p.current_opt_sl - exit_slip)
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
        lane_open: list[m.Position],
        open_positions: Dict[str, m.Position],
        day_pnl: float,
        total_day_pnl: float,
        est_rt_charges_1lot: float,
        base_risk_1lot: float,
        now: datetime,
    ) -> tuple[int, Optional[m.RiskVerdict]]:
        freeze_lots = self._freeze_max_lots(signal.contract)
        if freeze_lots is not None:
            if freeze_lots < 1:
                return 0, m.RiskVerdict(False, 0, "FREEZE_QTY_EXCEEDED")
            lots = min(lots, freeze_lots)

        lane_cap = self.effective_lane_capital(profile, now)
        lane_deployed = sum(
            p.entry_fill * p.total_units + p.entry_charges_inr for p in lane_open
        )
        total_deployed = sum(
            p.entry_fill * p.total_units + p.entry_charges_inr
            for p in open_positions.values()
        )
        lane_avail = max(0.0, lane_cap + min(0.0, day_pnl) - lane_deployed)
        acct_avail = max(
            0.0, self.rolling_capital_rs() + min(0.0, total_day_pnl) - total_deployed
        )
        avail_cap = min(lane_avail, acct_avail)

        worst_ask = (
            signal.signal_ask
            + (cfg.MAX_CHASE_TICKS + profile.entry_slip_ticks)
            * signal.contract.tick_size
        )
        cost_1lot = worst_ask * signal.contract.lot_size + est_rt_charges_1lot
        affordable_lots = int(avail_cap // max(1.0, cost_1lot))
        if affordable_lots < 1:
            return 0, m.RiskVerdict(
                False,
                0,
                "INSUFFICIENT_CAPITAL",
                est_risk_rs=round(base_risk_1lot, 2),
                est_charges_rs=round(est_rt_charges_1lot, 2),
            )
        return min(lots, affordable_lots), None

    def evaluate(
        self,
        signal: m.Signal,
        profile: cfg.AssetProfile,
        open_positions: Dict[str, m.Position],
        est_rt_charges_1lot: float,
        now: datetime,
    ) -> m.RiskVerdict:
        """Gate G8: validates lane pause, account/lane daily loss, day profit lock,
        cooldowns, slots, freeze_qty, sizing, and shared capital pool.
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

        lot_size = signal.contract.lot_size
        slip_pts = (
            profile.entry_slip_ticks + profile.exit_slip_ticks
        ) * signal.contract.tick_size
        base_risk_1lot = signal.opt_risk_pts * lot_size
        total_risk_1lot = (
            signal.opt_risk_pts + slip_pts
        ) * lot_size + est_rt_charges_1lot

        if base_risk_1lot < profile.min_trade_risk_rs:
            return m.RiskVerdict(
                False,
                0,
                "RISK_TOO_SMALL",
                est_risk_rs=base_risk_1lot,
                est_charges_rs=est_rt_charges_1lot,
            )
        if total_risk_1lot > profile.max_trade_risk_rs:
            return m.RiskVerdict(
                False,
                0,
                "RISK_TOO_WIDE",
                est_risk_rs=total_risk_1lot,
                est_charges_rs=est_rt_charges_1lot,
            )

        lane_open_risk, account_open_risk = self._compute_open_risk(
            signal, open_positions
        )
        account_room = max_acct_loss + total_day_pnl - account_open_risk
        lane_room = profile.max_daily_loss_rs + day_pnl - lane_open_risk
        if total_risk_1lot > account_room:
            return m.RiskVerdict(False, 0, "ACCOUNT_OPEN_RISK_ROOM")
        if total_risk_1lot > lane_room:
            return m.RiskVerdict(False, 0, "LANE_OPEN_RISK_ROOM")

        risk_budget = min(account_room, lane_room, profile.max_trade_risk_rs)
        fixed_rt_brokerage = (
            2.0 * float(cfg.BROKERAGE_PER_ORDER_RS) * (1.0 + float(cfg.GST_RATE))
        )
        var_chg_1lot = max(0.0, est_rt_charges_1lot - fixed_rt_brokerage)
        var_risk_per_lot = (signal.opt_risk_pts + slip_pts) * lot_size + var_chg_1lot
        raw_lots = (
            int(max(0.0, risk_budget - fixed_rt_brokerage) // max(1.0, var_risk_per_lot))
            if risk_budget >= total_risk_1lot
            else 0
        )
        day_r = self._lane_day_r.get(lane_key, 0.0)
        consec = self._lane_consec_losses.get(lane_key, 0)
        stepdown = (day_r <= cfg.INTRADAY_R_STEPDOWN_THRESH) or (
            consec >= cfg.INTRADAY_CONSEC_LOSS_STEPDOWN
        )
        eff_max_lots = (
            max(1, profile.max_lots_cap // 2) if stepdown else profile.max_lots_cap
        )
        lots, cap_err = self._apply_lot_caps(
            min(eff_max_lots, max(1, raw_lots)),
            signal,
            profile,
            lane_open,
            open_positions,
            day_pnl,
            total_day_pnl,
            est_rt_charges_1lot,
            base_risk_1lot,
            now,
        )
        if cap_err is not None:
            return cap_err

        while lots > 1:
            total_units = lots * lot_size
            est_rt_chg_try = (
                compute_order_charges(
                    profile.exchange, "BUY", total_units, signal.signal_ask
                )["total"]
                + compute_order_charges(
                    profile.exchange, "SELL", total_units, signal.signal_ask
                )["total"]
            )
            est_risk_try = (
                signal.opt_risk_pts + slip_pts
            ) * total_units + est_rt_chg_try
            if est_risk_try <= risk_budget + 1e-6:
                break
            lots -= 1

        total_units = lots * lot_size
        est_rt_chg_total = (
            compute_order_charges(
                profile.exchange, "BUY", total_units, signal.signal_ask
            )["total"]
            + compute_order_charges(
                profile.exchange, "SELL", total_units, signal.signal_ask
            )["total"]
        )
        est_total_risk = (
            signal.opt_risk_pts + slip_pts
        ) * total_units + est_rt_chg_total
        return m.RiskVerdict(
            approved=True,
            lots=lots,
            reason_code="APPROVED",
            est_risk_rs=round(est_total_risk, 2),
            est_charges_rs=round(est_rt_chg_total, 2),
        )
