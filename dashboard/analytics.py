"""
dashboard/analytics.py — Single-pass pure-stdlib trade ledger KPI calculator,
Version A/B Comparator, Breakdown Matrices, Gate Funnel, and Decision Advisor.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
import json
import logging
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core import config as cfg

log = logging.getLogger(__name__)

RF_ANNUAL = 0.07
TRADING_DAYS_YEAR = 252.0


def compute_fee_drag_pct(charges_inr: float, win_gross_pnl_inr: float) -> float:
    """Canonical SSOT fee-drag formula: total charges as % of GROSS winning-trade PnL.
    """
    if win_gross_pnl_inr <= 0.0:
        return 0.0
    return round((float(charges_inr) / float(win_gross_pnl_inr)) * 100.0, 2)


def compute_trade_giveback(
    mfe_r: float,
    net_r: float,
    net_pnl_inr: float,
    one_r_inr: float,
) -> Dict[str, float]:
    """Canonical SSOT giveback on a consistent NET basis (no mixed NET-R / GROSS-INR
    drift).
    """
    if mfe_r <= 0.05:
        return {"giveback_net_r": 0.0, "giveback_net_inr": 0.0}
    gb_r = max(0.0, float(mfe_r) - float(net_r))
    gb_inr = (
        max(0.0, float(mfe_r) * float(one_r_inr) - float(net_pnl_inr))
        if one_r_inr > 0.0
        else 0.0
    )
    return {
        "giveback_net_r": round(gb_r, 3),
        "giveback_net_inr": round(gb_inr, 2),
    }


def compute_max_dd_pcts(
    max_dd_inr: float,
    daily_loss_cap_rs: Optional[float] = None,
    equity_rs: Optional[float] = None,
) -> Dict[str, float]:
    """Splits drawdown percentages cleanly into daily-loss-cap vs account-equity
    denominators.
    """
    cap = (
        float(cfg.compute_account_max_daily_loss_rs())
        if daily_loss_cap_rs is None
        else float(daily_loss_cap_rs)
    )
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


def empty_trade_stats(**extra: Any) -> Dict[str, Any]:
    """Shared zero-trade KPI skeleton reused across analytics, governance, and dashboard
    slices.
    """
    base: Dict[str, Any] = {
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
    }
    base.update(extra)
    return base


def _compute_group_kpis(
    rows: List[Dict[str, Any]], capital_rs: Optional[float] = None
) -> Dict[str, Any]:
    cap_rs = float(cfg.ACCOUNT_CAPITAL_RS) if capital_rs is None else float(capital_rs)
    n = len(rows)
    if n == 0:
        return empty_trade_stats(
            avg_win_r=0.0,
            avg_loss_r=0.0,
            max_dd_inr=0.0,
            max_dd_pct_of_cap=0.0,
            max_dd_pct_of_equity=0.0,
            calmar=0.0,
            sharpe=0.0,
            sortino=0.0,
            avg_capture_pct=0.0,
            total_giveback_inr=0.0,
        )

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

    ordered_rows = sorted(
        rows, key=lambda r: str(r.get("exit_ts") or r.get("entry_ts") or "")
    )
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
            giveback_sum += compute_trade_giveback(mfe_r, nr, net, one_r_inr)[
                "giveback_net_inr"
            ]

        equity += net
        if equity > peak_eq:
            peak_eq = equity
        dd = peak_eq - equity
        if dd > max_dd:
            max_dd = dd

        day_key = str(r.get("exit_ts", r.get("entry_ts", "")))[:10] or "unknown"
        daily_pnl[day_key] += net

    pf = (
        round(gross_win_inr / gross_loss_inr, 2)
        if gross_loss_inr > 0
        else (99.0 if gross_win_inr > 0 else 0.0)
    )
    fee_drag = compute_fee_drag_pct(charges_sum, win_gross_pnl_inr)
    dd_pcts = compute_max_dd_pcts(max_dd, equity_rs=cap_rs)
    calmar = (
        round(net_sum / max_dd, 2)
        if max_dd > 0
        else (round(net_sum / max(1.0, cap_rs * 0.01), 2) if net_sum > 0 else 0.0)
    )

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
        "avg_capture_pct": round(sum(capture_vals) / len(capture_vals), 1)
        if capture_vals
        else 0.0,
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
    """Returns chronological equity curve (gross vs net) and running drawdown for SVG
    charts.
    """
    ordered = sorted(
        trades, key=lambda t: str(t.get("exit_ts") or t.get("entry_ts") or "")
    )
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
        points.append(
            {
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
            }
        )
    return points


def compute_version_comparison(
    trades: List[Dict[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    """Groups closed trades by strategy_version (e.g. v3.1, v3.2, v4.0) for A/B
    comparison.
    """
    buckets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for t in trades:
        ver = str(t.get("strategy_version") or "legacy").strip()
        buckets[ver].append(t)
    return {
        ver: _compute_group_kpis(rows)
        for ver, rows in sorted(buckets.items(), reverse=True)
    }


def compute_breakdown_matrices(
    trades: List[Dict[str, Any]],
) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """Computes KPI breakdowns by setup, exit reason, symbol, entry hour (IST), and
    session
    window.
    """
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
        for k, v in sorted(
            blocked_reason_counts.items(), key=lambda kv: (-kv[1], kv[0])
        )[:16]
    ]
    symbol_matrix: List[Dict[str, Any]] = []
    for sym, rmap in sorted(sym_blocks.items()):
        total_b = sum(rmap.values())
        top_rsn, top_cnt = max(rmap.items(), key=lambda kv: kv[1])
        symbol_matrix.append(
            {
                "symbol": sym,
                "total_blocks": total_b,
                "top_reason": top_rsn,
                "top_count": top_cnt,
                "reasons": dict(sorted(rmap.items(), key=lambda kv: -kv[1])[:4]),
            }
        )
    symbol_matrix.sort(key=lambda r: -int(r["total_blocks"]))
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
    "EVAPORATING_BID": "Thin Bid Book",
    "OPT_BELOW_ATP": "Below Avg Price",
    "LOW_PRE_ENTRY_DRIFT": "Low 5m Drift",
    "EXHAUSTION_EXTENDED": "Extended / Exhausted",
    "IV_SPIKE_PRE5M": "Pre-Entry IV Spike",
}

_VARIANT_LABELS = {
    "V0_BASELINE": "Current Active Exit",
    "V1_CLASSIC_3RUNG": "Classic 3-Rung Ladder",
    "V2_CRUDE_TIGHT_3RUNG": "Crude Compressed 3-Rung (0.70 / 1.05 / 1.65R)",
    "V3_RUNG15_LOCK": "Rung 1.5 Lock (0.85R → +0.45R)",
}


def _describe_unified_variant(
    vid: str,
    label: str,
    spec: Dict[str, Any],
    crude: Optional[cfg.AssetProfile],
    ng: Optional[cfg.AssetProfile],
    nse: Optional[cfg.AssetProfile],
) -> Dict[str, Any]:
    s1_r = float(spec.get("s1_r", 0.45))
    s1_cap = float(spec.get("s1_cap_inr", 1200.0))
    s2_r = float(spec.get("s2_r", 0.85))
    s2_cap = float(spec.get("s2_cap_inr", 2000.0))
    base_k = float(spec.get("base_keep", 0.50))
    slope = float(spec.get("slope", 0.14))
    max_k = float(spec.get("max_keep", 0.85))
    cur_s1 = (
        f"Crude {crude.unified_stage1_trigger_r:.2f}R · NatGas "
        f"{ng.unified_stage1_trigger_r:.2f}R · NSE {nse.unified_stage1_trigger_r:.2f}R"
        if (crude and ng and nse)
        else "0.75R"
    )
    cur_s2 = (
        f"Crude {crude.unified_stage2_start_r:.2f}R · NatGas "
        f"{ng.unified_stage2_start_r:.2f}R · NSE {nse.unified_stage2_start_r:.2f}R"
        if (crude and ng and nse)
        else "1.10R–1.15R"
    )
    cur_keep = (
        "Crude "
        f"{round(crude.unified_trail_base_keep * 100)}%/"
        f"{crude.unified_trail_slope:.2f}/{round(crude.unified_trail_max_keep * 100)}% "
        "· "
        "NSE "
        f"{round(nse.unified_trail_base_keep * 100)}%/{nse.unified_trail_slope:.2f}/"
        f"{round(nse.unified_trail_max_keep * 100)}%"
        if (crude and nse)
        else "50%–52% base"
    )
    return {
        "id": vid,
        "label": label,
        "summary": (
            f"Lock breakeven at {s1_r:.2f}R (cap ₹{s1_cap:,.0f}/lot), trail from "
            f"{s2_r:.2f}R keeping {round(base_k * 100)}%–{round(max_k * 100)}%."
        ),
        "target_fields": ["unified_stage1_trigger_r", "unified_stage2_start_r"],
        "changes": [
            {
                "param": "unified_stage1_trigger_r",
                "field_key": "unified_stage1_trigger_r",
                "current": cur_s1,
                "proposed": f"{s1_r:.2f}R",
                "proposed_value": round(s1_r, 2),
            },
            {
                "param": "unified_stage1_cap_inr_per_lot",
                "current": "₹800–₹1,500",
                "proposed": f"₹{s1_cap:,.0f}",
            },
            {
                "param": "unified_stage2_start_r",
                "field_key": "unified_stage2_start_r",
                "current": cur_s2,
                "proposed": f"{s2_r:.2f}R",
                "proposed_value": round(s2_r, 2),
            },
            {
                "param": "unified_stage2_cap_inr_per_lot",
                "current": "₹1,400–₹2,500",
                "proposed": f"₹{s2_cap:,.0f}",
            },
            {
                "param": "unified_trail_base / slope / max",
                "current": cur_keep,
                "proposed": (
                    f"{round(base_k * 100)}% / {slope:.2f} / "
                    f"{round(max_k * 100)}%"
                ),
            },
        ],
    }


def _describe_fixed_target_variant(
    vid: str,
    label: str,
    spec: Dict[str, Any],
    crude: Optional[cfg.AssetProfile],
    ng: Optional[cfg.AssetProfile],
    nse: Optional[cfg.AssetProfile],
) -> Dict[str, Any]:
    tgt_r = float(spec.get("target_r", 2.0))

    def _fmt_tgt(p: Optional[cfg.AssetProfile]) -> str:
        if not p:
            return "—"
        hr = float(getattr(p, "unified_hard_target_r", 0.0) or 0.0)
        return f"{hr:.2f}R" if hr > 0 else "uncapped"

    cur_tgt = (
        f"Crude {_fmt_tgt(crude)} · NatGas {_fmt_tgt(ng)} · NSE {_fmt_tgt(nse)}"
        if (crude or ng or nse)
        else "Trail"
    )
    return {
        "id": vid,
        "label": label,
        "summary": (
            f"Hold until hard +{tgt_r:.1f}R target or initial stop; no intermediate "
            "trailing."
        ),
        "target_fields": ["unified_hard_target_r"],
        "changes": [
            {
                "param": "unified_hard_target_r",
                "field_key": "unified_hard_target_r",
                "current": cur_tgt,
                "proposed": f"{tgt_r:.2f}R fixed target",
                "proposed_value": round(tgt_r, 2),
            },
        ],
    }


CLASSIC_EXIT_PROFILE_KEYS = (
    "rung1_arm_r",
    "rung1_floor_r",
    "rung2_arm_r",
    "rung2_floor_r",
    "rung3_target_r",
)


def _describe_classic_3rung_variant(
    vid: str, label: str, spec: Dict[str, Any], any_unified: bool
) -> Dict[str, Any]:
    prof_ovs = spec.get("profile_overrides") or {}
    if isinstance(prof_ovs, dict) and prof_ovs:
        changes: List[Dict[str, Any]] = []
        t_fields: List[str] = []
        summary_parts: List[str] = []
        for pk, ovs in prof_ovs.items():
            p_cur = cfg.PROFILES.get(pk)
            if not p_cur or not isinstance(ovs, dict):
                continue
            r1a = float(ovs.get("rung1_arm_r", p_cur.rung1_arm_r))
            r1f = float(ovs.get("rung1_floor_r", p_cur.rung1_floor_r))
            r2a = float(ovs.get("rung2_arm_r", p_cur.rung2_arm_r))
            r2f = float(ovs.get("rung2_floor_r", p_cur.rung2_floor_r))
            r3t = float(ovs.get("rung3_target_r", p_cur.rung3_target_r))
            summary_parts.append(
                f"{pk}: R1 {r1a:.2f}R→+{r1f:.2f}R · R2 {r2a:.2f}R→+{r2f:.2f}R · R3 "
                f"{r3t:.2f}R"
            )
            for fk in CLASSIC_EXIT_PROFILE_KEYS:
                if fk in ovs and abs(float(ovs[fk]) - float(getattr(p_cur, fk))) > 1e-6:
                    if fk not in t_fields:
                        t_fields.append(fk)
                    changes.append(
                        {
                            "param": f"{pk}.{fk}",
                            "field_key": fk,
                            "current": f"{float(getattr(p_cur, fk)):.2f}R",
                            "proposed": f"{float(ovs[fk]):.2f}R",
                            "proposed_value": round(float(ovs[fk]), 2),
                        }
                    )
        return {
            "id": vid,
            "label": label,
            "summary": " · ".join(summary_parts)
            if summary_parts
            else "Per-lane compressed 3-rung ladder.",
            "target_fields": t_fields
            or ["rung2_arm_r", "rung2_floor_r", "rung3_target_r"],
            "changes": changes,
        }
    r15_arm = float(spec.get("rung15_arm_r", 0.0) or 0.0)
    r15_floor = float(spec.get("rung15_floor_r", 0.0) or 0.0)
    if r15_arm > 0.0 and r15_floor > 0.0:
        return {
            "id": vid,
            "label": label,
            "summary": (
                f"Adds an intermediate Rung 1.5 floor on Classic 3-Rung: at "
                f"+{r15_arm:.2f}R confirmed peak, lock +{r15_floor:.2f}R floor "
                "(Rung 2 & Rung 3 unchanged)."
            ),
            "target_fields": ["rung1_arm_r", "rung1_floor_r", "rung2_arm_r"],
            "changes": [
                {
                    "param": "rung15_arm_r → rung15_floor_r",
                    "current": "None (gap between R1 and R2)",
                    "proposed": f"{r15_arm:.2f}R → +{r15_floor:.2f}R floor",
                },
            ],
        }
    if not any_unified:
        return {
            "id": vid,
            "label": label,
            "summary": "Discrete 3-rung ladder (currently active across all lanes).",
            "target_fields": ["rung1_arm_r", "rung2_arm_r", "rung3_target_r"],
            "changes": [],
        }
    return {
        "id": vid,
        "label": label,
        "summary": (
            "Discrete 3-rung ladder (Rung 1 breakeven, Rung 2 profit floor, Rung 3 "
            "hard target)."
        ),
        "target_fields": ["rung1_arm_r", "rung2_arm_r", "rung3_target_r"],
        "changes": [
            {
                "param": "UNIFIED_EXIT_ENABLED_BY_PROFILE",
                "current": "True (2-Stage Trail)",
                "proposed": "False (Classic 3-Rung)",
            },
        ],
    }


def describe_exit_variant(vid: str) -> Dict[str, Any]:
    """Returns plain-English label, rule summary, and exact Current -> Proposed edits
    for
    an exit variant.
    """
    spec = cfg.SHADOW_VARIANTS.get(vid) or {}
    mode = str(spec.get("mode", "")).upper()
    label = _VARIANT_LABELS.get(vid, vid.replace("_", " "))
    crude = cfg.PROFILES.get("CRUDEOIL")
    ng = cfg.PROFILES.get("NATGASMINI")
    nse = cfg.PROFILES.get("NSE_STOCK")
    any_unified = any(
        bool(getattr(p, "use_unified_exit", False)) for p in cfg.PROFILES.values()
    )
    if mode == "BASELINE" or vid == "V0_BASELINE":
        if not any_unified:
            return {
                "id": vid,
                "label": label,
                "summary": (
                    "Your active per-lane Classic 3-Rung profit ladder (Rung 1 "
                    "breakeven, Rung 2 floor, Rung 3 hard target)."
                ),
                "target_fields": ["rung1_arm_r", "rung2_arm_r", "rung3_target_r"],
                "changes": [],
            }
        return {
            "id": vid,
            "label": label,
            "summary": "Your active per-lane 2-stage profit lock and trailing floor.",
            "target_fields": [],
            "changes": [],
        }
    if mode == "UNIFIED_2STAGE":
        return _describe_unified_variant(vid, label, spec, crude, ng, nse)
    if mode == "FIXED_TARGET":
        return _describe_fixed_target_variant(vid, label, spec, crude, ng, nse)
    if mode == "CLASSIC_3RUNG":
        return _describe_classic_3rung_variant(vid, label, spec, any_unified)
    return {
        "id": vid,
        "label": label,
        "summary": f"Shadow exit variant ({mode or vid}).",
        "target_fields": [],
        "changes": [],
    }


def get_exit_variants_metadata() -> Dict[str, Dict[str, Any]]:
    return {vid: describe_exit_variant(vid) for vid in cfg.SHADOW_VARIANTS.keys()}


def build_filter_advisor_card(
    *,
    priority: int,
    action: str,
    subject: str,
    fname: str,
    tag: str,
    rule_summary: str,
    confidence: str,
    sample_n: int,
    est_impact_inr: float,
    headline: str,
    detail: str,
    changes: List[Dict[str, Any]],
    cta_label: str,
    impact_label: Optional[str] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Shared Entry Filter advisor card constructor used by analytics and
    filter_governance.
    """
    card: Dict[str, Any] = {
        "priority": priority,
        "action": action,
        "scope": "Entry Filter",
        "subject": subject,
        "lane": "",
        "target_profile": "",
        "target_filter": fname,
        "target_tag": tag,
        "target_fields": [fname],
        "rule_summary": rule_summary,
        "confidence": confidence,
        "sample_n": sample_n,
        "est_impact_inr": est_impact_inr,
        "headline": headline,
        "detail": detail,
        "changes": changes,
        "can_edit": True,
        "cta_label": cta_label,
        "cta_tab": "settings",
        "workbench_section": "filters",
    }
    if impact_label:
        card["impact_label"] = impact_label
    if extra:
        card.update(extra)
    return card


