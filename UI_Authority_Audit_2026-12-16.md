# Backend-to-UI Authority Verification, Directed Dataflow Graph (BFS) Audit & Operator Control-Theory Evaluation

**Workspace:** `/Users/raj/Desktop/MCX & Stock Options Trading`  
**Audit Date:** `2026-12-16`  
**Methodology:** 100% source-derived static verification across all `N = 36` active executable backend, configuration, operational, and frontend files (strict workspace immutability; zero prior domain assumptions; exclusion set honored verbatim).

---

## Section 1: N-File Coverage Manifest & Discovered Stack / Transport Topology

### 1.1 Complete In-Scope File Coverage Manifest (`N = 36`)

Every active executable source module, configuration/governance schema, operational script, and UI asset in the workspace was read in full (100% line coverage, zero sampling or truncation). Excluded per policy: `*.md`, non-dependency `*.txt`, `docs/`, `.env*`, `*.key`, `*.pem`, `.git/`, `venv/`, `.venv/`, `node_modules/`, `__pycache__/`, `.pytest_cache/`, `logs/`, `reports/`, `cache/`, `checkpoints/`, `_backups/`, `mcx-neon-bundle/`, binary `.woff2` fonts, `.daemon.lock`, `.gitignore`, and test suites.

| # | Relative Path | Role / Layer | Lines | Status |
|---|---|---|---|---|
| 1 | `core/__init__.py` | Core package marker | 1 | Audited (100%) |
| 2 | `core/clock.py` | IST trading calendar, market hours, EIA blackout | 158 | Audited (100%) |
| 3 | `core/config.py` | `AssetProfile`, `Config` loader, hot-reload | 265 | Audited (100%) |
| 4 | `core/io_utils.py` | Atomic JSON/JSONL I/O helpers | 92 | Audited (100%) |
| 5 | `core/models.py` | Domain dataclasses (`Tick`, `Candle`, `Position`, `TradeRecord`) | 337 | Audited (100%) |
| 6 | `trading_params.py` | Single-file live parameters, `CODE_FREEZE_UNTIL`, `FILTER_ACTION` | 445 | Audited (100%) |
| 7 | `requirements.txt` | Runtime Python dependencies | 11 | Audited (100%) |
| 8 | `requirements.lock` | Pinned dependency lockfile | 9 | Audited (100%) |
| 9 | `ops/com.titanium.mcx.paper.plist` | macOS LaunchAgent service manifest | 45 | Audited (100%) |
| 10 | `ops/install_launchagent.sh` | LaunchAgent installer script | 50 | Audited (100%) |
| 11 | `ops/start_detached.sh` | Detached daemon launcher + `/health` probe | 76 | Audited (100%) |
| 12 | `execution/__init__.py` | Execution package marker | 1 | Audited (100%) |
| 13 | `execution/execution_engine.py` | Paper fill simulator, brokerage/statutory charge model | 182 | Audited (100%) |
| 14 | `execution/position_manager.py` | Open position lifecycle, stop/target/trailing execution | 546 | Audited (100%) |
| 15 | `execution/risk_manager.py` | Account/lane risk caps, cooldowns, `lane_status()` | 395 | Audited (100%) |
| 16 | `strategy/__init__.py` | Strategy package marker | 1 | Audited (100%) |
| 17 | `strategy/exits.py` | 3-stage unified exit engine & profit-lock rungs | 489 | Audited (100%) |
| 18 | `strategy/strategy_engine.py` | Entry setups, eligibility gates, shadow tagging | 670 | Audited (100%) |
| 19 | `feed/__init__.py` | Feed package marker | 1 | Audited (100%) |
| 20 | `feed/MarketDataFeed_pb2.py` | Generated Upstox V3 Protobuf wire schema | 71 | Audited (100%) |
| 21 | `feed/instrument_resolver.py` | BOD contract resolution & ATM/OTM strike selector | 437 | Audited (100%) |
| 22 | `feed/market_data.py` | 5m/15m candle aggregator, EMA/VWAP/OFI/ADX/ATR/ER | 835 | Audited (100%) |
| 23 | `feed/upstox_broker_api.py` | Upstox V2/V3 REST client & auth token loader | 217 | Audited (100%) |
| 24 | `feed/v3_feed.py` | Upstox V3 Protobuf WebSocket client & circuit breaker | 497 | Audited (100%) |
| 25 | `shadow/__init__.py` | Shadow package marker | 1 | Audited (100%) |
| 26 | `shadow/cartridges/__init__.py` | Shadow cartridge loader | 74 | Audited (100%) |
| 27 | `shadow/shadow_evaluator.py` | Paired post-exit replay evaluator (`V0_BASELINE`, `V1_CLASSIC_3RUNG`) | 558 | Audited (100%) |
| 28 | `shadow/shadow_lab.py` | Parallel shadow strategies, filter ghosts, JSONL summarizers | 1,149 | Audited (100%) |
| 29 | `daemon.py` | `asyncio` supervisor, tick/bar loop, dashboard state builder | 1,632 | Audited (100%) |
| 30 | `dashboard/__init__.py` | Dashboard package marker | 1 | Audited (100%) |
| 31 | `dashboard/analytics.py` | Portfolio KPIs, Go/No-Go checklist, advisor cards, gate funnel | 884 | Audited (100%) |
| 32 | `dashboard/filter_governance.py` | Filter promotion/demotion/revert governance & experiment locks | 1,072 | Audited (100%) |
| 33 | `dashboard/paper_dashboard.py` | Flask HTTP/SSE server, 35 routes, param AST editor, Quant Brief | 2,866 | Audited (100%) |
| 34 | `dashboard/templates/mcx_dashboard.html` | 6-tab Jinja2 single-page shell + 3 modals/drawers | 1,057 | Audited (100%) |
| 35 | `dashboard/static/mcx_dashboard.js` | Vanilla ES6 dashboard controller, SSE client, local aggregations | 5,099 | Audited (100%) |
| 36 | `dashboard/static/mcx_dashboard.css` | Dark AMOLED Obsidian theme (4 semantic colors, zero charts) | 3,029 | Audited (100%) |
| **Total** | **36 Active In-Scope Files** | **Full Backend + Config + Ops + Frontend** | **23,153** | **36 / 36 (100%)** |

### 1.2 Discovered Tech Stack & Transport Topology

- **Runtime & Backend Engine:** Python 3 `asyncio` supervisor (`daemon.py`) hosting a background-threaded `Flask==3.1.3` / `Jinja2==3.1.6` / `Werkzeug==3.1.9` HTTP server bound to `127.0.0.1:8501` (`dashboard/paper_dashboard.py:2780-2838`).
- **Market Data Ingestion:** Upstox V3 Protobuf WebSocket (`websockets==15.0.1`, `protobuf==6.33.6`, `feed/v3_feed.py`) + Upstox V2/V3 REST historical candle bootstrap (`feed/upstox_broker_api.py`, `daemon.py`).
- **Frontend Architecture:** Server-rendered Jinja2 single-page shell (`mcx_dashboard.html`) with 6 primary tabs (`Live Desk`, `Trades`, `Analytics`, `Shadow Lab`, `Action Plan`, `Settings & Logs`), 3 Settings sub-tabs (`params`, `skipped`, `ops`), 3 overlay surfaces (Command Palette `Cmd+K`, Trade Breakdown Drawer, Quant Brief Executive Modal), zero external JS frameworks, zero charting libraries, and a 4-color AMOLED dark CSS theme (`mcx_dashboard.css`).
- **Real-Time & REST Transport:**
  - **Primary Push Channel:** Server-Sent Events (`GET /api/stream`, `paper_dashboard.py:2230-2267`) pushing `_build_full_state()` every `1.5s` (backed by a `1.5s` TTL `_state_cache`, capped at 16 concurrent SSE clients via `_sse_clients_lock`).
  - **Fallback & On-Demand Pull:** `GET /api/state` (called on boot, after mutations, on `visibilitychange`/`online`, by a 12s SSE watchdog, and by a 2.5s `transitionSyncTimer` while `!ws_connected`) plus 14 domain REST GET endpoints and 9 CSRF-protected REST POST mutation endpoints.
  - **CSRF & Origin Guard:** Every `POST` endpoint passes through `_check_csrf()` (`paper_dashboard.py:91-100`), verifying both same-origin `Origin`/`Referer` (`127.0.0.1:8501` / `localhost:8501`) and `X-Titanium-Token` matching the Jinja-injected `<meta name="mcx-csrf-token">` value.
- **Canonical State Stores:**
  - **In-Memory Live State:** `MCXPaperDaemon` (`daemon.py`) holding `PositionManager`, `RiskManager`, `MarketDataEngine`, `V3FeedClient`, `ShadowLab` (read via `state_provider()` under `self._state_lock`).
  - **Disk Flat-File Ledger (`reports/`):** `open_positions.json`, `trades.jsonl`, `orders_YYYY-MM-DD.jsonl`, `decisions_YYYY-MM-DD.jsonl`, `shadow_trades.jsonl`, `shadow_entries.jsonl`, `shadow_ghosts.jsonl`, `open_shadows.json`, `pending_exit_variants.json`, `filter_experiments.json`, `checkpoints.jsonl`, `daemon_alerts.jsonl`, `quant_briefs/*.md`, `quant_briefs/.read_state.json`.
  - **Live Configuration File:** `trading_params.py` (AST-patched atomically via `api_params_apply`, backed up under `checkpoints/params_history/`, guarded by `CODE_FREEZE_UNTIL = "2026-12-26"` and `PAPER_ONLY_LOCK = True`).

---

### 1.3 Complete Backend Endpoint & Stream Inventory (`E_back` = 35 Routes)

All 35 routes are defined inside `create_dashboard_app()` in `dashboard/paper_dashboard.py`:

| # | Method | Route | Handler (`paper_dashboard.py`) | Auth / Guard | Transport Role |
|---|---|---|---|---|---|
| 1 | `GET` | `/` | `index` (L2199) | None | Jinja2 HTML shell (`boot_ts`, `csrf_token`) |
| 2 | `GET` | `/health` | `health` (L2208) | None | Ops liveness probe (`ops/start_detached.sh`) |
| 3 | `GET` | `/api/state` | `api_state` (L2226) | None | Full live state JSON (`_build_full_state`) |
| 4 | `GET` | `/api/stream` | `api_stream` (L2230) | Max 16 clients | SSE stream pushing `_build_full_state` @ 1.5s |
| 5 | `POST` | `/api/restart` | `api_restart` (L2269) | `_check_csrf` | Daemon restart (`restart_cb` / standalone) |
| 6 | `POST` | `/api/lane/pause` | `api_lane_pause` (L2284) | `_check_csrf` | Pause/resume new entries for a lane |
| 7 | `POST` | `/api/position/flatten` | `api_position_flatten` (L2297) | `_check_csrf` | Manual paper close for single `trade_id` |
| 8 | `POST` | `/api/positions/flatten_all` | `api_positions_flatten_all` (L2310) | `_check_csrf` | Emergency manual close for all open positions |
| 9 | `GET` | `/api/orders` | `api_orders` (L2322) | None | Consolidated today's orders + open positions |
| 10 | `GET` | `/api/trades` | `api_trades` (L2326) | None | Full closed trade ledger (`limit=0` returns all) |
| 11 | `GET` | `/api/trade/<trade_id>` | `api_trade_detail` (L2340) | None | Single trade + paired `shadow_variants` |
| 12 | `GET` | `/api/trades.csv` | `api_trades_csv` (L2352) | None | Filtered CSV export of `trades.jsonl` |
| 13 | `GET` | `/api/day` | `api_day` (L2372) | None | Single-day summary + day trades (legacy) |
| 14 | `GET` | `/api/portfolio` | `api_portfolio` (L2388) | None | Go/No-Go checklist, versions, breakdowns |
| 15 | `GET` | `/api/advisor` | `api_advisor` (L2404) | None | Action Plan cards + Shadow Lab Pillars A/B/C |
| 16 | `GET` | `/api/gates` | `api_gates` (L2440) | None | Decision audit trail, funnel, symbol matrix |
| 17 | `GET` | `/api/params` | `api_params_get` (L2457) | None | Current `trading_params.py` values & freeze state |
| 18 | `POST` | `/api/params/preview` | `api_params_preview` (L2461) | `_check_csrf` | Unified diff preview (no freeze check) |
| 19 | `POST` | `/api/params/apply` | `api_params_apply` (L2489) | `_check_csrf` + Freeze(423) + ExpLock(409) | AST patch `trading_params.py` + backup + reload |
| 20 | `POST` | `/api/experiments/graduate` | `api_experiments_graduate` (L2577) | `_check_csrf` | Graduate active filter experiment (no freeze check) |
| 21 | `GET` | `/api/checkpoints` | `api_checkpoints` (L2594) | None | List parameter rollback checkpoints |
| 22 | `POST` | `/api/checkpoints/rollback` | `api_checkpoints_rollback` (L2598) | `_check_csrf` + Freeze(423) | Restore `trading_params.py` from checkpoint |
| 23 | `GET` | `/api/logs` | `api_logs` (L2670) | None | Daemon alerts + tail of `mcx_daemon.log` |
| 24 | `GET` | `/api/shadow` | `api_shadow` (L2689) | None | Legacy shadow summary |
| 25 | `GET` | `/api/shadow/exit-trades` | `api_shadow_exit_trades` (L2693) | None | Legacy exit replay trade list |
| 26 | `GET` | `/api/shadow/ghost-trades` | `api_shadow_ghost_trades` (L2699) | None | Legacy ghost trade list |
| 27 | `GET` | `/api/shadow/strategy-trades` | `api_shadow_strategy_trades` (L2705) | None | Legacy parallel strategy trade list |
| 28 | `GET` | `/api/shadow/strategies` | `api_shadow_strategies` (L2711) | None | Legacy parallel strategy summary |
| 29 | `GET` | `/api/shadow/ghosts` | `api_shadow_ghosts` (L2716) | None | Legacy ghost summary |
| 30 | `GET` | `/api/shadow/sessions` | `api_shadow_sessions` (L2721) | None | Legacy session shadow summary |
| 31 | `GET` | `/api/decisions` | `api_decisions` (L2726) | None | Legacy decisions alias |
| 32 | `GET` | `/api/performance` | `api_performance` (L2730) | None | Legacy performance alias |
| 33 | `GET` | `/api/config` | `api_config` (L2734) | None | Legacy config dump |
| 34 | `GET` | `/api/quant-brief` | `api_quant_brief` (L2757) | None | Nightly Quant Brief Markdown + structured `insights` |
| 35 | `POST` | `/api/quant-brief/dismiss` | `api_quant_brief_dismiss` (L2764) | `_check_csrf` | Mark Quant Brief `version_key` read on disk |

---

### 1.4 Complete Frontend Network Caller Inventory (`E_front` = 28 Call Sites across 23 Routes)

