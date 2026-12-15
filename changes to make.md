# Master Forensic & Upgrade Plan — MCX & Stock Options Desk (`changes to make.md`)

**Generated:** 2026-12-15 (Pre-implementation — zero code/config files modified yet)  
**Basis:** Full 0->100 progressive & 100->0 regressive ablation on `reports/trades.jsonl` (`N=122`, Net `-₹30,666.5`), `reports/shadow_ghosts.jsonl` (`N=346`), `reports/shadow_trades.jsonl` (`N=122`), `reports/daemon_alerts.jsonl` (`N=3,789`), plus line-by-line codebase forensics across `feed/`, `strategy/`, `execution/`, `core/`, `shadow/`, `daemon.py`, `trading_params.py`.

## 1. Ground Truth from 0->100 & 100->0 Filter x Strategy Ablation

### A. Strategy Rescue Test (Every Losing Setup Tested Against All 2^k Filter Subsets)
No losing setup is rescued by any combination of existing filters:
- **`MCX_NATGAS | EMA_PULLBACK`** (`3t, 0W, -₹1,781.9`): Best filter combo leaves `0t (₹0)`. **PURGE.**
- **`MCX_NATGAS | FAILED_BO_REV`** (`3t, 0W, -₹2,454.6`): Best filter combo leaves `0t (₹0)`. **PURGE.**
- **`MCX_NATGAS | OFI_EARLY_IGNITION`** (`8t, 3W, -₹648.3`): Best filter combo still negative (`-₹322.3`). **PURGE.**
- **`MCX_CRUDE | EMA_PULLBACK`** (`5t, 2W, -₹2,072.8`): Best filter combo leaves `0t (₹0)`. **PURGE.**
- **`MCX_CRUDE | OFI_EARLY_IGNITION`** (`8t, 4W, -₹1,494.0`): Best filter combo leaves `1t (+₹1,323)` — statistical noise. **PURGE.**
- **`MCX_CRUDE | VWAP_RECLAIM_REV`** (`7t, 3W, -₹2,739.6`): Best combo (`EVAPORATING_BID`) leaves `3t, 2W, +₹119.0` (breakeven, zero edge). **PURGE.**
- **`NSE_STOCKS | DONCHIAN_5M`** (`13t, 3W, -₹12,967.3`): Best filter combo still negative (`1t, 0W, -₹2,289.3`). **PURGE.**
- **`NSE_STOCKS | OFI_EARLY_IGNITION`** (`28t, 7W, -₹25,490.2`): Best filter combo still negative (`12t, 4W, -₹1,597.4`). **PURGE.**

### B. Critical Discovery: `VWAP_EXTENDED` Reversal Once Dead Setups Are Purged
- When `OFI_EARLY_IGNITION` (`-₹25,490`) and `NSE DONCHIAN_5M` (`-₹12,967`) were in the pool, `VWAP_EXTENDED` looked like a hero (`+₹19,254` saved on NSE).
- **Once dead setups are purged**, `VWAP_EXTENDED` **HURTS EVERY SINGLE LANE**:
  - Clean `MCX_CRUDE` (`DONCHIAN_5M`, `PDHL_5M`): blocks `10t (5W)` = **`+₹4,240.0` lost** (HURTS).
  - Clean `MCX_NATGAS` (`DONCHIAN_5M`, `VWAP_RECLAIM_REV`): blocks `4t (3W)` = **`+₹1,232.2` lost** (HURTS).
  - Clean `NSE_STOCKS` (`PDHL_5M`, `FAILED_BO_REV`, `EMA_PULLBACK`, `VWAP_RECLAIM_REV`): blocks `3t (2W)` = **`+₹4,698.3` lost** (HURTS — kills `M&M PDHL_5M +₹4,366`).
- **Action:** Turn `VWAP_EXTENDED` **OFF** on all 3 lanes (do NOT keep it LIVE on NSE once `OFI_EARLY_IGNITION` and `NSE DONCHIAN_5M` are purged).

