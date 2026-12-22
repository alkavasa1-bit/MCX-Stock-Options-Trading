"""Domain tests: Upstox V3 feed, feed/candle_fetcher.py, instrument resolver, MarketDataStore, OI & Broker API."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import date, datetime, timedelta
from email.message import Message
import gzip
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

import daemon
import daemon as daemon_mod
import daemon as dmod
from core import clock
from core import config as cfg
from core import models as m
from core.pricing import book_price
from execution.execution_engine import ExecutionEngine
from execution.position_manager import PositionManager
from execution.risk_manager import RiskManager
from feed.instrument_resolver import InstrumentResolver
from feed.market_data import MarketDataStore, classify_oi_regime
from feed.upstox_broker_api import (
    FUNDS_MAINTENANCE_ERROR_CODE,
    LiveDataUnavailableError,
    UpstoxBrokerAPI,
    is_funds_maintenance_window,
    retry_live_zero_fallback,
)
from feed import v3_feed
from feed.v3_feed import TokenExpiredError, UpstoxV3FeedClient
from shadow.shadow_evaluator import ShadowEvaluator
from shadow.shadow_lab import ShadowStrategyLab
from strategy.strategy_engine import StrategyEngine

IST = clock.IST



def _make_quote(
    ikey: str,
    ts: datetime,
    ltp: float,
    *,
    bid: float = 0.0,
    ask: float = 0.0,
    oi: int = 0,
    vtt: int = 10_000,
    ltq: int = 100,
    iv: float | None = None,
    delta: float | None = None,
    theta: float | None = None,
    atp: float = 0.0,
    depth_qty: int = 5000,
) -> m.Quote:
    b = bid if bid > 0 else round(ltp - 0.5, 2)
    a = ask if ask > 0 else round(ltp + 0.5, 2)
    return m.Quote(
        instrument_key=ikey,
        ts=ts,
        ltp=ltp,
        bid=b,
        ask=a,
        bid_depth=(m.DepthLevel(b, depth_qty, 5),),
        ask_depth=(m.DepthLevel(a, depth_qty, 5),),
        vtt=vtt,
        oi=oi,
        delta=delta,
        ltt_ms=int(ts.timestamp() * 1000),
        ltq=ltq,
        atp=atp if atp > 0 else ltp,
        iv=iv,
        theta=theta,
        session_open=ltp,
    )


class TestPhase2OIAndBrokerAPI(unittest.TestCase):
    def test_nse_stock_futures_resolution_and_holidays(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            res = InstrumentResolver(cache_dir=Path(td))
            as_of = date(2026, 12, 15)
            records = [
                {
                    "segment": "NSE_EQ",
                    "instrument_type": "EQ",
                    "instrument_key": "NSE_EQ|INE002A01018",
                    "trading_symbol": "RELIANCE",
                },
                {
                    "segment": "NSE_FO",
                    "instrument_type": "FUT",
                    "instrument_key": "NSE_FO|REL_FUT_DEC",
                    "trading_symbol": "RELIANCE26DECFUT",
                    "asset_symbol": "RELIANCE",
                    "expiry": "2026-12-31",
                    "lot_size": 500,
                    "tick_size": 5.0,
                },
                {
                    "segment": "NSE_FO",
                    "instrument_type": "FUT",
                    "instrument_key": "NSE_FO|SBIN_FUT_DEC",
                    "trading_symbol": "SBIN26DECFUT",
                    "asset_symbol": "SBIN",
                    "expiry": "2026-12-31",
                    "lot_size": 750,
                    "tick_size": 5.0,
                },
                {
                    "segment": "MCX_FO",
                    "instrument_type": "FUTCOM",
                    "instrument_key": "MCX_FO|CRUDE_FUT_DEC",
                    "trading_symbol": "CRUDEOIL26DECFUT",
                    "asset_symbol": "CRUDEOIL",
                    "expiry": "2026-12-21",
                    "lot_size": 100,
                    "tick_size": 100.0,
                },
            ]
            res.load_records(records)

            rel_fut = res.nearest_future("RELIANCE", as_of=as_of, min_dte=1)
            if rel_fut is None:
                self.fail("expected RELIANCE future")
            self.assertEqual(rel_fut[1], "NSE_FO|REL_FUT_DEC")
            self.assertEqual(rel_fut[3], 500)
            self.assertAlmostEqual(rel_fut[4], 0.05)

            # Purged Tier-3 stock SBIN must NOT be indexed
            self.assertIsNone(res.nearest_future("SBIN", as_of=as_of, min_dte=1))

            # MCX future still resolves with MCX tick normalization
            crude_fut = res.nearest_future("CRUDEOIL", as_of=as_of, min_dte=2)
            if crude_fut is None:
                self.fail("expected CRUDEOIL future")
            self.assertEqual(crude_fut[1], "MCX_FO|CRUDE_FUT_DEC")
            self.assertAlmostEqual(crude_fut[4], 1.0)

    def test_15m_oi_delta_and_4_quadrant_regime_zero_fabrication(self) -> None:
        self.assertEqual(classify_oi_regime(5.0, 1000), "LONG_BUILDUP")
        self.assertEqual(classify_oi_regime(-5.0, 1000), "SHORT_BUILDUP")
        self.assertEqual(classify_oi_regime(5.0, -1000), "SHORT_COVERING")
        self.assertEqual(classify_oi_regime(-5.0, -1000), "LONG_UNWINDING")
        self.assertIsNone(classify_oi_regime(None, 1000))
        self.assertIsNone(classify_oi_regime(5.0, None))
        self.assertIsNone(classify_oi_regime(0.0, 1000))
        self.assertIsNone(classify_oi_regime(5.0, 0))

        md = MarketDataStore()
        fkey = "NSE_FO|REL_FUT_DEC"
        t0 = datetime(2026, 12, 15, 10, 0, 0, tzinfo=clock.IST)

        # Before any ticks -> strictly None (zero fabrication)
        ms0 = md.microstructure(fkey)
        self.assertIsNone(ms0.oi_delta_15m)
        self.assertIsNone(ms0.price_delta_15m)
        self.assertIsNone(ms0.oi_regime)

        # Single tick -> still None for deltas/regime
        md.on_tick(_make_quote(fkey, t0, 3000.0, oi=100_000, vtt=1000))
        ms1 = md.microstructure(fkey)
        self.assertEqual(ms1.oi, 100_000)
        self.assertIsNone(ms1.oi_delta_15m)
        self.assertIsNone(ms1.oi_regime)

        # Second tick 10m later: price up + OI up -> LONG_BUILDUP
        t1 = t0 + timedelta(minutes=10)
        md.on_tick(_make_quote(fkey, t1, 3015.0, oi=112_500, vtt=2500))
        ms2 = md.microstructure(fkey)
        self.assertEqual(ms2.oi_delta_15m, 12_500)
        self.assertAlmostEqual(ms2.price_delta_15m or 0.0, 15.0)
        self.assertEqual(ms2.oi_regime, "LONG_BUILDUP")

        # Third tick 16m after t0 (t0 evicted from 15m window): price down + OI down ->
        # LONG_UNWINDING
        t2 = t0 + timedelta(minutes=16)
        md.on_tick(_make_quote(fkey, t2, 3005.0, oi=108_000, vtt=4000))
        ms3 = md.microstructure(fkey)
        self.assertEqual(ms3.oi_delta_15m, -4_500)
        self.assertAlmostEqual(ms3.price_delta_15m or 0.0, -10.0)
        self.assertEqual(ms3.oi_regime, "LONG_UNWINDING")

    def test_option_band_oi_summary_walls_pcr_and_missing_none(self) -> None:
        md = MarketDataStore()
        exp = date(2026, 12, 31)
        ce_band = [
            m.Contract(
                "RELIANCE",
                "NSE_FO",
                f"NSE_FO|REL_{st}_CE",
                f"RELIANCE{st}CE",
                m.Side.CE,
                float(st),
                exp,
                500,
                0.05,
            )
            for st in (2960, 2980, 3000, 3020, 3040)
        ]
        pe_band = [
            m.Contract(
                "RELIANCE",
                "NSE_FO",
                f"NSE_FO|REL_{st}_PE",
                f"RELIANCE{st}PE",
                m.Side.PE,
                float(st),
                exp,
                500,
                0.05,
            )
            for st in (2960, 2980, 3000, 3020, 3040)
        ]

        # Zero live quotes -> every field must be None (no fabricated walls or PCR)
        empty = md.option_band_oi_summary(ce_band, pe_band, 3000.0, m.Side.CE)
        self.assertTrue(all(v is None for v in empty.values()))

        t0 = datetime(2026, 12, 15, 10, 0, 0, tzinfo=clock.IST)
        t1 = t0 + timedelta(minutes=10)
        # Seed live OI across CE and PE strikes
        ce_oi_t0 = {2960: 1000, 2980: 2000, 3000: 5000, 3020: 9000, 3040: 4000}
        ce_oi_t1 = {
            2960: 1100,
            2980: 2100,
            3000: 5200,
            3020: 9500,
            3040: 4100,
        }  # +1000 total CE delta
        pe_oi_t0 = {2960: 3000, 2980: 8000, 3000: 4000, 3020: 1500, 3040: 1000}
        pe_oi_t1 = {
            2960: 3500,
            2980: 9500,
            3000: 5000,
            3020: 1500,
            3040: 1000,
        }  # +3000 total PE delta

        for c in ce_band:
            st = int(c.strike)
            md.on_tick(
                _make_quote(c.instrument_key, t0, 50.0, oi=ce_oi_t0[st], vtt=1000)
            )
            md.on_tick(
                _make_quote(c.instrument_key, t1, 52.0, oi=ce_oi_t1[st], vtt=2000)
            )
        for c in pe_band:
            st = int(c.strike)
            md.on_tick(
                _make_quote(c.instrument_key, t0, 50.0, oi=pe_oi_t0[st], vtt=1000)
            )
            md.on_tick(
                _make_quote(c.instrument_key, t1, 48.0, oi=pe_oi_t1[st], vtt=2000)
            )

        ce_sum = md.option_band_oi_summary(ce_band, pe_band, 3000.0, m.Side.CE)
        self.assertEqual(ce_sum["band_ce_oi_delta_15m"], 1000)
        self.assertEqual(ce_sum["band_pe_oi_delta_15m"], 3000)
        self.assertIsNotNone(ce_sum["band_pcr_delta"])
        self.assertGreater(ce_sum["band_pcr_delta"] or 0.0, 0.0)
        self.assertEqual(ce_sum["oi_wall_ahead"], 3020.0)
        self.assertEqual(ce_sum["oi_wall_ahead_oi"], 9500)

        pe_sum = md.option_band_oi_summary(ce_band, pe_band, 3000.0, m.Side.PE)
        self.assertEqual(pe_sum["oi_wall_ahead"], 2980.0)
        self.assertEqual(pe_sum["oi_wall_ahead_oi"], 9500)

    def test_entry_telemetry_persisted_end_to_end_log_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            res = InstrumentResolver(cache_dir=rdir / "cache")
            md = MarketDataStore()
            rm = RiskManager()
            se = StrategyEngine(md, res, rm, reports_dir=rdir)
            pm = PositionManager(reports_dir=rdir)

            exp_iso = "2026-12-31"
            ukey = "NSE_EQ|REL"
            fkey = "NSE_FO|REL_FUT"
            opt_ce_3000 = "NSE_FO|REL_3000_CE"
            opt_ce_3020 = "NSE_FO|REL_3020_CE"
            opt_pe_3000 = "NSE_FO|REL_3000_PE"
            res.load_records(
                [
                    {
                        "segment": "NSE_EQ",
                        "instrument_type": "EQ",
                        "instrument_key": ukey,
                        "trading_symbol": "RELIANCE",
                    },
                    {
                        "segment": "NSE_FO",
                        "instrument_type": "FUT",
                        "instrument_key": fkey,
                        "trading_symbol": "RELIANCEFUT",
                        "asset_symbol": "RELIANCE",
                        "expiry": exp_iso,
                        "lot_size": 250,
                        "tick_size": 5.0,
                    },
                    {
                        "segment": "NSE_FO",
                        "instrument_type": "CE",
                        "instrument_key": opt_ce_3000,
                        "trading_symbol": "RELIANCE3000CE",
                        "asset_symbol": "RELIANCE",
                        "expiry": exp_iso,
                        "strike_price": 3000.0,
                        "lot_size": 250,
                        "tick_size": 5.0,
                    },
                    {
                        "segment": "NSE_FO",
                        "instrument_type": "CE",
                        "instrument_key": opt_ce_3020,
                        "trading_symbol": "RELIANCE3020CE",
                        "asset_symbol": "RELIANCE",
                        "expiry": exp_iso,
                        "strike_price": 3020.0,
                        "lot_size": 250,
                        "tick_size": 5.0,
                    },
                    {
                        "segment": "NSE_FO",
                        "instrument_type": "PE",
                        "instrument_key": opt_pe_3000,
                        "trading_symbol": "RELIANCE3000PE",
                        "asset_symbol": "RELIANCE",
                        "expiry": exp_iso,
                        "strike_price": 3000.0,
                        "lot_size": 250,
                        "tick_size": 5.0,
                    },
                ]
            )

            now = datetime(2026, 12, 15, 10, 30, 5, tzinfo=clock.IST)
            # Seed 25 closed 5m bars for RELIANCE culminating in a clean PDHL_5M CE
            # breakout
            base_t = datetime(2026, 12, 15, 8, 25, 0, tzinfo=clock.IST)
            bars = []
            for i in range(24):
                bt = base_t + timedelta(minutes=5 * i)
                px = 2984.0 + 0.4 * i
                bars.append(
                    m.Bar(ukey, 5, bt, px - 2.0, px + 5.0, px - 5.0, px + 1.0, 1000.0)
                )
            breakout_bar = m.Bar(
                ukey,
                5,
                datetime(2026, 12, 15, 10, 25, 0, tzinfo=clock.IST),
                2990.0,
                3001.0,
                2989.0,
                3000.0,
                2500.0,
            )
            bars.append(breakout_bar)
            md.seed_bars(ukey, 5, bars)
            md.set_daily_levels(
                ukey, pdh=2995.0, pdl=2950.0, daily_close=2985.0, daily_ema20=2970.0
            )

            # Live quotes for underlying, futures (with OI buildup), and options
            md.on_tick(
                _make_quote(ukey, now - timedelta(seconds=2), 3000.0, vtt=50_000)
            )
            md.on_tick(
                _make_quote(
                    fkey, now - timedelta(minutes=10), 2995.0, oi=200_000, vtt=10_000
                )
            )
            md.on_tick(
                _make_quote(
                    fkey, now - timedelta(seconds=2), 3005.0, oi=215_000, vtt=15_000
                )
            )
            md.on_tick(
                _make_quote(
                    opt_ce_3000,
                    now - timedelta(minutes=8),
                    30.0,
                    bid=29.9,
                    ask=30.1,
                    oi=50_000,
                    vtt=400_000,
                    iv=0.22,
                    delta=0.52,
                    theta=-3.1,
                    atp=29.5,
                    depth_qty=20_000,
                )
            )
            md.on_tick(
                _make_quote(
                    opt_ce_3000,
                    now - timedelta(seconds=1),
                    31.0,
                    bid=30.9,
                    ask=31.1,
                    oi=52_000,
                    vtt=420_000,
                    iv=0.23,
                    delta=0.54,
                    theta=-3.2,
                    atp=30.0,
                    depth_qty=20_000,
                )
            )
            md.on_tick(
                _make_quote(
                    opt_ce_3020,
                    now - timedelta(minutes=8),
                    22.0,
                    oi=80_000,
                    vtt=200_000,
                )
            )
            md.on_tick(
                _make_quote(
                    opt_ce_3020,
                    now - timedelta(seconds=1),
                    23.0,
                    oi=85_000,
                    vtt=220_000,
                )
            )
            md.on_tick(
                _make_quote(
                    opt_pe_3000,
                    now - timedelta(minutes=8),
                    28.0,
                    oi=60_000,
                    vtt=200_000,
                )
            )
            md.on_tick(
                _make_quote(
                    opt_pe_3000,
                    now - timedelta(seconds=1),
                    27.0,
                    oi=64_000,
                    vtt=220_000,
                )
            )

            ev, sig, verdict = se.evaluate_bar_close(
                profile_key="NSE_STOCK",
                symbol="RELIANCE",
                underlying_key=ukey,
                bar=breakout_bar,
                now=now,
                ws_connected=True,
                last_tick_ts=now - timedelta(seconds=1),
                open_positions={},
                fut_key=fkey,
            )
            if ev is None:
                self.fail("expected DecisionEvent")
            self.assertEqual(ev.status, m.DecisionStatus.SIGNAL_QUEUED, ev)
            if sig is None or verdict is None:
                self.fail("expected Signal and RiskVerdict")
            tel = sig.entry_telemetry
            self.assertEqual(tel["fut_key"], fkey)
            self.assertEqual(tel["fut_oi"], 215_000)
            self.assertEqual(tel["fut_oi_delta_15m"], 15_000)
            self.assertEqual(tel["oi_regime"], "LONG_BUILDUP")
            self.assertEqual(tel["oi_wall_ahead"], 3020.0)
            self.assertEqual(tel["oi_wall_ahead_oi"], 85_000)
            self.assertEqual(tel["opt_oi"], 52_000)
            self.assertAlmostEqual(tel["opt_iv"], 0.23)
            self.assertAlmostEqual(tel["opt_theta"], -3.2)

            # Persist through PositionManager -> open_positions.json -> reload ->
            # trades.jsonl
            fill_in = m.FillEvent(
                "O1",
                "T1",
                sig.lane,
                sig.symbol,
                sig.contract,
                m.OrderSide.BUY,
                verdict.lots,
                31.1,
                25.0,
                now,
            )
            pos = pm.open_position(sig, fill_in)
            self.assertEqual(pos.entry_telemetry["oi_regime"], "LONG_BUILDUP")

            pm2 = PositionManager(reports_dir=rdir)
            self.assertEqual(pm2.load_open_positions(), 1)
            reloaded = pm2.open_positions[pos.trade_id]
            self.assertEqual(reloaded.entry_telemetry["fut_oi_delta_15m"], 15_000)

            fill_out = m.FillEvent(
                "O2",
                "T2",
                sig.lane,
                sig.symbol,
                sig.contract,
                m.OrderSide.SELL,
                verdict.lots,
                36.0,
                25.0,
                now + timedelta(minutes=10),
                is_exit=True,
                exit_reason="EXIT_PROFIT_TARGET",
            )
            closed = pm2.close_position(pos.trade_id, fill_out)
            self.assertEqual(closed.entry_telemetry["oi_wall_ahead"], 3020.0)

            rows = [
                json.loads(ln)
                for ln in (rdir / "trades.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
                if ln.strip()
            ]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["entry_telemetry"]["oi_regime"], "LONG_BUILDUP")
            self.assertEqual(rows[0]["entry_telemetry"]["fut_key"], fkey)

    def test_daemon_broker_api_and_nse_futures_wiring(self) -> None:
        d = daemon_mod.ExpansionDaemon(check_env_exists=False)
        now = datetime(2026, 12, 15, 9, 15, 0, tzinfo=clock.IST)

        with (
            patch.object(
                d.broker_api,
                "get_market_timings",
                return_value={
                    "data": [{"exchange": "NSE", "start_time": 1765770300000}]
                },
            ),
            patch.object(
                d.broker_api,
                "get_market_status",
                side_effect=lambda ex: {
                    "data": {"exchange": ex, "status": "NORMAL_OPEN"}
                },
            ),
        ):
            tel = d._refresh_broker_market_telemetry(now)
        self.assertEqual(tel["date"], "2026-12-15")
        self.assertEqual(tel["status"]["NSE"]["status"], "NORMAL_OPEN")
        self.assertEqual(tel["status"]["MCX"]["status"], "NORMAL_OPEN")
        dash_state = d.build_dashboard_state()
        self.assertIn("broker_market_telemetry", dash_state)
        self.assertIn("nse_futures_subscribed", dash_state)

        # Zero fabrication on broker API failure
        with (
            patch.object(
                d.broker_api, "get_market_timings", side_effect=RuntimeError("offline")
            ),
            patch.object(
                d.broker_api, "get_market_status", side_effect=RuntimeError("offline")
            ),
        ):
            tel_fail = d._refresh_broker_market_telemetry(now)
        self.assertIsNone(tel_fail["timings"])
        self.assertIsNone(tel_fail["status"]["NSE"])
        self.assertIsNone(tel_fail["status"]["MCX"])

        # Pre-trade margin/greeks hook (#47-B) exists on daemon
        self.assertTrue(hasattr(d, "check_pre_trade_margin_and_greeks"))


class TestFeedExecutionAudit(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.now = datetime(2026, 12, 8, 18, 0, tzinfo=IST)
        self.contract = m.Contract(
            "CRUDEOIL",
            "MCX_FO",
            "MCX_FO|1",
            "CRUDE CE",
            m.Side.CE,
            7600,
            date(2026, 12, 16),
            100,
            0.1,
        )
        self.quote = m.Quote(
            self.contract.instrument_key,
            self.now,
            150.0,
            149.9,
            150.0,
            (m.DepthLevel(149.9, 2),),
            (m.DepthLevel(150.0, 1), m.DepthLevel(150.4, 1)),
        )
        self.profile = cfg.PROFILES["CRUDEOIL"]
        self.signal = m.Signal(
            "s1",
            m.Lane.MCX_CRUDE,
            "CRUDEOIL",
            "CRUDEOIL",
            m.Side.CE,
            self.now,
            7600,
            10,
            "TEST",
            self.contract,
            150.0,
            0.5,
            10,
            7586,
        )

    def test_binary_frames_separate_trade_book_and_candle_clocks(self):
        feed = UpstoxV3FeedClient(asyncio.Queue())
        pb = feed._pb2
        store = MarketDataStore()
        key = self.contract.instrument_key
        store.ensure_series(key, 1)
        ms = int(self.now.timestamp() * 1000)
        frame = pb.FeedResponse(currentTs=ms, type=pb.initial_feed)
        market = frame.feeds[key].fullFeed.marketFF
        market.ltpc.ltt, market.ltpc.ltp, market.ltpc.ltq = ms, 150, 4
        level = market.marketLevel.bidAskQuote.add(bidP=149.9, bidQ=2, askP=150, askQ=1)
        market.marketOHLC.ohlc.add(interval="1d", open=140, ts=ms)
        market.vtt, market.oi, market.atp = 1000, 150, 146

        def consume():
            (quote,) = feed.decode_protobuf_frame(frame.SerializeToString())
            return store.on_tick(quote)

        consume()
        self.assertIsNone(store.ensure_series(key, 1).cur_ts)
        self.assertEqual(store.session_open_price(key), 140)
        frame.type = pb.live_feed
        frame.currentTs = market.ltpc.ltt = ms + 59_000
        market.vtt += 10  # Only four of these contracts have a known print price.
        consume()
        frame.currentTs += 1500
        level.bidQ += 5  # LTT/LTQ/VTT repeat as the quote crosses the minute boundary.
        self.assertEqual(consume(), [])
        self.assertEqual(store.microstructure(key).tape_delta_60s, 10)
        self.assertGreater(store.microstructure(key).ofi_60s, 0)
        frame.currentTs = market.ltpc.ltt = ms + 61_000
        market.vtt += 4
        market.oi, market.atp = 175, 148
        (bar,) = consume()
        self.assertEqual((bar.ts, bar.volume, bar.oi), (self.now, 10, 150))
        self.assertEqual(store.snapshot(key, 1, closed=True).vwap, 146)
        self.assertEqual(store.snapshot(key, 1).vwap, 148)
        self.assertEqual(store.microstructure(key).tape_delta_60s, 14)
        frame.currentTs -= 1
        self.assertEqual(feed.decode_protobuf_frame(frame.SerializeToString()), [])
        frame.currentTs += 2
        market.ClearField("marketLevel")
        (empty,) = feed.decode_protobuf_frame(frame.SerializeToString())
        self.assertEqual((empty.bid, empty.ask), (0, 0))

    def test_fills_walk_depth_in_venue_units_and_reject_unfilled_size(self):
        engine = ExecutionEngine(self.root)

        def buy(lots, quote):
            return engine.submit_paper_order(
                m.Lane.MCX_CRUDE,
                self.profile,
                self.contract.symbol,
                self.contract,
                m.OrderSide.BUY,
                lots,
                quote,
                self.now,
            )

        self.assertAlmostEqual(buy(2, self.quote).fill_price, 150.3)
        for q in (
            replace(self.quote, ask_depth=()),
            replace(self.quote, ts=self.now - timedelta(minutes=1)),
            replace(self.quote, bid=151),
            replace(self.quote, ask_depth=(m.DepthLevel(155, 2),)),
        ):
            self.assertEqual(buy(2, q).filled_lots, 0)
        rejected = buy(3, self.quote)
        self.assertEqual(rejected.charges_inr, 0)
        self.assertEqual(engine.orders[rejected.order_id].state, m.OrderState.REJECTED)
        nse = replace(
            self.contract, exchange="NSE_FO", instrument_key="NSE_FO|2", lot_size=500
        )
        q = replace(self.quote, instrument_key=nse.instrument_key)
        self.assertIsNone(book_price(q, nse, m.OrderSide.BUY, 1))
        self.assertEqual(
            book_price(
                replace(q, ask_depth=(m.DepthLevel(150, 500),)), nse, m.OrderSide.BUY, 1
            ),
            150,
        )

    def test_shadow_waits_for_executable_exit_across_restart(self):
        lab = ShadowStrategyLab(self.root)
        md = MarketDataStore()
        pos = lab.spawn_blocked_ghost(
            "COOLDOWN",
            "CRUDEOIL",
            self.contract.symbol,
            m.Side.CE,
            self.now,
            7600,
            10,
            self.contract,
            self.quote,
            self.now,
        )
        if pos is None:
            self.fail("expected ShadowPosition")
        self.assertEqual(lab.flatten_all("EXIT_EOD", md, self.now), 0)
        recovered = ShadowStrategyLab(self.root)
        self.assertIn(pos.shadow_id, recovered.open_shadows)
        (record,) = recovered.on_tick(
            self.contract.instrument_key, 140.0, 7550, self.now + timedelta(seconds=1)
        )
        self.assertEqual(
            (record["exit_reason"], record["exit_fill"]), ("EXIT_EOD", 139.9)
        )
        self.assertFalse(ShadowStrategyLab(self.root).open_shadows)

    def test_unfilled_primary_exit_keeps_position_and_replays_gap_at_bid(self):
        with patch.object(cfg, "REPORTS_DIR", self.root):
            desk = daemon.ExpansionDaemon(check_env_exists=False)
            fill = desk.execution.submit_paper_order(
                self.signal.lane,
                self.profile,
                self.signal.symbol,
                self.contract,
                m.OrderSide.BUY,
                2,
                self.quote,
                self.now,
            )
            pos = desk.positions.open_position(self.signal, fill)
            desk.positions.on_tick(pos.trade_id, 130, 7580, self.now, executable_bid=0)
            desk.md.quotes[self.contract.instrument_key] = replace(
                self.quote, bid_depth=(m.DepthLevel(130, 1),), bid=130
            )
            desk._execute_exit(pos.trade_id, "EXIT_OPT_SL", self.now)
            self.assertEqual(
                desk.positions.open_positions[pos.trade_id].pending_exit_reason,
                "EXIT_OPT_SL",
            )
            self.assertFalse((self.root / "trades.jsonl").exists())
            desk.md.quotes[self.contract.instrument_key] = replace(
                self.quote, bid_depth=(m.DepthLevel(129, 2),), bid=129
            )
            desk._execute_exit(pos.trade_id, "EXIT_EOD", self.now)
            (closed,) = desk.positions.closed_trades
            self.assertEqual(
                (closed.exit_reason, closed.exit_fill), ("EXIT_OPT_SL", 128.9)
            )
            self.assertFalse(desk.positions.open_positions)

    def test_open_risk_and_one_lot_cap_are_enforced(self):
        with patch.object(cfg, "REPORTS_DIR", self.root):
            desk = daemon.ExpansionDaemon(check_env_exists=False)
            verdict = desk.risk.evaluate(
                self.signal,
                replace(self.profile, max_trade_risk_rs=1050),
                {},
                80,
                self.now,
            )
            self.assertEqual(verdict.reason_code, "RISK_TOO_WIDE")
            fill = desk.execution.submit_paper_order(
                self.signal.lane,
                self.profile,
                self.signal.symbol,
                self.contract,
                m.OrderSide.BUY,
                2,
                self.quote,
                self.now,
            )
            desk.positions.open_position(self.signal, fill)
            ng = cfg.PROFILES["NATGASMINI"]
            signal = replace(
                self.signal,
                lane=m.Lane.MCX_NATGAS,
                profile_key="NATGASMINI",
                symbol="NATGASMINI",
            )
            with patch.object(cfg, "ACCOUNT_MAX_DAILY_LOSS_RS", 3000):
                verdict = desk.risk.evaluate(
                    signal, ng, desk.positions.open_positions, 80, self.now
                )
            self.assertEqual(verdict.reason_code, "ACCOUNT_OPEN_RISK_ROOM")

    def test_opening_range_and_rolling_bars_require_complete_intervals(self):
        md = MarketDataStore()
        lab = ShadowStrategyLab(self.root)
        self.assertFalse(hasattr(lab, "_update_session_ranges"))
        key = "NSE_EQ|1"
        start = self.now.replace(hour=9, minute=15)
        bars = [
            m.Bar(
                key, 5, start + timedelta(minutes=5 * i), 100, 101 + i, 99 - i, 100, 50
            )
            for i in range(6)
        ]
        md.seed_bars(key, 5, bars)
        self.assertEqual(md.donchian_levels(key, 5, 3), (105, 95))
        self.assertEqual(md.donchian_levels(key, 5, 3, include_latest=True), (106, 94))

    def test_daily_summary_only_counts_exits_on_the_requested_day(self):
        previous = self.now - timedelta(days=1)
        for name in ("trades", "shadow_entries", "shadow_ghosts"):
            rows = [
                {
                    "tag": "TEST",
                    "lane": "MCX_CRUDE",
                    "entry_ts": previous.isoformat(),
                    "exit_ts": ts.isoformat(),
                    "net_pnl_inr": pnl,
                }
                for ts, pnl in [(previous, 1000), (self.now, -100)]
            ]
            (self.root / f"{name}.jsonl").write_text(
                "".join(json.dumps(r) + "\n" for r in rows)
            )
        with patch.object(cfg, "REPORTS_DIR", self.root):
            desk = daemon.ExpansionDaemon(check_env_exists=False)
            result = json.loads(desk.write_daily_summary(self.now).read_text())
        self.assertEqual(result["performance"]["overall"]["net_pnl_inr"], -100)
        (group,) = result["shadow_ghosts"].values()
        self.assertEqual((group["trades"], group["net_pnl_inr"]), (1, -100))


class TestUpstoxBrokerAPIHardening(unittest.TestCase):
    def test_upstox_broker_api_endpoints_423_guard_and_zero_fallback_retry(
        self,
    ) -> None:
        dt_maint = datetime(2026, 12, 15, 3, 15, tzinfo=clock.IST)
        dt_open = datetime(2026, 12, 15, 9, 30, tzinfo=clock.IST)
        self.assertTrue(is_funds_maintenance_window(dt_maint))
        self.assertFalse(is_funds_maintenance_window(dt_open))

        seen_requests = []

        def _fake_opener(req, _timeout):
            seen_requests.append((req.get_method(), req.full_url))
            return {"status": "success", "data": {"ok": True}}

        sleeps = []
        api = UpstoxBrokerAPI(
            token_provider=lambda: "TEST_TOKEN",
            retry_delay_sec=2.0,
            max_retries=3,
            http_opener=_fake_opener,
            sleep_fn=lambda s: sleeps.append(s),
        )

        res_maint = api.get_funds_and_margin(now=dt_maint)
        self.assertFalse(res_maint["ok"])
        self.assertTrue(res_maint["maintenance_window"])
        self.assertEqual(res_maint["http_status"], 423)
        self.assertEqual(res_maint["error_code"], FUNDS_MAINTENANCE_ERROR_CODE)
        self.assertEqual(len(seen_requests), 0)

        res_open = api.get_funds_and_margin(segment="COM", now=dt_open)
        self.assertTrue(res_open["ok"])
        api.get_brokerage("MCX_FO|12345", 1, "I", "BUY", 100.0)
        api.post_margin(
            [
                {
                    "instrument_key": "MCX_FO|12345",
                    "quantity": 1,
                    "transaction_type": "BUY",
                    "product": "I",
                }
            ]
        )
        api.get_market_timings("2026-12-15")
        api.get_market_status("MCX")
        api.get_option_greek(["MCX_FO|12345"])

        urls = [u for _, u in seen_requests]
        self.assertTrue(any("/v3/user/get-funds-and-margin" in u for u in urls))
        self.assertTrue(any("/v2/charges/brokerage" in u for u in urls))
        self.assertTrue(any("/v2/charges/margin" in u for u in urls))
        self.assertTrue(any("/v2/market/timings/2026-12-15" in u for u in urls))
        self.assertTrue(any("/v2/market/status/MCX" in u for u in urls))
        self.assertTrue(any("/v3/market-quote/option-greek" in u for u in urls))

        attempts = {"n": 0}
        retry_sleeps = []

        def _always_fail():
            attempts["n"] += 1
            raise ConnectionError("network glitch")

        with self.assertRaises(LiveDataUnavailableError):
            retry_live_zero_fallback(
                _always_fail,
                retry_delay_sec=2.0,
                max_attempts=3,
                sleep_fn=retry_sleeps.append,
            )
        self.assertEqual(attempts["n"], 3)
        self.assertEqual(retry_sleeps, [2.0, 2.0])


class TestV3FeedAndHolidays(unittest.TestCase):
    # =========================================================================
    # PHASE 1: RELIABILITY, FEED HARDENING, ESCAPING & LOCKFILE
    # =========================================================================
    def test_v3_feed_raises_token_expired_on_401_and_403(self) -> None:
        feed = UpstoxV3FeedClient(asyncio.Queue())
        with patch(
            "feed.v3_feed.read_access_token_readonly", return_value="dummy-token"
        ):
            for code in (401, 403):
                err = urllib.error.HTTPError(
                    "https://api.upstox.com",
                    code,
                    "Unauthorized",
                    Message(),
                    io.BytesIO(b""),
                )
                with patch("urllib.request.urlopen", side_effect=err):
                    with self.assertRaises(TokenExpiredError):
                        feed._authorize_ws_url()

    def test_v3_feed_priority_queue_shedding_preserves_open_position_ticks(
        self,
    ) -> None:
        alerts = []
        q: asyncio.Queue = asyncio.Queue(maxsize=2)
        feed = UpstoxV3FeedClient(
            q,
            on_alert=lambda t, msg, lvl: alerts.append((t, msg, lvl)),
            priority_keys_fn=lambda: {"MCX_FO|OPEN_POS"},
        )
        now = datetime(2026, 12, 9, 18, 0, tzinfo=clock.IST)
        q1 = m.Quote("NSE_EQ|WATCH1", now, 100.0, 99.9, 100.1)
        q2 = m.Quote("NSE_EQ|WATCH2", now, 200.0, 199.9, 200.1)
        q_prio = m.Quote("MCX_FO|OPEN_POS", now, 150.0, 149.9, 150.1)
        feed._enqueue_quote(q1)
        feed._enqueue_quote(q2)
        feed._enqueue_quote(q_prio)
        self.assertEqual(feed.dropped_ticks, 1)
        items = [q.get_nowait(), q.get_nowait()]
        self.assertIn(q_prio, items)
        self.assertTrue(len(alerts) >= 1)

    def test_per_exchange_holidays_separate_nse_and_mcx(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            hol_file = Path(td) / "upstox_holidays.json"
            hol_file.write_text(
                json.dumps(
                    {
                        "NSE_FO": ["2026-12-10"],
                        "MCX_FO": ["2026-12-11"],
                    }
                ),
                encoding="utf-8",
            )
            res = InstrumentResolver(cache_dir=Path(td))
            self.assertTrue(res.is_exchange_holiday(date(2026, 12, 10), "NSE_FO"))
            self.assertFalse(res.is_exchange_holiday(date(2026, 12, 10), "MCX_FO"))
            self.assertFalse(res.is_all_exchanges_holiday(date(2026, 12, 10)))
            self.assertTrue(res.is_exchange_holiday(date(2026, 12, 11), "MCX_FO"))
            self.assertFalse(res.is_exchange_holiday(date(2026, 12, 11), "NSE_FO"))

    def test_micro_tracker_preserves_ofi_cvd_across_mid_session_snapshot(self) -> None:
        md = MarketDataStore()
        key = "MCX_FO|CRDFUT_SNAP"
        t0 = datetime(2026, 12, 9, 18, 0, tzinfo=clock.IST)
        for i in range(6):
            px = 6000.0 + i * 0.5
            q = m.Quote(
                key,
                t0 + timedelta(seconds=i),
                ltp=px + 0.1,
                bid=px,
                ask=px + 0.1,
                ltq=50,
                vtt=1000 + i * 50,
                bid_depth=(m.DepthLevel(px, 400 + i * 50),),
                ask_depth=(m.DepthLevel(px + 0.1, 100),),
            )
            md.on_tick(q)
        before_delta = md.microstructure(key).tape_delta_60s
        before_ticks = md.microstructure(key).ticks_seen
        self.assertGreater(before_delta, 0.0)

        # Mid-session reconnect sends is_snapshot=True on same trading date -> must NOT
        # wipe OFI/tape delta/ticks!
        snap_q = m.Quote(
            key,
            t0 + timedelta(seconds=10),
            ltp=6003.0,
            bid=6002.9,
            ask=6003.0,
            ltq=50,
            vtt=1300,
            is_snapshot=True,
            bid_depth=(m.DepthLevel(6002.9, 600),),
            ask_depth=(m.DepthLevel(6003.0, 100),),
        )
        md.on_tick(snap_q)
        after = md.microstructure(key)
        self.assertEqual(after.tape_delta_60s, before_delta)
        self.assertGreaterEqual(after.ticks_seen, before_ticks)


class TestFeedRunner(unittest.TestCase):
    """Unit tests for feed/candle_fetcher.py (fetch_v3_candles)."""

    def test_fetch_v3_candles_merges_dedups_sorts_and_normalizes_ist(self) -> None:
        from feed import candle_fetcher as runner

        hist_payload = {
            "status": "success",
            "data": {
                "candles": [
                    ["2026-12-18T09:20:00+05:30", 101.0, 105.0, 100.0, 104.0, 500, 1200],
                    ["2026-12-18T09:15:00+05:30", 100.0, 102.0, 99.5, 101.0, 400, 1100],
                ]
            },
        }
        intra_payload = {
            "status": "success",
            "data": {
                "candles": [
                    ["2026-12-18T09:20:00+05:30", 101.0, 106.0, 100.0, 105.5, 650, 1250],
                    ["2026-12-18T09:25:00+05:30", 105.5, 108.0, 105.0, 107.0, 700, 1300],
                ]
            },
        }
        responses = [hist_payload, intra_payload]

        class _FakeResp:
            def __init__(self, payload: dict) -> None:
                self._raw = json.dumps(payload).encode("utf-8")

            def read(self) -> bytes:
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        def _fake_urlopen(_req, timeout=15):
            return _FakeResp(responses.pop(0))

        with (
            patch.object(runner, "read_access_token_readonly", return_value="TOK"),
            patch.object(runner, "https_urlopen", side_effect=_fake_urlopen),
        ):
            bars = runner.fetch_v3_candles("MCX_FO|CRD", "minutes", "5", days_back=2)

        self.assertEqual(len(bars), 3)
        self.assertEqual([b.ts.strftime("%H:%M") for b in bars], ["09:15", "09:20", "09:25"])
        # Intraday candle overwrites duplicate timestamp with updated close/volume/oi
        self.assertAlmostEqual(bars[1].close, 105.5)
        self.assertEqual(bars[1].oi, 1250.0)
        self.assertEqual(bars[0].timeframe_min, 5)
        self.assertEqual(bars[0].ts.tzinfo, clock.IST)

    def test_fetch_v3_candles_retries_http_429_and_alerts_on_401(self) -> None:
        import urllib.error
        from feed import candle_fetcher as runner

        calls = {"n": 0}
        sleeps: list[float] = []
        alerts: list[tuple[str, str, str]] = []

        class _FakeResp:
            def read(self) -> bytes:
                return json.dumps(
                    {"data": {"candles": [["2026-12-18T10:00:00+05:30", 50, 52, 49, 51, 100]]}}
                ).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        def _urlopen_429_then_401(_req, timeout=15):
            calls["n"] += 1
            if calls["n"] == 1:
                raise urllib.error.HTTPError("https://api.upstox.com", 429, "Too Many", {}, None)
            if calls["n"] == 2:
                return _FakeResp()
            raise urllib.error.HTTPError("https://api.upstox.com", 401, "Unauthorized", {}, None)

        with (
            patch.object(runner, "read_access_token_readonly", return_value="TOK"),
            patch.object(runner, "https_urlopen", side_effect=_urlopen_429_then_401),
            patch.object(runner.time, "sleep", side_effect=sleeps.append),
        ):
            bars = runner.fetch_v3_candles(
                "NSE_EQ|SBIN",
                "minutes",
                "5",
                on_alert=lambda t, msg, lvl: alerts.append((t, msg, lvl)),
            )

        self.assertEqual(len(bars), 1)
        self.assertEqual(len(sleeps), 1)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0][2], "CRITICAL")
        self.assertIn("401", alerts[0][1])

    def test_fetch_v3_candles_skips_intraday_for_days_unit(self) -> None:
        from feed import candle_fetcher as runner

        seen_urls: list[str] = []

        class _FakeResp:
            def read(self) -> bytes:
                return json.dumps(
                    {"data": {"candles": [["2026-12-18T00:00:00+05:30", 100, 105, 98, 104, 1000]]}}
                ).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        def _fake_urlopen(req, timeout=15):
            seen_urls.append(req.full_url)
            return _FakeResp()

        with (
            patch.object(runner, "read_access_token_readonly", return_value="TOK"),
            patch.object(runner, "https_urlopen", side_effect=_fake_urlopen),
        ):
            bars = runner.fetch_v3_candles("MCX_FO|CRD", "days", "1", days_back=10)

        self.assertEqual(len(bars), 1)
        self.assertEqual(len(seen_urls), 1)
        self.assertNotIn("/intraday/", seen_urls[0])

    def test_ws_market_info_and_403_circuit_breaker(self) -> None:
        d = daemon_mod.ExpansionDaemon(check_env_exists=False)
        now = datetime(2026, 12, 22, 9, 20, 0, tzinfo=clock.IST)
        pb = d.feed._pb2
        frame = pb.FeedResponse(
            currentTs=int(now.timestamp() * 1000),
            type=pb.market_info,
        )
        frame.marketInfo.segmentStatus["NSE_FO"] = pb.NORMAL_OPEN
        frame.marketInfo.segmentStatus["MCX_FO"] = pb.NORMAL_OPEN
        quotes = d.feed.decode_protobuf_frame(frame.SerializeToString())
        self.assertEqual(quotes, [])
        self.assertEqual(d.feed.segment_status["NSE_FO"], "NORMAL_OPEN")
        self.assertEqual(d.feed.segment_status["MCX_FO"], "NORMAL_OPEN")

        calls = {"timings": 0, "status": 0}

        def _forbid_timings(_day):
            calls["timings"] += 1
            raise urllib.error.HTTPError(
                "https://api.upstox.com", 403, "Forbidden", Message(), io.BytesIO(b"")
            )

        def _forbid_status(_exch):
            calls["status"] += 1
            raise urllib.error.HTTPError(
                "https://api.upstox.com", 403, "Forbidden", Message(), io.BytesIO(b"")
            )

        with (
            patch.object(d.broker_api, "get_market_timings", side_effect=_forbid_timings),
            patch.object(d.broker_api, "get_market_status", side_effect=_forbid_status),
        ):
            t1 = d._refresh_broker_market_telemetry(now)
            t2 = d._refresh_broker_market_telemetry(now + timedelta(minutes=5))

        self.assertEqual(calls["timings"], 1)
        self.assertEqual(calls["status"], 0)
        self.assertTrue(t1["rest_403_circuit_open"])
        self.assertTrue(t2["rest_403_circuit_open"])
        self.assertEqual(t2["status"]["NSE"]["status"], "NORMAL_OPEN")
        self.assertEqual(t2["status"]["MCX"]["status"], "NORMAL_OPEN")

    def test_ws_subscribe_preserves_tail_priority_keys_under_cap(self) -> None:
        async def _run():
            tq: asyncio.Queue = asyncio.Queue(maxsize=10)
            prio = {"NSE_FO|KEY_1599", "MCX_FO|OPEN_POS"}
            feed = UpstoxV3FeedClient(tq, priority_keys_fn=lambda: prio)
            keys = [f"NSE_FO|KEY_{i}" for i in range(1600)] + ["MCX_FO|OPEN_POS"]
            await feed.subscribe(keys)
            return feed._subscribed

        subs = asyncio.run(_run())
        self.assertEqual(len(subs), int(cfg.MAX_WS_SUBSCRIPTIONS))
        self.assertIn("NSE_FO|KEY_1599", subs)
        self.assertIn("MCX_FO|OPEN_POS", subs)

    def test_bootstrap_caches_seeded_series_across_retries(self) -> None:
        d = daemon_mod.ExpansionDaemon(check_env_exists=False)
        now = datetime(2026, 12, 22, 9, 20, 0, tzinfo=clock.IST)
        spec_a = ("NSE_EQ|A", "minutes", "5", 5)
        spec_b = ("NSE_EQ|B", "minutes", "5", 5)
        spec_c = ("NSE_EQ|C", "minutes", "5", 5)
        bar_a = m.Bar("NSE_EQ|A", 5, now - timedelta(minutes=5), 100, 101, 99, 100.5, 50)
        fetched_specs_calls: list[list] = []

        def _fake_fetch(specs):
            fetched_specs_calls.append(list(specs))
            out = {}
            for sp in specs:
                if sp == spec_a:
                    out[sp] = [bar_a]
                else:
                    out[sp] = []
            return out

        with (
            patch.object(clock, "now_ist", return_value=now),
            patch.object(d.resolver, "refresh_holidays_from_upstox", return_value=None),
            patch.object(d.resolver, "refresh_bod_master", return_value=10),
            patch.object(d.resolver, "refresh_ban_and_earnings", return_value=None),
            patch.object(d, "_refresh_broker_market_telemetry", return_value={}),
            patch.object(
                d,
                "_collect_bootstrap_targets",
                return_value=({}, {}, {}, [], [], [], [spec_a, spec_b, spec_c]),
            ),
            patch.object(d, "_fetch_candle_cache", side_effect=_fake_fetch),
        ):
            d._bootstrap_instruments_and_candles()
            d._bootstrap_instruments_and_candles()

        self.assertEqual(fetched_specs_calls[0], [spec_a, spec_b, spec_c])
        self.assertEqual(fetched_specs_calls[1], [spec_b, spec_c])
        self.assertTrue(d._bootstrap_needs_retry)
        self.assertEqual(d._bootstrap_retry_count, 2)

    def test_phase2_feed_dedup_excludes_ts_and_clamps_stale_atp_cp(self) -> None:
        feed = UpstoxV3FeedClient(asyncio.Queue())
        pb = feed._pb2
        key = "MCX_FO|P2_DEDUP"
        now = datetime(2026, 12, 22, 10, 0, 0, tzinfo=clock.IST)
        ms = int(now.timestamp() * 1000)

        frame = pb.FeedResponse(currentTs=ms, type=pb.live_feed)
        mkt = frame.feeds[key].fullFeed.marketFF
        mkt.ltpc.ltt, mkt.ltpc.ltp, mkt.ltpc.ltq, mkt.ltpc.cp = ms, 100.0, 5, 95.0
        mkt.marketLevel.bidAskQuote.add(bidP=99.5, bidQ=10, askP=100.5, askQ=10)
        mkt.vtt, mkt.atp = 1000, 98.0

        q1 = feed.decode_protobuf_frame(frame.SerializeToString())
        self.assertEqual(len(q1), 1)
        self.assertEqual(feed.deduped_quotes, 0)

        # Advancing currentTs with identical market fields must be deduplicated (FEED-05)
        frame.currentTs = ms + 1000
        q2 = feed.decode_protobuf_frame(frame.SerializeToString())
        self.assertEqual(q2, [])
        self.assertEqual(feed.deduped_quotes, 1)

        # Stale ltt_ms < prev.ltt_ms must clamp ltp, ltt_ms, ltq, vtt, atp, and cp (FEED-04)
        frame.currentTs = ms + 2000
        mkt.ltpc.ltt = ms - 500
        mkt.ltpc.ltp = 999.0
        mkt.ltpc.ltq = 50
        mkt.ltpc.cp = 500.0
        mkt.atp = 999.0
        mkt.marketLevel.bidAskQuote[0].bidQ = 12  # change book so frame is not deduped
        q3 = feed.decode_protobuf_frame(frame.SerializeToString())
        self.assertEqual(len(q3), 1)
        self.assertAlmostEqual(q3[0].ltp, 100.0)
        self.assertAlmostEqual(q3[0].atp, 98.0)
        self.assertAlmostEqual(q3[0].cp, 95.0)
        self.assertEqual(q3[0].ltq, 0)

    def test_phase2_seed_snapshot_populates_quote_without_creating_bars(self) -> None:
        md = MarketDataStore()
        key = "MCX_FO|P2_SNAP"
        md.ensure_series(key, 5)
        t0 = datetime(2026, 12, 22, 9, 15, 0, tzinfo=clock.IST)
        snap_q = m.Quote(
            key,
            t0 - timedelta(seconds=120),  # older than MAX_FEED_AGE_SEC
            ltp=120.0,
            bid=119.5,
            ask=120.5,
            vtt=5000,
            oi=12_000,
            iv=24.5,
            atp=118.0,
            is_snapshot=True,
            session_open=115.0,
        )
        md.seed_snapshot(snap_q)
        self.assertEqual(md.seeded_snapshots, 1)
        self.assertIsNotNone(md.latest_quote(key))
        self.assertEqual(md.latest_quote(key).iv, 24.5)
        self.assertEqual(md.session_open_price(key), 115.0)
        self.assertIsNone(md.ensure_series(key, 5).cur_ts)
        self.assertEqual(len(md.ensure_series(key, 5).bars), 0)

    def test_phase4_ingress_telemetry_and_post_reconnect_bar_close_late(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            with patch.object(cfg, "REPORTS_DIR", rdir):
                d = daemon_mod.ExpansionDaemon(check_env_exists=False)
                now = datetime(2026, 12, 22, 10, 15, 50, tzinfo=clock.IST)
                ukey = "MCX_FO|CRD_FUT"
                d._underlying_map[ukey] = ("CRUDEOIL", "CRUDEOIL")
                d.feed.last_disconnect_ts = now - timedelta(seconds=25)
                late_bar = m.Bar(
                    ukey,
                    5,
                    datetime(2026, 12, 22, 10, 10, 0, tzinfo=clock.IST),
                    6000.0,
                    6010.0,
                    5995.0,
                    6005.0,
                    100.0,
                )
                d._handle_closed_underlying_bar(late_bar, now, [])
                self.assertEqual(d.bar_close_late_count, 1)
                self.assertEqual(d.bar_close_late_post_reconnect, 1)

                # Another late bar >60s after disconnect should increment total only
                d.feed.last_disconnect_ts = now - timedelta(seconds=120)
                d._handle_closed_underlying_bar(late_bar, now, [])
                self.assertEqual(d.bar_close_late_count, 2)
                self.assertEqual(d.bar_close_late_post_reconnect, 1)

                state = d.build_dashboard_state()
                tel = state.get("ingress_telemetry")
                self.assertIsInstance(tel, dict)
                for field in (
                    "dropped_stale_ticks",
                    "dropped_future_ticks",
                    "dropped_ooo_ticks",
                    "seeded_snapshots",
                    "deduped_quotes",
                    "bar_close_late_count",
                    "bar_close_late_post_reconnect",
                ):
                    self.assertIn(field, tel)
                self.assertEqual(tel["bar_close_late_count"], 2)
                self.assertEqual(tel["bar_close_late_post_reconnect"], 1)


if __name__ == "__main__":
    unittest.main()
