# MCX & Stock Options Trading — Architecture, Governance & Node Map
Updated: 2026-12-23 IST | Active Python modules: 35 (29 production + 6 tests) | Strategy: `v4.4` (4 shadow variants) | Frontend assets: 4 (`mcx_dashboard.html`, `mcx_helpers.js`, `mcx_dashboard.js`, `mcx_dashboard.css`)

> **Single Authoritative Architecture & Dependency Reference:** Read this file first before editing any module, constant, schema, route, or ops script. `AGENTS.md` is a lightweight entrypoint that points here — keep all governance rules, data flows, and cross-file blast-radius contracts unified in this file (do not create a duplicate `ARCHITECTURE.md`).

---

## 1. Non-Negotiable Governance & Operational Rules
1. **Strict Folder Isolation:** Never read, modify, or reference sibling folders on Desktop (`Intraday_v2`, `Crypto`, `Intraday Automated Trading`, `Logictics Sample`). All code edits, configs, and audits stay strictly inside `/Users/raj/Desktop/MCX & Stock Options Trading`.
2. **Parameter Freeze & Safe Editing (`trading_params.py`):**
   - Never silently edit `trading_params.py` during an active observation freeze (`CODE_FREEZE_UNTIL`) without taking a checkpoint first (via `/api/params/apply` or `checkpoints/params_history/`).
   - Preserve the active instrument universe (`CRUDEOIL`, `NATGASMINI`, and `STOCK_UNIVERSE`) and strict backend-vs-dashboard separation (zero P&L/risk math in JS).
3. **Primary Runtime Truth (`TITANIUM_DATA_DIR`):**
   - Runtime data is externalized via `TITANIUM_DATA_DIR` (configured in `.env` / LaunchAgent, default `~/titanium_data/mcx` with `cache/`, `reports/`, `checkpoints/params_history/`, and `.daemon.lock`).
   - Trade decisions, daily summaries, and alerts live in `REPORTS_DIR` (`trades.jsonl`, `daily_summary_*.json`, `decisions_*.jsonl`, `orders_*.jsonl`, `daemon_alerts.jsonl`, `shadow_trades.jsonl`, `shadow_ghosts.jsonl`). Always reconcile `shadow/` (`shadow_evaluator.py`, `shadow_lab.py`) against main decisions before promoting parameter changes.
   - Never open or search `data/`, `cache/`, `logs/`, `reports/`, `.jsonl`, `.json`, or `.csv` unless explicitly requested by exact filename.
4. **Single LaunchAgent Authority & Surgical Edits (`ops/`):**
   - Keep exactly one canonical LaunchAgent (`ops/com.titanium.mcx.paper.plist`, label `com.titanium.mcx.paper`) active — never run duplicate daemons against the same `.daemon.lock`.
   - Do not rewrite `daemon.py` mid-session or mid-calibration; apply only surgical, test-backed edits.
5. **Mandatory Verification Gate (run before finishing ANY edit):**
   ```bash
   TITANIUM_DATA_DIR=/tmp/mcx_verify .venv/bin/python -m unittest discover -s tests -q && rm -rf /tmp/mcx_verify
   .venv/bin/python -m py_compile daemon.py trading_params.py core/*.py dashboard/*.py execution/*.py feed/*.py shadow/*.py strategy/*.py
   node --check dashboard/static/mcx_helpers.js dashboard/static/mcx_dashboard.js
   bash -n ops/install_launchagent.sh ops/start_detached.sh && plutil -lint ops/com.titanium.mcx.paper.plist
   ```

---

