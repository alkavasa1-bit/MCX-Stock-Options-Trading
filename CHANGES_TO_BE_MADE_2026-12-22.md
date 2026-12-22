# Changes To Be Made — Titanium MCX & NSE Stock Options Paper Desk (2026-12-22)

**Repository:** `/Users/raj/Desktop/MCX & Stock Options Trading`  
**Baseline Commit:** `b62fefe` (branch `main`, 15 commits ahead of `origin/main`; zero tracked source files modified)  
**Active Strategy Version:** `v4.4` (`cp_20261222_v44_nse_unblock`)  
**Audit Evidence Basis:** Phases 0–4 (`audit_tmp/ledger.md`, `audit_tmp/audit_notes.md`), Feed/API-Limit Audit, and Fresh Adversarial Refutation Tests (`2026-12-22 IST`).

---

## Executive Rollout Order

Execute changes in **5 strict phases**, verifying each phase with isolated tests (`TITANIUM_DATA_DIR=/tmp/mcx_audit_harness .venv/bin/pytest`) and a clean commit before moving to the next:

1. **Phase 1 (P0 — API Rate-Limit & Feed Reliability):** Stop the `~3,498 req / 21 min` bootstrap REST storm (`REST-01`), eliminate `267` HTTP `403` market-info failures (`REST-02`), and fix `FEED-01` priority-key truncation.
2. **Phase 2 (P1 — Tick Integrity, Freshness & OFI Correctness):** Fix `FEED-05` dedup bypass, `FEED-04` unclamped `atp`/`cp`, `DMN-01` snapshot drop + `ltt_ms` freshness gap, and `STR-18`/`STR-28`/`EXIT-OFI` `MicrostructureTracker` defects.
3. **Phase 3 (P2 — Strategy Filter & Telemetry Calibration — Shadow-First):** Test re-enabling `RSK-09` (`COOLDOWN`), promote/test LOO-verified OOS entry gates (`entry_spread_pct`, `STR-15` drift, `opt_atp_dist_pct`), and monitor single-day conflicting caps (`RSK-07`, `STR-12`).
4. **Phase 4 (P3 — Redundancy & Observability Hygiene):** Instrument silent drop counters (`DMN-01`, `DMN-04`), clean up redundant/dead paths (`STR-01`, `STR-17`, `EXE-04`, `Quote.mid`, `get_brokerage()`), and upgrade Upstox V3 protobuf (`MarketDataFeed_pb2.py`) for Dec 2026 CAS fields.
5. **Phase 5 (P4 — Docs Parity & Ops Pre-Flight):** Sync `NODE_MAP.md` (and create/align architecture docs) to `v4.4` and resolve the macOS GitHub credential mismatch (`HTTP 403` push blocker).

---

## Phase 1 — P0: API Rate-Limit Compliance & Feed Reliability

### 1.1 Stop Bootstrap REST Retry Storm & Add Pacing + Cross-Attempt Caching (`REST-01`)
- **Why:** On `2026-12-21` (`08:55:06–09:16:00 IST`), pre-open intraday candle fetches returned `14/25` series, triggering **66 retries in 21 minutes** (every ~15–20s). Because `_fetch_candle_cache()` (`daemon.py:1213-1227`) creates a fresh local `candle_cache = {}` on every retry with zero pacing across `ThreadPoolExecutor(max_workers=6)`, it fired **~3,498 REST calls in 21 minutes** (`66 × 53` calls), breaching Upstox's documented **`2,000 req / 30 min`** standard API cap by **1.75×** and bursting at `~25–35 req/sec` (close to the `50 req/sec` cap). Additionally, MCX `days/1` unnecessarily hits `/v3/historical-candle/intraday/.../days/1`.
- **What to Change:**
  1. Persist already-seeded series keys per trading day so bootstrap retries fetch **only missing series**, never re-fetching the 14+ already-seeded series.
  2. Replace fixed 15s bootstrap retry with **exponential backoff** (e.g., `30s -> 60s -> 120s -> 300s` cap) and skip intraday-candle completeness failure before exchange market open (`09:00` MCX / `09:15` NSE).
  3. Add a lightweight token-bucket / per-worker pacing guard in `feed/candle_fetcher.py` (e.g., max `15 req/sec` and a hard 30-min budget ceiling well below `2,000`).
  4. Skip the `/intraday/...` URL when `unit == "days"`.
