"""Dynamic SSOT Config Loader & Startup Validator for MCX & NSE Stock Options Desk
(v4.9 Paper Data-Collection Mode).

All editable trading parameters live strictly in root `trading_params.py`. This module
dynamically exposes every constant from `trading_params.py` via `__getattr__` so adding
or changing any parameter is always a 1-file edit with zero duplicate re-exports.
"""

from __future__ import annotations

import importlib.util
import itertools
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import trading_params as tp

PKG_DIR = Path(__file__).resolve().parent.parent
TITANIUM_CORE_DIR = Path(os.getenv("TITANIUM_CORE_DIR", str(PKG_DIR)))


def _has_upstox_token_key(path: Path) -> bool:
    try:
        for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key = line.split("=", 1)[0].strip()
            if key in ("UPSTOX_ANALYTICS_TOKEN", "UPSTOX_ACCESS_TOKEN"):
                return True
    except OSError:
        return False
    return False


def _resolve_env_file() -> Path:
    explicit = os.getenv("TITANIUM_ENV_FILE", "").strip()
    if explicit:
        return Path(explicit)
    for cand in (
        PKG_DIR / ".env",
        TITANIUM_CORE_DIR / ".env",
    ):
        if cand.is_file() and _has_upstox_token_key(cand):
            return cand
    return TITANIUM_CORE_DIR / ".env"


def _read_env_key(path: Path, key: str) -> str:
    try:
        for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == key:
                return v.strip().strip('"').strip("'")
    except OSError:
        return ""
    return ""


def _resolve_data_dir() -> Path:
    explicit = os.getenv("TITANIUM_DATA_DIR", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    local_val = _read_env_key(PKG_DIR / ".env", "TITANIUM_DATA_DIR")
    if local_val:
        return Path(local_val).expanduser()
    return PKG_DIR


ENV_FILE_PATH = _resolve_env_file()
DATA_DIR = _resolve_data_dir()
CACHE_DIR = DATA_DIR / "cache"
REPORTS_DIR = DATA_DIR / "reports"
CHECKPOINTS_DIR = DATA_DIR / "checkpoints" / "params_history"
LOCK_FILE = Path(os.getenv("TITANIUM_LOCK_FILE", str(DATA_DIR / ".daemon.lock")))

HTTP_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 "
    "Safari/537.36"
)

_VALID_SETUPS = frozenset(
    {
        "ORB_SQUEEZE_BO",
        "ORB_PDHL_BO",
        "SWEEP_VWAP_TRAP",
        "FAILED_BO_REV",
        "EMA_PULLBACK",
    }
)


@dataclass(frozen=True)
class AssetProfile:
    lane: str
    exchange: str  # "MCX_FO" or "NSE_FO"
    entry_start_hhmm: int
    entry_end_hhmm: int
    eod_flatten_hhmm_summer: int
    eod_flatten_hhmm_winter: int
    min_dte_trading_days: int
    signal_timeframe_min: int  # 5 or 15
    ema_fast: int
    ema_slow: int
    adx_min: float
    adx_lunch_min: float
    min_body_ratio: float
    min_vol_ratio: float
    min_premium: float
    max_rel_spread: float
    max_abs_spread: float
    min_depth_lots_mult: int
    min_day_vol_lots: int
    delta_bounds: tuple[float, float]
    sl_atr_mult: float
    max_opt_risk_pct: float
    opt_stop_confirm_ticks: int
    rung1_arm_r: float
    rung1_floor_r: float
    rung2_arm_r: float
    rung2_floor_r: float
    rung3_target_r: float
    capital_rs: float
    max_lots_cap: int
    max_concurrent: int
    min_opt_risk_pct: float = 0.025
    allowed_setups: tuple[str, ...] = ()
    evaporating_bid_ratio: float = 0.40
    max_opt_ltt_age_sec: float = 60.0
    rung03_arm_r: float = 0.30
    rung03_floor_r: float = -0.30
    post_rung2_trail_r: float = 0.35
    extra_rungs: tuple[tuple[float, float], ...] = ()


