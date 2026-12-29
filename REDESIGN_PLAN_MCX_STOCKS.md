# MCX & NSE Stock Options — Verified Code Audit & Strategy Redesign Blueprint

**Audit Date:** 2026-12-28  
**Project Root:** `/Users/raj/Desktop/MCX & Stock Options Trading`  
**Audit Scope:** Pure `.py` static inspection (`ast.parse` OK on all 30 `.py` files, `PYTHONDONTWRITEBYTECODE=1`) + isolated synthetic math checks. Zero trade logs, CSVs, JSONLs, SQLite rows, or live broker calls touched. Zero source files modified.  
**Policy:** **PURGE, NEVER DISABLE** for dead, duplicate, unreachable, or contradictory code/filters.

---

## 0. Verified Source Baseline (`sha256_12` on Disk)

| File | Lines | `sha256_12` | `ast.parse` | Primary Audit Batch |
| :--- | ---: | :--- | :--- | :--- |
| `trading_params.py` | 438 | `4ac9781b07e9` | OK | Batch 1, 2, 3 |
| `core/clock.py` | 220 | `8d6cd5f9bdcd` | OK | Batch 1 |
| `core/config.py` | 431 | `845a8ff62160` | OK | Batch 1, 2 |
| `core/pricing.py` | 220 | `288febd1f801` | OK | Batch 1 |
| `feed/v3_feed.py` | 777 | `7971dd579494` | OK | Batch 1 |
| `feed/instrument_resolver.py` | 660 | `f57db554b152` | OK | Verified (OK) |
| `feed/candle_fetcher.py` | 185 | `e3a11aaef1e9` | OK | Batch 2 |
| `feed/upstox_broker_api.py` | 225 | `b0495c617f76` | OK | Batch 2 |
| `feed/market_data.py` | 1238 | `80b8127148d3` | OK | Batch 3 |
| `execution/execution_engine.py` | 188 | `6103e5b95957` | OK | Batch 1, 3 |
| `execution/risk_manager.py` | 521 | `dac4ef8db444` | OK | Batch 1, 2 |
| `execution/exits.py` | 511 | `16b93dbb0b06` | OK | Batch 2 |
| `execution/position_manager.py` | 838 | `bf5dd3c60ae9` | OK | Batch 1, 2 |
| `strategy/strategy_engine.py` | 2460 | `10c19278f8d9` | OK | Batch 1, 3 |
| `shadow/shadow_lab.py` | 760 | `dede675ad6b8` | OK | Batch 1, 3 |
| `shadow/shadow_evaluator.py` | 966 | `d1e68634121a` | OK | Batch 1, 2, 3 |
| `daemon.py` | 2761 | `c2e699a36d3f` | OK | Batch 1, 2 |
| `dashboard/analytics.py` | 776 | `6c32cdacfc37` | OK | Batch 1, 3 |

---

## 1. Targeted Verification Summary (All 5 Audit Areas)

### 1.1 Urgent Jan-2027 Lot Changes, `marketInfo` & CAS 2.0 Safety
1. **Live BOD `lot_size` Confirmed (`feed/instrument_resolver.py:349-424`)**: `InstrumentResolver` ingests live per-expiry `lot_size`, `tick_size`, and `freeze_quantity` directly from Upstox BOD `complete.json.gz` (strictly skipping rows with invalid `lot_size`). However, `trading_params.py:114-125` hardcodes `FIXED_LOTS_BY_SYMBOL` (`HDFCBANK: 2`, `INFY: 1`, etc.), so on the Jan-2027 expiry roll:
   - **`HDFCBANK` (`650 → 750` units/lot, +15.4%)**: 2 fixed lots jump from `1,300 → 1,500` units overnight. At a synthetic ₹28 ATM premium and 15% 1R stop (`₹4.20`), capital jumps `₹36,400 → ₹42,000` (`+₹5,600`) and 1R risk jumps `₹5,460 → ₹6,300` (`+₹840`).
   - **`INFY` (`400 → 500` units/lot, +25.0%)**: 1 fixed lot jumps from `400 → 500` units overnight. At a synthetic ₹32 ATM premium and 15% 1R stop (`₹4.80`), capital jumps `₹12,800 → ₹16,000` (`+₹3,200`) and 1R risk jumps `₹1,920 → ₹2,400` (`+₹480`).
2. **`marketInfo.segmentStatus` Merge Bug (`feed/v3_feed.py:339-344`)**: `self.segment_status.update(parsed)` merges into the existing dict instead of full-replacing. Per Upstox V3 `marketInfo` semantics, each `marketInfo` frame carries the complete authoritative `segmentStatus` map; merging allows stale/removed segment states to linger. Fix: full-replace `self.segment_status = dict(parsed)` and replace (not merge) inside `daemon.py:_on_ws_market_info`.
3. **NSE Cash `15:30` / CAS `15:30–15:40` vs F&O `15:45` (`core/clock.py:56-72`)**:
   - Live NSE positions are protected by `eod_flatten_hhmm_summer/winter = 1515` (`trading_params.py:346-347`, enforced in `daemon.py:2412-2435`).
   - **Residual Gap**: `core/clock.py:72` returns `915 <= hm <= 1545` for **both** `NSE_FO` and `NSE_EQ`, so NSE cash (`NSE_EQ`) ticks during the `15:30–15:40` Closing Auction Session (CAS) are still accepted by `MarketDataStore` (underlying stock bars are built from `NSE_EQ` keys!) and can contaminate late-day equity bars, VWAP/ATR seeds, or any post-exit shadow evaluator ticks. Fix: differentiate `NSE_EQ` (`915 <= hm <= 1530`) from `NSE_FO` (`915 <= hm <= 1545`) in `core/clock.py` and gate `NSE_EQ` bar/tick ingestion past `15:30` in `daemon.py`.

