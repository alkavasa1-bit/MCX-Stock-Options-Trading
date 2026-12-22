"""Domain tests: Flask dashboard routes, SSE/standby, CSRF/CSP, freeze/rollback, quant briefs & control routes."""

from __future__ import annotations

import ast
from datetime import date, datetime, timedelta
import json
from pathlib import Path
import re
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import daemon as dmod
from core import clock
from core import config as cfg
from core import models as m
from dashboard import analytics
from dashboard.analytics import get_performance_summary
from dashboard import paper_dashboard as pdash
from dashboard.paper_dashboard import create_app
from execution import exits
from execution.position_manager import PositionManager
from execution.risk_manager import RiskManager
from feed.instrument_resolver import InstrumentResolver
from feed.market_data import MarketDataStore
from shadow.shadow_evaluator import ShadowEvaluator
from shadow.shadow_lab import ShadowStrategyLab
from strategy.strategy_engine import StrategyEngine

ROOT = Path(__file__).resolve().parent.parent
PKG_DIR = ROOT



def _extract_csrf_and_origin(client) -> tuple[str, str]:
    resp = client.get("/")
    html = resp.get_data(as_text=True)
    match = re.search(r'name="mcx-csrf-token"\s+content="([^"]+)"', html)
    if not match:
        raise AssertionError("Could not locate CSRF token in rendered dashboard HTML")
    origin = resp.request.host_url.rstrip("/")
    return match.group(1), origin


