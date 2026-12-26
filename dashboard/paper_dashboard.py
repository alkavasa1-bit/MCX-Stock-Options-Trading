"""Local 6-Tab Interactive Decision-Cockpit Paper Trading Dashboard on 127.0.0.1:8501
(v4.7).
"""

from __future__ import annotations

import ast
import csv
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import difflib
import hashlib
import hmac
import io
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from flask import Flask, Response, jsonify, render_template, request

from core import clock
from core import config as cfg
from core.io_utils import (
    append_jsonl_locked,
    atomic_write_json,
    atomic_write_text,
    build_state_snapshot_tail,
    default_radar_row,
    default_ticker_row,
    run_dashboard_server,
    spawn_detached_process,
)
from core import models as m
from dashboard.analytics import (
    empty_trade_stats,
    compute_breakdown_matrices,
    compute_decision_advisor,
    compute_equity_and_drawdown,
    compute_fee_drag_pct,
    compute_gate_funnel,
    compute_max_dd_pcts,
    compute_trade_giveback,
    FILTER_DISPLAY,
    compute_version_comparison,
    get_exit_variants_metadata,
    get_performance_summary,
)
from dashboard.filter_governance import (
    check_experiment_lock,
    evaluate_filter_governance,
    graduate_experiment,
    load_experiments,
    record_filter_change_experiments,
    save_experiments,
)
from core.pricing import compute_order_charges
from execution import exits
from execution.position_manager import load_open_positions_from_disk
from execution.risk_manager import RiskManager

DASH_DIR = Path(__file__).resolve().parent
PKG_DIR = cfg.PKG_DIR
log = logging.getLogger("mcx_dashboard")
IST = clock.IST
_CODE_WATCH_EXCLUDES = {"MarketDataFeed_pb2.py"}
_PARSE_ERRORS_LOCK = threading.Lock()
_PARSE_ERRORS = 0


def _record_parse_error(path: Path, exc: Exception) -> None:
    global _PARSE_ERRORS
    with _PARSE_ERRORS_LOCK:
        _PARSE_ERRORS += 1
    log.debug("Malformed JSONL row in %s: %s", path.name, exc)


def get_parse_errors() -> int:
    with _PARSE_ERRORS_LOCK:
        return int(_PARSE_ERRORS)


# 1-Month Paper -> Live Go/No-Go Promotion Criteria
GONOGO_MIN_TRADES = 50
GONOGO_MIN_PF = 1.35
GONOGO_MIN_WR_PCT = 42.0
GONOGO_MIN_EXP_R = 0.15
GONOGO_MAX_FEE_DRAG_PCT = 15.0


def _sanitize_json(obj: Any) -> Any:
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json(v) for v in obj]
    return obj


def _check_csrf(
    csrf_token: str, _expected_action: str = ""
) -> Optional[Tuple[Dict[str, Any], int]]:
    token_hdr = (request.headers.get("X-Titanium-Token") or "").strip()
    origin = (request.headers.get("Origin") or "").rstrip("/")
    referer = request.headers.get("Referer") or ""
    host_origin = request.host_url.rstrip("/")
    same_origin = (origin == host_origin) or referer.startswith(host_origin + "/")
    token_ok = bool(
        csrf_token and token_hdr and hmac.compare_digest(token_hdr, csrf_token)
    )
    if token_ok and same_origin:
        return None
    return (
        {
            "ok": False,
            "error": "Forbidden: missing or invalid X-Titanium-Token or same-origin",
        },
        403,
    )


_JSONL_CACHE_LOCK = threading.Lock()
_JSONL_ALL_CACHE: Dict[str, Tuple[Tuple[int, int, int], List[Dict[str, Any]]]] = {}
_JSONL_CACHE_MAX_ENTRIES = 32


def _file_stat_sig(path: Path) -> Optional[Tuple[int, int, int]]:
    try:
        st = path.stat()
    except OSError:
        return None
    return (int(st.st_ino), int(st.st_mtime_ns), int(st.st_size))


def _read_jsonl_all(path: Path) -> List[Dict[str, Any]]:
    sig = _file_stat_sig(path)
    if sig is None:
        return []
    key = str(path)
    with _JSONL_CACHE_LOCK:
        cached = _JSONL_ALL_CACHE.get(key)
        if cached is not None and cached[0] == sig:
            return [dict(r) for r in cached[1]]
    out: List[Dict[str, Any]] = []
    try:
        raw_lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    for ln in raw_lines:
        if not ln.strip():
            continue
        try:
            out.append(json.loads(ln))
        except Exception as exc:
            _record_parse_error(path, exc)
            continue
    with _JSONL_CACHE_LOCK:
        if len(_JSONL_ALL_CACHE) >= _JSONL_CACHE_MAX_ENTRIES and key not in _JSONL_ALL_CACHE:
            _JSONL_ALL_CACHE.pop(next(iter(_JSONL_ALL_CACHE)), None)
        _JSONL_ALL_CACHE[key] = (sig, out)
    return [dict(r) for r in out]


def _read_jsonl_tail(path: Path, limit: int = 50) -> List[Dict[str, Any]]:
    if not path.is_file():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()[-limit:]
    out: List[Dict[str, Any]] = []
    for ln in reversed(lines):
        if not ln.strip():
            continue
        try:
            out.append(json.loads(ln))
        except Exception as exc:
            _record_parse_error(path, exc)
            continue
    return out


def _read_deduped_alerts_tail(
    path: Path, limit: int = 25, scan_limit: int = 5000
) -> List[Dict[str, Any]]:
    """Reads recent daemon alerts newest-first, collapsing consecutive identical (level,
    title, message) floods.
    """
    raw = _read_jsonl_tail(path, limit=scan_limit)
    collapsed: List[Dict[str, Any]] = []
    for rec in raw:
        key = (
            str(rec.get("level") or ""),
            str(rec.get("title") or ""),
            str(rec.get("message") or ""),
        )
        if collapsed and collapsed[-1].get("_dedupe_key") == key:
            collapsed[-1]["repeat_count"] = (
                int(collapsed[-1].get("repeat_count", 1)) + 1
            )
            collapsed[-1]["first_ts"] = rec.get("ts") or collapsed[-1].get("first_ts")
        else:
            item = dict(rec)
            item["repeat_count"] = 1
            item["first_ts"] = rec.get("ts")
            item["_dedupe_key"] = key
            collapsed.append(item)
            if len(collapsed) >= limit:
                break
    for item in collapsed:
        item.pop("_dedupe_key", None)
    return collapsed


def _parse_iso_ts(ts_str: str) -> Optional[datetime]:
    if not ts_str:
        return None
    try:
        return datetime.fromisoformat(str(ts_str))
    except Exception:
        return None


def _trade_one_r_and_giveback(t: Dict[str, Any]) -> Tuple[float, Dict[str, Any]]:
    lots = int(t.get("lots", 0) or 0)
    lot_size = int(t.get("lot_size", 0) or 0)
    r_pts = float(t.get("initial_opt_risk_pts", 0.0) or 0.0)
    net_pnl = float(t.get("net_pnl_inr", 0.0) or 0.0)
    net_r = float(t.get("net_r", 0.0) or 0.0)
    mfe_r = float(t.get("mfe_r", 0.0) or 0.0)
    one_r = (
        round(r_pts * lots * lot_size, 2)
        if (r_pts > 0 and lots > 0 and lot_size > 0)
        else (abs(net_pnl / net_r) if abs(net_r) > 0.01 else 0.0)
    )
    return one_r, compute_trade_giveback(mfe_r, net_r, net_pnl, one_r)


