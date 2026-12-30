# V5 Master Blueprint — Expert Audit, Mistakes Log & Corrected V5.1 Plan

**Reviewed:** 2026-12-30 IST (verified directly against repo source files, `requirements.txt`, `tests/test_audit_regressions.py` — 15/15 passing, and `git status` — **no `reports/*.jsonl` files were opened**, per `AGENTS.md` Core Rule 3)  
**Original Document Preserved:** The entire original V5.0 draft is kept **100% verbatim and unchanged** in **Part C** below for direct side-by-side comparison.

> [!IMPORTANT]
> **Executive Verdict — Worth Implementing?**  
> **NO — not as written.** Roughly **35–40%** of V5.0 is high-ROI and worth shipping now (additive BE slippage buffer, non-blocking tick recorder, `_presubscribe_drifting_strikes` cooldown/eviction, `_MicroTracker` 180s windows, doc parity). The other **60%** contains **silent no-ops, internal contradictions, stale premises that misread `v4.9`, unmapped blast-radius breaks, underpowered statistics (`n = 20`), and a premature deletion of `strategy/strategy_engine.py`** before any replacement edge is proven. Follow **Part B (Corrected V5.1 Plan)** instead.

---

## Part A: Expert Audit — What You Did Wrong (Side-by-Side vs. Original V5.0)

### A.1 Critical Bugs & Internal Contradictions

| # | Original V5.0 Section | What V5.0 Claimed / Proposed | Actual Code & Why It Is Wrong | Severity |
| :---: | :--- | :--- | :--- | :---: |
| 1 | **§1 Core Quant Thesis** | "`EXHAUSTION_EXTENDED` blocked 14 signals on 2026-12-30, missing +₹18,634 in shadow" and "cumulative session VWAP shuts off trend days." | In the baseline checkpoint V5.0 itself cites (`cp_20261230_v49_drop_vwap_lock`), `EXHAUSTION_EXTENDED` is **already `"SHADOW"`** across `FILTER_ACTION` and all 3 profiles (`trading_params.py:237,252,263,274`), NOT blocking live orders. And `strategy/strategy_engine.py:2048–2093` checks `opt_drift_5m_r >= MAX_ENTRY_OPT_DRIFT_5M_R (0.50)` (with fallback `u_drift_5m_atr >= 1.5 * sl_atr_mult`) — **not cumulative session VWAP** (VWAP distance only remains in `daemon.py:714` `_compute_gate_proximity` UI status). *(Note: `dashboard/analytics.py:353` label is stale: says `≥0.35R` vs `0.50`.)* | **CRITICAL** (stale diagnosis) |
| 2 | **§5 Step 1.3 & Step 1.4 (`full_d30`)** | Switch `daemon.py:2369,2433,2612,2679` to `mode="full_d30"` for 4 symbols and record "L30 depth". | **Silent 100% no-op in 3 places:** (a) `feed/v3_feed.py:493` `_extract_market_depth()` hardcodes `bidAskQuote[:5]` — drops levels 6–30; (b) `feed/v3_feed.py` `_stream_ws_session()` hardcodes `"full"` on reconnect resubscribe (and `_subscribed` is a `Set[str]`, not `Dict[str, str]`), silently downgrading every `full_d30` key back to `"full"`; (c) `core/pricing.py` `book_price_with_depth()` slices `levels[:5]`, and `Quote` has no `top30_*` helpers. Also unverified external API limit: Upstox V3 `full_d30` typically caps subscriptions far below 1,500 (e.g., ~50 keys; 4 symbols × 7 strikes × 2 sides = 56 option keys + futures/underlyings likely exceeds it). | **CRITICAL** (silent no-op + API limit) |
| 3 | **§5 Step 1.2 (`OPT_QUOTE_STALE` → 45s)** | Extend `effective_quote_max_age(q, is_exit=False)` from `10.0s` to `45.0s` for any 2-way book. | **Directly contradicts V5.0's own thesis.** Entering sub-minute **15s** microstructure ignitions (`tape_delta_15s`, `opt_ofi_z`) on a quote that hasn't updated in up to **45 seconds** creates textbook stale-quote adverse selection (great in paper, crushed live). Moreover, `feed/v3_feed.py` `_decode_single_feed()` already emits advancing-timestamp heartbeats every **8.0s** when market state is unchanged, and `daemon.py` `_tick_router()` also enforces `MAX_FEED_AGE_SEC = 10.0s`. Diagnose `age`/`ltt`/`snap` from existing `OPT_QUOTE_STALE` logs (`strategy/strategy_engine.py:1726–1745`) before touching entry staleness. | **CRITICAL** (adverse selection) |
| 4 | **§5 Step 4.3 (`feed/market_data.py` purge)** | Delete `_compute_tr_dm` (`feed/market_data.py:400–413`). | **Breaks `atr14` completely.** `_compute_tr_dm` returns `(tr, pdm, mdm)` — `tr` is required for `atr14` (`feed/market_data.py:451–458`), which drives `sl_atr_mult` option risk sizing. Only `pdm`, `mdm`, and `adx14` should be removed if ADX is ever retired. | **CRITICAL** (runtime breakage) |
| 5 | **§5 Step 1.2 (`FEE_DRAG_HIGH`)** | Add `MAX_FEE_DRAG_PCT_1R = 0.12` and reject in `risk_manager.evaluate()` when `est_charges_rs / max(total_1r_inr, 1.0) > 0.12`. | **3 bugs in 1 line:** (a) **Unit mismatch** — `strategy/strategy_engine.py:2341` and `core/provenance.py:254,305–307` store `fee_drag_pct_1r` as a **0–100 percentage** (e.g., `12.0`), whereas V5.0 sets `0.12` (a ratio), risking silent 100% rejection or UI corruption; (b) `execution/risk_manager.py:206–284` has **no `total_1r_inr` variable** (`est_total_risk` adds spread + charges); must explicitly use `signal.opt_risk_pts * total_units`; (c) Hard-blocking without spawning a ghost reverses `PAPER_DATA_COLLECTION_POLICY` (`trading_params.py:9,24`) and can starve 1-lot symbols where flat brokerage+GST alone is `₹70.80` RT (`BROKERAGE_PER_ORDER_RS = 30.0`, `GST_RATE = 0.18`). | **CRITICAL** (unit bug + policy break) |
| 6 | **§5 Step 1.1 (Multi-change bundle + `EXIT_UNDERLYING_SL`)** | Simultaneously change `rung03_arm_r`, `extra_rungs`, `compute_be_buf_pts`, `EXIT_OFI_PROFIT_LOCK`, AND make `EXIT_UNDERLYING_SL` catastrophic-only (`>= 1.50R`). | **Confounded big-bang edit** — violates V5.0's own §2 Skeptic warning. Disabling 2-tick `1.00R` underlying SL removes the fast safety net when option ticks go stale/thin or hit `air_pocket` (`daemon.py:1985`). Also `0.45R -> -0.35R` leaves only `0.80R` pullback room (4.8% noise on a 6% min-risk option floor) — noise-out cost is completely omitted from §3's table! And `tests/test_audit_regressions.py:206` asserts `NATGASMINI.extra_rungs == ()`. | **HIGH** (confounded + unprotected tail) |
| 7 | **§5 Step 2.2 & §6 (`micro_engine.py` spec)** | Restrict `NATGASMINI`, `ICICIBANK`, `HDFCBANK` to `MICRO_SWEEP_REVERSAL` only; restrict 6 others to `MICRO_LEVEL_IGNITION` only; leave trigger math undefined. | **Contradicts §1's "Multi-commit mixing rule"** — pre-judging cartridges per symbol from mixed-commit PnL means you never test the alternate cartridge out-of-sample. Also missing critical specs: exact numeric thresholds for "break & hold", "sweep + reclaim", "fresh 5m drift", "clear `oi_wall_ahead`", warmup/readiness guards when a freshly drifted ATM strike has empty `180s`/`15m` buffers, `fut_key` vs `NSE_EQ` (cash stocks have no OI/depth!), REST delta-lookup rate-limit safety (`429`/`403`) on a 2s tick loop, `atr14`/SL sizing, and EIA/F&O-ban/earnings blackout reuse. | **HIGH** (underspecified + biased) |
| 8 | **§5 Phase 3 (Statistics & Kill Matrix)** | Require `>= 20` frozen shadow trades per symbol, `PBO < 25%`, `CHURN_BLEED <= 25%`, `OUTLIER_DEPENDENCE`. | **Severely underpowered & undefined math:** At `n = 20` and `σ ≈ 1.0R`, `SE = 0.224R` → 95% CI is **`±0.44R` (0.88R wide)** — cannot distinguish a `+0.25R` winner from a `-0.19R` loser. `PBO` (CSCV) needs a matrix of configs × many time blocks, meaningless on 20 single-symbol trades. `CHURN_BLEED = charges / gross_pnl` explodes near `gross_pnl ≈ 0` (use `charges / gross_winning_pnl`, matching `risk_manager.py:130` `fee_drag_pct`). `OUTLIER_DEPENDENCE` has no formula. | **HIGH** (statistical trap) |
| 9 | **§5 Step 4.2–4.3 (Full Purge of `strategy_engine.py` & indicators)** | Delete `strategy/strategy_engine.py` and strip `vwap`, `ema`, `adx14`, `er_13`, `vol_ratio`, `daily_ema20`. | **Destroys your baseline & free regime telemetry.** Deleting `v4.9` prevents honest same-day A/B comparison on recorded data, and drops free regime tags (e.g., whether `micro_engine` works in trending `er_13 > 0.4` vs chop `er_13 < 0.2`). Also misses `core/config.py:88–96` (`_VALID_SETUPS`), `dashboard/instrument_lab.py:58–62` (`LANE_VALID_SETUPS`), and `tests/test_audit_regressions.py:148,314`. | **HIGH** (irreversible loss of baseline) |