### 1.2 Provenance Gap (Mixed-Version Log Contamination)
- `trades.jsonl` (`position_manager.py:835-836`), `decisions_*.jsonl` (`strategy_engine.py:181-182`), and `shadow_ghosts.jsonl` (`shadow_lab.py:360-361`) only stamp manual `STRATEGY_VERSION` (`"v4.7"`) and `STRATEGY_CHECKPOINT`.
- `orders_*.jsonl` (`execution_engine.py:62-79`) and `shadow_trades.jsonl` (`shadow_evaluator.py:456-475`) stamp **no version or checkpoint at all**.
- Any `.py` edit without a manual checkpoint bump permanently blurs pre/post-edit rows. Solved in Batch 1 via automatic `code_sha256_12` + canonical `params_hash` + concise `entry_params_snapshot`.

### 1.3 Confirmed P0/P1 Code, Filter & Purge Bugs
- **G7 Entry Quote Age Bug (`strategy/strategy_engine.py:1496`)**: Calls `effective_quote_max_age(q)` without `is_exit=False`, silently inheriting default `is_exit=True` (`30.0s` for two-way books in `core/pricing.py:161-174`). Execution (`execution_engine.py:100`) enforces `is_exit=False` (`10.0s`), causing avoidable `REJECTED_EXECUTION` on 10–30s old quotes.
- **Docstring-vs-Code Lie (`execution/execution_engine.py:95-110`)**: Docstring claims `"live Ask/Bid + configured slippage ticks"`, but code executes pure 5-depth VWAP (`book_price`) with **0 slippage ticks** and **0 latency delay**.
- **Unit-Blind `MAX_CHASE_TICKS = 10` (`core/pricing.py:138,144`, `risk_manager.py:389`)**: On NSE (`₹0.05` tick), 10 ticks = `₹0.50` — 3.33% / 33.3% of 1R on a ₹15 option, yet only 0.42% / 3.3% of 1R on a ₹120 option (starving high-premium fills like `LT`/`M&M`/`CRUDEOIL`).
- **Dead Branch `slow_grind_extreme` (`strategy/strategy_engine.py:2056-2090`)**: Requires `(not is_mcx)` and `u_vwap_dist >= 2.5` (or `>= 3.2`), which is 100% shadowed by `vwap_extended` (`(not is_mcx) and u_vwap_dist >= 2.25`). **PURGE.**
- **Duplicate `OI_SHORT_COVERING` (`strategy/strategy_engine.py:1913-1950` vs `1999-2012`)**: Strictly redundant subset of `MCX_OI_QUADRANT_HOSTILE` (`side == PE and oi_regime_val in ("LONG_BUILDUP", "SHORT_COVERING")`). **PURGE** from `strategy_engine.py`, `trading_params.py`, and `dashboard/analytics.py`.
- **Unreachable `MCX_WINTER_ENTRY_START_CRUDE=1730` / `NATGAS=1830` (`trading_params.py:76,78`, `core/clock.py:118-127`)**: `PROFILE_CONFIGS` sets `entry_start_hhmm: 1330` for both MCX lanes, so `if start_hm >= 1700:` is 100% unreachable. Also `trading_params.py:177` header falsely states `(2 NON-REDUNDANT FILTERS)` while `FILTER_ACTION` defines 10 filters. **PURGE** unreachable constants/branches and fix comment.
- **Symmetric Charge Estimation & Missing Spread in Risk (`execution/risk_manager.py:381-388, 470`)**: Prices SELL exit charges at `signal.signal_ask` instead of `stop_px = max(tick, signal_ask - opt_risk_pts)`, and omits bid-ask crossing spread from `est_total_risk`.
- **`LOW_PRE_ENTRY_DRIFT` (`strategy/strategy_engine.py:1555-1593`)**: Measures `bar.close - ref_prev.close` (close-to-close on the 5m bar, except `SWEEP_VWAP_TRAP` uses `bar.close - bar.low`). Directly chokes `NR_SQUEEZE_BO` (a 0.90+ ATR breakout bar that dips below `ref_prev.close` before expanding can still close `< 0.35 ATR` above `ref_prev.close`) and forces late-chase entries on pullbacks/reversals. **PURGE.**
- **`OPT_BELOW_ATP` (`strategy/strategy_engine.py:1609-1623`)**: Blocks `q.ltp < q.atp * 0.98` unless `ofi_ready and ofi_z > 0 and tape_delta_60s > 0`. Structurally fights reversal setups (`VWAP_RECLAIM_REV`, `FAILED_BO_REV`, `SWEEP_VWAP_TRAP`) where the counter-trend option has bled below session ATP all day. **Scope to continuation setups only, or PURGE.**
- **`EVAPORATING_BID` (`strategy/strategy_engine.py:1604-1608`)**: Uses single-snapshot `top3_bid_qty / top3_ask_qty < evap_ratio` with no `ano`/`bno` order counts in Upstox V3, making it vulnerable to single-tick MM quote refreshes/spoofs—even though `_MicroTracker` already computes rolling 5-tick `top3_flow_ratio`. **Replace with multi-tick persistence (`>= 5` ticks) or PURGE.**

### 1.4 Upstox REST `10 OPS` Safety Audit
- `feed/candle_fetcher.py:26`: `_CandleRateLimiter(max_per_sec=15, max_per_30m=1500)` exceeds a 10 OPS safety ceiling during bootstrap (`daemon.py:1428` spawns `ThreadPoolExecutor(max_workers=6)`). Tighten to `max_per_sec=8` and `max_workers=4`.
- `feed/upstox_broker_api.py`: `get_brokerage`, `get_option_greek`, `get_market_timings`, and `get_market_status` have **zero rate limiting**. During multi-symbol 5m bar closes (up to 10 NSE stocks simultaneously), missing WS deltas can trigger synchronous `get_option_greek` bursts alongside `get_brokerage`. Add a shared thread-safe token bucket (`<= 8 req/sec`) inside `UpstoxBrokerAPI._request`.

