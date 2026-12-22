"""Regression tests for the 18 Mistral audit fixes (Tiers 1-3)."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import date, datetime, timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from core import clock
from core import config as cfg
from core import models as m
from feed.market_data import IndicatorSnapshot, MarketDataStore
from daemon import ExpansionDaemon
from dashboard import paper_dashboard as dash
from execution.position_manager import PositionManager
from execution.risk_manager import RiskManager
from strategy.strategy_engine import StrategyEngine


def _make_contract(
    *,
    symbol: str = "CRUDEOIL",
    exchange: str = "MCX_FO",
    instrument_key: str = "MCX_FO|CRD_CE",
    trading_symbol: str = "CRUDEOIL26DEC6000CE",
    side: m.Side = m.Side.CE,
    strike: float = 6000.0,
    lot_size: int = 100,
    tick_size: float = 0.10,
    freeze_qty: int = 0,
) -> m.Contract:
    return m.Contract(
        symbol=symbol,
        exchange=exchange,
        instrument_key=instrument_key,
        trading_symbol=trading_symbol,
        side=side,
        strike=strike,
        expiry=date(2026, 12, 23),
        lot_size=lot_size,
        tick_size=tick_size,
        freeze_qty=freeze_qty,
    )


def _make_position(
    trade_id: str = "T1",
    *,
    lane: m.Lane = m.Lane.MCX_CRUDE,
    profile_key: str = "CRUDEOIL",
    symbol: str = "CRUDEOIL",
    entry_ts: datetime | None = None,
    entry_fill: float = 100.0,
    opt_risk_pts: float = 10.0,
    lots: int = 1,
    contract: m.Contract | None = None,
) -> m.Position:
    c = contract or _make_contract(symbol=symbol)
    ts = entry_ts or datetime(2026, 12, 16, 18, 0, tzinfo=clock.IST)
    return m.Position(
        trade_id=trade_id,
        lane=lane,
        profile_key=profile_key,
        symbol=symbol,
        contract=c,
        lots=lots,
        entry_ts=ts,
        entry_fill=entry_fill,
        initial_opt_sl=entry_fill - opt_risk_pts,
        current_opt_sl=entry_fill - opt_risk_pts,
        opt_risk_pts=opt_risk_pts,
        underlying_entry=6000.0,
        underlying_sl=5980.0,
        underlying_sl_active=True,
        state=m.PositionState.OPEN_ACTIVE,
        peak_bid=entry_fill,
        last_live_bid=entry_fill,
        entry_charges_inr=25.0,
        setup_reason="DONCHIAN_5M",
    )


class _StubResolver:
    def __init__(self, contract: m.Contract) -> None:
        self._c = contract

    def is_holiday(self, _d: date) -> bool:
        return False

    def is_in_fo_ban(self, _sym: str) -> bool:
        return False

    def is_in_earnings_blackout(self, _sym: str, _d: date) -> bool:
        return False

    def nearest_valid_expiry(self, _sym: str, _min_dte: int, _today: date) -> date:
        return self._c.expiry

    def resolve_strike_band(self, *_a, **_kw):
        return [self._c]


class TestMistralAuditFixes(unittest.TestCase):
    def test_fix01_pending_exit_still_updates_tick_state(self) -> None:
        """Fix #1: _manage_open_positions_on_tick calls positions.on_tick even when pending_exit_reason is set."""
        d = ExpansionDaemon.__new__(ExpansionDaemon)
        d.md = MarketDataStore()
        d._symbol_to_ukey = {"CRUDEOIL": "MCX_FO|CRDFUT"}
        d._subscribed_keys = {"MCX_FO|CRDFUT", "MCX_FO|CRD_CE"}
        with tempfile.TemporaryDirectory() as td:
            pm = PositionManager(Path(td))
            now = datetime(2026, 12, 16, 18, 10, tzinfo=clock.IST)
            pos = _make_position("T_PEND", entry_ts=now - timedelta(minutes=5))
            pos.pending_exit_reason = "EXIT_OPT_SL"
            pm.open_positions[pos.trade_id] = pos
            d.positions = pm
            exit_calls: list[tuple[str, str]] = []
            d._execute_exit = lambda tid, rsn, _now: exit_calls.append((tid, rsn))

            q = m.Quote(
                "MCX_FO|CRD_CE",
                now,
                ltp=92.0,
                bid=92.0,
                ask=92.5,
                bid_depth=(m.DepthLevel(92.0, 10, 1),),
            )
            d.md.quotes["MCX_FO|CRDFUT"] = m.Quote("MCX_FO|CRDFUT", now, 5990.0, 5989.0, 5991.0)
            d._manage_open_positions_on_tick(q, now)

            self.assertEqual(exit_calls, [("T_PEND", "EXIT_OPT_SL")])
            self.assertAlmostEqual(pos.last_live_bid, 92.0)
            self.assertGreater(len(pos.tick_trail), 0)

    def test_fix02_non_executable_bid_blocks_rung_and_ofi_progression(self) -> None:
        """Fix #2: executable_bid=0.0 must not advance rung, peak_bid, SL, or OFI shield."""
        with tempfile.TemporaryDirectory() as td:
            pm = PositionManager(Path(td))
            now = datetime(2026, 12, 16, 18, 10, tzinfo=clock.IST)
            pos = _make_position("T_NOEXEC", entry_ts=now - timedelta(minutes=2), entry_fill=100.0, opt_risk_pts=10.0)
            pm.open_positions[pos.trade_id] = pos

            # Prime 2-tick peak at 130.0 (+3R) with executable_bid=0.0 (no depth)
            rsn1 = pm.on_tick("T_NOEXEC", 130.0, 6030.0, now, executable_bid=0.0)
            rsn2 = pm.on_tick("T_NOEXEC", 130.0, 6030.0, now + timedelta(seconds=1), executable_bid=0.0)
            self.assertIsNone(rsn1)
            self.assertIsNone(rsn2)
            self.assertEqual(pos.active_rung, 0)
            self.assertAlmostEqual(pos.peak_bid, 100.0)
            self.assertAlmostEqual(pos.current_opt_sl, 90.0)
            self.assertFalse(pos.ofi_shield_armed)

    def test_fix03_tick_router_drops_stale_quote_before_md_on_tick(self) -> None:
        """Fix #3: Stale quotes are dropped before self.md.on_tick(quote) in _tick_router."""
        d = ExpansionDaemon.__new__(ExpansionDaemon)
        d._stop_event = asyncio.Event()
        d._state_lock = MagicMock()
        d._state_lock.__enter__ = lambda s: s
        d._state_lock.__exit__ = lambda s, *a: None
        d.tick_queue = asyncio.Queue()
        d.md = MagicMock()
        d.update_feed_pause_guard = MagicMock()

        now = clock.now_ist()
        stale_q = m.Quote("MCX_FO|CRDFUT", now - timedelta(seconds=cfg.MAX_FEED_AGE_SEC + 30), 6000.0, 5999.0, 6001.0)
        d.tick_queue.put_nowait(stale_q)

        async def _run_once() -> None:
            task = asyncio.create_task(d._tick_router())
            await asyncio.sleep(0.05)
            d._stop_event.set()
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        asyncio.run(_run_once())
        d.md.on_tick.assert_not_called()

    def test_fix04_prior_day_position_triggers_clock_eod_immediately(self) -> None:
        """Fix #4: check_clock_exit returns EXIT_EOD for prior-day positions even before eod_flatten_hhmm."""
        with tempfile.TemporaryDirectory() as td:
            pm = PositionManager(Path(td))
            yesterday = datetime(2026, 12, 15, 22, 0, tzinfo=clock.IST)
            pos = _make_position("T_OLD", entry_ts=yesterday)
            pm.open_positions[pos.trade_id] = pos
            morning_now = datetime(2026, 12, 16, 9, 15, tzinfo=clock.IST)
            self.assertEqual(pm.check_clock_exit("T_OLD", morning_now), "EXIT_EOD")

    def test_fix05_recovery_lane_pause_isolated_and_auto_released(self) -> None:
        """Fix #5: Recovery pause is distinct from manual pause and auto-releases after prior-day position closes."""
        rm = RiskManager()
        prof = cfg.PROFILES["CRUDEOIL"]
        now = datetime(2026, 12, 16, 10, 0, tzinfo=clock.IST)

        rm.set_recovery_lane_paused("MCX_CRUDE", True)
        self.assertTrue(rm.is_recovery_lane_paused("MCX_CRUDE"))
        self.assertFalse(rm.is_lane_paused("MCX_CRUDE"))
        st = rm.lane_status(m.Lane.MCX_CRUDE, prof, now=now, open_count=1)
        self.assertEqual(st["lock_reason"], "RECOVERY_LANE_PAUSED")
        self.assertTrue(st["recovery_paused"])
        self.assertFalse(st["manual_paused"])

        c = _make_contract()
        sig = m.Signal(
            signal_id="S1",
            lane=m.Lane.MCX_CRUDE,
            profile_key="CRUDEOIL",
            symbol="CRUDEOIL",
            side=m.Side.CE,
            bar_ts=now,
            underlying_price=6000.0,
            atr_value=15.0,
            setup_reason="DONCHIAN_5M",
            contract=c,
            signal_ask=100.0,
            delta_used=0.55,
            opt_risk_pts=10.0,
            underlying_sl=5980.0,
        )
        verdict = rm.evaluate(sig, prof, {}, 50.0, now)
        self.assertFalse(verdict.approved)
        self.assertEqual(verdict.reason_code, "RECOVERY_LANE_PAUSED")

        # Day rollover clears recovery pause
        rm.reset_for_day(date(2026, 12, 17))
        self.assertFalse(rm.is_recovery_lane_paused("MCX_CRUDE"))

        # Daemon _execute_exit auto-releases recovery pause when last prior-day position closes
        with tempfile.TemporaryDirectory() as td:
            d = ExpansionDaemon.__new__(ExpansionDaemon)
            d.md = MarketDataStore()
            d.positions = PositionManager(Path(td))
            d.risk = RiskManager()
            d.shadow = MagicMock()
            d._symbol_to_ukey = {"CRUDEOIL": "MCX_FO|CRDFUT"}
            d._last_5m_eval_bucket = {}
            d._dashboard_notify = None

            pos = _make_position("T_REC", entry_ts=datetime(2026, 12, 15, 22, 0, tzinfo=clock.IST))
            d.positions.open_positions[pos.trade_id] = pos
            d.risk.set_recovery_lane_paused("MCX_CRUDE", True)
            d.execution = MagicMock()
            d.execution.submit_paper_order.return_value = m.FillEvent(
                order_id="O1",
                client_tag="EXIT_EOD",
                lane=m.Lane.MCX_CRUDE,
                symbol="CRUDEOIL",
                contract=pos.contract,
                order_side=m.OrderSide.SELL,
                filled_lots=1,
                fill_price=98.0,
                charges_inr=20.0,
                fill_ts=now,
                is_exit=True,
                exit_reason="EXIT_EOD",
            )
            d._execute_exit("T_REC", "EXIT_EOD", now, force_mark=True)
            self.assertFalse(d.risk.is_recovery_lane_paused("MCX_CRUDE"))

    def test_fix06_recovered_corrupted_positions_skipped(self) -> None:
        """Fix #6: _load_open_positions skips records with invalid profile, lots, lot_size, entry_fill, opt_risk_pts, or tick_size."""
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            now_iso = datetime(2026, 12, 16, 18, 0, tzinfo=clock.IST).isoformat()
            good = {
                "trade_id": "GOOD1",
                "lane": "MCX_CRUDE",
                "profile_key": "CRUDEOIL",
                "symbol": "CRUDEOIL",
                "lots": 1,
                "entry_ts": now_iso,
                "entry_fill": 100.0,
                "initial_opt_sl": 90.0,
                "current_opt_sl": 90.0,
                "opt_risk_pts": 10.0,
                "contract": {
                    "symbol": "CRUDEOIL",
                    "exchange": "MCX_FO",
                    "instrument_key": "MCX_FO|CRD_CE",
                    "trading_symbol": "CRUDEOIL6000CE",
                    "side": "CE",
                    "strike": 6000.0,
                    "expiry": "2026-12-23",
                    "lot_size": 100,
                    "tick_size": 0.1,
                },
            }
            bad_risk = json.loads(json.dumps(good))
            bad_risk["trade_id"] = "BAD_RISK"
            bad_risk["opt_risk_pts"] = 0.0

            bad_prof = json.loads(json.dumps(good))
            bad_prof["trade_id"] = "BAD_PROF"
            bad_prof["profile_key"] = "NONEXISTENT"

            bad_lots = json.loads(json.dumps(good))
            bad_lots["trade_id"] = "BAD_LOTS"
            bad_lots["lots"] = 0

            (rdir / "open_positions.json").write_text(
                json.dumps(
                    {
                        "GOOD1": good,
                        "BAD_RISK": bad_risk,
                        "BAD_PROF": bad_prof,
                        "BAD_LOTS": bad_lots,
                    }
                ),
                encoding="utf-8",
            )
            pm = PositionManager(rdir)
            pm.load_open_positions()
            self.assertEqual(list(pm.open_positions.keys()), ["GOOD1"])

    def test_fix07_restore_risk_deduplicates_trade_id(self) -> None:
        """Fix #7: _restore_risk_from_trades_ledger ignores duplicate trade_id rows."""
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            prior_row = {
                "trade_id": "PRIOR_DUP",
                "lane": "MCX_CRUDE",
                "profile_key": "CRUDEOIL",
                "symbol": "CRUDEOIL",
                "exit_ts": "2026-12-15T18:00:00+05:30",
                "net_pnl_inr": 1500.0,
            }
            today_row = {
                "trade_id": "TODAY_DUP",
                "lane": "MCX_CRUDE",
                "profile_key": "CRUDEOIL",
                "symbol": "CRUDEOIL",
                "trading_symbol": "CRUDEOIL6000CE",
                "instrument_key": "MCX_FO|CRD_CE",
                "side": "CE",
                "lots": 1,
                "lot_size": 100,
                "entry_ts": "2026-12-16T18:00:00+05:30",
                "exit_ts": "2026-12-16T18:10:00+05:30",
                "entry_fill": 100.0,
                "exit_fill": 110.0,
                "gross_pnl_inr": 1000.0,
                "charges_inr": 50.0,
                "net_pnl_inr": 950.0,
                "net_r": 0.95,
                "exit_reason": "EXIT_RUNG1_LOCK",
                "exit_stage": "RUNG1",
                "setup_reason": "DONCHIAN_5M",
            }
            (rdir / "trades.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps(prior_row),
                        json.dumps(prior_row),
                        json.dumps(today_row),
                        json.dumps(today_row),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            d = ExpansionDaemon.__new__(ExpansionDaemon)
            d.risk = RiskManager()
            d.strategy = MagicMock()
            with patch.object(cfg, "REPORTS_DIR", rdir), patch.object(
                cfg, "ACCOUNT_CAPITAL_EPOCH_DATE", "2026-12-01"
            ):
                replayed = d._restore_risk_from_trades_ledger("2026-12-16")
            self.assertEqual(replayed, 1)
            self.assertAlmostEqual(d.risk._prior_realized_pnl_inr, 1500.0)
            self.assertAlmostEqual(d.risk._lane_pnl.get("MCX_CRUDE", 0.0), 950.0)

    def test_fix08_mcx_freeze_max_lots_always_divides_by_lot_size(self) -> None:
        """Fix #8: _freeze_max_lots always divides freeze_qty by lot_size for MCX_FO."""
        c_small = _make_contract(exchange="MCX_FO", lot_size=100, freeze_qty=50)
        self.assertEqual(RiskManager._freeze_max_lots(c_small), 0)
        c_exact = _make_contract(exchange="MCX_FO", lot_size=100, freeze_qty=200)
        self.assertEqual(RiskManager._freeze_max_lots(c_exact), 2)
        c_none = _make_contract(exchange="MCX_FO", lot_size=100, freeze_qty=0)
        self.assertIsNone(RiskManager._freeze_max_lots(c_none))

    def test_fix09_armed_donchian_uses_include_latest_false(self) -> None:
        """Fix #9: arm_from_closed_bar queries donchian_levels with include_latest=False."""
        with tempfile.TemporaryDirectory() as td:
            md = MarketDataStore()
            c = _make_contract()
            strat = StrategyEngine(md, _StubResolver(c), RiskManager(), reports_dir=Path(td))
            ukey = "MCX_FO|CRD_ARM"
            t_end = datetime(2026, 12, 16, 18, 55, tzinfo=clock.IST)
            bars = []
            for i in range(26):
                bt = t_end - timedelta(minutes=5 * (25 - i))
                px = 6000.0 + i * 0.5
                bars.append(m.Bar(ukey, 5, bt, px - 0.5, px + 1.0, px - 1.0, px, 1000))
            md.seed_bars(ukey, 5, bars)
            now = t_end + timedelta(minutes=5, seconds=1)
            md.quotes[ukey] = m.Quote(ukey, now, bars[-1].close, bars[-1].close, bars[-1].close)

            seen_kwargs: list[dict] = []
            orig_donchian = md.donchian_levels

            def _spy_donchian(*args, **kwargs):
                seen_kwargs.append(dict(kwargs))
                return orig_donchian(*args, **kwargs)

            with patch.object(cfg, "ARMED_INTRABAR_ENABLED", True), patch.object(
                md, "donchian_levels", side_effect=_spy_donchian
            ):
                strat.arm_from_closed_bar("CRUDEOIL", "CRUDEOIL", ukey, bars[-1], now, True, now)
            self.assertTrue(any(k.get("include_latest") is False for k in seen_kwargs))
            self.assertFalse(any(k.get("include_latest") is True for k in seen_kwargs))

    def test_fix10_and_fix11_bar_close_arming_gate_and_confirm_underlying_key(self) -> None:
        """Fix #10 & #11: arm_from_closed_bar only runs on NO_TRIGGER/disabled; confirm_signal_executed passes underlying_key."""
        d = ExpansionDaemon.__new__(ExpansionDaemon)
        d.md = MarketDataStore()
        d.feed = MagicMock(connected=True, last_tick_ts=datetime(2026, 12, 16, 18, 5, 1, tzinfo=clock.IST))
        d.feed_paused = False
        d.positions = MagicMock(open_positions={})
        d._underlying_map = {"MCX_FO|CRDFUT": ("CRUDEOIL", "CRUDEOIL")}
        d._symbol_to_futkey = {"CRUDEOIL": "MCX_FO|CRDFUT"}
        d._subscribe_bar_strikes = MagicMock()
        d.strategy = MagicMock()

        now = datetime(2026, 12, 16, 18, 5, 1, tzinfo=clock.IST)
        bar = m.Bar("MCX_FO|CRDFUT", 5, datetime(2026, 12, 16, 18, 0, tzinfo=clock.IST), 6000, 6010, 5995, 6008, 1000)

        with patch.object(cfg, "ARMED_INTRABAR_ENABLED", True):
            # Case A: FEED_STALE rejection must NOT arm
            d.strategy.evaluate_bar_close.return_value = (
                m.DecisionEvent(now, m.Lane.MCX_CRUDE, "CRUDEOIL", bar.ts, m.DecisionStatus.REJECTED_ELIGIBILITY, "FEED_STALE"),
                None,
                None,
            )
            d._handle_closed_underlying_bar(bar, now, [])
            d.strategy.arm_from_closed_bar.assert_not_called()

            # Case B: NO_TRIGGER SHOULD arm
            d.strategy.evaluate_bar_close.return_value = (
                m.DecisionEvent(now, m.Lane.MCX_CRUDE, "CRUDEOIL", bar.ts, m.DecisionStatus.NO_SIGNAL, "NO_TRIGGER"),
                None,
                None,
            )
            d._handle_closed_underlying_bar(bar, now, [])
            d.strategy.arm_from_closed_bar.assert_called_once()

            # Case C: Approved & filled signal calls confirm_signal_executed with underlying_key
            sig = MagicMock(signal_id="SIG_1")
            verdict = m.RiskVerdict(True, 1, "OK")
            d.strategy.evaluate_bar_close.return_value = (None, sig, verdict)
            d._execute_immediate_paper_entry = MagicMock(return_value=True)
            d._handle_closed_underlying_bar(bar, now, [])
            d.strategy.confirm_signal_executed.assert_called_once_with(
                "SIG_1", underlying_key="MCX_FO|CRDFUT"
            )

    def test_fix12_stale_ltt_blocks_intrabar_even_with_ticks_seen_ge_2(self) -> None:
        """Fix #12: Stale ltt_ms blocks Stage 2 trigger even when u_ms.ticks_seen >= 2 and last_trade_qty > 0."""
        with tempfile.TemporaryDirectory() as td:
            md = MarketDataStore()
            c = _make_contract(symbol="ICICIBANK", exchange="NSE_FO", instrument_key="NSE_FO|ICICI_CE", lot_size=700, tick_size=0.05)
            strat = StrategyEngine(md, _StubResolver(c), RiskManager(), reports_dir=Path(td))
            ukey = "NSE_EQ|ICICI_LTT"
            t_bar = datetime(2026, 12, 16, 10, 55, tzinfo=clock.IST)
            bars = []
            for i in range(26):
                bt = t_bar - timedelta(minutes=5 * (25 - i))
                px = 1380.0 + i * 0.20
                if i < 25:
                    bars.append(m.Bar(ukey, 5, bt, px - 0.5, px + 1.5, px - 1.5, px, 100_000))
                else:
                    bars.append(m.Bar(ukey, 5, bt, 1385.0, 1385.8, 1383.5, 1384.6, 95_000))
            md.seed_bars(ukey, 5, bars)
            t_close = t_bar + timedelta(minutes=5, seconds=1)
            md.quotes[ukey] = m.Quote(ukey, t_close, bars[-1].close, bars[-1].close, bars[-1].close)
            with patch.object(cfg, "ARMED_INTRABAR_ENABLED", True):
                armed = strat.arm_from_closed_bar("NSE_STOCK", "ICICIBANK", ukey, bars[-1], t_close, True, t_close)
                self.assertIsNotNone(armed)
                assert armed is not None

                # Feed 2 fresh ticks so u_ms.ticks_seen >= 2 and last_trade_qty > 0
                for sec in (5, 8):
                    ts = t_close + timedelta(seconds=sec)
                    md.on_tick(
                        m.Quote(
                            ukey,
                            ts,
                            1385.0,
                            1384.9,
                            1385.1,
                            ltq=500,
                            vtt=100_000 + sec * 500,
                            ltt_ms=int(ts.timestamp() * 1000),
                        )
                    )
                # Now send a breakout quote with STALE ltt_ms (20s old)
                t_stale = t_close + timedelta(seconds=30)
                q_stale = m.Quote(
                    ukey,
                    t_stale,
                    armed["trigger_px"] + 1.0,
                    armed["trigger_px"] + 0.9,
                    armed["trigger_px"] + 1.1,
                    ltq=500,
                    vtt=104_500,
                    ltt_ms=int((t_stale - timedelta(seconds=20)).timestamp() * 1000),
                )
                ev, sig, _ = strat.evaluate_armed_intrabar_trigger(
                    "NSE_STOCK", "ICICIBANK", ukey, q_stale, t_stale, True, t_stale, {}
                )
                self.assertIsNone(ev)
                self.assertIsNone(sig)

    def test_fix13_missing_underlying_quote_fails_closed(self) -> None:
        """Fix #13: evaluate_bar_close returns FEED_STALE when md.latest_quote(underlying_key) is None."""
        with tempfile.TemporaryDirectory() as td:
            md = MarketDataStore()
            c = _make_contract()
            strat = StrategyEngine(md, _StubResolver(c), RiskManager(), reports_dir=Path(td))
            ukey = "MCX_FO|NO_QUOTE"
            t_end = datetime(2026, 12, 16, 18, 5, tzinfo=clock.IST)
            bars = [
                m.Bar(ukey, 5, t_end - timedelta(minutes=5 * (25 - i)), 6000, 6010, 5995, 6005, 1000)
                for i in range(26)
            ]
            md.seed_bars(ukey, 5, bars)
            now = t_end + timedelta(seconds=1)
            ev, sig, _ = strat.evaluate_bar_close(
                "CRUDEOIL", "CRUDEOIL", ukey, bars[-1], now, True, now, {}
            )
            self.assertIsNotNone(ev)
            assert ev is not None
            self.assertEqual(ev.reason_code, "FEED_STALE")
            self.assertIsNone(sig)

    def test_fix14_zero_vwap_blocks_trend_detectors(self) -> None:
        """Fix #14: _detect_pdhl, _detect_donchian, and _detect_ema_pullback return None when vwap <= 0."""
        t = datetime(2026, 12, 16, 18, 5, tzinfo=clock.IST)
        prev = m.Bar("K", 5, t - timedelta(minutes=5), 99.0, 100.0, 98.0, 99.5, 1000)
        bar = m.Bar("K", 5, t, 100.0, 105.0, 99.8, 104.5, 2000)
        snap = IndicatorSnapshot(
            instrument_key="K",
            timeframe_min=5,
            ema_fast=102.0,
            ema_slow=100.0,
            adx14=30.0,
            atr14=2.0,
            vwap=0.0,
            pdh=101.0,
            pdl=95.0,
        )
        self.assertIsNone(StrategyEngine._detect_pdhl(bar, prev, snap))
        self.assertIsNone(StrategyEngine._detect_donchian(bar, snap, 101.0, 95.0))
        self.assertIsNone(StrategyEngine._detect_ema_pullback(bar, prev, snap))

    def test_fix15_all_eligible_setups_evaluated_when_first_fails_post_gate(self) -> None:
        """Fix #15: If PDHL_5M fails a post-setup gate, a second eligible setup on the same bar is tried."""
        with tempfile.TemporaryDirectory() as td:
            md = MarketDataStore()
            c = _make_contract()
            strat = StrategyEngine(md, _StubResolver(c), RiskManager(), reports_dir=Path(td))
            ukey = "MCX_FO|MULTI_SETUP"
            t_end = datetime(2026, 12, 16, 18, 5, tzinfo=clock.IST)
            bars = [
                m.Bar(ukey, 5, t_end - timedelta(minutes=5 * (25 - i)), 6000 + i, 6002 + i, 5999 + i, 6001 + i, 1000)
                for i in range(26)
            ]
            md.seed_bars(ukey, 5, bars)
            now = t_end + timedelta(seconds=1)
            md.quotes[ukey] = m.Quote(ukey, now, bars[-1].close, bars[-1].close, bars[-1].close)

            seen_setups: list[str] = []

            def _fake_post(_pk, _prof, lane, sym, _uk, _side, setup_reason, bar, _snap, now_dt, **_kw):
                seen_setups.append(setup_reason)
                if setup_reason == "PDHL_5M":
                    return m.DecisionEvent(now_dt, lane, sym, bar.ts, m.DecisionStatus.NO_SIGNAL, "FAKE_FIRST_REJECT")
                return None

            with patch.object(
                strat,
                "_detect_all_eligible_setups",
                return_value=([(m.Side.CE, "PDHL_5M"), (m.Side.CE, "DONCHIAN_5M")], False, None),
            ), patch.object(strat, "_check_post_setup_gates", side_effect=_fake_post), patch.object(
                strat, "_check_pre_entry_drift", return_value=(None, 0.5)
            ), patch.object(
                strat, "_finalize_entry", return_value=(None, MagicMock(setup_reason="DONCHIAN_5M"), m.RiskVerdict(True, 1, "OK"))
            ) as mock_fin:
                _ev, sig, verdict = strat.evaluate_bar_close(
                    "CRUDEOIL", "CRUDEOIL", ukey, bars[-1], now, True, now, {}
                )
            self.assertEqual(seen_setups, ["PDHL_5M", "DONCHIAN_5M"])
            self.assertIsNotNone(sig)
            self.assertIsNotNone(verdict)
            mock_fin.assert_called_once()

    def test_fix16_quant_brief_exposes_compatible_schema_aliases(self) -> None:
        """Fix #16: _build_quant_brief_insights returns both freeze/freeze_context and posture/posture_items."""
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            payload = dash._build_quant_brief_insights(rdir, "2026-12-16")
            self.assertIn("freeze", payload)
            self.assertIn("freeze_context", payload)
            self.assertEqual(payload["freeze"], payload["freeze_context"])
            self.assertIn("posture", payload)
            self.assertIn("posture_items", payload)
            self.assertEqual(payload["posture"], payload["posture_items"])

    def test_fix17_reload_params_rolls_back_tp_module_on_validation_error(self) -> None:
        """Fix #17: reload_params restores trading_params.__dict__ if validate_config fails."""
        orig_cap = cfg.tp.ACCOUNT_CAPITAL_RS
        orig_profiles = cfg.PROFILES

        def _corrupt_and_reload(mod):
            mod.ACCOUNT_CAPITAL_RS = -999.0
            return mod

        with patch("core.config.importlib.reload", side_effect=_corrupt_and_reload):
            with self.assertRaises(cfg.ConfigValidationError):
                cfg.reload_params()

        self.assertEqual(cfg.tp.ACCOUNT_CAPITAL_RS, orig_cap)
        self.assertIs(cfg.PROFILES, orig_profiles)

    def test_fix18_validate_config_rejects_setup_timeframe_mismatch(self) -> None:
        """Fix #18: validate_config rejects 15M setups on 5M profile and 5M setups on 15M profile."""
        bad_5m = dict(cfg.PROFILES)
        bad_5m["CRUDEOIL"] = replace(
            cfg.PROFILES["CRUDEOIL"],
            signal_timeframe_min=5,
            allowed_setups=("PDHL_15M",),
        )
        with self.assertRaises(cfg.ConfigValidationError):
            cfg.validate_config(profiles=bad_5m, execution_mode="PAPER", check_env_exists=False)

        bad_15m = dict(cfg.PROFILES)
        bad_15m["CRUDEOIL"] = replace(
            cfg.PROFILES["CRUDEOIL"],
            signal_timeframe_min=15,
            allowed_setups=("DONCHIAN_5M",),
        )
        with self.assertRaises(cfg.ConfigValidationError):
            cfg.validate_config(profiles=bad_15m, execution_mode="PAPER", check_env_exists=False)


if __name__ == "__main__":
    unittest.main()
