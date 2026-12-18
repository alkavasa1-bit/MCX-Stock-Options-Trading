"""Stage 1 Unit Tests — SSOT Config Validation & Core Model Contracts (stdlib unittest).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
import unittest

from core import config as cfg
from core import models as m


class TestStage1Contracts(unittest.TestCase):
    def test_default_config_is_valid(self) -> None:
        cfg.validate_config(check_env_exists=False)
        self.assertEqual(cfg.EXECUTION_MODE, "PAPER")
        self.assertTrue(cfg.PAPER_ONLY_LOCK)
        self.assertEqual(cfg.DASHBOARD_PORT, 8501)
        self.assertTrue(cfg.PROFILES["CRUDEOIL"].paper_only)
        self.assertTrue(cfg.PROFILES["NATGASMINI"].paper_only)
        self.assertTrue(cfg.PROFILES["NSE_STOCK"].paper_only)
        self.assertEqual(len(cfg.SHADOW_VARIANTS), 4)
        self.assertFalse(hasattr(cfg, "SHADOW_STRATEGIES"))
        self.assertFalse(hasattr(cfg, "SHADOW_STRATEGIES_BY_PROFILE"))
        self.assertFalse(hasattr(cfg, "SHADOW_STRATEGY_LAB_ENABLED"))
        self.assertEqual(len(cfg.STOCK_UNIVERSE), 9)
        for purged in ("TMPV", "AXISBANK", "SBIN", "HAL", "HINDALCO", "TCS"):
            self.assertNotIn(purged, cfg.STOCK_UNIVERSE)
        for sym in ("BAJFINANCE", "M&M", "SUNPHARMA", "RELIANCE", "ICICIBANK"):
            self.assertIn(sym, cfg.STOCK_UNIVERSE)

    def test_dashboard_port_8500_collision_rejected(self) -> None:
        with self.assertRaisesRegex(cfg.ConfigValidationError, "8500"):
            cfg.validate_config(dashboard_port=8500)
        with self.assertRaises(cfg.ConfigValidationError):
            cfg.validate_config(dashboard_port=9000)

    def test_invalid_execution_mode_rejected(self) -> None:
        with self.assertRaisesRegex(cfg.ConfigValidationError, "EXECUTION_MODE"):
            cfg.validate_config(execution_mode="SIMULATED")

    def test_shadow_variant_cap_enforced(self) -> None:
        too_many = dict(cfg.SHADOW_VARIANTS)
        for i in range(3, 10):
            too_many[f"V{i}_EXTRA"] = {
                "mode": "FIXED_TARGET",
                "target_r": 2.0 + 0.5 * i,
            }
        with self.assertRaisesRegex(cfg.ConfigValidationError, "1..8"):
            cfg.validate_config(shadow_variants=too_many)

    def test_non_monotonic_three_rung_rejected(self) -> None:
        bad_r1 = replace(
            cfg.PROFILES["NSE_STOCK"], rung1_floor_r=0.65, rung1_arm_r=0.60
        )
        with self.assertRaisesRegex(cfg.ConfigValidationError, "3-rung"):
            cfg.validate_config(profiles={"NSE_STOCK": bad_r1})

        bad_r3 = replace(
            cfg.PROFILES["CRUDEOIL"], rung2_arm_r=1.90, rung3_target_r=1.85
        )
        with self.assertRaisesRegex(cfg.ConfigValidationError, "3-rung"):
            cfg.validate_config(profiles={"CRUDEOIL": bad_r3})

        bad_floor = replace(
            cfg.PROFILES["NSE_STOCK"], rung1_floor_r=0.80, rung2_floor_r=0.75
        )
        with self.assertRaisesRegex(cfg.ConfigValidationError, "3-rung|floor"):
            cfg.validate_config(profiles={"NSE_STOCK": bad_floor})

    def test_invalid_risk_bounds_rejected(self) -> None:
        bad_risk = replace(
            cfg.PROFILES["NSE_STOCK"],
            min_trade_risk_rs=3500.0,
            max_trade_risk_rs=3200.0,
        )
        with self.assertRaisesRegex(cfg.ConfigValidationError, "risk bounds"):
            cfg.validate_config(profiles={"NSE_STOCK": bad_risk})

    def test_invalid_time_and_ema_bounds_rejected(self) -> None:
        bad_time = replace(
            cfg.PROFILES["CRUDEOIL"], entry_start_hhmm=2200, entry_end_hhmm=1700
        )
        with self.assertRaisesRegex(cfg.ConfigValidationError, "entry_start"):
            cfg.validate_config(profiles={"CRUDEOIL": bad_time})

        bad_ema = replace(cfg.PROFILES["NSE_STOCK"], ema_fast=21, ema_slow=9)
        with self.assertRaisesRegex(cfg.ConfigValidationError, "ema_fast"):
            cfg.validate_config(profiles={"NSE_STOCK": bad_ema})

    def test_invalid_allowed_setups_rejected(self) -> None:
        empty_setups = replace(cfg.PROFILES["NSE_STOCK"], allowed_setups=())
        with self.assertRaisesRegex(cfg.ConfigValidationError, "allowed_setups"):
            cfg.validate_config(profiles={"NSE_STOCK": empty_setups})

        bad_setup = replace(cfg.PROFILES["NSE_STOCK"], allowed_setups=("UNKNOWN_SETUP",))
        with self.assertRaisesRegex(cfg.ConfigValidationError, "UNKNOWN_SETUP"):
            cfg.validate_config(profiles={"NSE_STOCK": bad_setup})

    def test_models_quote_and_position_properties(self) -> None:
        q = m.Quote(
            instrument_key="NSE_FO|12345",
            ts=datetime(2026, 11, 20, 10, 0),
            ltp=30.0,
            bid=29.90,
            ask=30.10,
            ask_depth=(m.DepthLevel(30.10, 1500, 3), m.DepthLevel(30.15, 2000, 4)),
        )
        self.assertAlmostEqual(q.mid, 30.0, places=6)
        self.assertAlmostEqual(q.abs_spread, 0.20, places=6)
        self.assertAlmostEqual(q.rel_spread, 0.20 / 30.0, places=6)
        self.assertEqual(q.top5_ask_qty, 3500)

        c = m.Contract(
            symbol="RELIANCE",
            exchange="NSE_FO",
            instrument_key="NSE_FO|12345",
            trading_symbol="RELIANCE26NOV1380CE",
            side=m.Side.CE,
            strike=1380.0,
            expiry=date(2026, 11, 24),
            lot_size=500,
            tick_size=0.05,
        )
        pos = m.Position(
            trade_id="T1",
            lane=m.Lane.NSE_STOCKS,
            profile_key="NSE_STOCK",
            symbol="RELIANCE",
            contract=c,
            lots=1,
            entry_ts=datetime(2026, 11, 20, 10, 0),
            entry_fill=30.0,
            initial_opt_sl=24.0,
            current_opt_sl=24.0,
            opt_risk_pts=6.0,
            underlying_entry=1380.0,
            underlying_sl=1369.0,
            peak_bid=30.0,
        )
        self.assertEqual(pos.total_units, 500)
        self.assertEqual(pos.position_1r_inr, 3000.0)
        self.assertEqual(pos.tick_size, 0.05)


if __name__ == "__main__":
    unittest.main()