### A.2 Unmapped Blast Radius, Performance Traps & Factual Errors

| # | Original V5.0 Claim / Step | Actual Verified Reality in Codebase |
| :---: | :--- | :--- |
| 10 | **§3:** "`NATGASMINI` has `extra_rungs = ()`; Step 1.1: set `extra_rungs = ((0.65, 0.15), (1.15, 0.70))` across all 3 profiles" | Partially outdated: `CRUDEOIL` (`trading_params.py:326`) and `NSE_STOCK` (`:410`) **already** have `((0.65, 0.15),)`. Only `NATGASMINI` (`:368`) is `()`. Also note `evaluate_classic_three_rung` (`execution/exits.py`) labels `(1.15, 0.70)` triggers under `EXIT_RUNG1_FLOOR` because `active_rung` is already `1` at `0.85R`, masking which rung stopped the trade. |
| 11 | **§5 Step 1.3:** "Widen `_presubscribe_drifting_strikes` to `±3` strikes" | **Already `width=3` (`±3` strikes)** in BOTH `daemon.py:2118` and bootstrap `daemon.py:1565`. What it *actually* lacks is a move threshold (`0.3%`), `30s` cooldown, 18-key cap, and `> ±5` eviction (currently runs on **every fresh underlying tick**). |
| 12 | **§5 Step 1.4:** `record(quote, micro_snap)` inside `_tick_router` | **Hidden hot-path lock contention:** `daemon.py:2329` holds `self._state_lock` in `_tick_router`, and `_MicroTracker.snapshot()` iterates over deques (`_ofi_win`, `_tape_win`, `_ofi_buckets`, `_skew_win`, `_top3_flow_win`) — **O(W), not O(1)**. Calling it per option tick in bursts wastes CPU under the lock. Enqueue raw immutable `Quote` + `trade_qty` (`O(1)`) and compute snapshots lazily off-loop. Also record **underlying/futures ticks**, raw depth levels (not just `top5_*_qty` sums), `is_snapshot`, and add a **disk-retention guard** (~100s MB–1+ GB/day gzipped across ~159 keys). |
| 13 | **§5 Step 1.3 (`_MicroTracker` 180s)** | Note mixed timestamp anchors in `feed/market_data.py`: `_ofi_win` uses `q.ts.timestamp()` (`:133`), while `_tape_win` uses `q.trade_ts.timestamp()` (`:161`). Prune both by explicit time cutoff (`ref_s - 180.0`), not just `maxlen=180` on `_ofi_buckets` (`:102`). Keep option tape separate from underlying/futures tape. |
| 14 | **§5 Step 1.2 (`score_strike_candidate`)** | Formula `-25*rel_spread + gamma/max(abs_spread, tick_size) - theta_burn_penalty` is **dimensionally broken** across symbols (`CRUDEOIL` ₹6000 vs `NATGASMINI` ₹250 vs `RELIANCE` ₹1200) and doesn't handle `gamma is None` / `theta is None` (common in Upstox V3). Normalize dimensionlessly (`gamma * underlying_ltp / max(rel_spread, 1e-4)` or `rel_gamma`, `-abs(theta) / max(mid, 1.0)`) and define `oi_wall_ahead` units (strike vs candidate strike). |
| 15 | **§5 Step 2.1 (`SYMBOL_PROFILES` & retiring `SYMBOL_ENTRY_WINDOWS`)** | **`PROFILES` is read in 14 files** (`core/clock.py`, `core/config.py`, `daemon.py`, `dashboard/{analytics,forensics,instrument_lab,paper_dashboard}.py`, `execution/{position_manager,risk_manager}.py`, `shadow/{shadow_evaluator,shadow_lab}.py`, `strategy/strategy_engine.py`, `tests/test_audit_regressions.py`, `trading_params.py`) + `core/provenance.py:247` (`build_entry_params_snapshot`). Leaving any caller on `cfg.PROFILES[pos.profile_key]` silently ignores `SYMBOL_PROFILES` overrides! **`SYMBOL_ENTRY_WINDOWS` is in 6 files**, including `core/clock.py:133,138`, `tests/test_audit_regressions.py:363`, and `dashboard/instrument_lab.py:139,215,972,1279,1409` (which **AST-edits it live from the UI!**). |
| 16 | **§5 Step 0.1 (Git branch)** | Working tree is **dirty** (`13` modified uncommitted files on `audit/cleanup-20261226`, plus untracked `pyrightconfig.json` & `V5_MASTER_BLUEPRINT.md`). Branching straight away mixes uncommitted `v4.9` edits into V5. Commit/snapshot baseline first. |
| 17 | **§4 `NSE_STOCK` count & §4.4 / §7 UI grep** | `NSE_STOCK` appears in **11** source files (not 12). §4.4 misses `dashboard/static/mcx_dashboard.js:249,654` (`adx_s`), `dashboard/templates/mcx_dashboard.html:200` (`vwap`), `dashboard/paper_dashboard.py:506,509,853` (`vwap_bias`, `ema_bias`, `adx_s`), and `core/io_utils.py:251,257,279–281,305`. §7 grep misses `vwap`, `vwap_bias`, `ema_bias`, `adx_s`, and all 5 legacy setup names. Removing purged keys from `dashboard/analytics.py:FILTER_DISPLAY` breaks historical `shadow_ghosts.jsonl` labels — tag them `[Legacy]` instead (matching `_VARIANT_LABELS` at `analytics.py:372–377`). |
| 18 | **§1 / §2 / §3 Historical PnL numbers** | `274` trades, `-₹53,871`, `-₹14,520`, `₹31,091`, etc. were **NOT re-verified** in this review (did not scan `reports/*.jsonl`, per `AGENTS.md` Core Rule 3). Treat them as **unverified draft figures** and re-check per-checkpoint slices (`v4.9` alone, not pooled `v4.0`–`v4.9`) before tuning any threshold. |
| 19 | **§5 Step 1.1 (`compute_be_buf_pts` rounding)** | Real bug confirmed at `execution/exits.py:33` (`max(2*tick, chg + walk)` drops the 2-tick SL buffer whenever `chg + walk > 2*tick`). Extra edge case: `round_to_tick` can round **down** by `0.5*tick`, and sell-leg charges differ slightly at `floor_px` vs `live_bid`. Use ceiling rounding (`round_up_to_tick`) and note `walk_pts` at entry/current tick doesn't guarantee exit-time depth walk. |
| 20 | **§5 Operational hygiene** | Missing: (a) off-hours-only restart/cutover rule (`AGENTS.md` Rule 4), (b) `open_positions.json` backward compatibility across restarts, (c) `NODE_MAP.md:35` stale claims (`cp_20261229_v49_full_overhaul`, `extra_rungs = ()`, `EXHAUSTION_EXTENDED` `LIVE`, `PAUSED_SYMBOLS` pausing `ICICIBANK`/`HDFCBANK`, `NATGASMINI` `post_rung2_trail_r = 0.0`). |

### A.3 What V5.0 Got RIGHT (Keep These)
- Confirmed **`compute_be_buf_pts`** bug (`execution/exits.py:33`).
- Confirmed **`requirements.txt`** has only `Flask==3.1.3`, `protobuf==6.33.6`, `websockets==15.0.1` — stdlib `.jsonl.gz` tick recorder is the right zero-dependency choice.
- Confirmed **31 production Python modules** (30 + `feed/MarketDataFeed_pb2.py`) and **17** hashed modules in `core/provenance.py:29–47`.
- Good instinct on **not banning symbols from mixed-commit PnL**, adding **180s rolling `_MicroTracker` windows**, adding **30s cooldown / 18-key cap / eviction** to `_presubscribe_drifting_strikes`, and syncing **`NODE_MAP.md:35`**.

---

## Part B: Corrected V5.1 Implementation Plan (Recommended Order)

