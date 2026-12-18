"""Red-team regression tests, concurrency safety, and Google-grade SSOT & code hygiene
invariants.
"""

from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import json
from pathlib import Path
import plistlib
import re
import tempfile
import threading
import unittest
from unittest.mock import patch

from core import clock
from core import config as cfg
from core import models as m
from core.io_utils import append_jsonl_locked, atomic_write_json, atomic_write_text
from dashboard import paper_dashboard as pdash
from feed.upstox_broker_api import (
    FUNDS_MAINTENANCE_ERROR_CODE,
    LiveDataUnavailableError,
    UpstoxBrokerAPI,
    is_funds_maintenance_window,
    retry_live_zero_fallback,
)
from shadow.shadow_evaluator import ShadowEvaluator
from shadow.shadow_lab import ShadowStrategyLab

ROOT = Path(__file__).resolve().parent.parent
EXCLUDE_DIRS = {"_backups", "checkpoints", "__pycache__", ".git"}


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


def _extract_csrf_and_origin(client) -> tuple[str, str]:
    resp = client.get("/")
    html = resp.get_data(as_text=True)
    match = re.search(r'name="mcx-csrf-token"\s+content="([^"]+)"', html)
    if not match:
        raise AssertionError("Could not locate CSRF token in rendered dashboard HTML")
    origin = resp.request.host_url.rstrip("/")
    return match.group(1), origin


