"""Atomic file persistence and thread-safe per-path locked JSONL append utilities."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import subprocess
import threading
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

logger = logging.getLogger("expansion.io_utils")
_LOCK_REGISTRY_GUARD = threading.Lock()
_PATH_LOCKS: dict[str, threading.RLock] = {}
_THREAD_FLOCK_DEPTH = threading.local()


def _assert_https_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() != "https":
        raise ValueError(f"Refusing non-HTTPS URL scheme: {parsed.scheme!r}")
    return url


def https_request(
    url: str,
    *,
    data: Any = None,
    headers: dict[str, str] | None = None,
    method: str | None = None,
) -> urllib.request.Request:
    """Builds a urllib Request after validating the URL uses the https:// scheme."""
    _assert_https_url(url)
    return urllib.request.Request(
        url,
        data=data,
        headers=headers or {},
        method=method,
    )


def https_urlopen(req: Any, *, timeout: float = 15.0) -> Any:
    """Opens an HTTPS URL after validating the scheme (blocks file:// or custom
    schemes).
    """
    raw_url = req.full_url if hasattr(req, "full_url") else str(req)
    _assert_https_url(raw_url)
    return urllib.request.urlopen(req, timeout=timeout)


def spawn_detached_process(
    cmd: Sequence[str], cwd: str | None = None
) -> subprocess.Popen[bytes]:
    """Spawns a detached background process with stdio redirected to DEVNULL."""
    return subprocess.Popen(
        list(cmd),
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )


def get_path_lock(path: Path) -> threading.RLock:
    """Returns a process-wide per-path re-entrant lock keyed by resolved file path."""
    key = str(path.resolve())
    with _LOCK_REGISTRY_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[key] = lock
        return lock


@contextmanager
def file_lock(path: Path) -> Iterator[None]:
    """Cross-process advisory lock (fcntl.flock on sibling .lock) layered with
    the in-process RLock so atomic os.replace() swaps never break mutual exclusion.
    Safely re-entrant within the same thread (avoids macOS per-FD flock self-deadlock).
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_file = target.parent / f".{target.name}.lock"
    lock_key = str(target.resolve())
    with get_path_lock(target):
        held: dict[str, int] = getattr(_THREAD_FLOCK_DEPTH, "held", None)  # type: ignore[assignment]
        if held is None:
            held = {}
            _THREAD_FLOCK_DEPTH.held = held
        depth = held.get(lock_key, 0)
        if depth > 0:
            held[lock_key] = depth + 1
            try:
                yield
            finally:
                held[lock_key] = depth
            return
        with lock_file.open("a+", encoding="utf-8") as lfh:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
            held[lock_key] = 1
            try:
                yield
            finally:
                held.pop(lock_key, None)
                fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)


def atomic_write_text(path: Path, content: str, *, encoding: str = "utf-8") -> Path:
    """Atomically writes text via sibling temp file -> flush -> fsync -> os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = (
        target.parent / f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )
    lock = get_path_lock(target)
    with lock:
        try:
            with tmp_path.open("w", encoding=encoding) as fh:
                fh.write(content)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, target)
        except Exception:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError as exc:
                logger.warning("Failed to remove temp file %s: %s", tmp_path, exc)
            raise
    return target


