"""Server-side 360° Instrument Lab, Pairwise Filter Mix-and-Match & Auto-Diff Config Ledger.

Pure read-only analysis + config-diff ledger (`checkpoints/config_ledger.jsonl`).
Never mutates `trading_params.py` or any backend strategy/execution state.

Guardrails enforced server-side:
  1. 20-Trade Statistical Gate: recommendations unlock at n >= 20 in current epoch
     (or Emergency Bleed Override: n >= 10, PF < 0.40, Net <= -₹5,000).
  2. Pairwise Filter Mix-and-Match (depth <= 2): evaluates single-filter toggles and
     2-filter combinations with sample (>=20 lane ghosts), marginal edge (>=₹1,500 & |AvgR|>=0.15),
     day-consistency (>=60% days), and NSE_STOCK sibling collateral check (<=2 stocks hurt).
  3. Auto-Diff Config Ledger: hashes canonical `trading_params.py` state on load; any edit
     automatically appends a diff entry and starts a new Before-vs-After monitoring epoch.
"""

from __future__ import annotations

from collections import defaultdict
import hashlib
from itertools import combinations
import json
import math
from pathlib import Path
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple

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


def _all_instruments() -> List[Tuple[str, str, str]]:
    """Returns canonical (symbol, profile_key, lane) tuples for the 10-instrument universe."""
    out: List[Tuple[str, str, str]] = [
        ("CRUDEOIL", "CRUDEOIL", "MCX_CRUDE"),
        ("NATGASMINI", "NATGASMINI", "MCX_NATGAS"),
    ]
    for sym in cfg.STOCK_UNIVERSE:
        out.append((str(sym).upper(), "NSE_STOCK", "NSE_STOCKS"))
    return out


def _profile_filters_map(prof_key: str) -> Dict[str, str]:
    base = dict(getattr(cfg, "FILTER_ACTION", {}) or {})
    overrides = (getattr(cfg, "FILTER_ACTION_BY_PROFILE", {}) or {}).get(prof_key) or {}
    base.update(overrides)
    return {str(k): str(v).upper() for k, v in sorted(base.items())}


def _symbol_allowed_setups(sym: str, prof_key: str) -> Tuple[List[str], List[str], List[str]]:
    """Returns (all_profile_setups, active_setups, blocked_setups)."""
    prof = cfg.PROFILES[prof_key]
    profile_all = list(prof.allowed_setups)
    sym_allowed_map = getattr(cfg, "SYMBOL_ALLOWED_SETUPS", {}) or {}
    if sym in sym_allowed_map:
        allowed = [str(s) for s in sym_allowed_map[sym]]
    else:
        allowed = list(profile_all)
    blocked: List[str] = []
    active = list(allowed)
    universe = list(dict.fromkeys(profile_all + allowed))
    return universe, active, blocked


def _build_canonical_config_snapshot() -> Dict[str, Any]:
    """Deterministic snapshot of all tunable trading_params knobs for auto-diffing."""
    lots_map = getattr(cfg, "FIXED_LOTS_BY_SYMBOL", {}) or {}
    symbols_cfg: Dict[str, Any] = {}
    profiles_cfg: Dict[str, Any] = {}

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

    for sym, prof_key, _ in _all_instruments():
        _, active, blocked = _symbol_allowed_setups(sym, prof_key)
        symbols_cfg[sym] = {
            "profile": prof_key,
            "lots": int(lots_map.get(sym, 1)),
            "active_setups": sorted(active),
            "blocked_setups": sorted(blocked),
        }

    return {
        "strategy_version": str(getattr(cfg, "STRATEGY_VERSION", "")),
        "strategy_checkpoint": str(getattr(cfg, "STRATEGY_CHECKPOINT", "")),
        "profiles": profiles_cfg,
        "symbols": symbols_cfg,
    }


def _hash_snapshot(snap: Dict[str, Any]) -> str:
    # Hash tunable knobs only
    core_obj = {
        "strategy_version": snap.get("strategy_version"),
        "profiles": snap.get("profiles"),
        "symbols": snap.get("symbols"),
    }
    raw = json.dumps(core_obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:12]