### Phase 0 — Clean Baseline & Doc Sync (0 Trading Risk)
1. Review and commit (or tag) the 13 currently modified `v4.9` files on `audit/cleanup-20261226`, snapshot `trading_params.py` to `checkpoints/params_history/`, then create `refactor/v5-live-microstructure`.
2. Sync `NODE_MAP.md` (`cp_20261230_v49_drop_vwap_lock`, actual `extra_rungs`, `EXHAUSTION_EXTENDED` `SHADOW`, `PAUSED_SYMBOLS = ()`, `post_rung2_trail_r = 0.35`) and `dashboard/analytics.py:353` label (`0.35R` → `0.50R`).

### Phase 1 — Pure Bug Fixes, Ground-Truth Recorder & Shadow Hypotheses (Zero Entry Disruption)
1. **Fix `compute_be_buf_pts` (`execution/exits.py:33`)** to be strictly additive: `chg_pts + walk_pts + PAPER_SLIPPAGE_TICKS_EXIT_SL * tick_size` with **round-up (`ceil`)** to tick when setting `RUNG_05`/BE floors. Keep existing `EXIT_UNDERLYING_SL` intact.
2. **Add R-rung & OFI-lock candidates to `SHADOW_VARIANTS` FIRST** (do **not** mutate all 3 live profiles at once): test `V8_R045_SHIELD`, `V9_BRIDGE_115` (`(1.15, 0.70)`), and `V10_OFI_LOCK_090` in `shadow/shadow_evaluator.py`, logging distinct exit labels (`EXIT_BRIDGE115_FLOOR`) so rungs aren't masked as `EXIT_RUNG1_FLOOR`. Keep `test_p1_1` passing until shadow data decides promotion.
3. **Add `30s` cooldown, `0.3%` move trigger, `18`-key cap, and `> ±5` strike eviction** to `_presubscribe_drifting_strikes` (`daemon.py:2092–2125`; already `width=3`).
4. **Add zero-dependency non-blocking `feed/tick_recorder.py`** (`.jsonl.gz` via `queue.Queue` + daemon thread):
   - Record **raw immutable `Quote` + `trade_qty` + `is_snapshot`** (zero `_MicroTracker.snapshot()` under `_state_lock`!).
   - Capture underlyings, futures, and options, full decoded depth levels, day-rollover rotation, and a disk-usage cap (e.g., auto-prune or stop recording with alert past configured GB limit).
   - **Before enabling `full_d30`**, verify Upstox V3 account limits & subscription cap for `full_d30`; if adopted, store `key -> mode` dict in `UpstoxV3FeedClient`, preserve mode on reconnect in `_stream_ws_session`, remove `[:5]` hardcoding in `_extract_market_depth`, and split `sub_to_add` by mode in `daemon.py`.
5. **Fix `_MicroTracker` 180s windows** (`ofi_180s`, `tape_delta_180s`, `cvd_delta_180s`) pruned by explicit timestamp cutoff (`ref_s - 180.0`), harmonizing/documenting `q.ts` vs `q.trade_ts` anchors.
6. **Diagnose `OPT_QUOTE_STALE` BEFORE editing `effective_quote_max_age`**: analyze `age`/`ltt`/`snap` breakdown from existing logs. Keep `is_exit=False` freshness strict (`10s`) unless proof shows a transport bug unrelated to dead quotes.
7. **Fee-drag telemetry & optional shadow gate**: reuse `fee_drag_pct_1r` as a **0–100 percentage** (`opt_risk_pts * total_units` denominator, matching `strategy_engine.py:2341` and `core/provenance.py:305`), log **`FEE_DRAG_HIGH` in `SHADOW` mode first** (ghosts in `shadow_ghosts.jsonl`) rather than hard-blocking 1-lot data collection.
8. **Dimensionless strike scorer**: normalize `gamma * underlying_ltp` vs `rel_spread`, handle `gamma=None`/`theta=None` cleanly, and compute explicit strike-distance penalty from `oi_wall_ahead` before replacing `_select_candidate_contract`.

