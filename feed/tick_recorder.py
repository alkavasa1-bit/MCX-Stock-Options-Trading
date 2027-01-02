"""Non-blocking, zero-dependency ground-truth tick recorder (daily gzipped JSONL).

Enqueues raw immutable Quote objects with O(1) put_nowait() so the asyncio event
loop and state lock never block on serialization or disk I/O. Computes no
indicator snapshots on the hot path.
"""

from __future__ import annotations

import gzip
import json
import logging
import queue
import re
import threading
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core import config as cfg
from core import models as m

log = logging.getLogger("feed.tick_recorder")
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _sanitize_bucket_name(raw: str) -> str:
    cleaned = _SAFE_NAME_RE.sub("_", str(raw or "UNKNOWN").strip())
    return cleaned.strip("_") or "UNKNOWN"


def serialize_quote_compact(
    quote: m.Quote, *, trade_qty: int = 0, symbol: str = ""
) -> str:
    """Compact short-key JSON line preserving all decoded depth levels and Greeks."""
    rec: dict[str, Any] = {
        "t": quote.ts.isoformat(),
        "k": quote.instrument_key,
        "p": quote.ltp,
        "b": quote.bid,
        "a": quote.ask,
        "ltt": quote.ltt_ms,
        "ltq": quote.ltq,
        "dq": int(max(0, trade_qty)),
        "v": quote.vtt,
        "oi": quote.oi,
        "tbq": quote.tbq,
        "tsq": quote.tsq,
        "atp": quote.atp,
    }
    if symbol:
        rec["s"] = symbol
    if quote.is_snapshot:
        rec["sn"] = 1
    if quote.iv is not None:
        rec["iv"] = quote.iv
    if quote.delta is not None:
        rec["d"] = quote.delta
    if quote.gamma is not None:
        rec["g"] = quote.gamma
    if quote.theta is not None:
        rec["th"] = quote.theta
    if quote.vega is not None:
        rec["vg"] = quote.vega
    if quote.bid_depth:
        rec["bd"] = [[lvl.price, lvl.qty] for lvl in quote.bid_depth]
    if quote.ask_depth:
        rec["ad"] = [[lvl.price, lvl.qty] for lvl in quote.ask_depth]
    return json.dumps(rec, separators=(",", ":"))


@dataclass(frozen=True)
class _TickItem:
    quote: m.Quote
    trade_qty: int
    symbol: str


