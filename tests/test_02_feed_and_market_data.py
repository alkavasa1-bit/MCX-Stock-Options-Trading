"""v4.7 Feed, MarketDataStore, Candle Fetcher, Broker API & Instrument Resolver Suite."""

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
from feed.market_data import MarketDataStore, analyze_orderbook, classify_oi_regime
from feed.upstox_broker_api import (
    BrokerForbiddenError,
    LiveDataUnavailableError,
    UpstoxBrokerAPI,
)
from feed.v3_feed import UpstoxV3FeedClient, _load_pb2_readonly
from tests._helpers import mk_quote


class TestV3FeedClient(unittest.TestCase):
    def test_dedup_snapshot_transition_and_last_tick_ts(self) -> None:
        """Snapshot->live identical quote emits; live dedup still advances last_tick_ts."""
        pb2 = _load_pb2_readonly()
        client = UpstoxV3FeedClient(asyncio.Queue())
        t1_ms = int(datetime(2026, 12, 22, 14, 0, 0, tzinfo=clock.IST).timestamp() * 1000)

        def _frame(ts_ms: int, ftype: int) -> bytes:
            fr = pb2.FeedResponse()
            fr.type = ftype
            fr.currentTs = ts_ms
            ltpc = fr.feeds["MCX_FO|12345"].fullFeed.marketFF.ltpc
            ltpc.ltp, ltpc.ltt, ltpc.cp = 150.0, t1_ms, 148.0
            return fr.SerializeToString()

        snap = client.decode_protobuf_frame(_frame(t1_ms, pb2.initial_feed))
        self.assertEqual(len(snap), 1)
        self.assertTrue(snap[0].is_snapshot)

        # First live_feed identical to snapshot must emit
        live1 = client.decode_protobuf_frame(_frame(t1_ms + 2_000, pb2.live_feed))
        self.assertEqual(len(live1), 1)
        self.assertFalse(live1[0].is_snapshot)
        ts_after_live1 = client.last_tick_ts

        # Immediate duplicate live_feed is deduped, yet last_tick_ts still advances
        live2 = client.decode_protobuf_frame(_frame(t1_ms + 4_000, pb2.live_feed))
        self.assertEqual(live2, [])
        self.assertEqual(client.deduped_quotes, 1)
        self.assertGreater(client.last_tick_ts, ts_after_live1)

        # Past dedup window emits again
        live3 = client.decode_protobuf_frame(_frame(t1_ms + 11_000, pb2.live_feed))
        self.assertEqual(len(live3), 1)

    def test_market_info_and_stale_ltt_clamping_and_zero_delta(self) -> None:
        pb2 = _load_pb2_readonly()
        captured: list[dict[str, str]] = []
        client = UpstoxV3FeedClient(
            asyncio.Queue(), on_market_info=lambda segs, _ts: captured.append(dict(segs))
        )
        t1_ms = int(datetime(2026, 12, 22, 10, 5, 0, tzinfo=clock.IST).timestamp() * 1000)

        # market_info callback
        mi = pb2.FeedResponse()
        mi.type, mi.currentTs = pb2.market_info, t1_ms
        mi.marketInfo.segmentStatus["NSE_EQ"] = "NORMAL_OPEN"
        mi.marketInfo.segmentStatus["MCX_FO"] = "NORMAL_OPEN"
        self.assertEqual(client.decode_protobuf_frame(mi.SerializeToString()), [])
        self.assertEqual(captured[0]["MCX_FO"], "NORMAL_OPEN")

        # Valid frame with unset proto3 delta=0.0 -> decoded as None
        fr1 = pb2.FeedResponse()
        fr1.type, fr1.currentTs = pb2.live_feed, t1_ms
        mff1 = fr1.feeds["NSE_FO|99999"].fullFeed.marketFF
        mff1.ltpc.ltp, mff1.ltpc.ltt, mff1.ltpc.cp, mff1.atp = 55.0, t1_ms, 54.0, 53.5
        mff1.optionGreeks.delta, mff1.optionGreeks.theta = 0.0, -1.2
        out1 = client.decode_protobuf_frame(fr1.SerializeToString())
        self.assertIsNone(out1[0].delta)
        self.assertAlmostEqual(out1[0].theta, -1.2, places=2)

        # Rolled-back ltt_ms clamps ltp/atp/cp to previous values
        fr2 = pb2.FeedResponse()
        fr2.type, fr2.currentTs = pb2.live_feed, t1_ms + 2_000
        mff2 = fr2.feeds["NSE_FO|99999"].fullFeed.marketFF
        mff2.ltpc.ltp, mff2.ltpc.ltt, mff2.ltpc.cp, mff2.atp = 45.0, t1_ms - 60_000, 40.0, 40.0
        mff2.oi = 9999
        out2 = client.decode_protobuf_frame(fr2.SerializeToString())
        self.assertEqual((out2[0].ltp, out2[0].atp, out2[0].cp), (55.0, 53.5, 54.0))

    def test_priority_key_retention_under_subscription_cap(self) -> None:
        prio = {"MCX_FO|PRIO_1", "MCX_FO|PRIO_2"}
        client = UpstoxV3FeedClient(asyncio.Queue(), priority_keys_fn=lambda: set(prio))
        client._max_subscriptions = 5
        asyncio.run(client.subscribe([f"NSE_FO|K{i}" for i in range(10)] + list(prio), mode="full"))
        self.assertLessEqual(len(client._subscribed), 5)
        self.assertTrue(prio.issubset(client._subscribed))


