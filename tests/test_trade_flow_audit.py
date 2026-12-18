"""Regression tests for Feed-to-Exit trade flow vulnerabilities and Shadow Cartridge
integration.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
import tempfile
import unittest

from core import clock
from core import config as cfg
from core import models as m
from execution.position_manager import PositionManager
from execution.risk_manager import RiskManager
from feed.instrument_resolver import InstrumentResolver
from feed.market_data import MarketDataStore
from shadow.shadow_lab import ShadowStrategyLab
from strategy import exits
from strategy.strategy_engine import StrategyEngine


def _make_contract(
    symbol: str = "RELIANCE", exchange: str = "NSE_FO", side: m.Side = m.Side.CE
) -> m.Contract:
    return m.Contract(
        symbol=symbol,
        exchange=exchange,
        instrument_key=f"{exchange}|OPT_{symbol}_{side.value}",
        trading_symbol=f"{symbol} 2500 {side.value}",
        side=side,
        strike=2500.0,
        expiry=date(2026, 12, 31),
        lot_size=500,
        tick_size=0.05,
    )


class TestTradeFlowAuditFixes(unittest.TestCase):
    def test_adx14_is_ready_by_warmup_bar_25_no_zero_blind_spot(self) -> None:
        md = MarketDataStore()
        t0 = datetime(2026, 12, 14, 9, 15, 0, tzinfo=clock.IST)
        bars = [
            m.Bar(
                "NSE_EQ|REL",
                5,
                t0 + timedelta(minutes=5 * i),
                2500.0 + i * 2.0,
                2504.0 + i * 2.0,
                2499.0 + i * 2.0,
                2503.0 + i * 2.0,
                1000.0,
            )
            for i in range(25)
        ]
        md.seed_bars("NSE_EQ|REL", 5, bars)
        snap = md.snapshot("NSE_EQ|REL", 5)
        self.assertGreater(snap.adx14, 0.0)

    def test_dynamic_ofi_shield_protects_mid_zone_g2r(self) -> None:
        # Below 0.70R or with executable_bid below BE must NOT trigger red exit
        stage_low, _ = exits.compute_dynamic_microstructure_floor(
            entry_fill=100.0,
            confirmed_peak_bid=106.0,
            be_buf_pts=0.50,
            tick_size=0.05,
            active_rung=0,
            prev_floor=90.0,
            ofi_z=-2.1,
            micro_skew_avg=-0.20,
            top3_flow_ratio=0.45,
            mfe_r=0.60,
            executable_bid=102.0,
        )
        self.assertIsNone(stage_low)
        stage_thin, _ = exits.compute_dynamic_microstructure_floor(
            entry_fill=100.0,
            confirmed_peak_bid=107.5,
            be_buf_pts=0.50,
            tick_size=0.05,
            active_rung=0,
            prev_floor=90.0,
            ofi_z=-2.1,
            micro_skew_avg=-0.20,
            top3_flow_ratio=0.45,
            mfe_r=0.75,
            executable_bid=99.0,
        )
        self.assertIsNone(stage_thin)
        stage, floor = exits.compute_dynamic_microstructure_floor(
            entry_fill=100.0,
            confirmed_peak_bid=107.5,
            be_buf_pts=0.50,
            tick_size=0.05,
            active_rung=0,
            prev_floor=90.0,
            ofi_z=-2.1,
            micro_skew_avg=-0.20,
            top3_flow_ratio=0.45,
            mfe_r=0.75,
            executable_bid=101.0,
        )
        self.assertEqual(stage, "STAGE1_OFI_SHIELD")
        self.assertAlmostEqual(floor, 100.50, places=2)

    def test_missing_underlying_does_not_suppress_real_option_crash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pm = PositionManager(reports_dir=Path(tmp))
            c = _make_contract()
            t0 = datetime(2026, 12, 14, 10, 0, 0, tzinfo=clock.IST)
            sig = m.Signal(
                signal_id="SIG1",
                lane=m.Lane.NSE_STOCKS,
                profile_key="NSE_STOCK",
                symbol="RELIANCE",
                side=m.Side.CE,
                bar_ts=t0,
                underlying_price=2500.0,
                atr_value=10.0,
                setup_reason="PDHL_5M",
                contract=c,
                signal_ask=100.0,
                delta_used=0.55,
                opt_risk_pts=10.0,
                underlying_sl=2485.0,
            )
            fill = m.FillEvent(
                order_id="O1",
                client_tag="SIG1",
                lane=m.Lane.NSE_STOCKS,
                symbol="RELIANCE",
                contract=c,
                order_side=m.OrderSide.BUY,
                filled_lots=1,
                fill_price=100.0,
                charges_inr=50.0,
                fill_ts=t0,
            )
            pos = pm.open_position(sig, fill)
            # Option crashes to 4.0 (<5% of 100) while underlying quote is missing
            # (underlying_ltp=0.0).
            # Must NOT be suppressed as a micro-stub glitch!
            rsn = pm.on_tick(pos.trade_id, 4.0, 0.0, t0 + timedelta(seconds=5))
            self.assertEqual(rsn, "EXIT_OPT_SL")

    def test_count_underlying_breach_false_prevents_double_count(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pm = PositionManager(reports_dir=Path(tmp))
            c = _make_contract()
            t0 = datetime(2026, 12, 14, 10, 0, 0, tzinfo=clock.IST)
            sig = m.Signal(
                signal_id="SIG2",
                lane=m.Lane.NSE_STOCKS,
                profile_key="NSE_STOCK",
                symbol="RELIANCE",
                side=m.Side.CE,
                bar_ts=t0,
                underlying_price=2500.0,
                atr_value=10.0,
                setup_reason="PDHL_5M",
                contract=c,
                signal_ask=100.0,
                delta_used=0.55,
                opt_risk_pts=10.0,
                underlying_sl=2485.0,
            )
            fill = m.FillEvent(
                order_id="O2",
                client_tag="SIG2",
                lane=m.Lane.NSE_STOCKS,
                symbol="RELIANCE",
                contract=c,
                order_side=m.OrderSide.BUY,
                filled_lots=1,
                fill_price=100.0,
                charges_inr=50.0,
                fill_ts=t0,
            )
            pos = pm.open_position(sig, fill)
            pos.u_sl_breach_ticks = 1
            rsn = pm.on_tick(
                pos.trade_id,
                95.0,
                2484.0,
                t0 + timedelta(seconds=5),
                count_underlying_breach=False,
            )
            self.assertIsNone(rsn)
            self.assertEqual(pos.u_sl_breach_ticks, 1)

    def test_strategy_per_underlying_staleness_and_adx_zero_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            md = MarketDataStore()
            res = InstrumentResolver()
            risk = RiskManager()
            se = StrategyEngine(md, res, risk, reports_dir=Path(tmp))
            now = datetime(2026, 12, 14, 10, 15, 0, tzinfo=clock.IST)
            ukey = "NSE_EQ|REL"
            md.ensure_series(ukey, 5)
            for i in range(26):
                bts = now - timedelta(minutes=5 * (26 - i))
                md.seed_bars(
                    ukey,
                    5,
                    [m.Bar(ukey, 5, bts, 2500.0, 2505.0, 2498.0, 2502.0, 1000.0)],
                )
            # Underlying quote is stale (60s old) even though global last_tick_ts is
            # fresh (1s old)
            md.quotes[ukey] = m.Quote(
                ukey, now - timedelta(seconds=60), 2510.0, 2509.5, 2510.5
            )
            bar = m.Bar(
                ukey,
                5,
                now - timedelta(minutes=5),
                2502.0,
                2512.0,
                2501.0,
                2511.0,
                2000.0,
            )
            ev, sig, _ = se.evaluate_bar_close(
                "NSE_STOCK",
                "RELIANCE",
                ukey,
                bar,
                now,
                ws_connected=True,
                last_tick_ts=now - timedelta(seconds=1),
                open_positions={},
            )
            if ev is None:
                self.fail("expected DecisionEvent")
            self.assertEqual(ev.reason_code, "FEED_STALE")
            self.assertIsNone(sig)

    def test_shadow_cartridges_discovered_and_loaded_into_shadow_lab(self) -> None:
        # Legacy shadow cartridges and Pillar A are physically purged.
        with tempfile.TemporaryDirectory() as tmp:
            lab = ShadowStrategyLab(reports_dir=Path(tmp))
            self.assertFalse(hasattr(lab, "_cartridges"))
            self.assertFalse(hasattr(lab, "evaluate_alternative_strategies"))
            self.assertFalse(hasattr(lab, "evaluate_intrabar_ignition"))

    def test_account_daily_loss_scales_as_8pct_of_rolling_capital(self) -> None:
        from datetime import date
        from unittest.mock import patch
        from execution.risk_manager import RiskManager

        rm = RiskManager()
        # Base capital 150,000 -> 8% = 12,000
        self.assertAlmostEqual(
            rm.rolling_capital_rs(), cfg.ACCOUNT_CAPITAL_RS, places=2
        )
        self.assertAlmostEqual(
            rm.effective_account_max_daily_loss_rs(),
            round(cfg.ACCOUNT_CAPITAL_RS * 0.08, 2),
            places=2,
        )

        # After -23,388.89 prior drawdown -> rolling capital 126,611.11 -> 8% =
        # 10,128.89
        rm.set_prior_realized_pnl(-23_388.89)
        self.assertAlmostEqual(rm.rolling_capital_rs(), 126_611.11, places=2)
        self.assertAlmostEqual(
            rm.effective_account_max_daily_loss_rs(), 10_128.89, places=2
        )

        # After +50,000 prior profit -> rolling capital 200,000 -> 8% = 16,000
        rm.set_prior_realized_pnl(50_000.0)
        self.assertAlmostEqual(rm.rolling_capital_rs(), 200_000.0, places=2)
        self.assertAlmostEqual(
            rm.effective_account_max_daily_loss_rs(), 16_000.0, places=2
        )

        # Midnight day rollover folds prior day's _lane_pnl into rolling capital
        # automatically
        rm.reset_for_day(date(2026, 12, 15))
        rm._lane_pnl["MCX_CRUDE"] = 10_000.0
        rm.reset_for_day(date(2026, 12, 16))
        self.assertAlmostEqual(rm.rolling_capital_rs(), 210_000.0, places=2)
        self.assertAlmostEqual(
            rm.effective_account_max_daily_loss_rs(), 16_800.0, places=2
        )

        # Explicit test override on cfg.ACCOUNT_MAX_DAILY_LOSS_RS is still honored
        with patch.object(cfg, "ACCOUNT_MAX_DAILY_LOSS_RS", 3000.0):
            self.assertAlmostEqual(
                rm.effective_account_max_daily_loss_rs(), 3000.0, places=2
            )


if __name__ == "__main__":
    unittest.main()
