"""v4.4 Config, Static Hygiene, Package DAG, UI Parity & Ops Validation Suite (0->100 & 100->0)."""

from __future__ import annotations

import ast
import copy
import plistlib
import re
import types
import unittest
from pathlib import Path

from core import config as cfg
from dashboard.analytics import FILTER_DISPLAY
import trading_params as tp

ROOT = Path(__file__).resolve().parent.parent
PROD_DIRS = (".", "core", "feed", "strategy", "execution", "shadow", "dashboard")
PB2_SKIP = {"MarketDataFeed_pb2.py"}

# Strict 1-way package DAG (lower layers may never import higher layers)
ALLOWED_IMPORTS = {
    "trading_params": set(),
    "core": {"trading_params", "core"},
    "feed": {"trading_params", "core", "feed"},
    "execution": {"trading_params", "core", "execution"},
    "shadow": {"trading_params", "core", "feed", "execution", "shadow"},
    "strategy": {"trading_params", "core", "feed", "execution", "shadow", "strategy"},
    "dashboard": {
        "trading_params",
        "core",
        "feed",
        "execution",
        "shadow",
        "dashboard",
    },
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
            if fp.name in PB2_SKIP:
                continue
            out.append(fp)
    return out


class TestV44ConfigAndValidators(unittest.TestCase):
    def test_v44_ssot_invariants(self) -> None:
        self.assertEqual(cfg.STRATEGY_VERSION, "v4.4")
        self.assertTrue(cfg.PAPER_ONLY_LOCK)
        self.assertEqual(cfg.EXECUTION_MODE, "PAPER")
        self.assertFalse(hasattr(tp, "ARMED_INTRABAR_ENABLED"))
        self.assertAlmostEqual(cfg.MAX_ENTRY_OPT_DRIFT_5M_R, 0.85)
        self.assertAlmostEqual(cfg.SPRD_TIGHT_SHADOW_100_PCT, 0.010)
        self.assertAlmostEqual(cfg.SPRD_TIGHT_SHADOW_150_PCT, 0.015)

        for pk, prof in cfg.PROFILES.items():
            self.assertTrue(prof.paper_only, f"{pk} must remain paper_only")
            self.assertEqual(prof.post_loss_cooldown_bars, 1, f"{pk} post-loss cooldown")
            self.assertEqual(prof.post_win_cooldown_bars, 0, f"{pk} post-win cooldown")
            self.assertEqual(prof.max_opt_ltt_age_sec, 60.0, f"{pk} max_opt_ltt_age_sec")
            self.assertEqual(prof.signal_timeframe_min, 5, f"{pk} signal_timeframe_min")

        # Validate filter governance modes
        self.assertEqual(cfg.FILTER_ACTION["EVAPORATING_BID"], "LIVE")
        self.assertEqual(cfg.FILTER_ACTION["OPT_BELOW_ATP"], "LIVE")
        self.assertEqual(cfg.FILTER_ACTION["EXHAUSTION_EXTENDED"], "LIVE")
        self.assertEqual(cfg.FILTER_ACTION["IV_SPIKE_PRE5M"], "SHADOW")
        self.assertEqual(cfg.FILTER_ACTION["LOW_PRE_ENTRY_DRIFT"], "SHADOW")
        self.assertEqual(cfg.FILTER_ACTION["COUNTER_NIFTY_WEAK_RS"], "SHADOW")
        self.assertEqual(cfg.FILTER_ACTION["SPRD_TIGHT_SHADOW"], "SHADOW")
        self.assertEqual(
            cfg.filter_action("EVAPORATING_BID", "NATGASMINI"), "OFF"
        )
        self.assertEqual(
            cfg.filter_action("OPT_BELOW_ATP", "NSE_STOCK"), "SHADOW"
        )
        self.assertEqual(cfg.filter_action("EVAPORATING_BID", "CRUDEOIL"), "LIVE")

        # Startup validator must pass cleanly on live config
        cfg.validate_config(check_env_exists=False)

    def test_filter_action_display_parity(self) -> None:
        # Forward (0->100): every FILTER_ACTION key has a human display label
        missing_display = set(cfg.FILTER_ACTION.keys()) - set(FILTER_DISPLAY.keys())
        self.assertEqual(missing_display, set(), f"Missing FILTER_DISPLAY: {missing_display}")
        # Reverse (100->0): no stale FILTER_DISPLAY keys absent from FILTER_ACTION
        extra_display = set(FILTER_DISPLAY.keys()) - set(cfg.FILTER_ACTION.keys())
        self.assertEqual(extra_display, set(), f"Stale FILTER_DISPLAY: {extra_display}")
        # Per-profile overrides only reference valid FILTER_ACTION keys
        for pk, ovs in cfg.FILTER_ACTION_BY_PROFILE.items():
            self.assertIn(pk, cfg.PROFILES)
            unknown = set(ovs.keys()) - set(cfg.FILTER_ACTION.keys())
            self.assertEqual(unknown, set(), f"Unknown override keys in {pk}: {unknown}")

    def test_validator_rejects_invalid_tight_spread_and_cooldowns(self) -> None:
        bad_pm = types.SimpleNamespace(**{k: getattr(tp, k) for k in dir(tp) if k.isupper()})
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

    def test_validator_rejects_live_mode_and_port_8500(self) -> None:
        with self.assertRaises(cfg.ConfigValidationError):
            cfg.validate_config(execution_mode="LIVE", check_env_exists=False)
        with self.assertRaises(cfg.ConfigValidationError):
            cfg.validate_config(dashboard_port=8500, check_env_exists=False)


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
        stale_v43: list[str] = []

        for fp in _iter_prod_py_files():
            rel = fp.relative_to(ROOT).as_posix()
            src = fp.read_text(encoding="utf-8")
            if "v4.3" in src:
                stale_v43.append(rel)
            tree = ast.parse(src, filename=rel)

            # Check bare except & mutable default arguments
            for node in ast.walk(tree):
                if isinstance(node, ast.ExceptHandler) and node.type is None:
                    bare_excepts.append(f"{rel}:{node.lineno}")
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for default in list(node.args.defaults) + [
                        d for d in node.args.kw_defaults if d is not None
                    ]:
                        if isinstance(default, (ast.List, ast.Dict, ast.Set)):
                            mutable_defaults.append(f"{rel}:{node.lineno}:{node.name}")

            # Check top-level unused imports
            imported: list[tuple[str, int]] = []
            for stmt in tree.body:
                if isinstance(stmt, ast.Import):
                    for alias in stmt.names:
                        bound = alias.asname or alias.name.split(".")[0]
                        imported.append((bound, stmt.lineno))
                elif isinstance(stmt, ast.ImportFrom):
                    if stmt.module == "__future__":
                        continue
                    for alias in stmt.names:
                        if alias.name == "*":
                            continue
                        bound = alias.asname or alias.name
                        imported.append((bound, stmt.lineno))

            used_names: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Name):
                    used_names.add(node.id)
                elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                    # String annotations (PEP 563 / forward refs)
                    for tok in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", node.value):
                        used_names.add(tok)

            for name, lineno in imported:
                if name not in used_names:
                    unused_imports.append(f"{rel}:{lineno}:{name}")

        self.assertEqual(bare_excepts, [], f"Bare except found: {bare_excepts}")
        self.assertEqual(mutable_defaults, [], f"Mutable defaults found: {mutable_defaults}")
        self.assertEqual(unused_imports, [], f"Unused imports found: {unused_imports}")
        self.assertEqual(stale_v43, [], f"Stale v4.3 references found: {stale_v43}")

    def test_js_flask_route_and_html_dom_parity(self) -> None:
        dash_py = (ROOT / "dashboard" / "paper_dashboard.py").read_text(encoding="utf-8")
        flask_routes = set(re.findall(r'"(/[^"]+)"', dash_py))
        # Normalize dynamic route prefix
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
        html_ids = set(re.findall(r'\bid=["\']([^"\']+)["\']', html_src))
        # Also include IDs dynamically constructed in JS innerHTML templates
        dyn_ids = set(re.findall(r'id=["\']([a-zA-Z0-9_-]+)["\']', js_src))
        all_known_ids = html_ids | dyn_ids
        js_dom_ids = set(re.findall(r"getElementById\(['\"]([a-zA-Z0-9_-]+)['\"]\)", js_src))
        missing_dom = sorted(js_dom_ids - all_known_ids)
        self.assertEqual(missing_dom, [], f"JS getElementById missing from HTML: {missing_dom}")

    def test_ops_plist_valid_and_paper_only(self) -> None:
        plist_path = ROOT / "ops" / "com.titanium.mcx.paper.plist"
        self.assertTrue(plist_path.is_file(), "LaunchAgent plist missing")
        with plist_path.open("rb") as fh:
            pl = plistlib.load(fh)
        self.assertEqual(pl.get("Label"), "com.titanium.mcx.paper")
        env = pl.get("EnvironmentVariables") or {}
        self.assertEqual(env.get("EXPANSION_EXECUTION_MODE", "PAPER"), "PAPER")
        prog_args = pl.get("ProgramArguments") or []
        self.assertTrue(any("daemon.py" in str(a) for a in prog_args))

    def test_node_map_matches_live_inventory(self) -> None:
        nm = (ROOT / "NODE_MAP.md").read_text(encoding="utf-8")
        missing: list[str] = []
        for fp in _iter_prod_py_files():
            rel = fp.relative_to(ROOT).as_posix()
            if f"`{rel}`" not in nm:
                missing.append(rel)
        for tf in sorted((ROOT / "tests").glob("test_*.py")):
            rel = tf.relative_to(ROOT).as_posix()
            if f"`{rel}`" not in nm:
                missing.append(rel)
        self.assertEqual(missing, [], f"Files missing from NODE_MAP.md: {missing}")


if __name__ == "__main__":
    unittest.main()
