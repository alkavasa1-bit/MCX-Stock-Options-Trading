"""V5.1 Phase 3 Offline Evaluator, Rank-IC Miner & Statistically Powered Promotion Gate.

Read-only pure-stdlib analyzer for `shadow_micro_trades.jsonl` (with optional
recorded-tick `+15s` fill-delay replay from `$TITANIUM_DATA_DIR/ticks/` and baseline
`trades.jsonl` A/B comparison). Writes `trial_ledger.jsonl` / `graveyard.jsonl` ONLY
when `--write-ledger` is explicitly passed.

Fixes the V5.0 draft's statistical traps:
- Pools by lane (`n >= 60`) for statistical power; treats per-symbol `n >= 20` as a
  churn/execution veto only (not proof of edge).
- Uses non-exploding `fee_drag_pct = total_charges / gross_winning_pnl * 100.0`.
- Enforces explicit `1.5x` / `2.0x` slippage stress, leave-top-2-out & top-1 share
  outlier checks, chronological half-split sign stability, seeded bootstrap CI, and
  Spearman rank-IC half-split stability across micro & baseline context features.
- Never fabricates `+15s` fill-delay prices when recorded `.jsonl.gz` ticks are absent.
"""

from __future__ import annotations

import argparse
import gzip
import json
import logging
import math
import random
import statistics
import sys
from bisect import bisect_left
from collections import defaultdict
from collections.abc import Callable, Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

from core import clock
from core import config as cfg
from core.io_utils import append_jsonl_locked, read_jsonl

log = logging.getLogger("shadow.phase3_evaluator")

LANE_MIN_TRADES_DEFAULT = 60
SYMBOL_MIN_TRADES_DEFAULT = 20
MAX_FEE_DRAG_PCT_DEFAULT = 25.0
MAX_TOP1_SHARE_PCT_DEFAULT = 50.0
MIN_BOOT_PROB_POS_DEFAULT = 80.0
BOOTSTRAP_DRAWS_DEFAULT = 5000
BOOTSTRAP_SEED_DEFAULT = 42

MICRO_FEATURES: tuple[str, ...] = (
    "opt_ofi_z",
    "opt_ofi_180s",
    "opt_tape_delta_15s",
    "opt_tape_delta_60s",
    "opt_tape_delta_180s",
    "opt_cvd_delta_180s",
    "opt_top3_flow_ratio",
    "opt_micro_skew",
    "u_ofi_z",
    "strike_score_v5",
    "fee_drag_pct_1r",
)

CONTEXT_FEATURES: tuple[str, ...] = (
    "ctx_er_13",
    "ctx_adx14",
    "ctx_vwap_dist_atr",
)


def _sf(val: Any, default: float | None = None) -> float | None:
    if val is None or isinstance(val, bool):
        return default
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def _parse_detail(raw_detail: Any) -> dict[str, Any]:
    if isinstance(raw_detail, dict):
        return dict(raw_detail)
    if not isinstance(raw_detail, str) or not raw_detail.strip():
        return {}
    try:
        obj = json.loads(raw_detail)
        return obj if isinstance(obj, dict) else {}
    except (TypeError, ValueError):
        return {}


def _average_ranks(values: list[float]) -> list[float]:
    """Assigns 1-based average ranks with exact tie handling."""
    n = len(values)
    order = sorted(range(n), key=lambda i: values[i])
    ranks = [0.0] * n
    i = 0
    while i < n:
        j = i
        while j + 1 < n and values[order[j + 1]] == values[order[i]]:
            j += 1
        avg_r = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = avg_r
        i = j + 1
    return ranks


def spearman_rank_ic(xs: list[float], ys: list[float]) -> float | None:
    """Pure-stdlib Spearman rank correlation with tie handling; None if degenerate."""
    if len(xs) != len(ys) or len(xs) < 5:
        return None
    rx = _average_ranks(xs)
    ry = _average_ranks(ys)
    mx = sum(rx) / len(rx)
    my = sum(ry) / len(ry)
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    dx = sum((a - mx) ** 2 for a in rx)
    dy = sum((b - my) ** 2 for b in ry)
    denom = math.sqrt(dx * dy)
    if denom <= 1e-12:
        return None
    return round(num / denom, 4)


