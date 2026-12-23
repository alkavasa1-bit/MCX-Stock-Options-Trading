"""v4.4 Feed, MarketDataStore, Candle Fetcher, Broker API & Instrument Resolver Suite."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
import io
import json
import unittest
from unittest.mock import patch
import urllib.error

from core import clock
from core import models as m
from feed import candle_fetcher
from feed.instrument_resolver import InstrumentResolver, trading_days_between
from feed.market_data import (
    MarketDataStore,
    analyze_orderbook,
    classify_oi_regime,
)
from feed.upstox_broker_api import (
    BrokerForbiddenError,
    LiveDataUnavailableError,
    UpstoxBrokerAPI,
)
from feed.v3_feed import UpstoxV3FeedClient, _load_pb2_readonly


def _mk_quote(
    ikey: str = "MCX_FO|CRUDE_OPT",
    ltp: float = 100.0,
    bid: float = 99.5,
    ask: float = 100.5,
    bid_qty: int = 500,
    ask_qty: int = 500,
    vtt: int = 1000,
    oi: int = 5000,
    atp: float = 99.0,
    iv: float | None = 30.0,
    ts: datetime | None = None,
    ltt_ms: int = 0,
    is_snapshot: bool = False,
) -> m.Quote:
    t = ts or datetime(2026, 12, 22, 15, 0, 0, tzinfo=clock.IST)
    return m.Quote(
        instrument_key=ikey,
        ts=t,
        ltp=ltp,
        bid=bid,
        ask=ask,
        bid_depth=[m.DepthLevel(bid, bid_qty, 2)],
        ask_depth=[m.DepthLevel(ask, ask_qty, 2)],
        vtt=vtt,
        oi=oi,
        atp=atp,
        iv=iv,
        ltt_ms=ltt_ms or int(t.timestamp() * 1000),
        is_snapshot=is_snapshot,
    )


class TestV3FeedClient(unittest.TestCase):
    def test_live_dedup_still_advances_last_tick_ts(self) -> None:
        """Bug #1 regression: deduplicated live WS frames must still advance last_tick_ts."""
        pb2 = _load_pb2_readonly()
        q: asyncio.Queue = asyncio.Queue()
        client = UpstoxV3FeedClient(q)

        t1_ms = int(datetime(2026, 12, 22, 14, 0, 0, tzinfo=clock.IST).timestamp() * 1000)
        t2_ms = t1_ms + 3_000
        t3_ms = t1_ms + 9_000

        def _build_frame(ts_ms: int, feed_type: int) -> bytes:
            fr = pb2.FeedResponse()
            fr.type = feed_type
            fr.currentTs = ts_ms
            fd = fr.feeds["MCX_FO|12345"]
            ltpc = fd.fullFeed.marketFF.ltpc
            ltpc.ltp = 150.0
            ltpc.ltt = t1_ms
            ltpc.cp = 148.0
            return fr.SerializeToString()

        out1 = client.decode_protobuf_frame(_build_frame(t1_ms, pb2.live_feed))
        self.assertEqual(len(out1), 1)
        self.assertIsNotNone(client.last_tick_ts)
        first_ts = client.last_tick_ts

        out2 = client.decode_protobuf_frame(_build_frame(t2_ms, pb2.live_feed))
        self.assertEqual(len(out2), 0)
        self.assertEqual(client.deduped_quotes, 1)
        self.assertIsNotNone(client.last_tick_ts)
        self.assertGreater(client.last_tick_ts, first_ts)

        out3 = client.decode_protobuf_frame(_build_frame(t3_ms, pb2.live_feed))
        self.assertEqual(len(out3), 1)
        self.assertFalse(out3[0].is_snapshot)

    def test_snapshot_to_live_identical_quote_not_deduped(self) -> None:
        """Snapshot-Lock Dedup regression: first live_feed matching initial snapshot must emit."""
        pb2 = _load_pb2_readonly()
        q: asyncio.Queue = asyncio.Queue()
        client = UpstoxV3FeedClient(q)

        t1_ms = int(datetime(2026, 12, 22, 14, 0, 0, tzinfo=clock.IST).timestamp() * 1000)
        t2_ms = t1_ms + 2_000

        def _build_frame(ts_ms: int, feed_type: int) -> bytes:
            fr = pb2.FeedResponse()
            fr.type = feed_type
            fr.currentTs = ts_ms
            fd = fr.feeds["MCX_FO|55555"]
            ltpc = fd.fullFeed.marketFF.ltpc
            ltpc.ltp = 200.0
            ltpc.ltt = t1_ms
            ltpc.cp = 198.0
            return fr.SerializeToString()

        snap_out = client.decode_protobuf_frame(_build_frame(t1_ms, pb2.initial_feed))
        self.assertEqual(len(snap_out), 1)
        self.assertTrue(snap_out[0].is_snapshot)

        live_out = client.decode_protobuf_frame(_build_frame(t2_ms, pb2.live_feed))
        self.assertEqual(len(live_out), 1)
        self.assertFalse(live_out[0].is_snapshot)

    def test_market_info_segment_status_callback(self) -> None:
        pb2 = _load_pb2_readonly()
        q: asyncio.Queue = asyncio.Queue()
        captured: list[dict[str, str]] = []
        client = UpstoxV3FeedClient(q, on_market_info=lambda segs, _ts: captured.append(dict(segs)))

        fr = pb2.FeedResponse()
        fr.type = pb2.market_info
        fr.currentTs = int(datetime(2026, 12, 22, 10, 0, 0, tzinfo=clock.IST).timestamp() * 1000)
        fr.marketInfo.segmentStatus["NSE_EQ"] = "NORMAL_OPEN"
        fr.marketInfo.segmentStatus["MCX_FO"] = "NORMAL_OPEN"
        out = client.decode_protobuf_frame(fr.SerializeToString())
        self.assertEqual(out, [])
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]["NSE_EQ"], "NORMAL_OPEN")
        self.assertEqual(client.segment_status["MCX_FO"], "NORMAL_OPEN")

    def test_stale_ltt_clamps_rolled_back_atp_and_cp(self) -> None:
        """Out-of-order ltt_ms rollback must preserve previous atp and cp instead of reverting."""
        pb2 = _load_pb2_readonly()
        q: asyncio.Queue = asyncio.Queue()
        client = UpstoxV3FeedClient(q)

        t1_ms = int(datetime(2026, 12, 22, 10, 5, 0, tzinfo=clock.IST).timestamp() * 1000)
        t2_ms = t1_ms + 2000
        older_ltt_ms = t1_ms - 60_000

        fr1 = pb2.FeedResponse()
        fr1.type = pb2.live_feed
        fr1.currentTs = t1_ms
        fd1 = fr1.feeds["NSE_FO|99999"]
        fd1.fullFeed.marketFF.ltpc.ltp = 55.0
        fd1.fullFeed.marketFF.ltpc.ltt = t1_ms
        fd1.fullFeed.marketFF.ltpc.cp = 54.0
        fd1.fullFeed.marketFF.atp = 53.5
        out1 = client.decode_protobuf_frame(fr1.SerializeToString())
        self.assertEqual(len(out1), 1)

        # Frame 2 has newer frame_ts, changed OI, but rolled-back ltt_ms and bogus atp=40.0
        fr2 = pb2.FeedResponse()
        fr2.type = pb2.live_feed
        fr2.currentTs = t2_ms
        fd2 = fr2.feeds["NSE_FO|99999"]
        fd2.fullFeed.marketFF.ltpc.ltp = 45.0
        fd2.fullFeed.marketFF.ltpc.ltt = older_ltt_ms
        fd2.fullFeed.marketFF.ltpc.cp = 40.0
        fd2.fullFeed.marketFF.atp = 40.0
        fd2.fullFeed.marketFF.oi = 9999
        out2 = client.decode_protobuf_frame(fr2.SerializeToString())
        self.assertEqual(len(out2), 1)
        self.assertEqual(out2[0].ltp, 55.0)
        self.assertEqual(out2[0].atp, 53.5)
        self.assertEqual(out2[0].cp, 54.0)

    def test_priority_key_retention_under_subscription_cap(self) -> None:
        q: asyncio.Queue = asyncio.Queue()
        prio = {"MCX_FO|PRIO_1", "MCX_FO|PRIO_2"}
        client = UpstoxV3FeedClient(q, priority_keys_fn=lambda: set(prio))
        client._max_subscriptions = 5
        keys = [f"NSE_FO|K{i}" for i in range(10)] + list(prio)
        asyncio.run(client.subscribe(keys, mode="full"))
        self.assertLessEqual(len(client._subscribed), 5)
        self.assertTrue(prio.issubset(client._subscribed))


