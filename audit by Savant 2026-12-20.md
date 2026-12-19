# Audit by Savant — 2026-12-20

Adversarial systems + quant pre-audit of `MCX & Stock Options Trading`.
Scope anchored on `NODE_MAP.md`; findings restricted to production `.py`, the core
`tests/` suite, and dashboard files only where a Python→dashboard contract is involved.
No production file was edited.

Method: every item below was reproduced in-memory against the real shipped functions
(no re-implementation), with the full suite baselined first
(`TITANIUM_DATA_DIR=/tmp/mcx_verify_audit .venv/bin/python -m unittest discover -s tests -q`
→ `Ran 170 tests ... OK`). Weak/unproven theories were dropped.

Status legend: `[P]` proven in run 1 · `[P2]` re-proven in the independent second run.

---

## 1. Architecture vs. Reality Drift

### A1. Shadow Lab “parity” with live exits is false for the Rung-3 target `[P][P2]`
- `NODE_MAP.md:38` states Pillar C exit variants run with “`execution/exits.py` parity”.
- Live path: `execution/position_manager.py:346-357` computes `eval_bid = conf_pk` (the
  **2-tick confirmed peak**, `execution/exits.py:35-47`) and passes it into
  `evaluate_three_rung_management`; the Rung-3 exit test
  `execution/exits.py:154-158` (`if live_bid >= rung3_px`) therefore needs the spike to
  persist two ticks.
- Shadow paths pass the **raw bid**: `shadow/shadow_lab.py:353-377` (`_update_shadow_floor`
  → `exits.evaluate_classic_three_rung(..., live_bid, ...)`) and
  `shadow/shadow_evaluator.py:126-184` (`_step_classic_3rung`, line 133).
- Proof (same tick sequence `100,112,117,113,108,105,101`, NSE_STOCK, R=10, R3=116.5):
  - LIVE → `EXIT_RUNG2_FLOOR` at 105.0 (rung 2, locked 107.5, +0.75R)
  - SHADOW → `EXIT_RUNG3_TARGET` at 117.0 (rung 3)
  - With the spike persisted one extra tick (`117,118`): LIVE → `EXIT_RUNG3_TARGET`.
- Blast radius: live runners systematically give back R2-floor→R3 (0.9R NSE, 1.0R MCX) on
  1-tick executable-bid spikes; the Shadow Lab / filter-governance baselines book the R3
  win, biasing every variant-vs-baseline promotion/revert decision toward “variant
  better”.

### A2. `EXECUTION_MODE` is hard-locked in code but startup validation still honors an env var `[P][P2]`
- `core/config.py:164` `EXECUTION_MODE = "PAPER"`; but `core/config.py:383-384`
  (`validate_config`) reads `EXPANSION_EXECUTION_MODE` whenever `execution_mode is None`,
  which is exactly how `daemon.py:242` calls it.
- Proof: with `EXPANSION_EXECUTION_MODE=LIVE`,
  `cfg.validate_config(check_env_exists=False)` raises
  `ConfigValidationError: Invalid EXECUTION_MODE: LIVE`. `core/config.py:195`
  (`reload_params`) always forces `"PAPER"`.
- Blast radius: a stale env var in a shell/LaunchAgent aborts daemon startup (fail-closed
  but silent at market open), and `reload_params` vs `validate_config` disagree on the
  source of truth. (Test `test_id22` locks the env read in, so it is intentional.)
- `structural_changes_to_be_implemented_2026-12-20.md:208-211` claims this env branch was
  purged (`[COMPLETED]`); it was not.

---

## 2. Proven Failure Modes & Root Causes (systems)

### S1. Dead-Trade guard is blind exactly when the option is dead (no bid) `[P][P2]`
- `daemon.py:1539-1542` (`_evaluate_5m_clock_guards`):
  `live_bid = q.bid if (q and q.bid > 0) else (pos.last_live_bid or pos.entry_fill)`.
- `execution/exits.py:181-199` (`check_dead_trade_guard`) needs
  `live_bid <= entry_fill - DEAD_TRADE_LOSS_R * opt_risk_pts` (0.35R).
