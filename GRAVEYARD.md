# GRAVEYARD — Rejected & Archived Hypotheses

**Updated**: 2026-12-15 (IST)  
Every candidate failing the Part B Hostile Overfit Kill-Gate (`DSR < 0.95`, `ExTop2 <= 0`, `2.0x` friction negative, `REGIME_UNSTABLE`, `SMALL_SAMPLE`, or `NET_NEGATIVE`) is archived here to prevent repeated data-mining.

| Date | Candidate | Scope | Real-Data Evidence | Failure Codes | Disposition |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 2026-12-15 | `V5_NO_TRAIL_EOD` (All Lanes) | Exit Variant | `N=107`, Net `+₹30,942`, PF `1.28`, `DSR=0.26`, `ExTop2=-₹5,753`, `H1 +₹41,803 / H2 -₹10,862` | `LOW_DSR`, `OUTLIER_DEPENDENCE`, `REGIME_UNSTABLE` | **KILLED** — do not promote to live; heavily dependent on 2 H1 Crude outliers |
| 2026-12-15 | `V5_NO_TRAIL_EOD` (`MCX_CRUDE` only) | Exit Variant | `N=34`, Net `+₹35,716`, PF `2.29`, `DSR=0.48`, `ExTop2=+₹2,200`, `H1 +₹36,826 / H2 -₹1,110` | `LOW_DSR`, `REGIME_UNSTABLE` | **ARCHIVED** — promising Crude gross edge, but failed H2 stability and DSR; requires fresh OOS data post-`2026-12-24` |
| 2026-12-15 | `V1`–`V4` Exit Variants | Exit Variants | `N=107`, Net negative across full sample | `NET_NEGATIVE`, `LOW_DSR` | **KILLED** — no live promotion |
| 2026-12-15 | `NSE_OFI_EARLY_IGNITION` | Parallel Shadow | `N=22`, Net `-₹15,057`, PF `0.28` | `NET_NEGATIVE` | **KILLED** — largest parallel shadow drag; NSE stock options OFI early ignition bleeds |
| 2026-12-15 | `MCX_CRUDE_OFI_IGNITION`, `MCX_NG_VWAP_SWEEP`, `MCX_NG_RANGE_IGNITION` | Parallel Shadow | `N=4` each (`+₹2,475`, `+₹894`, `+₹808`) | `SMALL_SAMPLE` | **PARKED (NO PROMOTION)** — insufficient sample size (`N=4 < 30`) |
| 2026-12-15 | Unfiltered `NSE_STOCKS` Entries (`VWAP_EXTENDED`, `OPT_BELOW_ATP`, `EVAPORATING_BID`) | Primary Drag | `NSE_STOCKS` `N=48`, 31.2% WR, Net `-₹20,966.07` (89.6% of total loss); `OPT_BELOW_ATP` 0.0% WR (`-₹5,583.69`) | `NET_NEGATIVE`, `CHURN_BLEED` | **BLOCKED IN CHALLENGER** — gated in `NUCLEUS_EXHAUSTION_V1`; primary remains frozen until `2026-12-24` |