## 2. Authoritative Runtime & End-to-End Data Flow
- **Entrypoint:** `ops/com.titanium.mcx.paper.plist` (or `ops/start_detached.sh`) → `daemon.py` (`ExpansionDaemon`) → embedded Flask server `dashboard/paper_dashboard.py` on `127.0.0.1:8501`.
- **Dynamic Protobuf Load:** `feed/v3_feed.py:_load_pb2_readonly()` → `feed/MarketDataFeed_pb2.py`.
- **Pipeline Correlation:**
  1. **Config, Clock & Pricing (`trading_params.py` → `core/config.py`, `core/clock.py`, `core/models.py`, `core/io_utils.py`, `core/pricing.py`)**: `core/config.py` dynamically proxies every constant from `trading_params.py` via `__getattr__` and resolves `DATA_DIR` / `CACHE_DIR` / `REPORTS_DIR` / `CHECKPOINTS_DIR` / `LOCK_FILE`; `core/pricing.py` holds pure tick rounding, 2026 statutory charge math, depth pricing, and shadow entry price helpers.
  2. **Feed & Market State (`feed/v3_feed.py`, `feed/candle_fetcher.py`, `feed/instrument_resolver.py`, `feed/upstox_broker_api.py` → `feed/market_data.py`)**: WS ticks (parsing `marketInfo.segmentStatus`, priority-key sorting under `MAX_WS_SUBSCRIPTIONS`, snapshot-transition + 8s heartbeat-safe `Quote.same_market_state()` dedup, stale `ltt_ms` clamping of `atp`/`cp`, and single-shot HTTP 403 REST circuit breaker) + paced REST candle seeding (`fetch_v3_candles` with token-bucket rate limiter, `/intraday/` skip for `days`, per-day cross-retry cache & exponential backoff) + BOD contract/ban/holiday resolution feed `MarketDataStore` (`seed_snapshot()` for initial/reconnect quotes, stale-LTT expired-bucket guard, bars, ATP-aligned VWAP/`prev_vwap`, EMA/ATR/ADX/ER/`prev_er_13`, true TOD median `vol_ratio` when `>= 2` samples with local 6-bar fallback, `donchian_levels(..., skip_latest)`, mid-price `_px_win_15m`, bar-series `session_high_low` fallback, and wall-clock-pruned 1s-bucketed OFI/tape/OI microstructure with `ofi_ready`). `daemon.py` flushes elapsed bars on the wall clock even during brief disconnects (gating signal evaluation on live feed) and exposes `ingress_telemetry` (stale/future/OOO drops, seeded snapshots, deduped quotes, `bar_close_late_count` & `bar_close_late_post_reconnect`).
  3. **Signal & Risk (`strategy/strategy_engine.py` → `execution/risk_manager.py`)**: Pure closed-bar `v4.4` setups across the Clean 10 universe (2 MCX + 8 NSE stocks; dead intrabar arming path pruned, candle-direction + 0.55 close-strength wick-rejection & `adx_min` on `PDHL_*`/`DONCHIAN_*`, 2-bar `FAILED_BO_REV` sweep, sustained dead-chop guard, mid-vs-mid 1m/3m/5m drift, quality-scored ATM/ITM-1 contract selection with `NSE_STOCK` `min_dte_trading_days = 5` and `max_opt_risk_pct = 0.22`, `max_opt_ltt_age_sec = 60.0` live-book print-freshness gate with 20s no-book floor, `ofi_ready` guard in `STR-28`, LIVE `EXHAUSTION_EXTENDED` with `0.85R` opt-drift cap and Bar-1 fresh-strike safety, LIVE `OI_SHORT_COVERING` on `NSE_STOCK` / `OFF` on MCX, symmetric `IV_SPIKE_PRE5M` with `>= 0.50` vpt floor, additive `<= 42%` spread+fee `FRICTION_TOTAL_HIGH` cap, `SPRD_TIGHT_SHADOW` 1.0%/1.5% + `LOW_PRE_ENTRY_DRIFT` + `COUNTER_NIFTY_WEAK_RS` in `SHADOW`, zombie `ltt_ms` filter, buyer-flow ATP bypass, multi-lot book-VWAP impact checks, `FLOOR`-only `u_sl` widen without `CAP` chop) + filter governance (`FILTER_ACTION`, `FILTER_ACTION_BY_PROFILE`) emit `Signal` + `DecisionEvent` (`decisions_*.jsonl`) and check `RiskManager` explicit per-symbol fixed lot sizing (`FIXED_LOTS_BY_SYMBOL`, no per-trade risk blocker or intraday stepdown, `post_loss_cooldown_bars = 1` MCX / `2` NSE, `post_win_cooldown_bars = 0`, `>= 0.20R` win-streak reset clearing `_lane_pause_until`), `freeze_qty`, capital pool, and daily loss/profit halts (`NSE_STOCK` `max_daily_loss_rs = 12_000`).
  4. **Execution, Positions & Exits (`execution/execution_engine.py`, `execution/position_manager.py`, `execution/exits.py`)**: `ExecutionEngine` computes paper fills (`orders_*.jsonl`) with daemon depth-downsize fee-drag re-checks; `PositionManager` tracks `open_positions.json` (with confirmation-safe tick-trail dedup & 25k stride-2 compaction keeping `tick_trail_complete=True`), evaluates `execution/exits.py` (retail all-lots-together R-rung ladder: `R0.5` cost-BE shield with 3-tick `compute_be_buf_pts` cushion → `R1` → `R1.5` → `R2` + continuous `post_rung2_trail_r` trail → 1-tick full-size `round_down_to_tick` `R3` target without skipping floor ratcheting, unified `is_profit_locked` across SL/underlying/EIA/dead-trade/dashboard, `is_meaningful_new_peak` stagnation guard, slippage-deducted & truthful `describe_exit_milestones`, stale-underlying micro-stub guard, `STAGE1_OFI_SHIELD`/`STAGE1_OFI_TRAIL`/`STAGE2_OFI_LOCK`, thin-book stop latch guard, slow-bleed dead-trade & vega-scaled `IV_CRUSH_STALL` aligned to `DEAD_TRADE_MAX_PEAK_R`, EIA/EOD exits), and writes `trades.jsonl`.
  5. **Shadow Lab (`shadow/shadow_evaluator.py`, `shadow/shadow_lab.py`)**: Runs Pillar B blocked-filter ghosts (`open_shadows.json`, `shadow_ghosts.jsonl`, synced `FLOOR`-only `u_sl` widen & `entry_vega` IV-crush wiring) and Pillar C exit variants (`pending_exit_variants.json`, `shadow_trades.jsonl`, `round_down_to_tick` `R3` parity, including `V2_INR_GEAR1_TRAIL` `min(0.35R, ₹1,000)` and `V3_INR_GEAR2_STEP500` ₹500 step-ratchet ≥ ₹5,000/2.0R with `0.15R` anti-flicker floor, live `on_underlying_tick` `EXIT_UNDERLYING_SL` parity & apples-to-apples `V1_CLASSIC_3RUNG` pairing in both `dashboard/paper_dashboard.py` and `dashboard/analytics.py`) using full `execution/exits.py` & `PositionManager` parity.
  6. **Dashboard & Governance (`dashboard/analytics.py`, `dashboard/filter_governance.py`, `dashboard/paper_dashboard.py` → `mcx_dashboard.html`, `mcx_helpers.js`, `mcx_dashboard.js`, `mcx_dashboard.css`)**: Read-only SSE/JSON APIs + CSRF/freeze-protected mutation routes (`/api/params/*`, `/api/experiments/graduate`, `/api/checkpoints/rollback`, `/api/lane/pause`, `/api/position/flatten`, `/api/restart`).