- Proof: with no bid the guard is called with `live_bid == entry_fill` →
  `check_dead_trade_guard(8, 0.0, 100.0, 100.0, 10.0, NSE_STOCK)` → `None`; with
  `live_bid=96.0` → `EXIT_DEAD_TRADE`.
- Blast radius: an option whose bid has vanished (the real dead-trade case) can only be
  closed by EOD force-mark or the underlying SL; it holds capital and theta for hours.
  The guard is also skipped entirely once `active_rung >= 1`
  (`execution/position_manager.py:401`), so a locked runner that goes dead keeps the
  position open too.

### S2. Multi-lot entries can be approved on 1-lot displayed depth, then be silently dropped `[P][P2]`
- G7 checks only one lot: `strategy/strategy_engine.py:1090-1092`
  (`q.top5_ask_qty < profile.min_depth_lots_mult * qty_mult`).
- Sizing can approve more: `execution/risk_manager.py:547-558` (`max_lots_cap`, 2).
- Fill needs the whole size: `execution/execution_engine.py:88-93`
  (`book_price(quote, contract, order_side, lots)` else `filled_lots = 0`).
- Proof: quote with 500 units (1 lot) at the ask →
  `book_price(..., BUY, 1) == 100.0`, `book_price(..., BUY, 2) == None`,
  `submit_paper_order(..., lots=2, ...)` → `filled_lots=0`, order `REJECTED`.
- `daemon.py:1832-1836` has no fallback when `filled` is False and `defer_commit=True`
  means the signal id was never committed: the signal is lost with no retry, no
  downsize to 1 lot, no decision event.
- Blast radius: missed entries exactly on thin books; the risk engine and the execution
  engine disagree about what is executable.

### S3. Closed-bar age gate silently discards a bar (and its armed setup) `[P][P2]`
- `daemon.py:1795-1799`:
  `close_age = (now - bar.ts - timedelta(minutes=bar.timeframe_min)).total_seconds()`;
  `if not 0 <= close_age <= cfg.MAX_FEED_AGE_SEC: return`.
- Proof with the real `_handle_closed_underlying_bar`: strategy is called at lag 2 s and
  10 s, **not called at lag 11 s or 30 s**.
- Blast radius: any WS stall/reconnect, queue backlog, or slow first post-boundary trade
  loses the whole 5m evaluation for that underlying (closed-bar signal and
  `arm_from_closed_bar` both live behind this gate). No telemetry, no retry, no decision
  event. `daemon.py:1853-1857` only forwards bars as they are produced; the bar is
  already committed to the series and can never be re-evaluated.

---

## 3. Quant Edge Leaks

### Q1. R is not structural risk: `min_opt_risk_pct` inflates 1R, `max_opt_risk_pct` truncates the stop `[P][P2]`
- `core/pricing.py:136-142`:
  `min_opt_risk = max(4*tick, min_opt_pct*ref); raw_r = max(min_opt_risk, min(delta*u_sl_dist, max_opt_pct*ref))`.
- Proof grid (actual function, delta 0.52):

  | profile | premium | ATR | structural `delta*sl_atr*ATR` | R used | effect |
  |---|---|---|---|---|---|
  | CRUDEOIL | 100 | 2 | 1.46 | 7.00 (floor) | underlying stop registers −0.21R |
  | CRUDEOIL | 200 | 5 | 3.64 | 14.00 (floor) | underlying stop registers −0.26R |
  | CRUDEOIL | 20 | 10 | 7.28 | 5.60 (cap) | option stop is 0.77× structural → premature |
  | NSE_STOCK | 100 | 2 | 1.56 | 6.00 (floor) | underlying stop registers −0.26R |

- Blast radius: every R-based control is denominated in the inflated R:
  `net_r` in `trades.jsonl`, `INTRADAY_R_STEPDOWN_THRESH = -1.5`,
  `ROLLING_LOSS_MAX_R = 2.5`, `consec_loss` telemetry, MFE/capture and all rung arms.
  At premium 100/ATR 2 a full underlying stop is ≈ −0.21R, so the rolling-R guard needs
  ≈ 12 such losses to trip (it will never trip inside `max_daily_trades`). In vol
  expansion the cap binds and the option stop is tighter than the structural stop →
  noise stop-outs.
