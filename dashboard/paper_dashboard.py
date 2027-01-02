"""Local 3-Tab Dumb-Glass Live Desk, Forensics & Instrument Lab Dashboard on 127.0.0.1:8501 (v4.9)."""

from __future__ import annotations

import hmac
import json
import logging
import math
import os
import secrets
import shlex
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast

from flask import Flask, Response, jsonify, render_template, request

from core import clock
from core import config as cfg
from core import models as m
from core.io_utils import (
    build_state_snapshot_tail,
    default_radar_row,
    default_ticker_row,
    read_jsonl,
    run_dashboard_server,
    spawn_detached_process,
)
from core.pricing import compute_order_charges
from dashboard.analytics import (
    build_option_positioning_read,
    build_tape_movement_read,
    compute_trade_giveback,
)
from dashboard.analytics import (
    num_sign as _sign,
)
from dashboard.analytics import (
    safe_float as _sf,
)
from dashboard.forensics import (
    build_forensics_payload,
    fmt_hold,
    fmt_inr,
    fmt_pct,
    fmt_r,
)
from dashboard.instrument_lab import (
    apply_instrument_lab_action,
    build_instrument_lab_payload,
)
from execution import exits
from execution.position_manager import load_open_positions_from_disk
from execution.risk_manager import restore_risk_manager
from shadow.phase3_evaluator import run_phase3_evaluation

DASH_DIR = Path(__file__).resolve().parent
PKG_DIR = cfg.PKG_DIR
log = logging.getLogger("mcx_dashboard")
IST = clock.IST
_CODE_WATCH_EXCLUDES = {"MarketDataFeed_pb2.py"}

_PARSE_ERRORS_LOCK = threading.Lock()
_PARSE_ERRORS = 0

_JSONL_CACHE_LOCK = threading.Lock()
_JSONL_ALL_CACHE: dict[str, tuple[tuple[int, int, int], list[dict[str, Any]]]] = {}
_JSONL_CACHE_MAX_ENTRIES = 32

SSE_LIVE_INTERVAL_SEC = 0.35
SSE_LIVE_MIN_PUSH_GAP_SEC = 0.25
SSE_IDLE_INTERVAL_SEC = 30.0
STATE_CACHE_TTL_LIVE_SEC = 0.20
STATE_CACHE_TTL_IDLE_SEC = 30.0
SLOW_META_TTL_LIVE_SEC = 10.0
SLOW_META_TTL_IDLE_SEC = 60.0


def _record_parse_error(path: Path, exc: Exception) -> None:
    global _PARSE_ERRORS
    with _PARSE_ERRORS_LOCK:
        _PARSE_ERRORS += 1
    log.debug("Malformed JSONL row in %s: %s", path.name, exc)


def get_parse_errors() -> int:
    with _PARSE_ERRORS_LOCK:
        return int(_PARSE_ERRORS)



def _sanitize_json(obj: Any) -> Any:
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json(v) for v in obj]
    return obj


def _check_csrf(csrf_token: str) -> tuple[dict[str, Any], int] | None:
    token_hdr = (request.headers.get("X-Titanium-Token") or "").strip()
    origin = (request.headers.get("Origin") or "").strip().rstrip("/")
    referer = (request.headers.get("Referer") or "").strip()
    sec_fetch = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
    host_origin = request.host_url.rstrip("/")
    allowed_origins = {host_origin}
    if request.remote_addr in ("127.0.0.1", "::1"):
        fwd_proto = (request.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        fwd_host = (request.headers.get("X-Forwarded-Host") or request.host or "").split(",")[0].strip()
        if fwd_proto in ("http", "https") and fwd_host:
            allowed_origins.add(f"{fwd_proto}://{fwd_host}".rstrip("/"))
    origin_is_same = origin in allowed_origins
    origin_is_foreign = bool(origin) and origin != "null" and not origin_is_same
    referer_is_same = any(
        referer == ao or referer.startswith((ao + "/", ao + "?", ao + "#"))
        for ao in allowed_origins
    )
    referer_is_foreign = bool(referer) and not referer_is_same
    sec_is_cross = sec_fetch == "cross-site"
    # Always require the per-boot 256-bit custom header token, and block any
    # foreign Origin/Referer or cross-site Sec-Fetch-Site. Privacy browsers and
    # sandboxed webviews may omit Origin/Referer or send Origin: null while
    # still passing the same-origin token.
    same_origin = (
        (not origin_is_foreign)
        and (not referer_is_foreign)
        and (not sec_is_cross)
    )
    token_ok = bool(
        csrf_token and token_hdr and hmac.compare_digest(token_hdr, csrf_token)
    )
    if token_ok and same_origin:
        return None
    log.warning(
        "CSRF rejected %s %s: token_ok=%s token_len=%d same_origin=%s "
        "origin=%r referer=%r host_origin=%r allowed=%r sec_fetch=%r",
        request.method,
        request.path,
        token_ok,
        len(token_hdr),
        same_origin,
        origin,
        referer,
        host_origin,
        sorted(allowed_origins),
        sec_fetch,
    )
    err_msg = (
        "Forbidden: missing or invalid X-Titanium-Token (reload page to refresh token)"
        if not token_ok
        else "Forbidden: same-origin check failed for X-Titanium-Token request"
    )
    return (
        {
            "ok": False,
            "error": err_msg,
        },
        403,
    )


def _file_stat_sig(path: Path) -> tuple[int, int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (int(st.st_ino), int(st.st_mtime_ns), int(st.st_size))


def _read_jsonl_all(path: Path) -> list[dict[str, Any]]:
    sig = _file_stat_sig(path)
    if sig is None:
        return []
    key = str(path)
    with _JSONL_CACHE_LOCK:
        cached = _JSONL_ALL_CACHE.get(key)
        if cached is not None and cached[0] == sig:
            return [dict(r) for r in cached[1]]
    out = read_jsonl(path, on_error=_record_parse_error)
    with _JSONL_CACHE_LOCK:
        if len(_JSONL_ALL_CACHE) >= _JSONL_CACHE_MAX_ENTRIES and key not in _JSONL_ALL_CACHE:
            _JSONL_ALL_CACHE.pop(next(iter(_JSONL_ALL_CACHE)), None)
        _JSONL_ALL_CACHE[key] = (sig, out)
    return [dict(r) for r in out]


def _read_deduped_alerts_tail(path: Path, limit: int = 25) -> list[dict[str, Any]]:
    raw = read_jsonl(path, tail=2000, reverse=True, on_error=_record_parse_error)
    collapsed: list[dict[str, Any]] = []
    for rec in raw:
        key = (
            str(rec.get("level") or ""),
            str(rec.get("title") or ""),
            str(rec.get("message") or ""),
        )
        if collapsed and collapsed[-1].get("_k") == key:
            collapsed[-1]["repeat_count"] = int(collapsed[-1].get("repeat_count", 1)) + 1
        else:
            item = dict(rec)
            item["repeat_count"] = 1
            item["_k"] = key
            collapsed.append(item)
            if len(collapsed) >= limit:
                break
    for item in collapsed:
        item.pop("_k", None)
    return collapsed


def _iter_code_files(root: Path | None = None) -> list[Path]:
    base = PKG_DIR if root is None else root
    files: list[Path] = []
    for sub in (".", "core", "feed", "strategy", "execution", "shadow", "dashboard"):
        d = base / sub if sub != "." else base
        if d.is_dir():
            for fp in d.glob("*.py"):
                if fp.name not in _CODE_WATCH_EXCLUDES:
                    files.append(fp)
    for sub in ("dashboard/templates", "dashboard/static"):
        d = base / sub
        if d.is_dir():
            for ext in ("*.html", "*.js", "*.css"):
                files.extend(d.glob(ext))
    return files


def _snapshot_code_mtimes(root: Path | None = None) -> dict[str, float]:
    base = PKG_DIR if root is None else root
    snap: dict[str, float] = {}
    for fp in _iter_code_files(base):
        try:
            snap[fp.relative_to(base).as_posix()] = fp.stat().st_mtime
        except OSError as exc:
            log.debug("Skipping stat for %s: %s", fp, exc)
            continue
    return snap


def _detect_code_changes(
    boot_mtimes: dict[str, float], root: Path | None = None
) -> dict[str, Any]:
    base = PKG_DIR if root is None else root
    changed: list[str] = []
    for fp in _iter_code_files(base):
        try:
            cur = fp.stat().st_mtime
        except OSError as exc:
            log.debug("Skipping change-check stat for %s: %s", fp, exc)
            continue
        rel = fp.relative_to(base).as_posix()
        prev = boot_mtimes.get(rel)
        if prev is None or cur > prev + 0.01:
            changed.append(rel)
    changed.sort()
    return {"code_changed": bool(changed), "changed_files": changed}


def _load_open_positions_from_file(rdir: Path) -> list[dict[str, Any]]:
    positions = load_open_positions_from_disk(rdir)
    if not positions:
        return []
    rows: list[dict[str, Any]] = []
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
            open_risk_inr = round(
                max(0.0, (pos.entry_fill - pos.current_opt_sl) * total_units + entry_chg), 2
            )
            milestones: dict[str, Any] = {}
            if pos.profile_key in cfg.PROFILES:
                try:
                    prof = cfg.get_symbol_profile(pos.symbol, pos.profile_key)
                    est_sell = compute_order_charges(
                        c.exchange, "SELL", total_units, live_bid or pos.entry_fill
                    )["total"]
                    be_buf = exits.compute_be_buf_pts(
                        pos.entry_charges_inr, est_sell, total_units,
                        pos.tick_size, lots=pos.lots,
                    )
                    milestones = exits.describe_exit_milestones(pos, prof, be_buf)
                except (KeyError, TypeError, ValueError, ZeroDivisionError):
                    milestones = {}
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
                    "entry_charges_inr": entry_chg,
                    "live_bid": round(live_bid, 2),
                    "unrealized_inr": unr_inr,
                    "net_unrealized_inr": net_unr_inr,
                    "unrealized_r": unr_r,
                    "open_risk_inr": open_risk_inr,
                    "current_opt_sl": pos.current_opt_sl,
                    "peak_bid": pos.peak_bid,
                    "active_rung": int(pos.active_rung),
                    "exit_stage": pos.exit_stage,
                    "mfe_r": round(float(pos.mfe_r), 2),
                    "mae_r": round(float(pos.mae_r), 2),
                    "bars_held": pos.bars_held,
                    "milestones": milestones,
                }
            )
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            log.debug("Skipping malformed open position %s: %s", tid, exc)
    return rows


