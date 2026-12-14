"""
dashboard/filter_governance.py — Clean v4.0 Filter Governance, 6-Gate Promotion Scorer,
Per-Lane Override Support, Single-Slot Sequential Experiment Lock & Alert Engine.

Design principles:
1. LIVE filters are evaluated strictly on current-version ghosts (shadow_ghosts.jsonl).
2. SHADOW filters are evaluated strictly on current-version residual live trades (trades.jsonl)
   carrying that shadow tag, excluding trades already blocked by currently-LIVE filters.
3. Candidates are stratified by (filter, lane, entry_path) so a filter that hurts Ignition
   or one lane never blindly kills profitable DONCHIAN_5M continuations or another lane.
4. At most ONE active filter experiment is allowed per lane (or 1 global) at a time.
5. Active experiments track post-start ghosts and automatically signal Early Abort (Revert),
   Graduation (Keep LIVE + unlock next rank), or Extend.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from core import clock
from core import config as cfg

PROFILES_ORDER: Tuple[str, ...] = ("CRUDEOIL", "NATGASMINI", "NSE_STOCK")

LANE_TO_PROFILE: Dict[str, str] = {
    "MCX_CRUDE": "CRUDEOIL",
    "MCX_NATGAS": "NATGASMINI",
    "NSE_STOCKS": "NSE_STOCK",
}
PROFILE_TO_LANE: Dict[str, str] = {v: k for k, v in LANE_TO_PROFILE.items()}

PROFILE_DISPLAY: Dict[str, str] = {
    "CRUDEOIL": "MCX Crude Oil",
    "NATGASMINI": "MCX NatGas Mini",
    "NSE_STOCK": "NSE Stock Options",
    "GLOBAL": "All Lanes",
}

FILTER_DISPLAY: Dict[str, str] = {
    "OVEREXTENDED": "Chasing Breakout",
    "VWAP_EXTENDED": "Extended from VWAP",
    "LUNCH_CHOP": "Lunch Hour Chop",
    "LOW_EFFICIENCY": "Choppy Price Flow",
    "ADX_EXHAUSTION": "Exhausted Trend",
    "EVAPORATING_BID": "Thin Bid Book",
    "SPOOFED_BOOK": "Spoofed Depth",
    "OPT_BELOW_ATP": "Below Avg Price",
}

FILTER_THRESHOLD_HINTS: Dict[str, str] = {
    "VWAP_EXTENDED": "Widen max_vwap_ext_atr (e.g. 2.0 → 2.5) instead of blocking >35% of entries",
    "LOW_EFFICIENCY": "Lower IGNITION_ER_MIN (e.g. 0.28 → 0.20) instead of blocking >35% of entries",
    "ADX_EXHAUSTION": "Raise IGNITION_ADX_MAX (e.g. 38 → 45) instead of blocking >35% of entries",
    "EVAPORATING_BID": "Tighten BOOK_EVAPORATING_BID_RATIO (e.g. 0.70 → 0.50) instead of blocking >35% of entries",
    "SPOOFED_BOOK": "Tighten SPOOF_TOP3_FLOW_MAX / BLOCK_WALL thresholds before promoting LIVE",
    "OPT_BELOW_ATP": "Lower OPT_BELOW_ATP multiplier (e.g. 0.98 → 0.95) before promoting LIVE",
}

# 6-Gate Promotion & Demotion Eligibility Thresholds
MIN_SAMPLE_TRADES = 20
MIN_SESSIONS = 5
MIN_NEG_AVG_R = -0.15
MIN_NEG_NET_INR = -1500.0
MAX_COLLATERAL_WIN_INR = 1000.0
MAX_VOLUME_CHOKE_PCT = 35.0
SUBSET_OVERLAP_THRESHOLD = 0.80

# Experiment Lifecycle Thresholds
EXP_COMPLETION_GHOSTS = 15
EXP_COMPLETION_SESSIONS = 5
EXP_MIN_GHOSTS_FOR_VERDICT = 5
EXP_EARLY_ABORT_GHOSTS = 5
EXP_EARLY_ABORT_NET_INR = 2500.0
EXP_EARLY_ABORT_AVG_R = 0.25
EXP_GRADUATE_MAX_AVG_R = -0.05
EXP_REVERT_MIN_AVG_R = 0.10


def _experiments_path(rdir: Path) -> Path:
    return rdir / "filter_experiments.json"


def load_experiments(rdir: Path) -> Dict[str, Any]:
    fp = _experiments_path(rdir)
    if not fp.is_file():
        return {"active": {}, "history": []}
    try:
        raw = json.loads(fp.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {"active": {}, "history": []}
        active = raw.get("active") if isinstance(raw.get("active"), dict) else {}
        history = raw.get("history") if isinstance(raw.get("history"), list) else []
        return {"active": active, "history": history}
    except Exception:
        return {"active": {}, "history": []}


def save_experiments(rdir: Path, state: Dict[str, Any]) -> None:
    rdir.mkdir(parents=True, exist_ok=True)
    fp = _experiments_path(rdir)
    tmp = fp.with_suffix(".json.tmp")
    payload = {
        "active": state.get("active") or {},
        "history": (state.get("history") or [])[-100:],
    }
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(tmp, fp)


def effective_filter_mode(
    fname: str,
    profile_key: str,
    filter_action: Dict[str, str],
    filter_action_by_profile: Dict[str, Dict[str, str]],
) -> str:
    pk = str(profile_key or "").upper()
    if pk and pk != "GLOBAL":
        ov = (filter_action_by_profile.get(pk) or {}).get(fname)
        if ov is not None:
            return str(ov).upper()
    return str(filter_action.get(fname, "OFF")).upper()


def _detect_filter_transitions(
    prev_global: Dict[str, str],
    new_global: Dict[str, str],
    prev_by_profile: Dict[str, Dict[str, str]],
    new_by_profile: Dict[str, Dict[str, str]],
) -> List[Dict[str, str]]:
    """Returns list of {scope, filter_name, from_mode, to_mode} transitions."""
    transitions: List[Dict[str, str]] = []
    all_filters = sorted(set(prev_global.keys()) | set(new_global.keys()))

    # 1. Global transitions
    for fn in all_filters:
        old_m = str(prev_global.get(fn, "OFF")).upper()
        new_m = str(new_global.get(fn, "OFF")).upper()
        if old_m != new_m:
            transitions.append({
                "scope": "GLOBAL",
                "filter_name": fn,
                "from_mode": old_m,
                "to_mode": new_m,
            })

    # 2. Per-profile effective transitions not already explained by an identical global flip
    global_changed = {t["filter_name"] for t in transitions}
    for pk in PROFILES_ORDER:
        p_old_map = prev_by_profile.get(pk) or {}
        p_new_map = new_by_profile.get(pk) or {}
        for fn in sorted(set(all_filters) | set(p_old_map.keys()) | set(p_new_map.keys())):
            old_eff = effective_filter_mode(fn, pk, prev_global, prev_by_profile)
            new_eff = effective_filter_mode(fn, pk, new_global, new_by_profile)
            if old_eff == new_eff:
                continue
            # If global changed and neither old nor new had a profile override, it's already captured as GLOBAL
            if fn in global_changed and fn not in p_old_map and fn not in p_new_map:
                continue
            transitions.append({
                "scope": pk,
                "filter_name": fn,
                "from_mode": old_eff,
                "to_mode": new_eff,
            })

    return transitions


def check_experiment_lock(
    rdir: Path,
    prev_global: Dict[str, str],
    new_global: Dict[str, str],
    prev_by_profile: Dict[str, Dict[str, str]],
    new_by_profile: Dict[str, Dict[str, str]],
) -> Optional[Dict[str, Any]]:
    """Enforces 1 active filter promotion experiment per lane (or 1 global) at a time.

    Reverting an active experiment (LIVE -> SHADOW/OFF) is ALWAYS permitted.
    Returns None if permitted, or a structured conflict dict if blocked.
    """
    transitions = _detect_filter_transitions(prev_global, new_global, prev_by_profile, new_by_profile)
    promotions = [t for t in transitions if t["to_mode"] == "LIVE" and t["from_mode"] != "LIVE"]
    if not promotions:
        return None

    # Disallow promoting 2+ filters in the same apply call on the same scope/lane
    prom_by_scope: Dict[str, List[str]] = defaultdict(list)
    for p in promotions:
        prom_by_scope[p["scope"]].append(p["filter_name"])
    if len(prom_by_scope.get("GLOBAL", [])) > 1:
        return {
            "ok": False,
            "experiment_locked": True,
            "error": (
                f"Sequential Filter Lock: cannot promote multiple global filters at once "
                f"({', '.join(prom_by_scope['GLOBAL'])}). Promote one filter at a time."
            ),
        }
    if prom_by_scope.get("GLOBAL") and any(k != "GLOBAL" for k in prom_by_scope):
        return {
            "ok": False,
            "experiment_locked": True,
            "error": "Sequential Filter Lock: cannot combine a global filter promotion with per-lane promotions in the same change.",
        }
    for pk, fns in prom_by_scope.items():
        if pk != "GLOBAL" and len(fns) > 1:
            return {
                "ok": False,
                "experiment_locked": True,
                "error": (
                    f"Sequential Filter Lock ({PROFILE_DISPLAY.get(pk, pk)}): cannot promote multiple filters at once "
                    f"({', '.join(fns)}). Promote one filter at a time per lane."
                ),
            }

    exp_state = load_experiments(rdir)
    active = exp_state.get("active") or {}
    if not active:
        return None

    # Check if any active experiment blocks any requested promotion
    # Note: if the same request is reverting the active experiment on that scope, allow replacing it.
    reverts = {(t["scope"], t["filter_name"]) for t in transitions if t["from_mode"] == "LIVE" and t["to_mode"] != "LIVE"}

    for prom in promotions:
        p_scope = prom["scope"]
        p_fn = prom["filter_name"]
        for a_scope, exp in active.items():
            a_fn = str(exp.get("filter_name") or "")
            if (a_scope, a_fn) in reverts:
                continue
            if a_scope == p_scope and a_fn == p_fn:
                continue
            # Conflict if same scope, or either side is GLOBAL
            if p_scope == "GLOBAL" or a_scope == "GLOBAL" or p_scope == a_scope:
                return {
                    "ok": False,
                    "experiment_locked": True,
                    "blocking_experiment": exp,
                    "error": (
                        f"Sequential Filter Lock: {PROFILE_DISPLAY.get(a_scope, a_scope)} already has an active "
                        f"experiment on {FILTER_DISPLAY.get(a_fn, a_fn)} ({a_fn}, started {str(exp.get('started_date', ''))}). "
                        f"Graduate or revert it before promoting {FILTER_DISPLAY.get(p_fn, p_fn)}."
                    ),
                }
    return None


def record_filter_change_experiments(
    rdir: Path,
    prev_global: Dict[str, str],
    new_global: Dict[str, str],
    prev_by_profile: Dict[str, Dict[str, str]],
    new_by_profile: Dict[str, Dict[str, str]],
    checkpoint_id: str = "",
    now_ist: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Opens experiments for newly-LIVE filters and closes experiments for reverted filters."""
    now = now_ist or clock.now_ist()
    transitions = _detect_filter_transitions(prev_global, new_global, prev_by_profile, new_by_profile)
    if not transitions:
        return load_experiments(rdir)

    exp_state = load_experiments(rdir)
    active = exp_state.setdefault("active", {})
    history = exp_state.setdefault("history", [])

    # 1. Close reverted active experiments
    for tr in transitions:
        if tr["from_mode"] == "LIVE" and tr["to_mode"] != "LIVE":
            scope = tr["scope"]
            fn = tr["filter_name"]
            exp = active.get(scope)
            if exp and exp.get("filter_name") == fn:
                closed = dict(exp)
                closed["status"] = "REVERTED"
                closed["ended_at"] = now.isoformat()
                closed["end_checkpoint_id"] = checkpoint_id
                closed["to_mode"] = tr["to_mode"]
                history.append(closed)
                del active[scope]

    # 2. Open new experiments for promotions to LIVE
    for tr in transitions:
        if tr["to_mode"] == "LIVE" and tr["from_mode"] != "LIVE":
            scope = tr["scope"]
            fn = tr["filter_name"]
            exp_id = f"EXP_{now.strftime('%Y%m%d_%H%M%S')}_{scope}_{fn}"
            active[scope] = {
                "experiment_id": exp_id,
                "filter_name": fn,
                "scope": scope,
                "from_mode": tr["from_mode"],
                "to_mode": "LIVE",
                "started_at": now.isoformat(),
                "started_date": now.date().isoformat(),
                "strategy_version": cfg.STRATEGY_VERSION,
                "checkpoint_id": checkpoint_id,
                "target_ghosts": EXP_COMPLETION_GHOSTS,
                "target_sessions": EXP_COMPLETION_SESSIONS,
                "status": "ACTIVE",
            }

    save_experiments(rdir, exp_state)
    return exp_state


