# MCX & NSE Stock Options Desk (v4.0) — Master Wiring Blueprint & Security Audit

> **Single Source of Truth (Reconciled 2026-12-15 IST)**: Grounded in active v4.0 runtime source files (`42` active `.py` files: `31` live modules + `11` test suites, `0` circular imports, `0` SQLite databases, `35` Flask routes: `26` GET + `9` POST) plus `mcx-ast-and-schemas.json` and `mcx-security.json`.

## 1. End-to-End Wiring, Flask Plumbing & Data Schema Map

### Architecture & Data-Flow Diagram

```mermaid
flowchart LR
  subgraph UI["Browser Cockpit"]
    Browser["mcx_dashboard.html / JS<br/>(6-Tab Cockpit)"]
  end

  subgraph FLASK["Flask Dashboard (127.0.0.1:8501)"]
    Dash["dashboard/paper_dashboard.py<br/>35 Routes (26 GET, 9 POST, SSE)"]
    Analytics["dashboard/analytics.py"]
    Gov["dashboard/filter_governance.py"]
  end

  subgraph CORE["Core Orchestration & SSOT"]
    Daemon["daemon.py<br/>(24x7 Orchestrator + flock)"]
    Config["core/config.py"]
    Params["trading_params.py<br/>(SSOT Control Plane)"]
    IO["core/io_utils.py<br/>(Atomic Writes + Locked JSONL)"]
    Clock["core/clock.py + core/models.py"]
  end

  subgraph FEED["Market Data & Feed"]
    V3["feed/v3_feed.py + pb2"]
    Resolver["feed/instrument_resolver.py"]
    Mkt["feed/market_data.py"]
    BrokerAPI["feed/upstox_broker_api.py"]
  end

  subgraph STRAT["Strategy & Shadow Lab"]
    Strat["strategy/strategy_engine.py"]
    Exits["strategy/exits.py"]
    ShLab["shadow/shadow_lab.py"]
    ShEval["shadow/shadow_evaluator.py"]
    Carts["shadow/cartridges/*<br/>(3 Plug-and-Play Challengers)"]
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

  Browser -->|SSE + CSRF-Protected POST| Dash
  Dash --> Analytics
  Dash --> Gov
  Dash --> IO
  Dash -->|reload / apply / rollback| Params
  Dash --> Config
  Config --> Params
  Daemon --> Config
  Daemon --> Clock
  Daemon --> IO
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
  Resolver --> IO
  Resolver --> Cache
  Exec --> BrokerAPI
  Exec --> IO
  Daemon --> UpREST
  Daemon --> TG
  Strat --> Mkt
  Strat --> Risk
  Strat --> ShLab
  Strat --> IO
  Pos --> Exits
  Pos --> Exec
  ShLab --> Exits
  ShLab --> Carts
  ShLab --> IO
  ShEval --> Exits
  ShEval --> IO
  IO --> JSONL
  IO --> JSONS
  Dash --> JSONL
  Dash --> JSONS
  Analytics --> JSONL
  Gov --> IO
```

### File-to-Node Manifest (31 Live `.py` Modules + Frontend/Ops)

