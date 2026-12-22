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
        rm = RiskManager()
        prof = cfg.PROFILES["CRUDEOIL"]
        t0 = datetime(2026, 12, 22, 16, 0, 0, tzinfo=clock.IST)
        rm.reset_for_day(t0.date())

        rm.record_closed_trade(_mk_closed_trade(net_pnl_inr=-1500.0, net_r=-0.75, exit_ts=t0), prof)
        sig_soon = _mk_signal(now=t0 + timedelta(minutes=2))
        v_block = rm.evaluate(sig_soon, prof, {}, 80.0, t0 + timedelta(minutes=2))
        self.assertFalse(v_block.approved)
        self.assertIn("COOLDOWN", v_block.reason_code)

        sig_later = _mk_signal(now=t0 + timedelta(minutes=6))
        v_ok = rm.evaluate(sig_later, prof, {}, 80.0, t0 + timedelta(minutes=6))
        self.assertTrue(v_ok.approved, f"Expected pass after 1-bar cooldown, got {v_ok}")

        t_win = t0 + timedelta(minutes=10)
        rm.record_closed_trade(_mk_closed_trade(net_pnl_inr=2000.0, net_r=1.0, exit_ts=t_win), prof)
        sig_imm = _mk_signal(now=t_win + timedelta(seconds=30))
        v_win_ok = rm.evaluate(sig_imm, prof, {}, 80.0, t_win + timedelta(seconds=30))
        self.assertTrue(v_win_ok.approved, f"Expected 0-bar post-win cooldown, got {v_win_ok}")

    def test_win_streak_reset_requires_020r_and_stepdown_caps_lots(self) -> None:
        rm = RiskManager()
        prof = cfg.PROFILES["CRUDEOIL"]
        t0 = datetime(2026, 12, 22, 16, 0, 0, tzinfo=clock.IST)
        rm.reset_for_day(t0.date())

        rm.record_closed_trade(_mk_closed_trade(net_pnl_inr=-2000.0, net_r=-1.0, exit_ts=t0), prof)
        rm.record_closed_trade(
            _mk_closed_trade(net_pnl_inr=-2000.0, net_r=-1.0, exit_ts=t0 + timedelta(minutes=10)), prof
        )
        st = rm.lane_status(m.Lane.MCX_CRUDE, prof, now=t0 + timedelta(minutes=20))
        self.assertTrue(st["stepdown_active"])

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
            self.assertAlmostEqual(fill.fill_price, 150.3, places=2)
            self.assertGreater(fill.charges_inr, cfg.BROKERAGE_PER_ORDER_RS)
            buy_chg = pricing.compute_order_charges("MCX_FO", "BUY", 100, 150.0)["total"]
            sell_chg = pricing.compute_order_charges("MCX_FO", "SELL", 100, 150.0)["total"]
            self.assertGreater(buy_chg + sell_chg, 60.0)


class TestPositionManagerAndExits(unittest.TestCase):
    def test_ofi_floor_blocked_when_ofi_not_ready(self) -> None:
        """Bug #2 regression: unwarmed/stale ofi_ready=False must never arm OFI floor."""
        with tempfile.TemporaryDirectory() as td:
            pm = PositionManager(reports_dir=Path(td))
            sig = _mk_signal(opt_entry=100.0, opt_risk_pts=20.0)
            pos = pm.open_position(sig, _mk_fill(sig, 100.0, "O1"))
            pos.peak_bid = 112.0
            pos.last_live_bid = 112.0
            pos.mfe_r = 0.60

            unwarmed_micro = MicrostructureSnapshot(
                instrument_key=sig.contract.instrument_key,
                ticks_seen=2,
                ofi_z=-2.5,
                micro_skew_avg=-0.5,
                top3_flow_ratio=0.30,
                ofi_ready=False,
            )
            stage_none = exits.apply_dynamic_ofi_floor_to_pos(pos, unwarmed_micro, 1.0, 111.0)
            self.assertIsNone(stage_none)
            self.assertFalse(pos.ofi_shield_armed)

            warm_micro = MicrostructureSnapshot(
                instrument_key=sig.contract.instrument_key,
                ticks_seen=20,
                ofi_z=-2.5,
                micro_skew_avg=-0.5,
                top3_flow_ratio=0.30,
                ofi_ready=True,
            )
            stage_armed = exits.apply_dynamic_ofi_floor_to_pos(pos, warm_micro, 1.0, 111.0)
            self.assertEqual(stage_armed, "STAGE1_OFI_SHIELD")
            self.assertTrue(pos.ofi_shield_armed)
            self.assertGreater(pos.current_opt_sl, 100.0)

    def test_three_rung_progression_and_rung3_target_hit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pm = PositionManager(reports_dir=Path(td))
            sig = _mk_signal(opt_entry=100.0, opt_risk_pts=20.0)
            pos = pm.open_position(sig, _mk_fill(sig, 100.0, "O2"))
            t = sig.bar_ts + timedelta(minutes=5)
            pm.on_tick(pos.trade_id, 120.0, 6040.0, t + timedelta(seconds=5))
            pm.on_tick(pos.trade_id, 120.0, 6040.0, t + timedelta(seconds=10))
            self.assertEqual(pos.active_rung, 1)

            pm.on_tick(pos.trade_id, 135.0, 6070.0, t + timedelta(seconds=15))
            pm.on_tick(pos.trade_id, 135.0, 6070.0, t + timedelta(seconds=20))
            self.assertEqual(pos.active_rung, 2)

            pm.on_tick(pos.trade_id, 162.0, 6120.0, t + timedelta(seconds=25), executable_bid=161.5)
            exit_reason = pm.on_tick(
                pos.trade_id, 162.0, 6120.0, t + timedelta(seconds=30), executable_bid=161.5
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
        prof = cfg.PROFILES["CRUDEOIL"]
        self.assertEqual(
            exits.check_dead_trade_guard(8, 0.10, 92.0, 100.0, 20.0, prof),
            "EXIT_DEAD_TRADE",
        )
        self.assertEqual(
            exits.check_iv_crush_stall(3, 0.20, 40.0, 30.0, vega=1.5, opt_risk_pts=20.0),
            "EXIT_IV_CRUSH_STALL",
        )
        self.assertIsNone(
            exits.check_iv_crush_stall(3, 0.20, 40.0, 30.0, vega=0.1, opt_risk_pts=20.0)
        )


if __name__ == "__main__":
    unittest.main()
