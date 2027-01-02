"""Isolated Asyncio Supervisor for MCX Energy & NSE Single-Stock Options (v4.9
Paper Data Collection — Fixed Lots, No Daily PnL Locks, Automatic Provenance).
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import shlex
import signal
import sys
import threading
import time
import urllib.parse
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from core import clock
from core import config as cfg
from core import models as m
from core.io_utils import (
    append_jsonl_locked,
    atomic_write_json,
    build_state_snapshot_tail,
    default_radar_row,
    default_ticker_row,
    https_request,
    https_urlopen,
    run_dashboard_server,
    spawn_detached_process,
)
from core.pricing import (
    book_price,
    book_price_with_depth,
    compute_order_charges,
    effective_quote_max_age,
)
from core.provenance import (
    assert_paper_only_mode,
    provenance_fields,
    write_session_manifest,
)
from dashboard.analytics import (
    ensure_latest_quant_brief,
    generate_daily_quant_brief,
    get_performance_summary,
    load_closed_trades,
)
from dashboard.paper_dashboard import create_app
from execution import exits
from execution.execution_engine import ExecutionEngine
from execution.position_manager import PositionManager
from execution.risk_manager import RiskManager, restore_risk_manager
from feed.candle_fetcher import fetch_v3_candles
from feed.instrument_resolver import InstrumentResolver
from feed.market_data import IndicatorSnapshot, MarketDataStore
from feed.tick_recorder import TickRecorder
from feed.upstox_broker_api import BrokerForbiddenError, UpstoxBrokerAPI
from feed.v3_feed import UpstoxV3FeedClient
from shadow.shadow_evaluator import ShadowEvaluator
from shadow.shadow_lab import (
    ShadowStrategyLab,
    summarize_shadow_ghosts,
)
from strategy.micro_engine import MicroEngine
from strategy.strategy_engine import StrategyEngine

# Re-export shared clock helpers for backward compatibility
IST = clock.IST
mcx_shutdown_hhmm = clock.mcx_shutdown_hhmm
mcx_eod_flatten_hhmm = clock.mcx_eod_flatten_hhmm
should_auto_shutdown = clock.should_auto_shutdown

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("expansion.daemon")


def _read_optional_telegram_creds() -> tuple[str, str]:
    """Reads optional TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID from env or read-only
    .env.
    """
    tok = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    cid = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if tok and cid:
        return tok, cid
    env_path = getattr(cfg, "ENV_FILE_PATH", None)
    if env_path is not None and Path(env_path).is_file():
        try:
            for raw in Path(env_path).read_text(encoding="utf-8").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k == "TELEGRAM_BOT_TOKEN" and not tok:
                    tok = v
                elif k == "TELEGRAM_CHAT_ID" and not cid:
                    cid = v
        except OSError as exc:
            log.debug("Optional Telegram env read skipped: %s", exc)
    return tok, cid


def send_desktop_alert(
    title: str,
    message: str,
    level: str = "WARNING",
    reports_dir: Path | None = None,
    notify_os: bool = True,
) -> Path:
    """Persists a structured alert to daemon_alerts.jsonl and fires macOS Notification +
    optional Telegram.
    """
    rdir = reports_dir or cfg.REPORTS_DIR
    rdir.mkdir(parents=True, exist_ok=True)
    alert_path = rdir / "daemon_alerts.jsonl"
    rec = {
        "ts": clock.now_ist().isoformat(),
        "level": str(level).upper(),
        "title": title,
        "message": message,
    }
    try:
        append_jsonl_locked(alert_path, rec)
    except (OSError, TypeError, ValueError) as exc:
        log.warning("Failed writing daemon_alerts.jsonl: %s", exc)

    if notify_os and sys.platform == "darwin":
        try:
            safe_msg = (
                message.replace("\\", "\\\\").replace('"', "'").replace("\n", " ")[:220]
            )
            safe_title = (
                title.replace("\\", "\\\\").replace('"', "'").replace("\n", " ")[:80]
            )
            script = (
                f'display notification "{safe_msg}" with title "{safe_title}" sound '
                'name "Glass"'
            )
            spawn_detached_process(["/usr/bin/osascript", "-e", script])
        except OSError as exc:
            log.debug("macOS notification skipped: %s", exc)

    if notify_os:
        tok, cid = _read_optional_telegram_creds()
        if tok and cid:

            def _send_tg() -> None:
                try:
                    payload = urllib.parse.urlencode(
                        {
                            "chat_id": cid,
                            "text": f"[{rec['level']}] {title}\n{message}",
                        }
                    ).encode("utf-8")
                    req = https_request(
                        f"https://api.telegram.org/bot{tok}/sendMessage",
                        data=payload,
                        method="POST",
                    )
                    with https_urlopen(req, timeout=5) as _:
                        pass
                except (OSError, ValueError, RuntimeError) as exc:
                    log.debug("Telegram alert skipped: %s", exc)

            threading.Thread(target=_send_tg, name="tg_alert", daemon=True).start()

    return alert_path


class SingletonLock:
    def __init__(self, lock_path: Path) -> None:
        self._path = lock_path
        self._fh: Any | None = None

    def acquire(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = self._path.open("w", encoding="utf-8")
        try:
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            self._fh.close()
            self._fh = None
            raise RuntimeError(
                f"Another expansion_desks daemon is already holding {self._path}"
            ) from exc
        self._fh.write(f"{os.getpid()} {clock.now_ist().isoformat()}\n")
        self._fh.flush()

    def release(self) -> None:
        if self._fh is not None:
            try:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
                self._fh.close()
            except OSError as exc:
                log.debug("SingletonLock release warning: %s", exc)
            self._fh = None


def is_trading_day(
    now: datetime | None = None, resolver: InstrumentResolver | None = None
) -> bool:
    """Returns False on weekends or when BOTH NSE_FO and MCX_FO are on holiday."""
    dt = now or clock.now_ist()
    if dt.weekday() >= 5:
        return False
    if resolver is not None:
        if hasattr(resolver, "is_all_exchanges_holiday"):
            if resolver.is_all_exchanges_holiday(dt.date()):
                return False
        elif dt.date() in getattr(resolver, "_holidays", set()):
            return False
    return True


def is_any_market_open(now: datetime | None = None) -> bool:
    """Returns True during NSE (09:00-15:45 CAS 2.0) or MCX (09:00-23:30 summer /
    23:55 winter) Mon-Fri IST windows.
    """
    dt = now or clock.now_ist()
    if dt.weekday() >= 5:
        return False
    hm = clock.hhmm(dt)
    return 855 <= hm <= clock.mcx_close_hhmm(dt)


def _fetch_v3_candles(
    instrument_key: str, unit: str, interval: str, days_back: int = 5
) -> list[m.Bar]:
    """Delegates Upstox V3 candle seeding to feed.candle_fetcher.fetch_v3_candles."""
    def _on_alert(title: str, msg: str, lvl: str) -> None:
        send_desktop_alert(title, msg, level=lvl)

    return fetch_v3_candles(
        instrument_key,
        unit,
        interval,
        days_back=days_back,
        on_alert=_on_alert,
    )

class ExpansionDaemon:
    """Coordinates V3 feed, 30s circuit breaker, 9-gate strategy, exits, 3-pillar Shadow
    Lab, and 3-tab UI.
    """

    def __init__(self, *, check_env_exists: bool = True) -> None:
        assert_paper_only_mode()
        cfg.validate_config(check_env_exists=check_env_exists)
        cfg.CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cfg.REPORTS_DIR.mkdir(parents=True, exist_ok=True)

        self._caffeinate_proc: asyncio.subprocess.Process | None = None
        self.tick_queue: asyncio.Queue = asyncio.Queue(maxsize=50_000)
        self.resolver = InstrumentResolver()
        self.md = MarketDataStore()
        self.risk = RiskManager()
        self.broker_api = UpstoxBrokerAPI()
        self._brokerage_lock = threading.Lock()
        self._brokerage_cache: dict[tuple[str, str, int, float], float] = {}
        self._brokerage_inflight: set[tuple[str, str, int, float]] = set()
        self._brokerage_forbidden: bool = False
        self._brokerage_backoff_until_mono: float = 0.0
        self.execution = ExecutionEngine(brokerage_fn=self._get_brokerage_charges)
        self.positions = PositionManager()
        self.shadow = ShadowEvaluator()
        self.shadow_lab = ShadowStrategyLab()
        self.micro_shadow_lab = ShadowStrategyLab(
            ghosts_filename="shadow_micro_trades.jsonl",
            state_filename="open_shadow_micro.json",
        )
        self.micro_engine = MicroEngine(
            self.md,
            self.resolver,
            shadow_lab=self.micro_shadow_lab,
        )
        self.strategy = StrategyEngine(
            self.md,
            self.resolver,
            self.risk,
            shadow_lab=self.shadow_lab,
            broker_api=self.broker_api,
        )

        self._underlying_map: dict[
            str, tuple[str, str]
        ] = {}  # key -> (profile_key, symbol)
        self._symbol_to_ukey: dict[str, str] = {}
        self._symbol_to_futkey: dict[str, str] = {}
        self._subscribed_keys: set[str] = set()
        self._opt_key_meta: dict[str, tuple[str, float]] = {}
        self._last_presub_mono: dict[str, float] = {}
        self._last_presub_spot: dict[str, float] = {}
        self._broker_market_telemetry: dict[str, Any] = {
            "date": None,
            "timings": None,
            "live_market_windows": {},
            "status": {"NSE": None, "MCX": None},
            "last_checked_ts": None,
        }
        self._live_market_windows_day: str | None = None
        self._live_market_windows: dict[str, tuple[int, int]] = {}
        self._last_5m_eval_bucket: dict[
            str, datetime
        ] = {}  # trade_id/shadow_id -> last 5m bucket evaluated
        self._bootstrap_day: str | None = None
        self._bootstrap_needs_retry: bool = False
        self._bootstrap_preopen_waiting: bool = False
        self._bootstrap_last_attempt_mono: float = 0.0
        self._bootstrap_retry_count: int = 0
        self._seeded_candle_cache_day: str | None = None
        self._seeded_candle_cache: dict[tuple[str, str, str, int], list[m.Bar]] = {}
        self._broker_market_rest_403_day: str | None = None
        self._nse_shadow_flattened_day: str | None = None
        self._mcx_shadow_flattened_day: str | None = None
        self._eod_summary_written_day: str | None = None
        self._stop_event = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._restart_requested: bool = False
        self._stop_reason: str = ""
        self._feed_alert_sent: bool = False
        self._bootstrapping: bool = False
        self._state_lock = threading.RLock()
        self._dashboard_notify: Callable[[], None] | None = None
        self._last_ui_notify_m: float = 0.0

        # 30s Feed-Down Circuit Breaker State
        self.feed_paused: bool = False
        self.feed_paused_reason: str = ""
        self._feed_down_since: datetime | None = None
        self._error_alert_last_ts: dict[tuple[str, str], float] = {}
        self.dropped_stale_ticks: int = 0
        self.bar_close_late_count: int = 0
        self.bar_close_late_post_reconnect: int = 0

        self.tick_recorder = TickRecorder(on_alert=self._emit_feed_alert)
        self.feed = UpstoxV3FeedClient(
            self.tick_queue,
            on_alert=self._emit_feed_alert,
            priority_keys_fn=self._priority_instrument_keys,
            on_market_info=self._on_ws_market_info,
            on_keys_dropped=self._on_ws_keys_dropped,
        )

    def _on_ws_keys_dropped(self, dropped_keys: list[str]) -> None:
        """Keeps daemon._subscribed_keys synced when WS sheds keys at MAX_WS_SUBSCRIPTIONS."""
        if not dropped_keys:
            return
        with self._state_lock:
            for k in dropped_keys:
                self._subscribed_keys.discard(k)
                self._opt_key_meta.pop(k, None)

    def _symbol_for_key(self, instrument_key: str) -> str:
        """O(1) symbol lookup for raw tick-recorder bucketing."""
        u_info = self._underlying_map.get(instrument_key)
        if u_info is not None:
            return u_info[1]
        opt_info = self._opt_key_meta.get(instrument_key)
        if opt_info is not None:
            return opt_info[0]
        for sym, fkey in self._symbol_to_futkey.items():
            if fkey == instrument_key:
                return f"{sym}_FUT"
        return instrument_key

    @staticmethod
    def _emit_feed_alert(title: str, msg: str, lvl: str) -> None:
        send_desktop_alert(title, msg, level=lvl)

    def _priority_instrument_keys(self) -> set[str]:
        """Returns contract keys of all currently open primary and shadow positions so
        their ticks are never dropped.
        """
        with self._state_lock:
            keys: set[str] = set()
            for p in list(self.positions.open_positions.values()):
                keys.add(p.contract.instrument_key)
            for sp in list(self.shadow_lab.open_shadows.values()):
                keys.add(sp.contract.instrument_key)
            for msp in list(self.micro_shadow_lab.open_shadows.values()):
                keys.add(msp.contract.instrument_key)
            keys.update(self.shadow.active_contract_keys())
            return keys

    def toggle_lane_pause(self, lane_key: str, paused: bool) -> dict[str, Any]:
        """Soft-pauses or resumes new entries for a specific lane while keeping open
        positions managed.
        """
        lk = str(lane_key or "").upper()
        if lk not in ("MCX_CRUDE", "MCX_NATGAS", "NSE_STOCKS"):
            return {"ok": False, "error": f"Unknown lane: {lane_key}"}
        with self._state_lock:
            self.risk.set_lane_paused(lk, bool(paused))
        log.info("Lane %s %s via dashboard", lk, "PAUSED" if paused else "RESUMED")
        return {"ok": True, "lane": lk, "paused": bool(paused)}

    def manual_flatten_position(
        self, trade_id: str, reason: str = "EXIT_MANUAL"
    ) -> dict[str, Any]:
        """Manually closes a single open paper position from the dashboard."""
        now = clock.now_ist()
        with self._state_lock:
            if trade_id not in self.positions.open_positions:
                return {"ok": False, "error": "Position not found or already closed"}
            self._execute_exit(trade_id, reason, now)
            still_open = trade_id in self.positions.open_positions
        return {
            "ok": True,
            "trade_id": trade_id,
            "closed": not still_open,
            "pending": still_open,
        }

    def manual_flatten_all(self, reason: str = "EXIT_MANUAL_ALL") -> dict[str, Any]:
        """Emergency paper flatten of all open primary positions."""
        now = clock.now_ist()
        closed_cnt = 0
        pending_cnt = 0
        with self._state_lock:
            tids = list(self.positions.open_positions.keys())
            for tid in tids:
                self._execute_exit(tid, reason, now)
                if tid in self.positions.open_positions:
                    pending_cnt += 1
                else:
                    closed_cnt += 1
        log.warning(
            "Emergency Paper Flatten All invoked: closed=%d pending=%d",
            closed_cnt,
            pending_cnt,
        )
        return {"ok": True, "closed": closed_cnt, "pending": pending_cnt}

    def _send_throttled_error_alert(
        self,
        title: str,
        message: str,
        *,
        level: str = "ERROR",
        cooldown_sec: float = 300.0,
    ) -> bool:
        """Rate-limits identical loop error alerts so recurring exceptions cannot flood
        daemon_alerts.jsonl.
        """
        key = (title, message)
        now_mono = time.monotonic()
        last = self._error_alert_last_ts.get(key)
        if last is not None and (now_mono - last) < cooldown_sec:
            return False
        self._error_alert_last_ts[key] = now_mono
        send_desktop_alert(title, message, level=level)
        return True

    def update_feed_pause_guard(self, now: datetime | None = None) -> bool:
        """30-second feed-down auto-pause / auto-resume circuit breaker."""
        dt = now or clock.now_ist()
        with self._state_lock:
            # Skip pre-open warmup (08:55-08:59 IST) before live exchange ticks begin at
            # 09:00.
            if (
                self._bootstrapping
                or not is_any_market_open(dt)
                or clock.hhmm(dt) < 900
            ):
                self.feed_paused = False
                self.feed_paused_reason = ""
                self._feed_down_since = None
                self._feed_alert_sent = False
                return False

            tick_age = (
                (dt - self.feed.last_tick_ts).total_seconds()
                if self.feed.last_tick_ts
                else 999.0
            )
            unhealthy = (not self.feed.connected) or (tick_age > cfg.FEED_PAUSE_SEC)

            if unhealthy:
                if self._feed_down_since is None:
                    self._feed_down_since = dt
                down_sec = (dt - self._feed_down_since).total_seconds()
                stale_while_connected = (
                    self.feed.connected
                    and self.feed.last_tick_ts is not None
                    and tick_age > cfg.FEED_PAUSE_SEC
                )
                if (down_sec >= cfg.FEED_PAUSE_SEC or stale_while_connected) and not self.feed_paused:
                    self.feed_paused = True
                    self.feed_paused_reason = (
                        f"WS_DISCONNECTED ({down_sec:.0f}s)"
                        if not self.feed.connected
                        else f"FEED_STALE ({tick_age:.0f}s)"
                    )
                    log.warning(
                        "FEED CIRCUIT BREAKER ARMED: %s — pausing new entries",
                        self.feed_paused_reason,
                    )
                    if not self._feed_alert_sent:
                        self._feed_alert_sent = True
                        send_desktop_alert(
                            "MCX Paper Feed Paused",
                            f"Circuit breaker armed: {self.feed_paused_reason}",
                            level="WARNING",
                        )
            else:
                if self.feed_paused:
                    log.info(
                        "FEED CIRCUIT BREAKER CLEARED: fresh ticks resumed — auto-resuming "
                        "entries"
                    )
                    if self._bootstrap_needs_retry:
                        self._bootstrap_last_attempt_mono = 0.0
                        self._bootstrap_retry_count = 0
                    if self._feed_alert_sent:
                        self._feed_alert_sent = False
                        send_desktop_alert(
                            "MCX Paper Feed Resumed",
                            "Fresh ticks resumed; entries auto-resumed.",
                            level="INFO",
                        )
                self.feed_paused = False
                self.feed_paused_reason = ""
                self._feed_down_since = None
            return self.feed_paused

    def write_daily_summary(self, now: datetime | None = None) -> Path:
        """Writes an end-of-day JSON snapshot of primary paper KPIs + 3-pillar Shadow
        Lab
        totals.
        """
        dt = now or clock.now_ist()
        out_path = cfg.REPORTS_DIR / f"daily_summary_{dt.date().isoformat()}.json"
        day = dt.date().isoformat()
        closed = [
            r
            for r in load_closed_trades(cfg.REPORTS_DIR)
            if str(r.get("exit_ts", ""))[:10] == day
        ]
        payload = {
            "date": day,
            "generated_at": dt.isoformat(),
            **provenance_fields(),
            "performance": get_performance_summary(trades=closed),
            "shadow_ghosts": summarize_shadow_ghosts(cfg.REPORTS_DIR, exit_day=day),
        }
        atomic_write_json(out_path, payload, indent=2)
        try:
            brief_path = generate_daily_quant_brief(cfg.REPORTS_DIR, day, now=dt)
            log.info("Published nightly Quant Brief: %s", brief_path.name)
        except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
            log.warning("Nightly Quant Brief generation warning (%s): %s", day, exc)
        return out_path

    def _ws_exchange_statuses(self) -> dict[str, Any | None]:
        seg = getattr(self.feed, "segment_status", None) or {}
        nse_st = seg.get("NSE_FO") or seg.get("NSE_EQ")
        mcx_st = seg.get("MCX_FO")
        return {
            "NSE": {"exchange": "NSE", "status": nse_st, "source": "WS_MARKET_INFO"}
            if nse_st
            else None,
            "MCX": {"exchange": "MCX", "status": mcx_st, "source": "WS_MARKET_INFO"}
            if mcx_st
            else None,
        }

    def _on_ws_market_info(
        self, segment_status: dict[str, str], frame_ts: datetime
    ) -> None:
        ws_statuses = self._ws_exchange_statuses()
        with self._state_lock:
            cur = dict(self._broker_market_telemetry)
            cur["date"] = frame_ts.date().isoformat()
            cur["status"] = dict(ws_statuses)
            cur["ws_segment_status"] = dict(segment_status)
            cur["last_checked_ts"] = frame_ts.isoformat()
            self._broker_market_telemetry = cur

    def _refresh_broker_market_telemetry(
        self, now: datetime | None = None
    ) -> dict[str, Any]:
        """Refreshes live Upstox market timings & exchange status (read-only; returns
        None on error, zero fabrication). Circuit-breaks REST market endpoints for the
        session on first HTTP 403 and falls back to WS marketInfo.segmentStatus.
        """
        dt = now or clock.now_ist()
        today_iso = dt.date().isoformat()
        timings: Any | None = None
        statuses: dict[str, Any | None] = self._ws_exchange_statuses()
        rest_blocked = self._broker_market_rest_403_day == today_iso
        if not rest_blocked:
            try:
                resp = self.broker_api.get_market_timings(today_iso)
                timings = resp.get("data", resp) if isinstance(resp, dict) else resp
            except BrokerForbiddenError as exc:
                self._broker_market_rest_403_day = today_iso
                rest_blocked = True
                log.warning(
                    "Upstox market REST endpoints returned HTTP 403 (%s); circuit-breaking REST polls for %s and using WS marketInfo",
                    exc,
                    today_iso,
                )
            except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
                log.warning(
                    "Upstox market timings fetch failed (%s); leaving None", exc
                )
        if not rest_blocked:
            for exch in ("NSE", "MCX"):
                try:
                    sresp = self.broker_api.get_market_status(exch)
                    statuses[exch] = (
                        sresp.get("data", sresp) if isinstance(sresp, dict) else sresp
                    )
                except BrokerForbiddenError as exc:
                    self._broker_market_rest_403_day = today_iso
                    log.warning(
                        "Upstox market status(%s) returned HTTP 403 (%s); circuit-breaking REST polls for %s",
                        exch,
                        exc,
                        today_iso,
                    )
                    break
                except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
                    log.warning(
                        "Upstox market status(%s) fetch failed (%s); leaving None",
                        exch,
                        exc,
                    )
        live_wins = clock.parse_broker_market_timings(timings, target_date=dt.date())
        if live_wins:
            self._live_market_windows_day = today_iso
            self._live_market_windows = dict(live_wins)
        self._broker_market_telemetry = {
            "date": today_iso,
            "timings": timings,
            "live_market_windows": dict(live_wins) if live_wins else dict(self._live_market_windows),
            "status": statuses,
            "rest_403_circuit_open": self._broker_market_rest_403_day == today_iso,
            "ws_segment_status": dict(getattr(self.feed, "segment_status", None) or {}),
            "last_checked_ts": dt.isoformat(),
        }
        return dict(self._broker_market_telemetry)

    def _effective_session_window(
        self, day: date, exchange: str
    ) -> tuple[int, int] | None:
        """Prefers live Upstox /v2/market/timings/{date} window for `day`, falling back
        to holiday partial-session window (and static defaults when both are None).
        """
        ex = str(exchange or "").upper()
        if self._live_market_windows_day == day.isoformat() and ex in self._live_market_windows:
            return self._live_market_windows[ex]
        return self.resolver.session_window_for(day, ex)

    def _recover_quotes_v3_snapshot(self, instrument_keys: list[str]) -> int:
        """Seeds initial/reconnect snapshot quotes via Upstox V3 /market-quote/quotes
        (batches of 500, runs off `_state_lock`) for keys lacking a fresh WS quote.
        """
        if not instrument_keys or not hasattr(self.broker_api, "get_full_quotes_v3"):
            return 0
        try:
            resp = self.broker_api.get_full_quotes_v3(
                instrument_keys, max_attempts=1, timeout_sec=5.0
            )
        except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
            log.debug("V3 quote snapshot recovery skipped (%s)", exc)
            return 0
        data = resp.get("data") if isinstance(resp, dict) else None
        if not isinstance(data, dict) or not data:
            return 0
        now_dt = clock.now_ist()
        seeded = 0
        with self._state_lock:
            for item in data.values():
                if not isinstance(item, dict):
                    continue
                ikey = str(item.get("instrument_token") or "").strip()
                ltp = float(item.get("last_price") or 0.0)
                if not ikey or ltp <= 0.0:
                    continue
                existing = self.md.latest_quote(ikey)
                if existing is not None and existing.is_fresh(now_dt, cfg.MAX_FEED_AGE_SEC):
                    continue
                raw_depth = item.get("depth")
                depth: dict[str, Any] = raw_depth if isinstance(raw_depth, dict) else {}
                bids = tuple(
                    m.DepthLevel(float(lv["price"]), int(lv["quantity"]), int(lv.get("orders") or 0))
                    for lv in (depth.get("buy") or [])[:5]
                    if isinstance(lv, dict) and float(lv.get("price") or 0.0) > 0 and int(lv.get("quantity") or 0) > 0
                )
                asks = tuple(
                    m.DepthLevel(float(lv["price"]), int(lv["quantity"]), int(lv.get("orders") or 0))
                    for lv in (depth.get("sell") or [])[:5]
                    if isinstance(lv, dict) and float(lv.get("price") or 0.0) > 0 and int(lv.get("quantity") or 0) > 0
                )
                raw_ohlc = item.get("ohlc")
                ohlc: dict[str, Any] = raw_ohlc if isinstance(raw_ohlc, dict) else {}
                q = m.Quote(
                    instrument_key=ikey,
                    ts=now_dt,
                    ltp=ltp,
                    bid=bids[0].price if bids else 0.0,
                    ask=asks[0].price if asks else 0.0,
                    bid_depth=bids,
                    ask_depth=asks,
                    vtt=int(item.get("volume") or 0),
                    oi=int(float(item.get("oi") or 0.0)),
                    cp=float(item.get("prev_close_price") or 0.0),
                    atp=float(item.get("average_price") or 0.0),
                    tbq=int(item.get("total_buy_quantity") or 0),
                    tsq=int(item.get("total_sell_quantity") or 0),
                    is_snapshot=True,
                    session_open=float(ohlc.get("open") or 0.0),
                    session_high=float(ohlc.get("high") or 0.0),
                    session_low=float(ohlc.get("low") or 0.0),
                    iep=float(item["indicative_equilibrium_price"]) if item.get("indicative_equilibrium_price") is not None else None,
                    ieq=int(item.get("indicative_equilibrium_quantity") or 0),
                    iiq_total=int(item.get("indicative_imbalance_quantity_total") or 0),
                    cas_eligible=bool(item.get("cas_eligible", False)),
                )
                if self.md.seed_snapshot(q):
                    seeded += 1
        return seeded

    def _get_brokerage_charges(
        self, contract: m.Contract, side: str, lots: int, price: float
    ) -> float | None:
        """Returns cached Upstox v2 /charges/brokerage total without blocking `_state_lock`.
        On cache miss, dispatches a deduped background thread refresh so callers immediately
        fall back to local statutory math and avoid stalling the event loop or Flask threads.
        """
        if lots <= 0 or price <= 0:
            return None
        # Live-verified: GET /v2/charges/brokerage computes turnover as quantity * price
        # even for MCX_FO (qty=1 lot undercounted CTT/txn/GST by 100x; qty=lot_size matched exactly).
        qty = int(lots) * int(contract.lot_size)
        side_u = side.upper()
        cache_key = (contract.instrument_key, side_u, qty, round(float(price), 2))
        now_m = time.monotonic()
        with self._brokerage_lock:
            cached = self._brokerage_cache.get(cache_key)
            if cached is not None:
                return cached
            if (
                self._brokerage_forbidden
                or now_m < self._brokerage_backoff_until_mono
                or cache_key in self._brokerage_inflight
            ):
                return None
            self._brokerage_inflight.add(cache_key)

        def _fetch_bg() -> None:
            try:
                try:
                    resp = self.broker_api.get_brokerage(
                        instrument_token=contract.instrument_key,
                        quantity=qty,
                        product="I",
                        transaction_type=side_u,
                        price=float(price),
                        max_attempts=1,
                        timeout_sec=2.0,
                    )
                except TypeError:
                    resp = self.broker_api.get_brokerage(
                        instrument_token=contract.instrument_key,
                        quantity=qty,
                        product="I",
                        transaction_type=side_u,
                        price=float(price),
                    )
                data = resp.get("data", {}) if isinstance(resp, dict) else {}
                charges = data.get("charges", {}) if isinstance(data, dict) else {}
                total = charges.get("total") if isinstance(charges, dict) else None
                if total is not None and float(total) >= 0:
                    val = round(float(total), 2)
                    with self._brokerage_lock:
                        if len(self._brokerage_cache) > 512:
                            self._brokerage_cache.clear()
                        self._brokerage_cache[cache_key] = val
            except BrokerForbiddenError:
                with self._brokerage_lock:
                    self._brokerage_forbidden = True
                log.warning(
                    "Upstox /v2/charges/brokerage returned HTTP 403; disabling live brokerage lookups for session"
                )
            except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
                with self._brokerage_lock:
                    self._brokerage_backoff_until_mono = time.monotonic() + 60.0
                log.debug(
                    "Upstox brokerage lookup failed for %s (60s backoff): %s",
                    contract.instrument_key,
                    exc,
                )
            finally:
                with self._brokerage_lock:
                    self._brokerage_inflight.discard(cache_key)

        threading.Thread(
            target=_fetch_bg, name="brokerage_prefetch", daemon=True
        ).start()
        return None

    def build_dashboard_state(self) -> dict[str, Any]:
        with self._state_lock:
            return self._build_dashboard_state_unlocked()

    def _option_positioning_block(
        self,
        sym: str,
        prof: cfg.AssetProfile,
        ref_px: float,
        now_ist: datetime,
    ) -> dict[str, Any] | None:
        """Raw CE/PE band positioning for the dashboard's display-only Call/Put
        tape read. Reads the already-subscribed ATM±3 band — never subscribes,
        calls REST, or feeds strategy/decisions. None when band/quotes absent.
        """
        try:
            if ref_px <= 0:
                return None
            exp = (
                self.resolver.resolve_aligned_expiry(
                    sym, prof.min_dte_trading_days, now_ist.date()
                )
                if hasattr(self.resolver, "resolve_aligned_expiry")
                else self.resolver.nearest_valid_expiry(
                    sym, prof.min_dte_trading_days, now_ist.date()
                )
            )
            if exp is None:
                return None
            ce_band = self.resolver.resolve_strike_band(
                sym, ref_px, m.Side.CE, exp, width=3
            )
            pe_band = self.resolver.resolve_strike_band(
                sym, ref_px, m.Side.PE, exp, width=3
            )
            if not ce_band and not pe_band:
                return None
            block = self.md.option_positioning_snapshot(
                ce_band, pe_band, ref_px, now=now_ist
            )
            block["expiry"] = exp.isoformat()
            return block
        except (OSError, ValueError, TypeError, KeyError, AttributeError, ZeroDivisionError) as exc:  # UI telemetry must never break the state build
            log.debug("option positioning block failed for %s: %s", sym, exc)
            return None

    def _compute_gate_proximity(
        self,
        prof: cfg.AssetProfile,
        sym: str,
        snap: IndicatorSnapshot,
        ltp: float,
        now_ist: datetime,
        market_closed: bool,
        *,
        open_pos_side: str | None = None,
        lane_info: dict[str, Any] | None = None,
        vwap_dist_atr: float | None = None,
    ) -> tuple[str, int]:
        if market_closed:
            return "Market closed", 4
        if open_pos_side:
            return f"In trade ({open_pos_side})", 0
        hm = clock.hhmm(now_ist)
        e_start, e_end = clock.effective_entry_window(prof, now_ist, symbol=sym)
        if hm < e_start or hm > e_end:
            return "Outside window", 4
        if lane_info:
            if lane_info.get("manual_paused"):
                return "Lane paused", 3
            lock_rsn = lane_info.get("lock_reason")
            if lock_rsn:
                return f"Lane locked ({lock_rsn})", 3
        if prof.exchange == "MCX_FO" and clock.is_eia_blackout(sym, now_ist):
            return "EIA blackout", 3
        if prof.exchange == "NSE_FO" and self.resolver.is_in_fo_ban(sym):
            return "F&O ban", 3
        if prof.exchange == "NSE_FO" and self.resolver.is_in_earnings_blackout(
            sym, now_ist.date()
        ):
            return "Earnings blackout", 3
        if snap.bars_count < 15 or snap.atr14 <= 0:
            return "Warming up", 4
        max_vwap_atr = 2.25
        if vwap_dist_atr is not None and abs(vwap_dist_atr) > max_vwap_atr:
            return f"Extended ({vwap_dist_atr:+.1f} ATR)", 2
        min_vol = float(getattr(prof, "min_vol_ratio", 0.60))
        if snap.vol_ratio < min_vol:
            return f"Low vol ({snap.vol_ratio:.2f}x)", 2
        if prof.adx_min > 0 and snap.adx14 < prof.adx_min:
            return f"Low trend ({snap.adx14:.0f}/{prof.adx_min:.0f})", 2
        if snap.ema_fast > snap.ema_slow and ltp > snap.vwap:
            return "Ready (bullish)", 1
        if snap.ema_fast < snap.ema_slow and ltp < snap.vwap:
            return "Ready (bearish)", 1
        return "Watching setup", 2

    def _build_dashboard_state_unlocked(self) -> dict[str, Any]:
        now_ist = clock.now_ist()
        open_list = []
        for p in list(self.positions.open_positions.values()):
            prof = cfg.get_symbol_profile(p.symbol, p.profile_key)
            q_opt = self.md.latest_quote(p.contract.instrument_key)
            sized_bid = (
                book_price(q_opt, p.contract, m.OrderSide.SELL, p.lots, is_exit=True)
                if q_opt
                else None
            )
            ltp_opt = (
                sized_bid
                if (sized_bid is not None and sized_bid > 0)
                else (
                    q_opt.bid
                    if (q_opt and q_opt.bid > 0)
                    else (q_opt.ltp if q_opt else p.peak_bid or p.entry_fill)
                )
            )
            est_sell = compute_order_charges(
                p.contract.exchange, "SELL", p.total_units, ltp_opt or p.entry_fill
            )["total"]
            book_walk = (
                max(0.0, float(q_opt.bid) - float(sized_bid))
                if (q_opt and q_opt.bid > 0 and sized_bid is not None and sized_bid > 0)
                else 0.0
            )
            be_buf = exits.compute_be_buf_pts(
                p.entry_charges_inr,
                est_sell,
                p.total_units,
                p.tick_size,
                lots=p.lots,
                book_walk_pts=book_walk,
            )
            milestones = exits.describe_exit_milestones(p, prof, be_buf)
            unr_inr = round((ltp_opt - p.entry_fill) * p.total_units, 2)
            entry_chg = round(p.entry_charges_inr, 2)
            net_unr_inr = round(unr_inr - entry_chg, 2)
            pos_1r_inr = round(p.position_1r_inr, 2)
            unr_r = round(net_unr_inr / pos_1r_inr, 2) if pos_1r_inr > 0 else 0.0
            open_risk_inr = round(
                max(0.0, (p.entry_fill - p.current_opt_sl) * p.total_units + entry_chg),
                2,
            )
            s1_trg = float(milestones.get("stage1_trigger_px", 0.0) or 0.0)
            s2_trg = float(milestones.get("stage2_trigger_px", 0.0) or 0.0)
            tp_trg = float(milestones.get("target_px", 0.0) or 0.0)
            open_list.append(
                {
                    "trade_id": p.trade_id,
                    "lane": p.lane.value,
                    "symbol": p.symbol,
                    "trading_symbol": p.contract.trading_symbol,
                    "side": p.contract.side.value,
                    "setup_reason": p.setup_reason,
                    "lots": p.lots,
                    "lot_size": p.contract.lot_size,
                    "entry_ts": p.entry_ts.isoformat(),
                    "entry_fill": p.entry_fill,
                    "entry_charges_inr": entry_chg,
                    "initial_opt_sl": p.initial_opt_sl,
                    "position_1r_inr": pos_1r_inr,
                    "live_bid": round(ltp_opt, 2),
                    "last_live_bid": round(p.last_live_bid, 2)
                    if p.last_live_bid is not None
                    else round(p.peak_bid, 2),
                    "s1_pending_confirm": bool(
                        s1_trg > 0 and ltp_opt >= s1_trg and p.active_rung < 1
                    ),
                    "s2_pending_confirm": bool(
                        s2_trg > 0 and ltp_opt >= s2_trg and p.active_rung < 2
                    ),
                    "tp_pending_confirm": bool(
                        tp_trg > 0 and ltp_opt >= tp_trg and p.peak_bid < tp_trg
                    ),
                    "cur_locked_net_inr": round(
                        float(milestones.get("cur_locked_net_inr", 0.0) or 0.0), 2
                    ),
                    "unrealized_inr": unr_inr,
                    "net_unrealized_inr": net_unr_inr,
                    "unrealized_r": unr_r,
                    "open_risk_inr": open_risk_inr,
                    "current_opt_sl": p.current_opt_sl,
                    "sl_breach_ticks": int(p.sl_breach_ticks),
                    "sl_confirm_ticks": int(
                        cfg.PROFIT_LOCK_CONFIRM_TICKS
                        if exits.is_profit_locked(p)
                        else prof.opt_stop_confirm_ticks
                    ),
                    "peak_bid": p.peak_bid,
                    "active_rung": p.active_rung,
                    "exit_stage": p.exit_stage,
                    "mfe_r": round(p.mfe_r, 3),
                    "mae_r": round(p.mae_r, 3),
                    "bars_held": p.bars_held,
                    "shadow_tags": list(p.shadow_tags),
                    "milestones": milestones,
                }
            )

        open_shadows = []
        for sp in list(self.shadow_lab.open_shadows.values()):
            sq = self.md.latest_quote(sp.contract.instrument_key)
            if sq and sq.bid > 0:
                s_ltp = sq.bid
            elif sq and sq.ltp > 0:
                s_ltp = sq.ltp
            else:
                s_ltp = sp.last_live_bid if sp.last_live_bid > 0 else sp.entry_fill
            s_unr_inr = (s_ltp - sp.entry_fill) * sp.total_units
            s_unr_r = (s_ltp - sp.entry_fill) / max(0.05, sp.opt_risk_pts)
            open_shadows.append(
                {
                    "shadow_id": sp.shadow_id,
                    "category": sp.category,
                    "tag": sp.tag,
                    "lane": sp.lane.value,
                    "session_bucket": sp.session_bucket,
                    "symbol": sp.symbol,
                    "trading_symbol": sp.contract.trading_symbol,
                    "side": sp.contract.side.value,
                    "entry_ts": sp.entry_ts.isoformat(),
                    "lots": sp.lots,
                    "lot_size": sp.contract.lot_size,
                    "entry_fill": sp.entry_fill,
                    "opt_risk_pts": sp.opt_risk_pts,
                    "live_bid": round(s_ltp, 2),
                    "unrealized_inr": round(s_unr_inr, 2),
                    "unrealized_r": round(s_unr_r, 2),
                    "current_opt_sl": sp.current_opt_sl,
                    "peak_bid": sp.peak_bid,
                    "mfe_r": round(sp.mfe_r, 2),
                    "mae_r": round(sp.mae_r, 2),
                    "bars_held": sp.bars_held,
                    "exit_stage": sp.exit_stage,
                    "detail": sp.detail,
                }
            )

        open_by_lane = {
            "MCX_CRUDE": sum(
                1
                for p in self.positions.open_positions.values()
                if p.lane == m.Lane.MCX_CRUDE
            ),
            "MCX_NATGAS": sum(
                1
                for p in self.positions.open_positions.values()
                if p.lane == m.Lane.MCX_NATGAS
            ),
            "NSE_STOCKS": sum(
                1
                for p in self.positions.open_positions.values()
                if p.lane == m.Lane.NSE_STOCKS
            ),
        }
        lane_status = {
            "MCX_CRUDE": self.risk.lane_status(
                m.Lane.MCX_CRUDE,
                cfg.get_symbol_profile("CRUDEOIL", "CRUDEOIL"),
                now=now_ist,
                open_count=open_by_lane["MCX_CRUDE"],
                is_holiday=self.resolver.is_exchange_holiday(
                    now_ist.date(), cfg.get_symbol_profile("CRUDEOIL", "CRUDEOIL").exchange
                ),
            ),
            "MCX_NATGAS": self.risk.lane_status(
                m.Lane.MCX_NATGAS,
                cfg.get_symbol_profile("NATGASMINI", "NATGASMINI"),
                now=now_ist,
                open_count=open_by_lane["MCX_NATGAS"],
                is_holiday=self.resolver.is_exchange_holiday(
                    now_ist.date(), cfg.get_symbol_profile("NATGASMINI", "NATGASMINI").exchange
                ),
            ),
            "NSE_STOCKS": self.risk.lane_status(
                m.Lane.NSE_STOCKS,
                cfg.get_symbol_profile("", "NSE_STOCK"),
                now=now_ist,
                open_count=open_by_lane["NSE_STOCKS"],
                is_holiday=self.resolver.is_exchange_holiday(
                    now_ist.date(), cfg.get_symbol_profile("", "NSE_STOCK").exchange
                ),
            ),
        }
        open_by_sym = {
            p.symbol: p for p in self.positions.open_positions.values()
        }

        market_closed = not (
            is_trading_day(now_ist, self.resolver)
            and is_any_market_open(now_ist)
            and not should_auto_shutdown(now_ist)
        )

        tickers: list[dict[str, Any]] = []
        radar: list[dict[str, Any]] = []
        mcx_tickers: dict[str, dict[str, Any]] = {}

        n_snap = self.md.snapshot(cfg.NIFTY_SPOT_KEY, 15)
        n_q = self.md.latest_quote(cfg.NIFTY_SPOT_KEY)
        n_ltp = (
            0.0
            if market_closed
            else (
                n_q.ltp
                if (n_q and n_q.ltp > 0)
                else (n_snap.last_bar.close if n_snap.last_bar else 0.0)
            )
        )
        n_chg = (
            None
            if market_closed
            else (
                ((n_ltp - n_q.cp) / n_q.cp) * 100.0
                if (n_q and n_q.cp > 0 and n_ltp > 0)
                else self.md.intraday_change_pct(cfg.NIFTY_SPOT_KEY, 15)
            )
        )
        nifty_ticker = {
            "symbol": "NIFTY 50",
            "label": "NIFTY",
            "exchange": "NSE_INDEX",
            "ltp": round(n_ltp, 2),
            "chg_pct": round(n_chg, 2) if n_chg is not None else None,
            "vwap": 0.0 if market_closed else round(n_snap.vwap, 2),
            "ema_bias": "FLAT"
            if market_closed
            else (
                "BULL"
                if (n_snap.ema_fast > n_snap.ema_slow > 0)
                else ("BEAR" if (n_snap.ema_slow > n_snap.ema_fast > 0) else "FLAT")
            ),
        }

        if self._underlying_map:
            for ukey, (prof_key, sym) in list(self._underlying_map.items()):
                prof = cfg.get_symbol_profile(sym, prof_key)
                snap = self.md.snapshot(ukey, prof.signal_timeframe_min)
                uq = self.md.latest_quote(ukey)
                ltp = (
                    0.0
                    if market_closed
                    else (
                        uq.ltp
                        if (uq and uq.ltp > 0)
                        else (snap.last_bar.close if snap.last_bar else 0.0)
                    )
                )
                chg_pct = (
                    None
                    if market_closed
                    else (
                        ((ltp - uq.cp) / uq.cp) * 100.0
                        if (uq and uq.cp > 0 and ltp > 0)
                        else self.md.intraday_change_pct(ukey, prof.signal_timeframe_min)
                    )
                )
                rs_pct = (
                    None
                    if market_closed
                    else (
                        self.md.relative_strength_vs(ukey, cfg.NIFTY_SPOT_KEY, 15)
                        if prof.exchange == "NSE_FO"
                        else None
                    )
                )
                vwap_bias = (
                    "FLAT"
                    if market_closed
                    else (
                        "ABOVE"
                        if (snap.vwap > 0 and ltp > snap.vwap)
                        else (
                            "BELOW" if (snap.vwap > 0 and ltp < snap.vwap) else "FLAT"
                        )
                    )
                )
                ema_bias = (
                    "FLAT"
                    if market_closed
                    else (
                        "BULL"
                        if (snap.ema_fast > snap.ema_slow > 0)
                        else ("BEAR" if (snap.ema_slow > snap.ema_fast > 0) else "FLAT")
                    )
                )
                lane_val = prof.lane
                umicro = self.md.microstructure(ukey, now=now_ist)
                fkey_sym = self._symbol_to_futkey.get(sym)
                fmicro = (
                    self.md.microstructure(fkey_sym, now=now_ist)
                    if fkey_sym
                    else umicro
                )
                open_pos = open_by_sym.get(sym)
                open_pos_side = open_pos.contract.side.value if open_pos else None
                sym_trades_today = int(self.risk._symbol_trades_today.get(sym, 0)) + (
                    1 if open_pos else 0
                )
                vwap_dist_atr = (
                    round((ltp - snap.vwap) / snap.atr14, 2)
                    if (not market_closed and ltp > 0 and snap.vwap > 0 and snap.atr14 > 0)
                    else None
                )
                atr_pct = (
                    round((snap.atr14 / ltp) * 100.0, 2)
                    if (not market_closed and ltp > 0 and snap.atr14 > 0)
                    else None
                )
                s_hi, s_lo = (
                    (0.0, 0.0)
                    if market_closed
                    else self.md.session_high_low(ukey, prof.signal_timeframe_min)
                )
                day_range_pos = (
                    round(max(0.0, min(100.0, ((ltp - s_lo) / (s_hi - s_lo)) * 100.0)), 1)
                    if (not market_closed and s_hi > s_lo > 0 and ltp > 0)
                    else None
                )
                vol_ratio = (
                    round(snap.vol_ratio, 2)
                    if (not market_closed and snap.bars_count >= 2)
                    else None
                )
                ofi_ready = False if market_closed else bool(umicro.ofi_ready)
                q_u = self.md.latest_quote(ukey)
                p_1m = (
                    None
                    if market_closed
                    else self.md.price_ago(ukey, 60.0, now=now_ist)
                )
                p_5m = (
                    None
                    if market_closed
                    else self.md.price_ago(ukey, 300.0, now=now_ist)
                )
                p_15m = (
                    None
                    if market_closed
                    else self.md.price_ago(
                        ukey, 900.0, now=now_ist, max_tolerance_sec=180.0
                    )
                )
                mom_1m_pct = (
                    round(((ltp - p_1m) / p_1m) * 100.0, 2)
                    if (p_1m is not None and p_1m > 0 and ltp > 0)
                    else None
                )
                mom_5m_pct = (
                    round(((ltp - p_5m) / p_5m) * 100.0, 2)
                    if (p_5m is not None and p_5m > 0 and ltp > 0)
                    else None
                )
                mom_15m_pct = (
                    round(((ltp - p_15m) / p_15m) * 100.0, 2)
                    if (p_15m is not None and p_15m > 0 and ltp > 0)
                    else None
                )
                spread_bps = (
                    round(((q_u.ask - q_u.bid) / ltp) * 10000.0, 1)
                    if (
                        not market_closed
                        and q_u is not None
                        and q_u.bid > 0
                        and q_u.ask > q_u.bid
                        and ltp > 0
                    )
                    else None
                )
                tick_age_s = (
                    round(max(0.0, (now_ist - q_u.ts).total_seconds()), 1)
                    if (not market_closed and q_u is not None and q_u.ts is not None)
                    else None
                )
                has_depth = bool(
                    not market_closed
                    and q_u is not None
                    and q_u.bid_depth
                    and q_u.ask_depth
                )
                book_l3 = (
                    round(umicro.top3_flow_ratio, 2) if has_depth else 1.0
                )
                tbq_tsq = (
                    round(umicro.tbq_tsq_ratio, 2)
                    if (not market_closed and umicro.ticks_seen > 0)
                    else 1.0
                )
                tape_15s = 0.0 if market_closed else round(umicro.tape_delta_15s, 0)
                rt_score = 0
                if not market_closed:
                    if ofi_ready and umicro.ofi_z >= 0.75:
                        rt_score += 1
                    elif ofi_ready and umicro.ofi_z <= -0.75:
                        rt_score -= 1
                    if umicro.ticks_seen >= 3 and tape_15s > 0:
                        rt_score += 1
                    elif umicro.ticks_seen >= 3 and tape_15s < 0:
                        rt_score -= 1
                    if has_depth and book_l3 >= 1.25:
                        rt_score += 1
                    elif has_depth and book_l3 <= 0.80:
                        rt_score -= 1
                    if mom_1m_pct is not None and mom_1m_pct >= 0.05:
                        rt_score += 1
                    elif mom_1m_pct is not None and mom_1m_pct <= -0.05:
                        rt_score -= 1
                if market_closed or (umicro.ticks_seen < 2 and mom_1m_pct is None):
                    rt_bias = "QUIET"
                elif rt_score >= 2:
                    rt_bias = "BUY_FLOW"
                elif rt_score <= -2:
                    rt_bias = "SELL_FLOW"
                else:
                    rt_bias = "MIXED"
                ex_open = (not market_closed) and clock.is_exchange_market_open(
                    prof.exchange,
                    now_ist,
                    is_holiday=self.resolver.is_exchange_holiday(
                        now_ist.date(), prof.exchange
                    ),
                    session_window=self._effective_session_window(
                        now_ist.date(), prof.exchange
                    ),
                )
                opt_ref_px = ltp if ltp > 0 else (
                    snap.last_bar.close if snap.last_bar else 0.0
                )
                opt_pos = (
                    self._option_positioning_block(sym, prof, opt_ref_px, now_ist)
                    if ex_open
                    else None
                )
                gate_prox, status_priority = self._compute_gate_proximity(
                    prof,
                    sym,
                    snap,
                    ltp,
                    now_ist,
                    market_closed,
                    open_pos_side=open_pos_side,
                    lane_info=lane_status.get(lane_val),
                    vwap_dist_atr=vwap_dist_atr,
                )
                row = {
                    "symbol": sym,
                    "profile_key": prof_key,
                    "lane": lane_val,
                    "exchange": prof.exchange,
                    "timeframe_min": prof.signal_timeframe_min,
                    "ltp": round(ltp, 2),
                    "chg_pct": round(chg_pct, 2) if chg_pct is not None else None,
                    "vwap": 0.0 if market_closed else round(snap.vwap, 2),
                    "atp": 0.0 if market_closed else round(umicro.atp, 2),
                    "vwap_bias": vwap_bias,
                    "ema_bias": ema_bias,
                    "vwap_dist_atr": vwap_dist_atr,
                    "day_range_pos": day_range_pos,
                    "vol_ratio": vol_ratio,
                    "rs_vs_nifty_pct": round(rs_pct, 2) if rs_pct is not None else None,
                    "ofi_z": 0.0 if market_closed else round(umicro.ofi_z, 2),
                    "ofi_ready": ofi_ready,
                    "micro_skew": 0.0
                    if market_closed
                    else round(umicro.micro_skew_avg, 2),
                    "tape_delta_15s": tape_15s,
                    "tape_delta_60s": 0.0
                    if market_closed
                    else round(umicro.tape_delta_60s, 0),
                    "book_l3_ratio": book_l3,
                    "tbq_tsq_ratio": tbq_tsq,
                    "spread_bps": spread_bps,
                    "tick_age_s": tick_age_s,
                    "mom_1m_pct": mom_1m_pct,
                    "mom_5m_pct": mom_5m_pct,
                    "mom_15m_pct": mom_15m_pct,
                    "exchange_open": ex_open,
                    "rt_bias": rt_bias,
                    "rt_score": rt_score,
                    "oi_delta_5m": None
                    if (market_closed or fmicro.oi_delta_5m is None)
                    else round(fmicro.oi_delta_5m, 0),
                    "fut_oi_delta_15m": None if market_closed else fmicro.oi_delta_15m,
                    "oi_regime": None if market_closed else fmicro.oi_regime,
                    "er_13": 0.0 if market_closed else round(snap.er_13, 2),
                    "adx14": 0.0 if market_closed else round(snap.adx14, 1),
                    "adx_min": float(prof.adx_min),
                    "atr14": 0.0 if market_closed else round(snap.atr14, 2),
                    "atr_pct": atr_pct,
                    "bars_count": 0 if market_closed else snap.bars_count,
                    "has_open_pos": bool(open_pos is not None),
                    "open_pos_side": open_pos_side,
                    "trades_today": sym_trades_today,
                    "gate_proximity": gate_prox,
                    "status_priority": status_priority,
                    "is_armed": bool(gate_prox.startswith("Ready")),
                    "opt_pos": opt_pos,
                }
                radar.append(row)
                if prof_key in ("CRUDEOIL", "NATGASMINI"):
                    mcx_tickers[prof_key] = {
                        "symbol": sym,
                        "label": "CRUDE" if prof_key == "CRUDEOIL" else "NATGAS",
                        "exchange": "MCX_FO",
                        "ltp": round(ltp, 2),
                        "chg_pct": round(chg_pct, 2) if chg_pct is not None else None,
                        "vwap": 0.0 if market_closed else round(snap.vwap, 2),
                        "ema_bias": ema_bias,
                    }
            radar.sort(key=lambda r: int(r.get("status_priority", 4)))
        else:
            for prof_key, sym, lane_val in (
                ("CRUDEOIL", "CRUDEOIL", m.Lane.MCX_CRUDE.value),
                ("NATGASMINI", "NATGASMINI", m.Lane.MCX_NATGAS.value),
            ) + tuple(
                ("NSE_STOCK", s, m.Lane.NSE_STOCKS.value) for s in cfg.STOCK_UNIVERSE
            ):
                prof = cfg.get_symbol_profile(sym, prof_key)
                radar.append(
                    default_radar_row(
                        sym,
                        prof_key,
                        lane_val,
                        prof.exchange,
                        prof.signal_timeframe_min,
                        "Market closed" if market_closed else "Warming up",
                        include_fut_oi=True,
                    )
                )

        tickers = [
            mcx_tickers.get(
                "CRUDEOIL", default_ticker_row("CRUDEOIL", "CRUDE", "MCX_FO")
            ),
            mcx_tickers.get(
                "NATGASMINI", default_ticker_row("NATGASMINI", "NATGAS", "MCX_FO")
            ),
            nifty_ticker,
        ]
        tick_age = (
            round((now_ist - self.feed.last_tick_ts).total_seconds(), 1)
            if self.feed.last_tick_ts
            else None
        )
        return {
            "server_ts": now_ist.isoformat(),
            "strategy_version": cfg.STRATEGY_VERSION,
            "checkpoint": cfg.STRATEGY_CHECKPOINT,
            "auto_start_hhmm": cfg.AUTO_START_HHMM,
            "auto_shutdown_enabled": cfg.AUTO_SHUTDOWN_ENABLED,
            "auto_shutdown_hhmm": mcx_shutdown_hhmm(now_ist),
            "standby_24x7": cfg.DAEMON_STANDBY_24X7,
            "token_expiry_iso": clock.next_token_expiry_ist(now_ist).isoformat(),
            "token_expiry_sec": int(clock.seconds_until_token_expiry(now_ist)),
            "port": cfg.DASHBOARD_PORT,
            "market_closed": market_closed,
            "ws_connected": self.feed.connected,
            "feed_state": (
                "MARKET_CLOSED"
                if market_closed
                else ("BOOTSTRAPPING" if self._bootstrapping else self.feed.state)
            ),
            "feed_last_error": self.feed.last_error,
            "feed_paused": self.feed_paused,
            "feed_paused_reason": self.feed_paused_reason,
            "reconnect_count": self.feed.reconnect_count,
            "dropped_ticks": self.feed.dropped_ticks,
            "out_of_order_frames": self.feed.out_of_order_frames,
            "subscribed_keys": len(self._subscribed_keys),
            "last_tick_ts": self.feed.last_tick_ts.isoformat()
            if self.feed.last_tick_ts
            else None,
            "tick_age_sec": tick_age,
            "feed_diagnostics": self.feed.diagnostics(),
            "ingress_telemetry": {
                "dropped_stale_ticks": int(getattr(self, "dropped_stale_ticks", 0)),
                "dropped_future_ticks": int(getattr(self.md, "dropped_future_ticks", 0)),
                "dropped_ooo_ticks": int(getattr(self.md, "dropped_ooo_ticks", 0)),
                "seeded_snapshots": int(getattr(self.md, "seeded_snapshots", 0)),
                "deduped_quotes": int(getattr(self.feed, "deduped_quotes", 0)),
                "bar_close_late_count": int(getattr(self, "bar_close_late_count", 0)),
                "bar_close_late_post_reconnect": int(
                    getattr(self, "bar_close_late_post_reconnect", 0)
                ),
            },
            "cache_status": self.resolver.cache_status(),
            "broker_market_telemetry": dict(self._broker_market_telemetry),
            "nse_futures_subscribed": len(self._symbol_to_futkey),
            "tickers": tickers,
            "radar": radar,
            **build_state_snapshot_tail(open_list, open_shadows, lane_status, cfg),
        }

    def request_restart(self, reason: str = "UI_RESTART") -> None:
        """Cleanly stops the current daemon and schedules a fresh instance after
        lock/port
        release.
        """
        if self._restart_requested:
            return
        self._restart_requested = True
        clean_reason = str(reason or "UI_RESTART").strip()[:80]
        self._stop_reason = "UI_RESTART"
        log.info(
            "Restart requested from Paper UI (reason=%s, pid=%d) — persisting state "
            "and scheduling relaunch.",
            clean_reason,
            os.getpid(),
        )
        with self._state_lock:
            try:
                self.positions.persist_open_positions()
            except (OSError, ValueError, TypeError, RuntimeError) as exc:
                log.warning("Open position persist before restart failed: %s", exc)
            try:
                self.shadow_lab.persist_state()
            except (OSError, ValueError, TypeError, RuntimeError) as exc:
                log.warning("Shadow state persist before restart failed: %s", exc)
            try:
                self.micro_shadow_lab.persist_state()
            except (OSError, ValueError, TypeError, RuntimeError) as exc:
                log.warning("Micro shadow state persist before restart failed: %s", exc)
            try:
                self.shadow.persist_state()
            except (OSError, ValueError, TypeError, RuntimeError) as exc:
                log.warning(
                    "Pending exit variant persist before restart failed: %s", exc
                )

        if os.environ.get("XPC_SERVICE_NAME") == "com.titanium.mcx.paper":
            # KeepAlive=true in com.titanium.mcx.paper.plist already respawns
            # daemon.py immediately on clean exit; spawning `launchctl kickstart
            # -k` races the respawn, SIGTERMs the new process, and trips
            # ThrottleInterval=10.
            log.info(
                "LaunchAgent com.titanium.mcx.paper KeepAlive will respawn after clean exit."
            )
        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._stop_event.set)
        else:
            self._stop_event.set()

    def _start_dashboard_thread(self) -> None:
        app = create_app(
            self.build_dashboard_state,
            cfg.REPORTS_DIR,
            restart_handler=self.request_restart,
            lane_pause_handler=self.toggle_lane_pause,
            flatten_handler=self.manual_flatten_position,
            flatten_all_handler=self.manual_flatten_all,
            state_lock=self._state_lock,
        )
        self._dashboard_notify = getattr(app, "notify_live_update", None)
        th = threading.Thread(
            target=lambda: run_dashboard_server(
                app, cfg.DASHBOARD_HOST, cfg.DASHBOARD_PORT
            ),
            name="expansion_paper_ui",
            daemon=True,
        )
        th.start()
        log.info(
            "Paper UI started on http://%s:%d", cfg.DASHBOARD_HOST, cfg.DASHBOARD_PORT
        )

    def _restore_risk_from_trades_ledger(self, today_iso: str) -> int:
        trades_file = cfg.REPORTS_DIR / "trades.jsonl"
        if not trades_file.is_file():
            return 0
        prev_paused = set(getattr(self.risk, "_manual_lane_paused", set()))
        records: list[dict[str, Any]] = []
        for line in trades_file.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
                if isinstance(rec, dict):
                    records.append(rec)
            except (json.JSONDecodeError, ValueError, TypeError) as exc:
                log.warning(
                    "Skipping malformed trades.jsonl row during risk restore: %s", exc
                )
        self.risk, replayed = restore_risk_manager(
            records,
            today_iso,
            prev_paused=prev_paused,
            on_error=lambda exc: log.warning(
                "Skipping malformed trades.jsonl row during risk restore: %s", exc
            ),
        )
        self.strategy.risk = self.risk
        return replayed

    def _collect_bootstrap_targets(
        self, today: date, nse_open: bool, mcx_open: bool
    ) -> tuple[
        dict[str, tuple[str, str]],
        dict[str, str],
        dict[str, str],
        list[str],
        list[tuple[str, str]],
        list[tuple[str, str, str, cfg.AssetProfile]],
        list[tuple[str, str, str, int]],
    ]:
        new_underlying_map: dict[str, tuple[str, str]] = {}
        new_symbol_to_ukey: dict[str, str] = {}
        new_symbol_to_futkey: dict[str, str] = {}
        sub_keys: list[str] = [cfg.NIFTY_SPOT_KEY]
        stock_prof = cfg.get_symbol_profile("", "NSE_STOCK")
        stf = stock_prof.signal_timeframe_min
        stock_entries: list[tuple[str, str]] = []
        mcx_entries: list[tuple[str, str, str, cfg.AssetProfile]] = []
        fetch_specs: list[tuple[str, str, str, int]] = [
            (cfg.NIFTY_SPOT_KEY, "minutes", "15", 7)
        ]

        if nse_open:
            for sym in cfg.STOCK_UNIVERSE:
                ekey = self.resolver.equity_key(sym)
                if not ekey:
                    continue
                new_underlying_map[ekey] = ("NSE_STOCK", sym)
                new_symbol_to_ukey[sym] = ekey
                sub_keys.append(ekey)
                nse_fut = self.resolver.nearest_future(sym, as_of=today, min_dte=1)
                if nse_fut:
                    _, nse_fkey, _, _, _ = nse_fut
                    new_symbol_to_futkey[sym] = nse_fkey
                    sub_keys.append(nse_fkey)
                stock_entries.append((sym, ekey))
                fetch_specs.append((ekey, "minutes", "1", 1))
                fetch_specs.append((ekey, "minutes", str(stf), 5 if stf == 5 else 7))

        if mcx_open:
            for mcx_sym, prof_key in (
                ("CRUDEOIL", "CRUDEOIL"),
                ("NATURALGAS", "NATGASMINI"),
            ):
                fut = self.resolver.nearest_future(mcx_sym, min_dte=2)
                if not fut:
                    continue
                _, fkey, _, _, _ = fut
                sym_name = mcx_sym if prof_key == "CRUDEOIL" else "NATGASMINI"
                prof = cfg.get_symbol_profile(sym_name, prof_key)
                new_underlying_map[fkey] = (prof_key, sym_name)
                new_symbol_to_ukey[sym_name] = fkey
                new_symbol_to_futkey[sym_name] = fkey
                sub_keys.append(fkey)
                mtf = prof.signal_timeframe_min
                mcx_entries.append((sym_name, prof_key, fkey, prof))
                fetch_specs.append((fkey, "minutes", "1", 1))
                fetch_specs.append((fkey, "minutes", str(mtf), 5 if mtf == 5 else 7))
                fetch_specs.append((fkey, "days", "1", 45))

        return (
            new_underlying_map,
            new_symbol_to_ukey,
            new_symbol_to_futkey,
            sub_keys,
            stock_entries,
            mcx_entries,
            fetch_specs,
        )

    @staticmethod
    def _fetch_candle_cache(
        fetch_specs: list[tuple[str, str, str, int]],
    ) -> dict[tuple[str, str, str, int], list[m.Bar]]:
        candle_cache: dict[tuple[str, str, str, int], list[m.Bar]] = {}
        with ThreadPoolExecutor(max_workers=4) as pool:
            fut_map = {
                pool.submit(_fetch_v3_candles, *spec): spec for spec in fetch_specs
            }
            for fut_item, spec in fut_map.items():
                try:
                    candle_cache[spec] = fut_item.result()
                except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
                    log.warning("Parallel candle seed failed (%s): %s", spec, exc)
                    candle_cache[spec] = []
        return candle_cache

    def _set_prev_day_levels_from_bars(
        self, key: str, bars: list[m.Bar], today: date
    ) -> None:
        prev_bars = [b for b in bars if b.ts.date() < today]
        if not prev_bars:
            return
        last_prev_day = prev_bars[-1].ts.date()
        day_bars = [b for b in prev_bars if b.ts.date() == last_prev_day]
        self.md.set_daily_levels(
            key,
            max(b.high for b in day_bars),
            min(b.low for b in day_bars),
            day_bars[-1].close,
            day_bars[-1].close,
        )

    def _seed_stock_series(
        self,
        stock_entries: list[tuple[str, str]],
        stock_prof: cfg.AssetProfile,
        candle_cache: dict[tuple[str, str, str, int], list[m.Bar]],
        today: date,
        now_ist: datetime,
    ) -> None:
        stf = stock_prof.signal_timeframe_min
        for _sym, ekey in stock_entries:
            self.md.ensure_series(ekey, 1, stock_prof.ema_fast, stock_prof.ema_slow)
            self.md.seed_bars(
                ekey,
                1,
                candle_cache.get((ekey, "minutes", "1", 1), []),
                stock_prof.ema_fast,
                stock_prof.ema_slow,
                now=now_ist,
            )
            self.md.ensure_series(ekey, stf, stock_prof.ema_fast, stock_prof.ema_slow)
            sb = candle_cache.get((ekey, "minutes", str(stf), 5 if stf == 5 else 7), [])
            self.md.seed_bars(
                ekey, stf, sb, stock_prof.ema_fast, stock_prof.ema_slow, now=now_ist
            )
            self._set_prev_day_levels_from_bars(ekey, sb, today)

    def _seed_mcx_series(
        self,
        mcx_entries: list[tuple[str, str, str, cfg.AssetProfile]],
        candle_cache: dict[tuple[str, str, str, int], list[m.Bar]],
        today: date,
        now_ist: datetime,
    ) -> None:
        for _sym_name, _prof_key, fkey, prof in mcx_entries:
            mtf = prof.signal_timeframe_min
            self.md.ensure_series(fkey, 1, prof.ema_fast, prof.ema_slow)
            self.md.seed_bars(
                fkey,
                1,
                candle_cache.get((fkey, "minutes", "1", 1), []),
                prof.ema_fast,
                prof.ema_slow,
                now=now_ist,
            )
            self.md.ensure_series(fkey, mtf, prof.ema_fast, prof.ema_slow)
            mbars = candle_cache.get(
                (fkey, "minutes", str(mtf), 5 if mtf == 5 else 7), []
            )
            self.md.seed_bars(
                fkey, mtf, mbars, prof.ema_fast, prof.ema_slow, now=now_ist
            )
            daily_bars = [
                b
                for b in candle_cache.get((fkey, "days", "1", 45), [])
                if b.ts.date() < today
            ]
            if daily_bars:
                ema20 = daily_bars[0].close
                alpha = 2.0 / 21.0
                for db in daily_bars[1:]:
                    ema20 = alpha * db.close + (1.0 - alpha) * ema20
                last_d = daily_bars[-1]
                self.md.set_daily_levels(
                    fkey, last_d.high, last_d.low, last_d.close, ema20
                )
            else:
                self._set_prev_day_levels_from_bars(fkey, mbars, today)

    def _seed_option_bands_and_open_keys(
        self, sub_keys: list[str], today: date, today_iso: str, now_ist: datetime
    ) -> None:
        for ukey, (prof_key, sym) in list(self._underlying_map.items()):
            prof = cfg.get_symbol_profile(sym, prof_key)
            snap_u = self.md.snapshot(ukey, prof.signal_timeframe_min)
            ref_px = snap_u.last_bar.close if snap_u.last_bar else 0.0
            exp = (
                self.resolver.resolve_aligned_expiry(
                    sym, prof.min_dte_trading_days, today
                )
                if hasattr(self.resolver, "resolve_aligned_expiry")
                else self.resolver.nearest_valid_expiry(
                    sym, prof.min_dte_trading_days, today
                )
            )
            if ref_px <= 0 or exp is None:
                continue
            for opt_side in (m.Side.CE, m.Side.PE):
                for oc in self.resolver.resolve_strike_band(
                    sym, ref_px, opt_side, exp, width=3
                ):
                    sub_keys.append(oc.instrument_key)
                    self._opt_key_meta[oc.instrument_key] = (sym, float(oc.strike))
                    self.md.ensure_series(oc.instrument_key, 5)
        for pos in self.positions.open_positions.values():
            sub_keys.append(pos.contract.instrument_key)
            self.md.ensure_series(pos.contract.instrument_key, 5)
            if pos.entry_ts.date() < today:
                pos.pending_exit_reason = pos.pending_exit_reason or "EXIT_EOD"
                self.positions.persist_open_positions()
        for shadow in self.shadow_lab.open_shadows.values():
            sub_keys.append(shadow.contract.instrument_key)
            self.md.ensure_series(shadow.contract.instrument_key, 5)
            if shadow.entry_ts.date() < today:
                shadow.pending_exit_reason = shadow.pending_exit_reason or "EXIT_EOD"
        for mshadow in self.micro_shadow_lab.open_shadows.values():
            sub_keys.append(mshadow.contract.instrument_key)
            self.md.ensure_series(mshadow.contract.instrument_key, 5)
            if mshadow.entry_ts.date() < today:
                mshadow.pending_exit_reason = mshadow.pending_exit_reason or "EXIT_EOD"
        self.shadow.flatten_all(
            "EXIT_EOD", self.md, now_ist, before_day=today_iso, force_mark=True
        )
        sub_keys.extend(self.shadow.active_contract_keys())

    def _bootstrap_instruments_and_candles(self) -> tuple[list[str], list[str]]:
        """Refreshes BOD master, candles, and returns
        (new_sub_keys, stale_unsub_keys).
        """
        now_ist = clock.now_ist()
        today = now_ist.date()
        today_iso = today.isoformat()

        # Refresh external data outside _state_lock so UI never blocks
        self.resolver.refresh_holidays_from_upstox()
        n_rec = self.resolver.refresh_bod_master()
        self.resolver.refresh_ban_and_earnings()
        self._refresh_broker_market_telemetry(now_ist)

        nse_open = not self.resolver.is_exchange_holiday(today, "NSE_FO")
        mcx_open = not self.resolver.is_exchange_holiday(today, "MCX_FO")
        (
            new_underlying_map,
            new_symbol_to_ukey,
            new_symbol_to_futkey,
            sub_keys,
            stock_entries,
            mcx_entries,
            fetch_specs,
        ) = self._collect_bootstrap_targets(today, nse_open, mcx_open)
        hm = clock.hhmm(now_ist)

        def _spec_exchange_open(spec: tuple[str, str, str, int]) -> bool:
            ikey = spec[0]
            if ikey.startswith("MCX_"):
                return hm >= 900
            return hm >= 915

        if self._seeded_candle_cache_day != today_iso:
            self._seeded_candle_cache = {}
            self._seeded_candle_cache_day = today_iso
            self._bootstrap_retry_count = 0
        missing_specs = [
            spec for spec in fetch_specs if not self._seeded_candle_cache.get(spec)
        ]
        fresh_cache: dict[tuple[str, str, str, int], list[m.Bar]] = {}
        if missing_specs:
            fresh_cache = self._fetch_candle_cache(missing_specs)
            for spec, bars in fresh_cache.items():
                if bars and (spec[1] == "days" or _spec_exchange_open(spec)):
                    self._seeded_candle_cache[spec] = bars
        candle_cache = {
            spec: (fresh_cache.get(spec) or self._seeded_candle_cache.get(spec, []))
            for spec in fetch_specs
        }

        required_specs = [spec for spec in fetch_specs if _spec_exchange_open(spec)]
        seeded_series = sum(1 for bars in candle_cache.values() if bars)
        seeded_required = sum(
            1 for spec in required_specs if candle_cache.get(spec)
        )
        nifty_spec = (cfg.NIFTY_SPOT_KEY, "minutes", "15", 7)
        nifty_ok = (nifty_spec not in required_specs) or bool(
            candle_cache.get(nifty_spec)
        )
        min_expected_series = (
            max(1, int(len(required_specs) * 0.85)) if required_specs else 0
        )
        all_exchanges_ready = (not nse_open or hm >= 915) and (
            not mcx_open or hm >= 900
        )
        bootstrap_complete = all_exchanges_ready and (
            (not required_specs)
            or (nifty_ok and seeded_required >= min_expected_series)
        )

        with self._state_lock:
            self._bootstrap_last_attempt_mono = time.monotonic()
            if bootstrap_complete:
                self._bootstrap_day = today_iso
                self._bootstrap_needs_retry = False
                self._bootstrap_preopen_waiting = False
                self._bootstrap_retry_count = 0
            elif not all_exchanges_ready:
                self._bootstrap_needs_retry = True
                self._bootstrap_preopen_waiting = True
                self._bootstrap_retry_count = 0
            else:
                self._bootstrap_needs_retry = True
                self._bootstrap_preopen_waiting = False
                self._bootstrap_retry_count += 1
            self._underlying_map = new_underlying_map
            self._symbol_to_ukey = new_symbol_to_ukey
            self._symbol_to_futkey = new_symbol_to_futkey
            loaded_pos = self.positions.load_open_positions(
                merge_only=bool(self.positions.open_positions)
            )
            replayed = self._restore_risk_from_trades_ledger(today_iso)
            self.execution.prune_old_orders(today)
            self.strategy.prune_seen_keys(today_iso)

            self.md.ensure_series(cfg.NIFTY_SPOT_KEY, 15, 9, 21)
            self.md.seed_bars(
                cfg.NIFTY_SPOT_KEY,
                15,
                candle_cache.get((cfg.NIFTY_SPOT_KEY, "minutes", "15", 7), []),
                now=now_ist,
            )
            self._seed_stock_series(
                stock_entries, cfg.get_symbol_profile("", "NSE_STOCK"), candle_cache, today, now_ist
            )
            self._seed_mcx_series(mcx_entries, candle_cache, today, now_ist)
            self._seed_option_bands_and_open_keys(sub_keys, today, today_iso, now_ist)

            unique_keys = list(dict.fromkeys(sub_keys))
            keep_set = set(unique_keys)
            stale_keys = sorted(self._subscribed_keys - keep_set)
            self._subscribed_keys = keep_set
            for k in stale_keys:
                self._opt_key_meta.pop(k, None)
            self._last_presub_mono.clear()
            self._last_presub_spot.clear()
            self.md.prune_instruments(keep_set)

        log.info(
            "BOD master loaded (%d contracts, NSE=%s MCX=%s), seeded %d/%d candle "
            "series, recovered %d open positions, replayed %d trades, pruned %d stale "
            "keys",
            n_rec,
            "OPEN" if nse_open else "HOLIDAY",
            "OPEN" if mcx_open else "HOLIDAY",
            seeded_series,
            len(fetch_specs),
            loaded_pos,
            replayed,
            len(stale_keys),
        )
        if not bootstrap_complete:
            if not all_exchanges_ready:
                log.info(
                    "Bootstrap pre-open (%d/%d series seeded) — will finalize once NSE opens at 09:15 IST",
                    seeded_series,
                    len(fetch_specs),
                )
            else:
                log.warning(
                    "Bootstrap candle seeding incomplete (%d/%d series seeded; token "
                    "likely expired) — will auto-retry once feed/token recovers",
                    seeded_series,
                    len(fetch_specs),
                )
        return unique_keys, stale_keys

    def _execute_exit(
        self,
        trade_id: str,
        exit_reason: str,
        now: datetime,
        *,
        force_mark: bool = False,
    ) -> None:
        pos = self.positions.open_positions.get(trade_id)
        if pos is None:
            return
        q = self.md.latest_quote(pos.contract.instrument_key)
        is_target_exit = exit_reason == "EXIT_RUNG3_TARGET" and not pos.pending_exit_reason
        if not pos.pending_exit_reason and not is_target_exit:
            pos.pending_exit_reason = exit_reason
            self.positions.persist_open_positions()
        eff_reason = pos.pending_exit_reason or exit_reason
        profile = cfg.get_symbol_profile(pos.symbol, pos.profile_key)
        exit_max_age = (
            effective_quote_max_age(q) if q is not None else float(cfg.MAX_FEED_AGE_SEC)
        )
        if q is None or not q.is_fresh(now, exit_max_age):
            if not force_mark:
                return
            pos.entry_telemetry["exit_mark_source"] = "STALE_LAST_KNOWN"
            mark_px = (
                (q.bid if (q and q.bid > 0) else 0.0)
                or pos.last_live_bid
                or pos.entry_fill
            )
            q = m.Quote(
                instrument_key=pos.contract.instrument_key,
                ts=now,
                ltp=mark_px,
                bid=mark_px,
                ask=mark_px + pos.tick_size,
                bid_depth=(m.DepthLevel(mark_px, max(pos.total_units, pos.lots), 1),),
            )
        fill = self.execution.submit_paper_order(
            lane=pos.lane,
            profile=profile,
            symbol=pos.symbol,
            contract=pos.contract,
            order_side=m.OrderSide.SELL,
            lots=pos.lots,
            quote=q,
            now=now,
            is_exit=True,
            exit_reason=eff_reason,
        )
        if not fill.filled_lots:
            return
        if pos.tick_trail_complete and (
            not pos.tick_trail or pos.tick_trail[-1][0] != now.isoformat()
        ):
            exit_bid = book_price(q, pos.contract, m.OrderSide.SELL, pos.lots, is_exit=True)
            if exit_bid is not None:
                underlying = self.md.latest_quote(
                    self._symbol_to_ukey.get(pos.symbol, "")
                )
                pos.tick_trail.append(
                    (now.isoformat(), exit_bid, underlying.ltp if underlying else 0.0)
                )
        u_exit_q = self.md.latest_quote(self._symbol_to_ukey.get(pos.symbol, ""))
        u_exit_px = u_exit_q.ltp if (u_exit_q is not None and u_exit_q.ltp > 0) else None
        closed = self.positions.close_position(
            trade_id,
            fill,
            underlying_exit_px=u_exit_px,
            exit_top5_bid_qty=(int(q.top5_bid_qty) if (q and q.bid_depth) else None),
        )
        self._last_5m_eval_bucket.pop(trade_id, None)
        self.risk.record_closed_trade(closed, profile)
        self.shadow.evaluate_closed_trade(closed, track_open=True)
        if self._dashboard_notify is not None:
            try:
                self._dashboard_notify()
            except (OSError, RuntimeError, ValueError, TypeError) as exc:
                log.debug("Dashboard notify failed after close: %s", exc)
        log.info(
            "CLOSED %s %s (%s | %s) net=Rs%.2f (%.2fR)",
            closed.symbol,
            closed.trading_symbol,
            closed.exit_reason,
            closed.exit_stage,
            closed.net_pnl_inr,
            closed.net_r,
        )

    def _underlying_trend_context(
        self, symbol: str, profile_key: str, side: m.Side, now: datetime
    ) -> tuple[bool, float | None]:
        u_key = self._symbol_to_ukey.get(symbol, "")
        if not u_key:
            return False, None
        prof = cfg.get_symbol_profile(symbol, profile_key)
        u_snap = self.md.snapshot(u_key, prof.signal_timeframe_min)
        u_q = self.md.latest_quote(u_key)
        u_ltp = (
            u_q.ltp
            if (u_q is not None and u_q.is_fresh(now, cfg.MAX_FEED_AGE_SEC) and u_q.ltp > 0)
            else (u_snap.last_bar.close if u_snap.last_bar is not None else 0.0)
        )
        holding_trend = False
        if u_ltp > 0 and u_snap.vwap > 0 and u_snap.ema_fast > 0 and u_snap.ema_slow > 0:
            if side == m.Side.CE:
                holding_trend = u_snap.ema_fast > u_snap.ema_slow and u_ltp > u_snap.vwap
            else:
                holding_trend = u_snap.ema_fast < u_snap.ema_slow and u_ltp < u_snap.vwap
        u_ms = self.md.microstructure(u_key, now=now)
        u_ofi_z = u_ms.ofi_z if u_ms.ofi_ready else None
        return holding_trend, u_ofi_z

    def _evaluate_5m_clock_guards(self, now: datetime) -> None:
        """Drives PositionManager & ShadowLab on_5m_bar_close on the 5m clock so
        illiquid options with zero prints cannot bypass EXIT_DEAD_TRADE or
        EXIT_IV_CRUSH_STALL. Requires >=240s elapsed since entry before first bar
        increment so late-bucket entries are not penalized.
        """
        bucket = now.replace(minute=(now.minute // 5) * 5, second=0, microsecond=0)
        bucket_iso = bucket.isoformat()
        for tid, pos in list(self.positions.open_positions.items()):
            if bucket <= pos.entry_ts or (now - pos.entry_ts).total_seconds() < 240.0:
                continue
            if (
                pos.last_5m_eval_bucket_iso == bucket_iso
                or self._last_5m_eval_bucket.get(tid) == bucket
            ):
                continue
            self._last_5m_eval_bucket[tid] = bucket
            pos.last_5m_eval_bucket_iso = bucket_iso
            q = self.md.latest_quote(pos.contract.instrument_key)
            q_max_age = (
                effective_quote_max_age(q)
                if q is not None
                else float(cfg.MAX_FEED_AGE_SEC)
            )
            if q is not None and q.is_fresh(now, q_max_age):
                live_bid = q.bid if q.bid > 0 else 0.0
            else:
                last_bid = pos.last_live_bid if pos.last_live_bid is not None else 0.0
                live_bid = float(last_bid) if last_bid > 0 else 0.0
            live_iv = self.md.microstructure(pos.contract.instrument_key, now=now).iv
            holding_trend, u_ofi_z = self._underlying_trend_context(
                pos.symbol, pos.profile_key, pos.contract.side, now
            )
            rsn = self.positions.on_5m_bar_close(
                tid,
                live_bid,
                live_iv=live_iv,
                holding_trend=holding_trend,
                u_ofi_z=u_ofi_z,
                now=now,
            )
            if rsn:
                self._execute_exit(tid, rsn, now)

        for lab in (self.shadow_lab, self.micro_shadow_lab):
            for sid, sp in list(lab.open_shadows.items()):
                if bucket <= sp.entry_ts or (now - sp.entry_ts).total_seconds() < 240.0:
                    continue
                if (
                    sp.last_5m_eval_bucket_iso == bucket_iso
                    or self._last_5m_eval_bucket.get(sid) == bucket
                ):
                    continue
                self._last_5m_eval_bucket[sid] = bucket
                sp.last_5m_eval_bucket_iso = bucket_iso
                q = self.md.latest_quote(sp.contract.instrument_key)
                q_max_age = (
                    effective_quote_max_age(q)
                    if q is not None
                    else float(cfg.MAX_FEED_AGE_SEC)
                )
                if q is not None and q.is_fresh(now, q_max_age):
                    s_bid = (
                        q.bid
                        if q.bid > 0
                        else (book_price(q, sp.contract, m.OrderSide.SELL, sp.lots, is_exit=True) or 0.0)
                    )
                else:
                    s_bid = sp.last_live_bid if (sp.last_live_bid or 0.0) > 0 else 0.0
                live_iv = self.md.microstructure(sp.contract.instrument_key, now=now).iv
                holding_trend, u_ofi_z = self._underlying_trend_context(
                    sp.symbol, sp.profile_key, sp.contract.side, now
                )
                closed_sh = lab.on_5m_bar_close(
                    sp.contract.instrument_key,
                    s_bid,
                    now,
                    live_iv=live_iv,
                    shadow_id=sid,
                    holding_trend=holding_trend,
                    u_ofi_z=u_ofi_z,
                )
                for rec in closed_sh:
                    self._last_5m_eval_bucket.pop(rec.get("shadow_id", ""), None)

        self.shadow.on_5m_bar_close(
            now, self.md, trend_ctx_fn=self._underlying_trend_context
        )

    def _manage_underlying_sl_tick(
        self, tid: str, pos: m.Position, quote: m.Quote, now: datetime
    ) -> None:
        if not (pos.underlying_sl_active and not exits.is_profit_locked(pos)):
            return
        if exits.is_catastrophic_underlying_breach(
            pos.contract.side, quote.ltp, pos.underlying_entry, pos.underlying_sl
        ):
            self._execute_exit(tid, "EXIT_UNDERLYING_SL", now)
            return
        u_breached = (
            pos.contract.side == m.Side.CE and quote.ltp <= pos.underlying_sl
        ) or (pos.contract.side == m.Side.PE and quote.ltp >= pos.underlying_sl)
        prev_u_breach = pos.u_sl_breach_ticks
        if u_breached:
            pos.u_sl_breach_ticks += 1
            if pos.u_sl_breach_ticks >= 2:
                self._execute_exit(tid, "EXIT_UNDERLYING_SL", now)
        else:
            pos.u_sl_breach_ticks = 0
        if (
            pos.u_sl_breach_ticks != prev_u_breach
            and tid in self.positions.open_positions
        ):
            self.positions.persist_open_positions()

    def _manage_open_positions_on_tick(self, quote: m.Quote, now: datetime) -> None:
        for tid, pos in list(self.positions.open_positions.items()):
            u_key = self._symbol_to_ukey.get(pos.symbol, "")
            if quote.instrument_key == pos.contract.instrument_key:
                u_q = self.md.latest_quote(u_key)
                u_ltp = (
                    u_q.ltp
                    if u_q and u_q.is_fresh(now, max(float(cfg.MAX_FEED_AGE_SEC), 30.0))
                    else 0.0
                )
                opt_micro = self.md.microstructure(pos.contract.instrument_key, now=now)
                prof = cfg.get_symbol_profile(pos.symbol, pos.profile_key)
                qty_mult = 1 if prof.exchange == "MCX_FO" else pos.contract.lot_size
                top_bid = quote.bid if quote.bid > 0 else quote.ltp
                top_bid_qty = quote.bid_depth[0].qty if quote.bid_depth else 0
                sized_bid = book_price(
                    quote, pos.contract, m.OrderSide.SELL, pos.lots, is_exit=True
                )
                u_breached_now = u_ltp > 0 and (
                    (pos.contract.side == m.Side.CE and u_ltp <= pos.underlying_sl)
                    or (pos.contract.side == m.Side.PE and u_ltp >= pos.underlying_sl)
                )
                air_pocket = bool(
                    not u_breached_now
                    and sized_bid is not None
                    and sized_bid > 0
                    and quote.bid > 0
                    and top_bid > pos.current_opt_sl
                    and top_bid_qty >= qty_mult
                    and sized_bid < top_bid * 0.85
                )
                if air_pocket:
                    if pos.pending_exit_reason:
                        self._execute_exit(tid, pos.pending_exit_reason, now)
                    continue
                eval_bid = (
                    top_bid
                    if top_bid > 0
                    else (sized_bid or 0.0)
                )
                tick_rsn = self.positions.on_tick(
                    tid,
                    eval_bid,
                    u_ltp,
                    now,
                    opt_micro=opt_micro,
                    executable_bid=sized_bid or 0.0,
                    count_underlying_breach=not bool(
                        u_key and u_key in self._subscribed_keys
                    ),
                )
                rsn = pos.pending_exit_reason
                if not rsn and tick_rsn and (
                    (sized_bid is not None and sized_bid > 0) or tick_rsn != "EXIT_RUNG3_TARGET"
                ):
                    rsn = tick_rsn
                if rsn:
                    self._execute_exit(tid, rsn, now)
            elif u_key and quote.instrument_key == u_key and quote.ltp > 0:
                self._manage_underlying_sl_tick(tid, pos, quote, now)

    def _manage_shadow_positions_on_tick(self, quote: m.Quote, now: datetime) -> None:
        for lab in (self.shadow_lab, self.micro_shadow_lab):
            if not lab.open_shadows:
                continue
            shadow_bid = 0.0
            u_ltp_sh = 0.0
            sh_micro = None
            for sp in lab.open_shadows.values():
                if sp.contract.instrument_key == quote.instrument_key:
                    u_key = self._symbol_to_ukey.get(sp.symbol, "")
                    u_q = self.md.latest_quote(u_key)
                    u_ltp_sh = (
                        u_q.ltp
                        if u_q and u_q.is_fresh(now, max(float(cfg.MAX_FEED_AGE_SEC), 30.0))
                        else 0.0
                    )
                    sized_sh = book_price(
                        quote, sp.contract, m.OrderSide.SELL, sp.lots, is_exit=True
                    )
                    shadow_bid = (
                        sized_sh
                        if (sized_sh is not None and sized_sh > 0)
                        else (quote.bid if quote.bid > 0 else (quote.ltp or 0.0))
                    )
                    sh_micro = self.md.microstructure(sp.contract.instrument_key, now=now)
                    break
            closed_sh = lab.on_tick(
                quote.instrument_key,
                shadow_bid,
                u_ltp_sh,
                now,
                opt_micro=sh_micro,
                count_underlying_breach=False,
            )
            for rec in closed_sh:
                self._last_5m_eval_bucket.pop(rec.get("shadow_id", ""), None)
            if quote.instrument_key in self._underlying_map:
                _, u_sym_sh = self._underlying_map[quote.instrument_key]
                closed_u_sh = lab.on_underlying_tick(
                    u_sym_sh, quote.ltp, self.md, now
                )
                for rec in closed_u_sh:
                    self._last_5m_eval_bucket.pop(rec.get("shadow_id", ""), None)

        if self.shadow.has_pending_for(quote.instrument_key):
            pv_bid = quote.bid if quote.bid > 0 else (quote.ltp or 0.0)
            if pv_bid > 0:
                pv_u_ltp = 0.0
                for pv in self.shadow.pending_variants.values():
                    if pv.contract_key == quote.instrument_key:
                        pv_ukey = self._symbol_to_ukey.get(pv.symbol, "")
                        pv_uq = self.md.latest_quote(pv_ukey)
                        if pv_uq and pv_uq.is_fresh(
                            now, max(float(cfg.MAX_FEED_AGE_SEC), 30.0)
                        ):
                            pv_u_ltp = pv_uq.ltp
                        break
                pv_micro = self.md.microstructure(quote.instrument_key, now=now)
                self.shadow.on_tick(
                    quote.instrument_key,
                    pv_bid,
                    now,
                    underlying_ltp=pv_u_ltp,
                    quote=quote,
                    opt_micro=pv_micro,
                )
        if (
            self.shadow.pending_variants
            and quote.instrument_key in self._underlying_map
            and quote.ltp > 0
        ):
            _, u_sym_pv = self._underlying_map[quote.instrument_key]
            self.shadow.on_underlying_tick(u_sym_pv, quote.ltp, self.md, now)

    def _presubscribe_drifting_strikes(
        self,
        quote: m.Quote,
        now: datetime,
        sub_to_add: list[str],
        sub_to_drop: list[str] | None = None,
        *,
        cooldown_sec: float = 30.0,
        move_pct_thresh: float = 0.003,
        max_opt_keys_per_sym: int = 18,
        evict_width: int = 5,
    ) -> None:
        trade_age = (now - quote.trade_ts).total_seconds()
        if not (
            quote.instrument_key in self._underlying_map
            and not self.feed_paused
            and self.feed.connected
            and -5.0 <= trade_age <= cfg.MAX_FEED_AGE_SEC
            and 0 < quote.bid <= quote.ask
        ):
            return
        u_prof_key, u_sym = self._underlying_map[quote.instrument_key]
        if quote.ltp <= 0:
            return

        now_m = time.monotonic()
        last_spot = self._last_presub_spot.get(u_sym, 0.0)
        last_mono = self._last_presub_mono.get(u_sym)
        if last_spot > 0.0 and last_mono is not None:
            moved_frac = abs(quote.ltp - last_spot) / last_spot
            if moved_frac < move_pct_thresh or (now_m - last_mono) < cooldown_sec:
                return

        u_prof = cfg.get_symbol_profile(u_sym, u_prof_key)
        u_exp = (
            self.resolver.resolve_aligned_expiry(
                u_sym, u_prof.min_dte_trading_days, now.date()
            )
            if hasattr(self.resolver, "resolve_aligned_expiry")
            else self.resolver.nearest_valid_expiry(
                u_sym, u_prof.min_dte_trading_days, now.date()
            )
        )
        if u_exp is None:
            return

        self._last_presub_mono[u_sym] = now_m
        self._last_presub_spot[u_sym] = float(quote.ltp)

        keep_keys: set[str] = set()
        for opt_side in (m.Side.CE, m.Side.PE):
            for oc in self.resolver.resolve_strike_band(
                u_sym, quote.ltp, opt_side, u_exp, width=evict_width
            ):
                if oc is not None:
                    keep_keys.add(oc.instrument_key)

        priority_keys = self._priority_instrument_keys()
        sym_opt_keys = [
            (k, meta[1])
            for k, meta in list(self._opt_key_meta.items())
            if meta[0] == u_sym and k in self._subscribed_keys
        ]
        evicted_keys: list[str] = []
        for k, _strike in sym_opt_keys:
            if k not in priority_keys and k not in keep_keys:
                evicted_keys.append(k)
        remaining = [
            (k, strike)
            for k, strike in sym_opt_keys
            if k not in evicted_keys and k not in priority_keys
        ]
        target_new: list[m.Contract] = []
        for opt_side in (m.Side.CE, m.Side.PE):
            for oc in self.resolver.resolve_strike_band(
                u_sym, quote.ltp, opt_side, u_exp, width=3
            ):
                if oc is not None and oc.instrument_key not in self._subscribed_keys:
                    target_new.append(oc)

        active_non_held_after = len(remaining) + len(target_new)
        if active_non_held_after > max_opt_keys_per_sym:
            target_new_keys = {oc.instrument_key for oc in target_new}
            candidates_to_shed = sorted(
                remaining,
                key=lambda item: (item[0] in target_new_keys, -abs(item[1] - quote.ltp)),
            )
            excess = active_non_held_after - max_opt_keys_per_sym
            for k, _strike in candidates_to_shed:
                if excess <= 0:
                    break
                evicted_keys.append(k)
                excess -= 1

        if evicted_keys:
            for k in evicted_keys:
                self._subscribed_keys.discard(k)
                self._opt_key_meta.pop(k, None)
            if sub_to_drop is not None:
                sub_to_drop.extend(evicted_keys)

        non_held_now = sum(
            1
            for k, meta in self._opt_key_meta.items()
            if meta[0] == u_sym and k in self._subscribed_keys and k not in priority_keys
        )
        for oc in sorted(target_new, key=lambda c: abs(c.strike - quote.ltp)):
            if non_held_now >= max_opt_keys_per_sym:
                break
            if oc.instrument_key not in self._subscribed_keys:
                self._subscribed_keys.add(oc.instrument_key)
                self._opt_key_meta[oc.instrument_key] = (u_sym, float(oc.strike))
                self.md.ensure_series(oc.instrument_key, 5)
                sub_to_add.append(oc.instrument_key)
                non_held_now += 1

    def _subscribe_bar_strikes(
        self,
        sym: str,
        prof: cfg.AssetProfile,
        ref_close: float,
        now: datetime,
        sub_to_add: list[str],
    ) -> None:
        exp = (
            self.resolver.resolve_aligned_expiry(
                sym, prof.min_dte_trading_days, now.date()
            )
            if hasattr(self.resolver, "resolve_aligned_expiry")
            else self.resolver.nearest_valid_expiry(
                sym, prof.min_dte_trading_days, now.date()
            )
        )
        if exp is None:
            return
        for opt_side in (m.Side.CE, m.Side.PE):
            for oc in self.resolver.resolve_strikes(sym, ref_close, opt_side, exp):
                if oc is not None and oc.instrument_key not in self._subscribed_keys:
                    self._subscribed_keys.add(oc.instrument_key)
                    self._opt_key_meta[oc.instrument_key] = (sym, float(oc.strike))
                    self.md.ensure_series(oc.instrument_key, 5)
                    sub_to_add.append(oc.instrument_key)

    def _execute_immediate_paper_entry(
        self,
        sig: m.Signal,
        prof: cfg.AssetProfile,
        lots: int,
        now: datetime,
        sub_to_add: list[str],
        *,
        fill_mode: str = "IMMEDIATE",
    ) -> bool:
        q = self.md.latest_quote(sig.contract.instrument_key)
        if q is None:
            self.strategy._emit(
                m.DecisionEvent(
                    now,
                    sig.lane,
                    sig.symbol,
                    sig.bar_ts,
                    m.DecisionStatus.INVALIDATED_PRE_EXEC,
                    "NO_OPTION_QUOTE",
                    detail=f"{sig.contract.trading_symbol} lots={lots}",
                    signal_id=sig.signal_id,
                    shadow_tags=sig.shadow_tags,
                )
            )
            return False
        # Paper execution realism: enforce full L5 depth coverage on entries
        # (thin-depth entries reject cleanly rather than filling phantom liquidity).
        eff_lots = max(1, int(lots))
        opt_max_age = effective_quote_max_age(q, is_exit=False)
        thin_depth_fill = False
        depth_coverage_pct = 100.0
        if q.is_fresh(now, opt_max_age):
            _, thin_depth_fill, depth_coverage_pct = book_price_with_depth(
                q,
                sig.contract,
                m.OrderSide.BUY,
                eff_lots,
                is_exit=False,
                allow_thin_fill=False,
                lane=sig.lane.value,
                opt_risk_pts=sig.opt_risk_pts,
            )
        entry_snap: dict[str, Any] | None = None
        if isinstance(sig.entry_telemetry, dict):
            snap_raw = sig.entry_telemetry.get("entry_params_snapshot")
            if isinstance(snap_raw, dict):
                entry_snap = dict(snap_raw)
                entry_snap["thin_depth_fill"] = bool(thin_depth_fill)
                entry_snap["depth_coverage_pct"] = round(float(depth_coverage_pct), 2)
                sig.entry_telemetry["entry_params_snapshot"] = entry_snap
        fill = self.execution.submit_paper_order(
            lane=sig.lane,
            profile=prof,
            symbol=sig.symbol,
            contract=sig.contract,
            order_side=m.OrderSide.BUY,
            lots=eff_lots,
            quote=q,
            now=now,
            opt_risk_pts=sig.opt_risk_pts,
            entry_params_snapshot=entry_snap,
        )
        if not fill.filled_lots:
            self.strategy._emit(
                m.DecisionEvent(
                    now,
                    sig.lane,
                    sig.symbol,
                    sig.bar_ts,
                    m.DecisionStatus.INVALIDATED_PRE_EXEC,
                    "REJECTED_EXECUTION",
                    detail=(
                        f"{sig.contract.trading_symbol} req_lots={lots} "
                        f"eff_lots={eff_lots}"
                    ),
                    signal_id=sig.signal_id,
                    shadow_tags=sig.shadow_tags,
                )
            )
            return False
        extra_tel: dict[str, Any] = {
            "fill_mode": fill_mode,
            "thin_depth_fill": bool(thin_depth_fill),
            "depth_coverage_pct": round(float(depth_coverage_pct), 2),
        }
        self.positions.open_position(sig, fill, extra_telemetry=extra_tel)
        self.md.ensure_series(sig.contract.instrument_key, 5)
        if sig.contract.instrument_key not in self._subscribed_keys:
            self._subscribed_keys.add(sig.contract.instrument_key)
            sub_to_add.append(sig.contract.instrument_key)
        if self._dashboard_notify is not None:
            try:
                self._dashboard_notify()
            except (OSError, RuntimeError, ValueError, TypeError) as exc:
                log.debug("Dashboard notify failed after entry: %s", exc)
        log.info(
            "OPENED PAPER %s %s %s @ %.2f (%s)",
            fill_mode,
            sig.symbol,
            sig.contract.trading_symbol,
            fill.fill_price,
            sig.setup_reason,
        )
        return True

    def _handle_closed_underlying_bar(
        self, bar: m.Bar, now: datetime, sub_to_add: list[str]
    ) -> None:
        prof_key, sym = self._underlying_map[bar.instrument_key]
        prof = cfg.get_symbol_profile(sym, prof_key)
        if bar.timeframe_min != prof.signal_timeframe_min:
            return
        seg_map = getattr(self.feed, "segment_status", None) or {}
        seg_state = seg_map.get(prof.exchange)
        if seg_state and str(seg_state).upper() != "NORMAL_OPEN":
            self.strategy._emit(
                m.DecisionEvent(
                    now,
                    m.Lane(prof.lane),
                    sym,
                    bar.ts,
                    m.DecisionStatus.REJECTED_ELIGIBILITY,
                    "SEGMENT_NOT_OPEN",
                    detail=f"{prof.exchange}={seg_state}",
                )
            )
            return
        close_age = (
            now - bar.ts - timedelta(minutes=bar.timeframe_min)
        ).total_seconds()
        if close_age < 0:
            return
        self._subscribe_bar_strikes(sym, prof, bar.close, now, sub_to_add)
        max_bar_late = float(
            getattr(cfg, "BAR_CLOSE_MAX_LATE_SEC", cfg.MAX_FEED_AGE_SEC)
        )
        if close_age > max_bar_late:
            self.bar_close_late_count = getattr(self, "bar_close_late_count", 0) + 1
            last_disc = getattr(self.feed, "last_disconnect_ts", None)
            post_reconnect = bool(
                last_disc is not None and 0.0 <= (now - last_disc).total_seconds() <= 60.0
            )
            if post_reconnect:
                self.bar_close_late_post_reconnect = (
                    getattr(self, "bar_close_late_post_reconnect", 0) + 1
                )
            self.strategy._emit(
                m.DecisionEvent(
                    now,
                    m.Lane(prof.lane),
                    sym,
                    bar.ts,
                    m.DecisionStatus.REJECTED_ELIGIBILITY,
                    "BAR_CLOSE_LATE",
                    detail=(
                        f"close_age={close_age:.1f}s>{max_bar_late:.1f}s"
                        f" post_reconnect={1 if post_reconnect else 0}"
                    ),
                )
            )
            return

        _ev, sig, verdict = self.strategy.evaluate_bar_close(
            profile_key=prof_key,
            symbol=sym,
            underlying_key=bar.instrument_key,
            bar=bar,
            now=now,
            ws_connected=self.feed.connected,
            last_tick_ts=self.feed.last_tick_ts,
            open_positions=self.positions.open_positions,
            feed_paused=self.feed_paused,
            fut_key=self._symbol_to_futkey.get(sym),
            defer_commit=True,
        )
        if sig is None or verdict is None or not verdict.approved:
            return
        filled = self._execute_immediate_paper_entry(
            sig, prof, verdict.lots, now, sub_to_add, fill_mode="IMMEDIATE"
        )
        if filled:
            self.strategy.confirm_signal_executed(sig.signal_id)

    async def _tick_router(self) -> None:
        while not self._stop_event.is_set():
            try:
                quote: m.Quote = await self.tick_queue.get()
                now = clock.now_ist()
                self.update_feed_pause_guard(now)
                sub_to_add: list[str] = []
                sub_to_drop: list[str] = []

                with self._state_lock:
                    if quote.is_snapshot:
                        if self.md.seed_snapshot(quote):
                            self.tick_recorder.record(
                                quote,
                                trade_qty=0,
                                symbol=self._symbol_for_key(quote.instrument_key),
                            )
                        continue
                    if not quote.is_fresh(now, cfg.MAX_FEED_AGE_SEC):
                        self.dropped_stale_ticks = (
                            getattr(self, "dropped_stale_ticks", 0) + 1
                        )
                        continue
                    # Drop NSE_EQ ticks during 15:30-15:45 CAS while keeping NSE_FO
                    # open for option exits and 5m bars until 15:45.
                    if (
                        quote.instrument_key.startswith("NSE_EQ|")
                        and not clock.is_exchange_market_open(
                            "NSE_EQ",
                            now,
                            is_holiday=self.resolver.is_exchange_holiday(
                                now.date(), "NSE_EQ"
                            ),
                            session_window=self._effective_session_window(
                                now.date(), "NSE_EQ"
                            ),
                        )
                    ):
                        continue
                    closed_bars = self.md.on_tick(quote)
                    self.tick_recorder.record(
                        quote,
                        trade_qty=self.md.last_trade_qty(quote.instrument_key),
                        symbol=self._symbol_for_key(quote.instrument_key),
                    )
                    self._manage_open_positions_on_tick(quote, now)
                    self._manage_shadow_positions_on_tick(quote, now)
                    if (
                        getattr(cfg, "MICRO_SHADOW_ENABLED", False)
                        and quote.instrument_key in self._underlying_map
                        and not self.feed_paused
                        and self.feed.connected
                    ):
                        try:
                            m_prof_key, m_sym = self._underlying_map[quote.instrument_key]
                            self.micro_engine.on_underlying_tick(
                                m_prof_key,
                                m_sym,
                                quote.instrument_key,
                                quote,
                                now,
                                fut_key=self._symbol_to_futkey.get(m_sym),
                            )
                        except (ValueError, TypeError, KeyError, AttributeError, ZeroDivisionError, RuntimeError) as exc:
                            log.debug("MicroEngine shadow evaluation error: %s", exc)
                    self._presubscribe_drifting_strikes(
                        quote, now, sub_to_add, sub_to_drop
                    )
                    if any(b.timeframe_min == 5 for b in closed_bars):
                        self._evaluate_5m_clock_guards(now)
                    for bar in closed_bars:
                        if bar.instrument_key in self._underlying_map:
                            self._handle_closed_underlying_bar(bar, now, sub_to_add)

                if self._dashboard_notify is not None:
                    now_m = time.monotonic()
                    if now_m - self._last_ui_notify_m >= 0.2:
                        self._last_ui_notify_m = now_m
                        self._dashboard_notify()

                if sub_to_drop:
                    await self.feed.unsubscribe(list(dict.fromkeys(sub_to_drop)))
                if sub_to_add:
                    await self.feed.subscribe(
                        list(dict.fromkeys(sub_to_add)), mode="full"
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.exception("Tick router error (continuing)")
                self._send_throttled_error_alert(
                    "MCX Tick Router Error",
                    f"{type(exc).__name__}: {exc}",
                    level="ERROR",
                )

    async def _maybe_rollover_bootstrap(
        self, now: datetime, today_iso: str, hm: int
    ) -> None:
        need_bootstrap = (
            today_iso != self._bootstrap_day
            and now.weekday() < 5
            and hm >= 855
            and not should_auto_shutdown(now)
        )
        if need_bootstrap and self._bootstrap_needs_retry:
            if self._bootstrap_preopen_waiting and hm >= 915:
                self._bootstrap_preopen_waiting = False
                self._bootstrap_retry_count = 0
            else:
                # Exponential backoff: 30s -> 60s -> 120s -> 240s -> 300s cap
                exp_idx = max(0, min(self._bootstrap_retry_count - 1, 4))
                retry_cooldown = min(300.0, 30.0 * (2**exp_idx))
                if not self.feed.connected or hm < 900:
                    retry_cooldown = max(60.0, retry_cooldown)
                if (time.monotonic() - self._bootstrap_last_attempt_mono) < retry_cooldown:
                    return
        if not need_bootstrap:
            return
        try:
            await asyncio.to_thread(self.resolver.refresh_holidays_from_upstox)
        except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
            log.warning("Holiday refresh warning: %s", exc)
        if not is_trading_day(now, self.resolver):
            return
        try:
            write_session_manifest(cfg.REPORTS_DIR, now=now)
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            log.warning("Rollover session manifest warning: %s", exc)
        try:
            backfilled = ensure_latest_quant_brief(
                cfg.REPORTS_DIR, today_iso=today_iso, now=now
            )
            if backfilled is not None:
                log.info("Backfilled missing Quant Brief on rollover: %s", backfilled.name)
        except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
            log.warning("Rollover Quant Brief backfill warning: %s", exc)
        log.info(
            "Trading day %s active; refreshing BOD master, candles, and subscriptions",
            today_iso,
        )
        self._bootstrapping = True
        try:
            sub_keys, stale_keys = await asyncio.to_thread(
                self._bootstrap_instruments_and_candles
            )
            if stale_keys:
                await self.feed.unsubscribe(stale_keys)
            await self.feed.subscribe(sub_keys, mode="full")
            await asyncio.to_thread(self._recover_quotes_v3_snapshot, sub_keys)
        except (OSError, ValueError, TypeError, KeyError, RuntimeError, TimeoutError) as exc:
            log.error("Daily rollover bootstrap failed: %s", exc)
        finally:
            self._bootstrapping = False

    def _run_watchdog_clock_exits(self, now: datetime, today_iso: str, hm: int) -> None:
        if (
            self.positions.open_positions
            or self.shadow_lab.open_shadows
            or self.micro_shadow_lab.open_shadows
            or self.shadow.pending_variants
        ):
            self._evaluate_5m_clock_guards(now)
        for tid, pos in list(self.positions.open_positions.items()):
            rsn = pos.pending_exit_reason or self.positions.check_clock_exit(tid, now)
            if rsn:
                expired_prior = (
                    pos.entry_ts.date() < now.date()
                    and pos.contract.expiry < now.date()
                )
                self._execute_exit(tid, rsn, now, force_mark=expired_prior)
        self.shadow_lab.check_clock_exits(self.md, now)
        self.micro_shadow_lab.check_clock_exits(self.md, now)
        self.shadow.check_clock_exits(self.md, now)

        nse_prof = cfg.get_symbol_profile("", "NSE_STOCK")
        nse_eod_hm = (
            nse_prof.eod_flatten_hhmm_summer
            if clock.is_us_dst(now)
            else nse_prof.eod_flatten_hhmm_winter
        )
        nse_win = self._effective_session_window(now.date(), "NSE_FO")
        if nse_win is not None:
            nse_eod_hm = min(nse_eod_hm, clock._add_hhmm_minutes(nse_win[1], -15))
        if hm >= nse_eod_hm and self._nse_shadow_flattened_day != today_iso:
            for tid, pos in list(self.positions.open_positions.items()):
                if pos.lane == m.Lane.NSE_STOCKS:
                    self._execute_exit(
                        tid,
                        "EXIT_EOD",
                        now,
                        force_mark=True,
                    )
            n_nse = self.shadow_lab.flatten_all(
                "EXIT_EOD", self.md, now, lane_filter=m.Lane.NSE_STOCKS, force_mark=True
            )
            n_nse_m = self.micro_shadow_lab.flatten_all(
                "EXIT_EOD", self.md, now, lane_filter=m.Lane.NSE_STOCKS, force_mark=True
            )
            n_nse_pv = self.shadow.flatten_all(
                "EXIT_EOD", self.md, now, lane_filter=m.Lane.NSE_STOCKS, force_mark=True
            )
            self._nse_shadow_flattened_day = today_iso
            if n_nse or n_nse_m or n_nse_pv:
                log.info(
                    "Flattened %d NSE Shadow Lab + %d micro + %d post-exit variants at %04d IST",
                    n_nse,
                    n_nse_m,
                    n_nse_pv,
                    nse_eod_hm,
                )

        mcx_eod_hm = mcx_eod_flatten_hhmm(now)
        mcx_win = self._effective_session_window(now.date(), "MCX_FO")
        if mcx_win is not None:
            mcx_eod_hm = min(mcx_eod_hm, clock._add_hhmm_minutes(mcx_win[1], -15))
        if (
            hm >= mcx_eod_hm
            and self._mcx_shadow_flattened_day != today_iso
        ):
            mcx_lanes = (m.Lane.MCX_CRUDE, m.Lane.MCX_NATGAS)
            for tid, pos in list(self.positions.open_positions.items()):
                if pos.lane in mcx_lanes:
                    self._execute_exit(
                        tid,
                        "EXIT_EOD",
                        now,
                        force_mark=True,
                    )
            n_mcx = sum(
                self.shadow_lab.flatten_all(
                    "EXIT_EOD", self.md, now, lane_filter=ln, force_mark=True
                )
                for ln in mcx_lanes
            )
            n_mcx_m = sum(
                self.micro_shadow_lab.flatten_all(
                    "EXIT_EOD", self.md, now, lane_filter=ln, force_mark=True
                )
                for ln in mcx_lanes
            )
            n_mcx_pv = sum(
                self.shadow.flatten_all(
                    "EXIT_EOD", self.md, now, lane_filter=ln, force_mark=True
                )
                for ln in mcx_lanes
            )
            self._mcx_shadow_flattened_day = today_iso
            if n_mcx or n_mcx_m or n_mcx_pv:
                log.info(
                    "Flattened %d MCX Shadow Lab + %d micro + %d post-exit variants at EOD",
                    n_mcx,
                    n_mcx_m,
                    n_mcx_pv,
                )

        if should_auto_shutdown(now) and self._eod_summary_written_day != today_iso:
            self._run_eod_auto_shutdown(now, today_iso)

    def _run_eod_auto_shutdown(self, now: datetime, today_iso: str) -> None:
        for tid in list(self.positions.open_positions.keys()):
            self._execute_exit(tid, "EXIT_EOD", now, force_mark=True)
        self.shadow_lab.flatten_all("EXIT_EOD", self.md, now, force_mark=True)
        self.micro_shadow_lab.flatten_all("EXIT_EOD", self.md, now, force_mark=True)
        self.shadow.flatten_all("EXIT_EOD", self.md, now, force_mark=True)
        self.positions.persist_open_positions()
        self.shadow_lab.persist_state()
        self.micro_shadow_lab.persist_state()
        self.shadow.persist_state()
        self.tick_recorder.flush()
        summary_path = self.write_daily_summary(now)
        self._eod_summary_written_day = today_iso
        log.info(
            "MCX closing time reached (%04d IST); wrote %s and entered post-close "
            "dashboard standby.",
            mcx_shutdown_hhmm(now),
            summary_path.name,
        )

    async def _sync_caffeinate(self, market_active: bool) -> None:
        """Holds macOS caffeinate only during active market hours so
        overnight/weekend standby uses near-zero power.
        """
        if sys.platform != "darwin":
            return
        proc = getattr(self, "_caffeinate_proc", None)
        running = proc is not None and proc.returncode is None
        if market_active and not running:
            try:
                self._caffeinate_proc = await asyncio.create_subprocess_exec(
                    "/usr/bin/caffeinate",
                    "-i",
                    "-s",
                    "-w",
                    str(os.getpid()),
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
            except OSError as exc:
                log.debug("caffeinate spawn skipped: %s", exc)
        elif not market_active and running and proc is not None:
            try:
                proc.terminate()
            except OSError as exc:
                log.debug("caffeinate terminate skipped: %s", exc)
            self._caffeinate_proc = None

    async def _clock_watchdog(self) -> None:
        while not self._stop_event.is_set():
            sleep_sec = float(cfg.WATCHDOG_REST_POLL_SEC)
            try:
                now = clock.now_ist()
                self.update_feed_pause_guard(now)
                today_iso = now.date().isoformat()
                hm = clock.hhmm(now)
                await self._maybe_rollover_bootstrap(now, today_iso, hm)
                market_active = (
                    is_trading_day(now, self.resolver)
                    and is_any_market_open(now)
                    and not should_auto_shutdown(now)
                )
                sub_to_add: list[str] = []
                with self._state_lock:
                    if market_active:
                        flushed_bars = self.md.flush_completed_bars(
                            now, timeframes=(5, 15)
                        )
                        if flushed_bars:
                            if any(b.timeframe_min == 5 for b in flushed_bars):
                                self._evaluate_5m_clock_guards(now)
                            if self.feed.connected and not self.feed_paused:
                                for bar in flushed_bars:
                                    if bar.instrument_key in self._underlying_map:
                                        self._handle_closed_underlying_bar(
                                            bar, now, sub_to_add
                                        )
                    self._run_watchdog_clock_exits(now, today_iso, hm)
                    has_active_work = bool(
                        self.positions.open_positions
                        or self.shadow_lab.open_shadows
                        or self.micro_shadow_lab.open_shadows
                    )
                if sub_to_add:
                    await self.feed.subscribe(
                        list(dict.fromkeys(sub_to_add)), mode="full"
                    )
                await self._sync_caffeinate(market_active)
                if not market_active and not has_active_work:
                    sleep_sec = 60.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.exception("Clock watchdog error (continuing)")
                self._send_throttled_error_alert(
                    "MCX Watchdog Error", f"{type(exc).__name__}: {exc}", level="ERROR"
                )

            await asyncio.sleep(sleep_sec)

    def _on_task_done(self, task: asyncio.Task) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.error(
                "Background task %s crashed: %s", task.get_name(), exc, exc_info=exc
            )
            send_desktop_alert(
                "MCX Daemon Task Crashed",
                f"{task.get_name()}: {type(exc).__name__}: {exc}",
                level="CRITICAL",
            )
            if not self._stop_reason:
                self._stop_reason = f"TASK_CRASH_{task.get_name()}"
            self._stop_event.set()

    async def run(self) -> None:
        self._loop = asyncio.get_running_loop()
        now = clock.now_ist()
        with self._state_lock:
            self.positions.load_open_positions()
            self._restore_risk_from_trades_ledger(now.date().isoformat())
        try:
            write_session_manifest(cfg.REPORTS_DIR, now=now)
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            log.warning("Startup session manifest warning: %s", exc)
        try:
            backfilled = ensure_latest_quant_brief(
                cfg.REPORTS_DIR, today_iso=now.date().isoformat(), now=now
            )
            if backfilled is not None:
                log.info("Backfilled missing Quant Brief on startup: %s", backfilled.name)
        except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
            log.warning("Startup Quant Brief backfill warning: %s", exc)
        self._start_dashboard_thread()

        try:
            await asyncio.to_thread(self.resolver.refresh_holidays_from_upstox)
        except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
            log.warning("Initial holiday refresh warning: %s", exc)

        if (
            is_trading_day(now, self.resolver)
            and is_any_market_open(now)
            and not should_auto_shutdown(now)
        ):
            self._bootstrapping = True
            try:
                sub_keys, _ = await asyncio.to_thread(
                    self._bootstrap_instruments_and_candles
                )
                await self.feed.subscribe(sub_keys, mode="full")
                await asyncio.to_thread(self._recover_quotes_v3_snapshot, sub_keys)
            except (OSError, ValueError, TypeError, KeyError, RuntimeError, TimeoutError) as exc:
                with self._state_lock:
                    self._bootstrap_needs_retry = True
                    self._bootstrap_last_attempt_mono = time.monotonic()
                log.error("Startup bootstrap failed (will retry): %s", exc)
                send_desktop_alert(
                    "MCX Startup Bootstrap Failed",
                    f"{type(exc).__name__}: {exc}",
                    level="WARNING",
                )
            finally:
                self._bootstrapping = False
        else:
            log.info(
                "Market closed / weekend / holiday (%s %04d IST) — dashboard online on "
                "http://%s:%d in standby mode.",
                now.date().isoformat(),
                clock.hhmm(now),
                cfg.DASHBOARD_HOST,
                cfg.DASHBOARD_PORT,
            )

        self._caffeinate_proc = None

        def _feed_active_now() -> bool:
            dt = clock.now_ist()
            return (
                is_trading_day(dt, self.resolver)
                and is_any_market_open(dt)
                and not should_auto_shutdown(dt)
            )

        await self._sync_caffeinate(_feed_active_now())

        tasks = [
            asyncio.create_task(
                self.feed.run_forever(_feed_active_now), name="feed_task"
            ),
            asyncio.create_task(self._tick_router(), name="tick_router"),
            asyncio.create_task(self._clock_watchdog(), name="clock_watchdog"),
        ]
        for t in tasks:
            t.add_done_callback(self._on_task_done)
        try:
            await self._stop_event.wait()
        finally:
            await self._sync_caffeinate(False)
        self.feed.request_stop()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        with self._state_lock:
            self.positions.persist_open_positions()
            self.shadow_lab.persist_state()
            self.micro_shadow_lab.persist_state()
            self.shadow.persist_state()
        self.tick_recorder.close()
        reason = self._stop_reason or "UNEXPECTED_STOP"
        log.info("Expansion daemon stopped cleanly (reason=%s).", reason)
        if reason not in (
            "AUTO_SHUTDOWN",
            "UI_RESTART",
            "HOLIDAY_OR_WEEKEND",
            "SIGNAL_SIGTERM",
            "SIGNAL_SIGINT",
        ):
            send_desktop_alert(
                "MCX Paper Daemon Stopped",
                f"Daemon exited unexpectedly (reason={reason}). Check "
                "~/Library/Logs/mcx-desk/mcx_daemon.log",
                level="CRITICAL",
            )


def main() -> None:
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
    lock = SingletonLock(cfg.LOCK_FILE)
    lock.acquire()
    daemon = ExpansionDaemon()
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    def _handle_sig(signum, _frame):
        try:
            sig_name = signal.Signals(signum).name
        except ValueError:
            sig_name = str(signum)
        log.warning(
            "Received signal %s (%s) — initiating daemon shutdown", sig_name, signum
        )
        if not daemon._stop_reason:
            daemon._stop_reason = f"SIGNAL_{sig_name}"
        loop.call_soon_threadsafe(daemon._stop_event.set)

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)
    try:
        loop.run_until_complete(daemon.run())
    except BaseException as exc:
        if not (isinstance(exc, SystemExit) and exc.code in (0, None)):
            log.exception("Expansion daemon crashed with unhandled exception")
            send_desktop_alert(
                "MCX Paper Daemon CRASHED",
                f"{type(exc).__name__}: {exc}",
                level="CRITICAL",
            )
        raise
    finally:
        try:
            loop.close()
        except (OSError, RuntimeError) as exc:
            log.debug("Event loop close warning: %s", exc)
        lock.release()
        if daemon._restart_requested:
            if os.environ.get("XPC_SERVICE_NAME") != "com.titanium.mcx.paper":
                old_pid = os.getpid()
                py_exec = shlex.quote(sys.executable)
                daemon_script = shlex.quote(str(cfg.PKG_DIR / "daemon.py"))
                pkg_dir = shlex.quote(str(cfg.PKG_DIR))
                env_file = shlex.quote(str(cfg.ENV_FILE_PATH))
                data_dir = shlex.quote(str(cfg.DATA_DIR))
                log_dir = Path.home() / "Library" / "Logs" / "mcx-desk"
                os.makedirs(log_dir, mode=0o700, exist_ok=True)
                log_file = shlex.quote(str(log_dir / "mcx_daemon.log"))
                relaunch_cmd = (
                    f"for _ in $(seq 1 40); do kill -0 {old_pid} 2>/dev/null || break; "
                    "sleep 0.2; done; "
                    f"sleep 0.5; cd {pkg_dir} && "
                    f"TITANIUM_ENV_FILE={env_file} TITANIUM_DATA_DIR={data_dir} "
                    f"PYTHONDONTWRITEBYTECODE=1 "
                    f"exec {py_exec} {daemon_script} >> {log_file} 2>&1"
                )
                spawn_detached_process(
                    ["/bin/bash", "-c", relaunch_cmd], cwd=str(cfg.PKG_DIR)
                )
            sys.exit(0)


if __name__ == "__main__":
    main()