class TestDashboardRealtimeStandby(unittest.TestCase):
    def test_market_open_uses_realtime_mode_and_short_cache_ttl(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            calls = {"n": 0}

            def provider() -> Dict[str, Any]:
                calls["n"] += 1
                return {"market_closed": False, "ws_connected": True, "seq": calls["n"]}

            app = pdash.create_app(provider, reports_dir=Path(td))
            ctx = app.dashboard_ctx

            s1 = ctx.build_full_state()
            self.assertEqual(s1["stream_mode"], "REALTIME")
            self.assertEqual(
                s1["stream_interval_ms"], int(pdash.SSE_LIVE_INTERVAL_SEC * 1000)
            )
            self.assertEqual(calls["n"], 1)

            # Immediate call hits 0.25s cache
            s2 = ctx.build_full_state()
            self.assertEqual(s2["seq"], 1)
            self.assertEqual(calls["n"], 1)

            # After live TTL expires, refreshes automatically
            time.sleep(pdash.STATE_CACHE_TTL_LIVE_SEC + 0.05)
            s3 = ctx.build_full_state()
            self.assertEqual(s3["seq"], 2)
            self.assertEqual(calls["n"], 2)

    def test_market_closed_uses_standby_mode_and_idle_cache_ttl(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            calls = {"n": 0}

            def provider() -> Dict[str, Any]:
                calls["n"] += 1
                return {"market_closed": True, "ws_connected": False, "seq": calls["n"]}

            app = pdash.create_app(provider, reports_dir=Path(td))
            ctx = app.dashboard_ctx

            s1 = ctx.build_full_state()
            self.assertEqual(s1["stream_mode"], "STANDBY")
            self.assertEqual(
                s1["stream_interval_ms"], int(pdash.SSE_IDLE_INTERVAL_SEC * 1000)
            )
            self.assertEqual(calls["n"], 1)

            # Even after the live TTL passes, standby cache remains valid (no provider churn)
            time.sleep(pdash.STATE_CACHE_TTL_LIVE_SEC + 0.08)
            s2 = ctx.build_full_state()
            self.assertEqual(s2["seq"], 1)
            self.assertEqual(calls["n"], 1)

            # Explicit force=True bypasses standby cache
            s3 = ctx.build_full_state(force=True)
            self.assertEqual(s3["seq"], 2)
            self.assertEqual(calls["n"], 2)

            # Invalidation also clears standby cache immediately
            ctx.invalidate_state_cache()
            s4 = ctx.build_full_state()
            self.assertEqual(s4["seq"], 3)
            self.assertEqual(calls["n"], 3)

    def test_sse_stream_wakes_immediately_on_live_update_notification(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state = {"ltp": 100.0}

            def provider() -> Dict[str, Any]:
                return {
                    "market_closed": False,
                    "ws_connected": True,
                    "tickers": [{"symbol": "CRUDEOIL", "ltp": state["ltp"]}],
                }

            app = pdash.create_app(provider, reports_dir=Path(td))
            client = app.test_client()
            resp = client.get("/api/stream", buffered=False)
            it = iter(resp.response)

            retry_chunk = next(it)
            self.assertIn(b"retry:", retry_chunk)
            first_chunk = next(it)
            first_data = json.loads(
                first_chunk.decode("utf-8").split("data: ", 1)[1].strip()
            )
            self.assertEqual(first_data["stream_mode"], "REALTIME")
            self.assertEqual(first_data["tickers"][0]["ltp"], 100.0)

            t0 = time.monotonic()

            def _bump() -> None:
                time.sleep(0.05)
                state["ltp"] = 105.5
                app.notify_live_update()

            th = threading.Thread(target=_bump, daemon=True)
            th.start()
            second_chunk = next(it)
            elapsed = time.monotonic() - t0
            th.join(timeout=2.0)
            resp.close()

            second_data = json.loads(
                second_chunk.decode("utf-8").split("data: ", 1)[1].strip()
            )
            self.assertEqual(second_data["tickers"][0]["ltp"], 105.5)
            # Much faster than the old 1.5s fixed sleep
            self.assertLess(elapsed, 0.8)

    def test_sse_standby_wakes_immediately_on_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state = {"market_closed": True, "note": "closed"}

            def provider() -> Dict[str, Any]:
                return dict(state)

            app = pdash.create_app(provider, reports_dir=Path(td))
            ctx = app.dashboard_ctx
            client = app.test_client()
            resp = client.get("/api/stream", buffered=False)
            it = iter(resp.response)

            next(it)  # retry
            first_chunk = next(it)
            first_data = json.loads(
                first_chunk.decode("utf-8").split("data: ", 1)[1].strip()
            )
            self.assertEqual(first_data["stream_mode"], "STANDBY")

            t0 = time.monotonic()

            def _wake() -> None:
                time.sleep(0.05)
                state["market_closed"] = False
                state["note"] = "opened"
                ctx.invalidate_state_cache()

            th = threading.Thread(target=_wake, daemon=True)
            th.start()
            second_chunk = next(it)
            elapsed = time.monotonic() - t0
            th.join(timeout=2.0)
            resp.close()

            second_data = json.loads(
                second_chunk.decode("utf-8").split("data: ", 1)[1].strip()
            )
            self.assertEqual(second_data["stream_mode"], "REALTIME")
            self.assertEqual(second_data["note"], "opened")
            # Woke immediately instead of waiting 30s standby sleep
            self.assertLess(elapsed, 1.0)

    def test_read_jsonl_all_cache_invalidates_on_file_update(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "trades.jsonl"
            p.write_text('{"id": 1}\n', encoding="utf-8")
            rows1 = pdash._read_jsonl_all(p)
            self.assertEqual(len(rows1), 1)
            # Mutating returned dict must not corrupt cache
            rows1[0]["id"] = 999
            rows1b = pdash._read_jsonl_all(p)
            self.assertEqual(rows1b[0]["id"], 1)

            # Updating file invalidates cache immediately
            p.write_text('{"id": 1}\n{"id": 2}\n', encoding="utf-8")
            rows2 = pdash._read_jsonl_all(p)
            self.assertEqual(len(rows2), 2)
            self.assertEqual(rows2[1]["id"], 2)

    def test_api_orders_uses_live_open_positions_and_dedups_closed_trades(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            today = pdash.clock.now_ist().date().isoformat()
            # Stale disk snapshot with an old live_bid=70.0 and a trade that already closed
            (rdir / "open_positions.json").write_text(
                json.dumps(
                    {
                        "TRD_OPEN_1": {
                            "trade_id": "TRD_OPEN_1",
                            "lane": "NSE_STOCKS",
                            "symbol": "LT",
                            "lots": 2,
                            "entry_ts": f"{today}T10:00:00+05:30",
                            "entry_fill": 73.35,
                            "last_live_bid": 70.0,
                            "peak_bid": 75.0,
                            "opt_risk_pts": 8.4,
                            "entry_charges_inr": 47.0,
                            "contract": {
                                "symbol": "LT",
                                "trading_symbol": "LT 4300 CE",
                                "lot_size": 175,
                                "side": "CE",
                            },
                        }
                    }
                ),
                encoding="utf-8",
            )
            # Closed trade recorded in trades.jsonl
            (rdir / "trades.jsonl").write_text(
                json.dumps(
                    {
                        "trade_id": "TRD_CLOSED_1",
                        "lane": "NSE_STOCKS",
                        "symbol": "RELIANCE",
                        "trading_symbol": "RELIANCE 1260 CE",
                        "side": "CE",
                        "setup_reason": "INTRABAR_EMA_PB",
                        "lots": 1,
                        "lot_size": 500,
                        "entry_ts": f"{today}T09:30:00+05:30",
                        "exit_ts": f"{today}T09:50:00+05:30",
                        "entry_fill": 20.0,
                        "exit_fill": 22.0,
                        "charges_inr": 60.0,
                        "gross_pnl_inr": 1000.0,
                        "net_pnl_inr": 940.0,
                        "initial_opt_risk_pts": 2.0,
                        "net_r": 0.94,
                        "mfe_r": 1.5,
                        "mae_r": -0.2,
                        "bars_held": 4,
                        "exit_reason": "EXIT_RUNG1_FLOOR",
                        "exit_stage": "RUNG_1",
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            live_positions = [
                {
                    "trade_id": "TRD_OPEN_1",
                    "lane": "NSE_STOCKS",
                    "symbol": "LT",
                    "trading_symbol": "LT 4300 CE",
                    "side": "CE",
                    "setup_reason": "INTRABAR_EMA_PB",
                    "lots": 2,
                    "lot_size": 175,
                    "entry_ts": f"{today}T10:00:00+05:30",
                    "entry_fill": 73.35,
                    "live_bid": 80.0,
                    "unrealized_inr": 2327.5,
                    "entry_charges_inr": 47.0,
                    "position_1r_inr": 2940.0,
                    "mfe_r": 0.85,
                    "mae_r": -0.1,
                    "bars_held": 5,
                    "current_opt_sl": 64.95,
                    "exit_stage": "OPEN_RISK",
                },
                # Duplicate of already-closed trade must be filtered out
                {
                    "trade_id": "TRD_CLOSED_1",
                    "lane": "NSE_STOCKS",
                    "symbol": "RELIANCE",
                    "trading_symbol": "RELIANCE 1260 CE",
                    "side": "CE",
                    "lots": 1,
                    "lot_size": 500,
                    "entry_ts": f"{today}T09:30:00+05:30",
                    "entry_fill": 20.0,
                    "live_bid": 22.0,
                    "unrealized_inr": 1000.0,
                    "entry_charges_inr": 30.0,
                    "position_1r_inr": 1000.0,
                },
            ]

            def provider() -> Dict[str, Any]:
                return {
                    "market_closed": False,
                    "ws_connected": True,
                    "open_positions": list(live_positions),
                }

            app = pdash.create_app(provider, reports_dir=rdir)
            client = app.test_client()

            st1 = client.get("/api/state").get_json()
            self.assertIn("orders_sync_key", st1)

            orders = client.get("/api/orders").get_json()
            self.assertEqual(len(orders), 2)
            open_row = orders[0]
            closed_row = orders[1]
            self.assertEqual(open_row["kind"], "OPEN")
            self.assertEqual(open_row["trade_id"], "TRD_OPEN_1")
            # Must reflect live_bid=80.0 from state_provider, NOT stale disk 70.0
            self.assertEqual(open_row["exit_fill"], 80.0)
            self.assertEqual(open_row["gross_pnl_inr"], 2327.5)
            self.assertEqual(open_row["net_pnl_inr"], 2280.5)

            self.assertEqual(closed_row["kind"], "CLOSED")
            self.assertEqual(closed_row["trade_id"], "TRD_CLOSED_1")
            self.assertIn("giveback_net_r", closed_row)
            self.assertIn("giveback_net_inr", closed_row)

            # /api/trade/<id> also returns enriched giveback fields
            detail = client.get("/api/trade/TRD_CLOSED_1").get_json()
            self.assertTrue(detail["ok"])
            self.assertIn("giveback_net_r", detail["trade"])
            self.assertIn("giveback_net_inr", detail["trade"])

            # Closing live position changes orders_sync_key immediately
            live_positions.clear()
            app.dashboard_ctx.invalidate_state_cache()
            st2 = client.get("/api/state").get_json()
            self.assertNotEqual(st1["orders_sync_key"], st2["orders_sync_key"])

    def test_frontend_syncs_live_open_orders_and_intrabar_labels(self) -> None:
        js = Path("dashboard/static/mcx_dashboard.js").read_text(encoding="utf-8")
        self.assertIn("syncOpenOrdersFromState(openPos)", js)
        self.assertIn("st.orders_sync_key", js)
        self.assertIn("INTRABAR_EMA_PB", js)


class TestDashboardSecurityAndControlRoutes(unittest.TestCase):
    """Unified CSRF/CSP, observation freeze, mutation lockouts, and POST control routes."""

    def test_all_post_routes_enforce_csrf_and_csp(self) -> None:
        app = pdash.create_app(
            lambda: {},
            restart_handler=lambda: None,
            lane_pause_handler=lambda _l, _p: {"ok": True},
            flatten_handler=lambda _t, _r: {"ok": True},
            flatten_all_handler=lambda _r: {"ok": True},
        )
        post_rules = [
            r.rule for r in app.url_map.iter_rules() if "POST" in (r.methods or set())
        ]
        self.assertGreaterEqual(len(post_rules), 8)
        client = app.test_client()

        # CSP must forbid unsafe-inline in script-src
        health_resp = client.get("/health")
        csp = health_resp.headers.get("Content-Security-Policy", "")
        m_script = re.search(r"script-src\s+([^;]+)", csp)
        self.assertIsNotNone(m_script, f"Missing script-src directive in CSP: {csp}")
        self.assertNotIn("'unsafe-inline'", m_script.group(1))

        missing_csrf = []
        for rule in post_rules:
            resp = client.post(rule, json={})
            if resp.status_code != 403:
                missing_csrf.append((rule, resp.status_code))
        self.assertEqual(
            missing_csrf, [], f"POST routes missing CSRF enforcement: {missing_csrf}"
        )

    def test_observation_freeze_and_mutation_lockouts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            app = pdash.create_app(
                lambda: {"execution_mode": "PAPER", "port": 8501, "open_positions": [{"trade_id": "LIVE_1", "symbol": "CRUDEOIL"}]},
                reports_dir=rdir,
            )
            client = app.test_client()
            tok, origin = _extract_csrf_and_origin(client)
            headers = {"X-Titanium-Action": "params", "X-Titanium-Token": tok, "Origin": origin}

            with patch.object(cfg, "CODE_FREEZE_UNTIL", "2099-12-31"):
                r_apply = client.post("/api/params/apply", json={"scalars": {}}, headers=headers)
                self.assertEqual(r_apply.status_code, 423)
                self.assertTrue(r_apply.get_json().get("frozen"))
                self.assertEqual(r_apply.get_json().get("freeze_until"), "2099-12-31")

                r_rb = client.post("/api/checkpoints/rollback", json={"id": "cp_test"}, headers=headers)
                self.assertEqual(r_rb.status_code, 423)
                self.assertTrue(r_rb.get_json().get("frozen"))

                r_grad = client.post("/api/experiments/graduate", json={"experiment_id": "EXP1"}, headers=headers)
                self.assertEqual(r_grad.status_code, 423)

                r_prev = client.post("/api/params/preview", json={"scalars": {}}, headers=headers)
                self.assertEqual(r_prev.status_code, 200)
                self.assertIn("diff", r_prev.get_json())

                st_frozen = client.get("/api/state").get_json()
                self.assertEqual(st_frozen.get("code_freeze_until"), "2099-12-31")
                self.assertTrue(st_frozen.get("freeze_active"))

            with patch.object(cfg, "CODE_FREEZE_UNTIL", "2020-01-01"):
                st_open = client.get("/api/state").get_json()
                self.assertFalse(st_open.get("freeze_active"))

            with patch.object(cfg, "CODE_FREEZE_UNTIL", ""):
                r_open = client.post("/api/params/apply", json={"scalars": {}}, headers=headers)
                self.assertEqual(r_open.status_code, 409)
                self.assertEqual(r_open.get_json().get("code"), "OPEN_POSITIONS_LOCK")

            app2 = pdash.create_app(lambda: {"open_positions": []}, reports_dir=rdir)
            c2 = app2.test_client()
            tok2, origin2 = _extract_csrf_and_origin(c2)
            h2 = {"X-Titanium-Token": tok2, "X-Titanium-Action": "params", "Origin": origin2}
            with patch.object(cfg, "CODE_FREEZE_UNTIL", ""):
                first_key = next(iter(cfg.FILTER_ACTION.keys()))
                cur_mode = str(cfg.FILTER_ACTION[first_key]).upper()
                alt_mode = "SHADOW" if cur_mode == "LIVE" else "LIVE"
                r_prev2 = c2.post("/api/params/preview", json={"filter_action": {first_key: alt_mode}}, headers=h2)
                self.assertEqual(r_prev2.status_code, 200)
                self.assertTrue(r_prev2.get_json().get("has_changes"))
                self.assertTrue(r_prev2.get_json().get("preview_hash"))
                r_nohash = c2.post("/api/params/apply", json={"filter_action": {first_key: alt_mode}}, headers=h2)
                self.assertEqual(r_nohash.status_code, 428)
                self.assertEqual(r_nohash.get_json().get("code"), "PREVIEW_REQUIRED")

    def test_post_restart_and_flatten_routes_501_and_csrf_handlers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # 1. Standalone mode (handlers=None) returns 501 for all 3 routes
            app_none = pdash.create_app(lambda: {}, reports_dir=Path(td))
            c_none = app_none.test_client()
            tok_n, orig_n = _extract_csrf_and_origin(c_none)
            hdr_n = {"X-Titanium-Token": tok_n, "Origin": orig_n}
            self.assertEqual(c_none.post("/api/restart", json={}, headers=hdr_n).status_code, 501)
            self.assertEqual(c_none.post("/api/position/flatten", json={"trade_id": "T1"}, headers=hdr_n).status_code, 501)
            self.assertEqual(c_none.post("/api/positions/flatten_all", json={}, headers=hdr_n).status_code, 501)

            # 2. Wired handlers forward exact arguments with valid CSRF
            restarted = threading.Event()
            flatten_calls: list[tuple[str, str]] = []
            flatten_all_calls: list[str] = []

            def _flatten(tid: str, reason: str) -> dict:
                flatten_calls.append((tid, reason))
                return {"ok": tid == "T_OK", "trade_id": tid}

            def _flatten_all(reason: str) -> dict:
                flatten_all_calls.append(reason)
                return {"ok": True, "closed": 2}

            app = pdash.create_app(
                lambda: {},
                reports_dir=Path(td),
                restart_handler=restarted.set,
                flatten_handler=_flatten,
                flatten_all_handler=_flatten_all,
            )
            client = app.test_client()
            tok, origin = _extract_csrf_and_origin(client)
            headers = {"X-Titanium-Token": tok, "Origin": origin}

            r_fl_ok = client.post("/api/position/flatten", json={"trade_id": "T_OK"}, headers=headers)
            self.assertEqual(r_fl_ok.status_code, 200)
            self.assertEqual(flatten_calls[-1], ("T_OK", "EXIT_MANUAL"))

            r_fl_bad = client.post("/api/position/flatten", json={"trade_id": "MISSING"}, headers=headers)
            self.assertEqual(r_fl_bad.status_code, 400)

            r_fl_all = client.post("/api/positions/flatten_all", json={}, headers=headers)
            self.assertEqual(r_fl_all.status_code, 200)
            self.assertEqual(r_fl_all.get_json().get("closed"), 2)
            self.assertEqual(flatten_all_calls, ["EXIT_MANUAL_ALL"])

            r_rst = client.post("/api/restart", json={}, headers=headers)
            self.assertEqual(r_rst.status_code, 200)
            rst_body = r_rst.get_json()
            self.assertTrue(rst_body.get("restarting"))
            self.assertGreater(float(rst_body.get("boot_ts", 0)), 0.0)
            self.assertGreater(int(rst_body.get("pid", 0)), 0)
            self.assertTrue(restarted.wait(timeout=2.0))

    def test_restart_health_no_store_boot_ts_transition_and_js_auto_reload(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app_before = pdash.create_app(lambda: {"market_closed": True}, reports_dir=Path(td))
            c_before = app_before.test_client()
            idx = c_before.get("/")
            self.assertEqual(idx.status_code, 200)
            idx_html = idx.get_data(as_text=True)
            self.assertIn("mcx_dashboard.js?v=", idx_html)

            with c_before.get("/static/mcx_dashboard.js") as js_resp:
                self.assertEqual(js_resp.status_code, 200)
                self.assertIn("no-store", js_resp.headers.get("Cache-Control", ""))

            h1 = c_before.get("/health")
            self.assertEqual(h1.status_code, 200)
            self.assertIn("no-store", h1.headers.get("Cache-Control", ""))
            boot1 = float(h1.get_json()["boot_ts"])
            self.assertGreater(boot1, 0.0)

            time.sleep(0.01)
            app_after = pdash.create_app(lambda: {"market_closed": True}, reports_dir=Path(td))
            c_after = app_after.test_client()
            h2 = c_after.get("/health")
            self.assertEqual(h2.status_code, 200)
            self.assertIn("no-store", h2.headers.get("Cache-Control", ""))
            boot2 = float(h2.get_json()["boot_ts"])
            self.assertNotEqual(boot1, boot2)

            st_after = c_after.get("/api/state").get_json()
            self.assertFalse(st_after.get("code_changed"))
            self.assertEqual(st_after.get("changed_files"), [])

        js_src = (
            Path(__file__).resolve().parents[1]
            / "dashboard"
            / "static"
            / "mcx_dashboard.js"
        ).read_text(encoding="utf-8")
        self.assertIn("async function waitForDaemonRestart(prevBootTs, prevPid = null)", js_src)
        self.assertIn('fetch(`/health?_=${Date.now()}`', js_src)
        self.assertIn("if (bootChanged || pidChanged || reconnectedAfterDrop)", js_src)
        self.assertIn('banner.classList.add("hidden")', js_src)
        self.assertIn("await waitForDaemonRestart(prevBootTs, prevPid)", js_src)
        self.assertIn("window.location.reload()", js_src)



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

    def test_risk_manager_consec_loss_3rd_pause_and_multilot_charges(self) -> None:
        from dataclasses import replace

        rm = RiskManager()
        prof = replace(
            cfg.PROFILES["NSE_STOCK"], consec_loss_limit=2, consec_loss_cooldown_min=15
        )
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

    def test_dashboard_api_trades_non_integer_limit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app = create_app(
                lambda: {"execution_mode": "PAPER", "port": 8501}, reports_dir=Path(td)
            )
            client = app.test_client()
            resp = client.get("/api/trades?limit=notanumber")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.get_json(), [])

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


class TestDashboardParamsLogsAndRollback(unittest.TestCase):
    def test_render_updated_params_source_boolean_strings(self) -> None:
        src = (ROOT / "trading_params.py").read_text(encoding="utf-8")
        updated_false = pdash._render_updated_params_source(
            src, {"scalars": {"SHADOW_GHOST_LAB_ENABLED": "false"}}
        )
        self.assertIn("SHADOW_GHOST_LAB_ENABLED = False", updated_false)
        ast.parse(updated_false)

        updated_zero = pdash._render_updated_params_source(
            src, {"scalars": {"SHADOW_GHOST_LAB_ENABLED": "0"}}
        )
        self.assertIn("SHADOW_GHOST_LAB_ENABLED = False", updated_zero)
        ast.parse(updated_zero)

        updated_true = pdash._render_updated_params_source(
            updated_false, {"scalars": {"SHADOW_GHOST_LAB_ENABLED": "true"}}
        )
        self.assertIn("SHADOW_GHOST_LAB_ENABLED = True", updated_true)
        ast.parse(updated_true)

    def test_api_logs_prefers_unified_mcx_desk_log_with_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rdir = Path(tmp) / "reports"
            rdir.mkdir()
            app = pdash.create_app(lambda: {}, reports_dir=rdir)
            client = app.test_client()

            fake_home = Path(tmp) / "home"
            unified = fake_home / "Library" / "Logs" / "mcx-desk" / "mcx_daemon.log"
            legacy = fake_home / "Library" / "Logs" / "titanium_mcx_paper.log"
            legacy.parent.mkdir(parents=True, exist_ok=True)
            legacy.write_text("LEGACY_LINE\n", encoding="utf-8")

            with patch.object(Path, "home", return_value=fake_home):
                resp1 = client.get("/api/logs")
                self.assertEqual(resp1.status_code, 200)
                self.assertIn("LEGACY_LINE", resp1.get_json()["log_tail"])

                unified.parent.mkdir(parents=True, exist_ok=True)
                unified.write_text("UNIFIED_LINE\n", encoding="utf-8")
                resp2 = client.get("/api/logs")
                self.assertEqual(resp2.status_code, 200)
                self.assertIn("UNIFIED_LINE", resp2.get_json()["log_tail"])

    def test_rollback_validates_and_reverts_on_invalid_checkpoint(self) -> None:
        orig_src = (ROOT / "trading_params.py").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            fake_root = Path(tmp)
            rdir = fake_root / "reports"
            rdir.mkdir()
            params_fp = fake_root / "trading_params.py"
            params_fp.write_text(orig_src, encoding="utf-8")
            cp_dir = fake_root / "checkpoints" / "params_history"
            cp_dir.mkdir(parents=True)
            bad_cp = cp_dir / "trading_params_bad.py"
            bad_cp.write_text(orig_src + "\n# simulated bad\n", encoding="utf-8")
            (rdir / "checkpoints.jsonl").write_text(
                json.dumps(
                    {
                        "id": "cp_bad",
                        "backup_file": (
                            "checkpoints/params_history/trading_params_bad.py"
                        ),
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            app = pdash.create_app(lambda: {}, reports_dir=rdir)
            client = app.test_client()
            token, origin = _extract_csrf_and_origin(client)

            with (
                patch.object(pdash, "PKG_DIR", fake_root),
                patch.object(cfg, "CHECKPOINTS_DIR", cp_dir),
                patch.object(cfg, "CODE_FREEZE_UNTIL", ""),
                patch.object(cfg, "reload_params", return_value=None),
                patch.object(
                    cfg,
                    "validate_config",
                    side_effect=ValueError("Simulated bad config"),
                ),
            ):
                resp = client.post(
                    "/api/checkpoints/rollback",
                    json={"id": "cp_bad"},
                    headers={"X-Titanium-Token": token, "Origin": origin},
                )
                self.assertEqual(resp.status_code, 400)
                self.assertIn("validation failed", resp.get_json()["error"].lower())
                self.assertEqual(params_fp.read_text(encoding="utf-8"), orig_src)


class TestDashboardSSEHardening(unittest.TestCase):
    def test_v38_restart_cache_bust_and_sse_lifecycle_hardening(self) -> None:
        tpl = (PKG_DIR / "dashboard" / "templates" / "mcx_dashboard.html").read_text(
            encoding="utf-8"
        )
        js = (PKG_DIR / "dashboard" / "static" / "mcx_dashboard.js").read_text(
            encoding="utf-8"
        )
        py = (PKG_DIR / "dashboard" / "paper_dashboard.py").read_text(encoding="utf-8")

        # 1) Cache-busting query params on static assets + no-store index response
        self.assertIn("/static/mcx_dashboard.css?v={{ boot_ts }}", tpl)
        self.assertIn("/static/mcx_dashboard.js?v={{ boot_ts }}", tpl)
        self.assertIn('name="mcx-csrf-token"', tpl)
        self.assertIn('name="mcx-boot-ts"', tpl)
        self.assertIn(
            'render_template("mcx_dashboard.html", boot_ts=boot_ts, '
            'csrf_token=csrf_token, strategy_version=cfg.STRATEGY_VERSION)',
            py,
        )
        self.assertIn("no-store, no-cache, must-revalidate", py)

        # 2) /health exposes feed_state & market_closed; /api/stream sends retry
        # directive
        self.assertIn('"feed_state": str(st.get("feed_state", ""))', py)
        self.assertIn('"market_closed": bool(st.get("market_closed", False))', py)
        self.assertIn('yield "retry: 2000\\n\\n"', py)

        # 3) JS restart wait, transition auto-sync (even when Paused), SSE watchdog &
        # page lifecycle hooks
        self.assertNotIn("transitionSyncTimer", js)
        self.assertIn("sseWatchdogTimer", js)
        self.assertIn("inFlightState", js)
        self.assertIn('window.addEventListener("pagehide", stopLiveStream)', js)
        self.assertIn('document.addEventListener("visibilitychange"', js)
        self.assertIn('window.addEventListener("online"', js)


class TestDashboardAnalyticsAndRoutes(unittest.TestCase):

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


class TestDashboardInteractiveAndQuantBriefs(unittest.TestCase):
    # =========================================================================
    # PHASE 1: RELIABILITY, FEED HARDENING, ESCAPING & LOCKFILE
    # =========================================================================
    def test_v4_dashboard_interactive_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            paused_lanes = {}
            app = create_app(
                lambda: {
                    "execution_mode": "PAPER",
                    "port": 8501,
                    "ws_connected": True,
                    "feed_paused": False,
                    "feed_state": "CONNECTED",
                    "market_closed": False,
                    "token_expiry_sec": 30000,
                    "open_positions": [],
                    "lane_status": {},
                    "filter_action": dict(cfg.FILTER_ACTION),
                },
                reports_dir=rdir,
                lane_pause_handler=lambda lane, paused: (
                    paused_lanes.update({lane: paused})
                    or {"ok": True, "lane": lane, "paused": paused}
                ),
                flatten_handler=lambda tid, rsn: {
                    "ok": True,
                    "trade_id": tid,
                    "closed": True,
                },
                flatten_all_handler=lambda rsn: {"ok": True, "closed": 0, "pending": 0},
            )
            client = app.test_client()
            html = client.get("/").get_data(as_text=True)
            tok_m = re.search(
                r'<meta\s+name="mcx-csrf-token"\s+content="([^"]+)"', html
            )
            boot_m = re.search(r'<meta\s+name="mcx-boot-ts"\s+content="([^"]+)"', html)
            self.assertIsNotNone(tok_m)
            self.assertIsNotNone(boot_m)
            if tok_m is None:
                self.fail("missing csrf token")
            csrf_token = tok_m.group(1)
            for route in (
                "/api/orders",
                "/api/advisor",
                "/api/gates",
                "/api/params",
                "/api/checkpoints",
                "/api/logs",
            ):
                resp = client.get(route)
                self.assertEqual(
                    resp.status_code, 200, f"GET {route} failed: {resp.status_code}"
                )

            # Preview diff endpoint
            prev_resp = client.post(
                "/api/params/preview",
                json={"scalars": {"ACCOUNT_CAPITAL_RS": 175000}},
                headers={
                    "X-Titanium-Action": "params",
                    "X-Titanium-Token": csrf_token,
                    "Origin": "http://localhost",
                },
            )
            self.assertEqual(prev_resp.status_code, 200)
            self.assertTrue(prev_resp.get_json()["has_changes"])

            # Lane pause endpoint (requires CSRF token + same-origin)
            no_hdr = client.post(
                "/api/lane/pause", json={"lane": "MCX_CRUDE", "paused": True}
            )
            self.assertEqual(no_hdr.status_code, 403)
            bad_tok = client.post(
                "/api/lane/pause",
                json={"lane": "MCX_CRUDE", "paused": True},
                headers={
                    "X-Titanium-Action": "pause",
                    "X-Titanium-Token": "stale-token",
                    "Origin": "http://localhost",
                },
            )
            self.assertEqual(bad_tok.status_code, 403)
            ok_pause = client.post(
                "/api/lane/pause",
                json={"lane": "MCX_CRUDE", "paused": True},
                headers={
                    "X-Titanium-Action": "pause",
                    "X-Titanium-Token": csrf_token,
                    "Origin": "http://localhost",
                },
            )
            self.assertEqual(ok_pause.status_code, 200)
            self.assertTrue(paused_lanes.get("MCX_CRUDE"))

    def test_quant_brief_read_dismiss_and_reappear_on_update(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            app = create_app(
                lambda: {
                    "execution_mode": "PAPER",
                    "port": 8501,
                    "ws_connected": False,
                    "feed_paused": False,
                    "feed_state": "MARKET_CLOSED",
                    "market_closed": True,
                    "open_positions": [],
                    "lane_status": {},
                    "filter_action": dict(cfg.FILTER_ACTION),
                },
                reports_dir=rdir,
            )
            client = app.test_client()
            html = client.get("/").get_data(as_text=True)
            tok_m = re.search(
                r'<meta\s+name="mcx-csrf-token"\s+content="([^"]+)"', html
            )
            if tok_m is None:
                self.fail("missing csrf token")
            csrf_token = tok_m.group(1)

            # 1. No brief yet
            st0 = client.get("/api/state").get_json()
            self.assertFalse(st0["quant_brief"]["available"])
            self.assertFalse(st0["quant_brief"]["unread"])
            self.assertEqual(client.get("/api/quant-brief").status_code, 404)

            # 2. Write a nightly brief -> immediately shows as available + unread
            bdir = rdir / "quant_briefs"
            bdir.mkdir(parents=True, exist_ok=True)
            brief_file = bdir / "2026-12-11.md"
            brief_file.write_text(
                "# MCX Quant Brief — 2026-12-11\n\nNet P&L: **+₹12,821**\n",
                encoding="utf-8",
            )

            st1 = client.get("/api/state").get_json()
            qb1 = st1["quant_brief"]
            self.assertTrue(qb1["available"])
            self.assertTrue(qb1["unread"])
            self.assertEqual(qb1["date"], "2026-12-11")
            self.assertEqual(qb1["title"], "MCX Quant Brief — 2026-12-11")

            # Read endpoint + path traversal rejection
            r_bad = client.get("/api/quant-brief?date=../secret")
            self.assertEqual(r_bad.status_code, 400)
            r_ok = client.get("/api/quant-brief")
            self.assertEqual(r_ok.status_code, 200)
            self.assertIn("+₹12,821", r_ok.get_json()["markdown"])

            # 3. Dismiss requires CSRF; once dismissed, unread flips False & file stays
            # on disk
            r_forb = client.post(
                "/api/quant-brief/dismiss", json={"version_key": qb1["version_key"]}
            )
            self.assertEqual(r_forb.status_code, 403)

            r_dis = client.post(
                "/api/quant-brief/dismiss",
                json={"version_key": qb1["version_key"]},
                headers={
                    "X-Titanium-Action": "quant_brief",
                    "X-Titanium-Token": csrf_token,
                    "Origin": "http://localhost",
                },
            )
            self.assertEqual(r_dis.status_code, 200)
            self.assertTrue(brief_file.is_file())

            st2 = client.get("/api/state").get_json()
            self.assertTrue(st2["quant_brief"]["available"])
            self.assertFalse(st2["quant_brief"]["unread"])

            # 4. Writing a newer brief makes the banner reappear automatically
            newer_file = bdir / "2026-12-12.md"
            newer_file.write_text(
                "# MCX Quant Brief — 2026-12-12\n\nNext session brief.\n",
                encoding="utf-8",
            )
            st3 = client.get("/api/state").get_json()
            self.assertTrue(st3["quant_brief"]["unread"])
            self.assertEqual(st3["quant_brief"]["date"], "2026-12-12")

    def test_auto_quant_brief_generation_and_backfill(self) -> None:
        from dashboard.analytics import (
            ensure_latest_quant_brief,
            generate_daily_quant_brief,
        )

        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            trades_fp = rdir / "trades.jsonl"
            sample_trade = {
                "trade_id": "TRD_QB1",
                "lane": "MCX_CRUDE",
                "symbol": "CRUDEOIL",
                "trading_symbol": "CRUDEOIL 7150 CE 15 JAN 27",
                "side": "CE",
                "lot_size": 100,
                "lots": 1,
                "entry_ts": "2026-12-16T17:55:00+05:30",
                "exit_ts": "2026-12-16T18:40:00+05:30",
                "entry_fill": 300.0,
                "exit_fill": 330.0,
                "initial_opt_risk_pts": 15.0,
                "exit_reason": "EXIT_RUNG3_TARGET",
                "exit_stage": "RUNG_3",
                "gross_pnl_inr": 3000.0,
                "charges_inr": 120.0,
                "net_pnl_inr": 2880.0,
                "net_r": 1.92,
                "mfe_r": 2.0,
                "mae_r": -0.2,
                "setup_reason": "DONCHIAN_5M",
                "shadow_tags": ["IV_SPIKE_PRE5M"],
            }
            trades_fp.write_text(json.dumps(sample_trade) + "\n", encoding="utf-8")

            # 1. Backfill on next day's startup generates 2026-12-16.md automatically
            backfilled = ensure_latest_quant_brief(
                rdir,
                today_iso="2026-12-17",
                now=datetime(2026, 12, 17, 8, 55, tzinfo=clock.IST),
            )
            self.assertIsNotNone(backfilled)
            self.assertEqual(backfilled.name, "2026-12-16.md")
            md_text = backfilled.read_text(encoding="utf-8")
            self.assertIn("# Nightly Quant Brief — 2026-12-16", md_text)
            self.assertIn("+₹2,880", md_text)
            self.assertIn("IV_SPIKE_PRE5M", md_text)

            # 2. Running ensure_latest_quant_brief again is a no-op
            self.assertIsNone(
                ensure_latest_quant_brief(
                    rdir,
                    today_iso="2026-12-17",
                    now=datetime(2026, 12, 17, 9, 0, tzinfo=clock.IST),
                )
            )

            # 3. write_daily_summary auto-publishes that day's Quant Brief
            with patch.object(cfg, "REPORTS_DIR", rdir):
                desk = dmod.ExpansionDaemon(check_env_exists=False)
                eod_dt = datetime(2026, 12, 17, 23, 58, tzinfo=clock.IST)
                desk.write_daily_summary(eod_dt)
            eod_brief = rdir / "quant_briefs" / "2026-12-17.md"
            self.assertTrue(eod_brief.is_file())
            self.assertIn("2026-12-17", eod_brief.read_text(encoding="utf-8"))
            self.assertEqual(
                generate_daily_quant_brief(rdir, "2026-12-16", now=eod_dt).name,
                "2026-12-16.md",
            )

    def test_realtime_dashboard_headers_and_js_resilience(self):
        """API JSON routes send no-store headers; SSE keeps no-cache; JS has auto-recovery & DOM diffing."""
        with tempfile.TemporaryDirectory() as td:
            app = create_app(lambda: {"market_closed": False}, reports_dir=Path(td))
            client = app.test_client()
            for ep in ("/api/state", "/api/orders", "/api/trades", "/api/advisor"):
                resp = client.get(ep)
                self.assertEqual(resp.status_code, 200, ep)
                self.assertIn("no-store", resp.headers.get("Cache-Control", ""), ep)
            stream_resp = client.get("/api/stream", buffered=False)
            try:
                self.assertEqual(stream_resp.status_code, 200)
                cc = stream_resp.headers.get("Cache-Control", "")
                self.assertIn("no-cache", cc)
                self.assertIn("no-transform", cc)
            finally:
                stream_resp.close()

        js_src = (
            Path(__file__).resolve().parent.parent
            / "dashboard"
            / "static"
            / "mcx_dashboard.js"
        ).read_text(encoding="utf-8")
        self.assertIn("function setHtmlIfChanged(", js_src)
        self.assertIn("new AbortController()", js_src)
        self.assertIn('fetchOpts.cache = "no-store"', js_src)
        self.assertIn("scheduleRetryRefresh()", js_src)
        self.assertNotIn("es.onerror = () => {};", js_src)
        self.assertIn('window.addEventListener("focus"', js_src)
        self.assertIn('if (activeTab === "actions") loadActionPlan(true);', js_src)
        self.assertIn('if (activeTab === "shadow") loadShadowLab(true);', js_src)


if __name__ == "__main__":
    unittest.main()
