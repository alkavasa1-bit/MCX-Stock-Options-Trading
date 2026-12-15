# TRIAL_LEDGER — MCX & Stock Options Trading (Part B Quant Lab)

**Generated**: 2026-12-15 (IST)  
**Observation Freeze**: `CODE_FREEZE_UNTIL = "2026-12-24"` (active checkpoint `cp_20261215_post_audit_filters`; frozen parameter values preserved during red-team SSOT & hygiene pass)  
**Ground Truth Dataset**: `reports/trades.jsonl` (`N=107`), `reports/shadow_trades.jsonl` (`N=107`, 6 exit variants), `reports/shadow_entries.jsonl` (`N=108`, 12 parallel strategies), `reports/shadow_ghosts.jsonl` (`N=274` blocked signals)

## 1. Active Paper Baseline (Real Data)

| Scope | N | W / L (WR%) | Gross (₹) | Charges (₹) | Net (₹) | PF | MaxDD (₹) | CHURN_BLEED | 1.5x Friction (₹) | 2.0x Friction (₹) | LOO ExTop2 (₹) | H1 / H2 Net (₹) |
| :--- | ---: | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |
| **ALL LANES** | 107 | 43 / 64 (40.2%) | -11,733.75 | 11,655.14 | **-23,388.89** | 0.71 | -35,661.52 | 19.0% | -29,216.46 | -35,044.03 | -33,840.97 | -1,454.11 / -21,934.78 |
| `MCX_CRUDE` | 34 | 17 / 17 (50.0%) | +830.00 | 3,166.60 | **-2,336.60** | 0.87 | -7,379.48 | — | — | — | — | — |
| `MCX_NATGAS` | 25 | 11 / 14 (44.0%) | +2,112.00 | 2,198.22 | **-86.22** | 0.99 | -4,234.08 | — | — | — | — | — |
| `NSE_STOCKS` | 48 | 15 / 33 (31.2%) | -14,675.75 | 6,290.32 | **-20,966.07** | 0.61 | -27,220.64 | — | — | — | — | — |

- **Accounting Waterfall Check**: `Gross (-₹11,733.75) - Charges (₹11,655.14) = Net (-₹23,388.89)` (`Diff = 0.0000`).
- **Green-to-Red Reversals (`>=0.50R`)**: `15 / 58` trades (`25.9%`) reversed red for `-₹17,363.00` realized loss.
- **`-1R` Breaches (`>1.15R`)**: `13 / 107` trades (worst: `TRD_291F915228` HAL `-₹3,964.77` / `-1.49R`).

## 2. Hostile Overfit Kill-Gate — Exit Variants (`N_trials = 6`)

| Trial ID | Variant | N | Net (₹) | PF | DSR | ExTop2 (₹) | H1 / H2 (₹) | Kill-Gate Verdict | Failure Modes |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | :--- | :--- | :--- |
| `EX-01` | `V0_BASELINE` | 107 | -23,388.89 | 0.71 | 0.00 | -33,840.97 | -1,454 / -21,935 | `KILL_TO_GRAVEYARD` | `NET_NEGATIVE`, `REGIME_UNSTABLE` |
| `EX-02` | `V1`–`V4` (4 variants) | 107 | Negative | <1.0 | <0.25 | Negative | Negative | `KILL_TO_GRAVEYARD` | `NET_NEGATIVE`, `LOW_DSR` |
| `EX-03` | `V5_NO_TRAIL_EOD` (All) | 107 | +30,942.00 | 1.28 | 0.26 | -5,753.00 | +41,803 / -10,862 | `KILL_TO_GRAVEYARD` | `LOW_DSR`, `OUTLIER_DEPENDENCE`, `REGIME_UNSTABLE` |
| `EX-04` | `V5_NO_TRAIL_EOD` (`MCX_CRUDE`) | 34 | +35,716.00 | 2.29 | 0.48 | +2,200.00 | +36,826 / -1,110 | `KILL_TO_GRAVEYARD` | `LOW_DSR`, `REGIME_UNSTABLE` (needs OOS sample) |

## 3. Hostile Overfit Kill-Gate — Parallel Shadow Strategies (`N_trials = 12`)

| Trial ID | Shadow Strategy | N | Net (₹) | PF | Kill-Gate Verdict | Notes |
| :--- | :--- | ---: | ---: | ---: | :--- | :--- |
| `SH-01` | `MCX_CRUDE_OFI_IGNITION` | 4 | +2,475.00 | >1.0 | `KILL_TO_GRAVEYARD` (`SMALL_SAMPLE`) | Retain in passive shadow until `N >= 30` |
| `SH-02` | `MCX_NG_VWAP_SWEEP` | 4 | +894.00 | >1.0 | `KILL_TO_GRAVEYARD` (`SMALL_SAMPLE`) | Retain in passive shadow until `N >= 30` |
| `SH-03` | `MCX_NG_RANGE_IGNITION` | 4 | +808.00 | >1.0 | `KILL_TO_GRAVEYARD` (`SMALL_SAMPLE`) | Retain in passive shadow until `N >= 30` |
| `SH-04` | `NSE_OFI_EARLY_IGNITION` | 22 | -15,057.00 | 0.28 | `KILL_TO_GRAVEYARD` (`NET_NEGATIVE`) | Worst parallel shadow drag |
| `SH-05..12` | Remaining 8 Shadow Strategies | 74 | Negative / Small-N | <1.0 | `KILL_TO_GRAVEYARD` | Failed `SMALL_SAMPLE` or `NET_NEGATIVE` |

## 4. Active Plug-and-Play Shadow Challengers (Live-Wired in Isolation)

| Challenger ID | File | Lanes | Status | Target Leak Addressed | Promotion Gate |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `NUCLEUS_EXHAUSTION_V1` | `shadow/cartridges/challenger_nucleus_exhaustion.py` | `MCX_CRUDE`, `MCX_NATGAS`, `NSE_STOCKS` | `SHADOW_INCUBATION` | `>=0.50R` G2R (`-₹17,363`), `VWAP_EXTENDED` (`-₹17,777`), `EVAPORATING_BID` (`-₹12,656`), `OPT_BELOW_ATP` (`-₹5,584`), `SPOOFED_BOOK` (`-₹4,927`) | `N >= 50`, `PF >= 1.35`, `DSR >= 0.95`, positive `2.0x` friction, positive `ExTop2`, H1/H2 stability post-`2026-12-24` |
| `VWAP_SHIELD_BREAKOUT_V1` | `shadow/cartridges/challenger_vwap_shield_breakout.py` | `NSE_STOCKS`, `MCX_CRUDE`, `MCX_NATGAS` | `SHADOW_INCUBATION` | Inverted filter matrix (blocks `VWAP_EXTENDED`, `OPT_BELOW_ATP`, `EVAPORATING_BID`, `SPOOFED_BOOK`; enforces RS leadership on NSE + mid-zone `0.55R` G2R shield) | Same hostile kill-gate post-`2026-12-24` |
| `MCX_OFI_SWEEP_FUSION_V1` | `shadow/cartridges/challenger_mcx_ofi_sweep.py` | `MCX_CRUDE`, `MCX_NATGAS` | `SHADOW_INCUBATION` | Combines top MCX winners (`MCX_CRUDE_OFI_IGNITION` 75% WR + `MCX_NG_VWAP_SWEEP` 75% WR) with OFI exhaustion exit shield | Same hostile kill-gate post-`2026-12-24` |