---

## 3. Cross-File Contracts & Edit Blast-Radius Matrix
Whenever you edit a file on the left, **always check and update all correlated files on the right**:

| If You Edit... | Check & Keep in Sync... |
| :--- | :--- |
| `trading_params.py` | `core/config.py` (validators & `AssetProfile`), `dashboard/paper_dashboard.py` (`_EDITABLE_SCALARS`, `_EDITABLE_PROFILE_KEYS`, params renderer), `dashboard/filter_governance.py`, `tests/test_01_config_hygiene_and_architecture.py`, `tests/test_03_strategy_and_filters.py` |
| `core/models.py` (`Quote`, `Bar`, `Contract`, `Position`, `ClosedTrade`) | `daemon.py`, `feed/market_data.py`, `feed/v3_feed.py`, `strategy/strategy_engine.py`, `execution/position_manager.py`, `execution/execution_engine.py`, `shadow/shadow_lab.py`, `dashboard/paper_dashboard.py` |
| `core/clock.py` (DST/EIA/session windows) | `daemon.py`, `feed/instrument_resolver.py`, `strategy/strategy_engine.py`, `execution/position_manager.py`, `shadow/shadow_evaluator.py`, `shadow/shadow_lab.py`, `dashboard/paper_dashboard.py` |
| `execution/exits.py` (stops, rungs, OFI shield, stall guards) | `execution/position_manager.py`, `shadow/shadow_evaluator.py`, `shadow/shadow_lab.py`, `dashboard/paper_dashboard.py` (`describe_exit_milestones`), `dashboard/analytics.py`, `tests/test_04_risk_execution_and_exits.py`, `tests/test_05_shadow_and_governance.py` |
| `core/pricing.py` (charges, `round_to_tick`, `book_price`, `shadow_entry_price`) | `execution/execution_engine.py`, `execution/exits.py`, `execution/risk_manager.py`, `execution/position_manager.py`, `strategy/strategy_engine.py`, `shadow/shadow_evaluator.py`, `shadow/shadow_lab.py`, `daemon.py`, `dashboard/paper_dashboard.py`, `tests/test_04_risk_execution_and_exits.py` |
| `daemon.py` (`_build_dashboard_state_unlocked` payload / SSE events) | `dashboard/paper_dashboard.py`, `dashboard/static/mcx_dashboard.js`, `tests/test_06_daemon_dashboard_and_e2e.py` |
| `dashboard/paper_dashboard.py` (routes, JSON payloads, CSRF/freeze) | `dashboard/static/mcx_dashboard.js`, `dashboard/templates/mcx_dashboard.html`, `dashboard/analytics.py`, `dashboard/filter_governance.py`, `tests/test_01_config_hygiene_and_architecture.py`, `tests/test_06_daemon_dashboard_and_e2e.py` |
| `dashboard/static/mcx_helpers.js` (`window.MCXHelpers`) | `dashboard/templates/mcx_dashboard.html` (`<script>` load order), `dashboard/static/mcx_dashboard.js` (line 6 destructuring) |
| `ops/com.titanium.mcx.paper.plist` / `ops/start_detached.sh` / `ops/install_launchagent.sh` | `core/config.py` (env vars & lock path), `dashboard/paper_dashboard.py` (`/api/logs`, `/api/restart`), `tests/test_01_config_hygiene_and_architecture.py` |

