"""Standalone read-only reproduction suite for Audit_2026-12-15.md (DEFECT-01 ..
DEFECT-22).

Compatible with both `pytest tests/test_audit_2026_12_15_repro.py -v --tb=short` and
`.venv/bin/python -m unittest tests/test_audit_2026_12_15_repro.py -v`.

Each test asserts the *correct* expected invariant:
- FAIL  => Defect is 100% reproduced on current production code.
- PASS  => Defect did not reproduce (guarded or false positive).
- ERROR => Test harness bug (must be zero).

Strictly isolated: uses tempfile.TemporaryDirectory(), unittest.mock.patch, and Flask
test_client(); mutates zero production files, configs, reports/, cache/, or existing
tests.
"""

from __future__ import annotations

import ast
import asyncio
from datetime import date, datetime, timedelta, timezone
import io
import json
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Any, Dict, List
import unittest
from unittest.mock import patch
import urllib.request

from core import clock
from core import config as cfg
from core import models as m
import daemon as dm
import dashboard.analytics as analytics
from dashboard.filter_governance import load_experiments
import dashboard.paper_dashboard as pdash
from execution.execution_engine import book_price, round_to_tick
from execution.position_manager import PositionManager
from feed.instrument_resolver import InstrumentResolver
from feed.market_data import MarketDataStore
from feed.upstox_broker_api import UpstoxBrokerAPI
from feed.v3_feed import UpstoxV3FeedClient
from shadow.shadow_evaluator import _PendingExitVariant
from shadow.shadow_lab import ShadowPosition, ShadowStrategyLab

ROOT_DIR = Path(__file__).resolve().parent.parent


def _sample_contract(
    *,
    symbol: str = "CRUDEOIL",
    exchange: str = "MCX_FO",
    key: str = "MCX_FO|OPT_TEST",
    tsym: str = "CRUDEOIL 26APR 6000 CE",
    side: m.Side = m.Side.CE,
    lot_size: int = 100,
    tick_size: float = 0.05,
) -> m.Contract:
    return m.Contract(
        symbol=symbol,
        exchange=exchange,
        instrument_key=key,
        trading_symbol=tsym,
        side=side,
        strike=6000.0,
        expiry=date(2026, 4, 20),
        lot_size=lot_size,
        tick_size=tick_size,
        freeze_qty=0,
    )


def _sample_signal_and_fill(
    now: datetime,
    *,
    contract: m.Contract | None = None,
    entry_fill: float = 100.0,
    opt_risk_pts: float = 20.0,
    underlying_price: float = 6050.0,
    underlying_sl: float = 6000.0,
) -> tuple[m.Signal, m.FillEvent]:
    c = contract or _sample_contract()
    sig = m.Signal(
        signal_id="SIG_TEST_01",
        lane=m.Lane.MCX_CRUDE,
        profile_key="CRUDEOIL",
        symbol=c.symbol,
        side=c.side,
        bar_ts=now,
        underlying_price=underlying_price,
        atr_value=30.0,
        setup_reason="DONCHIAN_5M",
        contract=c,
        signal_ask=entry_fill,
        delta_used=0.5,
        opt_risk_pts=opt_risk_pts,
        underlying_sl=underlying_sl,
    )
    fill = m.FillEvent(
        order_id="ORD_OPEN_01",
        client_tag="TEST_OPEN",
        lane=m.Lane.MCX_CRUDE,
        symbol=c.symbol,
        contract=c,
        order_side=m.OrderSide.BUY,
        filled_lots=1,
        fill_price=entry_fill,
        charges_inr=40.0,
        fill_ts=now,
    )
    return sig, fill


