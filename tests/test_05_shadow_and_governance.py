"""v4.7 Shadow Strategy Lab, Shadow Evaluator, MCX Shadow Hooks & Filter Governance Suite."""

from __future__ import annotations

from dataclasses import replace as dc_replace
from datetime import datetime, timedelta
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from core import clock
from core import config as cfg
from core import models as m
from dashboard import filter_governance as fg
from execution.position_manager import PositionManager
from feed.market_data import MarketDataStore
from shadow.shadow_evaluator import ShadowEvaluator
from shadow.shadow_lab import ShadowStrategyLab, summarize_shadow_ghosts
from strategy.strategy_engine import StrategyEngine
from tests._helpers import mk_closed_trade, mk_contract, mk_fill, mk_quote, mk_signal


def _mk_trail_trade(
    exit_ts: datetime,
    *,
    entry_fill: float = 100.0,
    opt_risk_pts: float = 20.0,
    exit_fill: float = 106.0,
    exit_reason: str = "EXIT_STAGNATION",
    lots: int = 1,
    trail: list | None = None,
) -> m.ClosedTrade:
    entry_ts = exit_ts - timedelta(minutes=10)
    default_trail = [
        [(entry_ts + timedelta(seconds=10)).isoformat(), 104.0, 6008.0],
        [(entry_ts + timedelta(seconds=90)).isoformat(), 106.0, 6012.0],
    ]
    net = (exit_fill - entry_fill) * 100 * lots - 80.0
    return mk_closed_trade(
        exit_ts=exit_ts,
        entry_fill=entry_fill,
        exit_fill=exit_fill,
        opt_risk_pts=opt_risk_pts,
        exit_reason=exit_reason,
        net_pnl_inr=net,
        net_r=net / (opt_risk_pts * 100 * lots),
        lots=lots,
        tick_trail=trail if trail is not None else default_trail,
    )