def _build_lane_status_from_trades(
    rdir: Path,
    now_ist: datetime,
    open_positions: list[dict[str, Any]],
    *,
    is_holiday: bool = False,
) -> dict[str, dict[str, Any]]:
    today_iso = now_ist.date().isoformat()
    risk, _ = restore_risk_manager(_read_jsonl_all(rdir / "trades.jsonl"), today_iso)
    by_ln = {
        k: sum(1 for p in open_positions if str(p.get("lane", "")) == k)
        for k in ("MCX_CRUDE", "MCX_NATGAS", "NSE_STOCKS")
    }
    return {
        "MCX_CRUDE": risk.lane_status(m.Lane.MCX_CRUDE, cfg.get_symbol_profile("CRUDEOIL", "CRUDEOIL"), now=now_ist, open_count=by_ln["MCX_CRUDE"], is_holiday=is_holiday),
        "MCX_NATGAS": risk.lane_status(m.Lane.MCX_NATGAS, cfg.get_symbol_profile("NATGASMINI", "NATGASMINI"), now=now_ist, open_count=by_ln["MCX_NATGAS"], is_holiday=is_holiday),
        "NSE_STOCKS": risk.lane_status(m.Lane.NSE_STOCKS, cfg.get_symbol_profile("", "NSE_STOCK"), now=now_ist, open_count=by_ln["NSE_STOCKS"], is_holiday=is_holiday),
    }


def _fmt_hhmm(ts: str) -> str:
    if ts and len(ts) >= 16 and "T" in ts:
        return ts[11:16]
    return "—"


def _fmt_ttl(sec: int) -> str:
    if sec <= 0:
        return "EXPIRED"
    hrs = sec // 3600
    mins = (sec % 3600) // 60
    return f"{hrs}h {mins:02d}m"