class TestMarketDataStore(unittest.TestCase):
    def test_seed_snapshot_does_not_inflate_ticks_seen_or_ofi_ready(self) -> None:
        """Bug #4 regression: reconnect snapshots must never falsely warm ticks_seen or ofi_ready."""
        md = MarketDataStore()
        t0 = datetime(2026, 12, 22, 14, 0, 0, tzinfo=clock.IST)
        for i in range(5):
            snap_q = _mk_quote(
                ltp=100.0 + i * 0.1,
                ts=t0 + timedelta(seconds=i),
                is_snapshot=True,
            )
            self.assertTrue(md.seed_snapshot(snap_q))

        ms = md.microstructure("MCX_FO|CRUDE_OPT", now=t0 + timedelta(seconds=6))
        self.assertEqual(ms.ticks_seen, 0)
        self.assertFalse(ms.ofi_ready)

    def test_ofi_wall_clock_pruning_and_ready_lifecycle(self) -> None:
        md = MarketDataStore()
        t0 = datetime(2026, 12, 22, 14, 0, 0, tzinfo=clock.IST)
        for i in range(20):
            q = _mk_quote(
                ltp=100.0 + i * 0.2,
                bid=99.5 + i * 0.2,
                ask=100.5 + i * 0.2,
                bid_qty=500 + i * 20,
                ask_qty=500,
                vtt=1000 + i * 10,
                ts=t0 + timedelta(seconds=i),
            )
            md.on_tick(q)
        ms_warm = md.microstructure("MCX_FO|CRUDE_OPT", now=t0 + timedelta(seconds=21))
        self.assertEqual(ms_warm.ticks_seen, 20)
        self.assertTrue(ms_warm.ofi_ready)

        ms_stale = md.microstructure("MCX_FO|CRUDE_OPT", now=t0 + timedelta(seconds=200))
        self.assertEqual(ms_stale.ofi_60s, 0.0)
        self.assertFalse(ms_stale.ofi_ready)

    def test_flush_completed_bars_and_ooo_future_drop(self) -> None:
        md = MarketDataStore()
        md.ensure_series("MCX_FO|FUT", 5)
        t0 = datetime(2026, 12, 22, 14, 0, 10, tzinfo=clock.IST)
        md.on_tick(_mk_quote(ikey="MCX_FO|FUT", ltp=6000.0, vtt=100, ts=t0))
        md.on_tick(_mk_quote(ikey="MCX_FO|FUT", ltp=6010.0, vtt=250, ts=t0 + timedelta(seconds=40)))

        md.on_tick(_mk_quote(ikey="MCX_FO|FUT", ltp=5990.0, vtt=300, ts=t0 - timedelta(seconds=30)))
        self.assertEqual(md.latest_quote("MCX_FO|FUT").ltp, 6010.0)

        flushed = md.flush_completed_bars(
            datetime(2026, 12, 22, 14, 5, 2, tzinfo=clock.IST),
            timeframes=(5,),
        )
        self.assertEqual(len(flushed), 1)
        self.assertEqual(flushed[0].instrument_key, "MCX_FO|FUT")
        self.assertEqual(flushed[0].close, 6010.0)

    def test_orderbook_flow_and_oi_regime(self) -> None:
        q_evap = _mk_quote(bid_qty=100, ask_qty=500)
        ob = analyze_orderbook(q_evap, evap_ratio=0.40)
        self.assertTrue(ob.has_depth)
        self.assertTrue(ob.is_evaporating_bid)

        self.assertEqual(classify_oi_regime(5.0, 200), "LONG_BUILDUP")
        self.assertEqual(classify_oi_regime(-5.0, 200), "SHORT_BUILDUP")
        self.assertEqual(classify_oi_regime(5.0, -200), "SHORT_COVERING")
        self.assertEqual(classify_oi_regime(-5.0, -200), "LONG_UNWINDING")

    def test_vol_ratio_uses_tod_baseline_when_available_and_local_fallback(self) -> None:
        """True TOD median baseline must prevent dead-tape local inflation; falls back to local when <2 TOD samples."""
        md = MarketDataStore()
        ser = md.ensure_series("MCX_FO|FUT", 5)
        for day_offset in (2, 1):
            base = datetime(2026, 12, 22 - day_offset, 14, 0, 0, tzinfo=clock.IST)
            ser.ingest_closed_bar(m.Bar("MCX_FO|FUT", 5, base, 6000, 6010, 5995, 6005, 8000))
        today = datetime(2026, 12, 22, 13, 30, 0, tzinfo=clock.IST)
        for i in range(6):
            ser.ingest_closed_bar(
                m.Bar("MCX_FO|FUT", 5, today + timedelta(minutes=5 * i), 6000, 6005, 5998, 6002, 500)
            )
        ser.ingest_closed_bar(
            m.Bar("MCX_FO|FUT", 5, datetime(2026, 12, 22, 14, 0, 0, tzinfo=clock.IST), 6002, 6020, 6001, 6018, 1000)
        )
        # With 2 prior-day 14:00 TOD samples of 8000, vol=1000 is 0.125x TOD (not inflated to 2.0x)
        self.assertAlmostEqual(ser.vol_ratio, 0.125, places=3)

        # At 14:30 (outside +/-15m of prior-day 14:00 TOD samples), falls back to local median baseline
        ser.ingest_closed_bar(
            m.Bar("MCX_FO|FUT", 5, datetime(2026, 12, 22, 14, 30, 0, tzinfo=clock.IST), 6018, 6030, 6015, 6028, 1000)
        )
        self.assertAlmostEqual(ser.vol_ratio, 2.0, places=2)

    def test_stale_ltt_tick_does_not_open_expired_bucket(self) -> None:
        """A tick whose trade_ts is in an already-elapsed bucket must not open a stale cur_ts."""
        md = MarketDataStore()
        ser = md.ensure_series("MCX_FO|FUT", 5)
        now = datetime(2026, 12, 22, 14, 10, 5, tzinfo=clock.IST)
        old_ltt_ms = int(datetime(2026, 12, 22, 14, 4, 50, tzinfo=clock.IST).timestamp() * 1000)
        q = _mk_quote(ikey="MCX_FO|FUT", ltp=6000.0, vtt=100, ts=now, ltt_ms=old_ltt_ms)
        self.assertIsNone(ser.update_from_tick(q, 10))
        self.assertIsNone(ser.cur_ts)

    def test_closed_snapshot_prev_vwap_uses_prev_closed_atp_parity(self) -> None:
        """Closed snapshot vwap and prev_vwap must both come from exchange ATP series."""
        md = MarketDataStore()
        md.ensure_series("MCX_FO|FUT", 5)
        t1 = datetime(2026, 12, 22, 14, 0, 10, tzinfo=clock.IST)
        t2 = datetime(2026, 12, 22, 14, 5, 10, tzinfo=clock.IST)
        t3 = datetime(2026, 12, 22, 14, 10, 10, tzinfo=clock.IST)
        md.on_tick(_mk_quote(ikey="MCX_FO|FUT", ltp=6000.0, atp=5990.0, vtt=100, ts=t1))
        md.on_tick(_mk_quote(ikey="MCX_FO|FUT", ltp=6005.0, atp=5995.0, vtt=200, ts=t2))
        md.on_tick(_mk_quote(ikey="MCX_FO|FUT", ltp=6010.0, atp=6002.0, vtt=300, ts=t3))
        snap = md.snapshot("MCX_FO|FUT", 5, closed=True)
        self.assertAlmostEqual(snap.vwap, 5995.0, places=2)
        self.assertAlmostEqual(snap.prev_vwap, 5990.0, places=2)


