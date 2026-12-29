"""Server-side Dumb-Glass Forensics Engine for MCX & NSE Stock Options Desk.

Reads trades.jsonl, shadow_trades.jsonl, and shadow_ghosts.jsonl (read-only) and
returns pre-formatted, zero-client-math payloads for the 4 Forensics sub-views:
  1. Overview   — 6-card waterfall + Sample Gate, Time×Setup Heatmap, Top 4 Actions
  2. Setups     — Worst-first Setup & Instrument leaderboards with expandable drawers
  3. Leaks      — Exit Attribution (+ Shadow Best Δ), Top 10 Givebacks, Ghost Verdicts
  4. Regimes    — Checkpoint Regime Comparison + Microstructure Edge Buckets
"""

from __future__ import annotations

from collections import defaultdict
from datetime import timedelta
import math
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from core import clock
from core import config as cfg
from dashboard.analytics import FILTER_DISPLAY, compute_trade_giveback

SAMPLE_GATE = 30
SHADOW_VARIANT_KEYS: Tuple[str, ...] = tuple(cfg.SHADOW_VARIANTS.keys())


def _resolve_variant_keys(
    shadow_rows: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[str, ...]:
    """Returns active SSOT variants from trading_params plus any legacy variant keys
    present in loaded shadow_trades.jsonl so historical regimes remain inspectable.
    """
    ordered: List[str] = list(cfg.SHADOW_VARIANTS.keys())
    seen = set(ordered)
    if shadow_rows:
        legacy: List[str] = []
        for s in shadow_rows:
            vmap = s.get("variants")
            if not isinstance(vmap, dict):
                continue
            for vk in vmap.keys():
                k = str(vk).strip()
                if k and k not in seen:
                    seen.add(k)
                    legacy.append(k)
        ordered.extend(sorted(legacy))
    return tuple(ordered)
_INVALID_SHADOW_EXIT_REASONS = frozenset(
    {"MARK_AT_BASE_EXIT", "NO_TICK_TRAIL", "TRACKING_POST_EXIT", ""}
)


def _is_valid_shadow_variant(vd: Any) -> bool:
    if not isinstance(vd, dict) or vd.get("net_pnl_inr") is None:
        return False
    if str(vd.get("exit_reason") or "") in _INVALID_SHADOW_EXIT_REASONS:
        return False
    if vd.get("exit_mark_source") == "STALE_LAST_KNOWN":
        return False
    return True

SESSION_SLOTS = (
    ("OPEN_NSE", "09:00–11:30"),
    ("MIDDAY", "11:30–15:30"),
    ("EUROPE_MCX", "15:30–18:30"),
    ("US_EIA_MCX", "18:30–23:55"),
)


def _sf(val: Any, default: float = 0.0) -> float:
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def _sign(val: float, eps: float = 0.5) -> int:
    if val > eps:
        return 1
    if val < -eps:
        return -1
    return 0


def fmt_inr(val: float, signed: bool = True) -> str:
    n = round(_sf(val))
    if signed:
        if n > 0:
            return f"+₹{n:,}"
        if n < 0:
            return f"-₹{abs(n):,}"
        return "₹0"
    if n < 0:
        return f"-₹{abs(n):,}"
    return f"₹{n:,}"


def fmt_pct(val: Optional[float], digits: int = 1, signed: bool = False) -> str:
    if val is None or not math.isfinite(val):
        return "—"
    if signed:
        return f"{val:+.{digits}f}%"
    return f"{val:.{digits}f}%"


def fmt_r(val: Optional[float]) -> str:
    if val is None or not math.isfinite(val):
        return "—"
    return f"{val:+.2f}R"


def fmt_pf(pf: Optional[float]) -> str:
    if pf is None or not math.isfinite(pf):
        return "∞"
    return f"{pf:.2f}"


def fmt_hold(sec: Optional[float]) -> str:
    if sec is None or not math.isfinite(sec) or sec <= 0:
        return "—"
    mins = sec / 60.0
    if mins < 60:
        return f"{mins:.0f}m"
    hrs = int(mins // 60)
    rem = int(round(mins % 60))
    return f"{hrs}h {rem:02d}m"


def _trade_one_r(t: Dict[str, Any]) -> float:
    lots = int(t.get("lots") or 0)
    lot_size = int(t.get("lot_size") or 0)
    r_pts = _sf(t.get("initial_opt_risk_pts"))
    if r_pts > 0 and lots > 0 and lot_size > 0:
        return r_pts * lots * lot_size
    net_r = _sf(t.get("net_r"))
    net_pnl = _sf(t.get("net_pnl_inr"))
    if abs(net_r) > 0.01:
        return abs(net_pnl / net_r)
    return 0.0


def _ts_hhmm(ts_str: str) -> Optional[int]:
    if not ts_str or len(ts_str) < 16 or "T" not in ts_str:
        return None
    try:
        hh = int(ts_str[11:13])
        mm = int(ts_str[14:16])
        return hh * 100 + mm
    except ValueError:
        return None


def _session_slot_for_ts(ts_str: str) -> Tuple[str, str]:
    hm = _ts_hhmm(ts_str)
    if hm is None:
        return ("OTHER", "Other")
    if hm < 1130:
        return SESSION_SLOTS[0]
    if hm < 1530:
        return SESSION_SLOTS[1]
    if hm < 1830:
        return SESSION_SLOTS[2]
    return SESSION_SLOTS[3]


def _hour_bucket_for_ts(ts_str: str) -> Tuple[str, str]:
    hm = _ts_hhmm(ts_str)
    if hm is None:
        return ("99", "Other")
    hh = hm // 100
    return (f"{hh:02d}", f"{hh:02d}:00–{hh:02d}:59")


def _verdict_for_stats(
    n: int, net: float, gross: float, pf: Optional[float], wr: float
) -> Tuple[str, str]:
    """Returns (label, tone) where tone is pos|neg|warn|neu."""
    if n < 5:
        return ("Low Sample", "neu")
    if gross > 0 and net <= 0:
        return ("Friction Drag", "warn")
    if net > 0 and (pf is None or pf >= 1.35) and wr >= 45.0:
        return ("Working", "pos")
    if net > 0:
        return ("Net+", "pos")
    if pf is not None and pf < 0.75:
        return ("Bleeding", "neg")
    return ("Mixed", "warn")


def _exit_bucket(reason: str) -> str:
    r = (reason or "").upper()
    if "TARGET" in r or "RUNG3" in r:
        return "T"
    if "LOCK" in r or "RUNG" in r or "SHIELD" in r or "BE" in r or "TRAIL" in r:
        return "LK"
    if "SL" in r or "STOP" in r:
        return "SL"
    return "TM"


def _aggregate_group(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    n = len(rows)
    if n == 0:
        return {
            "n": 0,
            "wins": 0,
            "losses": 0,
            "wr": 0.0,
            "gross": 0.0,
            "charges": 0.0,
            "net": 0.0,
            "net_ex_best": 0.0,
            "is_outlier": False,
            "last10_r": 0.0,
            "is_decaying": False,
            "exp": 0.0,
            "avg_win": 0.0,
            "avg_loss": 0.0,
            "pf": 0.0,
            "avg_r": 0.0,
            "mfe_r": 0.0,
            "mae_r": 0.0,
            "giveback_inr": 0.0,
            "peak_inr": 0.0,
            "capture_pct": 0.0,
            "g2r": 0,
            "max_dd": 0.0,
            "avg_hold_sec": 0.0,
            "avg_spread_pct": None,
            "avg_iv_delta": None,
            "shadow_best_delta": 0.0,
            "fric_per_win": None,
            "exits": {"T": 0, "LK": 0, "SL": 0, "TM": 0},
            "verdict": "Low Sample",
            "verdict_tone": "neu",
        }

    wins = 0
    win_sum = 0.0
    loss_sum = 0.0
    max_single_win = 0.0
    gross = 0.0
    charges = 0.0
    net = 0.0
    r_sum = 0.0
    mfe_sum = 0.0
    mae_sum = 0.0
    gb_sum = 0.0
    peak_sum = 0.0
    g2r = 0
    hold_vals: List[float] = []
    spread_vals: List[float] = []
    iv_vals: List[float] = []
    shadow_deltas: List[float] = []
    exits_cnt = {"T": 0, "LK": 0, "SL": 0, "TM": 0}

    cum = 0.0
    eq_peak = 0.0
    max_dd = 0.0

    for row in rows:
        npnl = row["_net"]
        gpnl = row["_gross"]
        chg = row["_charges"]
        gross += gpnl
        charges += chg
        net += npnl
        r_sum += row["_net_r"]
        mfe_sum += row["_mfe_r"]
        mae_sum += row["_mae_r"]
        gb_sum += row["_gb_inr"]
        peak_sum += row["_peak_inr"]
        if row["_g2r"]:
            g2r += 1
        if npnl > 0:
            wins += 1
            win_sum += npnl
            if npnl > max_single_win:
                max_single_win = npnl
        elif npnl < 0:
            loss_sum += abs(npnl)
        if row["_hold_sec"] > 0:
            hold_vals.append(row["_hold_sec"])
        if row["_spread_pct"] is not None:
            spread_vals.append(row["_spread_pct"])
        if row["_iv_delta"] is not None:
            iv_vals.append(row["_iv_delta"])
        if row["_shadow_best_delta"] is not None:
            shadow_deltas.append(row["_shadow_best_delta"])
        exits_cnt[_exit_bucket(row["_exit_reason"])] += 1

        cum += npnl
        if cum > eq_peak:
            eq_peak = cum
        dd = eq_peak - cum
        if dd > max_dd:
            max_dd = dd

    losses = n - wins
    wr = (wins / n) * 100.0
    exp = net / n
    avg_win = (win_sum / wins) if wins else 0.0
    avg_loss = (loss_sum / losses) if losses else 0.0
    pf: Optional[float] = (win_sum / loss_sum) if loss_sum > 0 else (None if win_sum > 0 else 0.0)
    capture_pct = (
        max(0.0, min(100.0, ((peak_sum - gb_sum) / peak_sum) * 100.0))
        if peak_sum > 0
        else 0.0
    )
    fric_per_win = (charges / win_sum) * 100.0 if win_sum > 0 else None
    verdict, v_tone = _verdict_for_stats(n, net, gross, pf, wr)

    net_ex_best = net - max_single_win
    is_outlier = bool(n >= 5 and net > 0 and net_ex_best < 0)
    tail = rows[-10:]
    last10_r = sum(x["_net_r"] for x in tail) / len(tail)
    is_decaying = bool(n >= 10 and net > 0 and last10_r < -0.15)

    return {
        "n": n,
        "wins": wins,
        "losses": losses,
        "wr": wr,
        "gross": gross,
        "charges": charges,
        "net": net,
        "net_ex_best": net_ex_best,
        "is_outlier": is_outlier,
        "last10_r": last10_r,
        "is_decaying": is_decaying,
        "exp": exp,
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "pf": pf,
        "avg_r": r_sum / n,
        "mfe_r": mfe_sum / n,
        "mae_r": mae_sum / n,
        "giveback_inr": gb_sum,
        "peak_inr": peak_sum,
        "capture_pct": capture_pct,
        "g2r": g2r,
        "max_dd": max_dd,
        "avg_hold_sec": (sum(hold_vals) / len(hold_vals)) if hold_vals else 0.0,
        "avg_spread_pct": (sum(spread_vals) / len(spread_vals)) if spread_vals else None,
        "avg_iv_delta": (sum(iv_vals) / len(iv_vals)) if iv_vals else None,
        "shadow_best_delta": sum(shadow_deltas),
        "fric_per_win": fric_per_win,
        "exits": exits_cnt,
        "verdict": verdict,
        "verdict_tone": v_tone,
    }


def _format_leaderboard_row(
    key: str, sub: str, stats: Dict[str, Any], muted: bool = False
) -> Dict[str, Any]:
    ex = stats["exits"]
    n = stats["n"]
    avg_chg = stats["charges"] / n if n else 0.0
    gb_pct = 100.0 - stats["capture_pct"] if stats["peak_inr"] > 0 else 0.0
    flags: List[Dict[str, str]] = []
    if stats.get("is_outlier"):
        flags.append({"label": "OUTLIER", "tone": "warn"})
    if stats.get("is_decaying"):
        flags.append({"label": "DECAY", "tone": "neg"})
    return {
        "key": key,
        "sub": sub,
        "n": n,
        "wl_s": f"{n} ({stats['wins']}·{stats['losses']})",
        "wr_s": fmt_pct(stats["wr"], 0),
        "exp_s": fmt_inr(stats["exp"]),
        "exp_sign": _sign(stats["exp"]),
        "pf_s": fmt_pf(stats["pf"]),
        "pf_val": stats["pf"],
        "gross_s": fmt_inr(stats["gross"]),
        "chg_s": fmt_inr(stats["charges"], signed=False),
        "net_s": fmt_inr(stats["net"]),
        "net_sign": _sign(stats["net"]),
        "net_val": round(stats["net"], 2),
        "ex_best_s": fmt_inr(stats["net_ex_best"]),
        "ex_best_sign": _sign(stats["net_ex_best"]),
        "last10_s": fmt_r(stats["last10_r"]),
        "last10_sign": _sign(stats["last10_r"], 0.05),
        "flags": flags,
        "muted": muted,
        "fric_s": fmt_pct(stats["fric_per_win"], 0) if stats["fric_per_win"] is not None else "—",
        "cap_gb_s": f"{stats['capture_pct']:.0f}% / {gb_pct:.0f}%",
        "verdict": stats["verdict"],
        "verdict_tone": stats["verdict_tone"],
        "drawer": {
            "hold_s": fmt_hold(stats["avg_hold_sec"]),
            "mfe_mae_s": f"+{stats['mfe_r']:.2f}R / {stats['mae_r']:+.2f}R",
            "spread_s": fmt_pct(stats["avg_spread_pct"], 2),
            "iv_delta_s": fmt_pct(stats["avg_iv_delta"], 1, signed=True),
            "exits_s": f"T:{ex['T']} · LK:{ex['LK']} · SL:{ex['SL']} · TM:{ex['TM']}",
            "shadow_delta_s": fmt_inr(stats["shadow_best_delta"]),
            "shadow_delta_sign": _sign(stats["shadow_best_delta"]),
            "gb_chg_s": f"{fmt_inr(stats['giveback_inr'], signed=False)} · avg {fmt_inr(avg_chg, signed=False)}",
            "ex_best_s": fmt_inr(stats["net_ex_best"]),
            "ex_best_sign": _sign(stats["net_ex_best"]),
            "last10_s": fmt_r(stats["last10_r"]),
            "last10_sign": _sign(stats["last10_r"], 0.05),
        },
    }


def _normalize_trades(
    raw_trades: List[Dict[str, Any]],
    shadow_by_id: Dict[str, Dict[str, Any]],
    variant: str,
    variant_keys: Optional[Tuple[str, ...]] = None,
) -> List[Dict[str, Any]]:
    eff_vkeys = variant_keys if variant_keys is not None else _resolve_variant_keys()
    norm: List[Dict[str, Any]] = []
    for t in raw_trades:
        tid = str(t.get("trade_id") or "")
        sh_rec = shadow_by_id.get(tid) or {}
        raw_variants = sh_rec.get("variants")
        variants: Dict[str, Any] = raw_variants if isinstance(raw_variants, dict) else {}

        actual_net = _sf(t.get("net_pnl_inr"))
        actual_gross = _sf(t.get("gross_pnl_inr"))
        actual_chg = _sf(t.get("charges_inr"))
        actual_net_r = _sf(t.get("net_r"))
        actual_exit_reason = str(t.get("exit_reason") or "UNKNOWN")

        base_valid = _is_valid_shadow_variant(variants.get("V0_BASELINE"))
        if (
            variant != "LIVE"
            and variant in variants
            and _is_valid_shadow_variant(variants[variant])
            and (variant == "V0_BASELINE" or base_valid)
        ):
            v = variants[variant]
            net_pnl = _sf(v.get("net_pnl_inr"), actual_net)
            gross_pnl = _sf(v.get("gross_pnl_inr"), actual_gross)
            chg = _sf(v.get("charges_inr"), actual_chg)
            net_r = _sf(v.get("net_r"), actual_net_r)
            exit_reason = str(v.get("exit_reason") or actual_exit_reason)
        else:
            net_pnl = actual_net
            gross_pnl = actual_gross
            chg = actual_chg
            net_r = actual_net_r
            exit_reason = actual_exit_reason

        best_sh_net: Optional[float] = None
        for vk in eff_vkeys:
            vd = variants.get(vk)
            if not isinstance(vd, dict) or not _is_valid_shadow_variant(vd):
                continue
            if vk != "V0_BASELINE" and not base_valid:
                continue
            vn = _sf(vd.get("net_pnl_inr"))
            if best_sh_net is None or vn > best_sh_net:
                best_sh_net = vn
        shadow_best_delta = (best_sh_net - actual_net) if best_sh_net is not None else None

        one_r = _trade_one_r(t)
        mfe_r = _sf(t.get("mfe_r"))
        mae_r = _sf(t.get("mae_r"))
        gb = compute_trade_giveback(mfe_r, net_r, net_pnl, one_r)
        actual_gb = compute_trade_giveback(mfe_r, actual_net_r, actual_net, one_r)
        peak_inr = max(0.0, mfe_r * one_r) if one_r > 0 else max(0.0, net_pnl)
        gb_inr = _sf(gb.get("giveback_net_inr"))
        raw_tel = t.get("entry_telemetry")
        tel: Dict[str, Any] = raw_tel if isinstance(raw_tel, dict) else {}

        hold_sec = _sf(tel.get("hold_duration_sec"))
        if hold_sec <= 0:
            hold_sec = _sf(t.get("bars_held")) * 300.0
        sp_raw = tel.get("entry_spread_pct")
        spread_pct = _sf(sp_raw) if sp_raw is not None else None
        iv_raw = tel.get("iv_change_in_trade_pct")
        iv_delta = _sf(iv_raw) if iv_raw is not None else None

        norm.append(
            {
                "trade_id": tid,
                "date": str(t.get("exit_ts") or t.get("entry_ts") or "")[:10],
                "entry_ts": str(t.get("entry_ts") or ""),
                "exit_ts": str(t.get("exit_ts") or ""),
                "lane": str(t.get("lane") or "UNKNOWN"),
                "symbol": str(t.get("symbol") or "UNKNOWN"),
                "trading_symbol": str(t.get("trading_symbol") or t.get("symbol") or ""),
                "setup": str(t.get("setup_reason") or "UNKNOWN"),
                "checkpoint": str(t.get("checkpoint") or t.get("strategy_version") or "legacy"),
                "version": str(t.get("strategy_version") or "legacy"),
                "_gross": gross_pnl,
                "_charges": chg,
                "_net": net_pnl,
                "_net_r": net_r,
                "_actual_net": actual_net,
                "_actual_net_r": actual_net_r,
                "_actual_gb_inr": _sf(actual_gb.get("giveback_net_inr")),
                "_one_r": one_r,
                "_mfe_r": mfe_r,
                "_mae_r": mae_r,
                "_peak_inr": peak_inr,
                "_gb_inr": gb_inr,
                "_g2r": bool(mfe_r >= 0.40 and net_pnl < 0),
                "_hold_sec": hold_sec,
                "_spread_pct": spread_pct,
                "_iv_delta": iv_delta,
                "_exit_reason": exit_reason,
                "_shadow_best_delta": shadow_best_delta,
                "_tel": tel,
                "_variants": variants,
            }
        )
    norm.sort(key=lambda r: r["exit_ts"] or r["entry_ts"])
    return norm


def _build_heatmap(
    rows: List[Dict[str, Any]],
    bucket_mode: str,
    muted_slots: Optional[set] = None,
) -> Dict[str, Any]:
    muted_set = muted_slots or set()
    setup_counts: Dict[str, int] = defaultdict(int)
    for r in rows:
        setup_counts[r["setup"]] += 1
    top_setups = [
        k for k, _ in sorted(setup_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:6]
    ]
    if not top_setups:
        return {"columns": [], "rows": [], "footer": None}

    bucket_order: List[Tuple[str, str]] = []
    seen_b: Dict[str, str] = {}
    if bucket_mode == "session":
        for bid, blabel in SESSION_SLOTS:
            bucket_order.append((bid, blabel))
            seen_b[bid] = blabel
    else:
        for r in rows:
            bid, blabel = _hour_bucket_for_ts(r["entry_ts"] or r["exit_ts"])
            if bid not in seen_b:
                seen_b[bid] = blabel
        bucket_order = sorted(seen_b.items(), key=lambda kv: kv[0])

    grid: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
    row_totals: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    col_totals: Dict[str, List[Dict[str, Any]]] = defaultdict(list)

    for r in rows:
        bid, _ = (
            _session_slot_for_ts(r["entry_ts"] or r["exit_ts"])
            if bucket_mode == "session"
            else _hour_bucket_for_ts(r["entry_ts"] or r["exit_ts"])
        )
        if bid not in seen_b:
            seen_b[bid] = bid
            bucket_order.append((bid, bid))
        row_totals[bid].append(r)
        if r["setup"] in top_setups:
            grid[(bid, r["setup"])].append(r)
            col_totals[r["setup"]].append(r)

    max_abs = max(
        (abs(sum(x["_net"] for x in lst)) for lst in grid.values() if lst),
        default=1.0,
    )
    max_abs = max(max_abs, 1.0)

    def _cell(lst: List[Dict[str, Any]], scale: float) -> Dict[str, Any]:
        if not lst:
            return {
                "empty": True,
                "net_s": "—",
                "wr_s": "—",
                "chg_s": "—",
                "sign": 0,
                "intensity": 0.0,
                "tip": "No trades",
            }
        n = len(lst)
        wins = sum(1 for x in lst if x["_net"] > 0)
        net = sum(x["_net"] for x in lst)
        gross = sum(x["_gross"] for x in lst)
        chg = sum(x["_charges"] for x in lst)
        wr = (wins / n) * 100.0
        return {
            "empty": False,
            "net_s": fmt_inr(net),
            "wr_s": f"{wr:.0f}% ({n})",
            "chg_s": fmt_inr(chg, signed=False),
            "sub_net": f"{n}t · {wr:.0f}%",
            "sub_wr": fmt_inr(net),
            "sub_chg": f"Net {fmt_inr(net)}",
            "sign": _sign(net),
            "intensity": round(min(1.0, abs(net) / scale), 2),
            "tip": f"n={n} ({wins}W/{n-wins}L) | Gross {fmt_inr(gross)} | Chg {fmt_inr(chg, False)} | Avg {fmt_inr(net/n)}",
        }

    out_rows = []
    for bid, blabel in bucket_order:
        rt = row_totals.get(bid, [])
        if not rt and bucket_mode != "session":
            continue
        cells = [_cell(grid.get((bid, s), []), max_abs) for s in top_setups]
        out_rows.append(
            {
                "id": bid,
                "label": blabel,
                "muted": bid in muted_set,
                "cells": cells,
                "total": _cell(rt, max(max_abs, 1.0)),
            }
        )

    footer_cells = [_cell(col_totals.get(s, []), max_abs) for s in top_setups]
    footer = {
        "label": "TOTAL",
        "cells": footer_cells,
        "total": _cell(rows, max(abs(sum(x["_net"] for x in rows)), 1.0)),
    }
    return {
        "columns": [s.replace("_", " ") for s in top_setups],
        "rows": out_rows,
        "footer": footer,
    }


def _build_shadow_bakeoff(
    rows: List[Dict[str, Any]],
    variant_keys: Optional[Tuple[str, ...]] = None,
) -> List[Dict[str, Any]]:
    """Paired side-by-side comparison: LIVE vs active (and any legacy) shadow exit variants."""
    if not rows:
        return []
    eff_vkeys = variant_keys if variant_keys is not None else _resolve_variant_keys()

    def _stats_for_series(
        pairs: List[Tuple[str, float, float, float]]
    ) -> Tuple[int, int, float, Optional[float], float, float, float]:
        # pairs: (date, v_net, v_gb, live_net)
        n = len(pairs)
        wins = 0
        w_sum = 0.0
        l_sum = 0.0
        net = 0.0
        gb_sum = 0.0
        cum = 0.0
        peak = 0.0
        max_dd = 0.0
        for _, vn, vgb, _ in pairs:
            net += vn
            gb_sum += vgb
            if vn > 0:
                wins += 1
                w_sum += vn
            elif vn < 0:
                l_sum += abs(vn)
            cum += vn
            if cum > peak:
                peak = cum
            dd = peak - cum
            if dd > max_dd:
                max_dd = dd
        wr = (wins / n) * 100.0 if n else 0.0
        pf: Optional[float] = (w_sum / l_sum) if l_sum > 0 else (None if w_sum > 0 else 0.0)
        return n, wins, wr, pf, max_dd, gb_sum, net

    out: List[Dict[str, Any]] = []

    live_pairs = [(r["date"], r["_actual_net"], r["_actual_gb_inr"], r["_actual_net"]) for r in rows]
    ln, lw, lwr, lpf, ldd, lgb, lnet = _stats_for_series(live_pairs)
    out.append(
        {
            "variant": "LIVE",
            "is_live": True,
            "n": ln,
            "wl_s": f"{ln} ({lw}·{ln - lw})",
            "wr_s": fmt_pct(lwr, 0),
            "pf_s": fmt_pf(lpf),
            "max_dd_s": fmt_inr(-ldd) if ldd > 0 else "₹0",
            "gb_s": fmt_inr(lgb, signed=False),
            "net_s": fmt_inr(lnet),
            "net_sign": _sign(lnet),
            "delta_s": "—",
            "delta_sign": 0,
            "delta_val": 0.0,
            "beat_live_pct_s": "—",
            "day_win_pct_s": "—",
            "day_win_pct": 0.0,
            "is_legacy": False,
            "promote_ready": False,
            "verdict": "LIVE",
            "verdict_tone": "neu",
        }
    )

    active_var_keys = set(cfg.SHADOW_VARIANTS.keys())
    for vk in eff_vkeys:
        pairs: List[Tuple[str, float, float, float]] = []
        day_v: Dict[str, float] = defaultdict(float)
        day_l: Dict[str, float] = defaultdict(float)
        beats = 0
        for r in rows:
            variants_map = r["_variants"]
            vd = variants_map.get(vk)
            if not _is_valid_shadow_variant(vd):
                continue
            if vk != "V0_BASELINE" and not _is_valid_shadow_variant(variants_map.get("V0_BASELINE")):
                continue
            vn = _sf(vd.get("net_pnl_inr"))
            vr = _sf(vd.get("net_r"), r["_actual_net_r"])
            vgb = _sf(
                compute_trade_giveback(r["_mfe_r"], vr, vn, r["_one_r"]).get("giveback_net_inr")
            )
            ln_val = r["_actual_net"]
            pairs.append((r["date"], vn, vgb, ln_val))
            day_v[r["date"]] += vn
            day_l[r["date"]] += ln_val
            if vn > ln_val + 0.5:
                beats += 1

        if not pairs:
            continue
        pn, pw, pwr, ppf, pdd, pgb, pnet = _stats_for_series(pairs)
        paired_live_net = sum(x[3] for x in pairs)
        delta = pnet - paired_live_net
        beat_pct = (beats / pn) * 100.0 if pn else 0.0
        total_days = len(day_v)
        day_wins = sum(1 for d in day_v if day_v[d] >= day_l[d] - 0.5)
        day_win_pct = (day_wins / total_days) * 100.0 if total_days else 0.0
        is_legacy = vk not in active_var_keys
        promote_ready = bool((not is_legacy) and vk != "V0_BASELINE" and pn >= 15 and delta > 500 and day_win_pct >= 60.0)

        if is_legacy:
            v_lbl, v_tone = ("LEGACY", "neu")
        elif promote_ready:
            v_lbl, v_tone = ("PROMOTE", "pos")
        elif delta > 500 and day_win_pct < 60.0:
            v_lbl, v_tone = ("OUTLIER", "warn")
        elif delta < -500:
            v_lbl, v_tone = ("WORSE", "neg")
        else:
            v_lbl, v_tone = ("KEEP LIVE", "neu")

        out.append(
            {
                "variant": vk,
                "is_live": False,
                "is_legacy": is_legacy,
                "n": pn,
                "wl_s": f"{pn} ({pw}·{pn - pw})",
                "wr_s": fmt_pct(pwr, 0),
                "pf_s": fmt_pf(ppf),
                "max_dd_s": fmt_inr(-pdd) if pdd > 0 else "₹0",
                "gb_s": fmt_inr(pgb, signed=False),
                "net_s": fmt_inr(pnet),
                "net_sign": _sign(pnet),
                "delta_s": fmt_inr(delta),
                "delta_sign": _sign(delta),
                "delta_val": round(delta, 2),
                "beat_live_pct_s": f"{beat_pct:.0f}%",
                "day_win_pct_s": f"{day_win_pct:.0f}% ({day_wins}/{total_days}d)",
                "day_win_pct": round(day_win_pct, 1),
                "promote_ready": promote_ready,
                "verdict": v_lbl,
                "verdict_tone": v_tone,
            }
        )
    return out


def _active_trading_state() -> Tuple[set, set, set, set, set]:
    """Returns live SSOT sets so verdict/action cards ignore retired or already-paused items."""
    paused_syms = {str(s).upper() for s in (getattr(cfg, "PAUSED_SYMBOLS", ()) or ())}
    active_setups: set = set()
    sym_setups = getattr(cfg, "SYMBOL_ALLOWED_SETUPS", {}) or {}
    all_syms = ["CRUDEOIL", "NATGASMINI"] + [str(s).upper() for s in cfg.STOCK_UNIVERSE]
    for sym in all_syms:
        if sym in paused_syms:
            continue
        if sym in sym_setups:
            active_setups.update(str(x) for x in sym_setups[sym])
        else:
            pk = sym if sym in cfg.PROFILES else "NSE_STOCK"
            active_setups.update(str(x) for x in cfg.PROFILES[pk].allowed_setups)

    active_variants = {k for k in (getattr(cfg, "SHADOW_VARIANTS", {}) or {}).keys() if k != "V0_BASELINE"}
    live_filters: set = set()
    tracked_filters: set = set()
    base_f = dict(getattr(cfg, "FILTER_ACTION", {}) or {})
    by_prof = getattr(cfg, "FILTER_ACTION_BY_PROFILE", {}) or {}
    for pk in cfg.PROFILES.keys():
        merged = dict(base_f)
        merged.update(by_prof.get(pk) or {})
        for fk, mode in merged.items():
            m_u = str(mode).upper()
            if m_u == "LIVE":
                live_filters.add(str(fk))
                tracked_filters.add(str(fk))
            elif m_u == "SHADOW":
                tracked_filters.add(str(fk))
    return active_setups, paused_syms, active_variants, live_filters, tracked_filters


def _clean_ghost_key(tag: str) -> str:
    return str(tag or "").replace("GHOST:", "").replace("FILTER:", "").strip()


def _build_verdict_strip(
    active_rows: List[Dict[str, Any]],
    shadow_bakeoff: List[Dict[str, Any]],
    ghost_rows: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Pinned 3-card '30-Second Desk Verdict' strip: only recommends currently active items."""
    cards: List[Dict[str, Any]] = []
    live_setups, paused_syms, active_variants, live_filters, tracked_filters = _active_trading_state()

    # 1. #1 Cut / Throttle (worst active Setup or unpaused Instrument crossing kill gate)
    by_setup: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    by_sym: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in active_rows:
        if r["setup"] in live_setups:
            by_setup[r["setup"]].append(r)
        if r["symbol"].upper() not in paused_syms:
            by_sym[r["symbol"]].append(r)

    candidates: List[Tuple[float, str, str, Dict[str, Any]]] = []
    for kind, grp in (("setup", by_setup), ("symbol", by_sym)):
        for k, items in grp.items():
            st = _aggregate_group(items)
            if st["n"] >= 8 and st["net"] < -500 and (st["pf"] is not None and st["pf"] < 0.75):
                candidates.append((st["net"], kind, k, st))
    if not candidates:
        for kind, grp in (("setup", by_setup), ("symbol", by_sym)):
            for k, items in grp.items():
                st = _aggregate_group(items)
                if st["n"] >= 5 and st["net"] < -500 and (st["pf"] is not None and st["pf"] < 0.75):
                    candidates.append((st["net"], kind, k, st))

    if candidates:
        candidates.sort(key=lambda x: x[0])
        _, kind, key, st = candidates[0]
        kind_lbl = "Setup" if kind == "setup" else "Instrument"
        cards.append(
            {
                "kicker": "#1 Pause / Cut",
                "tag": "CUT",
                "tone": "neg",
                "title": f"{kind_lbl}: {key}",
                "metric": f"Saves {fmt_inr(abs(st['net']), False)}",
                "metric_tone": "neg",
                "detail": f"{st['n']} trades · WR {st['wr']:.0f}% · PF {fmt_pf(st['pf'])} · Last-10 {fmt_r(st['last10_r'])}",
                "mute_action": {"type": kind, "value": key, "label": "Simulate Mute"},
            }
        )
    else:
        cards.append(
            {
                "kicker": "#1 Pause / Cut",
                "tag": "HOLD",
                "tone": "pos",
                "title": "No Active Bleeder",
                "metric": "0 Cuts Needed",
                "metric_tone": "pos",
                "detail": "No active setup or unpaused instrument has n≥5, PF<0.75 & Net<-₹500 in current scope.",
                "mute_action": None,
            }
        )

    # 2. #1 Exit Upgrade (active SHADOW_VARIANTS only — ignores retired legacy variants)
    sh_only = [
        b for b in shadow_bakeoff
        if not b.get("is_live") and not b.get("is_legacy") and b.get("variant") in active_variants
    ]
    if sh_only:
        promotable = [b for b in sh_only if b.get("promote_ready")]
        if promotable:
            best = max(promotable, key=lambda b: b["delta_val"])
            cards.append(
                {
                    "kicker": "#1 Exit Upgrade",
                    "tag": "PROMOTE",
                    "tone": "pos",
                    "title": best["variant"],
                    "metric": f"{best['delta_s']} vs LIVE",
                    "metric_tone": "pos",
                    "detail": f"Wins {best['day_win_pct_s']} days · PF {best['pf_s']} · Max DD {best['max_dd_s']}",
                    "mute_action": None,
                }
            )
        else:
            best = max(sh_only, key=lambda b: b["delta_val"])
            if best["delta_val"] > 500:
                cards.append(
                    {
                        "kicker": "#1 Exit Upgrade",
                        "tag": "OUTLIER",
                        "tone": "warn",
                        "title": best["variant"],
                        "metric": f"{best['delta_s']} (Unproven)",
                        "metric_tone": "warn",
                        "detail": f"Day-win {best['day_win_pct_s']} (need ≥60% & n≥15) · Beat {best['beat_live_pct_s']} trades",
                        "mute_action": None,
                    }
                )
            else:
                cards.append(
                    {
                        "kicker": "#1 Exit Upgrade",
                        "tag": "KEEP LIVE",
                        "tone": "pos",
                        "title": "Live Exits Leading",
                        "metric": "No Upgrade",
                        "metric_tone": "pos",
                        "detail": f"Best active shadow ({best['variant']}) is {best['delta_s']} vs LIVE across {best['n']} trades.",
                        "mute_action": None,
                    }
                )
    else:
        cards.append(
            {
                "kicker": "#1 Exit Upgrade",
                "tag": "COLLECTING",
                "tone": "neu",
                "title": "Collecting Active Shadow Data",
                "metric": "No Upgrade Yet",
                "metric_tone": "neu",
                "detail": "Active shadow variants need paired trades in this scope before promoting.",
                "mute_action": None,
            }
        )

    # 3. #1 Filter Action (active LIVE filters for LOOSEN; active LIVE/SHADOW for KEEP SHIELD)
    choking_hi = [
        g for g in ghost_rows
        if g["verdict"] == "CHOKING" and g["n"] >= 10 and _clean_ghost_key(g["tag"]) in live_filters
    ]
    choking_any = [
        g for g in ghost_rows
        if g["verdict"] == "CHOKING" and _clean_ghost_key(g["tag"]) in live_filters
    ]
    prot = [
        g for g in ghost_rows
        if g["verdict"] == "PROTECTIVE" and _clean_ghost_key(g["tag"]) in tracked_filters
    ]
    if choking_hi or choking_any:
        g0 = (choking_hi or choking_any)[0]
        cards.append(
            {
                "kicker": "#1 Filter Action",
                "tag": "LOOSEN",
                "tone": "warn",
                "title": g0["label"],
                "metric": f"Missed {g0['tot_net_s']}",
                "metric_tone": "warn",
                "detail": f"Blocking winners · {g0['wl_s']} blocked · WR {g0['wr_s']} · Avg {g0['avg_r_s']}",
                "mute_action": None,
            }
        )
    elif prot:
        p0 = prot[0]
        cards.append(
            {
                "kicker": "#1 Filter Action",
                "tag": "KEEP SHIELD",
                "tone": "pos",
                "title": p0["label"],
                "metric": f"Saved {fmt_inr(abs(p0['tot_val']), False)}",
                "metric_tone": "pos",
                "detail": f"Protective · {p0['wl_s']} blocked · WR {p0['wr_s']} · Avg {p0['avg_r_s']}",
                "mute_action": None,
            }
        )
    else:
        cards.append(
            {
                "kicker": "#1 Filter Action",
                "tag": "COLLECTING",
                "tone": "neu",
                "title": "Active Filters Neutral",
                "metric": "No Change",
                "metric_tone": "neu",
                "detail": "No active filter crosses blocking or protective thresholds in current scope.",
                "mute_action": None,
            }
        )

    return cards


def _build_brief_md(
    today_iso: str,
    filters: Dict[str, Any],
    overall: Dict[str, Any],
    what_if: Dict[str, Any],
    verdict_strip: List[Dict[str, Any]],
) -> str:
    gb_pct = max(0.0, 100.0 - overall["capture_pct"]) if overall["peak_inr"] > 0 else 0.0
    lines = [
        f"# MCX Desk Decision Brief ({today_iso})",
        (
            f"Scope: {filters['scope'].upper()} | Lane: {filters['lane']} | "
            f"Symbol: {filters['symbol']} | Variant: {filters['variant']} | CP: {filters['checkpoint']}"
        ),
        (
            f"Net: {fmt_inr(overall['net'])} (Ex-Best: {fmt_inr(overall['net_ex_best'])}) | "
            f"PF: {fmt_pf(overall['pf'])} | WR: {fmt_pct(overall['wr'], 1)} (n={overall['n']}) | "
            f"Cap/GB: {overall['capture_pct']:.0f}%/{gb_pct:.0f}% | MaxDD: {fmt_inr(-overall['max_dd']) if overall['max_dd'] > 0 else '₹0'}"
        ),
    ]
    if what_if.get("active"):
        tags = ", ".join(t["label"] for t in what_if.get("excluded_tags") or [])
        lines.append(
            f"What-If Prune ({tags}): {what_if['baseline_net_s']} → {what_if['pruned_net_s']} "
            f"(Δ {what_if['delta_s']}, PF {what_if['baseline_pf_s']} → {what_if['pruned_pf_s']})"
        )
    for idx, c in enumerate(verdict_strip, 1):
        lines.append(
            f"{idx}. [{c['tag']}] {c['kicker']} — {c['title']}: {c['metric']} ({c['detail']})"
        )
    return "\n".join(lines)


def _build_ghost_verdicts(
    ghosts: List[Dict[str, Any]],
    scope_dates: Optional[Tuple[str, str]],
    lane: str,
    symbol: str,
    checkpoint: str,
) -> List[Dict[str, Any]]:
    grouped: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for g in ghosts:
        g_date = str(g.get("exit_ts") or g.get("entry_ts") or "")[:10]
        if scope_dates and (g_date < scope_dates[0] or g_date > scope_dates[1]):
            continue
        if lane != "ALL" and str(g.get("lane") or "").upper() != lane:
            continue
        if symbol != "ALL" and str(g.get("symbol") or "").upper() != symbol:
            continue
        g_cp = str(g.get("checkpoint") or g.get("strategy_version") or "legacy")
        if checkpoint != "ALL" and g_cp != checkpoint:
            continue
        tag = str(g.get("tag") or "UNKNOWN")
        grouped[tag].append(g)

    rows = []
    for tag, items in grouped.items():
        n = len(items)
        nets = [_sf(x.get("net_pnl_inr")) for x in items]
        rs = [_sf(x.get("net_r")) for x in items]
        tot = sum(nets)
        avg = tot / n if n else 0.0
        avg_r = sum(rs) / n if n else 0.0
        wins = sum(1 for v in nets if v > 0)
        wr = (wins / n) * 100.0 if n else 0.0
        if n < 5:
            verdict, v_tone = ("LOW SAMPLE", "neu")
        elif tot < -500 or avg_r <= -0.10:
            verdict, v_tone = ("PROTECTIVE", "pos")
        elif tot > 500 and avg_r >= 0.15:
            verdict, v_tone = ("CHOKING", "neg")
        else:
            verdict, v_tone = ("NEUTRAL", "warn")

        clean_tag = tag.replace("GHOST:", "").replace("FILTER:", "")
        meta = FILTER_DISPLAY.get(clean_tag) or FILTER_DISPLAY.get(tag)
        if isinstance(meta, dict):
            label = str(meta.get("label") or clean_tag.replace("_", " ").title())
        elif isinstance(meta, str) and meta.strip():
            label = meta.strip()
        else:
            label = clean_tag.replace("_", " ").title()
        rows.append(
            {
                "tag": tag,
                "label": label,
                "n": n,
                "wl_s": f"{n} ({wins}·{n-wins})",
                "wr_s": fmt_pct(wr, 0),
                "avg_r_s": fmt_r(avg_r),
                "avg_net_s": fmt_inr(avg),
                "tot_net_s": fmt_inr(tot),
                "tot_sign": _sign(tot),
                "tot_val": round(tot, 2),
                "verdict": verdict,
                "verdict_tone": v_tone,
            }
        )
    rows.sort(key=lambda r: (-abs(_sf(r["tot_val"])), -int(_sf(r["n"]))))
    return rows[:20]


def _build_micro_buckets(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    specs: List[Tuple[str, str, List[Tuple[str, Callable[[float], bool]]]]] = [
        (
            "Entry Spread %",
            "entry_spread_pct",
            [
                ("< 0.5%", lambda v: v < 0.5),
                ("0.5 – 1.5%", lambda v: 0.5 <= v < 1.5),
                ("1.5 – 3.0%", lambda v: 1.5 <= v < 3.0),
                ("> 3.0%", lambda v: v >= 3.0),
            ],
        ),
        (
            "Option OFI Z-Score",
            "opt_ofi_z",
            [
                ("< -0.5", lambda v: v < -0.5),
                ("-0.5 to +0.5", lambda v: -0.5 <= v < 0.5),
                ("+0.5 to +1.5", lambda v: 0.5 <= v < 1.5),
                ("> +1.5", lambda v: v >= 1.5),
            ],
        ),
        (
            "Underlying ADX(14)",
            "u_adx14",
            [
                ("< 20 (Chop)", lambda v: v < 20),
                ("20 – 30", lambda v: 20 <= v < 30),
                ("30 – 45", lambda v: 30 <= v < 45),
                ("> 45 (Extended)", lambda v: v >= 45),
            ],
        ),
        (
            "Order % of Top-5 Bid",
            "entry_order_qty_pct_of_top5_bid",
            [
                ("< 25% (Liquid)", lambda v: v < 25),
                ("25 – 75%", lambda v: 25 <= v < 75),
                ("75 – 150%", lambda v: 75 <= v < 150),
                ("> 150% (Thin)", lambda v: v >= 150),
            ],
        ),
        (
            "DTE (Trading Days)",
            "dte_days",
            [
                ("0 – 3d", lambda v: v <= 3),
                ("4 – 10d", lambda v: 4 <= v <= 10),
                ("11 – 20d", lambda v: 11 <= v <= 20),
                ("> 20d", lambda v: v > 20),
            ],
        ),
    ]

    sections = []
    for title, key, bins in specs:
        b_rows = []
        total_matched = 0
        for label, pred in bins:
            matched = []
            for r in rows:
                raw_v = r["_tel"].get(key)
                if raw_v is None:
                    continue
                fv = _sf(raw_v, float("nan"))
                if math.isfinite(fv) and pred(fv):
                    matched.append(r)
            if not matched:
                continue
            total_matched += len(matched)
            st = _aggregate_group(matched)
            b_rows.append(
                {
                    "bucket": label,
                    "n": st["n"],
                    "wr_s": fmt_pct(st["wr"], 0),
                    "avg_r_s": fmt_r(st["avg_r"]),
                    "net_s": fmt_inr(st["net"]),
                    "net_sign": _sign(st["net"]),
                    "gb_s": fmt_inr(st["giveback_inr"], signed=False),
                    "verdict": st["verdict"],
                    "verdict_tone": st["verdict_tone"],
                }
            )
        if total_matched > 0:
            sections.append({"title": title, "metric": key, "rows": b_rows})
    return sections


def _build_action_cards(
    overall: Dict[str, Any],
    setup_rows: List[Dict[str, Any]],
    exit_rows: List[Dict[str, Any]],
    ghost_rows: List[Dict[str, Any]],
    shadow_variant_totals: Dict[str, float],
) -> List[Dict[str, Any]]:
    cards: List[Dict[str, Any]] = []
    live_setups, _paused, active_variants, live_filters, tracked_filters = _active_trading_state()
    active_setups = [
        r for r in setup_rows
        if not r.get("muted") and r.get("key") in live_setups
    ]

    if active_setups:
        worst = active_setups[0]
        if worst["net_val"] < -500 and worst["n"] >= 5:
            cards.append(
                {
                    "tag": "FIX",
                    "tone": "neg",
                    "title": f"Weakest Active Setup: {worst['key']}",
                    "detail": (
                        f"{worst['net_s']} across {worst['n']} trades "
                        f"(WR {worst['wr_s']}, PF {worst['pf_s']})."
                    ),
                }
            )
        best = max(active_setups, key=lambda r: r["net_val"])
        if best["net_val"] > 500 and best["n"] >= 5:
            cards.append(
                {
                    "tag": "SCALE",
                    "tone": "pos",
                    "title": f"Top Active Setup: {best['key']}",
                    "detail": (
                        f"{best['net_s']} across {best['n']} trades "
                        f"(WR {best['wr_s']}, Exp {best['exp_s']})."
                    ),
                }
            )

    active_sh_totals = {
        k: v for k, v in (shadow_variant_totals or {}).items()
        if k in active_variants
    }
    if overall["n"] >= 5 and active_sh_totals:
        best_v, best_v_net = max(active_sh_totals.items(), key=lambda kv: kv[1])
        delta = best_v_net - overall["net"]
        if delta > 750:
            cards.append(
                {
                    "tag": "EXIT",
                    "tone": "pos",
                    "title": f"Exit Upgrade: {best_v}",
                    "detail": (
                        f"Outperforms live exits by {fmt_inr(delta)} "
                        f"({fmt_inr(best_v_net)} vs {fmt_inr(overall['net'])})."
                    ),
                }
            )

    if exit_rows:
        top_gb_exit = max(exit_rows, key=lambda r: r["gb_val"])
        if top_gb_exit["gb_val"] > 1000:
            cards.append(
                {
                    "tag": "TIGHTEN",
                    "tone": "warn",
                    "title": f"Giveback Leak: {top_gb_exit['reason']}",
                    "detail": (
                        f"{top_gb_exit['gb_s']} left on table across {top_gb_exit['n']} exits "
                        f"(Shadow Δ {top_gb_exit['shadow_delta_s']})."
                    ),
                }
            )

    choking = [
        g for g in ghost_rows
        if g["verdict"] == "CHOKING" and _clean_ghost_key(g["tag"]) in live_filters
    ]
    if choking and len(cards) < 4:
        g0 = choking[0]
        cards.append(
            {
                "tag": "FILTER",
                "tone": "warn",
                "title": f"Over-Blocking Filter: {g0['label']}",
                "detail": (
                    f"Blocked {g0['n']} trades worth {g0['tot_net_s']} "
                    f"(WR {g0['wr_s']}, Avg {g0['avg_r_s']})."
                ),
            }
        )
    elif ghost_rows and len(cards) < 4:
        prot = [
            g for g in ghost_rows
            if g["verdict"] == "PROTECTIVE" and _clean_ghost_key(g["tag"]) in tracked_filters
        ]
        if prot:
            p0 = prot[0]
            cards.append(
                {
                    "tag": "PROTECT",
                    "tone": "pos",
                    "title": f"Top Shield: {p0['label']}",
                    "detail": (
                        f"Avoided {fmt_inr(abs(p0['tot_val']), False)} in losses "
                        f"across {p0['n']} blocked setups."
                    ),
                }
            )

    if not cards:
        cards.append(
            {
                "tag": "COLLECT",
                "tone": "neu",
                "title": "Sample Gate Collecting",
                "detail": (
                    f"{overall['n']}/{SAMPLE_GATE} trades in current filter — "
                    "keep running frozen rules until sample gate clears."
                ),
            }
        )
    return cards[:4]


def _parse_csv_set(raw: str, upper: bool = False) -> List[str]:
    if not raw:
        return []
    out: List[str] = []
    seen: set = set()
    for part in str(raw).split(","):
        v = part.strip()
        if not v:
            continue
        if upper:
            v = v.upper()
        if v not in seen:
            seen.add(v)
            out.append(v)
    return out


def build_forensics_payload(
    read_jsonl_fn: Callable[[Path], List[Dict[str, Any]]],
    rdir: Path,
    *,
    scope: str = "all",
    lane: str = "ALL",
    symbol: str = "ALL",
    variant: str = "LIVE",
    checkpoint: str = "ALL",
    bucket: str = "session",
    exclude_setups: str = "",
    exclude_symbols: str = "",
    exclude_slots: str = "",
) -> Dict[str, Any]:
    raw_trades = read_jsonl_fn(rdir / "trades.jsonl")
    raw_shadows = read_jsonl_fn(rdir / "shadow_trades.jsonl")
    raw_ghosts = read_jsonl_fn(rdir / "shadow_ghosts.jsonl")

    shadow_by_id = {
        str(s.get("trade_id") or ""): s for s in raw_shadows if s.get("trade_id")
    }
    variant_keys = _resolve_variant_keys(raw_shadows)
    scope_u = (scope or "all").strip().lower()
    lane_u = (lane or "ALL").strip().upper()
    sym_u = (symbol or "ALL").strip().upper()
    variant_u = (variant or "LIVE").strip().upper()
    if variant_u != "LIVE" and variant_u not in variant_keys:
        variant_u = "LIVE"
    cp_sel = (checkpoint or "ALL").strip()
    bucket_u = "30m" if (bucket or "").strip().lower() in ("30m", "hourly", "hour") else "session"

    ex_setups_list = _parse_csv_set(exclude_setups, upper=False)
    ex_symbols_list = _parse_csv_set(exclude_symbols, upper=True)
    ex_slots_list = _parse_csv_set(exclude_slots, upper=False)
    ex_setups = set(ex_setups_list)
    ex_symbols = set(ex_symbols_list)
    ex_slots = set(ex_slots_list)

    today = clock.today_ist()
    today_iso = today.isoformat()
    scope_dates: Optional[Tuple[str, str]] = None
    if scope_u == "today":
        scope_dates = (today_iso, today_iso)
    elif scope_u == "7d":
        scope_dates = ((today - timedelta(days=6)).isoformat(), today_iso)

    all_norm = _normalize_trades(
        raw_trades, shadow_by_id, variant_u, variant_keys=variant_keys
    )

    # Scope + Lane pool drives available instruments
    lane_pool = [
        r
        for r in all_norm
        if (not scope_dates or scope_dates[0] <= r["date"] <= scope_dates[1])
        and (lane_u == "ALL" or r["lane"] == lane_u)
    ]
    sym_counts: Dict[str, Tuple[int, str]] = {}
    for r in lane_pool:
        s = r["symbol"].upper()
        prev_cnt, prev_ln = sym_counts.get(s, (0, r["lane"]))
        sym_counts[s] = (prev_cnt + 1, prev_ln)
    available_symbols = [
        {"symbol": s, "lane": ln, "count": cnt, "label": f"{s} ({cnt})"}
        for s, (cnt, ln) in sorted(
            sym_counts.items(),
            key=lambda kv: (0 if kv[1][1].startswith("MCX_") else 1, kv[0]),
        )
    ]
    if sym_u != "ALL" and sym_u not in sym_counts:
        sym_u = "ALL"

    # Available checkpoints for the dropdown & Regime table (respects scope + lane + symbol)
    cp_pool = [
        r for r in lane_pool if (sym_u == "ALL" or r["symbol"].upper() == sym_u)
    ]
    by_cp: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in cp_pool:
        by_cp[r["checkpoint"]].append(r)

    regime_rows = []
    for cp_name, items in by_cp.items():
        st = _aggregate_group(items)
        dates = sorted({x["date"] for x in items if x["date"]})
        win_str = f"{dates[0]} → {dates[-1]}" if len(dates) > 1 else (dates[0] if dates else "—")
        regime_rows.append(
            {
                "checkpoint": cp_name,
                "version": items[-1]["version"],
                "window": win_str,
                "n": st["n"],
                "wl_s": f"{st['n']} ({st['wins']}·{st['losses']})",
                "wr_s": fmt_pct(st["wr"], 0),
                "pf_s": fmt_pf(st["pf"]),
                "chg_s": fmt_inr(st["charges"], signed=False),
                "net_s": fmt_inr(st["net"]),
                "net_sign": _sign(st["net"]),
                "cap_s": fmt_pct(st["capture_pct"], 0),
                "verdict": st["verdict"],
                "verdict_tone": st["verdict_tone"],
                "active": cp_name == cp_sel,
                "_last_date": dates[-1] if dates else "",
            }
        )
    regime_rows.sort(key=lambda r: (r["_last_date"], r["n"]), reverse=True)
    for r in regime_rows:
        r.pop("_last_date", None)

    checkpoints_list = [r["checkpoint"] for r in regime_rows]

    # Baseline filtered rows (before What-If Prune)
    baseline_rows = [
        r for r in cp_pool if (cp_sel == "ALL" or r["checkpoint"] == cp_sel)
    ]
    baseline_stats = _aggregate_group(baseline_rows)

    def _row_slot_id(r: Dict[str, Any]) -> str:
        ts = r["entry_ts"] or r["exit_ts"]
        return _session_slot_for_ts(ts)[0] if bucket_u == "session" else _hour_bucket_for_ts(ts)[0]

    has_exclusions = bool(ex_setups or ex_symbols or ex_slots)
    if has_exclusions:
        filtered = [
            r
            for r in baseline_rows
            if r["setup"] not in ex_setups
            and r["symbol"].upper() not in ex_symbols
            and _row_slot_id(r) not in ex_slots
        ]
    else:
        filtered = baseline_rows

    overall = _aggregate_group(filtered)

    slot_label_map = dict(SESSION_SLOTS)
    excluded_tags: List[Dict[str, str]] = []
    for s in ex_setups_list:
        excluded_tags.append({"type": "setup", "value": s, "label": f"Setup: {s}"})
    for s in ex_symbols_list:
        excluded_tags.append({"type": "symbol", "value": s, "label": f"Sym: {s}"})
    for s in ex_slots_list:
        sl = slot_label_map.get(s, f"{s}:00")
        excluded_tags.append({"type": "slot", "value": s, "label": f"Slot: {sl}"})

    what_if_delta = overall["net"] - baseline_stats["net"]
    what_if = {
        "active": has_exclusions,
        "excluded_count": len(baseline_rows) - len(filtered),
        "remaining_n": len(filtered),
        "baseline_net_s": fmt_inr(baseline_stats["net"]),
        "baseline_pf_s": fmt_pf(baseline_stats["pf"]),
        "pruned_net_s": fmt_inr(overall["net"]),
        "pruned_net_sign": _sign(overall["net"]),
        "pruned_pf_s": fmt_pf(overall["pf"]),
        "delta_s": fmt_inr(what_if_delta),
        "delta_sign": _sign(what_if_delta),
        "excluded_tags": excluded_tags,
    }

    # Shadow exit variant totals & 5-row bake-off on active filtered trades
    shadow_variant_totals: Dict[str, float] = {}
    for vk in variant_keys:
        vals = []
        for r in filtered:
            variants_map = r["_variants"]
            vd = variants_map.get(vk)
            if not isinstance(vd, dict) or not _is_valid_shadow_variant(vd):
                continue
            if vk != "V0_BASELINE" and not _is_valid_shadow_variant(variants_map.get("V0_BASELINE")):
                continue
            vals.append(_sf(vd.get("net_pnl_inr")))
        if vals:
            shadow_variant_totals[vk] = sum(vals)

    shadow_bakeoff = _build_shadow_bakeoff(filtered, variant_keys=variant_keys)

    n = overall["n"]
    avg_chg = overall["charges"] / n if n else 0.0
    chg_pct_gross = (
        (overall["charges"] / abs(overall["gross"])) * 100.0
        if abs(overall["gross"]) > 1.0
        else 0.0
    )
    sample_ready = n >= SAMPLE_GATE

    waterfall = [
        {
            "label": f"{variant_u} Net P&L",
            "value": fmt_inr(overall["net"]),
            "sign": _sign(overall["net"]),
            "pill": "OUTLIER" if overall["is_outlier"] else None,
            "pill_tone": "warn" if overall["is_outlier"] else None,
            "sub": f"Gross {fmt_inr(overall['gross'])} · Ex-Best {fmt_inr(overall['net_ex_best'])}",
        },
        {
            "label": "Charges · Friction",
            "value": fmt_inr(overall["charges"], signed=False),
            "sign": -1 if overall["charges"] > 0 else 0,
            "tone": "warn",
            "sub": f"{fmt_inr(avg_chg, False)}/trade · {chg_pct_gross:.0f}% of |gross|",
        },
        {
            "label": "Expectancy · PF",
            "value": f"{fmt_inr(overall['exp'])} · {fmt_pf(overall['pf'])}",
            "sign": _sign(overall["exp"]),
            "sub": (
                f"Avg W {fmt_inr(overall['avg_win'], False)} · "
                f"Avg L {fmt_inr(overall['avg_loss'], False)} · Last-10 {fmt_r(overall['last10_r'])}"
            ),
        },
        {
            "label": "Win Rate · Sample Gate",
            "value": f"{fmt_pct(overall['wr'], 1)} ({n}/{SAMPLE_GATE})",
            "sign": 1 if overall["wr"] >= 50 else (-1 if n >= 5 and overall["wr"] < 40 else 0),
            "pill": "READY" if sample_ready else "COLLECTING",
            "pill_tone": "pos" if sample_ready else "warn",
            "sub": f"{overall['wins']}W · {overall['losses']}L · {overall['verdict']}",
        },
        {
            "label": "Capture vs Giveback",
            "value": f"{overall['capture_pct']:.0f}% / {max(0.0, 100.0 - overall['capture_pct']) if overall['peak_inr'] > 0 else 0.0:.0f}%",
            "sign": 1 if overall["capture_pct"] >= 60 else (-1 if n >= 5 and overall["capture_pct"] < 40 else 0),
            "bar_pct": round(overall["capture_pct"], 1),
            "gb_pct": round(max(0.0, 100.0 - overall["capture_pct"]) if overall["peak_inr"] > 0 else 0.0, 1),
            "sub": f"GB {fmt_inr(overall['giveback_inr'], False)} · Peak {fmt_inr(overall['peak_inr'], False)} · {overall['g2r']} G→R",
        },
        {
            "label": "Realized Max DD",
            "value": fmt_inr(-overall["max_dd"]) if overall["max_dd"] > 0 else "₹0",
            "sign": -1 if overall["max_dd"] > 0 else 0,
            "sub": (
                f"Avg Hold {fmt_hold(overall['avg_hold_sec'])} · "
                f"Avg Spread {fmt_pct(overall['avg_spread_pct'], 2)}"
            ),
        },
    ]

    # Setups & Symbols leaderboards use baseline_rows so muted items remain visible & toggleable
    by_setup: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    by_symbol: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in baseline_rows:
        by_setup[r["setup"]].append(r)
        by_symbol[f"{r['symbol']}::{r['lane']}"].append(r)

    setup_rows = [
        _format_leaderboard_row(
            k, f"{len({x['symbol'] for x in v})} syms", _aggregate_group(v), muted=(k in ex_setups)
        )
        for k, v in by_setup.items()
    ]
    setup_rows.sort(key=lambda r: (r["net_val"], -r["n"]))

    symbol_rows = []
    for k, v in by_symbol.items():
        sym, ln = k.split("::", 1)
        symbol_rows.append(
            _format_leaderboard_row(
                sym, ln.replace("_", " "), _aggregate_group(v), muted=(sym.upper() in ex_symbols)
            )
        )
    symbol_rows.sort(key=lambda r: (r["net_val"], -r["n"]))

    # Exit-Reason Attribution & Top Givebacks reflect active (possibly pruned) trades
    by_exit: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in filtered:
        by_exit[r["_exit_reason"]].append(r)

    exit_rows = []
    for rsn, items in by_exit.items():
        st = _aggregate_group(items)
        exit_rows.append(
            {
                "reason": rsn,
                "n": st["n"],
                "wl_s": f"{st['n']} ({st['wins']}·{st['losses']})",
                "wr_s": fmt_pct(st["wr"], 0),
                "net_s": fmt_inr(st["net"]),
                "net_sign": _sign(st["net"]),
                "net_val": round(st["net"], 2),
                "gb_s": fmt_inr(st["giveback_inr"], signed=False),
                "gb_val": round(st["giveback_inr"], 2),
                "cap_s": fmt_pct(st["capture_pct"], 0),
                "hold_s": fmt_hold(st["avg_hold_sec"]),
                "shadow_delta_s": fmt_inr(st["shadow_best_delta"]),
                "shadow_delta_sign": _sign(st["shadow_best_delta"]),
            }
        )
    exit_rows.sort(key=lambda r: (-r["gb_val"], r["net_val"]))

    gb_trades = sorted(
        [r for r in filtered if r["_gb_inr"] > 50],
        key=lambda r: -r["_gb_inr"],
    )[:10]
    top_givebacks = [
        {
            "trade_id": r["trade_id"],
            "date": r["date"],
            "symbol": r["symbol"],
            "setup": r["setup"],
            "peak_s": fmt_inr(r["_peak_inr"], signed=False),
            "exit_s": fmt_inr(r["_net"]),
            "exit_sign": _sign(r["_net"]),
            "gb_s": fmt_inr(r["_gb_inr"], signed=False),
            "exit_reason": r["_exit_reason"],
            "hold_s": fmt_hold(r["_hold_sec"]),
        }
        for r in gb_trades
    ]

    ghost_rows = _build_ghost_verdicts(raw_ghosts, scope_dates, lane_u, sym_u, cp_sel)
    heatmap = _build_heatmap(baseline_rows, bucket_u, muted_slots=ex_slots)
    verdict_strip = _build_verdict_strip(filtered, shadow_bakeoff, ghost_rows)
    actions = _build_action_cards(
        overall, setup_rows, exit_rows, ghost_rows, shadow_variant_totals
    )
    micro_buckets = _build_micro_buckets(filtered)

    filters_obj = {
        "scope": scope_u,
        "lane": lane_u,
        "symbol": sym_u,
        "symbols": available_symbols,
        "variant": variant_u,
        "checkpoint": cp_sel,
        "bucket": bucket_u,
        "checkpoints": checkpoints_list,
        "variants": ["LIVE", *variant_keys],
        "total_trades": n,
        "baseline_trades": len(baseline_rows),
        "active_checkpoint": cfg.STRATEGY_CHECKPOINT,
        "exclude_setups": ex_setups_list,
        "exclude_symbols": ex_symbols_list,
        "exclude_slots": ex_slots_list,
    }
    brief_md = _build_brief_md(today_iso, filters_obj, overall, what_if, verdict_strip)

    return {
        "filters": filters_obj,
        "brief_md": brief_md,
        "overview": {
            "verdict_strip": verdict_strip,
            "what_if": what_if,
            "waterfall": waterfall,
            "heatmap": heatmap,
            "actions": actions,
        },
        "setups": {
            "by_setup": setup_rows,
            "by_symbol": symbol_rows,
        },
        "leaks": {
            "shadow_bakeoff": shadow_bakeoff,
            "exits": exit_rows,
            "givebacks": top_givebacks,
            "ghosts": ghost_rows,
        },
        "regimes": {
            "checkpoints": regime_rows,
            "micro": micro_buckets,
        },
    }