def _build_live_view(
    st: dict[str, Any], rdir: Path, now_ist: datetime
) -> dict[str, Any]:
    """Server-formatted Dumb-Glass view for Tab 1 (Live Desk) — zero client math."""
    today_iso = now_ist.date().isoformat()
    all_trades = _read_jsonl_all(rdir / "trades.jsonl")
    today_trades = [
        t for t in all_trades
        if str(t.get("exit_ts") or t.get("entry_ts") or "")[:10] == today_iso
    ]
    prior_pnl = sum(
        _sf(t.get("net_pnl_inr"))
        for t in all_trades
        if str(t.get("exit_ts") or t.get("entry_ts") or "")[:10] < today_iso
    )
    today_trades.sort(key=lambda t: str(t.get("exit_ts") or t.get("entry_ts") or ""))

    today_net = sum(_sf(t.get("net_pnl_inr")) for t in today_trades)
    today_gross = sum(_sf(t.get("gross_pnl_inr")) for t in today_trades)
    today_chg = sum(_sf(t.get("charges_inr")) for t in today_trades)
    today_wins = sum(1 for t in today_trades if _sf(t.get("net_pnl_inr")) > 0)
    today_losses = len(today_trades) - today_wins
    today_wr = (today_wins / len(today_trades) * 100.0) if today_trades else 0.0

    open_pos = st.get("open_positions") or []
    open_chg = sum(_sf(p.get("entry_charges_inr")) for p in open_pos)
    unr_net = sum(
        _sf(p.get("net_unrealized_inr", _sf(p.get("unrealized_inr")) - _sf(p.get("entry_charges_inr"))))
        for p in open_pos
    )
    unr_gross = sum(
        _sf(p.get("unrealized_inr", _sf(p.get("net_unrealized_inr")) + _sf(p.get("entry_charges_inr"))))
        for p in open_pos
    )
    total_today = today_net + unr_net
    open_risk = sum(_sf(p.get("open_risk_inr")) for p in open_pos)
    deployed = sum(
        _sf(p.get("entry_fill")) * int(p.get("lots") or 0) * int(p.get("lot_size") or 0)
        for p in open_pos
    )
    base_cap = float(cfg.ACCOUNT_CAPITAL_RS)
    start_cap = base_cap + prior_pnl
    cur_cap = start_cap + today_net
    today_gb = 0.0
    for t in today_trades:
        one_r = _sf(t.get("initial_opt_risk_pts")) * int(t.get("lots") or 0) * int(t.get("lot_size") or 0)
        gb = compute_trade_giveback(_sf(t.get("mfe_r")), _sf(t.get("net_r")), _sf(t.get("net_pnl_inr")), one_r)
        today_gb += _sf(gb.get("giveback_net_inr"))

    session_val = (
        "STANDBY" if st.get("market_closed")
        else ("PAUSED" if st.get("feed_paused") else ("LIVE" if st.get("ws_connected") else "OFFLINE"))
    )
    session_tone = (
        "pos" if session_val == "LIVE"
        else ("warn" if session_val in ("STANDBY", "PAUSED") else "neg")
    )

    summary = {
        "today_iso": today_iso,
        "capital_s": fmt_inr(cur_cap, signed=False),
        "free_cash_s": fmt_inr(max(0.0, cur_cap - deployed), signed=False),
        "deployed_s": fmt_inr(deployed, signed=False),
        "net_s": fmt_inr(total_today),
        "net_sign": _sign(total_today),
        "gross_s": fmt_inr(today_gross + unr_gross),
        "gross_sign": _sign(today_gross + unr_gross),
        "charges_s": fmt_inr(today_chg + open_chg, signed=False),
        "realized_s": fmt_inr(today_net),
        "realized_sign": _sign(today_net),
        "unrealized_s": fmt_inr(unr_net),
        "unrealized_sign": _sign(unr_net),
        "giveback_s": fmt_inr(today_gb, signed=False),
        "closed_count": len(today_trades),
        "wl_s": f"{today_wins}W · {today_losses}L · WR {fmt_pct(today_wr, 0)}",
        "open_count": len(open_pos),
        "open_risk_s": fmt_inr(open_risk, signed=False),
        "open_risk_warn": False,
        "loss_rem_s": "DATA COLLECTION — NO DAILY LOCKS",
        "max_loss_s": "NO LOCK",
        "policy_mode": "DATA COLLECTION — NO DAILY LOCKS",
        "session_val": session_val,
        "session_tone": session_tone,
        "token_ttl_s": _fmt_ttl(int(st.get("token_expiry_sec") or 0)),
        "ghosts_live": int(st.get("open_shadows_count") or 0),
    }


    # Formatted Open Positions
    open_rows = []
    for p in open_pos:
        net_u = _sf(p.get("net_unrealized_inr", _sf(p.get("unrealized_inr")) - _sf(p.get("entry_charges_inr"))))
        unr_r = _sf(p.get("unrealized_r"))
        ms = p.get("milestones") if isinstance(p.get("milestones"), dict) else {}
        locked = _sf(p.get("cur_locked_net_inr", ms.get("cur_locked_net_inr")))
        open_rows.append(
            {
                "trade_id": str(p.get("trade_id") or ""),
                "symbol": str(p.get("symbol") or ""),
                "contract": str(p.get("trading_symbol") or ""),
                "lane": str(p.get("lane") or "").replace("_", " "),
                "setup": str(p.get("setup_reason") or ""),
                "lots_s": f"{int(p.get('lots') or 0)}×{int(p.get('lot_size') or 0)}",
                "entry_s": f"{_sf(p.get('entry_fill')):.2f}",
                "bid_s": f"{_sf(p.get('live_bid')):.2f}",
                "sl_s": f"{_sf(p.get('current_opt_sl')):.2f}",
                "stage": str(p.get("exit_stage") or "OPEN_RISK"),
                "locked_s": fmt_inr(locked) if locked > 0 else "—",
                "mfe_s": f"+{_sf(p.get('mfe_r')):.2f}R",
                "pnl_s": fmt_inr(net_u),
                "r_s": fmt_r(unr_r),
                "sign": _sign(net_u),
                "entry_time": _fmt_hhmm(str(p.get("entry_ts") or "")),
            }
        )

    # Formatted Today's Closed Trades (newest first)
    closed_rows = []
    for t in reversed(today_trades):
        net_p = _sf(t.get("net_pnl_inr"))
        mfe_r = _sf(t.get("mfe_r"))
        net_r = _sf(t.get("net_r"))
        one_r_inr = (
            _sf(t.get("initial_opt_risk_pts"))
            * int(t.get("lots") or 0)
            * int(t.get("lot_size") or 0)
        )
        mfe_inr = max(0.0, mfe_r * one_r_inr) if one_r_inr > 0 else 0.0
        gb = compute_trade_giveback(mfe_r, net_r, net_p, one_r_inr)
        gb_inr = _sf(gb.get("giveback_net_inr"))
        gb_r = _sf(gb.get("giveback_net_r"))
        raw_tel = t.get("entry_telemetry")
        tel: dict[str, Any] = raw_tel if isinstance(raw_tel, dict) else {}
        hold_s = fmt_hold(_sf(tel.get("hold_duration_sec")) or _sf(t.get("bars_held")) * 300.0)
        closed_rows.append(
            {
                "trade_id": str(t.get("trade_id") or ""),
                "time_s": f"{_fmt_hhmm(str(t.get('entry_ts') or ''))}→{_fmt_hhmm(str(t.get('exit_ts') or ''))}",
                "symbol": str(t.get("symbol") or ""),
                "contract": str(t.get("trading_symbol") or ""),
                "setup": str(t.get("setup_reason") or ""),
                "exit_reason": str(t.get("exit_reason") or ""),
                "hold_s": hold_s,
                "mfe_s": f"+{mfe_r:.2f}R",
                "mfe_inr_s": fmt_inr(mfe_inr, signed=True),
                "chg_s": fmt_inr(_sf(t.get("charges_inr")), signed=False),
                "net_s": fmt_inr(net_p),
                "r_s": fmt_r(net_r),
                "sign": _sign(net_p),
                "gb_s": fmt_inr(gb_inr, signed=False),
                "gb_r_s": f"{gb_r:.2f}R",
                "gb_amb": gb_inr >= 0.5,
            }
        )

    # Compact 3-Lane Control Strip
    lane_status = st.get("lane_status") or {}
    lanes = []
    for lk, label in (("MCX_CRUDE", "MCX Crude"), ("MCX_NATGAS", "MCX NatGas"), ("NSE_STOCKS", "NSE Stocks")):
        raw_ls = lane_status.get(lk)
        ls: dict[str, Any] = raw_ls if isinstance(raw_ls, dict) else {}
        dpnl = _sf(ls.get("day_pnl_inr"))
        paused = bool(ls.get("manual_paused", False))
        locked_rsn = str(ls.get("lock_reason") or "")
        lanes.append(
            {
                "key": lk,
                "label": label,
                "pnl_s": fmt_inr(dpnl),
                "pnl_sign": _sign(dpnl),
                "trades_s": f"{int(ls.get('trades_today') or 0)} trades",
                "paused": paused,
                "status": "PAUSED" if paused else (locked_rsn or "ACTIVE"),
                "status_tone": "warn" if paused else ("neg" if locked_rsn else "pos"),
            }
        )
    active_lanes = sum(1 for ln in lanes if (not ln["paused"]) and ln["status"] == "ACTIVE")
    summary["lanes_summary_s"] = f"{active_lanes}/{len(lanes)} Active"
    summary["lanes_summary_tone"] = "pos" if active_lanes == len(lanes) else "warn"

    # Compact Live Instrument Tape
    paused_syms = {str(s).upper() for s in getattr(cfg, "PAUSED_SYMBOLS", ())}
    tape = []
    for r in st.get("radar") or []:
        sym_u = str(r.get("symbol") or "").upper()
        ltp = _sf(r.get("ltp"))
        chg = r.get("chg_pct")
        adx = _sf(r.get("adx14"))
        ex_open = (
            bool(r.get("exchange_open"))
            if r.get("exchange_open") is not None
            else (not bool(st.get("market_closed")))
        )
        mv_read = build_tape_movement_read(r, exchange_open=ex_open)
        opt_u = dict(r)
        opt_u["exchange_open"] = ex_open
        opt_read = build_option_positioning_read(r.get("opt_pos"), underlying=opt_u)
        if sym_u in paused_syms and not bool(r.get("has_open_pos")):
            prox = "Paused"
            tone = "warn"
        else:
            prox = str(r.get("gate_proximity") or "Standby")
            tone = (
                "pos" if prox.startswith(("In trade", "Ready"))
                else ("warn" if prox.startswith(("Lane", "Cooldown", "EIA", "F&O", "Daily", "Paused")) else "neu")
            )
        tape.append(
            {
                "symbol": sym_u,
                "lane": str(r.get("lane") or "").replace("MCX_", "").replace("NSE_", ""),
                "ltp_s": f"{ltp:,.2f}" if ltp > 0 else "—",
                "chg_s": fmt_pct(_sf(chg), 2, signed=True) if chg is not None else "—",
                "chg_sign": _sign(_sf(chg), 0.01) if chg is not None else 0,
                "bias": f"{r.get('ema_bias') or 'FLAT'} / {r.get('vwap_bias') or 'FLAT'}",
                "adx_s": f"{adx:.0f}" if adx > 0 else "—",
                "mv_ready": mv_read["ready"],
                "mv_mom_s": mv_read["mom_s"],
                "mv_mom_sign": mv_read["mom_sign"],
                "mv_meta_s": mv_read["meta_s"],
                "mv_sub_s": mv_read["sub_s"],
                "mv_sub_tone": mv_read["sub_tone"],
                "mv_title_s": mv_read["title_s"],
                "opt_ready": opt_read["ready"],
                "opt_state": opt_read["state"],
                "opt_verdict_s": opt_read["verdict_s"],
                "opt_score_s": opt_read["score_s"],
                "opt_reason_s": opt_read["reason_s"],
                "opt_day_s": opt_read["day_s"],
                "opt_title_s": opt_read["title_s"],
                "opt_tone": opt_read["tone"],
                "status": prox,
                "tone": tone,
                "in_trade": bool(r.get("has_open_pos")),
            }
        )

    # Compact Tickers
    tickers = []
    for tk in st.get("tickers") or []:
        ltp = _sf(tk.get("ltp"))
        chg = tk.get("chg_pct")
        tickers.append(
            {
                "label": str(tk.get("label") or tk.get("symbol") or ""),
                "ltp_s": f"{ltp:,.2f}" if ltp > 0 else "—",
                "chg_s": fmt_pct(_sf(chg), 2, signed=True) if chg is not None else "",
                "sign": _sign(_sf(chg), 0.01) if chg is not None else 0,
            }
        )

    # Attention Rail (empty when healthy; surfaces only actionable operational warnings)
    attention: list[dict[str, str]] = []
    if not st.get("market_closed") and not st.get("feed_paused") and not st.get("ws_connected"):
        attention.append(
            {
                "tag": "FEED OFFLINE",
                "tone": "neg",
                "text": "Market is open but Upstox WebSocket is disconnected — check Logs or Restart.",
            }
        )
    tok_sec = int(st.get("token_expiry_sec") or 0)
    if 0 < tok_sec < 7200:
        attention.append(
            {
                "tag": "TOKEN LOW",
                "tone": "warn",
                "text": f"Upstox access token expires in {_fmt_ttl(tok_sec)} — refresh before next session.",
            }
        )
    elif tok_sec <= 0 and not st.get("market_closed"):
        attention.append(
            {
                "tag": "TOKEN EXPIRED",
                "tone": "neg",
                "text": "Upstox access token has expired — refresh token and restart daemon.",
            }
        )

    for p in open_pos:
        mfe_v = _sf(p.get("mfe_r"))
        ms = p.get("milestones") if isinstance(p.get("milestones"), dict) else {}
        locked_v = _sf(p.get("cur_locked_net_inr", ms.get("cur_locked_net_inr")))
        if mfe_v >= 1.0 and locked_v <= 0:
            attention.append(
                {
                    "tag": "UNLOCKED RUNNER",
                    "tone": "warn",
                    "text": f"{p.get('trading_symbol') or p.get('symbol')} reached +{mfe_v:.2f}R MFE with ₹0 locked — monitor SL.",
                }
            )

    return {
        "today_iso": today_iso,
        "summary": summary,
        "attention": attention,
        "lanes": lanes,
        "open_positions": open_rows,
        "today_closed": closed_rows,
        "tape": tape,
        "tickers": tickers,
    }