class TickRecorder:
    """Bounded-queue background writer storing daily .jsonl.gz tick archives under
    `$TITANIUM_DATA_DIR/ticks/YYYY-MM-DD/<symbol>.jsonl.gz`.
    """

    def __init__(
        self,
        base_dir: Path | None = None,
        *,
        max_queue_size: int = 10_000,
        flush_interval_sec: float = 60.0,
        max_total_gb: float = 5.0,
        enabled: bool = True,
        on_alert: Callable[[str, str, str], None] | None = None,
    ) -> None:
        self.base_dir = Path(base_dir) if base_dir is not None else (cfg.DATA_DIR / "ticks")
        self.max_queue_size = max(16, int(max_queue_size))
        self.flush_interval_sec = max(1.0, float(flush_interval_sec))
        self.max_total_bytes = max(1, int(float(max_total_gb) * (1024**3)))
        self.enabled = bool(enabled)
        self._on_alert = on_alert

        self._q: queue.Queue[_TickItem | None] = queue.Queue(maxsize=self.max_queue_size)
        self._stop_event = threading.Event()
        self._flush_req = threading.Event()
        self._flush_done = threading.Event()
        self._flush_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._closed = False
        self._disk_capped = False
        self._disk_alert_sent = False
        self._last_flush_mono = time.monotonic()
        self._flushes_since_disk_check = 0
        self._last_day: str | None = None

        self.recorded_count: int = 0
        self.dropped_count: int = 0
        self.flushed_batches: int = 0
        self.bytes_written: int = 0
        self.last_error: str = ""

        if self.enabled:
            self.start()

    def start(self) -> None:
        with self._lock:
            if not self.enabled or self._closed:
                return
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._writer_loop,
                name="tick_recorder",
                daemon=True,
            )
            self._thread.start()

    def record(
        self, quote: m.Quote, *, trade_qty: int = 0, symbol: str = ""
    ) -> bool:
        """O(1) non-blocking enqueue safe to call inside the hot tick loop."""
        if not self.enabled or self._closed or self._disk_capped:
            return False
        item = _TickItem(
            quote=quote,
            trade_qty=int(max(0, trade_qty)),
            symbol=str(symbol or ""),
        )
        try:
            self._q.put_nowait(item)
            return True
        except queue.Full:
            with self._lock:
                self.dropped_count += 1
            return False

    def _check_disk_cap(self) -> bool:
        if not self.base_dir.is_dir():
            return False
        total = 0
        try:
            for p in self.base_dir.rglob("*.jsonl.gz"):
                try:
                    total += p.stat().st_size
                except OSError as exc:
                    log.debug("Skipping unreadable tick archive %s during cap check: %s", p, exc)
                    continue
        except OSError as exc:
            self.last_error = str(exc)
            return False
        if total >= self.max_total_bytes:
            self._disk_capped = True
            if not self._disk_alert_sent:
                self._disk_alert_sent = True
                msg = (
                    f"TickRecorder paused: {self.base_dir} reached "
                    f"{total / (1024**3):.2f} GB >= cap {self.max_total_bytes / (1024**3):.2f} GB."
                )
                log.warning(msg)
                if self._on_alert is not None:
                    try:
                        self._on_alert("Tick Recorder Disk Cap", msg, "WARNING")
                    except (RuntimeError, OSError, ValueError, TypeError) as exc:
                        log.debug("TickRecorder alert callback failed: %s", exc)
            return True
        return False

    def _flush_buffers(
        self, buffers: dict[tuple[str, str], list[str]]
    ) -> None:
        if not buffers:
            return
        if self._disk_capped:
            buffers.clear()
            return
        self._flushes_since_disk_check += 1
        if self._flushes_since_disk_check >= 10:
            self._flushes_since_disk_check = 0
            if self._check_disk_cap():
                buffers.clear()
                return

        for (day_iso, bucket), lines in list(buffers.items()):
            if not lines:
                continue
            target_dir = self.base_dir / day_iso
            target_path = target_dir / f"{bucket}.jsonl.gz"
            payload = ("\n".join(lines) + "\n").encode("utf-8")
            try:
                target_dir.mkdir(parents=True, exist_ok=True)
                with gzip.open(target_path, "ab", compresslevel=6) as gz:
                    gz.write(payload)
                with self._lock:
                    self.bytes_written += len(payload)
                    self.recorded_count += len(lines)
                    self.flushed_batches += 1
            except (OSError, ValueError) as exc:
                with self._lock:
                    self.last_error = f"{type(exc).__name__}: {exc}"
                log.warning("TickRecorder flush failed for %s: %s", target_path, exc)
        buffers.clear()
        self._last_flush_mono = time.monotonic()

    def _writer_loop(self) -> None:
        buffers: dict[tuple[str, str], list[str]] = defaultdict(list)
        try:
            self._check_disk_cap()
            while True:
                timeout = min(
                    0.25,
                    max(
                        0.05,
                        self.flush_interval_sec
                        - (time.monotonic() - self._last_flush_mono),
                    ),
                )
                try:
                    item = self._q.get(timeout=timeout)
                except queue.Empty:
                    if buffers and (
                        time.monotonic() - self._last_flush_mono >= self.flush_interval_sec
                        or self._stop_event.is_set()
                        or self._flush_req.is_set()
                    ):
                        self._flush_buffers(buffers)
                    if self._flush_req.is_set() and self._q.empty():
                        self._flush_req.clear()
                        self._flush_done.set()
                    if self._stop_event.is_set() and self._q.empty():
                        break
                    continue

                if item is None:
                    self._flush_buffers(buffers)
                    self._flush_req.clear()
                    self._flush_done.set()
                    break

                day_iso = item.quote.ts.date().isoformat()
                if self._last_day is not None and day_iso != self._last_day and buffers:
                    self._flush_buffers(buffers)
                    self._check_disk_cap()
                self._last_day = day_iso

                bucket = _sanitize_bucket_name(item.symbol or item.quote.instrument_key)
                try:
                    line = serialize_quote_compact(
                        item.quote, trade_qty=item.trade_qty, symbol=item.symbol
                    )
                    buffers[(day_iso, bucket)].append(line)
                except (TypeError, ValueError, AttributeError) as exc:
                    with self._lock:
                        self.last_error = f"{type(exc).__name__}: {exc}"
                        self.dropped_count += 1

                total_buf = sum(len(v) for v in buffers.values())
                if (
                    total_buf >= 2000
                    or (time.monotonic() - self._last_flush_mono >= self.flush_interval_sec)
                    or (self._flush_req.is_set() and self._q.empty())
                ):
                    self._flush_buffers(buffers)
                    if self._flush_req.is_set() and self._q.empty():
                        self._flush_req.clear()
                        self._flush_done.set()
        finally:
            self._flush_buffers(buffers)
            self._flush_req.clear()
            self._flush_done.set()

    def flush(self) -> None:
        """Signals writer to drain queued items and flush RAM buffers to disk."""
        with self._flush_lock:
            thread = self._thread
            if thread is None or not thread.is_alive():
                return
            self._flush_done.clear()
            self._flush_req.set()
            self._flush_done.wait(timeout=2.0)

    def close(self, timeout: float = 5.0) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._stop_event.set()
            thread = self._thread
        if thread is not None and thread.is_alive():
            try:
                self._q.put(None, timeout=1.0)
            except queue.Full:
                try:
                    self._q.get_nowait()
                    with self._lock:
                        self.dropped_count += 1
                    self._q.put_nowait(None)
                except (queue.Empty, queue.Full) as exc:
                    log.warning("TickRecorder close sentinel enqueue failed: %s", exc)
            thread.join(timeout=max(0.1, float(timeout)))

    def diagnostics(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": self.enabled,
                "disk_capped": self._disk_capped,
                "queue_size": int(self._q.qsize()),
                "queue_maxsize": self.max_queue_size,
                "recorded_count": self.recorded_count,
                "dropped_count": self.dropped_count,
                "flushed_batches": self.flushed_batches,
                "bytes_written": self.bytes_written,
                "last_error": self.last_error,
                "base_dir": str(self.base_dir),
            }
