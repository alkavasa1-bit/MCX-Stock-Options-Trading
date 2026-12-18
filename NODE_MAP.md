# MCX & Stock Options Trading — Architecture, Governance & Node Map
Updated: 2026-12-19 IST | Active Python modules: 41 | Frontend assets: 4 (`mcx_dashboard.html`, `mcx_helpers.js`, `mcx_dashboard.js`, `mcx_dashboard.css`)

> **Single Authoritative Architecture & Dependency Reference:** Read this file first before editing any module, constant, schema, route, or ops script. Do not create a duplicate `ARCHITECTURE.md` or `AGENTS.md` — keep all governance rules, data flows, and cross-file blast-radius contracts unified here.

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
  1. **Config & Clock (`trading_params.py` → `core/config.py`, `core/clock.py`, `core/models.py`, `core/io_utils.py`)**: `core/config.py` dynamically proxies every constant from `trading_params.py` via `__getattr__` and resolves `DATA_DIR` / `CACHE_DIR` / `REPORTS_DIR` / `CHECKPOINTS_DIR` / `LOCK_FILE`.
  2. **Feed & Market State (`feed/v3_feed.py`, `feed/runner.py`, `feed/instrument_resolver.py`, `feed/upstox_broker_api.py` → `feed/market_data.py`)**: WS ticks + REST candle seeding (`fetch_v3_candles`) + BOD contract/ban/holiday resolution feed `MarketDataStore` (bars, VWAP/EMA/ATR/ADX/ER, OFI/tape/OI microstructure).
  3. **Signal & Risk (`strategy/strategy_engine.py` → `execution/risk_manager.py`)**: Closed-bar & armed-intrabar setups + filter governance (`FILTER_ACTION`, `FILTER_ACTION_BY_PROFILE`) emit `Signal` + `DecisionEvent` (`decisions_*.jsonl`) and check `RiskManager` lot sizing, capital pool, daily loss/profit halts.
  4. **Execution, Positions & Exits (`execution/execution_engine.py`, `execution/position_manager.py`, `strategy/exits.py`)**: `ExecutionEngine` computes 2026 statutory charges and fills (`orders_*.jsonl`); `PositionManager` tracks `open_positions.json`, evaluates `strategy/exits.py` (3-rung trail, micro-stub guard, `STAGE1_OFI_SHIELD`, dead-trade/IV-crush/EIA/EOD exits), and writes `trades.jsonl`.
  5. **Shadow Lab (`shadow/shadow_evaluator.py`, `shadow/shadow_lab.py`)**: Runs Pillar B blocked-filter ghosts (`open_shadows.json`, `shadow_ghosts.jsonl`) and Pillar C exit variants (`pending_exit_variants.json`, `shadow_trades.jsonl`) using `strategy/exits.py` parity.
  6. **Dashboard & Governance (`dashboard/analytics.py`, `dashboard/filter_governance.py`, `dashboard/paper_dashboard.py` → `mcx_dashboard.html`, `mcx_helpers.js`, `mcx_dashboard.js`, `mcx_dashboard.css`)**: Read-only SSE/JSON APIs + CSRF/freeze-protected mutation routes (`/api/params/*`, `/api/experiments/graduate`, `/api/checkpoints/rollback`, `/api/lane/pause`, `/api/position/flatten`, `/api/restart`).

---

## 3. Cross-File Contracts & Edit Blast-Radius Matrix
Whenever you edit a file on the left, **always check and update all correlated files on the right**:

| If You Edit... | Check & Keep in Sync... |
| :--- | :--- |
| `trading_params.py` | `core/config.py` (validators & `AssetProfile`), `dashboard/paper_dashboard.py` (`_EDITABLE_SCALARS`, `_EDITABLE_PROFILE_KEYS`, params renderer), `dashboard/filter_governance.py`, `tests/test_stage1_contracts.py`, `tests/test_phase1_purge_and_routing.py` |
| `core/models.py` (`Quote`, `Bar`, `Contract`, `Position`, `ClosedTrade`) | `daemon.py`, `feed/market_data.py`, `feed/v3_feed.py`, `strategy/strategy_engine.py`, `execution/position_manager.py`, `execution/execution_engine.py`, `shadow/shadow_lab.py`, `dashboard/paper_dashboard.py` |
| `core/clock.py` (DST/EIA/session windows) | `daemon.py`, `feed/instrument_resolver.py`, `strategy/strategy_engine.py`, `execution/position_manager.py`, `shadow/shadow_evaluator.py`, `shadow/shadow_lab.py`, `dashboard/paper_dashboard.py` |
| `strategy/exits.py` (stops, rungs, OFI shield, stall guards) | `execution/position_manager.py`, `shadow/shadow_evaluator.py`, `shadow/shadow_lab.py`, `dashboard/paper_dashboard.py` (`describe_exit_milestones`), `dashboard/analytics.py` |
| `execution/execution_engine.py` (charges, `round_to_tick`, `book_price`) | `execution/risk_manager.py`, `execution/position_manager.py`, `shadow/shadow_evaluator.py`, `shadow/shadow_lab.py`, `daemon.py`, `dashboard/paper_dashboard.py` |
| `daemon.py` (`_build_dashboard_state_unlocked` payload / SSE events) | `dashboard/paper_dashboard.py`, `dashboard/static/mcx_dashboard.js`, `tests/test_dashboard_realtime_standby.py`, `tests/test_audit_fixes.py` |
| `dashboard/paper_dashboard.py` (routes, JSON payloads, CSRF/freeze) | `dashboard/static/mcx_dashboard.js`, `dashboard/templates/mcx_dashboard.html`, `dashboard/analytics.py`, `dashboard/filter_governance.py`, `tests/test_redteam_ssot_hygiene.py`, `tests/test_audit_fixes.py` |
| `dashboard/static/mcx_helpers.js` (`window.MCXHelpers`) | `dashboard/templates/mcx_dashboard.html` (`<script>` load order), `dashboard/static/mcx_dashboard.js` (line 6 destructuring) |
| `ops/com.titanium.mcx.paper.plist` / `ops/start_detached.sh` / `ops/install_launchagent.sh` | `core/config.py` (env vars & lock path), `dashboard/paper_dashboard.py` (`/api/logs`, `/api/restart`), `tests/test_redteam_ssot_hygiene.py`, `tests/test_phase1_purge_and_routing.py` |

