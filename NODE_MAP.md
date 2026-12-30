# MCX & Stock Options Trading — Architecture, Governance & Node Map
Updated: 2026-12-30 IST | Active Python modules: 34 production (`+feed/tick_recorder.py`, `+strategy/micro_engine.py`, `+shadow/phase3_evaluator.py`) | Strategy: `v4.9` (`cp_20261230_v49_fix_adx`, paper data-collection mode; 8 shadow variants + V5.1 frozen micro shadow & Phase 3 gate) | Frontend assets: 3 (`mcx_dashboard.html`, `mcx_dashboard.css`, `mcx_dashboard.js`) + 2 bundled Inter fonts

> **Single Authoritative Architecture & Dependency Reference:** Read this file first before editing any module, constant, schema, route, or ops script. `AGENTS.md` is a lightweight entrypoint that points here — keep all governance rules, data flows, and cross-file blast-radius contracts unified in this file (do not create a duplicate `ARCHITECTURE.md` or `Architecture_Overview.md`).

---

## 1. Non-Negotiable Governance & Operational Rules
1. **Strict Folder Isolation:** Never read, modify, or reference sibling folders on Desktop (`Intraday_v2`, `Crypto`, `Intraday Automated Trading`, `Logictics Sample`, `Sahi`). All code edits, configs, and audits stay strictly inside `/Users/raj/Desktop/MCX & Stock Options Trading` (sole runtime exception: `ops/com.titanium.mcx.paper.plist` sets `TITANIUM_ENV_FILE` to `/Users/raj/Desktop/Intraday Automated Trading/.env` for read-only Upstox access-token sharing — do not remove or rewrite that env var unless migrating token storage).
2. **Safe Parameter Editing (`trading_params.py`):**
   - Take a checkpoint in `checkpoints/params_history/` before editing `trading_params.py`.
   - Preserve the active instrument universe (`CRUDEOIL`, `NATGASMINI`, and `STOCK_UNIVERSE`) and strict backend-vs-dashboard separation (zero P&L/risk math in JS).
3. **Primary Runtime Truth (`TITANIUM_DATA_DIR`):**
   - Runtime data is externalized via `TITANIUM_DATA_DIR` (configured in `.env` / LaunchAgent, default `~/titanium_data/mcx` with `cache/`, `reports/`, `checkpoints/params_history/`, and `.daemon.lock`).
   - Trade decisions, daily summaries, and alerts live in `REPORTS_DIR` (`trades.jsonl`, `daily_summary_*.json`, `decisions_*.jsonl`, `orders_*.jsonl`, `daemon_alerts.jsonl`, `shadow_trades.jsonl`, `shadow_ghosts.jsonl`). Always reconcile `shadow/` (`shadow_evaluator.py`, `shadow_lab.py`) against main decisions before promoting parameter changes.
   - Never open or search `data/`, `cache/`, `logs/`, `reports/`, `.jsonl`, `.json`, or `.csv` unless explicitly requested by exact filename.
4. **Single LaunchAgent Authority & Surgical Edits (`ops/`):**
   - Keep exactly one canonical LaunchAgent (`ops/com.titanium.mcx.paper.plist`, label `com.titanium.mcx.paper`) active — never run duplicate daemons against the same `.daemon.lock`.
   - Do not rewrite `daemon.py` mid-session or mid-calibration; apply only surgical, verified edits.
5. **Mandatory Verification Gate (run before finishing ANY edit):**
   ```bash
   PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m py_compile daemon.py trading_params.py core/*.py dashboard/*.py execution/*.py feed/*.py shadow/*.py strategy/*.py
   osascript -l JavaScript -e 'function run(a){ new Function(a[0]); return "OK"; }' "$(cat dashboard/static/mcx_dashboard.js)"
   bash -n ops/install_launchagent.sh ops/start_detached.sh && plutil -lint ops/com.titanium.mcx.paper.plist
   ```

---

