"""1-File Plug-and-Play Shadow Challenger: MCX OFI + VWAP Sweep Fusion.

Synthesizes the top 2 winning MCX strategies from live shadow journals (`reports/shadow_entries.jsonl`):
- MCX_CRUDE_OFI_IGNITION (75% WR, +Rs2,475.31, +0.51R avg)
- MCX_NG_VWAP_SWEEP (75% WR, +Rs894.46, +0.44R avg)
Upgraded with uncapped tape_delta_60s, ADX/ER quality gating, clean-book verification,
and a 0.50R Green-to-Red ratchet to prevent late-session reversals.

Delete-File Isolation: deleting this file cleanly removes the challenger with zero broken imports.
"""
from __future__ import annotations

from typing import Any, Dict, Tuple

from shadow.cartridges import ShadowCartridgeDecision


class McxOfiSweepFusionChallenger:
    """MCX-native OFI + VWAP Sweep fusion challenger for Crude Oil and Natural Gas Mini."""

    name: str = "MCX_OFI_SWEEP_FUSION_V1"
    version: str = "1.0.0"
    lanes: Tuple[str, ...] = ("MCX_CRUDE", "MCX_NATGAS")

    def __init__(self) -> None:
        self._outcomes: int = 0

    def record_outcome(self, net_r: float) -> None:
        self._outcomes += 1

    def evaluate_entry(self, state: Dict[str, Any]) -> ShadowCartridgeDecision:
        lane = str(state.get("lane") or "").upper()
        if lane not in self.lanes:
            return ShadowCartridgeDecision(action="HOLD", reason="LANE_UNSUPPORTED")

        er_13 = float(state.get("er_13", 0.0) or 0.0)
        adx14 = float(state.get("adx14", 0.0) or 0.0)
        vwap = float(state.get("vwap", 0.0) or 0.0)
        vwap_ext_atr = abs(float(state.get("vwap_ext_atr", 0.0) or 0.0))
        bar_close = float(state.get("bar_close", 0.0) or 0.0)
        bar_open = float(state.get("bar_open", 0.0) or 0.0)
        prev_close = float(state.get("prev_close", 0.0) or 0.0)
        body_ratio = float(state.get("body_ratio", 0.0) or 0.0)
        vol_ratio = float(state.get("vol_ratio", 0.0) or 0.0)
        ofi_z = float(state.get("ofi_z", 0.0) or 0.0)
        tape_delta = float(state.get("tape_delta_60s", 0.0) or 0.0)
        micro_skew = float(state.get("micro_skew", 0.0) or 0.0)
        bid_ask_ratio = float(state.get("bid_ask_ratio", 1.0) or 1.0)
        is_spoofed = bool(state.get("is_spoofed_book", False))

        if er_13 < 0.30 or adx14 < 14.0 or vwap <= 0.0 or vwap_ext_atr > 1.75:
            return ShadowCartridgeDecision(action="HOLD", reason="MCX_REGIME_FILTERED")
        if is_spoofed or bid_ask_ratio < 0.70 or body_ratio < 0.40:
            return ShadowCartridgeDecision(action="HOLD", reason="MCX_BOOK_OR_BODY_WEAK")

        # Pattern 1: VWAP Sweep Reclaim with confirming volume & tape
        bull_sweep = prev_close <= vwap < bar_close and bar_close > bar_open and vol_ratio >= 1.25 and tape_delta >= 0.0
        bear_sweep = prev_close >= vwap > bar_close and bar_close < bar_open and vol_ratio >= 1.25 and tape_delta <= 0.0

        # Pattern 2: Strong OFI + Micro-Skew directional impulse on right side of VWAP
        bull_ofi = bar_close > vwap and bar_close > bar_open and ofi_z >= 1.40 and tape_delta > 0.0 and micro_skew >= 0.08
        bear_ofi = bar_close < vwap and bar_close < bar_open and ofi_z <= -1.40 and tape_delta < 0.0 and micro_skew <= -0.08

        if bull_sweep or bull_ofi:
            tag = "MCX_VWAP_SWEEP_CE" if bull_sweep else "MCX_OFI_IMPULSE_CE"
            return ShadowCartridgeDecision(action="ENTER_CE", confidence=0.80, reason=tag, risk_mult=1.0)
        if bear_sweep or bear_ofi:
            tag = "MCX_VWAP_SWEEP_PE" if bear_sweep else "MCX_OFI_IMPULSE_PE"
            return ShadowCartridgeDecision(action="ENTER_PE", confidence=0.80, reason=tag, risk_mult=1.0)
        return ShadowCartridgeDecision(action="HOLD", reason="NO_MCX_FUSION_TRIGGER")

    def evaluate_exit(self, state: Dict[str, Any]) -> ShadowCartridgeDecision:
        unrealized_r = float(state.get("unrealized_r", 0.0) or 0.0)
        mfe_r = max(unrealized_r, float(state.get("mfe_r", 0.0) or 0.0))
        fee_r = float(state.get("fee_r", 0.08) or 0.08)
        ofi_z = float(state.get("ofi_z", 0.0) or 0.0)

        if mfe_r >= 0.50:
            floor_r = max(fee_r + 0.06, 0.60 * mfe_r)
            if unrealized_r <= floor_r:
                return ShadowCartridgeDecision(action="EXIT", confidence=0.93, reason="MCX_FUSION_G2R_LOCK", hazard_score=1.0)
        if mfe_r >= 0.40 and unrealized_r > fee_r and ofi_z <= -1.50:
            return ShadowCartridgeDecision(action="EXIT", confidence=0.86, reason="MCX_FUSION_OFI_EXIT", hazard_score=0.9)
        return ShadowCartridgeDecision(action="HOLD", reason="HOLD_ACTIVE")


def create_cartridge() -> McxOfiSweepFusionChallenger:
    return McxOfiSweepFusionChallenger()
