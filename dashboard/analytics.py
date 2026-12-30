"""
dashboard/analytics.py — Single-pass pure-stdlib trade ledger KPI calculator,
Version A/B Comparator, Breakdown Matrices, Gate Funnel, and Decision Advisor.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
import logging
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core import clock
from core import config as cfg
from core.io_utils import atomic_write_text, read_jsonl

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
) -> Dict[str, Optional[float]]:
    """Canonical SSOT giveback and capture-% on a consistent NET basis (no mixed
    NET-R / GROSS-INR drift).
    """
    if mfe_r <= 0.05:
        return {
            "giveback_net_r": 0.0,
            "giveback_net_inr": 0.0,
            "capture_pct": None,
        }
    gb_r = max(0.0, float(mfe_r) - float(net_r))
    gb_inr = (
        max(0.0, float(mfe_r) * float(one_r_inr) - float(net_pnl_inr))
        if one_r_inr > 0.0
        else 0.0
    )
    cap_pct = round(max(0.0, min(100.0, (float(net_r) / float(mfe_r)) * 100.0)), 1)
    return {
        "giveback_net_r": round(gb_r, 3),
        "giveback_net_inr": round(gb_inr, 2),
        "capture_pct": cap_pct,
    }


def compute_max_dd_pcts(
    max_dd_inr: float,
    daily_loss_cap_rs: Optional[float] = None,
    equity_rs: Optional[float] = None,
) -> Dict[str, float]:
    """Computes drawdown percentage against account equity (paper data-collection mode has no daily loss cap)."""
    eq = float(cfg.ACCOUNT_CAPITAL_RS) if equity_rs is None else float(equity_rs)
    cap = eq if daily_loss_cap_rs is None else float(daily_loss_cap_rs)
    dd = max(0.0, float(max_dd_inr))
    return {
        "max_dd_pct_of_cap": round((dd / max(1.0, cap)) * 100.0, 2),
        "max_dd_pct_of_equity": round((dd / max(1.0, eq)) * 100.0, 2),
    }


def load_closed_trades(reports_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    rdir = reports_dir or cfg.REPORTS_DIR
    fp = rdir / "trades.jsonl"
    return read_jsonl(
        fp,
        on_error=lambda p, exc: log.warning(
            "Skipping malformed trade record in %s: %s", p, exc
        ),
    )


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


def compute_core_trade_metrics(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Shared chronological trade ledger accumulator for analytics & dashboard slices."""
    ordered_rows = sorted(
        rows, key=lambda r: str(r.get("exit_ts") or r.get("entry_ts") or "")
    )
    wins = 0
    losses = 0
    gross_sum = 0.0
    charges_sum = 0.0
    net_sum = 0.0
    gross_win_inr = 0.0
    win_gross_pnl_inr = 0.0
    gross_loss_inr = 0.0
    net_r_sum = 0.0
    cum_inr = 0.0
    peak_inr = 0.0
    max_dd_inr = 0.0
    for r in ordered_rows:
        net = float(r.get("net_pnl_inr", 0.0) or 0.0)
        gross = float(r.get("gross_pnl_inr", 0.0) or 0.0)
        chg = float(r.get("charges_inr", 0.0) or 0.0)
        nr = float(r.get("net_r", 0.0) or 0.0)
        gross_sum += gross
        charges_sum += chg
        net_sum += net
        net_r_sum += nr
        if net > 0:
            wins += 1
            gross_win_inr += net
            win_gross_pnl_inr += gross if gross > 0 else (net + chg)
        elif net < 0:
            losses += 1
            gross_loss_inr += abs(net)
        cum_inr += net
        if cum_inr > peak_inr:
            peak_inr = cum_inr
        dd = peak_inr - cum_inr
        if dd > max_dd_inr:
            max_dd_inr = dd
    pf = (
        gross_win_inr / gross_loss_inr
        if gross_loss_inr > 0
        else (99.0 if gross_win_inr > 0 else 0.0)
    )
    return {
        "ordered_rows": ordered_rows,
        "wins": wins,
        "losses": losses,
        "gross_sum": gross_sum,
        "charges_sum": charges_sum,
        "net_sum": net_sum,
        "gross_win_inr": gross_win_inr,
        "win_gross_pnl_inr": win_gross_pnl_inr,
        "gross_loss_inr": gross_loss_inr,
        "net_r_sum": net_r_sum,
        "peak_inr": peak_inr,
        "max_dd_inr": max_dd_inr,
        "pf": pf,
        "fee_drag_pct": compute_fee_drag_pct(charges_sum, win_gross_pnl_inr),
    }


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

    core = compute_core_trade_metrics(rows)
    ordered_rows = core["ordered_rows"]
    wins = core["wins"]
    losses = core["losses"]
    gross_sum = core["gross_sum"]
    charges_sum = core["charges_sum"]
    net_sum = core["net_sum"]
    net_r_sum = core["net_r_sum"]
    max_dd = core["max_dd_inr"]

    win_r_sum = 0.0
    loss_r_sum = 0.0
    capture_vals: List[float] = []
    giveback_sum = 0.0
    daily_pnl: Dict[str, float] = defaultdict(float)

    for r in ordered_rows:
        net = float(r.get("net_pnl_inr", 0.0))
        nr = float(r.get("net_r", 0.0))
        mfe_r = float(r.get("mfe_r", 0.0))
        r_pts = float(r.get("initial_opt_risk_pts", 0.0))
        units = int(r.get("lots", 1)) * int(r.get("lot_size", 1))
        if net > 0:
            win_r_sum += nr
        elif net < 0:
            loss_r_sum += nr
        if mfe_r > 0.05:
            cap = max(0.0, min(100.0, (nr / mfe_r) * 100.0))
            capture_vals.append(cap)
            one_r_inr = r_pts * units if (r_pts > 0 and units > 0) else 0.0
            giveback_sum += float(
                compute_trade_giveback(mfe_r, nr, net, one_r_inr)["giveback_net_inr"]
                or 0.0
            )
        day_key = str(r.get("exit_ts", r.get("entry_ts", "")))[:10] or "unknown"
        daily_pnl[day_key] += net

    pf = round(core["pf"], 2)
    fee_drag = core["fee_drag_pct"]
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