---

## 2. Synthetic Math Stress Tables (Zero Historical Log Reads)

### 2.1 Jan-2027 Lot-Size Inflation & Gear-1 `₹1,000 / total_units` Distortion
*Synthetic assumptions: representative ATM option premiums, typical 1R = 10% (Crude) / 15% (NatGas & NSE), Gear-1 trail = `min(0.35R, ₹1,000 / total_units)`.*

| Symbol | Fixed Lots | Dec-26 Units | Jan-27 Units | Unit Δ | Synth Prem (₹) | Cap Dec-26 (₹) | Cap Jan-27 (₹) | 1R Jan-27 (₹) | Gear-1 Trail (pts) | Gear-1 Trail (R) | Gear-1 Ticks |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `CRUDEOIL` | 2 | 200 | 200 | +0.0% | 180.0 | 36,000 | 36,000 | 3,600 | 5.000 | **0.278R** | 50.0 |
| `NATGASMINI` | 3 | 750 | 750 | +0.0% | 18.0 | 13,500 | 13,500 | 2,025 | 0.945 | 0.350R | 9.4 |
| **`HDFCBANK`** | 2 | 1,300 | **1,500** | **+15.4%** | 28.0 | 36,400 | **42,000** | **6,300** | **0.667** | **0.159R** | **13.3** |
| **`INFY`** | 1 | 400 | **500** | **+25.0%** | 32.0 | 12,800 | **16,000** | **2,400** | 1.680 | 0.350R | 33.6 |
| `RELIANCE` | 2 | 1,000 | 1,000 | +0.0% | 30.0 | 30,000 | 30,000 | 4,500 | 1.000 | **0.222R** | 20.0 |
| `ICICIBANK` | 1 | 700 | 700 | +0.0% | 25.0 | 17,500 | 17,500 | 2,625 | 1.312 | 0.350R | 26.2 |
| `BHARTIARTL` | 2 | 950 | 950 | +0.0% | 35.0 | 33,250 | 33,250 | 4,988 | 1.053 | **0.201R** | 21.1 |
| `LT` | 3 | 525 | 525 | +0.0% | 75.0 | 39,375 | 39,375 | 5,906 | 1.905 | **0.169R** | 38.1 |
| `M&M` | 2 | 400 | 400 | +0.0% | 65.0 | 26,000 | 26,000 | 3,900 | 2.500 | **0.256R** | 50.0 |
| `SUNPHARMA` | 3 | 1,050 | 1,050 | +0.0% | 35.0 | 36,750 | 36,750 | 5,512 | 0.952 | **0.181R** | 19.0 |

**Key Finding:** The `₹1,000 / total_units` cap causes wild asymmetry across symbols: on `HDFCBANK` (1,500 units), Gear-1 collapses to **`0.159R` (`₹0.67`, 13 ticks)**, choking runners on routine bid noise, while `INFY` and `ICICIBANK` get the full **`0.350R`**. Replacing with pure R-multiple (`post_rung2_trail_r = 0.35`, optionally stepping to `0.25R` above `2.5R` MFE) restores scale-invariant exits.

### 2.2 Friction % of 1R at Current vs Proposed `min_opt_risk_pct`
*Computed via `core.pricing.compute_order_charges` (2026 rates: ₹30/order Upstox Plus + 18% GST + 0.15% NSE STT / 0.05% MCX CTT + exchange txn + stamp) + 1× round-trip bid-ask spread.*

| Scenario | Units | 1R (pts) | 1R (₹) | Statutory Chg (SL) | Spread (₹) | Total Friction (₹) | Chg / 1R | **Total Friction / 1R** | 1R / Spread |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `CRUDEOIL 3%` (curr, 2L, ₹180) | 200 | 5.40 | 1,080.0 | 124.41 | 120.0 | 244.4 | 11.5% | **22.6%** | 9.0× |
| `CRUDEOIL 3%` (curr, 1L, ₹180) | 100 | 5.40 | 540.0 | 97.60 | 60.0 | 157.6 | 18.1% | **29.2%** | 9.0× |
| `CRUDEOIL 3%` (curr, 2L, ₹100) | 200 | 3.00 | 600.0 | 100.58 | 100.0 | 200.6 | 16.8% | **33.4%** | 6.0× |
| **`CRUDEOIL 6%` (prop, 2L, ₹180)** | 200 | 10.80 | 2,160.0 | 123.33 | 120.0 | 243.3 | 5.7% | **11.3%** | 18.0× |
| **`CRUDEOIL 8%` (prop, 2L, ₹180)** | 200 | 14.40 | 2,880.0 | 122.62 | 120.0 | 242.6 | 4.3% | **8.4%** | 24.0× |
| `NATGASMINI 8%` (curr, 3L, ₹18) | 750 | 1.40 | 1,050.0 | 90.26 | 150.0 | 240.3 | 8.6% | **22.9%** | 7.0× |
| `NATGASMINI 8%` (curr, 1L, ₹18) | 250 | 1.40 | 350.0 | 77.29 | 50.0 | 127.3 | **22.1%** | **36.4%** | 7.0× |
| **`NATGASMINI 10%` (prop, 3L, ₹18)** | 750 | 1.80 | 1,350.0 | 89.96 | 150.0 | 240.0 | 6.7% | **17.8%** | 9.0× |
| `HDFCBANK 6%` (Jan-27, 2L, ₹28) | 1,500 | 1.70 | 2,550.0 | 165.48 | 225.0 | 390.5 | 6.5% | **15.3%** | 11.3× |
| **`HDFCBANK 10%` (Jan-27, 2L, ₹28)** | 1,500 | 2.80 | 4,200.0 | 162.31 | 225.0 | 387.3 | 3.9% | **9.2%** | 18.7× |
| `INFY 6%` (Jan-27, 1L, ₹32) | 500 | 1.90 | 950.0 | 106.91 | 100.0 | 206.9 | 11.3% | **21.8%** | 9.5× |
| **`INFY 10%` (Jan-27, 1L, ₹32)** | 500 | 3.20 | 1,600.0 | 105.66 | 100.0 | 205.7 | 6.6% | **12.9%** | 16.0× |
| `ICICIBANK 6%` (1L, ₹25) | 700 | 1.50 | 1,050.0 | 110.27 | 105.0 | 215.3 | 10.5% | **20.5%** | 10.0× |