class TestShadowStrategyLabAndEvaluator(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.reports_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_ghost_spawn_iv_crush_and_summary(self) -> None:
        lab = ShadowStrategyLab(reports_dir=self.reports_dir)
        now = datetime(2026, 12, 22, 16, 0, 0, tzinfo=clock.IST)
        c = mk_contract()
        q = mk_quote(c.instrument_key, 150.0, 149.5, 150.5, now, bid_qty=500, ask_qty=500, delta=0.50, iv=40.0, vega=2.5)
        sp = lab.spawn_blocked_ghost("EVAPORATING_BID", "CRUDEOIL", "CRUDEOIL", m.Side.CE, now - timedelta(minutes=5), 6000.0, 25.0, c, q, now)
        self.assertIsNotNone(sp)
        self.assertEqual((sp.entry_iv, sp.entry_vega), (40.0, 2.5))

        closed = []
        with patch.object(cfg, "IV_CRUSH_EXIT_DROP_PCT", 8.0):
            for b in range(1, 4):
                closed.extend(lab.on_5m_bar_close(c.instrument_key, 148.0, now + timedelta(minutes=5 * b), live_iv=30.0, shadow_id=sp.shadow_id))
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["exit_reason"], "EXIT_IV_CRUSH_STALL")
        self.assertEqual(summarize_shadow_ghosts(reports_dir=self.reports_dir)["GHOST:EVAPORATING_BID"]["trades"], 1)

    def test_evaluator_micro_stub_underlying_sl_5m_guard_and_quote_freshness(self) -> None:
        ev = ShadowEvaluator(reports_dir=self.reports_dir)
        t0 = datetime(2026, 12, 22, 16, 10, 0, tzinfo=clock.IST)
        ev.evaluate_closed_trade(_mk_trail_trade(t0), track_open=True)
        self.assertTrue(ev.active_contract_keys())

        # 1-tick micro-stub with stale underlying (0.0) must NOT prematurely stop out pending variants
        ev.on_tick("MCX_FO|CRUDE_6000CE", 0.05, t0 + timedelta(seconds=5), underlying_ltp=0.0)
        self.assertTrue(ev.active_contract_keys())

        # 2 ticks below underlying_sl (5960.0) triggers EXIT_UNDERLYING_SL; uses effective_quote_max_age (20s book quote is fresh)
        md = MarketDataStore()
        q_20s = mk_quote("MCX_FO|CRUDE_6000CE", 102.0, 101.5, 102.5, t0 + timedelta(seconds=10), bid_qty=50, ask_qty=50)
        md.on_tick(q_20s)
        self.assertEqual(ev.on_underlying_tick("CRUDEOIL", 5955.0, md, t0 + timedelta(seconds=25)), [])
        res2 = ev.on_underlying_tick("CRUDEOIL", 5954.0, md, t0 + timedelta(seconds=30))
        self.assertTrue(len(res2) >= 1 and all(r[2]["exit_reason"] == "EXIT_UNDERLYING_SL" for r in res2))
        self.assertAlmostEqual(float(res2[0][2]["exit_price"]), 101.5, places=2)

        # 5m dead-trade guard closes pending variants when dead_trade_max_bars is enabled
        ev2 = ShadowEvaluator(reports_dir=self.reports_dir)
        tr_dt = _mk_trail_trade(t0 + timedelta(minutes=2), exit_fill=95.0, trail=[(t0.isoformat(), 99.0, 6000.0)])
        ev2.evaluate_closed_trade(dc_replace(tr_dt, entry_ts=t0), track_open=True)
        for pv in ev2.pending_variants.values():
            pv.last_live = 92.0
        enabled_profs = {**cfg.PROFILES, "CRUDEOIL": dc_replace(cfg.PROFILES["CRUDEOIL"], dead_trade_max_bars=8)}
        with patch.dict(cfg.PROFILES, enabled_profs):
            for i in range(1, 12):
                ev2.on_5m_bar_close(t0 + timedelta(minutes=5 * i), md=None)
                if not ev2.pending_variants:
                    break
        self.assertEqual(len(ev2.pending_variants), 0)

    def test_inr_gear1_and_gear2_shadow_runner_trails(self) -> None:
        ev = ShadowEvaluator(reports_dir=self.reports_dir)
        t0 = datetime(2026, 12, 22, 16, 10, 0, tzinfo=clock.IST)

        # Peak +1.875R (< 2.0R) & +Rs 7,500: Gear 2 must NOT arm yet (requires AND)
        tr_sub2r = _mk_trail_trade(
            t0,
            lots=2,
            trail=[
                [(t0 - timedelta(minutes=9)).isoformat(), 105.0, 6010.0],
                [(t0 - timedelta(minutes=8)).isoformat(), 136.0, 6072.0],
                [(t0 - timedelta(minutes=7)).isoformat(), 136.0, 6072.0],
                [(t0 - timedelta(minutes=6)).isoformat(), 137.5, 6075.0],
                [(t0 - timedelta(minutes=5)).isoformat(), 137.5, 6075.0],
                [(t0 - timedelta(minutes=4)).isoformat(), 132.4, 6064.0],
                [(t0 - timedelta(minutes=3)).isoformat(), 132.4, 6064.0],
            ],
        )
        rec = ev.evaluate_closed_trade(tr_sub2r, track_open=False)
        self.assertEqual(rec["variants"]["V2_INR_GEAR1_TRAIL"]["exit_reason"], "EXIT_GEAR1_TRAIL_FLOOR")
        self.assertEqual(rec["variants"]["V3_INR_GEAR2_STEP500"]["exit_reason"], "EXIT_GEAR1_TRAIL_FLOOR")

        # Peak +2.05R (>= 2.0R) & +Rs 8,200 (>= Rs 5,000): Gear 2 arms and exits EXIT_GEAR2_STEP_FLOOR
        tr_2r = dc_replace(
            _mk_trail_trade(
                t0,
                lots=2,
                trail=[
                    [(t0 - timedelta(minutes=9)).isoformat(), 105.0, 6010.0],
                    [(t0 - timedelta(minutes=8)).isoformat(), 136.0, 6072.0],
                    [(t0 - timedelta(minutes=7)).isoformat(), 136.0, 6072.0],
                    [(t0 - timedelta(minutes=6)).isoformat(), 141.0, 6082.0],
                    [(t0 - timedelta(minutes=5)).isoformat(), 141.0, 6082.0],
                    [(t0 - timedelta(minutes=4)).isoformat(), 137.4, 6074.0],
                    [(t0 - timedelta(minutes=3)).isoformat(), 137.4, 6074.0],
                ],
            ),
            trade_id="T_SH_2R",
        )
        rec2 = ev.evaluate_closed_trade(tr_2r, track_open=False)
        self.assertEqual(rec2["variants"]["V3_INR_GEAR2_STEP500"]["exit_reason"], "EXIT_GEAR2_STEP_FLOOR")
        self.assertAlmostEqual(float(rec2["variants"]["V3_INR_GEAR2_STEP500"]["exit_price"]), 137.4, places=2)


