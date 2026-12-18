"""Part A & Part B Neon Hardening, Real-Data Forensics & Plug-and-Play Shadow Tests."""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import tempfile
import unittest

from core import clock
from core import config as cfg
from core.io_utils import append_jsonl_locked, atomic_write_json, atomic_write_text
from dashboard import paper_dashboard
from feed.upstox_broker_api import (
    FUNDS_MAINTENANCE_ERROR_CODE,
    LiveDataUnavailableError,
    UpstoxBrokerAPI,
    is_funds_maintenance_window,
    retry_live_zero_fallback,
)
from shadow.shadow_lab import ShadowStrategyLab

ROOT_DIR = Path(__file__).resolve().parent.parent


class TestNeonHardening(unittest.TestCase):
    def test_real_data_trades_waterfall_and_forensics(self) -> None:
        trades_path = cfg.REPORTS_DIR / "trades.jsonl"
        self.assertTrue(
            trades_path.is_file(), f"Expected real trades.jsonl on disk at {trades_path}"
        )
        rows = [
            json.loads(ln)
            for ln in trades_path.read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        self.assertGreaterEqual(len(rows), 107)

        gross = sum(float(r.get("gross_pnl_inr", 0.0)) for r in rows)
        charges = sum(float(r.get("charges_inr", 0.0)) for r in rows)
        net = sum(float(r.get("net_pnl_inr", 0.0)) for r in rows)
        self.assertAlmostEqual(gross - charges, net, places=2)

        # Verify Green-to-Red >=0.50R reversal forensic detector reproduces real data
        g2r_050 = [
            r
            for r in rows
            if float(r.get("mfe_r", 0.0)) >= 0.50
            and float(r.get("net_pnl_inr", 0.0)) < 0
        ]
        self.assertGreaterEqual(len(g2r_050), 15)

    def test_atomic_writes_and_locked_jsonl_concurrency(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            txt_p = atomic_write_text(base / "ban.txt", "SBIN,HAL\n")
            self.assertEqual(txt_p.read_text(encoding="utf-8"), "SBIN,HAL\n")

            json_p = atomic_write_json(base / "summary.json", {"ok": True, "n": 42})
            self.assertEqual(
                json.loads(json_p.read_text(encoding="utf-8")), {"ok": True, "n": 42}
            )

            # Ensure zero lingering temp files
            self.assertEqual(list(base.glob("*.tmp")), [])

            # Concurrent JSONL appends across 8 threads x 25 lines = 200 intact lines
            jl_path = base / "concurrent.jsonl"
            errors = []

            def _worker(tid: int) -> None:
                try:
                    for i in range(25):
                        append_jsonl_locked(jl_path, {"t": tid, "i": i})
                except Exception as exc:
                    errors.append(exc)

            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(_worker, range(8)))

            self.assertEqual(errors, [])
            lines = jl_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 200)
            parsed = [json.loads(ln) for ln in lines]
            self.assertEqual(len(parsed), 200)

    def test_dashboard_parse_errors_and_ui_spec_cleanliness(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bad_jsonl = Path(td) / "bad.jsonl"
            bad_jsonl.write_text(
                '{"ok": 1}\n{CORRUPT_JSON\n{"ok": 2}\n', encoding="utf-8"
            )
            before = paper_dashboard.get_parse_errors()
            rows = paper_dashboard._read_jsonl_all(bad_jsonl)
            after = paper_dashboard.get_parse_errors()
            self.assertEqual(len(rows), 2)
            self.assertEqual(after, before + 1)

            app = paper_dashboard.create_app(
                lambda: {"execution_mode": "PAPER"}, reports_dir=Path(td)
            )
            client = app.test_client()
            resp = client.get("/health")
            self.assertEqual(resp.status_code, 200)
            body = resp.get_json()
            self.assertIn("parse_errors", body)
            self.assertGreaterEqual(body["parse_errors"], after)

        css = (ROOT_DIR / "dashboard" / "static" / "mcx_dashboard.css").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("@keyframes cardJumpPulse", css)
        self.assertNotIn("animation: cardJumpPulse", css)

        html = (ROOT_DIR / "dashboard" / "templates" / "mcx_dashboard.html").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("<svg", html.lower())
        self.assertNotIn("<canvas", html.lower())

    def test_upstox_broker_api_endpoints_423_guard_and_zero_fallback_retry(
        self,
    ) -> None:
        dt_maint = datetime(2026, 12, 15, 3, 15, tzinfo=clock.IST)
        dt_open = datetime(2026, 12, 15, 9, 30, tzinfo=clock.IST)
        self.assertTrue(is_funds_maintenance_window(dt_maint))
        self.assertFalse(is_funds_maintenance_window(dt_open))

        seen_requests = []

        def _fake_opener(req, _timeout):
            seen_requests.append((req.get_method(), req.full_url))
            return {"status": "success", "data": {"ok": True}}

        sleeps = []
        api = UpstoxBrokerAPI(
            token_provider=lambda: "TEST_TOKEN",
            retry_delay_sec=2.0,
            max_retries=3,
            http_opener=_fake_opener,
            sleep_fn=lambda s: sleeps.append(s),
        )

        # During 00:00-05:30 IST, funds API must short-circuit with 423 Locked guard
        res_maint = api.get_funds_and_margin(now=dt_maint)
        self.assertFalse(res_maint["ok"])
        self.assertTrue(res_maint["maintenance_window"])
        self.assertEqual(res_maint["http_status"], 423)
        self.assertEqual(res_maint["error_code"], FUNDS_MAINTENANCE_ERROR_CODE)
        self.assertEqual(len(seen_requests), 0)

        # Outside maintenance window, all V2/V3 endpoints hit official paths
        res_open = api.get_funds_and_margin(segment="COM", now=dt_open)
        self.assertTrue(res_open["ok"])
        api.get_brokerage("MCX_FO|12345", 1, "I", "BUY", 100.0)
        api.post_margin(
            [
                {
                    "instrument_key": "MCX_FO|12345",
                    "quantity": 1,
                    "transaction_type": "BUY",
                    "product": "I",
                }
            ]
        )
        api.get_market_timings("2026-12-15")
        api.get_market_status("MCX")
        api.get_option_greek(["MCX_FO|12345"])

        urls = [u for _, u in seen_requests]
        self.assertTrue(any("/v3/user/get-funds-and-margin" in u for u in urls))
        self.assertTrue(any("/v2/charges/brokerage" in u for u in urls))
        self.assertTrue(any("/v2/charges/margin" in u for u in urls))
        self.assertTrue(any("/v2/market/timings/2026-12-15" in u for u in urls))
        self.assertTrue(any("/v2/market/status/MCX" in u for u in urls))
        self.assertTrue(any("/v3/market-quote/option-greek" in u for u in urls))

        # Zero-fallback 2-second retry test
        attempts = {"n": 0}
        retry_sleeps = []

        def _always_fail():
            attempts["n"] += 1
            raise ConnectionError("network glitch")

        with self.assertRaises(LiveDataUnavailableError):
            retry_live_zero_fallback(
                _always_fail,
                retry_delay_sec=2.0,
                max_attempts=3,
                sleep_fn=retry_sleeps.append,
            )
        self.assertEqual(attempts["n"], 3)
        self.assertEqual(retry_sleeps, [2.0, 2.0])

    def test_shadow_cartridges_purged_and_discovery_isolated(self) -> None:
        # Legacy shadow cartridges directory and Pillar A code are physically purged.
        self.assertFalse((ROOT_DIR / "shadow" / "cartridges").exists())
        with tempfile.TemporaryDirectory() as td:
            lab = ShadowStrategyLab(reports_dir=Path(td))
            self.assertFalse(hasattr(lab, "_cartridges"))
            self.assertFalse(hasattr(lab, "evaluate_alternative_strategies"))
            self.assertFalse(hasattr(lab, "evaluate_intrabar_ignition"))


if __name__ == "__main__":
    unittest.main()