**Key Finding:** `CRUDEOIL` at `min_opt_risk_pct = 0.03` lets friction eat **22.6%–33.4% of 1R** (and `1R` is only `6×–9×` spread, guaranteeing noise stop-outs). Raising floors to **`CRUDEOIL = 0.06` (or `0.07`)**, **`NATGASMINI = 0.10`**, and **`NSE_STOCK = 0.08` (or `0.10`)** keeps total friction under `~13–18%` of 1R without starving normal ATR-derived stops.

### 2.3 Unit-Blind `MAX_CHASE_TICKS = 10` vs Relative Cap (`min(2.5% prem, 0.20R)`, floor 2 ticks)

| Case | Tick (₹) | Old 10-Tick Cap (₹) | Old % Prem | Old % 1R | **New Relative Cap (₹)** | **New % Prem** | **New % 1R** |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| NSE cheap opt (₹15, 1R=₹1.50) | 0.05 | 0.50 | 3.33% | **33.3%** | **0.30** | 2.00% | 20.0% |
| NSE mid opt (₹35, 1R=₹4.50) | 0.05 | 0.50 | 1.43% | 11.1% | **0.90** | 2.57% | 20.0% |
| NSE high opt (₹120, 1R=₹15.00) | 0.05 | 0.50 | **0.42%** | **3.3%** | **3.00** | 2.50% | 20.0% |
| `NATGASMINI` (₹18, 1R=₹2.70) | 0.10 | 1.00 | **5.56%** | **37.0%** | **0.50** | 2.78% | 18.5% |
| `CRUDEOIL` (₹180, 1R=₹18.00) | 0.10 | 1.00 | **0.56%** | **5.6%** | **3.60** | 2.00% | 20.0% |
| `CRUDEOIL` (₹350, 1R=₹35.00) | 0.10 | 1.00 | **0.29%** | **2.9%** | **7.00** | 2.00% | 20.0% |

---

## 3. Complete Purge List (`PURGE, NEVER DISABLE`)

| Item | Locations | Reason to Purge | Batch |
| :--- | :--- | :--- | :--- |
| `slow_grind_extreme` | `strategy/strategy_engine.py:2074-2088` | 100% shadowed by `vwap_extended` (`>= 2.25`) | Batch 1 |
| `OI_SHORT_COVERING` | `strategy/strategy_engine.py:1913-1950`, `trading_params.py:211,222,231,240`, `dashboard/analytics.py:365` | Strict duplicate subset of `MCX_OI_QUADRANT_HOSTILE` | Batch 1 |
| `MCX_WINTER_ENTRY_START_CRUDE` / `NATGAS` | `trading_params.py:76,78`, `core/clock.py:120-126` | 100% unreachable (`entry_start_hhmm=1330 < 1700`) | Batch 1 |
| `MAX_CHASE_TICKS` | `trading_params.py:54`, `core/pricing.py:138,144`, `execution/risk_manager.py:389`, `strategy/strategy_engine.py:2395` | Unit-blind (`₹0.50` on NSE); replaced by relative `%prem / %1R` cap | Batch 1 |
| `post_rung2_trail_max_inr` | `trading_params.py`, `core/config.py`, `execution/exits.py:234-238`, `shadow/shadow_evaluator.py:173-225` | Fixed-rupee distortion across lot sizes (`0.159R` on HDFCBANK vs `0.350R` on INFY) | Batch 2 |
| `LOW_PRE_ENTRY_DRIFT` | `strategy/strategy_engine.py:1555-1593`, `trading_params.py` (`MIN_PRE_ENTRY_DRIFT_5M_ATR`, `FILTER_ACTION`), `shadow/shadow_lab.py` | Chokes `NR_SQUEEZE_BO` and forces late-chase entries on pullbacks/reversals | Batch 3 |
| Single-tick `EVAPORATING_BID` | `strategy/strategy_engine.py:1604-1608`, `feed/market_data.py:40-71` | Spoof/refresh noise without `ano`/`bno`; replace with 5-tick `top3_flow_ratio` or purge | Batch 3 |
| Redundant Setups (`DONCHIAN_5M`, `US_RANGE_BO`, `NR_SQUEEZE_BO` standalone, `VWAP_RECLAIM_REV`, `FAILED_BO_REV`, `PDHL_5M` standalone) | `strategy/strategy_engine.py`, `trading_params.py` | Overlapping 5m-closed breakout/reversal triggers consolidated into 2–3 orthogonal setups per lane | Batch 3 |

---

## 4. Implementation Blueprint (3 Batches, Exact Before → After Diffs)

---

### `BATCH_1_PROVENANCE_AND_OBJECTIVE_BUGS`
**Goal:** Zero strategy-philosophy risk. Fixes objective bugs, eliminates mixed-version log blindness forever, fixes `marketInfo` & CAS safety, and purges dead/duplicate code.

#### B1.1 — Automatic Provenance (`core/provenance.py` [NEW] + 5 Logger Call Sites)
Create `core/provenance.py` exporting:
- `get_code_sha256_12() -> str`: SHA-256-12 computed once at process boot over sorted canonical bytes of:
  `trading_params.py`, `core/pricing.py`, `core/clock.py`, `strategy/strategy_engine.py`, `execution/risk_manager.py`, `execution/exits.py`, `execution/position_manager.py`, `execution/execution_engine.py`.