## 2. Authoritative Runtime & End-to-End Data Flow
- **Entrypoint:** `ops/com.titanium.mcx.paper.plist` (or `ops/start_detached.sh`) → `daemon.py` (`ExpansionDaemon`) → embedded Flask server `dashboard/paper_dashboard.py` on `127.0.0.1:8501`.
- **Dynamic Protobuf Load:** `feed/v3_feed.py:_load_pb2_readonly()` → `feed/MarketDataFeed_pb2.py`.
- **Pipeline Correlation:**
  1. **Config, Clock, Pricing & Provenance (`trading_params.py` → `core/config.py`, `core/clock.py`, `core/models.py`, `core/io_utils.py`, `core/pricing.py`, `core/provenance.py`)**: `core/config.py` dynamically proxies constants from `trading_params.py` via `__getattr__`, provides thread-safe `reload_params()` under `PARAMS_LOCK` for live Instrument Lab updates, and enforces `PAPER_ONLY_MODE = True` via `core/provenance.py:assert_paper_only_mode()`; `core/provenance.py` stamps `code_sha256_12` (stat-signature cached) and `params_hash` onto JSONL loggers and writes `reports/session_manifest_*.json` + `reports/config_ledger.jsonl`; `core/pricing.py` holds pure tick rounding, 2026 statutory charge math, relative `max_chase_pts()`, depth pricing (`book_price_with_depth()`), and shadow entry price helpers.
  2. **Feed & Market State (`feed/v3_feed.py`, `feed/candle_fetcher.py`, `feed/instrument_resolver.py`, `feed/upstox_broker_api.py`, `feed/tick_recorder.py` → `feed/market_data.py`)**: WS ticks (decoding proto3 `delta=0.0` as `None`, priority-key shedding under `MAX_WS_SUBSCRIPTIONS` synced back to `daemon._subscribed_keys` via `on_keys_dropped`, `include_keys=False` compact `diagnostics()` for SSE, snapshot-transition + 8s heartbeat-safe dedup) + read-only Upstox v2/v3 APIs (`get_brokerage`, `get_market_timings`, `get_market_status`, `get_option_greek` supporting fast-fail hot-path `max_attempts`/`timeout_sec` overrides + HTTP 403 circuit-breakers + 60s transient backoff) + paced REST candle seeding (`fetch_v3_candles` with pre-open cache guard so 08:55 runs never poison 09:00/09:15 intraday seeding or escalate backoff) + non-blocking raw-quote `.jsonl.gz` tick recorder (`feed/tick_recorder.py`, bounded queue, day-rollover rotation, disk-cap guard) + BOD contract/ban/holiday resolution feed `MarketDataStore` (rejecting non-finite/`<=0` prices, pruning quiet OI/IV/price windows in `microstructure(now=now)` including `180s` rolling OFI/tape/CVD windows).
  3. **Signal & Risk (`strategy/strategy_engine.py` → `execution/risk_manager.py`)**: Pure closed-bar `v4.9` setups across the Clean 10 universe (`ORB_SQUEEZE_BO`, `ORB_PDHL_BO`, `SWEEP_VWAP_TRAP`, `FAILED_BO_REV`, `EMA_PULLBACK` routed by `SYMBOL_ALLOWED_SETUPS` under `cp_20261230_v49_fix_adx`, with `adx_min=0.0`/`adx_lunch_min=0.0` disabling the lagging low-ADX entry floor across all profiles, `PAUSED_SYMBOLS = ()` keeping all 10 symbols active, and `SYMBOL_ENTRY_WINDOWS` enforcing per-symbol IST windows; `[ATM, ITM-1, OTM-1]` strike selection with fast-fail live Upstox v3 Option Greek delta lookup, HTTP 403 circuit-breaker + 60s transient backoff, `DELTA_UNAVAILABLE` rejection, and no REST greek calls inside ghost spawning) + filter governance (`EVAPORATING_BID`, `NO_1M_IGNITION` `LIVE`; `EXHAUSTION_EXTENDED` (`opt_drift_5m_r >= 0.50`, VWAP lock dropped), `ER13_EXHAUSTED` (`>= 0.40`), `ADX_EXHAUSTED` (`>= 25.0`), `OI_QUADRANT_HOSTILE` (MCX + NSE), `OPT_OFI_HOSTILE`, `CLIMAX_BODY_BAR`, `IV_SPIKE_PRE5M`, `COUNTER_NIFTY_WEAK_RS`, `SPRD_TIGHT_SHADOW`, `MCX_BOOK_FLOW_DEAD_BAND`, `FEE_DRAG_HIGH` (`>12.0%` of 1R) `SHADOW`) emit `Signal` + `DecisionEvent` and check `RiskManager` (paper data-collection mode: fixed per-symbol lots `FIXED_LOTS_BY_SYMBOL`, zero daily PnL locks/drawdown blocks/lot downgrades, enforcing only manual pause, slot caps, contract validity, and `freeze_qty`).
  4. **Execution, Positions & Exits (`execution/execution_engine.py`, `execution/position_manager.py`, `execution/exits.py`)**: `ExecutionEngine` simulates non-blocking latency + MPP slippage paper fills with `allow_thin_fill=True` depth telemetry; `PositionManager` tracks `open_positions.json` using the monotonic R-ladder (`CRUDEOIL`/`NSE_STOCK`: `extra_rungs = ((0.65, 0.15),)`; `NATGASMINI`: `extra_rungs = ()`; all 3 profiles: `rung03_arm_r = 0.0`, `post_rung2_trail_r = 0.35`, `compute_be_buf_pts()` strictly additive with `PAPER_SLIPPAGE_TICKS_EXIT_SL` and ceil-to-tick BE floor rounding, plus read-only `shadow_ofi_lock` counterfactual telemetry at `MFE >= 0.90R`) and promotes `active_rung=3`/`exit_stage="RUNG_3"` only when `EXIT_RUNG3_TARGET` actually fills, while `daemon.py` throttles drifting `±3` strike pre-subscriptions (`0.3%` move, `30s` cooldown, 18-key cap, `>±5` eviction) and force-marks expired prior-day open positions.
  5. **Shadow Lab (`shadow/shadow_evaluator.py`, `shadow/shadow_lab.py`, `shadow/phase3_evaluator.py`, `strategy/micro_engine.py`)**: Runs Pillar B blocked-filter ghosts (`open_shadows.json`, `shadow_ghosts.jsonl` stamped with `bar_ts`, `setup_reason`, `contract_key`, `lot_size`, `tick_size`), Pillar C exit variants (`pending_exit_variants.json`, `shadow_trades.jsonl`, 8 SSOT keys from `trading_params.SHADOW_VARIANTS` including `V4_MID_BE_070`, `V8_R045_SHIELD`, and `V9_BRIDGE_115`, delegating `extra_rungs` overrides directly to `execution/exits.py:evaluate_classic_three_rung`), V5.1 frozen parallel-shadow `MicroEngine` (`open_shadow_micro.json`, `shadow_micro_trades.jsonl`; dual unbiased cartridges `MICRO_LEVEL_IGNITION` + `MICRO_SWEEP_REVERSAL` across all 10 symbols via `MICRO_SYMBOL_PROFILES`, zero VWAP/EMA/ADX/ER13 gates, WS-only Greeks, dimensionless `score_strike_candidate()`, read-only `ctx_*` telemetry), and read-only offline Phase 3 evaluator (`python -m shadow.phase3_evaluator` — lane-pooled `n >= 60` power gate, per-symbol `n >= 20` veto, `fee_drag_pct` churn ceiling, `1.5x`/`2.0x` slippage + `+15s` recorded-tick delay stress, outlier/half-split/bootstrap/Spearman rank-IC checks).
  6. **3-Tab Dumb-Glass + Forensics + Clickable Instrument Lab Cockpit (`dashboard/forensics.py`, `dashboard/instrument_lab.py`, `dashboard/analytics.py`, `dashboard/paper_dashboard.py` → `mcx_dashboard.html`, `mcx_dashboard.css`, `mcx_dashboard.js`)**: `forensics.py` dynamically derives active variant keys from `cfg.SHADOW_VARIANTS` plus legacy keys (filtering Verdict Strip & Action Cards strictly to active setups, unpaused symbols, active shadow variants, and active filters while tagging retired rows `LEGACY`); `instrument_lab.py` hashes all tunable knobs in `checkpoints/config_ledger.jsonl` and exposes AST-safe `apply_instrument_lab_action()` via CSRF-protected `POST /api/instrument_lab/apply` (automatic backup + `compile()` + `core/config.py:reload_params()` + `validate_config()` rollback guard).

