"""Upstox V3 WebSocket client with 401/403 token-expiry detection, unsub, queue protection & health telemetry (v4.0)."""
from __future__ import annotations

import asyncio
from datetime import datetime
import importlib.util
import json
import logging
from pathlib import Path
import random
import socket
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Set
import urllib.error
import urllib.request

from core.clock import IST, now_ist, seconds_until_token_expiry
from core import config as cfg
from core import models as m

log = logging.getLogger("expansion.v3_feed")

WS_AUTH_URL = "https://api.upstox.com/v3/feed/market-data-feed/authorize"


class TokenExpiredError(RuntimeError):
    """Raised when Upstox rejects the access token with HTTP 401/403 (daily 03:30 IST expiry)."""


def read_access_token_readonly(env_path: Optional[Path] = None) -> str:
    """Strictly read-only token reader from .env. Prefers 1-year UPSTOX_ANALYTICS_TOKEN, falls back to UPSTOX_ACCESS_TOKEN."""
    path = env_path or cfg.ENV_FILE_PATH
    if not path.is_file():
        raise FileNotFoundError(f"Read-only .env missing: {path}")
    vals = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip().strip('"').strip("'")
            if k in ("UPSTOX_ANALYTICS_TOKEN", "UPSTOX_ACCESS_TOKEN") and v:
                vals[k] = v
    token = vals.get("UPSTOX_ANALYTICS_TOKEN") or vals.get("UPSTOX_ACCESS_TOKEN")
    if token:
        return token
    raise RuntimeError("UPSTOX_ANALYTICS_TOKEN / UPSTOX_ACCESS_TOKEN not found in read-only .env")