### C. Converged 0->100 & 100->0 Optimal Clean Setup + Filter Matrix
Both progressive (0->100) and regressive (100->0) paths converge to the **exact same optimum** on all 3 lanes:
- **`MCX_CRUDE`**: Keep `DONCHIAN_5M`, `PDHL_5M`. Filter: **`SPOOFED_BOOK` LIVE** (or `EVAPORATING_BID` at `0.35` — note `SPOOFED_BOOK` is a 100% mathematical subset of `EVAPORATING_BID`, sharper at `top3_ratio <= 0.33-0.35`, yielding `10t, 7W (70%), +₹6,514.6`).
- **`MCX_NATGAS`**: Keep `DONCHIAN_5M`, `VWAP_RECLAIM_REV`. Filter: **ZERO LIVE filters** (every single filter hurts clean NatGas; `13t, 8W (61.5%), +₹3,478.3`).
- **`NSE_STOCKS`**: Keep `PDHL_5M`, `FAILED_BO_REV`, `EMA_PULLBACK`, `VWAP_RECLAIM_REV`. Filters: **`EVAPORATING_BID` LIVE** (`trades.jsonl`: blocks `2t, 0W, -₹1,635`; `shadow_ghosts.jsonl`: blocks `4t, -₹1,347`) + **`OPT_BELOW_ATP` LIVE** (`trades.jsonl`: blocks `2t, 0W, -₹4,300`; `shadow_ghosts.jsonl`: blocks `5t, 1W, -₹2,423`). Clean NSE result: **`18t, 10W (55.6%), +₹13,169`**.
- **Combined Clean Portfolio**: **`41t, 25W (61.0%), Net +₹23,162`** (vs. `-₹30,666` realized — a `+₹53,828` swing, and `+₹5,846` better than keeping `VWAP_EXTENDED` on NSE).

## 2. Codebase Bugs, Contradictions & Duplications Found (0->100 & 100->0 Audit)

1. **Mathematical Subset Duplication (`feed/market_data.py:48-61`)**: Both branches of `is_spoofed_book` (`top3_ratio <= 0.35` and `max_top3_ask >= 3.0 * top3_b` -> `top3_ratio <= 0.333`) strictly imply `top3_ratio < 0.40` (`is_evaporating_bid == True`). `SPOOFED_BOOK` is a **100% mathematical subset** of `EVAPORATING_BID`. Fix: merge into one clean `EVAPORATING_BID` check with per-profile threshold (`0.35` Crude, `0.40` NSE, OFF NatGas).
2. **Frankenstein Mixed-Timestamp Indicator State on `rolling_5m_bar` (`strategy/strategy_engine.py:168-179`)**: On every 1-minute rolling 5m evaluation, `bar.close` and `snap.vwap` are at minute t, while `snap.ema_fast`, `snap.ema_slow`, `snap.adx14`, `snap.atr14` are from the previous closed 5m bar (1-4 min stale). Fix: **purge `rolling_5m_bar` evaluation**; evaluate strictly on closed 5m bars.
3. **Zero-Volume Synthetic Bar Bypass (`strategy/strategy_engine.py:510`)**: `OFI_EARLY_IGNITION` constructs `syn_bar = Bar(..., ltp, ltp, ltp, ltp, 0.0)` and bypasses G4 (`body_ratio` & `vol_ratio`), causing `28t, 7W, -₹25,490` bleed on NSE. Fix: **purge `evaluate_intrabar_ignition` / `OFI_EARLY_IGNITION`**.
4. **Hardcoded Reversal Filter Bypass (`strategy/strategy_engine.py:390-394, 406-410, 617`)**: `VWAP_RECLAIM_REV` and `FAILED_BO_REV` bypass `_apply_filter()` for `LOW_EFFICIENCY`/`OVEREXTENDED` (forcing `shadow_tags.append` even when OFF) and skip `OPT_BELOW_ATP` completely. Fix: route all setups uniformly through `_apply_filter()` and remove hardcoded reversal bypasses.
5. **Structural Contradictions Between Setups & Filters**:
   - `VWAP_EXTENDED` contradicts `DONCHIAN_5M` (a breakout bar by definition extends away from VWAP — blocked 10/14 Crude Donchian trades, `+₹4,240`).
   - `LOW_EFFICIENCY` contradicts `FAILED_BO_REV` and `VWAP_RECLAIM_REV` (reversal bars by definition have low Kaufman ER — blocked 3/3 NSE `FAILED_BO_REV` winners, `+₹5,233`).