- **How / Files to Update:**
  - `daemon.py` (`_bootstrap_instruments_and_candles`, `_fetch_candle_cache` lines `1213-1227, 1374`)
  - `feed/candle_fetcher.py` (`_fetch_v3_candles`, pacing + skip intraday for `days`)
  - `tests/test_feed_and_broker.py` (add unit tests for retry backoff, cached-series skip, and `days` intraday skip)
- **Verification:** Simulate a partial `14/25` pre-open seed over 30 minutes of mocked clock; assert total HTTP calls stay `< 100` (down from `3,498`) and `days/1` issues 1 URL instead of 2.

### 1.2 Replace Failing REST Market-Timings / Market-Status Calls with WS `marketInfo` (`REST-02`)
- **Why:** `GET /v2/market/timings/{date}`, `/v2/market/status/NSE`, and `/v2/market/status/MCX` failed with **HTTP `403 Forbidden` 100% of the time (`267` failures = `89`× each across both daemon logs)**, always leaving broker status as `None` while wasting REST quota. Meanwhile, Upstox V3 WebSocket already pushes `FeedResponse.marketInfo.segmentStatus` on the live socket (`feed/MarketDataFeed_pb2.py`), and `v3_feed.py` ignores it.
- **What to Change:**
  1. Parse `FeedResponse.marketInfo.segmentStatus` in `feed/v3_feed.py` and expose live segment status (`NSE_EQ`, `NSE_FO`, `MCX_FO`) to `daemon.py`.
  2. Gate or disable the REST `/v2/market/timings` and `/v2/market/status/{ex}` calls on HTTP `403` (trip a daily circuit breaker after the first `403` instead of retrying `81` times in one morning), falling back cleanly to WS `marketInfo` + `core/clock.py` + `market_holidays`.
- **How / Files to Update:**
  - `feed/v3_feed.py` (`_decode_frame`: parse `resp.marketInfo.segmentStatus` and invoke callback/store)
  - `daemon.py` (`_refresh_broker_market_telemetry`: stop retrying on `403`, read WS `segmentStatus`)
  - `feed/upstox_broker_api.py` (surface `403` cleanly so caller can circuit-break)
  - `tests/test_feed_and_broker.py` (test `marketInfo` protobuf parsing and 403 single-shot circuit breaker)
- **Verification:** Replay a `market_info` protobuf frame in L3 harness and confirm `segmentStatus` updates without REST calls; confirm a mocked `403` suppresses repeat REST polls for the session.

### 1.3 Protect Priority Keys Under WS Subscription Cap (`FEED-01`)
- **Why:** `UpstoxV3Feed.subscribe()` (`feed/v3_feed.py:229-250`) slices `new_keys[:room]` without sorting priority keys first. L3 proved that when input exceeds `MAX_WS_SUBSCRIPTIONS = 1500` (`1600 -> 1500`), open-position and underlying priority keys placed at the tail are silently dropped (`priority_at_end_kept=False`). Although live max is currently `168` keys (`11.2%` of cap), this is a latent safety defect if the universe expands.
- **What to Change:** Partition `new_keys` into `[priority_keys] + [non_priority_keys]` before slicing to `room`, and log a `WARNING` alert whenever truncation occurs.
- **How / Files to Update:**
  - `feed/v3_feed.py` (`subscribe` lines `229-250`)
  - `tests/test_feed_and_broker.py` (assert tail priority keys survive `1600 -> 1500` cap)
