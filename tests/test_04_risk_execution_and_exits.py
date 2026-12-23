"""v4.4 Risk Manager, Execution Engine, Position Manager & Exits Suite."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
import tempfile
import unittest

from core import clock
from core import config as cfg
from core import models as m
from core import pricing
from execution import exits
from execution.execution_engine import ExecutionEngine
from execution.position_manager import PositionManager
from execution.risk_manager import RiskManager
from feed.market_data import MicrostructureSnapshot


def _mk_contract(
    symbol: str = "CRUDEOIL",
    ikey: str = "MCX_FO|CRUDE_6000CE",
    lot_size: int = 100,
    exchange: str = "MCX_FO",
) -> m.Contract:
    return m.Contract(
        symbol=symbol,
        exchange=exchange,
        instrument_key=ikey,
        trading_symbol=f"{symbol}_6000CE",
        side=m.Side.CE,
        strike=6000.0,
        expiry=date(2027, 1, 15),
        lot_size=lot_size,
        tick_size=0.10 if exchange == "MCX_FO" else 0.05,
        freeze_qty=10000,
    )


def _mk_signal(
    profile_key: str = "CRUDEOIL",
    lane: m.Lane = m.Lane.MCX_CRUDE,
    symbol: str = "CRUDEOIL",
    opt_entry: float = 150.0,
    opt_risk_pts: float = 20.0,
    u_px: float = 6000.0,
    u_sl: float = 5960.0,
    now: datetime | None = None,
    lot_size: int = 100,
    exchange: str = "MCX_FO",
) -> m.Signal:
    t = now or datetime(2026, 12, 22, 16, 0, 0, tzinfo=clock.IST)
    c = _mk_contract(symbol=symbol, lot_size=lot_size, exchange=exchange)
    return m.Signal(
        signal_id=f"SIG_{symbol}_{int(t.timestamp())}",
        lane=lane,
        profile_key=profile_key,
        symbol=symbol,
        side=m.Side.CE,
        bar_ts=t - timedelta(minutes=5),
        underlying_price=u_px,
        atr_value=25.0,
        setup_reason="DONCHIAN_5M",
        contract=c,
        signal_ask=opt_entry,
        delta_used=0.50,
        opt_risk_pts=opt_risk_pts,
        underlying_sl=u_sl,
    )


def _mk_fill(sig: m.Signal, fill_price: float, order_id: str = "O1") -> m.FillEvent:
    return m.FillEvent(
        order_id=order_id,
        client_tag=f"TAG_{order_id}",
        lane=sig.lane,
        symbol=sig.symbol,
        contract=sig.contract,
        order_side=m.OrderSide.BUY,
        filled_lots=1,
        fill_price=fill_price,
        charges_inr=40.0,
        fill_ts=sig.bar_ts + timedelta(minutes=5),
    )


def _mk_closed_trade(
    lane: m.Lane = m.Lane.MCX_CRUDE,
    profile_key: str = "CRUDEOIL",
    symbol: str = "CRUDEOIL",
    net_pnl_inr: float = -2000.0,
    net_r: float = -1.0,
    exit_ts: datetime | None = None,
) -> m.ClosedTrade:
    t = exit_ts or datetime(2026, 12, 22, 16, 10, 0, tzinfo=clock.IST)
    return m.ClosedTrade(
        trade_id=f"T_{int(t.timestamp())}_{abs(int(net_pnl_inr))}",
        lane=lane,
        profile_key=profile_key,
        symbol=symbol,
        contract_key="MCX_FO|CRUDE_6000CE",
        trading_symbol="CRUDEOIL_6000CE",
        side=m.Side.CE,
        lot_size=100,
        lots=1,
        entry_ts=t - timedelta(minutes=10),
        exit_ts=t,
        entry_fill=150.0,
        exit_fill=130.0 if net_pnl_inr < 0 else 170.0,
        initial_opt_risk_pts=20.0,
        exit_reason="EXIT_OPT_SL" if net_pnl_inr < 0 else "EXIT_RUNG1_LOCK",
        gross_pnl_inr=net_pnl_inr + 80.0,
        charges_inr=80.0,
        net_pnl_inr=net_pnl_inr,
        net_r=net_r,
        mfe_r=0.5 if net_pnl_inr > 0 else 0.1,
        mae_r=1.0 if net_pnl_inr < 0 else 0.2,
        bars_held=2,
        active_rung_reached=1 if net_pnl_inr > 0 else 0,
        exit_stage="RUNG1_LOCK" if net_pnl_inr > 0 else "OPEN_RISK",
        setup_reason="DONCHIAN_5M",
    )


class TestRiskManager(unittest.TestCase):
    def test_post_loss_1bar_and_post_win_0bar_cooldown(self) -> None:
        """v4.6: Loss cooldowns purged and shared pool preserves full fixed lots (no silent downsize)."""
        rm = RiskManager()
        prof = cfg.PROFILES["CRUDEOIL"]
        t0 = datetime(2026, 12, 22, 16, 0, 0, tzinfo=clock.IST)
        rm.reset_for_day(t0.date())

        rm.record_closed_trade(_mk_closed_trade(net_pnl_inr=-1500.0, net_r=-0.75, exit_ts=t0), prof)
        sig_soon = _mk_signal(now=t0 + timedelta(minutes=2))
        v_ok = rm.evaluate(sig_soon, prof, {}, 80.0, t0 + timedelta(minutes=2))
        self.assertTrue(v_ok.approved, f"Expected immediate re-entry with cooldowns removed, got {v_ok}")
        self.assertEqual(v_ok.lots, cfg.FIXED_LOTS_BY_SYMBOL["CRUDEOIL"])

        # Beyond shared capital pool -> rejected as INSUFFICIENT_CAPITAL (never silently downsized)
        sig_huge = _mk_signal(opt_entry=900.0, opt_risk_pts=20.0, now=t0 + timedelta(minutes=4))
        v_cap = rm.evaluate(sig_huge, prof, {}, 80.0, t0 + timedelta(minutes=4))
        self.assertFalse(v_cap.approved)
        self.assertEqual(v_cap.reason_code, "INSUFFICIENT_CAPITAL")

    def test_win_streak_reset_requires_020r_and_fixed_lots_without_stepdown(self) -> None:
        rm = RiskManager()
        prof = cfg.PROFILES["CRUDEOIL"]
        t0 = datetime(2026, 12, 22, 16, 0, 0, tzinfo=clock.IST)
        rm.reset_for_day(t0.date())

        rm.record_closed_trade(_mk_closed_trade(net_pnl_inr=-2000.0, net_r=-1.0, exit_ts=t0), prof)
        rm.record_closed_trade(
            _mk_closed_trade(net_pnl_inr=-2000.0, net_r=-1.0, exit_ts=t0 + timedelta(minutes=10)), prof
        )
        st = rm.lane_status(m.Lane.MCX_CRUDE, prof, now=t0 + timedelta(minutes=20))
        self.assertFalse(st["stepdown_active"])

        # Fixed lots are preserved even after 2 consecutive losses & regardless of wide per-trade INR risk
        sig_crude = _mk_signal(opt_entry=150.0, opt_risk_pts=30.0, now=t0 + timedelta(minutes=20))
        v_crude = rm.evaluate(sig_crude, prof, {}, 80.0, t0 + timedelta(minutes=20))
        self.assertTrue(v_crude.approved, f"Expected fixed lots without RISK_TOO_WIDE/stepdown: {v_crude}")
        self.assertEqual(v_crude.lots, cfg.FIXED_LOTS_BY_SYMBOL["CRUDEOIL"])

        # Tiny scratch win (+0.05R < 0.20R) must NOT reset consecutive losses
        rm.record_closed_trade(
            _mk_closed_trade(net_pnl_inr=100.0, net_r=0.05, exit_ts=t0 + timedelta(minutes=25)), prof
        )
        st_after_scratch = rm.lane_status(m.Lane.MCX_CRUDE, prof, now=t0 + timedelta(minutes=30))
        self.assertEqual(st_after_scratch["consec_losses"], 2)

        # Genuine win (>= 0.20R) resets consecutive losses
        rm.record_closed_trade(
            _mk_closed_trade(net_pnl_inr=1000.0, net_r=0.50, exit_ts=t0 + timedelta(minutes=35)), prof
        )
        st_after_win = rm.lane_status(m.Lane.MCX_CRUDE, prof, now=t0 + timedelta(minutes=40))
        self.assertEqual(st_after_win["consec_losses"], 0)


class TestExecutionEngineAndPricing(unittest.TestCase):
    def test_paper_only_lock_blocks_live_mode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eng = ExecutionEngine(reports_dir=Path(td), execution_mode="LIVE")
            prof = cfg.PROFILES["CRUDEOIL"]
            c = _mk_contract()
            t0 = datetime(2026, 12, 22, 16, 0, 0, tzinfo=clock.IST)
            q = m.Quote(instrument_key=c.instrument_key, ltp=150.0, bid=149.8, ask=150.2, ts=t0)
            with self.assertRaises(RuntimeError):
                eng.submit_paper_order(
                    m.Lane.MCX_CRUDE, prof, "CRUDEOIL", c, m.OrderSide.BUY, 1, q, t0
                )

    def test_depth_walk_and_statutory_charges(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eng = ExecutionEngine(reports_dir=Path(td), execution_mode="PAPER")
            prof = cfg.PROFILES["CRUDEOIL"]
            c = _mk_contract()
            t0 = datetime(2026, 12, 22, 16, 0, 0, tzinfo=clock.IST)
            q = m.Quote(
                instrument_key=c.instrument_key,
                ts=t0,
                ltp=150.0,
                bid=149.8,
                ask=150.2,
                bid_depth=[m.DepthLevel(149.8, 200, 2)],
                ask_depth=[m.DepthLevel(150.2, 200, 2)],
            )
            fill = eng.submit_paper_order(
                m.Lane.MCX_CRUDE, prof, "CRUDEOIL", c, m.OrderSide.BUY, 1, q, t0
            )
            self.assertAlmostEqual(fill.fill_price, 150.2, places=2)
            self.assertGreater(fill.charges_inr, cfg.BROKERAGE_PER_ORDER_RS)
            buy_chg = pricing.compute_order_charges("MCX_FO", "BUY", 100, 150.0)["total"]
            sell_chg = pricing.compute_order_charges("MCX_FO", "SELL", 100, 150.0)["total"]
            self.assertGreater(buy_chg + sell_chg, 60.0)


class TestPositionManagerAndExits(unittest.TestCase):
    def test_ofi_floor_blocked_when_ofi_not_ready(self) -> None:
        """v4.5 OFI runner guard: unwarmed ofi_ready=False or MFE < 2.50R never arms; arms STAGE2_OFI_LOCK at active_rung>=2 & MFE>=2.50R."""
        with tempfile.TemporaryDirectory() as td:
            pm = PositionManager(reports_dir=Path(td))
            sig = _mk_signal(opt_entry=100.0, opt_risk_pts=20.0)
            pos = pm.open_position(sig, _mk_fill(sig, 100.0, "O1"))
            pos.peak_bid = 152.0  # +2.60R
            pos.last_live_bid = 150.0
            pos.mfe_r = 2.60
            pos.active_rung = 2
            pos.current_opt_sl = 120.0

            unwarmed_micro = MicrostructureSnapshot(
                instrument_key=sig.contract.instrument_key,
                ticks_seen=2,
                ofi_z=-2.5,
                micro_skew_avg=-0.5,
                top3_flow_ratio=0.30,
                ofi_ready=False,
            )
            stage_none = exits.apply_dynamic_ofi_floor_to_pos(pos, unwarmed_micro, 1.0, 150.0)
            self.assertIsNone(stage_none)
            self.assertFalse(pos.ofi_shield_armed)

            # Warm OFI below 2.50R MFE must NOT choke early runners
            pos.mfe_r = 1.80
            warm_micro = MicrostructureSnapshot(
                instrument_key=sig.contract.instrument_key,
                ticks_seen=20,
                ofi_z=-2.5,
                micro_skew_avg=-0.5,
                top3_flow_ratio=0.30,
                ofi_ready=True,
            )
            self.assertIsNone(exits.apply_dynamic_ofi_floor_to_pos(pos, warm_micro, 1.0, 134.0))

            # At MFE >= 2.50R and active_rung >= 2, warm hostile OFI tightens to 70% peak lock
            pos.mfe_r = 2.60
            stage_armed = exits.apply_dynamic_ofi_floor_to_pos(pos, warm_micro, 1.0, 150.0)
            self.assertEqual(stage_armed, "STAGE2_OFI_LOCK")
            self.assertTrue(pos.ofi_shield_armed)
            self.assertGreater(pos.current_opt_sl, 135.0)

    def test_three_rung_progression_and_rung3_target_hit(self) -> None:
        """v4.6 unified 7-rung progression through R1 -> R2 -> R3=3.00R target."""
        with tempfile.TemporaryDirectory() as td:
            pm = PositionManager(reports_dir=Path(td))
            sig = _mk_signal(
                profile_key="NATGASMINI",
                lane=m.Lane.MCX_NATGAS,
                symbol="NATGASMINI",
                opt_entry=100.0,
                opt_risk_pts=20.0,
                lot_size=250,
            )
            pos = pm.open_position(sig, _mk_fill(sig, 100.0, "O2"))
            t = sig.bar_ts + timedelta(minutes=5)
            pm.on_tick(pos.trade_id, 118.0, 6040.0, t + timedelta(seconds=5))
            pm.on_tick(pos.trade_id, 118.0, 6040.0, t + timedelta(seconds=10))
            self.assertEqual(pos.active_rung, 1)

            pm.on_tick(pos.trade_id, 130.0, 6070.0, t + timedelta(seconds=15))
            pm.on_tick(pos.trade_id, 130.0, 6070.0, t + timedelta(seconds=20))
            self.assertEqual(pos.active_rung, 2)

            exit_reason = pm.on_tick(
                pos.trade_id, 160.5, 6140.0, t + timedelta(seconds=25), executable_bid=160.0
            )
            self.assertEqual(exit_reason, "EXIT_RUNG3_TARGET")

    def test_micro_stub_glitch_ignored_on_healthy_or_stale_underlying(self) -> None:
        self.assertTrue(exits.is_micro_stub_glitch(0.05, 100.0, underlying_healthy=True))
        self.assertTrue(
            exits.is_micro_stub_glitch(0.05, 100.0, underlying_healthy=False, underlying_stale=True)
        )
        self.assertFalse(
            exits.is_micro_stub_glitch(0.05, 100.0, underlying_healthy=False, underlying_stale=False)
        )

    def test_dead_trade_iv_crush_and_stagnation_tighten(self) -> None:
        from dataclasses import replace as dc_replace
        from unittest.mock import patch
        prof = cfg.PROFILES["CRUDEOIL"]
        # v4.6 defaults disable dead-trade and IV-crush early exits
        self.assertIsNone(exits.check_dead_trade_guard(8, 0.10, 92.0, 100.0, 20.0, prof))
        self.assertIsNone(
            exits.check_iv_crush_stall(3, 0.20, 40.0, 30.0, vega=1.5, opt_risk_pts=20.0)
        )
        # Guard functions still work when explicitly enabled
        prof_on = dc_replace(prof, dead_trade_max_bars=8)
        self.assertEqual(
            exits.check_dead_trade_guard(8, 0.10, 92.0, 100.0, 20.0, prof_on),
            "EXIT_DEAD_TRADE",
        )
        with patch.object(cfg, "IV_CRUSH_EXIT_DROP_PCT", 8.0):
            self.assertEqual(
                exits.check_iv_crush_stall(3, 0.20, 40.0, 30.0, vega=1.5, opt_risk_pts=20.0),
                "EXIT_IV_CRUSH_STALL",
            )
            self.assertIsNone(
                exits.check_iv_crush_stall(3, 0.20, 40.0, 30.0, vega=0.1, opt_risk_pts=20.0)
            )

    def test_v45_convex_runner_unlimited_upside_and_2tick_profit_lock(self) -> None:
        """v4.6 unified 8-rung ladder (0.30->-0.30, 0.50->-0.10, 0.85->0.35, 1.15->0.65, 1.50->1.00, 2.00->1.55, 2.50->2.10, 3.00 target) + 1-tick SL."""
        with tempfile.TemporaryDirectory() as td:
            pm = PositionManager(reports_dir=Path(td))
            t = datetime(2026, 7, 15, 18, 0, tzinfo=clock.IST)
            sig = _mk_signal(opt_entry=100.0, opt_risk_pts=20.0)
            pos = pm.open_position(sig, _mk_fill(sig, 100.0, "O1"))

            # Rung 0.3 at +0.30R (106.0) -> pulls SL from 80.0 (-1.00R) to 94.0 (-0.30R)
            pm.on_tick(pos.trade_id, 106.0, 6015.0, t + timedelta(seconds=2))
            pm.on_tick(pos.trade_id, 106.0, 6015.0, t + timedelta(seconds=4))
            self.assertEqual(pos.exit_stage, "RUNG_03")
            self.assertEqual(pos.active_rung, 0)
            self.assertAlmostEqual(pos.current_opt_sl, 94.0, places=2)

            # Rung 0.5 at +0.50R (110.0) -> pulls SL from 94.0 (-0.30R) to 98.0 (-0.10R)
            pm.on_tick(pos.trade_id, 110.0, 6025.0, t + timedelta(seconds=5))
            pm.on_tick(pos.trade_id, 110.0, 6025.0, t + timedelta(seconds=10))
            self.assertEqual(pos.exit_stage, "RUNG_05")
            self.assertEqual(pos.active_rung, 0)
            self.assertAlmostEqual(pos.current_opt_sl, 98.0, places=2)

            # Rung 1 at +0.85R (117.0) -> +0.35R floor + cost_slip (~107.9)
            pm.on_tick(pos.trade_id, 117.0, 6035.0, t + timedelta(seconds=15))
            pm.on_tick(pos.trade_id, 117.0, 6035.0, t + timedelta(seconds=20))
            self.assertEqual(pos.active_rung, 1)
            self.assertEqual(pos.exit_stage, "RUNG_1")
            self.assertTrue(exits.is_profit_locked(pos))
            self.assertGreaterEqual(pos.current_opt_sl, 107.0)

            # Rung 1.5 at +1.15R (123.0) -> +0.65R floor + cost_slip (~113.9)
            pm.on_tick(pos.trade_id, 123.0, 6045.0, t + timedelta(seconds=25))
            pm.on_tick(pos.trade_id, 123.0, 6045.0, t + timedelta(seconds=30))
            self.assertEqual(pos.exit_stage, "RUNG_15")
            self.assertGreaterEqual(pos.current_opt_sl, 113.0)

            # Rung 2 at +1.50R (130.0) -> +1.00R floor + cost_slip (~120.9)
            pm.on_tick(pos.trade_id, 130.0, 6060.0, t + timedelta(seconds=35))
            pm.on_tick(pos.trade_id, 130.0, 6060.0, t + timedelta(seconds=40))
            self.assertEqual(pos.active_rung, 2)
            self.assertEqual(pos.exit_stage, "RUNG_2")
            self.assertGreaterEqual(pos.current_opt_sl, 120.0)

            # Rung 2.5 at +2.00R (140.0) -> +1.55R floor + cost_slip (~131.9)
            pm.on_tick(pos.trade_id, 140.0, 6080.0, t + timedelta(seconds=45))
            pm.on_tick(pos.trade_id, 140.0, 6080.0, t + timedelta(seconds=50))
            self.assertEqual(pos.exit_stage, "RUNG_25")
            self.assertGreaterEqual(pos.current_opt_sl, 131.0)

            # Rung 2.75 at +2.50R (150.0) -> +2.10R floor + cost_slip (~142.9)
            pm.on_tick(pos.trade_id, 150.0, 6100.0, t + timedelta(seconds=55))
            pm.on_tick(pos.trade_id, 150.0, 6100.0, t + timedelta(seconds=60))
            self.assertEqual(pos.exit_stage, "RUNG_275")
            self.assertGreaterEqual(pos.current_opt_sl, 142.0)

            # 1-tick breach below R2.75 floor exits immediately with EXIT_RUNG275_FLOOR
            r_dip1 = pm.on_tick(pos.trade_id, pos.current_opt_sl - 0.1, 6085.0, t + timedelta(seconds=65))
            self.assertEqual(r_dip1, "EXIT_RUNG275_FLOOR")

    def test_rung3_spike_never_skips_floor_ratchet_or_locks_rung3(self) -> None:
        prof = cfg.PROFILES["NATGASMINI"]
        stage, new_sl, new_rung, r3_exit = exits.evaluate_classic_three_rung(
            entry_fill=100.0,
            peak_bid=160.0,
            live_bid=160.0,
            opt_risk_pts=20.0,
            be_buf_pts=1.0,
            tick_size=0.10,
            profile=prof,
            cur_sl=80.0,
            active_rung=0,
            target_bid=160.0,
        )
        self.assertEqual(stage, "RUNG_3")
        self.assertEqual(r3_exit, "EXIT_RUNG3_TARGET")
        # Floor ratcheted up to R2.75 (+2.10R = 142.0), never stuck at 80.0
        self.assertAlmostEqual(new_sl, 142.0, places=2)
        # active_rung capped at 2 so unfilled target can still trail and re-trigger R3
        self.assertEqual(new_rung, 2)

    def test_milestones_truthful_hit_and_slippage_deducted_net_inr(self) -> None:
        prof_crude = cfg.PROFILES["CRUDEOIL"]
        prof_ng = cfg.PROFILES["NATGASMINI"]
        t = datetime(2026, 7, 15, 18, 0, tzinfo=clock.IST)
        contract = _mk_contract()
        pos = m.Position(
            trade_id="TRD_MILE",
            lane=m.Lane.MCX_CRUDE,
            profile_key="CRUDEOIL",
            symbol="CRUDEOIL",
            contract=contract,
            lots=1,
            entry_ts=t,
            entry_fill=100.0,
            initial_opt_sl=80.0,
            current_opt_sl=80.0,
            opt_risk_pts=20.0,
            underlying_entry=6000.0,
            underlying_sl=5940.0,
            entry_charges_inr=40.0,
            mfe_r=1.10,
            active_rung=0,
            exit_stage="OPEN_RISK",
        )
        expected_keys = ["R0.3", "R0.5", "R1", "R1.5", "R2", "R2.5", "R2.75", "R3"]
        ms = exits.describe_exit_milestones(pos, prof_crude, be_buf_pts=1.0)
        by_key = {item["key"]: item for item in ms["milestones"]}
        self.assertEqual(ms["mode"], "CLASSIC_3RUNG")
        self.assertEqual(list(by_key.keys()), expected_keys)
        self.assertAlmostEqual(ms["target_px"], 160.0, places=2)
        self.assertFalse(by_key["R1"]["hit"])

        ms_ng = exits.describe_exit_milestones(pos, prof_ng, be_buf_pts=1.0)
        by_key_ng = {item["key"]: item for item in ms_ng["milestones"]}
        self.assertEqual(ms_ng["mode"], "CLASSIC_3RUNG")
        self.assertEqual(list(by_key_ng.keys()), expected_keys)
        # Slippage deducted: R1 floor = 107.0, fill = 106.9 -> gross = 690 - charges < 650
        self.assertLess(by_key_ng["R1"]["lock_net_inr"], (107.0 - 100.0) * 100 - 40.0)

    def test_meaningful_peak_stagnation_and_r05_eia_immunity(self) -> None:
        # 1-tick noise (0.10 on 20.0 risk) is NOT a meaningful new peak (min step = max(0.20, 1.0) = 1.0)
        self.assertFalse(exits.is_meaningful_new_peak(120.10, 120.0, 0.10, 20.0))
        self.assertTrue(exits.is_meaningful_new_peak(121.00, 120.0, 0.10, 20.0))

        # Wed summer EIA flatten window (19:55-20:10 IST): unlocked flattens, profit-locked is spared
        wed_eia = datetime(2026, 7, 15, 20, 0, tzinfo=clock.IST)
        self.assertTrue(clock.is_eia_flatten_window("CRUDEOIL", wed_eia, active_rung=0, profit_locked=False))
        self.assertFalse(clock.is_eia_flatten_window("CRUDEOIL", wed_eia, active_rung=0, profit_locked=True))

    def test_rung3_fractional_vwap_entry_floors_to_tick_and_be_shield_cushion(self) -> None:
        """Regression: fractional VWAP entries must floor Rung 3 to tick_size, and BE Shield keeps 3-tick cushion."""
        from dataclasses import replace as dc_replace
        prof = dc_replace(cfg.PROFILES["NSE_STOCK"], rung3_target_r=2.00)
        self.assertAlmostEqual(pricing.round_down_to_tick(30.3833, 0.05), 30.35, places=4)
        self.assertAlmostEqual(pricing.round_down_to_tick(30.40, 0.05), 30.40, places=4)

        stage, _new_sl, _new_rung, r3_exit = exits.evaluate_classic_three_rung(
            entry_fill=22.3833,
            peak_bid=30.3833,
            live_bid=30.35,
            opt_risk_pts=4.00,
            be_buf_pts=0.30,
            tick_size=0.05,
            profile=prof,
            cur_sl=26.40,
            active_rung=2,
            target_bid=30.35,
        )
        self.assertEqual(stage, "RUNG_3")
        self.assertEqual(r3_exit, "EXIT_RUNG3_TARGET")

        be_buf = exits.compute_be_buf_pts(
            entry_charges_inr=42.0,
            est_sell_charges_inr=43.0,
            total_units=1050,
            tick_size=0.05,
            exit_slip_ticks=1,
        )
        # Charges Rs 85 / 1050 = 0.081 pts; plus (3 + 1) * 0.05 = 0.20 pts -> >= 0.28 pts
        self.assertGreaterEqual(be_buf, 0.28)

    def test_qualifying_win_clears_lane_pause(self) -> None:
        """v4.6: Consec losses are tracked for telemetry without pausing lane, and reset on qualifying win (>=0.20R)."""
        rm = RiskManager()
        prof = cfg.PROFILES["NSE_STOCK"]
        t0 = datetime(2026, 12, 23, 10, 0, 0, tzinfo=clock.IST)
        rm.reset_for_day(t0.date())
        for i in range(5):
            rm.record_closed_trade(
                _mk_closed_trade(
                    lane=m.Lane.NSE_STOCKS,
                    profile_key="NSE_STOCK",
                    symbol="RELIANCE",
                    net_pnl_inr=-2000.0,
                    net_r=-1.0,
                    exit_ts=t0 + timedelta(minutes=i),
                ),
                prof,
            )
        self.assertNotIn(m.Lane.NSE_STOCKS.value, rm._lane_pause_until)
        self.assertEqual(rm._lane_consec_losses[m.Lane.NSE_STOCKS.value], 5)
        rm.record_closed_trade(
            _mk_closed_trade(
                lane=m.Lane.NSE_STOCKS,
                profile_key="NSE_STOCK",
                symbol="RELIANCE",
                net_pnl_inr=1500.0,
                net_r=0.75,
                exit_ts=t0 + timedelta(minutes=10),
            ),
            prof,
        )
        self.assertEqual(rm._lane_consec_losses[m.Lane.NSE_STOCKS.value], 0)

    def test_fix1_net_r_rung_floors_and_peak_guard(self) -> None:
        """Fix 1: net-R floors add cost_slip_pts so realized net R >= labeled floor, and never arm above peak."""
        prof = cfg.PROFILES["NATGASMINI"]
        cost_slip = exits.compute_cost_slip_pts(
            entry_charges_inr=42.0,
            est_sell_charges_inr=43.0,
            total_units=100,
            tick_size=0.10,
            exit_slip_ticks=1,
            book_walk_pts=0.10,
        )
        # (85/100) + 0.10 + 0.10 = 1.05 (0.35R=7.0 + 1.05 -> 108.10)
        self.assertAlmostEqual(cost_slip, 1.05, places=2)

        stage, new_sl, new_rung, _ = exits.evaluate_classic_three_rung(
            entry_fill=100.0,
            peak_bid=117.0,
            live_bid=117.0,
            opt_risk_pts=20.0,
            be_buf_pts=1.30,
            tick_size=0.10,
            profile=prof,
            cur_sl=80.0,
            active_rung=0,
            cost_slip_pts=cost_slip,
        )
        self.assertEqual(stage, "RUNG_1")
        self.assertEqual(new_rung, 1)
        self.assertAlmostEqual(new_sl, 108.10, places=2)

        # Peak guard: when cost_slip_pts would push R1 floor above peak_bid, R1 must NOT arm
        _stage_g, sl_guarded, rung_guarded, _ = exits.evaluate_classic_three_rung(
            entry_fill=100.0,
            peak_bid=101.6,
            live_bid=101.6,
            opt_risk_pts=2.0,
            be_buf_pts=1.0,
            tick_size=0.10,
            profile=prof,
            cur_sl=98.0,
            active_rung=0,
            cost_slip_pts=1.50,
        )
        self.assertEqual(rung_guarded, 0)
        self.assertLess(sl_guarded, 101.6)

    def test_fix2_multilot_be_buffer_scales_with_lots_and_book_walk(self) -> None:
        """Fix 2: multi-lot BE buffer adds extra_lot_ticks and book_walk_pts."""
        buf_1lot = exits.compute_be_buf_pts(
            entry_charges_inr=40.0,
            est_sell_charges_inr=40.0,
            total_units=100,
            tick_size=0.10,
            exit_slip_ticks=1,
            lots=1,
            book_walk_pts=0.0,
        )
        buf_3lot = exits.compute_be_buf_pts(
            entry_charges_inr=40.0,
            est_sell_charges_inr=40.0,
            total_units=300,
            tick_size=0.10,
            exit_slip_ticks=1,
            lots=3,
            book_walk_pts=0.40,
        )
        self.assertGreater(buf_3lot, buf_1lot)
        self.assertGreaterEqual(buf_3lot, 0.27 + 0.40 + 0.40 + 0.40 - 0.05)

    def test_fix3_crude_min_risk_pct_and_entry_fill_reanchoring(self) -> None:
        """Fix 3: CRUDEOIL min_opt_risk_pct lowered to 0.03 and open_position re-anchors 1R to fill_price."""
        self.assertAlmostEqual(cfg.PROFILES["CRUDEOIL"].min_opt_risk_pct, 0.03, places=4)
        with tempfile.TemporaryDirectory() as td:
            pm = PositionManager(reports_dir=Path(td))
            sig = _mk_signal(
                opt_entry=300.0,
                opt_risk_pts=9.0,
                u_px=6000.0,
                u_sl=5990.0,
            )
            pos = pm.open_position(sig, _mk_fill(sig, 400.0, "O_ANCHOR"))
            self.assertAlmostEqual(pos.opt_risk_pts, 12.0, places=2)
            self.assertAlmostEqual(pos.initial_opt_sl, 388.0, places=2)

    def test_fix4_shadow_v1_parity_and_dynamic_race_specs(self) -> None:
        """Fix 4: Shadow V1_CLASSIC_3RUNG runs 5m dead-trade guard & dynamic shadow race specs match cfg."""
        from dashboard.paper_dashboard import _build_shadow_race_specs
        from shadow.shadow_evaluator import ShadowEvaluator

        specs = _build_shadow_race_specs()
        spec_names = [s[0] for s in specs]
        self.assertIn("V0_BASELINE", spec_names)
        for v in cfg.SHADOW_VARIANTS:
            if v != "V1_CLASSIC_3RUNG":
                self.assertIn(v, spec_names)
        v0 = next(s for s in specs if s[0] == "V0_BASELINE")
        self.assertIn("8-Rung Ladder", v0[2])
        self.assertIn("3.0R Target", v0[2])

        with tempfile.TemporaryDirectory() as td:
            se = ShadowEvaluator(reports_dir=Path(td))
            t0 = datetime(2026, 12, 23, 18, 0, tzinfo=clock.IST)
            from dataclasses import replace as dc_replace
            from unittest.mock import patch
            closed = dc_replace(
                _mk_closed_trade(net_pnl_inr=-500.0, net_r=-0.25, exit_ts=t0 + timedelta(minutes=2)),
                entry_ts=t0,
                entry_fill=100.0,
                exit_fill=95.0,
                initial_opt_risk_pts=20.0,
                tick_trail=[(t0.isoformat(), 99.0, 6000.0)],
            )
            se.evaluate_closed_trade(closed, track_open=True)
            self.assertTrue(se.pending_variants, "Expected pending shadow variants after early live exit")
            for pv in se.pending_variants.values():
                pv.last_live = 92.0
            # With dead_trade_max_bars=8 enabled, 5m dead-trade guard still closes shadow variants
            enabled_profs = dict(cfg.PROFILES)
            enabled_profs["CRUDEOIL"] = dc_replace(cfg.PROFILES["CRUDEOIL"], dead_trade_max_bars=8)
            fired = False
            with patch.dict(cfg.PROFILES, enabled_profs):
                for i in range(1, 12):
                    bar_ts = t0 + timedelta(minutes=5 * i)
                    se.on_5m_bar_close(bar_ts, md=None)
                    if not se.pending_variants:
                        fired = True
                        break
            self.assertTrue(fired, "Expected shadow V1_CLASSIC_3RUNG to close via 5m dead-trade guard")


if __name__ == "__main__":
    unittest.main()