- `get_params_hash() -> str`: SHA-256-12 of `json.dumps(..., sort_keys=True)` over active `trading_params` constants (`FIXED_LOTS_BY_SYMBOL`, `FILTER_ACTION`, `PROFILE_CONFIGS`, risk/exit thresholds).
- `get_entry_params_snapshot(profile_key: str, symbol: str) -> Dict[str, Any]`: concise dict (`fixed_lots`, `min_opt_risk_pct`, `sl_atr_mult`, `rung1_arm_r`, `rung2_arm_r`, `post_rung2_trail_r`, `live_filters`, `active_setups`).
- `provenance_fields(profile_key: Optional[str] = None, symbol: Optional[str] = None) -> Dict[str, Any]` returning `strategy_version`, `checkpoint`, `code_sha256_12`, `params_hash` (plus `entry_params_snapshot` when `profile_key` is passed).

Wire `**provenance_fields(...)` into:
1. `execution/position_manager.py:835-837` (`trades.jsonl`)
2. `strategy/strategy_engine.py:181-183` (`decisions_*.jsonl`)
3. `execution/execution_engine.py:62-79` (`orders_*.jsonl` — currently completely unstamped!)
4. `shadow/shadow_lab.py:360-361` (`shadow_ghosts.jsonl`)
5. `shadow/shadow_evaluator.py:456-475` (`shadow_trades.jsonl`) and `daemon.py:500-501` (`daily_summary_*.json`)

#### B1.2 — Fix G7 Entry Quote Age Bug (`strategy/strategy_engine.py:1496`)
```python
# BEFORE (strategy/strategy_engine.py:1496)
        opt_max_age = effective_quote_max_age(q)

# AFTER
        opt_max_age = effective_quote_max_age(q, is_exit=False)
```

#### B1.3 — Fix `marketInfo.segmentStatus` Full-Replace (`feed/v3_feed.py:339-344` & `daemon.py:526-540`)
```python
# BEFORE (feed/v3_feed.py:339-344)
        if parsed:
            self.segment_status.update(parsed)
            self.last_market_info_ts = frame_ts
            if self._on_market_info is not None:
                try:
                    self._on_market_info(dict(self.segment_status), frame_ts)

# AFTER
        if parsed:
            self.segment_status = dict(parsed)
            self.last_market_info_ts = frame_ts
            if self._on_market_info is not None:
                try:
                    self._on_market_info(dict(self.segment_status), frame_ts)
```
And in `daemon.py:526-540`, replace `cur_status` wholesale from `ws_statuses` rather than retaining stale exchange keys when an exchange transitions or disappears from `segment_status`.

#### B1.4 — Differentiate NSE Cash `15:30` / CAS vs F&O `15:45` (`core/clock.py:56-72`)
```python
# BEFORE (core/clock.py:70-72)
    if str(exchange or "").upper() == "MCX_FO":
        return 900 <= hm <= mcx_close_hhmm(dt)
    return 915 <= hm <= 1545

# AFTER
    ex = str(exchange or "").upper()
    if ex == "MCX_FO":
        return 900 <= hm <= mcx_close_hhmm(dt)
    if ex == "NSE_EQ":
        return 915 <= hm <= 1530
    return 915 <= hm <= 1545
```
And in `daemon.py:_tick_router`, drop `NSE_EQ` underlying ticks after `15:30` IST (`clock.hhmm(now) > 1530` when `quote.instrument_key.startswith("NSE_EQ|")`) so CAS `15:30–15:40` auction prints cannot contaminate stock-option bars or VWAP/ATR state.

#### B1.5 — Replace Unit-Blind `MAX_CHASE_TICKS = 10` (`trading_params.py:54`, `core/pricing.py:134-146`, `execution/risk_manager.py:389`)
```python
# BEFORE (trading_params.py:54)
MAX_CHASE_TICKS = 10

# AFTER (trading_params.py)
# Relative chase cap per lane: max(2 * tick, min(pct * ref_px, r_frac * opt_risk_pts))
MAX_CHASE_PREM_PCT_BY_LANE = {
    "MCX_CRUDE": 0.020,
    "MCX_NATGAS": 0.030,
    "NSE_STOCKS": 0.025,
}
MAX_CHASE_R_FRAC = 0.20
```
Add helper `max_chase_pts(ref_px: float, tick_size: float, lane: str, opt_risk_pts: Optional[float] = None) -> float` in `core/pricing.py` and replace `cfg.MAX_CHASE_TICKS * contract.tick_size` in `core/pricing.py:138,144`, `execution/risk_manager.py:389`, and `strategy/strategy_engine.py:2395`.

#### B1.6 — Fix Symmetric Charge Estimation (`execution/risk_manager.py:381-388`)
```python
# BEFORE (execution/risk_manager.py:381-388)
        est_rt_chg_lots = (
            compute_order_charges(
                profile.exchange, "BUY", total_units, signal.signal_ask
            )["total"]
            + compute_order_charges(
                profile.exchange, "SELL", total_units, signal.signal_ask
            )["total"]
        )

# AFTER
        stop_px = max(
            signal.contract.tick_size,
            round_to_tick(signal.signal_ask - signal.opt_risk_pts, signal.contract.tick_size),
        )
        est_rt_chg_lots = (
            compute_order_charges(
                profile.exchange, "BUY", total_units, signal.signal_ask
            )["total"]
            + compute_order_charges(
                profile.exchange, "SELL", total_units, stop_px
            )["total"]
        )
```

