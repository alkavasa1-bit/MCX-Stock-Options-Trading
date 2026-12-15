# AUDIT_CHECKLIST — MCX & Stock Options Trading (Part A Neon Audit)

**Audit Date**: 2026-12-15 (IST)  
**Scope**: `/Users/raj/Desktop/MCX & Stock Options Trading` (strict folder isolation verified)  
**Observation Freeze**: `CODE_FREEZE_UNTIL = "2026-12-24"` (active checkpoint `cp_20261215_post_audit_filters`; frozen parameter values preserved during red-team SSOT & hygiene pass)  
**Live Runtime Status**: Restarted cleanly via `/api/restart` (`PID 75060 -> PID 79534` on `127.0.0.1:8501`, `open_positions == 0`, `open_shadows == 0`, `parse_errors == 0`, `cardJumpPulse == 0`). All runtime, trade-flow, and red-team SSOT hygiene fixes are verified (`FIXED`).

## Section 1 — Security, Access Control & Freeze Governance
- [x] **CSP / Security Headers (`X-Content-Type-Options`, `X-Frame-Options`, `Content-Security-Policy`)**: Verified active in `dashboard/paper_dashboard.py` (`FIXED`).
- [x] **CSRF / Same-Origin / Boot Token (`X-Titanium-Token`)**: Verified active on all state-mutating POST routes (`FIXED`).
- [x] **Rollback Path Traversal Guard (`is_relative_to`)**: Verified active in `api_checkpoints_rollback` (`FIXED`).
- [x] **Observation Freeze Lock (`HTTP 423`)**: Verified active in `api_params_apply` and `api_checkpoints_rollback` through `2026-12-24` (`FIXED`).
- [x] **Zero Secrets / Hardcoded Credentials**: Preflight scan confirmed zero hardcoded broker tokens or API secrets in tracked source files (`CLEAN`).

## Section 2 — Runtime, SRE & Atomic I/O Hardening
- [x] **Atomic `daily_summary_*.json` Persistence**: Replaced `out_path.write_text(...)` in `daemon.py:write_daily_summary` with `core.io_utils.atomic_write_json` (`tmp -> fsync -> os.replace`) (`FIXED`).
- [x] **Atomic NSE F&O Ban Cache Persistence**: Replaced `ban_file.write_text(...)` in `feed/instrument_resolver.py:refresh_ban_and_earnings` with `core.io_utils.atomic_write_text` (`FIXED`).
- [x] **Thread-Safe Per-Path Locked JSONL Appends**: Replaced unsynchronized `.open("a")` appends in `daemon.py` (`daemon_alerts.jsonl`), `execution/execution_engine.py` (`orders_*.jsonl`), and `dashboard/paper_dashboard.py` (`checkpoints.jsonl`) with `core.io_utils.append_jsonl_locked` (`FIXED`).
- [x] **Observable JSONL Parse Errors**: Replaced silent `except Exception: continue` in `dashboard/paper_dashboard.py` (`_read_jsonl_all`, `_read_jsonl_tail`) with `_record_parse_error` counter exposed in `/health` as `"parse_errors"` (`FIXED`).
- [x] **Historical `is_eia_flatten_time` Alert Flood**: Verified already fixed in `core/clock.py:114` (3,760 alerts were historical Dec 11 logs) (`FIXED`).

## Section 3 — Upstox V2/V3 API-First Wiring & Zero-Fallback Retry
- [x] **Official V2/V3 Broker Adapter (`feed/upstox_broker_api.py`)**: Implemented read-only `UpstoxBrokerAPI` covering `GET /v2/charges/brokerage`, `POST /v2/charges/margin`, `GET /v3/user/get-funds-and-margin`, `GET /v2/market/timings/{date}`, `GET /v2/market/status/{exchange}`, and `GET /v3/market-quote/option-greek` (`FIXED`).
- [x] **00:00–05:30 IST `423 Locked` (`UDAPI100072`) Guard**: Pre-flight maintenance window check in `UpstoxBrokerAPI.get_funds_and_margin` prevents hammering Upstox during settlement (`FIXED`).
- [x] **Strict 2-Second Zero-Fallback Retry**: Implemented `retry_live_zero_fallback` raising `LiveDataUnavailableError` instead of fabricating fallback prices (`FIXED`).
- [x] **Optional Broker API Hook**: Added `broker_api` injection to `ExecutionEngine.__init__` without breaking offline PAPER mode tests (`FIXED`).