_LANE_DISPLAY = {
    "MCX_CRUDE": "MCX Crude Oil",
    "MCX_NATGAS": "MCX NatGas Mini",
    "NSE_STOCKS": "NSE Stock Options",
}

FILTER_DISPLAY: Dict[str, str] = {
    "EVAPORATING_BID": "Thin Bid Book (5-Tick Flow)",
    "EXHAUSTION_EXTENDED": "Extended / Exhausted (5m Drift ≥0.50R)",
    "ER13_EXHAUSTED": "ER(13) Exhausted (≥0.40)",
    "ADX_EXHAUSTED": "Late-Cycle ADX Exhausted (≥25)",
    "OI_QUADRANT_HOSTILE": "Hostile OI Quadrant (MCX + NSE)",
    "NO_1M_IGNITION": "EMA Pullback Missing 1m Ignition",
    "OPT_OFI_HOSTILE": "Negative Option OFI (<0.0)",
    "CLIMAX_BODY_BAR": "Climax Bar Body (≥0.50)",
    "IV_SPIKE_PRE5M": "Pre-Entry IV Spike",
    "COUNTER_NIFTY_WEAK_RS": "Counter-NIFTY Weak RS",
    "SPRD_TIGHT_SHADOW": "Tight Spread (1.0%)",
    "MCX_BOOK_FLOW_DEAD_BAND": "MCX Balanced Book Band",
    "FEE_DRAG_HIGH": "High Fee Drag (>12% of 1R)",
    "MCX_OI_QUADRANT_HOSTILE": "Hostile OI Quadrant (Legacy MCX)",
}

_VARIANT_LABELS = {
    "V0_BASELINE": "Current Bridged R-Ladder (v4.9 Live)",
    "V1_CLASSIC_3RUNG": "Pure 3-Rung Control (No R0.3/Extras/Trail)",
    "V2_R_GEAR1_TRAIL": "Gear 1 Pure R-Trail (0.35R → 0.25R, R3 3.5R)",
    "V3_R_TIGHT_TRAIL": "Tight R-Trail 0.25R (R3 3.5R)",
    "V4_MID_BE_070": "Cost-Aware BE Shield (+0.70R → +0.20R)",
    "V7_INR_STEP_LADDER": "Pure INR Fixed-Step Ladder (0% ATR, Uncapped Trail)",
    "V8_R045_SHIELD": "R0.45 Loss Shield (+0.45R → -0.35R)",
    "V9_BRIDGE_115": "Mid Bridge Rung (+0.65R→0.25R, +1.15R→0.70R)",
    # Legacy labels retained strictly for historical shadow_trades.jsonl display
    "V7_STRUCTURAL_R": "Unclamped Structural R-Ladder [Legacy]",
    "V4_MID_BE_055": "BE Shield Only (+0.55R → +0.05R) [Legacy]",
    "V5_MID_LOCK_115": "Mid Lock Only (+1.15R → +0.60R) [Legacy]",
    "V6_MID_COMBO": "Bridged Combo (+0.55R & +1.15R) [Legacy]",
    "V2_INR_GEAR1_TRAIL": "Gear 1 Pure R-Trail [Legacy]",
    "V3_INR_GEAR2_STEP500": "Gear 2 ₹500 Step [Legacy]",
}


def safe_float(val: Any, default: float = 0.0) -> float:
    """Canonical finite-float parser shared across analytics and dashboard."""
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def num_sign(val: float, eps: float = 0.5) -> int:
    """Canonical tri-state sign helper shared across dashboard modules."""
    if val > eps:
        return 1
    if val < -eps:
        return -1
    return 0


def fmt_inr(val: float, signed: bool = False) -> str:
    """Canonical INR integer formatter shared across analytics and dashboard."""
    n = round(safe_float(val, 0.0))
    abs_s = f"{abs(n):,}"
    if n < 0:
        return f"-₹{abs_s}"
    return f"+₹{abs_s}" if (signed and n > 0) else f"₹{abs_s}"


