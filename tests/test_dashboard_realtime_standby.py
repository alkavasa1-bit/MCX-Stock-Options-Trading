"""Tests for adaptive realtime (market hours) vs. minimal-resource standby (off-hours)
MCX dashboard updates.
"""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Dict

from dashboard import paper_dashboard as pdash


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


if __name__ == "__main__":
    unittest.main()
