"""Server-side 360° Instrument Lab, Live Parameter Controls & Change History.

Reads trade, shadow, and filter telemetry for all 10 instruments and supports
direct, validated live edits to `trading_params.py` (pause/activate symbols,
lot sizes, trading windows, setups, and entry filters) with automatic backup
and in-process config reload (`core.config.reload_params`).
"""

from __future__ import annotations

import ast
import hashlib
import json
import logging
import math
import os
import random
import shutil
import threading
from collections import defaultdict
from collections.abc import Callable
from itertools import combinations
from pathlib import Path
from typing import Any

from core import clock
from core import config as cfg
from core.io_utils import append_jsonl_locked
from dashboard.analytics import FILTER_DISPLAY
from dashboard.forensics import (
    _aggregate_group,
    _build_shadow_bakeoff,
    _hour_bucket_for_ts,
    _normalize_trades,
    _resolve_variant_keys,
    _sf,
    _sign,
    fmt_inr,
    fmt_pct,
    fmt_pf,
    fmt_r,
)

MIN_TRADES_GATE = 20
EMERGENCY_MIN_TRADES = 10
EMERGENCY_MAX_PF = 0.40
EMERGENCY_MAX_NET = -5000.0

FILTER_LANE_MIN_GHOSTS = 20
FILTER_MIN_IMPACT_INR = 1500.0
FILTER_MIN_ABS_R = 0.15
FILTER_MIN_DAY_WIN_PCT = 60.0
FILTER_MAX_SIBLINGS_HURT = 2
FILTER_MIN_BOOT_PROB_POS = 80.0
BOOTSTRAP_DRAWS = 5000
BOOTSTRAP_SEED = 42

# All currently implemented setups available per profile (used for click-to-activate/pause)
LANE_VALID_SETUPS: dict[str, tuple[str, ...]] = {
    "CRUDEOIL": ("ORB_SQUEEZE_BO", "SWEEP_VWAP_TRAP", "FAILED_BO_REV", "EMA_PULLBACK"),
    "NATGASMINI": ("ORB_SQUEEZE_BO", "SWEEP_VWAP_TRAP", "FAILED_BO_REV", "EMA_PULLBACK"),
    "NSE_STOCK": ("ORB_PDHL_BO", "SWEEP_VWAP_TRAP", "FAILED_BO_REV", "EMA_PULLBACK"),
}

log = logging.getLogger("mcx.instrument_lab")

_PARAMS_WRITE_LOCK = threading.Lock()


def _all_instruments() -> list[tuple[str, str, str]]:
    """Returns canonical (symbol, profile_key, lane) tuples for the 10-instrument universe."""
    out: list[tuple[str, str, str]] = [
        ("CRUDEOIL", "CRUDEOIL", "MCX_CRUDE"),
        ("NATGASMINI", "NATGASMINI", "MCX_NATGAS"),
    ]
    for sym in cfg.STOCK_UNIVERSE:
        out.append((str(sym).upper(), "NSE_STOCK", "NSE_STOCKS"))
    return out


_PROFILE_EXCLUDED_FILTERS: dict[str, frozenset] = {
    "CRUDEOIL": frozenset({"COUNTER_NIFTY_WEAK_RS"}),
    "NATGASMINI": frozenset({"COUNTER_NIFTY_WEAK_RS"}),
    "NSE_STOCK": frozenset({"MCX_BOOK_FLOW_DEAD_BAND"}),
}


def _profile_filters_map(prof_key: str) -> dict[str, str]:
    base = dict(getattr(cfg, "FILTER_ACTION", {}) or {})
    overrides = (getattr(cfg, "FILTER_ACTION_BY_PROFILE", {}) or {}).get(prof_key) or {}
    base.update(overrides)
    excluded = _PROFILE_EXCLUDED_FILTERS.get(prof_key, frozenset())
    return {
        str(k): str(v).upper()
        for k, v in sorted(base.items())
        if str(k) not in excluded
    }


def _symbol_allowed_setups(sym: str, prof_key: str) -> tuple[list[str], list[str], list[str]]:
    """Returns (all_valid_lane_setups, active_setups, paused_setups)."""
    prof = cfg.get_symbol_profile(sym, prof_key)
    profile_all = list(prof.allowed_setups)
    lane_all = list(LANE_VALID_SETUPS.get(prof_key, prof.allowed_setups))
    sym_allowed_map = getattr(cfg, "SYMBOL_ALLOWED_SETUPS", {}) or {}
    if sym in sym_allowed_map:
        active = [str(s) for s in sym_allowed_map[sym]]
    else:
        active = list(profile_all)
    universe = list(dict.fromkeys(lane_all + profile_all + active))
    paused = [s for s in universe if s not in active]
    return universe, active, paused


def _build_canonical_config_snapshot() -> dict[str, Any]:
    """Deterministic snapshot of all tunable trading_params knobs for auto-diffing."""
    lots_map = getattr(cfg, "FIXED_LOTS_BY_SYMBOL", {}) or {}
    symbols_cfg: dict[str, Any] = {}
    profiles_cfg: dict[str, Any] = {}

    for prof_key, prof in sorted(cfg.PROFILES.items()):
        profiles_cfg[prof_key] = {
            "entry_start_hhmm": int(prof.entry_start_hhmm),
            "entry_end_hhmm": int(prof.entry_end_hhmm),
            "sl_atr_mult": round(float(prof.sl_atr_mult), 3),
            "min_opt_risk_pct": round(float(prof.min_opt_risk_pct), 4),
            "max_opt_risk_pct": round(float(prof.max_opt_risk_pct), 4),
            "rung03_arm_r": round(float(prof.rung03_arm_r), 3),
            "rung03_floor_r": round(float(prof.rung03_floor_r), 3),
            "rung1_arm_r": round(float(prof.rung1_arm_r), 3),
            "rung1_floor_r": round(float(prof.rung1_floor_r), 3),
            "rung2_arm_r": round(float(prof.rung2_arm_r), 3),
            "rung2_floor_r": round(float(prof.rung2_floor_r), 3),
            "rung3_target_r": round(float(prof.rung3_target_r), 3),
            "post_rung2_trail_r": round(float(prof.post_rung2_trail_r), 3),
            "extra_rungs": [
                [round(float(pair[0]), 3), round(float(pair[1]), 3)]
                for pair in (getattr(prof, "extra_rungs", ()) or ())
            ],
            "evaporating_bid_ratio": round(float(prof.evaporating_bid_ratio), 3),
            "min_vol_ratio": round(float(prof.min_vol_ratio), 3),
            "adx_min": round(float(prof.adx_min), 2),
            "adx_lunch_min": round(float(prof.adx_lunch_min), 2),
            "max_rel_spread": round(float(prof.max_rel_spread), 4),
            "max_abs_spread": round(float(prof.max_abs_spread), 4),
            "max_opt_ltt_age_sec": round(float(prof.max_opt_ltt_age_sec), 1),
            "delta_bounds": [round(float(x), 3) for x in prof.delta_bounds],
            "filters": _profile_filters_map(prof_key),
        }

    paused_set = {str(s).upper() for s in getattr(cfg, "PAUSED_SYMBOLS", ())}
    sym_wins = getattr(cfg, "SYMBOL_ENTRY_WINDOWS", {}) or {}
    sym_profs = getattr(cfg, "SYMBOL_PROFILES", {}) or {}
    for sym, prof_key, _ in _all_instruments():
        _, active, blocked = _symbol_allowed_setups(sym, prof_key)
        win = sym_wins.get(sym)
        raw_ov_val = sym_profs.get(sym)
        raw_ov: dict[str, Any] = raw_ov_val if isinstance(raw_ov_val, dict) else {}
        norm_ov: dict[str, Any] = {}
        for ok, ov in sorted(raw_ov.items()):
            if ok == "extra_rungs" and isinstance(ov, (tuple, list)):
                norm_ov[ok] = [
                    [round(float(pair[0]), 3), round(float(pair[1]), 3)]
                    for pair in ov
                    if isinstance(pair, (tuple, list)) and len(pair) == 2
                ]
            elif isinstance(ov, bool):
                norm_ov[ok] = ov
            elif isinstance(ov, (int, float)):
                norm_ov[ok] = round(float(ov), 4)
            elif isinstance(ov, (tuple, list)):
                norm_ov[ok] = [round(float(x), 4) if isinstance(x, (int, float)) and not isinstance(x, bool) else x for x in ov]
            else:
                norm_ov[ok] = ov
        symbols_cfg[sym] = {
            "profile": prof_key,
            "lots": int(lots_map.get(sym, 1)),
            "paused": sym in paused_set,
            "entry_window": [int(win[0]), int(win[1])] if win and len(win) == 2 else None,
            "active_setups": sorted(active),
            "blocked_setups": sorted(blocked),
            "profile_overrides": norm_ov,
        }

    return {
        "strategy_version": str(getattr(cfg, "STRATEGY_VERSION", "")),
        "strategy_checkpoint": str(getattr(cfg, "STRATEGY_CHECKPOINT", "")),
        "global_caps": {
            "max_entry_er_13": round(float(getattr(cfg, "MAX_ENTRY_ER_13", 0.40)), 3),
            "max_entry_adx_exhausted": round(float(getattr(cfg, "MAX_ENTRY_ADX_EXHAUSTED", 25.0)), 1),
            "max_entry_opt_drift_5m_r": round(float(getattr(cfg, "MAX_ENTRY_OPT_DRIFT_5M_R", 0.50)), 3),
        },
        "profiles": profiles_cfg,
        "symbols": symbols_cfg,
    }


