"""v4.7 Daemon, Upstox API Wiring, Dashboard Flask API & Security Integration Suite."""

from __future__ import annotations

from datetime import date, datetime
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from core import clock
from core import config as cfg
from core import models as m
from dashboard import analytics
from dashboard.paper_dashboard import _build_shadow_race_specs, _standalone_state_provider, create_app
import daemon
from feed.upstox_broker_api import BrokerForbiddenError
from tests._helpers import mk_contract, mk_fill, mk_signal


class TestDashboardAPIAndSecurity(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.reports_dir = Path(self._tmp.name)
        self.paused_lanes: dict[str, bool] = {}
        self.flattened: list[str] = []

        def _state_provider() -> dict:
            return {
                "strategy_version": cfg.STRATEGY_VERSION,
                "ws_connected": True,
                "feed_paused": False,
                "ingress_telemetry": {"dedup_skipped": 12},
                "open_positions": {},
                "lanes": {},
            }

        self.app = create_app(
            state_provider=_state_provider,
            reports_dir=self.reports_dir,
            lane_pause_handler=lambda lane, paused: (self.paused_lanes.__setitem__(lane, paused) or {"ok": True, "lane": lane, "paused": paused}),
            flatten_handler=lambda tid, rsn: (self.flattened.append(f"{tid}:{rsn}") or {"ok": True, "trade_id": tid, "reason": rsn}),
            flatten_all_handler=lambda rsn: (self.flattened.append(f"ALL:{rsn}") or {"ok": True, "count": 0, "reason": rsn}),
            state_lock=threading.RLock(),
        )
        self.client = self.app.test_client()
        self.auth_headers = {
            "X-Titanium-Token": self.app.dashboard_ctx.csrf_token,
            "Origin": "http://localhost",
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_health_read_endpoints_csrf_and_quant_brief(self) -> None:
        r_health = self.client.get("/health")
        self.assertEqual(r_health.status_code, 200)
        self.assertEqual(r_health.get_json()["ingress_telemetry"]["dedup_skipped"], 12)
        self.assertEqual(_standalone_state_provider()["strategy_version"], "v4.7")

        r_idx = self.client.get("/")
        self.assertEqual(r_idx.status_code, 200)
        html = r_idx.get_data(as_text=True)
        self.assertIn(cfg.STRATEGY_VERSION, html)
        for stale in ("v4.4", "₹9,000", "wb-targets"):
            self.assertNotIn(stale, html)

        params_res = self.client.get("/api/params").get_json()
        self.assertIn("MAX_FRICTION_TOTAL_R", params_res["scalars"])
        self.assertNotIn("symbol_hard_target_pts", params_res)

        for path in ("/api/state", "/api/advisor", "/api/portfolio", "/api/trades.csv"):
            self.assertEqual(self.client.get(path).status_code, 200, f"GET {path}")

        # Missing CSRF -> 403; valid CSRF -> 200
        self.assertEqual(self.client.post("/api/lane/pause", json={"lane": "MCX_CRUDE", "paused": True}, headers={"Origin": "http://localhost"}).status_code, 403)
        self.assertEqual(self.client.post("/api/lane/pause", json={"lane": "MCX_CRUDE", "paused": True}, headers=self.auth_headers).status_code, 200)
        self.assertTrue(self.paused_lanes.get("MCX_CRUDE"))
        self.assertEqual(self.client.post("/api/position/flatten", json={"trade_id": "T1", "reason": "EXIT_MANUAL"}, headers=self.auth_headers).status_code, 200)
        self.assertIn("T1:EXIT_MANUAL", self.flattened)

        r_prev = self.client.post("/api/params/preview", json={"scalars": {"MAX_CHASE_TICKS": 12}}, headers=self.auth_headers)
        self.assertTrue(r_prev.status_code == 200 and "preview_hash" in r_prev.get_json())

        brief = analytics.generate_daily_quant_brief(reports_dir=self.reports_dir, target_day="2026-12-22", now=datetime(2026, 12, 22, 23, 45, tzinfo=clock.IST))
        self.assertIn("v4.7", brief.read_text(encoding="utf-8"))

    def test_advisor_shadow_race_window_and_specs(self) -> None:
        spec_names = [s[0] for s in _build_shadow_race_specs()]
        self.assertIn("V0_BASELINE", spec_names)
        for v in cfg.SHADOW_VARIANTS:
            if v != "V1_CLASSIC_3RUNG":
                self.assertIn(v, spec_names)

        def _rec(tid: str, lane: str, exit_time: str, v0: float, v2: float, v3: float) -> dict:
            return {
                "trade_id": tid,
                "lane": lane,
                "exit_time": exit_time,
                "variants": {
                    "V0_BASELINE": {"exit_reason": "EXIT_RUNG2_FLOOR", "net_pnl_inr": v0},
                    "V1_CLASSIC_3RUNG": {"exit_reason": "EXIT_RUNG2_FLOOR", "net_pnl_inr": v0},
                    "V2_INR_GEAR1_TRAIL": {"exit_reason": "EXIT_GEAR1_TRAIL_FLOOR", "net_pnl_inr": v2},
                    "V3_INR_GEAR2_STEP500": {"exit_reason": "EXIT_GEAR2_STEP_FLOOR", "net_pnl_inr": v3},
                },
            }

        censored_base_rec = {
            "trade_id": "day2_censored_base",
            "lane": "MCX_CRUDE",
            "exit_time": "2026-12-23T19:00:00+05:30",
            "variants": {
                "V0_BASELINE": {"exit_reason": "MARK_AT_BASE_EXIT", "net_pnl_inr": 0.0},
                "V2_INR_GEAR1_TRAIL": {"exit_reason": "EXIT_GEAR1_TRAIL_FLOOR", "net_pnl_inr": 9999.0},
                "V3_INR_GEAR2_STEP500": {"exit_reason": "EXIT_GEAR2_STEP_FLOOR", "net_pnl_inr": 9999.0},
            },
        }
        records = [
            _rec("pre_win_1", "MCX_CRUDE", "2026-12-20T15:00:00+05:30", 5000.0, 9000.0, 9500.0),
            _rec("day1_crude", "MCX_CRUDE", "2026-12-22T18:10:00+05:30", 2000.0, 2600.0, 3100.0),
            _rec("day2_stock", "NSE_STOCKS", "2026-12-23T14:20:00+05:30", 1500.0, 1900.0, 2400.0),
            censored_base_rec,
        ]
        (self.reports_dir / "shadow_trades.jsonl").write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

        with patch.object(clock, "today_ist", return_value=date(2026, 12, 23)):
            race = self.client.get("/api/advisor").get_json()["shadow_race"]
            self.assertEqual((race["day_num"], race["leader_id"], race["leader_delta_inr"]), (2, "V3_INR_GEAR2_STEP500", 2000.0))
            by_id = {v["id"]: v for v in race["variants"]}
            self.assertEqual((by_id["V0_BASELINE"]["today_net_pnl_inr"], by_id["V0_BASELINE"]["net_pnl_inr"]), (1500.0, 3500.0))
            self.assertEqual((by_id["V3_INR_GEAR2_STEP500"]["delta_vs_live_inr"], by_id["V3_INR_GEAR2_STEP500"]["censored"]), (2000.0, 1))

            crude_race = self.client.get("/api/advisor?lane=MCX_CRUDE").get_json()["shadow_race"]
            c_by_id = {v["id"]: v for v in crude_race["variants"]}
            self.assertEqual((c_by_id["V3_INR_GEAR2_STEP500"]["today_trades"], c_by_id["V3_INR_GEAR2_STEP500"]["delta_vs_live_inr"]), (0, 1100.0))


class TestExpansionDaemonWiring(unittest.TestCase):
    def test_daemon_upstox_wiring_brokerage_cache_and_eod_flatten(self) -> None:
        """Verifies read-only Upstox broker wiring, brokerage 403 circuit, and MCX EOD force_mark=True."""
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            with patch.object(cfg, "REPORTS_DIR", rdir), patch.object(cfg, "CACHE_DIR", rdir / "cache"), patch.object(cfg, "CHECKPOINTS_DIR", rdir / "checkpoints"):
                d = daemon.ExpansionDaemon(check_env_exists=False)
                self.assertIs(d.strategy.broker_api, d.broker_api)
                self.assertIsNotNone(d.execution._brokerage_fn)
                self.assertFalse(hasattr(d, "check_pre_trade_margin_and_greeks"))
                self.assertFalse(hasattr(d.broker_api, "post_margin"))
                self.assertFalse(hasattr(d.broker_api, "get_funds_and_margin"))

                st = d._build_dashboard_state_unlocked()
                self.assertEqual(st["strategy_version"], "v4.7")
                self.assertIn("ingress_telemetry", st)

                now = datetime(2026, 12, 22, 23, 41, 0, tzinfo=clock.IST)
                d._evaluate_5m_clock_guards(now)

                c = mk_contract("CRUDEOIL", "MCX_FO|CRUDE_6000CE", 6000.0, lot_size=100, exchange="MCX_FO")
                sig = mk_signal("CRUDEOIL", m.Lane.MCX_CRUDE, "CRUDEOIL", 150.5, 10.0, 6000.0, 5980.0, now, contract=c)

                # 2. _get_brokerage_charges caches and circuit-breaks on 403
                with patch.object(d.broker_api, "get_brokerage", return_value={"status": "success", "data": {"charges": {"total": 41.25}}}) as mock_brk:
                    self.assertEqual(d._get_brokerage_charges(c, "BUY", 2, 150.5), 41.25)
                    self.assertEqual(d._get_brokerage_charges(c, "BUY", 2, 150.5), 41.25)
                    self.assertEqual(mock_brk.call_count, 1)

                with patch.object(d.broker_api, "get_brokerage", side_effect=BrokerForbiddenError("403")):
                    self.assertIsNone(d._get_brokerage_charges(c, "SELL", 2, 155.0))
                    self.assertTrue(d._brokerage_forbidden)

                # 3. MCX EOD flatten closes open primary MCX position with force_mark=True
                pos = d.positions.open_position(sig, mk_fill(sig, 150.5, "O1", charges_inr=41.25))
                exited: list = []
                with patch.object(d, "_execute_exit", side_effect=lambda tid, rsn, dt, force_mark=False: exited.append((tid, rsn, force_mark))):
                    d._run_watchdog_clock_exits(now, now.date().isoformat(), 2341)
                self.assertIn((pos.trade_id, "EXIT_EOD", True), exited)

    def test_phase3_backend_authority_state_and_trade_metrics(self) -> None:
        from core.io_utils import build_state_snapshot_tail
        from dashboard.analytics import compute_trade_giveback
        from dashboard.paper_dashboard import create_app

        gb_hi = compute_trade_giveback(2.0, 1.0, 2000.0, 2000.0)
        self.assertEqual(gb_hi["capture_pct"], 50.0)
        gb_lo = compute_trade_giveback(0.02, 0.01, 20.0, 2000.0)
        self.assertIsNone(gb_lo["capture_pct"])

        snap = build_state_snapshot_tail(
            [
                {
                    "trade_id": "T1",
                    "unrealized_inr": 1500.0,
                    "net_unrealized_inr": 1450.0,
                    "open_risk_inr": 2050.0,
                    "entry_charges_inr": 50.0,
                }
            ],
            [{"shadow_id": "S1", "unrealized_inr": -300.0}],
            {},
            cfg,
        )
        self.assertEqual(snap["total_unrealized_inr"], 1500.0)
        self.assertEqual(snap["total_net_unrealized_inr"], 1450.0)
        self.assertEqual(snap["total_shadow_unrealized_inr"], -300.0)
        self.assertEqual(snap["total_open_risk_inr"], 2050.0)

        t_row = {
            "trade_id": "T_P3_1",
            "lane": "MCX_CRUDE",
            "symbol": "CRUDEOIL",
            "trading_symbol": "CRUDEOIL26DEC6000CE",
            "side": "CE",
            "setup_reason": "ORB_PULLBACK",
            "lots": 1,
            "lot_size": 100,
            "initial_opt_risk_pts": 20.0,
            "entry_ts": "2026-12-22T15:00:00+05:30",
            "exit_ts": "2026-12-22T15:25:00+05:30",
            "entry_fill": 100.0,
            "exit_fill": 120.5,
            "charges_inr": 50.0,
            "gross_pnl_inr": 2050.0,
            "net_pnl_inr": 2000.0,
            "net_r": 1.0,
            "mfe_r": 2.0,
            "mae_r": -0.25,
            "bars_held": 5,
            "exit_reason": "EXIT_RUNG2_FLOOR",
            "exit_stage": "RUNG2_LOCKED",
            "strategy_version": "v4.7",
        }
        with tempfile.TemporaryDirectory() as tmp:
            rdir = Path(tmp)
            (rdir / "trades.jsonl").write_text(json.dumps(t_row) + "\n", encoding="utf-8")

            app = create_app(
                state_provider=lambda: {
                    "open_positions": [
                        {
                            "trade_id": "T_OPEN_1",
                            "lane": "MCX_CRUDE",
                            "symbol": "CRUDEOIL",
                            "trading_symbol": "CRUDEOIL26DEC6100CE",
                            "side": "CE",
                            "lots": 1,
                            "lot_size": 100,
                            "entry_fill": 100.0,
                            "current_opt_sl": 80.0,
                            "position_1r_inr": 2000.0,
                            "unrealized_inr": 600.0,
                            "entry_charges_inr": 50.0,
                        }
                    ],
                    "open_shadows": [],
                },
                reports_dir=rdir,
            )
            client = app.test_client()
            st = client.get("/api/state").get_json()
            self.assertEqual(st["total_unrealized_inr"], 600.0)
            self.assertEqual(st["total_net_unrealized_inr"], 550.0)
            self.assertEqual(st["total_open_risk_inr"], 2050.0)

            trades_resp = client.get("/api/trades").get_json()
            tr = trades_resp[0]
            self.assertEqual(tr["position_1r_inr"], 2000.0)
            self.assertEqual(tr["capture_pct"], 50.0)
            self.assertEqual(tr["mfe_inr"], 4000.0)
            self.assertEqual(tr["mae_inr"], -500.0)

            detail_resp = client.get("/api/trade/T_P3_1").get_json()
            self.assertEqual(detail_resp["trade"]["capture_pct"], 50.0)
            self.assertEqual(detail_resp["trade"]["position_1r_inr"], 2000.0)


if __name__ == "__main__":
    unittest.main()