#### B1.7 — Purge Dead/Duplicate Code & Fix Stale Docstrings/Comments
1. **PURGE `slow_grind_extreme`** (`strategy/strategy_engine.py:2074-2088`): remove `slow_grind_extreme` block and simplify `range_extreme` to the active `side_range_pos >= max_range_pos and drift_extreme` check.
2. **PURGE `OI_SHORT_COVERING`** (`strategy/strategy_engine.py:1913-1950`, `trading_params.py:211,222,231,240`, `dashboard/analytics.py:365`): delete all references; `MCX_OI_QUADRANT_HOSTILE` already covers it.
3. **PURGE unreachable `MCX_WINTER_ENTRY_START_CRUDE` / `NATGAS`** (`trading_params.py:76,78`, `core/clock.py:120-126`): delete constants and unreachable `if start_hm >= 1700:` branches.
4. **Fix stale header** (`trading_params.py:177`): update `(2 NON-REDUNDANT FILTERS)` to reflect actual active filter list.
5. **Fix docstring lie** (`execution/execution_engine.py:95-97`): accurately state 5-depth VWAP fill (until Batch 3 adds configurable latency/MPP simulator).

---

### `BATCH_2_LOT_RISK_AND_EXIT_MATH`
**Goal:** Eliminate Jan-2027 overnight exposure jumps, remove all-or-nothing lot rejections, fix friction-heavy `CRUDEOIL` 3% stops, remove Gear-1 rupee distortion, add live option time-stop, and enforce `<= 8 OPS` REST safety.

#### B2.1 — Downsize-to-Fit / Risk-Normalized Lot Sizing (`execution/risk_manager.py:374-481`)
Replace fixed all-or-nothing rejection in `_check_capital` and `evaluate` with **two-stage sizing** (Option A: Risk-Normalized capped by `FIXED_LOTS_BY_SYMBOL`, or Option B: Downsize-to-Fit from `FIXED_LOTS_BY_SYMBOL` ceiling):

- **Recommended (Option A — Risk-Normalized with Ceiling + Downsize-to-Fit)**:
  1. Compute per-lot worst-case risk including crossing spread:
     `spread_pts = max(0.0, signal.signal_ask - signal.signal_bid)` (from `signal` / `quote`)  
     `risk_1lot = (signal.opt_risk_pts + spread_pts) * lot_size + rt_chg_1lot`
  2. Target lots = `max(1, min(fixed_ceiling, int(profile.risk_per_trade_rs // risk_1lot)))` (absorbs `HDFCBANK 650→750` and `INFY 400→500` automatically!).
  3. Fit to `avail_cap`, `account_room`, and `lane_room`: decrement `lots` down to `>= 1` while `total_cost > avail_cap` or `est_total_risk > min(account_room, lane_room)`.
  4. Reject with `DOWNSIZE_FEE_DRAG` if `est_rt_chg_total > 0.20 * (signal.opt_risk_pts * total_units)`.
  5. Only reject with `INSUFFICIENT_CAPITAL` / `ACCOUNT_OPEN_RISK_ROOM` / `LANE_OPEN_RISK_ROOM` if even `1 lot` does not fit.

```python
# BEFORE (execution/risk_manager.py:470-474)
        est_total_risk = signal.opt_risk_pts * total_units + est_rt_chg_total
        if est_total_risk > account_room + 1e-6:
            return m.RiskVerdict(False, 0, "ACCOUNT_OPEN_RISK_ROOM")
        if est_total_risk > lane_room + 1e-6:
            return m.RiskVerdict(False, 0, "LANE_OPEN_RISK_ROOM")

# AFTER (downsize-to-fit loop with spread included in risk)
        spread_pts = max(0.0, float(getattr(signal, "signal_spread_pts", 0.0) or 0.0))
        while lots >= 1:
            total_units = lots * lot_size
            stop_px = max(tick, round_to_tick(signal.signal_ask - signal.opt_risk_pts, tick))
            est_rt_chg_total = (
                compute_order_charges(profile.exchange, "BUY", total_units, signal.signal_ask)["total"]
                + compute_order_charges(profile.exchange, "SELL", total_units, stop_px)["total"]
            )
            est_total_risk = (signal.opt_risk_pts + spread_pts) * total_units + est_rt_chg_total
            total_cost = worst_ask * total_units + est_rt_chg_total
            if total_cost <= avail_cap + 1e-6 and est_total_risk <= min(account_room, lane_room) + 1e-6:
                break
            lots -= 1
        if lots < 1:
            return m.RiskVerdict(False, 0, reject_reason_for_binding_constraint)
        if est_rt_chg_total > 0.20 * (signal.opt_risk_pts * total_units):
            return m.RiskVerdict(False, 0, "DOWNSIZE_FEE_DRAG")
```

#### B2.2 — Calibrate `min_opt_risk_pct` Against Friction (`trading_params.py:254-360`)
- `CRUDEOIL`: `min_opt_risk_pct: 0.03 → 0.06` (cuts friction/1R from `22.6%–33.4%` down to `11.3%`, 1R/spread `9× → 18×`)
- `NATGASMINI`: `min_opt_risk_pct: 0.08 → 0.10` (cuts friction/1R from `22.9%` down to `17.8%`)
- `NSE_STOCK`: `min_opt_risk_pct: 0.06 → 0.08` (cuts `INFY`/`ICICIBANK` 1-lot friction/1R from `21%` down to `~15%`)

#### B2.3 — Purge Gear-1 Fixed-Rupee Distortion (`execution/exits.py:232-240` & `shadow/shadow_evaluator.py:173-225`)
```python
# BEFORE (execution/exits.py:232-240)
            if trail_r > 0.0:
                trail_dist = trail_r * opt_risk_pts
                trail_max_inr = float(
                    getattr(profile, "post_rung2_trail_max_inr", 0.0) or 0.0
                )
                if trail_max_inr > 0.0 and units > 0:
                    trail_dist = min(trail_dist, trail_max_inr / float(units))
                trail_cand = round_to_tick(peak_bid - trail_dist, tick_size)
                cand2 = max(cand2, trail_cand)

# AFTER (pure R-multiple, scale-invariant across all lot sizes)
            if trail_r > 0.0:
                eff_trail_r = 0.25 if mfe_r >= 2.5 else trail_r
                trail_dist = eff_trail_r * opt_risk_pts
                trail_cand = round_to_tick(peak_bid - trail_dist, tick_size)
                cand2 = max(cand2, trail_cand)
```
Purge `post_rung2_trail_max_inr` from `trading_params.py`, `core/config.py`, and `shadow/shadow_evaluator.py`.