- **Verification:** Re-run `audit_tmp/harness_feed_md_dmn.py` `[FEED-01]` and confirm `priority_at_end_kept=True`.

---

## Phase 2 — P1: Data Integrity, Quote Freshness & OFI Correctness

### 2.1 Exclude `ts` (`currentTs`) from Quote Deduplication (`FEED-05`)
- **Why:** `feed/v3_feed.py:535-538` checks `if quote != prev`, where `Quote` equality includes `ts = frame_ts`. Upstox heartbeats / re-sent frames with identical market fields and a newer `currentTs` bypass deduplication. Our fresh refutation test proved that `1` real tick + `10` identical-field advancing-`currentTs` ticks inflated `MicrostructureTracker.ticks_seen` from `1` to **`11`** while keeping `ofi_60s=0.0, ofi_z=0.0`, corrupting `STR-28`'s `ticks_seen` readiness check and wasting CPU/queue bandwidth.
- **What to Change:** Compare only market-content fields (or define a `Quote.same_market_state(other)` helper excluding `ts` and `is_snapshot`) for deduplication, while still updating a lightweight `last_frame_ts` heartbeat for the WS health watchdog so quiet markets do not falsely trigger `No WS frames for 45s` disconnects.
- **How / Files to Update:**
  - `core/models.py` (add `same_market_state(other)` on `Quote`)
  - `feed/v3_feed.py` (lines `535-538`: use `same_market_state` for dedup; keep watchdog `last_rx_monotonic` updated on every valid frame)
  - `tests/test_feed_and_broker.py` (verify newer-`ts` identical fields are deduplicated without tripping watchdog)
- **Verification:** Re-run `[FEED-05]` harness and confirm `newer_ts_identical_fields_passed=False` and `ticks_seen == 1`.

### 2.2 Clamp `atp` and `cp` on Out-of-Order `ltt_ms` (`FEED-04`)
- **Why:** When `0 < ltt_ms < prev.ltt_ms` (`feed/v3_feed.py:504-505`), the feed reverts `ltp`, `ltt_ms`, `ltq`, and `vtt` to `prev`, but leaves `atp` and `cp` unclamped (L3 proved `atp_unclamped=999.0` leaked through). `atp` directly feeds the `OPT_BELOW_ATP` gate (`STR-28`, `18` live blocks).
- **What to Change:** When clamping a stale `ltt_ms` frame, also revert `atp` and `cp` to `prev.atp` and `prev.cp` (whenever `prev` has positive values).
- **How / Files to Update:**
  - `feed/v3_feed.py` (lines `504-505`)
  - `tests/test_feed_and_broker.py`
- **Verification:** Re-run `[FEED-04]` harness and assert `atp == prev.atp` and `cp == prev.cp`.

### 2.3 Stop Dropping Initial `is_snapshot=True` Quotes & Separate Frame Age vs. Trade Age (`DMN-01`, `STR-21`)
- **Why:**
  1. `daemon.py:2038` silently `continue`s on `not quote.is_fresh(now, cfg.MAX_FEED_AGE_SEC)`, which rejects **all `is_snapshot=True` ticks** before `md.on_tick()`. That discards initial session OHLC, OI, IV, and option prices on connect/reconnect, contributing to **`5/71` `filter_warmup_blind=True`** trades (`EXHAUSTION_EXTENDED` / `IV_SPIKE_PRE5M` blind) and **`10/71`** missing `opt_delta`/`opt_atp`/`entry_spread_pct` telemetry rows.
  2. Conversely, `Quote.is_fresh()` only checks WS frame `ts` (`currentTs`), not `ltt_ms`. As a result, **`13/71` trades** entered options whose last actual trade (`opt_last_trade_age_sec`) was `>10s` old (up to **`58.6s`** on `M&M`, which exited as `EXIT_DEAD_TRADE`).