| File / Node | Layer | Lines | Role | Data Stores (R/W) | Required Env Vars (Names Only) |
| :--- | :--- | :---: | :--- | :--- | :--- |
| `daemon.py` | CORE | 1585 | Primary 24x7 orchestrator: single-instance flock, Upstox V3 WS + REST watchdog, 6-worker candle warmup, strategy/execution/shadow loop, Flask cockpit thread, Telegram alerts, caffeinate. | W: `.daemon.lock`; W: `reports/daemon_alerts.jsonl`; W: `reports/daily_summary_*.json`; R: `reports/trades.jsonl` | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `XPC_SERVICE_NAME` |
| `trading_params.py` | CORE | 488 | Single Source of Truth (SSOT) control plane (`cp_20261215_post_audit_filters`, frozen through `2026-12-24`) for capital, risk, 15-instrument universe, session/EIA windows, filter actions, exit rules, and shadow configs. | R/W: updated atomically by dashboard `/api/params/apply` | — |
| `core/config.py` | CORE | 259 | Dynamic SSOT config loader (`__getattr__` proxy to `trading_params.py`), `.env` resolver (with read-only token fallback), and startup validator. | R: `.env` (read-only); R: `trading_params.py` | `TITANIUM_CORE_DIR`, `TITANIUM_ENV_FILE`, `TITANIUM_LOCK_FILE`, `EXPANSION_EXECUTION_MODE` |
| `core/clock.py` | CORE | 153 | IST timezone clock, MCX summer/winter DST shift calculation, NSE/MCX session & 03:30 IST token-expiry helpers. | — | — |
| `core/io_utils.py` | CORE | 92 | Atomic file persistence (`atomic_write_text`, `atomic_write_json`, `atomic_write_bytes` via PID+TID temp + `fsync` + `os.replace`) and cross-thread/process locked `append_jsonl_locked` + `get_path_lock`. | W: all JSON/text/binary state & JSONL journals | — |
| `core/models.py` | CORE | 334 | Shared typed dataclasses for ticks, bars, signals, positions, orders, trades, and shadow records. | — | — |
| `dashboard/paper_dashboard.py` | FLASK | 2768 | Flask 6-tab Decision-Cockpit server (`127.0.0.1:8501`) exposing 35 routes (26 GET, 9 POST with per-boot `X-Titanium-Token` + same-origin CSRF), 1.5s SSE `/api/stream`, Quant Brief reader, control workbench, and validated atomic rollback handler. | R: `reports/*.jsonl` & `open_*.json`; R: `~/Library/Logs/mcx-desk/mcx_daemon.log`; R/W: `trading_params.py`; W: `checkpoints/params_history/*`; W: `reports/checkpoints.jsonl` | — |
| `dashboard/analytics.py` | FLASK | 884 | Performance metrics, equity curve, per-lane/per-symbol attribution, gate funnel, and Decision Advisor. | R: `reports/trades.jsonl` | — |
| `dashboard/filter_governance.py` | FLASK | 1072 | Filter experiment lock, promotion/graduation governance, and shadow-vs-live gate analytics. | R/W: `reports/filter_experiments.json` (atomic) | — |
| `dashboard/templates/mcx_dashboard.html` | FLASK | — | 6-tab zero-chart dark obsidian browser UI (`mcx_dashboard.html`, `mcx_dashboard.js`, `mcx_dashboard.css`) consuming `/api/stream` SSE and CSRF-protected POST endpoints. | — | — |
| `feed/v3_feed.py` | FEED | 487 | Upstox V3 authorized WebSocket client, protobuf frame decoder, reconnect backoff, and tick queue producer. | — | — |
| `feed/MarketDataFeed_pb2.py` | FEED | 71 | Generated Protobuf schema bindings for Upstox V3 binary market data frames. | — | — |
| `feed/instrument_resolver.py` | FEED | 420 | Downloads & atomically caches Upstox BOD instrument master, holiday calendar, NSE F&O ban list, and resolves active option strikes. | R/W: `cache/bod_complete_*.json.gz`; R/W: `cache/nse_fo_ban_*.txt`; R/W: `cache/upstox_holidays.json`; R: `earnings_blackout.json` | — |
| `feed/market_data.py` | FEED | 714 | In-memory OHLCV bar builder (5m/15m), VWAP/ATP, EMA, ADX/ATR, OFI-Z, micro-skew, and OI-delta indicators. | — | — |
| `feed/upstox_broker_api.py` | FEED | 212 | Optional read-only Upstox V2/V3 broker REST adapter (brokerage, margin, funds with 00:00–05:30 IST `423 Locked` guard, market timings/status, option greeks V3, strict 2s zero-fallback retry). | — | `UPSTOX_ACCESS_TOKEN` (via `.env`) |
| `strategy/strategy_engine.py` | STRATEGY | 791 | Evaluates entry setups across CRUDEOIL, NATGASMINI, and 13 NSE stocks; runs 9-gate filter funnel and logs every decision via locked JSONL. | W: `reports/decisions_*.jsonl` | — |
| `strategy/exits.py` | STRATEGY | 486 | Unified & classic 3-rung exit logic, dynamic `STAGE1_OFI_SHIELD` / `STAGE2_OFI_LOCK` floors, hard profit targets, SL confirmation ticks, and EOD/EIA flatten rules. | — | — |
| `shadow/shadow_lab.py` | STRATEGY | 1120 | Tracks parallel shadow strategies, blocked-gate ghost trades, and plug-and-play Shadow Challenger cartridges in real time without placing paper/live orders. | R/W: `reports/open_shadows.json`; W: `reports/shadow_entries.jsonl`; W: `reports/shadow_ghosts.jsonl` | — |
| `shadow/shadow_evaluator.py` | STRATEGY | 532 | Evaluates counterfactual exit variants on completed and open trades with thread/process-locked JSONL appends and atomic read-modify-write updates. | R/W: `reports/pending_exit_variants.json`; W: `reports/shadow_trades.jsonl` | — |
| `shadow/cartridges/__init__.py` | STRATEGY | 74 | Auto-discovery loader and base contract for delete-file-isolated Shadow Challenger cartridges. | — | — |
| `shadow/cartridges/challenger_nucleus_exhaustion.py` | STRATEGY | 206 | Plug-and-play Shadow Challenger: Nucleus exhaustion & microstructure reversal filter (`NUCLEUS_EXHAUSTION_V1`). | — | — |
| `shadow/cartridges/challenger_vwap_shield_breakout.py` | STRATEGY | 123 | Plug-and-play Shadow Challenger: VWAP-shielded breakout with RS leadership (`VWAP_SHIELD_BREAKOUT_V1`). | — | — |
| `shadow/cartridges/challenger_mcx_ofi_sweep.py` | STRATEGY | 88 | Plug-and-play Shadow Challenger: MCX OFI sweep fusion (`MCX_OFI_SWEEP_FUSION_V1`). | — | — |
| `execution/execution_engine.py` | EXECUTION | 177 | Paper/live order fill simulator with 2026 statutory charges (STT/CTT, exchange txn, stamp, SEBI, GST, brokerage) and optional `UpstoxBrokerAPI` hook. | W: `reports/orders_*.jsonl` | — |
| `execution/position_manager.py` | EXECUTION | 502 | Manages open position lifecycle, depth-walked tick MTM/exit updates, manual/EOD flattens, and closed trade logging. | R/W: `reports/open_positions.json`; W: `reports/trades.jsonl` | — |
| `execution/risk_manager.py` | EXECUTION | 395 | Enforces per-trade risk caps, 8% rolling-capital account daily loss lock, max concurrent positions, lot caps, and lane pause rules. | — | — |
| `ops/com.titanium.mcx.paper.plist` + `ops/*.sh` | OPS | — | macOS LaunchAgent & detached runner writing unified logs to `~/Library/Logs/mcx-desk/mcx_daemon.log` & `mcx_daemon_err.log`. | W: `~/Library/Logs/mcx-desk/mcx_daemon*.log` | — |

