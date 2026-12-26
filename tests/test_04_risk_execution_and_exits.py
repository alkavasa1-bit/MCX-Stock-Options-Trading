"""v4.7 Risk Manager, Execution Engine, Pricing, Position Manager & Exits Suite."""

from __future__ import annotations

from dataclasses import replace as dc_replace
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core import clock
from core import config as cfg
from core import models as m
from core import pricing
from execution import exits
from execution.execution_engine import ExecutionEngine
from execution.position_manager import PositionManager
from execution.risk_manager import RiskManager
from feed.market_data import MicrostructureSnapshot
from tests._helpers import mk_closed_trade, mk_contract, mk_fill, mk_quote, mk_signal


class TestRiskManager(unittest.TestCase):
    def test_cooldown_shared_capital_and_freeze_qty_enforcement(self) -> None:
        rm = RiskManager()
        prof = cfg.PROFILES["CRUDEOIL"]
        t0 = datetime(2026, 12, 22, 16, 0, 0, tzinfo=clock.IST)
        rm.reset_for_day(t0.date())

        # 2-bar (10m) post-loss cooldown blocks immediate re-entry, allows at +11m
        rm.record_closed_trade(mk_closed_trade(net_pnl_inr=-1500.0, net_r=-0.75, exit_ts=t0), prof)
        v_cd = rm.evaluate(mk_signal(now=t0 + timedelta(minutes=2)), prof, {}, t0 + timedelta(minutes=2))
        self.assertFalse(v_cd.approved)
        self.assertEqual(v_cd.reason_code, "COOLDOWN")

        v_ok = rm.evaluate(mk_signal(now=t0 + timedelta(minutes=11)), prof, {}, t0 + timedelta(minutes=11))
        self.assertTrue(v_ok.approved)
        self.assertEqual(v_ok.lots, cfg.FIXED_LOTS_BY_SYMBOL["CRUDEOIL"])

        # Beyond shared pool -> INSUFFICIENT_CAPITAL (never silently downsized)
        v_cap = rm.evaluate(mk_signal(opt_entry=900.0, opt_risk_pts=20.0, now=t0 + timedelta(minutes=12)), prof, {}, t0 + timedelta(minutes=12))
        self.assertFalse(v_cap.approved)
        self.assertEqual(v_cap.reason_code, "INSUFFICIENT_CAPITAL")

        # freeze_qty: NSE freeze_qty < lot_size -> FREEZE_QTY_EXCEEDED; MCX freeze_qty=1 -> caps lots to 1
        c_nse_frz = mk_contract("RELIANCE", "NSE_FO|REL_1500CE", 1500.0, lot_size=500, exchange="NSE_FO", freeze_qty=200)
        v_frz_nse = rm.evaluate(
            mk_signal("NSE_STOCK", m.Lane.NSE_STOCKS, "RELIANCE", 40.0, 4.0, 1500.0, 1485.0, t0 + timedelta(minutes=12), contract=c_nse_frz),
            cfg.PROFILES["NSE_STOCK"],
            {},
            t0 + timedelta(minutes=12),
        )
        self.assertFalse(v_frz_nse.approved)
        self.assertEqual(v_frz_nse.reason_code, "FREEZE_QTY_EXCEEDED")

        c_mcx_frz = mk_contract("CRUDEOIL", "MCX_FO|CRUDE_6000CE", 6000.0, lot_size=100, exchange="MCX_FO", freeze_qty=1)
        v_frz_mcx = rm.evaluate(
            mk_signal("CRUDEOIL", m.Lane.MCX_CRUDE, "CRUDEOIL", 150.5, 10.0, 6000.0, 5980.0, t0 + timedelta(minutes=13), contract=c_mcx_frz),
            prof,
            {},
            t0 + timedelta(minutes=13),
        )
        self.assertTrue(v_frz_mcx.approved)
        self.assertEqual(v_frz_mcx.lots, 1)

    def test_consec_loss_pause_020r_reset_and_lane_status_uses_account_capital(self) -> None:
        rm = RiskManager()
        prof = cfg.PROFILES["NSE_STOCK"]
        t0 = datetime(2026, 12, 23, 10, 0, 0, tzinfo=clock.IST)
        rm.reset_for_day(t0.date())

        for i in range(2):
            rm.record_closed_trade(mk_closed_trade(m.Lane.NSE_STOCKS, "NSE_STOCK", "RELIANCE", -2000.0, -1.0, t0 + timedelta(minutes=i)), prof)
        # Tiny scratch win (<0.20R) does NOT reset consecutive losses
        rm.record_closed_trade(mk_closed_trade(m.Lane.NSE_STOCKS, "NSE_STOCK", "RELIANCE", 100.0, 0.05, t0 + timedelta(minutes=2)), prof)
        st = rm.lane_status(m.Lane.NSE_STOCKS, prof, now=t0 + timedelta(minutes=3))
        self.assertEqual(st["consec_losses"], 2)
        self.assertAlmostEqual(st["capital_rs"], cfg.ACCOUNT_CAPITAL_RS, places=2)

        # 3rd loss pauses the lane for 30m (CONSEC_LOSS_PAUSE)
        rm.record_closed_trade(mk_closed_trade(m.Lane.NSE_STOCKS, "NSE_STOCK", "RELIANCE", -2000.0, -1.0, t0 + timedelta(minutes=4)), prof)
        v_paused = rm.evaluate(
            mk_signal("NSE_STOCK", m.Lane.NSE_STOCKS, "INFY", now=t0 + timedelta(minutes=6), lot_size=400, exchange="NSE_FO"),
            prof,
            {},
            t0 + timedelta(minutes=6),
        )
        self.assertFalse(v_paused.approved)
        self.assertEqual(v_paused.reason_code, "CONSEC_LOSS_PAUSE")

        # Qualifying win (>=0.20R) resets streak and clears lane pause
        rm.record_closed_trade(mk_closed_trade(m.Lane.NSE_STOCKS, "NSE_STOCK", "RELIANCE", 1500.0, 0.75, t0 + timedelta(minutes=10)), prof)
        st_cleared = rm.lane_status(m.Lane.NSE_STOCKS, prof, now=t0 + timedelta(minutes=11))
        self.assertEqual(st_cleared["consec_losses"], 0)
        self.assertNotIn(m.Lane.NSE_STOCKS.value, rm._lane_pause_until)


