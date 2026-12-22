"""Domain tests: configuration contracts, clock/models, ops hardening, static hygiene & NODE_MAP.md AST guard."""

from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import plistlib
import re
import tempfile
import unittest
from unittest.mock import patch

from core import clock
from core import config as cfg
from core import models as m
from core.io_utils import (
    append_jsonl_locked,
    atomic_write_json,
    atomic_write_text,
)
from dashboard import paper_dashboard as pdash
from feed.instrument_resolver import InstrumentResolver
import daemon as dmod

ROOT = Path(__file__).resolve().parent.parent
PKG_DIR = ROOT
EXCLUDE_DIRS = {"_backups", "checkpoints", "__pycache__", ".git", "audit_tmp"}



def _iter_active_py(*, include_tests: bool = True) -> list[Path]:
    out: list[Path] = []
    for p in sorted(ROOT.rglob("*.py")):
        rel = p.relative_to(ROOT)
        if any(part in EXCLUDE_DIRS or part.startswith(".venv") for part in rel.parts):
            continue
        if p.name == "MarketDataFeed_pb2.py":
            continue
        if not include_tests and rel.parts[0] == "tests":
            continue
        out.append(p)
    return out


def _check_dict_and_call_hygiene(rel: str, node: ast.AST) -> list[str]:
    out: list[str] = []
    if isinstance(node, ast.Dict):
        seen_keys: set[tuple[type, object]] = set()
        for k in node.keys:
            if isinstance(k, ast.Constant):
                key_sig = (type(k.value), k.value)
                if key_sig in seen_keys:
                    out.append(f"DUP_DICT_KEY {rel}:{node.lineno}:{k.value!r}")
                seen_keys.add(key_sig)
    if not rel.startswith("tests/") and isinstance(node, ast.Call):
        if isinstance(node.func, ast.Name) and node.func.id in {"eval", "exec"}:
            out.append(f"DANGEROUS_CALL {rel}:{node.lineno}:{node.func.id}")
        if (
            isinstance(node.func, ast.Attribute)
            and node.func.attr == "loads"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "pickle"
        ):
            out.append(f"UNSAFE_PICKLE {rel}:{node.lineno}")
    return out


def _check_node_hygiene(rel: str, node: ast.AST, fmt_specs: set[int]) -> list[str]:
    out = _check_dict_and_call_hygiene(rel, node)
    if isinstance(node, ast.ExceptHandler) and node.type is None:
        out.append(f"BARE_EXCEPT {rel}:{node.lineno}")
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        defaults = list(node.args.defaults) + [
            x for x in node.args.kw_defaults if x is not None
        ]
        if any(isinstance(d, (ast.List, ast.Dict, ast.Set)) for d in defaults):
            out.append(f"MUTABLE_DEFAULT {rel}:{node.lineno}:{node.name}")
    if isinstance(node, ast.Compare):
        for op, comp in zip(node.ops, node.comparators, strict=True):
            if (
                isinstance(op, (ast.Eq, ast.NotEq))
                and isinstance(comp, ast.Constant)
                and comp.value is None
            ):
                out.append(f"EQ_NONE {rel}:{node.lineno}")
    if isinstance(node, ast.JoinedStr) and id(node) not in fmt_specs:
        if not any(isinstance(v, ast.FormattedValue) for v in node.values):
            out.append(f"EMPTY_FSTRING {rel}:{node.lineno}")
    return out