def bootstrap_expectancy(
    values: Iterable[float],
    *,
    n_boot: int = BOOTSTRAP_DRAWS_DEFAULT,
    seed: int = BOOTSTRAP_SEED_DEFAULT,
) -> dict[str, Any]:
    """Deterministic percentile bootstrap over finite trade R-multiples."""
    vals = [
        float(x)
        for x in values
        if isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(float(x))
    ]
    n = len(vals)
    if n == 0:
        return {
            "n": 0,
            "mean_r": 0.0,
            "se_r": 0.0,
            "ci95_half_width_r": 0.0,
            "p05": 0.0,
            "p50": 0.0,
            "p95": 0.0,
            "prob_pos_pct": 0.0,
        }
    mean_r = sum(vals) / n
    if n == 1:
        v = round(mean_r, 4)
        return {
            "n": 1,
            "mean_r": v,
            "se_r": 0.0,
            "ci95_half_width_r": 0.0,
            "p05": v,
            "p50": v,
            "p95": v,
            "prob_pos_pct": 100.0 if mean_r > 0.0 else 0.0,
        }
    std_r = statistics.stdev(vals)
    se_r = std_r / math.sqrt(n)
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

    def _pct(p: float) -> float:
        idx = min(draws - 1, max(0, round((p / 100.0) * (draws - 1))))
        return round(means[idx], 4)

    return {
        "n": n,
        "mean_r": round(mean_r, 4),
        "se_r": round(se_r, 4),
        "ci95_half_width_r": round(1.96 * se_r, 4),
        "p05": _pct(5.0),
        "p50": _pct(50.0),
        "p95": _pct(95.0),
        "prob_pos_pct": round((pos_cnt / draws) * 100.0, 1),
    }


def _infer_tick_size(rec: dict[str, Any]) -> float:
    raw = _sf(rec.get("tick_size"))
    if raw is not None and raw > 0.0:
        return raw
    sym = str(rec.get("symbol") or "").upper()
    return 0.10 if sym == "CRUDEOIL" else 0.05


def _infer_total_units(rec: dict[str, Any]) -> int:
    lots = max(1, int(_sf(rec.get("lots"), 1.0) or 1))
    lot_size = int(_sf(rec.get("lot_size"), 0.0) or 0)
    if lot_size > 0:
        return lots * lot_size
    units = int(_sf(rec.get("total_units"), 0.0) or 0)
    if units > 0:
        return units
    gross = _sf(rec.get("gross_pnl_inr"), 0.0) or 0.0
    ef = _sf(rec.get("entry_fill"), 0.0) or 0.0
    xf = _sf(rec.get("exit_fill"), 0.0) or 0.0
    diff = xf - ef
    if abs(diff) > 1e-6 and abs(gross) > 0.0:
        inferred = round(abs(gross / diff))
        if inferred > 0:
            return int(inferred)
    return lots


def _normalize_row(raw: dict[str, Any], *, source: str = "MICRO") -> dict[str, Any] | None:
    net_r = _sf(raw.get("net_r"))
    net_pnl = _sf(raw.get("net_pnl_inr"))
    if net_r is None or net_pnl is None:
        return None
    gross_pnl = _sf(raw.get("gross_pnl_inr"), net_pnl) or 0.0
    charges = _sf(raw.get("charges_inr"), max(0.0, gross_pnl - net_pnl)) or 0.0
    entry_ts = str(raw.get("entry_ts") or raw.get("entry_time") or "")
    exit_ts = str(raw.get("exit_ts") or raw.get("exit_time") or entry_ts)
    day_iso = (exit_ts or entry_ts)[:10]
    detail = _parse_detail(raw.get("detail"))
    raw_telem = raw.get("entry_telemetry")
    entry_telem: dict[str, Any] = raw_telem if isinstance(raw_telem, dict) else {}
    features = {**entry_telem, **detail}
    exit_rsn = str(raw.get("exit_reason") or "")
    setup = str(raw.get("setup_reason") or raw.get("tag") or "UNKNOWN")
    if setup.startswith("MICRO:"):
        parts = setup.split(":")
        setup = parts[1] if len(parts) >= 2 else setup
    units = _infer_total_units(raw)
    tick = _infer_tick_size(raw)
    opt_risk_pts = _sf(raw.get("opt_risk_pts"), _sf(raw.get("initial_opt_risk_pts"), 0.0)) or 0.0
    one_r_inr = opt_risk_pts * units if (opt_risk_pts > 0.0 and units > 0) else 0.0
    if one_r_inr <= 0.0 and abs(net_r) > 1e-4:
        one_r_inr = abs(net_pnl / net_r)

    return {
        "source": source,
        "id": str(raw.get("shadow_id") or raw.get("trade_id") or ""),
        "symbol": str(raw.get("symbol") or "").upper(),
        "lane": str(raw.get("lane") or ""),
        "setup": setup,
        "side": str(raw.get("side") or ""),
        "contract_key": str(raw.get("contract_key") or ""),
        "entry_ts": entry_ts,
        "exit_ts": exit_ts,
        "day": day_iso,
        "checkpoint": str(raw.get("checkpoint") or ""),
        "entry_fill": _sf(raw.get("entry_fill"), 0.0) or 0.0,
        "exit_fill": _sf(raw.get("exit_fill"), 0.0) or 0.0,
        "exit_reason": exit_rsn,
        "units": units,
        "tick_size": tick,
        "one_r_inr": max(1.0, one_r_inr),
        "gross_pnl_inr": gross_pnl,
        "charges_inr": max(0.0, charges),
        "net_pnl_inr": net_pnl,
        "net_r": net_r,
        "mfe_r": _sf(raw.get("mfe_r"), 0.0) or 0.0,
        "mae_r": _sf(raw.get("mae_r"), 0.0) or 0.0,
        "features": features,
    }