class TestAudit20261215Repro(unittest.TestCase):
    # -------------------------------------------------------------------------
    # DEFECT-01: PositionManager.close_position crash consistency
    # -------------------------------------------------------------------------
    def test_defect_01_close_position_crash_consistency(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            now = datetime(2026, 4, 15, 11, 0, tzinfo=clock.IST)
            pm = PositionManager(reports_dir=tmp_path)
            sig, fill = _sample_signal_and_fill(now)
            pos = pm.open_position(sig, fill)

            exit_fill = m.FillEvent(
                order_id="ORD_EXIT_01",
                client_tag="TEST_EXIT",
                lane=pos.lane,
                symbol=pos.symbol,
                contract=pos.contract,
                order_side=m.OrderSide.SELL,
                filled_lots=pos.lots,
                fill_price=110.0,
                charges_inr=40.0,
                fill_ts=now + timedelta(minutes=5),
                is_exit=True,
                exit_reason="EXIT_TARGET",
            )

            with patch.object(
                pm,
                "_append_closed_trade",
                side_effect=OSError("Simulated crash before trades.jsonl"),
            ):
                with self.assertRaises(OSError):
                    pm.close_position(pos.trade_id, exit_fill)

            persisted = json.loads(
                (tmp_path / "open_positions.json").read_text(encoding="utf-8")
            )
            self.assertIn(
                pos.trade_id,
                persisted,
                "DEFECT-01: close_position() erased open_positions.json BEFORE "
                "appending to trades.jsonl; "
                "crash between them drops the trade from both stores.",
            )

    # -------------------------------------------------------------------------
    # DEFECT-02: InstrumentResolver.refresh_bod_master poisons cache before validation
    # -------------------------------------------------------------------------
    def test_defect_02_bod_master_validates_before_persisting(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            resolver = InstrumentResolver(cache_dir=tmp_path)
            today = date(2026, 4, 15)

            with patch.object(
                urllib.request,
                "urlopen",
                return_value=io.BytesIO(b"NOT_VALID_GZIP_BYTES"),
            ):
                with self.assertRaises(RuntimeError):
                    resolver.refresh_bod_master(today=today)

            cache_file = tmp_path / f"bod_complete_{today.isoformat()}.json.gz"
            self.assertFalse(
                cache_file.exists(),
                "DEFECT-02: refresh_bod_master() persisted unvalidated corrupt bytes "
                f"to {cache_file.name} "
                "before verifying gzip/JSON integrity.",
            )

    # -------------------------------------------------------------------------
    # DEFECT-03: _render_updated_params_source accepts non-finite floats (nan/inf)
    # -------------------------------------------------------------------------
    def test_defect_03_params_renderer_rejects_non_finite_floats(self) -> None:
        orig_src = (ROOT_DIR / "trading_params.py").read_text(encoding="utf-8")
        with self.assertRaises(
            ValueError,
            msg= (
                "DEFECT-03: _render_updated_params_source() accepted float('nan') and "
                "passed ast.parse() as identifier 'nan'."
            ),
        ):
            pdash._render_updated_params_source(
                orig_src, {"scalars": {"OPT_STOP_DEEP_BREACH_R": float("nan")}}
            )

    # -------------------------------------------------------------------------
    # DEFECT-04: Snapshot quote (is_snapshot=True) must not update feed.last_tick_ts
    # -------------------------------------------------------------------------
    def test_defect_04_snapshot_quote_must_not_reset_last_tick_ts(self) -> None:
        q: asyncio.Queue = asyncio.Queue()
        feed = UpstoxV3FeedClient(q)
        snap_ts = datetime(2026, 4, 15, 11, 0, tzinfo=clock.IST)
        snap_quote = m.Quote(
            instrument_key="MCX_FO|CRUDE_FUT",
            ts=snap_ts,
            ltp=6000.0,
            bid=5999.0,
            ask=6001.0,
            is_snapshot=True,
        )

        class _FakeWS:
            def __init__(self) -> None:
                self._sent = False

            async def send(self, _payload: bytes) -> None:
                return None

            async def close(self) -> None:
                return None

            async def ping(self):
                return asyncio.sleep(0)

            async def recv(self) -> bytes:
                if not self._sent:
                    self._sent = True
                    return b"FAKE_SNAPSHOT_FRAME"
                feed.request_stop()
                raise asyncio.TimeoutError()

        class _FakeConnectCM:
            async def __aenter__(self):
                return _FakeWS()

            async def __aexit__(self, *args):
                return False

        import websockets

        with (
            patch.object(
                feed, "_authorize_ws_url", return_value="wss://fake.local/feed"
            ),
            patch.object(feed, "decode_protobuf_frame", return_value=[snap_quote]),
            patch.object(websockets, "connect", return_value=_FakeConnectCM()),
        ):
            asyncio.run(feed.run_forever(lambda: True))

        self.assertIsNone(
            feed.last_tick_ts,
            "DEFECT-04: Reconnect initial_feed snapshot (is_snapshot=True) overwrote "
            "feed.last_tick_ts, "
            "defeating the 30s feed-stale circuit breaker.",
        )

    # -------------------------------------------------------------------------
    # DEFECT-05: Future-timestamped quote poisons MarketDataStore._last_quote
    # -------------------------------------------------------------------------
    def test_defect_05_future_timestamp_quote_must_not_poison_store(self) -> None:
        store = MarketDataStore()
        key = "MCX_FO|CRUDE_FUT"
        t0 = datetime(2026, 4, 15, 11, 0, 0, tzinfo=clock.IST)

        store.on_tick(
            m.Quote(instrument_key=key, ts=t0, ltp=6000.0, bid=5999.0, ask=6001.0)
        )
        store.on_tick(
            m.Quote(
                instrument_key=key,
                ts=t0 + timedelta(minutes=30),
                ltp=6050.0,
                bid=6049.0,
                ask=6051.0,
            )
        )
        store.on_tick(
            m.Quote(
                instrument_key=key,
                ts=t0 + timedelta(seconds=5),
                ltp=6002.0,
                bid=6001.0,
                ask=6003.0,
            )
        )

        latest = store.latest_quote(key)
        if latest is None:
            self.fail("expected latest quote")
        self.assertAlmostEqual(
            latest.ltp,
            6002.0,
            places=4,
            msg=(
                f"DEFECT-05: Future-timestamped quote poisoned _last_quote[{key}].ts; "
                "subsequent valid tick (ltp=6002.0) was dropped "
                f"(latest.ltp={latest.ltp})."
            ),
        )

    # -------------------------------------------------------------------------
    # DEFECT-06: Checkpoint rollback leaves active filter experiments stuck
    # -------------------------------------------------------------------------
    def test_defect_06_checkpoint_rollback_reconciles_active_experiments(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            fake_root = tmp_path / "repo"
            rdir = tmp_path / "reports"
            cp_dir = fake_root / "checkpoints" / "params_history"
            cp_dir.mkdir(parents=True, exist_ok=True)
            rdir.mkdir(parents=True, exist_ok=True)

            orig_params_src = (ROOT_DIR / "trading_params.py").read_text(
                encoding="utf-8"
            )
            (fake_root / "trading_params.py").write_text(
                orig_params_src, encoding="utf-8"
            )
            backup_rel = "checkpoints/params_history/trading_params_20260415_110000.py"
            (fake_root / backup_rel).write_text(orig_params_src, encoding="utf-8")

            (rdir / "checkpoints.jsonl").write_text(
                json.dumps(
                    {
                        "id": "20260415_110000",
                        "ts": "2026-04-15T11:00:00+05:30",
                        "version": cfg.STRATEGY_VERSION,
                        "note": "test cp",
                        "backup_file": backup_rel,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            (rdir / "filter_experiments.json").write_text(
                json.dumps(
                    {
                        "active": {
                            "GLOBAL::TEST_FILTER": {
                                "id": "EXP_001",
                                "filter_name": "TEST_FILTER",
                                "scope": "GLOBAL",
                                "old_mode": "LIVE",
                                "new_mode": "SHADOW",
                                "started_at": "2026-04-15T11:00:00+05:30",
                                "checkpoint_id": "20260415_110000",
                            }
                        },
                        "history": [],
                    }
                ),
                encoding="utf-8",
            )

            with (
                patch.object(pdash, "PKG_DIR", fake_root),
                patch.object(cfg, "CHECKPOINTS_DIR", cp_dir),
                patch.object(cfg, "CODE_FREEZE_UNTIL", ""),
                patch.object(cfg, "reload_params", lambda: None),
                patch.object(cfg, "validate_config", lambda *_a, **_k: None),
                patch.object(pdash, "_check_csrf", lambda _tok, _act="": None),
            ):
                app = pdash.create_app(lambda: {}, reports_dir=rdir)
                client = app.test_client()
                resp = client.post(
                    "/api/checkpoints/rollback", json={"id": "20260415_110000"}
                )
                self.assertEqual(resp.status_code, 200)

            exp_after = load_experiments(rdir)
            self.assertFalse(
                exp_after.get("active"),
                "DEFECT-06: api_checkpoints_rollback() restored trading_params.py "
                "without reconciling "
                "filter_experiments.json, leaving active experiments stuck.",
            )

    # -------------------------------------------------------------------------
    # DEFECT-07: mcx_dashboard.js calls undefined loadState() on experiment graduation
    # -------------------------------------------------------------------------
    def test_defect_07_dashboard_js_graduate_handler_uses_defined_function(
        self,
    ) -> None:
        js_src = (ROOT_DIR / "dashboard" / "static" / "mcx_dashboard.js").read_text(
            encoding="utf-8"
        )
        grad_idx = js_src.find("/api/experiments/graduate")
        self.assertNotEqual(
            grad_idx,
            -1,
            "Could not locate /api/experiments/graduate in mcx_dashboard.js",
        )
        handler_snippet = js_src[grad_idx : grad_idx + 800]

        if "loadState(" in handler_snippet:
            defined = bool(
                re.search(
                    r"\b(?:async\s+)?function\s+loadState\s*\(|\b(?:const|let|var)\s+loadState\s*=",
                    js_src,
                )
            )
            self.assertTrue(
                defined,
                "DEFECT-07: /api/experiments/graduate handler calls loadState(), "
                "which is never defined in dashboard/static/mcx_dashboard.js (actual "
                "function is refreshOnce).",
            )

    # -------------------------------------------------------------------------
    # DEFECT-08: _restore_risk_from_trades_ledger wipes manual lane pause state
    # -------------------------------------------------------------------------
    def test_defect_08_restore_risk_preserves_manual_lane_pause(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            rdir = tmp_path / "reports"
            cdir = tmp_path / "cache"
            with (
                patch.object(cfg, "REPORTS_DIR", rdir),
                patch.object(cfg, "CACHE_DIR", cdir),
                patch.object(
                    dm, "send_desktop_alert", lambda *a, **k: tmp_path / "alerts.jsonl"
                ),
            ):
                daemon = dm.ExpansionDaemon(check_env_exists=False)
                (rdir / "trades.jsonl").write_text("", encoding="utf-8")

                res = daemon.toggle_lane_pause("MCX_CRUDE", True)
                self.assertTrue(res["ok"])
                self.assertTrue(daemon.risk.is_lane_paused("MCX_CRUDE"))

                daemon._restore_risk_from_trades_ledger("2026-04-15")
                self.assertTrue(
                    daemon.risk.is_lane_paused("MCX_CRUDE"),
                    "DEFECT-08: _restore_risk_from_trades_ledger() replaced self.risk "
                    "= RiskManager() "
                    "without preserving _manual_lane_paused, silently unpausing "
                    "MCX_CRUDE.",
                )

    # -------------------------------------------------------------------------
    # DEFECT-09: decode_protobuf_frame crashes on malformed binary frame
    # -------------------------------------------------------------------------
    def test_defect_09_decode_protobuf_frame_handles_malformed_bytes(self) -> None:
        client = UpstoxV3FeedClient(asyncio.Queue())
        malformed = b"\x08" + (b"\x80" * 16)
        try:
            quotes = client.decode_protobuf_frame(malformed)
        except Exception as exc:
            self.fail(
                f"DEFECT-09: decode_protobuf_frame() raised {type(exc).__name__} on "
                "malformed binary frame "
                f"instead of returning []: {exc}"
            )
        self.assertEqual(quotes, [])

    # -------------------------------------------------------------------------
    # DEFECT-10: JSON {"data": null} raises AttributeError across API/feed parsers
    # -------------------------------------------------------------------------
    def test_defect_10_null_data_json_payload_handled_without_attribute_error(
        self,
    ) -> None:
        api = UpstoxBrokerAPI(
            token_provider=lambda: "dummy-token",
            http_opener=lambda _req, _timeout: {"status": "success", "data": None},
        )
        try:
            api.get_funds_and_margin()
        except AttributeError as exc:
            self.fail(
                "DEFECT-10: UpstoxBrokerAPI.get_funds_and_margin raised "
                f"AttributeError on data=None: {exc}"
            )
        except (RuntimeError, ValueError, KeyError, OSError) as exc:
            self.assertIsNotNone(exc)

        with (
            patch.object(
                urllib.request,
                "urlopen",
                return_value=io.BytesIO(b'{"status":"success","data":null}'),
            ),
            patch(
                "feed.v3_feed.read_access_token_readonly", return_value="dummy-token"
            ),
        ):
            client = UpstoxV3FeedClient(asyncio.Queue())
            try:
                client._authorize_ws_url()
            except AttributeError as exc:
                self.fail(
                    "DEFECT-10: UpstoxV3FeedClient._authorize_ws_url raised "
                    f"AttributeError on data=None: {exc}"
                )
            except (RuntimeError, ValueError, KeyError, OSError) as exc:
                self.assertIsNotNone(exc)

    # -------------------------------------------------------------------------
    # DEFECT-11: _gov_cache does not cache sync_key on governance exception
    # -------------------------------------------------------------------------
    def test_defect_11_gov_cache_does_not_recompute_on_same_sync_key_after_error(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            calls = {"n": 0}

            def _failing_gov(*_args, **_kwargs):
                calls["n"] += 1
                raise RuntimeError("simulated governance failure")

            with patch.object(pdash, "evaluate_filter_governance", _failing_gov):
                app = pdash.create_app(lambda: {}, reports_dir=tmp_path)
                client = app.test_client()
                r1 = client.get("/api/state")
                r2 = client.get("/api/state")
                self.assertEqual(r1.status_code, 200)
                self.assertEqual(r2.status_code, 200)

            self.assertEqual(
                calls["n"],
                1,
                f"DEFECT-11: evaluate_filter_governance() was re-executed {calls['n']} "
                "times for unchanged "
                "sync_key because the exception handler failed to update "
                "_gov_cache['sync_key'].",
            )

    # -------------------------------------------------------------------------
    # DEFECT-12: ShadowStrategyLab._restore_state crashes on corrupt open_shadows.json
    # -------------------------------------------------------------------------
    def test_defect_12_shadow_lab_init_survives_corrupt_open_shadows_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            (tmp_path / "open_shadows.json").write_text(
                "{CORRUPT_JSON", encoding="utf-8"
            )
            try:
                lab = ShadowStrategyLab(reports_dir=tmp_path)
            except Exception as exc:
                self.fail(
                    "DEFECT-12: ShadowStrategyLab.__init__() crashed with "
                    f"{type(exc).__name__} "
                    f"on corrupt open_shadows.json: {exc}"
                )
            self.assertEqual(len(lab.open_shadows), 0)

    # -------------------------------------------------------------------------
    # DEFECT-13: Content-Security-Policy allows 'unsafe-inline' in script-src
    # -------------------------------------------------------------------------
    def test_defect_13_csp_forbids_unsafe_inline_in_script_src(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app = pdash.create_app(lambda: {}, reports_dir=Path(td))
            resp = app.test_client().get("/health")
            csp = resp.headers.get("Content-Security-Policy", "")
            m_script = re.search(r"script-src\s+([^;]+)", csp)
            if m_script is None:
                self.fail(f"Missing script-src directive in CSP: {csp}")
            self.assertNotIn(
                "'unsafe-inline'",
                m_script.group(1),
                "DEFECT-13: CSP script-src unnecessarily permits 'unsafe-inline': "
                f"{csp}",
            )

    # -------------------------------------------------------------------------
    # DEFECT-14: core/clock.py helpers fail to normalize UTC datetimes to IST
    # -------------------------------------------------------------------------
    def test_defect_14_clock_helpers_normalize_utc_datetimes_to_ist(self) -> None:
        # Wednesday 2026-04-15 14:35 UTC == 20:05 IST (inside US-DST CRUDEOIL EIA
        # blackout 19:55-20:20 IST)
        utc_dt = datetime(2026, 4, 15, 14, 35, tzinfo=timezone.utc)
        ist_dt = clock.to_ist(utc_dt)

        self.assertTrue(clock.is_eia_blackout("CRUDEOIL", ist_dt))
        self.assertTrue(
            clock.is_eia_blackout("CRUDEOIL", utc_dt),
            "DEFECT-14: clock.is_eia_blackout() did not convert UTC-aware datetime to "
            "IST "
            "(evaluated 14:35 instead of 20:05 IST).",
        )

    # -------------------------------------------------------------------------
    # DEFECT-15: _clock_watchdog daily rollover fails to set self._bootstrapping = True
    # -------------------------------------------------------------------------
    def test_defect_15_clock_watchdog_sets_bootstrapping_during_rollover(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            rollover_now = datetime(2026, 4, 15, 9, 5, tzinfo=clock.IST)
            observed: List[bool] = []

            with (
                patch.object(cfg, "REPORTS_DIR", tmp_path / "reports"),
                patch.object(cfg, "CACHE_DIR", tmp_path / "cache"),
                patch.object(
                    dm, "send_desktop_alert", lambda *a, **k: tmp_path / "alerts.jsonl"
                ),
                patch.object(clock, "now_ist", return_value=rollover_now),
                patch.object(dm, "is_trading_day", return_value=True),
                patch.object(dm, "should_auto_shutdown", return_value=False),
                patch.object(cfg, "WATCHDOG_REST_POLL_SEC", 0.01),
            ):
                daemon = dm.ExpansionDaemon(check_env_exists=False)
                daemon._bootstrap_day = "2026-04-14"

                def _fake_bootstrap() -> tuple[List[str], List[str]]:
                    observed.append(bool(daemon._bootstrapping))
                    daemon._bootstrap_day = "2026-04-15"
                    daemon._stop_event.set()
                    return [], []

                async def _noop_sub(*_a, **_k) -> None:
                    return None

                with (
                    patch.object(
                        daemon.resolver, "refresh_holidays_from_upstox", lambda: None
                    ),
                    patch.object(
                        daemon, "_bootstrap_instruments_and_candles", _fake_bootstrap
                    ),
                    patch.object(daemon.feed, "subscribe", _noop_sub),
                    patch.object(daemon.feed, "unsubscribe", _noop_sub),
                ):
                    asyncio.run(daemon._clock_watchdog())

            self.assertEqual(
                observed,
                [True],
                "DEFECT-15: _clock_watchdog() invoked "
                "_bootstrap_instruments_and_candles() with "
                f"self._bootstrapping={observed} instead of [True].",
            )

    # -------------------------------------------------------------------------
    # DEFECT-16: _tick_router mutates pos.u_sl_breach_ticks without persisting
    # -------------------------------------------------------------------------
    def test_defect_16_tick_router_persists_u_sl_breach_ticks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            rdir = tmp_path / "reports"
            now = datetime(2026, 4, 15, 11, 0, tzinfo=clock.IST)

            with (
                patch.object(cfg, "REPORTS_DIR", rdir),
                patch.object(cfg, "CACHE_DIR", tmp_path / "cache"),
                patch.object(
                    dm, "send_desktop_alert", lambda *a, **k: tmp_path / "alerts.jsonl"
                ),
                patch.object(clock, "now_ist", return_value=now),
            ):
                daemon = dm.ExpansionDaemon(check_env_exists=False)
                c = _sample_contract()
                sig, fill = _sample_signal_and_fill(
                    now,
                    contract=c,
                    entry_fill=100.0,
                    underlying_price=6050.0,
                    underlying_sl=6000.0,
                )
                pos = daemon.positions.open_position(sig, fill)
                pos.last_live_bid = 90.0
                daemon.positions.persist_open_positions()

                ukey = "MCX_FO|CRUDE_FUT"
                daemon._symbol_to_ukey["CRUDEOIL"] = ukey
                daemon._subscribed_keys.add(ukey)

                breach_quote = m.Quote(
                    instrument_key=ukey, ts=now, ltp=5995.0, bid=5994.0, ask=5996.0
                )

                async def _run_one_tick() -> None:
                    await daemon.tick_queue.put(breach_quote)
                    task = asyncio.create_task(daemon._tick_router())
                    for _ in range(50):
                        if daemon.tick_queue.empty() and pos.u_sl_breach_ticks > 0:
                            break
                        await asyncio.sleep(0.01)
                    daemon._stop_event.set()
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

                asyncio.run(_run_one_tick())
                self.assertEqual(pos.u_sl_breach_ticks, 1)

                persisted = json.loads(
                    (rdir / "open_positions.json").read_text(encoding="utf-8")
                )
                self.assertEqual(
                    persisted[pos.trade_id]["u_sl_breach_ticks"],
                    1,
                    "DEFECT-16: _tick_router incremented pos.u_sl_breach_ticks in "
                    "memory to 1 "
                    "without calling persist_open_positions().",
                )

    # -------------------------------------------------------------------------
    # DEFECT-17: round_to_tick IEEE-754 banker's rounding drift
    # -------------------------------------------------------------------------
    def test_defect_17_round_to_tick_consistent_half_up(self) -> None:
        r1 = round_to_tick(10.025, 0.05)
        r2 = round_to_tick(10.075, 0.05)
        self.assertTrue(
            r1 == 10.05 and r2 == 10.10,
            "DEFECT-17: round_to_tick() exhibits IEEE-754 float/banker's rounding "
            "drift: "
            f"round_to_tick(10.025, 0.05)={r1}, round_to_tick(10.075, 0.05)={r2}.",
        )

    # -------------------------------------------------------------------------
    # DEFECT-18: Divergent fee_drag_pct formula between analytics.py and
    # paper_dashboard.py
    # -------------------------------------------------------------------------
    def test_defect_18_fee_drag_pct_consistent_across_dashboard_modules(self) -> None:
        rows = [
            {
                "trade_id": "T1",
                "lane": "MCX_CRUDE",
                "symbol": "CRUDEOIL",
                "entry_ts": "2026-04-15T10:00:00+05:30",
                "exit_ts": "2026-04-15T10:15:00+05:30",
                "gross_pnl_inr": 1000.0,
                "charges_inr": 100.0,
                "net_pnl_inr": 900.0,
                "net_r": 0.9,
                "mfe_r": 1.0,
                "mae_r": -0.2,
                "lots": 1,
                "lot_size": 100,
                "initial_opt_risk_pts": 10.0,
            },
            {
                "trade_id": "T2",
                "lane": "MCX_CRUDE",
                "symbol": "CRUDEOIL",
                "entry_ts": "2026-04-15T11:00:00+05:30",
                "exit_ts": "2026-04-15T11:15:00+05:30",
                "gross_pnl_inr": -1200.0,
                "charges_inr": 100.0,
                "net_pnl_inr": -1300.0,
                "net_r": -1.3,
                "mfe_r": 0.1,
                "mae_r": -1.2,
                "lots": 1,
                "lot_size": 100,
                "initial_opt_risk_pts": 10.0,
            },
        ]
        kpi_analytics = analytics._compute_group_kpis(rows)
        kpi_brief = pdash._calc_trade_slice_stats(rows)
        self.assertAlmostEqual(
            kpi_brief["fee_drag_pct"],
            kpi_analytics["fee_drag_pct"],
            places=2,
            msg=(
                "DEFECT-18: fee_drag_pct diverges: "
                f"analytics._compute_group_kpis={kpi_analytics['fee_drag_pct']}% "
                "vs "
                f"paper_dashboard._calc_trade_slice_stats={kpi_brief['fee_drag_pct']}%."
            ),
        )

    # -------------------------------------------------------------------------
    # DEFECT-19: Shadow Lab (0.55R) vs PositionManager (0.70R) Mid-Zone G2R Shield drift
    # -------------------------------------------------------------------------
    def test_defect_19_shadow_lab_and_evaluator_exit_parity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            now = datetime(2026, 4, 15, 11, 0, tzinfo=clock.IST)
            c = _sample_contract()

            pm = PositionManager(reports_dir=tmp_path / "pm")
            sig, fill = _sample_signal_and_fill(
                now, contract=c, entry_fill=100.0, opt_risk_pts=20.0
            )
            pos = pm.open_position(sig, fill)

            lab = ShadowStrategyLab(reports_dir=tmp_path / "sh")
            sp = ShadowPosition(
                shadow_id="SH_01",
                category="GHOST",
                tag="TEST",
                lane=m.Lane.MCX_CRUDE,
                profile_key="CRUDEOIL",
                symbol=c.symbol,
                contract=c,
                entry_ts=now,
                entry_fill=100.0,
                initial_opt_sl=80.0,
                current_opt_sl=80.0,
                opt_risk_pts=20.0,
                underlying_entry=6050.0,
                underlying_sl=6000.0,
                peak_bid=100.0,
                last_live_bid=100.0,
                entry_charges_inr=40.0,
            )
            lab.open_shadows[sp.shadow_id] = sp

            # 2 consecutive ticks at 112.0 -> confirmed peak=112.0, MFE=0.60R (between
            # 0.55R and 0.70R)
            # with bearish option microstructure to trigger Mid-Zone G2R Shield.
            from types import SimpleNamespace

            bearish_micro = SimpleNamespace(
                ofi_z=-3.0, micro_skew_avg=-0.6, top3_flow_ratio=0.25, iv=None
            )
            t1 = now + timedelta(seconds=10)
            t2 = now + timedelta(seconds=12)
            pm.on_tick(
                pos.trade_id,
                112.0,
                6080.0,
                t1,
                opt_micro=bearish_micro,
                executable_bid=112.0,
            )
            pm.on_tick(
                pos.trade_id,
                112.0,
                6080.0,
                t2,
                opt_micro=bearish_micro,
                executable_bid=112.0,
            )
            lab.on_tick(c.instrument_key, 112.0, 6080.0, t1, opt_micro=bearish_micro)
            lab.on_tick(c.instrument_key, 112.0, 6080.0, t2, opt_micro=bearish_micro)

            self.assertAlmostEqual(
                sp.current_opt_sl,
                pos.current_opt_sl,
                places=4,
                msg=(
                    f"DEFECT-19: Mid-Zone G2R Shield parity drift at 0.60R MFE: "
                    f"ShadowStrategyLab.current_opt_sl={sp.current_opt_sl} (armed at "
                    "0.55R) vs "
                    f"PositionManager.current_opt_sl={pos.current_opt_sl} (threshold "
                    "0.70R)."
                ),
            )

            # 2. executable_bid pullback protection parity at >= 0.70R:
            # Push both positions to confirmed peak 115.0 (0.75R), then pull back to
            # 99.0 with bearish opt_micro.
            # Neither PositionManager nor ShadowStrategyLab should arm STAGE1_OFI_SHIELD
            # above live_bid (99.0).
            t3 = now + timedelta(seconds=14)
            t4 = now + timedelta(seconds=16)
            t5 = now + timedelta(seconds=18)
            pm.on_tick(
                pos.trade_id, 115.0, 6090.0, t3, opt_micro=None, executable_bid=115.0
            )
            pm.on_tick(
                pos.trade_id, 115.0, 6090.0, t4, opt_micro=None, executable_bid=115.0
            )
            lab.on_tick(c.instrument_key, 115.0, 6090.0, t3, opt_micro=None)
            lab.on_tick(c.instrument_key, 115.0, 6090.0, t4, opt_micro=None)

            pm.on_tick(
                pos.trade_id,
                99.0,
                6060.0,
                t5,
                opt_micro=bearish_micro,
                executable_bid=99.0,
            )
            lab.on_tick(c.instrument_key, 99.0, 6060.0, t5, opt_micro=bearish_micro)

            self.assertAlmostEqual(
                sp.current_opt_sl,
                pos.current_opt_sl,
                places=4,
                msg=(
                    "DEFECT-19: executable_bid pullback protection drift at 0.75R MFE "
                    "/ 99.0 bid: "
                    f"ShadowStrategyLab.current_opt_sl={sp.current_opt_sl} vs "
                    f"PositionManager.current_opt_sl={pos.current_opt_sl}."
                ),
            )

            # 3. _PendingExitVariant._check_stop must compute real u_healthy (not
            # hardcode True):
            # When underlying_ltp breaches underlying_sl (CE: 5990 <= 6000),
            # u_healthy=False must NOT suppress stop.
            pv = _PendingExitVariant(
                trade_id="T1",
                variant_id="V0_BASELINE",
                mode="UNIFIED",
                vspec={"stage1_r": 0.9, "stage2_r": 1.8},
                lane="MCX_CRUDE",
                profile_key="CRUDEOIL",
                symbol="CRUDEOIL",
                contract_key=c.instrument_key,
                entry_day="2026-04-15",
                entry_fill=100.0,
                r_pts=20.0,
                tick_size=0.05,
                exchange="MCX_FO",
                lots=1,
                lot_size=100,
                units=100,
                entry_chg=40.0,
                be_buf_pts=1.0,
                cur_sl=80.0,
                peak=100.0,
                last_live=100.0,
                side="CE",
                underlying_sl=6000.0,
            )
            self.assertTrue(
                pv._check_stop(70.0, 80.0, False, 100.0, underlying_ltp=5990.0),
                "DEFECT-19: _PendingExitVariant._check_stop() ignored underlying_sl "
                "breach (u_healthy=False).",
            )

    # -------------------------------------------------------------------------
    # DEFECT-20: No single-flight lock in _build_full_state causes cache-miss stampede
    # -------------------------------------------------------------------------
    def test_defect_20_full_state_single_flight_prevents_stampede(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            call_lock = threading.Lock()
            calls = {"n": 0}
            barrier = threading.Barrier(4)

            def _slow_provider() -> Dict[str, Any]:
                with call_lock:
                    calls["n"] += 1
                time.sleep(0.15)
                return {"ok": True}

            app = pdash.create_app(_slow_provider, reports_dir=Path(td))

            def _worker() -> None:
                client = app.test_client()
                barrier.wait(timeout=5.0)
                resp = client.get("/api/stream", buffered=False)
                it = iter(resp.response)
                next(it, None)
                next(it, None)
                resp.close()

            threads = [threading.Thread(target=_worker) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10.0)

            self.assertEqual(
                calls["n"],
                1,
                "DEFECT-20: 4 concurrent SSE clients on cold cache invoked "
                f"state_provider() {calls['n']} times "
                "(missing single-flight build lock).",
            )

    # -------------------------------------------------------------------------
    # DEFECT-21: Scoped regex for FILTER_ACTION does not corrupt earlier dicts
    # -------------------------------------------------------------------------
    def test_defect_21_filter_action_regex_is_scoped(self) -> None:
        synthetic_src = (
            "OTHER_FILTERS = {\n"
            '    "OPT_BELOW_ATP": "OFF",\n'
            "}\n"
            "FILTER_ACTION = {\n"
            '    "OPT_BELOW_ATP": "SHADOW",\n'
            "}\n"
        )
        rendered = pdash._render_updated_params_source(
            synthetic_src, {"filter_action": {"OPT_BELOW_ATP": "LIVE"}}
        )
        ns: Dict[str, Any] = {}
        for stmt in ast.parse(rendered).body:
            if (
                isinstance(stmt, ast.Assign)
                and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)
            ):
                ns[stmt.targets[0].id] = ast.literal_eval(stmt.value)
        self.assertTrue(
            ns["OTHER_FILTERS"]["OPT_BELOW_ATP"] == "OFF"
            and ns["FILTER_ACTION"]["OPT_BELOW_ATP"] == "LIVE",
            "DEFECT-21: Unscoped regex corrupted "
            f"OTHER_FILTERS={ns['OTHER_FILTERS']} "
            f"and left FILTER_ACTION={ns['FILTER_ACTION']}.",
        )

    # -------------------------------------------------------------------------
    # DEFECT-22: _tick_router discards depth-sized shadow bid whenever quote.bid > 0
    # -------------------------------------------------------------------------
    def test_defect_22_tick_router_shadow_bid_uses_depth_sized_price(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            now = datetime(2026, 4, 15, 11, 0, tzinfo=clock.IST)

            with (
                patch.object(cfg, "REPORTS_DIR", tmp_path / "reports"),
                patch.object(cfg, "CACHE_DIR", tmp_path / "cache"),
                patch.object(
                    dm, "send_desktop_alert", lambda *a, **k: tmp_path / "alerts.jsonl"
                ),
                patch.object(clock, "now_ist", return_value=now),
            ):
                daemon = dm.ExpansionDaemon(check_env_exists=False)
                c = _sample_contract(
                    symbol="RELIANCE",
                    exchange="NSE_FO",
                    key="NSE_FO|OPT_TEST",
                    lot_size=100,
                )
                sp = ShadowPosition(
                    shadow_id="SH_DEPTH_01",
                    category="GHOST",
                    tag="TEST",
                    lane=m.Lane.NSE_STOCKS,
                    profile_key="NSE_STOCK",
                    symbol=c.symbol,
                    contract=c,
                    entry_ts=now,
                    entry_fill=100.0,
                    initial_opt_sl=80.0,
                    current_opt_sl=80.0,
                    opt_risk_pts=20.0,
                    underlying_entry=6050.0,
                    underlying_sl=6000.0,
                    peak_bid=100.0,
                    last_live_bid=100.0,
                    entry_charges_inr=40.0,
                )
                daemon.shadow_lab.open_shadows[sp.shadow_id] = sp

                q_opt = m.Quote(
                    instrument_key=c.instrument_key,
                    ts=now,
                    ltp=105.0,
                    bid=105.0,
                    ask=106.0,
                    bid_depth=(m.DepthLevel(105.0, 10, 1), m.DepthLevel(95.0, 90, 2)),
                )
                expected_sized = book_price(q_opt, c, m.OrderSide.SELL, 1)
                if expected_sized is None:
                    self.fail("expected depth-sized book_price")
                self.assertAlmostEqual(expected_sized, 96.0, places=4)

                captured: List[float] = []

                def _spy_on_tick(
                    _ikey: str,
                    live_bid: float,
                    _ultp: float,
                    _now: datetime,
                    *,
                    opt_micro=None,
                ):
                    _ = opt_micro
                    captured.append(live_bid)
                    return []

                with patch.object(daemon.shadow_lab, "on_tick", _spy_on_tick):

                    async def _run_one_tick() -> None:
                        await daemon.tick_queue.put(q_opt)
                        task = asyncio.create_task(daemon._tick_router())
                        for _ in range(50):
                            if captured:
                                break
                            await asyncio.sleep(0.01)
                        daemon._stop_event.set()
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)

                    asyncio.run(_run_one_tick())

                self.assertTrue(
                    captured, "Harness did not observe shadow_lab.on_tick call"
                )
                self.assertAlmostEqual(
                    captured[0],
                    expected_sized,
                    places=4,
                    msg=(
                        "DEFECT-22: _tick_router passed top-of-book "
                        f"quote.bid={captured[0]} to shadow_lab.on_tick() "
                        f"instead of depth-sized book_price={expected_sized}."
                    ),
                )


if __name__ == "__main__":
    unittest.main()