def _hash_snapshot(snap: dict[str, Any]) -> str:
    # Hash tunable knobs only
    core_obj = {
        "strategy_version": snap.get("strategy_version"),
        "global_caps": snap.get("global_caps"),
        "profiles": snap.get("profiles"),
        "symbols": snap.get("symbols"),
    }
    raw = json.dumps(core_obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:12]


def _diff_snapshots(
    prev: dict[str, Any], cur: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[str]]:
    """Computes exact key-level diffs and affected symbols between two config snapshots."""
    diffs: list[dict[str, Any]] = []
    affected: set = set()
    inst_by_prof: dict[str, list[str]] = defaultdict(list)
    for sym, prof_key, _ in _all_instruments():
        inst_by_prof[prof_key].append(sym)

    prev_syms = prev.get("symbols") or {}
    cur_syms = cur.get("symbols") or {}
    for sym in sorted(set(prev_syms) | set(cur_syms)):
        ps = prev_syms.get(sym) or {}
        cs = cur_syms.get(sym) or {}
        if ps.get("lots") != cs.get("lots"):
            diffs.append(
                {
                    "scope": sym,
                    "key": f"FIXED_LOTS_BY_SYMBOL[{sym}]",
                    "old": ps.get("lots"),
                    "new": cs.get("lots"),
                }
            )
            affected.add(sym)
        if bool(ps.get("paused")) != bool(cs.get("paused")):
            diffs.append(
                {
                    "scope": sym,
                    "key": f"PAUSED_SYMBOLS[{sym}]",
                    "old": bool(ps.get("paused")),
                    "new": bool(cs.get("paused")),
                }
            )
            affected.add(sym)
        if ps.get("entry_window") != cs.get("entry_window"):
            diffs.append(
                {
                    "scope": sym,
                    "key": f"SYMBOL_ENTRY_WINDOWS[{sym}]",
                    "old": ps.get("entry_window"),
                    "new": cs.get("entry_window"),
                }
            )
            affected.add(sym)
        if ps.get("active_setups") != cs.get("active_setups"):
            old_s = set(ps.get("active_setups") or [])
            new_s = set(cs.get("active_setups") or [])
            removed = sorted(old_s - new_s)
            added = sorted(new_s - old_s)
            diffs.append(
                {
                    "scope": sym,
                    "key": f"SYMBOL_ALLOWED_SETUPS[{sym}]",
                    "old": sorted(old_s),
                    "new": sorted(new_s),
                    "summary": (
                        (", ".join(f"-{x}" for x in removed) + (" " if removed and added else "") + ", ".join(f"+{x}" for x in added)).strip()
                        or "Setups updated"
                    ),
                }
            )
            affected.add(sym)
        prev_ov = ps.get("profile_overrides") or {}
        cur_ov = cs.get("profile_overrides") or {}
        for ok in sorted(set(prev_ov) | set(cur_ov)):
            if prev_ov.get(ok) != cur_ov.get(ok):
                diffs.append(
                    {
                        "scope": sym,
                        "key": f"SYMBOL_PROFILES[{sym}].{ok}",
                        "old": prev_ov.get(ok),
                        "new": cur_ov.get(ok),
                        "summary": f"{ok}: {prev_ov.get(ok)} → {cur_ov.get(ok)}",
                    }
                )
                affected.add(sym)

    prev_profs = prev.get("profiles") or {}
    cur_profs = cur.get("profiles") or {}
    for pk in sorted(set(prev_profs) | set(cur_profs)):
        pp = prev_profs.get(pk) or {}
        cp = cur_profs.get(pk) or {}
        for k in (
            "entry_start_hhmm",
            "entry_end_hhmm",
            "sl_atr_mult",
            "min_opt_risk_pct",
            "max_opt_risk_pct",
            "rung03_arm_r",
            "rung03_floor_r",
            "rung1_arm_r",
            "rung1_floor_r",
            "rung2_arm_r",
            "rung2_floor_r",
            "rung3_target_r",
            "post_rung2_trail_r",
            "extra_rungs",
            "evaporating_bid_ratio",
            "min_vol_ratio",
            "adx_min",
            "adx_lunch_min",
            "max_rel_spread",
            "max_abs_spread",
            "max_opt_ltt_age_sec",
            "delta_bounds",
        ):
            if pp.get(k) != cp.get(k):
                diffs.append(
                    {
                        "scope": pk,
                        "key": f"PROFILE_CONFIGS[{pk}].{k}",
                        "old": pp.get(k),
                        "new": cp.get(k),
                    }
                )
                affected.update(inst_by_prof.get(pk, []))
        pf_old = pp.get("filters") or {}
        pf_new = cp.get("filters") or {}
        for fk in sorted(set(pf_old) | set(pf_new)):
            if pf_old.get(fk) != pf_new.get(fk):
                diffs.append(
                    {
                        "scope": pk,
                        "key": f"FILTER_ACTION_BY_PROFILE[{pk}][{fk}]",
                        "old": pf_old.get(fk),
                        "new": pf_new.get(fk),
                    }
                )
                affected.update(inst_by_prof.get(pk, []))

    prev_caps = prev.get("global_caps") or {}
    cur_caps = cur.get("global_caps") or {}
    all_syms = [s for s, _, _ in _all_instruments()]
    for gk in sorted(set(prev_caps) | set(cur_caps)):
        if prev_caps.get(gk) != cur_caps.get(gk):
            diffs.append(
                {
                    "scope": "ALL",
                    "key": f"GLOBAL_CAPS[{gk}]",
                    "old": prev_caps.get(gk),
                    "new": cur_caps.get(gk),
                }
            )
            affected.update(all_syms)

    return diffs, sorted(affected)


_LEDGER_LOCK = threading.Lock()


def _sync_config_ledger(
    read_jsonl_fn: Callable[[Path], list[dict[str, Any]]],
    checkpoints_dir: Path,
) -> tuple[list[dict[str, Any]], dict[str, Any], str]:
    """Ensures `checkpoints/config_ledger.jsonl` reflects active `trading_params.py`."""
    ledger_path = checkpoints_dir / "config_ledger.jsonl"
    cur_snap = _build_canonical_config_snapshot()
    cur_hash = _hash_snapshot(cur_snap)
    with _LEDGER_LOCK:
        entries = read_jsonl_fn(ledger_path) if ledger_path.is_file() else []
        last = entries[-1] if entries else None
        if last is None or str(last.get("config_hash") or "") != cur_hash:
            now_ist = clock.now_ist()
            if last is None:
                diffs = [
                    {
                        "scope": "ALL",
                        "key": "BASELINE",
                        "old": None,
                        "new": cur_snap.get("strategy_checkpoint") or cur_hash,
                        "summary": f"Baseline captured ({cur_snap.get('strategy_checkpoint')})",
                    }
                ]
                affected = [sym for sym, _, _ in _all_instruments()]
            else:
                diffs, affected = _diff_snapshots(last.get("snapshot") or {}, cur_snap)
                if not affected:
                    affected = [sym for sym, _, _ in _all_instruments()]
            new_entry = {
                "ts": now_ist.isoformat(),
                "date": now_ist.date().isoformat(),
                "config_hash": cur_hash,
                "checkpoint": cur_snap.get("strategy_checkpoint") or "",
                "version": cur_snap.get("strategy_version") or "",
                "affected_symbols": affected,
                "diffs": diffs,
                "snapshot": cur_snap,
            }
            try:
                append_jsonl_locked(ledger_path, new_entry)
                entries = list(entries) + [new_entry]
            except (OSError, TypeError, ValueError) as exc:
                log.debug("Could not append config_ledger entry: %s", exc)
                entries = list(entries) + [new_entry]

    return entries, cur_snap, cur_hash


def _filter_label(tag: str) -> str:
    clean = str(tag or "").replace("GHOST:", "").replace("FILTER:", "")
    meta = FILTER_DISPLAY.get(clean) or FILTER_DISPLAY.get(tag)
    if isinstance(meta, dict):
        return str(meta.get("label") or clean.replace("_", " ").title())
    if isinstance(meta, str) and meta.strip():
        return meta.strip()
    return clean.replace("_", " ").title()


def _clean_filter_key(tag: str) -> str:
    return str(tag or "").replace("GHOST:", "").replace("FILTER:", "").strip()


def _ghost_dedup_key(g: dict[str, Any]) -> str:
    ev_ts = str(g.get("bar_ts") or "") or str(g.get("entry_ts") or "")[:16]
    return (
        f"{g.get('symbol') or ''}|{ev_ts}|"
        f"{g.get('setup_reason') or ''}|{g.get('trading_symbol') or ''}"
    )