def load_normalized_records(
    path: Path,
    *,
    source: str = "MICRO",
    since: str | None = None,
    until: str | None = None,
    checkpoint: str | None = None,
) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for raw in read_jsonl(path, dict_only=True):
        if raw.get("exit_mark_source") == "STALE_LAST_KNOWN":
            continue
        row = _normalize_row(raw, source=source)
        if row is None:
            continue
        if since and row["day"] < since:
            continue
        if until and row["day"] > until:
            continue
        if checkpoint and row["checkpoint"] != checkpoint:
            continue
        out.append(row)
    out.sort(key=lambda r: (r["exit_ts"], r["entry_ts"], r["id"]))
    return out


def _extra_slippage_inr(row: dict[str, Any], mult: float) -> float:
    """Incremental slippage beyond 1 entry + 2 SL / 1 target exit tick already baked in."""
    if mult <= 1.0:
        return 0.0
    entry_ticks = max(0, int(getattr(cfg, "PAPER_SLIPPAGE_TICKS_ENTRY", 1)))
    if row["exit_reason"] == "EXIT_RUNG3_TARGET":
        exit_ticks = max(0, int(getattr(cfg, "PAPER_SLIPPAGE_TICKS_EXIT_TARGET", 1)))
    else:
        exit_ticks = max(0, int(getattr(cfg, "PAPER_SLIPPAGE_TICKS_EXIT_SL", 2)))
    return (mult - 1.0) * float(entry_ticks + exit_ticks) * row["tick_size"] * row["units"]


def _load_tick_ask_index(
    ticks_dir: Path, day_iso: str, symbol: str
) -> dict[str, tuple[list[float], list[float]]]:
    """Loads and sorts non-snapshot ask quotes once per (day_iso, symbol) archive."""
    fp = ticks_dir / day_iso / f"{symbol}.jsonl.gz"
    if not fp.is_file():
        return {}
    buckets: dict[str, list[tuple[float, float]]] = defaultdict(list)
    try:
        with gzip.open(fp, "rt", encoding="utf-8") as gz:
            for line in gz:
                if not line.strip():
                    continue
                rec = json.loads(line)
                if rec.get("sn"):
                    continue
                k = str(rec.get("k") or "")
                ts_raw = rec.get("t")
                ask = _sf(rec.get("a"), 0.0) or 0.0
                if not k or not ts_raw or ask <= 0.0:
                    continue
                dt = clock.to_ist(datetime.fromisoformat(ts_raw))
                buckets[k].append((dt.timestamp(), ask))
    except (OSError, gzip.BadGzipFile, json.JSONDecodeError, ValueError, TypeError) as exc:
        log.debug("Failed reading tick archive %s: %s", fp, exc)
        return {}
    index: dict[str, tuple[list[float], list[float]]] = {}
    for k, pts in buckets.items():
        pts.sort(key=lambda item: item[0])
        index[k] = ([p[0] for p in pts], [p[1] for p in pts])
    return index