@dataclass(frozen=True)
class MicroSymbolProfile:
    """Explicit frozen-shadow parameter profile for V5.1 strategy/micro_engine.py.

    Isolated from AssetProfile so live v4.9 behavior stays completely unchanged
    while both micro cartridges run in parallel frozen shadow across all 10 symbols.
    """

    symbol: str
    entry_start_hhmm: int
    entry_end_hhmm: int
    min_opt_ofi_z: float = 0.45
    max_opt_drift_5m_r: float = 0.50
    evap_ratio: float = 0.40
    break_hold_sec: float = 8.0
    break_hold_ticks: int = 2
    break_buf_atr_frac: float = 0.08
    max_break_exc_atr: float = 0.60
    sweep_min_exc_atr: float = 0.05
    sweep_max_exc_atr: float = 0.75
    sweep_reclaim_buf_atr: float = 0.02
    sweep_reclaim_sec: float = 90.0
    oi_wall_min_dist_pct: float = 0.003
    ofi_profit_lock_arm_r: float = 0.90
    dead_trade_sec: int = 240
    max_fee_drag_pct_1r: float = 12.0
    require_cvd_180s_ready: bool = True
    eval_interval_sec: float = 2.0
    allowed_micro_setups: tuple[str, ...] = (
        "MICRO_LEVEL_IGNITION",
        "MICRO_SWEEP_REVERSAL",
    )


_VALID_MICRO_SETUPS = frozenset({"MICRO_LEVEL_IGNITION", "MICRO_SWEEP_REVERSAL"})


def _build_profiles(params_mod: Any = tp) -> dict[str, AssetProfile]:
    return {
        name: AssetProfile(**vals) for name, vals in params_mod.PROFILE_CONFIGS.items()
    }


PARAMS_LOCK = threading.RLock()
PROFILES: dict[str, AssetProfile] = _build_profiles(tp)


def get_symbol_profile(symbol: str, fallback_key: str = "") -> AssetProfile:
    """Resolves AssetProfile for `symbol`, overlaying any explicit `SYMBOL_PROFILES[symbol]`
    fields on top of the lane default (`PROFILES[fallback_key]`) without breaking legacy keys.
    """
    from dataclasses import replace as dc_replace

    sym_u = str(symbol or "").upper()
    with PARAMS_LOCK:
        if fallback_key and fallback_key in PROFILES:
            base = PROFILES[fallback_key]
        elif sym_u in PROFILES:
            base = PROFILES[sym_u]
        else:
            base = PROFILES["NSE_STOCK"]
        overrides = (getattr(tp, "SYMBOL_PROFILES", None) or {}).get(sym_u)
        if not isinstance(overrides, dict) or not overrides:
            return base
        return dc_replace(base, **overrides)


def get_micro_profile(symbol: str) -> MicroSymbolProfile:
    """Resolves explicit V5.1 MicroSymbolProfile hypothesis for `symbol`."""
    sym_u = str(symbol or "").upper()
    with PARAMS_LOCK:
        base_map = getattr(tp, "MICRO_SYMBOL_PROFILES", None) or {}
        raw = dict(base_map.get(sym_u) or {})
        fallback_prof = PROFILES[sym_u] if sym_u in PROFILES else PROFILES["NSE_STOCK"]
        win = raw.pop("entry_window", None)
        if win is not None and len(win) == 2:
            raw.setdefault("entry_start_hhmm", int(win[0]))
            raw.setdefault("entry_end_hhmm", int(win[1]))
        else:
            raw.setdefault("entry_start_hhmm", int(fallback_prof.entry_start_hhmm))
            raw.setdefault("entry_end_hhmm", int(fallback_prof.entry_end_hhmm))
        raw.setdefault("evap_ratio", float(fallback_prof.evaporating_bid_ratio))
        raw.setdefault("symbol", sym_u)
        return MicroSymbolProfile(**raw)


