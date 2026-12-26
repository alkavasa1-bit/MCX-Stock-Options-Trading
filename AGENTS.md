# AGENTS.md — MCX & Stock Options Trading Desk (`v4.7`)

Read [NODE_MAP.md](NODE_MAP.md) first before editing any module, constant, schema, route, or ops script. It is the single authoritative architecture, dependency, and blast-radius reference.

## Core Rules
1. **Strict folder isolation:** Keep all reads, edits, and checks inside `/Users/raj/Desktop/MCX & Stock Options Trading`.
2. **Pure paper-only & Clean-10 universe:** Zero live order, margin, or execution-mode endpoints/flags; preserve `CRUDEOIL`, `NATGASMINI`, and `STOCK_UNIVERSE`. Never edit `trading_params.py` during an active freeze without a checkpoint.
3. **Runtime data outside repo:** Runtime files live under `TITANIUM_DATA_DIR` (default `~/titanium_data/mcx`), and logs live under `~/Library/Logs/mcx-desk/`. Do not scan `data/`, `cache/`, `logs/`, `reports/`, `.jsonl`, `.json`, or `.csv` unless asked by exact filename.
4. **Single LaunchAgent & surgical edits:** Keep `ops/com.titanium.mcx.paper.plist` as the sole daemon authority. Do not rewrite `daemon.py` mid-session or mid-calibration.
5. **Token hygiene:** Broad search skips static UI and generated files listed in `.rgignore` / `.geminiignore` (`mcx_dashboard.js`, `mcx_dashboard.css`, `mcx_dashboard.html`, `feed/MarketDataFeed_pb2.py`, fonts, lockfiles). Open them explicitly only when the task requires it.

## Verification Gate
Run after any code, config, or architecture change:
```bash
TITANIUM_DATA_DIR=/tmp/mcx_verify .venv/bin/python -m unittest discover -s tests -q && rm -rf /tmp/mcx_verify
```