- **What to Change:**
  1. Route `is_snapshot=True` quotes into `MarketDataStore.seed_snapshot(quote)` (updating latest quote, session OHLC, IV/OI baselines, and `atp` **without** mutating live intraday bars or triggering bar closes).
  2. Keep `Quote.is_fresh()` for WS transport liveness, and add an explicit configurable `max_opt_ltt_age_sec` guard (e.g., `15–20s` for NSE/MCX options during active entry) in `strategy_engine.py` option eligibility (`STR-21`) so illiquid options with 30–60s stale prints are rejected cleanly.
- **How / Files to Update:**
  - `daemon.py` (`_consume_ticks` line `2030-2038`)
  - `feed/market_data.py` (add `seed_snapshot()` or allow snapshot seeding without bar mutation)
  - `strategy/strategy_engine.py` (`STR-21` option quote check, lines `1268-1287, 1524-1565`)
  - `trading_params.py` (explicit `MAX_OPT_LTT_AGE_SEC` per profile)
  - `tests/test_feed_and_broker.py`, `tests/test_strategy_and_exits.py`
- **Verification:** Confirm snapshot tick populates option quote/IV/OI without creating a bar; confirm option with `currentTs=now` and `ltt_ms = now - 35s` is blocked by `STR-21`.

### 2.4 Fix `MicrostructureTracker` OFI Defects (`STR-18`, `STR-28`, `EXIT-OFI`)
- **Why:** L1–L3 proved four concrete defects in `feed/market_data.py:130-295`:
  1. **No wall-clock pruning in `microstructure()`:** `_prune_window()` only runs in `on_tick()`, so during feed silence `ofi_60s` and `ofi_z` remain frozen at stale values indefinitely (affects all `10` live `EXIT_OFI_*` exits).
  2. **Depth-only zeroing:** `ofi_z` requires `and self._tape_win` (`market_data.py:277`), forcing `ofi_z = 0.0` on pure order-book depth updates even when `ofi_60s = +210.0`.
  3. **Burst z-score inflation:** `_ofi_win` is a 60s time-window deque (unbounded length), while `_ofi_hist` is capped at `maxlen=120` ticks; during fast tick bursts (`180` ticks in 45s), `ofi_z` inflates to `13.38`.
  4. **Mismatched readiness guard (`STR-28`):** `strategy_engine.py:1370-1384` checks `ticks_seen >= 2`, while `ofi_z` returns `0.0` until `>= 5` OFI diffs (`>= 6` real ticks).
- **What to Change:**
  1. Pass `now` into `microstructure(key, now=...)` and prune `_ofi_win` / `_tape_win` against `now - 60s` on read.
  2. Decouple `ofi_z` computation from `bool(self._tape_win)` (keep `tape_delta_60s` as its own separate condition in callers like `STR-28`).
  3. Normalize `ofi_60s` against a matched rolling time-bucketed baseline (e.g., 1s or 5s resampled OFI bars over the last `N` buckets) so tick-rate bursts cannot inflate `ofi_z`.
  4. Expose `ofi_ready: bool` on `MicrostructureSnapshot` (true only when sufficient non-duplicate OFI samples exist) and use it in `STR-28` and `EXIT-OFI` instead of `ticks_seen >= 2`.
- **How / Files to Update:**
  - `feed/market_data.py` (`_MicroTracker` / `MarketDataStore.microstructure` lines `130-295`)
  - `core/models.py` (add `ofi_ready` field to `MicrostructureSnapshot`)
  - `strategy/strategy_engine.py` (`STR-28` lines `1370-1384`)
  - `execution/exits.py` (`EXIT-OFI` lines `239-297, 405-434, 471-497` — pass `now` to `microstructure()`)
  - `tests/test_strategy_and_exits.py` (port `audit_tmp/harness_ofi.py` assertions `T1–T11` into permanent pytest suite)
