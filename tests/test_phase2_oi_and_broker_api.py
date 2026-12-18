"""Phase 2 Verification Suite: NSE Futures OI, 15m OI Regime, Option Band OI, Entry
Telemetry & UpstoxBrokerAPI.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core import clock
from core import models as m
import daemon as daemon_mod
from execution.position_manager import PositionManager
from execution.risk_manager import RiskManager
from feed.instrument_resolver import InstrumentResolver
from feed.market_data import MarketDataStore, classify_oi_regime
from strategy.strategy_engine import StrategyEngine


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
                bars.append(m.Bar(ukey, 5, bt, 2986.0, 2992.0, 2984.0, 2989.0, 1000.0))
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

        # Brokerage calibration: live return vs None on error
        with patch.object(
            d.broker_api,
            "get_brokerage",
            return_value={"data": {"charges": {"total": 42.5}}},
        ):
            brk = d.check_brokerage_calibration("NSE_FO|REL_3000_CE", 500, 60.0)
        if brk is None:
            self.fail("expected brokerage calibration dict")
        self.assertAlmostEqual(brk["charges"]["total"], 42.5)

        with patch.object(
            d.broker_api, "get_brokerage", side_effect=RuntimeError("offline")
        ):
            self.assertIsNone(
                d.check_brokerage_calibration("NSE_FO|REL_3000_CE", 500, 60.0)
            )


if __name__ == "__main__":
    unittest.main()
