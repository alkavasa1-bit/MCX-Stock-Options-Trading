"""Domain tests: strategy engine, setups, ADX/ER/VWAP/OFI gates, 3-rung exits, profit-lock & OFI shield."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import daemon as dmod
from core import clock
from core import config as cfg
from core import models as m
from core.pricing import compute_order_charges
from execution import exits
from execution.execution_engine import ExecutionEngine
from execution.position_manager import PositionManager
from execution.risk_manager import RiskManager
from feed.instrument_resolver import InstrumentResolver
from feed.market_data import MarketDataStore, analyze_orderbook
from shadow.shadow_evaluator import ShadowEvaluator
from shadow.shadow_lab import ShadowStrategyLab
from strategy.strategy_engine import StrategyEngine

PKG_DIR = Path(__file__).resolve().parent.parent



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


def _make_contract(
    symbol: str = "RELIANCE", exchange: str = "NSE_FO", side: m.Side = m.Side.CE
) -> m.Contract:
    return m.Contract(
        symbol=symbol,
        exchange=exchange,
        instrument_key=f"{exchange}|OPT_{symbol}_{side.value}",
        trading_symbol=f"{symbol} 2500 {side.value}",
        side=side,
        strike=2500.0,
        expiry=date(2026, 12, 31),
        lot_size=500,
        tick_size=0.05,
    )


class TestPhase1PurgeAndRouting(unittest.TestCase):
    def test_phase1_config_invariants_and_universe_purge(self) -> None:
        cfg.validate_config(check_env_exists=False)
        self.assertEqual(cfg.STRATEGY_VERSION, "v4.4")
        self.assertEqual(len(cfg.STOCK_UNIVERSE), 9)
        for purged in ("SBIN", "HAL", "HINDALCO", "TCS"):
            self.assertNotIn(purged, cfg.STOCK_UNIVERSE)
            self.assertFalse(hasattr(cfg, "SYMBOL_HARD_TARGET_PTS"))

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
                "SPRD_TIGHT_SHADOW",
            },
        )

        # Paper data-collection lane loss caps
        self.assertEqual(cfg.PROFILES["CRUDEOIL"].max_daily_loss_rs, 20_000.0)
        self.assertEqual(cfg.PROFILES["NATGASMINI"].max_daily_loss_rs, 15_000.0)
        self.assertEqual(cfg.PROFILES["NSE_STOCK"].max_daily_loss_rs, 30_000.0)

        # Windows, tick confirm, NATGASMINI risk floor, and v4.4 caps/floors
        self.assertEqual(cfg.PROFILES["CRUDEOIL"].entry_start_hhmm, 1330)
        self.assertEqual(cfg.PROFILES["CRUDEOIL"].consec_loss_limit, 5)
        self.assertEqual(cfg.PROFILES["NATGASMINI"].min_trade_risk_rs, 450.0)
        self.assertEqual(cfg.PROFILES["NSE_STOCK"].entry_start_hhmm, 930)
        self.assertEqual(cfg.PROFILES["NSE_STOCK"].max_trades_per_symbol_day, 10)
        self.assertAlmostEqual(cfg.PROFILES["NSE_STOCK"].rung1_floor_r, 0.30, places=2)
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
            {"PDHL_5M", "DONCHIAN_5M", "FAILED_BO_REV", "EMA_PULLBACK", "VWAP_RECLAIM_REV"},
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
                    lo = 1608.0 if i == 20 else px - 2.0
                    bars.append(
                        m.Bar(
                            "NSE_EQ|BHARTI",
                            5,
                            bt,
                            px + 1.0,
                            px + 2.0,
                            lo,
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
            md.quotes["NSE_EQ|BHARTI"] = m.Quote("NSE_EQ|BHARTI", now, bars[-1].close, bars[-1].close, bars[-1].close)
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
            md.quotes["NSE_EQ|REL_D"] = m.Quote("NSE_EQ|REL_D", now, bars_don[-1].close, bars_don[-1].close, bars_don[-1].close)
            prof_no_don = replace(
                cfg.PROFILES["NSE_STOCK"],
                allowed_setups=("PDHL_5M", "FAILED_BO_REV", "EMA_PULLBACK", "VWAP_RECLAIM_REV"),
            )
            with patch.dict(cfg.PROFILES, {"NSE_STOCK": prof_no_don}):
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
            nse_prof_no_don = replace(
                nse_prof,
                allowed_setups=("PDHL_5M", "FAILED_BO_REV", "EMA_PULLBACK", "VWAP_RECLAIM_REV"),
            )
            dh_nse, dl_nse = md.donchian_levels("NSE_EQ|HDFC_MF", 5, nse_prof.breakout_lookback)
            assert snap_nse.prev_bar is not None
            self.assertEqual(
                strat._detect_donchian(bars_nse[-1], snap_nse, dh_nse, dl_nse),
                m.Side.CE,
            )
            res_nse = strat._detect_eligible_setup(
                nse_prof_no_don, "HDFCBANK", bars_nse[-1], snap_nse.prev_bar, snap_nse, dh_nse, dl_nse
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
        prof = replace(cfg.PROFILES["NSE_STOCK"], max_daily_loss_rs=7_500.0)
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
                md.quotes[ukey] = m.Quote(ukey, now, bars[-1].close, bars[-1].close, bars[-1].close)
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
            with patch.dict(
                cfg.FILTER_ACTION_BY_PROFILE["NSE_STOCK"], {"IV_SPIKE_PRE5M": "LIVE"}
            ):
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
            md_ex.quotes["NSE_EQ|ICICI_EX"] = m.Quote("NSE_EQ|ICICI_EX", now, bars_ex[-1].close, bars_ex[-1].close, bars_ex[-1].close)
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
            md_lv.quotes["NSE_EQ|ICICI_LV"] = m.Quote("NSE_EQ|ICICI_LV", now, bars_lv[-1].close, bars_lv[-1].close, bars_lv[-1].close)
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
            md_ib.quotes["NSE_EQ|ICICI_IB"] = m.Quote("NSE_EQ|ICICI_IB", now, bars_ib[-1].close, bars_ib[-1].close, bars_ib[-1].close)
            md_ib.on_tick(_opt_quote(now + timedelta(seconds=15)))
            strat_ib = StrategyEngine(md_ib, res, RiskManager(), reports_dir=rdir)
            with patch.object(cfg, "ARMED_INTRABAR_ENABLED", True):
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


class TestTradeFlowAuditFixes(unittest.TestCase):
    def test_adx14_is_ready_by_warmup_bar_25_no_zero_blind_spot(self) -> None:
        md = MarketDataStore()
        t0 = datetime(2026, 12, 14, 9, 15, 0, tzinfo=clock.IST)
        bars = [
            m.Bar(
                "NSE_EQ|REL",
                5,
                t0 + timedelta(minutes=5 * i),
                2500.0 + i * 2.0,
                2504.0 + i * 2.0,
                2499.0 + i * 2.0,
                2503.0 + i * 2.0,
                1000.0,
            )
            for i in range(25)
        ]
        md.seed_bars("NSE_EQ|REL", 5, bars)
        snap = md.snapshot("NSE_EQ|REL", 5)
        self.assertGreater(snap.adx14, 0.0)

    def test_dynamic_ofi_shield_protects_mid_zone_g2r(self) -> None:
        # Below 0.45R or with executable_bid below BE must NOT trigger red exit
        stage_low, _ = exits.compute_dynamic_microstructure_floor(
            entry_fill=100.0,
            confirmed_peak_bid=104.0,
            be_buf_pts=0.50,
            tick_size=0.05,
            active_rung=0,
            prev_floor=90.0,
            ofi_z=-2.1,
            micro_skew_avg=-0.20,
            top3_flow_ratio=0.45,
            mfe_r=0.40,
            executable_bid=102.0,
        )
        self.assertIsNone(stage_low)
        stage_thin, _ = exits.compute_dynamic_microstructure_floor(
            entry_fill=100.0,
            confirmed_peak_bid=105.5,
            be_buf_pts=0.50,
            tick_size=0.05,
            active_rung=0,
            prev_floor=90.0,
            ofi_z=-2.1,
            micro_skew_avg=-0.20,
            top3_flow_ratio=0.45,
            mfe_r=0.55,
            executable_bid=99.0,
        )
        self.assertIsNone(stage_thin)
        stage, floor = exits.compute_dynamic_microstructure_floor(
            entry_fill=100.0,
            confirmed_peak_bid=105.5,
            be_buf_pts=0.50,
            tick_size=0.05,
            active_rung=0,
            prev_floor=90.0,
            ofi_z=-2.1,
            micro_skew_avg=-0.20,
            top3_flow_ratio=0.45,
            mfe_r=0.55,
            executable_bid=101.0,
        )
        self.assertEqual(stage, "STAGE1_OFI_SHIELD")
        self.assertAlmostEqual(floor, 100.50, places=2)

    def test_missing_underlying_does_not_suppress_real_option_crash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pm = PositionManager(reports_dir=Path(tmp))
            c = _make_contract()
            t0 = datetime(2026, 12, 14, 10, 0, 0, tzinfo=clock.IST)
            sig = m.Signal(
                signal_id="SIG1",
                lane=m.Lane.NSE_STOCKS,
                profile_key="NSE_STOCK",
                symbol="RELIANCE",
                side=m.Side.CE,
                bar_ts=t0,
                underlying_price=2500.0,
                atr_value=10.0,
                setup_reason="PDHL_5M",
                contract=c,
                signal_ask=100.0,
                delta_used=0.55,
                opt_risk_pts=10.0,
                underlying_sl=2485.0,
            )
            fill = m.FillEvent(
                order_id="O1",
                client_tag="SIG1",
                lane=m.Lane.NSE_STOCKS,
                symbol="RELIANCE",
                contract=c,
                order_side=m.OrderSide.BUY,
                filled_lots=1,
                fill_price=100.0,
                charges_inr=50.0,
                fill_ts=t0,
            )
            pos = pm.open_position(sig, fill)
            # Option crashes to 4.0 (<5% of 100) while underlying quote is missing
            # (underlying_ltp=0.0).
            # Must NOT be suppressed as a micro-stub glitch!
            rsn = pm.on_tick(pos.trade_id, 4.0, 0.0, t0 + timedelta(seconds=5))
            self.assertEqual(rsn, "EXIT_OPT_SL")

    def test_count_underlying_breach_false_prevents_double_count(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pm = PositionManager(reports_dir=Path(tmp))
            c = _make_contract()
            t0 = datetime(2026, 12, 14, 10, 0, 0, tzinfo=clock.IST)
            sig = m.Signal(
                signal_id="SIG2",
                lane=m.Lane.NSE_STOCKS,
                profile_key="NSE_STOCK",
                symbol="RELIANCE",
                side=m.Side.CE,
                bar_ts=t0,
                underlying_price=2500.0,
                atr_value=10.0,
                setup_reason="PDHL_5M",
                contract=c,
                signal_ask=100.0,
                delta_used=0.55,
                opt_risk_pts=10.0,
                underlying_sl=2485.0,
            )
            fill = m.FillEvent(
                order_id="O2",
                client_tag="SIG2",
                lane=m.Lane.NSE_STOCKS,
                symbol="RELIANCE",
                contract=c,
                order_side=m.OrderSide.BUY,
                filled_lots=1,
                fill_price=100.0,
                charges_inr=50.0,
                fill_ts=t0,
            )
            pos = pm.open_position(sig, fill)
            pos.u_sl_breach_ticks = 1
            rsn = pm.on_tick(
                pos.trade_id,
                95.0,
                2484.0,
                t0 + timedelta(seconds=5),
                count_underlying_breach=False,
            )
            self.assertIsNone(rsn)
            self.assertEqual(pos.u_sl_breach_ticks, 1)

    def test_strategy_per_underlying_staleness_and_adx_zero_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            md = MarketDataStore()
            res = InstrumentResolver()
            risk = RiskManager()
            se = StrategyEngine(md, res, risk, reports_dir=Path(tmp))
            now = datetime(2026, 12, 14, 10, 15, 0, tzinfo=clock.IST)
            ukey = "NSE_EQ|REL"
            md.ensure_series(ukey, 5)
            for i in range(26):
                bts = now - timedelta(minutes=5 * (26 - i))
                md.seed_bars(
                    ukey,
                    5,
                    [m.Bar(ukey, 5, bts, 2500.0, 2505.0, 2498.0, 2502.0, 1000.0)],
                )
            # Underlying quote is stale (60s old) even though global last_tick_ts is
            # fresh (1s old)
            md.quotes[ukey] = m.Quote(
                ukey, now - timedelta(seconds=60), 2510.0, 2509.5, 2510.5
            )
            bar = m.Bar(
                ukey,
                5,
                now - timedelta(minutes=5),
                2502.0,
                2512.0,
                2501.0,
                2511.0,
                2000.0,
            )
            ev, sig, _ = se.evaluate_bar_close(
                "NSE_STOCK",
                "RELIANCE",
                ukey,
                bar,
                now,
                ws_connected=True,
                last_tick_ts=now - timedelta(seconds=1),
                open_positions={},
            )
            if ev is None:
                self.fail("expected DecisionEvent")
            self.assertEqual(ev.reason_code, "FEED_STALE")
            self.assertIsNone(sig)

    def test_account_daily_loss_scales_as_8pct_of_rolling_capital(self) -> None:
        from datetime import date
        from unittest.mock import patch
        from execution.risk_manager import RiskManager

        rm = RiskManager()
        pct = float(cfg.ACCOUNT_MAX_DAILY_LOSS_PCT)
        self.assertAlmostEqual(
            rm.rolling_capital_rs(), cfg.ACCOUNT_CAPITAL_RS, places=2
        )
        self.assertAlmostEqual(
            rm.effective_account_max_daily_loss_rs(),
            round(cfg.ACCOUNT_CAPITAL_RS * pct, 2),
            places=2,
        )

        rm.set_prior_realized_pnl(-23_388.89)
        self.assertAlmostEqual(rm.rolling_capital_rs(), 126_611.11, places=2)
        self.assertAlmostEqual(
            rm.effective_account_max_daily_loss_rs(), round(126_611.11 * pct, 2), places=2
        )

        rm.set_prior_realized_pnl(50_000.0)
        self.assertAlmostEqual(rm.rolling_capital_rs(), 200_000.0, places=2)
        self.assertAlmostEqual(
            rm.effective_account_max_daily_loss_rs(), round(200_000.0 * pct, 2), places=2
        )

        rm.reset_for_day(date(2026, 12, 15))
        rm._lane_pnl["MCX_CRUDE"] = 10_000.0
        rm.reset_for_day(date(2026, 12, 16))
        self.assertAlmostEqual(rm.rolling_capital_rs(), 210_000.0, places=2)
        self.assertAlmostEqual(
            rm.effective_account_max_daily_loss_rs(), round(210_000.0 * pct, 2), places=2
        )

        # Explicit test override on cfg.ACCOUNT_MAX_DAILY_LOSS_RS is still honored
        with patch.object(cfg, "ACCOUNT_MAX_DAILY_LOSS_RS", 3000.0):
            self.assertAlmostEqual(
                rm.effective_account_max_daily_loss_rs(), 3000.0, places=2
            )


class TestTitaniumParity(unittest.TestCase):

    def test_two_tick_confirmed_peak_and_micro_stub_catastrophic_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pm = PositionManager(reports_dir=Path(td))
            c = m.Contract(
                "RELIANCE",
                "NSE_FO",
                "NSE_FO|R1",
                "REL1400CE",
                m.Side.CE,
                1400.0,
                date(2026, 12, 29),
                500,
                0.05,
            )
            now = datetime(2026, 12, 7, 10, 30)
            sig = m.Signal(
                "S1",
                m.Lane.NSE_STOCKS,
                "NSE_STOCK",
                "RELIANCE",
                m.Side.CE,
                now,
                1403.0,
                6.0,
                "PDHL_15M",
                c,
                32.0,
                0.55,
                5.0,
                1394.0,
            )
            fill = m.FillEvent(
                "O1",
                "TAG1",
                m.Lane.NSE_STOCKS,
                "RELIANCE",
                c,
                m.OrderSide.BUY,
                1,
                32.0,
                45.0,
                now,
            )
            pos = pm.open_position(sig, fill)

            # Single-tick spoof spike to 38.0 (1.2R) followed by drop back to 32.10 must
            # NOT arm Stage 1/2!
            self.assertIsNone(
                pm.on_tick(pos.trade_id, 38.0, 1405.0, now + timedelta(seconds=1))
            )
            self.assertEqual(pos.active_rung, 0)
            self.assertEqual(pos.peak_bid, 32.0)

            # Single-tick micro-stub bid glitch (0.05) when underlying is healthy (1404
            # > 1394) must NOT stop out!
            self.assertIsNone(
                pm.on_tick(pos.trade_id, 0.05, 1404.0, now + timedelta(seconds=2))
            )
            self.assertEqual(pos.sl_breach_ticks, 0)

            # Two consecutive ticks at 36.0 -> confirmed peak = 36.0 -> arms Stage 1/2!
            self.assertIsNone(
                pm.on_tick(pos.trade_id, 36.0, 1409.0, now + timedelta(seconds=3))
            )
            self.assertIsNone(
                pm.on_tick(pos.trade_id, 36.2, 1409.5, now + timedelta(seconds=4))
            )
            self.assertGreaterEqual(pos.active_rung, 1)
            self.assertGreater(pos.current_opt_sl, pos.entry_fill)

            # Genuine catastrophic option drop (<= 32 - 1.35*5 = 25.25, NOT a
            # micro-stub) exits immediately!
            pos2 = pm.open_position(sig, fill)
            rsn = pm.on_tick(pos2.trade_id, 25.0, 1400.0, now + timedelta(seconds=5))
            self.assertEqual(rsn, "EXIT_OPT_SL")

    def test_dead_trade_guard_and_day_profit_lock_and_stepdown(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pm = PositionManager(reports_dir=Path(td))
            c = m.Contract(
                "CRUDEOIL",
                "MCX_FO",
                "MCX_FO|C1",
                "CRUDE6000CE",
                m.Side.CE,
                6000.0,
                date(2026, 12, 24),
                100,
                0.10,
            )
            now = datetime(2026, 12, 7, 18, 0)
            sig = m.Signal(
                "S2",
                m.Lane.MCX_CRUDE,
                "CRUDEOIL",
                "CRUDEOIL",
                m.Side.CE,
                now,
                6010.0,
                20.0,
                "PDHL_15M",
                c,
                150.0,
                0.55,
                20.0,
                5982.0,
            )
            fill = m.FillEvent(
                "O2",
                "TAG2",
                m.Lane.MCX_CRUDE,
                "CRUDEOIL",
                c,
                m.OrderSide.BUY,
                1,
                150.0,
                45.0,
                now,
            )
            pos = pm.open_position(sig, fill)

            # Confirm the configured hold period and loss threshold before cutting the
            # trade.
            for _ in range(cfg.PROFILES["CRUDEOIL"].dead_trade_max_bars - 1):
                self.assertIsNone(pm.on_5m_bar_close(pos.trade_id, 142.0))
            self.assertEqual(pm.on_5m_bar_close(pos.trade_id, 142.0), "EXIT_DEAD_TRADE")

        # Day Profit Lock: booked peak Rs 8,000 (floor 65% = Rs 5,200), then lose Rs
        # 3,000 -> Rs 5,000 <= 5,200 -> LOCKED
        from dataclasses import replace

        rm = RiskManager()
        prof = replace(
            cfg.PROFILES["CRUDEOIL"], day_lock_start_rs=4_500.0, day_lock_keep_pct=0.65
        )
        t1 = m.ClosedTrade(
            "T1",
            m.Lane.MCX_CRUDE,
            "CRUDEOIL",
            "CRUDEOIL",
            "K1",
            "C1",
            m.Side.CE,
            100,
            1,
            now,
            now + timedelta(minutes=20),
            150.0,
            230.0,
            20.0,
            "EXIT_PROFIT_LOCK",
            8080.0,
            80.0,
            8000.0,
            4.0,
            4.2,
            0.0,
            4,
            2,
        )
        t2 = m.ClosedTrade(
            "T2",
            m.Lane.MCX_CRUDE,
            "CRUDEOIL",
            "CRUDEOIL",
            "K1",
            "C1",
            m.Side.CE,
            100,
            1,
            now + timedelta(minutes=30),
            now + timedelta(minutes=50),
            150.0,
            120.0,
            20.0,
            "EXIT_OPT_SL",
            -2920.0,
            80.0,
            -3000.0,
            -1.5,
            0.1,
            -1.5,
            2,
            0,
        )
        rm.record_closed_trade(t1, prof)
        rm.record_closed_trade(t2, prof)
        verdict = rm.evaluate(sig, prof, {}, 80.0, now + timedelta(hours=2))
        self.assertFalse(verdict.approved)
        self.assertEqual(verdict.reason_code, "DAY_PROFIT_LOCK")

    def test_orderbook_spoof_and_evaporating_bid_detection(self) -> None:
        now = datetime(2026, 12, 7, 10, 30)
        # Deep book bullish (total 5000 vs 2000 = 2.5x >= 1.25) while top-3 is
        # seller-heavy (300 vs 1500 = 0.20 <= 0.65)
        spoof_q = m.Quote(
            "NSE_FO|X",
            now,
            30.0,
            29.95,
            30.05,
            bid_depth=(
                m.DepthLevel(29.95, 100),
                m.DepthLevel(29.90, 100),
                m.DepthLevel(29.85, 100),
                m.DepthLevel(29.80, 2500),
                m.DepthLevel(29.75, 2200),
            ),
            ask_depth=(
                m.DepthLevel(30.05, 500),
                m.DepthLevel(30.10, 500),
                m.DepthLevel(30.15, 500),
                m.DepthLevel(30.20, 250),
                m.DepthLevel(30.25, 250),
            ),
        )
        flow = analyze_orderbook(spoof_q)
        self.assertTrue(flow.has_depth)
        self.assertTrue(flow.is_evaporating_bid)

    @patch.object(dmod, "send_desktop_alert")
    def test_feed_pause_30s_circuit_breaker(self, alert) -> None:
        d = dmod.ExpansionDaemon(check_env_exists=False)
        t0 = datetime(2026, 12, 7, 10, 30, 0, tzinfo=dmod.IST)  # Monday market hours
        d.feed.connected = True
        self.assertFalse(d.update_feed_pause_guard(t0))
        alert.assert_not_called()
        d.feed.last_tick_ts = t0
        self.assertFalse(d.update_feed_pause_guard(t0 + timedelta(seconds=5)))

        # Stale > 30s -> auto-pause
        self.assertTrue(d.update_feed_pause_guard(t0 + timedelta(seconds=35)))
        self.assertTrue(d.feed_paused)

        # Pre-open warmup (08:56 IST) must NOT arm FEED_STALE before live 09:00 ticks
        # start
        t_pre = datetime(2026, 12, 7, 8, 56, 0, tzinfo=dmod.IST)
        d.feed.last_tick_ts = t_pre - timedelta(seconds=45)
        self.assertFalse(d.update_feed_pause_guard(t_pre))
        self.assertFalse(d.feed_paused)

        # Fresh tick returns -> auto-resume
        d.feed.last_tick_ts = t0 + timedelta(seconds=40)
        self.assertFalse(d.update_feed_pause_guard(t0 + timedelta(seconds=41)))
        self.assertFalse(d.feed_paused)

        # Identical loop errors are throttled within cooldown
        self.assertTrue(
            d._send_throttled_error_alert(
                "MCX Watchdog Error", "boom", cooldown_sec=300.0
            )
        )
        self.assertFalse(
            d._send_throttled_error_alert(
                "MCX Watchdog Error", "boom", cooldown_sec=300.0
            )
        )
        self.assertTrue(callable(dmod.clock.is_eia_flatten_window))

    def test_three_pillar_shadow_lab_and_6_exit_variants(self) -> None:
        from shadow.shadow_lab import ShadowStrategyLab, summarize_shadow_ghosts

        # Exercise the supported 15-minute configuration for the seeded 15-minute bars.
        profiles = {
            k: replace(cfg.PROFILES[k], signal_timeframe_min=15)
            for k in ("NSE_STOCK", "CRUDEOIL")
        }
        with patch.dict(cfg.PROFILES, profiles), tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            lab = ShadowStrategyLab(reports_dir=rdir)
            md = MarketDataStore()
            res = InstrumentResolver(cache_dir=rdir)
            exp = date(2026, 12, 24)
            res.load_records(
                [
                    {
                        "segment": "MCX_FO",
                        "instrument_type": "CE",
                        "instrument_key": "MCX_FO|C6000CE",
                        "trading_symbol": "CRUDE26DEC6000CE",
                        "asset_symbol": "CRUDEOIL",
                        "expiry": "2026-12-24",
                        "strike_price": 6000.0,
                        "lot_size": 100,
                        "tick_size": 0.10,
                    },
                    {
                        "segment": "MCX_FO",
                        "instrument_type": "CE",
                        "instrument_key": "MCX_FO|NG250CE",
                        "trading_symbol": "NATGASMINI26DEC250CE",
                        "asset_symbol": "NATGASMINI",
                        "expiry": "2026-12-24",
                        "strike_price": 250.0,
                        "lot_size": 250,
                        "tick_size": 0.05,
                    },
                    {
                        "segment": "NSE_FO",
                        "instrument_type": "CE",
                        "instrument_key": "NSE_FO|REL1400CE",
                        "trading_symbol": "RELIANCE26DEC1400CE",
                        "asset_symbol": "RELIANCE",
                        "expiry": "2026-12-24",
                        "strike_price": 1400.0,
                        "lot_size": 500,
                        "tick_size": 0.05,
                    },
                ]
            )
            c = m.Contract(
                "CRUDEOIL",
                "MCX_FO",
                "MCX_FO|C6000CE",
                "CRUDE26DEC6000CE",
                m.Side.CE,
                6000.0,
                exp,
                100,
                0.10,
            )
            now = datetime(2026, 12, 7, 18, 0, tzinfo=dmod.IST)
            q = m.Quote(
                c.instrument_key,
                now,
                120.0,
                119.8,
                120.2,
                bid_depth=(m.DepthLevel(119.8, 1),),
                ask_depth=(m.DepthLevel(120.2, 1),),
                vtt=50_000,
                delta=0.55,
            )
            md.quotes[c.instrument_key] = q

            # Pillar A (MCX CRUDEOIL): MCX_ASIA_RANGE_BO — breaks Asia/Europe
            # 09:00-17:30 high during US open (18:00 winter)
            md.ensure_series("MCX_FO|CRUDEFUT", 15, 9, 21)
            bars = []
            for i in range(18):
                bt = datetime(2026, 12, 7, 13, 0, tzinfo=dmod.IST) + timedelta(
                    minutes=15 * i
                )
                px = 6000.0 + (i % 3) * 2.0
                bars.append(
                    m.Bar(
                        "MCX_FO|CRUDEFUT", 15, bt, px - 2.0, 6012.0, 5990.0, px, 1000.0
                    )
                )
            md.seed_bars("MCX_FO|CRUDEFUT", 15, bars, 9, 21)
            bo_bar = m.Bar(
                "MCX_FO|CRUDEFUT", 15, now, 6008.0, 6040.0, 6006.0, 6038.0, 2200.0
            )
            md._series[("MCX_FO|CRUDEFUT", 15)].bars.append(bo_bar)
            # Pillar A alternative strategies are physically purged
            self.assertFalse(hasattr(lab, "evaluate_alternative_strategies"))

            # Pillar B: Blocked-filter Ghost (remains active for EVAPORATING_BID /
            # OPT_BELOW_ATP audit)
            ghost = lab.spawn_blocked_ghost(
                "EVAPORATING_BID",
                "CRUDEOIL",
                "CRUDEOIL",
                m.Side.CE,
                now,
                6038.0,
                20.0,
                c,
                q,
                now,
            )
            if ghost is None:
                self.fail("expected ShadowPosition ghost")
            self.assertEqual(ghost.tag, "GHOST:EVAPORATING_BID")

            # Live ticks push Crude ghost into profit then flatten all at EOD
            lab.on_tick(c.instrument_key, 138.0, 6050.0, now + timedelta(minutes=5))
            lab.on_tick(c.instrument_key, 139.0, 6052.0, now + timedelta(minutes=6))
            flat_time = now + timedelta(minutes=15)
            md.quotes[c.instrument_key] = m.Quote(
                c.instrument_key,
                flat_time,
                138.5,
                138.0,
                139.0,
                bid_depth=(m.DepthLevel(138.0, 1),),
            )
            n_flat = lab.flatten_all("EXIT_EOD", md, flat_time)
            self.assertEqual(n_flat, 1)

            ghost_sum = summarize_shadow_ghosts(rdir)
            self.assertIn("GHOST:EVAPORATING_BID", ghost_sum)
            self.assertGreater(ghost_sum["GHOST:EVAPORATING_BID"]["net_pnl_inr"], 0.0)

            # Pillar C: 2-variant exit counterfactuals (V0_BASELINE & V1_CLASSIC_3RUNG)
            ev = ShadowEvaluator(reports_dir=rdir)
            ct = m.ClosedTrade(
                "T_SH2",
                m.Lane.MCX_CRUDE,
                "CRUDEOIL",
                "CRUDEOIL",
                c.instrument_key,
                c.trading_symbol,
                m.Side.CE,
                100,
                1,
                now,
                now + timedelta(minutes=20),
                120.0,
                130.0,
                15.0,
                "EXIT_EOD",
                1000.0,
                80.0,
                920.0,
                0.61,
                1.5,
                -0.2,
                4,
                1,
                tick_trail=(
                    ((now + timedelta(minutes=2)).isoformat(), 132.0, 6040.0),
                    ((now + timedelta(minutes=4)).isoformat(), 134.0, 6045.0),
                    ((now + timedelta(minutes=6)).isoformat(), 142.0, 6060.0),
                    ((now + timedelta(minutes=8)).isoformat(), 143.0, 6062.0),
                    ((now + timedelta(minutes=10)).isoformat(), 125.0, 6025.0),
                ),
            )
            out = ev.evaluate_closed_trade(ct)
            variants = out["variants"]
            if not isinstance(variants, dict):
                self.fail("expected variants dict")
            self.assertEqual(
                set(variants.keys()),
                {
                    "V0_BASELINE",
                    "V1_CLASSIC_3RUNG",
                    "V2_CRUDE_TIGHT_3RUNG",
                    "V3_RUNG15_LOCK",
                },
            )
            self.assertEqual(len(variants), 4)

    def test_v3_rung15_lock_captures_green_on_085r_to_be_reversal(self) -> None:
        """Reproduces the 0.87R M&M reversal shape (entry=63.50, 1R=4.90, 2-tick peak=67.75):
        V3_RUNG15_LOCK locks the +0.45R floor (65.70) and exits green on the 65.50 pullback,
        while V1_CLASSIC_3RUNG stays on the +0.20R Rung 1 floor (64.50) and slips red on 63.50.
        """
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            ev = ShadowEvaluator(reports_dir=rdir)
            t0 = datetime(2026, 12, 17, 13, 15, tzinfo=dmod.IST)
            ct = m.ClosedTrade(
                "T_MM_R15",
                m.Lane.NSE_STOCKS,
                "NSE_STOCK",
                "M&M",
                "NSE_FO|MM3600CE",
                "M&M26DEC3600CE",
                m.Side.CE,
                200,
                2,
                t0,
                t0 + timedelta(minutes=10),
                63.50,
                63.50,
                4.90,
                "EXIT_RUNG1_FLOOR",
                0.0,
                160.0,
                -160.0,
                -0.0816,
                0.8673,
                -0.10,
                2,
                1,
                tick_trail=(
                    ((t0 + timedelta(minutes=1)).isoformat(), 67.75, 3620.0),
                    ((t0 + timedelta(minutes=2)).isoformat(), 67.75, 3620.0),
                    ((t0 + timedelta(minutes=3)).isoformat(), 65.50, 3610.0),
                    ((t0 + timedelta(minutes=4)).isoformat(), 63.50, 3600.0),
                ),
            )
            out = ev.evaluate_closed_trade(ct)
            variants = out["variants"]
            self.assertIsInstance(variants, dict)
            v1 = variants["V1_CLASSIC_3RUNG"]
            v3 = variants["V3_RUNG15_LOCK"]
            self.assertEqual(v1["exit_reason"], "EXIT_RUNG1_FLOOR")
            self.assertLess(float(v1["net_pnl_inr"]), 0.0)
            self.assertEqual(v3["exit_reason"], "EXIT_RUNG15_FLOOR")
            self.assertAlmostEqual(float(v3["exit_price"]), 65.45, places=2)
            self.assertGreater(float(v3["net_pnl_inr"]), 500.0)

    def test_zero_lag_microstructure_ofi_tape_microprice_and_exchange_atp(self) -> None:
        md = MarketDataStore()
        ukey = "MCX_FO|CRUDEFUT"
        md.ensure_series(ukey, 15, 9, 21)
        t0 = datetime(2026, 12, 7, 10, 0, 0, tzinfo=dmod.IST)
        for i in range(12):
            px = 6000.0 + i * 0.5
            q = m.Quote(
                ukey,
                t0 + timedelta(seconds=i * 2),
                ltp=px + 0.1,
                bid=px,
                ask=px + 0.1,
                ltq=50 + i * 10,
                atp=5995.0,
                vtt=1000 + i * 60,
                oi=10000 + i * 25,
                iv=28.5,
                tbq=5000,
                tsq=1200,
                bid_depth=(m.DepthLevel(px, 400 + i * 80),),
                ask_depth=(m.DepthLevel(px + 0.1, 100),),
            )
            md.on_tick(q)
        ms = md.microstructure(ukey)
        self.assertGreater(ms.ofi_z, 0.5)
        self.assertGreater(ms.tape_delta_60s, 0.0)
        self.assertGreater(ms.micro_skew_avg, 0.2)
        self.assertAlmostEqual(ms.atp, 5995.0, places=2)
        self.assertAlmostEqual(md.snapshot(ukey, 15).vwap, 5995.0, places=2)

    def test_dynamic_microstructure_ofi_exit_and_iv_crush_stall(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pm = PositionManager(reports_dir=Path(td))
            c = m.Contract(
                "CRUDEOIL",
                "MCX_FO",
                "MCX_FO|C1",
                "CRUDE6000CE",
                m.Side.CE,
                6000.0,
                date(2026, 12, 24),
                100,
                0.10,
            )
            now = datetime(2026, 12, 7, 18, 0, tzinfo=dmod.IST)
            sig = m.Signal(
                "S_OFI",
                m.Lane.MCX_CRUDE,
                "CRUDEOIL",
                "CRUDEOIL",
                m.Side.CE,
                now,
                6010.0,
                20.0,
                "PDHL_15M",
                c,
                100.0,
                0.55,
                20.0,
                5982.0,
            )
            fill = m.FillEvent(
                "O_OFI",
                "TAG_OFI",
                m.Lane.MCX_CRUDE,
                "CRUDEOIL",
                c,
                m.OrderSide.BUY,
                1,
                100.0,
                45.0,
                now,
            )
            pos = pm.open_position(sig, fill)

            # At +1.0R (120.0), OFI exhaustion must NOT choke an early trade before
            # +1.50R
            self.assertIsNone(
                pm.on_tick(pos.trade_id, 120.0, 6040.0, now + timedelta(seconds=1))
            )
            self.assertIsNone(
                pm.on_tick(pos.trade_id, 120.5, 6041.0, now + timedelta(seconds=2))
            )
            self.assertGreaterEqual(pos.active_rung, 1)

            class _MockMicro:
                ofi_z = -2.2
                micro_skew_avg = -0.30
                top3_flow_ratio = 0.40
                iv = 30.0

            self.assertIsNone(
                pm.on_tick(
                    pos.trade_id,
                    119.5,
                    6039.0,
                    now + timedelta(seconds=3),
                    opt_micro=_MockMicro(),
                )
            )
            self.assertNotEqual(pos.exit_stage, "STAGE2_OFI_LOCK")

            # Once extended to +1.50R (130.0 -> 130.5), Stage 2 + OFI exhaustion locks
            # 85% (100 + 25.5 = 125.5)
            self.assertIsNone(
                pm.on_tick(pos.trade_id, 130.0, 6060.0, now + timedelta(seconds=4))
            )
            self.assertIsNone(
                pm.on_tick(pos.trade_id, 130.5, 6061.0, now + timedelta(seconds=5))
            )
            self.assertEqual(pos.active_rung, 2)
            floor_before_ofi = pos.current_opt_sl

            self.assertIsNone(
                pm.on_tick(
                    pos.trade_id,
                    129.0,
                    6058.0,
                    now + timedelta(seconds=6),
                    opt_micro=_MockMicro(),
                )
            )
            self.assertEqual(pos.exit_stage, "STAGE2_OFI_LOCK")
            self.assertGreater(pos.current_opt_sl, floor_before_ofi)
            self.assertAlmostEqual(pos.current_opt_sl, 125.5, places=1)

            rsn = None
            for s in range(7, 11):
                rsn = pm.on_tick(
                    pos.trade_id,
                    125.0,
                    6050.0,
                    now + timedelta(seconds=s),
                    opt_micro=_MockMicro(),
                )
                if rsn:
                    break
            self.assertEqual(rsn, "EXIT_OFI_PROFIT_LOCK")

            pos2 = pm.open_position(sig, fill)
            pos2.entry_iv = 30.0
            self.assertIsNone(pm.on_5m_bar_close(pos2.trade_id, 100.5, live_iv=29.0))
            self.assertEqual(
                pm.on_5m_bar_close(pos2.trade_id, 100.5, live_iv=26.5),
                "EXIT_IV_CRUSH_STALL",
            )


class TestClockGuardsAndTelemetry(unittest.TestCase):
    # =========================================================================
    # PHASE 1: RELIABILITY, FEED HARDENING, ESCAPING & LOCKFILE
    # =========================================================================
    def test_5m_clock_guards_fire_without_option_bar_prints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            with patch.object(cfg, "REPORTS_DIR", rdir):
                desk = dmod.ExpansionDaemon(check_env_exists=False)
                now = datetime(2026, 12, 9, 18, 0, tzinfo=clock.IST)
                c = m.Contract(
                    "CRUDEOIL",
                    "MCX_FO",
                    "MCX_FO|CRD_ILLIQ",
                    "CRUDE7600CE",
                    m.Side.CE,
                    7600.0,
                    date(2026, 12, 16),
                    100,
                    0.10,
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
                sig = m.Signal(
                    "S_CLK",
                    m.Lane.MCX_CRUDE,
                    "CRUDEOIL",
                    "CRUDEOIL",
                    m.Side.CE,
                    now,
                    7600.0,
                    20.0,
                    "DONCHIAN_5M",
                    c,
                    150.0,
                    0.5,
                    20.0,
                    7572.0,
                )
                fill = desk.execution.submit_paper_order(
                    sig.lane,
                    cfg.PROFILES["CRUDEOIL"],
                    sig.symbol,
                    c,
                    m.OrderSide.BUY,
                    1,
                    q_in,
                    now,
                )
                pos = desk.positions.open_position(sig, fill)
                # Option never prints a 5m bar, only stale-ish/losing quote sits at
                # 142.0
                for step in range(1, cfg.PROFILES["CRUDEOIL"].dead_trade_max_bars + 1):
                    t_step = now + timedelta(minutes=5 * step)
                    desk.md.quotes[c.instrument_key] = m.Quote(
                        c.instrument_key,
                        t_step,
                        142.0,
                        142.0,
                        142.2,
                        bid_depth=(m.DepthLevel(142.0, 5),),
                    )
                    desk._evaluate_5m_clock_guards(t_step)
                self.assertNotIn(pos.trade_id, desk.positions.open_positions)
                self.assertEqual(
                    desk.positions.closed_trades[-1].exit_reason, "EXIT_DEAD_TRADE"
                )

    def test_entry_lookback_and_lifecycle_telemetry_persisted(self) -> None:
        from dashboard.analytics import generate_daily_quant_brief
        from strategy.strategy_engine import StrategyEngine

        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            md = MarketDataStore()
            res = InstrumentResolver(cache_dir=rdir)
            rm = RiskManager()
            se = StrategyEngine(md, res, rm, reports_dir=rdir)
            pm = PositionManager(reports_dir=rdir)

            t0 = datetime(2026, 12, 16, 18, 0, tzinfo=clock.IST)
            opt_key = "MCX_FO|CRD_OPT_TEL"
            u_key = "MCX_FO|CRD_FUT_TEL"
            c = m.Contract(
                "CRUDEOIL",
                "MCX_FO",
                opt_key,
                "CRUDEOIL 7150 CE 15 JAN 27",
                m.Side.CE,
                7150.0,
                date(2027, 1, 15),
                100,
                0.10,
            )

            # Feed option & underlying ticks at -5m, -3m, -1m, and 0s (entry)
            for mins_ago, opt_px, u_px in (
                (5, 200.0, 7120.0),
                (3, 210.0, 7130.0),
                (1, 220.0, 7140.0),
                (0, 230.0, 7150.0),
            ):
                ts = t0 - timedelta(minutes=mins_ago)
                md.on_tick(
                    m.Quote(
                        opt_key,
                        ts,
                        ltp=opt_px,
                        bid=opt_px - 0.5,
                        ask=opt_px,
                        cp=180.0,
                        atp=205.0,
                        vtt=2500,
                        tbq=400,
                        tsq=200,
                        iv=35.0,
                        delta=0.52,
                        gamma=0.002,
                        vega=4.5,
                        theta=-3.2,
                        session_high=240.0,
                        session_low=190.0,
                        bid_depth=(m.DepthLevel(opt_px - 0.5, 50),),
                        ask_depth=(m.DepthLevel(opt_px, 40),),
                    )
                )
                md.on_tick(
                    m.Quote(
                        u_key,
                        ts,
                        ltp=u_px,
                        bid=u_px,
                        ask=u_px + 1.0,
                        session_high=7160.0,
                        session_low=7100.0,
                    )
                )

            # Direct price_ago verification (mid-price) + zero fabrication when missing
            self.assertEqual(md.price_ago(opt_key, 60.0, now=t0), 219.75)
            self.assertEqual(md.price_ago(opt_key, 180.0, now=t0), 209.75)
            self.assertEqual(md.price_ago(opt_key, 300.0, now=t0), 199.75)
            self.assertIsNone(md.price_ago("MCX_FO|UNKNOWN_KEY", 60.0, now=t0))

            q_now = md.latest_quote(opt_key)
            assert q_now is not None
            telem = se._build_entry_telemetry(
                profile_key="CRUDEOIL",
                symbol="CRUDEOIL",
                side=m.Side.CE,
                underlying_key=u_key,
                fut_key=u_key,
                expiry=c.expiry,
                underlying_ltp=7150.0,
                chosen_contract=c,
                chosen_quote=q_now,
                now=t0,
                atr14=20.0,
                opt_risk_pts=20.0,
            )
            self.assertEqual(telem["opt_px_1m_ago"], 219.75)
            self.assertEqual(telem["opt_px_3m_ago"], 209.75)
            self.assertEqual(telem["opt_px_5m_ago"], 199.75)
            self.assertEqual(telem["opt_drift_5m_pct"], 15.02)
            self.assertEqual(telem["opt_drift_5m_r"], 1.5)
            self.assertEqual(telem["u_drift_1m_atr"], 0.5)
            self.assertEqual(telem["u_drift_3m_atr"], 1.0)
            self.assertEqual(telem["entry_spread_pts"], 0.5)
            self.assertEqual(telem["dte_days"], 30)
            self.assertEqual(telem["opt_delta"], 0.52)
            self.assertEqual(telem["opt_day_range_pos"], 0.8)
            self.assertAlmostEqual(telem["opt_day_chg_pct"], 27.78, places=2)
            self.assertEqual(telem["opt_top5_bid_qty"], 50)
            self.assertEqual(telem["opt_top5_ask_qty"], 40)
            self.assertEqual(telem["opt_vtt"], 2500)
            self.assertEqual(telem["opt_tbq_tsq_ratio"], 2.0)

            # Open with pullback telemetry, advance peak, close with IV shift
            sig = m.Signal(
                "S_TEL",
                m.Lane.MCX_CRUDE,
                "CRUDEOIL",
                "CRUDEOIL",
                m.Side.CE,
                t0,
                7150.0,
                20.0,
                "DONCHIAN_5M",
                c,
                230.0,
                0.52,
                20.0,
                7120.0,
                entry_telemetry=telem,
            )
            fill_in = m.FillEvent(
                "O_IN",
                "T_TEL",
                m.Lane.MCX_CRUDE,
                "CRUDEOIL",
                c,
                m.OrderSide.BUY,
                1,
                225.0,
                40.0,
                t0 + timedelta(seconds=45),
            )
            pos = pm.open_position(
                sig,
                fill_in,
                extra_telemetry={
                    "fill_mode": "PULLBACK_LIMIT",
                    "pullback_wait_sec": 45.0,
                    "pullback_savings_pts": 5.0,
                    "pullback_savings_r": 0.25,
                },
            )
            # Push 2-tick confirmed peak 120s after fill with IV drop 35 -> 31.5 (-10%)
            md.on_tick(
                m.Quote(
                    opt_key,
                    fill_in.fill_ts + timedelta(seconds=120),
                    ltp=245.0,
                    bid=245.0,
                    ask=245.5,
                    iv=31.5,
                )
            )
            pm.on_tick(
                pos.trade_id,
                245.0,
                7180.0,
                fill_in.fill_ts + timedelta(seconds=120),
                opt_micro=md.microstructure(opt_key),
            )
            pm.on_tick(
                pos.trade_id,
                246.0,
                7182.0,
                fill_in.fill_ts + timedelta(seconds=125),
                opt_micro=md.microstructure(opt_key),
            )
            fill_out = m.FillEvent(
                "O_OUT",
                "T_TEL",
                m.Lane.MCX_CRUDE,
                "CRUDEOIL",
                c,
                m.OrderSide.SELL,
                1,
                240.0,
                40.0,
                fill_in.fill_ts + timedelta(seconds=300),
                exit_reason="EXIT_RUNG1_BE",
            )
            closed = pm.close_position(
                pos.trade_id, fill_out, underlying_exit_px=7170.0
            )
            et = closed.entry_telemetry
            self.assertEqual(et["fill_mode"], "PULLBACK_LIMIT")
            self.assertEqual(et["u_exit_price"], 7170.0)
            self.assertEqual(et["u_move_in_trade_atr"], 1.0)
            self.assertEqual(et["pullback_savings_r"], 0.25)
            self.assertEqual(et["time_to_mfe_sec"], 125.0)
            self.assertEqual(et["hold_duration_sec"], 300.0)
            self.assertEqual(et["exit_iv"], 31.5)
            self.assertEqual(et["iv_change_in_trade_pct"], -10.0)
            self.assertGreater(et["giveback_r"], 0.0)

            # Quant Brief should surface the Entry Timing & Telemetry section
            brief = generate_daily_quant_brief(rdir, "2026-12-16", now=t0)
            btxt = brief.read_text(encoding="utf-8")
            self.assertIn("## Entry Timing & Telemetry", btxt)
            self.assertIn("Pre-Entry Option Drift", btxt)
            self.assertIn("pullback savings", btxt)

    def test_phase2_ofi_wall_clock_prune_depth_only_and_burst_bound(self) -> None:
        md = MarketDataStore()
        key = "MCX_FO|P2_OFI"
        t0 = datetime(2026, 12, 22, 10, 0, 0, tzinfo=clock.IST)

        # Depth-only updates (ltq=0, vtt=0) must still yield ofi_ready=True and non-zero ofi_z
        for i in range(8):
            q = m.Quote(
                key,
                t0 + timedelta(seconds=i),
                ltp=100.0,
                bid=99.5,
                ask=100.5,
                ltq=0,
                vtt=0,
                bid_depth=(m.DepthLevel(99.5, 100 + i * 30),),
                ask_depth=(m.DepthLevel(100.5, 100),),
            )
            md.on_tick(q)
        ms_live = md.microstructure(key, now=t0 + timedelta(seconds=8))
        self.assertTrue(ms_live.ofi_ready)
        self.assertGreater(ms_live.ofi_z, 0.0)
        self.assertEqual(ms_live.tape_delta_60s, 0.0)

        # After 61s of silence, wall-clock pruning decays ofi_60s and ofi_z to 0.0
        ms_stale = md.microstructure(key, now=t0 + timedelta(seconds=70))
        self.assertEqual(ms_stale.ofi_60s, 0.0)
        self.assertEqual(ms_stale.ofi_z, 0.0)
        self.assertFalse(ms_stale.ofi_ready)

        # Burst of 180 ticks within 45s must keep ofi_z bounded (< 10.0)
        bkey = "MCX_FO|P2_BURST"
        for i in range(180):
            ts = t0 + timedelta(milliseconds=250 * i)
            q = m.Quote(
                bkey,
                ts,
                ltp=100.0 + (i % 2) * 0.1,
                bid=99.9,
                ask=100.1,
                ltq=10,
                vtt=1000 + i * 10,
                bid_depth=(m.DepthLevel(99.9, 100 + i * 5),),
                ask_depth=(m.DepthLevel(100.1, 100),),
            )
            md.on_tick(q)
        ms_burst = md.microstructure(bkey, now=t0 + timedelta(seconds=45))
        self.assertTrue(ms_burst.ofi_ready)
        self.assertLess(abs(ms_burst.ofi_z), 10.0)

    def test_phase2_str21_blocks_stale_option_ltt_over_20s(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            contract = _make_contract("RELIANCE", "NSE_FO", m.Side.CE)
            md = MarketDataStore()
            res = _StubRes(contract, cache_dir=rdir)
            se = StrategyEngine(md, res, RiskManager(), reports_dir=rdir)
            now = datetime(2026, 12, 22, 10, 30, 0, tzinfo=clock.IST)
            # Frame ts is fresh (now), but ltt_ms is 35s old (> 20s max_opt_ltt_age_sec)
            stale_ltt_q = m.Quote(
                contract.instrument_key,
                now,
                ltp=40.0,
                bid=39.9,
                ask=40.1,
                vtt=50_000,
                atp=39.5,
                delta=0.50,
                ltt_ms=int((now - timedelta(seconds=35)).timestamp() * 1000),
                bid_depth=(m.DepthLevel(39.9, 2000),),
                ask_depth=(m.DepthLevel(40.1, 2000),),
            )
            md.on_tick(stale_ltt_q)
            dummy_bar = m.Bar("NSE_EQ|REL", 5, now - timedelta(minutes=5), 2500.0, 2505.0, 2499.0, 2504.0, 1000.0)
            reason, _ = se._check_candidate_liquidity(
                contract,
                stale_ltt_q,
                cfg.PROFILES["NSE_STOCK"],
                "NSE_STOCK",
                dummy_bar,
                now,
                [],
            )
            self.assertEqual(reason, "OPT_QUOTE_STALE")

    def test_phase3_spread_tight_shadow_tags_and_post_loss_cooldown(self) -> None:
        for pkey in ("CRUDEOIL", "NATGASMINI", "NSE_STOCK"):
            self.assertEqual(cfg.PROFILES[pkey].post_loss_cooldown_bars, 1)
            self.assertEqual(cfg.PROFILES[pkey].post_win_cooldown_bars, 0)
        self.assertEqual(cfg.filter_action("SPRD_TIGHT_SHADOW", "NSE_STOCK"), "SHADOW")
        self.assertEqual(cfg.filter_action("LOW_PRE_ENTRY_DRIFT", "NSE_STOCK"), "SHADOW")
        self.assertEqual(cfg.filter_action("COUNTER_NIFTY_WEAK_RS", "NSE_STOCK"), "SHADOW")

        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            contract = _make_contract("RELIANCE", "NSE_FO", m.Side.CE)
            md = MarketDataStore()
            res = _StubRes(contract, cache_dir=rdir)
            se = StrategyEngine(md, res, RiskManager(), reports_dir=rdir)
            now = datetime(2026, 12, 22, 10, 30, 0, tzinfo=clock.IST)
            dummy_bar = m.Bar("NSE_EQ|REL", 5, now - timedelta(minutes=5), 2500.0, 2505.0, 2499.0, 2504.0, 1000.0)
            # 1.2% relative spread (bid=99.4, ask=100.6, mid=100.0) -> SPRD_TIGHT_SHADOW only, non-blocking
            q_12 = m.Quote(
                contract.instrument_key, now, 100.0, 99.4, 100.6,
                vtt=50_000, atp=100.0, delta=0.50,
                ltt_ms=int(now.timestamp() * 1000),
                bid_depth=(m.DepthLevel(99.4, 2000),),
                ask_depth=(m.DepthLevel(100.6, 2000),),
            )
            tags_12: list[str] = []
            rsn_12, _ = se._check_candidate_liquidity(
                contract, q_12, cfg.PROFILES["NSE_STOCK"], "NSE_STOCK", dummy_bar, now, tags_12
            )
            self.assertIsNone(rsn_12)
            self.assertIn("SPRD_TIGHT_SHADOW", tags_12)
            self.assertNotIn("SPRD_TIGHT_150", tags_12)

            # 2.0% relative spread (bid=99.0, ask=101.0) -> both SPRD_TIGHT_SHADOW and SPRD_TIGHT_150, non-blocking
            q_20 = m.Quote(
                contract.instrument_key, now, 100.0, 99.0, 101.0,
                vtt=50_000, atp=100.0, delta=0.50,
                ltt_ms=int(now.timestamp() * 1000),
                bid_depth=(m.DepthLevel(99.0, 2000),),
                ask_depth=(m.DepthLevel(101.0, 2000),),
            )
            tags_20: list[str] = []
            rsn_20, _ = se._check_candidate_liquidity(
                contract, q_20, cfg.PROFILES["NSE_STOCK"], "NSE_STOCK", dummy_bar, now, tags_20
            )
            self.assertIsNone(rsn_20)
            self.assertIn("SPRD_TIGHT_SHADOW", tags_20)
            self.assertIn("SPRD_TIGHT_150", tags_20)


if __name__ == "__main__":
    unittest.main()