*(Plus 6 `__init__.py` package markers across `core/`, `dashboard/`, `execution/`, `feed/`, `shadow/`, `strategy/` = 31 live `.py` modules, and 11 unit/regression suites in `tests/` = 42 active `.py` files.)*

### Flask Route Surface (`dashboard/paper_dashboard.py` — `127.0.0.1:8501`, 35 Routes)

- **26 GET Routes**: `/`, `/health`, `/api/state`, `/api/stream`, `/api/orders`, `/api/trades`, `/api/trade/<trade_id>`, `/api/trades.csv`, `/api/day`, `/api/portfolio`, `/api/advisor`, `/api/gates`, `/api/params`, `/api/checkpoints`, `/api/logs`, `/api/shadow`, `/api/shadow/exit-trades`, `/api/shadow/ghost-trades`, `/api/shadow/strategy-trades`, `/api/shadow/strategies`, `/api/shadow/ghosts`, `/api/shadow/sessions`, `/api/decisions`, `/api/performance`, `/api/config`, `/api/quant-brief`.
- **9 POST Routes (100% CSRF-Protected via `X-Titanium-Token` + Same-Origin `AND` Check)**: `/api/restart`, `/api/lane/pause`, `/api/position/flatten`, `/api/positions/flatten_all`, `/api/params/preview`, `/api/params/apply`, `/api/experiments/graduate`, `/api/checkpoints/rollback`, `/api/quant-brief/dismiss`.