def _diff_snapshots(
    prev: Dict[str, Any], cur: Dict[str, Any]
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Computes exact key-level diffs and affected symbols between two config snapshots."""
    diffs: List[Dict[str, Any]] = []
    affected: set = set()
    inst_by_prof: Dict[str, List[str]] = defaultdict(list)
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

    return diffs, sorted(affected)


_LEDGER_LOCK = threading.Lock()


def _sync_config_ledger(
    read_jsonl_fn: Callable[[Path], List[Dict[str, Any]]],
    checkpoints_dir: Path,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any], str]:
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
            except Exception:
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


def _ghost_dedup_key(g: Dict[str, Any]) -> str:
    ev_ts = str(g.get("bar_ts") or "") or str(g.get("entry_ts") or "")[:16]
    return (
        f"{g.get('symbol') or ''}|{ev_ts}|"
        f"{g.get('setup_reason') or ''}|{g.get('trading_symbol') or ''}"
    )


def _eval_filter_toggle_metrics(
    items: List[Dict[str, Any]],
    mode: str,
) -> Dict[str, Any]:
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
        }
    tot_net = sum(_sf(x.get("net_pnl_inr")) for x in items)
    wins = sum(1 for x in items if _sf(x.get("net_pnl_inr")) > 0)
    avg_r = sum(_sf(x.get("net_r")) for x in items) / n
    wr = (wins / n) * 100.0

    # If currently LIVE -> loosening (LIVE->SHADOW) ADDS these ghost trades (+tot_net).
    # If currently SHADOW -> promoting (SHADOW->LIVE) BLOCKS these ghost trades (-tot_net).
    sign_mult = 1.0 if mode == "LIVE" else -1.0
    impact_inr = tot_net * sign_mult

    by_day: Dict[str, float] = defaultdict(float)
    by_sym: Dict[str, float] = defaultdict(float)
    for x in items:
        d = str(x.get("exit_ts") or x.get("entry_ts") or "")[:10]
        s = str(x.get("symbol") or "").upper()
        val = _sf(x.get("net_pnl_inr")) * sign_mult
        if d:
            by_day[d] += val
        if s:
            by_sym[s] += val

    total_days = len(by_day)
    day_wins = sum(1 for v in by_day.values() if v > 0.5)
    day_win_pct = (day_wins / total_days) * 100.0 if total_days else 0.0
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
    }


def _build_filter_analysis(
    raw_ghosts: List[Dict[str, Any]],
    sym: str,
    prof_key: str,
    lane: str,
    active_filters: Dict[str, str],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Returns (per_filter_rows, mix_match_combos, redundant_pairs)."""
    lane_ghosts = [g for g in raw_ghosts if str(g.get("lane") or "").upper() == lane]
    sym_ghosts = [g for g in lane_ghosts if str(g.get("symbol") or "").upper() == sym]

    by_f_lane: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    by_f_sym: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for g in lane_ghosts:
        fk = _clean_filter_key(str(g.get("tag") or ""))
        if fk:
            by_f_lane[fk].append(g)
    for g in sym_ghosts:
        fk = _clean_filter_key(str(g.get("tag") or ""))
        if fk:
            by_f_sym[fk].append(g)

    all_keys = sorted(set(active_filters.keys()) | set(by_f_lane.keys()))
    filter_rows: List[Dict[str, Any]] = []
    single_impacts: Dict[str, float] = {}

    for fk in all_keys:
        mode = active_filters.get(fk, "OFF")
        if mode == "OFF" and fk not in by_f_lane:
            continue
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

        if not passes_sample:
            verdict = f"COLLECT ({lm['n']}/{FILTER_LANE_MIN_GHOSTS})"
            v_tone = "neu"
            actionable = False
        elif mode == "SHADOW" and passes_edge and passes_days and passes_collateral:
            verdict = "PROMOTE → LIVE"
            v_tone = "pos"
            actionable = True
        elif mode == "LIVE" and passes_edge and passes_days and passes_collateral:
            verdict = "LOOSEN → SHADOW"
            v_tone = "warn"
            actionable = True
        elif passes_edge and not passes_collateral:
            verdict = f"BLOCKED ({siblings_hurt} syms hurt)"
            v_tone = "neg"
            actionable = False
        elif passes_edge and not passes_days:
            verdict = f"OUTLIER ({lm['day_win_pct']:.0f}%d)"
            v_tone = "warn"
            actionable = False
        else:
            verdict = "KEEP"
            v_tone = "neu"
            actionable = False

        filter_rows.append(
            {
                "key": fk,
                "label": _filter_label(fk),
                "mode": mode,
                "proposed_mode": proposed_mode,
                "sym_n": sm["n"],
                "sym_wl_s": f"{sm['n']} ({sm['wins']}·{sm['n'] - sm['wins']})",
                "sym_net_s": fmt_inr(sm["tot_net"]),
                "sym_net_sign": _sign(sm["tot_net"]),
                "sym_r_s": fmt_r(sm["avg_r"]) if sm["n"] else "—",
                "lane_n": lm["n"],
                "lane_wl_s": f"{lm['n']} ({lm['wins']}·{lm['n'] - lm['wins']})",
                "lane_net_s": fmt_inr(lm["tot_net"]),
                "lane_net_sign": _sign(lm["tot_net"]),
                "lane_r_s": fmt_r(lm["avg_r"]) if lm["n"] else "—",
                "impact_inr": round(lm["impact_inr"], 2),
                "impact_s": fmt_inr(lm["impact_inr"]),
                "impact_sign": _sign(lm["impact_inr"]),
                "day_win_s": f"{lm['day_win_pct']:.0f}% ({lm['day_wins']}/{lm['total_days']}d)" if lm["total_days"] else "—",
                "day_win_pct": round(lm["day_win_pct"], 1),
                "collateral_s": (
                    f"+{siblings_helped} / -{siblings_hurt} syms"
                    if prof_key == "NSE_STOCK"
                    else "1:1 Lane"
                ),
                "siblings_hurt": siblings_hurt,
                "verdict": verdict,
                "verdict_tone": v_tone,
                "actionable": actionable,
            }
        )

    filter_rows.sort(
        key=lambda r: (0 if r["actionable"] else 1, -abs(r["impact_inr"]), -r["lane_n"])
    )

    # Pairwise Mix-and-Match Combinations (depth 2, deduplicated on trade event key)
    candidates = [r for r in filter_rows if r["mode"] in ("LIVE", "SHADOW") and r["lane_n"] >= 5]
    combos: List[Dict[str, Any]] = []
    redundant_pairs: List[Dict[str, Any]] = []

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
        combined_events: Dict[str, Tuple[str, str, float, float]] = {}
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

        by_day: Dict[str, float] = defaultdict(float)
        by_sym: Dict[str, float] = defaultdict(float)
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


def _compute_maturity(epoch_stats: Dict[str, Any]) -> Tuple[str, str, bool, str]:
    """Returns (badge_label, tone, gate_unlocked, reason)."""
    n = epoch_stats["n"]
    pf = epoch_stats["pf"]
    net = epoch_stats["net"]
    if n >= MIN_TRADES_GATE:
        return (f"ACTIONABLE ({n}/{MIN_TRADES_GATE})", "pos", True, f"Sample gate cleared ({n} trades in current epoch).")
    if n >= EMERGENCY_MIN_TRADES and pf is not None and pf < EMERGENCY_MAX_PF and net <= EMERGENCY_MAX_NET:
        return (
            f"EMERGENCY ({n}/{MIN_TRADES_GATE})",
            "neg",
            True,
            f"Emergency bleed override triggered (n={n}, PF={fmt_pf(pf)}, Net={fmt_inr(net)}).",
        )
    if n >= 10:
        return (
            f"WATCH ({n}/{MIN_TRADES_GATE})",
            "warn",
            False,
            f"Collecting evidence — need {MIN_TRADES_GATE - n} more trades in current epoch before editing.",
        )
    return (
        f"LOCKED ({n}/{MIN_TRADES_GATE})",
        "neu",
        False,
        f"Locked — need {MIN_TRADES_GATE - n} more trades in current epoch (anti-overfit gate).",
    )


def _format_diff_summary(diffs: List[Dict[str, Any]], sym: str, prof_key: str) -> str:
    parts: List[str] = []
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
    ledger: List[Dict[str, Any]],
    sym_trades: List[Dict[str, Any]],
    sym: str,
    prof_key: str,
) -> Tuple[List[Dict[str, Any]], str]:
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
        verdict, v_tone = ("BASELINE", "neu")
        if pre_st["n"] >= 5 and cur_st["n"] >= 5:
            if cur_st["exp"] > pre_st["exp"] + 50:
                verdict, v_tone = ("IMPROVED", "pos")
            elif cur_st["exp"] < pre_st["exp"] - 50:
                verdict, v_tone = ("DEGRADED", "neg")
            else:
                verdict, v_tone = ("FLAT", "warn")
        row = {
            "date": str(latest.get("date") or "—"),
            "config_hash": str(latest.get("config_hash") or "—"),
            "checkpoint": latest_cp or "baseline",
            "diff_summary": _format_diff_summary(latest.get("diffs") or [], sym, prof_key),
            "before_s": (
                f"{pre_st['n']}t · WR {fmt_pct(pre_st['wr'], 0)} · PF {fmt_pf(pre_st['pf'])} · {fmt_inr(pre_st['exp'])}/t"
                if pre_st["n"] > 0
                else "No prior regime"
            ),
            "after_s": (
                f"{cur_st['n']}t · WR {fmt_pct(cur_st['wr'], 0)} · PF {fmt_pf(cur_st['pf'])} · {fmt_inr(cur_st['exp'])}/t"
                if cur_st["n"] > 0
                else "0t (Monitoring)"
            ),
            "after_net_s": fmt_inr(cur_st["net"]),
            "after_net_sign": _sign(cur_st["net"]),
            "status": mat_lbl if cur_st["n"] < MIN_TRADES_GATE else verdict,
            "status_tone": mat_tone if cur_st["n"] < MIN_TRADES_GATE else v_tone,
            "is_current": True,
        }
        return [row], f"cp:{latest_cp}"

    rows: List[Dict[str, Any]] = []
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
            st_lbl, st_tone = (f"MONITORING {ast['n']}/{MIN_TRADES_GATE}", "warn")
        elif bst["n"] >= 5 and ast["n"] >= 5:
            if ast["exp"] > bst["exp"] + 50:
                st_lbl, st_tone = ("VERIFIED +", "pos")
            elif ast["exp"] < bst["exp"] - 50:
                st_lbl, st_tone = ("REVERT?", "neg")
            else:
                st_lbl, st_tone = ("NEUTRAL", "neu")
        else:
            st_lbl, st_tone = ("LOGGED", "neu")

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
    read_jsonl_fn: Callable[[Path], List[Dict[str, Any]]],
    rdir: Path,
    *,
    symbol: str = "CRUDEOIL",
    checkpoints_dir: Optional[Path] = None,
) -> Dict[str, Any]:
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

    trades_by_sym: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    trades_by_lane: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for t in all_norm:
        trades_by_sym[t["symbol"].upper()].append(t)
        trades_by_lane[t["lane"].upper()].append(t)

    def _epoch_trades_for(sym_k: str, prof_k: str) -> List[Dict[str, Any]]:
        s_trades = trades_by_sym.get(sym_k, [])
        rel = [e for e in ledger if sym_k in (e.get("affected_symbols") or []) or not e.get("affected_symbols")]
        if len(rel) <= 1:
            cp = str(cur_snap.get("strategy_checkpoint") or "")
            return [t for t in s_trades if t["checkpoint"] == cp]
        start_ts = str(rel[-1].get("ts") or "")
        return [t for t in s_trades if (t["entry_ts"] or t["exit_ts"]) >= start_ts]

    # Build 10-instrument left-rail roster
    roster: List[Dict[str, Any]] = []
    for s, pk, ln in instruments:
        s_all = trades_by_sym.get(s, [])
        s_ep = _epoch_trades_for(s, pk)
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
    prof = cfg.PROFILES[sel_prof_key]
    sym_all = trades_by_sym.get(sel_sym, [])
    sym_ep = _epoch_trades_for(sel_sym, sel_prof_key)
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
    active_config = {
        "symbol": sel_sym,
        "profile_key": sel_prof_key,
        "lane": sel_lane,
        "is_mcx": sel_prof_key in ("CRUDEOIL", "NATGASMINI"),
        "lots": cur_lots,
        "max_lots_cap": int(prof.max_lots_cap),
        "entry_start_hhmm": int(prof.entry_start_hhmm),
        "entry_end_hhmm": int(prof.entry_end_hhmm),
        "entry_window_s": f"{int(prof.entry_start_hhmm):04d}–{int(prof.entry_end_hhmm):04d} IST",
        "sl_atr_mult": round(float(prof.sl_atr_mult), 2),
        "ladder_s": " → ".join(
            [
                lbl
                for _r, lbl in sorted(
                    [
                        (float(prof.rung03_arm_r), f"R0.3({prof.rung03_arm_r:.2f}R)"),
                        (float(prof.rung1_arm_r), f"R1({prof.rung1_arm_r:.2f}R)"),
                        (
                            float(prof.rung2_arm_r),
                            f"R2({prof.rung2_arm_r:.2f}R)+Trail({prof.post_rung2_trail_r:.2f}R)",
                        ),
                    ]
                    + [
                        (float(pair[0]), f"R{float(pair[0]):g}({float(pair[0]):.2f}R)")
                        for pair in (getattr(prof, "extra_rungs", ()) or ())
                    ],
                    key=lambda x: x[0],
                )
            ]
            + [f"R3({prof.rung3_target_r:.1f}R)"]
        ),
        "active_setups": active_setups,
        "blocked_setups": blocked_setups,
        "filters_s": f"{live_flt_cnt} LIVE · {sh_flt_cnt} SHADOW",
        "checkpoint": str(cur_snap.get("strategy_checkpoint") or ""),
        "config_hash": cur_hash,
    }

    # Setup Matrix (all setups in profile universe + any historical setup traded on this symbol)
    by_setup_all: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    by_setup_ep: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for t in sym_all:
        by_setup_all[t["setup"]].append(t)
    for t in sym_ep:
        by_setup_ep[t["setup"]].append(t)
    all_setup_names = list(dict.fromkeys(u_setups + sorted(by_setup_all.keys())))

    setup_rows: List[Dict[str, Any]] = []
    auto_recommendations: List[Dict[str, Any]] = []

    for sname in all_setup_names:
        is_enabled = sname in active_setups
        s_st = _aggregate_group(by_setup_all.get(sname, []))
        ep_st = _aggregate_group(by_setup_ep.get(sname, []))
        ev_st = ep_st if ep_st["n"] >= 5 else s_st

        rec_action = None
        if not is_enabled:
            verdict, v_tone = ("DISABLED", "neu")
        elif not gate_unlocked:
            verdict, v_tone = (f"WAIT ({st_ep['n']}/{MIN_TRADES_GATE})", "neu")
        elif ev_st["n"] >= 8 and ev_st["net"] < -500 and (ev_st["pf"] is not None and ev_st["pf"] < 0.75):
            verdict, v_tone = ("CUT SETUP", "neg")
            rec_action = "DISABLE"
        elif ev_st["n"] >= 5 and ev_st["net"] > 500 and (ev_st["pf"] is None or ev_st["pf"] >= 1.35):
            verdict, v_tone = ("EDGE LEADER", "pos")
        else:
            verdict, v_tone = ("KEEP", "neu")

        row_obj = {
            "setup": sname,
            "enabled": is_enabled,
            "n": s_st["n"],
            "ep_n": ep_st["n"],
            "wl_s": f"{s_st['n']} ({s_st['wins']}·{s_st['losses']})",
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
                    "title": f"Disable {sname} on {sel_sym}",
                    "param_key": f"SYMBOL_ALLOWED_SETUPS['{sel_sym}']" if sel_prof_key == "NSE_STOCK" else f"PROFILE_CONFIGS['{sel_prof_key}']['allowed_setups']",
                    "old_val": f"{sname} ENABLED",
                    "new_val": f"{sname} REMOVED",
                    "evidence": f"n={ev_st['n']} · WR {fmt_pct(ev_st['wr'], 0)} · PF {fmt_pf(ev_st['pf'])} · Net {fmt_inr(ev_st['net'])} · Last-10 {fmt_r(ev_st['last10_r'])}",
                    "tone": "neg",
                }
            )

    setup_rows.sort(key=lambda r: (0 if r["enabled"] else 1, r["net_val"], -r["n"]))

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
                    "title": f"{fr['verdict']}: {fr['key']} ({sel_prof_key})",
                    "param_key": f"FILTER_ACTION_BY_PROFILE['{sel_prof_key}']['{fr['key']}']",
                    "old_val": fr["mode"],
                    "new_val": fr["proposed_mode"],
                    "evidence": f"Lane n={fr['lane_n']} · Impact {fr['impact_s']} · Avg {fr['lane_r_s']} · Day-Win {fr['day_win_s']} · {fr['collateral_s']}",
                    "tone": fr["verdict_tone"],
                }
            )

    # Hourly Timing Buckets (Symbol vs Lane)
    by_hr_sym: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    by_hr_lane: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    hr_labels: Dict[str, str] = {}
    for t in sym_all:
        hid, hlbl = _hour_bucket_for_ts(t["entry_ts"] or t["exit_ts"])
        hr_labels[hid] = hlbl
        by_hr_sym[hid].append(t)
    for t in lane_all:
        hid, hlbl = _hour_bucket_for_ts(t["entry_ts"] or t["exit_ts"])
        hr_labels[hid] = hlbl
        by_hr_lane[hid].append(t)

    timing_rows: List[Dict[str, Any]] = []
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
                "sym_wl_s": f"{hs['n']} ({hs['wins']}·{hs['losses']})",
                "sym_wr_s": fmt_pct(hs["wr"], 0),
                "sym_net_s": fmt_inr(hs["net"]),
                "sym_net_sign": _sign(hs["net"]),
                "sym_pf_s": fmt_pf(hs["pf"]),
                "lane_n": hl["n"],
                "lane_net_s": fmt_inr(hl["net"]),
                "lane_net_sign": _sign(hl["net"]),
                "verdict": "AVOID WINDOW" if is_bleed else ("STRONG" if hs["net"] > 500 and hs["n"] >= 5 else "OK"),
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
    exit_rows: List[Dict[str, Any]] = []
    for sb in sym_bakeoff:
        lb = lane_bakeoff_map.get(sb["variant"]) or {}
        exit_rows.append(
            {
                "variant": sb["variant"],
                "is_live": sb["is_live"],
                "sym_wl_s": sb["wl_s"],
                "sym_pf_s": sb["pf_s"],
                "sym_net_s": sb["net_s"],
                "sym_net_sign": sb["net_sign"],
                "sym_delta_s": sb["delta_s"],
                "sym_delta_sign": sb["delta_sign"],
                "lane_delta_s": lb.get("delta_s", "—"),
                "lane_delta_sign": lb.get("delta_sign", 0),
                "lane_day_win_s": lb.get("day_win_pct_s", "—"),
                "verdict": lb.get("verdict", sb["verdict"]) if not sb["is_live"] else "LIVE",
                "verdict_tone": lb.get("verdict_tone", sb["verdict_tone"]) if not sb["is_live"] else "neu",
                "promote_ready": bool(lb.get("promote_ready", False)) and gate_unlocked,
            }
        )

    # Auto-Diff Change History & Before-vs-After
    change_history, epoch_marker = _build_change_history(ledger, sym_all, sel_sym, sel_prof_key)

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