def _find_best_exit_variant(
    shadow_variants: Dict[str, Dict[str, Any]],
) -> Tuple[Optional[Dict[str, Any]], float, int]:
    best_vid = ""
    best_delta = 0.0
    best_cnt = 0
    any_unified = any(
        bool(getattr(p, "use_unified_exit", False)) for p in cfg.PROFILES.values()
    )
    base_v = shadow_variants.get("V0_BASELINE")
    if base_v and int(base_v.get("count", 0)) >= 10:
        for vid, v in shadow_variants.items():
            if vid == "V0_BASELINE" or vid not in cfg.SHADOW_VARIANTS:
                continue
            v_spec = cfg.SHADOW_VARIANTS.get(vid) or {}
            spec_mode = str(v_spec.get("mode", "")).upper()
            if (
                spec_mode == "CLASSIC_3RUNG"
                and not any_unified
                and not v_spec.get("profile_overrides")
                and not v_spec.get("rung15_arm_r")
            ):
                continue
            cnt = int(v.get("count", 0))
            delta = float(v.get("delta_vs_baseline", 0.0))
            if cnt >= 10 and delta > best_delta:
                best_delta = delta
                best_vid = vid
                best_cnt = cnt
    meta = (
        describe_exit_variant(best_vid) if (best_vid and best_delta > 500.0) else None
    )
    return meta, best_delta, best_cnt