---

## 4. Module Inventory & Local Dependencies

### Production Python Modules (28)
- **`trading_params.py`** — deps: none (SSOT control plane)
- **`core/__init__.py`** — deps: none
- **`core/clock.py`** — deps: `core`
- **`core/config.py`** — deps: `trading_params`
- **`core/io_utils.py`** — deps: `core`
- **`core/models.py`** — deps: none
- **`daemon.py`** — deps: `core`, `core.io_utils`, `dashboard.analytics`, `dashboard.paper_dashboard`, `execution.execution_engine`, `execution.position_manager`, `execution.risk_manager`, `feed.instrument_resolver`, `feed.market_data`, `feed.runner`, `feed.upstox_broker_api`, `feed.v3_feed`, `shadow.shadow_evaluator`, `shadow.shadow_lab`, `strategy`, `strategy.strategy_engine`
- **`dashboard/__init__.py`** — deps: none
- **`dashboard/analytics.py`** — deps: `core`
- **`dashboard/filter_governance.py`** — deps: `core`, `core.io_utils`, `dashboard.analytics`
- **`dashboard/paper_dashboard.py`** — deps: `core`, `core.io_utils`, `dashboard.analytics`, `dashboard.filter_governance`, `execution.execution_engine`, `execution.position_manager`, `execution.risk_manager`, `strategy`
- **`execution/__init__.py`** — deps: none
- **`execution/execution_engine.py`** — deps: `core`, `core.io_utils`
- **`execution/position_manager.py`** — deps: `core`, `core.io_utils`, `execution.execution_engine`, `strategy`
- **`execution/risk_manager.py`** — deps: `core`, `execution.execution_engine`, `strategy`
- **`feed/__init__.py`** — deps: none
- **`feed/MarketDataFeed_pb2.py`** — deps: none (loaded dynamically by `feed/v3_feed.py`)
- **`feed/instrument_resolver.py`** — deps: `core`, `core.clock`, `core.io_utils`
- **`feed/market_data.py`** — deps: `core`
- **`feed/runner.py`** — deps: `core`, `core.io_utils`, `feed.v3_feed` (called by `daemon.py`)
- **`feed/upstox_broker_api.py`** — deps: `core`, `core.io_utils`, `feed.v3_feed`
- **`feed/v3_feed.py`** — deps: `core`, `core.clock`, `core.io_utils`
- **`shadow/__init__.py`** — deps: none
- **`shadow/shadow_evaluator.py`** — deps: `core`, `core.io_utils`, `execution.execution_engine`, `strategy`
- **`shadow/shadow_lab.py`** — deps: `core`, `core.io_utils`, `execution.execution_engine`, `feed.market_data`, `strategy`
- **`strategy/__init__.py`** — deps: none
- **`strategy/exits.py`** — deps: `core`, `execution.execution_engine`
- **`strategy/strategy_engine.py`** — deps: `core`, `core.io_utils`, `execution.execution_engine`, `execution.risk_manager`, `feed.instrument_resolver`, `feed.market_data`, `shadow.shadow_lab`

### Frontend & Ops Assets (7)
- **`dashboard/templates/mcx_dashboard.html`** — loads `mcx_dashboard.css`, `mcx_helpers.js`, `mcx_dashboard.js`
- **`dashboard/static/mcx_helpers.js`** — exports `window.MCXHelpers` (`esc`, `fmtInr`, `fmtNum`, `fmtTime`, `pnlCls`)
- **`dashboard/static/mcx_dashboard.js`** — consumes `window.MCXHelpers` + all `/api/*` routes from `dashboard/paper_dashboard.py`
- **`dashboard/static/mcx_dashboard.css`** — dark obsidian styling (zero charts/SVG/canvas, zero pulse animations)
- **`ops/com.titanium.mcx.paper.plist`** — LaunchAgent definition (`com.titanium.mcx.paper`)
- **`ops/install_launchagent.sh`** — validates & bootstraps LaunchAgent
- **`ops/start_detached.sh`** — detached POSIX fallback launcher / LaunchAgent kickstarter

### Test Modules (13 — 153 `unittest` Cases)
- `tests/test_audit_2026_12_15_repro.py` (22t)
- `tests/test_audit_fixes.py` (20t)
- `tests/test_dashboard_realtime_standby.py` (7t)
- `tests/test_feed_execution_audit.py` (7t)
- `tests/test_filter_governance.py` (7t)
- `tests/test_full_pipeline.py` (17t)
- `tests/test_phase1_purge_and_routing.py` (9t)
- `tests/test_phase2_oi_and_broker_api.py` (5t)
- `tests/test_redteam_ssot_hygiene.py` (16t)
- `tests/test_stage1_contracts.py` (9t)
- `tests/test_titanium_parity.py` (12t)
- `tests/test_trade_flow_audit.py` (7t)
- `tests/test_v4_elevation.py` (15t)
