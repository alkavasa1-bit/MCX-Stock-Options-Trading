"""Unit tests for the 5-pillar Filter Governance & Sequential Experimentation system."""

from __future__ import annotations

import ast
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List

from core.clock import IST
from dashboard.filter_governance import (
    check_experiment_lock,
    effective_filter_mode,
    evaluate_filter_governance,
    graduate_experiment,
    load_experiments,
    record_filter_change_experiments,
)
from dashboard.paper_dashboard import _render_updated_params_source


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


if __name__ == "__main__":
    unittest.main()