def reload_params() -> None:
    """Validates candidate `trading_params.py` in isolation before mutating live `tp`/`PROFILES`."""
    global PROFILES

    with PARAMS_LOCK:
        tp_file = getattr(tp, "__file__", None)
        if not tp_file:
            raise ConfigValidationError("trading_params module has no __file__")
        tp_path = Path(tp_file).resolve()
        spec = importlib.util.spec_from_file_location("_trading_params_candidate", str(tp_path))
        if spec is None or spec.loader is None:
            raise ConfigValidationError(f"Cannot load candidate config: {tp_path}")
        candidate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(candidate)
        new_profiles = _build_profiles(candidate)
        validate_config(profiles=new_profiles, params_mod=candidate)
        importlib.reload(tp)
        PROFILES = new_profiles


def __getattr__(name: str) -> Any:
    """Dynamically expose every uppercase parameter from trading_params.py (zero
    double-wiring).
    """
    with PARAMS_LOCK:
        if hasattr(tp, name):
            return getattr(tp, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def filter_action(name: str, profile_key: str = "") -> str:
    """Resolve effective filter action ('LIVE' | 'SHADOW' | 'OFF') with per-profile
    override support.
    """
    pkey = str(profile_key or "").upper()
    with PARAMS_LOCK:
        if pkey:
            override = tp.FILTER_ACTION_BY_PROFILE.get(pkey, {}).get(name)
            if override is not None:
                return str(override).upper()
        return str(tp.FILTER_ACTION.get(name, "OFF")).upper()


class ConfigValidationError(ValueError):
    """Raised when any configuration parameter violates safety or monotonicity
    invariants.
    """


def _validate_filter_actions(pm: Any) -> None:
    for fname, act in pm.FILTER_ACTION.items():
        if str(act).upper() not in ("LIVE", "SHADOW", "OFF"):
            raise ConfigValidationError(f"Invalid FILTER_ACTION[{fname}]={act}")
    for pkey, overrides in pm.FILTER_ACTION_BY_PROFILE.items():
        for fname, act in overrides.items():
            if str(act).upper() not in ("LIVE", "SHADOW", "OFF"):
                raise ConfigValidationError(
                    f"Invalid FILTER_ACTION_BY_PROFILE[{pkey}][{fname}]={act}"
                )


def _validate_shadow_variants(variants: dict[str, dict[str, object]]) -> None:
    for vname, vspec in variants.items():
        if not isinstance(vspec, dict):
            raise ConfigValidationError(f"SHADOW_VARIANTS[{vname}] must be a dict")
        if str(vspec.get("mode", "")).upper() != "INR_STEP_LADDER":
            continue
        ladders = vspec.get("ladders")
        if not isinstance(ladders, dict) or not ladders:
            raise ConfigValidationError(
                f"SHADOW_VARIANTS[{vname}].ladders must be a non-empty dict"
            )
        for lkey, lspec in ladders.items():
            if not isinstance(lspec, dict):
                raise ConfigValidationError(
                    f"SHADOW_VARIANTS[{vname}].ladders[{lkey}] must be a dict"
                )
            try:
                init_sl = float(lspec["init_sl_inr"])
                step_inc = float(lspec["step_inc_inr"])
            except (KeyError, TypeError, ValueError) as exc:
                raise ConfigValidationError(
                    f"SHADOW_VARIANTS[{vname}].ladders[{lkey}] invalid init_sl_inr/step_inc_inr"
                ) from exc
            if init_sl >= 0.0:
                raise ConfigValidationError(
                    f"SHADOW_VARIANTS[{vname}].ladders[{lkey}].init_sl_inr must be < 0, got {init_sl}"
                )
            if step_inc <= 0.0:
                raise ConfigValidationError(
                    f"SHADOW_VARIANTS[{vname}].ladders[{lkey}].step_inc_inr must be > 0, got {step_inc}"
                )
            steps = lspec.get("steps")
            if not isinstance(steps, (tuple, list)) or not steps:
                raise ConfigValidationError(
                    f"SHADOW_VARIANTS[{vname}].ladders[{lkey}].steps must be non-empty"
                )
            prev_arm: float | None = None
            prev_floor: float | None = None
            for step in steps:
                if not isinstance(step, (tuple, list)) or len(step) != 2:
                    raise ConfigValidationError(
                        f"SHADOW_VARIANTS[{vname}].ladders[{lkey}] step must be (arm_inr, floor_inr), got {step!r}"
                    )
                arm_inr, floor_inr = float(step[0]), float(step[1])
                if arm_inr <= 0.0 or not (init_sl < floor_inr < arm_inr):
                    raise ConfigValidationError(
                        f"SHADOW_VARIANTS[{vname}].ladders[{lkey}] invalid step ({arm_inr}, {floor_inr})"
                    )
                if prev_arm is not None and arm_inr <= prev_arm:
                    raise ConfigValidationError(
                        f"SHADOW_VARIANTS[{vname}].ladders[{lkey}] step arms must be strictly increasing"
                    )
                if prev_floor is not None and floor_inr < prev_floor:
                    raise ConfigValidationError(
                        f"SHADOW_VARIANTS[{vname}].ladders[{lkey}] step floors must be non-decreasing"
                    )
                prev_arm, prev_floor = arm_inr, floor_inr


def _validate_global_params(
    pm: Any,
    port: int,
    variants: dict[str, dict[str, object]],
    check_env_exists: bool,
) -> None:
    if not bool(getattr(pm, "PAPER_ONLY_MODE", False)):
        raise ConfigValidationError(
            "PAPER_ONLY_MODE must be True under PAPER_DATA_COLLECTION_POLICY"
        )
    if port == 8500 or not (8501 <= port <= 8999):
        raise ConfigValidationError(
            f"DASHBOARD_PORT must be 8501..8999 (never 8500), got {port}"
        )
    if len(variants) == 0 or len(variants) > 8:
        raise ConfigValidationError(
            f"Shadow variants must be 1..8, got {len(variants)}"
        )
    if "V0_BASELINE" not in variants:
        raise ConfigValidationError("SHADOW_VARIANTS must include V0_BASELINE")
    _validate_shadow_variants(variants)
    if check_env_exists and not ENV_FILE_PATH.is_file():
        raise ConfigValidationError(f"Read-only .env file missing: {ENV_FILE_PATH}")
    _validate_filter_actions(pm)
    _validate_account_limits(pm)


def _validate_account_limits(pm: Any) -> None:
    if pm.OPT_STOP_DEEP_BREACH_R < 0.0:
        raise ConfigValidationError(
            f"Invalid OPT_STOP_DEEP_BREACH_R={pm.OPT_STOP_DEEP_BREACH_R}"
        )
    if pm.PROFIT_LOCK_CONFIRM_TICKS < 1:
        raise ConfigValidationError(
            f"Invalid PROFIT_LOCK_CONFIRM_TICKS={pm.PROFIT_LOCK_CONFIRM_TICKS}"
        )
    if pm.ACCOUNT_CAPITAL_RS <= 0.0:
        raise ConfigValidationError("Account reference capital must be > 0")
    _validate_entry_limits(pm)


def _validate_entry_limits(pm: Any) -> None:
    if float(getattr(pm, "BAR_CLOSE_MAX_LATE_SEC", 45.0)) <= 0.0:
        raise ConfigValidationError("BAR_CLOSE_MAX_LATE_SEC must be > 0")
    if float(pm.MAX_PRE_ENTRY_IV_SPIKE_5M_PCT) < 0.0:
        raise ConfigValidationError("MAX_PRE_ENTRY_IV_SPIKE_5M_PCT must be >= 0")
    if float(pm.MAX_ENTRY_OPT_DRIFT_5M_R) <= 0.0:
        raise ConfigValidationError("MAX_ENTRY_OPT_DRIFT_5M_R must be > 0")
    max_er = float(getattr(pm, "MAX_ENTRY_ER_13", 0.40))
    if not (0.0 < max_er <= 1.0):
        raise ConfigValidationError(f"MAX_ENTRY_ER_13 must be in (0, 1.0], got {max_er}")
    max_adx = float(getattr(pm, "MAX_ENTRY_ADX_EXHAUSTED", 25.0))
    if not (0.0 < max_adx <= 100.0):
        raise ConfigValidationError(
            f"MAX_ENTRY_ADX_EXHAUSTED must be in (0, 100.0], got {max_adx}"
        )
    ema_max_body = float(getattr(pm, "EMA_PULLBACK_MAX_BODY_RATIO", 0.55))
    if not (0.25 < ema_max_body <= 1.0):
        raise ConfigValidationError(
            f"EMA_PULLBACK_MAX_BODY_RATIO must be in (0.25, 1.0], got {ema_max_body}"
        )
    nr_max_er = float(getattr(pm, "NR_SQUEEZE_MAX_ER_13", 0.30))
    if not (0.0 < nr_max_er <= 1.0):
        raise ConfigValidationError(
            f"NR_SQUEEZE_MAX_ER_13 must be in (0, 1.0], got {nr_max_er}"
        )
    if float(getattr(pm, "SWEEP_TRAP_MAX_VWAP_ATR", 0.50)) <= 0.0:
        raise ConfigValidationError("SWEEP_TRAP_MAX_VWAP_ATR must be > 0")
    sprd_100 = float(getattr(pm, "SPRD_TIGHT_SHADOW_100_PCT", 0.010))
    sprd_150 = float(getattr(pm, "SPRD_TIGHT_SHADOW_150_PCT", 0.015))
    if not (0.0 < sprd_100 < sprd_150 <= 0.20):
        raise ConfigValidationError(
            f"Invalid SPRD_TIGHT_SHADOW bounds ({sprd_100}, {sprd_150})"
        )
    max_fee_drag = float(getattr(pm, "MAX_FEE_DRAG_PCT_1R", 12.0))
    if not (1.0 <= max_fee_drag <= 100.0):
        raise ConfigValidationError(
            f"MAX_FEE_DRAG_PCT_1R must be a percentage in [1.0, 100.0], got {max_fee_drag}"
        )
    ofi_lock_arm = float(getattr(pm, "OFI_PROFIT_LOCK_ARM_R", 0.90))
    if not (0.25 <= ofi_lock_arm <= 5.0):
        raise ConfigValidationError(
            f"OFI_PROFIT_LOCK_ARM_R must be in [0.25, 5.0], got {ofi_lock_arm}"
        )
    max_inf = float(getattr(pm, "MAX_1R_FLOOR_INFLATION_RATIO", 1.50))
    if not (1.0 <= max_inf <= 2.0):
        raise ConfigValidationError(
            f"MAX_1R_FLOOR_INFLATION_RATIO must be in [1.0, 2.0], got {max_inf}"
        )


def _validate_profile_core(name: str, p: AssetProfile) -> None:
    if p.exchange not in ("MCX_FO", "NSE_FO"):
        raise ConfigValidationError(f"{name}: invalid exchange {p.exchange}")
    if p.entry_start_hhmm >= p.entry_end_hhmm:
        raise ConfigValidationError(f"{name}: entry_start must be < entry_end")
    if p.signal_timeframe_min not in (5, 15):
        raise ConfigValidationError(f"{name}: signal_timeframe_min must be 5 or 15")
    if not p.allowed_setups:
        raise ConfigValidationError(f"{name}: allowed_setups must be non-empty")
    for setup_name in p.allowed_setups:
        if setup_name not in _VALID_SETUPS:
            raise ConfigValidationError(
                f"{name}: invalid allowed_setups entry {setup_name!r}"
            )
    if p.ema_fast >= p.ema_slow:
        raise ConfigValidationError(f"{name}: ema_fast must be < ema_slow")
    if p.max_lots_cap < 1:
        raise ConfigValidationError(f"{name}: max_lots_cap must be >= 1")


def _validate_profile_exits(name: str, p: AssetProfile) -> None:
    if p.rung03_arm_r < 0.0:
        raise ConfigValidationError(f"{name}: rung03_arm_r must be >= 0")
    if p.rung03_arm_r > 0.0:
        if not (p.rung03_arm_r < p.rung1_arm_r):
            raise ConfigValidationError(f"{name}: rung03_arm_r must be < rung1_arm_r")
        if not (-1.0 < p.rung03_floor_r < p.rung03_arm_r):
            raise ConfigValidationError(
                f"{name}: rung03_floor_r must be in (-1, {p.rung03_arm_r}), got {p.rung03_floor_r}"
            )
    if not (0.0 < p.rung1_arm_r < p.rung2_arm_r):
        raise ConfigValidationError(f"{name}: invalid R1/R2 arm ordering")
    if p.rung3_target_r < 0.0:
        raise ConfigValidationError(f"{name}: rung3_target_r must be >= 0")
    if p.rung3_target_r > 0.0 and not (p.rung2_arm_r < p.rung3_target_r):
        raise ConfigValidationError(f"{name}: rung3_target_r must be > rung2_arm_r")
    if not (0.0 <= p.rung1_floor_r < p.rung2_floor_r < p.rung2_arm_r):
        raise ConfigValidationError(f"{name}: invalid rung floor ordering")
    if not (p.rung1_floor_r < p.rung1_arm_r):
        raise ConfigValidationError(f"{name}: rung1_floor_r must stay below rung1_arm_r")
    if not (0.0 <= p.post_rung2_trail_r < p.rung2_arm_r):
        raise ConfigValidationError(
            f"{name}: invalid post_rung2_trail_r={p.post_rung2_trail_r}"
        )
    seen_arms: set[float] = set()
    parsed_extra: list[tuple[float, float]] = []
    for item in p.extra_rungs or ():
        if not isinstance(item, (tuple, list)) or len(item) != 2:
            raise ConfigValidationError(
                f"{name}: extra_rungs entry must be (arm_r, floor_r), got {item!r}"
            )
        arm_r, fl_r = float(item[0]), float(item[1])
        upper_arm = p.rung3_target_r if p.rung3_target_r > 0.0 else float("inf")
        if not (0.0 < arm_r < upper_arm):
            raise ConfigValidationError(
                f"{name}: extra_rungs arm_r={arm_r} must be in (0, {upper_arm})"
            )
        if not (-1.0 < fl_r < arm_r):
            raise ConfigValidationError(
                f"{name}: extra_rungs floor_r={fl_r} must be in (-1, {arm_r})"
            )
        arm_key = round(arm_r, 6)
        if arm_key in seen_arms:
            raise ConfigValidationError(
                f"{name}: duplicate extra_rungs arm_r={arm_r}"
            )
        seen_arms.add(arm_key)
        if arm_r < p.rung1_arm_r and fl_r >= p.rung1_floor_r:
            raise ConfigValidationError(
                f"{name}: extra_rungs ({arm_r}, {fl_r}) floor_r must stay below rung1_floor_r={p.rung1_floor_r}"
            )
        if arm_r >= p.rung1_arm_r and fl_r < p.rung1_floor_r:
            raise ConfigValidationError(
                f"{name}: extra_rungs ({arm_r}, {fl_r}) floor_r must be >= rung1_floor_r={p.rung1_floor_r}"
            )
        if arm_r < p.rung2_arm_r and fl_r >= p.rung2_floor_r:
            raise ConfigValidationError(
                f"{name}: extra_rungs ({arm_r}, {fl_r}) floor_r must stay below rung2_floor_r={p.rung2_floor_r}"
            )
        if arm_r >= p.rung2_arm_r and fl_r < p.rung2_floor_r:
            raise ConfigValidationError(
                f"{name}: extra_rungs ({arm_r}, {fl_r}) floor_r must be >= rung2_floor_r={p.rung2_floor_r}"
            )
        parsed_extra.append((arm_r, fl_r))
    parsed_extra.sort(key=lambda pair: pair[0])
    for prev_pair, cur_pair in itertools.pairwise(parsed_extra):
        if cur_pair[1] < prev_pair[1]:
            raise ConfigValidationError(
                f"{name}: extra_rungs floors must be non-decreasing by arm_r: {prev_pair} -> {cur_pair}"
            )


def _validate_profile_bounds(name: str, p: AssetProfile) -> None:
    if not (0.0 < p.min_opt_risk_pct < p.max_opt_risk_pct <= 1.0):
        raise ConfigValidationError(
            f"{name}: invalid min/max opt_risk_pct "
            f"({p.min_opt_risk_pct}, {p.max_opt_risk_pct})"
        )
    if p.min_opt_risk_pct > 0.04:
        raise ConfigValidationError(
            f"{name}: min_opt_risk_pct={p.min_opt_risk_pct} exceeds anti-fabrication cap 0.04"
        )
    if not (0.0 < p.delta_bounds[0] < p.delta_bounds[1] <= 1.0):
        raise ConfigValidationError(f"{name}: invalid delta_bounds {p.delta_bounds}")
    if p.evaporating_bid_ratio < 0.0 or p.evaporating_bid_ratio >= 1.0:
        raise ConfigValidationError(
            f"{name}: invalid evaporating_bid_ratio {p.evaporating_bid_ratio}"
        )
    if p.max_opt_ltt_age_sec <= 0.0:
        raise ConfigValidationError(
            f"{name}: max_opt_ltt_age_sec must be > 0, got {p.max_opt_ltt_age_sec}"
        )


def validate_config(
    profiles: dict[str, AssetProfile] | None = None,
    dashboard_port: int | None = None,
    shadow_variants: dict[str, dict[str, object]] | None = None,
    check_env_exists: bool = False,
    params_mod: Any = None,
) -> None:
    """Fail-fast startup and workbench validation for all configuration invariants."""
    from core.provenance import assert_paper_only_mode

    assert_paper_only_mode()
    pm = tp if params_mod is None else params_mod
    port = pm.DASHBOARD_PORT if dashboard_port is None else dashboard_port
    profs = (
        (_build_profiles(pm) if params_mod is not None else PROFILES)
        if profiles is None
        else profiles
    )
    variants = pm.SHADOW_VARIANTS if shadow_variants is None else shadow_variants

    _validate_global_params(pm, port, variants, check_env_exists)
    for name, p in profs.items():
        _validate_profile_core(name, p)
        _validate_profile_exits(name, p)
        _validate_profile_bounds(name, p)
    fixed_lots = getattr(pm, "FIXED_LOTS_BY_SYMBOL", None)
    if isinstance(fixed_lots, dict):
        for sym, lots_val in fixed_lots.items():
            pkey = sym if sym in profs else "NSE_STOCK"
            prof = profs.get(pkey)
            if prof is None:
                continue
            if (
                isinstance(lots_val, bool)
                or not isinstance(lots_val, int)
                or not (1 <= lots_val <= prof.max_lots_cap)
            ):
                raise ConfigValidationError(
                    f"FIXED_LOTS_BY_SYMBOL[{sym}]={lots_val} must be 1..{prof.max_lots_cap}"
                )
    known_syms = set(getattr(pm, "STOCK_UNIVERSE", ())) | {"CRUDEOIL", "NATGASMINI"}
    sym_setups = getattr(pm, "SYMBOL_ALLOWED_SETUPS", None)
    if isinstance(sym_setups, dict):
        for sym, setups_val in sym_setups.items():
            if sym not in known_syms:
                raise ConfigValidationError(
                    f"SYMBOL_ALLOWED_SETUPS contains unknown symbol {sym!r}"
                )
            if not setups_val:
                raise ConfigValidationError(
                    f"SYMBOL_ALLOWED_SETUPS[{sym}] must be non-empty"
                )
            for sn in setups_val:
                if sn not in _VALID_SETUPS:
                    raise ConfigValidationError(
                        f"SYMBOL_ALLOWED_SETUPS[{sym}] has invalid setup {sn!r}"
                    )
    paused_syms = getattr(pm, "PAUSED_SYMBOLS", ())
    for sym in paused_syms:
        if str(sym).upper() not in known_syms:
            raise ConfigValidationError(
                f"PAUSED_SYMBOLS contains unknown symbol {sym!r}"
            )
    sym_windows = getattr(pm, "SYMBOL_ENTRY_WINDOWS", None)
    if isinstance(sym_windows, dict):
        for sym, win in sym_windows.items():
            if str(sym).upper() not in known_syms:
                raise ConfigValidationError(
                    f"SYMBOL_ENTRY_WINDOWS contains unknown symbol {sym!r}"
                )
            if not isinstance(win, (tuple, list)) or len(win) != 2:
                raise ConfigValidationError(
                    f"SYMBOL_ENTRY_WINDOWS[{sym}] must be (start_hhmm, end_hhmm)"
                )
            s_hm, e_hm = int(win[0]), int(win[1])
            if s_hm >= e_hm:
                raise ConfigValidationError(
                    f"SYMBOL_ENTRY_WINDOWS[{sym}] start {s_hm} must be < end {e_hm}"
                )
    _validate_symbol_and_micro_profiles(pm, profs, known_syms)


def _validate_symbol_and_micro_profiles(
    pm: Any, profs: dict[str, AssetProfile], known_syms: set[str]
) -> None:
    from dataclasses import replace as dc_replace

    sym_profs = getattr(pm, "SYMBOL_PROFILES", None)
    if isinstance(sym_profs, dict):
        for sym, ov in sym_profs.items():
            sym_u = str(sym).upper()
            if sym_u not in known_syms:
                raise ConfigValidationError(
                    f"SYMBOL_PROFILES contains unknown symbol {sym!r}"
                )
            if not isinstance(ov, dict):
                raise ConfigValidationError(
                    f"SYMBOL_PROFILES[{sym}] must be a dict overlay"
                )
            base_key = sym_u if sym_u in profs else "NSE_STOCK"
            merged = dc_replace(profs[base_key], **ov)
            _validate_profile_core(f"SYMBOL_PROFILES[{sym}]", merged)
            _validate_profile_exits(f"SYMBOL_PROFILES[{sym}]", merged)
            _validate_profile_bounds(f"SYMBOL_PROFILES[{sym}]", merged)

    micro_profs = getattr(pm, "MICRO_SYMBOL_PROFILES", None)
    if isinstance(micro_profs, dict):
        for sym, cfg_d in micro_profs.items():
            sym_u = str(sym).upper()
            if sym_u not in known_syms:
                raise ConfigValidationError(
                    f"MICRO_SYMBOL_PROFILES contains unknown symbol {sym!r}"
                )
            if not isinstance(cfg_d, dict):
                raise ConfigValidationError(
                    f"MICRO_SYMBOL_PROFILES[{sym}] must be a dict"
                )
            win = cfg_d.get("entry_window")
            if win is not None and (
                not isinstance(win, (tuple, list))
                or len(win) != 2
                or int(win[0]) >= int(win[1])
            ):
                raise ConfigValidationError(
                    f"MICRO_SYMBOL_PROFILES[{sym}].entry_window must be (start < end), got {win!r}"
                )
            fee_cap = float(cfg_d.get("max_fee_drag_pct_1r", 12.0))
            if not (1.0 <= fee_cap <= 100.0):
                raise ConfigValidationError(
                    f"MICRO_SYMBOL_PROFILES[{sym}].max_fee_drag_pct_1r must be in [1, 100], got {fee_cap}"
                )
            setups = cfg_d.get("allowed_micro_setups")
            if setups is not None:
                if not setups:
                    raise ConfigValidationError(
                        f"MICRO_SYMBOL_PROFILES[{sym}].allowed_micro_setups must be non-empty"
                    )
                for sn in setups:
                    if sn not in _VALID_MICRO_SETUPS:
                        raise ConfigValidationError(
                            f"MICRO_SYMBOL_PROFILES[{sym}] has invalid micro setup {sn!r}"
                        )
            evap_r = float(cfg_d.get("evap_ratio", 0.40))
            if not (0.0 <= evap_r < 1.0):
                raise ConfigValidationError(
                    f"MICRO_SYMBOL_PROFILES[{sym}].evap_ratio must be in [0, 1), got {evap_r}"
                )