def _read_latest_orders(
    rdir: Path,
    limit: int = 100,
    open_positions: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Returns 1 consolidated row per trade for today's IST session (Open + Closed + any
    Rejected orders). Uses live in-memory ``open_positions`` when provided so open
    rows stay synchronized with live ticks instead of stale disk snapshots.
    """
    now = clock.now_ist()
    today_iso = now.date().isoformat()
    session_date = today_iso
    cand = rdir / f"orders_{today_iso}.jsonl"
    order_file: Optional[Path] = cand if cand.is_file() else None

    rows: List[Dict[str, Any]] = []
    closed_trade_ids = set()

    # 1. Closed trades from the latest session (1 consolidated row per trade)
    for t in _read_jsonl_all(rdir / "trades.jsonl"):
        e_ts = str(t.get("entry_ts") or "")
        x_ts = str(t.get("exit_ts") or "")
        if not (x_ts.startswith(session_date) or e_ts.startswith(session_date)):
            continue
        tid = t.get("trade_id")
        if tid:
            closed_trade_ids.add(str(tid))
        lots = int(t.get("lots", 0) or 0)
        lot_size = int(t.get("lot_size", 0) or 0)
        r_pts = float(t.get("initial_opt_risk_pts", 0.0) or 0.0)
        net_pnl = float(t.get("net_pnl_inr", 0.0) or 0.0)
        net_r = float(t.get("net_r", 0.0) or 0.0)
        mfe_r = float(t.get("mfe_r", 0.0) or 0.0)
        mae_r = float(t.get("mae_r", 0.0) or 0.0)
        one_r, gb = _trade_one_r_and_giveback(t)
        rows.append(
            {
                "kind": "CLOSED",
                "trade_id": tid,
                "lane": t.get("lane"),
                "symbol": t.get("symbol"),
                "trading_symbol": t.get("trading_symbol") or t.get("symbol"),
                "side": t.get("side"),
                "setup_reason": t.get("setup_reason"),
                "lots": lots,
                "lot_size": lot_size,
                "ts": x_ts or e_ts,
                "entry_ts": e_ts,
                "exit_ts": x_ts,
                "entry_fill": float(t.get("entry_fill", 0.0) or 0.0),
                "exit_fill": float(t.get("exit_fill", 0.0) or 0.0),
                "charges_inr": float(t.get("charges_inr", 0.0) or 0.0),
                "gross_pnl_inr": float(t.get("gross_pnl_inr", 0.0) or 0.0),
                "net_pnl_inr": net_pnl,
                "position_1r_inr": round(one_r if one_r > 0 else r_pts * lots * lot_size, 2),
                "net_r": net_r,
                "mfe_r": mfe_r,
                "mae_r": mae_r,
                "mfe_inr": round(mfe_r * one_r, 2) if one_r > 0 else None,
                "mae_inr": round(mae_r * one_r, 2) if one_r > 0 else None,
                "giveback_net_r": gb["giveback_net_r"],
                "giveback_net_inr": gb["giveback_net_inr"],
                "capture_pct": gb["capture_pct"],
                "giveback_basis": "NET_CONSISTENT",
                "bars_held": t.get("bars_held"),
                "exit_reason": t.get("exit_reason"),
                "exit_stage": t.get("exit_stage"),
                "state": "CLOSED",
                "is_open": False,
            }
        )

    # 2. Currently open positions (1 live row each; prefer live state over disk snapshot)
    live_open = (
        open_positions
        if open_positions is not None
        else _load_open_positions_from_file(rdir)
    )
    for op in live_open:
        tid = op.get("trade_id")
        if tid and str(tid) in closed_trade_ids:
            continue
        unr = op.get("unrealized_inr")
        entry_chg = round(float(op.get("entry_charges_inr", 0.0) or 0.0), 2)
        net_unr = (
            round(float(op["net_unrealized_inr"]), 2)
            if op.get("net_unrealized_inr") is not None
            else (round(float(unr) - entry_chg, 2) if unr is not None else None)
        )
        pos_1r = float(op.get("position_1r_inr", 0.0) or 0.0)
        live_net_r = (
            round(float(op["unrealized_r"]), 2)
            if op.get("unrealized_r") is not None
            else (
                round(float(net_unr) / pos_1r, 2)
                if (net_unr is not None and pos_1r > 0)
                else None
            )
        )
        op_mfe_r = op.get("mfe_r")
        op_mae_r = op.get("mae_r")
        rows.append(
            {
                "kind": "OPEN",
                "trade_id": tid,
                "lane": op.get("lane"),
                "symbol": op.get("symbol"),
                "trading_symbol": op.get("trading_symbol") or op.get("symbol"),
                "side": op.get("side"),
                "setup_reason": op.get("setup_reason"),
                "lots": op.get("lots", 0),
                "lot_size": op.get("lot_size", 0),
                "ts": op.get("entry_ts") or "",
                "entry_ts": op.get("entry_ts") or "",
                "exit_ts": None,
                "entry_fill": op.get("entry_fill", 0.0),
                "exit_fill": op.get("live_bid", 0.0),
                "charges_inr": entry_chg,
                "net_pnl_inr": net_unr,
                "gross_pnl_inr": unr,
                "position_1r_inr": pos_1r,
                "net_r": live_net_r,
                "current_opt_sl": op.get("current_opt_sl"),
                "exit_stage": op.get("exit_stage"),
                "mfe_r": op_mfe_r,
                "mae_r": op_mae_r,
                "mfe_inr": round(float(op_mfe_r) * pos_1r, 2) if (op_mfe_r is not None and pos_1r > 0) else None,
                "mae_inr": round(float(op_mae_r) * pos_1r, 2) if (op_mae_r is not None and pos_1r > 0) else None,
                "bars_held": op.get("bars_held"),
                "exit_reason": None,
                "state": "OPEN",
                "is_open": True,
            }
        )

    # 3. Any rejected / unfilled orders from the active session's order tape
    if order_file and order_file.is_file():
        for o in _read_jsonl_all(order_file):
            st = str(o.get("state") or "").upper()
            if st == "FILLED":
                continue
            rows.append(
                {
                    "kind": "REJECTED",
                    "trade_id": None,
                    "lane": o.get("lane"),
                    "symbol": o.get("symbol"),
                    "trading_symbol": o.get("trading_symbol") or o.get("symbol"),
                    "side": o.get("side"),
                    "setup_reason": o.get("reject_reason") or None,
                    "lots": int(o.get("lots", 0) or 0),
                    "lot_size": 0,
                    "ts": str(o.get("ts") or ""),
                    "entry_ts": str(o.get("ts") or ""),
                    "exit_ts": None,
                    "entry_fill": float(o.get("avg_fill_price", 0.0) or 0.0),
                    "exit_fill": 0.0,
                    "charges_inr": float(o.get("charges_inr", 0.0) or 0.0),
                    "net_pnl_inr": None,
                    "position_1r_inr": 0.0,
                    "net_r": None,
                    "mfe_r": None,
                    "mae_r": None,
                    "bars_held": None,
                    "exit_reason": None,
                    "state": st or "REJECTED",
                    "is_open": False,
                }
            )

    open_rows = sorted(
        [r for r in rows if r.get("kind") == "OPEN"],
        key=lambda r: str(r.get("ts") or ""),
        reverse=True,
    )
    other_rows = sorted(
        [r for r in rows if r.get("kind") != "OPEN"],
        key=lambda r: str(r.get("ts") or ""),
        reverse=True,
    )
    return (open_rows + other_rows)[:limit]


def _available_dates(rdir: Path) -> List[str]:
    dates = set()
    for rec in _read_jsonl_all(rdir / "trades.jsonl"):
        ts = str(rec.get("exit_ts") or rec.get("entry_ts") or "")
        if len(ts) >= 10:
            dates.add(ts[:10])
    for fp in rdir.glob("decisions_*.jsonl"):
        stem = fp.stem.replace("decisions_", "")
        if len(stem) == 10:
            dates.add(stem)
    dates.add(clock.today_ist().isoformat())
    return sorted(dates, reverse=True)


def _load_open_positions_from_file(rdir: Path) -> List[Dict[str, Any]]:
    positions = load_open_positions_from_disk(rdir)
    if not positions:
        return []
    rows: List[Dict[str, Any]] = []
    for tid, pos in positions.items():
        try:
            c = pos.contract
            total_units = pos.lots * c.lot_size
            live_bid = float(pos.last_live_bid if pos.last_live_bid is not None else pos.peak_bid)
            unr_inr = round((live_bid - pos.entry_fill) * total_units, 2)
            entry_chg = round(float(pos.entry_charges_inr), 2)
            net_unr_inr = round(unr_inr - entry_chg, 2)
            pos_1r_inr = round(pos.opt_risk_pts * total_units, 2)
            unr_r = round(net_unr_inr / pos_1r_inr, 2) if pos_1r_inr > 0 else 0.0
            open_risk_inr = round(max(0.0, (pos.entry_fill - pos.current_opt_sl) * total_units + entry_chg), 2)
            prof_key = pos.profile_key
            milestones: Dict[str, Any] = {}
            if prof_key in cfg.PROFILES:
                try:
                    prof = cfg.PROFILES[prof_key]
                    est_sell = compute_order_charges(
                        c.exchange, "SELL", total_units, live_bid or pos.entry_fill
                    )["total"]
                    be_buf = exits.compute_be_buf_pts(
                        pos.entry_charges_inr,
                        est_sell,
                        total_units,
                        pos.tick_size,
                        prof.exit_slip_ticks,
                        lots=pos.lots,
                    )
                    cost_slip = exits.compute_cost_slip_pts(
                        pos.entry_charges_inr,
                        est_sell,
                        total_units,
                        pos.tick_size,
                        prof.exit_slip_ticks,
                    )
                    milestones = exits.describe_exit_milestones(
                        pos, prof, be_buf, cost_slip_pts=cost_slip
                    )
                except Exception as exc:
                    log.debug("Failed computing milestones for %s: %s", tid, exc)
                    milestones = {}
            active_rung = int(pos.active_rung)
            s1_trg = float(milestones["stage1_trigger_px"]) if milestones.get("stage1_trigger_px") else 0.0
            s2_trg = float(milestones["stage2_trigger_px"]) if milestones.get("stage2_trigger_px") else 0.0
            tp_trg = float(milestones["target_px"]) if milestones.get("target_px") else 0.0
            rows.append(
                {
                    "trade_id": pos.trade_id,
                    "lane": pos.lane.value,
                    "symbol": pos.symbol,
                    "trading_symbol": c.trading_symbol or pos.symbol,
                    "side": c.side.value,
                    "setup_reason": pos.setup_reason,
                    "lots": pos.lots,
                    "lot_size": c.lot_size,
                    "entry_ts": pos.entry_ts.isoformat(),
                    "entry_fill": pos.entry_fill,
                    "initial_opt_sl": pos.initial_opt_sl,
                    "position_1r_inr": round(pos.opt_risk_pts * total_units, 2),
                    "live_bid": round(live_bid, 2),
                    "last_live_bid": round(live_bid, 2),
                    "s1_pending_confirm": bool(s1_trg > 0 and live_bid >= s1_trg and active_rung < 1),
                    "s2_pending_confirm": bool(s2_trg > 0 and live_bid >= s2_trg and active_rung < 2),
                    "tp_pending_confirm": bool(tp_trg > 0 and live_bid >= tp_trg and pos.peak_bid < tp_trg),
                    "dead_trade_near": bool(
                        prof_key in cfg.PROFILES
                        and cfg.PROFILES[prof_key].dead_trade_max_bars > 0
                        and pos.bars_held >= cfg.PROFILES[prof_key].dead_trade_max_bars - 1
                        and pos.mfe_r < float(cfg.DEAD_TRADE_MAX_PEAK_R)
                    ),
                    "cur_locked_net_inr": round(
                        float(milestones["cur_locked_net_inr"]) if milestones.get("cur_locked_net_inr") else 0.0,
                        2,
                    ),
                    "unrealized_inr": unr_inr,
                    "net_unrealized_inr": net_unr_inr,
                    "unrealized_r": unr_r,
                    "open_risk_inr": open_risk_inr,
                    "entry_charges_inr": entry_chg,
                    "current_opt_sl": pos.current_opt_sl,
                    "sl_breach_ticks": pos.sl_breach_ticks,
                    "sl_confirm_ticks": int(
                        cfg.PROFIT_LOCK_CONFIRM_TICKS
                        if exits.is_profit_locked(pos)
                        else (
                            cfg.PROFILES[prof_key].opt_stop_confirm_ticks
                            if prof_key in cfg.PROFILES
                            else 1
                        )
                    ),
                    "peak_bid": pos.peak_bid,
                    "active_rung": active_rung,
                    "exit_stage": pos.exit_stage,
                    "mfe_r": round(float(pos.mfe_r), 3),
                    "mae_r": round(float(pos.mae_r), 3),
                    "bars_held": pos.bars_held,
                    "shadow_tags": list(pos.shadow_tags),
                    "milestones": milestones,
                }
            )
        except Exception as exc:
            log.debug("Skipping malformed open position %s: %s", tid, exc)
    return rows

def _load_open_shadows_from_file(rdir: Path) -> List[Dict[str, Any]]:
    path = rdir / "open_shadows.json"
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(raw, dict):
        return []
    file_day = str(raw.get("day") or "").strip()
    if file_day and file_day != clock.today_ist().isoformat():
        return []
    positions = raw.get("positions", [])
    rows: List[Dict[str, Any]] = []
    for sp in positions:
        if not isinstance(sp, dict):
            continue
        cd = sp.get("contract") or {}
        entry_fill = float(sp.get("entry_fill", 0.0))
        lot_size = int(cd.get("lot_size", 0) or 0)
        opt_risk_pts = float(sp.get("opt_risk_pts", 0.0) or 0.0)
        peak_bid = float(sp.get("peak_bid", 0.0) or 0.0)
        last_bid = float(sp.get("last_live_bid", 0.0) or 0.0)
        live_bid = (
            last_bid if last_bid > 0 else (peak_bid if peak_bid > 0 else entry_fill)
        )
        unr_inr = round((live_bid - entry_fill) * lot_size, 2)
        unr_r = (
            round((live_bid - entry_fill) / max(0.05, opt_risk_pts), 2)
            if opt_risk_pts > 0
            else 0.0
        )
        rows.append(
            {
                "shadow_id": str(sp.get("shadow_id", "")),
                "category": str(sp.get("category", "")),
                "tag": str(sp.get("tag", "")),
                "lane": str(sp.get("lane", "")),
                "session_bucket": str(sp.get("session_bucket", "")),
                "symbol": str(sp.get("symbol", "")),
                "trading_symbol": str(cd.get("trading_symbol", sp.get("symbol", ""))),
                "side": str(cd.get("side", "")),
                "entry_ts": str(sp.get("entry_ts", "")),
                "lot_size": lot_size,
                "entry_fill": entry_fill,
                "opt_risk_pts": opt_risk_pts,
                "live_bid": round(live_bid, 2),
                "unrealized_inr": unr_inr,
                "unrealized_r": unr_r,
                "current_opt_sl": float(sp.get("current_opt_sl", 0.0)),
                "peak_bid": peak_bid,
                "mfe_r": round(float(sp.get("mfe_r", 0.0)), 2),
                "mae_r": round(float(sp.get("mae_r", 0.0)), 2),
                "bars_held": int(sp.get("bars_held", 0) or 0),
                "exit_stage": str(sp.get("exit_stage", "OPEN_RISK")),
                "detail": str(sp.get("detail", "")),
            }
        )
    return rows


def _build_lane_status_from_trades(
    rdir: Path,
    now_ist: Optional[datetime] = None,
    open_positions: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Dict[str, Any]]:
    now = now_ist or clock.now_ist()
    today_iso = now.date().isoformat()
    risk = RiskManager()
    for rec in _read_jsonl_all(rdir / "trades.jsonl"):
        if not str(rec.get("exit_ts", "")).startswith(today_iso):
            continue
        try:
            ct = m.ClosedTrade.from_record(rec)
            risk.record_closed_trade(ct, cfg.PROFILES[ct.profile_key])
        except Exception as exc:
            log.debug("Skipping malformed trade record in lane status: %s", exc)
            continue
    open_list = open_positions if open_positions is not None else []
    open_by_lane = {
        "MCX_CRUDE": sum(1 for p in open_list if str(p.get("lane", "")) == "MCX_CRUDE"),
        "MCX_NATGAS": sum(
            1 for p in open_list if str(p.get("lane", "")) == "MCX_NATGAS"
        ),
        "NSE_STOCKS": sum(
            1 for p in open_list if str(p.get("lane", "")) == "NSE_STOCKS"
        ),
    }
    return {
        "MCX_CRUDE": risk.lane_status(
            m.Lane.MCX_CRUDE,
            cfg.PROFILES["CRUDEOIL"],
            now=now,
            open_count=open_by_lane["MCX_CRUDE"],
        ),
        "MCX_NATGAS": risk.lane_status(
            m.Lane.MCX_NATGAS,
            cfg.PROFILES["NATGASMINI"],
            now=now,
            open_count=open_by_lane["MCX_NATGAS"],
        ),
        "NSE_STOCKS": risk.lane_status(
            m.Lane.NSE_STOCKS,
            cfg.PROFILES["NSE_STOCK"],
            now=now,
            open_count=open_by_lane["NSE_STOCKS"],
        ),
    }


def _build_go_no_go(perf: Dict[str, Any]) -> List[Dict[str, Any]]:
    by_lane = perf.get("by_lane", {})
    rows: List[Dict[str, Any]] = []
    for lane_key in ("MCX_CRUDE", "MCX_NATGAS", "NSE_STOCKS"):
        k = by_lane.get(lane_key) or {}
        tr = int(k.get("trades", 0))
        wr = float(k.get("win_rate_pct", 0.0))
        pf = float(k.get("profit_factor", 0.0))
        exp_r = float(k.get("expectancy_r", 0.0))
        fee_drag = float(k.get("fee_drag_pct", 0.0))
        max_dd = float(k.get("max_dd_inr", 0.0))
        net = float(k.get("net_pnl_inr", 0.0))

        gaps: List[str] = []
        if tr < GONOGO_MIN_TRADES:
            gaps.append(f"Need {GONOGO_MIN_TRADES - tr} more trades")
        if pf < GONOGO_MIN_PF:
            gaps.append(f"PF {pf:.2f} < {GONOGO_MIN_PF:.2f}")
        if wr < GONOGO_MIN_WR_PCT:
            gaps.append(f"Win% {wr:.1f}% < {GONOGO_MIN_WR_PCT:.0f}%")
        if exp_r < GONOGO_MIN_EXP_R:
            gaps.append(f"Exp {exp_r:+.2f}R < +{GONOGO_MIN_EXP_R:.2f}R")
        if fee_drag > GONOGO_MAX_FEE_DRAG_PCT:
            gaps.append(f"Fee drag {fee_drag:.1f}% > {GONOGO_MAX_FEE_DRAG_PCT:.0f}%")

        if tr < GONOGO_MIN_TRADES:
            verdict = "COLLECTING"
        elif not gaps:
            verdict = "GO"
        else:
            verdict = "NO_GO"

        rows.append(
            {
                "lane": lane_key,
                "verdict": verdict,
                "trades": tr,
                "min_trades": GONOGO_MIN_TRADES,
                "win_rate_pct": wr,
                "profit_factor": pf,
                "expectancy_r": exp_r,
                "max_dd_inr": max_dd,
                "fee_drag_pct": fee_drag,
                "net_pnl_inr": net,
                "readiness_gap": "Ready for live review"
                if not gaps
                else " · ".join(gaps[:2]),
            }
        )
    return rows


def _shadow_rec_matches(
    rec: Dict[str, Any],
    lf: str,
    allowed_trade_ids: Optional[set[str]],
    df: str,
) -> bool:
    if lf and lf != "ALL" and str(rec.get("lane", "")).upper() != lf:
        return False
    if (
        allowed_trade_ids is not None
        and str(rec.get("trade_id") or "") not in allowed_trade_ids
    ):
        return False
    if df:
        rec_dt = str(rec.get("exit_time") or rec.get("entry_time") or "")[:10]
        if len(rec_dt) == 10 and rec_dt < df:
            return False
    return True


def _accumulate_shadow_variants(
    variants: Dict[str, Any],
    active_vids: Optional[set[str]],
    buckets: Dict[str, Dict[str, Any]],
) -> None:
    _invalid_reasons = ("MARK_AT_BASE_EXIT", "NO_TICK_TRAIL", "TRACKING_POST_EXIT", None)
    base_v = variants.get("V0_BASELINE") or {}
    base_valid = (
        base_v.get("exit_reason") not in _invalid_reasons
        and base_v.get("exit_mark_source") != "STALE_LAST_KNOWN"
    )
    base_net = float(base_v.get("net_pnl_inr", 0.0)) if base_valid else 0.0
    for vid, vdata in variants.items():
        if active_vids is not None and vid not in active_vids:
            continue
        rsn = vdata.get("exit_reason")
        if rsn == "TRACKING_POST_EXIT":
            buckets["tracking"][vid] = buckets["tracking"].get(vid, 0) + 1
            continue
        if (
            rsn in ("MARK_AT_BASE_EXIT", "NO_TICK_TRAIL")
            or rsn is None
            or vdata.get("exit_mark_source") == "STALE_LAST_KNOWN"
        ):
            buckets["censored"][vid] = buckets["censored"].get(vid, 0) + 1
            continue
        if vid != "V0_BASELINE" and not base_valid:
            buckets["censored"][vid] = buckets["censored"].get(vid, 0) + 1
            continue
        net = float(vdata.get("net_pnl_inr", 0.0))
        buckets["totals"][vid] = buckets["totals"].get(vid, 0.0) + net
        buckets["paired_base_totals"][vid] = (
            buckets["paired_base_totals"].get(vid, 0.0) + base_net
        )
        buckets["counts"][vid] = buckets["counts"].get(vid, 0) + 1
        if net > 0:
            buckets["wins"][vid] = buckets["wins"].get(vid, 0) + 1


def _summarize_shadow(
    path: Path,
    lane_filter: str = "",
    *,
    active_only: bool = True,
    allowed_trade_ids: Optional[set[str]] = None,
    date_from: str = "",
) -> Dict[str, Dict[str, float]]:
    if not path.is_file():
        return {}
    lf = lane_filter.strip().upper()
    df = str(date_from or "").strip()[:10]
    active_vids = set(cfg.SHADOW_VARIANTS.keys()) if active_only else None
    buckets: Dict[str, Dict[str, Any]] = {
        "totals": {},
        "paired_base_totals": {},
        "counts": {},
        "wins": {},
        "censored": {},
        "tracking": {},
    }
    for ln in path.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(ln)
            if not _shadow_rec_matches(rec, lf, allowed_trade_ids, df):
                continue
            _accumulate_shadow_variants(rec.get("variants", {}), active_vids, buckets)
        except Exception as exc:
            _record_parse_error(path, exc)
            continue
    totals, paired_base = buckets["totals"], buckets["paired_base_totals"]
    counts, wins = buckets["counts"], buckets["wins"]
    censored, tracking = buckets["censored"], buckets["tracking"]
    return {
        vid: {
            "count": counts.get(vid, 0),
            "censored": censored.get(vid, 0),
            "tracking": tracking.get(vid, 0),
            "win_rate_pct": round(
                (wins.get(vid, 0) / max(1, counts.get(vid, 0))) * 100.0, 1
            ),
            "total": round(totals.get(vid, 0.0), 2),
            "avg": round(totals.get(vid, 0.0) / max(1, counts.get(vid, 0)), 2),
            "delta_vs_baseline": 0.0
            if vid == "V0_BASELINE"
            else round(totals.get(vid, 0.0) - paired_base.get(vid, 0.0), 2),
        }
        for vid in sorted(totals.keys() | censored.keys() | tracking.keys())
    }


def _build_shadow_race_specs() -> List[Tuple[str, str, str, bool]]:
    nse_p = cfg.PROFILES.get("NSE_STOCK")
    crude_p = cfg.PROFILES.get("CRUDEOIL")
    trail_r = float(getattr(nse_p, "post_rung2_trail_r", 0.0))
    r3_nse = float(getattr(nse_p, "rung3_target_r", 3.0))
    r3_crude = float(getattr(crude_p, "rung3_target_r", r3_nse))
    if r3_nse <= 0.0 and r3_crude <= 0.0:
        base_desc = f"Convex Runner · BE@1.0R · {trail_r:.2f}R trail@1.8R · No R3 cap"
    elif trail_r <= 0.0:
        r3_lbl = (
            f"{r3_nse:.1f}R"
            if abs(r3_nse - r3_crude) < 1e-6
            else f"{r3_nse:.1f}R/{r3_crude:.1f}R"
        )
        base_desc = f"R0.3(-0.30) → R1 → R2 → {r3_lbl} Target"
    else:
        g1_max = float(getattr(nse_p, "post_rung2_trail_max_inr", 0.0) or 0.0)
        r3_lbl = (
            f"{r3_nse:.1f}R"
            if abs(r3_nse - r3_crude) < 1e-6
            else f"{r3_nse:.1f}R/{r3_crude:.1f}R"
        )
        if g1_max > 0.0:
            base_desc = f"R0.3(-0.30) → R2 + min({trail_r:.2f}R/₹{g1_max:,.0f}) · R3 {r3_lbl}"
        else:
            base_desc = f"R1 → R2 · {trail_r:.2f}R trail · R3 {r3_lbl}"
    specs: List[Tuple[str, str, str, bool]] = [
        (
            "V0_BASELINE",
            f"Live {cfg.STRATEGY_VERSION} (Active)",
            base_desc,
            True,
        )
    ]
    for vid, vspec in (cfg.SHADOW_VARIANTS or {}).items():
        if vid in ("V0_BASELINE", "V1_CLASSIC_3RUNG"):
            continue
        lbl = str(vspec.get("label") or vid)
        desc = str(vspec.get("description") or "")
        if not desc:
            t_r = float(vspec.get("post_rung2_trail_r", trail_r))
            g1_inr = float(vspec.get("post_rung2_trail_max_inr", 0.0) or 0.0)
            bw_step = float(vspec.get("big_winner_step_inr", 0.0) or 0.0)
            v_r3 = float(vspec.get("rung3_target_r", r3_nse))
            r3_txt = f"R3 {v_r3:.1f}R" if v_r3 > 0.0 else "No R3 cap"
            if bw_step > 0:
                desc = f"Gear 1 + ₹{bw_step:.0f} big-winner ratchet · {r3_txt}"
            elif g1_inr > 0:
                desc = f"Post-R2 trail min({t_r:.2f}R, ₹{g1_inr:,.0f}) · {r3_txt}"
            else:
                desc = f"Post-R2 {t_r:.2f}R trail · {r3_txt}"
        specs.append((vid, lbl, desc, False))
    return specs



def _empty_shadow_buckets() -> Dict[str, Dict[str, Any]]:
    return {
        "totals": {},
        "paired_base_totals": {},
        "counts": {},
        "wins": {},
        "censored": {},
        "tracking": {},
    }


def _build_shadow_race_summary(
    path: Path,
    lane_filter: str = "",
    *,
    start_date: str = "2026-12-22",
    duration_days: int = 14,
) -> Dict[str, Any]:
    start_d = date.fromisoformat(start_date)
    end_d = start_d + timedelta(days=duration_days)
    end_date = end_d.isoformat()
    today_d = clock.today_ist()
    today_date = today_d.isoformat()
    day_num = 0 if today_d < start_d else min(duration_days, (today_d - start_d).days + 1)
    lf = lane_filter.strip().upper()
    specs = _build_shadow_race_specs()
    race_vids = {spec[0] for spec in specs}
    cum_buckets = _empty_shadow_buckets()
    today_buckets = _empty_shadow_buckets()

    if path.is_file():
        for ln in path.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            try:
                rec = json.loads(ln)
            except Exception as exc:
                _record_parse_error(path, exc)
                continue
            if lf and lf != "ALL" and str(rec.get("lane", "")).upper() != lf:
                continue
            rec_dt = str(rec.get("exit_time") or rec.get("entry_time") or "")[:10]
            if len(rec_dt) != 10 or not (start_date <= rec_dt <= end_date):
                continue
            variants = rec.get("variants", {}) or {}
            _accumulate_shadow_variants(variants, race_vids, cum_buckets)
            if rec_dt == today_date:
                _accumulate_shadow_variants(variants, race_vids, today_buckets)

    rows: List[Dict[str, Any]] = []
    for vid, label, rule_short, is_live in specs:
        c_cnt = int(cum_buckets["counts"].get(vid, 0))
        c_wins = int(cum_buckets["wins"].get(vid, 0))
        c_tot = float(cum_buckets["totals"].get(vid, 0.0))
        c_base = float(cum_buckets["paired_base_totals"].get(vid, 0.0))
        t_cnt = int(today_buckets["counts"].get(vid, 0))
        t_tot = float(today_buckets["totals"].get(vid, 0.0))
        t_base = float(today_buckets["paired_base_totals"].get(vid, 0.0))
        rows.append(
            {
                "id": vid,
                "label": label,
                "rule_short": rule_short,
                "is_live": is_live,
                "today_trades": t_cnt,
                "today_net_pnl_inr": round(t_tot, 2),
                "today_delta_vs_live_inr": 0.0 if is_live else round(t_tot - t_base, 2),
                "trades": c_cnt,
                "win_rate_pct": round((c_wins / c_cnt) * 100.0, 1) if c_cnt > 0 else 0.0,
                "net_pnl_inr": round(c_tot, 2),
                "avg_pnl_inr": round(c_tot / c_cnt, 2) if c_cnt > 0 else 0.0,
                "delta_vs_live_inr": 0.0 if is_live else round(c_tot - c_base, 2),
                "tracking_open": int(cum_buckets["tracking"].get(vid, 0)),
                "censored": int(cum_buckets["censored"].get(vid, 0)),
            }
        )

    active_rows = [r for r in rows if r["trades"] > 0]
    if active_rows:
        leader = max(
            active_rows,
            key=lambda r: (r["delta_vs_live_inr"], r["net_pnl_inr"], 1 if r["is_live"] else 0),
        )
        leader_id = str(leader["id"])
        leader_label = str(leader["label"])
        leader_delta = float(leader["delta_vs_live_inr"])
    else:
        leader_id = ""
        leader_label = "Awaiting paired trades"
        leader_delta = 0.0

    return {
        "start_date": start_date,
        "end_date": end_date,
        "today_date": today_date,
        "day_num": day_num,
        "duration_days": duration_days,
        "lane": lf or "ALL",
        "leader_id": leader_id,
        "leader_label": leader_label,
        "leader_delta_inr": leader_delta,
        "variants": rows,
    }


def _iter_code_files(root: Optional[Path] = None) -> List[Path]:
    base = PKG_DIR if root is None else root
    files: List[Path] = []
    for sub in (".", "core", "feed", "strategy", "execution", "shadow", "dashboard"):
        d = base / sub if sub != "." else base
        if d.is_dir():
            for fp in d.glob("*.py"):
                if fp.name not in _CODE_WATCH_EXCLUDES:
                    files.append(fp)
    tpl_dir = base / "dashboard" / "templates"
    if tpl_dir.is_dir():
        files.extend(tpl_dir.glob("*.html"))
    static_dir = base / "dashboard" / "static"
    if static_dir.is_dir():
        files.extend(static_dir.glob("*.js"))
        files.extend(static_dir.glob("*.css"))
    return files


def _snapshot_code_mtimes(root: Optional[Path] = None) -> Dict[str, float]:
    base = PKG_DIR if root is None else root
    snap: Dict[str, float] = {}
    for fp in _iter_code_files(base):
        try:
            snap[fp.relative_to(base).as_posix()] = fp.stat().st_mtime
        except OSError:
            continue
    return snap


def _detect_code_changes(
    boot_mtimes: Dict[str, float], root: Optional[Path] = None
) -> Dict[str, Any]:
    base = PKG_DIR if root is None else root
    changed: List[str] = []
    latest_mtime = 0.0
    for fp in _iter_code_files(base):
        try:
            cur_mtime = fp.stat().st_mtime
        except OSError:
            continue
        rel = fp.relative_to(base).as_posix()
        prev = boot_mtimes.get(rel)
        if prev is None or cur_mtime > prev + 0.01:
            changed.append(rel)
            if cur_mtime > latest_mtime:
                latest_mtime = cur_mtime
    changed.sort()
    changed_at = (
        datetime.fromtimestamp(latest_mtime, tz=IST).strftime("%H:%M:%S")
        if latest_mtime > 0.0
        else None
    )
    return {
        "code_changed": bool(changed),
        "changed_files": changed,
        "changed_at": changed_at,
    }


def _partition_trades_by_session(
    all_trades: List[Dict[str, Any]],
    today_iso: str,
    month_start_iso: str,
    rdir: Path,
) -> Tuple[float, float, List[Dict[str, Any]], Optional[str]]:
    pnl_before_month = 0.0
    pnl_before_today = 0.0
    today_trades: List[Dict[str, Any]] = []
    last_prior_session: Optional[str] = None
    for t in all_trades:
        t_date = str(t.get("exit_ts") or t.get("entry_ts") or "")[:10]
        if len(t_date) != 10:
            continue
        net = float(t.get("net_pnl_inr", 0.0))
        if t_date < month_start_iso:
            pnl_before_month += net
        if t_date < today_iso:
            pnl_before_today += net
            if last_prior_session is None or t_date > last_prior_session:
                last_prior_session = t_date
        elif t_date == today_iso:
            today_trades.append(t)
    if last_prior_session is None:
        last_prior_session = next(
            (d for d in _available_dates(rdir) if d < today_iso), None
        )
    return pnl_before_month, pnl_before_today, today_trades, last_prior_session


def _compute_peak_deployed(
    today_trades: List[Dict[str, Any]],
    open_positions: List[Dict[str, Any]],
    deployed: float,
) -> float:
    events: List[tuple[str, int, float]] = []
    for t in today_trades:
        notional = (
            float(t.get("entry_fill", 0.0))
            * int(t.get("lots", 0))
            * int(t.get("lot_size", 0))
        )
        if notional > 0:
            e_ts = str(t.get("entry_ts") or "")
            events.append((e_ts, 1, notional))
            events.append((str(t.get("exit_ts") or e_ts), 0, -notional))
    for p in open_positions:
        notional = (
            float(p.get("entry_fill", 0.0))
            * int(p.get("lots", 0))
            * int(p.get("lot_size", 0))
        )
        if notional > 0:
            events.append((str(p.get("entry_ts") or ""), 1, notional))
    events.sort(key=lambda item: (item[0], item[1]))
    running_deployed = 0.0
    peak_deployed = deployed
    for _, _, delta in events:
        running_deployed += delta
        peak_deployed = max(peak_deployed, running_deployed)
    return round(max(0.0, peak_deployed), 2)


def _compute_capital_summary(
    rdir: Path,
    open_positions: List[Dict[str, Any]],
    now_ist: Optional[datetime] = None,
) -> Dict[str, Any]:
    now = now_ist or clock.now_ist()
    today_iso = now.date().isoformat()
    month_start_iso = f"{today_iso[:7]}-01"

    base_capital = round(float(cfg.ACCOUNT_CAPITAL_RS), 2)
    capital_by_lane = {
        "MCX_CRUDE": round(float(cfg.PROFILES["CRUDEOIL"].capital_rs), 2),
        "MCX_NATGAS": round(float(cfg.PROFILES["NATGASMINI"].capital_rs), 2),
        "NSE_STOCKS": round(float(cfg.PROFILES["NSE_STOCK"].capital_rs), 2),
    }
    session_capital_by_lane = {
        "MCX_CRUDE": round(
            float(RiskManager.effective_lane_capital(cfg.PROFILES["CRUDEOIL"], now)), 2
        ),
        "MCX_NATGAS": round(
            float(RiskManager.effective_lane_capital(cfg.PROFILES["NATGASMINI"], now)),
            2,
        ),
        "NSE_STOCKS": round(
            float(RiskManager.effective_lane_capital(cfg.PROFILES["NSE_STOCK"], now)), 2
        ),
    }

    all_trades = _read_jsonl_all(rdir / "trades.jsonl")

    pnl_before_month, pnl_before_today, today_trades, last_prior_session = (
        _partition_trades_by_session(all_trades, today_iso, month_start_iso, rdir)
    )
    today_trades.sort(key=lambda t: str(t.get("exit_ts") or t.get("entry_ts") or ""))
    today_closed = len(today_trades)
    today_wins = sum(1 for t in today_trades if float(t.get("net_pnl_inr", 0.0)) > 0)
    today_losses = today_closed - today_wins
    today_win_rate = (
        round((today_wins / today_closed) * 100.0, 1) if today_closed else 0.0
    )
    today_realised_pnl = round(
        sum(float(t.get("net_pnl_inr", 0.0)) for t in today_trades), 2
    )

    cum = 0.0
    peak = 0.0
    max_dd = 0.0
    for t in today_trades:
        cum += float(t.get("net_pnl_inr", 0.0))
        peak = max(peak, cum)
        max_dd = max(max_dd, peak - cum)

    monthly_starting_capital = round(base_capital + pnl_before_month, 2)
    starting_capital = round(base_capital + pnl_before_today, 2)
    current_capital = round(starting_capital + today_realised_pnl, 2)

    open_list = open_positions or []
    deployed = round(
        sum(
            float(p.get("entry_fill", 0.0))
            * int(p.get("lots", 0))
            * int(p.get("lot_size", 0))
            for p in open_list
        ),
        2,
    )
    free = round(current_capital - deployed, 2)
    peak_deployed = _compute_peak_deployed(today_trades, open_list, deployed)
    peak_deployed_pct = round((peak_deployed / max(1.0, current_capital)) * 100.0, 1)

    hm = clock.hhmm(now)
    market_closed = (now.weekday() >= 5) or not (855 <= hm <= 2355)

    ng_start = int(cfg.PROFILES["NATGASMINI"].entry_start_hhmm)
    nse_end = int(cfg.NSE_SESSION_END_HHMM)
    pool_k = f"₹{round(base_capital / 1000):.0f}k"
    crude_k = f"₹{round(session_capital_by_lane['MCX_CRUDE'] / 1000):.0f}k"
    ng_k = f"₹{round(session_capital_by_lane['MCX_NATGAS'] / 1000):.0f}k"
    nse_k = f"₹{round(session_capital_by_lane['NSE_STOCKS'] / 1000):.0f}k"

    if market_closed:
        session_phase = "Standby (Market Closed)"
        session_pool_display = f"{pool_k} Shared"
        session_pool_sub = "Markets closed · Shared capital pool"
    elif hm < ng_start:
        session_phase = "Morning · NSE + Crude"
        session_pool_display = f"NSE {nse_k} · Crude {crude_k}"
        session_pool_sub = f"{pool_k} shared pool · NatGas off until 1:30 PM"
    elif hm < nse_end:
        session_phase = "Midday · All 3 Lanes"
        session_pool_display = f"{pool_k} Shared"
        session_pool_sub = f"Caps: NSE {nse_k} · Crude {crude_k} · Gas {ng_k}"
    else:
        session_phase = "Evening · Crude + NatGas"
        session_pool_display = f"{pool_k} Shared"
        session_pool_sub = f"MCX: Crude ≤{crude_k} · Gas ≤{ng_k} · NSE off"

    max_acct_loss = cfg.compute_account_max_daily_loss_rs(starting_capital)
    loss_used = abs(min(0.0, today_realised_pnl))
    account_loss_remaining_rs = round(max(0.0, max_acct_loss - loss_used), 2)
    account_loss_used_pct = round(
        min(100.0, (loss_used / max(1.0, max_acct_loss)) * 100.0), 1
    )

    return {
        "base_capital": base_capital,
        "account_max_daily_loss_pct": round(
            float(cfg.ACCOUNT_MAX_DAILY_LOSS_PCT) * 100.0, 2
        ),
        "account_max_daily_loss_rs": round(max_acct_loss, 2),
        "account_loss_remaining_rs": account_loss_remaining_rs,
        "account_loss_used_pct": account_loss_used_pct,
        "session_phase": session_phase,
        "session_pool_display": session_pool_display,
        "session_pool_sub": session_pool_sub,
        "capital_by_lane": capital_by_lane,
        "session_capital_by_lane": session_capital_by_lane,
        "monthly_starting_capital": monthly_starting_capital,
        "starting_capital": starting_capital,
        "current_capital": current_capital,
        "today_realised_pnl": today_realised_pnl,
        "today_closed": today_closed,
        "today_wins": today_wins,
        "today_losses": today_losses,
        "today_win_rate": today_win_rate,
        "today_peak_pnl": round(peak, 2),
        "today_max_dd": round(max_dd, 2),
        "deployed": deployed,
        "free": free,
        "peak_deployed": peak_deployed,
        "peak_deployed_pct": peak_deployed_pct,
        "market_closed": market_closed,
        "last_completed_session_date": last_prior_session,
    }


def _filter_trades(
    rows: List[Dict[str, Any]], args: Dict[str, str]
) -> List[Dict[str, Any]]:
    date_from = (args.get("date_from") or "").strip()
    date_to = (args.get("date_to") or "").strip()
    version = (args.get("version") or "").strip()
    lane = (args.get("lane") or "").strip().upper()
    setup = (args.get("setup") or "").strip().upper()
    exit_rsn = (args.get("exit_reason") or "").strip().upper()
    outcome = (args.get("outcome") or "").strip().upper()

    out: List[Dict[str, Any]] = []
    for t in rows:
        t_date = str(t.get("exit_ts") or t.get("entry_ts") or "")[:10]
        if date_from and t_date < date_from:
            continue
        if date_to and t_date > date_to:
            continue
        if (
            version
            and version != "ALL"
            and str(t.get("strategy_version") or "legacy") != version
        ):
            continue
        if lane and lane != "ALL" and str(t.get("lane") or "").upper() != lane:
            continue
        if (
            setup
            and setup != "ALL"
            and str(t.get("setup_reason") or "").upper() != setup
        ):
            continue
        if (
            exit_rsn
            and exit_rsn != "ALL"
            and str(t.get("exit_reason") or "").upper() != exit_rsn
        ):
            continue
        if outcome == "WIN" and float(t.get("net_pnl_inr", 0.0)) <= 0:
            continue
        if outcome == "LOSS" and float(t.get("net_pnl_inr", 0.0)) > 0:
            continue
        out.append(t)
    return out


# =============================================================================
# SAFE CONTROL WORKBENCH: trading_params.py AST-SAFE PATCHER + CHECKPOINTS
# =============================================================================

_EDITABLE_SCALARS = {
    "ACCOUNT_CAPITAL_RS": float,
    "ACCOUNT_MAX_DAILY_LOSS_PCT": float,
    "ACCOUNT_MAX_DAILY_LOSS_RS": float,
    "PROFIT_LOCK_CONFIRM_TICKS": int,
    "OPT_STOP_DEEP_BREACH_R": float,
    "MAX_FRICTION_SPREAD_R": float,
    "MAX_FRICTION_FEE_R": float,
    "MAX_FRICTION_TOTAL_R": float,
    "SHADOW_GHOST_LAB_ENABLED": bool,
}

_EDITABLE_PROFILE_KEYS = {
    "capital_rs": float,
    "max_daily_loss_rs": float,
    "max_lots_cap": int,
    "max_concurrent": int,
    "max_daily_trades": int,
    "min_vol_ratio": float,
    "adx_min": float,
    "sl_atr_mult": float,
    "min_opt_risk_pct": float,
    "max_opt_risk_pct": float,
    "rung03_arm_r": float,
    "rung03_floor_r": float,
    "rung1_arm_r": float,
    "rung1_floor_r": float,
    "rung2_arm_r": float,
    "rung2_floor_r": float,
    "post_rung2_trail_r": float,
    "post_rung2_trail_max_inr": float,
    "rung3_target_r": float,
    "opt_stop_confirm_ticks": int,
}


def _active_profile_keys(_p: cfg.AssetProfile) -> List[str]:
    return list(_EDITABLE_PROFILE_KEYS)


def _read_params_payload(rdir: Optional[Path] = None) -> Dict[str, Any]:
    exp_state = (
        load_experiments(rdir) if rdir is not None else {"active": {}, "history": []}
    )
    return {
        "strategy_version": cfg.STRATEGY_VERSION,
        "checkpoint": cfg.STRATEGY_CHECKPOINT,
        "code_freeze_until": getattr(cfg, "CODE_FREEZE_UNTIL", ""),
        "scalars": {k: getattr(cfg, k) for k in _EDITABLE_SCALARS},
        "profiles": {
            pk: {f: getattr(p, f) for f in _active_profile_keys(p)}
            for pk, p in cfg.PROFILES.items()
        },
        "filter_action": dict(cfg.FILTER_ACTION),
        "filter_action_by_profile": {
            pk: dict(cfg.FILTER_ACTION_BY_PROFILE.get(pk) or {})
            for pk in ("CRUDEOIL", "NATGASMINI", "NSE_STOCK")
        },
        "experiments": exp_state,
    }


def _patch_scalar_params(src: str, scalars: Dict[str, Any]) -> str:
    for name, val in scalars.items():
        if name not in _EDITABLE_SCALARS:
            continue
        caster = _EDITABLE_SCALARS[name]
        if caster is bool:
            casted = (
                val.strip().lower() in ("true", "1", "yes", "on")
                if isinstance(val, str)
                else bool(val)
            )
        else:
            casted = caster(val)
            if isinstance(casted, float) and not math.isfinite(casted):
                raise ValueError(f"Non-finite float value for {name}: {val}")
        lit = (
            "True"
            if (caster is bool and casted)
            else ("False" if caster is bool else repr(casted))
        )
        pattern = re.compile(
            rf"^({re.escape(name)}\s*(?::[^=]+)?=\s*)([^\n#]+)", re.MULTILINE
        )
        src, n = pattern.subn(rf"\g<1>{lit}", src, count=1)
        if n == 0:
            raise ValueError(f"Parameter {name} not found in trading_params.py")
    return src


def _patch_filter_action_block(src: str, filter_action: Dict[str, Any]) -> str:
    m_fa = re.search(r"(FILTER_ACTION\s*(?::[^=]+)?=\s*\{)(.*?)(\n\})", src, re.DOTALL)
    if not m_fa:
        return src
    fa_body = m_fa.group(2)
    for fname, mode in filter_action.items():
        mode_u = str(mode).upper().strip()
        if mode_u not in ("LIVE", "SHADOW", "OFF"):
            raise ValueError(f"Invalid filter mode for {fname}: {mode_u}")
        pattern = re.compile(rf'("{re.escape(fname)}"\s*:\s*")([A-Z]+)(")')
        fa_body, _ = pattern.subn(rf"\g<1>{mode_u}\g<3>", fa_body, count=1)
    return src[: m_fa.start(2)] + fa_body + src[m_fa.end(2) :]


def _clean_profile_filter_overrides(pk: str, p_ov: Any) -> Dict[str, str]:
    src_ov = (
        p_ov
        if isinstance(p_ov, dict)
        else dict(cfg.FILTER_ACTION_BY_PROFILE.get(pk) or {})
    )
    clean_ov: Dict[str, str] = {}
    for fn, mode in src_ov.items():
        if fn not in cfg.FILTER_ACTION:
            continue
        mode_u = str(mode or "").upper().strip()
        if not mode_u or mode_u == "INHERIT":
            continue
        if mode_u not in ("LIVE", "SHADOW", "OFF"):
            raise ValueError(f"Invalid per-lane filter mode for {pk}.{fn}: {mode_u}")
        clean_ov[fn] = mode_u
    return clean_ov


def _patch_filter_by_profile_block(src: str, raw_map: Dict[str, Any]) -> str:
    m_fap = re.search(
        r"(FILTER_ACTION_BY_PROFILE\s*(?::[^=]+)?=\s*\{)(.*?)(\n\})", src, re.DOTALL
    )
    if not m_fap:
        return src
    lines_out = []
    for pk in ("CRUDEOIL", "NATGASMINI", "NSE_STOCK"):
        clean_ov = _clean_profile_filter_overrides(pk, raw_map.get(pk))
        inner = ", ".join(f'"{k}": "{v}"' for k, v in clean_ov.items())
        lines_out.append(f'    "{pk}": {{{inner}}},')
    new_fap_body = "\n" + "\n".join(lines_out)
    return src[: m_fap.start(2)] + new_fap_body + src[m_fap.end(2) :]


def _patch_single_profile_block(pc_body: str, pk: str, fields: Dict[str, Any]) -> str:
    m_blk = re.search(
        rf'("{re.escape(pk)}"\s*:\s*\{{)(.*?)(\n\s*\}},)', pc_body, re.DOTALL
    )
    if not m_blk:
        return pc_body
    blk_body = m_blk.group(2)
    for field_name, fval in fields.items():
        if field_name not in _EDITABLE_PROFILE_KEYS:
            continue
        casted = _EDITABLE_PROFILE_KEYS[field_name](fval)
        if isinstance(casted, float) and not math.isfinite(casted):
            raise ValueError(f"Non-finite float value for {pk}.{field_name}: {fval}")
        fpat = re.compile(rf'("{re.escape(field_name)}"\s*:\s*)([0-9eE._+-]+)')
        blk_body, _ = fpat.subn(rf"\g<1>{repr(casted)}", blk_body, count=1)
    return pc_body[: m_blk.start(2)] + blk_body + pc_body[m_blk.end(2) :]


def _patch_profile_configs_block(src: str, profiles: Dict[str, Any]) -> str:
    m_pc = re.search(
        r"(PROFILE_CONFIGS\s*(?::[^=]+)?=\s*\{)(.*?)(\n\})", src, re.DOTALL
    )
    if not m_pc:
        return src
    pc_body = m_pc.group(2)
    for pk, fields in profiles.items():
        if pk in ("CRUDEOIL", "NATGASMINI", "NSE_STOCK") and isinstance(fields, dict):
            pc_body = _patch_single_profile_block(pc_body, pk, fields)
    return src[: m_pc.start(2)] + pc_body + src[m_pc.end(2) :]


def _render_updated_params_source(orig_src: str, updates: Dict[str, Any]) -> str:
    """Safely updates scalar assignments, FILTER_ACTION, FILTER_ACTION_BY_PROFILE,
    and PROFILE_CONFIGS fields.
    """
    src = _patch_scalar_params(orig_src, updates.get("scalars") or {})
    if updates.get("filter_action"):
        src = _patch_filter_action_block(src, updates["filter_action"])
    if isinstance(updates.get("filter_action_by_profile"), dict):
        src = _patch_filter_by_profile_block(src, updates["filter_action_by_profile"])
    if updates.get("profiles"):
        src = _patch_profile_configs_block(src, updates["profiles"])
    ast.parse(src)
    return src


def _extract_top_level_assignment(
    node: ast.stmt,
) -> Tuple[Optional[str], Optional[ast.expr]]:
    if (
        isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
    ):
        return node.targets[0].id, node.value
    if (
        isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and node.value is not None
    ):
        return node.target.id, node.value
    return None, None


def _validate_params_source(src: str) -> None:
    """Statically parses and validates candidate trading_params.py via AST before
    writing
    to disk.
    """
    tree = ast.parse(src)
    req_dicts = ("PROFILE_CONFIGS", "FILTER_ACTION")
    found_dicts: set[str] = set()
    for node in tree.body:
        target_name, value_node = _extract_top_level_assignment(node)
        if target_name is None or value_node is None:
            continue
        for sub in ast.walk(value_node):
            if isinstance(sub, ast.Name) and sub.id.lower() in ("nan", "inf"):
                raise ValueError(f"Non-finite identifier {sub.id!r} in {target_name}")
        if target_name in req_dicts:
            if not isinstance(value_node, ast.Dict):
                raise ValueError(
                    f"Candidate trading_params.py {target_name} must be a dict literal"
                )
            found_dicts.add(target_name)
    for req_dict in req_dicts:
        if req_dict not in found_dicts:
            raise ValueError(f"Candidate trading_params.py missing dict {req_dict}")


def _list_checkpoints(rdir: Path) -> List[Dict[str, Any]]:
    cp_file = rdir / "checkpoints.jsonl"
    items = _read_jsonl_tail(cp_file, limit=30)
    return items


_QUANT_BRIEF_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _quant_briefs_dir(rdir: Path) -> Path:
    return rdir / "quant_briefs"


def _list_quant_brief_dates(rdir: Path) -> List[str]:
    bdir = _quant_briefs_dir(rdir)
    if not bdir.is_dir():
        return []
    dates = [
        fp.stem
        for fp in bdir.glob("*.md")
        if fp.is_file() and _QUANT_BRIEF_DATE_RE.fullmatch(fp.stem)
    ]
    dates.sort(reverse=True)
    return dates


def _load_quant_brief_read_state(rdir: Path) -> List[str]:
    state_file = _quant_briefs_dir(rdir) / ".read_state.json"
    if not state_file.is_file():
        return []
    try:
        raw = json.loads(state_file.read_text(encoding="utf-8"))
        keys = raw.get("dismissed_keys", []) if isinstance(raw, dict) else []
        return [str(k) for k in keys if isinstance(k, str) and k.strip()]
    except Exception:
        return []


def _dismiss_quant_brief_key(rdir: Path, version_key: str) -> List[str]:
    bdir = _quant_briefs_dir(rdir)
    bdir.mkdir(parents=True, exist_ok=True)
    keys = _load_quant_brief_read_state(rdir)
    if version_key and version_key not in keys:
        keys.append(version_key)
    keys = keys[-100:]
    state_file = bdir / ".read_state.json"
    atomic_write_json(
        state_file,
        {
            "dismissed_keys": keys,
            "updated_at": clock.now_ist().isoformat(),
        },
        indent=2,
    )
    return keys


def _extract_quant_brief_title(md_text: str, date_str: str) -> str:
    for ln in md_text.splitlines()[:25]:
        s = ln.strip()
        if s.startswith("#"):
            cleaned = s.lstrip("#").strip()
            if cleaned:
                return cleaned[:140]
    return f"Quant Brief — {date_str}"


def _get_quant_brief_status(rdir: Path) -> Dict[str, Any]:
    dates = _list_quant_brief_dates(rdir)
    if not dates:
        return {
            "available": False,
            "unread": False,
            "date": None,
            "title": "",
            "version_key": "",
            "updated_at": None,
            "available_dates": [],
        }
    latest_date = dates[0]
    fp = _quant_briefs_dir(rdir) / f"{latest_date}.md"
    try:
        st_stat = fp.stat()
        version_key = f"{latest_date}:{st_stat.st_mtime_ns}"
        updated_at = datetime.fromtimestamp(st_stat.st_mtime, tz=IST).strftime(
            "%H:%M IST"
        )
        with fp.open("r", encoding="utf-8", errors="replace") as fh:
            head = fh.read(2048)
        title = _extract_quant_brief_title(head, latest_date)
    except OSError:
        return {
            "available": False,
            "unread": False,
            "date": None,
            "title": "",
            "version_key": "",
            "updated_at": None,
            "available_dates": [],
        }
    dismissed = set(_load_quant_brief_read_state(rdir))
    return {
        "available": True,
        "unread": version_key not in dismissed,
        "date": latest_date,
        "title": title,
        "version_key": version_key,
        "updated_at": updated_at,
        "available_dates": dates[:30],
    }


_SETUP_HUMAN_PY = {
    "US_RANGE_BO": "US Range Breakout",
    "SWEEP_VWAP_TRAP": "Sweep VWAP Trap",
    "ORB_5M": "5m Opening Range Breakout",
    "NR_SQUEEZE_BO": "NR Squeeze Breakout",
    "DONCHIAN_5M": "5m Breakout",
    "DONCHIAN_15M": "15m Breakout",
    "PDHL_5M": "Prior Day High/Low",
    "PDHL_15M": "15m Prior Day H/L",
    "VWAP_RECLAIM_REV": "VWAP Reclaim",
    "EMA_PULLBACK_5M": "EMA Pullback",
    "EMA_PULLBACK": "EMA Pullback",
    "FAILED_BO_REV": "Failed Breakout Reversal",
}
_LANE_SHORT_PY = {
    "MCX_CRUDE": "Crude",
    "MCX_NATGAS": "NatGas",
    "NSE_STOCKS": "NSE",
}


def _human_setup_py(code: str) -> str:
    return _SETUP_HUMAN_PY.get(code, str(code or "Unknown").replace("_", " "))


def _human_lane_py(code: str) -> str:
    return _LANE_SHORT_PY.get(code, str(code or "Unknown").replace("_", " "))


def _fmt_inr_py(val: float, signed: bool = False) -> str:
    n = round(float(val or 0.0))
    abs_s = f"{abs(n):,}"
    if n < 0:
        return f"-₹{abs_s}"
    return f"+₹{abs_s}" if (signed and n > 0) else f"₹{abs_s}"


def _calc_trade_slice_stats(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    n = len(rows)
    if n == 0:
        return empty_trade_stats(
            fee_per_trade_inr=0.0,
            sum_net_r=0.0,
            avg_1r_inr=0.0,
            breakeven_slip_r=0.0,
            breakeven_slip_inr=0.0,
            breakeven_slip_pct_of_1r=0.0,
            slip_005_net_inr=0.0,
            slip_010_net_inr=0.0,
            top4_net_inr=0.0,
            rest_net_inr=0.0,
            rest_count=0,
            peak_pnl_inr=0.0,
            peak_pnl_r=0.0,
            max_dd_inr=0.0,
            max_dd_r=0.0,
            max_dd_pct_of_cap=0.0,
            peak_giveback_inr=0.0,
            peak_giveback_pct=0.0,
            return_to_dd=0.0,
            downside_dev_inr=0.0,
            downside_dev_r=0.0,
            worst_trade_inr=0.0,
            worst_trade_r=0.0,
            worst_trade_pct_of_loss=0.0,
            worst_trade_sym="",
            avg_mfe_r=0.0,
            avg_mae_r=0.0,
            edge_ratio=0.0,
        )
    wins = 0
    gross = 0.0
    charges = 0.0
    net = 0.0
    sum_r = 0.0
    sum_1r = 0.0
    sum_mfe = 0.0
    sum_mae = 0.0
    gross_wins = 0.0
    gross_losses = 0.0
    slip_005_cost = 0.0
    slip_010_cost = 0.0
    nets: List[float] = []
    neg_inr_sq: List[float] = []
    neg_r_sq: List[float] = []
    worst_inr = 0.0
    worst_r = 0.0
    worst_sym = ""

    # Sort chronologically for intraday equity curve & drawdown
    chrono = sorted(
        rows, key=lambda x: str(x.get("exit_ts") or x.get("entry_ts") or "")
    )
    cum_inr = 0.0
    cum_r = 0.0
    peak_inr = 0.0
    peak_r = 0.0
    max_dd_inr = 0.0
    max_dd_r = 0.0
    win_gross_pnl = 0.0

    for t in chrono:
        g = float(t.get("gross_pnl_inr", 0.0) or 0.0)
        ch = float(t.get("charges_inr", 0.0) or 0.0)
        npnl = float(t.get("net_pnl_inr", 0.0) or 0.0)
        nr = float(t.get("net_r", 0.0) or 0.0)
        mfe = max(0.0, float(t.get("mfe_r", 0.0) or 0.0))
        mae = abs(float(t.get("mae_r", 0.0) or 0.0))
        gross += g
        charges += ch
        net += npnl
        sum_r += nr
        sum_mfe += mfe
        sum_mae += mae
        nets.append(npnl)
        if npnl > 0:
            wins += 1
            gross_wins += npnl
            win_gross_pnl += g if g > 0 else (npnl + ch)
        elif npnl < 0:
            gross_losses += abs(npnl)
            neg_inr_sq.append(npnl * npnl)
            neg_r_sq.append(nr * nr)
            if npnl < worst_inr:
                worst_inr = npnl
                worst_r = nr
                worst_sym = str(t.get("trading_symbol") or t.get("symbol") or "")

        cum_inr += npnl
        cum_r += nr
        peak_inr = max(peak_inr, cum_inr)
        peak_r = max(peak_r, cum_r)
        max_dd_inr = max(max_dd_inr, peak_inr - cum_inr)
        max_dd_r = max(max_dd_r, peak_r - cum_r)

        r_pts = float(t.get("initial_opt_risk_pts", 0.0) or 0.0)
        qty = int(t.get("lots", 0) or 0) * int(t.get("lot_size", 0) or 0)
        one_r = r_pts * qty
        if one_r <= 0 and abs(nr) > 0.01:
            one_r = abs(npnl / nr)
        sum_1r += one_r
        slip_005_cost += 0.05 * one_r
        slip_010_cost += 0.10 * one_r

    nets.sort(reverse=True)
    top_k = min(4, n)
    top4 = sum(nets[:top_k])
    rest = sum(nets[top_k:])
    exp_r = sum_r / n
    pf = (
        (gross_wins / gross_losses)
        if gross_losses > 0
        else (99.0 if gross_wins > 0 else 0.0)
    )
    fee_drag = compute_fee_drag_pct(charges, win_gross_pnl)
    dd_pcts = compute_max_dd_pcts(max_dd_inr)
    max_dd_pct_cap = dd_pcts["max_dd_pct_of_cap"]
    max_dd_pct_eq = dd_pcts["max_dd_pct_of_equity"]
    peak_giveback_inr = max(0.0, peak_inr - net) if peak_inr > 0 else 0.0
    peak_giveback_pct = (peak_giveback_inr / peak_inr * 100.0) if peak_inr > 0 else 0.0
    ret_to_dd = (net / max_dd_inr) if max_dd_inr > 0 else (99.0 if net > 0 else 0.0)
    downside_dev_inr = math.sqrt(sum(neg_inr_sq) / n) if neg_inr_sq else 0.0
    downside_dev_r = math.sqrt(sum(neg_r_sq) / n) if neg_r_sq else 0.0
    worst_pct_loss = (
        (abs(worst_inr) / gross_losses * 100.0)
        if (gross_losses > 0 and worst_inr < 0)
        else 0.0
    )
    avg_mfe_r = sum_mfe / n
    avg_mae_r = sum_mae / n
    edge_ratio = (avg_mfe_r / avg_mae_r) if avg_mae_r > 0.01 else 0.0

    return {
        "trades": n,
        "wins": wins,
        "losses": n - wins,
        "win_rate_pct": round((wins / n) * 100.0, 1),
        "gross_pnl_inr": round(gross, 2),
        "charges_inr": round(charges, 2),
        "net_pnl_inr": round(net, 2),
        "fee_drag_pct": round(fee_drag, 2),
        "fee_per_trade_inr": round(charges / n, 1),
        "sum_net_r": round(sum_r, 2),
        "expectancy_r": round(exp_r, 3),
        "profit_factor": round(pf, 2),
        "avg_1r_inr": round(sum_1r / n, 1),
        "breakeven_slip_r": round(exp_r, 3),
        "breakeven_slip_inr": round(net / n, 1),
        "breakeven_slip_pct_of_1r": round(exp_r * 100.0, 1),
        "slip_005_net_inr": round(net - slip_005_cost, 2),
        "slip_010_net_inr": round(net - slip_010_cost, 2),
        "top4_net_inr": round(top4, 2),
        "rest_net_inr": round(rest, 2),
        "rest_count": max(0, n - top_k),
        "peak_pnl_inr": round(peak_inr, 2),
        "peak_pnl_r": round(peak_r, 2),
        "max_dd_inr": round(max_dd_inr, 2),
        "max_dd_r": round(max_dd_r, 2),
        "max_dd_pct_of_cap": round(max_dd_pct_cap, 2),
        "max_dd_pct_of_equity": round(max_dd_pct_eq, 2),
        "peak_giveback_inr": round(peak_giveback_inr, 2),
        "peak_giveback_pct": round(peak_giveback_pct, 1),
        "return_to_dd": round(ret_to_dd, 2),
        "downside_dev_inr": round(downside_dev_inr, 1),
        "downside_dev_r": round(downside_dev_r, 2),
        "worst_trade_inr": round(worst_inr, 2),
        "worst_trade_r": round(worst_r, 2),
        "worst_trade_pct_of_loss": round(worst_pct_loss, 1),
        "worst_trade_sym": worst_sym,
        "avg_mfe_r": round(avg_mfe_r, 2),
        "avg_mae_r": round(avg_mae_r, 2),
        "edge_ratio": round(edge_ratio, 2),
    }


def _build_ops_health_summary(
    rdir: Path,
    target_date: str,
    md_text: str = "",
    boot_ts: Optional[float] = None,
    code_changed: bool = False,
) -> Dict[str, Any]:
    """Summarizes session daemon_alerts.jsonl and resolves CLEAN vs FIXED vs
    FIXED_RESTART
    vs ACTIVE.
    """
    alerts = _read_jsonl_all(rdir / "daemon_alerts.jsonl")
    day_errors: List[Dict[str, Any]] = []
    day_warns: List[Dict[str, Any]] = []
    for rec in alerts:
        ts_s = str(rec.get("ts") or "")
        if not ts_s.startswith(target_date):
            continue
        lvl = str(rec.get("level") or "").upper()
        if lvl in ("ERROR", "CRITICAL"):
            day_errors.append(rec)
        elif lvl == "WARNING":
            day_warns.append(rec)

    err_count = len(day_errors)
    warn_count = len(day_warns)
    if err_count == 0:
        return {
            "status": "CLEAN",
            "badge": "Ops: System Clean",
            "tone": "green",
            "error_count": 0,
            "warn_count": warn_count,
            "last_error_ts": None,
            "summary": "Zero daemon errors logged this session.",
        }

    last_err = day_errors[-1]
    last_err_ts_str = str(last_err.get("ts") or "")
    last_err_dt = _parse_iso_ts(last_err_ts_str)
    last_err_epoch = last_err_dt.timestamp() if last_err_dt is not None else None
    top_title = str(last_err.get("title") or "Daemon Error")
    top_msg = str(last_err.get("message") or "")

    # Determine whether the logged errors are already fixed:
    # 1) All errors occurred before the current process boot_ts (restarted cleanly with
    # 0 post-boot errors)
    restarted_clean = bool(
        boot_ts is not None and last_err_epoch is not None and boot_ts > last_err_epoch
    )
    # 2) The Quant Brief markdown explicitly marks the ops issue as FIXED / Patched /
    # Resolved
    md_marks_fixed = bool(
        re.search(r"\b(FIXED|PATCHED|RESOLVED)\b", md_text, flags=re.IGNORECASE)
        and re.search(
            r"(watchdog|daemon_alerts|ops|system health)",
            md_text,
            flags=re.IGNORECASE,
        )
    )
    is_fixed = restarted_clean or md_marks_fixed

    first_hhmm = str(day_errors[0].get("ts") or "")[11:16]
    last_hhmm = last_err_ts_str[11:16]
    win_txt = (
        f"{first_hhmm}–{last_hhmm} IST" if (first_hhmm and last_hhmm) else target_date
    )

    if is_fixed and code_changed:
        return {
            "status": "FIXED_RESTART",
            "badge": "Ops: Fixed · Restart Pending",
            "tone": "amber",
            "error_count": err_count,
            "warn_count": warn_count,
            "last_error_ts": last_err_ts_str,
            "summary": (
                f"{err_count:,} {top_title} logs ({win_txt}) patched in code — restart "
                "daemon to activate."
            ),
        }
    if is_fixed:
        return {
            "status": "FIXED",
            "badge": "Ops: Fixed",
            "tone": "green",
            "error_count": err_count,
            "warn_count": warn_count,
            "last_error_ts": last_err_ts_str,
            "summary": (
                f"{err_count:,} {top_title} logs ({win_txt}) fixed; 0 active errors."
            ),
        }
    return {
        "status": "ACTIVE",
        "badge": f"Ops: {err_count:,} Active Errors",
        "tone": "red",
        "error_count": err_count,
        "warn_count": warn_count,
        "last_error_ts": last_err_ts_str,
        "summary": (
            f"{err_count:,} unresolved {top_title} logs ({win_txt}): {top_msg[:90]}"
        ),
    }


def _summarize_combo_stats(
    combo_key: Tuple[str, str],
    s_rows: List[Dict[str, Any]],
    rolling_trades: List[Dict[str, Any]],
    sess_net: float,
    include_rolling_wr: bool = False,
) -> Dict[str, Any]:
    setup_k, lane_k = combo_key
    r_rows = [
        t
        for t in rolling_trades
        if str(t.get("setup_reason") or "UNKNOWN") == setup_k
        and str(t.get("lane") or "UNKNOWN") == lane_k
    ]
    s_wins = sum(1 for x in s_rows if float(x.get("net_pnl_inr", 0.0) or 0.0) > 0)
    r_wins = sum(1 for x in r_rows if float(x.get("net_pnl_inr", 0.0) or 0.0) > 0)
    r_net = sum(float(x.get("net_pnl_inr", 0.0) or 0.0) for x in r_rows)
    out: Dict[str, Any] = {
        "setup_reason": setup_k,
        "lane": lane_k,
        "session_trades": len(s_rows),
        "session_wins": s_wins,
        "session_net_inr": round(sess_net, 2),
        "session_exp_r": round(
            sum(float(x.get("net_r", 0.0) or 0.0) for x in s_rows)
            / max(1, len(s_rows)),
            2,
        ),
        "rolling_trades": len(r_rows),
        "rolling_wins": r_wins,
        "rolling_net_inr": round(r_net, 2),
    }
    if include_rolling_wr:
        r_exp = sum(float(x.get("net_r", 0.0) or 0.0) for x in r_rows) / max(
            1, len(r_rows)
        )
        out["rolling_win_rate_pct"] = round((r_wins / max(1, len(r_rows))) * 100.0, 1)
        out["rolling_exp_r"] = round(r_exp, 2)
    return out


def _find_session_leak_and_engine(
    session_trades: List[Dict[str, Any]],
    rolling_trades: List[Dict[str, Any]],
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    combo_sess: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for t in session_trades:
        key = (str(t.get("setup_reason") or "UNKNOWN"), str(t.get("lane") or "UNKNOWN"))
        combo_sess.setdefault(key, []).append(t)
    worst_key: Optional[Tuple[str, str]] = None
    worst_net = 0.0
    best_key: Optional[Tuple[str, str]] = None
    best_net = 0.0
    for key, rows in combo_sess.items():
        c_net = sum(float(x.get("net_pnl_inr", 0.0) or 0.0) for x in rows)
        if c_net < worst_net:
            worst_net, worst_key = c_net, key
        if c_net > best_net:
            best_net, best_key = c_net, key
    top_leak = (
        _summarize_combo_stats(
            worst_key,
            combo_sess[worst_key],
            rolling_trades,
            worst_net,
            include_rolling_wr=True,
        )
        if worst_key is not None
        else None
    )
    top_engine = (
        _summarize_combo_stats(
            best_key,
            combo_sess[best_key],
            rolling_trades,
            best_net,
            include_rolling_wr=False,
        )
        if best_key is not None
        else None
    )
    return top_leak, top_engine


def _compute_brief_exit_friction_and_capture(
    session_trades: List[Dict[str, Any]],
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    gs_rows = [
        t
        for t in session_trades
        if str(t.get("exit_reason") or "") == "EXIT_RUNG03_FLOOR"
    ]
    gs_giveback = 0.0
    for t in gs_rows:
        mfe_r = float(t.get("mfe_r", 0.0) or 0.0)
        net_r = float(t.get("net_r", 0.0) or 0.0)
        net_pnl = float(t.get("net_pnl_inr", 0.0) or 0.0)
        one_r = (
            float(t.get("initial_opt_risk_pts", 0.0) or 0.0)
            * int(t.get("lots", 0) or 0)
            * int(t.get("lot_size", 0) or 0)
        )
        if mfe_r > 0 and one_r > 0:
            gs_giveback += compute_trade_giveback(mfe_r, net_r, net_pnl, one_r)[
                "giveback_net_inr"
            ]
    st_rows = [
        t
        for t in session_trades
        if str(t.get("exit_reason") or "") == "EXIT_DEAD_TRADE"
    ]
    exit_friction = {
        "green_shield": {
            "trades": len(gs_rows),
            "net_pnl_inr": round(
                sum(float(x.get("net_pnl_inr", 0.0) or 0.0) for x in gs_rows), 2
            ),
            "charges_inr": round(
                sum(float(x.get("charges_inr", 0.0) or 0.0) for x in gs_rows), 2
            ),
            "giveback_inr": round(gs_giveback, 2),
            "avg_mfe_r": round(
                sum(float(x.get("mfe_r", 0.0) or 0.0) for x in gs_rows)
                / max(1, len(gs_rows)),
                2,
            )
            if gs_rows
            else 0.0,
        },
        "stall_time": {
            "trades": len(st_rows),
            "wins": sum(
                1 for x in st_rows if float(x.get("net_pnl_inr", 0.0) or 0.0) > 0
            ),
            "net_pnl_inr": round(
                sum(float(x.get("net_pnl_inr", 0.0) or 0.0) for x in st_rows), 2
            ),
            "avg_bars": round(
                sum(int(x.get("bars_held", 0) or 0) for x in st_rows)
                / max(1, len(st_rows)),
                1,
            )
            if st_rows
            else 0.0,
        },
    }
    lane_capture: List[Dict[str, Any]] = []
    for lk in ("MCX_CRUDE", "MCX_NATGAS", "NSE_STOCKS"):
        l_rows = [t for t in session_trades if str(t.get("lane") or "") == lk]
        ln = len(l_rows)
        if ln == 0:
            continue
        avg_mfe = sum(float(x.get("mfe_r", 0.0) or 0.0) for x in l_rows) / ln
        avg_net_r = sum(float(x.get("net_r", 0.0) or 0.0) for x in l_rows) / ln
        cap_pct = (avg_net_r / avg_mfe * 100.0) if avg_mfe > 0.05 else 0.0
        lane_capture.append(
            {
                "lane": lk,
                "trades": ln,
                "wins": sum(
                    1 for x in l_rows if float(x.get("net_pnl_inr", 0.0) or 0.0) > 0
                ),
                "net_pnl_inr": round(
                    sum(float(x.get("net_pnl_inr", 0.0) or 0.0) for x in l_rows), 2
                ),
                "avg_mfe_r": round(avg_mfe, 2),
                "avg_net_r": round(avg_net_r, 2),
                "capture_pct": round(cap_pct, 1),
            }
        )
    return exit_friction, lane_capture


def _split_market_pnl(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    nse_n = 0
    nse_net = 0.0
    mcx_n = 0
    mcx_net = 0.0
    for t in rows:
        net_v = float(t.get("net_pnl_inr", 0.0) or 0.0)
        if str(t.get("lane") or "") == "NSE_STOCKS":
            nse_n += 1
            nse_net += net_v
        else:
            mcx_n += 1
            mcx_net += net_v
    return {
        "nse_n": nse_n,
        "nse_net_inr": round(nse_net, 2),
        "mcx_n": mcx_n,
        "mcx_net_inr": round(mcx_net, 2),
    }


def _find_top_ghost_mvp(rdir: Path, target_date: str) -> Optional[Dict[str, Any]]:
    ghost_by_tag: Dict[str, List[float]] = {}
    for g in _read_jsonl_all(rdir / "shadow_ghosts.jsonl"):
        if g.get("exit_mark_source") == "STALE_LAST_KNOWN":
            continue
        dt = str(g.get("exit_ts") or g.get("entry_ts") or "")[:10]
        if dt == target_date:
            tag = str(g.get("tag") or "UNKNOWN")
            ghost_by_tag.setdefault(tag, []).append(
                float(g.get("net_pnl_inr", 0.0) or 0.0)
            )
    top_ghost_mvp: Optional[Dict[str, Any]] = None
    best_saved = 0.0
    for tag, vals in ghost_by_tag.items():
        tot = sum(vals)
        if tot < 0 and abs(tot) > best_saved:
            best_saved = abs(tot)
            top_ghost_mvp = {
                "tag": tag,
                "blocked_count": len(vals),
                "saved_inr": round(abs(tot), 2),
                "blocked_net_inr": round(tot, 2),
            }
    return top_ghost_mvp


def _find_cold_window_rows(
    session_trades: List[Dict[str, Any]], excluded_ids: set[str]
) -> List[Dict[str, Any]]:
    cold_rows: List[Dict[str, Any]] = []
    for t in session_trades:
        if str(t.get("trade_id") or id(t)) in excluded_ids:
            continue
        ets = str(t.get("entry_ts") or "")
        if len(ets) >= 13:
            try:
                hr = int(ets[11:13])
            except ValueError:
                continue
            if hr in (13, 14, 21, 22, 23):
                cold_rows.append(t)
    return cold_rows


def _build_brief_waterfall(
    session_trades: List[Dict[str, Any]],
    sess_stats: Dict[str, Any],
    top_leak: Optional[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    if sess_stats["trades"] <= 0:
        return []
    waterfall: List[Dict[str, Any]] = [
        {
            "label": "Session Gross P&L",
            "detail": (
                f"{sess_stats['trades']} trades · {sess_stats['wins']}W / "
                f"{sess_stats['losses']}L ({sess_stats['win_rate_pct']:.1f}% WR)"
            ),
            "delta_inr": sess_stats["gross_pnl_inr"],
            "running_inr": sess_stats["gross_pnl_inr"],
            "kind": "base",
        },
        {
            "label": "Statutory Charges & STT",
            "detail": (
                f"{_fmt_inr_py(sess_stats['charges_inr'])} "
                f"({sess_stats['fee_drag_pct']:.1f}% of gross) · avg "
                f"{_fmt_inr_py(sess_stats['fee_per_trade_inr'])}/trade"
            ),
            "delta_inr": round(-sess_stats["charges_inr"], 2),
            "running_inr": sess_stats["net_pnl_inr"],
            "kind": "cost",
        },
        {
            "label": "Reported Session Net",
            "detail": (
                f"Exp {sess_stats['expectancy_r']:+.2f}R "
                f"({_fmt_inr_py(sess_stats['breakeven_slip_inr'], True)}/t) · PF "
                f"{sess_stats['profit_factor']:.2f}"
            ),
            "delta_inr": None,
            "running_inr": sess_stats["net_pnl_inr"],
            "kind": "subtotal",
        },
    ]
    running = sess_stats["net_pnl_inr"]
    excluded_ids: set[str] = set()
    if top_leak is not None:
        lk_setup, lk_lane = top_leak["setup_reason"], top_leak["lane"]
        for t in session_trades:
            if (
                str(t.get("setup_reason") or "UNKNOWN") == lk_setup
                and str(t.get("lane") or "UNKNOWN") == lk_lane
            ):
                excluded_ids.add(str(t.get("trade_id") or id(t)))
        add_back = round(-top_leak["session_net_inr"], 2)
        running = round(running + add_back, 2)
        waterfall.append(
            {
                "label": (
                    f"Excl. Top Leak ({_human_setup_py(lk_setup)} · "
                    f"{_human_lane_py(lk_lane)})"
                ),
                "detail": (
                    f"{top_leak['session_trades']} trades removed "
                    f"({top_leak['session_wins']}W)"
                ),
                "delta_inr": add_back,
                "running_inr": running,
                "kind": "whatif",
            }
        )
    cold_rows = _find_cold_window_rows(session_trades, excluded_ids)
    cold_net = round(sum(float(x.get("net_pnl_inr", 0.0) or 0.0) for x in cold_rows), 2)
    if cold_rows and cold_net < 0:
        for t in cold_rows:
            excluded_ids.add(str(t.get("trade_id") or id(t)))
        add_back = round(-cold_net, 2)
        running = round(running + add_back, 2)
        waterfall.append(
            {
                "label": "Excl. Cold Windows (13–15h, 21–23:30h)",
                "detail": f"{len(cold_rows)} additional trades removed",
                "delta_inr": add_back,
                "running_inr": running,
                "kind": "whatif",
            }
        )
    if excluded_ids:
        core_rows = [
            t
            for t in session_trades
            if str(t.get("trade_id") or id(t)) not in excluded_ids
        ]
        c_n = len(core_rows)
        c_w = sum(1 for x in core_rows if float(x.get("net_pnl_inr", 0.0) or 0.0) > 0)
        c_wr = round((c_w / max(1, c_n)) * 100.0, 1) if c_n else 0.0
        waterfall.append(
            {
                "label": "Implied Core Edge Net",
                "detail": f"{c_n} core trades · {c_w}W / {c_n - c_w}L ({c_wr:.1f}% WR)",
                "delta_inr": None,
                "running_inr": running,
                "kind": "core",
            }
        )
    return waterfall


def _build_brief_posture(
    sess_stats: Dict[str, Any],
    roll_stats: Dict[str, Any],
    top_leak: Optional[Dict[str, Any]],
    ops_health: Dict[str, Any],
    freeze_active: bool,
    freeze_until: str,
    rolling_days: int,
) -> Tuple[str, List[Dict[str, str]]]:
    if sess_stats["trades"] <= 0:
        return "", []
    if top_leak is not None:
        core_excl_leak = round(
            sess_stats["net_pnl_inr"] - top_leak["session_net_inr"], 2
        )
        one_big_thing = (
            f"Session closed {_fmt_inr_py(sess_stats['net_pnl_inr'], True)} "
            f"({sess_stats['win_rate_pct']:.1f}% WR, "
            f"PF {sess_stats['profit_factor']:.2f}) after "
            f"{_fmt_inr_py(sess_stats['charges_inr'])} "
            f"({sess_stats['fee_drag_pct']:.1f}% of gross) in fees — "
            f"core setups delivered {_fmt_inr_py(core_excl_leak, True)}, while "
            f"{_human_setup_py(top_leak['setup_reason'])} · "
            f"{_human_lane_py(top_leak['lane'])} "
            f"bled {_fmt_inr_py(top_leak['session_net_inr'], True)} "
            f"({top_leak['rolling_trades']}t cum "
            f"{_fmt_inr_py(top_leak['rolling_net_inr'], True)})."
        )
    else:
        one_big_thing = (
            f"Session closed {_fmt_inr_py(sess_stats['net_pnl_inr'], True)} "
            f"({sess_stats['win_rate_pct']:.1f}% WR, "
            f"PF {sess_stats['profit_factor']:.2f}) after "
            f"{_fmt_inr_py(sess_stats['charges_inr'])} "
            f"({sess_stats['fee_drag_pct']:.1f}% of gross) in fees, "
            f"with Max DD {_fmt_inr_py(sess_stats['max_dd_inr'])} "
            f"({sess_stats['max_dd_pct_of_cap']:.1f}% cap)."
        )
    posture_items: List[Dict[str, str]] = []
    if freeze_active:
        posture_items.append(
            {
                "tag": "FREEZE",
                "tone": "amber",
                "text": (
                    f"Hold parameters frozen through {freeze_until} (Day "
                    f"{rolling_days} · {roll_stats['trades']} cumulative trades "
                    "logged)."
                ),
            }
        )
    if top_leak is not None:
        posture_items.append(
            {
                "tag": "WATCH",
                "tone": "red",
                "text": (
                    f"{_human_setup_py(top_leak['setup_reason'])} "
                    f"({_human_lane_py(top_leak['lane'])}) is the #1 calibration "
                    "target: "
                    f"{_fmt_inr_py(top_leak['rolling_net_inr'], True)} "
                    f"({top_leak['rolling_win_rate_pct']:.0f}% WR over "
                    f"{top_leak['rolling_trades']}t)."
                ),
            }
        )
    ops_tag = (
        "OPS"
        if ops_health["status"] == "ACTIVE"
        else ("FIXED" if ops_health["status"].startswith("FIXED") else "CLEAN")
    )
    posture_items.append(
        {"tag": ops_tag, "tone": ops_health["tone"], "text": ops_health["summary"]}
    )
    return one_big_thing, posture_items


def _build_quant_brief_insights(
    rdir: Path,
    target_date: str,
    md_text: str = "",
    boot_ts: Optional[float] = None,
    code_changed: bool = False,
) -> Dict[str, Any]:
    """Read-only executive scorecard, slippage stress test, ops health, and P&L
    waterfall
    for a Quant Brief date.
    """
    all_trades = _read_jsonl_all(rdir / "trades.jsonl")
    session_trades: List[Dict[str, Any]] = []
    rolling_trades: List[Dict[str, Any]] = []
    rolling_dates: set[str] = set()
    for t in all_trades:
        dt = str(t.get("exit_ts") or t.get("entry_ts") or "")[:10]
        if len(dt) != 10:
            continue
        if dt <= target_date:
            rolling_trades.append(t)
            rolling_dates.add(dt)
        if dt == target_date:
            session_trades.append(t)

    sess_stats = _calc_trade_slice_stats(session_trades)
    roll_stats = _calc_trade_slice_stats(rolling_trades)
    top_leak, top_engine = _find_session_leak_and_engine(session_trades, rolling_trades)
    exit_friction, lane_capture = _compute_brief_exit_friction_and_capture(
        session_trades
    )
    top_ghost_mvp = _find_top_ghost_mvp(rdir, target_date)
    waterfall = _build_brief_waterfall(session_trades, sess_stats, top_leak)
    ops_health = _build_ops_health_summary(
        rdir, target_date, md_text=md_text, boot_ts=boot_ts, code_changed=code_changed
    )
    freeze_until = str(getattr(cfg, "CODE_FREEZE_UNTIL", "") or "").strip()
    freeze_active = bool(freeze_until and freeze_until >= target_date)
    freeze_context = {
        "code_freeze_until": freeze_until,
        "freeze_active": freeze_active,
        "session_day_num": len(rolling_dates),
        "rolling_trades": roll_stats["trades"],
    }
    one_big_thing, posture_items = _build_brief_posture(
        sess_stats,
        roll_stats,
        top_leak,
        ops_health,
        freeze_active,
        freeze_until,
        len(rolling_dates),
    )
    return {
        "session": sess_stats,
        "rolling": roll_stats,
        "top_leak": top_leak,
        "top_engine": top_engine,
        "exit_friction": exit_friction,
        "lane_capture": lane_capture,
        "regime_divergence": {
            "session": _split_market_pnl(session_trades),
            "rolling": _split_market_pnl(rolling_trades),
        },
        "top_ghost_mvp": top_ghost_mvp,
        "waterfall": waterfall,
        "ops_health": ops_health,
        "freeze": freeze_context,
        "freeze_context": freeze_context,
        "one_big_thing": one_big_thing,
        "posture": posture_items,
        "posture_items": posture_items,
    }


def _read_quant_brief(
    rdir: Path,
    req_date: str = "",
    boot_ts: Optional[float] = None,
    code_changed: bool = False,
) -> Tuple[Dict[str, Any], int]:
    dates = _list_quant_brief_dates(rdir)
    raw_date = req_date.strip()
    if raw_date:
        if not _QUANT_BRIEF_DATE_RE.fullmatch(raw_date):
            return (
                {"ok": False, "error": "Invalid date format (expected YYYY-MM-DD)"},
                400,
            )
        target_date = raw_date
    else:
        target_date = dates[0] if dates else ""
    if not target_date:
        return (
            {"ok": False, "available": False, "error": "No quant brief available"},
            404,
        )
    fp = _quant_briefs_dir(rdir) / f"{target_date}.md"
    if not fp.is_file():
        return (
            {
                "ok": False,
                "available": False,
                "error": f"Quant brief not found for {target_date}",
            },
            404,
        )
    try:
        st_stat = fp.stat()
        md_text = fp.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return ({"ok": False, "error": f"Failed to read quant brief: {exc}"}, 500)
    version_key = f"{target_date}:{st_stat.st_mtime_ns}"
    dismissed = set(_load_quant_brief_read_state(rdir))
    return (
        {
            "ok": True,
            "available": True,
            "date": target_date,
            "title": _extract_quant_brief_title(md_text, target_date),
            "version_key": version_key,
            "unread": version_key not in dismissed,
            "updated_at": datetime.fromtimestamp(st_stat.st_mtime, tz=IST).strftime(
                "%Y-%m-%d %H:%M IST"
            ),
            "available_dates": dates[:30],
            "markdown": md_text,
            "insights": _build_quant_brief_insights(
                rdir,
                target_date,
                md_text=md_text,
                boot_ts=boot_ts,
                code_changed=code_changed,
            ),
        },
        200,
    )


SSE_LIVE_INTERVAL_SEC = 0.35
SSE_LIVE_MIN_PUSH_GAP_SEC = 0.25
SSE_IDLE_INTERVAL_SEC = 30.0
STATE_CACHE_TTL_LIVE_SEC = 0.20
STATE_CACHE_TTL_IDLE_SEC = 30.0
SLOW_META_TTL_LIVE_SEC = 10.0
SLOW_META_TTL_IDLE_SEC = 60.0


@dataclass
class _DashboardCtx:
    app: Flask
    state_provider: Callable[[], Dict[str, Any]]
    rdir: Path
    boot_mtimes: Dict[str, float]
    boot_ts: float
    csrf_token: str
    restart_handler: Optional[Callable[[], None]]
    lane_pause_handler: Optional[Callable[[str, bool], Dict[str, Any]]]
    flatten_handler: Optional[Callable[[str, str], Dict[str, Any]]]
    flatten_all_handler: Optional[Callable[[str], Dict[str, Any]]]
    config_lock: Any
    cache_lock: threading.Lock = field(default_factory=threading.Lock)
    build_lock: threading.Lock = field(default_factory=threading.Lock)
    sse_lock: threading.Lock = field(default_factory=threading.Lock)
    update_cond: threading.Condition = field(default_factory=threading.Condition)
    update_seq: int = 0
    sse_clients: int = 0
    max_sse_clients: int = 16
    state_cache: Dict[str, Any] = field(
        default_factory=lambda: {"ts": 0.0, "data": None}
    )
    meta_cache: Dict[str, Any] = field(
        default_factory=lambda: {
            "ts": 0.0,
            "code_changes": None,
            "quant_brief": None,
        }
    )
    alerts_cache: Dict[str, Any] = field(
        default_factory=lambda: {"sig": None, "rows": []}
    )
    gov_cache: Dict[str, Any] = field(
        default_factory=lambda: {
            "sync_key": "",
            "alerts": [],
            "active_experiments": {},
            "degraded": False,
        }
    )
    state_revision: List[int] = field(default_factory=lambda: [0])
    preview_hashes: Dict[str, float] = field(default_factory=dict)

    def build_full_state(self, force: bool = False) -> Dict[str, Any]:
        return _build_full_state_for_ctx(self, force=force)

    def notify_update(self) -> None:
        with self.cache_lock:
            self.state_cache["ts"] = 0.0
        with self.update_cond:
            self.update_seq += 1
            self.update_cond.notify_all()

    def invalidate_state_cache(self, reset_gov: bool = False) -> None:
        with self.cache_lock:
            self.state_cache["ts"] = 0.0
            self.meta_cache["ts"] = 0.0
            if reset_gov:
                self.gov_cache["sync_key"] = ""
        with self.update_cond:
            self.update_seq += 1
            self.update_cond.notify_all()


def _active_freeze_until() -> str:
    freeze_until = str(getattr(cfg, "CODE_FREEZE_UNTIL", "") or "").strip()
    if freeze_until and freeze_until >= clock.today_ist().isoformat():
        return freeze_until
    return ""


def _check_mutation_guards(
    ctx: _DashboardCtx, kind: str
) -> Optional[Tuple[Dict[str, Any], int]]:
    freeze_until = _active_freeze_until()
    if freeze_until:
        action_hint = (
            "Edit trading_params.py directly in code for emergency overrides."
            if kind == "edits"
            else "Restore trading_params.py directly in code for emergency overrides."
        )
        label = "parameter edits" if kind == "edits" else "rollbacks"
        return (
            {
                "ok": False,
                "frozen": True,
                "freeze_until": freeze_until,
                "error": (
                    f"Observation Freeze active through {freeze_until} — dashboard "
                    f"{label} are locked. {action_hint}"
                ),
            },
            423,
        )
    open_pos_now = ctx.build_full_state().get("open_positions") or []
    if len(open_pos_now) > 0:
        verb = "apply parameter changes" if kind == "edits" else "rollback parameters"
        return (
            {
                "ok": False,
                "error": (
                    f"Cannot {verb} while {len(open_pos_now)} live position(s) are "
                    "open. Flatten open positions first."
                ),
                "code": "OPEN_POSITIONS_LOCK",
            },
            409,
        )
    return None


def _parse_filter_updates_from_body(
    body: Dict[str, Any],
    prev_global: Dict[str, str],
    prev_by_profile: Dict[str, Dict[str, str]],
) -> Tuple[Dict[str, str], Dict[str, Dict[str, str]]]:
    new_global = dict(prev_global)
    for fn, mode in (body.get("filter_action") or {}).items():
        if fn in new_global:
            new_global[fn] = str(mode).upper().strip()
    new_by_profile = {k: dict(v) for k, v in prev_by_profile.items()}
    raw_by_prof = body.get("filter_action_by_profile")
    if isinstance(raw_by_prof, dict):
        for pk in ("CRUDEOIL", "NATGASMINI", "NSE_STOCK"):
            p_raw = raw_by_prof.get(pk)
            if isinstance(p_raw, dict):
                new_by_profile[pk] = {
                    fn: str(mode or "").upper().strip()
                    for fn, mode in p_raw.items()
                    if str(mode or "").upper().strip() in ("LIVE", "SHADOW", "OFF")
                }
    return new_global, new_by_profile


def _reconcile_rollback_experiments(rdir: Path, cp_id: str, target_ts: str) -> None:
    try:
        exp_state = load_experiments(rdir)
        active_map = exp_state.get("active") or {}
        history_list = exp_state.get("history") or []
        rolled_keys = [
            ekey
            for ekey, exp in list(active_map.items())
            if str(exp.get("checkpoint_id") or "") == cp_id
            or (
                str(exp.get("checkpoint_id") or "")
                and str(exp.get("checkpoint_id") or "") >= cp_id
            )
            or (target_ts and str(exp.get("started_at") or "") >= target_ts)
        ]
        if rolled_keys:
            now_iso = clock.now_ist().isoformat()
            for ekey in rolled_keys:
                closed_exp = dict(active_map.pop(ekey))
                closed_exp["status"] = "ROLLED_BACK"
                closed_exp["ended_at"] = now_iso
                closed_exp["rolled_back_to"] = cp_id
                history_list.append(closed_exp)
            exp_state["active"] = active_map
            exp_state["history"] = history_list
            save_experiments(rdir, exp_state)
    except Exception as exc:
        log.warning("Experiment reconciliation during rollback failed: %s", exc)


def _scope_advisor_records(
    all_trades: List[Dict[str, Any]],
    all_ghosts: List[Dict[str, Any]],
    scope_q: str,
    active_cp: str,
    date_from_q: str,
    lane_q: str,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    if scope_q == "CURRENT" and active_cp:
        scoped_trades = [
            t for t in all_trades if str(t.get("checkpoint") or "").strip() == active_cp
        ]
        scoped_ghosts = [
            g for g in all_ghosts if str(g.get("checkpoint") or "").strip() == active_cp
        ]
    elif scope_q == "FROM_DATE" and len(date_from_q) == 10:
        scoped_trades = [
            t
            for t in all_trades
            if str(t.get("exit_ts") or t.get("entry_ts") or "")[:10] >= date_from_q
        ]
        scoped_ghosts = [
            g
            for g in all_ghosts
            if str(g.get("exit_ts") or g.get("entry_ts") or "")[:10] >= date_from_q
        ]
    else:
        scoped_trades = list(all_trades)
        scoped_ghosts = list(all_ghosts)
    if lane_q and lane_q.upper() != "ALL":
        lf = lane_q.upper()
        filtered_trades = [
            t for t in scoped_trades if str(t.get("lane", "")).upper() == lf
        ]
    else:
        filtered_trades = scoped_trades
    return scoped_trades, scoped_ghosts, filtered_trades


def _build_profiles_summary() -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for pk, p in cfg.PROFILES.items():
        rows.append(
            {
                "profile_key": pk,
                "lane": p.lane,
                "allowed_setups": list(p.allowed_setups),
                "timeframe_min": p.signal_timeframe_min,
                "entry_window": f"{p.entry_start_hhmm:04d}-{p.entry_end_hhmm:04d}",
                "eod_flatten": (
                    f"{p.eod_flatten_hhmm_summer:04d}/"
                    f"{p.eod_flatten_hhmm_winter:04d}"
                ),
                "max_lots_cap": p.max_lots_cap,
                "max_concurrent": p.max_concurrent,
                "max_daily_trades": p.max_daily_trades,
                "max_daily_loss_rs": round(p.max_daily_loss_rs, 0),
                "min_vol_ratio": p.min_vol_ratio,
                "adx_min": p.adx_min,
                "sl_atr_mult": p.sl_atr_mult,
                "min_opt_risk_pct": p.min_opt_risk_pct,
                "max_opt_risk_pct": p.max_opt_risk_pct,
                "exit_mode": "CLASSIC_3RUNG",
                "rung03_arm_r": p.rung03_arm_r,
                "stage1_r": p.rung1_arm_r,
                "stage2_r": p.rung2_arm_r,
                "post_rung2_trail_r": p.post_rung2_trail_r,
                "post_rung2_trail_max_inr": p.post_rung2_trail_max_inr,
                "hard_target_r": p.rung3_target_r,
                "open_sl_confirm_ticks": p.opt_stop_confirm_ticks,
                "profit_lock_confirm_ticks": cfg.PROFIT_LOCK_CONFIRM_TICKS,
            }
        )
    return rows


def _build_instrument_cards(
    radar_rows: List[Dict[str, Any]], open_pos: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    radar_by_sym = {str(r.get("symbol", "")).upper(): r for r in (radar_rows or [])}
    open_by_sym = {str(p.get("symbol", "")).upper(): p for p in (open_pos or [])}
    roster = [
        ("CRUDEOIL", "Crude Oil", "MCX_CRUDE"),
        ("NATGASMINI", "NatGas Mini", "MCX_NATGAS"),
    ] + [(s, s, "NSE_STOCKS") for s in cfg.STOCK_UNIVERSE]
    cards: List[Dict[str, Any]] = []
    for sym, label, lane_val in roster:
        r = radar_by_sym.get(sym.upper(), {})
        op = open_by_sym.get(sym.upper())
        cards.append(
            {
                "symbol": sym,
                "display_name": label,
                "lane": lane_val,
                "ltp": float(r.get("ltp", 0.0) or 0.0),
                "chg_pct": r.get("chg_pct"),
                "ema_bias": str(r.get("ema_bias") or "FLAT"),
                "vwap_bias": str(r.get("vwap_bias") or "FLAT"),
                "gate_proximity": str(r.get("gate_proximity") or "Watching setup"),
                "is_armed": bool(r.get("is_armed", False)),
                "active_position_id": str(op.get("trade_id", "")) if op else None,
            }
        )
    return cards


def _compute_advisor_sync_key(rdir: Path) -> str:
    sync_parts: List[str] = []
    for fn in (
        "trades.jsonl",
        "shadow_trades.jsonl",
        "shadow_ghosts.jsonl",
        "checkpoints.jsonl",
    ):
        try:
            s = (rdir / fn).stat()
            sync_parts.append(f"{s.st_size}:{s.st_mtime_ns}")
        except OSError:
            sync_parts.append("0:0")
    try:
        ps = (PKG_DIR / "trading_params.py").stat()
        p_part = f"{ps.st_size}:{ps.st_mtime_ns}"
    except OSError:
        p_part = "0:0"
    try:
        es = (rdir / "filter_experiments.json").stat()
        p_part = f"{p_part},{es.st_size}:{es.st_mtime_ns}"
    except OSError:
        pass
    sync_parts.append(p_part)
    return "|".join(sync_parts)


def _compute_orders_sync_key(
    rdir: Path, open_positions: Optional[List[Dict[str, Any]]] = None
) -> str:
    today_iso = clock.now_ist().date().isoformat()
    parts: List[str] = []
    for fn in ("trades.jsonl", "open_positions.json", f"orders_{today_iso}.jsonl"):
        try:
            s = (rdir / fn).stat()
            parts.append(f"{s.st_size}:{s.st_mtime_ns}")
        except OSError:
            parts.append("0:0")
    open_ids = sorted(
        str(p.get("trade_id") or "")
        for p in (open_positions or [])
        if isinstance(p, dict) and p.get("trade_id")
    )
    parts.append(",".join(open_ids))
    return "|".join(parts)


def _refresh_gov_cache(
    ctx: _DashboardCtx, sync_key: str
) -> Tuple[List[Any], Dict[str, Any], bool]:
    with ctx.cache_lock:
        need_gov = ctx.gov_cache.get("sync_key") != sync_key
    if need_gov:
        degraded = False
        try:
            fg = evaluate_filter_governance(
                ctx.rdir,
                _read_jsonl_all(ctx.rdir / "trades.jsonl"),
                _read_jsonl_all(ctx.rdir / "shadow_ghosts.jsonl"),
            )
            alerts = fg.get("alerts") or []
            active_exps = (fg.get("experiments") or {}).get("active") or {}
        except Exception as exc:
            log.warning("Filter governance evaluation failed: %s", exc)
            alerts, active_exps, degraded = [], {}, True
        with ctx.cache_lock:
            ctx.gov_cache["sync_key"] = sync_key
            ctx.gov_cache["alerts"] = alerts
            ctx.gov_cache["active_experiments"] = active_exps
            ctx.gov_cache["degraded"] = degraded
    with ctx.cache_lock:
        return (
            (ctx.gov_cache.get("alerts") or []),
            (ctx.gov_cache.get("active_experiments") or {}),
            bool(ctx.gov_cache.get("degraded", False)),
        )


def _normalize_raw_state(st: Dict[str, Any], rdir: Path) -> None:
    if "open_positions" not in st or st["open_positions"] is None:
        st["open_positions"] = _load_open_positions_from_file(rdir)
    if "open_shadows" not in st or st["open_shadows"] is None:
        st["open_shadows"] = _load_open_shadows_from_file(rdir)
        st["open_shadows_count"] = len(st["open_shadows"])
    else:
        st.setdefault("open_shadows_count", len(st["open_shadows"]))
    if not st.get("lane_status"):
        st["lane_status"] = _build_lane_status_from_trades(
            rdir, open_positions=st.get("open_positions", [])
        )
    if "lane_pnl" not in st or not isinstance(st["lane_pnl"], dict):
        st["lane_pnl"] = {
            k: float(v.get("day_pnl_inr", 0.0))
            for k, v in st["lane_status"].items()
            if isinstance(v, dict)
        }
    open_pos = st.get("open_positions") or []
    open_sh = st.get("open_shadows") or []
    st.setdefault(
        "total_unrealized_inr",
        round(sum(float(p.get("unrealized_inr", 0.0) or 0.0) for p in open_pos), 2),
    )
    st.setdefault(
        "total_net_unrealized_inr",
        round(
            sum(
                float(
                    p.get(
                        "net_unrealized_inr",
                        float(p.get("unrealized_inr", 0.0) or 0.0)
                        - float(p.get("entry_charges_inr", 0.0) or 0.0),
                    )
                )
                for p in open_pos
            ),
            2,
        ),
    )
    st.setdefault(
        "total_shadow_unrealized_inr",
        round(sum(float(s.get("unrealized_inr", 0.0) or 0.0) for s in open_sh), 2),
    )
    st.setdefault(
        "total_open_risk_inr",
        round(
            sum(
                float(
                    p.get(
                        "open_risk_inr",
                        max(
                            0.0,
                            (
                                float(p.get("entry_fill", 0.0) or 0.0)
                                - float(p.get("current_opt_sl", 0.0) or 0.0)
                            )
                            * float(p.get("lots", 0) or 0)
                            * float(p.get("lot_size", 0) or 0)
                            + float(p.get("entry_charges_inr", 0.0) or 0.0),
                        ),
                    )
                )
                for p in open_pos
            ),
            2,
        ),
    )


def _state_cache_ttl(cached_data: Optional[Dict[str, Any]]) -> float:
    if isinstance(cached_data, dict) and cached_data.get("market_closed"):
        return STATE_CACHE_TTL_IDLE_SEC
    return STATE_CACHE_TTL_LIVE_SEC


def _read_cached_alerts(ctx: _DashboardCtx) -> List[Dict[str, Any]]:
    alerts_path = ctx.rdir / "daemon_alerts.jsonl"
    sig = _file_stat_sig(alerts_path)
    if sig is None:
        ctx.alerts_cache["sig"] = None
        ctx.alerts_cache["rows"] = []
        return []
    if ctx.alerts_cache["sig"] == sig:
        return ctx.alerts_cache["rows"]
    rows = _read_deduped_alerts_tail(alerts_path, 25)
    ctx.alerts_cache["sig"] = sig
    ctx.alerts_cache["rows"] = rows
    return rows


def _build_full_state_for_ctx(
    ctx: _DashboardCtx, force: bool = False
) -> Dict[str, Any]:
    now_m = time.monotonic()
    with ctx.cache_lock:
        cached = ctx.state_cache["data"]
        if (
            (not force)
            and cached is not None
            and (now_m - ctx.state_cache["ts"] < _state_cache_ttl(cached))
        ):
            return cached
    with ctx.build_lock:
        now_m = time.monotonic()
        with ctx.cache_lock:
            cached = ctx.state_cache["data"]
            if (
                (not force)
                and cached is not None
                and (now_m - ctx.state_cache["ts"] < _state_cache_ttl(cached))
            ):
                return cached
        st = dict(ctx.state_provider())
        _normalize_raw_state(st, ctx.rdir)
        st.setdefault("tickers", [])
        st.setdefault("radar", [])
        st.setdefault("filter_action", dict(cfg.FILTER_ACTION))
        st.setdefault("filter_action_by_profile", dict(cfg.FILTER_ACTION_BY_PROFILE))
        st["capital"] = _compute_capital_summary(ctx.rdir, st.get("open_positions", []))
        st.setdefault("market_closed", st["capital"]["market_closed"])
        is_closed = bool(st.get("market_closed", False))
        st["stream_mode"] = "STANDBY" if is_closed else "REALTIME"
        st["stream_interval_ms"] = int(
            (SSE_IDLE_INTERVAL_SEC if is_closed else SSE_LIVE_INTERVAL_SEC) * 1000
        )
        st.setdefault("token_expiry_iso", clock.next_token_expiry_ist().isoformat())
        st.setdefault("token_expiry_sec", int(clock.seconds_until_token_expiry()))
        st["profiles_summary"] = _build_profiles_summary()
        st["recent_alerts"] = _read_cached_alerts(ctx)
        sync_key = _compute_advisor_sync_key(ctx.rdir)
        st["advisor_sync_key"] = sync_key
        st["orders_sync_key"] = _compute_orders_sync_key(
            ctx.rdir, st.get("open_positions", [])
        )
        st["filter_alerts"], st["active_experiments"], gov_degraded = _refresh_gov_cache(
            ctx, sync_key
        )
        meta_ttl = SLOW_META_TTL_IDLE_SEC if is_closed else SLOW_META_TTL_LIVE_SEC
        if (
            force
            or ctx.meta_cache["code_changes"] is None
            or (now_m - ctx.meta_cache["ts"] >= meta_ttl)
        ):
            ctx.meta_cache["quant_brief"] = _get_quant_brief_status(ctx.rdir)
            ctx.meta_cache["code_changes"] = _detect_code_changes(
                ctx.boot_mtimes, PKG_DIR
            )
            ctx.meta_cache["ts"] = now_m
        st["quant_brief"] = ctx.meta_cache["quant_brief"]
        st.update(ctx.meta_cache["code_changes"])
        st["pid"] = os.getpid()
        st["boot_ts"] = ctx.boot_ts
        st["restart_supported"] = ctx.restart_handler is not None
        st["controls_supported"] = ctx.lane_pause_handler is not None
        st["code_freeze_until"] = str(
            getattr(cfg, "CODE_FREEZE_UNTIL", "") or ""
        ).strip()
        freeze_active = bool(_active_freeze_until())
        st["freeze_active"] = freeze_active
        open_cnt = len(st.get("open_positions") or [])
        lock_reasons = [
            r
            for r, cond in (
                ("CODE_FREEZE_ACTIVE", freeze_active),
                ("OPEN_POSITIONS_ACTIVE", open_cnt > 0),
                ("EXPERIMENT_LOCK_ACTIVE", bool(st.get("active_experiments"))),
            )
            if cond
        ]
        ctx.state_revision[0] += 1
        st["state_revision"] = ctx.state_revision[0]
        st["governance"] = {
            "code_freeze_until": st["code_freeze_until"],
            "code_freeze_active": freeze_active,
            "open_positions_count": open_cnt,
            "experiment_lock_active": bool(st.get("active_experiments")),
            "live_mutation_locked": bool(freeze_active or open_cnt > 0),
            "lock_reasons": lock_reasons,
            "degraded": gov_degraded,
        }
        st["filter_display"] = dict(FILTER_DISPLAY)
        st["instrument_cards"] = _build_instrument_cards(
            st.get("radar") or [], st.get("open_positions") or []
        )
        sanitized = _sanitize_json(st)
        with ctx.cache_lock:
            ctx.state_cache["ts"] = time.monotonic()
            ctx.state_cache["data"] = sanitized
        return sanitized


def _route_index(ctx: _DashboardCtx):
    boot_ts = ctx.boot_ts
    csrf_token = ctx.csrf_token
    html = render_template("mcx_dashboard.html", boot_ts=boot_ts, csrf_token=csrf_token, strategy_version=cfg.STRATEGY_VERSION)
    return Response(
        html,
        mimetype="text/html",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
    )


def _route_health(ctx: _DashboardCtx):
    st = ctx.state_provider()
    resp = jsonify(
        {
            "ok": True,
            "pid": os.getpid(),
            "boot_ts": ctx.boot_ts,
            "ws_connected": bool(st.get("ws_connected", False)),
            "feed_state": str(st.get("feed_state", "")),
            "market_closed": bool(st.get("market_closed", False)),
            "feed_paused": bool(st.get("feed_paused", False)),
            "open_positions": len(st.get("open_positions", [])),
            "open_shadows": int(st.get("open_shadows_count", 0)),
            "parse_errors": get_parse_errors(),
            "ingress_telemetry": st.get("ingress_telemetry", {}),
        }
    )
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resp


def _route_api_state(ctx: _DashboardCtx):
    return jsonify(ctx.build_full_state(force=True))


def _route_api_stream(ctx: _DashboardCtx):
    with ctx.sse_lock:
        if ctx.sse_clients >= ctx.max_sse_clients:
            return jsonify(
                {"ok": False, "error": "Too many concurrent SSE streams"}
            ), 503
        ctx.sse_clients += 1

    def event_stream():
        last_err_log = 0.0
        last_seq = ctx.update_seq
        try:
            yield "retry: 2000\n\n"
            while True:
                is_closed = False
                push_started = time.monotonic()
                try:
                    state_obj = ctx.build_full_state()
                    is_closed = bool(state_obj.get("market_closed", False))
                    payload = json.dumps(state_obj, allow_nan=False, default=str)
                    yield f"data: {payload}\n\n"
                except Exception as exc:
                    now_m = time.monotonic()
                    if now_m - last_err_log >= 30.0:
                        last_err_log = now_m
                        log.warning("SSE state stream build error: %s", exc)
                if is_closed:
                    with ctx.update_cond:
                        if ctx.update_seq == last_seq:
                            ctx.update_cond.wait(timeout=SSE_IDLE_INTERVAL_SEC)
                        last_seq = ctx.update_seq
                else:
                    elapsed = time.monotonic() - push_started
                    min_rem = SSE_LIVE_MIN_PUSH_GAP_SEC - elapsed
                    if min_rem > 0:
                        time.sleep(min_rem)
                    max_rem = max(0.05, SSE_LIVE_INTERVAL_SEC - (time.monotonic() - push_started))
                    with ctx.update_cond:
                        if ctx.update_seq == last_seq:
                            ctx.update_cond.wait(timeout=max_rem)
                        last_seq = ctx.update_seq
        except GeneratorExit:
            return
        finally:
            with ctx.sse_lock:
                ctx.sse_clients = max(0, ctx.sse_clients - 1)

    return Response(
        event_stream(),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


def _route_api_restart(
    ctx: _DashboardCtx, csrf_err: Optional[Tuple[Dict[str, Any], int]] = None
):
    if ctx.restart_handler is None:
        return jsonify({"ok": False, "error": "Restart handler not configured"}), 501
    err = csrf_err if csrf_err is not None else _check_csrf(ctx.csrf_token, "restart")
    if err:
        return jsonify(err[0]), err[1]

    handler = ctx.restart_handler

    def _delayed() -> None:
        time.sleep(0.35)
        handler()

    threading.Thread(
        target=_delayed, name="expansion_restart_trigger", daemon=True
    ).start()
    return jsonify(
        {"ok": True, "restarting": True, "boot_ts": ctx.boot_ts, "pid": os.getpid()}
    )


def _route_api_lane_pause(
    ctx: _DashboardCtx, csrf_err: Optional[Tuple[Dict[str, Any], int]] = None
):
    if ctx.lane_pause_handler is None:
        return jsonify(
            {"ok": False, "error": "Lane control not available in standalone mode"}
        ), 501
    err = csrf_err if csrf_err is not None else _check_csrf(ctx.csrf_token, "pause")
    if err:
        return jsonify(err[0]), err[1]
    body = request.get_json(silent=True) or {}
    res = ctx.lane_pause_handler(
        str(body.get("lane", "")), bool(body.get("paused", False))
    )
    ctx.invalidate_state_cache()
    return jsonify(res), (200 if res.get("ok") else 400)


def _route_api_position_flatten(
    ctx: _DashboardCtx, csrf_err: Optional[Tuple[Dict[str, Any], int]] = None
):
    if ctx.flatten_handler is None:
        return jsonify(
            {"ok": False, "error": "Flatten not available in standalone mode"}
        ), 501
    err = csrf_err if csrf_err is not None else _check_csrf(ctx.csrf_token, "flatten")
    if err:
        return jsonify(err[0]), err[1]
    body = request.get_json(silent=True) or {}
    res = ctx.flatten_handler(str(body.get("trade_id", "")), "EXIT_MANUAL")
    ctx.invalidate_state_cache()
    return jsonify(res), (200 if res.get("ok") else 400)


def _route_api_positions_flatten_all(
    ctx: _DashboardCtx, csrf_err: Optional[Tuple[Dict[str, Any], int]] = None
):
    if ctx.flatten_all_handler is None:
        return jsonify(
            {"ok": False, "error": "Flatten All not available in standalone mode"}
        ), 501
    err = csrf_err if csrf_err is not None else _check_csrf(ctx.csrf_token, "flatten")
    if err:
        return jsonify(err[0]), err[1]
    res = ctx.flatten_all_handler("EXIT_MANUAL_ALL")
    ctx.invalidate_state_cache()
    return jsonify(res)


def _route_api_orders(ctx: _DashboardCtx):
    live_open = _build_full_state_for_ctx(ctx).get("open_positions", [])
    return jsonify(
        _sanitize_json(
            _read_latest_orders(ctx.rdir, 80, open_positions=live_open)
        )
    )


def _enrich_trade_row(t: Dict[str, Any]) -> Dict[str, Any]:
    row = dict(t)
    one_r, gb = _trade_one_r_and_giveback(row)
    mfe_r = float(row.get("mfe_r", 0.0) or 0.0)
    mae_r = float(row.get("mae_r", 0.0) or 0.0)
    row["position_1r_inr"] = round(one_r, 2)
    row["giveback_net_r"] = gb["giveback_net_r"]
    row["giveback_net_inr"] = gb["giveback_net_inr"]
    row["capture_pct"] = gb["capture_pct"]
    row["mfe_inr"] = round(mfe_r * one_r, 2) if one_r > 0 else None
    row["mae_inr"] = round(mae_r * one_r, 2) if one_r > 0 else None
    row["giveback_basis"] = "NET_CONSISTENT"
    return row


def _route_api_trades(ctx: _DashboardCtx):
    all_rows = _read_jsonl_all(ctx.rdir / "trades.jsonl")
    filtered = [
        _enrich_trade_row(r) for r in _filter_trades(all_rows, dict(request.args))
    ]
    filtered.reverse()
    raw_lim = (request.args.get("limit") or "").strip().lower()
    if raw_lim in ("0", "all"):
        return jsonify(_sanitize_json(filtered))
    try:
        limit = max(1, min(5000, int(raw_lim or 200)))
    except (TypeError, ValueError):
        limit = 200
    return jsonify(_sanitize_json(filtered[:limit]))


def _route_api_trade_detail(ctx: _DashboardCtx, trade_id: str):
    all_rows = _read_jsonl_all(ctx.rdir / "trades.jsonl")
    trade = next((t for t in all_rows if str(t.get("trade_id")) == trade_id), None)
    if trade is None:
        return jsonify({"ok": False, "error": "Trade not found"}), 404
    shadow_row = None
    for rec in _read_jsonl_all(ctx.rdir / "shadow_trades.jsonl"):
        if str(rec.get("trade_id")) == trade_id:
            shadow_row = rec
    raw_vars = (shadow_row or {}).get("variants", {}) or {}
    active_vars = {k: v for k, v in raw_vars.items() if k in cfg.SHADOW_VARIANTS}
    return jsonify(
        _sanitize_json(
            {
                "ok": True,
                "trade": _enrich_trade_row(trade),
                "shadow_variants": active_vars,
            }
        )
    )


def _route_api_trades_csv(ctx: _DashboardCtx):
    all_rows = _read_jsonl_all(ctx.rdir / "trades.jsonl")
    rows = _filter_trades(all_rows, dict(request.args))
    buf = io.StringIO()
    fields = [
        "trade_id",
        "strategy_version",
        "checkpoint",
        "lane",
        "symbol",
        "trading_symbol",
        "side",
        "setup_reason",
        "lots",
        "lot_size",
        "entry_ts",
        "exit_ts",
        "entry_fill",
        "exit_fill",
        "exit_reason",
        "exit_stage",
        "gross_pnl_inr",
        "charges_inr",
        "net_pnl_inr",
        "net_r",
        "mfe_r",
        "mae_r",
        "bars_held",
    ]
    writer = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    for r in rows:
        writer.writerow(r)
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={
            "Content-Disposition": "attachment; filename=mcx_stock_options_trades.csv"
        },
    )


def _route_api_portfolio(ctx: _DashboardCtx):
    all_trades = _read_jsonl_all(ctx.rdir / "trades.jsonl")
    filtered = _filter_trades(all_trades, dict(request.args))
    perf = get_performance_summary(trades=filtered)
    return jsonify(
        _sanitize_json(
            {
                "performance": perf,
                "go_no_go": _build_go_no_go(perf),
                "equity_curve": compute_equity_and_drawdown(filtered),
                "versions": compute_version_comparison(all_trades),
                "breakdowns": compute_breakdown_matrices(filtered),
                "current_version": cfg.STRATEGY_VERSION,
                "available_versions": sorted(
                    {str(t.get("strategy_version") or "legacy") for t in all_trades},
                    reverse=True,
                ),
                "available_dates": _available_dates(ctx.rdir),
            }
        )
    )


def _route_api_advisor(ctx: _DashboardCtx):
    lane_q = (request.args.get("lane") or "").strip()
    scope_q = (request.args.get("scope") or "CURRENT").strip().upper()
    if scope_q not in ("CURRENT", "FROM_DATE", "ALL"):
        scope_q = "CURRENT"
    date_from_q = (request.args.get("date_from") or "").strip()[:10]
    if scope_q == "FROM_DATE" and len(date_from_q) != 10:
        scope_q = "CURRENT"

    active_cp = str(getattr(cfg, "STRATEGY_CHECKPOINT", "") or "").strip()
    all_trades = _read_jsonl_all(ctx.rdir / "trades.jsonl")
    all_ghosts = _read_jsonl_all(ctx.rdir / "shadow_ghosts.jsonl")

    scoped_trades, scoped_ghosts, filtered_trades = _scope_advisor_records(
        all_trades, all_ghosts, scope_q, active_cp, date_from_q, lane_q
    )
    perf = get_performance_summary(trades=filtered_trades)

    # Pillar A purged in Phase 1; Pillar B & C strictly honor the selected evaluation
    # scope
    s_strats: Dict[str, Any] = {}
    lf_upper = lane_q.strip().upper()
    ghost_bucket: Dict[str, List[Dict[str, Any]]] = {}
    for g in scoped_ghosts:
        if g.get("exit_mark_source") == "STALE_LAST_KNOWN":
            continue
        if (
            lf_upper
            and lf_upper != "ALL"
            and str(g.get("lane", "")).upper() != lf_upper
        ):
            continue
        tag = str(g.get("tag") or "UNKNOWN")
        ghost_bucket.setdefault(tag, []).append(g)
    s_ghosts: Dict[str, Any] = {}
    for tag, grows in sorted(ghost_bucket.items()):
        n_g = len(grows)
        nets_g = [float(x.get("net_pnl_inr", 0.0) or 0.0) for x in grows]
        rs_g = [float(x.get("net_r", 0.0) or 0.0) for x in grows]
        wins_g = sum(1 for v in nets_g if v > 0)
        s_ghosts[tag] = {
            "trades": n_g,
            "wins": wins_g,
            "losses": n_g - wins_g,
            "win_rate_pct": round((wins_g / max(1, n_g)) * 100.0, 1),
            "net_pnl_inr": round(sum(nets_g), 2),
            "avg_r": round(sum(rs_g) / max(1, n_g), 3),
            "saved_loss_inr": round(-sum(nets_g), 2),
        }

    s_sess: Dict[str, Any] = {}
    allowed_tids = (
        {str(t.get("trade_id")) for t in filtered_trades if t.get("trade_id")}
        if scope_q != "ALL"
        else None
    )
    s_vars = _summarize_shadow(
        ctx.rdir / "shadow_trades.jsonl",
        lane_filter=lane_q,
        active_only=True,
        allowed_trade_ids=allowed_tids,
        date_from=date_from_q if scope_q == "FROM_DATE" else "",
    )
    fg = evaluate_filter_governance(
        ctx.rdir,
        all_trades,
        all_ghosts,
        checkpoint=active_cp if scope_q == "CURRENT" else "",
        date_from=date_from_q if scope_q == "FROM_DATE" else "",
        lane_filter=lane_q,
    )
    cards = compute_decision_advisor(
        perf, s_strats, s_ghosts, s_vars, filter_governance=fg
    )

    scoped_dates = sorted(
        str(t.get("exit_ts") or t.get("entry_ts") or "")[:10]
        for t in scoped_trades
        if len(str(t.get("exit_ts") or t.get("entry_ts") or "")) >= 10
    )
    if scope_q == "FROM_DATE":
        eff_from = date_from_q
    elif scoped_dates:
        eff_from = scoped_dates[0]
    else:
        eff_from = ""

    return jsonify(
        _sanitize_json(
            {
                "cards": cards,
                "pillar_a": s_strats,
                "pillar_b": s_ghosts,
                "pillar_c": s_vars,
                "shadow_race": _build_shadow_race_summary(
                    ctx.rdir / "shadow_trades.jsonl", lane_filter=lane_q
                ),
                "filter_governance": fg,
                "filter_alerts": fg.get("alerts") or [],
                "active_experiments": (fg.get("experiments") or {}).get("active") or {},
                "exit_variant_meta": get_exit_variants_metadata(),
                "sessions": s_sess,
                "primary_overall": perf.get("overall", {}),
                "filter_action": dict(cfg.FILTER_ACTION),
                "filter_action_by_profile": {
                    k: dict(v) for k, v in cfg.FILTER_ACTION_BY_PROFILE.items()
                },
                "evaluation_scope": scope_q,
                "active_checkpoint": active_cp,
                "effective_from_date": eff_from,
                "evaluated_trades_count": len(filtered_trades),
                "total_trades_count": len(all_trades),
                "available_dates": _available_dates(ctx.rdir),
                "evaluated_at": clock.now_ist().isoformat(),
            }
        )
    )


def _route_api_gates(ctx: _DashboardCtx):
    day_iso = (request.args.get("date") or "").strip()
    if day_iso:
        dec_file = ctx.rdir / f"decisions_{day_iso}.jsonl"
    else:
        files = sorted(ctx.rdir.glob("decisions_*.jsonl"))
        dec_file = (
            files[-1]
            if files
            else (ctx.rdir / f"decisions_{clock.today_ist().isoformat()}.jsonl")
        )
    all_decisions = _read_jsonl_all(dec_file) if dec_file.is_file() else []
    funnel = compute_gate_funnel(all_decisions)
    return jsonify(
        _sanitize_json(
            {
                "funnel": funnel,
                "decisions": list(reversed(all_decisions))[:200],
                "total_decisions": len(all_decisions),
                "available_dates": _available_dates(ctx.rdir),
            }
        )
    )


def _route_api_params_get(ctx: _DashboardCtx):
    return jsonify(_sanitize_json(_read_params_payload(ctx.rdir)))


def _route_api_params_preview(
    ctx: _DashboardCtx, csrf_err: Optional[Tuple[Dict[str, Any], int]] = None
):
    err = csrf_err if csrf_err is not None else _check_csrf(ctx.csrf_token, "params")
    if err:
        return jsonify(err[0]), err[1]
    body = request.get_json(silent=True) or {}
    params_path = PKG_DIR / "trading_params.py"
    orig_src = params_path.read_text(encoding="utf-8")
    try:
        new_src = _render_updated_params_source(orig_src, body)
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    diff_lines = list(
        difflib.unified_diff(
            orig_src.splitlines(),
            new_src.splitlines(),
            fromfile="trading_params.py (current)",
            tofile="trading_params.py (proposed)",
            lineterm="",
            n=2,
        )
    )
    preview_hash = hashlib.sha256(new_src.encode("utf-8")).hexdigest()[:24]
    now_m = time.monotonic()
    with ctx.cache_lock:
        ctx.preview_hashes[preview_hash] = now_m + 600.0
        for k in [k for k, exp in ctx.preview_hashes.items() if exp < now_m]:
            ctx.preview_hashes.pop(k, None)
    return jsonify(
        {
            "ok": True,
            "diff": "\n".join(diff_lines),
            "has_changes": bool(diff_lines),
            "preview_hash": preview_hash,
        }
    )


def _route_api_params_apply(
    ctx: _DashboardCtx, csrf_err: Optional[Tuple[Dict[str, Any], int]] = None
):
    err = csrf_err if csrf_err is not None else _check_csrf(ctx.csrf_token, "params")
    if err:
        return jsonify(err[0]), err[1]
    guard_err = _check_mutation_guards(ctx, "edits")
    if guard_err is not None:
        return jsonify(guard_err[0]), guard_err[1]
    body = request.get_json(silent=True) or {}
    note = str(body.get("note") or "Updated via Control Workbench").strip()[:160]
    should_restart = bool(body.get("restart", False))
    prev_global = dict(cfg.FILTER_ACTION)
    prev_by_profile = {k: dict(v) for k, v in cfg.FILTER_ACTION_BY_PROFILE.items()}
    new_global, new_by_profile = _parse_filter_updates_from_body(
        body, prev_global, prev_by_profile
    )
    lock_err = check_experiment_lock(
        ctx.rdir, prev_global, new_global, prev_by_profile, new_by_profile
    )
    if lock_err is not None:
        return jsonify(lock_err), 409

    params_path = PKG_DIR / "trading_params.py"
    orig_src = params_path.read_text(encoding="utf-8")
    try:
        new_src = _render_updated_params_source(orig_src, body)
        _validate_params_source(new_src)
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    if new_src == orig_src:
        return jsonify({"ok": True, "changed": False, "message": "No changes detected"})
    expected_hash = hashlib.sha256(new_src.encode("utf-8")).hexdigest()[:24]
    req_hash = str(body.get("preview_hash") or "").strip()
    with ctx.cache_lock:
        exp_ts = ctx.preview_hashes.get(req_hash, 0.0)
    if not req_hash or req_hash != expected_hash or exp_ts < time.monotonic():
        return jsonify(
            {
                "ok": False,
                "error": (
                    "Diff preview required before applying live parameter changes. "
                    "Preview the exact diff first."
                ),
                "code": "PREVIEW_REQUIRED",
            }
        ), 428

    # Auto-backup before writing
    cp_dir = cfg.CHECKPOINTS_DIR
    cp_dir.mkdir(parents=True, exist_ok=True)
    ts_tag = clock.now_ist().strftime("%Y%m%d_%H%M%S")
    backup_file = cp_dir / f"trading_params_{ts_tag}.py"
    shutil.copy2(params_path, backup_file)

    with ctx.config_lock:
        with cfg.PARAMS_LOCK:
            atomic_write_text(params_path, new_src, encoding="utf-8")
            try:
                cfg.reload_params()
                cfg.validate_config(check_env_exists=False)
            except Exception as exc:
                atomic_write_text(
                    params_path,
                    backup_file.read_text(encoding="utf-8"),
                    encoding="utf-8",
                )
                cfg.reload_params()
                return jsonify(
                    {"ok": False, "error": f"Validation failed (rolled back): {exc}"}
                ), 400

    exp_state = record_filter_change_experiments(
        ctx.rdir,
        prev_global,
        dict(cfg.FILTER_ACTION),
        prev_by_profile,
        {k: dict(v) for k, v in cfg.FILTER_ACTION_BY_PROFILE.items()},
        checkpoint_id=ts_tag,
    )
    rec = {
        "id": ts_tag,
        "ts": clock.now_ist().isoformat(),
        "version": cfg.STRATEGY_VERSION,
        "note": note,
        "backup_file": str(backup_file.relative_to(cp_dir.parent.parent)),
    }
    append_jsonl_locked(ctx.rdir / "checkpoints.jsonl", rec)

    ctx.invalidate_state_cache(reset_gov=True)
    if should_restart and ctx.restart_handler is not None:
        _rh = ctx.restart_handler
        threading.Thread(target=lambda: (time.sleep(0.4), _rh()), daemon=True).start()
    return jsonify(
        {
            "ok": True,
            "changed": True,
            "checkpoint": rec,
            "experiments": exp_state,
            "restarting": should_restart,
        }
    )


def _route_api_experiments_graduate(
    ctx: _DashboardCtx, csrf_err: Optional[Tuple[Dict[str, Any], int]] = None
):
    err = csrf_err if csrf_err is not None else _check_csrf(ctx.csrf_token, "params")
    if err:
        return jsonify(err[0]), err[1]
    freeze_until = _active_freeze_until()
    if freeze_until:
        return jsonify(
            {
                "ok": False,
                "frozen": True,
                "freeze_until": freeze_until,
                "error": (
                    f"Observation Freeze active through {freeze_until} — experiment "
                    "graduation is locked."
                ),
            }
        ), 423
    body = request.get_json(silent=True) or {}
    exp_id = str(body.get("experiment_id") or "").strip()
    if not exp_id:
        return jsonify({"ok": False, "error": "Missing experiment_id"}), 400
    ok, msg, closed = graduate_experiment(ctx.rdir, exp_id)
    if not ok:
        return jsonify({"ok": False, "error": msg}), 404
    ctx.invalidate_state_cache(reset_gov=True)
    return jsonify({"ok": True, "message": msg, "experiment": closed})


def _route_api_checkpoints(ctx: _DashboardCtx):
    return jsonify(_sanitize_json(_list_checkpoints(ctx.rdir)))


def _route_api_checkpoints_rollback(
    ctx: _DashboardCtx, csrf_err: Optional[Tuple[Dict[str, Any], int]] = None
):
    err = csrf_err if csrf_err is not None else _check_csrf(ctx.csrf_token, "params")
    if err:
        return jsonify(err[0]), err[1]
    guard_err = _check_mutation_guards(ctx, "rollbacks")
    if guard_err is not None:
        return jsonify(guard_err[0]), guard_err[1]
    body = request.get_json(silent=True) or {}
    cp_id = str(body.get("id") or "").strip()
    items = _list_checkpoints(ctx.rdir)
    target = next((x for x in items if str(x.get("id")) == cp_id), None)
    if not target:
        return jsonify({"ok": False, "error": "Checkpoint not found"}), 404
    allowed_dir = cfg.CHECKPOINTS_DIR.resolve()
    cp_root = cfg.CHECKPOINTS_DIR.parent.parent
    bpath = (cp_root / str(target.get("backup_file", "")).strip()).resolve()
    if not bpath.is_relative_to(allowed_dir):
        return jsonify({"ok": False, "error": "Invalid backup path"}), 400
    if not bpath.is_file():
        return jsonify({"ok": False, "error": "Backup file missing on disk"}), 404
    backup_src = bpath.read_text(encoding="utf-8")
    try:
        _validate_params_source(backup_src)
    except Exception as exc:
        return jsonify({"ok": False, "error": f"Invalid backup syntax: {exc}"}), 400
    params_path = PKG_DIR / "trading_params.py"
    prev_src = params_path.read_text(encoding="utf-8")
    with ctx.config_lock:
        with cfg.PARAMS_LOCK:
            atomic_write_text(params_path, backup_src, encoding="utf-8")
            try:
                cfg.reload_params()
                cfg.validate_config(check_env_exists=False)
            except Exception as exc:
                atomic_write_text(params_path, prev_src, encoding="utf-8")
                cfg.reload_params()
                return jsonify(
                    {"ok": False, "error": f"Rollback validation failed: {exc}"}
                ), 400
    _reconcile_rollback_experiments(ctx.rdir, cp_id, str(target.get("ts") or ""))
    ctx.invalidate_state_cache(reset_gov=True)
    return jsonify({"ok": True, "restored_id": cp_id})


def _route_api_logs(ctx: _DashboardCtx):
    candidates = (
        Path.home() / "Library" / "Logs" / "mcx-desk" / "mcx_daemon.log",
        Path.home() / "Library" / "Logs" / "titanium_mcx_paper.log",
    )
    log_path = next((p for p in candidates if p.is_file()), candidates[0])
    lines: List[str] = []
    if log_path.is_file():
        try:
            lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[
                -80:
            ]
        except Exception as exc:
            log.warning("Failed reading daemon log %s: %s", log_path, exc)
            lines = []
    return jsonify(
        _sanitize_json(
            {
                "alerts": _read_deduped_alerts_tail(
                    ctx.rdir / "daemon_alerts.jsonl", 30
                ),
                "log_tail": lines,
            }
        )
    )


def _route_api_quant_brief(ctx: _DashboardCtx):
    req_date = (request.args.get("date") or "").strip()
    code_chg = bool(
        _detect_code_changes(ctx.boot_mtimes, PKG_DIR).get("code_changed", False)
    )
    payload, code = _read_quant_brief(
        ctx.rdir, req_date, boot_ts=ctx.boot_ts, code_changed=code_chg
    )
    return jsonify(_sanitize_json(payload)), code


def _route_api_quant_brief_dismiss(
    ctx: _DashboardCtx, csrf_err: Optional[Tuple[Dict[str, Any], int]] = None
):
    err = (
        csrf_err if csrf_err is not None else _check_csrf(ctx.csrf_token, "quant_brief")
    )
    if err:
        return jsonify(err[0]), err[1]
    body = request.get_json(silent=True) or {}
    version_key = str(body.get("version_key") or "").strip()
    if not version_key:
        version_key = str(
            _get_quant_brief_status(ctx.rdir).get("version_key") or ""
        ).strip()
    if not version_key:
        return jsonify(
            {"ok": False, "error": "No quant brief available to dismiss"}
        ), 400
    _dismiss_quant_brief_key(ctx.rdir, version_key)
    ctx.invalidate_state_cache()
    return jsonify({"ok": True, "dismissed_version_key": version_key})


def _register_all_routes(app: Flask, ctx: _DashboardCtx) -> None:
    """Declarative route registration table (#40)."""
    get_routes = (
        ("/", "index", _route_index),
        ("/health", "health", _route_health),
        ("/api/state", "api_state", _route_api_state),
        ("/api/stream", "api_stream", _route_api_stream),
        ("/api/orders", "api_orders", _route_api_orders),
        ("/api/logs", "api_logs", _route_api_logs),
        ("/api/quant-brief", "api_quant_brief", _route_api_quant_brief),
        ("/api/trades", "api_trades", _route_api_trades),
        ("/api/trades.csv", "api_trades_csv", _route_api_trades_csv),
        ("/api/portfolio", "api_portfolio", _route_api_portfolio),
        ("/api/advisor", "api_advisor", _route_api_advisor),
        ("/api/gates", "api_gates", _route_api_gates),
        ("/api/checkpoints", "api_checkpoints", _route_api_checkpoints),
        ("/api/params", "api_params_get", _route_api_params_get),
    )
    for path, endpoint, handler in get_routes:
        app.add_url_rule(
            path,
            endpoint=endpoint,
            view_func=lambda _h=handler: _h(ctx),
            methods=["GET"],
        )

    app.add_url_rule(
        "/api/trade/<trade_id>",
        endpoint="api_trade_detail",
        view_func=lambda trade_id: _route_api_trade_detail(ctx, trade_id),
        methods=["GET"],
    )

    post_routes = (
        ("/api/restart", "api_restart", _route_api_restart, "restart"),
        ("/api/lane/pause", "api_lane_pause", _route_api_lane_pause, "pause"),
        ("/api/position/flatten", "api_position_flatten", _route_api_position_flatten, "flatten"),
        ("/api/positions/flatten_all", "api_positions_flatten_all", _route_api_positions_flatten_all, "flatten"),
        ("/api/params/preview", "api_params_preview", _route_api_params_preview, "params"),
        ("/api/params/apply", "api_params_apply", _route_api_params_apply, "params"),
        ("/api/experiments/graduate", "api_experiments_graduate", _route_api_experiments_graduate, "params"),
        ("/api/checkpoints/rollback", "api_checkpoints_rollback", _route_api_checkpoints_rollback, "params"),
        ("/api/quant-brief/dismiss", "api_quant_brief_dismiss", _route_api_quant_brief_dismiss, "quant_brief"),
    )
    for path, endpoint, handler, csrf_scope in post_routes:
        app.add_url_rule(
            path,
            endpoint=endpoint,
            view_func=lambda _h=handler, _s=csrf_scope: _h(ctx, _check_csrf(ctx.csrf_token, _s)),
            methods=["POST"],
        )

def create_app(
    state_provider: Callable[[], Dict[str, Any]],
    reports_dir: Optional[Path] = None,
    restart_handler: Optional[Callable[[], None]] = None,
    lane_pause_handler: Optional[Callable[[str, bool], Dict[str, Any]]] = None,
    flatten_handler: Optional[Callable[[str, str], Dict[str, Any]]] = None,
    flatten_all_handler: Optional[Callable[[str], Dict[str, Any]]] = None,
    state_lock: Optional[threading.RLock] = None,
) -> Flask:
    """Creates the local Flask 6-tab Decision-Cockpit dashboard app."""
    app = Flask(
        __name__,
        template_folder=str(DASH_DIR / "templates"),
        static_folder=str(DASH_DIR / "static"),
    )
    app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0

    @app.after_request
    def _set_security_headers(resp: Response) -> Response:
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "object-src 'none'",
        )
        if request.path.startswith("/static/") or (
            request.path.startswith("/api/") and request.path != "/api/stream"
        ):
            resp.headers["Cache-Control"] = (
                "no-store, no-cache, must-revalidate, max-age=0"
            )
        return resp

    ctx = _DashboardCtx(
        app=app,
        state_provider=state_provider,
        rdir=reports_dir or cfg.REPORTS_DIR,
        boot_mtimes=_snapshot_code_mtimes(PKG_DIR),
        boot_ts=round(time.time(), 3),
        csrf_token=secrets.token_urlsafe(32),
        restart_handler=restart_handler,
        lane_pause_handler=lane_pause_handler,
        flatten_handler=flatten_handler,
        flatten_all_handler=flatten_all_handler,
        config_lock=state_lock or cfg.PARAMS_LOCK,
    )
    _register_all_routes(app, ctx)
    setattr(app, "notify_live_update", ctx.notify_update)
    setattr(app, "dashboard_ctx", ctx)
    return app


