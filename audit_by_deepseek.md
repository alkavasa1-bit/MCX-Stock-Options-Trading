# Audit by DeepSeek

**Subject:** Forensic audit of the paper trading book, the NSE OFI post-mortem, and the specification for a forward validation harness
**Repository:** `/Users/raj/Desktop/MCX & Stock Options Trading`
**Audit date:** 2026-12-14
**Data window:** 2026-12-09 → 2026-12-14 (4 sessions)
**Mode:** Read-only analysis. No strategy, parameter, daemon, or test file was modified. This file is the only artifact created.
**Code state:** `CODE_FREEZE_UNTIL = "2026-12-24"`, `PAPER_ONLY_LOCK = True`

---

## 0. TL;DR

1. The book lost **₹22,803** over the 106 logged paper trades. That is not a strategy failure — it is **37 good trades subsidising 69 bad ones**. The log and the Dec 9 daily summary disagree: the summary contains **19 more trades (-₹3,934.31)**, implying **-₹26,737.20 over 125 trades** for this snapshot (**-₹27,323.20 / 126** including trade #107). The logs agree with each other and the summary is the outlier, so the 107-trade log remains the primary book and 125/126 is a sensitivity case. Section 16.1 explains why.
2. A six-cell allowlist ("the core book") made **+₹23,421** on 37 trades, 59.5% win rate, **PF 2.58**, max drawdown **₹6,235**, and was **positive in 3 of 4 sessions** after removing its best day.
3. The loss is almost entirely two NSE setups: **OFI_EARLY_IGNITION (-₹27,107)** and **DONCHIAN_5M (-₹8,492)**. NSE OFI lost money in **every logged session**, on **both sides**, in **both independent implementations** (live book and shadow lab), under **all six exit variants**, and under **every tag filter with n ≥ 8**. It should be archived, but the live dispatch still trades it: `daemon.py:1208` calls `evaluate_intrabar_ignition` for every profile, and the Dec 14 LT trade and trade #107 are live OFI. See 16.5. The Dec 9 machine log starts at 19:11, so the "every session" claim is conditional on the surviving log (16.1).
4. The exit is the second leak, but **narrower than it looks**. On the core book, **V2_WIDE_RUNNER** made **+₹34,394** vs V0's +₹23,421 in the **raw replay**, stayed positive after deleting its three best trades (+₹10,472), and was positive on 3 of 4 sessions. That raw table is contaminated: 30–44 of 106 rows per variant are non-final (`NO_TICK_TRAIL`, `MARK_AT_BASE_EXIT`, `TRACKING_POST_EXIT`). On the **final-only** subset, V2's core is **+₹27,821 vs V0 +₹16,848** on the same 27 trades, with ex-top-3 **+₹4,710**, not +₹10,472. **V5_NO_TRAIL_EOD** looks bigger (+₹38,763 raw) but is a Dec 11 lottery ticket: final-only **+₹28,788 core**, 20.8% win rate, **negative median**, **ex-top-3 -₹14,478**, **-₹8,062 on Dec 14**. Do not promote V5. **Reverse engineering (15.2) then breaks the V2 story down**: outside the NSE VWAP cell, V2 adds only **+₹167** across the other 30 trades, and it loses money on two cells. V2 is a cell-level shadow candidate, not a book-wide switch. Section 16.8 has the final-only table.
5. **Deeper layer (new in this audit):** the real anatomy is the rung ladder. **60 of 106 trades never reached rung 1** and lost ₹78,814; **32 trades reached rung 2** and made ₹53,374. Trades that stop at rung 1 keep only **1.9% of their MFE** — the first target is a scratch, not a profit. The edge lives entirely in continuation.
6. **Three behavioural leaks (new):** same-symbol re-entry after a loss on NSE is **16 trades, -₹16,355, 18.8% win, -₹1,022 average**; the **second trade per symbol/day** is **-₹18,862**; and the **21:00 MCX hour** is **8 trades, -₹6,825, 12.5% win**. Removing just the 21:00 MCX hour lifts the core book to **+₹26,801 on 33 trades (63.6% win)** and V2 to **+₹37,974**. **Caveat from 15.2:** these are full-book numbers. Inside the core book, second entries and re-entries after a loss are **profitable** (+₹14,478 and +₹6,637). The leak is cohort-specific.
7. **Charges are 103% of the gross loss** (₹11,569 vs -₹11,234). Cost is not the cause, but it is the amplifier: every marginal low-quality trade is a guaranteed ~₹90–130 donation.
8. Nothing should be promoted on 4 sessions. The correct output of this audit is a **frozen cohort definition + a read-only measurement harness + gates**, not an alpha parameter change. The one exception is **risk governance**, but not by restoring the old caps blindly: the code's "daily loss" cap is an **open-risk throttle**, not a realized-loss stop, and it can fire on open risk alone, before realized loss approaches the cap. Split the two controls before setting values (Section 16.3).
9. **Reverse engineering (Section 15) broke three of my own conclusions**: V2 is one cell and three trades, the green shield I called a leak is actually protective insurance, and trade-count caps that improve the full book cut the core book by more than half. What survived every attack: the six-cell selection (p = 0.01% unconditional, p = 0.99% conditioned on runner count) and the case for **re-specifying risk controls**. The old-cap replay (-₹2,337 vs -₹23,389) is an upper-bound illustration, not a faithful counterfactual: it ignores open-risk/slot interactions and spans two cap regimes (Section 16.3).

---

## 1. Data, method, and scope

### 1.1 Sources (all read-only)

| File | Rows | Role |
|---|---:|---|
| `reports/trades.jsonl` | 106 snapshot / 107 live | Primary truth: closed live paper trades with net/gross/charges/R |
| `reports/shadow_trades.jsonl` | 106 snapshot / 107 live | Per-trade replay of exit variants V0–V5 (many non-final; see 16.8) |
| `reports/shadow_entries.jsonl` | 108 | Independent shadow strategies — a third ledger, distinct from exit variants and blocked ghosts (see 16.2) |
| `reports/shadow_ghosts.jsonl` | 274 | Signals blocked by filters and risk caps, with hypothetical P&L |
| `reports/daily_summary_2026-12-11.json` | 1 | KPI structure reference (PF 1.73, capture 33.5%) |
| `reports/pending_exit_variants.json` | 5 | Open variant state |
| `trading_params.py` | — | Freeze dates, caps, `FILTER_ACTION`, `SHADOW_VARIANTS` |
| `daemon.py`, `execution/position_manager.py`, `shadow/shadow_evaluator.py` | — | Verified mechanics of tick trail and variant replay |

**Snapshot note.** Sections 2–14 use the **106-trade snapshot taken at 22:12 on 2026-12-14**. At 22:15 the live paper daemon appended trade #107 (MCX NatGas `OFI_EARLY_IGNITION`, -₹586, `EXIT_DEAD_TRADE`, entry 21:58). That trade is **non-core**, so every core-book number in this document is unchanged *relative to the 106 snapshot*; the all-book net becomes **-₹23,389**. Section 15 documents the drift and the parameter implications. **The 106-trade log and the Dec 9 summary disagree:** the summary has 19 more trades (-₹3,934.31), implying **-₹26,737.20 / 125** for this snapshot and **-₹27,323.20 / 126** including #107 (16.1). The core book is selected from the surviving log, not the summary-implied book; if any missing Dec 9 trades are core cells, the core numbers change. Any forward harness must pin an input hash, because this file is live.

### 1.2 Method

- Every number below is computed directly from the JSONL, not from the dashboard.
- Cohort membership is derived from `(lane, setup_reason)`. No new field, no daemon dependency, no schema change.
- Variant P&L comes from `shadow_trades.jsonl`, which replays real post-exit ticks only when `tick_trail_complete` is true. **18 rows have `NO_TICK_TRAIL`** because they were restored after a daemon restart (`position_manager.py:465` sets `tick_trail_complete=False` unconditionally), and 30–44 rows per variant are non-final for other reasons. Those rows are excluded from the final-only table in 16.8; the raw table is not a clean counterfactual.
- No file was written except this one. No test run was needed because no code changed.

### 1.3 Honest framing up front

This is **post-hoc selection on 106 logged trades across 4 sessions**. The core book was found by looking at the data, so its in-sample number is inflated by construction. The Dec 9 summary also contains 19 trades that are absent from the machine log (16.1); the core book is selected from the surviving sample, not necessarily the true 4-session book. Everything in this document is a **hypothesis with a measurement plan**, not a validated edge. Section 11 lists the specific ways this can be wrong.

---

## 2. Baseline: what the book actually did

| Metric | Value |
|---|---:|
| Trades | 106 |
| Win rate | 40.6% |
| Gross P&L | -₹11,234 |
| Charges | ₹11,569 |
| **Net P&L** | **-₹22,803** |
| Average R | -0.10 |
| Max drawdown | -₹32,658 |

*The table is the **logged** book. The Dec 9 summary contains 19 additional trades (-₹3,934.31), implying **-₹26,737.20 / 125** for the 106 snapshot, or **-₹27,323.20 / 126** including #107. The logs agree with each other and the summary is the outlier, so this is a sensitivity case, not the primary book. The core book is a subset of the logged trades; the missing session's setups are unknown (16.1).*

### 2.1 By session

| Date | n | Gross | Charges | Net | Win% |
|---|---:|---:|---:|---:|---:|
| 2026-12-09 | 6 | -₹2,932 | ₹545 | -₹3,478 | 33.3% |
| 2026-12-10 | 31 | +₹494 | ₹3,155 | -₹2,661 | 45.2% |
| 2026-12-11 | 36 | +₹16,949 | ₹4,128 | **+₹12,821** | 55.6% |
| 2026-12-14 | 33 / 34 live | -₹25,744 | ₹3,741 | **-₹29,485 / -₹30,071 live** | 21.2% |

*#107 adds one NatGas OFI trade (-₹586) after the snapshot; the live Dec 14 net is -₹30,071. The 33-trade row is the 106 snapshot.*

Two observations that matter more than the total:

- **Dec 14 is not a normal bad day.** 33 trades, 21.2% win, -₹29,485. That is a system trading into a hostile regime with no brake.
- **Dec 10 is the tell.** Gross was **positive** (+₹494) yet the day lost ₹2,661. The book churned 31 trades and donated ₹3,155 in charges for nothing. This is what "overtrading a flat tape" looks like in the ledger.

### 2.2 By lane

| Lane | n | Gross | Charges | Net | Win% |
|---|---:|---:|---:|---:|---:|
| NSE_STOCKS | 48 | -₹14,676 | ₹6,290 | **-₹20,966** | — |
| MCX_CRUDE | 34 | +₹830 | ₹3,167 | -₹2,337 | 50.0% |
| MCX_NATGAS | 24 | +₹2,612 | ₹2,113 | +₹500 | 45.8% |

The MCX book is roughly flat **before** costs and slightly negative after. The NSE book is the loss engine. Charges per trade: **NSE ₹131**, crude ₹93, NatGas ₹88 — NSE options are the most expensive thing the system trades, and it trades them the most badly.

---

## 3. The hidden treasure: the core book

### 3.1 Definition (cohort `core-v1`)

| Lane | Setup |
|---|---|
| NSE_STOCKS | `VWAP_RECLAIM_REV`, `PDHL_5M`, `FAILED_BO_REV` |
| MCX_CRUDE | `DONCHIAN_5M` |
| MCX_NATGAS | `DONCHIAN_5M`, `VWAP_RECLAIM_REV` |

Everything else is out: NSE `OFI_EARLY_IGNITION`, NSE `DONCHIAN_5M`, NSE `EMA_PULLBACK`, MCX `EMA_PULLBACK`, MCX `OFI_EARLY_IGNITION`, MCX Crude `VWAP_RECLAIM_REV`, MCX `FAILED_BO_REV`.

### 3.2 The six cells

| Setup | Lane | n | Net | PF | Win% | Avg R | Charges |
|---|---|---:|---:|---:|---:|---:|---:|
| VWAP_RECLAIM_REV | NSE | 7 | +₹5,614 | 2.33 | 28.6% | +0.13 | ₹1,001 |
| PDHL_5M | NSE | 3 | +₹4,431 | 3.09 | 66.7% | +0.63 | ₹403 |
| FAILED_BO_REV | NSE | 2 | +₹4,608 | ∞ | 100% | +1.29 | ₹271 |
| DONCHIAN_5M | MCX Crude | 14 | +₹3,970 | 1.56 | 57.1% | +0.25 | ₹1,310 |
| DONCHIAN_5M | MCX NatGas | 7 | +₹1,303 | 2.21 | 71.4% | +0.21 | ₹622 |
| VWAP_RECLAIM_REV | MCX NatGas | 4 | +₹3,496 | 9.50 | 75.0% | +1.00 | ₹354 |
| **CORE BOOK** | | **37** | **+₹23,421** | **2.58** | **59.5%** | **+0.39** | **₹3,961** |

*(Cell nets sum to ₹23,422; ₹1 is rounding.)*

### 3.3 Core book vs the full book

| Metric | Full book | Core book |
|---|---:|---:|
| Trades | 106 | 37 |
| Net | -₹22,803 | **+₹23,421** |
| Win rate | 40.6% | 59.5% |
| Charges | ₹11,569 | ₹3,961 |
| Max DD | -₹32,658 | **-₹6,235** |
| Expectancy | -₹215/trade | **+₹633/trade** |
| Average R | -0.10 | **+0.39** |
| Avg win | — | +₹1,739 (max +₹5,590) |
| Avg loss | — | -₹990 (min -₹2,124) |

### 3.4 Session consistency

| Date | Core net |
|---|---:|
| 2026-12-09 | -₹1,105 |
| 2026-12-10 | +₹7,179 |
| 2026-12-11 | +₹17,992 |
| 2026-12-14 | -₹644 |

Remove the best day and the book still makes **+₹5,429**. Remove the three best trades and it still makes **+₹8,603**. That is the strongest single result in the dataset: the core book does not need a miracle day to survive, it needs Dec 11 to be a normal day.

*Caveat: these are logged core trades. The 19 summary-only Dec 9 trades are unclassified; if any are core cells, the Dec 9 core number and the "3 of 4 sessions" claim could change. The core selection is conditional on the surviving log (16.1).*

### 3.5 The honest weakness inside the treasure

The core book is **not** evenly robust:

- **MCX core: 25 trades, +₹8,769, 64% win.** This is the durable half.
- **NSE core: 12 trades, +₹14,653, 50% win.** Remove four trades (M&M ×2 = +₹6,555, SUNPHARMA = +₹5,590, ICICIBANK = +₹4,231) and the remaining 8 NSE core trades are **-₹1,723**.
- Dec 11 is **76.8% of the core book's net**. Ex-best-day the book is +₹5,429, which is real but modest.

**Conclusion:** the treasure is genuine, but the NSE half is thin and winner-dependent. The MCX core is the part with a plausible structural story (trend continuation on a commodity that trends intraday). Treat NSE core as "promising, needs n", and MCX core as "the candidate to scale first".

---

## 4. The hole: where the money went

### 4.1 Full cell map (all 15 lane × setup combinations)

| Lane | Setup | n | Net | Rung-2 rate |
|---|---|---:|---:|---:|
| NSE | FAILED_BO_REV | 2 | +₹4,608 | 100% |
| NSE | PDHL_5M | 3 | +₹4,431 | 67% |
| NSE | VWAP_RECLAIM_REV | 7 | +₹5,614 | 29% |
| NSE | EMA_PULLBACK | 3 | -₹20 | 0% |
| NSE | DONCHIAN_5M | 10 | **-₹8,492** | 20% |
| NSE | **OFI_EARLY_IGNITION** | 23 | **-₹27,107** | 17% |
| MCX Crude | DONCHIAN_5M | 14 | +₹3,970 | 36% |
| MCX Crude | VWAP_RECLAIM_REV | 7 | -₹2,740 | 14% |
| MCX Crude | EMA_PULLBACK | 5 | -₹2,073 | 20% |
| MCX Crude | OFI_EARLY_IGNITION | 8 | -₹1,494 | 38% |
| MCX NatGas | DONCHIAN_5M | 7 | +₹1,303 | 57% |
| MCX NatGas | VWAP_RECLAIM_REV | 4 | +₹3,496 | 75% |
| MCX NatGas | FAILED_BO_REV | 3 | -₹2,455 | 0% |
| MCX NatGas | EMA_PULLBACK | 3 | -₹1,782 | 0% |
| MCX NatGas | OFI_EARLY_IGNITION | 7 | -₹62 | 43% |

Check: NSE sums to -₹20,966, crude to -₹2,337, NatGas to +₹500. Total -₹22,803.

### 4.2 The simple cut

Drop only **NSE OFI** and **NSE Donchian**:

| Metric | Value |
|---|---:|
| Trades | 73 |
| Net | **+₹12,796** |
| Win rate | 47.9% |
| Charges | ₹7,307 |
| Max DD | -₹12,021 |
| Average R | +0.07 |

By session: -₹3,478 / +₹2,009 / +₹20,611 / -₹6,347.

That is the "do less, earn more" result: **33 fewer trades, +₹35,599 swing.** But note the ex-top-3 is **-₹2,022** — the simple cut is *not* robust, because it still contains the MCX losers and the NSE winners are concentrated. The 6-cell core book is the better cut.

### 4.3 Charges as a diagnostic

₹11,569 of charges on ₹11,234 of gross loss. Every trade costs ~₹109 all-in. The system is paying for the privilege of finding out that 60 of its 106 entries were wrong. Cost is not the root cause, but it converts a small gross loss into a large net one, and it punishes exactly the behaviour the data shows: re-entering, doubling into a lane, and trading the 10:00 and 13:00 NSE hours.

---

## 5. The NSE OFI post-mortem: how the conclusion was reached

This section is the audit trail. It is written as a sequence of falsification attempts, because the conclusion is only as good as the attempts that failed to save the strategy.

### 5.1 Step 1 — Isolate the damage

NSE `OFI_EARLY_IGNITION`:

| Metric | Value |
|---|---:|
| Trades | 23 |
| Net | **-₹27,107** |
| Win rate | 21.7% |
| Average per trade | -₹1,179 |
| Session P&L | 12-09: -?, 12-10: -₹4,194, 12-11: -₹6,630, 12-14: -₹16,283 |

It lost money in **every session it traded**, including the good day. A setup that loses on a +₹12.8k day is not "unlucky"; it is anti-correlated with the book's edge.

### 5.2 Step 2 — Can a better exit save it?

Replayed all six variants on the 23 trades:

| Variant | Net | Win% | Median | Ex-top-3 |
|---|---:|---:|---:|---:|
| V0_BASELINE | -₹27,107 | 21.7% | -₹1,423 | -₹34,977 |
| V1_CLASSIC_3RUNG | -₹28,635 | 26.1% | -₹1,403 | -₹32,949 |
| V2_WIDE_RUNNER | -₹31,420 | 17.4% | -₹1,595 | -₹39,290 |
| V3_FIXED_20R | -₹31,719 | 17.4% | -₹1,595 | -₹39,290 |
| V4_UNIFIED_TIGHT | **-₹22,892** | 30.4% | -₹1,179 | -₹29,751 |
| V5_NO_TRAIL_EOD | -₹31,420 | 17.4% | -₹1,595 | -₹39,290 |

The *best* exit still loses ₹22,892 and is negative on an ex-top-3 basis. **No exit rescues a bad entry.** This is the single most important methodological result in the audit: exits move the distribution, they do not change the sign of a negative-expectancy entry.

### 5.3 Step 3 — Is one side salvageable?

| Side | n | Net | Win% | Avg R |
|---|---:|---:|---:|---:|
| CE | 6 | -₹13,250 | **0.0%** | -0.86 |
| PE | 17 | -₹13,857 | 29.4% | -0.33 |

Both sides lose. CE is 0-for-6. There is no "only take puts" version of this strategy.

### 5.4 Step 4 — Is it one bad symbol?

| Symbol | n | Net | Wins |
|---|---:|---:|---:|
| HAL | 3 | -₹7,837 | 0/3 |
| SBIN | 3 | -₹5,652 | 0/3 |
| INFY | 2 | -₹3,238 | 0/2 |
| HINDALCO | 1 | -₹3,176 | 0/1 |
| M&M | 1 | -₹2,705 | 0/1 |
| ICICIBANK | 1 | -₹1,639 | 0/1 |
| RELIANCE | 5 | -₹1,444 | 2/5 |
| TCS | 1 | -₹1,423 | 0/1 |
| LT | 2 | -₹932 | 1/2 |
| HDFCBANK | 1 | +₹179 | 1/1 |
| BHARTIARTL | 3 | +₹760 | 1/3 |

Nine of eleven symbols lose. Removing the worst symbol (HAL, -₹7,837) still leaves **-₹19,270**. This is not a symbol-selection problem.

### 5.5 Step 5 — Is there a tag filter that fixes it?

Exhaustive search over all tag combinations (0–3 tags), keeping only subsets with n ≥ 8, ranked by net:

| Net | n | Wins | Positive days | Tags skipped |
|---:|---:|---:|---:|---|
| -₹2,608 | 8 | 3/8 | 1/3 | ADX_EXHAUSTION, OPT_BELOW_ATP, VWAP_EXTENDED |
| -₹4,100 | 10 | 3/10 | 1/3 | OPT_BELOW_ATP, VWAP_EXTENDED |
| -₹6,908 | 10 | 3/10 | 1/3 | ADX_EXHAUSTION, VWAP_EXTENDED |
| -₹7,514 | 9 | 2/9 | 1/3 | SPOOFED_BOOK, VWAP_EXTENDED |
| -₹8,400 | 12 | 3/12 | 1/3 | VWAP_EXTENDED |

The best possible filter — chosen *after* seeing the outcomes — still produces a losing subset that is positive on only one of three days, with n=8. That is the definition of overfitting to noise. A real filter should leave a profitable, day-consistent subset. None does.

Note the paradox that kills global filtering: `VWAP_EXTENDED` is catastrophic on NSE OFI but **accompanies +₹9,838 of profit inside the core book**. The tag is not toxic; the setup is. This is why filters must be setup-conditional (Section 7).

### 5.6 Step 6 — Independent replication in the shadow lab

The shadow entry lab ran its own `NSE_OFI_EARLY_IGNITION` implementation, separate code path, separate fills:

| Source | n | Net | Win% |
|---|---:|---:|---:|
| Live paper book | 23 | -₹27,107 | 21.7% |
| Shadow entry lab | 22 | **-₹15,057** | **18.2%** |

Two implementations, same sign, same rough magnitude, same low win rate. This rules out "the live execution was unlucky" or "the exit code was buggy". The signal itself has negative expectancy on NSE.

### 5.7 Step 7 — The MCX counter-test (why OFI is not simply "bad")

MCX `OFI_EARLY_IGNITION` behaves differently:

| Book | n | V0 net | V0 win% | V2 net | V2 win% | V2 ex-top-3 |
|---|---:|---:|---:|---:|---:|---:|
| MCX Crude | 8 | -₹1,494 | 50.0% | +₹2,012 | 50.0% | — |
| MCX NatGas | 7 | -₹62 | — | — | — | — |
| **MCX total** | **15** | **-₹1,556** | **46.7%** | **+₹2,724** | **53.3%** | **-₹3,291** |

*#107 adds one NatGas OFI trade (-₹586), so the live MCX OFI cohort is **16 trades, -₹2,142**. The +₹2,724 V2 figure is the raw replay, not a promotion case.*

V2 looks positive, but the entire uplift is **three crude PE trades on Dec 11** (2.71R, 1.96R, 0.61R). Ex-top-3 is **-₹3,291**. This is trend-day convexity, not an edge: on a directional commodity day, a wide runner lets a marginal ignition signal ride; on a normal day it bleeds.

### 5.8 Verdict

**Archive NSE `OFI_EARLY_IGNITION` in code, not just in the audit.** It fails on entry quality, not execution, not exits, not filters, not symbol selection, and it replicates its failure in a second implementation. **The live dispatch still trades it:** `daemon.py:1208` calls `evaluate_intrabar_ignition` for every profile, with no archived-lane gate (16.5). Move MCX OFI to the **shadow lab only**, tagged as a trend-day convexity candidate, with an explicit archive gate if it does not clear PF 1.0 over 20 forward trades. Do not rely on `SHADOW_STRATEGIES_BY_PROFILE` to enforce this; that list governs the shadow lab, not the live entry path.

---

## 6. The exit study: V2 is the runner, V5 is the trap

### 6.1 Variants on the core book

| Variant | Net | Win% | Median trade | Ex-top-3 | Dec 9 | Dec 10 | Dec 11 | Dec 14 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| V0_BASELINE | +₹23,421 | 59.5% | +₹386 | +₹8,603 | -₹1,105 | +₹7,179 | +₹17,992 | -₹644 |
| V1_CLASSIC_3RUNG | +₹25,300 | **67.6%** | +₹215 | +₹10,009 | -₹1,105 | +₹6,470 | +₹19,018 | +₹917 |
| **V2_WIDE_RUNNER** | **+₹34,394** | 62.2% | **+₹535** | **+₹10,472** | -₹1,105 | +₹6,360 | +₹23,309 | **+₹5,831** |
| V5_NO_TRAIL_EOD | +₹38,763 | 37.8% | **-₹864** | **-₹4,503** | -₹1,105 | +₹7,179 | +₹43,287 | **-₹10,597** |
| V3_FIXED_20R | +₹17,953 | 48.6% | -₹234 | — | — | — | — | — |
| V4_UNIFIED_TIGHT | +₹16,818 | 64.9% | +₹63 | — | — | — | — | — |

*This is the **raw replay**. 30–44 of 106 rows per variant are non-final (`NO_TICK_TRAIL`, `MARK_AT_BASE_EXIT`, `TRACKING_POST_EXIT`); the like-for-like final-only table is in 16.8. Do not use this table for promotion.*

### 6.2 Why V2 is the candidate

- Beats V0 by **+₹10,973 (+46.9%)**.
- Improves the worst session: Dec 14 flips from -₹644 to **+₹5,831**.
- Survives deletion of its three best trades: **+₹10,472**.
- Positive on 3 of 4 sessions.
- Bootstrap (20,000 resamples, seed 7): 95% CI **+₹143 to +₹1,843 per trade**, **P(mean ≤ 0) = 0.008**.
- Mechanically coherent: a wider trail keeps the option alive through the intraday continuation that the rung ladder says is where all the money is (Section 9.1).

**Reverse-engineering caveat (added after Section 15).** The +₹10,973 V2 uplift is **not spread across the book**. Remove the NSE `VWAP_RECLAIM_REV` cell and V2 beats V0 by only **+₹167 across the other 30 trades**. V2 also *loses* money versus V0 on the `PDHL_5M` and MCX NatGas `DONCHIAN_5M` cells, and it turns the protective green-shield exits from +₹1,844 into -₹9,712. The correct reading is: **V2 is a shadow candidate for one cell, not a global exit switch.** See 15.2.

On the **final-only** subset the aggregate is the same +₹10,973 (V0 +₹16,848 → V2 +₹27,821 on 27 core trades), but the ex-top-3 is **+₹4,710**, not +₹10,472. The raw table overstates the fragility-adjusted edge; the cell conclusion is unchanged (16.8).

### 6.3 Why V5 must not be promoted

V5's +₹38,763 is one day. On Dec 11 it makes +₹43,287; on Dec 14 it loses -₹10,597. Its median trade is **-₹864**, its ex-top-3 is **-₹4,503**, and its win rate is 37.8%. On the **final-only** subset (24 core trades), V5 makes +₹28,788 vs V0 +₹13,446, but its ex-top-3 is **-₹14,478** and its win rate is **20.8%**; the raw numbers understate the tail dependence. It is a lottery ticket on a single trend day, and the live book's Dec 14 is exactly the regime where it fails hardest. Promoting V5 after Dec 11 would be the most expensive mistake available in this dataset.

### 6.4 Why V1 is the conservative fallback

V1 has the **highest win rate (67.6%)** and the smallest median win, and it is positive on Dec 14 (+₹917). If the desk's priority is drawdown smoothness and psychological durability rather than expectancy, V1 is the defensible choice. It is not the highest-expectancy choice.

### 6.5 The mechanical verification

V2 and V5 are not scoring stale marks **on the rows that are final**. The raw replay is still not a clean counterfactual: 18 rows are `NO_TICK_TRAIL` (restored positions) and 30–44 rows per variant are non-final. The final-only table in 16.8 is the valid comparison.

- `execution/position_manager.py` appends `tick_trail` while a position is open when `tick_trail_complete` is set.
- `daemon.py` appends the post-exit tick after the live close (`if pos.tick_trail_complete and ...`), so the variant replay sees real post-exit prices.
- `shadow/shadow_evaluator.py` `_PendingExitVariant.step_tick` replays those ticks; `NO_TRAIL_EOD` is at ~line 160; `NON_FINAL_EXIT_REASONS` is at ~line 20.
- `MARK_AT_BASE_EXIT` is a non-final fallback when a variant never exits; it does not fabricate a better price.
- Checked the V5 R=13.7 trade: its live MFE was only **1.59R**, confirming the post-exit continuation was real, not a pricing artifact.

---

## 7. The filter paradox

Global tag statistics are misleading because they pool setups with opposite behaviour.

| Tag | Global net | Inside core book | Verdict |
|---|---:|---:|---|
| `VWAP_EXTENDED` | -₹17,191 | **+₹9,838** | Setup-conditional; do not block globally |
| `LOW_EFFICIENCY` | negative globally | **+₹9,6xx** | Setup-conditional; do not block globally |
| `OPT_BELOW_ATP` | **-₹5,584 (0/3 wins)** | **zero trades** | OFI-only guardrail; n=3, not promotable |
| `EVAPORATING_BID` | -₹12,656 | +₹2,679 in the clean book | Mixed; shadow-only |

Current governance: `FILTER_ACTION` has only `OVEREXTENDED` as LIVE; everything else is SHADOW. That is the correct posture. The only filter with no core-book collateral is **`OPT_BELOW_ATP`**, but it is **not promotable under the repo's own 20-trade/5-session governance gate** (`dashboard/filter_governance.py`: `MIN_SAMPLE_TRADES=20`, `MIN_SESSIONS=5`), and all 3 of its blocked trades are OFI. Keep it SHADOW; it is evidence for the OFI archive, not a filter promotion (16.6).

The audit's rule: **filters are setup-conditional, and a filter that saves money in one cell while destroying another is not a filter, it is a reallocation.** Measure at the cell level, never at the book level.

---

## 8. Risk caps and ghosts: do not loosen them

`reports/shadow_ghosts.jsonl` (274 blocked signals) aggregates to **-₹30,869**. The signals the risk manager blocked would, as a group, have lost money.

| Ghost tag | n | Net |
|---|---:|---:|
| `RISK_CONSEC_LOSS_PAUSE` | 50 | -₹15,277 |
| `RISK_SLOT_FULL` | 84 | -₹11,455 |
| `RISK_ACCOUNT_DAILY_LOSS` | 24 | -₹11,241 |
| `RISK_SYMBOL_ALREADY_OPEN` | 19 | -₹2,457 |
| `RISK_COOLDOWN` | 23 | -₹2,021 |
| `VWAP_EXTENDED` | 7 | -₹1,716 |
| `RISK_DAILY_LOSS` | 5 | -₹893 |
| `LOW_EFFICIENCY` | 2 | +₹106 |
| `OVEREXTENDED` | 38 | +₹393 |
| `RISK_SYMBOL_DAILY_CAP` | 8 | +₹5,067 |
| `RISK_MAX_DAILY_TRADES` | 14 | +₹8,624 |

Two tags are positive: `RISK_SYMBOL_DAILY_CAP` (+₹5,067) and `RISK_MAX_DAILY_TRADES` (+₹8,624). Both are **concentrated on Dec 11**, the one trend day. Loosening a cap because it blocked winners on the best day of a four-day sample is precisely how a desk blows up on the other three days. The aggregate says the caps are net savers. **Leave them alone.**

Ex-top-3 makes the same point more sharply: `RISK_MAX_DAILY_TRADES` +₹999, `RISK_SYMBOL_DAILY_CAP` **-₹367** (the positive total is entirely top-3 dependent). The protective tags are robust after removing their best three: `RISK_SLOT_FULL` **-₹21,435**, `RISK_CONSEC_LOSS_PAUSE` **-₹21,958**, `RISK_ACCOUNT_DAILY_LOSS` **-₹16,186**. The 274 ghosts are **273 unique signals**; only one signal carries two tags (BAJFINANCE 09:43, `OVEREXTENDED` + `RISK_CONSEC_LOSS_PAUSE`), so tag sums are not materially double-counted. `OVEREXTENDED` stays **38 / +₹393**, ex-top-3 **-₹5,425** — a tail filter, not an alpha filter.

### 8.1 The real risk failure: the daily loss cap was raised

`ACCOUNT_MAX_DAILY_LOSS_RS` and the lane caps were raised to **₹150,000** for the calibration window (the comments say previously ₹6,000 crude / ₹4,000 NatGas / ₹7,500 NSE / ₹9,000 account, but no snapshot of that regime exists — 16.11). Dec 14's -₹29,485 would have been stopped at roughly **-₹9,000** *if the cap were a realized-loss stop*. It is not. The code computes `account_room = ACCOUNT_MAX_DAILY_LOSS_RS + total_day_pnl - account_open_risk` (and the lane analogue). That is an **open-risk throttle**, not a realized-loss stop: it can reject a new entry because open risk is high, even when realized loss is far from the cap. It fired at **09:36:53 on Dec 11** with only **-₹1,703 realized** (1.1% of the ₹150k account cap), so the rejection came from the room check, not the hard stop. The old-cap replay (-₹2,337) is an upper-bound illustration, not a faithful counterfactual; it ignores slot/open-risk interactions and spans two cap regimes. **Do not restore the old values blindly.** Split the control into (a) a realized daily-loss stop and (b) an open-risk budget, then calibrate each (16.3).

`execution/risk_manager.py` enforces both the lane cap (`DAILY_LOSS`) and the account cap (`ACCOUNT_DAILY_LOSS`) at lines ~260–267 and again in the sizing path at ~327–332. The machinery exists; the semantics are conflated.

---

## 9. Layer two: the things the first pass missed

This is the "one layer deeper" section. These findings were not in the first briefing.

### 9.1 The rung ladder is the real anatomy

`active_rung_reached` counts how far a trade progressed: 0 = never hit the first target, 1 = hit rung 1 only, 2 = hit rung 2 or beyond.

| Rung | n | Net | Win% | Avg |
|---|---:|---:|---:|---:|
| 0 | 60 | **-₹78,814** | 0.0% | -₹1,314 |
| 1 | 14 | +₹2,637 | 85.7% | +₹188 |
| 2 | 32 | **+₹53,374** | 96.9% | +₹1,668 |

Core book only:

| Rung | n | Net | Win% |
|---|---:|---:|---:|
| 0 | 14 | -₹14,631 | 0.0% |
| 1 | 5 | +₹683 | 80.0% |
| 2 | 18 | **+₹37,370** | **100.0%** |

**Two cautions before interpreting this.**

1. Rung 0 is *defined* as "failed to reach rung 1", so "rung 0 loses" is partly tautological. The non-tautological facts are the **frequency** (57% of all entries, 38% of core entries, never get 1R of favourable movement) and the **loss size** (-₹1,314 average).
2. Rung 2 being 100% winners in the core book is a definitional artifact of the rung structure (the runner locks profit), not a predictive signal.

**The genuinely new, non-tautological finding is the capture ratio:**

| Rung | Median MFE capture |
|---|---:|
| 0 | -270.8% (adverse) |
| 1 | **1.9%** |
| 2 | **61.1%** |

Trades that reach rung 1 and no further give back **98% of their maximum favourable excursion** before exiting. In plain terms: **the first target is a scratch.** The 14 rung-1 trades across the whole book produced +₹2,637 total — about ₹188 each, less than two trades' charges. The money is entirely in the trades that continue to rung 2.

This looked like the mechanical justification for the V2 wide runner — until the reversal test in 15.2 C2 showed the opposite. The 13 green-shield trades make **+₹1,844 under V0** and **-₹9,712 under V2**. The 1.9% capture is the premium paid to avoid exactly that -₹9.7k. The correct conclusion is not "remove the shield" but "keep the shield and widen only the stage-2 trail".

**Hypothesis to test, not to implement:** if rung 1 is a scratch, the exit ladder should either (a) move rung 1 further out, or (b) convert rung 1 into a break-even stop rather than a partial exit, so the runner survives. V2 is the cheap proxy for (b). A structural change to the ladder is a bigger, post-validation decision.

### 9.2 Revenge re-entry is the worst behavioural pattern in the book

Same-symbol, same-day NSE re-entries, split by the outcome of the prior trade in that symbol:

| Group | n | Net | Avg | Win% |
|---|---:|---:|---:|---:|
| First trade of the day | 23 | -₹1,621 | -₹70 | 39.1% |
| Re-entry after a **win** | 9 | -₹2,990 | -₹332 | 33.3% |
| Re-entry after a **loss** | **16** | **-₹16,355** | **-₹1,022** | **18.8%** |

This is the cleanest behavioural signal in the dataset. After a loss on a symbol, the system re-enters and wins **18.8%** of the time, losing **₹1,022 per attempt**. That is not a setup; that is the system refusing to accept an invalidation.

Note the asymmetry: re-entry after a *win* is also negative (-₹2,990), but far smaller. The damage is specifically **loss-chasing**.

**Candidate rule (post-freeze, shadow first):** a **cohort-conditional** re-entry block, not a blanket one. The reversal in Section 15.2 shows that core-book re-entries after a loss are **profitable** (+₹6,637, 70% win, n=10), while non-core re-entries after a loss are the disaster (-₹24,526, 23.3% win, n=30). A blanket "one entry per symbol per session for NSE" would cut the core book's best continuation trades. Block re-entry only on the leak cells (NSE OFI, NSE Donchian), and keep the core cells' current caps.

### 9.3 The second trade per symbol/day is the single biggest P&L bucket

| Sequence | n | Net | Core n | Core net | Non-core n | Non-core net |
|---|---:|---:|---:|---:|---:|---:|
| #1 | 31 | -₹3,798 | 11 | **+₹8,943** | 20 | -₹12,742 |
| #2 | 27 | **-₹18,862** | 5 | +₹3,979 | 22 | **-₹22,841** |
| #3 | 13 | -₹3,676 | 6 | +₹1,495 | 7 | -₹5,172 |
| #4 | 7 | -₹731 | 3 | +₹1,428 | 4 | -₹2,159 |
| #5 | 6 | +₹1,020 | 2 | -₹213 | 4 | +₹1,233 |

The **first** trade of a symbol/day is where the core book makes its money. The **second** is where the book bleeds, and it is almost entirely non-core setups: NSE OFI second+ = -₹15,167 (n=10), NSE Donchian second+ = -₹8,753 (n=9).

This is the same story as 9.2 from a different angle: **the system's first read is good, its insistence is bad.** It also explains why the simple cut works: dropping NSE OFI and NSE Donchian removes most of the second-trade bucket.

**Correction from Section 15.2:** the "second trade is bad" result is true for the **full book**, but false for the **core book**. Core second+ trades made **+₹14,478 on 26 trades (65.4% win)**, more than the core first trades (+₹8,943 on 11). Core re-entries after a loss made **+₹6,637 (70% win)**. So the fix is not a global per-symbol cap — that would cut the core book's continuation. The fix is to delete the leak cells, which is where the -₹22.8k of second-trade damage lives.

### 9.4 The 21:00 MCX hour is a hidden leak

| Hour (MCX) | n | Net | Win% |
|---|---:|---:|---:|
| 20:00 | 6 | +₹4,533 | 50.0% |
| **21:00** | **8** | **-₹6,825** | **12.5%** |
| 22:00 | 2 | -₹880 | 50.0% |

The 21:00 hour alone is **-₹6,825**, with one win in eight. Detail:

| Time | Lane | Setup | Net | Rung | Exit |
|---|---|---|---:|---:|---|
| 12-09 21:10 | NatGas | FAILED_BO_REV | -₹1,030 | 0 | DEAD_TRADE |
| 12-09 21:17 | Crude | DONCHIAN_5M | -₹1,576 | 0 | OPT_SL |
| 12-09 21:40 | NatGas | OFI | -₹692 | 0 | DEAD_TRADE |
| 12-09 21:59 | Crude | OFI | -₹1,283 | 0 | UNDERLYING_SL |
| 12-10 21:15 | Crude | DONCHIAN_5M | +₹846 | 1 | GREEN_SHIELD |
| 12-11 21:10 | NatGas | OFI | -₹439 | 0 | STALL_TIME |
| 12-11 21:49 | Crude | DONCHIAN_5M | -₹1,985 | 0 | OPT_SL |
| 12-11 21:55 | NatGas | DONCHIAN_5M | -₹664 | 0 | STALL_TIME |

Four of the eight are **core** setups, and they lose -₹3,380. This is not just an OFI problem. The 21:00 hour is the US session open / post-EIA drift window, and the system appears to be entering into a liquidity/volatility regime it does not model.

**Effect of excluding MCX entries at 21:00 or later from the core book:**

| Book | n | Net | Win% | Ex-top-3 |
|---|---:|---:|---:|---:|
| Core | 37 | +₹23,421 | 59.5% | +₹8,603 |
| Core ex-21:00 | 33 | **+₹26,801** | **63.6%** | **+₹11,983** |
| Core ex-21:00, V2 | 33 | **+₹37,974** | **66.7%** | **+₹14,051** |
| Core ex-21:00, V1 | 33 | +₹28,879 | 72.7% | +₹13,589 |

This is the best-improving single cut found in layer two: **+₹3,380, four fewer trades, higher win rate, better fragility.** It should be a **shadow gate first** (tag blocked 21:00 entries), not an immediate live rule, because n=4 core trades is small.

### 9.5 NSE hour-of-day: the 10:00 and 13:00 hours are pure non-core bleed

| NSE hour | n | Net | Core n | Core net |
|---|---:|---:|---:|---:|
| 09:00 | 9 | +₹251 | 4 | **+₹8,040** |
| 10:00 | 9 | **-₹13,091** | **0** | ₹0 |
| 11:00 | 7 | +₹1,245 | 4 | +₹103 |
| 12:00 | 10 | +₹564 | 2 | **+₹8,115** |
| 13:00 | 7 | **-₹5,732** | **0** | ₹0 |
| 14:00 | 6 | -₹4,202 | 2 | -₹1,605 |

Two striking facts:

- **Every NSE trade in the 10:00 and 13:00 hours is non-core**, and those hours lose -₹13,091 and -₹5,732. The core setups simply do not fire there; the leaks do.
- **The core book's NSE P&L comes from 09:00 (+₹8,040 on 4 trades) and 12:00 (+₹8,115 on 2 trades).** That is six trades carrying the entire NSE half. Extremely thin, but it also says: when the core setups fire, they fire in the right windows.

Do not build an hour filter on this yet — six trades. But it is a strong prior for the forward test, and it suggests the 10:00/13:00 windows are where the OFI/Donchian leaks concentrate.

### 9.6 DTE: expiry-week crude is a real, separate leak

*Calendar DTE buckets. The live gate uses **trading-day DTE** (strictly after entry, excluding weekends/holidays), so the 0–2 bucket is the only one where the distinction matters.*

| Calendar DTE bucket | n | Net | Win% | Core n | Core net |
|---|---:|---:|---:|---:|---:|
| 0–2 | 10 | -₹5,310 | 40.0% | 4 | -₹2,094 |
| 5–7 | 24 | +₹2,974 | 54.2% | 10 | **+₹6,063** |
| 8–11 | 6 | -₹2,545 | 16.7% | 1 | -₹411 |
| 12+ | 66 | -₹17,922 | 37.9% | 22 | +₹19,863 |

All ten trades in the 0–2 bucket are **MCX crude on Dec 14** with **calendar DTE 2 and trading DTE 2**. They **pass** the current `min_dte_trading_days=2` gate; this is expiry-week, not expiry-day, and it is not a gate violation. They net -₹5,310, including four core setups. This is not a general "avoid expiry" rule (the sample is one day), but it is consistent with the gamma/theta behaviour of near-expiry options and it overlaps with the Dec 14 disaster.

**Candidate shadow gate:** raise crude `min_dte_trading_days` from **2 to 3**, which excludes these ten trades. Test forward; do not hard-code on one session. It is a policy choice to avoid expiry-week crude, not a bug fix (16.4).

### 9.7 Fee drag is not a usable filter (debunked)

| Fee drag (% of 1R) | n | Net | Win% |
|---|---:|---:|---:|
| <5% | 4 | -₹2,966 | 25.0% |
| 5–8% | 46 | -₹17,330 | 34.8% |
| 8–12% | 51 | -₹6,202 | 43.1% |
| 12–16% | 4 | +₹3,062 | 75.0% |
| 16%+ | 1 | +₹634 | 100.0% |

No monotone relationship; the "expensive" trades were the winners. **Do not build a fee-drag filter.** Charges matter as a fixed tax on trade count, not as a per-trade signal. The lever is fewer trades, not cheaper ones.

### 9.8 Duplicate entries in the same lane/5-minute bucket were not the problem

18 trades across 8 duplicate buckets netted **+₹11,315**. Examples: 12-11 12:05 (2 trades, +₹8,115), 12-11 11:40 (+₹2,913), 12-11 09:30 (3 trades, +₹2,450). The losers are 12-11 13:15 (-₹2,471) and 12-14 14:30 (-₹1,813).

So "the system overtrades the same 5-minute bar" is **not** supported: those clusters were mostly the good Dec 11 core signals firing across symbols. Do not add a per-bucket cap based on this. The over-trading problem is **per symbol/day re-entry** (9.2/9.3), not per 5-minute bucket.

### 9.9 Streaks

- Full book: max win streak 7, max loss streak 6.
- Core book: max win streak 10, max loss streak 4.

The core book's worst streak is 4 losses, which is inside the tolerance of a 59.5%-win system (probability of a 4-loss run somewhere in 37 trades is not negligible). This matters for the `RISK_CONSEC_LOSS_PAUSE` debate: the pause is blocking a book whose natural losing streaks are short. But the ghosts say the pause saved ₹15,277 overall, so again — do not loosen it on this evidence.

### 9.10 What layer two changed in the thesis

| Before | After |
|---|---|
| "Cut NSE OFI and NSE Donchian" | Also gate **same-symbol revenge re-entry** and **21:00+ MCX** |
| "V2 is the best exit" | V2 is the best exit **because rung 1 is a scratch (1.9% capture)** — the mechanism is now understood |
| "Charges are the killer" | Charges are a **fixed tax on trade count**; fee-drag per trade is not predictive |
| "Overtrading the same bar is a problem" | **Debunked** — duplicate 5m buckets were net positive; the problem is re-entry after a loss |
| "DTE doesn't matter" | DTE ≤ 2 on crude is a **separate, real leak** (one session, needs forward n) |

---

## 10. What this audit is **not** recommending

To prevent the findings being over-read:

1. **Do not promote V5.** Its number is one day and its median trade is negative.
2. **Do not loosen risk caps.** Ghosts aggregate to -₹30,869; the two positive tags are Dec 11 artifacts.
3. **Do not globally block `VWAP_EXTENDED` or `LOW_EFFICIENCY`.** They are profitable inside the core book.
4. **Do not add an hour filter or a DTE filter to live trading yet.** Six to ten trades is not a sample; shadow-tag them first.
5. **Do not change `trading_params.py` during the freeze.** The freeze runs to 2026-12-24 and the audit does not create an exception.
6. **Do not treat the core book's +₹23,421 as an expected return.** It is an in-sample selection; the forward test is the point.

---

## 11. Statistical honesty: how this can be wrong

| Risk | Why it matters | Mitigation in the harness |
|---|---|---|
| **Selection bias** | The 6 cells were chosen after seeing outcomes | Freeze `core-v1` now, log a config hash, count only post-freeze trades as forward |
| **Small n** | 37 core trades, 4 sessions; NSE half is 12 trades | Gate requires ≥40 forward trades over ≥10 sessions |
| **Regime dependence** | Dec 11 was a trend day; Dec 14 was hostile | Require positive in ≥60% of sessions and ≥3 of 4 weeks |
| **Winner concentration** | Ex-top-3 +₹8,603; NSE half collapses without 4 trades | Explicit fragility gate (ex-top-3 > 0, best-day share ≤ 50%) |
| **Paper fills** | No slippage, no partial fills, no impact | Report charges and R; treat live as a separate validation stage |
| **Multiple comparisons** | ~15 cells × 6 variants × tag combinations | One pre-registered cohort, one pre-registered variant pair (V1/V2 vs V0); no further mining |
| **Survivorship of the tape** | 4 sessions of a specific volatility regime | Minimum 10 sessions before any promotion review |
| **Look-ahead in variant replay** | If ticks were incomplete, V2 could be optimistic | Tick trail verified in code; harness will flag trades with `NO_TICK_TRAIL` / `MARK_AT_BASE_EXIT` and report results with and without them |

**Pre-registration statement:** the cohort below is frozen as of this audit. Any future change to it is a new cohort version (`core-v2`, …), reported separately, never merged into the forward sample.

---

## 12. The build: what I will build and how

Nothing in this section has been implemented. This is the specification for after the freeze (or under an explicit read-only analysis exception, which is the user's call).

### 12.1 Design principles

1. **Read-only.** The harness never mutates `trading_params.py`, never imports `daemon.py`, never places orders, never writes to any JSONL that the live system reads.
2. **Derived cohort, no schema change.** Membership is computed from `(lane, setup_reason)` at read time. No new field in `trades.jsonl`, so no daemon change and no risk to the live writer.
3. **Deterministic.** Same inputs → same report, byte-for-byte. No `datetime.now()` in calculations; the report date is passed in.
4. **Golden-tested.** The harness must reproduce the audit's numbers exactly; if it doesn't, the harness is wrong, not the audit.
5. **Frozen config.** `COHORT_VERSION` and a SHA-256 of the cohort definition are embedded in every report.
6. **No auto-promotion.** The harness prints PASS/FAIL. A human decides.

### 12.2 Files

| File | ~LOC | Purpose |
|---|---:|---|
| `shadow/cohort_lab.py` | 250 | Pure analytics library |
| `tools/cohort_report.py` | 120 | CLI: read JSONL → markdown + JSON report |
| `tests/test_cohort_lab.py` | 200 | Unit + golden + gate tests |
| *(optional, later)* `ops/run_cohort_report.sh` | 15 | Wrapper for a nightly cron/LaunchAgent, not wired to the daemon |

No other files. No `trading_params.py` edit. No `daemon.py` edit.

### 12.3 `shadow/cohort_lab.py` — API

```python
"""Read-only cohort analytics for the paper book. No side effects."""

COHORT_VERSION = "core-v1"

CORE_CELLS = {
    ("NSE_STOCKS", "VWAP_RECLAIM_REV"),
    ("NSE_STOCKS", "PDHL_5M"),
    ("NSE_STOCKS", "FAILED_BO_REV"),
    ("MCX_CRUDE", "DONCHIAN_5M"),
    ("MCX_NATGAS", "DONCHIAN_5M"),
    ("MCX_NATGAS", "VWAP_RECLAIM_REV"),
}
LEAK_CELLS = {
    ("NSE_STOCKS", "OFI_EARLY_IGNITION"),
    ("NSE_STOCKS", "DONCHIAN_5M"),
}
# Everything else -> "OTHER"

def classify(lane: str, setup_reason: str) -> str:
    """CORE | LEAK | OTHER. Pure function of the two strings."""

def load_jsonl(path) -> list[dict]
def load_shadow(path) -> dict[str, dict]          # trade_id -> row
def config_fingerprint() -> str                    # sha256 of sorted CORE_CELLS

def summarize(trades: list[dict]) -> dict:
    """n, wins, win_rate, gross, charges, net, pf,
       expectancy_inr, expectancy_r, avg_win_r, avg_loss_r,
       median_net, max_dd, max_dd_pct, top3_net, ex_top3,
       best_day, best_day_share, per_day, per_cell"""

def fragility(trades) -> dict:
    """ex_top3, best_day_share, best_cell_share, top_symbol_share"""

def variant_table(shadow: dict, trade_ids: list[str]) -> dict:
    """Per variant: net, win_rate, median, ex_top3, positive_days,
       max_dd, uplift_vs_v0, uplift_pct"""

def evaluate_gates(report: dict) -> list[dict]:
    """[{'id':'G1','name':'sample','threshold':'n>=40 and sessions>=10',
        'actual':..., 'passed':bool, 'note':...}]"""

def to_markdown(report) -> str
def to_json(report) -> dict
```

**Deliberate omissions:** no `pandas`, no `numpy`, no network, no plotting. Stdlib only, so it runs inside the existing venv without new dependencies and cannot slow the daemon.

### 12.4 Cohort definitions

| Cohort | Cells | Use |
|---|---|---|
| `core` | the 6 cells above | The forward test |
| `simple` | all lanes except NSE OFI + NSE Donchian | The robustness cross-check |
| `all` | every trade | Baseline |
| `ofi_nse` | NSE OFI only | The archive watch |
| `mcx_ofi` | MCX OFI only | The trend-day shadow watch |

The CLI takes `--cohort`, so the same code measures the archive candidates without a second implementation.

### 12.5 Gates (all must pass)

| ID | Gate | Threshold | Rationale |
|---|---|---|---|
| G1 | Sample | n ≥ 40 **and** sessions ≥ 10 | Minimum for a win-rate estimate to mean anything |
| G2 | Profit factor | PF ≥ 1.30 | A 1.3 PF survives modest slippage |
| G3 | Expectancy | ≥ +0.15R per trade | Positive after realistic costs |
| G4 | Drawdown | max DD ≤ ₹6,000 | Matches the in-sample core DD; protects the account |
| G5 | Consistency | positive in ≥60% of sessions **and** ≥3 of 4 weeks | Prevents a one-day result |
| G6 | Fragility | ex-top-3 net > 0 **and** best-day share ≤ 50% | Prevents a lottery-ticket promotion |
| G7 | Exit uplift | V1 or V2 beats V0 by ≥20% net, with DD ≤ 1.25× V0 | The exit change must pay for itself |
| G8 | Ops | full test suite green; `trading_params.py` snapshot exists in `checkpoints/` | Governance |
| G9 | OFI archive | NSE OFI shadow n ≥ 20 and PF < 1.0 and net < 0 → `ARCHIVED` | Closes the loop on the archive decision |

*G10–G12 are specified in 15.6; G13–G16 in 16.10.*

G9 is deliberately a *separate* verdict. Archiving OFI does not require the core book to pass; it is an independent kill decision, and the evidence already supports it. The harness should print `OFI: ARCHIVE RECOMMENDED` from day one and keep measuring it in the shadow lab in case the regime changes.

**G10–G12 (added by the reverse-engineering pass in Section 15.6):**

| ID | Gate | Threshold | Rationale |
|---|---|---|---|
| G10 | Cell consistency | Exit change positive in ≥4 of 6 core cells, no cell worse than -₹1,000, and ex-best-cell aggregate > 0 | Prevents a one-cell exit "edge" from being promoted book-wide. V2 currently fails. |
| G11 | Risk restoration | Account cap ≤ ₹10,000 and lane caps restored before any live promotion | Risk governance is a precondition, not a bundled change. |
| G12 | Telemetry | Every parameter proposed for tuning is measurable in `decisions_*.jsonl` | Prevents another unfalsifiable calibration. |

### 12.6 `tools/cohort_report.py` — CLI

```
.venv/bin/python tools/cohort_report.py \
  --trades reports/trades.jsonl \
  --shadow reports/shadow_trades.jsonl \
  --cohort core \
  --out reports/quant_briefs/cohort_2026-12-14 \
  --json \
  --strict
```

- Writes `cohort_<date>.md` and `cohort_<date>.json`.
- Prints the gate table to stdout.
- `--strict` exits **2** if any gate fails, **0** if all pass. That makes it usable in CI or a nightly job without parsing text.
- `--since YYYY-MM-DD` filters to the forward window, so the in-sample trades can never contaminate the forward report.
- `--cohort all|core|simple|ofi_nse|mcx_ofi`.

### 12.7 `tests/test_cohort_lab.py`

1. **Classification tests.** All 15 lane×setup combinations map to the expected cohort; an unknown setup maps to `OTHER`, never `CORE`.
2. **No-lookahead test.** `classify` must not reference `net_pnl_inr`, `net_r`, or any outcome field. Implement by feeding two synthetic trades with identical `(lane, setup)` but opposite P&L and asserting the same label.
3. **Hand-computed fixture.** Five synthetic trades with known gross/charges/net, PF, and drawdown; assert exact values.
4. **Gate boundary tests.** 39 core trades → G1 fails; 40 → G1 passes. PF 1.29 → G2 fails; 1.30 → passes.
5. **Golden replay (the important one).** Load the real 106 trades and assert:
   - core n = 37
   - core net = ₹23,421 (±₹2 for rounding)
   - core PF = 2.58 (±0.01)
   - core max DD = -₹6,235 (±₹2)
   - V2 core = ₹34,394 (±₹2)
   - V1 core = ₹25,300 (±₹2)
   - V5 core ex-top-3 = -₹4,503 (±₹2)
   
   If any of these drift, either the data changed (expected — then update the golden file deliberately) or the code is wrong (then fix the code). The test must distinguish the two by pinning the input file hash.
6. **Config fingerprint test.** `config_fingerprint()` is stable across runs and changes when a cell is added.

### 12.8 Data flow

```
reports/trades.jsonl ─────────┐
reports/shadow_trades.jsonl ──┤
                              ├─> cohort_lab.load_*()
                              │        │
                              │        ├─> classify() ──> cohort slices
                              │        ├─> summarize() ──> metrics
                              │        ├─> variant_table() ──> V0..V5
                              │        └─> evaluate_gates() ──> PASS/FAIL
                              │                        │
tools/cohort_report.py ───────┘                        ├─> reports/quant_briefs/cohort_<date>.md
                                                       └─> reports/quant_briefs/cohort_<date>.json
```

No write path back into `reports/trades.jsonl`, `shadow_trades.jsonl`, or `trading_params.py`.

### 12.9 How it runs

**Phase 0 — now to 2026-12-24 (freeze):** do not build. This document is the spec. Optionally, with explicit approval, build the library and tests only (no CLI wiring, no report generation), because it is analysis tooling that the daemon does not import.

**Phase 1 — first day after the freeze:**
1. Snapshot `trading_params.py` to `checkpoints/params_history/trading_params_<YYYYMMDD>_pre_cohort.py`.
2. Build `shadow/cohort_lab.py` + `tests/test_cohort_lab.py`.
3. Run `.venv/bin/python -m unittest discover -s tests -q` — must be green.
4. Backfill `cohort_2026-12-14.md` and eyeball that it reproduces this audit.

**Phase 2 — nightly, read-only:** run `tools/cohort_report.py --cohort core --since <freeze_end>`. No daemon change; a cron/LaunchAgent wrapper is optional and separate.

**Phase 3 — after 10 sessions or 40 core trades:** read the gate table.
- All green → propose the promotion package (Section 12.10).
- Any red → extend the window. Do not re-tune the cohort mid-flight; that would restart the clock.

### 12.10 The promotion package (only if gates pass)

Held as a single, reviewable change set, applied after a second `trading_params.py` snapshot:

1. Move NSE `OFI_EARLY_IGNITION` and NSE `DONCHIAN_5M` to shadow-only.
2. Keep the 6 core cells live.
3. Switch the exit profile from **V0** to **V2 only if** the cell-consistency gate (G10) passes. Otherwise keep V0 and continue shadowing V1/V2. Do **not** switch the whole book to V2 on the current in-sample evidence; outside the NSE `VWAP_RECLAIM_REV` cell, V2 adds ₹167.
4. Promote `OPT_BELOW_ATP` to LIVE (n is small; this is the lowest-risk filter in the book).
5. Add a **shadow** gate for same-symbol re-entry after a loss and for MCX entries at 21:00+; measure for 10 sessions before making either live.
6. Restore `ACCOUNT_MAX_DAILY_LOSS_RS` to ₹9,000–10,000 and the lane caps to their pre-calibration values.
7. Run the full suite; attach the gate report and the snapshot diff.

### 12.11 Non-goals

- No real-money execution, no broker calls, no order routing.
- No change to `daemon.py`, `execution/`, `feed/`, or `strategy/`.
- No new dependency.
- No automatic promotion, ever.
- No re-mining of the 106 trades after this document. The in-sample well is now dry; further discovery on the same data is overfitting.

---

## 13. Post-freeze runbook (dates and order)

| When | Action | Gate |
|---|---|---|
| Now → 2026-12-24 | No edits. This document is the record. | Freeze |
| 2026-12-24 | Snapshot `trading_params.py` | `checkpoints/params_history/` |
| 2026-12-24 | **Restore account/lane daily loss caps** (risk governance, independent of alpha gates) | G11 |
| 2026-12-24 | Build `cohort_lab.py` + tests | `unittest discover` green |
| 2026-12-24 | Backfill report, verify golden numbers | n=37, net=₹23,421, V2=₹34,394 |
| 2026-12-25 → | Nightly read-only report | none |
| +10 sessions / 40 core trades | Gate review | G1–G9 |
| If green | Promotion package | second snapshot + tests |
| If red | Extend window, no re-tuning | — |

The mandatory verification command for any code change:

```bash
.venv/bin/python -m unittest discover -s tests -q
```

---

## 14. Open questions for the desk

1. **NSE core is 12 trades carrying ₹14.7k, and 4 trades carry all of it.** Is the NSE half worth keeping at all, or should the first forward cohort be **MCX-only** (25 trades, +₹8,769, 64% win, much less concentrated)?
2. **Is the 21:00 MCX leak structural?** The US session open and post-EIA window may need a separate model, or no model.
3. **Should the rung ladder itself be redesigned?** The 1.9% capture at rung 1 initially looked like a mis-specified target, but 15.2 C2 shows the shield is protective (V0 +₹1,844 vs V2 -₹9,712 on those trades). The open question is now narrower: can the stage-2 trail be widened without weakening the stage-1 shield?
4. **Does the revenge re-entry rule belong in risk or in strategy?** It is cheapest as a risk-layer block (shadow-taggable), but it is really an entry-quality rule.
5. **What is the real daily loss cap?** ₹9k stopped Dec 14 at a third of the damage. Is ₹9k the right number for the restored regime, or should it be R-based rather than rupee-based?

---

## 15. Reverse engineering: trying to break every parameter

This section was added after the first version of the audit. The method is deliberately adversarial: instead of looking for confirmation, each parameter and each conclusion was attacked with the strongest available falsification test. Several things broke. They are documented here rather than quietly removed.

### 15.0 Method

For every parameter I asked one of four questions:

1. **Leave-one-out:** does the result survive removing any single cell, symbol, or day?
2. **Null model:** is the result better than random selection with the same number of trades, or the same number of runners?
3. **Counterfactual:** what would the book have done under a different cap, cooldown, threshold, or exit?
4. **Conditional breakdown:** does the parameter help in aggregate but hurt in the cells that actually carry the book?

The fourth question is the one that found the most. Aggregate statistics hid three reversals.

### 15.1 What survived the attack

**Leave-one-cell-out (core book).** Every removal keeps the book positive:

| Cell removed | n | Net | Win% |
|---|---:|---:|---:|
| NSE VWAP_RECLAIM_REV | 30 | +₹17,808 | 66.7% |
| NSE FAILED_BO_REV | 35 | +₹18,813 | 57.1% |
| NSE PDHL_5M | 34 | +₹18,990 | 58.8% |
| MCX Crude DONCHIAN_5M | 23 | +₹19,451 | 60.9% |
| MCX NatGas VWAP_RECLAIM_REV | 33 | +₹19,925 | 57.6% |
| MCX NatGas DONCHIAN_5M | 30 | +₹22,119 | 56.7% |

**Leave-one-symbol-out.** Every removal keeps the book positive; the worst case is dropping M&M (+₹16,866), the best is dropping TCS (+₹25,124).

**Random-subset null.** Drawing 37 trades at random from the 106 produces a mean of **-₹8,012**, a 95th percentile of **+₹5,893**, and a maximum of **+₹27,542** in 20,000 draws. The core book's +₹23,421 sits at the **99.99th percentile** (p = 0.0001).

**Conditioned null (the harder test).** The core book contains 18 of the 32 rung-2 runners. If the selection added nothing beyond runner exposure, a random 37-trade subset with exactly 18 runners should match it. That null has a mean of **+₹10,550**, a 95th percentile of **+₹19,713**, and a maximum of **+₹29,905**. The core book is at the **99th percentile** (p = 0.0099), and its runners average **+₹2,076** versus **+₹1,143** for non-core runners.

**Verdict:** the six-cell selection is not random. It clears both the unconditional and the runner-conditioned null. That is the strongest statistical result in the dataset.

**But the per-cell bootstrap kills the idea that any one cell is proven:**

| Cell | n | Mean | 95% CI | P(mean ≤ 0) |
|---|---:|---:|---|---:|
| NSE FAILED_BO_REV | 2 | +₹2,304 | +₹724…+₹3,885 | 0.000 (meaningless at n=2) |
| MCX NatGas VWAP_RECLAIM_REV | 4 | +₹874 | +₹13…+₹1,425 | 0.020 |
| NSE VWAP_RECLAIM_REV | 7 | +₹802 | -₹976…+₹2,890 | 0.235 |
| MCX Crude DONCHIAN_5M | 14 | +₹284 | -₹557…+₹1,253 | 0.277 |
| MCX NatGas DONCHIAN_5M | 7 | +₹186 | -₹220…+₹565 | 0.181 |
| NSE PDHL_5M | 3 | +₹1,477 | -₹2,124…+₹4,366 | 0.150 |

**No cell is individually significant at a usable sample size.** The core book is an **aggregate** result, and the aggregate is the only unit that should be promoted. This is the main reason the harness must report at cell level but gate at book level.

### 15.2 What broke: four corrections to the earlier thesis

#### C1 — V2 is one cell, not a book-wide exit

| Cell | n | V0 | V1 | V2 | ΔV2 vs V0 | ΔV1 vs V0 |
|---|---:|---:|---:|---:|---:|---:|
| NSE VWAP_RECLAIM_REV | 7 | +₹5,614 | +₹11,893 | **+₹16,420** | **+₹10,806** | +₹6,279 |
| NSE FAILED_BO_REV | 2 | +₹4,608 | +₹3,102 | +₹7,175 | +₹2,567 | -₹1,506 |
| MCX NatGas VWAP_RECLAIM_REV | 4 | +₹3,496 | +₹4,745 | +₹5,119 | +₹1,623 | +₹1,249 |
| MCX Crude DONCHIAN_5M | 14 | +₹3,970 | +₹1,762 | +₹4,060 | +₹90 | -₹2,208 |
| MCX NatGas DONCHIAN_5M | 7 | +₹1,303 | +₹1,752 | **-₹96** | **-₹1,399** | +₹449 |
| NSE PDHL_5M | 3 | +₹4,431 | +₹2,045 | **+₹1,716** | **-₹2,715** | -₹2,386 |
| **Total** | **37** | **+₹23,421** | **+₹25,300** | **+₹34,394** | **+₹10,973** | **+₹1,879** |

Remove the NSE `VWAP_RECLAIM_REV` cell and V2 beats V0 by **+₹167 across the other 30 trades**. V1 becomes **-₹4,400** outside that cell.

The NSE VWAP uplift itself is three trades: BAJFINANCE (+₹4,155 vs V0), ICICIBANK (+₹5,763), SUNPHARMA (+₹3,476), offset by INFY (-₹2,575) and BHARTIARTL (-₹237). One of those three is a stall exit that a wide trail rescued. That is not a structural exit edge; it is three favourable replays.

**Raw vs final-only.** The table above is the **raw replay**. The final-only core subset is 27 trades: V0 +₹16,848, V2 +₹27,821 (+₹10,973), ex-top-3 **+₹4,710** (not +₹10,472). The cell conclusion is unchanged; the fragility-adjusted edge is smaller (16.8).

**Correction:** V2 is a **cell-level shadow candidate for NSE VWAP_RECLAIM_REV**, not a global replacement for V0. The earlier "V2 is the robust runner" conclusion is withdrawn as a book-wide statement.

#### C2 — the green shield is protective, not a leak

The first draft called the 1.9% MFE capture at rung 1 a leak. The reversal test says the opposite.

| Actual exit type | n | V0 | V1 | V2 |
|---|---:|---:|---:|---:|
| `EXIT_GREEN_SHIELD` | 13 | **+₹1,844** | +₹2,762 | **-₹9,712** |
| `EXIT_STALL_TIME` | 15 | -₹11,555 | -₹439 | -₹4,890 |
| `EXIT_DEAD_TRADE` | 13 | -₹13,791 | -₹13,067 | -₹11,593 |
| `EXIT_PROFIT_LOCK` | 22 | +₹20,301 | +₹20,750 | +₹23,065 |
| `EXIT_PROFIT_TARGET` | 8 | +₹30,212 | +₹23,294 | +₹36,903 |

*Raw replay; re-derive the magnitudes on the final-only subset before any promotion. The direction of the green-shield result is the key point, not the exact rupee values.*

On trades that exited through the green shield, V2 **loses ₹11,556 more** than V0. The shield takes 13 trades that had a median MFE of 0.88R and exits them at roughly breakeven (+₹1,844 total). A wide trail without the shield holds them, they reverse, and the same trades become **-₹9,712**.

The same pattern appears at rung level: rung-1 trades make **+₹2,637 (V0)**, **+₹3,554 (V1)**, and **-₹8,920 (V2)**. V1 is the best exit for scratch trades because it keeps a tighter rung structure; V2 is the worst because it has no shield between entry and 1.0R (its `be_r` is 1.00 and its trail only arms at 1.40R).

**Correction:** the 1.9% capture is **insurance premium**, not waste. The shield is doing its job. Do not remove it. Any exit experiment must preserve the stage-1 shield and only widen the **stage-2** trail. The oracle test (V0 on rung 0/1 + V2 on rung 2) produces +₹31,214, *less* than V2-all's +₹34,394, because V2's handling of rung-0 trades is also better (-₹8,766 vs -₹14,631). There is no simple hybrid that dominates; this is why the exit question must be settled forward, per cell, not by another in-sample optimisation.

#### C3 — revenge re-entry is cohort-conditional, not universal

| Group | n | Net | Win% |
|---|---:|---:|---:|
| Core, re-entry after a loss | 10 | **+₹6,637** | **70.0%** |
| Non-core, re-entry after a loss | 30 | **-₹24,526** | 23.3% |
| — NSE OFI | 7 | -₹9,952 | 14.3% |
| — NSE Donchian | 6 | -₹8,102 | 0.0% |
| Core NSE, re-entry after a loss | 2 | +₹907 | 50.0% |
| Core MCX, re-entry after a loss | 8 | +₹5,730 | 75.0% |

A blanket "one entry per symbol per session" rule would have removed **+₹6,637 of core profit**. The leak is not re-entry; it is re-entry **on leak setups**. Section 9.2's candidate rule is corrected: block re-entry only on NSE OFI and NSE Donchian.

#### C4 — trade-count caps hurt the core book

| Cap | Core kept | Core net | All kept | All net |
|---|---:|---:|---:|---:|
| 1 per symbol/day | 19 | +₹10,309 | 31 | -₹3,798 |
| 2 per symbol/day | 25 | +₹16,902 | 58 | -₹22,660 |
| 3 per symbol/day | 30 | +₹20,438 | 71 | -₹26,336 |
| 3 per lane/day | 24 | +₹11,378 | 32 | -₹2,577 |
| 4 per lane/day | 31 | +₹13,843 | 42 | -₹8,920 |
| 8 per lane/day | 37 | +₹23,421 | 75 | -₹24,480 |
| no cap | 37 | +₹23,421 | 107 | -₹23,389 |

A per-symbol cap of 1 improves the **full book** (-₹23,389 → -₹3,798) but cuts the **core book** by more than half (+₹23,421 → +₹10,309). The same is true of per-lane caps: cap 3 looks excellent on the full book and terrible on the core book. This is the clearest illustration of why the two books must never be managed with one rule.

**Correction:** do **not** lower `max_daily_trades` (20/20/30) or `max_trades_per_symbol_day` (12/12/3). They are not the leak. The leak is the setup mix. Removing NSE OFI and NSE Donchian achieves the same reduction in exposure without cutting a single core trade.

#### C5 — the sizing and premium filters are non-monotone

| 1R bucket | All n | All net | Core n | Core net |
|---|---:|---:|---:|---:|
| <₹800 | 9 | +₹3,690 | 3 | +₹3,404 |
| ₹800–1,200 | 42 | -₹8,611 | 15 | +₹669 |
| ₹1,200–1,800 | 27 | -₹3,247 | 10 | +₹5,906 |
| ₹1,800–2,500 | 16 | -₹7,709 | 5 | -₹58 |
| ₹2,500+ | 13 | -₹7,512 | 4 | **+₹13,501** |

The full book's worst bucket is the high-risk one; the core book's **best** bucket is the same high-risk one. A "cap 1R at ₹1,200" rule would have removed the core book's biggest winners (SUNPHARMA, M&M). Do not cap risk per trade.

The same non-monotonicity appears in premium. NSE `20–50` premium is the worst bucket (-₹14,297, 24.1% win, n=29), but raising `min_premium` from 10 to 20 would keep that bucket and remove the profitable `10–20` bucket (+₹464). Premium is not a usable entry filter here.

**Correction:** do not change `min_premium`, `min_trade_risk_rs`, `max_trade_risk_rs`, or `max_lots_cap` on this evidence. The 1R distribution is not a quality signal.

#### C6 — no individual cell is significant (already shown in 15.1)

The practical consequence: the harness must gate the **book**, not the cell, but it must still **report** the cell. A cell-level promotion (e.g., "V2 only for NSE VWAP") requires forward n ≥ 15 in that cell, which does not exist today.

### 15.3 Parameter-by-parameter verdicts

#### Global risk and cadence

| Parameter | Current | Reversal evidence | Verdict | Confidence |
|---|---|---|---|---|
| `ACCOUNT_MAX_DAILY_LOSS_RS` | ₹150,000 | Old-cap replay: **-₹2,337** vs -₹23,389; Dec 14 **-₹9,019** vs -₹29,485. Any cap ₹4k–9k saves ₹17k–22k. | **Restore ₹9,000** | High |
| Crude `max_daily_loss_rs` | ₹150,000 | Same replay; lane stops bind on the worst day | **Restore ₹6,000** | High |
| NatGas `max_daily_loss_rs` | ₹150,000 | Same | **Restore ₹4,000** | High |
| NSE `max_daily_loss_rs` | ₹150,000 | Same | **Restore ₹7,500** | High |
| `max_daily_trades` | 20 / 20 / 30 | Core cap 3 → +₹11,378; cap 4 → +₹13,843; no cap → +₹23,421 | **Keep (do not lower)** | High |
| `max_trades_per_symbol_day` | 12 / 12 / 3 | Core cap 1 → +₹10,309; no cap → +₹23,421 | **Keep (do not lower)** | High |
| `consec_loss_limit` | 2 | Day-stop at k=2 → -₹2,827; k=3 → -₹8,562; k=4 → -₹2,339 (non-monotonic) | **Keep 2** | Medium |
| `consec_loss_cooldown_min` | 15 | 15m all-book replay -₹13,914; 30m -₹8,050; 60m -₹3,125. Core 15m +₹26,406 | **Keep 15** | Medium |
| `post_loss_cooldown_bars` | 2 (10 min) | A 15-min post-loss cooldown leaves core +₹26,406 vs +₹23,421; removes 2 core trades | **Test 3 bars, shadow first** | Low–Medium |
| `post_win_cooldown_bars` | 1 | No separate test; embedded in the cooldown replay | **Keep 1** | Low |
| `ROLLING_LOSS_WINDOW` / `ROLLING_LOSS_MAX_R` | 4 / 2.5 | Replay at 2.5: 93 trades, -₹13,860; core unchanged 37/+₹23,421. At 3.0: -₹20,646. Off: -₹23,389 | **Keep 4 / 2.5; do not weaken** | Medium |
| `max_lots_cap` | 2 | Only three 3-lot trades, all Dec 9 NatGas, before the cap; current 2 is respected | **Keep 2** | High |
| `max_concurrent` | 1 / 1 / 3 | No concurrency telemetry | **Keep** | n/a |
| `OPT_STOP_CATASTROPHIC_R` | 1.35 | Only one trade below -1.35R in 107 | **Keep** | Medium |
| `OPT_STOP_DEEP_BREACH_R` | 0.15 | SL exits average -1.165R (MCX) to -1.239R (NSE), i.e. 16–24% slippage beyond 1R | **Keep; measure slippage** | Medium |
| `MIN_OPT_RISK_PCT` | 0.08 fallback | Profile floors 0.05–0.08; no bound violations | **Keep** | Low |
| `ACCOUNT_CAPITAL_RS` / lane capital | 150k / 110k / 50k / 120k | NSE median 1R ₹1,914 vs crude ₹1,065, NatGas ₹900. Risk parity would cut core NSE winners | **Keep; do not risk-parity yet** | Low |
| `day_lock_start_rs` / `day_lock_keep_pct` | 0 / 0 (disabled) | Cannot replay intraday peak; restoring blindly could cap Dec 11 | **Do not restore without replay** | Low |

#### Per-profile entry and exit

| Parameter | Current | Reversal evidence | Verdict | Confidence |
|---|---|---|---|---|
| Crude `entry_end_hhmm` | 2200 | 21:00+ MCX: 11 trades, **-₹8,290** (crude -₹5,512 at 20% win; NatGas -₹2,778 at 16.7%). Cutoff scan: 20:30 → V2 +₹36,708; 21:00 → +₹37,974; 21:30 → +₹37,244; 22:00 → +₹34,394 | **Shadow gate 21:00; test live after 10 sessions** | Medium |
| NatGas `entry_end_hhmm` | 2230 | Same 21:00+ bucket; NatGas core has 1 trade there (-₹664) | **Shadow gate 21:00** | Low–Medium |
| Crude `min_dte_trading_days` | 2 | Calendar DTE 2 / **trading DTE 2**: 10 trades, **-₹5,310**; core 4, -₹2,094. All are crude on Dec 14; all **pass** the current gate | **Raise 2→3 (shadow first)** | Low–Medium |
| NatGas `min_dte_trading_days` | 2 | NatGas DTE 9–14; parameter is inert | **Keep 2** | High |
| NSE `min_dte_trading_days` | 3 | NSE DTE 15–19; inert | **Keep 3** | High |
| `sl_atr_mult` | 1.40 / 1.60 / 1.50 | No ATR-at-entry field; cannot test | **Keep** | n/a |
| `adx_min` / `adx_lunch_min` | 12 / 12–14 | No ADX-at-entry field | **Keep** | n/a |
| `min_premium` | 40 / 5 / 10 | NSE 20–50 bucket is the worst, 10–20 is positive; non-monotone | **Keep** | Medium |
| `max_rel_spread` / `max_abs_spread` | 5% / 10 / 1.5 / 10 | No spread-at-entry field | **Keep** | n/a |
| `max_break_ext_atr` | 0.90 / 1.15 / 0.85 | No ATR field | **Keep** | n/a |
| `max_vwap_ext_atr` | 2.00 | `VWAP_EXTENDED` is +₹9,838 inside the core book and -₹17,191 globally | **Keep 2.00; never global-block the tag** | High |
| `delta_bounds` | 0.28–0.82 | No delta field | **Keep** | n/a |
| `rung1_arm_r` / `rung1_floor_r` | 0.70/0.25; NSE 0.60/0.20 | Core: 65% reach 0.7R; 62% of those reach 1.25R | **Keep** | Medium |
| `rung2_arm_r` / `rung2_floor_r` | 1.25/0.85; NSE 1.10/0.75 | Core: 41% reach 1.25R; 16% reach 1.85R | **Keep** | Medium |
| `rung3_target_r` | 1.85; NSE 1.65 | Only 16% of core trades reach 1.85R | **Keep** | Medium |
| `unified_stage1_trigger_r` | 0.75 | Green-shield exits V0 **+₹1,844** vs V2 **-₹9,712** | **Keep; the shield is protective** | High |
| `unified_stage2_start_r` | 1.15 / 1.15 / 1.10 | All the variant edge is in stage 2 (core rung-2 V2 +₹45,162 vs V0 +₹37,370) | **Keep; test wider stage-2 trail only** | Medium |
| `stall_max_bars` | 9 / 7 / 8 | STALL exits 15 trades, -₹11,555; V2 improves them by +₹6,664 | **Keep; shadow-test a longer stall** | Low |
| `dead_trade_max_bars` | 8 / 4 / 6 | DEAD exits 13 trades, -₹13,791; V2 +₹2,198 | **Keep** | Medium |
| `IGNITION_ER_MIN` / `IGNITION_ADX_MAX` | 0.28 / 38 | NSE OFI loses under every exit and filter; live MCX OFI is **16 trades, -₹2,142** (crude 8/-₹1,494, NatGas 8/-₹648). The positive MCX crude shadow variant is a **4-trade artifact** (+₹2,475, ex-top-3 -₹198) | **Moot for NSE; MCX OFI shadow-only, not live** | High |
| `SYMBOL_HARD_TARGET_PTS` | per-stock | `EXIT_PROFIT_TARGET` 8 trades, **+₹30,212**, avg 1.93R | **Keep** | Medium |
| `FILTER_ACTION["OPT_BELOW_ATP"]` | SHADOW | 0/3 winners, -₹5,584, **zero core trades**; all 3 are OFI; **n=3 < MIN_SAMPLE_TRADES=20, 4 sessions < MIN_SESSIONS=5** | **Keep SHADOW; not eligible for LIVE** | High |
| `FILTER_ACTION["VWAP_EXTENDED"]`, `["LOW_EFFICIENCY"]` | SHADOW | `VWAP_EXTENDED` split: core **+₹9,838**, OFI **-₹19,952**, other **-₹7,663**. A global block would kill core profit | **Keep SHADOW; never global** | High |
| `FILTER_ACTION["EVAPORATING_BID"]` | SHADOW | -₹12,656 globally, +₹2,679 in the clean book | **Keep SHADOW** | Low |
| `FILTER_ACTION["OVEREXTENDED"]` | LIVE | Ghosts +₹393 on 38 signals; **ex-top-3 -₹5,425** | **Keep LIVE as tail protection** | High |

### 15.4 Ranked parameter recommendations

These are **post-freeze recommendations**, not changes made now. The ranking is by evidence strength × risk reduction, not by backtest P&L.

| Rank | Recommendation | In-sample evidence | Why it is ranked here |
|---:|---|---:|---|
| 1 | **Split the risk control; do not restore the old caps blindly**: (a) realized daily-loss stop, (b) open-risk budget | Old-cap replay: **-₹2,337** vs -₹23,389, but it is an upper-bound illustration; the cap is an **open-risk throttle** that fired at 09:36:53 on Dec 11 with only **-₹1,703 realized** (1.1% of the cap). Post-first-rejection: Dec 9 +₹634, Dec 10 +₹1,586 all / +₹7,179 core, Dec 11 +₹10,371 all / +₹15,542 core, Dec 14 -₹22,091 later / -₹4,110 core | Risk governance, not alpha. The old values conflate two controls and the old-cap replay is not a faithful counterfactual. Separate the semantics first, then calibrate. |
| 2 | **Archive NSE OFI and NSE Donchian in code; keep the 6 core cells** | Removes ₹35,599 of leak; logged core +₹23,421 unaffected | Two independent implementations, every exit, every filter, every side fail. The cleanest kill in the book. The live dispatch still trades OFI; this requires a code gate, not just a shadow-list change (16.5). |
| 3 | **Do not lower trade-count or per-symbol caps** | Core cap 3/lane → +₹11,378 vs +₹23,421; cap 1/symbol → +₹10,309 | A naive "trade less" rule would cut the core book by more than half. Remove the setups, not the trades. |
| 4 | **Shadow-gate MCX entries at 21:00**, then promote if forward confirms | 11 trades, -₹8,290; cutoff 20:30–21:30 all improve V2 by ₹2.3k–3.6k | Consistent across crude and NatGas, and not a knife-edge. Needs forward n because core has only 4 trades there. |
| 5 | **Raise crude `min_dte_trading_days` 2→3 (shadow first)** | 10 trades, -₹5,310; all on Dec 14; calendar DTE 2 = trading DTE 2, so they **pass** the current gate | Real but one-session sample. It is a policy choice to avoid expiry-week crude, not a gate-violation fix. Shadow first. |
| 6 | **Keep V0; shadow V2 per cell** | Final-only V2 core +₹27,821 vs V0 +₹16,848 (+₹10,973), ex-top-3 **+₹4,710**; but **+₹167 ex-NSE-VWAP**, and two cells degrade | The exit edge is one cell and three trades. The raw +₹10,472 ex-top-3 is inflated by non-final rows. Do not switch the book on it. |
| 7 | **Keep `OPT_BELOW_ATP` in SHADOW** | 0/3, -₹5,584, zero core trades; all 3 are OFI; n=3 < 20, 4 sessions < 5 | It fails the repo's own promotion gate and has no target outside OFI. Not a promotion candidate. |
| 8 | **Keep the green shield and rung levels; only test a wider stage-2 trail** | Shield: V0 +₹1,844 vs V2 -₹9,712 on the same trades | The first draft had this backwards. The shield is insurance, not a leak. |
| 9 | **Test `post_loss_cooldown_bars` 2 → 3** | Core 15-min cooldown +₹26,406 vs +₹23,421; full book -₹13,914 | Small, plausible, but 2 core trades drive the improvement. Shadow only. |
| 10 | **Add entry telemetry (ATR, spread, delta, depth) to the decision log** | Cannot test `sl_atr_mult`, `adx_min`, spreads, or delta without it | Without this, half the parameter table can never be falsified. This is the highest long-term value item. |

**Explicitly not recommended:** lowering `max_daily_trades`, lowering `max_trades_per_symbol_day`, capping 1R, raising `min_premium`, switching the whole book to V2, restoring `day_lock_start_rs` without a replay, loosening any ghost/risk cap, or changing `sl_atr_mult` / `adx_min` / spread bounds on untested intuition.

The old-cap replay is an **upper bound**, not a counterfactual: it assumes blocked entries are simply skipped, ignores open-risk and slot interactions, and spans two cap regimes. Do not quote -₹2,337 as "what the old caps would have made." The correct next step is a two-control simulation (realized-loss stop + open-risk budget), not a value restore (16.3).

### 15.5 What cannot be tested with the current logs

These parameters are effectively **unfalsifiable** from `trades.jsonl`:

- `sl_atr_mult` — no ATR at entry.
- `adx_min`, `adx_lunch_min`, `IGNITION_ADX_MAX` — no ADX at entry.
- `max_rel_spread`, `max_abs_spread` — no quoted spread at entry.
- `delta_bounds` — no delta at entry.
- `min_depth_lots_mult`, `min_day_vol_lots` — no depth/volume at entry.
- `max_break_ext_atr`, `max_vwap_ext_atr` — no ATR-normalised extension at entry.
- `min_body_ratio`, `min_vol_ratio` — only pass/fail tags, not values.
- `day_lock_start_rs` / `day_lock_keep_pct` — no intraday equity peak.
- `max_concurrent` — no slot-occupancy timeline.
- `entry_slip_ticks` / `exit_slip_ticks` — no mid vs fill comparison.

**Recommendation:** add these fields to `decisions_*.jsonl` (the decision record already exists) before the next calibration. This is a telemetry change, not a strategy change, and it is the prerequisite for any future parameter tuning. Without it, every future "calibration" will be another exercise in post-hoc selection.

### 15.6 Data drift and the harness changes it forces

At 22:15 on 2026-12-14 the live daemon appended trade #107:

| Field | Value |
|---|---|
| Entry | 2026-12-14 21:58 |
| Lane / symbol | MCX_NATGAS / NATGASMINI |
| Setup | `OFI_EARLY_IGNITION` |
| Net | **-₹586** |
| Exit | `EXIT_DEAD_TRADE`, rung 0 |
| Tag | `VWAP_EXTENDED` |

Consequences:

- All-book net is now **-₹23,389**; the 106-trade snapshot in Sections 2–14 remains the reference.
- Core book is unchanged: **37 trades, +₹23,421**.
- 21:00+ MCX is now **11 trades, -₹8,290** (crude 5 / -₹5,512; NatGas 6 / -₹2,778). The gate finding gets stronger, not weaker.
- The new trade is another example of a `VWAP_EXTENDED` tag inside a leak setup — which is exactly why the tag cannot be globally blocked.

Harness changes required by this section:

1. **Pin the input.** Add `input_sha256` and `snapshot_ts` to every report. A live JSONL must never silently change a golden test.
2. **Per-cell variant table.** `variant_table()` must return ΔV2 and ΔV1 **per cell**, plus an `ex_best_cell` aggregate. A book-wide aggregate alone is misleading (Section 15.2, C1).
3. **Counterfactual module.** Add pure functions:
   - `simulate_realized_loss_stop(trades, daily_stop_inr)`
   - `simulate_open_risk_budget(trades, equity, risk_pct)`
   - `simulate_daily_loss_cap(...)` only as a **legacy alias** that documents the old conflation; do not use it for promotion
   - `simulate_trade_cap(trades, per_lane_cap, per_symbol_cap)`
   - `simulate_cooldown(trades, minutes, after="loss")`
   - `cap_sensitivity(trades)` → the tables in 15.1/15.3
   These are read-only and must be golden-tested against the numbers in this section. The two risk controls must produce separate rejection labels in the decision log (16.3).
4. **New gate G10 — cell consistency.** An exit change passes only if it is positive in **at least 4 of 6 core cells**, has **no cell worse than -₹1,000**, and the **ex-best-cell aggregate is positive**. The current V2 fails this (`ex-NSE-VWAP = +₹167`, PDHL -₹2,715, NatGas Donchian -₹1,399). That is the correct outcome. Use the **final-only** variant table (16.8), not the raw replay.
5. **New gate G11 — risk semantics.** No live promotion unless (a) a realized daily-loss stop and (b) an open-risk budget are separately specified, logged, and tested; and the harness reports both rejection counts independently. Do not require the old cap values; the old regime has no snapshot and conflates the two controls (16.3).
6. **New gate G12 — telemetry.** No parameter-tuning proposal is accepted unless the parameter is measurable in the decision log (Section 15.5).
7. **New gates G13–G16 — report reconciliation, replay completeness, risk-semantics separation, checkpoint/ops integrity.** Specified in 16.10. They are prerequisites for trusting any forward result.

### 15.7 Revised promotion package

| # | Change | Gate |
|---:|---|---|
| 1 | Split risk controls: realized-loss stop + open-risk budget (no blind cap restore) | G11, G15 |
| 2 | Move NSE OFI + NSE Donchian to shadow-only **in the live dispatch** | G1–G6 on core |
| 3 | Keep the 6 core cells live | G1–G6 |
| 4 | Keep V0; shadow V1/V2 per cell | G10 |
| 5 | Keep `OPT_BELOW_ATP` in SHADOW | fails 20-trade/5-session gate; OFI-only |
| 6 | Shadow-gate 21:00 MCX and raise crude DTE 2→3 | 10 sessions, ghost-tagged |
| 7 | Add telemetry fields to the decision log | G12 |
| 8 | Re-run this audit on ≥40 forward core trades | G1–G16 |

### 15.8 One-paragraph summary of the reversal

The core book survived every attack I could make on it. The **exit conclusion did not**: V2 is one cell and three trades, and the green shield I called a leak is actually the insurance that keeps the book alive. The **behavioural conclusion did not**: revenge re-entry is catastrophic only outside the core cells, and the core book's second entries are profitable. The **cadence conclusion did not**: trade-count caps improve the full book by cutting leak trades, but they cut the core book by more than half. The one conclusion that survived everything, and the one I would act on first, is boring: **separate the risk controls.** The old "daily loss" cap is an open-risk throttle, not a realized-loss stop; restoring the old values would recreate the conflation that fired at 09:36 on Dec 11 with only -₹1,703 realized, 1.1% of the cap. Replace it with a realized-loss stop plus an open-risk budget, then calibrate each. That change does not depend on any of the alpha claims being true (16.3).

---

## 16. Project-wide scan: the hidden findings

**Scope.** This section is the result of a second pass over the whole repository, not just the trade ledger: the four daily summaries, four decision logs, 214 orders, all three shadow ledgers, the checkpoint registry and snapshots, `execution/risk_manager.py`, `execution/position_manager.py`, `execution/execution_engine.py`, the DTE gates, the alert and feed logs, the dashboard filter governance and frontend, the `ops/` plists and scripts, `cache/`, the tests, and `mcx-neon-bundle/`. The test suite is green at 85/85, so none of this is a failing-test finding. It is a **measurement and provenance** finding.

**Bottom line.** Four items change how the audit should be read:

1. The report layer does not reconcile: the Dec 9 summary contains **19 trades that are not in `trades.jsonl` or the decision log** (16.1).
2. The "daily loss" cap is an **open-risk throttle**, not a realized-loss stop; it can fire on open risk before realized loss approaches the cap (16.3).
3. **OFI is still live in the dispatch.** The audit's "archive" recommendation was never implemented in code (16.5).
4. The exit-variant replay is **30–44 non-final rows per variant (28–41%)**; the raw V2/V5 numbers are not promotion-grade (16.8).

The rest are execution, ops, security, and session findings that were invisible in the trade-level analysis.

### 16.1 The report layer does not reconcile (new gate G13)

The four daily summaries and the trade log disagree on one session:

| Session | Summary n / net | `trades.jsonl` n / net | Difference |
|---|---:|---:|---:|
| 2026-12-09 | 25 / **-₹7,411.88** | 6 / -₹3,477.57 | **19 / -₹3,934.31** |
| 2026-12-10 | 31 / -₹2,660.88 | 31 / -₹2,660.88 | 0 |
| 2026-12-11 | 36 / +₹12,820.65 | 36 / +₹12,820.65 | 0 |
| 2026-12-13 | 0 / ₹0 | 0 / ₹0 | 0 (Sunday) |
| 2026-12-14 | **no summary file** | 34 live / -₹30,071 | n/a |

The Dec 9 gap is not a rounding issue. The summary's lane mix is **crude 6, NatGas 8, NSE 11**; the surviving log is **crude 2, NatGas 4, NSE 0**. All six surviving trades enter at **19:15 or later**; the summary's 11 NSE trades would have been in the 09:15–15:30 session, which is absent from both logs. The 19 extra trades are not in `decisions_2026-12-09.jsonl` either: that file has exactly **6 `SIGNAL_QUEUED`** rows, matching the 6 logged trades, not the 25 in the summary. Either the logs were reset/rotated at 19:11, or the summary is stale/double-counted; the repository cannot distinguish the two. The extra trades' setups, lanes, and core membership are unknown.

Two smaller provenance mismatches confirm the report layer is not a single source of truth:

- The Dec 9 summary records checkpoint `2026-12-09_v4.0_5day_freeze_until_2026-12-14`; `reports/checkpoints.jsonl` records `2026-12-09_v4.0_hardened_ssot_cockpit`. Neither name appears in the other.
- `shadow_trades.jsonl` has **null `strategy_version` and `checkpoint` on all 107 rows**, while `trades.jsonl`, `shadow_entries.jsonl`, and `shadow_ghosts.jsonl` carry version/checkpoint strings. The exit replay cannot be attributed to a parameter regime from its own rows.

**The logs agree with each other; the summary is the outlier.** Across the four sessions, `SIGNAL_QUEUED` totals **107**, `trades.jsonl` has **107** rows, and `orders_*.jsonl` has **214** rows (exactly 2 per trade). On Dec 9 specifically: **6 queued, 6 trades, 12 orders**. Only the summary says 25. The first Dec 9 decision is at **19:11:05**, so both machine logs begin at the evening restart; the morning session is absent from both. That yields two readings:

1. The summary is right, and both logs were reset/rotated at 19:11, losing 19 morning trades.
2. The summary is stale, double-counted, or produced by a different run, and the 107-trade log is the book.

The repository cannot distinguish them. The audit therefore treats the **107-trade log as the primary book** and the 125/126 figures as a **summary-implied sensitivity case**, not a reconciled truth. If the morning trades were real and any are core, the core book changes; if the summary is stale, the "reconciled" loss is overstated.

| Basis | Trades | Net | Status |
|---|---:|---:|---|
| Logged `trades.jsonl` | 107 | **-₹23,388.89** | **Primary** |
| Summary-implied, 106 snapshot | 125 | **-₹26,737.20** | Sensitivity |
| Summary-implied, 107 live | 126 | **-₹27,323.20** | Sensitivity |

The core book in Sections 3–15 is selected from the **surviving log**, not the summary-implied book. If any of the 19 missing Dec 9 trades belong to the six core cells, the core's Dec 9 number and the "3 of 4 sessions" claim change. This is a conditional caveat, not a reason to discard the core finding, but it must be stated.

**G13 (report reconciliation)** is defined in 16.10. Until it passes, no daily summary should be quoted as the book of record.

### 16.2 Three shadow ledgers, not one — and the ghost ledger cannot be joined

The repository writes three independent shadow datasets, plus a fourth shadow view inside the daily summaries:

| Ledger | Rows | Key | What it measures | Joinable to `trades.jsonl`? |
|---|---:|---|---|---|
| `shadow_trades.jsonl` | 107 | `trade_id` | Exit variants V0–V5 on real trades | **Yes**, by `trade_id` |
| `shadow_entries.jsonl` | 108 | `shadow_id` | Independent entry strategies that never went live | Partially, by symbol/time |
| `shadow_ghosts.jsonl` | 274 | `shadow_id` | Signals blocked by a filter or risk cap | **No** — zero rows carry `trade_id` |
| Daily summary `shadow_*` blocks | by day | aggregate | A snapshot of the above at summary time | No |

The ghost ledger's lack of a `trade_id` is the important one. Every "the cap saved ₹X" statement in Section 8 is a **standalone simulation of the blocked signal**, not a reconciled counterfactual against a live trade. That is acceptable for ranking tags, but it cannot answer "what would the book have done if this trade had been allowed?" without reconstructing the slot, open-risk, and cooldown state at that moment.

The ghost ledger is also **273 unique signals, not 274**: one signal (BAJFINANCE, 2026-12-14 09:43, CE) carries both `GHOST:OVEREXTENDED` and `GHOST:RISK_CONSEC_LOSS_PAUSE`. Cross-tag sums are therefore nearly clean, but not exactly clean.

**Shadow entry strategies: no promotion candidate.** All 108 rows are `category=STRATEGY`. Only three tags are positive, and all three are n=4:

| Tag | n | Net | Win% | Median | Ex-top-3 |
|---|---:|---:|---:|---:|---:|
| `NSE_VWAP_PULLBACK` | 34 | -₹763 | 35.3% | -₹152 | -₹7,803 |
| `NSE_OFI_EARLY_IGNITION` | 22 | **-₹15,057** | 18.2% | -₹856 | **-₹20,775** |
| `NSE_RS_LEADER_BO` | 9 | -₹2,185 | 33.3% | -₹197 | -₹5,500 |
| `MCX_COIL_IGNITION` | 7 | -₹2,445 | 42.9% | -₹997 | -₹4,673 |
| `MCX_NG_EMA_PULLBACK` | 6 | -₹1,388 | 16.7% | -₹272 | -₹1,239 |
| `MCX_US_VWAP_PULLBACK` | 6 | -₹2,934 | 33.3% | -₹531 | -₹3,673 |
| `MCX_NG_OFI_IGNITION` | 5 | -₹758 | 20.0% | -₹116 | -₹547 |
| `MCX_NG_RANGE_IGNITION` | 4 | +₹808 | 100.0% | +₹153 | +₹32 |
| `MCX_CRUDE_OFI_IGNITION` | 4 | +₹2,475 | 75.0% | +₹587 | -₹198 |
| `NSE_ORB_30M` | 4 | -₹2,416 | 25.0% | -₹420 | -₹1,620 |
| `MCX_NG_VWAP_SWEEP` | 4 | +₹894 | 75.0% | +₹271 | -₹254 |
| `MCX_ASIA_RANGE_BO` | 3 | -₹2,925 | 33.3% | -₹1,455 | -₹2,925 |

`NSE_VWAP_PULLBACK` is the only tag with a usable sample (n=34), and it **loses money** (-₹763, 35.3% win, ex-top-3 -₹7,803). It is not a candidate. `NSE_OFI_EARLY_IGNITION` is a **second independent entry implementation** of the OFI idea — the live book is the first; the exit-variant replay reuses the live entries, so it is not independent — and it fails again: 22 trades, 18.2% win, -₹15,057, ex-top-3 -₹20,775. That is the strongest replication evidence in the dataset for archiving NSE OFI.

None of the positive tags clears n=20; none is eligible under the repo's own governance gate. The correct action is **schema unification** (give every shadow row a `trade_id` or a stable `signal_id`, and a non-null `checkpoint`), then one cohort report over all three ledgers.

### 16.3 "Daily loss" is an open-risk throttle, not a realized-loss stop (new gate G15)

This is the most consequential code finding in the scan. `execution/risk_manager.py` has two different checks that share one label:

```python
# hard realized check (lines ~265-268)
if total_day_pnl <= -cfg.ACCOUNT_MAX_DAILY_LOSS_RS:
    return RiskVerdict(False, 0, "ACCOUNT_DAILY_LOSS")
...
# sizing / room check (lines ~327-332)
account_room = cfg.ACCOUNT_MAX_DAILY_LOSS_RS + total_day_pnl - account_open_risk
lane_room    = profile.max_daily_loss_rs + day_pnl - lane_open_risk
if total_risk_1lot > account_room:
    return RiskVerdict(False, 0, "ACCOUNT_DAILY_LOSS")
if total_risk_1lot > lane_room:
    return RiskVerdict(False, 0, "DAILY_LOSS")
```

The second check subtracts **open risk** from the room. With high open risk and realized loss still far from the cap, it can reject a new entry with `ACCOUNT_DAILY_LOSS`. That is what happened on **2026-12-11 at 09:36:53**: the book had only **-₹1,703 realized**, nowhere near the ₹150k cap, and one TCS trade had just closed five seconds earlier. The rejection was the room check, not the hard stop. On Dec 10 there were **54** `ACCOUNT_DAILY_LOSS` rejections; on Dec 14, after the caps were raised to ₹150,000, there were **zero** loss-cap rejections (only slot/cooldown/symbol/limit rejections).

The same label therefore means two different things in the decision log, and the audit's old-cap replay conflates them. It also explains why the old-cap replay (-₹2,337) is an **upper bound**: it assumes every blocked entry is simply skipped and ignores how open risk and slot occupancy would have evolved.

**Post-first-loss-cap counterfactual.** For trades entered after the first `ACCOUNT_DAILY_LOSS`/`DAILY_LOSS` rejection of the session:

| Session | First cap rejection | Later trades (all) | Net | Core trades | Core net |
|---|---|---:|---:|---:|---:|
| 2026-12-09 | 22:26:01 | 1 | +₹634 | 0 | ₹0 |
| 2026-12-10 | 12:15:00 | 25 | +₹1,586 | 9 | **+₹7,179** |
| 2026-12-11 | 09:36:53 | 33 | +₹10,371 | 14 | **+₹15,542** |
| 2026-12-14 | no loss-cap rejection | — | — | — | — |

Dec 14 has no loss-cap rejection because the caps were ₹150k. The relevant Dec 14 counterfactual is different: after the book first crossed **-₹9,000** realized at 11:54, the next **25 entries lost -₹22,091**, of which **7 core entries lost -₹4,110**. That is the cost of having no realized-loss stop at all, and it is not evidence for restoring the old open-risk throttle.

**Recommendation.** Split the control into:

1. a **realized daily-loss stop** (`REALIZED_DAILY_STOP`) that trips on closed P&L only, and
2. an **open-risk budget** (`OPEN_RISK_BUDGET`) that trips on `open_risk + new_risk > budget`.

Log them separately, report both rejection counts in the harness, and calibrate each on its own. Do not restore ₹9,000/₹6,000/₹4,000/₹7,500 as a single number; that regime has no snapshot and was already replaced before the first checkpoint (16.11).

### 16.4 DTE: the 0–2 bucket passes the gate; the recommendation is a policy choice

The DTE parameter is implemented with **trading days**, not calendar days: `trading_days_between(entry, expiry)` excludes weekends and the holidays in `cache/upstox_holidays.json`. The ten crude trades on Dec 14 have **calendar DTE 2 and trading DTE 2**, so they **pass** `min_dte_trading_days=2`. Section 9.6's "DTE 0–2" is a calendar bucket, not a gate violation.

The other lanes are well clear: NatGas trading DTE **7–10**, NSE **10–12**. The ten crude trades net **-₹5,310** (core 4, -₹2,094), all on the Dec 14 disaster day. Raising crude `min_dte_trading_days` from **2 to 3** would exclude them, but this is a **policy choice to avoid expiry-week crude**, not a bug fix. Test it as a shadow gate first; do not hard-code it on one session.

### 16.5 OFI is still live in the dispatch

The audit says "archive NSE OFI." The code does not. In `daemon.py` around line 1208, `evaluate_intrabar_ignition(...)` is called for **every profile** whose underlying tick arrives, with no archived-lane or setup gate. `SHADOW_STRATEGIES_BY_PROFILE` controls the shadow lab only; it is not consulted on the live entry path.

The proof is in the live book:

| Cohort | n | Net | Win% | Ex-top-3 |
|---|---:|---:|---:|---:|
| NSE OFI | 23 | **-₹27,106.77** | 21.7% | -₹34,977 |
| MCX Crude OFI | 8 | -₹1,494.02 | 50.0% | -₹3,933 |
| MCX NatGas OFI | 8 | -₹648.28 | 37.5% | -₹2,482 |
| **All OFI** | **39** | **-₹29,249.07** | **30.8%** | **-₹37,119.56** |

OFI is **36.4% of the 107 trades and 125% of the book loss**. The other 68 trades net **+₹5,860.18**. The 107th trade — appended three minutes after the audit snapshot — is a NatGas OFI trade (-₹586), and the Dec 14 LT trade is an NSE OFI trade (-₹1,595). The "archive" is therefore a live-code change: add an explicit archived-setup gate before `evaluate_intrabar_ignition` can queue an order. Until then, every forward session can add more OFI trades to a cohort the audit has already rejected.

### 16.6 `OPT_BELOW_ATP` fails the repo's own promotion gate

`dashboard/filter_governance.py` sets `MIN_SAMPLE_TRADES = 20` and `MIN_SESSIONS = 5`, and requires both for a LIVE promotion. `OPT_BELOW_ATP` has **3 trades, all OFI, 0 wins, -₹5,583.69**, across 4 sessions. It fails both thresholds. It is not a filter edge; it is a symptom of the OFI archive problem. Keep it SHADOW and let the OFI gate remove its target population.

### 16.7 The filter layer is cohort-conditional, with one real duplicate

Section 8's table stands, but the scan adds three qualifications:

- **Ex-top-3:** `RISK_MAX_DAILY_TRADES` +₹999 and `RISK_SYMBOL_DAILY_CAP` **-₹367**; their positive totals are top-3 dependent. The protective tags are robust: `RISK_SLOT_FULL` **-₹21,435**, `RISK_CONSEC_LOSS_PAUSE` **-₹21,958**, `RISK_ACCOUNT_DAILY_LOSS` **-₹16,186**.
- **`OVEREXTENDED` is tail protection, not alpha:** 38 ghosts, +₹393 raw, **-₹5,425 ex-top-3**. Keeping it LIVE is correct, but it should not be sold as a profit filter.
- **`VWAP_EXTENDED` is the clearest cohort split in the book:** core **+₹9,838**, OFI **-₹19,952**, other **-₹7,663**. A global block would delete core profit to punish OFI. Never global.

The one duplicate is BAJFINANCE 09:43 (CE), carrying `OVEREXTENDED` and `RISK_CONSEC_LOSS_PAUSE`. It is two different reasons for the same signal, not a double-counted trade.

### 16.8 Final-only variant table (the only promotion-grade exit comparison)

The raw V0–V5 table in Section 6 is contaminated by non-final rows. A row is non-final when the variant's exit reason is `MARK_AT_BASE_EXIT`, `NO_TICK_TRAIL`, or `TRACKING_POST_EXIT`. **Every non-final row carries the exact live V0 outcome** (0 mismatches across all five variants). Including them biases every variant toward V0 and dilutes the difference; excluding them is the correct like-for-like comparison, at the cost of a smaller, selected sample. Why the replay produced a V0 clone is not recorded; the non-final exit reason is the only signal.

| Variant | Subset | n | V0 on same rows | Variant | Delta | Win% | Median | Ex-top-3 |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| V1_CLASSIC_3RUNG | all | 75 | -₹5,250 | **+₹4,204** | +₹9,454 | 60.0% | +₹124 | -₹10,281 |
| V1_CLASSIC_3RUNG | core | 29 | +₹18,359 | **+₹20,237** | +₹1,878 | **69.0%** | +₹205 | **+₹5,752** |
| V2_WIDE_RUNNER | all | 67 | -₹13,096 | -₹8,161 | +₹4,935 | 40.3% | -₹872 | -₹31,272 |
| V2_WIDE_RUNNER | core | 27 | +₹16,848 | **+₹27,821** | **+₹10,973** | 59.3% | +₹785 | +₹4,710 |
| V5_NO_TRAIL_EOD | all | 63 | -₹15,937 | +₹35,786 | +₹51,723 | 20.6% | -₹1,144 | -₹16,653 |
| V5_NO_TRAIL_EOD | core | 24 | +₹13,446 | +₹28,788 | +₹15,342 | 20.8% | -₹1,105 | **-₹14,478** |

Non-final counts:

| Variant | Non-final | `MARK_AT_BASE_EXIT` | `NO_TICK_TRAIL` | `TRACKING_POST_EXIT` |
|---|---:|---:|---:|---:|
| V1_CLASSIC_3RUNG | 32 | 13 | 18 | 1 |
| V2_WIDE_RUNNER | 39 | 20 | 18 | 1 |
| V3_FIXED_20R | 37 | 17 | 18 | 2 |
| V4_UNIFIED_TIGHT | 30 | 11 | 18 | 1 |
| V5_NO_TRAIL_EOD | 44 | 22 | 18 | 4 |

The missingness is not random. `NO_TICK_TRAIL` is concentrated in restored positions: **Dec 10 = 6** (2 crude, 2 NatGas, 2 NSE), **Dec 11 = 4** (2 crude, 2 NSE), **Dec 14 = 8** (all NSE). `execution/position_manager.py` around line 465 sets `tick_trail_complete=False` unconditionally on restore, so a daemon restart converts any open position into a non-final replay row. That is a **telemetry gap**, not a strategy result.

**What survives:**

- **V2 core still beats V0 by +₹10,973** on the final-only subset, but the ex-top-3 is **+₹4,710**, not the raw +₹10,472. The cell-level conclusion from 15.2 is unchanged: the uplift is the NSE `VWAP_RECLAIM_REV` cell, and V2 loses money on two other cells.
- **V5 is still a lottery ticket.** Final-only core +₹28,788 looks large, but 20.8% win, negative median, ex-top-3 **-₹14,478**, and -₹8,062 on Dec 14. It is the worst possible post-Dec-11 promotion.
- **V1 is the most robust final-only core variant**: 69.0% win, positive ex-top-3, and a smaller +₹1,878 uplift. If the desk wants one conservative exit change, V1 is a better candidate than V2 on fragility grounds — but it still needs a final-only per-cell table and G10 before promotion.

**G14 (replay completeness)** is defined in 16.10. A variant with >20% non-final rows is `INCONCLUSIVE`, not a candidate.

### 16.9 Ops: the canonical LaunchAgent is not installed, and the lock guard checks the wrong path

This is an operational single-point-of-failure finding, not a strategy finding.

- `ops/com.titanium.mcx.paper.plist` is the canonical plist, and it points at this repo's `.venv/bin/python` and `daemon.py`. It is **not installed** in `~/Library/LaunchAgents/`.
- The installed plists are `com.titanium.launcher`, `com.titanium.scheduler`, and `com.titanium.upstox.relay`. They are wired to the sibling project: the scheduler runs the **sibling `.venv/bin/python3`**, the launcher script defaults `TRADING_DIR` to **`/Users/raj/Desktop/Intraday Automated Trading`**, and the relay script references the sibling holiday cache. `launchctl list` shows `com.titanium.launcher` with a non-zero last exit status.
- The daemon currently running (PID 51752, started 13:49) has the correct working directory and command line for this repo, but it was started **outside** the canonical plist, with Homebrew Python rather than the repo `.venv`. If it dies, the installed agents do not point at this repo; the launcher would attempt the sibling path (and is currently failing), so an automatic restart of this repo is **not guaranteed**.
- `ops/start_detached.sh` checks `reports/.daemon.lock` (line 29), but `core/config.py` sets `LOCK_FILE = PKG_DIR / ".daemon.lock"`, i.e. the **repo root**. `reports/.daemon.lock` does not exist; the root `.daemon.lock` does. The guard therefore never sees a live lock and can start a duplicate daemon against the same state.
- The same script falls back to a **sibling venv** if this project's `.venv` is missing. That is a cross-project contamination path, not a resilience feature.
- `.venv` was rebuilt at **14:17**, 28 minutes after the daemon started at 13:49. The running process and the test gate are not guaranteed to share site-packages.

**Recommendation (post-freeze):** make the lock path a single constant used by both the daemon and the start script; fail closed if the lock exists or the venv is missing; install exactly one canonical plist for this repo; remove the sibling fallback. **G16** in 16.10.

### 16.10 New gates G13–G16

| ID | Gate | Pass condition | Failure action |
|---|---|---|---|
| **G13** | Report reconciliation | For every session: summary trades == `trades.jsonl` count, summary net == sum of trade net (±₹0.01), every trade has a decision and exactly 2 orders, every `SIGNAL_QUEUED` maps to a trade or an explicit cancel | `RECONCILIATION_FAIL`; no promotion; no daily-summary quote |
| **G14** | Replay completeness | Final rows ≥ 80% of the cohort; non-final count reported by reason/day/lane; `NO_TICK_TRAIL` = 0 for promotion; exact V0 clones detected and labeled `CLONE` | `INCONCLUSIVE`; variant cannot be promoted |
| **G15** | Risk-semantics separation | `REALIZED_DAILY_STOP` and `OPEN_RISK_BUDGET` are distinct reason codes, separately logged and separately reported; no cap change without both | `RISK_SEMANTICS_UNPROVEN`; no cap change |
| **G16** | Checkpoint/ops integrity | Params hash matches a registered checkpoint; every registry path exists; every trade's `checkpoint` string exists in the registry; lock path == `cfg.LOCK_FILE`; exactly one LaunchAgent points at this repo; no sibling-venv fallback | `INTEGRITY_FAIL`; no live change |

G13 is the first gate because every other measurement depends on it. G15 is second because it is the only risk control that can be fixed without an alpha claim. G14 is third because the exit study is the largest source of promotion pressure. G16 is fourth because it protects against silently running the wrong code.

### 16.11 Checkpoint integrity: the four sessions span at least two parameter regimes

`reports/checkpoints.jsonl` has three entries, and none is a clean pre-change snapshot:

| Registry timestamp | Claim | Reality |
|---|---|---|
| 2026-12-09 17:05 | `2026-12-09_v4.0_hardened_ssot_cockpit` | `backup_dir` **`checkpoints/2026-12-09_pre_v4.0` does not exist** |
| 2026-12-11 14:32 | `2026-12-11_pre_security_hardening` | Explicitly labeled **"Backfilled registry entry"**; already has ₹150k caps |
| 2026-12-11 20:22 | `2026-12-11_2022_mcx_exit_hard_targets` | Points at **`checkpoints/params_history/trading_params_20261213_active.py`**, a file dated **2026-12-13 18:03** |

Current `trading_params.py` hash `4ca36af9…` matches the **12-13** active snapshot. The 12-11 14:32 snapshot hash `8cce7c0b…` differs and already contains `ACCOUNT_MAX_DAILY_LOSS_RS = 150_000`, crude/NatGas `max_daily_loss_rs = 150_000`, `base_keep=0.50`, `slope=0.18`, `max_keep=0.80/0.82`, and **no MCX hard targets** (the NSE hard target is unchanged). Current code has `base_keep=0.60`, `slope=0.22`, `max_keep=0.85`, and hard targets **2.25R / ₹3,500 crude** and **2.00R / ₹2,000 NatGas**. NSE exit parameters are unchanged.

So the caps were already raised **by** 14:32 on Dec 11, with no snapshot of the ₹9,000/₹6,000/₹4,000/₹7,500 regime, and the MCX exit change happened sometime between 12-11 14:32 and 12-13 18:03. The four sessions are therefore **not one parameter regime**. Dec 11's +₹12,821 cannot be attributed to strategy alone; part of it may be the new MCX exits. This is another reason the audit's forward test must pin a params hash and treat the historical replay as regime-mixed.

**Trades carry a checkpoint string that is not in the registry:** 101/107 trades say `2026-12-09_v4.0_5day_freeze_until_2026-12-14`, which appears nowhere in `reports/checkpoints.jsonl`; 6/107 say the registered `…hardened_ssot_cockpit`. The string is generated from a constant, not from an actual snapshot. G16 makes this a hard failure.

### 16.12 Execution and charges: the paper fill model is optimistic in one specific way

The charge identity holds on **107/107 trades**: `gross - charges = net`. Total charges are **₹11,655.14**, median **₹96.63**, NSE average **₹131.04**, median **8.1% of 1R**. On Dec 10 the book was gross **+₹494** and net **-₹2,661**: 31 trades donated ₹3,155 in charges for a flat tape. That is the overtrading signature, and it is visible only at the charge level.

The paper fill model is a **5-depth VWAP plus fixed slippage ticks** (`execution/execution_engine.py`), with exactly **2 orders per trade** (214 orders, all `FILLED`) and no partial fills, rejects, or queue position. Stop slippage in the replay is gap/delay, not depth impact. In fast markets the live book will therefore be **worse** than -₹23,389, not better. Any forward gate that assumes paper fills are conservative is wrong.

### 16.13 Session buckets: the repo's own buckets tell a cleaner story than the hourly table

Using the repo's session labels:

| Repo bucket | n | Net | Win% | Core n | Core net | Core win% |
|---|---:|---:|---:|---:|---:|---:|
| MCX ASIA (<13:30) | 10 | +₹9 | 60.0% | 2 | -₹654 | 50.0% |
| MCX EUROPE (13:30–17:30) | 17 | +₹199 | 47.1% | 8 | **+₹3,232** | 62.5% |
| MCX US (>17:30) | 32 | **-₹2,631** | 43.8% | 15 | **+₹6,191** | 66.7% |
| NSE OPEN_DRIVE (<10:30) | 14 | -₹8,200 | 28.6% | 4 | **+₹8,040** | 50.0% |
| NSE MIDDAY (<13:00) | 21 | -₹2,832 | 38.1% | 6 | **+₹8,218** | 66.7% |
| NSE POST_LUNCH (<14:15) | 9 | -₹7,631 | 22.2% | 0 | ₹0 | — |
| NSE POWER_HOUR | 4 | -₹2,303 | 25.0% | 2 | -₹1,605 | 0.0% |

The MCX US bucket hides the real split. Of its 32 trades, the **21 trades before 21:00** make **+₹5,659** (core 11, **+₹9,570**, 81.8% win), while the **11 trades at/after 21:00** make **-₹8,290** (core 4, **-₹3,380**, 25.0% win). The 21:00 hour alone is **9 trades, -₹7,410, 11.1% win**; the 22:00 hour adds 2 trades, -₹880, both non-core. Section 9.4's 21:00 table (8 / -₹6,825 / 12.5%) is the 106 snapshot; the 107th trade is the 22:00 NatGas OFI, so the live 21:00+ total is 11 / -₹8,290. The two are consistent.

The reading is cohort-conditional again: **NSE core works in OPEN_DRIVE and MIDDAY, not POWER_HOUR; MCX core works in the early US slice and Europe, and loses after 21:00.** With n=2–15 per cell, this is a shadow-gate hypothesis, not a hard session rule. Do not block a whole session globally; the 21:00 cutoff is the one cut with a large, consistent negative cell.

### 16.14 Security bundle triage: most of the bundle is already mitigated

`mcx-neon-bundle/` is a snapshot of an **older code state**. Its manual audit claims **0 Critical, 3 High, 4 Medium, 2 Low**; its own Trivy report returned **0 findings** because the requirements were unpinned at scan time. Current code has moved:

| Bundle finding | Current status |
|---|---|
| HIGH-1: static CSRF header / OR check | **Mitigated**: `_check_csrf` requires token **and** same-origin, with `hmac.compare_digest` |
| HIGH-2: rollback path traversal | **Mitigated**: resolved path containment + `ast.parse()` before copy/reload |
| HIGH-3: no CSP / unescaped `innerHTML` | **Partly mitigated**: CSP and `X-Content-Type-Options` are set; `esc()` exists and is used at sampled sinks. **50 `innerHTML` sinks remain**; CSP allows `'unsafe-inline'`. Residual XSS risk is unverified field-by-field, not a confirmed exploit. |
| MED-1: Flask dev server + SSE | **Open**: `app.run(..., threaded=True)` and an infinite SSE generator per tab |
| MED-2: full-file JSONL scans / unlocked appends | **Open**: append-only JSONL with no per-file lock; writes are single-writer in practice, but readers can observe a partial final line and a second process would interleave |
| MED-3: unpinned requirements | **Mitigated**: `requirements.txt` and `requirements.lock` are pinned |
| MED-4: blocking `urllib` / silent parse errors | **Open**: 15–30s synchronous calls; JSONL readers swallow exceptions |

The practical takeaway: do not quote "3 High" as the current risk state. The remaining real items are MED-1, MED-2, and MED-4, plus the unverified `innerHTML` surface. None of them should be fixed during the freeze; they belong in the post-freeze hardening batch.

### 16.15 Cache, feed, and alerting: the operational signal is thin

- **Ban-list cache:** only `nse_fo_ban_2026-12-11.txt` and `nse_fo_ban_2026-12-14.txt` exist, and they contain the **same five symbols** (AMBUJACEM, APLAPOLLO, KAYNES, MANAPPURAM, SAIL). None of the 13 traded NSE symbols is on either list, so the ban filter was never exercised by the live book. Two identical lists on different dates is either a genuine two-session ban or a stale source; the repo cannot distinguish. Dec 9/10 caches are absent entirely.
- **BOD cache:** only Dec 11 and Dec 14 exist. The missing Dec 9/10 BOD files are consistent with the missing-session problem in 16.1.
- **Feed outages:** 13 pause alerts, 12 resumes, max **652 seconds** on **2026-12-14 at 11:35**. The 652s pause was followed by NSE entries at 11:37, 11:44, and 11:48; two lost. Causality is not established, but a 10-minute stale feed immediately before three entries is a regime risk worth tagging.
- **Alert log:** 3,785 rows, of which **3,760 (99.3%) are one resolved watchdog `AttributeError`** from Dec 11 10:21–13:31. Only **25 rows** are operational. The error is fixed in code (`core/clock.py` now aliases `is_eia_flatten_time = is_eia_flatten_window`), and the dashboard suppresses it. But the alert file is not a usable operational signal, and the dashboard's `md_marks_fixed` heuristic can mark an unrelated current error as fixed if the brief contains "FIXED" near a watchdog keyword. Treat the dashboard's "Ops: System Clean" badge as a summary of a noisy log, not proof of health.
- **EIA flatten:** the alias exists now, so the original AttributeError is genuinely fixed. The 3,760 errors ran on **Friday 2026-12-11**, when no crude/NatGas EIA release window was active, so the likely P&L impact is zero; the finding is alert-log pollution and a latent-path failure, not a proven trading loss.

### 16.16 What this changes in the audit

| Earlier statement | Corrected reading | Where |
|---|---|---|
| Book is 106 trades / -₹22,803 | Logged book is 106 / -₹22,803; the summary-implied book is **125 / -₹26,737.20** (126 / -₹27,323.20 with #107), but the logs agree with each other and the summary is the outlier | 16.1 |
| Core book +₹23,421 | Logged core; 19 summary-only Dec 9 trades are unclassified, so core membership is conditional | 16.1 |
| V2 core +₹34,394, ex-top-3 +₹10,472 | Raw replay; final-only **+₹27,821** vs V0 +₹16,848, ex-top-3 **+₹4,710** | 16.8 |
| V5 core +₹38,763 | Raw replay; final-only **+₹28,788**, 20.8% win, ex-top-3 **-₹14,478** | 16.8 |
| Restore the old daily-loss caps | Split into **realized stop + open-risk budget**; the old cap is a throttle, not a stop | 16.3 |
| NSE OFI archived | Still live in `daemon.py`; 39 live OFI trades, -₹29,249 | 16.5 |
| `OPT_BELOW_ATP` promotable | Fails the 20-trade/5-session gate; 3 trades, all OFI | 16.6 |
| Crude DTE ≤ 2 is a gate violation | It **passes** trading-day DTE=2; raising to 3 is a policy choice | 16.4 |

**Ranked addendum (post-freeze):**

1. **G13 reconciliation** — fix the report/log provenance before any forward measurement.
2. **G15 risk semantics** — separate the realized stop from the open-risk budget; log both.
3. **Live OFI gate** — make the archive real in `daemon.py`, not just in the shadow list.
4. **Lock path + canonical plist** — one lock constant, one LaunchAgent, no sibling fallback.
5. **G14 replay completeness** — forbid variant promotion on non-final rows.
6. **G16 checkpoint integrity** — hash, path, and checkpoint-string validation.
7. **The harness** — only after 1–6 pass.

### 16.17 New open questions for the desk

1. **Where did the 19 Dec 9 trades go?** Which process wrote the summary, and were any of them core cells? Until this is answered, every "4-session" statement is really a "3 complete sessions + 1 partial" statement.
2. **What was the exact time of the MCX exit change?** The 12-11 14:32 snapshot has the old exits; the 12-13 18:03 file has the new ones. The activation time is not recorded, so Dec 11 is a mixed-regime day.
3. **Which process actually trades this repo?** The canonical plist is not installed; the running daemon was started manually with Homebrew Python; the installed agents point at a sibling project. The answer matters for any forward test.
4. **Was the ₹150k cap intentional?** The comments say "unrestricted paper-research mode until Dec 24," which is a deliberate choice, but there is no snapshot or approval record. Treat it as a known regime, not an accident.
5. **Are the ghost P&L marks using the same fill model as the live book?** The ghost ledger has fills, charges, and MFE/MAE, but no `trade_id` and no documented mark source. If it uses a different model, the "caps saved ₹X" ranking is not comparable to the trade ledger.
6. **Did the 652-second feed outage on Dec 14 corrupt any open-position mark?** The three entries after the resume are visible; the open-position state at 11:35 is not.

---

## Appendix A — Reproduction (read-only)

All figures were produced with stdlib Python against the JSONL. The essential queries:

```bash
# baseline
.venv/bin/python - <<'PY'
import json
T=[json.loads(l) for l in open('reports/trades.jsonl')]
print(len(T), sum(t['net_pnl_inr'] for t in T), sum(t['charges_inr'] for t in T))
PY

# core book
.venv/bin/python - <<'PY'
import json
T=[json.loads(l) for l in open('reports/trades.jsonl')]
core=lambda t:(t['lane']=='NSE_STOCKS' and t['setup_reason'] in ('VWAP_RECLAIM_REV','PDHL_5M','FAILED_BO_REV')) or (t['lane']=='MCX_CRUDE' and t['setup_reason']=='DONCHIAN_5M') or (t['lane']=='MCX_NATGAS' and t['setup_reason'] in ('DONCHIAN_5M','VWAP_RECLAIM_REV'))
C=[t for t in T if core(t)]
print(len(C), sum(t['net_pnl_inr'] for t in C))
PY
```

The full scripts used for every table are reproducible from this document; each table states its filter. The golden values in `tests/test_cohort_lab.py` pin the results so future drift is caught.

## Appendix B — Glossary

| Term | Meaning |
|---|---|
| **Rung 1 / Rung 2** | First and second profit targets in the exit ladder (`active_rung_reached`) |
| **MFE** | Maximum favourable excursion, in R, reached before exit |
| **Capture** | `net_r / mfe_r`; how much of the best available move the exit kept |
| **PF** | Profit factor: gross wins / gross losses |
| **Ex-top-3** | Net P&L after removing the three best trades; a fragility test |
| **Core book** | The 6 lane×setup cells in `core-v1` |
| **Leak cells** | NSE OFI and NSE Donchian |
| **Ghost** | A signal blocked by a filter or risk cap, with hypothetical P&L |
| **V0–V5** | Exit variants in `SHADOW_VARIANTS`: baseline, 3-rung, wide runner, fixed 20R, unified tight, no-trail EOD |

## Appendix C — Change log

| Version | Date | Change |
|---|---|---|
| 1.0 | 2026-12-14 | Initial audit: baseline, core book, OFI post-mortem, exit study, filter paradox, risk caps, layer-two findings, harness specification |
| 1.1 | 2026-12-14 | Added Section 15 (reverse engineering): leave-one-out, null models, per-cell bootstrap, four thesis corrections (V2 = one cell, green shield is protective, re-entry is cohort-conditional, trade caps hurt the core), full parameter verdict table, ranked recommendations, untestable-parameter list, G10–G12, and the 107th-trade data-drift note |
| 1.2 | 2026-12-14 | Added Section 16 (project-wide scan): Dec 9 report reconciliation gap, three shadow ledgers, open-risk vs realized-loss semantics, trading-day DTE, live OFI dispatch, `OPT_BELOW_ATP` governance gate, final-only variant table, LaunchAgent/lock-path ops findings, checkpoint/regime timeline, execution/charge model, session buckets, security-bundle triage, cache/feed/alert integrity, G13–G16, and the revised reading table. Corrected Section 8.1, 9.6, 15.3–15.7, and the TL;DR. Only this file was modified. |

---

*End of audit. This file is the only artifact created. No code, parameter, test, or report file was modified.*
