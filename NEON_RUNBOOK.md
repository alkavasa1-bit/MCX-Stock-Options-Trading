# NEON_RUNBOOK — MCX & Stock Options Trading

**Generated**: 2026-12-15 (IST)  
**Target Folder**: `/Users/raj/Desktop/MCX & Stock Options Trading` (strict folder isolation — zero sibling folders touched)  
**Active Observation Freeze**: `CODE_FREEZE_UNTIL = "2026-12-24"` (`trading_params.py:18`, active checkpoint `cp_20261215_post_audit_filters` with `ACCOUNT_MAX_DAILY_LOSS_PCT = 0.08` and post-audit filter modes; frozen values preserved during red-team hygiene pass)  
**Live Daemon**: Cleanly restarted via `/api/restart` (`PID 51752 -> PID 75060` on `127.0.0.1:8501`), `reports/open_positions.json == {}`, `/health` verified live (`ok: true`, `parse_errors: 0`, `cardJumpPulse: 0`)

---

## Execution Status Tracker

- [x] **Step 0 — Ground Truth Lock & 100% File Manifest**: Verified git HEAD (`0609085`), baseline tests (`85 OK`), open positions (`{}`), and enumerated 100% of files on disk (`123` files post-hardening).
- [x] **Part A — Code, Runtime, SRE, Upstox API-First & UI Hardening**:
  - Created `core/io_utils.py` (`atomic_write_text`, `atomic_write_json`, `append_jsonl_locked`).
  - Hardened `daemon.py`, `feed/instrument_resolver.py`, `execution/execution_engine.py`, `dashboard/paper_dashboard.py` (`parse_errors` in `/health`), and `dashboard/static/mcx_dashboard.css` (removed `@keyframes cardJumpPulse`).
  - Created `feed/upstox_broker_api.py` (V2/V3 brokerage, margin, funds with 00:00–05:30 IST `423 Locked` / `UDAPI100072` guard, market timings/status, option greeks V3, strict 2-second zero-fallback retry).
  - Created `AUDIT_CHECKLIST.md`.
- [x] **Part B — Quant Leak Forensics, Hostile Kill-Gate & Plug-and-Play Shadow Challenger**:
  - Audited `reports/trades.jsonl` (`N=107`, Net `-₹23,388.89`, Waterfall Diff `0.0000`), `reports/shadow_trades.jsonl` (6 exit variants), `reports/shadow_entries.jsonl` (12 parallel strategies), and `reports/shadow_ghosts.jsonl` (`N=274`).
  - Logged all trials & rejections in `TRIAL_LEDGER.md` and `GRAVEYARD.md`.
  - Deployed isolated 1-file plug-and-play Shadow Challenger: `shadow/cartridges/__init__.py` + `shadow/cartridges/challenger_nucleus_exhaustion.py` (Regime Gate + 3-Pillar `<50ms` Orthogonal Confluence + Closed-Loop 3-Sensor G2R Exit Hazard Controller + Online CUSUM Drift Governor).
- [x] **Final Legacy Cleanup & Full-Green Verification**:
  - Created `tests/test_neon_hardening.py` covering all Part A + Part B invariants and real-data regressions.
  - Verified Delete-File Isolation on `challenger_nucleus_exhaustion.py`.
  - Removed `.audit_scratch/` completely.
  - Verified `plutil -lint`, `bash -n`, `py_compile`, `node --check`, and 100% green `unittest discover -s tests`.

---

## 100% On-Disk File Manifest (123 Files)

*(Excludes `.git/`, `.venv/`, `__pycache__/`, and `.DS_Store`)*

### Root (10 files)
1. `AGENTS.md`
2. `AUDIT_CHECKLIST.md` *(created in Part A)*
3. `GRAVEYARD.md` *(created in Part B)*
4. `NEON_RUNBOOK.md` *(this file)*
5. `TRIAL_LEDGER.md` *(created in Part B)*
6. `audit_by_deepseek.md`
7. `daemon.py` *(hardened in Part A)*
8. `requirements.lock`
9. `requirements.txt`
10. `trading_params.py` *(frozen through 2026-12-24 — untouched)*