## Section 4 — Dashboard UI Spec & Visual Hygiene
- [x] **Zero Flicker / Zero Pulse Animations**: Removed `@keyframes cardJumpPulse` and `animation: cardJumpPulse 1.8s ease-out 2;` from `dashboard/static/mcx_dashboard.css`, replacing with calm static border highlight (`150ms`) (`FIXED`).
- [x] **Zero Charts / Zero SVG / Zero Canvas**: Verified `0` `<svg>` and `0` `<canvas>` tags in `dashboard/templates/mcx_dashboard.html` (`CLEAN`).
- [x] **Dark Obsidian Palette & 6-Tab Cockpit**: Preserved existing 6-tab paper cockpit without breaking live SSE or routes (`CLEAN`).

## Section 5 — Real-Data Forensics & Quant Parity
- [x] **Accounting Waterfall Parity (`N=107`)**: Gross `-₹11,733.75` - Charges `₹11,655.14` = Net `-₹23,388.89` (`Diff = 0.0000`) (`VERIFIED`).
- [x] **Top Monetary Failure Modes Quantified**:
  1. `NSE_STOCKS` lane bleed: `-₹20,966.07` (`48t`, 31.2% WR, 89.6% of total desk loss).
  2. `>=0.50R` Green-to-Red reversals: `15/58` (`25.9%`) reversed red for `-₹17,363.00` realized loss.
  3. Unfiltered entry drags: `VWAP_EXTENDED` (`-₹17,776.52`), `EVAPORATING_BID` (`-₹12,655.88`), `LOW_EFFICIENCY` (`-₹11,132.80`), `OPT_BELOW_ATP` (0.0% WR, `-₹5,583.69`), `SPOOFED_BOOK` (`-₹4,926.65`).
- [x] **Plug-and-Play Shadow Cartridge Isolation**: Created `shadow/cartridges/__init__.py` + 1-file `shadow/cartridges/challenger_nucleus_exhaustion.py` passing Delete-File Isolation & `<50ms` determinism (`FIXED`).

## Section 6 — Verification & Legacy Cleanup
- [x] **Temporary Scratch Removed**: `.audit_scratch/` deleted cleanly.
- [x] **macOS Pre-Tools & Syntax Checks**: `plutil -lint`, `bash -n`, `py_compile`, `node --check` verified green.
- [x] **Full Real-Data Unit & Hardening Suite**: `.venv/bin/python -m unittest discover -s tests -q` verified **96/96 tests OK** (`1.405s`).

## Section 7 — End-to-End Trade-Flow Forensic Audit (Feed → Exit → Shadow Lab)
- [x] **ADX14 Warmup Blind Spot (`feed/market_data.py`)**: `_BarSeries.ingest_closed_bar` now populates running `adx14` once `len(_dx_buf) >= 5` (bar 19), closing the bar `25..27` `adx14 == 0` contradiction with `WARMUP_5M_BARS`.
- [x] **G1 Quote Freshness, Lunch/Ignition ADX Bypass & Rolling 5m Duplicate Signals (`strategy/strategy_engine.py`)**: Added per-underlying `u_quote.is_fresh(...)` gate in G1, removed `adx14 == 0` bypass in `LUNCH_CHOP`, normalized rolling 5m `sig_id` to the 5m clock bucket, and routed `decisions_*.jsonl` through `append_jsonl_locked`.
- [x] **Proactive NSE Option Strike Pre-Subscription (`daemon.py`)**: Pre-subscribes ATM/ITM1 CE & PE contracts on underlying ticks to eliminate the 34 `OPT_QUOTE_STALE` rejections on `NSE_STOCKS`.
- [x] **10-Second Premature Bar-Aging Guard (`daemon.py`)**: Added `>= 240.0s` elapsed floor in `_evaluate_5m_clock_guards` so entries at `10:04:50` do not prematurely increment `bars_held` at `10:05:00` and trip `EXIT_DEAD_TRADE`/`EXIT_STALL_TIME`.
- [x] **Depth-Walked `sized_bid` Exit Parity & `u_sl_breach_ticks` Double-Count Fix (`daemon.py`, `execution/position_manager.py`)**: Aligned exit evaluation bid to `book_price(..., SELL, pos.lots)`, added `count_underlying_breach=False` on option ticks when the underlying is subscribed, and fixed `underlying_healthy = (underlying_ltp > 0) and (not u_breached)` so a missing underlying quote never suppresses real option crash stops via micro-stub filtering.
- [x] **Mid-Zone `STAGE1_OFI_SHIELD` (`strategy/exits.py`, `execution/position_manager.py`, `shadow/shadow_lab.py`)**: Added dynamic microstructure floor for `0.55R–1.49R` MFE under severe OFI/book exhaustion to cut the `25.9%` (`-₹17,363`) Green-to-Red reversal bleed.
- [x] **Plug-and-Play Shadow Cartridges Live-Wired (`shadow/cartridges/__init__.py`, `shadow/shadow_lab.py`)**: Fixed Python 3.15 `@dataclass` dynamic module registration (`sys.modules`), wired `discover_cartridges()` end-to-end into `ShadowStrategyLab` (entry, closed-loop tick exit, outcome tracking), and deployed 2 new challengers (`VWAP_SHIELD_BREAKOUT_V1`, `MCX_OFI_SWEEP_FUSION_V1`) alongside `NUCLEUS_EXHAUSTION_V1`.
- [x] **NSE Early-Ignition Chop Bleed Guard (`shadow/shadow_lab.py`)**: Added `OPT_BELOW_ATP` (`ltp < 0.98 * atp`) + scoped ADX/ER guards on `evaluate_intrabar_ignition` to stop the `-₹15,057` `NSE_OFI_EARLY_IGNITION` bleed while keeping flat-range MCX breakouts intact.
- [x] **Regression Coverage (`tests/test_trade_flow_audit.py`)**: Added 6 end-to-end trade-flow regression tests; all 96 tests pass green.

