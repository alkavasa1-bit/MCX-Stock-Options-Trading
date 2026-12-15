"""1-File Plug-and-Play Nucleus Brain Shadow Challenger: Exhaustion & Green-to-Red Shield.

Designed strictly from real-data forensics (`reports/trades.jsonl`, N=107):
- Active paper desk lost -Rs23,388.89 (NSE_STOCKS = 89.6% of total loss).
- 15/58 trades reaching >=0.50R MFE reversed red for -Rs17,363.00 realized loss.
- Top entry drags: VWAP_EXTENDED (-Rs17,777), EVAPORATING_BID (-Rs12,656),
  LOW_EFFICIENCY (-Rs11,133), OPT_BELOW_ATP (0% WR, -Rs5,584), SPOOFED_BOOK (-Rs4,927).

Architecture (100% isolated, <50ms deterministic, zero mutations to trading_params.py):
  1. Regime Gate (ADX/ER efficiency, VWAP extension cap, Option >= ATP, lane guard).
  2. 3-Pillar Sub-Second Orthogonal Confluence (Order-Flow, Microstructure, Trend).
  3. Closed-Loop 3-Sensor Exit Hazard Controller (MFE ratchet >= 0.50R, OFI flip /
     bid evaporation sensor, dead-trade stall timer).
  4. Online Page-Hinkley / CUSUM Drift Governor (auto-throttles risk_mult on decay).

Delete-File Isolation: deleting this file cleanly removes the challenger from
`shadow.cartridges.discover_cartridges()` with zero impact on any other module.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Tuple

from shadow.cartridges import ShadowCartridgeDecision


@dataclass
class _CusumState:
    """One-sided downward CUSUM drift detector on realized trade net_r."""

    drift_k: float = 0.15
    warn_h: float = 1.50
    pause_h: float = 2.75
    stat: float = 0.0
    trades_seen: int = 0

    def update(self, net_r: float) -> None:
        self.trades_seen += 1
        # Accumulate negative surprises below -drift_k; recover on positive net_r
        self.stat = max(0.0, self.stat + (-float(net_r) - self.drift_k))

    def risk_multiplier(self) -> float:
        if self.stat >= self.pause_h:
            return 0.0
        if self.stat >= self.warn_h:
            return 0.5
        return 1.0


class NucleusExhaustionChallenger:
    """Self-contained Nucleus Brain Shadow Challenger targeting G2R & low-quality entries."""

    name: str = "NUCLEUS_EXHAUSTION_V1"
    version: str = "1.0.0"
    lanes: Tuple[str, ...] = ("MCX_CRUDE", "MCX_NATGAS", "NSE_STOCKS")

    def __init__(self) -> None:
        self._cusum = _CusumState()

    def record_outcome(self, net_r: float) -> None:
        self._cusum.update(net_r)

    def cusum_snapshot(self) -> Dict[str, Any]:
        return {
            "stat": round(self._cusum.stat, 4),
            "trades_seen": self._cusum.trades_seen,
            "risk_mult": self._cusum.risk_multiplier(),
        }

    def evaluate_entry(self, state: Dict[str, Any]) -> ShadowCartridgeDecision:
        """Evaluates Regime Gate + 3-Pillar Orthogonal Confluence in <1ms."""
        risk_mult = self._cusum.risk_multiplier()
        if risk_mult <= 0.0:
            return ShadowCartridgeDecision(
                action="HOLD",
                confidence=0.0,
                reason="CUSUM_DRIFT_PAUSE",
                risk_mult=0.0,
                metadata={"cusum_stat": round(self._cusum.stat, 3)},
            )

        lane = str(state.get("lane") or "").upper()
        if lane not in self.lanes:
            return ShadowCartridgeDecision(action="HOLD", reason="LANE_UNSUPPORTED", risk_mult=risk_mult)

        # --- Layer 1: Regime Gate ---
        er_13 = float(state.get("er_13", 0.0) or 0.0)
        adx14 = float(state.get("adx14", 0.0) or 0.0)
        vwap_ext_atr = abs(float(state.get("vwap_ext_atr", 0.0) or 0.0))
        opt_ltp = float(state.get("opt_ltp", 0.0) or 0.0)
        opt_atp = float(state.get("opt_atp", 0.0) or 0.0)

        min_er = 0.42 if lane == "NSE_STOCKS" else 0.35
        min_adx = 22.0 if lane == "NSE_STOCKS" else 18.0
        max_vwap_ext = 1.60 if lane == "NSE_STOCKS" else 1.85

        if er_13 < min_er:
            return ShadowCartridgeDecision(action="HOLD", reason="REGIME_LOW_EFFICIENCY", risk_mult=risk_mult)
        if adx14 < min_adx:
            return ShadowCartridgeDecision(action="HOLD", reason="REGIME_LOW_ADX", risk_mult=risk_mult)
        if vwap_ext_atr > max_vwap_ext:
            return ShadowCartridgeDecision(action="HOLD", reason="REGIME_VWAP_EXTENDED", risk_mult=risk_mult)
        if opt_atp > 0.0 and opt_ltp < opt_atp:
            return ShadowCartridgeDecision(action="HOLD", reason="REGIME_OPT_BELOW_ATP", risk_mult=risk_mult)

        # --- Layer 2: 3-Pillar Orthogonal Confluence ---
        ofi_z = float(state.get("ofi_z", 0.0) or 0.0)
        tape_delta = float(state.get("tape_delta_60s", 0.0) or 0.0)
        bid_ask_ratio = float(state.get("bid_ask_ratio", 1.0) or 1.0)
        cancel_ratio = float(state.get("cancel_ratio", 0.0) or 0.0)
        micro_skew = float(state.get("micro_skew", 0.0) or 0.0)
        spread_pct = float(state.get("spread_pct", 0.0) or 0.0)
        ema_bias = str(state.get("ema_bias") or "FLAT").upper()
        vwap_bias = str(state.get("vwap_bias") or "FLAT").upper()

        if bid_ask_ratio < 0.65:
            return ShadowCartridgeDecision(action="HOLD", reason="MICRO_EVAPORATING_BID", risk_mult=risk_mult)
        if cancel_ratio > 0.60:
            return ShadowCartridgeDecision(action="HOLD", reason="MICRO_SPOOFED_BOOK", risk_mult=risk_mult)
        if spread_pct > 1.25:
            return ShadowCartridgeDecision(action="HOLD", reason="MICRO_WIDE_SPREAD", risk_mult=risk_mult)

        ofi_thresh = 1.75 if lane == "NSE_STOCKS" else 1.50
        bull_p1 = ofi_z >= ofi_thresh and tape_delta > 0.0
        bull_p2 = micro_skew > 0.05 and (opt_atp <= 0.0 or opt_ltp >= opt_atp)
        bull_p3 = ema_bias == "BULL" and vwap_bias == "ABOVE"

        bear_p1 = ofi_z <= -ofi_thresh and tape_delta < 0.0
        bear_p2 = micro_skew < -0.05 and (opt_atp <= 0.0 or opt_ltp >= opt_atp)
        bear_p3 = ema_bias == "BEAR" and vwap_bias == "BELOW"

        if bull_p1 and bull_p2 and bull_p3:
            conf = min(1.0, 0.55 + 0.15 * min(3.0, abs(ofi_z) - ofi_thresh) + 0.30 * min(1.0, er_13))
            return ShadowCartridgeDecision(
                action="ENTER_CE",
                confidence=round(conf, 3),
                reason="NUCLEUS_3PILLAR_BULL",
                risk_mult=risk_mult,
                metadata={"lane": lane, "ofi_z": ofi_z, "er_13": er_13, "adx14": adx14},
            )

        if bear_p1 and bear_p2 and bear_p3:
            conf = min(1.0, 0.55 + 0.15 * min(3.0, abs(ofi_z) - ofi_thresh) + 0.30 * min(1.0, er_13))
            return ShadowCartridgeDecision(
                action="ENTER_PE",
                confidence=round(conf, 3),
                reason="NUCLEUS_3PILLAR_BEAR",
                risk_mult=risk_mult,
                metadata={"lane": lane, "ofi_z": ofi_z, "er_13": er_13, "adx14": adx14},
            )

        return ShadowCartridgeDecision(action="HOLD", reason="CONFLUENCE_INCOMPLETE", risk_mult=risk_mult)

    def evaluate_exit(self, state: Dict[str, Any]) -> ShadowCartridgeDecision:
        """Closed-loop 3-Sensor Exit Hazard Controller designed to stop >=0.50R Green-to-Red reversals."""
        side = str(state.get("side") or "CE").upper()
        unrealized_r = float(state.get("unrealized_r", 0.0) or 0.0)
        mfe_r = max(unrealized_r, float(state.get("mfe_r", 0.0) or 0.0))
        bars_held = int(state.get("bars_held", 0) or 0)
        ofi_z = float(state.get("ofi_z", 0.0) or 0.0)
        bid_ask_ratio = float(state.get("bid_ask_ratio", 1.0) or 1.0)
        fee_r = float(state.get("fee_r", 0.08) or 0.08)

        # Sensor 1: MFE >= 0.50R Green-to-Red Shield Ratchet
        if mfe_r >= 0.50:
            floor_r = max(fee_r + 0.08, 0.58 * mfe_r)
            if unrealized_r <= floor_r:
                return ShadowCartridgeDecision(
                    action="EXIT",
                    confidence=0.95,
                    reason="HAZARD_G2R_RATCHET",
                    hazard_score=1.0,
                    metadata={"mfe_r": round(mfe_r, 3), "floor_r": round(floor_r, 3), "unrealized_r": round(unrealized_r, 3)},
                )

        # Sensor 2: Order-Flow Exhaustion / Bid Evaporation while in profit (>= 0.40R)
        adverse_ofi = (ofi_z <= -1.25) if side == "CE" else (ofi_z >= 1.25)
        evaporating = bid_ask_ratio < 0.50
        if mfe_r >= 0.40 and unrealized_r > 0.0 and (adverse_ofi or evaporating):
            return ShadowCartridgeDecision(
                action="EXIT",
                confidence=0.88,
                reason="HAZARD_OFI_EXHAUSTION" if adverse_ofi else "HAZARD_BID_EVAPORATION",
                hazard_score=0.9,
                metadata={"mfe_r": round(mfe_r, 3), "ofi_z": ofi_z, "bid_ask_ratio": bid_ask_ratio},
            )

        # Sensor 3: Early Dead-Trade / Stall Cut (prevents full -1R drag on flat/bleeding entries)
        if bars_held >= 4 and mfe_r < 0.25 and unrealized_r <= -0.35:
            return ShadowCartridgeDecision(
                action="EXIT",
                confidence=0.82,
                reason="HAZARD_DEAD_TRADE_STALL",
                hazard_score=0.85,
                metadata={"bars_held": bars_held, "mfe_r": round(mfe_r, 3), "unrealized_r": round(unrealized_r, 3)},
            )

        # Continuous hazard score for shadow telemetry
        hazard = 0.0
        if mfe_r >= 0.50:
            hazard = min(0.99, max(0.0, (mfe_r - unrealized_r) / max(0.20, mfe_r)))
        return ShadowCartridgeDecision(action="HOLD", confidence=0.0, reason="HOLD_ACTIVE", hazard_score=round(hazard, 3))


def create_cartridge() -> NucleusExhaustionChallenger:
    return NucleusExhaustionChallenger()
