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
        """Checks safety locks, ladder monotonicity, setup routing parity, and startup validation."""
        self.assertEqual(cfg.STRATEGY_VERSION, "v4.7")
        self.assertTrue(cfg.PAPER_ONLY_LOCK)
        self.assertEqual(cfg.EXECUTION_MODE, "PAPER")
        self.assertLess(cfg.SPRD_TIGHT_SHADOW_100_PCT, cfg.SPRD_TIGHT_SHADOW_150_PCT)
        self.assertEqual(set(cfg.SYMBOL_ALLOWED_SETUPS.keys()), set(cfg.STOCK_UNIVERSE))

        for pk, prof in cfg.PROFILES.items():
            self.assertTrue(prof.paper_only, f"{pk} must remain paper_only")
            self.assertEqual(prof.signal_timeframe_min, 5, f"{pk} signal_timeframe_min")
            # Strictly monotonic R-ladder arms & floors
            arms = [
                prof.rung1_arm_r,
                prof.rung15_arm_r,
                prof.rung2_arm_r,
                prof.rung25_arm_r,
                prof.rung275_arm_r,
                prof.rung3_target_r,
            ]
            self.assertEqual(arms, sorted(set(arms)), f"{pk} non-monotonic rung arms")
            for arm, flr in (
                (prof.rung1_arm_r, prof.rung1_floor_r),
                (prof.rung15_arm_r, prof.rung15_floor_r),
                (prof.rung2_arm_r, prof.rung2_floor_r),
                (prof.rung25_arm_r, prof.rung25_floor_r),
                (prof.rung275_arm_r, prof.rung275_floor_r),
            ):
                self.assertLess(flr, arm, f"{pk} floor {flr} must be < arm {arm}")

        cfg.validate_config(check_env_exists=False)

    def test_filter_action_display_parity(self) -> None:
        self.assertEqual(set(cfg.FILTER_ACTION.keys()), set(FILTER_DISPLAY.keys()))
        for pk, ovs in cfg.FILTER_ACTION_BY_PROFILE.items():
            self.assertIn(pk, cfg.PROFILES)
            self.assertTrue(set(ovs.keys()).issubset(set(cfg.FILTER_ACTION.keys())))

    def test_validator_rejects_unsafe_configs(self) -> None:
        with self.assertRaises(cfg.ConfigValidationError):
            cfg.validate_config(execution_mode="LIVE", check_env_exists=False)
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
        self.assertEqual((pl.get("EnvironmentVariables") or {}).get("EXPANSION_EXECUTION_MODE", "PAPER"), "PAPER")
        self.assertTrue(any("daemon.py" in str(a) for a in (pl.get("ProgramArguments") or [])))

        nm = (ROOT / "NODE_MAP.md").read_text(encoding="utf-8")
        missing = [
            fp.relative_to(ROOT).as_posix()
            for fp in (*_iter_prod_py_files(), *sorted((ROOT / "tests").glob("test_*.py")))
            if f"`{fp.relative_to(ROOT).as_posix()}`" not in nm
        ]
        self.assertEqual(missing, [], f"Files missing from NODE_MAP.md: {missing}")


if __name__ == "__main__":
    unittest.main()