- This is not a parameter opinion: the floor/cap crossover is
  `delta*sl_atr_mult*ATR` vs `min_opt_pct*premium` / `max_opt_pct*premium`.

### Q2. LIVE exhaustion / IV-spike filters silently fail open on fresh option strikes `[P][P2]`
- `strategy/strategy_engine.py:1352-1370`: `range_extreme` requires
  `opt_drift_r is not None`; `strategy/strategy_engine.py:1412-1431`: `IV_SPIKE_PRE5M`
  requires `iv_pre5m_chg_pct is not None`.
- Those values are `None` until the option has ≥5m of observed prices / ≥60s of IV
  (`feed/market_data.py:241-266`, `283-306`, `price_ago` tolerance 60 s; `iv_5m_ready`).
- Proof through the real `evaluate_bar_close` on an NSE_STOCK PDHL breakout at a high
  day-range position with 5m option drift ≈ +30%:
  - no option 5m history → `ALL_GATES_PASSED`, signal APPROVED,
    `opt_drift_5m_r=None`, `iv_pre5m_chg_pct=None`
  - same setup **with** 5m history → `EXHAUSTION_EXTENDED` (blocked)
  - IV history present, `iv_pre5m_chg_pct=13.33` → entry allowed when option micro-skew
    ≥ 0 (`strategy_engine.py:1417-1424` adds an implicit NSE skew gate)
- Blast radius: the filter is LIVE exactly on NSE where new strikes are subscribed on
  the fly (`_presubscribe_drifting_strikes`); a fresh strike has no history precisely
  when a late chase is most likely. The same `None` fail-open exists for
  `MAX_ENTRY_OPT_DRIFT_5M_R` and `IV_SPIKE_PRE5M`.

### Q3. `STAGE1_OFI_SHIELD` arms when the executable bid is unknown `[P][P2]`
- `execution/exits.py:257-262` guards only
  `executable_bid is not None and executable_bid > 0 and executable_bid < shield_px`.
- Caller passes `0.0` on unknown: `daemon.py:1615-1627`
  (`executable_bid=sized_bid or 0.0`), and `execution/position_manager.py:323` keeps 0.0.
- Proof: `apply_dynamic_ofi_floor_to_pos(pos, micro, be_buf, None)` and `(…, 0.0)` both
  arm `STAGE1_OFI_SHIELD` at 100.5 (rung 1); only an explicit bid below the shield
  (99.0) refuses.
- Blast radius: the thin-bid protection is defeated in the thin-bid case; arming also
  sets `active_rung=1` (`exits.py:381-382`), which flips stop confirmation to
  `PROFIT_LOCK_CONFIRM_TICKS=1` (`exits.py:400-404`) → one-tick stops on a position whose
  floor was armed on an unexecutable mark.

### Q4. Tick trail is not persisted: restart erases Shadow exit-variant replay `[P][P2]`
- Written only in memory (`execution/position_manager.py:324-325`, `517`);
  `persist_open_positions` payload (`position_manager.py:528-579`) omits `tick_trail`;
  restore forces `tick_trail_complete=False` (`position_manager.py:158`).
- Proof round-trip: `tick_trail` len 3 → persist → `load_open_positions_from_disk` →
  len 0, `tick_trail_complete=False`.
- Blast radius: any trade held across a daemon restart gets `NO_TICK_TRAIL` for every
  shadow variant (`shadow/shadow_evaluator.py:316-330`) and the V0–V3 comparison for that
  trade is meaningless, with no error surfaced.

### Q5. Blocked ghosts are booked at stale marks `[P][P2]`
- `shadow/shadow_lab.py:527-536`: when the option quote is not fresh,
  `live_bid = pos.last_live_bid or pos.entry_fill`, and `on_underlying_tick` can close the
  ghost at that value (`541-557`).
- Proof: ghost with `last_live_bid=110`, only a 20-minute-old quote, underlying far below
  SL → closed record `exit_fill=109.95, exit_reason=EXIT_UNDERLYING_SL`.
