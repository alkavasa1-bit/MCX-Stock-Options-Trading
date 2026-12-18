"""Phase 1 Verification Suite — Hard Purge, Market-Split Routing, Filter Hygiene &
Safety
Fixes.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
import tempfile
import unittest

from core import clock
from core import config as cfg
from core import models as m
from execution.risk_manager import RiskManager
from feed.instrument_resolver import InstrumentResolver
from feed.market_data import MarketDataStore, analyze_orderbook
from strategy import exits
from strategy.strategy_engine import StrategyEngine

PKG_DIR = cfg.PKG_DIR


class _StubRes(InstrumentResolver):
    def __init__(self, contract: m.Contract, cache_dir: Path) -> None:
        super().__init__(cache_dir=cache_dir)
        self._contract = contract

    def nearest_valid_expiry(
        self, symbol: str, min_dte: int, as_of: date | None = None
    ) -> date | None:
        del symbol, min_dte, as_of
        return self._contract.expiry

    def resolve_strikes(
        self,
        symbol: str,
        underlying_ltp: float,
        side: m.Side,
        expiry: date,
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


class TestPhase1PurgeAndRouting(unittest.TestCase):
    def test_phase1_config_invariants_and_universe_purge(self) -> None:
        cfg.validate_config(check_env_exists=False)
        self.assertEqual(cfg.STRATEGY_VERSION, "v4.3")
        self.assertEqual(len(cfg.STOCK_UNIVERSE), 9)
        for purged in ("SBIN", "HAL", "HINDALCO", "TCS"):
            self.assertNotIn(purged, cfg.STOCK_UNIVERSE)
            self.assertNotIn(purged, cfg.SYMBOL_HARD_TARGET_PTS)

        self.assertFalse(hasattr(cfg, "SHADOW_STRATEGY_LAB_ENABLED"))
        self.assertFalse(hasattr(cfg, "SHADOW_STRATEGIES"))
        self.assertFalse(hasattr(cfg, "SHADOW_STRATEGIES_BY_PROFILE"))
        self.assertEqual(
            set(cfg.SHADOW_VARIANTS.keys()),
            {
                "V0_BASELINE",
                "V1_CLASSIC_3RUNG",
                "V2_CRUDE_TIGHT_3RUNG",
                "V3_RUNG15_LOCK",
            },
        )
        self.assertEqual(
            set(cfg.FILTER_ACTION.keys()),
            {
                "EVAPORATING_BID",
                "OPT_BELOW_ATP",
                "LOW_PRE_ENTRY_DRIFT",
                "EXHAUSTION_EXTENDED",
                "IV_SPIKE_PRE5M",
                "COUNTER_NIFTY_WEAK_RS",
            },
        )

        # Real lane loss caps (no placeholder 150,000)
        self.assertEqual(cfg.PROFILES["CRUDEOIL"].max_daily_loss_rs, 6_000.0)
        self.assertEqual(cfg.PROFILES["NATGASMINI"].max_daily_loss_rs, 4_000.0)
        self.assertEqual(cfg.PROFILES["NSE_STOCK"].max_daily_loss_rs, 7_500.0)

        # Windows, tick confirm, NATGASMINI risk floor, and v4.3 caps/floors
        self.assertEqual(cfg.PROFILES["CRUDEOIL"].entry_start_hhmm, 930)
        self.assertEqual(cfg.PROFILES["CRUDEOIL"].consec_loss_limit, 3)
        self.assertEqual(cfg.PROFILES["NATGASMINI"].min_trade_risk_rs, 650.0)
        self.assertEqual(cfg.PROFILES["NSE_STOCK"].entry_start_hhmm, 945)
        self.assertEqual(cfg.PROFILES["NSE_STOCK"].max_trades_per_symbol_day, 3)
        self.assertAlmostEqual(cfg.PROFILES["NSE_STOCK"].rung1_floor_r, 0.25, places=2)
        self.assertEqual(cfg.PROFILES["NSE_STOCK"].opt_stop_confirm_ticks, 1)

        # Market-split allowed setups & BHARTIARTL block
        self.assertEqual(
            set(cfg.PROFILES["CRUDEOIL"].allowed_setups), {"DONCHIAN_5M", "PDHL_5M"}
        )
        self.assertEqual(
            set(cfg.PROFILES["NATGASMINI"].allowed_setups),
            {"DONCHIAN_5M", "VWAP_RECLAIM_REV"},
        )
        self.assertEqual(
            set(cfg.PROFILES["NSE_STOCK"].allowed_setups),
            {"PDHL_5M", "FAILED_BO_REV", "EMA_PULLBACK", "VWAP_RECLAIM_REV"},
        )
        self.assertIn(
            "VWAP_RECLAIM_REV", cfg.SYMBOL_BLOCKED_SETUPS.get("BHARTIARTL", ())
        )

    def test_per_profile_evaporating_bid_thresholds(self) -> None:
        now = datetime(2026, 12, 15, 11, 0, tzinfo=clock.IST)
        # top3_b = 370, top3_a = 1000 -> ratio = 0.37
        q_37 = m.Quote(
            "NSE_FO|T37",
            now,
            50.0,
            49.95,
            50.05,
            bid_depth=(
                m.DepthLevel(49.95, 120),
                m.DepthLevel(49.90, 125),
                m.DepthLevel(49.85, 125),
            ),
            ask_depth=(
                m.DepthLevel(50.05, 350),
                m.DepthLevel(50.10, 350),
                m.DepthLevel(50.15, 300),
            ),
        )
        # CRUDEOIL (0.35): 0.37 passes
        self.assertFalse(
            analyze_orderbook(
                q_37, evap_ratio=cfg.PROFILES["CRUDEOIL"].evaporating_bid_ratio
            ).is_evaporating_bid
        )
        # NSE_STOCK (0.40): 0.37 triggers
        self.assertTrue(
            analyze_orderbook(
                q_37, evap_ratio=cfg.PROFILES["NSE_STOCK"].evaporating_bid_ratio
            ).is_evaporating_bid
        )
        # NATGASMINI (0.0 disabled): even extreme 0.10 does NOT trigger
        q_10 = m.Quote(
            "MCX_FO|T10",
            now,
            30.0,
            29.95,
            30.05,
            bid_depth=(m.DepthLevel(29.95, 100),),
            ask_depth=(m.DepthLevel(30.05, 1000),),
        )
        self.assertFalse(
            analyze_orderbook(
                q_10, evap_ratio=cfg.PROFILES["NATGASMINI"].evaporating_bid_ratio
            ).is_evaporating_bid
        )

    def test_bhartiartl_vwap_reclaim_rev_blocked_and_nse_donchian_disabled(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            md = MarketDataStore()
            res = InstrumentResolver(cache_dir=rdir)
            rm = RiskManager()
            strat = StrategyEngine(md, res, rm, reports_dir=rdir)
            self.assertFalse(hasattr(strat, "evaluate_intrabar_ignition"))

            # 1) BHARTIARTL VWAP_RECLAIM_REV must be blocked by SYMBOL_SETUP_BLOCKED
            t_end = datetime(2026, 12, 15, 10, 30, tzinfo=clock.IST)
            bars = []
            for i in range(26):
                bt = t_end - timedelta(minutes=5 * (25 - i))
                if i < 25:
                    px = 1650.0 - i * 1.5
                    bars.append(
                        m.Bar(
                            "NSE_EQ|BHARTI",
                            5,
                            bt,
                            px + 1.0,
                            px + 2.0,
                            px - 2.0,
                            px,
                            100_000,
                        )
                    )
                else:
                    bars.append(
                        m.Bar(
                            "NSE_EQ|BHARTI",
                            5,
                            bt,
                            1614.5,
                            1640.0,
                            1614.0,
                            1638.0,
                            250_000,
                        )
                    )
            md.seed_bars("NSE_EQ|BHARTI", 5, bars)
            now = t_end + timedelta(seconds=1)
            ev, sig, _ = strat.evaluate_bar_close(
                "NSE_STOCK", "BHARTIARTL", "NSE_EQ|BHARTI", bars[-1], now, True, now, {}
            )
            if ev is None:
                self.fail("expected DecisionEvent")
            self.assertEqual(ev.reason_code, "SYMBOL_SETUP_BLOCKED")
            self.assertIsNone(sig)

            # 2) Pure NSE DONCHIAN_5M (no PDH/PDL & no EMA_PULLBACK) must be blocked by SETUP_DISABLED
            bars_don = []
            for i in range(26):
                bt = t_end - timedelta(minutes=5 * (25 - i))
                if i < 25:
                    px = 1400.0 + i * 1.5
                    bars_don.append(
                        m.Bar(
                            "NSE_EQ|REL_D",
                            5,
                            bt,
                            px - 0.3,
                            px + 0.5,
                            px - 0.3,
                            px,
                            100_000,
                        )
                    )
                else:
                    bars_don.append(
                        m.Bar(
                            "NSE_EQ|REL_D",
                            5,
                            bt,
                            1437.0,
                            1442.0,
                            1436.8,
                            1441.5,
                            250_000,
                        )
                    )
            md.seed_bars("NSE_EQ|REL_D", 5, bars_don)
            ev_d, sig_d, _ = strat.evaluate_bar_close(
                "NSE_STOCK",
                "RELIANCE",
                "NSE_EQ|REL_D",
                bars_don[-1],
                now,
                True,
                now,
                {},
            )
            if ev_d is None:
                self.fail("expected DecisionEvent")
            self.assertEqual(ev_d.reason_code, "SETUP_DISABLED")
            self.assertIsNone(sig_d)

    def test_market_first_routing_disabled_or_blocked_never_suppresses_eligible_setup(
        self,
    ) -> None:
        """Market-First Setup Routing regression tests:
        1) NSE stock matching BOTH Donchian (disabled) and EMA Pullback (enabled)
           -> fires EMA_PULLBACK (never SETUP_DISABLED).
        2) NatGas matching BOTH EMA Pullback (disabled) and VWAP Reclaim (enabled)
           -> fires VWAP_RECLAIM_REV (never SETUP_DISABLED).
        3) BHARTIARTL matching BOTH VWAP Reclaim (symbol-blocked) and Failed BO
           Reversal (enabled) -> fires FAILED_BO_REV (never SYMBOL_SETUP_BLOCKED).
        """
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            md = MarketDataStore()
            res = InstrumentResolver(cache_dir=rdir)
            rm = RiskManager()
            strat = StrategyEngine(md, res, rm, reports_dir=rdir)
            t_end = datetime(2026, 12, 15, 10, 30, tzinfo=clock.IST)

            # Case 1: NSE stock triggers BOTH DONCHIAN_5M (disabled) & EMA_PULLBACK (enabled)
            bars_nse = []
            for i in range(26):
                bt = t_end - timedelta(minutes=5 * (25 - i))
                if i < 25:
                    px = 1400.0 + i * 0.4
                    bars_nse.append(
                        m.Bar("NSE_EQ|HDFC_MF", 5, bt, px - 1.0, px + 1.2, px - 1.2, px, 100_000)
                    )
                else:
                    # Dips to touch EMA9 (~1408.0) and closes above Donchian high (~1410.8)
                    bars_nse.append(
                        m.Bar("NSE_EQ|HDFC_MF", 5, bt, 1407.5, 1415.0, 1406.5, 1414.0, 250_000)
                    )
            md.seed_bars("NSE_EQ|HDFC_MF", 5, bars_nse)
            snap_nse = md.snapshot("NSE_EQ|HDFC_MF", 5)
            nse_prof = cfg.PROFILES["NSE_STOCK"]
            dh_nse, dl_nse = md.donchian_levels("NSE_EQ|HDFC_MF", 5, nse_prof.breakout_lookback)
            assert snap_nse.prev_bar is not None
            self.assertEqual(
                strat._detect_donchian(bars_nse[-1], snap_nse, dh_nse, dl_nse),
                m.Side.CE,
            )
            res_nse = strat._detect_eligible_setup(
                nse_prof, "HDFCBANK", bars_nse[-1], snap_nse.prev_bar, snap_nse, dh_nse, dl_nse
            )
            self.assertEqual(res_nse[1], "EMA_PULLBACK")
            self.assertEqual(res_nse[0], m.Side.CE)
            self.assertIsNone(res_nse[3])

            # Case 2: NATGASMINI triggers BOTH EMA_PULLBACK (disabled) & VWAP_RECLAIM_REV (enabled)
            t_ng = datetime(2026, 12, 15, 18, 30, tzinfo=clock.IST)
            bars_ng = []
            for i in range(26):
                bt = t_ng - timedelta(minutes=5 * (25 - i))
                if i < 24:
                    px = 300.0 + i * 0.3
                    bars_ng.append(
                        m.Bar("MCX_FO|NG_MF", 5, bt, px - 0.4, px + 0.6, px - 0.6, px, 1000)
                    )
                elif i == 24:
                    # Pullback bar closes just below VWAP while EMA9 > EMA21 stays intact
                    bars_ng.append(
                        m.Bar("MCX_FO|NG_MF", 5, bt, 306.5, 306.8, 303.0, 303.2, 1000)
                    )
                else:
                    # Closes above ref_prev.high (306.8) & reclaims VWAP on 2x volume
                    bars_ng.append(
                        m.Bar("MCX_FO|NG_MF", 5, bt, 303.2, 307.2, 303.0, 307.0, 2200)
                    )
            md.seed_bars("MCX_FO|NG_MF", 5, bars_ng)
            snap_ng = md.snapshot("MCX_FO|NG_MF", 5)
            assert snap_ng.prev_bar is not None
            self.assertEqual(
                strat._detect_ema_pullback(bars_ng[-1], snap_ng.prev_bar, snap_ng),
                m.Side.CE,
            )
            ng_prof = cfg.PROFILES["NATGASMINI"]
            dh_ng, dl_ng = md.donchian_levels("MCX_FO|NG_MF", 5, ng_prof.breakout_lookback)
            res_ng = strat._detect_eligible_setup(
                ng_prof, "NATGASMINI", bars_ng[-1], snap_ng.prev_bar, snap_ng, dh_ng, dl_ng
            )
            self.assertEqual(res_ng[1], "VWAP_RECLAIM_REV")
            self.assertEqual(res_ng[0], m.Side.CE)
            self.assertIsNone(res_ng[3])

            # Case 3: BHARTIARTL triggers BOTH VWAP_RECLAIM_REV (symbol-blocked) & FAILED_BO_REV (enabled)
            bars_bh = []
            for i in range(26):
                bt = t_end - timedelta(minutes=5 * (25 - i))
                if i < 25:
                    px = 1650.0 - i * 1.5
                    bars_bh.append(
                        m.Bar("NSE_EQ|BHARTI_MF", 5, bt, px + 1.0, px + 2.0, px - 2.0, px, 100_000)
                    )
                else:
                    # Sweeps below prior_lo (1612.0) AND reclaims VWAP -> both VWAP_RECLAIM_REV & FAILED_BO_REV match
                    bars_bh.append(
                        m.Bar("NSE_EQ|BHARTI_MF", 5, bt, 1612.0, 1640.0, 1611.0, 1638.0, 250_000)
                    )
            md.seed_bars("NSE_EQ|BHARTI_MF", 5, bars_bh)
            snap_bh = md.snapshot("NSE_EQ|BHARTI_MF", 5)
            assert snap_bh.prev_bar is not None
            self.assertEqual(
                strat._detect_vwap_reclaim(nse_prof, bars_bh[-1], snap_bh.prev_bar, snap_bh),
                m.Side.CE,
            )
            dh_bh, dl_bh = md.donchian_levels("NSE_EQ|BHARTI_MF", 5, nse_prof.breakout_lookback)
            res_bh = strat._detect_eligible_setup(
                nse_prof, "BHARTIARTL", bars_bh[-1], snap_bh.prev_bar, snap_bh, dh_bh, dl_bh
            )
            self.assertEqual(res_bh[1], "FAILED_BO_REV")
            self.assertEqual(res_bh[0], m.Side.CE)
            self.assertIsNone(res_bh[3])

    def test_stage1_ofi_shield_rejects_thin_bid_red_exit(self) -> None:
        # Even at mfe_r=0.80, if live executable_bid is below BE (100.50),
        # STAGE1_OFI_SHIELD must NOT arm
        st_thin, fl_thin = exits.compute_dynamic_microstructure_floor(
            entry_fill=100.0,
            confirmed_peak_bid=108.0,
            be_buf_pts=0.50,
            tick_size=0.05,
            active_rung=0,
            prev_floor=90.0,
            ofi_z=-2.5,
            micro_skew_avg=-0.30,
            top3_flow_ratio=0.30,
            mfe_r=0.80,
            executable_bid=98.50,
        )
        self.assertIsNone(st_thin)
        self.assertAlmostEqual(fl_thin, 90.0, places=2)

        # When executable_bid >= entry + be_buf and mfe_r >= 0.70, STAGE1_OFI_SHIELD
        # arms cleanly at BE
        st_ok, fl_ok = exits.compute_dynamic_microstructure_floor(
            entry_fill=100.0,
            confirmed_peak_bid=108.0,
            be_buf_pts=0.50,
            tick_size=0.05,
            active_rung=0,
            prev_floor=90.0,
            ofi_z=-2.5,
            micro_skew_avg=-0.30,
            top3_flow_ratio=0.30,
            mfe_r=0.80,
            executable_bid=101.20,
        )
        self.assertEqual(st_ok, "STAGE1_OFI_SHIELD")
        self.assertAlmostEqual(fl_ok, 100.50, places=2)

    def test_open_risk_room_split_from_realized_daily_loss(self) -> None:
        rm = RiskManager()
        now = datetime(2026, 12, 15, 10, 30, tzinfo=clock.IST)
        prof = cfg.PROFILES["NSE_STOCK"]  # max_concurrent=2, max_daily_loss_rs=7500
        c1 = m.Contract(
            "RELIANCE",
            "NSE_FO",
            "NSE_FO|REL1",
            "REL1400CE",
            m.Side.CE,
            1400.0,
            date(2026, 12, 29),
            500,
            0.05,
        )
        c2 = m.Contract(
            "INFY",
            "NSE_FO",
            "NSE_FO|INFY1",
            "INFY1500CE",
            m.Side.CE,
            1500.0,
            date(2026, 12, 29),
            400,
            0.05,
        )
        sig = m.Signal(
            "S1",
            m.Lane.NSE_STOCKS,
            "NSE_STOCK",
            "INFY",
            m.Side.CE,
            now,
            1500.0,
            8.0,
            "PDHL_5M",
            c2,
            40.0,
            0.5,
            5.0,
            1485.0,
        )
        # Open RELIANCE consumes Rs 6,500 open risk against Rs 7,500 lane cap ->
        # remaining room Rs 1,000 < Rs 2,000 -> LANE_OPEN_RISK_ROOM
        open_p = m.Position(
            "T_O",
            m.Lane.NSE_STOCKS,
            "NSE_STOCK",
            "RELIANCE",
            c1,
            1,
            now,
            50.0,
            37.0,
            37.0,
            13.0,
            1400.0,
            1380.0,
            peak_bid=50.0,
        )
        v = rm.evaluate(sig, prof, {"T_O": open_p}, 80.0, now)
        self.assertFalse(v.approved)
        self.assertEqual(v.reason_code, "LANE_OPEN_RISK_ROOM")

    def test_start_detached_lock_path_matches_config_and_zero_fabricated_tape(
        self,
    ) -> None:
        sh = (PKG_DIR / "ops" / "start_detached.sh").read_text(encoding="utf-8")
        self.assertIn(".daemon.lock", sh)
        self.assertNotIn("reports/.daemon.lock", sh)

        # Zero fabricated tape delta when ltq=0
        md = MarketDataStore()
        t0 = datetime(2026, 12, 15, 10, 0, tzinfo=clock.IST)
        md.on_tick(m.Quote("NSE_EQ|Z", t0, 100.0, 99.9, 100.1, ltq=0, vtt=1000))
        md.on_tick(
            m.Quote(
                "NSE_EQ|Z",
                t0 + timedelta(seconds=1),
                100.1,
                100.0,
                100.2,
                ltq=0,
                vtt=1500,
            )
        )
        self.assertEqual(md.microstructure("NSE_EQ|Z").tape_delta_60s, 0.0)

    def test_v42_momentum_floor_and_iv_spike_shadow(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            contract = m.Contract(
                "RELIANCE",
                "NSE_FO",
                "NSE_FO|RELIANCE_1410CE",
                "RELIANCE26DEC1410CE",
                m.Side.CE,
                1410.0,
                date(2026, 12, 29),
                500,
                0.05,
            )

            res = _StubRes(contract, cache_dir=rdir)
            t_end = datetime(2026, 12, 15, 10, 30, tzinfo=clock.IST)
            now = t_end + timedelta(seconds=1)

            def _seed(
                md: MarketDataStore, ukey: str, o_px: float, c_px: float
            ) -> list[m.Bar]:
                bars = []
                for i in range(26):
                    bt = t_end - timedelta(minutes=5 * (25 - i))
                    if i < 25:
                        px = 1400.0 + i * 0.2
                        bars.append(
                            m.Bar(
                                ukey, 5, bt, px - 1.0, px + 3.0, px - 3.0, px, 100_000
                            )
                        )
                    else:
                        bars.append(
                            m.Bar(
                                ukey,
                                5,
                                bt,
                                o_px,
                                max(o_px, c_px) + 0.5,
                                min(o_px, c_px) - 0.5,
                                c_px,
                                220_000,
                            )
                        )
                md.set_daily_levels(ukey, 1405.0, 1380.0, 1400.0, 1395.0)
                md.seed_bars(ukey, 5, bars)
                return bars

            # 1) Dead bar (< 0.35 ATR drift) is blocked when LOW_PRE_ENTRY_DRIFT=LIVE
            md_dead = MarketDataStore()
            bars_dead = _seed(md_dead, "NSE_EQ|REL_DEAD", 1404.8, 1405.5)
            orig_drift_mode = cfg.FILTER_ACTION.get("LOW_PRE_ENTRY_DRIFT", "SHADOW")
            cfg.FILTER_ACTION["LOW_PRE_ENTRY_DRIFT"] = "LIVE"
            try:
                ev_d, sig_d, _ = StrategyEngine(
                    md_dead, res, RiskManager(), reports_dir=rdir
                ).evaluate_bar_close(
                    "NSE_STOCK",
                    "RELIANCE",
                    "NSE_EQ|REL_DEAD",
                    bars_dead[-1],
                    now,
                    True,
                    now,
                    {},
                )
            finally:
                cfg.FILTER_ACTION["LOW_PRE_ENTRY_DRIFT"] = orig_drift_mode
            if ev_d is None:
                self.fail("expected DecisionEvent")
            self.assertEqual(ev_d.reason_code, "LOW_PRE_ENTRY_DRIFT")
            self.assertIsNone(sig_d)

            # 2a) Strong bar (>= 0.35 ATR) with >= +1.5% 5m IV jump & balanced book
            # (opt_micro_skew >= 0) passes on NSE_STOCK without blocking
            md_ok = MarketDataStore()
            bars_ok = _seed(md_ok, "NSE_EQ|REL_IV", 1405.0, 1412.0)
            md_ok.on_tick(
                m.Quote(
                    contract.instrument_key,
                    now - timedelta(minutes=3),
                    38.0,
                    37.90,
                    38.00,
                    vtt=40_000,
                    atp=38.00,
                    delta=0.50,
                    iv=20.0,
                    bid_depth=(m.DepthLevel(37.90, 2000),),
                    ask_depth=(m.DepthLevel(38.00, 2000),),
                )
            )
            md_ok.on_tick(
                m.Quote(
                    contract.instrument_key,
                    now,
                    40.0,
                    39.90,
                    40.00,
                    vtt=50_000,
                    atp=39.50,
                    delta=0.52,
                    iv=20.6,
                    bid_depth=(
                        m.DepthLevel(39.90, 2000),
                        m.DepthLevel(39.85, 2000),
                        m.DepthLevel(39.80, 2000),
                    ),
                    ask_depth=(
                        m.DepthLevel(40.00, 2000),
                        m.DepthLevel(40.05, 2000),
                        m.DepthLevel(40.10, 2000),
                    ),
                )
            )
            ev_ok, sig_ok, v_ok = StrategyEngine(
                md_ok, res, RiskManager(), reports_dir=rdir
            ).evaluate_bar_close(
                "NSE_STOCK",
                "RELIANCE",
                "NSE_EQ|REL_IV",
                bars_ok[-1],
                now,
                True,
                now,
                {},
            )
            if sig_ok is None or v_ok is None or ev_ok is None:
                self.fail(f"expected approved signal, got ev={ev_ok}")
            self.assertTrue(v_ok.approved)
            self.assertGreaterEqual(sig_ok.entry_telemetry["u_drift_5m_atr"], 0.35)
            self.assertAlmostEqual(
                sig_ok.entry_telemetry["iv_pre5m_chg_pct"], 3.0, places=1
            )

            # 2b) Same +3.0% IV spike with negative option micro-skew (< 0) on
            # NSE_STOCK is blocked LIVE by IV_SPIKE_PRE5M
            md_blow = MarketDataStore()
            bars_blow = _seed(md_blow, "NSE_EQ|REL_IV_BLOW", 1405.0, 1412.0)
            md_blow.on_tick(
                m.Quote(
                    contract.instrument_key,
                    now - timedelta(minutes=3),
                    38.0,
                    37.90,
                    38.00,
                    vtt=40_000,
                    atp=38.00,
                    delta=0.50,
                    iv=20.0,
                    bid_depth=(m.DepthLevel(37.90, 1500),),
                    ask_depth=(m.DepthLevel(38.00, 3000),),
                )
            )
            md_blow.on_tick(
                m.Quote(
                    contract.instrument_key,
                    now,
                    40.0,
                    39.90,
                    40.00,
                    vtt=50_000,
                    atp=39.50,
                    delta=0.52,
                    iv=20.6,
                    bid_depth=(
                        m.DepthLevel(39.90, 1500),
                        m.DepthLevel(39.85, 1500),
                        m.DepthLevel(39.80, 1500),
                    ),
                    ask_depth=(
                        m.DepthLevel(40.00, 3000),
                        m.DepthLevel(40.05, 3000),
                        m.DepthLevel(40.10, 3000),
                    ),
                )
            )
            ev_blow, sig_blow, _ = StrategyEngine(
                md_blow, res, RiskManager(), reports_dir=rdir
            ).evaluate_bar_close(
                "NSE_STOCK",
                "RELIANCE",
                "NSE_EQ|REL_IV_BLOW",
                bars_blow[-1],
                now,
                True,
                now,
                {},
            )
            self.assertIsNotNone(ev_blow)
            assert ev_blow is not None
            self.assertEqual(ev_blow.reason_code, "IV_SPIKE_PRE5M")
            self.assertIsNone(sig_blow)

    def test_v42_pullback_limit_strict_through_and_timeout(self) -> None:
        import daemon as daemon_mod
        from execution.execution_engine import round_to_tick

        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            orig_reports = cfg.REPORTS_DIR
            try:
                cfg.REPORTS_DIR = rdir
                d = daemon_mod.ExpansionDaemon(check_env_exists=False)
                prof = cfg.PROFILES["NSE_STOCK"]
                c = m.Contract(
                    "RELIANCE",
                    "NSE_FO",
                    "NSE_FO|REL_PB",
                    "RELIANCE26DEC1410CE",
                    m.Side.CE,
                    1410.0,
                    date(2026, 12, 29),
                    500,
                    0.05,
                )
                t0 = datetime(2026, 12, 15, 10, 30, tzinfo=clock.IST)
                sig = m.Signal(
                    "NSE_STOCKS:RELIANCE:CE:2026-12-15T10:30:00+05:30",
                    m.Lane.NSE_STOCKS,
                    "NSE_STOCK",
                    "RELIANCE",
                    m.Side.CE,
                    t0,
                    1412.0,
                    6.0,
                    "PDHL_5M",
                    c,
                    40.00,
                    0.52,
                    4.00,
                    1403.0,
                )
                sub: list[str] = []
                d._enqueue_pullback_limit(sig, prof, 1, t0, sub)
                self.assertAlmostEqual(
                    d._pending_pullbacks[sig.signal_id]["limit_px"],
                    round_to_tick(40.00 - 0.25 * 4.00, 0.05),
                    places=2,
                )
                # Touch-only (ask == limit_px, ltp == limit_px) must NOT fill
                # under strict-through
                d._manage_pending_pullbacks_on_tick(
                    m.Quote(
                        c.instrument_key,
                        t0 + timedelta(seconds=30),
                        39.00,
                        38.95,
                        39.00,
                    ),
                    t0 + timedelta(seconds=30),
                )
                self.assertEqual(len(d.positions.open_positions), 0)
                # Strict-through (ltp == 38.95 <= 39.00 - 0.05) MUST fill at exact 39.00
                d._manage_pending_pullbacks_on_tick(
                    m.Quote(
                        c.instrument_key,
                        t0 + timedelta(seconds=60),
                        38.95,
                        38.90,
                        39.00,
                    ),
                    t0 + timedelta(seconds=60),
                )
                self.assertEqual(len(d.positions.open_positions), 1)
                pos = next(iter(d.positions.open_positions.values()))
                self.assertAlmostEqual(pos.entry_fill, 39.00, places=2)

                # Second order times out after 180s
                c2 = m.Contract(
                    "INFY",
                    "NSE_FO",
                    "NSE_FO|INFY_PB",
                    "INFY26DEC1500CE",
                    m.Side.CE,
                    1500.0,
                    date(2026, 12, 29),
                    400,
                    0.05,
                )
                sig2 = m.Signal(
                    "NSE_STOCKS:INFY:CE:2026-12-15T10:35:00+05:30",
                    m.Lane.NSE_STOCKS,
                    "NSE_STOCK",
                    "INFY",
                    m.Side.CE,
                    t0 + timedelta(minutes=5),
                    1505.0,
                    6.0,
                    "PDHL_5M",
                    c2,
                    35.00,
                    0.52,
                    4.00,
                    1496.0,
                )
                d._enqueue_pullback_limit(sig2, prof, 1, t0 + timedelta(minutes=5), sub)
                self.assertEqual(
                    d._expire_pending_pullbacks(t0 + timedelta(minutes=5, seconds=181)),
                    1,
                )
                self.assertNotIn(sig2.signal_id, d._pending_pullbacks)
            finally:
                cfg.REPORTS_DIR = orig_reports

    def test_v43_exhaustion_cap_ghost_and_armed_intrabar_trigger(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            contract = m.Contract(
                "ICICIBANK",
                "NSE_FO",
                "NSE_FO|ICICI_1400CE",
                "ICICIBANK26DEC1400CE",
                m.Side.CE,
                1400.0,
                date(2026, 12, 29),
                700,
                0.05,
            )

            class _SpyShadowLab:
                def __init__(self) -> None:
                    self.spawned: list[str] = []

                def spawn_blocked_ghost(self, **kwargs) -> None:
                    self.spawned.append(str(kwargs.get("filter_reason", "")))

            res = _StubRes(contract, cache_dir=rdir)
            t_end = datetime(2026, 12, 15, 11, 0, tzinfo=clock.IST)
            now = t_end + timedelta(seconds=1)

            def _opt_quote(ts: datetime) -> m.Quote:
                return m.Quote(
                    contract.instrument_key,
                    ts,
                    30.0,
                    29.90,
                    30.00,
                    vtt=50_000,
                    atp=29.50,
                    delta=0.52,
                    bid_depth=(
                        m.DepthLevel(29.90, 2500),
                        m.DepthLevel(29.85, 2500),
                        m.DepthLevel(29.80, 2500),
                    ),
                    ask_depth=(
                        m.DepthLevel(30.00, 2500),
                        m.DepthLevel(30.05, 2500),
                        m.DepthLevel(30.10, 2500),
                    ),
                )

            # 1) Exhaustion cap blocks >= MAX_ENTRY_VWAP_DIST_ATR when LIVE & spawns ghost
            md_ex = MarketDataStore()
            spy = _SpyShadowLab()
            bars_ex = []
            for i in range(26):
                bt = t_end - timedelta(minutes=5 * (25 - i))
                if i < 24:
                    px = 1380.0 + i * 0.4
                    bars_ex.append(
                        m.Bar("NSE_EQ|ICICI_EX", 5, bt, px - 0.5, px + 1.0, px - 1.0, px, 100_000)
                    )
                elif i == 24:
                    bars_ex.append(
                        m.Bar("NSE_EQ|ICICI_EX", 5, bt, 1390.0, 1392.0, 1389.0, 1391.0, 100_000)
                    )
                else:
                    bars_ex.append(
                        m.Bar("NSE_EQ|ICICI_EX", 5, bt, 1391.0, 1418.0, 1390.5, 1417.0, 250_000)
                    )
            md_ex.set_daily_levels("NSE_EQ|ICICI_EX", 1392.0, 1370.0, 1385.0, 1380.0)
            md_ex.seed_bars("NSE_EQ|ICICI_EX", 5, bars_ex)
            md_ex.on_tick(_opt_quote(now))
            strat_ex = StrategyEngine(
                md_ex, res, RiskManager(), reports_dir=rdir, shadow_lab=spy
            )
            orig_ex_mode = cfg.FILTER_ACTION.get("EXHAUSTION_EXTENDED", "SHADOW")
            cfg.FILTER_ACTION["EXHAUSTION_EXTENDED"] = "LIVE"
            try:
                ev_ex, sig_ex, _ = strat_ex.evaluate_bar_close(
                    "NSE_STOCK",
                    "ICICIBANK",
                    "NSE_EQ|ICICI_EX",
                    bars_ex[-1],
                    now,
                    True,
                    now,
                    {},
                )
            finally:
                cfg.FILTER_ACTION["EXHAUSTION_EXTENDED"] = orig_ex_mode
            self.assertIsNotNone(ev_ex)
            assert ev_ex is not None
            self.assertEqual(ev_ex.reason_code, "EXHAUSTION_EXTENDED")
            self.assertIsNone(sig_ex)
            self.assertIn("EXHAUSTION_EXTENDED", spy.spawned)

            # 2) LOW_VOL spawns Pillar B ghost
            md_lv = MarketDataStore()
            spy_lv = _SpyShadowLab()
            bars_lv = []
            for i in range(26):
                bt = t_end - timedelta(minutes=5 * (25 - i))
                if i < 25:
                    px = 1380.0 + i * 0.4
                    bars_lv.append(
                        m.Bar("NSE_EQ|ICICI_LV", 5, bt, px - 0.5, px + 1.0, px - 1.0, px, 100_000)
                    )
                else:
                    bars_lv.append(
                        m.Bar("NSE_EQ|ICICI_LV", 5, bt, 1390.0, 1395.0, 1389.5, 1394.5, 40_000)
                    )
            md_lv.set_daily_levels("NSE_EQ|ICICI_LV", 1391.0, 1370.0, 1385.0, 1380.0)
            md_lv.seed_bars("NSE_EQ|ICICI_LV", 5, bars_lv)
            md_lv.on_tick(_opt_quote(now))
            strat_lv = StrategyEngine(
                md_lv, res, RiskManager(), reports_dir=rdir, shadow_lab=spy_lv
            )
            ev_lv, sig_lv, _ = strat_lv.evaluate_bar_close(
                "NSE_STOCK",
                "ICICIBANK",
                "NSE_EQ|ICICI_LV",
                bars_lv[-1],
                now,
                True,
                now,
                {},
            )
            self.assertIsNotNone(ev_lv)
            assert ev_lv is not None
            self.assertEqual(ev_lv.reason_code, "LOW_VOL")
            self.assertIsNone(sig_lv)
            self.assertIn("LOW_VOL", spy_lv.spawned)

            # 3) Two-Stage ARMED -> FIRING intrabar trigger fires INTRABAR_EMA_PB
            md_ib = MarketDataStore()
            bars_ib = []
            for i in range(26):
                bt = t_end - timedelta(minutes=5 * (25 - i))
                if i < 25:
                    px = 1380.0 + i * 0.15
                    bars_ib.append(
                        m.Bar("NSE_EQ|ICICI_IB", 5, bt, px - 0.5, px + 1.5, px - 1.5, px, 100_000)
                    )
                else:
                    bars_ib.append(
                        m.Bar("NSE_EQ|ICICI_IB", 5, bt, 1383.8, 1384.5, 1382.0, 1383.4, 95_000)
                    )
            md_ib.seed_bars("NSE_EQ|ICICI_IB", 5, bars_ib)
            md_ib.on_tick(_opt_quote(now + timedelta(seconds=15)))
            strat_ib = StrategyEngine(md_ib, res, RiskManager(), reports_dir=rdir)
            armed = strat_ib.arm_from_closed_bar(
                "NSE_STOCK",
                "ICICIBANK",
                "NSE_EQ|ICICI_IB",
                bars_ib[-1],
                now,
                True,
                now,
            )
            self.assertIsNotNone(armed)
            assert armed is not None
            self.assertEqual(armed["setup_reason"], "INTRABAR_EMA_PB")
            self.assertEqual(armed["side"], m.Side.CE)

            t_fire = now + timedelta(seconds=15)
            q_break = m.Quote(
                "NSE_EQ|ICICI_IB",
                t_fire,
                armed["trigger_px"] + 0.5,
                armed["trigger_px"] + 0.4,
                armed["trigger_px"] + 0.6,
                ltq=500,
                vtt=200_000,
            )
            md_ib.on_tick(q_break)
            ev_ib, sig_ib, v_ib = strat_ib.evaluate_armed_intrabar_trigger(
                "NSE_STOCK",
                "ICICIBANK",
                "NSE_EQ|ICICI_IB",
                q_break,
                t_fire,
                True,
                t_fire,
                {},
            )
            self.assertIsNotNone(sig_ib)
            assert sig_ib is not None and v_ib is not None and ev_ib is not None
            self.assertTrue(v_ib.approved)
            self.assertEqual(sig_ib.setup_reason, "INTRABAR_EMA_PB")
            self.assertNotIn("NSE_EQ|ICICI_IB", strat_ib._armed_setups)

    def test_v43_pullback_limit_reversal_cancel(self) -> None:
        import daemon as daemon_mod

        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            orig_reports = cfg.REPORTS_DIR
            try:
                cfg.REPORTS_DIR = rdir
                d = daemon_mod.ExpansionDaemon(check_env_exists=False)
                prof = cfg.PROFILES["NSE_STOCK"]
                c = m.Contract(
                    "ICICIBANK",
                    "NSE_FO",
                    "NSE_FO|ICICI_PB_REV",
                    "ICICIBANK26DEC1400CE",
                    m.Side.CE,
                    1400.0,
                    date(2026, 12, 29),
                    700,
                    0.05,
                )
                d._symbol_to_ukey["ICICIBANK"] = "NSE_EQ|ICICI_U"
                t0 = datetime(2026, 12, 15, 10, 30, tzinfo=clock.IST)
                d.md.on_tick(m.Quote("NSE_EQ|ICICI_U", t0 - timedelta(seconds=60), 1404.0, 1403.9, 1404.1))
                d.md.on_tick(m.Quote("NSE_EQ|ICICI_U", t0 + timedelta(seconds=10), 1400.0, 1399.9, 1400.1))
                sig = m.Signal(
                    "NSE_STOCKS:ICICIBANK:CE:2026-12-15T10:30:00+05:30",
                    m.Lane.NSE_STOCKS,
                    "NSE_STOCK",
                    "ICICIBANK",
                    m.Side.CE,
                    t0,
                    1404.0,
                    6.0,
                    "EMA_PULLBACK",
                    c,
                    40.00,
                    0.52,
                    4.00,
                    1395.0,
                )
                d._enqueue_pullback_limit(sig, prof, 1, t0, [])
                d._manage_pending_pullbacks_on_tick(
                    m.Quote(c.instrument_key, t0 + timedelta(seconds=10), 38.90, 38.85, 38.95),
                    t0 + timedelta(seconds=10),
                )
                self.assertEqual(len(d.positions.open_positions), 0)
                self.assertNotIn(sig.signal_id, d._pending_pullbacks)
            finally:
                cfg.REPORTS_DIR = orig_reports


if __name__ == "__main__":
    unittest.main()