---

## 3. Cross-File Contracts & Edit Blast-Radius Matrix
Whenever you edit a file on the left, **always check and update all correlated files on the right**:

| If You Edit... | Check & Keep in Sync... |
| :--- | :--- |
| `trading_params.py` | `core/config.py` (validators & `AssetProfile`), `dashboard/analytics.py` (`FILTER_DISPLAY` parity), `dashboard/forensics.py` (`SHADOW_VARIANT_KEYS`), `dashboard/instrument_lab.py` (canonical snapshot & auto-diff ledger), `shadow/shadow_evaluator.py` (`SHADOW_VARIANTS`) |
| `core/config.py` (`AssetProfile`, validators, `DATA_DIR` / `REPORTS_DIR` / `LOCK_FILE`) | All 18 prod importers: `core/clock.py`, `core/pricing.py`, `daemon.py`, `dashboard/analytics.py`, `dashboard/forensics.py`, `dashboard/instrument_lab.py`, `dashboard/paper_dashboard.py`, `execution/execution_engine.py`, `execution/exits.py`, `execution/position_manager.py`, `execution/risk_manager.py`, `feed/candle_fetcher.py`, `feed/instrument_resolver.py`, `feed/market_data.py`, `feed/v3_feed.py`, `shadow/shadow_evaluator.py`, `shadow/shadow_lab.py`, `strategy/strategy_engine.py` |
| `core/models.py` (`Quote`, `Bar`, `Contract`, `Position`, `ClosedTrade`) | All 14 prod importers: `core/pricing.py`, `daemon.py`, `dashboard/paper_dashboard.py`, `execution/execution_engine.py`, `execution/exits.py`, `execution/position_manager.py`, `execution/risk_manager.py`, `feed/candle_fetcher.py`, `feed/instrument_resolver.py`, `feed/market_data.py`, `feed/v3_feed.py`, `shadow/shadow_evaluator.py`, `shadow/shadow_lab.py`, `strategy/strategy_engine.py` |
| `core/clock.py` (DST/EIA/session windows) | All 15 prod importers: `daemon.py`, `dashboard/analytics.py`, `dashboard/forensics.py`, `dashboard/instrument_lab.py`, `dashboard/paper_dashboard.py`, `execution/execution_engine.py`, `execution/position_manager.py`, `execution/risk_manager.py`, `feed/candle_fetcher.py`, `feed/instrument_resolver.py`, `feed/market_data.py`, `feed/v3_feed.py`, `shadow/shadow_evaluator.py`, `shadow/shadow_lab.py`, `strategy/strategy_engine.py` |
| `core/io_utils.py` (atomic JSON/JSONL I/O, HTTPS helpers, alerts) | All 12 prod importers: `daemon.py`, `dashboard/analytics.py`, `dashboard/paper_dashboard.py`, `execution/execution_engine.py`, `execution/position_manager.py`, `feed/candle_fetcher.py`, `feed/instrument_resolver.py`, `feed/upstox_broker_api.py`, `feed/v3_feed.py`, `shadow/shadow_evaluator.py`, `shadow/shadow_lab.py`, `strategy/strategy_engine.py` |
| `core/pricing.py` (charges, `round_to_tick`, `book_price`, `shadow_entry_price`, `effective_quote_max_age`, `upstox_order_quantity`) | All 9 prod importers: `daemon.py`, `dashboard/paper_dashboard.py`, `execution/execution_engine.py`, `execution/exits.py`, `execution/position_manager.py`, `execution/risk_manager.py`, `shadow/shadow_evaluator.py`, `shadow/shadow_lab.py`, `strategy/strategy_engine.py` |
| `feed/v3_feed.py` (WS feed, token reader, dedup, protobuf load) | `daemon.py`, `feed/candle_fetcher.py`, `feed/upstox_broker_api.py`, `feed/MarketDataFeed_pb2.py` (dynamic load) |
| `feed/market_data.py` (`MarketDataStore`, indicators, OFI/tape, 180s windows) | `daemon.py`, `strategy/strategy_engine.py`, `shadow/shadow_lab.py` |
| `feed/tick_recorder.py` (raw-quote `.jsonl.gz` recorder, disk-cap guard) | `daemon.py`, `core/provenance.py` (`HASHED_CODE_FILES` = 19), `tests/test_audit_regressions.py` |
| `strategy/micro_engine.py` (V5.1 dual-cartridge frozen shadow engine) | `daemon.py` (`micro_shadow_lab`), `core/config.py` (`get_symbol_profile`, `get_micro_profile`), `core/provenance.py` (`HASHED_CODE_FILES` = 19), `shadow/shadow_lab.py`, `tests/test_v5_phase2.py` |
| `feed/instrument_resolver.py` (BOD contracts, expiry alignment, ban/holiday) | `daemon.py`, `strategy/strategy_engine.py` |
| `execution/risk_manager.py` (sizing, cooldowns, daily halts, `freeze_qty`) | `daemon.py`, `dashboard/paper_dashboard.py`, `strategy/strategy_engine.py` |
| `execution/exits.py` (bridged monotonic R-ladder, `extra_rungs`, stops, stall guards) | `daemon.py`, `execution/position_manager.py`, `shadow/shadow_evaluator.py`, `shadow/shadow_lab.py`, `dashboard/paper_dashboard.py` (`describe_exit_milestones`), `dashboard/analytics.py` (exit-reason attribution) |
| `dashboard/analytics.py` (`FILTER_DISPLAY`, `compute_trade_giveback`, Quant Brief) | `daemon.py`, `dashboard/forensics.py`, `dashboard/instrument_lab.py`, `dashboard/paper_dashboard.py` |
| `dashboard/forensics.py` (Forensics payload, Verdict Strip, What-If Prune, Bake-Off) | `dashboard/instrument_lab.py`, `dashboard/paper_dashboard.py` (`/api/forensics`), `dashboard/static/mcx_dashboard.js`, `dashboard/templates/mcx_dashboard.html` |
| `dashboard/instrument_lab.py` (360° Instrument Lab, live `apply_instrument_lab_action`, Filter Mix-and-Match, Auto-Diff Ledger) | `core/config.py` (`reload_params`), `dashboard/paper_dashboard.py` (`/api/instrument_lab`, `/api/instrument_lab/apply`), `dashboard/static/mcx_dashboard.js`, `dashboard/templates/mcx_dashboard.html` |
| `daemon.py` (`_build_dashboard_state_unlocked` payload / SSE events) | `dashboard/paper_dashboard.py`, `dashboard/static/mcx_dashboard.js` |
| `dashboard/paper_dashboard.py` (routes, `live_view`, CSRF, Restart, `/api/instrument_lab/apply`) | `dashboard/static/mcx_dashboard.js`, `dashboard/templates/mcx_dashboard.html`, `dashboard/forensics.py`, `dashboard/instrument_lab.py`, `dashboard/analytics.py` |
| `ops/com.titanium.mcx.paper.plist` / `ops/start_detached.sh` / `ops/install_launchagent.sh` | `core/config.py` (env vars, `TITANIUM_ENV_FILE` read-only token sharing, lock path), `dashboard/paper_dashboard.py` (`/api/logs`, `/api/restart`) |