- **Verification:** Confirm `ofi_60s`/`ofi_z` decay to `0.0` after 61s of silence, depth-only updates produce non-zero `ofi_z`, burst `ofi_z` stays bounded, and `EXIT-OFI` retains its `+₹9,592` (`9W/1L`) protective behavior on clean data.

---

## Phase 3 — P2: Strategy Filter & Parameter Calibration (Shadow-First)

*Rule: Never flip multiple live gates simultaneously. Promote/adjust one parameter group at a time behind a new strategy checkpoint tag and evaluate over >= 5 live paper trading days.*

### 3.1 Evaluate Tightening `SPRD_WIDE` (`STR-23`) via `entry_spread_pct`
- **Why:** Current `max_rel_spread = 0.05` (`5%`) blocked **`0` trades** in 10 days (`UNPROVEN`), yet in our fresh LOO refutation test on unseen `2026-12-22` OOS (`n=15`), `entry_spread_pct > 0.5%` was the **strongest OOS survivor** (`IS +₹16,773`, `OOS +₹6,245`, LOO `+₹3,093`), though `0.5%` is aggressive (`13/15` trades blocked).
- **What to Change:** Add a **SHADOW** tag first (e.g., `SPRD_TIGHT_SHADOW` at `1.0%` and `1.5%` relative spread) to measure fill-rate vs. PnL trade-off before tightening live `max_rel_spread` from `5.0%` down to `1.5%–2.0%`.
- **How / Files to Update:** `trading_params.py`, `strategy/strategy_engine.py` (`STR-23`), `shadow/shadow_lab.py`.

### 3.2 Re-Evaluate `RSK-09` (`COOLDOWN`) & `STR-15` (`LOW_PRE_ENTRY_DRIFT`)
- **Why:**
  - `RSK-09` (`COOLDOWN`) is currently `0` bars (`REDUNDANT`) in `v4.4`, yet when active earlier it blocked `31` scored ghosts across `7` days and **saved `+₹5,912`** (`12W/19L`, LOO `+₹4,002`, `FLIP=False`).
  - `STR-15` (`LOW_PRE_ENTRY_DRIFT`, currently `SHADOW`) had `14` sole-shadow trades saving **`+₹4,527`** OOS, and `u_drift_5m_atr < 0.50` held IS (`+₹15,935`) and OOS (`+₹3,355`, LOO `+₹547`).
- **What to Change:**
  1. Test restoring `post_loss_cooldown_bars = 1` (keeping `post_win_cooldown_bars = 0`) in the next checkpoint.
  2. Keep `STR-15` in `SHADOW` for 5 more sessions after Phase 2 fixes land (so drift/warm-up telemetry is uncontaminated), then decide on `LIVE` promotion at `0.35–0.50 ATR`.
- **How / Files to Update:** `trading_params.py` (profile `post_loss_cooldown_bars`, `FILTER_ACTION["LOW_PRE_ENTRY_DRIFT"]`), `tests/test_execution_and_risk.py`.

### 3.3 Monitor (Do Not Blindly Remove) Single-Day Conflicting Caps (`RSK-07`, `STR-12`)
- **Why:** `RSK-07` (`MAX_DAILY_TRADES`, `+₹8,624`, `9W/5L`, LOO `+₹5,842`) and `STR-12` (`COUNTER_NIFTY_WEAK_RS`, `+₹2,858` on `5` ghosts vs `+₹4,696` saved on `5` OOS shadow trades) both had `days=1` ghost samples. Current `v4.4` caps (`50/50/60` trades/day) are already high (`0` fires on Dec 21–22), and `STR-12` is already in `SHADOW`.
- **What to Change:** Keep `RSK-07` at current `v4.4` caps and keep `STR-12` in `SHADOW` until at least `5` distinct trading days of `v4.4` shadow/ghost data accumulate.

---

## Phase 4 — P3: Observability, Dead-Code Hygiene & Protobuf Update

