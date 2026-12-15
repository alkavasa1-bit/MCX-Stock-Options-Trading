"""Red-team regression tests, concurrency safety, and Google-grade SSOT & code hygiene invariants."""
from __future__ import annotations

import ast
from datetime import datetime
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
from dashboard import paper_dashboard as pdash
from shadow.shadow_evaluator import ShadowEvaluator

ROOT = Path(__file__).resolve().parent.parent
EXCLUDE_DIRS = {"_backups", "checkpoints", "__pycache__", ".git", "mcx-neon-bundle"}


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
                ln for ln in (Path(tmp) / "shadow_trades.jsonl").read_text(encoding="utf-8").splitlines()
                if ln.strip()
            ]
            self.assertEqual(len(lines), 8)
            parsed_ids = {json.loads(ln)["trade_id"] for ln in lines}
            self.assertEqual(len(parsed_ids), 8)
            state = json.loads((Path(tmp) / "pending_exit_variants.json").read_text(encoding="utf-8"))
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
        self.assertTrue(str(pl["StandardOutPath"]).endswith("Library/Logs/mcx-desk/mcx_daemon.log"))
        self.assertTrue(str(pl["StandardErrorPath"]).endswith("Library/Logs/mcx-desk/mcx_daemon_err.log"))

        installer = (ROOT / "ops" / "install_launchagent.sh").read_text(encoding="utf-8")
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
                json.dumps({"id": "cp_bad", "backup_file": "checkpoints/params_history/trading_params_bad.py"}) + "\n",
                encoding="utf-8",
            )

            app = pdash.create_app(lambda: {}, reports_dir=rdir)
            client = app.test_client()
            token, origin = _extract_csrf_and_origin(client)

            with (
                patch.object(pdash, "ROOT_DIR", fake_root),
                patch.object(cfg, "CODE_FREEZE_UNTIL", ""),
                patch.object(cfg, "reload_params", return_value=None),
                patch.object(cfg, "validate_config", side_effect=ValueError("Simulated bad config")),
            ):
                resp = client.post(
                    "/api/checkpoints/rollback",
                    json={"id": "cp_bad"},
                    headers={"X-Titanium-Token": token, "Origin": origin},
                )
                self.assertEqual(resp.status_code, 400)
                self.assertIn("validation failed", resp.get_json()["error"].lower())
                self.assertEqual(params_fp.read_text(encoding="utf-8"), orig_src)