*(Note: 10 files at root)*

### `cache/` (5 files)
11. `cache/bod_complete_2026-12-11.json.gz`
12. `cache/bod_complete_2026-12-14.json.gz`
13. `cache/nse_fo_ban_2026-12-11.txt`
14. `cache/nse_fo_ban_2026-12-14.txt`
15. `cache/upstox_holidays.json`

### `checkpoints/` (35 files)
16. `checkpoints/2026-12-11_pre_security_hardening/core/__init__.py`
17. `checkpoints/2026-12-11_pre_security_hardening/core/clock.py`
18. `checkpoints/2026-12-11_pre_security_hardening/core/config.py`
19. `checkpoints/2026-12-11_pre_security_hardening/core/models.py`
20. `checkpoints/2026-12-11_pre_security_hardening/daemon.py`
21. `checkpoints/2026-12-11_pre_security_hardening/dashboard/__init__.py`
22. `checkpoints/2026-12-11_pre_security_hardening/dashboard/analytics.py`
23. `checkpoints/2026-12-11_pre_security_hardening/dashboard/filter_governance.py`
24. `checkpoints/2026-12-11_pre_security_hardening/dashboard/paper_dashboard.py`
25. `checkpoints/2026-12-11_pre_security_hardening/execution/__init__.py`
26. `checkpoints/2026-12-11_pre_security_hardening/execution/execution_engine.py`
27. `checkpoints/2026-12-11_pre_security_hardening/execution/position_manager.py`
28. `checkpoints/2026-12-11_pre_security_hardening/execution/risk_manager.py`
29. `checkpoints/2026-12-11_pre_security_hardening/feed/MarketDataFeed_pb2.py`
30. `checkpoints/2026-12-11_pre_security_hardening/feed/__init__.py`
31. `checkpoints/2026-12-11_pre_security_hardening/feed/instrument_resolver.py`
32. `checkpoints/2026-12-11_pre_security_hardening/feed/market_data.py`
33. `checkpoints/2026-12-11_pre_security_hardening/feed/v3_feed.py`
34. `checkpoints/2026-12-11_pre_security_hardening/requirements.txt`
35. `checkpoints/2026-12-11_pre_security_hardening/scripts/mcx_monitor.py`
36. `checkpoints/2026-12-11_pre_security_hardening/shadow/__init__.py`
37. `checkpoints/2026-12-11_pre_security_hardening/shadow/shadow_evaluator.py`
38. `checkpoints/2026-12-11_pre_security_hardening/shadow/shadow_lab.py`
39. `checkpoints/2026-12-11_pre_security_hardening/strategy/__init__.py`
40. `checkpoints/2026-12-11_pre_security_hardening/strategy/exits.py`
41. `checkpoints/2026-12-11_pre_security_hardening/strategy/strategy_engine.py`
42. `checkpoints/2026-12-11_pre_security_hardening/tests/test_audit_fixes.py`
43. `checkpoints/2026-12-11_pre_security_hardening/tests/test_feed_execution_audit.py`
44. `checkpoints/2026-12-11_pre_security_hardening/tests/test_filter_governance.py`
45. `checkpoints/2026-12-11_pre_security_hardening/tests/test_full_pipeline.py`
46. `checkpoints/2026-12-11_pre_security_hardening/tests/test_stage1_contracts.py`
47. `checkpoints/2026-12-11_pre_security_hardening/tests/test_titanium_parity.py`
48. `checkpoints/2026-12-11_pre_security_hardening/tests/test_v4_elevation.py`
49. `checkpoints/2026-12-11_pre_security_hardening/trading_params.py`
50. `checkpoints/params_history/trading_params_20261213_active.py`

### `core/` (5 files)
51. `core/__init__.py`
52. `core/clock.py`
53. `core/config.py`
54. `core/io_utils.py` *(created in Part A)*
55. `core/models.py`