def lookup_tick_ask_after(
    ticks_dir: Path,
    day_iso: str,
    symbol: str,
    contract_key: str,
    target_ts: datetime,
    *,
    max_window_sec: float = 60.0,
    _index_cache: dict[tuple[str, str], dict[str, tuple[list[float], list[float]]]] | None = None,
) -> float | None:
    """Looks up first non-snapshot ask quote >= target_ts within max_window_sec."""
    if not contract_key:
        return None
    cache_key = (day_iso, symbol)
    if _index_cache is not None:
        if cache_key not in _index_cache:
            _index_cache[cache_key] = _load_tick_ask_index(ticks_dir, day_iso, symbol)
        sym_idx = _index_cache[cache_key]
    else:
        sym_idx = _load_tick_ask_index(ticks_dir, day_iso, symbol)
    series = sym_idx.get(contract_key)
    if not series:
        return None
    ts_list, ask_list = series
    target_s = target_ts.timestamp()
    pos = bisect_left(ts_list, target_s)
    if pos < len(ts_list) and (ts_list[pos] - target_s) <= max_window_sec:
        return ask_list[pos]
    return None


def compute_delay_stress(
    rows: list[dict[str, Any]],
    ticks_dir: Path,
    *,
    delay_sec: float = 15.0,
    max_window_sec: float = 60.0,
) -> dict[str, Any]:
    """Evaluates real recorded-tick fill delay (+15s) with matching entry slippage;
    never fabricates missing ticks.
    """
    if not rows or not ticks_dir.is_dir():
        return {
            "mode": "UNAVAILABLE_NO_TICKS",
            "matched": 0,
            "total": len(rows),
            "delay_delta_inr": None,
            "stressed_net_pnl_inr": None,
        }
    matched = 0
    total_delta = 0.0
    entry_slip_ticks = max(0, int(getattr(cfg, "PAPER_SLIPPAGE_TICKS_ENTRY", 1)))
    idx_cache: dict[tuple[str, str], dict[str, tuple[list[float], list[float]]]] = {}
    for r in rows:
        if not r["entry_ts"] or not r["contract_key"]:
            continue
        try:
            ent_dt = clock.to_ist(datetime.fromisoformat(r["entry_ts"]))
        except ValueError as exc:
            log.debug("Skipping row with invalid entry_ts %r: %s", r["entry_ts"], exc)
            continue
        target_dt = datetime.fromtimestamp(ent_dt.timestamp() + float(delay_sec), clock.IST)
        delayed_ask = lookup_tick_ask_after(
            ticks_dir,
            ent_dt.date().isoformat(),
            r["symbol"],
            r["contract_key"],
            target_dt,
            max_window_sec=max_window_sec,
            _index_cache=idx_cache,
        )
        if delayed_ask is None:
            continue
        matched += 1
        tick_sz = float(r.get("tick_size") or 0.0)
        delayed_fill = delayed_ask + (entry_slip_ticks * tick_sz)
        # Worse entry price (higher fill) reduces PnL; better entry improves PnL
        total_delta += (r["entry_fill"] - delayed_fill) * r["units"]
    if matched == 0:
        return {
            "mode": "UNAVAILABLE_NO_MATCHED_TICKS",
            "matched": 0,
            "total": len(rows),
            "delay_delta_inr": None,
            "stressed_net_pnl_inr": None,
        }
    base_net = sum(r["net_pnl_inr"] for r in rows)
    return {
        "mode": "TICK_REPLAY",
        "matched": matched,
        "total": len(rows),
        "delay_delta_inr": round(total_delta, 2),
        "stressed_net_pnl_inr": round(base_net + total_delta, 2),
    }


