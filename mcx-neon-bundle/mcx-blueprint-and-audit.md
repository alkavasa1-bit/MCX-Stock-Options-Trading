# MCX & NSE Stock Options Desk (v4.0) — Master Wiring Blueprint & Security Audit

> Grounded in active v4.0 runtime source files (`33` active `.py` files, `0` circular imports, `0` SQLite databases, `32` Flask routes) plus `mcx-ast-and-schemas.json` and `mcx-security.json`.

## 1. End-to-End Wiring, Flask Plumbing & Data Schema Map

### Architecture & Data-Flow Diagram

```mermaid
flowchart LR
  subgraph UI["Browser & Monitoring"]
    Browser["mcx_dashboard.html / JS<br/>(6-Tab Cockpit)"]
    Monitor["scripts/mcx_monitor.py<br/>(LaunchAgent Poller)"]
  end

  subgraph FLASK["Flask Dashboard (127.0.0.1:8501)"]
    Dash["dashboard/paper_dashboard.py<br/>32 Routes (23 GET, 9 POST, SSE)"]
    Analytics["dashboard/analytics.py"]
    Gov["dashboard/filter_governance.py"]
  end

  subgraph CORE["Core Orchestration & SSOT"]
    Daemon["daemon.py<br/>(24x7 Orchestrator + flock)"]
    Config["core/config.py"]
    Params["trading_params.py<br/>(SSOT Control Plane)"]
    Clock["core/clock.py + core/models.py"]
  end

  subgraph FEED["Market Data & Feed"]
    V3["feed/v3_feed.py + pb2"]
    Resolver["feed/instrument_resolver.py"]
    Mkt["feed/market_data.py"]
  end

  subgraph STRAT["Strategy & Shadow Lab"]
    Strat["strategy/strategy_engine.py"]
    Exits["strategy/exits.py"]
    ShLab["shadow/shadow_lab.py"]
    ShEval["shadow/shadow_evaluator.py"]
  end

  subgraph EXEC["Execution & Risk"]
    Risk["execution/risk_manager.py"]
    Exec["execution/execution_engine.py"]
    Pos["execution/position_manager.py"]
  end

  subgraph STORES["File-Backed Stores (Zero SQLite)"]
    JSONL[("reports/*.jsonl<br/>trades, orders, decisions, shadow")]
    JSONS[("reports/*.json<br/>open_positions, open_shadows, experiments")]
    Cache[("cache/*<br/>BOD, F&O ban, holidays")]
  end

  subgraph EXT["External APIs"]
    UpWS(("Upstox V3 WS"))
    UpREST(("Upstox REST / BOD"))
    NSEBan(("NSE F&O Ban CSV"))
    TG(("Telegram Bot API"))
  end

  Browser -->|SSE + REST/POST| Dash
  Monitor -->|GET /api/state| Dash
  Dash --> Analytics
  Dash --> Gov
  Dash -->|reload / apply / rollback| Params
  Dash --> Config
  Config --> Params
  Daemon --> Config
  Daemon --> Clock
  Daemon -->|spawns thread| Dash
  Daemon --> V3
  Daemon --> Resolver
  Daemon --> Mkt
  Daemon --> Strat
  Daemon --> Risk
  Daemon --> Exec
  Daemon --> Pos
  Daemon --> ShLab
  Daemon --> ShEval
  V3 --> UpWS
  Resolver --> UpREST
  Resolver --> NSEBan
  Resolver --> Cache
  Daemon --> UpREST
  Daemon --> TG
  Strat --> Mkt
  Strat --> Risk
  Strat --> ShLab
  Pos --> Exits
  Pos --> Exec
  ShLab --> Exits
  ShEval --> Exits
  Strat --> JSONL
  Exec --> JSONL
  Pos --> JSONL
  Pos --> JSONS
  ShLab --> JSONL
  ShLab --> JSONS
  ShEval --> JSONL
  ShEval --> JSONS
  Dash --> JSONL
  Dash --> JSONS
  Analytics --> JSONL
  Gov --> JSONS
```

### File-to-Node Manifest