class TestFilterGovernanceAndMcxShadowHooks(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.reports_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_experiment_lock_and_graduation_lifecycle(self) -> None:
        now = datetime(2026, 12, 22, 16, 0, 0, tzinfo=clock.IST)
        prev_g = {"EVAPORATING_BID": "LIVE", "SPRD_TIGHT_SHADOW": "SHADOW"}
        new_g = {"EVAPORATING_BID": "LIVE", "SPRD_TIGHT_SHADOW": "LIVE"}
        state = fg.record_filter_change_experiments(self.reports_dir, prev_g, new_g, {}, {}, checkpoint_id="cp_test", now_ist=now)
        exp_id = next(iter(state["active"].values()))["experiment_id"]

        # Second concurrent promotion must be locked
        self.assertIsNotNone(fg.check_experiment_lock(self.reports_dir, {**new_g, "OPT_BELOW_ATP": "SHADOW"}, {**new_g, "OPT_BELOW_ATP": "LIVE"}, {}, {}))
        ok, _msg, grad = fg.graduate_experiment(self.reports_dir, exp_id, now_ist=now)
        self.assertTrue(ok and grad is not None)
        gov = fg.evaluate_filter_governance(self.reports_dir, [], [], now_ist=now)
        self.assertIn("filter_audit", gov)

    def test_mcx_shadow_exits_and_entry_filter_isolation(self) -> None:
        pm = PositionManager(reports_dir=self.reports_dir)
        t0 = datetime(2026, 12, 23, 18, 0, 0, tzinfo=clock.IST)
        sig = mk_signal(opt_entry=100.0, opt_risk_pts=20.0, u_px=6000.0, u_sl=5965.0, now=t0, entry_telemetry={"opt_iv": 0.40})
        pos = pm.open_position(sig, mk_fill(sig, 100.0, "ORD_1"))
        init_sl = pos.current_opt_sl

        # Decimal IV drop + bearish OFI records shadow_exits without moving live SL
        micro1 = SimpleNamespace(iv=0.388, ofi_ready=True, ofi_z=-1.65, micro_skew_avg=-0.2, top3_flow_ratio=0.4)
        self.assertIsNone(pm.on_tick(pos.trade_id, 96.0, 5995.0, t0 + timedelta(seconds=30), opt_micro=micro1))
        self.assertEqual(pos.current_opt_sl, init_sl)
        self.assertAlmostEqual(float(pos.entry_telemetry["mcx_shadow_exits"]["SHADOW_IV_CRUSH_05PP"]["trigger_bid"]), 96.0, places=2)

        # Worse subsequent tick must NOT overwrite first-trigger snapshot
        micro2 = SimpleNamespace(iv=0.370, ofi_ready=True, ofi_z=-2.20, micro_skew_avg=-0.3, top3_flow_ratio=0.3)
        pm.on_tick(pos.trade_id, 90.0, 5990.0, t0 + timedelta(seconds=60), opt_micro=micro2)
        self.assertAlmostEqual(float(pos.entry_telemetry["mcx_shadow_exits"]["SHADOW_IV_CRUSH_05PP"]["trigger_bid"]), 96.0, places=2)

        closed = pm.close_position(
            pos.trade_id,
            m.FillEvent("ORD_2", sig.signal_id, sig.lane, sig.symbol, sig.contract, m.OrderSide.SELL, 1, 85.0, 40.0, t0 + timedelta(minutes=5), is_exit=True, exit_reason="EXIT_OPT_SL"),
        )
        self.assertGreater(float(closed.entry_telemetry["mcx_shadow_exits"]["SHADOW_IV_CRUSH_05PP"]["alpha_inr"]), 0.0)
        rows = [json.loads(ln) for ln in (self.reports_dir / "shadow_exits.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(rows), 1)

        # NSE position never records mcx_shadow_exits; MCX shadow entry filters are SHADOW on MCX and OFF on NSE
        nse_sig = mk_signal("NSE_STOCK", m.Lane.NSE_STOCKS, "RELIANCE", 50.0, 10.0, 2500.0, 2480.0, t0, lot_size=250, exchange="NSE_FO", entry_telemetry={"opt_iv": 40.0})
        nse_pos = pm.open_position(nse_sig, mk_fill(nse_sig, 50.0, "ORD_N1"))
        pm.on_tick(nse_pos.trade_id, 48.0, 2498.0, t0 + timedelta(seconds=20), opt_micro=micro2)
        self.assertNotIn("mcx_shadow_exits", nse_pos.entry_telemetry)

        for fname in ("MCX_BOOK_FLOW_DEAD_BAND", "MCX_OI_QUADRANT_HOSTILE"):
            crude_tags, nse_tags = [], []
            self.assertFalse(StrategyEngine._apply_filter(fname, "CRUDEOIL", True, crude_tags))
            self.assertIn(fname, crude_tags)
            self.assertFalse(StrategyEngine._apply_filter(fname, "NSE_STOCK", True, nse_tags))
            self.assertNotIn(fname, nse_tags)


if __name__ == "__main__":
    unittest.main()