class TestMarketDataStore(unittest.TestCase):
    def test_snapshot_seed_and_ofi_lifecycle(self) -> None:
        md = MarketDataStore()
        t0 = datetime(2026, 12, 22, 14, 0, 0, tzinfo=clock.IST)
        for i in range(5):
            self.assertTrue(
                md.seed_snapshot(mk_quote(ltp=100.0 + i * 0.1, ts=t0 + timedelta(seconds=i), is_snapshot=True))
            )
        ms0 = md.microstructure("MCX_FO|CRUDE_OPT", now=t0 + timedelta(seconds=6))
        self.assertEqual(ms0.ticks_seen, 0)
        self.assertFalse(ms0.ofi_ready)

        for i in range(20):
            md.on_tick(
                mk_quote(
                    ltp=100.0 + i * 0.2,
                    bid=99.5 + i * 0.2,
                    ask=100.5 + i * 0.2,
                    bid_qty=500 + i * 20,
                    ask_qty=500,
                    vtt=1000 + i * 10,
                    ts=t0 + timedelta(seconds=10 + i),
                )
            )
        ms_warm = md.microstructure("MCX_FO|CRUDE_OPT", now=t0 + timedelta(seconds=31))
        self.assertEqual(ms_warm.ticks_seen, 20)
        self.assertTrue(ms_warm.ofi_ready)

        ms_stale = md.microstructure("MCX_FO|CRUDE_OPT", now=t0 + timedelta(seconds=220))
        self.assertEqual(ms_stale.ofi_60s, 0.0)
        self.assertFalse(ms_stale.ofi_ready)

    def test_bars_flush_ooo_drop_stale_ltt_and_closed_atp_parity(self) -> None:
        md = MarketDataStore()
        ser = md.ensure_series("MCX_FO|FUT", 5)
        t1 = datetime(2026, 12, 22, 14, 0, 10, tzinfo=clock.IST)
        t2 = datetime(2026, 12, 22, 14, 5, 10, tzinfo=clock.IST)
        t3 = datetime(2026, 12, 22, 14, 10, 10, tzinfo=clock.IST)

        # Stale ltt_ms in an already-elapsed bucket must not open cur_ts
        old_ltt = int(datetime(2026, 12, 22, 13, 54, 50, tzinfo=clock.IST).timestamp() * 1000)
        self.assertIsNone(ser.update_from_tick(mk_quote("MCX_FO|FUT", 6000.0, ts=t1, ltt_ms=old_ltt), 10))
        self.assertIsNone(ser.cur_ts)

        md.on_tick(mk_quote("MCX_FO|FUT", 6000.0, atp=5990.0, vtt=100, ts=t1))
        md.on_tick(mk_quote("MCX_FO|FUT", 6010.0, atp=5992.0, vtt=200, ts=t1 + timedelta(seconds=30)))
        # Out-of-order past tick is dropped
        md.on_tick(mk_quote("MCX_FO|FUT", 5980.0, atp=5985.0, vtt=250, ts=t1 - timedelta(seconds=5)))
        self.assertEqual(md.latest_quote("MCX_FO|FUT").ltp, 6010.0)

        md.on_tick(mk_quote("MCX_FO|FUT", 6015.0, atp=5995.0, vtt=300, ts=t2))
        md.on_tick(mk_quote("MCX_FO|FUT", 6020.0, atp=6002.0, vtt=400, ts=t3))
        snap = md.snapshot("MCX_FO|FUT", 5, closed=True)
        self.assertAlmostEqual(snap.vwap, 5995.0, places=2)
        self.assertAlmostEqual(snap.prev_vwap, 5992.0, places=2)

        flushed = md.flush_completed_bars(t3 + timedelta(minutes=5, seconds=2), timeframes=(5,))
        self.assertEqual(len(flushed), 1)
        self.assertEqual(flushed[0].close, 6020.0)

    def test_orderbook_flow_oi_regime_and_tod_vol_ratio(self) -> None:
        ob = analyze_orderbook(mk_quote(bid_qty=100, ask_qty=500), evap_ratio=0.40)
        self.assertTrue(ob.has_depth and ob.is_evaporating_bid)
        self.assertEqual(classify_oi_regime(5.0, 200), "LONG_BUILDUP")
        self.assertEqual(classify_oi_regime(-5.0, 200), "SHORT_BUILDUP")
        self.assertEqual(classify_oi_regime(5.0, -200), "SHORT_COVERING")
        self.assertEqual(classify_oi_regime(-5.0, -200), "LONG_UNWINDING")

        md = MarketDataStore()
        ser = md.ensure_series("MCX_FO|FUT", 5)
        for day_off in (2, 1):
            base = datetime(2026, 12, 22 - day_off, 14, 0, 0, tzinfo=clock.IST)
            ser.ingest_closed_bar(m.Bar("MCX_FO|FUT", 5, base, 6000, 6010, 5995, 6005, 8000))
        today = datetime(2026, 12, 22, 13, 30, 0, tzinfo=clock.IST)
        for i in range(6):
            ser.ingest_closed_bar(m.Bar("MCX_FO|FUT", 5, today + timedelta(minutes=5 * i), 6000, 6005, 5998, 6002, 500))
        ser.ingest_closed_bar(m.Bar("MCX_FO|FUT", 5, datetime(2026, 12, 22, 14, 0, 0, tzinfo=clock.IST), 6002, 6020, 6001, 6018, 1000))
        self.assertAlmostEqual(ser.vol_ratio, 0.125, places=3)  # 1000 / 8000 TOD median
        ser.ingest_closed_bar(m.Bar("MCX_FO|FUT", 5, datetime(2026, 12, 22, 14, 30, 0, tzinfo=clock.IST), 6018, 6030, 6015, 6028, 1000))
        self.assertAlmostEqual(ser.vol_ratio, 2.0, places=2)  # local fallback

        # price_ago stamps mid-price with live quote ts (not stale ltt_ms)
        t_live = datetime(2026, 12, 22, 14, 5, 0, tzinfo=clock.IST)
        old_ltt = int((t_live - timedelta(seconds=55)).timestamp() * 1000)
        md.on_tick(mk_quote("MCX_FO|OPT_PX", 100.0, 99.0, 101.0, ts=t_live - timedelta(minutes=5)))
        md.on_tick(mk_quote("MCX_FO|OPT_PX", 100.0, 109.0, 111.0, ts=t_live, ltt_ms=old_ltt))
        self.assertAlmostEqual(md.price_ago("MCX_FO|OPT_PX", 300.0, now=t_live), 100.0, places=2)