| File / Node | Layer | Lines | Role | Data Stores (R/W) | Required Env Vars (Names Only) |
| :--- | :--- | :---: | :--- | :--- | :--- |
| `daemon.py` | CORE | 1552 | Primary 24x7 orchestrator: single-instance flock, Upstox V3 WS + REST watchdog, 6-worker candle warmup, strategy/execution/shadow loop, Flask cockpit thread, Telegram alerts, caffeinate. | W: `.daemon.lock`; W: `reports/daemon_alerts.jsonl`; W: `reports/daily_summary_*.json`; R: `reports/trades.jsonl` | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `XPC_SERVICE_NAME` |
| `scripts/mcx_monitor.py` | CORE | 95 | Standalone LaunchAgent health poller querying `/api/state` and writing daily status snapshots. | W: `reports/monitor/monitor_*.txt` | `MCX_STATE_URL` |
| `trading_params.py` | CORE | 481 | Single Source of Truth (SSOT) control plane for capital, risk, 15-instrument universe, session/EIA windows, filter actions, exit rules, and shadow configs. | R/W: updated atomically by dashboard `/api/params/apply` | — |
| `core/config.py` | CORE | 236 | Dynamic SSOT config loader (`__getattr__` proxy to `trading_params.py`), `.env` resolver, and startup validator. | R: `.env` (read-only); R: `trading_params.py` | `TITANIUM_CORE_DIR`, `TITANIUM_ENV_FILE`, `TITANIUM_LOCK_FILE`, `EXPANSION_EXECUTION_MODE` |
| `core/clock.py` | CORE | 149 | IST timezone clock, MCX summer/winter DST shift calculation, NSE/MCX session & 03:30 IST token-expiry helpers. | — | — |
| `core/models.py` | CORE | 334 | Shared typed dataclasses for ticks, bars, signals, positions, orders, trades, and shadow records. | — | — |
| `dashboard/paper_dashboard.py` | FLASK | 1856 | Flask 6-tab Decision-Cockpit server (`127.0.0.1:8501`) exposing 32 routes (23 GET, 9 POST), 1.5s SSE `/api/stream`, control workbench, and rollback handler. | R: `reports/*.jsonl` & `open_*.json`; R: `/tmp/mcx_daemon.log`; R/W: `trading_params.py`; W: `checkpoints/params_history/*`; W: `reports/checkpoints.jsonl` | — |
| `dashboard/analytics.py` | FLASK | 875 | Performance metrics, equity curve, per-lane/per-symbol attribution, and daily portfolio analytics. | R: `reports/trades.jsonl` | — |
| `dashboard/filter_governance.py` | FLASK | 1074 | Filter experiment lock, promotion/graduation governance, and shadow-vs-live gate analytics. | R/W: `reports/filter_experiments.json` | — |
| `dashboard/templates/mcx_dashboard.html` | FLASK | — | 6-tab browser UI (`mcx_dashboard.html`, `mcx_dashboard.js`, `mcx_dashboard.css`) consuming `/api/stream` SSE and POST control endpoints. | — | — |
| `feed/v3_feed.py` | FEED | 487 | Upstox V3 authorized WebSocket client, protobuf frame decoder, reconnect backoff, and tick queue producer. | — | — |
| `feed/MarketDataFeed_pb2.py` | FEED | 71 | Generated Protobuf schema bindings for Upstox V3 binary market data frames. | — | — |
| `feed/instrument_resolver.py` | FEED | 423 | Downloads & caches Upstox BOD instrument master, holiday calendar, NSE F&O ban list, and resolves active option strikes. | R/W: `cache/bod_complete_*.json.gz`; R/W: `cache/nse_fo_ban_*.txt`; R/W: `cache/upstox_holidays.json`; R: `earnings_blackout.json` | — |
| `feed/market_data.py` | FEED | 714 | In-memory OHLCV bar builder (5m/15m), VWAP/ATP, EMA, ADX/ATR, OFI-Z, micro-skew, and OI-delta indicators. | — | — |
| `strategy/strategy_engine.py` | STRATEGY | 788 | Evaluates entry setups across CRUDEOIL, NATGASMINI, and 13 NSE stocks; runs filter gates and logs every decision. | W: `reports/decisions_*.jsonl` | — |
| `strategy/exits.py` | STRATEGY | 474 | Unified & classic 3-rung exit logic, trailing stops, hard profit targets, SL confirmation ticks, and EOD/EIA flatten rules. | — | — |
| `shadow/shadow_lab.py` | STRATEGY | 979 | Tracks parallel shadow strategies and blocked-gate ghost trades in real time without placing paper/live orders. | R/W: `reports/open_shadows.json`; W: `reports/shadow_entries.jsonl`; W: `reports/shadow_ghosts.jsonl` | — |
| `shadow/shadow_evaluator.py` | STRATEGY | 518 | Evaluates counterfactual exit variants on completed and open trades for parameter calibration. | R/W: `reports/pending_exit_variants.json`; W: `reports/shadow_trades.jsonl` | — |
| `execution/execution_engine.py` | EXECUTION | 172 | Paper/live order fill simulator with 2026 statutory charges (STT/CTT, exchange txn, stamp, SEBI, GST, brokerage). | W: `reports/orders_*.jsonl` | — |
| `execution/position_manager.py` | EXECUTION | 497 | Manages open position lifecycle, tick-level MTM/exit updates, manual/EOD flattens, and closed trade logging. | R/W: `reports/open_positions.json`; W: `reports/trades.jsonl` | — |
| `execution/risk_manager.py` | EXECUTION | 382 | Enforces per-trade risk caps, daily loss locks, max concurrent positions, lot caps, and lane pause rules. | — | — |
| `store:reports_jsonl` | STORE | — | Append-only JSONL logs: `trades.jsonl`, `orders_*.jsonl`, `decisions_*.jsonl`, `checkpoints.jsonl`, `daemon_alerts.jsonl`, `shadow_*.jsonl`. | Append-only JSONL (no SQLite DB in codebase) | — |
| `store:reports_json` | STORE | — | Mutable JSON state: `open_positions.json`, `open_shadows.json`, `pending_exit_variants.json`, `filter_experiments.json`, `daily_summary_*.json`. | JSON state snapshots | — |
| `store:cache` | STORE | — | Daily cached instrument master (`bod_complete_*.json.gz`), NSE F&O ban list (`nse_fo_ban_*.txt`), and `upstox_holidays.json`. | Local daily cache | — |
| `ext:upstox_v3_ws` | EXTERNAL | — | `https://api.upstox.com/v3/feed/market-data-feed/authorize` + binary Protobuf WebSocket stream. | — | `UPSTOX_ACCESS_TOKEN` (via `.env`) |
| `ext:upstox_rest` | EXTERNAL | — | Upstox V3 historical/intraday candles, V2 market holidays, and `complete.json.gz` instrument master. | — | `UPSTOX_ACCESS_TOKEN` (via `.env`) |
| `ext:nse_ban` | EXTERNAL | — | `https://nsearchives.nseindia.com/content/fo/fo_secban.csv` daily F&O ban list. | — | — |
| `ext:telegram` | EXTERNAL | — | `https://api.telegram.org/bot.../sendMessage` daemon alerts & crash notifications. | — | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` |

### Flask Route Surface (`dashboard/paper_dashboard.py` — `127.0.0.1:8501`)

| Method | Route | Location | Purpose |
| :---: | :--- | :--- | :--- |
| **GET** | `/` | `dashboard/paper_dashboard.py:1273` | Renders 6-tab `mcx_dashboard.html` |
| **GET** | `/health` | `dashboard/paper_dashboard.py:1282` | Liveness, feed state, open position/shadow counts |
| **GET** | `/api/state` | `dashboard/paper_dashboard.py:1299` | Full live desk state snapshot (force refresh) |
| **GET** | `/api/stream` | `dashboard/paper_dashboard.py:1303` | 1.5s Server-Sent Events (SSE) live state stream |
| **POST** | `/api/restart` | `dashboard/paper_dashboard.py:1332` | Triggers delayed daemon/dashboard restart (CSRF) |
| **POST** | `/api/lane/pause` | `dashboard/paper_dashboard.py:1347` | Pauses/resumes trading lane (CSRF) |
| **POST** | `/api/position/flatten` | `dashboard/paper_dashboard.py:1360` | Manually flattens a single open position (CSRF) |
| **POST** | `/api/positions/flatten_all` | `dashboard/paper_dashboard.py:1373` | Manually flattens all open positions (CSRF) |
| **GET** | `/api/orders` | `dashboard/paper_dashboard.py:1385` | Reads `orders_*.jsonl` |
| **GET** | `/api/trades` | `dashboard/paper_dashboard.py:1389` | Reads `trades.jsonl` |
| **GET** | `/api/trade/<trade_id>` | `dashboard/paper_dashboard.py:1403` | Single trade detail & attribution |
| **GET** | `/api/trades.csv` | `dashboard/paper_dashboard.py:1415` | CSV export of closed trades |
| **GET** | `/api/day` | `dashboard/paper_dashboard.py:1435` | Intraday summary & decisions |
| **GET** | `/api/portfolio` | `dashboard/paper_dashboard.py:1451` | Portfolio equity & drawdown analytics |
| **GET** | `/api/advisor` | `dashboard/paper_dashboard.py:1467` | Filter/parameter calibration advisor |
| **GET** | `/api/gates` | `dashboard/paper_dashboard.py:1503` | Entry filter gate pass/block statistics |
| **GET** | `/api/params` | `dashboard/paper_dashboard.py:1520` | Current `trading_params.py` values & freeze state |
| **POST** | `/api/params/preview` | `dashboard/paper_dashboard.py:1524` | Dry-run diff preview of parameter edits |
| **POST** | `/api/params/apply` | `dashboard/paper_dashboard.py:1552` | Atomic write + reload of `trading_params.py` (CSRF + freeze lock) |
| **POST** | `/api/experiments/graduate` | `dashboard/paper_dashboard.py:1640` | Closes/graduates active filter experiment (CSRF) |
| **GET** | `/api/checkpoints` | `dashboard/paper_dashboard.py:1657` | Lists saved param checkpoints |
| **POST** | `/api/checkpoints/rollback` | `dashboard/paper_dashboard.py:1661` | Restores prior `trading_params.py` backup (CSRF + freeze lock) |
| **GET** | `/api/logs` | `dashboard/paper_dashboard.py:1690` | Tails `/tmp/mcx_daemon.log` + `daemon_alerts.jsonl` |
| **GET** | `/api/shadow*` | `dashboard/paper_dashboard.py:1705-1737` | 7 shadow lab endpoints (exit/ghost/strategy trades & sessions) |
| **GET** | `/api/decisions` | `dashboard/paper_dashboard.py:1742` | Latest `decisions_*.jsonl` tail |
| **GET** | `/api/performance` | `dashboard/paper_dashboard.py:1746` | Performance attribution report |
| **GET** | `/api/config` | `dashboard/paper_dashboard.py:1750` | Sanitized runtime configuration summary |

### Storage & Schema Architecture Note

- **SQLite Databases**: None (`0` `.db`/`.sqlite` files in active codebase).
- **Event Logs (`reports/*.jsonl`)**: Append-only JSON Lines for `trades.jsonl`, `orders_YYYY-MM-DD.jsonl`, `decisions_YYYY-MM-DD.jsonl`, `checkpoints.jsonl`, `daemon_alerts.jsonl`, `shadow_entries.jsonl`, `shadow_ghosts.jsonl`, and `shadow_trades.jsonl`.
- **State Snapshots (`reports/*.json`)**: Mutable JSON files for `open_positions.json`, `open_shadows.json`, `pending_exit_variants.json`, `filter_experiments.json`, and `daily_summary_YYYY-MM-DD.json`.
- **Daily Cache (`cache/`)**: `bod_complete_YYYY-MM-DD.json.gz`, `nse_fo_ban_YYYY-MM-DD.txt`, and `upstox_holidays.json`.

## 2. Diagnostics, Co-Dependencies & Vulnerability Audit

### Static Health Summary

- **Circular Imports**: **0 detected** across all 33 active Python files (strict DAG).
- **Trivy Security Scan (`mcx-security.json`)**: `Trivy 0.77.0` returned **0 findings** because `requirements.txt` uses unpinned version ranges without a lockfile (see **MED-3**).
- **Audit Breakdown**: **0 Critical**, **3 High**, **4 Medium**, **2 Low**.

### Ranked Findings & Defensive Fixes

### [HIGH-1] HIGH — Predictable Static CSRF Header & No Session Authentication on Destructive POST Endpoints
- **Location**: `dashboard/paper_dashboard.py:73-86, 1332-1384, 1552-1689`
- **Finding**: `_check_csrf()` authorizes state-mutating POST endpoints (`/api/restart`, `/api/lane/pause`, `/api/position/flatten`, `/api/positions/flatten_all`, `/api/params/apply`, `/api/experiments/graduate`, `/api/checkpoints/rollback`) if **either** a static predictable header (`X-Titanium-Action: restart|control|params|flatten|pause`) **or** a matching `Origin`/`Referer` is present. Because the check uses `OR` instead of `AND` and has no per-boot secret token, any local process or misconfigured proxy can flatten all positions, mutate `trading_params.py`, or restart the daemon.
- **Defensive Fix**: Generate a random per-boot token via `secrets.token_urlsafe(32)`, inject it into `mcx_dashboard.html`, require `hmac.compare_digest` validation on `X-Titanium-Token` **and** a same-origin check on all POST routes.

### [HIGH-2] HIGH — Unvalidated Backup Path in Checkpoint Rollback Before Dynamic Python Reload
- **Location**: `dashboard/paper_dashboard.py:1680-1685`
- **Finding**: `api_checkpoints_rollback()` computes `bpath = ROOT_DIR / str(target.get("backup_file", ""))` and copies it over `trading_params.py` before calling `cfg.reload_params()` (which executes `trading_params.py` via `importlib.reload`). In Python `pathlib`, if `backup_file` is an absolute path or contains `..` traversal, `ROOT_DIR / backup_file` escapes `checkpoints/params_history/`.
- **Defensive Fix**: Resolve `allowed_dir = (ROOT_DIR / "checkpoints" / "params_history").resolve()` and `bpath = (ROOT_DIR / str(target.get("backup_file", ""))).resolve()`; enforce `bpath.is_relative_to(allowed_dir)` and `ast.parse()` syntax validation before `shutil.copy2()` and `cfg.reload_params()`.

### [HIGH-3] HIGH — Broad `innerHTML` Usage in Dashboard Frontend Without Content-Security-Policy
- **Location**: `dashboard/static/mcx_dashboard.js` & `dashboard/paper_dashboard.py:1148-1152`
- **Finding**: `mcx_dashboard.js` renders dynamic state, logs (`/api/logs`), and notes via `innerHTML`, and Flask does not attach a `Content-Security-Policy` (CSP) or `X-Content-Type-Options` header. Any unescaped HTML characters from external API errors, daemon logs, or user notes can inject markup into the cockpit DOM.
- **Defensive Fix**: Route every interpolated value through a strict `escHtml()` helper (or use `textContent`/DOM nodes) and add an `@app.after_request` hook setting `Content-Security-Policy: default-src 'self'; object-src 'none'` and `X-Content-Type-Options: nosniff`.

### [MED-1] MEDIUM — Flask Development Server Serving Infinite SSE Streams
- **Location**: `dashboard/paper_dashboard.py:1303-1330, 1856`
- **Finding**: The dashboard runs on Werkzeug's built-in development server (`app.run(..., threaded=True)`) while `/api/stream` holds an infinite `while True: time.sleep(1.5)` generator open for every connected browser tab. Multiple open tabs accumulate persistent threads and compete with synchronous `_build_full_state()` disk reads.
- **Defensive Fix**: Serve `create_app()` with `waitress` (pure-Python WSGI server) or `gunicorn --worker-class gthread`, cap active SSE subscribers (e.g., max 10), and build the state snapshot on a single background publisher thread.

### [MED-2] MEDIUM — Full-File JSONL Scans & Unsynchronized Cross-Thread File Appends
- **Location**: `dashboard/paper_dashboard.py:88-112, 1630-1631`; `execution/position_manager.py`; `strategy/strategy_engine.py`; `shadow/shadow_lab.py`
- **Finding**: The codebase uses zero SQLite databases and instead stores all events in append-only JSONL files and mutable JSON snapshots. `_read_jsonl_all()` and `_read_jsonl_tail()` read entire files into memory on dashboard requests, while concurrent threads append to `checkpoints.jsonl`, `decisions_*.jsonl`, and `trades.jsonl` without a shared lock—risking latency spikes and torn lines as logs grow.
- **Defensive Fix**: Use reverse-seek tailing for `_read_jsonl_tail()`, protect all JSONL appends with a shared per-path `threading.Lock`, use atomic temp-file + `os.replace()` for all JSON snapshots, or migrate high-volume event tables to SQLite with `PRAGMA journal_mode=WAL` and `PRAGMA busy_timeout=5000`.

### [MED-3] MEDIUM — Unpinned Dependency Ranges Prevent Trivy CVE Detection
- **Location**: `requirements.txt:1-4` & `mcx-neon-bundle/mcx-security.json`
- **Finding**: `requirements.txt` specifies loose ranges (`flask>=3.0,<4.0`, `protobuf>=5.27,<7.0`, `websockets>=12.0,<16.0`) without a pinned lockfile. As a result, Trivy 0.77.0 returned an empty scan result with zero audited packages.
- **Defensive Fix**: Generate a pinned lockfile (`pip freeze > requirements.lock` or `pip-compile --generate-hashes`) so Trivy and `pip-audit` can audit exact installed versions and transitive dependencies.

### [MED-4] MEDIUM — Blocking Synchronous `urllib` Calls (15–30s) & Silent Exception Swallowing
- **Location**: `daemon.py:140, 220`; `feed/instrument_resolver.py:170, 299, 323`; `dashboard/paper_dashboard.py:97, 110, 1697`
- **Finding**: Synchronous `urllib.request.urlopen` calls with 15–30s timeouts can stall caller loops if Upstox or NSE archives hang. Separately, JSONL/log readers catch `Exception` and silently continue without surfacing corruption metrics.
- **Defensive Fix**: Ensure all REST calls execute outside `self._state_lock` with bounded retry/backoff, and expose a `parse_errors` counter in `/health` so corrupted JSONL lines are immediately visible.

### [LOW-1] LOW — Fixed `/tmp` Log Paths & Shell-String Subprocess Relaunch
- **Location**: `dashboard/paper_dashboard.py:1692, 1833-1851`; `daemon.py:115, 749, 1447, 1539`
- **Finding**: Logs are written to world-readable `/tmp/mcx_daemon.log` and `/tmp/mcx_dashboard.log`, and `_standalone_restart()` spawns `/bin/bash -c` with a formatted relaunch string (properly `shlex.quote`d, but brittle compared to LaunchAgent restart).
- **Defensive Fix**: Store runtime logs in `~/Library/Logs/mcx-desk/` (`chmod 700`) and delegate restarts to `launchctl kickstart -k gui/$(id -u)/com.titanium.mcx.paper` when running under `launchd`.

### [LOW-2] LOW — 52 Historical Python Snapshots Stored Inside `checkpoints/` Inflate Scans
- **Location**: `checkpoints/2026-12-09_pre_v3.4` through `pre_v4.0`
- **Finding**: 52 archived `.py` files reside in `checkpoints/`, causing AST and repomix scans to index 85 files when only 33 are active v4.0 code/tests.
- **Defensive Fix**: Add `checkpoints` to `EXTRA_IGNORES` in `~/.local/bin/mcx-map` and rely on Git tags/branches for historical snapshots.
