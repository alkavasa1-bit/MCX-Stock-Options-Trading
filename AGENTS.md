# AGENTS.md — MCX & NSE Stock Options Trading Desk (v4.0)

## 1. STRICT FOLDER ISOLATION
When working in `/Users/raj/Desktop/MCX & Stock Options Trading`, NEVER read, modify, or reference sibling folders on Desktop (`Intraday_v2`, `Crypto`, `Intraday Automated Trading`, `Logictics Sample`). All edits, config snapshots, and audits stay strictly inside this repository.

## 2. NON-NEGOTIABLE ARCHITECTURE & GOVERNANCE LAWS
1. **Parameter Freeze & Safe Editing (`trading_params.py`):**
   - Never silently edit `trading_params.py` during an active calibration freeze window without taking a timestamped snapshot under `checkpoints/` first.
   - Preserve the 15-instrument universe (MCX Crude Oil, Natural Gas + NSE Stock Options) and split engine/dashboard boundaries.
2. **Primary Truth Lives in JSONL Reports (`reports/`):**
   - Trade decisions, daily summaries, and daemon alerts are logged in `reports/daily_summary_*.json`, `reports/decisions_*.jsonl`, and `reports/daemon_alerts.jsonl`.
   - Always reconcile `shadow/` evaluations (`shadow_evaluator.py`, `shadow_lab.py`) against main decisions before promoting parameter changes.
3. **Single LaunchAgent Authority (`ops/`):**
   - Keep exactly one canonical plist (`ops/com.titanium.mcx.paper.plist`) active—never run duplicate paper daemons against the same `.daemon.lock`.
4. **No Mid-Calibration Rewrites:**
   - Do not refactor `daemon.py` into a new framework mid-session or mid-calibration; apply only surgical, test-backed fixes until the calibration window closes.

## 3. MANDATORY VERIFICATION GATE
Before finishing ANY code or parameter change, run and pass:
```bash
.venv/bin/python -m unittest discover -s tests -q
```
