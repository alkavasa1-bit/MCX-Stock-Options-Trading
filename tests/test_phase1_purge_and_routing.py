"""Phase 1 Verification Suite — Hard Purge, Market-Split Routing, Filter Hygiene & Safety Fixes."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

PKG_DIR = Path(__file__).resolve().parent.parent
if str(PKG_DIR) not in sys.path:
    sys.path.insert(0, str(PKG_DIR))

from core import clock
from core import config as cfg
from core import models as m
from execution.risk_manager import RiskManager
from feed.instrument_resolver import InstrumentResolver
from feed.market_data import MarketDataStore, analyze_orderbook
from strategy import exits
from strategy.strategy_engine import StrategyEngine


class TestPhase1PurgeAndRouting(unittest.TestCase):
    def test_phase1_config_invariants_and_universe_purge(self) -> None:
        cfg.validate_config(check_env_exists=False)
        self.assertEqual(cfg.STRATEGY_VERSION, "v4.1")
        self.assertEqual(len(cfg.STOCK_UNIVERSE), 9)
        for purged in ("SBIN", "HAL", "HINDALCO", "TCS"):
            self.assertNotIn(purged, cfg.STOCK_UNIVERSE)
            self.assertNotIn(purged, cfg.SYMBOL_HARD_TARGET_PTS)

        self.assertFalse(cfg.SHADOW_STRATEGY_LAB_ENABLED)
        self.assertEqual(len(cfg.SHADOW_STRATEGIES), 0)
        self.assertEqual(set(cfg.SHADOW_VARIANTS.keys()), {"V0_BASELINE", "V1_CLASSIC_3RUNG"})
        self.assertEqual(set(cfg.FILTER_ACTION.keys()), {"EVAPORATING_BID", "OPT_BELOW_ATP"})

        # Real lane loss caps (no placeholder 150,000)
        self.assertEqual(cfg.PROFILES["CRUDEOIL"].max_daily_loss_rs, 6_000.0)
        self.assertEqual(cfg.PROFILES["NATGASMINI"].max_daily_loss_rs, 4_000.0)
        self.assertEqual(cfg.PROFILES["NSE_STOCK"].max_daily_loss_rs, 7_500.0)

        # Windows, tick confirm, and NATGASMINI risk floor
        self.assertEqual(cfg.PROFILES["CRUDEOIL"].entry_start_hhmm, 1330)
        self.assertEqual(cfg.PROFILES["NATGASMINI"].min_trade_risk_rs, 650.0)
        self.assertEqual(cfg.PROFILES["NSE_STOCK"].entry_start_hhmm, 945)
        self.assertEqual(cfg.PROFILES["NSE_STOCK"].max_trades_per_symbol_day, 2)
        self.assertEqual(cfg.PROFILES["NSE_STOCK"].opt_stop_confirm_ticks, 1)

        # Market-split allowed setups & BHARTIARTL block
        self.assertEqual(set(cfg.PROFILES["CRUDEOIL"].allowed_setups), {"DONCHIAN_5M", "PDHL_5M"})
        self.assertEqual(set(cfg.PROFILES["NATGASMINI"].allowed_setups), {"DONCHIAN_5M", "VWAP_RECLAIM_REV"})
        self.assertEqual(
            set(cfg.PROFILES["NSE_STOCK"].allowed_setups),
            {"PDHL_5M", "FAILED_BO_REV", "EMA_PULLBACK", "VWAP_RECLAIM_REV"},
        )
        self.assertIn("VWAP_RECLAIM_REV", cfg.SYMBOL_BLOCKED_SETUPS.get("BHARTIARTL", ()))

    def test_per_profile_evaporating_bid_thresholds(self) -> None:
        now = datetime(2026, 12, 15, 11, 0, tzinfo=clock.IST)
        # top3_b = 370, top3_a = 1000 -> ratio = 0.37
        q_37 = m.Quote(
            "NSE_FO|T37", now, 50.0, 49.95, 50.05,
            bid_depth=(m.DepthLevel(49.95, 120), m.DepthLevel(49.90, 125), m.DepthLevel(49.85, 125)),
            ask_depth=(m.DepthLevel(50.05, 350), m.DepthLevel(50.10, 350), m.DepthLevel(50.15, 300)),
        )
        # CRUDEOIL (0.35): 0.37 passes
        self.assertFalse(analyze_orderbook(q_37, evap_ratio=cfg.PROFILES["CRUDEOIL"].evaporating_bid_ratio).is_evaporating_bid)
        # NSE_STOCK (0.40): 0.37 triggers
        self.assertTrue(analyze_orderbook(q_37, evap_ratio=cfg.PROFILES["NSE_STOCK"].evaporating_bid_ratio).is_evaporating_bid)
        # NATGASMINI (0.0 disabled): even extreme 0.10 does NOT trigger
        q_10 = m.Quote(
            "MCX_FO|T10", now, 30.0, 29.95, 30.05,
            bid_depth=(m.DepthLevel(29.95, 100),),
            ask_depth=(m.DepthLevel(30.05, 1000),),
        )
        self.assertFalse(analyze_orderbook(q_10, evap_ratio=cfg.PROFILES["NATGASMINI"].evaporating_bid_ratio).is_evaporating_bid)

    def test_bhartiartl_vwap_reclaim_rev_blocked_and_nse_donchian_disabled(self) -> None:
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
                    bars.append(m.Bar("NSE_EQ|BHARTI", 5, bt, px + 1.0, px + 2.0, px - 2.0, px, 100_000))
                else:
                    bars.append(m.Bar("NSE_EQ|BHARTI", 5, bt, 1612.0, 1640.0, 1611.0, 1638.0, 250_000))
            md.seed_bars("NSE_EQ|BHARTI", 5, bars)
            now = t_end + timedelta(seconds=1)
            ev, sig, _ = strat.evaluate_bar_close("NSE_STOCK", "BHARTIARTL", "NSE_EQ|BHARTI", bars[-1], now, True, now, {})
            self.assertEqual(ev.reason_code, "SYMBOL_SETUP_BLOCKED")
            self.assertIsNone(sig)

            # 2) NSE DONCHIAN_5M (no PDH/PDL breakout) must be blocked by SETUP_DISABLED
            bars_don = []
            for i in range(26):
                bt = t_end - timedelta(minutes=5 * (25 - i))
                if i < 25:
                    px = 1400.0 + i * 0.2
                    bars_don.append(m.Bar("NSE_EQ|REL_D", 5, bt, px - 1.0, px + 1.5, px - 1.5, px, 100_000))
                else:
                    bars_don.append(m.Bar("NSE_EQ|REL_D", 5, bt, 1405.0, 1412.0, 1404.5, 1411.0, 250_000))
            md.seed_bars("NSE_EQ|REL_D", 5, bars_don)
            ev_d, sig_d, _ = strat.evaluate_bar_close("NSE_STOCK", "RELIANCE", "NSE_EQ|REL_D", bars_don[-1], now, True, now, {})
            self.assertEqual(ev_d.reason_code, "SETUP_DISABLED")
            self.assertIsNone(sig_d)

    def test_stage1_ofi_shield_rejects_thin_bid_red_exit(self) -> None:
        # Even at mfe_r=0.80, if live executable_bid is below BE (100.50), STAGE1_OFI_SHIELD must NOT arm
        st_thin, fl_thin = exits.compute_dynamic_microstructure_floor(
            entry_fill=100.0, confirmed_peak_bid=108.0, be_buf_pts=0.50, tick_size=0.05,
            active_rung=0, prev_floor=90.0, ofi_z=-2.5, micro_skew_avg=-0.30,
            top3_flow_ratio=0.30, mfe_r=0.80, executable_bid=98.50,
        )
        self.assertIsNone(st_thin)
        self.assertAlmostEqual(fl_thin, 90.0, places=2)

        # When executable_bid >= entry + be_buf and mfe_r >= 0.70, STAGE1_OFI_SHIELD arms cleanly at BE
        st_ok, fl_ok = exits.compute_dynamic_microstructure_floor(
            entry_fill=100.0, confirmed_peak_bid=108.0, be_buf_pts=0.50, tick_size=0.05,
            active_rung=0, prev_floor=90.0, ofi_z=-2.5, micro_skew_avg=-0.30,
            top3_flow_ratio=0.30, mfe_r=0.80, executable_bid=101.20,
        )
        self.assertEqual(st_ok, "STAGE1_OFI_SHIELD")
        self.assertAlmostEqual(fl_ok, 100.50, places=2)

    def test_open_risk_room_split_from_realized_daily_loss(self) -> None:
        rm = RiskManager()
        now = datetime(2026, 12, 15, 10, 30, tzinfo=clock.IST)
        prof = cfg.PROFILES["NSE_STOCK"]  # max_concurrent=2, max_daily_loss_rs=7500
        c1 = m.Contract("RELIANCE", "NSE_FO", "NSE_FO|REL1", "REL1400CE", m.Side.CE, 1400.0, date(2026, 12, 29), 500, 0.05)
        c2 = m.Contract("INFY", "NSE_FO", "NSE_FO|INFY1", "INFY1500CE", m.Side.CE, 1500.0, date(2026, 12, 29), 400, 0.05)
        sig = m.Signal("S1", m.Lane.NSE_STOCKS, "NSE_STOCK", "INFY", m.Side.CE, now, 1500.0, 8.0, "PDHL_5M", c2, 40.0, 0.5, 5.0, 1485.0)
        # Open RELIANCE consumes Rs 6,500 open risk against Rs 7,500 lane cap -> remaining room Rs 1,000 < Rs 2,000 -> LANE_OPEN_RISK_ROOM
        open_p = m.Position("T_O", m.Lane.NSE_STOCKS, "NSE_STOCK", "RELIANCE", c1, 1, now, 50.0, 37.0, 37.0, 13.0, 1400.0, 1380.0, 50.0)
        v = rm.evaluate(sig, prof, {"T_O": open_p}, 80.0, now)
        self.assertFalse(v.approved)
        self.assertEqual(v.reason_code, "LANE_OPEN_RISK_ROOM")

    def test_start_detached_lock_path_matches_config_and_zero_fabricated_tape(self) -> None:
        sh = (PKG_DIR / "ops" / "start_detached.sh").read_text(encoding="utf-8")
        self.assertIn('.daemon.lock', sh)
        self.assertNotIn('reports/.daemon.lock', sh)

        # Zero fabricated tape delta when ltq=0
        md = MarketDataStore()
        t0 = datetime(2026, 12, 15, 10, 0, tzinfo=clock.IST)
        md.on_tick(m.Quote("NSE_EQ|Z", t0, 100.0, 99.9, 100.1, ltq=0.0, vtt=1000.0))
        md.on_tick(m.Quote("NSE_EQ|Z", t0 + timedelta(seconds=1), 100.1, 100.0, 100.2, ltq=0.0, vtt=1500.0))
        self.assertEqual(md.microstructure("NSE_EQ|Z").tape_delta_60s, 0.0)


if __name__ == "__main__":
    unittest.main()
