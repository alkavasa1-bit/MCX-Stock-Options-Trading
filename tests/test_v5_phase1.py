"""Deterministic unit tests for V5.1 Phase 0 + Phase 1 bug fixes and tooling.

Zero network calls, zero live broker calls, zero mutations to live runtime data.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
import gzip
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
from typing import Any, List, cast
import unittest

import trading_params as tp
from core import clock
from core import config as cfg
from core import models as m
from core.pricing import round_up_to_tick, score_strike_candidate
from dashboard.analytics import FILTER_DISPLAY
from execution.exits import (
    compute_be_buf_pts,
    evaluate_classic_three_rung,
    evaluate_ofi_profit_lock,
    evaluate_shadow_ofi_profit_lock,
)
from execution.position_manager import PositionManager
from feed.market_data import MarketDataStore, MicrostructureSnapshot, _MicroTracker
from feed.tick_recorder import TickRecorder
from shadow.shadow_evaluator import ShadowEvaluator


def _ist(y: int, mo: int, d: int, h: int, mi: int, s: int = 0) -> datetime:
    return datetime(y, mo, d, h, mi, s, tzinfo=clock.IST)


def _contract(
    *,
    symbol: str = "CRUDEOIL",
    exchange: str = "MCX_FO",
    side: m.Side = m.Side.CE,
    strike: float = 6000.0,
    lot_size: int = 100,
    tick_size: float = 0.1,
) -> m.Contract:
    return m.Contract(
        symbol=symbol,
        exchange=exchange,
        instrument_key=f"{exchange}|{symbol}_{int(strike)}_{side.value}",
        trading_symbol=f"{symbol}27JAN{int(strike)}{side.value}",
        side=side,
        strike=strike,
        expiry=date(2027, 1, 20),
        lot_size=lot_size,
        tick_size=tick_size,
        freeze_qty=50,
    )


class TestPricingAndExits(unittest.TestCase):
    def test_round_up_to_tick_and_additive_be_buffer(self) -> None:
        self.assertAlmostEqual(round_up_to_tick(1.00, 0.10), 1.00, places=4)
        self.assertAlmostEqual(round_up_to_tick(1.01, 0.10), 1.10, places=4)
        self.assertAlmostEqual(round_up_to_tick(0.0, 0.05), 0.05, places=4)

        # Case where chg_pts + walk_pts > 2 * tick_size (previously dropped 2-tick SL buffer!)
        # 200 units, charges = 102 INR -> chg_pts = 0.51; walk_pts = 0.20; slip = 2 * 0.10 = 0.20
        # Raw sum = 0.91 -> ceil to 0.10 tick = 1.00
        buf = compute_be_buf_pts(
            entry_charges_inr=50.0,
            est_sell_charges_inr=52.0,
            total_units=200,
            tick_size=0.10,
            book_walk_pts=0.20,
        )
        self.assertAlmostEqual(buf, 1.00, places=4)

        # Small charges case still retains additive slippage + ceil rounding
        buf_small = compute_be_buf_pts(
            entry_charges_inr=5.0,
            est_sell_charges_inr=5.0,
            total_units=100,
            tick_size=0.10,
            book_walk_pts=0.0,
        )
        # chg_pts=0.10 + slip=0.20 = 0.30
        self.assertAlmostEqual(buf_small, 0.30, places=4)

    def test_ofi_profit_lock_pure_and_read_only_shadow(self) -> None:
        # Does not arm below 0.90R or when not ready
        self.assertIsNone(
            evaluate_ofi_profit_lock(
                100.0, 108.0, 10.0, -1.2, 0.20, 0.35, 90.0, 0.10, ofi_ready=True
            )
        )
        self.assertIsNone(
            evaluate_ofi_profit_lock(
                100.0, 110.0, 10.0, -1.2, 0.20, 0.35, 90.0, 0.10, ofi_ready=False
            )
        )
        # Arms at 1.0R MFE with hostile OFI and evaporating top-3 flow
        new_sl = evaluate_ofi_profit_lock(
            100.0, 110.0, 10.0, -0.80, 0.20, 0.35, 103.5, 0.10, arm_r=0.90, ofi_ready=True
        )
        self.assertIsNotNone(new_sl)
        assert new_sl is not None
        self.assertAlmostEqual(new_sl, 107.5, places=4)

        # Shadow logger never mutates live current_opt_sl
        with tempfile.TemporaryDirectory() as tmp:
            pm = PositionManager(Path(tmp))
            c = _contract()
            t0 = _ist(2027, 1, 6, 16, 0)
            sig = m.Signal(
                signal_id="SIG_OFI_SH",
                lane=m.Lane.MCX_CRUDE,
                profile_key="CRUDEOIL",
                symbol="CRUDEOIL",
                side=m.Side.CE,
                bar_ts=t0,
                underlying_price=6000.0,
                atr_value=40.0,
                setup_reason="ORB_SQUEEZE_BO",
                contract=c,
                signal_ask=100.0,
                delta_used=0.5,
                opt_risk_pts=10.0,
                underlying_sl=5960.0,
                entry_telemetry={},
            )
            fill = m.FillEvent(
                order_id="PAPER-1",
                client_tag="TEST",
                lane=m.Lane.MCX_CRUDE,
                symbol="CRUDEOIL",
                contract=c,
                order_side=m.OrderSide.BUY,
                filled_lots=1,
                fill_price=100.0,
                charges_inr=40.0,
                fill_ts=t0,
            )
            pos = pm.open_position(sig, fill)
            pos.peak_bid = 110.0
            pos.mfe_r = 1.0
            sl_before = pos.current_opt_sl
            ms = MicrostructureSnapshot(
                instrument_key=c.instrument_key,
                ticks_seen=20,
                ofi_z=-0.95,
                top3_flow_ratio=0.20,
                ofi_ready=True,
            )
            fired = evaluate_shadow_ofi_profit_lock(
                pos,
                109.5,
                t0 + timedelta(seconds=90),
                opt_micro=ms,
                profile=cfg.PROFILES["CRUDEOIL"],
            )
            self.assertTrue(fired)
            self.assertEqual(pos.current_opt_sl, sl_before)
            self.assertIn("shadow_ofi_lock", pos.entry_telemetry)

            exit_fill = m.FillEvent(
                order_id="PAPER-2",
                client_tag="TEST",
                lane=m.Lane.MCX_CRUDE,
                symbol="CRUDEOIL",
                contract=c,
                order_side=m.OrderSide.SELL,
                filled_lots=1,
                fill_price=104.0,
                charges_inr=40.0,
                fill_ts=t0 + timedelta(minutes=3),
                is_exit=True,
                exit_reason="EXIT_RUNG1_FLOOR",
            )
            closed = pm.close_position(pos.trade_id, exit_fill)
            cf = closed.entry_telemetry["shadow_ofi_lock"]
            self.assertIn("cf_net_pnl_inr", cf)
            self.assertGreater(cf["alpha_inr"], 0.0)

    def test_dimensionless_strike_scorer_handles_missing_greeks_and_oi_wall(self) -> None:
        now = _ist(2027, 1, 6, 16, 0)
        c_pin = _contract(strike=6000.0, side=m.Side.CE)
        c_clear = _contract(strike=5900.0, side=m.Side.CE)
        q_no_greeks = m.Quote(
            instrument_key=c_pin.instrument_key,
            ts=now,
            ltp=100.0,
            bid=99.5,
            ask=100.5,
            bid_depth=(m.DepthLevel(99.5, 10),),
            ask_depth=(m.DepthLevel(100.5, 10),),
            gamma=None,
            theta=None,
        )
        s_pin = score_strike_candidate(
            c_pin, q_no_greeks, delta=0.55, underlying_ltp=5950.0, oi_wall_ahead=6000.0
        )
        s_clear = score_strike_candidate(
            c_clear, q_no_greeks, delta=0.55, underlying_ltp=5950.0, oi_wall_ahead=6000.0
        )
        self.assertGreater(s_clear, s_pin)
        self.assertAlmostEqual(s_clear - s_pin, 0.35, places=4)


class TestShadowVariantsAndConfig(unittest.TestCase):
    def test_v8_and_v9_shadow_variants_and_fee_drag_unit_validation(self) -> None:
        cfg.validate_config(check_env_exists=False)
        self.assertEqual(len(cfg.SHADOW_VARIANTS), 8)
        self.assertIn("V8_R045_SHIELD", cfg.SHADOW_VARIANTS)
        self.assertIn("V9_BRIDGE_115", cfg.SHADOW_VARIANTS)
        self.assertEqual(cfg.FILTER_ACTION["FEE_DRAG_HIGH"], "SHADOW")
        self.assertEqual(cfg.MAX_FEE_DRAG_PCT_1R, 12.0)
        self.assertTrue(set(cfg.FILTER_ACTION).issubset(set(FILTER_DISPLAY)))
        self.assertIn("0.50R", FILTER_DISPLAY["EXHAUSTION_EXTENDED"])

        # Unit-bug guard: ratio 0.12 must fail config validation
        bad_params = SimpleNamespace(
            **{k: getattr(tp, k) for k in dir(tp) if k.isupper()},
        )
        bad_params.MAX_FEE_DRAG_PCT_1R = 0.12
        with self.assertRaises(cfg.ConfigValidationError):
            cfg.validate_config(check_env_exists=False, params_mod=bad_params)

        # Replay V8_R045_SHIELD and V9_BRIDGE_115 cleanly via ShadowEvaluator
        t0 = _ist(2027, 1, 6, 16, 0)
        c = _contract()
        trail = (
            (t0.isoformat(), 100.0, 6000.0),
            ((t0 + timedelta(seconds=5)).isoformat(), 104.8, 6010.0),
            ((t0 + timedelta(seconds=10)).isoformat(), 104.8, 6010.0),
            ((t0 + timedelta(seconds=15)).isoformat(), 96.2, 5990.0),
        )
        ct = m.ClosedTrade(
            trade_id="TRD_V8",
            lane=m.Lane.MCX_CRUDE,
            profile_key="CRUDEOIL",
            symbol="CRUDEOIL",
            contract_key=c.instrument_key,
            trading_symbol=c.trading_symbol,
            side=m.Side.CE,
            lot_size=100,
            lots=1,
            entry_ts=t0,
            exit_ts=t0 + timedelta(seconds=20),
            entry_fill=100.0,
            exit_fill=90.0,
            initial_opt_risk_pts=10.0,
            exit_reason="EXIT_OPT_SL",
            gross_pnl_inr=-1000.0,
            charges_inr=80.0,
            net_pnl_inr=-1080.0,
            net_r=-1.08,
            mfe_r=0.48,
            mae_r=-1.0,
            bars_held=1,
            active_rung_reached=0,
            tick_trail=trail,
            tick_size=0.10,
        )
        with tempfile.TemporaryDirectory() as tmp:
            ev = ShadowEvaluator(Path(tmp))
            rec = ev.evaluate_closed_trade(ct)
            variants = cast(dict[str, dict[str, Any]], rec["variants"])
            self.assertEqual(variants["V8_R045_SHIELD"]["exit_reason"], "EXIT_RUNG03_FLOOR")

            trail_115 = (
                (t0.isoformat(), 100.0, 6000.0),
                ((t0 + timedelta(seconds=5)).isoformat(), 112.0, 6025.0),
                ((t0 + timedelta(seconds=10)).isoformat(), 112.0, 6025.0),
                ((t0 + timedelta(seconds=15)).isoformat(), 106.8, 6012.0),
            )
            ct2 = m.ClosedTrade(
                **{**ct.__dict__, "trade_id": "TRD_V9", "tick_trail": trail_115, "mfe_r": 1.20}
            )
            rec2 = ev.evaluate_closed_trade(ct2)
            variants2 = cast(dict[str, dict[str, Any]], rec2["variants"])
            self.assertGreaterEqual(float(variants2["V9_BRIDGE_115"]["exit_price"]), 106.5)


class TestMicroTrackerAndRecorder(unittest.TestCase):
    def test_micro_tracker_180s_rolling_windows_and_pruning(self) -> None:
        tr = _MicroTracker("MCX_FO|TEST")
        t0 = _ist(2027, 1, 6, 16, 0)
        for sec, (bid, bq, ask, aq, ltp, dq, vtt) in enumerate(
            [
                (99.5, 10, 100.5, 10, 100.5, 5, 100),
                (99.6, 12, 100.6, 8, 100.6, 5, 105),
                (99.7, 14, 100.7, 8, 100.7, 5, 110),
                (99.8, 16, 100.8, 7, 100.8, 5, 115),
                (99.9, 18, 100.9, 7, 100.9, 5, 120),
                (100.0, 20, 101.0, 6, 101.0, 5, 125),
            ]
        ):
            ts = t0 + timedelta(seconds=sec * 25)  # spans 0..125s (> 60s, <= 180s)
            q = m.Quote(
                instrument_key="MCX_FO|TEST",
                ts=ts,
                ltp=ltp,
                bid=bid,
                ask=ask,
                bid_depth=(m.DepthLevel(bid, bq),),
                ask_depth=(m.DepthLevel(ask, aq),),
                ltt_ms=int(ts.timestamp() * 1000),
                ltq=dq,
                vtt=vtt,
            )
            tr.on_tick(q, dq)

        snap_125 = tr.snapshot(now=t0 + timedelta(seconds=125))
        self.assertTrue(snap_125.ofi_180s_ready)
        self.assertTrue(snap_125.cvd_180s_ready)
        self.assertGreater(snap_125.ofi_180s, snap_125.ofi_60s)
        self.assertAlmostEqual(snap_125.tape_delta_180s, 30.0, places=2)
        self.assertAlmostEqual(snap_125.cvd_delta_180s, 30.0, places=2)
        self.assertAlmostEqual(snap_125.tape_delta_60s, 15.0, places=2)

        # Past 180s after last tick, all 180s windows prune cleanly to 0
        snap_pruned = tr.snapshot(now=t0 + timedelta(seconds=320))
        self.assertEqual(snap_pruned.ofi_180s, 0.0)
        self.assertEqual(snap_pruned.tape_delta_180s, 0.0)
        self.assertEqual(snap_pruned.cvd_delta_180s, 0.0)
        self.assertFalse(snap_pruned.ofi_180s_ready)

        md = MarketDataStore()
        self.assertEqual(md.last_trade_qty("MCX_FO|TEST"), 0)

    def test_tick_recorder_compact_gzip_full_depth_and_disk_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rec = TickRecorder(Path(tmp), flush_interval_sec=1.0, max_total_gb=1.0)
            depth_bids = tuple(m.DepthLevel(100.0 - i * 0.1, 10 + i) for i in range(10))
            depth_asks = tuple(m.DepthLevel(100.1 + i * 0.1, 10 + i) for i in range(10))
            t1 = _ist(2027, 1, 6, 16, 0)
            t2 = _ist(2027, 1, 7, 9, 15)
            q1 = m.Quote(
                instrument_key="MCX_FO|CRUDE_CE",
                ts=t1,
                ltp=100.0,
                bid=100.0,
                ask=100.1,
                bid_depth=depth_bids,
                ask_depth=depth_asks,
                ltq=5,
                vtt=500,
                oi=12000,
                iv=0.25,
                delta=0.52,
                gamma=0.002,
                theta=-1.5,
                vega=3.2,
                is_snapshot=True,
            )
            q2 = m.Quote(
                instrument_key="MCX_FO|CRUDE_CE",
                ts=t2,
                ltp=101.0,
                bid=100.9,
                ask=101.0,
                bid_depth=depth_bids[:2],
                ask_depth=depth_asks[:2],
                ltq=2,
                vtt=502,
            )
            self.assertTrue(rec.record(q1, trade_qty=5, symbol="CRUDEOIL"))
            self.assertTrue(rec.record(q2, trade_qty=2, symbol="CRUDEOIL"))
            rec.close(timeout=3.0)

            f1 = Path(tmp) / "2027-01-06" / "CRUDEOIL.jsonl.gz"
            f2 = Path(tmp) / "2027-01-07" / "CRUDEOIL.jsonl.gz"
            self.assertTrue(f1.is_file())
            self.assertTrue(f2.is_file())
            with gzip.open(f1, "rt", encoding="utf-8") as gz:
                row = json.loads(gz.readline())
            self.assertEqual(row["s"], "CRUDEOIL")
            self.assertEqual(row["sn"], 1)
            self.assertEqual(row["dq"], 5)
            self.assertEqual(len(row["bd"]), 10)
            self.assertEqual(len(row["ad"]), 10)
            self.assertEqual(row["g"], 0.002)

            # Tiny disk cap pauses recording cleanly
            rec_cap = TickRecorder(Path(tmp), flush_interval_sec=1.0, max_total_gb=1e-9)
            time.sleep(0.05)
            self.assertFalse(rec_cap.record(q1, trade_qty=1, symbol="CRUDEOIL"))
            rec_cap.close(timeout=2.0)
            self.assertTrue(rec_cap.diagnostics()["disk_capped"])


class TestPresubscribeThrottle(unittest.TestCase):
    def test_presubscribe_cooldown_move_threshold_cap_and_eviction(self) -> None:
        import daemon

        stub = daemon.ExpansionDaemon.__new__(daemon.ExpansionDaemon)
        cast(Any, stub)._underlying_map = {"MCX_FO|CRUDE_FUT": ("CRUDEOIL", "CRUDEOIL")}
        cast(Any, stub).feed_paused = False
        cast(Any, stub).feed = SimpleNamespace(connected=True)
        cast(Any, stub)._subscribed_keys = set()
        cast(Any, stub)._opt_key_meta = {}
        cast(Any, stub)._last_presub_mono = {}
        cast(Any, stub)._last_presub_spot = {}
        cast(Any, stub).md = SimpleNamespace(ensure_series=lambda k, tf: None)
        held_key = "MCX_FO|CRUDE_5000_CE"
        cast(Any, stub)._subscribed_keys.add(held_key)
        cast(Any, stub)._opt_key_meta[held_key] = ("CRUDEOIL", 5000.0)
        cast(Any, stub)._priority_instrument_keys = lambda: {held_key}

        def _resolve_band(sym: str, spot: float, side: m.Side, exp: date, width: int = 3) -> List[m.Contract]:
            atm = round(spot / 100.0) * 100.0
            return [
                _contract(symbol=sym, side=side, strike=atm + i * 100.0)
                for i in range(-width, width + 1)
            ]

        cast(Any, stub).resolver = SimpleNamespace(
            resolve_aligned_expiry=lambda sym, min_dte, d: date(2027, 1, 20),
            resolve_strike_band=_resolve_band,
        )

        # Add a far non-held strike that should be evicted when spot is 6000
        far_key = "MCX_FO|CRUDE_4800_CE"
        cast(Any, stub)._subscribed_keys.add(far_key)
        cast(Any, stub)._opt_key_meta[far_key] = ("CRUDEOIL", 4800.0)

        now = _ist(2027, 1, 6, 16, 0)
        q1 = m.Quote(
            instrument_key="MCX_FO|CRUDE_FUT",
            ts=now,
            ltp=6000.0,
            bid=5999.0,
            ask=6001.0,
            ltt_ms=int(now.timestamp() * 1000),
        )
        add1: List[str] = []
        drop1: List[str] = []
        stub._presubscribe_drifting_strikes(q1, now, add1, drop1)
        self.assertEqual(len(add1), 14)  # 7 CE + 7 PE around 6000
        self.assertIn(far_key, drop1)
        self.assertNotIn(held_key, drop1)

        # Immediate tiny move blocked by move threshold and cooldown
        q2 = m.Quote(
            instrument_key="MCX_FO|CRUDE_FUT",
            ts=now + timedelta(seconds=2),
            ltp=6005.0,
            bid=6004.0,
            ask=6006.0,
            ltt_ms=int((now + timedelta(seconds=2)).timestamp() * 1000),
        )
        add2: List[str] = []
        drop2: List[str] = []
        stub._presubscribe_drifting_strikes(q2, now + timedelta(seconds=2), add2, drop2)
        self.assertEqual(add2, [])
        self.assertEqual(drop2, [])

        # Even large move blocked within 30s cooldown
        q3 = m.Quote(
            instrument_key="MCX_FO|CRUDE_FUT",
            ts=now + timedelta(seconds=5),
            ltp=6200.0,
            bid=6199.0,
            ask=6201.0,
            ltt_ms=int((now + timedelta(seconds=5)).timestamp() * 1000),
        )
        add3: List[str] = []
        drop3: List[str] = []
        stub._presubscribe_drifting_strikes(q3, now + timedelta(seconds=5), add3, drop3)
        self.assertEqual(add3, [])

        # After cooldown elapses and >=0.3% move, respects 18 non-held key cap
        stub._last_presub_mono["CRUDEOIL"] -= 35.0
        add4: List[str] = []
        drop4: List[str] = []
        stub._presubscribe_drifting_strikes(
            q3, now + timedelta(seconds=40), add4, drop4, max_opt_keys_per_sym=18
        )
        non_held = [
            k
            for k, meta in stub._opt_key_meta.items()
            if meta[0] == "CRUDEOIL" and k in stub._subscribed_keys and k != held_key
        ]
        self.assertLessEqual(len(non_held), 18)
        self.assertIn(held_key, stub._subscribed_keys)


if __name__ == "__main__":
    unittest.main()
