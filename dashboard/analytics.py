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


# ---------------------------------------------------------------------------
# Display-only Call/Put positioning & movement reads for the Live Instrument Tape.
# Pure view math over the daemon's observed CE/PE band & radar aggregates — never
# imported by strategy/execution and never written to trades/decisions.
# ---------------------------------------------------------------------------

OPT_INTRA_PREM_STRONG_PP = 4.0
OPT_INTRA_PREM_WEAK_PP = 1.5
OPT_DAY_PREM_WEAK_PP = 2.0
OPT_OI_RATE_DEADBAND = 0.005
OPT_QUAD_PREM_DEADBAND = 0.5
OPT_PCR_SHIFT = 0.03
OPT_STALE_QUOTE_SEC = 180.0
OPT_U_DIR_DEADBAND_PCT = 0.05

_OI_REGIME_SHORT = {
    "LONG_BUILDUP": ("Long Bld", "pos"),
    "SHORT_COVERING": ("Short Cov", "pos"),
    "SHORT_BUILDUP": ("Short Bld", "neg"),
    "LONG_UNWINDING": ("Long Unw", "neg"),
}

_RT_BIAS_SHORT = {
    "BUY_FLOW": ("Buy Flow", "pos"),
    "SELL_FLOW": ("Sell Flow", "neg"),
    "MIXED": ("Mixed Flow", "neu"),
}


def _opt_num(v: Any) -> Optional[float]:
    """Float coercion that preserves None (never fabricates a 0.0 metric)."""
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def fmt_compact_int(v: Optional[float], signed: bool = False) -> str:
    """Compact OI/delta formatter: 12,400 -> 12.4K (optional explicit sign)."""
    n = int(round(_opt_num(v) or 0.0))
    if n == 0:
        return "0"
    sign = "-" if n < 0 else ("+" if signed else "")
    n = abs(n)
    if n >= 1_000_000:
        return f"{sign}{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{sign}{n / 1_000:.1f}K"
    return f"{sign}{n}"


def _fmt_age_short(sec: float) -> str:
    s = max(0, int(round(sec)))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    return f"{s // 3600}h{(s % 3600) // 60:02d}m"


def _classify_option_quadrant(
    side: str,
    oi_delta: Optional[float],
    oi_base: Optional[float],
    prem_chg: Optional[float],
) -> Tuple[int, Optional[str], Optional[float]]:
    """Option price × OI 4-quadrant classifier (+1 Call favored, -1 Put favored).

    CE: OI↑ + prem↑ = buying (+1), OI↑ + prem↓ = writing (-1),
        OI↓ + prem↑ = covering (+1), OI↓ + prem↓ = unwinding (-1).
    PE: exact mirror (OI↑ + prem↑ = put buying (-1), OI↑ + prem↓ = put writing (+1),
        OI↓ + prem↑ = put covering (-1), OI↓ + prem↓ = put unwinding (+1)).
    """
    if oi_delta is None or oi_base is None or oi_base <= 0.0 or prem_chg is None:
        return 0, None, None
    oi_rate = float(oi_delta) / float(oi_base)
    if abs(oi_rate) < OPT_OI_RATE_DEADBAND or abs(float(prem_chg)) < OPT_QUAD_PREM_DEADBAND:
        return 0, None, oi_rate
    bullish_move = float(prem_chg) > 0.0
    if float(oi_delta) > 0 and float(prem_chg) > 0:
        kind = "Long"
    elif float(oi_delta) > 0 and float(prem_chg) < 0:
        kind = "Write"
    elif float(oi_delta) < 0 and float(prem_chg) > 0:
        kind = "Cover"
    else:
        kind = "Unwind"
    score = 1 if bullish_move else -1
    if side == "PE":
        score = -score
    return score, f"{side} {kind}", oi_rate