### 4.1 Instrument Silent Drops & Track `BAR_CLOSE_LATE` Root Cause (`DMN-01`, `DMN-04`, `DMN-05`)
- **Why:** `DMN-01` (stale/snapshot drops at `daemon.py:2038`), `DMN-04` (wrong-tf / negative `close_age` early returns at `daemon.py:1939-1945`), and `MD-01..03` (future-skew, OOO, non-trade drops) have no aggregated counters in `daemon_alerts.jsonl` or dashboard telemetry, leaving `11` ingress rows `UNVERIFIED` in live logs. Meanwhile, `46/186` (`24.7%`) of `BAR_CLOSE_LATE` (`DMN-05`) blocks coincided with WS disconnects/bootstrap churn.
- **What to Change:** Add lightweight periodic counters (emitted every 5 min or on session summary) for `dropped_stale`, `dropped_snapshot`, `dropped_future_skew`, `dropped_ooo`, `deduped_quotes`, and `bar_close_late_post_reconnect` (tagging whether a WS reconnect occurred in the prior 60s).
- **How / Files to Update:** `feed/v3_feed.py`, `feed/market_data.py`, `daemon.py`, `dashboard/paper_dashboard.py` (optional health counter exposure).

### 4.2 Remove or Consolidate Proven Redundant / Unused Code (`STR-01`, `STR-17`, `EXE-04`, `Quote.mid`, `get_brokerage`)
- **Why:**
  - `STR-01` (`WRONG_TF` in `strategy_engine.py:193-199`) is 100% subsumed by `DMN-04` (`0` fires in 10 days).
  - `STR-17` & `STR-18` (`ARMED_INTRABAR_ENABLED = False`) add dead code complexity to `strategy_engine.py` and `daemon.py` (`0` fires in `v4.4`).
  - `Quote.mid` (`core/models.py`) has `0` callers outside `models.py`; `get_brokerage()` (`feed/upstox_broker_api.py`) has `0` production callers.
  - `EXE-04` (`check_pre_trade_margin_and_greeks`) is bypassed `194/194` in `PAPER` mode (`PAPER_ONLY_LOCK=True`) — keep only if live-mode readiness is explicitly desired, otherwise clearly isolate under a live-only adapter.
- **What to Change:** Archive or remove dead intrabar paths (`STR-17`/`STR-18`) if closed-bar `v4.4` is permanent, remove unused `Quote.mid` and `get_brokerage()` (or wire `get_brokerage()` into charge calibration tests), and keep `STR-01` only as a defensive unit-test assertion.
- **How / Files to Update:** `core/models.py`, `feed/upstox_broker_api.py`, `strategy/strategy_engine.py`, `daemon.py`, `tests/`.

### 4.3 Regenerate Upstox V3 Protobuf Schema (`feed/MarketDataFeed_pb2.py`)
- **Why:** Local `feed/MarketDataFeed_pb2.py` is missing Upstox's Dec 2026 CAS & expiry-settlement fields (`ltpc.iep`, `ltpc.ctsVwap`, `marketFF.iep/rp/ieq/iiqTotal/iiqM/casEligible`, `marketInfo.casMarketStatus/preOpenSessionStatus/expiringIndexStatus`).
- **What to Change:** Download the official latest `MarketDataFeedV3.proto` from Upstox docs (`https://upstox.com/developer/api-documentation/v3/get-market-data-feed/`), regenerate `feed/MarketDataFeed_pb2.py`, and verify backward compatibility with existing `_decode_frame()` tests.
- **How / Files to Update:** `feed/MarketDataFeed_pb2.py`, `tests/test_feed_and_broker.py`.

---

## Phase 5 — P4: Documentation Parity & Ops Pre-Flight

