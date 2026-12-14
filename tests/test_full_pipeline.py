"""Full Offline Pipeline & Invariant Tests (Stages 2–5, zero network calls, zero Core Files touch)."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
import sys
import tempfile
import unittest

PKG_DIR = Path(__file__).resolve().parent.parent
if str(PKG_DIR) not in sys.path:
    sys.path.insert(0, str(PKG_DIR))

from core import config as cfg
from core import models as m
from execution.execution_engine import ExecutionEngine, compute_order_charges, round_to_tick, upstox_order_quantity
from execution.position_manager import PositionManager
from execution.risk_manager import RiskManager
from feed.instrument_resolver import InstrumentResolver, trading_days_between
from feed.market_data import MarketDataStore
from shadow.shadow_evaluator import ShadowEvaluator
from strategy.strategy_engine import StrategyEngine


class TestFullExpansionPipeline(unittest.TestCase):
    def test_2026_statutory_charges_and_mcx_vs_nse_quantity(self) -> None:
        # MCX accepts LOTS; NSE_FO accepts UNITS
        self.assertEqual(upstox_order_quantity("MCX_FO", 1, 100), 1)
        self.assertEqual(upstox_order_quantity("NSE_FO", 1, 500), 500)

        # NSE 2026 0.15% STT on sell leg (500 * 30 = 15,000 -> STT = 22.50)
        nse_sell = compute_order_charges("NSE_FO", "SELL", 500, 30.0)
        self.assertAlmostEqual(nse_sell["stt_ctt"], 22.50, places=2)
        self.assertEqual(nse_sell["brokerage"], 30.0)

        # MCX 2026 0.05% CTT on sell leg (100 * 180 = 18,000 -> CTT = 9.00)
        mcx_sell = compute_order_charges("MCX_FO", "SELL", 100, 180.0)
        self.assertAlmostEqual(mcx_sell["stt_ctt"], 9.00, places=2)

        # Tick rounding: CRUDEOIL Rs 0.10 vs NSE Rs 0.05
        self.assertAlmostEqual(round_to_tick(180.14, 0.10), 180.10, places=4)
        self.assertAlmostEqual(round_to_tick(30.13, 0.05), 30.15, places=4)

    def test_instrument_resolver_non_uniform_strikes_and_dte(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            res = InstrumentResolver(cache_dir=Path(td))
            records = [
                {
                    "segment": "NSE_FO",
                    "instrument_type": "CE",
                    "instrument_key": "NSE_FO|1",
                    "trading_symbol": "INFY26NOV1094CE",
                    "asset_symbol": "INFY",
                    "expiry": "2026-11-24",
                    "strike_price": 1094.0,
                    "lot_size": 400,
                    "tick_size": 0.05,
                },
                {
                    "segment": "NSE_FO",
                    "instrument_type": "CE",
                    "instrument_key": "NSE_FO|2",
                    "trading_symbol": "INFY26NOV1100CE",
                    "asset_symbol": "INFY",
                    "expiry": "2026-11-24",
                    "strike_price": 1100.0,
                    "lot_size": 400,
                    "tick_size": 0.05,
                },
                {
                    "segment": "NSE_FO",
                    "instrument_type": "CE",
                    "instrument_key": "NSE_FO|3",
                    "trading_symbol": "INFY26NOV1114CE",
                    "asset_symbol": "INFY",
                    "expiry": "2026-11-24",
                    "strike_price": 1114.0,
                    "lot_size": 400,
                    "tick_size": 0.05,
                },
            ]
            self.assertEqual(res.load_records(records), 3)
            # 2026-11-20 (Fri) -> 2026-11-24 (Tue) = 2 trading days -> blocked by NSE min_dte=3!
            self.assertEqual(trading_days_between(date(2026, 11, 20), date(2026, 11, 24)), 2)
            self.assertIsNone(res.nearest_valid_expiry("INFY", min_dte=3, as_of=date(2026, 11, 20)))
            # 2026-11-18 (Wed) -> 2026-11-24 (Tue) = 4 trading days -> valid!
            exp = res.nearest_valid_expiry("INFY", min_dte=3, as_of=date(2026, 11, 18))
            self.assertEqual(exp, date(2026, 11, 24))
            atm, itm1 = res.resolve_strikes("INFY", 1102.0, m.Side.CE, exp)
            self.assertEqual(atm.strike, 1100.0)
            self.assertEqual(itm1.strike, 1094.0)

    def test_end_to_end_v22_strategy_position_3rung_stagnation_and_shadow(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            res = InstrumentResolver(cache_dir=rdir)
            md = MarketDataStore()
            risk = RiskManager()
            exe = ExecutionEngine(reports_dir=rdir, execution_mode="PAPER")
            pm = PositionManager(reports_dir=rdir)
            sh = ShadowEvaluator(reports_dir=rdir)
            strat = StrategyEngine(md, res, risk, reports_dir=rdir)

            # Seed RELIANCE option contract (DTE >= 3)
            res.load_records([
                {
                    "segment": "NSE_FO",
                    "instrument_type": "CE",
                    "instrument_key": "NSE_FO|REL_CE",
                    "trading_symbol": "RELIANCE26DEC1400CE",
                    "asset_symbol": "RELIANCE",
                    "expiry": "2026-12-29",
                    "strike_price": 1400.0,
                    "lot_size": 500,
                    "tick_size": 0.05,
                }
            ])

            # Seed 26 warm-up 5m bars for RELIANCE (breaking PDH = 1400.0) & 15m NIFTY
            t0 = datetime(2026, 11, 20, 9, 15)
            nif_bars = []
            rel_bars = []
            opt_bars = []
            for i in range(26):
                bt15 = datetime(2026, 11, 20, 10, 30) - timedelta(minutes=15 * (25 - i))
                bt5 = datetime(2026, 11, 20, 10, 30) - timedelta(minutes=5 * (25 - i))
                px_n = 24000.0 + i * 10.0
                nif_bars.append(m.Bar(cfg.NIFTY_SPOT_KEY, 15, bt15, px_n - 5, px_n + 8, px_n - 8, px_n, 1000))
                if i < 25:
                    px_r = 1388.0 + i * 0.4  # stays <= 1398.0 (below PDH 1400)
                    rel_bars.append(m.Bar("NSE_EQ|REL", 5, bt5, px_r - 2, px_r + 3, px_r - 3, px_r, 100_000))
                    opt_bars.append(m.Bar("NSE_FO|REL_CE", 5, bt5, 28.0, 29.5, 27.5, 28.5, 20_000))
                else:
                    # Final 5m breakout bar closes at 1403.0 > PDH 1400.0 with strong body & 2x volume
                    rel_bars.append(m.Bar("NSE_EQ|REL", 5, bt5, 1398.0, 1404.0, 1397.5, 1403.0, 220_000))
                    # Option bar closes green > opt VWAP with 2.5x volume surge!
                    opt_bars.append(m.Bar("NSE_FO|REL_CE", 5, bt5, 29.0, 32.5, 28.8, 32.0, 55_000))

            md.seed_bars(cfg.NIFTY_SPOT_KEY, 15, nif_bars)
            md.seed_bars("NSE_EQ|REL", 5, rel_bars)
            md.seed_bars("NSE_FO|REL_CE", 5, opt_bars)
            md.set_daily_levels("NSE_EQ|REL", pdh=1400.0, pdl=1375.0, daily_close=1395.0, daily_ema20=1380.0)

            now = datetime(2026, 11, 20, 10, 45, 1)
            q_opt = m.Quote(
                instrument_key="NSE_FO|REL_CE",
                ts=now,
                ltp=32.0,
                bid=31.90,
                ask=32.10,
                ask_depth=(m.DepthLevel(32.10, 3000, 5),),
                vtt=500_000,
                delta=0.55,
            )
            md.quotes["NSE_FO|REL_CE"] = q_opt

            ev, sig, verdict = strat.evaluate_bar_close(
                profile_key="NSE_STOCK",
                symbol="RELIANCE",
                underlying_key="NSE_EQ|REL",
                bar=rel_bars[-1],
                now=now,
                ws_connected=True,
                last_tick_ts=now,
                open_positions=pm.open_positions,
            )
            self.assertEqual(ev.status, m.DecisionStatus.SIGNAL_QUEUED, f"Unexpected reject: {ev.reason_code}")
            self.assertIsNotNone(sig)
            self.assertTrue(verdict.approved)
            self.assertGreaterEqual(verdict.lots, 1)
            self.assertLessEqual(verdict.lots, cfg.PROFILES["NSE_STOCK"].max_lots_cap)

            # Paper entry fill
            entry_fill = exe.submit_paper_order(
                sig.lane, cfg.PROFILES["NSE_STOCK"], sig.symbol, sig.contract, m.OrderSide.BUY, verdict.lots, q_opt, now
            )
            pos = pm.open_position(sig, entry_fill)
            r_pts = pos.opt_risk_pts

            # Verify 2-tick confirmed peak arms Unified Stage 1/2 & disarms underlying SL
            t1 = now + timedelta(minutes=3)
            self.assertIsNone(pm.on_tick(pos.trade_id, pos.entry_fill + 0.65 * r_pts, 1408.0, t1))
            # 1st tick alone must not arm (2-tick peak confirmation)
            self.assertEqual(pos.active_rung, 0)
            self.assertIsNone(pm.on_tick(pos.trade_id, pos.entry_fill + 0.70 * r_pts, 1409.0, t1 + timedelta(seconds=1)))
            self.assertGreaterEqual(pos.active_rung, 1)
            self.assertFalse(pos.underlying_sl_active)
            s1_sl = pos.current_opt_sl
            self.assertGreater(s1_sl, pos.entry_fill)

            # Verify Stage 2 adaptive trail ratchets SL monotonically on 2-tick confirmed runner peak (+1.30R, below 1.50R+ hard TP)
            t2 = now + timedelta(minutes=15)
            r2_bid = round_to_tick(pos.entry_fill + 1.30 * r_pts, 0.05)
            self.assertIsNone(pm.on_tick(pos.trade_id, r2_bid, 1420.0, t2))
            self.assertIsNone(pm.on_tick(pos.trade_id, r2_bid + 0.05, 1420.5, t2 + timedelta(seconds=1)))
            self.assertEqual(pos.exit_stage, "STAGE2_UNIFIED_TRAIL")
            self.assertGreater(pos.current_opt_sl, s1_sl)

            # Verify atomic crash/restart recovery preserves peak, active_rung, exit_stage, and trailed SL
            pm2 = PositionManager(reports_dir=rdir)
            self.assertEqual(pm2.load_open_positions(), 1)
            rec_pos = pm2.open_positions[pos.trade_id]
            self.assertEqual(rec_pos.active_rung, pos.active_rung)
            self.assertEqual(rec_pos.exit_stage, "STAGE2_UNIFIED_TRAIL")
            self.assertAlmostEqual(rec_pos.current_opt_sl, pos.current_opt_sl, places=4)

            # Verify 1-tick instant profit-lock exit (v3.7) + shadow evaluation
            t3 = now + timedelta(minutes=25)
            breach_bid = round_to_tick(pos.current_opt_sl - 0.05, 0.05)
            rsn = pm.on_tick(pos.trade_id, breach_bid, 1412.0, t3)
            self.assertEqual(rsn, "EXIT_PROFIT_LOCK")
            exit_q = m.Quote("NSE_FO|REL_CE", t3, breach_bid, breach_bid, breach_bid + 0.10,
                             bid_depth=(m.DepthLevel(breach_bid, pos.total_units),))
            ex_fill = exe.submit_paper_order(
                pos.lane, cfg.PROFILES["NSE_STOCK"], pos.symbol, pos.contract, m.OrderSide.SELL, pos.lots, exit_q, t3, True, rsn
            )
            closed = pm.close_position(pos.trade_id, ex_fill)
            self.assertGreater(closed.net_pnl_inr, 0.0)
            shadow_rec = sh.evaluate_closed_trade(closed)
            self.assertEqual(set(shadow_rec["variants"].keys()), set(cfg.SHADOW_VARIANTS.keys()))

    def test_risk_manager_blocks_tiny_1lot_natgasmini_and_sector_duplicates(self) -> None:
        rm = RiskManager()
        now = datetime(2026, 11, 20, 19, 0)
        ng_c = m.Contract("NATGASMINI", "MCX_FO", "MCX_FO|NG", "NATGASMINI26DEC295CE", m.Side.CE, 295.0, date(2026, 12, 23), 250, 0.05)
        # 0.30 * 250 = Rs 75 < Rs 100 min_trade_risk_rs -> rejected!
        ng_tiny = m.Signal("S1", m.Lane.MCX_NATGAS, "NATGASMINI", "NATGASMINI", m.Side.CE, now, 295.0, 2.0, "DONCHIAN_5M", ng_c, 15.0, 0.5, 0.3, 291.0)
        verdict = rm.evaluate(ng_tiny, cfg.PROFILES["NATGASMINI"], {}, 75.0, now)
        self.assertFalse(verdict.approved)
        self.assertEqual(verdict.reason_code, "RISK_TOO_SMALL")

        # Realistic 5m NATGASMINI risk (1.00 * 250 = Rs 250 >= Rs 150) -> approved!
        ng_ok = m.Signal("S2", m.Lane.MCX_NATGAS, "NATGASMINI", "NATGASMINI", m.Side.CE, now, 295.0, 2.0, "DONCHIAN_5M", ng_c, 20.0, 0.5, 1.0, 291.0)
        verdict_ok = rm.evaluate(ng_ok, cfg.PROFILES["NATGASMINI"], {}, 78.0, now)
        self.assertTrue(verdict_ok.approved, f"Expected realistic NATGASMINI 1-lot risk to pass, got {verdict_ok.reason_code}")

    def test_crudeoil_donchian_fallback_without_pdhl_and_vol_ratio_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            res = InstrumentResolver(cache_dir=rdir)
            md = MarketDataStore()
            risk = RiskManager()
            strat = StrategyEngine(md, res, risk, reports_dir=rdir)

            res.load_records([
                {
                    "segment": "MCX_FO",
                    "instrument_type": "CE",
                    "instrument_key": "MCX_FO|CRD_CE2",
                    "trading_symbol": "CRUDEOIL26DEC6000CE",
                    "asset_symbol": "CRUDEOIL",
                    "expiry": "2026-12-16",
                    "strike_price": 6000.0,
                    "lot_size": 100,
                    "tick_size": 10.0,
                }
            ])
            t_end = datetime(2026, 12, 8, 18, 0)
            bars_5 = []
            for i in range(30):
                bt = t_end - timedelta(minutes=5 * (29 - i))
                if i < 29:
                    px = 5985.0 + i * 0.5
                    bars_5.append(m.Bar("MCX_FO|CRDFUT2", 5, bt, px - 5, px + 8, px - 8, px, 1000))
                else:
                    # Clean early Donchian breakout (within 0.85 ATR of breakout & 2.0 ATR of VWAP) with 2x volume
                    bars_5.append(m.Bar("MCX_FO|CRDFUT2", 5, bt, 6000.0, 6012.0, 5999.0, 6010.0, 2000))
            md.seed_bars("MCX_FO|CRDFUT2", 5, bars_5)
            # Verify vol_ratio excludes current bar from baseline: 2000 / 1000 == 2.0 exact
            self.assertAlmostEqual(md.snapshot("MCX_FO|CRDFUT2", 5).vol_ratio, 2.0, places=4)

            now = datetime(2026, 12, 8, 18, 5, 1)
            md.quotes["MCX_FO|CRD_CE2"] = m.Quote(
                instrument_key="MCX_FO|CRD_CE2",
                ts=now,
                ltp=150.0,
                bid=149.0,
                ask=151.0,
                bid_depth=(m.DepthLevel(149.0, 5, 2),),
                ask_depth=(m.DepthLevel(151.0, 5, 2),),
                vtt=120,
                delta=0.55,
            )
            ev, sig, verdict = strat.evaluate_bar_close(
                profile_key="CRUDEOIL",
                symbol="CRUDEOIL",
                underlying_key="MCX_FO|CRDFUT2",
                bar=bars_5[-1],
                now=now,
                ws_connected=True,
                last_tick_ts=now,
                open_positions={},
            )
            self.assertEqual(ev.status, m.DecisionStatus.SIGNAL_QUEUED, f"Unexpected reject: {ev.reason_code}")
            self.assertIsNotNone(sig)
            self.assertEqual(sig.setup_reason, "DONCHIAN_5M")
            self.assertTrue(verdict.approved)


    def test_bod_paise_tick_size_normalization(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            res = InstrumentResolver(cache_dir=Path(td))
            res.load_records([
                {
                    "segment": "NSE_FO",
                    "instrument_type": "CE",
                    "instrument_key": "NSE_FO|REL1",
                    "trading_symbol": "RELIANCE26DEC1400CE",
                    "asset_symbol": "RELIANCE",
                    "expiry": "2026-12-29",
                    "strike_price": 1400.0,
                    "lot_size": 500,
                    "tick_size": 5.0,  # Upstox paise -> Rs 0.05
                },
                {
                    "segment": "MCX_FO",
                    "instrument_type": "CE",
                    "instrument_key": "MCX_FO|CRD1",
                    "trading_symbol": "CRUDEOIL26DEC6000CE",
                    "asset_symbol": "CRUDEOIL",
                    "expiry": "2026-12-16",
                    "strike_price": 6000.0,
                    "lot_size": 100,
                    "tick_size": 10.0,  # Upstox paise -> Rs 0.10
                },
                {
                    "segment": "MCX_FO",
                    "instrument_type": "FUT",
                    "instrument_key": "MCX_FO|CRDFUT",
                    "trading_symbol": "CRUDEOIL26DECFUT",
                    "asset_symbol": "CRUDEOIL",
                    "expiry": "2026-12-18",
                    "lot_size": 100,
                    "tick_size": 100.0,  # Upstox paise -> Rs 1.00
                },
            ])
            rel_atm, _ = res.resolve_strikes("RELIANCE", 1400.0, m.Side.CE, date(2026, 12, 29))
            crd_atm, _ = res.resolve_strikes("CRUDEOIL", 6000.0, m.Side.CE, date(2026, 12, 16))
            crd_fut = res.nearest_future("CRUDEOIL", as_of=date(2026, 12, 7), min_dte=2)
            self.assertAlmostEqual(rel_atm.tick_size, 0.05, places=4)
            self.assertAlmostEqual(crd_atm.tick_size, 0.10, places=4)
            self.assertIsNotNone(crd_fut)
            self.assertAlmostEqual(crd_fut[4], 1.00, places=4)

    def test_forming_bar_seed_dedup_and_option_bar_race(self) -> None:
        md = MarketDataStore()
        t_closed = datetime(2026, 12, 7, 13, 0)
        t_forming = datetime(2026, 12, 7, 13, 15)
        now_mid = datetime(2026, 12, 7, 13, 22)

        md.seed_bars(
            "NSE_EQ|REL",
            15,
            [
                m.Bar("NSE_EQ|REL", 15, t_closed, 1400.0, 1405.0, 1399.0, 1404.0, 10_000),
                m.Bar("NSE_EQ|REL", 15, t_forming, 1404.0, 1406.0, 1403.0, 1405.0, 4_000),
            ],
            now=now_mid,
        )
        # Only the closed bar should be in bars; the forming bar sits in cur_ts
        self.assertEqual(md.snapshot("NSE_EQ|REL", 15).bars_count, 1)

        # Live tick inside 13:15 updates forming bar, then 13:30 closes 13:15 exactly once
        md.on_tick(m.Quote("NSE_EQ|REL", datetime(2026, 12, 7, 13, 25), 1408.0, 1407.9, 1408.1, vtt=50_000), timeframes=(15,))
        closed = md.on_tick(m.Quote("NSE_EQ|REL", datetime(2026, 12, 7, 13, 30, 1), 1409.0, 1408.9, 1409.1, vtt=52_000), timeframes=(15,))
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0].ts, t_forming)
        self.assertEqual(md.snapshot("NSE_EQ|REL", 15).bars_count, 2)
        # Duplicate closed bar ingestion is ignored
        s = md.ensure_series("NSE_EQ|REL", 15)
        s.ingest_closed_bar(closed[0])
        self.assertEqual(len(s.bars), 2)

        # Option 15m bar race: underlying closes 13:15 bucket before option ticks at 13:30
        md.seed_bars(
            "NSE_FO|OPT",
            15,
            [
                m.Bar("NSE_FO|OPT", 15, t_closed, 28.0, 29.0, 27.5, 28.5, 10_000),
                m.Bar("NSE_FO|OPT", 15, t_forming, 28.5, 32.5, 28.4, 32.0, 30_000),
            ],
            now=now_mid,
        )
        ok, rsn = md.option_demand_check("NSE_FO|OPT", min_opt_vol_ratio=1.2, bar_ts=t_forming)
        self.assertTrue(ok, f"Expected forming-bar fallback to pass, got {rsn}")
        loc = md.option_close_location("NSE_FO|OPT", tf_min=15, bar_ts=t_forming)
        self.assertIsNotNone(loc)
        self.assertGreater(loc, 0.8)

    def test_mcx_g7_depth_and_vtt_in_lots(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            res = InstrumentResolver(cache_dir=rdir)
            md = MarketDataStore()
            risk = RiskManager()
            strat = StrategyEngine(md, res, risk, reports_dir=rdir)

            res.load_records([
                {
                    "segment": "MCX_FO",
                    "instrument_type": "CE",
                    "instrument_key": "MCX_FO|CRD_CE",
                    "trading_symbol": "CRUDEOIL26DEC6000CE",
                    "asset_symbol": "CRUDEOIL",
                    "expiry": "2026-12-16",
                    "strike_price": 6000.0,
                    "lot_size": 100,
                    "tick_size": 10.0,  # 10 paise -> Rs 0.10
                }
            ])

            # Seed 26 5m bars + 25 60m bars in uptrend breaking PDH=6000
            t_end = datetime(2026, 12, 7, 18, 0)
            bars_5 = []
            for i in range(26):
                bt = t_end - timedelta(minutes=5 * (25 - i))
                if i < 25:
                    px = 5980.0 + i * 0.7
                    bars_5.append(m.Bar("MCX_FO|CRDFUT", 5, bt, px - 10, px + 15, px - 15, px, 1000))
                else:
                    bars_5.append(m.Bar("MCX_FO|CRDFUT", 5, bt, 5995.0, 6012.0, 5993.0, 6010.0, 2200))
            bars_60 = [
                m.Bar("MCX_FO|CRDFUT", 60, t_end - timedelta(hours=25 - i), 5850 + i * 5, 5860 + i * 5, 5845 + i * 5, 5855 + i * 5, 4000)
                for i in range(26)
            ]
            md.seed_bars("MCX_FO|CRDFUT", 5, bars_5)
            md.seed_bars("MCX_FO|CRDFUT", 60, bars_60)
            md.set_daily_levels("MCX_FO|CRDFUT", pdh=6000.0, pdl=5880.0, daily_close=5980.0, daily_ema20=5900.0)

            now = datetime(2026, 12, 7, 18, 5, 1)
            # Realistic MCX quote: top5_ask_qty=12 LOTS (>=1), vtt=350 LOTS (>=10)
            md.quotes["MCX_FO|CRD_CE"] = m.Quote(
                instrument_key="MCX_FO|CRD_CE",
                ts=now,
                ltp=150.0,
                bid=149.5,
                ask=150.5,
                bid_depth=(m.DepthLevel(149.5, 15, 3),),
                ask_depth=(m.DepthLevel(150.5, 12, 3),),
                vtt=350,
                delta=0.55,
            )

            ev, sig, verdict = strat.evaluate_bar_close(
                profile_key="CRUDEOIL",
                symbol="CRUDEOIL",
                underlying_key="MCX_FO|CRDFUT",
                bar=bars_5[-1],
                now=now,
                ws_connected=True,
                last_tick_ts=now,
                open_positions={},
            )
            self.assertEqual(ev.status, m.DecisionStatus.SIGNAL_QUEUED, f"Unexpected reject: {ev.reason_code}")
            self.assertIsNotNone(sig)
            self.assertTrue(verdict.approved)



    def test_rolling_5m_bar_and_ema_pullback_setup(self) -> None:
        md = MarketDataStore()
        md.ensure_series("MCX_FO|CRDFUT3", 1)
        t0 = datetime(2026, 12, 8, 16, 1)
        for i in range(5):
            b = m.Bar("MCX_FO|CRDFUT3", 1, t0 + timedelta(minutes=i), 6000.0 + i, 6002.0 + i, 5999.0 + i, 6001.0 + i, 100.0)
            md.ensure_series("MCX_FO|CRDFUT3", 1).ingest_closed_bar(b)
        r5 = md.rolling_5m_bar("MCX_FO|CRDFUT3")
        self.assertIsNotNone(r5)
        self.assertEqual(r5.timeframe_min, 5)
        self.assertAlmostEqual(r5.open, 6000.0)
        self.assertAlmostEqual(r5.high, 6006.0)
        self.assertAlmostEqual(r5.low, 5999.0)
        self.assertAlmostEqual(r5.close, 6005.0)
        self.assertAlmostEqual(r5.volume, 500.0)
        self.assertEqual(r5.ts, t0 + timedelta(minutes=4))

    def test_daemon_alert_and_sighup_hardening(self) -> None:
        import json
        import types
        from unittest import mock

        fake_flask = types.ModuleType("flask")
        fake_flask.Flask = object
        fake_flask.Response = object
        fake_flask.jsonify = lambda *a, **k: None
        fake_flask.render_template = lambda *a, **k: ""
        fake_flask.request = None
        with mock.patch.dict(sys.modules, {"flask": fake_flask} if "flask" not in sys.modules else {}):
            import daemon as d
            with tempfile.TemporaryDirectory() as td:
                rdir = Path(td)
                apath = d.send_desktop_alert(
                    "Test Stop Alert",
                    "Daemon exited unexpectedly (reason=SIGNAL_SIGTERM).",
                    level="CRITICAL",
                    reports_dir=rdir,
                    notify_os=False,
                )
                self.assertTrue(apath.is_file())
                rows = [json.loads(line) for line in apath.read_text(encoding="utf-8").splitlines() if line.strip()]
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["level"], "CRITICAL")
                self.assertEqual(rows[0]["title"], "Test Stop Alert")
                self.assertIn("SIGNAL_SIGTERM", rows[0]["message"])

    def test_window_boundary_uses_now_and_large_lot_approved(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            res = InstrumentResolver(cache_dir=rdir)
            md = MarketDataStore()
            risk = RiskManager()
            strat = StrategyEngine(md, res, risk, reports_dir=rdir)
            res.load_records([
                {
                    "segment": "NSE_FO",
                    "instrument_type": "CE",
                    "instrument_key": "NSE_FO|HINDALCO_CE",
                    "trading_symbol": "HINDALCO26DEC920CE",
                    "asset_symbol": "HINDALCO",
                    "expiry": "2026-12-29",
                    "strike_price": 920.0,
                    "lot_size": 700,
                    "tick_size": 5.0,
                }
            ])
            t_close = datetime(2026, 12, 8, 9, 25)
            bars = []
            for i in range(26):
                bt = t_close - timedelta(minutes=5 * (25 - i))
                px = 915.0 + i * 0.15 if i < 25 else 922.0
                bars.append(m.Bar("NSE_EQ|HINDALCO", 5, bt, px - 1.0, px + 1.5, px - 1.2, px, 100_000 if i < 25 else 250_000))
            md.seed_bars("NSE_EQ|HINDALCO", 5, bars)
            md.set_daily_levels("NSE_EQ|HINDALCO", pdh=920.0, pdl=910.0, daily_close=918.0, daily_ema20=914.0)

            now_open = datetime(2026, 12, 8, 9, 30, 1)
            md.quotes["NSE_FO|HINDALCO_CE"] = m.Quote(
                instrument_key="NSE_FO|HINDALCO_CE",
                ts=now_open,
                ltp=24.0,
                bid=23.90,
                ask=24.10,
                bid_depth=(m.DepthLevel(23.90, 2100, 3),),
                ask_depth=(m.DepthLevel(24.10, 2100, 3),),
                vtt=100_000,
                delta=0.55,
            )
            ev, sig, verdict = strat.evaluate_bar_close(
                profile_key="NSE_STOCK",
                symbol="HINDALCO",
                underlying_key="NSE_EQ|HINDALCO",
                bar=bars[-1],  # bar.ts is 09:25, closing at now=09:30:01
                now=now_open,
                ws_connected=True,
                last_tick_ts=now_open,
                open_positions={},
            )
            self.assertEqual(ev.status, m.DecisionStatus.SIGNAL_QUEUED, f"Unexpected reject: {ev.reason_code}")
            self.assertIsNotNone(sig)
            self.assertTrue(verdict.approved)

    def test_shadow_lab_5m_coil_and_rs_leader_work_on_5m(self) -> None:
        from shadow.shadow_lab import ShadowStrategyLab

        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            res = InstrumentResolver(cache_dir=rdir)
            md = MarketDataStore()
            lab = ShadowStrategyLab(reports_dir=rdir)
            res.load_records([
                {
                    "segment": "MCX_FO",
                    "instrument_type": "CE",
                    "instrument_key": "MCX_FO|CRD_SH",
                    "trading_symbol": "CRUDEOIL26DEC6000CE",
                    "asset_symbol": "CRUDEOIL",
                    "expiry": "2026-12-16",
                    "strike_price": 6000.0,
                    "lot_size": 100,
                    "tick_size": 10.0,
                }
            ])
            t_end = datetime(2026, 12, 8, 18, 0)
            bars_5 = []
            for i in range(26):
                bt = t_end - timedelta(minutes=5 * (25 - i))
                if i < 25:
                    # Tight 15-bar coil around 5990
                    px = 5985.0 + (i % 3) * 2.0
                    bars_5.append(m.Bar("MCX_FO|CRDFUT_SH", 5, bt, px - 2, px + 3, px - 3, px, 1000))
                else:
                    # Breakout bar with strong body
                    bars_5.append(m.Bar("MCX_FO|CRDFUT_SH", 5, bt, 5989.0, 6012.0, 5988.0, 6010.0, 2200))
            md.seed_bars("MCX_FO|CRDFUT_SH", 5, bars_5)
            now = datetime(2026, 12, 8, 18, 5, 1)
            md.quotes["MCX_FO|CRD_SH"] = m.Quote(
                instrument_key="MCX_FO|CRD_SH",
                ts=now,
                ltp=150.0,
                bid=149.5,
                ask=150.5,
                bid_depth=(m.DepthLevel(149.5, 1),),
                ask_depth=(m.DepthLevel(150.5, 1),),
                vtt=200,
                delta=0.55,
            )
            spawned = lab.evaluate_alternative_strategies(
                "CRUDEOIL", "CRUDEOIL", "MCX_FO|CRDFUT_SH", bars_5[-1], md, res, now
            )
            tags = {sp.tag for sp in spawned}
            self.assertIn("MCX_COIL_IGNITION", tags)

    def test_vwap_reclaim_reversal_fires_without_ema_cross(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            res = InstrumentResolver(cache_dir=rdir)
            md = MarketDataStore()
            risk = RiskManager()
            strat = StrategyEngine(md, res, risk, reports_dir=rdir)
            res.load_records([
                {
                    "segment": "MCX_FO",
                    "instrument_type": "CE",
                    "instrument_key": "MCX_FO|CRD_REV",
                    "trading_symbol": "CRUDEOIL26DEC6000CE",
                    "asset_symbol": "CRUDEOIL",
                    "expiry": "2026-12-16",
                    "strike_price": 6000.0,
                    "lot_size": 100,
                    "tick_size": 10.0,
                }
            ])
            # Downtrend (EMA9 < EMA21) followed by sharp high-volume VWAP reclaim reversal bar
            t_end = datetime(2026, 12, 8, 18, 0)
            bars_5 = []
            for i in range(26):
                bt = t_end - timedelta(minutes=5 * (25 - i))
                if i < 25:
                    px = 6060.0 - i * 3.0  # steadily falling -> EMA9 < EMA21
                    bars_5.append(m.Bar("MCX_FO|CRD_REV_FUT", 5, bt, px + 2, px + 4, px - 4, px, 1000))
                else:
                    # Strong bullish reversal bar reclaiming VWAP (~6024) on 2x volume
                    bars_5.append(m.Bar("MCX_FO|CRD_REV_FUT", 5, bt, 5990.0, 6035.0, 5988.0, 6032.0, 2200))
            md.seed_bars("MCX_FO|CRD_REV_FUT", 5, bars_5)
            snap = md.snapshot("MCX_FO|CRD_REV_FUT", 5)
            self.assertLess(snap.ema_fast, snap.ema_slow)
            self.assertGreater(bars_5[-1].close, snap.vwap)

            now = datetime(2026, 12, 8, 18, 5, 1)
            md.quotes["MCX_FO|CRD_REV"] = m.Quote(
                instrument_key="MCX_FO|CRD_REV",
                ts=now,
                ltp=150.0,
                bid=149.5,
                ask=150.5,
                bid_depth=(m.DepthLevel(149.5, 10, 2),),
                ask_depth=(m.DepthLevel(150.5, 10, 2),),
                vtt=250,
                delta=0.55,
            )
            ev, sig, verdict = strat.evaluate_bar_close(
                profile_key="CRUDEOIL",
                symbol="CRUDEOIL",
                underlying_key="MCX_FO|CRD_REV_FUT",
                bar=bars_5[-1],
                now=now,
                ws_connected=True,
                last_tick_ts=now,
                open_positions={},
            )
            self.assertEqual(ev.status, m.DecisionStatus.SIGNAL_QUEUED, f"Unexpected reject: {ev.reason_code}")
            self.assertIsNotNone(sig)
            self.assertEqual(sig.side, m.Side.CE)
            self.assertEqual(sig.setup_reason, "VWAP_RECLAIM_REV")
            self.assertTrue(verdict.approved)

    def test_dynamic_multilot_capital_guard_and_rolling_r_recovery(self) -> None:
        rm = RiskManager()
        now = datetime(2026, 12, 8, 18, 0)
        ng_prof = cfg.PROFILES["NATGASMINI"]
        ng_c = m.Contract("NATGASMINI", "MCX_FO", "MCX_FO|NG_DYN", "NATGASMINI26DEC295CE", m.Side.CE, 295.0, date(2026, 12, 23), 250, 0.05)
        # Tight SL (2.5 pts * 250 = Rs 625/lot + charges) -> fits 2 lots inside Rs 2,500 risk & Rs 50,000 evening cap
        sig = m.Signal("S_DYN", m.Lane.MCX_NATGAS, "NATGASMINI", "NATGASMINI", m.Side.CE, now, 295.0, 2.0, "DONCHIAN_5M", ng_c, 25.0, 0.5, 2.5, 291.0)
        v = rm.evaluate(sig, ng_prof, {}, 75.0, now)
        self.assertTrue(v.approved)
        self.assertEqual(v.lots, 2)

        # Expensive option (ask=180 * 250 = Rs 45,000/lot) -> capital guard caps to 1 lot inside Rs 50,000 cap
        sig_exp = m.Signal("S_CAP", m.Lane.MCX_NATGAS, "NATGASMINI", "NATGASMINI", m.Side.CE, now, 295.0, 2.0, "DONCHIAN_5M", ng_c, 180.0, 0.5, 2.5, 291.0)
        v_cap = rm.evaluate(sig_exp, ng_prof, {}, 75.0, now)
        self.assertTrue(v_cap.approved)
        self.assertEqual(v_cap.lots, 1)

        # Rolling-R loss (-2.6R over 2 trades) triggers time-boxed pause, NOT permanent day deadlock
        t1 = m.ClosedTrade(
            "T1", m.Lane.MCX_NATGAS, "NATGASMINI", "NATGASMINI", ng_c.instrument_key, ng_c.trading_symbol,
            m.Side.CE, 250, 1, now, now + timedelta(minutes=5), 20.0, 14.0, 2.5, "EXIT_OPT_SL",
            -1500.0, 75.0, -1575.0, -1.3, 0.0, -1.3, 1, 0,
        )
        t2 = m.ClosedTrade(
            "T2", m.Lane.MCX_NATGAS, "NATGASMINI", "NATGASMINI", ng_c.instrument_key, ng_c.trading_symbol,
            m.Side.CE, 250, 1, now + timedelta(minutes=10), now + timedelta(minutes=15), 20.0, 14.0, 2.5, "EXIT_OPT_SL",
            -1500.0, 75.0, -1575.0, -1.3, 0.0, -1.3, 1, 0,
        )
        from dataclasses import replace
        ng_capped = replace(ng_prof, max_daily_loss_rs=4_000.0)
        rm.record_closed_trade(t1, ng_capped)
        rm.record_closed_trade(t2, ng_capped)
        # Immediately after -> paused
        v_paused = rm.evaluate(sig, ng_capped, {}, 75.0, now + timedelta(minutes=20))
        self.assertFalse(v_paused.approved)
        self.assertEqual(v_paused.reason_code, "CONSEC_LOSS_PAUSE")
        # After 15m cooldown expires -> lane resumes automatically with remaining daily room capping to 1 lot
        v_resumed = rm.evaluate(sig, ng_capped, {}, 75.0, now + timedelta(minutes=35))
        self.assertTrue(v_resumed.approved, f"Expected resume after cooldown, got {v_resumed.reason_code}")
        self.assertEqual(v_resumed.lots, 1)

    def test_shared_150k_time_aware_capital_pool_and_account_kill_switch(self) -> None:
        rm = RiskManager()
        morning = datetime(2026, 12, 9, 10, 30)
        evening = datetime(2026, 12, 9, 18, 0)
        crude_prof = cfg.PROFILES["CRUDEOIL"]
        nse_prof = cfg.PROFILES["NSE_STOCK"]

        # Morning: NSE gets Rs 1.2L priority, Crude soft-capped at Rs 30k
        self.assertEqual(rm.effective_lane_capital(nse_prof, morning), 120_000.0)
        self.assertEqual(rm.effective_lane_capital(crude_prof, morning), 30_000.0)
        # Evening (>=15:25): Crude unlocks Rs 1.1L from the shared Rs 1.5L pool
        self.assertEqual(rm.effective_lane_capital(crude_prof, evening), 110_000.0)

        # Crude option costing Rs 20,000/lot with tight SL (Rs 1,500/lot):
        # Morning -> capped to 1 lot (Rs 30k ceiling); Evening -> scales up to 2 lots (Rs 1.1L ceiling)
        crd_c = m.Contract("CRUDEOIL", "MCX_FO", "MCX_FO|CRD_POOL", "CRUDEOIL26DEC7600CE", m.Side.CE, 7600.0, date(2026, 12, 16), 100, 0.10)
        sig_am = m.Signal("S_AM", m.Lane.MCX_CRUDE, "CRUDEOIL", "CRUDEOIL", m.Side.CE, morning, 7600.0, 20.0, "DONCHIAN_5M", crd_c, 200.0, 0.5, 15.0, 7572.0)
        sig_pm = m.Signal("S_PM", m.Lane.MCX_CRUDE, "CRUDEOIL", "CRUDEOIL", m.Side.CE, evening, 7600.0, 20.0, "DONCHIAN_5M", crd_c, 200.0, 0.5, 15.0, 7572.0)
        v_am = rm.evaluate(sig_am, crude_prof, {}, 80.0, morning)
        v_pm = rm.evaluate(sig_pm, crude_prof, {}, 80.0, evening)
        self.assertTrue(v_am.approved and v_pm.approved)
        self.assertEqual(v_am.lots, 1)
        self.assertEqual(v_pm.lots, 2)

        # Account-level daily loss kill switch (-Rs 9,000 combined across NSE + Crude)
        t_nse = m.ClosedTrade(
            "TN1", m.Lane.NSE_STOCKS, "NSE_STOCK", "RELIANCE", "NSE_FO|R1", "RELIANCE26DEC1400CE",
            m.Side.CE, 500, 1, morning, morning + timedelta(minutes=10), 30.0, 19.0, 5.0, "EXIT_OPT_SL",
            -5500.0, 80.0, -5580.0, -2.2, 0.0, -2.2, 2, 0,
        )
        t_crd = m.ClosedTrade(
            "TC1", m.Lane.MCX_CRUDE, "CRUDEOIL", "CRUDEOIL", crd_c.instrument_key, crd_c.trading_symbol,
            m.Side.CE, 100, 1, evening, evening + timedelta(minutes=10), 200.0, 165.0, 15.0, "EXIT_OPT_SL",
            -3500.0, 80.0, -3580.0, -2.3, 0.0, -2.3, 2, 0,
        )
        from unittest.mock import patch
        rm.record_closed_trade(t_nse, nse_prof)
        rm.record_closed_trade(t_crd, crude_prof)
        with patch.object(cfg, "ACCOUNT_MAX_DAILY_LOSS_RS", 9_000.0):
            v_kill = rm.evaluate(sig_pm, crude_prof, {}, 80.0, evening + timedelta(minutes=30))
        self.assertFalse(v_kill.approved)
        self.assertEqual(v_kill.reason_code, "ACCOUNT_DAILY_LOSS")

    def test_primary_ofi_intrabar_early_ignition_nse_stock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            res = InstrumentResolver(cache_dir=rdir)
            md = MarketDataStore()
            risk = RiskManager()
            strat = StrategyEngine(md, res, risk, reports_dir=rdir)
            res.load_records([
                {
                    "segment": "NSE_FO",
                    "instrument_type": "CE",
                    "instrument_key": "NSE_FO|REL_IGN",
                    "trading_symbol": "RELIANCE26DEC1400CE",
                    "asset_symbol": "RELIANCE",
                    "expiry": "2026-12-29",
                    "strike_price": 1400.0,
                    "lot_size": 500,
                    "tick_size": 5.0,
                }
            ])
            t0 = datetime(2026, 12, 9, 10, 0)
            bars = [
                m.Bar(
                    "NSE_EQ|REL_IGN",
                    5,
                    t0 - timedelta(minutes=5 * (26 - i)),
                    1384.0 + i * 0.4,
                    1388.0 + i * 0.4,
                    1380.0 + i * 0.4,
                    1386.0 + i * 0.4,
                    100_000,
                )
                for i in range(26)
            ]
            md.seed_bars("NSE_EQ|REL_IGN", 5, bars)
            md.set_daily_levels("NSE_EQ|REL_IGN", pdh=1400.0, pdl=1380.0, daily_close=1395.0, daily_ema20=1385.0)

            # Feed 6 aggressive bullish ticks with strong OFI, positive tape delta, bullish micro-skew, LTP=1401.5 (<=0.35 ATR past PDH 1400)
            now = datetime(2026, 12, 9, 10, 12, 10)
            last_uq = None
            for k in range(6):
                tk = now + timedelta(seconds=k)
                px = 1400.2 + k * 0.25
                uq = m.Quote(
                    instrument_key="NSE_EQ|REL_IGN",
                    ts=tk,
                    ltp=px,
                    bid=px - 0.10,
                    ask=px,
                    bid_depth=(m.DepthLevel(px - 0.10, 5000 + k * 2000, 10),),
                    ask_depth=(m.DepthLevel(px, 400, 2),),
                    vtt=500_000 + k * 5000,
                    ltq=5000,
                    atp=1396.0,
                )
                md.on_tick(uq)
                last_uq = uq

            now_eval = now + timedelta(seconds=6)
            md.quotes["NSE_FO|REL_IGN"] = m.Quote(
                instrument_key="NSE_FO|REL_IGN",
                ts=now_eval,
                ltp=30.0,
                bid=29.90,
                ask=30.10,
                bid_depth=(m.DepthLevel(29.90, 5000, 5),),
                ask_depth=(m.DepthLevel(30.10, 5000, 5),),
                vtt=250_000,
                delta=0.55,
            )
            ev, sig, verdict = strat.evaluate_intrabar_ignition(
                profile_key="NSE_STOCK",
                symbol="RELIANCE",
                underlying_key="NSE_EQ|REL_IGN",
                quote=last_uq,
                now=now_eval,
                ws_connected=True,
                last_tick_ts=now_eval,
                open_positions={},
            )
            self.assertIsNotNone(ev)
            self.assertEqual(ev.status, m.DecisionStatus.SIGNAL_QUEUED, f"Unexpected reject: {ev.reason_code}")
            self.assertIsNotNone(sig)
            self.assertEqual(sig.setup_reason, "OFI_EARLY_IGNITION")
            self.assertTrue(verdict.approved)

    def test_anti_chase_filters_and_min_opt_risk_floor(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            res = InstrumentResolver(cache_dir=rdir)
            md = MarketDataStore()
            risk = RiskManager()
            strat = StrategyEngine(md, res, risk, reports_dir=rdir)
            res.load_records([
                {
                    "segment": "MCX_FO",
                    "instrument_type": "PE",
                    "instrument_key": "MCX_FO|NG_PE",
                    "trading_symbol": "NATGASMINI26DEC335PE",
                    "asset_symbol": "NATGASMINI",
                    "expiry": "2026-12-23",
                    "strike_price": 335.0,
                    "lot_size": 250,
                    "tick_size": 5.0,
                }
            ])
            t_end = datetime(2026, 12, 8, 17, 20)
            # Case 1: Overextended late breakdown bar (> 0.80 ATR past Donchian low) MUST be blocked LIVE
            bars_chase = []
            for i in range(30):
                bt = t_end - timedelta(minutes=5 * (29 - i))
                if i < 29:
                    px = 345.0 - i * 0.30
                    bars_chase.append(m.Bar("MCX_FO|NGFUT_C", 5, bt, px + 0.25, px + 0.5, px - 0.5, px, 1000))
                else:
                    # Drops 2.5 pts below Donchian low (> 0.80 ATR extension) -> OVEREXTENDED
                    bars_chase.append(m.Bar("MCX_FO|NGFUT_C", 5, bt, 336.4, 336.5, 333.5, 333.6, 2200))
            md.seed_bars("MCX_FO|NGFUT_C", 5, bars_chase)
            now = datetime(2026, 12, 8, 17, 25, 1)
            md.quotes["MCX_FO|NG_PE"] = m.Quote(
                instrument_key="MCX_FO|NG_PE", ts=now, ltp=21.0, bid=20.9, ask=21.0,
                bid_depth=(m.DepthLevel(20.9, 10, 2),), ask_depth=(m.DepthLevel(21.0, 10, 2),),
                vtt=250, delta=-0.45,
            )
            ev_c, sig_c, _ = strat.evaluate_bar_close(
                "NATGASMINI", "NATGASMINI", "MCX_FO|NGFUT_C", bars_chase[-1], now, True, now, {}
            )
            self.assertEqual(ev_c.status, m.DecisionStatus.REJECTED_ELIGIBILITY, f"Got {ev_c.status}:{ev_c.reason_code}")
            self.assertEqual(ev_c.reason_code, "OVEREXTENDED")
            self.assertIsNone(sig_c)

            # Case 2: Clean early breakdown with tiny ATR -> MIN_OPT_RISK_PCT (8%) floor enforces >= 1.70 pts on Rs 21 option
            bars_clean = []
            for i in range(30):
                bt = t_end - timedelta(minutes=5 * (29 - i))
                if i < 29:
                    px = 338.0 - i * 0.05
                    bars_clean.append(m.Bar("MCX_FO|NGFUT_OK", 5, bt, px + 0.2, px + 0.4, px - 0.4, px, 1000))
                else:
                    bars_clean.append(m.Bar("MCX_FO|NGFUT_OK", 5, bt, 336.5, 336.6, 335.9, 336.0, 2000))
            md.seed_bars("MCX_FO|NGFUT_OK", 5, bars_clean)
            ev_ok, sig_ok, v_ok = strat.evaluate_bar_close(
                "NATGASMINI", "NATGASMINI", "MCX_FO|NGFUT_OK", bars_clean[-1], now, True, now, {}
            )
            self.assertEqual(ev_ok.status, m.DecisionStatus.SIGNAL_QUEUED, f"Unexpected reject: {ev_ok.reason_code}")
            self.assertIsNotNone(sig_ok)
            self.assertTrue(v_ok.approved)
            # 8% of Rs 21.0 = 1.68 -> rounded to Rs 0.05 tick = 1.70 (never 0.70 noise stop!)
            self.assertGreaterEqual(sig_ok.opt_risk_pts, 1.65)
            # Unified exit is now enabled for NATGASMINI too
            self.assertTrue(cfg.PROFILES["NATGASMINI"].use_unified_exit)

    def test_wed_crude_eia_flatten_nse_counter_nifty_rs_and_lane_status(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            pm = PositionManager(reports_dir=rdir)
            crd_c = m.Contract("CRUDEOIL", "MCX_FO", "MCX_FO|CRD_EIA", "CRUDEOIL26DEC6000CE", m.Side.CE, 6000.0, date(2026, 12, 16), 100, 0.10)
            wed_eia = datetime(2026, 12, 9, 20, 56)  # Wednesday winter IST (20:55-21:10 EIA T-5m flatten)
            sig = m.Signal("S_EIA", m.Lane.MCX_CRUDE, "CRUDEOIL", "CRUDEOIL", m.Side.CE, wed_eia - timedelta(minutes=20), 6000.0, 20.0, "DONCHIAN_5M", crd_c, 150.0, 0.5, 12.0, 5972.0)
            exe = ExecutionEngine(reports_dir=rdir, execution_mode="PAPER")
            q_eia = m.Quote(crd_c.instrument_key, wed_eia - timedelta(minutes=20), 150.0, 149.5, 150.5,
                            ask_depth=(m.DepthLevel(150.5, 1),))
            fill = exe.submit_paper_order(sig.lane, cfg.PROFILES["CRUDEOIL"], sig.symbol, sig.contract, m.OrderSide.BUY, 1, q_eia, wed_eia - timedelta(minutes=20))
            pos = pm.open_position(sig, fill)
            # Un-locked (active_rung == 0) Crude position MUST flatten before Wed EIA spike
            self.assertEqual(pm.check_clock_exit(pos.trade_id, wed_eia), "EXIT_EIA_FLATTEN")
            self.assertEqual(pm.check_clock_exit(pos.trade_id, wed_eia + timedelta(minutes=10)), "EXIT_EIA_FLATTEN")
            # Already profit-locked (active_rung >= 1) runner rides on its floor
            pos.active_rung = 1
            self.assertIsNone(pm.check_clock_exit(pos.trade_id, wed_eia))

            # NSE Counter-NIFTY Relative Strength guard blocks weak-RS CE against bearish NIFTY 15m
            res = InstrumentResolver(cache_dir=rdir)
            md = MarketDataStore()
            rm = RiskManager()
            strat = StrategyEngine(md, res, rm, reports_dir=rdir)
            t_end = datetime(2026, 12, 9, 10, 30)
            nif_bars = [
                m.Bar(cfg.NIFTY_SPOT_KEY, 15, t_end - timedelta(minutes=15 * (25 - i)), 25000.0 - i * 8.0, 25005.0 - i * 8.0, 24990.0 - i * 8.0, 24995.0 - i * 8.0, 1000)
                for i in range(26)
            ]
            stk_15 = [
                m.Bar("NSE_EQ|SBIN_RS", 15, t_end - timedelta(minutes=15 * (25 - i)), 820.0 - i * 0.4, 821.0 - i * 0.4, 819.0 - i * 0.4, 819.5 - i * 0.4, 50_000)
                for i in range(26)
            ]
            stk_5 = []
            for i in range(26):
                bt = t_end - timedelta(minutes=5 * (25 - i))
                if i < 25:
                    px = 805.0 + i * 0.15
                    stk_5.append(m.Bar("NSE_EQ|SBIN_RS", 5, bt, px - 0.5, px + 0.8, px - 0.8, px, 50_000))
                else:
                    stk_5.append(m.Bar("NSE_EQ|SBIN_RS", 5, bt, 809.0, 812.0, 808.8, 811.5, 120_000))
            md.seed_bars(cfg.NIFTY_SPOT_KEY, 15, nif_bars)
            md.seed_bars("NSE_EQ|SBIN_RS", 15, stk_15)
            md.seed_bars("NSE_EQ|SBIN_RS", 5, stk_5)
            md.set_daily_levels("NSE_EQ|SBIN_RS", pdh=810.0, pdl=795.0, daily_close=808.0, daily_ema20=800.0)
            ev, sig_rs, _ = strat.evaluate_bar_close(
                "NSE_STOCK", "SBIN", "NSE_EQ|SBIN_RS", stk_5[-1], t_end + timedelta(seconds=1), True, t_end + timedelta(seconds=1), {}
            )
            self.assertEqual(ev.reason_code, "COUNTER_NIFTY_WEAK_RS")
            self.assertIsNone(sig_rs)

            # RiskManager.lane_status exposes cooldown_remaining_min, max_daily_loss_rs, and stepdown_active
            prof_c = cfg.PROFILES["CRUDEOIL"]
            for idx in range(2):
                ct = m.ClosedTrade(
                    f"TL{idx}", m.Lane.MCX_CRUDE, "CRUDEOIL", "CRUDEOIL", crd_c.instrument_key, crd_c.trading_symbol,
                    m.Side.CE, 100, 1, wed_eia - timedelta(minutes=40 - idx * 10), wed_eia - timedelta(minutes=35 - idx * 10),
                    150.0, 138.0, 12.0, "EXIT_OPT_SL", -1200.0, 80.0, -1280.0, -1.06, 0.0, -1.06, 1, 0,
                )
                rm.record_closed_trade(ct, prof_c)
            ls = rm.lane_status(m.Lane.MCX_CRUDE, prof_c, now=wed_eia - timedelta(minutes=20))
            self.assertTrue(ls["stepdown_active"])
            self.assertGreater(ls["cooldown_remaining_min"], 0.0)
            self.assertEqual(ls["max_daily_loss_rs"], prof_c.max_daily_loss_rs)
            self.assertEqual(ls["entry_window"], "0930-2230")


    def test_nse_unified_hard_profit_target_and_exact_r(self) -> None:
        from strategy import exits
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            pm = PositionManager(reports_dir=rdir)
            exe = ExecutionEngine(reports_dir=rdir, execution_mode="PAPER")
            prof_nse = cfg.PROFILES["NSE_STOCK"]
            prof_crd = cfg.PROFILES["CRUDEOIL"]
            now = datetime(2026, 12, 9, 10, 15)

            # 1) 2-lot ICICIBANK (700/lot, entry=25.00, 1R=2.00 pts = Rs 2,800): TP = 25.00 + 2250/700 = 28.20 (+1.60R gross)
            icici_c = m.Contract("ICICIBANK", "NSE_FO", "NSE_FO|ICICI_PE", "ICICIBANK 1670 PE 29 DEC 26", m.Side.PE, 1670.0, date(2026, 12, 29), 700, 0.05)
            sig_i = m.Signal("S_TP1", m.Lane.NSE_STOCKS, "NSE_STOCK", "ICICIBANK", m.Side.PE, now, 1665.0, 5.0, "OFI_EARLY_IGNITION", icici_c, 24.95, -0.45, 2.00, 1672.5)
            q_in = m.Quote(icici_c.instrument_key, now, 24.95, 24.90, 24.95, ask_depth=(m.DepthLevel(24.95, 5000),))
            f_in = exe.submit_paper_order(sig_i.lane, prof_nse, sig_i.symbol, icici_c, m.OrderSide.BUY, 2, q_in, now)
            pos = pm.open_position(sig_i, f_in)
            self.assertAlmostEqual(pos.entry_fill, 25.00, places=2)
            self.assertAlmostEqual(pos.position_1r_inr, 2800.0, places=2)

            tgt_px = exits.compute_unified_target_px(pos.entry_fill, pos.opt_risk_pts, icici_c.lot_size, icici_c.tick_size, prof_nse)
            self.assertAlmostEqual(tgt_px, 28.20, places=2)

            # 1-tick spoof at 28.30 must NOT trigger EXIT_PROFIT_TARGET
            t1 = now + timedelta(minutes=5)
            self.assertIsNone(pm.on_tick(pos.trade_id, 28.30, 1658.0, t1))
            # Pulling back to 27.70 confirms peak=27.70 (+1.35R) -> synced Stage 2 SL locks >= 26.55
            self.assertIsNone(pm.on_tick(pos.trade_id, 27.70, 1659.0, t1 + timedelta(seconds=1)))
            self.assertEqual(pos.exit_stage, "STAGE2_UNIFIED_TRAIL")
            self.assertGreaterEqual(pos.current_opt_sl, 26.55)

            # 2 consecutive ticks >= 28.20 MUST trigger EXIT_PROFIT_TARGET
            self.assertIsNone(pm.on_tick(pos.trade_id, 28.20, 1657.0, t1 + timedelta(seconds=2)))
            rsn = pm.on_tick(pos.trade_id, 28.25, 1656.8, t1 + timedelta(seconds=3))
            self.assertEqual(rsn, "EXIT_PROFIT_TARGET")
            self.assertEqual(pos.exit_stage, "STAGE3_PROFIT_TARGET")

            # Exact net-of-charges R verification (zero inflation/fabrication)
            q_out = m.Quote(icici_c.instrument_key, t1 + timedelta(seconds=3), 28.25, 28.25, 28.30, bid_depth=(m.DepthLevel(28.25, 5000),))
            f_out = exe.submit_paper_order(pos.lane, prof_nse, pos.symbol, icici_c, m.OrderSide.SELL, pos.lots, q_out, t1 + timedelta(seconds=3), True, rsn)
            closed = pm.close_position(pos.trade_id, f_out)
            expected_gross = (closed.exit_fill - closed.entry_fill) * pos.total_units
            expected_net = expected_gross - closed.charges_inr
            expected_net_r = round(expected_net / pos.position_1r_inr, 4)
            self.assertAlmostEqual(closed.gross_pnl_inr, expected_gross, places=2)
            self.assertAlmostEqual(closed.net_pnl_inr, expected_net, places=2)
            self.assertAlmostEqual(closed.net_r, expected_net_r, places=4)
            self.assertGreater(closed.net_r, 1.50)
            self.assertLess(closed.net_r, (closed.exit_fill - closed.entry_fill) / pos.opt_risk_pts)

            # 2) Wide-1R 1-lot RELIANCE (lot=500, 1R=4.50 pts = Rs 2,250): min_r=1.50 floor prevents premature 1.0R exit
            rel_tgt = exits.compute_unified_target_px(30.00, 4.50, 500, 0.05, prof_nse)
            self.assertAlmostEqual(rel_tgt, 36.75, places=2)  # 30.00 + 1.50 * 4.50 = 36.75 (+Rs 3,375 gross)

            # 3) MCX CRUDEOIL hard target: 180.0 + 2.25 * 14.0 = 211.5 (Rs 3,150/lot <= Rs 3,500 cap)
            self.assertAlmostEqual(exits.compute_unified_target_px(180.0, 14.0, 100, 0.10, prof_crd), 211.5, places=2)

    def test_v37_instant_profit_lock_deep_breach_stock_targets_and_mcx_trail(self) -> None:
        from strategy import exits
        prof_nse = cfg.PROFILES["NSE_STOCK"]
        prof_crd = cfg.PROFILES["CRUDEOIL"]
        prof_ng = cfg.PROFILES["NATGASMINI"]

        # 1) All 10+ NSE stocks have calibrated per-stock hard target points
        for sym in cfg.STOCK_UNIVERSE:
            self.assertIn(sym, cfg.SYMBOL_HARD_TARGET_PTS)
            self.assertGreater(cfg.SYMBOL_HARD_TARGET_PTS[sym], 0.0)
        self.assertAlmostEqual(exits.compute_unified_target_px(25.00, 2.00, 700, 0.05, prof_nse, symbol="ICICIBANK"), 28.20, places=2)
        self.assertAlmostEqual(exits.compute_unified_target_px(80.00, 6.40, 225, 0.05, prof_nse, symbol="TCS"), 90.00, places=2)
        self.assertAlmostEqual(exits.compute_unified_target_px(26.00, 2.00, 750, 0.05, prof_nse, symbol="SBIN"), 29.15, places=2)
        # MCX Crude & NatGas active hard targets + tighter S2 base keep (0.60)
        self.assertAlmostEqual(exits.compute_unified_target_px(195.0, 15.0, 100, 0.10, prof_crd, symbol="CRUDEOIL"), 228.8, places=2)
        self.assertAlmostEqual(exits.compute_unified_target_px(20.0, 1.55, 250, 0.05, prof_ng, symbol="NATGASMINI"), 23.10, places=2)
        self.assertAlmostEqual(prof_crd.unified_stage1_trigger_r, 0.75, places=2)
        self.assertAlmostEqual(prof_crd.unified_trail_base_keep, 0.60, places=2)
        self.assertAlmostEqual(prof_ng.unified_stage1_trigger_r, 0.75, places=2)
        self.assertAlmostEqual(prof_ng.unified_trail_base_keep, 0.60, places=2)

        # 2) Open-risk minor touch still uses 3-tick confirm, while deep breach (>=0.15R below SL) exits on 1 tick
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            pm = PositionManager(reports_dir=rdir)
            exe = ExecutionEngine(reports_dir=rdir, execution_mode="PAPER")
            now = datetime(2026, 12, 9, 10, 30)
            c = m.Contract("ICICIBANK", "NSE_FO", "NSE_FO|ICICI_V37", "ICICIBANK 1670 PE 29 DEC 26", m.Side.PE, 1670.0, date(2026, 12, 29), 700, 0.05)
            sig = m.Signal("S_V37", m.Lane.NSE_STOCKS, "NSE_STOCK", "ICICIBANK", m.Side.PE, now, 1665.0, 5.0, "OFI_EARLY_IGNITION", c, 24.95, -0.45, 2.00, 1672.5)
            q_in = m.Quote(c.instrument_key, now, 24.95, 24.90, 24.95, ask_depth=(m.DepthLevel(24.95, 5000),))
            f_in = exe.submit_paper_order(sig.lane, prof_nse, sig.symbol, c, m.OrderSide.BUY, 2, q_in, now)
            pos = pm.open_position(sig, f_in)
            # Initial SL = 23.00 (opt_risk_pts = 2.00). Minor touch at 22.95 (< 0.15R = 0.30 below SL) -> waits for 3 ticks
            self.assertIsNone(pm.on_tick(pos.trade_id, 22.95, 1666.0, now + timedelta(seconds=10)))
            self.assertEqual(pos.sl_breach_ticks, 1)
            # Deep breach at 22.65 (0.35 pts >= 0.30 pts below 23.00 SL) -> instant 1-tick exit!
            self.assertEqual(pm.on_tick(pos.trade_id, 22.65, 1667.0, now + timedelta(seconds=11)), "EXIT_OPT_SL")

    def test_v38_restart_cache_bust_and_sse_lifecycle_hardening(self) -> None:
        tpl = (PKG_DIR / "dashboard" / "templates" / "mcx_dashboard.html").read_text(encoding="utf-8")
        js = (PKG_DIR / "dashboard" / "static" / "mcx_dashboard.js").read_text(encoding="utf-8")
        py = (PKG_DIR / "dashboard" / "paper_dashboard.py").read_text(encoding="utf-8")

        # 1) Cache-busting query params on static assets + no-store index response
        self.assertIn("/static/mcx_dashboard.css?v={{ boot_ts }}", tpl)
        self.assertIn("/static/mcx_dashboard.js?v={{ boot_ts }}", tpl)
        self.assertIn('name="mcx-csrf-token"', tpl)
        self.assertIn('name="mcx-boot-ts"', tpl)
        self.assertIn('render_template("mcx_dashboard.html", boot_ts=boot_ts, csrf_token=csrf_token)', py)
        self.assertIn("no-store, no-cache, must-revalidate", py)

        # 2) /health exposes feed_state & market_closed; /api/stream sends retry directive
        self.assertIn('"feed_state": str(st.get("feed_state", ""))', py)
        self.assertIn('"market_closed": bool(st.get("market_closed", False))', py)
        self.assertIn('yield "retry: 2000\\n\\n"', py)

        # 3) JS restart wait, transition auto-sync (even when Paused), SSE watchdog & page lifecycle hooks
        self.assertIn("ensureTransitionSync", js)
        self.assertIn("sseWatchdogTimer", js)
        self.assertIn("inFlightState", js)
        self.assertIn('window.addEventListener("pagehide", stopLiveStream)', js)
        self.assertIn('document.addEventListener("visibilitychange"', js)
        self.assertIn('window.addEventListener("online"', js)


if __name__ == "__main__":
    unittest.main()