class TestStage1Contracts(unittest.TestCase):
    def test_default_config_is_valid(self) -> None:
        cfg.validate_config(check_env_exists=False)
        self.assertEqual(cfg.EXECUTION_MODE, "PAPER")
        self.assertTrue(cfg.PAPER_ONLY_LOCK)
        self.assertEqual(cfg.DASHBOARD_PORT, 8501)
        self.assertTrue(cfg.PROFILES["CRUDEOIL"].paper_only)
        self.assertTrue(cfg.PROFILES["NATGASMINI"].paper_only)
        self.assertTrue(cfg.PROFILES["NSE_STOCK"].paper_only)
        self.assertEqual(len(cfg.SHADOW_VARIANTS), 4)
        self.assertFalse(hasattr(cfg, "SHADOW_STRATEGIES"))
        self.assertFalse(hasattr(cfg, "SHADOW_STRATEGIES_BY_PROFILE"))
        self.assertFalse(hasattr(cfg, "SHADOW_STRATEGY_LAB_ENABLED"))
        self.assertEqual(len(cfg.STOCK_UNIVERSE), 9)
        for purged in ("TMPV", "AXISBANK", "SBIN", "HAL", "HINDALCO", "TCS"):
            self.assertNotIn(purged, cfg.STOCK_UNIVERSE)
        for sym in ("BAJFINANCE", "M&M", "SUNPHARMA", "RELIANCE", "ICICIBANK"):
            self.assertIn(sym, cfg.STOCK_UNIVERSE)

    def test_dashboard_port_8500_collision_rejected(self) -> None:
        with self.assertRaisesRegex(cfg.ConfigValidationError, "8500"):
            cfg.validate_config(dashboard_port=8500)
        with self.assertRaises(cfg.ConfigValidationError):
            cfg.validate_config(dashboard_port=9000)

    def test_invalid_execution_mode_rejected(self) -> None:
        with self.assertRaisesRegex(cfg.ConfigValidationError, "EXECUTION_MODE"):
            cfg.validate_config(execution_mode="SIMULATED")

    def test_shadow_variant_cap_enforced(self) -> None:
        too_many = dict(cfg.SHADOW_VARIANTS)
        for i in range(3, 10):
            too_many[f"V{i}_EXTRA"] = {
                "mode": "FIXED_TARGET",
                "target_r": 2.0 + 0.5 * i,
            }
        with self.assertRaisesRegex(cfg.ConfigValidationError, "1..8"):
            cfg.validate_config(shadow_variants=too_many)

    def test_non_monotonic_three_rung_rejected(self) -> None:
        bad_r1 = replace(
            cfg.PROFILES["NSE_STOCK"], rung1_floor_r=0.65, rung1_arm_r=0.60
        )
        with self.assertRaisesRegex(cfg.ConfigValidationError, "3-rung"):
            cfg.validate_config(profiles={"NSE_STOCK": bad_r1})

        bad_r3 = replace(
            cfg.PROFILES["CRUDEOIL"], rung2_arm_r=1.90, rung3_target_r=1.85
        )
        with self.assertRaisesRegex(cfg.ConfigValidationError, "3-rung"):
            cfg.validate_config(profiles={"CRUDEOIL": bad_r3})

        bad_floor = replace(
            cfg.PROFILES["NSE_STOCK"], rung1_floor_r=0.80, rung2_floor_r=0.75
        )
        with self.assertRaisesRegex(cfg.ConfigValidationError, "3-rung|floor"):
            cfg.validate_config(profiles={"NSE_STOCK": bad_floor})

    def test_invalid_risk_bounds_rejected(self) -> None:
        bad_risk = replace(
            cfg.PROFILES["NSE_STOCK"],
            min_trade_risk_rs=3500.0,
            max_trade_risk_rs=3200.0,
        )
        with self.assertRaisesRegex(cfg.ConfigValidationError, "risk bounds"):
            cfg.validate_config(profiles={"NSE_STOCK": bad_risk})

    def test_invalid_time_and_ema_bounds_rejected(self) -> None:
        bad_time = replace(
            cfg.PROFILES["CRUDEOIL"], entry_start_hhmm=2200, entry_end_hhmm=1700
        )
        with self.assertRaisesRegex(cfg.ConfigValidationError, "entry_start"):
            cfg.validate_config(profiles={"CRUDEOIL": bad_time})

        bad_ema = replace(cfg.PROFILES["NSE_STOCK"], ema_fast=21, ema_slow=9)
        with self.assertRaisesRegex(cfg.ConfigValidationError, "ema_fast"):
            cfg.validate_config(profiles={"NSE_STOCK": bad_ema})

    def test_invalid_allowed_setups_rejected(self) -> None:
        empty_setups = replace(cfg.PROFILES["NSE_STOCK"], allowed_setups=())
        with self.assertRaisesRegex(cfg.ConfigValidationError, "allowed_setups"):
            cfg.validate_config(profiles={"NSE_STOCK": empty_setups})

        bad_setup = replace(cfg.PROFILES["NSE_STOCK"], allowed_setups=("UNKNOWN_SETUP",))
        with self.assertRaisesRegex(cfg.ConfigValidationError, "UNKNOWN_SETUP"):
            cfg.validate_config(profiles={"NSE_STOCK": bad_setup})

    def test_models_quote_and_position_properties(self) -> None:
        q = m.Quote(
            instrument_key="NSE_FO|12345",
            ts=datetime(2026, 11, 20, 10, 0),
            ltp=30.0,
            bid=29.90,
            ask=30.10,
            ask_depth=(m.DepthLevel(30.10, 1500, 3), m.DepthLevel(30.15, 2000, 4)),
        )
        self.assertAlmostEqual(q.mid, 30.0, places=6)
        self.assertAlmostEqual(q.abs_spread, 0.20, places=6)
        self.assertAlmostEqual(q.rel_spread, 0.20 / 30.0, places=6)
        self.assertEqual(q.top5_ask_qty, 3500)

        c = m.Contract(
            symbol="RELIANCE",
            exchange="NSE_FO",
            instrument_key="NSE_FO|12345",
            trading_symbol="RELIANCE26NOV1380CE",
            side=m.Side.CE,
            strike=1380.0,
            expiry=date(2026, 11, 24),
            lot_size=500,
            tick_size=0.05,
        )
        pos = m.Position(
            trade_id="T1",
            lane=m.Lane.NSE_STOCKS,
            profile_key="NSE_STOCK",
            symbol="RELIANCE",
            contract=c,
            lots=1,
            entry_ts=datetime(2026, 11, 20, 10, 0),
            entry_fill=30.0,
            initial_opt_sl=24.0,
            current_opt_sl=24.0,
            opt_risk_pts=6.0,
            underlying_entry=1380.0,
            underlying_sl=1369.0,
            peak_bid=30.0,
        )
        self.assertEqual(pos.total_units, 500)
        self.assertEqual(pos.position_1r_inr, 3000.0)
        self.assertEqual(pos.tick_size, 0.05)


