"""v4.7 Risk Manager, Execution Engine, Pricing, Position Manager & Exits Suite."""

from __future__ import annotations

from dataclasses import replace as dc_replace
from datetime import date, datetime, timedelta
import json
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
from feed.instrument_resolver import InstrumentResolver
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
    def test_sl_reason_resolution_and_no_rung_fabrication(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pm = PositionManager(reports_dir=Path(td))
            sig = mk_signal(opt_entry=100.0, opt_risk_pts=20.0)
            pos = pm.open_position(sig, mk_fill(sig, 100.0, "O1"))
            prof = cfg.PROFILES["CRUDEOIL"]

            # Active_rung=0 with OPEN_RISK never fabricates R0.5 even if cur_sl >= entry_fill
            pos.active_rung, pos.exit_stage, pos.current_opt_sl = 0, "OPEN_RISK", 100.5
            self.assertEqual(exits.resolve_sl_exit_reason(pos, prof), "EXIT_OPT_SL")
            stage0, _, _, _ = exits.evaluate_classic_three_rung(
                100.0, 102.0, 102.0, 20.0, 1.0, 0.10, prof, 100.5, 0
            )
            self.assertEqual(stage0, "OPEN_RISK")

            pos.exit_stage = "RUNG_03"
            self.assertEqual(exits.resolve_sl_exit_reason(pos, prof), "EXIT_RUNG03_FLOOR")
            pos.active_rung, pos.exit_stage = 1, "RUNG_1"
            self.assertEqual(exits.resolve_sl_exit_reason(pos, prof), "EXIT_RUNG1_FLOOR")
            pos.active_rung, pos.exit_stage = 2, "RUNG_2"
            self.assertEqual(exits.resolve_sl_exit_reason(pos, prof), "EXIT_RUNG2_FLOOR")

    def test_full_v47_rung_ladder_progression_and_rung3_target(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pm = PositionManager(reports_dir=Path(td))
            t = datetime(2026, 7, 15, 18, 0, tzinfo=clock.IST)
            sig = mk_signal(opt_entry=100.0, opt_risk_pts=20.0)
            pos = pm.open_position(sig, mk_fill(sig, 100.0, "O1"))

            # R0.3 (+0.30R = 106.0) -> SL -0.30R (94.0); +0.50R (110.0) keeps R0.3 (94.0)
            for bid, u_ltp, sec in ((106.0, 6015.0, 2), (106.0, 6015.0, 4), (110.0, 6025.0, 6), (110.0, 6025.0, 8)):
                pm.on_tick(pos.trade_id, bid, u_ltp, t + timedelta(seconds=sec))
            self.assertEqual((pos.exit_stage, pos.active_rung), ("RUNG_03", 0))
            self.assertAlmostEqual(pos.current_opt_sl, 94.0, places=2)

            # 4-stage monotonic ladder: R1 (+0.85R=117 -> 107.0) -> R2 (+1.50R=130 -> 123.0 trail) -> Gear-1 trail at 150.0 (143.0)
            for bid, u_ltp, sec, exp_stage, exp_rung, exp_sl in (
                (117.0, 6035.0, 12, "RUNG_1", 1, 107.0),
                (123.0, 6045.0, 16, "RUNG_1", 1, 107.0),
                (130.0, 6060.0, 20, "RUNG_2", 2, 123.0),
                (150.0, 6100.0, 28, "RUNG_2", 2, 143.0),
            ):
                pm.on_tick(pos.trade_id, bid, u_ltp, t + timedelta(seconds=sec))
                pm.on_tick(pos.trade_id, bid, u_ltp, t + timedelta(seconds=sec + 1))
                self.assertEqual((pos.exit_stage, pos.active_rung), (exp_stage, exp_rung))
                self.assertAlmostEqual(pos.current_opt_sl, exp_sl, places=2)

            # 1-tick breach below R2 Gear-1 trail floor exits immediately as EXIT_RUNG2_FLOOR
            self.assertEqual(
                pm.on_tick(pos.trade_id, pos.current_opt_sl - 0.1, 6085.0, t + timedelta(seconds=35)),
                "EXIT_RUNG2_FLOOR",
            )

            # close_position must NOT inflate confirmed 2-tick mfe_r from an unconfirmed 1-tick exit fill
            confirmed_mfe = pos.mfe_r
            closed1 = pm.close_position(
                pos.trade_id,
                m.FillEvent("O1_X", sig.signal_id, sig.lane, sig.symbol, sig.contract, m.OrderSide.SELL, 1, 180.0, 40.0, t + timedelta(seconds=36), is_exit=True, exit_reason="EXIT_RUNG2_FLOOR"),
            )
            self.assertAlmostEqual(closed1.mfe_r, confirmed_mfe, places=4)

            # Separate position hitting R3 target (+3.5R = 170.0) exits EXIT_RUNG3_TARGET with active_rung == 3
            sig2 = mk_signal("NATGASMINI", m.Lane.MCX_NATGAS, "NATGASMINI", 100.0, 20.0, lot_size=250)
            pos2 = pm.open_position(sig2, mk_fill(sig2, 100.0, "O2"))
            self.assertEqual(
                pm.on_tick(pos2.trade_id, 170.5, 6140.0, t + timedelta(seconds=40), executable_bid=170.0),
                "EXIT_RUNG3_TARGET",
            )
            self.assertEqual((pos2.exit_stage, pos2.active_rung), ("RUNG_3", 3))

    def test_rung_math_peak_guard_micro_stub_and_bar_close_now_parity(self) -> None:
        prof = cfg.PROFILES["NATGASMINI"]
        # R3 spike ratchets R2 floor AND sets active_rung == 3
        stage, new_sl, new_rung, r3_exit = exits.evaluate_classic_three_rung(
            100.0, 170.0, 170.0, 20.0, 1.0, 0.10, prof, 80.0, 0, target_bid=170.0
        )
        self.assertEqual((stage, new_rung, r3_exit), ("RUNG_3", 3, "EXIT_RUNG3_TARGET"))
        self.assertGreaterEqual(new_sl, 120.0)

        # Peak guard: be_buf_pts pushing floor above peak_bid prevents premature arming
        _, sl_g, rung_g, _ = exits.evaluate_classic_three_rung(
            100.0, 101.6, 101.6, 2.0, 1.8, 0.10, prof, 98.0, 0
        )
        self.assertEqual(rung_g, 0)
        self.assertLess(sl_g, 101.6)

        # Fractional VWAP R3 floor rounding + exact BE buffer (book_walk reflected without extra_lot_ticks inflation)
        prof_2r = dc_replace(cfg.PROFILES["NSE_STOCK"], rung3_target_r=2.00)
        _, _, _, r3_frac = exits.evaluate_classic_three_rung(
            22.3833, 30.3833, 30.35, 4.00, 0.30, 0.05, prof_2r, 26.40, 2, target_bid=30.35
        )
        self.assertEqual(r3_frac, "EXIT_RUNG3_TARGET")
        buf_1lot = exits.compute_be_buf_pts(40.0, 40.0, 100, 0.10, 1, lots=1, book_walk_pts=0.0)
        buf_3lot_same_units = exits.compute_be_buf_pts(40.0, 40.0, 100, 0.10, 1, lots=3, book_walk_pts=0.0)
        buf_with_walk = exits.compute_be_buf_pts(40.0, 40.0, 100, 0.10, 1, lots=3, book_walk_pts=0.40)
        self.assertAlmostEqual(buf_1lot, buf_3lot_same_units, places=4)
        self.assertAlmostEqual(buf_with_walk - buf_1lot, 0.40, places=4)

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
            self.assertEqual([item["key"] for item in ms["milestones"]], ["R0.3", "R1", "R2", "R3"])

    def test_phase4_dec2026_realism_clocks_bod_and_risk_guards(self) -> None:
        # 1. Exchange-specific market clocks (NSE CAS 2.0 09:15-15:45, MCX DST 23:30/23:55, holidays)
        nse_open = datetime(2026, 12, 22, 15, 45, 0, tzinfo=clock.IST)
        nse_closed = datetime(2026, 12, 22, 16, 0, 0, tzinfo=clock.IST)
        mcx_summer_open = datetime(2026, 7, 15, 23, 30, 0, tzinfo=clock.IST)
        mcx_summer_closed = datetime(2026, 7, 15, 23, 40, 0, tzinfo=clock.IST)
        mcx_winter_open = datetime(2026, 12, 22, 23, 50, 0, tzinfo=clock.IST)
        self.assertTrue(clock.is_exchange_market_open("NSE_FO", nse_open))
        self.assertFalse(clock.is_exchange_market_open("NSE_FO", nse_closed))
        self.assertFalse(clock.is_exchange_market_open("NSE_FO", nse_open, is_holiday=True))
        self.assertTrue(clock.is_exchange_market_open("MCX_FO", mcx_summer_open))
        self.assertFalse(clock.is_exchange_market_open("MCX_FO", mcx_summer_closed))
        self.assertTrue(clock.is_exchange_market_open("MCX_FO", mcx_winter_open))

        # 2. Entry quotes enforce strict 10s staleness; exits keep 30s; order ledger logs slippage telemetry
        t_now = datetime(2026, 12, 22, 16, 0, 0, tzinfo=clock.IST)
        c = mk_contract()
        q_15s = mk_quote(c.instrument_key, 150.0, 149.8, 150.2, t_now - timedelta(seconds=15), bid_qty=200, ask_qty=200)
        self.assertEqual(pricing.effective_quote_max_age(q_15s, is_exit=False), float(cfg.MAX_FEED_AGE_SEC))
        self.assertGreaterEqual(pricing.effective_quote_max_age(q_15s, is_exit=True), 30.0)
        with tempfile.TemporaryDirectory() as td:
            eng = ExecutionEngine(reports_dir=Path(td))
            prof = cfg.PROFILES["CRUDEOIL"]
            f_entry = eng.submit_paper_order(m.Lane.MCX_CRUDE, prof, "CRUDEOIL", c, m.OrderSide.BUY, 1, q_15s, t_now, is_exit=False)
            self.assertEqual(f_entry.filled_lots, 0)
            f_exit = eng.submit_paper_order(m.Lane.MCX_CRUDE, prof, "CRUDEOIL", c, m.OrderSide.SELL, 1, q_15s, t_now, is_exit=True)
            self.assertEqual(f_exit.filled_lots, 1)
            order_lines = (Path(td) / f"orders_{t_now.date().isoformat()}.jsonl").read_text(encoding="utf-8").splitlines()
            last_rec = json.loads(order_lines[-1])
            for k in ("top_of_book_px", "book_vwap_px", "slippage_pts", "slippage_inr"):
                self.assertIn(k, last_rec)

        # 3. RiskManager fail-closed contract checks & holiday lane_status
        rm = RiskManager()
        prof_c = cfg.PROFILES["CRUDEOIL"]
        bad_lot_c = dc_replace(c, lot_size=0)
        v_bad_lot = rm.evaluate(mk_signal(contract=bad_lot_c, now=t_now), prof_c, {}, t_now)
        self.assertFalse(v_bad_lot.approved)
        self.assertEqual(v_bad_lot.reason_code, "INVALID_CONTRACT_SPEC")
        expired_c = dc_replace(c, expiry=t_now.date() - timedelta(days=1))
        v_exp = rm.evaluate(mk_signal(contract=expired_c, now=t_now), prof_c, {}, t_now)
        self.assertFalse(v_exp.approved)
        self.assertEqual(v_exp.reason_code, "EXPIRED_CONTRACT")
        st_hol = rm.lane_status(m.Lane.MCX_CRUDE, prof_c, now=t_now, is_holiday=True)
        self.assertTrue(st_hol["market_closed"])
        self.assertFalse(st_hol["in_entry_window"])

        # 4. InstrumentResolver BOD staleness telemetry
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            old_day = (clock.today_ist() - timedelta(days=6)).isoformat()
            (cdir / f"bod_complete_{old_day}.json.gz").write_bytes(b"")
            res = InstrumentResolver(cache_dir=cdir)
            cs_old = res.cache_status()
            self.assertTrue(cs_old["bod_stale"])
            self.assertGreaterEqual(cs_old["bod_age_days"], 6)
            fresh_day = clock.today_ist().isoformat()
            (cdir / f"bod_complete_{fresh_day}.json.gz").write_bytes(b"")
            cs_fresh = res.cache_status()
            self.assertFalse(cs_fresh["bod_stale"])
            self.assertEqual(cs_fresh["bod_age_days"], 0)


if __name__ == "__main__":
    unittest.main()