def build_option_positioning_read(
    raw: Optional[Dict[str, Any]],
    *,
    underlying: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Option-aware, intraday-first Call/Put tape read (strictly display-only).

    Score range [-5, +5] (+ = Call favored, - = Put favored):
      1) Intraday 15m/5m CE vs PE premium shift (±2; Day% fallback capped at ±1).
      2) Option Price × OI 4-quadrant on CE & PE sides (±1 each; matched OI base).
      3) 15m PCR shift confirmed by price direction (±1; divergences score 0).
    Missing/closed/stale inputs stay explicit — never fabricated or zero-filled.
    """
    u = underlying if isinstance(underlying, dict) else {}
    ex_label = str(u.get("exchange") or "").replace("_FO", "").replace("_EQ", "") or "Market"
    ex_open = u.get("exchange_open")
    if ex_open is False:
        return {
            "ready": False,
            "state": "closed",
            "verdict_s": "CLOSED",
            "score_s": "",
            "tone": "",
            "reason_s": f"{ex_label} session closed",
            "day_s": "",
            "title_s": f"Display-only Call/Put Read: {ex_label} session is currently closed.",
        }

    warming: Dict[str, Any] = {
        "ready": False,
        "state": "warming",
        "verdict_s": "WARMING",
        "score_s": "",
        "tone": "",
        "reason_s": "CE/PE band warming up",
        "day_s": "",
        "title_s": "No live CE/PE premium/OI data yet for this symbol's ATM band.",
    }
    if not isinstance(raw, dict):
        return warming

    ce_day = _opt_num(raw.get("ce_prem_chg"))
    pe_day = _opt_num(raw.get("pe_prem_chg"))
    ce_p5 = _opt_num(raw.get("ce_prem_chg_5m"))
    pe_p5 = _opt_num(raw.get("pe_prem_chg_5m"))
    ce_p15 = _opt_num(raw.get("ce_prem_chg_15m"))
    pe_p15 = _opt_num(raw.get("pe_prem_chg_15m"))

    has_day_prem = ce_day is not None and pe_day is not None
    day_s = f"Day CE {ce_day:+.1f}% / PE {pe_day:+.1f}%" if has_day_prem else ""

    q_age = _opt_num(raw.get("latest_quote_age_s"))
    if q_age is not None and q_age > OPT_STALE_QUOTE_SEC:
        age_lbl = _fmt_age_short(q_age)
        stale_title = f"Option quotes are stale (freshest tick {age_lbl} ago)."
        if day_s:
            stale_title += f" Last observed {day_s}."
        return {
            "ready": False,
            "state": "stale",
            "verdict_s": "STALE",
            "score_s": "",
            "tone": "warn",
            "reason_s": f"Quotes stale ({age_lbl})",
            "day_s": day_s,
            "title_s": stale_title,
        }

    if ce_p15 is not None and pe_p15 is not None:
        prem_win: Optional[str] = "15m"
        ce_pi, pe_pi = float(ce_p15), float(pe_p15)
    elif ce_p5 is not None and pe_p5 is not None:
        prem_win = "5m"
        ce_pi, pe_pi = float(ce_p5), float(pe_p5)
    else:
        prem_win = None
        ce_pi = pe_pi = None

    ce_oi = _opt_num(raw.get("ce_oi")) or 0.0
    pe_oi = _opt_num(raw.get("pe_oi")) or 0.0
    ce_d5 = _opt_num(raw.get("ce_oi_d5"))
    pe_d5 = _opt_num(raw.get("pe_oi_d5"))
    ce_d15 = _opt_num(raw.get("ce_oi_d15"))
    pe_d15 = _opt_num(raw.get("pe_oi_d15"))
    pcr = _opt_num(raw.get("pcr"))
    pcr_d = _opt_num(raw.get("pcr_delta_15m"))

    if ce_d15 is not None or pe_d15 is not None:
        oi_win = "15m"
        ce_d, pe_d = ce_d15, pe_d15
        ce_base = _opt_num(raw.get("ce_oi_d15_base")) or (ce_oi if ce_oi > 0 else None)
        pe_base = _opt_num(raw.get("pe_oi_d15_base")) or (pe_oi if pe_oi > 0 else None)
        ce_q_prem = ce_p15 if ce_p15 is not None else (ce_p5 if ce_p5 is not None else ce_day)
        pe_q_prem = pe_p15 if pe_p15 is not None else (pe_p5 if pe_p5 is not None else pe_day)
        ce_q_prem_src = "15m" if ce_p15 is not None else ("5m" if ce_p5 is not None else "day")
        pe_q_prem_src = "15m" if pe_p15 is not None else ("5m" if pe_p5 is not None else "day")
    else:
        oi_win = "5m"
        ce_d, pe_d = ce_d5, pe_d5
        ce_base = _opt_num(raw.get("ce_oi_d5_base")) or (ce_oi if ce_oi > 0 else None)
        pe_base = _opt_num(raw.get("pe_oi_d5_base")) or (pe_oi if pe_oi > 0 else None)
        ce_q_prem = ce_p5 if ce_p5 is not None else ce_day
        pe_q_prem = pe_p5 if pe_p5 is not None else pe_day
        ce_q_prem_src = "5m" if ce_p5 is not None else "day"
        pe_q_prem_src = "5m" if pe_p5 is not None else "day"

    has_oi_any = (ce_d is not None and ce_base is not None and ce_base > 0) or (
        pe_d is not None and pe_base is not None and pe_base > 0
    )
    has_pcr = pcr is not None

    if not (prem_win is not None or has_day_prem or has_oi_any or has_pcr):
        return warming

    score = 0
    reason_parts: List[str] = []
    detail_parts: List[str] = []

    # 1) Intraday CE vs PE premium shift (max ±2; Day% fallback capped at ±1)
    prem_diff: Optional[float] = None
    if prem_win is not None and ce_pi is not None and pe_pi is not None:
        prem_diff = ce_pi - pe_pi
        if prem_diff >= OPT_INTRA_PREM_STRONG_PP:
            prem_score = 2
        elif prem_diff >= OPT_INTRA_PREM_WEAK_PP:
            prem_score = 1
        elif prem_diff <= -OPT_INTRA_PREM_STRONG_PP:
            prem_score = -2
        elif prem_diff <= -OPT_INTRA_PREM_WEAK_PP:
            prem_score = -1
        else:
            prem_score = 0
        score += prem_score
        reason_parts.append(f"{prem_win} CE {ce_pi:+.1f}% / PE {pe_pi:+.1f}%")
        detail_parts.append(
            f"{prem_win} prem diff {prem_diff:+.2f}pp -> {prem_score:+d} "
            f"(CE {ce_pi:+.2f}%, PE {pe_pi:+.2f}%)"
        )
        if has_day_prem:
            detail_parts.append(f"Day vs prev close: {day_s}")
    elif has_day_prem and ce_day is not None and pe_day is not None:
        day_diff = ce_day - pe_day
        if day_diff >= OPT_DAY_PREM_WEAK_PP:
            prem_score = 1
        elif day_diff <= -OPT_DAY_PREM_WEAK_PP:
            prem_score = -1
        else:
            prem_score = 0
        score += prem_score
        reason_parts.append("Intraday warming")
        detail_parts.append(
            f"Day-only fallback (capped ±1): diff {day_diff:+.2f}pp -> {prem_score:+d} ({day_s})"
        )

    # 2) Option Price × OI 4-quadrant on CE & PE sides (±1 each, matched OI base)
    ce_qs, ce_qlbl, ce_rate = _classify_option_quadrant("CE", ce_d, ce_base, ce_q_prem)
    pe_qs, pe_qlbl, pe_rate = _classify_option_quadrant("PE", pe_d, pe_base, pe_q_prem)
    score += ce_qs + pe_qs
    quad_tags = [lbl for lbl in (ce_qlbl, pe_qlbl) if lbl]
    if quad_tags:
        reason_parts.append(" · ".join(quad_tags))
    if ce_d is not None and ce_base is not None and ce_base > 0:
        detail_parts.append(
            f"CE ΔOI{oi_win} {ce_d:+,.0f} ({(ce_rate or 0.0) * 100:+.2f}% of {ce_base:,.0f}) "
            f"vs {ce_q_prem_src} prem -> {ce_qlbl or 'flat'} ({ce_qs:+d})"
        )
    if pe_d is not None and pe_base is not None and pe_base > 0:
        detail_parts.append(
            f"PE ΔOI{oi_win} {pe_d:+,.0f} ({(pe_rate or 0.0) * 100:+.2f}% of {pe_base:,.0f}) "
            f"vs {pe_q_prem_src} prem -> {pe_qlbl or 'flat'} ({pe_qs:+d})"
        )

    # 3) PCR shift interpreted with underlying/intraday premium direction (±1)
    u_m15 = _opt_num(u.get("mom_15m_pct"))
    u_m5 = _opt_num(u.get("mom_5m_pct"))
    if u_m15 is not None and abs(u_m15) >= OPT_U_DIR_DEADBAND_PCT:
        dir_sign = 1 if u_m15 > 0 else -1
        dir_src = f"u15m {u_m15:+.2f}%"
    elif u_m5 is not None and abs(u_m5) >= OPT_U_DIR_DEADBAND_PCT:
        dir_sign = 1 if u_m5 > 0 else -1
        dir_src = f"u5m {u_m5:+.2f}%"
    elif prem_diff is not None and abs(prem_diff) >= OPT_INTRA_PREM_WEAK_PP:
        dir_sign = 1 if prem_diff > 0 else -1
        dir_src = f"prem {prem_diff:+.1f}pp"
    else:
        dir_sign = 0
        dir_src = "flat"

    pcr_scored = False
    if has_pcr and pcr is not None:
        if pcr_d is not None:
            if pcr_d >= OPT_PCR_SHIFT and dir_sign > 0:
                pcr_score = 1
                pcr_tag = "PCR↑ conf"
                pcr_scored = True
            elif pcr_d <= -OPT_PCR_SHIFT and dir_sign < 0:
                pcr_score = -1
                pcr_tag = "PCR↓ conf"
                pcr_scored = True
            elif abs(pcr_d) >= OPT_PCR_SHIFT and dir_sign != 0:
                pcr_score = 0
                pcr_tag = "PCR div"
            else:
                pcr_score = 0
                pcr_tag = ""
            score += pcr_score
            short_pcr = f"PCR {pcr:.2f} (Δ{pcr_d:+.2f}" + (f" {pcr_tag}" if pcr_tag else "") + ")"
            reason_parts.append(short_pcr)
            detail_parts.append(
                f"PCR {pcr:.3f}, Δ15m {pcr_d:+.4f} vs {dir_src} -> {pcr_tag or 'neutral'} ({pcr_score:+d})"
            )
        else:
            reason_parts.append(f"PCR {pcr:.2f}")
            detail_parts.append(f"PCR {pcr:.3f} (15m shift warming) -> 0")

    has_live_intra = (prem_win is not None) or (
        ce_qlbl is not None and ce_q_prem_src != "day"
    ) or (pe_qlbl is not None and pe_q_prem_src != "day")
    scored_groups = (
        int(prem_win is not None or has_day_prem)
        + int(ce_qlbl is not None)
        + int(pe_qlbl is not None)
        + int(pcr_scored)
    )
    if score >= 3 and scored_groups >= 2 and has_live_intra:
        verdict, tone = "CALL FAVORED", "pos"
    elif score >= 1:
        verdict, tone = "CALL LEAN", "pos"
    elif score <= -3 and scored_groups >= 2 and has_live_intra:
        verdict, tone = "PUT FAVORED", "neg"
    elif score <= -1:
        verdict, tone = "PUT LEAN", "neg"
    else:
        verdict, tone = "BALANCED", "neu"

    ce_s = _opt_num(raw.get("ce_atm_strike"))
    pe_s = _opt_num(raw.get("pe_atm_strike"))
    strike_note = ""
    if ce_s is not None and pe_s is not None:
        strike_note = (
            f"ATM {ce_s:g}" if ce_s == pe_s else f"CE {ce_s:g} / PE {pe_s:g}"
        )
    if q_age is not None:
        detail_parts.append(f"quote age {_fmt_age_short(q_age)}")
    if strike_note:
        detail_parts.append(strike_note)

    title = (
        "Display-only option-aware Call/Put positioning read (intraday shift primary, "
        "price×OI quadrants, direction-paired PCR). Not used by strategy or decisions. "
        + " | ".join(detail_parts)
        + f" | total score {score:+d} (intraday ±2, CE/PE quad ±1 each, PCR ±1)."
    )
    return {
        "ready": True,
        "state": "live",
        "verdict_s": verdict,
        "score_s": f"{score:+d}",
        "tone": tone,
        "reason_s": " · ".join(reason_parts),
        "day_s": day_s,
        "title_s": title,
    }


def build_tape_movement_read(
    row: Optional[Dict[str, Any]],
    *,
    exchange_open: bool = True,
) -> Dict[str, Any]:
    """Formats already-computed daemon radar movement/flow fields for the
    Live Instrument Tape (display-only; zero fabrication).
    """
    if not exchange_open or not isinstance(row, dict):
        return {
            "ready": False,
            "mom_s": "—",
            "mom_sign": 0,
            "meta_s": "",
            "sub_s": "Session closed" if not exchange_open else "",
            "sub_tone": "",
            "title_s": "Exchange session is currently closed.",
        }

    m1 = _opt_num(row.get("mom_1m_pct"))
    m5 = _opt_num(row.get("mom_5m_pct"))
    m15 = _opt_num(row.get("mom_15m_pct"))
    rng = _opt_num(row.get("day_range_pos"))
    rs = _opt_num(row.get("rs_vs_nifty_pct"))
    vwap_atr = _opt_num(row.get("vwap_dist_atr"))
    vol_r = _opt_num(row.get("vol_ratio"))
    ofi_ready = bool(row.get("ofi_ready"))
    ofi_z = _opt_num(row.get("ofi_z"))
    rt_bias = str(row.get("rt_bias") or "").upper()
    oi_reg = str(row.get("oi_regime") or "").upper()
    fut_oi_d15 = _opt_num(row.get("fut_oi_delta_15m"))
    tick_age = _opt_num(row.get("tick_age_s"))

    if m5 is not None:
        mom_s = f"5m {m5:+.2f}%"
        mom_sign = num_sign(m5, 0.01)
    elif m1 is not None:
        mom_s = f"1m {m1:+.2f}%"
        mom_sign = num_sign(m1, 0.01)
    else:
        mom_s = "5m —"
        mom_sign = 0

    meta_parts: List[str] = []
    if rng is not None:
        meta_parts.append(f"R{rng:.0f}%")
    if rs is not None and str(row.get("exchange") or "") == "NSE_FO":
        meta_parts.append(f"RS {rs:+.2f}%")

    sub_parts: List[str] = []
    sub_tone = ""
    if oi_reg in _OI_REGIME_SHORT:
        lbl, tone = _OI_REGIME_SHORT[oi_reg]
        sub_parts.append(lbl)
        sub_tone = tone
    if rt_bias in _RT_BIAS_SHORT:
        flbl, ftone = _RT_BIAS_SHORT[rt_bias]
        sub_parts.append(flbl)
        if not sub_tone and ftone in ("pos", "neg"):
            sub_tone = ftone
    if ofi_ready and ofi_z is not None:
        sub_parts.append(f"OFI {ofi_z:+.2f}")

    tip_parts: List[str] = []
    if m1 is not None:
        tip_parts.append(f"1m {m1:+.2f}%")
    if m5 is not None:
        tip_parts.append(f"5m {m5:+.2f}%")
    if m15 is not None:
        tip_parts.append(f"15m {m15:+.2f}%")
    if vwap_atr is not None:
        tip_parts.append(f"VWAP {vwap_atr:+.2f} ATR")
    if rng is not None:
        tip_parts.append(f"Day range {rng:.0f}%")
    if vol_r is not None:
        tip_parts.append(f"Vol {vol_r:.2f}x")
    if rs is not None and str(row.get("exchange") or "") == "NSE_FO":
        tip_parts.append(f"RS vs Nifty {rs:+.2f}%")
    if fut_oi_d15 is not None:
        tip_parts.append(f"Fut ΔOI15m {fmt_compact_int(fut_oi_d15, True)}")
    if oi_reg:
        tip_parts.append(f"Fut OI {oi_reg}")
    if rt_bias:
        tip_parts.append(f"Flow {rt_bias}")
    if ofi_ready and ofi_z is not None:
        tip_parts.append(f"OFI-Z {ofi_z:+.2f}")
    if tick_age is not None:
        tip_parts.append(f"tick age {_fmt_age_short(tick_age)}")

    title = (
        "Display-only movement & flow context. " + " · ".join(tip_parts)
        if tip_parts
        else "Display-only movement & flow context warming up."
    )
    return {
        "ready": bool(meta_parts or sub_parts or m5 is not None or m1 is not None),
        "mom_s": mom_s,
        "mom_sign": mom_sign,
        "meta_s": " · ".join(meta_parts),
        "sub_s": " · ".join(sub_parts) if sub_parts else "Warming up",
        "sub_tone": sub_tone,
        "title_s": title,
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
