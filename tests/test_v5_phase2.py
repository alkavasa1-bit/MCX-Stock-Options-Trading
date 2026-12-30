"""Deterministic unit tests for V5.1 Phase 2: symbol overlay & dual-cartridge MicroEngine.

Zero network calls, zero live broker calls, zero mutations to live runtime data.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
from typing import List
import unittest

import trading_params as tp
from core import clock
from core import config as cfg
from core import models as m
from feed.market_data import MarketDataStore
from shadow.shadow_lab import ShadowStrategyLab
from strategy.micro_engine import MicroEngine


def _ist(y: int, mo: int, d: int, h: int, mi: int, s: int = 0) -> datetime:
    return datetime(y, mo, d, h, mi, s, tzinfo=clock.IST)


def _opt_contract(
    symbol: str,
    exchange: str,
    side: m.Side,
    strike: float,
    *,
    lot_size: int = 100,
    tick_size: float = 0.1,
) -> m.Contract:
    return m.Contract(
        symbol=symbol,
        exchange=exchange,
        instrument_key=f"{exchange}|{symbol}_{int(strike)}_{side.value}",
        trading_symbol=f"{symbol}27JAN{int(strike)}{side.value}",
        side=side,
        strike=strike,
        expiry=date(2027, 1, 20),
        lot_size=lot_size,
        tick_size=tick_size,
        freeze_qty=50,
    )


def _seed_bullish_opt_flow(
    md: MarketDataStore, contract: m.Contract, t0: datetime, *, delta: float = 0.55
) -> m.Quote:
    """Seeds >60s of coherent bullish option ticks so ofi_ready + cvd_180s_ready pass."""
    last_q: m.Quote | None = None
    for i, (bid, bq, ask, aq, ltp, vtt) in enumerate(
        [
            (99.5, 10, 100.5, 12, 100.5, 100),
            (99.6, 12, 100.6, 11, 100.6, 105),
            (99.7, 15, 100.7, 10, 100.7, 110),
            (99.8, 18, 100.8, 9, 100.8, 115),
            (99.9, 20, 100.9, 8, 100.9, 120),
            (100.0, 25, 101.0, 7, 101.0, 125),
        ]
    ):
        ts = t0 + timedelta(seconds=i * 15)  # 0..75s
        q = m.Quote(
            instrument_key=contract.instrument_key,
            ts=ts,
            ltp=ltp,
            bid=bid,
            ask=ask,
            bid_depth=(m.DepthLevel(bid, bq),),
            ask_depth=(m.DepthLevel(ask, aq),),
            ltt_ms=int(ts.timestamp() * 1000),
            ltq=5,
            vtt=vtt,
            oi=5000 + i * 100,
            delta=delta if contract.side == m.Side.CE else -delta,
            gamma=0.002,
            theta=-1.2,
        )
        # Bypass wall-clock future-tick check in MarketDataStore.on_tick by feeding _MicroTracker directly
        # and updating md.quotes directly for deterministic timestamps.
        from feed.market_data import _MicroTracker

        tr = md._micro.get(contract.instrument_key)
        if tr is None:
            tr = _MicroTracker(contract.instrument_key)
            md._micro[contract.instrument_key] = tr
        tr.on_tick(q, 5)
        md.quotes[contract.instrument_key] = q
        last_q = q
    assert last_q is not None
    return last_q


def _make_stub_resolver(symbol: str, exchange: str, strikes: List[float]):
    def _resolve_band(sym: str, spot: float, side: m.Side, exp: date, width: int = 3):
        return [
            _opt_contract(sym, exchange, side, st)
            for st in strikes
        ]

    def _resolve_strikes(sym: str, spot: float, side: m.Side, exp: date):
        atm = _opt_contract(sym, exchange, side, min(strikes, key=lambda s: abs(s - spot)))
        itm_strike = atm.strike - 100.0 if side == m.Side.CE else atm.strike + 100.0
        itm = _opt_contract(sym, exchange, side, itm_strike)
        return atm, itm

    return SimpleNamespace(
        resolve_aligned_expiry=lambda sym, min_dte, d: date(2027, 1, 20),
        resolve_strike_band=_resolve_band,
        resolve_strikes=_resolve_strikes,
        session_window_for=lambda d, ex: None,
        is_in_fo_ban=lambda sym: False,
        is_in_earnings_blackout=lambda sym, d: False,
    )


class TestSymbolAndMicroProfiles(unittest.TestCase):
    def test_symbol_profile_overlay_and_unbiased_micro_profiles(self) -> None:
        cfg.validate_config(check_env_exists=False)
        # All 8 NSE stocks carry explicit per-instrument R-rung overlays
        for sym in cfg.STOCK_UNIVERSE:
            self.assertIn(sym, cfg.SYMBOL_PROFILES)
        self.assertEqual(cfg.get_symbol_profile("SUNPHARMA", "NSE_STOCK").rung3_target_r, 0.0)
        self.assertEqual(cfg.get_symbol_profile("LT", "NSE_STOCK").rung3_target_r, 0.0)
        self.assertEqual(cfg.get_symbol_profile("INFY", "NSE_STOCK").rung3_target_r, 1.90)
        self.assertEqual(cfg.get_symbol_profile("ICICIBANK", "NSE_STOCK").rung3_target_r, 1.50)

        bad_params = SimpleNamespace(**{k: getattr(tp, k) for k in dir(tp) if k.isupper()})
        bad_params.MICRO_SYMBOL_PROFILES = {
            **tp.MICRO_SYMBOL_PROFILES,
            "CRUDEOIL": {"max_fee_drag_pct_1r": 0.12},
        }
        with self.assertRaises(cfg.ConfigValidationError):
            cfg.validate_config(check_env_exists=False, params_mod=bad_params)

        # All 10 instruments resolve and shadow BOTH cartridges unbiased
        all_syms = ("CRUDEOIL", "NATGASMINI") + tuple(cfg.STOCK_UNIVERSE)
        self.assertEqual(len(all_syms), 10)
        for sym in all_syms:
            mp = cfg.get_micro_profile(sym)
            self.assertEqual(
                set(mp.allowed_micro_setups),
                {"MICRO_LEVEL_IGNITION", "MICRO_SWEEP_REVERSAL"},
            )
            self.assertGreaterEqual(mp.max_fee_drag_pct_1r, 1.0)
            self.assertEqual(mp.entry_start_hhmm < mp.entry_end_hhmm, True)


class TestMicroEngineDualCartridges(unittest.TestCase):
    def test_level_ignition_break_hold_dedup_and_oi_wall_rejection(self) -> None:
        md = MarketDataStore()
        u_key = "MCX_FO|CRUDE_FUT"
        md.set_daily_levels(u_key, pdh=6000.0, pdl=5800.0, daily_close=5950.0, daily_ema20=5900.0)
        s = md.ensure_series(u_key, 5)
        t0 = _ist(2027, 1, 6, 16, 0)
        for i in range(15):
            bts = t0 - timedelta(minutes=(15 - i) * 5)
            s.ingest_closed_bar(
                m.Bar(u_key, 5, bts, 5950.0, 5980.0, 5940.0, 5970.0, 100.0)
            )
        resolver = _make_stub_resolver("CRUDEOIL", "MCX_FO", [5900.0, 6000.0, 6100.0])
        ce_6000 = _opt_contract("CRUDEOIL", "MCX_FO", m.Side.CE, 6000.0)
        opt_q = _seed_bullish_opt_flow(md, ce_6000, t0, delta=0.55)
        eval_t = opt_q.ts

        with tempfile.TemporaryDirectory() as tmp:
            sh_lab = ShadowStrategyLab(
                Path(tmp),
                ghosts_filename="shadow_micro_trades.jsonl",
                state_filename="open_shadow_micro.json",
            )
            eng = MicroEngine(md, resolver, shadow_lab=sh_lab)

            # Tick 1 above PDH (6000): starts hold timer, must NOT fire yet
            uq1 = m.Quote(u_key, eval_t, 6008.0, 6007.0, 6009.0, ltt_ms=int(eval_t.timestamp() * 1000))
            self.assertEqual(eng.on_underlying_tick("CRUDEOIL", "CRUDEOIL", u_key, uq1, eval_t), [])

            # Refresh option quote freshness at +10s so break_hold_sec=8s passes
            t_fire = eval_t + timedelta(seconds=10)
            opt_q2 = m.Quote(
                **{**opt_q.__dict__, "ts": t_fire, "ltp": 101.2, "bid": 100.2, "ask": 101.2, "vtt": 130, "ltt_ms": int(t_fire.timestamp() * 1000)}
            )
            md._micro[ce_6000.instrument_key].on_tick(opt_q2, 5)
            md.quotes[ce_6000.instrument_key] = opt_q2
            uq2 = m.Quote(u_key, t_fire, 6009.0, 6008.0, 6010.0, ltt_ms=int(t_fire.timestamp() * 1000))
            sigs = eng.on_underlying_tick("CRUDEOIL", "CRUDEOIL", u_key, uq2, t_fire)
            self.assertEqual(len(sigs), 1)
            self.assertEqual(sigs[0].setup_reason, "MICRO_LEVEL_IGNITION")
            self.assertEqual(sigs[0].side, m.Side.CE)
            self.assertIn("ctx_er_13", sigs[0].entry_telemetry)
            self.assertIn("strike_score_v5", sigs[0].entry_telemetry)
            self.assertEqual(len(sh_lab.open_shadows), 1)

            # Re-evaluating same 15m bucket is deduplicated
            t_dup = t_fire + timedelta(seconds=5)
            uq3 = m.Quote(u_key, t_dup, 6010.0, 6009.0, 6011.0, ltt_ms=int(t_dup.timestamp() * 1000))
            self.assertEqual(eng.on_underlying_tick("CRUDEOIL", "CRUDEOIL", u_key, uq3, t_dup), [])

            # Closing writes strictly to shadow_micro_trades.jsonl (not shadow_ghosts.jsonl)
            sid = next(iter(sh_lab.open_shadows))
            sh_lab._close_shadow(sid, 108.0, "EXIT_RUNG1_FLOOR", t_dup + timedelta(minutes=2))
            self.assertTrue((Path(tmp) / "shadow_micro_trades.jsonl").is_file())
            self.assertFalse((Path(tmp) / "shadow_ghosts.jsonl").exists())
            saved = json.loads((Path(tmp) / "shadow_micro_trades.jsonl").read_text(encoding="utf-8").strip())
            self.assertEqual(saved["setup_reason"], "MICRO_LEVEL_IGNITION")

        # OI wall right ahead (6010 vs spot 6009, <0.30%) blocks entry
        md2 = MarketDataStore()
        md2.set_daily_levels(u_key, pdh=6000.0, pdl=5800.0, daily_close=5950.0, daily_ema20=5900.0)
        s2 = md2.ensure_series(u_key, 5)
        for i in range(15):
            bts = t0 - timedelta(minutes=(15 - i) * 5)
            s2.ingest_closed_bar(m.Bar(u_key, 5, bts, 5950.0, 5980.0, 5940.0, 5970.0, 100.0))
        res2 = _make_stub_resolver("CRUDEOIL", "MCX_FO", [5900.0, 6000.0, 6010.0])
        opt_q_w = _seed_bullish_opt_flow(md2, _opt_contract("CRUDEOIL", "MCX_FO", m.Side.CE, 6010.0), t0, delta=0.50)
        eng2 = MicroEngine(md2, res2)
        eng2.on_underlying_tick("CRUDEOIL", "CRUDEOIL", u_key, m.Quote(u_key, opt_q_w.ts, 6008.0, 6007.0, 6009.0), opt_q_w.ts)
        tf = opt_q_w.ts + timedelta(seconds=10)
        self.assertEqual(
            eng2.on_underlying_tick("CRUDEOIL", "CRUDEOIL", u_key, m.Quote(u_key, tf, 6009.0, 6008.0, 6010.0), tf),
            [],
        )

    def test_sweep_reversal_reclaim_and_fresh_strike_readiness_guard(self) -> None:
        md = MarketDataStore()
        u_key = "MCX_FO|NATGAS_FUT"
        md.set_daily_levels(u_key, pdh=300.0, pdl=250.0, daily_close=270.0, daily_ema20=270.0)
        s = md.ensure_series(u_key, 5)
        t0 = _ist(2027, 1, 6, 16, 0)
        for i in range(15):
            bts = t0 - timedelta(minutes=(15 - i) * 5)
            s.ingest_closed_bar(m.Bar(u_key, 5, bts, 265.0, 275.0, 260.0, 268.0, 100.0))
        res = _make_stub_resolver("NATGASMINI", "MCX_FO", [245.0, 250.0, 255.0])
        ce_250 = _opt_contract("NATGASMINI", "MCX_FO", m.Side.CE, 250.0)
        opt_q = _seed_bullish_opt_flow(md, ce_250, t0, delta=0.55)
        eng = MicroEngine(md, res)

        # Step 1: sweep below PDL (250 -> 247)
        ts1 = opt_q.ts
        self.assertEqual(
            eng.on_underlying_tick("NATGASMINI", "NATGASMINI", u_key, m.Quote(u_key, ts1, 247.0, 246.8, 247.2), ts1),
            [],
        )
        # Step 2: reclaim back above PDL (252) within 90s
        ts2 = ts1 + timedelta(seconds=10)
        opt_q2 = m.Quote(
            **{**opt_q.__dict__, "ts": ts2, "ltp": 101.2, "bid": 100.2, "ask": 101.2, "vtt": 130, "ltt_ms": int(ts2.timestamp() * 1000)}
        )
        md._micro[ce_250.instrument_key].on_tick(opt_q2, 5)
        md.quotes[ce_250.instrument_key] = opt_q2
        sigs = eng.on_underlying_tick("NATGASMINI", "NATGASMINI", u_key, m.Quote(u_key, ts2, 252.0, 251.8, 252.2), ts2)
        self.assertEqual(len(sigs), 1)
        self.assertEqual(sigs[0].setup_reason, "MICRO_SWEEP_REVERSAL")
        self.assertEqual(sigs[0].side, m.Side.CE)

        # Readiness guard: unready fresh strike (<60s cvd_180s history) must NOT fire
        md_fresh = MarketDataStore()
        md_fresh.set_daily_levels(u_key, pdh=300.0, pdl=250.0, daily_close=270.0, daily_ema20=270.0)
        s_f = md_fresh.ensure_series(u_key, 5)
        for i in range(15):
            bts = t0 - timedelta(minutes=(15 - i) * 5)
            s_f.ingest_closed_bar(m.Bar(u_key, 5, bts, 265.0, 275.0, 260.0, 268.0, 100.0))
        q_fresh = m.Quote(
            ce_250.instrument_key,
            ts2,
            101.0,
            100.0,
            101.0,
            bid_depth=(m.DepthLevel(100.0, 20),),
            ask_depth=(m.DepthLevel(101.0, 5),),
            ltt_ms=int(ts2.timestamp() * 1000),
            ltq=5,
            vtt=50,
            delta=0.55,
        )
        md_fresh.quotes[ce_250.instrument_key] = q_fresh
        eng_f = MicroEngine(md_fresh, res)
        eng_f.on_underlying_tick("NATGASMINI", "NATGASMINI", u_key, m.Quote(u_key, ts1, 247.0, 246.8, 247.2), ts1)
        self.assertEqual(
            eng_f.on_underlying_tick("NATGASMINI", "NATGASMINI", u_key, m.Quote(u_key, ts2, 252.0, 251.8, 252.2), ts2),
            [],
        )


if __name__ == "__main__":
    unittest.main()
