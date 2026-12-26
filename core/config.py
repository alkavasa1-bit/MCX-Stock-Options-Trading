"""Dynamic SSOT Config Loader & Startup Validator for MCX & NSE Stock Options Desk
(v4.7).

All editable trading parameters live strictly in root `trading_params.py`. This module
dynamically exposes every constant from `trading_params.py` via `__getattr__` so adding
or changing any parameter is always a 1-file edit with zero duplicate re-exports.
"""

from __future__ import annotations

from dataclasses import dataclass
import importlib
import os
from pathlib import Path
import threading
from typing import Any, Dict, Optional, Tuple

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

LANE_TO_PROFILE: Dict[str, str] = {
    "MCX_CRUDE": "CRUDEOIL",
    "MCX_NATGAS": "NATGASMINI",
    "NSE_STOCKS": "NSE_STOCK",
}

_VALID_SETUPS = frozenset(
    {
        "ORB_5M",
        "NR_SQUEEZE_BO",
        "US_RANGE_BO",
        "SWEEP_VWAP_TRAP",
        "PDHL_5M",
        "PDHL_15M",
        "DONCHIAN_5M",
        "DONCHIAN_15M",
        "EMA_PULLBACK",
        "VWAP_RECLAIM_REV",
        "FAILED_BO_REV",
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
    breakout_lookback: int
    max_trades_per_symbol_day: int
    min_body_ratio: float
    min_vol_ratio: float
    min_premium: float
    max_rel_spread: float
    max_abs_spread: float
    min_depth_lots_mult: int
    min_day_vol_lots: int
    delta_bounds: Tuple[float, float]
    sl_atr_mult: float
    max_opt_risk_pct: float
    opt_stop_confirm_ticks: int
    entry_slip_ticks: int
    exit_slip_ticks: int
    rung1_arm_r: float
    rung1_floor_r: float
    rung2_arm_r: float
    rung2_floor_r: float
    rung3_target_r: float
    stagnation_tighten_bars: int
    paper_only: bool
    capital_rs: float
    max_daily_loss_rs: float
    max_lots_cap: int
    max_concurrent: int
    max_daily_trades: int
    consec_loss_limit: int = 0
    consec_loss_cooldown_min: int = 0
    post_loss_cooldown_bars: int = 0
    dead_trade_max_bars: int = 0
    min_opt_risk_pct: float = 0.08
    allowed_setups: Tuple[str, ...] = ()
    evaporating_bid_ratio: float = 0.40
    max_opt_ltt_age_sec: float = 60.0
    rung03_arm_r: float = 0.30
    rung03_floor_r: float = -0.30
    rung05_arm_r: float = 0.0
    rung05_floor_r: float = -0.10
    rung15_arm_r: float = 1.15
    rung15_floor_r: float = 0.65
    rung25_arm_r: float = 2.00
    rung25_floor_r: float = 1.55
    rung275_arm_r: float = 2.50
    rung275_floor_r: float = 2.10
    post_rung2_trail_r: float = 0.35
    post_rung2_trail_max_inr: float = 1000.0


def _build_profiles(params_mod: Any = tp) -> Dict[str, AssetProfile]:
    return {
        name: AssetProfile(**vals) for name, vals in params_mod.PROFILE_CONFIGS.items()
    }


PARAMS_LOCK = threading.RLock()
PROFILES: Dict[str, AssetProfile] = _build_profiles(tp)
EXECUTION_MODE = "PAPER"


def __getattr__(name: str) -> Any:
    """Dynamically expose every uppercase parameter from trading_params.py (zero
    double-wiring).
    """
    with PARAMS_LOCK:
        if hasattr(tp, name):
            return getattr(tp, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def reload_params() -> None:
    """Reload trading_params.py and validate rebuilt PROFILES under PARAMS_LOCK."""
    global PROFILES, EXECUTION_MODE
    with PARAMS_LOCK:
        prev_profiles = PROFILES
        prev_tp_dict = dict(tp.__dict__)
        try:
            importlib.reload(tp)
            new_profiles = _build_profiles(tp)
            validate_config(
                profiles=new_profiles,
                execution_mode="PAPER",
                check_env_exists=False,
                params_mod=tp,
            )
        except Exception:
            tp.__dict__.clear()
            tp.__dict__.update(prev_tp_dict)
            PROFILES = prev_profiles
            raise
        PROFILES = new_profiles
        EXECUTION_MODE = "PAPER"


def filter_action(name: str, profile_key: str = "") -> str:
    """Resolve effective filter action ('LIVE' | 'SHADOW' | 'OFF') with per-profile
    override support.
    """
    pkey = str(profile_key or "").upper()
    if pkey:
        override = tp.FILTER_ACTION_BY_PROFILE.get(pkey, {}).get(name)
        if override is not None:
            return str(override).upper()
    return str(tp.FILTER_ACTION.get(name, "OFF")).upper()


def compute_account_max_daily_loss_rs(
    rolling_capital_rs: Optional[float] = None,
) -> float:
    """Computes dynamic account max daily loss as ACCOUNT_MAX_DAILY_LOSS_PCT of rolling
    capital.

    If ACCOUNT_MAX_DAILY_LOSS_RS was explicitly overridden (e.g. in tests or emergency
    override) away from its derived base value, honors that explicit override.
    """
    base_cap = float(getattr(tp, "ACCOUNT_CAPITAL_RS", 150_000.0))
    pct = float(getattr(tp, "ACCOUNT_MAX_DAILY_LOSS_PCT", 0.12))
    derived_base = round(base_cap * pct, 2)
    cur_rs = float(getattr(tp, "ACCOUNT_MAX_DAILY_LOSS_RS", derived_base))
    # Also check module-level override on core.config (used by patch.object(cfg,
    # "ACCOUNT_MAX_DAILY_LOSS_RS", ...))
    mod_rs = globals().get("ACCOUNT_MAX_DAILY_LOSS_RS", cur_rs)
    if abs(float(mod_rs) - derived_base) > 1e-2:
        return round(max(0.0, float(mod_rs)), 2)
    if abs(cur_rs - derived_base) > 1e-2:
        return round(max(0.0, cur_rs), 2)
    cap = base_cap if rolling_capital_rs is None else float(rolling_capital_rs)
    return round(max(0.0, cap) * pct, 2)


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


def _validate_global_params(
    pm: Any,
    mode: str,
    port: int,
    variants: Dict[str, Dict[str, object]],
    check_env_exists: bool,
) -> None:
    if mode != "PAPER":
        raise ConfigValidationError(f"Invalid EXECUTION_MODE: {mode} (paper-only desk)")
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
    if pm.ACCOUNT_CAPITAL_RS <= 0.0 or pm.ACCOUNT_MAX_DAILY_LOSS_RS <= 0.0:
        raise ConfigValidationError("Account capital and daily loss limit must be > 0")
    acct_loss_pct = float(getattr(pm, "ACCOUNT_MAX_DAILY_LOSS_PCT", 0.12))
    if not (0.0 < acct_loss_pct <= 1.0):
        raise ConfigValidationError(
            f"ACCOUNT_MAX_DAILY_LOSS_PCT must be in (0, 1], got {acct_loss_pct}"
        )
    _validate_entry_limits(pm)


def _validate_entry_limits(pm: Any) -> None:
    if float(getattr(pm, "BAR_CLOSE_MAX_LATE_SEC", 45.0)) <= 0.0:
        raise ConfigValidationError("BAR_CLOSE_MAX_LATE_SEC must be > 0")
    if float(pm.MIN_PRE_ENTRY_DRIFT_5M_ATR) < 0.0:
        raise ConfigValidationError("MIN_PRE_ENTRY_DRIFT_5M_ATR must be >= 0")
    if float(pm.MAX_PRE_ENTRY_IV_SPIKE_5M_PCT) < 0.0:
        raise ConfigValidationError("MAX_PRE_ENTRY_IV_SPIKE_5M_PCT must be >= 0")
    if float(pm.MAX_ENTRY_VWAP_DIST_ATR) <= 0.0:
        raise ConfigValidationError("MAX_ENTRY_VWAP_DIST_ATR must be > 0")
    if not (0.5 < float(pm.MAX_ENTRY_DAY_RANGE_POS) <= 1.0):
        raise ConfigValidationError("MAX_ENTRY_DAY_RANGE_POS must be in (0.5, 1.0]")
    if float(pm.MAX_ENTRY_OPT_DRIFT_5M_R) <= 0.0:
        raise ConfigValidationError("MAX_ENTRY_OPT_DRIFT_5M_R must be > 0")
    sprd_100 = float(getattr(pm, "SPRD_TIGHT_SHADOW_100_PCT", 0.010))
    sprd_150 = float(getattr(pm, "SPRD_TIGHT_SHADOW_150_PCT", 0.015))
    if not (0.0 < sprd_100 < sprd_150 <= 0.20):
        raise ConfigValidationError(
            f"Invalid SPRD_TIGHT_SHADOW bounds ({sprd_100}, {sprd_150})"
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
        if setup_name in ("PDHL_5M", "DONCHIAN_5M") and p.signal_timeframe_min != 5:
            raise ConfigValidationError(
                f"{name}: setup {setup_name!r} requires signal_timeframe_min=5, got {p.signal_timeframe_min}"
            )
        if setup_name in ("PDHL_15M", "DONCHIAN_15M") and p.signal_timeframe_min != 15:
            raise ConfigValidationError(
                f"{name}: setup {setup_name!r} requires signal_timeframe_min=15, got {p.signal_timeframe_min}"
            )
    if p.ema_fast >= p.ema_slow:
        raise ConfigValidationError(f"{name}: ema_fast must be < ema_slow")
    if p.max_daily_loss_rs <= 0.0:
        raise ConfigValidationError(f"{name}: max_daily_loss_rs must be > 0")
    if p.max_trades_per_symbol_day < 1 or p.max_lots_cap < 1:
        raise ConfigValidationError(
            f"{name}: max_trades_per_symbol_day and max_lots_cap must be >= 1"
        )


def _validate_profile_exits(name: str, p: AssetProfile) -> None:
    if p.rung03_arm_r < 0.0:
        raise ConfigValidationError(f"{name}: rung03_arm_r must be >= 0")
    if p.rung03_arm_r > 0.0:
        next_arm = p.rung05_arm_r if p.rung05_arm_r > 0.0 else p.rung1_arm_r
        if not (p.rung03_arm_r < next_arm):
            raise ConfigValidationError(f"{name}: rung03_arm_r must be < next rung arm")
        if not (-1.0 < p.rung03_floor_r < p.rung03_arm_r):
            raise ConfigValidationError(f"{name}: invalid rung03_floor_r={p.rung03_floor_r}")
        if p.rung05_arm_r > 0.0 and not (p.rung03_floor_r < p.rung05_floor_r):
            raise ConfigValidationError(f"{name}: rung03_floor_r must be < rung05_floor_r")
    if p.rung05_arm_r < 0.0:
        raise ConfigValidationError(f"{name}: rung05_arm_r must be >= 0")
    if p.rung05_arm_r > 0.0:
        if not (p.rung05_arm_r < p.rung1_arm_r):
            raise ConfigValidationError(f"{name}: rung05_arm_r must be < rung1_arm_r")
        if not (-1.0 < p.rung05_floor_r < p.rung05_arm_r):
            raise ConfigValidationError(f"{name}: invalid rung05_floor_r={p.rung05_floor_r}")
    if not (0.0 < p.rung1_arm_r < p.rung2_arm_r):
        raise ConfigValidationError(f"{name}: invalid R1/R2 arm ordering")
    if p.rung15_arm_r < 0.0 or p.rung15_floor_r < 0.0:
        raise ConfigValidationError(f"{name}: rung15 params must be >= 0")
    if p.rung15_arm_r > 0.0:
        if not (p.rung1_arm_r < p.rung15_arm_r < p.rung2_arm_r):
            raise ConfigValidationError(f"{name}: rung15_arm_r must be between R1 and R2")
        if not (p.rung1_floor_r < p.rung15_floor_r < p.rung2_floor_r):
            raise ConfigValidationError(f"{name}: rung15_floor_r must be between R1 and R2 floors")
        if not (p.rung15_floor_r < p.rung15_arm_r):
            raise ConfigValidationError(f"{name}: rung15_floor_r must stay below rung15_arm_r")
    if p.rung25_arm_r < 0.0 or p.rung25_floor_r < 0.0:
        raise ConfigValidationError(f"{name}: rung25 params must be >= 0")
    if p.rung25_arm_r > 0.0:
        if not (p.rung2_arm_r < p.rung25_arm_r):
            raise ConfigValidationError(f"{name}: rung25_arm_r must be > rung2_arm_r")
        if not (p.rung2_floor_r < p.rung25_floor_r < p.rung25_arm_r):
            raise ConfigValidationError(f"{name}: invalid rung25_floor_r")
    if p.rung275_arm_r < 0.0 or p.rung275_floor_r < 0.0:
        raise ConfigValidationError(f"{name}: rung275 params must be >= 0")
    if p.rung275_arm_r > 0.0:
        prev_arm = p.rung25_arm_r if p.rung25_arm_r > 0.0 else p.rung2_arm_r
        prev_fl = p.rung25_floor_r if p.rung25_arm_r > 0.0 else p.rung2_floor_r
        if not (prev_arm < p.rung275_arm_r):
            raise ConfigValidationError(f"{name}: rung275_arm_r must be > prior rung arm")
        if not (prev_fl < p.rung275_floor_r < p.rung275_arm_r):
            raise ConfigValidationError(f"{name}: invalid rung275_floor_r")
    if p.rung3_target_r < 0.0:
        raise ConfigValidationError(f"{name}: rung3_target_r must be >= 0")
    if p.rung3_target_r > 0.0:
        highest_arm = max(p.rung2_arm_r, p.rung25_arm_r, p.rung275_arm_r)
        if not (highest_arm < p.rung3_target_r):
            raise ConfigValidationError(f"{name}: rung3_target_r must be > highest rung arm")
    if not (0.0 <= p.rung1_floor_r < p.rung2_floor_r < p.rung2_arm_r):
        raise ConfigValidationError(f"{name}: invalid rung floor ordering")
    if not (p.rung1_floor_r < p.rung1_arm_r):
        raise ConfigValidationError(f"{name}: rung1_floor_r must stay below rung1_arm_r")
    if not (0.0 <= p.post_rung2_trail_r < p.rung2_arm_r):
        raise ConfigValidationError(
            f"{name}: invalid post_rung2_trail_r={p.post_rung2_trail_r}"
        )
    if p.post_rung2_trail_max_inr < 0.0:
        raise ConfigValidationError(
            f"{name}: post_rung2_trail_max_inr must be >= 0"
        )


def _validate_profile_bounds(name: str, p: AssetProfile) -> None:
    if p.stagnation_tighten_bars < 0 or p.stagnation_tighten_bars > 10:
        raise ConfigValidationError(f"{name}: stagnation_tighten_bars must be 0..10")
    if not (0.0 < p.min_opt_risk_pct < p.max_opt_risk_pct <= 1.0):
        raise ConfigValidationError(
            f"{name}: invalid min/max opt_risk_pct "
            f"({p.min_opt_risk_pct}, {p.max_opt_risk_pct})"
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
    if p.post_loss_cooldown_bars < 0:
        raise ConfigValidationError(
            f"{name}: post_loss_cooldown_bars must be >= 0"
        )
    if p.consec_loss_limit < 0 or p.consec_loss_cooldown_min < 0:
        raise ConfigValidationError(
            f"{name}: consec_loss_limit and consec_loss_cooldown_min must be >= 0"
        )


def validate_config(
    profiles: Optional[Dict[str, AssetProfile]] = None,
    execution_mode: Optional[str] = None,
    dashboard_port: Optional[int] = None,
    shadow_variants: Optional[Dict[str, Dict[str, object]]] = None,
    check_env_exists: bool = False,
    params_mod: Any = None,
) -> None:
    """Fail-fast startup and workbench validation for all configuration invariants."""
    pm = tp if params_mod is None else params_mod
    live_raw_mode = os.getenv("EXPANSION_EXECUTION_MODE", "PAPER").strip().upper()
    mode = live_raw_mode if execution_mode is None else execution_mode
    port = pm.DASHBOARD_PORT if dashboard_port is None else dashboard_port
    profs = (
        (_build_profiles(pm) if params_mod is not None else PROFILES)
        if profiles is None
        else profiles
    )
    variants = pm.SHADOW_VARIANTS if shadow_variants is None else shadow_variants

    _validate_global_params(pm, mode, port, variants, check_env_exists)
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
    sym_setups = getattr(pm, "SYMBOL_ALLOWED_SETUPS", None)
    if isinstance(sym_setups, dict):
        known_syms = set(getattr(pm, "STOCK_UNIVERSE", ())) | {"CRUDEOIL", "NATGASMINI"}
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