---

## 4. Module Inventory & Local Dependencies

### Production Python Modules (34)
- **`trading_params.py`** — deps: none (SSOT control plane)
- **`core/__init__.py`** — deps: none
- **`core/clock.py`** — deps: `core`
- **`core/config.py`** — deps: `trading_params`, `core.provenance`
- **`core/io_utils.py`** — deps: none
- **`core/models.py`** — deps: none
- **`core/pricing.py`** — deps: `core`
- **`core/provenance.py`** — deps: `core.io_utils`, `trading_params`
- **`daemon.py`** — deps: `core`, `core.io_utils`, `core.pricing`, `dashboard.analytics`, `dashboard.paper_dashboard`, `execution`, `execution.execution_engine`, `execution.position_manager`, `execution.risk_manager`, `feed.candle_fetcher`, `feed.instrument_resolver`, `feed.market_data`, `feed.upstox_broker_api`, `feed.v3_feed`, `shadow.shadow_evaluator`, `shadow.shadow_lab`, `strategy.strategy_engine`
- **`dashboard/__init__.py`** — deps: none
- **`dashboard/analytics.py`** — deps: `core`, `core.io_utils`
- **`dashboard/forensics.py`** — deps: `core`, `dashboard.analytics`
- **`dashboard/instrument_lab.py`** — deps: `core`, `dashboard.analytics`, `dashboard.forensics`
- **`dashboard/paper_dashboard.py`** — deps: `core`, `core.io_utils`, `core.pricing`, `dashboard.analytics`, `dashboard.forensics`, `dashboard.instrument_lab`, `execution`, `execution.position_manager`, `execution.risk_manager`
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
- **`feed/tick_recorder.py`** — deps: `core` (raw-quote `.jsonl.gz` ground-truth recorder; called by `daemon.py`)
- **`feed/upstox_broker_api.py`** — deps: `core.io_utils`, `feed.v3_feed`
- **`feed/v3_feed.py`** — deps: `core`, `core.clock`, `core.io_utils`
- **`shadow/__init__.py`** — deps: none
- **`shadow/phase3_evaluator.py`** — deps: `core`, `core.io_utils` (offline read-only V5.1 Phase 3 promotion gate CLI)
- **`shadow/shadow_evaluator.py`** — deps: `core`, `core.io_utils`, `core.pricing`, `execution`
- **`shadow/shadow_lab.py`** — deps: `core`, `core.io_utils`, `core.pricing`, `execution`, `feed.market_data`
- **`strategy/__init__.py`** — deps: none
- **`strategy/micro_engine.py`** — deps: `core`, `core.pricing`, `feed.instrument_resolver`, `feed.market_data` (V5.1 frozen parallel shadow; called by `daemon.py`)
- **`strategy/strategy_engine.py`** — deps: `core`, `core.io_utils`, `core.pricing`, `execution.risk_manager`, `feed.instrument_resolver`, `feed.market_data`