def compute_feature_rank_ics(
    rows: list[dict[str, Any]],
    features: Iterable[str] = MICRO_FEATURES + CONTEXT_FEATURES,
) -> dict[str, dict[str, Any]]:
    """Computes full-sample Spearman rank-IC and chronological half-split sign stability."""
    ordered = sorted(rows, key=lambda r: (r["exit_ts"], r["entry_ts"], r["id"]))
    mid = len(ordered) // 2
    out: dict[str, dict[str, Any]] = {}
    for fname in features:
        pairs: list[tuple[float, float, int]] = []
        for idx, r in enumerate(ordered):
            fv = _sf(r["features"].get(fname))
            if fv is not None:
                pairs.append((fv, r["net_r"], 0 if idx < mid else 1))
        if len(pairs) < 5:
            out[fname] = {"n": len(pairs), "ic": None, "h1_ic": None, "h2_ic": None, "sign_stable": None}
            continue
        full_ic = spearman_rank_ic([p[0] for p in pairs], [p[1] for p in pairs])
        h1 = [p for p in pairs if p[2] == 0]
        h2 = [p for p in pairs if p[2] == 1]
        h1_ic = spearman_rank_ic([p[0] for p in h1], [p[1] for p in h1]) if len(h1) >= 5 else None
        h2_ic = spearman_rank_ic([p[0] for p in h2], [p[1] for p in h2]) if len(h2) >= 5 else None
        stable: bool | None = None
        if h1_ic is not None and h2_ic is not None and h1_ic != 0.0 and h2_ic != 0.0:
            stable = (h1_ic > 0.0) == (h2_ic > 0.0)
        out[fname] = {
            "n": len(pairs),
            "ic": full_ic,
            "h1_ic": h1_ic,
            "h2_ic": h2_ic,
            "sign_stable": stable,
        }
    return out


