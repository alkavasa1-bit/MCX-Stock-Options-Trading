"""1-File Plug-and-Play Shadow Challenger: VWAP-Shielded Clean-Book Momentum Breakout.

Built directly from real-data forensics (`reports/trades.jsonl` N=107 + `reports/shadow_ghosts.jsonl` N=274):
- Eliminates the 4 verified negative-expectancy entry drags:
  * VWAP_EXTENDED (-Rs17,776.52 across 51 trades)
  * EVAPORATING_BID (-Rs12,655.88 across 31 trades)
  * LOW_EFFICIENCY (-Rs11,132.80 across 60 trades)
  * OPT_BELOW_ATP (0% WR, -Rs5,583.69) & SPOOFED_BOOK (-Rs4,926.65)
- Removes the counterproductive OVEREXTENDED cap (which blocked +Rs3,265 combined live+ghost momentum alpha)
  whenever directional efficiency, relative strength, and option orderbook quality are all clean.
- Protects >=0.55R winners with a cost-aware Green-to-Red Shield ratchet.

Delete-File Isolation: deleting this file cleanly removes the challenger with zero broken imports.
"""
from __future__ import annotations

from typing import Any, Dict, Tuple

from shadow.cartridges import ShadowCartridgeDecision


class VwapShieldBreakoutChallenger:
    """Clean-book breakout challenger that enforces verified toxic-filter shields without choking strong breakouts."""

    name: str = "VWAP_SHIELD_BREAKOUT_V1"
    version: str = "1.0.0"
    lanes: Tuple[str, ...] = ("MCX_CRUDE", "MCX_NATGAS", "NSE_STOCKS")

    def __init__(self) -> None:
        self._trades: int = 0
        self._consec_losses: int = 0

    def record_outcome(self, net_r: float) -> None:
        self._trades += 1
        if net_r < 0:
            self._consec_losses += 1
        else:
            self._consec_losses = 0

    def evaluate_entry(self, state: Dict[str, Any]) -> ShadowCartridgeDecision:
        lane = str(state.get("lane") or "").upper()
        if lane not in self.lanes:
            return ShadowCartridgeDecision(action="HOLD", reason="LANE_UNSUPPORTED")

        er_13 = float(state.get("er_13", 0.0) or 0.0)
        adx14 = float(state.get("adx14", 0.0) or 0.0)
        vwap_ext_atr = abs(float(state.get("vwap_ext_atr", 0.0) or 0.0))
        vol_ratio = float(state.get("vol_ratio", 0.0) or 0.0)
        body_ratio = float(state.get("body_ratio", 0.0) or 0.0)
        opt_ltp = float(state.get("opt_ltp", 0.0) or 0.0)
        opt_atp = float(state.get("opt_atp", 0.0) or 0.0)
        bid_ask_ratio = float(state.get("bid_ask_ratio", 1.0) or 1.0)
        is_spoofed = bool(state.get("is_spoofed_book", False))
        is_evap = bool(state.get("is_evaporating_bid", False))
        spread_pct = float(state.get("spread_pct", 0.0) or 0.0)

        # Hard shields derived from real-data bleeders
        if vwap_ext_atr > 1.50:
            return ShadowCartridgeDecision(action="HOLD", reason="SHIELD_VWAP_EXTENDED")
        if is_evap or bid_ask_ratio < 0.72:
            return ShadowCartridgeDecision(action="HOLD", reason="SHIELD_EVAPORATING_BID")
        if is_spoofed:
            return ShadowCartridgeDecision(action="HOLD", reason="SHIELD_SPOOFED_BOOK")
        if opt_atp > 0.0 and opt_ltp < opt_atp * 0.99:
            return ShadowCartridgeDecision(action="HOLD", reason="SHIELD_OPT_BELOW_ATP")
        if er_13 < 0.32:
            return ShadowCartridgeDecision(action="HOLD", reason="SHIELD_LOW_EFFICIENCY")
        if adx14 < 15.0 or body_ratio < 0.40 or vol_ratio < 1.05 or spread_pct > 2.5:
            return ShadowCartridgeDecision(action="HOLD", reason="SHIELD_WEAK_MOMENTUM")

        bar_close = float(state.get("bar_close", 0.0) or 0.0)
        bar_open = float(state.get("bar_open", 0.0) or 0.0)
        dh = float(state.get("donchian_high", 0.0) or 0.0)
        dl = float(state.get("donchian_low", 0.0) or 0.0)
        ema_bias = str(state.get("ema_bias") or "FLAT").upper()
        vwap_bias = str(state.get("vwap_bias") or "FLAT").upper()
        rs_pct = state.get("rs_vs_nifty_pct")

        bull_bo = dh > 0 and bar_close > dh and bar_close > bar_open and ema_bias == "BULL" and vwap_bias == "ABOVE"
        bear_bo = dl > 0 and bar_close < dl and bar_close < bar_open and ema_bias == "BEAR" and vwap_bias == "BELOW"

        if lane == "NSE_STOCKS" and rs_pct is not None:
            if bull_bo and float(rs_pct) < 0.25:
                bull_bo = False
            if bear_bo and float(rs_pct) > -0.25:
                bear_bo = False

        if bull_bo:
            conf = min(1.0, 0.60 + 0.25 * min(1.0, er_13) + 0.15 * min(1.0, (vol_ratio - 1.0) / 1.5))
            return ShadowCartridgeDecision(
                action="ENTER_CE",
                confidence=round(conf, 3),
                reason="VWAP_SHIELD_BO_CE",
                risk_mult=0.5 if self._consec_losses >= 2 else 1.0,
            )
        if bear_bo:
            conf = min(1.0, 0.60 + 0.25 * min(1.0, er_13) + 0.15 * min(1.0, (vol_ratio - 1.0) / 1.5))
            return ShadowCartridgeDecision(
                action="ENTER_PE",
                confidence=round(conf, 3),
                reason="VWAP_SHIELD_BO_PE",
                risk_mult=0.5 if self._consec_losses >= 2 else 1.0,
            )
        return ShadowCartridgeDecision(action="HOLD", reason="NO_CLEAN_BREAKOUT")

    def evaluate_exit(self, state: Dict[str, Any]) -> ShadowCartridgeDecision:
        unrealized_r = float(state.get("unrealized_r", 0.0) or 0.0)
        mfe_r = max(unrealized_r, float(state.get("mfe_r", 0.0) or 0.0))
        fee_r = float(state.get("fee_r", 0.08) or 0.08)
        ofi_z = float(state.get("ofi_z", 0.0) or 0.0)
        bid_ask_ratio = float(state.get("bid_ask_ratio", 1.0) or 1.0)

        if mfe_r >= 0.55:
            floor_r = max(fee_r + 0.05, 0.55 * mfe_r)
            if unrealized_r <= floor_r:
                return ShadowCartridgeDecision(action="EXIT", confidence=0.92, reason="SHIELD_G2R_LOCK", hazard_score=1.0)
        if mfe_r >= 0.45 and unrealized_r > fee_r and (ofi_z <= -1.60 or bid_ask_ratio < 0.50):
            return ShadowCartridgeDecision(action="EXIT", confidence=0.88, reason="SHIELD_OFI_EXIT", hazard_score=0.9)
        return ShadowCartridgeDecision(action="HOLD", reason="HOLD_ACTIVE")


def create_cartridge() -> VwapShieldBreakoutChallenger:
    return VwapShieldBreakoutChallenger()