- Blast radius: ghost PnL (Pillar B) feeds `_evaluate_active_experiments` and therefore
  LIVE/SHADOW promotion decisions; a stale mark is indistinguishable from an executable
  exit in the stats.

### Q6. Ghost R uses a different delta fallback than live `[P][P2]`
- `shadow/shadow_lab.py:214-218` → `0.55`; `strategy/strategy_engine.py:1319-1323` →
  `0.52` (ATM) / `0.64` (ITM-1).
- Proof (ATR 4, ask 30, NSE): live ATM R = 3.10, live ITM1 R = 3.85, ghost R = 3.30.
- Blast radius: ghost `net_r` is not on the live R scale (−6%…+17% per trade), so
  variant/ghost expectancy comparisons are biased whenever the feed lacks delta.

---

## 4. Silent Blind Spots & Test Gaps

- `[P]` No test covers the live-vs-shadow R3 asymmetry (A1): `test_shadow_lab_hard_profit_target_and_1tick_profit_lock_parity`
  and `test_defect_19_shadow_lab_and_evaluator_exit_parity` compare shadow to shadow,
  never to `PositionManager.on_tick`.
- `[P]` No test covers the 10 s closed-bar drop (S3); the daemon tests call bar handlers
  with fresh timestamps only.
- `[P]` No test covers the 1-lot-depth → 2-lot-entry gap (S2); G7 and sizing are tested
  separately.
- `[P]` No test covers the R-floor/cap dominance (Q1): `test_anti_chase_filters_and_min_opt_risk_floor`
  asserts the floor exists, not that it swamps structural risk.
- `[P]` No test covers `STAGE1_OFI_SHIELD` with `executable_bid=0.0` (Q3).
- `[P]` No test covers tick-trail restart loss (Q4); `test_f8_f9_merge_only_and_5m_bucket_persistence`
  checks 5m buckets, not the trail.
- `[P]` Breakeven classification is inconsistent: `dashboard/analytics.py:171-179`
  counts `net == 0` as a loss, while `execution/risk_manager.py:107-124` excludes it.
  Win-rate/payoff on the dashboard therefore disagree with the risk engine for the same
  ledger.
- `[P]` The 5m clock guard increments `bars_held` after 240 s, not a full 5m
  (`daemon.py:1530`), so `dead_trade_max_bars=4` on NATGASMINI fires after ≈16 min.

---

## 5. Lean, Feed-Driven Upgrade Blueprint (no bloat, no fabricated fallbacks)

1. **One exit evaluator for live and shadow.** Add an explicit
   `target_uses_confirmed_peak: bool` to `evaluate_classic_three_rung` and call it with
   `True` from `position_manager` and `False` (or `True`, but consistently) from
   `shadow_lab`/`shadow_evaluator`. Then `V0_BASELINE` is a real baseline.
   Files: `execution/exits.py`, `execution/position_manager.py`, `shadow/shadow_lab.py`,
   `shadow/shadow_evaluator.py`, `tests/test_strategy_and_exits.py`.
2. **Separate structural risk from economic risk.** Keep `opt_risk_pts` for the stop,
   but persist `structural_risk_pts = delta*u_sl_dist` and use it for `net_r`,
   stepdown and rolling-loss denominators (or clamp `min_opt_risk_pct` influence to the
   stop only). Files: `core/pricing.py`, `core/models.py`,
   `execution/position_manager.py`, `execution/risk_manager.py`.
3. **Make filter warmup fail-closed** for LIVE filters: if `opt_drift_5m_r` /
   `iv_pre5m_chg_pct` is `None` and the filter action is `LIVE`, treat as triggered
   (or emit a `FILTER_WARMUP_BLIND` decision) instead of passing.
   Files: `strategy/strategy_engine.py`, `feed/market_data.py`.
4. **Kill the entry-side “0 bid means healthy” substitution**: pass
   `live_bid=None`/`last_known` separately and let `check_dead_trade_guard` use a
   bar-close basis when no executable bid exists.
   Files: `daemon.py`, `execution/exits.py`, `execution/position_manager.py`.
5. **Downsize-or-retry on unfilled entry:** if `submit_paper_order` returns 0 lots,
   retry at 1 lot or emit `REJECTED_EXECUTION`; never drop a risk-approved signal.
   Files: `daemon.py`, `execution/execution_engine.py`, `execution/risk_manager.py`.