## Section 8 — Red-Team SSOT Reconciliation & Google Code Hygiene Pass (2026-12-15)
- [x] **Pre-Audit Full Backup**: Created `_backups/MCX_Stock_Options_Trading_backup_20261215_0639.tar.gz` (`32 MB`, `3,918` entries) and added `_backups/` to `.gitignore`.
- [x] **Concurrency & Atomic I/O Closure (`core/io_utils.py`, `shadow/shadow_evaluator.py`, `dashboard/filter_governance.py`, `feed/instrument_resolver.py`, `dashboard/paper_dashboard.py`)**: Exposed `get_path_lock` & `atomic_write_bytes`; eliminated remaining raw `.open("a")` / non-atomic writes in `shadow_evaluator.py`, `filter_governance.py`, `instrument_resolver.py`, and `paper_dashboard.py`.
- [x] **Boolean Parsing Bug & Validated Rollback (`dashboard/paper_dashboard.py`)**: Fixed `_render_updated_params_source()` so `"false"`/`"0"`/`"no"`/`"off"` parse as `False` instead of `bool("false") == True`; added `cfg.validate_config(check_env_exists=False)` + automatic atomic revert to `api_checkpoints_rollback`.
- [x] **Unified Log Path SSOT (`ops/com.titanium.mcx.paper.plist`, `ops/install_launchagent.sh`, `dashboard/paper_dashboard.py`)**: Unified LaunchAgent stdout/stderr and `/api/logs` on `~/Library/Logs/mcx-desk/mcx_daemon.log` (with legacy fallback).
- [x] **Zero-Defect Static Hygiene (`execution/execution_engine.py`, `strategy/strategy_engine.py`, `shadow/shadow_lab.py`, `dashboard/analytics.py`, `daemon.py`, `trading_params.py`, `tests/test_trade_flow_audit.py`)**: Removed all 4 unused imports, added structured `log.warning(...)` on silent exception handlers, prefixed unused decision variables, and aligned `FILTER_ACTION` inline comments without altering frozen values.
- [x] **Reverse-Engineering Bundle & Docs SSOT (`mcx-neon-bundle/*`, `NEON_RUNBOOK.md`, `AUDIT_CHECKLIST.md`, `TRIAL_LEDGER.md`)**: Reconciled blueprint, architecture graph, and runbook manifests to exact live counts (`42` active `.py` files = `31` live + `11` tests, `35` Flask routes, `0` deleted `scripts/mcx_monitor.py` refs).
- [x] **Red-Team & Hygiene Regression Suite (`tests/test_redteam_ssot_hygiene.py`)**: Added 9 automated tests enforcing concurrency safety, boolean parsing, rollback validation, CSRF coverage, JS/HTML/Flask contract parity, 0 static hygiene defects, and SSOT bundle parity — **105/105 tests passing green**.
