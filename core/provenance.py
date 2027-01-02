"""Automatic trade provenance tracking and paper-only runtime guard.

Computes deterministic SHA-256 hashes over all 19 active decision/config/feed/risk/
execution/shadow/orchestrator modules (`code_sha256_12`) and canonical active
`trading_params` constants (`params_hash`), stamps all 5 JSONL loggers, and writes
startup session manifests plus append-only config-change ledger entries.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from core.io_utils import append_jsonl_locked, atomic_write_json, file_lock

log = logging.getLogger("expansion.provenance")
PKG_ROOT = Path(__file__).resolve().parent.parent
_HASH_CACHE_LOCK = threading.Lock()
_HASH_CACHE: dict[
    str, tuple[tuple[tuple[str, int | None, int | None, int | None], ...], str, dict[str, str]]
] = {}

HASHED_CODE_FILES: tuple[str, ...] = (
    "trading_params.py",
    "daemon.py",
    "core/config.py",
    "core/models.py",
    "core/pricing.py",
    "core/clock.py",
    "feed/instrument_resolver.py",
    "feed/candle_fetcher.py",
    "feed/market_data.py",
    "feed/tick_recorder.py",
    "feed/v3_feed.py",
    "strategy/micro_engine.py",
    "strategy/strategy_engine.py",
    "execution/risk_manager.py",
    "execution/exits.py",
    "execution/position_manager.py",
    "execution/execution_engine.py",
    "shadow/shadow_evaluator.py",
    "shadow/shadow_lab.py",
)


def assert_paper_only_mode() -> None:
    """Hard runtime guard asserting paper-only data-collection mode.

    Aborts loudly with RuntimeError if live order execution were ever enabled.
    """
    import sys

    import trading_params as tp

    if not bool(getattr(tp, "PAPER_ONLY_MODE", False)):
        raise RuntimeError(
            "FATAL SAFETY GUARD: PAPER_ONLY_MODE is disabled in trading_params! "
            "This codebase has per-day PnL locks purged for paper data collection "
            "and MUST NEVER execute live broker orders."
        )
    cfg_mod = sys.modules.get("core.config")
    if cfg_mod is not None and not bool(getattr(cfg_mod, "PAPER_ONLY_MODE", True)):
        raise RuntimeError(
            "FATAL SAFETY GUARD: PAPER_ONLY_MODE is disabled in core.config! "
            "This codebase has per-day PnL locks purged for paper data collection "
            "and MUST NEVER execute live broker orders."
        )
    live_env = str(os.environ.get("TITANIUM_LIVE_TRADING", "")).strip().lower()
    if live_env in ("1", "true", "yes", "on", "live"):
        raise RuntimeError(
            f"FATAL SAFETY GUARD: TITANIUM_LIVE_TRADING={live_env!r} is forbidden "
            "under PAPER_DATA_COLLECTION_POLICY."
        )


def _compute_code_hashes_cached(
    pkg_root: Path | None = None,
) -> tuple[str, dict[str, str]]:
    root = (pkg_root or PKG_ROOT).resolve()
    root_key = str(root)
    sig_parts: list[tuple[str, int | None, int | None, int | None]] = []
    for rel in HASHED_CODE_FILES:
        fpath = root / rel
        try:
            st = fpath.stat()
            sig_parts.append((rel, int(st.st_ino), int(st.st_mtime_ns), int(st.st_size)))
        except OSError:
            sig_parts.append((rel, None, None, None))
    sig = tuple(sig_parts)

    with _HASH_CACHE_LOCK:
        cached = _HASH_CACHE.get(root_key)
        if cached is not None and cached[0] == sig:
            return cached[1], dict(cached[2])

    out: dict[str, str] = {}
    hasher = hashlib.sha256()
    for rel in HASHED_CODE_FILES:
        fpath = root / rel
        hasher.update(rel.encode("utf-8"))
        hasher.update(b"\x00")
        if fpath.is_file():
            raw = fpath.read_bytes()
            out[rel] = hashlib.sha256(raw).hexdigest()[:12]
            hasher.update(raw)
        else:
            out[rel] = "MISSING"
            hasher.update(b"__MISSING__")
        hasher.update(b"\x00")
    digest = hasher.hexdigest()[:12]
    with _HASH_CACHE_LOCK:
        if len(_HASH_CACHE) >= 8 and root_key not in _HASH_CACHE:
            _HASH_CACHE.pop(next(iter(_HASH_CACHE)), None)
        _HASH_CACHE[root_key] = (sig, digest, dict(out))
    return digest, dict(out)


def compute_code_file_hashes(
    pkg_root: Path | None = None,
) -> dict[str, str]:
    """Returns {rel_path: sha256_12} for all 19 active modules (stat-cached)."""
    _, file_hashes = _compute_code_hashes_cached(pkg_root=pkg_root)
    return file_hashes


def compute_code_sha256_12(pkg_root: Path | None = None) -> str:
    """Deterministic 12-char SHA-256 digest across all 19 active modules (stat-cached)."""
    digest, _ = _compute_code_hashes_cached(pkg_root=pkg_root)
    return digest


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def active_params_payload() -> dict[str, Any]:
    """Extracts the canonical active parameter dict from trading_params."""
    import trading_params as tp

    return {
        "STRATEGY_VERSION": getattr(tp, "STRATEGY_VERSION", ""),
        "STRATEGY_CHECKPOINT": getattr(tp, "STRATEGY_CHECKPOINT", ""),
        "PAPER_ONLY_MODE": bool(getattr(tp, "PAPER_ONLY_MODE", True)),
        "PAPER_DATA_COLLECTION_POLICY": getattr(
            tp, "PAPER_DATA_COLLECTION_POLICY", ""
        ),
        "FIXED_LOTS_BY_SYMBOL": dict(getattr(tp, "FIXED_LOTS_BY_SYMBOL", {})),
        "PAUSED_SYMBOLS": sorted(
            str(s).upper() for s in getattr(tp, "PAUSED_SYMBOLS", ())
        ),
        "SYMBOL_ENTRY_WINDOWS": {
            k: list(v)
            for k, v in getattr(tp, "SYMBOL_ENTRY_WINDOWS", {}).items()
        },
        "MCX_WINTER_ENTRY_END_CRUDE": int(
            getattr(tp, "MCX_WINTER_ENTRY_END_CRUDE", 2200)
        ),
        "MCX_WINTER_ENTRY_END_NATGAS": int(
            getattr(tp, "MCX_WINTER_ENTRY_END_NATGAS", 2200)
        ),
        "STOCK_UNIVERSE": list(getattr(tp, "STOCK_UNIVERSE", ())),
        "SYMBOL_ALLOWED_SETUPS": {
            k: list(v)
            for k, v in getattr(tp, "SYMBOL_ALLOWED_SETUPS", {}).items()
        },
        "FILTER_ACTION": dict(getattr(tp, "FILTER_ACTION", {})),
        "FILTER_ACTION_BY_PROFILE": {
            k: dict(v)
            for k, v in getattr(tp, "FILTER_ACTION_BY_PROFILE", {}).items()
        },
        "PROFILE_CONFIGS": {
            k: dict(v) for k, v in getattr(tp, "PROFILE_CONFIGS", {}).items()
        },
        "MAX_ENTRY_OPT_DRIFT_5M_R": float(
            getattr(tp, "MAX_ENTRY_OPT_DRIFT_5M_R", 0.50)
        ),
        "MAX_ENTRY_ER_13": float(getattr(tp, "MAX_ENTRY_ER_13", 0.40)),
        "MAX_ENTRY_ADX_EXHAUSTED": float(
            getattr(tp, "MAX_ENTRY_ADX_EXHAUSTED", 25.0)
        ),
        "MIN_ENTRY_OPT_OFI_Z": float(getattr(tp, "MIN_ENTRY_OPT_OFI_Z", 0.0)),
        "MAX_ENTRY_BODY_RATIO_SHADOW": float(
            getattr(tp, "MAX_ENTRY_BODY_RATIO_SHADOW", 0.72)
        ),
        "EMA_PULLBACK_MAX_BODY_RATIO": float(
            getattr(tp, "EMA_PULLBACK_MAX_BODY_RATIO", 0.70)
        ),
        "EMA_PULLBACK_MAX_RANGE_ATR": float(
            getattr(tp, "EMA_PULLBACK_MAX_RANGE_ATR", 1.8)
        ),
        "NR_SQUEEZE_MAX_ER_13": float(
            getattr(tp, "NR_SQUEEZE_MAX_ER_13", 0.40)
        ),
        "SWEEP_TRAP_MAX_VWAP_ATR": float(
            getattr(tp, "SWEEP_TRAP_MAX_VWAP_ATR", 2.0)
        ),
        "MAX_CHASE_PREM_PCT_BY_LANE": dict(
            getattr(tp, "MAX_CHASE_PREM_PCT_BY_LANE", {})
        ),
        "MAX_CHASE_R_FRAC": float(getattr(tp, "MAX_CHASE_R_FRAC", 0.15)),
        "MAX_FEE_DRAG_PCT_1R": float(getattr(tp, "MAX_FEE_DRAG_PCT_1R", 12.0)),
        "OFI_PROFIT_LOCK_ARM_R": float(getattr(tp, "OFI_PROFIT_LOCK_ARM_R", 0.90)),
        "MIN_OPT_RISK_PCT": float(getattr(tp, "MIN_OPT_RISK_PCT", 0.025)),
        "MAX_1R_FLOOR_INFLATION_RATIO": float(
            getattr(tp, "MAX_1R_FLOOR_INFLATION_RATIO", 1.50)
        ),
        "PROFIT_LOCK_CONFIRM_TICKS": int(
            getattr(tp, "PROFIT_LOCK_CONFIRM_TICKS", 1)
        ),
        "POST_RUNG2_TRAIL_TIGHT_MFE_R": float(
            getattr(tp, "POST_RUNG2_TRAIL_TIGHT_MFE_R", 2.00)
        ),
        "POST_RUNG2_TRAIL_TIGHT_R": float(
            getattr(tp, "POST_RUNG2_TRAIL_TIGHT_R", 0.20)
        ),
        "POST_RUNG2_TRAIL_ULTRA_MFE_R": float(
            getattr(tp, "POST_RUNG2_TRAIL_ULTRA_MFE_R", 3.00)
        ),
        "POST_RUNG2_TRAIL_ULTRA_TIGHT_R": float(
            getattr(tp, "POST_RUNG2_TRAIL_ULTRA_TIGHT_R", 0.15)
        ),
        "EVAP_BID_MIN_TICKS": int(getattr(tp, "EVAP_BID_MIN_TICKS", 5)),
        "DEAD_TRADE_MAX_BARS": int(getattr(tp, "DEAD_TRADE_MAX_BARS", 6)),
        "DEAD_TRADE_MAX_PEAK_R": float(getattr(tp, "DEAD_TRADE_MAX_PEAK_R", 0.50)),
        "STAGNATION_BARS_SINCE_PEAK": int(
            getattr(tp, "STAGNATION_BARS_SINCE_PEAK", 4)
        ),
        "PAPER_EXEC_LATENCY_MS": {
            k: list(v)
            for k, v in getattr(tp, "PAPER_EXEC_LATENCY_MS", {}).items()
        },
        "PAPER_SLIPPAGE_TICKS_ENTRY": int(
            getattr(tp, "PAPER_SLIPPAGE_TICKS_ENTRY", 1)
        ),
        "PAPER_SLIPPAGE_TICKS_EXIT_SL": int(
            getattr(tp, "PAPER_SLIPPAGE_TICKS_EXIT_SL", 2)
        ),
        "PAPER_SLIPPAGE_TICKS_EXIT_TARGET": int(
            getattr(tp, "PAPER_SLIPPAGE_TICKS_EXIT_TARGET", 1)
        ),
        "SHADOW_VARIANTS": dict(getattr(tp, "SHADOW_VARIANTS", {})),
        "SHADOW_GHOST_LAB_ENABLED": bool(getattr(tp, "SHADOW_GHOST_LAB_ENABLED", True)),
        "MICRO_SHADOW_ENABLED": bool(getattr(tp, "MICRO_SHADOW_ENABLED", False)),
        "SYMBOL_PROFILES": {
            k: dict(v) for k, v in (getattr(tp, "SYMBOL_PROFILES", {}) or {}).items()
        },
        "MICRO_SYMBOL_PROFILES": {
            k: dict(v) for k, v in (getattr(tp, "MICRO_SYMBOL_PROFILES", {}) or {}).items()
        },
        "ACCOUNT_CAPITAL_RS": float(getattr(tp, "ACCOUNT_CAPITAL_RS", 150000.0)),
        "AUTO_SHUTDOWN_ENABLED": bool(getattr(tp, "AUTO_SHUTDOWN_ENABLED", False)),
        "AUTO_SHUTDOWN_HHMM_SUMMER": int(getattr(tp, "AUTO_SHUTDOWN_HHMM_SUMMER", 2345)),
        "AUTO_SHUTDOWN_HHMM_WINTER": int(getattr(tp, "AUTO_SHUTDOWN_HHMM_WINTER", 2359)),
        "AUTO_START_HHMM": int(getattr(tp, "AUTO_START_HHMM", 855)),
        "BAR_CLOSE_MAX_LATE_SEC": float(getattr(tp, "BAR_CLOSE_MAX_LATE_SEC", 45.0)),
        "BROKERAGE_PER_ORDER_RS": float(getattr(tp, "BROKERAGE_PER_ORDER_RS", 30.0)),
        "DAEMON_STANDBY_24X7": bool(getattr(tp, "DAEMON_STANDBY_24X7", True)),
        "DASHBOARD_HOST": str(getattr(tp, "DASHBOARD_HOST", "127.0.0.1")),
        "DASHBOARD_PORT": int(getattr(tp, "DASHBOARD_PORT", 8501)),
        "EIA_CRUDE_BLACKOUT_SUMMER": list(getattr(tp, "EIA_CRUDE_BLACKOUT_SUMMER", ())),
        "EIA_CRUDE_BLACKOUT_WINTER": list(getattr(tp, "EIA_CRUDE_BLACKOUT_WINTER", ())),
        "EIA_CRUDE_FLATTEN_SUMMER": list(getattr(tp, "EIA_CRUDE_FLATTEN_SUMMER", ())),
        "EIA_CRUDE_FLATTEN_WINTER": list(getattr(tp, "EIA_CRUDE_FLATTEN_WINTER", ())),
        "EIA_NATGAS_BLACKOUT_SUMMER": list(getattr(tp, "EIA_NATGAS_BLACKOUT_SUMMER", ())),
        "EIA_NATGAS_BLACKOUT_WINTER": list(getattr(tp, "EIA_NATGAS_BLACKOUT_WINTER", ())),
        "EIA_NATGAS_FLATTEN_SUMMER": list(getattr(tp, "EIA_NATGAS_FLATTEN_SUMMER", ())),
        "EIA_NATGAS_FLATTEN_WINTER": list(getattr(tp, "EIA_NATGAS_FLATTEN_WINTER", ())),
        "FEED_PAUSE_SEC": float(getattr(tp, "FEED_PAUSE_SEC", 15.0)),
        "FEED_QUEUE_WARN_FRAC": float(getattr(tp, "FEED_QUEUE_WARN_FRAC", 0.70)),
        "FEED_TOKEN_EXPIRY_HOUR_IST": int(getattr(tp, "FEED_TOKEN_EXPIRY_HOUR_IST", 3)),
        "FEED_TOKEN_EXPIRY_MINUTE_IST": int(getattr(tp, "FEED_TOKEN_EXPIRY_MINUTE_IST", 30)),
        "GST_RATE": float(getattr(tp, "GST_RATE", 0.18)),
        "IGNITION_ER_WINDOW": int(getattr(tp, "IGNITION_ER_WINDOW", 13)),
        "MAX_FEED_AGE_SEC": float(getattr(tp, "MAX_FEED_AGE_SEC", 10.0)),
        "MAX_FRICTION_SPREAD_R": float(getattr(tp, "MAX_FRICTION_SPREAD_R", 0.20)),
        "MAX_PRE_ENTRY_IV_SPIKE_5M_PCT": float(getattr(tp, "MAX_PRE_ENTRY_IV_SPIKE_5M_PCT", 1.5)),
        "MAX_WS_SUBSCRIPTIONS": int(getattr(tp, "MAX_WS_SUBSCRIPTIONS", 1500)),
        "MCX_ASIA_RANGE_END_HHMM_SUMMER": int(getattr(tp, "MCX_ASIA_RANGE_END_HHMM_SUMMER", 1700)),
        "MCX_ASIA_RANGE_END_HHMM_WINTER": int(getattr(tp, "MCX_ASIA_RANGE_END_HHMM_WINTER", 1730)),
        "MCX_BOOK_DEAD_BAND_MAX": float(getattr(tp, "MCX_BOOK_DEAD_BAND_MAX", 0.0)),
        "MCX_BOOK_DEAD_BAND_MIN": float(getattr(tp, "MCX_BOOK_DEAD_BAND_MIN", 0.0)),
        "MCX_OPT_CTT_SELL": float(getattr(tp, "MCX_OPT_CTT_SELL", 0.0005)),
        "MCX_OPT_TXN_RATE": float(getattr(tp, "MCX_OPT_TXN_RATE", 0.000418)),
        "MCX_SHADOW_FLOW_OFI_Z": float(getattr(tp, "MCX_SHADOW_FLOW_OFI_Z", 0.0)),
        "MCX_SHADOW_IV_CRUSH_PCT_TIERS": list(getattr(tp, "MCX_SHADOW_IV_CRUSH_PCT_TIERS", ())),
        "MCX_SHADOW_IV_CRUSH_PP_TIERS": list(getattr(tp, "MCX_SHADOW_IV_CRUSH_PP_TIERS", ())),
        "MICRO_STUB_ABS_PX": float(getattr(tp, "MICRO_STUB_ABS_PX", 0.15)),
        "MICRO_STUB_ENTRY_FRAC": float(getattr(tp, "MICRO_STUB_ENTRY_FRAC", 0.05)),
        "NIFTY_SPOT_KEY": str(getattr(tp, "NIFTY_SPOT_KEY", "")),
        "NSE_OPT_STT_SELL": float(getattr(tp, "NSE_OPT_STT_SELL", 0.0015)),
        "NSE_OPT_TXN_RATE": float(getattr(tp, "NSE_OPT_TXN_RATE", 0.0003553)),
        "NSE_RS_MIN_DIFF_PCT": float(getattr(tp, "NSE_RS_MIN_DIFF_PCT", 0.35)),
        "OPT_STAMP_BUY": float(getattr(tp, "OPT_STAMP_BUY", 0.00003)),
        "OPT_STOP_CATASTROPHIC_R": float(getattr(tp, "OPT_STOP_CATASTROPHIC_R", 1.35)),
        "OPT_STOP_DEEP_BREACH_R": float(getattr(tp, "OPT_STOP_DEEP_BREACH_R", 0.15)),
        "SEBI_TURNOVER_RATE": float(getattr(tp, "SEBI_TURNOVER_RATE", 0.000001)),
        "SPRD_TIGHT_SHADOW_100_PCT": float(getattr(tp, "SPRD_TIGHT_SHADOW_100_PCT", 0.01)),
        "SPRD_TIGHT_SHADOW_150_PCT": float(getattr(tp, "SPRD_TIGHT_SHADOW_150_PCT", 0.015)),
        "UNDERLYING_STOP_CATASTROPHIC_R": float(getattr(tp, "UNDERLYING_STOP_CATASTROPHIC_R", 1.50)),
        "WARMUP_15M_BARS": int(getattr(tp, "WARMUP_15M_BARS", 0)),
        "WARMUP_5M_BARS": int(getattr(tp, "WARMUP_5M_BARS", 0)),
        "WATCHDOG_REST_POLL_SEC": float(getattr(tp, "WATCHDOG_REST_POLL_SEC", 5.0)),
        "WATCHDOG_REST_SILENT_SEC": float(getattr(tp, "WATCHDOG_REST_SILENT_SEC", 30.0)),
    }


def compute_params_hash() -> str:
    """Deterministic 12-char SHA-256 digest over canonical active trading_params."""
    canon = _canonical_json(active_params_payload()).encode("utf-8")
    return hashlib.sha256(canon).hexdigest()[:12]


def build_entry_params_snapshot(
    *,
    profile: Any,
    symbol: str,
    fixed_lots: int,
    lot_size: int,
    spread_at_entry: float | None = None,
    thin_depth_fill: bool = False,
    depth_coverage_pct: float | None = None,
    fee_drag_pct_1r: float | None = None,
) -> dict[str, Any]:
    """Builds compact entry_params_snapshot stamped onto trade/decision/order records."""
    import trading_params as tp

    profile_key = symbol if symbol in getattr(tp, "PROFILE_CONFIGS", {}) else "NSE_STOCK"
    sym_setups = getattr(tp, "SYMBOL_ALLOWED_SETUPS", {}).get(symbol)
    active_setups: list[str] = (
        list(sym_setups)
        if sym_setups is not None
        else list(getattr(profile, "allowed_setups", ()))
    )
    merged_filters = dict(getattr(tp, "FILTER_ACTION", {}))
    merged_filters.update(
        getattr(tp, "FILTER_ACTION_BY_PROFILE", {}).get(profile_key, {})
    )
    active_filters = sorted(
        k for k, v in merged_filters.items() if str(v).upper() == "LIVE"
    )
    return {
        "fixed_lots": int(fixed_lots),
        "lot_size": int(lot_size),
        "min_opt_risk_pct": float(
            getattr(profile, "min_opt_risk_pct", getattr(tp, "MIN_OPT_RISK_PCT", 0.025))
        ),
        "sl_atr_mult": float(getattr(profile, "sl_atr_mult", 0.0)),
        "rung03_arm_r": float(getattr(profile, "rung03_arm_r", 0.0)),
        "rung03_floor_r": float(getattr(profile, "rung03_floor_r", 0.0)),
        "rung1_arm_r": float(getattr(profile, "rung1_arm_r", 0.0)),
        "rung1_floor_r": float(getattr(profile, "rung1_floor_r", 0.0)),
        "rung2_arm_r": float(getattr(profile, "rung2_arm_r", 0.0)),
        "rung2_floor_r": float(getattr(profile, "rung2_floor_r", 0.0)),
        "rung3_target_r": float(getattr(profile, "rung3_target_r", 0.0)),
        "post_rung2_trail_r": float(getattr(profile, "post_rung2_trail_r", 0.35)),
        "extra_rungs": [
            [float(pair[0]), float(pair[1])]
            for pair in (getattr(profile, "extra_rungs", ()) or ())
        ],
        "active_setups": active_setups,
        "active_filters": active_filters,
        "spread_at_entry": (
            round(float(spread_at_entry), 4)
            if spread_at_entry is not None
            else None
        ),
        "thin_depth_fill": bool(thin_depth_fill),
        "depth_coverage_pct": (
            round(float(depth_coverage_pct), 2)
            if depth_coverage_pct is not None
            else None
        ),
        "fee_drag_pct_1r": (
            round(float(fee_drag_pct_1r), 2)
            if fee_drag_pct_1r is not None
            else None
        ),
    }


def provenance_fields(
    *,
    entry_params_snapshot: dict[str, Any] | None = None,
    pkg_root: Path | None = None,
) -> dict[str, Any]:
    """Returns standard provenance fields to stamp onto all 5 JSONL loggers."""
    import trading_params as tp

    out: dict[str, Any] = {
        "strategy_version": str(getattr(tp, "STRATEGY_VERSION", "")),
        "checkpoint": str(getattr(tp, "STRATEGY_CHECKPOINT", "")),
        "policy_tag": str(
            getattr(
                tp,
                "PAPER_DATA_COLLECTION_POLICY",
                "FIXED_LOTS_NO_PNL_LOCKS_NO_LOT_DOWNGRADE",
            )
        ),
        "code_sha256_12": compute_code_sha256_12(pkg_root=pkg_root),
        "params_hash": compute_params_hash(),
    }
    if entry_params_snapshot is not None:
        out["entry_params_snapshot"] = dict(entry_params_snapshot)
    return out


def _read_last_ledger_pair(ledger_path: Path) -> tuple[str | None, str | None]:
    if not ledger_path.is_file():
        return None, None
    last_line = ""
    try:
        for raw in ledger_path.read_text(encoding="utf-8").splitlines():
            if raw.strip():
                last_line = raw.strip()
        if last_line:
            rec = json.loads(last_line)
            return rec.get("code_sha256_12"), rec.get("params_hash")
    except (OSError, json.JSONDecodeError, TypeError, ValueError, AttributeError) as exc:
        log.debug("Failed reading config ledger %s: %s", ledger_path, exc)
    return None, None


def write_session_manifest(
    reports_dir: Path,
    now: datetime | None = None,
    *,
    pkg_root: Path | None = None,
) -> tuple[Path, bool]:
    """Writes `reports/session_manifest_YYYY-MM-DD.json` and appends to
    `reports/config_ledger.jsonl` whenever `code_sha256_12` or `params_hash` changes.

    Returns (manifest_path, ledger_appended).
    """
    from core import clock

    dt = clock.to_ist(now)
    day_iso = dt.date().isoformat()
    reports_dir.mkdir(parents=True, exist_ok=True)
    code_hash = compute_code_sha256_12(pkg_root=pkg_root)
    p_hash = compute_params_hash()
    file_hashes = compute_code_file_hashes(pkg_root=pkg_root)
    params_snap = active_params_payload()
    prov = provenance_fields(pkg_root=pkg_root)

    manifest = {
        "date": day_iso,
        "generated_at": dt.isoformat(),
        **prov,
        "hashed_files": file_hashes,
        "active_params": params_snap,
    }
    manifest_path = reports_dir / f"session_manifest_{day_iso}.json"
    atomic_write_json(manifest_path, manifest, indent=2)

    ledger_path = reports_dir / "config_ledger.jsonl"
    ledger_appended = False
    with file_lock(ledger_path):
        prev_code, prev_params = _read_last_ledger_pair(ledger_path)
        if prev_code != code_hash or prev_params != p_hash:
            ledger_rec = {
                "ts": dt.isoformat(),
                "date": day_iso,
                **prov,
                "hashed_files": file_hashes,
            }
            append_jsonl_locked(ledger_path, ledger_rec)
            ledger_appended = True

    return manifest_path, ledger_appended