#### B2.4 — Add Live Option Time-Stop / Theta-Crush Exit (`execution/position_manager.py:536-561` & `shadow/shadow_evaluator.py:306-318`)
Currently `on_5m_bar_close` increments `bars_held` and `bars_since_peak` and does **nothing** live!
```python
# AFTER (execution/position_manager.py:552-561)
        pos.bars_held += 1
        pos.bars_since_peak = int(getattr(pos, "bars_since_peak", 0)) + 1

        if profile.exchange == "MCX_FO" and live_bid > 0:
            exits.evaluate_mcx_shadow_exits(
                pos, live_bid, now or clock.now_ist(), live_iv=live_iv
            )

        # Live stagnant-option time-stop (only when unlocked & below 0.50R MFE)
        max_dead_bars = int(getattr(profile, "dead_trade_max_bars", 6))  # 30 min on 5m
        max_stall_bars = int(getattr(profile, "stagnation_bars_since_peak", 4))  # 20 min
        if (
            not exits.is_profit_locked(pos)
            and pos.active_rung == 0
            and pos.mfe_r < float(cfg.DEAD_TRADE_MAX_PEAK_R)
            and pos.bars_held >= max_dead_bars
            and pos.bars_since_peak >= max_stall_bars
            and not holding_trend
        ):
            self.persist_open_positions()
            return "EXIT_DEAD_TRADE"

        self.persist_open_positions()
        return None
```
Mirror identical logic in `shadow/shadow_evaluator.py:step_5m_bar_close` for 1:1 replay parity.

#### B2.5 — Enforce `<= 8 OPS` Upstox REST Safety (`feed/candle_fetcher.py:26`, `feed/upstox_broker_api.py`, `daemon.py:1428`)
- `feed/candle_fetcher.py:26`: change `max_per_sec=15` → `max_per_sec=8`.
- `daemon.py:1428`: change `ThreadPoolExecutor(max_workers=6)` → `max_workers=4`.
- `feed/upstox_broker_api.py`: add thread-safe `_RestRateLimiter(max_per_sec=8)` inside `_request()` so concurrent `get_brokerage` / `get_option_greek` calls on multi-symbol 5m closes can never breach 10 OPS.

---

### `BATCH_3_SETUP_TRIM_AND_ORTHOGONAL_FILTERS`
**Goal:** Cut 9 overlapping, laggy setups down to a crisp 2–3 orthogonal setup core per lane, replace overlapping/contradictory filters with a 5-gate orthogonal stack, clean up shadow tags, and add a realistic latency + MPP slippage simulator.

#### B3.1 — Setup Bloat Audit (9 Setups → 2–3 Orthogonal Setups per Lane)

| Current Setup | Style | Overlap / Lag Issue | Disposition |
| :--- | :--- | :--- | :--- |
| `ORB_5M` | Breakout | Clean opening-range break; lags on huge 5m bars | **KEEP** (merged into `ORB_SQUEEZE_BO` / `ORB_PDHL_BO`) |
| `US_RANGE_BO` | Breakout | MCX US-open range break; same mechanic as `ORB_5M` | **MERGE** into `ORB_SQUEEZE_BO` (session-anchored range) |
| `NR_SQUEEZE_BO` | Breakout | Good compression trigger, but choked by `LOW_PRE_ENTRY_DRIFT` | **MERGE** into `ORB_SQUEEZE_BO` |
| `PDHL_5M` | Breakout | Overlaps `ORB_5M` & `DONCHIAN_5M` | **MERGE** into `ORB_PDHL_BO` (NSE) / **PURGE** (MCX) |
| `DONCHIAN_5M` | Breakout | Generic 20-bar high/low; redundant with ORB/PDHL/Squeeze, buys tops | **PURGE** |
| `SWEEP_VWAP_TRAP` | Reversal/Trap | High-quality stop-hunt + reclaim; structurally orthogonal to breakouts | **KEEP** (primary reversal setup on all lanes) |
| `VWAP_RECLAIM_REV` | Reversal | Subset of `SWEEP_VWAP_TRAP` without sweep liquidity anchor | **PURGE** (folded into `SWEEP_VWAP_TRAP`) |
| `FAILED_BO_REV` | Reversal | Redundant with `SWEEP_VWAP_TRAP` | **PURGE** (folded into `SWEEP_VWAP_TRAP`) |
| `EMA_PULLBACK` | Continuation | Clean trend pullback when room to HOD/LOD exists | **OPTIONAL 3RD** (or keep on MCX only; purge if aiming for strict 2-setup core) |

**Proposed Core Architecture:**
- **`MCX_CRUDE` & `MCX_NATGAS`**: (1) `ORB_SQUEEZE_BO` (session/compression breakout), (2) `SWEEP_VWAP_TRAP` (sweep + VWAP reclaim), optional (3) `EMA_PULLBACK`.
- **`NSE_STOCKS`**: (1) `ORB_PDHL_BO` (opening/PDHL breakout with early anti-top room), (2) `SWEEP_VWAP_TRAP` (sweep + VWAP reclaim).

#### B3.2 — Filter Cleanup & Minimal 5-Gate Orthogonal Stack
1. **PURGE `LOW_PRE_ENTRY_DRIFT`** (`strategy/strategy_engine.py:1555-1593`): removes contradiction with `NR_SQUEEZE_BO` and late-entry bias.
2. **`OPT_BELOW_ATP` (`strategy/strategy_engine.py:1609-1623`)**: either **PURGE** (recommended if relying on `ofi_z` + `tape_delta_60s`) OR scope strictly to continuation setups (`setup_reason != "SWEEP_VWAP_TRAP"`).
3. **`EVAPORATING_BID` (`strategy/strategy_engine.py:1604-1608`)**: replace single-tick `analyze_orderbook(q)` check with rolling 5-tick `opt_ms.top3_flow_ratio < profile.evaporating_bid_ratio` (requiring `opt_ms.ticks_seen >= 5`), OR **PURGE**.

