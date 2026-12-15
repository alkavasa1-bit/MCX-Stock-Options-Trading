"""v4.0 Elevation Regression Suite — Phases 1, 2, 4, and 5 (zero network calls)."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import date, datetime, timedelta
import io
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

PKG_DIR = Path(__file__).resolve().parent.parent
if str(PKG_DIR) not in sys.path:
    sys.path.insert(0, str(PKG_DIR))

import daemon as dmod
from core import clock
from core import config as cfg
from core import models as m
from dashboard.paper_dashboard import create_app
from execution.position_manager import PositionManager
from execution.risk_manager import RiskManager
from feed.instrument_resolver import InstrumentResolver
from feed.market_data import MarketDataStore
from feed.v3_feed import TokenExpiredError, UpstoxV3FeedClient
from shadow.shadow_lab import ShadowStrategyLab


class TestV4Elevation(unittest.TestCase):
    # =========================================================================
    # PHASE 1: RELIABILITY, FEED HARDENING, ESCAPING & LOCKFILE
    # =========================================================================
    def test_v3_feed_raises_token_expired_on_401_and_403(self) -> None:
        feed = UpstoxV3FeedClient(asyncio.Queue())
        with patch("feed.v3_feed.read_access_token_readonly", return_value="dummy-token"):
            for code in (401, 403):
                err = urllib.error.HTTPError("https://api.upstox.com", code, "Unauthorized", {}, io.BytesIO(b""))
                with patch("urllib.request.urlopen", side_effect=err):
                    with self.assertRaises(TokenExpiredError):
                        feed._authorize_ws_url()

    def test_v3_feed_priority_queue_shedding_preserves_open_position_ticks(self) -> None:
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

    def test_applescript_backslash_and_quote_escaping(self) -> None:
        captured = []
        with tempfile.TemporaryDirectory() as td, patch.object(dmod.sys, "platform", "darwin"), patch.object(
            dmod.subprocess, "Popen", side_effect=lambda cmd, **kw: captured.append(cmd)
        ):
            dmod.send_desktop_alert(
                r'Title "A"', r'Path C:\test "quoted"', reports_dir=Path(td), notify_os=True
            )
        self.assertEqual(len(captured), 1)
        script = captured[0][2]
        self.assertIn(r'C:\\test', script)
        self.assertIn("'quoted'", script)

    def test_singleton_lock_writes_pid_and_releases(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock_path = Path(td) / ".daemon.lock"
            lk = dmod.SingletonLock(lock_path)
            lk.acquire()
            try:
                self.assertTrue(lock_path.is_file())
                tokens = lock_path.read_text(encoding="utf-8").strip().split()
                self.assertTrue(tokens and tokens[0].isdigit())
                lk2 = dmod.SingletonLock(lock_path)
                with self.assertRaises(RuntimeError):
                    lk2.acquire()
            finally:
                lk.release()

    # =========================================================================
    # PHASE 2: 1-FILE SSOT CONTROL PLANE & SHARED CLOCK
    # =========================================================================
    def test_core_config_dynamic_proxy_and_clock_helpers(self) -> None:
        self.assertEqual(cfg.STRATEGY_VERSION, "v4.1")
        self.assertTrue(cfg.DAEMON_STANDBY_24X7)
        self.assertEqual(cfg.MCX_CRUDE_MORNING_CAP_RS, 30_000.0)
        self.assertEqual(cfg.MCX_NATGAS_MORNING_CAP_RS, 20_000.0)
        # Token expiry countdown at 02:30 IST should be exactly 3600s
        t_before = datetime(2026, 12, 9, 2, 30, 0, tzinfo=clock.IST)
        self.assertEqual(clock.seconds_until_token_expiry(t_before), 3600)
        # At 03:35 IST next expiry is tomorrow 03:30 IST (23h 55m)
        t_after = datetime(2026, 12, 9, 3, 35, 0, tzinfo=clock.IST)
        self.assertEqual(clock.seconds_until_token_expiry(t_after), (23 * 3600) + (55 * 60))

    # =========================================================================
    # PHASE 4: 6 MECHANICAL & MEASUREMENT-PARITY FIXES
    # =========================================================================
    def test_risk_manager_enforces_freeze_qty_and_counts_open_positions_in_symbol_cap(self) -> None:
        rm = RiskManager()
        now = datetime(2026, 12, 9, 18, 0, tzinfo=clock.IST)
        ng_prof = cfg.PROFILES["NATGASMINI"]
        # freeze_qty=500 units with lot_size=250 -> max 2 lots even if risk budget allows 3!
        ng_c = m.Contract("NATGASMINI", "MCX_FO", "MCX_FO|NG_FRZ", "NG295CE", m.Side.CE, 295.0, date(2026, 12, 23), 250, 0.05, freeze_qty=500)
        sig = m.Signal("S_FRZ", m.Lane.MCX_NATGAS, "NATGASMINI", "NATGASMINI", m.Side.CE, now, 295.0, 2.0, "DONCHIAN_5M", ng_c, 25.0, 0.5, 3.0, 291.0)
        v = rm.evaluate(sig, ng_prof, {}, 75.0, now)
        self.assertTrue(v.approved)
        self.assertEqual(v.lots, 2)

        # Open positions count toward max_trades_per_symbol_day
        prof_1 = replace(ng_prof, max_trades_per_symbol_day=1, max_concurrent=2)
        open_pos = m.Position(
            "T_OPEN", m.Lane.MCX_NATGAS, "NATGASMINI", "NATGASMINI", ng_c, 1, now, 25.0, 22.5, 22.5, 2.5, 295.0, 291.0, 25.0
        )
        v_cap = rm.evaluate(sig, prof_1, {"T_OPEN": open_pos}, 75.0, now)
        self.assertFalse(v_cap.approved)
        self.assertEqual(v_cap.reason_code, "SYMBOL_DAILY_CAP")

    def test_per_exchange_holidays_separate_nse_and_mcx(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            hol_file = Path(td) / "upstox_holidays.json"
            hol_file.write_text(json.dumps({
                "NSE_FO": ["2026-12-10"],
                "MCX_FO": ["2026-12-11"],
            }), encoding="utf-8")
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
                key, t0 + timedelta(seconds=i), ltp=px + 0.1, bid=px, ask=px + 0.1,
                ltq=50, vtt=1000 + i * 50,
                bid_depth=(m.DepthLevel(px, 400 + i * 50),),
                ask_depth=(m.DepthLevel(px + 0.1, 100),),
            )
            md.on_tick(q)
        before_delta = md.microstructure(key).tape_delta_60s
        before_ticks = md.microstructure(key).ticks_seen
        self.assertGreater(before_delta, 0.0)

        # Mid-session reconnect sends is_snapshot=True on same trading date -> must NOT wipe OFI/tape delta/ticks!
        snap_q = m.Quote(
            key, t0 + timedelta(seconds=10), ltp=6003.0, bid=6002.9, ask=6003.0,
            ltq=50, vtt=1300, is_snapshot=True,
            bid_depth=(m.DepthLevel(6002.9, 600),),
            ask_depth=(m.DepthLevel(6003.0, 100),),
        )
        md.on_tick(snap_q)
        after = md.microstructure(key)
        self.assertEqual(after.tape_delta_60s, before_delta)
        self.assertGreaterEqual(after.ticks_seen, before_ticks)

    def test_position_manager_persists_sl_breach_ticks_across_restart(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            pm = PositionManager(reports_dir=rdir)
            # Use CRUDEOIL (opt_stop_confirm_ticks=3) to verify multi-tick breach persistence across restart
            c = m.Contract("CRUDEOIL", "MCX_FO", "MCX_FO|CRD_PERS", "CRUDE6000CE", m.Side.CE, 6000.0, date(2026, 12, 29), 100, 0.10)
            now = datetime(2026, 12, 9, 18, 30, tzinfo=clock.IST)
            sig = m.Signal("S_PERS", m.Lane.MCX_CRUDE, "CRUDEOIL", "CRUDEOIL", m.Side.CE, now, 6000.0, 20.0, "DONCHIAN_5M", c, 100.0, 0.50, 10.0, 5970.0)
            fill = m.FillEvent("O_P", "T_P", m.Lane.MCX_CRUDE, "CRUDEOIL", c, m.OrderSide.BUY, 1, 100.0, 40.0, now)
            pos = pm.open_position(sig, fill)
            # Trigger 1 minor breach tick (CRUDEOIL opt_stop_confirm_ticks=2 -> 1 tick holds & persists)
            self.assertIsNone(pm.on_tick(pos.trade_id, 89.90, 5995.0, now + timedelta(seconds=1)))
            self.assertEqual(pos.sl_breach_ticks, 1)

            pm2 = PositionManager(reports_dir=rdir)
            self.assertEqual(pm2.load_open_positions(), 1)
            self.assertEqual(pm2.open_positions[pos.trade_id].sl_breach_ticks, 1)

    def test_shadow_lab_hard_profit_target_and_1tick_profit_lock_parity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            lab = ShadowStrategyLab(reports_dir=rdir)
            now = datetime(2026, 12, 9, 10, 30, tzinfo=clock.IST)
            c = m.Contract("ICICIBANK", "NSE_FO", "NSE_FO|ICICI_SH", "ICICI1670PE", m.Side.PE, 1670.0, date(2026, 12, 29), 700, 0.05)
            q = m.Quote(c.instrument_key, now, 25.0, 24.95, 25.0, bid_depth=(m.DepthLevel(24.95, 2000),), ask_depth=(m.DepthLevel(25.0, 2000),), delta=-0.45)
            sp = lab.spawn_blocked_ghost("COOLDOWN", "NSE_STOCK", "ICICIBANK", m.Side.PE, now, 1665.0, 4.0, c, q, now)
            self.assertIsNotNone(sp)
            # Push 2 consecutive ticks above hard target (>= 25.05 + 4.50) -> EXIT_PROFIT_TARGET
            lab.on_tick(c.instrument_key, 35.0, 1650.0, now + timedelta(seconds=5))
            recs = lab.on_tick(c.instrument_key, 35.1, 1649.5, now + timedelta(seconds=6))
            self.assertEqual(len(recs), 1)
            self.assertEqual(recs[0]["exit_reason"], "EXIT_PROFIT_TARGET")

    def test_5m_clock_guards_fire_without_option_bar_prints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            with patch.object(cfg, "REPORTS_DIR", rdir):
                desk = dmod.ExpansionDaemon(check_env_exists=False)
                now = datetime(2026, 12, 9, 18, 0, tzinfo=clock.IST)
                c = m.Contract("CRUDEOIL", "MCX_FO", "MCX_FO|CRD_ILLIQ", "CRUDE7600CE", m.Side.CE, 7600.0, date(2026, 12, 16), 100, 0.10)
                q_in = m.Quote(c.instrument_key, now, 150.0, 149.9, 150.0, bid_depth=(m.DepthLevel(149.9, 5),), ask_depth=(m.DepthLevel(150.0, 5),))
                sig = m.Signal("S_CLK", m.Lane.MCX_CRUDE, "CRUDEOIL", "CRUDEOIL", m.Side.CE, now, 7600.0, 20.0, "DONCHIAN_5M", c, 150.0, 0.5, 20.0, 7572.0)
                fill = desk.execution.submit_paper_order(sig.lane, cfg.PROFILES["CRUDEOIL"], sig.symbol, c, m.OrderSide.BUY, 1, q_in, now)
                pos = desk.positions.open_position(sig, fill)
                # Option never prints a 5m bar, only stale-ish/losing quote sits at 142.0
                for step in range(1, cfg.PROFILES["CRUDEOIL"].dead_trade_max_bars + 1):
                    t_step = now + timedelta(minutes=5 * step)
                    desk.md.quotes[c.instrument_key] = m.Quote(c.instrument_key, t_step, 142.0, 142.0, 142.2, bid_depth=(m.DepthLevel(142.0, 5),))
                    desk._evaluate_5m_clock_guards(t_step)
                self.assertNotIn(pos.trade_id, desk.positions.open_positions)
                self.assertEqual(desk.positions.closed_trades[-1].exit_reason, "EXIT_DEAD_TRADE")

    # =========================================================================
    # PHASE 5: INTERACTIVE 6-TAB DECISION-COCKPIT APIs
    # =========================================================================
    def test_v4_dashboard_interactive_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            now = datetime(2026, 12, 9, 18, 0, tzinfo=clock.IST)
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
                lane_pause_handler=lambda lane, paused: paused_lanes.update({lane: paused}) or {"ok": True, "lane": lane, "paused": paused},
                flatten_handler=lambda tid, rsn: {"ok": True, "trade_id": tid, "closed": True},
                flatten_all_handler=lambda rsn: {"ok": True, "closed": 0, "pending": 0},
            )
            client = app.test_client()
            html = client.get("/").get_data(as_text=True)
            tok_m = re.search(r'<meta\s+name="mcx-csrf-token"\s+content="([^"]+)"', html)
            boot_m = re.search(r'<meta\s+name="mcx-boot-ts"\s+content="([^"]+)"', html)
            self.assertIsNotNone(tok_m)
            self.assertIsNotNone(boot_m)
            assert tok_m is not None
            csrf_token = tok_m.group(1)
            for route in ("/api/orders", "/api/advisor", "/api/gates", "/api/params", "/api/checkpoints", "/api/logs"):
                resp = client.get(route)
                self.assertEqual(resp.status_code, 200, f"GET {route} failed: {resp.status_code}")

            # Preview diff endpoint
            prev_resp = client.post(
                "/api/params/preview",
                json={"scalars": {"ACCOUNT_CAPITAL_RS": 175000}},
                headers={"X-Titanium-Action": "params", "X-Titanium-Token": csrf_token, "Origin": "http://localhost"},
            )
            self.assertEqual(prev_resp.status_code, 200)
            self.assertTrue(prev_resp.get_json()["has_changes"])

            # Lane pause endpoint (requires CSRF token + same-origin)
            no_hdr = client.post("/api/lane/pause", json={"lane": "MCX_CRUDE", "paused": True})
            self.assertEqual(no_hdr.status_code, 403)
            bad_tok = client.post(
                "/api/lane/pause",
                json={"lane": "MCX_CRUDE", "paused": True},
                headers={"X-Titanium-Action": "pause", "X-Titanium-Token": "stale-token", "Origin": "http://localhost"},
            )
            self.assertEqual(bad_tok.status_code, 403)
            ok_pause = client.post(
                "/api/lane/pause",
                json={"lane": "MCX_CRUDE", "paused": True},
                headers={"X-Titanium-Action": "pause", "X-Titanium-Token": csrf_token, "Origin": "http://localhost"},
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
            tok_m = re.search(r'<meta\s+name="mcx-csrf-token"\s+content="([^"]+)"', html)
            assert tok_m is not None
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
            brief_file.write_text("# MCX Quant Brief — 2026-12-11\n\nNet P&L: **+₹12,821**\n", encoding="utf-8")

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

            # 3. Dismiss requires CSRF; once dismissed, unread flips False & file stays on disk
            r_forb = client.post("/api/quant-brief/dismiss", json={"version_key": qb1["version_key"]})
            self.assertEqual(r_forb.status_code, 403)

            r_dis = client.post(
                "/api/quant-brief/dismiss",
                json={"version_key": qb1["version_key"]},
                headers={"X-Titanium-Action": "quant_brief", "X-Titanium-Token": csrf_token, "Origin": "http://localhost"},
            )
            self.assertEqual(r_dis.status_code, 200)
            self.assertTrue(brief_file.is_file())

            st2 = client.get("/api/state").get_json()
            self.assertTrue(st2["quant_brief"]["available"])
            self.assertFalse(st2["quant_brief"]["unread"])

            # 4. Writing a newer brief makes the banner reappear automatically
            newer_file = bdir / "2026-12-12.md"
            newer_file.write_text("# MCX Quant Brief — 2026-12-12\n\nNext session brief.\n", encoding="utf-8")
            st3 = client.get("/api/state").get_json()
            self.assertTrue(st3["quant_brief"]["unread"])
            self.assertEqual(st3["quant_brief"]["date"], "2026-12-12")


if __name__ == "__main__":
    unittest.main()