@dataclass
class _DashboardCtx:
    app: Flask
    state_provider: Callable[[], dict[str, Any]]
    rdir: Path
    boot_mtimes: dict[str, float]
    boot_ts: float
    csrf_token: str
    restart_handler: Callable[[], None] | None
    lane_pause_handler: Callable[[str, bool], dict[str, Any]] | None
    flatten_handler: Callable[[str, str], dict[str, Any]] | None
    flatten_all_handler: Callable[[str], dict[str, Any]] | None
    state_lock: threading.RLock | None = None
    cache_lock: threading.Lock = field(default_factory=threading.Lock)
    build_lock: threading.Lock = field(default_factory=threading.Lock)
    sse_lock: threading.Lock = field(default_factory=threading.Lock)
    update_cond: threading.Condition = field(default_factory=threading.Condition)
    update_seq: int = 0
    sse_clients: int = 0
    max_sse_clients: int = 16
    state_cache: dict[str, Any] = field(default_factory=lambda: {"ts": 0.0, "data": None})
    meta_cache: dict[str, Any] = field(default_factory=lambda: {"ts": 0.0, "code_changes": None})

    def build_full_state(self, force: bool = False) -> dict[str, Any]:
        now_m = time.monotonic()
        with self.cache_lock:
            cached = self.state_cache["data"]
            ttl = STATE_CACHE_TTL_IDLE_SEC if (isinstance(cached, dict) and cached.get("market_closed")) else STATE_CACHE_TTL_LIVE_SEC
            if (not force) and cached is not None and (now_m - self.state_cache["ts"] < ttl):
                return cached
        with self.build_lock:
            now_m = time.monotonic()
            with self.cache_lock:
                cached = self.state_cache["data"]
                ttl = STATE_CACHE_TTL_IDLE_SEC if (isinstance(cached, dict) and cached.get("market_closed")) else STATE_CACHE_TTL_LIVE_SEC
                if (not force) and cached is not None and (now_m - self.state_cache["ts"] < ttl):
                    return cached
            now_ist = clock.now_ist()
            st = dict(self.state_provider())
            if st.get("open_positions") is None:
                st["open_positions"] = _load_open_positions_from_file(self.rdir)
            if not st.get("lane_status"):
                st["lane_status"] = _build_lane_status_from_trades(
                    self.rdir, now_ist, st.get("open_positions") or []
                )
            st.setdefault("token_expiry_sec", int(clock.seconds_until_token_expiry(now_ist)))
            is_closed = bool(st.get("market_closed", False))
            meta_ttl = SLOW_META_TTL_IDLE_SEC if is_closed else SLOW_META_TTL_LIVE_SEC
            if force or self.meta_cache["code_changes"] is None or (now_m - self.meta_cache["ts"] >= meta_ttl):
                self.meta_cache["code_changes"] = _detect_code_changes(self.boot_mtimes, PKG_DIR)
                self.meta_cache["ts"] = now_m
            st.update(self.meta_cache["code_changes"])
            st["pid"] = os.getpid()
            st["boot_ts"] = self.boot_ts
            st["restart_supported"] = self.restart_handler is not None
            st["controls_supported"] = self.lane_pause_handler is not None
            st["live_view"] = _build_live_view(st, self.rdir, now_ist)
            sanitized = _sanitize_json(st)
            with self.cache_lock:
                self.state_cache["ts"] = time.monotonic()
                self.state_cache["data"] = sanitized
            return sanitized

    def notify_update(self) -> None:
        with self.cache_lock:
            self.state_cache["ts"] = 0.0
        with self.update_cond:
            self.update_seq += 1
            self.update_cond.notify_all()

    def invalidate_state_cache(self) -> None:
        with self.cache_lock:
            self.state_cache["ts"] = 0.0
            self.meta_cache["ts"] = 0.0
        with self.update_cond:
            self.update_seq += 1
            self.update_cond.notify_all()