class TestSSOTAndCodeHygiene(unittest.TestCase):
    def test_frontend_routes_and_dom_ids_exist(self) -> None:
        from dashboard.paper_dashboard import create_app

        app = create_app(lambda: {})
        js_src = (ROOT / "dashboard" / "static" / "mcx_dashboard.js").read_text(
            encoding="utf-8"
        )
        html_src = (ROOT / "dashboard" / "templates" / "mcx_dashboard.html").read_text(
            encoding="utf-8"
        )

        flask_routes = {r.rule for r in app.url_map.iter_rules()}
        flask_prefixes = {r.split("/<")[0] for r in flask_routes}
        js_api_paths = {
            p.split("?")[0].rstrip("/")
            for p in re.findall(r'["\'`](/api/[a-zA-Z0-9_/\-]+)', js_src)
        }
        missing_routes = [
            p
            for p in sorted(js_api_paths)
            if p not in flask_routes and p not in flask_prefixes
        ]
        self.assertEqual(
            missing_routes, [], f"JS calls missing Flask routes: {missing_routes}"
        )

        html_ids = set(re.findall(r'\bid="([^"]+)"', html_src))
        js_created_ids = set(re.findall(r'\bid=\\?["\']([^"\'\\]+)\\?["\']', js_src))
        js_set_ids = set(re.findall(r'\.id\s*=\s*["\']([^"\']+)["\']', js_src))
        known_ids = html_ids | js_created_ids | js_set_ids
        queried_ids = set(re.findall(r'getElementById\(["\']([^"\']+)["\']\)', js_src))
        missing_ids = sorted(queried_ids - known_ids)
        self.assertEqual(missing_ids, [], f"JS queries missing DOM IDs: {missing_ids}")

    def test_static_code_hygiene_zero_defects(self) -> None:
        defects: list[str] = []
        for path in _iter_active_py(include_tests=True):
            rel = str(path.relative_to(ROOT))
            src = path.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=rel)
            fmt_specs = {
                id(n.format_spec)
                for n in ast.walk(tree)
                if isinstance(n, ast.FormattedValue) and n.format_spec is not None
            }
            for node in ast.walk(tree):
                defects.extend(_check_node_hygiene(rel, node, fmt_specs))

        self.assertEqual(defects, [], f"Static hygiene defects found: {defects}")

    def test_node_map_matches_live_ast_and_inventory(self) -> None:
        node_map_path = ROOT / "NODE_MAP.md"
        self.assertTrue(node_map_path.exists(), "NODE_MAP.md is missing")
        text = node_map_path.read_text(encoding="utf-8")
        marker = "## 4. Module Inventory & Local Dependencies"
        self.assertIn(marker, text, "NODE_MAP.md missing Section 4 inventory")
        sec4 = text.split(marker, 1)[1]

        doc_prod_deps: dict[str, set[str]] = {}
        doc_assets: set[str] = set()
        doc_tests: set[str] = set()
        for raw_line in sec4.splitlines():
            line = raw_line.strip()
            prod_m = re.match(r"^- \*\*`([^`]+\.py)`\*\* — deps: (.*)$", line)
            if prod_m:
                rel_py, deps_raw = prod_m.group(1), prod_m.group(2)
                deps_clean = re.sub(r"\s*\([^)]*\)\s*$", "", deps_raw).strip()
                doc_prod_deps[rel_py] = (
                    set()
                    if deps_clean == "none"
                    else set(re.findall(r"`([^`]+)`", deps_clean))
                )
                continue
            asset_m = re.match(r"^- \*\*`([^`]+)`\*\* — ", line)
            if asset_m and not asset_m.group(1).endswith(".py"):
                doc_assets.add(asset_m.group(1))
                continue
            test_m = re.match(r"^- `(tests/[^`]+\.py)`", line)
            if test_m:
                doc_tests.add(test_m.group(1))

        skip_dirs = EXCLUDE_DIRS | {"drive_context"}
        live_prod_py: set[str] = set()
        live_tests: set[str] = set()
        for p in sorted(ROOT.rglob("*.py")):
            rel = p.relative_to(ROOT)
            if any(part in skip_dirs or part.startswith(".venv") for part in rel.parts):
                continue
            rel_str = str(rel)
            if rel.parts[0] == "tests":
                live_tests.add(rel_str)
            else:
                live_prod_py.add(rel_str)

        live_assets: set[str] = set()
        for pattern in (
            "dashboard/templates/*.html",
            "dashboard/static/*.js",
            "dashboard/static/*.css",
            "ops/*.plist",
            "ops/*.sh",
        ):
            for p in ROOT.glob(pattern):
                live_assets.add(str(p.relative_to(ROOT)))

        self.assertEqual(
            set(doc_prod_deps.keys()),
            live_prod_py,
            "NODE_MAP.md production Python inventory is out of sync with disk",
        )
        self.assertEqual(
            doc_tests,
            live_tests,
            "NODE_MAP.md test inventory is out of sync with disk",
        )
        self.assertEqual(
            doc_assets,
            live_assets,
            "NODE_MAP.md frontend/ops asset inventory is out of sync with disk",
        )

        local_roots = {
            "core",
            "dashboard",
            "execution",
            "feed",
            "shadow",
            "strategy",
            "trading_params",
            "daemon",
        }
        dep_mismatches: list[str] = []
        for rel_str in sorted(live_prod_py):
            if rel_str == "feed/MarketDataFeed_pb2.py":
                continue
            tree = ast.parse(
                (ROOT / rel_str).read_text(encoding="utf-8"), filename=rel_str
            )
            pkg = Path(rel_str).parts[0] if len(Path(rel_str).parts) > 1 else ""
            actual_deps: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".", 1)[0]
                        if top in local_roots:
                            actual_deps.add(alias.name)
                elif isinstance(node, ast.ImportFrom):
                    if node.level and pkg in local_roots:
                        mod = f"{pkg}.{node.module}" if node.module else pkg
                        actual_deps.add(mod)
                    elif node.module:
                        top = node.module.split(".", 1)[0]
                        if top in local_roots:
                            actual_deps.add(node.module)
            expected_deps = doc_prod_deps.get(rel_str, set())
            if actual_deps != expected_deps:
                dep_mismatches.append(
                    f"{rel_str}: doc={sorted(expected_deps)} actual={sorted(actual_deps)}"
                )

        self.assertEqual(
            dep_mismatches,
            [],
            f"NODE_MAP.md local dependency map is out of sync: {dep_mismatches}",
        )

    def test_strict_one_way_package_dag(self) -> None:
        allowed: dict[str, set[str]] = {
            "trading_params": set(),
            "core": {"trading_params", "core"},
            "feed": {"core", "feed"},
            "execution": {"core", "execution"},
            "strategy": {"core", "feed", "execution", "strategy"},
            "shadow": {"core", "feed", "execution", "shadow"},
            "dashboard": {"core", "execution", "dashboard"},
            "daemon": {"core", "feed", "execution", "strategy", "shadow", "dashboard"},
        }
        local_roots = set(allowed.keys())
        violations: list[str] = []
        for path in _iter_active_py(include_tests=False):
            rel = path.relative_to(ROOT)
            src_pkg = rel.stem if len(rel.parts) == 1 else rel.parts[0]
            if src_pkg not in allowed:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(rel))
            for node in ast.walk(tree):
                targets: list[str] = []
                if isinstance(node, ast.Import):
                    targets = [alias.name.split(".", 1)[0] for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    if node.level:
                        targets = [src_pkg]
                    elif node.module:
                        targets = [node.module.split(".", 1)[0]]
                for tgt in targets:
                    if tgt in local_roots and tgt not in allowed[src_pkg]:
                        violations.append(f"{rel}:{node.lineno} ({src_pkg} -> {tgt})")
        self.assertEqual(
            violations,
            [],
            f"Package layer DAG violations found: {violations}",
        )


class TestOpsHardening(unittest.TestCase):
    def test_load_open_shadows_rejects_stale_prior_day_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            today_iso = clock.today_ist().isoformat()
            stale_day = (clock.today_ist() - timedelta(days=2)).isoformat()
            sample_pos = {
                "shadow_id": "SH1",
                "category": "GHOST",
                "tag": "OVEREXTENDED",
                "lane": "MCX_CRUDE",
                "symbol": "CRUDEOIL",
                "entry_fill": 150.0,
                "opt_risk_pts": 15.0,
                "contract": {
                    "trading_symbol": "CRUDEOIL26DEC6000CE",
                    "side": "CE",
                    "lot_size": 100,
                },
            }
            (rdir / "open_shadows.json").write_text(
                json.dumps({"day": stale_day, "positions": [sample_pos]}),
                encoding="utf-8",
            )
            self.assertEqual(pdash._load_open_shadows_from_file(rdir), [])

            (rdir / "open_shadows.json").write_text(
                json.dumps({"day": today_iso, "positions": [sample_pos]}),
                encoding="utf-8",
            )
            rows = pdash._load_open_shadows_from_file(rdir)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["shadow_id"], "SH1")

    def test_deduped_alerts_tail_collapses_consecutive_flood(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            apath = Path(td) / "daemon_alerts.jsonl"
            lines = [
                json.dumps(
                    {
                        "ts": "2026-12-11T09:00:00+05:30",
                        "level": "INFO",
                        "title": "Start",
                        "message": "Booted",
                    }
                ),
            ]
            for i in range(50):
                lines.append(
                    json.dumps(
                        {
                            "ts": f"2026-12-11T10:{i:02d}:00+05:30",
                            "level": "ERROR",
                            "title": "MCX Watchdog Error",
                            "message": (
                                "AttributeError: module 'core.clock' has no attribute "
                                "'is_eia_flatten_time'"
                            ),
                        }
                    )
                )
            apath.write_text("\n".join(lines) + "\n", encoding="utf-8")
            deduped = pdash._read_deduped_alerts_tail(apath, limit=10)
            self.assertEqual(len(deduped), 2)
            self.assertEqual(deduped[0]["title"], "MCX Watchdog Error")
            self.assertEqual(deduped[0]["repeat_count"], 50)
            self.assertEqual(deduped[0]["first_ts"], "2026-12-11T10:00:00+05:30")
            self.assertEqual(deduped[1]["title"], "Start")
            self.assertEqual(deduped[1]["repeat_count"], 1)


class TestNeonHardening(unittest.TestCase):
    def test_real_data_trades_waterfall_and_forensics(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            trades_path = Path(td) / "trades.jsonl"
            sample_rows = [
                {
                    "trade_id": "T1",
                    "gross_pnl_inr": 2500.0,
                    "charges_inr": 115.25,
                    "net_pnl_inr": 2384.75,
                    "mfe_r": 1.40,
                },
                {
                    "trade_id": "T2",
                    "gross_pnl_inr": -800.0,
                    "charges_inr": 98.50,
                    "net_pnl_inr": -898.50,
                    "mfe_r": 0.65,
                },
                {
                    "trade_id": "T3",
                    "gross_pnl_inr": -1200.0,
                    "charges_inr": 102.00,
                    "net_pnl_inr": -1302.00,
                    "mfe_r": 0.15,
                },
            ]
            trades_path.write_text(
                "\n".join(json.dumps(r) for r in sample_rows) + "\n",
                encoding="utf-8",
            )
            rows = [
                json.loads(ln)
                for ln in trades_path.read_text(encoding="utf-8").splitlines()
                if ln.strip()
            ]
            self.assertEqual(len(rows), 3)
            gross = sum(float(r.get("gross_pnl_inr", 0.0)) for r in rows)
            charges = sum(float(r.get("charges_inr", 0.0)) for r in rows)
            net = sum(float(r.get("net_pnl_inr", 0.0)) for r in rows)
            self.assertAlmostEqual(gross - charges, net, places=2)
            g2r_050 = [
                r
                for r in rows
                if float(r.get("mfe_r", 0.0)) >= 0.50
                and float(r.get("net_pnl_inr", 0.0)) < 0
            ]
            self.assertEqual([r["trade_id"] for r in g2r_050], ["T2"])

    def test_atomic_writes_and_locked_jsonl_concurrency(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            txt_p = atomic_write_text(base / "ban.txt", "SBIN,HAL\n")
            self.assertEqual(txt_p.read_text(encoding="utf-8"), "SBIN,HAL\n")

            json_p = atomic_write_json(base / "summary.json", {"ok": True, "n": 42})
            self.assertEqual(
                json.loads(json_p.read_text(encoding="utf-8")), {"ok": True, "n": 42}
            )
            self.assertEqual(list(base.glob("*.tmp")), [])

            jl_path = base / "concurrent.jsonl"
            errors = []

            def _worker(tid: int) -> None:
                try:
                    for i in range(25):
                        append_jsonl_locked(jl_path, {"t": tid, "i": i})
                except Exception as exc:
                    errors.append(exc)

            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(_worker, range(8)))

            self.assertEqual(errors, [])
            lines = jl_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 200)
            parsed = [json.loads(ln) for ln in lines]
            self.assertEqual(len(parsed), 200)

    def test_dashboard_parse_errors_and_ui_spec_cleanliness(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bad_jsonl = Path(td) / "bad.jsonl"
            bad_jsonl.write_text(
                '{"ok": 1}\n{CORRUPT_JSON\n{"ok": 2}\n', encoding="utf-8"
            )
            before = pdash.get_parse_errors()
            rows = pdash._read_jsonl_all(bad_jsonl)
            after = pdash.get_parse_errors()
            self.assertEqual(len(rows), 2)
            self.assertEqual(after, before + 1)

            app = pdash.create_app(
                lambda: {"execution_mode": "PAPER"}, reports_dir=Path(td)
            )
            client = app.test_client()
            resp = client.get("/health")
            self.assertEqual(resp.status_code, 200)
            body = resp.get_json()
            self.assertIn("parse_errors", body)
            self.assertGreaterEqual(body["parse_errors"], after)

        css = (ROOT / "dashboard" / "static" / "mcx_dashboard.css").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("@keyframes cardJumpPulse", css)
        self.assertNotIn("animation: cardJumpPulse", css)

        html = (ROOT / "dashboard" / "templates" / "mcx_dashboard.html").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("<svg", html.lower())
        self.assertNotIn("<canvas", html.lower())


class TestLaunchAgentConfig(unittest.TestCase):
    def test_launchagent_plist_and_installer_unified_log_path(self) -> None:
        plist_path = ROOT / "ops" / "com.titanium.mcx.paper.plist"
        with plist_path.open("rb") as fh:
            pl = plistlib.load(fh)
        self.assertTrue(
            str(pl["StandardOutPath"]).endswith("Library/Logs/mcx-desk/mcx_daemon.log")
        )
        self.assertTrue(
            str(pl["StandardErrorPath"]).endswith(
                "Library/Logs/mcx-desk/mcx_daemon_err.log"
            )
        )

        installer = (ROOT / "ops" / "install_launchagent.sh").read_text(
            encoding="utf-8"
        )
        self.assertIn("Library/Logs/mcx-desk", installer)
        self.assertIn("mcx_daemon.log", installer)


class TestClockAndSyntaxGuards(unittest.TestCase):

    def test_mcx_dst_aware_entry_windows(self) -> None:
        from core.clock import effective_entry_window

        crude = cfg.PROFILES["CRUDEOIL"]
        ng = cfg.PROFILES["NATGASMINI"]
        nse = cfg.PROFILES["NSE_STOCK"]

        summer = datetime(2026, 7, 15, 17, 15, tzinfo=dmod.IST)
        winter = datetime(2026, 12, 7, 17, 15, tzinfo=dmod.IST)
        self.assertEqual(effective_entry_window(crude, summer), (1330, 2200))
        self.assertEqual(effective_entry_window(crude, winter), (1330, 2230))
        self.assertEqual(effective_entry_window(ng, summer), (1330, 2230))
        self.assertEqual(effective_entry_window(ng, winter), (1330, 2300))
        self.assertEqual(effective_entry_window(nse, summer), (930, 1445))
        self.assertEqual(effective_entry_window(nse, winter), (930, 1445))

    def test_auto_shutdown_and_trading_day_guards(self) -> None:
        # Summer (July, US DST active -> MCX shutdown 23:40 IST)
        summer_before = datetime(2026, 7, 15, 23, 35, tzinfo=dmod.IST)
        summer_after = datetime(2026, 7, 15, 23, 41, tzinfo=dmod.IST)
        self.assertEqual(dmod.mcx_shutdown_hhmm(summer_before), 2340)
        self.assertFalse(dmod.should_auto_shutdown(summer_before))
        self.assertTrue(dmod.should_auto_shutdown(summer_after))

        # Winter (Dec, US standard time -> MCX shutdown 23:58 IST)
        winter_before = datetime(2026, 12, 7, 23, 55, tzinfo=dmod.IST)
        winter_after = datetime(2026, 12, 7, 23, 58, tzinfo=dmod.IST)
        self.assertEqual(dmod.mcx_shutdown_hhmm(winter_before), 2358)
        self.assertFalse(dmod.should_auto_shutdown(winter_before))
        self.assertTrue(dmod.should_auto_shutdown(winter_after))

        # Weekend & holiday guard
        sat = datetime(2026, 12, 5, 9, 5, tzinfo=dmod.IST)
        mon = datetime(2026, 12, 7, 9, 5, tzinfo=dmod.IST)
        res = InstrumentResolver()
        res._holidays.add(date(2026, 12, 7))
        self.assertFalse(dmod.is_trading_day(sat, res))
        self.assertFalse(dmod.is_trading_day(mon, res))
        self.assertTrue(
            dmod.is_trading_day(datetime(2026, 12, 8, 9, 5, tzinfo=dmod.IST), res)
        )

    def test_ast_zero_syntax_errors_across_all_modules(self) -> None:
        py_files = sorted(
            fp
            for fp in PKG_DIR.rglob("*.py")
            if not any(
                p in fp.parts for p in (".venv", "checkpoints", "__pycache__", "audit_tmp")
            )
        )
        self.assertGreaterEqual(len(py_files), 15)
        for fp in py_files:
            src = fp.read_text(encoding="utf-8")
            ast.parse(src, filename=str(fp))


class TestOpsUtilitiesAndProxy(unittest.TestCase):
    # =========================================================================
    # PHASE 1: RELIABILITY, FEED HARDENING, ESCAPING & LOCKFILE
    # =========================================================================
    def test_applescript_backslash_and_quote_escaping(self) -> None:
        captured = []
        with (
            tempfile.TemporaryDirectory() as td,
            patch.object(dmod.sys, "platform", "darwin"),
            patch.object(
                dmod,
                "spawn_detached_process",
                side_effect=lambda cmd: captured.append(cmd),
            ),
        ):
            dmod.send_desktop_alert(
                r'Title "A"',
                r'Path C:\test "quoted"',
                reports_dir=Path(td),
                notify_os=True,
            )
        self.assertEqual(len(captured), 1)
        script = captured[0][2]
        self.assertIn(r"C:\\test", script)
        self.assertIn("'quoted'", script)

    def test_singleton_lock_writes_pid_and_releases(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock_path = Path(td) / ".daemon.lock"
            lk = dmod.SingletonLock(lock_path)
            lk.acquire()
            try:
                self.assertTrue(lock_path.is_file())
                tokens = lock_path.read_text(encoding="utf-8").strip().split()
                self.assertTrue(tokens and tokens[0].isdigit())
                lk2 = dmod.SingletonLock(lock_path)
                with self.assertRaises(RuntimeError):
                    lk2.acquire()
            finally:
                lk.release()

    def test_core_config_dynamic_proxy_and_clock_helpers(self) -> None:
        self.assertEqual(cfg.STRATEGY_VERSION, "v4.4")
        self.assertTrue(cfg.DAEMON_STANDBY_24X7)
        self.assertEqual(cfg.MCX_CRUDE_MORNING_CAP_RS, 60_000.0)
        self.assertEqual(cfg.MCX_NATGAS_MORNING_CAP_RS, 20_000.0)
        # Token expiry countdown at 02:30 IST should be exactly 3600s
        t_before = datetime(2026, 12, 9, 2, 30, 0, tzinfo=clock.IST)
        self.assertEqual(clock.seconds_until_token_expiry(t_before), 3600)
        # At 03:35 IST next expiry is tomorrow 03:30 IST (23h 55m)
        t_after = datetime(2026, 12, 9, 3, 35, 0, tzinfo=clock.IST)
        self.assertEqual(
            clock.seconds_until_token_expiry(t_after), (23 * 3600) + (55 * 60)
        )



if __name__ == "__main__":
    unittest.main()
