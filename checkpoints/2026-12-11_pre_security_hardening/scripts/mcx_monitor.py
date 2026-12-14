#!/usr/bin/env python3
"""Log-only MCX desk monitor.

Appends HEALTH lines to reports/monitor/monitor_<YYYY-MM-DD>.txt, mirroring the
intraday monitor format. No alerts, no other outputs, no orders.
"""

from __future__ import annotations

import json
import os
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

IST = timezone(timedelta(hours=5, minutes=30))
ROOT = Path(__file__).resolve().parent.parent
STATE_URL = os.environ.get("MCX_STATE_URL", "http://127.0.0.1:8501/api/state")
OPEN_INTERVAL = 60
CLOSED_INTERVAL = 600
STALE_SEC = 300
MONITOR_DIR = ROOT / "reports" / "monitor"


def now_ist() -> datetime:
    return datetime.now(IST)


def log_line(kind: str, message: str) -> None:
    MONITOR_DIR.mkdir(parents=True, exist_ok=True)
    line = f"{now_ist():%H:%M:%S}  {kind.upper():8s} {message}\n"
    path = MONITOR_DIR / f"monitor_{now_ist():%Y-%m-%d}.txt"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line)
    print(line, end="", flush=True)


def fetch_state(timeout: float = 5.0) -> dict:
    request = urllib.request.Request(STATE_URL, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def pid_alive(pid: object) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except (ProcessLookupError, PermissionError, TypeError, ValueError):
        return False


def evaluate(state: dict) -> tuple[str, str]:
    pid = state.get("pid")
    if not pid_alive(pid):
        return "CRITICAL", f"dashboard up but daemon pid {pid} is not running"

    market_closed = bool(state.get("market_closed"))
    feed_state = str(state.get("feed_state") or "UNKNOWN")
    last_tick = state.get("last_tick_ts")
    age = max(0.0, time.time() - float(last_tick)) if last_tick else None

    if market_closed:
        return "HEALTH", f"asleep · dashboard up · pid {pid} · feed {feed_state}"

    problems = []
    if state.get("feed_paused"):
        problems.append(f"feed paused ({state.get('feed_paused_reason') or 'unknown reason'})")
    if feed_state.upper() in {"DISCONNECTED", "STALE", "DOWN"}:
        problems.append(f"feed {feed_state.lower()}")
    if age is not None and age > STALE_SEC:
        problems.append(f"tick age {age:.0f}s")
    if problems:
        return "WARN", " · ".join(problems) + f" · pid {pid} · feed {feed_state}"

    tick = f" · tick age {age:.0f}s" if age is not None else ""
    return "HEALTH", f"open · dashboard up · pid {pid} · feed {feed_state}{tick}"


def main() -> None:
    while True:
        state = None
        try:
            state = fetch_state()
            level, message = evaluate(state)
        except Exception as exc:
            level, message = "CRITICAL", f"dashboard unreachable ({exc})"

        log_line(level, message)
        interval = OPEN_INTERVAL if state is None or not state.get("market_closed") else CLOSED_INTERVAL
        time.sleep(interval)


if __name__ == "__main__":
    main()