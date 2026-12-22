"""Domain tests: execution engine, charges, position manager, risk manager, full pipeline & audit defect repros."""

from __future__ import annotations

import ast
import asyncio
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import gzip
import io
import json
import os
from pathlib import Path
import re
import signal
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.request

import daemon as dmod
import daemon as dm
from core import clock
from core import config as cfg
from core import models as m
from core.pricing import (
    book_price,
    compute_order_charges,
    round_to_tick,
    upstox_order_quantity,
)
from dashboard import analytics
from dashboard.filter_governance import load_experiments
from dashboard import paper_dashboard as pdash
from execution import exits
from execution.execution_engine import ExecutionEngine
from execution.position_manager import PositionManager
from execution.risk_manager import RiskManager
from feed.instrument_resolver import InstrumentResolver, trading_days_between
from feed.market_data import MarketDataStore
from feed.upstox_broker_api import UpstoxBrokerAPI
from feed import v3_feed
from feed.v3_feed import UpstoxV3FeedClient
from shadow.shadow_evaluator import ShadowEvaluator, _PendingExitVariant
from shadow.shadow_lab import ShadowPosition, ShadowStrategyLab
from strategy.strategy_engine import StrategyEngine

ROOT_DIR = Path(__file__).resolve().parent.parent
PKG_DIR = ROOT_DIR



def _sample_contract(
    *,
    symbol: str = "CRUDEOIL",
    exchange: str = "MCX_FO",
    key: str = "MCX_FO|OPT_TEST",
    tsym: str = "CRUDEOIL 26APR 6000 CE",
    side: m.Side = m.Side.CE,
    lot_size: int = 100,
    tick_size: float = 0.05,
) -> m.Contract:
    return m.Contract(
        symbol=symbol,
        exchange=exchange,
        instrument_key=key,
        trading_symbol=tsym,
        side=side,
        strike=6000.0,
        expiry=date(2026, 4, 20),
        lot_size=lot_size,
        tick_size=tick_size,
        freeze_qty=0,
    )


