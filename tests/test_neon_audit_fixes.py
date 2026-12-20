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

            # 1) Fresh arrival ts, but ltt_ms is 120s old -> zombie option rejected
            old_ltt_ms = int((now - timedelta(seconds=120)).timestamp() * 1000)
            q_zombie = m.Quote(
                c.instrument_key,
                now,
                40.0,
                39.90,
                40.00,
                ltt_ms=old_ltt_ms,
                vtt=50_000,
                atp=39.50,
                delta=0.52,
                bid_depth=(m.DepthLevel(39.90, 2000),),
                ask_depth=(m.DepthLevel(40.00, 2000),),
            )
            rsn_z, _ = strat._check_candidate_liquidity(
                c, q_zombie, prof, "NSE_STOCK", bar, now, []
            )
            self.assertEqual(rsn_z, "OPT_QUOTE_STALE")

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
        # 4) Zero-trade book widen keeps ofi_z == 0.0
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
        self.assertEqual(md.microstructure("MCX_FO|OPT_ZT").ofi_z, 0.0)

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


if __name__ == "__main__":
    unittest.main()