6. **Lane Daily Loss Placeholder Bleed (`trading_params.py` + `execution/risk_manager.py:249`)**: `max_daily_loss_rs = 150_000.0` on all 3 lanes lets NSE Stocks burn the entire account 8% cap (`₹12,000`) and trigger `ACCOUNT_DAILY_LOSS`, shutting down MCX Crude/NatGas for the evening US session. Fix: restore real per-lane caps (`MCX_CRUDE: ₹6,000`, `MCX_NATGAS: ₹4,000`, `NSE_STOCK: ₹7,500`) and split `ACCOUNT_DAILY_LOSS` vs `ACCOUNT_OPEN_RISK_ROOM` labels in `risk_manager.py:287`.
7. **Option SL Tick-Confirmation Overshoot (`trading_params.py`)**: `opt_stop_confirm_ticks = 3` on NSE caused `-₹3,299` gross overshoot beyond `-1.00R` across 10 `EXIT_OPT_SL` trades (avg `-1.24R`, worst `-1.44R`), while **0 / 48 winners** ever touched `-1.00R` MAE. Fix: reduce NSE `opt_stop_confirm_ticks` from `3 -> 1` (or `2` if preferred).
8. **`STAGE1_OFI_SHIELD` Thin-Bid Red Exit (`strategy/exits.py`)**: Fires at `mfe_r >= 0.55` without checking `executable_bid >= breakeven_px`, locking in net red exits (e.g., `M&M -₹692`). Fix: require `mfe_r >= 0.70` AND `executable_bid >= breakeven_px` (after round-trip charges).
9. **Tape Delta Truncation (`feed/market_data.py:340`)**: `signed_qty_candidate = min(qty, quote.ltq)` silently drops `qty - quote.ltq` whenever multiple trades print between two WS packets.
10. **Historical `core.clock.is_eia_flatten_time` Crash Storm (`reports/daemon_alerts.jsonl`)**: Fired **3,760 times** on 2026-12-11 (10:21-13:31 IST) before the backward-compat alias was added at `core/clock.py:114`. Verify no remaining callers use the old name and rotate/trim `daemon_alerts.jsonl`.
11. **Ops & Lock Path Mismatches**: `ops/start_detached.sh` checks `reports/.daemon.lock` while `core/config.py:42` writes `.daemon.lock` at repo root; `ops/com.titanium.mcx.paper.plist` points to a sibling repo path.

## 3. Phase 1 — Hard Purge & Core Fixes Checklist

- **Setups**:
  - Purge `OFI_EARLY_IGNITION` (`evaluate_intrabar_ignition` in `strategy/strategy_engine.py`, tick hook in `daemon.py`).
  - Purge `rolling_5m_bar` trigger path (closed 5m bars only).
  - Add explicit `allowed_setups` per profile in `trading_params.py` & `core/config.py`:
    - `CRUDEOIL`: `("DONCHIAN_5M", "PDHL_5M")`
    - `NATGASMINI`: `("DONCHIAN_5M", "VWAP_RECLAIM_REV")`
    - `NSE_STOCK`: `("PDHL_5M", "FAILED_BO_REV", "EMA_PULLBACK", "VWAP_RECLAIM_REV")`
- **Filters**:
  - Purge 5 dead filters & their dead globals: `VWAP_EXTENDED`, `LUNCH_CHOP`, `LOW_EFFICIENCY`, `ADX_EXHAUSTION`, `OVEREXTENDED`.
  - Merge `SPOOFED_BOOK` + `EVAPORATING_BID` into a single `EVAPORATING_BID` filter with per-profile threshold (`CRUDEOIL: 0.35`, `NSE_STOCK: 0.40`, `NATGASMINI: OFF`).
  - Keep `OPT_BELOW_ATP` `LIVE` on `NSE_STOCK` (and `OFF` on `MCX_NATGAS`), remove reversal bypass.