def _bootstrap_expectancy(
    values: list[float],
    *,
    n_boot: int = BOOTSTRAP_DRAWS,
    seed: int = BOOTSTRAP_SEED,
) -> dict[str, Any]:
    """Deterministic bootstrap distribution of sample mean expectancy (stdlib random).

    Returns 5th/50th/95th percentile mean and % of bootstrap draws strictly > 0.
    """
    vals = [
        float(x)
        for x in values
        if isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(float(x))
    ]
    n = len(vals)
    if n == 0:
        return {"n": 0, "p05": 0.0, "p50": 0.0, "p95": 0.0, "prob_pos_pct": 0.0}
    if n == 1:
        v = vals[0]
        return {
            "n": 1,
            "p05": round(v, 4),
            "p50": round(v, 4),
            "p95": round(v, 4),
            "prob_pos_pct": 100.0 if v > 0.0 else 0.0,
        }
    rng = random.Random(seed)
    inv_n = 1.0 / n
    draws = max(1, int(n_boot))
    means: list[float] = []
    pos_cnt = 0
    for _ in range(draws):
        m_val = sum(rng.choices(vals, k=n)) * inv_n
        means.append(m_val)
        if m_val > 0.0:
            pos_cnt += 1
    means.sort()
    k = len(means)
    return {
        "n": n,
        "p05": round(means[min(k - 1, int(0.05 * k))], 4),
        "p50": round(means[min(k - 1, int(0.50 * k))], 4),
        "p95": round(means[min(k - 1, int(0.95 * k))], 4),
        "prob_pos_pct": round((pos_cnt / k) * 100.0, 1),
    }


def _eval_filter_toggle_metrics(
    items: list[dict[str, Any]],
    mode: str,
) -> dict[str, Any]:
    """Evaluates toggling a single filter (LIVE->SHADOW or SHADOW->LIVE) on ghost rows."""
    n = len(items)
    if n == 0:
        return {
            "n": 0,
            "wins": 0,
            "wr": 0.0,
            "tot_net": 0.0,
            "avg_r": 0.0,
            "impact_inr": 0.0,
            "day_win_pct": 0.0,
            "day_wins": 0,
            "total_days": 0,
            "by_sym_impact": {},
            "boot_p05_r": 0.0,
            "boot_p50_r": 0.0,
            "boot_p95_r": 0.0,
            "boot_prob_pos_pct": 0.0,
        }
    tot_net = sum(_sf(x.get("net_pnl_inr")) for x in items)
    wins = sum(1 for x in items if _sf(x.get("net_pnl_inr")) > 0)
    avg_r = sum(_sf(x.get("net_r")) for x in items) / n
    wr = (wins / n) * 100.0

    # If currently LIVE -> loosening (LIVE->SHADOW) ADDS these ghost trades (+tot_net).
    # If currently SHADOW -> promoting (SHADOW->LIVE) BLOCKS these ghost trades (-tot_net).
    sign_mult = 1.0 if mode == "LIVE" else -1.0
    impact_inr = tot_net * sign_mult

    by_day: dict[str, float] = defaultdict(float)
    by_sym: dict[str, float] = defaultdict(float)
    signed_rs: list[float] = []
    for x in items:
        d = str(x.get("exit_ts") or x.get("entry_ts") or "")[:10]
        s = str(x.get("symbol") or "").upper()
        val = _sf(x.get("net_pnl_inr")) * sign_mult
        signed_rs.append(_sf(x.get("net_r")) * sign_mult)
        if d:
            by_day[d] += val
        if s:
            by_sym[s] += val

    total_days = len(by_day)
    day_wins = sum(1 for v in by_day.values() if v > 0.5)
    day_win_pct = (day_wins / total_days) * 100.0 if total_days else 0.0
    boot = _bootstrap_expectancy(signed_rs) if n >= 5 else {"p05": 0.0, "p50": 0.0, "p95": 0.0, "prob_pos_pct": 0.0}
    return {
        "n": n,
        "wins": wins,
        "wr": wr,
        "tot_net": tot_net,
        "avg_r": avg_r,
        "impact_inr": impact_inr,
        "day_win_pct": day_win_pct,
        "day_wins": day_wins,
        "total_days": total_days,
        "by_sym_impact": dict(by_sym),
        "boot_p05_r": boot["p05"],
        "boot_p50_r": boot["p50"],
        "boot_p95_r": boot["p95"],
        "boot_prob_pos_pct": boot["prob_pos_pct"],
    }