---

## 4. Module Inventory & Local Dependencies

### Production Python Modules (29)
- **`trading_params.py`** — deps: none (SSOT control plane)
- **`core/__init__.py`** — deps: none
- **`core/clock.py`** — deps: `core`
- **`core/config.py`** — deps: `trading_params`
- **`core/io_utils.py`** — deps: `core`
- **`core/models.py`** — deps: none
- **`core/pricing.py`** — deps: `core`
- **`daemon.py`** — deps: `core`, `core.io_utils`, `core.pricing`, `dashboard.analytics`, `dashboard.paper_dashboard`, `execution`, `execution.execution_engine`, `execution.position_manager`, `execution.risk_manager`, `feed.candle_fetcher`, `feed.instrument_resolver`, `feed.market_data`, `feed.upstox_broker_api`, `feed.v3_feed`, `shadow.shadow_evaluator`, `shadow.shadow_lab`, `strategy.strategy_engine`
- **`dashboard/__init__.py`** — deps: none
- **`dashboard/analytics.py`** — deps: `core`, `core.io_utils`
- **`dashboard/filter_governance.py`** — deps: `core`, `core.io_utils`, `dashboard.analytics`
- **`dashboard/paper_dashboard.py`** — deps: `core`, `core.io_utils`, `core.pricing`, `dashboard.analytics`, `dashboard.filter_governance`, `execution`, `execution.position_manager`, `execution.risk_manager`
- **`execution/__init__.py`** — deps: none
- **`execution/execution_engine.py`** — deps: `core`, `core.io_utils`, `core.pricing`
- **`execution/exits.py`** — deps: `core`, `core.pricing`
- **`execution/position_manager.py`** — deps: `core`, `core.io_utils`, `core.pricing`, `execution`
- **`execution/risk_manager.py`** — deps: `core`, `core.pricing`, `execution`
- **`feed/__init__.py`** — deps: none
- **`feed/MarketDataFeed_pb2.py`** — deps: none (loaded dynamically by `feed/v3_feed.py`)
- **`feed/candle_fetcher.py`** — deps: `core`, `core.io_utils`, `feed.v3_feed` (called by `daemon.py`)
- **`feed/instrument_resolver.py`** — deps: `core`, `core.clock`, `core.io_utils`
- **`feed/market_data.py`** — deps: `core`
- **`feed/upstox_broker_api.py`** — deps: `core`, `core.io_utils`, `feed.v3_feed`
- **`feed/v3_feed.py`** — deps: `core`, `core.clock`, `core.io_utils`
- **`shadow/__init__.py`** — deps: none
- **`shadow/shadow_evaluator.py`** — deps: `core`, `core.io_utils`, `core.pricing`, `execution`
- **`shadow/shadow_lab.py`** — deps: `core`, `core.io_utils`, `core.pricing`, `execution`, `feed.market_data`
- **`strategy/__init__.py`** — deps: none
- **`strategy/strategy_engine.py`** — deps: `core`, `core.io_utils`, `core.pricing`, `execution.risk_manager`, `feed.instrument_resolver`, `feed.market_data`

