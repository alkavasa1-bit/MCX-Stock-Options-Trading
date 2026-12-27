"""v4.7 Config, Static Hygiene, Package DAG, UI Parity & Ops Validation Suite."""

from __future__ import annotations

import ast
import copy
from pathlib import Path
import plistlib
import re
import types
import unittest
from unittest.mock import patch

from core import config as cfg
from dashboard.analytics import FILTER_DISPLAY
import trading_params as tp

ROOT = Path(__file__).resolve().parent.parent
PROD_DIRS = (".", "core", "feed", "strategy", "execution", "shadow", "dashboard")
PB2_SKIP = {"MarketDataFeed_pb2.py"}

ALLOWED_IMPORTS = {
    "trading_params": set(),
    "core": {"trading_params", "core"},
    "feed": {"trading_params", "core", "feed"},
    "execution": {"trading_params", "core", "execution"},
    "shadow": {"trading_params", "core", "feed", "execution", "shadow"},
    "strategy": {"trading_params", "core", "feed", "execution", "shadow", "strategy"},
    "dashboard": {"trading_params", "core", "feed", "execution", "shadow", "dashboard"},
    "daemon": {
        "trading_params",
        "core",
        "feed",
        "execution",
        "shadow",
        "strategy",
        "dashboard",
    },
}


def _iter_prod_py_files() -> list[Path]:
    out: list[Path] = []
    for sub in PROD_DIRS:
        base = ROOT if sub == "." else (ROOT / sub)
        if not base.is_dir():
            continue
        for fp in sorted(base.glob("*.py")):
            if fp.name not in PB2_SKIP:
                out.append(fp)
    return out


class TestConfigAndValidators(unittest.TestCase):
    def test_structural_ssot_invariants(self) -> None:
        """Checks paper-only structural purge, ladder monotonicity, setup routing parity, and startup validation."""
        self.assertEqual(cfg.STRATEGY_VERSION, "v4.7")
        self.assertLess(cfg.SPRD_TIGHT_SHADOW_100_PCT, cfg.SPRD_TIGHT_SHADOW_150_PCT)
        self.assertEqual(set(cfg.SYMBOL_ALLOWED_SETUPS.keys()), set(cfg.STOCK_UNIVERSE))

        # Structural paper-only invariant: zero live order/margin/mode scaffolding in prod or ops
        forbidden_live_tokens = (
            "PAPER_ONLY_LOCK",
            "EXECUTION_MODE",
            "EXPANSION_EXECUTION_MODE",
            "EXPANSION_LIVE_BROKER_CHECKS",
            "post_margin",
            "get_funds_and_margin",
            "PATH_V2_MARGIN",
            "PATH_V3_FUNDS",
            "check_pre_trade_margin_and_greeks",
            "/v2/order/",
            "/v3/order/",
        )
        for fp in (*_iter_prod_py_files(), ROOT / "ops" / "com.titanium.mcx.paper.plist", ROOT / "ops" / "start_detached.sh"):
            src = fp.read_text(encoding="utf-8", errors="ignore")
            for tok in forbidden_live_tokens:
                self.assertNotIn(tok, src, f"Forbidden live-scaffold token {tok!r} in {fp.relative_to(ROOT)}")

        # Structural R-rung & exit SSOT invariant: zero zombie rungs or dead exit reasons in prod/JS
        forbidden_exit_tokens = (
            "RUNG_05",
            "RUNG_15",
            "RUNG_25",
            "RUNG_275",
            "STAGE2_OFI_LOCK",
            "EXIT_GREEN_SHIELD",
            "EXIT_STALL_TIME",
            "EXIT_OFI_SHIELD",
            "EXIT_OFI_PROFIT_LOCK",
            "apply_dynamic_ofi_floor_to_pos",
            "compute_dynamic_microstructure_floor",
        )
        for fp in (*_iter_prod_py_files(), ROOT / "dashboard" / "static" / "mcx_dashboard.js"):
            src = fp.read_text(encoding="utf-8", errors="ignore")
            for tok in forbidden_exit_tokens:
                self.assertNotIn(tok, src, f"Forbidden zombie exit token {tok!r} in {fp.relative_to(ROOT)}")

        for pk, prof in cfg.PROFILES.items():
            self.assertEqual(prof.signal_timeframe_min, 5, f"{pk} signal_timeframe_min")
            # Strictly monotonic 4-stage R-ladder: R0.3 -> R1 -> R2 -> R3
            arms = [
                prof.rung03_arm_r,
                prof.rung1_arm_r,
                prof.rung2_arm_r,
                prof.rung3_target_r,
            ]
            self.assertEqual(arms, sorted(set(arms)), f"{pk} non-monotonic rung arms")
            self.assertLess(prof.rung03_floor_r, 0.0, f"{pk} R0.3 floor must be negative")
            self.assertLess(prof.rung1_floor_r, prof.rung1_arm_r, f"{pk} R1 floor must be < R1 arm")
            self.assertLess(prof.rung2_floor_r, prof.rung2_arm_r, f"{pk} R2 floor must be < R2 arm")
            self.assertLess(prof.rung1_floor_r, prof.rung2_floor_r, f"{pk} R1 floor must be < R2 floor")

        cfg.validate_config(check_env_exists=False)

    def test_filter_action_display_parity(self) -> None:
        self.assertEqual(set(cfg.FILTER_ACTION.keys()), set(FILTER_DISPLAY.keys()))
        for pk, ovs in cfg.FILTER_ACTION_BY_PROFILE.items():
            self.assertIn(pk, cfg.PROFILES)
            self.assertTrue(set(ovs.keys()).issubset(set(cfg.FILTER_ACTION.keys())))

    def test_validator_rejects_unsafe_configs(self) -> None:
        with self.assertRaises(cfg.ConfigValidationError):
            cfg.validate_config(dashboard_port=8500, check_env_exists=False)

        bad_pm = types.SimpleNamespace(
            **{k: getattr(tp, k) for k in dir(tp) if k.isupper()}
        )
        bad_pm.SPRD_TIGHT_SHADOW_100_PCT = 0.020
        bad_pm.SPRD_TIGHT_SHADOW_150_PCT = 0.015
        with self.assertRaises(cfg.ConfigValidationError):
            cfg.validate_config(params_mod=bad_pm, check_env_exists=False)

        bad_profs = copy.deepcopy(cfg.PROFILES)
        crude_dict = dict(tp.PROFILE_CONFIGS["CRUDEOIL"])
        crude_dict["post_loss_cooldown_bars"] = -1
        bad_profs["CRUDEOIL"] = cfg.AssetProfile(**crude_dict)
        with self.assertRaises(cfg.ConfigValidationError):
            cfg.validate_config(profiles=bad_profs, check_env_exists=False)

        crude_dict["post_loss_cooldown_bars"] = 1
        crude_dict["max_opt_ltt_age_sec"] = 0.0
        bad_profs["CRUDEOIL"] = cfg.AssetProfile(**crude_dict)
        with self.assertRaises(cfg.ConfigValidationError):
            cfg.validate_config(profiles=bad_profs, check_env_exists=False)

        bad_lots = dict(tp.FIXED_LOTS_BY_SYMBOL)
        bad_lots["CRUDEOIL"] = True  # bool is a subclass of int; must be rejected
        with patch.object(tp, "FIXED_LOTS_BY_SYMBOL", bad_lots):
            with self.assertRaises(cfg.ConfigValidationError):
                cfg.validate_config(check_env_exists=False)


