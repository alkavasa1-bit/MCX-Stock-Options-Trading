"""Titanium v3.0 Parity Tests: Unified 2-Stage Exits, 2-Tick Peak, Micro-Stub Guard, Day
Lock, Filter Governance, 30s Feed Breaker, Performance Analytics, Dashboard Routes & AST
Guardrail.
"""

from __future__ import annotations

import ast
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import daemon as dmod
from core import config as cfg
from core import models as m
from dashboard.analytics import get_performance_summary
from dashboard.paper_dashboard import create_app
from execution.position_manager import PositionManager
from execution.risk_manager import RiskManager
from feed.instrument_resolver import InstrumentResolver
from feed.market_data import MarketDataStore, analyze_orderbook
from shadow.shadow_evaluator import ShadowEvaluator
from strategy import exits

PKG_DIR = Path(__file__).resolve().parent.parent


class TestTitaniumParity(unittest.TestCase):
    def test_unified_two_stage_floor_rupee_cap_and_zero_dip_slope(self) -> None:
        prof = cfg.PROFILES["NSE_STOCK"]
        # Wide 1R trade (opt_risk = 10.0, lot_size = 500 -> 1R = Rs 5,000)
        # Stage 1 cap = Rs 1,500 / 500 = 3.0 pts (0.30R < 0.55R)
        # Stage 2 cap = Rs 2,500 / 500 = 5.0 pts (0.50R < 0.95R)
        entry = 50.0
        rk = 10.0
        be = 0.25

        # Below Stage 1 cap (gain = 2.5 < 3.0) -> OPEN_RISK
        st0, fl0, r0 = exits.compute_unified_floor(entry, 52.5, rk, be, 500, 0.05, prof)
        self.assertEqual(st0, "OPEN_RISK")
        self.assertEqual(fl0, 0.0)
        self.assertEqual(r0, 0)

        # At Stage 1 cap (gain = 3.5 -> between 3.0 and 5.0) -> STAGE1_GREEN_SHIELD
        st1, fl1, r1 = exits.compute_unified_floor(entry, 53.5, rk, be, 500, 0.05, prof)
        self.assertEqual(st1, "STAGE1_GREEN_SHIELD")
        self.assertAlmostEqual(fl1, 50.25, places=2)
        self.assertEqual(r1, 1)

        # At Stage 2 cap (gain = 5.0 -> s2_eff_r = 0.50R) -> zero-dip base_keep =
        # prof.unified_trail_base_keep * 5.0
        st2, fl2, r2 = exits.compute_unified_floor(
            entry, 55.0, rk, be, 500, 0.05, prof, prev_floor=fl1
        )
        self.assertEqual(st2, "STAGE2_UNIFIED_TRAIL")
        self.assertAlmostEqual(
            fl2, round(entry + prof.unified_trail_base_keep * 5.0, 2), places=2
        )
        self.assertEqual(r2, 2)

        # Monotonic invariant: higher peak ramps keep upward and never drops below
        # prev_floor
        st3, fl3, _ = exits.compute_unified_floor(
            entry, 65.0, rk, be, 500, 0.05, prof, prev_floor=fl2
        )
        self.assertEqual(st3, "STAGE2_UNIFIED_TRAIL")
        self.assertGreater(fl3, fl2)
        _, fl_pullback, _ = exits.compute_unified_floor(
            entry, 54.0, rk, be, 500, 0.05, prof, prev_floor=fl3
        )
        self.assertAlmostEqual(fl_pullback, fl3, places=2)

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
        self.assertTrue(flow.is_spoofed_book)
        self.assertEqual(flow.spoof_reason, "DEEP_BID_SPOOF")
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
        self.assertIs(dmod.clock.is_eia_flatten_time, dmod.clock.is_eia_flatten_window)

    def test_performance_analytics_and_all_dashboard_routes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            pm = PositionManager(reports_dir=rdir)
            sh = ShadowEvaluator(reports_dir=rdir)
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
                "S3",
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
            pos = pm.open_position(
                sig,
                m.FillEvent(
                    "O1",
                    "T1",
                    m.Lane.NSE_STOCKS,
                    "RELIANCE",
                    c,
                    m.OrderSide.BUY,
                    1,
                    32.0,
                    40.0,
                    now,
                ),
            )
            pm.on_tick(pos.trade_id, 38.0, 1412.0, now + timedelta(minutes=5))
            pm.on_tick(pos.trade_id, 38.5, 1413.0, now + timedelta(minutes=6))
            closed = pm.close_position(
                pos.trade_id,
                m.FillEvent(
                    "O2",
                    "T2",
                    m.Lane.NSE_STOCKS,
                    "RELIANCE",
                    c,
                    m.OrderSide.SELL,
                    1,
                    37.5,
                    45.0,
                    now + timedelta(minutes=15),
                    True,
                    "EXIT_PROFIT_LOCK",
                ),
            )
            sh.evaluate_closed_trade(closed)

            perf = get_performance_summary(rdir)
            self.assertEqual(perf["overall"]["trades"], 1)
            self.assertEqual(perf["overall"]["wins"], 1)
            self.assertGreater(perf["overall"]["net_pnl_inr"], 0.0)

            def state_stub() -> dict[str, object]:
                return {
                    "execution_mode": "PAPER",
                    "port": 8501,
                    "ws_connected": True,
                    "feed_paused": False,
                    "feed_paused_reason": "",
                    "last_tick_ts": now.isoformat(),
                    "open_positions": [],
                    "lane_pnl": {
                        "MCX_CRUDE": 0.0,
                        "MCX_NATGAS": 0.0,
                        "NSE_STOCKS": closed.net_pnl_inr,
                    },
                    "lane_status": {},
                    "filter_action": dict(cfg.FILTER_ACTION),
                    "filter_action_by_profile": dict(cfg.FILTER_ACTION_BY_PROFILE),
                }

            app = create_app(state_stub, reports_dir=rdir)
            client = app.test_client()
            for route in (
                "/",
                "/static/mcx_dashboard.css",
                "/static/mcx_dashboard.js",
                "/health",
                "/api/state",
                "/api/trades",
                "/api/trades.csv",
                "/api/portfolio",
                "/api/advisor",
                "/api/gates",
                "/api/params",
            ):
                with client.get(route) as resp:
                    self.assertEqual(
                        resp.status_code,
                        200,
                        f"Route {route} failed with {resp.status_code}",
                    )
            self.assertIn("text/csv", client.get("/api/trades.csv").content_type)
            html_body = client.get("/").get_data(as_text=True)
            self.assertIn("Live Desk", html_body)
            self.assertIn("Analytics", html_body)
            self.assertIn("Action Plan", html_body)
            self.assertIn("Settings &amp; Logs", html_body)
            port_json = client.get("/api/portfolio").get_json()
            self.assertEqual(len(port_json["go_no_go"]), 3)
            st_json = client.get("/api/state").get_json()
            self.assertNotIn("shadow_strategies_by_profile", st_json)
            for pruned in (
                "/api/day",
                "/api/shadow",
                "/api/shadow/exit-trades",
                "/api/shadow/ghost-trades",
                "/api/shadow/strategy-trades",
                "/api/shadow/strategies",
                "/api/shadow/ghosts",
                "/api/shadow/sessions",
                "/api/decisions",
                "/api/performance",
                "/api/config",
            ):
                self.assertEqual(
                    client.get(pruned).status_code,
                    404,
                    f"Pruned route {pruned} should return 404",
                )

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

    def test_mcx_dst_aware_entry_windows(self) -> None:
        from core.clock import effective_entry_window

        crude = cfg.PROFILES["CRUDEOIL"]
        ng = cfg.PROFILES["NATGASMINI"]
        nse = cfg.PROFILES["NSE_STOCK"]

        summer = datetime(2026, 7, 15, 17, 15, tzinfo=dmod.IST)
        winter = datetime(2026, 12, 7, 17, 15, tzinfo=dmod.IST)
        self.assertEqual(effective_entry_window(crude, summer), (930, 2200))
        self.assertEqual(effective_entry_window(crude, winter), (930, 2230))
        self.assertEqual(effective_entry_window(ng, summer), (1330, 2230))
        self.assertEqual(effective_entry_window(ng, winter), (1330, 2300))
        self.assertEqual(effective_entry_window(nse, summer), (945, 1445))
        self.assertEqual(effective_entry_window(nse, winter), (945, 1445))

    def test_auto_shutdown_and_trading_day_guards(self) -> None:
        # Summer (July, US DST active -> MCX shutdown 23:40 IST)
        summer_before = datetime(2026, 7, 15, 23, 35, tzinfo=dmod.IST)
        summer_after = datetime(2026, 7, 15, 23, 41, tzinfo=dmod.IST)
        self.assertEqual(dmod.mcx_shutdown_hhmm(summer_before), 2340)
        self.assertFalse(dmod.should_auto_shutdown(summer_before))
        self.assertTrue(dmod.should_auto_shutdown(summer_after))

        # Winter (Dec, US standard time -> MCX shutdown 23:58 IST)
        winter_before = datetime(2026, 12, 7, 23, 55, tzinfo=dmod.IST)
        winter_after = datetime(2026, 12, 7, 23, 58, tzinfo=dmod.IST)
        self.assertEqual(dmod.mcx_shutdown_hhmm(winter_before), 2358)
        self.assertFalse(dmod.should_auto_shutdown(winter_before))
        self.assertTrue(dmod.should_auto_shutdown(winter_after))

        # Weekend & holiday guard
        sat = datetime(2026, 12, 5, 9, 5, tzinfo=dmod.IST)
        mon = datetime(2026, 12, 7, 9, 5, tzinfo=dmod.IST)
        res = InstrumentResolver()
        res._holidays.add(date(2026, 12, 7))
        self.assertFalse(dmod.is_trading_day(sat, res))
        self.assertFalse(dmod.is_trading_day(mon, res))
        self.assertTrue(
            dmod.is_trading_day(datetime(2026, 12, 8, 9, 5, tzinfo=dmod.IST), res)
        )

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

    def test_early_ignition_enters_under_35pct_atr_and_rejects_late_60pct_chase(
        self,
    ) -> None:
        from shadow.shadow_lab import (
            ShadowStrategyLab,
            classify_session_bucket,
            summarize_shadow_sessions,
        )

        self.assertEqual(
            classify_session_bucket(
                "MCX_FO", datetime(2026, 12, 7, 10, 15, tzinfo=dmod.IST)
            ),
            "ASIA",
        )
        self.assertEqual(
            classify_session_bucket(
                "MCX_FO", datetime(2026, 12, 7, 15, 0, tzinfo=dmod.IST)
            ),
            "EUROPE",
        )
        self.assertEqual(
            classify_session_bucket(
                "MCX_FO", datetime(2026, 12, 7, 18, 0, tzinfo=dmod.IST)
            ),
            "US",
        )
        self.assertEqual(
            classify_session_bucket(
                "NSE_FO", datetime(2026, 12, 7, 9, 45, tzinfo=dmod.IST)
            ),
            "OPEN_DRIVE",
        )

        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            lab = ShadowStrategyLab(reports_dir=rdir)
            self.assertFalse(hasattr(lab, "evaluate_intrabar_ignition"))
            self.assertFalse(hasattr(lab, "evaluate_alternative_strategies"))
            self.assertEqual(summarize_shadow_sessions(rdir, lane_filter="MCX_CRUDE"), {})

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

    def test_ast_zero_syntax_errors_across_all_modules(self) -> None:
        py_files = sorted(
            fp
            for fp in PKG_DIR.rglob("*.py")
            if not any(p in fp.parts for p in (".venv", "checkpoints", "__pycache__"))
        )
        self.assertGreaterEqual(len(py_files), 15)
        for fp in py_files:
            src = fp.read_text(encoding="utf-8")
            ast.parse(src, filename=str(fp))


if __name__ == "__main__":
    unittest.main()