### Frontend & Ops Assets (8)
- **`dashboard/templates/mcx_dashboard.html`** — 3-tab Dumb-Glass shell (`Live Desk` + `Forensics` + `Instrument Lab`); loads `mcx_dashboard.css` and `mcx_dashboard.js`
- **`dashboard/static/mcx_dashboard.css`** — dark obsidian styling (zero charts/SVG/canvas, bundled Inter font, tabular numerals)
- **`dashboard/static/mcx_dashboard.js`** — pure Dumb-Glass renderer consuming `/api/stream`, `/api/forensics`, `/api/instrument_lab`, `/api/trade/<id>`, `/api/logs`, and CSRF-protected controls + health-polled Restart + Agent Change Spec copy-paste builder
- **`dashboard/static/fonts/Inter-Regular.woff2` & `Inter-Medium.woff2`** — offline local font assets
- **`ops/com.titanium.mcx.paper.plist`** — LaunchAgent definition (`com.titanium.mcx.paper`)
- **`ops/install_launchagent.sh`** — validates & bootstraps LaunchAgent
- **`ops/start_detached.sh`** — detached POSIX fallback launcher / LaunchAgent kickstarter

### Repo Docs & Ignore Shield (Gemini-only Setup)
- **`AGENTS.md`** — concise agent entrypoint referencing `NODE_MAP.md` and core desk rules
- **`NODE_MAP.md`** — single authoritative architecture, blast-radius, and inventory reference (Obsidian `Architecture_Overview.md` purged)
- **`.gitignore`** — excludes secrets, venvs, caches, runtime data/logs, lock/audit clutter
- **`.rgignore` / `.geminiignore`** — identical AI/ripgrep search shields mirroring runtime ignores plus tracked non-backend noise (`dashboard/static/fonts/`, `*.woff2`, `mcx_dashboard.js`, `mcx_dashboard.css`, `mcx_dashboard.html`, `feed/MarketDataFeed_pb2.py`, `requirements.lock`, `uv.lock`)
