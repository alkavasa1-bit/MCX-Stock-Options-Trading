# MCX & Stock Options Trading — Architecture, Governance & Node Map
Updated: 2026-12-27 IST | Active Python modules: 36 (29 production + 6 test suites + 1 test helper) | Strategy: `v4.7` (4 shadow variants) | Frontend assets: 4 (`mcx_dashboard.html`, `mcx_helpers.js`, `mcx_dashboard.css`, `mcx_dashboard.js`)

> **Single Authoritative Architecture & Dependency Reference:** Read this file first before editing any module, constant, schema, route, or ops script. `AGENTS.md` is a lightweight entrypoint that points here — keep all governance rules, data flows, and cross-file blast-radius contracts unified in this file (do not create a duplicate `ARCHITECTURE.md`).

---

## 1. Non-Negotiable Governance & Operational Rules
1. **Strict Folder Isolation:** Never read, modify, or reference sibling folders on Desktop (`Intraday_v2`, `Crypto`, `Intraday Automated Trading`, `Logictics Sample`). All code edits, configs, and audits stay strictly inside `/Users/raj/Desktop/MCX & Stock Options Trading` (sole runtime exception: `ops/com.titanium.mcx.paper.plist` sets `TITANIUM_ENV_FILE` to `/Users/raj/Desktop/Intraday Automated Trading/.env` for read-only Upstox access-token sharing — do not remove or rewrite that env var unless migrating token storage).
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
  2. **Feed & Market State (`feed/v3_feed.py`, `feed/candle_fetcher.py`, `feed/instrument_resolver.py`, `feed/upstox_broker_api.py` → `feed/market_data.py`)**: WS ticks (parsing `marketInfo.segmentStatus`, decoding proto3 `delta=0.0` as `None`, priority-key sorting under `MAX_WS_SUBSCRIPTIONS`, snapshot-transition + 8s heartbeat-safe `Quote.same_market_state()` dedup, stale `ltt_ms` clamping of `atp`/`cp`, and single-shot HTTP 403 REST circuit breaker) + read-only Upstox v2/v3 APIs (`get_brokerage`, `get_market_timings`, `get_market_status`, `get_option_greek` with `retry_live_zero_fallback` + immediate 403 circuit-break; zero live order/margin/funds endpoints) + paced REST candle seeding (`fetch_v3_candles` with token-bucket rate limiter, `/intraday/` skip for `days`, per-day cross-retry cache & exponential backoff) + BOD contract/ban/holiday resolution (`resolve_aligned_expiry()` aligning MCX option month with active future cycle) feed `MarketDataStore` (`seed_snapshot()` for initial/reconnect quotes, stale-LTT expired-bucket guard, `deque(maxlen=1000)` bar retention for MCX TOD seasonality, ATP-aligned VWAP/`prev_vwap`, EMA/ATR/ADX/ER/`prev_er_13`, true TOD median `vol_ratio` when `>= 2` samples with local 6-bar fallback, `donchian_levels(..., skip_latest)`, live-ts `_px_win_15m`, bar-series `session_high_low` fallback, and wall-clock-pruned 1s-bucketed OFI/tape/OI microstructure with `ofi_ready`). `daemon.py` flushes elapsed bars on the wall clock even during brief disconnects, pre-subscribes `width=3` option bands, guards open positions against transient deeper-book air pockets, flattens both NSE and MCX primary + shadow positions at EOD with `force_mark=True`, and exposes `ingress_telemetry`.
  3. **Signal & Risk (`strategy/strategy_engine.py` → `execution/risk_manager.py`)**: Pure closed-bar `v4.7` setups across the Clean 10 universe (`ORB_5M` + `NR_SQUEEZE_BO` for NSE stocks with per-symbol `SYMBOL_ALLOWED_SETUPS` specialization keeping raw opening/PDHL breakouts off `ICICIBANK`/`HDFCBANK`/`BHARTIARTL`, `US_RANGE_BO` for `CRUDEOIL`, `SWEEP_VWAP_TRAP` for `NATGASMINI`, plus `EMA_PULLBACK` on all 3 lanes; `close_pos >= 0.55` enforced; `[ATM, ITM-1, OTM-1]` strike selection with live Upstox v3 Option Greek delta resolution and `DELTA_UNAVAILABLE` rejection — zero fabricated delta fallback — plus bidirectional `top5_ask_qty` + `top5_bid_qty` `THIN_BOOK` check; `min_dte_trading_days = 1`; `CRUDEOIL` cutoff `2100` IST) + filter governance (`EXHAUSTION_EXTENDED`, `EVAPORATING_BID`, `OPT_BELOW_ATP`, `LOW_PRE_ENTRY_DRIFT` promoted to `LIVE`; remaining early/mixed-sample filters `SHADOW`) emit `Signal` + `DecisionEvent` (`decisions_*.jsonl`) and check `RiskManager` explicit per-symbol fixed lot sizing (`FIXED_LOTS_BY_SYMBOL`), `post_loss_cooldown_bars = 2`, `consec_loss_limit = 3` (`30m` pause), `max_trades_per_symbol_day = 4`, retail friction kill-switches (`0.20 / 0.15 / 0.30`), `freeze_qty` enforcement (`FREEZE_QTY_EXCEEDED`), shared capital pool, and daily loss halts (`ACCOUNT_MAX_DAILY_LOSS_PCT = 0.12`, `CRUDEOIL = 6_000`, `NATGASMINI = 4_500`, `NSE_STOCK = 10_000`).
  4. **Execution, Positions & Exits (`execution/execution_engine.py`, `execution/position_manager.py`, `execution/exits.py`)**: `ExecutionEngine` computes paper fills (`orders_*.jsonl`) with micro-stub-safe `book_price(..., is_exit=True)` depth walking; `PositionManager` tracks `open_positions.json` (syncing `underlying_sl`/`entry_telemetry` on fill slippage, guarding `mae_r` behind `is_micro_stub_glitch`, preserving confirmed 2-tick `mfe_r` on close, computing real `book_walk` depth slippage, and recording `exit_top5_bid_qty`), evaluates `execution/exits.py` (clean 4-stage monotonic R-ladder: `R0.3 (+0.30R→-0.30R)` → `R1` → `R2` + Gear 1 trail `min(0.35R, ₹1,000)` → 1-tick `R3` target with `active_rung=3`, unified `is_profit_locked` & `resolve_sl_exit_reason`, `is_meaningful_new_peak` stagnation guard, truthful 4-milestone `describe_exit_milestones`, stale-underlying micro-stub guard, dead-trade/IV-crush, EIA/EOD exits), and writes `trades.jsonl`.
  5. **Shadow Lab (`shadow/shadow_evaluator.py`, `shadow/shadow_lab.py`)**: Runs Pillar B blocked-filter ghosts (`open_shadows.json`, `shadow_ghosts.jsonl`, synced `is_exit=True` book walking, micro-stub `mae_r` guard, `FLOOR`-only `u_sl` widen & `entry_vega` IV-crush) and Pillar C exit variants (`pending_exit_variants.json`, `shadow_trades.jsonl`, `V1_CLASSIC_3RUNG` disabling R0.3 and post-R2 Gear-1 trail, `V2_INR_GEAR1_TRAIL` `min(0.35R, ₹1,000)`, `V3_INR_GEAR2_STEP500` ₹500 step-ratchet requiring BOTH `>= ₹5,000` AND `>= 2.0R` with persisted gear state, 30s two-way book freshness, live `on_underlying_tick` parity, and direct `V0_BASELINE` pairing in both `dashboard/paper_dashboard.py` and `dashboard/analytics.py`).
  6. **Dashboard & Governance (`dashboard/analytics.py`, `dashboard/filter_governance.py`, `dashboard/paper_dashboard.py` → `mcx_dashboard.html`, `mcx_helpers.js`, `mcx_dashboard.js`, `mcx_dashboard.css`)**: Read-only SSE/JSON APIs + CSRF/freeze-protected mutation routes (`/api/params/*`, `/api/experiments/graduate`, `/api/checkpoints/rollback`, `/api/lane/pause`, `/api/position/flatten`, `/api/positions/flatten_all`, `/api/quant-brief/dismiss`, `/api/restart`).