def _fmt_inr_signed(val: float) -> str:
    return fmt_inr(val, signed=True)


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
    dt = now or clock.now_ist()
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

    decisions = read_jsonl(rdir / f"decisions_{day}.jsonl", dict_only=True, errors="replace")
    alerts = [
        a
        for a in read_jsonl(rdir / "daemon_alerts.jsonl", dict_only=True, errors="replace")
        if str(a.get("ts") or "")[:10] == day
    ]
    err_alerts = sum(
        1 for a in alerts if str(a.get("level", "")).upper() in ("ERROR", "CRITICAL")
    )
    warn_alerts = sum(
        1 for a in alerts if str(a.get("level", "")).upper() == "WARNING"
    )
    ops_status = "CLEAN" if err_alerts == 0 else f"ATTN ({err_alerts} errors)"

    ver = str(cfg.STRATEGY_VERSION)
    ckpt = str(getattr(cfg, "STRATEGY_CHECKPOINT", ""))

    lines: List[str] = [f"# Nightly Quant Brief — {day}", ""]
    if n_day == 0:
        lines.append(
            f"> **Verdict:** **₹0 Net** on 0 closed trades (quiet / standby session). "
            f"**Ops Health:** `{ops_status}` ({err_alerts} errors, {warn_alerts} warnings). "
            f"**Governance:** `{ver}` "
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
            f"**Governance:** `{ver}` "
            f"({int(cum_ov['trades'])} cumulative trades · "
            f"{_fmt_inr_signed(cum_ov['net_pnl_inr'])} net)."
        )

    lines.extend(["", "## Desk Posture & Governance", ""])
    lines.append(
        f"- **Active Configuration:** `{ver}` (`{ckpt}`), hard-locked `PAPER` mode."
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
            f"({ov['max_dd_pct_of_equity']:.1f}% of equity), avg MFE capture "
            f"**{ov['avg_capture_pct']:.1f}%**, total net giveback "
            f"**₹{float(ov['total_giveback_inr']):,.0f}**."
        )

    if decisions:
        queued = sum(1 for d in decisions if d.get("status") == "SIGNAL_QUEUED")
        lines.append(
            f"- **Decision Funnel:** **{len(decisions)}** bar evaluations → "
            f"**{queued}** queued signals → **{n_day}** closed trades."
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
            for r in read_jsonl(rdir / "shadow_trades.jsonl", dict_only=True, errors="replace")
            if str(r.get("exit_time") or r.get("entry_time") or "")[:10] == day
        ]
        if sh_trades:
            _invalid_reasons = (
                "MARK_AT_BASE_EXIT",
                "NO_TICK_TRAIL",
                "TRACKING_POST_EXIT",
                None,
            )
            var_totals: Dict[str, float] = defaultdict(float)
            var_paired_base: Dict[str, float] = defaultdict(float)
            var_cnt: Dict[str, int] = defaultdict(int)
            for st in sh_trades:
                variants = st.get("variants") or {}
                if not isinstance(variants, dict):
                    continue
                base_v = variants.get("V0_BASELINE") or {}
                base_valid = (
                    isinstance(base_v, dict)
                    and base_v.get("exit_reason") not in _invalid_reasons
                    and base_v.get("exit_mark_source") != "STALE_LAST_KNOWN"
                )
                base_net = (
                    float(base_v.get("net_pnl_inr", 0.0) or 0.0) if base_valid else 0.0
                )
                for vid, vrec in variants.items():
                    if not isinstance(vrec, dict):
                        continue
                    if (
                        vrec.get("exit_reason") in _invalid_reasons
                        or vrec.get("exit_mark_source") == "STALE_LAST_KNOWN"
                    ):
                        continue
                    if vid != "V0_BASELINE" and not base_valid:
                        continue
                    var_totals[vid] += float(vrec.get("net_pnl_inr", 0.0) or 0.0)
                    var_paired_base[vid] += base_net
                    var_cnt[vid] += 1
            if "V0_BASELINE" in var_totals and len(var_totals) > 1:
                lines.extend(
                    [
                        "",
                        "| Shadow Exit Variant | Replays | Net P&L | Paired Delta |",
                        "| :--- | ---: | ---: | ---: |",
                    ]
                )
                for vid in sorted(var_totals.keys()):
                    delta = (
                        0.0
                        if vid == "V0_BASELINE"
                        else (var_totals[vid] - var_paired_base[vid])
                    )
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
                    except (TypeError, ValueError) as exc:
                        log.debug("Skipping non-numeric telemetry %s: %s", key, exc)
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
        for g in read_jsonl(rdir / "shadow_ghosts.jsonl", dict_only=True, errors="replace")
        if str(g.get("exit_ts") or g.get("entry_ts") or "")[:10] == day
        and g.get("exit_mark_source") != "STALE_LAST_KNOWN"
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
    atomic_write_text(out_path, body)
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
    dt = now or clock.now_ist()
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
