"""Local 6-Tab Interactive Decision-Cockpit Paper Trading Dashboard on 127.0.0.1:8501 (v4.0)."""
from __future__ import annotations

import ast
import csv
from datetime import date, datetime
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
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from flask import Flask, Response, jsonify, render_template, request

from core import clock
from core import config as cfg
from core.io_utils import append_jsonl_locked, atomic_write_json, atomic_write_text
from core import models as m
from dashboard.analytics import (
    _compute_group_kpis,
    compute_breakdown_matrices,
    compute_decision_advisor,
    compute_equity_and_drawdown,
    compute_fee_drag_pct,
    compute_gate_funnel,
    compute_max_dd_pcts,
    compute_trade_giveback,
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
from execution.execution_engine import compute_order_charges
from execution.risk_manager import RiskManager
from shadow.shadow_lab import summarize_shadow_ghosts, summarize_shadow_sessions, summarize_shadow_strategies
from strategy import exits

DASH_DIR = Path(__file__).resolve().parent
ROOT_DIR = DASH_DIR.parent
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


def _check_csrf(csrf_token: str, expected_action: str = "") -> Optional[Tuple[Dict[str, Any], int]]:
    token_hdr = (request.headers.get("X-Titanium-Token") or "").strip()
    origin = (request.headers.get("Origin") or "").rstrip("/")
    referer = request.headers.get("Referer") or ""
    host_origin = request.host_url.rstrip("/")
    same_origin = (origin == host_origin) or referer.startswith(host_origin + "/")
    token_ok = bool(csrf_token and token_hdr and hmac.compare_digest(token_hdr, csrf_token))
    if token_ok and same_origin:
        return None
    return ({"ok": False, "error": "Forbidden: missing or invalid X-Titanium-Token or same-origin"}, 403)


def _read_jsonl_all(path: Path) -> List[Dict[str, Any]]:
    if not path.is_file():
        return []
    out: List[Dict[str, Any]] = []
    for ln in path.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        try:
            out.append(json.loads(ln))
        except Exception as exc:
            _record_parse_error(path, exc)
            continue
    return out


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


def _read_deduped_alerts_tail(path: Path, limit: int = 25, scan_limit: int = 5000) -> List[Dict[str, Any]]:
    """Reads recent daemon alerts newest-first, collapsing consecutive identical (level, title, message) floods."""
    raw = _read_jsonl_tail(path, limit=scan_limit)
    collapsed: List[Dict[str, Any]] = []
    for rec in raw:
        key = (
            str(rec.get("level") or ""),
            str(rec.get("title") or ""),
            str(rec.get("message") or ""),
        )
        if collapsed and collapsed[-1].get("_dedupe_key") == key:
            collapsed[-1]["repeat_count"] = int(collapsed[-1].get("repeat_count", 1)) + 1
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


def _read_latest_decisions(rdir: Path, limit: int = 200) -> List[Dict[str, Any]]:
    files = sorted(rdir.glob("decisions_*.jsonl"))
    if not files:
        return []
    return _read_jsonl_tail(files[-1], limit=limit)


def _parse_iso_ts(ts_str: str) -> Optional[datetime]:
    if not ts_str:
        return None
    try:
        return datetime.fromisoformat(str(ts_str))
    except Exception:
        return None


def _read_latest_orders(rdir: Path, limit: int = 100) -> List[Dict[str, Any]]:
    """Returns 1 consolidated row per trade for today's IST session (Open + Closed + any Rejected orders)."""
    now = clock.now_ist()
    today_iso = now.date().isoformat()
    session_date = today_iso
    cand = rdir / f"orders_{today_iso}.jsonl"
    order_file: Optional[Path] = cand if cand.is_file() else None

    rows: List[Dict[str, Any]] = []

    # 1. Currently open positions (1 live row each)
    for op in _load_open_positions_from_file(rdir):
        unr = op.get("unrealized_inr")
        entry_chg = round(float(op.get("entry_charges_inr", 0.0) or 0.0), 2)
        net_unr = round(float(unr) - entry_chg, 2) if unr is not None else None
        pos_1r = float(op.get("position_1r_inr", 0.0) or 0.0)
        live_net_r = round(float(net_unr) / pos_1r, 2) if (net_unr is not None and pos_1r > 0) else None
        rows.append({
            "kind": "OPEN",
            "trade_id": op.get("trade_id"),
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
            "mfe_r": op.get("mfe_r"),
            "mae_r": op.get("mae_r"),
            "bars_held": op.get("bars_held"),
            "exit_reason": None,
            "state": "OPEN",
            "is_open": True,
        })

    # 2. Closed trades from the latest session (1 consolidated row per trade)
    for t in _read_jsonl_all(rdir / "trades.jsonl"):
        e_ts = str(t.get("entry_ts") or "")
        x_ts = str(t.get("exit_ts") or "")
        if not (x_ts.startswith(session_date) or e_ts.startswith(session_date)):
            continue
        lots = int(t.get("lots", 0) or 0)
        lot_size = int(t.get("lot_size", 0) or 0)
        r_pts = float(t.get("initial_opt_risk_pts", 0.0) or 0.0)
        rows.append({
            "kind": "CLOSED",
            "trade_id": t.get("trade_id"),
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
            "net_pnl_inr": float(t.get("net_pnl_inr", 0.0) or 0.0),
            "position_1r_inr": round(r_pts * lots * lot_size, 2),
            "net_r": float(t.get("net_r", 0.0) or 0.0),
            "mfe_r": float(t.get("mfe_r", 0.0) or 0.0),
            "mae_r": float(t.get("mae_r", 0.0) or 0.0),
            "bars_held": t.get("bars_held"),
            "exit_reason": t.get("exit_reason"),
            "exit_stage": t.get("exit_stage"),
            "state": "CLOSED",
            "is_open": False,
        })

    # 3. Any rejected / unfilled orders from the active session's order tape
    if order_file and order_file.is_file():
        for o in _read_jsonl_all(order_file):
            st = str(o.get("state") or "").upper()
            if st == "FILLED":
                continue
            rows.append({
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
            })

    open_rows = sorted([r for r in rows if r.get("kind") == "OPEN"], key=lambda r: str(r.get("ts") or ""), reverse=True)
    other_rows = sorted([r for r in rows if r.get("kind") != "OPEN"], key=lambda r: str(r.get("ts") or ""), reverse=True)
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
    path = rdir / "open_positions.json"
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(raw, dict):
        return []
    rows: List[Dict[str, Any]] = []
    for tid, d in raw.items():
        if not isinstance(d, dict):
            continue
        try:
            cd = d.get("contract") or {}
            lots = int(d.get("lots", 0))
            lot_size = int(cd.get("lot_size", 0))
            total_units = lots * lot_size
            entry_fill = float(d.get("entry_fill", 0.0))
            opt_risk_pts = float(d.get("opt_risk_pts", 0.0))
            peak_bid = float(d.get("peak_bid", entry_fill))
            live_bid = float(d.get("last_live_bid") if d.get("last_live_bid") is not None else peak_bid)
            unr_inr = round((live_bid - entry_fill) * total_units, 2)
            prof_key = str(d.get("profile_key") or "")
            milestones: Dict[str, Any] = {}
            if prof_key in cfg.PROFILES and cd:
                try:
                    prof = cfg.PROFILES[prof_key]
                    contract = m.Contract(
                        symbol=str(cd.get("symbol", d.get("symbol", ""))),
                        exchange=str(cd.get("exchange", prof.exchange)),
                        instrument_key=str(cd.get("instrument_key", "")),
                        trading_symbol=str(cd.get("trading_symbol", "")),
                        side=m.Side(str(cd.get("side", "CE"))),
                        strike=float(cd.get("strike", 0.0)),
                        expiry=date.fromisoformat(str(cd["expiry"])) if cd.get("expiry") else clock.today_ist(),
                        lot_size=lot_size,
                        tick_size=float(cd.get("tick_size", 0.05)),
                        freeze_qty=int(cd.get("freeze_qty", 0)),
                    )
                    pos = m.Position(
                        trade_id=str(d.get("trade_id", tid)),
                        lane=m.Lane(str(d["lane"])),
                        profile_key=prof_key,
                        symbol=str(d.get("symbol", "")),
                        contract=contract,
                        lots=lots,
                        entry_ts=datetime.fromisoformat(str(d["entry_ts"])),
                        entry_fill=entry_fill,
                        initial_opt_sl=float(d.get("initial_opt_sl", 0.0)),
                        current_opt_sl=float(d.get("current_opt_sl", 0.0)),
                        opt_risk_pts=opt_risk_pts,
                        underlying_entry=float(d.get("underlying_entry", 0.0)),
                        underlying_sl=float(d.get("underlying_sl", 0.0)),
                        underlying_sl_active=bool(d.get("underlying_sl_active", True)),
                        state=m.PositionState(str(d.get("state", m.PositionState.OPEN_ACTIVE.value))),
                        peak_bid=peak_bid,
                        last_live_bid=live_bid,
                        exit_stage=str(d.get("exit_stage", "OPEN_RISK")),
                        active_rung=int(d.get("active_rung", 0)),
                        bars_held=int(d.get("bars_held", 0)),
                        bars_since_peak=int(d.get("bars_since_peak", 0)),
                        mfe_r=float(d.get("mfe_r", 0.0)),
                        mae_r=float(d.get("mae_r", 0.0)),
                        sl_breach_ticks=int(d.get("sl_breach_ticks", 0)),
                        u_sl_breach_ticks=int(d.get("u_sl_breach_ticks", 0)),
                        entry_charges_inr=float(d.get("entry_charges_inr", 0.0)),
                        setup_reason=str(d.get("setup_reason", "")),
                        shadow_tags=tuple(d.get("shadow_tags", ())),
                    )
                    est_sell = compute_order_charges(contract.exchange, "SELL", total_units, live_bid or entry_fill)["total"]
                    be_buf = exits.compute_be_buf_pts(pos.entry_charges_inr, est_sell, total_units, pos.tick_size, prof.exit_slip_ticks)
                    milestones = exits.describe_exit_milestones(pos, prof, be_buf)
                except Exception:
                    milestones = {}
            active_rung = int(d.get("active_rung", 0))
            s1_trg = float(milestones.get("stage1_trigger_px", 0.0) or 0.0)
            s2_trg = float(milestones.get("stage2_trigger_px", 0.0) or 0.0)
            tp_trg = float(milestones.get("target_px", 0.0) or 0.0)
            rows.append({
                "trade_id": str(d.get("trade_id", tid)),
                "lane": str(d.get("lane", "")),
                "symbol": str(d.get("symbol", "")),
                "trading_symbol": str(cd.get("trading_symbol", d.get("symbol", ""))),
                "side": str(cd.get("side", "")),
                "setup_reason": str(d.get("setup_reason", "")),
                "lots": lots,
                "lot_size": lot_size,
                "entry_ts": str(d.get("entry_ts", "")),
                "entry_fill": entry_fill,
                "initial_opt_sl": float(d.get("initial_opt_sl", 0.0)),
                "position_1r_inr": round(opt_risk_pts * total_units, 2),
                "live_bid": round(live_bid, 2),
                "last_live_bid": round(live_bid, 2),
                "s1_pending_confirm": bool(s1_trg > 0 and live_bid >= s1_trg and active_rung < 1),
                "s2_pending_confirm": bool(s2_trg > 0 and live_bid >= s2_trg and active_rung < 2),
                "tp_pending_confirm": bool(tp_trg > 0 and live_bid >= tp_trg and peak_bid < tp_trg),
                "dead_trade_near": bool(
                    prof_key in cfg.PROFILES
                    and cfg.PROFILES[prof_key].dead_trade_max_bars > 0
                    and int(d.get("bars_held", 0)) >= cfg.PROFILES[prof_key].dead_trade_max_bars - 1
                    and float(d.get("mfe_r", 0.0)) < float(cfg.DEAD_TRADE_MAX_PEAK_R)
                ),
                "cur_locked_net_inr": round(float(milestones.get("cur_locked_net_inr", 0.0) or 0.0), 2),
                "unrealized_inr": unr_inr,
                "entry_charges_inr": round(float(d.get("entry_charges_inr", 0.0) or 0.0), 2),
                "current_opt_sl": float(d.get("current_opt_sl", 0.0)),
                "sl_breach_ticks": int(d.get("sl_breach_ticks", 0)),
                "sl_confirm_ticks": int(cfg.PROFIT_LOCK_CONFIRM_TICKS if active_rung >= 1 else (cfg.PROFILES[prof_key].opt_stop_confirm_ticks if prof_key in cfg.PROFILES else 3)),
                "peak_bid": peak_bid,
                "active_rung": active_rung,
                "exit_stage": str(d.get("exit_stage", "OPEN_RISK")),
                "mfe_r": round(float(d.get("mfe_r", 0.0)), 3),
                "mae_r": round(float(d.get("mae_r", 0.0)), 3),
                "bars_held": int(d.get("bars_held", 0)),
                "shadow_tags": list(d.get("shadow_tags", [])),
                "milestones": milestones,
            })
        except Exception:
            continue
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
        live_bid = last_bid if last_bid > 0 else (peak_bid if peak_bid > 0 else entry_fill)
        unr_inr = round((live_bid - entry_fill) * lot_size, 2)
        unr_r = round((live_bid - entry_fill) / max(0.05, opt_risk_pts), 2) if opt_risk_pts > 0 else 0.0
        rows.append({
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
        })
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
            lane = m.Lane(rec["lane"])
            prof_key = (
                "CRUDEOIL" if lane == m.Lane.MCX_CRUDE
                else ("NATGASMINI" if lane == m.Lane.MCX_NATGAS else "NSE_STOCK")
            )
            ct = m.ClosedTrade(
                trade_id=str(rec["trade_id"]),
                lane=lane,
                profile_key=prof_key,
                symbol=str(rec["symbol"]),
                contract_key=str(rec.get("contract_key", "")),
                trading_symbol=str(rec.get("trading_symbol", "")),
                side=m.Side(rec["side"]),
                lot_size=int(rec.get("lot_size", 1)),
                lots=int(rec.get("lots", 1)),
                entry_ts=datetime.fromisoformat(rec["entry_ts"]),
                exit_ts=datetime.fromisoformat(rec["exit_ts"]),
                entry_fill=float(rec.get("entry_fill", 0.0)),
                exit_fill=float(rec.get("exit_fill", 0.0)),
                initial_opt_risk_pts=float(rec.get("initial_opt_risk_pts", 0.0)),
                exit_reason=str(rec.get("exit_reason", "")),
                gross_pnl_inr=float(rec.get("gross_pnl_inr", 0.0)),
                charges_inr=float(rec.get("charges_inr", 0.0)),
                net_pnl_inr=float(rec.get("net_pnl_inr", 0.0)),
                net_r=float(rec.get("net_r", 0.0)),
                mfe_r=float(rec.get("mfe_r", 0.0)),
                mae_r=float(rec.get("mae_r", 0.0)),
                bars_held=int(rec.get("bars_held", 0)),
                active_rung_reached=int(rec.get("active_rung_reached", 0)),
                exit_stage=str(rec.get("exit_stage", "OPEN_RISK")),
                shadow_tags=tuple(rec.get("shadow_tags", ())),
            )
            risk.record_closed_trade(ct, cfg.PROFILES[prof_key])
        except Exception:
            continue
    open_list = open_positions if open_positions is not None else []
    open_by_lane = {
        "MCX_CRUDE": sum(1 for p in open_list if str(p.get("lane", "")) == "MCX_CRUDE"),
        "MCX_NATGAS": sum(1 for p in open_list if str(p.get("lane", "")) == "MCX_NATGAS"),
        "NSE_STOCKS": sum(1 for p in open_list if str(p.get("lane", "")) == "NSE_STOCKS"),
    }
    return {
        "MCX_CRUDE": risk.lane_status(m.Lane.MCX_CRUDE, cfg.PROFILES["CRUDEOIL"], now=now, open_count=open_by_lane["MCX_CRUDE"]),
        "MCX_NATGAS": risk.lane_status(m.Lane.MCX_NATGAS, cfg.PROFILES["NATGASMINI"], now=now, open_count=open_by_lane["MCX_NATGAS"]),
        "NSE_STOCKS": risk.lane_status(m.Lane.NSE_STOCKS, cfg.PROFILES["NSE_STOCK"], now=now, open_count=open_by_lane["NSE_STOCKS"]),
    }


def _summarize_day(rdir: Path, day_iso: str) -> Dict[str, Any]:
    all_trades = _read_jsonl_all(rdir / "trades.jsonl")
    day_trades = [
        t for t in all_trades
        if str(t.get("exit_ts") or t.get("entry_ts") or "").startswith(day_iso)
    ]
    day_trades.reverse()
    dec_file = rdir / f"decisions_{day_iso}.jsonl"
    decisions = _read_jsonl_tail(dec_file, limit=200) if dec_file.is_file() else []
    n = len(day_trades)
    wins = sum(1 for t in day_trades if float(t.get("net_pnl_inr", 0.0)) > 0)
    losses = n - wins
    gross = round(sum(float(t.get("gross_pnl_inr", 0.0)) for t in day_trades), 2)
    charges = round(sum(float(t.get("charges_inr", 0.0)) for t in day_trades), 2)
    net = round(sum(float(t.get("net_pnl_inr", 0.0)) for t in day_trades), 2)
    avg_r = round(sum(float(t.get("net_r", 0.0)) for t in day_trades) / max(1, n), 2) if n else 0.0
    nets = [float(t.get("net_pnl_inr", 0.0)) for t in day_trades]
    return {
        "date": day_iso,
        "available_dates": _available_dates(rdir),
        "summary": {
            "trades": n,
            "wins": wins,
            "losses": losses,
            "win_rate_pct": round((wins / max(1, n)) * 100.0, 1) if n else 0.0,
            "gross_pnl_inr": gross,
            "charges_inr": charges,
            "net_pnl_inr": net,
            "avg_r": avg_r,
            "best_inr": round(max(nets), 2) if nets else 0.0,
            "worst_inr": round(min(nets), 2) if nets else 0.0,
        },
        "trades": day_trades,
        "decisions": decisions,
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

        rows.append({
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
            "readiness_gap": "Ready for live review" if not gaps else " · ".join(gaps[:2]),
        })
    return rows


def _summarize_shadow(path: Path, lane_filter: str = "") -> Dict[str, Dict[str, float]]:
    if not path.is_file():
        return {}
    lf = lane_filter.strip().upper()
    totals: Dict[str, float] = {}
    paired_base_totals: Dict[str, float] = {}
    counts: Dict[str, int] = {}
    wins: Dict[str, int] = {}
    censored: Dict[str, int] = {}
    tracking: Dict[str, int] = {}
    for ln in path.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(ln)
            if lf and lf != "ALL" and str(rec.get("lane", "")).upper() != lf:
                continue
            variants = rec.get("variants", {})
            base_v = variants.get("V0_BASELINE") or {}
            base_valid = base_v.get("exit_reason") not in ("MARK_AT_BASE_EXIT", "NO_TICK_TRAIL", "TRACKING_POST_EXIT", None)
            base_net = float(base_v.get("net_pnl_inr", 0.0)) if base_valid else 0.0
            for vid, vdata in variants.items():
                rsn = vdata.get("exit_reason")
                if rsn == "TRACKING_POST_EXIT":
                    tracking[vid] = tracking.get(vid, 0) + 1
                    continue
                if rsn in ("MARK_AT_BASE_EXIT", "NO_TICK_TRAIL"):
                    censored[vid] = censored.get(vid, 0) + 1
                    continue
                net = float(vdata.get("net_pnl_inr", 0.0))
                totals[vid] = totals.get(vid, 0.0) + net
                paired_base_totals[vid] = paired_base_totals.get(vid, 0.0) + base_net
                counts[vid] = counts.get(vid, 0) + 1
                if net > 0:
                    wins[vid] = wins.get(vid, 0) + 1
        except Exception:
            continue
    return {
        vid: {
            "count": counts.get(vid, 0),
            "censored": censored.get(vid, 0),
            "tracking": tracking.get(vid, 0),
            "win_rate_pct": round((wins.get(vid, 0) / max(1, counts.get(vid, 0))) * 100.0, 1),
            "total": round(totals.get(vid, 0.0), 2),
            "avg": round(totals.get(vid, 0.0) / max(1, counts.get(vid, 0)), 2),
            "delta_vs_baseline": 0.0 if vid == "V0_BASELINE" else round(totals.get(vid, 0.0) - paired_base_totals.get(vid, 0.0), 2),
        }
        for vid in sorted(totals.keys() | censored.keys() | tracking.keys())
    }


def _get_shadow_exit_trades(rdir: Path, variant_id: str, lane_filter: str = "") -> List[Dict[str, Any]]:
    """Returns uncensored paired trades for a specific exit replay variant, newest-first."""
    vid = variant_id.strip()
    if not vid:
        return []
    lf = lane_filter.strip().upper()
    trade_by_id = {
        str(t.get("trade_id")): t
        for t in _read_jsonl_all(rdir / "trades.jsonl")
        if t.get("trade_id")
    }
    rows: List[Dict[str, Any]] = []
    for rec in _read_jsonl_all(rdir / "shadow_trades.jsonl"):
        if lf and lf != "ALL" and str(rec.get("lane", "")).upper() != lf:
            continue
        variants = rec.get("variants") or {}
        vdata = variants.get(vid)
        if not isinstance(vdata, dict):
            continue
        if vdata.get("exit_reason") in ("MARK_AT_BASE_EXIT", "NO_TICK_TRAIL", "TRACKING_POST_EXIT", None):
            continue
        base_v = variants.get("V0_BASELINE") or {}
        base_valid = base_v.get("exit_reason") not in ("MARK_AT_BASE_EXIT", "NO_TICK_TRAIL", "TRACKING_POST_EXIT", None)
        tid = str(rec.get("trade_id") or "")
        tr = trade_by_id.get(tid) or {}
        actual_net = float(base_v.get("net_pnl_inr", tr.get("net_pnl_inr", 0.0))) if base_valid else float(tr.get("net_pnl_inr", 0.0))
        actual_exit_reason = str(base_v.get("exit_reason") or tr.get("exit_reason") or "")
        actual_exit_price = float(base_v.get("exit_price", tr.get("exit_fill", 0.0)) or 0.0)
        v_net = float(vdata.get("net_pnl_inr", 0.0))
        rows.append({
            "trade_id": tid,
            "lane": str(rec.get("lane") or tr.get("lane") or ""),
            "symbol": str(rec.get("symbol") or tr.get("symbol") or ""),
            "trading_symbol": str(tr.get("trading_symbol") or f"{rec.get('symbol', '')} {rec.get('side', '')}".strip()),
            "setup_reason": str(tr.get("setup_reason") or ""),
            "exit_ts": str(rec.get("exit_time") or tr.get("exit_ts") or ""),
            "entry_fill": float(rec.get("entry_fill", tr.get("entry_fill", 0.0)) or 0.0),
            "actual_exit_reason": actual_exit_reason,
            "actual_exit_price": actual_exit_price,
            "actual_net_pnl_inr": round(actual_net, 2),
            "variant_exit_reason": str(vdata.get("exit_reason") or ""),
            "variant_exit_price": float(vdata.get("exit_price", 0.0) or 0.0),
            "variant_net_pnl_inr": round(v_net, 2),
            "delta_inr": 0.0 if vid == "V0_BASELINE" else round(v_net - actual_net, 2),
        })
    rows.sort(key=lambda x: str(x.get("exit_ts") or ""), reverse=True)
    return rows


def _get_shadow_jsonl_trades(path: Path, tag: str, lane_filter: str = "") -> List[Dict[str, Any]]:
    """Returns closed shadow trades matching tag & optional lane from shadow_ghosts.jsonl or shadow_entries.jsonl, newest-first."""
    target_tag = tag.strip()
    if not target_tag or not path.is_file():
        return []
    lf = lane_filter.strip().upper()
    rows: List[Dict[str, Any]] = []
    for rec in _read_jsonl_all(path):
        if str(rec.get("tag", "UNKNOWN")) != target_tag:
            continue
        if lf and lf != "ALL" and str(rec.get("lane", "")).upper() != lf:
            continue
        rows.append({
            "shadow_id": str(rec.get("shadow_id") or ""),
            "tag": str(rec.get("tag") or ""),
            "lane": str(rec.get("lane") or ""),
            "session_bucket": str(rec.get("session_bucket") or ""),
            "symbol": str(rec.get("symbol") or ""),
            "trading_symbol": str(rec.get("trading_symbol") or rec.get("symbol") or ""),
            "side": str(rec.get("side") or ""),
            "entry_ts": str(rec.get("entry_ts") or ""),
            "exit_ts": str(rec.get("exit_ts") or ""),
            "entry_fill": float(rec.get("entry_fill", 0.0) or 0.0),
            "exit_fill": float(rec.get("exit_fill", 0.0) or 0.0),
            "opt_risk_pts": float(rec.get("opt_risk_pts", 0.0) or 0.0),
            "exit_reason": str(rec.get("exit_reason") or ""),
            "exit_stage": str(rec.get("exit_stage") or ""),
            "gross_pnl_inr": round(float(rec.get("gross_pnl_inr", 0.0) or 0.0), 2),
            "charges_inr": round(float(rec.get("charges_inr", 0.0) or 0.0), 2),
            "net_pnl_inr": round(float(rec.get("net_pnl_inr", 0.0) or 0.0), 2),
            "net_r": round(float(rec.get("net_r", 0.0) or 0.0), 3),
            "mfe_r": round(float(rec.get("mfe_r", 0.0) or 0.0), 3),
            "mae_r": round(float(rec.get("mae_r", 0.0) or 0.0), 3),
            "bars_held": int(rec.get("bars_held", 0) or 0),
            "detail": str(rec.get("detail") or ""),
        })
    rows.sort(key=lambda x: str(x.get("exit_ts") or x.get("entry_ts") or ""), reverse=True)
    return rows


def _iter_code_files(root: Path = ROOT_DIR) -> List[Path]:
    files: List[Path] = []
    for sub in (".", "core", "feed", "strategy", "execution", "shadow", "dashboard"):
        d = root / sub if sub != "." else root
        if d.is_dir():
            for fp in d.glob("*.py"):
                if fp.name not in _CODE_WATCH_EXCLUDES:
                    files.append(fp)
    tpl_dir = root / "dashboard" / "templates"
    if tpl_dir.is_dir():
        files.extend(tpl_dir.glob("*.html"))
    static_dir = root / "dashboard" / "static"
    if static_dir.is_dir():
        files.extend(static_dir.glob("*.js"))
        files.extend(static_dir.glob("*.css"))
    return files


def _snapshot_code_mtimes(root: Path = ROOT_DIR) -> Dict[str, float]:
    snap: Dict[str, float] = {}
    for fp in _iter_code_files(root):
        try:
            snap[fp.relative_to(root).as_posix()] = fp.stat().st_mtime
        except OSError:
            continue
    return snap


def _detect_code_changes(boot_mtimes: Dict[str, float], root: Path = ROOT_DIR) -> Dict[str, Any]:
    changed: List[str] = []
    latest_mtime = 0.0
    for fp in _iter_code_files(root):
        try:
            cur_mtime = fp.stat().st_mtime
        except OSError:
            continue
        rel = fp.relative_to(root).as_posix()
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
        "MCX_CRUDE": round(float(RiskManager.effective_lane_capital(cfg.PROFILES["CRUDEOIL"], now)), 2),
        "MCX_NATGAS": round(float(RiskManager.effective_lane_capital(cfg.PROFILES["NATGASMINI"], now)), 2),
        "NSE_STOCKS": round(float(RiskManager.effective_lane_capital(cfg.PROFILES["NSE_STOCK"], now)), 2),
    }

    all_trades = _read_jsonl_all(rdir / "trades.jsonl")
    pnl_before_month = 0.0
    pnl_before_today = 0.0
    today_trades: List[Dict[str, Any]] = []
    last_prior_session: Optional[str] = None

    for t in all_trades:
        t_date = str(t.get("exit_ts") or t.get("entry_ts") or "")[:10]
        net = float(t.get("net_pnl_inr", 0.0))
        if len(t_date) == 10:
            if t_date < month_start_iso:
                pnl_before_month += net
            if t_date < today_iso:
                pnl_before_today += net
                if last_prior_session is None or t_date > last_prior_session:
                    last_prior_session = t_date
            elif t_date == today_iso:
                today_trades.append(t)

    if last_prior_session is None:
        for d in _available_dates(rdir):
            if d < today_iso:
                last_prior_session = d
                break

    today_trades.sort(key=lambda t: str(t.get("exit_ts") or t.get("entry_ts") or ""))
    today_closed = len(today_trades)
    today_wins = sum(1 for t in today_trades if float(t.get("net_pnl_inr", 0.0)) > 0)
    today_losses = today_closed - today_wins
    today_win_rate = round((today_wins / today_closed) * 100.0, 1) if today_closed else 0.0
    today_realised_pnl = round(sum(float(t.get("net_pnl_inr", 0.0)) for t in today_trades), 2)

    cum = 0.0
    peak = 0.0
    max_dd = 0.0
    for t in today_trades:
        cum += float(t.get("net_pnl_inr", 0.0))
        if cum > peak:
            peak = cum
        dd = peak - cum
        if dd > max_dd:
            max_dd = dd

    monthly_starting_capital = round(base_capital + pnl_before_month, 2)
    starting_capital = round(base_capital + pnl_before_today, 2)
    current_capital = round(starting_capital + today_realised_pnl, 2)

    deployed = round(
        sum(
            float(p.get("entry_fill", 0.0)) * int(p.get("lots", 0)) * int(p.get("lot_size", 0))
            for p in (open_positions or [])
        ),
        2,
    )
    free = round(current_capital - deployed, 2)

    events: List[tuple[str, int, float]] = []
    for t in today_trades:
        notional = float(t.get("entry_fill", 0.0)) * int(t.get("lots", 0)) * int(t.get("lot_size", 0))
        if notional > 0:
            e_ts = str(t.get("entry_ts") or "")
            x_ts = str(t.get("exit_ts") or e_ts)
            events.append((e_ts, 1, notional))
            events.append((x_ts, 0, -notional))
    for p in (open_positions or []):
        notional = float(p.get("entry_fill", 0.0)) * int(p.get("lots", 0)) * int(p.get("lot_size", 0))
        if notional > 0:
            events.append((str(p.get("entry_ts") or ""), 1, notional))
    events.sort(key=lambda item: (item[0], item[1]))
    running_deployed = 0.0
    peak_deployed = deployed
    for _, _, delta in events:
        running_deployed += delta
        if running_deployed > peak_deployed:
            peak_deployed = running_deployed
    peak_deployed = round(max(0.0, peak_deployed), 2)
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
    account_loss_used_pct = round(min(100.0, (loss_used / max(1.0, max_acct_loss)) * 100.0), 1)

    return {
        "base_capital": base_capital,
        "account_max_daily_loss_pct": round(float(getattr(cfg, "ACCOUNT_MAX_DAILY_LOSS_PCT", 0.08)) * 100.0, 2),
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


def _filter_trades(rows: List[Dict[str, Any]], args: Dict[str, str]) -> List[Dict[str, Any]]:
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
        if version and version != "ALL" and str(t.get("strategy_version") or "legacy") != version:
            continue
        if lane and lane != "ALL" and str(t.get("lane") or "").upper() != lane:
            continue
        if setup and setup != "ALL" and str(t.get("setup_reason") or "").upper() != setup:
            continue
        if exit_rsn and exit_rsn != "ALL" and str(t.get("exit_reason") or "").upper() != exit_rsn:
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
    "MCX_CRUDE_MORNING_CAP_RS": float,
    "MCX_NATGAS_MORNING_CAP_RS": float,
    "PROFIT_LOCK_CONFIRM_TICKS": int,
    "OPT_STOP_DEEP_BREACH_R": float,
    "SHADOW_STRATEGY_LAB_ENABLED": bool,
    "SHADOW_GHOST_LAB_ENABLED": bool,
    "SHADOW_MCX_FULL_DAY_ENABLED": bool,
}

_EDITABLE_PROFILE_KEYS = {
    "capital_rs": float,
    "max_daily_loss_rs": float,
    "max_trade_risk_rs": float,
    "max_lots_cap": int,
    "max_concurrent": int,
    "max_daily_trades": int,
    "min_vol_ratio": float,
    "adx_min": float,
    "sl_atr_mult": float,
    "min_opt_risk_pct": float,
    "unified_stage1_trigger_r": float,
    "unified_stage2_start_r": float,
    "unified_trail_base_keep": float,
    "unified_trail_slope": float,
    "unified_trail_max_keep": float,
    "unified_hard_target_r": float,
    "unified_hard_target_cap_inr_per_lot": float,
    "unified_hard_target_min_r": float,
    "opt_stop_confirm_ticks": int,
}


def _read_params_payload(rdir: Optional[Path] = None) -> Dict[str, Any]:
    exp_state = load_experiments(rdir) if rdir is not None else {"active": {}, "history": []}
    return {
        "strategy_version": cfg.STRATEGY_VERSION,
        "checkpoint": cfg.STRATEGY_CHECKPOINT,
        "code_freeze_until": getattr(cfg, "CODE_FREEZE_UNTIL", ""),
        "scalars": {k: getattr(cfg, k) for k in _EDITABLE_SCALARS},
        "profiles": {
            pk: {f: getattr(p, f) for f in _EDITABLE_PROFILE_KEYS}
            for pk, p in cfg.PROFILES.items()
        },
        "filter_action": dict(cfg.FILTER_ACTION),
        "filter_action_by_profile": {
            pk: dict(cfg.FILTER_ACTION_BY_PROFILE.get(pk) or {})
            for pk in ("CRUDEOIL", "NATGASMINI", "NSE_STOCK")
        },
        "experiments": exp_state,
        "symbol_hard_target_pts": dict(cfg.SYMBOL_HARD_TARGET_PTS),
    }


def _render_updated_params_source(orig_src: str, updates: Dict[str, Any]) -> str:
    """Safely updates scalar assignments, FILTER_ACTION, FILTER_ACTION_BY_PROFILE, SYMBOL_HARD_TARGET_PTS, and PROFILE_SPECS fields."""
    src = orig_src

    # 1. Scalars
    for name, val in (updates.get("scalars") or {}).items():
        if name not in _EDITABLE_SCALARS:
            continue
        caster = _EDITABLE_SCALARS[name]
        if caster is bool:
            if isinstance(val, str):
                casted = val.strip().lower() in ("true", "1", "yes", "on")
            else:
                casted = bool(val)
        else:
            casted = caster(val)
            if isinstance(casted, float) and not math.isfinite(casted):
                raise ValueError(f"Non-finite float value for {name}: {val}")
        lit = "True" if (caster is bool and casted) else ("False" if caster is bool else repr(casted))
        pattern = re.compile(rf"^({re.escape(name)}\s*(?::[^=]+)?=\s*)([^\n#]+)", re.MULTILINE)
        src, n = pattern.subn(rf"\g<1>{lit}", src, count=1)
        if n == 0:
            raise ValueError(f"Parameter {name} not found in trading_params.py")

    # 2. FILTER_ACTION entries (scoped strictly inside FILTER_ACTION block)
    if updates.get("filter_action"):
        fa_pat = re.compile(r"(FILTER_ACTION\s*(?::[^=]+)?=\s*\{)(.*?)(\n\})", re.DOTALL)
        m_fa = fa_pat.search(src)
        if m_fa:
            fa_body = m_fa.group(2)
            for fname, mode in (updates.get("filter_action") or {}).items():
                mode_u = str(mode).upper().strip()
                if mode_u not in ("LIVE", "SHADOW", "OFF"):
                    raise ValueError(f"Invalid filter mode for {fname}: {mode_u}")
                pattern = re.compile(rf'("{re.escape(fname)}"\s*:\s*")([A-Z]+)(")')
                fa_body, _ = pattern.subn(rf"\g<1>{mode_u}\g<3>", fa_body, count=1)
            src = src[: m_fa.start(2)] + fa_body + src[m_fa.end(2) :]

    # 2b. FILTER_ACTION_BY_PROFILE entries (per-lane overrides)
    if "filter_action_by_profile" in updates and isinstance(updates.get("filter_action_by_profile"), dict):
        fap_pat = re.compile(r"(FILTER_ACTION_BY_PROFILE\s*(?::[^=]+)?=\s*\{)(.*?)(\n\})", re.DOTALL)
        m_fap = fap_pat.search(src)
        if m_fap:
            raw_map = updates.get("filter_action_by_profile") or {}
            lines_out = []
            for pk in ("CRUDEOIL", "NATGASMINI", "NSE_STOCK"):
                p_ov = raw_map.get(pk)
                if not isinstance(p_ov, dict):
                    p_ov = dict(cfg.FILTER_ACTION_BY_PROFILE.get(pk) or {})
                clean_ov: Dict[str, str] = {}
                for fn, mode in p_ov.items():
                    if fn not in cfg.FILTER_ACTION:
                        continue
                    mode_u = str(mode or "").upper().strip()
                    if not mode_u or mode_u == "INHERIT":
                        continue
                    if mode_u not in ("LIVE", "SHADOW", "OFF"):
                        raise ValueError(f"Invalid per-lane filter mode for {pk}.{fn}: {mode_u}")
                    clean_ov[fn] = mode_u
                inner = ", ".join(f'"{k}": "{v}"' for k, v in clean_ov.items())
                lines_out.append(f'    "{pk}": {{{inner}}},')
            new_fap_body = "\n" + "\n".join(lines_out)
            src = src[: m_fap.start(2)] + new_fap_body + src[m_fap.end(2) :]

    # 3. SYMBOL_HARD_TARGET_PTS entries (scoped strictly inside SYMBOL_HARD_TARGET_PTS block)
    if updates.get("symbol_hard_target_pts"):
        sht_pat = re.compile(r"(SYMBOL_HARD_TARGET_PTS\s*(?::[^=]+)?=\s*\{)(.*?)(\n\})", re.DOTALL)
        m_sht = sht_pat.search(src)
        if m_sht:
            sht_body = m_sht.group(2)
            for sym, pts in (updates.get("symbol_hard_target_pts") or {}).items():
                pts_raw = float(pts)
                if not math.isfinite(pts_raw) or pts_raw < 0:
                    raise ValueError(f"Invalid hard target for {sym}: {pts}")
                pts_f = round(pts_raw, 2)
                pattern = re.compile(rf'("{re.escape(sym)}"\s*:\s*)([0-9]+(?:\.[0-9]+)?)')
                sht_body, _ = pattern.subn(rf"\g<1>{pts_f}", sht_body, count=1)
            src = src[: m_sht.start(2)] + sht_body + src[m_sht.end(2) :]

    # 4. PROFILE_CONFIGS per-profile fields (scoped strictly inside PROFILE_CONFIGS block)
    if updates.get("profiles"):
        pc_pat = re.compile(r"(PROFILE_CONFIGS\s*(?::[^=]+)?=\s*\{)(.*?)(\n\})", re.DOTALL)
        m_pc = pc_pat.search(src)
        if m_pc:
            pc_body = m_pc.group(2)
            for pk, fields in (updates.get("profiles") or {}).items():
                if pk not in ("CRUDEOIL", "NATGASMINI", "NSE_STOCK") or not isinstance(fields, dict):
                    continue
                block_pat = re.compile(rf'("{re.escape(pk)}"\s*:\s*\{{)(.*?)(\n\s*\}},)', re.DOTALL)
                m_blk = block_pat.search(pc_body)
                if not m_blk:
                    continue
                blk_body = m_blk.group(2)
                for field_name, fval in fields.items():
                    if field_name not in _EDITABLE_PROFILE_KEYS:
                        continue
                    caster = _EDITABLE_PROFILE_KEYS[field_name]
                    casted = caster(fval)
                    if isinstance(casted, float) and not math.isfinite(casted):
                        raise ValueError(f"Non-finite float value for {pk}.{field_name}: {fval}")
                    fpat = re.compile(rf'("{re.escape(field_name)}"\s*:\s*)([0-9eE._+-]+)')
                    blk_body, _ = fpat.subn(rf"\g<1>{repr(casted)}", blk_body, count=1)
                pc_body = pc_body[: m_blk.start(2)] + blk_body + pc_body[m_blk.end(2) :]
            src = src[: m_pc.start(2)] + pc_body + src[m_pc.end(2) :]

    # Verify valid Python syntax before returning
    ast.parse(src)
    return src


def _validate_params_source(src: str) -> None:
    """Statically parses and validates candidate trading_params.py via AST before writing to disk."""
    tree = ast.parse(src)
    found_dicts = set()
    for node in tree.body:
        target_name = None
        value_node = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            target_name = node.targets[0].id
            value_node = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            target_name = node.target.id
            value_node = node.value
        if target_name is not None and value_node is not None:
            for sub in ast.walk(value_node):
                if isinstance(sub, ast.Name) and sub.id.lower() in ("nan", "inf"):
                    raise ValueError(f"Non-finite identifier {sub.id!r} in {target_name}")
            if target_name in ("PROFILE_CONFIGS", "FILTER_ACTION", "SYMBOL_HARD_TARGET_PTS"):
                if not isinstance(value_node, ast.Dict):
                    raise ValueError(f"Candidate trading_params.py {target_name} must be a dict literal")
                found_dicts.add(target_name)
    for req_dict in ("PROFILE_CONFIGS", "FILTER_ACTION", "SYMBOL_HARD_TARGET_PTS"):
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
        updated_at = datetime.fromtimestamp(st_stat.st_mtime, tz=IST).strftime("%H:%M IST")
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
    "OFI_EARLY_IGNITION": "Order-Flow Ignition",
    "OFI_IGNITION": "Order-Flow Ignition",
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
        return {
            "trades": 0,
            "wins": 0,
            "losses": 0,
            "win_rate_pct": 0.0,
            "gross_pnl_inr": 0.0,
            "charges_inr": 0.0,
            "net_pnl_inr": 0.0,
            "fee_drag_pct": 0.0,
            "fee_per_trade_inr": 0.0,
            "sum_net_r": 0.0,
            "expectancy_r": 0.0,
            "profit_factor": 0.0,
            "avg_1r_inr": 0.0,
            "breakeven_slip_r": 0.0,
            "breakeven_slip_inr": 0.0,
            "breakeven_slip_pct_of_1r": 0.0,
            "slip_005_net_inr": 0.0,
            "slip_010_net_inr": 0.0,
            "top4_net_inr": 0.0,
            "rest_net_inr": 0.0,
            "rest_count": 0,
            "peak_pnl_inr": 0.0,
            "peak_pnl_r": 0.0,
            "max_dd_inr": 0.0,
            "max_dd_r": 0.0,
            "max_dd_pct_of_cap": 0.0,
            "peak_giveback_inr": 0.0,
            "peak_giveback_pct": 0.0,
            "return_to_dd": 0.0,
            "downside_dev_inr": 0.0,
            "downside_dev_r": 0.0,
            "worst_trade_inr": 0.0,
            "worst_trade_r": 0.0,
            "worst_trade_pct_of_loss": 0.0,
            "worst_trade_sym": "",
            "avg_mfe_r": 0.0,
            "avg_mae_r": 0.0,
            "edge_ratio": 0.0,
        }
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
    chrono = sorted(rows, key=lambda x: str(x.get("exit_ts") or x.get("entry_ts") or ""))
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
        if cum_inr > peak_inr:
            peak_inr = cum_inr
        if cum_r > peak_r:
            peak_r = cum_r
        dd_inr = peak_inr - cum_inr
        dd_r = peak_r - cum_r
        if dd_inr > max_dd_inr:
            max_dd_inr = dd_inr
        if dd_r > max_dd_r:
            max_dd_r = dd_r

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
    pf = (gross_wins / gross_losses) if gross_losses > 0 else (99.0 if gross_wins > 0 else 0.0)
    fee_drag = compute_fee_drag_pct(charges, win_gross_pnl)
    dd_pcts = compute_max_dd_pcts(max_dd_inr)
    max_dd_pct_cap = dd_pcts["max_dd_pct_of_cap"]
    max_dd_pct_eq = dd_pcts["max_dd_pct_of_equity"]
    peak_giveback_inr = max(0.0, peak_inr - net) if peak_inr > 0 else 0.0
    peak_giveback_pct = (peak_giveback_inr / peak_inr * 100.0) if peak_inr > 0 else 0.0
    ret_to_dd = (net / max_dd_inr) if max_dd_inr > 0 else (99.0 if net > 0 else 0.0)
    downside_dev_inr = math.sqrt(sum(neg_inr_sq) / n) if neg_inr_sq else 0.0
    downside_dev_r = math.sqrt(sum(neg_r_sq) / n) if neg_r_sq else 0.0
    worst_pct_loss = (abs(worst_inr) / gross_losses * 100.0) if (gross_losses > 0 and worst_inr < 0) else 0.0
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
    """Summarizes session daemon_alerts.jsonl and resolves CLEAN vs FIXED vs FIXED_RESTART vs ACTIVE."""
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
    # 1) All errors occurred before the current process boot_ts (restarted cleanly with 0 post-boot errors)
    restarted_clean = bool(boot_ts is not None and last_err_epoch is not None and boot_ts > last_err_epoch)
    # 2) Known AttributeError (core.clock.is_eia_flatten_time) is now present on core.clock
    known_clock_fixed = ("is_eia_flatten_time" in top_msg and hasattr(clock, "is_eia_flatten_time"))
    # 3) The Quant Brief markdown explicitly marks the ops issue as FIXED / Patched / Resolved
    md_marks_fixed = bool(
        re.search(r"\b(FIXED|PATCHED|RESOLVED)\b", md_text, flags=re.IGNORECASE)
        and re.search(r"(watchdog|is_eia_flatten_time|daemon_alerts|ops|system health)", md_text, flags=re.IGNORECASE)
    )
    is_fixed = restarted_clean or known_clock_fixed or md_marks_fixed

    first_hhmm = str(day_errors[0].get("ts") or "")[11:16]
    last_hhmm = last_err_ts_str[11:16]
    win_txt = f"{first_hhmm}–{last_hhmm} IST" if (first_hhmm and last_hhmm) else target_date

    if is_fixed and code_changed:
        return {
            "status": "FIXED_RESTART",
            "badge": "Ops: Fixed · Restart Pending",
            "tone": "amber",
            "error_count": err_count,
            "warn_count": warn_count,
            "last_error_ts": last_err_ts_str,
            "summary": f"{err_count:,} {top_title} logs ({win_txt}) patched in code — restart daemon to activate.",
        }
    if is_fixed:
        return {
            "status": "FIXED",
            "badge": "Ops: Fixed",
            "tone": "green",
            "error_count": err_count,
            "warn_count": warn_count,
            "last_error_ts": last_err_ts_str,
            "summary": f"{err_count:,} {top_title} logs ({win_txt}) fixed; 0 active errors.",
        }
    return {
        "status": "ACTIVE",
        "badge": f"Ops: {err_count:,} Active Errors",
        "tone": "red",
        "error_count": err_count,
        "warn_count": warn_count,
        "last_error_ts": last_err_ts_str,
        "summary": f"{err_count:,} unresolved {top_title} logs ({win_txt}): {top_msg[:90]}",
    }


def _build_quant_brief_insights(
    rdir: Path,
    target_date: str,
    md_text: str = "",
    boot_ts: Optional[float] = None,
    code_changed: bool = False,
) -> Dict[str, Any]:
    """Read-only executive scorecard, slippage stress test, ops health, and P&L waterfall for a Quant Brief date."""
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

    # Top Leak & Top Engine (Setup x Lane) on session_trades + rolling cumulative stats
    combo_sess: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for t in session_trades:
        key = (str(t.get("setup_reason") or "UNKNOWN"), str(t.get("lane") or "UNKNOWN"))
        combo_sess.setdefault(key, []).append(t)

    top_leak: Optional[Dict[str, Any]] = None
    worst_key: Optional[Tuple[str, str]] = None
    worst_net = 0.0
    top_engine: Optional[Dict[str, Any]] = None
    best_key: Optional[Tuple[str, str]] = None
    best_net = 0.0
    for key, rows in combo_sess.items():
        c_net = sum(float(x.get("net_pnl_inr", 0.0) or 0.0) for x in rows)
        if c_net < worst_net:
            worst_net = c_net
            worst_key = key
        if c_net > best_net:
            best_net = c_net
            best_key = key

    if worst_key is not None:
        setup_k, lane_k = worst_key
        s_rows = combo_sess[worst_key]
        r_rows = [
            t for t in rolling_trades
            if str(t.get("setup_reason") or "UNKNOWN") == setup_k and str(t.get("lane") or "UNKNOWN") == lane_k
        ]
        s_wins = sum(1 for x in s_rows if float(x.get("net_pnl_inr", 0.0) or 0.0) > 0)
        r_wins = sum(1 for x in r_rows if float(x.get("net_pnl_inr", 0.0) or 0.0) > 0)
        r_net = sum(float(x.get("net_pnl_inr", 0.0) or 0.0) for x in r_rows)
        r_exp = sum(float(x.get("net_r", 0.0) or 0.0) for x in r_rows) / max(1, len(r_rows))
        top_leak = {
            "setup_reason": setup_k,
            "lane": lane_k,
            "session_trades": len(s_rows),
            "session_wins": s_wins,
            "session_net_inr": round(worst_net, 2),
            "session_exp_r": round(sum(float(x.get("net_r", 0.0) or 0.0) for x in s_rows) / max(1, len(s_rows)), 2),
            "rolling_trades": len(r_rows),
            "rolling_wins": r_wins,
            "rolling_win_rate_pct": round((r_wins / max(1, len(r_rows))) * 100.0, 1),
            "rolling_net_inr": round(r_net, 2),
            "rolling_exp_r": round(r_exp, 2),
        }

    if best_key is not None:
        setup_b, lane_b = best_key
        b_rows = combo_sess[best_key]
        rb_rows = [
            t for t in rolling_trades
            if str(t.get("setup_reason") or "UNKNOWN") == setup_b and str(t.get("lane") or "UNKNOWN") == lane_b
        ]
        b_wins = sum(1 for x in b_rows if float(x.get("net_pnl_inr", 0.0) or 0.0) > 0)
        rb_wins = sum(1 for x in rb_rows if float(x.get("net_pnl_inr", 0.0) or 0.0) > 0)
        rb_net = sum(float(x.get("net_pnl_inr", 0.0) or 0.0) for x in rb_rows)
        top_engine = {
            "setup_reason": setup_b,
            "lane": lane_b,
            "session_trades": len(b_rows),
            "session_wins": b_wins,
            "session_net_inr": round(best_net, 2),
            "session_exp_r": round(sum(float(x.get("net_r", 0.0) or 0.0) for x in b_rows) / max(1, len(b_rows)), 2),
            "rolling_trades": len(rb_rows),
            "rolling_wins": rb_wins,
            "rolling_net_inr": round(rb_net, 2),
        }

    # Exit friction: Green Shield giveback + Stall Time
    gs_rows = [t for t in session_trades if str(t.get("exit_reason") or "") == "EXIT_GREEN_SHIELD"]
    gs_giveback = 0.0
    for t in gs_rows:
        mfe_r = float(t.get("mfe_r", 0.0) or 0.0)
        one_r = float(t.get("initial_opt_risk_pts", 0.0) or 0.0) * int(t.get("lots", 0) or 0) * int(t.get("lot_size", 0) or 0)
        if mfe_r > 0 and one_r > 0:
            gs_giveback += max(0.0, mfe_r * one_r - float(t.get("gross_pnl_inr", 0.0) or 0.0))
    st_rows = [t for t in session_trades if str(t.get("exit_reason") or "") == "EXIT_STALL_TIME"]
    exit_friction = {
        "green_shield": {
            "trades": len(gs_rows),
            "net_pnl_inr": round(sum(float(x.get("net_pnl_inr", 0.0) or 0.0) for x in gs_rows), 2),
            "charges_inr": round(sum(float(x.get("charges_inr", 0.0) or 0.0) for x in gs_rows), 2),
            "giveback_inr": round(gs_giveback, 2),
            "avg_mfe_r": round(sum(float(x.get("mfe_r", 0.0) or 0.0) for x in gs_rows) / max(1, len(gs_rows)), 2) if gs_rows else 0.0,
        },
        "stall_time": {
            "trades": len(st_rows),
            "wins": sum(1 for x in st_rows if float(x.get("net_pnl_inr", 0.0) or 0.0) > 0),
            "net_pnl_inr": round(sum(float(x.get("net_pnl_inr", 0.0) or 0.0) for x in st_rows), 2),
            "avg_bars": round(sum(int(x.get("bars_held", 0) or 0) for x in st_rows) / max(1, len(st_rows)), 1) if st_rows else 0.0,
        },
    }

    # Per-lane MFE Capture on session_trades
    lane_capture: List[Dict[str, Any]] = []
    for lk in ("MCX_CRUDE", "MCX_NATGAS", "NSE_STOCKS"):
        l_rows = [t for t in session_trades if str(t.get("lane") or "") == lk]
        ln = len(l_rows)
        if ln == 0:
            continue
        avg_mfe = sum(float(x.get("mfe_r", 0.0) or 0.0) for x in l_rows) / ln
        avg_net_r = sum(float(x.get("net_r", 0.0) or 0.0) for x in l_rows) / ln
        cap_pct = (avg_net_r / avg_mfe * 100.0) if avg_mfe > 0.05 else 0.0
        lane_capture.append({
            "lane": lk,
            "trades": ln,
            "wins": sum(1 for x in l_rows if float(x.get("net_pnl_inr", 0.0) or 0.0) > 0),
            "net_pnl_inr": round(sum(float(x.get("net_pnl_inr", 0.0) or 0.0) for x in l_rows), 2),
            "avg_mfe_r": round(avg_mfe, 2),
            "avg_net_r": round(avg_net_r, 2),
            "capture_pct": round(cap_pct, 1),
        })

    # Regime divergence: V5_NO_TRAIL_EOD vs V0_BASELINE split NSE vs MCX (session + cumulative)
    invalid_rsn = {"MARK_AT_BASE_EXIT", "NO_TICK_TRAIL", "TRACKING_POST_EXIT", None}
    v5_nse_sess, v5_mcx_sess = [0, 0.0], [0, 0.0]
    v5_nse_cum, v5_mcx_cum = [0, 0.0], [0, 0.0]
    for rec in _read_jsonl_all(rdir / "shadow_trades.jsonl"):
        dt = str(rec.get("exit_time") or rec.get("entry_time") or "")[:10]
        if len(dt) != 10 or dt > target_date:
            continue
        vs = rec.get("variants") or {}
        v0 = vs.get("V0_BASELINE") or {}
        v5 = vs.get("V5_NO_TRAIL_EOD") or {}
        if v0.get("exit_reason") in invalid_rsn or v5.get("exit_reason") in invalid_rsn:
            continue
        delta = float(v5.get("net_pnl_inr", 0.0) or 0.0) - float(v0.get("net_pnl_inr", 0.0) or 0.0)
        is_nse = str(rec.get("lane") or "") == "NSE_STOCKS"
        if is_nse:
            v5_nse_cum[0] += 1
            v5_nse_cum[1] += delta
            if dt == target_date:
                v5_nse_sess[0] += 1
                v5_nse_sess[1] += delta
        else:
            v5_mcx_cum[0] += 1
            v5_mcx_cum[1] += delta
            if dt == target_date:
                v5_mcx_sess[0] += 1
                v5_mcx_sess[1] += delta

    # Top MVP saved ghost filter on session date
    ghost_by_tag: Dict[str, List[float]] = {}
    for g in _read_jsonl_all(rdir / "shadow_ghosts.jsonl"):
        dt = str(g.get("exit_ts") or g.get("entry_ts") or "")[:10]
        if dt != target_date:
            continue
        tag = str(g.get("tag") or "UNKNOWN")
        ghost_by_tag.setdefault(tag, []).append(float(g.get("net_pnl_inr", 0.0) or 0.0))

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

    # P&L Attribution Waterfall (Session — human labels + ₹ (%) context)
    waterfall: List[Dict[str, Any]] = []
    if sess_stats["trades"] > 0:
        waterfall.append({
            "label": "Session Gross P&L",
            "detail": f"{sess_stats['trades']} trades · {sess_stats['wins']}W / {sess_stats['losses']}L ({sess_stats['win_rate_pct']:.1f}% WR)",
            "delta_inr": sess_stats["gross_pnl_inr"],
            "running_inr": sess_stats["gross_pnl_inr"],
            "kind": "base",
        })
        waterfall.append({
            "label": "Statutory Charges & STT",
            "detail": f"{_fmt_inr_py(sess_stats['charges_inr'])} ({sess_stats['fee_drag_pct']:.1f}% of gross) · avg {_fmt_inr_py(sess_stats['fee_per_trade_inr'])}/trade",
            "delta_inr": round(-sess_stats["charges_inr"], 2),
            "running_inr": sess_stats["net_pnl_inr"],
            "kind": "cost",
        })
        waterfall.append({
            "label": "Reported Session Net",
            "detail": f"Exp {sess_stats['expectancy_r']:+.2f}R ({_fmt_inr_py(sess_stats['breakeven_slip_inr'], True)}/t) · PF {sess_stats['profit_factor']:.2f}",
            "delta_inr": None,
            "running_inr": sess_stats["net_pnl_inr"],
            "kind": "subtotal",
        })

        running = sess_stats["net_pnl_inr"]
        excluded_ids = set()
        if top_leak is not None:
            lk_setup = top_leak["setup_reason"]
            lk_lane = top_leak["lane"]
            for t in session_trades:
                if str(t.get("setup_reason") or "UNKNOWN") == lk_setup and str(t.get("lane") or "UNKNOWN") == lk_lane:
                    excluded_ids.add(str(t.get("trade_id") or id(t)))
            add_back = round(-top_leak["session_net_inr"], 2)
            running = round(running + add_back, 2)
            waterfall.append({
                "label": f"Excl. Top Leak ({_human_setup_py(lk_setup)} · {_human_lane_py(lk_lane)})",
                "detail": f"{top_leak['session_trades']} trades removed ({top_leak['session_wins']}W)",
                "delta_inr": add_back,
                "running_inr": running,
                "kind": "whatif",
            })

        cold_rows: List[Dict[str, Any]] = []
        for t in session_trades:
            tid = str(t.get("trade_id") or id(t))
            if tid in excluded_ids:
                continue
            ets = str(t.get("entry_ts") or "")
            if len(ets) >= 13:
                try:
                    hr = int(ets[11:13])
                except ValueError:
                    continue
                if hr in (13, 14, 21, 22, 23):
                    cold_rows.append(t)
        cold_net = round(sum(float(x.get("net_pnl_inr", 0.0) or 0.0) for x in cold_rows), 2)
        if cold_rows and cold_net < 0:
            for t in cold_rows:
                excluded_ids.add(str(t.get("trade_id") or id(t)))
            add_back = round(-cold_net, 2)
            running = round(running + add_back, 2)
            waterfall.append({
                "label": "Excl. Cold Windows (13–15h, 21–23:30h)",
                "detail": f"{len(cold_rows)} additional trades removed",
                "delta_inr": add_back,
                "running_inr": running,
                "kind": "whatif",
            })

        if excluded_ids:
            core_rows = [t for t in session_trades if str(t.get("trade_id") or id(t)) not in excluded_ids]
            c_n = len(core_rows)
            c_w = sum(1 for x in core_rows if float(x.get("net_pnl_inr", 0.0) or 0.0) > 0)
            c_wr = round((c_w / max(1, c_n)) * 100.0, 1) if c_n else 0.0
            waterfall.append({
                "label": "Implied Core Edge Net",
                "detail": f"{c_n} core trades · {c_w}W / {c_n - c_w}L ({c_wr:.1f}% WR)",
                "delta_inr": None,
                "running_inr": running,
                "kind": "core",
            })

    # Ops Health & Freeze Context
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

    # Tier-1 "One Big Thing" & Tomorrow's Desk Posture (real ₹ + (%) everywhere)
    one_big_thing = ""
    posture_items: List[Dict[str, str]] = []
    if sess_stats["trades"] > 0:
        if top_leak is not None:
            core_excl_leak = round(sess_stats["net_pnl_inr"] - top_leak["session_net_inr"], 2)
            one_big_thing = (
                f"Session closed {_fmt_inr_py(sess_stats['net_pnl_inr'], True)} ({sess_stats['win_rate_pct']:.1f}% WR, "
                f"PF {sess_stats['profit_factor']:.2f}) after {_fmt_inr_py(sess_stats['charges_inr'])} ({sess_stats['fee_drag_pct']:.1f}% of gross) in fees — "
                f"core setups delivered {_fmt_inr_py(core_excl_leak, True)}, while {_human_setup_py(top_leak['setup_reason'])} · {_human_lane_py(top_leak['lane'])} "
                f"bled {_fmt_inr_py(top_leak['session_net_inr'], True)} ({top_leak['rolling_trades']}t cum {_fmt_inr_py(top_leak['rolling_net_inr'], True)})."
            )
        else:
            one_big_thing = (
                f"Session closed {_fmt_inr_py(sess_stats['net_pnl_inr'], True)} ({sess_stats['win_rate_pct']:.1f}% WR, "
                f"PF {sess_stats['profit_factor']:.2f}) after {_fmt_inr_py(sess_stats['charges_inr'])} ({sess_stats['fee_drag_pct']:.1f}% of gross) in fees, "
                f"with Max DD {_fmt_inr_py(sess_stats['max_dd_inr'])} ({sess_stats['max_dd_pct_of_cap']:.1f}% cap)."
            )

        if freeze_active:
            posture_items.append({
                "tag": "FREEZE",
                "tone": "amber",
                "text": f"Hold parameters frozen through {freeze_until} (Day {len(rolling_dates)} · {roll_stats['trades']} cumulative trades logged).",
            })
        if top_leak is not None:
            posture_items.append({
                "tag": "WATCH",
                "tone": "red",
                "text": (
                    f"{_human_setup_py(top_leak['setup_reason'])} ({_human_lane_py(top_leak['lane'])}) is the #1 calibration target: "
                    f"{_fmt_inr_py(top_leak['rolling_net_inr'], True)} ({top_leak['rolling_win_rate_pct']:.0f}% WR over {top_leak['rolling_trades']}t)."
                ),
            })
        posture_items.append({
            "tag": "OPS" if ops_health["status"] == "ACTIVE" else "FIXED" if ops_health["status"].startswith("FIXED") else "CLEAN",
            "tone": ops_health["tone"],
            "text": ops_health["summary"],
        })

    return {
        "session": sess_stats,
        "rolling": roll_stats,
        "top_leak": top_leak,
        "top_engine": top_engine,
        "exit_friction": exit_friction,
        "lane_capture": lane_capture,
        "regime_divergence": {
            "session": {
                "nse_n": v5_nse_sess[0],
                "nse_v5_delta_inr": round(v5_nse_sess[1], 2),
                "mcx_n": v5_mcx_sess[0],
                "mcx_v5_delta_inr": round(v5_mcx_sess[1], 2),
            },
            "rolling": {
                "nse_n": v5_nse_cum[0],
                "nse_v5_delta_inr": round(v5_nse_cum[1], 2),
                "mcx_n": v5_mcx_cum[0],
                "mcx_v5_delta_inr": round(v5_mcx_cum[1], 2),
            },
        },
        "top_ghost_mvp": top_ghost_mvp,
        "waterfall": waterfall,
        "ops_health": ops_health,
        "freeze_context": freeze_context,
        "one_big_thing": one_big_thing,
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
            return ({"ok": False, "error": "Invalid date format (expected YYYY-MM-DD)"}, 400)
        target_date = raw_date
    else:
        target_date = dates[0] if dates else ""
    if not target_date:
        return ({"ok": False, "available": False, "error": "No quant brief available"}, 404)
    fp = _quant_briefs_dir(rdir) / f"{target_date}.md"
    if not fp.is_file():
        return ({"ok": False, "available": False, "error": f"Quant brief not found for {target_date}"}, 404)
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
            "updated_at": datetime.fromtimestamp(st_stat.st_mtime, tz=IST).strftime("%Y-%m-%d %H:%M IST"),
            "available_dates": dates[:30],
            "markdown": md_text,
            "insights": _build_quant_brief_insights(
                rdir, target_date, md_text=md_text, boot_ts=boot_ts, code_changed=code_changed
            ),
        },
        200,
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
    rdir = reports_dir or cfg.REPORTS_DIR
    boot_mtimes = _snapshot_code_mtimes(ROOT_DIR)
    boot_ts = round(time.time(), 3)
    csrf_token = secrets.token_urlsafe(32)
    app = Flask(
        __name__,
        template_folder=str(DASH_DIR / "templates"),
        static_folder=str(DASH_DIR / "static"),
    )

    @app.after_request
    def _set_security_headers(resp: Response) -> Response:
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; object-src 'none'",
        )
        return resp

    # Shared 1.5s cached state builder with single-flight build lock & SSE client cap
    _cache_lock = threading.Lock()
    _build_lock = threading.Lock()
    _sse_lock = threading.Lock()
    _sse_clients = 0
    _MAX_SSE_CLIENTS = 16
    _config_lock = state_lock or cfg.PARAMS_LOCK
    _state_cache: Dict[str, Any] = {"ts": 0.0, "data": None}
    _gov_cache: Dict[str, Any] = {"sync_key": "", "alerts": [], "active_experiments": {}}

    def _build_profiles_summary() -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        for pk, p in cfg.PROFILES.items():
            rows.append({
                "profile_key": pk,
                "lane": p.lane,
                "setup_mode": p.setup_mode,
                "timeframe_min": p.signal_timeframe_min,
                "entry_window": f"{p.entry_start_hhmm:04d}-{p.entry_end_hhmm:04d}",
                "eod_flatten": f"{p.eod_flatten_hhmm_summer:04d}/{p.eod_flatten_hhmm_winter:04d}",
                "max_lots_cap": p.max_lots_cap,
                "max_concurrent": p.max_concurrent,
                "max_daily_trades": p.max_daily_trades,
                "max_trade_risk_rs": round(p.max_trade_risk_rs, 0),
                "max_daily_loss_rs": round(p.max_daily_loss_rs, 0),
                "min_vol_ratio": p.min_vol_ratio,
                "adx_min": p.adx_min,
                "sl_atr_mult": p.sl_atr_mult,
                "min_opt_risk_pct": p.min_opt_risk_pct,
                "exit_mode": "UNIFIED" if p.use_unified_exit else "CLASSIC_3RUNG",
                "stage1_r": p.unified_stage1_trigger_r if p.use_unified_exit else p.rung1_arm_r,
                "stage2_r": p.unified_stage2_start_r if p.use_unified_exit else p.rung2_arm_r,
                "trail_base_keep": p.unified_trail_base_keep if p.use_unified_exit else 0.0,
                "trail_max_keep": p.unified_trail_max_keep if p.use_unified_exit else 0.0,
                "hard_target_r": p.unified_hard_target_r if p.use_unified_exit else p.rung3_target_r,
                "hard_target_cap_inr_per_lot": p.unified_hard_target_cap_inr_per_lot if p.use_unified_exit else 0.0,
                "open_sl_confirm_ticks": p.opt_stop_confirm_ticks,
                "profit_lock_confirm_ticks": cfg.PROFIT_LOCK_CONFIRM_TICKS,
            })
        return rows

    _state_revision = [0]
    _preview_hashes: Dict[str, float] = {}

    def _build_instrument_cards(radar_rows: List[Dict[str, Any]], open_pos: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        radar_by_sym = {str(r.get("symbol", "")).upper(): r for r in (radar_rows or [])}
        open_by_sym = {str(p.get("symbol", "")).upper(): p for p in (open_pos or [])}
        roster = [
            ("CRUDEOIL", "Crude Oil", "MCX_CRUDE"),
            ("NATGASMINI", "NatGas Mini", "MCX_NATGAS"),
        ] + [(s, s, "NSE_STOCKS") for s in cfg.STOCK_UNIVERSE]
        cards = []
        for sym, label, lane_val in roster:
            r = radar_by_sym.get(sym.upper(), {})
            op = open_by_sym.get(sym.upper())
            cards.append({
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
            })
        return cards

    def _build_full_state(force: bool = False) -> Dict[str, Any]:
        now_m = time.monotonic()
        with _cache_lock:
            if (not force) and _state_cache["data"] is not None and (now_m - _state_cache["ts"] < 1.5):
                return _state_cache["data"]
        with _build_lock:
            now_m = time.monotonic()
            with _cache_lock:
                if (not force) and _state_cache["data"] is not None and (now_m - _state_cache["ts"] < 1.5):
                    return _state_cache["data"]
            st = dict(state_provider())
            if "open_positions" not in st or st["open_positions"] is None:
                st["open_positions"] = _load_open_positions_from_file(rdir)
            if "open_shadows" not in st or st["open_shadows"] is None:
                st["open_shadows"] = _load_open_shadows_from_file(rdir)
                st["open_shadows_count"] = len(st["open_shadows"])
            else:
                st.setdefault("open_shadows_count", len(st["open_shadows"]))
            if not st.get("lane_status"):
                st["lane_status"] = _build_lane_status_from_trades(rdir, open_positions=st.get("open_positions", []))
            if "lane_pnl" not in st or not isinstance(st["lane_pnl"], dict):
                st["lane_pnl"] = {
                    k: float(v.get("day_pnl_inr", 0.0))
                    for k, v in st["lane_status"].items()
                    if isinstance(v, dict)
                }
            st.setdefault("tickers", [])
            st.setdefault("radar", [])
            st.setdefault("filter_action", dict(cfg.FILTER_ACTION))
            st.setdefault("filter_action_by_profile", dict(cfg.FILTER_ACTION_BY_PROFILE))
            st.setdefault("shadow_strategies_by_profile", {k: list(v) for k, v in cfg.SHADOW_STRATEGIES_BY_PROFILE.items()})
            st["capital"] = _compute_capital_summary(rdir, st.get("open_positions", []))
            st.setdefault("market_closed", st["capital"]["market_closed"])
            st.setdefault("token_expiry_iso", clock.next_token_expiry_ist().isoformat())
            st.setdefault("token_expiry_sec", int(clock.seconds_until_token_expiry()))
            st["profiles_summary"] = _build_profiles_summary()
            st["symbol_hard_target_pts"] = dict(cfg.SYMBOL_HARD_TARGET_PTS)
            st["recent_alerts"] = _read_deduped_alerts_tail(rdir / "daemon_alerts.jsonl", 25)
            sync_parts = []
            for fn in ("trades.jsonl", "shadow_trades.jsonl", "shadow_entries.jsonl", "shadow_ghosts.jsonl", "checkpoints.jsonl"):
                fp = rdir / fn
                try:
                    s = fp.stat()
                    sync_parts.append(f"{s.st_size}:{s.st_mtime_ns}")
                except OSError:
                    sync_parts.append("0:0")
            try:
                ps = (ROOT_DIR / "trading_params.py").stat()
                p_part = f"{ps.st_size}:{ps.st_mtime_ns}"
            except OSError:
                p_part = "0:0"
            try:
                es = (rdir / "filter_experiments.json").stat()
                p_part = f"{p_part},{es.st_size}:{es.st_mtime_ns}"
            except OSError:
                pass
            sync_parts.append(p_part)
            sync_key = "|".join(sync_parts)
            st["advisor_sync_key"] = sync_key
            # Cache filter governance alerts & active experiments by sync_key so SSE stays fast
            with _cache_lock:
                need_gov = _gov_cache.get("sync_key") != sync_key
            if need_gov:
                try:
                    _fg = evaluate_filter_governance(
                        rdir,
                        _read_jsonl_all(rdir / "trades.jsonl"),
                        _read_jsonl_all(rdir / "shadow_ghosts.jsonl"),
                    )
                    with _cache_lock:
                        _gov_cache["sync_key"] = sync_key
                        _gov_cache["alerts"] = _fg.get("alerts") or []
                        _gov_cache["active_experiments"] = (_fg.get("experiments") or {}).get("active") or {}
                except Exception:
                    with _cache_lock:
                        _gov_cache["sync_key"] = sync_key
                        _gov_cache["alerts"] = []
                        _gov_cache["active_experiments"] = {}
            with _cache_lock:
                st["filter_alerts"] = _gov_cache.get("alerts") or []
                st["active_experiments"] = _gov_cache.get("active_experiments") or {}
            st["quant_brief"] = _get_quant_brief_status(rdir)
            st.update(_detect_code_changes(boot_mtimes, ROOT_DIR))
            st["pid"] = os.getpid()
            st["boot_ts"] = boot_ts
            st["restart_supported"] = restart_handler is not None
            st["controls_supported"] = lane_pause_handler is not None
            st["code_freeze_until"] = str(getattr(cfg, "CODE_FREEZE_UNTIL", "") or "").strip()
            freeze_active = bool(_active_freeze_until())
            st["freeze_active"] = freeze_active
            open_cnt = len(st.get("open_positions") or [])
            lock_reasons = []
            if freeze_active:
                lock_reasons.append("CODE_FREEZE_ACTIVE")
            if open_cnt > 0:
                lock_reasons.append("OPEN_POSITIONS_ACTIVE")
            if st.get("active_experiments"):
                lock_reasons.append("EXPERIMENT_LOCK_ACTIVE")
            _state_revision[0] += 1
            st["state_revision"] = _state_revision[0]
            st["governance"] = {
                "code_freeze_until": st["code_freeze_until"],
                "code_freeze_active": freeze_active,
                "open_positions_count": open_cnt,
                "experiment_lock_active": bool(st.get("active_experiments")),
                "live_mutation_locked": bool(freeze_active or open_cnt > 0),
                "lock_reasons": lock_reasons,
            }
            st["instrument_cards"] = _build_instrument_cards(st.get("radar") or [], st.get("open_positions") or [])
            sanitized = _sanitize_json(st)
            with _cache_lock:
                _state_cache["ts"] = time.monotonic()
                _state_cache["data"] = sanitized
            return sanitized

    @app.get("/")
    def index():
        html = render_template("mcx_dashboard.html", boot_ts=boot_ts, csrf_token=csrf_token)
        return Response(
            html,
            mimetype="text/html",
            headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
        )

    @app.get("/health")
    def health():
        st = state_provider()
        return jsonify({
            "ok": True,
            "pid": os.getpid(),
            "boot_ts": boot_ts,
            "execution_mode": st.get("execution_mode", cfg.EXECUTION_MODE),
            "paper_only_lock": cfg.PAPER_ONLY_LOCK,
            "ws_connected": bool(st.get("ws_connected", False)),
            "feed_state": str(st.get("feed_state", "")),
            "market_closed": bool(st.get("market_closed", False)),
            "feed_paused": bool(st.get("feed_paused", False)),
            "open_positions": len(st.get("open_positions", [])),
            "open_shadows": int(st.get("open_shadows_count", 0)),
            "parse_errors": get_parse_errors(),
        })

    @app.get("/api/state")
    def api_state():
        return jsonify(_build_full_state(force=True))

    @app.get("/api/stream")
    def api_stream():
        nonlocal _sse_clients
        with _sse_lock:
            if _sse_clients >= _MAX_SSE_CLIENTS:
                return jsonify({"ok": False, "error": "Too many concurrent SSE streams"}), 503
            _sse_clients += 1

        def event_stream():
            nonlocal _sse_clients
            last_err_log = 0.0
            try:
                yield "retry: 2000\n\n"
                while True:
                    try:
                        payload = json.dumps(_build_full_state(), allow_nan=False, default=str)
                        yield f"data: {payload}\n\n"
                    except Exception as exc:
                        now_m = time.monotonic()
                        if now_m - last_err_log >= 30.0:
                            last_err_log = now_m
                            log.warning("SSE state stream build error: %s", exc)
                    time.sleep(1.5)
            except GeneratorExit:
                return
            finally:
                with _sse_lock:
                    _sse_clients = max(0, _sse_clients - 1)

        return Response(
            event_stream(),
            mimetype="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.post("/api/restart")
    def api_restart():
        if restart_handler is None:
            return jsonify({"ok": False, "error": "Restart handler not configured"}), 501
        err = _check_csrf(csrf_token, "restart")
        if err:
            return jsonify(err[0]), err[1]

        def _delayed() -> None:
            time.sleep(0.35)
            restart_handler()

        threading.Thread(target=_delayed, name="expansion_restart_trigger", daemon=True).start()
        return jsonify({"ok": True, "restarting": True})

    @app.post("/api/lane/pause")
    def api_lane_pause():
        if lane_pause_handler is None:
            return jsonify({"ok": False, "error": "Lane control not available in standalone mode"}), 501
        err = _check_csrf(csrf_token, "pause")
        if err:
            return jsonify(err[0]), err[1]
        body = request.get_json(silent=True) or {}
        res = lane_pause_handler(str(body.get("lane", "")), bool(body.get("paused", False)))
        with _cache_lock:
            _state_cache["ts"] = 0.0
        return jsonify(res), (200 if res.get("ok") else 400)

    @app.post("/api/position/flatten")
    def api_position_flatten():
        if flatten_handler is None:
            return jsonify({"ok": False, "error": "Flatten not available in standalone mode"}), 501
        err = _check_csrf(csrf_token, "flatten")
        if err:
            return jsonify(err[0]), err[1]
        body = request.get_json(silent=True) or {}
        res = flatten_handler(str(body.get("trade_id", "")), "EXIT_MANUAL")
        with _cache_lock:
            _state_cache["ts"] = 0.0
        return jsonify(res), (200 if res.get("ok") else 400)

    @app.post("/api/positions/flatten_all")
    def api_positions_flatten_all():
        if flatten_all_handler is None:
            return jsonify({"ok": False, "error": "Flatten All not available in standalone mode"}), 501
        err = _check_csrf(csrf_token, "flatten")
        if err:
            return jsonify(err[0]), err[1]
        res = flatten_all_handler("EXIT_MANUAL_ALL")
        with _cache_lock:
            _state_cache["ts"] = 0.0
        return jsonify(res)

    @app.get("/api/orders")
    def api_orders():
        return jsonify(_sanitize_json(_read_latest_orders(rdir, 80)))

    def _enrich_trade_row(t: Dict[str, Any]) -> Dict[str, Any]:
        row = dict(t)
        mfe_r = float(row.get("mfe_r", 0.0) or 0.0)
        net_r = float(row.get("net_r", 0.0) or 0.0)
        net_pnl = float(row.get("net_pnl_inr", 0.0) or 0.0)
        r_pts = float(row.get("initial_opt_risk_pts", 0.0) or 0.0)
        units = int(row.get("lots", 1) or 1) * int(row.get("lot_size", 1) or 1)
        one_r = r_pts * units if (r_pts > 0 and units > 0) else (abs(net_pnl / net_r) if abs(net_r) > 0.01 else 0.0)
        gb = compute_trade_giveback(mfe_r, net_r, net_pnl, one_r)
        row["giveback_net_r"] = gb["giveback_net_r"]
        row["giveback_net_inr"] = gb["giveback_net_inr"]
        row["giveback_basis"] = "NET_CONSISTENT"
        return row

    @app.get("/api/trades")
    def api_trades():
        all_rows = _read_jsonl_all(rdir / "trades.jsonl")
        filtered = [_enrich_trade_row(r) for r in _filter_trades(all_rows, dict(request.args))]
        filtered.reverse()
        raw_lim = (request.args.get("limit") or "").strip().lower()
        if raw_lim in ("0", "all"):
            return jsonify(_sanitize_json(filtered))
        try:
            limit = max(1, min(5000, int(raw_lim or 200)))
        except (TypeError, ValueError):
            limit = 200
        return jsonify(_sanitize_json(filtered[:limit]))

    @app.get("/api/trades/view")
    def api_trades_view():
        all_rows = _read_jsonl_all(rdir / "trades.jsonl")
        args = dict(request.args)
        filtered = [_enrich_trade_row(r) for r in _filter_trades(all_rows, args)]
        outcome = str(args.get("outcome") or "ALL").upper().strip()
        if outcome == "WIN":
            filtered = [r for r in filtered if float(r.get("net_pnl_inr", 0.0) or 0.0) > 0]
        elif outcome == "LOSS":
            filtered = [r for r in filtered if float(r.get("net_pnl_inr", 0.0) or 0.0) <= 0]
        q_str = str(args.get("q") or "").strip().lower()
        if q_str:
            filtered = [
                r for r in filtered
                if q_str in str(r.get("symbol", "")).lower()
                or q_str in str(r.get("trading_symbol", "")).lower()
                or q_str in str(r.get("setup_reason", "")).lower()
                or q_str in str(r.get("exit_reason", "")).lower()
            ]
        kpis = _compute_group_kpis(filtered)
        breakdowns = compute_breakdown_matrices(filtered)
        eq_curve = compute_equity_and_drawdown(filtered)
        sort_by = str(args.get("sort_by") or "exit_ts").strip()
        sort_dir = str(args.get("sort_dir") or "desc").strip().lower()
        rev = sort_dir != "asc"
        if sort_by in ("net_pnl_inr", "net_r", "mfe_r", "mae_r", "giveback_net_r", "giveback_net_inr", "charges_inr"):
            ordered = sorted(filtered, key=lambda r: float(r.get(sort_by, 0.0) or 0.0), reverse=rev)
        else:
            ordered = sorted(filtered, key=lambda r: str(r.get(sort_by) or r.get("exit_ts") or ""), reverse=rev)
        return jsonify(_sanitize_json({
            "schema_version": "2.0.0",
            "kpis": kpis,
            "session_windows": breakdowns.get("by_session", {}),
            "exit_breakdown": breakdowns.get("by_exit", {}),
            "equity_curve": eq_curve,
            "trades": ordered,
        }))

    @app.get("/api/trade/<trade_id>")
    def api_trade_detail(trade_id: str):
        all_rows = _read_jsonl_all(rdir / "trades.jsonl")
        trade = next((t for t in all_rows if str(t.get("trade_id")) == trade_id), None)
        if trade is None:
            return jsonify({"ok": False, "error": "Trade not found"}), 404
        shadow_row = None
        for rec in _read_jsonl_all(rdir / "shadow_trades.jsonl"):
            if str(rec.get("trade_id")) == trade_id:
                shadow_row = rec
        return jsonify(_sanitize_json({"ok": True, "trade": trade, "shadow_variants": (shadow_row or {}).get("variants", {})}))

    @app.get("/api/trades.csv")
    def api_trades_csv():
        all_rows = _read_jsonl_all(rdir / "trades.jsonl")
        rows = _filter_trades(all_rows, dict(request.args))
        buf = io.StringIO()
        fields = [
            "trade_id", "strategy_version", "checkpoint", "lane", "symbol", "trading_symbol", "side", "setup_reason", "lots", "lot_size",
            "entry_ts", "exit_ts", "entry_fill", "exit_fill", "exit_reason", "exit_stage",
            "gross_pnl_inr", "charges_inr", "net_pnl_inr", "net_r", "mfe_r", "mae_r", "bars_held",
        ]
        writer = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for r in rows:
            writer.writerow(r)
        return Response(
            buf.getvalue(),
            mimetype="text/csv",
            headers={"Content-Disposition": "attachment; filename=mcx_stock_options_trades.csv"},
        )

    @app.get("/api/portfolio")
    def api_portfolio():
        all_trades = _read_jsonl_all(rdir / "trades.jsonl")
        filtered = _filter_trades(all_trades, dict(request.args))
        perf = get_performance_summary(trades=filtered)
        return jsonify(_sanitize_json({
            "performance": perf,
            "go_no_go": _build_go_no_go(perf),
            "equity_curve": compute_equity_and_drawdown(filtered),
            "versions": compute_version_comparison(all_trades),
            "breakdowns": compute_breakdown_matrices(filtered),
            "current_version": cfg.STRATEGY_VERSION,
            "available_versions": sorted({str(t.get("strategy_version") or "legacy") for t in all_trades}, reverse=True),
            "available_dates": _available_dates(rdir),
        }))

    @app.get("/api/advisor")
    def api_advisor():
        lane_q = (request.args.get("lane") or "").strip()
        all_trades = _read_jsonl_all(rdir / "trades.jsonl")
        all_ghosts = _read_jsonl_all(rdir / "shadow_ghosts.jsonl")
        if lane_q and lane_q.upper() != "ALL":
            lf = lane_q.upper()
            filtered_trades = [
                t for t in all_trades
                if str(t.get("lane", "")).upper() == lf
            ]
            perf = get_performance_summary(trades=filtered_trades)
        else:
            perf = get_performance_summary(trades=all_trades)
        s_strats = summarize_shadow_strategies(rdir, lane_filter=lane_q)
        s_ghosts = summarize_shadow_ghosts(rdir, lane_filter=lane_q)
        s_sess = summarize_shadow_sessions(rdir, lane_filter=lane_q)
        s_vars = _summarize_shadow(rdir / "shadow_trades.jsonl", lane_filter=lane_q)
        fg = evaluate_filter_governance(rdir, all_trades, all_ghosts, lane_filter=lane_q)
        cards = compute_decision_advisor(perf, s_strats, s_ghosts, s_vars, filter_governance=fg)
        return jsonify(_sanitize_json({
            "cards": cards,
            "pillar_a": s_strats,
            "pillar_b": s_ghosts,
            "pillar_c": s_vars,
            "filter_governance": fg,
            "filter_alerts": fg.get("alerts") or [],
            "active_experiments": (fg.get("experiments") or {}).get("active") or {},
            "exit_variant_meta": get_exit_variants_metadata(),
            "sessions": s_sess,
            "primary_overall": perf.get("overall", {}),
            "filter_action": dict(cfg.FILTER_ACTION),
            "filter_action_by_profile": {k: dict(v) for k, v in cfg.FILTER_ACTION_BY_PROFILE.items()},
            "evaluated_at": clock.now_ist().isoformat(),
        }))

    @app.get("/api/gates")
    def api_gates():
        day_iso = (request.args.get("date") or "").strip()
        if day_iso:
            dec_file = rdir / f"decisions_{day_iso}.jsonl"
        else:
            files = sorted(rdir.glob("decisions_*.jsonl"))
            dec_file = files[-1] if files else (rdir / f"decisions_{clock.today_ist().isoformat()}.jsonl")
        all_decisions = _read_jsonl_all(dec_file) if dec_file.is_file() else []
        funnel = compute_gate_funnel(all_decisions)
        return jsonify(_sanitize_json({
            "funnel": funnel,
            "decisions": list(reversed(all_decisions))[:200],
            "total_decisions": len(all_decisions),
            "available_dates": _available_dates(rdir),
        }))

    @app.get("/api/params")
    def api_params_get():
        return jsonify(_sanitize_json(_read_params_payload(rdir)))

    @app.post("/api/params/preview")
    def api_params_preview():
        err = _check_csrf(csrf_token, "params")
        if err:
            return jsonify(err[0]), err[1]
        body = request.get_json(silent=True) or {}
        params_path = ROOT_DIR / "trading_params.py"
        orig_src = params_path.read_text(encoding="utf-8")
        try:
            new_src = _render_updated_params_source(orig_src, body)
        except Exception as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        diff_lines = list(difflib.unified_diff(
            orig_src.splitlines(),
            new_src.splitlines(),
            fromfile="trading_params.py (current)",
            tofile="trading_params.py (proposed)",
            lineterm="",
            n=2,
        ))
        preview_hash = hashlib.sha256(new_src.encode("utf-8")).hexdigest()[:24]
        now_m = time.monotonic()
        with _cache_lock:
            _preview_hashes[preview_hash] = now_m + 600.0
            for k in [k for k, exp in _preview_hashes.items() if exp < now_m]:
                _preview_hashes.pop(k, None)
        return jsonify({
            "ok": True,
            "diff": "\n".join(diff_lines),
            "has_changes": bool(diff_lines),
            "preview_hash": preview_hash,
        })

    def _active_freeze_until() -> str:
        freeze_until = str(getattr(cfg, "CODE_FREEZE_UNTIL", "") or "").strip()
        if freeze_until and freeze_until >= clock.today_ist().isoformat():
            return freeze_until
        return ""

    @app.post("/api/params/apply")
    def api_params_apply():
        err = _check_csrf(csrf_token, "params")
        if err:
            return jsonify(err[0]), err[1]
        freeze_until = _active_freeze_until()
        if freeze_until:
            return jsonify({
                "ok": False,
                "frozen": True,
                "freeze_until": freeze_until,
                "error": f"Observation Freeze active through {freeze_until} — dashboard parameter edits are locked. Edit trading_params.py directly in code for emergency overrides.",
            }), 423
        open_pos_now = _build_full_state().get("open_positions") or []
        if len(open_pos_now) > 0:
            return jsonify({
                "ok": False,
                "error": f"Cannot apply parameter changes while {len(open_pos_now)} live position(s) are open. Flatten open positions first.",
                "code": "OPEN_POSITIONS_LOCK",
            }), 409
        body = request.get_json(silent=True) or {}
        note = str(body.get("note") or "Updated via Control Workbench").strip()[:160]
        should_restart = bool(body.get("restart", False))
        prev_global = dict(cfg.FILTER_ACTION)
        prev_by_profile = {k: dict(v) for k, v in cfg.FILTER_ACTION_BY_PROFILE.items()}
        new_global = dict(prev_global)
        for fn, mode in (body.get("filter_action") or {}).items():
            if fn in new_global:
                new_global[fn] = str(mode).upper().strip()
        new_by_profile = {k: dict(v) for k, v in prev_by_profile.items()}
        if "filter_action_by_profile" in body and isinstance(body.get("filter_action_by_profile"), dict):
            for pk in ("CRUDEOIL", "NATGASMINI", "NSE_STOCK"):
                if pk in body["filter_action_by_profile"] and isinstance(body["filter_action_by_profile"][pk], dict):
                    cleaned: Dict[str, str] = {}
                    for fn, mode in body["filter_action_by_profile"][pk].items():
                        mu = str(mode or "").upper().strip()
                        if mu in ("LIVE", "SHADOW", "OFF"):
                            cleaned[fn] = mu
                    new_by_profile[pk] = cleaned
        lock_err = check_experiment_lock(rdir, prev_global, new_global, prev_by_profile, new_by_profile)
        if lock_err is not None:
            return jsonify(lock_err), 409

        params_path = ROOT_DIR / "trading_params.py"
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
        with _cache_lock:
            exp_ts = _preview_hashes.get(req_hash, 0.0)
        if not req_hash or req_hash != expected_hash or exp_ts < time.monotonic():
            return jsonify({
                "ok": False,
                "error": "Diff preview required before applying live parameter changes. Preview the exact diff first.",
                "code": "PREVIEW_REQUIRED",
            }), 428

        # Auto-backup before writing
        cp_dir = ROOT_DIR / "checkpoints" / "params_history"
        cp_dir.mkdir(parents=True, exist_ok=True)
        ts_tag = clock.now_ist().strftime("%Y%m%d_%H%M%S")
        backup_file = cp_dir / f"trading_params_{ts_tag}.py"
        shutil.copy2(params_path, backup_file)

        with _config_lock:
            with cfg.PARAMS_LOCK:
                atomic_write_text(params_path, new_src, encoding="utf-8")
                try:
                    cfg.reload_params()
                    cfg.validate_config(check_env_exists=False)
                except Exception as exc:
                    atomic_write_text(params_path, backup_file.read_text(encoding="utf-8"), encoding="utf-8")
                    cfg.reload_params()
                    return jsonify({"ok": False, "error": f"Validation failed (rolled back): {exc}"}), 400

        exp_state = record_filter_change_experiments(
            rdir,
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
            "backup_file": str(backup_file.relative_to(ROOT_DIR)),
        }
        append_jsonl_locked(rdir / "checkpoints.jsonl", rec)

        with _cache_lock:
            _state_cache["ts"] = 0.0
            _gov_cache["sync_key"] = ""
        if should_restart and restart_handler is not None:
            threading.Thread(target=lambda: (time.sleep(0.4), restart_handler()), daemon=True).start()
        return jsonify({"ok": True, "changed": True, "checkpoint": rec, "experiments": exp_state, "restarting": should_restart})

    @app.post("/api/experiments/graduate")
    def api_experiments_graduate():
        err = _check_csrf(csrf_token, "params")
        if err:
            return jsonify(err[0]), err[1]
        freeze_until = _active_freeze_until()
        if freeze_until:
            return jsonify({
                "ok": False,
                "frozen": True,
                "freeze_until": freeze_until,
                "error": f"Observation Freeze active through {freeze_until} — experiment graduation is locked.",
            }), 423
        body = request.get_json(silent=True) or {}
        exp_id = str(body.get("experiment_id") or "").strip()
        if not exp_id:
            return jsonify({"ok": False, "error": "Missing experiment_id"}), 400
        ok, msg, closed = graduate_experiment(rdir, exp_id)
        if not ok:
            return jsonify({"ok": False, "error": msg}), 404
        with _cache_lock:
            _state_cache["ts"] = 0.0
            _gov_cache["sync_key"] = ""
        return jsonify({"ok": True, "message": msg, "experiment": closed})

    @app.get("/api/checkpoints")
    def api_checkpoints():
        return jsonify(_sanitize_json(_list_checkpoints(rdir)))

    @app.post("/api/checkpoints/rollback")
    def api_checkpoints_rollback():
        err = _check_csrf(csrf_token, "params")
        if err:
            return jsonify(err[0]), err[1]
        freeze_until = _active_freeze_until()
        if freeze_until:
            return jsonify({
                "ok": False,
                "frozen": True,
                "freeze_until": freeze_until,
                "error": f"Observation Freeze active through {freeze_until} — dashboard rollbacks are locked. Restore trading_params.py directly in code for emergency overrides.",
            }), 423
        open_pos_now = _build_full_state().get("open_positions") or []
        if len(open_pos_now) > 0:
            return jsonify({
                "ok": False,
                "error": f"Cannot rollback parameters while {len(open_pos_now)} live position(s) are open. Flatten open positions first.",
                "code": "OPEN_POSITIONS_LOCK",
            }), 409
        body = request.get_json(silent=True) or {}
        cp_id = str(body.get("id") or "").strip()
        items = _list_checkpoints(rdir)
        target = next((x for x in items if str(x.get("id")) == cp_id), None)
        if not target:
            return jsonify({"ok": False, "error": "Checkpoint not found"}), 404
        allowed_dir = (ROOT_DIR / "checkpoints" / "params_history").resolve()
        bpath = (ROOT_DIR / str(target.get("backup_file", ""))).resolve()
        if not bpath.is_relative_to(allowed_dir):
            return jsonify({"ok": False, "error": "Invalid backup path"}), 400
        if not bpath.is_file():
            return jsonify({"ok": False, "error": "Backup file missing on disk"}), 404
        backup_src = bpath.read_text(encoding="utf-8")
        try:
            _validate_params_source(backup_src)
        except Exception as exc:
            return jsonify({"ok": False, "error": f"Invalid backup syntax: {exc}"}), 400
        params_path = ROOT_DIR / "trading_params.py"
        prev_src = params_path.read_text(encoding="utf-8")
        with _config_lock:
            with cfg.PARAMS_LOCK:
                atomic_write_text(params_path, backup_src, encoding="utf-8")
                try:
                    cfg.reload_params()
                    cfg.validate_config(check_env_exists=False)
                except Exception as exc:
                    atomic_write_text(params_path, prev_src, encoding="utf-8")
                    cfg.reload_params()
                    return jsonify({"ok": False, "error": f"Rollback validation failed: {exc}"}), 400
        # Reconcile active filter experiments created at or after the rolled-back checkpoint
        try:
            exp_state = load_experiments(rdir)
            active_map = exp_state.get("active") or {}
            history_list = exp_state.get("history") or []
            target_ts = str(target.get("ts") or "")
            rolled_keys = []
            for ekey, exp in list(active_map.items()):
                exp_cp = str(exp.get("checkpoint_id") or "")
                exp_ts = str(exp.get("started_at") or "")
                if exp_cp == cp_id or (exp_cp and exp_cp >= cp_id) or (target_ts and exp_ts >= target_ts):
                    rolled_keys.append(ekey)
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
        with _cache_lock:
            _state_cache["ts"] = 0.0
            _gov_cache["sync_key"] = ""
        return jsonify({"ok": True, "restored_id": cp_id})

    @app.get("/api/logs")
    def api_logs():
        candidates = (
            Path.home() / "Library" / "Logs" / "mcx-desk" / "mcx_daemon.log",
            Path.home() / "Library" / "Logs" / "titanium_mcx_paper.log",
        )
        log_path = next((p for p in candidates if p.is_file()), candidates[0])
        lines: List[str] = []
        if log_path.is_file():
            try:
                lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-80:]
            except Exception:
                lines = []
        return jsonify(_sanitize_json({
            "alerts": _read_deduped_alerts_tail(rdir / "daemon_alerts.jsonl", 30),
            "log_tail": lines,
        }))

    @app.get("/api/quant-brief")
    def api_quant_brief():
        req_date = (request.args.get("date") or "").strip()
        code_chg = bool(_detect_code_changes(boot_mtimes, ROOT_DIR).get("code_changed", False))
        payload, code = _read_quant_brief(rdir, req_date, boot_ts=boot_ts, code_changed=code_chg)
        return jsonify(_sanitize_json(payload)), code

    @app.post("/api/quant-brief/dismiss")
    def api_quant_brief_dismiss():
        err = _check_csrf(csrf_token, "quant_brief")
        if err:
            return jsonify(err[0]), err[1]
        body = request.get_json(silent=True) or {}
        version_key = str(body.get("version_key") or "").strip()
        if not version_key:
            version_key = str(_get_quant_brief_status(rdir).get("version_key") or "").strip()
        if not version_key:
            return jsonify({"ok": False, "error": "No quant brief available to dismiss"}), 400
        _dismiss_quant_brief_key(rdir, version_key)
        with _cache_lock:
            _state_cache["ts"] = 0.0
        return jsonify({"ok": True, "dismissed_version_key": version_key})

    return app


def _standalone_state_provider(rdir: Optional[Path] = None) -> Dict[str, Any]:
    now_ist = clock.now_ist()
    hm = clock.hhmm(now_ist)
    market_closed = (now_ist.weekday() >= 5) or not (855 <= hm <= 2355)
    target_rdir = rdir or cfg.REPORTS_DIR
    open_positions = _load_open_positions_from_file(target_rdir)
    open_shadows = _load_open_shadows_from_file(target_rdir)
    lane_status = _build_lane_status_from_trades(target_rdir, now_ist, open_positions=open_positions)
    radar_rows = [
        {"symbol": "CRUDEOIL", "profile_key": "CRUDEOIL", "lane": "MCX_CRUDE", "exchange": "MCX_FO", "timeframe_min": cfg.PROFILES["CRUDEOIL"].signal_timeframe_min, "ltp": 0.0, "chg_pct": None, "vwap": 0.0, "atp": 0.0, "vwap_bias": "FLAT", "ema_bias": "FLAT", "rs_vs_nifty_pct": None, "ofi_z": 0.0, "micro_skew": 0.0, "tape_delta_60s": 0.0, "oi_delta_5m": 0.0, "er_13": 0.0, "adx14": 0.0, "atr14": 0.0, "bars_count": 0, "gate_proximity": "Standby"},
        {"symbol": "NATGASMINI", "profile_key": "NATGASMINI", "lane": "MCX_NATGAS", "exchange": "MCX_FO", "timeframe_min": cfg.PROFILES["NATGASMINI"].signal_timeframe_min, "ltp": 0.0, "chg_pct": None, "vwap": 0.0, "atp": 0.0, "vwap_bias": "FLAT", "ema_bias": "FLAT", "rs_vs_nifty_pct": None, "ofi_z": 0.0, "micro_skew": 0.0, "tape_delta_60s": 0.0, "oi_delta_5m": 0.0, "er_13": 0.0, "adx14": 0.0, "atr14": 0.0, "bars_count": 0, "gate_proximity": "Standby"},
    ] + [
        {"symbol": sym, "profile_key": "NSE_STOCK", "lane": "NSE_STOCKS", "exchange": "NSE_FO", "timeframe_min": cfg.PROFILES["NSE_STOCK"].signal_timeframe_min, "ltp": 0.0, "chg_pct": None, "vwap": 0.0, "atp": 0.0, "vwap_bias": "FLAT", "ema_bias": "FLAT", "rs_vs_nifty_pct": None, "ofi_z": 0.0, "micro_skew": 0.0, "tape_delta_60s": 0.0, "oi_delta_5m": 0.0, "er_13": 0.0, "adx14": 0.0, "atr14": 0.0, "bars_count": 0, "gate_proximity": "Standby"}
        for sym in cfg.STOCK_UNIVERSE
    ]
    return {
        "server_ts": now_ist.isoformat(),
        "strategy_version": cfg.STRATEGY_VERSION,
        "checkpoint": cfg.STRATEGY_CHECKPOINT,
        "market_closed": market_closed,
        "execution_mode": cfg.EXECUTION_MODE,
        "paper_only_lock": cfg.PAPER_ONLY_LOCK,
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
        "tickers": [
            {"symbol": "CRUDEOIL", "label": "CRUDE", "exchange": "MCX_FO", "ltp": 0.0, "chg_pct": None, "vwap": 0.0, "ema_bias": "FLAT"},
            {"symbol": "NATGASMINI", "label": "NATGAS", "exchange": "MCX_FO", "ltp": 0.0, "chg_pct": None, "vwap": 0.0, "ema_bias": "FLAT"},
            {"symbol": "NIFTY 50", "label": "NIFTY", "exchange": "NSE_INDEX", "ltp": 0.0, "chg_pct": None, "vwap": 0.0, "ema_bias": "FLAT"},
        ],
        "radar": radar_rows,
        "open_positions": open_positions,
        "open_shadows_count": len(open_shadows),
        "open_shadows": open_shadows,
        "lane_pnl": {k: v["day_pnl_inr"] for k, v in lane_status.items()},
        "lane_status": lane_status,
        "filter_action": dict(cfg.FILTER_ACTION),
        "filter_action_by_profile": dict(cfg.FILTER_ACTION_BY_PROFILE),
        "unified_exit_by_profile": {k: p.use_unified_exit for k, p in cfg.PROFILES.items()},
        "shadow_strategies_by_profile": {k: list(v) for k, v in cfg.SHADOW_STRATEGIES_BY_PROFILE.items()},
    }


def _standalone_restart() -> None:
    old_pid = os.getpid()
    py_exec = shlex.quote(sys.executable)
    script = shlex.quote(str(DASH_DIR / "paper_dashboard.py"))
    root_dir = shlex.quote(str(ROOT_DIR))
    log_dir = Path.home() / "Library" / "Logs" / "mcx-desk"
    os.makedirs(log_dir, mode=0o700, exist_ok=True)
    log_file = shlex.quote(str(log_dir / "mcx_dashboard.log"))
    relaunch_cmd = (
        f"for _ in $(seq 1 40); do kill -0 {old_pid} 2>/dev/null || break; sleep 0.2; done; "
        f"sleep 0.4; cd {root_dir} && exec {py_exec} {script} >> {log_file} 2>&1"
    )
    subprocess.Popen(
        ["/bin/bash", "-c", relaunch_cmd],
        cwd=str(ROOT_DIR),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )
    sys.exit(0)


if __name__ == "__main__":
    app = create_app(_standalone_state_provider, cfg.REPORTS_DIR, restart_handler=_standalone_restart)
    app.run(host=cfg.DASHBOARD_HOST, port=cfg.DASHBOARD_PORT, debug=False, use_reloader=False, threaded=True)
