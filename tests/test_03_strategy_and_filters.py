"""v4.4 Strategy Engine, Setups, Contract Selection & Filter Governance Suite."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
import tempfile
import unittest

from core import clock
from core import models as m
from execution.risk_manager import RiskManager
from feed.market_data import MarketDataStore
from strategy.strategy_engine import StrategyEngine


class _FakeResolver:
    def __init__(self, contracts: list[m.Contract]) -> None:
        self._contracts = list(contracts)
        self.ban_symbols: set[str] = set()

    def nearest_valid_expiry(
        self, symbol: str, min_dte: int, as_of: date | None = None
    ) -> date | None:
        for c in self._contracts:
            if c.symbol == symbol:
                return c.expiry
        return date(2027, 1, 15)

    def resolve_strike_band(
        self, symbol: str, underlying_ltp: float, side: m.Side, expiry: date, width: int = 2
    ) -> list[m.Contract]:
        return [c for c in self._contracts if c.symbol == symbol and c.side == side]

    def resolve_strikes(
        self, symbol: str, underlying_ltp: float, side: m.Side, expiry: date
    ) -> tuple[m.Contract | None, m.Contract | None]:
        band = self.resolve_strike_band(symbol, underlying_ltp, side, expiry)
        return (band[0] if band else None, band[1] if len(band) > 1 else None)

    def is_in_fo_ban(self, symbol: str) -> bool:
        return symbol in self.ban_symbols

    def is_in_earnings_blackout(self, symbol: str, today: date) -> bool:
        return False


def _mk_contract(
    symbol: str = "CRUDEOIL",
    ikey: str = "MCX_FO|CRUDE_6000CE",
    strike: float = 6000.0,
    side: m.Side = m.Side.CE,
    lot_size: int = 100,
    exchange: str = "MCX_FO",
) -> m.Contract:
    return m.Contract(
        symbol=symbol,
        exchange=exchange,
        instrument_key=ikey,
        trading_symbol=f"{symbol}_{int(strike)}{side.value}",
        side=side,
        strike=strike,
        expiry=date(2027, 1, 15),
        lot_size=lot_size,
        tick_size=0.10 if exchange == "MCX_FO" else 0.05,
        freeze_qty=10000,
    )


def _mk_quote(
    ikey: str,
    ltp: float,
    bid: float,
    ask: float,
    ts: datetime,
    *,
    bid_qty: int = 1000,
    ask_qty: int = 1000,
    vtt: int = 5000,
    oi: int = 10000,
    atp: float = 0.0,
    delta: float = 0.50,
    iv: float = 30.0,
    vega: float = 4.0,
    ltt_ms: int | None = None,
    session_high: float = 0.0,
    session_low: float = 0.0,
) -> m.Quote:
    return m.Quote(
        instrument_key=ikey,
        ts=ts,
        ltp=ltp,
        bid=bid,
        ask=ask,
        bid_depth=[m.DepthLevel(bid, bid_qty, 3)],
        ask_depth=[m.DepthLevel(ask, ask_qty, 3)],
        vtt=vtt,
        oi=oi,
        atp=atp if atp > 0 else ltp,
        delta=delta,
        iv=iv,
        vega=vega,
        ltt_ms=ltt_ms if ltt_ms is not None else int(ts.timestamp() * 1000),
        session_high=session_high,
        session_low=session_low,
    )


def _seed_breakout_5m_bars(
    md: MarketDataStore,
    ikey: str,
    start_ts: datetime,
    *,
    base_px: float = 6000.0,
    count: int = 28,
    step: float = 1.0,
    bar_pad: float = 4.0,
    breakout_jump: float = 12.0,
    final_vol: float = 2500.0,
) -> m.Bar:
    """Seeds 27 steady trend bars with realistic ATR + 1 clean Donchian breakout bar
    (~1.5-2.0 ATR above VWAP, well below the 3.5 ATR exhaustion cap).
    """
    bars: list[m.Bar] = []
    px = base_px
    for i in range(count):
        ts = start_ts + timedelta(minutes=5 * i)
        if i < count - 1:
            o = px
            c = px + step
            h = c + bar_pad
            lo = o - bar_pad
            vol = 1000.0
        else:
            o = px
            c = px + breakout_jump
            h = c + bar_pad * 0.2
            lo = o - bar_pad * 0.2
            vol = final_vol
        bars.append(
            m.Bar(
                instrument_key=ikey,
                timeframe_min=5,
                ts=ts,
                open=o,
                high=h,
                low=lo,
                close=c,
                volume=vol,
            )
        )
        px = c
    md.seed_bars(ikey, 5, bars[:-1], ema_fast=9, ema_slow=21)
    ser = md.ensure_series(ikey, 5, ema_fast=9, ema_slow=21)
    ser.ingest_closed_bar(bars[-1])
    return bars[-1]


class TestV44StrategyAndFilters(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.reports_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_armed_intrabar_is_disabled_in_v44(self) -> None:
        md = MarketDataStore()
        res = _FakeResolver([])
        rm = RiskManager()
        eng = StrategyEngine(md, res, rm, reports_dir=self.reports_dir)
        now = datetime(2026, 12, 22, 15, 0, 0, tzinfo=clock.IST)
        bar = m.Bar("MCX_FO|CRUDE_FUT", 5, now - timedelta(minutes=5), 6000, 6010, 5995, 6008, 1500)
        self.assertIsNone(
            eng.arm_from_closed_bar("CRUDEOIL", "CRUDEOIL", "MCX_FO|CRUDE_FUT", bar, now, True, now)
        )
        q = _mk_quote("MCX_FO|CRUDE_FUT", 6015.0, 6014.0, 6016.0, now)
        dec, sig, verd = eng.evaluate_armed_intrabar_trigger(
            "CRUDEOIL", "CRUDEOIL", "MCX_FO|CRUDE_FUT", q, now, True, now, {}
        )
        self.assertIsNone(dec)
        self.assertIsNone(sig)
        self.assertIsNone(verd)

    def test_closed_bar_breakout_emits_signal_and_tags_tight_spread_shadow(self) -> None:
        """0->100: clean CRUDEOIL 5m Donchian breakout produces Signal + SPRD_TIGHT_SHADOW tag when spread > 1.0%."""
        md = MarketDataStore()
        u_key = "MCX_FO|CRUDE_FUT"
        opt_key = "MCX_FO|CRUDE_6100CE"
        start_ts = datetime(2026, 12, 22, 13, 30, 0, tzinfo=clock.IST)
        last_bar = _seed_breakout_5m_bars(md, u_key, start_ts, base_px=6000.0, step=1.0, bar_pad=5.0, breakout_jump=12.0)
        now = last_bar.ts + timedelta(minutes=5, seconds=3)

        md.set_daily_levels(u_key, pdh=6100.0, pdl=5950.0, daily_close=6000.0, daily_ema20=5990.0)
        md.on_tick(_mk_quote(u_key, last_bar.close - 5.0, last_bar.close - 5.5, last_bar.close - 4.5, now - timedelta(minutes=5)))
        md.on_tick(_mk_quote(u_key, last_bar.close, last_bar.close - 0.5, last_bar.close + 0.5, now, session_high=last_bar.close + 25.0, session_low=5990.0))

        c = _mk_contract("CRUDEOIL", opt_key, strike=6050.0, lot_size=100)
        opt_q = _mk_quote(
            opt_key,
            ltp=150.0,
            bid=149.10,
            ask=150.90,  # 1.20% rel spread -> triggers SPRD_TIGHT_SHADOW (1.0%) without blocking
            ts=now,
            bid_qty=500,
            ask_qty=500,
            delta=0.52,
            iv=32.0,
        )
        md.on_tick(_mk_quote(opt_key, 149.5, 149.0, 150.0, now - timedelta(minutes=5)))
        md.on_tick(opt_q)

        rm = RiskManager()
        rm.reset_for_day(now.date())
        eng = StrategyEngine(md, _FakeResolver([c]), rm, reports_dir=self.reports_dir)

        dec, sig, verd = eng.evaluate_bar_close(
            "CRUDEOIL", "CRUDEOIL", u_key, last_bar, now, True, now, {}, defer_commit=True
        )
        self.assertIsNotNone(dec)
        self.assertIsNotNone(sig, f"Expected Signal, got decision={dec}")
        self.assertIsNotNone(verd)
        self.assertTrue(verd.approved, f"Expected approved verdict, got {verd}")
        self.assertTrue(
            any("SPRD_TIGHT_SHADOW" in t for t in sig.shadow_tags),
            f"Expected SPRD_TIGHT_SHADOW in {sig.shadow_tags}",
        )
        self.assertGreater(sig.opt_risk_pts, 0.0)
        self.assertLess(sig.underlying_sl, sig.underlying_price)

    def test_stale_option_ltt_over_20s_rejects_contract(self) -> None:
        """v4.4 max_opt_ltt_age_sec=20.0 must reject stale option prints as OPT_QUOTE_STALE."""
        md = MarketDataStore()
        u_key = "MCX_FO|CRUDE_FUT"
        opt_key = "MCX_FO|CRUDE_6100CE"
        start_ts = datetime(2026, 12, 22, 13, 30, 0, tzinfo=clock.IST)
        last_bar = _seed_breakout_5m_bars(md, u_key, start_ts, base_px=6000.0, step=1.0, bar_pad=5.0, breakout_jump=12.0)
        now = last_bar.ts + timedelta(minutes=5, seconds=3)

        md.set_daily_levels(u_key, pdh=6100.0, pdl=5950.0, daily_close=6000.0, daily_ema20=5990.0)
        md.on_tick(_mk_quote(u_key, last_bar.close, last_bar.close - 0.5, last_bar.close + 0.5, now))

        c = _mk_contract("CRUDEOIL", opt_key, strike=6050.0, lot_size=100)
        stale_ltt = int((now - timedelta(seconds=35)).timestamp() * 1000)
        opt_q = _mk_quote(opt_key, 150.0, 149.5, 150.5, now, ltt_ms=stale_ltt)
        md.on_tick(opt_q)

        rm = RiskManager()
        rm.reset_for_day(now.date())
        eng = StrategyEngine(md, _FakeResolver([c]), rm, reports_dir=self.reports_dir)
        dec, sig, _verd = eng.evaluate_bar_close(
            "CRUDEOIL", "CRUDEOIL", u_key, last_bar, now, True, now, {}
        )
        self.assertIsNotNone(dec)
        self.assertIsNone(sig)
        self.assertEqual(dec.status, m.DecisionStatus.REJECTED_ELIGIBILITY)
        self.assertEqual(dec.reason_code, "OPT_QUOTE_STALE")
        self.assertIn("ltt=35s", dec.detail)

    def test_evaporating_bid_blocks_crude_live_but_off_on_natgas(self) -> None:
        """CRUDEOIL has EVAPORATING_BID=LIVE (blocks); NATGASMINI has EVAPORATING_BID=OFF (passes)."""
        for pk, sym, u_key, opt_key, base_px, step, pad, jump, lot in (
            ("CRUDEOIL", "CRUDEOIL", "MCX_FO|CRUDE_FUT", "MCX_FO|CRUDE_6100CE", 6000.0, 1.0, 5.0, 12.0, 100),
            ("NATGASMINI", "NATGASMINI", "MCX_FO|NG_FUT", "MCX_FO|NG_300CE", 300.0, 0.2, 1.0, 2.5, 250),
        ):
            md = MarketDataStore()
            start_ts = datetime(2026, 12, 22, 14, 0, 0, tzinfo=clock.IST)
            last_bar = _seed_breakout_5m_bars(
                md, u_key, start_ts, base_px=base_px, step=step, bar_pad=pad, breakout_jump=jump
            )
            now = last_bar.ts + timedelta(minutes=5, seconds=2)
            md.set_daily_levels(u_key, pdh=base_px + 50, pdl=base_px - 50, daily_close=base_px, daily_ema20=base_px - 5)
            md.on_tick(
                _mk_quote(
                    u_key,
                    last_bar.close,
                    last_bar.close - 0.2,
                    last_bar.close + 0.2,
                    now,
                    session_high=last_bar.close + 10.0,
                    session_low=base_px - 5.0,
                )
            )

            c = _mk_contract(sym, opt_key, strike=round(last_bar.close), lot_size=lot)
            ltp = 120.0 if pk == "CRUDEOIL" else 18.0
            md.on_tick(_mk_quote(opt_key, ltp, ltp - 0.10, ltp + 0.10, now - timedelta(minutes=5)))
            md.on_tick(
                _mk_quote(
                    opt_key,
                    ltp=ltp,
                    bid=ltp - 0.10,
                    ask=ltp + 0.10,
                    ts=now,
                    bid_qty=50,
                    ask_qty=2000,
                    delta=0.50,
                )
            )
            rm = RiskManager()
            rm.reset_for_day(now.date())
            eng = StrategyEngine(md, _FakeResolver([c]), rm, reports_dir=self.reports_dir)
            dec, sig, _verd = eng.evaluate_bar_close(pk, sym, u_key, last_bar, now, True, now, {})
            if pk == "CRUDEOIL":
                self.assertIsNone(sig)
                self.assertEqual(dec.reason_code, "EVAPORATING_BID")
            else:
                self.assertIsNotNone(sig, f"NATGASMINI should not block on EVAPORATING_BID, got {dec}")

    def test_exhaustion_extended_allows_zero_chase_trend_but_blocks_blowoff_chase(self) -> None:
        """v4.4 Phase 2: day-range high (>=0.85) with moderate VWAP (<2.5 ATR) passes on 0R opt drift, blocks on >=0.50R chase."""
        for spike_5m, expect_blocked in ((0.0, False), (25.0, True)):
            md = MarketDataStore()
            u_key = "MCX_FO|CRUDE_FUT"
            opt_key = "MCX_FO|CRUDE_6200CE"
            start_ts = datetime(2026, 12, 22, 13, 30, 0, tzinfo=clock.IST)
            last_bar = _seed_breakout_5m_bars(
                md, u_key, start_ts, base_px=6000.0, step=1.0, bar_pad=5.0, breakout_jump=12.0
            )
            now = last_bar.ts + timedelta(minutes=5, seconds=2)
            md.set_daily_levels(u_key, pdh=6100.0, pdl=5950.0, daily_close=6000.0, daily_ema20=5990.0)
            # Day-range position >= 0.95 (making new highs) while VWAP dist is ~1.8 ATR (< 2.5)
            md.on_tick(
                _mk_quote(
                    u_key,
                    last_bar.close,
                    last_bar.close - 0.5,
                    last_bar.close + 0.5,
                    now,
                    session_high=last_bar.close + 0.5,
                    session_low=5995.0,
                )
            )

            c = _mk_contract("CRUDEOIL", opt_key, strike=6050.0, lot_size=100)
            md.on_tick(
                _mk_quote(opt_key, 150.0 - spike_5m, 149.5 - spike_5m, 150.5 - spike_5m, now - timedelta(minutes=5))
            )
            md.on_tick(_mk_quote(opt_key, 150.0, 149.5, 150.5, now, bid_qty=800, ask_qty=800, delta=0.50))

            rm = RiskManager()
            rm.reset_for_day(now.date())
            eng = StrategyEngine(md, _FakeResolver([c]), rm, reports_dir=self.reports_dir)
            dec, sig, _verd = eng.evaluate_bar_close(
                "CRUDEOIL", "CRUDEOIL", u_key, last_bar, now, True, now, {}
            )
            if expect_blocked:
                self.assertIsNone(sig, "Expected EXHAUSTION_EXTENDED blowoff chase block")
                self.assertEqual(dec.reason_code, "EXHAUSTION_EXTENDED")
            else:
                self.assertIsNotNone(sig, f"Expected zero-chase trend day to pass, got {dec}")

    def test_outside_entry_window_rejected(self) -> None:
        md = MarketDataStore()
        u_key = "MCX_FO|CRUDE_FUT"
        start_ts = datetime(2026, 12, 22, 9, 0, 0, tzinfo=clock.IST)
        last_bar = _seed_breakout_5m_bars(md, u_key, start_ts, base_px=6000.0, step=1.0, bar_pad=5.0, breakout_jump=12.0)
        # 11:20 IST is before CRUDEOIL entry_start_hhmm (13:30 / 17:30 winter)
        early_now = last_bar.ts + timedelta(minutes=5, seconds=2)
        md.on_tick(_mk_quote(u_key, last_bar.close, last_bar.close - 0.5, last_bar.close + 0.5, early_now))
        rm = RiskManager()
        rm.reset_for_day(early_now.date())
        eng = StrategyEngine(md, _FakeResolver([]), rm, reports_dir=self.reports_dir)
        dec, sig, _verd = eng.evaluate_bar_close(
            "CRUDEOIL", "CRUDEOIL", u_key, last_bar, early_now, True, early_now, {}
        )
        self.assertIsNone(sig)
        self.assertEqual(dec.reason_code, "OUTSIDE_WINDOW")


if __name__ == "__main__":
    unittest.main()
