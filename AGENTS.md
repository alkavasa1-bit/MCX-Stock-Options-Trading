# AGENTS.md — MCX & Stock Options Trading Desk

## 1. Search & Navigation Hygiene
- **Index before reading large files:** Run `.venv/bin/python ops/code_index.py <file> [--grep <name>] [--min-lines N]` to get exact `Lstart-Lend` ranges before reading large `.py`/`.js` files (`daemon.py`, `strategy/strategy_engine.py`, `dashboard/forensics.py`, `dashboard/instrument_lab.py`, `dashboard/paper_dashboard.py`, `dashboard/static/mcx_dashboard.js`, etc.).
- **Grep first, read slices:** Search with ripgrep first and read only the needed line ranges. Never bulk-load ignored dirs (`data/`, `cache/`, `logs/`, `reports/`, `.jsonl`, `.json`, `.csv`) unless asked by exact filename.
- **On-demand architecture map:** Do **not** preload `NODE_MAP.md` on startup. Open `NODE_MAP.md` directly by path only when checking cross-file blast radius or architecture contracts (it is the sole architecture SSOT — do not create `ARCHITECTURE.md`).
- **Explicit UI/protobuf reads:** `mcx_dashboard.js`, `mcx_dashboard.css`, `mcx_dashboard.html`, and `feed/MarketDataFeed_pb2.py` are excluded from broad search; open or index them explicitly only when the task touches UI or feed schema.

## 2. Environment & Runtime Policy
- **Python runtime:** Always use the repo venv `.venv/bin/python` (Python 3.15.2, stdlib `unittest`); never rely on global Python for checks or tests.
- **Externalized runtime state:** Live state, cache, reports, and checkpoints live outside the repo under `TITANIUM_DATA_DIR` (default `~/titanium_data/mcx`); daemon logs live under `~/Library/Logs/mcx-desk/`.
- **Single daemon authority:** `ops/com.titanium.mcx.paper.plist` (`com.titanium.mcx.paper`) is the sole LaunchAgent, running `daemon.py` with the Flask dashboard on `127.0.0.1:8501`.

## 3. Exact Verification Commands
Run after any code, config, UI, or ops change:
```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m py_compile daemon.py trading_params.py core/*.py dashboard/*.py execution/*.py feed/*.py shadow/*.py strategy/*.py ops/code_index.py
.venv/bin/python -m unittest discover -s tests -p "test_*.py"
osascript -l JavaScript -e 'function run(a){ new Function(a[0]); return "OK"; }' "$(cat dashboard/static/mcx_dashboard.js)"
bash -n ops/install_launchagent.sh ops/start_detached.sh && plutil -lint ops/com.titanium.mcx.paper.plist
```

## 4. Hard Safety Boundaries
- **Strict folder isolation:** Keep all reads, edits, and checks inside `/Users/raj/Desktop/MCX & Stock Options Trading` (sole runtime exception: `ops/com.titanium.mcx.paper.plist` sets `TITANIUM_ENV_FILE` to `/Users/raj/Desktop/Intraday Automated Trading/.env` for read-only Upstox token sharing). Never print, log, or commit `.env` secrets.
- **Pure paper-only & universe integrity:** Zero live order, margin, or execution-mode endpoints/flags (`PAPER_ONLY_MODE = True`); preserve `CRUDEOIL`, `NATGASMINI`, `STOCK_UNIVERSE`, and strict backend-vs-dashboard separation (zero P&L/risk math in JS).
- **Safe config & daemon edits:** Never create repo-local `checkpoints/` folders (commit/branch in Git before manual `trading_params.py` edits; live Instrument Lab writes rollback snapshots under `$TITANIUM_DATA_DIR/checkpoints/params_history/`). Never weaken `core/config.py` validators, never run duplicate daemons against `.daemon.lock`, and never rewrite `daemon.py` mid-session.
- **Docs sync:** Keep `NODE_MAP.md` updated after structural/API/ops changes and sync operational notes in `/Users/raj/Desktop/Obsidian /MCX and stock options trading` (`08_Runbooks/Desk_Runbook.md`, `00_Home/Command_Center.md`).