class TestStaticHygieneAndArchitecture(unittest.TestCase):
    def test_strict_one_way_package_dag(self) -> None:
        local_roots = set(ALLOWED_IMPORTS.keys())
        violations: list[str] = []
        for fp in _iter_prod_py_files():
            rel = fp.relative_to(ROOT)
            layer = rel.parts[0] if len(rel.parts) > 1 else rel.stem
            allowed = ALLOWED_IMPORTS.get(layer)
            if allowed is None:
                continue
            tree = ast.parse(fp.read_text(encoding="utf-8"), filename=str(rel))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        if top in local_roots and top not in allowed:
                            violations.append(f"{rel}:{node.lineno} imports {top}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    top = node.module.split(".")[0]
                    if top in local_roots and top not in allowed:
                        violations.append(f"{rel}:{node.lineno} imports from {top}")
        self.assertEqual(violations, [], f"DAG violations: {violations}")

    def test_zero_ast_hygiene_defects(self) -> None:
        bare_excepts: list[str] = []
        mutable_defaults: list[str] = []
        unused_imports: list[str] = []

        for fp in _iter_prod_py_files():
            rel = fp.relative_to(ROOT).as_posix()
            src = fp.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=rel)

            for node in ast.walk(tree):
                if isinstance(node, ast.ExceptHandler) and node.type is None:
                    bare_excepts.append(f"{rel}:{node.lineno}")
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for default in list(node.args.defaults) + [
                        d for d in node.args.kw_defaults if d is not None
                    ]:
                        if isinstance(default, (ast.List, ast.Dict, ast.Set)):
                            mutable_defaults.append(f"{rel}:{node.lineno}:{node.name}")

            imported: list[tuple[str, int]] = []
            for stmt in tree.body:
                if isinstance(stmt, ast.Import):
                    for alias in stmt.names:
                        imported.append((alias.asname or alias.name.split(".")[0], stmt.lineno))
                elif isinstance(stmt, ast.ImportFrom) and stmt.module != "__future__":
                    for alias in stmt.names:
                        if alias.name != "*":
                            imported.append((alias.asname or alias.name, stmt.lineno))

            used_names: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Name):
                    used_names.add(node.id)
                elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                    used_names.update(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", node.value))

            for name, lineno in imported:
                if name not in used_names:
                    unused_imports.append(f"{rel}:{lineno}:{name}")

        self.assertEqual(bare_excepts, [], f"Bare except found: {bare_excepts}")
        self.assertEqual(mutable_defaults, [], f"Mutable defaults found: {mutable_defaults}")
        self.assertEqual(unused_imports, [], f"Unused imports found: {unused_imports}")

    def test_js_flask_route_and_html_dom_parity(self) -> None:
        dash_py = (ROOT / "dashboard" / "paper_dashboard.py").read_text(encoding="utf-8")
        flask_routes = set(re.findall(r'"(/[^"]+)"', dash_py))
        flask_prefixes = {r.split("<")[0] for r in flask_routes if "<" in r}

        js_src = "\n".join(
            (ROOT / "dashboard" / "static" / fn).read_text(encoding="utf-8")
            for fn in ("mcx_helpers.js", "mcx_dashboard.js")
        )
        js_api_calls = set(re.findall(r"['\"`](/api/[a-zA-Z0-9_./-]+)", js_src))
        missing_routes = [
            r
            for r in sorted(js_api_calls)
            if r not in flask_routes and not any(r.startswith(p) for p in flask_prefixes)
        ]
        self.assertEqual(missing_routes, [], f"JS routes missing in Flask: {missing_routes}")

        html_src = (ROOT / "dashboard" / "templates" / "mcx_dashboard.html").read_text(
            encoding="utf-8"
        )
        all_known_ids = set(re.findall(r'\bid=["\']([^"\']+)["\']', html_src)) | set(
            re.findall(r'id=["\']([a-zA-Z0-9_-]+)["\']', js_src)
        )
        js_dom_ids = set(re.findall(r"getElementById\(['\"]([a-zA-Z0-9_-]+)['\"]\)", js_src))
        self.assertEqual(sorted(js_dom_ids - all_known_ids), [])

    def test_ops_plist_and_node_map_parity(self) -> None:
        plist_path = ROOT / "ops" / "com.titanium.mcx.paper.plist"
        with plist_path.open("rb") as fh:
            pl = plistlib.load(fh)
        self.assertEqual(pl.get("Label"), "com.titanium.mcx.paper")
        self.assertNotIn("EXPANSION_EXECUTION_MODE", pl.get("EnvironmentVariables") or {})
        self.assertTrue(any("daemon.py" in str(a) for a in (pl.get("ProgramArguments") or [])))

        nm = (ROOT / "NODE_MAP.md").read_text(encoding="utf-8")
        missing = [
            fp.relative_to(ROOT).as_posix()
            for fp in (*_iter_prod_py_files(), *sorted((ROOT / "tests").glob("*.py")))
            if f"`{fp.relative_to(ROOT).as_posix()}`" not in nm
        ]
        self.assertEqual(missing, [], f"Files missing from NODE_MAP.md: {missing}")

        # Verify Section 4 documented local deps match actual AST imports for every prod module
        local_roots = set(ALLOWED_IMPORTS.keys())
        doc_deps: dict[str, set[str]] = {}
        for m in re.finditer(r"^- \*\*`([^`]+\.py)`\*\* — deps: ([^\n]+)$", nm, re.M):
            mod_path = m.group(1)
            raw_deps = re.sub(r"\s*\([^)]*\)\s*$", "", m.group(2).strip())
            if raw_deps == "none":
                doc_deps[mod_path] = set()
            else:
                doc_deps[mod_path] = set(re.findall(r"`([^`]+)`", raw_deps))

        dep_mismatches: list[str] = []
        for fp in _iter_prod_py_files():
            rel = fp.relative_to(ROOT).as_posix()
            self.assertIn(rel, doc_deps, f"{rel} missing deps entry in NODE_MAP.md §4")
            tree = ast.parse(fp.read_text(encoding="utf-8"), filename=rel)
            actual: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.split(".")[0] in local_roots:
                            actual.add(alias.name)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    parts = node.module.split(".")
                    if parts[0] in local_roots:
                        actual.add(".".join(parts[:2]) if len(parts) >= 2 else parts[0])
            if actual != doc_deps[rel]:
                dep_mismatches.append(
                    f"{rel}: doc={sorted(doc_deps[rel])} actual={sorted(actual)}"
                )
        self.assertEqual(dep_mismatches, [], f"NODE_MAP.md §4 dep drift: {dep_mismatches}")

    def test_phase3_no_ofi_shield_armed_and_dumb_glass_js(self) -> None:
        offenders = []
        for fp in _iter_prod_py_files():
            src = fp.read_text(encoding="utf-8")
            for idx, ln in enumerate(src.splitlines(), 1):
                if "ofi_shield_armed" in ln and 'pop("ofi_shield_armed"' not in ln:
                    offenders.append(f"{fp.relative_to(ROOT)}:{idx}")
        self.assertEqual(offenders, [], f"Dead ofi_shield_armed references found: {offenders}")

        js_src = (ROOT / "dashboard" / "static" / "mcx_dashboard.js").read_text(encoding="utf-8")
        forbidden_js_math = (
            "(entry - sl) * units",
            "mfeR * riskPts * qty",
            "(netR / mfeR) * 100",
            "(Number(o.net_r) / mfeR) * 100",
            "(Number(t.net_r) / mfeR) * 100",
            "(nr / mfeR) * 100",
            "(nr / mfe) * 100",
        )
        for pat in forbidden_js_math:
            self.assertNotIn(pat, js_src, f"Client-side math must be backend-owned: {pat}")


if __name__ == "__main__":
    unittest.main()