### Frontend & Ops Assets (7)
- **`dashboard/templates/mcx_dashboard.html`** — loads `mcx_dashboard.css`, `mcx_helpers.js`, `mcx_dashboard.js`
- **`dashboard/static/mcx_helpers.js`** — exports `window.MCXHelpers` (`esc`, `fmtInr`, `fmtNum`, `fmtTime`, `pnlCls`)
- **`dashboard/static/mcx_dashboard.js`** — consumes `window.MCXHelpers` + all `/api/*` routes from `dashboard/paper_dashboard.py`
- **`dashboard/static/mcx_dashboard.css`** — dark obsidian styling (zero charts/SVG/canvas, zero pulse animations)
- **`ops/com.titanium.mcx.paper.plist`** — LaunchAgent definition (`com.titanium.mcx.paper`)
- **`ops/install_launchagent.sh`** — validates & bootstraps LaunchAgent
- **`ops/start_detached.sh`** — detached POSIX fallback launcher / LaunchAgent kickstarter

### Repo Docs & Ignore Shield (Gemini-only Setup)
- **`AGENTS.md`** — concise agent entrypoint referencing `NODE_MAP.md` and core desk rules
- **`NODE_MAP.md`** — single authoritative architecture, blast-radius, and inventory reference
- **`.gitignore`** — excludes secrets, venvs, caches, runtime data/logs, lock/audit clutter (`.claudeignore`, `.cursorignore`, `.kilo/`, and `full_trading_bundle.txt` removed)
- **`.rgignore` / `.geminiignore`** — identical AI/ripgrep search shields mirroring runtime ignores plus tracked non-backend noise (`dashboard/static/fonts/`, `*.woff2`, `mcx_dashboard.js`, `mcx_dashboard.css`, `mcx_dashboard.html`, `feed/MarketDataFeed_pb2.py`, `requirements.lock`, `uv.lock`)

### Test Modules (6 — 57 `unittest` Cases, Clean `v4.4` 0→100 & 100→0 Suite)
- `tests/test_01_config_hygiene_and_architecture.py` (9t) — `v4.4` SSOT, `FILTER_ACTION`↔`FILTER_DISPLAY` parity, validators, 1-way package DAG, AST hygiene, JS↔Flask/DOM parity, LaunchAgent plist, `NODE_MAP.md` inventory parity
- `tests/test_02_feed_and_market_data.py` (15t) — `UpstoxV3FeedClient` dedup heartbeat + snapshot-to-live transition, `marketInfo`, rolled-back `ltt_ms` clamping, priority cap, `MarketDataStore` snapshot/OFI/flush/OOO, TOD median `vol_ratio` with local fallback, stale-LTT expired-bucket guard, closed ATP `prev_vwap` parity, broker API 403/423/retry, candle fetcher, resolver
- `tests/test_03_strategy_and_filters.py` (7t) — pruned intrabar path, closed-bar breakout + `SPRD_TIGHT_SHADOW`, 60s live-book LTT print gate, per-profile `EVAPORATING_BID`, fresh-strike + `0.85R` chase-gated `EXHAUSTION_EXTENDED`, MCX trend-day VWAP bypass, entry window
- `tests/test_04_risk_execution_and_exits.py` (14t) — `RiskManager` cooldowns, 0.20R win-streak reset & `_lane_pause_until` clear, `PAPER_ONLY_LOCK`, depth-walk & statutory charges, `ofi_ready` guard, retail R0.5/R1/R1.5/R2-trail/1-tick-R3 ladder, `round_down_to_tick` R3 VWAP floor & 3-tick `compute_be_buf_pts` cushion, R3 skip-bug guard, truthful slippage-deducted milestones, meaningful-peak stagnation & R0.5 EIA immunity, micro-stub & dead-trade/IV-crush guards
- `tests/test_05_shadow_and_governance.py` (5t) — `ShadowStrategyLab` ghost FLOOR & IV-crush, `ShadowEvaluator` stale-underlying micro-stub, INR Gear 1/2 runner trails & live `on_underlying_tick` parity, `filter_governance` experiment lock & graduation
- `tests/test_06_daemon_dashboard_and_e2e.py` (7t) — `ExpansionDaemon` state & 5m clock `now=now`, `/health` `ingress_telemetry`, Flask read/mutation routes, CSRF/Origin enforcement, params preview, advisor shadow race, `v4.4` Quant Brief
