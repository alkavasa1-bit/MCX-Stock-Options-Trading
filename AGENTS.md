# AGENTS.md — MCX & Stock Options Trading Desk (`v4.7`)

Read [NODE_MAP.md](NODE_MAP.md) first before editing any module, constant, schema, route, or ops script. It is the **single authoritative** architecture, dependency, and blast-radius reference (do not create any separate `ARCHITECTURE.md` or duplicate architecture docs).

## Core Rules
1. **Strict folder isolation:** Keep all reads, edits, and checks inside `/Users/raj/Desktop/MCX & Stock Options Trading` (sole runtime exception: `ops/com.titanium.mcx.paper.plist` points `TITANIUM_ENV_FILE` to `/Users/raj/Desktop/Intraday Automated Trading/.env` for read-only Upstox token sharing).
2. **Pure paper-only & Clean-10 universe:** Zero live order, margin, or execution-mode endpoints/flags; preserve `CRUDEOIL`, `NATGASMINI`, and `STOCK_UNIVERSE`. Take a checkpoint in `checkpoints/params_history/` before editing `trading_params.py`.
3. **Runtime data outside repo:** Runtime files live under `TITANIUM_DATA_DIR` (default `~/titanium_data/mcx`), and logs live under `~/Library/Logs/mcx-desk/`. Do not scan `data/`, `cache/`, `logs/`, `reports/`, `.jsonl`, `.json`, or `.csv` unless asked by exact filename.
4. **Single LaunchAgent & surgical edits:** Keep `ops/com.titanium.mcx.paper.plist` as the sole daemon authority. Do not rewrite `daemon.py` mid-session or mid-calibration.
5. **Token hygiene:** Broad search skips static UI and generated files listed in `.rgignore` / `.geminiignore` (`mcx_dashboard.js`, `mcx_dashboard.css`, `mcx_dashboard.html`, `feed/MarketDataFeed_pb2.py`, fonts, lockfiles). Open them explicitly only when the task requires it.
6. **Obsidian sync:** After any architecture, dashboard, strategy, API, or ops change, keep `NODE_MAP.md` updated as the sole architecture SSOT and sync operational notes in `/Users/raj/Desktop/Obsidian /MCX and stock options trading` (`08_Runbooks/Desk_Runbook.md`, `00_Home/Command_Center.md`).

## Verification Gate
Run all 3 checks (mirrored in `NODE_MAP.md` §1.5) after any code, config, or architecture change:
```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m py_compile daemon.py trading_params.py core/*.py dashboard/*.py execution/*.py feed/*.py shadow/*.py strategy/*.py
osascript -l JavaScript -e 'function run(a){ new Function(a[0]); return "OK"; }' "$(cat dashboard/static/mcx_dashboard.js)"
bash -n ops/install_launchagent.sh ops/start_detached.sh && plutil -lint ops/com.titanium.mcx.paper.plist
```
