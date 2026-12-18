"""Comprehensive Audit Fix Regression Suite (zero network calls)."""

from __future__ import annotations

from datetime import date, datetime, timedelta
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

import daemon as dmod
from core import clock
from core import config as cfg
from core import models as m
from dashboard.paper_dashboard import create_app
from execution.position_manager import PositionManager
from execution.risk_manager import RiskManager
from feed.instrument_resolver import InstrumentResolver
from feed.market_data import MarketDataStore
from shadow.shadow_evaluator import ShadowEvaluator
from shadow.shadow_lab import ShadowStrategyLab
from strategy import exits
from strategy.strategy_engine import StrategyEngine


def _make_bars(
    symbol_key: str,
    tf_min: int,
    count: int,
    start_px: float = 100.0,
    step: float = 0.5,
    vol: float = 1000.0,
    start_ts: datetime | None = None,
) -> list[m.Bar]:
    t0 = start_ts or datetime(2026, 12, 10, 9, 15, tzinfo=clock.IST)
    bars: list[m.Bar] = []
    px = start_px
    for i in range(count):
        o = px
        c = px + step
        h = max(o, c) + abs(step) * 0.4 + 0.2
        lo = min(o, c) - abs(step) * 0.4 - 0.2
        bars.append(
            m.Bar(
                symbol_key, tf_min, t0 + timedelta(minutes=tf_min * i), o, h, lo, c, vol
            )
        )
        px = c
    return bars


