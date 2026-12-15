"""
dashboard/analytics.py — Single-pass pure-stdlib trade ledger KPI calculator,
Version A/B Comparator, Breakdown Matrices, Gate Funnel, and Decision Advisor.
"""
from __future__ import annotations

from collections import defaultdict
import json
import logging
import math
from pathlib import Path
from typing import Any, Dict, List, Optional

from core import config as cfg

log = logging.getLogger(__name__)

RF_ANNUAL = 0.07
TRADING_DAYS_YEAR = 252.0


def compute_fee_drag_pct(charges_inr: float, win_gross_pnl_inr: float) -> float:
    """Canonical SSOT fee-drag formula: total charges as % of GROSS winning-trade PnL."""
    if win_gross_pnl_inr <= 0.0:
        return 0.0
    return round((float(charges_inr) / float(win_gross_pnl_inr)) * 100.0, 2)


def compute_trade_giveback(
    mfe_r: float,
    net_r: float,
    net_pnl_inr: float,
    one_r_inr: float,
) -> Dict[str, float]:
    """Canonical SSOT giveback on a consistent NET basis (no mixed NET-R / GROSS-INR drift)."""
    if mfe_r <= 0.05:
        return {"giveback_net_r": 0.0, "giveback_net_inr": 0.0}
    gb_r = max(0.0, float(mfe_r) - float(net_r))
    gb_inr = max(0.0, float(mfe_r) * float(one_r_inr) - float(net_pnl_inr)) if one_r_inr > 0.0 else 0.0
    return {
        "giveback_net_r": round(gb_r, 3),
        "giveback_net_inr": round(gb_inr, 2),
    }


def compute_max_dd_pcts(
    max_dd_inr: float,
    daily_loss_cap_rs: Optional[float] = None,
    equity_rs: Optional[float] = None,
) -> Dict[str, float]:
    """Splits drawdown percentages cleanly into daily-loss-cap vs account-equity denominators."""
    cap = float(cfg.compute_account_max_daily_loss_rs()) if daily_loss_cap_rs is None else float(daily_loss_cap_rs)
    eq = float(cfg.ACCOUNT_CAPITAL_RS) if equity_rs is None else float(equity_rs)
    dd = max(0.0, float(max_dd_inr))
    return {
        "max_dd_pct_of_cap": round((dd / max(1.0, cap)) * 100.0, 2),
        "max_dd_pct_of_equity": round((dd / max(1.0, eq)) * 100.0, 2),
    }