class TestSSOTAndCodeHygiene(unittest.TestCase):
    def test_all_post_routes_enforce_csrf(self) -> None:
        src = (ROOT / "dashboard" / "paper_dashboard.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        post_handlers: list[str] = []
        missing_csrf: list[str] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef):
                continue
            is_post = False
            for dec in node.decorator_list:
                if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute):
                    if dec.func.attr == "post":
                        is_post = True
                    elif dec.func.attr == "route":
                        for kw in dec.keywords:
                            if kw.arg == "methods" and isinstance(kw.value, (ast.List, ast.Tuple)):
                                vals = [
                                    elt.value for elt in kw.value.elts
                                    if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                                ]
                                if "POST" in vals:
                                    is_post = True
            if is_post:
                post_handlers.append(node.name)
                calls = [
                    n.func.id for n in ast.walk(node)
                    if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                ]
                if "_check_csrf" not in calls:
                    missing_csrf.append(node.name)
        self.assertGreaterEqual(len(post_handlers), 9)
        self.assertEqual(missing_csrf, [], f"POST routes missing _check_csrf: {missing_csrf}")

    def test_frontend_routes_and_dom_ids_exist(self) -> None:
        py_src = (ROOT / "dashboard" / "paper_dashboard.py").read_text(encoding="utf-8")
        js_src = (ROOT / "dashboard" / "static" / "mcx_dashboard.js").read_text(encoding="utf-8")
        html_src = (ROOT / "dashboard" / "templates" / "mcx_dashboard.html").read_text(encoding="utf-8")

        flask_routes = set(re.findall(r'@app\.(?:get|post|route)\("([^"]+)"', py_src))
        flask_prefixes = {r.split("/<")[0] for r in flask_routes}
        js_api_paths = {
            p.split("?")[0].rstrip("/")
            for p in re.findall(r'["\'`](/api/[a-zA-Z0-9_/\-]+)', js_src)
        }
        missing_routes = [
            p for p in sorted(js_api_paths)
            if p not in flask_routes and p not in flask_prefixes
        ]
        self.assertEqual(missing_routes, [], f"JS calls missing Flask routes: {missing_routes}")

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
                if isinstance(node, ast.ExceptHandler) and node.type is None:
                    defects.append(f"BARE_EXCEPT {rel}:{node.lineno}")
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for d in list(node.args.defaults) + [x for x in node.args.kw_defaults if x is not None]:
                        if isinstance(d, (ast.List, ast.Dict, ast.Set)):
                            defects.append(f"MUTABLE_DEFAULT {rel}:{node.lineno}:{node.name}")
                if isinstance(node, ast.Dict):
                    seen_keys = set()
                    for k in node.keys:
                        if isinstance(k, ast.Constant):
                            key_sig = (type(k.value), k.value)
                            if key_sig in seen_keys:
                                defects.append(f"DUP_DICT_KEY {rel}:{node.lineno}:{k.value!r}")
                            seen_keys.add(key_sig)
                if isinstance(node, ast.Compare):
                    for op, comp in zip(node.ops, node.comparators):
                        if isinstance(op, (ast.Eq, ast.NotEq)) and isinstance(comp, ast.Constant) and comp.value is None:
                            defects.append(f"EQ_NONE {rel}:{node.lineno}")
                if isinstance(node, ast.JoinedStr) and id(node) not in fmt_specs:
                    if not any(isinstance(v, ast.FormattedValue) for v in node.values):
                        defects.append(f"EMPTY_FSTRING {rel}:{node.lineno}")
                if not rel.startswith("tests/") and isinstance(node, ast.Call):
                    if isinstance(node.func, ast.Name) and node.func.id in {"eval", "exec"}:
                        defects.append(f"DANGEROUS_CALL {rel}:{node.lineno}:{node.func.id}")
                    if isinstance(node.func, ast.Attribute) and node.func.attr == "loads":
                        if isinstance(node.func.value, ast.Name) and node.func.value.id == "pickle":
                            defects.append(f"UNSAFE_PICKLE {rel}:{node.lineno}")

        self.assertEqual(defects, [], f"Static hygiene defects found: {defects}")

    def test_ssot_bundle_matches_live_codebase(self) -> None:
        bdir = ROOT / "mcx-neon-bundle"
        ast_data = json.loads((bdir / "mcx-ast-and-schemas.json").read_text(encoding="utf-8"))
        bundle_files = set(ast_data.get("python_files", []))
        self.assertFalse(any(f.startswith("_backups/") for f in bundle_files), "Stale _backups/ in AST bundle")

        expected_active = {
            str(p.relative_to(ROOT))
            for p in ROOT.rglob("*.py")
            if not any(part in EXCLUDE_DIRS or part.startswith(".venv") for part in p.relative_to(ROOT).parts)
        }
        missing_from_bundle = sorted(expected_active - bundle_files)
        self.assertEqual(missing_from_bundle, [], f"Active .py files missing from mcx-ast-and-schemas.json: {missing_from_bundle}")

        blueprint = (bdir / "mcx-blueprint-and-audit.md").read_text(encoding="utf-8")
        graph = (bdir / "mcx-graph.html").read_text(encoding="utf-8")
        self.assertNotIn("scripts/mcx_monitor.py", blueprint)
        self.assertNotIn("scripts/mcx_monitor.py", graph)
        for mod in ("core/io_utils.py", "feed/upstox_broker_api.py", "shadow/cartridges/__init__.py"):
            self.assertIn(mod, blueprint)
            self.assertIn(mod, graph)


if __name__ == "__main__":
    unittest.main()
