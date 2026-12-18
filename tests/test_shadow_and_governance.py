"""Domain tests: Shadow Evaluator, Shadow Lab, Pillar B/C parity, filter governance & experiments."""

from __future__ import annotations

import ast
from datetime import date, datetime, timedelta
import json
from pathlib import Path
import tempfile
import threading
import unittest

from core import clock
from core import config as cfg
from core import models as m
from dashboard.filter_governance import (
    check_experiment_lock,
    effective_filter_mode,
    evaluate_filter_governance,
    graduate_experiment,
    load_experiments,
    record_filter_change_experiments,
)
from dashboard.paper_dashboard import _render_updated_params_source
from shadow.shadow_evaluator import ShadowEvaluator
from shadow.shadow_lab import ShadowStrategyLab

ROOT = Path(__file__).resolve().parent.parent
IST = clock.IST



def _make_trade(
    idx: int,
    *,
    lane: str = "NSE_STOCKS",
    pnl: float = -300.0,
    r_mult: float = -0.35,
    tags: List[str] | None = None,
    day_offset: int = 0,
    version: str = "v4.0",
    strategy: str = "SUPERTREND_5M",
    entry_path: str = "BAR_CLOSE",
) -> Dict[str, Any]:
    dt = datetime(2026, 12, 10, 10, 0, tzinfo=IST) + timedelta(
        days=day_offset, minutes=idx * 5
    )
    return {
        "trade_id": f"T{idx}",
        "lane": lane,
        "symbol": "RELIANCE"
        if lane == "NSE_STOCKS"
        else ("CRUDEOIL" if lane == "MCX_CRUDE" else "NATGASMINI"),
        "strategy_version": version,
        "setup_reason": strategy,
        "entry_path": entry_path,
        "net_pnl_inr": pnl,
        "pnl_inr": pnl,
        "net_r": r_mult,
        "r_multiple": r_mult,
        "exit_ts": dt.isoformat(),
        "exit_time": dt.isoformat(),
        "entry_time": (dt - timedelta(minutes=3)).isoformat(),
        "shadow_tags": list(tags or []),
    }


def _make_ghost(
    idx: int,
    *,
    filter_name: str,
    lane: str = "NSE_STOCKS",
    pnl: float = -400.0,
    r_mult: float = -0.4,
    day_offset: int = 0,
    version: str = "v4.0",
    hours_after: int = 1,
) -> Dict[str, Any]:
    dt = datetime(2026, 12, 15, 10, 0, tzinfo=IST) + timedelta(
        days=day_offset, hours=hours_after, minutes=idx * 5
    )
    return {
        "lane": lane,
        "strategy_version": version,
        "tag": f"GHOST:{filter_name}",
        "net_pnl_inr": pnl,
        "pnl_inr": pnl,
        "net_r": r_mult,
        "r_multiple": r_mult,
        "exit_ts": dt.isoformat(),
        "exit_time": dt.isoformat(),
        "entry_time": (dt - timedelta(minutes=2)).isoformat(),
    }


def _base_filter_action() -> Dict[str, str]:
    return {
        "VWAP_EXTENDED": "SHADOW",
        "LOW_EFFICIENCY": "SHADOW",
        "OVEREXTENDED": "LIVE",
        "EVAPORATING_BID": "SHADOW",
        "SPOOFED_BOOK": "SHADOW",
    }


def _empty_by_profile() -> Dict[str, Dict[str, str]]:
    return {"CRUDEOIL": {}, "NATGASMINI": {}, "NSE_STOCK": {}}