class TestAuditFixes(unittest.TestCase):
    # -------------------------------------------------------------------------
    # 1. Unified mode stagnation tighten + no stage regression (RELIANCE bug)
    # -------------------------------------------------------------------------
    def test_unified_stagnation_tighten_and_no_stage_regression(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pm = PositionManager(reports_dir=Path(td))
            prof = cfg.PROFILES["NSE_STOCK"]
            c = m.Contract(
                "RELIANCE",
                "NSE_FO",
                "NSE_FO|REL_1310PE",
                "RELIANCE 1310 PE 29 DEC 26",
                m.Side.PE,
                1310.0,
                date(2026, 12, 29),
                500,
                0.05,
            )
            now = datetime(2026, 12, 10, 10, 0, tzinfo=clock.IST)
            sig = m.Signal(
                "S_REL",
                m.Lane.NSE_STOCKS,
                "NSE_STOCK",
                "RELIANCE",
                m.Side.PE,
                now,
                1310.0,
                4.0,
                "OFI_EARLY_IGNITION",
                c,
                23.25,
                -0.5,
                2.05,
                1316.0,
            )
            fill = m.FillEvent(
                "O_R",
                "T_R",
                m.Lane.NSE_STOCKS,
                "RELIANCE",
                c,
                m.OrderSide.BUY,
                2,
                23.25,
                50.0,
                now,
            )
            pos = pm.open_position(sig, fill)

            # Confirm Stage 2 peak at 25.80 (+1.244R) with 2 ticks
            self.assertIsNone(
                pm.on_tick(pos.trade_id, 25.80, 1304.0, now + timedelta(minutes=1))
            )
            self.assertIsNone(
                pm.on_tick(pos.trade_id, 25.80, 1304.0, now + timedelta(minutes=2))
            )
            self.assertEqual(pos.active_rung, 2)
            self.assertEqual(pos.exit_stage, "RUNG_2")
            sl_before = pos.current_opt_sl
            self.assertGreater(sl_before, pos.entry_fill)

            # Simulate stagnation for stagnation_tighten_bars (3) bars without new peak
            for _ in range(prof.stagnation_tighten_bars):
                pm.on_5m_bar_close(pos.trade_id, live_bid=25.20)

            # Stagnation tighten MUST have raised current_opt_sl
            self.assertGreater(pos.current_opt_sl, sl_before)
            self.assertEqual(pos.exit_stage, "RUNG_2")
            self.assertEqual(pos.active_rung, 2)

            # Verify compute_unified_floor never regresses stage/rung when prev_floor >
            # 0
            stage, floor, rung = exits.compute_unified_floor(
                entry_fill=23.25,
                # artificially below s1_pts while prev_floor is already locked
                confirmed_peak_bid=23.50,
                opt_risk_pts=2.05,
                be_buf_pts=0.25,
                lot_size=500,
                tick_size=0.05,
                profile=prof,
                prev_floor=pos.current_opt_sl,
            )
            self.assertEqual(floor, pos.current_opt_sl)
            self.assertEqual(stage, "STAGE2_UNIFIED_TRAIL")
            self.assertEqual(rung, 2)

    # -------------------------------------------------------------------------
    # 2. Pre-Rung-1 0.35R–0.75R stall dead zone closed (SBIN bug)
    # -------------------------------------------------------------------------
    def test_pre_rung1_stall_dead_zone_exits_at_breakeven_or_worse(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pm = PositionManager(reports_dir=Path(td))
            prof = cfg.PROFILES["NSE_STOCK"]
            c = m.Contract(
                "SBIN",
                "NSE_FO",
                "NSE_FO|SBIN_1140PE",
                "SBIN 1140 PE 29 DEC 26",
                m.Side.PE,
                1140.0,
                date(2026, 12, 29),
                750,
                0.05,
            )
            now = datetime(2026, 12, 10, 10, 26, tzinfo=clock.IST)
            sig = m.Signal(
                "S_SBIN",
                m.Lane.NSE_STOCKS,
                "NSE_STOCK",
                "SBIN",
                m.Side.PE,
                now,
                1140.0,
                3.0,
                "OFI_EARLY_IGNITION",
                c,
                23.30,
                -0.5,
                1.80,
                1144.5,
            )
            fill = m.FillEvent(
                "O_S",
                "T_S",
                m.Lane.NSE_STOCKS,
                "SBIN",
                c,
                m.OrderSide.BUY,
                1,
                23.30,
                50.0,
                now,
            )
            pos = pm.open_position(sig, fill)

            # Trade briefly reaches +0.3889R (above stall_min_mfe_r=0.35, below Stage
            # 1=0.75R)
            pm.on_tick(pos.trade_id, 24.00, 1138.0, now + timedelta(seconds=10))
            pm.on_tick(pos.trade_id, 24.00, 1138.0, now + timedelta(seconds=20))
            self.assertGreaterEqual(pos.mfe_r, prof.stall_min_mfe_r)
            self.assertEqual(pos.active_rung, 0)

            # With default stall_max_bars=0, EXIT_STALL_TIME is disabled
            self.assertEqual(prof.stall_max_bars, 0)
            for _ in range(10):
                self.assertIsNone(pm.on_5m_bar_close(pos.trade_id, live_bid=23.25))

            # When explicitly configured (>0), stall exit still fires at breakeven/worse
            from dataclasses import replace

            pos.bars_held = 0
            with patch.dict(
                cfg.PROFILES, {"NSE_STOCK": replace(prof, stall_max_bars=8)}
            ):
                rsn = None
                for _ in range(8):
                    rsn = pm.on_5m_bar_close(pos.trade_id, live_bid=23.25)
                self.assertEqual(rsn, "EXIT_STALL_TIME")

    # -------------------------------------------------------------------------
    # 3. OFI_EARLY_IGNITION purged in Phase 1 (closed-bar-only architecture)
    # -------------------------------------------------------------------------
    def test_ofi_early_ignition_purged_from_strategy_engine(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            md = MarketDataStore()
            res = InstrumentResolver(cache_dir=Path(td))
            rm = RiskManager()
            eng = StrategyEngine(md, res, rm, reports_dir=Path(td))
            self.assertFalse(hasattr(eng, "evaluate_intrabar_ignition"))

    # -------------------------------------------------------------------------
    # 4. RiskManager: consec_loss_limit on 3rd loss & multi-lot flat brokerage
    # -------------------------------------------------------------------------
    def test_risk_manager_consec_loss_3rd_pause_and_multilot_charges(self) -> None:
        rm = RiskManager()
        prof = cfg.PROFILES["NSE_STOCK"]  # consec_loss_limit = 2, cooldown = 15m
        c = m.Contract(
            "INFY",
            "NSE_FO",
            "NSE_FO|INFY_PE",
            "INFY1220PE",
            m.Side.PE,
            1220.0,
            date(2026, 12, 29),
            400,
            0.05,
        )
        t0 = datetime(2026, 12, 10, 10, 0, tzinfo=clock.IST)

        for idx in range(3):
            et = t0 + timedelta(minutes=20 * idx)
            ct = m.ClosedTrade(
                f"T_{idx}",
                m.Lane.NSE_STOCKS,
                "NSE_STOCK",
                "INFY",
                c.instrument_key,
                c.trading_symbol,
                m.Side.PE,
                400,
                2,
                et,
                et + timedelta(minutes=5),
                30.0,
                28.0,
                2.0,
                "EXIT_OPT_SL",
                -1600.0,
                120.0,
                -1720.0,
                -1.075,
                0.0,
                -1.0,
                1,
                0,
                "OPEN_RISK",
            )
            rm.record_closed_trade(ct, prof)

        # After 3rd consecutive loss (exit at t0 + 45m), lane must be paused until t0 +
        # 60m!
        self.assertEqual(
            rm._lane_pause_until.get(m.Lane.NSE_STOCKS.value),
            t0 + timedelta(minutes=60),
        )

        # Verify multi-lot est_charges_rs does NOT double-count flat ₹30 brokerage per
        # lot
        rm2 = RiskManager()
        sig = m.Signal(
            "S_INFY",
            m.Lane.NSE_STOCKS,
            "NSE_STOCK",
            "INFY",
            m.Side.PE,
            t0,
            1220.0,
            5.0,
            "PDHL",
            c,
            30.0,
            -0.5,
            2.0,
            1227.5,
        )
        v = rm2.evaluate(sig, prof, {}, 90.0, t0)
        self.assertTrue(v.approved)
        self.assertEqual(v.lots, 2)
        # Statutory charges for 800 units @ ₹30: ~₹60 flat brokerage + ~₹61 taxes =
        # ~₹121 (strictly < ₹150)
        self.assertLess(v.est_charges_rs, 150.0)

    # -------------------------------------------------------------------------
    # 5. Daemon: force_mark EOD flatten & underlying SL tick protection
    # -------------------------------------------------------------------------
    def test_daemon_force_mark_and_underlying_sl_tick(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            with patch.object(cfg, "REPORTS_DIR", rdir):
                desk = dmod.ExpansionDaemon(check_env_exists=False)
                now = datetime(2026, 12, 10, 10, 0, tzinfo=clock.IST)
                u_key = "NSE_EQ|RELIANCE_U"
                desk._symbol_to_ukey["RELIANCE"] = u_key
                c = m.Contract(
                    "RELIANCE",
                    "NSE_FO",
                    "NSE_FO|REL_CE",
                    "REL1310CE",
                    m.Side.CE,
                    1310.0,
                    date(2026, 12, 29),
                    500,
                    0.05,
                )
                q_in = m.Quote(
                    c.instrument_key,
                    now,
                    25.0,
                    24.95,
                    25.0,
                    bid_depth=(m.DepthLevel(24.95, 2000),),
                    ask_depth=(m.DepthLevel(25.0, 2000),),
                )
                desk.md.quotes[c.instrument_key] = q_in
                desk.md.quotes[u_key] = m.Quote(u_key, now, 1310.0, 1309.9, 1310.1)
                sig = m.Signal(
                    "S_U",
                    m.Lane.NSE_STOCKS,
                    "NSE_STOCK",
                    "RELIANCE",
                    m.Side.CE,
                    now,
                    1310.0,
                    4.0,
                    "PDHL",
                    c,
                    25.0,
                    0.5,
                    2.5,
                    1304.0,
                )
                fill = desk.execution.submit_paper_order(
                    sig.lane,
                    cfg.PROFILES["NSE_STOCK"],
                    "RELIANCE",
                    c,
                    m.OrderSide.BUY,
                    1,
                    q_in,
                    now,
                )
                pos = desk.positions.open_position(sig, fill)

                # Test force_mark=True closes even with stale quote (simulating
                # post-close EOD flatten)
                stale_t = now + timedelta(hours=6)
                desk._execute_exit(
                    pos.trade_id, "EXIT_EOD_TIME", stale_t, force_mark=True
                )
                self.assertNotIn(pos.trade_id, desk.positions.open_positions)
                self.assertEqual(
                    desk.positions.closed_trades[-1].exit_reason, "EXIT_EOD_TIME"
                )

    # -------------------------------------------------------------------------
    # 6. ShadowEvaluator stop-before-peak ordering & ShadowLab gap-tolerant ORB
    # -------------------------------------------------------------------------
    def test_shadow_evaluator_stop_before_peak_and_shadow_lab_orb_gaps(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            now = datetime(2026, 12, 10, 18, 0, tzinfo=clock.IST)
            # ClosedTrade with tick_trail: entry 100, risk 10, peak 112 (2 ticks -> V4
            # Stage 2 locks floor), then drop to 104
            ct = m.ClosedTrade(
                "T_EV",
                m.Lane.MCX_CRUDE,
                "CRUDEOIL",
                "CRUDEOIL",
                "MCX_FO|CRD_S",
                "CRD7600CE",
                m.Side.CE,
                100,
                1,
                now,
                now + timedelta(minutes=5),
                100.0,
                104.0,
                10.0,
                "EXIT_PROFIT_LOCK",
                400.0,
                90.0,
                310.0,
                0.31,
                1.2,
                0.0,
                1,
                2,
                "STAGE2_UNIFIED_TRAIL",
                tick_trail=(
                    ((now + timedelta(seconds=10)).isoformat(), 112.0, 7620.0),
                    ((now + timedelta(seconds=11)).isoformat(), 112.0, 7620.0),
                    ((now + timedelta(seconds=12)).isoformat(), 104.0, 7605.0),
                ),
            )
            ev = ShadowEvaluator(reports_dir=rdir)
            tight_spec: dict[str, object] = {
                "mode": "UNIFIED_2STAGE",
                "s1_r": 0.45,
                "s2_r": 0.85,
                "base_keep": 0.55,
                "max_keep": 0.78,
            }
            res = ev._replay_variant(ct, tight_spec)
            self.assertEqual(res["exit_reason"], "EXIT_PROFIT_LOCK")

            # Pillar A session-range tracking is physically purged from ShadowStrategyLab
            lab = ShadowStrategyLab(reports_dir=rdir)
            self.assertFalse(hasattr(lab, "_update_session_ranges"))
            self.assertFalse(hasattr(lab, "_nse_first15"))
            self.assertFalse(hasattr(lab, "_nse_orb30"))

    # -------------------------------------------------------------------------
    # 7. Dashboard /api/trades gracefully handles non-integer limit query param
    # -------------------------------------------------------------------------
    def test_dashboard_api_trades_non_integer_limit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app = create_app(
                lambda: {"execution_mode": "PAPER", "port": 8501}, reports_dir=Path(td)
            )
            client = app.test_client()
            resp = client.get("/api/trades?limit=notanumber")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.get_json(), [])

    # -------------------------------------------------------------------------
    # 8. ShadowLab on_5m_bar_close(shadow_id=...) prevents N-x bars_held inflation
    # -------------------------------------------------------------------------
    def test_shadow_5m_bar_close_no_nx_inflation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            lab = ShadowStrategyLab(reports_dir=rdir)
            c = m.Contract(
                symbol="CRUDEOIL",
                exchange="MCX",
                instrument_key="MCX_FO|99999",
                trading_symbol="CRUDEOIL 6000 CE",
                side=m.Side.CE,
                strike=6000.0,
                expiry=date(2026, 12, 18),
                lot_size=100,
                tick_size=0.05,
            )
            t0 = datetime(2026, 12, 10, 10, 0, tzinfo=clock.IST)
            q = m.Quote(
                instrument_key=c.instrument_key,
                ts=t0,
                ltp=200.0,
                bid=199.5,
                ask=200.5,
                bid_depth=(m.DepthLevel(199.5, 500),),
                ask_depth=(m.DepthLevel(200.5, 500),),
                delta=0.0,  # Zero delta must fall back to 0.55
            )
            p1 = lab._spawn_shadow(
                "GHOST",
                "GHOST:LUNCH_CHOP",
                "CRUDEOIL",
                "CRUDEOIL",
                m.Side.CE,
                6000.0,
                25.0,
                c,
                q,
                t0,
            )
            p2 = lab._spawn_shadow(
                "GHOST",
                "GHOST:OVEREXTENDED",
                "CRUDEOIL",
                "CRUDEOIL",
                m.Side.CE,
                6000.0,
                25.0,
                c,
                q,
                t0,
            )
            if p1 is None or p2 is None:
                self.fail("expected shadow positions")
            # Verify zero-delta guard produced non-minimal risk (0.55 * 1.4 * 25 = 19.25
            # vs 4% floor 8.0)
            self.assertGreater(p1.opt_risk_pts, 10.0)

            t1 = t0 + timedelta(minutes=5)
            # Call on_5m_bar_close once per shadow_id (as
            # daemon._evaluate_5m_clock_guards does)
            for sid in list(lab.open_shadows.keys()):
                lab.on_5m_bar_close(c.instrument_key, 202.0, t1, shadow_id=sid)
            self.assertEqual(p1.bars_held, 1)
            self.assertEqual(p2.bars_held, 1)

    # -------------------------------------------------------------------------
    # 9. compute_equity_and_drawdown includes per-trade net_pnl_inr
    # -------------------------------------------------------------------------
    def test_equity_curve_includes_net_pnl_inr(self) -> None:
        from dashboard.analytics import compute_equity_and_drawdown

        pts = compute_equity_and_drawdown(
            [
                {
                    "trade_id": "T1",
                    "exit_ts": "2026-12-10T10:15:00+05:30",
                    "symbol": "CRUDEOIL",
                    "lane": "MCX_CRUDE",
                    "gross_pnl_inr": 1200.0,
                    "net_pnl_inr": 1120.5,
                    "net_r": 0.9,
                    "mfe_r": 1.2,
                },
            ]
        )
        self.assertEqual(len(pts), 1)
        self.assertEqual(pts[0]["net_pnl_inr"], 1120.5)

    # -------------------------------------------------------------------------
    # 10. Dashboard /api/state advisor_sync_key tracks shadow_entries & ghosts
    #     and /api/advisor filters perf + pillar_c by lane
    # -------------------------------------------------------------------------
    def test_dashboard_advisor_sync_and_lane_filter(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            (rdir / "trades.jsonl").write_text(
                json.dumps(
                    {
                        "trade_id": "T1",
                        "checkpoint": cfg.STRATEGY_CHECKPOINT,
                        "lane": "MCX_CRUDE",
                        "symbol": "CRUDEOIL",
                        "net_pnl_inr": 1000.0,
                        "gross_pnl_inr": 1050.0,
                        "charges_inr": 50.0,
                        "net_r": 1.0,
                        "mfe_r": 1.2,
                        "mae_r": -0.2,
                        "exit_ts": "2026-12-16T11:00:00+05:30",
                    }
                )
                + "\n"
                + json.dumps(
                    {
                        "trade_id": "T2",
                        "checkpoint": cfg.STRATEGY_CHECKPOINT,
                        "lane": "NSE_STOCKS",
                        "symbol": "INFY",
                        "net_pnl_inr": -500.0,
                        "gross_pnl_inr": -450.0,
                        "charges_inr": 50.0,
                        "net_r": -0.5,
                        "mfe_r": 0.2,
                        "mae_r": -0.5,
                        "exit_ts": "2026-12-16T11:05:00+05:30",
                    }
                )
                + "\n"
                + json.dumps(
                    {
                        "trade_id": "T_OLD",
                        "checkpoint": "cp_legacy_old",
                        "lane": "MCX_CRUDE",
                        "symbol": "CRUDEOIL",
                        "net_pnl_inr": -9000.0,
                        "gross_pnl_inr": -8950.0,
                        "charges_inr": 50.0,
                        "net_r": -2.0,
                        "mfe_r": 0.1,
                        "mae_r": -2.0,
                        "exit_ts": "2026-12-10T11:00:00+05:30",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            (rdir / "shadow_trades.jsonl").write_text(
                json.dumps(
                    {
                        "trade_id": "T1",
                        "lane": "MCX_CRUDE",
                        "exit_time": "2026-12-16T11:00:00+05:30",
                        "variants": {
                            "V0_BASELINE": {
                                "exit_reason": "EXIT_OPT_SL",
                                "net_pnl_inr": 1000.0,
                            },
                            "V5_NO_TRAIL_EOD": {
                                "exit_reason": "EXIT_EOD",
                                "net_pnl_inr": 9999.0,
                            },
                        },
                    }
                )
                + "\n"
                + json.dumps(
                    {
                        "trade_id": "T2",
                        "lane": "NSE_STOCKS",
                        "exit_time": "2026-12-16T11:05:00+05:30",
                        "variants": {
                            "V0_BASELINE": {
                                "exit_reason": "EXIT_OPT_SL",
                                "net_pnl_inr": -500.0,
                            }
                        },
                    }
                )
                + "\n"
                + json.dumps(
                    {
                        "trade_id": "T_OLD",
                        "lane": "MCX_CRUDE",
                        "exit_time": "2026-12-10T11:00:00+05:30",
                        "variants": {
                            "V0_BASELINE": {
                                "exit_reason": "EXIT_OPT_SL",
                                "net_pnl_inr": -9000.0,
                            },
                            "V5_NO_TRAIL_EOD": {
                                "exit_reason": "EXIT_EOD",
                                "net_pnl_inr": 50000.0,
                            },
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            (rdir / "shadow_entries.jsonl").write_text("{}\n", encoding="utf-8")
            (rdir / "shadow_ghosts.jsonl").write_text("{}\n", encoding="utf-8")

            app = create_app(
                lambda: {"execution_mode": "PAPER", "port": 8501}, reports_dir=rdir
            )
            client = app.test_client()

            st = client.get("/api/state").get_json()
            parts = st["advisor_sync_key"].split("|")
            self.assertEqual(len(parts), 6)
            self.assertTrue(all(not p.startswith("0:") for p in parts[:4]))
            self.assertFalse(parts[5].startswith("0:"))

            # Default scope=CURRENT must exclude T_OLD and purged V5_NO_TRAIL_EOD
            adv = client.get("/api/advisor?lane=MCX_CRUDE").get_json()
            self.assertEqual(adv["evaluation_scope"], "CURRENT")
            self.assertEqual(adv["evaluated_trades_count"], 1)
            self.assertEqual(adv["pillar_c"]["V0_BASELINE"]["count"], 1)
            self.assertEqual(adv["pillar_c"]["V0_BASELINE"]["total"], 1000.0)
            self.assertNotIn("V5_NO_TRAIL_EOD", adv["pillar_c"])

            # scope=FROM_DATE filters by date_from
            adv_dt = client.get(
                "/api/advisor?lane=MCX_CRUDE&scope=FROM_DATE&date_from=2026-12-15"
            ).get_json()
            self.assertEqual(adv_dt["evaluation_scope"], "FROM_DATE")
            self.assertEqual(adv_dt["evaluated_trades_count"], 1)

            # scope=ALL includes legacy trades but still excludes purged variants
            adv_all = client.get("/api/advisor?lane=MCX_CRUDE&scope=ALL").get_json()
            self.assertEqual(adv_all["evaluation_scope"], "ALL")
            self.assertEqual(adv_all["evaluated_trades_count"], 2)
            self.assertNotIn("V5_NO_TRAIL_EOD", adv_all["pillar_c"])

            # /api/params exposes active Classic 3-Rung fields and omits purged scalars
            params = client.get("/api/params").get_json()
            self.assertNotIn("SHADOW_STRATEGY_LAB_ENABLED", params["scalars"])
            self.assertNotIn("SHADOW_MCX_FULL_DAY_ENABLED", params["scalars"])
            self.assertIn("rung1_arm_r", params["profiles"]["CRUDEOIL"])
            self.assertNotIn("unified_stage1_trigger_r", params["profiles"]["CRUDEOIL"])

    # -------------------------------------------------------------------------
    # 11. Open orders and open shadows loaders return enriched live metrics
    # -------------------------------------------------------------------------
    def test_dashboard_open_orders_and_shadows_enrichment(self) -> None:
        from dashboard.paper_dashboard import (
            _load_open_shadows_from_file,
            _read_latest_orders,
        )

        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            (rdir / "open_positions.json").write_text(
                json.dumps(
                    {
                        "T_OPEN": {
                            "trade_id": "T_OPEN",
                            "lane": "MCX_CRUDE",
                            "profile_key": "CRUDEOIL",
                            "symbol": "CRUDEOIL",
                            "setup_reason": "OFI_EARLY_IGNITION",
                            "lots": 1,
                            "entry_ts": "2026-12-10T12:00:00+05:30",
                            "entry_fill": 100.0,
                            "opt_risk_pts": 10.0,
                            "initial_opt_sl": 90.0,
                            "current_opt_sl": 95.0,
                            "peak_bid": 112.0,
                            "last_live_bid": 110.0,
                            "entry_charges_inr": 42.5,
                            "exit_stage": "RUNG1_LOCKED",
                            "contract": {
                                "symbol": "CRUDEOIL",
                                "exchange": "MCX",
                                "instrument_key": "MCX_FO|1",
                                "trading_symbol": "CRUDEOIL 6000 CE",
                                "side": "CE",
                                "strike": 6000,
                                "lot_size": 100,
                                "tick_size": 0.1,
                            },
                        }
                    }
                ),
                encoding="utf-8",
            )
            (rdir / "open_shadows.json").write_text(
                json.dumps(
                    {
                        "positions": [
                            {
                                "shadow_id": "SHD_1",
                                "category": "GHOST",
                                "tag": "GHOST:LUNCH_CHOP",
                                "lane": "MCX_CRUDE",
                                "session_bucket": "MIDDAY",
                                "symbol": "CRUDEOIL",
                                "entry_ts": "2026-12-10T12:00:00+05:30",
                                "entry_fill": 100.0,
                                "opt_risk_pts": 10.0,
                                "current_opt_sl": 90.0,
                                "peak_bid": 108.0,
                                "last_live_bid": 106.0,
                                "mfe_r": 0.8,
                                "mae_r": -0.2,
                                "bars_held": 3,
                                "exit_stage": "OPEN_RISK",
                                "detail": "Lunch filter",
                                "contract": {
                                    "trading_symbol": "CRUDEOIL 6000 CE",
                                    "side": "CE",
                                    "lot_size": 100,
                                },
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            orders = _read_latest_orders(rdir)
            self.assertEqual(len(orders), 1)
            self.assertEqual(orders[0]["charges_inr"], 42.5)
            self.assertEqual(orders[0]["gross_pnl_inr"], 1000.0)
            self.assertEqual(orders[0]["net_pnl_inr"], 957.5)
            self.assertEqual(orders[0]["net_r"], 0.96)
            self.assertEqual(orders[0]["current_opt_sl"], 95.0)
            self.assertEqual(orders[0]["exit_stage"], "RUNG1_LOCKED")

            shadows = _load_open_shadows_from_file(rdir)
            self.assertEqual(len(shadows), 1)
            self.assertEqual(shadows[0]["live_bid"], 106.0)
            self.assertEqual(shadows[0]["unrealized_inr"], 600.0)
            self.assertEqual(shadows[0]["unrealized_r"], 0.6)
            self.assertEqual(shadows[0]["bars_held"], 3)
            self.assertEqual(shadows[0]["mae_r"], -0.2)

    # -------------------------------------------------------------------------
    # 12. Post-exit ShadowEvaluator live continuation, persistence & EOD flatten
    # -------------------------------------------------------------------------
    def test_shadow_evaluator_post_exit_live_tracking_and_persistence(self) -> None:
        from dashboard.paper_dashboard import _summarize_shadow

        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            t0 = datetime(2026, 12, 10, 18, 0, tzinfo=clock.IST)
            # Entry 100, risk 10, base exits at 108 (+0.8R profit lock) while
            # V3_FIXED_20R (target 120) and V5_NO_TRAIL_EOD stay open
            ct = m.ClosedTrade(
                "T_POST",
                m.Lane.MCX_CRUDE,
                "CRUDEOIL",
                "CRUDEOIL",
                "MCX_FO|CRD_POST",
                "CRUDEOIL 7650 PE",
                m.Side.PE,
                100,
                1,
                t0,
                t0 + timedelta(minutes=10),
                100.0,
                108.0,
                10.0,
                "EXIT_PROFIT_LOCK",
                800.0,
                90.0,
                710.0,
                0.71,
                1.2,
                -0.2,
                2,
                2,
                "STAGE2_UNIFIED_TRAIL",
                tick_trail=(
                    ((t0 + timedelta(minutes=2)).isoformat(), 112.0, 7620.0),
                    ((t0 + timedelta(minutes=3)).isoformat(), 112.0, 7620.0),
                    ((t0 + timedelta(minutes=10)).isoformat(), 108.0, 7630.0),
                ),
            )
            test_variants = {
                "V0_BASELINE": {"mode": "BASELINE"},
                "V3_FIXED_20R": {"mode": "FIXED_TARGET", "target_r": 2.0},
                "V5_NO_TRAIL_EOD": {"mode": "NO_TRAIL_EOD"},
            }
            with patch.dict(cfg.SHADOW_VARIANTS, test_variants, clear=True):
                ev = ShadowEvaluator(reports_dir=rdir)
                out = ev.evaluate_closed_trade(ct, track_open=True)
                variants_out = out["variants"]
                if not isinstance(variants_out, dict):
                    self.fail("expected variants dict")
                self.assertEqual(
                    variants_out["V3_FIXED_20R"]["exit_reason"], "TRACKING_POST_EXIT"
                )
                self.assertEqual(
                    variants_out["V5_NO_TRAIL_EOD"]["exit_reason"], "TRACKING_POST_EXIT"
                )
                self.assertIn(("T_POST", "V3_FIXED_20R"), ev.pending_variants)
                self.assertIn(("T_POST", "V5_NO_TRAIL_EOD"), ev.pending_variants)
                self.assertIn("MCX_FO|CRD_POST", ev.active_contract_keys())

                # Dashboard summary must report tracking count separately from paired
                # count & censored
                rows_now = [
                    json.loads(line)
                    for line in (rdir / "shadow_trades.jsonl")
                    .read_text(encoding="utf-8")
                    .splitlines()
                    if line.strip()
                ]
                self.assertEqual(len(rows_now), 1)
                summ = _summarize_shadow(rdir / "shadow_trades.jsonl")
                self.assertEqual(summ["V3_FIXED_20R"]["count"], 0)
                self.assertEqual(summ["V3_FIXED_20R"]["tracking"], 1)

                # Live tick reaches 120.5 (+2.05R) -> V3_FIXED_20R hits
                # EXIT_FIXED_TARGET, V5 stays open
                ev.on_tick("MCX_FO|CRD_POST", 120.5, t0 + timedelta(minutes=15))
                self.assertNotIn(("T_POST", "V3_FIXED_20R"), ev.pending_variants)
                self.assertIn(("T_POST", "V5_NO_TRAIL_EOD"), ev.pending_variants)

                # Verify shadow_trades.jsonl updated in place (still 1 row, zero
                # duplicates)
                rows_after = [
                    json.loads(line)
                    for line in (rdir / "shadow_trades.jsonl")
                    .read_text(encoding="utf-8")
                    .splitlines()
                    if line.strip()
                ]
                self.assertEqual(len(rows_after), 1)
                self.assertEqual(
                    rows_after[0]["variants"]["V3_FIXED_20R"]["exit_reason"],
                    "EXIT_FIXED_TARGET",
                )
                self.assertGreater(
                    rows_after[0]["variants"]["V3_FIXED_20R"]["net_pnl_inr"], 1500.0
                )
                self.assertEqual(
                    rows_after[0]["variants"]["V5_NO_TRAIL_EOD"]["exit_reason"],
                    "TRACKING_POST_EXIT",
                )

                # Persist state and restore into a brand new ShadowEvaluator (simulating
                # restart)
                ev.persist_state()
                ev2 = ShadowEvaluator(reports_dir=rdir)
                self.assertIn(("T_POST", "V5_NO_TRAIL_EOD"), ev2.pending_variants)
                self.assertNotIn(("T_POST", "V3_FIXED_20R"), ev2.pending_variants)

                # EOD flatten resolves remaining variant at current bid minus exit
                # slippage
                md = MarketDataStore()
                md.quotes["MCX_FO|CRD_POST"] = m.Quote(
                    "MCX_FO|CRD_POST", t0 + timedelta(hours=2), 115.0, 115.0, 115.5
                )
                closed_cnt = ev2.flatten_all(
                    "EXIT_EOD", md, t0 + timedelta(hours=2), force_mark=True
                )
                self.assertGreaterEqual(closed_cnt, 1)
                self.assertEqual(len(ev2.pending_variants), 0)

                rows_final = [
                    json.loads(line)
                    for line in (rdir / "shadow_trades.jsonl")
                    .read_text(encoding="utf-8")
                    .splitlines()
                    if line.strip()
                ]
                self.assertEqual(len(rows_final), 1)
                self.assertEqual(
                    rows_final[0]["variants"]["V5_NO_TRAIL_EOD"]["exit_reason"],
                    "EXIT_EOD",
                )
                expected_eod_px = round(
                    115.0 - cfg.PROFILES["CRUDEOIL"].exit_slip_ticks * 0.1, 4
                )
                self.assertAlmostEqual(
                    rows_final[0]["variants"]["V5_NO_TRAIL_EOD"]["exit_price"],
                    expected_eod_px,
                    places=2,
                )

    # -------------------------------------------------------------------------
    # 13. Observation Freeze hard-locks /api/params/apply & rollback (HTTP 423)
    #     while keeping /api/params/preview open read-only
    # -------------------------------------------------------------------------
    def test_observation_freeze_blocks_apply_and_rollback_allows_preview(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app = create_app(
                lambda: {"execution_mode": "PAPER", "port": 8501}, reports_dir=Path(td)
            )
            client = app.test_client()
            html = client.get("/").get_data(as_text=True)
            tok_m = re.search(
                r'<meta\s+name="mcx-csrf-token"\s+content="([^"]+)"', html
            )
            if tok_m is None:
                self.fail("missing csrf token")
            with patch.object(cfg, "CODE_FREEZE_UNTIL", "2099-12-31"):
                headers = {
                    "X-Titanium-Action": "params",
                    "X-Titanium-Token": tok_m.group(1),
                    "Origin": "http://localhost",
                }
                r_apply = client.post(
                    "/api/params/apply", json={"scalars": {}}, headers=headers
                )
                self.assertEqual(r_apply.status_code, 423)
                body_apply = r_apply.get_json()
                self.assertTrue(body_apply.get("frozen"))
                self.assertEqual(body_apply.get("freeze_until"), "2099-12-31")

                r_rb = client.post(
                    "/api/checkpoints/rollback", json={"id": "cp_test"}, headers=headers
                )
                self.assertEqual(r_rb.status_code, 423)
                body_rb = r_rb.get_json()
                self.assertTrue(body_rb.get("frozen"))

                r_prev = client.post(
                    "/api/params/preview", json={"scalars": {}}, headers=headers
                )
                self.assertEqual(r_prev.status_code, 200)
                self.assertIn("diff", r_prev.get_json())

                st_frozen = client.get("/api/state").get_json()
                self.assertEqual(st_frozen.get("code_freeze_until"), "2099-12-31")
                self.assertTrue(st_frozen.get("freeze_active"))

            with patch.object(cfg, "CODE_FREEZE_UNTIL", "2020-01-01"):
                st_open = client.get("/api/state").get_json()
                self.assertEqual(st_open.get("code_freeze_until"), "2020-01-01")
                self.assertFalse(st_open.get("freeze_active"))

    # -------------------------------------------------------------------------
    # 14. Decision Advisor & Exit Variant metadata emit field_key & proposed_value
    # -------------------------------------------------------------------------
    def test_decision_advisor_emits_field_key_and_proposed_value(self) -> None:
        from dashboard.analytics import compute_decision_advisor, describe_exit_variant

        tight_v4 = {
            "mode": "UNIFIED_2STAGE",
            "s1_r": 0.45,
            "s2_r": 0.85,
            "base_keep": 0.55,
            "max_keep": 0.78,
        }
        with patch.dict(
            cfg.SHADOW_VARIANTS, {"V4_UNIFIED_TIGHT": tight_v4}, clear=False
        ):
            v_meta = describe_exit_variant("V4_UNIFIED_TIGHT")
        editable_v = [
            ch
            for ch in v_meta["changes"]
            if ch["param"] in v_meta.get("target_fields", [])
        ]
        self.assertGreaterEqual(len(editable_v), 2)
        for ch in editable_v:
            self.assertIn("field_key", ch)
            self.assertIn("proposed_value", ch)

        perf = {
            "overall": {"expectancy_r": 0.0},
            "by_lane": {
                "NSE_STOCKS": {
                    "trades": 25,
                    "net_pnl_inr": -4500.0,
                    "profit_factor": 0.65,
                    "expectancy_r": -0.25,
                    "win_rate_pct": 33.3,
                }
            },
        }
        pillar_b = {
            "GHOST:LOW_EFFICIENCY": {
                "trades": 20,
                "net_pnl_inr": -6000.0,
                "win_rate_pct": 30.0,
                "avg_r": -0.35,
            }
        }
        with patch.dict(cfg.FILTER_ACTION, {"LOW_EFFICIENCY": "SHADOW"}, clear=False):
            cards = compute_decision_advisor(perf, {}, pillar_b, {})
        lane_card = next(
            (c for c in cards if c.get("scope") == "Lane Underperforming"), None
        )
        if lane_card is None:
            self.fail("expected lane underperforming card")
        for ch in lane_card["changes"]:
            self.assertIn("field_key", ch)
            self.assertIn("proposed_value", ch)

        flt_card = next((c for c in cards if c.get("scope") == "Entry Filter"), None)
        if flt_card is None:
            self.fail("expected entry filter card")
        self.assertEqual(flt_card["changes"][0]["field_key"], "LOW_EFFICIENCY")
        self.assertEqual(flt_card["changes"][0]["proposed_value"], "LIVE")


class TestUIAuthorityAudit(unittest.TestCase):
    """Deterministic regression tests for UI Authority Audit Stages 1-4 (Invariants
    U1-U4).
    """

    def test_stage1_fee_drag_pct_gross_winning_trades_ssot(self) -> None:
        from dashboard import analytics
        from execution.risk_manager import RiskManager

        rm = RiskManager()
        prof = cfg.PROFILES["CRUDEOIL"]
        now = clock.now_ist()
        t_win = m.ClosedTrade(
            trade_id="T1",
            lane=m.Lane.MCX_CRUDE,
            profile_key="CRUDEOIL",
            symbol="CRUDEOIL",
            contract_key="MCX_FO|CRD",
            trading_symbol="CRUDEOIL CE",
            side=m.Side.CE,
            lot_size=100,
            lots=1,
            entry_ts=now,
            exit_ts=now,
            entry_fill=100.0,
            exit_fill=120.0,
            initial_opt_risk_pts=10.0,
            exit_reason="EXIT_PROFIT_TARGET",
            gross_pnl_inr=2000.0,
            charges_inr=200.0,
            net_pnl_inr=1800.0,
            net_r=1.8,
            mfe_r=2.0,
            mae_r=0.0,
            bars_held=2,
            active_rung_reached=2,
        )
        rm.record_closed_trade(t_win, prof)
        st = rm.lane_status(m.Lane.MCX_CRUDE, prof, now=now)
        expected = analytics.compute_fee_drag_pct(200.0, 2000.0)
        self.assertEqual(expected, 10.0)
        self.assertEqual(st["fee_drag_pct"], expected)
        self.assertIn("max_dd_pct_of_cap", st)
        self.assertIn("max_dd_pct_of_equity", st)

    def test_stage1_dead_trade_near_no_silent_drop(self) -> None:
        from dashboard import paper_dashboard

        prof = cfg.PROFILES["CRUDEOIL"]
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            open_pos_data = {
                "T_DEAD": {
                    "trade_id": "T_DEAD",
                    "lane": "MCX_CRUDE",
                    "profile_key": "CRUDEOIL",
                    "symbol": "CRUDEOIL",
                    "lots": 1,
                    "entry_ts": "2026-12-16T10:00:00+05:30",
                    "entry_fill": 100.0,
                    "initial_opt_sl": 90.0,
                    "current_opt_sl": 90.0,
                    "opt_risk_pts": 10.0,
                    "peak_bid": 101.0,
                    "last_live_bid": 100.5,
                    "mfe_r": 0.1,
                    "mae_r": -0.2,
                    "bars_held": max(1, prof.dead_trade_max_bars - 1),
                    "active_rung": 0,
                    "exit_stage": "OPEN_RISK",
                    "entry_charges_inr": 45.0,
                    "contract": {
                        "instrument_key": "MCX_FO|TEST",
                        "trading_symbol": "CRUDEOIL_CE",
                        "exchange": "MCX_FO",
                        "side": "CE",
                        "strike": 6000.0,
                        "lot_size": 100,
                        "tick_size": 0.1,
                    },
                }
            }
            (rdir / "open_positions.json").write_text(
                json.dumps(open_pos_data), encoding="utf-8"
            )
            rows = paper_dashboard._load_open_positions_from_file(rdir)
            self.assertEqual(
                len(rows),
                1,
                "Open position near dead-trade threshold must not be silently dropped",
            )
            self.assertTrue(rows[0]["dead_trade_near"])
            self.assertIn("cur_locked_net_inr", rows[0])

    def test_stage1_trades_view_unified_net_giveback_and_dd_split(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            trade = {
                "trade_id": "T_GB_1",
                "lane": "MCX_CRUDE",
                "symbol": "CRUDEOIL",
                "trading_symbol": "CRUDE_CE",
                "setup_reason": "ORB_TREND",
                "exit_reason": "EXIT_TRAIL",
                "lots": 1,
                "lot_size": 100,
                "initial_opt_risk_pts": 10.0,
                "entry_ts": "2026-12-16T10:00:00+05:30",
                "exit_ts": "2026-12-16T10:25:00+05:30",
                "gross_pnl_inr": 1200.0,
                "charges_inr": 150.0,
                "net_pnl_inr": 1050.0,
                "net_r": 1.05,
                "mfe_r": 1.50,
                "mae_r": -0.10,
            }
            (rdir / "trades.jsonl").write_text(
                json.dumps(trade) + "\n", encoding="utf-8"
            )
            app = create_app(lambda: {}, reports_dir=rdir)
            client = app.test_client()
            self.assertEqual(client.get("/api/trades/view").status_code, 404)
            resp = client.get("/api/trades")
            self.assertEqual(resp.status_code, 200)
            rows = resp.get_json()
            row = rows[0]
            self.assertEqual(row["giveback_basis"], "NET_CONSISTENT")
            self.assertAlmostEqual(row["giveback_net_r"], 0.45, places=3)
            self.assertAlmostEqual(row["giveback_net_inr"], 450.0, places=2)
            port = client.get("/api/portfolio").get_json()
            self.assertIn("max_dd_pct_of_cap", port["performance"]["overall"])
            self.assertIn("max_dd_pct_of_equity", port["performance"]["overall"])

    def test_stage2_static_dead_surface_pruned(self) -> None:
        root = Path(__file__).resolve().parent.parent
        js = (root / "dashboard/static/mcx_dashboard.js").read_text(encoding="utf-8")
        html = (root / "dashboard/templates/mcx_dashboard.html").read_text(
            encoding="utf-8"
        )
        for forbidden in (
            "#tradeVersionPills",
            "#actionLanePills",
            "transitionSyncTimer",
            "availableVersionsCache",
            "cachedBreakdowns",
            "const escHtml =",
            "er_13 || 0) >= 0.25",
        ):
            self.assertNotIn(
                forbidden, js, f"Dead/stale JS token still present: {forbidden}"
            )
        for dead_id in (
            'id="filterAlertDot"',
            'id="filterAlertCta"',
            'id="ledgerPeriodNav"',
            'id="instrumentCardsSection"',
        ):
            self.assertNotIn(dead_id, html, f"Unused HTML ID still present: {dead_id}")

    def test_stage4_freeze_graduate_and_mutation_lockouts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            open_state = {
                "open_positions": [{"trade_id": "LIVE_1", "symbol": "CRUDEOIL"}]
            }
            app = create_app(lambda: open_state, reports_dir=rdir)
            client = app.test_client()
            html = client.get("/").get_data(as_text=True)
            m_tok = re.search(
                r'<meta\s+name="mcx-csrf-token"\s+content="([^"]+)"', html
            )
            if m_tok is None:
                self.fail("missing csrf token")
            headers = {
                "X-Titanium-Token": m_tok.group(1),
                "X-Titanium-Action": "params",
                "Origin": "http://localhost",
            }

            with patch.object(cfg, "CODE_FREEZE_UNTIL", "2099-12-31"):
                r_grad = client.post(
                    "/api/experiments/graduate",
                    json={"experiment_id": "EXP1"},
                    headers=headers,
                )
                self.assertEqual(r_grad.status_code, 423)

            with patch.object(cfg, "CODE_FREEZE_UNTIL", ""):
                r_open = client.post(
                    "/api/params/apply", json={"scalars": {}}, headers=headers
                )
                self.assertEqual(r_open.status_code, 409)
                self.assertEqual(r_open.get_json().get("code"), "OPEN_POSITIONS_LOCK")

            app2 = create_app(lambda: {"open_positions": []}, reports_dir=rdir)
            c2 = app2.test_client()
            m_tok2 = re.search(
                r'<meta\s+name="mcx-csrf-token"\s+content="([^"]+)"',
                c2.get("/").get_data(as_text=True),
            )
            if m_tok2 is None:
                self.fail("missing csrf token")
            h2 = {
                "X-Titanium-Token": m_tok2.group(1),
                "X-Titanium-Action": "params",
                "Origin": "http://localhost",
            }
            with patch.object(cfg, "CODE_FREEZE_UNTIL", ""):
                first_key = next(iter(cfg.FILTER_ACTION.keys()))
                cur_mode = str(cfg.FILTER_ACTION[first_key]).upper()
                alt_mode = "SHADOW" if cur_mode == "LIVE" else "LIVE"
                r_prev = c2.post(
                    "/api/params/preview",
                    json={"filter_action": {first_key: alt_mode}},
                    headers=h2,
                )
                self.assertEqual(r_prev.status_code, 200)
                self.assertTrue(r_prev.get_json().get("has_changes"))
                self.assertTrue(r_prev.get_json().get("preview_hash"))
                r_nohash = c2.post(
                    "/api/params/apply",
                    json={"filter_action": {first_key: alt_mode}},
                    headers=h2,
                )
                self.assertEqual(r_nohash.status_code, 428)
                self.assertEqual(r_nohash.get_json().get("code"), "PREVIEW_REQUIRED")

    def test_stage1_state_envelope_governance_and_dynamic_instruments(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app = create_app(lambda: {}, reports_dir=Path(td))
            client = app.test_client()
            st = client.get("/api/state").get_json()
            self.assertGreaterEqual(st.get("state_revision", 0), 1)
            self.assertIn("governance", st)
            self.assertIn("lock_reasons", st["governance"])
            cards = st.get("instrument_cards") or []
            self.assertEqual(len(cards), 2 + len(cfg.STOCK_UNIVERSE))


if __name__ == "__main__":
    unittest.main()
