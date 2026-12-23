"""v4.4 Shadow Strategy Lab, Shadow Evaluator & Filter Governance Suite."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
import tempfile
import unittest

from core import clock
from core import models as m
from dashboard import filter_governance as fg
from feed.market_data import MarketDataStore
from shadow.shadow_evaluator import ShadowEvaluator
from shadow.shadow_lab import ShadowStrategyLab, summarize_shadow_ghosts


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


def _mk_closed_trade_with_trail(
    exit_ts: datetime,
    *,
    entry_fill: float = 100.0,
    opt_risk_pts: float = 20.0,
    exit_fill: float = 106.0,
    exit_reason: str = "EXIT_STAGNATION",
) -> m.ClosedTrade:
    entry_ts = exit_ts - timedelta(minutes=10)
    trail = [
        [int((entry_ts + timedelta(seconds=10)).timestamp()), 104.0, 6008.0],
        [int((entry_ts + timedelta(seconds=90)).timestamp()), 106.0, 6012.0],
    ]
    return m.ClosedTrade(
        trade_id=f"TR_{int(exit_ts.timestamp())}",
        lane=m.Lane.MCX_CRUDE,
        profile_key="CRUDEOIL",
        symbol="CRUDEOIL",
        contract_key="MCX_FO|CRUDE_6000CE",
        trading_symbol="CRUDEOIL_6000CE",
        side=m.Side.CE,
        lot_size=100,
        lots=1,
        entry_ts=entry_ts,
        exit_ts=exit_ts,
        entry_fill=entry_fill,
        exit_fill=exit_fill,
        initial_opt_risk_pts=opt_risk_pts,
        exit_reason=exit_reason,
        gross_pnl_inr=(exit_fill - entry_fill) * 100,
        charges_inr=80.0,
        net_pnl_inr=(exit_fill - entry_fill) * 100 - 80.0,
        net_r=((exit_fill - entry_fill) * 100 - 80.0) / (opt_risk_pts * 100),
        mfe_r=0.30,
        mae_r=0.05,
        bars_held=2,
        active_rung_reached=0,
        exit_stage="OPEN_RISK",
        setup_reason="DONCHIAN_5M",
        tick_trail=trail,
        tick_size=0.10,
        underlying_sl=5960.0,
        underlying_entry=6000.0,
    )


class TestShadowStrategyLab(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.reports_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_spawn_ghost_floor_cap_sync_and_iv_crush_wiring(self) -> None:
        lab = ShadowStrategyLab(reports_dir=self.reports_dir)
        now = datetime(2026, 12, 22, 16, 0, 0, tzinfo=clock.IST)
        c = _mk_contract()
        q = m.Quote(
            instrument_key=c.instrument_key,
            ts=now,
            ltp=150.0,
            bid=149.5,
            ask=150.5,
            bid_depth=[m.DepthLevel(149.5, 500, 2)],
            ask_depth=[m.DepthLevel(150.5, 500, 2)],
            delta=0.50,
            iv=40.0,
            vega=2.5,
        )
        sp = lab.spawn_blocked_ghost(
            "EVAPORATING_BID",
            "CRUDEOIL",
            "CRUDEOIL",
            m.Side.CE,
            now - timedelta(minutes=5),
            6000.0,
            25.0,
            c,
            q,
            now,
        )
        self.assertIsNotNone(sp)
        self.assertEqual(sp.entry_iv, 40.0)
        self.assertEqual(sp.entry_vega, 2.5)
        self.assertLess(sp.underlying_sl, 6000.0)
        self.assertGreater(sp.opt_risk_pts, 0.0)

        from unittest.mock import patch
        from core import config as cfg
        closed = []
        with patch.object(cfg, "IV_CRUSH_EXIT_DROP_PCT", 8.0):
            for b in range(1, 4):
                res = lab.on_5m_bar_close(
                    c.instrument_key,
                    148.0,
                    now + timedelta(minutes=5 * b),
                    live_iv=30.0,
                    shadow_id=sp.shadow_id,
                )
                closed.extend(res)
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["exit_reason"], "EXIT_IV_CRUSH_STALL")

        summary = summarize_shadow_ghosts(reports_dir=self.reports_dir)
        self.assertIn("GHOST:EVAPORATING_BID", summary)
        self.assertEqual(summary["GHOST:EVAPORATING_BID"]["trades"], 1)


class TestShadowEvaluator(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.reports_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_four_variant_replay_and_stale_underlying_micro_stub_parity(self) -> None:
        """Bug #3 regression: ShadowEvaluator pending variants must ignore 1-tick micro-stub when underlying_ltp <= 0."""
        ev = ShadowEvaluator(reports_dir=self.reports_dir)
        t0 = datetime(2026, 12, 22, 16, 10, 0, tzinfo=clock.IST)
        tr = _mk_closed_trade_with_trail(t0)
        ev.evaluate_closed_trade(tr, track_open=True)
        self.assertTrue(len(ev.active_contract_keys()) >= 1)

        # 1-tick micro-stub with stale underlying (0.0) must NOT prematurely stop out pending variants
        ev.on_tick("MCX_FO|CRUDE_6000CE", 0.05, t0 + timedelta(seconds=5), underlying_ltp=0.0)
        self.assertTrue(
            len(ev.active_contract_keys()) >= 1,
            "Pending variants were falsely stopped out by 1-tick micro-stub with stale underlying",
        )

        # Clean target/EOD flatten
        md = MarketDataStore()
        ev.flatten_all("EXIT_EOD_FLATTEN", md, t0 + timedelta(hours=2), force_mark=True)
        self.assertEqual(len(ev.active_contract_keys()), 0)

    def test_inr_gear1_and_gear2_shadow_runner_trails(self) -> None:
        """Verifies V2_INR_GEAR1_TRAIL (min 0.35R / Rs 1,000) and V3_INR_GEAR2_STEP500 (Rs 500 step >= Rs 5,000)."""
        ev = ShadowEvaluator(reports_dir=self.reports_dir)
        t0 = datetime(2026, 12, 22, 16, 10, 0, tzinfo=clock.IST)
        # 2 lots of CRUDEOIL (200 units), entry=100.0, 1R=20.0 pts (Rs 4,000)
        # Peak rises to 137.5 (+1.875R >= rung2_arm_r 1.80, +Rs 7,500 gross) then pulls back to 134.4 (2 ticks) then 132.4 (2 ticks)
        tr = _mk_closed_trade_with_trail(t0, entry_fill=100.0, opt_risk_pts=20.0, exit_fill=106.0)
        tr = m.ClosedTrade(
            **{
                **tr.__dict__,
                "lots": 2,
                "tick_trail": [
                    [(t0 - timedelta(minutes=9)).isoformat(), 105.0, 6010.0],
                    [(t0 - timedelta(minutes=8)).isoformat(), 136.0, 6072.0],
                    [(t0 - timedelta(minutes=7)).isoformat(), 136.0, 6072.0],
                    [(t0 - timedelta(minutes=6)).isoformat(), 137.5, 6075.0],
                    [(t0 - timedelta(minutes=5)).isoformat(), 137.5, 6075.0],
                    [(t0 - timedelta(minutes=4, seconds=30)).isoformat(), 134.4, 6068.0],
                    [(t0 - timedelta(minutes=4)).isoformat(), 134.4, 6068.0],
                    [(t0 - timedelta(minutes=3, seconds=30)).isoformat(), 132.4, 6064.0],
                    [(t0 - timedelta(minutes=3)).isoformat(), 132.4, 6064.0],
                ],
            }
        )
        rec = ev.evaluate_closed_trade(tr, track_open=False)
        v2 = rec["variants"]["V2_INR_GEAR1_TRAIL"]
        v3 = rec["variants"]["V3_INR_GEAR2_STEP500"]
        # At peak 137.5 (+Rs 7,500 on 200 units):
        # Gear 1: trail = min(0.35*20=7.0, 1000/200=5.0) = 5.0 -> SL = 132.5 -> exits after 2 ticks at 132.4
        self.assertEqual(v2["exit_reason"], "EXIT_GEAR1_TRAIL_FLOOR")
        self.assertAlmostEqual(float(v2["exit_price"]), 132.4, places=2)
        # Gear 2: peak gain = Rs 7,500 -> step floor = Rs 7,000 (135.0), min_trail = max(2.5, 3.0) = 3.0 -> SL = 134.5 -> exits after 2 ticks at 134.4
        self.assertEqual(v3["exit_reason"], "EXIT_GEAR2_STEP_FLOOR")
        self.assertAlmostEqual(float(v3["exit_price"]), 134.4, places=2)


