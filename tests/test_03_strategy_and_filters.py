"""v4.7 Strategy Engine, Setups, Live Greek Delta, Contract Selection & Filter Governance Suite."""

from __future__ import annotations

import dataclasses
from datetime import date, datetime, timedelta
from pathlib import Path
import tempfile
import unittest

from core import clock
from core import config as cfg
from core import models as m
from execution.risk_manager import RiskManager
from feed.market_data import IndicatorSnapshot, MarketDataStore
from strategy.strategy_engine import StrategyEngine
from tests._helpers import FakeResolver, mk_contract, mk_quote, seed_breakout_5m_bars


class TestStrategyAndFilters(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.reports_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_crude_breakout(
        self,
        *,
        opt_bid: float = 149.20,
        opt_ask: float = 150.80,
        bid_qty: int = 500,
        ask_qty: int = 500,
        ltt_age_sec: int = 0,
        spike_5m: float | None = 0.5,
        session_high_pad: float = 25.0,
    ):
        md = MarketDataStore()
        u_key, opt_key = "MCX_FO|CRUDE_FUT", "MCX_FO|CRUDE_6100CE"
        start_ts = datetime(2026, 12, 22, 13, 30, 0, tzinfo=clock.IST)
        last_bar = seed_breakout_5m_bars(md, u_key, start_ts, base_px=6000.0, step=1.0, bar_pad=5.0, breakout_jump=12.0)
        now = last_bar.ts + timedelta(minutes=5, seconds=3)
        md.set_daily_levels(u_key, pdh=6100.0, pdl=5950.0, daily_close=6000.0, daily_ema20=5990.0)
        md.on_tick(mk_quote(u_key, last_bar.close - 5.0, last_bar.close - 5.5, last_bar.close - 4.5, now - timedelta(minutes=5)))
        md.on_tick(mk_quote(u_key, last_bar.close, last_bar.close - 0.5, last_bar.close + 0.5, now, session_high=last_bar.close + session_high_pad, session_low=5990.0))

        c = mk_contract("CRUDEOIL", opt_key, strike=6050.0, lot_size=100)
        if spike_5m is not None:
            md.on_tick(mk_quote(opt_key, 150.0 - spike_5m, 149.5 - spike_5m, 150.5 - spike_5m, now - timedelta(minutes=5)))
        ltt_ms = int((now - timedelta(seconds=ltt_age_sec)).timestamp() * 1000)
        md.on_tick(mk_quote(opt_key, 150.0, opt_bid, opt_ask, now, bid_qty=bid_qty, ask_qty=ask_qty, delta=0.52, iv=32.0, ltt_ms=ltt_ms))

        rm = RiskManager()
        rm.reset_for_day(now.date())
        eng = StrategyEngine(md, FakeResolver([c]), rm, reports_dir=self.reports_dir)
        return eng.evaluate_bar_close("CRUDEOIL", "CRUDEOIL", u_key, last_bar, now, True, now, {}, defer_commit=True)

    def test_breakout_emits_signal_and_tags_tight_spread_shadow(self) -> None:
        dec, sig, verd = self._run_crude_breakout()
        self.assertIsNotNone(sig, f"Expected Signal, got {dec}")
        self.assertTrue(verd.approved)
        self.assertIn("SPRD_TIGHT_SHADOW", sig.shadow_tags)
        self.assertGreater(sig.opt_risk_pts, 0.0)
        self.assertLess(sig.underlying_sl, sig.underlying_price)

    def test_option_ltt_60s_live_book_threshold(self) -> None:
        _dec_ok, sig_ok, _ = self._run_crude_breakout(opt_bid=149.5, opt_ask=150.5, ltt_age_sec=35)
        self.assertIsNotNone(sig_ok)
        dec_stale, sig_stale, _ = self._run_crude_breakout(opt_bid=149.5, opt_ask=150.5, ltt_age_sec=65)
        self.assertIsNone(sig_stale)
        self.assertEqual(dec_stale.reason_code, "OPT_QUOTE_STALE")
        self.assertIn("ltt=65s", dec_stale.detail)

    def test_live_filters_block_evaporating_bid_and_blowoff_chase(self) -> None:
        # EVAPORATING_BID is LIVE in v4.7
        dec_eb, sig_eb, _ = self._run_crude_breakout(opt_bid=149.9, opt_ask=150.1, bid_qty=50, ask_qty=2000)
        self.assertIsNone(sig_eb)
        self.assertEqual(dec_eb.reason_code, "EVAPORATING_BID")

        # EXHAUSTION_EXTENDED: passes at day-range high with 0R / None drift, blocks on blowoff chase
        for spike, expect_block in ((None, False), (0.0, False), (35.0, True)):
            dec, sig, _ = self._run_crude_breakout(opt_bid=149.5, opt_ask=150.5, spike_5m=spike, session_high_pad=0.5)
            if expect_block:
                self.assertIsNone(sig)
                self.assertEqual(dec.reason_code, "EXHAUSTION_EXTENDED")
            else:
                self.assertIsNotNone(sig, f"spike={spike} should pass, got {dec}")
                self.assertNotIn("EXHAUSTION_EXTENDED", sig.shadow_tags)

    def test_mcx_vs_nse_high_vwap_dist_and_entry_windows(self) -> None:
        # NSE high VWAP extension blocked in v4.7 LIVE mode; MCX passes without 5m chase
        md = MarketDataStore()
        u_key, opt_key = "NSE_EQ|REL", "NSE_FO|REL_1500CE"
        start_ts = datetime(2026, 12, 22, 9, 30, 0, tzinfo=clock.IST)
        last_bar = seed_breakout_5m_bars(md, u_key, start_ts, base_px=1500.0, step=1.5, bar_pad=1.0, breakout_jump=5.0)
        now = last_bar.ts + timedelta(minutes=5, seconds=2)
        md.set_daily_levels(u_key, pdh=last_bar.close - 2.0, pdl=1495.0, daily_close=1495.0, daily_ema20=1495.0)
        md.on_tick(mk_quote(u_key, last_bar.close, last_bar.close - 0.5, last_bar.close + 0.5, now, atp=1505.0, session_high=last_bar.close + 0.5, session_low=1495.0))
        c = mk_contract("RELIANCE", opt_key, strike=round(last_bar.close), lot_size=500, exchange="NSE_FO")
        md.on_tick(mk_quote(opt_key, 38.5, 38.4, 38.6, now - timedelta(minutes=5), bid_qty=5000, ask_qty=5000, vtt=50000))
        md.on_tick(mk_quote(opt_key, 40.0, 39.9, 40.1, now, bid_qty=5000, ask_qty=5000, vtt=50000, delta=0.50))
        rm = RiskManager()
        rm.reset_for_day(now.date())
        eng = StrategyEngine(md, FakeResolver([c]), rm, reports_dir=self.reports_dir)
        dec, sig, _ = eng.evaluate_bar_close("NSE_STOCK", "RELIANCE", u_key, last_bar, now, True, now, {})
        self.assertIsNone(sig)
        self.assertEqual(dec.reason_code, "EXHAUSTION_EXTENDED")

        # Entry window cutoffs: NSE 14:50 (>14:45) and CRUDEOIL 11:20 (<entry_start) -> OUTSIDE_WINDOW
        late_bar = seed_breakout_5m_bars(md, u_key, datetime(2026, 12, 22, 12, 30, 0, tzinfo=clock.IST), base_px=1500.0, step=0.5, bar_pad=2.0, breakout_jump=5.0)
        after_1445 = late_bar.ts + timedelta(minutes=5, seconds=2)
        md.on_tick(mk_quote(u_key, late_bar.close, late_bar.close - 0.5, late_bar.close + 0.5, after_1445))
        dec_late, sig_late, _ = eng.evaluate_bar_close("NSE_STOCK", "RELIANCE", u_key, late_bar, after_1445, True, after_1445, {})
        self.assertIsNone(sig_late)
        self.assertEqual(dec_late.reason_code, "OUTSIDE_WINDOW")

        crude_early = seed_breakout_5m_bars(md, "MCX_FO|CRUDE_EARLY", datetime(2026, 12, 22, 9, 0, 0, tzinfo=clock.IST), base_px=6000.0, step=1.0, bar_pad=5.0, breakout_jump=12.0)
        t_early = crude_early.ts + timedelta(minutes=5, seconds=2)
        md.on_tick(mk_quote("MCX_FO|CRUDE_EARLY", crude_early.close, crude_early.close - 0.5, crude_early.close + 0.5, t_early))
        dec_early, sig_early, _ = eng.evaluate_bar_close("CRUDEOIL", "CRUDEOIL", "MCX_FO|CRUDE_EARLY", crude_early, t_early, True, t_early, {})
        self.assertIsNone(sig_early)
        self.assertEqual(dec_early.reason_code, "OUTSIDE_WINDOW")

    def test_iv_spike_decimal_units_short_covering_pe_only_and_depth_telemetry(self) -> None:
        md = MarketDataStore()
        u_key, opt_ce = "NSE_EQ|MM", "NSE_FO|MM_3450CE"
        last_bar = seed_breakout_5m_bars(md, u_key, datetime(2026, 12, 22, 9, 30, 0, tzinfo=clock.IST), base_px=3400.0, step=0.5, bar_pad=4.0, breakout_jump=5.0)
        now = last_bar.ts + timedelta(minutes=5, seconds=2)
        md.set_daily_levels(u_key, pdh=last_bar.close - 2.0, pdl=3390.0, daily_close=3400.0, daily_ema20=3395.0)
        md.on_tick(mk_quote(u_key, last_bar.close - 5.0, last_bar.close - 5.5, last_bar.close - 4.5, now - timedelta(minutes=5), oi=100000))
        md.on_tick(mk_quote(u_key, last_bar.close, last_bar.close - 0.5, last_bar.close + 0.5, now, atp=last_bar.close - 2.0, oi=95000, session_high=last_bar.close + 10.0, session_low=3395.0))
        c = mk_contract("M&M", opt_ce, strike=3450.0, lot_size=200, exchange="NSE_FO")
        md.on_tick(mk_quote(opt_ce, 40.0, 39.9, 40.1, now - timedelta(minutes=5), bid_qty=1000, ask_qty=1000, vtt=50000, delta=0.50, iv=0.1750))
        q_now = dataclasses.replace(
            mk_quote(opt_ce, 40.5, 40.4, 40.6, now, bid_qty=1000, ask_qty=1000, vtt=50000, delta=0.50, iv=0.1850),
            bid_depth=[m.DepthLevel(40.4, 800, 1), m.DepthLevel(40.3, 800, 1)],
            ask_depth=[m.DepthLevel(40.6, 1000, 1)],
        )
        md.on_tick(q_now)

        rm = RiskManager()
        rm.reset_for_day(now.date())
        eng = StrategyEngine(md, FakeResolver([c]), rm, reports_dir=self.reports_dir)
        dec, sig, _ = eng.evaluate_bar_close("NSE_STOCK", "M&M", u_key, last_bar, now, True, now, {})
        self.assertIsNotNone(sig, f"Expected M&M CE signal, got {dec}")
        self.assertIn("IV_SPIKE_PRE5M", sig.shadow_tags)
        self.assertNotIn("OI_SHORT_COVERING", sig.shadow_tags)
        # M&M = 2 lots * 200 = 400 qty / 1600 top5_bid_qty = 25.0%
        self.assertAlmostEqual(float(sig.entry_telemetry["entry_order_qty_pct_of_top5_bid"]), 25.0, places=1)

    def test_zero_fallback_delta_and_upstox_v3_greek_rescue_with_telemetry(self) -> None:
        """delta=0.0 without API rejects DELTA_UNAVAILABLE; Upstox v3 Greek API rescues OTM-1 & logs opt_delta."""
        md = MarketDataStore()
        u_key = "NSE_EQ|REL"
        last_bar = seed_breakout_5m_bars(md, u_key, datetime(2026, 12, 22, 9, 30, 0, tzinfo=clock.IST), base_px=1500.0, step=0.5, bar_pad=4.0, breakout_jump=5.0)
        now = last_bar.ts + timedelta(minutes=5, seconds=2)
        md.set_daily_levels(u_key, pdh=last_bar.close - 2.0, pdl=1490.0, daily_close=1500.0, daily_ema20=1495.0)
        md.on_tick(mk_quote(u_key, last_bar.close, last_bar.close - 0.5, last_bar.close + 0.5, now, atp=last_bar.close - 2.0, session_high=last_bar.close + 10.0, session_low=1495.0))

        c_itm = mk_contract("RELIANCE", "NSE_FO|REL_1500CE", strike=1500.0, lot_size=500, exchange="NSE_FO")
        c_atm = mk_contract("RELIANCE", "NSE_FO|REL_1540CE", strike=1540.0, lot_size=500, exchange="NSE_FO")
        c_otm = mk_contract("RELIANCE", "NSE_FO|REL_1560CE", strike=1560.0, lot_size=500, exchange="NSE_FO")

        class _MultiResolver(FakeResolver):
            def resolve_strikes(self, symbol: str, underlying_ltp: float, side: m.Side, expiry: date):
                return c_atm, c_itm

            def resolve_strike_band(self, symbol: str, underlying_ltp: float, side: m.Side, expiry: date, width: int = 2):
                return [c_itm, c_atm, c_otm]

        # ATM thin-bid, ITM-1 stale, OTM-1 liquid with unset delta=0.0
        md.on_tick(mk_quote(c_atm.instrument_key, 40.0, 39.8, 40.2, now, bid_qty=100, ask_qty=2000, vtt=50000, delta=0.50))
        md.on_tick(mk_quote(c_itm.instrument_key, 60.0, 59.8, 60.2, now, bid_qty=2000, ask_qty=2000, vtt=50000, delta=0.65, ltt_ms=int((now - timedelta(seconds=90)).timestamp() * 1000)))
        md.on_tick(mk_quote(c_otm.instrument_key, 28.0, 27.9, 28.1, now, bid_qty=2000, ask_qty=2000, vtt=50000, delta=0.0))

        rm = RiskManager()
        rm.reset_for_day(now.date())
        res = _MultiResolver([c_itm, c_atm, c_otm])

        # Without Greek API -> strictly rejects DELTA_UNAVAILABLE (zero fabricated fallback)
        eng_no_api = StrategyEngine(md, res, rm, reports_dir=self.reports_dir)
        dec0, sig0, _ = eng_no_api.evaluate_bar_close("NSE_STOCK", "RELIANCE", u_key, last_bar, now, True, now, {}, defer_commit=True)
        self.assertIsNone(sig0)
        self.assertEqual(dec0.reason_code, "DELTA_UNAVAILABLE")

        # With Upstox v3 Greek API -> resolves live delta=0.40 and logs opt_delta in entry_telemetry
        class _GreekAPI:
            def get_option_greek(self, keys: list[str]) -> dict:
                return {"status": "success", "data": {k: {"delta": 0.40, "iv": 28.0} for k in keys}}

        eng = StrategyEngine(md, res, rm, reports_dir=self.reports_dir, broker_api=_GreekAPI())
        dec1, sig1, _ = eng.evaluate_bar_close("NSE_STOCK", "RELIANCE", u_key, last_bar, now, True, now, {}, defer_commit=True)
        self.assertIsNotNone(sig1, f"Expected OTM-1 rescue, got {dec1}")
        self.assertEqual(sig1.contract.instrument_key, c_otm.instrument_key)
        self.assertAlmostEqual(sig1.delta_used, 0.40, places=2)
        self.assertAlmostEqual(float(sig1.entry_telemetry["opt_delta"]), 0.40, places=4)

        # Thin bid on OTM-1 as well -> THIN_BOOK
        md.on_tick(mk_quote(c_otm.instrument_key, 28.0, 27.9, 28.1, now + timedelta(seconds=1), bid_qty=100, ask_qty=2000, vtt=50000, delta=0.40))
        dec2, sig2, _ = eng.evaluate_bar_close("NSE_STOCK", "RELIANCE", u_key, last_bar, now + timedelta(seconds=1), True, now + timedelta(seconds=1), {}, defer_commit=True)
        self.assertIsNone(sig2)
        self.assertEqual(dec2.reason_code, "THIN_BOOK")

    def test_setup_detectors_ema_orb_nr_us_range_and_sweep_trap(self) -> None:
        """Verifies core setup triggers, reject boundaries, and per-symbol routing."""
        eng = StrategyEngine(MarketDataStore(), FakeResolver([]), RiskManager(), reports_dir=self.reports_dir)

        # 1. EMA pullback: strong close passes, weak close (<0.55) rejects
        ref_prev = m.Bar("NSE_EQ|REL", 5, datetime(2026, 12, 22, 10, 25, tzinfo=clock.IST), 1506.0, 1509.0, 1503.0, 1506.0, 2000.0)
        snap_ema = IndicatorSnapshot("NSE_EQ|REL", 5, ema_fast=1505.0, ema_slow=1495.0, atr14=10.0, adx14=28.0, vwap=1498.0, prev_vwap=1497.0, vol_ratio=1.5, bars_count=30, prev_bar=ref_prev)
        self.assertEqual(eng._detect_ema_pullback(m.Bar("NSE_EQ|REL", 5, datetime(2026, 12, 22, 10, 30, tzinfo=clock.IST), 1506.0, 1514.0, 1504.0, 1512.0, 3000.0), ref_prev, snap_ema), m.Side.CE)
        self.assertIsNone(eng._detect_ema_pullback(m.Bar("NSE_EQ|REL", 5, datetime(2026, 12, 22, 10, 35, tzinfo=clock.IST), 1506.0, 1518.0, 1506.0, 1509.6, 3000.0), ref_prev, snap_ema))

        # 2. ORB_5M + per-symbol routing (SUNPHARMA allowed, ICICIBANK blocked, >=11:35 ignored)
        md_orb = MarketDataStore()
        ser = md_orb.ensure_series("NSE_EQ|ORB", 5, 9, 21)
        base = datetime(2026, 12, 22, 9, 15, tzinfo=clock.IST)
        for i in range(6):
            ser.ingest_closed_bar(m.Bar("NSE_EQ|ORB", 5, base + timedelta(minutes=5 * i), 1004.0, 1012.0, 1000.0, 1006.0, 1000.0))
        bo = m.Bar("NSE_EQ|ORB", 5, base + timedelta(minutes=30), 1006.0, 1017.0, 1005.0, 1016.0, 2000.0)
        ser.ingest_closed_bar(bo)
        s_orb = md_orb.snapshot("NSE_EQ|ORB", 5, closed=True)
        s_orb.atr14, s_orb.vwap, s_orb.prev_vwap, s_orb.vol_ratio = 8.0, 1005.0, 1005.0, 2.0
        eng_orb = StrategyEngine(md_orb, FakeResolver([]), RiskManager(), reports_dir=self.reports_dir)
        prof_nse = cfg.PROFILES["NSE_STOCK"]
        self.assertEqual(eng_orb._detect_orb_5m(prof_nse, "NSE_EQ|ORB", bo, s_orb.prev_bar, s_orb), m.Side.CE)
        self.assertIsNone(eng_orb._detect_orb_5m(prof_nse, "NSE_EQ|ORB", dataclasses.replace(bo, ts=base + timedelta(hours=2, minutes=25)), s_orb.prev_bar, s_orb))
        m_sun, _, _ = eng_orb._detect_all_eligible_setups(prof_nse, "SUNPHARMA", bo, s_orb.prev_bar, s_orb, 1012.0, 1000.0, underlying_key="NSE_EQ|ORB")
        m_ici, _, dis_ici = eng_orb._detect_all_eligible_setups(prof_nse, "ICICIBANK", bo, s_orb.prev_bar, s_orb, 1012.0, 1000.0, underlying_key="NSE_EQ|ORB")
        self.assertTrue(any(st == "ORB_5M" for _, st in m_sun))
        self.assertFalse(any(st == "ORB_5M" for _, st in m_ici))
        self.assertEqual(dis_ici[1], "ORB_5M")

        # 3. NR_SQUEEZE_BO: tight 6-bar coil passes, wide box rejects
        md_sqz = MarketDataStore()
        s_sqz = md_sqz.ensure_series("NSE_EQ|SQZ", 5, 9, 21)
        t_sqz = datetime(2026, 12, 22, 10, 0, tzinfo=clock.IST)
        for i in range(6):
            s_sqz.ingest_closed_bar(m.Bar("NSE_EQ|SQZ", 5, t_sqz + timedelta(minutes=5 * i), 1000.0, 1005.0, 999.0, 1002.0, 1000.0))
        exp_bar = m.Bar("NSE_EQ|SQZ", 5, t_sqz + timedelta(minutes=30), 1002.0, 1015.0, 1002.0, 1014.0, 2200.0)
        s_sqz.ingest_closed_bar(exp_bar)
        sn_sqz = md_sqz.snapshot("NSE_EQ|SQZ", 5, closed=True)
        sn_sqz.atr14, sn_sqz.vwap, sn_sqz.vol_ratio, sn_sqz.ema_fast, sn_sqz.ema_slow = 10.0, 1001.0, 1.6, 1005.0, 1000.0
        self.assertEqual(StrategyEngine(md_sqz, FakeResolver([]), RiskManager(), reports_dir=self.reports_dir)._detect_nr_squeeze_bo(prof_nse, "NSE_EQ|SQZ", exp_bar, sn_sqz), m.Side.CE)

        # 4. US_RANGE_BO (winter 17:30 IST passes, 17:15 & 21:00 reject)
        md_us = MarketDataStore()
        s_us = md_us.ensure_series("MCX_FO|CRUDE_US", 5, 9, 21)
        t_us = datetime(2026, 12, 22, 16, 0, tzinfo=clock.IST)
        for i in range(18):
            s_us.ingest_closed_bar(m.Bar("MCX_FO|CRUDE_US", 5, t_us + timedelta(minutes=5 * i), 6000.0, 6025.0, 5995.0, 6010.0, 1000.0))
        bo_us = m.Bar("MCX_FO|CRUDE_US", 5, datetime(2026, 12, 22, 17, 30, tzinfo=clock.IST), 6010.0, 6042.0, 6008.0, 6040.0, 2000.0)
        s_us.ingest_closed_bar(bo_us)
        sn_us = md_us.snapshot("MCX_FO|CRUDE_US", 5, closed=True)
        sn_us.atr14, sn_us.vwap, sn_us.vol_ratio = 15.0, 6012.0, 1.8
        eng_us = StrategyEngine(md_us, FakeResolver([]), RiskManager(), reports_dir=self.reports_dir)
        self.assertEqual(eng_us._detect_us_range_bo(cfg.PROFILES["CRUDEOIL"], "MCX_FO|CRUDE_US", bo_us, sn_us.prev_bar, sn_us), m.Side.CE)
        self.assertIsNone(eng_us._detect_us_range_bo(cfg.PROFILES["CRUDEOIL"], "MCX_FO|CRUDE_US", dataclasses.replace(bo_us, ts=datetime(2026, 12, 22, 17, 15, tzinfo=clock.IST)), sn_us.prev_bar, sn_us))
        self.assertIsNone(eng_us._detect_us_range_bo(cfg.PROFILES["CRUDEOIL"], "MCX_FO|CRUDE_US", dataclasses.replace(bo_us, ts=datetime(2026, 12, 22, 21, 0, tzinfo=clock.IST)), sn_us.prev_bar, sn_us))

        # 5. SWEEP_VWAP_TRAP (long lower wick passes, small wick rejects)
        md_ng = MarketDataStore()
        s_ng = md_ng.ensure_series("MCX_FO|NG_SWEEP", 5, 9, 21)
        t_ng = datetime(2026, 12, 22, 18, 0, tzinfo=clock.IST)
        for i in range(12):
            s_ng.ingest_closed_bar(m.Bar("MCX_FO|NG_SWEEP", 5, t_ng + timedelta(minutes=5 * i), 300.0, 304.0, 298.0, 301.0, 1000.0))
        trap = m.Bar("MCX_FO|NG_SWEEP", 5, t_ng + timedelta(minutes=60), 299.5, 301.0, 294.0, 300.5, 1800.0)
        s_ng.ingest_closed_bar(trap)
        sn_ng = md_ng.snapshot("MCX_FO|NG_SWEEP", 5, closed=True)
        sn_ng.atr14, sn_ng.vwap, sn_ng.vol_ratio, sn_ng.er_13, sn_ng.adx14 = 3.0, 301.5, 1.6, 0.30, 16.0
        eng_ng = StrategyEngine(md_ng, FakeResolver([]), RiskManager(), reports_dir=self.reports_dir)
        self.assertEqual(eng_ng._detect_sweep_vwap_trap(cfg.PROFILES["NATGASMINI"], "MCX_FO|NG_SWEEP", trap, sn_ng), m.Side.CE)
        self.assertIsNone(eng_ng._detect_sweep_vwap_trap(cfg.PROFILES["NATGASMINI"], "MCX_FO|NG_SWEEP", m.Bar("MCX_FO|NG_SWEEP", 5, t_ng + timedelta(minutes=65), 296.5, 301.0, 296.0, 300.5, 1800.0), sn_ng))

    def test_sweep_vwap_trap_passes_full_evaluate_bar_close(self) -> None:
        """Hammer SWEEP_VWAP_TRAP (body_ratio < 0.25, close <= prev_close) must pass full evaluate_bar_close."""
        md = MarketDataStore()
        u_key, opt_key = "MCX_FO|NG_FUT", "MCX_FO|NG_300CE"
        ser = md.ensure_series(u_key, 5, 9, 21)
        t0 = datetime(2026, 12, 22, 16, 0, tzinfo=clock.IST)
        for i in range(26):
            base = 306.0 - 0.25 * i
            ser.ingest_closed_bar(
                m.Bar(u_key, 5, t0 + timedelta(minutes=5 * i), base, base + 1.5, base - 1.0, base - 0.2, 1000.0)
            )
        # 1h swing low is ~298.75; hammer sweeps to 293.0 and snaps back to 299.5 (body_ratio=0.125 < 0.25, close <= prev_close)
        trap_bar = m.Bar(u_key, 5, t0 + timedelta(minutes=5 * 26), 298.5, 300.0, 293.0, 299.5, 2200.0)
        ser.ingest_closed_bar(trap_bar)
        now = trap_bar.ts + timedelta(minutes=5, seconds=2)
        md.on_tick(mk_quote(u_key, 299.5, 299.4, 299.6, now, session_high=308.0, session_low=293.0))
        c = mk_contract("NATGASMINI", opt_key, strike=300.0, lot_size=250)
        md.on_tick(mk_quote(opt_key, 14.5, 14.4, 14.6, now - timedelta(minutes=5), bid_qty=500, ask_qty=500, delta=0.50))
        md.on_tick(mk_quote(opt_key, 15.0, 14.9, 15.1, now, bid_qty=500, ask_qty=500, delta=0.52, iv=42.0))

        rm = RiskManager()
        rm.reset_for_day(now.date())
        eng = StrategyEngine(md, FakeResolver([c]), rm, reports_dir=self.reports_dir)
        dec, sig, verd = eng.evaluate_bar_close("NATGASMINI", "NATGASMINI", u_key, trap_bar, now, True, now, {}, defer_commit=True)
        self.assertIsNotNone(sig, f"Expected SWEEP_VWAP_TRAP signal, got {dec}")
        self.assertEqual(sig.setup_reason, "SWEEP_VWAP_TRAP")
        self.assertTrue(verd.approved)


if __name__ == "__main__":
    unittest.main()
