"""Regression tests for Master Audit Blueprint fixes (#18, #19, #20/#38, #22, #45-B, #47-B)."""

from __future__ import annotations

from datetime import date, datetime
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import daemon as dm
from core import clock
from core import config as cfg
from core import models as m
from strategy.strategy_engine import StrategyEngine


class TestAuditBlueprintRegressions(unittest.TestCase):
    def test_id19_effective_adx_min_uses_lunch_threshold(self) -> None:
        prof = cfg.PROFILES["NSE_STOCK"]
        morning = datetime(2026, 12, 18, 10, 15, tzinfo=clock.IST)
        lunch = datetime(2026, 12, 18, 12, 15, tzinfo=clock.IST)
        afternoon = datetime(2026, 12, 18, 14, 15, tzinfo=clock.IST)

        self.assertAlmostEqual(StrategyEngine._effective_adx_min(prof, morning), prof.adx_min)
        self.assertAlmostEqual(
            StrategyEngine._effective_adx_min(prof, lunch),
            max(prof.adx_min, prof.adx_lunch_min),
        )
        self.assertAlmostEqual(StrategyEngine._effective_adx_min(prof, afternoon), prof.adx_min)

    def test_id20_id38_closed_trade_from_record_preserves_fields(self) -> None:
        rec = {
            "trade_id": "T_REG_1",
            "lane": "MCX_CRUDE",
            "profile_key": "CRUDEOIL",
            "symbol": "CRUDEOIL",
            "trading_symbol": "CRUDEOIL 6000 CE",
            "instrument_key": "MCX_FO|CRD6000CE",
            "side": "CE",
            "lots": 1,
            "lot_size": 100,
            "entry_ts": "2026-12-18T10:00:00+05:30",
            "exit_ts": "2026-12-18T10:15:00+05:30",
            "entry_fill": 120.0,
            "exit_fill": 140.0,
            "initial_opt_risk_pts": 15.0,
            "gross_pnl_inr": 2000.0,
            "charges_inr": 60.0,
            "net_pnl_inr": 1940.0,
            "net_r": 1.29,
            "exit_reason": "EXIT_RUNG2_FLOOR",
            "exit_stage": "RUNG2_LOCK",
            "bars_held": 3,
            "mfe_r": 1.6,
            "mae_r": 0.2,
            "setup_reason": "DONCHIAN_5M",
            "entry_telemetry": {"fill_mode": "IMMEDIATE", "broker_iv": 24.5},
            "tick_size": 0.1,
            "underlying_sl": 5945.5,
        }
        ct = m.ClosedTrade.from_record(rec)
        self.assertEqual(ct.setup_reason, "DONCHIAN_5M")
        self.assertEqual(ct.entry_telemetry.get("broker_iv"), 24.5)
        self.assertAlmostEqual(ct.tick_size, 0.1)
        self.assertAlmostEqual(ct.underlying_sl, 5945.5)

    def test_id22_validate_config_reads_live_execution_mode_env(self) -> None:
        with patch.dict(os.environ, {"EXPANSION_EXECUTION_MODE": "INVALID_MODE"}):
            with self.assertRaises(cfg.ConfigValidationError):
                cfg.validate_config(check_env_exists=False)
        with patch.dict(os.environ, {"EXPANSION_EXECUTION_MODE": "PAPER"}):
            cfg.validate_config(check_env_exists=False)

    def test_id45b_day_profit_lock_and_halt_wired_per_profile(self) -> None:
        for key in ("CRUDEOIL", "NATGASMINI", "NSE_STOCK"):
            prof = cfg.PROFILES[key]
            self.assertGreater(prof.day_lock_start_rs, 0.0)
            self.assertGreater(prof.day_lock_keep_pct, 0.0)
            self.assertGreater(prof.daily_profit_halt_rs, prof.day_lock_start_rs)

    def test_id47b_pre_trade_margin_and_greeks_live_and_paper_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with patch.object(cfg, "REPORTS_DIR", Path(td)):
                d = dm.ExpansionDaemon(check_env_exists=False)
                prof = cfg.PROFILES["CRUDEOIL"]
                contract = m.Contract(
                    symbol="CRUDEOIL",
                    exchange="MCX_FO",
                    instrument_key="MCX_FO|CRD6000CE",
                    trading_symbol="CRUDEOIL 6000 CE",
                    side=m.Side.CE,
                    strike=6000.0,
                    expiry=date(2026, 12, 24),
                    lot_size=100,
                    tick_size=0.1,
                )
                sig = m.Signal(
                    signal_id="SIG_47B",
                    lane=m.Lane.MCX_CRUDE,
                    profile_key="CRUDEOIL",
                    symbol="CRUDEOIL",
                    side=m.Side.CE,
                    bar_ts=datetime(2026, 12, 18, 11, 0, tzinfo=clock.IST),
                    underlying_price=6000.0,
                    atr_value=25.0,
                    setup_reason="DONCHIAN_5M",
                    contract=contract,
                    signal_ask=120.0,
                    delta_used=0.5,
                    opt_risk_pts=15.0,
                    underlying_sl=5960.0,
                )
                # Default paper mode: disabled, passes immediately
                ok_paper, tel_paper = d.check_pre_trade_margin_and_greeks(sig, prof, 1)
                self.assertTrue(ok_paper)
                self.assertFalse(tel_paper["broker_checks_enabled"])

                # Enabled via env: blocks on margin shortfall, passes when sufficient
                with (
                    patch.dict(os.environ, {"EXPANSION_LIVE_BROKER_CHECKS": "1"}),
                    patch.object(
                        d.broker_api,
                        "get_funds_and_margin",
                        return_value={"ok": True, "data": {"commodity": {"available_margin": 5000.0}}},
                    ),
                    patch.object(
                        d.broker_api,
                        "post_margin",
                        return_value={"data": {"required_margin": 12000.0}},
                    ),
                    patch.object(
                        d.broker_api,
                        "get_option_greek",
                        return_value={"data": {"MCX_FO|CRD6000CE": {"iv": 28.4, "delta": 0.49}}},
                    ),
                ):
                    ok_short, tel_short = d.check_pre_trade_margin_and_greeks(sig, prof, 1)
                    self.assertFalse(ok_short)
                    self.assertAlmostEqual(tel_short["broker_iv"], 28.4)
                    self.assertAlmostEqual(tel_short["available_margin_inr"], 5000.0)

                # Offline fallback when broker API raises: does not block paper trade
                with (
                    patch.dict(os.environ, {"EXPANSION_LIVE_BROKER_CHECKS": "1"}),
                    patch.object(d.broker_api, "get_funds_and_margin", side_effect=RuntimeError("offline")),
                    patch.object(d.broker_api, "post_margin", side_effect=RuntimeError("offline")),
                    patch.object(d.broker_api, "get_option_greek", side_effect=RuntimeError("offline")),
                ):
                    ok_off, _ = d.check_pre_trade_margin_and_greeks(sig, prof, 1)
                    self.assertTrue(ok_off)


if __name__ == "__main__":
    unittest.main()
