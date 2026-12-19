# System Cleanup Playbook — 2026-12-19

**Reference Blueprint:** Derived from the Titanium (`Intraday Automated Trading`) cleanup and hardening run (49/49 audit issues closed, 386/386 tests green). Use this exact sequence on **MCX & Stock Options Trading** so we strip unused bloat first, avoid fixing dead code, and keep every connected file in sync.

---

## Core Operating Rules
1. **Map First, Edit Second:** Read `NODE_MAP.md` first (or regenerate it via an AST mapper script) before opening or editing any code file. Never guess blast radius.
2. **Exclude Heavy Data:** Never read or scan `data/`, `cache/`, `logs/`, `snapshots/`, `.sqlite`, `.jsonl`, or `.csv` files unless explicitly needed by exact filename.
3. **Purge Before Fixing:** Strip overengineered/unused modules first — bugs inside dead code vanish automatically instead of wasting fix cycles.
4. **1 Issue / 1 Bucket at a Time:** Never do blind mega-passes. Finish one cleanup bucket or bug, verify with `.venv/bin/python -m pytest -q`, then move to the next.
5. **Obsidian Yes, Google Drive No:** Keep Obsidian vault/archive sync intact (if used); purge any Google Drive (`gdrive` / `rclone` / `drive_context`) sync scripts, plists, and verifiers.

---

## Step-by-Step Cleanup Architecture

### Phase 1 — Dependency Map & Baseline Triage
- Refresh `NODE_MAP.md` via AST script to get exact module line counts, incoming/outgoing imports, routes, and callers.
- Check `git log` against the last known profitable/stable commit to separate **core live-execution bugs** from **post-baseline overengineering**.
- Bucket every module into:
  - **Core Live Path:** Feed, strategy signals, exits/risk, execution/broker, state store.
  - **Active UI & Ops:** Live dashboard routes/widgets, Obsidian/cloud backup, active LaunchAgents.
  - **Zero Live Impact (Purge/Archive Candidates):** Unwired ML pipelines, overlapping diagnostics/forensics, dead shadow code, retired `gdrive` sync.

### Phase 2 — Purge Unused & Overengineered Bloat (Bucket by Bucket)
1. **Unwired ML / Research Pipelines:** If an ML pipeline or research script is not wired into live entries/exits (or has train/serve skew), move it to the external ML Sandbox folder and purge all imports, dashboard widgets, and test references from this repo.
2. **Overlapping Analytics / Forensics / Advisor Layers:** Consolidate overlapping diagnostic/what-if/forensic scripts down to the single layer the live desk and dashboard actually read; delete the rest.
3. **Dead Shadow / Challenger Shells:** Remove unpromoted shadow playbooks, dead API routes, and empty HTML/JS dashboard panels.
4. **Google Drive (`gdrive`) Sync:** Delete any `drive_context_builder`, `gdrive_autosync.sh`, `gdrive` LaunchAgent `.plist` files, and Drive upload/verifier functions. Keep Obsidian + GCS/BigQuery sync intact.
5. **Dead Hooks & Stale Cache:** Check event-bus/hook registrations against `NODE_MAP.md` — remove only confirmed 0-caller hooks (never delete hooks called dynamically). Clear stale `__pycache__` directories.

### Phase 3 — Surgical Bug Fixing (1-by-1 in `ISSUES.md`)
- Track all remaining verified bugs in `ISSUES.md` grouped by subsystem:
  1. Engine, Arbitration & State Store
  2. Exits, Risk & Shadow Engine
  3. Execution & Broker API
  4. Strategy & Signals
  5. Dashboard & API Contracts
  6. Utils, Views & Ops/Sync
- For each issue: trace every caller/connected file in `NODE_MAP.md` → apply surgical fix → run targeted + full `.venv/bin/python -m pytest -q` → mark `[x]` (or `[VANISHED]` if removed in Phase 2).

### Phase 4 — Final Verification & Hygiene Gate
1. Run a repo-wide `grep` for stray references to every deleted file, route, hook, and constant.
2. Regenerate `NODE_MAP.md` so the architecture map reflects the cleaned codebase 1-to-1.
3. Run full `.venv/bin/python -m pytest -q` until 100% green.
4. Unload any retired macOS LaunchAgents from `~/Library/LaunchAgents` via the repo's LaunchAgent sync script.
5. Log all deleted and updated connected files.

---

## Initial MCX & Stock Options Repo Candidates to Inspect First (via `NODE_MAP.md`)
- `drive_context/` & `ops/` — inspect for Google Drive sync scripts, `drive_context_builder`, and `com.mcx.gdrive.autosync.plist` references to purge (keeping Obsidian intact).
- `shadow/` — check which shadow challengers/playbooks are actively used vs. dead weight.
- `full_trading_bundle.txt` — check if it is a stale generated dump that should be ignored or removed.
- `dashboard/` & `daemon.py` — check for unused routes, dead shadow panels, or 0-caller hooks.