**Minimal 5-Gate Orthogonal Stack:**
1. **G1 — Feed, Session & Liquidity**: `is_fresh(is_exit=False)` (`<= 10s`), valid 2-way book, spread `%` cap, relative chase cap, optional 5-tick `top3_flow_ratio`.
2. **G2 — Location & Anti-Top Room**: `u_vwap_dist_atr < max_vwap_atr` and `side_range_pos < max_range_pos` (prevents buying exhausted tops on breakouts; waived/inverted appropriately for `SWEEP_VWAP_TRAP`).
3. **G3 — Present-State Flow & Structure**: Setup trigger + live `ofi_z` / `tape_delta_60s` confirmation + `MCX_OI_QUADRANT_HOSTILE` (MCX only).
4. **G4 — Cost-Adjusted Risk & R:R**: Friction-calibrated `min_opt_risk_pct` (`6%` Crude / `10%` NatGas / `8%` NSE), spread included in 1R, `DOWNSIZE_FEE_DRAG <= 20%`.
5. **G5 — State, Cooldown & Exposure**: Downsize-to-fit / risk-normalized lots within `avail_cap`, `account_room`, `lane_room`, symbol cooldown, daily trade cap.

#### B3.3 — `shadow_lab.py` & `shadow_evaluator.py` Impact
- Remove purged filter tags (`OI_SHORT_COVERING`, `LOW_PRE_ENTRY_DRIFT`, `slow_grind_extreme`) from `trading_params.py:FILTER_ACTION` so `shadow_lab.py` only spawns ghosts for active/shadowed gates.
- Remove `post_rung2_trail_max_inr` from `shadow/shadow_evaluator.py:173-225` and `trading_params.py:SHADOW_VARIANTS`, replacing with pure R-multiple variants.
- Add `provenance_fields()` to `shadow_ghosts.jsonl` and `shadow_trades.jsonl`.

#### B3.4 — Configurable Latency-Delay + MPP Slippage Simulator (`execution/execution_engine.py:82-125`)
Replace the 0-slippage / 0-latency fill with a clean, deterministic paper simulator controlled by `trading_params.py`:
- `PAPER_EXEC_LATENCY_MS = 150` (optional async delay or quote-age penalty in paper mode)
- `PAPER_SLIPPAGE_TICKS_ENTRY = 1` (NSE) / `1` (MCX) — adverse tick impact on top of 5-depth VWAP
- `PAPER_SLIPPAGE_TICKS_EXIT_SL = 2` (models Market Price Protection / fast-market stop slippage; `0`–`1` on target exits)
- Log `top_of_book_px`, `book_vwap_px`, `sim_slippage_pts`, `avg_fill_price`, and `provenance_fields()` on every `orders_*.jsonl` row.

---

## 5. Dependency-Safe Implementation Order

1. **`BATCH_1_PROVENANCE_AND_OBJECTIVE_BUGS`** *(Zero behavior risk — apply first)*:
   1. Create `core/provenance.py` → wire into `position_manager.py`, `strategy_engine.py`, `execution_engine.py`, `shadow_lab.py`, `shadow_evaluator.py`, `daemon.py`.
   2. Fix `strategy_engine.py:1496` (`is_exit=False`).
   3. Fix `feed/v3_feed.py:340` (`segment_status = dict(parsed)`) + `daemon.py:_on_ws_market_info`.
   4. Fix `core/clock.py:70-72` (`NSE_EQ` `1530` vs `NSE_FO` `1545`) + `daemon.py` CAS guard.
   5. Replace `MAX_CHASE_TICKS` with `max_chase_pts(...)` in `trading_params.py`, `core/pricing.py`, `risk_manager.py`, `strategy_engine.py`.
   6. Fix symmetric `stop_px` charges in `risk_manager.py:381-388`.
   7. Purge `slow_grind_extreme`, `OI_SHORT_COVERING`, `MCX_WINTER_ENTRY_START_*`, and fix stale header/docstrings.
   8. Run `PYTHONDONTWRITEBYTECODE=1` `ast.parse` + unit/math tests.
2. **`BATCH_2_LOT_RISK_AND_EXIT_MATH`** *(Risk & exit math hardening)*:
   1. Implement downsize-to-fit / risk-normalized sizing + spread-in-risk in `execution/risk_manager.py`.
   2. Raise `min_opt_risk_pct` (`CRUDEOIL 6%`, `NATGASMINI 10%`, `NSE_STOCK 8%`) in `trading_params.py`.
   3. Purge `post_rung2_trail_max_inr` in `execution/exits.py`, `shadow_evaluator.py`, `trading_params.py`, `core/config.py`.
   4. Enable live `EXIT_DEAD_TRADE` time-stop in `execution/position_manager.py` & `shadow/shadow_evaluator.py`.
   5. Add `<= 8 OPS` REST limiter to `feed/upstox_broker_api.py` and tighten `feed/candle_fetcher.py` (`max_per_sec=8`) + `daemon.py` (`max_workers=4`).
3. **`BATCH_3_SETUP_TRIM_AND_ORTHOGONAL_FILTERS`** *(Strategy & simulator redesign)*:
   1. Trim 9 setups → 2–3 orthogonal setups per lane in `strategy/strategy_engine.py` & `trading_params.py`.
   2. Purge `LOW_PRE_ENTRY_DRIFT`; scope or purge `OPT_BELOW_ATP`; replace single-tick `EVAPORATING_BID` with 5-tick `top3_flow_ratio` (or purge).
   3. Align `shadow_lab.py` & `shadow_evaluator.py` tags.
   4. Add configurable latency + MPP slippage simulator to `execution/execution_engine.py`.
