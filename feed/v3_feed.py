"""Upstox V3 WebSocket client with 401/403 token-expiry detection, unsub, queue
protection & health telemetry (v4.7).
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import secrets
import socket
import time
import urllib.error
from collections.abc import Callable, Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

_ProtobufDecodeError: type[Exception]
try:
    from google.protobuf.message import DecodeError as _ProtobufDecodeError
except ImportError:  # pragma: no cover

    class _FallbackProtobufDecodeError(Exception):
        pass

    _ProtobufDecodeError = _FallbackProtobufDecodeError

_WebSocketError: type[Exception]
try:
    from websockets.exceptions import WebSocketException as _WebSocketError
except ImportError:  # pragma: no cover

    class _FallbackWebSocketError(Exception):
        pass

    _WebSocketError = _FallbackWebSocketError

from core import config as cfg
from core import models as m
from core.clock import IST, now_ist, seconds_until_token_expiry
from core.io_utils import https_request, https_urlopen

log = logging.getLogger("expansion.v3_feed")

WS_AUTH_URL = "https://api.upstox.com/v3/feed/market-data-feed/authorize"


class TokenExpiredError(RuntimeError):
    """Raised when Upstox rejects the access token with HTTP 401/403 (daily 03:30 IST
    expiry).
    """


def read_access_token_with_type(env_path: Path | None = None) -> tuple[str, str]:
    """Strictly read-only token reader from .env returning (token, token_type).
    Prefers 1-year UPSTOX_ANALYTICS_TOKEN (ANALYTICS), falls back to UPSTOX_ACCESS_TOKEN (ACCESS).
    """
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
    if vals.get("UPSTOX_ANALYTICS_TOKEN"):
        return vals["UPSTOX_ANALYTICS_TOKEN"], "ANALYTICS"
    if vals.get("UPSTOX_ACCESS_TOKEN"):
        return vals["UPSTOX_ACCESS_TOKEN"], "ACCESS"
    raise RuntimeError(
        "UPSTOX_ANALYTICS_TOKEN / UPSTOX_ACCESS_TOKEN not found in read-only .env"
    )


def read_access_token_readonly(env_path: Path | None = None) -> str:
    """Strictly read-only token reader from .env. Prefers 1-year UPSTOX_ANALYTICS_TOKEN,
    falls back to UPSTOX_ACCESS_TOKEN.
    """
    token, _ = read_access_token_with_type(env_path)
    return token


_DEFAULT_READ_ACCESS_TOKEN_READONLY = read_access_token_readonly


def _load_pb2_readonly():
    """Loads local Upstox MarketDataFeed_pb2.py strictly from feed/."""
    candidates = [
        Path(__file__).resolve().parent / "MarketDataFeed_pb2.py",
    ]
    pb_path = next((p for p in candidates if p.is_file()), None)
    if pb_path is None:
        return None
    spec = importlib.util.spec_from_file_location(
        "_ro_MarketDataFeed_pb2", str(pb_path)
    )
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class UpstoxV3FeedClient:
    """Asynchronous Upstox V3 protobuf WebSocket client with token-expiry alerts, unsub
    &
    queue protection.
    """

    def __init__(
        self,
        tick_queue: asyncio.Queue,
        env_path: Path | None = None,
        on_alert: Callable[[str, str, str], None] | None = None,
        priority_keys_fn: Callable[[], set[str]] | None = None,
        on_market_info: Callable[[dict[str, str], datetime], None] | None = None,
        on_keys_dropped: Callable[[list[str]], None] | None = None,
    ) -> None:
        self.tick_queue = tick_queue
        self.env_path = env_path or cfg.ENV_FILE_PATH
        self._on_alert = on_alert
        self._priority_keys_fn = priority_keys_fn
        self._on_market_info = on_market_info
        self._on_keys_dropped = on_keys_dropped
        self._pb2 = _load_pb2_readonly()
        self._subscribed: set[str] = set()
        self._needs_snapshot_keys: set[str] = set()
        self._max_subscriptions: int = int(cfg.MAX_WS_SUBSCRIPTIONS)
        self._previous: dict[str, m.Quote] = {}
        self._stop_event = asyncio.Event()
        self._send_lock: asyncio.Lock | None = None
        self._ws = None
        self.connected: bool = False
        self.state: str = "DISCONNECTED"
        self.token_expired: bool = False
        self.token_type: str = ""
        self.is_plus_plan: bool | None = None
        self.last_error: str = ""
        self.last_tick_ts: datetime | None = None
        self.last_disconnect_ts: datetime | None = None
        self.reconnect_count: int = 0
        self.dropped_ticks: int = 0
        self.out_of_order_frames: int = 0
        self.deduped_quotes: int = 0
        self.segment_status: dict[str, str] = {}
        self.cas_market_status: dict[str, dict[str, Any]] = {}
        self.pre_open_session_status: dict[str, dict[str, Any]] = {}
        self.expiring_index_status: dict[str, dict[str, Any]] = {}
        self.last_market_info_ts: datetime | None = None
        self._last_queue_alert_mono: float = 0.0
        self._last_token_alert_mono: float = 0.0

    def request_stop(self) -> None:
        self._stop_event.set()

    def _emit_alert(self, title: str, message: str, level: str = "WARNING") -> None:
        if self._on_alert is not None:
            try:
                self._on_alert(title, message, level)
            except (RuntimeError, ValueError, TypeError, OSError, KeyError) as exc:
                log.debug("Feed alert callback failed: %s", exc)

    def _authorize_ws_url(self) -> str:
        if read_access_token_readonly is _DEFAULT_READ_ACCESS_TOKEN_READONLY:
            token, self.token_type = read_access_token_with_type(self.env_path)
        else:
            token = read_access_token_readonly(self.env_path)
            self.token_type = ""
        try:
            parts = token.split(".")
            if len(parts) == 3:
                import base64

                pad = "=" * (-len(parts[1]) % 4)
                claims = json.loads(base64.urlsafe_b64decode(parts[1] + pad))
                if "isPlusPlan" in claims:
                    self.is_plus_plan = bool(claims["isPlusPlan"])
        except (ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
            log.debug("Could not decode JWT plan claim: %s", exc)
        req = https_request(
            WS_AUTH_URL,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "User-Agent": cfg.HTTP_USER_AGENT,
            },
        )
        try:
            with https_urlopen(req, timeout=15) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                if exc.code in (401, 403):
                    raise TokenExpiredError(
                        f"Upstox WS auth rejected (HTTP {exc.code}): access token expired "
                        "or invalid"
                    ) from exc
                raise
            finally:
                exc.close()
        raw_data = payload.get("data") if isinstance(payload, dict) else None
        data_obj: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
        uri = data_obj.get("authorized_redirect_uri")
        if not uri:
            raise RuntimeError(
                "Upstox V3 WS authorize response missing authorized_redirect_uri"
            )
        return str(uri)

    def _get_send_lock(self) -> asyncio.Lock:
        if self._send_lock is None:
            self._send_lock = asyncio.Lock()
        return self._send_lock

    @staticmethod
    def _enable_tcp_keepalive(ws) -> None:
        """Enables OS-level TCP keepalive so routers/NAT/proxies do not silently drop
        idle
        WS sockets.
        """
        try:
            transport = getattr(ws, "transport", None)
            sock = transport.get_extra_info("socket") if transport is not None else None
            if sock is None:
                return
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            keepalive_opt = getattr(socket, "TCP_KEEPALIVE", None)
            keepidle_opt = getattr(socket, "TCP_KEEPIDLE", None)
            if keepalive_opt is not None:
                sock.setsockopt(socket.IPPROTO_TCP, keepalive_opt, 30)
            elif keepidle_opt is not None:
                sock.setsockopt(socket.IPPROTO_TCP, keepidle_opt, 30)
            if hasattr(socket, "TCP_KEEPINTVL"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 10)
            if hasattr(socket, "TCP_KEEPCNT"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)
        except (OSError, AttributeError, ValueError) as exc:
            log.debug("TCP keepalive tuning skipped: %s", exc)

    async def _send_method_batches(
        self, ws, method: str, keys: list[str], mode: str | None, prefix: str
    ) -> None:
        async with self._get_send_lock():
            for idx in range(0, len(keys), 50):
                batch = keys[idx : idx + 50]
                data: dict[str, Any] = {"instrumentKeys": batch}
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

    async def subscribe(
        self, instrument_keys: Iterable[str], mode: str = "full"
    ) -> None:
        new_keys = list(
            dict.fromkeys(k for k in instrument_keys if k and k not in self._subscribed)
        )
        if not new_keys:
            return
        overflow = len(self._subscribed) + len(new_keys) - self._max_subscriptions
        dropped_keys: list[str] = []
        if overflow > 0:
            priority_keys = (
                self._priority_keys_fn() if self._priority_keys_fn is not None else set()
            )
            sheddable = sorted(k for k in self._subscribed if k not in priority_keys)
            if sheddable:
                to_shed = sheddable[:overflow]
                await self.unsubscribe(to_shed)
                dropped_keys.extend(to_shed)
                log.warning(
                    "WS subscription cap (%d): shed %d non-priority keys",
                    self._max_subscriptions,
                    len(to_shed),
                )
            room = max(0, self._max_subscriptions - len(self._subscribed))
            if len(new_keys) > room:
                prio_new = [k for k in new_keys if k in priority_keys]
                other_new = [k for k in new_keys if k not in priority_keys]
                ordered_new = prio_new + other_new
                skipped_new = ordered_new[room:]
                dropped_keys.extend(skipped_new)
                log.warning(
                    "WS subscription cap (%d): truncating %d -> %d new keys (priority_kept=%d)",
                    self._max_subscriptions,
                    len(new_keys),
                    room,
                    min(len(prio_new), room),
                )
                new_keys = ordered_new[:room]
        if dropped_keys and self._on_keys_dropped is not None:
            try:
                self._on_keys_dropped(dropped_keys)
            except (RuntimeError, ValueError, TypeError, OSError, KeyError) as exc:
                log.debug("on_keys_dropped callback failed: %s", exc)
        if not new_keys:
            return
        self._subscribed.update(new_keys)
        ws = self._ws
        if ws is not None and self.connected:
            try:
                await self._send_method_batches(ws, "sub", new_keys, mode, "exp_sub")
            except (_WebSocketError, OSError, RuntimeError, TimeoutError) as exc:
                log.debug(
                    "Deferred live subscribe for %d keys during WS transition (%s)",
                    len(new_keys),
                    exc,
                )

    async def unsubscribe(self, instrument_keys: Iterable[str]) -> int:
        """Unsubscribes stale/expired instrument keys from Upstox V3 WS and clears local
        state.
        """
        drop_keys = [k for k in instrument_keys if k and k in self._subscribed]
        if not drop_keys:
            return 0
        for k in drop_keys:
            self._subscribed.discard(k)
            self._needs_snapshot_keys.discard(k)
            self._previous.pop(k, None)
        ws = self._ws
        if ws is not None and self.connected:
            try:
                await self._send_method_batches(
                    ws, "unsub", drop_keys, None, "exp_unsub"
                )
            except (_WebSocketError, OSError, RuntimeError, TimeoutError) as exc:
                log.debug("Unsubscribe frame failed during WS transition (%s)", exc)
        return len(drop_keys)

    def diagnostics(
        self, now: datetime | None = None, *, include_keys: bool = False
    ) -> dict[str, Any]:
        """Structured Upstox feed & token telemetry for System Ops dashboard."""
        qmax = int(getattr(self.tick_queue, "maxsize", 0) or 0)
        qsize = int(self.tick_queue.qsize())
        out: dict[str, Any] = {
            "connected": self.connected,
            "state": self.state,
            "token_expired": self.token_expired,
            "token_type": self.token_type,
            "is_plus_plan": self.is_plus_plan,
            "token_expiry_sec": seconds_until_token_expiry(now),
            "reconnect_count": self.reconnect_count,
            "out_of_order_frames": self.out_of_order_frames,
            "deduped_quotes": self.deduped_quotes,
            "dropped_ticks": self.dropped_ticks,
            "queue_size": qsize,
            "queue_maxsize": qmax,
            "queue_pct": round((qsize / qmax) * 100.0, 1) if qmax > 0 else 0.0,
            "subscribed_count": len(self._subscribed),
            "subscribed_limit": self._max_subscriptions,
            "last_error": self.last_error,
            "last_tick_ts": self.last_tick_ts.isoformat()
            if self.last_tick_ts
            else None,
            "last_disconnect_ts": self.last_disconnect_ts.isoformat()
            if self.last_disconnect_ts
            else None,
            "segment_status": dict(self.segment_status),
            "cas_market_status": dict(self.cas_market_status),
            "pre_open_session_status": dict(self.pre_open_session_status),
            "expiring_index_status": dict(self.expiring_index_status),
        }
        if include_keys:
            out["subscribed_keys"] = sorted(self._subscribed)
        return out

    def _update_market_info(self, feed_resp: Any, frame_ts: datetime) -> None:
        if not feed_resp.HasField("marketInfo"):
            return
        mi = feed_resp.marketInfo
        changed = False
        raw_seg = getattr(mi, "segmentStatus", None)
        if raw_seg:
            parsed: dict[str, str] = {}
            enum_cls = getattr(self._pb2, "MarketStatus", None)
            for seg, status_val in raw_seg.items():
                if enum_cls is not None:
                    try:
                        status_name = enum_cls.Name(int(status_val))
                    except (ValueError, TypeError, AttributeError):
                        status_name = str(status_val)
                else:
                    status_name = str(status_val)
                parsed[str(seg)] = status_name
            if parsed:
                self.segment_status.update(parsed)
                changed = True
        for field_name, attr_name in (
            ("casMarketStatus", "cas_market_status"),
            ("preOpenSessionStatus", "pre_open_session_status"),
            ("expiringIndexStatus", "expiring_index_status"),
        ):
            raw_map = getattr(mi, field_name, None)
            if raw_map:
                target = getattr(self, attr_name, None)
                if not isinstance(target, dict):
                    target = {}
                    setattr(self, attr_name, target)
                for seg, info in raw_map.items():
                    target[str(seg)] = {
                        "status": str(getattr(info, "status", "") or ""),
                        "updated_time": int(getattr(info, "updatedTime", 0) or 0),
                    }
                    changed = True
        if changed:
            self.last_market_info_ts = frame_ts
            if self._on_market_info is not None:
                try:
                    self._on_market_info(dict(self.segment_status), frame_ts)
                except (RuntimeError, ValueError, TypeError, OSError, KeyError) as exc:
                    log.debug("marketInfo callback failed: %s", exc)

    def decode_protobuf_frame(self, raw_bytes: bytes) -> list[m.Quote]:
        """Decodes binary Upstox V3 FeedResponse into normalized Quote objects (drops
        out-of-order ticks) and captures WS marketInfo.segmentStatus updates.
        """
        if self._pb2 is None:
            return []
        feed_resp = self._pb2.FeedResponse()
        try:
            feed_resp.ParseFromString(raw_bytes)
        except (_ProtobufDecodeError, ValueError, TypeError, RuntimeError) as exc:
            log.warning("Failed to decode protobuf frame: %s", exc)
            return []
        if feed_resp.currentTs:
            try:
                frame_ts = datetime.fromtimestamp(feed_resp.currentTs / 1000, IST)
            except (OverflowError, OSError, ValueError):
                frame_ts = now_ist()
        else:
            frame_ts = now_ist()
        self._update_market_info(feed_resp, frame_ts)
        quotes: list[m.Quote] = []

        is_snapshot = feed_resp.type == self._pb2.initial_feed
        if (
            (not is_snapshot)
            and feed_resp.feeds
            and (self.last_tick_ts is None or frame_ts > self.last_tick_ts)
        ):
            self.last_tick_ts = frame_ts
        for ikey, feed in feed_resp.feeds.items():
            quote = self._decode_single_feed(ikey, feed, frame_ts, is_snapshot)
            if quote is not None:
                quotes.append(quote)
        return quotes

    @staticmethod
    def _extract_session_ohl(full_obj: Any, frame_ts: datetime) -> tuple[float, float, float]:
        if full_obj is None:
            return 0.0, 0.0, 0.0
        for candle in full_obj.marketOHLC.ohlc:
            if candle.interval == "1d" and candle.open > 0 and candle.ts > 0:
                try:
                    candle_date = datetime.fromtimestamp(candle.ts / 1000, IST).date()
                except (OverflowError, OSError, ValueError):
                    continue
                if candle_date == frame_ts.date():
                    return (
                        float(candle.open),
                        float(getattr(candle, "high", 0.0) or 0.0),
                        float(getattr(candle, "low", 0.0) or 0.0),
                    )
        return 0.0, 0.0, 0.0

    @staticmethod
    def _extract_greeks(
        holder: Any,
    ) -> tuple[
        float | None,
        float | None,
        float | None,
        float | None,
        float | None,
    ]:
        if not holder.HasField("optionGreeks"):
            return None, None, None, None, None
        g = holder.optionGreeks
        raw_delta = float(g.delta)
        raw_rho = float(getattr(g, "rho", 0.0) or 0.0)
        return (
            raw_delta if raw_delta != 0.0 else None,
            float(getattr(g, "gamma", 0.0) or 0.0),
            float(getattr(g, "theta", 0.0) or 0.0),
            float(getattr(g, "vega", 0.0) or 0.0),
            raw_rho if raw_rho != 0.0 else None,
        )

    @staticmethod
    def _extract_optional_double_wrapper(obj: Any, attr: str) -> float | None:
        if obj is None or not hasattr(obj, "HasField"):
            return None
        try:
            if obj.HasField(attr):
                return float(getattr(obj, attr).value)
        except (AttributeError, TypeError, ValueError):
            return None
        return None

    def _extract_full_feed_fields(self, ff: Any, frame_ts: datetime) -> dict[str, Any]:
        ff_union = ff.WhichOneof("FullFeedUnion") if hasattr(ff, "WhichOneof") else None
        mff = (
            ff.marketFF
            if (
                ff_union == "marketFF" or (ff_union is None and ff.HasField("marketFF"))
            )
            else None
        )
        iff = (
            ff.indexFF
            if (ff_union == "indexFF" or (ff_union is None and ff.HasField("indexFF")))
            else None
        )
        session_open, session_high, session_low = self._extract_session_ohl(
            mff if mff is not None else iff, frame_ts
        )
        if mff is not None:
            raw_iv = float(getattr(mff, "iv", 0.0) or 0.0)
            delta, gamma, theta, vega, rho = self._extract_greeks(mff)
            bids, asks = self._extract_market_depth(mff)
            raw_iep = float(getattr(mff, "iep", 0.0) or 0.0)
            ltpc_iep = self._extract_optional_double_wrapper(mff.ltpc, "iep")
            return {
                "ltp": float(mff.ltpc.ltp),
                "ltt_ms": int(mff.ltpc.ltt),
                "ltq": int(getattr(mff.ltpc, "ltq", 0) or 0),
                "cp": float(getattr(mff.ltpc, "cp", 0.0) or 0.0),
                "atp": float(getattr(mff, "atp", 0.0) or 0.0),
                "vtt": int(mff.vtt),
                "oi": int(mff.oi),
                "tbq": int(getattr(mff, "tbq", 0) or 0),
                "tsq": int(getattr(mff, "tsq", 0) or 0),
                "iv": raw_iv if raw_iv > 0 else None,
                "delta": delta,
                "gamma": gamma,
                "theta": theta,
                "vega": vega,
                "rho": rho,
                "bids": bids,
                "asks": asks,
                "session_open": session_open,
                "session_high": session_high,
                "session_low": session_low,
                "iep": raw_iep if raw_iep > 0 else ltpc_iep,
                "cts_vwap": self._extract_optional_double_wrapper(mff.ltpc, "ctsVwap"),
                "ieq": int(getattr(mff, "ieq", 0) or 0),
                "iiq_total": int(getattr(mff, "iiqTotal", 0) or 0),
                "cas_eligible": bool(getattr(mff, "casEligible", False)),
            }
        if iff is not None:
            return {
                "ltp": float(iff.ltpc.ltp),
                "ltt_ms": int(iff.ltpc.ltt),
                "cp": float(getattr(iff.ltpc, "cp", 0.0) or 0.0),
                "session_open": session_open,
                "session_high": session_high,
                "session_low": session_low,
                "iep": self._extract_optional_double_wrapper(iff.ltpc, "iep"),
                "cts_vwap": self._extract_optional_double_wrapper(iff.ltpc, "ctsVwap"),
            }
        return {
            "session_open": session_open,
            "session_high": session_high,
            "session_low": session_low,
        }

    @staticmethod
    def _extract_market_depth(
        mff: Any,
    ) -> tuple[list[m.DepthLevel], list[m.DepthLevel]]:
        bids: list[m.DepthLevel] = []
        asks: list[m.DepthLevel] = []
        if mff.HasField("marketLevel"):
            for q in mff.marketLevel.bidAskQuote[:5]:
                if q.bidP > 0 and q.bidQ > 0:
                    bids.append(m.DepthLevel(float(q.bidP), int(q.bidQ)))
                if q.askP > 0 and q.askQ > 0:
                    asks.append(m.DepthLevel(float(q.askP), int(q.askQ)))
        return bids, asks

    def _extract_first_level_fields(self, flg: Any) -> dict[str, Any]:
        raw_iv = float(getattr(flg, "iv", 0.0) or 0.0)
        delta, gamma, theta, vega, rho = self._extract_greeks(flg)
        bids: list[m.DepthLevel] = []
        asks: list[m.DepthLevel] = []
        if flg.HasField("firstDepth"):
            fd = flg.firstDepth
            if fd.bidP > 0 and fd.bidQ > 0:
                bids.append(m.DepthLevel(float(fd.bidP), int(fd.bidQ)))
            if fd.askP > 0 and fd.askQ > 0:
                asks.append(m.DepthLevel(float(fd.askP), int(fd.askQ)))
        return {
            "ltp": float(flg.ltpc.ltp),
            "ltt_ms": int(flg.ltpc.ltt),
            "ltq": int(getattr(flg.ltpc, "ltq", 0) or 0),
            "cp": float(getattr(flg.ltpc, "cp", 0.0) or 0.0),
            "vtt": int(flg.vtt),
            "oi": int(flg.oi),
            "iv": raw_iv if raw_iv > 0 else None,
            "delta": delta,
            "gamma": gamma,
            "theta": theta,
            "vega": vega,
            "rho": rho,
            "bids": bids,
            "asks": asks,
            "iep": self._extract_optional_double_wrapper(flg.ltpc, "iep"),
            "cts_vwap": self._extract_optional_double_wrapper(flg.ltpc, "ctsVwap"),
        }

    def _decode_single_feed(
        self, ikey: str, feed: Any, frame_ts: datetime, is_snapshot: bool
    ) -> m.Quote | None:
        union = feed.WhichOneof("FeedUnion") if hasattr(feed, "WhichOneof") else None
        fields: dict[str, Any]
        if union == "fullFeed" or (
            union is None and hasattr(feed, "fullFeed") and feed.HasField("fullFeed")
        ):
            fields = self._extract_full_feed_fields(feed.fullFeed, frame_ts)
        elif union == "firstLevelWithGreeks":
            fields = self._extract_first_level_fields(feed.firstLevelWithGreeks)
        elif union == "ltpc" or (union is None and feed.HasField("ltpc")):
            fields = {
                "ltp": float(feed.ltpc.ltp),
                "ltt_ms": int(feed.ltpc.ltt),
                "ltq": int(getattr(feed.ltpc, "ltq", 0) or 0),
                "cp": float(getattr(feed.ltpc, "cp", 0.0) or 0.0),
                "iep": self._extract_optional_double_wrapper(feed.ltpc, "iep"),
                "cts_vwap": self._extract_optional_double_wrapper(feed.ltpc, "ctsVwap"),
            }
        else:
            fields = {}

        ltp = float(fields.get("ltp", 0.0))
        if ltp <= 0:
            return None
        if ikey in self._needs_snapshot_keys:
            self._needs_snapshot_keys.discard(ikey)
            is_snapshot = True
        ltt_ms = int(fields.get("ltt_ms", 0))
        ltq = int(fields.get("ltq", 0))
        vtt = int(fields.get("vtt", 0))
        cp = float(fields.get("cp", 0.0))
        atp = float(fields.get("atp", 0.0))
        prev = self._previous.get(ikey)
        if prev is not None and frame_ts < prev.ts:
            self.out_of_order_frames += 1
            return None
        if prev is not None and 0 < ltt_ms < prev.ltt_ms:
            ltp, ltt_ms, ltq, vtt = prev.ltp, prev.ltt_ms, 0, prev.vtt
            if prev.atp > 0:
                atp = prev.atp
            if prev.cp > 0:
                cp = prev.cp

        bids: list[m.DepthLevel] = fields.get("bids", [])
        asks: list[m.DepthLevel] = fields.get("asks", [])
        quote = m.Quote(
            instrument_key=ikey,
            ts=frame_ts,
            ltp=ltp,
            bid=bids[0].price if bids else 0.0,
            ask=asks[0].price if asks else 0.0,
            bid_depth=tuple(bids),
            ask_depth=tuple(asks),
            vtt=vtt,
            oi=int(fields.get("oi", 0)),
            delta=fields.get("delta"),
            ltt_ms=ltt_ms,
            ltq=ltq,
            cp=cp,
            atp=atp,
            iv=fields.get("iv"),
            tbq=int(fields.get("tbq", 0)),
            tsq=int(fields.get("tsq", 0)),
            gamma=fields.get("gamma"),
            theta=fields.get("theta"),
            vega=fields.get("vega"),
            rho=fields.get("rho"),
            is_snapshot=is_snapshot,
            session_open=float(fields.get("session_open", 0.0)),
            session_high=float(fields.get("session_high", 0.0)),
            session_low=float(fields.get("session_low", 0.0)),
            iep=fields.get("iep"),
            cts_vwap=fields.get("cts_vwap"),
            ieq=int(fields.get("ieq", 0) or 0),
            iiq_total=int(fields.get("iiq_total", 0) or 0),
            cas_eligible=bool(fields.get("cas_eligible", False)),
        )
        if (
            prev is None
            or (prev.is_snapshot and not quote.is_snapshot)
            or (not quote.is_snapshot and (quote.ts - prev.ts).total_seconds() >= 8.0)
            or not quote.same_market_state(prev)
        ):
            self._previous[ikey] = quote
            return quote
        self.deduped_quotes += 1
        return None

    def _enqueue_quote(self, quote: m.Quote) -> None:
        """Enqueues a decoded quote with pressure alerting and open-position priority
        shedding.
        """
        qmax = int(getattr(self.tick_queue, "maxsize", 0) or 0)
        now_m = time.monotonic()
        if (
            qmax > 0
            and self.tick_queue.qsize() >= int(qmax * float(cfg.FEED_QUEUE_WARN_FRAC))
            and (now_m - self._last_queue_alert_mono) >= 60.0
        ):
            self._last_queue_alert_mono = now_m
            msg = (
                f"Tick queue pressure high ({self.tick_queue.qsize()}/{qmax}, "
                f"dropped={self.dropped_ticks})."
            )
            log.warning(msg)
            self._emit_alert("Feed Queue Pressure", msg, "WARNING")

        if not self.tick_queue.full():
            self.tick_queue.put_nowait(quote)
            return

        # Queue is full: if this tick belongs to an active open position, shed one stale
        # item to preserve it
        priority_keys = (
            self._priority_keys_fn() if self._priority_keys_fn is not None else set()
        )
        if quote.instrument_key in priority_keys:
            try:
                self.tick_queue.get_nowait()
                self.tick_queue.put_nowait(quote)
            except (asyncio.QueueEmpty, asyncio.QueueFull) as exc:
                log.debug("Priority queue shed failed: %s", exc)
        self.dropped_ticks += 1
        if (now_m - self._last_queue_alert_mono) >= 60.0:
            self._last_queue_alert_mono = now_m
            msg = f"Tick queue full ({qmax}): dropped_ticks={self.dropped_ticks}."
            log.warning(msg)
            self._emit_alert("Feed Ticks Dropped", msg, "CRITICAL")

    async def _stream_ws_session(
        self,
        ws: Any,
        is_market_open_fn: Callable[[], bool],
        backoff: float,
        hard_silent_sec: float,
    ) -> tuple[float, float]:
        self._enable_tcp_keepalive(ws)
        self._ws = ws
        self.connected = True
        self.state = "CONNECTED"
        self.last_error = ""
        connected_since = time.monotonic()
        if self.reconnect_count > 0 and self._subscribed:
            self._needs_snapshot_keys.update(self._subscribed)
        if self._subscribed:
            await self._send_method_batches(
                ws, "sub", sorted(self._subscribed), "full", "exp_resub"
            )
        log.info("Upstox V3 WS connected (%d keys)", len(self._subscribed))
        last_frame_mono = time.monotonic()

        while not self._stop_event.is_set() and is_market_open_fn():
            if backoff > 1.0 and (time.monotonic() - connected_since) >= 10.0:
                backoff = 1.0
            try:
                raw = await asyncio.wait_for(
                    ws.recv(), timeout=cfg.WATCHDOG_REST_SILENT_SEC
                )
            except TimeoutError:
                silent_for = time.monotonic() - last_frame_mono
                if silent_for >= hard_silent_sec:
                    raise TimeoutError(
                        f"No WS frames for {silent_for:.0f}s"
                    ) from None
                pong_waiter = await ws.ping()
                await asyncio.wait_for(pong_waiter, timeout=8.0)
                continue

            last_frame_mono = time.monotonic()
            if isinstance(raw, bytes):
                for quote in self.decode_protobuf_frame(raw):
                    self._enqueue_quote(quote)
        return connected_since, backoff

    async def _sleep_before_reconnect(
        self,
        is_market_open_fn,
        token_backoff: bool,
        connected_since: float,
        backoff: float,
    ) -> float:
        if self._stop_event.is_set() or not is_market_open_fn():
            return backoff
        if token_backoff:
            await asyncio.sleep(120.0)
            return backoff
        if connected_since > 0.0 and (time.monotonic() - connected_since) >= 10.0:
            backoff = 1.0
        jitter = backoff * secrets.SystemRandom().uniform(0.85, 1.15)
        await asyncio.sleep(jitter)
        return min(15.0, backoff * 2.0)

    def _handle_token_expired(self, exc: TokenExpiredError) -> None:
        self.token_expired = True
        self.state = "TOKEN_EXPIRED"
        self.last_error = str(exc)
        log.error("%s — waiting 120s for refreshed token in .env", exc)
        now_m = time.monotonic()
        if (now_m - self._last_token_alert_mono) >= 600.0:
            self._last_token_alert_mono = now_m
            token_key = (
                "UPSTOX_ANALYTICS_TOKEN"
                if self.token_type == "ANALYTICS"
                else "UPSTOX_ACCESS_TOKEN"
            )
            self._emit_alert(
                "Upstox Access Token Expired",
                f"{exc}. Refresh {token_key} in {self.env_path}.",
                "CRITICAL",
            )

    async def run_forever(self, is_market_open_fn) -> None:
        """Connects and streams during active market hours; hibernates cleanly
        off-hours.
        """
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
                self.state = (
                    "RECONNECTING" if self.reconnect_count > 0 else "CONNECTING"
                )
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
                    connected_since, backoff = await self._stream_ws_session(
                        ws, is_market_open_fn, backoff, hard_silent_sec
                    )
            except TokenExpiredError as exc:
                token_backoff = True
                self._handle_token_expired(exc)
            except TimeoutError as exc:
                self.last_error = str(exc) or "silent/ping timeout"
                log.warning(
                    "V3 WS health probe failed (%s); reconnecting in %.1fs",
                    self.last_error,
                    backoff,
                )
            except (
                _WebSocketError,
                OSError,
                RuntimeError,
                ValueError,
                urllib.error.URLError,
                json.JSONDecodeError,
            ) as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                log.warning("V3 WS disconnected (%s); retrying in %.1fs", exc, backoff)
            finally:
                if self.connected:
                    self.last_disconnect_ts = now_ist()
                    self.reconnect_count += 1
                self.connected = False
                self._ws = None
                if (
                    not self._stop_event.is_set()
                    and is_market_open_fn()
                    and not token_backoff
                ):
                    self.state = "RECONNECTING"
            backoff = await self._sleep_before_reconnect(
                is_market_open_fn, token_backoff, connected_since, backoff
            )