- **Universe (15 -> 11 Instruments)**:
  - **Bench/Remove 4 Tier-3 NSE stocks (`0/16` wins, `-₹27,078` = 88% of desk loss)**: `SBIN`, `HAL`, `HINDALCO`, `TCS`.
  - **Keep 5 Tier-1 NSE**: `M&M`, `LT`, `ICICIBANK`, `SUNPHARMA`, `RELIANCE`.
  - **Keep 4 Tier-2 NSE with guardrails**: `HDFCBANK` (cap `2/day`, block `<09:45`), `INFY`, `BHARTIARTL` (block `VWAP_RECLAIM_REV` or watch closely), `BAJFINANCE` (10-trade probation).
  - **Keep 2 MCX**: `CRUDEOIL` (entry start `13:30` IST to skip dead Asia session `10t +₹9`), `NATGASMINI` (`min_trade_risk_rs: 100 -> 650` to kill `20%` fee drag).
- **Risk & Exits**:
  - Restore real per-lane `max_daily_loss_rs`: `CRUDEOIL: 6000`, `NATGASMINI: 4000`, `NSE_STOCK: 7500`.
  - Drop `NSE_STOCK.max_trades_per_symbol_day`: `5 -> 2`.
  - Reduce NSE `opt_stop_confirm_ticks`: `3 -> 1` (or `2` per user choice).
  - Harden `STAGE1_OFI_SHIELD` (`mfe_r >= 0.70` + `executable_bid >= breakeven_px`).
  - Split `ACCOUNT_DAILY_LOSS` vs `ACCOUNT_OPEN_RISK_ROOM` in `execution/risk_manager.py`.
- **Shadow Lab & Clutter Purge**:
  - Purge 13 legacy Pillar A shadow strategies in `SHADOW_STRATEGIES_BY_PROFILE`.
  - Purge 3 `shadow/cartridges/`.
  - Purge 4 Pillar C exit variants (`V2_WIDE_RUNNER`, `V3_FIXED_20R`, `V4_UNIFIED_TIGHT`, `V5_NO_TRAIL_EOD`) — keep only `V0_BASELINE` vs `V1_CLASSIC_3RUNG`.
  - Fix `ops/start_detached.sh` lock path & `ops/com.titanium.mcx.paper.plist`.
  - Delete `.venv.broken_py313_bak`.

## 4. Phase 2 — Upstox V3 Feed, OI & Broker API Utilization (Telemetry-First)

1. **Near-Month `NSE_FO` Futures Subscription (`+9` WS keys)**:
   - Currently `NSE_EQ` cash equity has `oi = 0` permanently. Subscribe to near-month `NSE_FO` futures for the 9 active NSE stocks alongside `NSE_EQ`.
   - Compute `fut_oi_delta_5m`, `fut_oi_delta_15m`, and 4-quadrant `oi_regime` (`LONG_BUILDUP`, `SHORT_BUILDUP`, `SHORT_COVERING`, `LONG_UNWINDING`).
2. **Option Band Cross-Strike OI & Wall Aggregation**:
   - Already streaming `width=2` (`5` CE + `5` PE strikes per symbol in `daemon.py:944`) with zero aggregation.
   - Compute `band_ce_oi_delta_15m`, `band_pe_oi_delta_15m`, `band_pcr_delta`, and `oi_wall_ahead` (whether strike immediately above/below holds dominant OI concentration).
3. **Wire Orphaned `feed/upstox_broker_api.py` (212L)**:
   - Currently 100% dead code in production (`daemon.py` never calls it).
   - Wire `get_market_timings` / `get_market_status` at startup/rollover (holiday & special-session awareness) and `get_brokerage` for real fee calibration.
4. **Log-Only Telemetry for 10 Sessions (No Live Gating Yet)**:
   - Record `oi_regime`, `fut_oi_delta_15m`, `band_pcr_delta`, `oi_wall_ahead`, `iv_delta_5m`, `theta`, `rs_vs_nifty_pct` on every entry in `reports/trades.jsonl` so we can validate OI filters on real data before gating live trades.

## 5. Verification Gate (Before Marking Complete)
- Run `.venv/bin/python -m unittest discover -s tests -q` (update tests affected by purged strategies/filters/variants) — must be 100% green.
- Verify `core.config.validate_config()` passes cleanly on startup.
- Verify zero broken attribute references across `core/`, `feed/`, `strategy/`, `execution/`, `shadow/`, `daemon.py`.
