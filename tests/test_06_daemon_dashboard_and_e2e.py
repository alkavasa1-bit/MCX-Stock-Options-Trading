"""v4.4 Daemon, Dashboard Flask API, CSRF/Freeze Security & E2E Integration Suite."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from core import clock
from core import config as cfg
from dashboard import analytics
from dashboard.paper_dashboard import _standalone_state_provider, create_app
import daemon


class TestDashboardAPIAndSecurity(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.reports_dir = Path(self._tmp.name)
        self.paused_lanes: dict[str, bool] = {}
        self.flattened: list[str] = []

        def _state_provider() -> dict:
            return {
                "strategy_version": cfg.STRATEGY_VERSION,
                "paper_only_lock": True,
                "execution_mode": "PAPER",
                "ws_connected": True,
                "feed_paused": False,
                "ingress_telemetry": {
                    "stale_tick_drops": 0,
                    "future_tick_drops": 0,
                    "ooo_tick_drops": 0,
                    "seeded_snapshots": 4,
                    "dedup_skipped": 12,
                    "bar_close_late_count": 0,
                    "bar_close_late_post_reconnect": 0,
                },
                "open_positions": {},
                "lanes": {},
            }

        def _pause_handler(lane: str, paused: bool) -> dict:
            self.paused_lanes[lane] = paused
            return {"ok": True, "lane": lane, "paused": paused}

        def _flatten_handler(trade_id: str, reason: str) -> dict:
            self.flattened.append(f"{trade_id}:{reason}")
            return {"ok": True, "trade_id": trade_id, "reason": reason}

        def _flatten_all_handler(reason: str) -> dict:
            self.flattened.append(f"ALL:{reason}")
            return {"ok": True, "count": 0, "reason": reason}

        self.app = create_app(
            state_provider=_state_provider,
            reports_dir=self.reports_dir,
            lane_pause_handler=_pause_handler,
            flatten_handler=_flatten_handler,
            flatten_all_handler=_flatten_all_handler,
            state_lock=threading.RLock(),
        )
        self.client = self.app.test_client()
        self.csrf_token = self.app.dashboard_ctx.csrf_token
        self.auth_headers = {
            "X-Titanium-Token": self.csrf_token,
            "Origin": "http://localhost",
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_health_and_standalone_provider_expose_ingress_telemetry(self) -> None:
        """Bug #7 regression: /health and standalone state provider must expose ingress_telemetry."""
        r = self.client.get("/health")
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertIn("ingress_telemetry", data)
        self.assertEqual(data["ingress_telemetry"]["dedup_skipped"], 12)

        standalone = _standalone_state_provider()
        self.assertIn("ingress_telemetry", standalone)
        self.assertEqual(standalone["strategy_version"], "v4.6")

    def test_read_endpoints_return_200(self) -> None:
        for path in ("/api/state", "/api/advisor", "/api/portfolio", "/api/trades.csv"):
            r = self.client.get(path)
            self.assertEqual(r.status_code, 200, f"GET {path} failed with {r.status_code}")

    def test_csrf_and_origin_enforcement_on_mutations(self) -> None:
        # Missing CSRF token -> 403
        r_no_tok = self.client.post(
            "/api/lane/pause",
            json={"lane": "MCX_CRUDE", "paused": True},
            headers={"Origin": "http://localhost"},
        )
        self.assertEqual(r_no_tok.status_code, 403)

        # Valid CSRF + Origin -> 200
        r_ok = self.client.post(
            "/api/lane/pause",
            json={"lane": "MCX_CRUDE", "paused": True},
            headers=self.auth_headers,
        )
        self.assertEqual(r_ok.status_code, 200)
        self.assertTrue(self.paused_lanes.get("MCX_CRUDE"))

        # Flatten position endpoint with CSRF -> 200
        r_flat = self.client.post(
            "/api/position/flatten",
            json={"trade_id": "T1", "reason": "EXIT_MANUAL"},
            headers=self.auth_headers,
        )
        self.assertEqual(r_flat.status_code, 200)
        self.assertIn("T1:EXIT_MANUAL", self.flattened)

    def test_params_preview_returns_diff_and_hash(self) -> None:
        r = self.client.post(
            "/api/params/preview",
            json={"scalars": {"MAX_CHASE_TICKS": 12}},
            headers=self.auth_headers,
        )
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertTrue(data.get("ok"))
        self.assertIn("preview_hash", data)

    def test_quant_brief_uses_v45_version(self) -> None:
        now = datetime(2026, 12, 22, 23, 45, 0, tzinfo=clock.IST)
        brief_path = analytics.generate_daily_quant_brief(
            reports_dir=self.reports_dir, target_day="2026-12-22", now=now
        )
        self.assertTrue(brief_path.is_file())
        content = brief_path.read_text(encoding="utf-8")
        self.assertIn("v4.6", content)
        self.assertNotIn("v4.3", content)

    def test_advisor_shadow_race_today_and_2w_cumulative(self) -> None:
        from datetime import date
        import json

        shadow_path = self.reports_dir / "shadow_trades.jsonl"
        records = [
            # Pre-window trade (2026-12-20) -> must be excluded from 2-week race
            {
                "trade_id": "pre_win_1",
                "lane": "MCX_CRUDE",
                "exit_time": "2026-12-20T15:00:00+05:30",
                "variants": {
                    "V0_BASELINE": {"exit_reason": "EXIT_RUNG2_FLOOR", "net_pnl_inr": 5000.0},
                    "V1_CLASSIC_3RUNG": {"exit_reason": "EXIT_RUNG2_FLOOR", "net_pnl_inr": 5000.0},
                    "V2_INR_GEAR1_TRAIL": {"exit_reason": "EXIT_GEAR1_TRAIL_FLOOR", "net_pnl_inr": 9000.0},
                    "V3_INR_GEAR2_STEP500": {"exit_reason": "EXIT_GEAR2_STEP_FLOOR", "net_pnl_inr": 9500.0},
                },
            },
            # Day 1 trade (2026-12-22, MCX_CRUDE) -> in 2W cumulative only
            {
                "trade_id": "day1_crude",
                "lane": "MCX_CRUDE",
                "exit_time": "2026-12-22T18:10:00+05:30",
                "variants": {
                    "V0_BASELINE": {"exit_reason": "EXIT_RUNG2_FLOOR", "net_pnl_inr": 2000.0},
                    "V1_CLASSIC_3RUNG": {"exit_reason": "EXIT_RUNG2_FLOOR", "net_pnl_inr": 2000.0},
                    "V2_INR_GEAR1_TRAIL": {"exit_reason": "EXIT_GEAR1_TRAIL_FLOOR", "net_pnl_inr": 2600.0},
                    "V3_INR_GEAR2_STEP500": {"exit_reason": "EXIT_GEAR2_STEP_FLOOR", "net_pnl_inr": 3100.0},
                },
            },
            # Day 2 trade (2026-12-23, NSE_STOCKS) -> in both Today and 2W cumulative
            {
                "trade_id": "day2_stock",
                "lane": "NSE_STOCKS",
                "exit_time": "2026-12-23T14:20:00+05:30",
                "variants": {
                    "V0_BASELINE": {"exit_reason": "EXIT_RUNG2_FLOOR", "net_pnl_inr": 1500.0},
                    "V1_CLASSIC_3RUNG": {"exit_reason": "EXIT_RUNG2_FLOOR", "net_pnl_inr": 1500.0},
                    "V2_INR_GEAR1_TRAIL": {"exit_reason": "EXIT_GEAR1_TRAIL_FLOOR", "net_pnl_inr": 1900.0},
                    "V3_INR_GEAR2_STEP500": {"exit_reason": "EXIT_GEAR2_STEP_FLOOR", "net_pnl_inr": 2400.0},
                },
            },
        ]
        shadow_path.write_text(
            "\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8"
        )

        with patch.object(clock, "today_ist", return_value=date(2026, 12, 23)):
            r_all = self.client.get("/api/advisor")
            self.assertEqual(r_all.status_code, 200)
            race = r_all.get_json()["shadow_race"]
            self.assertEqual(race["day_num"], 2)
            self.assertEqual(race["start_date"], "2026-12-22")
            self.assertEqual(race["end_date"], "2027-01-05")
            self.assertEqual(race["leader_id"], "V3_INR_GEAR2_STEP500")
            self.assertEqual(race["leader_delta_inr"], 2000.0)

            by_id = {v["id"]: v for v in race["variants"]}
            self.assertEqual(list(by_id.keys()), ["V0_BASELINE", "V2_INR_GEAR1_TRAIL", "V3_INR_GEAR2_STEP500"])
            self.assertEqual(by_id["V0_BASELINE"]["today_trades"], 1)
            self.assertEqual(by_id["V0_BASELINE"]["today_net_pnl_inr"], 1500.0)
            self.assertEqual(by_id["V0_BASELINE"]["trades"], 2)
            self.assertEqual(by_id["V0_BASELINE"]["net_pnl_inr"], 3500.0)
            self.assertEqual(by_id["V2_INR_GEAR1_TRAIL"]["today_delta_vs_live_inr"], 400.0)
            self.assertEqual(by_id["V2_INR_GEAR1_TRAIL"]["delta_vs_live_inr"], 1000.0)
            self.assertEqual(by_id["V3_INR_GEAR2_STEP500"]["today_delta_vs_live_inr"], 900.0)
            self.assertEqual(by_id["V3_INR_GEAR2_STEP500"]["delta_vs_live_inr"], 2000.0)

            r_lane = self.client.get("/api/advisor?lane=MCX_CRUDE")
            self.assertEqual(r_lane.status_code, 200)
            crude_race = r_lane.get_json()["shadow_race"]
            self.assertEqual(crude_race["lane"], "MCX_CRUDE")
            c_by_id = {v["id"]: v for v in crude_race["variants"]}
            self.assertEqual(c_by_id["V3_INR_GEAR2_STEP500"]["today_trades"], 0)
            self.assertEqual(c_by_id["V3_INR_GEAR2_STEP500"]["trades"], 1)
            self.assertEqual(c_by_id["V3_INR_GEAR2_STEP500"]["delta_vs_live_inr"], 1100.0)


class TestExpansionDaemonWiring(unittest.TestCase):
    def test_daemon_state_and_5m_clock_guards_pass_now(self) -> None:
        """Bug #7 regression: _build_dashboard_state_unlocked exposes ingress_telemetry and _evaluate_5m_clock_guards passes now=now."""
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            with patch.object(cfg, "REPORTS_DIR", rdir), patch.object(
                cfg, "CACHE_DIR", rdir / "cache"
            ), patch.object(cfg, "CHECKPOINTS_DIR", rdir / "checkpoints"):
                d = daemon.ExpansionDaemon(check_env_exists=False)
                st = d._build_dashboard_state_unlocked()
                self.assertEqual(st["strategy_version"], "v4.6")
                self.assertTrue(st["paper_only_lock"])
                self.assertIn("ingress_telemetry", st)

                # Calling _evaluate_5m_clock_guards with explicit now runs cleanly
                now = datetime(2026, 12, 22, 16, 5, 1, tzinfo=clock.IST)
                d._evaluate_5m_clock_guards(now)


if __name__ == "__main__":
    unittest.main()
