"""Upstox V2/V3 API-First Read-Only Broker Client.

Implements read-only Upstox endpoints for brokerage, market timings, exchange status,
and V3 option greeks, paired with a strict zero-fallback 2-second retry policy for live
market data. Zero live order, margin, or funds endpoints.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from collections.abc import Callable, Iterable
from typing import Any, cast

from core import config as cfg
from core.io_utils import https_request, https_urlopen
from feed.v3_feed import read_access_token_readonly

log = logging.getLogger("expansion.upstox_broker_api")

UPSTOX_API_HOST = (
    os.getenv("UPSTOX_API_HOST", "api.upstox.com").strip() or "api.upstox.com"
)
UPSTOX_SCHEME = "https"

PATH_V2_BROKERAGE = "/v2/charges/brokerage"
PATH_V2_MARKET_TIMINGS = "/v2/market/timings/{date}"
PATH_V2_MARKET_STATUS = "/v2/market/status/{exchange}"
PATH_V2_OPTION_CHAIN = "/v2/option/chain"
PATH_V3_OPTION_GREEK = "/v3/market-quote/option-greek"
PATH_V3_FULL_QUOTES = "/v3/market-quote/quotes"


class LiveDataUnavailableError(RuntimeError):
    """Raised when live Upstox market data cannot be fetched after strict retries (zero
    fallback).
    """


class BrokerForbiddenError(RuntimeError):
    """Raised when an Upstox REST endpoint returns HTTP 403 Forbidden so callers can
    circuit-break without repeating forbidden requests.
    """

    def __init__(self, message: str, *, status_code: int = 403) -> None:
        super().__init__(message)
        self.status_code = int(status_code)


class _RestRateLimiter:
    """Shared thread-safe token bucket capping broker REST calls at <= 8 req/sec."""

    def __init__(self, *, max_per_sec: int = 8) -> None:
        self._max_per_sec = max(1, int(max_per_sec))
        self._lock = threading.Lock()
        self._ts: deque[float] = deque()

    def acquire(self, sleep_fn: Callable[[float], None] = time.sleep) -> None:
        while True:
            sleep_for = 0.0
            with self._lock:
                now = time.monotonic()
                while self._ts and (now - self._ts[0]) >= 1.0:
                    self._ts.popleft()
                if len(self._ts) < self._max_per_sec:
                    self._ts.append(now)
                    return
                sleep_for = max(0.02, 1.0 - (now - self._ts[0]))
            sleep_fn(sleep_for)


_BROKER_REST_LIMITER = _RestRateLimiter(max_per_sec=8)


def retry_live_zero_fallback(
    fn: Callable[[], Any],
    *,
    retry_delay_sec: float = 2.0,
    max_attempts: int = 3,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Any:
    """Retries a live-data fetch every `retry_delay_sec` seconds without ever returning
    a
    fabricated fallback.
    """
    if max_attempts < 1:
        raise ValueError("max_attempts must be >= 1")
    last_exc: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            result = fn()
            if result is not None:
                return result
            last_exc = LiveDataUnavailableError("Empty live-data payload")
        except BrokerForbiddenError:
            raise
        except (
            urllib.error.URLError,
            OSError,
            TimeoutError,
            json.JSONDecodeError,
            ValueError,
            RuntimeError,
        ) as exc:
            last_exc = exc
        if attempt < max_attempts:
            retry_after = getattr(last_exc, "retry_after_sec", None)
            delay = (
                max(0.1, min(30.0, float(retry_after)))
                if retry_after is not None
                else float(retry_delay_sec)
            )
            sleep_fn(delay)
    raise LiveDataUnavailableError(
        f"Live Upstox data unavailable after {max_attempts} attempts "
        f"({retry_delay_sec:.1f}s retry): {last_exc}"
    ) from last_exc


class UpstoxBrokerAPI:
    """Read-only Upstox V2/V3 API-first adapter (never places orders)."""

    def __init__(
        self,
        *,
        host: str = UPSTOX_API_HOST,
        token_provider: Callable[[], str] = read_access_token_readonly,
        timeout_sec: float = 10.0,
        retry_delay_sec: float = 2.0,
        max_retries: int = 3,
        http_opener: Callable[[urllib.request.Request, float], dict[str, Any]] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._base_url = f"{UPSTOX_SCHEME}://{host.strip('/')}"
        self._token_provider = token_provider
        self._timeout_sec = float(timeout_sec)
        self._retry_delay_sec = float(retry_delay_sec)
        self._max_retries = int(max_retries)
        self._http_opener = http_opener
        self._sleep_fn = sleep_fn

    def _build_url(self, path: str, query: dict[str, Any] | None = None) -> str:
        url = f"{self._base_url}{path}"
        if query:
            url = f"{url}?{urllib.parse.urlencode(query)}"
        return url

    def _headers(self, *, json_body: bool = False) -> dict[str, str]:
        token = self._token_provider()
        hdrs = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": cfg.HTTP_USER_AGENT,
        }
        if json_body:
            hdrs["Content-Type"] = "application/json"
        return hdrs

    def _request_json(
        self,
        url: str,
        *,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
        timeout_sec: float | None = None,
    ) -> dict[str, Any]:
        _BROKER_REST_LIMITER.acquire(sleep_fn=self._sleep_fn)
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = https_request(
            url,
            data=data,
            headers=self._headers(json_body=payload is not None),
            method=method,
        )
        eff_timeout = self._timeout_sec if timeout_sec is None else float(timeout_sec)
        try:
            if self._http_opener is not None:
                parsed = self._http_opener(req, eff_timeout)
            else:
                with https_urlopen(req, timeout=eff_timeout) as resp:
                    parsed = json.loads(resp.read().decode("utf-8"))
            if not isinstance(parsed, dict):
                raise LiveDataUnavailableError(
                    f"Expected JSON object from Upstox API, got {type(parsed).__name__}"
                )
            return parsed
        except urllib.error.HTTPError as exc:
            try:
                if exc.code == 403:
                    path = urllib.parse.urlsplit(url).path
                    raise BrokerForbiddenError(
                        f"HTTP 403 Forbidden on {path}", status_code=403
                    ) from exc
                if exc.code == 429:
                    raw_ra = exc.headers.get("Retry-After") if exc.headers else None
                    if raw_ra:
                        with contextlib.suppress(TypeError, ValueError):
                            cast(Any, exc).retry_after_sec = max(
                                0.1, min(30.0, float(str(raw_ra).strip()))
                            )
                raise
            finally:
                exc.close()

    def get_brokerage(
        self,
        *,
        instrument_token: str,
        quantity: int,
        product: str = "I",
        transaction_type: str = "BUY",
        price: float,
        max_attempts: int | None = None,
        timeout_sec: float | None = None,
    ) -> dict[str, Any]:
        """Queries GET /v2/charges/brokerage for official Upstox brokerage & statutory
        charges with strict 2-second zero-fallback retry.
        """
        tok = str(instrument_token).strip()
        if not tok:
            raise ValueError("instrument_token must be non-empty")
        if int(quantity) <= 0:
            raise ValueError("quantity must be > 0")
        if float(price) <= 0:
            raise ValueError("price must be > 0")
        side = str(transaction_type).strip().upper()
        if side not in ("BUY", "SELL"):
            raise ValueError(f"Invalid transaction_type: {transaction_type}")
        url = self._build_url(
            PATH_V2_BROKERAGE,
            {
                "instrument_token": tok,
                "quantity": int(quantity),
                "product": str(product).strip().upper() or "I",
                "transaction_type": side,
                "price": round(float(price), 4),
            },
        )
        attempts = self._max_retries if max_attempts is None else int(max_attempts)

        return retry_live_zero_fallback(
            lambda: self._request_json(url, method="GET", timeout_sec=timeout_sec),
            retry_delay_sec=self._retry_delay_sec,
            max_attempts=attempts,
            sleep_fn=self._sleep_fn,
        )

    def get_full_quotes_v3(
        self,
        instrument_keys: Iterable[str],
        *,
        max_attempts: int | None = None,
        timeout_sec: float | None = None,
    ) -> dict[str, Any]:
        """Queries GET /v3/market-quote/quotes in batches of up to 500 keys and
        returns merged `data` dict (read-only snapshot/reconnect recovery).
        """
        keys = list(dict.fromkeys(str(k).strip() for k in instrument_keys if str(k).strip()))
        if not keys:
            return {"status": "success", "data": {}}
        merged: dict[str, Any] = {}
        attempts = self._max_retries if max_attempts is None else int(max_attempts)
        for idx in range(0, len(keys), 500):
            batch = keys[idx : idx + 500]
            url = self._build_url(PATH_V3_FULL_QUOTES, {"instrument_key": ",".join(batch)})
            resp = retry_live_zero_fallback(
                lambda _u=url: self._request_json(_u, method="GET", timeout_sec=timeout_sec),
                retry_delay_sec=self._retry_delay_sec,
                max_attempts=attempts,
                sleep_fn=self._sleep_fn,
            )
            data = resp.get("data") if isinstance(resp, dict) else None
            if isinstance(data, dict):
                merged.update(data)
        return {"status": "success", "data": merged}

    def get_option_chain_v2(
        self,
        instrument_key: str,
        expiry_date: str,
        *,
        timeout_sec: float | None = None,
    ) -> dict[str, Any]:
        """Queries GET /v2/option/chain (NSE/index only; Upstox does not support MCX)."""
        ikey = str(instrument_key).strip()
        if not ikey:
            raise ValueError("instrument_key must be non-empty")
        if ikey.upper().startswith("MCX_"):
            raise ValueError("Upstox /v2/option/chain is not supported for MCX instruments")
        url = self._build_url(
            PATH_V2_OPTION_CHAIN,
            {"instrument_key": ikey, "expiry_date": str(expiry_date).strip()},
        )
        return self._request_json(url, method="GET", timeout_sec=timeout_sec)


    def get_market_timings(self, date_iso: str) -> dict[str, Any]:
        """Queries GET /v2/market/timings/{date} for official exchange session windows.
        Raises BrokerForbiddenError cleanly on HTTP 403 so callers can circuit-break.
        """
        path = PATH_V2_MARKET_TIMINGS.format(
            date=urllib.parse.quote(str(date_iso), safe="")
        )
        return self._request_json(self._build_url(path), method="GET")

    def get_market_status(self, exchange: str) -> dict[str, Any]:
        """Queries GET /v2/market/status/{exchange} (e.g. NSE, NFO, MCX).
        Raises BrokerForbiddenError cleanly on HTTP 403 so callers can circuit-break.
        """
        path = PATH_V2_MARKET_STATUS.format(
            exchange=urllib.parse.quote(str(exchange).upper(), safe="")
        )
        return self._request_json(self._build_url(path), method="GET")

    def get_option_greek(
        self,
        instrument_keys: Iterable[str],
        *,
        max_attempts: int | None = None,
        timeout_sec: float | None = None,
    ) -> dict[str, Any]:
        """Queries GET /v3/market-quote/option-greek in batches of up to 500 keys
        with strict 2-second zero-fallback retry.
        """
        keys = list(dict.fromkeys(str(k).strip() for k in instrument_keys if str(k).strip()))
        if not keys:
            raise ValueError("instrument_keys must be non-empty")
        attempts = self._max_retries if max_attempts is None else int(max_attempts)
        if len(keys) <= 500:
            url = self._build_url(PATH_V3_OPTION_GREEK, {"instrument_key": ",".join(keys)})
            return retry_live_zero_fallback(
                lambda: self._request_json(url, method="GET", timeout_sec=timeout_sec),
                retry_delay_sec=self._retry_delay_sec,
                max_attempts=attempts,
                sleep_fn=self._sleep_fn,
            )
        merged: dict[str, Any] = {}
        for idx in range(0, len(keys), 500):
            batch = keys[idx : idx + 500]
            url = self._build_url(PATH_V3_OPTION_GREEK, {"instrument_key": ",".join(batch)})
            resp = retry_live_zero_fallback(
                lambda _u=url: self._request_json(_u, method="GET", timeout_sec=timeout_sec),
                retry_delay_sec=self._retry_delay_sec,
                max_attempts=attempts,
                sleep_fn=self._sleep_fn,
            )
            data = resp.get("data") if isinstance(resp, dict) else None
            if isinstance(data, dict):
                merged.update(data)
        return {"status": "success", "data": merged}