def _route_index(ctx: _DashboardCtx):
    html = render_template(
        "mcx_dashboard.html",
        boot_ts=ctx.boot_ts,
        csrf_token=ctx.csrf_token,
        strategy_version=cfg.STRATEGY_VERSION,
        checkpoint=cfg.STRATEGY_CHECKPOINT,
        shadow_variants=list(cfg.SHADOW_VARIANTS.keys()),
    )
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
            "open_positions": len(st.get("open_positions") or []),
            "open_shadows": int(st.get("open_shadows_count", 0)),
            "parse_errors": get_parse_errors(),
        }
    )
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resp


def _route_api_state(ctx: _DashboardCtx):
    return jsonify(ctx.build_full_state(force=True))


def _route_api_stream(ctx: _DashboardCtx):
    with ctx.sse_lock:
        if ctx.sse_clients >= ctx.max_sse_clients:
            return jsonify({"ok": False, "error": "Too many SSE streams"}), 503
        ctx.sse_clients += 1

    def event_stream():
        last_seq = ctx.update_seq
        try:
            yield "retry: 2000\n\n"
            while True:
                is_closed = False
                t0 = time.monotonic()
                try:
                    obj = ctx.build_full_state()
                    is_closed = bool(obj.get("market_closed", False))
                    yield f"data: {json.dumps(obj, allow_nan=False, default=str)}\n\n"
                except (OSError, RuntimeError, ValueError, TypeError, KeyError) as exc:
                    log.debug("SSE build warning: %s", exc)
                if is_closed:
                    with ctx.update_cond:
                        if ctx.update_seq == last_seq:
                            ctx.update_cond.wait(timeout=SSE_IDLE_INTERVAL_SEC)
                        last_seq = ctx.update_seq
                else:
                    rem = SSE_LIVE_MIN_PUSH_GAP_SEC - (time.monotonic() - t0)
                    if rem > 0:
                        time.sleep(rem)
                    max_rem = max(0.05, SSE_LIVE_INTERVAL_SEC - (time.monotonic() - t0))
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


def _route_api_forensics(ctx: _DashboardCtx):
    payload = build_forensics_payload(
        _read_jsonl_all,
        ctx.rdir,
        scope=request.args.get("scope", "all"),
        lane=request.args.get("lane", "ALL"),
        symbol=request.args.get("symbol", "ALL"),
        variant=request.args.get("variant", "LIVE"),
        checkpoint=request.args.get("checkpoint", "ALL"),
        bucket=request.args.get("bucket", "session"),
        exclude_setups=request.args.get("exclude_setups", ""),
        exclude_symbols=request.args.get("exclude_symbols", ""),
        exclude_slots=request.args.get("exclude_slots", ""),
    )
    return jsonify(_sanitize_json(payload))


def _phase3_verdict_tone(verdict: str) -> str:
    v = str(verdict or "").upper()
    if v == "PASS_PROMOTE":
        return "pos"
    if v == "KILL":
        return "neg"
    if v == "HOLD_MARGINAL":
        return "warn"
    return "neu"


def _format_phase3_gate_row(key: str, ev: dict[str, Any]) -> dict[str, Any]:
    parts = str(key).split("|", 1)
    head = parts[0] if parts else str(key)
    setup = parts[1] if len(parts) > 1 else ""
    n = int(ev.get("n") or 0)
    min_n = int(ev.get("min_n") or 0)
    wins = int(ev.get("wins") or 0)
    losses = max(0, n - wins)
    net_inr = _sf(ev.get("net_pnl_inr"))
    slip15_inr = _sf(ev.get("slippage_1_5x_net_inr"))
    slip15_r = _sf(ev.get("slippage_1_5x_mean_r"))
    fee_drag_raw = ev.get("fee_drag_pct")
    top1_raw = ev.get("top1_share_pct")
    ex_top2_raw = ev.get("ex_top2_net_inr")
    raw_boot = ev.get("bootstrap")
    boot: dict[str, Any] = raw_boot if isinstance(raw_boot, dict) else {}
    boot_prob_raw = boot.get("prob_pos_pct")
    h1_raw = ev.get("h1_mean_r")
    h2_raw = ev.get("h2_mean_r")
    verdict = str(ev.get("verdict") or "HOLD_INSUFFICIENT_SAMPLE")
    reasons = ev.get("kill_reasons") or []
    return {
        "group": str(key),
        "head": head.replace("_", " "),
        "setup": setup,
        "n": n,
        "progress_s": f"{n}/{min_n}",
        "wl_s": f"{n} ({wins}W·{losses}L)",
        "wr_s": fmt_pct(_sf(ev.get("win_rate_pct")), 1) if n > 0 else "—",
        "net_s": fmt_inr(net_inr) if n > 0 else "—",
        "net_sign": _sign(net_inr),
        "slip15_net_s": fmt_inr(slip15_inr) if n > 0 else "—",
        "slip15_sign": _sign(slip15_inr),
        "slip15_r_s": fmt_r(slip15_r) if n > 0 else "—",
        "fee_drag_s": fmt_pct(_sf(fee_drag_raw), 1) if (n > 0 and fee_drag_raw is not None) else "—",
        "top1_s": fmt_pct(_sf(top1_raw), 1) if (n > 0 and top1_raw is not None) else "—",
        "ex_top2_s": fmt_inr(_sf(ex_top2_raw)) if (n > 0 and ex_top2_raw is not None) else "—",
        "ex_top2_sign": _sign(_sf(ex_top2_raw)) if (n > 0 and ex_top2_raw is not None) else 0,
        "half_split_s": (
            f"{_sf(h1_raw):+.2f}R / {_sf(h2_raw):+.2f}R"
            if (h1_raw is not None and h2_raw is not None)
            else "—"
        ),
        "half_split_ok": bool(ev.get("half_split_pass")),
        "prob_pos_s": fmt_pct(_sf(boot_prob_raw), 0) if (n > 0 and boot_prob_raw is not None) else "—",
        "verdict": verdict,
        "verdict_tone": _phase3_verdict_tone(verdict),
        "reasons_s": ", ".join(str(r) for r in reasons) if reasons else "—",
    }


def _normalize_micro_setup(setup_reason: Any, tag: Any) -> str:
    sr = str(setup_reason or "").strip()
    if sr:
        return sr
    raw = str(tag or "").strip()
    if raw.upper().startswith("MICRO:"):
        raw = raw[6:]
    for suffix in (":CE", ":PE"):
        if raw.upper().endswith(suffix):
            raw = raw[:-3]
            break
    return raw


