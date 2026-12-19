"""Upstox V3 historical/intraday candle seeder and feed lifecycle helpers."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import logging
import secrets
import time
from typing import Any, Callable, Dict, List, Optional
import urllib.error
import urllib.parse

from core import clock
from core import config as cfg
from core.io_utils import https_request, https_urlopen
from core import models as m
from feed.v3_feed import read_access_token_readonly

log = logging.getLogger("feed.candle_fetcher")
_SYS_RNG = secrets.SystemRandom()


def fetch_v3_candles(
    instrument_key: str,
    unit: str,
    interval: str,
    days_back: int = 5,
    *,
    on_alert: Optional[Callable[[str, str, str], None]] = None,
) -> List[m.Bar]:
    """Read-only Upstox V3 historical + intraday candle seeder with HTTP 429 exponential
    backoff.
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
                try:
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
