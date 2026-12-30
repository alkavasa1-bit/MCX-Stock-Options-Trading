"""Deterministic regression tests for v4.9 audit fixes (P0, P1, P2).

Zero network calls, zero live broker calls, zero mutations to live runtime data.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
import math
from pathlib import Path
import shutil
import tempfile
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

        # US Thanksgiving Thu 2027-11-25 -> EIA NatGas shifts to Wed 2027-11-24
        self.assertTrue(clock.is_eia_blackout("NATGASMINI", _ist(2027, 11, 24, 21, 0)))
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
        self.assertEqual(ng_prof.extra_rungs, ())
        self.assertAlmostEqual(ng_prof.post_rung2_trail_r, 0.35, places=4)

        # Continuous 0.001R sweep across all 3 profiles
        for prof_key, prof in cfg.PROFILES.items():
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


if __name__ == "__main__":
    unittest.main()