class TestExecutionEngineAndPricing(unittest.TestCase):
    def test_paper_lock_brokerage_injection_and_effective_quote_max_age(self) -> None:
        t0 = datetime(2026, 12, 22, 16, 0, 0, tzinfo=clock.IST)
        prof = cfg.PROFILES["CRUDEOIL"]
        c = mk_contract()
        q_book = mk_quote(c.instrument_key, 150.0, 149.8, 150.2, t0, bid_qty=200, ask_qty=200)
        q_nobook = mk_quote(c.instrument_key, 150.0, 0.0, 0.0, t0, bid_qty=0, ask_qty=0)

        self.assertGreaterEqual(pricing.effective_quote_max_age(q_book), 30.0)
        self.assertEqual(pricing.effective_quote_max_age(q_nobook), float(cfg.MAX_FEED_AGE_SEC))

        with tempfile.TemporaryDirectory() as td:
            # PAPER_ONLY_LOCK blocks LIVE mode
            live_eng = ExecutionEngine(reports_dir=Path(td), execution_mode="LIVE")
            with self.assertRaises(RuntimeError):
                live_eng.submit_paper_order(m.Lane.MCX_CRUDE, prof, "CRUDEOIL", c, m.OrderSide.BUY, 1, q_book, t0)

            # Injected Upstox brokerage_fn is honored verbatim
            eng_api = ExecutionEngine(reports_dir=Path(td), brokerage_fn=lambda _c, _s, _l, _p: 37.50)
            fill_api = eng_api.submit_paper_order(m.Lane.MCX_CRUDE, prof, "CRUDEOIL", c, m.OrderSide.BUY, 1, q_book, t0)
            self.assertAlmostEqual(fill_api.fill_price, 150.2, places=2)
            self.assertAlmostEqual(fill_api.charges_inr, 37.50, places=2)

            # Without brokerage_fn, statutory fallback charges exceed flat brokerage
            eng_stat = ExecutionEngine(reports_dir=Path(td))
            fill_stat = eng_stat.submit_paper_order(m.Lane.MCX_CRUDE, prof, "CRUDEOIL", c, m.OrderSide.BUY, 1, q_book, t0)
            self.assertGreater(fill_stat.charges_inr, cfg.BROKERAGE_PER_ORDER_RS)

    def test_thin_book_exit_walk_and_micro_stub_residual_skip(self) -> None:
        t0 = datetime(2026, 12, 24, 11, 33, 0, tzinfo=clock.IST)
        c = mk_contract("SUNPHARMA", "NSE_FO|SUNPHARMA_2140PE", 2140.0, lot_size=350, exchange="NSE_FO")
        thin_q = m.Quote(
            instrument_key=c.instrument_key,
            ts=t0,
            ltp=15.65,
            bid=15.65,
            ask=15.80,
            bid_depth=[m.DepthLevel(15.65, 350, 1), m.DepthLevel(15.05, 350, 1)],
            ask_depth=[m.DepthLevel(15.80, 1050, 1)],
        )
        self.assertIsNone(pricing.book_price(thin_q, c, m.OrderSide.SELL, 3, is_exit=False))
        expected_vwap = (350 * 15.65 + 700 * 15.05) / 1050
        self.assertAlmostEqual(pricing.book_price(thin_q, c, m.OrderSide.SELL, 3, is_exit=True), expected_vwap, places=4)

        with tempfile.TemporaryDirectory() as td:
            eng = ExecutionEngine(reports_dir=Path(td))
            fill = eng.submit_paper_order(m.Lane.NSE_STOCKS, cfg.PROFILES["NSE_STOCK"], "SUNPHARMA", c, m.OrderSide.SELL, 3, thin_q, t0, is_exit=True)
            self.assertEqual(fill.filled_lots, 3)
            self.assertAlmostEqual(fill.fill_price, expected_vwap, places=2)

        # Residual micro-stub bid (< 35% of top_bid) skipped on is_exit=True
        stub_q = m.Quote(
            instrument_key=c.instrument_key,
            ts=t0,
            ltp=20.0,
            bid=20.0,
            ask=20.2,
            bid_depth=[m.DepthLevel(20.00, 350, 1), m.DepthLevel(5.00, 1, 1)],
            ask_depth=[m.DepthLevel(20.20, 1050, 1)],
        )
        self.assertAlmostEqual(pricing.book_price(stub_q, c, m.OrderSide.SELL, 3, is_exit=True), 20.00, places=4)