def load_closed_trades(reports_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    rdir = reports_dir or cfg.REPORTS_DIR
    fp = rdir / "trades.jsonl"
    if not fp.is_file():
        return []
    out: List[Dict[str, Any]] = []
    for line in fp.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            out.append(json.loads(line))
        except Exception as exc:
            log.warning("Skipping malformed trade record in %s: %s", fp, exc)
            continue
    return out


def _compute_group_kpis(rows: List[Dict[str, Any]], capital_rs: Optional[float] = None) -> Dict[str, Any]:
    cap_rs = float(cfg.ACCOUNT_CAPITAL_RS) if capital_rs is None else float(capital_rs)
    n = len(rows)
    if n == 0:
        return {
            "trades": 0,
            "wins": 0,
            "losses": 0,
            "win_rate_pct": 0.0,
            "gross_pnl_inr": 0.0,
            "charges_inr": 0.0,
            "net_pnl_inr": 0.0,
            "fee_drag_pct": 0.0,
            "profit_factor": 0.0,
            "expectancy_inr": 0.0,
            "expectancy_r": 0.0,
            "avg_win_r": 0.0,
            "avg_loss_r": 0.0,
            "max_dd_inr": 0.0,
            "max_dd_pct_of_cap": 0.0,
            "max_dd_pct_of_equity": 0.0,
            "calmar": 0.0,
            "sharpe": 0.0,
            "sortino": 0.0,
            "avg_capture_pct": 0.0,
            "total_giveback_inr": 0.0,
        }

    wins = 0
    losses = 0
    gross_sum = 0.0
    charges_sum = 0.0
    net_sum = 0.0
    gross_win_inr = 0.0
    win_gross_pnl_inr = 0.0
    gross_loss_inr = 0.0
    win_r_sum = 0.0
    loss_r_sum = 0.0
    net_r_sum = 0.0
    capture_vals: List[float] = []
    giveback_sum = 0.0

    equity = 0.0
    peak_eq = 0.0
    max_dd = 0.0
    daily_pnl: Dict[str, float] = defaultdict(float)

    ordered_rows = sorted(rows, key=lambda r: str(r.get("exit_ts") or r.get("entry_ts") or ""))
    for r in ordered_rows:
        net = float(r.get("net_pnl_inr", 0.0))
        gross = float(r.get("gross_pnl_inr", 0.0))
        chg = float(r.get("charges_inr", 0.0))
        nr = float(r.get("net_r", 0.0))
        mfe_r = float(r.get("mfe_r", 0.0))
        r_pts = float(r.get("initial_opt_risk_pts", 0.0))
        units = int(r.get("lots", 1)) * int(r.get("lot_size", 1))

        gross_sum += gross
        charges_sum += chg
        net_sum += net
        net_r_sum += nr

        if net > 0:
            wins += 1
            gross_win_inr += net
            win_gross_pnl_inr += gross if gross > 0 else (net + chg)
            win_r_sum += nr
        else:
            losses += 1
            gross_loss_inr += abs(net)
            loss_r_sum += nr

        if mfe_r > 0.05:
            cap = max(0.0, min(100.0, (nr / mfe_r) * 100.0))
            capture_vals.append(cap)
            one_r_inr = r_pts * units if (r_pts > 0 and units > 0) else 0.0
            giveback_sum += compute_trade_giveback(mfe_r, nr, net, one_r_inr)["giveback_net_inr"]

        equity += net
        if equity > peak_eq:
            peak_eq = equity
        dd = peak_eq - equity
        if dd > max_dd:
            max_dd = dd

        day_key = str(r.get("exit_ts", r.get("entry_ts", "")))[:10] or "unknown"
        daily_pnl[day_key] += net

    pf = round(gross_win_inr / gross_loss_inr, 2) if gross_loss_inr > 0 else (99.0 if gross_win_inr > 0 else 0.0)
    fee_drag = compute_fee_drag_pct(charges_sum, win_gross_pnl_inr)
    dd_pcts = compute_max_dd_pcts(max_dd, equity_rs=cap_rs)
    calmar = round(net_sum / max_dd, 2) if max_dd > 0 else (round(net_sum / max(1.0, cap_rs * 0.01), 2) if net_sum > 0 else 0.0)

    sharpe = 0.0
    sortino = 0.0
    day_rets = [pnl / max(1.0, cap_rs) for pnl in daily_pnl.values()]
    if len(day_rets) >= 2:
        rf_daily = RF_ANNUAL / TRADING_DAYS_YEAR
        excess = [x - rf_daily for x in day_rets]
        mean_ex = sum(excess) / len(excess)
        var = sum((x - mean_ex) ** 2 for x in excess) / (len(excess) - 1)
        std = math.sqrt(max(0.0, var))
        if std > 1e-12:
            sharpe = round((mean_ex / std) * math.sqrt(TRADING_DAYS_YEAR), 2)
        downside_sq = [min(0.0, x) ** 2 for x in excess]
        down_dev = math.sqrt(sum(downside_sq) / len(excess))
        if down_dev > 1e-12:
            sortino = round((mean_ex / down_dev) * math.sqrt(TRADING_DAYS_YEAR), 2)

    return {
        "trades": n,
        "wins": wins,
        "losses": losses,
        "win_rate_pct": round((wins / n) * 100.0, 1),
        "gross_pnl_inr": round(gross_sum, 2),
        "charges_inr": round(charges_sum, 2),
        "net_pnl_inr": round(net_sum, 2),
        "fee_drag_pct": fee_drag,
        "profit_factor": pf,
        "expectancy_inr": round(net_sum / n, 2),
        "expectancy_r": round(net_r_sum / n, 3),
        "avg_win_r": round(win_r_sum / wins, 3) if wins > 0 else 0.0,
        "avg_loss_r": round(loss_r_sum / losses, 3) if losses > 0 else 0.0,
        "max_dd_inr": round(max_dd, 2),
        "max_dd_pct_of_cap": dd_pcts["max_dd_pct_of_cap"],
        "max_dd_pct_of_equity": dd_pcts["max_dd_pct_of_equity"],
        "calmar": calmar,
        "sharpe": sharpe,
        "sortino": sortino,
        "avg_capture_pct": round(sum(capture_vals) / len(capture_vals), 1) if capture_vals else 0.0,
        "total_giveback_inr": round(giveback_sum, 2),
    }


def get_performance_summary(
    reports_dir: Optional[Path] = None,
    trades: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Computes overall, per-lane, and per-symbol portfolio analytics."""
    rows = load_closed_trades(reports_dir) if trades is None else list(trades)
    total_cap = float(cfg.ACCOUNT_CAPITAL_RS)

    by_lane_rows: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    by_sym_rows: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by_lane_rows[str(r.get("lane", "UNKNOWN"))].append(r)
        by_sym_rows[str(r.get("symbol", "UNKNOWN"))].append(r)

    lane_caps = {p.lane: p.capital_rs for p in cfg.PROFILES.values()}
    by_lane = {
        lane: _compute_group_kpis(lrows, capital_rs=lane_caps.get(lane, total_cap))
        for lane, lrows in sorted(by_lane_rows.items())
    }
    by_symbol = {
        sym: _compute_group_kpis(srows, capital_rs=total_cap)
        for sym, srows in sorted(by_sym_rows.items())
    }

    return {
        "overall": _compute_group_kpis(rows, capital_rs=total_cap),
        "by_lane": by_lane,
        "by_symbol": by_symbol,
    }


def compute_equity_and_drawdown(trades: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Returns chronological equity curve (gross vs net) and running drawdown for SVG charts."""
    ordered = sorted(trades, key=lambda t: str(t.get("exit_ts") or t.get("entry_ts") or ""))
    gross_cum = 0.0
    net_cum = 0.0
    peak_net = 0.0
    points: List[Dict[str, Any]] = []
    for idx, t in enumerate(ordered, 1):
        gross_cum += float(t.get("gross_pnl_inr", 0.0))
        net_cum += float(t.get("net_pnl_inr", 0.0))
        if net_cum > peak_net:
            peak_net = net_cum
        dd = peak_net - net_cum
        points.append({
            "idx": idx,
            "trade_id": str(t.get("trade_id", "")),
            "ts": str(t.get("exit_ts") or t.get("entry_ts") or ""),
            "symbol": str(t.get("symbol", "")),
            "lane": str(t.get("lane", "")),
            "net_pnl_inr": round(float(t.get("net_pnl_inr", 0.0)), 2),
            "gross_cum": round(gross_cum, 2),
            "net_cum": round(net_cum, 2),
            "drawdown_inr": round(-dd, 2),
            "net_r": round(float(t.get("net_r", 0.0)), 3),
            "mfe_r": round(float(t.get("mfe_r", 0.0)), 3),
        })
    return points


def compute_version_comparison(trades: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Groups closed trades by strategy_version (e.g. v3.1, v3.2, v4.0) for A/B comparison."""
    buckets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for t in trades:
        ver = str(t.get("strategy_version") or "legacy").strip()
        buckets[ver].append(t)
    return {
        ver: _compute_group_kpis(rows)
        for ver, rows in sorted(buckets.items(), reverse=True)
    }


def compute_breakdown_matrices(trades: List[Dict[str, Any]]) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """Computes KPI breakdowns by setup, exit reason, symbol, entry hour (IST), and session window."""
    by_setup: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    by_exit: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    by_symbol: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    by_hour: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    by_session: Dict[str, List[Dict[str, Any]]] = {
        "Morning (9:30–12:00)": [],
        "Midday (12:00–3:30)": [],
        "Evening (3:30–11:00)": [],
    }

    for t in trades:
        by_setup[str(t.get("setup_reason") or "UNKNOWN")].append(t)
        by_exit[str(t.get("exit_reason") or "UNKNOWN")].append(t)
        by_symbol[str(t.get("symbol") or "UNKNOWN")].append(t)
        ts = str(t.get("entry_ts") or "")
        hr = ts[11:13] + ":00" if len(ts) >= 13 else "Unknown"
        by_hour[hr].append(t)
        if len(ts) >= 16 and ts[11:13].isdigit() and ts[14:16].isdigit():
            hhmm = int(ts[11:13]) * 100 + int(ts[14:16])
            if hhmm < 1200:
                by_session["Morning (9:30–12:00)"].append(t)
            elif hhmm < 1530:
                by_session["Midday (12:00–3:30)"].append(t)
            else:
                by_session["Evening (3:30–11:00)"].append(t)

    return {
        "by_setup": {k: _compute_group_kpis(v) for k, v in sorted(by_setup.items())},
        "by_exit": {k: _compute_group_kpis(v) for k, v in sorted(by_exit.items())},
        "by_symbol": {k: _compute_group_kpis(v) for k, v in sorted(by_symbol.items())},
        "by_hour": {k: _compute_group_kpis(v) for k, v in sorted(by_hour.items())},
        "by_session": {k: _compute_group_kpis(v) for k, v in by_session.items() if v},
    }


def compute_gate_funnel(decisions: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Builds horizontal gate rejection funnel and symbol-by-symbol block matrix."""
    reason_counts: Dict[str, int] = defaultdict(int)
    blocked_reason_counts: Dict[str, int] = defaultdict(int)
    status_counts: Dict[str, int] = defaultdict(int)
    sym_blocks: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))

    for d in decisions:
        st = str(d.get("status") or "UNKNOWN")
        rsn = str(d.get("reason_code") or "UNKNOWN")
        sym = str(d.get("symbol") or "UNKNOWN")
        status_counts[st] += 1
        if st == "SIGNAL_QUEUED":
            continue
        reason_counts[rsn] += 1
        if st != "NO_SIGNAL":
            blocked_reason_counts[rsn] += 1
            sym_blocks[sym][rsn] += 1

    funnel = [
        {"reason": k, "count": v}
        for k, v in sorted(reason_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:16]
    ]
    blocked_funnel = [
        {"reason": k, "count": v}
        for k, v in sorted(blocked_reason_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:16]
    ]
    symbol_matrix = []
    for sym, rmap in sorted(sym_blocks.items()):
        total_b = sum(rmap.values())
        top_rsn, top_cnt = max(rmap.items(), key=lambda kv: kv[1])
        symbol_matrix.append({
            "symbol": sym,
            "total_blocks": total_b,
            "top_reason": top_rsn,
            "top_count": top_cnt,
            "reasons": dict(sorted(rmap.items(), key=lambda kv: -kv[1])[:4]),
        })
    symbol_matrix.sort(key=lambda r: -r["total_blocks"])
    return {
        "total_events": len(decisions),
        "status_counts": dict(status_counts),
        "funnel": funnel,
        "blocked_funnel": blocked_funnel,
        "symbol_matrix": symbol_matrix,
    }


def _confidence_tier(n: int) -> str:
    if n >= 40:
        return "High Confidence"
    if n >= 20:
        return "Confirmed"
    return "Early Sample"


_LANE_DISPLAY = {
    "MCX_CRUDE": "MCX Crude Oil",
    "MCX_NATGAS": "MCX NatGas Mini",
    "NSE_STOCKS": "NSE Stock Options",
}

_LANE_TO_PROFILE = {
    "MCX_CRUDE": "CRUDEOIL",
    "MCX_NATGAS": "NATGASMINI",
    "NSE_STOCKS": "NSE_STOCK",
}

_FILTER_DISPLAY = {
    "OVEREXTENDED": "Chasing Breakout",
    "VWAP_EXTENDED": "Extended from VWAP",
    "LUNCH_CHOP": "Lunch Hour Chop",
    "LOW_EFFICIENCY": "Choppy Price Flow",
    "ADX_EXHAUSTION": "Exhausted Trend",
    "EVAPORATING_BID": "Thin Bid Book",
    "SPOOFED_BOOK": "Spoofed Depth",
    "OPT_BELOW_ATP": "Below Avg Price",
}

_VARIANT_LABELS = {
    "V0_BASELINE": "Current Active Exit",
    "V1_CLASSIC_3RUNG": "Classic 3-Rung Ladder",
    "V2_WIDE_RUNNER": "Wide Runner Trail",
    "V3_FIXED_20R": "Fixed 2.0R Target",
    "V4_UNIFIED_TIGHT": "Tight 2-Stage Trail",
    "V5_NO_TRAIL_EOD": "No Trail (Hold to EOD)",
}


def describe_exit_variant(vid: str) -> Dict[str, Any]:
    """Returns plain-English label, rule summary, and exact Current -> Proposed edits for an exit variant."""
    spec = cfg.SHADOW_VARIANTS.get(vid) or {}
    mode = str(spec.get("mode", "")).upper()
    label = _VARIANT_LABELS.get(vid, vid.replace("_", " "))
    crude = cfg.PROFILES.get("CRUDEOIL")
    ng = cfg.PROFILES.get("NATGASMINI")
    nse = cfg.PROFILES.get("NSE_STOCK")

    if mode == "BASELINE" or vid == "V0_BASELINE":
        return {
            "id": vid,
            "label": label,
            "summary": "Your active per-lane 2-stage profit lock and trailing floor.",
            "target_fields": [],
            "changes": [],
        }

    if mode == "UNIFIED_2STAGE":
        s1_r = float(spec.get("s1_r", 0.45))
        s1_cap = float(spec.get("s1_cap_inr", 1200.0))
        s2_r = float(spec.get("s2_r", 0.85))
        s2_cap = float(spec.get("s2_cap_inr", 2000.0))
        base_k = float(spec.get("base_keep", 0.50))
        slope = float(spec.get("slope", 0.14))
        max_k = float(spec.get("max_keep", 0.85))

        cur_s1 = (
            f"Crude {crude.unified_stage1_trigger_r:.2f}R · NatGas {ng.unified_stage1_trigger_r:.2f}R · NSE {nse.unified_stage1_trigger_r:.2f}R"
            if (crude and ng and nse) else "0.75R"
        )
        cur_s2 = (
            f"Crude {crude.unified_stage2_start_r:.2f}R · NatGas {ng.unified_stage2_start_r:.2f}R · NSE {nse.unified_stage2_start_r:.2f}R"
            if (crude and ng and nse) else "1.10R–1.15R"
        )
        cur_keep = (
            f"Crude {round(crude.unified_trail_base_keep*100)}%/{crude.unified_trail_slope:.2f}/{round(crude.unified_trail_max_keep*100)}% · "
            f"NSE {round(nse.unified_trail_base_keep*100)}%/{nse.unified_trail_slope:.2f}/{round(nse.unified_trail_max_keep*100)}%"
            if (crude and nse) else "50%–52% base"
        )
        return {
            "id": vid,
            "label": label,
            "summary": f"Lock breakeven at {s1_r:.2f}R (cap ₹{s1_cap:,.0f}/lot), trail from {s2_r:.2f}R keeping {round(base_k*100)}%–{round(max_k*100)}%.",
            "target_fields": ["unified_stage1_trigger_r", "unified_stage2_start_r"],
            "changes": [
                {"param": "unified_stage1_trigger_r", "field_key": "unified_stage1_trigger_r", "current": cur_s1, "proposed": f"{s1_r:.2f}R", "proposed_value": round(s1_r, 2)},
                {"param": "unified_stage1_cap_inr_per_lot", "current": "₹800–₹1,500", "proposed": f"₹{s1_cap:,.0f}"},
                {"param": "unified_stage2_start_r", "field_key": "unified_stage2_start_r", "current": cur_s2, "proposed": f"{s2_r:.2f}R", "proposed_value": round(s2_r, 2)},
                {"param": "unified_stage2_cap_inr_per_lot", "current": "₹1,400–₹2,500", "proposed": f"₹{s2_cap:,.0f}"},
                {"param": "unified_trail_base / slope / max", "current": cur_keep, "proposed": f"{round(base_k*100)}% / {slope:.2f} / {round(max_k*100)}%"},
            ],
        }

    if mode == "FIXED_TARGET":
        tgt_r = float(spec.get("target_r", 2.0))
        def _fmt_tgt(p: Optional[cfg.AssetProfile]) -> str:
            if not p:
                return "—"
            hr = float(getattr(p, "unified_hard_target_r", 0.0) or 0.0)
            return f"{hr:.2f}R" if hr > 0 else "uncapped"
        cur_tgt = f"Crude {_fmt_tgt(crude)} · NatGas {_fmt_tgt(ng)} · NSE {_fmt_tgt(nse)}" if (crude or ng or nse) else "Trail"
        return {
            "id": vid,
            "label": label,
            "summary": f"Hold until hard +{tgt_r:.1f}R target or initial stop; no intermediate trailing.",
            "target_fields": ["unified_hard_target_r"],
            "changes": [
                {"param": "unified_hard_target_r", "field_key": "unified_hard_target_r", "current": cur_tgt, "proposed": f"{tgt_r:.2f}R fixed target", "proposed_value": round(tgt_r, 2)},
            ],
        }

    if mode == "CLASSIC_3RUNG":
        return {
            "id": vid,
            "label": label,
            "summary": "Discrete 3-rung ladder (arm at 0.60–0.70R, 1.10–1.25R, target 1.65–1.85R).",
            "target_fields": ["unified_stage1_trigger_r", "unified_stage2_start_r"],
            "changes": [
                {"param": "UNIFIED_EXIT_ENABLED_BY_PROFILE", "current": "True (2-Stage Trail)", "proposed": "False (Classic 3-Rung)"},
            ],
        }

    if mode == "WIDE_RUNNER":
        return {
            "id": vid,
            "label": label,
            "summary": f"Breakeven at {spec.get('be_r', 1.0)}R, trail from {spec.get('trail_arm_r', 1.4)}R with {spec.get('trail_dist_r', 0.75)}R room.",
            "target_fields": ["unified_stage1_trigger_r", "unified_stage2_start_r"],
            "changes": [
                {"param": "Stage 1 / Stage 2 Trigger", "current": "0.75R / 1.10R–1.15R", "proposed": f"{spec.get('be_r', 1.0)}R / {spec.get('trail_arm_r', 1.4)}R"},
            ],
        }

    return {
        "id": vid,
        "label": label,
        "summary": "Initial stop only; hold winners until end-of-day flatten.",
        "target_fields": [],
        "changes": [],
    }


def get_exit_variants_metadata() -> Dict[str, Dict[str, Any]]:
    return {vid: describe_exit_variant(vid) for vid in cfg.SHADOW_VARIANTS.keys()}


def compute_decision_advisor(
    perf: Dict[str, Any],
    shadow_strategies: Dict[str, Dict[str, Any]],
    shadow_ghosts: Dict[str, Dict[str, Any]],
    shadow_variants: Dict[str, Dict[str, Any]],
    *, 
    filter_governance: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Generates concrete, non-contradictory Action Plan cards with exact Current -> Proposed values."""
    cards: List[Dict[str, Any]] = []
    overall = perf.get("overall") or {}
    base_avg_r = float(overall.get("expectancy_r", 0.0))

    # Pre-scan best exit variant so lane cards can reference exact concrete rules to apply
    best_vid = ""
    best_delta = 0.0
    best_cnt = 0
    base_v = shadow_variants.get("V0_BASELINE")
    if base_v and int(base_v.get("count", 0)) >= 10:
        for vid, v in shadow_variants.items():
            if vid == "V0_BASELINE":
                continue
            cnt = int(v.get("count", 0))
            delta = float(v.get("delta_vs_baseline", 0.0))
            if cnt >= 10 and delta > best_delta:
                best_delta = delta
                best_vid = vid
                best_cnt = cnt
    best_exit_meta = describe_exit_variant(best_vid) if (best_vid and best_delta > 500.0) else None

    # 1. Lane Health, Anomaly Detection & Readiness
    for lane_key, stats in (perf.get("by_lane") or {}).items():
        lane_name = _LANE_DISPLAY.get(lane_key, lane_key)
        profile_key = _LANE_TO_PROFILE.get(lane_key, "")
        prof = cfg.PROFILES.get(profile_key)
        n = int(stats.get("trades", 0))
        pf = float(stats.get("profit_factor", 0.0))
        exp_r = float(stats.get("expectancy_r", 0.0))
        fee_drag = float(stats.get("fee_drag_pct", 0.0))
        net = float(stats.get("net_pnl_inr", 0.0))

        is_anomaly = (n >= 5 and net <= -5000.0) or (n >= 5 and pf < 0.50 and net <= -2500.0)

        if is_anomaly and n < 20:
            cards.append({
                "priority": 1,
                "action": "ANOMALY",
                "scope": "Lane Alert",
                "subject": lane_name,
                "lane": lane_key,
                "target_profile": profile_key,
                "target_filter": "",
                "target_fields": [],
                "rule_summary": f"Keep collecting to 20 trades or pause {lane_name} entries on Live Desk if losses persist.",
                "confidence": f"Early Warning ({n}/20 trades)",
                "sample_n": n,
                "est_impact_inr": round(net, 2),
                "headline": f"{lane_name} is down ₹{abs(net):,.0f} (PF {pf:.2f} over {n} trades)",
                "detail": f"Drawdown is elevated for an early sample. Do not tweak entry logic yet — either keep collecting to 20 trades or pause {lane_name} entries on Live Desk if losses persist.",
                "changes": [
                    {"param": "Recommended Action", "current": "Collecting baseline", "proposed": f"Monitor closely or Pause {lane_name} on Live Desk"},
                ],
                "can_edit": False,
                "cta_label": "Go to Live Desk",
                "cta_tab": "live",
                "workbench_section": "profiles",
            })
        elif n < 20:
            rem = 20 - n
            cards.append({
                "priority": 5,
                "action": "WAIT",
                "scope": "Lane Sample",
                "subject": lane_name,
                "lane": lane_key,
                "target_profile": profile_key,
                "target_filter": "",
                "target_fields": [],
                "rule_summary": "",
                "confidence": f"Collecting ({n}/20 trades)",
                "sample_n": n,
                "est_impact_inr": round(net, 2) if n > 0 else 0.0,
                "headline": f"{lane_name}: Wait for {rem} more trade{'s' if rem != 1 else ''} before changing settings",
                "detail": f"Current Net P&L ₹{net:+,.0f}, Profit Factor {pf:.2f}, Expectancy {exp_r:+.2f}R. No parameter edits until 20 closed trades.",
                "changes": [],
                "can_edit": False,
                "cta_label": "Inspect Evidence",
                "cta_tab": "analytics",
                "workbench_section": "profiles",
            })
        elif pf >= 1.35 and exp_r >= 0.15 and fee_drag <= 15.0:
            cards.append({
                "priority": 3,
                "action": "READY",
                "scope": "Lane Live-Ready",
                "subject": lane_name,
                "lane": lane_key,
                "target_profile": profile_key,
                "target_filter": "",
                "target_fields": [],
                "rule_summary": "",
                "confidence": f"{_confidence_tier(n)} ({n} trades)",
                "sample_n": n,
                "est_impact_inr": round(net, 2),
                "headline": f"{lane_name} meets all live-readiness gates",
                "detail": f"Net ₹{net:+,.0f}, PF {pf:.2f}, Expectancy {exp_r:+.2f}R, Fee Drag {fee_drag:.1f}% across {n} trades. Keep current settings as is.",
                "changes": [],
                "can_edit": False,
                "cta_label": "Inspect Evidence",
                "cta_tab": "analytics",
                "workbench_section": "profiles",
            })
        elif pf < 1.0 or exp_r < 0.0:
            lane_changes: List[Dict[str, str]] = []
            lane_fields: List[str] = ["unified_stage1_trigger_r", "unified_stage2_start_r", "max_daily_loss_rs"]
            if best_exit_meta and best_exit_meta.get("changes"):
                lane_changes = list(best_exit_meta["changes"])
                lane_fields = list(best_exit_meta.get("target_fields") or lane_fields)
                if "max_daily_loss_rs" not in lane_fields:
                    lane_fields.append("max_daily_loss_rs")
                rule_summary = (
                    f"Apply {best_exit_meta['label']} to {lane_name}: {best_exit_meta['summary']} "
                    f"(or reduce Daily Loss Cap / pause entries on Live Desk)."
                )
            elif prof:
                new_s1 = max(0.45, round(prof.unified_stage1_trigger_r - 0.15, 2))
                new_s2 = max(0.85, round(prof.unified_stage2_start_r - 0.15, 2))
                new_cap = int(round(prof.max_daily_loss_rs * 0.75 / 500.0) * 500)
                lane_changes = [
                    {"param": "unified_stage1_trigger_r", "field_key": "unified_stage1_trigger_r", "current": f"{prof.unified_stage1_trigger_r:.2f}R", "proposed": f"{new_s1:.2f}R (lock breakeven earlier)", "proposed_value": new_s1},
                    {"param": "unified_stage2_start_r", "field_key": "unified_stage2_start_r", "current": f"{prof.unified_stage2_start_r:.2f}R", "proposed": f"{new_s2:.2f}R (start trailing earlier)", "proposed_value": new_s2},
                    {"param": "max_daily_loss_rs", "field_key": "max_daily_loss_rs", "current": f"₹{prof.max_daily_loss_rs:,.0f}", "proposed": f"₹{new_cap:,.0f} (tighten daily stop)", "proposed_value": new_cap},
                ]
                rule_summary = (
                    f"Tighten profit-lock triggers and daily loss cap on {lane_name} "
                    f"(Stage 1 → {new_s1:.2f}R, Stage 2 → {new_s2:.2f}R, Daily Loss Cap → ₹{new_cap:,.0f}) or pause lane on Live Desk."
                )
            else:
                lane_changes = [
                    {"param": "Next Step", "current": "Active Paper Lane", "proposed": "Tighten Stage 1/2 exit triggers or reduce Daily Loss Cap"},
                ]
                rule_summary = f"Tighten exit triggers or reduce Daily Loss Cap on {lane_name} (or pause entries on Live Desk)."

            cards.append({
                "priority": 1,
                "action": "ANOMALY",
                "scope": "Lane Underperforming",
                "subject": lane_name,
                "lane": lane_key,
                "target_profile": profile_key,
                "target_filter": "",
                "target_fields": lane_fields,
                "rule_summary": rule_summary,
                "confidence": f"{_confidence_tier(n)} ({n} trades)",
                "sample_n": n,
                "est_impact_inr": round(net, 2),
                "headline": f"{lane_name} has negative edge (PF {pf:.2f}, ₹{net:+,.0f})",
                "detail": f"Across {n} trades, Expectancy is {exp_r:+.2f}R. Apply the rule below directly inside the {lane_name} lane box in Settings, or pause this lane on Live Desk.",
                "changes": lane_changes,
                "can_edit": True,
                "cta_label": "Open Lane Settings",
                "cta_tab": "settings",
                "workbench_section": "profiles",
            })
        else:
            marg_changes: List[Dict[str, str]] = []
            marg_fields = ["unified_stage1_trigger_r", "unified_stage2_start_r"]
            if prof:
                new_s1 = max(0.50, round(prof.unified_stage1_trigger_r - 0.10, 2))
                new_s2 = max(0.90, round(prof.unified_stage2_start_r - 0.10, 2))
                marg_changes = [
                    {"param": "unified_stage1_trigger_r", "field_key": "unified_stage1_trigger_r", "current": f"{prof.unified_stage1_trigger_r:.2f}R", "proposed": f"{new_s1:.2f}R", "proposed_value": new_s1},
                    {"param": "unified_stage2_start_r", "field_key": "unified_stage2_start_r", "current": f"{prof.unified_stage2_start_r:.2f}R", "proposed": f"{new_s2:.2f}R", "proposed_value": new_s2},
                ]
                marg_rule = f"Tighten Stage 1 ({prof.unified_stage1_trigger_r:.2f}R → {new_s1:.2f}R) and Stage 2 ({prof.unified_stage2_start_r:.2f}R → {new_s2:.2f}R) on {lane_name} to lift PF above 1.35."
            else:
                marg_rule = f"Tighten profit-lock triggers on {lane_name} to lift PF above 1.35 and cut fee drag below 15%."
            cards.append({
                "priority": 2,
                "action": "CHANGE",
                "scope": "Lane Marginal",
                "subject": lane_name,
                "lane": lane_key,
                "target_profile": profile_key,
                "target_filter": "",
                "target_fields": marg_fields,
                "rule_summary": marg_rule,
                "confidence": f"{_confidence_tier(n)} ({n} trades)",
                "sample_n": n,
                "est_impact_inr": round(net, 2),
                "headline": f"{lane_name}: Positive but below target (PF {pf:.2f}, Fee Drag {fee_drag:.1f}%)",
                "detail": f"Needs PF >= 1.35 and Fee Drag <= 15% over {n} trades. Lock gains slightly earlier in the {lane_name} lane box.",
                "changes": marg_changes,
                "can_edit": True,
                "cta_label": "Open Lane Settings",
                "cta_tab": "settings",
                "workbench_section": "profiles",
            })

    # 2. Alternative Exit Rule Comparison (Exact Current -> Proposed parameters on paired trades)
    if best_exit_meta:
        meta = best_exit_meta
        is_confirmed = best_cnt >= 20
        rem = max(0, 20 - best_cnt)
        cards.append({
            "priority": 2,
            "action": "CHANGE",
            "scope": "Exit Rule",
            "subject": meta["label"],
            "lane": "",
            "target_profile": "",
            "target_filter": "",
            "target_fields": list(meta.get("target_fields") or []),
            "rule_summary": f"Apply {meta['label']} across lane profiles: {meta['summary']}",
            "confidence": f"Confirmed ({best_cnt} trades)" if is_confirmed else f"Early Signal ({best_cnt}/20 trades)",
            "sample_n": best_cnt,
            "est_impact_inr": round(best_delta, 2),
            "headline": f"{meta['label']} beats current exit by +₹{best_delta:,.0f} ({best_cnt} replays)",
            "detail": (
                f"{meta['summary']} Sample is confirmed — apply the exact values below in Settings."
                if is_confirmed
                else f"{meta['summary']} Strong early signal; wait {rem} more trade{'s' if rem != 1 else ''} to confirm before applying these exact values:"
            ),
            "changes": meta["changes"],
            "can_edit": True,
            "cta_label": "Edit Exit Parameters",
            "cta_tab": "settings",
            "workbench_section": "profiles",
        })

    # 3. Filter Impact Audit (Clean v4.0 Filter Governance Engine when available; legacy fallback otherwise)
    if filter_governance is not None:
        cards.extend(list(filter_governance.get("cards") or []))
    else:
      for tag, g in shadow_ghosts.items():
        n = int(g.get("trades", 0))
        net = float(g.get("net_pnl_inr", 0.0))
        avg_r = float(g.get("avg_r", 0.0))
        fname = tag.replace("GHOST:", "")
        if fname.startswith("RISK_") or fname not in cfg.FILTER_ACTION:
            continue
        human_f = _FILTER_DISPLAY.get(fname, fname.replace("_", " "))
        cur_mode = str(cfg.FILTER_ACTION.get(fname, "")).upper()
        if n < 10 or cur_mode not in ("LIVE", "SHADOW"):
            continue
        if cur_mode == "LIVE":
            if net > 0 and avg_r >= 0.15:
                cards.append({
                    "priority": 2,
                    "action": "CHANGE",
                    "scope": "Entry Filter",
                    "subject": human_f,
                    "lane": "",
                    "target_profile": "",
                    "target_filter": fname,
                    "target_tag": tag,
                    "target_fields": [fname],
                    "rule_summary": f"Switch FILTER_ACTION[{fname}] ({human_f}) from LIVE to SHADOW so entries pass while impact continues to be logged.",
                    "confidence": f"{_confidence_tier(n)} ({n} blocked)",
                    "sample_n": n,
                    "est_impact_inr": round(net, 2),
                    "headline": f"Switch {human_f} from LIVE to SHADOW (+₹{net:,.0f} missed)",
                    "detail": f"Blocked setups would have averaged {avg_r:+.2f}R across {n} trades. Moving to SHADOW lets entries pass while continuing to track impact.",
                    "changes": [
                        {"param": f"FILTER_ACTION[{fname}]", "field_key": fname, "current": "LIVE (Blocking)", "proposed": "SHADOW (Log only)", "proposed_value": "SHADOW"},
                    ],
                    "can_edit": True,
                    "cta_label": "Edit Filter Mode",
                    "cta_tab": "settings",
                    "workbench_section": "filters",
                })
            elif net < 0:
                cards.append({
                    "priority": 4,
                    "action": "KEEP",
                    "scope": "Entry Filter",
                    "subject": human_f,
                    "lane": "",
                    "target_profile": "",
                    "target_filter": fname,
                    "target_tag": tag,
                    "target_fields": [fname],
                    "rule_summary": f"Keep FILTER_ACTION[{fname}] ({human_f}) in LIVE mode.",
                    "confidence": f"{_confidence_tier(n)} ({n} blocked)",
                    "sample_n": n,
                    "est_impact_inr": round(abs(net), 2),
                    "impact_label": "Saved",
                    "headline": f"Keep {human_f} active — prevented ₹{abs(net):,.0f} in losses",
                    "detail": f"Blocked {n} losing setups averaging {avg_r:+.2f}R. No change needed.",
                    "changes": [
                        {"param": f"FILTER_ACTION[{fname}]", "field_key": fname, "current": "LIVE (Blocking)", "proposed": "LIVE (Keep)", "proposed_value": "LIVE"},
                    ],
                    "can_edit": True,
                    "cta_label": "Open Filter Settings",
                    "cta_tab": "settings",
                    "workbench_section": "filters",
                })
        elif cur_mode == "SHADOW":
            if net < 0 and avg_r <= -0.10:
                cards.append({
                    "priority": 2,
                    "action": "CHANGE",
                    "scope": "Entry Filter",
                    "subject": human_f,
                    "lane": "",
                    "target_profile": "",
                    "target_filter": fname,
                    "target_tag": tag,
                    "target_fields": [fname],
                    "rule_summary": f"Promote FILTER_ACTION[{fname}] ({human_f}) from SHADOW to LIVE to block losing setups.",
                    "confidence": f"{_confidence_tier(n)} ({n} flagged)",
                    "sample_n": n,
                    "est_impact_inr": round(abs(net), 2),
                    "impact_label": "Saved",
                    "headline": f"Promote {human_f} from SHADOW to LIVE (would save ₹{abs(net):,.0f})",
                    "detail": f"Currently observing only. Flagged setups averaged {avg_r:+.2f}R across {n} trades — promoting to LIVE would prevent these losses.",
                    "changes": [
                        {"param": f"FILTER_ACTION[{fname}]", "field_key": fname, "current": "SHADOW (Log only)", "proposed": "LIVE (Blocking)", "proposed_value": "LIVE"},
                    ],
                    "can_edit": True,
                    "cta_label": "Edit Filter Mode",
                    "cta_tab": "settings",
                    "workbench_section": "filters",
                })
            elif net > 0:
                cards.append({
                    "priority": 4,
                    "action": "KEEP",
                    "scope": "Entry Filter",
                    "subject": human_f,
                    "lane": "",
                    "target_profile": "",
                    "target_filter": fname,
                    "target_tag": tag,
                    "target_fields": [fname],
                    "rule_summary": f"Keep FILTER_ACTION[{fname}] ({human_f}) in SHADOW mode.",
                    "confidence": f"{_confidence_tier(n)} ({n} flagged)",
                    "sample_n": n,
                    "est_impact_inr": round(net, 2),
                    "headline": f"Keep {human_f} in SHADOW — flagged setups made +₹{net:,.0f}",
                    "detail": f"Across {n} flagged setups averaging {avg_r:+.2f}R, blocking these would hurt performance. Leave in SHADOW.",
                    "changes": [
                        {"param": f"FILTER_ACTION[{fname}]", "field_key": fname, "current": "SHADOW (Log only)", "proposed": "SHADOW (Keep)", "proposed_value": "SHADOW"},
                    ],
                    "can_edit": True,
                    "cta_label": "Open Filter Settings",
                    "cta_tab": "settings",
                    "workbench_section": "filters",
                })

    # 4. Parallel Test Strategy Candidates
    for tag, s in shadow_strategies.items():
        n = int(s.get("trades", 0))
        pf = float(s.get("profit_factor", 0.0))
        avg_r = float(s.get("avg_r", 0.0))
        if n >= 15 and pf >= 1.45 and avg_r > base_avg_r + 0.10:
            toggle_key = "SHADOW_MCX_FULL_DAY_ENABLED" if "FULL_DAY" in tag.upper() else "SHADOW_STRATEGY_LAB_ENABLED"
            cards.append({
                "priority": 3,
                "action": "READY",
                "scope": "Test Strategy",
                "subject": tag.replace("_", " "),
                "lane": "",
                "target_profile": "",
                "target_filter": "",
                "target_tag": tag,
                "target_fields": [toggle_key],
                "rule_summary": f"Review {tag.replace('_', ' ')} lab setting ({toggle_key}) in Settings.",
                "confidence": f"{_confidence_tier(n)} ({n} trades)",
                "sample_n": n,
                "est_impact_inr": round(float(s.get("net_pnl_inr", 0.0)), 2),
                "headline": f"Test strategy {tag.replace('_', ' ')} outperforms live baseline",
                "detail": f"Profit Factor {pf:.2f}, {avg_r:+.2f}R avg vs primary {base_avg_r:+.2f}R across {n} shadow trades. Candidate for next scheduled strategy review.",
                "changes": [],
                "can_edit": False,
                "cta_label": "Open Lab Settings",
                "cta_tab": "settings",
                "workbench_section": "global",
            })

    if not cards:
        cards.append({
            "priority": 5,
            "action": "WAIT",
            "scope": "System",
            "subject": "Baseline Collection",
            "lane": "",
            "target_profile": "",
            "target_filter": "",
            "target_fields": [],
            "rule_summary": "",
            "confidence": f"Collecting ({int(overall.get('trades', 0))}/20 trades)",
            "sample_n": int(overall.get("trades", 0)),
            "headline": "No action needed — keep collecting baseline data",
            "detail": "Primary entry strategies are frozen for clean measurement. Concrete change cards and anomaly alerts appear automatically as trades close.",
            "changes": [],
            "can_edit": False,
            "cta_label": "",
            "cta_tab": "",
            "workbench_section": "profiles",
        })

    _tier_order = {"ANOMALY": 1, "CHANGE": 2, "READY": 3, "KEEP": 4, "WAIT": 5}
    cards.sort(
        key=lambda c: (
            _tier_order.get(str(c.get("action", "")).upper(), int(c.get("priority", 5))),
            -abs(float(c.get("est_impact_inr", 0.0) or 0.0)),
            -int(c.get("sample_n", 0) or 0),
        )
    )
    return cards