def _build_filter_analysis(
    raw_ghosts: list[dict[str, Any]],
    sym: str,
    prof_key: str,
    lane: str,
    active_filters: dict[str, str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Returns (per_filter_rows, mix_match_combos, redundant_pairs)."""
    lane_ghosts = [
        g for g in raw_ghosts
        if str(g.get("lane") or "").upper() == lane
        and str(g.get("exit_mark_source") or "").upper() != "STALE_LAST_KNOWN"
    ]
    sym_ghosts = [g for g in lane_ghosts if str(g.get("symbol") or "").upper() == sym]

    by_f_lane: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_f_sym: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for g in lane_ghosts:
        fk = _clean_filter_key(str(g.get("tag") or ""))
        if fk:
            by_f_lane[fk].append(g)
    for g in sym_ghosts:
        fk = _clean_filter_key(str(g.get("tag") or ""))
        if fk:
            by_f_sym[fk].append(g)

    all_keys = sorted(set(active_filters.keys()) | set(by_f_lane.keys()))
    filter_rows: list[dict[str, Any]] = []
    single_impacts: dict[str, float] = {}

    for fk in all_keys:
        mode = active_filters.get(fk, "OFF")
        if mode == "OFF" and fk not in by_f_lane:
            continue
        is_legacy = (mode == "OFF") or (fk not in active_filters)
        lm = _eval_filter_toggle_metrics(by_f_lane.get(fk, []), mode if mode in ("LIVE", "SHADOW") else "SHADOW")
        sm = _eval_filter_toggle_metrics(by_f_sym.get(fk, []), mode if mode in ("LIVE", "SHADOW") else "SHADOW")
        single_impacts[fk] = lm["impact_inr"]

        # Sibling collateral damage check for NSE_STOCK
        siblings_hurt = 0
        siblings_helped = 0
        if prof_key == "NSE_STOCK":
            for s_k, imp in lm["by_sym_impact"].items():
                if s_k == sym:
                    continue
                if imp < -250.0:
                    siblings_hurt += 1
                elif imp > 250.0:
                    siblings_helped += 1

        proposed_mode = "SHADOW" if mode == "LIVE" else "LIVE"
        passes_sample = lm["n"] >= FILTER_LANE_MIN_GHOSTS
        passes_edge = lm["impact_inr"] >= FILTER_MIN_IMPACT_INR and abs(lm["avg_r"]) >= FILTER_MIN_ABS_R
        passes_days = lm["day_win_pct"] >= FILTER_MIN_DAY_WIN_PCT
        passes_collateral = (prof_key != "NSE_STOCK") or (siblings_hurt <= FILTER_MAX_SIBLINGS_HURT)
        passes_boot = lm["boot_prob_pos_pct"] >= FILTER_MIN_BOOT_PROB_POS

        if is_legacy:
            verdict = "Legacy"
            v_tone = "neu"
            actionable = False
        elif not passes_sample:
            verdict = f"Collecting ({lm['n']}/{FILTER_LANE_MIN_GHOSTS})"
            v_tone = "neu"
            actionable = False
        elif mode == "SHADOW" and passes_edge and passes_days and passes_collateral and passes_boot:
            verdict = "Activate Live"
            v_tone = "pos"
            actionable = True
        elif mode == "LIVE" and passes_edge and passes_days and passes_collateral and passes_boot:
            verdict = "Switch to Shadow"
            v_tone = "warn"
            actionable = True
        elif passes_edge and not passes_collateral:
            verdict = f"Hurts {siblings_hurt} Stocks"
            v_tone = "neg"
            actionable = False
        elif passes_edge and not passes_days:
            verdict = f"Inconsistent ({lm['day_win_pct']:.0f}% days)"
            v_tone = "warn"
            actionable = False
        elif passes_edge and not passes_boot:
            verdict = f"Noisy Edge ({lm['boot_prob_pos_pct']:.0f}% +)"
            v_tone = "warn"
            actionable = False
        else:
            verdict = "Keep As Is"
            v_tone = "neu"
            actionable = False

        filter_rows.append(
            {
                "key": fk,
                "label": _filter_label(fk),
                "mode": mode,
                "is_legacy": is_legacy,
                "proposed_mode": proposed_mode,
                "sym_n": sm["n"],
                "sym_wl_s": f"{sm['n']} ({sm['wins']}W/{sm['n'] - sm['wins']}L)",
                "sym_net_s": fmt_inr(sm["tot_net"]),
                "sym_net_sign": _sign(sm["tot_net"]),
                "sym_r_s": fmt_r(sm["avg_r"]) if sm["n"] else "—",
                "lane_n": lm["n"],
                "lane_wl_s": f"{lm['n']} ({lm['wins']}W/{lm['n'] - lm['wins']}L)",
                "lane_net_s": fmt_inr(lm["tot_net"]),
                "lane_net_sign": _sign(lm["tot_net"]),
                "lane_r_s": fmt_r(lm["avg_r"]) if lm["n"] else "—",
                "impact_inr": round(lm["impact_inr"], 2),
                "impact_s": fmt_inr(lm["impact_inr"]),
                "impact_sign": _sign(lm["impact_inr"]),
                "day_win_s": f"{lm['day_win_pct']:.0f}% ({lm['day_wins']}/{lm['total_days']}d)" if lm["total_days"] else "—",
                "day_win_pct": round(lm["day_win_pct"], 1),
                "boot_p05_r_s": fmt_r(lm["boot_p05_r"]) if lm["n"] >= 5 else "—",
                "boot_prob_pos_s": f"{lm['boot_prob_pos_pct']:.0f}%" if lm["n"] >= 5 else "—",
                "collateral_s": (
                    f"+{siblings_helped} helped / -{siblings_hurt} hurt"
                    if prof_key == "NSE_STOCK"
                    else "This instrument only"
                ),
                "siblings_hurt": siblings_hurt,
                "verdict": verdict,
                "verdict_tone": v_tone,
                "actionable": actionable,
            }
        )

    filter_rows.sort(
        key=lambda r: (1 if r["is_legacy"] else 0, 0 if r["actionable"] else 1, -abs(r["impact_inr"]), -r["lane_n"])
    )

    # Pairwise Mix-and-Match Combinations (depth 2, deduplicated on trade event key)
    candidates = [r for r in filter_rows if (not r["is_legacy"]) and r["mode"] in ("LIVE", "SHADOW") and r["lane_n"] >= 5]
    combos: list[dict[str, Any]] = []
    redundant_pairs: list[dict[str, Any]] = []

    for a, b in combinations(candidates, 2):
        fa, fb = a["key"], b["key"]
        items_a = by_f_lane.get(fa, [])
        items_b = by_f_lane.get(fb, [])
        keys_a = {_ghost_dedup_key(x): x for x in items_a}
        keys_b = {_ghost_dedup_key(x): x for x in items_b}
        overlap = set(keys_a.keys()) & set(keys_b.keys())
        min_sz = min(len(keys_a), len(keys_b))
        overlap_pct = (len(overlap) / min_sz * 100.0) if min_sz > 0 else 0.0

        if a["mode"] == "LIVE" and b["mode"] == "LIVE" and min_sz >= 8 and overlap_pct >= 70.0:
            redundant_pairs.append(
                {
                    "pair": f"{fa} + {fb}",
                    "overlap_pct_s": f"{overlap_pct:.0f}%",
                    "overlap_n": len(overlap),
                    "detail": f"Both LIVE filters overlap on {len(overlap)}/{min_sz} blocked setups — consider keeping only the stronger one.",
                }
            )

        # Deduplicated combined toggle impact
        sign_a = 1.0 if a["mode"] == "LIVE" else -1.0
        sign_b = 1.0 if b["mode"] == "LIVE" else -1.0
        combined_events: dict[str, tuple[str, str, float, float]] = {}
        for k_ev, rec in keys_a.items():
            d = str(rec.get("exit_ts") or rec.get("entry_ts") or "")[:10]
            s = str(rec.get("symbol") or "").upper()
            combined_events[k_ev] = (d, s, _sf(rec.get("net_pnl_inr")) * sign_a, _sf(rec.get("net_r")) * sign_a)
        for k_ev, rec in keys_b.items():
            if k_ev in combined_events:
                continue  # Deduplicate overlapping trade event
            d = str(rec.get("exit_ts") or rec.get("entry_ts") or "")[:10]
            s = str(rec.get("symbol") or "").upper()
            combined_events[k_ev] = (d, s, _sf(rec.get("net_pnl_inr")) * sign_b, _sf(rec.get("net_r")) * sign_b)

        ev_n = len(combined_events)
        if ev_n < FILTER_LANE_MIN_GHOSTS:
            continue
        tot_imp = sum(v[2] for v in combined_events.values())
        avg_imp_r = sum(v[3] for v in combined_events.values()) / ev_n
        best_single = max(single_impacts.get(fa, 0.0), single_impacts.get(fb, 0.0))
        # Must strictly beat every simpler 1-filter toggle by at least ₹500
        if tot_imp < max(FILTER_MIN_IMPACT_INR, best_single + 500.0):
            continue
        if avg_imp_r < FILTER_MIN_ABS_R:
            continue

        by_day: dict[str, float] = defaultdict(float)
        by_sym: dict[str, float] = defaultdict(float)
        for d, s, imp, _ in combined_events.values():
            if d:
                by_day[d] += imp
            if s:
                by_sym[s] += imp
        t_days = len(by_day)
        d_wins = sum(1 for v in by_day.values() if v > 0.5)
        d_pct = (d_wins / t_days * 100.0) if t_days else 0.0
        if d_pct < FILTER_MIN_DAY_WIN_PCT:
            continue

        sib_hurt = sum(1 for sk, iv in by_sym.items() if sk != sym and iv < -250.0) if prof_key == "NSE_STOCK" else 0
        if prof_key == "NSE_STOCK" and sib_hurt > FILTER_MAX_SIBLINGS_HURT:
            continue

        act_a = f"{fa}: {a['mode']}→{a['proposed_mode']}"
        act_b = f"{fb}: {b['mode']}→{b['proposed_mode']}"
        combos.append(
            {
                "id": f"combo:{fa}+{fb}",
                "title": f"{act_a}  +  {act_b}",
                "changes": [
                    {"filter": fa, "old": a["mode"], "new": a["proposed_mode"]},
                    {"filter": fb, "old": b["mode"], "new": b["proposed_mode"]},
                ],
                "n": ev_n,
                "impact_inr": round(tot_imp, 2),
                "impact_s": fmt_inr(tot_imp),
                "avg_r_s": fmt_r(avg_imp_r),
                "day_win_s": f"{d_pct:.0f}% ({d_wins}/{t_days}d)",
                "marginal_over_single_s": fmt_inr(tot_imp - best_single),
                "collateral_s": f"{sib_hurt} syms hurt" if prof_key == "NSE_STOCK" else "1:1 Lane",
            }
        )

    combos.sort(key=lambda c: -c["impact_inr"])
    return filter_rows, combos[:5], redundant_pairs[:4]


def _compute_maturity(epoch_stats: dict[str, Any]) -> tuple[str, str, bool, str]:
    """Returns (badge_label, tone, gate_unlocked, reason)."""
    n = epoch_stats["n"]
    pf = epoch_stats["pf"]
    net = epoch_stats["net"]
    if n >= MIN_TRADES_GATE:
        return (
            f"Ready ({n}/{MIN_TRADES_GATE})",
            "pos",
            True,
            f"Enough trades collected ({n} trades since the last change) to evaluate performance reliably.",
        )
    if n >= EMERGENCY_MIN_TRADES and pf is not None and pf < EMERGENCY_MAX_PF and net <= EMERGENCY_MAX_NET:
        return (
            f"Emergency Review ({n}/{MIN_TRADES_GATE})",
            "neg",
            True,
            f"Heavy drawdown detected ({n} trades, PF {fmt_pf(pf)}, Net {fmt_inr(net)}) — early adjustment recommended.",
        )
    if n >= 10:
        return (
            f"Almost Ready ({n}/{MIN_TRADES_GATE})",
            "warn",
            False,
            f"Collecting data — {MIN_TRADES_GATE - n} more trades recommended before routine tweaks (you can still activate or pause anytime).",
        )
    return (
        f"Collecting ({n}/{MIN_TRADES_GATE})",
        "neu",
        False,
        f"Early sample — {MIN_TRADES_GATE - n} more trades recommended for full confidence (you can still activate or pause anytime).",
    )


def _format_diff_summary(diffs: list[dict[str, Any]], sym: str, prof_key: str) -> str:
    parts: list[str] = []
    for d in diffs:
        sc = str(d.get("scope") or "")
        if sc not in ("ALL", sym, prof_key):
            continue
        if d.get("summary"):
            parts.append(str(d["summary"]))
        else:
            parts.append(f"{d.get('key')}: {d.get('old')} → {d.get('new')}")
    return " · ".join(parts) if parts else "Config updated"


def _build_change_history(
    ledger: list[dict[str, Any]],
    sym_trades: list[dict[str, Any]],
    sym: str,
    prof_key: str,
) -> tuple[list[dict[str, Any]], str]:
    """Builds Before-vs-After epoch history for `sym`; returns (rows, current_epoch_ts)."""
    relevant = [
        e for e in ledger
        if sym in (e.get("affected_symbols") or []) or not e.get("affected_symbols")
    ]
    if not relevant:
        return [], ""

    # Determine epoch start boundary for the active epoch
    latest = relevant[-1]
    latest_ts = str(latest.get("ts") or "")
    latest_cp = str(latest.get("checkpoint") or "")

    # If only 1 baseline ledger entry exists, align epoch to active STRATEGY_CHECKPOINT trades
    if len(relevant) == 1:
        cp_trades = [t for t in sym_trades if t["checkpoint"] == latest_cp]
        pre_trades = [t for t in sym_trades if t["checkpoint"] != latest_cp]
        cur_st = _aggregate_group(cp_trades)
        pre_st = _aggregate_group(pre_trades)
        mat_lbl, mat_tone, _, _ = _compute_maturity(cur_st)
        verdict, v_tone = ("Baseline", "neu")
        if pre_st["n"] >= 5 and cur_st["n"] >= 5:
            if cur_st["exp"] > pre_st["exp"] + 50:
                verdict, v_tone = ("Improved", "pos")
            elif cur_st["exp"] < pre_st["exp"] - 50:
                verdict, v_tone = ("Weaker", "neg")
            else:
                verdict, v_tone = ("Unchanged", "warn")
        row = {
            "date": str(latest.get("date") or "—"),
            "config_hash": str(latest.get("config_hash") or "—"),
            "checkpoint": latest_cp or "baseline",
            "diff_summary": _format_diff_summary(latest.get("diffs") or [], sym, prof_key),
            "before_s": (
                f"{pre_st['n']} trades · WR {fmt_pct(pre_st['wr'], 0)} · PF {fmt_pf(pre_st['pf'])} · {fmt_inr(pre_st['exp'])}/trade"
                if pre_st["n"] > 0
                else "No prior period"
            ),
            "after_s": (
                f"{cur_st['n']} trades · WR {fmt_pct(cur_st['wr'], 0)} · PF {fmt_pf(cur_st['pf'])} · {fmt_inr(cur_st['exp'])}/trade"
                if cur_st["n"] > 0
                else "0 trades yet (Monitoring)"
            ),
            "after_net_s": fmt_inr(cur_st["net"]),
            "after_net_sign": _sign(cur_st["net"]),
            "status": mat_lbl if cur_st["n"] < MIN_TRADES_GATE else verdict,
            "status_tone": mat_tone if cur_st["n"] < MIN_TRADES_GATE else v_tone,
            "is_current": True,
        }
        return [row], f"cp:{latest_cp}"

    rows: list[dict[str, Any]] = []
    for idx, entry in enumerate(relevant):
        start_ts = str(entry.get("ts") or "")
        end_ts = str(relevant[idx + 1].get("ts") or "") if idx + 1 < len(relevant) else "9999-99-99"
        prev_start = str(relevant[idx - 1].get("ts") or "") if idx > 0 else ""

        after_t = [t for t in sym_trades if start_ts <= (t["entry_ts"] or t["exit_ts"]) < end_ts]
        before_t = [t for t in sym_trades if prev_start <= (t["entry_ts"] or t["exit_ts"]) < start_ts] if idx > 0 else []

        ast = _aggregate_group(after_t)
        bst = _aggregate_group(before_t)
        is_cur = idx == len(relevant) - 1
        if is_cur and ast["n"] < MIN_TRADES_GATE:
            st_lbl, st_tone = (f"Monitoring ({ast['n']}/{MIN_TRADES_GATE})", "warn")
        elif bst["n"] >= 5 and ast["n"] >= 5:
            if ast["exp"] > bst["exp"] + 50:
                st_lbl, st_tone = ("Improved", "pos")
            elif ast["exp"] < bst["exp"] - 50:
                st_lbl, st_tone = ("Weaker — Review", "neg")
            else:
                st_lbl, st_tone = ("Unchanged", "neu")
        else:
            st_lbl, st_tone = ("Recorded", "neu")

        rows.append(
            {
                "date": str(entry.get("date") or "—"),
                "config_hash": str(entry.get("config_hash") or "—"),
                "checkpoint": str(entry.get("checkpoint") or "—"),
                "diff_summary": _format_diff_summary(entry.get("diffs") or [], sym, prof_key),
                "before_s": (
                    f"{bst['n']}t · WR {fmt_pct(bst['wr'], 0)} · PF {fmt_pf(bst['pf'])} · {fmt_inr(bst['exp'])}/t"
                    if bst["n"] > 0
                    else "—"
                ),
                "after_s": (
                    f"{ast['n']}t · WR {fmt_pct(ast['wr'], 0)} · PF {fmt_pf(ast['pf'])} · {fmt_inr(ast['exp'])}/t"
                    if ast["n"] > 0
                    else "0t (Monitoring)"
                ),
                "after_net_s": fmt_inr(ast["net"]),
                "after_net_sign": _sign(ast["net"]),
                "status": st_lbl,
                "status_tone": st_tone,
                "is_current": is_cur,
            }
        )
    rows.reverse()
    return rows, latest_ts


def build_instrument_lab_payload(
    read_jsonl_fn: Callable[[Path], list[dict[str, Any]]],
    rdir: Path,
    *,
    symbol: str = "CRUDEOIL",
    checkpoints_dir: Path | None = None,
) -> dict[str, Any]:
    cp_dir = checkpoints_dir or cfg.CHECKPOINTS_DIR
    ledger, cur_snap, cur_hash = _sync_config_ledger(read_jsonl_fn, cp_dir)

    raw_trades = read_jsonl_fn(rdir / "trades.jsonl")
    raw_shadows = read_jsonl_fn(rdir / "shadow_trades.jsonl")
    raw_ghosts = read_jsonl_fn(rdir / "shadow_ghosts.jsonl")
    shadow_by_id = {str(s.get("trade_id") or ""): s for s in raw_shadows if s.get("trade_id")}
    variant_keys = _resolve_variant_keys(raw_shadows)
    all_norm = _normalize_trades(
        raw_trades, shadow_by_id, "LIVE", variant_keys=variant_keys
    )

    instruments = _all_instruments()
    valid_syms = {s for s, _, _ in instruments}
    sel_sym = (symbol or "CRUDEOIL").strip().upper()
    if sel_sym not in valid_syms:
        sel_sym = "CRUDEOIL"

    trades_by_sym: dict[str, list[dict[str, Any]]] = defaultdict(list)
    trades_by_lane: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in all_norm:
        trades_by_sym[t["symbol"].upper()].append(t)
        trades_by_lane[t["lane"].upper()].append(t)

    def _epoch_trades_for(sym_k: str) -> list[dict[str, Any]]:
        s_trades = trades_by_sym.get(sym_k, [])
        rel = [e for e in ledger if sym_k in (e.get("affected_symbols") or []) or not e.get("affected_symbols")]
        if len(rel) <= 1:
            cp = str(cur_snap.get("strategy_checkpoint") or "")
            return [t for t in s_trades if t["checkpoint"] == cp]
        start_ts = str(rel[-1].get("ts") or "")
        return [t for t in s_trades if (t["entry_ts"] or t["exit_ts"]) >= start_ts]

    # Build 10-instrument left-rail roster
    paused_set = {str(x).upper() for x in getattr(cfg, "PAUSED_SYMBOLS", ())}
    roster: list[dict[str, Any]] = []
    for s, pk, ln in instruments:
        s_all = trades_by_sym.get(s, [])
        s_ep = _epoch_trades_for(s)
        st_all = _aggregate_group(s_all)
        st_ep = _aggregate_group(s_ep)
        mat_lbl, mat_tone, unlocked, _ = _compute_maturity(st_ep)
        u_setups, active_setups, _ = _symbol_allowed_setups(s, pk)
        lots = int((getattr(cfg, "FIXED_LOTS_BY_SYMBOL", {}) or {}).get(s, 1))
        roster.append(
            {
                "symbol": s,
                "profile_key": pk,
                "lane": ln,
                "lane_short": ln.replace("MCX_", "").replace("NSE_", ""),
                "lots": lots,
                "paused": s in paused_set,
                "setups_s": f"{len(active_setups)}/{len(u_setups)}",
                "epoch_n": st_ep["n"],
                "all_n": st_all["n"],
                "net_s": fmt_inr(st_all["net"]),
                "net_sign": _sign(st_all["net"]),
                "pf_s": fmt_pf(st_all["pf"]),
                "last10_s": fmt_r(st_all["last10_r"]) if st_all["n"] else "—",
                "last10_sign": _sign(st_all["last10_r"], 0.05) if st_all["n"] else 0,
                "maturity": mat_lbl,
                "maturity_tone": mat_tone,
                "gate_unlocked": unlocked,
                "selected": s == sel_sym,
            }
        )

    # Build 360° payload for selected instrument
    sel_prof_key = next(pk for s, pk, _ in instruments if s == sel_sym)
    sel_lane = next(ln for s, _, ln in instruments if s == sel_sym)
    prof = cfg.get_symbol_profile(sel_sym, sel_prof_key)
    sym_all = trades_by_sym.get(sel_sym, [])
    sym_ep = _epoch_trades_for(sel_sym)
    lane_all = trades_by_lane.get(sel_lane, [])

    st_all = _aggregate_group(sym_all)
    st_ep = _aggregate_group(sym_ep)
    mat_lbl, mat_tone, gate_unlocked, mat_reason = _compute_maturity(st_ep)

    u_setups, active_setups, blocked_setups = _symbol_allowed_setups(sel_sym, sel_prof_key)
    active_filters = _profile_filters_map(sel_prof_key)
    cur_lots = int((getattr(cfg, "FIXED_LOTS_BY_SYMBOL", {}) or {}).get(sel_sym, 1))

    # Active config strip
    live_flt_cnt = sum(1 for v in active_filters.values() if v == "LIVE")
    sh_flt_cnt = sum(1 for v in active_filters.values() if v == "SHADOW")
    eff_start, eff_end = clock.effective_entry_window(
        prof, clock.now_ist(), symbol=sel_sym
    )
    prof_start, prof_end = clock.effective_entry_window(prof, clock.now_ist(), symbol=None)
    sym_wins = getattr(cfg, "SYMBOL_ENTRY_WINDOWS", {}) or {}
    has_custom_window = sel_sym in sym_wins
    ladder_rungs: list[tuple[float, str]] = []
    if float(prof.rung03_arm_r) > 0:
        ladder_rungs.append((float(prof.rung03_arm_r), f"R0.3({prof.rung03_arm_r:.2f}R)"))
    ladder_rungs.append((float(prof.rung1_arm_r), f"R1({prof.rung1_arm_r:.2f}R)"))
    r2_lbl = (
        f"R2({prof.rung2_arm_r:.2f}R)+Trail({prof.post_rung2_trail_r:.2f}R)"
        if float(prof.post_rung2_trail_r) > 0
        else f"R2({prof.rung2_arm_r:.2f}R)"
    )
    ladder_rungs.append((float(prof.rung2_arm_r), r2_lbl))
    for pair in (getattr(prof, "extra_rungs", ()) or ()):
        ladder_rungs.append((float(pair[0]), f"Lock({float(pair[0]):.2f}R→{float(pair[1]):.2f}R)"))
    ladder_rungs.sort(key=lambda x: x[0])
    active_config = {
        "symbol": sel_sym,
        "profile_key": sel_prof_key,
        "lane": sel_lane,
        "is_mcx": sel_prof_key in ("CRUDEOIL", "NATGASMINI"),
        "lots": cur_lots,
        "paused": sel_sym in paused_set,
        "max_lots_cap": int(prof.max_lots_cap),
        "entry_start_hhmm": int(eff_start),
        "entry_end_hhmm": int(eff_end),
        "entry_window_s": f"{int(eff_start):04d}–{int(eff_end):04d} IST",
        "has_custom_window": has_custom_window,
        "profile_window_s": f"{int(prof_start):04d}–{int(prof_end):04d} IST",
        "sl_atr_mult": round(float(prof.sl_atr_mult), 2),
        "ladder_s": " → ".join(
            [lbl for _r, lbl in ladder_rungs]
            + [
                f"R3({prof.rung3_target_r:.2f}R)"
                if float(prof.rung3_target_r) > 0.0
                else "Runner (Trail)"
            ]
        ),
        "active_setups": active_setups,
        "blocked_setups": blocked_setups,
        "filters_s": f"{live_flt_cnt} Live · {sh_flt_cnt} Shadow",
        "checkpoint": str(cur_snap.get("strategy_checkpoint") or ""),
        "config_hash": cur_hash,
    }

    # Setup Matrix (all valid lane setups + any historical setup traded on this symbol)
    by_setup_all: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_setup_ep: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in sym_all:
        by_setup_all[t["setup"]].append(t)
    for t in sym_ep:
        by_setup_ep[t["setup"]].append(t)
    valid_lane_set = set(u_setups)
    all_setup_names = list(dict.fromkeys(u_setups + sorted(by_setup_all.keys())))

    setup_rows: list[dict[str, Any]] = []
    auto_recommendations: list[dict[str, Any]] = []

    for sname in all_setup_names:
        is_enabled = sname in active_setups
        is_legacy = sname not in valid_lane_set
        s_st = _aggregate_group(by_setup_all.get(sname, []))
        ep_st = _aggregate_group(by_setup_ep.get(sname, []))
        ev_st = ep_st if ep_st["n"] >= 5 else s_st

        rec_action = None
        if is_legacy:
            verdict, v_tone = ("Legacy", "neu")
        elif not is_enabled:
            verdict, v_tone = ("Paused", "neu")
        elif not gate_unlocked:
            verdict, v_tone = (f"Collecting ({st_ep['n']}/{MIN_TRADES_GATE})", "neu")
        elif ev_st["n"] >= 8 and ev_st["net"] < -500 and (ev_st["pf"] is not None and ev_st["pf"] < 0.75):
            verdict, v_tone = ("Consider Pausing", "neg")
            rec_action = "DISABLE"
        elif ev_st["n"] >= 5 and ev_st["net"] > 500 and (ev_st["pf"] is None or ev_st["pf"] >= 1.35):
            verdict, v_tone = ("Top Performer", "pos")
        else:
            verdict, v_tone = ("Active", "neu")

        row_obj = {
            "setup": sname,
            "enabled": is_enabled,
            "is_legacy": is_legacy,
            "n": s_st["n"],
            "ep_n": ep_st["n"],
            "wl_s": f"{s_st['n']} ({s_st['wins']}W/{s_st['losses']}L)",
            "wr_s": fmt_pct(s_st["wr"], 0) if s_st["n"] else "—",
            "pf_s": fmt_pf(s_st["pf"]) if s_st["n"] else "—",
            "net_s": fmt_inr(s_st["net"]) if s_st["n"] else "₹0",
            "net_sign": _sign(s_st["net"]),
            "net_val": round(s_st["net"], 2),
            "ex_best_s": fmt_inr(s_st["net_ex_best"]) if s_st["n"] else "—",
            "last10_s": fmt_r(s_st["last10_r"]) if s_st["n"] else "—",
            "last10_sign": _sign(s_st["last10_r"], 0.05) if s_st["n"] else 0,
            "gb_s": fmt_inr(s_st["giveback_inr"], signed=False) if s_st["n"] else "₹0",
            "verdict": verdict,
            "verdict_tone": v_tone,
            "recommended": rec_action is not None,
        }
        setup_rows.append(row_obj)

        if rec_action == "DISABLE":
            auto_recommendations.append(
                {
                    "id": f"setup:{sel_sym}:{sname}",
                    "kind": "setup",
                    "scope": sel_sym,
                    "title": f"Pause {sname} on {sel_sym}",
                    "param_key": f"SYMBOL_ALLOWED_SETUPS['{sel_sym}']",
                    "old_val": f"{sname} Active",
                    "new_val": f"{sname} Paused",
                    "evidence": f"n={ev_st['n']} · WR {fmt_pct(ev_st['wr'], 0)} · PF {fmt_pf(ev_st['pf'])} · Net {fmt_inr(ev_st['net'])} · Last-10 {fmt_r(ev_st['last10_r'])}",
                    "tone": "neg",
                }
            )

    setup_rows.sort(key=lambda r: (0 if r["enabled"] else (1 if not r["is_legacy"] else 2), r["net_val"], -r["n"]))

    # Filter Analysis + Pairwise Mix-and-Match
    filter_rows, filter_combos, redundant_pairs = _build_filter_analysis(
        raw_ghosts, sel_sym, sel_prof_key, sel_lane, active_filters
    )
    for fr in filter_rows:
        if fr["actionable"]:
            auto_recommendations.append(
                {
                    "id": f"filter:{sel_prof_key}:{fr['key']}",
                    "kind": "filter",
                    "scope": sel_prof_key,
                    "title": f"{fr['verdict']}: {fr['label']} ({sel_prof_key})",
                    "param_key": f"FILTER_ACTION_BY_PROFILE['{sel_prof_key}']['{fr['key']}']",
                    "old_val": fr["mode"],
                    "new_val": fr["proposed_mode"],
                    "evidence": f"Lane n={fr['lane_n']} · Impact {fr['impact_s']} · Avg {fr['lane_r_s']} · Day-Win {fr['day_win_s']} · {fr['collateral_s']}",
                    "tone": fr["verdict_tone"],
                }
            )

    # Hourly Timing Buckets (Symbol vs Lane)
    by_hr_sym: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_hr_lane: dict[str, list[dict[str, Any]]] = defaultdict(list)
    hr_labels: dict[str, str] = {}
    for t in sym_all:
        hid, hlbl = _hour_bucket_for_ts(t["entry_ts"] or t["exit_ts"])
        hr_labels[hid] = hlbl
        by_hr_sym[hid].append(t)
    for t in lane_all:
        hid, hlbl = _hour_bucket_for_ts(t["entry_ts"] or t["exit_ts"])
        hr_labels[hid] = hlbl
        by_hr_lane[hid].append(t)

    timing_rows: list[dict[str, Any]] = []
    for hid in sorted(by_hr_sym.keys()):
        hs = _aggregate_group(by_hr_sym[hid])
        hl = _aggregate_group(by_hr_lane.get(hid, []))
        is_bleed = bool(
            gate_unlocked
            and hs["n"] >= 5
            and hs["net"] < -500
            and (hs["pf"] is not None and hs["pf"] < 0.65)
            and hl["net"] < 0
        )
        timing_rows.append(
            {
                "hour_id": hid,
                "label": hr_labels.get(hid, hid),
                "sym_n": hs["n"],
                "sym_wl_s": f"{hs['n']} ({hs['wins']}W/{hs['losses']}L)",
                "sym_wr_s": fmt_pct(hs["wr"], 0),
                "sym_net_s": fmt_inr(hs["net"]),
                "sym_net_sign": _sign(hs["net"]),
                "sym_pf_s": fmt_pf(hs["pf"]),
                "lane_n": hl["n"],
                "lane_net_s": fmt_inr(hl["net"]),
                "lane_net_sign": _sign(hl["net"]),
                "verdict": "Avoid Window" if is_bleed else ("Strong Window" if hs["net"] > 500 and hs["n"] >= 5 else "Normal"),
                "verdict_tone": "neg" if is_bleed else ("pos" if hs["net"] > 500 and hs["n"] >= 5 else "neu"),
                "actionable": is_bleed,
            }
        )

    # Shadow Exit Comparison (Symbol + Lane)
    sym_bakeoff = _build_shadow_bakeoff(sym_all, variant_keys=variant_keys)
    lane_bakeoff_map = {
        b["variant"]: b
        for b in _build_shadow_bakeoff(lane_all, variant_keys=variant_keys)
    }
    exit_rows: list[dict[str, Any]] = []
    for sb in sym_bakeoff:
        lb = lane_bakeoff_map.get(sb["variant"]) or {}
        is_leg = bool(sb.get("is_legacy", False))
        exit_rows.append(
            {
                "variant": sb["variant"],
                "is_live": sb["is_live"],
                "is_legacy": is_leg,
                "sym_wl_s": sb["wl_s"],
                "sym_pf_s": sb["pf_s"],
                "sym_net_s": sb["net_s"],
                "sym_net_sign": sb["net_sign"],
                "sym_delta_s": sb["delta_s"],
                "sym_delta_sign": sb["delta_sign"],
                "lane_delta_s": lb.get("delta_s", "—"),
                "lane_delta_sign": lb.get("delta_sign", 0),
                "lane_day_win_s": lb.get("day_win_pct_s", "—"),
                "verdict": "Active Live" if sb["is_live"] else ("Legacy" if is_leg else lb.get("verdict", sb["verdict"])),
                "verdict_tone": "neu" if (sb["is_live"] or is_leg) else lb.get("verdict_tone", sb["verdict_tone"]),
                "promote_ready": (not is_leg) and bool(lb.get("promote_ready", False)) and gate_unlocked,
            }
        )

    # Auto-Diff Change History & Before-vs-After
    change_history, epoch_marker = _build_change_history(ledger, sym_all, sel_sym, sel_prof_key)
    boot_r = _bootstrap_expectancy([_sf(t.get("_net_r")) for t in sym_all]) if len(sym_all) >= 5 else None
    boot_net = _bootstrap_expectancy([_sf(t.get("_net")) for t in sym_all]) if len(sym_all) >= 5 else None

    return {
        "meta": {
            "today_iso": clock.today_ist().isoformat(),
            "min_trades_gate": MIN_TRADES_GATE,
            "filter_lane_min_ghosts": FILTER_LANE_MIN_GHOSTS,
            "config_hash": cur_hash,
            "checkpoint": str(cur_snap.get("strategy_checkpoint") or ""),
            "ledger_entries": len(ledger),
        },
        "roster": roster,
        "selected": {
            "symbol": sel_sym,
            "profile_key": sel_prof_key,
            "lane": sel_lane,
            "maturity": {
                "label": mat_lbl,
                "tone": mat_tone,
                "gate_unlocked": gate_unlocked,
                "reason": mat_reason,
                "epoch_n": st_ep["n"],
                "all_n": st_all["n"],
                "epoch_marker": epoch_marker,
                "all_net_s": fmt_inr(st_all["net"]),
                "all_net_sign": _sign(st_all["net"]),
                "all_pf_s": fmt_pf(st_all["pf"]),
                "all_wr_s": fmt_pct(st_all["wr"], 1),
                "all_ex_best_s": fmt_inr(st_all["net_ex_best"]),
                "all_last10_s": fmt_r(st_all["last10_r"]) if st_all["n"] else "—",
                "epoch_net_s": fmt_inr(st_ep["net"]),
                "epoch_net_sign": _sign(st_ep["net"]),
                "epoch_pf_s": fmt_pf(st_ep["pf"]),
                "boot_r_p05_s": fmt_r(boot_r["p05"]) if boot_r else "—",
                "boot_r_p50_s": fmt_r(boot_r["p50"]) if boot_r else "—",
                "boot_r_p95_s": fmt_r(boot_r["p95"]) if boot_r else "—",
                "boot_net_p05_s": fmt_inr(boot_net["p05"]) if boot_net else "—",
                "boot_prob_pos_s": f"{boot_r['prob_pos_pct']:.0f}%" if boot_r else "—",
                "boot_edge_confirmed": bool(boot_r and boot_r["prob_pos_pct"] >= FILTER_MIN_BOOT_PROB_POS),
            },
            "active_config": active_config,
            "recommendations": auto_recommendations,
            "setups": setup_rows,
            "filters": filter_rows,
            "filter_combos": filter_combos,
            "redundant_pairs": redundant_pairs,
            "timings": timing_rows,
            "exits": exit_rows,
            "change_history": change_history,
        },
    }


# ---------------------------------------------------------------------------
# Live Click-to-Apply Parameter Updates (AST-safe, backed up, hot-reloaded)
# ---------------------------------------------------------------------------

def _find_top_level_assign(
    tree: ast.Module, name: str
) -> tuple[int, int, ast.AST, str | None]:
    """Finds a top-level `NAME: Ann = val` or `NAME = val` node in `trading_params.py`."""
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == name:
            if node.value is None or node.end_lineno is None:
                raise ValueError(f"Unsupported annotated assignment for {name}")
            ann_src = ast.unparse(node.annotation) if hasattr(ast, "unparse") else ""
            return node.lineno, node.end_lineno, node.value, ann_src
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id == name:
                    if node.end_lineno is None:
                        raise ValueError(f"Unsupported assignment for {name}")
                    return node.lineno, node.end_lineno, node.value, None
    raise KeyError(f"Constant '{name}' not found in trading_params.py")


def _fmt_str_tuple(items: tuple[str, ...]) -> str:
    if not items:
        return "()"
    if len(items) == 1:
        return f"({json.dumps(items[0])},)"
    return "(" + ", ".join(json.dumps(x) for x in items) + ")"


def _format_params_block(name: str, value: Any, ann: str | None) -> str:
    header = f"{name}: {ann} = " if ann else f"{name} = "
    if name == "PAUSED_SYMBOLS":
        items = tuple(str(x).upper() for x in value)
        if not items:
            return f"{header}()"
        inner = "\n".join(f"    {json.dumps(x)}," for x in items)
        return f"{header}(\n{inner}\n)"

    if name == "FIXED_LOTS_BY_SYMBOL":
        lines = [f"{header}{{"]
        for k, v in value.items():
            lines.append(f"    {json.dumps(str(k))}: {int(v)},")
        lines.append("}")
        return "\n".join(lines)

    if name == "SYMBOL_ENTRY_WINDOWS":
        if not value:
            return f"{header}{{}}"
        lines = [f"{header}{{"]
        for k, (st, en) in value.items():
            lines.append(f"    {json.dumps(str(k))}: ({int(st)}, {int(en)}),")
        lines.append("}")
        return "\n".join(lines)

    if name == "SYMBOL_ALLOWED_SETUPS":
        lines = [f"{header}{{"]
        for k, setups in value.items():
            tup_s = _fmt_str_tuple(tuple(str(s) for s in setups))
            lines.append(f"    {json.dumps(str(k))}: {tup_s},")
        lines.append("}")
        return "\n".join(lines)

    if name == "FILTER_ACTION_BY_PROFILE":
        lines = [f"{header}{{"]
        for pk, fmap in value.items():
            lines.append(f"    {json.dumps(str(pk))}: {{")
            for fk, fv in fmap.items():
                lines.append(f"        {json.dumps(str(fk))}: {json.dumps(str(fv))},")
            lines.append("    },")
        lines.append("}")
        return "\n".join(lines)

    raise ValueError(f"Unsupported constant formatter for {name}")


def _valid_hhmm(val: Any) -> int:
    iv = int(val)
    hh, mm = divmod(iv, 100)
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError(f"Invalid IST time: {val}")
    return iv


def apply_instrument_lab_action(
    action: str,
    payload: dict[str, Any],
    *,
    params_path: Path | None = None,
    checkpoints_dir: Path | None = None,
    reload_live: bool = True,
) -> dict[str, Any]:
    """Applies a validated live edit from Instrument Lab to `trading_params.py`.

    Creates a timestamped backup in `checkpoints/params_history/`, validates
    syntax with `compile()`, writes atomically, and hot-reloads `core.config`
    with automatic rollback if `validate_config()` rejects the change.
    """
    act = str(action or "").strip().lower()
    data = payload if isinstance(payload, dict) else {}
    target_path = (
        Path(params_path)
        if params_path is not None
        else (Path(__file__).resolve().parent.parent / "trading_params.py")
    )
    cp_dir = (
        Path(checkpoints_dir)
        if checkpoints_dir is not None
        else (cfg.CHECKPOINTS_DIR / "params_history")
    )

    instruments = _all_instruments()
    prof_by_sym = {s: pk for s, pk, _ in instruments}
    valid_profiles = set(cfg.PROFILES.keys())

    with _PARAMS_WRITE_LOCK:
        try:
            orig_src = target_path.read_text(encoding="utf-8")
            tree = ast.parse(orig_src, filename=str(target_path))
        except (OSError, SyntaxError, ValueError) as exc:
            return {"ok": False, "error": f"Could not read trading_params.py: {exc}"}

        const_name = ""
        new_value: Any = None
        msg = ""

        try:
            if act == "toggle_pause":
                sym = str(data.get("symbol") or "").strip().upper()
                if sym not in prof_by_sym:
                    return {"ok": False, "error": f"Unknown instrument: {sym}"}
                paused_flag = bool(data.get("paused"))
                const_name = "PAUSED_SYMBOLS"
                lineno, end_lineno, val_node, ann = _find_top_level_assign(tree, const_name)
                cur = list(ast.literal_eval(val_node))
                cur_up = [str(x).upper() for x in cur]
                if paused_flag:
                    if sym not in cur_up:
                        cur_up.append(sym)
                    msg = f"Paused {sym} — new entries stopped immediately."
                else:
                    cur_up = [x for x in cur_up if x != sym]
                    msg = f"Activated {sym} — trading resumed immediately."
                new_value = tuple(cur_up)

            elif act == "set_lots":
                sym = str(data.get("symbol") or "").strip().upper()
                if sym not in prof_by_sym:
                    return {"ok": False, "error": f"Unknown instrument: {sym}"}
                prof = cfg.get_symbol_profile(sym, prof_by_sym[sym])
                raw_lots = data.get("lots")
                if raw_lots is None or isinstance(raw_lots, bool):
                    return {"ok": False, "error": f"Invalid lots value for {sym}: must be an integer."}
                try:
                    lots = int(raw_lots)
                except (TypeError, ValueError):
                    return {"ok": False, "error": f"Invalid lots value for {sym}: {raw_lots!r}"}
                max_cap = int(prof.max_lots_cap)
                if lots < 1 or lots > max_cap:
                    return {
                        "ok": False,
                        "error": f"Lots for {sym} must be between 1 and {max_cap} (use Pause Trading to stop entries).",
                    }
                const_name = "FIXED_LOTS_BY_SYMBOL"
                lineno, end_lineno, val_node, ann = _find_top_level_assign(tree, const_name)
                cur_map = dict(ast.literal_eval(val_node))
                cur_map[sym] = lots
                new_value = cur_map
                msg = f"Updated {sym} lot size to {lots} lot{'s' if lots != 1 else ''}."

            elif act == "set_window":
                sym = str(data.get("symbol") or "").strip().upper()
                if sym not in prof_by_sym:
                    return {"ok": False, "error": f"Unknown instrument: {sym}"}
                st_raw = data.get("start_hhmm")
                en_raw = data.get("end_hhmm")
                const_name = "SYMBOL_ENTRY_WINDOWS"
                lineno, end_lineno, val_node, ann = _find_top_level_assign(tree, const_name)
                cur_map = dict(ast.literal_eval(val_node))
                if st_raw is None and en_raw is None:
                    cur_map.pop(sym, None)
                    msg = f"Reset {sym} trading window to profile default."
                else:
                    st = _valid_hhmm(st_raw)
                    en = _valid_hhmm(en_raw)
                    if st >= en:
                        return {"ok": False, "error": "Start time must be earlier than end time."}
                    cur_map[sym] = (st, en)
                    msg = f"Updated {sym} trading window to {st:04d}–{en:04d} IST."
                new_value = cur_map

            elif act == "toggle_setup":
                sym = str(data.get("symbol") or "").strip().upper()
                if sym not in prof_by_sym:
                    return {"ok": False, "error": f"Unknown instrument: {sym}"}
                prof_key = prof_by_sym[sym]
                setup = str(data.get("setup") or "").strip()
                valid_setups = LANE_VALID_SETUPS.get(prof_key, ())
                if setup not in valid_setups:
                    return {"ok": False, "error": f"Setup '{setup}' is not supported for {sym}."}
                enabled_flag = bool(data.get("enabled"))
                const_name = "SYMBOL_ALLOWED_SETUPS"
                lineno, end_lineno, val_node, ann = _find_top_level_assign(tree, const_name)
                cur_map = dict(ast.literal_eval(val_node))
                cur_list = list(cur_map.get(sym, cfg.get_symbol_profile(sym, prof_key).allowed_setups))
                if enabled_flag:
                    if setup not in cur_list:
                        cur_list.append(setup)
                    # Keep canonical lane order
                    order = {s: i for i, s in enumerate(valid_setups)}
                    cur_list.sort(key=lambda s: order.get(s, 99))
                    msg = f"Activated {setup} on {sym}."
                else:
                    cur_list = [s for s in cur_list if s != setup]
                    if not cur_list:
                        return {
                            "ok": False,
                            "error": "Keep at least 1 active setup, or use Pause Trading instead.",
                        }
                    msg = f"Paused {setup} on {sym}."
                cur_map[sym] = tuple(cur_list)
                new_value = cur_map

            elif act == "toggle_filter":
                prof_key = str(data.get("profile_key") or "").strip().upper()
                if prof_key not in valid_profiles:
                    return {"ok": False, "error": f"Unknown profile: {prof_key}"}
                flt = _clean_filter_key(str(data.get("filter") or ""))
                mode = str(data.get("mode") or "").strip().upper()
                valid_filters = set((getattr(cfg, "FILTER_ACTION", {}) or {}).keys())
                if not flt:
                    return {"ok": False, "error": "Filter name is required."}
                if flt not in valid_filters:
                    return {"ok": False, "error": f"Filter '{flt}' is retired and not active in this version."}
                if mode not in ("LIVE", "SHADOW", "OFF"):
                    return {"ok": False, "error": f"Invalid filter mode: {mode}"}
                const_name = "FILTER_ACTION_BY_PROFILE"
                lineno, end_lineno, val_node, ann = _find_top_level_assign(tree, const_name)
                cur_map = {k: dict(v) for k, v in ast.literal_eval(val_node).items()}
                cur_map.setdefault(prof_key, {})[flt] = mode
                new_value = cur_map
                scope_note = " (applies to all 8 NSE stocks)" if prof_key == "NSE_STOCK" else f" ({prof_key})"
                msg = f"Switched {_filter_label(flt)}{scope_note} to {mode}."

            elif act == "apply_filter_pair":
                prof_key = str(data.get("profile_key") or "").strip().upper()
                if prof_key not in valid_profiles:
                    return {"ok": False, "error": f"Unknown profile: {prof_key}"}
                changes = data.get("changes")
                if not isinstance(changes, list) or not changes:
                    return {"ok": False, "error": "No filter changes provided."}
                valid_filters = set((getattr(cfg, "FILTER_ACTION", {}) or {}).keys())
                const_name = "FILTER_ACTION_BY_PROFILE"
                lineno, end_lineno, val_node, ann = _find_top_level_assign(tree, const_name)
                cur_map = {k: dict(v) for k, v in ast.literal_eval(val_node).items()}
                prof_fmap = cur_map.setdefault(prof_key, {})
                parts: list[str] = []
                for ch in changes:
                    if not isinstance(ch, dict):
                        return {"ok": False, "error": "Invalid filter change entry."}
                    flt = _clean_filter_key(str(ch.get("filter") or ""))
                    mode = str(ch.get("mode") or ch.get("new") or "").strip().upper()
                    if not flt or mode not in ("LIVE", "SHADOW", "OFF"):
                        return {"ok": False, "error": f"Invalid filter change: {ch}"}
                    if flt not in valid_filters:
                        return {"ok": False, "error": f"Filter '{flt}' is retired and not active in this version."}
                    prof_fmap[flt] = mode
                    parts.append(f"{_filter_label(flt)} → {mode}")
                new_value = cur_map
                msg = f"Applied filter pair on {prof_key}: {', '.join(parts)}."

            else:
                return {"ok": False, "error": f"Unsupported action: {act}"}

        except (KeyError, ValueError, TypeError, SyntaxError) as exc:
            return {"ok": False, "error": str(exc)}

        # Splice formatted block into source and verify syntax before writing
        lines = orig_src.splitlines(keepends=True)
        replacement = _format_params_block(const_name, new_value, ann) + "\n"
        new_src = "".join(lines[: lineno - 1]) + replacement + "".join(lines[end_lineno:])

        try:
            compile(new_src, str(target_path), "exec")
        except SyntaxError as exc:
            return {"ok": False, "error": f"Generated config failed syntax check: {exc}"}

        # Timestamped backup before atomic replace
        ts = clock.now_ist().strftime("%Y%m%d_%H%M%S")
        cp_dir.mkdir(parents=True, exist_ok=True)
        backup_path = cp_dir / f"trading_params_{ts}_lab_ui.py"
        try:
            shutil.copy2(target_path, backup_path)
            tmp_path = target_path.with_suffix(".py.tmp")
            with tmp_path.open("w", encoding="utf-8") as fh:
                fh.write(new_src)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, target_path)
        except OSError as exc:
            return {"ok": False, "error": f"Failed writing trading_params.py: {exc}"}

        if reload_live:
            try:
                cfg.reload_params()
                cfg.validate_config()
            except (OSError, RuntimeError, ValueError, TypeError, KeyError, SyntaxError, ImportError) as exc:
                try:
                    shutil.copy2(backup_path, target_path)
                    cfg.reload_params()
                except (OSError, RuntimeError, ValueError, ImportError) as rb_exc:
                    log.warning("Rollback failed after config validation error: %s", rb_exc)
                return {"ok": False, "error": f"Config validation failed (rolled back): {exc}"}

        return {
            "ok": True,
            "message": msg,
            "backup": backup_path.name,
        }