| # | Call Site | Mechanism | Target URL | Trigger Context |
|---|---|---|---|---|
| 1 | `mcx_dashboard.js:L185` | `fetch` | `/` | `refreshCsrfToken()` on 403 CSRF retry |
| 2 | `mcx_dashboard.js:L948` | `apiJson` (POST) | `/api/lane/pause` | Lane card Pause/Resume button |
| 3 | `mcx_dashboard.js:L1000` | `apiJson` (POST) | `/api/position/flatten` | Open Positions row Flatten button |
| 4 | `mcx_dashboard.js:L1230` | `apiJson` (GET) | `/api/orders` | `loadOrders()` (boot, Live tab, Refresh, `syncKey`) |
| 5 | `mcx_dashboard.js:L1346` | `href` update | `/api/trades.csv?...` | `updateCsvExportHref()` |
| 6 | `mcx_dashboard.html:L306` | `<a href>` | `/api/trades.csv` | Static CSV export anchor |
| 7 | `mcx_dashboard.js:L1966` | `apiJson` (GET) | `/api/trades?limit=0` | `loadJournal()` (boot, Trades tab, `syncKey`) |
| 8 | `mcx_dashboard.js:L1966` | `apiJson` (GET) | `/api/portfolio` | `loadJournal()` — **populates dead `availableVersionsCache`** |
| 9 | `mcx_dashboard.js:L2045` | `apiJson` (GET) | `/api/trade/${tradeId}` | `openTradeDrawer()` |
| 10 | `mcx_dashboard.js:L2406` | `apiJson` (GET) | `/api/portfolio${portQs}` | `loadPerformance()` (Analytics tab, Go/No-Go scope) |
| 11 | `mcx_dashboard.js:L2406` | `apiJson` (GET) | `/api/trades?limit=0` | `loadPerformance()` (re-fetches full trades history) |
| 12 | `mcx_dashboard.js:L2943` | `apiJson` (GET) | `/api/advisor${qs}` | `loadShadowLab()` (Shadow Lab tab, `syncKey`, lane pill) |
| 13 | `mcx_dashboard.js:L3100` | `apiJson` (POST) | `/api/experiments/graduate` | Action Plan card Graduate button |
| 14 | `mcx_dashboard.js:L3820` | `apiJson` (POST) | `/api/quant-brief/dismiss` | Quant Brief banner close / modal close |
| 15 | `mcx_dashboard.js:L3841` | `apiJson` (GET) | `/api/quant-brief${qs}` | `openQuantBriefModal()` |
| 16 | `mcx_dashboard.js:L3975` | `apiJson` (GET) | `/api/advisor${qs}` | `loadActionPlan()` (Action Plan tab, `syncKey`, lane pill) |
| 17 | `mcx_dashboard.js:L4118` | `apiJson` (GET) | `/api/gates${qs}` | `loadGates()` (Settings -> Skipped Setups) |
| 18 | `mcx_dashboard.js:L4330` | `apiJson` (POST) | `/api/params/preview` | `refreshFocusDiff()` (debounced 180ms in Focus Banner) |
| 19 | `mcx_dashboard.js:L4690` | `apiJson` (GET) | `/api/params` | `loadWorkbenchParams()` (Settings -> Parameters) |
| 20 | `mcx_dashboard.js:L4852` | `apiJson` (POST) | `/api/params/preview` | `#btnPreviewDiff` click |
| 21 | `mcx_dashboard.js:L4872` | `apiJson` (POST) | `/api/params/apply` | `saveParams(restart)` (`#btnSaveParams`, `#btnSaveRestart`, Focus save) |
| 22 | `mcx_dashboard.js:L4899` | `apiJson` (GET) | `/api/checkpoints` | `loadCheckpoints()` (Settings -> Ops, post-save) |
| 23 | `mcx_dashboard.js:L4925` | `apiJson` (POST) | `/api/checkpoints/rollback` | Rollback button `[data-rollback-id]` |
| 24 | `mcx_dashboard.js:L4945` | `apiJson` (GET) | `/api/logs` | `loadOpsLogs()` (Settings -> Ops, Refresh) |
| 25 | `mcx_dashboard.js:L4977` | `apiJson` (POST) | `/api/restart` | `triggerRestart()` (`#btnRestart`, `#btnBannerRestart`, Cmd+K) |
| 26 | `mcx_dashboard.js:L4993` | `apiJson` (POST) | `/api/positions/flatten_all` | `#btnFlattenAll` click |
| 27 | `mcx_dashboard.js:L5019` | `apiJson` (GET) | `/api/state` | `refreshOnce()` (boot, post-mutation, watchdog, transition timer) |
| 28 | `mcx_dashboard.js:L5060` | `EventSource` | `/api/stream` | `connectStream()` (persistent SSE stream) |

---

### 1.5 Complete Interactive DOM / UI Control Inventory (`C_ui`)

| Surface | Controls (`id` / selector) | Bound Handler (`mcx_dashboard.js`) | Action Type |
|---|---|---|---|
| **Topbar & Banners** | `#btnCmdPalette`, `#feedHealthAlertPill`, `#btnRestart`, `#btnFlattenAll`, `#btnBannerRestart`, `#filterAlertBanner`, `#quantBriefBanner`, `#btnQuantBriefBannerClose`, `#btnOpenQuantBrief` | L422, L4202, L4987, L4990, L4988, L3191, L3928, L3940, L3901 | Nav / Emergency Mutation / Modal |
| **Primary Navigation** | `.tab-btn[data-tab]` (6 tabs: `live`, `trades`, `analytics`, `shadow`, `actions`, `settings`) + Keyboard `1–6`, `Cmd+K`, `/`, `B`, `Esc` | L286, L449-477 | View Switching |
| **Tab 1: Live Desk** | `[data-lane-toggle]` (3 Pause/Resume buttons), `[data-flatten-id]` (per-position Flatten), `#orderLaneFilter .seg-btn`, `#orderTapeFilter .seg-btn`, `#btnRefreshOrders`, `[data-order-tid]` (row click), `[data-radar-sym]` (row click) | L943, L994, L1236, L1245, L5004, L1223, L1073 | Emergency Mutation / Local Filter / Drilldown |
| **Tab 2: Trades** | `#tradeRangePills .seg-btn`, `#fltFrom`, `#fltTo`, `#btnCloseCustomDate`, `#tradeQuickViews .chip-btn` (6), `#tradeDiagnosticViews .chip-btn` (6), `#tradeLanePills .seg-btn` (4), `#btnExportCsv`, `[data-clear-chip]`, `#btnResetJournal`, `#ledgerGranularityTabs .seg-btn`, `#btnLedgerPrev`, `#ledgerPeriodSelect`, `#btnLedgerNext`, `[data-ledger-key]`, `[data-inst-sym]` (11 cards), `#tradesTable th.sortable` (7 cols), `[data-trade-id]` | L1978, L1985, L1991, L1997, L2001, L2019, L1346, L1521, L2027, L1918, L1936, L1929, L1946, L1693, L1815, L2029, L1899 | Local Filter / Sort / CSV Export / Drawer |
| **Tab 3: Analytics** | `#gonogoToggle`, `#gonogoVersionFilter .seg-btn`, `[data-gonogo-lane]`, `#edgeLaneFilter .seg-btn`, `#edgeScopeFilter .seg-btn`, `#breakdownTabs .seg-btn` (6 dims), `[data-edge-key]`, `[data-edge-tid]` | L4192, L2484, L2434, L2464, L2474, L2454, L2386, L2394 | Collapse / Local Grouping / Drilldown |
| **Tab 4: Shadow Lab** | `#shadowLaneFilter .seg-btn`, `#shadowFilterModePills .seg-btn`, `#shadowGuideToggle`, `[data-exit-vid]`, `[data-shadow-focus-vid]`, `[data-filter-focus-fn]`, `[data-shadow-focus-filter]`, `[data-strat-tag]` | L2950, L2959, L4182, L2696, L2699, L2877, L2888, L2920 | Fetch / Local Filter / Deep-Link to Settings |
| **Tab 5: Action Plan** | `#actionUrgencyPills .seg-btn`, `#actionLaneFilter .seg-btn`, `[data-card-idx]` (Graduate POST or Settings/Analytics jump) | L3982, L3991, L3093 | Filter / Mutation (`graduate`) / Deep-Link |
| **Tab 6A: Settings Params** | `#settingsSubTabs .seg-btn`, `#btnPreviewDiff`, `#btnSaveParams`, `#btnSaveRestart`, `.wb-acc-toggle` (4), `[data-wb-scalar]`, `[data-wb-filter]`, `[data-wb-filter-profile]`, `[data-wb-profile]`, `[data-wb-target]`, `.wb-undo-btn`, `#wbCheckpointNote`, `#btnClearWbFocus`, `[data-focus-idx]`, `#btnFocusSave`, `#btnFocusSaveRestart` | L290, L4850, L4894, L4895, L4681, L4643, L4624, L4526, L4530, L4554, L4562 | Structural Config Mutation / Diff Preview |
| **Tab 6B: Skipped Setups** | `#gateDatePills .seg-btn`, `#gateStatusPills .seg-btn`, `#gateSearch`, `#gateFunnelScope .seg-btn`, `[data-gate-reason]`, `[data-gate-symbol]`, `#gateReasonFilterPill`, `#gateSymbolFilterPill` | L4132, L4151, L4167, L4159, L4079, L4106, L4168, L4175 | Fetch / Local Filter |
| **Tab 6C: Ops & Rollback** | `[data-rollback-id]`, `#btnRefreshOps` | L4916, L5005 | Structural Config Rollback / Fetch |
| **Overlays** | `#cmdBackdrop`, `#cmdInput`, `[data-cmd-idx]`, `#btnCloseDrawer`, `#drawerBackdrop`, `#quantBriefDateSelect`, `#btnToggleQuantForensics`, `#btnCopyQuantBrief`, `#btnCloseQuantBrief`, `#quantBriefBackdrop`, `[data-qb-jump]`, `[data-qb-action]` | L423, L426, L393, L2139, L2140, L3952, L3904, L3917, L3946, L3949, L3764, L3866 | Modal Navigation / Clipboard / Cross-Tab Filter |

---

### 1.6 Inventory of Frontend Calculations (`M_front` = 21 Formulas/Engines) vs. Backend Calculators (`M_back`)

#### Frontend Calculations (`M_front` in `mcx_dashboard.js`)

| ID | Symbol / Block (`mcx_dashboard.js`) | Domain Computation Executed in Browser |
|---|---|---|
| `MF-01` | `isLaneInWindow` (L501-517) | Parses `entry_window` string into integer `HHMM` and compares against `server_ts` or browser local `new Date()` |
| `MF-02` | `renderState` Feed Health Pill (L588-609) | Evaluates `staleSec >= 15`, `dropCnt > 0`, `fStateUp.includes("CIRCUIT")` to synthesize operational alert severity |
| `MF-03` | `renderState` Account Loss Cap (L612-617) | Re-derives `lossUsed = max(0, maxLoss - account_loss_remaining_rs)` and severity bands (`>= 75%`, `>= 40%`) |
| `MF-04` | `renderState` Hero Peak Giveback (L653-664) | Computes `heroGb = max(0, todayPeak - todayPnl)`, `heroGbPct = (heroGb / todayPeak) * 100`, threshold `>= 250 && >= 40%` |
| `MF-05` | `renderState` Margin Tightness (L672-688) | Computes `depPctNow = (depAmt / curCapAmt) * 100` and warning bands (`>= 88%`, `>= 75%`) |
| `MF-06` | `renderState` Open Unrealized Sums (L692-693) | Sums `unrealized_inr` across `open_positions` and `open_shadows` arrays |
| `MF-07` | `renderState` Open Risk at Stop (L708-717) | Computes `openRiskRs = sum(max(0, (entry_fill - current_opt_sl) * units + entry_charges_inr))` and compares `openRiskRs > lossRem` |
| `MF-08` | `renderState` Lane Window Countdown & Risk Pills (L765-808) | Computes `lossUsedPct`, `remMin = endMin - curMin` (using browser clock fallback), `<= 15m` warning, `>= 70%` cap warning, `consecLosses >= 2` |
| `MF-09` | `renderState` Lane KPI Fallback Aggregator (L823-896) | Full KPI recomputation from `lastOrdersCache` (`wins`, `losses`, `winTotalInr`, `lossTotalInr`, `maxDdInr`, `recoveryFactor`, `chargesInr`, `feeDragPct`, `avgWinInr`, `avgLossInr`, `payoffRatio`, `PF`, `WR`, `givebackInr`) |
| `MF-10` | `renderState` Radar "Armed" Synthesis (L1026-1053) | Re-classifies `gate_proximity` text and synthesizes `"Armed"` status from `ema_bias`/`vwap_bias` alignment + `adx14 >= 18 && er_13 >= 0.25` |
| `MF-11` | `renderOrders` Per-Trade R/MFE/Giveback/Capture (L1163-1195) | Computes `oneR`, `mfeInr`, `maeInr`, `gbR = max(0, mfeR - net_r)`, `gbInr = max(0, mfeR * oneR - gross_pnl)`, `capPct = clamp(0..100, net_r / mfeR * 100)` |
| `MF-12` | `calcGivebackInr` & `tradeGivebackInfo` (L1322-1359) | Duplicate per-trade & portfolio giveback (`mfeR * riskPts * qty - gross_pnl_inr`) and capture % calculator |
| `MF-13` | `matchesQuickView` & `filterTradesList` (L1361-1422) | Client-side trade classification (`GIVEBACK_05`, `GREEN_TO_RED`, `TIME_DEAD`, etc.) and full-ledger filtering over `allTradesCache` |
| `MF-14` | `renderJournalAccountingFromTrades` — 4-Card Summary (L1540-1599) | Full accounting engine over filtered trades: `gross`, `charges`, `net`, `wins`, `grossWins`, `winGross`, `grossLosses`, `sumR`, `maxDd`, `wr`, `expR`, `pf`, `avgFee`, `feeDrag` |
| `MF-15` | `renderJournalAccountingFromTrades` — Period Ledger (L1601-1641) | Daily/Weekly/Monthly grouping, cumulative `runNet`, running `dd`, `expR`, `pf`, `feeDrag`, `wr` |
| `MF-16` | `renderInstrumentCards` (L1703-1769) | Per-symbol (11 instruments) KPI aggregation (`net`, `wins`, `losses`, `wr`, `expR`, `avgCap`, `feeDrag`, `giveback`) + 3 client-side leak pills (`Fee Drag > 35%`, `Low Cap < 35%`, `3L Cold`) |
| `MF-17` | `renderFilteredTrades` Row Metrics (L1853-1878) | Third copy of per-trade `oneR`, `mfeInr`, `maeInr`, `gbR`, `gbInr`, `capPct` math |
| `MF-18` | `openTradeDrawer` & `renderEdgeDrilldownHtml` (L2053-2102, L2253-2264) | Computes `delta = vNet - actualNet`, `riskRs`, `capSub`, and fourth copy of `gbR`/`gbInr` |
| `MF-19` | `renderEdgeExplorer` & `buildEdgeGroups` (L2150-2385) | Full multi-dimensional analytics engine (`by_setup`, `by_exit`, `by_stage`, `by_outcome`, `by_hour`, `by_session`) computing `share`, `wr`, `pf`, `expR`, `avgPeak`, `avgCap`, `giveback`, and `Edge`/`Leak` signal pills (`n >= 5`, `pf >= 1.5`, `expR >= 0.15` / `<= -0.15`) |
| `MF-20` | `renderShadowLab` KPI Strip & Fallback Verdicts (L2510-2569, L2846-2860) | Aggregates `liveFilterSaved`, `shadowPromoteSaved`, `bestExit`, `bestStrat` (`n >= 10 && net > 0`), `liveExitTrackers`, plus fallback Promote/Demote filter verdict thresholds (`cnt < 10`, `net < 0`) |
| `MF-21` | `renderGateFunnelRows` Share % & `isFreezeActive` Fallback (L4065-4074, L4228-4238) | Re-computes gate funnel percentage shares from `items.reduce(...)` and local date string comparison `activeFreezeUntil >= currentServerDate()` |