6. **Persist `tick_trail` (bounded) in `open_positions.json`** or mark the trade
   `variant_blind=True` so governance excludes it. Files: `execution/position_manager.py`,
   `shadow/shadow_evaluator.py`.
7. **Queue closed bars, don't drop them:** when `close_age > MAX_FEED_AGE_SEC`, still
   evaluate once with an explicit `late=True` decision event (or requeue), instead of
   returning silently. Files: `daemon.py`, `strategy/strategy_engine.py`.
8. **Freshness-gate shadow marks:** in `on_underlying_tick`, never close a ghost at
   `last_live_bid`; set `pending_exit_reason` and let a fresh quote or EOD force-mark
   close it. Files: `shadow/shadow_lab.py`.
9. **Single delta fallback constant** shared by live and shadow sizing.
   Files: `strategy/strategy_engine.py`, `shadow/shadow_lab.py`, `core/pricing.py`.

---

## 6. Dependency-Ordered Fix Sequence (stop before touching anything)

> Do not edit `trading_params.py` while `CODE_FREEZE_UNTIL = 2027-01-12` is active.

1. `core/pricing.py` (pure helpers) → 2. `execution/exits.py` (pure exit math) →
3. `execution/position_manager.py` → 4. `shadow/shadow_lab.py` →
5. `shadow/shadow_evaluator.py` → 6. `daemon.py` → 7. `strategy/strategy_engine.py` →
8. `feed/market_data.py` → 9. `core/models.py` → 10. dashboard readers only if payload
keys change (`dashboard/paper_dashboard.py`, `dashboard/analytics.py`,
`dashboard/static/mcx_dashboard.js`) → 11. `tests/test_strategy_and_exits.py`,
`tests/test_execution_and_risk.py`, `tests/test_shadow_and_governance.py`,
`tests/test_feed_and_broker.py`.

Each step is safe only after the previous step keeps
`TITANIUM_DATA_DIR=/tmp/mcx_verify .venv/bin/python -m unittest discover -s tests -q` green.

---

## Appendix — Second-run revalidation

Independent re-run against the same shipped functions with different inputs (CRUDEOIL
instead of NSE for A1, delta 0.64 for Q1, different option drift for Q2, 35-minute stale
ghost mark for Q5, 12-bar dead trade for S1). `15/15 revalidated`:

```text
PASS  A1 live-vs-shadow R3 asymmetry (CRUDEOIL)  live=(108.0, 'EXIT_RUNG2_FLOOR') shadow=(119.0, 'EXIT_RUNG3_TARGET')
PASS  A1 same spike persisted 2 ticks -> live R3  (120.0, 'EXIT_RUNG3_TARGET')
PASS  A2 validate_config honors env despite PAPER lock
PASS  S1 dead-trade guard blind at entry-priced fallback
PASS  S2 1-lot depth passes G7 check but 2-lot fill rejects
PASS  S3 closed-bar evaluated at lag=10s
PASS  S3 closed-bar evaluated at lag=11s
PASS  Q1 R floor dominates structural at premium=200 ATR=5 delta=.64  R=14.0 structural=4.48 -> -0.32R max underlying loss
PASS  Q2 exhaustion fails open without option 5m history  no_hist=ALL_GATES_PASSED with_hist=EXHAUSTION_EXTENDED
PASS  Q3 shield arms on unknown executable bid, refuses only explicit low bid
PASS  Q4 tick trail lost across restart
PASS  Q5 ghost books a 35-minute-old mark  [(110.9, 'EXIT_UNDERLYING_SL')]
PASS  Q6 ghost R != live R on delta fallback  ghost=3.1 live_atm=2.9
PASS  breakeven counted as loss on dashboard, not in risk engine  analytics_losses=1 risk_losses=0
PASS  5m guard increments bars_held after 241s  bars_held=1
```

Full suite re-run after the audit: `Ran 170 tests ... OK`.
No production file was modified; `audit by Savant 2026-12-20.md` is the only file created
in the repository.

**Awaiting go-ahead before any code change.**

