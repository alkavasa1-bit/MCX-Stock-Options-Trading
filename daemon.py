"""Isolated Asyncio Supervisor for MCX Energy & NSE Top-10 Single-Stock Options (v4.0
Paper
+ 3-Pillar Shadow Lab).
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
import fcntl
import json
import logging
import os
from pathlib import Path
import secrets
import shlex
import signal
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Set
import urllib.error
import urllib.parse

from core import clock
from core import config as cfg
from core.io_utils import (
    append_jsonl_locked,
    atomic_write_json,
    build_state_snapshot_tail,
    default_radar_row,
    default_ticker_row,
    https_request,
    run_dashboard_server,
    https_urlopen,
    spawn_detached_process,
)
from core import models as m
from dashboard.analytics import (
    ensure_latest_quant_brief,
    generate_daily_quant_brief,
    get_performance_summary,
    load_closed_trades,
)
from dashboard.paper_dashboard import create_app
from execution.execution_engine import (
    ExecutionEngine,
    book_price,
    compute_order_charges,
    round_to_tick,
)
from execution.position_manager import PositionManager
from execution.risk_manager import RiskManager
from feed.instrument_resolver import InstrumentResolver
from feed.market_data import IndicatorSnapshot, MarketDataStore
from feed.upstox_broker_api import UpstoxBrokerAPI
from feed.v3_feed import UpstoxV3FeedClient, read_access_token_readonly
from shadow.shadow_evaluator import ShadowEvaluator
from shadow.shadow_lab import (
    ShadowStrategyLab,
    summarize_shadow_ghosts,
    summarize_shadow_sessions,
    summarize_shadow_strategies,
)
from strategy import exits
from strategy.strategy_engine import StrategyEngine

_SYS_RNG = secrets.SystemRandom()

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
        except Exception as exc:
            log.debug("Optional Telegram env read skipped: %s", exc)
    return tok, cid


def send_desktop_alert(
    title: str,
    message: str,
    level: str = "WARNING",
    reports_dir: Optional[Path] = None,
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
    except Exception as exc:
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
        except Exception as exc:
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
                except Exception as exc:
                    log.debug("Telegram alert skipped: %s", exc)

            threading.Thread(target=_send_tg, name="tg_alert", daemon=True).start()

    return alert_path


class SingletonLock:
    def __init__(self, lock_path: Path) -> None:
        self._path = lock_path
        self._fh = None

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
            except Exception as exc:
                log.debug("SingletonLock release warning: %s", exc)
            self._fh = None


def is_trading_day(
    now: Optional[datetime] = None, resolver: Optional[InstrumentResolver] = None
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


def is_any_market_open(now: Optional[datetime] = None) -> bool:
    """Returns True during NSE (09:00-15:45 CAS 2.0) or MCX (09:00-23:55) Mon-Fri IST
    windows.
    """
    dt = now or clock.now_ist()
    if dt.weekday() >= 5:
        return False
    hm = clock.hhmm(dt)
    return 855 <= hm <= 2355


def _fetch_v3_candles(
    instrument_key: str, unit: str, interval: str, days_back: int = 5
) -> List[m.Bar]:
    """Read-only Upstox V3 historical + intraday candle seeder with HTTP 429 exponential
    backoff.
    """
    token = read_access_token_readonly()
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        ),
    }
    ek = urllib.parse.quote(instrument_key, safe="")
    to_dt = clock.today_ist()
    from_dt = to_dt - timedelta(days=days_back)
    raw_map: Dict[str, List[Any]] = {}

    urls = [
        f"https://api.upstox.com/v3/historical-candle/{ek}/{unit}/{interval}/{to_dt.isoformat()}/{from_dt.isoformat()}",
        f"https://api.upstox.com/v3/historical-candle/intraday/{ek}/{unit}/{interval}",
    ]
    for url in urls:
        for attempt in range(3):
            try:
                req = https_request(url, headers=headers)
                with https_urlopen(req, timeout=15) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                data_obj = (
                    data.get("data")
                    if isinstance(data, dict) and isinstance(data.get("data"), dict)
                    else {}
                )
                candles_raw = data_obj.get("candles")
                candles: List[Any] = (
                    candles_raw if isinstance(candles_raw, list) else []
                )
                for c in candles:
                    raw_map[str(c[0])] = c
                break
            except urllib.error.HTTPError as exc:
                if exc.code == 429 and attempt < 2:
                    delay = (1.5 * (2**attempt)) + _SYS_RNG.uniform(0.1, 0.6)
                    log.warning(
                        "HTTP 429 rate-limit on candle seed (%s %s); backing off %.1fs",
                        instrument_key,
                        interval,
                        delay,
                    )
                    time.sleep(delay)
                    continue
                if exc.code in (401, 403):
                    log.error(
                        "Upstox token expired/unauthorized "
                        "(HTTP %d) during candle seed",
                        exc.code,
                    )
                    send_desktop_alert(
                        "Upstox Token Expired",
                        f"Candle seed rejected with HTTP {exc.code}. Refresh "
                        "UPSTOX_ACCESS_TOKEN in .env.",
                        level="CRITICAL",
                    )
                    break
                log.warning(
                    "Candle seed HTTP %d (%s %s): %s",
                    exc.code,
                    instrument_key,
                    interval,
                    exc,
                )
                break
            except Exception as exc:
                log.warning(
                    "Candle seed warning (%s %s): %s", instrument_key, interval, exc
                )
                break

    tf_min = int(interval) if unit == "minutes" else 1440
    bars: List[m.Bar] = []
    for k in sorted(raw_map.keys()):
        c = raw_map[k]
        raw_ts = datetime.fromisoformat(str(c[0]))
        ts = clock.to_ist(raw_ts)
        bars.append(
            m.Bar(
                instrument_key=instrument_key,
                timeframe_min=tf_min,
                ts=ts,
                open=float(c[1]),
                high=float(c[2]),
                low=float(c[3]),
                close=float(c[4]),
                volume=float(c[5]),
                oi=float(c[6]) if len(c) > 6 else 0.0,
            )
        )
    return bars


class ExpansionDaemon:
    """Coordinates V3 feed, 30s circuit breaker, 9-gate strategy, exits, 3-pillar Shadow
    Lab, and 6-tab UI.
    """

    def __init__(self, *, check_env_exists: bool = True) -> None:
        cfg.validate_config(check_env_exists=check_env_exists)
        cfg.CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cfg.REPORTS_DIR.mkdir(parents=True, exist_ok=True)

        self.tick_queue: asyncio.Queue = asyncio.Queue(maxsize=50_000)
        self.resolver = InstrumentResolver()
        self.md = MarketDataStore()
        self.risk = RiskManager()
        self.execution = ExecutionEngine()
        self.positions = PositionManager()
        self.shadow = ShadowEvaluator()
        self.shadow_lab = ShadowStrategyLab()
        self.strategy = StrategyEngine(
            self.md, self.resolver, self.risk, shadow_lab=self.shadow_lab
        )

        self._underlying_map: Dict[
            str, tuple[str, str]
        ] = {}  # key -> (profile_key, symbol)
        self._symbol_to_ukey: Dict[str, str] = {}
        self._symbol_to_futkey: Dict[str, str] = {}
        self._subscribed_keys: Set[str] = set()
        # signal_id -> working pullback limit order
        self._pending_pullbacks: Dict[str, Dict[str, Any]] = {}
        self.broker_api = UpstoxBrokerAPI()
        self._broker_market_telemetry: Dict[str, Any] = {
            "date": None,
            "timings": None,
            "status": {"NSE": None, "MCX": None},
            "last_checked_ts": None,
        }
        self._last_5m_eval_bucket: Dict[
            str, datetime
        ] = {}  # trade_id/shadow_id -> last 5m bucket evaluated
        self._bootstrap_day: Optional[str] = None
        self._bootstrap_needs_retry: bool = False
        self._bootstrap_last_attempt_mono: float = 0.0
        self._nse_shadow_flattened_day: Optional[str] = None
        self._mcx_shadow_flattened_day: Optional[str] = None
        self._eod_summary_written_day: Optional[str] = None
        self._stop_event = asyncio.Event()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._restart_requested: bool = False
        self._stop_reason: str = ""
        self._feed_alert_sent: bool = False
        self._bootstrapping: bool = False
        self._state_lock = threading.RLock()
        self._dashboard_notify: Optional[Callable[[], None]] = None
        self._last_ui_notify_m: float = 0.0

        # 30s Feed-Down Circuit Breaker State
        self.feed_paused: bool = False
        self.feed_paused_reason: str = ""
        self._feed_down_since: Optional[datetime] = None
        self._error_alert_last_ts: Dict[tuple[str, str], float] = {}

        self.feed = UpstoxV3FeedClient(
            self.tick_queue,
            on_alert=self._emit_feed_alert,
            priority_keys_fn=self._priority_instrument_keys,
        )

    @staticmethod
    def _emit_feed_alert(title: str, msg: str, lvl: str) -> None:
        send_desktop_alert(title, msg, level=lvl)

    def _priority_instrument_keys(self) -> Set[str]:
        """Returns contract keys of all currently open primary, pending pullback, and
        shadow positions so their ticks are never dropped.
        """
        keys: Set[str] = set()
        for p in list(self.positions.open_positions.values()):
            keys.add(p.contract.instrument_key)
        for pb in list(self._pending_pullbacks.values()):
            keys.add(pb["signal"].contract.instrument_key)
        for sp in list(self.shadow_lab.open_shadows.values()):
            keys.add(sp.contract.instrument_key)
        keys.update(self.shadow.active_contract_keys())
        return keys

    def toggle_lane_pause(self, lane_key: str, paused: bool) -> Dict[str, Any]:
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
    ) -> Dict[str, Any]:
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

    def manual_flatten_all(self, reason: str = "EXIT_MANUAL_ALL") -> Dict[str, Any]:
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

    def update_feed_pause_guard(self, now: Optional[datetime] = None) -> bool:
        """30-second feed-down auto-pause / auto-resume circuit breaker."""
        dt = now or clock.now_ist()
        # Skip pre-open warmup (08:55-08:59 IST) before live exchange ticks begin at
        # 09:00.
        if self._bootstrapping or not is_any_market_open(dt) or clock.hhmm(dt) < 900:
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
            if down_sec >= cfg.FEED_PAUSE_SEC or stale_while_connected:
                if not self.feed_paused:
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

    def write_daily_summary(self, now: Optional[datetime] = None) -> Path:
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
            "strategy_version": cfg.STRATEGY_VERSION,
            "checkpoint": cfg.STRATEGY_CHECKPOINT,
            "execution_mode": cfg.EXECUTION_MODE,
            "paper_only_lock": cfg.PAPER_ONLY_LOCK,
            "performance": get_performance_summary(trades=closed),
            "shadow_strategies": summarize_shadow_strategies(
                cfg.REPORTS_DIR, exit_day=day
            ),
            "shadow_sessions": summarize_shadow_sessions(cfg.REPORTS_DIR, exit_day=day),
            "shadow_ghosts": summarize_shadow_ghosts(cfg.REPORTS_DIR, exit_day=day),
        }
        atomic_write_json(out_path, payload, indent=2)
        try:
            brief_path = generate_daily_quant_brief(cfg.REPORTS_DIR, day, now=dt)
            log.info("Published nightly Quant Brief: %s", brief_path.name)
        except Exception as exc:
            log.warning("Nightly Quant Brief generation warning (%s): %s", day, exc)
        return out_path

    def _refresh_broker_market_telemetry(
        self, now: Optional[datetime] = None
    ) -> Dict[str, Any]:
        """Refreshes live Upstox market timings & exchange status (read-only; returns
        None
        on error, zero fabrication).
        """
        dt = now or clock.now_ist()
        today_iso = dt.date().isoformat()
        timings: Optional[Any] = None
        statuses: Dict[str, Optional[Any]] = {"NSE": None, "MCX": None}
        try:
            resp = self.broker_api.get_market_timings(today_iso)
            timings = resp.get("data", resp) if isinstance(resp, dict) else resp
        except Exception as exc:
            log.warning("Upstox market timings fetch failed (%s); leaving None", exc)
        for exch in ("NSE", "MCX"):
            try:
                sresp = self.broker_api.get_market_status(exch)
                statuses[exch] = (
                    sresp.get("data", sresp) if isinstance(sresp, dict) else sresp
                )
            except Exception as exc:
                log.warning(
                    "Upstox market status(%s) fetch failed (%s); leaving None",
                    exch,
                    exc,
                )
        self._broker_market_telemetry = {
            "date": today_iso,
            "timings": timings,
            "status": statuses,
            "last_checked_ts": dt.isoformat(),
        }
        return dict(self._broker_market_telemetry)

    def check_brokerage_calibration(
        self,
        instrument_key: str,
        quantity: int,
        price: float,
        *,
        product: str = "I",
        transaction_type: str = "BUY",
    ) -> Optional[Dict[str, Any]]:
        """Queries official Upstox /v2/charges/brokerage for calibration (returns None
        on
        failure, zero fabrication).
        """
        try:
            resp = self.broker_api.get_brokerage(
                instrument_key, quantity, product, transaction_type, price
            )
            return resp.get("data", resp) if isinstance(resp, dict) else None
        except Exception as exc:
            log.warning(
                "Upstox brokerage calibration query failed (%s): %s",
                instrument_key,
                exc,
            )
            return None

    def build_dashboard_state(self) -> Dict[str, Any]:
        with self._state_lock:
            return self._build_dashboard_state_unlocked()

    def _compute_gate_proximity(
        self,
        prof: cfg.AssetProfile,
        sym: str,
        snap: IndicatorSnapshot,
        ltp: float,
        now_ist: datetime,
        market_closed: bool,
    ) -> str:
        if market_closed:
            return "Market closed"
        hm = clock.hhmm(now_ist)
        e_start, e_end = clock.effective_entry_window(prof, now_ist)
        if hm < e_start or hm > e_end:
            return "Outside window"
        if prof.exchange == "MCX_FO" and clock.is_eia_blackout(sym, now_ist):
            return "EIA blackout"
        if prof.exchange == "NSE_FO" and self.resolver.is_in_fo_ban(sym):
            return "F&O ban"
        if snap.bars_count < 15 or snap.atr14 <= 0:
            return "Warming up"
        if snap.adx14 < prof.adx_min:
            return f"Low trend ({snap.adx14:.0f}/{prof.adx_min:.0f})"
        if snap.ema_fast > snap.ema_slow and ltp > snap.vwap:
            return "Ready (bullish)"
        if snap.ema_fast < snap.ema_slow and ltp < snap.vwap:
            return "Ready (bearish)"
        return "Watching setup"

    def _build_dashboard_state_unlocked(self) -> Dict[str, Any]:
        now_ist = clock.now_ist()
        open_list = []
        for p in list(self.positions.open_positions.values()):
            prof = cfg.PROFILES[p.profile_key]
            q_opt = self.md.latest_quote(p.contract.instrument_key)
            ltp_opt = (
                q_opt.bid
                if (q_opt and q_opt.bid > 0)
                else (q_opt.ltp if q_opt else p.peak_bid or p.entry_fill)
            )
            est_sell = compute_order_charges(
                p.contract.exchange, "SELL", p.total_units, ltp_opt or p.entry_fill
            )["total"]
            be_buf = exits.compute_be_buf_pts(
                p.entry_charges_inr,
                est_sell,
                p.total_units,
                p.tick_size,
                prof.exit_slip_ticks,
            )
            milestones = exits.describe_exit_milestones(p, prof, be_buf)
            unr_inr = round((ltp_opt - p.entry_fill) * p.total_units, 2)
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
                    "entry_charges_inr": round(p.entry_charges_inr, 2),
                    "initial_opt_sl": p.initial_opt_sl,
                    "position_1r_inr": round(p.position_1r_inr, 2),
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
                    "dead_trade_near": bool(
                        prof.dead_trade_max_bars > 0
                        and int(p.bars_held) >= prof.dead_trade_max_bars - 1
                        and float(p.mfe_r) < float(cfg.DEAD_TRADE_MAX_PEAK_R)
                    ),
                    "cur_locked_net_inr": round(
                        float(milestones.get("cur_locked_net_inr", 0.0) or 0.0), 2
                    ),
                    "unrealized_inr": unr_inr,
                    "current_opt_sl": p.current_opt_sl,
                    "sl_breach_ticks": int(p.sl_breach_ticks),
                    "sl_confirm_ticks": int(
                        cfg.PROFIT_LOCK_CONFIRM_TICKS
                        if p.active_rung >= 1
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
            s_unr_inr = (s_ltp - sp.entry_fill) * sp.contract.lot_size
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

        market_closed = not (
            is_trading_day(now_ist, self.resolver)
            and is_any_market_open(now_ist)
            and not should_auto_shutdown(now_ist)
        )

        tickers: List[Dict[str, Any]] = []
        radar: List[Dict[str, Any]] = []
        mcx_tickers: Dict[str, Dict[str, Any]] = {}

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
            else self.md.intraday_change_pct(cfg.NIFTY_SPOT_KEY, 15)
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
                prof = cfg.PROFILES[prof_key]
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
                    else self.md.intraday_change_pct(ukey, prof.signal_timeframe_min)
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
                lane_val = (
                    m.Lane.MCX_CRUDE.value
                    if prof_key == "CRUDEOIL"
                    else (
                        m.Lane.MCX_NATGAS.value
                        if prof_key == "NATGASMINI"
                        else m.Lane.NSE_STOCKS.value
                    )
                )
                umicro = self.md.microstructure(ukey)
                fkey_sym = self._symbol_to_futkey.get(sym)
                fmicro = self.md.microstructure(fkey_sym) if fkey_sym else umicro
                gate_prox = self._compute_gate_proximity(
                    prof, sym, snap, ltp, now_ist, market_closed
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
                    "rs_vs_nifty_pct": round(rs_pct, 2) if rs_pct is not None else None,
                    "ofi_z": 0.0 if market_closed else round(umicro.ofi_z, 2),
                    "micro_skew": 0.0
                    if market_closed
                    else round(umicro.micro_skew_avg, 2),
                    "tape_delta_60s": 0.0
                    if market_closed
                    else round(umicro.tape_delta_60s, 0),
                    "oi_delta_5m": 0.0
                    if market_closed
                    else round(fmicro.oi_delta_5m, 0),
                    "fut_oi_delta_15m": None if market_closed else fmicro.oi_delta_15m,
                    "oi_regime": None if market_closed else fmicro.oi_regime,
                    "er_13": 0.0 if market_closed else round(snap.er_13, 2),
                    "adx14": 0.0 if market_closed else round(snap.adx14, 1),
                    "atr14": 0.0 if market_closed else round(snap.atr14, 2),
                    "bars_count": 0 if market_closed else snap.bars_count,
                    "gate_proximity": gate_prox,
                    "is_armed": bool(gate_prox.startswith("Ready")),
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
        else:
            for prof_key, sym, lane_val in (
                ("CRUDEOIL", "CRUDEOIL", m.Lane.MCX_CRUDE.value),
                ("NATGASMINI", "NATGASMINI", m.Lane.MCX_NATGAS.value),
            ) + tuple(
                ("NSE_STOCK", s, m.Lane.NSE_STOCKS.value) for s in cfg.STOCK_UNIVERSE
            ):
                prof = cfg.PROFILES[prof_key]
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
                cfg.PROFILES["CRUDEOIL"],
                now=now_ist,
                open_count=open_by_lane["MCX_CRUDE"],
            ),
            "MCX_NATGAS": self.risk.lane_status(
                m.Lane.MCX_NATGAS,
                cfg.PROFILES["NATGASMINI"],
                now=now_ist,
                open_count=open_by_lane["MCX_NATGAS"],
            ),
            "NSE_STOCKS": self.risk.lane_status(
                m.Lane.NSE_STOCKS,
                cfg.PROFILES["NSE_STOCK"],
                now=now_ist,
                open_count=open_by_lane["NSE_STOCKS"],
            ),
        }
        tick_age = (
            round((now_ist - self.feed.last_tick_ts).total_seconds(), 1)
            if self.feed.last_tick_ts
            else None
        )
        return {
            "server_ts": now_ist.isoformat(),
            "strategy_version": cfg.STRATEGY_VERSION,
            "checkpoint": cfg.STRATEGY_CHECKPOINT,
            "execution_mode": cfg.EXECUTION_MODE,
            "paper_only_lock": cfg.PAPER_ONLY_LOCK,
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
            except Exception as exc:
                log.warning("Open position persist before restart failed: %s", exc)
            try:
                self.shadow_lab.persist_state()
            except Exception as exc:
                log.warning("Shadow state persist before restart failed: %s", exc)
            try:
                self.shadow.persist_state()
            except Exception as exc:
                log.warning(
                    "Pending exit variant persist before restart failed: %s", exc
                )

        if os.environ.get("XPC_SERVICE_NAME") == "com.titanium.mcx.paper":
            old_pid = os.getpid()
            kick_cmd = (
                f"for _ in $(seq 1 40); do kill -0 {old_pid} 2>/dev/null || break; "
                "sleep 0.2; done; "
                'sleep 0.4; launchctl kickstart -k "gui/$(id '
                '-u)/com.titanium.mcx.paper"'
            )
            spawn_detached_process(["/bin/bash", "-c", kick_cmd])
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
        self.risk = RiskManager()
        self.strategy.risk = self.risk
        for lk in prev_paused:
            self.risk.set_lane_paused(lk, True)
        replayed = 0
        prior_pnl = 0.0
        for line in trades_file.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
                exit_day = str(rec.get("exit_ts") or rec.get("entry_ts") or "")[:10]
                if len(exit_day) == 10 and exit_day < today_iso:
                    prior_pnl += float(rec.get("net_pnl_inr", 0.0) or 0.0)
                    continue
                if not str(rec.get("exit_ts", "")).startswith(today_iso):
                    continue
                ct = m.ClosedTrade.from_record(rec)
                self.risk.record_closed_trade(ct, cfg.PROFILES[ct.profile_key])
                replayed += 1
            except Exception as exc:
                log.warning(
                    "Skipping malformed trades.jsonl row during risk restore: %s", exc
                )
        self.risk.set_prior_realized_pnl(prior_pnl)
        return replayed

    def _collect_bootstrap_targets(
        self, today: date, nse_open: bool, mcx_open: bool
    ) -> tuple[
        Dict[str, tuple[str, str]],
        Dict[str, str],
        Dict[str, str],
        List[str],
        List[tuple[str, str]],
        List[tuple[str, str, str, cfg.AssetProfile, bool]],
        List[tuple[str, str, str, int]],
    ]:
        new_underlying_map: Dict[str, tuple[str, str]] = {}
        new_symbol_to_ukey: Dict[str, str] = {}
        new_symbol_to_futkey: Dict[str, str] = {}
        sub_keys: List[str] = [cfg.NIFTY_SPOT_KEY]
        stock_prof = cfg.PROFILES["NSE_STOCK"]
        stf = stock_prof.signal_timeframe_min
        stock_entries: List[tuple[str, str]] = []
        mcx_entries: List[tuple[str, str, str, cfg.AssetProfile, bool]] = []
        fetch_specs: List[tuple[str, str, str, int]] = [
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
                prof = cfg.PROFILES[prof_key]
                sym_name = mcx_sym if prof_key == "CRUDEOIL" else "NATGASMINI"
                new_underlying_map[fkey] = (prof_key, sym_name)
                new_symbol_to_ukey[sym_name] = fkey
                new_symbol_to_futkey[sym_name] = fkey
                sub_keys.append(fkey)
                mtf = prof.signal_timeframe_min
                need_60m = prof.require_daily_trend
                mcx_entries.append((sym_name, prof_key, fkey, prof, need_60m))
                fetch_specs.append((fkey, "minutes", "1", 1))
                fetch_specs.append((fkey, "minutes", str(mtf), 5 if mtf == 5 else 7))
                if need_60m:
                    fetch_specs.append((fkey, "minutes", "60", 14))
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
        fetch_specs: List[tuple[str, str, str, int]],
    ) -> Dict[tuple[str, str, str, int], List[m.Bar]]:
        candle_cache: Dict[tuple[str, str, str, int], List[m.Bar]] = {}
        with ThreadPoolExecutor(max_workers=6) as pool:
            fut_map = {
                pool.submit(_fetch_v3_candles, *spec): spec for spec in fetch_specs
            }
            for fut_item, spec in fut_map.items():
                try:
                    candle_cache[spec] = fut_item.result()
                except Exception as exc:
                    log.warning("Parallel candle seed failed (%s): %s", spec, exc)
                    candle_cache[spec] = []
        return candle_cache

    def _set_prev_day_levels_from_bars(
        self, key: str, bars: List[m.Bar], today: date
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
        stock_entries: List[tuple[str, str]],
        stock_prof: cfg.AssetProfile,
        candle_cache: Dict[tuple[str, str, str, int], List[m.Bar]],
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
        mcx_entries: List[tuple[str, str, str, cfg.AssetProfile, bool]],
        candle_cache: Dict[tuple[str, str, str, int], List[m.Bar]],
        today: date,
        now_ist: datetime,
    ) -> None:
        for _sym_name, _prof_key, fkey, prof, need_60m in mcx_entries:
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
            if need_60m:
                self.md.ensure_series(fkey, 60, prof.ema_fast, prof.ema_slow)
                self.md.seed_bars(
                    fkey,
                    60,
                    candle_cache.get((fkey, "minutes", "60", 14), []),
                    prof.ema_fast,
                    prof.ema_slow,
                    now=now_ist,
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
        self, sub_keys: List[str], today: date, today_iso: str, now_ist: datetime
    ) -> None:
        for ukey, (prof_key, sym) in list(self._underlying_map.items()):
            prof = cfg.PROFILES[prof_key]
            snap_u = self.md.snapshot(ukey, prof.signal_timeframe_min)
            ref_px = snap_u.last_bar.close if snap_u.last_bar else 0.0
            exp = self.resolver.nearest_valid_expiry(
                sym, prof.min_dte_trading_days, today
            )
            if ref_px <= 0 or exp is None:
                continue
            for opt_side in (m.Side.CE, m.Side.PE):
                for oc in self.resolver.resolve_strike_band(
                    sym, ref_px, opt_side, exp, width=2
                ):
                    sub_keys.append(oc.instrument_key)
                    self.md.ensure_series(oc.instrument_key, 5)
                    if prof.require_opt_vwap_confirm:
                        self.md.ensure_series(oc.instrument_key, 15)
                        self.md.seed_bars(
                            oc.instrument_key,
                            15,
                            _fetch_v3_candles(oc.instrument_key, "minutes", "15", 2),
                            now=now_ist,
                        )
        for pos in self.positions.open_positions.values():
            sub_keys.append(pos.contract.instrument_key)
            self.md.ensure_series(pos.contract.instrument_key, 5)
        for shadow in self.shadow_lab.open_shadows.values():
            sub_keys.append(shadow.contract.instrument_key)
            self.md.ensure_series(shadow.contract.instrument_key, 5)
            if shadow.entry_ts.date() < today:
                shadow.pending_exit_reason = shadow.pending_exit_reason or "EXIT_EOD"
        self.shadow.flatten_all(
            "EXIT_EOD", self.md, now_ist, before_day=today_iso, force_mark=True
        )
        for pv_key in self.shadow.active_contract_keys():
            sub_keys.append(pv_key)

    def _bootstrap_instruments_and_candles(self) -> tuple[List[str], List[str]]:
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
        candle_cache = self._fetch_candle_cache(fetch_specs)

        seeded_series = sum(1 for bars in candle_cache.values() if bars)
        min_expected_series = max(1, len(fetch_specs) // 4) if fetch_specs else 0
        bootstrap_complete = (not fetch_specs) or (seeded_series >= min_expected_series)

        with self._state_lock:
            self._bootstrap_last_attempt_mono = time.monotonic()
            if bootstrap_complete:
                self._bootstrap_day = today_iso
                self._bootstrap_needs_retry = False
            else:
                self._bootstrap_needs_retry = True
            self._underlying_map = new_underlying_map
            self._symbol_to_ukey = new_symbol_to_ukey
            self._symbol_to_futkey = new_symbol_to_futkey
            loaded_pos = self.positions.load_open_positions()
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
                stock_entries, cfg.PROFILES["NSE_STOCK"], candle_cache, today, now_ist
            )
            self._seed_mcx_series(mcx_entries, candle_cache, today, now_ist)
            self._seed_option_bands_and_open_keys(sub_keys, today, today_iso, now_ist)

            unique_keys = list(dict.fromkeys(sub_keys))
            keep_set = set(unique_keys)
            stale_keys = sorted(self._subscribed_keys - keep_set)
            self._subscribed_keys = keep_set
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
        if not pos.pending_exit_reason:
            pos.pending_exit_reason = exit_reason
            self.positions.persist_open_positions()
        exit_reason = pos.pending_exit_reason
        profile = cfg.PROFILES[pos.profile_key]
        if q is None or not q.is_fresh(now, cfg.MAX_FEED_AGE_SEC):
            if not force_mark:
                return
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
            exit_reason=exit_reason,
        )
        if not fill.filled_lots:
            return
        if pos.tick_trail_complete and (
            not pos.tick_trail or pos.tick_trail[-1][0] != now.isoformat()
        ):
            exit_bid = book_price(q, pos.contract, m.OrderSide.SELL, pos.lots)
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
            trade_id, fill, underlying_exit_px=u_exit_px
        )
        self._last_5m_eval_bucket.pop(trade_id, None)
        self.risk.record_closed_trade(closed, profile)
        self.shadow.evaluate_closed_trade(closed, track_open=True)
        if self._dashboard_notify is not None:
            try:
                self._dashboard_notify()
            except Exception:
                pass
        log.info(
            "CLOSED %s %s (%s | %s) net=Rs%.2f (%.2fR)",
            closed.symbol,
            closed.trading_symbol,
            closed.exit_reason,
            closed.exit_stage,
            closed.net_pnl_inr,
            closed.net_r,
        )

    def _evaluate_5m_clock_guards(self, now: datetime) -> None:
        """Phase 4 fix #1: Drives PositionManager & ShadowLab on_5m_bar_close on the 5m
        clock so illiquid options with zero prints cannot bypass EXIT_DEAD_TRADE,
        EXIT_IV_CRUSH_STALL, or EXIT_STALL_TIME. Requires >=240s elapsed since entry
        before first bar increment so late-bucket entries are not penalized.
        """
        bucket = now.replace(minute=(now.minute // 5) * 5, second=0, microsecond=0)
        for tid, pos in list(self.positions.open_positions.items()):
            if bucket <= pos.entry_ts or (now - pos.entry_ts).total_seconds() < 240.0:
                continue
            if self._last_5m_eval_bucket.get(tid) == bucket:
                continue
            self._last_5m_eval_bucket[tid] = bucket
            q = self.md.latest_quote(pos.contract.instrument_key)
            live_bid = (
                q.bid if (q and q.bid > 0) else (pos.last_live_bid or pos.entry_fill)
            )
            live_iv = self.md.microstructure(pos.contract.instrument_key).iv
            rsn = self.positions.on_5m_bar_close(tid, live_bid, live_iv=live_iv)
            if rsn:
                self._execute_exit(tid, rsn, now)

        for sid, sp in list(self.shadow_lab.open_shadows.items()):
            if bucket <= sp.entry_ts or (now - sp.entry_ts).total_seconds() < 240.0:
                continue
            if self._last_5m_eval_bucket.get(sid) == bucket:
                continue
            self._last_5m_eval_bucket[sid] = bucket
            q = self.md.latest_quote(sp.contract.instrument_key)
            s_bid = (
                q.bid
                if (q and q.bid > 0)
                else (
                    (book_price(q, sp.contract, m.OrderSide.SELL, 1) if q else None)
                    or (q.ltp if (q and q.ltp > 0) else None)
                    or sp.last_live_bid
                    or sp.entry_fill
                )
            )
            live_iv = self.md.microstructure(sp.contract.instrument_key).iv
            closed_sh = self.shadow_lab.on_5m_bar_close(
                sp.contract.instrument_key, s_bid, now, live_iv=live_iv, shadow_id=sid
            )
            for rec in closed_sh:
                self._last_5m_eval_bucket.pop(rec.get("shadow_id", ""), None)

    def _manage_underlying_sl_tick(
        self, tid: str, pos: m.Position, quote: m.Quote, now: datetime
    ) -> None:
        if exits.is_catastrophic_underlying_breach(
            pos.contract.side, quote.ltp, pos.underlying_entry, pos.underlying_sl
        ):
            self._execute_exit(tid, "EXIT_UNDERLYING_SL", now)
            return
        if not (pos.underlying_sl_active and pos.active_rung == 0):
            return
        u_breached = (
            pos.contract.side == m.Side.CE and quote.ltp <= pos.underlying_sl
        ) or (pos.contract.side == m.Side.PE and quote.ltp >= pos.underlying_sl)
        opt_q = self.md.latest_quote(pos.contract.instrument_key)
        ref_bid = (
            opt_q.bid if (opt_q and opt_q.bid > 0) else pos.last_live_bid
        ) or pos.entry_fill
        prev_u_breach = pos.u_sl_breach_ticks
        if u_breached and ref_bid < pos.entry_fill:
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
                    u_q.ltp if u_q and u_q.is_fresh(now, cfg.MAX_FEED_AGE_SEC) else 0.0
                )
                opt_micro = self.md.microstructure(pos.contract.instrument_key)
                sized_bid = book_price(quote, pos.contract, m.OrderSide.SELL, pos.lots)
                eval_bid = (
                    sized_bid
                    if (sized_bid is not None and sized_bid > 0)
                    else (quote.bid if quote.bid > 0 else quote.ltp)
                )
                rsn = pos.pending_exit_reason or self.positions.on_tick(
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
                if rsn:
                    self._execute_exit(tid, rsn, now)
            elif u_key and quote.instrument_key == u_key and quote.ltp > 0:
                self._manage_underlying_sl_tick(tid, pos, quote, now)

    def _manage_shadow_positions_on_tick(self, quote: m.Quote, now: datetime) -> None:
        if self.shadow_lab.open_shadows:
            shadow_bid = 0.0
            u_ltp_sh = 0.0
            sh_micro = None
            for sp in self.shadow_lab.open_shadows.values():
                if sp.contract.instrument_key == quote.instrument_key:
                    u_key = self._symbol_to_ukey.get(sp.symbol, "")
                    u_q = self.md.latest_quote(u_key)
                    u_ltp_sh = (
                        u_q.ltp
                        if u_q and u_q.is_fresh(now, cfg.MAX_FEED_AGE_SEC)
                        else 0.0
                    )
                    sized_sh = book_price(quote, sp.contract, m.OrderSide.SELL, 1)
                    shadow_bid = (
                        sized_sh
                        if (sized_sh is not None and sized_sh > 0)
                        else (quote.bid if quote.bid > 0 else (quote.ltp or 0.0))
                    )
                    sh_micro = self.md.microstructure(sp.contract.instrument_key)
                    break
            closed_sh = self.shadow_lab.on_tick(
                quote.instrument_key, shadow_bid, u_ltp_sh, now, opt_micro=sh_micro
            )
            for rec in closed_sh:
                self._last_5m_eval_bucket.pop(rec.get("shadow_id", ""), None)

        if self.shadow.has_pending_for(quote.instrument_key):
            pv_bid = quote.bid if quote.bid > 0 else (quote.ltp or 0.0)
            if pv_bid > 0:
                pv_u_ltp = 0.0
                for pv in self.shadow.pending_variants.values():
                    if pv.contract_key == quote.instrument_key:
                        pv_ukey = self._symbol_to_ukey.get(pv.symbol, "")
                        pv_uq = self.md.latest_quote(pv_ukey)
                        if pv_uq and pv_uq.is_fresh(now, cfg.MAX_FEED_AGE_SEC):
                            pv_u_ltp = pv_uq.ltp
                        break
                self.shadow.on_tick(
                    quote.instrument_key, pv_bid, now, underlying_ltp=pv_u_ltp
                )

    def _presubscribe_drifting_strikes(
        self, quote: m.Quote, now: datetime, sub_to_add: List[str]
    ) -> None:
        trade_age = (now - quote.trade_ts).total_seconds()
        if not (
            quote.instrument_key in self._underlying_map
            and not self.feed_paused
            and self.feed.connected
            and 0 <= trade_age <= cfg.MAX_FEED_AGE_SEC
            and 0 < quote.bid <= quote.ask
        ):
            return
        u_prof_key, u_sym = self._underlying_map[quote.instrument_key]
        u_prof = cfg.PROFILES[u_prof_key]
        u_exp = self.resolver.nearest_valid_expiry(
            u_sym, u_prof.min_dte_trading_days, now.date()
        )
        if u_exp is None or quote.ltp <= 0:
            return
        for opt_side in (m.Side.CE, m.Side.PE):
            for oc in self.resolver.resolve_strike_band(
                u_sym, quote.ltp, opt_side, u_exp, width=1
            ):
                if oc is not None and oc.instrument_key not in self._subscribed_keys:
                    self._subscribed_keys.add(oc.instrument_key)
                    self.md.ensure_series(oc.instrument_key, 5)
                    sub_to_add.append(oc.instrument_key)

    def _subscribe_bar_strikes(
        self,
        sym: str,
        prof: cfg.AssetProfile,
        ref_close: float,
        now: datetime,
        sub_to_add: List[str],
    ) -> None:
        exp = self.resolver.nearest_valid_expiry(
            sym, prof.min_dte_trading_days, now.date()
        )
        if exp is None:
            return
        for opt_side in (m.Side.CE, m.Side.PE):
            for oc in self.resolver.resolve_strikes(sym, ref_close, opt_side, exp):
                if oc is not None and oc.instrument_key not in self._subscribed_keys:
                    self._subscribed_keys.add(oc.instrument_key)
                    self.md.ensure_series(oc.instrument_key, 5)
                    if prof.require_opt_vwap_confirm:
                        self.md.ensure_series(oc.instrument_key, 15)
                    sub_to_add.append(oc.instrument_key)

    def _execute_immediate_paper_entry(
        self,
        sig: m.Signal,
        prof: cfg.AssetProfile,
        lots: int,
        now: datetime,
        sub_to_add: List[str],
        *,
        fill_mode: str = "IMMEDIATE",
    ) -> bool:
        q = self.md.latest_quote(sig.contract.instrument_key)
        if q is None:
            return False
        fill = self.execution.submit_paper_order(
            lane=sig.lane,
            profile=prof,
            symbol=sig.symbol,
            contract=sig.contract,
            order_side=m.OrderSide.BUY,
            lots=lots,
            quote=q,
            now=now,
        )
        if not fill.filled_lots:
            return False
        self.positions.open_position(
            sig, fill, extra_telemetry={"fill_mode": fill_mode}
        )
        self.md.ensure_series(sig.contract.instrument_key, 5)
        if sig.contract.instrument_key not in self._subscribed_keys:
            self._subscribed_keys.add(sig.contract.instrument_key)
            sub_to_add.append(sig.contract.instrument_key)
        if self._dashboard_notify is not None:
            try:
                self._dashboard_notify()
            except Exception:
                pass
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
        self, bar: m.Bar, now: datetime, sub_to_add: List[str]
    ) -> None:
        close_age = (
            now - bar.ts - timedelta(minutes=bar.timeframe_min)
        ).total_seconds()
        if not 0 <= close_age <= cfg.MAX_FEED_AGE_SEC:
            return
        prof_key, sym = self._underlying_map[bar.instrument_key]
        prof = cfg.PROFILES[prof_key]
        if bar.timeframe_min != prof.signal_timeframe_min:
            return
        self._subscribe_bar_strikes(sym, prof, bar.close, now, sub_to_add)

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
        )
        if sig is None or verdict is None or not verdict.approved:
            if sig is None and bool(getattr(cfg, "ARMED_INTRABAR_ENABLED", True)):
                self.strategy.arm_from_closed_bar(
                    profile_key=prof_key,
                    symbol=sym,
                    underlying_key=bar.instrument_key,
                    bar=bar,
                    now=now,
                    ws_connected=self.feed.connected,
                    last_tick_ts=self.feed.last_tick_ts,
                    feed_paused=self.feed_paused,
                )
            return
        if sig.setup_reason.startswith("INTRABAR_"):
            self._execute_immediate_paper_entry(
                sig,
                prof,
                verdict.lots,
                now,
                sub_to_add,
                fill_mode="IMMEDIATE_INTRABAR",
            )
            return
        if (
            getattr(cfg, "PULLBACK_LIMIT_ENABLED", False)
            and float(getattr(cfg, "PULLBACK_LIMIT_DEPTH_R", 0.0)) > 0.0
        ):
            self._enqueue_pullback_limit(sig, prof, verdict.lots, now, sub_to_add)
            return
        self._execute_immediate_paper_entry(
            sig, prof, verdict.lots, now, sub_to_add, fill_mode="IMMEDIATE"
        )

    def _enqueue_pullback_limit(
        self,
        sig: m.Signal,
        prof: cfg.AssetProfile,
        lots: int,
        now: datetime,
        sub_to_add: List[str],
    ) -> None:
        """Enqueues a resting -0.25R pullback limit order in PAPER mode with
        strict-through
        fill and timeout.
        """
        if any(
            pb["signal"].symbol == sig.symbol for pb in self._pending_pullbacks.values()
        ):
            return
        depth_r = float(getattr(cfg, "PULLBACK_LIMIT_DEPTH_R", 0.25))
        timeout_sec = int(getattr(cfg, "PULLBACK_LIMIT_TIMEOUT_SEC", 180))
        raw_limit = sig.signal_ask - depth_r * sig.opt_risk_pts
        limit_px = round_to_tick(
            max(sig.contract.tick_size, raw_limit), sig.contract.tick_size
        )
        self._pending_pullbacks[sig.signal_id] = {
            "signal": sig,
            "profile": prof,
            "lots": lots,
            "limit_px": limit_px,
            "created_ts": now,
            "expires_ts": now + timedelta(seconds=timeout_sec),
        }
        self.md.ensure_series(sig.contract.instrument_key, 5)
        if sig.contract.instrument_key not in self._subscribed_keys:
            self._subscribed_keys.add(sig.contract.instrument_key)
            sub_to_add.append(sig.contract.instrument_key)
        log.info(
            "QUEUED PULLBACK LIMIT %s %s limit=%.2f (ask=%.2f, -%.2fR, ttl=%ds)",
            sig.symbol,
            sig.contract.trading_symbol,
            limit_px,
            sig.signal_ask,
            depth_r,
            timeout_sec,
        )

    def _expire_pending_pullbacks(
        self, now: datetime, *, force_cancel_reason: str = ""
    ) -> int:
        """Cancels timed-out (or EOD-flushed) working pullback limit orders and logs
        PULLBACK_TIMEOUT.
        """
        expired = 0
        for sid, pb in list(self._pending_pullbacks.items()):
            if force_cancel_reason or now >= pb["expires_ts"]:
                self._pending_pullbacks.pop(sid, None)
                sig: m.Signal = pb["signal"]
                rsn = force_cancel_reason or "PULLBACK_TIMEOUT"
                self.strategy._emit(
                    m.DecisionEvent(
                        now,
                        sig.lane,
                        sig.symbol,
                        sig.bar_ts,
                        m.DecisionStatus.INVALIDATED_PRE_EXEC,
                        rsn,
                        detail=(
                            f"{sig.contract.trading_symbol} limit={pb['limit_px']:.2f} "
                            f"ask={sig.signal_ask:.2f}"
                        ),
                        signal_id=sig.signal_id,
                        shadow_tags=sig.shadow_tags,
                    )
                )
                log.info(
                    "CANCELLED PULLBACK LIMIT %s %s (%s limit=%.2f)",
                    sig.symbol,
                    sig.contract.trading_symbol,
                    rsn,
                    pb["limit_px"],
                )
                expired += 1
        return expired

    def _manage_pending_pullbacks_on_tick(self, quote: m.Quote, now: datetime) -> None:
        """Checks working pullback limit orders against live ticks using strict-through
        fill rules.
        """
        if not self._pending_pullbacks:
            return
        self._expire_pending_pullbacks(now)
        strict_through = bool(getattr(cfg, "PULLBACK_LIMIT_STRICT_THROUGH", True))
        for sid, pb in list(self._pending_pullbacks.items()):
            sig: m.Signal = pb["signal"]
            if quote.instrument_key != sig.contract.instrument_key:
                continue
            tick = sig.contract.tick_size
            limit_px = float(pb["limit_px"])
            eps = 1e-6
            if strict_through:
                ask_hit = quote.ask > 0 and quote.ask <= (limit_px - tick + eps)
                ltp_hit = quote.ltp > 0 and quote.ltp <= (limit_px - tick + eps)
            else:
                ask_hit = quote.ask > 0 and quote.ask <= (limit_px + eps)
                ltp_hit = quote.ltp > 0 and quote.ltp <= (limit_px + eps)
            if not (ask_hit or ltp_hit):
                continue
            self._pending_pullbacks.pop(sid, None)
            if self.feed_paused:
                continue
            u_key = self._symbol_to_ukey.get(sig.symbol, "")
            min_u_drift = float(getattr(cfg, "PULLBACK_LIMIT_MIN_U_DRIFT_1M_ATR", -0.15))
            if u_key and sig.atr_value > 0:
                u_q = self.md.latest_quote(u_key)
                u_prev = self.md.price_ago(u_key, 60.0, now=now)
                if (
                    u_q is not None
                    and u_q.ltp > 0
                    and u_prev is not None
                    and u_prev > 0
                ):
                    signed_u = (
                        (u_q.ltp - u_prev)
                        if sig.side == m.Side.CE
                        else (u_prev - u_q.ltp)
                    )
                    u_drift_1m_atr = signed_u / sig.atr_value
                    if u_drift_1m_atr < min_u_drift:
                        self.strategy._emit(
                            m.DecisionEvent(
                                now,
                                sig.lane,
                                sig.symbol,
                                sig.bar_ts,
                                m.DecisionStatus.INVALIDATED_PRE_EXEC,
                                "PULLBACK_REVERSAL_CANCEL",
                                detail=(
                                    f"u_drift_1m_atr={u_drift_1m_atr:.2f}<{min_u_drift:.2f} "
                                    f"limit={limit_px:.2f}"
                                ),
                                signal_id=sig.signal_id,
                                shadow_tags=sig.shadow_tags,
                            )
                        )
                        log.info(
                            "CANCELLED PULLBACK REVERSAL %s %s (u_drift_1m_atr=%.2f<%.2f)",
                            sig.symbol,
                            sig.contract.trading_symbol,
                            u_drift_1m_atr,
                            min_u_drift,
                        )
                        continue
            prof: cfg.AssetProfile = pb["profile"]
            buy_chg = compute_order_charges(
                prof.exchange, "BUY", sig.contract.lot_size, limit_px
            )["total"]
            sell_chg = compute_order_charges(
                prof.exchange, "SELL", sig.contract.lot_size, limit_px
            )["total"]
            verdict = self.risk.evaluate(
                sig, prof, self.positions.open_positions, buy_chg + sell_chg, now
            )
            if not verdict.approved:
                self.strategy._emit(
                    m.DecisionEvent(
                        now,
                        sig.lane,
                        sig.symbol,
                        sig.bar_ts,
                        m.DecisionStatus.REJECTED_RISK,
                        f"PULLBACK_{verdict.reason_code}",
                        signal_id=sig.signal_id,
                        shadow_tags=sig.shadow_tags,
                    )
                )
                continue
            fill = self.execution.submit_paper_limit_fill(
                lane=sig.lane,
                profile=prof,
                symbol=sig.symbol,
                contract=sig.contract,
                order_side=m.OrderSide.BUY,
                lots=verdict.lots,
                limit_price=limit_px,
                now=now,
            )
            if fill.filled_lots:
                wait_sec = round(
                    max(0.0, (now - pb["created_ts"]).total_seconds()), 1
                )
                savings_pts = round(sig.signal_ask - fill.fill_price, 2)
                savings_r = round(
                    savings_pts / max(0.05, sig.opt_risk_pts), 3
                )
                self.positions.open_position(
                    sig,
                    fill,
                    extra_telemetry={
                        "fill_mode": "PULLBACK_LIMIT",
                        "pullback_wait_sec": wait_sec,
                        "pullback_savings_pts": savings_pts,
                        "pullback_savings_r": savings_r,
                    },
                )
                self.md.ensure_series(sig.contract.instrument_key, 5)
                if self._dashboard_notify is not None:
                    try:
                        self._dashboard_notify()
                    except Exception:
                        pass
                log.info(
                    "OPENED PAPER PULLBACK %s %s @ %.2f (signal_ask=%.2f)",
                    sig.symbol,
                    sig.contract.trading_symbol,
                    fill.fill_price,
                    sig.signal_ask,
                )

    async def _tick_router(self) -> None:
        while not self._stop_event.is_set():
            try:
                quote: m.Quote = await self.tick_queue.get()
                now = clock.now_ist()
                self.update_feed_pause_guard(now)
                sub_to_add: List[str] = []

                with self._state_lock:
                    closed_bars = self.md.on_tick(quote)
                    if not quote.is_fresh(now, cfg.MAX_FEED_AGE_SEC):
                        continue
                    self._manage_pending_pullbacks_on_tick(quote, now)
                    self._manage_open_positions_on_tick(quote, now)
                    self._manage_shadow_positions_on_tick(quote, now)
                    self._presubscribe_drifting_strikes(quote, now, sub_to_add)
                    if (
                        quote.instrument_key in self._underlying_map
                        and bool(getattr(cfg, "ARMED_INTRABAR_ENABLED", True))
                    ):
                        ib_prof_key, ib_sym = self._underlying_map[quote.instrument_key]
                        _ev_ib, sig_ib, verdict_ib = (
                            self.strategy.evaluate_armed_intrabar_trigger(
                                profile_key=ib_prof_key,
                                symbol=ib_sym,
                                underlying_key=quote.instrument_key,
                                quote=quote,
                                now=now,
                                ws_connected=self.feed.connected,
                                last_tick_ts=self.feed.last_tick_ts,
                                open_positions=self.positions.open_positions,
                                feed_paused=self.feed_paused,
                                fut_key=self._symbol_to_futkey.get(ib_sym),
                            )
                        )
                        if (
                            sig_ib is not None
                            and verdict_ib is not None
                            and verdict_ib.approved
                        ):
                            self._execute_immediate_paper_entry(
                                sig_ib,
                                cfg.PROFILES[ib_prof_key],
                                verdict_ib.lots,
                                now,
                                sub_to_add,
                                fill_mode="IMMEDIATE_INTRABAR",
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

                if sub_to_add:
                    await self.feed.subscribe(
                        list(dict.fromkeys(sub_to_add)), mode="full"
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.exception("Tick router error (continuing): %s", exc)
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
            retry_cooldown = 15.0 if self.feed.connected else 60.0
            if (time.monotonic() - self._bootstrap_last_attempt_mono) < retry_cooldown:
                return
        if not need_bootstrap:
            return
        try:
            await asyncio.to_thread(self.resolver.refresh_holidays_from_upstox)
        except Exception as exc:
            log.warning("Holiday refresh warning: %s", exc)
        if not is_trading_day(now, self.resolver):
            return
        try:
            backfilled = ensure_latest_quant_brief(
                cfg.REPORTS_DIR, today_iso=today_iso, now=now
            )
            if backfilled is not None:
                log.info("Backfilled missing Quant Brief on rollover: %s", backfilled.name)
        except Exception as exc:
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
        except Exception as exc:
            log.error("Daily rollover bootstrap failed: %s", exc)
        finally:
            self._bootstrapping = False

    def _run_watchdog_clock_exits(self, now: datetime, today_iso: str, hm: int) -> None:
        if self._pending_pullbacks:
            self._expire_pending_pullbacks(now)
        if self.positions.open_positions or self.shadow_lab.open_shadows:
            self._evaluate_5m_clock_guards(now)
        for tid, pos in list(self.positions.open_positions.items()):
            rsn = pos.pending_exit_reason or self.positions.check_clock_exit(tid, now)
            if rsn:
                self._execute_exit(tid, rsn, now)
        self.shadow_lab.check_clock_exits(self.md, now)
        self.shadow.check_clock_exits(self.md, now)

        if hm >= 1525 and self._nse_shadow_flattened_day != today_iso:
            n_nse = self.shadow_lab.flatten_all(
                "EXIT_EOD", self.md, now, lane_filter=m.Lane.NSE_STOCKS
            )
            n_nse_pv = self.shadow.flatten_all(
                "EXIT_EOD", self.md, now, lane_filter=m.Lane.NSE_STOCKS
            )
            self._nse_shadow_flattened_day = today_iso
            if n_nse or n_nse_pv:
                log.info(
                    "Flattened %d NSE Shadow Lab + %d post-exit variants at 15:25 CAS "
                    "2.0",
                    n_nse,
                    n_nse_pv,
                )

        if (
            hm >= mcx_eod_flatten_hhmm(now)
            and self._mcx_shadow_flattened_day != today_iso
        ):
            n_mcx = self.shadow_lab.flatten_all("EXIT_EOD", self.md, now)
            n_mcx_pv = self.shadow.flatten_all("EXIT_EOD", self.md, now)
            self._mcx_shadow_flattened_day = today_iso
            if n_mcx or n_mcx_pv:
                log.info(
                    "Flattened %d MCX Shadow Lab + %d post-exit variants at EOD",
                    n_mcx,
                    n_mcx_pv,
                )

        if should_auto_shutdown(now) and self._eod_summary_written_day != today_iso:
            self._run_eod_auto_shutdown(now, today_iso)

    def _run_eod_auto_shutdown(self, now: datetime, today_iso: str) -> None:
        if self._pending_pullbacks:
            self._expire_pending_pullbacks(
                now, force_cancel_reason="PULLBACK_EOD_CANCEL"
            )
        for tid in list(self.positions.open_positions.keys()):
            self._execute_exit(tid, "EXIT_EOD", now, force_mark=True)
        self.shadow_lab.flatten_all("EXIT_EOD", self.md, now, force_mark=True)
        self.shadow.flatten_all("EXIT_EOD", self.md, now, force_mark=True)
        self.positions.persist_open_positions()
        self.shadow_lab.persist_state()
        self.shadow.persist_state()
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
            except Exception as exc:
                log.debug("caffeinate spawn skipped: %s", exc)
        elif not market_active and running:
            try:
                proc.terminate()
            except Exception as exc:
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
                with self._state_lock:
                    self._run_watchdog_clock_exits(now, today_iso, hm)
                    has_active_work = bool(
                        self.positions.open_positions
                        or self._pending_pullbacks
                        or self.shadow_lab.open_shadows
                    )
                market_active = (
                    is_trading_day(now, self.resolver)
                    and is_any_market_open(now)
                    and not should_auto_shutdown(now)
                )
                await self._sync_caffeinate(market_active)
                if not market_active and not has_active_work:
                    sleep_sec = 60.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.exception("Clock watchdog error (continuing): %s", exc)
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
            backfilled = ensure_latest_quant_brief(
                cfg.REPORTS_DIR, today_iso=now.date().isoformat(), now=now
            )
            if backfilled is not None:
                log.info("Backfilled missing Quant Brief on startup: %s", backfilled.name)
        except Exception as exc:
            log.warning("Startup Quant Brief backfill warning: %s", exc)
        self._start_dashboard_thread()

        try:
            await asyncio.to_thread(self.resolver.refresh_holidays_from_upstox)
        except Exception as exc:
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
            self.shadow.persist_state()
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
        except Exception:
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
            log.exception("Expansion daemon crashed with unhandled exception: %s", exc)
            send_desktop_alert(
                "MCX Paper Daemon CRASHED",
                f"{type(exc).__name__}: {exc}",
                level="CRITICAL",
            )
        raise
    finally:
        try:
            loop.close()
        except Exception as exc:
            log.debug("Event loop close warning: %s", exc)
        lock.release()
        if daemon._restart_requested:
            if os.environ.get("XPC_SERVICE_NAME") != "com.titanium.mcx.paper":
                old_pid = os.getpid()
                py_exec = shlex.quote(sys.executable)
                daemon_script = shlex.quote(str(cfg.PKG_DIR / "daemon.py"))
                pkg_dir = shlex.quote(str(cfg.PKG_DIR))
                env_file = shlex.quote(str(cfg.ENV_FILE_PATH))
                log_dir = Path.home() / "Library" / "Logs" / "mcx-desk"
                os.makedirs(log_dir, mode=0o700, exist_ok=True)
                log_file = shlex.quote(str(log_dir / "mcx_daemon.log"))
                relaunch_cmd = (
                    f"for _ in $(seq 1 40); do kill -0 {old_pid} 2>/dev/null || break; "
                    "sleep 0.2; done; "
                    f"sleep 0.5; cd {pkg_dir} && EXPANSION_EXECUTION_MODE=PAPER "
                    f"TITANIUM_ENV_FILE={env_file} PYTHONDONTWRITEBYTECODE=1 "
                    f"exec {py_exec} {daemon_script} >> {log_file} 2>&1"
                )
                spawn_detached_process(
                    ["/bin/bash", "-c", relaunch_cmd], cwd=str(cfg.PKG_DIR)
                )
            sys.exit(0)


if __name__ == "__main__":
    main()