class TestPositionManagerAndExits(unittest.TestCase):
    def test_ofi_stage2_only_guard_and_sl_reason_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pm = PositionManager(reports_dir=Path(td))
            sig = mk_signal(opt_entry=100.0, opt_risk_pts=20.0)
            pos = pm.open_position(sig, mk_fill(sig, 100.0, "O1"))
            pos.peak_bid, pos.last_live_bid, pos.active_rung, pos.current_opt_sl = 152.0, 150.0, 2, 120.0

            unwarmed = MicrostructureSnapshot(sig.contract.instrument_key, ticks_seen=2, ofi_z=-2.5, micro_skew_avg=-0.5, top3_flow_ratio=0.30, ofi_ready=False)
            pos.mfe_r = 2.60
            self.assertIsNone(exits.apply_dynamic_ofi_floor_to_pos(pos, unwarmed, 1.0, 150.0))

            warm = MicrostructureSnapshot(sig.contract.instrument_key, ticks_seen=20, ofi_z=-2.5, micro_skew_avg=-0.5, top3_flow_ratio=0.30, ofi_ready=True)
            pos.mfe_r = 1.80
            self.assertIsNone(exits.apply_dynamic_ofi_floor_to_pos(pos, warm, 1.0, 134.0))

            pos.mfe_r = 2.60
            self.assertEqual(exits.apply_dynamic_ofi_floor_to_pos(pos, warm, 1.0, 150.0), "STAGE2_OFI_LOCK")
            self.assertGreater(pos.current_opt_sl, 135.0)
            prof = cfg.PROFILES["CRUDEOIL"]
            self.assertEqual(exits.resolve_sl_exit_reason(pos, prof), "EXIT_OFI_PROFIT_LOCK")

            # Dead Stage-1 OFI shield can never return EXIT_OFI_SHIELD at active_rung=0
            pos.active_rung, pos.exit_stage, pos.current_opt_sl, pos.ofi_shield_armed = 0, "OPEN_RISK", 80.0, False
            self.assertEqual(exits.resolve_sl_exit_reason(pos, prof), "EXIT_OPT_SL")

    def test_full_v47_rung_ladder_progression_and_rung3_target(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pm = PositionManager(reports_dir=Path(td))
            t = datetime(2026, 7, 15, 18, 0, tzinfo=clock.IST)
            sig = mk_signal(opt_entry=100.0, opt_risk_pts=20.0)
            pos = pm.open_position(sig, mk_fill(sig, 100.0, "O1"))

            # R0.3 (+0.30R = 106.0) -> SL -0.30R (94.0); R0.5 disabled so +0.50R (110.0) keeps 94.0
            for bid, u_ltp, sec in ((106.0, 6015.0, 2), (106.0, 6015.0, 4), (110.0, 6025.0, 6), (110.0, 6025.0, 8)):
                pm.on_tick(pos.trade_id, bid, u_ltp, t + timedelta(seconds=sec))
            self.assertEqual((pos.exit_stage, pos.active_rung), ("RUNG_03", 0))
            self.assertAlmostEqual(pos.current_opt_sl, 94.0, places=2)

            # R1 (+0.85R=117) -> R1.5 (+1.15R=123) -> R2 (+1.50R=130) -> R2.5 (140) -> R2.75 (150)
            for bid, u_ltp, sec, exp_stage, exp_rung, min_sl in (
                (117.0, 6035.0, 12, "RUNG_1", 1, 107.0),
                (123.0, 6045.0, 16, "RUNG_15", 1, 113.0),
                (130.0, 6060.0, 20, "RUNG_2", 2, 123.0),
                (140.0, 6080.0, 24, "RUNG_25", 2, 133.0),
                (150.0, 6100.0, 28, "RUNG_275", 2, 143.0),
            ):
                pm.on_tick(pos.trade_id, bid, u_ltp, t + timedelta(seconds=sec))
                pm.on_tick(pos.trade_id, bid, u_ltp, t + timedelta(seconds=sec + 1))
                self.assertEqual((pos.exit_stage, pos.active_rung), (exp_stage, exp_rung))
                self.assertGreaterEqual(pos.current_opt_sl, min_sl)

            # 1-tick breach below R2.75 floor exits immediately
            self.assertEqual(
                pm.on_tick(pos.trade_id, pos.current_opt_sl - 0.1, 6085.0, t + timedelta(seconds=35)),
                "EXIT_RUNG275_FLOOR",
            )

            # Separate position hitting R3 target (+3.5R = 170.0) exits EXIT_RUNG3_TARGET
            sig2 = mk_signal("NATGASMINI", m.Lane.MCX_NATGAS, "NATGASMINI", 100.0, 20.0, lot_size=250)
            pos2 = pm.open_position(sig2, mk_fill(sig2, 100.0, "O2"))
            self.assertEqual(
                pm.on_tick(pos2.trade_id, 170.5, 6140.0, t + timedelta(seconds=40), executable_bid=170.0),
                "EXIT_RUNG3_TARGET",
            )

    def test_rung_math_peak_guard_micro_stub_and_bar_close_now_parity(self) -> None:
        prof = cfg.PROFILES["NATGASMINI"]
        # R3 spike never skips floor ratchet & caps active_rung at 2
        stage, new_sl, new_rung, r3_exit = exits.evaluate_classic_three_rung(
            100.0, 170.0, 170.0, 20.0, 1.0, 0.10, prof, 80.0, 0, target_bid=170.0
        )
        self.assertEqual((stage, new_rung, r3_exit), ("RUNG_3", 2, "EXIT_RUNG3_TARGET"))
        self.assertGreaterEqual(new_sl, 142.0)

        # Peak guard: cost_slip pushing floor above peak_bid prevents premature arming
        _, sl_g, rung_g, _ = exits.evaluate_classic_three_rung(
            100.0, 101.6, 101.6, 2.0, 1.0, 0.10, prof, 98.0, 0, cost_slip_pts=1.50
        )
        self.assertEqual(rung_g, 0)
        self.assertLess(sl_g, 101.6)

        # Fractional VWAP R3 floor rounding + multi-lot BE buffer scaling
        prof_2r = dc_replace(cfg.PROFILES["NSE_STOCK"], rung3_target_r=2.00)
        _, _, _, r3_frac = exits.evaluate_classic_three_rung(
            22.3833, 30.3833, 30.35, 4.00, 0.30, 0.05, prof_2r, 26.40, 2, target_bid=30.35
        )
        self.assertEqual(r3_frac, "EXIT_RUNG3_TARGET")
        buf1 = exits.compute_be_buf_pts(40.0, 40.0, 100, 0.10, 1, lots=1, book_walk_pts=0.0)
        buf3 = exits.compute_be_buf_pts(40.0, 40.0, 300, 0.10, 1, lots=3, book_walk_pts=0.40)
        self.assertGreater(buf3, buf1)

        # Micro-stub glitch filter & meaningful peak + EIA profit-lock immunity
        self.assertTrue(exits.is_micro_stub_glitch(0.05, 100.0, underlying_healthy=True))
        self.assertTrue(exits.is_micro_stub_glitch(0.05, 100.0, underlying_healthy=False, underlying_stale=True))
        self.assertFalse(exits.is_micro_stub_glitch(0.05, 100.0, underlying_healthy=False, underlying_stale=False))
        self.assertFalse(exits.is_meaningful_new_peak(120.10, 120.0, 0.10, 20.0))
        self.assertTrue(exits.is_meaningful_new_peak(121.00, 120.0, 0.10, 20.0))
        wed_eia = datetime(2026, 7, 15, 20, 0, tzinfo=clock.IST)
        self.assertTrue(clock.is_eia_flatten_window("CRUDEOIL", wed_eia, active_rung=0, profit_locked=False))
        self.assertFalse(clock.is_eia_flatten_window("CRUDEOIL", wed_eia, active_rung=0, profit_locked=True))

        # Dead-trade & IV-crush disabled by default, fire when explicitly enabled
        self.assertIsNone(exits.check_dead_trade_guard(8, 0.10, 92.0, 100.0, 20.0, prof))
        self.assertEqual(exits.check_dead_trade_guard(8, 0.10, 92.0, 100.0, 20.0, dc_replace(prof, dead_trade_max_bars=8)), "EXIT_DEAD_TRADE")
        with patch.object(cfg, "IV_CRUSH_EXIT_DROP_PCT", 8.0):
            self.assertEqual(exits.check_iv_crush_stall(3, 0.20, 40.0, 30.0, vega=1.5, opt_risk_pts=20.0), "EXIT_IV_CRUSH_STALL")

        # Fill-slippage re-anchors opt_risk_pts & syncs entry_telemetry; on_5m_bar_close accepts explicit now; micro-stub does not pollute mae_r
        with tempfile.TemporaryDirectory() as td:
            pm = PositionManager(reports_dir=Path(td))
            t0 = datetime(2026, 12, 22, 10, 0, 0, tzinfo=clock.IST)
            sig = mk_signal(opt_entry=300.0, opt_risk_pts=9.0, u_px=6000.0, u_sl=5990.0, now=t0, entry_telemetry={"opt_risk_pts": 9.0, "risk_clamp_mode": "RAW"})
            pos = pm.open_position(sig, mk_fill(sig, 400.0, "O_ANCHOR"))
            self.assertAlmostEqual(pos.opt_risk_pts, 12.0, places=2)
            self.assertAlmostEqual(float(pos.entry_telemetry["opt_risk_pts"]), 12.0, places=2)
            mae_before = pos.mae_r
            pm.on_tick(pos.trade_id, 0.05, 6005.0, t0 + timedelta(seconds=10), executable_bid=0.05)
            self.assertAlmostEqual(pos.mae_r, mae_before, places=4)
            self.assertIsNone(pm.on_5m_bar_close(pos.trade_id, 401.0, now=t0 + timedelta(minutes=5)))

            ms = exits.describe_exit_milestones(pos, cfg.PROFILES["CRUDEOIL"], be_buf_pts=1.0)
            self.assertEqual([item["key"] for item in ms["milestones"]], ["R0.3", "R1", "R1.5", "R2", "R2.5", "R2.75", "R3"])


if __name__ == "__main__":
    unittest.main()