class TestBrokerApiCandleFetcherAndResolver(unittest.TestCase):
    def test_broker_api_403_423_and_zero_fallback_retry(self) -> None:
        def _opener_403(_req, _timeout):
            raise urllib.error.HTTPError("", 403, "Forbidden", {}, io.BytesIO(b"denied"))

        api_403 = UpstoxBrokerAPI(
            host="mock-host",
            token_provider=lambda: "tok",
            http_opener=_opener_403,
            sleep_fn=lambda _s: None,
        )
        with self.assertRaises(BrokerForbiddenError):
            api_403.get_market_status("NSE")

        # HTTP 423 on V3 funds returns structured maintenance_window=True payload
        def _opener_423(_req, _timeout):
            raise urllib.error.HTTPError("", 423, "Locked", {}, io.BytesIO(b"maint"))

        api_423 = UpstoxBrokerAPI(
            host="mock-host",
            token_provider=lambda: "tok",
            http_opener=_opener_423,
            sleep_fn=lambda _s: None,
        )
        res_423 = api_423.get_funds_and_margin(
            now=datetime(2026, 12, 22, 12, 0, 0, tzinfo=clock.IST)
        )
        self.assertFalse(res_423["ok"])
        self.assertTrue(res_423["maintenance_window"])
        self.assertEqual(res_423["http_status"], 423)

        # Option greek zero-fallback retry raises LiveDataUnavailableError
        api_retry = UpstoxBrokerAPI(
            host="mock-host",
            token_provider=lambda: "tok",
            max_retries=2,
            http_opener=_opener_423,
            sleep_fn=lambda _s: None,
        )
        with self.assertRaises(LiveDataUnavailableError):
            api_retry.get_option_greek(["MCX_FO|12345"])

    def test_fetch_v3_candles_skips_intraday_for_days_unit(self) -> None:
        called_urls: list[str] = []

        class _FakeResp:
            def __init__(self, body: bytes) -> None:
                self._body = body

            def read(self) -> bytes:
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        def _fake_urlopen(req, **_kwargs):
            called_urls.append(req.full_url)
            payload = {
                "status": "success",
                "data": {
                    "candles": [
                        ["2026-12-21T00:00:00+05:30", 100.0, 105.0, 99.0, 104.0, 5000, 1000]
                    ]
                },
            }
            return _FakeResp(json.dumps(payload).encode("utf-8"))

        with patch.object(candle_fetcher, "read_access_token_readonly", return_value="tok"), patch.object(
            candle_fetcher, "https_urlopen", side_effect=_fake_urlopen
        ):
            bars = candle_fetcher.fetch_v3_candles("NSE_EQ|INE002A01018", "days", "1", days_back=5)

        self.assertEqual(len(bars), 1)
        self.assertTrue(all("/intraday/" not in u for u in called_urls))

    def test_trading_days_between_and_resolver_instantiation(self) -> None:
        td = trading_days_between(date(2026, 12, 21), date(2026, 12, 25), holidays=set())
        self.assertEqual(td, 4)
        td_hol = trading_days_between(
            date(2026, 12, 21), date(2026, 12, 25), holidays={date(2026, 12, 25)}
        )
        self.assertEqual(td_hol, 3)
        res = InstrumentResolver()
        self.assertIsNotNone(res)


if __name__ == "__main__":
    unittest.main()
