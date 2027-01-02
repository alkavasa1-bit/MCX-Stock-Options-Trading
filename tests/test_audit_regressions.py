"""Deterministic regression tests for v4.9 audit fixes (P0, P1, P2).

Zero network calls, zero live broker calls, zero mutations to live runtime data.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
import json
import math
from pathlib import Path
import shutil
import tempfile
import threading
from types import SimpleNamespace
from typing import Any, cast
import unittest

import trading_params as tp
from core import clock
from core import config as cfg
from core import models as m
from core import provenance
from execution.execution_engine import ExecutionEngine
from execution.exits import evaluate_classic_three_rung, resolve_sl_exit_reason
from execution.position_manager import PositionManager
from execution.risk_manager import RiskManager
from feed.instrument_resolver import InstrumentResolver
from feed.v3_feed import UpstoxV3FeedClient
from shadow.shadow_lab import ShadowStrategyLab


def _ist(y: int, mo: int, d: int, h: int, mi: int, s: int = 0) -> datetime:
    return datetime(y, mo, d, h, mi, s, tzinfo=clock.IST)


def _sample_contract(
    *,
    exchange: str = "MCX_FO",
    symbol: str = "CRUDEOIL",
    lot_size: int = 100,
    tick_size: float = 0.1,
) -> m.Contract:
    return m.Contract(
        symbol=symbol,
        exchange=exchange,
        instrument_key=f"{exchange}|TEST_{symbol}_CE",
        trading_symbol=f"{symbol}27JAN6000CE",
        side=m.Side.CE,
        strike=6000.0,
        expiry=date(2027, 1, 20),
        lot_size=lot_size,
        tick_size=tick_size,
        freeze_qty=50,
    )


class TestP0AuditFixes(unittest.TestCase):
    def test_p0_1_partial_session_windows_and_nse_eq_cas_cutoff(self) -> None:
        # 2027-01-01 MCX open 09:00–17:00 IST (evening closed)
        start_ms = int(_ist(2027, 1, 1, 9, 0).timestamp() * 1000)
        end_ms = int(_ist(2027, 1, 1, 17, 0).timestamp() * 1000)
        payload = {
            "data": [
                {
                    "date": "2027-01-01",
                    "holiday_type": "TRADING_HOLIDAY",
                    "description": "New Year's Day (MCX Evening Closed)",
                    "closed_exchanges": [],
                    "open_exchanges": [
                        {
                            "exchange": "MCX",
                            "start_time": start_ms,
                            "end_time": end_ms,
                        }
                    ],
                }
            ]
        }
        windows = InstrumentResolver._extract_upstox_session_windows(payload)
        self.assertEqual(windows.get("MCX_FO", {}).get("2027-01-01"), [900, 1700])

        res = InstrumentResolver.__new__(InstrumentResolver)
        res._session_windows_by_exchange = {
            "MCX_FO": {date(2027, 1, 1): (900, 1700)}
        }
        win = res.session_window_for(date(2027, 1, 1), "MCX_FO")
        self.assertEqual(win, (900, 1700))

        self.assertTrue(
            clock.is_exchange_market_open(
                "MCX_FO", _ist(2027, 1, 1, 16, 59), session_window=win
            )
        )
        self.assertFalse(
            clock.is_exchange_market_open(
                "MCX_FO", _ist(2027, 1, 1, 17, 1), session_window=win
            )
        )
        self.assertFalse(
            clock.is_exchange_market_open(
                "MCX_FO", _ist(2027, 1, 1, 18, 0), session_window=win
            )
        )
        assert win is not None
        self.assertEqual(clock._add_hhmm_minutes(win[1], -15), 1645)

        # NSE_EQ excludes 15:30:00–15:30:59 CAS ticks
        self.assertTrue(
            clock.is_exchange_market_open("NSE_EQ", _ist(2027, 1, 4, 15, 29, 59))
        )
        self.assertFalse(
            clock.is_exchange_market_open("NSE_EQ", _ist(2027, 1, 4, 15, 30, 0))
        )

    def test_p0_2_eia_us_holiday_shifts(self) -> None:
        # Normal winter week: Wed 2027-01-13 at 21:00 IST (10:30 ET)
        self.assertTrue(clock.is_eia_blackout("CRUDEOIL", _ist(2027, 1, 13, 21, 0)))
        self.assertFalse(clock.is_eia_blackout("CRUDEOIL", _ist(2027, 1, 14, 21, 30)))

        # MLK Day Mon 2027-01-18 -> EIA Crude shifts to Thu 2027-01-21 at 21:30 IST (11:00 ET)
        # Shifted winter flatten window is (2055+30, 2110+30) = (2125, 2140)
        self.assertFalse(clock.is_eia_blackout("CRUDEOIL", _ist(2027, 1, 20, 21, 0)))
        self.assertTrue(clock.is_eia_blackout("CRUDEOIL", _ist(2027, 1, 21, 21, 30)))
        self.assertTrue(
            clock.is_eia_flatten_window("CRUDEOIL", _ist(2027, 1, 21, 21, 26))
        )

        # US Thanksgiving Thu 2027-11-25 -> EIA NatGas shifts to Wed 2027-11-24 at 12:00 EST (22:30 IST)
        # Shifted winter flatten window is (2055+90, 2110+90) = (2225, 2240)
        self.assertFalse(clock.is_eia_blackout("NATGASMINI", _ist(2027, 11, 24, 21, 0)))
        self.assertTrue(clock.is_eia_blackout("NATGASMINI", _ist(2027, 11, 24, 22, 30)))
        self.assertTrue(
            clock.is_eia_flatten_window("NATGASMINI", _ist(2027, 11, 24, 22, 26))
        )
        self.assertFalse(
            clock.is_eia_blackout("NATGASMINI", _ist(2027, 11, 25, 21, 0))
        )

    def test_p0_3_position_manager_unconditional_min_opt_risk_floor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pm = PositionManager(Path(tmp) / "open_positions.json")
            contract = _sample_contract(
                exchange="MCX_FO", symbol="CRUDEOIL", lot_size=100, tick_size=0.1
            )
            now = _ist(2027, 1, 6, 15, 0)
            sig = m.Signal(
                signal_id="SIG_TINY_RISK",
                lane=m.Lane.MCX_CRUDE,
                profile_key="CRUDEOIL",
                symbol="CRUDEOIL",
                side=m.Side.CE,
                bar_ts=now,
                underlying_price=6000.0,
                atr_value=40.0,
                setup_reason="ORB_SQUEEZE_BO",
                contract=contract,
                signal_ask=100.0,
                delta_used=0.5,
                opt_risk_pts=0.0,  # Zero / degenerate risk input
                underlying_sl=5960.0,
                entry_telemetry={},
            )
            fill = m.FillEvent(
                order_id="PAPER-1",
                client_tag="TEST",
                lane=m.Lane.MCX_CRUDE,
                symbol="CRUDEOIL",
                contract=contract,
                order_side=m.OrderSide.BUY,
                filled_lots=2,
                fill_price=100.0,  # Exactly equals signal_ask
                charges_inr=60.0,
                fill_ts=now,
            )
            pos = pm.open_position(sig, fill)
            prof = cfg.PROFILES["CRUDEOIL"]
            expected_min = max(4.0 * contract.tick_size, prof.min_opt_risk_pct * 100.0)
            self.assertGreaterEqual(pos.opt_risk_pts, expected_min - 1e-6)
            self.assertLess(pos.current_opt_sl, pos.entry_fill)
            self.assertEqual(pos.entry_telemetry.get("risk_clamp_mode"), "FLOOR")

    def test_p0_4_v3_feed_segment_status_merges_updates(self) -> None:
        client = UpstoxV3FeedClient.__new__(UpstoxV3FeedClient)
        client.segment_status = {}
        client._on_market_info = None
        client._pb2 = None
        client.last_market_info_ts = None

        def _fake_resp(seg_map: dict) -> SimpleNamespace:
            return SimpleNamespace(
                HasField=lambda name: name == "marketInfo",
                marketInfo=SimpleNamespace(segmentStatus=seg_map),
            )

        t0 = _ist(2027, 1, 6, 15, 30)
        client._update_market_info(
            _fake_resp({"MCX_FO": "NORMAL_OPEN", "NSE_FO": "NORMAL_OPEN"}), t0
        )
        client._update_market_info(
            _fake_resp({"NSE_FO": "NORMAL_CLOSE"}), t0 + timedelta(seconds=5)
        )
        self.assertEqual(client.segment_status.get("MCX_FO"), "NORMAL_OPEN")
        self.assertEqual(client.segment_status.get("NSE_FO"), "NORMAL_CLOSE")


class TestP1AndP2AuditFixes(unittest.TestCase):
    def test_p1_1_natgasmini_ladder_monotonic_and_dead_friction_constants_removed(
        self,
    ) -> None:
        self.assertFalse(hasattr(tp, "MAX_FRICTION_FEE_R"))
        self.assertFalse(hasattr(tp, "MAX_FRICTION_TOTAL_R"))
        ng_prof = cfg.PROFILES["NATGASMINI"]
        self.assertEqual(ng_prof.extra_rungs, ((0.65, 0.25), (1.15, 0.70)))
        self.assertAlmostEqual(ng_prof.rung03_arm_r, 0.45, places=4)
        self.assertAlmostEqual(ng_prof.rung03_floor_r, -0.35, places=4)
        self.assertAlmostEqual(ng_prof.post_rung2_trail_r, 0.35, places=4)

        # Continuous 0.001R sweep across all 3 base profiles AND all 13 live symbol ladders
        ladders = list(cfg.PROFILES.items()) + [
            (sym, cfg.get_symbol_profile(sym))
            for sym in ("CRUDEOIL", "NATGASMINI", *cfg.STOCK_UNIVERSE)
        ]
        for prof_key, prof in ladders:
            entry = 100.0
            risk = 10.0
            tick = 0.05
            be_buf = 0.50
            cur_sl = entry - risk
            active_rung = 0
            prev_sl = cur_sl
            for step in range(4001):
                mfe_r = step * 0.001
                peak = entry + mfe_r * risk
                _stage, new_sl, new_rung, _exit_rsn = evaluate_classic_three_rung(
                    entry_fill=entry,
                    peak_bid=peak,
                    live_bid=peak,
                    opt_risk_pts=risk,
                    be_buf_pts=be_buf,
                    tick_size=tick,
                    profile=prof,
                    cur_sl=cur_sl,
                    active_rung=active_rung,
                )
                self.assertGreaterEqual(
                    new_sl,
                    prev_sl - 1e-9,
                    f"Non-monotonic floor on {prof_key} at {mfe_r:.3f}R: {prev_sl} -> {new_sl}",
                )
                prev_sl = new_sl
                cur_sl = new_sl
                active_rung = new_rung

    def test_p1_2_thin_depth_entry_rejected_exit_filled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            eng = ExecutionEngine(Path(tmp) / "orders.jsonl")
            contract = _sample_contract(
                exchange="MCX_FO", symbol="CRUDEOIL", lot_size=100, tick_size=0.1
            )
            now = _ist(2027, 1, 6, 16, 0)
            # MCX_FO depth qty is denominated in lots: 1 lot on book vs 2 lots requested
            thin_q = m.Quote(
                instrument_key=contract.instrument_key,
                ts=now,
                ltp=100.0,
                bid=99.8,
                ask=100.2,
                bid_depth=(m.DepthLevel(price=99.8, qty=1),),
                ask_depth=(m.DepthLevel(price=100.2, qty=1),),
            )
            entry_fill = eng.submit_paper_order(
                lane=m.Lane.MCX_CRUDE,
                profile=cfg.PROFILES["CRUDEOIL"],
                symbol="CRUDEOIL",
                contract=contract,
                order_side=m.OrderSide.BUY,
                lots=2,
                quote=thin_q,
                now=now,
            )
            self.assertEqual(entry_fill.filled_lots, 0)
            self.assertEqual(entry_fill.fill_price, 0.0)

            exit_fill = eng.submit_paper_order(
                lane=m.Lane.MCX_CRUDE,
                profile=cfg.PROFILES["CRUDEOIL"],
                symbol="CRUDEOIL",
                contract=contract,
                order_side=m.OrderSide.SELL,
                lots=2,
                quote=thin_q,
                now=now,
                is_exit=True,
            )
            self.assertEqual(exit_fill.filled_lots, 2)
            self.assertGreater(exit_fill.fill_price, 0.0)

    def test_p1_3_shadow_lab_uses_fixed_lots_and_slippage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lab = ShadowStrategyLab(reports_dir=Path(tmp))
            contract = _sample_contract(
                exchange="MCX_FO", symbol="CRUDEOIL", lot_size=100, tick_size=0.1
            )
            now = _ist(2027, 1, 6, 16, 0)
            q = m.Quote(
                instrument_key=contract.instrument_key,
                ts=now,
                ltp=100.0,
                bid=99.8,
                ask=100.0,
                bid_depth=(m.DepthLevel(price=99.8, qty=50),),
                ask_depth=(m.DepthLevel(price=100.0, qty=50),),
                delta=0.5,
            )
            sp = lab._spawn_shadow(
                category="FILTER",
                tag="FILTER:TEST",
                profile_key="CRUDEOIL",
                symbol="CRUDEOIL",
                side=m.Side.CE,
                underlying_px=6000.0,
                atr_val=40.0,
                contract=contract,
                quote=q,
                now=now,
                bar_ts=now,
                setup_reason="ORB_SQUEEZE_BO",
            )
            self.assertIsNotNone(sp)
            assert sp is not None
            expected_lots = int(cfg.FIXED_LOTS_BY_SYMBOL.get("CRUDEOIL", 1))
            self.assertEqual(sp.lots, expected_lots)
            self.assertEqual(sp.total_units, expected_lots * contract.lot_size)
            expected_entry = round(
                100.0 + cfg.PAPER_SLIPPAGE_TICKS_ENTRY * contract.tick_size, 4
            )
            self.assertAlmostEqual(sp.entry_fill, expected_entry, places=4)

            rec = lab._close_shadow(
                sp.shadow_id, 110.0, "EXIT_RUNG2_FLOOR", now + timedelta(minutes=5)
            )
            self.assertEqual(rec["lots"], expected_lots)
            expected_exit = round(
                110.0 - cfg.PAPER_SLIPPAGE_TICKS_EXIT_SL * contract.tick_size, 4
            )
            self.assertAlmostEqual(rec["exit_fill"], expected_exit, places=4)
            expected_gross = round(
                (expected_exit - expected_entry) * expected_lots * contract.lot_size, 2
            )
            self.assertAlmostEqual(rec["gross_pnl_inr"], expected_gross, places=2)

    def test_p1_4_provenance_hashes_19_modules(self) -> None:
        self.assertEqual(len(provenance.HASHED_CODE_FILES), 19)
        for required in (
            "daemon.py",
            "core/models.py",
            "feed/instrument_resolver.py",
            "feed/candle_fetcher.py",
            "feed/tick_recorder.py",
            "shadow/shadow_evaluator.py",
            "shadow/shadow_lab.py",
            "strategy/micro_engine.py",
        ):
            self.assertIn(required, provenance.HASHED_CODE_FILES)
        digest = provenance.compute_code_sha256_12()
        self.assertEqual(len(digest), 12)
        int(digest, 16)

    def test_p2_exit_reason_and_symbol_window(self) -> None:
        class _DummyPos:
            active_rung = 2
            exit_stage = "RUNG_2"

        self.assertEqual(
            resolve_sl_exit_reason(_DummyPos(), cfg.PROFILES["CRUDEOIL"]),
            "EXIT_RUNG2_FLOOR",
        )
        for sym, win in (getattr(cfg, "SYMBOL_ENTRY_WINDOWS", {}) or {}).items():
            eff = clock.effective_entry_window(
                cfg.PROFILES["NSE_STOCK"], _ist(2027, 1, 6, 11, 0), symbol=sym
            )
            self.assertEqual(eff, (int(win[0]), int(win[1])))


class TestDeskUpgrades(unittest.TestCase):
    def test_nse_event_calendar_parsing_merge_and_blackout(self) -> None:
        payload = [
            {
                "symbol": "INFY",
                "purpose": "Financial Results",
                "date": "15-Jan-2027",
            },
            {
                "symbol": "INFY",
                "purpose": "Interim Dividend",
                "date": "25-Jan-2027",
            },
            {
                "symbol": "RELIANCE",
                "bm_desc": "To consider and approve Unaudited Financial Results",
                "bm_date": "2027-01-18",
            },
            {
                "symbol": "TCS",  # Not in STOCK_UNIVERSE
                "purpose": "Financial Results",
                "date": "14-Jan-2027",
            },
        ]
        parsed = InstrumentResolver._parse_nse_event_calendar(
            payload, cfg.STOCK_UNIVERSE
        )
        self.assertEqual(
            parsed,
            {"INFY": ["2027-01-15"], "RELIANCE": ["2027-01-18"]},
        )

        with tempfile.TemporaryDirectory() as tmp:
            earn_file = Path(tmp) / "earnings_blackout.json"
            earn_file.write_text(
                '{"HDFCBANK": ["2026-10-01", "2027-01-20"]}', encoding="utf-8"
            )
            merged = InstrumentResolver._merge_earnings_dates(
                earn_file, parsed, date(2027, 1, 5)
            )
            # Prunes stale 2026-10-01, preserves manual 2027-01-20, merges fetched dates
            self.assertEqual(merged.get("HDFCBANK"), ["2027-01-20"])
            self.assertEqual(merged.get("INFY"), ["2027-01-15"])
            self.assertEqual(merged.get("RELIANCE"), ["2027-01-18"])

        res = InstrumentResolver.__new__(InstrumentResolver)
        res._holidays = set()
        res._holidays_by_exchange = {"NSE_FO": set()}
        res._earnings_blackout = {"INFY": [date(2027, 1, 15)]}
        # 2 trading days before (Wed Jan 13), day-of (Fri Jan 15), 1 trading day after (Mon Jan 18)
        self.assertTrue(res.is_in_earnings_blackout("INFY", date(2027, 1, 13)))
        self.assertTrue(res.is_in_earnings_blackout("INFY", date(2027, 1, 15)))
        self.assertTrue(res.is_in_earnings_blackout("INFY", date(2027, 1, 18)))
        self.assertFalse(res.is_in_earnings_blackout("INFY", date(2027, 1, 12)))
        self.assertFalse(res.is_in_earnings_blackout("INFY", date(2027, 1, 19)))

    def test_daemon_gate_proximity_surfaces_earnings_blackout(self) -> None:
        import daemon

        stub = daemon.ExpansionDaemon.__new__(daemon.ExpansionDaemon)
        cast(Any, stub).resolver = SimpleNamespace(
            is_in_fo_ban=lambda sym: False,
            is_in_earnings_blackout=lambda sym, d: sym == "INFY",
        )
        snap = SimpleNamespace(bars_count=30, atr14=10.0)
        lbl, prio = stub._compute_gate_proximity(
            cfg.PROFILES["NSE_STOCK"],
            "INFY",
            cast(Any, snap),
            1500.0,
            _ist(2027, 1, 15, 10, 30),
            market_closed=False,
        )
        self.assertEqual(lbl, "Earnings blackout")
        self.assertEqual(prio, 3)

    def test_bootstrap_expectancy_determinism_and_edge_discrimination(self) -> None:
        from dashboard.instrument_lab import _bootstrap_expectancy

        strong = [0.8, 1.2, 0.5, -0.3, 1.1, 0.7, 0.9, -0.4, 1.4, 0.6] * 2
        b1 = _bootstrap_expectancy(strong, n_boot=2000, seed=42)
        b2 = _bootstrap_expectancy(strong, n_boot=2000, seed=42)
        self.assertEqual(b1, b2)
        self.assertGreater(b1["p05"], 0.0)
        self.assertGreaterEqual(b1["prob_pos_pct"], 95.0)

        # Single massive outlier hiding 19 small losers -> noisy edge (< 80% positive draws)
        noisy = [-0.20] * 19 + [4.50]
        bn = _bootstrap_expectancy(noisy, n_boot=2000, seed=42)
        self.assertLess(bn["p05"], 0.0)
        self.assertLess(bn["prob_pos_pct"], 80.0)

    def test_bootstrap_expectancy_filters_nonfinite_values(self) -> None:
        from dashboard.instrument_lab import _bootstrap_expectancy

        res_all_nan = _bootstrap_expectancy([float("nan"), float("inf"), float("-inf")])
        self.assertEqual(res_all_nan, {"n": 0, "p05": 0.0, "p50": 0.0, "p95": 0.0, "prob_pos_pct": 0.0})

        res_mixed = _bootstrap_expectancy([1.0, float("nan"), 2.0, float("inf")], n_boot=500, seed=7)
        self.assertEqual(res_mixed["n"], 2)
        self.assertTrue(math.isfinite(res_mixed["p05"]))
        self.assertTrue(math.isfinite(res_mixed["p50"]))
        self.assertTrue(math.isfinite(res_mixed["p95"]))

    def test_instrument_lab_set_lots_rejects_missing_or_invalid_lots(self) -> None:
        from dashboard.instrument_lab import apply_instrument_lab_action

        repo_tp = Path(__file__).resolve().parent.parent / "trading_params.py"
        with tempfile.TemporaryDirectory() as td:
            tp_copy = Path(td) / "trading_params.py"
            shutil.copy2(repo_tp, tp_copy)
            cp_dir = Path(td) / "cp"
            for bad_payload in (
                {"symbol": "CRUDEOIL"},
                {"symbol": "CRUDEOIL", "lots": None},
                {"symbol": "CRUDEOIL", "lots": True},
                {"symbol": "CRUDEOIL", "lots": "abc"},
            ):
                res = apply_instrument_lab_action(
                    "set_lots",
                    bad_payload,
                    params_path=tp_copy,
                    checkpoints_dir=cp_dir,
                    reload_live=False,
                )
                self.assertFalse(res["ok"])
                self.assertIn("Invalid lots value", res["error"])

    def test_effective_entry_window_accepts_none_symbol(self) -> None:
        prof = next(iter(cfg.PROFILES.values()))
        w_none = clock.effective_entry_window(prof, _ist(2027, 1, 15, 10, 0), symbol=None)
        w_empty = clock.effective_entry_window(prof, _ist(2027, 1, 15, 10, 0), symbol="")
        self.assertEqual(w_none, w_empty)

    def test_adx_floor_disabled_and_exhaustion_shadow_parity(self) -> None:
        from dashboard.analytics import FILTER_DISPLAY
        from strategy.strategy_engine import StrategyEngine

        cfg.validate_config(check_env_exists=False)
        for pkey, prof in cfg.PROFILES.items():
            self.assertEqual(prof.adx_min, 0.0, pkey)
            self.assertEqual(prof.adx_lunch_min, 0.0, pkey)
            self.assertEqual(cfg.filter_action("ADX_EXHAUSTED", pkey), "SHADOW", pkey)
        self.assertIn("ADX_EXHAUSTED", FILTER_DISPLAY)
        self.assertEqual(cfg.MAX_ENTRY_ADX_EXHAUSTED, 25.0)

        bad_params = SimpleNamespace(
            **{k: getattr(tp, k) for k in dir(tp) if k.isupper()},
        )
        bad_params.MAX_ENTRY_ADX_EXHAUSTED = 0.0
        with self.assertRaises(cfg.ConfigValidationError):
            cfg.validate_config(check_env_exists=False, params_mod=bad_params)

        # Low ADX must not block EMA_PULLBACK, ORB_PDHL_BO, or SWEEP_VWAP_TRAP
        t0 = _ist(2027, 1, 15, 10, 0)
        nse_prof = cfg.PROFILES["NSE_STOCK"]
        ref_prev = m.Bar("NSE_EQ|TEST", 5, t0 - timedelta(minutes=5), 100.0, 101.0, 99.0, 99.8, 1000)
        pb_bar = m.Bar("NSE_EQ|TEST", 5, t0, 100.0, 100.7, 99.7, 100.5, 1500)
        snap_low_adx = SimpleNamespace(
            vwap=99.8,
            atr14=2.0,
            ema_fast=100.0,
            ema_slow=99.5,
            pdh=100.0,
            pdl=98.0,
            adx14=4.0,
            er_13=0.15,
            vol_ratio=1.5,
        )
        dummy_md = SimpleNamespace(
            session_time_range=lambda *a, **kw: (0.0, 0.0, 0),
            recent_bars_stats=lambda *a, **kw: (102.0, 99.9, 1.0),
        )
        eng = StrategyEngine.__new__(StrategyEngine)
        eng.md = cast(Any, dummy_md)
        self.assertEqual(
            eng._eval_single_setup("EMA_PULLBACK", nse_prof, pb_bar, ref_prev, cast(Any, snap_low_adx), 0.0),
            m.Side.CE,
        )
        pdhl_bar = m.Bar("NSE_EQ|TEST", 5, t0, 99.9, 101.2, 99.8, 100.9, 1500)
        self.assertEqual(
            eng._eval_single_setup("ORB_PDHL_BO", nse_prof, pdhl_bar, ref_prev, cast(Any, snap_low_adx), 0.0, underlying_key="NSE_EQ|TEST"),
            m.Side.CE,
        )
        sweep_bar = m.Bar("NSE_EQ|TEST", 5, t0, 100.0, 100.6, 98.8, 100.5, 1500)
        self.assertEqual(
            eng._eval_single_setup("SWEEP_VWAP_TRAP", nse_prof, sweep_bar, ref_prev, cast(Any, snap_low_adx), 0.0, underlying_key="NSE_EQ|TEST"),
            m.Side.CE,
        )

        # ADX_EXHAUSTED is SHADOW (tags without blocking)
        tags: list[str] = []
        self.assertFalse(eng._apply_filter("ADX_EXHAUSTED", "NSE_STOCK", True, tags))
        self.assertEqual(tags, ["ADX_EXHAUSTED"])


class TestFullCodeAuditFixes20261230(unittest.TestCase):
    def test_c2_instrument_lab_bootstrap_uses_private_net_keys(self) -> None:
        from dashboard.paper_dashboard import create_app

        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            t0 = _ist(2027, 1, 6, 15, 0)
            rows = []
            for i in range(10):
                rows.append(
                    {
                        "trade_id": f"T_{i}",
                        "lane": "MCX_CRUDE",
                        "profile_key": "CRUDEOIL",
                        "symbol": "CRUDEOIL",
                        "contract_key": "MCX_FO|CRUDEOIL_6000_CE",
                        "trading_symbol": "CRUDEOIL 6000 CE",
                        "side": "CE",
                        "lot_size": 100,
                        "lots": 1,
                        "entry_ts": (t0 + timedelta(minutes=i * 10)).isoformat(),
                        "exit_ts": (t0 + timedelta(minutes=i * 10 + 5)).isoformat(),
                        "entry_fill": 100.0,
                        "exit_fill": 115.0,
                        "initial_opt_risk_pts": 10.0,
                        "exit_reason": "EXIT_RUNG2_FLOOR",
                        "gross_pnl_inr": 1500.0,
                        "charges_inr": 80.0,
                        "net_pnl_inr": 1420.0,
                        "net_r": 1.42,
                        "mfe_r": 1.8,
                        "mae_r": -0.2,
                        "bars_held": 2,
                        "active_rung_reached": 2,
                        "setup_reason": "ORB_SQUEEZE_BO",
                        "checkpoint": cfg.STRATEGY_CHECKPOINT,
                    }
                )
            (rdir / "trades.jsonl").write_text(
                "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8"
            )
            app = create_app(lambda: {}, reports_dir=rdir)
            resp = app.test_client().get("/api/instrument_lab?symbol=CRUDEOIL")
            self.assertEqual(resp.status_code, 200)
            mat = resp.get_json()["selected"]["maturity"]
            self.assertTrue(mat["boot_edge_confirmed"])
            self.assertNotEqual(mat["boot_r_p05_s"], "+0.00R")
            self.assertNotEqual(mat["boot_net_p05_s"], "₹0")

    def test_h4_holidays_no_cross_exchange_leak_and_nse_eq_alias(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            res = InstrumentResolver(cache_dir=Path(td))
            res._holidays_by_exchange = {
                "NSE_FO": {date(2027, 1, 26)},
                "MCX_FO": set(),
            }
            res._holidays = {date(2027, 1, 26)}
            self.assertFalse(res.is_exchange_holiday(date(2027, 1, 26), "MCX_FO"))
            self.assertEqual(res.holidays_for("MCX_FO"), set())
            self.assertTrue(res.is_exchange_holiday(date(2027, 1, 26), "NSE_EQ"))
            self.assertEqual(res.holidays_for("NSE_EQ"), {date(2027, 1, 26)})

    def test_h5_closed_trade_roundtrips_profile_key_and_tick_trail(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pm = PositionManager(Path(td))
            t0 = _ist(2027, 1, 6, 15, 0)
            trail = ((t0.isoformat(), 100.0, 6000.0), ((t0 + timedelta(seconds=5)).isoformat(), 105.0, 6010.0))
            ct = m.ClosedTrade(
                trade_id="TRD_H5",
                lane=m.Lane.NSE_STOCKS,
                profile_key="CUSTOM_REL",
                symbol="RELIANCE",
                contract_key="NSE_FO|REL_CE",
                trading_symbol="RELIANCE 1300 CE",
                side=m.Side.CE,
                lot_size=250,
                lots=1,
                entry_ts=t0,
                exit_ts=t0 + timedelta(minutes=5),
                entry_fill=100.0,
                exit_fill=105.0,
                initial_opt_risk_pts=10.0,
                exit_reason="EXIT_RUNG1_FLOOR",
                gross_pnl_inr=1250.0,
                charges_inr=90.0,
                net_pnl_inr=1160.0,
                net_r=0.464,
                mfe_r=0.9,
                mae_r=-0.1,
                bars_held=1,
                active_rung_reached=1,
                tick_trail=trail,
                tick_size=0.05,
            )
            pm._append_closed_trade(ct)
            rec = json.loads((Path(td) / "trades.jsonl").read_text(encoding="utf-8").strip())
            self.assertEqual(rec["profile_key"], "CUSTOM_REL")
            reloaded = m.ClosedTrade.from_record(rec)
            self.assertEqual(reloaded.profile_key, "CUSTOM_REL")
            self.assertEqual(reloaded.tick_trail, trail)

    def test_m2_book_price_does_not_fallback_to_micro_stub_ref(self) -> None:
        from core.pricing import book_price_with_depth

        c = _sample_contract(exchange="MCX_FO", symbol="CRUDEOIL", lot_size=100, tick_size=0.1)
        q = m.Quote(
            instrument_key=c.instrument_key,
            ts=_ist(2027, 1, 6, 16, 0),
            ltp=10.0,
            bid=0.05,
            ask=10.0,
            bid_depth=(m.DepthLevel(0.05, 500, 1),),
            ask_depth=(m.DepthLevel(10.0, 500, 1),),
        )
        px, _, _ = book_price_with_depth(q, c, m.OrderSide.SELL, 1, is_exit=True)
        self.assertIsNone(px)

    def test_m3_v3_unsubscribe_clears_needs_snapshot_keys(self) -> None:
        client = UpstoxV3FeedClient.__new__(UpstoxV3FeedClient)
        client._subscribed = {"MCX_FO|A"}
        client._needs_snapshot_keys = {"MCX_FO|A"}
        client._previous = {}
        client._ws = None
        client.connected = False
        asyncio.run(client.unsubscribe(["MCX_FO|A"]))
        self.assertNotIn("MCX_FO|A", client._needs_snapshot_keys)

    def test_m4_tick_recorder_flush_writes_before_close(self) -> None:
        from feed.tick_recorder import TickRecorder

        with tempfile.TemporaryDirectory() as td:
            rec = TickRecorder(Path(td), flush_interval_sec=60.0)
            try:
                q = m.Quote(
                    instrument_key="MCX_FO|CRUDEOIL_6000_CE",
                    ts=_ist(2027, 1, 6, 16, 0),
                    ltp=100.0,
                    bid=99.9,
                    ask=100.1,
                )
                self.assertTrue(rec.record(q, trade_qty=1, symbol="CRUDEOIL"))
                rec.flush()
                files = list(Path(td).rglob("*.jsonl.gz"))
                self.assertEqual(len(files), 1)
            finally:
                rec.close()

    def test_l3_risk_manager_reset_for_day_monotonic(self) -> None:
        rm = RiskManager()
        rm.reset_for_day(date(2027, 1, 10))
        rm._lane_trades["MCX_CRUDE"] = 3
        rm.reset_for_day(date(2027, 1, 9))
        self.assertEqual(rm._day, date(2027, 1, 10))
        self.assertEqual(rm._lane_trades["MCX_CRUDE"], 3)

    def test_l1_5_extra_rungs_validation_rejects_duplicates_and_non_monotonic(self) -> None:
        bad = SimpleNamespace(**{k: getattr(tp, k) for k in dir(tp) if k.isupper()})
        bad_profs = {k: dict(v) for k, v in tp.PROFILE_CONFIGS.items()}
        bad_profs["CRUDEOIL"]["extra_rungs"] = ((0.65, 0.15), (0.65, 0.20))
        bad.PROFILE_CONFIGS = bad_profs
        with self.assertRaises(cfg.ConfigValidationError):
            cfg.validate_config(check_env_exists=False, params_mod=bad)

    def test_l2_4_candle_fetcher_guards_short_candles_and_bad_interval(self) -> None:
        import io
        from unittest.mock import patch
        from feed.candle_fetcher import fetch_v3_candles

        payload = json.dumps({"data": {"candles": [["2027-01-06T09:15:00+05:30", 100, 101]]}}).encode()

        class _FakeResp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.close()

        with (
            patch("feed.candle_fetcher.read_access_token_readonly", return_value="tok"),
            patch("feed.candle_fetcher.https_urlopen", return_value=_FakeResp(payload)),
        ):
            bars = fetch_v3_candles("NSE_EQ|TEST", "minutes", "bad_int", 1)
        self.assertEqual(bars, [])

    def test_l2_5_retry_live_honors_retry_after(self) -> None:
        from feed.upstox_broker_api import retry_live_zero_fallback

        sleeps: list[float] = []
        attempts = 0

        def _flaky():
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                e = RuntimeError("429")
                setattr(e, "retry_after_sec", 4.5)
                raise e
            return {"ok": True}

        res = retry_live_zero_fallback(_flaky, retry_delay_sec=2.0, max_attempts=2, sleep_fn=sleeps.append)
        self.assertEqual(res, {"ok": True})
        self.assertEqual(sleeps, [4.5])

    def test_l2_7_micro_snapshot_is_read_only(self) -> None:
        from feed.market_data import _MicroTracker

        tr = _MicroTracker("MCX_FO|TEST")
        t0 = _ist(2027, 1, 6, 16, 0)
        q = m.Quote("MCX_FO|TEST", t0, ltp=100.0, bid=99.9, ask=100.1)
        tr.on_tick(q, 10)
        before = len(tr._ofi_win)
        tr.snapshot(now=t0 + timedelta(minutes=10))
        self.assertEqual(len(tr._ofi_win), before)

    def test_h2_dashboard_retains_state_lock_and_logs_tail(self) -> None:
        from dashboard.paper_dashboard import create_app

        lock = threading.RLock()
        app = create_app(lambda: {}, state_lock=lock)
        self.assertIs(app.dashboard_ctx.state_lock, lock)

    def test_l5_3_shadow_lab_check_clock_exits_enforces_eod(self) -> None:
        from feed.market_data import MarketDataStore

        with tempfile.TemporaryDirectory() as td:
            lab = ShadowStrategyLab(
                ghosts_filename="g.jsonl",
                state_filename="s.json",
                reports_dir=Path(td),
            )
            md = MarketDataStore()
            c = _sample_contract(exchange="NSE_FO", symbol="RELIANCE", lot_size=250, tick_size=0.05)
            t_ent = _ist(2027, 1, 6, 10, 0)
            q_ent = m.Quote(
                c.instrument_key, t_ent, ltp=100.0, bid=99.9, ask=100.1,
                bid_depth=(m.DepthLevel(99.9, 500, 1),),
                ask_depth=(m.DepthLevel(100.1, 500, 1),),
                delta=0.5,
            )
            sp = lab.spawn_blocked_ghost(
                filter_reason="EVAPORATING_BID",
                profile_key="NSE_STOCK",
                symbol="RELIANCE",
                side=m.Side.CE,
                bar_ts=t_ent,
                underlying_px=1300.0,
                atr_val=10.0,
                contract=c,
                quote=q_ent,
                now=t_ent,
                fallback_delta=0.5,
            )
            self.assertIsNotNone(sp)
            t_eod = _ist(2027, 1, 6, 15, 20)
            q_eod = m.Quote(
                c.instrument_key, t_eod, ltp=110.0, bid=109.9, ask=110.1,
                bid_depth=(m.DepthLevel(109.9, 500, 1),),
                ask_depth=(m.DepthLevel(110.1, 500, 1),),
            )
            md.quotes[c.instrument_key] = q_eod
            closed = lab.check_clock_exits(md, t_eod)
            self.assertEqual(closed, 1)
            self.assertEqual(len(lab.open_shadows), 0)

    def test_c1_u5_strategy_greek_lookup_is_nonblocking_and_batched(self) -> None:
        from strategy.strategy_engine import StrategyEngine

        calls: list[list[str]] = []
        done = threading.Event()

        class _FakeBroker:
            def get_option_greek(self, keys, **kwargs):
                calls.append(list(keys))
                done.set()
                return {"data": {k: {"delta": 0.52} for k in keys}}

        with tempfile.TemporaryDirectory() as td:
            eng = StrategyEngine(
                market_data=cast(Any, SimpleNamespace()),
                resolver=cast(Any, SimpleNamespace()),
                risk_manager=cast(Any, SimpleNamespace()),
                reports_dir=Path(td),
                broker_api=_FakeBroker(),
            )
            eng._prefetch_option_greeks_async(["MCX_FO|A", "MCX_FO|B"])
            self.assertTrue(done.wait(timeout=2.0))
            # Allow cache write to complete
            deadline = threading.Event()
            for _ in range(20):
                with eng._greek_lock:
                    if "MCX_FO|A" in eng._greek_cache:
                        break
                deadline.wait(0.02)
            self.assertEqual(calls, [["MCX_FO|A", "MCX_FO|B"]])
            c = _sample_contract(exchange="MCX_FO", symbol="CRUDEOIL", lot_size=100, tick_size=0.1)
            c_a = SimpleNamespace(instrument_key="MCX_FO|A")
            q_none = SimpleNamespace(delta=None)
            self.assertAlmostEqual(
                eng._resolve_live_delta(cast(Any, c_a), cast(Any, q_none), allow_rest=False) or 0.0,
                0.52,
                places=2,
            )

    def test_h_api_4_normalize_tick_size_all_paise(self) -> None:
        from feed.instrument_resolver import _normalize_tick_size

        self.assertEqual(_normalize_tick_size(1.0), 0.01)
        self.assertEqual(_normalize_tick_size(5.0), 0.05)
        self.assertEqual(_normalize_tick_size(10.0), 0.1)
        self.assertEqual(_normalize_tick_size(50.0), 0.5)
        self.assertEqual(_normalize_tick_size(100.0), 1.0)
        self.assertEqual(_normalize_tick_size(500.0), 5.0)
        self.assertEqual(_normalize_tick_size(1000.0), 10.0)
        self.assertIsNone(_normalize_tick_size(0.0, None))

    def test_h_api_2_parse_broker_market_timings(self) -> None:
        payload = {
            "status": "success",
            "data": [
                {
                    "exchange": "MCX",
                    "start_time": int(_ist(2026, 12, 30, 9, 0).timestamp() * 1000),
                    "end_time": int(_ist(2026, 12, 30, 23, 55).timestamp() * 1000),
                },
                {
                    "exchange": "NSE",
                    "start_time": int(_ist(2026, 12, 30, 9, 15).timestamp() * 1000),
                    "end_time": int(_ist(2026, 12, 30, 15, 30).timestamp() * 1000),
                },
                {
                    "exchange": "NFO",
                    "start_time": int(_ist(2026, 12, 30, 9, 15).timestamp() * 1000),
                    "end_time": int(_ist(2026, 12, 30, 15, 45).timestamp() * 1000),
                },
            ],
        }
        wins = clock.parse_broker_market_timings(payload, target_date=date(2026, 12, 30))
        self.assertEqual(wins["MCX_FO"], (900, 2355))
        self.assertEqual(wins["NSE_EQ"], (915, 1530))
        self.assertEqual(wins["NSE_FO"], (915, 1545))

    def test_u1_u8_v3_pb2_decodes_cas_rho_and_iep(self) -> None:
        client = UpstoxV3FeedClient.__new__(UpstoxV3FeedClient)
        client._pb2 = __import__("feed.MarketDataFeed_pb2", fromlist=["FeedResponse"])
        client._subscribed = set()
        client._needs_snapshot_keys = set()
        client._previous = {}
        client._on_market_info = None
        client.segment_status = {}
        client.cas_market_status = {}
        client.pre_open_session_status = {}
        client.expiring_index_status = {}
        client.last_market_info_ts = None
        client.last_tick_ts = None
        client.out_of_order_frames = 0
        client.deduped_quotes = 0

        fr = client._pb2.FeedResponse()
        fr.type = client._pb2.live_feed
        fr.currentTs = int(_ist(2026, 12, 30, 15, 32).timestamp() * 1000)
        fr.marketInfo.segmentStatus["MCX_FO"] = client._pb2.NORMAL_OPEN
        fr.marketInfo.casMarketStatus["NSE_EQ"].status = "OPEN"
        fr.marketInfo.casMarketStatus["NSE_EQ"].updatedTime = fr.currentTs
        fr.marketInfo.preOpenSessionStatus["NSE_EQ"].status = "END"
        fr.marketInfo.expiringIndexStatus["NSE_FO"].status = "ACTIVE"
        feed_msg = fr.feeds["MCX_FO|TEST_OPT"]
        mff = feed_msg.fullFeed.marketFF
        mff.ltpc.ltp = 100.0
        mff.ltpc.ltt = fr.currentTs
        mff.ltpc.cp = 95.0
        mff.ltpc.ctsVwap.value = 98.5
        mff.optionGreeks.delta = 0.52
        mff.optionGreeks.rho = 0.14
        mff.iep = 99.0
        mff.ieq = 120
        mff.iiqTotal = 40
        mff.casEligible = True

        quotes = client.decode_protobuf_frame(fr.SerializeToString())
        self.assertEqual(len(quotes), 1)
        q = quotes[0]
        self.assertAlmostEqual(q.rho or 0.0, 0.14, places=4)
        self.assertAlmostEqual(q.iep or 0.0, 99.0, places=4)
        self.assertAlmostEqual(q.cts_vwap or 0.0, 98.5, places=4)
        self.assertEqual(q.ieq, 120)
        self.assertEqual(q.iiq_total, 40)
        self.assertTrue(q.cas_eligible)
        self.assertEqual(client.cas_market_status["NSE_EQ"]["status"], "OPEN")
        self.assertEqual(client.pre_open_session_status["NSE_EQ"]["status"], "END")
        self.assertEqual(client.expiring_index_status["NSE_FO"]["status"], "ACTIVE")

    def test_u7_broker_api_headers_mcx_chain_guard_and_quote_batch(self) -> None:
        from feed.upstox_broker_api import UpstoxBrokerAPI

        seen_urls: list[str] = []

        def _fake_open(req, timeout):
            del timeout
            seen_urls.append(req.full_url)
            return {"status": "success", "data": {"K": {"last_price": 1.0}}}

        api = UpstoxBrokerAPI(token_provider=lambda: "tok", http_opener=_fake_open)
        hdrs = api._headers()
        self.assertIn("User-Agent", hdrs)
        self.assertTrue(hdrs["User-Agent"])
        with self.assertRaises(ValueError):
            api.get_option_chain_v2("MCX_FO|584777", "2027-01-19")
        keys = [f"NSE_FO|{i}" for i in range(505)]
        res = api.get_full_quotes_v3(keys, max_attempts=1)
        self.assertEqual(len(seen_urls), 2)
        self.assertIn("K", res["data"])

    def test_h_api_1_daemon_brokerage_uses_units_not_lots_for_mcx(self) -> None:
        import daemon as dm

        calls: list[dict[str, Any]] = []
        done = threading.Event()

        class _FakeBroker:
            def get_brokerage(self, **kwargs):
                calls.append(kwargs)
                done.set()
                return {"data": {"charges": {"total": 45.34}}}

        d = dm.ExpansionDaemon.__new__(dm.ExpansionDaemon)
        d.broker_api = cast(Any, _FakeBroker())
        d._brokerage_lock = threading.Lock()
        d._brokerage_cache = {}
        d._brokerage_inflight = set()
        d._brokerage_forbidden = False
        d._brokerage_backoff_until_mono = 0.0
        c = _sample_contract(exchange="MCX_FO", symbol="CRUDEOIL", lot_size=100, tick_size=0.1)
        self.assertIsNone(d._get_brokerage_charges(c, "SELL", 1, 100.0))
        self.assertTrue(done.wait(timeout=2.0))
        self.assertEqual(calls[0]["quantity"], 100)


class TestRRungAntiFabricationInvariants(unittest.TestCase):
    def test_config_rejects_min_opt_risk_pct_above_4pct_cap(self) -> None:
        cfg.validate_config(check_env_exists=False)
        for pkey, prof in cfg.PROFILES.items():
            self.assertLessEqual(prof.min_opt_risk_pct, 0.04, pkey)

        bad = SimpleNamespace(**{k: getattr(tp, k) for k in dir(tp) if k.isupper()})
        bad_profs = {k: dict(v) for k, v in tp.PROFILE_CONFIGS.items()}
        bad_profs["NATGASMINI"]["min_opt_risk_pct"] = 0.06
        bad.PROFILE_CONFIGS = bad_profs
        with self.assertRaises(cfg.ConfigValidationError):
            cfg.validate_config(check_env_exists=False, params_mod=bad)

    def test_positive_rung_floors_always_exceed_be_buf_plus_2_ticks(self) -> None:
        for pkey, prof in cfg.PROFILES.items():
            entry = 100.0
            risk = 5.0
            tick = 0.05
            be_buf = 1.25  # Intentionally > 0.25R (1.25) so floor guard must lift it
            min_expected = entry + be_buf + 2.0 * tick
            # Check bridge rung (if any), R1, and R2
            for mfe_r in (0.70, prof.rung1_arm_r + 0.05, prof.rung2_arm_r + 0.05):
                peak = entry + mfe_r * risk
                _stage, new_sl, _rung, _exit = evaluate_classic_three_rung(
                    entry_fill=entry,
                    peak_bid=peak,
                    live_bid=peak,
                    opt_risk_pts=risk,
                    be_buf_pts=be_buf,
                    tick_size=tick,
                    profile=prof,
                    cur_sl=entry - risk,
                    active_rung=0,
                )
                if mfe_r >= prof.rung1_arm_r or (prof.extra_rungs and mfe_r >= prof.extra_rungs[0][0]):
                    self.assertGreaterEqual(
                        new_sl,
                        min_expected - 1e-9,
                        f"{pkey} at {mfe_r}R locked {new_sl} < net-positive floor {min_expected}",
                    )

    def test_strategy_engine_rejects_inflated_1r_floor(self) -> None:
        from strategy.strategy_engine import StrategyEngine

        with tempfile.TemporaryDirectory() as td:
            c = _sample_contract(exchange="MCX_FO", symbol="NATGASMINI", lot_size=250, tick_size=0.1)
            now = _ist(2027, 1, 6, 16, 0)
            q = m.Quote(
                instrument_key=c.instrument_key,
                ts=now,
                ltp=100.0,
                bid=99.8,
                ask=100.0,
                bid_depth=(m.DepthLevel(99.8, 50),),
                ask_depth=(m.DepthLevel(100.0, 50),),
                vtt=500,
                delta=0.50,
            )
            fake_md = SimpleNamespace(
                latest_quote=lambda k: q if k == c.instrument_key else None,
                microstructure=lambda k, now=None: SimpleNamespace(
                    ticks_seen=1, top3_flow_ratio=1.0, ofi_ready=False, ofi_z=0.0,
                    oi=0, oi_delta_5m=None, oi_delta_15m=None, oi_regime=None,
                    iv=None, iv_delta_5m=None, iv_5m_ready=False, atp=0.0,
                    tape_delta_60s=0.0, micro_skew_avg=0.0, tbq_tsq_ratio=None,
                ),
            )
            fake_res = SimpleNamespace(
                resolve_aligned_expiry=lambda sym, dte, d: date(2027, 1, 20),
                resolve_strikes=lambda sym, px, side, exp: (c, None),
                resolve_strike_band=lambda sym, px, side, exp, width=1: [c],
            )
            eng = StrategyEngine(
                market_data=cast(Any, fake_md),
                resolver=cast(Any, fake_res),
                risk_manager=cast(Any, SimpleNamespace()),
                reports_dir=Path(td),
            )
            # Tiny ATR = 0.5 -> raw_struct = 0.5 * 1.60 * 0.5 = 0.40 pts vs 1.5% floor = 1.50 pts (3.75x > 1.50x)
            bar = m.Bar("MCX_FO|NG_FUT", 5, now, 300.0, 301.0, 299.5, 300.5, 1000)
            snap = SimpleNamespace(atr14=0.5, vwap=300.0, adx14=15.0, er_13=0.2, vol_ratio=1.2)
            ev, sig, verdict = eng._finalize_entry(
                "NATGASMINI", "NATGASMINI", m.Side.CE, bar, cast(Any, snap),
                "ORB_SQUEEZE_BO", "SIG_INF", [], {}, now,
            )
            self.assertIsNone(sig)
            self.assertIsNone(verdict)
            assert ev is not None
            self.assertEqual(ev.reason_code, "RISK_FLOOR_INFLATED")

    def test_v7_inr_step_ladder_shadow_variant_mechanics(self) -> None:
        from shadow.shadow_evaluator import ShadowEvaluator

        with tempfile.TemporaryDirectory() as td:
            ev = ShadowEvaluator(reports_dir=Path(td))
            t0 = _ist(2027, 1, 6, 16, 0)
            # 2 lots CRUDEOIL (200 units): 1 pt = ₹200. Entry = 200.0.
            # Confirmed peak requires 2 ticks at/above each milestone (min(prev, curr)).
            # Milestones on 2L:
            #   init SL: -₹2,000 -> 190.0
            #   +₹1,000 (205.0) -> SL -₹500 (197.5)
            #   +₹1,600 (208.0) -> SL +₹600 (203.0)
            #   +₹2,000 (210.0) -> SL +₹1,000 (205.0)
            #   +₹3,000 (215.0) -> SL +₹2,000 (210.0)
            #   +₹4,000 (220.0) -> SL +₹3,500 (217.5)
            #   +₹4,800 (224.0) -> SL +₹4,300 (221.5)
            #   pullback to 221.4 -> EXIT_INR_TRAIL
            bids = [
                (205.0, 5900.0), (205.0, 5900.0),  # underlying below SL=5960 must NOT stop INR ladder
                (208.0, 6010.0), (208.0, 6010.0),
                (210.0, 6020.0), (210.0, 6020.0),
                (215.0, 6040.0), (215.0, 6040.0),
                (220.0, 6060.0), (220.0, 6060.0),
                (224.0, 6080.0), (224.0, 6080.0),
                (221.4, 6070.0),
            ]
            trail = tuple(
                ((t0 + timedelta(seconds=i * 5)).isoformat(), b, u)
                for i, (b, u) in enumerate(bids, 1)
            )
            trade = m.ClosedTrade(
                trade_id="TRD_V7_INR",
                lane=m.Lane.MCX_CRUDE,
                profile_key="CRUDEOIL",
                symbol="CRUDEOIL",
                contract_key="MCX_FO|CRUDEOIL_6000_CE",
                trading_symbol="CRUDEOIL 6000 CE",
                side=m.Side.CE,
                lot_size=100,
                lots=2,
                entry_ts=t0,
                exit_ts=t0 + timedelta(minutes=5),
                entry_fill=200.0,
                exit_fill=210.0,
                initial_opt_risk_pts=25.0,  # Intentionally different from INR ladder's 10.0 pts (-₹2,000)
                exit_reason="EXIT_RUNG1_FLOOR",
                gross_pnl_inr=2000.0,
                charges_inr=90.0,
                net_pnl_inr=1910.0,
                net_r=0.382,
                mfe_r=0.96,
                mae_r=-0.05,
                bars_held=1,
                active_rung_reached=1,
                underlying_entry=6000.0,
                underlying_sl=5960.0,
                tick_trail=trail,
                tick_size=0.1,
            )
            vspec = cfg.SHADOW_VARIANTS["V7_INR_STEP_LADDER"]
            tracker = ev._build_tracker(trade, "V7_INR_STEP_LADDER", vspec)
            self.assertAlmostEqual(tracker.cur_sl, 190.0, places=2)
            self.assertAlmostEqual(tracker.r_pts, 10.0, places=2)

            res, pending = ev._replay_variant_with_state(trade, "V7_INR_STEP_LADDER", vspec)
            self.assertIsNone(pending)
            self.assertEqual(res["exit_reason"], "EXIT_INR_TRAIL")
            # 221.4 minus 2-tick exit slippage (0.2) = 221.2 -> gross +₹4,240
            self.assertAlmostEqual(float(res["exit_price"]), 221.2, places=2)
            self.assertGreater(float(res["net_pnl_inr"]), 4000.0)


class TestDashboardAuditFixes20261231(unittest.TestCase):
    def test_forensics_action_cards_use_paired_bakeoff_delta(self) -> None:
        from dashboard.forensics import _build_action_cards

        overall = {"n": 276, "net": -47362.0}
        shadow_bakeoff = [
            {"variant": "LIVE", "is_live": True, "is_legacy": False, "n": 276, "delta_val": 0.0},
            {
                "variant": "V4_MID_BE_070",
                "is_live": False,
                "is_legacy": False,
                "n": 3,
                "net_s": "+₹3,900",
                "paired_live_net_s": "+₹1,594",
                "delta_s": "+₹2,306",
                "delta_val": 2306.0,
                "promote_ready": False,
            },
            {
                "variant": "V3_R_TIGHT_TRAIL",
                "is_live": False,
                "is_legacy": False,
                "n": 33,
                "net_s": "-₹5,800",
                "paired_live_net_s": "-₹13,933",
                "delta_s": "+₹8,133",
                "delta_val": 8133.0,
                "promote_ready": True,
            },
        ]
        cards = _build_action_cards(overall, [], [], [], shadow_bakeoff)
        exit_cards = [c for c in cards if c["tag"] == "EXIT"]
        self.assertEqual(len(exit_cards), 1)
        self.assertIn("V3_R_TIGHT_TRAIL", exit_cards[0]["title"])
        self.assertIn("+₹8,133", exit_cards[0]["detail"])
        self.assertIn("33 paired trades", exit_cards[0]["detail"])
        self.assertNotIn("47,362", exit_cards[0]["detail"])

    def test_shadow_bakeoff_ties_not_counted_as_winning_days(self) -> None:
        from dashboard.forensics import _build_shadow_bakeoff

        rows = [
            {
                "date": "2026-12-29",
                "_actual_net": -500.0,
                "_actual_net_r": -0.5,
                "_actual_gb_inr": 0.0,
                "_mfe_r": 0.1,
                "_one_r": 1000.0,
                "_variants": {
                    "V0_BASELINE": {"net_pnl_inr": -500.0, "net_r": -0.5, "exit_reason": "EXIT_OPT_SL"},
                    "V8_R045_SHIELD": {"net_pnl_inr": -500.0, "net_r": -0.5, "exit_reason": "EXIT_OPT_SL"},
                },
            }
        ]
        bake = _build_shadow_bakeoff(rows, variant_keys=("V0_BASELINE", "V8_R045_SHIELD"))
        by_v = {b["variant"]: b for b in bake}
        self.assertEqual(by_v["V0_BASELINE"]["day_win_pct_s"], "0% (0/1d)")
        self.assertEqual(by_v["V8_R045_SHIELD"]["day_win_pct_s"], "0% (0/1d)")

    def test_phase3_gate_row_preserves_none_as_dash(self) -> None:
        from dashboard.paper_dashboard import _format_phase3_gate_row

        row = _format_phase3_gate_row(
            "MCX_CRUDE|MICRO_LEVEL_IGNITION",
            {
                "n": 3,
                "min_n": 60,
                "wins": 1,
                "win_rate_pct": 33.3,
                "net_pnl_inr": -1334.0,
                "slippage_1_5x_net_inr": -1500.0,
                "slippage_1_5x_mean_r": -0.5,
                "fee_drag_pct": 18.0,
                "top1_share_pct": None,
                "ex_top2_net_inr": None,
                "h1_mean_r": None,
                "h2_mean_r": None,
                "half_split_pass": False,
                "bootstrap": {"prob_pos_pct": 12.0},
                "verdict": "HOLD_INSUFFICIENT_SAMPLE",
                "kill_reasons": [],
            },
        )
        self.assertEqual(row["top1_s"], "—")
        self.assertEqual(row["ex_top2_s"], "—")
        self.assertEqual(row["ex_top2_sign"], 0)
        self.assertEqual(row["half_split_s"], "—")

    def test_instrument_lab_excludes_nse_filter_from_mcx_profiles(self) -> None:
        from dashboard.instrument_lab import _profile_filters_map

        crude_f = _profile_filters_map("CRUDEOIL")
        ng_f = _profile_filters_map("NATGASMINI")
        nse_f = _profile_filters_map("NSE_STOCK")
        self.assertNotIn("COUNTER_NIFTY_WEAK_RS", crude_f)
        self.assertNotIn("COUNTER_NIFTY_WEAK_RS", ng_f)
        self.assertIn("COUNTER_NIFTY_WEAK_RS", nse_f)
        self.assertNotIn("MCX_BOOK_FLOW_DEAD_BAND", nse_f)

    def test_live_view_gross_charges_net_reconcile_and_lanes_summary(self) -> None:
        from dashboard.paper_dashboard import _build_live_view

        today_iso = clock.now_ist().date().isoformat()
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            closed = {
                "trade_id": "T_LIVE_1",
                "lane": "MCX_CRUDE",
                "symbol": "CRUDEOIL",
                "trading_symbol": "CRUDEOIL 6000 CE",
                "side": "CE",
                "lot_size": 100,
                "lots": 1,
                "entry_ts": f"{today_iso}T10:00:00+05:30",
                "exit_ts": f"{today_iso}T10:15:00+05:30",
                "entry_fill": 100.0,
                "exit_fill": 110.0,
                "initial_opt_risk_pts": 10.0,
                "exit_reason": "EXIT_RUNG1_FLOOR",
                "gross_pnl_inr": 1000.0,
                "charges_inr": 80.0,
                "net_pnl_inr": 920.0,
                "net_r": 0.92,
                "mfe_r": 1.1,
                "mae_r": -0.1,
            }
            (rdir / "trades.jsonl").write_text(json.dumps(closed) + "\n", encoding="utf-8")
            st = {
                "open_positions": [
                    {
                        "position_id": "P_1",
                        "symbol": "NATGASMINI",
                        "trading_symbol": "NATGASMINI 300 CE",
                        "lane": "MCX_NATGAS",
                        "side": "CE",
                        "lots": 1,
                        "lot_size": 250,
                        "entry_fill": 20.0,
                        "last_live_bid": 22.0,
                        "current_opt_sl": 18.0,
                        "unrealized_inr": 500.0,
                        "entry_charges_inr": 45.0,
                        "net_unrealized_inr": 455.0,
                        "open_risk_inr": 500.0,
                    }
                ],
                "lane_status": {
                    "MCX_CRUDE": {"manual_paused": False, "lock_reason": "", "day_pnl_inr": 920.0, "trades_today": 1},
                    "MCX_NATGAS": {"manual_paused": True, "lock_reason": "", "day_pnl_inr": 0.0, "trades_today": 0},
                    "NSE_STOCKS": {"manual_paused": False, "lock_reason": "DAILY_CAP", "day_pnl_inr": -500.0, "trades_today": 2},
                },
            }
            lv = _build_live_view(st, rdir, clock.now_ist())
            sm = lv["summary"]
            # Closed (+1000 gross, 80 chg, +920 net) + Open (+500 gross, 45 chg, +455 net)
            self.assertEqual(sm["gross_s"], "+₹1,500")
            self.assertEqual(sm["charges_s"], "₹125")
            self.assertEqual(sm["net_s"], "+₹1,375")
            self.assertEqual(sm["realized_s"], "+₹920")
            self.assertEqual(sm["unrealized_s"], "+₹455")
            # Only MCX_CRUDE is active (NATGAS paused, NSE locked)
            self.assertEqual(sm["lanes_summary_s"], "1/3 Active")
            self.assertEqual(sm["lanes_summary_tone"], "warn")

            closed_rows = lv["today_closed"]
            self.assertEqual(len(closed_rows), 1)
            crow = closed_rows[0]
            # oneR = 10 risk pts * 100 units = ₹1,000; MFE 1.1R -> peak +₹1,100
            self.assertEqual(crow["mfe_s"], "+1.10R")
            self.assertEqual(crow["mfe_inr_s"], "+₹1,100")
            # Canonical giveback: 1.1R*₹1,000 - ₹920 net = ₹180 = 0.18R
            self.assertEqual(crow["gb_s"], "₹180")
            self.assertEqual(crow["gb_r_s"], "0.18R")
            self.assertTrue(crow["gb_amb"])

    def test_closed_trade_zero_mfe_giveback_is_muted_zero(self) -> None:
        from dashboard.paper_dashboard import _build_live_view

        today_iso = clock.now_ist().date().isoformat()
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            rec = {
                "trade_id": "T_LIVE_0",
                "lane": "NSE_STOCKS",
                "symbol": "SBIN",
                "trading_symbol": "SBIN 1080 PE",
                "side": "PE",
                "lot_size": 750,
                "lots": 1,
                "entry_ts": f"{today_iso}T10:00:00+05:30",
                "exit_ts": f"{today_iso}T10:05:00+05:30",
                "initial_opt_risk_pts": 12.0,
                "net_pnl_inr": -1886.0,
                "net_r": -1.4,
                "mfe_r": 0.0,
            }
            (rdir / "trades.jsonl").write_text(json.dumps(rec) + "\n", encoding="utf-8")
            lv = _build_live_view({"open_positions": [], "lane_status": {}}, rdir, clock.now_ist())
            row = lv["today_closed"][0]
            self.assertEqual(row["mfe_inr_s"], "₹0")
            self.assertEqual(row["gb_s"], "₹0")
            self.assertEqual(row["gb_r_s"], "0.00R")
            self.assertFalse(row["gb_amb"])

    def test_option_positioning_read_scoring_and_no_fabrication(self) -> None:
        from dashboard.analytics import build_option_positioning_read, build_tape_movement_read

        # Missing / empty payloads stay explicitly WARMING (never BALANCED).
        miss = build_option_positioning_read(None)
        self.assertFalse(miss["ready"])
        self.assertEqual(miss["verdict_s"], "WARMING")
        self.assertFalse(build_option_positioning_read({})["ready"])
        self.assertFalse(
            build_option_positioning_read(
                {"ce_prem_chg": None, "pe_prem_chg": None, "pcr": None}
            )["ready"]
        )

        # Closed exchange & stale quote states never show live reads.
        closed = build_option_positioning_read(
            {"ce_prem_chg": 10.0, "pe_prem_chg": -10.0},
            underlying={"exchange": "NSE_FO", "exchange_open": False},
        )
        self.assertFalse(closed["ready"])
        self.assertEqual(closed["verdict_s"], "CLOSED")
        self.assertIn("NSE session closed", closed["reason_s"])

        stale = build_option_positioning_read(
            {"ce_prem_chg": 10.0, "pe_prem_chg": -10.0, "latest_quote_age_s": 300.0},
            underlying={"exchange": "MCX_FO", "exchange_open": True},
        )
        self.assertFalse(stale["ready"])
        self.assertEqual(stale["verdict_s"], "STALE")
        self.assertEqual(stale["tone"], "warn")
        self.assertIn("5m", stale["reason_s"])

        # Textbook bullish rally with put writing: 15m prem (+2) + PE Write (+1)
        # + PCR↑ confirmed by rising underlying (+1) = +4 CALL FAVORED (no cancel!).
        call_raw = {
            "ce_prem_chg": 12.0,
            "pe_prem_chg": -10.0,
            "ce_prem_chg_15m": 6.2,
            "pe_prem_chg_15m": -4.1,
            "ce_oi": 100_000,
            "pe_oi": 120_000,
            "ce_oi_d15": 100,
            "ce_oi_d15_base": 100_000,
            "pe_oi_d15": 4_800,
            "pe_oi_d15_base": 120_000,
            "pcr": 1.20,
            "pcr_delta_15m": 0.05,
        }
        call = build_option_positioning_read(
            call_raw, underlying={"exchange_open": True, "mom_15m_pct": 0.45}
        )
        self.assertTrue(call["ready"])
        self.assertEqual(call["verdict_s"], "CALL FAVORED")
        self.assertEqual(call["tone"], "pos")
        self.assertEqual(call["score_s"], "+4")
        self.assertIn("15m CE +6.2% / PE -4.1%", call["reason_s"])
        self.assertIn("PE Write", call["reason_s"])
        self.assertIn("PCR↑ conf", call["reason_s"])
        self.assertIn("Day CE +12.0% / PE -10.0%", call["day_s"])
        self.assertIn("Display-only", call["title_s"])

        # Textbook sell-off with call writing: 15m prem (-2) + CE Write (-1)
        # + PCR↓ confirmed by falling underlying (-1) = -4 PUT FAVORED.
        put_raw = {
            "ce_prem_chg": 15.0,  # Morning gap-up still green on Day%
            "pe_prem_chg": -14.0,
            "ce_prem_chg_15m": -6.0,
            "pe_prem_chg_15m": 5.0,
            "ce_oi": 100_000,
            "pe_oi": 80_000,
            "ce_oi_d15": 4_000,
            "ce_oi_d15_base": 100_000,
            "pe_oi_d15": 0,
            "pe_oi_d15_base": 80_000,
            "pcr": 0.80,
            "pcr_delta_15m": -0.05,
        }
        put = build_option_positioning_read(
            put_raw, underlying={"exchange_open": True, "mom_15m_pct": -0.40}
        )
        self.assertEqual(put["verdict_s"], "PUT FAVORED")
        self.assertEqual(put["tone"], "neg")
        self.assertEqual(put["score_s"], "-4")
        # Intraday shift drives verdict while Day% remains visible to flag reversal.
        self.assertIn("CE Write", put["reason_s"])
        self.assertIn("PCR↓ conf", put["reason_s"])
        self.assertEqual(put["day_s"], "Day CE +15.0% / PE -14.0%")

        # PCR divergence (falling PCR while Calls surge & price rises) scores 0,
        # never canceling out a live Call move.
        div = build_option_positioning_read(
            {
                "ce_prem_chg_15m": 5.0,
                "pe_prem_chg_15m": -3.0,
                "pcr": 0.85,
                "pcr_delta_15m": -0.05,
            },
            underlying={"exchange_open": True, "mom_15m_pct": 0.30},
        )
        self.assertEqual(div["verdict_s"], "CALL LEAN")
        self.assertEqual(div["score_s"], "+2")
        self.assertIn("PCR div", div["reason_s"])

        balanced = build_option_positioning_read(
            {"ce_prem_chg_15m": 0.2, "pe_prem_chg_15m": 0.1, "pcr": 1.0, "pcr_delta_15m": 0.0}
        )
        self.assertEqual(balanced["verdict_s"], "BALANCED")
        self.assertEqual(balanced["tone"], "neu")
        self.assertEqual(balanced["score_s"], "+0")

        # Day%-only fallback is strictly capped at ±1 (LEAN, never FAVORED).
        day_only = build_option_positioning_read({"ce_prem_chg": 20.0, "pe_prem_chg": -15.0})
        self.assertEqual(day_only["verdict_s"], "CALL LEAN")
        self.assertEqual(day_only["score_s"], "+1")
        self.assertIn("Intraday warming", day_only["reason_s"])

        # Movement/flow formatter: NSE includes RS, MCX omits RS, closed stays explicit.
        mv_nse = build_tape_movement_read(
            {
                "exchange": "NSE_FO",
                "mom_5m_pct": 0.24,
                "day_range_pos": 82.0,
                "rs_vs_nifty_pct": 0.55,
                "oi_regime": "LONG_BUILDUP",
                "rt_bias": "BUY_FLOW",
                "ofi_ready": True,
                "ofi_z": 1.42,
            },
            exchange_open=True,
        )
        self.assertEqual(mv_nse["mom_s"], "5m +0.24%")
        self.assertEqual(mv_nse["mom_sign"], 1)
        self.assertEqual(mv_nse["meta_s"], "R82% · RS +0.55%")
        self.assertEqual(mv_nse["sub_s"], "Long Bld · Buy Flow · OFI +1.42")
        self.assertEqual(mv_nse["sub_tone"], "pos")

        mv_mcx = build_tape_movement_read(
            {
                "exchange": "MCX_FO",
                "mom_5m_pct": -0.18,
                "day_range_pos": 20.0,
                "rs_vs_nifty_pct": 0.99,
                "oi_regime": "SHORT_BUILDUP",
            },
            exchange_open=True,
        )
        self.assertEqual(mv_mcx["meta_s"], "R20%")
        self.assertEqual(mv_mcx["sub_s"], "Short Bld")
        self.assertEqual(mv_mcx["sub_tone"], "neg")

        mv_closed = build_tape_movement_read({"exchange": "NSE_FO"}, exchange_open=False)
        self.assertFalse(mv_closed["ready"])
        self.assertEqual(mv_closed["sub_s"], "Session closed")

    def test_option_positioning_snapshot_aggregates_observed_quotes(self) -> None:
        from feed.market_data import MarketDataStore

        md = MarketDataStore()
        ts = _ist(2027, 1, 1, 12, 0)
        expiry = date(2027, 1, 25)

        def _opt(key: str, strike: float, side: m.Side) -> m.Contract:
            return m.Contract(
                symbol="HDFCBANK",
                exchange="NSE_FO",
                instrument_key=key,
                trading_symbol=key,
                side=side,
                strike=strike,
                expiry=expiry,
                lot_size=550,
                tick_size=0.05,
            )

        ce = _opt("NSE_FO|CE840", 840.0, m.Side.CE)
        pe = _opt("NSE_FO|PE840", 840.0, m.Side.PE)
        ce_far = _opt("NSE_FO|CE860", 860.0, m.Side.CE)
        md.quotes[ce.instrument_key] = m.Quote(
            instrument_key=ce.instrument_key, ts=ts, ltp=120.0, bid=119.9, ask=120.1,
            oi=100_000, cp=100.0,
        )
        md.quotes[pe.instrument_key] = m.Quote(
            instrument_key=pe.instrument_key, ts=ts, ltp=80.0, bid=79.9, ask=80.1,
            oi=80_000, cp=100.0,
        )
        # Far strike without a PE pair and without OI delta must not skew base.
        md.quotes[ce_far.instrument_key] = m.Quote(
            instrument_key=ce_far.instrument_key, ts=ts, ltp=50.0, bid=49.9, ask=50.1,
            oi=200_000, cp=40.0,
        )
        snap = md.option_positioning_snapshot([ce, ce_far], [pe], 842.0, now=ts)
        self.assertTrue(snap["has_matched_strike"])
        self.assertEqual(snap["ce_atm_strike"], 840.0)
        self.assertEqual(snap["pe_atm_strike"], 840.0)
        self.assertEqual(snap["ce_prem_chg"], 20.0)
        self.assertEqual(snap["pe_prem_chg"], -20.0)
        self.assertEqual(snap["ce_oi"], 300_000)
        self.assertEqual(snap["pe_oi"], 80_000)
        self.assertAlmostEqual(snap["pcr"], 80_000 / 300_000, places=3)
        self.assertEqual(snap["latest_quote_age_s"], 0.0)
        # No OI delta / price_ago history exist without ticks -> strictly None.
        self.assertIsNone(snap["ce_prem_chg_15m"])
        self.assertIsNone(snap["ce_oi_d15"])
        self.assertIsNone(snap["ce_oi_d15_base"])
        self.assertIsNone(snap["pcr_delta_15m"])

        # Seed a clean 14m tick history (strictly chronological) and confirm
        # matched-base OI & intraday premium change.
        md2 = MarketDataStore()
        t_old = _ist(2027, 1, 1, 11, 46)
        md2.on_tick(
            m.Quote(
                instrument_key=ce.instrument_key, ts=t_old, ltp=100.0,
                bid=99.9, ask=100.1, oi=95_000, cp=100.0,
            )
        )
        md2.on_tick(
            m.Quote(
                instrument_key=ce.instrument_key, ts=ts, ltp=120.0,
                bid=119.9, ask=120.1, oi=100_000, cp=100.0,
            )
        )
        md2.quotes[ce_far.instrument_key] = md.quotes[ce_far.instrument_key]
        md2.quotes[pe.instrument_key] = md.quotes[pe.instrument_key]
        snap2 = md2.option_positioning_snapshot([ce, ce_far], [pe], 842.0, now=ts)
        self.assertAlmostEqual(snap2["ce_prem_chg_15m"], 20.0, places=2)
        self.assertEqual(snap2["ce_oi_d15"], 5_000)
        # Matched base equals ONLY ce's OI (100k), NOT ce + ce_far (300k).
        self.assertEqual(snap2["ce_oi_d15_base"], 100_000)
        self.assertEqual(snap2["ce_oi_d15_n"], 1)

        # Contracts with no quotes yield no metrics; scorer marks warming/unavailable.
        ghost = _opt("NSE_FO|CE880", 880.0, m.Side.CE)
        empty_snap = md.option_positioning_snapshot([ghost], [], 842.0, now=ts)
        from dashboard.analytics import build_option_positioning_read
        from dashboard.paper_dashboard import _build_live_view

        self.assertFalse(build_option_positioning_read(empty_snap)["ready"])

        # End-to-end _build_live_view tape check: NSE closed while MCX stays live.
        with tempfile.TemporaryDirectory() as td:
            st = {
                "market_closed": False,
                "open_positions": [],
                "lane_status": {},
                "radar": [
                    {
                        "symbol": "HDFCBANK",
                        "lane": "NSE_STOCKS",
                        "exchange": "NSE_FO",
                        "exchange_open": False,
                        "ltp": 842.0,
                        "chg_pct": -0.7,
                        "ema_bias": "BEAR",
                        "vwap_bias": "BELOW",
                        "adx14": 17.0,
                        "gate_proximity": "Outside window",
                        "opt_pos": snap,
                    },
                    {
                        "symbol": "CRUDEOIL",
                        "lane": "MCX_CRUDE",
                        "exchange": "MCX_FO",
                        "exchange_open": True,
                        "ltp": 7615.0,
                        "chg_pct": 0.54,
                        "ema_bias": "BULL",
                        "vwap_bias": "ABOVE",
                        "adx14": 15.0,
                        "mom_5m_pct": 0.18,
                        "mom_15m_pct": 0.35,
                        "day_range_pos": 88.0,
                        "oi_regime": "LONG_BUILDUP",
                        "rt_bias": "BUY_FLOW",
                        "ofi_ready": True,
                        "ofi_z": 1.15,
                        "gate_proximity": "Ready (bullish)",
                        "opt_pos": {
                            "ce_prem_chg": 9.0,
                            "pe_prem_chg": -8.0,
                            "ce_prem_chg_15m": 5.0,
                            "pe_prem_chg_15m": -4.0,
                            "ce_oi": 50_000,
                            "pe_oi": 60_000,
                            "pe_oi_d15": 2_400,
                            "pe_oi_d15_base": 60_000,
                            "pcr": 1.20,
                            "pcr_delta_15m": 0.04,
                            "latest_quote_age_s": 5.0,
                        },
                    },
                ],
            }
            lv = _build_live_view(st, Path(td), ts)
            by_sym = {row["symbol"]: row for row in lv["tape"]}
            self.assertEqual(by_sym["HDFCBANK"]["opt_verdict_s"], "CLOSED")
            self.assertEqual(by_sym["HDFCBANK"]["mv_sub_s"], "Session closed")
            self.assertEqual(by_sym["CRUDEOIL"]["opt_verdict_s"], "CALL FAVORED")
            self.assertEqual(by_sym["CRUDEOIL"]["opt_score_s"], "+4")
            self.assertEqual(by_sym["CRUDEOIL"]["mv_mom_s"], "5m +0.18%")
            self.assertEqual(by_sym["CRUDEOIL"]["mv_meta_s"], "R88%")
            self.assertEqual(by_sym["CRUDEOIL"]["mv_sub_s"], "Long Bld · Buy Flow · OFI +1.15")

    def test_v5_micro_shadow_filters_stale_invalid_and_normalizes_setup(self) -> None:
        from dashboard.paper_dashboard import _build_v5_micro_shadow_payload

        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            rows = [
                {
                    "shadow_id": "M_OK",
                    "symbol": "CRUDEOIL",
                    "trading_symbol": "CRUDEOIL 6000 CE",
                    "lane": "MCX_CRUDE",
                    "tag": "MICRO:MICRO_LEVEL_IGNITION:CE",
                    "setup_reason": "",
                    "entry_ts": "2026-12-30T16:00:00+05:30",
                    "exit_ts": "2026-12-30T16:05:00+05:30",
                    "exit_reason": "EXIT_MICRO_TRAIL",
                    "exit_mark_source": "LIVE_BID",
                    "net_pnl_inr": 650.0,
                    "net_r": 0.65,
                    "mfe_r": 0.9,
                    "charges_inr": 45.0,
                },
                {
                    "shadow_id": "M_STALE",
                    "symbol": "CRUDEOIL",
                    "lane": "MCX_CRUDE",
                    "tag": "MICRO:MICRO_LEVEL_IGNITION:CE",
                    "entry_ts": "2026-12-30T16:10:00+05:30",
                    "exit_ts": "2026-12-30T16:15:00+05:30",
                    "exit_mark_source": "STALE_LAST_KNOWN",
                    "net_pnl_inr": -500.0,
                    "net_r": -0.5,
                },
                {
                    "shadow_id": "M_BAD",
                    "symbol": "CRUDEOIL",
                    "lane": "MCX_CRUDE",
                    "tag": "MICRO:MICRO_LEVEL_IGNITION:CE",
                    "entry_ts": "2026-12-30T16:20:00+05:30",
                    "exit_ts": "2026-12-30T16:25:00+05:30",
                    "exit_mark_source": "LIVE_BID",
                    "net_pnl_inr": 100.0,
                    "net_r": None,
                },
            ]
            (rdir / "shadow_micro_trades.jsonl").write_text(
                "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8"
            )
            payload = _build_v5_micro_shadow_payload(rdir, scope="all")
            rec = payload["recent_closed"]
            self.assertEqual(len(rec), 1)
            self.assertEqual(rec[0]["shadow_id"], "M_OK")
            self.assertEqual(rec[0]["setup"], "MICRO_LEVEL_IGNITION")

    def test_forensics_shadow_best_delta_excludes_legacy_and_ghosts_exclude_stale(self) -> None:
        from dashboard.forensics import _build_ghost_verdicts, _normalize_trades

        raw_trades = [
            {
                "trade_id": "T_LEG_1",
                "lane": "MCX_CRUDE",
                "symbol": "CRUDEOIL",
                "entry_ts": "2026-12-30T16:00:00+05:30",
                "exit_ts": "2026-12-30T16:05:00+05:30",
                "net_pnl_inr": -500.0,
                "gross_pnl_inr": -420.0,
                "charges_inr": 80.0,
                "net_r": -0.5,
                "mfe_r": 0.2,
                "mae_r": -0.5,
                "initial_opt_risk_pts": 10.0,
                "lots": 1,
                "lot_size": 100,
                "exit_reason": "EXIT_OPT_SL",
            }
        ]
        shadow_by_id = {
            "T_LEG_1": {
                "variants": {
                    "V0_BASELINE": {"net_pnl_inr": -400.0, "net_r": -0.4, "exit_reason": "EXIT_OPT_SL"},
                    "V99_RETIRED_FAKE": {"net_pnl_inr": 99999.0, "net_r": 99.9, "exit_reason": "EXIT_TARGET"},
                }
            }
        }
        norm = _normalize_trades(
            raw_trades,
            shadow_by_id,
            variant="LIVE",
            variant_keys=("V0_BASELINE", "V99_RETIRED_FAKE"),
        )
        # Delta must use active V0_BASELINE (-400 - (-500) = +100), never retired V99_RETIRED_FAKE
        self.assertAlmostEqual(norm[0]["_shadow_best_delta"], 100.0, places=2)

        ghosts = [
            {
                "tag": "FILTER:EVAPORATING_BID",
                "lane": "MCX_CRUDE",
                "symbol": "CRUDEOIL",
                "entry_ts": "2026-12-30T16:00:00+05:30",
                "exit_ts": "2026-12-30T16:05:00+05:30",
                "exit_mark_source": "LIVE_BID",
                "net_pnl_inr": -300.0,
            },
            {
                "tag": "FILTER:EVAPORATING_BID",
                "lane": "MCX_CRUDE",
                "symbol": "CRUDEOIL",
                "entry_ts": "2026-12-30T16:10:00+05:30",
                "exit_ts": "2026-12-30T16:15:00+05:30",
                "exit_mark_source": "STALE_LAST_KNOWN",
                "net_pnl_inr": 5000.0,
            },
        ]
        verdicts = _build_ghost_verdicts(ghosts, None, "ALL", "ALL", "ALL")
        self.assertEqual(len(verdicts), 1)
        self.assertEqual(verdicts[0]["n"], 1)

    def test_instrument_lab_stale_ghosts_symbol_profiles_diff_and_ladder_label(self) -> None:
        from dashboard.instrument_lab import (
            _build_canonical_config_snapshot,
            _build_filter_analysis,
            _diff_snapshots,
            build_instrument_lab_payload,
        )

        ghosts = [
            {"tag": "FILTER:EVAPORATING_BID", "lane": "MCX_CRUDE", "symbol": "CRUDEOIL", "exit_mark_source": "LIVE_BID", "net_pnl_inr": -200.0},
            {"tag": "FILTER:EVAPORATING_BID", "lane": "MCX_CRUDE", "symbol": "CRUDEOIL", "exit_mark_source": "STALE_LAST_KNOWN", "net_pnl_inr": 8000.0},
        ]
        frows, _, _ = _build_filter_analysis(ghosts, "CRUDEOIL", "CRUDEOIL", "MCX_CRUDE", {"EVAPORATING_BID": "LIVE"})
        eb = next(r for r in frows if r["key"] == "EVAPORATING_BID")
        self.assertEqual(eb["lane_n"], 1)
        self.assertEqual(eb["sym_n"], 1)
        self.assertAlmostEqual(eb["impact_inr"], -200.0, places=2)

        snap1 = _build_canonical_config_snapshot()
        snap2 = json.loads(json.dumps(snap1))
        self.assertIn("profile_overrides", snap1["symbols"]["SUNPHARMA"])
        snap2["symbols"]["SUNPHARMA"]["profile_overrides"]["post_rung2_trail_r"] = 0.25
        diffs, affected = _diff_snapshots(snap1, snap2)
        self.assertIn("SUNPHARMA", affected)
        self.assertTrue(any(d["key"] == "SYMBOL_PROFILES[SUNPHARMA].post_rung2_trail_r" for d in diffs))

        with tempfile.TemporaryDirectory() as td:
            lab = build_instrument_lab_payload(lambda _p: [], Path(td), symbol="SUNPHARMA")
            ladder_s = lab["selected"]["active_config"]["ladder_s"]
            self.assertIn("Lock(1.15R→0.70R)", ladder_s)
            self.assertNotIn("Lock(2.00R", ladder_s)
            self.assertNotIn("R2(1.15R)", ladder_s)

    def test_dashboard_restart_csrf_allows_valid_token_and_blocks_cross_origin(self) -> None:
        from dashboard.paper_dashboard import create_app

        restarts: List[int] = []
        with tempfile.TemporaryDirectory() as td:
            app = create_app(
                lambda: {"market_closed": True, "open_positions": [], "radar": [], "tickers": []},
                reports_dir=Path(td),
                restart_handler=lambda: restarts.append(1),
            )
            token = app.dashboard_ctx.csrf_token  # type: ignore[attr-defined]
            client = app.test_client()

            # Legitimate same-origin, privacy-stripped, Origin:null, and bare Referer
            for headers in (
                {"X-Titanium-Token": token, "Origin": "http://localhost"},
                {"X-Titanium-Token": token},
                {"X-Titanium-Token": token, "Origin": "null"},
                {"X-Titanium-Token": token, "Referer": "http://localhost"},
                {"X-Titanium-Token": token, "Sec-Fetch-Site": "same-origin"},
            ):
                res = client.post("/api/restart", headers=headers)
                self.assertEqual(res.status_code, 200, f"headers={headers} body={res.data!r}")

            # Must reject foreign Origin/Referer, cross-site Sec-Fetch-Site, and bad/missing token
            for headers in (
                {"X-Titanium-Token": token, "Origin": "https://evil.example"},
                {"X-Titanium-Token": token, "Referer": "https://evil.example/page"},
                {"X-Titanium-Token": token, "Sec-Fetch-Site": "cross-site"},
                {"X-Titanium-Token": "wrong", "Origin": "http://localhost"},
                {"Origin": "http://localhost"},
            ):
                res = client.post("/api/restart", headers=headers)
                self.assertEqual(res.status_code, 403, f"headers={headers} body={res.data!r}")


if __name__ == "__main__":
    unittest.main()