def _standalone_state_provider(rdir: Optional[Path] = None) -> Dict[str, Any]:
    now_ist = clock.now_ist()
    hm = clock.hhmm(now_ist)
    market_closed = (now_ist.weekday() >= 5) or not (855 <= hm <= 2355)
    target_rdir = rdir or cfg.REPORTS_DIR
    open_positions = _load_open_positions_from_file(target_rdir)
    open_shadows = _load_open_shadows_from_file(target_rdir)
    lane_status = _build_lane_status_from_trades(
        target_rdir, now_ist, open_positions=open_positions
    )
    radar_rows = [
        default_radar_row(
            "CRUDEOIL",
            "CRUDEOIL",
            "MCX_CRUDE",
            "MCX_FO",
            cfg.PROFILES["CRUDEOIL"].signal_timeframe_min,
            "Standby",
        ),
        default_radar_row(
            "NATGASMINI",
            "NATGASMINI",
            "MCX_NATGAS",
            "MCX_FO",
            cfg.PROFILES["NATGASMINI"].signal_timeframe_min,
            "Standby",
        ),
    ] + [
        default_radar_row(
            sym,
            "NSE_STOCK",
            "NSE_STOCKS",
            "NSE_FO",
            cfg.PROFILES["NSE_STOCK"].signal_timeframe_min,
            "Standby",
        )
        for sym in cfg.STOCK_UNIVERSE
    ]
    return {
        "server_ts": now_ist.isoformat(),
        "strategy_version": cfg.STRATEGY_VERSION,
        "checkpoint": cfg.STRATEGY_CHECKPOINT,
        "market_closed": market_closed,
        "auto_start_hhmm": cfg.AUTO_START_HHMM,
        "auto_shutdown_enabled": cfg.AUTO_SHUTDOWN_ENABLED,
        "auto_shutdown_hhmm": clock.mcx_shutdown_hhmm(now_ist),
        "token_expiry_iso": clock.next_token_expiry_ist(now_ist).isoformat(),
        "token_expiry_sec": int(clock.seconds_until_token_expiry(now_ist)),
        "port": cfg.DASHBOARD_PORT,
        "ws_connected": False,
        "feed_state": "MARKET_CLOSED" if market_closed else "DISCONNECTED",
        "feed_last_error": "",
        "feed_paused": False,
        "feed_paused_reason": "Standby (Market Closed)" if market_closed else "",
        "reconnect_count": 0,
        "dropped_ticks": 0,
        "out_of_order_frames": 0,
        "subscribed_keys": 0,
        "last_tick_ts": None,
        "tick_age_sec": None,
        "ingress_telemetry": {
            "dropped_stale_ticks": 0,
            "dropped_future_ticks": 0,
            "dropped_ooo_ticks": 0,
            "seeded_snapshots": 0,
            "deduped_quotes": 0,
            "bar_close_late_count": 0,
            "bar_close_late_post_reconnect": 0,
        },
        "tickers": [
            default_ticker_row("CRUDEOIL", "CRUDE", "MCX_FO"),
            default_ticker_row("NATGASMINI", "NATGAS", "MCX_FO"),
            default_ticker_row("NIFTY 50", "NIFTY", "NSE_INDEX"),
        ],
        "radar": radar_rows,
        **build_state_snapshot_tail(open_positions, open_shadows, lane_status, cfg),
    }


def _standalone_restart() -> None:
    old_pid = os.getpid()
    py_exec = shlex.quote(sys.executable)
    script = shlex.quote(str(DASH_DIR / "paper_dashboard.py"))
    pkg_dir = shlex.quote(str(PKG_DIR))
    log_dir = Path.home() / "Library" / "Logs" / "mcx-desk"
    os.makedirs(log_dir, mode=0o700, exist_ok=True)
    log_file = shlex.quote(str(log_dir / "mcx_dashboard.log"))
    relaunch_cmd = (
        f"for _ in $(seq 1 40); do kill -0 {old_pid} 2>/dev/null || break; sleep 0.2; "
        "done; "
        f"sleep 0.4; cd {pkg_dir} && exec {py_exec} {script} >> {log_file} 2>&1"
    )
    spawn_detached_process(["/bin/bash", "-c", relaunch_cmd], cwd=str(PKG_DIR))
    sys.exit(0)


if __name__ == "__main__":
    app = create_app(
        _standalone_state_provider, cfg.REPORTS_DIR, restart_handler=_standalone_restart
    )
    run_dashboard_server(app, cfg.DASHBOARD_HOST, cfg.DASHBOARD_PORT)