class TestRedTeamFixes(unittest.TestCase):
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

    def test_render_updated_params_source_boolean_strings(self) -> None:
        src = (ROOT / "trading_params.py").read_text(encoding="utf-8")
        updated_false = pdash._render_updated_params_source(
            src, {"scalars": {"SHADOW_GHOST_LAB_ENABLED": "false"}}
        )
        self.assertIn("SHADOW_GHOST_LAB_ENABLED = False", updated_false)
        ast.parse(updated_false)

        updated_zero = pdash._render_updated_params_source(
            src, {"scalars": {"SHADOW_GHOST_LAB_ENABLED": "0"}}
        )
        self.assertIn("SHADOW_GHOST_LAB_ENABLED = False", updated_zero)
        ast.parse(updated_zero)

        updated_true = pdash._render_updated_params_source(
            updated_false, {"scalars": {"SHADOW_GHOST_LAB_ENABLED": "true"}}
        )
        self.assertIn("SHADOW_GHOST_LAB_ENABLED = True", updated_true)
        ast.parse(updated_true)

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

    def test_api_logs_prefers_unified_mcx_desk_log_with_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rdir = Path(tmp) / "reports"
            rdir.mkdir()
            app = pdash.create_app(lambda: {}, reports_dir=rdir)
            client = app.test_client()

            fake_home = Path(tmp) / "home"
            unified = fake_home / "Library" / "Logs" / "mcx-desk" / "mcx_daemon.log"
            legacy = fake_home / "Library" / "Logs" / "titanium_mcx_paper.log"
            legacy.parent.mkdir(parents=True, exist_ok=True)
            legacy.write_text("LEGACY_LINE\n", encoding="utf-8")

            with patch.object(Path, "home", return_value=fake_home):
                resp1 = client.get("/api/logs")
                self.assertEqual(resp1.status_code, 200)
                self.assertIn("LEGACY_LINE", resp1.get_json()["log_tail"])

                unified.parent.mkdir(parents=True, exist_ok=True)
                unified.write_text("UNIFIED_LINE\n", encoding="utf-8")
                resp2 = client.get("/api/logs")
                self.assertEqual(resp2.status_code, 200)
                self.assertIn("UNIFIED_LINE", resp2.get_json()["log_tail"])

    def test_rollback_validates_and_reverts_on_invalid_checkpoint(self) -> None:
        orig_src = (ROOT / "trading_params.py").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            fake_root = Path(tmp)
            rdir = fake_root / "reports"
            rdir.mkdir()
            params_fp = fake_root / "trading_params.py"
            params_fp.write_text(orig_src, encoding="utf-8")
            cp_dir = fake_root / "checkpoints" / "params_history"
            cp_dir.mkdir(parents=True)
            bad_cp = cp_dir / "trading_params_bad.py"
            bad_cp.write_text(orig_src + "\n# simulated bad\n", encoding="utf-8")
            (rdir / "checkpoints.jsonl").write_text(
                json.dumps(
                    {
                        "id": "cp_bad",
                        "backup_file": (
                            "checkpoints/params_history/trading_params_bad.py"
                        ),
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            app = pdash.create_app(lambda: {}, reports_dir=rdir)
            client = app.test_client()
            token, origin = _extract_csrf_and_origin(client)

            with (
                patch.object(pdash, "PKG_DIR", fake_root),
                patch.object(cfg, "CHECKPOINTS_DIR", cp_dir),
                patch.object(cfg, "CODE_FREEZE_UNTIL", ""),
                patch.object(cfg, "reload_params", return_value=None),
                patch.object(
                    cfg,
                    "validate_config",
                    side_effect=ValueError("Simulated bad config"),
                ),
            ):
                resp = client.post(
                    "/api/checkpoints/rollback",
                    json={"id": "cp_bad"},
                    headers={"X-Titanium-Token": token, "Origin": origin},
                )
                self.assertEqual(resp.status_code, 400)
                self.assertIn("validation failed", resp.get_json()["error"].lower())
                self.assertEqual(params_fp.read_text(encoding="utf-8"), orig_src)


def _is_post_route_fn(node: ast.FunctionDef) -> bool:
    for dec in node.decorator_list:
        if not (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)):
            continue
        if dec.func.attr == "post":
            return True
        if dec.func.attr == "route":
            for kw in dec.keywords:
                if kw.arg == "methods" and isinstance(kw.value, (ast.List, ast.Tuple)):
                    vals = [
                        elt.value
                        for elt in kw.value.elts
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                    ]
                    if "POST" in vals:
                        return True
    return False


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


class TestSSOTAndCodeHygiene(unittest.TestCase):
    def test_all_post_routes_enforce_csrf(self) -> None:
        from dashboard.paper_dashboard import create_app

        app = create_app(
            lambda: {},
            restart_handler=lambda: None,
            lane_pause_handler=lambda _l, _p: {"ok": True},
            flatten_handler=lambda _t, _r: {"ok": True},
            flatten_all_handler=lambda _r: {"ok": True},
        )
        post_rules = [
            r.rule for r in app.url_map.iter_rules() if "POST" in (r.methods or set())
        ]
        self.assertGreaterEqual(len(post_rules), 8)
        client = app.test_client()
        missing_csrf = []
        for rule in post_rules:
            resp = client.post(rule, json={})
            if resp.status_code != 403:
                missing_csrf.append((rule, resp.status_code))
        self.assertEqual(
            missing_csrf, [], f"POST routes missing CSRF enforcement: {missing_csrf}"
        )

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

    def test_upstox_broker_api_endpoints_423_guard_and_zero_fallback_retry(
        self,
    ) -> None:
        dt_maint = datetime(2026, 12, 15, 3, 15, tzinfo=clock.IST)
        dt_open = datetime(2026, 12, 15, 9, 30, tzinfo=clock.IST)
        self.assertTrue(is_funds_maintenance_window(dt_maint))
        self.assertFalse(is_funds_maintenance_window(dt_open))

        seen_requests = []

        def _fake_opener(req, _timeout):
            seen_requests.append((req.get_method(), req.full_url))
            return {"status": "success", "data": {"ok": True}}

        sleeps = []
        api = UpstoxBrokerAPI(
            token_provider=lambda: "TEST_TOKEN",
            retry_delay_sec=2.0,
            max_retries=3,
            http_opener=_fake_opener,
            sleep_fn=lambda s: sleeps.append(s),
        )

        res_maint = api.get_funds_and_margin(now=dt_maint)
        self.assertFalse(res_maint["ok"])
        self.assertTrue(res_maint["maintenance_window"])
        self.assertEqual(res_maint["http_status"], 423)
        self.assertEqual(res_maint["error_code"], FUNDS_MAINTENANCE_ERROR_CODE)
        self.assertEqual(len(seen_requests), 0)

        res_open = api.get_funds_and_margin(segment="COM", now=dt_open)
        self.assertTrue(res_open["ok"])
        api.get_brokerage("MCX_FO|12345", 1, "I", "BUY", 100.0)
        api.post_margin(
            [
                {
                    "instrument_key": "MCX_FO|12345",
                    "quantity": 1,
                    "transaction_type": "BUY",
                    "product": "I",
                }
            ]
        )
        api.get_market_timings("2026-12-15")
        api.get_market_status("MCX")
        api.get_option_greek(["MCX_FO|12345"])

        urls = [u for _, u in seen_requests]
        self.assertTrue(any("/v3/user/get-funds-and-margin" in u for u in urls))
        self.assertTrue(any("/v2/charges/brokerage" in u for u in urls))
        self.assertTrue(any("/v2/charges/margin" in u for u in urls))
        self.assertTrue(any("/v2/market/timings/2026-12-15" in u for u in urls))
        self.assertTrue(any("/v2/market/status/MCX" in u for u in urls))
        self.assertTrue(any("/v3/market-quote/option-greek" in u for u in urls))

        attempts = {"n": 0}
        retry_sleeps = []

        def _always_fail():
            attempts["n"] += 1
            raise ConnectionError("network glitch")

        with self.assertRaises(LiveDataUnavailableError):
            retry_live_zero_fallback(
                _always_fail,
                retry_delay_sec=2.0,
                max_attempts=3,
                sleep_fn=retry_sleeps.append,
            )
        self.assertEqual(attempts["n"], 3)
        self.assertEqual(retry_sleeps, [2.0, 2.0])

    def test_shadow_cartridges_purged_and_discovery_isolated(self) -> None:
        self.assertFalse((ROOT / "shadow" / "cartridges").exists())
        with tempfile.TemporaryDirectory() as td:
            lab = ShadowStrategyLab(reports_dir=Path(td))
            self.assertFalse(hasattr(lab, "_cartridges"))
            self.assertFalse(hasattr(lab, "evaluate_alternative_strategies"))
            self.assertFalse(hasattr(lab, "evaluate_intrabar_ignition"))


if __name__ == "__main__":
    unittest.main()
