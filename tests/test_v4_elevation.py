"""v4.0 Elevation Regression Suite — Phases 1, 2, 4, and 5 (zero network calls)."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import date, datetime, timedelta
from email.message import Message
import io
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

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

    def test_applescript_backslash_and_quote_escaping(self) -> None:
        captured = []
        with (
            tempfile.TemporaryDirectory() as td,
            patch.object(dmod.sys, "platform", "darwin"),
            patch.object(
                dmod,
                "spawn_detached_process",
                side_effect=lambda cmd: captured.append(cmd),
            ),
        ):
            dmod.send_desktop_alert(
                r'Title "A"',
                r'Path C:\test "quoted"',
                reports_dir=Path(td),
                notify_os=True,
            )
        self.assertEqual(len(captured), 1)
        script = captured[0][2]
        self.assertIn(r"C:\\test", script)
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
        self.assertEqual(cfg.STRATEGY_VERSION, "v4.3")
        self.assertTrue(cfg.DAEMON_STANDBY_24X7)
        self.assertEqual(cfg.MCX_CRUDE_MORNING_CAP_RS, 60_000.0)
        self.assertEqual(cfg.MCX_NATGAS_MORNING_CAP_RS, 20_000.0)
        # Token expiry countdown at 02:30 IST should be exactly 3600s
        t_before = datetime(2026, 12, 9, 2, 30, 0, tzinfo=clock.IST)
        self.assertEqual(clock.seconds_until_token_expiry(t_before), 3600)
        # At 03:35 IST next expiry is tomorrow 03:30 IST (23h 55m)
        t_after = datetime(2026, 12, 9, 3, 35, 0, tzinfo=clock.IST)
        self.assertEqual(
            clock.seconds_until_token_expiry(t_after), (23 * 3600) + (55 * 60)
        )

    # =========================================================================
    # PHASE 4: 6 MECHANICAL & MEASUREMENT-PARITY FIXES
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

    def test_position_manager_persists_sl_breach_ticks_across_restart(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            pm = PositionManager(reports_dir=rdir)
            # Use CRUDEOIL (opt_stop_confirm_ticks=3) to verify multi-tick breach
            # persistence across restart
            c = m.Contract(
                "CRUDEOIL",
                "MCX_FO",
                "MCX_FO|CRD_PERS",
                "CRUDE6000CE",
                m.Side.CE,
                6000.0,
                date(2026, 12, 29),
                100,
                0.10,
            )
            now = datetime(2026, 12, 9, 18, 30, tzinfo=clock.IST)
            sig = m.Signal(
                "S_PERS",
                m.Lane.MCX_CRUDE,
                "CRUDEOIL",
                "CRUDEOIL",
                m.Side.CE,
                now,
                6000.0,
                20.0,
                "DONCHIAN_5M",
                c,
                100.0,
                0.50,
                10.0,
                5970.0,
            )
            fill = m.FillEvent(
                "O_P",
                "T_P",
                m.Lane.MCX_CRUDE,
                "CRUDEOIL",
                c,
                m.OrderSide.BUY,
                1,
                100.0,
                40.0,
                now,
            )
            pos = pm.open_position(sig, fill)
            # Trigger 1 minor breach tick (CRUDEOIL opt_stop_confirm_ticks=2 -> 1 tick
            # holds & persists)
            self.assertIsNone(
                pm.on_tick(pos.trade_id, 89.90, 5995.0, now + timedelta(seconds=1))
            )
            self.assertEqual(pos.sl_breach_ticks, 1)

            pm2 = PositionManager(reports_dir=rdir)
            self.assertEqual(pm2.load_open_positions(), 1)
            self.assertEqual(pm2.open_positions[pos.trade_id].sl_breach_ticks, 1)

    def test_shadow_lab_hard_profit_target_and_1tick_profit_lock_parity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            lab = ShadowStrategyLab(reports_dir=rdir)
            now = datetime(2026, 12, 9, 10, 30, tzinfo=clock.IST)
            c = m.Contract(
                "ICICIBANK",
                "NSE_FO",
                "NSE_FO|ICICI_SH",
                "ICICI1670PE",
                m.Side.PE,
                1670.0,
                date(2026, 12, 29),
                700,
                0.05,
            )
            q = m.Quote(
                c.instrument_key,
                now,
                25.0,
                24.95,
                25.0,
                bid_depth=(m.DepthLevel(24.95, 2000),),
                ask_depth=(m.DepthLevel(25.0, 2000),),
                delta=-0.45,
            )
            sp = lab.spawn_blocked_ghost(
                "COOLDOWN",
                "NSE_STOCK",
                "ICICIBANK",
                m.Side.PE,
                now,
                1665.0,
                4.0,
                c,
                q,
                now,
            )
            self.assertIsNotNone(sp)
            # Push above target -> EXIT_RUNG3_TARGET (Classic 3-Rung) or
            # EXIT_PROFIT_TARGET (Unified)
            recs1 = lab.on_tick(
                c.instrument_key, 35.0, 1650.0, now + timedelta(seconds=5)
            )
            recs2 = lab.on_tick(
                c.instrument_key, 35.1, 1649.5, now + timedelta(seconds=6)
            )
            recs = recs1 + recs2
            self.assertEqual(len(recs), 1)
            self.assertIn(
                recs[0]["exit_reason"], ("EXIT_RUNG3_TARGET", "EXIT_PROFIT_TARGET")
            )

    def test_5m_clock_guards_fire_without_option_bar_prints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            with patch.object(cfg, "REPORTS_DIR", rdir):
                desk = dmod.ExpansionDaemon(check_env_exists=False)
                now = datetime(2026, 12, 9, 18, 0, tzinfo=clock.IST)
                c = m.Contract(
                    "CRUDEOIL",
                    "MCX_FO",
                    "MCX_FO|CRD_ILLIQ",
                    "CRUDE7600CE",
                    m.Side.CE,
                    7600.0,
                    date(2026, 12, 16),
                    100,
                    0.10,
                )
                q_in = m.Quote(
                    c.instrument_key,
                    now,
                    150.0,
                    149.9,
                    150.0,
                    bid_depth=(m.DepthLevel(149.9, 5),),
                    ask_depth=(m.DepthLevel(150.0, 5),),
                )
                sig = m.Signal(
                    "S_CLK",
                    m.Lane.MCX_CRUDE,
                    "CRUDEOIL",
                    "CRUDEOIL",
                    m.Side.CE,
                    now,
                    7600.0,
                    20.0,
                    "DONCHIAN_5M",
                    c,
                    150.0,
                    0.5,
                    20.0,
                    7572.0,
                )
                fill = desk.execution.submit_paper_order(
                    sig.lane,
                    cfg.PROFILES["CRUDEOIL"],
                    sig.symbol,
                    c,
                    m.OrderSide.BUY,
                    1,
                    q_in,
                    now,
                )
                pos = desk.positions.open_position(sig, fill)
                # Option never prints a 5m bar, only stale-ish/losing quote sits at
                # 142.0
                for step in range(1, cfg.PROFILES["CRUDEOIL"].dead_trade_max_bars + 1):
                    t_step = now + timedelta(minutes=5 * step)
                    desk.md.quotes[c.instrument_key] = m.Quote(
                        c.instrument_key,
                        t_step,
                        142.0,
                        142.0,
                        142.2,
                        bid_depth=(m.DepthLevel(142.0, 5),),
                    )
                    desk._evaluate_5m_clock_guards(t_step)
                self.assertNotIn(pos.trade_id, desk.positions.open_positions)
                self.assertEqual(
                    desk.positions.closed_trades[-1].exit_reason, "EXIT_DEAD_TRADE"
                )

    # =========================================================================
    # PHASE 5: INTERACTIVE 6-TAB DECISION-COCKPIT APIs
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


    def test_entry_lookback_and_lifecycle_telemetry_persisted(self) -> None:
        from dashboard.analytics import generate_daily_quant_brief
        from strategy.strategy_engine import StrategyEngine

        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            md = MarketDataStore()
            res = InstrumentResolver(cache_dir=rdir)
            rm = RiskManager()
            se = StrategyEngine(md, res, rm, reports_dir=rdir)
            pm = PositionManager(reports_dir=rdir)

            t0 = datetime(2026, 12, 16, 18, 0, tzinfo=clock.IST)
            opt_key = "MCX_FO|CRD_OPT_TEL"
            u_key = "MCX_FO|CRD_FUT_TEL"
            c = m.Contract(
                "CRUDEOIL",
                "MCX_FO",
                opt_key,
                "CRUDEOIL 7150 CE 15 JAN 27",
                m.Side.CE,
                7150.0,
                date(2027, 1, 15),
                100,
                0.10,
            )

            # Feed option & underlying ticks at -5m, -3m, -1m, and 0s (entry)
            for mins_ago, opt_px, u_px in (
                (5, 200.0, 7120.0),
                (3, 210.0, 7130.0),
                (1, 220.0, 7140.0),
                (0, 230.0, 7150.0),
            ):
                ts = t0 - timedelta(minutes=mins_ago)
                md.on_tick(
                    m.Quote(
                        opt_key,
                        ts,
                        ltp=opt_px,
                        bid=opt_px - 0.5,
                        ask=opt_px,
                        cp=180.0,
                        atp=205.0,
                        vtt=2500,
                        tbq=400,
                        tsq=200,
                        iv=35.0,
                        delta=0.52,
                        gamma=0.002,
                        vega=4.5,
                        theta=-3.2,
                        session_high=240.0,
                        session_low=190.0,
                        bid_depth=(m.DepthLevel(opt_px - 0.5, 50),),
                        ask_depth=(m.DepthLevel(opt_px, 40),),
                    )
                )
                md.on_tick(
                    m.Quote(
                        u_key,
                        ts,
                        ltp=u_px,
                        bid=u_px,
                        ask=u_px + 1.0,
                        session_high=7160.0,
                        session_low=7100.0,
                    )
                )

            # Direct price_ago verification + zero fabrication when missing
            self.assertEqual(md.price_ago(opt_key, 60.0, now=t0), 220.0)
            self.assertEqual(md.price_ago(opt_key, 180.0, now=t0), 210.0)
            self.assertEqual(md.price_ago(opt_key, 300.0, now=t0), 200.0)
            self.assertIsNone(md.price_ago("MCX_FO|UNKNOWN_KEY", 60.0, now=t0))

            q_now = md.latest_quote(opt_key)
            assert q_now is not None
            telem = se._build_entry_telemetry(
                profile_key="CRUDEOIL",
                symbol="CRUDEOIL",
                side=m.Side.CE,
                underlying_key=u_key,
                fut_key=u_key,
                expiry=c.expiry,
                underlying_ltp=7150.0,
                chosen_contract=c,
                chosen_quote=q_now,
                now=t0,
                atr14=20.0,
                opt_risk_pts=20.0,
            )
            self.assertEqual(telem["opt_px_1m_ago"], 220.0)
            self.assertEqual(telem["opt_px_3m_ago"], 210.0)
            self.assertEqual(telem["opt_px_5m_ago"], 200.0)
            self.assertEqual(telem["opt_drift_5m_pct"], 15.0)
            self.assertEqual(telem["opt_drift_5m_r"], 1.5)
            self.assertEqual(telem["u_drift_1m_atr"], 0.5)
            self.assertEqual(telem["u_drift_3m_atr"], 1.0)
            self.assertEqual(telem["entry_spread_pts"], 0.5)
            self.assertEqual(telem["dte_days"], 30)
            self.assertEqual(telem["opt_delta"], 0.52)
            self.assertEqual(telem["opt_day_range_pos"], 0.8)
            self.assertAlmostEqual(telem["opt_day_chg_pct"], 27.78, places=2)
            self.assertEqual(telem["opt_top5_bid_qty"], 50)
            self.assertEqual(telem["opt_top5_ask_qty"], 40)
            self.assertEqual(telem["opt_vtt"], 2500)
            self.assertEqual(telem["opt_tbq_tsq_ratio"], 2.0)

            # Open with pullback telemetry, advance peak, close with IV shift
            sig = m.Signal(
                "S_TEL",
                m.Lane.MCX_CRUDE,
                "CRUDEOIL",
                "CRUDEOIL",
                m.Side.CE,
                t0,
                7150.0,
                20.0,
                "DONCHIAN_5M",
                c,
                230.0,
                0.52,
                20.0,
                7120.0,
                entry_telemetry=telem,
            )
            fill_in = m.FillEvent(
                "O_IN",
                "T_TEL",
                m.Lane.MCX_CRUDE,
                "CRUDEOIL",
                c,
                m.OrderSide.BUY,
                1,
                225.0,
                40.0,
                t0 + timedelta(seconds=45),
            )
            pos = pm.open_position(
                sig,
                fill_in,
                extra_telemetry={
                    "fill_mode": "PULLBACK_LIMIT",
                    "pullback_wait_sec": 45.0,
                    "pullback_savings_pts": 5.0,
                    "pullback_savings_r": 0.25,
                },
            )
            # Push 2-tick confirmed peak 120s after fill with IV drop 35 -> 31.5 (-10%)
            md.on_tick(
                m.Quote(
                    opt_key,
                    fill_in.fill_ts + timedelta(seconds=120),
                    ltp=245.0,
                    bid=245.0,
                    ask=245.5,
                    iv=31.5,
                )
            )
            pm.on_tick(
                pos.trade_id,
                245.0,
                7180.0,
                fill_in.fill_ts + timedelta(seconds=120),
                opt_micro=md.microstructure(opt_key),
            )
            pm.on_tick(
                pos.trade_id,
                246.0,
                7182.0,
                fill_in.fill_ts + timedelta(seconds=125),
                opt_micro=md.microstructure(opt_key),
            )
            fill_out = m.FillEvent(
                "O_OUT",
                "T_TEL",
                m.Lane.MCX_CRUDE,
                "CRUDEOIL",
                c,
                m.OrderSide.SELL,
                1,
                240.0,
                40.0,
                fill_in.fill_ts + timedelta(seconds=300),
                exit_reason="EXIT_RUNG1_BE",
            )
            closed = pm.close_position(
                pos.trade_id, fill_out, underlying_exit_px=7170.0
            )
            et = closed.entry_telemetry
            self.assertEqual(et["fill_mode"], "PULLBACK_LIMIT")
            self.assertEqual(et["u_exit_price"], 7170.0)
            self.assertEqual(et["u_move_in_trade_atr"], 1.0)
            self.assertEqual(et["pullback_savings_r"], 0.25)
            self.assertEqual(et["time_to_mfe_sec"], 125.0)
            self.assertEqual(et["hold_duration_sec"], 300.0)
            self.assertEqual(et["exit_iv"], 31.5)
            self.assertEqual(et["iv_change_in_trade_pct"], -10.0)
            self.assertGreater(et["giveback_r"], 0.0)

            # Quant Brief should surface the Entry Timing & Telemetry section
            brief = generate_daily_quant_brief(rdir, "2026-12-16", now=t0)
            btxt = brief.read_text(encoding="utf-8")
            self.assertIn("## Entry Timing & Telemetry", btxt)
            self.assertIn("Pre-Entry Option Drift", btxt)
            self.assertIn("pullback savings", btxt)


if __name__ == "__main__":
    unittest.main()