def _sample_signal_and_fill(
    now: datetime,
    *,
    contract: m.Contract | None = None,
    entry_fill: float = 100.0,
    opt_risk_pts: float = 20.0,
    underlying_price: float = 6050.0,
    underlying_sl: float = 6000.0,
) -> tuple[m.Signal, m.FillEvent]:
    c = contract or _sample_contract()
    sig = m.Signal(
        signal_id="SIG_TEST_01",
        lane=m.Lane.MCX_CRUDE,
        profile_key="CRUDEOIL",
        symbol=c.symbol,
        side=c.side,
        bar_ts=now,
        underlying_price=underlying_price,
        atr_value=30.0,
        setup_reason="DONCHIAN_5M",
        contract=c,
        signal_ask=entry_fill,
        delta_used=0.5,
        opt_risk_pts=opt_risk_pts,
        underlying_sl=underlying_sl,
    )
    fill = m.FillEvent(
        order_id="ORD_OPEN_01",
        client_tag="TEST_OPEN",
        lane=m.Lane.MCX_CRUDE,
        symbol=c.symbol,
        contract=c,
        order_side=m.OrderSide.BUY,
        filled_lots=1,
        fill_price=entry_fill,
        charges_inr=40.0,
        fill_ts=now,
    )
    return sig, fill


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
            # 2026-11-20 (Fri) -> 2026-11-24 (Tue) = 2 trading days -> blocked by NSE
            # min_dte=3!
            self.assertEqual(
                trading_days_between(date(2026, 11, 20), date(2026, 11, 24)), 2
            )
            self.assertIsNone(
                res.nearest_valid_expiry("INFY", min_dte=3, as_of=date(2026, 11, 20))
            )
            # 2026-11-18 (Wed) -> 2026-11-24 (Tue) = 4 trading days -> valid!
            exp = res.nearest_valid_expiry("INFY", min_dte=3, as_of=date(2026, 11, 18))
            if exp is None:
                self.fail("expected valid expiry")
            self.assertEqual(exp, date(2026, 11, 24))
            atm, itm1 = res.resolve_strikes("INFY", 1102.0, m.Side.CE, exp)
            if atm is None or itm1 is None:
                self.fail("expected atm and itm1 contracts")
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
            res.load_records(
                [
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
                ]
            )

            # Seed 26 warm-up 5m bars for RELIANCE (breaking PDH = 1400.0) & 15m NIFTY
            nif_bars = []
            rel_bars = []
            opt_bars = []
            for i in range(26):
                bt15 = datetime(2026, 11, 20, 10, 30) - timedelta(minutes=15 * (25 - i))
                bt5 = datetime(2026, 11, 20, 10, 30) - timedelta(minutes=5 * (25 - i))
                px_n = 24000.0 + i * 10.0
                nif_bars.append(
                    m.Bar(
                        cfg.NIFTY_SPOT_KEY,
                        15,
                        bt15,
                        px_n - 5,
                        px_n + 8,
                        px_n - 8,
                        px_n,
                        1000,
                    )
                )
                if i < 25:
                    px_r = 1388.0 + i * 0.4  # stays <= 1398.0 (below PDH 1400)
                    rel_bars.append(
                        m.Bar(
                            "NSE_EQ|REL",
                            5,
                            bt5,
                            px_r - 2,
                            px_r + 3,
                            px_r - 3,
                            px_r,
                            100_000,
                        )
                    )
                    opt_bars.append(
                        m.Bar("NSE_FO|REL_CE", 5, bt5, 28.0, 29.5, 27.5, 28.5, 20_000)
                    )
                else:
                    # Final 5m breakout bar closes at 1403.0 > PDH 1400.0 with strong
                    # body & 2x volume
                    rel_bars.append(
                        m.Bar(
                            "NSE_EQ|REL",
                            5,
                            bt5,
                            1398.0,
                            1404.0,
                            1397.5,
                            1403.0,
                            220_000,
                        )
                    )
                    # Option bar closes green > opt VWAP with 2.5x volume surge!
                    opt_bars.append(
                        m.Bar("NSE_FO|REL_CE", 5, bt5, 29.0, 32.5, 28.8, 32.0, 55_000)
                    )

            md.seed_bars(cfg.NIFTY_SPOT_KEY, 15, nif_bars)
            md.seed_bars("NSE_EQ|REL", 5, rel_bars)
            md.seed_bars("NSE_FO|REL_CE", 5, opt_bars)
            md.set_daily_levels(
                "NSE_EQ|REL",
                pdh=1400.0,
                pdl=1375.0,
                daily_close=1395.0,
                daily_ema20=1380.0,
            )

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
            md.quotes["NSE_EQ|REL"] = m.Quote("NSE_EQ|REL", now, rel_bars[-1].close, rel_bars[-1].close, rel_bars[-1].close)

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
            if ev is None:
                self.fail("expected decision event")
            self.assertEqual(
                ev.status,
                m.DecisionStatus.SIGNAL_QUEUED,
                f"Unexpected reject: {ev.reason_code}",
            )
            if sig is None or verdict is None:
                self.fail("expected signal and verdict")
            self.assertTrue(verdict.approved)
            self.assertGreaterEqual(verdict.lots, 1)
            self.assertLessEqual(verdict.lots, cfg.PROFILES["NSE_STOCK"].max_lots_cap)

            # Paper entry fill
            entry_fill = exe.submit_paper_order(
                sig.lane,
                cfg.PROFILES["NSE_STOCK"],
                sig.symbol,
                sig.contract,
                m.OrderSide.BUY,
                verdict.lots,
                q_opt,
                now,
            )
            pos = pm.open_position(sig, entry_fill)
            r_pts = pos.opt_risk_pts

            # Verify 2-tick confirmed peak arms Unified Stage 1/2 & disarms underlying
            # SL
            t1 = now + timedelta(minutes=3)
            self.assertIsNone(
                pm.on_tick(pos.trade_id, pos.entry_fill + 0.85 * r_pts, 1408.0, t1)
            )
            # 1st tick alone must not arm (2-tick peak confirmation)
            self.assertEqual(pos.active_rung, 0)
            self.assertIsNone(
                pm.on_tick(
                    pos.trade_id,
                    pos.entry_fill + 0.90 * r_pts,
                    1409.0,
                    t1 + timedelta(seconds=1),
                )
            )
            self.assertGreaterEqual(pos.active_rung, 1)
            self.assertFalse(pos.underlying_sl_active)
            s1_sl = pos.current_opt_sl
            self.assertGreater(s1_sl, pos.entry_fill)

            # Verify Stage 2 adaptive trail ratchets SL monotonically on 2-tick
            # confirmed runner peak (+1.50R, below 2.75R hard TP)
            t2 = now + timedelta(minutes=15)
            r2_bid = round_to_tick(pos.entry_fill + 1.50 * r_pts, 0.05)
            self.assertIsNone(pm.on_tick(pos.trade_id, r2_bid, 1420.0, t2))
            self.assertIsNone(
                pm.on_tick(
                    pos.trade_id, r2_bid + 0.05, 1420.5, t2 + timedelta(seconds=1)
                )
            )
            self.assertEqual(pos.exit_stage, "RUNG_2")
            self.assertGreater(pos.current_opt_sl, s1_sl)

            # Verify atomic crash/restart recovery preserves peak, active_rung,
            # exit_stage, and trailed SL
            pm2 = PositionManager(reports_dir=rdir)
            self.assertEqual(pm2.load_open_positions(), 1)
            rec_pos = pm2.open_positions[pos.trade_id]
            self.assertEqual(rec_pos.active_rung, pos.active_rung)
            self.assertEqual(rec_pos.exit_stage, "RUNG_2")
            self.assertAlmostEqual(rec_pos.current_opt_sl, pos.current_opt_sl, places=4)

            # Verify 1-tick instant profit-lock exit (v3.7) + shadow evaluation
            t3 = now + timedelta(minutes=25)
            breach_bid = round_to_tick(pos.current_opt_sl - 0.05, 0.05)
            rsn = pm.on_tick(pos.trade_id, breach_bid, 1412.0, t3)
            if rsn is None:
                self.fail("expected exit reason")
            self.assertEqual(rsn, "EXIT_RUNG2_FLOOR")
            exit_q = m.Quote(
                "NSE_FO|REL_CE",
                t3,
                breach_bid,
                breach_bid,
                breach_bid + 0.10,
                bid_depth=(m.DepthLevel(breach_bid, pos.total_units),),
            )
            ex_fill = exe.submit_paper_order(
                pos.lane,
                cfg.PROFILES["NSE_STOCK"],
                pos.symbol,
                pos.contract,
                m.OrderSide.SELL,
                pos.lots,
                exit_q,
                t3,
                True,
                rsn,
            )
            closed = pm.close_position(pos.trade_id, ex_fill)
            if closed is None:
                self.fail("expected closed trade")
            self.assertGreater(closed.net_pnl_inr, 0.0)
            shadow_rec = sh.evaluate_closed_trade(closed)
            variants = shadow_rec["variants"]
            if not isinstance(variants, dict):
                self.fail("expected variants dict")
            self.assertEqual(set(variants.keys()), set(cfg.SHADOW_VARIANTS.keys()))

    def test_risk_manager_blocks_tiny_1lot_natgasmini_and_sector_duplicates(
        self,
    ) -> None:
        rm = RiskManager()
        now = datetime(2026, 11, 20, 19, 0)
        ng_c = m.Contract(
            "NATGASMINI",
            "MCX_FO",
            "MCX_FO|NG",
            "NATGASMINI26DEC295CE",
            m.Side.CE,
            295.0,
            date(2026, 12, 23),
            250,
            0.05,
        )
        # 0.30 * 250 = Rs 75 < Rs 100 min_trade_risk_rs -> rejected!
        ng_tiny = m.Signal(
            "S1",
            m.Lane.MCX_NATGAS,
            "NATGASMINI",
            "NATGASMINI",
            m.Side.CE,
            now,
            295.0,
            2.0,
            "DONCHIAN_5M",
            ng_c,
            15.0,
            0.5,
            0.3,
            291.0,
        )
        verdict = rm.evaluate(ng_tiny, cfg.PROFILES["NATGASMINI"], {}, 75.0, now)
        self.assertFalse(verdict.approved)
        self.assertEqual(verdict.reason_code, "RISK_TOO_SMALL")

        # Realistic 5m NATGASMINI risk (3.00 * 250 = Rs 750 >= Rs 650 min_trade_risk_rs)
        # -> approved!
        ng_ok = m.Signal(
            "S2",
            m.Lane.MCX_NATGAS,
            "NATGASMINI",
            "NATGASMINI",
            m.Side.CE,
            now,
            295.0,
            2.0,
            "DONCHIAN_5M",
            ng_c,
            20.0,
            0.5,
            3.0,
            291.0,
        )
        verdict_ok = rm.evaluate(ng_ok, cfg.PROFILES["NATGASMINI"], {}, 78.0, now)
        self.assertTrue(
            verdict_ok.approved,
            "Expected realistic NATGASMINI 1-lot risk to pass, got "
            f"{verdict_ok.reason_code}",
        )

    def test_crudeoil_donchian_fallback_without_pdhl_and_vol_ratio_baseline(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            res = InstrumentResolver(cache_dir=rdir)
            md = MarketDataStore()
            risk = RiskManager()
            strat = StrategyEngine(md, res, risk, reports_dir=rdir)

            res.load_records(
                [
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
                ]
            )
            t_end = datetime(2026, 12, 8, 18, 0)
            bars_5 = []
            for i in range(30):
                bt = t_end - timedelta(minutes=5 * (29 - i))
                if i < 29:
                    px = 5985.0 + i * 0.5
                    bars_5.append(
                        m.Bar("MCX_FO|CRDFUT2", 5, bt, px - 5, px + 8, px - 8, px, 1000)
                    )
                else:
                    # Clean early Donchian breakout (within 0.85 ATR of breakout & 2.0
                    # ATR of VWAP) with 2x volume
                    bars_5.append(
                        m.Bar(
                            "MCX_FO|CRDFUT2",
                            5,
                            bt,
                            6000.0,
                            6012.0,
                            5999.0,
                            6010.0,
                            2000,
                        )
                    )
            md.seed_bars("MCX_FO|CRDFUT2", 5, bars_5)
            # Verify vol_ratio excludes current bar from baseline: 2000 / 1000 == 2.0
            # exact
            self.assertAlmostEqual(
                md.snapshot("MCX_FO|CRDFUT2", 5).vol_ratio, 2.0, places=4
            )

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
            md.quotes["MCX_FO|CRDFUT2"] = m.Quote("MCX_FO|CRDFUT2", now, bars_5[-1].close, bars_5[-1].close, bars_5[-1].close)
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
            if ev is None:
                self.fail("expected decision event")
            self.assertEqual(
                ev.status,
                m.DecisionStatus.SIGNAL_QUEUED,
                f"Unexpected reject: {ev.reason_code}",
            )
            if sig is None or verdict is None:
                self.fail("expected signal and verdict")
            self.assertEqual(sig.setup_reason, "DONCHIAN_5M")
            self.assertTrue(verdict.approved)

    def test_bod_paise_tick_size_normalization(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            res = InstrumentResolver(cache_dir=Path(td))
            res.load_records(
                [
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
                ]
            )
            rel_atm, _ = res.resolve_strikes(
                "RELIANCE", 1400.0, m.Side.CE, date(2026, 12, 29)
            )
            crd_atm, _ = res.resolve_strikes(
                "CRUDEOIL", 6000.0, m.Side.CE, date(2026, 12, 16)
            )
            crd_fut = res.nearest_future("CRUDEOIL", as_of=date(2026, 12, 7), min_dte=2)
            if rel_atm is None or crd_atm is None or crd_fut is None:
                self.fail("expected resolved contracts and future")
            self.assertAlmostEqual(rel_atm.tick_size, 0.05, places=4)
            self.assertAlmostEqual(crd_atm.tick_size, 0.10, places=4)
            self.assertAlmostEqual(crd_fut[4], 1.00, places=4)

    def test_mcx_g7_depth_and_vtt_in_lots(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            res = InstrumentResolver(cache_dir=rdir)
            md = MarketDataStore()
            risk = RiskManager()
            strat = StrategyEngine(md, res, risk, reports_dir=rdir)

            res.load_records(
                [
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
                ]
            )

            # Seed 26 5m bars + 25 60m bars in uptrend breaking PDH=6000
            t_end = datetime(2026, 12, 7, 18, 0)
            bars_5 = []
            for i in range(26):
                bt = t_end - timedelta(minutes=5 * (25 - i))
                if i < 25:
                    px = 5980.0 + i * 0.7
                    bars_5.append(
                        m.Bar(
                            "MCX_FO|CRDFUT", 5, bt, px - 10, px + 15, px - 15, px, 1000
                        )
                    )
                else:
                    bars_5.append(
                        m.Bar(
                            "MCX_FO|CRDFUT", 5, bt, 5995.0, 6012.0, 5993.0, 6010.0, 2200
                        )
                    )
            bars_60 = [
                m.Bar(
                    "MCX_FO|CRDFUT",
                    60,
                    t_end - timedelta(hours=25 - i),
                    5850 + i * 5,
                    5860 + i * 5,
                    5845 + i * 5,
                    5855 + i * 5,
                    4000,
                )
                for i in range(26)
            ]
            md.seed_bars("MCX_FO|CRDFUT", 5, bars_5)
            md.seed_bars("MCX_FO|CRDFUT", 60, bars_60)
            md.set_daily_levels(
                "MCX_FO|CRDFUT",
                pdh=6000.0,
                pdl=5880.0,
                daily_close=5980.0,
                daily_ema20=5900.0,
            )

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
            md.quotes["MCX_FO|CRDFUT"] = m.Quote("MCX_FO|CRDFUT", now, bars_5[-1].close, bars_5[-1].close, bars_5[-1].close)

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
            if ev is None:
                self.fail("expected decision event")
            self.assertEqual(
                ev.status,
                m.DecisionStatus.SIGNAL_QUEUED,
                f"Unexpected reject: {ev.reason_code}",
            )
            if sig is None or verdict is None:
                self.fail("expected signal and verdict")
            self.assertTrue(verdict.approved)

    def test_daemon_alert_and_sighup_hardening(self) -> None:
        import json
        import types
        from unittest import mock

        fake_flask: Any = types.ModuleType("flask")
        fake_flask.Flask = object
        fake_flask.Response = object
        fake_flask.jsonify = lambda *a, **k: None
        fake_flask.render_template = lambda *a, **k: ""
        fake_flask.request = None
        with mock.patch.dict(
            sys.modules, {"flask": fake_flask} if "flask" not in sys.modules else {}
        ):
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
                rows = [
                    json.loads(line)
                    for line in apath.read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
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
            res.load_records(
                [
                    {
                        "segment": "NSE_FO",
                        "instrument_type": "CE",
                        "instrument_key": "NSE_FO|ICICIBANK_CE",
                        "trading_symbol": "ICICIBANK26DEC1280CE",
                        "asset_symbol": "ICICIBANK",
                        "expiry": "2026-12-29",
                        "strike_price": 1280.0,
                        "lot_size": 700,
                        "tick_size": 5.0,
                    }
                ]
            )
            t_close = datetime(2026, 12, 8, 9, 25)
            bars = []
            for i in range(26):
                bt = t_close - timedelta(minutes=5 * (25 - i))
                px = 1275.0 + i * 0.15 if i < 25 else 1282.0
                bars.append(
                    m.Bar(
                        "NSE_EQ|ICICIBANK",
                        5,
                        bt,
                        px - 1.0,
                        px + 1.5,
                        px - 1.2,
                        px,
                        100_000 if i < 25 else 250_000,
                    )
                )
            md.seed_bars("NSE_EQ|ICICIBANK", 5, bars)
            md.set_daily_levels(
                "NSE_EQ|ICICIBANK",
                pdh=1280.0,
                pdl=1270.0,
                daily_close=1278.0,
                daily_ema20=1274.0,
            )

            now_open = datetime(2026, 12, 8, 9, 30, 1)
            md.quotes["NSE_FO|ICICIBANK_CE"] = m.Quote(
                instrument_key="NSE_FO|ICICIBANK_CE",
                ts=now_open,
                ltp=24.0,
                bid=23.90,
                ask=24.10,
                bid_depth=(m.DepthLevel(23.90, 2100, 3),),
                ask_depth=(m.DepthLevel(24.10, 2100, 3),),
                vtt=100_000,
                delta=0.55,
            )
            md.quotes["NSE_EQ|ICICIBANK"] = m.Quote("NSE_EQ|ICICIBANK", now_open, bars[-1].close, bars[-1].close, bars[-1].close)
            ev, sig, verdict = strat.evaluate_bar_close(
                profile_key="NSE_STOCK",
                symbol="ICICIBANK",
                underlying_key="NSE_EQ|ICICIBANK",
                bar=bars[-1],  # bar.ts is 09:25, closing at now=09:30:01
                now=now_open,
                ws_connected=True,
                last_tick_ts=now_open,
                open_positions={},
            )
            if ev is None:
                self.fail("expected decision event")
            self.assertEqual(
                ev.status,
                m.DecisionStatus.SIGNAL_QUEUED,
                f"Unexpected reject: {ev.reason_code}",
            )
            if sig is None or verdict is None:
                self.fail("expected signal and verdict")
            self.assertTrue(verdict.approved)

    def test_shadow_lab_5m_coil_and_rs_leader_work_on_5m(self) -> None:
        from shadow.shadow_lab import ShadowStrategyLab

        with tempfile.TemporaryDirectory() as td:
            lab = ShadowStrategyLab(reports_dir=Path(td))
            self.assertFalse(hasattr(lab, "evaluate_alternative_strategies"))
            self.assertFalse(hasattr(lab, "evaluate_intrabar_ignition"))
            self.assertFalse(hasattr(cfg, "SHADOW_STRATEGY_LAB_ENABLED"))
            self.assertFalse(hasattr(cfg, "SHADOW_STRATEGIES_BY_PROFILE"))

    def test_vwap_reclaim_reversal_fires_without_ema_cross(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            res = InstrumentResolver(cache_dir=rdir)
            md = MarketDataStore()
            risk = RiskManager()
            strat = StrategyEngine(md, res, risk, reports_dir=rdir)
            res.load_records(
                [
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
                ]
            )
            # Downtrend (EMA9 < EMA21) followed by sharp high-volume VWAP reclaim
            # reversal bar
            t_end = datetime(2026, 12, 8, 18, 0)
            bars_5 = []
            for i in range(26):
                bt = t_end - timedelta(minutes=5 * (25 - i))
                if i < 25:
                    px = 6060.0 - i * 3.0  # steadily falling -> EMA9 < EMA21
                    bars_5.append(
                        m.Bar(
                            "MCX_FO|CRD_REV_FUT",
                            5,
                            bt,
                            px + 2,
                            px + 4,
                            px - 4,
                            px,
                            1000,
                        )
                    )
                else:
                    # Strong bullish reversal bar reclaiming VWAP (~6024) on 2x volume
                    bars_5.append(
                        m.Bar(
                            "MCX_FO|CRD_REV_FUT",
                            5,
                            bt,
                            5990.0,
                            6035.0,
                            5988.0,
                            6032.0,
                            2200,
                        )
                    )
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
            md.quotes["MCX_FO|CRD_REV_FUT"] = m.Quote("MCX_FO|CRD_REV_FUT", now, bars_5[-1].close, bars_5[-1].close, bars_5[-1].close)
            # On CRUDEOIL, VWAP_RECLAIM_REV is disabled in Phase 1 (market-split setup
            # routing)
            ev_crd, sig_crd, _ = strat.evaluate_bar_close(
                profile_key="CRUDEOIL",
                symbol="CRUDEOIL",
                underlying_key="MCX_FO|CRD_REV_FUT",
                bar=bars_5[-1],
                now=now,
                ws_connected=True,
                last_tick_ts=now,
                open_positions={},
            )
            if ev_crd is None:
                self.fail("expected decision event")
            self.assertEqual(ev_crd.reason_code, "SETUP_DISABLED")
            self.assertIsNone(sig_crd)

            # On NATGASMINI, VWAP_RECLAIM_REV is allowed and fires without EMA cross
            res.load_records(
                [
                    {
                        "segment": "MCX_FO",
                        "instrument_type": "CE",
                        "instrument_key": "MCX_FO|NG_REV",
                        "trading_symbol": "NATGASMINI26DEC300CE",
                        "asset_symbol": "NATGASMINI",
                        "expiry": "2026-12-23",
                        "strike_price": 300.0,
                        "lot_size": 250,
                        "tick_size": 5.0,
                    }
                ]
            )
            ng_bars = []
            for i in range(26):
                bt = t_end - timedelta(minutes=5 * (25 - i))
                if i < 25:
                    px = 310.0 - i * 0.5
                    ng_bars.append(
                        m.Bar(
                            "MCX_FO|NG_REV_FUT",
                            5,
                            bt,
                            px + 0.3,
                            px + 0.6,
                            px - 0.6,
                            px,
                            1000,
                        )
                    )
                else:
                    ng_bars.append(
                        m.Bar(
                            "MCX_FO|NG_REV_FUT", 5, bt, 297.5, 306.0, 297.0, 305.5, 2200
                        )
                    )
            md.seed_bars("MCX_FO|NG_REV_FUT", 5, ng_bars)
            md.quotes["MCX_FO|NG_REV_FUT"] = m.Quote("MCX_FO|NG_REV_FUT", now, ng_bars[-1].close, ng_bars[-1].close, ng_bars[-1].close)
            md.quotes["MCX_FO|NG_REV"] = m.Quote(
                instrument_key="MCX_FO|NG_REV",
                ts=now,
                ltp=35.0,
                bid=34.8,
                ask=35.2,
                bid_depth=(m.DepthLevel(34.8, 10, 2),),
                ask_depth=(m.DepthLevel(35.2, 10, 2),),
                vtt=250,
                delta=0.55,
            )
            ev, sig, verdict = strat.evaluate_bar_close(
                profile_key="NATGASMINI",
                symbol="NATGASMINI",
                underlying_key="MCX_FO|NG_REV_FUT",
                bar=ng_bars[-1],
                now=now,
                ws_connected=True,
                last_tick_ts=now,
                open_positions={},
            )
            if ev is None:
                self.fail("expected decision event")
            self.assertEqual(
                ev.status,
                m.DecisionStatus.SIGNAL_QUEUED,
                f"Unexpected reject: {ev.reason_code}",
            )
            if sig is None or verdict is None:
                self.fail("expected signal and verdict")
            self.assertEqual(sig.side, m.Side.CE)
            self.assertEqual(sig.setup_reason, "VWAP_RECLAIM_REV")
            self.assertTrue(verdict.approved)

    def test_dynamic_multilot_capital_guard_and_rolling_r_recovery(self) -> None:
        rm = RiskManager()
        now = datetime(2026, 12, 8, 18, 0)
        ng_prof = cfg.PROFILES["NATGASMINI"]
        ng_c = m.Contract(
            "NATGASMINI",
            "MCX_FO",
            "MCX_FO|NG_DYN",
            "NATGASMINI26DEC295CE",
            m.Side.CE,
            295.0,
            date(2026, 12, 23),
            250,
            0.05,
        )
        # Tight SL (3.0 pts * 250 = Rs 750/lot >= Rs 650 min) -> fits 2 lots inside Rs
        # 2,500 risk & Rs 50,000 evening cap
        sig = m.Signal(
            "S_DYN",
            m.Lane.MCX_NATGAS,
            "NATGASMINI",
            "NATGASMINI",
            m.Side.CE,
            now,
            295.0,
            2.0,
            "DONCHIAN_5M",
            ng_c,
            25.0,
            0.5,
            3.0,
            291.0,
        )
        v = rm.evaluate(sig, ng_prof, {}, 75.0, now)
        self.assertTrue(v.approved)
        self.assertEqual(v.lots, 2)

        # Expensive option (ask=180 * 250 = Rs 45,000/lot) -> capital guard caps to 1
        # lot inside Rs 50,000 cap
        sig_exp = m.Signal(
            "S_CAP",
            m.Lane.MCX_NATGAS,
            "NATGASMINI",
            "NATGASMINI",
            m.Side.CE,
            now,
            295.0,
            2.0,
            "DONCHIAN_5M",
            ng_c,
            180.0,
            0.5,
            3.0,
            291.0,
        )
        v_cap = rm.evaluate(sig_exp, ng_prof, {}, 75.0, now)
        self.assertTrue(v_cap.approved)
        self.assertEqual(v_cap.lots, 1)

        # Rolling-R loss (-2.6R over 2 trades) triggers time-boxed pause, NOT permanent
        # day deadlock
        t1 = m.ClosedTrade(
            "T1",
            m.Lane.MCX_NATGAS,
            "NATGASMINI",
            "NATGASMINI",
            ng_c.instrument_key,
            ng_c.trading_symbol,
            m.Side.CE,
            250,
            1,
            now,
            now + timedelta(minutes=5),
            20.0,
            14.0,
            2.5,
            "EXIT_OPT_SL",
            -1500.0,
            75.0,
            -1575.0,
            -1.3,
            0.0,
            -1.3,
            1,
            0,
        )
        t2 = m.ClosedTrade(
            "T2",
            m.Lane.MCX_NATGAS,
            "NATGASMINI",
            "NATGASMINI",
            ng_c.instrument_key,
            ng_c.trading_symbol,
            m.Side.CE,
            250,
            1,
            now + timedelta(minutes=10),
            now + timedelta(minutes=15),
            20.0,
            14.0,
            2.5,
            "EXIT_OPT_SL",
            -1500.0,
            75.0,
            -1575.0,
            -1.3,
            0.0,
            -1.3,
            1,
            0,
        )
        from dataclasses import replace

        ng_capped = replace(ng_prof, max_daily_loss_rs=4_000.0, consec_loss_cooldown_min=15)
        rm.record_closed_trade(t1, ng_capped)
        rm.record_closed_trade(t2, ng_capped)
        # Immediately after -> paused
        v_paused = rm.evaluate(sig, ng_capped, {}, 75.0, now + timedelta(minutes=20))
        self.assertFalse(v_paused.approved)
        self.assertEqual(v_paused.reason_code, "CONSEC_LOSS_PAUSE")
        # After 15m cooldown expires -> lane resumes automatically with remaining daily
        # room capping to 1 lot
        v_resumed = rm.evaluate(sig, ng_capped, {}, 75.0, now + timedelta(minutes=35))
        self.assertTrue(
            v_resumed.approved,
            f"Expected resume after cooldown, got {v_resumed.reason_code}",
        )
        self.assertEqual(v_resumed.lots, 1)

    def test_shared_150k_time_aware_capital_pool_and_account_kill_switch(self) -> None:
        rm = RiskManager()
        morning = datetime(2026, 12, 9, 10, 30)
        evening = datetime(2026, 12, 9, 18, 0)
        crude_prof = cfg.PROFILES["CRUDEOIL"]
        nse_prof = cfg.PROFILES["NSE_STOCK"]

        # Morning: NSE gets Rs 1.2L priority, Crude soft-capped at Rs 60k
        self.assertEqual(rm.effective_lane_capital(nse_prof, morning), 120_000.0)
        self.assertEqual(rm.effective_lane_capital(crude_prof, morning), 60_000.0)
        # Evening (>=15:25): Crude unlocks Rs 1.1L from the shared Rs 1.5L pool
        self.assertEqual(rm.effective_lane_capital(crude_prof, evening), 110_000.0)

        # Crude option costing Rs 35,000/lot with tight SL (Rs 1,500/lot):
        # Morning -> capped to 1 lot (Rs 60k ceiling); Evening -> scales up to 2 lots
        # (Rs 1.1L ceiling)
        crd_c = m.Contract(
            "CRUDEOIL",
            "MCX_FO",
            "MCX_FO|CRD_POOL",
            "CRUDEOIL26DEC7600CE",
            m.Side.CE,
            7600.0,
            date(2026, 12, 16),
            100,
            0.10,
        )
        sig_am = m.Signal(
            "S_AM",
            m.Lane.MCX_CRUDE,
            "CRUDEOIL",
            "CRUDEOIL",
            m.Side.CE,
            morning,
            7600.0,
            20.0,
            "DONCHIAN_5M",
            crd_c,
            350.0,
            0.5,
            15.0,
            7572.0,
        )
        sig_pm = m.Signal(
            "S_PM",
            m.Lane.MCX_CRUDE,
            "CRUDEOIL",
            "CRUDEOIL",
            m.Side.CE,
            evening,
            7600.0,
            20.0,
            "DONCHIAN_5M",
            crd_c,
            350.0,
            0.5,
            15.0,
            7572.0,
        )
        v_am = rm.evaluate(sig_am, crude_prof, {}, 80.0, morning)
        v_pm = rm.evaluate(sig_pm, crude_prof, {}, 80.0, evening)
        self.assertTrue(v_am.approved and v_pm.approved)
        self.assertEqual(v_am.lots, 1)
        self.assertEqual(v_pm.lots, 2)

        # Account-level daily loss kill switch (-Rs 9,000 combined across NSE + Crude)
        t_nse = m.ClosedTrade(
            "TN1",
            m.Lane.NSE_STOCKS,
            "NSE_STOCK",
            "RELIANCE",
            "NSE_FO|R1",
            "RELIANCE26DEC1400CE",
            m.Side.CE,
            500,
            1,
            morning,
            morning + timedelta(minutes=10),
            30.0,
            19.0,
            5.0,
            "EXIT_OPT_SL",
            -5500.0,
            80.0,
            -5580.0,
            -2.2,
            0.0,
            -2.2,
            2,
            0,
        )
        t_crd = m.ClosedTrade(
            "TC1",
            m.Lane.MCX_CRUDE,
            "CRUDEOIL",
            "CRUDEOIL",
            crd_c.instrument_key,
            crd_c.trading_symbol,
            m.Side.CE,
            100,
            1,
            evening,
            evening + timedelta(minutes=10),
            200.0,
            165.0,
            15.0,
            "EXIT_OPT_SL",
            -3500.0,
            80.0,
            -3580.0,
            -2.3,
            0.0,
            -2.3,
            2,
            0,
        )
        from unittest.mock import patch

        rm.record_closed_trade(t_nse, nse_prof)
        rm.record_closed_trade(t_crd, crude_prof)
        with patch.object(cfg, "ACCOUNT_MAX_DAILY_LOSS_RS", 9_000.0):
            v_kill = rm.evaluate(
                sig_pm, crude_prof, {}, 80.0, evening + timedelta(minutes=30)
            )
        self.assertFalse(v_kill.approved)
        self.assertEqual(v_kill.reason_code, "ACCOUNT_DAILY_LOSS")

    def test_primary_ofi_intrabar_early_ignition_nse_stock(self) -> None:
        # Phase 1 purged OFI_EARLY_IGNITION from StrategyEngine (44t, -Rs 27,633 bleed).
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            strat = StrategyEngine(
                MarketDataStore(),
                InstrumentResolver(cache_dir=rdir),
                RiskManager(),
                reports_dir=rdir,
            )
            self.assertFalse(hasattr(strat, "evaluate_intrabar_ignition"))

    def test_anti_chase_filters_and_min_opt_risk_floor(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            res = InstrumentResolver(cache_dir=rdir)
            md = MarketDataStore()
            risk = RiskManager()
            strat = StrategyEngine(md, res, risk, reports_dir=rdir)
            res.load_records(
                [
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
                ]
            )
            t_end = datetime(2026, 12, 8, 17, 20)
            now = datetime(2026, 12, 8, 17, 25, 1)
            # Clean breakdown with tiny ATR -> MIN_OPT_RISK_PCT (8%) floor enforces >=
            # 2.80 pts on Rs 35 option (2.80*250 = Rs 700 >= Rs 650)
            md.quotes["MCX_FO|NG_PE"] = m.Quote(
                instrument_key="MCX_FO|NG_PE",
                ts=now,
                ltp=35.0,
                bid=34.9,
                ask=35.0,
                bid_depth=(m.DepthLevel(34.9, 10, 2),),
                ask_depth=(m.DepthLevel(35.0, 10, 2),),
                vtt=250,
                delta=-0.45,
            )
            bars_clean = []
            for i in range(30):
                bt = t_end - timedelta(minutes=5 * (29 - i))
                if i < 29:
                    px = 338.0 - i * 0.05
                    bars_clean.append(
                        m.Bar(
                            "MCX_FO|NGFUT_OK",
                            5,
                            bt,
                            px + 0.2,
                            px + 0.4,
                            px - 0.4,
                            px,
                            1000,
                        )
                    )
                else:
                    bars_clean.append(
                        m.Bar(
                            "MCX_FO|NGFUT_OK", 5, bt, 336.5, 336.6, 335.9, 336.0, 2000
                        )
                    )
            md.seed_bars("MCX_FO|NGFUT_OK", 5, bars_clean)
            md.quotes["MCX_FO|NGFUT_OK"] = m.Quote("MCX_FO|NGFUT_OK", now, bars_clean[-1].close, bars_clean[-1].close, bars_clean[-1].close)
            ev_ok, sig_ok, v_ok = strat.evaluate_bar_close(
                "NATGASMINI",
                "NATGASMINI",
                "MCX_FO|NGFUT_OK",
                bars_clean[-1],
                now,
                True,
                now,
                {},
            )
            if ev_ok is None:
                self.fail("expected decision event")
            self.assertEqual(
                ev_ok.status,
                m.DecisionStatus.SIGNAL_QUEUED,
                f"Unexpected reject: {ev_ok.reason_code}",
            )
            if sig_ok is None or v_ok is None:
                self.fail("expected signal and verdict")
            self.assertTrue(v_ok.approved)
            # 8% of Rs 35.0 = 2.80 (never tiny noise stop!)
            self.assertGreaterEqual(sig_ok.opt_risk_pts, 2.75)
            self.assertFalse(hasattr(cfg.PROFILES["NATGASMINI"], "use_unified_exit"))

    def test_wed_crude_eia_flatten_nse_counter_nifty_rs_and_lane_status(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            pm = PositionManager(reports_dir=rdir)
            crd_c = m.Contract(
                "CRUDEOIL",
                "MCX_FO",
                "MCX_FO|CRD_EIA",
                "CRUDEOIL26DEC6000CE",
                m.Side.CE,
                6000.0,
                date(2026, 12, 16),
                100,
                0.10,
            )
            wed_eia = datetime(
                2026, 12, 9, 20, 56
            )  # Wednesday winter IST (20:55-21:10 EIA T-5m flatten)
            sig = m.Signal(
                "S_EIA",
                m.Lane.MCX_CRUDE,
                "CRUDEOIL",
                "CRUDEOIL",
                m.Side.CE,
                wed_eia - timedelta(minutes=20),
                6000.0,
                20.0,
                "DONCHIAN_5M",
                crd_c,
                150.0,
                0.5,
                12.0,
                5972.0,
            )
            exe = ExecutionEngine(reports_dir=rdir, execution_mode="PAPER")
            q_eia = m.Quote(
                crd_c.instrument_key,
                wed_eia - timedelta(minutes=20),
                150.0,
                149.5,
                150.5,
                ask_depth=(m.DepthLevel(150.5, 1),),
            )
            fill = exe.submit_paper_order(
                sig.lane,
                cfg.PROFILES["CRUDEOIL"],
                sig.symbol,
                sig.contract,
                m.OrderSide.BUY,
                1,
                q_eia,
                wed_eia - timedelta(minutes=20),
            )
            pos = pm.open_position(sig, fill)
            # Un-locked (active_rung == 0) Crude position MUST flatten before Wed EIA
            # spike
            self.assertEqual(
                pm.check_clock_exit(pos.trade_id, wed_eia), "EXIT_EIA_FLATTEN"
            )
            self.assertEqual(
                pm.check_clock_exit(pos.trade_id, wed_eia + timedelta(minutes=10)),
                "EXIT_EIA_FLATTEN",
            )
            # Already profit-locked (active_rung >= 1) runner rides on its floor
            pos.active_rung = 1
            self.assertIsNone(pm.check_clock_exit(pos.trade_id, wed_eia))

            # NSE Counter-NIFTY Relative Strength guard blocks weak-RS CE against
            # bearish NIFTY 15m
            res = InstrumentResolver(cache_dir=rdir)
            md = MarketDataStore()
            rm = RiskManager()
            strat = StrategyEngine(md, res, rm, reports_dir=rdir)
            t_end = datetime(2026, 12, 9, 10, 30)
            nif_bars = [
                m.Bar(
                    cfg.NIFTY_SPOT_KEY,
                    15,
                    t_end - timedelta(minutes=15 * (25 - i)),
                    25000.0 - i * 8.0,
                    25005.0 - i * 8.0,
                    24990.0 - i * 8.0,
                    24995.0 - i * 8.0,
                    1000,
                )
                for i in range(26)
            ]
            stk_15 = [
                m.Bar(
                    "NSE_EQ|SBIN_RS",
                    15,
                    t_end - timedelta(minutes=15 * (25 - i)),
                    820.0 - i * 0.4,
                    821.0 - i * 0.4,
                    819.0 - i * 0.4,
                    819.5 - i * 0.4,
                    50_000,
                )
                for i in range(26)
            ]
            stk_5 = []
            for i in range(26):
                bt = t_end - timedelta(minutes=5 * (25 - i))
                if i < 25:
                    px = 805.0 + i * 0.15
                    stk_5.append(
                        m.Bar(
                            "NSE_EQ|SBIN_RS",
                            5,
                            bt,
                            px - 0.5,
                            px + 0.8,
                            px - 0.8,
                            px,
                            50_000,
                        )
                    )
                else:
                    stk_5.append(
                        m.Bar(
                            "NSE_EQ|SBIN_RS", 5, bt, 809.0, 812.0, 808.8, 811.5, 120_000
                        )
                    )
            md.seed_bars(cfg.NIFTY_SPOT_KEY, 15, nif_bars)
            md.seed_bars("NSE_EQ|SBIN_RS", 15, stk_15)
            md.seed_bars("NSE_EQ|SBIN_RS", 5, stk_5)
            md.set_daily_levels(
                "NSE_EQ|SBIN_RS",
                pdh=810.0,
                pdl=795.0,
                daily_close=808.0,
                daily_ema20=800.0,
            )
            md.quotes["NSE_EQ|SBIN_RS"] = m.Quote("NSE_EQ|SBIN_RS", t_end + timedelta(seconds=1), stk_5[-1].close, stk_5[-1].close, stk_5[-1].close)
            from unittest.mock import patch

            with patch.dict(
                cfg.FILTER_ACTION, {"COUNTER_NIFTY_WEAK_RS": "LIVE"}, clear=False
            ):
                ev, sig_rs, _ = strat.evaluate_bar_close(
                    "NSE_STOCK",
                    "SBIN",
                    "NSE_EQ|SBIN_RS",
                    stk_5[-1],
                    t_end + timedelta(seconds=1),
                    True,
                    t_end + timedelta(seconds=1),
                    {},
                )
            if ev is None:
                self.fail("expected decision event")
            self.assertEqual(ev.reason_code, "COUNTER_NIFTY_WEAK_RS")
            self.assertIsNone(sig_rs)

            # RiskManager.lane_status exposes cooldown_remaining_min, max_daily_loss_rs,
            # and stepdown_active
            prof_c = cfg.PROFILES["CRUDEOIL"]
            for idx in range(prof_c.consec_loss_limit):
                ct = m.ClosedTrade(
                    f"TL{idx}",
                    m.Lane.MCX_CRUDE,
                    "CRUDEOIL",
                    "CRUDEOIL",
                    crd_c.instrument_key,
                    crd_c.trading_symbol,
                    m.Side.CE,
                    100,
                    1,
                    wed_eia - timedelta(minutes=50 - idx * 10),
                    wed_eia - timedelta(minutes=45 - idx * 10),
                    150.0,
                    138.0,
                    12.0,
                    "EXIT_OPT_SL",
                    -1200.0,
                    80.0,
                    -1280.0,
                    -1.06,
                    0.0,
                    -1.06,
                    1,
                    0,
                )
                rm.record_closed_trade(ct, prof_c)
            ls = rm.lane_status(
                m.Lane.MCX_CRUDE, prof_c, now=wed_eia - timedelta(minutes=20)
            )
            self.assertTrue(ls["stepdown_active"])
            self.assertGreater(ls["cooldown_remaining_min"], 0.0)
            self.assertEqual(ls["max_daily_loss_rs"], prof_c.max_daily_loss_rs)
            self.assertEqual(ls["entry_window"], "1330-2230")


class TestAudit20261215Repro(unittest.TestCase):
    # -------------------------------------------------------------------------
    # DEFECT-01: PositionManager.close_position crash consistency
    # -------------------------------------------------------------------------
    def test_defect_01_close_position_crash_consistency(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            now = datetime(2026, 4, 15, 11, 0, tzinfo=clock.IST)
            pm = PositionManager(reports_dir=tmp_path)
            sig, fill = _sample_signal_and_fill(now)
            pos = pm.open_position(sig, fill)

            exit_fill = m.FillEvent(
                order_id="ORD_EXIT_01",
                client_tag="TEST_EXIT",
                lane=pos.lane,
                symbol=pos.symbol,
                contract=pos.contract,
                order_side=m.OrderSide.SELL,
                filled_lots=pos.lots,
                fill_price=110.0,
                charges_inr=40.0,
                fill_ts=now + timedelta(minutes=5),
                is_exit=True,
                exit_reason="EXIT_TARGET",
            )

            with patch.object(
                pm,
                "_append_closed_trade",
                side_effect=OSError("Simulated crash before trades.jsonl"),
            ):
                with self.assertRaises(OSError):
                    pm.close_position(pos.trade_id, exit_fill)

            persisted = json.loads(
                (tmp_path / "open_positions.json").read_text(encoding="utf-8")
            )
            self.assertIn(
                pos.trade_id,
                persisted,
                "DEFECT-01: close_position() erased open_positions.json BEFORE "
                "appending to trades.jsonl; "
                "crash between them drops the trade from both stores.",
            )

    def test_defect_02_bod_master_validates_before_persisting(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            resolver = InstrumentResolver(cache_dir=tmp_path)
            today = date(2026, 4, 15)

            with patch.object(
                urllib.request,
                "urlopen",
                return_value=io.BytesIO(b"NOT_VALID_GZIP_BYTES"),
            ):
                with self.assertRaises(RuntimeError):
                    resolver.refresh_bod_master(today=today)

            cache_file = tmp_path / f"bod_complete_{today.isoformat()}.json.gz"
            self.assertFalse(
                cache_file.exists(),
                "DEFECT-02: refresh_bod_master() persisted unvalidated corrupt bytes "
                f"to {cache_file.name} "
                "before verifying gzip/JSON integrity.",
            )

    def test_defect_03_params_renderer_rejects_non_finite_floats(self) -> None:
        orig_src = (ROOT_DIR / "trading_params.py").read_text(encoding="utf-8")
        with self.assertRaises(
            ValueError,
            msg= (
                "DEFECT-03: _render_updated_params_source() accepted float('nan') and "
                "passed ast.parse() as identifier 'nan'."
            ),
        ):
            pdash._render_updated_params_source(
                orig_src, {"scalars": {"OPT_STOP_DEEP_BREACH_R": float("nan")}}
            )

    def test_defect_04_snapshot_quote_must_not_reset_last_tick_ts(self) -> None:
        q: asyncio.Queue = asyncio.Queue()
        feed = UpstoxV3FeedClient(q)
        snap_ts = datetime(2026, 4, 15, 11, 0, tzinfo=clock.IST)
        snap_quote = m.Quote(
            instrument_key="MCX_FO|CRUDE_FUT",
            ts=snap_ts,
            ltp=6000.0,
            bid=5999.0,
            ask=6001.0,
            is_snapshot=True,
        )

        class _FakeWS:
            def __init__(self) -> None:
                self._sent = False

            async def send(self, _payload: bytes) -> None:
                return None

            async def close(self) -> None:
                return None

            async def ping(self):
                return asyncio.sleep(0)

            async def recv(self) -> bytes:
                if not self._sent:
                    self._sent = True
                    return b"FAKE_SNAPSHOT_FRAME"
                feed.request_stop()
                raise asyncio.TimeoutError()

        class _FakeConnectCM:
            async def __aenter__(self):
                return _FakeWS()

            async def __aexit__(self, *args):
                return False

        import websockets

        with (
            patch.object(
                feed, "_authorize_ws_url", return_value="wss://fake.local/feed"
            ),
            patch.object(feed, "decode_protobuf_frame", return_value=[snap_quote]),
            patch.object(websockets, "connect", return_value=_FakeConnectCM()),
        ):
            asyncio.run(feed.run_forever(lambda: True))

        self.assertIsNone(
            feed.last_tick_ts,
            "DEFECT-04: Reconnect initial_feed snapshot (is_snapshot=True) overwrote "
            "feed.last_tick_ts, "
            "defeating the 30s feed-stale circuit breaker.",
        )

    def test_defect_05_future_timestamp_quote_must_not_poison_store(self) -> None:
        store = MarketDataStore()
        key = "MCX_FO|CRUDE_FUT"
        t0 = datetime(2026, 4, 15, 11, 0, 0, tzinfo=clock.IST)

        store.on_tick(
            m.Quote(instrument_key=key, ts=t0, ltp=6000.0, bid=5999.0, ask=6001.0)
        )
        store.on_tick(
            m.Quote(
                instrument_key=key,
                ts=t0 + timedelta(minutes=30),
                ltp=6050.0,
                bid=6049.0,
                ask=6051.0,
            )
        )
        store.on_tick(
            m.Quote(
                instrument_key=key,
                ts=t0 + timedelta(seconds=5),
                ltp=6002.0,
                bid=6001.0,
                ask=6003.0,
            )
        )

        latest = store.latest_quote(key)
        if latest is None:
            self.fail("expected latest quote")
        self.assertAlmostEqual(
            latest.ltp,
            6002.0,
            places=4,
            msg=(
                f"DEFECT-05: Future-timestamped quote poisoned _last_quote[{key}].ts; "
                "subsequent valid tick (ltp=6002.0) was dropped "
                f"(latest.ltp={latest.ltp})."
            ),
        )

    def test_defect_06_checkpoint_rollback_reconciles_active_experiments(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            fake_root = tmp_path / "repo"
            rdir = tmp_path / "reports"
            cp_dir = fake_root / "checkpoints" / "params_history"
            cp_dir.mkdir(parents=True, exist_ok=True)
            rdir.mkdir(parents=True, exist_ok=True)

            orig_params_src = (ROOT_DIR / "trading_params.py").read_text(
                encoding="utf-8"
            )
            (fake_root / "trading_params.py").write_text(
                orig_params_src, encoding="utf-8"
            )
            backup_rel = "checkpoints/params_history/trading_params_20260415_110000.py"
            (fake_root / backup_rel).write_text(orig_params_src, encoding="utf-8")

            (rdir / "checkpoints.jsonl").write_text(
                json.dumps(
                    {
                        "id": "20260415_110000",
                        "ts": "2026-04-15T11:00:00+05:30",
                        "version": cfg.STRATEGY_VERSION,
                        "note": "test cp",
                        "backup_file": backup_rel,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            (rdir / "filter_experiments.json").write_text(
                json.dumps(
                    {
                        "active": {
                            "GLOBAL::TEST_FILTER": {
                                "id": "EXP_001",
                                "filter_name": "TEST_FILTER",
                                "scope": "GLOBAL",
                                "old_mode": "LIVE",
                                "new_mode": "SHADOW",
                                "started_at": "2026-04-15T11:00:00+05:30",
                                "checkpoint_id": "20260415_110000",
                            }
                        },
                        "history": [],
                    }
                ),
                encoding="utf-8",
            )

            with (
                patch.object(pdash, "PKG_DIR", fake_root),
                patch.object(cfg, "CHECKPOINTS_DIR", cp_dir),
                patch.object(cfg, "CODE_FREEZE_UNTIL", ""),
                patch.object(cfg, "reload_params", lambda: None),
                patch.object(cfg, "validate_config", lambda *_a, **_k: None),
                patch.object(pdash, "_check_csrf", lambda _tok, _act="": None),
            ):
                app = pdash.create_app(lambda: {}, reports_dir=rdir)
                client = app.test_client()
                resp = client.post(
                    "/api/checkpoints/rollback", json={"id": "20260415_110000"}
                )
                self.assertEqual(resp.status_code, 200)

            exp_after = load_experiments(rdir)
            self.assertFalse(
                exp_after.get("active"),
                "DEFECT-06: api_checkpoints_rollback() restored trading_params.py "
                "without reconciling "
                "filter_experiments.json, leaving active experiments stuck.",
            )

    def test_defect_07_dashboard_js_graduate_handler_uses_defined_function(
        self,
    ) -> None:
        js_src = (ROOT_DIR / "dashboard" / "static" / "mcx_dashboard.js").read_text(
            encoding="utf-8"
        )
        grad_idx = js_src.find("/api/experiments/graduate")
        self.assertNotEqual(
            grad_idx,
            -1,
            "Could not locate /api/experiments/graduate in mcx_dashboard.js",
        )
        handler_snippet = js_src[grad_idx : grad_idx + 800]

        if "loadState(" in handler_snippet:
            defined = bool(
                re.search(
                    r"\b(?:async\s+)?function\s+loadState\s*\(|\b(?:const|let|var)\s+loadState\s*=",
                    js_src,
                )
            )
            self.assertTrue(
                defined,
                "DEFECT-07: /api/experiments/graduate handler calls loadState(), "
                "which is never defined in dashboard/static/mcx_dashboard.js (actual "
                "function is refreshOnce).",
            )

    def test_defect_08_restore_risk_preserves_manual_lane_pause(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            rdir = tmp_path / "reports"
            cdir = tmp_path / "cache"
            with (
                patch.object(cfg, "REPORTS_DIR", rdir),
                patch.object(cfg, "CACHE_DIR", cdir),
                patch.object(
                    dm, "send_desktop_alert", lambda *a, **k: tmp_path / "alerts.jsonl"
                ),
            ):
                daemon = dm.ExpansionDaemon(check_env_exists=False)
                (rdir / "trades.jsonl").write_text("", encoding="utf-8")

                res = daemon.toggle_lane_pause("MCX_CRUDE", True)
                self.assertTrue(res["ok"])
                self.assertTrue(daemon.risk.is_lane_paused("MCX_CRUDE"))

                daemon._restore_risk_from_trades_ledger("2026-04-15")
                self.assertTrue(
                    daemon.risk.is_lane_paused("MCX_CRUDE"),
                    "DEFECT-08: _restore_risk_from_trades_ledger() replaced self.risk "
                    "= RiskManager() "
                    "without preserving _manual_lane_paused, silently unpausing "
                    "MCX_CRUDE.",
                )

    def test_defect_09_decode_protobuf_frame_handles_malformed_bytes(self) -> None:
        client = UpstoxV3FeedClient(asyncio.Queue())
        malformed = b"\x08" + (b"\x80" * 16)
        try:
            quotes = client.decode_protobuf_frame(malformed)
        except Exception as exc:
            self.fail(
                f"DEFECT-09: decode_protobuf_frame() raised {type(exc).__name__} on "
                "malformed binary frame "
                f"instead of returning []: {exc}"
            )
        self.assertEqual(quotes, [])

    def test_defect_10_null_data_json_payload_handled_without_attribute_error(
        self,
    ) -> None:
        api = UpstoxBrokerAPI(
            token_provider=lambda: "dummy-token",
            http_opener=lambda _req, _timeout: {"status": "success", "data": None},
        )
        try:
            api.get_funds_and_margin()
        except AttributeError as exc:
            self.fail(
                "DEFECT-10: UpstoxBrokerAPI.get_funds_and_margin raised "
                f"AttributeError on data=None: {exc}"
            )
        except (RuntimeError, ValueError, KeyError, OSError) as exc:
            self.assertIsNotNone(exc)

        with (
            patch.object(
                urllib.request,
                "urlopen",
                return_value=io.BytesIO(b'{"status":"success","data":null}'),
            ),
            patch(
                "feed.v3_feed.read_access_token_readonly", return_value="dummy-token"
            ),
        ):
            client = UpstoxV3FeedClient(asyncio.Queue())
            try:
                client._authorize_ws_url()
            except AttributeError as exc:
                self.fail(
                    "DEFECT-10: UpstoxV3FeedClient._authorize_ws_url raised "
                    f"AttributeError on data=None: {exc}"
                )
            except (RuntimeError, ValueError, KeyError, OSError) as exc:
                self.assertIsNotNone(exc)

    def test_defect_11_gov_cache_does_not_recompute_on_same_sync_key_after_error(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            calls = {"n": 0}

            def _failing_gov(*_args, **_kwargs):
                calls["n"] += 1
                raise RuntimeError("simulated governance failure")

            with patch.object(pdash, "evaluate_filter_governance", _failing_gov):
                app = pdash.create_app(lambda: {}, reports_dir=tmp_path)
                client = app.test_client()
                r1 = client.get("/api/state")
                r2 = client.get("/api/state")
                self.assertEqual(r1.status_code, 200)
                self.assertEqual(r2.status_code, 200)

            self.assertEqual(
                calls["n"],
                1,
                f"DEFECT-11: evaluate_filter_governance() was re-executed {calls['n']} "
                "times for unchanged "
                "sync_key because the exception handler failed to update "
                "_gov_cache['sync_key'].",
            )

    def test_defect_12_shadow_lab_init_survives_corrupt_open_shadows_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            (tmp_path / "open_shadows.json").write_text(
                "{CORRUPT_JSON", encoding="utf-8"
            )
            try:
                lab = ShadowStrategyLab(reports_dir=tmp_path)
            except Exception as exc:
                self.fail(
                    "DEFECT-12: ShadowStrategyLab.__init__() crashed with "
                    f"{type(exc).__name__} "
                    f"on corrupt open_shadows.json: {exc}"
                )
            self.assertEqual(len(lab.open_shadows), 0)

    def test_defect_14_clock_helpers_normalize_utc_datetimes_to_ist(self) -> None:
        # Wednesday 2026-04-15 14:35 UTC == 20:05 IST (inside US-DST CRUDEOIL EIA
        # blackout 19:55-20:20 IST)
        utc_dt = datetime(2026, 4, 15, 14, 35, tzinfo=timezone.utc)
        ist_dt = clock.to_ist(utc_dt)

        self.assertTrue(clock.is_eia_blackout("CRUDEOIL", ist_dt))
        self.assertTrue(
            clock.is_eia_blackout("CRUDEOIL", utc_dt),
            "DEFECT-14: clock.is_eia_blackout() did not convert UTC-aware datetime to "
            "IST "
            "(evaluated 14:35 instead of 20:05 IST).",
        )

    def test_defect_15_clock_watchdog_sets_bootstrapping_during_rollover(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            rollover_now = datetime(2026, 4, 15, 9, 5, tzinfo=clock.IST)
            observed: List[bool] = []

            with (
                patch.object(cfg, "REPORTS_DIR", tmp_path / "reports"),
                patch.object(cfg, "CACHE_DIR", tmp_path / "cache"),
                patch.object(
                    dm, "send_desktop_alert", lambda *a, **k: tmp_path / "alerts.jsonl"
                ),
                patch.object(clock, "now_ist", return_value=rollover_now),
                patch.object(dm, "is_trading_day", return_value=True),
                patch.object(dm, "should_auto_shutdown", return_value=False),
                patch.object(cfg, "WATCHDOG_REST_POLL_SEC", 0.01),
            ):
                daemon = dm.ExpansionDaemon(check_env_exists=False)
                daemon._bootstrap_day = "2026-04-14"

                def _fake_bootstrap() -> tuple[List[str], List[str]]:
                    observed.append(bool(daemon._bootstrapping))
                    daemon._bootstrap_day = "2026-04-15"
                    daemon._stop_event.set()
                    return [], []

                async def _noop_sub(*_a, **_k) -> None:
                    return None

                with (
                    patch.object(
                        daemon.resolver, "refresh_holidays_from_upstox", lambda: None
                    ),
                    patch.object(
                        daemon, "_bootstrap_instruments_and_candles", _fake_bootstrap
                    ),
                    patch.object(daemon.feed, "subscribe", _noop_sub),
                    patch.object(daemon.feed, "unsubscribe", _noop_sub),
                ):
                    asyncio.run(daemon._clock_watchdog())

            self.assertEqual(
                observed,
                [True],
                "DEFECT-15: _clock_watchdog() invoked "
                "_bootstrap_instruments_and_candles() with "
                f"self._bootstrapping={observed} instead of [True].",
            )

    def test_defect_16_tick_router_persists_u_sl_breach_ticks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            rdir = tmp_path / "reports"
            now = datetime(2026, 4, 15, 11, 0, tzinfo=clock.IST)

            with (
                patch.object(cfg, "REPORTS_DIR", rdir),
                patch.object(cfg, "CACHE_DIR", tmp_path / "cache"),
                patch.object(
                    dm, "send_desktop_alert", lambda *a, **k: tmp_path / "alerts.jsonl"
                ),
                patch.object(clock, "now_ist", return_value=now),
            ):
                daemon = dm.ExpansionDaemon(check_env_exists=False)
                c = _sample_contract()
                sig, fill = _sample_signal_and_fill(
                    now,
                    contract=c,
                    entry_fill=100.0,
                    underlying_price=6050.0,
                    underlying_sl=6000.0,
                )
                pos = daemon.positions.open_position(sig, fill)
                pos.last_live_bid = 90.0
                daemon.positions.persist_open_positions()

                ukey = "MCX_FO|CRUDE_FUT"
                daemon._symbol_to_ukey["CRUDEOIL"] = ukey
                daemon._subscribed_keys.add(ukey)

                breach_quote = m.Quote(
                    instrument_key=ukey, ts=now, ltp=5995.0, bid=5994.0, ask=5996.0
                )

                async def _run_one_tick() -> None:
                    await daemon.tick_queue.put(breach_quote)
                    task = asyncio.create_task(daemon._tick_router())
                    for _ in range(50):
                        if daemon.tick_queue.empty() and pos.u_sl_breach_ticks > 0:
                            break
                        await asyncio.sleep(0.01)
                    daemon._stop_event.set()
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

                asyncio.run(_run_one_tick())
                self.assertEqual(pos.u_sl_breach_ticks, 1)

                persisted = json.loads(
                    (rdir / "open_positions.json").read_text(encoding="utf-8")
                )
                self.assertEqual(
                    persisted[pos.trade_id]["u_sl_breach_ticks"],
                    1,
                    "DEFECT-16: _tick_router incremented pos.u_sl_breach_ticks in "
                    "memory to 1 "
                    "without calling persist_open_positions().",
                )

    def test_defect_17_round_to_tick_consistent_half_up(self) -> None:
        r1 = round_to_tick(10.025, 0.05)
        r2 = round_to_tick(10.075, 0.05)
        self.assertTrue(
            r1 == 10.05 and r2 == 10.10,
            "DEFECT-17: round_to_tick() exhibits IEEE-754 float/banker's rounding "
            "drift: "
            f"round_to_tick(10.025, 0.05)={r1}, round_to_tick(10.075, 0.05)={r2}.",
        )

    def test_defect_18_fee_drag_pct_consistent_across_dashboard_modules(self) -> None:
        rows = [
            {
                "trade_id": "T1",
                "lane": "MCX_CRUDE",
                "symbol": "CRUDEOIL",
                "entry_ts": "2026-04-15T10:00:00+05:30",
                "exit_ts": "2026-04-15T10:15:00+05:30",
                "gross_pnl_inr": 1000.0,
                "charges_inr": 100.0,
                "net_pnl_inr": 900.0,
                "net_r": 0.9,
                "mfe_r": 1.0,
                "mae_r": -0.2,
                "lots": 1,
                "lot_size": 100,
                "initial_opt_risk_pts": 10.0,
            },
            {
                "trade_id": "T2",
                "lane": "MCX_CRUDE",
                "symbol": "CRUDEOIL",
                "entry_ts": "2026-04-15T11:00:00+05:30",
                "exit_ts": "2026-04-15T11:15:00+05:30",
                "gross_pnl_inr": -1200.0,
                "charges_inr": 100.0,
                "net_pnl_inr": -1300.0,
                "net_r": -1.3,
                "mfe_r": 0.1,
                "mae_r": -1.2,
                "lots": 1,
                "lot_size": 100,
                "initial_opt_risk_pts": 10.0,
            },
        ]
        kpi_analytics = analytics._compute_group_kpis(rows)
        kpi_brief = pdash._calc_trade_slice_stats(rows)
        self.assertAlmostEqual(
            kpi_brief["fee_drag_pct"],
            kpi_analytics["fee_drag_pct"],
            places=2,
            msg=(
                "DEFECT-18: fee_drag_pct diverges: "
                f"analytics._compute_group_kpis={kpi_analytics['fee_drag_pct']}% "
                "vs "
                f"paper_dashboard._calc_trade_slice_stats={kpi_brief['fee_drag_pct']}%."
            ),
        )

    def test_defect_19_shadow_lab_and_evaluator_exit_parity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            now = datetime(2026, 4, 15, 11, 0, tzinfo=clock.IST)
            c = _sample_contract()

            pm = PositionManager(reports_dir=tmp_path / "pm")
            sig, fill = _sample_signal_and_fill(
                now, contract=c, entry_fill=100.0, opt_risk_pts=20.0
            )
            pos = pm.open_position(sig, fill)

            lab = ShadowStrategyLab(reports_dir=tmp_path / "sh")
            sp = ShadowPosition(
                shadow_id="SH_01",
                category="GHOST",
                tag="TEST",
                lane=m.Lane.MCX_CRUDE,
                profile_key="CRUDEOIL",
                symbol=c.symbol,
                contract=c,
                entry_ts=now,
                entry_fill=100.0,
                initial_opt_sl=80.0,
                current_opt_sl=80.0,
                opt_risk_pts=20.0,
                underlying_entry=6050.0,
                underlying_sl=6000.0,
                peak_bid=100.0,
                last_live_bid=100.0,
                entry_charges_inr=40.0,
            )
            lab.open_shadows[sp.shadow_id] = sp

            # 2 consecutive ticks at 112.0 -> confirmed peak=112.0, MFE=0.60R (between
            # 0.55R and 0.70R)
            # with bearish option microstructure to trigger Mid-Zone G2R Shield.
            from types import SimpleNamespace

            bearish_micro = SimpleNamespace(
                ofi_z=-3.0, micro_skew_avg=-0.6, top3_flow_ratio=0.25, iv=None
            )
            t1 = now + timedelta(seconds=10)
            t2 = now + timedelta(seconds=12)
            pm.on_tick(
                pos.trade_id,
                112.0,
                6080.0,
                t1,
                opt_micro=bearish_micro,
                executable_bid=112.0,
            )
            pm.on_tick(
                pos.trade_id,
                112.0,
                6080.0,
                t2,
                opt_micro=bearish_micro,
                executable_bid=112.0,
            )
            lab.on_tick(c.instrument_key, 112.0, 6080.0, t1, opt_micro=bearish_micro)
            lab.on_tick(c.instrument_key, 112.0, 6080.0, t2, opt_micro=bearish_micro)

            self.assertAlmostEqual(
                sp.current_opt_sl,
                pos.current_opt_sl,
                places=4,
                msg=(
                    f"DEFECT-19: Mid-Zone G2R Shield parity drift at 0.60R MFE: "
                    f"ShadowStrategyLab.current_opt_sl={sp.current_opt_sl} (armed at "
                    "0.55R) vs "
                    f"PositionManager.current_opt_sl={pos.current_opt_sl} (threshold "
                    "0.70R)."
                ),
            )

            # 2. executable_bid pullback protection parity at >= 0.70R:
            # Push both positions to confirmed peak 115.0 (0.75R), then pull back to
            # 99.0 with bearish opt_micro.
            # Neither PositionManager nor ShadowStrategyLab should arm STAGE1_OFI_SHIELD
            # above live_bid (99.0).
            t3 = now + timedelta(seconds=14)
            t4 = now + timedelta(seconds=16)
            t5 = now + timedelta(seconds=18)
            pm.on_tick(
                pos.trade_id, 115.0, 6090.0, t3, opt_micro=None, executable_bid=115.0
            )
            pm.on_tick(
                pos.trade_id, 115.0, 6090.0, t4, opt_micro=None, executable_bid=115.0
            )
            lab.on_tick(c.instrument_key, 115.0, 6090.0, t3, opt_micro=None)
            lab.on_tick(c.instrument_key, 115.0, 6090.0, t4, opt_micro=None)

            pm.on_tick(
                pos.trade_id,
                99.0,
                6060.0,
                t5,
                opt_micro=bearish_micro,
                executable_bid=99.0,
            )
            lab.on_tick(c.instrument_key, 99.0, 6060.0, t5, opt_micro=bearish_micro)

            self.assertAlmostEqual(
                sp.current_opt_sl,
                pos.current_opt_sl,
                places=4,
                msg=(
                    "DEFECT-19: executable_bid pullback protection drift at 0.75R MFE "
                    "/ 99.0 bid: "
                    f"ShadowStrategyLab.current_opt_sl={sp.current_opt_sl} vs "
                    f"PositionManager.current_opt_sl={pos.current_opt_sl}."
                ),
            )

            # 3. _PendingExitVariant._check_stop must compute real u_healthy (not
            # hardcode True):
            # When underlying_ltp breaches underlying_sl (CE: 5990 <= 6000),
            # u_healthy=False must NOT suppress stop.
            pv = _PendingExitVariant(
                trade_id="T1",
                variant_id="V0_BASELINE",
                mode="UNIFIED",
                vspec={"stage1_r": 0.9, "stage2_r": 1.8},
                lane="MCX_CRUDE",
                profile_key="CRUDEOIL",
                symbol="CRUDEOIL",
                contract_key=c.instrument_key,
                entry_day="2026-04-15",
                entry_fill=100.0,
                r_pts=20.0,
                tick_size=0.05,
                exchange="MCX_FO",
                lots=1,
                lot_size=100,
                units=100,
                entry_chg=40.0,
                be_buf_pts=1.0,
                cur_sl=80.0,
                peak=100.0,
                last_live=100.0,
                side="CE",
                underlying_sl=6000.0,
            )
            self.assertTrue(
                pv._check_stop(70.0, 80.0, False, 100.0, underlying_ltp=5990.0),
                "DEFECT-19: _PendingExitVariant._check_stop() ignored underlying_sl "
                "breach (u_healthy=False).",
            )

    def test_defect_20_full_state_single_flight_prevents_stampede(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            call_lock = threading.Lock()
            calls = {"n": 0}
            barrier = threading.Barrier(4)

            def _slow_provider() -> Dict[str, Any]:
                with call_lock:
                    calls["n"] += 1
                time.sleep(0.15)
                return {"ok": True}

            app = pdash.create_app(_slow_provider, reports_dir=Path(td))

            def _worker() -> None:
                client = app.test_client()
                barrier.wait(timeout=5.0)
                resp = client.get("/api/stream", buffered=False)
                it = iter(resp.response)
                next(it, None)
                next(it, None)
                resp.close()

            threads = [threading.Thread(target=_worker) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10.0)

            self.assertEqual(
                calls["n"],
                1,
                "DEFECT-20: 4 concurrent SSE clients on cold cache invoked "
                f"state_provider() {calls['n']} times "
                "(missing single-flight build lock).",
            )

    def test_defect_21_filter_action_regex_is_scoped(self) -> None:
        synthetic_src = (
            "OTHER_FILTERS = {\n"
            '    "OPT_BELOW_ATP": "OFF",\n'
            "}\n"
            "FILTER_ACTION = {\n"
            '    "OPT_BELOW_ATP": "SHADOW",\n'
            "}\n"
        )
        rendered = pdash._render_updated_params_source(
            synthetic_src, {"filter_action": {"OPT_BELOW_ATP": "LIVE"}}
        )
        ns: Dict[str, Any] = {}
        for stmt in ast.parse(rendered).body:
            if (
                isinstance(stmt, ast.Assign)
                and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)
            ):
                ns[stmt.targets[0].id] = ast.literal_eval(stmt.value)
        self.assertTrue(
            ns["OTHER_FILTERS"]["OPT_BELOW_ATP"] == "OFF"
            and ns["FILTER_ACTION"]["OPT_BELOW_ATP"] == "LIVE",
            "DEFECT-21: Unscoped regex corrupted "
            f"OTHER_FILTERS={ns['OTHER_FILTERS']} "
            f"and left FILTER_ACTION={ns['FILTER_ACTION']}.",
        )

    def test_defect_22_tick_router_shadow_bid_uses_depth_sized_price(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            now = datetime(2026, 4, 15, 11, 0, tzinfo=clock.IST)

            with (
                patch.object(cfg, "REPORTS_DIR", tmp_path / "reports"),
                patch.object(cfg, "CACHE_DIR", tmp_path / "cache"),
                patch.object(
                    dm, "send_desktop_alert", lambda *a, **k: tmp_path / "alerts.jsonl"
                ),
                patch.object(clock, "now_ist", return_value=now),
            ):
                daemon = dm.ExpansionDaemon(check_env_exists=False)
                c = _sample_contract(
                    symbol="RELIANCE",
                    exchange="NSE_FO",
                    key="NSE_FO|OPT_TEST",
                    lot_size=100,
                )
                sp = ShadowPosition(
                    shadow_id="SH_DEPTH_01",
                    category="GHOST",
                    tag="TEST",
                    lane=m.Lane.NSE_STOCKS,
                    profile_key="NSE_STOCK",
                    symbol=c.symbol,
                    contract=c,
                    entry_ts=now,
                    entry_fill=100.0,
                    initial_opt_sl=80.0,
                    current_opt_sl=80.0,
                    opt_risk_pts=20.0,
                    underlying_entry=6050.0,
                    underlying_sl=6000.0,
                    peak_bid=100.0,
                    last_live_bid=100.0,
                    entry_charges_inr=40.0,
                )
                daemon.shadow_lab.open_shadows[sp.shadow_id] = sp

                q_opt = m.Quote(
                    instrument_key=c.instrument_key,
                    ts=now,
                    ltp=105.0,
                    bid=105.0,
                    ask=106.0,
                    bid_depth=(m.DepthLevel(105.0, 10, 1), m.DepthLevel(104.60, 90, 2)),
                )
                expected_sized = book_price(q_opt, c, m.OrderSide.SELL, 1)
                if expected_sized is None:
                    self.fail("expected depth-sized book_price")
                self.assertAlmostEqual(expected_sized, 104.64, places=4)

                captured: List[float] = []

                def _spy_on_tick(
                    _ikey: str,
                    live_bid: float,
                    _ultp: float,
                    _now: datetime,
                    *,
                    opt_micro=None,
                    **_kwargs,
                ):
                    _ = opt_micro
                    captured.append(live_bid)
                    return []

                with patch.object(daemon.shadow_lab, "on_tick", _spy_on_tick):

                    async def _run_one_tick() -> None:
                        await daemon.tick_queue.put(q_opt)
                        task = asyncio.create_task(daemon._tick_router())
                        for _ in range(50):
                            if captured:
                                break
                            await asyncio.sleep(0.01)
                        daemon._stop_event.set()
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)

                    asyncio.run(_run_one_tick())

                self.assertTrue(
                    captured, "Harness did not observe shadow_lab.on_tick call"
                )
                self.assertAlmostEqual(
                    captured[0],
                    expected_sized,
                    places=4,
                    msg=(
                        "DEFECT-22: _tick_router passed top-of-book "
                        f"quote.bid={captured[0]} to shadow_lab.on_tick() "
                        f"instead of depth-sized book_price={expected_sized}."
                    ),
                )


class TestRiskAndPositionPersistence(unittest.TestCase):
    # =========================================================================
    # PHASE 1: RELIABILITY, FEED HARDENING, ESCAPING & LOCKFILE
    # =========================================================================
    def test_risk_manager_enforces_freeze_qty_and_counts_open_positions_in_symbol_cap(
        self,
    ) -> None:
        rm = RiskManager()
        now = datetime(2026, 12, 9, 18, 0, tzinfo=clock.IST)
        ng_prof = cfg.PROFILES["NATGASMINI"]
        # freeze_qty=500 units with lot_size=250 -> max 2 lots even if risk budget
        # allows 3!
        ng_c = m.Contract(
            "NATGASMINI",
            "MCX_FO",
            "MCX_FO|NG_FRZ",
            "NG295CE",
            m.Side.CE,
            295.0,
            date(2026, 12, 23),
            250,
            0.05,
            freeze_qty=500,
        )
        sig = m.Signal(
            "S_FRZ",
            m.Lane.MCX_NATGAS,
            "NATGASMINI",
            "NATGASMINI",
            m.Side.CE,
            now,
            295.0,
            2.0,
            "DONCHIAN_5M",
            ng_c,
            25.0,
            0.5,
            3.0,
            291.0,
        )
        v = rm.evaluate(sig, ng_prof, {}, 75.0, now)
        self.assertTrue(v.approved)
        self.assertEqual(v.lots, 2)

        # Open positions count toward max_trades_per_symbol_day
        prof_1 = replace(ng_prof, max_trades_per_symbol_day=1, max_concurrent=2)
        open_pos = m.Position(
            "T_OPEN",
            m.Lane.MCX_NATGAS,
            "NATGASMINI",
            "NATGASMINI",
            ng_c,
            1,
            now,
            25.0,
            22.5,
            22.5,
            2.5,
            295.0,
            291.0,
            peak_bid=25.0,
        )
        v_cap = rm.evaluate(sig, prof_1, {"T_OPEN": open_pos}, 75.0, now)
        self.assertFalse(v_cap.approved)
        self.assertEqual(v_cap.reason_code, "SYMBOL_DAILY_CAP")

    def test_position_manager_persists_sl_breach_ticks_across_restart(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            pm = PositionManager(reports_dir=rdir)
            # Use NATGASMINI (opt_stop_confirm_ticks=2) to verify multi-tick breach
            # persistence across restart
            c = m.Contract(
                "NATGASMINI",
                "MCX_FO",
                "MCX_FO|NG_PERS",
                "NATGASMINI300CE",
                m.Side.CE,
                300.0,
                date(2026, 12, 29),
                250,
                0.05,
            )
            now = datetime(2026, 12, 9, 18, 30, tzinfo=clock.IST)
            sig = m.Signal(
                "S_PERS",
                m.Lane.MCX_NATGAS,
                "NATGASMINI",
                "NATGASMINI",
                m.Side.CE,
                now,
                300.0,
                5.0,
                "DONCHIAN_5M",
                c,
                100.0,
                0.50,
                10.0,
                290.0,
            )
            fill = m.FillEvent(
                "O_P",
                "T_P",
                m.Lane.MCX_NATGAS,
                "NATGASMINI",
                c,
                m.OrderSide.BUY,
                1,
                100.0,
                40.0,
                now,
            )
            pos = pm.open_position(sig, fill)
            # Trigger 1 minor breach tick (NATGASMINI opt_stop_confirm_ticks=2 -> 1 tick
            # holds & persists)
            self.assertIsNone(
                pm.on_tick(pos.trade_id, 89.90, 298.0, now + timedelta(seconds=1))
            )
            self.assertEqual(pos.sl_breach_ticks, 1)

            pm2 = PositionManager(reports_dir=rdir)
            self.assertEqual(pm2.load_open_positions(), 1)
            self.assertEqual(pm2.open_positions[pos.trade_id].sl_breach_ticks, 1)


class TestAuditBlueprintRegressions(unittest.TestCase):
    def test_id19_effective_adx_min_uses_lunch_threshold(self) -> None:
        prof = cfg.PROFILES["NSE_STOCK"]
        morning = datetime(2026, 12, 18, 10, 15, tzinfo=clock.IST)
        lunch = datetime(2026, 12, 18, 12, 15, tzinfo=clock.IST)
        afternoon = datetime(2026, 12, 18, 14, 15, tzinfo=clock.IST)

        self.assertAlmostEqual(StrategyEngine._effective_adx_min(prof, morning), prof.adx_min)
        self.assertAlmostEqual(
            StrategyEngine._effective_adx_min(prof, lunch),
            max(prof.adx_min, prof.adx_lunch_min),
        )
        self.assertAlmostEqual(StrategyEngine._effective_adx_min(prof, afternoon), prof.adx_min)

    def test_id20_id38_closed_trade_from_record_preserves_fields(self) -> None:
        rec = {
            "trade_id": "T_REG_1",
            "lane": "MCX_CRUDE",
            "profile_key": "CRUDEOIL",
            "symbol": "CRUDEOIL",
            "trading_symbol": "CRUDEOIL 6000 CE",
            "instrument_key": "MCX_FO|CRD6000CE",
            "side": "CE",
            "lots": 1,
            "lot_size": 100,
            "entry_ts": "2026-12-18T10:00:00+05:30",
            "exit_ts": "2026-12-18T10:15:00+05:30",
            "entry_fill": 120.0,
            "exit_fill": 140.0,
            "initial_opt_risk_pts": 15.0,
            "gross_pnl_inr": 2000.0,
            "charges_inr": 60.0,
            "net_pnl_inr": 1940.0,
            "net_r": 1.29,
            "exit_reason": "EXIT_RUNG2_FLOOR",
            "exit_stage": "RUNG2_LOCK",
            "bars_held": 3,
            "mfe_r": 1.6,
            "mae_r": 0.2,
            "setup_reason": "DONCHIAN_5M",
            "entry_telemetry": {"fill_mode": "IMMEDIATE", "broker_iv": 24.5},
            "tick_size": 0.1,
            "underlying_sl": 5945.5,
        }
        ct = m.ClosedTrade.from_record(rec)
        self.assertEqual(ct.setup_reason, "DONCHIAN_5M")
        self.assertEqual(ct.entry_telemetry.get("broker_iv"), 24.5)
        self.assertAlmostEqual(ct.tick_size, 0.1)
        self.assertAlmostEqual(ct.underlying_sl, 5945.5)

    def test_id22_validate_config_reads_live_execution_mode_env(self) -> None:
        with patch.dict(os.environ, {"EXPANSION_EXECUTION_MODE": "INVALID_MODE"}):
            with self.assertRaises(cfg.ConfigValidationError):
                cfg.validate_config(check_env_exists=False)
        with patch.dict(os.environ, {"EXPANSION_EXECUTION_MODE": "PAPER"}):
            cfg.validate_config(check_env_exists=False)

    def test_id45b_day_profit_lock_and_halt_wired_per_profile(self) -> None:
        for key in ("CRUDEOIL", "NATGASMINI", "NSE_STOCK"):
            prof = cfg.PROFILES[key]
            self.assertGreater(prof.day_lock_start_rs, 0.0)
            self.assertGreater(prof.day_lock_keep_pct, 0.0)
            self.assertGreater(prof.daily_profit_halt_rs, prof.day_lock_start_rs)

    def test_id47b_pre_trade_margin_and_greeks_live_and_paper_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with patch.object(cfg, "REPORTS_DIR", Path(td)):
                d = dmod.ExpansionDaemon(check_env_exists=False)
                prof = cfg.PROFILES["CRUDEOIL"]
                contract = m.Contract(
                    symbol="CRUDEOIL",
                    exchange="MCX_FO",
                    instrument_key="MCX_FO|CRD6000CE",
                    trading_symbol="CRUDEOIL 6000 CE",
                    side=m.Side.CE,
                    strike=6000.0,
                    expiry=date(2026, 12, 24),
                    lot_size=100,
                    tick_size=0.1,
                )
                sig = m.Signal(
                    signal_id="SIG_47B",
                    lane=m.Lane.MCX_CRUDE,
                    profile_key="CRUDEOIL",
                    symbol="CRUDEOIL",
                    side=m.Side.CE,
                    bar_ts=datetime(2026, 12, 18, 11, 0, tzinfo=clock.IST),
                    underlying_price=6000.0,
                    atr_value=25.0,
                    setup_reason="DONCHIAN_5M",
                    contract=contract,
                    signal_ask=120.0,
                    delta_used=0.5,
                    opt_risk_pts=15.0,
                    underlying_sl=5960.0,
                )
                ok_paper, tel_paper = d.check_pre_trade_margin_and_greeks(sig, prof, 1)
                self.assertTrue(ok_paper)
                self.assertFalse(tel_paper["broker_checks_enabled"])

                with (
                    patch.dict(os.environ, {"EXPANSION_LIVE_BROKER_CHECKS": "1"}),
                    patch.object(
                        d.broker_api,
                        "get_funds_and_margin",
                        return_value={
                            "ok": True,
                            "data": {
                                "available_to_trade": {
                                    "total": 5000.0,
                                    "cash_available_to_trade": {"total": 5000.0},
                                }
                            },
                        },
                    ),
                    patch.object(
                        d.broker_api,
                        "post_margin",
                        return_value={"data": {"required_margin": 12000.0}},
                    ),
                    patch.object(
                        d.broker_api,
                        "get_option_greek",
                        return_value={"data": {"MCX_FO|CRD6000CE": {"iv": 28.4, "delta": 0.49}}},
                    ),
                ):
                    ok_short, tel_short = d.check_pre_trade_margin_and_greeks(sig, prof, 1)
                    self.assertFalse(ok_short)
                    self.assertAlmostEqual(tel_short["broker_iv"], 28.4)
                    self.assertAlmostEqual(tel_short["available_margin_inr"], 5000.0)

                with (
                    patch.dict(os.environ, {"EXPANSION_LIVE_BROKER_CHECKS": "1"}),
                    patch.object(d.broker_api, "get_funds_and_margin", side_effect=RuntimeError("offline")),
                    patch.object(d.broker_api, "post_margin", side_effect=RuntimeError("offline")),
                    patch.object(d.broker_api, "get_option_greek", side_effect=RuntimeError("offline")),
                ):
                    ok_off, _ = d.check_pre_trade_margin_and_greeks(sig, prof, 1)
                    self.assertTrue(ok_off)



if __name__ == "__main__":
    unittest.main()