def _build_underperforming_lane_card(
    lane_key: str,
    lane_name: str,
    profile_key: str,
    prof: Optional[cfg.AssetProfile],
    n: int,
    pf: float,
    exp_r: float,
    net: float,
    best_exit_meta: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    lane_changes: List[Dict[str, Any]] = []
    use_unified = bool(getattr(prof, "use_unified_exit", False)) if prof else False
    lane_fields: List[str] = (
        ["unified_stage1_trigger_r", "unified_stage2_start_r", "max_daily_loss_rs"]
        if use_unified
        else ["rung1_arm_r", "rung2_arm_r", "max_daily_loss_rs"]
    )
    if best_exit_meta and best_exit_meta.get("changes"):
        lane_changes = list(best_exit_meta["changes"])
        lane_fields = list(best_exit_meta.get("target_fields") or lane_fields)
        if "max_daily_loss_rs" not in lane_fields:
            lane_fields.append("max_daily_loss_rs")
        rule_summary = (
            f"Apply {best_exit_meta['label']} to {lane_name}: "
            f"{best_exit_meta['summary']} "
            f"(or reduce Daily Loss Cap / pause entries on Live Desk)."
        )
    elif prof and not use_unified:
        new_r1 = max(0.45, round(prof.rung1_arm_r - 0.10, 2))
        new_r2 = max(0.85, round(prof.rung2_arm_r - 0.10, 2))
        new_cap = int(round(prof.max_daily_loss_rs * 0.75 / 500.0) * 500)
        lane_changes = [
            {
                "param": "rung1_arm_r",
                "field_key": "rung1_arm_r",
                "current": f"{prof.rung1_arm_r:.2f}R",
                "proposed": f"{new_r1:.2f}R (arm Rung 1 BE earlier)",
                "proposed_value": new_r1,
            },
            {
                "param": "rung2_arm_r",
                "field_key": "rung2_arm_r",
                "current": f"{prof.rung2_arm_r:.2f}R",
                "proposed": f"{new_r2:.2f}R (arm Rung 2 floor earlier)",
                "proposed_value": new_r2,
            },
            {
                "param": "max_daily_loss_rs",
                "field_key": "max_daily_loss_rs",
                "current": f"₹{prof.max_daily_loss_rs:,.0f}",
                "proposed": f"₹{new_cap:,.0f} (tighten daily stop)",
                "proposed_value": new_cap,
            },
        ]
        rule_summary = (
            f"Tighten Classic 3-Rung arms and daily loss cap on {lane_name} "
            f"(Rung 1 → {new_r1:.2f}R, Rung 2 → {new_r2:.2f}R, Daily Loss Cap → "
            f"₹{new_cap:,.0f}) or pause lane on Live Desk."
        )
    elif prof:
        new_s1 = max(0.45, round(prof.unified_stage1_trigger_r - 0.15, 2))
        new_s2 = max(0.85, round(prof.unified_stage2_start_r - 0.15, 2))
        new_cap = int(round(prof.max_daily_loss_rs * 0.75 / 500.0) * 500)
        lane_changes = [
            {
                "param": "unified_stage1_trigger_r",
                "field_key": "unified_stage1_trigger_r",
                "current": f"{prof.unified_stage1_trigger_r:.2f}R",
                "proposed": f"{new_s1:.2f}R (lock breakeven earlier)",
                "proposed_value": new_s1,
            },
            {
                "param": "unified_stage2_start_r",
                "field_key": "unified_stage2_start_r",
                "current": f"{prof.unified_stage2_start_r:.2f}R",
                "proposed": f"{new_s2:.2f}R (start trailing earlier)",
                "proposed_value": new_s2,
            },
            {
                "param": "max_daily_loss_rs",
                "field_key": "max_daily_loss_rs",
                "current": f"₹{prof.max_daily_loss_rs:,.0f}",
                "proposed": f"₹{new_cap:,.0f} (tighten daily stop)",
                "proposed_value": new_cap,
            },
        ]
        rule_summary = (
            f"Tighten profit-lock triggers and daily loss cap on {lane_name} "
            f"(Stage 1 → {new_s1:.2f}R, Stage 2 → {new_s2:.2f}R, Daily Loss Cap → "
            f"₹{new_cap:,.0f}) or pause lane on Live Desk."
        )
    else:
        lane_changes = [
            {
                "param": "Next Step",
                "current": "Active Paper Lane",
                "proposed": "Tighten Classic 3-Rung arms or reduce Daily Loss Cap",
            },
        ]
        rule_summary = (
            f"Tighten exit arms or reduce Daily Loss Cap on {lane_name} (or pause "
            "entries on Live Desk)."
        )
    return {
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
        "detail": (
            f"Across {n} trades, Expectancy is {exp_r:+.2f}R. Apply the rule below "
            f"directly inside the {lane_name} lane box in Settings, or pause this lane "
            "on Live Desk."
        ),
        "changes": lane_changes,
        "can_edit": True,
        "cta_label": "Open Lane Settings",
        "cta_tab": "settings",
        "workbench_section": "profiles",
    }


def _build_marginal_lane_card(
    lane_key: str,
    lane_name: str,
    profile_key: str,
    prof: Optional[cfg.AssetProfile],
    n: int,
    pf: float,
    fee_drag: float,
    net: float,
) -> Dict[str, Any]:
    marg_changes: List[Dict[str, Any]] = []
    use_unified = bool(getattr(prof, "use_unified_exit", False)) if prof else False
    marg_fields = (
        ["unified_stage1_trigger_r", "unified_stage2_start_r"]
        if use_unified
        else ["rung1_arm_r", "rung2_arm_r"]
    )
    if prof and not use_unified:
        new_r1 = max(0.50, round(prof.rung1_arm_r - 0.10, 2))
        new_r2 = max(0.90, round(prof.rung2_arm_r - 0.10, 2))
        marg_changes = [
            {
                "param": "rung1_arm_r",
                "field_key": "rung1_arm_r",
                "current": f"{prof.rung1_arm_r:.2f}R",
                "proposed": f"{new_r1:.2f}R",
                "proposed_value": new_r1,
            },
            {
                "param": "rung2_arm_r",
                "field_key": "rung2_arm_r",
                "current": f"{prof.rung2_arm_r:.2f}R",
                "proposed": f"{new_r2:.2f}R",
                "proposed_value": new_r2,
            },
        ]
        marg_rule = (
            f"Tighten Rung 1 ({prof.rung1_arm_r:.2f}R → {new_r1:.2f}R) and Rung 2 "
            f"({prof.rung2_arm_r:.2f}R → {new_r2:.2f}R) on {lane_name} to lift PF "
            "above 1.35."
        )
    elif prof:
        new_s1 = max(0.50, round(prof.unified_stage1_trigger_r - 0.10, 2))
        new_s2 = max(0.90, round(prof.unified_stage2_start_r - 0.10, 2))
        marg_changes = [
            {
                "param": "unified_stage1_trigger_r",
                "field_key": "unified_stage1_trigger_r",
                "current": f"{prof.unified_stage1_trigger_r:.2f}R",
                "proposed": f"{new_s1:.2f}R",
                "proposed_value": new_s1,
            },
            {
                "param": "unified_stage2_start_r",
                "field_key": "unified_stage2_start_r",
                "current": f"{prof.unified_stage2_start_r:.2f}R",
                "proposed": f"{new_s2:.2f}R",
                "proposed_value": new_s2,
            },
        ]
        marg_rule = (
            f"Tighten Stage 1 ({prof.unified_stage1_trigger_r:.2f}R → {new_s1:.2f}R) "
            f"and Stage 2 ({prof.unified_stage2_start_r:.2f}R → {new_s2:.2f}R) on "
            f"{lane_name} to lift PF above 1.35."
        )
    else:
        marg_rule = (
            f"Tighten profit-lock triggers on {lane_name} to lift PF above 1.35 and "
            "cut fee drag below 15%."
        )
    return {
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
        "headline": (
            f"{lane_name}: Positive but below target (PF {pf:.2f}, Fee Drag "
            f"{fee_drag:.1f}%)"
        ),
        "detail": (
            f"Needs PF >= 1.35 and Fee Drag <= 15% over {n} trades. Lock gains "
            f"slightly earlier in the {lane_name} lane box."
        ),
        "changes": marg_changes,
        "can_edit": True,
        "cta_label": "Open Lane Settings",
        "cta_tab": "settings",
        "workbench_section": "profiles",
    }


def _build_lane_health_cards(
    by_lane: Dict[str, Dict[str, Any]], best_exit_meta: Optional[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    cards: List[Dict[str, Any]] = []
    for lane_key, stats in by_lane.items():
        lane_name = _LANE_DISPLAY.get(lane_key, lane_key)
        profile_key = _LANE_TO_PROFILE.get(lane_key, "")
        prof = cfg.PROFILES.get(profile_key)
        n = int(stats.get("trades", 0))
        pf = float(stats.get("profit_factor", 0.0))
        exp_r = float(stats.get("expectancy_r", 0.0))
        fee_drag = float(stats.get("fee_drag_pct", 0.0))
        net = float(stats.get("net_pnl_inr", 0.0))
        is_anomaly = (n >= 5 and net <= -5000.0) or (
            n >= 5 and pf < 0.50 and net <= -2500.0
        )
        if is_anomaly and n < 20:
            cards.append(
                {
                    "priority": 1,
                    "action": "ANOMALY",
                    "scope": "Lane Alert",
                    "subject": lane_name,
                    "lane": lane_key,
                    "target_profile": profile_key,
                    "target_filter": "",
                    "target_fields": [],
                    "rule_summary": (
                        f"Keep collecting to 20 trades or pause {lane_name} entries on "
                        "Live Desk if losses persist."
                    ),
                    "confidence": f"Early Warning ({n}/20 trades)",
                    "sample_n": n,
                    "est_impact_inr": round(net, 2),
                    "headline": (
                        f"{lane_name} is down ₹{abs(net):,.0f} (PF {pf:.2f} over {n} "
                        "trades)"
                    ),
                    "detail": (
                        "Drawdown is elevated for an early sample. Do not tweak entry "
                        "logic yet — either keep collecting to 20 trades or pause "
                        f"{lane_name} entries on Live Desk if losses persist."
                    ),
                    "changes": [
                        {
                            "param": "Recommended Action",
                            "current": "Collecting baseline",
                            "proposed": (
                                f"Monitor closely or Pause {lane_name} "
                                "on Live Desk"
                            ),
                        },
                    ],
                    "can_edit": False,
                    "cta_label": "Go to Live Desk",
                    "cta_tab": "live",
                    "workbench_section": "profiles",
                }
            )
        elif n < 20:
            rem = 20 - n
            cards.append(
                {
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
                    "headline": (
                        f"{lane_name}: Wait for {rem} more "
                        f"trade{'s' if rem != 1 else ''} before changing settings"
                    ),
                    "detail": (
                        f"Current Net P&L ₹{net:+,.0f}, Profit Factor {pf:.2f}, "
                        f"Expectancy {exp_r:+.2f}R. No parameter edits until 20 closed "
                        "trades."
                    ),
                    "changes": [],
                    "can_edit": False,
                    "cta_label": "Inspect Evidence",
                    "cta_tab": "analytics",
                    "workbench_section": "profiles",
                }
            )
        elif pf >= 1.35 and exp_r >= 0.15 and fee_drag <= 15.0:
            cards.append(
                {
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
                    "detail": (
                        f"Net ₹{net:+,.0f}, PF {pf:.2f}, Expectancy {exp_r:+.2f}R, Fee "
                        f"Drag {fee_drag:.1f}% across {n} trades. Keep current "
                        "settings as is."
                    ),
                    "changes": [],
                    "can_edit": False,
                    "cta_label": "Inspect Evidence",
                    "cta_tab": "analytics",
                    "workbench_section": "profiles",
                }
            )
        elif pf < 1.0 or exp_r < 0.0:
            cards.append(
                _build_underperforming_lane_card(
                    lane_key,
                    lane_name,
                    profile_key,
                    prof,
                    n,
                    pf,
                    exp_r,
                    net,
                    best_exit_meta,
                )
            )
        else:
            cards.append(
                _build_marginal_lane_card(
                    lane_key, lane_name, profile_key, prof, n, pf, fee_drag, net
                )
            )
    return cards


def _build_legacy_ghost_cards(
    shadow_ghosts: Dict[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    cards: List[Dict[str, Any]] = []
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
        if cur_mode == "LIVE" and net > 0 and avg_r >= 0.15:
            cards.append(
                build_filter_advisor_card(
                    priority=2,
                    action="CHANGE",
                    subject=human_f,
                    fname=fname,
                    tag=tag,
                    rule_summary= (
                        f"Switch FILTER_ACTION[{fname}] ({human_f}) from LIVE to "
                        "SHADOW so entries pass while impact continues to be logged."
                    ),
                    confidence=f"{_confidence_tier(n)} ({n} blocked)",
                    sample_n=n,
                    est_impact_inr=round(net, 2),
                    headline=(
                        f"Switch {human_f} from LIVE to SHADOW "
                        f"(+₹{net:,.0f} missed)"
                    ),
                    detail= (
                        f"Blocked setups would have averaged {avg_r:+.2f}R across {n} "
                        "trades. Moving to SHADOW lets entries pass while continuing "
                        "to track impact."
                    ),
                    changes=[
                        {
                            "param": f"FILTER_ACTION[{fname}]",
                            "field_key": fname,
                            "current": "LIVE (Blocking)",
                            "proposed": "SHADOW (Log only)",
                            "proposed_value": "SHADOW",
                        }
                    ],
                    cta_label="Edit Filter Mode",
                )
            )
        elif cur_mode == "LIVE" and net < 0:
            cards.append(
                build_filter_advisor_card(
                    priority=4,
                    action="KEEP",
                    subject=human_f,
                    fname=fname,
                    tag=tag,
                    rule_summary=(
                        f"Keep FILTER_ACTION[{fname}] ({human_f}) in LIVE mode."
                    ),
                    confidence=f"{_confidence_tier(n)} ({n} blocked)",
                    sample_n=n,
                    est_impact_inr=round(abs(net), 2),
                    impact_label="Saved",
                    headline=(
                        f"Keep {human_f} active — prevented "
                        f"₹{abs(net):,.0f} in losses"
                    ),
                    detail= (
                        f"Blocked {n} losing setups averaging {avg_r:+.2f}R. No change "
                        "needed."
                    ),
                    changes=[
                        {
                            "param": f"FILTER_ACTION[{fname}]",
                            "field_key": fname,
                            "current": "LIVE (Blocking)",
                            "proposed": "LIVE (Keep)",
                            "proposed_value": "LIVE",
                        }
                    ],
                    cta_label="Open Filter Settings",
                )
            )
        elif cur_mode == "SHADOW" and net < 0 and avg_r <= -0.10:
            cards.append(
                build_filter_advisor_card(
                    priority=2,
                    action="CHANGE",
                    subject=human_f,
                    fname=fname,
                    tag=tag,
                    rule_summary= (
                        f"Promote FILTER_ACTION[{fname}] ({human_f}) from SHADOW to "
                        "LIVE to block losing setups."
                    ),
                    confidence=f"{_confidence_tier(n)} ({n} flagged)",
                    sample_n=n,
                    est_impact_inr=round(abs(net), 2),
                    impact_label="Saved",
                    headline= (
                        f"Promote {human_f} from SHADOW to LIVE (would save "
                        f"₹{abs(net):,.0f})"
                    ),
                    detail= (
                        "Currently observing only. Flagged setups averaged "
                        f"{avg_r:+.2f}R across {n} trades — promoting to LIVE would "
                        "prevent these losses."
                    ),
                    changes=[
                        {
                            "param": f"FILTER_ACTION[{fname}]",
                            "field_key": fname,
                            "current": "SHADOW (Log only)",
                            "proposed": "LIVE (Blocking)",
                            "proposed_value": "LIVE",
                        }
                    ],
                    cta_label="Edit Filter Mode",
                )
            )
        elif cur_mode == "SHADOW" and net > 0:
            cards.append(
                build_filter_advisor_card(
                    priority=4,
                    action="KEEP",
                    subject=human_f,
                    fname=fname,
                    tag=tag,
                    rule_summary=(
                        f"Keep FILTER_ACTION[{fname}] ({human_f}) "
                        "in SHADOW mode."
                    ),
                    confidence=f"{_confidence_tier(n)} ({n} flagged)",
                    sample_n=n,
                    est_impact_inr=round(net, 2),
                    headline=(
                        f"Keep {human_f} in SHADOW — flagged setups "
                        f"made +₹{net:,.0f}"
                    ),
                    detail= (
                        f"Across {n} flagged setups averaging {avg_r:+.2f}R, blocking "
                        "these would hurt performance. Leave in SHADOW."
                    ),
                    changes=[
                        {
                            "param": f"FILTER_ACTION[{fname}]",
                            "field_key": fname,
                            "current": "SHADOW (Log only)",
                            "proposed": "SHADOW (Keep)",
                            "proposed_value": "SHADOW",
                        }
                    ],
                    cta_label="Open Filter Settings",
                )
            )
    return cards


def compute_decision_advisor(
    perf: Dict[str, Any],
    _shadow_strategies: Dict[str, Dict[str, Any]],
    shadow_ghosts: Dict[str, Dict[str, Any]],
    shadow_variants: Dict[str, Dict[str, Any]],
    *,
    filter_governance: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Generates concrete, non-contradictory Action Plan cards with exact Current ->
    Proposed values.
    """
    overall = perf.get("overall") or {}
    best_exit_meta, best_delta, best_cnt = _find_best_exit_variant(shadow_variants)
    cards = _build_lane_health_cards(perf.get("by_lane") or {}, best_exit_meta)

    if best_exit_meta:
        meta = best_exit_meta
        is_confirmed = best_cnt >= 20
        rem = max(0, 20 - best_cnt)
        cards.append(
            {
                "priority": 2,
                "action": "CHANGE",
                "scope": "Exit Rule",
                "subject": meta["label"],
                "lane": "",
                "target_profile": "",
                "target_filter": "",
                "target_fields": list(meta.get("target_fields") or []),
                "rule_summary": (
                    f"Apply {meta['label']} across lane profiles: "
                    f"{meta['summary']}"
                ),
                "confidence": f"Confirmed ({best_cnt} trades)"
                if is_confirmed
                else f"Early Signal ({best_cnt}/20 trades)",
                "sample_n": best_cnt,
                "est_impact_inr": round(best_delta, 2),
                "headline": (
                    f"{meta['label']} beats current exit by +₹{best_delta:,.0f} "
                    f"({best_cnt} replays)"
                ),
                "detail": (
                    f"{meta['summary']} Sample is confirmed — apply the exact values "
                    "below in Settings."
                    if is_confirmed
                    else (
                        f"{meta['summary']} Strong early signal; wait {rem} more "
                        f"trade{'s' if rem != 1 else ''} to confirm before applying "
                        "these exact values:"
                    )
                ),
                "changes": meta["changes"],
                "can_edit": True,
                "cta_label": "Edit Exit Parameters",
                "cta_tab": "settings",
                "workbench_section": "profiles",
            }
        )

    if filter_governance is not None:
        cards.extend(list(filter_governance.get("cards") or []))
    else:
        cards.extend(_build_legacy_ghost_cards(shadow_ghosts))

    if not cards:
        cards.append(
            {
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
                "detail": (
                    "Primary entry strategies are frozen for clean measurement. "
                    "Concrete change cards and anomaly alerts appear automatically as "
                    "trades close."
                ),
                "changes": [],
                "can_edit": False,
                "cta_label": "",
                "cta_tab": "",
                "workbench_section": "profiles",
            }
        )

    _tier_order = {"ANOMALY": 1, "CHANGE": 2, "READY": 3, "KEEP": 4, "WAIT": 5}
    cards.sort(
        key=lambda c: (
            _tier_order.get(
                str(c.get("action", "")).upper(), int(c.get("priority", 5))
            ),
            -abs(float(c.get("est_impact_inr", 0.0) or 0.0)),
            -int(c.get("sample_n", 0) or 0),
        )
    )
    return cards


def _load_jsonl_safe(path: Path) -> List[Dict[str, Any]]:
    if not path.is_file():
        return []
    out: List[Dict[str, Any]] = []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
            if isinstance(rec, dict):
                out.append(rec)
        except Exception:
            continue
    return out


def _fmt_inr_signed(val: float) -> str:
    v = float(val)
    sign = "+" if v > 0 else ("-" if v < 0 else "")
    return f"{sign}₹{abs(v):,.0f}"


def _fmt_r_signed(val: float) -> str:
    v = float(val)
    return f"{v:+.2f}R"


def generate_daily_quant_brief(
    reports_dir: Optional[Path] = None,
    target_day: Optional[str] = None,
    *,
    now: Optional[datetime] = None,
) -> Path:
    """Auto-generates a pure-Python nightly Quant Brief Markdown report at
    reports/quant_briefs/<YYYY-MM-DD>.md from closed trades, decisions, shadow
    replays, filter ghosts, and daemon alerts.
    """
    rdir = Path(reports_dir or cfg.REPORTS_DIR)
    dt = now or datetime.now()
    day = str(target_day or dt.date().isoformat())[:10]
    briefs_dir = rdir / "quant_briefs"
    briefs_dir.mkdir(parents=True, exist_ok=True)
    out_path = briefs_dir / f"{day}.md"

    all_trades = load_closed_trades(rdir)
    day_trades = [
        t
        for t in all_trades
        if str(t.get("exit_ts") or t.get("entry_ts") or "")[:10] == day
    ]
    cum_trades = [
        t
        for t in all_trades
        if str(t.get("exit_ts") or t.get("entry_ts") or "")[:10] <= day
    ]
    day_perf = get_performance_summary(trades=day_trades)
    cum_perf = get_performance_summary(trades=cum_trades)
    ov = day_perf["overall"]
    cum_ov = cum_perf["overall"]
    n_day = int(ov["trades"])
    day_net_r = sum(float(t.get("net_r", 0.0) or 0.0) for t in day_trades)
    cum_net_r = sum(float(t.get("net_r", 0.0) or 0.0) for t in cum_trades)

    decisions = _load_jsonl_safe(rdir / f"decisions_{day}.jsonl")
    alerts = [
        a
        for a in _load_jsonl_safe(rdir / "daemon_alerts.jsonl")
        if str(a.get("ts") or "")[:10] == day
    ]
    err_alerts = sum(
        1 for a in alerts if str(a.get("level", "")).upper() in ("ERROR", "CRITICAL")
    )
    warn_alerts = sum(
        1 for a in alerts if str(a.get("level", "")).upper() == "WARNING"
    )
    ops_status = "CLEAN" if err_alerts == 0 else f"ATTN ({err_alerts} errors)"

    freeze_until = str(getattr(cfg, "CODE_FREEZE_UNTIL", "") or "N/A")
    ver = str(getattr(cfg, "STRATEGY_VERSION", "v4.2"))
    ckpt = str(getattr(cfg, "STRATEGY_CHECKPOINT", ""))

    lines: List[str] = [f"# Nightly Quant Brief — {day}", ""]
    if n_day == 0:
        lines.append(
            f"> **Verdict:** **₹0 Net** on 0 closed trades (quiet / standby session). "
            f"**Ops Health:** `{ops_status}` ({err_alerts} errors, {warn_alerts} warnings). "
            f"**Governance:** `{ver}` · FREEZE active through **{freeze_until}** "
            f"({int(cum_ov['trades'])} cumulative trades · "
            f"{_fmt_inr_signed(cum_ov['net_pnl_inr'])} net)."
        )
    else:
        lines.append(
            f"> **Verdict:** **{_fmt_inr_signed(ov['net_pnl_inr'])} Net** "
            f"({_fmt_r_signed(day_net_r)} · {ov['win_rate_pct']:.1f}% WR · "
            f"PF {ov['profit_factor']:.2f}) on {n_day} trades after "
            f"**₹{float(ov['charges_inr']):,.0f}** ({ov['fee_drag_pct']:.1f}% fee drag) "
            f"in statutory charges. **Ops Health:** `{ops_status}`. "
            f"**Governance:** `{ver}` · FREEZE active through **{freeze_until}** "
            f"({int(cum_ov['trades'])} cumulative trades · "
            f"{_fmt_inr_signed(cum_ov['net_pnl_inr'])} net)."
        )

    lines.extend(["", "## Desk Posture & Governance", ""])
    lines.append(
        f"- **Active Configuration:** `{ver}` (`{ckpt}`), hard-locked `PAPER` mode, "
        f"code freeze through **{freeze_until}**."
    )
    lines.append(
        f"- **Cumulative Ledger (through {day}):** **{int(cum_ov['trades'])} trades** · "
        f"**{_fmt_inr_signed(cum_ov['net_pnl_inr'])}** ({_fmt_r_signed(cum_net_r)} · "
        f"{cum_ov['win_rate_pct']:.1f}% WR · PF {cum_ov['profit_factor']:.2f} · "
        f"Fee Drag {cum_ov['fee_drag_pct']:.1f}%)."
    )
    if n_day > 0:
        eq_pts = compute_equity_and_drawdown(day_trades)
        peak_net = max((float(p["net_cum"]) for p in eq_pts), default=0.0)
        lines.append(
            f"- **Session Risk & Capture:** Peak intraday net "
            f"**{_fmt_inr_signed(peak_net)}**, max drawdown "
            f"**₹{float(ov['max_dd_inr']):,.0f}** "
            f"({ov['max_dd_pct_of_cap']:.1f}% of daily cap), avg MFE capture "
            f"**{ov['avg_capture_pct']:.1f}%**, total net giveback "
            f"**₹{float(ov['total_giveback_inr']):,.0f}**."
        )

    if decisions:
        queued = sum(1 for d in decisions if d.get("status") == "SIGNAL_QUEUED")
        pb_to = sum(
            1
            for d in decisions
            if str(d.get("reason_code", "")).startswith("PULLBACK_")
        )
        drift_blk = sum(
            1 for d in decisions if d.get("reason_code") == "LOW_PRE_ENTRY_DRIFT"
        )
        fill_rate = (
            f" · Pullback fill rate {(n_day / queued) * 100.0:.1f}%"
            if queued > 0 and pb_to > 0
            else ""
        )
        lines.append(
            f"- **Decision Funnel:** **{len(decisions)}** bar evaluations → "
            f"**{queued}** queued signals → **{n_day}** closed trades"
            f" (pullback cancels: {pb_to}, low-drift blocks: {drift_blk}{fill_rate})."
        )

    if n_day > 0:
        lines.extend(["", "## Setup & Lane Attribution", ""])
        by_sl: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
        for t in day_trades:
            setup = str(t.get("setup_reason") or "UNKNOWN")
            lane = _LANE_DISPLAY.get(str(t.get("lane") or ""), str(t.get("lane") or ""))
            by_sl[(setup, lane)].append(t)
        lines.extend(
            [
                "| Setup × Lane | Trades | Win Rate | Net P&L | Net R | Avg MFE |",
                "| :--- | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        sl_rows = []
        for (setup, lane), rows in by_sl.items():
            k = _compute_group_kpis(rows)
            nr_sum = sum(float(r.get("net_r", 0.0) or 0.0) for r in rows)
            avg_mfe = sum(float(r.get("mfe_r", 0.0) or 0.0) for r in rows) / len(rows)
            sl_rows.append((float(k["net_pnl_inr"]), setup, lane, k, nr_sum, avg_mfe))
        for _net, setup, lane, k, nr_sum, avg_mfe in sorted(sl_rows, reverse=True):
            lines.append(
                f"| `{setup}` · {lane} | {int(k['trades'])} | "
                f"{k['win_rate_pct']:.1f}% | **{_fmt_inr_signed(k['net_pnl_inr'])}** | "
                f"{_fmt_r_signed(nr_sum)} | {avg_mfe:.2f}R |"
            )

        lines.append("")
        for lane_key, lstats in day_perf["by_lane"].items():
            lname = _LANE_DISPLAY.get(lane_key, lane_key)
            l_net_r = sum(
                float(t.get("net_r", 0.0) or 0.0)
                for t in day_trades
                if str(t.get("lane")) == lane_key
            )
            lines.append(
                f"- **{lname} (`n={int(lstats['trades'])}`):** "
                f"**{_fmt_inr_signed(lstats['net_pnl_inr'])}** "
                f"({_fmt_r_signed(l_net_r)} · {lstats['win_rate_pct']:.1f}% WR · "
                f"PF {lstats['profit_factor']:.2f} · capture "
                f"{lstats['avg_capture_pct']:.1f}%)."
            )

        lines.extend(["", "## Exit Architecture & Shadow Variants", ""])
        by_exit: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for t in day_trades:
            by_exit[str(t.get("exit_reason") or "UNKNOWN")].append(t)
        for ex_rsn, rows in sorted(
            by_exit.items(),
            key=lambda kv: (-len(kv[1]), kv[0]),
        ):
            k = _compute_group_kpis(rows)
            nr_sum = sum(float(r.get("net_r", 0.0) or 0.0) for r in rows)
            lines.append(
                f"- **`{ex_rsn}` (`n={int(k['trades'])}`):** "
                f"{_fmt_inr_signed(k['net_pnl_inr'])} ({_fmt_r_signed(nr_sum)} · "
                f"{k['win_rate_pct']:.1f}% WR)."
            )

        sh_trades = [
            r
            for r in _load_jsonl_safe(rdir / "shadow_trades.jsonl")
            if str(r.get("exit_time") or r.get("entry_time") or "")[:10] == day
        ]
        if sh_trades:
            var_totals: Dict[str, float] = defaultdict(float)
            var_cnt: Dict[str, int] = defaultdict(int)
            for st in sh_trades:
                variants = st.get("variants") or {}
                if isinstance(variants, dict):
                    for vid, vrec in variants.items():
                        if isinstance(vrec, dict):
                            var_totals[vid] += float(vrec.get("net_pnl_inr", 0.0) or 0.0)
                            var_cnt[vid] += 1
            if "V0_BASELINE" in var_totals and len(var_totals) > 1:
                base_net = var_totals["V0_BASELINE"]
                lines.extend(
                    [
                        "",
                        "| Shadow Exit Variant | Replays | Net P&L | Delta vs. `V0` |",
                        "| :--- | ---: | ---: | ---: |",
                    ]
                )
                for vid in sorted(var_totals.keys()):
                    delta = var_totals[vid] - base_net
                    label = _VARIANT_LABELS.get(vid, vid)
                    lines.append(
                        f"| `{vid}` ({label}) | {var_cnt[vid]} | "
                        f"{_fmt_inr_signed(var_totals[vid])} | "
                        f"{_fmt_inr_signed(delta)} |"
                    )

        def _collect_telem(key: str) -> List[float]:
            vals: List[float] = []
            for t in day_trades:
                et = t.get("entry_telemetry") or {}
                if isinstance(et, dict) and et.get(key) is not None:
                    try:
                        vals.append(float(et[key]))
                    except Exception:
                        pass
            return vals

        d1 = _collect_telem("opt_drift_1m_pct")
        d3 = _collect_telem("opt_drift_3m_pct")
        d5 = _collect_telem("opt_drift_5m_pct")
        t_mfe = _collect_telem("time_to_mfe_sec")
        t_hold = _collect_telem("hold_duration_sec")
        pb_sav = _collect_telem("pullback_savings_r")
        sprd = _collect_telem("entry_spread_pct")
        iv_chg = _collect_telem("iv_change_in_trade_pct")
        if any((d1, d3, d5, t_mfe, pb_sav, sprd, iv_chg)):
            lines.extend(["", "## Entry Timing & Telemetry", ""])
            if d1 or d3 or d5:
                parts = []
                if d1:
                    parts.append(f"1m: **{sum(d1) / len(d1):+.2f}%** (`n={len(d1)}`)")
                if d3:
                    parts.append(f"3m: **{sum(d3) / len(d3):+.2f}%** (`n={len(d3)}`)")
                if d5:
                    parts.append(f"5m: **{sum(d5) / len(d5):+.2f}%** (`n={len(d5)}`)")
                lines.append(f"- **Pre-Entry Option Drift (avg):** {' · '.join(parts)}.")
            if t_mfe or t_hold:
                mfe_str = (
                    f"avg time-to-MFE **{sum(t_mfe) / len(t_mfe) / 60.0:.1f}m**"
                    if t_mfe
                    else ""
                )
                hold_str = (
                    f"avg hold **{sum(t_hold) / len(t_hold) / 60.0:.1f}m**"
                    if t_hold
                    else ""
                )
                joined = " · ".join(p for p in (mfe_str, hold_str) if p)
                lines.append(f"- **Trade Velocity:** {joined}.")
            if pb_sav or sprd or iv_chg:
                ex_parts = []
                if pb_sav:
                    ex_parts.append(
                        f"pullback savings **{sum(pb_sav) / len(pb_sav):+.2f}R** "
                        f"(`n={len(pb_sav)}`)"
                    )
                if sprd:
                    ex_parts.append(f"avg entry spread **{sum(sprd) / len(sprd):.2f}%**")
                if iv_chg:
                    ex_parts.append(
                        f"in-trade IV shift **{sum(iv_chg) / len(iv_chg):+.2f}%**"
                    )
                lines.append(f"- **Execution & IV Context:** {' · '.join(ex_parts)}.")

    ghosts = [
        g
        for g in _load_jsonl_safe(rdir / "shadow_ghosts.jsonl")
        if str(g.get("exit_ts") or g.get("entry_ts") or "")[:10] == day
    ]
    tagged_by_name: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for t in day_trades:
        for tag in t.get("shadow_tags") or []:
            tagged_by_name[str(tag)].append(t)
    if ghosts or tagged_by_name:
        lines.extend(["", "## Filter Ghosts & Shadow Tag Diagnostics", ""])
        if ghosts:
            by_tag: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
            for g in ghosts:
                by_tag[str(g.get("tag") or "UNKNOWN")].append(g)
            saved = []
            choked = []
            for tag, rows in by_tag.items():
                net = sum(float(r.get("net_pnl_inr", 0.0) or 0.0) for r in rows)
                nr = sum(float(r.get("net_r", 0.0) or 0.0) for r in rows)
                if net < 0:
                    saved.append((net, tag, len(rows), nr))
                elif net > 0:
                    choked.append((net, tag, len(rows), nr))
            if saved:
                top_s = ", ".join(
                    f"`{t}` ({n} blocks, saved ₹{abs(v):,.0f} / {abs(nr):.2f}R)"
                    for v, t, n, nr in sorted(saved)[:4]
                )
                lines.append(f"- **Protective Blocks:** {top_s}.")
            if choked:
                top_c = ", ".join(
                    f"`{t}` ({n} blocks, missed +₹{v:,.0f} / +{nr:.2f}R)"
                    for v, t, n, nr in sorted(choked, reverse=True)[:4]
                )
                lines.append(f"- **Choked Winners (`WATCH`):** {top_c}.")
        for tag, rows in sorted(tagged_by_name.items()):
            k = _compute_group_kpis(rows)
            nr = sum(float(r.get("net_r", 0.0) or 0.0) for r in rows)
            lines.append(
                f"- **Shadow Tag `{tag}` (`n={int(k['trades'])}`):** "
                f"{_fmt_inr_signed(k['net_pnl_inr'])} ({_fmt_r_signed(nr)} · "
                f"{k['win_rate_pct']:.1f}% WR)."
            )

    lines.extend(["", "## Operational Health", ""])
    lines.append(
        f"- **Alerts Logged ({day}):** {err_alerts} `ERROR`/`CRITICAL`, "
        f"{warn_alerts} `WARNING` (status: `{ops_status}`)."
    )
    lines.append(
        f"- *Auto-generated by Paper Desk Analytics at "
        f"{dt.strftime('%Y-%m-%d %H:%M:%S')}.*"
    )
    body = "\n".join(lines) + "\n"
    tmp_path = out_path.with_suffix(".md.tmp")
    tmp_path.write_text(body, encoding="utf-8")
    tmp_path.replace(out_path)
    return out_path


def ensure_latest_quant_brief(
    reports_dir: Optional[Path] = None,
    *,
    today_iso: Optional[str] = None,
    now: Optional[datetime] = None,
    max_backfill_days: int = 5,
) -> Optional[Path]:
    """Ensures recent completed trading days in trades.jsonl (and today if EOD
    daily_summary already exists) have a Markdown Quant Brief on disk. Returns
    the newest newly generated brief path, or None if already up to date.
    """
    rdir = Path(reports_dir or cfg.REPORTS_DIR)
    dt = now or datetime.now()
    today = str(today_iso or dt.date().isoformat())[:10]
    briefs_dir = rdir / "quant_briefs"

    all_trades = load_closed_trades(rdir)
    completed_days = sorted(
        {
            str(t.get("exit_ts") or t.get("entry_ts") or "")[:10]
            for t in all_trades
            if len(str(t.get("exit_ts") or t.get("entry_ts") or "")[:10]) == 10
            and str(t.get("exit_ts") or t.get("entry_ts") or "")[:10] < today
        },
        reverse=True,
    )[: max(1, int(max_backfill_days))]

    if (rdir / f"daily_summary_{today}.json").is_file():
        completed_days.insert(0, today)

    latest_written: Optional[Path] = None
    for day in reversed(completed_days):
        target = briefs_dir / f"{day}.md"
        if not target.is_file():
            latest_written = generate_daily_quant_brief(rdir, day, now=dt)
    return latest_written