---

## 3. Cross-File Contracts & Edit Blast-Radius Matrix
Whenever you edit a file on the left, **always check and update all correlated files on the right**:

| If You Edit... | Check & Keep in Sync... |
| :--- | :--- |
| `trading_params.py` | `core/config.py` (validators & `AssetProfile`), `dashboard/paper_dashboard.py` (`_EDITABLE_SCALARS`, `_EDITABLE_PROFILE_KEYS`, params renderer), `dashboard/analytics.py` (`FILTER_DISPLAY` parity), `dashboard/filter_governance.py`, `shadow/shadow_evaluator.py` (`SHADOW_VARIANTS`), `tests/test_01_config_hygiene_and_architecture.py`, `tests/test_03_strategy_and_filters.py`, `tests/test_04_risk_execution_and_exits.py`, `tests/test_05_shadow_and_governance.py` |
| `core/config.py` (`AssetProfile`, validators, `DATA_DIR` / `REPORTS_DIR` / `LOCK_FILE`) | All 17 prod importers: `core/clock.py`, `core/pricing.py`, `daemon.py`, `dashboard/analytics.py`, `dashboard/filter_governance.py`, `dashboard/paper_dashboard.py`, `execution/execution_engine.py`, `execution/exits.py`, `execution/position_manager.py`, `execution/risk_manager.py`, `feed/candle_fetcher.py`, `feed/instrument_resolver.py`, `feed/market_data.py`, `feed/v3_feed.py`, `shadow/shadow_evaluator.py`, `shadow/shadow_lab.py`, `strategy/strategy_engine.py`, `tests/test_01_config_hygiene_and_architecture.py` |
| `core/models.py` (`Quote`, `Bar`, `Contract`, `Position`, `ClosedTrade`) | All 14 prod importers: `core/pricing.py`, `daemon.py`, `dashboard/paper_dashboard.py`, `execution/execution_engine.py`, `execution/exits.py`, `execution/position_manager.py`, `execution/risk_manager.py`, `feed/candle_fetcher.py`, `feed/instrument_resolver.py`, `feed/market_data.py`, `feed/v3_feed.py`, `shadow/shadow_evaluator.py`, `shadow/shadow_lab.py`, `strategy/strategy_engine.py`, `tests/_helpers.py` |
| `core/clock.py` (DST/EIA/session windows) | All 14 prod importers: `daemon.py`, `dashboard/analytics.py`, `dashboard/filter_governance.py`, `dashboard/paper_dashboard.py`, `execution/execution_engine.py`, `execution/position_manager.py`, `execution/risk_manager.py`, `feed/candle_fetcher.py`, `feed/instrument_resolver.py`, `feed/market_data.py`, `feed/v3_feed.py`, `shadow/shadow_evaluator.py`, `shadow/shadow_lab.py`, `strategy/strategy_engine.py` |
| `core/io_utils.py` (atomic JSON/JSONL I/O, HTTPS helpers, alerts) | All 13 prod importers: `daemon.py`, `dashboard/analytics.py`, `dashboard/filter_governance.py`, `dashboard/paper_dashboard.py`, `execution/execution_engine.py`, `execution/position_manager.py`, `feed/candle_fetcher.py`, `feed/instrument_resolver.py`, `feed/upstox_broker_api.py`, `feed/v3_feed.py`, `shadow/shadow_evaluator.py`, `shadow/shadow_lab.py`, `strategy/strategy_engine.py` |
| `core/pricing.py` (charges, `round_to_tick`, `book_price`, `shadow_entry_price`, `effective_quote_max_age`, `upstox_order_quantity`) | All 9 prod importers: `daemon.py`, `dashboard/paper_dashboard.py`, `execution/execution_engine.py`, `execution/exits.py`, `execution/position_manager.py`, `execution/risk_manager.py`, `shadow/shadow_evaluator.py`, `shadow/shadow_lab.py`, `strategy/strategy_engine.py`, `tests/test_04_risk_execution_and_exits.py` |
| `feed/v3_feed.py` (WS feed, token reader, dedup, protobuf load) | `daemon.py`, `feed/candle_fetcher.py`, `feed/upstox_broker_api.py`, `feed/MarketDataFeed_pb2.py` (dynamic load), `tests/test_02_feed_and_market_data.py` |
| `feed/market_data.py` (`MarketDataStore`, indicators, OFI/tape) | `daemon.py`, `strategy/strategy_engine.py`, `shadow/shadow_lab.py`, `tests/test_02_feed_and_market_data.py`, `tests/test_03_strategy_and_filters.py` |
| `feed/instrument_resolver.py` (BOD contracts, expiry alignment, ban/holiday) | `daemon.py`, `strategy/strategy_engine.py`, `tests/test_02_feed_and_market_data.py` |
| `execution/risk_manager.py` (sizing, cooldowns, daily halts, `freeze_qty`) | `daemon.py`, `dashboard/paper_dashboard.py`, `strategy/strategy_engine.py`, `tests/test_04_risk_execution_and_exits.py` |
| `execution/exits.py` (4-stage R-ladder, stops, stall guards) | `daemon.py`, `execution/position_manager.py`, `shadow/shadow_evaluator.py`, `shadow/shadow_lab.py`, `dashboard/paper_dashboard.py` (`describe_exit_milestones`), `dashboard/analytics.py` (exit-reason attribution), `tests/test_04_risk_execution_and_exits.py`, `tests/test_05_shadow_and_governance.py` |
| `dashboard/analytics.py` (`FILTER_DISPLAY`, trade/shadow stats, Quant Brief) | `daemon.py`, `dashboard/filter_governance.py`, `dashboard/paper_dashboard.py`, `tests/test_01_config_hygiene_and_architecture.py`, `tests/test_06_daemon_dashboard_and_e2e.py` |
| `daemon.py` (`_build_dashboard_state_unlocked` payload / SSE events) | `dashboard/paper_dashboard.py`, `dashboard/static/mcx_dashboard.js`, `tests/test_06_daemon_dashboard_and_e2e.py` |
| `dashboard/paper_dashboard.py` (routes, JSON payloads, CSRF/freeze) | `dashboard/static/mcx_dashboard.js`, `dashboard/templates/mcx_dashboard.html`, `dashboard/analytics.py`, `dashboard/filter_governance.py`, `tests/test_01_config_hygiene_and_architecture.py`, `tests/test_06_daemon_dashboard_and_e2e.py` |
| `dashboard/static/mcx_helpers.js` (`window.MCXHelpers`) | `dashboard/templates/mcx_dashboard.html` (`<script>` load order), `dashboard/static/mcx_dashboard.js` (line 6 destructuring) |
| `ops/com.titanium.mcx.paper.plist` / `ops/start_detached.sh` / `ops/install_launchagent.sh` | `core/config.py` (env vars, `TITANIUM_ENV_FILE` read-only token sharing, lock path), `dashboard/paper_dashboard.py` (`/api/logs`, `/api/restart`), `tests/test_01_config_hygiene_and_architecture.py` |