### 5.1 Sync `NODE_MAP.md` to Live `v4.4` System (`DOC-01`)
- **Why:** `NODE_MAP.md` currently claims `Strategy: v4.3`, `38` active Python modules (`29` production + `9` tests — actual repo has `39`: `29` production + `10` tests), armed-intrabar active, and older risk caps; no separate `ARCHITECTURE.md` exists.
- **What to Change:** Update `NODE_MAP.md` header, module count (`29` prod + `10` tests), strategy version (`v4.4` -> new checkpoint after Phases 1–4), active filter table (`LIVE` vs `SHADOW` vs `OFF`), and WS `marketInfo` / candle-cache data flows.
- **How / Files to Update:** `NODE_MAP.md`.

### 5.2 Resolve GitHub Remote Push Authentication Blocker
- **Why:** Local `main` (`b62fefe`) is **15 commits ahead of `origin/main`**. Pushing to `https://github.com/alkavasa1-bit/MCX-Stock-Options-Trading.git` fails with **HTTP `403`** because macOS Keychain is authenticated as `rajvasa1989-svg`.
- **What to Change:** Re-authenticate the macOS Git credential helper (or configure an SSH deploy key / per-repo credential for `alkavasa1-bit`), push `main` cleanly without force-pushing, and keep `audit_tmp/` gitignored/unstaged.

---

## Explicitly Do NOT Change (Protected / Refuted Findings)

| Item / Finding ID | Reason Not To Touch |
|---|---|
| **`is_eia_flatten_time` (`LOG-01`)** | **Refuted as live bug:** `0` occurrences in current `daemon.py`; 100% (`3,760/3,760`) of `AttributeError` alerts occurred on `2026-12-11` and were already fixed before `b62fefe`. |
| **Top 10 LOO-Proven Money-Savers** (`RSK-06`, `STR-31`, `RSK-10`, `STR-14`, `RSK-03`, `STR-27`, `STR-28` base gate, `RSK-11`, `RSK-12`) | **Keep active:** Together prevented `-₹121,798` in causal ghost losses across `3–9` trading days; **0/9 flipped sign** under leave-one-out testing. |
| **`EXIT-OFI` (`EXIT_OFI_PROFIT_LOCK`, `EXIT_OFI_SHIELD`)** | **Do not disable:** Fix the underlying `MicrostructureTracker` bugs (Phase 2.4), do not remove the exit — live `EXIT_OFI_*` exits earned **`+₹9,592` (`9W/1L`)** vs `-₹45,035` on all other exits. |
| **`RSK-05` (`DAY_PROFIT_LOCK`), `RSK-08` (`SYMBOL_DAILY_CAP`), `OVEREXTENDED`** | **Refuted as proven harm:** All three flipped sign under leave-one-out testing (`FLIP=True`); do not loosen based on single-outlier ghost totals. |
| **`opt_top3_flow_ratio < 0.65` OOS sweep** | **Refuted on OOS LOO:** Flipped from `+₹442` to `-₹1,169` when removing 1 trade; do not promote to a live gate. |
| **`PAPER_ONLY_LOCK` (`EXE-05`)** | **Keep locked:** Verified `387/387` paper orders and raises `RuntimeError` on `LIVE`. |

---

## Verification & Rollout Checklist (Per Phase)

1. Run full isolated test suite before and after each phase:
   `TITANIUM_DATA_DIR=/tmp/mcx_audit_harness .venv/bin/pytest -q`
2. Re-run the 4 L3/L5 audit harnesses (`harness_ofi.py`, `harness_feed_md_dmn.py`, `harness_strategy.py`, `harness_risk_exec_ovr.py`, `harness_l5_straight_faults.py`) with `TITANIUM_DATA_DIR=/tmp/mcx_audit_harness` and confirm all previously `BROKEN` rows (`FEED-01`, `FEED-04`, `FEED-05`, `STR-18`/`STR-28`/`EXIT-OFI`) pass.
3. Never mutate `/Users/raj/titanium_data/mcx/reports` during testing.
4. Commit each phase separately with a clear checkpoint tag and update `NODE_MAP.md` in the same commit whenever signatures, schemas, or constants change.
