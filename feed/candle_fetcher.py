"""Upstox V3 historical/intraday candle seeder and feed lifecycle helpers."""

from __future__ import annotations

import json
import logging
import secrets
import threading
import time
import urllib.error
import urllib.parse
from collections import deque
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from core import clock
from core import config as cfg
from core import models as m
from core.io_utils import https_request, https_urlopen
from feed.v3_feed import read_access_token_readonly

log = logging.getLogger("feed.candle_fetcher")
_SYS_RNG = secrets.SystemRandom()


class _CandleRateLimiter:
    """Thread-safe pacing guard keeping candle REST calls well below Upstox's
    50 req/sec and 2,000 req / 30 min standard API caps.
    """

    def __init__(
        self,
        *,
        max_per_sec: int = 8,
        max_per_30m: int = 1500,
    ) -> None:
        self._max_per_sec = max(1, int(max_per_sec))
        self._max_per_30m = max(1, int(max_per_30m))
        self._lock = threading.Lock()
        self._sec_ts: deque[float] = deque()
        self._win_ts: deque[float] = deque()

    def acquire(self) -> bool:
        """Waits for per-second pacing if needed. Returns False if 30-min budget is
        exhausted so callers abort cleanly instead of breaching Upstox quotas.
        """
        while True:
            sleep_for = 0.0
            with self._lock:
                now = time.monotonic()
                while self._win_ts and (now - self._win_ts[0]) >= 1800.0:
                    self._win_ts.popleft()
                if len(self._win_ts) >= self._max_per_30m:
                    return False
                while self._sec_ts and (now - self._sec_ts[0]) >= 1.0:
                    self._sec_ts.popleft()
                if len(self._sec_ts) < self._max_per_sec:
                    self._sec_ts.append(now)
                    self._win_ts.append(now)
                    return True
                sleep_for = max(0.02, 1.0 - (now - self._sec_ts[0]))
            time.sleep(sleep_for)


_RATE_LIMITER = _CandleRateLimiter(max_per_sec=8, max_per_30m=1500)


def fetch_v3_candles(
    instrument_key: str,
    unit: str,
    interval: str,
    days_back: int = 5,
    *,
    on_alert: Callable[[str, str, str], None] | None = None,
) -> list[m.Bar]:
    """Read-only Upstox V3 historical + intraday candle seeder with HTTP 429 exponential
    backoff, per-second/30-min rate-limit pacing, and daily-unit intraday skip.
    """
    token = read_access_token_readonly()
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": cfg.HTTP_USER_AGENT,
    }
    ek = urllib.parse.quote(instrument_key, safe="")
    to_dt = clock.today_ist()
    from_dt = to_dt - timedelta(days=days_back)
    raw_map: dict[str, list[Any] | tuple[Any, ...]] = {}

    urls = [
        f"https://api.upstox.com/v3/historical-candle/{ek}/{unit}/{interval}/{to_dt.isoformat()}/{from_dt.isoformat()}",
    ]
    if str(unit).lower() != "days":
        urls.append(
            f"https://api.upstox.com/v3/historical-candle/intraday/{ek}/{unit}/{interval}"
        )
    for url in urls:
        for attempt in range(3):
            if not _RATE_LIMITER.acquire():
                log.warning(
                    "Candle seed 30-min REST budget exhausted; skipping %s (%s %s)",
                    instrument_key,
                    unit,
                    interval,
                )
                return []
            try:
                req = https_request(url, headers=headers)
                with https_urlopen(req, timeout=15) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                raw_data = data.get("data") if isinstance(data, dict) else None
                data_obj: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
                candles_raw = data_obj.get("candles")
                candles: list[Any] = (
                    candles_raw if isinstance(candles_raw, list) else []
                )
                for c in candles:
                    if isinstance(c, (list, tuple)) and len(c) >= 6:
                        raw_map[str(c[0])] = c
                break
            except urllib.error.HTTPError as exc:
                try:
                    if exc.code == 429 and attempt < 2:
                        raw_ra = exc.headers.get("Retry-After") if exc.headers else None
                        delay = (1.5 * (2**attempt)) + _SYS_RNG.uniform(0.1, 0.6)
                        if raw_ra:
                            try:
                                delay = max(0.5, min(30.0, float(str(raw_ra).strip())))
                            except (TypeError, ValueError):
                                pass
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
                            "Upstox token expired/unauthorized (HTTP %d) during candle seed",
                            exc.code,
                        )
                        if on_alert is not None:
                            on_alert(
                                "Upstox Token Expired",
                                f"Candle seed rejected with HTTP {exc.code}. Refresh "
                                "UPSTOX_ACCESS_TOKEN in .env.",
                                "CRITICAL",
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
                finally:
                    exc.close()
            except (
                urllib.error.URLError,
                TimeoutError,
                OSError,
                json.JSONDecodeError,
                ValueError,
            ) as exc:
                log.warning(
                    "Candle seed warning (%s %s): %s", instrument_key, interval, exc
                )
                break

    if unit == "minutes":
        try:
            tf_min = int(interval)
        except (TypeError, ValueError):
            log.warning(
                "Invalid candle interval=%r for %s; defaulting tf_min=1",
                interval,
                instrument_key,
            )
            tf_min = 1
    else:
        tf_min = 1440
    bars: list[m.Bar] = []
    for k in sorted(raw_map.keys()):
        c = raw_map[k]
        if not isinstance(c, (list, tuple)) or len(c) < 6:
            continue
        try:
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
                    oi=float(c[6]) if len(c) > 6 and c[6] is not None else 0.0,
                )
            )
        except (TypeError, ValueError) as exc:
            log.warning(
                "Skipping malformed candle row for %s (%s): %s",
                instrument_key,
                interval,
                exc,
            )
            continue
    return bars