## 2. Diagnostics, Co-Dependencies & Security Audit Status

### Static Health Summary (Verified 2026-12-15)

- **Circular Imports**: **0 detected** across all 42 active Python files (strict DAG).
- **Open High / Medium Vulnerabilities**: **0 High, 0 Medium** (all historical findings resolved and regression-tested in `tests/test_redteam_ssot_hygiene.py`).
- **Static Code Hygiene**: **0** syntax errors, **0** bare `except:`, **0** mutable defaults, **0** duplicate dict keys, **0** `== None`, **0** true empty f-strings (`F541`), **0** unused imports in live code, **0** `eval`/`exec`/`pickle.loads`.

### Resolved Findings Ledger

| ID | Severity | Status | Resolution Verified |
| :--- | :---: | :---: | :--- |
| `HIGH-1` | HIGH | **FIXED** | Per-boot `secrets.token_urlsafe(32)` CSRF token (`X-Titanium-Token`) + same-origin `AND` check enforced on all 9 POST routes. |
| `HIGH-2` | HIGH | **FIXED** | `api_checkpoints_rollback` enforces `is_relative_to(allowed_dir)`, `ast.parse()`, `cfg.validate_config(check_env_exists=False)`, and atomic auto-rollback on error. |
| `HIGH-3` | HIGH | **FIXED** | `@app.after_request` sets `Content-Security-Policy`, `X-Content-Type-Options: nosniff`, and `X-Frame-Options: DENY`. |
| `MED-1` | MEDIUM | **MITIGATED** | Shared 1.5s `_state_cache` + `_gov_cache` prevents redundant disk scans across SSE clients on local single-user loopback `127.0.0.1:8501`. |
| `MED-2` | MEDIUM | **FIXED** | All JSON/text/binary state & cache writes use `core/io_utils.py` (`atomic_write_*` with PID+TID temp + `fsync` + `os.replace`); all JSONL appends and `shadow_evaluator.py` read-modify-writes use `append_jsonl_locked` / `get_path_lock`. |
| `MED-3` | MEDIUM | **FIXED** | Pinned `requirements.lock` generated alongside `requirements.txt`. |
| `MED-4` | MEDIUM | **FIXED** | `parse_errors` counter exposed in `/health`; structured `log.warning(...)` added to `dashboard/analytics.py` and `shadow/shadow_lab.py`. |
| `LOW-1` | LOW | **FIXED** | Unified LaunchAgent plist, installer, detached script, daemon, and `/api/logs` on `~/Library/Logs/mcx-desk/mcx_daemon.log` (`0700`). |
| `LOW-2` | LOW | **FIXED** | `mcx-ast-and-schemas.json` and `mcx-runtime.xml` regenerated strictly from active files (0 `checkpoints/` or `_backups/` pollution), enforced by `test_ssot_bundle_matches_live_codebase`. |