#### Backend Metric Calculators (`M_back`)

| ID | Module & Symbol | Scope & Metrics Computed |
|---|---|---|
| `MB-01` | `dashboard/analytics.py:_compute_group_kpis` (L39-166) | Canonical group KPIs (`trades`, `wins`, `losses`, `win_rate_pct`, `gross_pnl_inr`, `charges_inr`, `net_pnl_inr`, `profit_factor`, `expectancy_r`, `fee_drag_pct` using `win_gross_pnl_inr`, `max_dd_inr`, `max_dd_pct`) |
| `MB-02` | `dashboard/paper_dashboard.py:_calc_trade_slice_stats` (L1364-1543) | Quant Brief slice KPIs (`profit_factor`, `fee_drag_pct`, `max_dd_pct_of_cap`, slippage stress test, `edge_ratio`, `downside_dev_inr`) |
| `MB-03` | `dashboard/paper_dashboard.py:_summarize_day` (L551-585) | Daily summary (`trades`, `wins`, `losses`, `win_rate_pct`, `net_pnl_inr`, `gross_pnl_inr`, `charges_inr`, `max_dd_inr`, `peak_pnl_inr`) |
| `MB-04` | `execution/risk_manager.py:lane_status` (L128-235) | Per-lane live KPIs (`day_pnl_inr`, `wins_today`, `losses_today`, `win_total_inr`, `loss_total_inr`, `charges_today_inr`, `fee_drag_pct`, `max_dd_inr`, `recovery_factor`, `giveback_inr`, `daily_loss_used_rs`) |
| `MB-05` | `dashboard/filter_governance.py:_summarize_rows` (L338-371) | Filter ghost KPIs (`trades`, `wins`, `losses`, `win_rate_pct`, `net_pnl_inr`, `avg_r`, `profit_factor`) |
| `MB-06` | `shadow/shadow_lab.py:_summarize_jsonl_by_tag` (L1057-1097) | Shadow Lab Pillars A & B KPIs (`trades`, `wins`, `win_rate_pct`, `net_pnl_inr`, `avg_r`, `profit_factor`) |
| `MB-07` | `daemon.py:_build_dashboard_state_unlocked` (L536-797) | Live capital pool, open positions, tickers, radar, `_compute_gate_proximity` (L503-534) |
| `MB-08` | `dashboard/paper_dashboard.py:_load_open_positions_from_file` (L313-434) | Disk-based open positions serializer (used by `_read_latest_orders` and standalone mode) |


---

## Section 2: BFS Backend-to-Glass Dataflow & Control Graph (`G_render` & `G_control`)

### 2.1 Read Path Directed Graph (`G_render`)

Every active UI data surface traced verbatim from canonical store through backend serializer, wire payload key, frontend parser, and DOM sink:

| Edge ID | Canonical State Store | Backend Serializer (`file:func:line`) | Transport & Wire Key | Frontend Parser (`mcx_dashboard.js`) | DOM Sink (`mcx_dashboard.html`) |
|---|---|---|---|---|---|
| `GR-01` | `MCXPaperDaemon` + `RiskManager` + `PositionManager` | `daemon.py:_build_dashboard_state_unlocked:L536-797` -> `paper_dashboard.py:_build_full_state:L2104-2197` | `SSE /api/stream` (1.5s) & `GET /api/state` -> `capital.*`, `ws_connected`, `feed_state`, `feed_diagnostics`, `dropped_ticks`, `tickers[]`, `code_freeze_until`, `freeze_active`, `code_changed`, `filter_alerts[]`, `quant_brief` | `renderState` (L519-736) | `#versionBadge`, `#clockText`, `#sessionPhasePill`, `#feedPill`, `#feedHealthAlertPill`, `#lossCapPill`, `#tickerStrip`, `#kpiCapital`, `#kpiTodayPnl`, `#kpiTodaySub`, `#kpiTodayDd`, `#kpiMonthStart`, `#kpiMargin`, `#kpiOpenPnl`, `#kpiLossBuf`, `#kpiPoolSplit`, `#codeChangedBanner`, `#filterAlertBanner`, `#quantBriefBanner` |
| `GR-02` | `RiskManager.lanes` + `PositionManager` | `risk_manager.py:lane_status:L128-235` -> `daemon.py:L670-680` -> `paper_dashboard.py:_build_full_state:L2104-2197` | `SSE /api/stream` -> `lane_status.{MCX_CRUDE, MCX_NATGAS, NSE_STOCKS}` | `renderState` (L738-941) (**with client fallback to `lastOrdersCache` at L823-861**) | `#laneCardsGrid` (3 cards) |
| `GR-03` | `PositionManager.positions` (RAM) | `daemon.py:_build_dashboard_state_unlocked:L539-581` -> `paper_dashboard.py:_build_full_state:L2104-2197` | `SSE /api/stream` -> `open_positions[]` | `renderState` (L690-722, L961-992) | `#openPosBody`, `#openPosBadge`, `#badgeLive`, `#kpiOpenCount`, `#kpiOpenPnl`, `#kpiLossBufSub` |
| `GR-04` | `MarketDataEngine.snapshots` + `StrategyEngine` | `daemon.py:_compute_gate_proximity:L503-534` -> `daemon.py:L682-730` | `SSE /api/stream` -> `radar[]` | `renderState` (L1014-1071) (**synthesizes client `"Armed"` pill at L1035-1053**) | `#radarBody`, `#radarCountPill` |
| `GR-05` | `ShadowLab.open_shadows` (RAM/disk) | `daemon.py:L583-615` -> `paper_dashboard.py:_build_full_state:L2104-2197` | `SSE /api/stream` -> `open_shadows[]` | `renderState` (L691-704, L733-735, L1080-1106) | `#openShadowsBody`, `#openShadowsPill`, `#badgeShadow`, `#kpiOpenSub` |
| `GR-06` | `reports/orders_YYYY-MM-DD.jsonl` + `reports/open_positions.json` (**disk, NOT RAM!**) | `paper_dashboard.py:_read_latest_orders:L176-296` -> `_load_open_positions_from_file:L313-434` | `GET /api/orders` -> `[]` (array of consolidated order/trade rows) | `loadOrders` (L1228) -> `renderOrders` (L1126-1226) | `#ordersBody` (Tab 1 Today's Trades) |
| `GR-07` | `reports/trades.jsonl` | `paper_dashboard.py:api_trades:L2327-2338` | `GET /api/trades?limit=0` -> `[]` (full unfiltered history) | `loadJournal` (L1958) -> `renderFilteredTrades` (L1825-1902), `renderJournalAccountingFromTrades` (L1540-1701), `renderInstrumentCards` (L1703-1823), `renderEdgeExplorer` (L2305-2400) | `#journalSummaryGrid`, `#sessionEquityBody`, `#instrumentCardsGrid`, `#journalBody`, `#breakdownBody` |
| `GR-08` | `reports/trades.jsonl` + `reports/shadow_trades.jsonl` | `paper_dashboard.py:api_trade_detail:L2341-2350` | `GET /api/trade/<trade_id>` -> `{trade, shadow_variants}` | `openTradeDrawer` (L2043-2133) | `#tradeDrawer` (`#drawerTitle`, `#drawerSub`, `#drawerBody`) |
| `GR-09` | `reports/trades.jsonl` | `analytics.py:compute_portfolio_analytics` -> `paper_dashboard.py:api_portfolio:L2389-2402` | `GET /api/portfolio[?version=...]` -> `{go_no_go[], available_versions[], current_version}` | `loadPerformance` (L2402-2452) & `loadJournal` (L1966, **dead read**) | `#gonogoBody` |
| `GR-10` | `reports/trades.jsonl`, `shadow_*.jsonl`, `filter_experiments.json` | `analytics.py` + `filter_governance.py:evaluate_filter_governance:L458-1072` -> `paper_dashboard.py:api_advisor:L2405-2438` | `GET /api/advisor[?lane=...]` -> `{cards[], pillar_a, pillar_b, pillar_c, exit_variant_meta, filter_action, filter_governance, filter_alerts}` | `loadShadowLab` (L2940) -> `renderShadowLab` (L2496-2938); `loadActionPlan` (L3972) -> `renderActionPlan` (L2971-3123) | `#shadowKpiGrid`, `#pillarCBody`, `#pillarBBody`, `#pillarABody`, `#advisorCardsGrid`, `#badgeActions`, `#filterAlertBanner` |
| `GR-11` | `reports/decisions_YYYY-MM-DD.jsonl` | `analytics.py:compute_gate_funnel` -> `paper_dashboard.py:api_gates:L2441-2455` | `GET /api/gates[?date=...]` -> `{available_dates, decisions, total_decisions, funnel}` | `loadGates` (L4116-4149) -> `renderGateFunnelRows`, `renderSymbolBlockRows`, `renderGateDecisions` | `#gateDatePills`, `#gateFunnelBody`, `#symbolBlockBody`, `#gateLogBody`, `#gateTotalPill` |
| `GR-12` | `trading_params.py` + `reports/filter_experiments.json` | `paper_dashboard.py:api_params_get:L2458-2459` | `GET /api/params` -> `{scalars, filter_action, filter_action_by_profile, profiles, symbol_hard_target_pts, code_freeze_until, experiments}` | `loadWorkbenchParams` (L4688-4810) | `#wbScalarsGrid`, `#wbFiltersGrid`, `#wbProfilesGrid`, `#wbTargetsGrid`, `#wbFreezeBanner` |
| `GR-13` | `reports/checkpoints.jsonl` + `daemon_alerts.jsonl` + `~/Library/Logs/mcx-desk/mcx_daemon.log` | `paper_dashboard.py:api_checkpoints:L2595`, `api_logs:L2671` | `GET /api/checkpoints`, `GET /api/logs` | `loadCheckpoints` (L4897), `loadOpsLogs` (L4943) | `#checkpointsBody`, `#opsAlertsBox`, `#opsLogBox`, `#telemetryGrid` |
| `GR-14` | `reports/quant_briefs/*.md` + `reports/trades.jsonl` + `shadow_trades.jsonl` | `paper_dashboard.py:_build_quant_brief_insights:L1634-1985` -> `api_quant_brief:L2758` | `GET /api/quant-brief[?date=...]` -> `{date, title, markdown, insights, available_dates, version_key}` | `openQuantBriefModal` (L3828-3891) -> `renderQuantExecutiveHeader`, `renderQuantMarkdown` | `#quantBriefModal` (`#quantBriefBody`, `#quantBriefNav`, `#quantBriefDateSelect`) |

---

### 2.2 Write / Mutation Path Directed Graph (`G_control`)

All 9 state-mutating paths traced verbatim from DOM trigger to backend lock/validation gate and state mutation:

| Edge ID | DOM Trigger (`mcx_dashboard.html` / `js`) | Payload Builder & Client Gate | Backend Route (`paper_dashboard.py`) | Lock & Validation Gate | Authoritative State Mutation |
|---|---|---|---|---|---|
| `GC-01` | `#btnRestart`, `#btnBannerRestart`, Cmd+K (`mcx_dashboard.js:L4974-4988`) | `window.confirm(...)`; no body; header `X-Titanium-Token` | `POST /api/restart` (`api_restart:L2270-2282`) | `_check_csrf` only (**no freeze check — emergency op**) | `daemon.py:request_restart:L799-838` (graceful shutdown / `os.execv` or LaunchAgent respawn) |
| `GC-02` | `[data-lane-toggle]` on Lane Card (`mcx_dashboard.js:L943-959`) | `{lane, paused}` (**no confirm dialog**) | `POST /api/lane/pause` (`api_lane_pause:L2285-2295`) | `_check_csrf` + valid lane check | `daemon.py:toggle_lane_pause:L334-342` -> `RiskManager.set_lane_paused()` |
| `GC-03` | `[data-flatten-id]` on Open Positions (`mcx_dashboard.js:L994-1011`) | `window.confirm(...)`; `{trade_id}` | `POST /api/position/flatten` (`api_position_flatten:L2298-2308`) | `_check_csrf` + `trade_id` presence | `daemon.py:manual_flatten_position:L344-357` -> `PositionManager.manual_close()` |
| `GC-04` | `#btnFlattenAll` (`mcx_dashboard.js:L4990-5002`) | `window.confirm(...)`; empty body | `POST /api/positions/flatten_all` (`api_positions_flatten_all:L2311-2320`) | `_check_csrf` only (**emergency override**) | `daemon.py:manual_flatten_all:L359-373` -> closes all open positions at current bid |
| `GC-05` | `#btnPreviewDiff` (L4850), `refreshFocusDiff` (L4330) | `collectWorkbenchPayload()` (L4812-4848) | `POST /api/params/preview` (`api_params_preview:L2462-2481`) | `_check_csrf` + AST dry-run (**read-only diff; no freeze gate**) | None (returns unified diff string) |
| `GC-06` | `#btnSaveParams`, `#btnSaveRestart`, `#btnFocusSave`, `#btnFocusSaveRestart` (`mcx_dashboard.js:L4864-4895, L4554-4569`) | `isFreezeActive()` client check + `collectWorkbenchPayload()` + `{restart}` (**NO confirm dialog, NO diff-preview-required gate**) | `POST /api/params/apply` (`api_params_apply:L2490-2575`) | `_check_csrf` -> `CODE_FREEZE_UNTIL` (HTTP 423) -> `check_experiment_lock` (HTTP 409) -> AST syntax/bounds validation | Atomic write to `trading_params.py` + backup in `checkpoints/params_history/` + `checkpoints.jsonl` append + `cfg.reload_params()` + optional `restart_cb()` |
| `GC-07` | `[data-card-idx]` when `card.can_graduate` (`mcx_dashboard.js:L3093-3112`) | `{experiment_id}` (**NO confirm dialog, NO freeze check**) | `POST /api/experiments/graduate` (`api_experiments_graduate:L2578-2592`) | `_check_csrf` only (**BYPASSES `CODE_FREEZE_UNTIL`!**) | `filter_governance.py:graduate_experiment:L310-335` -> mutates `reports/filter_experiments.json` |
| `GC-08` | `[data-rollback-id]` (`mcx_dashboard.js:L4916-4939`) | `isFreezeActive()` + `window.confirm(...)`; `{id}` | `POST /api/checkpoints/rollback` (`api_checkpoints_rollback:L2599-2668`) | `_check_csrf` -> `CODE_FREEZE_UNTIL` (HTTP 423) -> checkpoint file exists + AST parse | Overwrites `trading_params.py` from backup + `cfg.reload_params()` |
| `GC-09` | `#btnQuantBriefBannerClose`, `#btnCloseQuantBrief`, `#quantBriefBackdrop`, `Esc` (`mcx_dashboard.js:L3809-3826`) | `{version_key}` + **optimistic `localStorage` write & DOM hide BEFORE POST resolves** | `POST /api/quant-brief/dismiss` (`api_quant_brief_dismiss:L2765-2778`) | `_check_csrf` | Updates `reports/quant_briefs/.read_state.json` |

---

### 2.3 Set-Difference & Orphan Ledger

#### A. Orphaned Backend Routes (`E_back \ E_front` = 12 Routes)

| # | Route (`paper_dashboard.py`) | Handler | Status / Reachability |
|---|---|---|---|
| 1 | `GET /health` (L2208) | `health` | Active ops probe called by `ops/start_detached.sh` (**Retain — Partition A**) |
| 2 | `GET /api/day` (L2372) | `api_day` | Zero frontend callers; superseded by `/api/trades` + `/api/state` (**Dead — Partition D**) |
| 3 | `GET /api/shadow` (L2689) | `api_shadow` | Zero frontend callers; superseded by `/api/advisor` (**Dead — Partition D**) |
| 4 | `GET /api/shadow/exit-trades` (L2693) | `api_shadow_exit_trades` | Zero frontend callers (**Dead — Partition D**) |
| 5 | `GET /api/shadow/ghost-trades` (L2699) | `api_shadow_ghost_trades` | Zero frontend callers (**Dead — Partition D**) |
| 6 | `GET /api/shadow/strategy-trades` (L2705) | `api_shadow_strategy_trades` | Zero frontend callers (**Dead — Partition D**) |
| 7 | `GET /api/shadow/strategies` (L2711) | `api_shadow_strategies` | Zero frontend callers; superseded by `/api/advisor` (**Dead — Partition D**) |
| 8 | `GET /api/shadow/ghosts` (L2716) | `api_shadow_ghosts` | Zero frontend callers; superseded by `/api/advisor` (**Dead — Partition D**) |
| 9 | `GET /api/shadow/sessions` (L2721) | `api_shadow_sessions` | Zero frontend callers (**Dead — Partition D**) |
| 10 | `GET /api/decisions` (L2726) | `api_decisions` | Zero frontend callers; superseded by `/api/gates` (**Dead — Partition D**) |
| 11 | `GET /api/performance` (L2730) | `api_performance` | Zero frontend callers; superseded by `/api/portfolio` (**Dead — Partition D**) |
| 12 | `GET /api/config` (L2734) | `api_config` | Zero frontend callers; superseded by `/api/params` (**Dead — Partition D**) |

#### B. Dead Frontend Selectors, Variables, HTML IDs & CSS Classes

- **Broken / Ghost JS Selectors (2):**
  1. `#actionLanePills` (`mcx_dashboard.js:L3176`) — `jumpToFilterCard()` queries `#actionLanePills .seg-btn`, which does **not exist** in `mcx_dashboard.html` (actual ID is `#actionLaneFilter` at `mcx_dashboard.html:L738`). Clicking the Filter Alert Banner while filtered to a specific lane silently fails to reset the active lane pill UI.
  2. `#tradeVersionPills` (`mcx_dashboard.js:L1442`) — `syncTradeFilterUI()` queries a removed DOM container; zero elements match.
- **Dead JS State & Unreachable Code Branches (7):**
  1. `availableVersionsCache` (`mcx_dashboard.js:L136, L1968`) — populated via an unnecessary `GET /api/portfolio` call inside `loadJournal()`, never read anywhere.
  2. `cachedBreakdowns` (`mcx_dashboard.js:L165`) — declared, never assigned or read.
  3. `escHtml` (`mcx_dashboard.js:L13`) — unused alias for `esc`.
  4. Unreachable date presets `YESTERDAY`, `THIS_WEEK`, `THIS_MONTH` (`mcx_dashboard.js:L1262-1275, L1482`) — zero buttons or Cmd+K commands emit these values.
  5. Unreachable quick-view `V4` (`mcx_dashboard.js:L356, L1380, L1397, L2013`) and stale comments `BIG_WIN`, `FULL_STOP` (L144).
  6. Dead token entries in `QB_HUMAN_TOKENS` (`mcx_dashboard.js:L3255-3259`): `V1_LOOSE_TRAIL`, `V2_WIDE_RUNNER`, `V3_BREAKEVEN_LOCK`, `V4_FIXED_2R`, `V5_NO_TRAIL_EOD` (all purged from `trading_params.py:441-444`).
  7. Unused HTML IDs with zero JS/CSS bindings (4): `#filterAlertCta` (`html:L73`), `#filterAlertDot` (`html:L70`), `#instrumentCardsSection` (`html:L405`), `#ledgerPeriodNav` (`html:L369`).
- **Unused CSS Classes (15) + Duplicate Rule (1):**
  - Unused classes in `mcx_dashboard.css`: `.advisor-head-right` (L624), `.callout-amber` (L2786), `.callout-green` (L2784), `.callout-red` (L2785), `.filter-bar` (L544), `.filter-group` (L551, L557), `.info` (L469), `.kbd-in-input` (L874, L1069), `.kbd-subtle` (L874, L888, L896), `.qb-callout-head` (L2787), `.qb-callout-kicker` (L2794), `.qb-callout-lead` (L2800), `.qb-deep-summary-left` (L2856), `.qb-status-left` (L2766), `.qb-status-right` (L2767).
  - Duplicate selector: `.advisor-grid` declared at `mcx_dashboard.css:L284` (`repeat(3, ...)`) and unconditionally overridden at `L630` (`repeat(2, ...)`).

---

### 2.4 Redundant Transport Collisions

| # | Collision Pattern | Participating Endpoints / Timers | Impact / Waste |
|---|---|---|---|
| `TC-01` | **Double `/api/advisor` storm on every `advisor_sync_key` tick** | `renderState` (`mcx_dashboard.js:L554-555`) fires **both** `loadActionPlan(true)` (`GET /api/advisor`) **and** `loadShadowLab(true)` (`GET /api/advisor`) concurrently on every trade close/shadow update, even when neither tab is active and when both have `lane=""` (identical URL!). | 2x identical heavy backend file scans (`trades.jsonl` + `shadow_*.jsonl` + `evaluate_filter_governance()`) per event; plus `saveParams()` (L4886-4887) and rollback (L4932-4933) fire both again! |
| `TC-02` | **Unconditional `/api/portfolio` fetch inside `loadJournal()`** | `mcx_dashboard.js:L1966` fetches `GET /api/portfolio` alongside `/api/trades?limit=0` on page boot and every Trades tab refresh solely to assign dead `availableVersionsCache`. | Full historical portfolio analytics recomputation discarded immediately on every boot and trade close. |
| `TC-03` | **Redundant `/api/trades?limit=0` full-ledger re-fetch on Analytics tab** | `loadPerformance()` (`mcx_dashboard.js:L2406`) re-fetches `/api/trades?limit=0` even when `allTradesCache` was already hydrated by `loadJournal(true)` at boot (L5096). | Unbounded O(N) JSON transfer repeated across tabs. |
| `TC-04` | **SSE `/api/stream` + 2.5s `transitionSyncTimer` `/api/state` collision** | While `!ws_connected` during market hours, `connectStream()` keeps `/api/stream` open (pushing every 1.5s) while `ensureTransitionSync()` (`mcx_dashboard.js:L5028-5039`) simultaneously polls `GET /api/state` every 2.5s. | Concurrent duplicate full-state fetches on the same `_state_cache`. |
| `TC-05` | **Open positions split across RAM (`SSE /api/stream`) vs. Disk (`GET /api/orders`)** | Tab 1 Open Positions reads `st.open_positions` from live RAM (`daemon.py:L539-581`), while Tab 1 Today's Trades reads `GET /api/orders` -> `_read_latest_orders` -> `_load_open_positions_from_file` (`paper_dashboard.py:L187, L313-434`). | Live RAM vs. disk race + silent drop bug (see `MC-05` below). |

---

### 2.5 Multi-Source Formula Collisions (Multi-Writer Metric Divergence)

| Collision ID | Conceptual Metric | Writer 1 (Source A) | Writer 2 / 3 / 4 (Source B+) | Verified Mathematical Divergence |
|---|---|---|---|---|
| `MC-01` | **Fee Drag % (`fee_drag_pct`)** | `execution/risk_manager.py:lane_status:L141` (`charges / win_total_inr` — denominator is **NET** winning trades) | `dashboard/analytics.py:_compute_group_kpis:L127`, `paper_dashboard.py:_calc_trade_slice_stats:L1491`, `mcx_dashboard.js:L860, L1582, L1637, L1749` (`charges / win_gross_pnl_inr` — denominator is **GROSS** winning trades) | Live Lane Card (`risk_manager.py`) reports systematically **higher** `fee_drag_pct` than Trades Tab, Period Ledger, Go/No-Go, and Quant Brief for the exact same winning trades (and when `mcx_dashboard.js:L860` fallback triggers, it switches formulas mid-session!). |
| `MC-02` | **Per-Trade Giveback (₹) vs. Giveback (R) & Capture %** | `mcx_dashboard.js:L1184-1192` (`renderOrders`), `L1322-1358` (`calcGivebackInr`/`tradeGivebackInfo`), `L1867-1875` (`renderFilteredTrades`), `L2257-2258` (`renderEdgeDrilldownHtml`) | `dashboard/paper_dashboard.py:_calc_trade_slice_stats:L1498-1510` | **4 separate JS copies** compute `gbR = mfeR - net_r` (NET of fees) right above `gbInr = mfeR * oneR - gross_pnl_inr` (GROSS of fees!). Thus a trade that exited at exact peak (`gross_pnl == mfeR * oneR`) shows `gbInr = ₹0` while simultaneously showing `gbR = -0.15R` due to brokerage/taxes! |
| `MC-03` | **Max Drawdown % of Capital (`max_dd_pct_of_cap`)** | `dashboard/paper_dashboard.py:_calc_trade_slice_stats:L1492` (`max_dd / cfg.compute_account_max_daily_loss_rs()` — divides by **₹9,000 daily loss cap**) | `dashboard/analytics.py:_compute_group_kpis:L134` (`max_dd / base_capital` — divides by **₹1,50,000 capital**) | Quant Brief labels `"% cap"` using daily loss limit (₹9,000), while Analytics divides by account equity (₹1,50,000) — a **16.67x** magnitude discrepancy for the same ₹ drawdown. |
| `MC-04` | **Radar Entry Readiness (`gate_proximity` vs. `"Armed"`)** | `daemon.py:_compute_gate_proximity:L526-529` (still flags purged `LOW_EFFICIENCY` `"Choppy flow"` & `VWAP_EXTENDED` `"Extended from VWAP"`) | `mcx_dashboard.js:L1035-1053` (overrides backend string with `"Armed"` if `adx14 >= 18 && er_13 >= 0.25`) vs. `strategy/strategy_engine.py:L349` (purged both `LOW_EFFICIENCY` and `VWAP_EXTENDED`!) | Both backend radar telemetry and frontend `"Armed"` badge gate on `er_13` / `max_vwap_ext_atr` rules that the actual execution engine **no longer enforces**. |
| `MC-05` | **Open Position Serialization & `dead_trade_near` Crash** | `daemon.py:_build_dashboard_state_unlocked:L539-581` (does NOT emit `dead_trade_near` or `cur_locked_net_inr`) | `paper_dashboard.py:_load_open_positions_from_file:L415` (accesses nonexistent `cfg.PROFILES[prof_key].dead_trade_min_mfe_r` inside `try...except Exception: continue`) | Live SSE never lights up the `"Dead Trade 1b"` or `"Risk-Free"` pills (`mcx_dashboard.js:L973-975`), while `/api/orders` **silently drops** any open position approaching `dead_trade_max_bars - 1` due to `AttributeError` swallowed at `paper_dashboard.py:L432`! |
| `MC-06` | **Profit Factor & Expectancy / Win-Rate Aggregators (7 Writers)** | `analytics.py:L39-166`, `paper_dashboard.py:L1364-1543`, `paper_dashboard.py:L551-585`, `risk_manager.py:L128-235`, `filter_governance.py:L338-371`, `shadow_lab.py:L1057-1097` | `mcx_dashboard.js:L823-896`, `L1540-1641`, `L1703-1769`, `L2318-2385` | Breakeven (`net_pnl == 0`) handling diverges: `mcx_dashboard.js:L1568` & `L1620` count `n == 0` as a **loss**, `mcx_dashboard.js:L2338-2343` (`renderEdgeExplorer`) ignores `n == 0` in `grossLosses`, and `profit_factor` infinity sentinel varies (`99.0` vs `999.0` vs `None`). |
| `MC-07` | **Quant Brief V5 Regime Divergence vs. Purged Shadow Variants** | `paper_dashboard.py:_build_quant_brief_insights:L1772-1799` & `mcx_dashboard.js:L3612-3617` (renders `"V5 No-Trail"` delta) | `trading_params.py:L441-444` (`SHADOW_VARIANTS` only defines `V0_BASELINE` and `V1_CLASSIC_3RUNG`) | Quant Brief Card 4 perpetually queries a purged variant (`V5_NO_TRAIL_EOD`) and either displays stale historical data or `"Collecting paired V5 vs Active exit replays"` indefinitely. |


---

## Section 3: Formal Authority Falsification & Deterministic 4-Partition Triage

### 3.1 Formal Invariant Evaluation Summary (`U1–U4`)

Every node across `G_render` (14 edges), `G_control` (9 edges), `E_back` (35 routes), `M_front` (21 client calculation blocks), and `M_back` (8 backend calculators) was verified line-by-line via Phase 3.1 caller & reachability tracing against four formal invariants:

- **Invariant U1 (Dumb-Glass / Zero Client Math):** **VIOLATED** across **21** client-side calculation blocks (`MF-01` through `MF-21`, totaling ~780 lines of domain arithmetic, KPI aggregation, risk calculation, and status thresholding inside `mcx_dashboard.js`).
- **Invariant U2 (Single-Canonical-Render / Zero Metric Drift):** **VIOLATED** across **7** multi-writer formula collisions (`MC-01` through `MC-07`), including live `fee_drag_pct` net-vs-gross denominator drift, 4x duplicated mixed-basis giveback (`gbR` net vs `gbInr` gross), 16.67x `max_dd_pct_of_cap` denominator drift, purged-filter `"Armed"` radar drift, and the `dead_trade_min_mfe_r` silent position-drop bug.
- **Invariant U3 (Mutation Safety & Anti-Overfitting Gate):** **VIOLATED** on **4** control paths:
  1. `GC-07` (`POST /api/experiments/graduate`, `paper_dashboard.py:L2578-2592`) completely **bypasses `CODE_FREEZE_UNTIL`** (`2026-12-26`) and has **no confirmation dialog** in `mcx_dashboard.js:L3097-3112`.
  2. `GC-06` (`POST /api/params/apply`, `mcx_dashboard.js:L4864-4895`) allows direct live writes to `trading_params.py` **without requiring a diff preview**, **without a confirmation modal**, and **without an open-positions safety lockout** (an operator can mutate `opt_sl_pct` or `max_daily_loss_rs` while positions are live in RAM).
  3. `GC-06` Focus Mode (`applyWorkbenchFocus`, `mcx_dashboard.js:L4448-4459`) silently **auto-mutates underlying form inputs** to `ch.proposed_value` on arrival from Action Plan/Shadow Lab so a single accidental click on `Save & Reload` commits unreviewed parameter changes.
  4. `GC-02` (`POST /api/lane/pause`, `mcx_dashboard.js:L943-959`) executes with zero confirmation and zero in-flight button disable, allowing accidental double-toggle races.
- **Invariant U4 (Optimistic / Stale UI Prevention):** **VIOLATED** on **5** state-reconciliation paths:
  1. `GC-09` (`dismissQuantBrief`, `mcx_dashboard.js:L3809-3826`) optimistically writes `localStorage`, hides `#quantBriefBanner`, and mutates `activeQuantBrief.unread = false` **before** `POST /api/quant-brief/dismiss` completes — and silently swallows POST failures (`catch (_) {}`), creating permanent client-vs-server divergence.
  2. `GC-06` (`saveParams`, `mcx_dashboard.js:L4884-4888`) and `GC-08` (`rollback`, `L4931-4934`) fire 4–5 unawaited async reloads (`loadWorkbenchParams()`, `loadCheckpoints()`, `loadActionPlan(true)`, `loadShadowLab(true)`, `refreshOnce()`) in parallel with `restart=true` (when the server is actively shutting down via `os.execv`), causing transient stale/failed UI states.
  3. `GR-02` (`mcx_dashboard.js:L823-861`) falls back to stale `lastOrdersCache` to synthesize lane KPIs whenever any field on `lane_status[lk]` is `null`/`undefined`.
  4. `GR-06` (`GET /api/orders` -> `paper_dashboard.py:_read_latest_orders:L187` -> `_load_open_positions_from_file:L313-434`) reads open positions from disk JSON rather than live RAM `state_provider()`, creating RAM-vs-disk staleness and silent drops when `dead_trade_min_mfe_r` throws `AttributeError`.
  5. `GR-01` (`renderState`, `mcx_dashboard.js:L554-560`) refreshes `loadOrders`/`loadJournal`/`loadPerformance` only on `advisor_sync_key` change and only if that tab is currently active, while `allTradesCache` is cached indefinitely on tab switch (`if (!force && allTradesCache.length) return;` at `L1959`) — so switching to Tab 2 after a trade closes while on Tab 1 shows stale trades unless `advisor_sync_key` fired while Tab 2 was active!

---

### 3.2 Exhaustive Mutually Exclusive 4-Partition Ledger

Every discovered backend route (`35`), frontend calculation (`21`), backend calculator (`8`), and UI surface/control group is assigned to **exactly one** partition below.

---

#### PARTITION A — AUTHORITATIVE REAL-TIME & EMERGENCY SURFACE (Retain & Harden)

High-signal observability surfaces, ops probes, and explicit human-in-the-loop emergency overrides that belong on the operator desk (preserving Flask + Jinja2 + SSE + vanilla JS/CSS dark obsidian theme).

| Item ID | Surface / Endpoint / Control | Verified Source Trace (`file:symbol:L#-L#`) | Hardening Required |
|---|---|---|---|
| `PA-01` | HTML Shell & CSRF Bootstrap (`GET /`) | `paper_dashboard.py:index:L2199-2206`; `mcx_dashboard.html:L1-1056`; `mcx_dashboard.js:refreshCsrfToken:L183-206` | Retain; remove dead IDs/CSS listed in Partition D. |
| `PA-02` | Ops Liveness Probe (`GET /health`) | `paper_dashboard.py:health:L2208-2224`; `ops/start_detached.sh` | Retain untouched for LaunchAgent/watchdog health checks. |
| `PA-03` | Primary SSE Push Stream (`GET /api/stream`) & Snapshot Fallback (`GET /api/state`) | `paper_dashboard.py:api_stream:L2230-2267`, `api_state:L2226-2228`; `mcx_dashboard.js:connectStream:L5056-5077` | Retain; expand payload with canonical pre-computed fields (Section 4.1) and remove redundant 2.5s `transitionSyncTimer` poll (`PD-14`). |
| `PA-04` | Emergency Flatten All (`POST /api/positions/flatten_all` + `#btnFlattenAll`) | `paper_dashboard.py:api_positions_flatten_all:L2310-2320`; `daemon.py:manual_flatten_all:L359-373`; `mcx_dashboard.js:L4990-5002` | Retain; add in-flight button disable + reconcile strictly from next SSE/state snapshot (`U4`). |
| `PA-05` | Single-Position Emergency Flatten (`POST /api/position/flatten` + `[data-flatten-id]`) | `paper_dashboard.py:api_position_flatten:L2297-2308`; `daemon.py:manual_flatten_position:L344-357`; `mcx_dashboard.js:L994-1011` | Retain; disable row button while in-flight until SSE removes `trade_id`. |
| `PA-06` | Emergency Daemon Restart (`POST /api/restart` + `#btnRestart`, `#btnBannerRestart`) | `paper_dashboard.py:api_restart:L2269-2282`; `daemon.py:request_restart:L799-838`; `mcx_dashboard.js:triggerRestart:L4974-4988` | Retain; show reconnecting state until `boot_ts` changes. |
| `PA-07` | Live Open Paper Positions Table (`#openPosBody`) | `daemon.py:_build_dashboard_state_unlocked:L539-581`; `mcx_dashboard.js:L961-992` | Retain; emit missing `dead_trade_near` (fixed constant `cfg.DEAD_TRADE_MAX_PEAK_R`) and `cur_locked_net_inr` from RAM serializer. |
| `PA-08` | Live Today's Trades Tape (`GET /api/orders` + `#ordersBody`) | `paper_dashboard.py:api_orders:L2322-2324`, `_read_latest_orders:L176-296`; `mcx_dashboard.js:renderOrders:L1126-1226` | Retain; source open rows from live `state_provider()` instead of broken `_load_open_positions_from_file`, and read pre-computed giveback/capture fields. |
| `PA-09` | Trade Breakdown Forensics Drawer (`GET /api/trade/<trade_id>` + `#tradeDrawer`) | `paper_dashboard.py:api_trade_detail:L2340-2350`; `mcx_dashboard.js:openTradeDrawer:L2043-2133` | Retain; render backend pre-computed `delta_vs_actual_inr`, `position_1r_inr`, `capture_pct`. |
| `PA-10` | Filtered CSV Export (`GET /api/trades.csv` + `#btnExportCsv`) | `paper_dashboard.py:api_trades_csv:L2352-2370`; `mcx_dashboard.js:updateCsvExportHref:L1336-1347` | Retain; pass all active filter params (`symbol`, `qview`) cleanly. |
| `PA-11` | System Health & Daemon Logs (`GET /api/logs`, `GET /api/checkpoints`, `#telemetryGrid`, `#opsAlertsBox`, `#opsLogBox`) | `paper_dashboard.py:api_logs:L2670-2686`, `api_checkpoints:L2594-2596`; `mcx_dashboard.js:loadOpsLogs:L4943-4969` | Retain. |
| `PA-12` | Skipped Setups Decision Audit Trail (`GET /api/gates`, `#sub-skipped`) | `paper_dashboard.py:api_gates:L2440-2455`; `mcx_dashboard.js:loadGates:L4116-4149` | Retain; read backend `share_pct` directly instead of client recomputation. |
| `PA-13` | Nightly Quant Brief Reader (`GET /api/quant-brief`, `POST /api/quant-brief/dismiss`, `#quantBriefModal`) | `paper_dashboard.py:api_quant_brief:L2757-2778`; `mcx_dashboard.js:openQuantBriefModal:L3828-3956` | Retain; remove optimistic `localStorage` hide before POST 200 (`U4`) and replace purged `V5_NO_TRAIL_EOD` with active `V1_CLASSIC_3RUNG` (`MC-07`). |
| `PA-14` | Global Command Palette (`Cmd+K`, `#cmdBackdrop`) & Keyboard Navigation (`1–6`, `/`, `B`, `Esc`) | `mcx_dashboard.html:L1000-1014`; `mcx_dashboard.js:L297-477` | Retain; remove dead `V4` preset reference (`L356`). |
| `PA-15` | Parameter Read & Unified Diff Preview (`GET /api/params`, `POST /api/params/preview`) | `paper_dashboard.py:api_params_get:L2457-2481`; `mcx_dashboard.js:loadWorkbenchParams:L4688-4810` | Retain; make `preview` return a signed `preview_hash` required by `apply` (Partition C). |

---

#### PARTITION B — BACKEND SSOT MIGRATION (Violates `U1` or `U2`)

Every client-side calculation in `M_front` (`MF-01`–`MF-21`) and duplicated backend calculator in `M_back` (`MC-01`–`MC-07`), with concrete falsifying divergence inputs (`S_0 -> S_drift`), exact frontend lines to delete, and the canonical backend wire key that replaces them.

| Item ID | Violated Invariant | Frontend Lines to Delete / Backend Duplication | Falsifying Divergence Proof (`S_0 -> S_drift`) | Canonical Backend SSOT Wire Key |
|---|---|---|---|---|
| `PB-01` | `U1`, `U2` | `mcx_dashboard.js:L501-517` (`isLaneInWindow`) & `L791-808` (window countdown) | **S_0:** User laptop timezone = UTC (or Mac clock skewed +4m) while server runs IST `15:12`, `NSE_STOCKS` window `09:30–15:15`. **S_drift:** Client `new Date()` computes `curMin = 09:42` -> displays lane Active / wrong countdown, disagreeing with `core/clock.py` IST market window. | `lane_status[lk].in_entry_window` (bool) & `lane_status[lk].window_remaining_min` (int\|null) from `daemon.py` |
| `PB-02` | `U1` | `mcx_dashboard.js:L588-609` (Feed Health Pill thresholds: `staleSec >= 15`, `dropCnt > 0`, `CIRCUIT`) | **S_0:** `feed/v3_feed.py` circuit breaker threshold changes to `stale_sec >= 20` or `dropped_ticks` resets on reconnect. **S_drift:** UI flashes red `"Feed Stale 16s"` while backend `v3_feed.py` considers feed healthy. | `feed_health: {level, label, clickable}` computed once in `daemon.py:_build_dashboard_state_unlocked` |
| `PB-03` | `U1`, `U2` | `mcx_dashboard.js:L612-617` (`lossUsed`, `>=75%`/`>=40%`), `L653-664` (`heroGivebackPill`: `>=250 && >=40%`), `L672-688` (`depPctNow`, `>=88%`/`>=75%`), `L692-693` (`unr`, `shUnr`), `L708-717` (`openRiskRs` formula) | **S_0:** Open position `CRUDEOIL` with `entry_fill=120`, `current_opt_sl=125` (trailed above entry, risk-free) + `entry_charges_inr=45`, `units=100`. **S_drift:** `mcx_dashboard.js:L714` computes `max(0, (120-125)*100 + 45) = 0`, whereas if `sl=120.20`, `(120-120.20)*100 + 45 = ₹25` open risk even though exit charges are omitted (backend `execution_engine.py` includes round-trip statutory charges!). Meanwhile `openRiskRs > lossRem` compares partial-fee client risk against full-fee backend `account_loss_remaining_rs`. | `capital.account_loss_used_rs`, `capital.account_loss_severity`, `capital.today_giveback_inr`, `capital.giveback_alert`, `capital.deployed_pct`, `capital.margin_severity`, `capital.open_unrealized_inr`, `capital.open_shadow_unrealized_inr`, `capital.open_risk_at_stop_inr`, `capital.open_risk_exceeds_buffer` |
| `PB-04` | `U1`, `U2` | `mcx_dashboard.js:L765-790` (lane risk pills) & `L812-896` (entire `lastOrdersCache` KPI fallback loop) + `risk_manager.py:lane_status:L141` (`fee_drag_pct` net denominator) | **S_0:** Lane `MCX_CRUDE` closes 1 winning trade: `gross_pnl_inr = +₹1,000`, `charges_inr = ₹100`, `net_pnl_inr = +₹900`. **S_drift:** `risk_manager.py:L141` computes `fee_drag_pct = 100 / 900 = 11.11%` (NET denominator), while `analytics.py:L127` & `mcx_dashboard.js:L860` compute `100 / 1000 = 10.00%` (GROSS denominator). Same trade shows **11.1%** on Tab 1 Lane Card and **10.0%** on Tab 2 Trades & Tab 3 Analytics! | Unify `risk_manager.py:lane_status` to call `analytics.py:_compute_group_kpis` (GROSS denominator); emit `lane_status[lk].risk_badges[]` and all KPIs non-null; delete `L823-896` fallback completely. |
| `PB-05` | `U1`, `U2` | `mcx_dashboard.js:L1026-1053` (`isArmed` radar synthesis using `er_13 >= 0.25 && adx14 >= 18`) + `daemon.py:_compute_gate_proximity:L526-529` (purged `LOW_EFFICIENCY` & `VWAP_EXTENDED`) | **S_0:** `RELIANCE` in active window, EMA=BULL, VWAP=ABOVE, `adx14=22`, `er_13=0.18`. **S_drift:** `strategy_engine.py:L349` purged `LOW_EFFICIENCY` so the engine **takes the trade**, while `daemon.py:L526` displays `"Choppy flow"` and `mcx_dashboard.js:L1038` suppresses `"Armed"` because `er_13 < 0.25`. | `radar[i].readiness_state` (`READY\|ARMED\|BLOCKED\|COOLDOWN\|OUTSIDE_WINDOW`), `radar[i].readiness_tone`, `radar[i].readiness_label` derived strictly from active gates in `strategy_engine.py`. |
| `PB-06` | `U1`, `U2` | `mcx_dashboard.js:L1163-1195` (`renderOrders`), `L1322-1359` (`calcGivebackInr`/`tradeGivebackInfo`), `L1853-1878` (`renderFilteredTrades`), `L2096-2102` (`openTradeDrawer`), `L2253-2264` (`renderEdgeDrilldownHtml`) | **S_0:** Trade `T1` has `1R = ₹1,000`, `mfe_r = 1.00R` (peak gross `+₹1,000`), exits at exact peak (`gross_pnl_inr = ₹1,000`, `charges_inr = ₹150`, `net_pnl_inr = ₹850`, `net_r = 0.85R`). **S_drift:** `mcx_dashboard.js:L1184` computes `gbR = 1.00 - 0.85 = -0.15R` (NET) while `L1186` computes `gbInr = 1000 - 1000 = ₹0` (GROSS)! Operator sees `"-0.15R / ₹0"` on the exact same cell. | Pre-compute on every trade record in `paper_dashboard.py` / `analytics.py`: `position_1r_inr`, `mfe_inr`, `mae_inr`, `giveback_r` (consistent net basis), `giveback_inr` (consistent net basis), `capture_pct`. Delete all 4 JS copies. |
| `PB-07` | `U1`, `U2` | `mcx_dashboard.js:L1361-1422` (`matchesQuickView`, `filterTradesList`), `L1454-1477` (`renderFacetCounts`), `L1540-1701` (`renderJournalAccountingFromTrades`: 4-card summary + Daily/Weekly/Monthly ledger), `L1703-1823` (`renderInstrumentCards` + 3 leak pills) | **S_0:** Filtered slice contains 1 breakeven trade (`net_pnl_inr = 0.0`, `charges_inr = ₹40`) and 1 winner (`+₹400`). **S_drift:** `mcx_dashboard.js:L1568` counts `n == 0` as a loss (`50% WR`), `analytics.py:_compute_group_kpis` vs `mcx_dashboard.js:L2338-2343` diverge on `grossLosses` & `profit_factor` sentinel (`99` vs `999`), and `renderInstrumentCards` computes custom `Fee Drag > 35%` / `Low Cap < 35%` / `3L Cold` leak pills absent from backend analytics. | New unified `GET /api/trades/view` (or extended `GET /api/trades?include_summary=1&granularity=DAILY|WEEKLY|MONTHLY&...`) returning `{summary, period_ledger[], instrument_cards[], facet_counts, trades[]}` computed solely by `dashboard/analytics.py`. |
| `PB-08` | `U1`, `U2` | `mcx_dashboard.js:L2150-2400` (`getEdgeScopedTrades`, `buildEdgeGroups`, `renderEdgeExplorer` + `Edge`/`Leak` signal pills) | **S_0:** Trade entered at `15:28 IST` on `MCX_CRUDE`; `renderEdgeExplorer` slices `entry_ts` into `"Evening (3:30–11:00)"` vs `"Midday (12:00–3:30)"` using hardcoded JS cutoffs (`1200`, `1530`), diverging from `core/clock.py` session buckets (`MORNING`, `AFTERNOON`, `EVENING`). Furthermore, `Edge`/`Leak` pills (`n >= 5`, `pf >= 1.5`, `expR >= 0.15`) are hardcoded in JS and conflict with `analytics.py` Go/No-Go gates (`n >= 50`, `pf >= 1.35`). | Extend `GET /api/portfolio` (or `GET /api/analytics/edge?lane=...&scope=...&dim=...`) to return pre-grouped rows + `signal_badge` from `dashboard/analytics.py`. Delete `L2150-2400` aggregation engine. |
| `PB-09` | `U1`, `U2` | `mcx_dashboard.js:L2510-2569` (Shadow Lab 4-KPI aggregator) & `L2846-2860` (fallback filter Promote/Demote verdict thresholds) | **S_0:** `filter_governance` returns `auditRows = []` (e.g., transient empty load) while `pillar_b` has 10 legacy blocked trades with `net = -₹500`. **S_drift:** Fallback JS (`L2856-2858`) emits `"Promote to LIVE"` using a naive `cnt >= 10 && net < 0` rule, violating `filter_governance.py`'s statistical gates (minimum sessions, Wilson CI, anti-overfit lock). | `advisor.shadow_kpis: {live_filter_saved_inr, live_filter_blocks, shadow_promote_saved_inr, best_exit, best_strategy, active_trackers}` from `paper_dashboard.py:api_advisor`; delete fallback verdict branch `L2828-2875`. |
| `PB-10` | `U1` | `mcx_dashboard.js:L4065-4074` (`renderGateFunnelRows` share % calc) & `L4228-4238` (`isFreezeActive` local date fallback) | **S_0:** Browser system date is 1 day ahead of IST server clock (`2026-12-27` vs IST `2026-12-26`). **S_drift:** If `state.freeze_active` is temporarily absent, client `isoDateOffset(0)` unlocks Settings buttons while backend `api_params_apply` rejects with HTTP 423. | Read `funnel[i].share_pct` directly from `analytics.py:compute_gate_funnel` and strictly trust `state.freeze_active` / `params.freeze_active` (fail-closed `true` if unknown). |
| `PB-11` | `U2` | `paper_dashboard.py:_calc_trade_slice_stats:L1492` (`max_dd_pct_of_cap` divides by ₹9,000 daily loss cap instead of ₹1,50,000 capital) + `paper_dashboard.py:_summarize_day:L551-585` + `filter_governance.py:_summarize_rows:L338-371` + `shadow_lab.py:_summarize_jsonl_by_tag:L1057-1097` | **S_0:** Intraday drawdown is `₹4,500` on `₹1,50,000` capital (`₹9,000` daily loss cap). **S_drift:** Quant Brief reports `max_dd_pct_of_cap = 50.0%` (`4500/9000`) while Analytics reports `max_dd_pct = 3.0%` (`4500/150000`) — a **16.67x** discrepancy for identical ₹4,500 drawdown. | Consolidate all 6 backend KPI calculators onto a single shared `dashboard/analytics.py:compute_kpis()` helper emitting explicit, unambiguously named fields: `max_dd_pct_of_equity` and `max_dd_pct_of_daily_loss_cap`. |
| `PB-12` | `U2`, `U4` | `paper_dashboard.py:_load_open_positions_from_file:L415` (`cfg.PROFILES[prof_key].dead_trade_min_mfe_r` bug) vs `daemon.py:_build_dashboard_state_unlocked:L539-581` | **S_0:** Open position `CRUDEOIL` reaches `bars_held = dead_trade_max_bars - 1`. **S_drift:** `_load_open_positions_from_file` raises `AttributeError` on nonexistent `dead_trade_min_mfe_r`, caught by `except Exception: continue` (`L432`), **silently erasing the open position** from `GET /api/orders`! | Delete duplicate serializer `_load_open_positions_from_file` when live daemon is attached (read from `state_provider()`), and fix attribute to `cfg.DEAD_TRADE_MAX_PEAK_R` in single shared serializer. |
| `PB-13` | `U2` | `paper_dashboard.py:_build_quant_brief_insights:L1772-1799` & `mcx_dashboard.js:L3612-3617` (`V5_NO_TRAIL_EOD` query) | **S_0:** `trading_params.py:441-444` only defines `V0_BASELINE` and `V1_CLASSIC_3RUNG`. **S_drift:** Quant Brief Card 4 queries purged `V5_NO_TRAIL_EOD` forever, showing stale pre-v4.1 numbers or `"Collecting paired V5..."`. | Drive Card 4 regime divergence dynamically from active `cfg.SHADOW_VARIANTS` (`V1_CLASSIC_3RUNG` vs `V0_BASELINE`). |

---

#### PARTITION C — COGNITIVE CONSOLIDATION & MUTATION LOCKOUTS (Violates `U2`, `U3`, or `U4`)

Redundant multi-view widgets and unguarded state-mutating controls that induce operator confusion, premature live tuning, or optimistic/stale UI races.

| Item ID | Violated Invariant | Verified Source Trace (`file:symbol:L#-L#`) | Defect / Overfitting Risk | Required Consolidation / Lockout Gate |
|---|---|---|---|---|
| `PC-01` | `U3` | `paper_dashboard.py:api_experiments_graduate:L2578-2592`; `mcx_dashboard.js:L3097-3112` | **Freeze Bypass & 1-Click Unconfirmed Mutation:** `POST /api/experiments/graduate` does NOT check `CODE_FREEZE_UNTIL` (unlike `apply` & `rollback`), and the Action Plan card button fires POST immediately with zero confirmation dialog. | Enforce `CODE_FREEZE_UNTIL` (HTTP 423) inside `api_experiments_graduate`; require explicit confirmation modal displaying experiment ID, sample count `N`, and session count before POST. |
| `PC-02` | `U3` | `paper_dashboard.py:api_params_apply:L2489-2575`; `mcx_dashboard.js:saveParams:L4864-4895` | **Unguarded Live Parameter Mutation:** Operator can click `#btnSaveParams` or `#btnSaveRestart` without ever previewing the diff, without a confirmation gate, and **even while live paper positions are open** (`open_positions.length > 0`). | Enforce 3-stage mutation gate: (1) Lockout `apply` if `open_positions.length > 0` (HTTP 409 `OPEN_POSITIONS_LOCK` unless explicitly flattened first); (2) Require `preview_hash` obtained from `POST /api/params/preview` (diff must be viewed for exact payload); (3) Require typed/explicit confirmation modal showing dirty field count + note. |
| `PC-03` | `U3`, `U4` | `mcx_dashboard.js:applyWorkbenchFocus:L4448-4459` | **Silent Auto-Mutation of Form Inputs:** Jumping from an Action Plan or Shadow Lab card immediately overwrites underlying form inputs with `ch.proposed_value` before the operator approves, creating a 1-click trap on `#btnFocusSave`. | Render proposed values as read-only "Recommended" badges with an explicit `"Stage Recommended Values"` button rather than auto-mutating inputs on navigation. |
| `PC-04` | `U3`, `U4` | `mcx_dashboard.js:L943-959` (`[data-lane-toggle]` -> `POST /api/lane/pause`) | **Unconfirmed & Unthrottled Pause/Resume Toggle:** Single stray click pauses/resumes a live lane with no confirmation and no in-flight disabled state (double-click race). | Disable button in-flight, require lightweight confirmation when **resuming** a paused lane during market hours (pausing stays fast 1-click emergency halt, resuming requires confirm). |
| `PC-05` | `U4` | `mcx_dashboard.js:dismissQuantBrief:L3809-3826` | **Optimistic Hide + Swallowed Error:** Mutates DOM, `activeQuantBrief.unread`, and `localStorage` before `POST /api/quant-brief/dismiss` resolves; silently drops failures (`catch (_) {}`). | Await `POST /api/quant-brief/dismiss` 200 OK before hiding banner/dot and updating state; remove duplicate `localStorage` dismissal store (backend `.read_state.json` is SSOT). |
| `PC-06` | `U4` | `mcx_dashboard.js:saveParams:L4884-4888`, `loadCheckpoints:L4931-4934`, `loadJournal:L1958-1964` | **Post-Mutation Unawaited Reload Race & Stale Tab Cache:** `saveParams(true)` fires 5 concurrent requests into a restarting server; `loadJournal` short-circuits on `allTradesCache.length > 0` even after trades close while user is on another tab. | Await sequential reload only when `restart === false` (when `restart === true`, enter explicit `"Restarting — awaiting new boot_ts"` overlay); track `lastTradesSyncKey` so `loadJournal` invalidates cache whenever `state.advisor_sync_key` advances. |
| `PC-07` | `U2`, `U3` | `mcx_dashboard.html:L556-759`; `mcx_dashboard.js:L2940-2948`, `L3972-3980` | **Duplicated `/api/advisor` Fetching & Split Governance Context:** Tab 4 (`Shadow Lab`) and Tab 5 (`Action Plan`) both fetch the exact same `GET /api/advisor` endpoint independently on every `advisor_sync_key` tick (`TC-01`), and both embed deep-links into Settings with slightly different payload builders (`openFilterOrRiskSettings` vs backend `card`). | Unify `/api/advisor` fetch into a single shared store `loadAdvisorData(lane)` with request deduplication; drive Shadow Lab Settings deep-links from backend-emitted `action_payload` objects rather than hand-constructed JS focus payloads (`L2637-2757`). |
| `PC-08` | `U2` | `mcx_dashboard.html:L408` ("11 Instruments") vs `mcx_dashboard.html:L404, L413` (`instrument-grid-12`, "12 Individual Instrument") & `mcx_dashboard.js:L100-112` (hardcoded `INSTRUMENTS` array) | **Hardcoded Instrument Roster Drift:** Frontend hardcodes 11 symbols in `mcx_dashboard.js:L100-112` (with stale comments/CSS `.instrument-grid-12`). Any universe change in `trading_params.py` silently drops the new symbol from Tab 2 Instrument Cards. | Drive instrument cards dynamically from backend `instrument_cards[]` derived from `cfg.PROFILES` / `cfg.NSE_STOCKS`. |

---

#### PARTITION D — DEAD SURFACE & AUTONOMOUS PLUMBING PRUNE (Zero Operator Decision Value)

100% verified unreachable routes, broken/dead selectors, unused CSS, and redundant polling loops safe for immediate deletion.

| Item ID | Category | Exact Location (`file:symbol:L#-L#`) | Proof of Zero Reachability / Redundancy |
|---|---|---|---|
| `PD-01` | Orphaned Route (`E_back \ E_front`) | `paper_dashboard.py:api_day:L2372-2386` (`GET /api/day`) + `_summarize_day:L551-585` (only caller if unused elsewhere) | Zero references in `mcx_dashboard.js`, `mcx_dashboard.html`, or `ops/*`. |
| `PD-02` | Orphaned Route (`E_back \ E_front`) | `paper_dashboard.py:api_shadow:L2689-2691` (`GET /api/shadow`) | Zero frontend callers; superseded by `/api/advisor`. |
| `PD-03` | Orphaned Route (`E_back \ E_front`) | `paper_dashboard.py:api_shadow_exit_trades:L2693-2697` (`GET /api/shadow/exit-trades`) | Zero frontend callers. |
| `PD-04` | Orphaned Route (`E_back \ E_front`) | `paper_dashboard.py:api_shadow_ghost_trades:L2699-2703` (`GET /api/shadow/ghost-trades`) | Zero frontend callers. |
| `PD-05` | Orphaned Route (`E_back \ E_front`) | `paper_dashboard.py:api_shadow_strategy_trades:L2705-2709` (`GET /api/shadow/strategy-trades`) | Zero frontend callers. |
| `PD-06` | Orphaned Route (`E_back \ E_front`) | `paper_dashboard.py:api_shadow_strategies:L2711-2714` (`GET /api/shadow/strategies`) | Zero frontend callers; superseded by `/api/advisor`. |
| `PD-07` | Orphaned Route (`E_back \ E_front`) | `paper_dashboard.py:api_shadow_ghosts:L2716-2719` (`GET /api/shadow/ghosts`) | Zero frontend callers; superseded by `/api/advisor`. |
| `PD-08` | Orphaned Route (`E_back \ E_front`) | `paper_dashboard.py:api_shadow_sessions:L2721-2724` (`GET /api/shadow/sessions`) | Zero frontend callers. |
| `PD-09` | Orphaned Route (`E_back \ E_front`) | `paper_dashboard.py:api_decisions:L2726-2728` (`GET /api/decisions`) | Zero frontend callers; superseded by `/api/gates`. |
| `PD-10` | Orphaned Route (`E_back \ E_front`) | `paper_dashboard.py:api_performance:L2730-2732` (`GET /api/performance`) | Zero frontend callers; superseded by `/api/portfolio`. |
| `PD-11` | Orphaned Route (`E_back \ E_front`) | `paper_dashboard.py:api_config:L2734-2755` (`GET /api/config`) | Zero frontend callers; superseded by `/api/params`. |
| `PD-12` | Ghost JS Selectors (2) | `mcx_dashboard.js:L1442` (`#tradeVersionPills`), `L3176` (`#actionLanePills` — typo for `#actionLaneFilter`) | `#tradeVersionPills` removed from DOM (delete); `#actionLanePills` fix to `#actionLaneFilter`. |
| `PD-13` | Dead JS State, Calls & Branches (7) | `mcx_dashboard.js:L13` (`escHtml`), `L136 & L1966-1968` (`availableVersionsCache` + wasted `GET /api/portfolio` call in `loadJournal`), `L165` (`cachedBreakdowns`), `L1262-1275 & L1482` (`YESTERDAY`/`THIS_WEEK`/`THIS_MONTH`), `L356, L1380, L1397, L2013` (`V4` qview), `L3255-3259` (purged V1–V5 tokens) | Zero live UI triggers or readers; `L1966` `/api/portfolio` call wastes backend CPU on every boot. |
| `PD-14` | Redundant Transport Polling (`TC-04`) | `mcx_dashboard.js:L5012, L5028-5039, L5050-5053` (`transitionSyncTimer` 2.5s `/api/state` polling) | Duplicates active 1.5s SSE `/api/stream` push during reconnects; 12s `sseWatchdogTimer` already handles stalled streams. |
| `PD-15` | Unused HTML IDs (4) & Dead CSS (15 classes + 1 duplicate) | `mcx_dashboard.html:L70, L73, L369, L405` (`#filterAlertDot`, `#filterAlertCta`, `#ledgerPeriodNav`, `#instrumentCardsSection`); `mcx_dashboard.css:L284` (duplicate `.advisor-grid`), `L469, L544, L551-557, L624, L874-896, L1069, L2766-2767, L2784-2800, L2856` (15 unused classes) | Verified zero references across `mcx_dashboard.html` and `mcx_dashboard.js`. |


---

## Section 4: In-Place Canonical Contract & Staged Refactor Specification

This specification preserves 100% of the existing runtime architecture (Flask + Jinja2 + SSE `/api/stream` + JSON REST + vanilla JS + 4-color AMOLED dark obsidian stylesheet in `mcx_dashboard.css`) while eliminating every Partition B (`U1`/`U2`), Partition C (`U2`/`U3`/`U4`), and Partition D defect in place.

### 4.1 Canonical Wire Schema (Single Source of Truth)

All read paths (`G_render`) converge on pre-computed, versioned backend payloads so `mcx_dashboard.js` performs strictly `O(1)` display formatting (`formatInr`, `formatPct`, `formatR`, badge-class mapping) with zero domain arithmetic, zero threshold duplication, and zero mixed-basis (NET vs GROSS) drift.

#### A. `GET /api/stream` & `GET /api/state` — Real-Time Canonical Envelope
Replaces `PB-04`, `PB-05`, `PB-06`, `PB-12`, `PC-06`, `PC-08`, and `TC-04`.

```json
{
  "schema_version": "2.0.0",
  "state_revision": 4821,
  "boot_ts": 1797399000.12,
  "server_ts_ist": "2026-12-16T11:15:00+05:30",
  "advisor_sync_key": "2026-12-16:14:9821",
  "governance": {
    "code_freeze_until": "2026-12-26",
    "code_freeze_active": true,
    "experiment_lock_active": false,
    "open_positions_count": 1,
    "live_mutation_locked": true,
    "lock_reasons": ["CODE_FREEZE_ACTIVE", "OPEN_POSITIONS_ACTIVE"]
  },
  "lanes": {
    "MCX": {
      "paused": false,
      "open_positions": 1,
      "day_net_pnl_inr": 4120.50,
      "day_gross_pnl_inr": 4480.00,
      "day_charges_inr": 359.50,
      "fee_drag_pct": 8.02,
      "fee_drag_basis": "GROSS_WINNING_TRADES",
      "daily_loss_cap_inr": 9000.0,
      "max_dd_inr": 1850.0,
      "max_dd_pct_of_cap": 20.56,
      "max_dd_pct_of_equity": 1.23,
      "margin_used_pct": 18.4,
      "status_tone": "green"
    },
    "NSE": { "...": "identical schema" }
  },
  "open_positions": [
    {
      "trade_id": "MCX-CRUDEOIL-20261216-01",
      "lane": "MCX",
      "symbol": "CRUDEOIL",
      "side": "LONG",
      "qty": 100,
      "entry_price": 5920.0,
      "ltp": 5948.0,
      "sl_price": 5926.0,
      "one_r_inr": 2500.0,
      "live_gross_pnl_inr": 2800.0,
      "est_charges_inr": 162.40,
      "live_net_pnl_inr": 2637.60,
      "live_net_r": 1.06,
      "mfe_r": 1.42,
      "mae_r": -0.18,
      "giveback_net_r": 0.36,
      "giveback_net_inr": 900.0,
      "cur_locked_net_inr": 437.60,
      "bars_held": 7,
      "dead_trade_max_bars": 8,
      "dead_trade_max_peak_r": 0.35,
      "dead_trade_near": false,
      "pnl_tone": "green"
    }
  ],
  "gate_radar": [
    {
      "symbol": "CRUDEOIL",
      "lane": "MCX",
      "is_armed": true,
      "proximity_pct": 88.5,
      "blocking_gate": null,
      "active_gates": ["REGIME_OK", "VWAP_SIDE_OK", "VOL_EXPANSION_OK"],
      "signal_label": "ARMED"
    }
  ],
  "instrument_cards": [
    {
      "symbol": "CRUDEOIL",
      "display_name": "Crude Oil",
      "lane": "MCX",
      "ltp": 5948.0,
      "day_change_pct": 1.12,
      "regime": "TREND_UP",
      "active_position_id": "MCX-CRUDEOIL-20261216-01",
      "today_trades": 2,
      "today_net_pnl_inr": 4120.50,
      "status_tone": "green"
    }
  ]
}
```

**Canonical Invariant Guarantees in `/api/stream`:**
1. **`fee_drag_pct` (`PB-04`/`MC-01`)**: Computed in one shared helper `dashboard/analytics.py:compute_fee_drag_pct(charges_inr, win_gross_pnl_inr)` and imported by `risk_manager.py`, `paper_dashboard.py`, and `daemon.py`. Zero NET-vs-GROSS denominator divergence.
2. **`max_dd_pct_of_cap` vs `max_dd_pct_of_equity` (`PB-11`/`MC-03`)**: Explicitly split into two distinct keys everywhere (`analytics.py`, `paper_dashboard.py`, `daemon.py`); never conflated under a single `max_dd_pct` name.
3. **`open_positions[]` (`PB-12`/`MC-05`)**: Single shared builder `_serialize_open_position(pos, cfg)` used by both `daemon.py:_build_dashboard_state_unlocked` and `paper_dashboard.py:_load_open_positions_from_file`, referencing actual `cfg.DEAD_TRADE_MAX_PEAK_R` (fixing the swallowed `AttributeError` on nonexistent `dead_trade_min_mfe_r`) and emitting `dead_trade_near` and `cur_locked_net_inr` on both SSE and REST.
4. **`gate_radar[]` (`PB-05`/`MC-04`)**: Purges dead `LOW_EFFICIENCY` and `VWAP_EXTENDED` tokens from `daemon.py:_compute_gate_proximity`; emits authoritative `is_armed` boolean so `mcx_dashboard.js` deletes its local `er_13 >= 0.25` check.
5. **`instrument_cards[]` (`PC-08`)**: Dynamically generated from `cfg.PROFILES` and `cfg.NSE_STOCKS`, deleting the hardcoded 11-symbol `INSTRUMENTS` array in `mcx_dashboard.js:L100-112`.

#### B. `GET /api/trades/view` — Pre-Aggregated Journal, KPIs & Equity Curve
Replaces `PB-01`, `PB-02`, `PB-03`, `PB-06`, `PB-07`, `PB-08`, `PB-09`, `PB-10`, `PB-13`, and `TC-02`.

- **Query Parameters**: `lane` (`ALL|MCX|NSE`), `period` (`TODAY|7D|30D|ALL`), `symbol`, `setup`, `outcome` (`ALL|WIN|LOSS`), `q` (search), `sort_by`, `sort_dir` (`asc|desc`).
- **Response Contract**:
```json
{
  "schema_version": "2.0.0",
  "advisor_sync_key": "2026-12-16:14:9821",
  "filters_applied": { "lane": "ALL", "period": "ALL", "outcome": "ALL" },
  "kpis": {
    "trade_count": 42,
    "win_count": 24,
    "loss_count": 18,
    "win_rate_pct": 57.14,
    "net_pnl_inr": 28410.25,
    "gross_pnl_inr": 34200.00,
    "charges_inr": 5789.75,
    "fee_drag_pct": 11.42,
    "profit_factor": 1.84,
    "expectancy_r": 0.29,
    "avg_win_r": 1.18,
    "avg_loss_r": -0.89,
    "max_dd_inr": 6420.00,
    "max_dd_pct_of_cap": 71.33,
    "max_dd_pct_of_equity": 4.28,
    "avg_giveback_net_r": 0.41,
    "total_giveback_net_inr": 14250.00
  },
  "session_windows": [
    { "window_label": "09:15-10:30", "trades": 12, "win_rate_pct": 66.7, "net_pnl_inr": 11400.0, "expectancy_r": 0.44 }
  ],
  "exit_breakdown": [
    { "exit_reason": "TRAIL_STOP", "count": 18, "net_pnl_inr": 22100.0, "avg_net_r": 0.92 }
  ],
  "equity_curve": [
    { "idx": 1, "ts_ist": "2026-12-10T10:12:00+05:30", "cum_net_pnl_inr": 2450.0, "drawdown_inr": 0.0 }
  ],
  "trades": [
    {
      "trade_id": "...",
      "symbol": "CRUDEOIL",
      "lane": "MCX",
      "setup": "ORB_TREND",
      "gross_pnl_inr": 3200.0,
      "charges_inr": 168.5,
      "net_pnl_inr": 3031.5,
      "net_r": 1.21,
      "mfe_r": 1.60,
      "mae_r": -0.22,
      "giveback_net_r": 0.39,
      "giveback_net_inr": 975.0,
      "giveback_basis": "NET_CONSISTENT",
      "exit_reason": "TRAIL_STOP",
      "pnl_tone": "green"
    }
  ]
}
```
- **Eliminates `PB-06`/`MC-02`**: Every trade row carries both `giveback_net_r` and `giveback_net_inr` computed on a unified NET basis (`max(0, mfe_r - net_r)` and `max(0, mfe_r * one_r_inr - net_pnl_inr)`), deleting all 4 duplicated mixed-basis client formulas in `mcx_dashboard.js:L1184-1192, L1322-1359, L1867-1878, L2257-2258`.

#### C. `POST /api/params/preview` & `POST /api/params/apply` — Hash-Locked Diff Contract
Replaces `PC-02`, `PC-03`, and `PC-06`.

- **`POST /api/params/preview` Response**:
```json
{
  "ok": true,
  "preview_hash": "sha256:9f84c2...a1e7",
  "preview_expires_at_ist": "2026-12-16T11:25:00+05:30",
  "dirty_field_count": 2,
  "diff_text": "--- trading_params.py\n+++ trading_params.py\n...",
  "validation_errors": []
}
```
- **`POST /api/params/apply` Request**: Must include `preview_hash` matching the server's cached SHA-256 of the exact normalized payload (`HTTP 428 Precondition Required` if missing/mismatched/expired) and `operator_note` (non-empty string). Server checks `_check_csrf` -> `CODE_FREEZE_UNTIL` (`HTTP 423`) -> `open_positions_count == 0` (`HTTP 409 OPEN_POSITIONS_LOCK`) -> `check_experiment_lock` (`HTTP 409`) -> `preview_hash` match (`HTTP 428`) -> atomic write + checkpoint + `state_revision += 1`.

#### D. `GET /api/advisor` & `GET /api/quant-brief` — Deduplicated Governance & Authoritative Read State
- **`GET /api/advisor` (`PC-07`/`TC-01`)**: Emits backend-constructed `action_payload` on every Shadow Lab and Action Plan card; frontend fetches once per `(lane, advisor_sync_key)` via a single shared `loadAdvisorData()` store.
- **`GET /api/quant-brief` & `POST /api/quant-brief/dismiss` (`PC-05`)**: Returns `{ "version_key": "...", "unread": true|false, "dismissed_at_ist": null|"..." }`; frontend deletes `localStorage` dismissal state and hides banner **only** after `POST /api/quant-brief/dismiss` returns `200 OK` with `unread: false`.

---

### 4.2 Control-Surface State Machine (Enforcing `U3` & `U4`)

All 9 `G_control` mutation routes are partitioned into **Tier 1 (High-Frequency Emergency Overrides)** and **Tier 2 (Low-Frequency Structural Mutations)** with explicit enable/disable, confirmation, backend lockout, and post-mutation reconciliation states:

| Edge ID | Route | Tier | Enabled Preconditions | Client Confirmation Gate | Backend Lockout Gate | In-Flight & `U4` Reconciliation State |
|---|---|---|---|---|---|---|
| `GC-01` | `POST /api/restart` | **Tier 1 (Emergency)** | `daemon_alive == true` (always enabled during `CODE_FREEZE_UNTIL`) | Explicit modal (`"Restart daemon process?"`) | `_check_csrf` only | Lock button -> enter `"Restarting — awaiting new boot_ts"` overlay -> suppress REST reloads -> clear overlay only when SSE `boot_ts !== prev_boot_ts` |
| `GC-02` | `POST /api/lane/pause` | **Tier 1 (Emergency Halt) / Guarded Resume** | `daemon_alive == true` | **Pause**: 1-click instant (no friction). **Resume** during market hours: explicit confirm modal | `_check_csrf` + valid `lane` | Disable `[data-lane-toggle]` in-flight -> reconcile toggle strictly from next SSE `lanes[lane].paused` |
| `GC-03` | `POST /api/position/flatten` | **Tier 1 (Emergency)** | `open_positions` contains `trade_id` | Explicit confirm modal showing `symbol`, `qty`, `live_net_pnl_inr` | `_check_csrf` + active `trade_id` | Disable row button in-flight -> remove row only when SSE `open_positions` drops `trade_id` |
| `GC-04` | `POST /api/positions/flatten_all` | **Tier 1 (Emergency)** | `open_positions_count > 0` | Explicit confirm modal showing count & aggregate live net P&L | `_check_csrf` only | Disable `#btnFlattenAll` in-flight -> reconcile from SSE `open_positions_count === 0` |
| `GC-05` | `POST /api/params/preview` | **Tier 2 (Read-Only Gate)** | `dirty_fields > 0` | None (read-only dry-run) | `_check_csrf` + AST dry-run | Stores returned `preview_hash` + `payload_digest`; unlocks `#btnSaveParams` / `#btnSaveRestart` only while form matches `payload_digest` |
| `GC-06` | `POST /api/params/apply` | **Tier 2 (Structural Config)** | `!code_freeze_active && open_positions_count === 0 && !experiment_lock_active && preview_hash_valid` | Confirmation modal displaying `dirty_field_count`, `preview_hash` prefix, and required `operator_note` | `_check_csrf` -> `CODE_FREEZE_UNTIL` (`423`) -> `open_positions_count > 0` (`409`) -> `experiment_lock` (`409`) -> `preview_hash` (`428`) -> AST bounds | If `restart === false`: await sequential refresh after `200 OK` + `state_revision` advance. If `restart === true`: enter `boot_ts` restart overlay (zero parallel reloads) |
| `GC-07` | `POST /api/experiments/graduate` | **Tier 2 (Structural Governance)** | `!code_freeze_active && card.can_graduate === true` | Confirmation modal showing `experiment_id`, sample size `N`, and session count | `_check_csrf` -> `CODE_FREEZE_UNTIL` (`423`) -> `experiment_id` eligibility re-check | Disable card button in-flight -> invalidate `advisorCache` and await single `loadAdvisorData()` after `200 OK` |
| `GC-08` | `POST /api/checkpoints/rollback` | **Tier 2 (Structural Config)** | `!code_freeze_active && open_positions_count === 0` | Confirmation modal showing target checkpoint ID & timestamp | `_check_csrf` -> `CODE_FREEZE_UNTIL` (`423`) -> `open_positions_count > 0` (`409`) -> checkpoint AST parse | Disable rollback controls in-flight -> await `200 OK` + sequential reload of `/api/params` & `/api/checkpoints` |
| `GC-09` | `POST /api/quant-brief/dismiss` | **Tier 2 (Read-State Ack)** | `quant_brief.unread === true` | None (low-risk acknowledgement) | `_check_csrf` | Disable dismiss controls in-flight -> hide banner/dot **only** on `200 OK` (`unread === false`); surface toast on error; zero `localStorage` write |

**Additional `U3` Navigation Rule (`PC-03`)**: `applyWorkbenchFocus` renders backend-recommended parameter values as read-only badges next to current values and requires an explicit `"Stage Recommended Values"` click before mutating any form input.

---

### 4.3 Dependency-Ordered Execution Plan (4 Atomic Refactor Stages)

Each stage is independently deployable and gated by deterministic regression assertions before proceeding to the next stage.

#### Stage 1: Backend SSOT Schema & Calculation Unification (Resolves `PB-01..PB-13`, `MC-01..MC-07`)
- **Scope**:
  1. Extract shared `compute_fee_drag_pct(charges_inr, win_gross_pnl_inr)` and split `max_dd_pct_of_cap` / `max_dd_pct_of_equity` in `dashboard/analytics.py`; import into `execution/risk_manager.py:L141` and `dashboard/paper_dashboard.py:L1491-1492`.
  2. Fix `paper_dashboard.py:_load_open_positions_from_file:L415` (`cfg.DEAD_TRADE_MAX_PEAK_R`), unify open-position serialization with `daemon.py:_build_dashboard_state_unlocked:L539-581`, and emit `dead_trade_near` + `cur_locked_net_inr` on both SSE and REST.
  3. Purge dead `LOW_EFFICIENCY` and `VWAP_EXTENDED` tokens from `daemon.py:_compute_gate_proximity:L526-529` and emit authoritative `is_armed` boolean.
  4. Add `GET /api/trades/view` in `paper_dashboard.py` returning pre-computed `kpis`, `session_windows`, `exit_breakdown`, `equity_curve`, and unified NET `giveback_net_r` / `giveback_net_inr`.
  5. Emit dynamic `instrument_cards[]` and `state_revision` in `/api/stream` & `/api/state`, and backend `action_payload` on `/api/advisor` cards.
- **Deterministic Regression Assertions**:
  - `assert risk_manager.lane_status(...)["fee_drag_pct"] == analytics.compute_fee_drag_pct(charges, win_gross)` (within `1e-2`).
  - `assert "dead_trade_near" in stream_pos and "cur_locked_net_inr" in stream_pos` for an open position at `bars_held == dead_trade_max_bars - 1` (and confirm `len(api_orders["open_positions"]) == 1`, zero silent drop).
  - `assert all(g["blocking_gate"] not in {"LOW_EFFICIENCY", "VWAP_EXTENDED"} for g in state["gate_radar"])`.
  - `assert trade["giveback_net_inr"] == round(max(0.0, trade["mfe_r"] * trade["one_r_inr"] - trade["net_pnl_inr"]), 2)`.

#### Stage 2: Dead Route, Ghost Selector & Unused Asset Prune (Resolves `PD-01..PD-15`)
- **Scope**:
  1. Delete the 11 zero-caller legacy routes in `dashboard/paper_dashboard.py` (`PD-01..PD-11`: `/api/day`, `/api/shadow`, `/api/shadow/exit-trades`, `/api/shadow/ghost-trades`, `/api/shadow/strategy-trades`, `/api/shadow/strategies`, `/api/shadow/ghosts`, `/api/shadow/sessions`, `/api/decisions`, `/api/performance`, `/api/config`) and dead helper `_summarize_day` if unreferenced. Retain `GET /health` (active ops probe).
  2. Delete ghost selector `#tradeVersionPills` (`L1442`), fix typo `#actionLanePills` -> `#actionLaneFilter` (`L3176`), remove dead caches/branches (`escHtml`, `availableVersionsCache` + wasted boot `/api/portfolio` fetch at `L1966-1968`, `cachedBreakdowns`, `YESTERDAY`/`THIS_WEEK`/`THIS_MONTH`, `V4` qview, purged V1–V5 tokens), and delete redundant `transitionSyncTimer` (`L5012, L5028-5039, L5050-5053`).
  3. Delete 4 unused HTML IDs (`#filterAlertDot`, `#filterAlertCta`, `#ledgerPeriodNav`, `#instrumentCardsSection`), duplicate `.advisor-grid` rule (`L284`), and 15 unused CSS classes (`PD-15`).
- **Deterministic Regression Assertions**:
  - `assert all(client.get(r).status_code == 404 for r in PRUNED_ROUTES)` and `assert client.get("/health").status_code == 200`.
  - Static check: `0` occurrences of `#tradeVersionPills`, `#actionLanePills`, `transitionSyncTimer`, `availableVersionsCache`, or `cachedBreakdowns` in `mcx_dashboard.js`.
  - Static check: every `#id` referenced via `getElementById`/`querySelector` in `mcx_dashboard.js` exists in `mcx_dashboard.html` (or is dynamically created by JS).

#### Stage 3: Dumb-Glass Client Cutover (Resolves `M_front` Deletion, `PC-07`, `PC-08`, `TC-01..TC-05`)
- **Scope**:
  1. Delete all 21 client-side math/filter/aggregation blocks (`MF-01..MF-21`, ~780 LOC) in `mcx_dashboard.js`; wire Tab 2/3/4/5 renderers directly to `/api/stream`, `/api/trades/view`, and unified `loadAdvisorData(lane)` store.
  2. Delete hardcoded `INSTRUMENTS` array (`L100-112`) and render Tab 2 Instrument Cards dynamically from `state.instrument_cards[]`.
  3. Delete hand-constructed JS Settings focus payloads (`L2637-2757`) and consume backend `card.action_payload`.
  4. Invalidate `tradesView` cache whenever `state.advisor_sync_key` advances (`PC-06`).
- **Deterministic Regression Assertions**:
  - Static AST/regex gate on `mcx_dashboard.js`: zero occurrences of `er_13`, `mfeR -`, `winGross`, `profitFactor`, `maxDd`, `gross_pnl_inr` arithmetic, or hardcoded `CRUDEOIL`/`NATURALGAS` roster arrays.
  - Network trace on boot + Tab 4/5 switch: `GET /api/advisor` called at most once per `(lane, advisor_sync_key)`; zero boot-time `GET /api/portfolio` call from `loadJournal`.

#### Stage 4: Mutation Lockouts & `U4` Reconciliation Hardening (Resolves `PC-01..PC-06`)
- **Scope**:
  1. Enforce `CODE_FREEZE_UNTIL` (`HTTP 423`) in `api_experiments_graduate:L2578-2592` (`PC-01`).
  2. Enforce `open_positions_count == 0` (`HTTP 409 OPEN_POSITIONS_LOCK`) and `preview_hash` verification (`HTTP 428`) in `api_params_apply:L2490-2575` and `api_checkpoints_rollback:L2599-2668` (`PC-02`).
  3. Convert `applyWorkbenchFocus:L4448-4459` to read-only recommended badges + explicit `"Stage Recommended Values"` trigger (`PC-03`).
  4. Add confirmation modals for `GC-06` (`apply`), `GC-07` (`graduate`), and market-hours resume on `GC-02` (`lane/pause`), plus in-flight button locks (`PC-01`, `PC-02`, `PC-04`).
  5. Remove optimistic `localStorage` dismissal in `dismissQuantBrief:L3809-3826` (`PC-05`) and replace `saveParams(true)` parallel reloads with `boot_ts`-gated restart overlay (`PC-06`).
- **Deterministic Regression Assertions**:
  - During `CODE_FREEZE_UNTIL`: `POST /api/experiments/graduate` returns `423`; `POST /api/restart` and `POST /api/positions/flatten_all` still return `200`.
  - With `open_positions_count == 1`: `POST /api/params/apply` returns `409 OPEN_POSITIONS_LOCK`; without valid `preview_hash`, returns `428`.
  - Simulated `500` on `POST /api/quant-brief/dismiss`: banner remains visible and `activeQuantBrief.unread === true`.

#### Projected LOC Reduction Per File

| File | Current LOC | Added LOC (SSOT/Gates) | Deleted LOC (Prune/Math) | Projected LOC | Net Delta |
|---|---:|---:|---:|---:|---:|
| `dashboard/static/mcx_dashboard.js` | 5,099 | +145 | -1,195 | 4,049 | **-1,050 (-20.6%)** |
| `dashboard/paper_dashboard.py` | 2,866 | +190 | -285 | 2,771 | **-95 (-3.3%)** |
| `dashboard/static/mcx_dashboard.css` | 3,029 | +20 | -115 | 2,934 | **-95 (-3.1%)** |
| `dashboard/templates/mcx_dashboard.html` | 1,057 | +15 | -40 | 1,032 | **-25 (-2.4%)** |
| `daemon.py` | 1,632 | +35 | -20 | 1,647 | **+15 (+0.9%)** |
| `dashboard/analytics.py` | 884 | +45 | -15 | 914 | **+30 (+3.4%)** |
| `execution/risk_manager.py` | 395 | +6 | -12 | 389 | **-6 (-1.5%)** |
| **Total (7 Refactored Files)** | **14,962** | **+456** | **-1,682** | **13,736** | **-1,226 (-8.2%)** |

---

### 4.4 Completeness Proof

| Audit Metric | Count / Ratio | Verification Status |
|---|---:|---|
| `Files_Discovered (N)` | 36 | 100% matched against exclusion/inclusion constraints |
| `Files_Audited (N)` | 36 (23,153 LOC) | **PASS** (`Files_Discovered == Files_Audited`, zero truncation) |
| `Endpoints_Enumerated (E_back)` | 35 | All Flask `@app.get` / `@app.post` routes in `paper_dashboard.py` |
| `Endpoints_Mapped` | 35 | **PASS** (23 active in `E_front` + 1 ops probe `/health` + 11 pruned in `PD-01..PD-11`) |
| `Frontend_Network_Callers (E_front)` | 28 call sites (23 routes) | **PASS** (100% traced to backend routes) |
| `G_render` Read-Path Edges | 14 (`GR-01..GR-14`) | **PASS** (full store -> serializer -> wire -> parser -> DOM sink) |
| `G_control` Write-Path Edges | 9 (`GC-01..GC-09`) | **PASS** (full DOM trigger -> payload -> route -> gate -> mutation) |
| `Client_Formulas_Audited (M_front)` | 21 (`MF-01..MF-21`) | **PASS** (100% mapped to Partition B deletion / backend SSOT) |
| `Backend_Calculators_Audited (M_back)` | 8 (`MB-01..MB-08`) | **PASS** (7 multi-source collisions `MC-01..MC-07` verified) |
| `Redundant_Transport_Collisions` | 5 (`TC-01..TC-05`) | **PASS** (eliminated across Stages 2–3) |
| **Partition A** (Authoritative Real-Time & Emergency) | **15** (`PA-01..PA-15`) | Retain & Harden |
| **Partition B** (Backend SSOT Migration — `U1`/`U2`) | **13** (`PB-01..PB-13`) | Migrate to Backend SSOT & Delete Client Math |
| **Partition C** (Cognitive Consolidation & Lockouts — `U2`/`U3`/`U4`) | **8** (`PC-01..PC-08`) | Consolidate Views & Enforce Mutation Guardrails |
| **Partition D** (Dead Surface & Autonomous Plumbing Prune) | **15** (`PD-01..PD-15`) | Delete Unreachable Routes, Selectors, CSS & Polling |
| **Total Mutually Exclusive Partitioned Items** | **51** | **PASS** (`15 + 13 + 8 + 15 = 51`, 0 unpartitioned) |
