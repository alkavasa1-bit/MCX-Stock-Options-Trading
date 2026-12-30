"""Deterministic unit tests for V5.1 Phase 3 offline evaluator & kill matrix.

Zero network calls, zero mutations to live runtime data.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import gzip
import json
from pathlib import Path
import tempfile
import unittest

from core import clock
from shadow.phase3_evaluator import (
    bootstrap_expectancy,
    run_phase3_evaluation,
    spearman_rank_ic,
)


def _ist(y: int, mo: int, d: int, h: int, mi: int, s: int = 0) -> datetime:
    return datetime(y, mo, d, h, mi, s, tzinfo=clock.IST)


def _make_shadow_rec(
    idx: int,
    *,
    symbol: str = "CRUDEOIL",
    lane: str = "MCX_CRUDE",
    setup: str = "MICRO_LEVEL_IGNITION",
    net_r: float = 0.6,
    gross_pnl: float = 700.0,
    charges: float = 80.0,
    entry_fill: float = 100.0,
    units: int = 100,
    tick_size: float = 0.10,
    opt_ofi_z: float = 0.8,
    ctx_er_13: float = 0.35,
    exit_reason: str = "EXIT_RUNG2_FLOOR",
    day_offset: int = 0,
) -> dict:
    t0 = _ist(2027, 1, 6 + day_offset, 16, idx % 60)
    t1 = t0 + timedelta(minutes=3)
    net_pnl = gross_pnl - charges
    return {
        "shadow_id": f"SHD_{idx:04d}",
        "lane": lane,
        "symbol": symbol,
        "contract_key": f"MCX_FO|{symbol}_6000_CE",
        "setup_reason": setup,
        "side": "CE",
        "entry_ts": t0.isoformat(),
        "exit_ts": t1.isoformat(),
        "entry_fill": entry_fill,
        "exit_fill": round(entry_fill + gross_pnl / max(1, units), 4),
        "exit_reason": exit_reason,
        "lots": 1,
        "lot_size": units,
        "tick_size": tick_size,
        "opt_risk_pts": 10.0,
        "gross_pnl_inr": gross_pnl,
        "charges_inr": charges,
        "net_pnl_inr": net_pnl,
        "net_r": net_r,
        "detail": json.dumps(
            {
                "opt_ofi_z": opt_ofi_z,
                "opt_tape_delta_15s": 25.0,
                "ctx_er_13": ctx_er_13,
            }
        ),
    }


class TestPhase3Math(unittest.TestCase):
    def test_spearman_rank_ic_exact_and_ties(self) -> None:
        self.assertAlmostEqual(
            spearman_rank_ic([1.0, 2.0, 3.0, 4.0, 5.0], [10.0, 20.0, 30.0, 40.0, 50.0]) or 0.0,
            1.0,
            places=4,
        )
        self.assertAlmostEqual(
            spearman_rank_ic([1.0, 2.0, 3.0, 4.0, 5.0], [50.0, 40.0, 30.0, 20.0, 10.0]) or 0.0,
            -1.0,
            places=4,
        )
        self.assertIsNone(spearman_rank_ic([1.0, 1.0, 1.0, 1.0, 1.0], [1.0, 2.0, 3.0, 4.0, 5.0]))
        self.assertIsNotNone(spearman_rank_ic([1.0, 2.0, 2.0, 4.0, 5.0], [1.0, 2.0, 3.0, 4.0, 5.0]))

    def test_kill_matrix_promotion_churn_outlier_and_slippage(self) -> None:
        # 1. Strong consistent lane -> PASS_PROMOTE
        good_raw = [
            _make_shadow_rec(
                i,
                net_r=0.9 if i % 3 else -0.35,
                gross_pnl=980.0 if i % 3 else -270.0,
                charges=80.0,
                opt_ofi_z=1.5 if i % 3 else 0.2,
                ctx_er_13=0.45 if i % 2 else 0.20,
            )
            for i in range(60)
        ]
        with tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "shadow_micro_trades.jsonl"
            fp.write_text("\n".join(json.dumps(r) for r in good_raw) + "\n", encoding="utf-8")
            rep = run_phase3_evaluation(Path(tmp), lane_min_n=60, symbol_min_n=20)
            res = rep["lane_cartridge_gates"]["MCX_CRUDE|MICRO_LEVEL_IGNITION"]
            self.assertEqual(res["verdict"], "PASS_PROMOTE")
            self.assertEqual(res["kill_reasons"], [])
            self.assertGreater(rep["rank_ic"]["opt_ofi_z"]["ic"], 0.5)
            self.assertTrue(rep["rank_ic"]["opt_ofi_z"]["sign_stable"])

        # 2. High fee drag (>25%) -> KILL (CHURN_BLEED)
        churn_raw = [
            _make_shadow_rec(i, net_r=0.10, gross_pnl=250.0, charges=150.0)
            for i in range(25)
        ]
        with tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "shadow_micro_trades.jsonl"
            fp.write_text("\n".join(json.dumps(r) for r in churn_raw) + "\n", encoding="utf-8")
            rep = run_phase3_evaluation(Path(tmp), lane_min_n=20, symbol_min_n=20)
            res = rep["lane_cartridge_gates"]["MCX_CRUDE|MICRO_LEVEL_IGNITION"]
            self.assertEqual(res["verdict"], "KILL")
            self.assertIn("CHURN_BLEED", res["kill_reasons"])

        # 3. Single outlier masking losers -> KILL (OUTLIER_TOP1_SHARE / OUTLIER_EX_TOP2_NONPOS)
        outlier_raw = [
            _make_shadow_rec(i, net_r=-0.20, gross_pnl=-120.0, charges=80.0)
            for i in range(19)
        ] + [_make_shadow_rec(19, net_r=5.0, gross_pnl=5080.0, charges=80.0)]
        with tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "shadow_micro_trades.jsonl"
            fp.write_text("\n".join(json.dumps(r) for r in outlier_raw) + "\n", encoding="utf-8")
            rep = run_phase3_evaluation(
                Path(tmp), lane_min_n=20, symbol_min_n=20, write_ledger=True
            )
            res = rep["lane_cartridge_gates"]["MCX_CRUDE|MICRO_LEVEL_IGNITION"]
            self.assertEqual(res["verdict"], "KILL")
            self.assertIn("OUTLIER_TOP1_SHARE", res["kill_reasons"])
            self.assertIn("OUTLIER_EX_TOP2_NONPOS", res["kill_reasons"])
            self.assertTrue((Path(tmp) / "trial_ledger.jsonl").is_file())
            self.assertTrue((Path(tmp) / "graveyard.jsonl").is_file())

        # 4. Small sample (< min_n) -> HOLD_INSUFFICIENT_SAMPLE
        small_raw = [_make_shadow_rec(i) for i in range(10)]
        with tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "shadow_micro_trades.jsonl"
            fp.write_text("\n".join(json.dumps(r) for r in small_raw) + "\n", encoding="utf-8")
            rep = run_phase3_evaluation(Path(tmp), lane_min_n=60, symbol_min_n=20)
            res = rep["lane_cartridge_gates"]["MCX_CRUDE|MICRO_LEVEL_IGNITION"]
            self.assertEqual(res["verdict"], "HOLD_INSUFFICIENT_SAMPLE")

        # 5. Half-split sign flip (strong H1, losing H2) -> KILL (HALF_SPLIT_UNSTABLE)
        flip_raw = [
            _make_shadow_rec(i, net_r=1.0 if i < 10 else -0.6, gross_pnl=1080.0 if i < 10 else -520.0)
            for i in range(20)
        ]
        with tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "shadow_micro_trades.jsonl"
            fp.write_text("\n".join(json.dumps(r) for r in flip_raw) + "\n", encoding="utf-8")
            rep = run_phase3_evaluation(Path(tmp), lane_min_n=20, symbol_min_n=20)
            res = rep["lane_cartridge_gates"]["MCX_CRUDE|MICRO_LEVEL_IGNITION"]
            self.assertIn("HALF_SPLIT_UNSTABLE", res["kill_reasons"])

    def test_delay_stress_tick_replay_and_no_fabrication(self) -> None:
        raw = [_make_shadow_rec(0, entry_fill=100.0, gross_pnl=600.0, charges=80.0)]
        with tempfile.TemporaryDirectory() as tmp:
            rdir = Path(tmp) / "reports"
            tdir = Path(tmp) / "ticks"
            rdir.mkdir()
            (rdir / "shadow_micro_trades.jsonl").write_text(
                json.dumps(raw[0]) + "\n", encoding="utf-8"
            )
            # Without tick archive -> explicitly reports unavailable (zero fabrication)
            rep_no = run_phase3_evaluation(
                rdir, ticks_dir=tdir, lane_min_n=1, symbol_min_n=1, replay_ticks=True
            )
            ds_no = rep_no["lane_cartridge_gates"]["MCX_CRUDE|MICRO_LEVEL_IGNITION"]["delay_stress"]
            self.assertEqual(ds_no["mode"], "UNAVAILABLE_NO_TICKS")
            self.assertIsNone(ds_no["delay_delta_inr"])

            # With recorded .jsonl.gz tick at +18s showing ask=102.0 (-200 INR adverse drift
            # when entry_fill=100.10 includes 1-tick entry slippage matching delayed_fill=102.10)
            raw_slipped = _make_shadow_rec(0, entry_fill=100.10, net_r=0.5, gross_pnl=600.0)
            (rdir / "shadow_micro_trades.jsonl").write_text(
                json.dumps(raw_slipped) + "\n", encoding="utf-8"
            )
            day_dir = tdir / "2027-01-06"
            day_dir.mkdir(parents=True)
            t_delay = _ist(2027, 1, 6, 16, 0, 18)
            with gzip.open(day_dir / "CRUDEOIL.jsonl.gz", "wt", encoding="utf-8") as gz:
                gz.write(
                    json.dumps(
                        {
                            "t": t_delay.isoformat(),
                            "k": "MCX_FO|CRUDEOIL_6000_CE",
                            "a": 102.0,
                            "b": 101.8,
                            "p": 101.9,
                        }
                    )
                    + "\n"
                )
            rep_yes = run_phase3_evaluation(
                rdir, ticks_dir=tdir, lane_min_n=1, symbol_min_n=1, replay_ticks=True
            )
            ds_yes = rep_yes["lane_cartridge_gates"]["MCX_CRUDE|MICRO_LEVEL_IGNITION"]["delay_stress"]
            self.assertEqual(ds_yes["mode"], "TICK_REPLAY")
            self.assertEqual(ds_yes["matched"], 1)
            self.assertAlmostEqual(ds_yes["delay_delta_inr"], -200.0, places=2)
            self.assertAlmostEqual(ds_yes["stressed_net_pnl_inr"], 320.0, places=2)

            # Zero price drift (ask=100.0 at t+18s, entry_fill=100.10) must yield 0.0 delta
            with gzip.open(day_dir / "CRUDEOIL.jsonl.gz", "wt", encoding="utf-8") as gz:
                gz.write(
                    json.dumps(
                        {
                            "t": t_delay.isoformat(),
                            "k": "MCX_FO|CRUDEOIL_6000_CE",
                            "a": 100.0,
                            "b": 99.8,
                            "p": 99.9,
                        }
                    )
                    + "\n"
                )
            rep_zero = run_phase3_evaluation(
                rdir, ticks_dir=tdir, lane_min_n=1, symbol_min_n=1, replay_ticks=True
            )
            ds_zero = rep_zero["lane_cartridge_gates"]["MCX_CRUDE|MICRO_LEVEL_IGNITION"]["delay_stress"]
            self.assertAlmostEqual(ds_zero["delay_delta_inr"], 0.0, places=2)

    def test_bootstrap_se_and_ci_width_and_baseline_compare(self) -> None:
        b = bootstrap_expectancy([1.0, -1.0] * 10)
        self.assertGreater(b["ci95_half_width_r"], 0.40)
        self.assertAlmostEqual(b["mean_r"], 0.0, places=4)

        with tempfile.TemporaryDirectory() as tmp:
            rdir = Path(tmp)
            (rdir / "shadow_micro_trades.jsonl").write_text(
                json.dumps(_make_shadow_rec(0, net_r=0.5, gross_pnl=580.0)) + "\n",
                encoding="utf-8",
            )
            (rdir / "trades.jsonl").write_text(
                json.dumps(_make_shadow_rec(1, net_r=-0.2, gross_pnl=-120.0)) + "\n",
                encoding="utf-8",
            )
            rep = run_phase3_evaluation(rdir, compare_baseline=True)
            self.assertIn("baseline_comparison", rep)
            self.assertEqual(rep["baseline_comparison"]["baseline_all"]["n"], 1)
            self.assertEqual(rep["baseline_comparison"]["micro_all"]["n"], 1)

    def test_dashboard_v5_micro_shadow_endpoint_empty_and_populated(self) -> None:
        from dashboard.paper_dashboard import create_app

        with tempfile.TemporaryDirectory() as tmp:
            rdir = Path(tmp)
            app = create_app(lambda: {}, reports_dir=rdir)
            client = app.test_client()

            # Empty directory: clean 200 with zero rows and zero ledger side-effects
            r_empty = client.get("/api/v5_micro_shadow?scope=all")
            self.assertEqual(r_empty.status_code, 200)
            d_empty = r_empty.get_json()
            self.assertTrue(d_empty["ok"])
            self.assertEqual(d_empty["summary"]["open_count"], 0)
            self.assertEqual(d_empty["summary"]["closed_count"], 0)
            self.assertEqual(d_empty["lane_gates"], [])
            self.assertFalse((rdir / "trial_ledger.jsonl").exists())

            # Populated open_shadow_micro.json + shadow_micro_trades.jsonl + trades.jsonl
            (rdir / "open_shadow_micro.json").write_text(
                json.dumps(
                    {
                        "day": "2027-01-06",
                        "counts": [],
                        "seen": [],
                        "positions": [
                            {
                                "shadow_id": "SHD_OPEN_1",
                                "symbol": "CRUDEOIL",
                                "lane": "MCX_CRUDE",
                                "setup_reason": "MICRO_LEVEL_IGNITION",
                                "entry_ts": _ist(2027, 1, 6, 16, 15).isoformat(),
                                "entry_fill": 100.0,
                                "last_live_bid": 106.0,
                                "current_opt_sl": 92.0,
                                "entry_charges_inr": 60.0,
                                "opt_risk_pts": 10.0,
                                "exit_stage": "OPEN_RISK",
                                "mfe_r": 0.6,
                                "mae_r": -0.1,
                                "lots": 1,
                                "contract": {
                                    "trading_symbol": "CRUDEOIL 6000 CE",
                                    "side": "CE",
                                    "lot_size": 100,
                                },
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            (rdir / "shadow_micro_trades.jsonl").write_text(
                json.dumps(_make_shadow_rec(0, net_r=0.8, gross_pnl=880.0, charges=80.0)) + "\n",
                encoding="utf-8",
            )
            (rdir / "trades.jsonl").write_text(
                json.dumps(_make_shadow_rec(1, net_r=-0.3, gross_pnl=-220.0, charges=80.0)) + "\n",
                encoding="utf-8",
            )
            r_pop = client.get("/api/v5_micro_shadow?scope=all")
            self.assertEqual(r_pop.status_code, 200)
            d_pop = r_pop.get_json()
            self.assertEqual(d_pop["summary"]["open_count"], 1)
            self.assertEqual(d_pop["summary"]["closed_count"], 1)
            self.assertEqual(d_pop["summary"]["base_n"], 1)
            self.assertEqual(len(d_pop["open_positions"]), 1)
            self.assertEqual(d_pop["open_positions"][0]["contract"], "CRUDEOIL 6000 CE")
            self.assertEqual(len(d_pop["lane_gates"]), 1)
            self.assertEqual(d_pop["lane_gates"][0]["progress_s"], "1/60")
            self.assertEqual(len(d_pop["symbol_vetoes"]), 1)
            self.assertEqual(d_pop["symbol_vetoes"][0]["progress_s"], "1/20")
            self.assertEqual(len(d_pop["recent_closed"]), 1)
            self.assertFalse((rdir / "trial_ledger.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