### Phase 2 — Per-Symbol Overlay & Unbiased Parallel Frozen Shadow (`micro_engine.py`)
1. Add `get_symbol_profile(symbol, fallback_key)` in `core/config.py` and **migrate ALL callers of `cfg.PROFILES[...]`** (all 14 files, plus `core/provenance.py:build_entry_params_snapshot` and `dashboard/instrument_lab.py`'s AST writer before retiring `SYMBOL_ENTRY_WINDOWS`). Keep `core/clock.py` and `test_p2` synced.
2. Write `strategy/micro_engine.py` with **explicit numeric definitions** for every parameter (break+hold ticks/sec, sweep excursion + reclaim timeout, `min_opt_ofi_z`, `max_opt_drift_5m_r`, `oi_wall_ahead` distance, warmup/readiness guards for freshly subscribed strikes, WS-only Greeks or rate-limited delta cache, `fut_key` usage for `NSE_EQ`, and reuse of EIA/F&O-ban/earnings guards + `ShadowStrategyLab` exit/flatten mechanics).
3. Run **BOTH** cartridges (`MICRO_LEVEL_IGNITION` **and** `MICRO_SWEEP_REVERSAL`) in parallel **frozen shadow across ALL 10 symbols** alongside live `v4.9` (do **not** pre-restrict symbols or delete `strategy_engine.py`).

### Phase 3 — Statistically Powered Promotion Gate
- **Lane-pooled statistical power:** Require `>= 60–100` frozen shadow trades per lane (or `>= 30` recorded tick-replay sessions) before declaring edge. Per-symbol `n >= 20–30` is a **churn/execution veto only**.
- **Explicit kill formulas:**
  - `fee_drag_pct = total_charges / gross_winning_pnl` (matches `risk_manager.py:130`; veto if `> 25%`).
  - `slippage_stress`: net expectancy must stay `> 0` at `1.5x` slippage and `+15s` fill delay.
  - `outlier_dependence`: leave-top-2-winners-out net expectancy must remain `> 0` (or top 1 trade `< 50%` of net PnL).
  - Chronological half-split must show same sign expectancy in both halves.

### Phase 4 — Conditional Cutover (Only If Phase 3 Passes)
1. Switch live routing outside market hours with `open_positions.json` schema backward compatibility and a clean rollback flag/branch.
2. **Keep `tr`/`atr14` intact** (only drop `pdm`/`mdm`/`adx14` if retiring ADX); keep `[Legacy]` keys in `dashboard/analytics.py:FILTER_DISPLAY` for historical JSONL readability.
3. Update `core/config.py:_VALID_SETUPS`, `dashboard/instrument_lab.py:LANE_VALID_SETUPS`, `core/io_utils.py`, `dashboard/paper_dashboard.py`, `dashboard/static/mcx_dashboard.js`, `dashboard/templates/mcx_dashboard.html`, `core/provenance.py` (`HASHED_CODE_FILES`), and `tests/test_audit_regressions.py` in lockstep.
4. Run full `AGENTS.md` Verification Gate + `unittest` + expanded dead-symbol grep (including `vwap_bias`, `ema_bias`, `adx_s`, and legacy setup names), then sync `NODE_MAP.md` and Obsidian runbooks.

---

## Part C: Original V5.0 Blueprint (Preserved Verbatim for Comparison)

> [!NOTE]
> Everything below this line is the **original unedited V5.0 document**, preserved verbatim so you can compare every claim against Part A & Part B.

---

# V5.0 Master Engineering & Quant Blueprint: Live-Feed Architecture, R-Rung Overhaul & Full Purge

**Repository:** `/Users/raj/Desktop/MCX & Stock Options Trading`  
**Runtime Data Dir:** `/Users/raj/titanium_data/mcx`  
**Baseline Checkpoint:** `cp_20261230_v49_drop_vwap_lock` (`trading_params.py:22`; sync stale `NODE_MAP.md:35` in Phase 0)  
**Target Branch:** `refactor/v5-live-microstructure`  
**Updated:** 2026-12-30 IST (reconciled against all 31 production Python modules, `AGENTS.md`, `requirements.txt`, JS/HTML dashboard files, `tests/test_audit_regressions.py`, and 274 trades across 15 git checkpoints).

---

## 1. Core Quant Thesis: Smarter vs. Dumber (Zero Lag, Zero Blindness)

Empirical forensics across `trades.jsonl` (274 trades across `v4.0`–`v4.9`), `shadow_ghosts.jsonl`, and `_MicroTracker` prove that **both naive extremes fail**:

- **Naive 15s tick triggers without structure = DUMBER**: Historical `OFI_EARLY_IGNITION` lost across 6/8 symbols (`CRUDEOIL` −₹1,494, `NATGASMINI` −₹648, `RELIANCE` −₹1,459, `INFY` −₹3,238, `M&M` −₹2,705, `ICICIBANK` −₹1,258) because raw 15s spikes chase HFT spoofs in mid-range and go blind afterward.
- **5-minute bar-close + VWAP/EMA/ADX/ER13 = ALSO DUMBER**: Waiting for 5m candle closes enters at the peak (`EXIT_OPT_SL` −₹99,326; `EXIT_UNDERLYING_SL` −₹48,118), while cumulative session VWAP shuts off trend days (`EXHAUSTION_EXTENDED` blocked 14 signals on 2026-12-30, missing +₹18,634 in shadow).
- **Multi-commit mixing rule**: `trades.jsonl` spans 15 checkpoints (`v4.0` +₹6,625, `v4.1` +₹11,186, `v4.6–v4.8` −₹51,788, `v4.9` `n=1` trade). Therefore, **no instrument is permanently banned and no numeric threshold is permanently promoted from mixed-commit PnL alone**—every per-symbol parameter in Section 6 starts as a **Phase 2–3 Frozen Shadow Hypothesis** and must pass the Inverted Pyramid kill matrix (`>= 20` frozen shadow trades, `1.5x` slippage stress, `CHURN_BLEED <= 25%`) before live-paper cutover.

### The 3-Horizon Non-Lagging Live-Feed Architecture
1. **Horizon 1 — Structural Context (15m–Session, zero lagging oscillators)**: Pure liquidity & price structure only — `PDH/PDL`, Session High/Low, Rolling 15m/30m Swing High/Low, Pre-US Range (MCX), and live 15m Strike-Band OI Walls (`band_ce/pe_oi_delta_15m`, `oi_wall_ahead`). Zero VWAP, EMA, ADX, or ER13.
2. **Horizon 2 — Coherent Live Ignition (15s + 60s + 180s)**: Fire *only* when live ticks interact with a Horizon-1 structural level (break+hold or sweep+reclaim), confirmed by multi-window live option-book coherence (`tape_delta_15s > 0`, `opt_ofi_z` positive over 60s, rolling `180s` tape/CVD aligned, `top3_flow_ratio` healthy, `micro_price > mid`, and fresh 5m drift so we never buy the top).
3. **Horizon 3 — Continuous Post-Entry Feed Awareness (0s → Exit)**:
   - **0–90s**: Spoof / evaporating-bid guard (`tape_delta_15s` + `top3_flow_ratio`).
   - **1–5m**: Flow-aware time guard using rolling `180s` tape/OFI + `iv_delta_5m` (replaces 30-minute `EXIT_DEAD_TRADE` / `EXIT_STALL_TIME` which bled −₹37,225).
   - **Profit Phase (`MFE >= 0.65R`)**: Bridged R-rung ladder locks net-zero+ breakeven at `+0.65R`, and `EXIT_OFI_PROFIT_LOCK` arms at **`MFE >= 0.90R`** by default (`0.65R` override tested for `INFY` in shadow; averaged **+₹1,355/trade** historically).

---

## 2. Adversarial Decision Panel (`get-more-perspectives`)

**Executive Summary**: All five advisors converge on fixing the R-rung giveback canyons, quote-staleness bug, proactive strike subscription, `_MicroTracker` 180s window, and non-blocking tick recorder immediately, while rejecting any confounded big-bang cutover or mixed-commit PnL hardcoding. Execute in 4 isolated, test-gated phases on branch `refactor/v5-live-microstructure` with a frozen shadow trial across all 10 instruments before purging legacy strategy code.

**Operator**: Wiring sub-minute triggers directly into the 2,818-line `daemon.py` across 10 instruments and 60+ strikes risks event-loop starvation and untraceable fill bugs if shipped alongside exit and config rewrites. Keep `PROFILES["NSE_STOCK"]` as the lane default while overlaying `SYMBOL_PROFILES` via a helper so the 12-file `NSE_STOCK` blast radius (including `mcx_dashboard.js`) never breaks mid-refactor. Throttle live micro-engine checks per symbol (2s) and enforce a 30s re-subscription cooldown with explicit WS cap math.

**Skeptic**: Pooling 274 trades across 15 incompatible git commits to ban symbols or hardcode `opt_ofi_z >= 0.45` is curve-fitting on small subsamples (`n=3` to `12`). Remember `v4.0` (+₹6,625) and `v4.1` (+₹11,186) made money before `v4.6–v4.8` disabled `rung03_arm_r` and stacked filters. Prove every live-feed trigger out-of-sample on recorded ticks and frozen shadow under `1.5x–2.0x` slippage before promoting.

**Visionary**: Adding `feed/tick_recorder.py` to persist Upstox v3 `full_d30` L30 depth, ticks, Greeks, and `_MicroTracker` snapshots into daily gzipped JSONL (zero new dependencies; offline-compactable to Parquet) builds a permanent proprietary dataset for your exact 10 instruments. Within 15–30 sessions, you can run Colab GPU/Numba sweeps (`@inverted-pyramid`) on real option microstructure instead of guessing on live paper.

**Trader / End-User Advocate**: Trust breaks when the bot goes silent on trend days due to hidden VWAP locks or lets `+1.2R` winners bleed back to `+0.35R` through R-rung dead zones. Every trade card must show live microstructure state (`opt_ofi_z`, `top3_flow`, `tape_180s`, active R-rung floor, net locked ₹) with zero disabled zombie filters confusing future audits.

**Finance / Risk Mind**: Statutory fees + brokerage consumed **₹31,091** against **−₹14,520** gross PnL (68% of total net loss), and `0.30R–0.65R` green-to-red reversals bled **−₹53,871**. Moving to faster triggers carries severe churn-bleed ruin risk unless gated by a hard `fee_drag_pct_1r <= 12%` ceiling and a bridged R-rung ladder that protects profits net of 2-tick exit slippage.

**6-Month Pre-Mortem**: Six months out, v5.0 failed because sub-minute triggers tuned on tiny multi-commit samples doubled turnover, bleeding out to brokerage/STT/CTT and wide spreads without tick-level replay to diagnose fill drift.

**Disconfirmation / Flip Condition**: Halt the sub-minute cutover and revert to pure structural level breaks (`PDHL`/Pre-US/30m swing + `EVAPORATING_BID` + fixed R-rung ladder) if the frozen 20-trade-per-instrument shadow trial exhibits `CHURN_BLEED > 25%` of gross PnL or negative net expectancy under `1.5x` slippage stress.

---

## 3. R-Rung Exit Ladder Audit & Exact Fix

### Verified Giveback Leaks (`trades.jsonl` + `execution/exits.py:17–34, 169–299`)
| MFE Zone | `n` | Avg MFE | Avg Realized R | Giveback | Green → Red | Net P&L | Verified Code Bug |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| **`0.30R–0.65R`** | 54 | `+0.45R` | `−0.54R` | **`0.99R`** | **92.6%** | **−₹53,871** | `rung03_arm_r = 0.0` in all 3 profiles (`trading_params.py:318,360,402`); `NATGASMINI` has `extra_rungs = ()` (`:368`). |
| **`0.65R–0.85R`** | 31 | `+0.75R` | `−0.07R` | **`0.82R`** | **38.7%** | +₹430 | `compute_be_buf_pts` (`exits.py:33`) uses `max(2.0 * tick_size, chg_pts + walk_pts)` — a **minimum floor**, NOT an additive 2-tick SL slippage buffer. Whenever `chg_pts + walk_pts > 2 * tick_size`, it adds **0 ticks** for `PAPER_SLIPPAGE_TICKS_EXIT_SL = 2`, so `EXIT_RUNG05_FLOOR` exits red (−₹216 avg). |
| **`0.85R–1.50R`** | 50 | `+1.16R` | `+0.47R` | **`0.69R`** | 8.0% | +₹44,641 | **1.10R Canyon**: R1 locks `+0.35R` (`+0.30R` NSE), then zero ratchet/trail until `rung2_arm_r = 1.50`. |
| **`1.50R–2.50R`** | 35 | `+1.87R` | `+1.45R` | `0.41R` | 0.0% | +₹91,143 | `post_rung2_trail_r = 0.35` only arms here. |

### Exact Replacement Ladder
1. **R0.45 Loss Shield**: `rung03_arm_r = 0.45`, `rung03_floor_r = -0.35` (cuts full `-1R` stopouts after directional proof without choking entry noise).
2. **True Net-Zero BE (`+0.65R -> BE+`)**: Update `compute_be_buf_pts` (`execution/exits.py:30–33`) from `max(2.0 * tick_size, chg_pts + walk_pts)` to `chg_pts + walk_pts + PAPER_SLIPPAGE_TICKS_EXIT_SL * float(tick_size)` so BE exits are genuinely `>= ₹0` net after 2-tick SL slippage.
3. **Bridge Rung (`+1.15R -> +0.70R`)**: Add `(1.15, 0.70)` to `extra_rungs` across all profiles to eliminate the `0.85R -> 1.50R` canyon.
4. **Live `EXIT_OFI_PROFIT_LOCK`**: Arm at `mfe_r >= profile.ofi_profit_lock_arm_r` (default `0.90R`; `0.65R` shadow hypothesis for `INFY`) when `opt_ofi_z < -0.50` and `top3_flow_ratio < evap_ratio`, tightening stop to `max(cur_sl, peak_bid - 0.25 * opt_risk_pts)`.
5. **Flow-Aware Time Guard**: Replace `DEAD_TRADE_MAX_BARS` (30m) with wall-clock `dead_trade_sec` (180–240s) + `mfe_r < 0.35R` + `opt_tape_delta_180s <= 0` + `opt_ofi_z <= 0`.
6. **Catastrophic-Only Underlying SL**: Keep option-book SL as primary; fire `EXIT_UNDERLYING_SL` only on `>= 1.50R` catastrophic breach (`execution/position_manager.py:345–440`).

---

## 4. Full Verified Blast-Radius Map (Scanned Across All 31 Production Modules)

Every symbol/constant slated for edit or purge with exact file + line numbers:

- **`NSE_STOCK` (12 files — DO NOT break lane key; overlay `SYMBOL_PROFILES` instead)**:
  `core/config.py:[382]`, `core/models.py:[391]`, `core/provenance.py:[259]`, `daemon.py:[901,905,1199,1389,1402,1691,2457]`, `dashboard/forensics.py:[784]`, `dashboard/instrument_lab.py:[61,76,535,538,551,613,692,693,+2]`, `dashboard/paper_dashboard.py:[305,1026]`, `dashboard/static/mcx_dashboard.js:[845,919,1240,1259]`, `strategy/strategy_engine.py:[2179]`, `tests/test_audit_regressions.py:[365,436]`, `trading_params.py:[6,228,272,373]`.
- **`MAX_ENTRY_VWAP_DIST_ATR`**: `core/config.py:[248,249]`, `core/provenance.py:[177,178]`, `daemon.py:[714]`, `trading_params.py:[216]`.
- **`SWEEP_TRAP_MAX_VWAP_ATR`**: `core/config.py:[265,266]`, `core/provenance.py:[197,198]`, `strategy/strategy_engine.py:[648]`, `trading_params.py:[224]`.
- **`IGNITION_ER_WINDOW`**: `feed/market_data.py:[476]`, `trading_params.py:[207]`.
- **`MAX_ENTRY_ER_13`**: `core/config.py:[252,254]`, `core/provenance.py:[183]`, `dashboard/instrument_lab.py:[156]`, `strategy/strategy_engine.py:[1935]`, `trading_params.py:[218]`.
- **`NR_SQUEEZE_MAX_ER_13`**: `core/config.py:[260,263]`, `core/provenance.py:[194,195]`, `strategy/strategy_engine.py:[530]`, `trading_params.py:[223]`.
- **`EMA_PULLBACK_MAX_BODY_RATIO` / `EMA_PULLBACK_MAX_RANGE_ATR` / `MAX_ENTRY_BODY_RATIO_SHADOW`**: `core/config.py:[255,258]`, `core/provenance.py:[185,186,188,189,191,192]`, `strategy/strategy_engine.py:[439,440,2014]`, `trading_params.py:[220,221,222]`.
- **`DEAD_TRADE_MAX_BARS` / `STAGNATION_BARS_SINCE_PEAK`**: `core/provenance.py:[218,219,220]`, `execution/position_manager.py:[592,593]`, `shadow/shadow_evaluator.py:[295,296]`, `shadow/shadow_lab.py:[679,680]`, `trading_params.py:[176,177]`.
- **`WARMUP_5M_BARS` / `WARMUP_15M_BARS`**: `strategy/strategy_engine.py:[305,307]`, `trading_params.py:[56,57]`.
- **`EXHAUSTION_EXTENDED` / `ER13_EXHAUSTED` / `CLIMAX_BODY_BAR`**: `dashboard/analytics.py:[353,354,358]` (`FILTER_DISPLAY` parity contract), `strategy/strategy_engine.py:[1938..2157]`, `trading_params.py:[237..279]`.
- **`SYMBOL_ENTRY_WINDOWS` (`trading_params.py:148–156`)**: Retire into `SYMBOL_PROFILES` in Phase 2 so there is a single source of truth for per-symbol windows.
- **`ema_fast` / `ema_slow`**: `core/config.py:[109,110,289,290]`, `daemon.py:[722,724,950,951,999,1000,1488..1494,+9]`, `feed/market_data.py:[341,342,387,388,434..440,627..677]`, `strategy/strategy_engine.py:[446..863]`, `trading_params.py:[300,301,342,343,384,385]`.
- **`adx_min` / `adx_lunch_min` / `adx14`**: `core/config.py:[111,112]`, `core/io_utils.py:[280,281]`, `daemon.py:[720,721,1170,1171]`, `dashboard/instrument_lab.py:[129,130,262,263]`, `dashboard/paper_dashboard.py:[489]`, `feed/market_data.py:[344,390,465,467,942]`, `strategy/strategy_engine.py:[633..2232]`, `trading_params.py:[302,303,344,345,386,387]`.
- **`min_body_ratio` / `min_vol_ratio` / `vol_ratio`**: `core/config.py:[114,115]`, `core/io_utils.py:[257]`, `daemon.py:[717,718,719,1036,1037,1145]`, `dashboard/instrument_lab.py:[128,261]`, `feed/market_data.py:[347,578,945]`, `strategy/strategy_engine.py:[497..1396]`, `trading_params.py:[305,306,347,348,389,390]`.
- **`er_13` / `vwap` / `daily_ema20`**: `core/io_utils.py:[251,279,305]`, `daemon.py:[722,724,945,988,990,1017,1018,1139,1169,+4]`, `feed/market_data.py:[339,345,350,425,564,572,642,644,920,924,933,943,948]`, `strategy/strategy_engine.py:[406..2060]`.
- **Provenance Module Hash Count (`core/provenance.py:29–47` & `tests/test_audit_regressions.py:339–340`)**:
  - Baseline: **17** hashed modules (includes `strategy/strategy_engine.py`).
  - After Step 1.4 (`+feed/tick_recorder.py`): **18** modules.
  - After Step 2.2 (`+strategy/micro_engine.py`): **19** modules.
  - After Step 4.3 (`-strategy/strategy_engine.py`): **18** modules (update `test_p1_4_provenance_hashes_*` to assert exact count at each transition).
- **Note on `shadow_exits.jsonl` & `shadow_trades.jsonl`**: Verified healthy—they store nested `rules` and `variants` dicts respectively.

---

## 5. Exact Step-by-Step Execution Flow (Read → Edit → Verify After Every Point)

**Mandatory Operating Rules (`AGENTS.md` Core Rules 2, 5, 6) for Every Sub-Step:**
1. **CHECKPOINT**: Before any edit to `trading_params.py`, save a timestamped checkpoint copy in `checkpoints/params_history/`.
2. **READ**: Read every target file (or exact range) BEFORE making any edit.
3. **EDIT**: Edit only the files scoped to that sub-step.
4. **FULL VERIFICATION GATE** (must pass 100% after every sub-step):
   ```bash
   PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m py_compile \
     daemon.py trading_params.py core/*.py dashboard/*.py execution/*.py feed/*.py shadow/*.py strategy/*.py
   osascript -l JavaScript -e 'function run(a){ new Function(a[0]); return "OK"; }' "$(cat dashboard/static/mcx_dashboard.js)"
   bash -n ops/install_launchagent.sh ops/start_detached.sh && plutil -lint ops/com.titanium.mcx.paper.plist
   .venv/bin/python -m unittest discover -s tests -v
   ```
5. **OBSIDIAN SYNC**: At the end of each phase (Phases 1, 2, 4), sync `/Users/raj/Desktop/Obsidian /MCX and stock options trading` (`08_Runbooks/Desk_Runbook.md`, `00_Home/Command_Center.md`) and `NODE_MAP.md`.

### Phase 0 — Branch, Checkpoint & Doc Parity
- **Step 0.1**: Sync `NODE_MAP.md:35` (`cp_20261229_v49_full_overhaul` → `cp_20261230_v49_drop_vwap_lock`), snapshot `trading_params.py` into `checkpoints/params_history/`, and branch cleanly: `git checkout -b refactor/v5-live-microstructure`.
- **Validation**: Full `AGENTS.md` Verification Gate + `unittest` (15 tests pass).

### Phase 1 — Stop Giveback, Fix Feed/Pricing Loopholes & Start Ground-Truth Recording (Zero Entry-Trigger Disruption)

#### Step 1.1 — R-Rung Giveback Fix & Additive Slippage-Aware Breakeven
- **Read first**: `trading_params.py` (L165–420), `execution/exits.py` (L1–305), `execution/position_manager.py` (L40–90, L345–445), `tests/test_audit_regressions.py` (L132–240).
- **Edit `trading_params.py`**:
  - Set `rung03_arm_r = 0.45`, `rung03_floor_r = -0.35` across `CRUDEOIL`, `NATGASMINI`, `NSE_STOCK`.
  - Set `extra_rungs = ((0.65, 0.15), (1.15, 0.70))` across all 3 profiles (eliminating `NATGASMINI`'s `()` gap and the `0.85R -> 1.50R` canyon).
  - Add global default `MAX_FEE_DRAG_PCT_1R = 0.12` and `OFI_PROFIT_LOCK_ARM_R = 0.90`.
- **Edit `execution/exits.py`**:
  - L30–33 (`compute_be_buf_pts`): replace `return max(2.0 * float(tick_size), chg_pts + walk_pts)` with `return chg_pts + walk_pts + float(cfg.PAPER_SLIPPAGE_TICKS_EXIT_SL) * float(tick_size)` (additive 2-tick SL slippage buffer, not a floor).
  - Add helper `evaluate_ofi_profit_lock(mfe_r, opt_ofi_z, top3_flow_ratio, evap_ratio, peak_bid, opt_risk_pts, cur_sl, tick_size, arm_r=0.90)`.
- **Edit `execution/position_manager.py`**:
  - L345–440 (`_evaluate_tick_stops`, `_check_underlying_sl_tick`): restrict `EXIT_UNDERLYING_SL` to catastrophic breach (`>= UNDERLYING_STOP_CATASTROPHIC_R = 1.50R`) so normal intraday wicks don't double-stop options.
  - Wire `evaluate_ofi_profit_lock` inside `on_tick` (L443–565) when live `_MicroTracker` snapshot is passed.
- **Validation**: Add unit tests verifying (a) `0.45R -> -0.35R`, (b) `compute_be_buf_pts` is strictly additive (`chg_pts + walk_pts + 2*tick_size`), (c) `1.15R -> +0.70R` bridge, (d) `EXIT_OFI_PROFIT_LOCK` at `0.90R`, (e) non-catastrophic underlying wick does NOT trigger `EXIT_UNDERLYING_SL`. Run full Verification Gate.

#### Step 1.2 — `OPT_QUOTE_STALE` Entry Fix, Net-New `FEE_DRAG_HIGH` Gate & `gamma/spread` Strike Scorer
- **Read first**: `core/pricing.py` (L215–278), `core/models.py` (L80–115), `strategy/strategy_engine.py` (L1439–1605, L2330–2390), `execution/risk_manager.py` (L207–284).
- **Edit `core/pricing.py`**:
  - L219–235 (`effective_quote_max_age`): currently returns `10s` (`MAX_FEED_AGE_SEC`) when `is_exit=False` and `max(MAX_FEED_AGE_SEC, 30.0)` ONLY when `is_exit=True` (`is_snapshot` is already rejected in `Quote.is_fresh()` at `core/models.py:89`). Extend the `has_two_way_book` check to **`is_exit=False` as well** and raise the 2-way book cap from `30.0s` to `45.0s` (still guarded by `Quote.is_fresh()` rejecting snapshots, `ltt_age <= profile.max_opt_ltt_age_sec` (60s), and global `ws_connected` / `feed_age <= 10s`).
  - Add `score_strike_candidate(contract, quote, delta, oi_wall_ahead)` combining `-25 * rel_spread`, `gamma / max(abs_spread, tick_size)`, `-theta_burn_penalty`, depth bonus, and `-oi_wall_penalty`.
- **Edit `execution/risk_manager.py`** (net-new gate inside `evaluate`, L207–284):
  - Compute `fee_drag_pct_1r = est_charges_rs / max(total_1r_inr, 1.0)` and compare against `getattr(profile, "max_fee_drag_pct_1r", cfg.MAX_FEE_DRAG_PCT_1R)`. Reject with reason `"FEE_DRAG_HIGH"` when exceeded.
- **Edit `strategy/strategy_engine.py`**:
  - L1548–1602 (`_select_candidate_contract`): call `score_strike_candidate` instead of spread/delta-only scoring.
- **Validation**: Add unit tests for (a) quiet 15s live 2-way book passes `is_exit=False` freshness while `is_snapshot=True` or 70s `ltt_age` fails, (b) `FEE_DRAG_HIGH` rejection in `risk_manager.evaluate`, (c) `gamma/spread` + `oi_wall` strike ranking. Run full Verification Gate.

#### Step 1.3 — `_MicroTracker` 180s Rolling Windows, Bounded `±3` Strike Pre-Subscription & `full_d30`
- **Read first**: `feed/market_data.py` (L48–330), `daemon.py` (L2092–2155, L2350–2440, L2600–2690), `feed/v3_feed.py` (L260–310).
- **Edit `feed/market_data.py`**:
  - Add `ofi_180s`, `tape_delta_180s`, and `cvd_delta_180s` to `MicrostructureSnapshot` (L48–75) and `_MicroTracker` (L83–285) using a 180-second rolling deque.
- **Edit `daemon.py`**:
  - L2092–2125 (`_presubscribe_drifting_strikes`): widen proactive strike pre-subscription to **`±3` strikes** around spot on every `0.3%` underlying move with explicit WS safety bounds:
    - **Subscription Cap Math**: `10 symbols × 7 strikes (±3) × 2 sides (CE/PE) = 140 option keys + ~19 underlyings/futures = ~159 total keys` (10.6% of `MAX_WS_SUBSCRIPTIONS = 1500`).
    - **Anti-Churn Throttle**: Enforce a **30-second per-symbol re-subscription cooldown**, a hard **per-symbol active option-key cap of 18 keys**, and **unsubscribe eviction** of any non-held strike drifting `> ±5` strikes away from spot.
  - L2369, L2433, L2612, L2679: route `mode="full_d30"` for `FULL_D30_SYMBOLS = ("CRUDEOIL", "RELIANCE", "SUNPHARMA", "LT")` and `mode="full"` for the rest.
- **Validation**: Unit test `_MicroTracker` 180s rolling window pruning, `cvd_delta_180s`, and `_presubscribe_drifting_strikes` 30s cooldown + 18-key cap. Run full Verification Gate.

#### Step 1.4 — Zero-Dependency Non-Blocking Tick Recorder (`feed/tick_recorder.py` — Stage 0 Ground Truth)
- **Dependency Check**: `requirements.txt` contains ONLY `Flask==3.1.3`, `protobuf==6.33.6`, `websockets==15.0.1` (`pyarrow` is NOT installed). Do NOT add a brittle `pyarrow` runtime dependency; write **stdlib gzipped JSONL (`.jsonl.gz`)** natively (offline-compactable to Parquet in Colab/batch scripts).
- **Read first**: `daemon.py` (L2340–2375, L2530–2580), `core/provenance.py` (L1–120), `tests/test_audit_regressions.py` (L339–353).
- **Create `feed/tick_recorder.py`**:
  - Bounded `queue.Queue(maxsize=10000)` + dedicated background writer thread (`daemon=True`) that flushes batches every 60s (and on clean shutdown) to `$TITANIUM_DATA_DIR/ticks/YYYY-MM-DD/<symbol>.jsonl.gz`.
  - `record(quote, micro_snap)` uses `put_nowait()` (`O(1)`, drops with counter increment if full—strictly zero blocking on the asyncio event loop).
  - Captures `ts`, `ltp`, `bid`, `ask`, `top5_bid_qty`, `top5_ask_qty`, `ltq`, `vtt`, `oi`, `iv`, `delta`, `gamma`, `theta`, `vega`, `tbq`, `tsq`, `ofi_z`, `tape_delta_15s`, `tape_delta_60s`, `tape_delta_180s`, `cvd_delta_180s`, `micro_price`, `top3_flow_ratio`.
- **Edit `daemon.py`**: hook `self.tick_recorder.record(quote, micro_snap)` inside tick dispatch and call `self.tick_recorder.close()` in `_run_eod_auto_shutdown`.
- **Edit `core/provenance.py` & `tests/test_audit_regressions.py`**: register `feed/tick_recorder.py` in `HASHED_CODE_FILES` (**17 → 18 modules**) and update `test_p1_4_provenance_hashes_*` to assert `len == 18`.
- **Validation**: Unit test `TickRecorder` non-blocking enqueue, flush, close, and gzip reload parity; run full Verification Gate.

---

### Phase 2 — Per-Symbol Config Isolation & `strategy/micro_engine.py` Frozen Shadow Trial

#### Step 2.1 — Per-Symbol Config Overlay (`SYMBOL_PROFILES`) & Retire `SYMBOL_ENTRY_WINDOWS`
- **Read first**: `core/config.py` (L100–432), `trading_params.py` (L130–415).
- **Edit `core/config.py`**: add `get_symbol_profile(symbol: str, fallback_key: str) -> AssetProfile` that merges `SYMBOL_PROFILES[symbol]` on top of the lane default without breaking `PROFILES["NSE_STOCK"]`.
- **Edit `trading_params.py`**:
  - Define isolated `SYMBOL_PROFILES` for all 10 instruments (Section 6 hypotheses), including `entry_window`, `dead_trade_sec`, `allowed_micro_setups`, `evaporating_bid_ratio`, `max_fee_drag_pct_1r`, `ofi_profit_lock_arm_r`, and R-rungs.
  - Retire `SYMBOL_ENTRY_WINDOWS` (`trading_params.py:148–156`) into `SYMBOL_PROFILES` so no duplicate/conflicting entry-window table exists; update all readers in `core/config.py` / `daemon.py` / `strategy/` to read `get_symbol_profile(sym).entry_window`.
  - Keep `PAUSED_SYMBOLS = ()` explicit (or set `PAUSED_SYMBOLS = ("ICICIBANK", "HDFCBANK", "BHARTIARTL")` only if Raj explicitly elects to pause legacy paper entries on those 3 during the shadow trial).
- **Validation**: Unit test verifying all 10 symbols resolve cleanly, `PROFILES["NSE_STOCK"]` stays backward-compatible, and no stale `SYMBOL_ENTRY_WINDOWS` references remain. Run full Verification Gate.

#### Step 2.2 — Build `strategy/micro_engine.py` (Zero VWAP/EMA/ADX/ER13) in Parallel Frozen Shadow
- **Read first**: `feed/market_data.py` (L900–1171), `strategy/strategy_engine.py` (L1613–1780, L2290–2447), `shadow/shadow_lab.py` (L1–200).
- **Create `strategy/micro_engine.py`**:
  - **Horizon-1 Structural Levels**: `PDH/PDL`, Session High/Low, Rolling 15m & 30m Swing High/Low, MCX Pre-US Range (`09:00`–US open), Strike-Band OI Walls (`band_ce/pe_oi_delta_15m`, `oi_wall_ahead`).
  - **Two Orthogonal Cartridges**:
    1. `MICRO_LEVEL_IGNITION`: Tick break & hold of Horizon-1 level + coherent `tape_delta_15s > 0`, `opt_ofi_z >= sym.min_opt_ofi_z`, `cvd_delta_180s` aligned, `micro_price > mid`, `top3_flow_ratio >= sym.evaporating_bid_ratio`, `opt_drift_1m_pct > 0`, fresh 5m drift (`opt_drift_5m_r <= sym.max_opt_drift_5m_r`), `oi_wall_ahead` clear.
    2. `MICRO_SWEEP_REVERSAL`: Tick sweep beyond 30m/PDHL liquidity pool + immediate reclaim + `cvd_delta_180s` flip + `opt_micro_skew > 0` + `top3_flow_ratio` build.
  - **Per-Symbol Cooldown & Throttling**: Evaluate at most once every 2s per symbol on `on_tick`, deduplicating per `(symbol, side, level_key, 15m_bucket)` to prevent signal spam.
- **Wire into `daemon.py` & `shadow/shadow_lab.py`**: Run `micro_engine.py` in **frozen parallel shadow mode across all 10 symbols** (logging to `shadow_micro_trades.jsonl`) alongside live paper for the Stage-5 trial. Do NOT delete `strategy/strategy_engine.py` yet.
- **Edit `core/provenance.py` & `tests/test_audit_regressions.py`**: register `strategy/micro_engine.py` (**18 → 19 modules**; update test to assert `len == 19`).
- **Validation**: Unit tests covering both cartridges, anti-spam dedup, `oi_wall_ahead` rejection, and `0.00` fill parity against `core/pricing.py`. Run full Verification Gate.

---

### Phase 3 — Inverted Pyramid Cut & Promotion Gate (`@inverted-pyramid`)

- **Stage 1–4 Offline Verification (on recorded ticks in `$TITANIUM_DATA_DIR/ticks/`)**:
  - Run per-instrument rank-IC and chronological half-split sign-stability check on all `_MicroTracker` features.
  - Log every tested hypothesis in `$TITANIUM_DATA_DIR/reports/trial_ledger.jsonl`.
  - Apply the **Hostile Kill Matrix**: kill & archive to `graveyard.jsonl` any instrument cartridge failing `PBO >= 25%`, `CHURN_BLEED > 25%` of gross PnL, `HAIRCUT_FLIP` under `1.5x–2.0x` slippage / `+15s` fill delay, `OUTLIER_DEPENDENCE`, or `N < 20` frozen shadow trades.
- **Stage 5 Binary Promotion**: Promote ONLY instruments that pass the 20-trade frozen shadow gate from `FROZEN SHADOW` to `LIVE` on `micro_engine.py`. Any symbol failing stays in `PAUSED_SYMBOLS` (explicitly enforced in `trading_params.py:145`).

---

### Phase 4 — Ordered Cutover, Hard Purge & Dashboard Parity (ZERO Disabled Zombies)

**Execute ONLY after Phase 3 passes Stage-5 parity.** Follow strict cutover ordering so live routing never dangles:

#### Step 4.1 — Switch Live Entry Routing to `micro_engine.py` BEFORE Deleting `strategy_engine.py`
- **Read first**: `daemon.py` (L60–85, L673–1180, L1844–1925, L2258–2375), `execution/position_manager.py` (L568–610), `shadow/shadow_evaluator.py` (L285–320), `shadow/shadow_lab.py` (L665–700).
- **Edit `daemon.py` & `trading_params.py`**:
  - Switch `daemon.py:70` import from `StrategyEngine` to `MicroEngine` and `daemon.py:2300` live entry router from `self.strategy.evaluate_bar_close` to `self.micro_engine.on_tick(...)`.
  - Reconcile `SYMBOL_ALLOWED_SETUPS` (`trading_params.py:159–170`) to `micro_engine` cartridge names (`MICRO_LEVEL_IGNITION`, `MICRO_SWEEP_REVERSAL`) so zero dangling legacy setup names exist.
  - Rewrite `_compute_gate_proximity` (L677–727) and dashboard state builder (L945–1175) to emit live microstructure gauges (`opt_ofi_z`, `u_ofi_z`, `tape_delta_15s/60s/180s`, `top3_flow_ratio`, `oi_wall_ahead`, `fee_drag_pct_1r`).
- **Edit `execution/position_manager.py`, `shadow/shadow_evaluator.py`, `shadow/shadow_lab.py`**:
  - Replace `DEAD_TRADE_MAX_BARS` / `STAGNATION_BARS_SINCE_PEAK` bar counters with wall-clock `dead_trade_sec` + live `_MicroTracker` flow-stall check.
- **Validation**: Full Verification Gate (with `strategy/strategy_engine.py` still untouched until live routing is green).

#### Step 4.2 — Delete `strategy/strategy_engine.py` & Update Provenance to 18 Modules
- **Delete**: `strategy/strategy_engine.py` (2,447 lines of 5m lagging detectors purged completely).
- **Edit `core/provenance.py` & `tests/test_audit_regressions.py`**: remove `strategy/strategy_engine.py` from `HASHED_CODE_FILES` (**19 → 18 modules**) and update `test_p1_4_provenance_hashes_*` to assert `len == 18`.
- **Validation**: Full Verification Gate -> exit `0`.

#### Step 4.3 — Purge Lagging Constants, Fields & Indicator Math
- **Read first**: `trading_params.py`, `core/config.py`, `core/provenance.py`, `core/io_utils.py` (L240–318), `feed/market_data.py` (L334–650, L900–960).
- **Purge from `trading_params.py`**:
  - Delete constants: `WARMUP_5M_BARS` (L56), `WARMUP_15M_BARS` (L57), `DEAD_TRADE_MAX_BARS` (L176), `STAGNATION_BARS_SINCE_PEAK` (L177), `IGNITION_ER_WINDOW` (L207), `MAX_ENTRY_VWAP_DIST_ATR` (L216), `MAX_ENTRY_ER_13` (L218), `MAX_ENTRY_BODY_RATIO_SHADOW` (L220), `EMA_PULLBACK_MAX_BODY_RATIO` (L221), `EMA_PULLBACK_MAX_RANGE_ATR` (L222), `NR_SQUEEZE_MAX_ER_13` (L223), `SWEEP_TRAP_MAX_VWAP_ATR` (L224).
  - Delete zombie keys from `FILTER_ACTION` & `FILTER_ACTION_BY_PROFILE`: `EXHAUSTION_EXTENDED`, `ER13_EXHAUSTED`, `CLIMAX_BODY_BAR`.
  - Delete profile keys `ema_fast`, `ema_slow`, `adx_min`, `adx_lunch_min`, `min_body_ratio`, `min_vol_ratio` from `PROFILE_CONFIGS`.
- **Purge from `core/config.py`, `core/provenance.py`, `core/io_utils.py`**: remove all deleted fields/bindings/formatters and replace with live microstructure fields.
- **Purge from `feed/market_data.py`**: delete `_compute_kaufman_er` (L355–364), `_compute_tr_dm` (L400–413), `er_13`/`prev_er_13`, `vwap`/`prev_vwap`, `ema_fast`/`ema_slow`, `adx14`, `vol_ratio`, `daily_ema20`. Keep pure structural OHLC bars (`pdh`, `pdl`, `session_high_low`, `session_time_range`, `recent_bars_stats`) and all of `_MicroTracker`.
- **Validation**: Full Verification Gate -> exit `0`.

#### Step 4.4 — Purge Dashboard Lagging References, Enforce `FILTER_DISPLAY` Parity & Sync Docs
- **Read first**: `dashboard/analytics.py` (L345–370), `dashboard/forensics.py`, `dashboard/instrument_lab.py` (L120–275), `dashboard/paper_dashboard.py` (L475–510), `NODE_MAP.md`.
- **Edit**:
  - `dashboard/analytics.py`: remove `EXHAUSTION_EXTENDED`, `ER13_EXHAUSTED`, `CLIMAX_BODY_BAR` from `FILTER_DISPLAY` and verify 1-to-1 key parity with `trading_params.FILTER_ACTION` (add a regression test asserting `set(FILTER_DISPLAY) >= set(FILTER_ACTION)` with zero purged keys).
  - `dashboard/instrument_lab.py`: replace `min_vol_ratio`, `adx_min`, `adx_lunch_min`, `MAX_ENTRY_ER_13` with live microstructure filter sliders (`opt_ofi_z`, `top3_flow_ratio`, `fee_drag_pct_1r`).
  - `dashboard/paper_dashboard.py` & `dashboard/forensics.py`: remove `adx14`, `vwap`, `ema_` refs.
  - Regenerate/update `NODE_MAP.md` and Obsidian runbooks; archive/remove `V5_MASTER_BLUEPRINT.md` from repo root after cutover so stale symbol names don't hide in it.
- **Validation**: Full `AGENTS.md` Verification Gate + Section 7 zero-hit dead-code grep -> exit `0`.

---

## 6. Instrument-by-Instrument Shadow-Trial Hypotheses (All 10 Instruments)

> **Governance Rule**: Every window, `dead_trade_sec`, fee cap, and cartridge below is an **initial Phase 2–3 Frozen Shadow Hypothesis**—NOT a hardcoded live production parameter. All 10 instruments run `micro_engine.py` in **FROZEN SHADOW (20-trade gate)** during Phase 2–3 and promote individually only after passing the Hostile Kill Matrix.

| Symbol | Feed Mode | Hypothesis Window (IST) *(replaces `SYMBOL_ENTRY_WINDOWS`)* | Candidate Live Cartridge | Live Confirmation (`_MicroTracker`) | R-Rung & Exit Hypothesis | V5 `micro_engine` Status |
| :--- | :---: | :---: | :--- | :--- | :--- | :---: |
| **`CRUDEOIL`** | `full_d30` | `16:00–20:45` | `MICRO_LEVEL_IGNITION` (Pre-US / 30m) + `MICRO_SWEEP_REVERSAL` | `u_ofi_z` + `opt_ofi_z` + `tbq_tsq` outside `[0.70, 1.30]` + `top3_flow >= 0.35` | `0.45->-0.35`, `0.65->BE+`, `0.85->+0.35`, `1.15->+0.70`, `1.50->+1.15`+trail; `ofi_lock=0.90R`; `dead=240s`; `fee<=10%` | **FROZEN SHADOW (20-trade gate)** |
| **`NATGASMINI`** | `full` | `16:00–20:30` | `MICRO_SWEEP_REVERSAL` **ONLY** | 30m/PDHL sweep + `cvd_180s` flip + `micro_skew > 0` + `abs_spread <= 1.0` + `gamma/spread` | `0.45->-0.35`, `0.65->BE+`, `0.85->+0.35`, `1.15->+0.70`, target `2.25R`; `ofi_lock=0.90R`; `dead=180s`; `fee<=12%` | **FROZEN SHADOW (20-trade gate)** |
| **`SUNPHARMA`** | `full_d30` | `09:30–13:00` | `MICRO_LEVEL_IGNITION` (PDHL / 15m) | `opt_ofi_z` + `opt_drift_1m > 0` + `micro_price > mid` + `top3_flow >= 0.40` | Bridged ladder + OFI runner trail above `1.50R`; `ofi_lock=0.90R`; `dead=240s`; `fee<=12%` | **FROZEN SHADOW (20-trade gate)** |
| **`LT`** | `full_d30` | `09:30–13:00` | `MICRO_LEVEL_IGNITION` (PDHL / 15m) | Futures `cvd_180s` surge + `u_ofi_z` + fresh 5m drift + `top3_flow >= 0.40` | Bridged ladder + `ofi_lock=0.90R`; 3 lots; `dead=240s`; `fee<=12%` | **FROZEN SHADOW (20-trade gate)** |
| **`RELIANCE`** | `full_d30` | `11:00–14:45` | `MICRO_LEVEL_IGNITION` (PDHL / 30m) | Futures `u_ofi_z` + `opt_ofi_z` + `oi_wall_ahead` clear + `micro_skew > 0` | Bridged ladder; catastrophic-only underlying SL; `ofi_lock=0.90R`; `dead=240s`; `fee<=12%` | **FROZEN SHADOW (20-trade gate)** |
| **`INFY`** | `full` | `10:30–13:00` | `MICRO_LEVEL_IGNITION` (15m level) | `tape_delta_15s > 0` + `opt_drift_1m > 0` + strict fresh 5m drift cap | Bridged ladder + **early `ofi_lock=0.65R`**; `dead=240s`; `fee<=12%` | **FROZEN SHADOW (20-trade gate)** |
| **`M&M`** | `full` | `10:30–14:30` | `MICRO_LEVEL_IGNITION` (15m swing) | `tape_delta_15s/60s > 0` + `opt_ofi_z` + `top3_flow >= 0.45` + 60s anti-chase | Bridged ladder + `0.45->-0.35` shield; `ofi_lock=0.90R`; `dead=240s`; `fee<=12%` | **FROZEN SHADOW (20-trade gate)** |
| **`ICICIBANK`** | `full` | `11:30–13:00` | `MICRO_SWEEP_REVERSAL` (OI-Wall Rejection) | `band_oi_delta_15m` unwind + futures `cvd_180s` divergence + `opt_ofi_z` | Bank-pinning ladder (target `2.0R`, `0.45` shield, `dead=180s`, `fee<=12%`) | **FROZEN SHADOW (20-trade gate)** |
| **`HDFCBANK`** | `full` | `10:00–12:55` | `MICRO_SWEEP_REVERSAL` (Liquidity Sweep) | `opt_ofi_z` + strict `EVAPORATING_BID` (`top3_flow >= 0.45`) + bank-beta slot cap | Bank-pinning ladder (target `2.0R`, `0.45` shield, `dead=180s`, `fee<=12%`) | **FROZEN SHADOW (20-trade gate)** |
| **`BHARTIARTL`** | `full` | `09:30–12:00` | `MICRO_LEVEL_IGNITION` (PDHL / 15m) | Strict `gamma/spread` + 2-way depth `>= 2x` order qty + `fee<=12%` + `opt_ofi_z` | Bridged ladder with additive slippage-aware `be_buf_pts`; `dead=180s` | **FROZEN SHADOW (20-trade gate)** |

---

## 7. Post-Purge Dead Code & Dead Constants Verification Gate

After Phase 4 completes, run this exact verification command—**every single pattern MUST return 0 hits** across all `.py`, `.js`, and `.html` files (and archive/remove `V5_MASTER_BLUEPRINT.md` after cutover):

```bash
grep -rnE '\b(MAX_ENTRY_VWAP_DIST_ATR|SWEEP_TRAP_MAX_VWAP_ATR|IGNITION_ER_WINDOW|MAX_ENTRY_ER_13|NR_SQUEEZE_MAX_ER_13|EMA_PULLBACK_MAX_BODY_RATIO|EMA_PULLBACK_MAX_RANGE_ATR|MAX_ENTRY_BODY_RATIO_SHADOW|DEAD_TRADE_MAX_BARS|STAGNATION_BARS_SINCE_PEAK|WARMUP_5M_BARS|WARMUP_15M_BARS|EXHAUSTION_EXTENDED|ER13_EXHAUSTED|CLIMAX_BODY_BAR|SYMBOL_ENTRY_WINDOWS|ema_fast|ema_slow|adx_min|adx_lunch_min|adx14|min_body_ratio|min_vol_ratio|vol_ratio|er_13|daily_ema20|evaluate_bar_close|_detect_ema_pullback|_detect_nr_squeeze_bo|_detect_orb_5m|_detect_sweep_vwap_trap)\b' \
  --include='*.py' --include='*.js' --include='*.html' \
  core daemon.py dashboard execution feed shadow strategy tests trading_params.py
```

### Final Acceptance Checklist
- [ ] Zero hits from the dead-symbol grep above.
- [ ] Full `AGENTS.md` Verification Gate passes (`py_compile`, `osascript` JS `new Function()`, `bash -n`, `plutil -lint`).
- [ ] `.venv/bin/python -m unittest discover -s tests -v` passes 100% (including `len(HASHED_CODE_FILES) == 18` and `FILTER_DISPLAY` parity test).
- [ ] `feed/tick_recorder.py` writes valid daily `.jsonl.gz` files under `$TITANIUM_DATA_DIR/ticks/` with zero event-loop blocking.
- [ ] `micro_engine.py` passes `0.00` replay parity and 20-trade-per-instrument frozen shadow before promoting any symbol.
- [ ] `NODE_MAP.md` and Obsidian runbooks synced, and `V5_MASTER_BLUEPRINT.md` archived/removed cleanly on `refactor/v5-live-microstructure`.
