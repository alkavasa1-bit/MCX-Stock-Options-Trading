"""Comprehensive Audit Fix Regression Suite (zero network calls)."""

from __future__ import annotations

from datetime import date, datetime, timedelta
import json
import os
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
    # -------------------------------------------------------------------------
    # 2. Pre-Rung-1 0.35R–0.75R stall dead zone closed (SBIN bug)
    # -------------------------------------------------------------------------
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
            (rdir / "shadow_ghosts.jsonl").write_text("{}\n", encoding="utf-8")

            app = create_app(
                lambda: {"execution_mode": "PAPER", "port": 8501}, reports_dir=rdir
            )
            client = app.test_client()

            st = client.get("/api/state").get_json()
            parts = st["advisor_sync_key"].split("|")
            self.assertEqual(len(parts), 5)
            self.assertTrue(all(not p.startswith("0:") for p in parts[:3]))
            self.assertFalse(parts[4].startswith("0:"))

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
                        return_value={"ok": True, "data": {"commodity": {"available_margin": 5000.0}}},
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
