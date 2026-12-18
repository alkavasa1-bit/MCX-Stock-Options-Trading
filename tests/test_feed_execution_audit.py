"""Offline regressions for Upstox event timing, executable fills and the paper ledger.
"""

import asyncio
from dataclasses import replace
from datetime import date, datetime, timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import daemon
from core import config as cfg
from core import models as m
from core.clock import IST
from execution.execution_engine import ExecutionEngine, book_price
from feed.market_data import MarketDataStore
from feed.v3_feed import UpstoxV3FeedClient
from shadow.shadow_lab import ShadowStrategyLab


class TestFeedExecutionAudit(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.now = datetime(2026, 12, 8, 18, 0, tzinfo=IST)
        self.contract = m.Contract(
            "CRUDEOIL",
            "MCX_FO",
            "MCX_FO|1",
            "CRUDE CE",
            m.Side.CE,
            7600,
            date(2026, 12, 16),
            100,
            0.1,
        )
        self.quote = m.Quote(
            self.contract.instrument_key,
            self.now,
            150.0,
            149.9,
            150.0,
            (m.DepthLevel(149.9, 2),),
            (m.DepthLevel(150.0, 1), m.DepthLevel(150.4, 1)),
        )
        self.profile = cfg.PROFILES["CRUDEOIL"]
        self.signal = m.Signal(
            "s1",
            m.Lane.MCX_CRUDE,
            "CRUDEOIL",
            "CRUDEOIL",
            m.Side.CE,
            self.now,
            7600,
            10,
            "TEST",
            self.contract,
            150.0,
            0.5,
            10,
            7586,
        )

    def test_binary_frames_separate_trade_book_and_candle_clocks(self):
        feed = UpstoxV3FeedClient(asyncio.Queue())
        pb = feed._pb2
        store = MarketDataStore()
        key = self.contract.instrument_key
        store.ensure_series(key, 1)
        ms = int(self.now.timestamp() * 1000)
        frame = pb.FeedResponse(currentTs=ms, type=pb.initial_feed)
        market = frame.feeds[key].fullFeed.marketFF
        market.ltpc.ltt, market.ltpc.ltp, market.ltpc.ltq = ms, 150, 4
        level = market.marketLevel.bidAskQuote.add(bidP=149.9, bidQ=2, askP=150, askQ=1)
        market.marketOHLC.ohlc.add(interval="1d", open=140, ts=ms)
        market.vtt, market.oi, market.atp = 1000, 150, 146

        def consume():
            (quote,) = feed.decode_protobuf_frame(frame.SerializeToString())
            return store.on_tick(quote)

        consume()
        self.assertIsNone(store.ensure_series(key, 1).cur_ts)
        self.assertEqual(store.session_open_price(key), 140)
        frame.type = pb.live_feed
        frame.currentTs = market.ltpc.ltt = ms + 59_000
        market.vtt += 10  # Only four of these contracts have a known print price.
        consume()
        frame.currentTs += 1500
        level.bidQ += 5  # LTT/LTQ/VTT repeat as the quote crosses the minute boundary.
        self.assertEqual(consume(), [])
        self.assertEqual(store.microstructure(key).tape_delta_60s, 4)
        self.assertGreater(store.microstructure(key).ofi_60s, 0)
        frame.currentTs = market.ltpc.ltt = ms + 61_000
        market.vtt += 4
        market.oi, market.atp = 175, 148
        (bar,) = consume()
        self.assertEqual((bar.ts, bar.volume, bar.oi), (self.now, 10, 150))
        self.assertEqual(store.snapshot(key, 1, closed=True).vwap, 146)
        self.assertEqual(store.snapshot(key, 1).vwap, 148)
        self.assertEqual(store.microstructure(key).tape_delta_60s, 8)
        frame.currentTs -= 1
        self.assertEqual(feed.decode_protobuf_frame(frame.SerializeToString()), [])
        frame.currentTs += 2
        market.ClearField("marketLevel")
        (empty,) = feed.decode_protobuf_frame(frame.SerializeToString())
        self.assertEqual((empty.bid, empty.ask), (0, 0))

    def test_fills_walk_depth_in_venue_units_and_reject_unfilled_size(self):
        engine = ExecutionEngine(self.root)

        def buy(lots, quote):
            return engine.submit_paper_order(
                m.Lane.MCX_CRUDE,
                self.profile,
                self.contract.symbol,
                self.contract,
                m.OrderSide.BUY,
                lots,
                quote,
                self.now,
            )

        self.assertAlmostEqual(buy(2, self.quote).fill_price, 150.3)
        for q in (
            replace(self.quote, ask_depth=()),
            replace(self.quote, ts=self.now - timedelta(minutes=1)),
            replace(self.quote, bid=151),
            replace(self.quote, ask_depth=(m.DepthLevel(155, 2),)),
        ):
            self.assertEqual(buy(2, q).filled_lots, 0)
        rejected = buy(3, self.quote)
        self.assertEqual(rejected.charges_inr, 0)
        self.assertEqual(engine.orders[rejected.order_id].state, m.OrderState.REJECTED)
        nse = replace(
            self.contract, exchange="NSE_FO", instrument_key="NSE_FO|2", lot_size=500
        )
        q = replace(self.quote, instrument_key=nse.instrument_key)
        self.assertIsNone(book_price(q, nse, m.OrderSide.BUY, 1))
        self.assertEqual(
            book_price(
                replace(q, ask_depth=(m.DepthLevel(150, 500),)), nse, m.OrderSide.BUY, 1
            ),
            150,
        )

    def test_shadow_waits_for_executable_exit_across_restart(self):
        lab = ShadowStrategyLab(self.root)
        md = MarketDataStore()
        pos = lab.spawn_blocked_ghost(
            "COOLDOWN",
            "CRUDEOIL",
            self.contract.symbol,
            m.Side.CE,
            self.now,
            7600,
            10,
            self.contract,
            self.quote,
            self.now,
        )
        if pos is None:
            self.fail("expected ShadowPosition")
        self.assertEqual(lab.flatten_all("EXIT_EOD", md, self.now), 0)
        recovered = ShadowStrategyLab(self.root)
        self.assertIn(pos.shadow_id, recovered.open_shadows)
        (record,) = recovered.on_tick(
            self.contract.instrument_key, 140.0, 7550, self.now + timedelta(seconds=1)
        )
        self.assertEqual(
            (record["exit_reason"], record["exit_fill"]), ("EXIT_EOD", 139.9)
        )
        self.assertFalse(ShadowStrategyLab(self.root).open_shadows)

    def test_unfilled_primary_exit_keeps_position_and_replays_gap_at_bid(self):
        with patch.object(cfg, "REPORTS_DIR", self.root):
            desk = daemon.ExpansionDaemon(check_env_exists=False)
            fill = desk.execution.submit_paper_order(
                self.signal.lane,
                self.profile,
                self.signal.symbol,
                self.contract,
                m.OrderSide.BUY,
                2,
                self.quote,
                self.now,
            )
            pos = desk.positions.open_position(self.signal, fill)
            desk.positions.on_tick(pos.trade_id, 130, 7580, self.now, executable_bid=0)
            desk.md.quotes[self.contract.instrument_key] = replace(
                self.quote, bid_depth=(m.DepthLevel(130, 1),), bid=130
            )
            desk._execute_exit(pos.trade_id, "EXIT_OPT_SL", self.now)
            self.assertEqual(
                desk.positions.open_positions[pos.trade_id].pending_exit_reason,
                "EXIT_OPT_SL",
            )
            self.assertFalse((self.root / "trades.jsonl").exists())
            desk.md.quotes[self.contract.instrument_key] = replace(
                self.quote, bid_depth=(m.DepthLevel(129, 2),), bid=129
            )
            desk._execute_exit(pos.trade_id, "EXIT_EOD", self.now)
            (closed,) = desk.positions.closed_trades
            self.assertEqual(
                (closed.exit_reason, closed.exit_fill), ("EXIT_OPT_SL", 128.9)
            )
            replay = desk.shadow._replay_variant(closed, {"mode": "NO_TRAIL_EOD"})
            exit_px = replay["exit_price"]
            if not isinstance(exit_px, (int, float)):
                self.fail(f"expected numeric exit_price, got {exit_px!r}")
            self.assertAlmostEqual(exit_px, 128.9)
            self.assertFalse(desk.positions.open_positions)

    def test_open_risk_and_one_lot_cap_are_enforced(self):
        with patch.object(cfg, "REPORTS_DIR", self.root):
            desk = daemon.ExpansionDaemon(check_env_exists=False)
            verdict = desk.risk.evaluate(
                self.signal,
                replace(self.profile, max_trade_risk_rs=1050),
                {},
                80,
                self.now,
            )
            self.assertEqual(verdict.reason_code, "RISK_TOO_WIDE")
            fill = desk.execution.submit_paper_order(
                self.signal.lane,
                self.profile,
                self.signal.symbol,
                self.contract,
                m.OrderSide.BUY,
                2,
                self.quote,
                self.now,
            )
            desk.positions.open_position(self.signal, fill)
            ng = cfg.PROFILES["NATGASMINI"]
            signal = replace(
                self.signal,
                lane=m.Lane.MCX_NATGAS,
                profile_key="NATGASMINI",
                symbol="NATGASMINI",
            )
            with patch.object(cfg, "ACCOUNT_MAX_DAILY_LOSS_RS", 3000):
                verdict = desk.risk.evaluate(
                    signal, ng, desk.positions.open_positions, 80, self.now
                )
            self.assertEqual(verdict.reason_code, "ACCOUNT_OPEN_RISK_ROOM")

    def test_opening_range_and_rolling_bars_require_complete_intervals(self):
        md = MarketDataStore()
        lab = ShadowStrategyLab(self.root)
        self.assertFalse(hasattr(lab, "_update_session_ranges"))
        key = "NSE_EQ|1"
        start = self.now.replace(hour=9, minute=15)
        bars = [
            m.Bar(
                key, 5, start + timedelta(minutes=5 * i), 100, 101 + i, 99 - i, 100, 50
            )
            for i in range(6)
        ]
        sparse = [replace(b, timeframe_min=1) for b in bars]
        md.seed_bars(key, 1, sparse)
        self.assertIsNone(md.rolling_5m_bar(key))
        md.seed_bars(key, 5, bars)
        self.assertEqual(md.donchian_levels(key, 5, 3), (105, 95))
        self.assertEqual(md.donchian_levels(key, 5, 3, include_latest=True), (106, 94))

    def test_daily_summary_only_counts_exits_on_the_requested_day(self):
        previous = self.now - timedelta(days=1)
        for name in ("trades", "shadow_entries", "shadow_ghosts"):
            rows = [
                {
                    "tag": "TEST",
                    "lane": "MCX_CRUDE",
                    "entry_ts": previous.isoformat(),
                    "exit_ts": ts.isoformat(),
                    "net_pnl_inr": pnl,
                }
                for ts, pnl in [(previous, 1000), (self.now, -100)]
            ]
            (self.root / f"{name}.jsonl").write_text(
                "".join(json.dumps(r) + "\n" for r in rows)
            )
        with patch.object(cfg, "REPORTS_DIR", self.root):
            desk = daemon.ExpansionDaemon(check_env_exists=False)
            result = json.loads(desk.write_daily_summary(self.now).read_text())
        self.assertEqual(result["performance"]["overall"]["net_pnl_inr"], -100)
        for name in ("shadow_strategies", "shadow_ghosts", "shadow_sessions"):
            (group,) = result[name].values()
            self.assertEqual((group["trades"], group["net_pnl_inr"]), (1, -100))