def atomic_write_bytes(path: Path, data: bytes) -> Path:
    """Atomically writes binary bytes via sibling temp file -> flush -> fsync ->
    os.replace.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = (
        target.parent / f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )
    lock = get_path_lock(target)
    with lock:
        try:
            with tmp_path.open("wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, target)
        except Exception:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError as exc:
                logger.warning("Failed to remove temp file %s: %s", tmp_path, exc)
            raise
    return target


def atomic_write_json(path: Path, payload: Any, *, indent: int = 2) -> Path:
    """Atomically writes JSON via sibling temp file -> flush -> fsync -> os.replace."""
    text = json.dumps(
        payload,
        indent=indent,
        default=lambda v: v.isoformat() if hasattr(v, "isoformat") else str(v),
    )
    return atomic_write_text(path, text, encoding="utf-8")


def append_jsonl_locked(path: Path, record: Any, *, fsync: bool = False) -> Path:
    """Thread- and process-safely appends a single JSON line under a per-path lock."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, default=str) + "\n"
    with file_lock(target), target.open("a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()
        if fsync:
            os.fsync(fh.fileno())
    return target


def read_jsonl(
    path: Path,
    *,
    tail: int | None = None,
    reverse: bool = False,
    dict_only: bool = False,
    errors: str = "strict",
    on_error: Callable[[Path, Exception], None] | None = None,
) -> list[Any]:
    """Reads JSONL records from disk, skipping blank and malformed lines."""
    target = Path(path)
    if not target.is_file():
        return []
    try:
        raw_lines = target.read_text(encoding="utf-8", errors=errors).splitlines()
    except OSError as exc:
        if on_error is not None:
            on_error(target, exc)
        else:
            logger.warning("Failed reading JSONL %s: %s", target, exc)
        return []
    if tail is not None:
        raw_lines = raw_lines[-tail:]
    if reverse:
        raw_lines = list(reversed(raw_lines))
    out: list[Any] = []
    for raw in raw_lines:
        line = raw.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            if on_error is not None:
                on_error(target, exc)
            continue
        if dict_only and not isinstance(rec, dict):
            continue
        out.append(rec)
    return out


def build_state_snapshot_tail(
    open_positions: list[Any],
    open_shadows: list[Any],
    lane_status: dict[str, Any],
    cfg_mod: Any,
) -> dict[str, Any]:
    """Builds the shared trailing state snapshot fields for daemon and standalone
    dashboard.
    """
    return {
        "open_positions": open_positions,
        "total_unrealized_inr": round(
            sum(float(p.get("unrealized_inr", 0.0) or 0.0) for p in open_positions), 2
        ),
        "total_net_unrealized_inr": round(
            sum(
                float(
                    p.get("net_unrealized_inr", p.get("unrealized_inr", 0.0)) or 0.0
                )
                for p in open_positions
            ),
            2,
        ),
        "total_shadow_unrealized_inr": round(
            sum(float(s.get("unrealized_inr", 0.0) or 0.0) for s in open_shadows), 2
        ),
        "total_open_risk_inr": round(
            sum(float(p.get("open_risk_inr", 0.0) or 0.0) for p in open_positions), 2
        ),
        "open_shadows_count": len(open_shadows),
        "open_shadows": open_shadows,
        "lane_pnl": {k: v["day_pnl_inr"] for k, v in lane_status.items()},
        "lane_status": lane_status,
        "filter_action": dict(cfg_mod.FILTER_ACTION),
        "filter_action_by_profile": dict(cfg_mod.FILTER_ACTION_BY_PROFILE),
    }


def default_radar_row(
    symbol: str,
    profile_key: str,
    lane: str,
    exchange: str,
    timeframe_min: int,
    gate_proximity: str,
    *,
    include_fut_oi: bool = False,
) -> dict[str, Any]:
    """Builds a neutral standby/warmup radar row for daemon and dashboard."""
    row: dict[str, Any] = {
        "symbol": symbol,
        "profile_key": profile_key,
        "lane": lane,
        "exchange": exchange,
        "timeframe_min": timeframe_min,
        "ltp": 0.0,
        "chg_pct": None,
        "vwap": 0.0,
        "atp": 0.0,
        "vwap_bias": "FLAT",
        "ema_bias": "FLAT",
        "vwap_dist_atr": None,
        "day_range_pos": None,
        "vol_ratio": None,
        "rs_vs_nifty_pct": None,
        "ofi_z": 0.0,
        "ofi_ready": False,
        "micro_skew": 0.0,
        "tape_delta_15s": 0.0,
        "tape_delta_60s": 0.0,
        "book_l3_ratio": 1.0,
        "tbq_tsq_ratio": 1.0,
        "spread_bps": None,
        "tick_age_s": None,
        "mom_1m_pct": None,
        "mom_5m_pct": None,
        "rt_bias": "QUIET",
        "rt_score": 0,
        "oi_delta_5m": None,
        "opt_pos": None,
    }
    if include_fut_oi:
        row["fut_oi_delta_15m"] = None
        row["oi_regime"] = None
    row.update(
        {
            "er_13": 0.0,
            "adx14": 0.0,
            "adx_min": 0.0,
            "atr14": 0.0,
            "atr_pct": None,
            "bars_count": 0,
            "has_open_pos": False,
            "open_pos_side": None,
            "trades_today": 0,
            "max_trades_day": 0,
            "gate_proximity": gate_proximity,
            "status_priority": 4,
            "is_armed": False,
        }
    )
    return row


def default_ticker_row(symbol: str, label: str, exchange: str) -> dict[str, Any]:
    """Builds a neutral standby ticker row for daemon and dashboard."""
    return {
        "symbol": symbol,
        "label": label,
        "exchange": exchange,
        "ltp": 0.0,
        "chg_pct": None,
        "vwap": 0.0,
        "ema_bias": "FLAT",
    }


def run_dashboard_server(app: Any, host: str, port: int) -> None:
    """Starts the Flask paper dashboard with standard threaded settings."""
    app.run(
        host=host,
        port=port,
        debug=False,
        use_reloader=False,
        threaded=True,
    )