class TestBrokerApiCandleFetcherAndResolver(unittest.TestCase):
    def test_broker_api_403_423_brokerage_and_retry(self) -> None:
        def _err(code: int):
            def _opener(_req, _timeout):
                raise urllib.error.HTTPError("", code, "Err", {}, io.BytesIO(b"err"))
            return _opener

        api_403 = UpstoxBrokerAPI(host="mock", token_provider=lambda: "tok", http_opener=_err(403), sleep_fn=lambda _: None)
        with self.assertRaises(BrokerForbiddenError):
            api_403.get_market_status("NSE")
        with self.assertRaises(BrokerForbiddenError):
            api_403.get_brokerage(instrument_token="MCX_FO|123", quantity=2, product="I", transaction_type="BUY", price=150.0)

        api_423 = UpstoxBrokerAPI(host="mock", token_provider=lambda: "tok", max_retries=2, http_opener=_err(423), sleep_fn=lambda _: None)
        res_423 = api_423.get_funds_and_margin(now=datetime(2026, 12, 22, 12, 0, tzinfo=clock.IST))
        self.assertFalse(res_423["ok"])
        self.assertTrue(res_423["maintenance_window"])
        with self.assertRaises(LiveDataUnavailableError):
            api_423.get_option_greek(["MCX_FO|12345"])

        # Brokerage validation + single transient retry
        calls = {"n": 0}

        def _retry_opener(_req, _timeout):
            calls["n"] += 1
            if calls["n"] == 1:
                raise TimeoutError("transient")
            return {"status": "success", "data": {"charges": {"total": 42.75}}}

        api_brk = UpstoxBrokerAPI(token_provider=lambda: "tok", http_opener=_retry_opener, sleep_fn=lambda _: None)
        with self.assertRaises(ValueError):
            api_brk.get_brokerage(instrument_token="MCX_FO|123", quantity=0, product="I", transaction_type="BUY", price=100.0)
        with self.assertRaises(ValueError):
            api_brk.get_brokerage(instrument_token="MCX_FO|123", quantity=1, product="I", transaction_type="HOLD", price=100.0)
        resp = api_brk.get_brokerage(instrument_token="MCX_FO|123", quantity=2, product="I", transaction_type="BUY", price=150.0)
        self.assertEqual(calls["n"], 2)
        self.assertAlmostEqual(resp["data"]["charges"]["total"], 42.75, places=2)

    def test_fetch_v3_candles_skips_intraday_for_days_unit(self) -> None:
        called_urls: list[str] = []

        class _Resp:
            def read(self) -> bytes:
                return json.dumps({
                    "status": "success",
                    "data": {"candles": [["2026-12-21T00:00:00+05:30", 100.0, 105.0, 99.0, 104.0, 5000, 1000]]},
                }).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        def _urlopen(req, **_kw):
            called_urls.append(req.full_url)
            return _Resp()

        with patch.object(candle_fetcher, "read_access_token_readonly", return_value="tok"), patch.object(
            candle_fetcher, "https_urlopen", side_effect=_urlopen
        ):
            bars = candle_fetcher.fetch_v3_candles("NSE_EQ|INE002A01018", "days", "1", days_back=5)
        self.assertEqual(len(bars), 1)
        self.assertTrue(all("/intraday/" not in u for u in called_urls))

    def test_trading_days_and_aligned_mcx_expiry(self) -> None:
        self.assertEqual(trading_days_between(date(2026, 12, 21), date(2026, 12, 25), holidays=set()), 4)
        self.assertEqual(trading_days_between(date(2026, 12, 21), date(2026, 12, 25), holidays={date(2026, 12, 25)}), 3)

        res = InstrumentResolver()
        res._futures_by_sym["CRUDEOIL"] = [
            (date(2026, 12, 23), "MCX_FO|FUT_DEC", "CRUDEOIL23DECFUT", 100, 1.0),
            (date(2027, 1, 19), "MCX_FO|FUT_JAN", "CRUDEOIL19JANFUT", 100, 1.0),
        ]
        res._options_by_sym["CRUDEOIL"] = [
            m.Contract("CRUDEOIL", "MCX_FO", "MCX_FO|OPT_DEC", "CRUDE_DEC_6000CE", m.Side.CE, 6000.0, date(2026, 12, 22), 100, 0.10),
            m.Contract("CRUDEOIL", "MCX_FO", "MCX_FO|OPT_JAN", "CRUDE_JAN_6000CE", m.Side.CE, 6000.0, date(2027, 1, 15), 100, 0.10),
        ]
        self.assertEqual(res.resolve_aligned_expiry("CRUDEOIL", min_dte=0, as_of=date(2026, 12, 22)), date(2027, 1, 15))


if __name__ == "__main__":
    unittest.main()