def _load_open_micro_shadows(rdir: Path) -> list[dict[str, Any]]:
    path = rdir / "open_shadow_micro.json"
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        log.debug("Failed to read open_shadow_micro.json: %s", exc)
        return []
    positions = raw.get("positions") if isinstance(raw, dict) else []
    if not isinstance(positions, list):
        return []
    rows: list[dict[str, Any]] = []
    for p in positions:
        if not isinstance(p, dict):
            continue
        raw_c = p.get("contract")
        c: dict[str, Any] = raw_c if isinstance(raw_c, dict) else {}
        lots = max(1, int(p.get("lots") or 1))
        lot_size = max(1, int(c.get("lot_size") or 1))
        units = lots * lot_size
        entry_fill = _sf(p.get("entry_fill"))
        live_bid = _sf(p.get("last_live_bid"), entry_fill)
        entry_chg = _sf(p.get("entry_charges_inr"))
        opt_risk = _sf(p.get("opt_risk_pts"))
        net_unr = round((live_bid - entry_fill) * units - entry_chg, 2)
        one_r = opt_risk * units
        unr_r = round(net_unr / one_r, 2) if one_r > 0 else 0.0
        rows.append(
            {
                "shadow_id": str(p.get("shadow_id") or ""),
                "symbol": str(p.get("symbol") or ""),
                "contract": str(c.get("trading_symbol") or p.get("symbol") or ""),
                "lane": str(p.get("lane") or "").replace("_", " "),
                "setup": _normalize_micro_setup(p.get("setup_reason"), p.get("tag")),
                "side": str(c.get("side") or ""),
                "lots_s": f"{lots}×{lot_size}",
                "entry_time": _fmt_hhmm(str(p.get("entry_ts") or "")),
                "entry_s": f"{entry_fill:.2f}",
                "bid_s": f"{live_bid:.2f}",
                "sl_s": f"{_sf(p.get('current_opt_sl')):.2f}",
                "stage": str(p.get("exit_stage") or "OPEN_RISK"),
                "mfe_s": f"+{_sf(p.get('mfe_r')):.2f}R",
                "mae_s": f"{_sf(p.get('mae_r')):+.2f}R",
                "net_unr_val": net_unr,
                "pnl_s": fmt_inr(net_unr),
                "r_s": fmt_r(unr_r),
                "sign": _sign(net_unr),
            }
        )
    return rows


def _build_v5_micro_shadow_payload(rdir: Path, scope: str = "all") -> dict[str, Any]:
    """Read-only Dumb-Glass payload for V5.1 MicroEngine Shadow Trades & Phase 3 Gates."""
    sc = str(scope or "all").strip().lower()
    now_ist = clock.now_ist()
    since: str | None = None
    if sc == "today":
        since = now_ist.date().isoformat()
    elif sc == "7d":
        since = (now_ist.date() - timedelta(days=6)).isoformat()
    else:
        sc = "all"

    rep = run_phase3_evaluation(
        rdir,
        since=since,
        compare_baseline=True,
        replay_ticks=False,
        write_ledger=False,
    )
    open_rows = _load_open_micro_shadows(rdir)
    open_unr_total = round(sum(_sf(r.get("net_unr_val")) for r in open_rows), 2)
    for r in open_rows:
        r.pop("net_unr_val", None)

    verdict_order = {
        "PASS_PROMOTE": 0,
        "HOLD_MARGINAL": 1,
        "HOLD_INSUFFICIENT_SAMPLE": 2,
        "KILL": 3,
    }
    lane_gates = [
        _format_phase3_gate_row(k, v)
        for k, v in (rep.get("lane_cartridge_gates") or {}).items()
        if isinstance(v, dict)
    ]
    lane_gates.sort(key=lambda r: (verdict_order.get(r["verdict"], 9), -int(r["n"]), r["group"]))

    symbol_vetoes = [
        _format_phase3_gate_row(k, v)
        for k, v in (rep.get("symbol_cartridge_veto") or {}).items()
        if isinstance(v, dict)
    ]
    symbol_vetoes.sort(key=lambda r: (verdict_order.get(r["verdict"], 9), -int(r["n"]), r["group"]))

    raw_closed = []
    for r in _read_jsonl_all(rdir / "shadow_micro_trades.jsonl"):
        if str(r.get("exit_mark_source") or "").upper() == "STALE_LAST_KNOWN":
            continue
        raw_nr = r.get("net_r")
        raw_np = r.get("net_pnl_inr")
        if raw_nr is None or raw_np is None:
            continue
        try:
            nr_f = float(raw_nr)
            np_f = float(raw_np)
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(nr_f) and math.isfinite(np_f)):
            continue
        if since and str(r.get("exit_ts") or r.get("entry_ts") or "")[:10] < since:
            continue
        raw_closed.append(r)
    raw_closed.sort(key=lambda r: str(r.get("exit_ts") or r.get("entry_ts") or ""), reverse=True)
    recent_closed: list[dict[str, Any]] = []
    for t in raw_closed[:25]:
        net_p = _sf(t.get("net_pnl_inr"))
        recent_closed.append(
            {
                "shadow_id": str(t.get("shadow_id") or ""),
                "date_s": str(t.get("exit_ts") or t.get("entry_ts") or "")[:10],
                "time_s": f"{_fmt_hhmm(str(t.get('entry_ts') or ''))}→{_fmt_hhmm(str(t.get('exit_ts') or ''))}",
                "symbol": str(t.get("symbol") or ""),
                "contract": str(t.get("trading_symbol") or t.get("symbol") or ""),
                "lane": str(t.get("lane") or "").replace("_", " "),
                "setup": _normalize_micro_setup(t.get("setup_reason"), t.get("tag")),
                "exit_reason": str(t.get("exit_reason") or ""),
                "mfe_s": f"+{_sf(t.get('mfe_r')):.2f}R",
                "chg_s": fmt_inr(_sf(t.get("charges_inr")), signed=False),
                "net_s": fmt_inr(net_p),
                "r_s": fmt_r(_sf(t.get("net_r"))),
                "sign": _sign(net_p),
            }
        )

    raw_bc = rep.get("baseline_comparison")
    bc: dict[str, Any] = raw_bc if isinstance(raw_bc, dict) else {}
    raw_micro = bc.get("micro_all")
    micro_all: dict[str, Any] = raw_micro if isinstance(raw_micro, dict) else {}
    raw_base = bc.get("baseline_all")
    base_all: dict[str, Any] = raw_base if isinstance(raw_base, dict) else {}

    m_n = int(micro_all.get("n") or 0)
    m_wins = int(micro_all.get("wins") or 0)
    m_losses = max(0, m_n - m_wins)
    m_net = _sf(micro_all.get("net_pnl_inr"))
    raw_m_boot = micro_all.get("bootstrap")
    m_boot: dict[str, Any] = raw_m_boot if isinstance(raw_m_boot, dict) else {}
    m_mean_r = _sf(m_boot.get("mean_r"))
    m_fee = _sf(micro_all.get("fee_drag_pct"))

    b_n = int(base_all.get("n") or 0)
    b_net = _sf(base_all.get("net_pnl_inr"))
    raw_b_boot = base_all.get("bootstrap")
    b_boot: dict[str, Any] = raw_b_boot if isinstance(raw_b_boot, dict) else {}
    b_mean_r = _sf(b_boot.get("mean_r"))

    pass_cnt = sum(1 for r in lane_gates if r["verdict"] == "PASS_PROMOTE")
    kill_cnt = sum(1 for r in lane_gates if r["verdict"] == "KILL")
    if pass_cnt > 0:
        ov_label, ov_tone = f"{pass_cnt} LANE READY", "pos"
    elif kill_cnt > 0:
        ov_label, ov_tone = f"{kill_cnt} KILL TRIGGERED", "neg"
    else:
        ov_label, ov_tone = "COLLECTING SAMPLE", "warn"

    return {
        "ok": True,
        "summary": {
            "scope": sc,
            "since": since or "ALL",
            "generated_at": str(rep.get("generated_at") or now_ist.isoformat()),
            "open_count": len(open_rows),
            "open_unr_s": fmt_inr(open_unr_total),
            "open_unr_sign": _sign(open_unr_total),
            "closed_count": m_n,
            "micro_wl_s": f"{m_n} ({m_wins}W·{m_losses}L)",
            "micro_wr_s": fmt_pct(_sf(micro_all.get("win_rate_pct")), 1) if m_n > 0 else "—",
            "micro_net_s": fmt_inr(m_net) if m_n > 0 else "₹0",
            "micro_net_sign": _sign(m_net),
            "micro_mean_r_s": fmt_r(m_mean_r) if m_n > 0 else "—",
            "micro_fee_drag_s": fmt_pct(m_fee, 1) if m_n > 0 else "—",
            "base_n": b_n,
            "base_net_s": fmt_inr(b_net) if b_n > 0 else "₹0",
            "base_net_sign": _sign(b_net),
            "base_mean_r_s": fmt_r(b_mean_r) if b_n > 0 else "—",
            "pass_lanes": pass_cnt,
            "kill_lanes": kill_cnt,
            "total_lanes": len(lane_gates),
            "verdict_label": ov_label,
            "verdict_tone": ov_tone,
        },
        "open_positions": open_rows,
        "lane_gates": lane_gates,
        "symbol_vetoes": symbol_vetoes,
        "recent_closed": recent_closed,
    }