def graduate_experiment(
    rdir: Path,
    experiment_id: str,
    now_ist: Optional[datetime] = None,
) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    """Marks an active experiment as GRADUATED (kept LIVE) and unlocks the lane's experiment slot."""
    now = now_ist or clock.now_ist()
    exp_state = load_experiments(rdir)
    active = exp_state.get("active") or {}
    history = exp_state.setdefault("history", [])

    target_scope = None
    for sc, exp in active.items():
        if str(exp.get("experiment_id") or "") == experiment_id:
            target_scope = sc
            break
    if target_scope is None:
        return False, f"Active experiment {experiment_id} not found", None

    closed = dict(active[target_scope])
    closed["status"] = "GRADUATED"
    closed["ended_at"] = now.isoformat()
    history.append(closed)
    del active[target_scope]
    save_experiments(rdir, exp_state)
    return True, f"Graduated {closed.get('filter_name')} ({target_scope})", closed


def _summarize_rows(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    n = len(rows)
    if n == 0:
        return {
            "trades": 0,
            "wins": 0,
            "win_rate_pct": 0.0,
            "net_pnl_inr": 0.0,
            "avg_r": 0.0,
            "ex_worst_net_inr": 0.0,
            "ex_best_net_inr": 0.0,
            "sessions": 0,
        }
    nets = [float(r.get("net_pnl_inr", 0.0) or 0.0) for r in rows]
    rs = [float(r.get("net_r", 0.0) or 0.0) for r in rows]
    wins = sum(1 for x in nets if x > 0)
    net_sum = sum(nets)
    worst = min(nets)
    best = max(nets)
    sessions = {
        str(r.get("exit_ts") or r.get("entry_ts") or "")[:10]
        for r in rows
        if len(str(r.get("exit_ts") or r.get("entry_ts") or "")) >= 10
    }
    return {
        "trades": n,
        "wins": wins,
        "win_rate_pct": round((wins / n) * 100.0, 1),
        "net_pnl_inr": round(net_sum, 2),
        "avg_r": round(sum(rs) / n, 3),
        "ex_worst_net_inr": round(net_sum - worst, 2) if n > 1 else round(net_sum, 2),
        "ex_best_net_inr": round(net_sum - best, 2) if n > 1 else round(net_sum, 2),
        "sessions": len(sessions),
    }


def _evaluate_active_experiments(
    exp_state: Dict[str, Any],
    v4_ghosts: List[Dict[str, Any]],
    v4_trades: List[Dict[str, Any]],
    now_ist: Optional[datetime] = None,
) -> Dict[str, Dict[str, Any]]:
    """Computes live progress and verdict for every active experiment."""
    now = now_ist or clock.now_ist()
    today_iso = now.date().isoformat()
    evaluated: Dict[str, Dict[str, Any]] = {}

    # Collect all known trading session dates from trades + ghosts
    all_session_dates: Set[str] = {
        str(r.get("exit_ts") or r.get("entry_ts") or "")[:10]
        for r in (v4_trades + v4_ghosts)
        if len(str(r.get("exit_ts") or r.get("entry_ts") or "")) >= 10
    }

    for scope, raw_exp in (exp_state.get("active") or {}).items():
        exp = dict(raw_exp)
        fn = str(exp.get("filter_name") or "")
        started_at = str(exp.get("started_at") or "")
        started_date = str(exp.get("started_date") or started_at[:10] or "")
        target_ghosts = int(exp.get("target_ghosts", EXP_COMPLETION_GHOSTS) or EXP_COMPLETION_GHOSTS)
        target_sessions = int(exp.get("target_sessions", EXP_COMPLETION_SESSIONS) or EXP_COMPLETION_SESSIONS)
        want_lane = PROFILE_TO_LANE.get(scope, "")

        matched_ghosts: List[Dict[str, Any]] = []
        for g in v4_ghosts:
            if str(g.get("tag") or "") != f"GHOST:{fn}":
                continue
            if want_lane and str(g.get("lane") or "").upper() != want_lane:
                continue
            g_ts = str(g.get("entry_ts") or g.get("exit_ts") or "")
            if started_at and g_ts and g_ts < started_at:
                continue
            matched_ghosts.append(g)

        gs = _summarize_rows(matched_ghosts)
        sessions_since = {d for d in all_session_dates if started_date and d >= started_date}
        if started_date and today_iso >= started_date and not sessions_since:
            sessions_since.add(today_iso)
        sessions_elapsed = len(sessions_since)

        n = gs["trades"]
        net = gs["net_pnl_inr"]
        avg_r = gs["avg_r"]

        status = "ACTIVE"
        verdict_reason = f"Tracking {n}/{target_ghosts} blocked · {sessions_elapsed}/{target_sessions} sessions"
        if n >= EXP_EARLY_ABORT_GHOSTS and net >= EXP_EARLY_ABORT_NET_INR and avg_r >= EXP_EARLY_ABORT_AVG_R:
            status = "REVERT_RECOMMENDED"
            verdict_reason = f"Early Abort: blocked {n} setups that would have made +₹{net:,.0f} ({avg_r:+.2f}R)."
        elif n >= target_ghosts or sessions_elapsed >= target_sessions:
            if n < EXP_MIN_GHOSTS_FOR_VERDICT:
                status = "EXTEND"
                verdict_reason = f"Only {n} blocked setups in {sessions_elapsed} sessions — extend observation."
            elif net < 0 and avg_r <= EXP_GRADUATE_MAX_AVG_R:
                status = "READY_TO_GRADUATE"
                verdict_reason = f"Saved ₹{abs(net):,.0f} ({avg_r:+.2f}R) across {n} blocked setups. Ready to graduate & unlock next filter."
            elif net > 0 or avg_r >= EXP_REVERT_MIN_AVG_R:
                status = "REVERT_RECOMMENDED"
                verdict_reason = f"Blocked setups averaged {avg_r:+.2f}R (₹{net:+,.0f} across {n}). Revert to SHADOW."
            else:
                status = "EXTEND"
                verdict_reason = f"Flat impact (₹{net:+,.0f}, {avg_r:+.2f}R across {n}). Keep observing."

        exp.update({
            "status": status,
            "verdict_reason": verdict_reason,
            "blocked_n": n,
            "blocked_wins": gs["wins"],
            "blocked_win_rate_pct": gs["win_rate_pct"],
            "blocked_net_inr": net,
            "blocked_avg_r": avg_r,
            "sessions_elapsed": sessions_elapsed,
            "target_ghosts": target_ghosts,
            "target_sessions": target_sessions,
        })
        evaluated[scope] = exp

    return evaluated


def evaluate_filter_governance(
    rdir: Path,
    trades: List[Dict[str, Any]],
    ghosts_raw: List[Dict[str, Any]],
    *,
    strategy_version: Optional[str] = None,
    filter_action: Optional[Dict[str, str]] = None,
    filter_action_by_profile: Optional[Dict[str, Dict[str, str]]] = None,
    lane_filter: str = "",
    now_ist: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Runs the complete v4.0 filter governance audit, 6-gate scorer, experiment tracker & alert engine."""
    cur_ver = str(strategy_version or cfg.STRATEGY_VERSION).strip()
    f_global = dict(cfg.FILTER_ACTION if filter_action is None else filter_action)
    f_by_prof = {
        k: dict(v)
        for k, v in (cfg.FILTER_ACTION_BY_PROFILE if filter_action_by_profile is None else filter_action_by_profile).items()
    }
    lf = lane_filter.strip().upper()

    # 1. Strict current-version filtering (zero stale v3.x ghost contamination)
    v4_trades_all = [t for t in trades if str(t.get("strategy_version") or "").strip() == cur_ver]
    v4_ghosts_all = [g for g in ghosts_raw if str(g.get("strategy_version") or "").strip() == cur_ver]

    # Active experiments evaluation (always evaluated across all lanes so locks are authoritative)
    exp_state = load_experiments(rdir)
    active_exps = _evaluate_active_experiments(exp_state, v4_ghosts_all, v4_trades_all, now_ist=now_ist)

    # Filter view by requested lane if any
    v4_trades = (
        [t for t in v4_trades_all if str(t.get("lane") or "").upper() == lf]
        if (lf and lf != "ALL")
        else v4_trades_all
    )
    v4_ghosts = (
        [g for g in v4_ghosts_all if str(g.get("lane") or "").upper() == lf]
        if (lf and lf != "ALL")
        else v4_ghosts_all
    )

    # 2. Identify residual trades per profile (excluding any trade already tagged by a LIVE filter on that profile)
    # Note: trades already blocked by a LIVE filter aren't in trades.jsonl unless bypassed on reversals;
    # still, exclude any trade carrying a LIVE filter tag when scoring remaining SHADOW filters.
    def _residual_trades_for(scope: str) -> List[Dict[str, Any]]:
        if scope == "GLOBAL":
            pool = v4_trades_all
        else:
            lane_k = PROFILE_TO_LANE.get(scope, "")
            pool = [t for t in v4_trades_all if str(t.get("lane") or "").upper() == lane_k]
        out: List[Dict[str, Any]] = []
        for t in pool:
            t_pk = LANE_TO_PROFILE.get(str(t.get("lane") or "").upper(), "")
            live_set = {
                fn for fn in f_global
                if effective_filter_mode(fn, t_pk, f_global, f_by_prof) == "LIVE"
            }
            tags = set(t.get("shadow_tags") or [])
            if tags & live_set:
                continue
            out.append(t)
        return out

    # 3. Evaluate 6-gate promotion eligibility for every SHADOW (filter, scope)
    def _score_shadow_candidate(fn: str, scope: str) -> Dict[str, Any]:
        pool = _residual_trades_for(scope)
        total_pool = len(pool)
        tagged = [t for t in pool if fn in (t.get("shadow_tags") or [])]
        stats = _summarize_rows(tagged)
        vol_pct = round((stats["trades"] / max(1, total_pool)) * 100.0, 1) if total_pool > 0 else 0.0

        # Entry-path split (Bar-Close vs Intrabar Ignition)
        ign_rows = [t for t in tagged if str(t.get("setup_reason") or "") == "OFI_EARLY_IGNITION"]
        bar_rows = [t for t in tagged if str(t.get("setup_reason") or "") != "OFI_EARLY_IGNITION"]
        don_rows = [t for t in tagged if str(t.get("setup_reason") or "").startswith("DONCHIAN")]
        ign_s = _summarize_rows(ign_rows)
        bar_s = _summarize_rows(bar_rows)
        don_s = _summarize_rows(don_rows)

        # Collateral check: does this scope kill profitable DONCHIAN_5M or another lane?
        collateral_reasons: List[str] = []
        if don_s["trades"] >= 3 and don_s["net_pnl_inr"] > MAX_COLLATERAL_WIN_INR:
            collateral_reasons.append(f"blocks profitable DONCHIAN_5M (+₹{don_s['net_pnl_inr']:,.0f})")
        if scope == "GLOBAL":
            for pk in PROFILES_ORDER:
                ln = PROFILE_TO_LANE[pk]
                l_rows = [t for t in tagged if str(t.get("lane") or "").upper() == ln]
                ls = _summarize_rows(l_rows)
                if ls["trades"] >= 3 and ls["net_pnl_inr"] > MAX_COLLATERAL_WIN_INR:
                    collateral_reasons.append(f"blocks profitable {PROFILE_DISPLAY[pk]} (+₹{ls['net_pnl_inr']:,.0f})")

        gates_failed: List[str] = []
        if stats["trades"] < MIN_SAMPLE_TRADES:
            gates_failed.append(f"sample {stats['trades']}/{MIN_SAMPLE_TRADES}")
        if stats["sessions"] < MIN_SESSIONS:
            gates_failed.append(f"sessions {stats['sessions']}/{MIN_SESSIONS}")
        if not (stats["avg_r"] <= MIN_NEG_AVG_R and stats["net_pnl_inr"] <= MIN_NEG_NET_INR):
            gates_failed.append(f"edge {stats['avg_r']:+.2f}R / ₹{stats['net_pnl_inr']:+,.0f}")
        if stats["trades"] >= 2 and stats["ex_worst_net_inr"] >= 0:
            gates_failed.append(f"outlier-driven (ex-worst ₹{stats['ex_worst_net_inr']:+,.0f})")
        if collateral_reasons:
            gates_failed.append("; ".join(collateral_reasons))
        vol_choked = vol_pct > MAX_VOLUME_CHOKE_PCT
        if vol_choked:
            gates_failed.append(f"volume choke {vol_pct:.0f}% > {MAX_VOLUME_CHOKE_PCT:.0f}%")

        # Distinguish clean promotion vs threshold-tune recommendation
        eligible_promote = len(gates_failed) == 0
        needs_threshold_tune = (
            vol_choked
            and len(gates_failed) == 1
            and stats["trades"] >= MIN_SAMPLE_TRADES
            and stats["avg_r"] <= MIN_NEG_AVG_R
            and stats["net_pnl_inr"] <= MIN_NEG_NET_INR
        )

        return {
            "filter_name": fn,
            "scope": scope,
            "stats": stats,
            "total_pool": total_pool,
            "volume_pct": vol_pct,
            "tagged_ids": {str(t.get("trade_id") or "") for t in tagged if t.get("trade_id")},
            "by_path": {
                "IGNITION": {"trades": ign_s["trades"], "net_pnl_inr": ign_s["net_pnl_inr"], "avg_r": ign_s["avg_r"]},
                "BAR_CLOSE": {"trades": bar_s["trades"], "net_pnl_inr": bar_s["net_pnl_inr"], "avg_r": bar_s["avg_r"]},
                "DONCHIAN": {"trades": don_s["trades"], "net_pnl_inr": don_s["net_pnl_inr"], "avg_r": don_s["avg_r"]},
            },
            "gates_failed": gates_failed,
            "eligible_promote": eligible_promote,
            "needs_threshold_tune": needs_threshold_tune,
            "collateral_reasons": collateral_reasons,
        }

    # Score all SHADOW filters per profile and globally
    candidates_by_scope: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    threshold_tune_candidates: List[Dict[str, Any]] = []
    all_shadow_scores: Dict[Tuple[str, str], Dict[str, Any]] = {}

    for fn in f_global.keys():
        # Per-profile shadow scoring
        for pk in PROFILES_ORDER:
            eff_m = effective_filter_mode(fn, pk, f_global, f_by_prof)
            if eff_m == "SHADOW":
                sc = _score_shadow_candidate(fn, pk)
                all_shadow_scores[(fn, pk)] = sc
                if sc["eligible_promote"]:
                    candidates_by_scope[pk].append(sc)
                elif sc["needs_threshold_tune"]:
                    threshold_tune_candidates.append(sc)

        # Global shadow scoring (only if all non-OFF profiles are SHADOW)
        eff_modes = {effective_filter_mode(fn, pk, f_global, f_by_prof) for pk in PROFILES_ORDER}
        if "SHADOW" in eff_modes and "LIVE" not in eff_modes:
            sc_g = _score_shadow_candidate(fn, "GLOBAL")
            all_shadow_scores[(fn, "GLOBAL")] = sc_g
            if sc_g["eligible_promote"]:
                candidates_by_scope["GLOBAL"].append(sc_g)
            elif sc_g["needs_threshold_tune"] and not any(c["filter_name"] == fn for c in threshold_tune_candidates):
                threshold_tune_candidates.append(sc_g)

    # 4. Subset deduplication & ranking per scope (prefer per-lane over global when specific lane drives edge)
    ranked_promotions: Dict[str, List[Dict[str, Any]]] = {}
    covered_by: Dict[Tuple[str, str], str] = {}

    for scope, cands in candidates_by_scope.items():
        # Sort by largest loss saved (most negative net_pnl_inr), then most negative avg_r, then lower volume choke
        cands.sort(key=lambda c: (c["stats"]["net_pnl_inr"], c["stats"]["avg_r"], c["volume_pct"]))
        kept: List[Dict[str, Any]] = []
        for cand in cands:
            c_ids = cand["tagged_ids"]
            dup_of = None
            for prev in kept:
                p_ids = prev["tagged_ids"]
                if c_ids and p_ids:
                    overlap = len(c_ids & p_ids) / max(1, min(len(c_ids), len(p_ids)))
                    if overlap >= SUBSET_OVERLAP_THRESHOLD:
                        dup_of = prev["filter_name"]
                        break
            if dup_of:
                covered_by[(cand["filter_name"], scope)] = dup_of
            else:
                kept.append(cand)
        for rank_idx, cand in enumerate(kept, 1):
            cand["rank"] = rank_idx
        ranked_promotions[scope] = kept

    # If a filter is eligible on specific lane(s), suppress duplicate GLOBAL promotion for that same filter
    lane_promoted_fns = {
        c["filter_name"]
        for sc, clist in ranked_promotions.items()
        if sc != "GLOBAL"
        for c in clist
    }
    if "GLOBAL" in ranked_promotions:
        ranked_promotions["GLOBAL"] = [
            c for c in ranked_promotions["GLOBAL"] if c["filter_name"] not in lane_promoted_fns
        ]
        for rank_idx, cand in enumerate(ranked_promotions["GLOBAL"], 1):
            cand["rank"] = rank_idx

    # 5. Build Filter Impact Audit rows (for Shadow Lab Table 2 — clean v4.0 evidence)
    scope_for_view = LANE_TO_PROFILE.get(lf, "GLOBAL") if (lf and lf != "ALL") else "GLOBAL"
    filter_audit: List[Dict[str, Any]] = []

    for fn in f_global.keys():
        eff_mode = effective_filter_mode(fn, scope_for_view, f_global, f_by_prof)
        per_lane_modes = {
            pk: effective_filter_mode(fn, pk, f_global, f_by_prof)
            for pk in PROFILES_ORDER
        }

        # Check if an active experiment exists for this filter
        matching_exp = next(
            (e for e in active_exps.values() if e.get("filter_name") == fn and (scope_for_view == "GLOBAL" or e.get("scope") in ("GLOBAL", scope_for_view))),
            None,
        )

        # Find highest-priority queued/eligible rank for this filter
        prom_match = None
        for sc, clist in ranked_promotions.items():
            if scope_for_view != "GLOBAL" and sc not in ("GLOBAL", scope_for_view):
                continue
            for c in clist:
                if c["filter_name"] == fn:
                    if prom_match is None or c["rank"] < prom_match["rank"]:
                        prom_match = c

        if eff_mode == "LIVE":
            g_rows = [g for g in v4_ghosts if str(g.get("tag") or "") == f"GHOST:{fn}"]
            st = _summarize_rows(g_rows)
            evidence_source = f"{cur_ver} blocked ghosts"
            vol_pct = 0.0
            by_path = {}
            gates_failed = []
        else:
            sc_obj = all_shadow_scores.get((fn, scope_for_view)) or _score_shadow_candidate(fn, scope_for_view)
            st = sc_obj["stats"]
            evidence_source = f"{cur_ver} tagged live trades"
            vol_pct = sc_obj["volume_pct"]
            by_path = sc_obj["by_path"]
            gates_failed = sc_obj["gates_failed"]

        # Determine clean governance status badge
        gov_status = "OBSERVING"
        gov_label = f"Observing ({st['trades']} {cur_ver} trades)"
        gov_tone = "muted"
        if matching_exp:
            gov_status = matching_exp["status"]
            if gov_status == "REVERT_RECOMMENDED":
                gov_label = f"Revert Recommended · {matching_exp['blocked_n']} blocked"
                gov_tone = "red"
            elif gov_status == "READY_TO_GRADUATE":
                gov_label = f"Ready to Graduate · Saved ₹{abs(matching_exp['blocked_net_inr']):,.0f}"
                gov_tone = "green"
            else:
                gov_label = f"Active Exp · {matching_exp['blocked_n']}/{matching_exp['target_ghosts']} · {matching_exp['sessions_elapsed']}/{matching_exp['target_sessions']}d"
                gov_tone = "blue"
        elif eff_mode == "LIVE":
            if st["trades"] >= 5 and st["net_pnl_inr"] < 0:
                gov_status = "KEEP_LIVE"
                gov_label = f"Keep LIVE · Saved ₹{abs(st['net_pnl_inr']):,.0f}"
                gov_tone = "green"
            elif (
                st["trades"] >= MIN_SAMPLE_TRADES
                and st["sessions"] >= MIN_SESSIONS
                and st["net_pnl_inr"] >= abs(MIN_NEG_NET_INR)
                and st["avg_r"] >= abs(MIN_NEG_AVG_R)
                and st["ex_best_net_inr"] > 0
            ):
                gov_status = "DEMOTE_CANDIDATE"
                gov_label = f"Switch to SHADOW · Missed +₹{st['net_pnl_inr']:,.0f}"
                gov_tone = "amber"
            else:
                gov_status = "ACTIVE_LIVE"
                gov_label = f"Active LIVE ({st['trades']} {cur_ver} blocked)"
                gov_tone = "blue"
        elif eff_mode == "OFF":
            gov_status = "OFF"
            gov_label = "Disabled"
            gov_tone = "muted"
        elif prom_match:
            p_sc = prom_match["scope"]
            slot_busy = ("GLOBAL" in active_exps) or (p_sc in active_exps) or (p_sc == "GLOBAL" and bool(active_exps))
            if prom_match["rank"] == 1 and not slot_busy:
                gov_status = "PROMOTE_READY"
                gov_label = f"Rank #1 · Promote ({PROFILE_DISPLAY.get(p_sc, p_sc)})"
                gov_tone = "amber"
            else:
                gov_status = "QUEUED"
                gov_label = f"Queued #{prom_match['rank']} ({PROFILE_DISPLAY.get(p_sc, p_sc)})"
                gov_tone = "muted"
        elif (fn, scope_for_view) in covered_by:
            gov_status = "COVERED"
            gov_label = f"Covered by {FILTER_DISPLAY.get(covered_by[(fn, scope_for_view)], covered_by[(fn, scope_for_view)])}"
            gov_tone = "muted"
        elif any(t["filter_name"] == fn for t in threshold_tune_candidates):
            gov_status = "THRESHOLD_TUNE"
            gov_label = f"Tune Threshold ({vol_pct:.0f}% vol choke)"
            gov_tone = "amber"
        elif st["trades"] > 0 and st["net_pnl_inr"] >= 0:
            gov_status = "KEEP_SHADOW"
            gov_label = f"Keep SHADOW · Tagged +₹{st['net_pnl_inr']:,.0f}"
            gov_tone = "green"

        filter_audit.append({
            "filter_name": fn,
            "display_name": FILTER_DISPLAY.get(fn, fn.replace("_", " ")),
            "mode": eff_mode,
            "global_mode": str(f_global.get(fn, "OFF")).upper(),
            "per_lane_modes": per_lane_modes,
            "evidence_source": evidence_source,
            "trades": st["trades"],
            "wins": st["wins"],
            "win_rate_pct": st["win_rate_pct"],
            "avg_r": st["avg_r"],
            "net_pnl_inr": st["net_pnl_inr"],
            "ex_worst_net_inr": st["ex_worst_net_inr"],
            "ex_best_net_inr": st["ex_best_net_inr"],
            "volume_pct": vol_pct,
            "sessions": st["sessions"],
            "by_path": by_path,
            "gates_failed": gates_failed,
            "gov_status": gov_status,
            "gov_label": gov_label,
            "gov_tone": gov_tone,
            "experiment": matching_exp,
            "promoted_scope": prom_match["scope"] if prom_match else "",
            "rank": prom_match["rank"] if prom_match else None,
        })

    # 6. Build Action Plan Filter Cards + 1-Liner Top Alerts
    cards: List[Dict[str, Any]] = []
    alerts: List[Dict[str, Any]] = []

    # 6a. Active Experiment Cards (REVERT_RECOMMENDED / READY_TO_GRADUATE / ACTIVE)
    for scope, exp in active_exps.items():
        if lf and lf != "ALL" and scope != "GLOBAL" and PROFILE_TO_LANE.get(scope, "") != lf:
            continue
        fn = str(exp["filter_name"])
        human_f = FILTER_DISPLAY.get(fn, fn.replace("_", " "))
        sc_lbl = PROFILE_DISPLAY.get(scope, scope)
        exp_id = str(exp["experiment_id"])
        status = str(exp["status"])
        is_profile = scope != "GLOBAL"
        param_lbl = f"FILTER_ACTION_BY_PROFILE[{scope}][{fn}]" if is_profile else f"FILTER_ACTION[{fn}]"
        field_key = f"{scope}:{fn}" if is_profile else fn

        if status == "REVERT_RECOMMENDED":
            alert_id = f"REVERT:{exp_id}:{exp['blocked_n']}"
            headline = f"Revert {human_f} ({sc_lbl}) to SHADOW — missed +₹{exp['blocked_net_inr']:,.0f}"
            cards.append({
                "priority": 1,
                "action": "ANOMALY",
                "scope": "Filter Experiment",
                "subject": f"{human_f} ({sc_lbl})",
                "lane": PROFILE_TO_LANE.get(scope, ""),
                "target_profile": scope if is_profile else "",
                "target_filter": fn,
                "target_fields": [field_key],
                "alert_id": alert_id,
                "experiment_id": exp_id,
                "rule_summary": f"Revert {param_lbl} from LIVE back to SHADOW. {exp['verdict_reason']}",
                "confidence": f"Experiment Alert ({exp['blocked_n']} blocked)",
                "sample_n": exp["blocked_n"],
                "est_impact_inr": round(exp["blocked_net_inr"], 2),
                "headline": headline,
                "detail": exp["verdict_reason"],
                "changes": [
                    {
                        "param": param_lbl,
                        "field_key": field_key,
                        "current": "LIVE (Active Exp)",
                        "proposed": "SHADOW (Revert)",
                        "proposed_value": "SHADOW",
                    }
                ],
                "can_edit": True,
                "cta_label": "Revert to SHADOW",
                "cta_tab": "settings",
                "workbench_section": "filters",
            })
            alerts.append({
                "alert_id": alert_id,
                "severity": "red",
                "kind": "REVERT",
                "filter_name": fn,
                "scope": scope,
                "one_liner": f"Filter Alert · Revert {human_f} ({sc_lbl}) to SHADOW (+₹{exp['blocked_net_inr']:,.0f} missed across {exp['blocked_n']} blocked)",
            })
        elif status == "READY_TO_GRADUATE":
            alert_id = f"GRADUATE:{exp_id}"
            headline = f"Graduate {human_f} ({sc_lbl}) — saved ₹{abs(exp['blocked_net_inr']):,.0f} ({exp['blocked_n']} blocked)"
            cards.append({
                "priority": 2,
                "action": "READY",
                "scope": "Filter Experiment",
                "subject": f"{human_f} ({sc_lbl})",
                "lane": PROFILE_TO_LANE.get(scope, ""),
                "target_profile": scope if is_profile else "",
                "target_filter": fn,
                "target_fields": [field_key],
                "alert_id": alert_id,
                "experiment_id": exp_id,
                "can_graduate": True,
                "rule_summary": f"Keep {param_lbl} LIVE and graduate this experiment to unlock the next queued filter.",
                "confidence": f"Confirmed ({exp['blocked_n']} blocked · {exp['sessions_elapsed']}d)",
                "sample_n": exp["blocked_n"],
                "est_impact_inr": round(abs(exp["blocked_net_inr"]), 2),
                "impact_label": "Saved",
                "headline": headline,
                "detail": exp["verdict_reason"],
                "changes": [],
                "can_edit": False,
                "cta_label": "Graduate & Unlock Next",
                "cta_tab": "actions",
                "workbench_section": "filters",
            })
            alerts.append({
                "alert_id": alert_id,
                "severity": "green",
                "kind": "GRADUATE",
                "filter_name": fn,
                "scope": scope,
                "one_liner": f"Filter Ready · Graduate {human_f} ({sc_lbl}) — saved ₹{abs(exp['blocked_net_inr']):,.0f} & unlock next filter",
            })
        else:
            cards.append({
                "priority": 4,
                "action": "WAIT",
                "scope": "Filter Experiment",
                "subject": f"{human_f} ({sc_lbl})",
                "lane": PROFILE_TO_LANE.get(scope, ""),
                "target_profile": scope if is_profile else "",
                "target_filter": fn,
                "target_fields": [field_key],
                "experiment_id": exp_id,
                "rule_summary": f"Experiment active on {param_lbl}. Other promotions on {sc_lbl} are locked until completion.",
                "confidence": f"Testing ({exp['blocked_n']}/{exp['target_ghosts']} · {exp['sessions_elapsed']}/{exp['target_sessions']}d)",
                "sample_n": exp["blocked_n"],
                "est_impact_inr": round(-exp["blocked_net_inr"], 2) if exp["blocked_n"] > 0 else 0.0,
                "impact_label": "Saved" if exp["blocked_net_inr"] < 0 else "",
                "headline": f"Active Experiment: {human_f} LIVE on {sc_lbl}",
                "detail": exp["verdict_reason"],
                "changes": [],
                "can_edit": False,
                "cta_label": "View in Settings",
                "cta_tab": "settings",
                "workbench_section": "filters",
            })

    # 6b. Rank #1 Eligible Promotions (strictly 1 per unlocked scope)
    for scope, clist in ranked_promotions.items():
        if not clist:
            continue
        if lf and lf != "ALL" and scope != "GLOBAL" and PROFILE_TO_LANE.get(scope, "") != lf:
            continue
        slot_busy = ("GLOBAL" in active_exps) or (scope in active_exps) or (scope == "GLOBAL" and bool(active_exps))
        if slot_busy:
            continue
        top = clist[0]
        fn = top["filter_name"]
        human_f = FILTER_DISPLAY.get(fn, fn.replace("_", " "))
        sc_lbl = PROFILE_DISPLAY.get(scope, scope)
        st = top["stats"]
        is_profile = scope != "GLOBAL"
        param_lbl = f"FILTER_ACTION_BY_PROFILE[{scope}][{fn}]" if is_profile else f"FILTER_ACTION[{fn}]"
        field_key = f"{scope}:{fn}" if is_profile else fn
        alert_id = f"PROMOTE:{scope}:{fn}:{st['trades']}"
        queued_n = len(clist) - 1
        queue_note = f" ({queued_n} lower-ranked filter{'s' if queued_n != 1 else ''} queued behind this experiment.)" if queued_n > 0 else ""

        cards.append({
            "priority": 2,
            "action": "CHANGE",
            "scope": "Entry Filter",
            "subject": f"{human_f} ({sc_lbl})",
            "lane": PROFILE_TO_LANE.get(scope, ""),
            "target_profile": scope if is_profile else "",
            "target_filter": fn,
            "target_fields": [field_key],
            "alert_id": alert_id,
            "rule_summary": f"Promote {param_lbl} from SHADOW to LIVE (Rank #1 on {cur_ver} residual trades). Starts a tracked 15-block / 5-session experiment.{queue_note}",
            "confidence": f"Verified ({st['trades']} {cur_ver} trades · {st['sessions']}d)",
            "sample_n": st["trades"],
            "est_impact_inr": round(abs(st["net_pnl_inr"]), 2),
            "impact_label": "Saved",
            "headline": f"Promote {human_f} on {sc_lbl} to LIVE (residual -₹{abs(st['net_pnl_inr']):,.0f})",
            "detail": (
                f"Passed all 6 governance gates on {cur_ver} residual trades: {st['avg_r']:+.2f}R avg across {st['trades']} trades "
                f"({top['volume_pct']:.0f}% of entries, ex-worst ₹{st['ex_worst_net_inr']:+,.0f}).{queue_note}"
            ),
            "changes": [
                {
                    "param": param_lbl,
                    "field_key": field_key,
                    "current": "SHADOW (Log only)",
                    "proposed": "LIVE (Start Experiment)",
                    "proposed_value": "LIVE",
                }
            ],
            "can_edit": True,
            "cta_label": "Promote & Start Experiment",
            "cta_tab": "settings",
            "workbench_section": "filters",
        })
        alerts.append({
            "alert_id": alert_id,
            "severity": "amber",
            "kind": "PROMOTE",
            "filter_name": fn,
            "scope": scope,
            "one_liner": f"Filter Alert · Promote {human_f} ({sc_lbl}) to LIVE — would save ₹{abs(st['net_pnl_inr']):,.0f} across {st['trades']} {cur_ver} trades",
        })

    # 6c. Healthy LIVE filter KEEP cards (e.g. OVEREXTENDED)
    for row in filter_audit:
        if row["mode"] == "LIVE" and row["experiment"] is None and row["trades"] >= 5:
            fn = row["filter_name"]
            human_f = row["display_name"]
            if row["net_pnl_inr"] < 0:
                cards.append({
                    "priority": 4,
                    "action": "KEEP",
                    "scope": "Entry Filter",
                    "subject": human_f,
                    "lane": "",
                    "target_profile": "",
                    "target_filter": fn,
                    "target_fields": [fn],
                    "rule_summary": f"Keep FILTER_ACTION[{fn}] ({human_f}) in LIVE mode.",
                    "confidence": f"{cur_ver} Verified ({row['trades']} blocked)",
                    "sample_n": row["trades"],
                    "est_impact_inr": round(abs(row["net_pnl_inr"]), 2),
                    "impact_label": "Saved",
                    "headline": f"Keep {human_f} active — saved ₹{abs(row['net_pnl_inr']):,.0f} ({cur_ver})",
                    "detail": f"Blocked {row['trades']} {cur_ver} setups averaging {row['avg_r']:+.2f}R. No change needed.",
                    "changes": [
                        {"param": f"FILTER_ACTION[{fn}]", "field_key": fn, "current": "LIVE (Blocking)", "proposed": "LIVE (Keep)", "proposed_value": "LIVE"}
                    ],
                    "can_edit": True,
                    "cta_label": "Open Filter Settings",
                    "cta_tab": "settings",
                    "workbench_section": "filters",
                })
            elif (
                row["trades"] >= MIN_SAMPLE_TRADES
                and row["sessions"] >= MIN_SESSIONS
                and row["net_pnl_inr"] >= abs(MIN_NEG_NET_INR)
                and row["avg_r"] >= abs(MIN_NEG_AVG_R)
                and row["ex_best_net_inr"] > 0
            ):
                alert_id = f"DEMOTE:{scope_for_view}:{fn}:{row['trades']}"
                cards.append({
                    "priority": 2,
                    "action": "CHANGE",
                    "scope": "Entry Filter",
                    "subject": human_f,
                    "lane": "",
                    "target_profile": "",
                    "target_filter": fn,
                    "target_fields": [fn],
                    "alert_id": alert_id,
                    "rule_summary": f"Switch FILTER_ACTION[{fn}] ({human_f}) from LIVE to SHADOW.",
                    "confidence": f"{cur_ver} Verified ({row['trades']} blocked)",
                    "sample_n": row["trades"],
                    "est_impact_inr": round(row["net_pnl_inr"], 2),
                    "headline": f"Switch {human_f} from LIVE to SHADOW (+₹{row['net_pnl_inr']:,.0f} missed)",
                    "detail": f"Blocked {row['trades']} {cur_ver} setups averaging {row['avg_r']:+.2f}R. Move to SHADOW to stop blocking winners.",
                    "changes": [
                        {"param": f"FILTER_ACTION[{fn}]", "field_key": fn, "current": "LIVE (Blocking)", "proposed": "SHADOW (Log only)", "proposed_value": "SHADOW"}
                    ],
                    "can_edit": True,
                    "cta_label": "Edit Filter Mode",
                    "cta_tab": "settings",
                    "workbench_section": "filters",
                })
                alerts.append({
                    "alert_id": alert_id,
                    "severity": "amber",
                    "kind": "DEMOTE",
                    "filter_name": fn,
                    "scope": scope_for_view,
                    "one_liner": f"Filter Alert · Switch {human_f} from LIVE to SHADOW (+₹{row['net_pnl_inr']:,.0f} missed across {row['trades']} {cur_ver} blocked)",
                })

    # Sort alerts: red (revert) first, then green (graduate), then amber (promote/demote)
    _sev_order = {"red": 1, "green": 2, "amber": 3}
    alerts.sort(key=lambda a: _sev_order.get(a.get("severity", "amber"), 9))

    return {
        "strategy_version": cur_ver,
        "filter_audit": filter_audit,
        "experiments": {
            "active": active_exps,
            "history": (exp_state.get("history") or [])[-20:],
        },
        "cards": cards,
        "alerts": alerts,
        "ranked_promotions": {
            sc: [
                {
                    "rank": c["rank"],
                    "filter_name": c["filter_name"],
                    "display_name": FILTER_DISPLAY.get(c["filter_name"], c["filter_name"]),
                    "trades": c["stats"]["trades"],
                    "avg_r": c["stats"]["avg_r"],
                    "net_pnl_inr": c["stats"]["net_pnl_inr"],
                    "volume_pct": c["volume_pct"],
                }
                for c in clist
            ]
            for sc, clist in ranked_promotions.items()
            if clist
        },
    }