class TestFilterGovernance(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.reports_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_experiment_lock_and_graduation_lifecycle(self) -> None:
        now = datetime(2026, 12, 22, 16, 0, 0, tzinfo=clock.IST)
        prev_g = {"EVAPORATING_BID": "LIVE", "SPRD_TIGHT_SHADOW": "SHADOW"}
        new_g = {"EVAPORATING_BID": "LIVE", "SPRD_TIGHT_SHADOW": "LIVE"}
        state = fg.record_filter_change_experiments(
            self.reports_dir, prev_g, new_g, {}, {}, checkpoint_id="cp_test", now_ist=now
        )
        active = state.get("active") or {}
        self.assertEqual(len(active), 1)
        exp_id = next(iter(active.values()))["experiment_id"]

        # Promoting a second concurrent filter to LIVE while one is ACTIVE must be locked
        lock_err = fg.check_experiment_lock(
            self.reports_dir,
            {**new_g, "OPT_BELOW_ATP": "SHADOW"},
            {**new_g, "OPT_BELOW_ATP": "LIVE"},
            {},
            {},
        )
        self.assertIsNotNone(lock_err)

        ok, _msg, grad = fg.graduate_experiment(self.reports_dir, exp_id, now_ist=now)
        self.assertTrue(ok)
        self.assertIsNotNone(grad)

        gov = fg.evaluate_filter_governance(self.reports_dir, [], [], now_ist=now)
        self.assertIn("filter_audit", gov)
        self.assertIn("experiments", gov)

    def test_shadow_evaluator_underlying_tick_and_r05_lock_parity(self) -> None:
        t = datetime(2026, 7, 15, 18, 0, tzinfo=clock.IST)
        se = ShadowEvaluator(reports_dir=self.reports_dir)
        trade_open = m.ClosedTrade(
            trade_id="TRD_U_OPEN",
            lane=m.Lane.MCX_CRUDE,
            profile_key="CRUDEOIL",
            symbol="CRUDEOIL",
            contract_key="MCX_FO|99901",
            trading_symbol="CRUDEOIL26JUL6000CE",
            side=m.Side.CE,
            lot_size=100,
            lots=1,
            entry_ts=t,
            exit_ts=t + timedelta(seconds=10),
            entry_fill=100.0,
            exit_fill=98.0,
            initial_opt_risk_pts=20.0,
            exit_reason="EXIT_DEAD_TRADE",
            gross_pnl_inr=-200.0,
            charges_inr=80.0,
            net_pnl_inr=-280.0,
            net_r=-0.14,
            mfe_r=0.0,
            mae_r=-0.10,
            bars_held=1,
            active_rung_reached=0,
            exit_stage="OPEN_RISK",
            setup_reason="DONCHIAN_5M",
            tick_trail=((t.isoformat(), 100.0, 6000.0), ((t + timedelta(seconds=5)).isoformat(), 99.0, 5995.0)),
            tick_size=0.10,
            underlying_sl=5950.0,
            underlying_entry=6000.0,
        )
        se.evaluate_closed_trade(trade_open, track_open=True)
        self.assertTrue(any(k[0] == "TRD_U_OPEN" for k in se.pending_variants))

        # 2 ticks at underlying <= 5950.0 triggers EXIT_UNDERLYING_SL on pending variants
        res1 = se.on_underlying_tick("CRUDEOIL", 5948.0, None, t + timedelta(seconds=15))
        self.assertEqual(res1, [])
        res2 = se.on_underlying_tick("CRUDEOIL", 5947.0, None, t + timedelta(seconds=20))
        self.assertTrue(len(res2) >= 1)
        self.assertTrue(all(r[2]["exit_reason"] == "EXIT_UNDERLYING_SL" for r in res2))


class TestMcxShadowHooks(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.reports_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_pillar1_mcx_shadow_exits_iv_crush_and_ofi_no_live_impact(self) -> None:
        import json
        from types import SimpleNamespace
        from execution.position_manager import PositionManager

        pm = PositionManager(reports_dir=self.reports_dir)
        t0 = datetime(2026, 12, 23, 18, 0, 0, tzinfo=clock.IST)
        c = _mk_contract("CRUDEOIL", "MCX_FO|CRUDE_6000CE", lot_size=100, exchange="MCX_FO")
        sig = m.Signal(
            signal_id="SIG_MCX_1",
            lane=m.Lane.MCX_CRUDE,
            profile_key="CRUDEOIL",
            symbol="CRUDEOIL",
            side=m.Side.CE,
            bar_ts=t0,
            underlying_price=6000.0,
            atr_value=25.0,
            setup_reason="DONCHIAN_5M",
            contract=c,
            signal_ask=100.0,
            delta_used=0.50,
            opt_risk_pts=20.0,
            underlying_sl=5965.0,
            entry_telemetry={"opt_iv": 0.40},
        )
        entry_fill = m.FillEvent(
            order_id="ORD_1",
            client_tag=sig.signal_id,
            lane=sig.lane,
            symbol=sig.symbol,
            contract=c,
            order_side=m.OrderSide.BUY,
            filled_lots=1,
            fill_price=100.0,
            charges_inr=40.0,
            fill_ts=t0,
        )
        pos = pm.open_position(sig, entry_fill)
        init_sl = pos.current_opt_sl

        # Decimal IV drop: 0.40 -> 0.388 (-1.2pp, -3.0%) + bearish OFI (-1.65) while mfe_r < 0.50
        micro1 = SimpleNamespace(iv=0.388, ofi_ready=True, ofi_z=-1.65, micro_skew_avg=-0.2, top3_flow_ratio=0.4)
        exit_res = pm.on_tick(
            pos.trade_id,
            96.0,
            5995.0,
            t0 + timedelta(seconds=30),
            opt_micro=micro1,
        )
        self.assertIsNone(exit_res)
        self.assertEqual(pos.current_opt_sl, init_sl)
        sh_exits = pos.entry_telemetry.get("mcx_shadow_exits") or {}
        for expected_rule in (
            "SHADOW_IV_CRUSH_05PP",
            "SHADOW_IV_CRUSH_10PP",
            "SHADOW_IV_CRUSH_2PCT",
            "SHADOW_IV_CRUSH_3PCT",
            "SHADOW_FLOW_OFI_EXHAUST",
        ):
            self.assertIn(expected_rule, sh_exits)
            self.assertAlmostEqual(float(sh_exits[expected_rule]["trigger_bid"]), 96.0, places=2)

        # Subsequent tick at worse bid must NOT overwrite first-trigger snapshot
        micro2 = SimpleNamespace(iv=0.370, ofi_ready=True, ofi_z=-2.20, micro_skew_avg=-0.3, top3_flow_ratio=0.3)
        pm.on_tick(pos.trade_id, 90.0, 5990.0, t0 + timedelta(seconds=60), opt_micro=micro2)
        self.assertAlmostEqual(
            float(pos.entry_telemetry["mcx_shadow_exits"]["SHADOW_IV_CRUSH_05PP"]["trigger_bid"]),
            96.0,
            places=2,
        )

        # Close position at 85.0 -> shadow_exits.jsonl written with positive alpha_inr
        exit_fill = m.FillEvent(
            order_id="ORD_2",
            client_tag=sig.signal_id,
            lane=sig.lane,
            symbol=sig.symbol,
            contract=c,
            order_side=m.OrderSide.SELL,
            filled_lots=1,
            fill_price=85.0,
            charges_inr=40.0,
            fill_ts=t0 + timedelta(minutes=5),
            is_exit=True,
            exit_reason="EXIT_OPT_SL",
        )
        closed = pm.close_position(pos.trade_id, exit_fill)
        self.assertGreater(
            float(closed.entry_telemetry["mcx_shadow_exits"]["SHADOW_IV_CRUSH_05PP"]["alpha_inr"]),
            0.0,
        )
        sh_file = self.reports_dir / "shadow_exits.jsonl"
        self.assertTrue(sh_file.is_file())
        rows = [json.loads(line) for line in sh_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["trade_id"], pos.trade_id)
        self.assertGreater(float(rows[0]["rules"]["SHADOW_FLOW_OFI_EXHAUST"]["alpha_inr"]), 0.0)

    def test_pillar1_mcx_shadow_exits_ignored_on_nse_and_above_mfe(self) -> None:
        from types import SimpleNamespace
        from execution.position_manager import PositionManager

        pm = PositionManager(reports_dir=self.reports_dir)
        t0 = datetime(2026, 12, 23, 11, 0, 0, tzinfo=clock.IST)

        # 1) NSE_STOCK must never record mcx_shadow_exits
        nse_c = _mk_contract("RELIANCE", "NSE_FO|REL_2500CE", lot_size=250, exchange="NSE_FO")
        nse_sig = m.Signal(
            signal_id="SIG_NSE_1",
            lane=m.Lane.NSE_STOCKS,
            profile_key="NSE_STOCK",
            symbol="RELIANCE",
            side=m.Side.CE,
            bar_ts=t0,
            underlying_price=2500.0,
            atr_value=15.0,
            setup_reason="PDHL_5M",
            contract=nse_c,
            signal_ask=50.0,
            delta_used=0.50,
            opt_risk_pts=10.0,
            underlying_sl=2480.0,
            entry_telemetry={"opt_iv": 40.0},
        )
        nse_pos = pm.open_position(
            nse_sig,
            m.FillEvent("ORD_N1", nse_sig.signal_id, nse_sig.lane, nse_sig.symbol, nse_c, m.OrderSide.BUY, 1, 50.0, 40.0, t0),
        )
        micro = SimpleNamespace(iv=35.0, ofi_ready=True, ofi_z=-2.10, micro_skew_avg=-0.2, top3_flow_ratio=0.4)
        pm.on_tick(nse_pos.trade_id, 48.0, 2498.0, t0 + timedelta(seconds=20), opt_micro=micro)
        self.assertNotIn("mcx_shadow_exits", nse_pos.entry_telemetry)

        # 2) NATGASMINI with mfe_r >= 0.50 must not record mcx_shadow_exits; percent-scale IV when mfe_r < 0.50 works
        ng_c = _mk_contract("NATGASMINI", "MCX_FO|NG_250CE", lot_size=250, exchange="MCX_FO")
        ng_sig = m.Signal(
            signal_id="SIG_NG_1",
            lane=m.Lane.MCX_NATGAS,
            profile_key="NATGASMINI",
            symbol="NATGASMINI",
            side=m.Side.CE,
            bar_ts=t0,
            underlying_price=250.0,
            atr_value=5.0,
            setup_reason="DONCHIAN_5M",
            contract=ng_c,
            signal_ask=20.0,
            delta_used=0.50,
            opt_risk_pts=4.0,
            underlying_sl=242.0,
            entry_telemetry={"opt_iv": 50.0},
        )
        ng_pos = pm.open_position(
            ng_sig,
            m.FillEvent("ORD_NG1", ng_sig.signal_id, ng_sig.lane, ng_sig.symbol, ng_c, m.OrderSide.BUY, 1, 20.0, 40.0, t0),
        )
        ng_pos.mfe_r = 0.55
        pm.on_tick(ng_pos.trade_id, 21.0, 251.0, t0 + timedelta(seconds=20), opt_micro=micro)
        self.assertNotIn("mcx_shadow_exits", ng_pos.entry_telemetry)

    def test_pillar2_mcx_shadow_entry_filters_and_nse_isolation(self) -> None:
        from core import config as cfg
        from strategy.strategy_engine import StrategyEngine

        for fname in ("MCX_BOOK_FLOW_DEAD_BAND", "MCX_OI_QUADRANT_HOSTILE"):
            self.assertEqual(cfg.filter_action(fname, "CRUDEOIL"), "SHADOW")
            self.assertEqual(cfg.filter_action(fname, "NATGASMINI"), "SHADOW")
            self.assertEqual(cfg.filter_action(fname, "NSE_STOCK"), "OFF")

            crude_tags: list[str] = []
            self.assertFalse(StrategyEngine._apply_filter(fname, "CRUDEOIL", True, crude_tags))
            self.assertIn(fname, crude_tags)

            nse_tags: list[str] = []
            self.assertFalse(StrategyEngine._apply_filter(fname, "NSE_STOCK", True, nse_tags))
            self.assertNotIn(fname, nse_tags)


if __name__ == "__main__":
    unittest.main()