def _route_api_v5_micro_shadow(ctx: _DashboardCtx):
    payload = _build_v5_micro_shadow_payload(
        ctx.rdir,
        scope=request.args.get("scope", "all"),
    )
    return jsonify(_sanitize_json(payload))


def _route_api_instrument_lab(ctx: _DashboardCtx):
    payload = build_instrument_lab_payload(
        _read_jsonl_all,
        ctx.rdir,
        symbol=request.args.get("symbol", "CRUDEOIL"),
    )
    return jsonify(_sanitize_json(payload))


def _route_api_instrument_lab_apply(ctx: _DashboardCtx):
    err = _check_csrf(ctx.csrf_token)
    if err:
        return jsonify(err[0]), err[1]
    body = request.get_json(silent=True) or {}
    action = str(body.get("action") or "").strip()
    symbol = str(body.get("symbol") or "CRUDEOIL").strip().upper()
    lock = ctx.state_lock
    if lock is not None:
        with lock:
            res = apply_instrument_lab_action(action, body)
    else:
        res = apply_instrument_lab_action(action, body)
    if not res.get("ok"):
        return jsonify(_sanitize_json(res)), 400
    try:
        ctx.boot_mtimes["trading_params.py"] = (PKG_DIR / "trading_params.py").stat().st_mtime
    except OSError as exc:
        log.debug("Failed refreshing trading_params.py boot mtime: %s", exc)
    ctx.invalidate_state_cache()
    res["lab"] = build_instrument_lab_payload(
        _read_jsonl_all,
        ctx.rdir,
        symbol=symbol,
    )
    return jsonify(_sanitize_json(res))



def _route_api_trade_detail(ctx: _DashboardCtx, trade_id: str):
    all_rows = _read_jsonl_all(ctx.rdir / "trades.jsonl")
    trade = next((t for t in all_rows if str(t.get("trade_id")) == trade_id), None)
    if trade is None:
        return jsonify({"ok": False, "error": "Trade not found"}), 404
    shadow_row = next(
        (s for s in _read_jsonl_all(ctx.rdir / "shadow_trades.jsonl") if str(s.get("trade_id")) == trade_id),
        None,
    )
    raw_vars = (shadow_row or {}).get("variants") or {}
    variants_fmt = []
    for vk, vd in raw_vars.items():
        if isinstance(vd, dict):
            vn = _sf(vd.get("net_pnl_inr"))
            variants_fmt.append(
                {
                    "name": vk,
                    "exit_reason": str(vd.get("exit_reason") or ""),
                    "net_s": fmt_inr(vn),
                    "sign": _sign(vn),
                    "r_s": fmt_r(_sf(vd.get("net_r"))),
                }
            )
    lots = int(trade.get("lots") or 0)
    lot_size = int(trade.get("lot_size") or 0)
    one_r = _sf(trade.get("initial_opt_risk_pts")) * lots * lot_size
    gb = compute_trade_giveback(
        _sf(trade.get("mfe_r")), _sf(trade.get("net_r")), _sf(trade.get("net_pnl_inr")), one_r
    )
    raw_tel = trade.get("entry_telemetry")
    tel: dict[str, Any] = raw_tel if isinstance(raw_tel, dict) else {}
    return jsonify(
        _sanitize_json(
            {
                "ok": True,
                "trade": {
                    "trade_id": trade_id,
                    "symbol": str(trade.get("symbol") or ""),
                    "contract": str(trade.get("trading_symbol") or ""),
                    "lane": str(trade.get("lane") or ""),
                    "setup": str(trade.get("setup_reason") or ""),
                    "checkpoint": str(trade.get("checkpoint") or ""),
                    "entry_ts": str(trade.get("entry_ts") or ""),
                    "exit_ts": str(trade.get("exit_ts") or ""),
                    "entry_fill": f"{_sf(trade.get('entry_fill')):.2f}",
                    "exit_fill": f"{_sf(trade.get('exit_fill')):.2f}",
                    "exit_reason": str(trade.get("exit_reason") or ""),
                    "gross_s": fmt_inr(_sf(trade.get("gross_pnl_inr"))),
                    "chg_s": fmt_inr(_sf(trade.get("charges_inr")), signed=False),
                    "net_s": fmt_inr(_sf(trade.get("net_pnl_inr"))),
                    "net_sign": _sign(_sf(trade.get("net_pnl_inr"))),
                    "r_s": fmt_r(_sf(trade.get("net_r"))),
                    "mfe_mae_s": f"+{_sf(trade.get('mfe_r')):.2f}R / {_sf(trade.get('mae_r')):+.2f}R",
                    "gb_s": fmt_inr(_sf(gb.get("giveback_net_inr")), signed=False),
                    "spread_s": fmt_pct(_sf(tel.get("entry_spread_pct")), 2) if tel.get("entry_spread_pct") is not None else "—",
                    "ofi_s": f"{_sf(tel.get('opt_ofi_z')):+.2f}" if tel.get("opt_ofi_z") is not None else "—",
                    "adx_s": f"{_sf(tel.get('u_adx14')):.1f}" if tel.get("u_adx14") is not None else "—",
                },
                "variants": variants_fmt,
            }
        )
    )


