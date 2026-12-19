"""Reproducible baseline verification tests for audit Clusters 1, 3, and 4."""

from __future__ import annotations

from datetime import date, datetime, timezone
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.error
import warnings

from core import clock
from core import config as cfg
from core import models as m
from core.pricing import book_price, round_to_tick
from dashboard import analytics
from feed import candle_fetcher
from shadow.shadow_lab import ShadowPosition, ShadowStrategyLab


class TestAuditBaseline(unittest.TestCase):
    def test_cluster1_underperforming_lane_card_no_name_error(self) -> None:
        prof = cfg.PROFILES["NSE_STOCK"]
        card = analytics._build_underperforming_lane_card(
            lane_key="NSE_STOCKS",
            lane_name="NSE Stock Options",
            profile_key="NSE_STOCK",
            prof=prof,
            n=25,
            pf=0.80,
            exp_r=-0.20,
            net=-5000.0,
            best_exit_meta=None,
        )
        self.assertEqual(card["action"], "ANOMALY")
        self.assertEqual(card["target_profile"], "NSE_STOCK")
        self.assertTrue(len(card["changes"]) >= 2)

    def test_cluster1_shadow_lab_preserves_stage2_ofi_lock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lab = ShadowStrategyLab(reports_dir=Path(td))
            c = m.Contract(
                "CRUDEOIL",
                "MCX_FO",
                "MCX_FO|C_OFI",
                "CRUDEOIL6000CE",
                m.Side.CE,
                6000.0,
                date(2026, 12, 31),
                100,
                0.10,
            )
            now = datetime(2026, 12, 18, 18, 0, tzinfo=clock.IST)
            pos = ShadowPosition(
                shadow_id="SHD_OFI",
                category="GHOST",
                tag="GHOST:TEST",
                lane=m.Lane.MCX_CRUDE,
                profile_key="CRUDEOIL",
                symbol="CRUDEOIL",
                contract=c,
                entry_ts=now,
                entry_fill=100.0,
                entry_charges_inr=40.0,
                peak_bid=114.0,
                last_live_bid=114.0,
                opt_risk_pts=10.0,
                initial_opt_sl=90.0,
                current_opt_sl=111.0,
                underlying_entry=6000.0,
                underlying_sl=5960.0,
                active_rung=2,
                exit_stage="STAGE2_OFI_LOCK",
                mfe_r=1.4,
            )
            prof = cfg.PROFILES["CRUDEOIL"]
            lab._update_shadow_floor(pos, prof, live_bid=114.0, be_buf=1.0)
            self.assertEqual(pos.exit_stage, "STAGE2_OFI_LOCK")

    def test_cluster3_quote_is_fresh_handles_naive_and_aware(self) -> None:
        aware_ts = datetime(2026, 12, 18, 12, 0, 0, tzinfo=clock.IST)
        naive_now = datetime(2026, 12, 18, 12, 0, 5)
        q_aware = m.Quote("NSE_FO|T1", aware_ts, ltp=100.0, bid=99.9, ask=100.1)
        self.assertTrue(q_aware.is_fresh(naive_now, 10.0))

        naive_ts = datetime(2026, 12, 18, 12, 0, 0)
        aware_now = datetime(2026, 12, 18, 12, 0, 5, tzinfo=clock.IST)
        q_naive = m.Quote("NSE_FO|T2", naive_ts, ltp=100.0, bid=99.9, ask=100.1)
        self.assertTrue(q_naive.is_fresh(aware_now, 10.0))

        # Cross-timezone aware timestamps still work accurately
        utc_now = aware_ts.astimezone(timezone.utc)
        self.assertTrue(q_aware.is_fresh(utc_now, 10.0))

    def test_cluster3_round_to_tick_rejects_non_finite(self) -> None:
        for bad in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(ValueError):
                round_to_tick(bad, 0.05)
        with self.assertRaises(ValueError):
            round_to_tick(100.0, float("nan"))

    def test_cluster3_book_price_chase_guard_when_top_quote_zero(self) -> None:
        c = m.Contract(
            "CRUDEOIL",
            "MCX_FO",
            "MCX_FO|C_ZERO",
            "CRUDEOIL6000CE",
            m.Side.CE,
            6000.0,
            date(2026, 12, 31),
            100,
            0.10,
        )
        now = datetime(2026, 12, 18, 18, 0, tzinfo=clock.IST)
        q_buy = m.Quote(
            "MCX_FO|C_ZERO",
            now,
            ltp=100.0,
            bid=0.0,
            ask=0.0,
            ask_depth=(m.DepthLevel(100.0, 1), m.DepthLevel(120.0, 5)),
        )
        # With ask==0, reference price falls back to level 1 (100.0); 120.0 is 200 ticks away (> MAX_CHASE_TICKS)
        self.assertIsNone(book_price(q_buy, c, m.OrderSide.BUY, 2))
        self.assertEqual(book_price(q_buy, c, m.OrderSide.BUY, 1), 100.0)

        q_sell = m.Quote(
            "MCX_FO|C_ZERO",
            now,
            ltp=100.0,
            bid=0.0,
            ask=0.0,
            bid_depth=(m.DepthLevel(100.0, 1), m.DepthLevel(80.0, 5)),
        )
        self.assertIsNone(book_price(q_sell, c, m.OrderSide.SELL, 2))
        self.assertEqual(book_price(q_sell, c, m.OrderSide.SELL, 1), 100.0)

    def test_cluster4_candle_fetcher_closes_http_error(self) -> None:
        closed_flags: list[bool] = []

        class TrackingHTTPError(urllib.error.HTTPError):
            def close(self) -> None:  # type: ignore[override]
                closed_flags.append(True)
                super().close()

        def _fake_open(_req, timeout=15):
            raise TrackingHTTPError(
                "mock-candle-url",
                401,
                "Unauthorized",
                hdrs={},  # type: ignore[arg-type]
                fp=io.BytesIO(b"{}"),
            )

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            with (
                patch("feed.candle_fetcher.read_access_token_readonly", return_value="tok"),
                patch("feed.candle_fetcher.https_urlopen", side_effect=_fake_open),
            ):
                bars = candle_fetcher.fetch_v3_candles("NSE_INDEX|Nifty 50", "minutes", "5", 1)
        self.assertEqual(bars, [])
        self.assertEqual(len(closed_flags), 2)
        res_warns = [w for w in caught if issubclass(w.category, ResourceWarning)]
        self.assertEqual(res_warns, [])


if __name__ == "__main__":
    unittest.main()