class TestFilterGovernance(unittest.TestCase):
    def test_clean_v4_evidence_ignores_v3_contamination(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            v3_trades = [
                _make_trade(
                    i,
                    pnl=-500.0,
                    r_mult=-0.5,
                    tags=["VWAP_EXTENDED"],
                    day_offset=i % 4,
                    version="v3.2",
                )
                for i in range(20)
            ]
            v4_trades = [
                _make_trade(
                    100 + i,
                    pnl=150.0,
                    r_mult=0.2,
                    tags=[],
                    day_offset=i % 4,
                    version="v4.0",
                )
                for i in range(30)
            ]
            res = evaluate_filter_governance(
                rdir,
                v3_trades + v4_trades,
                [],
                strategy_version="v4.0",
                filter_action=_base_filter_action(),
                filter_action_by_profile=_empty_by_profile(),
            )
            vwap_row = next(
                r for r in res["filter_audit"] if r["filter_name"] == "VWAP_EXTENDED"
            )
            self.assertEqual(vwap_row["trades"], 0)
            self.assertNotEqual(vwap_row["gov_status"], "PROMOTE_READY")
            self.assertEqual(res["alerts"], [])

    def test_six_gate_promotion_and_volume_choke_vs_eligible(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            trades: List[Dict[str, Any]] = []
            for i in range(100):
                tags: List[str] = []
                pnl, rm = 250.0, 0.30
                if i < 22:
                    tags.append("LOW_EFFICIENCY")
                    pnl, rm = -300.0, -0.35
                if 25 <= i < 70:
                    tags.append("VWAP_EXTENDED")
                    pnl, rm = -300.0, -0.35
                trades.append(
                    _make_trade(
                        i,
                        lane="NSE_STOCKS",
                        pnl=pnl,
                        r_mult=rm,
                        tags=tags,
                        day_offset=i % 5,
                    )
                )

            res = evaluate_filter_governance(
                rdir,
                trades,
                [],
                strategy_version="v4.0",
                filter_action=_base_filter_action(),
                filter_action_by_profile=_empty_by_profile(),
            )
            audit = {r["filter_name"]: r for r in res["filter_audit"]}
            self.assertEqual(audit["LOW_EFFICIENCY"]["gov_status"], "PROMOTE_READY")
            self.assertEqual(audit["LOW_EFFICIENCY"]["promoted_scope"], "NSE_STOCK")
            self.assertEqual(audit["VWAP_EXTENDED"]["gov_status"], "THRESHOLD_TUNE")
            self.assertTrue(
                any(
                    a["kind"] == "PROMOTE" and a["filter_name"] == "LOW_EFFICIENCY"
                    for a in res["alerts"]
                )
            )

    def test_outlier_resilience_and_collateral_damage_gates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            trades: List[Dict[str, Any]] = []
            for i in range(120):
                trades.append(
                    _make_trade(
                        i,
                        lane="NSE_STOCKS",
                        pnl=100.0,
                        r_mult=0.1,
                        tags=[],
                        day_offset=i % 4,
                    )
                )
            for i in range(16):
                pnl = -5000.0 if i == 0 else 100.0
                rm = -4.0 if i == 0 else 0.1
                trades.append(
                    _make_trade(
                        200 + i,
                        lane="NSE_STOCKS",
                        pnl=pnl,
                        r_mult=rm,
                        tags=["LOW_EFFICIENCY"],
                        day_offset=i % 4,
                    )
                )
            for i in range(18):
                trades.append(
                    _make_trade(
                        300 + i,
                        lane="NSE_STOCKS",
                        pnl=-400.0,
                        r_mult=-0.4,
                        tags=["VWAP_EXTENDED"],
                        day_offset=i % 4,
                        strategy="SUPERTREND_5M",
                    )
                )
            for i in range(5):
                trades.append(
                    _make_trade(
                        400 + i,
                        lane="NSE_STOCKS",
                        pnl=300.0,
                        r_mult=0.3,
                        tags=["VWAP_EXTENDED"],
                        day_offset=i % 4,
                        strategy="DONCHIAN_5M",
                    )
                )

            res = evaluate_filter_governance(
                rdir,
                trades,
                [],
                strategy_version="v4.0",
                filter_action=_base_filter_action(),
                filter_action_by_profile=_empty_by_profile(),
            )
            audit = {r["filter_name"]: r for r in res["filter_audit"]}
            self.assertNotEqual(audit["LOW_EFFICIENCY"]["gov_status"], "PROMOTE_READY")
            self.assertNotEqual(audit["VWAP_EXTENDED"]["gov_status"], "PROMOTE_READY")

    def test_subset_deduplication_marks_covered_filter(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            trades: List[Dict[str, Any]] = []
            for i in range(100):
                tags: List[str] = []
                pnl, rm = 200.0, 0.25
                if i < 22:
                    tags.append("EVAPORATING_BID")
                    pnl, rm = -350.0, -0.40
                if i < 20:
                    tags.append("SPOOFED_BOOK")
                trades.append(
                    _make_trade(
                        i,
                        lane="NSE_STOCKS",
                        pnl=pnl,
                        r_mult=rm,
                        tags=tags,
                        day_offset=i % 5,
                    )
                )

            res = evaluate_filter_governance(
                rdir,
                trades,
                [],
                strategy_version="v4.0",
                filter_action=_base_filter_action(),
                filter_action_by_profile=_empty_by_profile(),
            )
            audit = {r["filter_name"]: r for r in res["filter_audit"]}
            self.assertEqual(audit["EVAPORATING_BID"]["gov_status"], "PROMOTE_READY")
            self.assertEqual(audit["SPOOFED_BOOK"]["gov_status"], "COVERED")

    def test_sequential_experiment_lock_and_revert_always_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            prev_g = _base_filter_action()
            prev_p = _empty_by_profile()

            bad_p = {
                "CRUDEOIL": {},
                "NATGASMINI": {},
                "NSE_STOCK": {"LOW_EFFICIENCY": "LIVE", "VWAP_EXTENDED": "LIVE"},
            }
            conflict = check_experiment_lock(rdir, prev_g, prev_g, prev_p, bad_p)
            if conflict is None:
                self.fail("expected experiment lock conflict")
            self.assertTrue(conflict["experiment_locked"])

            ok_p = {
                "CRUDEOIL": {},
                "NATGASMINI": {},
                "NSE_STOCK": {"LOW_EFFICIENCY": "LIVE"},
            }
            self.assertIsNone(check_experiment_lock(rdir, prev_g, prev_g, prev_p, ok_p))
            record_filter_change_experiments(
                rdir, prev_g, prev_g, prev_p, ok_p, checkpoint_id="cp1"
            )
            exp_state = load_experiments(rdir)
            self.assertIn("NSE_STOCK", exp_state["active"])
            self.assertEqual(
                exp_state["active"]["NSE_STOCK"]["filter_name"], "LOW_EFFICIENCY"
            )

            second_p = {
                "CRUDEOIL": {},
                "NATGASMINI": {},
                "NSE_STOCK": {"LOW_EFFICIENCY": "LIVE", "VWAP_EXTENDED": "LIVE"},
            }
            conflict2 = check_experiment_lock(rdir, prev_g, prev_g, ok_p, second_p)
            if conflict2 is None:
                self.fail("expected second experiment lock conflict")
            self.assertTrue(conflict2["experiment_locked"])

            rev_p = {
                "CRUDEOIL": {},
                "NATGASMINI": {},
                "NSE_STOCK": {"LOW_EFFICIENCY": "SHADOW"},
            }
            self.assertIsNone(check_experiment_lock(rdir, prev_g, prev_g, ok_p, rev_p))
            record_filter_change_experiments(
                rdir, prev_g, prev_g, ok_p, rev_p, checkpoint_id="cp2"
            )
            after_rev = load_experiments(rdir)
            self.assertNotIn("NSE_STOCK", after_rev["active"])
            self.assertEqual(len(after_rev["history"]), 1)

    def test_experiment_early_abort_and_graduation_cascade(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            prev_g = _base_filter_action()
            prev_p = _empty_by_profile()
            live_p = {
                "CRUDEOIL": {},
                "NATGASMINI": {},
                "NSE_STOCK": {"LOW_EFFICIENCY": "LIVE"},
            }
            start_dt = datetime(2026, 12, 15, 9, 15, tzinfo=IST)
            record_filter_change_experiments(
                rdir,
                prev_g,
                prev_g,
                prev_p,
                live_p,
                checkpoint_id="cp1",
                now_ist=start_dt,
            )

            bad_ghosts = [
                _make_ghost(
                    i,
                    filter_name="LOW_EFFICIENCY",
                    lane="NSE_STOCKS",
                    pnl=600.0,
                    r_mult=0.50,
                    hours_after=1,
                )
                for i in range(6)
            ]
            res_abort = evaluate_filter_governance(
                rdir,
                [],
                bad_ghosts,
                strategy_version="v4.0",
                filter_action=prev_g,
                filter_action_by_profile=live_p,
                now_ist=start_dt + timedelta(hours=3),
            )
            self.assertTrue(
                any(
                    a["kind"] == "REVERT" and a["severity"] == "red"
                    for a in res_abort["alerts"]
                )
            )
            self.assertTrue(
                any(
                    c["action"] == "ANOMALY" and c["target_filter"] == "LOW_EFFICIENCY"
                    for c in res_abort["cards"]
                )
            )

            good_ghosts = [
                _make_ghost(
                    i,
                    filter_name="LOW_EFFICIENCY",
                    lane="NSE_STOCKS",
                    pnl=-300.0,
                    r_mult=-0.35,
                    day_offset=i % 3,
                    hours_after=1,
                )
                for i in range(15)
            ]
            res_grad = evaluate_filter_governance(
                rdir,
                [],
                good_ghosts,
                strategy_version="v4.0",
                filter_action=prev_g,
                filter_action_by_profile=live_p,
                now_ist=start_dt + timedelta(days=3),
            )
            self.assertTrue(
                any(
                    a["kind"] == "GRADUATE" and a["severity"] == "green"
                    for a in res_grad["alerts"]
                )
            )
            grad_card = next(c for c in res_grad["cards"] if c.get("can_graduate"))
            ok, _msg, closed = graduate_experiment(
                rdir, grad_card["experiment_id"], now_ist=start_dt + timedelta(days=3)
            )
            self.assertTrue(ok)
            if closed is None:
                self.fail("expected graduated experiment dict")
            self.assertEqual(closed["status"], "GRADUATED")
            self.assertNotIn("NSE_STOCK", load_experiments(rdir)["active"])

    def test_render_updated_params_source_filter_action_by_profile_ast_valid(
        self,
    ) -> None:
        sample_src = """
FILTER_ACTION = {
    "EVAPORATING_BID": "LIVE",
    "OPT_BELOW_ATP": "SHADOW",
}

FILTER_ACTION_BY_PROFILE = {
    "CRUDEOIL": {},
    "NATGASMINI": {},
    "NSE_STOCK": {},
}
"""
        updated = _render_updated_params_source(
            sample_src,
            {
                "filter_action_by_profile": {
                    "CRUDEOIL": {},
                    "NATGASMINI": {},
                    "NSE_STOCK": {"OPT_BELOW_ATP": "LIVE"},
                }
            },
        )
        tree = ast.parse(updated)
        ns: Dict[str, Any] = {}
        for stmt in tree.body:
            if (
                isinstance(stmt, ast.Assign)
                and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)
            ):
                ns[stmt.targets[0].id] = ast.literal_eval(stmt.value)
        self.assertEqual(
            ns["FILTER_ACTION_BY_PROFILE"]["NSE_STOCK"], {"OPT_BELOW_ATP": "LIVE"}
        )
        self.assertEqual(
            effective_filter_mode(
                "OPT_BELOW_ATP",
                "NSE_STOCK",
                ns["FILTER_ACTION"],
                ns["FILTER_ACTION_BY_PROFILE"],
            ),
            "LIVE",
        )
        self.assertEqual(
            effective_filter_mode(
                "OPT_BELOW_ATP",
                "CRUDEOIL",
                ns["FILTER_ACTION"],
                ns["FILTER_ACTION_BY_PROFILE"],
            ),
            "SHADOW",
        )


class TestShadowConcurrency(unittest.TestCase):
    def test_shadow_evaluator_concurrent_write_and_update_locking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            se = ShadowEvaluator(reports_dir=Path(tmp))
            t0 = datetime(2026, 12, 15, 10, 0, 0, tzinfo=clock.IST)
            errors: list[Exception] = []

            def worker(idx: int) -> None:
                try:
                    tr = m.ClosedTrade(
                        trade_id=f"T_{idx}",
                        lane=m.Lane.NSE_STOCKS,
                        profile_key="NSE_STOCK",
                        symbol="RELIANCE",
                        contract_key=f"NSE_FO|OPT_{idx}",
                        trading_symbol=f"RELIANCE 2500 CE {idx}",
                        side=m.Side.CE,
                        lot_size=500,
                        lots=1,
                        entry_ts=t0,
                        exit_ts=t0,
                        entry_fill=100.0,
                        exit_fill=102.0,
                        initial_opt_risk_pts=10.0,
                        exit_reason="EXIT_PROFIT_LOCK",
                        gross_pnl_inr=1000.0,
                        charges_inr=100.0,
                        net_pnl_inr=900.0,
                        net_r=0.18,
                        mfe_r=0.50,
                        mae_r=-0.10,
                        bars_held=2,
                        active_rung_reached=1,
                        exit_stage="STAGE1_GREEN_SHIELD",
                    )
                    se.evaluate_closed_trade(tr, track_open=True)
                    se.on_tick(tr.contract_key, 108.0, t0)
                    se.persist_state()
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
            for th in threads:
                th.start()
            for th in threads:
                th.join()

            self.assertEqual(errors, [])
            lines = [
                ln
                for ln in (Path(tmp) / "shadow_trades.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
                if ln.strip()
            ]
            self.assertEqual(len(lines), 8)
            parsed_ids = {json.loads(ln)["trade_id"] for ln in lines}
            self.assertEqual(len(parsed_ids), 8)
            state = json.loads(
                (Path(tmp) / "pending_exit_variants.json").read_text(encoding="utf-8")
            )
            self.assertIsInstance(state, (dict, list))


class TestShadowCartridgePurge(unittest.TestCase):
    def test_shadow_cartridges_purged_and_discovery_isolated(self) -> None:
        self.assertFalse((ROOT / "shadow" / "cartridges").exists())
        with tempfile.TemporaryDirectory() as td:
            lab = ShadowStrategyLab(reports_dir=Path(td))
            self.assertFalse(hasattr(lab, "_cartridges"))
            self.assertFalse(hasattr(lab, "evaluate_alternative_strategies"))
            self.assertFalse(hasattr(lab, "evaluate_intrabar_ignition"))


class TestShadowProfitLockParity(unittest.TestCase):
    # =========================================================================
    # PHASE 1: RELIABILITY, FEED HARDENING, ESCAPING & LOCKFILE
    # =========================================================================
    def test_shadow_lab_hard_profit_target_and_1tick_profit_lock_parity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            lab = ShadowStrategyLab(reports_dir=rdir)
            now = datetime(2026, 12, 9, 10, 30, tzinfo=clock.IST)
            c = m.Contract(
                "ICICIBANK",
                "NSE_FO",
                "NSE_FO|ICICI_SH",
                "ICICI1670PE",
                m.Side.PE,
                1670.0,
                date(2026, 12, 29),
                700,
                0.05,
            )
            q = m.Quote(
                c.instrument_key,
                now,
                25.0,
                24.95,
                25.0,
                bid_depth=(m.DepthLevel(24.95, 2000),),
                ask_depth=(m.DepthLevel(25.0, 2000),),
                delta=-0.45,
            )
            sp = lab.spawn_blocked_ghost(
                "COOLDOWN",
                "NSE_STOCK",
                "ICICIBANK",
                m.Side.PE,
                now,
                1665.0,
                4.0,
                c,
                q,
                now,
            )
            self.assertIsNotNone(sp)
            # Push above target -> EXIT_RUNG3_TARGET (Classic 3-Rung) or
            # EXIT_PROFIT_TARGET (Unified)
            recs1 = lab.on_tick(
                c.instrument_key, 35.0, 1650.0, now + timedelta(seconds=5)
            )
            recs2 = lab.on_tick(
                c.instrument_key, 35.1, 1649.5, now + timedelta(seconds=6)
            )
            recs = recs1 + recs2
            self.assertEqual(len(recs), 1)
            self.assertIn(
                recs[0]["exit_reason"], ("EXIT_RUNG3_TARGET", "EXIT_PROFIT_TARGET")
            )


class TestShadowBarClock(unittest.TestCase):
    # -------------------------------------------------------------------------
    # 1. Unified mode stagnation tighten + no stage regression (RELIANCE bug)
    # -------------------------------------------------------------------------
    # -------------------------------------------------------------------------
    # 2. Pre-Rung-1 0.35R–0.75R stall dead zone closed (SBIN bug)
    # -------------------------------------------------------------------------
    # -------------------------------------------------------------------------
    # 3. OFI_EARLY_IGNITION purged in Phase 1 (closed-bar-only architecture)
    # -------------------------------------------------------------------------
    def test_shadow_5m_bar_close_no_nx_inflation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            lab = ShadowStrategyLab(reports_dir=rdir)
            c = m.Contract(
                symbol="CRUDEOIL",
                exchange="MCX",
                instrument_key="MCX_FO|99999",
                trading_symbol="CRUDEOIL 6000 CE",
                side=m.Side.CE,
                strike=6000.0,
                expiry=date(2026, 12, 18),
                lot_size=100,
                tick_size=0.05,
            )
            t0 = datetime(2026, 12, 10, 10, 0, tzinfo=clock.IST)
            q = m.Quote(
                instrument_key=c.instrument_key,
                ts=t0,
                ltp=200.0,
                bid=199.5,
                ask=200.5,
                bid_depth=(m.DepthLevel(199.5, 500),),
                ask_depth=(m.DepthLevel(200.5, 500),),
                delta=0.0,  # Zero delta must fall back to 0.55
            )
            p1 = lab._spawn_shadow(
                "GHOST",
                "GHOST:LUNCH_CHOP",
                "CRUDEOIL",
                "CRUDEOIL",
                m.Side.CE,
                6000.0,
                25.0,
                c,
                q,
                t0,
            )
            p2 = lab._spawn_shadow(
                "GHOST",
                "GHOST:OVEREXTENDED",
                "CRUDEOIL",
                "CRUDEOIL",
                m.Side.CE,
                6000.0,
                25.0,
                c,
                q,
                t0,
            )
            if p1 is None or p2 is None:
                self.fail("expected shadow positions")
            # Verify zero-delta guard produced non-minimal risk (0.55 * 1.4 * 25 = 19.25
            # vs 4% floor 8.0)
            self.assertGreater(p1.opt_risk_pts, 10.0)

            t1 = t0 + timedelta(minutes=5)
            # Call on_5m_bar_close once per shadow_id (as
            # daemon._evaluate_5m_clock_guards does)
            for sid in list(lab.open_shadows.keys()):
                lab.on_5m_bar_close(c.instrument_key, 202.0, t1, shadow_id=sid)
            self.assertEqual(p1.bars_held, 1)
            self.assertEqual(p2.bars_held, 1)



if __name__ == "__main__":
    unittest.main()