def _route_api_logs(ctx: _DashboardCtx):
    log_path = Path.home() / "Library" / "Logs" / "mcx-desk" / "mcx_daemon.log"
    lines: list[str] = []
    if log_path.is_file():
        try:
            with log_path.open("rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - 65536), os.SEEK_SET)
                tail_bytes = fh.read()
            lines = tail_bytes.decode("utf-8", errors="replace").splitlines()[-60:]
        except OSError as exc:
            log.debug("Failed reading daemon log tail %s: %s", log_path, exc)
            lines = []
    return jsonify(
        _sanitize_json(
            {
                "alerts": _read_deduped_alerts_tail(ctx.rdir / "daemon_alerts.jsonl", 20),
                "log_tail": lines,
            }
        )
    )


def _route_api_restart(ctx: _DashboardCtx):
    if ctx.restart_handler is None:
        return jsonify({"ok": False, "error": "Restart handler not configured"}), 501
    err = _check_csrf(ctx.csrf_token)
    if err:
        return jsonify(err[0]), err[1]
    handler = ctx.restart_handler

    def _delayed_restart() -> None:
        time.sleep(0.35)
        handler()

    threading.Thread(target=_delayed_restart, daemon=True).start()
    return jsonify({"ok": True, "restarting": True, "boot_ts": ctx.boot_ts})


def _route_api_lane_pause(ctx: _DashboardCtx):
    if ctx.lane_pause_handler is None:
        return jsonify({"ok": False, "error": "Lane control unavailable in standalone mode"}), 501
    err = _check_csrf(ctx.csrf_token)
    if err:
        return jsonify(err[0]), err[1]
    body = request.get_json(silent=True) or {}
    res = ctx.lane_pause_handler(str(body.get("lane", "")), bool(body.get("paused", False)))
    ctx.invalidate_state_cache()
    return jsonify(res), (200 if res.get("ok") else 400)


def _route_api_position_flatten(ctx: _DashboardCtx):
    if ctx.flatten_handler is None:
        return jsonify({"ok": False, "error": "Flatten unavailable in standalone mode"}), 501
    err = _check_csrf(ctx.csrf_token)
    if err:
        return jsonify(err[0]), err[1]
    body = request.get_json(silent=True) or {}
    res = ctx.flatten_handler(str(body.get("trade_id", "")), "EXIT_MANUAL")
    ctx.invalidate_state_cache()
    return jsonify(res), (200 if res.get("ok") else 400)


def _route_api_positions_flatten_all(ctx: _DashboardCtx):
    if ctx.flatten_all_handler is None:
        return jsonify({"ok": False, "error": "Flatten All unavailable in standalone mode"}), 501
    err = _check_csrf(ctx.csrf_token)
    if err:
        return jsonify(err[0]), err[1]
    res = ctx.flatten_all_handler("EXIT_MANUAL_ALL")
    ctx.invalidate_state_cache()
    return jsonify(res)


def create_app(
    state_provider: Callable[[], dict[str, Any]],
    reports_dir: Path | None = None,
    restart_handler: Callable[[], None] | None = None,
    lane_pause_handler: Callable[[str, bool], dict[str, Any]] | None = None,
    flatten_handler: Callable[[str, str], dict[str, Any]] | None = None,
    flatten_all_handler: Callable[[str], dict[str, Any]] | None = None,
    state_lock: threading.RLock | None = None,
) -> Flask:
    """Creates the local Flask 3-tab Dumb-Glass Live Desk, Forensics & Instrument Lab app."""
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
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; object-src 'none'",
        )
        if request.path.startswith("/static/") or (
            request.path.startswith("/api/") and request.path != "/api/stream"
        ):
            resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        return resp

    ctx = _DashboardCtx(
        app=app,
        state_provider=state_provider,
        rdir=Path(reports_dir) if reports_dir is not None else cfg.REPORTS_DIR,
        boot_mtimes=_snapshot_code_mtimes(PKG_DIR),
        boot_ts=round(time.time(), 3),
        csrf_token=secrets.token_urlsafe(32),
        restart_handler=restart_handler,
        lane_pause_handler=lane_pause_handler,
        flatten_handler=flatten_handler,
        flatten_all_handler=flatten_all_handler,
        state_lock=state_lock,
    )

    for path, ep, fn in (
        ("/", "index", _route_index),
        ("/health", "health", _route_health),
        ("/api/state", "api_state", _route_api_state),
        ("/api/stream", "api_stream", _route_api_stream),
        ("/api/forensics", "api_forensics", _route_api_forensics),
        ("/api/v5_micro_shadow", "api_v5_micro_shadow", _route_api_v5_micro_shadow),
        ("/api/instrument_lab", "api_instrument_lab", _route_api_instrument_lab),
        ("/api/logs", "api_logs", _route_api_logs),
    ):
        app.add_url_rule(path, endpoint=ep, view_func=lambda _f=fn: _f(ctx), methods=["GET"])

    app.add_url_rule(
        "/favicon.ico",
        endpoint="favicon",
        view_func=lambda: ("", 204),
        methods=["GET"],
    )

    app.add_url_rule(
        "/api/trade/<trade_id>",
        endpoint="api_trade_detail",
        view_func=lambda trade_id: _route_api_trade_detail(ctx, trade_id),
        methods=["GET"],
    )

    for path, ep, fn in (
        ("/api/restart", "api_restart", _route_api_restart),
        ("/api/lane/pause", "api_lane_pause", _route_api_lane_pause),
        ("/api/position/flatten", "api_position_flatten", _route_api_position_flatten),
        ("/api/positions/flatten_all", "api_positions_flatten_all", _route_api_positions_flatten_all),
        ("/api/instrument_lab/apply", "api_instrument_lab_apply", _route_api_instrument_lab_apply),
    ):
        app.add_url_rule(path, endpoint=ep, view_func=lambda _f=fn: _f(ctx), methods=["POST"])

    app_any = cast(Any, app)
    app_any.notify_live_update = ctx.notify_update
    app_any.dashboard_ctx = ctx
    return app


def _standalone_state_provider(rdir: Path | None = None) -> dict[str, Any]:
    now_ist = clock.now_ist()
    hm = clock.hhmm(now_ist)
    market_closed = (now_ist.weekday() >= 5) or not (855 <= hm <= 2355)
    target_rdir = rdir or cfg.REPORTS_DIR
    open_pos = _load_open_positions_from_file(target_rdir)
    lane_status = _build_lane_status_from_trades(target_rdir, now_ist, open_pos)
    radar = [
        default_radar_row("CRUDEOIL", "CRUDEOIL", "MCX_CRUDE", "MCX_FO", cfg.get_symbol_profile("CRUDEOIL", "CRUDEOIL").signal_timeframe_min, "Standby"),
        default_radar_row("NATGASMINI", "NATGASMINI", "MCX_NATGAS", "MCX_FO", cfg.get_symbol_profile("NATGASMINI", "NATGASMINI").signal_timeframe_min, "Standby"),
    ] + [
        default_radar_row(s, "NSE_STOCK", "NSE_STOCKS", "NSE_FO", cfg.get_symbol_profile(s, "NSE_STOCK").signal_timeframe_min, "Standby")
        for s in cfg.STOCK_UNIVERSE
    ]
    return {
        "server_ts": now_ist.isoformat(),
        "strategy_version": cfg.STRATEGY_VERSION,
        "checkpoint": cfg.STRATEGY_CHECKPOINT,
        "market_closed": market_closed,
        "ws_connected": False,
        "feed_state": "MARKET_CLOSED" if market_closed else "DISCONNECTED",
        "feed_paused": False,
        "token_expiry_sec": int(clock.seconds_until_token_expiry(now_ist)),
        "tickers": [
            default_ticker_row("CRUDEOIL", "CRUDE", "MCX_FO"),
            default_ticker_row("NATGASMINI", "NATGAS", "MCX_FO"),
            default_ticker_row("NIFTY 50", "NIFTY", "NSE_INDEX"),
        ],
        "radar": radar,
        **build_state_snapshot_tail(open_pos, [], lane_status, cfg),
    }


def _standalone_restart() -> None:
    old_pid = os.getpid()
    cmd = (
        f"for _ in $(seq 1 40); do kill -0 {old_pid} 2>/dev/null || break; sleep 0.2; done; "
        f"sleep 0.4; cd {shlex.quote(str(PKG_DIR))} && exec {shlex.quote(sys.executable)} "
        f"{shlex.quote(str(DASH_DIR / 'paper_dashboard.py'))}"
    )
    spawn_detached_process(["/bin/bash", "-c", cmd], cwd=str(PKG_DIR))
    sys.exit(0)


if __name__ == "__main__":
    run_dashboard_server(
        create_app(_standalone_state_provider, cfg.REPORTS_DIR, restart_handler=_standalone_restart),
        cfg.DASHBOARD_HOST,
        cfg.DASHBOARD_PORT,
    )
