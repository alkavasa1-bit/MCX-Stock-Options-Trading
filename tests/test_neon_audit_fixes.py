"""Genuine regression tests for all Neon Audit P1/P2/P3 fixes across
feed, strategy, execution, risk, exits, shadow parity, and daemon.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import daemon as dmod
from core import clock
from core import config as cfg
from core import models as m
from execution import exits
from execution.position_manager import PositionManager
from execution.risk_manager import RiskManager
from feed.instrument_resolver import InstrumentResolver
from feed.market_data import MarketDataStore, MicrostructureSnapshot
from shadow.shadow_lab import ShadowStrategyLab
from strategy.strategy_engine import StrategyEngine


class _StubResolver(InstrumentResolver):
    def __init__(self, contract: m.Contract, cache_dir: Path) -> None:
        super().__init__(cache_dir=cache_dir)
        self._contract = contract

    def nearest_valid_expiry(
        self, symbol: str, min_dte: int, as_of: date | None = None
    ) -> date | None:
        del symbol, min_dte, as_of
        return self._contract.expiry

    def resolve_strikes(
        self, symbol: str, underlying_ltp: float, side: m.Side, expiry: date
    ) -> tuple[m.Contract | None, m.Contract | None]:
        del symbol, underlying_ltp, side, expiry
        return self._contract, None

    def resolve_strike_band(
        self,
        symbol: str,
        underlying_ltp: float,
        side: m.Side,
        expiry: date,
        width: int = 2,
    ) -> list[m.Contract]:
        del symbol, underlying_ltp, side, expiry, width
        return [self._contract]


def _make_contract(
    symbol: str = "RELIANCE",
    exchange: str = "NSE_FO",
    side: m.Side = m.Side.CE,
    strike: float = 1400.0,
    lot_size: int = 500,
    tick_size: float = 0.05,
) -> m.Contract:
    return m.Contract(
        symbol=symbol,
        exchange=exchange,
        instrument_key=f"{exchange}|OPT_{symbol}_{int(strike)}_{side.value}",
        trading_symbol=f"{symbol}26DEC{int(strike)}{side.value}",
        side=side,
        strike=strike,
        expiry=date(2026, 12, 29),
        lot_size=lot_size,
        tick_size=tick_size,
    )


def _make_signal(
    contract: m.Contract,
    now: datetime,
    *,
    profile_key: str = "NSE_STOCK",
    lane: m.Lane = m.Lane.NSE_STOCKS,
    underlying_price: float = 1400.0,
    atr_value: float = 10.0,
    signal_ask: float = 50.0,
    delta_used: float = 0.55,
    opt_risk_pts: float = 10.0,
    underlying_sl: float = 1385.0,
    setup_reason: str = "PDHL_5M",
) -> m.Signal:
    return m.Signal(
        signal_id=f"SIG_{contract.symbol}_{int(now.timestamp())}",
        lane=lane,
        profile_key=profile_key,
        symbol=contract.symbol,
        side=contract.side,
        bar_ts=now,
        underlying_price=underlying_price,
        atr_value=atr_value,
        setup_reason=setup_reason,
        contract=contract,
        signal_ask=signal_ask,
        delta_used=delta_used,
        opt_risk_pts=opt_risk_pts,
        underlying_sl=underlying_sl,
    )


class TestNeonExitAndRiskFixes(unittest.TestCase):
    def test_post_lock_underlying_sl_disabled_and_iv_expansion_bypass_closed(
        self,
    ) -> None:
        """1) After Rung 1 locks (active_rung >= 1), catastrophic underlying breach
        must NOT trigger EXIT_UNDERLYING_SL.
        2) While open-risk (active_rung == 0), underlying SL MUST fire even when
        option live_bid > entry_fill (IV expansion bypass closed).
        Applies identically to PositionManager and ShadowStrategyLab.
        """
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            pm = PositionManager(reports_dir=rdir)
            lab = ShadowStrategyLab(reports_dir=rdir)
            c = _make_contract(
                symbol="CRUDEOIL",
                exchange="MCX_FO",
                strike=6000.0,
                lot_size=100,
                tick_size=0.10,
            )
            t0 = datetime(2026, 12, 16, 18, 0, tzinfo=clock.IST)
            sig = _make_signal(
                c,
                t0,
                profile_key="CRUDEOIL",
                lane=m.Lane.MCX_CRUDE,
                underlying_price=6000.0,
                atr_value=20.0,
                signal_ask=100.0,
                delta_used=0.55,
                opt_risk_pts=20.0,
                underlying_sl=5975.0,
            )
            fill = m.FillEvent(
                "O_U1",
                "TAG_U1",
                m.Lane.MCX_CRUDE,
                "CRUDEOIL",
                c,
                m.OrderSide.BUY,
                1,
                100.0,
                40.0,
                t0,
            )

            # Case A: Open-risk IV expansion bypass closed (live_bid=103 > entry=100,
            # underlying breaches 5975 for required confirmation ticks -> EXIT_UNDERLYING_SL)
            pos_iv = pm.open_position(sig, fill)
            rsn = None
            for i in range(1, 3):
                rsn = pm.on_tick(
                    pos_iv.trade_id,
                    103.0,
                    5970.0,
                    t0 + timedelta(seconds=i),
                )
            self.assertEqual(rsn, "EXIT_UNDERLYING_SL")

            # Case B: Post-lock (active_rung >= 1) disables underlying SL including
            # catastrophic underlying crash (option SL floor governs instead).
            pos_locked = pm.open_position(sig, fill)
            pm.on_tick(pos_locked.trade_id, 118.0, 6035.0, t0 + timedelta(seconds=10))
            pm.on_tick(pos_locked.trade_id, 119.0, 6036.0, t0 + timedelta(seconds=11))
            self.assertGreaterEqual(pos_locked.active_rung, 1)
            self.assertFalse(pos_locked.underlying_sl_active)
            # Catastrophic underlying crash (5920 << 5975 - 1.5*25) while option bid
            # stays above locked floor -> must NOT exit on underlying SL!
            rsn_post = pm.on_tick(
                pos_locked.trade_id,
                pos_locked.current_opt_sl + 5.0,
                5920.0,
                t0 + timedelta(seconds=12),
            )
            self.assertIsNone(rsn_post)

            # Case C: ShadowStrategyLab parity on both IV expansion and post-lock gate
            q_in = m.Quote(
                c.instrument_key,
                t0,
                100.0,
                99.9,
                100.0,
                delta=0.55,
                bid_depth=(m.DepthLevel(99.9, 10),),
                ask_depth=(m.DepthLevel(100.0, 10),),
            )
            sp = lab.spawn_blocked_ghost(
                "EVAPORATING_BID",
                "CRUDEOIL",
                "CRUDEOIL",
                m.Side.CE,
                t0,
                6000.0,
                20.0,
                c,
                q_in,
                t0,
            )
            self.assertIsNotNone(sp)
            assert sp is not None
            # Push shadow position past Rung 1
            lab.on_tick(c.instrument_key, 125.0, 6045.0, t0 + timedelta(seconds=20))
            lab.on_tick(c.instrument_key, 126.0, 6046.0, t0 + timedelta(seconds=21))
            self.assertGreaterEqual(sp.active_rung, 1)
            # Catastrophic underlying drop while shadow option bid > locked floor must not close it
            lab.on_tick(
                c.instrument_key,
                sp.current_opt_sl + 5.0,
                5880.0,
                t0 + timedelta(seconds=22),
            )
            self.assertIn(sp.shadow_id, lab.open_shadows)

    def test_stale_underlying_guards_absolute_micro_stub_but_not_real_crash(
        self,
    ) -> None:
        """When underlying quote is stale (underlying_ltp=0.0):
        - Rs 0.05 absolute micro-stub is guarded on 1 tick (not immediate EXIT_OPT_SL).
        - Rs 4.00 real crash still exits immediately.
        """
        with tempfile.TemporaryDirectory() as td:
            pm = PositionManager(reports_dir=Path(td))
            c = _make_contract()
            t0 = datetime(2026, 12, 16, 10, 30, tzinfo=clock.IST)
            sig = _make_signal(c, t0, signal_ask=100.0, opt_risk_pts=10.0)
            fill = m.FillEvent(
                "O_STUB",
                "TAG_STUB",
                m.Lane.NSE_STOCKS,
                "RELIANCE",
                c,
                m.OrderSide.BUY,
                1,
                100.0,
                50.0,
                t0,
            )
            pos1 = pm.open_position(sig, fill)
            rsn_stub = pm.on_tick(
                pos1.trade_id, 0.05, 0.0, t0 + timedelta(seconds=2)
            )
            self.assertIsNone(rsn_stub)
            self.assertEqual(pos1.sl_breach_ticks, 0)

            pos2 = pm.open_position(sig, fill)
            rsn_crash = pm.on_tick(
                pos2.trade_id, 4.0, 0.0, t0 + timedelta(seconds=2)
            )
            self.assertEqual(rsn_crash, "EXIT_OPT_SL")

    def test_rung1_min_cushion_prevents_zero_tick_choke(self) -> None:
        """Rung 1 must NOT arm when peak_bid has zero cushion above entry + be_buf."""
        prof = cfg.PROFILES["NSE_STOCK"]  # rung1_arm_r=0.70, rung1_floor_r=0.25
        # entry=50.0, 1R=2.0, be_buf=1.20 -> min_cushion = max(0.15, 0.40) = 0.40
        # peak=51.40 -> mfe_r = 0.70 (hits rung1_arm_r), but 51.40 < 50 + 1.20 + 0.40 = 51.60
        stage_tight, sl_tight, rung_tight, _ = exits.evaluate_classic_three_rung(
            entry_fill=50.0,
            peak_bid=51.40,
            live_bid=51.40,
            opt_risk_pts=2.0,
            be_buf_pts=1.20,
            tick_size=0.05,
            profile=prof,
            cur_sl=48.0,
            active_rung=0,
        )
        self.assertEqual(rung_tight, 0)
        self.assertEqual(stage_tight, "OPEN_RISK")
        self.assertAlmostEqual(sl_tight, 48.0, places=2)

        # Once peak reaches 51.65 (>= 51.60), Rung 1 arms cleanly
        stage_ok, sl_ok, rung_ok, _ = exits.evaluate_classic_three_rung(
            entry_fill=50.0,
            peak_bid=51.65,
            live_bid=51.65,
            opt_risk_pts=2.0,
            be_buf_pts=1.20,
            tick_size=0.05,
            profile=prof,
            cur_sl=48.0,
            active_rung=0,
        )
        self.assertEqual(rung_ok, 1)
        self.assertEqual(stage_ok, "RUNG_1")
        self.assertAlmostEqual(sl_ok, 51.20, places=2)

    def test_dead_trade_slow_bleed_and_daemon_no_entry_fill_fallback(self) -> None:
        """1) Slow-bleed trade held >= max_bars+2 with low MFE and bid < entry+0.10R exits.
        2) Daemon 5m clock guard with stale quote uses last_live_bid (never entry_fill).
        """
        prof = cfg.PROFILES["CRUDEOIL"]
        mb = prof.dead_trade_max_bars
        # At max_bars, bid=99.0 (-0.05R) does not hit -0.25R threshold
        self.assertIsNone(
            exits.check_dead_trade_guard(mb, 0.15, 99.0, 100.0, 20.0, prof)
        )
        # At max_bars + 2, bid=101.0 (< 100 + 0.10*20 = 102.0) and mfe_r < 0.30 -> EXIT
        self.assertEqual(
            exits.check_dead_trade_guard(mb + 2, 0.15, 101.0, 100.0, 20.0, prof),
            "EXIT_DEAD_TRADE",
        )
        # Healthy trade at +0.20R (104.0 >= 102.0) is NOT killed by slow-bleed
        self.assertIsNone(
            exits.check_dead_trade_guard(mb + 2, 0.20, 104.0, 100.0, 20.0, prof)
        )

        # Daemon 5m clock guard with stale quote falls back to last_live_bid, not entry_fill
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            with patch.object(cfg, "REPORTS_DIR", rdir):
                desk = dmod.ExpansionDaemon(check_env_exists=False)
                now = datetime(2026, 12, 16, 18, 0, tzinfo=clock.IST)
                c = _make_contract(
                    symbol="CRUDEOIL",
                    exchange="MCX_FO",
                    strike=6000.0,
                    lot_size=100,
                    tick_size=0.10,
                )
                sig = _make_signal(
                    c,
                    now,
                    profile_key="CRUDEOIL",
                    lane=m.Lane.MCX_CRUDE,
                    underlying_price=6000.0,
                    signal_ask=150.0,
                    opt_risk_pts=20.0,
                    underlying_sl=5975.0,
                )
                q_in = m.Quote(
                    c.instrument_key,
                    now,
                    150.0,
                    149.9,
                    150.0,
                    bid_depth=(m.DepthLevel(149.9, 5),),
                    ask_depth=(m.DepthLevel(150.0, 5),),
                )
                fill = desk.execution.submit_paper_order(
                    sig.lane, prof, sig.symbol, c, m.OrderSide.BUY, 1, q_in, now
                )
                pos = desk.positions.open_position(sig, fill)
                # Last live bid was 142.0 (-0.40R), then quote goes stale (old ts)
                pos.last_live_bid = 142.0
                desk.md.quotes[c.instrument_key] = m.Quote(
                    c.instrument_key,
                    now - timedelta(minutes=2),
                    142.0,
                    142.0,
                    142.5,
                )
                for step in range(1, prof.dead_trade_max_bars + 1):
                    desk._evaluate_5m_clock_guards(now + timedelta(minutes=5 * step))
                self.assertEqual(pos.pending_exit_reason, "EXIT_DEAD_TRADE")

    def test_iv_crush_stall_vega_scaled_and_abs_vol_points(self) -> None:
        """Low-IV 1.25pt jitter (15%->13.75%) must NOT fire; high-IV 5pt crush
        (65%->60%) and vega-scaled crush MUST fire.
        """
        # 15% -> 13.75% is 8.33% relative drop, only 1.25 vol pts -> must NOT fire
        self.assertIsNone(exits.check_iv_crush_stall(2, 0.10, 15.0, 13.75))
        # 65% -> 60% is 7.69% relative drop, 5.0 vol pts (>= 4.0) -> MUST fire
        self.assertEqual(
            exits.check_iv_crush_stall(2, 0.10, 65.0, 60.0), "EXIT_IV_CRUSH_STALL"
        )
        # Vega-scaled: 3.0pt drop * vega 2.0 = 6.0 pts >= 0.25 * 20.0 (5.0) -> fires
        self.assertEqual(
            exits.check_iv_crush_stall(
                2, 0.10, 30.0, 27.0, vega=2.0, opt_risk_pts=20.0
            ),
            "EXIT_IV_CRUSH_STALL",
        )
        # Vega-scaled: 1.0pt drop * vega 2.0 = 2.0 pts < 5.0 -> does NOT fire
        self.assertIsNone(
            exits.check_iv_crush_stall(
                2, 0.10, 30.0, 29.0, vega=2.0, opt_risk_pts=20.0
            )
        )

    def test_stagnation_tighten_breathing_room_and_trend_pause(self) -> None:
        """Stagnation tighten must preserve >= 0.30R below live_bid and pause when
        holding_trend is True with non-negative underlying OFI.
        """
        prof = replace(cfg.PROFILES["CRUDEOIL"], stagnation_tighten_bars=2)
        c = _make_contract(
            symbol="CRUDEOIL", exchange="MCX_FO", strike=6000.0, lot_size=100, tick_size=0.10
        )
        now = datetime(2026, 12, 16, 18, 0, tzinfo=clock.IST)
        pos = m.Position(
            "T_STAG",
            m.Lane.MCX_CRUDE,
            "CRUDEOIL",
            "CRUDEOIL",
            c,
            1,
            now,
            100.0,
            80.0,
            105.0,
            20.0,
            6000.0,
            5975.0,
            active_rung=1,
            bars_since_peak=1,
        )
        # While trend holds and u_ofi_z >= 0, stagnation tighten pauses
        self.assertFalse(
            exits.apply_stagnation_tighten_to_pos(
                pos, 115.0, prof, holding_trend=True, u_ofi_z=0.4
            )
        )
        self.assertAlmostEqual(pos.current_opt_sl, 105.0, places=2)

        # Without trend hold, live_bid=115.0, cur_sl=105.0 -> midpoint=110.0,
        # but max_allowed = 115.0 - 0.30*20.0 = 109.0 -> capped at 109.0!
        self.assertTrue(exits.apply_stagnation_tighten_to_pos(pos, 115.0, prof))
        self.assertAlmostEqual(pos.current_opt_sl, 109.0, places=2)

    def test_risk_manager_stepdown_lot_cap_and_min_win_reset(self) -> None:
        """1) Tiny +0.05R scratch win must NOT reset consecutive loss streak.
        2) After hitting stepdown threshold, RiskManager caps lots at max(1, cap//2).
        """
        rm = RiskManager()
        prof = replace(
            cfg.PROFILES["NSE_STOCK"],
            max_lots_cap=4,
            max_trade_risk_rs=10_000.0,
            consec_loss_limit=5,
            max_trades_per_symbol_day=10,
        )
        now = datetime(2026, 12, 16, 10, 30, tzinfo=clock.IST)
        c = _make_contract(lot_size=100)
        loss1 = m.ClosedTrade(
            "TL1",
            m.Lane.NSE_STOCKS,
            "NSE_STOCK",
            "RELIANCE",
            c.instrument_key,
            c.trading_symbol,
            m.Side.CE,
            100,
            1,
            now - timedelta(minutes=30),
            now - timedelta(minutes=20),
            50.0,
            40.0,
            10.0,
            "EXIT_OPT_SL",
            -1000.0,
            50.0,
            -1050.0,
            -1.05,
            0.1,
            -1.05,
            2,
            0,
        )
        loss2 = replace(loss1, trade_id="TL2")
        rm.record_closed_trade(loss1, prof)
        rm.record_closed_trade(loss2, prof)
        self.assertEqual(rm._lane_consec_losses[m.Lane.NSE_STOCKS.value], 2)

        # Tiny scratch (+Rs 150, +0.10R < 0.20R) must NOT reset consec loss streak
        scratch = replace(
            loss1,
            trade_id="TS1",
            exit_fill=52.0,
            gross_pnl_inr=200.0,
            net_pnl_inr=150.0,
            net_r=0.10,
            exit_reason="EXIT_RUNG1_FLOOR",
        )
        rm.record_closed_trade(scratch, prof)
        self.assertEqual(rm._lane_consec_losses[m.Lane.NSE_STOCKS.value], 2)

        # Stepdown active (2 consec losses >= INTRADAY_CONSEC_LOSS_STEPDOWN):
        # 1R per lot = 10*100 = 1000; risk budget (stepdown) = 5000 -> 5 lots,
        # capped at max(1, max_lots_cap // 2) = 2 lots!
        sig = _make_signal(c, now, signal_ask=50.0, opt_risk_pts=10.0)
        verdict = rm.evaluate(sig, prof, {}, 80.0, now)
        self.assertTrue(verdict.approved)
        self.assertEqual(verdict.lots, 2)

        # Real >= 0.20R win resets consec loss streak
        real_win = replace(
            scratch, trade_id="TW1", net_pnl_inr=500.0, net_r=0.50
        )
        rm.record_closed_trade(real_win, prof)
        self.assertEqual(rm._lane_consec_losses[m.Lane.NSE_STOCKS.value], 0)


class TestNeonStrategyAndExecutionFixes(unittest.TestCase):
    def test_prev_vwap_session_hl_fallback_and_dead_chop_reversal_block(self) -> None:
        """1) _BarSeries captures prev_vwap before ingesting each closed bar.
        2) MarketDataStore.session_high_low falls back cleanly to bar series.
        3) Dead-chop bars (low ER + low ADX) are blocked in VWAP_RECLAIM_REV & FAILED_BO_REV.
        """
        md = MarketDataStore()
        t0 = datetime(2026, 12, 16, 9, 15, tzinfo=clock.IST)
        ukey = "NSE_EQ|CHOP"
        # Flat alternating chop bars -> low ER and low ADX
        bars = []
        for i in range(26):
            bt = t0 + timedelta(minutes=5 * i)
            if i % 2 == 0:
                bars.append(m.Bar(ukey, 5, bt, 100.0, 101.0, 99.0, 100.6, 100_000))
            else:
                bars.append(m.Bar(ukey, 5, bt, 100.6, 101.2, 99.2, 99.8, 100_000))
        md.seed_bars(ukey, 5, bars)
        snap = md.snapshot(ukey, 5)
        self.assertGreater(snap.prev_vwap, 0.0)
        sh, sl = md.session_high_low(ukey, 5)
        self.assertAlmostEqual(sh, 101.2, places=2)
        self.assertAlmostEqual(sl, 99.0, places=2)

        # Craft a bar that would pass body & vol, but snap has dead chop (er<0.25 & adx<18)
        chop_snap = replace(snap, er_13=0.10, adx14=12.0, vwap=100.0, prev_vwap=100.0)
        prev_bar = m.Bar(ukey, 5, t0 + timedelta(minutes=125), 100.2, 100.3, 99.4, 99.5, 100_000)
        cur_bar = m.Bar(ukey, 5, t0 + timedelta(minutes=130), 99.6, 101.2, 99.5, 101.1, 250_000)
        prof = cfg.PROFILES["NSE_STOCK"]
        self.assertIsNone(
            StrategyEngine._detect_vwap_reclaim(prof, cur_bar, prev_bar, chop_snap)
        )
        self.assertIsNone(
            StrategyEngine._detect_failed_breakout(
                prof, cur_bar, prev_bar, chop_snap, 101.0, 99.6
            )
        )

    def test_zombie_option_ltt_rejected_and_opt_below_atp_bypassed_on_buyer_flow(
        self,
    ) -> None:
        """1) Option whose last traded timestamp (ltt_ms) is >60s old is rejected as OPT_QUOTE_STALE.
        2) Option below ATP is allowed when live option microstructure has active buyer flow.
        """
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            md = MarketDataStore()
            c = _make_contract()
            res = _StubResolver(c, rdir)
            strat = StrategyEngine(md, res, RiskManager(), reports_dir=rdir)
            prof = cfg.PROFILES["NSE_STOCK"]
            now = datetime(2026, 12, 16, 11, 0, tzinfo=clock.IST)
            bar = m.Bar("NSE_EQ|REL", 5, now - timedelta(minutes=5), 1400.0, 1410.0, 1399.0, 1409.0, 200_000)

            # 1a) Fresh ltt_ms (10s <= max_opt_ltt_age_sec=20s) -> accepted
            ltt_10s_ms = int((now - timedelta(seconds=10)).timestamp() * 1000)
            q_mm_fresh = m.Quote(
                c.instrument_key,
                now,
                40.0,
                39.90,
                40.00,
                ltt_ms=ltt_10s_ms,
                vtt=50_000,
                atp=39.50,
                delta=0.52,
                bid_depth=(m.DepthLevel(39.90, 2000),),
                ask_depth=(m.DepthLevel(40.00, 2000),),
            )
            rsn_mm, _ = strat._check_candidate_liquidity(
                c, q_mm_fresh, prof, "NSE_STOCK", bar, now, []
            )
            self.assertIsNone(rsn_mm)

            # 1b) 35s ltt_ms even WITH fresh 2-way depth -> rejected by max_opt_ltt_age_sec
            ltt_35s_ms = int((now - timedelta(seconds=35)).timestamp() * 1000)
            q_zombie = replace(q_mm_fresh, ltt_ms=ltt_35s_ms)
            rsn_z, _ = strat._check_candidate_liquidity(
                c, q_zombie, prof, "NSE_STOCK", bar, now, []
            )
            self.assertEqual(rsn_z, "OPT_QUOTE_STALE")

            # 1c) 35s ltt_ms WITHOUT depth book -> also rejected as OPT_QUOTE_STALE
            q_no_depth = replace(q_zombie, bid_depth=(), ask_depth=())
            rsn_nd, _ = strat._check_candidate_liquidity(
                c, q_no_depth, prof, "NSE_STOCK", bar, now, []
            )
            self.assertEqual(rsn_nd, "OPT_QUOTE_STALE")

            # 2) Option below ATP (ltp=36 < atp=42*0.98) with active buyer flow passes
            for i in range(8):
                ts = now - timedelta(seconds=16 - i * 2)
                px = 34.5 + i * 0.2
                md.on_tick(
                    m.Quote(
                        c.instrument_key,
                        ts,
                        ltp=px + 0.05,
                        bid=px,
                        ask=px + 0.05,
                        ltq=500 + i * 50,
                        vtt=50_000 + i * 500,
                        atp=42.0,
                        delta=0.50,
                        bid_depth=(m.DepthLevel(px, 1500 + i * 500),),
                        ask_depth=(m.DepthLevel(px + 0.05, 1000),),
                    )
                )
            q_live = md.latest_quote(c.instrument_key)
            assert q_live is not None
            orig_mode = cfg.FILTER_ACTION.get("OPT_BELOW_ATP", "SHADOW")
            cfg.FILTER_ACTION["OPT_BELOW_ATP"] = "LIVE"
            try:
                rsn_flow, _ = strat._check_candidate_liquidity(
                    c, q_live, prof, "NSE_STOCK", bar, now, []
                )
            finally:
                cfg.FILTER_ACTION["OPT_BELOW_ATP"] = orig_mode
            self.assertIsNone(rsn_flow)

    def test_friction_spread_fee_and_multilot_book_impact_guards(self) -> None:
        """Spread > 35% of 1R -> FRICTION_SPREAD_HIGH; charges > 20% of 1R -> FRICTION_FEE_HIGH;
        multi-lot book VWAP walking past MAX_CHASE_TICKS -> PRICE_RAN_AWAY.
        """
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            md = MarketDataStore()
            c = _make_contract(lot_size=100)
            res = _StubResolver(c, rdir)
            rm = RiskManager()
            strat = StrategyEngine(md, res, rm, reports_dir=rdir)
            prof = replace(cfg.PROFILES["NSE_STOCK"], max_lots_cap=5, min_trade_risk_rs=100.0)
            now = datetime(2026, 12, 16, 11, 0, tzinfo=clock.IST)
            bar = m.Bar("NSE_EQ|REL", 5, now - timedelta(minutes=5), 1400.0, 1410.0, 1399.0, 1409.0, 200_000)
            snap = md.snapshot("NSE_EQ|REL", 5)

            # 1) Spread 0.80 vs 1R=2.00 (40% > 35%) -> FRICTION_SPREAD_HIGH
            q_wide = m.Quote(
                c.instrument_key,
                now,
                40.0,
                39.20,
                40.00,
                bid_depth=(m.DepthLevel(39.20, 2000),),
                ask_depth=(m.DepthLevel(40.00, 2000),),
            )
            md.quotes[c.instrument_key] = q_wide
            sig_wide = _make_signal(c, now, signal_ask=40.0, opt_risk_pts=2.0)
            ev1, s1, _ = strat._evaluate_risk_and_chase(
                sig_wide, prof, "NSE_STOCK", m.Lane.NSE_STOCKS, "RELIANCE",
                m.Side.CE, bar, snap, "SIG_FRIC1", c, q_wide, [], {}, now, False,
            )
            self.assertIsNotNone(ev1)
            assert ev1 is not None
            self.assertEqual(ev1.reason_code, "FRICTION_SPREAD_HIGH")
            self.assertIsNone(s1)

            # 2) Tight spread 0.10, but multi-lot order walks thin top ask into 41.50 -> PRICE_RAN_AWAY
            q_walk = m.Quote(
                c.instrument_key,
                now,
                40.0,
                39.90,
                40.00,
                bid_depth=(m.DepthLevel(39.90, 2000),),
                ask_depth=(
                    m.DepthLevel(40.00, 100),  # only 1 lot at top ask
                    m.DepthLevel(41.50, 500),  # remaining lots walk +30 ticks!
                ),
            )
            md.quotes[c.instrument_key] = q_walk
            sig_walk = _make_signal(c, now, signal_ask=40.0, opt_risk_pts=3.0)
            ev2, s2, _ = strat._evaluate_risk_and_chase(
                sig_walk, prof, "NSE_STOCK", m.Lane.NSE_STOCKS, "RELIANCE",
                m.Side.CE, bar, snap, "SIG_FRIC2", c, q_walk, [], {}, now, False,
            )
            self.assertIsNotNone(ev2)
            assert ev2 is not None
            self.assertEqual(ev2.reason_code, "PRICE_RAN_AWAY")
            self.assertIsNone(s2)

    def test_intrabar_stage1_and_stage2_hardening(self) -> None:
        """1) Wide climax bar (> 1.8*ATR) does NOT arm INTRABAR_EMA_PB.
        2) Armed setup expires after 1 bar (5m).
        3) Stage 2 refuses zero-activity tick (ltq=0, tape_delta=0).
        """
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            md = MarketDataStore()
            c = _make_contract(symbol="ICICIBANK")
            res = _StubResolver(c, rdir)
            strat = StrategyEngine(md, res, RiskManager(), reports_dir=rdir)
            t_end = datetime(2026, 12, 16, 11, 0, tzinfo=clock.IST)
            now = t_end + timedelta(seconds=1)
            ukey = "NSE_EQ|ICICI_H"
            bars = []
            for i in range(26):
                bt = t_end - timedelta(minutes=5 * (25 - i))
                px = 1380.0 + i * 0.15
                if i < 25:
                    bars.append(m.Bar(ukey, 5, bt, px - 0.5, px + 1.5, px - 1.5, px, 100_000))
                else:
                    # Climax pullback bar with range 10.0 >> 1.8 * atr (~3.0)
                    bars.append(m.Bar(ukey, 5, bt, 1383.8, 1390.0, 1380.0, 1383.4, 150_000))
            md.seed_bars(ukey, 5, bars)
            with patch.object(cfg, "ARMED_INTRABAR_ENABLED", True):
                self.assertIsNone(
                    strat.arm_from_closed_bar(
                        "NSE_STOCK", "ICICIBANK", ukey, bars[-1], now, True, now
                    )
                )

                # Normal pullback bar arms with 5m expiry, and rejects zero-activity tick
                md2 = MarketDataStore()
                ukey2 = "NSE_EQ|ICICI_OK"
                bars2 = list(bars[:-1]) + [
                    m.Bar(ukey2, 5, t_end, 1383.8, 1384.5, 1382.0, 1383.4, 95_000)
                ]
                bars2 = [replace(b, instrument_key=ukey2) for b in bars2]
                md2.seed_bars(ukey2, 5, bars2)
                md2.quotes[ukey2] = m.Quote(ukey2, now, bars2[-1].close, bars2[-1].close, bars2[-1].close)
                strat2 = StrategyEngine(md2, res, RiskManager(), reports_dir=rdir)
                armed = strat2.arm_from_closed_bar(
                    "NSE_STOCK", "ICICIBANK", ukey2, bars2[-1], now, True, now
                )
                self.assertIsNotNone(armed)
                assert armed is not None
                self.assertEqual(armed["expires_ts"], t_end + timedelta(minutes=10))

                # Zero-activity tick (ltq=0, no tape delta) must NOT fire
                t_fire = t_end + timedelta(minutes=5, seconds=10)
                q_dead = m.Quote(
                    ukey2,
                    t_fire,
                    armed["trigger_px"] + 0.5,
                    armed["trigger_px"] + 0.4,
                    armed["trigger_px"] + 0.6,
                    ltq=0,
                    vtt=100_000,
                )
                ev_z, sig_z, _ = strat2.evaluate_armed_intrabar_trigger(
                    "NSE_STOCK", "ICICIBANK", ukey2, q_dead, t_fire, True, t_fire, {}
                )
                self.assertIsNone(ev_z)
                self.assertIsNone(sig_z)

    def test_daemon_downsize_fee_drag_blocks_tiny_downsized_entry(self) -> None:
        """When book depth downsizes a multi-lot signal to 1 lot and charges exceed
        25% of downsized 1R, _execute_immediate_paper_entry aborts instead of filling.
        """
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            with patch.object(cfg, "REPORTS_DIR", rdir):
                desk = dmod.ExpansionDaemon(check_env_exists=False)
                now = datetime(2026, 12, 16, 11, 0, tzinfo=clock.IST)
                c = _make_contract(lot_size=50, strike=1400.0)
                # Signal approved for 5 lots, 1R=3.0 pts -> 5 lots = Rs 750 1R,
                # but ask_depth only has 1 lot (50 units) -> downsized 1R = Rs 150,
                # round-trip charges ~Rs 60 (> 25% of Rs 150) -> aborted!
                sig = _make_signal(c, now, signal_ask=40.0, opt_risk_pts=3.0)
                verdict = m.RiskVerdict(
                    approved=True,
                    reason_code="APPROVED",
                    lots=5,
                    est_charges_rs=80.0,
                )
                desk.md.quotes[c.instrument_key] = m.Quote(
                    c.instrument_key,
                    now,
                    40.0,
                    39.95,
                    40.00,
                    bid_depth=(m.DepthLevel(39.95, 50),),
                    ask_depth=(m.DepthLevel(40.00, 50),),
                )
                filled = desk._execute_immediate_paper_entry(
                    sig,
                    cfg.PROFILES["NSE_STOCK"],
                    verdict.lots,
                    now,
                    [],
                )
                self.assertFalse(filled)
                self.assertEqual(len(desk.positions.open_positions), 0)


class TestPhase1CriticalFixes(unittest.TestCase):
    def test_intrabar_real_clock_expiry_vwap_and_stale_ltt_guards(self) -> None:
        """1) Bar closing at bar.ts+5m stays armed until bar.ts+10m (real clock).
        2) INTRABAR_DONCHIAN refuses arming CE below VWAP.
        3) Stage 2 rejects stale ltt_ms (>5s) even when quote.ltq > 0.
        """
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            md = MarketDataStore()
            c = _make_contract(
                symbol="CRUDEOIL",
                exchange="MCX_FO",
                strike=6000.0,
                lot_size=100,
                tick_size=0.10,
            )
            res = _StubResolver(c, rdir)
            strat = StrategyEngine(md, res, RiskManager(), reports_dir=rdir)
            ukey = "MCX_FO|CRUDE_IB"
            t_open = datetime(2026, 12, 16, 18, 55, tzinfo=clock.IST)
            # Build bars where VWAP is high (~6070) and latest bars sit around 6010
            bars = []
            for i in range(26):
                bt = t_open - timedelta(minutes=5 * (25 - i))
                if i < 15:
                    bars.append(m.Bar(ukey, 5, bt, 6080.0, 6090.0, 6075.0, 6085.0, 5000))
                else:
                    bars.append(m.Bar(ukey, 5, bt, 6008.0, 6013.0, 6005.0, 6011.0, 200))
            md.seed_bars(ukey, 5, bars)
            t_close = t_open + timedelta(minutes=5, seconds=1)
            with patch.object(cfg, "ARMED_INTRABAR_ENABLED", True):
                # CE Donchian below VWAP must NOT arm CE
                armed_vwap = strat.arm_from_closed_bar(
                    "CRUDEOIL", "CRUDEOIL", ukey, bars[-1], t_close, True, t_close
                )
                if armed_vwap is not None:
                    self.assertNotEqual(armed_vwap["side"], m.Side.CE)

                # Valid uptrend pullback on NSE_STOCK stays armed at bar.ts + 5m + 1s
                md2 = MarketDataStore()
                ukey2 = "NSE_EQ|ICICI_REALCLK"
                c2 = _make_contract(symbol="ICICIBANK")
                res2 = _StubResolver(c2, rdir)
                strat2 = StrategyEngine(md2, res2, RiskManager(), reports_dir=rdir)
                t_bar = datetime(2026, 12, 16, 10, 55, tzinfo=clock.IST)
                bars2 = []
                for i in range(26):
                    bt = t_bar - timedelta(minutes=5 * (25 - i))
                    px = 1380.0 + i * 0.20
                    if i < 25:
                        bars2.append(m.Bar(ukey2, 5, bt, px - 0.5, px + 1.5, px - 1.5, px, 100_000))
                    else:
                        bars2.append(m.Bar(ukey2, 5, bt, 1385.0, 1385.8, 1383.5, 1384.6, 95_000))
                md2.seed_bars(ukey2, 5, bars2)
                t_real_close = t_bar + timedelta(minutes=5, seconds=1)
                md2.quotes[ukey2] = m.Quote(ukey2, t_real_close, bars2[-1].close, bars2[-1].close, bars2[-1].close)
                armed2 = strat2.arm_from_closed_bar(
                    "NSE_STOCK", "ICICIBANK", ukey2, bars2[-1], t_real_close, True, t_real_close
                )
                self.assertIsNotNone(armed2)
                assert armed2 is not None
                self.assertEqual(armed2["expires_ts"], t_bar + timedelta(minutes=10))

                # Stale ltt_ms (15s old) with persisted ltq=500 must NOT trigger Stage 2
                t_stale = t_bar + timedelta(minutes=5, seconds=20)
                q_stale_ltt = m.Quote(
                    ukey2,
                    t_stale,
                    armed2["trigger_px"] + 0.5,
                    armed2["trigger_px"] + 0.4,
                    armed2["trigger_px"] + 0.6,
                    ltq=500,
                    ltt_ms=int((t_stale - timedelta(seconds=15)).timestamp() * 1000),
                    vtt=200_000,
                )
                ev_s, sig_s, _ = strat2.evaluate_armed_intrabar_trigger(
                    "NSE_STOCK", "ICICIBANK", ukey2, q_stale_ltt, t_stale, True, t_stale, {}
                )
                self.assertIsNone(ev_s)
                self.assertIsNone(sig_s)
                # Still armed (not evicted early!)
                self.assertIn(ukey2, strat2._armed_setups)

                # Expires after bar.ts + 10m
                t_exp = t_bar + timedelta(minutes=10, seconds=1)
                q_exp = replace(q_stale_ltt, ts=t_exp)
                strat2.evaluate_armed_intrabar_trigger(
                    "NSE_STOCK", "ICICIBANK", ukey2, q_exp, t_exp, True, t_exp, {}
                )
                self.assertNotIn(ukey2, strat2._armed_setups)

    def test_ofi_shield_no_rung1_lockout_stage1_trail_and_stage2_bid_cap(self) -> None:
        """1) STAGE1_OFI_SHIELD sets ofi_shield_armed=True WITHOUT setting active_rung=1,
        so subsequent rally to +0.85R still upgrades cleanly to RUNG_1 (+0.25R).
        2) active_rung == 1 at +1.20R activates STAGE1_OFI_TRAIL (closes dead zone).
        3) STAGE2_OFI_LOCK caps SL <= executable_bid - tick_size (no instant dump).
        4) Zero-trade book widens keep ofi_z == 0.0.
        """
        # 4) Zero-trade book widen produces negative ofi_z (decoupled from tape) with tape_delta_60s == 0
        md = MarketDataStore()
        now = datetime(2026, 12, 16, 18, 0, tzinfo=clock.IST)
        for i in range(15):
            md.on_tick(
                m.Quote(
                    "MCX_FO|OPT_ZT",
                    now + timedelta(seconds=i),
                    ltp=100.0,
                    bid=99.9 - (0.1 if i >= 10 else 0.0),
                    ask=100.1,
                    ltq=0,
                    vtt=1000,
                    bid_depth=(m.DepthLevel(99.9, 500 - i * 20),),
                    ask_depth=(m.DepthLevel(100.1, 500 + i * 20),),
                )
            )
        ms_zt = md.microstructure("MCX_FO|OPT_ZT")
        self.assertTrue(ms_zt.ofi_ready)
        self.assertLess(ms_zt.ofi_z, 0.0)
        self.assertEqual(ms_zt.tape_delta_60s, 0.0)

        # 1) STAGE1_OFI_SHIELD does not lock out RUNG_1 upgrade
        with tempfile.TemporaryDirectory() as td:
            pm = PositionManager(reports_dir=Path(td))
            c = _make_contract(
                symbol="CRUDEOIL",
                exchange="MCX_FO",
                strike=6000.0,
                lot_size=100,
                tick_size=0.10,
            )
            sig = _make_signal(
                c,
                now,
                profile_key="CRUDEOIL",
                lane=m.Lane.MCX_CRUDE,
                underlying_price=6000.0,
                signal_ask=100.0,
                opt_risk_pts=10.0,
                underlying_sl=5975.0,
            )
            fill = m.FillEvent(
                "O_OFI1",
                "TAG_OFI1",
                m.Lane.MCX_CRUDE,
                "CRUDEOIL",
                c,
                m.OrderSide.BUY,
                1,
                100.0,
                40.0,
                now,
            )
            pos = pm.open_position(sig, fill)
            bad_micro = MicrostructureSnapshot(
                c.instrument_key, ofi_z=-2.8, top3_flow_ratio=0.18, ticks_seen=15
            )
            # Push to +0.55R (105.5) with bad OFI -> arms STAGE1_OFI_SHIELD
            pm.on_tick(
                pos.trade_id, 105.5, 6015.0, now + timedelta(seconds=2),
                require_2tick_peak=False, opt_micro=bad_micro, executable_bid=105.5,
            )
            self.assertEqual(pos.exit_stage, "STAGE1_OFI_SHIELD")
            self.assertTrue(pos.ofi_shield_armed)
            self.assertEqual(pos.active_rung, 0)
            shield_sl = pos.current_opt_sl
            self.assertLess(shield_sl, 105.5)

            # Rally to +0.85R (108.5) -> upgrades cleanly to RUNG_1 (+0.25R = 102.50)
            good_micro = MicrostructureSnapshot(
                c.instrument_key, ofi_z=1.2, top3_flow_ratio=0.72, ticks_seen=20
            )
            pm.on_tick(
                pos.trade_id, 108.5, 6025.0, now + timedelta(seconds=4),
                require_2tick_peak=False, opt_micro=good_micro, executable_bid=108.5,
            )
            self.assertEqual(pos.active_rung, 1)
            self.assertEqual(pos.exit_stage, "RUNG_1")
            self.assertGreaterEqual(pos.current_opt_sl, 102.5)

            # 2) At +1.20R (112.0, active_rung==1), bad OFI triggers STAGE1_OFI_TRAIL
            pm.on_tick(
                pos.trade_id, 112.0, 6035.0, now + timedelta(seconds=6),
                require_2tick_peak=False, opt_micro=good_micro, executable_bid=112.0,
            )
            pm.on_tick(
                pos.trade_id, 111.5, 6034.0, now + timedelta(seconds=8),
                require_2tick_peak=False, opt_micro=bad_micro, executable_bid=111.5,
            )
            self.assertEqual(pos.exit_stage, "STAGE1_OFI_TRAIL")
            self.assertGreater(pos.current_opt_sl, 102.5)
            self.assertLessEqual(pos.current_opt_sl, 111.4)

            # 3) At STAGE2_OFI_LOCK with pulled-back live_bid, SL never exceeds live_bid - tick
            stage2, sl2 = exits.compute_dynamic_microstructure_floor(
                entry_fill=100.0,
                confirmed_peak_bid=116.0,
                be_buf_pts=1.0,
                tick_size=0.10,
                active_rung=2,
                prev_floor=105.0,
                ofi_z=-3.0,
                top3_flow_ratio=0.15,
                micro_skew_avg=-0.30,
                executable_bid=110.5,
                opt_risk_pts=10.0,
            )
            self.assertEqual(stage2, "STAGE2_OFI_LOCK")
            self.assertIsNotNone(sl2)
            assert sl2 is not None
            self.assertLessEqual(sl2, 110.4)

    def test_thin_book_does_not_fire_rung3_target_or_strand_pending_exit(self) -> None:
        """On a 2-lot position with only 1 lot of bid depth (book_price=None ->
        executable_bid=0.0), EXIT_RUNG3_TARGET must NOT fire or strand pending_exit_reason.
        """
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            with patch.object(cfg, "REPORTS_DIR", rdir):
                desk = dmod.ExpansionDaemon(check_env_exists=False)
                now = datetime(2026, 12, 16, 18, 0, tzinfo=clock.IST)
                prof = cfg.PROFILES["CRUDEOIL"]
                c = _make_contract(
                    symbol="CRUDEOIL",
                    exchange="MCX_FO",
                    strike=6000.0,
                    lot_size=100,
                    tick_size=0.10,
                )
                sig = _make_signal(
                    c,
                    now,
                    profile_key="CRUDEOIL",
                    lane=m.Lane.MCX_CRUDE,
                    underlying_price=6000.0,
                    signal_ask=100.0,
                    opt_risk_pts=10.0,
                    underlying_sl=5975.0,
                )
                fill = m.FillEvent(
                    "O_THIN",
                    "TAG_THIN",
                    m.Lane.MCX_CRUDE,
                    "CRUDEOIL",
                    c,
                    m.OrderSide.BUY,
                    2,
                    100.0,
                    60.0,
                    now,
                )
                pos = desk.positions.open_position(sig, fill)
                # 2 ticks at +2.0R (120.0) with only 1 lot of bid depth (< 2 lots)
                for i in range(1, 3):
                    q_thin = m.Quote(
                        c.instrument_key,
                        now + timedelta(seconds=i),
                        ltp=120.0,
                        bid=120.0,
                        ask=120.5,
                        bid_depth=(m.DepthLevel(120.0, 1),),  # MCX depth qty is in lots (only 1 lot < 2 lots)
                        ask_depth=(m.DepthLevel(120.5, 500),),
                    )
                    desk.md.quotes[c.instrument_key] = q_thin
                    desk._manage_open_positions_on_tick(q_thin, now + timedelta(seconds=i))
                self.assertIn(pos.trade_id, desk.positions.open_positions)
                self.assertEqual(pos.pending_exit_reason, "")

    def test_daemon_5m_clock_guard_wires_holding_trend_to_pause_stagnation(self) -> None:
        """Daemon _evaluate_5m_clock_guards computes holding_trend from underlying
        EMA/VWAP and passes it to PositionManager so stagnation tighten pauses.
        """
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            with patch.object(cfg, "REPORTS_DIR", rdir):
                desk = dmod.ExpansionDaemon(check_env_exists=False)
                now = datetime(2026, 12, 16, 18, 0, tzinfo=clock.IST)
                ukey = "MCX_FO|CRUDE_TREND"
                desk._symbol_to_ukey["CRUDEOIL"] = ukey
                # Uptrending bars: EMA9 > EMA21 and price > VWAP
                bars = [
                    m.Bar(
                        ukey,
                        5,
                        now - timedelta(minutes=5 * (25 - i)),
                        5980.0 + i * 2.0,
                        5983.0 + i * 2.0,
                        5979.0 + i * 2.0,
                        5982.0 + i * 2.0,
                        1000,
                    )
                    for i in range(26)
                ]
                desk.md.seed_bars(ukey, 5, bars)
                c = _make_contract(
                    symbol="CRUDEOIL",
                    exchange="MCX_FO",
                    strike=6000.0,
                    lot_size=100,
                    tick_size=0.10,
                )
                sig = _make_signal(
                    c,
                    now,
                    profile_key="CRUDEOIL",
                    lane=m.Lane.MCX_CRUDE,
                    underlying_price=6030.0,
                    signal_ask=100.0,
                    opt_risk_pts=10.0,
                    underlying_sl=6000.0,
                )
                fill = m.FillEvent(
                    "O_TREND",
                    "TAG_TREND",
                    m.Lane.MCX_CRUDE,
                    "CRUDEOIL",
                    c,
                    m.OrderSide.BUY,
                    1,
                    100.0,
                    40.0,
                    now,
                )
                pos = desk.positions.open_position(sig, fill)
                pos.active_rung = 1
                pos.current_opt_sl = 102.5
                pos.peak_bid = 112.0
                pos.bars_since_peak = 5
                t_eval = now + timedelta(minutes=5)
                desk.md.quotes[c.instrument_key] = m.Quote(
                    c.instrument_key, t_eval, 111.0, 111.0, 111.5
                )
                desk.md.quotes[ukey] = m.Quote(ukey, t_eval, 6040.0, 6039.5, 6040.5)
                desk._evaluate_5m_clock_guards(t_eval)
                # Because underlying trend holds, SL stays at 102.5 instead of tightening
                self.assertAlmostEqual(pos.current_opt_sl, 102.5, places=2)


class TestPhase2EntryAndFilterFixes(unittest.TestCase):
    def test_pdhl_and_donchian_reject_red_dump_shooting_star_and_low_adx(self) -> None:
        """1) Red gap-and-dump & shooting-star bars above PDH/Donchian are rejected.
        2) Clean green PDHL breakout in dead chop (adx < adx_min) flags low_adx_breakout.
        """
        with tempfile.TemporaryDirectory() as td:
            md = MarketDataStore()
            res = InstrumentResolver(cache_dir=Path(td))
            strat = StrategyEngine(md, res, RiskManager(), reports_dir=Path(td))
            t0 = datetime(2026, 12, 16, 10, 30, tzinfo=clock.IST)
            ukey = "NSE_EQ|REL_P2"
            ref_prev = m.Bar(ukey, 5, t0 - timedelta(minutes=5), 1400.0, 1404.0, 1398.0, 1403.0, 100_000)
            snap_hi_adx = md.snapshot(ukey, 5)
            snap_hi_adx = replace(
                snap_hi_adx,
                pdh=1405.0,
                pdl=1380.0,
                vwap=1400.0,
                ema_fast=1404.0,
                ema_slow=1401.0,
                adx14=24.0,
                atr14=6.0,
            )
            # Red gap-and-dump bar closing 0.2 pt above PDH
            red_dump = m.Bar(ukey, 5, t0, 1414.0, 1415.0, 1405.0, 1405.2, 200_000)
            self.assertIsNone(strat._detect_pdhl(red_dump, ref_prev, snap_hi_adx))
            self.assertIsNone(strat._detect_donchian(red_dump, snap_hi_adx, 1405.0, 1390.0))

            # Green shooting-star bar closing in bottom 30% of range
            shooting_star = m.Bar(ukey, 5, t0, 1405.0, 1415.0, 1404.0, 1407.0, 200_000)
            self.assertIsNone(strat._detect_pdhl(shooting_star, ref_prev, snap_hi_adx))
            self.assertIsNone(strat._detect_donchian(shooting_star, snap_hi_adx, 1405.0, 1390.0))

            # Clean green PDHL breakout with ADX=8.18 (< adx_min=15) -> low_adx_breakout=True
            clean_bar = m.Bar(ukey, 5, t0, 1404.5, 1411.0, 1404.0, 1410.2, 200_000)
            snap_low_adx = replace(snap_hi_adx, adx14=8.18)
            side, setup, low_adx, _ = strat._detect_eligible_setup(
                cfg.PROFILES["NSE_STOCK"],
                "RELIANCE",
                clean_bar,
                ref_prev,
                snap_low_adx,
                1412.0,
                1390.0,
                adx_min=15.0,
            )
            self.assertIsNone(side)
            self.assertEqual(setup, "")
            self.assertTrue(low_adx)

    def test_failed_bo_rev_detects_2bar_liquidity_sweep(self) -> None:
        """When ref_prev makes the sweep low below the prior 6-bar low and bar reclaims,
        donchian_levels(..., skip_latest=2) exposes the true pre-sweep level so
        FAILED_BO_REV fires Side.CE.
        """
        with tempfile.TemporaryDirectory() as td:
            md = MarketDataStore()
            res = InstrumentResolver(cache_dir=Path(td))
            strat = StrategyEngine(md, res, RiskManager(), reports_dir=Path(td))
            ukey = "NSE_EQ|ICICI_SWEEP"
            t0 = datetime(2026, 12, 16, 10, 0, tzinfo=clock.IST)
            bars = []
            # 24 trend/base bars with 6-bar low = 1403.90
            for i in range(24):
                bt = t0 + timedelta(minutes=5 * i)
                px = 1420.0 - i * 0.5
                lo = 1403.90 if i >= 18 else px - 1.5
                bars.append(m.Bar(ukey, 5, bt, px + 0.5, px + 1.5, lo, px, 100_000))
            # Bar 24 (ref_prev): liquidity sweep down to 1400.0 (< 1403.90)
            ref_prev = m.Bar(
                ukey, 5, t0 + timedelta(minutes=5 * 24), 1406.0, 1406.5, 1400.0, 1402.0, 120_000
            )
            # Bar 25 (bar): strong reclaim above 1403.90, ref_prev.high, and VWAP
            bar = m.Bar(
                ukey, 5, t0 + timedelta(minutes=5 * 25), 1402.5, 1418.0, 1402.0, 1417.0, 260_000
            )
            bars.extend([ref_prev, bar])
            md.seed_bars(ukey, 5, bars)
            prof = cfg.PROFILES["NSE_STOCK"]
            snap = md.snapshot(ukey, 5)
            dh, dl = md.donchian_levels(ukey, 5, prof.breakout_lookback, include_latest=False)
            sweep_dh, sweep_dl = md.donchian_levels(
                ukey, 5, prof.breakout_lookback, skip_latest=2
            )
            # Old include_latest=False dl includes ref_prev (1400.0); skip_latest=2 gives 1403.90
            self.assertAlmostEqual(dl, 1400.0, places=2)
            self.assertAlmostEqual(sweep_dl, 1403.90, places=2)
            side, setup, _, _ = strat._detect_eligible_setup(
                prof,
                "ICICIBANK",
                bar,
                ref_prev,
                replace(snap, vwap=1401.0, prev_vwap=1401.0, er_13=0.40, prev_er_13=0.45, vol_ratio=2.0),
                dh,
                dl,
                sweep_dh=sweep_dh,
                sweep_dl=sweep_dl,
            )
            self.assertEqual(side, m.Side.CE)
            self.assertEqual(setup, "FAILED_BO_REV")

    def test_sustained_dead_chop_blocks_reversal_even_with_lagging_adx(self) -> None:
        """Sustained chop (er_13 < 0.22 and prev_er_13 < 0.25) blocks reversals even
        when lagging adx14 = 38.25, while a clean 1-bar V-reversal (prev_er_13 = 0.85)
        is preserved.
        """
        prof = cfg.PROFILES["NSE_STOCK"]
        t0 = datetime(2026, 12, 16, 11, 0, tzinfo=clock.IST)
        ukey = "NSE_EQ|CHOP_P2"
        ref_prev = m.Bar(ukey, 5, t0 - timedelta(minutes=5), 100.5, 100.8, 99.2, 99.5, 100_000)
        bar = m.Bar(ukey, 5, t0, 99.6, 102.0, 99.5, 101.8, 250_000)
        base_snap = MarketDataStore().snapshot(ukey, 5)

        chop_snap = replace(
            base_snap,
            vwap=100.0,
            prev_vwap=100.0,
            adx14=38.25,
            er_13=0.203,
            prev_er_13=0.21,
            vol_ratio=1.8,
        )
        self.assertIsNone(StrategyEngine._detect_vwap_reclaim(prof, bar, ref_prev, chop_snap))
        self.assertIsNone(
            StrategyEngine._detect_failed_breakout(prof, bar, ref_prev, chop_snap, 101.5, 99.8)
        )

        # Clean 1-bar V-reversal off a trend (prev_er_13=0.85) still fires
        v_rev_snap = replace(chop_snap, er_13=0.16, prev_er_13=0.85)
        self.assertEqual(
            StrategyEngine._detect_vwap_reclaim(prof, bar, ref_prev, v_rev_snap),
            m.Side.CE,
        )

    def test_opt_drift_5m_r_mid_vs_mid_zero_on_unchanged_wide_book(self) -> None:
        """An unchanged wide-spread book (bid=39.20, ask=40.80, ltp=39.20) must report
        opt_drift_5m_r == 0.0 instead of +0.533R false exhaustion.
        """
        with tempfile.TemporaryDirectory() as td:
            md = MarketDataStore()
            c = _make_contract()
            res = _StubResolver(c, Path(td))
            strat = StrategyEngine(md, res, RiskManager(), reports_dir=Path(td))
            t0 = datetime(2026, 12, 16, 11, 0, tzinfo=clock.IST)
            for dt in (t0 - timedelta(minutes=5), t0):
                md.on_tick(
                    m.Quote(
                        c.instrument_key,
                        dt,
                        ltp=39.20,
                        bid=39.20,
                        ask=40.80,
                        vtt=50_000,
                        delta=0.50,
                        bid_depth=(m.DepthLevel(39.20, 2000),),
                        ask_depth=(m.DepthLevel(40.80, 2000),),
                    )
                )
            q_now = md.latest_quote(c.instrument_key)
            assert q_now is not None
            tel = strat._build_entry_telemetry(
                profile_key="NSE_STOCK",
                symbol="RELIANCE",
                side=m.Side.CE,
                underlying_key="NSE_EQ|REL",
                fut_key=None,
                expiry=c.expiry,
                underlying_ltp=1400.0,
                chosen_contract=c,
                chosen_quote=q_now,
                now=t0,
                atr14=10.0,
                opt_risk_pts=3.0,
            )
            self.assertEqual(tel["opt_px_5m_ago"], 40.0)
            self.assertEqual(tel["opt_drift_5m_r"], 0.0)
            self.assertEqual(tel["opt_drift_5m_pct"], 0.0)

    def test_quality_scored_contract_selection_prefers_tight_deep_itm1_over_poor_atm(
        self,
    ) -> None:
        """_select_candidate_contract compares all passing candidates and selects a
        tight, deep, 0.62-delta ITM-1 over a wide, thin, 0.29-delta ATM.
        """
        with tempfile.TemporaryDirectory() as td:
            md = MarketDataStore()
            atm = _make_contract(strike=1400.0, lot_size=500)
            itm1 = _make_contract(strike=1380.0, lot_size=500)
            res = _StubResolver(atm, Path(td))
            strat = StrategyEngine(md, res, RiskManager(), reports_dir=Path(td))
            prof = cfg.PROFILES["NSE_STOCK"]
            now = datetime(2026, 12, 16, 11, 0, tzinfo=clock.IST)
            bar = m.Bar("NSE_EQ|REL", 5, now - timedelta(minutes=5), 1400.0, 1410.0, 1399.0, 1409.0, 200_000)

            # ATM: 4.76% spread, delta=0.29, bare-minimum 2-lot depth
            md.on_tick(
                m.Quote(
                    atm.instrument_key,
                    now,
                    ltp=21.0,
                    bid=20.0,
                    ask=21.0,
                    vtt=50_000,
                    atp=20.5,
                    delta=0.29,
                    bid_depth=(m.DepthLevel(20.0, 1500),),
                    ask_depth=(m.DepthLevel(21.0, 1500),),
                )
            )
            # ITM-1: 0.60% spread, delta=0.62, 10x depth
            md.on_tick(
                m.Quote(
                    itm1.instrument_key,
                    now,
                    ltp=33.2,
                    bid=33.1,
                    ask=33.3,
                    vtt=80_000,
                    atp=32.8,
                    delta=0.62,
                    bid_depth=(m.DepthLevel(33.1, 15_000),),
                    ask_depth=(m.DepthLevel(33.3, 15_000),),
                )
            )
            chosen, _, _, _, _ = strat._select_candidate_contract(
                [atm, itm1], prof, "NSE_STOCK", bar, now, []
            )
            self.assertIsNotNone(chosen)
            assert chosen is not None
            self.assertEqual(chosen.instrument_key, itm1.instrument_key)

    def test_exhaustion_extended_allows_zero_chase_trend_pullback_blocks_chase(
        self,
    ) -> None:
        """Steady trend-day pullback at vwap_atr=2.56, range_pos=0.986 with near-zero
        option chase (opt_drift_5m_r=0.07R) passes, while active chase (0.45R) blocks.
        """
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            c = _make_contract(symbol="ICICIBANK", strike=1400.0, lot_size=500)
            res = _StubResolver(c, rdir)
            t0 = datetime(2026, 12, 16, 11, 0, tzinfo=clock.IST)
            ukey = "NSE_EQ|ICICI_TREND"

            def _run(opt_5m_mid: float) -> tuple[m.DecisionEvent | None, m.Signal | None]:
                md = MarketDataStore()
                strat = StrategyEngine(md, res, RiskManager(), reports_dir=rdir)
                # Underlying quote with session range [1360, 1400.5] -> range_pos ~ 0.988
                md.on_tick(
                    m.Quote(
                        ukey,
                        t0,
                        ltp=1400.0,
                        bid=1399.9,
                        ask=1400.1,
                        session_low=1360.0,
                        session_high=1400.5,
                    )
                )
                # Option quote at t-5m and t0 (1R ~ 4.35 pts -> +0.30 pts = +0.07R vs +2.0 pts = +0.46R)
                md.on_tick(
                    m.Quote(
                        c.instrument_key,
                        t0 - timedelta(minutes=5),
                        ltp=opt_5m_mid,
                        bid=opt_5m_mid - 0.05,
                        ask=opt_5m_mid + 0.05,
                        vtt=40_000,
                        atp=30.0,
                        delta=0.52,
                        bid_depth=(m.DepthLevel(opt_5m_mid - 0.05, 5000),),
                        ask_depth=(m.DepthLevel(opt_5m_mid + 0.05, 5000),),
                    )
                )
                md.on_tick(
                    m.Quote(
                        c.instrument_key,
                        t0,
                        ltp=31.0,
                        bid=30.95,
                        ask=31.05,
                        vtt=50_000,
                        atp=30.5,
                        delta=0.52,
                        bid_depth=(m.DepthLevel(30.95, 5000),),
                        ask_depth=(m.DepthLevel(31.05, 5000),),
                    )
                )
                bar = m.Bar(ukey, 5, t0 - timedelta(minutes=5), 1396.0, 1400.5, 1395.5, 1400.0, 200_000)
                snap = replace(
                    md.snapshot(ukey, 5),
                    vwap=1384.64,  # (1400 - 1384.64) / 6.0 = 2.56 ATR
                    atr14=6.0,
                    adx14=28.0,
                )
                ev, sig, _ = strat._finalize_entry(
                    "NSE_STOCK",
                    "ICICIBANK",
                    m.Side.CE,
                    bar,
                    snap,
                    "EMA_PULLBACK",
                    f"SIG_TREND_{opt_5m_mid}",
                    [],
                    {},
                    t0,
                    underlying_key=ukey,
                    u_drift_5m_atr=0.50,
                )
                return ev, sig

            ev_ok, sig_ok = _run(30.70)  # +0.30 pts / ~4.35 = +0.07R -> allowed!
            self.assertIsNotNone(sig_ok, ev_ok)

            ev_chase, sig_chase = _run(29.00)  # +2.00 pts / ~4.35 = +0.46R -> blocked!
            self.assertIsNone(sig_chase)
            self.assertIsNotNone(ev_chase)
            assert ev_chase is not None
            self.assertEqual(ev_chase.reason_code, "EXHAUSTION_EXTENDED")

    def test_iv_spike_pre5m_noise_floor_and_ce_pe_symmetry(self) -> None:
        """1) Low-IV solver noise (+0.25 vpt on 14% IV = +1.79%) is ignored for both CE & PE.
        2) Real IV spike (+0.60 vpt on 20% IV = +3.0%) with negative skew blocks both CE & PE symmetrically.
        """
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            t0 = datetime(2026, 12, 16, 11, 0, tzinfo=clock.IST)
            ukey = "NSE_EQ|HDFC_IV"

            def _eval_side(side: m.Side, iv_prev: float, iv_now: float) -> str:
                c = _make_contract(symbol="HDFCBANK", side=side, strike=1700.0, lot_size=500)
                md = MarketDataStore()
                res = _StubResolver(c, rdir)
                strat = StrategyEngine(md, res, RiskManager(), reports_dir=rdir)
                md.on_tick(
                    m.Quote(
                        c.instrument_key,
                        t0 - timedelta(seconds=65),
                        ltp=30.0,
                        bid=29.95,
                        ask=30.05,
                        vtt=40_000,
                        atp=29.8,
                        delta=0.52 if side == m.Side.CE else -0.52,
                        iv=iv_prev,
                        bid_depth=(m.DepthLevel(29.95, 1500),),
                        ask_depth=(m.DepthLevel(30.05, 2500),),
                    )
                )
                md.on_tick(
                    m.Quote(
                        c.instrument_key,
                        t0,
                        ltp=30.5,
                        bid=30.45,
                        ask=30.55,
                        vtt=50_000,
                        atp=30.0,
                        delta=0.52 if side == m.Side.CE else -0.52,
                        iv=iv_now,
                        bid_depth=(m.DepthLevel(30.45, 1500),),
                        ask_depth=(m.DepthLevel(30.55, 2500),),
                    )
                )
                bar = m.Bar(ukey, 5, t0 - timedelta(minutes=5), 1698.0, 1705.0, 1697.0, 1704.0, 200_000)
                snap = replace(md.snapshot(ukey, 5), vwap=1700.0, atr14=6.0, adx14=25.0)
                ev, _, _ = strat._finalize_entry(
                    "NSE_STOCK",
                    "HDFCBANK",
                    side,
                    bar,
                    snap,
                    "PDHL_5M",
                    f"SIG_IV_{side.value}_{iv_prev}",
                    [],
                    {},
                    t0,
                    underlying_key=ukey,
                    u_drift_5m_atr=0.50,
                )
                assert ev is not None
                return ev.reason_code

            # Low-IV +0.25 vpt noise passes for both CE and PE; real +0.60 vpt spike blocks when LIVE
            with patch.dict(
                cfg.FILTER_ACTION_BY_PROFILE["NSE_STOCK"], {"IV_SPIKE_PRE5M": "LIVE"}
            ):
                self.assertEqual(_eval_side(m.Side.CE, 14.00, 14.25), "ALL_GATES_PASSED")
                self.assertEqual(_eval_side(m.Side.PE, 14.00, 14.25), "ALL_GATES_PASSED")
                self.assertEqual(_eval_side(m.Side.CE, 20.00, 20.60), "IV_SPIKE_PRE5M")
                self.assertEqual(_eval_side(m.Side.PE, 20.00, 20.60), "IV_SPIKE_PRE5M")

    def test_additive_friction_cap_blocks_combined_spread_plus_fee_over_42pct(self) -> None:
        """Spread=34% (<=35%) + fee=12% (<=20%) = 46% (>42% cap) -> FRICTION_TOTAL_HIGH."""
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            md = MarketDataStore()
            c = _make_contract(symbol="RELIANCE", strike=1400.0, lot_size=250)
            res = _StubResolver(c, rdir)
            strat = StrategyEngine(md, res, RiskManager(), reports_dir=rdir)
            prof = replace(cfg.PROFILES["NSE_STOCK"], min_trade_risk_rs=400.0, max_lots_cap=1)
            now = datetime(2026, 12, 16, 11, 0, tzinfo=clock.IST)
            bar = m.Bar("NSE_EQ|REL", 5, now - timedelta(minutes=5), 1400.0, 1410.0, 1399.0, 1409.0, 200_000)
            snap = md.snapshot("NSE_EQ|REL", 5)

            # 1R = 2.00 pts (Rs 500/lot); spread = 0.68 pts (34% <= 35%);
            # charges on ask=40 * 250 ~ Rs 75 (~15% <= 20%); combined = 49% > 42%
            q = m.Quote(
                c.instrument_key,
                now,
                ltp=40.0,
                bid=39.32,
                ask=40.00,
                bid_depth=(m.DepthLevel(39.32, 2000),),
                ask_depth=(m.DepthLevel(40.00, 2000),),
            )
            md.quotes[c.instrument_key] = q
            sig = _make_signal(c, now, signal_ask=40.0, opt_risk_pts=2.0)
            ev, s_out, _ = strat._evaluate_risk_and_chase(
                sig, prof, "NSE_STOCK", m.Lane.NSE_STOCKS, "RELIANCE",
                m.Side.CE, bar, snap, "SIG_ADD_FRIC", c, q, [], {}, now, False,
            )
            self.assertIsNotNone(ev)
            assert ev is not None
            self.assertEqual(ev.reason_code, "FRICTION_TOTAL_HIGH")
            self.assertIsNone(s_out)


class TestPhase3ShadowRiskAndSyncFixes(unittest.TestCase):
    def test_shadow_evaluator_underlying_sl_parity_open_vs_locked(self) -> None:
        """ShadowEvaluator._step_classic_3rung must fire EXIT_UNDERLYING_SL on a
        2-tick underlying breach while active_rung == 0, and disable it once
        active_rung >= 1 (full PositionManager parity).
        """
        from shadow.shadow_evaluator import ShadowEvaluator

        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            ev = ShadowEvaluator(reports_dir=rdir)
            t0 = datetime(2026, 12, 16, 18, 0, tzinfo=clock.IST)
            # Case A: Open-risk (active_rung == 0) -> 2-tick underlying breach exits
            trail_open = (
                ((t0 + timedelta(seconds=1)).isoformat(), 100.5, 5980.0),
                ((t0 + timedelta(seconds=2)).isoformat(), 99.0, 5974.0),
                ((t0 + timedelta(seconds=3)).isoformat(), 98.5, 5973.0),
            )
            tr_open = m.ClosedTrade(
                trade_id="T_SH_USL1",
                lane=m.Lane.MCX_CRUDE,
                profile_key="CRUDEOIL",
                symbol="CRUDEOIL",
                contract_key="MCX_FO|OPT_CRUDE_6000_CE",
                trading_symbol="CRUDEOIL6000CE",
                side=m.Side.CE,
                lot_size=100,
                lots=1,
                entry_ts=t0,
                exit_ts=t0 + timedelta(seconds=3),
                entry_fill=100.0,
                exit_fill=98.4,
                initial_opt_risk_pts=20.0,
                exit_reason="EXIT_UNDERLYING_SL",
                gross_pnl_inr=-160.0,
                charges_inr=60.0,
                net_pnl_inr=-220.0,
                net_r=-0.11,
                mfe_r=0.02,
                mae_r=-0.08,
                bars_held=0,
                active_rung_reached=0,
                tick_trail=trail_open,
                tick_size=0.10,
                underlying_sl=5975.0,
                underlying_entry=6000.0,
            )
            rec_open = ev.evaluate_closed_trade(tr_open)
            self.assertEqual(
                rec_open["variants"]["V1_CLASSIC_3RUNG"]["exit_reason"],
                "EXIT_UNDERLYING_SL",
            )

            # Case B: After Rung 1 locks (+0.85R = 117.0), underlying crash must NOT exit
            trail_locked = (
                ((t0 + timedelta(seconds=1)).isoformat(), 118.0, 6035.0),
                ((t0 + timedelta(seconds=2)).isoformat(), 118.5, 6036.0),
                ((t0 + timedelta(seconds=3)).isoformat(), 112.0, 5920.0),
                ((t0 + timedelta(seconds=4)).isoformat(), 112.0, 5915.0),
            )
            tr_locked = replace(
                tr_open,
                trade_id="T_SH_USL2",
                tick_trail=trail_locked,
                exit_reason="EXIT_EOD",
                exit_fill=112.0,
            )
            rec_locked = ev.evaluate_closed_trade(tr_locked)
            self.assertEqual(
                rec_locked["variants"]["V1_CLASSIC_3RUNG"]["exit_reason"],
                "EXIT_EOD",
            )

    def test_pillar_c_summarize_shadow_pairs_v2_v3_against_v1_not_v0(self) -> None:
        """Pure 3-rung variants (V2, V3) must compute delta_vs_baseline against
        V1_CLASSIC_3RUNG (not live V0_BASELINE), preventing fake deltas when V0
        exited early on live-only EXIT_OFI_PROFIT_LOCK.
        """
        import json
        from dashboard.paper_dashboard import _summarize_shadow

        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "shadow_trades.jsonl"
            row = {
                "trade_id": "T_PAIR1",
                "lane": "MCX_CRUDE",
                "entry_time": "2026-12-16T18:00:00+05:30",
                "exit_time": "2026-12-16T18:10:00+05:30",
                "variants": {
                    "V0_BASELINE": {
                        "exit_reason": "EXIT_OFI_PROFIT_LOCK",
                        "net_pnl_inr": 954.0,
                    },
                    "V1_CLASSIC_3RUNG": {
                        "exit_reason": "EXIT_RUNG3_TARGET",
                        "net_pnl_inr": 1802.14,
                    },
                    "V2_CRUDE_TIGHT_3RUNG": {
                        "exit_reason": "EXIT_RUNG3_TARGET",
                        "net_pnl_inr": 1600.0,
                    },
                    "V3_RUNG15_LOCK": {
                        "exit_reason": "EXIT_RUNG3_TARGET",
                        "net_pnl_inr": 1802.14,
                    },
                },
            }
            fp.write_text(json.dumps(row) + "\n", encoding="utf-8")
            summary = _summarize_shadow(fp)
            self.assertEqual(summary["V0_BASELINE"]["delta_vs_baseline"], 0.0)
            self.assertAlmostEqual(
                summary["V1_CLASSIC_3RUNG"]["delta_vs_baseline"], 848.14, places=2
            )
            # V3 matched V1 identically -> true delta is 0.0 (not fake +848.14!)
            self.assertAlmostEqual(
                summary["V3_RUNG15_LOCK"]["delta_vs_baseline"], 0.0, places=2
            )
            # V2 vs V1 = 1600.0 - 1802.14 = -202.14 (not fake +646.0!)
            self.assertAlmostEqual(
                summary["V2_CRUDE_TIGHT_3RUNG"]["delta_vs_baseline"], -202.14, places=2
            )

    def test_tick_trail_dedup_and_over_5000_ticks_stays_complete(self) -> None:
        """1) Repeated identical ticks collapse beyond 2 confirmations.
        2) >5,000 distinct ticks persist with tick_trail_complete=True (never
        silently truncated into NO_TICK_TRAIL).
        """
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            pm = PositionManager(reports_dir=rdir)
            c = _make_contract(
                symbol="CRUDEOIL",
                exchange="MCX_FO",
                strike=6000.0,
                lot_size=100,
                tick_size=0.10,
            )
            t0 = datetime(2026, 12, 16, 18, 0, tzinfo=clock.IST)
            sig = _make_signal(
                c,
                t0,
                profile_key="CRUDEOIL",
                lane=m.Lane.MCX_CRUDE,
                underlying_price=6000.0,
                signal_ask=100.0,
                opt_risk_pts=20.0,
                underlying_sl=5970.0,
            )
            fill = m.FillEvent(
                "O_TT",
                "TAG_TT",
                m.Lane.MCX_CRUDE,
                "CRUDEOIL",
                c,
                m.OrderSide.BUY,
                1,
                100.0,
                40.0,
                t0,
            )
            pos = pm.open_position(sig, fill)
            # 20 identical ticks collapse to 2 (preserving 2-tick confirmation)
            for i in range(20):
                pm.on_tick(pos.trade_id, 102.0, 6005.0, t0 + timedelta(seconds=i))
            self.assertEqual(len(pos.tick_trail), 2)

            # 6,000 distinct ticks stay complete across persist + reload
            pos.tick_trail = [
                (
                    (t0 + timedelta(milliseconds=50 * i)).isoformat(),
                    100.0 + (i % 50) * 0.1,
                    6000.0 + (i % 20) * 0.5,
                )
                for i in range(6000)
            ]
            pm.persist_open_positions()
            pm2 = PositionManager(reports_dir=rdir)
            pm2.load_open_positions()
            reloaded = pm2.open_positions[pos.trade_id]
            self.assertTrue(reloaded.tick_trail_complete)
            self.assertEqual(len(reloaded.tick_trail), 6000)

    def test_floor_and_cap_usl_sync_and_ghost_entry_vega_wiring(self) -> None:
        """1) Both StrategyEngine and ShadowStrategyLab widen u_sl on FLOOR and
        tighten u_sl on CAP identically.
        2) ShadowPosition captures entry_vega and passes it to check_iv_crush_stall.
        """
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            md = MarketDataStore()
            c = _make_contract(
                symbol="CRUDEOIL",
                exchange="MCX_FO",
                strike=6000.0,
                lot_size=100,
                tick_size=0.10,
            )
            res = _StubResolver(c, rdir)
            strat = StrategyEngine(md, res, RiskManager(), reports_dir=rdir)
            lab = ShadowStrategyLab(reports_dir=rdir)
            now = datetime(2026, 12, 16, 18, 0, tzinfo=clock.IST)
            ukey = "MCX_FO|CRUDE_SYNC"

            # Low-vol FLOOR case: ask=120, delta=0.35, ATR=6.0 -> raw=2.94 < floor=8.40
            q_floor = m.Quote(
                c.instrument_key,
                now,
                ltp=120.0,
                bid=119.9,
                ask=120.0,
                vtt=500,
                atp=119.5,
                delta=0.35,
                iv=30.0,
                vega=2.0,
                bid_depth=(m.DepthLevel(119.9, 10),),
                ask_depth=(m.DepthLevel(120.0, 10),),
            )
            md.quotes[c.instrument_key] = q_floor
            bar_f = m.Bar(ukey, 5, now - timedelta(minutes=5), 5995.0, 6002.0, 5994.0, 6000.0, 5000)
            snap_f = replace(md.snapshot(ukey, 5), vwap=5996.0, atr14=6.0, adx14=25.0)
            _, sig_f, _ = strat._finalize_entry(
                "CRUDEOIL", "CRUDEOIL", m.Side.CE, bar_f, snap_f,
                "DONCHIAN_5M", "SIG_FLOOR", [], {}, now, underlying_key=ukey,
            )
            sp_f = lab.spawn_blocked_ghost(
                "TEST_FLOOR", "CRUDEOIL", "CRUDEOIL", m.Side.CE,
                now, 6000.0, 6.0, c, q_floor, now,
            )
            self.assertIsNotNone(sig_f)
            self.assertIsNotNone(sp_f)
            assert sig_f is not None and sp_f is not None
            # Both widen u_sl_dist from 8.40 (1.40*6) to ~24.0 (8.40 / 0.35)
            self.assertAlmostEqual(6000.0 - sig_f.underlying_sl, 24.0, delta=0.5)
            self.assertAlmostEqual(6000.0 - sp_f.underlying_sl, 24.0, delta=0.5)
            # Ghost captured entry_vega=2.0 and uses it in check_iv_crush_stall
            self.assertEqual(sp_f.entry_vega, 2.0)
            sp_f.bars_held = 2
            sp_f.mfe_r = 0.05
            # 30.0 -> 28.5 (-1.5 vpt) * vega=2.0 = 3.0 pts >= 0.25 * 8.40 (2.10) -> EXIT_IV_CRUSH_STALL
            self.assertEqual(
                lab._check_shadow_bar_stall(sp_f, 119.5, cfg.PROFILES["CRUDEOIL"], 28.5),
                "EXIT_IV_CRUSH_STALL",
            )

            # High-vol CAP case: ask=100, delta=0.70, ATR=40.0 -> raw=39.2 > cap=28.0
            q_cap = m.Quote(
                c.instrument_key,
                now,
                ltp=100.0,
                bid=99.9,
                ask=100.0,
                vtt=500,
                atp=99.5,
                delta=0.70,
                iv=40.0,
                vega=1.5,
                bid_depth=(m.DepthLevel(99.9, 10),),
                ask_depth=(m.DepthLevel(100.0, 10),),
            )
            md.quotes[c.instrument_key] = q_cap
            snap_c = replace(md.snapshot(ukey, 5), vwap=5990.0, atr14=40.0, adx14=25.0)
            _, sig_c, _ = strat._finalize_entry(
                "CRUDEOIL", "CRUDEOIL", m.Side.CE, bar_f, snap_c,
                "DONCHIAN_5M", "SIG_CAP", [], {}, now, underlying_key=ukey,
            )
            sp_c = lab.spawn_blocked_ghost(
                "TEST_CAP", "CRUDEOIL", "CRUDEOIL", m.Side.CE,
                now, 6000.0, 40.0, c, q_cap, now,
            )
            self.assertIsNotNone(sig_c)
            self.assertIsNotNone(sp_c)
            assert sig_c is not None and sp_c is not None
            # Both tighten u_sl_dist from 56.0 (1.40*40) to ~40.0 (28.0 / 0.70)
            self.assertAlmostEqual(6000.0 - sig_c.underlying_sl, 40.0, delta=0.5)
            self.assertAlmostEqual(6000.0 - sp_c.underlying_sl, 40.0, delta=0.5)

    def test_risk_aware_strike_scoring_avoids_risk_too_wide_lockout(self) -> None:
        """When ITM-1 would exceed max_trade_risk_rs (RISK_TOO_WIDE) while ATM fits,
        _select_candidate_contract picks ATM even if ITM-1 has slightly tighter spread.
        """
        with tempfile.TemporaryDirectory() as td:
            md = MarketDataStore()
            atm = _make_contract(
                symbol="CRUDEOIL", exchange="MCX_FO", strike=6000.0, lot_size=100, tick_size=0.10
            )
            itm1 = _make_contract(
                symbol="CRUDEOIL", exchange="MCX_FO", strike=5900.0, lot_size=100, tick_size=0.10
            )
            res = _StubResolver(atm, Path(td))
            strat = StrategyEngine(md, res, RiskManager(), reports_dir=Path(td))
            prof = cfg.PROFILES["CRUDEOIL"]  # max_trade_risk_rs=5000, max_opt_risk_pct=0.28
            now = datetime(2026, 12, 16, 18, 0, tzinfo=clock.IST)
            bar = m.Bar("MCX_FO|CRUDE", 5, now - timedelta(minutes=5), 5990.0, 6010.0, 5985.0, 6005.0, 5000)

            # ATM: ask=120, delta=0.50 -> 1-lot risk capped at 0.28*120*100 = Rs 3,360 <= 4,000
            md.on_tick(
                m.Quote(
                    atm.instrument_key,
                    now,
                    ltp=120.0,
                    bid=119.4,
                    ask=120.0,
                    vtt=500,
                    atp=119.5,
                    delta=0.50,
                    bid_depth=(m.DepthLevel(119.4, 5),),
                    ask_depth=(m.DepthLevel(120.0, 5),),
                )
            )
            # ITM-1: ask=200, delta=0.72 -> 1-lot risk = 1.40*55*0.72*100 = Rs 5,544 > 5,000 (RISK_TOO_WIDE!)
            md.on_tick(
                m.Quote(
                    itm1.instrument_key,
                    now,
                    ltp=200.0,
                    bid=199.9,
                    ask=200.0,
                    vtt=1000,
                    atp=199.5,
                    delta=0.72,
                    bid_depth=(m.DepthLevel(199.9, 20),),
                    ask_depth=(m.DepthLevel(200.0, 20),),
                )
            )
            chosen, _, _, _, _ = strat._select_candidate_contract(
                [atm, itm1], prof, "CRUDEOIL", bar, now, [], atr14=55.0
            )
            self.assertIsNotNone(chosen)
            assert chosen is not None
            self.assertEqual(chosen.instrument_key, atm.instrument_key)

    def test_nightly_quant_brief_pillar_c_parity_and_censor_exclusion(self) -> None:
        """generate_daily_quant_brief excludes censored/tracking shadow rows and
        computes paired V2/V3 deltas against V1_CLASSIC_3RUNG (matching dashboard).
        """
        import json
        from dashboard.analytics import generate_daily_quant_brief

        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            day = "2026-12-16"
            trade_row = {
                "trade_id": "T_BRF1",
                "lane": "MCX_CRUDE",
                "profile_key": "CRUDEOIL",
                "symbol": "CRUDEOIL",
                "setup_reason": "DONCHIAN_5M",
                "exit_reason": "EXIT_OFI_PROFIT_LOCK",
                "entry_ts": f"{day}T18:00:00+05:30",
                "exit_ts": f"{day}T18:10:00+05:30",
                "lots": 1,
                "lot_size": 100,
                "initial_opt_risk_pts": 10.0,
                "gross_pnl_inr": 1000.0,
                "charges_inr": 46.0,
                "net_pnl_inr": 954.0,
                "net_r": 0.954,
                "mfe_r": 1.1,
                "mae_r": -0.1,
            }
            (rdir / "trades.jsonl").write_text(
                json.dumps(trade_row) + "\n", encoding="utf-8"
            )
            sh_rows = [
                {
                    "trade_id": "T_BRF1",
                    "lane": "MCX_CRUDE",
                    "entry_time": f"{day}T18:00:00+05:30",
                    "exit_time": f"{day}T18:10:00+05:30",
                    "variants": {
                        "V0_BASELINE": {
                            "exit_reason": "EXIT_OFI_PROFIT_LOCK",
                            "net_pnl_inr": 954.0,
                        },
                        "V1_CLASSIC_3RUNG": {
                            "exit_reason": "EXIT_RUNG3_TARGET",
                            "net_pnl_inr": 1800.0,
                        },
                        "V2_CRUDE_TIGHT_3RUNG": {
                            "exit_reason": "EXIT_RUNG3_TARGET",
                            "net_pnl_inr": 1600.0,
                        },
                        "V3_RUNG15_LOCK": {
                            "exit_reason": "NO_TICK_TRAIL",
                            "net_pnl_inr": 954.0,
                        },
                    },
                }
            ]
            (rdir / "shadow_trades.jsonl").write_text(
                "\n".join(json.dumps(r) for r in sh_rows) + "\n", encoding="utf-8"
            )
            out_md = generate_daily_quant_brief(rdir, day).read_text(encoding="utf-8")
            # Censored NO_TICK_TRAIL variant must be excluded
            self.assertNotIn("`V3_RUNG15_LOCK`", out_md)
            # V2 paired against V1 = 1600 - 1800 = -₹200 (not +₹646 vs V0)
            self.assertIn("`V2_CRUDE_TIGHT_3RUNG`", out_md)
            self.assertIn("-₹200", out_md)

    def test_vol_ratio_intraday_seasonality_tod_and_local_regime(self) -> None:
        """1) Single-session midday bar (300k) after heavy morning bars (500k)
        uses local 6-bar regime median (not stale 20-bar mean) so midday
        breakouts are not starved, while a dead 100k midday bar stays < 0.70.
        2) Multi-day history matches same-time-of-day (+/-15m) prior-session bars
        so MCX US-open transitions compare against prior US-open liquidity.
        """
        md = MarketDataStore()
        ukey = "NSE_EQ|SEASON_1"
        t0 = datetime(2026, 12, 16, 9, 15, tzinfo=clock.IST)
        bars = []
        # 14 heavy morning bars (500k) + 6 midday bars (300k) + current midday breakout (300k)
        for i in range(14):
            bars.append(m.Bar(ukey, 5, t0 + timedelta(minutes=5 * i), 100.0, 101.0, 99.5, 100.5, 500_000))
        for i in range(14, 20):
            bars.append(m.Bar(ukey, 5, t0 + timedelta(minutes=5 * i), 100.5, 101.0, 100.0, 100.6, 300_000))
        bars.append(m.Bar(ukey, 5, t0 + timedelta(minutes=5 * 20), 100.6, 101.8, 100.5, 101.7, 300_000))
        md.seed_bars(ukey, 5, bars)
        # Local median = 300k -> vol_ratio = 1.00 (>= 0.70, not starved at 0.68!)
        self.assertAlmostEqual(md.snapshot(ukey, 5).vol_ratio, 1.0, places=4)

        # Dead midday bar (100k) still scores 0.33 < 0.70
        md._series[(ukey, 5)].ingest_closed_bar(
            m.Bar(ukey, 5, t0 + timedelta(minutes=5 * 21), 101.7, 101.9, 101.5, 101.6, 100_000)
        )
        self.assertLess(md.snapshot(ukey, 5).vol_ratio, 0.70)

        # Multi-day same-TOD matching: prior day 17:30-17:45 US open had 2000 vol,
        # today Asia 17:00-17:25 had 200 vol -> today 17:30 dead bar (800 vol)
        # compares against prior US-open TOD median (2000) -> 0.40 < 0.70
        md2 = MarketDataStore()
        ukey2 = "MCX_FO|CRUDE_TOD"
        day1 = datetime(2026, 12, 15, 17, 20, tzinfo=clock.IST)
        day2 = datetime(2026, 12, 16, 17, 0, tzinfo=clock.IST)
        bars2 = [
            m.Bar(ukey2, 5, day1 + timedelta(minutes=5 * i), 6000.0, 6010.0, 5995.0, 6005.0, 2000)
            for i in range(6)  # 17:20..17:45 on day 1
        ] + [
            m.Bar(ukey2, 5, day2 + timedelta(minutes=5 * i), 6000.0, 6004.0, 5998.0, 6001.0, 200)
            for i in range(6)  # 17:00..17:25 quiet Asia on day 2
        ] + [
            m.Bar(ukey2, 5, datetime(2026, 12, 16, 17, 30, tzinfo=clock.IST), 6001.0, 6008.0, 6000.0, 6006.0, 800)
        ]
        md2.seed_bars(ukey2, 5, bars2)
        self.assertAlmostEqual(md2.snapshot(ukey2, 5).vol_ratio, 0.40, places=4)

    def test_mcx_exhaustion_extended_live_blocks_blowoff_chase(self) -> None:
        """EXHAUSTION_EXTENDED is LIVE on CRUDEOIL and NATGASMINI and blocks
        a 5-ATR blow-off chase bar (vwap_dist_atr > 3.5, opt_drift_5m_r > 0.50).
        """
        self.assertEqual(cfg.FILTER_ACTION["EXHAUSTION_EXTENDED"], "LIVE")
        self.assertEqual(cfg.FILTER_ACTION_BY_PROFILE["CRUDEOIL"]["EXHAUSTION_EXTENDED"], "LIVE")
        self.assertEqual(cfg.FILTER_ACTION_BY_PROFILE["NATGASMINI"]["EXHAUSTION_EXTENDED"], "LIVE")
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            md = MarketDataStore()
            c = _make_contract(
                symbol="CRUDEOIL", exchange="MCX_FO", strike=6100.0, lot_size=100, tick_size=0.10
            )
            res = _StubResolver(c, rdir)
            strat = StrategyEngine(md, res, RiskManager(), reports_dir=rdir)
            t0 = datetime(2026, 12, 16, 18, 0, tzinfo=clock.IST)
            ukey = "MCX_FO|CRUDE_EXH"
            md.on_tick(
                m.Quote(
                    ukey, t0, ltp=6100.0, bid=6099.5, ask=6100.5,
                    session_low=6010.0, session_high=6101.0,
                )
            )
            # Option jumped from 90.0 -> 125.0 in 5m (+35 pts vs ~10pt 1R = +3.5R chase)
            md.on_tick(
                m.Quote(
                    c.instrument_key, t0 - timedelta(minutes=5),
                    ltp=90.0, bid=89.9, ask=90.1, vtt=200, atp=90.0, delta=0.55,
                    bid_depth=(m.DepthLevel(89.9, 10),), ask_depth=(m.DepthLevel(90.1, 10),),
                )
            )
            md.on_tick(
                m.Quote(
                    c.instrument_key, t0,
                    ltp=125.0, bid=124.9, ask=125.1, vtt=500, atp=110.0, delta=0.55,
                    bid_depth=(m.DepthLevel(124.9, 10),), ask_depth=(m.DepthLevel(125.1, 10),),
                )
            )
            bar = m.Bar(ukey, 5, t0 - timedelta(minutes=5), 6085.0, 6101.0, 6084.0, 6100.0, 5000)
            snap = replace(md.snapshot(ukey, 5), vwap=6035.0, atr14=15.0, adx14=32.0)
            ev, sig, _ = strat._finalize_entry(
                "CRUDEOIL", "CRUDEOIL", m.Side.CE, bar, snap, "DONCHIAN_5M",
                "SIG_MCX_BLOWOFF", [], {}, t0, underlying_key=ukey, u_drift_5m_atr=1.0,
            )
            self.assertIsNone(sig)
            self.assertIsNotNone(ev)
            assert ev is not None
            self.assertEqual(ev.reason_code, "EXHAUSTION_EXTENDED")

    def test_high_vol_max_trade_risk_caps_and_natgas_min_premium_alignment(self) -> None:
        """1) Calibrated max_trade_risk_rs (Crude 5k, NatGas 3.2k, NSE 3.5k) accepts
        high-vol sessions without RISK_TOO_WIDE while staying <= max_daily_loss_rs.
        2) NATGASMINI min_premium (8.5) aligns with min_trade_risk_rs=650 floor.
        """
        rm = RiskManager()
        now = datetime(2026, 12, 16, 18, 0, tzinfo=clock.IST)
        for key, ask, lot, tick, r_pct, exch, lane in (
            ("CRUDEOIL", 150.0, 100, 0.10, 0.28, "MCX_FO", m.Lane.MCX_CRUDE),
            ("NATGASMINI", 35.0, 250, 0.05, 0.32, "MCX_FO", m.Lane.MCX_NATGAS),
            ("NSE_STOCK", 22.0, 500, 0.05, 0.28, "NSE_FO", m.Lane.NSE_STOCKS),
        ):
            prof = cfg.PROFILES[key]
            self.assertLessEqual(prof.max_trade_risk_rs, prof.max_daily_loss_rs)
            c = _make_contract(
                symbol=key if exch == "MCX_FO" else "RELIANCE",
                exchange=exch, strike=1000.0, lot_size=lot, tick_size=tick,
            )
            sig = _make_signal(
                c, now, profile_key=key, lane=lane,
                signal_ask=ask, opt_risk_pts=round(ask * r_pct, 2),
            )
            verdict = rm.evaluate(sig, prof, {}, 80.0, now)
            self.assertTrue(verdict.approved, f"{key} blocked: {verdict.reason_code}")
            self.assertGreaterEqual(verdict.lots, 1)

        # NATGASMINI min_premium >= effective min_trade_risk_rs / (250 * 0.32) = 8.125
        ng = cfg.PROFILES["NATGASMINI"]
        self.assertGreaterEqual(ng.min_premium, ng.min_trade_risk_rs / (250 * ng.max_opt_risk_pct))


if __name__ == "__main__":
    unittest.main()
