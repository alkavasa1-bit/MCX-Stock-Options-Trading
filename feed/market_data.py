"""Incremental O(1) multi-timeframe bar builder, ignition ER, and orderbook flow
analytics (v4.7).
"""

from __future__ import annotations

import logging
import math
import statistics
import time
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any

from core import clock
from core import config as cfg
from core import models as m

log = logging.getLogger("feed.market_data")


def _floor_bar_ts(ts: datetime, tf_min: int) -> datetime:
    minute = (ts.minute // tf_min) * tf_min
    return ts.replace(minute=minute, second=0, microsecond=0)



def classify_oi_regime(
    price_delta: float | None, oi_delta: int | None
) -> str | None:
    """4-quadrant OI buildup/unwinding classifier. Returns None if live price/OI delta
    is
    absent or flat.
    """
    if price_delta is None or oi_delta is None or price_delta == 0.0 or oi_delta == 0:
        return None
    if price_delta > 0.0 and oi_delta > 0:
        return "LONG_BUILDUP"
    if price_delta < 0.0 and oi_delta > 0:
        return "SHORT_BUILDUP"
    if price_delta > 0.0 and oi_delta < 0:
        return "SHORT_COVERING"
    return "LONG_UNWINDING"


@dataclass(frozen=True)
class MicrostructureSnapshot:
    """Zero-lag institutional microstructure telemetry (OFI + Micro-Price + Tape Delta +
    OI/IV).
    """

    instrument_key: str
    ticks_seen: int = 0
    ofi_60s: float = 0.0
    ofi_180s: float = 0.0
    ofi_z: float = 0.0
    tape_delta_15s: float = 0.0
    tape_delta_60s: float = 0.0
    tape_delta_180s: float = 0.0
    last_trade_qty: int = 0
    cvd: float = 0.0
    cvd_delta_180s: float = 0.0
    micro_price: float = 0.0
    micro_skew_avg: float = 0.0
    atp: float = 0.0
    tbq_tsq_ratio: float = 1.0
    top3_flow_ratio: float = 1.0
    oi: int = 0
    oi_delta_5m: int | None = None
    oi_delta_15m: int | None = None
    price_delta_15m: float | None = None
    oi_regime: str | None = None
    iv: float | None = None
    iv_delta_5m: float = 0.0
    iv_5m_ready: bool = False
    ofi_ready: bool = False
    ofi_180s_ready: bool = False
    cvd_180s_ready: bool = False


class _MicroTracker:
    """O(1) per-tick Order Flow Imbalance (OFI), Aggressor Tape Delta, Micro-Price, OI &
    IV
    velocity.
    """

    def __init__(self, instrument_key: str) -> None:
        self.instrument_key = instrument_key
        self.ticks_seen: int = 0
        self._prev_bid: float = 0.0
        self._prev_bid_q: int = 0
        self._prev_ask: float = 0.0
        self._prev_ask_q: int = 0
        self._prev_ltp: float = 0.0
        self.cvd: float = 0.0
        self.last_atp: float = 0.0
        self.last_micro_px: float = 0.0
        self.last_tbq_tsq: float = 1.0
        self.last_top3_flow: float = 1.0
        self.last_trade_qty: int = 0
        self.last_oi: int = 0
        self.last_iv: float | None = None
        self._ofi_win: deque[tuple[float, float]] = deque()
        self._ofi_hist: deque[float] = deque(maxlen=120)
        self._ofi_buckets: deque[tuple[int, float]] = deque(maxlen=240)
        # _tape_win is anchored to trade_ts; _cvd_win is anchored to quote receipt ts
        self._tape_win: deque[tuple[float, float]] = deque()
        self._cvd_win: deque[tuple[float, float]] = deque()
        self._skew_win: deque[float] = deque(maxlen=10)
        self._top3_flow_win: deque[float] = deque(maxlen=5)
        self._oi_win: deque[tuple[float, int]] = deque()
        self._oi_win_15m: deque[tuple[float, int]] = deque()
        self._px_win_15m: deque[tuple[float, float]] = deque()
        self._iv_win: deque[tuple[float, float]] = deque()

    def _update_ofi(self, q: m.Quote, ts_s: float) -> None:
        bq = q.bid_depth[0].qty if q.bid_depth else 0
        aq = q.ask_depth[0].qty if q.ask_depth else 0
        valid_book = 0 < q.bid <= q.ask and bq > 0 and aq > 0
        if (
            self._prev_bid > 0
            and self._prev_ask > 0
            and valid_book
            and not q.is_snapshot
        ):
            if q.bid > self._prev_bid:
                e_bid = float(bq)
            elif q.bid < self._prev_bid:
                e_bid = -float(self._prev_bid_q)
            else:
                e_bid = float(bq - self._prev_bid_q)
            if q.ask > self._prev_ask:
                e_ask = -float(self._prev_ask_q)
            elif q.ask < self._prev_ask:
                e_ask = float(aq)
            else:
                e_ask = float(aq - self._prev_ask_q)
            ofi_tick = e_bid - e_ask
            self._ofi_win.append((ts_s, ofi_tick))
            self._ofi_hist.append(ofi_tick)
            sec_bucket = int(ts_s)
            if self._ofi_buckets and self._ofi_buckets[-1][0] == sec_bucket:
                self._ofi_buckets[-1] = (
                    sec_bucket,
                    self._ofi_buckets[-1][1] + ofi_tick,
                )
            else:
                self._ofi_buckets.append((sec_bucket, ofi_tick))
        if valid_book:
            self._prev_bid, self._prev_bid_q = q.bid, bq
            self._prev_ask, self._prev_ask_q = q.ask, aq
        else:
            self._prev_bid = self._prev_ask = 0.0

    def _update_tape(self, q: m.Quote, trade_qty: int) -> None:
        if trade_qty > 0:
            if q.ask > 0 and q.ltp >= q.ask:
                signed = float(trade_qty)
            elif q.bid > 0 and q.ltp <= q.bid:
                signed = -float(trade_qty)
            elif self._prev_ltp > 0 and q.ltp > self._prev_ltp:
                signed = float(trade_qty)
            elif self._prev_ltp > 0 and q.ltp < self._prev_ltp:
                signed = -float(trade_qty)
            else:
                signed = 0.0
            if signed != 0.0:
                self.cvd += signed
                self._tape_win.append((q.trade_ts.timestamp(), signed))
                self._cvd_win.append((q.ts.timestamp(), signed))
        if q.ltp > 0:
            self._prev_ltp = q.ltp

    @staticmethod
    def _prune_window(win: deque[Any], cutoff: float) -> None:
        while win and win[0][0] < cutoff:
            win.popleft()

    def on_tick(self, q: m.Quote, trade_qty: int) -> None:
        if not q.is_snapshot:
            self.ticks_seen += 1
        self.last_trade_qty = int(max(0, trade_qty))
        ts_s = q.ts.timestamp()
        if q.atp > 0:
            self.last_atp = q.atp
        self.last_micro_px = q.micro_price
        if q.bid_depth and q.ask_depth:
            self._skew_win.append(q.micro_skew)
            t3a = q.top3_ask_qty
            t3_val = (q.top3_bid_qty / float(t3a)) if t3a > 0 else 1.0
            self.last_top3_flow = t3_val
            self._top3_flow_win.append(t3_val)
        if q.tbq > 0 and q.tsq > 0:
            self.last_tbq_tsq = q.tbq / float(q.tsq)

        self._update_ofi(q, ts_s)
        self._update_tape(q, trade_qty)

        if q.oi > 0:
            self.last_oi = q.oi
            self._oi_win.append((ts_s, q.oi))
            self._oi_win_15m.append((ts_s, q.oi))
        ref_px = (
            (q.bid + q.ask) * 0.5
            if (q.bid > 0 and q.ask > 0 and q.ask >= q.bid)
            else q.ltp
        )
        if ref_px > 0 and (
            not self._px_win_15m
            or ts_s > self._px_win_15m[-1][0]
            or ref_px != self._px_win_15m[-1][1]
        ):
            self._px_win_15m.append((ts_s, ref_px))
        if q.iv is not None and q.iv > 0:
            self.last_iv = q.iv
            self._iv_win.append((ts_s, q.iv))

        self._prune_window(self._ofi_win, ts_s - 180.0)
        self._prune_window(self._tape_win, ts_s - 180.0)
        self._prune_window(self._cvd_win, ts_s - 180.0)
        self._prune_window(self._oi_win, ts_s - 300.0)
        self._prune_window(self._iv_win, ts_s - 300.0)
        self._prune_window(self._oi_win_15m, ts_s - 900.0)
        self._prune_window(self._px_win_15m, ts_s - 900.0)

    def price_ago(
        self,
        seconds_ago: float,
        *,
        ref_ts: float | None = None,
        max_tolerance_sec: float = 45.0,
    ) -> float | None:
        """Returns the observed LTP closest to `ref_ts - seconds_ago` within
        `max_tolerance_sec`, or None if unobserved (zero fabrication).
        """
        if not self._px_win_15m or seconds_ago <= 0:
            return None
        anchor = float(ref_ts) if ref_ts is not None else self._px_win_15m[-1][0]
        target = anchor - float(seconds_ago)
        best_px: float | None = None
        best_diff = float("inf")
        for t_s, px in self._px_win_15m:
            if px <= 0:
                continue
            diff = abs(t_s - target)
            if diff < best_diff:
                best_diff = diff
                best_px = px
        if best_px is not None and best_diff <= max_tolerance_sec:
            return round(float(best_px), 4)
        return None

    def snapshot(self, now: datetime | None = None) -> MicrostructureSnapshot:
        ref_s = now.timestamp() if now is not None else None
        # Non-destructive windowed views (mutations/pruning occur strictly in write path)
        ofi_win = (
            [(t_s, v) for t_s, v in self._ofi_win if t_s >= ref_s - 180.0]
            if ref_s is not None
            else list(self._ofi_win)
        )
        tape_win = (
            [(t_s, v) for t_s, v in self._tape_win if t_s >= ref_s - 180.0]
            if ref_s is not None
            else list(self._tape_win)
        )
        cvd_win = (
            [(t_s, v) for t_s, v in self._cvd_win if t_s >= ref_s - 180.0]
            if ref_s is not None
            else list(self._cvd_win)
        )
        oi_win = (
            [(t_s, v) for t_s, v in self._oi_win if t_s >= ref_s - 300.0]
            if ref_s is not None
            else list(self._oi_win)
        )
        iv_win = (
            [(t_s, v) for t_s, v in self._iv_win if t_s >= ref_s - 300.0]
            if ref_s is not None
            else list(self._iv_win)
        )
        oi_win_15m = (
            [(t_s, v) for t_s, v in self._oi_win_15m if t_s >= ref_s - 900.0]
            if ref_s is not None
            else list(self._oi_win_15m)
        )
        px_win_15m = (
            [(t_s, v) for t_s, v in self._px_win_15m if t_s >= ref_s - 900.0]
            if ref_s is not None
            else list(self._px_win_15m)
        )
        ofi_anchor = (
            ref_s
            if ref_s is not None
            else (ofi_win[-1][0] if ofi_win else 0.0)
        )
        ofi_60 = sum(v for t_s, v in ofi_win if t_s >= ofi_anchor - 60.0)
        ofi_180 = sum(v for _, v in ofi_win)
        anchor_t = (
            ref_s
            if ref_s is not None
            else (tape_win[-1][0] if tape_win else 0.0)
        )
        tape_cutoff_60 = anchor_t - 60.0 if tape_win else 0.0
        tape_cutoff_15 = anchor_t - 15.0 if tape_win else 0.0
        tape_180 = sum(v for _, v in tape_win)
        tape_60 = sum(v for t_s, v in tape_win if t_s >= tape_cutoff_60)
        tape_15 = sum(v for t_s, v in tape_win if t_s >= tape_cutoff_15)
        cvd_180 = sum(v for _, v in cvd_win)
        ofi_ready = bool(
            len(self._ofi_hist) >= 5
            and any(t_s >= ofi_anchor - 60.0 for t_s, _ in ofi_win)
        )
        ofi_180s_ready = bool(
            len(self._ofi_hist) >= 5
            and len(ofi_win) >= 2
            and (ofi_win[-1][0] - ofi_win[0][0]) >= 60.0
        )
        cvd_180s_ready = bool(
            len(cvd_win) >= 2
            and (cvd_win[-1][0] - cvd_win[0][0]) >= 60.0
        )
        ofi_z = 0.0
        if ofi_ready and self._ofi_buckets:
            win_anchor = ref_s if ref_s is not None else ofi_win[-1][0]
            win_sec_cutoff = int(win_anchor - 60.0)
            n_sec = max(
                1, sum(1 for sec, _ in self._ofi_buckets if sec >= win_sec_cutoff)
            )
            b_vals = [v for _, v in self._ofi_buckets]
            rms_b = (sum(x * x for x in b_vals) / len(b_vals)) ** 0.5
            if rms_b > 1e-6:
                ofi_z = ofi_60 / (rms_b * (n_sec**0.5))
        skew_avg = (
            (sum(self._skew_win) / len(self._skew_win)) if self._skew_win else 0.0
        )
        t3_avg = (
            (sum(self._top3_flow_win) / len(self._top3_flow_win))
            if self._top3_flow_win
            else self.last_top3_flow
        )
        oi_d5 = (
            int(oi_win[-1][1] - oi_win[0][1])
            if len(oi_win) >= 2
            and (oi_win[-1][0] - oi_win[0][0]) >= 60.0
            else None
        )
        oi_d15 = (
            int(oi_win_15m[-1][1] - oi_win_15m[0][1])
            if len(oi_win_15m) >= 2
            and (oi_win_15m[-1][0] - oi_win_15m[0][0]) >= 180.0
            else None
        )
        px_d15 = (
            round(px_win_15m[-1][1] - px_win_15m[0][1], 4)
            if len(px_win_15m) >= 2
            and (px_win_15m[-1][0] - px_win_15m[0][0]) >= 180.0
            else None
        )
        oi_reg = classify_oi_regime(px_d15, oi_d15)
        iv_5m_ready = (
            len(iv_win) >= 2
            and (iv_win[-1][0] - iv_win[0][0]) >= 60.0
        )
        iv_d5 = (iv_win[-1][1] - iv_win[0][1]) if iv_5m_ready else 0.0
        return MicrostructureSnapshot(
            instrument_key=self.instrument_key,
            ticks_seen=self.ticks_seen,
            ofi_60s=round(ofi_60, 2),
            ofi_180s=round(ofi_180, 2),
            ofi_z=round(ofi_z, 2),
            tape_delta_15s=round(tape_15, 2),
            tape_delta_60s=round(tape_60, 2),
            tape_delta_180s=round(tape_180, 2),
            last_trade_qty=self.last_trade_qty,
            cvd=round(self.cvd, 2),
            cvd_delta_180s=round(cvd_180, 2),
            micro_price=round(self.last_micro_px, 4),
            micro_skew_avg=round(skew_avg, 3),
            atp=round(self.last_atp, 2),
            tbq_tsq_ratio=round(self.last_tbq_tsq, 3),
            top3_flow_ratio=round(t3_avg, 3),
            oi=self.last_oi,
            oi_delta_5m=oi_d5,
            oi_delta_15m=oi_d15,
            price_delta_15m=px_d15,
            oi_regime=oi_reg,
            iv=round(self.last_iv, 4) if self.last_iv is not None else None,
            iv_delta_5m=round(iv_d5, 4),
            iv_5m_ready=iv_5m_ready,
            ofi_ready=ofi_ready,
            ofi_180s_ready=ofi_180s_ready,
            cvd_180s_ready=cvd_180s_ready,
        )


@dataclass
class IndicatorSnapshot:
    instrument_key: str
    timeframe_min: int
    last_bar: m.Bar | None = None
    prev_bar: m.Bar | None = None
    vwap: float = 0.0
    prev_vwap: float = 0.0
    ema_fast: float = 0.0
    ema_slow: float = 0.0
    atr14: float = 0.0
    adx14: float = 0.0
    er_13: float = 0.5
    prev_er_13: float = 0.5
    vol_ratio: float = 0.0
    pdh: float = 0.0
    pdl: float = 0.0
    daily_ema20: float = 0.0
    daily_close: float = 0.0
    bars_count: int = 0


def _compute_kaufman_er(closes: list[float], window: int) -> float:
    if len(closes) <= window:
        return 0.5
    net = abs(closes[-1] - closes[-(window + 1)])
    path = sum(
        abs(closes[i] - closes[i - 1]) for i in range(len(closes) - window, len(closes))
    )
    if path <= 1e-9:
        return 0.0
    return max(0.0, min(1.0, net / path))


@dataclass
class _BarSeries:
    tf_min: int
    ema_fast_n: int = 9
    ema_slow_n: int = 21
    bars: deque[m.Bar] = field(default_factory=lambda: deque(maxlen=1000))
    cur_ts: datetime | None = None
    cur_o: float = 0.0
    cur_h: float = 0.0
    cur_l: float = 0.0
    cur_c: float = 0.0
    cur_v: float = 0.0
    cur_oi: float = 0.0
    cur_atp: float = 0.0
    last_closed_atp: float = 0.0
    prev_closed_atp: float = 0.0
    sess_date: date | None = None
    sess_pv: float = 0.0
    sess_vol: float = 0.0
    prev_vwap: float = 0.0
    ema_fast: float = 0.0
    ema_slow: float = 0.0
    atr14: float = 0.0
    adx14: float = 0.0
    _tr_sum: float = 0.0
    _pdm_sum: float = 0.0
    _mdm_sum: float = 0.0
    _dx_buf: list[float] = field(default_factory=list)
    _er_hist: deque[float] = field(default_factory=lambda: deque(maxlen=32))
    _prev_close: float | None = None
    _prev_high: float | None = None
    _prev_low: float | None = None

    def _compute_tr_dm(self, bar: m.Bar) -> tuple[float, float, float]:
        if self._prev_close is None:
            return bar.high - bar.low, 0.0, 0.0
        tr = max(
            bar.high - bar.low,
            abs(bar.high - self._prev_close),
            abs(bar.low - self._prev_close),
        )
        up = bar.high - (self._prev_high or bar.high)
        dn = (self._prev_low or bar.low) - bar.low
        pdm = up if (up > dn and up > 0) else 0.0
        mdm = dn if (dn > up and dn > 0) else 0.0
        return tr, pdm, mdm

    def ingest_closed_bar(self, bar: m.Bar) -> m.Bar:
        if self.bars and bar.ts <= self.bars[-1].ts:
            return self.bars[-1]
        bdate = bar.ts.date()
        if self.sess_date != bdate:
            self.sess_date = bdate
            self.sess_pv = 0.0
            self.sess_vol = 0.0
            self.prev_vwap = 0.0
            self.prev_closed_atp = 0.0
        else:
            self.prev_vwap = self.vwap if self.sess_vol > 0 else 0.0
            self.prev_closed_atp = self.last_closed_atp

        tp = (bar.high + bar.low + bar.close) / 3.0
        vol = max(0.0, float(bar.volume))
        self.sess_pv += tp * vol
        self.sess_vol += vol

        if not self.bars:
            self.ema_fast = bar.close
            self.ema_slow = bar.close
        else:
            af = 2.0 / (self.ema_fast_n + 1.0)
            as_ = 2.0 / (self.ema_slow_n + 1.0)
            self.ema_fast = af * bar.close + (1.0 - af) * self.ema_fast
            self.ema_slow = as_ * bar.close + (1.0 - as_) * self.ema_slow

        n = 14
        tr, pdm, mdm = self._compute_tr_dm(bar)

        count = len(self.bars) + 1
        if count <= n:
            self._tr_sum += tr
            self._pdm_sum += pdm
            self._mdm_sum += mdm
            if count == n:
                self.atr14 = self._tr_sum / n
        else:
            self.atr14 = (self.atr14 * (n - 1) + tr) / n
            self._tr_sum = self._tr_sum - (self._tr_sum / n) + tr
            self._pdm_sum = self._pdm_sum - (self._pdm_sum / n) + pdm
            self._mdm_sum = self._mdm_sum - (self._mdm_sum / n) + mdm
            if self._tr_sum > 0:
                pdi = 100.0 * self._pdm_sum / self._tr_sum
                mdi = 100.0 * self._mdm_sum / self._tr_sum
                if pdi + mdi > 0:
                    dx = 100.0 * abs(pdi - mdi) / (pdi + mdi)
                    if len(self._dx_buf) < n:
                        self._dx_buf.append(dx)
                        if len(self._dx_buf) >= 5:
                            self.adx14 = sum(self._dx_buf) / len(self._dx_buf)
                    else:
                        self.adx14 = (self.adx14 * (n - 1) + dx) / n

        self._prev_close = bar.close
        self._prev_high = bar.high
        self._prev_low = bar.low
        self.bars.append(bar)
        self.last_closed_atp = 0.0

        closes = [b.close for b in self.bars]
        er_val = _compute_kaufman_er(closes, cfg.IGNITION_ER_WINDOW)
        self._er_hist.append(er_val)
        return bar

    def update_from_tick(self, quote: m.Quote, dv: int) -> m.Bar | None:
        bts = _floor_bar_ts(quote.trade_ts, self.tf_min)
        if self.bars and bts <= self.bars[-1].ts:
            return None

        closed: m.Bar | None = None
        if self.cur_ts is None:
            if quote.ts >= bts + timedelta(minutes=self.tf_min):
                return None
            self.cur_ts = bts
            self.cur_o = self.cur_h = self.cur_l = self.cur_c = quote.ltp
            self.cur_v = dv
            self.cur_oi = quote.oi
            self.cur_atp = quote.atp
            return None

        if bts < self.cur_ts:
            return None

        if bts > self.cur_ts:
            closed = self.ingest_closed_bar(
                m.Bar(
                    instrument_key=quote.instrument_key,
                    timeframe_min=self.tf_min,
                    ts=self.cur_ts,
                    open=self.cur_o,
                    high=self.cur_h,
                    low=self.cur_l,
                    close=self.cur_c,
                    volume=self.cur_v,
                    oi=self.cur_oi,
                )
            )
            self.last_closed_atp = self.cur_atp
            self.cur_ts = bts
            self.cur_o = self.cur_h = self.cur_l = self.cur_c = quote.ltp
            self.cur_v = dv
            self.cur_oi = quote.oi
            self.cur_atp = quote.atp
            return closed

        self.cur_h = max(self.cur_h, quote.ltp)
        self.cur_l = min(self.cur_l, quote.ltp)
        self.cur_c = quote.ltp
        self.cur_v += dv
        self.cur_oi = quote.oi
        if quote.atp > 0:
            self.cur_atp = quote.atp
        return None

    def flush_completed_bar(
        self, instrument_key: str, now: datetime
    ) -> m.Bar | None:
        """Closes the active in-progress bar on the wall clock once its bucket
        boundary has elapsed, preventing BAR_CLOSE_LATE starvation when the next
        bucket's first trade arrives late.
        """
        if self.cur_ts is None:
            return None
        if self.bars and self.cur_ts <= self.bars[-1].ts:
            self.cur_ts = None
            return None
        if now < self.cur_ts + timedelta(minutes=self.tf_min):
            return None
        closed = self.ingest_closed_bar(
            m.Bar(
                instrument_key=instrument_key,
                timeframe_min=self.tf_min,
                ts=self.cur_ts,
                open=self.cur_o,
                high=self.cur_h,
                low=self.cur_l,
                close=self.cur_c,
                volume=self.cur_v,
                oi=self.cur_oi,
            )
        )
        self.last_closed_atp = self.cur_atp
        self.cur_ts = None
        self.cur_o = self.cur_h = self.cur_l = self.cur_c = 0.0
        self.cur_v = self.cur_oi = self.cur_atp = 0.0
        return closed

    @property
    def er_13(self) -> float:
        return self._er_hist[-1] if self._er_hist else 0.5

    @property
    def prev_er_13(self) -> float:
        return self._er_hist[-2] if len(self._er_hist) >= 2 else 0.5

    @property
    def vwap(self) -> float:
        if self.sess_vol > 0:
            return self.sess_pv / self.sess_vol
        return self.bars[-1].close if self.bars else 0.0

    @property
    def vol_ratio(self) -> float:
        if len(self.bars) < 2:
            return 1.0
        bars_list = list(self.bars)
        cur = bars_list[-1]
        prior = bars_list[:-1]
        cur_date = cur.ts.date()
        cur_mod = cur.ts.hour * 60 + cur.ts.minute
        # Seasonality-aware baseline: prefer same-time-of-day (+/-15m) bars from
        # prior sessions when >= 2 positive-volume matches exist in the rolling buffer.
        tod_vols = [
            b.volume
            for b in prior
            if b.volume > 0
            and b.ts.date() != cur_date
            and abs((b.ts.hour * 60 + b.ts.minute) - cur_mod) <= 15
        ]
        if len(tod_vols) >= 2:
            base_v = float(statistics.median(tod_vols))
        else:
            local_vols = [b.volume for b in prior[-6:] if b.volume > 0]
            if local_vols:
                base_v = float(statistics.median(local_vols))
            else:
                recent_20 = [b.volume for b in prior[-20:] if b.volume > 0]
                base_v = (sum(recent_20) / len(recent_20)) if recent_20 else 0.0
        if base_v <= 0:
            return 1.0
        return cur.volume / base_v


class MarketDataStore:
    """Single writer of live quotes, zero-lag microstructure (OFI/Tape/ATP/IV/OI),
    multi-TF
    bars, and Option VWAP.
    """

    def __init__(self) -> None:
        self.quotes: dict[str, m.Quote] = {}
        self._series: dict[tuple[str, int], _BarSeries] = {}
        self._daily_levels: dict[str, tuple[float, float, float, float]] = {}
        self._micro: dict[str, _MicroTracker] = {}
        self._prev_ts_before_jump: dict[str, datetime] = {}
        self.dropped_future_ticks: int = 0
        self.dropped_ooo_ticks: int = 0
        self.seeded_snapshots: int = 0
        self._last_future_tick_log_m: float = 0.0

    def ensure_series(
        self, instrument_key: str, tf_min: int, ema_fast: int = 9, ema_slow: int = 21
    ) -> _BarSeries:
        k = (instrument_key, tf_min)
        if k not in self._series:
            self._series[k] = _BarSeries(
                tf_min=tf_min, ema_fast_n=ema_fast, ema_slow_n=ema_slow
            )
        return self._series[k]

    def set_daily_levels(
        self,
        instrument_key: str,
        pdh: float,
        pdl: float,
        daily_close: float,
        daily_ema20: float,
    ) -> None:
        self._daily_levels[instrument_key] = (pdh, pdl, daily_close, daily_ema20)

    def prune_instruments(self, keep_keys: set[str]) -> int:
        """Evicts expired/inactive option quotes, bar series, and micro trackers on
        daily
        rollover.
        """
        removed = 0
        for k in list(self.quotes.keys()):
            if k not in keep_keys:
                self.quotes.pop(k, None)
                self._prev_ts_before_jump.pop(k, None)
                removed += 1
        for k in list(self._micro.keys()):
            if k not in keep_keys:
                self._micro.pop(k, None)
        for sk in list(self._series.keys()):
            if sk[0] not in keep_keys:
                self._series.pop(sk, None)
        for k in list(self._daily_levels.keys()):
            if k not in keep_keys:
                self._daily_levels.pop(k, None)
        return removed

    def seed_bars(
        self,
        instrument_key: str,
        tf_min: int,
        bars: list[m.Bar],
        ema_fast: int = 9,
        ema_slow: int = 21,
        now: datetime | None = None,
    ) -> None:
        s = self.ensure_series(instrument_key, tf_min, ema_fast, ema_slow)
        valid_bars = [
            b
            for b in bars
            if (
                math.isfinite(b.open)
                and math.isfinite(b.high)
                and math.isfinite(b.low)
                and math.isfinite(b.close)
                and b.open > 0.0
                and b.high > 0.0
                and b.low > 0.0
                and b.close > 0.0
            )
        ]
        if not valid_bars:
            return
        ordered = sorted(valid_bars, key=lambda x: x.ts)
        # If live ticks already closed a bar before a delayed bootstrap retry,
        # rebuild the series from the merged chronological bar union so historical
        # candles are not silently dropped by ingest_closed_bar's monotonicity guard.
        if s.bars and ordered[0].ts < s.bars[-1].ts:
            prev_cur = (
                s.cur_ts,
                s.cur_o,
                s.cur_h,
                s.cur_l,
                s.cur_c,
                s.cur_v,
                s.cur_oi,
                s.cur_atp,
            )
            merged: dict[datetime, m.Bar] = {b.ts: b for b in s.bars}
            for b in ordered:
                merged[b.ts] = b
            s = _BarSeries(tf_min=tf_min, ema_fast_n=ema_fast, ema_slow_n=ema_slow)
            self._series[(instrument_key, tf_min)] = s
            ordered = [merged[ts] for ts in sorted(merged.keys())]
            if prev_cur[0] is not None and (
                not ordered or prev_cur[0] > ordered[-1].ts
            ):
                (
                    s.cur_ts,
                    s.cur_o,
                    s.cur_h,
                    s.cur_l,
                    s.cur_c,
                    s.cur_v,
                    s.cur_oi,
                    s.cur_atp,
                ) = prev_cur
        for b in ordered:
            if now is not None and b.ts > now:
                continue
            if now is not None and b.ts + timedelta(minutes=tf_min) > now:
                s.cur_ts = b.ts
                s.cur_o = b.open
                s.cur_h = b.high
                s.cur_l = b.low
                s.cur_c = b.close
                s.cur_v = max(0.0, float(b.volume))
                s.cur_oi = b.oi
                s.cur_atp = 0.0
                continue
            s.ingest_closed_bar(b)

    def _accept_tick_timestamp(self, quote: m.Quote, prev: m.Quote | None) -> bool:
        if prev is not None and quote.ts < prev.ts:
            pre_jump = self._prev_ts_before_jump.get(quote.instrument_key)
            if pre_jump is not None and pre_jump < quote.ts < prev.ts:
                self._prev_ts_before_jump.pop(quote.instrument_key, None)
                return True
            return False
        if (
            prev is not None
            and prev.ts.date() == quote.ts.date()
            and (quote.ts - prev.ts).total_seconds() > 300.0
            and not quote.is_snapshot
        ):
            self._prev_ts_before_jump[quote.instrument_key] = prev.ts
        else:
            self._prev_ts_before_jump.pop(quote.instrument_key, None)
        return True

    @staticmethod
    def _compute_tick_qty(
        quote: m.Quote, prev: m.Quote | None, same_session: bool
    ) -> tuple[int, bool]:
        if quote.is_snapshot or not same_session or prev is None:
            return 0, not quote.is_snapshot
        if quote.vtt > 0 and prev.vtt > 0:
            qty = max(0, quote.vtt - prev.vtt)
            return qty, qty > 0
        new_trade = not quote.ltt_ms or quote.ltt_ms > prev.ltt_ms
        return (quote.ltq if new_trade else 0), new_trade

    def on_tick(
        self, quote: m.Quote, timeframes: tuple[int, ...] = (1, 5, 15, 60)
    ) -> list[m.Bar]:
        """Updates live quote, microstructure tracker (preserving OFI/CVD on reconnect
        snapshots), and bar series.
        """
        if not math.isfinite(quote.ltp) or quote.ltp <= 0.0:
            return []
        clean_bid = quote.bid if (math.isfinite(quote.bid) and quote.bid >= 0.0) else 0.0
        clean_ask = quote.ask if (math.isfinite(quote.ask) and quote.ask >= 0.0) else 0.0
        if clean_bid != quote.bid or clean_ask != quote.ask:
            quote = replace(quote, bid=clean_bid, ask=clean_ask)
        future_skew = (clock.to_ist(quote.ts) - clock.now_ist()).total_seconds()
        if future_skew > 10.0:
            self.dropped_future_ticks += 1
            now_m = time.monotonic()
            if (now_m - self._last_future_tick_log_m) >= 60.0:
                self._last_future_tick_log_m = now_m
                log.warning(
                    "Dropped future-timestamped tick for %s (skew=+%.1fs, total=%d)",
                    quote.instrument_key,
                    future_skew,
                    self.dropped_future_ticks,
                )
            return []
        prev = self.quotes.get(quote.instrument_key)
        if not self._accept_tick_timestamp(quote, prev):
            self.dropped_ooo_ticks += 1
            return []
        self.quotes[quote.instrument_key] = quote
        same_session = prev is not None and prev.ts.date() == quote.ts.date()
        qty, new_trade = self._compute_tick_qty(quote, prev, same_session)

        # Preserve _MicroTracker OFI/CVD history across mid-session WS reconnect
        # snapshots;
        # only reset when starting a fresh trading date or first tick ever.
        tr = self._micro.get(quote.instrument_key)
        if tr is None or not same_session:
            tr = _MicroTracker(quote.instrument_key)
            self._micro[quote.instrument_key] = tr
        signed_qty_candidate = qty if (qty > 0 and quote.ltq > 0) else 0
        tr.on_tick(quote, signed_qty_candidate)
        if not new_trade:
            return []

        closed_bars: list[m.Bar] = []
        for tf in timeframes:
            k = (quote.instrument_key, tf)
            if k in self._series:
                c = self._series[k].update_from_tick(quote, qty)
                if c is not None:
                    closed_bars.append(c)
        return closed_bars

    def seed_snapshot(self, quote: m.Quote) -> bool:
        """Seeds initial/reconnect snapshot quote, session OHLC, ATP, OI, and IV
        baselines without mutating live intraday bars or firing bar closes.
        """
        if not math.isfinite(quote.ltp) or quote.ltp <= 0.0:
            return False
        clean_bid = quote.bid if (math.isfinite(quote.bid) and quote.bid >= 0.0) else 0.0
        clean_ask = quote.ask if (math.isfinite(quote.ask) and quote.ask >= 0.0) else 0.0
        if clean_bid != quote.bid or clean_ask != quote.ask:
            quote = replace(quote, bid=clean_bid, ask=clean_ask)
        future_skew = (clock.to_ist(quote.ts) - clock.now_ist()).total_seconds()
        if future_skew > 10.0:
            self.dropped_future_ticks += 1
            now_m = time.monotonic()
            if (now_m - self._last_future_tick_log_m) >= 60.0:
                self._last_future_tick_log_m = now_m
                log.warning(
                    "Dropped future-timestamped snapshot for %s (skew=+%.1fs, total=%d)",
                    quote.instrument_key,
                    future_skew,
                    self.dropped_future_ticks,
                )
            return False
        prev = self.quotes.get(quote.instrument_key)
        if not self._accept_tick_timestamp(quote, prev):
            self.dropped_ooo_ticks += 1
            return False
        self.quotes[quote.instrument_key] = quote
        same_session = prev is not None and prev.ts.date() == quote.ts.date()
        tr = self._micro.get(quote.instrument_key)
        if tr is None or not same_session:
            tr = _MicroTracker(quote.instrument_key)
            self._micro[quote.instrument_key] = tr
        tr.on_tick(quote, 0)
        self.seeded_snapshots += 1
        return True

    def flush_completed_bars(
        self, now: datetime, timeframes: tuple[int, ...] = (5, 15)
    ) -> list[m.Bar]:
        """Flushes all in-progress bars whose bucket end time <= now."""
        closed_bars: list[m.Bar] = []
        for (instrument_key, tf), series in list(self._series.items()):
            if tf not in timeframes:
                continue
            c = series.flush_completed_bar(instrument_key, now)
            if c is not None:
                closed_bars.append(c)
        return closed_bars

    def microstructure(
        self, instrument_key: str, now: datetime | None = None
    ) -> MicrostructureSnapshot:
        tr = self._micro.get(instrument_key)
        if tr is None:
            return MicrostructureSnapshot(instrument_key=instrument_key)
        return tr.snapshot(now=now)

    def last_trade_qty(self, instrument_key: str) -> int:
        """O(1) lookup of the latest tick's traded quantity without building a snapshot."""
        tr = self._micro.get(instrument_key)
        return int(tr.last_trade_qty) if tr is not None else 0

    def price_ago(
        self,
        instrument_key: str,
        seconds_ago: float,
        *,
        now: datetime | None = None,
        max_tolerance_sec: float | None = None,
    ) -> float | None:
        """Returns strictly observed price `seconds_ago` before `now` (from rolling
        15m tick buffer, falling back to 1m bars if present), or None if unavailable.
        """
        if not instrument_key or seconds_ago <= 0:
            return None
        tol = (
            float(max_tolerance_sec)
            if max_tolerance_sec is not None
            else min(60.0, max(20.0, float(seconds_ago) * 0.25))
        )
        ref_ts = now.timestamp() if now is not None else None
        tr = self._micro.get(instrument_key)
        if tr is not None:
            px = tr.price_ago(seconds_ago, ref_ts=ref_ts, max_tolerance_sec=tol)
            if px is not None:
                return px
        s1 = self._series.get((instrument_key, 1))
        if s1 is not None and s1.bars:
            anchor = (
                ref_ts
                if ref_ts is not None
                else (s1.bars[-1].ts.timestamp() + 60.0)
            )
            target = anchor - float(seconds_ago)
            bar_tol = max(tol, 60.0)
            best_px: float | None = None
            best_diff = float("inf")
            for b in s1.bars:
                if b.close <= 0:
                    continue
                diff = abs((b.ts.timestamp() + 60.0) - target)
                if diff < best_diff:
                    best_diff = diff
                    best_px = b.close
            if best_px is not None and best_diff <= bar_tol:
                return round(float(best_px), 4)
        return None

    def latest_quote(self, instrument_key: str) -> m.Quote | None:
        return self.quotes.get(instrument_key)

    def snapshot(
        self, instrument_key: str, tf_min: int, *, closed: bool = False
    ) -> IndicatorSnapshot:
        s = self._series.get((instrument_key, tf_min))
        pdh, pdl, d_close, d_ema20 = self._daily_levels.get(
            instrument_key, (0.0, 0.0, 0.0, 0.0)
        )
        q = self.quotes.get(instrument_key)
        live_atp = q.atp if (q is not None and q.atp > 0) else 0.0
        if closed:
            live_atp = s.last_closed_atp if s is not None else 0.0
        if s is None or not s.bars:
            return IndicatorSnapshot(
                instrument_key=instrument_key,
                timeframe_min=tf_min,
                vwap=live_atp,
                pdh=pdh,
                pdl=pdl,
                daily_close=d_close,
                daily_ema20=d_ema20,
            )
        last_bar = s.bars[-1]
        prev_bar = s.bars[-2] if len(s.bars) >= 2 else None
        return IndicatorSnapshot(
            instrument_key=instrument_key,
            timeframe_min=tf_min,
            last_bar=last_bar,
            prev_bar=prev_bar,
            vwap=live_atp if live_atp > 0 else s.vwap,
            prev_vwap=(
                s.prev_closed_atp
                if (closed and live_atp > 0 and s.prev_closed_atp > 0)
                else s.prev_vwap
            ),
            ema_fast=s.ema_fast,
            ema_slow=s.ema_slow,
            atr14=s.atr14,
            adx14=s.adx14,
            er_13=round(s.er_13, 4),
            prev_er_13=round(s.prev_er_13, 4),
            vol_ratio=s.vol_ratio,
            pdh=pdh,
            pdl=pdl,
            daily_ema20=d_ema20,
            daily_close=d_close,
            bars_count=len(s.bars),
        )


    def session_time_range(
        self,
        instrument_key: str,
        tf_min: int,
        cur_date: date,
        start_hhmm: int,
        end_hhmm: int,
        *,
        min_bars: int = 1,
    ) -> tuple[float, float, int]:
        """Returns (high, low, count) of closed bars on cur_date in [start_hhmm, end_hhmm)."""
        s = self._series.get((instrument_key, tf_min))
        if s is None or not s.bars:
            return 0.0, 0.0, 0
        window: list[m.Bar] = []
        for b in s.bars:
            if b.ts.date() != cur_date:
                continue
            hm = clock.hhmm(b.ts)
            if start_hhmm <= hm < end_hhmm:
                window.append(b)
        if len(window) < max(1, int(min_bars)):
            return 0.0, 0.0, len(window)
        return max(b.high for b in window), min(b.low for b in window), len(window)

    def recent_bars_stats(
        self,
        instrument_key: str,
        tf_min: int,
        lookback: int,
        *,
        skip_latest: int = 1,
        avg_range_n: int = 0,
    ) -> tuple[float, float, float]:
        """Returns (high, low, avg_range) over prior closed bars excluding skip_latest."""
        s = self._series.get((instrument_key, tf_min))
        skip = max(0, int(skip_latest))
        required = lookback + skip
        if s is None or lookback <= 0 or len(s.bars) < required:
            return 0.0, 0.0, 0.0
        bars = list(s.bars)
        window = bars[-lookback:] if skip == 0 else bars[-(lookback + skip) : -skip]
        rng_slice = (
            window[-int(avg_range_n) :]
            if (avg_range_n > 0 and avg_range_n < len(window))
            else window
        )
        avg_rng = sum(b.bar_range for b in rng_slice) / max(1, len(rng_slice))
        return max(b.high for b in window), min(b.low for b in window), avg_rng

    def session_open_price(self, instrument_key: str, tf_min: int = 15) -> float:
        quote = self.latest_quote(instrument_key)
        if quote is not None and quote.session_open > 0:
            return quote.session_open
        s = self._series.get((instrument_key, tf_min)) or self._series.get(
            (instrument_key, 5)
        )
        if s is None or not s.bars:
            return 0.0
        cur_day = quote.ts.date() if quote is not None else s.bars[-1].ts.date()
        for b in s.bars:
            if b.ts.date() == cur_day:
                return b.open
        return 0.0

    def session_high_low(
        self, instrument_key: str, tf_min: int = 5
    ) -> tuple[float, float]:
        quote = self.latest_quote(instrument_key)
        if quote is not None and quote.session_high > quote.session_low > 0:
            return float(quote.session_high), float(quote.session_low)
        s = self._series.get((instrument_key, tf_min)) or self._series.get(
            (instrument_key, 15)
        )
        if s is None or not s.bars:
            return 0.0, 0.0
        cur_day = quote.ts.date() if quote is not None else s.bars[-1].ts.date()
        day_bars = [b for b in s.bars if b.ts.date() == cur_day]
        if not day_bars:
            return 0.0, 0.0
        hi = max(b.high for b in day_bars)
        lo = min(b.low for b in day_bars)
        if quote is not None and quote.ltp > 0:
            hi = max(hi, quote.ltp)
            lo = min(lo, quote.ltp)
        return (hi, lo) if hi > lo > 0 else (0.0, 0.0)

    def intraday_change_pct(
        self, instrument_key: str, tf_min: int = 15
    ) -> float | None:
        q = self.quotes.get(instrument_key)
        s = self._series.get((instrument_key, tf_min)) or self._series.get(
            (instrument_key, 5)
        )
        ltp = (
            q.ltp
            if (q is not None and q.ltp > 0)
            else (s.bars[-1].close if (s is not None and s.bars) else 0.0)
        )
        if ltp <= 0:
            return None
        ref = self.session_open_price(instrument_key, tf_min)
        if ref <= 0:
            _, _, d_close, _ = self._daily_levels.get(
                instrument_key, (0.0, 0.0, 0.0, 0.0)
            )
            ref = d_close
        if ref <= 0:
            return None
        return round(((ltp - ref) / ref) * 100.0, 3)

    def _latest_ltp_for_rs(self, instrument_key: str, tf_min: int) -> float:
        q = self.quotes.get(instrument_key)
        if q is not None and q.ltp > 0:
            return q.ltp
        s = self._series.get((instrument_key, tf_min)) or self._series.get(
            (instrument_key, 5)
        )
        return s.bars[-1].close if (s is not None and s.bars) else 0.0

    def relative_strength_vs(
        self, instrument_key: str, bench_key: str = cfg.NIFTY_SPOT_KEY, tf_min: int = 15
    ) -> float | None:
        sym_ltp = self._latest_ltp_for_rs(instrument_key, tf_min)
        bench_ltp = self._latest_ltp_for_rs(bench_key, 15)
        if sym_ltp <= 0 or bench_ltp <= 0:
            return None
        sym_open = self.session_open_price(instrument_key, tf_min)
        bench_open = self.session_open_price(bench_key, 15)
        if sym_open > 0 and bench_open > 0:
            sym_ref, bench_ref = sym_open, bench_open
        else:
            _, _, sym_dc, _ = self._daily_levels.get(
                instrument_key, (0.0, 0.0, 0.0, 0.0)
            )
            _, _, bench_dc, _ = self._daily_levels.get(
                bench_key, (0.0, 0.0, 0.0, 0.0)
            )
            if sym_dc > 0 and bench_dc > 0:
                sym_ref, bench_ref = sym_dc, bench_dc
            else:
                return None
        sym_chg = ((sym_ltp - sym_ref) / sym_ref) * 100.0
        bench_chg = ((bench_ltp - bench_ref) / bench_ref) * 100.0
        return round(sym_chg - bench_chg, 3)

    def _aggregate_side_oi(
        self, contracts: list[m.Contract]
    ) -> tuple[list[int], int, int]:
        deltas: list[int] = []
        oi_cur = 0
        oi_prev = 0
        for c in contracts:
            ms = self.microstructure(c.instrument_key)
            q = self.latest_quote(c.instrument_key)
            oi_val = q.oi if (q is not None and q.oi > 0) else ms.oi
            if oi_val > 0:
                oi_cur += oi_val
                if ms.oi_delta_15m is not None:
                    deltas.append(ms.oi_delta_15m)
                    oi_prev += max(0, oi_val - ms.oi_delta_15m)
                else:
                    oi_prev += oi_val
        return deltas, oi_cur, oi_prev

    def option_band_oi_summary(
        self,
        ce_contracts: list[m.Contract],
        pe_contracts: list[m.Contract],
        underlying_ltp: float,
        side: m.Side,
    ) -> dict[str, float | None]:
        """Aggregates live 15m OI delta, PCR delta, and nearest OI wall across the
        subscribed option band.

        Strictly returns None for any metric lacking live OI data (zero fabricated
        values).
        """
        ce_deltas, ce_oi_cur, ce_oi_prev = self._aggregate_side_oi(ce_contracts)
        pe_deltas, pe_oi_cur, pe_oi_prev = self._aggregate_side_oi(pe_contracts)

        band_ce_d15: int | None = sum(ce_deltas) if ce_deltas else None
        band_pe_d15: int | None = sum(pe_deltas) if pe_deltas else None
        band_pcr_delta: float | None = None
        if (
            ce_oi_cur > 0
            and pe_oi_cur > 0
            and ce_oi_prev > 0
            and (ce_deltas or pe_deltas)
        ):
            pcr_cur = pe_oi_cur / float(ce_oi_cur)
            pcr_prev = pe_oi_prev / float(ce_oi_prev)
            band_pcr_delta = round(pcr_cur - pcr_prev, 4)

        wall_strike: float | None = None
        wall_oi: int | None = None
        if underlying_ltp > 0:
            if side == m.Side.CE:
                candidates = [c for c in ce_contracts if c.strike >= underlying_ltp]
            else:
                candidates = [c for c in pe_contracts if c.strike <= underlying_ltp]
            best_oi = 0
            for c in candidates:
                q = self.latest_quote(c.instrument_key)
                ms = self.microstructure(c.instrument_key)
                oi_val = q.oi if (q is not None and q.oi > 0) else ms.oi
                if oi_val > best_oi:
                    best_oi = oi_val
                    wall_strike = float(c.strike)
                    wall_oi = int(oi_val)

        return {
            "band_ce_oi_delta_15m": band_ce_d15,
            "band_pe_oi_delta_15m": band_pe_d15,
            "band_pcr_delta": band_pcr_delta,
            "oi_wall_ahead": wall_strike,
            "oi_wall_ahead_oi": wall_oi,
        }

    def option_positioning_snapshot(
        self,
        ce_contracts: list[m.Contract],
        pe_contracts: list[m.Contract],
        underlying_ltp: float = 0.0,
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Read-only CE/PE positioning aggregates for the dashboard's display-only
        Call/Put tape read (intraday 15m/5m & day premium change, matched-base OI
        buildup, band PCR, and quote freshness).

        Covers the same subscribed ATM band used by the strategy, but this method
        exists purely for UI telemetry: every metric is strictly observed and stays
        None when quotes/OI/delta windows are missing (zero fabrication). It must
        never feed strategy, execution, or logging decisions.
        """

        def _collect_side(contracts: list[m.Contract]) -> list[dict[str, Any]]:
            rows: list[dict[str, Any]] = []
            for c in contracts or []:
                q = self.latest_quote(c.instrument_key)
                ms = self.microstructure(c.instrument_key, now=now)
                oi = int(q.oi) if (q is not None and q.oi > 0) else int(ms.oi or 0)
                ltp = float(q.ltp) if (q is not None and q.ltp > 0) else 0.0
                cp = float(q.cp) if (q is not None and q.cp > 0) else 0.0
                ref_px = (
                    (float(q.bid) + float(q.ask)) * 0.5
                    if (q is not None and q.bid > 0 and q.ask >= q.bid)
                    else ltp
                )
                prem_chg = (
                    round(((ltp - cp) / cp) * 100.0, 2)
                    if (ltp > 0 and cp > 0)
                    else None
                )
                p5 = (
                    self.price_ago(
                        c.instrument_key, 300.0, now=now, max_tolerance_sec=90.0
                    )
                    if ref_px > 0
                    else None
                )
                p15 = (
                    self.price_ago(
                        c.instrument_key, 900.0, now=now, max_tolerance_sec=180.0
                    )
                    if ref_px > 0
                    else None
                )
                prem_chg_5m = (
                    round(((ref_px - p5) / p5) * 100.0, 2)
                    if (ref_px > 0 and p5 is not None and p5 > 0)
                    else None
                )
                prem_chg_15m = (
                    round(((ref_px - p15) / p15) * 100.0, 2)
                    if (ref_px > 0 and p15 is not None and p15 > 0)
                    else None
                )
                q_age_s: float | None = None
                if now is not None and q is not None and q.ts is not None:
                    q_age_s = round(max(0.0, (now - q.ts).total_seconds()), 1)
                rows.append(
                    {
                        "strike": float(c.strike),
                        "oi": oi,
                        "prem_chg": prem_chg,
                        "prem_chg_5m": prem_chg_5m,
                        "prem_chg_15m": prem_chg_15m,
                        "oi_d5": ms.oi_delta_5m,
                        "oi_d15": ms.oi_delta_15m,
                        "q_age_s": q_age_s,
                    }
                )
            return rows

        def _weighted_mean(rows: list[dict[str, Any]], key: str) -> float | None:
            weighted_num = 0.0
            weighted_den = 0.0
            simple: list[float] = []
            for r in rows:
                val = r.get(key)
                if val is None:
                    continue
                w = float(r["oi"]) if r["oi"] > 0 else 1.0
                weighted_num += float(val) * w
                weighted_den += w
                simple.append(float(val))
            if weighted_den > 0:
                return round(weighted_num / weighted_den, 2)
            if simple:
                return round(sum(simple) / len(simple), 2)
            return None

        def _summarize_side(
            rows: list[dict[str, Any]],
            preferred_strike: float | None,
        ) -> dict[str, Any]:
            atm_row: dict[str, Any] | None = None
            if preferred_strike is not None:
                for r in rows:
                    if r["strike"] == preferred_strike:
                        atm_row = r
                        break
            if atm_row is None and rows and underlying_ltp > 0:
                atm_row = min(rows, key=lambda r: abs(r["strike"] - underlying_ltp))
            atm_strike = atm_row["strike"] if atm_row is not None else None

            def _pick_prem(key: str) -> float | None:
                if atm_row is not None and atm_row.get(key) is not None:
                    return atm_row[key]
                return _weighted_mean(rows, key)

            oi_total = sum(int(r["oi"]) for r in rows)
            # Matched-base OI deltas: numerator and denominator strictly share
            # the same warmed subset of contracts (no partial-vs-full skew).
            d5_pairs = [
                (int(r["oi_d5"]), int(r["oi"]))
                for r in rows
                if r["oi_d5"] is not None and int(r["oi"]) > 0
            ]
            d15_pairs = [
                (int(r["oi_d15"]), int(r["oi"]))
                for r in rows
                if r["oi_d15"] is not None and int(r["oi"]) > 0
            ]
            # Previous OI implied by the 15m delta window (same convention as
            # option_band_oi_summary so unwarmed strikes stay constant).
            oi_prev15 = 0
            have_prev = False
            for r in rows:
                if r["oi_d15"] is not None:
                    oi_prev15 += max(0, int(r["oi"]) - int(r["oi_d15"]))
                    have_prev = True
                else:
                    oi_prev15 += int(r["oi"])
            ages = [float(r["q_age_s"]) for r in rows if r["q_age_s"] is not None]
            return {
                "contracts": len(rows),
                "atm_strike": atm_strike,
                "prem_chg": _pick_prem("prem_chg"),
                "prem_chg_5m": _pick_prem("prem_chg_5m"),
                "prem_chg_15m": _pick_prem("prem_chg_15m"),
                "oi": int(oi_total),
                "oi_d5": sum(d for d, _ in d5_pairs) if d5_pairs else None,
                "oi_d5_base": sum(b for _, b in d5_pairs) if d5_pairs else None,
                "oi_d5_n": len(d5_pairs),
                "oi_d15": sum(d for d, _ in d15_pairs) if d15_pairs else None,
                "oi_d15_base": sum(b for _, b in d15_pairs) if d15_pairs else None,
                "oi_d15_n": len(d15_pairs),
                "oi_prev15": int(oi_prev15) if have_prev else None,
                "latest_quote_age_s": min(ages) if ages else None,
            }

        ce_rows = _collect_side(ce_contracts)
        pe_rows = _collect_side(pe_contracts)

        # Prefer a matched strike present on BOTH CE and PE sides nearest spot
        # so premium comparisons stay apples-to-apples on moneyness/leverage.
        ce_by_s = {r["strike"]: r for r in ce_rows}
        pe_by_s = {r["strike"]: r for r in pe_rows}
        common = sorted(ce_by_s.keys() & pe_by_s.keys())
        matched_strike: float | None = None
        if common and underlying_ltp > 0:
            ranked = sorted(common, key=lambda s: abs(s - underlying_ltp))
            for key in ("prem_chg_15m", "prem_chg_5m", "prem_chg"):
                hit = next(
                    (
                        s
                        for s in ranked
                        if ce_by_s[s].get(key) is not None
                        and pe_by_s[s].get(key) is not None
                    ),
                    None,
                )
                if hit is not None:
                    matched_strike = hit
                    break
            if matched_strike is None:
                matched_strike = ranked[0]

        ce = _summarize_side(ce_rows, matched_strike)
        pe = _summarize_side(pe_rows, matched_strike)
        pcr: float | None = None
        pcr_delta: float | None = None
        if ce["oi"] > 0 and pe["oi"] > 0:
            pcr = round(pe["oi"] / float(ce["oi"]), 3)
        if (
            pcr is not None
            and ce["oi_prev15"]
            and pe["oi_prev15"]
            and ce["oi_prev15"] > 0
            and pe["oi_prev15"] > 0
            and (ce["oi_d15"] is not None or pe["oi_d15"] is not None)
        ):
            pcr_prev = pe["oi_prev15"] / float(ce["oi_prev15"])
            pcr_delta = round(pcr - pcr_prev, 4)

        q_ages = [
            a
            for a in (ce["latest_quote_age_s"], pe["latest_quote_age_s"])
            if a is not None
        ]
        return {
            "ce_prem_chg": ce["prem_chg"],
            "pe_prem_chg": pe["prem_chg"],
            "ce_prem_chg_5m": ce["prem_chg_5m"],
            "pe_prem_chg_5m": pe["prem_chg_5m"],
            "ce_prem_chg_15m": ce["prem_chg_15m"],
            "pe_prem_chg_15m": pe["prem_chg_15m"],
            "ce_atm_strike": ce["atm_strike"],
            "pe_atm_strike": pe["atm_strike"],
            "has_matched_strike": matched_strike is not None,
            "ce_oi": ce["oi"] or None,
            "pe_oi": pe["oi"] or None,
            "ce_oi_d5": ce["oi_d5"],
            "pe_oi_d5": pe["oi_d5"],
            "ce_oi_d5_base": ce["oi_d5_base"],
            "pe_oi_d5_base": pe["oi_d5_base"],
            "ce_oi_d5_n": ce["oi_d5_n"],
            "pe_oi_d5_n": pe["oi_d5_n"],
            "ce_oi_d15": ce["oi_d15"],
            "pe_oi_d15": pe["oi_d15"],
            "ce_oi_d15_base": ce["oi_d15_base"],
            "pe_oi_d15_base": pe["oi_d15_base"],
            "ce_oi_d15_n": ce["oi_d15_n"],
            "pe_oi_d15_n": pe["oi_d15_n"],
            "pcr": pcr,
            "pcr_delta_15m": pcr_delta,
            "latest_quote_age_s": min(q_ages) if q_ages else None,
            "ce_contracts": ce["contracts"],
            "pe_contracts": pe["contracts"],
        }