---

## 4. Module Inventory & Local Dependencies

### Production Python Modules (29)
- **`trading_params.py`** — deps: none (SSOT control plane)
- **`core/__init__.py`** — deps: none
- **`core/clock.py`** — deps: `core`
- **`core/config.py`** — deps: `trading_params`
- **`core/io_utils.py`** — deps: none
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
- **`execution/risk_manager.py`** — deps: `core`, `core.pricing`
- **`feed/__init__.py`** — deps: none
- **`feed/MarketDataFeed_pb2.py`** — deps: none (loaded dynamically by `feed/v3_feed.py`)
- **`feed/candle_fetcher.py`** — deps: `core`, `core.io_utils`, `feed.v3_feed` (called by `daemon.py`)
- **`feed/instrument_resolver.py`** — deps: `core`, `core.clock`, `core.io_utils`
- **`feed/market_data.py`** — deps: `core`
- **`feed/upstox_broker_api.py`** — deps: `core.io_utils`, `feed.v3_feed`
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

### Test Modules (6 Suites + 1 Shared Helper — 43 `unittest` Cases, Clean `v4.7` 0→100 & 100→0 Suite)
- `tests/_helpers.py` — shared test fixtures and synthetic market/quote/contract builders
- `tests/test_01_config_hygiene_and_architecture.py` — `v4.7` SSOT, `FILTER_ACTION`↔`FILTER_DISPLAY` parity, validators, 1-way package DAG, AST hygiene, JS↔Flask/DOM parity, LaunchAgent plist, `NODE_MAP.md` inventory & AST dependency parity
- `tests/test_02_feed_and_market_data.py` — `UpstoxV3FeedClient` dedup heartbeat + snapshot-to-live transition, `marketInfo`, rolled-back `ltt_ms` clamping, priority cap, `MarketDataStore` snapshot/OFI/flush/OOO, TOD median `vol_ratio` with local fallback, stale-LTT expired-bucket guard, closed ATP `prev_vwap` parity, broker API 403/423/retry, candle fetcher, resolver
- `tests/test_03_strategy_and_filters.py` — pruned intrabar path, closed-bar breakout + `SPRD_TIGHT_SHADOW`, 60s live-book LTT print gate, per-profile `EVAPORATING_BID`, fresh-strike + `0.85R` chase-gated `EXHAUSTION_EXTENDED`, MCX trend-day VWAP bypass, decimal `IV_SPIKE_PRE5M` scaling, side-aware `OI_SHORT_COVERING`, `entry_order_qty_pct_of_top5_bid`, entry window
- `tests/test_04_risk_execution_and_exits.py` — `RiskManager` cooldowns & sizing, depth-walk micro-stub guard & statutory charges, clean 4-stage R0.3/R1/R2-trail/1-tick-R3 ladder (`active_rung=3`, zero R0.5/R1.5/R2.5/R2.75 fabrication), exact `compute_be_buf_pts` without `extra_lot_ticks` inflation, confirmed `mfe_r` preservation on close, `mae_r` micro-stub guard, fill-slippage telemetry sync, meaningful-peak stagnation & EIA immunity, dead-trade/IV-crush guards
- `tests/test_05_shadow_and_governance.py` — `ShadowStrategyLab` ghost FLOOR & IV-crush, `ShadowEvaluator` stale-underlying micro-stub, `V1_CLASSIC_3RUNG` R0.3 & Gear-1 trail isolation, `V2_INR_GEAR1_TRAIL` & `V3_INR_GEAR2_STEP500` (AND gate) runner trails & live `on_underlying_tick` parity, `filter_governance` experiment lock & graduation
- `tests/test_06_daemon_dashboard_and_e2e.py` — `ExpansionDaemon` state & 5m clock `now=now`, `/health` `ingress_telemetry`, Flask read/mutation routes, CSRF/Origin enforcement, params preview, advisor shadow race, `v4.7` Quant Brief
