"""Focused regression tests for MCX-8501 operational hardening fixes."""

from __future__ import annotations

from datetime import timedelta
import json
from pathlib import Path
import tempfile
import unittest

from core import clock
from dashboard.paper_dashboard import (
    _load_open_shadows_from_file,
    _read_deduped_alerts_tail,
)


class TestOpsHardening(unittest.TestCase):
    def test_load_open_shadows_rejects_stale_prior_day_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            today_iso = clock.today_ist().isoformat()
            stale_day = (clock.today_ist() - timedelta(days=2)).isoformat()
            sample_pos = {
                "shadow_id": "SH1",
                "category": "GHOST",
                "tag": "OVEREXTENDED",
                "lane": "MCX_CRUDE",
                "symbol": "CRUDEOIL",
                "entry_fill": 150.0,
                "opt_risk_pts": 15.0,
                "contract": {
                    "trading_symbol": "CRUDEOIL26DEC6000CE",
                    "side": "CE",
                    "lot_size": 100,
                },
            }
            # Stale prior-day file must return [] even if positions is non-empty
            (rdir / "open_shadows.json").write_text(
                json.dumps({"day": stale_day, "positions": [sample_pos]}),
                encoding="utf-8",
            )
            self.assertEqual(_load_open_shadows_from_file(rdir), [])

            # Same-day file returns the open shadow row
            (rdir / "open_shadows.json").write_text(
                json.dumps({"day": today_iso, "positions": [sample_pos]}),
                encoding="utf-8",
            )
            rows = _load_open_shadows_from_file(rdir)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["shadow_id"], "SH1")

    def test_deduped_alerts_tail_collapses_consecutive_flood(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            apath = Path(td) / "daemon_alerts.jsonl"
            lines = [
                json.dumps(
                    {
                        "ts": "2026-12-11T09:00:00+05:30",
                        "level": "INFO",
                        "title": "Start",
                        "message": "Booted",
                    }
                ),
            ]
            for i in range(50):
                lines.append(
                    json.dumps(
                        {
                            "ts": f"2026-12-11T10:{i:02d}:00+05:30",
                            "level": "ERROR",
                            "title": "MCX Watchdog Error",
                            "message": (
                                "AttributeError: module 'core.clock' has no attribute "
                                "'is_eia_flatten_time'"
                            ),
                        }
                    )
                )
            apath.write_text("\n".join(lines) + "\n", encoding="utf-8")
            deduped = _read_deduped_alerts_tail(apath, limit=10)
            self.assertEqual(len(deduped), 2)
            self.assertEqual(deduped[0]["title"], "MCX Watchdog Error")
            self.assertEqual(deduped[0]["repeat_count"], 50)
            self.assertEqual(deduped[0]["first_ts"], "2026-12-11T10:00:00+05:30")
            self.assertEqual(deduped[1]["title"], "Start")
            self.assertEqual(deduped[1]["repeat_count"], 1)


if __name__ == "__main__":
    unittest.main()