def _load_pb2_readonly():
    """Loads Upstox MarketDataFeed_pb2.py from feed/ first, falling back to root or Core Files."""
    candidates = [
        Path(__file__).resolve().parent / "MarketDataFeed_pb2.py",
        cfg.PKG_DIR / "MarketDataFeed_pb2.py",
        cfg.TITANIUM_CORE_DIR / "Core Files" / "MarketDataFeed_pb2.py",
    ]
    pb_path = next((p for p in candidates if p.is_file()), None)
    if pb_path is None:
        return None
    spec = importlib.util.spec_from_file_location("_ro_MarketDataFeed_pb2", str(pb_path))
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class UpstoxV3FeedClient:
    """Asynchronous Upstox V3 protobuf WebSocket client with token-expiry alerts, unsub & queue protection."""

    def __init__(
        self,
        tick_queue: asyncio.Queue,
        env_path: Optional[Path] = None,
        on_alert: Optional[Callable[[str, str, str], None]] = None,
        priority_keys_fn: Optional[Callable[[], Set[str]]] = None,
    ) -> None:
        self.tick_queue = tick_queue
        self.env_path = env_path or cfg.ENV_FILE_PATH
        self._on_alert = on_alert
        self._priority_keys_fn = priority_keys_fn
        self._pb2 = _load_pb2_readonly()
        self._subscribed: Set[str] = set()
        self._previous: Dict[str, m.Quote] = {}
        self._stop_event = asyncio.Event()
        self._send_lock: Optional[asyncio.Lock] = None
        self._ws = None
        self.connected: bool = False
        self.state: str = "DISCONNECTED"
        self.token_expired: bool = False
        self.last_error: str = ""
        self.last_tick_ts: Optional[datetime] = None
        self.last_disconnect_ts: Optional[datetime] = None
        self.reconnect_count: int = 0
        self.dropped_ticks: int = 0
        self.out_of_order_frames: int = 0
        self._last_queue_alert_mono: float = 0.0
        self._last_token_alert_mono: float = 0.0

    def request_stop(self) -> None:
        self._stop_event.set()

    def _emit_alert(self, title: str, message: str, level: str = "WARNING") -> None:
        if self._on_alert is not None:
            try:
                self._on_alert(title, message, level)
            except Exception as exc:
                log.debug("Feed alert callback failed: %s", exc)

    def _authorize_ws_url(self) -> str:
        token = read_access_token_readonly(self.env_path)
        req = urllib.request.Request(
            WS_AUTH_URL,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise TokenExpiredError(f"Upstox WS auth rejected (HTTP {exc.code}): access token expired or invalid") from exc
            raise
        data_obj = payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else {}
        uri = data_obj.get("authorized_redirect_uri")
        if not uri:
            raise RuntimeError("Upstox V3 WS authorize response missing authorized_redirect_uri")
        return str(uri)

    def _get_send_lock(self) -> asyncio.Lock:
        if self._send_lock is None:
            self._send_lock = asyncio.Lock()
        return self._send_lock

    @staticmethod
    def _enable_tcp_keepalive(ws) -> None:
        """Enables OS-level TCP keepalive so routers/NAT/proxies do not silently drop idle WS sockets."""
        try:
            transport = getattr(ws, "transport", None)
            sock = transport.get_extra_info("socket") if transport is not None else None
            if sock is None:
                return
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            if hasattr(socket, "TCP_KEEPALIVE"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPALIVE, 30)
            elif hasattr(socket, "TCP_KEEPIDLE"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 30)
            if hasattr(socket, "TCP_KEEPINTVL"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 10)
            if hasattr(socket, "TCP_KEEPCNT"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)
        except Exception as exc:
            log.debug("TCP keepalive tuning skipped: %s", exc)

    async def _send_method_batches(self, ws, method: str, keys: List[str], mode: Optional[str], prefix: str) -> None:
        async with self._get_send_lock():
            for idx in range(0, len(keys), 50):
                batch = keys[idx : idx + 50]
                data: Dict[str, Any] = {"instrumentKeys": batch}
                if mode is not None:
                    data["mode"] = mode
                msg = {
                    "guid": f"{prefix}_{int(now_ist().timestamp())}_{idx}",
                    "method": method,
                    "data": data,
                }
                await ws.send(json.dumps(msg).encode("utf-8"))
                if idx + 50 < len(keys):
                    await asyncio.sleep(0.05)

    async def subscribe(self, instrument_keys: Iterable[str], mode: str = "full") -> None:
        new_keys = [k for k in instrument_keys if k and k not in self._subscribed]
        if not new_keys:
            return
        self._subscribed.update(new_keys)
        ws = self._ws
        if ws is not None and self.connected:
            try:
                await self._send_method_batches(ws, "sub", new_keys, mode, "exp_sub")
            except Exception as exc:
                log.debug("Deferred live subscribe for %d keys during WS transition (%s)", len(new_keys), exc)

    async def unsubscribe(self, instrument_keys: Iterable[str]) -> int:
        """Unsubscribes stale/expired instrument keys from Upstox V3 WS and clears local state."""
        drop_keys = [k for k in instrument_keys if k and k in self._subscribed]
        if not drop_keys:
            return 0
        for k in drop_keys:
            self._subscribed.discard(k)
            self._previous.pop(k, None)
        ws = self._ws
        if ws is not None and self.connected:
            try:
                await self._send_method_batches(ws, "unsub", drop_keys, None, "exp_unsub")
            except Exception as exc:
                log.debug("Unsubscribe frame failed during WS transition (%s)", exc)
        return len(drop_keys)

    def diagnostics(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        """Structured Upstox feed & token telemetry for System Ops dashboard."""
        qmax = int(getattr(self.tick_queue, "maxsize", 0) or 0)
        qsize = int(self.tick_queue.qsize())
        return {
            "connected": self.connected,
            "state": self.state,
            "token_expired": self.token_expired,
            "token_expiry_sec": seconds_until_token_expiry(now),
            "reconnect_count": self.reconnect_count,
            "out_of_order_frames": self.out_of_order_frames,
            "dropped_ticks": self.dropped_ticks,
            "queue_size": qsize,
            "queue_maxsize": qmax,
            "queue_pct": round((qsize / qmax) * 100.0, 1) if qmax > 0 else 0.0,
            "subscribed_count": len(self._subscribed),
            "subscribed_limit": 1500,
            "subscribed_keys": sorted(self._subscribed),
            "last_error": self.last_error,
            "last_tick_ts": self.last_tick_ts.isoformat() if self.last_tick_ts else None,
            "last_disconnect_ts": self.last_disconnect_ts.isoformat() if self.last_disconnect_ts else None,
        }

    def decode_protobuf_frame(self, raw_bytes: bytes) -> List[m.Quote]:
        """Decodes binary Upstox V3 FeedResponse into normalized Quote objects (drops out-of-order ticks)."""
        if self._pb2 is None:
            return []
        feed_resp = self._pb2.FeedResponse()
        try:
            feed_resp.ParseFromString(raw_bytes)
        except Exception as exc:
            log.warning("Failed to decode protobuf frame: %s", exc)
            return []
        frame_ts = datetime.fromtimestamp(feed_resp.currentTs / 1000, IST) if feed_resp.currentTs else now_ist()
        quotes: List[m.Quote] = []

        for ikey, feed in feed_resp.feeds.items():
            ltp = 0.0
            ltt_ms = 0
            ltq = 0
            cp = 0.0
            session_open = 0.0
            atp = 0.0
            vtt = 0
            oi = 0
            tbq = 0
            tsq = 0
            iv: Optional[float] = None
            delta: Optional[float] = None
            gamma: Optional[float] = None
            theta: Optional[float] = None
            vega: Optional[float] = None
            bids: List[m.DepthLevel] = []
            asks: List[m.DepthLevel] = []

            union = feed.WhichOneof("FeedUnion") if hasattr(feed, "WhichOneof") else None
            if union == "fullFeed" or (union is None and hasattr(feed, "fullFeed") and feed.HasField("fullFeed")):
                ff = feed.fullFeed
                ff_union = ff.WhichOneof("FullFeedUnion") if hasattr(ff, "WhichOneof") else None
                mff = ff.marketFF if (ff_union == "marketFF" or (ff_union is None and ff.HasField("marketFF"))) else None
                iff = ff.indexFF if (ff_union == "indexFF" or (ff_union is None and ff.HasField("indexFF"))) else None
                full = mff if mff is not None else iff
                if full is not None:
                    for candle in full.marketOHLC.ohlc:
                        if (
                            candle.interval == "1d"
                            and candle.open > 0
                            and candle.ts > 0
                            and datetime.fromtimestamp(candle.ts / 1000, IST).date() == frame_ts.date()
                        ):
                            session_open = float(candle.open)
                            break
                if mff is not None:
                    ltp = float(mff.ltpc.ltp)
                    ltt_ms = int(mff.ltpc.ltt)
                    ltq = int(getattr(mff.ltpc, "ltq", 0) or 0)
                    cp = float(getattr(mff.ltpc, "cp", 0.0) or 0.0)
                    atp = float(getattr(mff, "atp", 0.0) or 0.0)
                    vtt = int(mff.vtt)
                    oi = int(mff.oi)
                    tbq = int(getattr(mff, "tbq", 0) or 0)
                    tsq = int(getattr(mff, "tsq", 0) or 0)
                    raw_iv = float(getattr(mff, "iv", 0.0) or 0.0)
                    if raw_iv > 0:
                        iv = raw_iv
                    if mff.HasField("optionGreeks"):
                        delta = float(mff.optionGreeks.delta)
                        gamma = float(getattr(mff.optionGreeks, "gamma", 0.0) or 0.0)
                        theta = float(getattr(mff.optionGreeks, "theta", 0.0) or 0.0)
                        vega = float(getattr(mff.optionGreeks, "vega", 0.0) or 0.0)
                    if mff.HasField("marketLevel"):
                        for q in mff.marketLevel.bidAskQuote[:5]:
                            if q.bidP > 0 and q.bidQ > 0:
                                bids.append(m.DepthLevel(float(q.bidP), int(q.bidQ)))
                            if q.askP > 0 and q.askQ > 0:
                                asks.append(m.DepthLevel(float(q.askP), int(q.askQ)))
                elif iff is not None:
                    ltp = float(iff.ltpc.ltp)
                    ltt_ms = int(iff.ltpc.ltt)
                    cp = float(getattr(iff.ltpc, "cp", 0.0) or 0.0)
            elif union == "firstLevelWithGreeks":
                flg = feed.firstLevelWithGreeks
                ltp = float(flg.ltpc.ltp)
                ltt_ms = int(flg.ltpc.ltt)
                ltq = int(getattr(flg.ltpc, "ltq", 0) or 0)
                cp = float(getattr(flg.ltpc, "cp", 0.0) or 0.0)
                vtt = int(flg.vtt)
                oi = int(flg.oi)
                raw_iv = float(getattr(flg, "iv", 0.0) or 0.0)
                if raw_iv > 0:
                    iv = raw_iv
                if flg.HasField("optionGreeks"):
                    delta = float(flg.optionGreeks.delta)
                    gamma = float(getattr(flg.optionGreeks, "gamma", 0.0) or 0.0)
                    theta = float(getattr(flg.optionGreeks, "theta", 0.0) or 0.0)
                    vega = float(getattr(flg.optionGreeks, "vega", 0.0) or 0.0)
                if flg.HasField("firstDepth"):
                    fd = flg.firstDepth
                    if fd.bidP > 0 and fd.bidQ > 0:
                        bids.append(m.DepthLevel(float(fd.bidP), int(fd.bidQ)))
                    if fd.askP > 0 and fd.askQ > 0:
                        asks.append(m.DepthLevel(float(fd.askP), int(fd.askQ)))
            elif union == "ltpc" or (union is None and feed.HasField("ltpc")):
                ltp = float(feed.ltpc.ltp)
                ltt_ms = int(feed.ltpc.ltt)
                ltq = int(getattr(feed.ltpc, "ltq", 0) or 0)
                cp = float(getattr(feed.ltpc, "cp", 0.0) or 0.0)

            if ltp <= 0:
                continue
            prev = self._previous.get(ikey)
            if prev is not None and frame_ts < prev.ts:
                self.out_of_order_frames += 1
                continue
            if prev is not None and 0 < ltt_ms < prev.ltt_ms:
                ltp, ltt_ms, ltq, vtt = prev.ltp, prev.ltt_ms, 0, prev.vtt

            best_bid = bids[0].price if bids else 0.0
            best_ask = asks[0].price if asks else 0.0
            quote = m.Quote(
                instrument_key=ikey,
                ts=frame_ts,
                ltp=ltp,
                bid=best_bid,
                ask=best_ask,
                bid_depth=tuple(bids),
                ask_depth=tuple(asks),
                vtt=vtt,
                oi=oi,
                delta=delta,
                ltt_ms=ltt_ms,
                ltq=ltq,
                cp=cp,
                atp=atp,
                iv=iv,
                tbq=tbq,
                tsq=tsq,
                gamma=gamma,
                theta=theta,
                vega=vega,
                is_snapshot=feed_resp.type == self._pb2.initial_feed,
                session_open=session_open,
            )
            if quote != prev:
                self._previous[ikey] = quote
                quotes.append(quote)
        return quotes

    def _enqueue_quote(self, quote: m.Quote) -> None:
        """Enqueues a decoded quote with pressure alerting and open-position priority shedding."""
        qmax = int(getattr(self.tick_queue, "maxsize", 0) or 0)
        now_m = time.monotonic()
        if qmax > 0 and self.tick_queue.qsize() >= int(qmax * float(cfg.FEED_QUEUE_WARN_FRAC)):
            if (now_m - self._last_queue_alert_mono) >= 60.0:
                self._last_queue_alert_mono = now_m
                msg = f"Tick queue pressure high ({self.tick_queue.qsize()}/{qmax}, dropped={self.dropped_ticks})."
                log.warning(msg)
                self._emit_alert("Feed Queue Pressure", msg, "WARNING")

        if not self.tick_queue.full():
            self.tick_queue.put_nowait(quote)
            return

        # Queue is full: if this tick belongs to an active open position, shed one stale item to preserve it
        priority_keys = self._priority_keys_fn() if self._priority_keys_fn is not None else set()
        if quote.instrument_key in priority_keys:
            try:
                self.tick_queue.get_nowait()
                self.tick_queue.put_nowait(quote)
            except Exception:
                pass
        self.dropped_ticks += 1
        if (now_m - self._last_queue_alert_mono) >= 60.0:
            self._last_queue_alert_mono = now_m
            msg = f"Tick queue full ({qmax}): dropped_ticks={self.dropped_ticks}."
            log.warning(msg)
            self._emit_alert("Feed Ticks Dropped", msg, "CRITICAL")

    async def run_forever(self, is_market_open_fn) -> None:
        """Connects and streams during active market hours; hibernates cleanly off-hours."""
        import websockets  # Lazy import so offline unit tests need no websocket runtime

        backoff = 1.0
        hard_silent_sec = max(45.0, float(cfg.WATCHDOG_REST_SILENT_SEC) * 3.0)
        while not self._stop_event.is_set():
            if not is_market_open_fn():
                self.connected = False
                self.state = "MARKET_CLOSED"
                self.last_error = ""
                await asyncio.sleep(15.0)
                continue
            connected_since = 0.0
            token_backoff = False
            try:
                self.state = "RECONNECTING" if self.reconnect_count > 0 else "CONNECTING"
                uri = await asyncio.to_thread(self._authorize_ws_url)
                self.token_expired = False
                async with websockets.connect(
                    uri,
                    family=socket.AF_INET,
                    ping_interval=25,
                    ping_timeout=20,
                    open_timeout=15,
                    close_timeout=5,
                    max_size=2**22,
                    max_queue=2048,
                ) as ws:
                    self._enable_tcp_keepalive(ws)
                    self._ws = ws
                    self.connected = True
                    self.state = "CONNECTED"
                    self.last_error = ""
                    connected_since = time.monotonic()
                    if self._subscribed:
                        await self._send_method_batches(ws, "sub", sorted(self._subscribed), "full", "exp_resub")
                    log.info("Upstox V3 WS connected (%d keys)", len(self._subscribed))
                    last_frame_mono = time.monotonic()

                    while not self._stop_event.is_set():
                        if not is_market_open_fn():
                            break
                        if backoff > 1.0 and (time.monotonic() - connected_since) >= 10.0:
                            backoff = 1.0
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=cfg.WATCHDOG_REST_SILENT_SEC)
                        except asyncio.TimeoutError:
                            silent_for = time.monotonic() - last_frame_mono
                            if silent_for >= hard_silent_sec:
                                raise asyncio.TimeoutError(f"No WS frames for {silent_for:.0f}s")
                            pong_waiter = await ws.ping()
                            await asyncio.wait_for(pong_waiter, timeout=8.0)
                            continue

                        last_frame_mono = time.monotonic()
                        if isinstance(raw, bytes):
                            for quote in self.decode_protobuf_frame(raw):
                                if (not quote.is_snapshot) and (self.last_tick_ts is None or quote.ts > self.last_tick_ts):
                                    self.last_tick_ts = quote.ts
                                self._enqueue_quote(quote)
            except TokenExpiredError as exc:
                token_backoff = True
                self.token_expired = True
                self.state = "TOKEN_EXPIRED"
                self.last_error = str(exc)
                log.error("%s — waiting 120s for refreshed token in .env", exc)
                now_m = time.monotonic()
                if (now_m - self._last_token_alert_mono) >= 600.0:
                    self._last_token_alert_mono = now_m
                    self._emit_alert(
                        "Upstox Access Token Expired",
                        f"{exc}. Refresh UPSTOX_ACCESS_TOKEN in Core Files/.env.",
                        "CRITICAL",
                    )
            except asyncio.TimeoutError as exc:
                self.last_error = str(exc) or "silent/ping timeout"
                log.warning("V3 WS health probe failed (%s); reconnecting in %.1fs", self.last_error, backoff)
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                log.warning("V3 WS disconnected (%s); retrying in %.1fs", exc, backoff)
            finally:
                if self.connected:
                    self.last_disconnect_ts = now_ist()
                    self.reconnect_count += 1
                self.connected = False
                self._ws = None
                if not self._stop_event.is_set() and is_market_open_fn() and not token_backoff:
                    self.state = "RECONNECTING"
            if self._stop_event.is_set() or not is_market_open_fn():
                continue
            if token_backoff:
                await asyncio.sleep(120.0)
                continue
            if connected_since > 0.0 and (time.monotonic() - connected_since) >= 10.0:
                backoff = 1.0
            jitter = backoff * random.uniform(0.85, 1.15)
            await asyncio.sleep(jitter)
            backoff = min(15.0, backoff * 2.0)