def compute_er13_regimes(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Breaks down MicroEngine performance across read-only ctx_er_13 regimes."""
    buckets: dict[str, list[dict[str, Any]]] = {
        "chop_lt_025": [],
        "mid_025_040": [],
        "trend_ge_040": [],
        "unknown": [],
    }
    for r in rows:
        er = _sf(r["features"].get("ctx_er_13"))
        if er is None:
            buckets["unknown"].append(r)
        elif er < 0.25:
            buckets["chop_lt_025"].append(r)
        elif er < 0.40:
            buckets["mid_025_040"].append(r)
        else:
            buckets["trend_ge_040"].append(r)
    out: dict[str, dict[str, Any]] = {}
    for key, grp in buckets.items():
        if not grp:
            out[key] = {"n": 0, "net_pnl_inr": 0.0, "mean_r": 0.0}
            continue
        out[key] = {
            "n": len(grp),
            "net_pnl_inr": round(sum(x["net_pnl_inr"] for x in grp), 2),
            "mean_r": round(sum(x["net_r"] for x in grp) / len(grp), 4),
        }
    return out


def evaluate_group(
    group_name: str,
    rows: list[dict[str, Any]],
    *,
    min_n: int,
    max_fee_drag_pct: float = MAX_FEE_DRAG_PCT_DEFAULT,
    max_top1_share_pct: float = MAX_TOP1_SHARE_PCT_DEFAULT,
    min_boot_prob_pos: float = MIN_BOOT_PROB_POS_DEFAULT,
    slippage_mult: float = 1.5,
    ticks_dir: Path | None = None,
    delay_sec: float = 15.0,
    replay_ticks: bool = False,
) -> dict[str, Any]:
    """Evaluates one slice against the full V5.1 Hostile Kill Matrix."""
    ordered = sorted(rows, key=lambda r: (r["exit_ts"], r["entry_ts"], r["id"]))
    n = len(ordered)
    gross_pnl = round(sum(r["gross_pnl_inr"] for r in ordered), 2)
    gross_win = sum(r["gross_pnl_inr"] for r in ordered if r["gross_pnl_inr"] > 0.0)
    charges = round(sum(r["charges_inr"] for r in ordered), 2)
    net_pnl = round(sum(r["net_pnl_inr"] for r in ordered), 2)
    wins = sum(1 for r in ordered if r["net_pnl_inr"] > 0.0)
    win_rate_pct = round((wins / n) * 100.0, 1) if n > 0 else 0.0

    # Non-exploding fee drag (matches execution/risk_manager.py:130)
    if gross_win > 0.0:
        fee_drag_pct = round((charges / gross_win) * 100.0, 2)
    elif charges > 0.0:
        fee_drag_pct = 100.0
    else:
        fee_drag_pct = 0.0

    extra_1_5 = sum(_extra_slippage_inr(r, slippage_mult) for r in ordered)
    extra_2_0 = sum(_extra_slippage_inr(r, 2.0) for r in ordered)
    stressed_1_5_net = round(net_pnl - extra_1_5, 2)
    stressed_2_0_net = round(net_pnl - extra_2_0, 2)
    stressed_1_5_mean_r = (
        round(
            sum((r["net_pnl_inr"] - _extra_slippage_inr(r, slippage_mult)) / r["one_r_inr"] for r in ordered) / n,
            4,
        )
        if n > 0
        else 0.0
    )

    # Outlier dependence
    sorted_pnl = sorted((r["net_pnl_inr"] for r in ordered), reverse=True)
    top1_pnl = sorted_pnl[0] if sorted_pnl else 0.0
    top1_share_pct = round((top1_pnl / net_pnl) * 100.0, 2) if net_pnl > 0.0 else None
    ex_top2_rows = sorted(ordered, key=lambda r: r["net_pnl_inr"], reverse=True)[2:] if n >= 5 else []
    ex_top2_net = round(sum(r["net_pnl_inr"] for r in ex_top2_rows), 2) if ex_top2_rows else None
    ex_top2_mean_r = (
        round(sum(r["net_r"] for r in ex_top2_rows) / len(ex_top2_rows), 4)
        if ex_top2_rows
        else None
    )

    # Chronological half-split sign stability
    h1_mean_r: float | None = None
    h2_mean_r: float | None = None
    half_split_pass: bool | None = None
    if n >= 10:
        mid = n // 2
        h1_mean_r = round(sum(r["net_r"] for r in ordered[:mid]) / mid, 4)
        h2_mean_r = round(sum(r["net_r"] for r in ordered[mid:]) / (n - mid), 4)
        half_split_pass = (h1_mean_r > 0.0) and (h2_mean_r > 0.0)

    boot = bootstrap_expectancy(r["net_r"] for r in ordered)
    delay_info = (
        compute_delay_stress(ordered, ticks_dir, delay_sec=delay_sec)
        if (replay_ticks and ticks_dir is not None)
        else {"mode": "SKIPPED", "matched": 0, "total": n, "delay_delta_inr": None, "stressed_net_pnl_inr": None}
    )

    kill_reasons: list[str] = []
    if n >= min_n:
        if net_pnl <= 0.0 or boot["mean_r"] <= 0.0:
            kill_reasons.append("NEGATIVE_EXPECTANCY")
        if fee_drag_pct > max_fee_drag_pct:
            kill_reasons.append("CHURN_BLEED")
        if stressed_1_5_net <= 0.0 or stressed_1_5_mean_r <= 0.0:
            kill_reasons.append("SLIPPAGE_1_5X_FLIP")
        if top1_share_pct is not None and top1_share_pct > max_top1_share_pct:
            kill_reasons.append("OUTLIER_TOP1_SHARE")
        if ex_top2_mean_r is not None and ex_top2_mean_r <= 0.0:
            kill_reasons.append("OUTLIER_EX_TOP2_NONPOS")
        if half_split_pass is False:
            kill_reasons.append("HALF_SPLIT_UNSTABLE")
        if (
            delay_info["mode"] == "TICK_REPLAY"
            and delay_info["stressed_net_pnl_inr"] is not None
            and delay_info["stressed_net_pnl_inr"] <= 0.0
        ):
            kill_reasons.append("DELAY_15S_FLIP")

    if n < min_n:
        verdict = "HOLD_INSUFFICIENT_SAMPLE"
    elif kill_reasons:
        verdict = "KILL"
    elif boot["prob_pos_pct"] >= min_boot_prob_pos:
        verdict = "PASS_PROMOTE"
    else:
        verdict = "HOLD_MARGINAL"

    return {
        "group": group_name,
        "n": n,
        "min_n": min_n,
        "verdict": verdict,
        "kill_reasons": kill_reasons,
        "wins": wins,
        "win_rate_pct": win_rate_pct,
        "gross_pnl_inr": gross_pnl,
        "charges_inr": charges,
        "net_pnl_inr": net_pnl,
        "fee_drag_pct": fee_drag_pct,
        "slippage_1_5x_net_inr": stressed_1_5_net,
        "slippage_1_5x_mean_r": stressed_1_5_mean_r,
        "slippage_2_0x_net_inr": stressed_2_0_net,
        "top1_share_pct": top1_share_pct,
        "ex_top2_net_inr": ex_top2_net,
        "ex_top2_mean_r": ex_top2_mean_r,
        "h1_mean_r": h1_mean_r,
        "h2_mean_r": h2_mean_r,
        "half_split_pass": half_split_pass,
        "bootstrap": boot,
        "delay_stress": delay_info,
        "er13_regimes": compute_er13_regimes(ordered),
    }


def _group_by(
    rows: list[dict[str, Any]], key_fn: Callable[[dict[str, Any]], str]
) -> dict[str, list[dict[str, Any]]]:
    buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        buckets[key_fn(r)].append(r)
    return dict(sorted(buckets.items()))


def run_phase3_evaluation(
    reports_dir: Path | None = None,
    *,
    ticks_dir: Path | None = None,
    since: str | None = None,
    until: str | None = None,
    checkpoint: str | None = None,
    lane_min_n: int = LANE_MIN_TRADES_DEFAULT,
    symbol_min_n: int = SYMBOL_MIN_TRADES_DEFAULT,
    slippage_mult: float = 1.5,
    delay_sec: float = 15.0,
    replay_ticks: bool = False,
    compare_baseline: bool = False,
    write_ledger: bool = False,
) -> dict[str, Any]:
    """Runs the full read-only Phase 3 evaluation over `shadow_micro_trades.jsonl`."""
    rdir = Path(reports_dir) if reports_dir is not None else cfg.REPORTS_DIR
    tdir = Path(ticks_dir) if ticks_dir is not None else (cfg.DATA_DIR / "ticks")
    micro_path = rdir / "shadow_micro_trades.jsonl"
    micro_rows = load_normalized_records(
        micro_path, source="MICRO", since=since, until=until, checkpoint=checkpoint
    )

    def _eval(name: str, grp: list[dict[str, Any]], min_n: int) -> dict[str, Any]:
        return evaluate_group(
            name,
            grp,
            min_n=min_n,
            slippage_mult=slippage_mult,
            ticks_dir=tdir,
            delay_sec=delay_sec,
            replay_ticks=replay_ticks,
        )

    lane_cartridge = {
        k: _eval(k, grp, lane_min_n)
        for k, grp in _group_by(micro_rows, lambda r: f"{r['lane']}|{r['setup']}").items()
    }
    by_cartridge = {
        k: _eval(k, grp, lane_min_n)
        for k, grp in _group_by(micro_rows, lambda r: r["setup"]).items()
    }
    by_symbol_cartridge = {
        k: _eval(k, grp, symbol_min_n)
        for k, grp in _group_by(micro_rows, lambda r: f"{r['symbol']}|{r['setup']}").items()
    }

    report: dict[str, Any] = {
        "generated_at": clock.now_ist().isoformat(),
        "micro_file": str(micro_path),
        "total_micro_trades": len(micro_rows),
        "filters": {
            "since": since,
            "until": until,
            "checkpoint": checkpoint,
            "lane_min_n": lane_min_n,
            "symbol_min_n": symbol_min_n,
            "slippage_mult": slippage_mult,
            "delay_sec": delay_sec,
            "replay_ticks": replay_ticks,
        },
        "lane_cartridge_gates": lane_cartridge,
        "cartridge_summary": by_cartridge,
        "symbol_cartridge_veto": by_symbol_cartridge,
        "rank_ic": compute_feature_rank_ics(micro_rows),
        "er13_regimes_all": compute_er13_regimes(micro_rows),
    }

    if compare_baseline:
        base_rows = load_normalized_records(
            rdir / "trades.jsonl",
            source="BASELINE_V49",
            since=since,
            until=until,
            checkpoint=checkpoint,
        )
        report["baseline_comparison"] = {
            "baseline_all": _eval("BASELINE_V49|ALL", base_rows, lane_min_n),
            "micro_all": _eval("MICRO_V5|ALL", micro_rows, lane_min_n),
        }

    if write_ledger:
        ts_now = report["generated_at"]
        ledger_path = rdir / "trial_ledger.jsonl"
        graveyard_path = rdir / "graveyard.jsonl"
        append_jsonl_locked(
            ledger_path,
            {
                "ts": ts_now,
                "total_micro_trades": len(micro_rows),
                "filters": report["filters"],
                "lane_cartridge_verdicts": {
                    k: {"n": v["n"], "verdict": v["verdict"], "kill_reasons": v["kill_reasons"]}
                    for k, v in lane_cartridge.items()
                },
            },
        )
        for k, res in {**lane_cartridge, **by_symbol_cartridge}.items():
            if res["verdict"] == "KILL":
                append_jsonl_locked(
                    graveyard_path,
                    {
                        "ts": ts_now,
                        "group": k,
                        "n": res["n"],
                        "net_pnl_inr": res["net_pnl_inr"],
                        "fee_drag_pct": res["fee_drag_pct"],
                        "kill_reasons": res["kill_reasons"],
                    },
                )

    return report


def _format_text_report(report: dict[str, Any]) -> str:
    lines: list[str] = [
        f"=== V5.1 Phase 3 Evaluation ({report['generated_at']}) ===",
        f"Source: {report['micro_file']} (n={report['total_micro_trades']})",
        "",
        "--- Lane x Cartridge Promotion Gates (Primary Power Gate) ---",
    ]
    if not report["lane_cartridge_gates"]:
        lines.append("  (no shadow_micro_trades.jsonl records found yet)")
    for k, v in report["lane_cartridge_gates"].items():
        b = v["bootstrap"]
        lines.append(
            f"  {k:<38} n={v['n']:>3}/{v['min_n']}  {v['verdict']:<24} "
            f"net={v['net_pnl_inr']:>+9.0f}  meanR={b['mean_r']:>+6.3f}±{b['ci95_half_width_r']:.3f}  "
            f"fee={v['fee_drag_pct']:>5.1f}%  slip1.5x={v['slippage_1_5x_net_inr']:>+9.0f}  "
            f"kills={','.join(v['kill_reasons']) or 'none'}"
        )
    lines.append("")
    lines.append("--- Per-Symbol x Cartridge Churn/Execution Vetoes ---")
    if not report["symbol_cartridge_veto"]:
        lines.append("  (none)")
    for k, v in report["symbol_cartridge_veto"].items():
        lines.append(
            f"  {k:<38} n={v['n']:>3}/{v['min_n']}  {v['verdict']:<24} "
            f"net={v['net_pnl_inr']:>+9.0f}  fee={v['fee_drag_pct']:>5.1f}%  "
            f"kills={','.join(v['kill_reasons']) or 'none'}"
        )
    lines.append("")
    lines.append("--- Feature Spearman Rank-IC (Half-Split Stability) ---")
    for fname, st in report["rank_ic"].items():
        if st["n"] == 0:
            continue
        lines.append(
            f"  {fname:<22} n={st['n']:>3}  ic={st['ic']}  h1={st['h1_ic']}  h2={st['h2_ic']}  stable={st['sign_stable']}"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="V5.1 Phase 3 offline shadow evaluator.")
    parser.add_argument("--reports-dir", type=Path, default=None)
    parser.add_argument("--ticks-dir", type=Path, default=None)
    parser.add_argument("--since", type=str, default=None)
    parser.add_argument("--until", type=str, default=None)
    parser.add_argument("--checkpoint", type=str, default=None)
    parser.add_argument("--lane-min-n", type=int, default=LANE_MIN_TRADES_DEFAULT)
    parser.add_argument("--symbol-min-n", type=int, default=SYMBOL_MIN_TRADES_DEFAULT)
    parser.add_argument("--slippage-mult", type=float, default=1.5)
    parser.add_argument("--delay-sec", type=float, default=15.0)
    parser.add_argument("--replay-ticks", action="store_true")
    parser.add_argument("--compare-baseline", action="store_true")
    parser.add_argument("--write-ledger", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    rep = run_phase3_evaluation(
        args.reports_dir,
        ticks_dir=args.ticks_dir,
        since=args.since,
        until=args.until,
        checkpoint=args.checkpoint,
        lane_min_n=args.lane_min_n,
        symbol_min_n=args.symbol_min_n,
        slippage_mult=args.slippage_mult,
        delay_sec=args.delay_sec,
        replay_ticks=args.replay_ticks,
        compare_baseline=args.compare_baseline,
        write_ledger=args.write_ledger,
    )
    if args.json:
        print(json.dumps(rep, indent=2))
    else:
        print(_format_text_report(rep))
    return 0


if __name__ == "__main__":
    sys.exit(main())
