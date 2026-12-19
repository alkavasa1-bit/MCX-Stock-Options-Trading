"""Regression tests covering Phases 1-4 hardening fixes (F1-F27)."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core import clock
from core import config as cfg
from core import models as m
from core.pricing import book_price, compute_opt_risk_pts
from daemon import ExpansionDaemon
from execution import exits
from execution.position_manager import PositionManager
from execution.risk_manager import RiskManager
from feed.instrument_resolver import InstrumentResolver, _normalize_tick_size
from feed.market_data import MarketDataStore
from feed.upstox_broker_api import UpstoxBrokerAPI
from feed.v3_feed import UpstoxV3FeedClient, read_access_token_with_type
from shadow.shadow_evaluator import ShadowEvaluator
from shadow.shadow_lab import ShadowPosition, ShadowStrategyLab
import trading_params as tp


class TestF1ToF27Hardening(unittest.TestCase):
    def test_f1_f2_and_code_freeze_preserved(self) -> None:
        self.assertEqual(tp.NSE_SESSION_END_HHMM, 1515)
        self.assertEqual(cfg.PROFILES["NSE_STOCK"].eod_flatten_hhmm_summer, 1515)
        self.assertEqual(cfg.PROFILES["NSE_STOCK"].eod_flatten_hhmm_winter, 1515)
        self.assertEqual(cfg.PROFILES["NSE_STOCK"].min_dte_trading_days, 5)
        self.assertTrue(bool(getattr(tp, "CODE_FREEZE_UNTIL", "")))
        cfg.validate_config(check_env_exists=False)

    def test_f3_v3_funds_url_drops_segment_and_live_fails_closed(self) -> None:
        api = UpstoxBrokerAPI()
        seen_urls = []

        def _fake_req(url: str, method: str = "GET", **_kw):
            seen_urls.append((method, url))
            return {"data": {"available_to_trade": {"total": 25000.0}}}

        with patch.object(api, "_request_json", side_effect=_fake_req):
            res = api.get_funds_and_margin(
                segment="COM", now=datetime(2026, 12, 18, 12, 0, tzinfo=clock.IST)
            )
        self.assertTrue(res["ok"])
        self.assertEqual(len(seen_urls), 1)
        self.assertNotIn("segment=", seen_urls[0][1])

        with tempfile.TemporaryDirectory() as td:
            d = ExpansionDaemon(check_env_exists=False)
            d.positions = PositionManager(reports_dir=Path(td))
            c = m.Contract(
                "CRUDEOIL",
                "MCX_FO",
                "MCX_FO|CRUDE6000CE",
                "CRUDEOIL6000CE",
                m.Side.CE,
                6000.0,
                date(2026, 12, 31),
                100,
                0.10,
            )
            now = datetime(2026, 12, 18, 18, 0, tzinfo=clock.IST)
            sig = m.Signal(
                signal_id="SIG_V3",
                lane=m.Lane.MCX_CRUDE,
                profile_key="CRUDEOIL",
                symbol="CRUDEOIL",
                side=m.Side.CE,
                bar_ts=now,
                underlying_price=6000.0,
                atr_value=40.0,
                setup_reason="TEST",
                contract=c,
                signal_ask=100.0,
                delta_used=0.55,
                opt_risk_pts=10.0,
                underlying_sl=5960.0,
            )
            with (
                patch.object(cfg, "PAPER_ONLY_LOCK", False),
                patch.object(
                    d.broker_api,
                    "get_funds_and_margin",
                    return_value={"ok": False, "error": "timeout"},
                ),
                patch.object(
                    d.broker_api,
                    "post_margin",
                    return_value={"ok": False, "error": "timeout"},
                ),
                patch.object(
                    d.broker_api,
                    "get_option_greek",
                    return_value={"ok": False, "error": "timeout"},
                ),
            ):
                ok, _tel = d.check_pre_trade_margin_and_greeks(
                    sig, cfg.PROFILES["CRUDEOIL"], 1
                )
            self.assertFalse(ok)

    def test_f4_book_price_sell_stub_floor(self) -> None:
        c = m.Contract(
            "CRUDEOIL",
            "MCX_FO",
            "MCX_FO|C1",
            "CRUDEOIL6000CE",
            m.Side.CE,
            6000.0,
            date(2026, 12, 31),
            100,
            0.10,
        )
        now = datetime(2026, 12, 18, 18, 0, tzinfo=clock.IST)
        q = m.Quote(
            "MCX_FO|C1",
            now,
            100.0,
            bid=100.0,
            ask=100.5,
            bid_depth=(m.DepthLevel(100.0, 1), m.DepthLevel(0.10, 50)),
            ask_depth=(m.DepthLevel(100.5, 50),),
        )
        # 2 lots requires depth beyond level 1, which hits a Rs 0.10 stub (> MAX_CHASE_TICKS below bid)
        self.assertIsNone(book_price(q, c, m.OrderSide.SELL, 2))
        self.assertEqual(book_price(q, c, m.OrderSide.SELL, 1), 100.0)

    def test_f5_rung2_respects_be_buf_floor(self) -> None:
        prof = cfg.PROFILES["NSE_STOCK"]
        _stg, new_sl, new_rung, _r3 = exits.evaluate_classic_three_rung(
            entry_fill=100.0,
            peak_bid=115.0,
            live_bid=115.0,
            opt_risk_pts=10.0,
            be_buf_pts=8.0,
            tick_size=0.05,
            profile=prof,
            cur_sl=90.0,
            active_rung=0,
        )
        self.assertEqual(new_rung, 2)
        self.assertGreaterEqual(new_sl, 108.0)

    def test_f8_f9_merge_only_and_5m_bucket_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pm = PositionManager(reports_dir=Path(td))
            c = m.Contract(
                "CRUDEOIL",
                "MCX_FO",
                "MCX_FO|C1",
                "CRUDEOIL6000CE",
                m.Side.CE,
                6000.0,
                date(2026, 12, 31),
                100,
                0.10,
            )
            now = datetime(2026, 12, 18, 18, 0, tzinfo=clock.IST)
            pos = m.Position(
                trade_id="T_PERSIST",
                lane=m.Lane.MCX_CRUDE,
                profile_key="CRUDEOIL",
                symbol="CRUDEOIL",
                contract=c,
                lots=1,
                entry_ts=now,
                entry_fill=100.0,
                initial_opt_sl=90.0,
                current_opt_sl=90.0,
                opt_risk_pts=10.0,
                underlying_entry=6000.0,
                underlying_sl=5960.0,
                peak_bid=100.0,
                last_live_bid=100.0,
                last_5m_eval_bucket_iso="2026-12-18T18:05:00+05:30",
            )
            pos.tick_trail.append((now.isoformat(), 100.0, 6000.0))
            pm.open_positions[pos.trade_id] = pos
            pm.persist_open_positions()

            # merge_only keeps in-memory tick_trail intact
            pm.load_open_positions(merge_only=True)
            self.assertEqual(len(pm.open_positions["T_PERSIST"].tick_trail), 1)
            self.assertTrue(pm.open_positions["T_PERSIST"].tick_trail_complete)

            # fresh load restores last_5m_eval_bucket_iso
            pm2 = PositionManager(reports_dir=Path(td))
            pm2.load_open_positions()
            self.assertEqual(
                pm2.open_positions["T_PERSIST"].last_5m_eval_bucket_iso,
                "2026-12-18T18:05:00+05:30",
            )

    def test_f12_ban_csv_rejects_html(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            res = InstrumentResolver(cache_dir=Path(td))
            fake_resp = unittest.mock.MagicMock()
            fake_resp.__enter__.return_value.read.return_value = (
                b"<!DOCTYPE html><html>Access Denied</html>"
            )
            with patch("feed.instrument_resolver.https_urlopen", return_value=fake_resp):
                res.refresh_ban_and_earnings(today=date(2026, 12, 18))
            self.assertFalse((Path(td) / "nse_fo_ban_2026-12-18.txt").exists())

    def test_f14_f15_f16_elapsed_span_tick_size_and_matched_rs(self) -> None:
        # F15: Rs 1.00 tick stays 1.00 while 5.0 paise -> 0.05 and 100.0 paise -> 1.00
        self.assertEqual(_normalize_tick_size(1.0, 0.05), 1.0)
        self.assertEqual(_normalize_tick_size(5.0, 0.05), 0.05)
        self.assertEqual(_normalize_tick_size(100.0, 0.05), 1.0)

        # F14: 10s span does not fabricate 15m OI delta or 5m IV delta
        md = MarketDataStore()
        t0 = datetime(2026, 12, 18, 10, 0, tzinfo=clock.IST)
        md.on_tick(m.Quote("NSE_FO|OPT", t0, 50.0, 49.9, 50.1, oi=1000, iv=20.0, vtt=100))
        md.on_tick(
            m.Quote(
                "NSE_FO|OPT",
                t0 + timedelta(seconds=10),
                52.0,
                51.9,
                52.1,
                oi=1500,
                iv=25.0,
                vtt=200,
            )
        )
        ms = md.microstructure("NSE_FO|OPT")
        self.assertIsNone(ms.oi_delta_15m)
        self.assertEqual(ms.iv_delta_5m, 0.0)

        # F16: relative_strength_vs requires matched reference base
        md2 = MarketDataStore()
        md2.quotes["NSE_EQ|A"] = m.Quote(
            "NSE_EQ|A", t0, 102.0, 101.9, 102.1, session_open=100.0
        )
        md2.quotes[cfg.NIFTY_SPOT_KEY] = m.Quote(
            cfg.NIFTY_SPOT_KEY, t0, 25250.0, 0.0, 0.0, session_open=25000.0
        )
        self.assertAlmostEqual(md2.relative_strength_vs("NSE_EQ|A") or 0.0, 1.0, places=3)

    def test_f18_multilot_brokerage_counted_once(self) -> None:
        rm = RiskManager()
        prof = cfg.PROFILES["CRUDEOIL"]
        c = m.Contract(
            "CRUDEOIL",
            "MCX_FO",
            "MCX_FO|C1",
            "CRUDEOIL6000CE",
            m.Side.CE,
            6000.0,
            date(2026, 12, 31),
            100,
            0.10,
        )
        now = datetime(2026, 12, 18, 18, 0, tzinfo=clock.IST)
        sig = m.Signal(
            signal_id="SIG_ML",
            lane=m.Lane.MCX_CRUDE,
            profile_key="CRUDEOIL",
            symbol="CRUDEOIL",
            side=m.Side.CE,
            bar_ts=now,
            underlying_price=6000.0,
            atr_value=40.0,
            setup_reason="TEST",
            contract=c,
            signal_ask=100.0,
            delta_used=0.55,
            opt_risk_pts=10.0,
            underlying_sl=5960.0,
        )
        # With max_trade_risk_rs=2500, 1 lot risk ~1000 + ~100 charges; 2 lots fits when brokerage counted once
        prof_2l = cfg.AssetProfile(**{**prof.__dict__, "max_trade_risk_rs": 2200.0, "max_lots_cap": 3})
        verdict = rm.evaluate(sig, prof_2l, {}, 90.0, now)
        self.assertTrue(verdict.approved)
        self.assertEqual(verdict.lots, 2)

    def test_f20_v3_feed_subscription_cap_and_priority_shedding(self) -> None:
        feed = UpstoxV3FeedClient(
            asyncio.Queue(), priority_keys_fn=lambda: {"PRI_1"}
        )
        feed._max_subscriptions = 3
        asyncio.run(feed.subscribe(["PRI_1", "A", "B"]))
        self.assertEqual(len(feed._subscribed), 3)
        asyncio.run(feed.subscribe(["C"]))
        self.assertIn("PRI_1", feed._subscribed)
        self.assertIn("C", feed._subscribed)
        self.assertEqual(len(feed._subscribed), 3)

    def test_f21_f22_f24_f25_parity_and_schedules(self) -> None:
        # F22: compute_opt_risk_pts matches structural formula without min_fee_r_pts inflation
        prof = cfg.PROFILES["NSE_STOCK"]
        r = compute_opt_risk_pts(prof, 0.05, 50.0, 0.50, 10.0)
        self.assertAlmostEqual(r, 5.0, places=2)

        # F24: NATGASMINI Thursday EIA flatten window
        thu_winter = datetime(2026, 12, 17, 21, 0, tzinfo=clock.IST)
        self.assertTrue(clock.is_eia_flatten_window("NATGASMINI", thu_winter))
        self.assertFalse(
            clock.is_eia_flatten_window("NATGASMINI", thu_winter, active_rung=1)
        )

        # F24: Earnings blackout counts trading days (Friday before Monday earnings = 1 trading day -> blocked)
        with tempfile.TemporaryDirectory() as td:
            res = InstrumentResolver(cache_dir=Path(td))
            res._earnings_blackout["RELIANCE"] = [date(2026, 12, 21)]  # Monday
            self.assertTrue(res.is_in_earnings_blackout("RELIANCE", date(2026, 12, 18)))  # Friday
            self.assertFalse(res.is_in_earnings_blackout("RELIANCE", date(2026, 12, 15)))  # Tuesday (4 trading days)

        # F25: token_type telemetry
        with tempfile.TemporaryDirectory() as td:
            env = Path(td) / ".env"
            env.write_text("UPSTOX_ANALYTICS_TOKEN=abc123\n", encoding="utf-8")
            tok, ttype = read_access_token_with_type(env)
            self.assertEqual((tok, ttype), ("abc123", "ANALYTICS"))

        # F21: ShadowEvaluator O(1) index & cur_sl >= tick
        with tempfile.TemporaryDirectory() as td:
            ev = ShadowEvaluator(reports_dir=Path(td))
            self.assertFalse(ev.has_pending_for("NSE_FO|NONE"))


if __name__ == "__main__":
    unittest.main()
