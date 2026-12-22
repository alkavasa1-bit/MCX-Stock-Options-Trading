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
from core.pricing import (book_price, compute_opt_risk_pts, compute_structural_risk_pts)
from daemon import ExpansionDaemon
from dashboard.analytics import _compute_group_kpis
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
        self.assertEqual(cfg.PROFILES["NSE_STOCK"].min_dte_trading_days, 3)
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

    def test_savant_q3_ofi_shield_blocks_zero_executable_bid(self) -> None:
        stg, sl = exits.compute_dynamic_microstructure_floor(
            entry_fill=100.0,
            confirmed_peak_bid=108.0,
            be_buf_pts=2.0,
            tick_size=0.05,
            active_rung=0,
            prev_floor=90.0,
            ofi_z=-2.5,
            micro_skew_avg=-0.30,
            top3_flow_ratio=0.40,
            mfe_r=0.80,
            executable_bid=0.0,
        )
        self.assertIsNone(stg)
        self.assertEqual(sl, 90.0)

    def test_savant_a1_shadow_rung3_requires_two_tick_confirm(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lab = ShadowStrategyLab(reports_dir=Path(td))
            c = m.Contract(
                "CRUDEOIL", "MCX_FO", "MCX_FO|C1", "CRUDEOIL6000CE",
                m.Side.CE, 6000.0, date(2026, 12, 31), 100, 0.10,
            )
            now = datetime(2026, 12, 18, 18, 0, tzinfo=clock.IST)
            sp = ShadowPosition(
                shadow_id="SHD_A1", category="GHOST", tag="GHOST:TEST",
                lane=m.Lane.MCX_CRUDE, profile_key="CRUDEOIL", symbol="CRUDEOIL",
                contract=c, entry_ts=now, entry_fill=100.0, entry_charges_inr=30.0,
                peak_bid=100.0, last_live_bid=100.0, opt_risk_pts=10.0,
                initial_opt_sl=90.0, current_opt_sl=90.0,
                underlying_entry=6000.0, underlying_sl=5960.0,
            )
            lab.open_shadows[sp.shadow_id] = sp
            # Rung3 target is 100 + 3.00 * 10 = 130.0; 1-tick spike must NOT exit
            res1 = lab.on_tick("MCX_FO|C1", 132.0, 6050.0, now + timedelta(seconds=1))
            self.assertEqual(res1, [])
            self.assertIn("SHD_A1", lab.open_shadows)
            # 2nd confirming tick >= 130.0 exits at Rung 3
            res2 = lab.on_tick("MCX_FO|C1", 131.0, 6050.0, now + timedelta(seconds=2))
            self.assertEqual(len(res2), 1)
            self.assertEqual(res2[0]["exit_reason"], "EXIT_RUNG3_TARGET")

            # ShadowEvaluator parity: 1-tick spike does not book Rung 3
            ev = ShadowEvaluator(reports_dir=Path(td))
            ct = m.ClosedTrade(
                trade_id="TRD_A1", lane=m.Lane.MCX_CRUDE, profile_key="CRUDEOIL",
                symbol="CRUDEOIL", contract_key="MCX_FO|C1", trading_symbol="CRUDEOIL6000CE",
                side=m.Side.CE, lot_size=100, lots=1, entry_ts=now,
                exit_ts=now + timedelta(seconds=10), entry_fill=100.0, exit_fill=102.0,
                initial_opt_risk_pts=10.0, exit_reason="EXIT_MANUAL", gross_pnl_inr=200.0,
                charges_inr=60.0, net_pnl_inr=140.0, net_r=0.14, mfe_r=0.2, mae_r=0.0,
                bars_held=1, active_rung_reached=0, tick_size=0.10,
                tick_trail=(
                    ((now + timedelta(seconds=1)).isoformat(), 132.0, 6050.0),
                    ((now + timedelta(seconds=2)).isoformat(), 105.0, 6010.0),
                ),
            )
            rec = ev.evaluate_closed_trade(ct)
            self.assertNotEqual(rec["variants"]["V1_CLASSIC_3RUNG"]["exit_reason"], "EXIT_RUNG3_TARGET")

    def test_savant_s2_multilot_downsize_and_reject_telemetry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = ExpansionDaemon(check_env_exists=False)
            d.positions = PositionManager(reports_dir=Path(td))
            d.strategy.reports_dir = Path(td)
            d.execution.reports_dir = Path(td)
            c = m.Contract(
                "CRUDEOIL", "MCX_FO", "MCX_FO|C2", "CRUDEOIL6000CE",
                m.Side.CE, 6000.0, date(2026, 12, 31), 100, 0.10,
            )
            now = datetime(2026, 12, 18, 18, 0, tzinfo=clock.IST)
            # Ask depth covers only 1 lot (MCX depth qty is in lots)
            d.md.quotes[c.instrument_key] = m.Quote(
                c.instrument_key, now, 100.0, bid=99.5, ask=100.0,
                bid_depth=(m.DepthLevel(99.5, 5),),
                ask_depth=(m.DepthLevel(100.0, 1),),
            )
            sig = m.Signal(
                signal_id="SIG_S2", lane=m.Lane.MCX_CRUDE, profile_key="CRUDEOIL",
                symbol="CRUDEOIL", side=m.Side.CE, bar_ts=now, underlying_price=6000.0,
                atr_value=40.0, setup_reason="DONCHIAN_5M", contract=c,
                signal_ask=100.0, delta_used=0.52, opt_risk_pts=10.0, underlying_sl=5960.0,
            )
            ok = d._execute_immediate_paper_entry(sig, cfg.PROFILES["CRUDEOIL"], 2, now, [])
            self.assertTrue(ok)
            pos = next(iter(d.positions.open_positions.values()))
            self.assertEqual(pos.lots, 1)
            self.assertEqual(pos.entry_telemetry.get("downsized_from_lots"), 2)

            # Zero ask depth emits REJECTED_EXECUTION decision event
            d.md.quotes[c.instrument_key] = m.Quote(
                c.instrument_key, now, 100.0, bid=99.5, ask=100.0,
                bid_depth=(m.DepthLevel(99.5, 5),), ask_depth=(),
            )
            ok2 = d._execute_immediate_paper_entry(sig, cfg.PROFILES["CRUDEOIL"], 1, now, [])
            self.assertFalse(ok2)
            dec_path = Path(td) / f"decisions_{now.date().isoformat()}.jsonl"
            rows = [json.loads(ln) for ln in dec_path.read_text().splitlines() if ln.strip()]
            self.assertTrue(any(r["reason_code"] == "REJECTED_EXECUTION" for r in rows))

    def test_savant_s1_zero_bid_triggers_dead_trade_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = ExpansionDaemon(check_env_exists=False)
            d.positions = PositionManager(reports_dir=Path(td))
            c = m.Contract(
                "CRUDEOIL", "MCX_FO", "MCX_FO|C3", "CRUDEOIL6000CE",
                m.Side.CE, 6000.0, date(2026, 12, 31), 100, 0.10,
            )
            t0 = datetime(2026, 12, 18, 18, 0, tzinfo=clock.IST)
            pos = m.Position(
                trade_id="T_S1", lane=m.Lane.MCX_CRUDE, profile_key="CRUDEOIL",
                symbol="CRUDEOIL", contract=c, lots=1, entry_ts=t0, entry_fill=100.0,
                initial_opt_sl=90.0, current_opt_sl=90.0, opt_risk_pts=10.0,
                underlying_entry=6000.0, underlying_sl=5960.0, peak_bid=100.0,
                last_live_bid=100.0, bars_held=cfg.PROFILES["CRUDEOIL"].dead_trade_max_bars - 1,
            )
            d.positions.open_positions[pos.trade_id] = pos
            t1 = t0 + timedelta(minutes=25)
            # Fresh quote with zero bid (buyers vanished)
            d.md.quotes[c.instrument_key] = m.Quote(
                c.instrument_key, t1, 100.0, bid=0.0, ask=101.0,
            )
            d._evaluate_5m_clock_guards(t1)
            self.assertEqual(d.positions.open_positions["T_S1"].pending_exit_reason, "EXIT_DEAD_TRADE")

    def test_savant_s3_late_bar_emits_telemetry_and_arms(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = ExpansionDaemon(check_env_exists=False)
            d.strategy.reports_dir = Path(td)
            d._underlying_map["MCX_FO|FUT"] = ("CRUDEOIL", "CRUDEOIL")
            bar_ts = datetime(2026, 12, 18, 18, 0, tzinfo=clock.IST)
            # 55s past 18:05 close (> 45s BAR_CLOSE_MAX_LATE_SEC, <= 120s arm grace)
            now = datetime(2026, 12, 18, 18, 5, 55, tzinfo=clock.IST)
            bar = m.Bar("MCX_FO|FUT", 5, bar_ts, 6000.0, 6010.0, 5995.0, 6008.0, 1000.0)
            with patch.object(cfg, "ARMED_INTRABAR_ENABLED", True), patch.object(
                d.strategy, "arm_from_closed_bar"
            ) as mock_arm:
                d._handle_closed_underlying_bar(bar, now, [])
                mock_arm.assert_called_once()
            dec_path = Path(td) / f"decisions_{now.date().isoformat()}.jsonl"
            rows = [json.loads(ln) for ln in dec_path.read_text().splitlines() if ln.strip()]
            self.assertTrue(any(r["reason_code"] == "BAR_CLOSE_LATE" for r in rows))

    def test_savant_q4_q5_q6_q1_and_breakeven_analytics(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # Q4: tick_trail persists across restart
            pm = PositionManager(reports_dir=Path(td))
            c = m.Contract(
                "CRUDEOIL", "MCX_FO", "MCX_FO|C4", "CRUDEOIL6000CE",
                m.Side.CE, 6000.0, date(2026, 12, 31), 100, 0.10,
            )
            now = datetime(2026, 12, 18, 18, 0, tzinfo=clock.IST)
            pos = m.Position(
                trade_id="T_Q4", lane=m.Lane.MCX_CRUDE, profile_key="CRUDEOIL",
                symbol="CRUDEOIL", contract=c, lots=1, entry_ts=now, entry_fill=100.0,
                initial_opt_sl=90.0, current_opt_sl=90.0, opt_risk_pts=10.0,
                underlying_entry=6000.0, underlying_sl=5960.0, peak_bid=100.0,
                last_live_bid=100.0, entry_telemetry={"structural_risk_pts": 5.0},
            )
            pos.tick_trail.append((now.isoformat(), 101.0, 6005.0))
            pm.open_positions[pos.trade_id] = pos
            pm.persist_open_positions()

            pm2 = PositionManager(reports_dir=Path(td))
            pm2.load_open_positions()
            self.assertTrue(pm2.open_positions["T_Q4"].tick_trail_complete)
            self.assertEqual(len(pm2.open_positions["T_Q4"].tick_trail), 1)

            # Q1: structural_risk_pts helper & structural_net_r on close
            self.assertAlmostEqual(compute_structural_risk_pts(0.10, 0.50, 10.0), 5.0, places=2)
            fill = m.FillEvent(
                "O1", "TAG", m.Lane.MCX_CRUDE, "CRUDEOIL", c, m.OrderSide.SELL,
                1, 105.0, 30.0, now + timedelta(minutes=5), is_exit=True, exit_reason="EXIT_MANUAL",
            )
            closed = pm2.close_position("T_Q4", fill)
            self.assertIn("structural_net_r", closed.entry_telemetry)

            # Q5: stale option quote in on_underlying_tick defers via pending_exit_reason
            lab = ShadowStrategyLab(reports_dir=Path(td))
            md = MarketDataStore()
            sp = ShadowPosition(
                shadow_id="SHD_Q5", category="GHOST", tag="GHOST:TEST",
                lane=m.Lane.MCX_CRUDE, profile_key="CRUDEOIL", symbol="CRUDEOIL",
                contract=c, entry_ts=now, entry_fill=100.0, entry_charges_inr=30.0,
                peak_bid=100.0, last_live_bid=99.0, opt_risk_pts=10.0,
                initial_opt_sl=90.0, current_opt_sl=90.0,
                underlying_entry=6000.0, underlying_sl=5960.0,
            )
            lab.open_shadows[sp.shadow_id] = sp
            # Catastrophic underlying breach with NO fresh option quote -> defer, do not close stale
            closed_sh = lab.on_underlying_tick("CRUDEOIL", 5850.0, md, now + timedelta(seconds=30))
            self.assertEqual(closed_sh, [])
            self.assertEqual(lab.open_shadows["SHD_Q5"].pending_exit_reason, "EXIT_UNDERLYING_SL")

            # Q6: default delta fallback is 0.52 (not 0.55)
            md.quotes[c.instrument_key] = m.Quote(
                c.instrument_key, now, 100.0, bid=99.8, ask=100.0,
                bid_depth=(m.DepthLevel(99.8, 5),), ask_depth=(m.DepthLevel(100.0, 5),),
            )
            sp_q6 = lab.spawn_blocked_ghost(
                "TEST_Q6", "CRUDEOIL", "CRUDEOIL", m.Side.CE, now, 6000.0, 20.0,
                c, md.quotes[c.instrument_key], now,
            )
            self.assertIsNotNone(sp_q6)
            expected_r = compute_opt_risk_pts(cfg.PROFILES["CRUDEOIL"], 0.10, 100.2, 0.52, 28.0)
            self.assertAlmostEqual(sp_q6.opt_risk_pts, expected_r, places=2)

            # S4-1: net_pnl_inr == 0.0 is breakeven, not a loss
            kpis = _compute_group_kpis([
                {"net_pnl_inr": 100.0, "gross_pnl_inr": 120.0, "charges_inr": 20.0, "net_r": 0.5, "mfe_r": 0.6},
                {"net_pnl_inr": 0.0, "gross_pnl_inr": 20.0, "charges_inr": 20.0, "net_r": 0.0, "mfe_r": 0.1},
                {"net_pnl_inr": -100.0, "gross_pnl_inr": -80.0, "charges_inr": 20.0, "net_r": -0.5, "mfe_r": 0.0},
            ])
            self.assertEqual(kpis["wins"], 1)
            self.assertEqual(kpis["losses"], 1)
            self.assertAlmostEqual(kpis["avg_loss_r"], -0.5, places=3)

    def test_v44_clock_flush_completed_bars_without_next_bucket_tick(self) -> None:
        md = MarketDataStore()
        ukey = "MCX_FO|FLUSH_TEST"
        md.ensure_series(ukey, 5)
        t0 = datetime(2026, 12, 18, 18, 0, 10, tzinfo=clock.IST)
        md.on_tick(m.Quote(ukey, t0, 6000.0, 5999.0, 6001.0, ltq=10, vtt=100))
        # Before 18:05 boundary -> nothing flushed
        self.assertEqual(
            md.flush_completed_bars(datetime(2026, 12, 18, 18, 4, 59, tzinfo=clock.IST), timeframes=(5, 15)),
            [],
        )
        # 1s past 18:05 boundary -> 5m bar flushes immediately without needing a new tick
        flushed = md.flush_completed_bars(
            datetime(2026, 12, 18, 18, 5, 1, tzinfo=clock.IST), timeframes=(5, 15)
        )
        self.assertEqual(len(flushed), 1)
        self.assertEqual(flushed[0].instrument_key, ukey)
        self.assertEqual(flushed[0].timeframe_min, 5)
        self.assertEqual(flushed[0].ts, datetime(2026, 12, 18, 18, 0, 0, tzinfo=clock.IST))
        # Second flush is idempotent
        self.assertEqual(
            md.flush_completed_bars(datetime(2026, 12, 18, 18, 5, 2, tzinfo=clock.IST), timeframes=(5, 15)),
            [],
        )
        # Late tick from already-flushed bucket must not emit duplicate bar
        dup = md.on_tick(
            m.Quote(ukey, datetime(2026, 12, 18, 18, 0, 45, tzinfo=clock.IST), 6002.0, 6001.0, 6003.0, ltq=5, vtt=105)
        )
        self.assertEqual([b for b in dup if b.timeframe_min == 5], [])

    def test_v44_bar_close_max_late_sec_accepts_25s_rejects_55s(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = ExpansionDaemon(check_env_exists=False)
            d.strategy.reports_dir = Path(td)
            d._underlying_map["MCX_FO|FUT"] = ("CRUDEOIL", "CRUDEOIL")
            bar_ts = datetime(2026, 12, 18, 18, 0, tzinfo=clock.IST)
            bar = m.Bar("MCX_FO|FUT", 5, bar_ts, 6000.0, 6010.0, 5995.0, 6008.0, 1000.0)
            now_25s = datetime(2026, 12, 18, 18, 5, 25, tzinfo=clock.IST)
            with patch.object(d.strategy, "evaluate_bar_close", return_value=(None, None, None)) as mock_eval:
                d._handle_closed_underlying_bar(bar, now_25s, [])
                mock_eval.assert_called_once()
            now_55s = datetime(2026, 12, 18, 18, 5, 55, tzinfo=clock.IST)
            with patch.object(d.strategy, "evaluate_bar_close", return_value=(None, None, None)) as mock_eval2:
                d._handle_closed_underlying_bar(bar, now_55s, [])
                mock_eval2.assert_not_called()
            dec_path = Path(td) / f"decisions_{now_55s.date().isoformat()}.jsonl"
            rows = [json.loads(ln) for ln in dec_path.read_text().splitlines() if ln.strip()]
            self.assertTrue(any(r["reason_code"] == "BAR_CLOSE_LATE" for r in rows))

    def test_v44_clock_skew_and_quiet_quote_freshness(self) -> None:
        from strategy.strategy_engine import StrategyEngine

        now = datetime(2026, 12, 22, 11, 35, 0, tzinfo=clock.IST)
        # 1) Small Upstox-ahead NTP clock skew (-1.5s) is accepted; far-future (-15s) rejected
        q_ahead = m.Quote("NSE_EQ|S", now + timedelta(seconds=1.5), 100.0, 99.9, 100.1)
        self.assertTrue(q_ahead.is_fresh(now, cfg.MAX_FEED_AGE_SEC))
        q_far = m.Quote("NSE_EQ|S", now + timedelta(seconds=15.0), 100.0, 99.9, 100.1)
        self.assertFalse(q_far.is_fresh(now, cfg.MAX_FEED_AGE_SEC))
        q_snap = m.Quote("NSE_EQ|S", now, 100.0, 99.9, 100.1, is_snapshot=True)
        self.assertFalse(q_snap.is_fresh(now, cfg.MAX_FEED_AGE_SEC))

        # 2) Quiet underlying (18s old quote on live WS) passes FEED_STALE; 60s old fails with detail
        with tempfile.TemporaryDirectory() as td:
            md = MarketDataStore()
            res = InstrumentResolver(cache_dir=Path(td))
            se = StrategyEngine(md, res, RiskManager(), reports_dir=Path(td))
            ukey = "NSE_EQ|QUIET"
            bars = [
                m.Bar(
                    ukey, 5, now - timedelta(minutes=5 * (26 - i)),
                    1000.0, 1005.0, 998.0, 1002.0, 1000.0,
                )
                for i in range(26)
            ]
            md.seed_bars(ukey, 5, bars)
            bar = bars[-1]
            prof = cfg.PROFILES["NSE_STOCK"]

            md.quotes[ukey] = m.Quote(ukey, now - timedelta(seconds=18), 1002.0, 1001.5, 1002.5)
            ev_ok, snap_ok = se._check_eligibility_gates(
                prof, m.Lane.NSE_STOCKS, "HDFCBANK", ukey, bar, now, True, now - timedelta(seconds=1), False
            )
            self.assertIsNone(ev_ok)
            self.assertIsNotNone(snap_ok)

            md.quotes[ukey] = m.Quote(ukey, now - timedelta(seconds=60), 1002.0, 1001.5, 1002.5)
            ev_bad, _ = se._check_eligibility_gates(
                prof, m.Lane.NSE_STOCKS, "HDFCBANK", ukey, bar, now, True, now - timedelta(seconds=1), False
            )
            self.assertIsNotNone(ev_bad)
            self.assertEqual(ev_bad.reason_code, "FEED_STALE")
            self.assertIn("u_age=60.0s", ev_bad.detail)

            # 3) Quiet option (18s old) with live 2-way depth passes OPT_QUOTE_STALE
            c = m.Contract(
                "HDFCBANK", "NSE_FO", "NSE_FO|HDFC_OPT", "HDFCBANK26DEC1000CE",
                m.Side.CE, 1000.0, date(2026, 12, 31), 550, 0.05,
            )
            q_opt = m.Quote(
                c.instrument_key, now - timedelta(seconds=18), 35.0, 34.90, 35.00,
                bid_depth=(m.DepthLevel(34.90, 5500),),
                ask_depth=(m.DepthLevel(35.00, 5500),),
                vtt=500_000, delta=0.52,
            )
            rsn, _ = se._check_candidate_liquidity(c, q_opt, prof, "NSE_STOCK", bar, now, [])
            self.assertIsNone(rsn)

    def test_v44_multilot_downsize_before_price_ran_away_and_exit_shadow_freshness(self) -> None:
        from core.pricing import shadow_entry_price
        from strategy.strategy_engine import StrategyEngine

        now = datetime(2026, 12, 22, 11, 40, 0, tzinfo=clock.IST)
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            c = m.Contract(
                "RELIANCE", "NSE_FO", "NSE_FO|REL_OPT_DS", "RELIANCE26DEC1400CE",
                m.Side.CE, 1400.0, date(2026, 12, 29), 500, 0.05,
            )
            prof = cfg.PROFILES["NSE_STOCK"]
            # 1) 2-lot approved signal with only 1-lot top ask depth -> downsizes to 1 lot cleanly
            md = MarketDataStore()
            res = InstrumentResolver(cache_dir=rdir)
            se = StrategyEngine(md, res, RiskManager(), reports_dir=rdir)
            q_1lot = m.Quote(
                c.instrument_key, now, 30.0, bid=29.90, ask=30.00,
                bid_depth=(m.DepthLevel(29.90, 2000),),
                ask_depth=(m.DepthLevel(30.00, 500), m.DepthLevel(33.00, 2000)),
            )
            md.quotes[c.instrument_key] = q_1lot
            bar = m.Bar("NSE_EQ|REL", 5, now - timedelta(minutes=5), 1400.0, 1410.0, 1399.0, 1409.0, 200_000)
            snap = md.snapshot("NSE_EQ|REL", 5)
            sig = m.Signal(
                "SIG_DS1", m.Lane.NSE_STOCKS, "NSE_STOCK", "RELIANCE", m.Side.CE,
                bar.ts, 1409.0, 8.0, "DONCHIAN_5M", c, 30.0, 0.52, 3.0, 1397.0,
            )
            ev, sig_out, verdict_out = se._evaluate_risk_and_chase(
                sig, prof, "NSE_STOCK", m.Lane.NSE_STOCKS, "RELIANCE", m.Side.CE,
                bar, snap, "SIG_DS1", c, q_1lot, [], {}, now, False,
            )
            self.assertIsNotNone(sig_out, ev)
            self.assertIsNotNone(verdict_out)
            assert verdict_out is not None
            self.assertEqual(verdict_out.lots, 1)

            # 2) shadow_entry_price accepts 18s-old 2-way book, rejects 18s-old quote without depth
            q_quiet = m.Quote(
                c.instrument_key, now - timedelta(seconds=18), 30.0, bid=29.90, ask=30.00,
                bid_depth=(m.DepthLevel(29.90, 2000),),
                ask_depth=(m.DepthLevel(30.00, 2000),),
            )
            self.assertEqual(shadow_entry_price(prof, c, q_quiet, now), 30.0)
            q_quiet_no_depth = m.Quote(c.instrument_key, now - timedelta(seconds=18), 30.0, bid=29.90, ask=30.00)
            self.assertIsNone(shadow_entry_price(prof, c, q_quiet_no_depth, now))

            # 3) _execute_exit closes cleanly on 18s-old 2-way book quote
            d = ExpansionDaemon(check_env_exists=False)
            d.positions = PositionManager(reports_dir=rdir)
            d.execution.reports_dir = rdir
            pos = m.Position(
                trade_id="T_EX_QUIET", lane=m.Lane.NSE_STOCKS, profile_key="NSE_STOCK",
                symbol="RELIANCE", contract=c, lots=1, entry_ts=now - timedelta(minutes=5),
                entry_fill=30.0, initial_opt_sl=27.0, current_opt_sl=27.0, opt_risk_pts=3.0,
                underlying_entry=1400.0, underlying_sl=1390.0, peak_bid=31.0, last_live_bid=30.0,
            )
            d.positions.open_positions[pos.trade_id] = pos
            d.md.quotes[c.instrument_key] = q_quiet
            d._execute_exit(pos.trade_id, "EXIT_MANUAL", now)
            self.assertNotIn(pos.trade_id, d.positions.open_positions)


if __name__ == "__main__":
    unittest.main()
