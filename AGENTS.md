# AGENTS.md — MCX & Stock Options Trading Desk (`v4.7`)

Read [NODE_MAP.md](NODE_MAP.md) first before editing any module, constant, schema, route, or ops script. It is the single authoritative architecture, dependency, and blast-radius reference.

## Core Rules
1. **Strict folder isolation:** Keep all reads, edits, and checks inside `/Users/raj/Desktop/MCX & Stock Options Trading` (sole runtime exception: `ops/com.titanium.mcx.paper.plist` points `TITANIUM_ENV_FILE` to `/Users/raj/Desktop/Intraday Automated Trading/.env` for read-only Upstox token sharing).
2. **Pure paper-only & Clean-10 universe:** Zero live order, margin, or execution-mode endpoints/flags; preserve `CRUDEOIL`, `NATGASMINI`, and `STOCK_UNIVERSE`. Never edit `trading_params.py` during an active freeze without a checkpoint.
3. **Runtime data outside repo:** Runtime files live under `TITANIUM_DATA_DIR` (default `~/titanium_data/mcx`), and logs live under `~/Library/Logs/mcx-desk/`. Do not scan `data/`, `cache/`, `logs/`, `reports/`, `.jsonl`, `.json`, or `.csv` unless asked by exact filename.
4. **Single LaunchAgent & surgical edits:** Keep `ops/com.titanium.mcx.paper.plist` as the sole daemon authority. Do not rewrite `daemon.py` mid-session or mid-calibration.
5. **Token hygiene:** Broad search skips static UI and generated files listed in `.rgignore` / `.geminiignore` (`mcx_dashboard.js`, `mcx_dashboard.css`, `mcx_dashboard.html`, `feed/MarketDataFeed_pb2.py`, fonts, lockfiles). Open them explicitly only when the task requires it.
6. **Obsidian sync:** After any architecture, dashboard, strategy, API, or ops change, always update the corresponding MCX desk notes in `/Users/raj/Desktop/Obsidian /MCX and stock options trading` (`09_Architecture/Architecture_Overview.md`, `08_Runbooks/Desk_Runbook.md`, `00_Home/Command_Center.md`, `Dashboard.md`) so Obsidian stays 100% in sync with the code.

## Verification Gate
Run all 4 checks (mirrored in `NODE_MAP.md` §1.5) after any code, config, or architecture change:
```bash
TITANIUM_DATA_DIR=/tmp/mcx_verify .venv/bin/python -m unittest discover -s tests -q && rm -rf /tmp/mcx_verify
.venv/bin/python -m py_compile daemon.py trading_params.py core/*.py dashboard/*.py execution/*.py feed/*.py shadow/*.py strategy/*.py
node --check dashboard/static/mcx_helpers.js dashboard/static/mcx_dashboard.js
bash -n ops/install_launchagent.sh ops/start_detached.sh && plutil -lint ops/com.titanium.mcx.paper.plist
```