### `dashboard/` (9 files)
56. `dashboard/__init__.py`
57. `dashboard/analytics.py`
58. `dashboard/filter_governance.py`
59. `dashboard/paper_dashboard.py` *(hardened in Part A)*
60. `dashboard/static/fonts/Inter-Medium.woff2`
61. `dashboard/static/fonts/Inter-Regular.woff2`
62. `dashboard/static/mcx_dashboard.css` *(hardened in Part A)*
63. `dashboard/static/mcx_dashboard.js`
64. `dashboard/templates/mcx_dashboard.html`

### `execution/` (4 files)
65. `execution/__init__.py`
66. `execution/execution_engine.py` *(hardened in Part A)*
67. `execution/position_manager.py`
68. `execution/risk_manager.py`

### `feed/` (6 files)
69. `feed/MarketDataFeed_pb2.py`
70. `feed/__init__.py`
71. `feed/instrument_resolver.py` *(hardened in Part A)*
72. `feed/market_data.py`
73. `feed/upstox_broker_api.py` *(created in Part A)*
74. `feed/v3_feed.py`

### `mcx-neon-bundle/` (6 files)
75. `mcx-neon-bundle/NEON_PROMPT.txt`
76. `mcx-neon-bundle/mcx-ast-and-schemas.json`
77. `mcx-neon-bundle/mcx-blueprint-and-audit.md`
78. `mcx-neon-bundle/mcx-graph.html`
79. `mcx-neon-bundle/mcx-runtime.xml`
80. `mcx-neon-bundle/mcx-security.json`

### `ops/` (3 files)
81. `ops/com.titanium.mcx.paper.plist`
82. `ops/install_launchagent.sh`
83. `ops/start_detached.sh`

### `reports/` (22 files)
84. `reports/checkpoints.jsonl`
85. `reports/daemon_alerts.jsonl`
86. `reports/daily_summary_2026-12-09.json`
87. `reports/daily_summary_2026-12-10.json`
88. `reports/daily_summary_2026-12-11.json`
89. `reports/daily_summary_2026-12-13.json`
90. `reports/daily_summary_2026-12-14.json`
91. `reports/decisions_2026-12-09.jsonl`
92. `reports/decisions_2026-12-10.jsonl`
93. `reports/decisions_2026-12-11.jsonl`
94. `reports/decisions_2026-12-14.jsonl`
95. `reports/open_positions.json`
96. `reports/open_shadows.json`
97. `reports/orders_2026-12-09.jsonl`
98. `reports/orders_2026-12-10.jsonl`
99. `reports/orders_2026-12-11.jsonl`
100. `reports/orders_2026-12-14.jsonl`
101. `reports/pending_exit_variants.json`
102. `reports/quant_briefs/2026-12-11.md`
103. `reports/shadow_entries.jsonl`
104. `reports/shadow_ghosts.jsonl`
105. `reports/shadow_trades.jsonl`
106. `reports/trades.jsonl`

### `shadow/` (5 files)
107. `shadow/__init__.py`
108. `shadow/cartridges/__init__.py` *(created in Part B)*
109. `shadow/cartridges/challenger_nucleus_exhaustion.py` *(created in Part B)*
110. `shadow/shadow_evaluator.py`
111. `shadow/shadow_lab.py`

### `strategy/` (3 files)
112. `strategy/__init__.py`
113. `strategy/exits.py`
114. `strategy/strategy_engine.py`

### `tests/` (9 files)
115. `tests/test_audit_fixes.py`
116. `tests/test_feed_execution_audit.py`
117. `tests/test_filter_governance.py`
118. `tests/test_full_pipeline.py`
119. `tests/test_neon_hardening.py` *(created in Part A/B)*
120. `tests/test_ops_hardening.py`
121. `tests/test_stage1_contracts.py`
122. `tests/test_titanium_parity.py`
123. `tests/test_v4_elevation.py`

*(Total tracked/active files enumerated above: 123 files; exact count verified by `find` post-cleanup.)*
