# CODEBASE_FACT_SHEET — MCX & Stock Options Paper Trading (`v4.7` / `cp_20261225_v47_per_symbol_setups`)

> Source: Pure `.py` files only (verified via AST + line inspection; zero trade logs/CSVs/SQLite/secrets read). External non-secret config files directly imported/loaded: `NOT_IN_CODE` (all params live in `trading_params.py`; runtime BOD master `complete.json.gz` fetched from Upstox).

## 1. ACTIVE_FILES

| path | lines | role | sha256_12 |
| --- | ---: | --- | --- |
| `daemon.py` | 2761 | Main async runtime: WS tick router, bar-close dispatch, 30s feed breaker, REST/clock watchdog, EOD flatten, dashboard thread | `c2e699a36d3f` |
| `trading_params.py` | 438 | SSOT constants, fee rates, lane profiles, `FIXED_LOTS_BY_SYMBOL`, `SYMBOL_ALLOWED_SETUPS`, `FILTER_ACTION`, `SHADOW_VARIANTS` | `4ac9781b07e9` |
| `core/config.py` | 431 | `AssetProfile` dataclass, `PROFILES` builder, `filter_action()`, `compute_account_max_daily_loss_rs()`, `validate_config()` | `845a8ff62160` |
| `core/models.py` | 428 | Dataclasses/enums: `Quote`, `DepthLevel`, `Bar`, `Contract`, `Signal`, `DecisionEvent`, `Order`, `PaperFill`, `Position`, `ClosedTrade`, `RiskVerdict` | `fc90dbedceb2` |
| `core/clock.py` | 220 | IST clock, US DST (`America/New_York`), exchange hours, entry/EOD/EIA/shutdown windows, session buckets, 03:30 IST token expiry | `8d6cd5f9bdcd` |
| `core/pricing.py` | 220 | Tick rounding, statutory `compute_order_charges()`, 5-depth `book_price()`, `effective_quote_max_age()`, `compute_opt_risk_pts()` | `288febd1f801` |
| `core/io_utils.py` | 318 | HTTPS guard, locked JSONL append/read, atomic JSON/text writes, dashboard server launcher & default radar/ticker rows | `9102ca657933` |
| `feed/v3_feed.py` | 777 | Custom Upstox V3 WS client: authorize, protobuf decode, `marketInfo` merge, dedup, keepalive/ping, reconnect, 401/403 token expiry | `7971dd579494` |
| `feed/MarketDataFeed_pb2.py` | 71 | Proto3 Upstox V3 market-data descriptor (dynamically loaded by `feed/v3_feed.py:70-79`) | `15331c0df8ce` |
| `feed/market_data.py` | 1238 | `MarketDataStore`: 1m/5m/15m/60m bar builder, EMA/ATR/ADX/ER/VWAP/vol_ratio, OFI-z/tape/IV/OI microstructure, Nifty RS | `80b8127148d3` |
| `feed/instrument_resolver.py` | 660 | Upstox BOD `complete.json.gz` parser, holiday/F&O ban/earnings blackout, MCX aligned expiry, `(ATM, ITM-1, OTM-1)` strike resolver | `f57db554b152` |
| `feed/candle_fetcher.py` | 185 | Upstox V3 historical + intraday candle REST fetcher (15 req/s & 1500/30m rate limiter, 429 backoff) | `e3a11aaef1e9` |
| `feed/upstox_broker_api.py` | 225 | Read-only Upstox REST wrapper: `/v2/charges/brokerage`, `/v2/market/timings`, `/v2/market/status`, `/v3/market-quote/option-greek` | `b0495c617f76` |
| `strategy/strategy_engine.py` | 2460 | G1–G9 evaluation on closed 5m bars, 9 setups, strike scoring, LIVE/SHADOW filter governance, friction kill-switches, `decisions_*.jsonl` | `10c19278f8d9` |
| `execution/risk_manager.py` | 521 | Shared capital pool, daily loss caps, open-risk room, consec-loss/post-loss cooldowns, lane/recovery pause, fixed-lot + freeze-qty sizing | `dac4ef8db444` |
| `execution/execution_engine.py` | 188 | Paper order simulator: 5-depth book VWAP fill, live brokerage API hook w/ statutory fallback, `orders_*.jsonl` logger | `6103e5b95957` |
| `execution/exits.py` | 511 | Stateless exit math: 4-stage R-ladder (`R0.3/R1/R2/R3`), Gear-1 trail, catastrophic/deep-SL/micro-stub guards, MCX shadow exits | `16b93dbb0b06` |
| `execution/position_manager.py` | 838 | Open position lifecycle, 2-tick confirmed peak, tick/underlying/5m/clock exits, `open_positions.json` & `trades.jsonl` persistence | `bf5dd3c60ae9` |
| `shadow/shadow_lab.py` | 760 | Pillar B blocked-filter ghost simulator & `shadow_ghosts.jsonl` / `shadow_state.json` persistence | `dede675ad6b8` |
| `shadow/shadow_evaluator.py` | 966 | Pillar C post-exit counterfactual evaluator (`V0..V3`), live pending tracking, `shadow_eval.jsonl` persistence | `d1e68634121a` |
| `dashboard/paper_dashboard.py` | 1043 | Flask + SSE local UI (`127.0.0.1:8501`), CSRF-guarded lane pause / manual flatten / restart endpoints | `ccfed4ae1416` |
| `dashboard/analytics.py` | 776 | Performance KPIs, drawdown, fee-drag, giveback, nightly Quant Brief Markdown generator | `6c32cdacfc37` |
| `dashboard/forensics.py` | 1589 | Forensics tab payload: setup/symbol/session heatmaps, shadow bakeoff, ghost verdicts, action cards | `489e980a4489` |
| `dashboard/instrument_lab.py` | 1022 | Instrument Lab payload: canonical config snapshot hash, diff ledger, filter toggle impact analysis | `ac5fccb30dfd` |
| `*/__init__.py` (6 files) | 8 | Package markers: `core` (1L `5b225f1db00c`), `feed` (3L `04f41ff1fe24`), `strategy` (1L `f55154162daf`), `execution` (1L `624f6d633393`), `shadow` (1L `707c54cc479f`), `dashboard` (1L `fcb8a09070cf`) | — |

**Legacy/unused `.py` files**: None (all 30 `.py` files are reachable from `daemon.py`).

## 2. INSTRUMENTS_AND_MODE

- **Exchanges & Segments**:
  - `MCX_FO`: Commodity options on futures — `CRUDEOIL` (lane `MCX_CRUDE`), `NATGASMINI` (lane `MCX_NATGAS`; aligns expiry with `NATURALGAS` futures in `feed/instrument_resolver.py`) (`trading_params.py:250-345`).
  - `NSE_FO`: Stock options (lane `NSE_STOCKS`) — 8 symbols: `RELIANCE`, `HDFCBANK`, `ICICIBANK`, `INFY`, `BHARTIARTL`, `LT`, `M&M`, `SUNPHARMA` (`trading_params.py:113-139`); underlying bars from `NSE_EQ`, relative strength vs `NSE_INDEX|Nifty 50` (`strategy/strategy_engine.py:870-873`).
- **Direction & Holding**: Long options only — BUY `CE` or BUY `PE` (`daemon.py:2191`); intraday only (`pos.entry_ts.date() < now.date()` forces immediate `EXIT_EOD` at `execution/position_manager.py:579-580`).
- **Expiry & Strike Selection**:
  - `min_dte_trading_days = 1` for all 3 profiles (`trading_params.py:257,305,353`; trading days strictly after `as_of`, excluding weekends + exchange holidays). MCX `resolve_aligned_expiry` picks option expiry aligned to `nearest_future(..., min_dte=2)` if `(fut_exp - opt_exp).days > 14` (`feed/instrument_resolver.py`).
  - Candidates: `(ATM, ITM-1, OTM-1)` snapped to listed strikes; scored by `-25.0 * rel_spread + 0.25 * log1p(depth_lots) - 2.0 * abs(delta - 0.55) - (1.5 if delta < 0.35 else 0)` (`strategy/strategy_engine.py:1667`), tie-break ATM > ITM-1 > OTM-1.
- **Trading Hours & Cutoffs (IST; US DST via `ZoneInfo("America/New_York")`, `core/clock.py:43-128`)**:
  - Market open (`core/clock.py:56-72`): `MCX_FO` 09:00–23:30 (summer) / 23:55 (winter); `NSE_FO`/`NSE_EQ` 09:15–15:45 (comment notes SEBI CAS 2.0: Cash 09:15–15:30, CAS 15:30–15:40, Non-expiry F&O 15:45 at `trading_params.py:72-73`; no separate CAS logic in code).
  - Entry windows (`core/clock.py:107-128`, `trading_params.py:253-256,301-304,349-352`):
    - `NSE_STOCK`: 09:30–14:45; EOD flatten 15:15 (`daemon.py:2411-2432`).
    - `CRUDEOIL`: 13:30–21:00 (summer & winter — `start_hm < 1700` skips winter start shift); EOD flatten 23:15 (summer) / 23:35 (winter) (`daemon.py:2441-2466`).
    - `NATGASMINI`: 13:30–22:30 (summer) / 13:30–23:00 (winter); EOD flatten 23:15 / 23:35.
  - Weekly EIA windows (`trading_params.py:82-94`, `core/clock.py:130-177`): Wed Crude & Thu NatGas — entry blackout 19:45–20:15 (summer) / 20:45–21:15 (winter); flatten unlocked positions 19:55–20:10 / 20:55–21:10.
  - EOD summary & standby (`core/clock.py:75-104`, `daemon.py:2474-2492`): 23:40 (summer) / 23:58 (winter); `DAEMON_STANDBY_24X7 = True` (`trading_params.py:31`).

## 3. UPSTOX_FEED_SCHEMA

- **SDK / Version & Modes**: Custom asyncio client `UpstoxV3FeedClient` using Upstox V3 Protobuf (`feed/MarketDataFeed_pb2.py`, proto3) via `https://api.upstox.com/v3/feed/market-data-feed/authorize` (`feed/v3_feed.py:26,70-79`). Subscribes in `"full"` mode in batches of 50 keys (50ms sleep, `feed/v3_feed.py:209-221`), cap `MAX_WS_SUBSCRIPTIONS = 1500` (sheds non-priority keys, keeping open live + shadow keys via `_priority_instrument_keys`, `daemon.py:329-340`).
- **Fields Parsed & Used**: `currentTs` (epoch ms -> IST-aware `Quote.ts`, `feed/v3_feed.py:361`), `type` (`initial_feed` -> `is_snapshot=True`, `feed/v3_feed.py:368`), `marketInfo.segmentStatus` (`feed/v3_feed.py:322-345`), `ltpc.{ltp, ltt, ltq, cp}`, `marketLevel.bidAskQuote[:5]` (`bidP, bidQ, askP, askQ`, `feed/v3_feed.py:470-482`), `atp`, `vtt`, `oi`, `tbq`, `tsq`, `iv`, `optionGreeks.delta`, `marketOHLC.ohlc` where `interval == "1d"` (session open/high/low, `feed/v3_feed.py:379-396`).
- **Fields Parsed / Present but Unused in Strategy/Filters/Exits**: `optionGreeks.rho` (not extracted), `marketOHLC` non-`"1d"` intervals (`I1`/`I30` skipped), `DepthLevel.orders` (hardcoded `0`), `optionGreeks.{gamma, theta, vega}` (recorded in `entry_telemetry` only, never read by strategy/filters/exits).
- **Timestamps & Ordering**: Exchange `currentTs` -> IST-aware `Quote.ts`; `ltpc.ltt` -> IST-aware `Quote.trade_ts`. Out-of-order `ltt_ms < prev.ltt_ms` reverts `ltp/ltt_ms/vtt` to `prev` (`feed/v3_feed.py:546-547`). Future skew `> 10s` dropped in `MarketDataStore` (`feed/market_data.py:666`); `Quote.is_fresh` allows `[-5s, +max_age]`. Duplicate state frames dropped unless `>= 8.0s` elapsed or snapshot->live (`feed/v3_feed.py:584-585`).
- **`marketInfo` Handling**: **Merge** via `self.segment_status.update(parsed)` (`feed/v3_feed.py:340`), NOT replace; mirrored to `daemon._broker_market_telemetry` via `_on_ws_market_info` (`daemon.py:526-540`).
- **Tick vs Bar Aggregation**: `_BarSeries` (`feed/market_data.py:410-650`) aggregates ticks into 1m/5m/15m/60m bars using `_floor_bar_ts(quote.trade_ts, tf_min)` (`feed/market_data.py:526`) plus wall-clock `flush_completed_bars(now, timeframes=(5, 15))` every 3s in `_clock_watchdog` (`daemon.py:2540-2542`). Seeded on bootstrap via V3 REST historical + intraday candles (`feed/candle_fetcher.py`).
- **Reconnect / Heartbeat / Stale-Tick**: TCP keepalive (`30s/10s/3`, `feed/v3_feed.py:183`), WS `ping_interval=25, ping_timeout=20` (`feed/v3_feed.py:740-741`), `recv()` timeout `WATCHDOG_REST_SILENT_SEC=15.0` triggers manual `ws.ping()` (8s timeout, `feed/v3_feed.py:668`), hard silent disconnect at `max(45s, 3*15s)=45s` (`feed/v3_feed.py:721`), backoff `1s..15s` (±15% jitter, `feed/v3_feed.py:677-693`), HTTP 401/403 -> `TOKEN_EXPIRED` 120s sleep (`feed/v3_feed.py:160,695-712`). Daemon drops ticks older than `MAX_FEED_AGE_SEC=10.0` (`daemon.py:2312`) and arms `feed_paused` after `FEED_PAUSE_SEC=30.0` disconnected or stale (`daemon.py:411-482`).
- **REST Rate Limits & Retries**: `candle_fetcher.py` enforces 15 req/sec & 1500 req/30m + 429 exponential backoff. `upstox_broker_api.py` uses `retry_live_zero_fallback` (3 attempts, 2s sleep) and per-session HTTP 403 circuit-breakers (`daemon.py:558,632`).

## 4. CURRENT_STRATEGY_LOGIC

Single unified engine `StrategyEngine` (`strategy/strategy_engine.py`) running on **completed 5m underlying bars** (`signal_timeframe_min=5`, warmup `WARMUP_5M_BARS=25`, `trading_params.py:52,258,306,354`).

### Indicators & Rolling Windows (`feed/market_data.py:397-650`)
- `EMA(9, 21)` standard exponential (`2/(N+1)`, L482-485).
- `ATR14` Wilder smoothing (SMA of first 14 TR, then `(prev*13 + tr)/14`, L496-498).
- `ADX14` Wilder smoothing (starts averaging once 5 DX values exist, then `(prev*13 + dx)/14`, L510-512).
- `ER_13` Kaufman Efficiency Ratio over 13 closes (`|C_t - C_{t-13}| / sum(|dC|)`, L397-408).
- `VWAP`: prefers Upstox `last_closed_atp` if `> 0`, else cumulative session typical-price `(H+L+C)/3 * V / sum(V)` (L617-621).
- `vol_ratio`: `bar.volume / baseline`, where baseline = median volume of same time-of-day (±15m) from prior sessions if `>= 2` matches, else median of last 6 bars, else mean of last 20 bars (L623-650).
- Microstructure (`_MicroTracker`, L123-374): `ofi_z` (60s Order Flow Imbalance z-score), `tape_delta_60s` (Lee-Ready signed volume), `iv_delta_5m` (300s IV window, ready at `>= 60s` span), `oi_regime` (4-quadrant price/OI delta).

### Step-by-Step Entry Pipeline (`daemon.py:2237-2298` -> `strategy/strategy_engine.py:975-2460`)
```text
1. Closed 5m underlying bar arrives (tick or 3s watchdog flush); drop if close_age > BAR_CLOSE_MAX_LATE_SEC (45s) [daemon.py:2244-2277].
2. G1-G4 Eligibility: timeframe==5, not feed_paused, ws_connected & feed_age<=10s & u_quote fresh & bars>=25, inside effective_entry_window, not EIA/FO_BAN/EARNINGS blackout [strategy_engine.py:206-347].
3. G5 Setup Detection (priority order, filtered by SYMBOL_ALLOWED_SETUPS or profile.allowed_setups) [strategy_engine.py:765-855]:
   - ORB_5M (L518-564): 09:45-11:30 IST, 09:15-09:45 range (n>=4, 0.5*ATR<=w<=4.0*ATR), vol>=1.15, strong close>=0.55, cross above OR_H & VWAP (CE) or below OR_L & VWAP (PE).
   - US_RANGE_BO (L614-664): us_open(17:00 sum/17:30 win)..20:30, Asia+EU range (n>=12, w>=1.0*ATR), vol>=1.15, strong close>=0.55, cross rng_h/l & VWAP.
   - SWEEP_VWAP_TRAP (L666-710): not (er_13<0.22 & adx14<12), 1h swing (12 bars), vol>=1.20, wick>=0.40, strong close>=0.55, sweep & reclaim sw_l/sw_h within 1.5*ATR of VWAP.
   - NR_SQUEEZE_BO (L566-612): 6-bar box_w<=2.4*ATR & 4-bar avg_rng<=0.90*ATR, breakout bar_range>=0.90*ATR, vol>=1.25, strong close>=0.55, close>box_h & VWAP & ema9>=ema21 (CE; mirror PE).
   - PDHL_5M (L348-373): strong close>=0.55, cross above PDH & VWAP (CE) or below PDL & VWAP (PE).
   - DONCHIAN_5M (L375-402): strong close>=0.55, ema9>ema21 & close>VWAP & close>6-bar high (CE; mirror PE).
   - EMA_PULLBACK (L404-433): ema9>ema21, strong close>=0.55, close>ema9 & VWAP & prev.high, prev.low<=max(ema9,VWAP)+0.15*ATR (CE; mirror PE).
   - VWAP_RECLAIM_REV (L435-468): body>=0.40, vol>=1.15, not dead_chop [(er<0.22&prev_er<0.25) or (er<0.25&adx<18)], prev.close<=prev_vwap & close>vwap & close>prev.high (CE; mirror PE).
   - FAILED_BO_REV (L470-516): same rev_body/vol/dead_chop, sweep PDL/6-bar low & reclaim > level & VWAP & prev.high (CE; mirror PE).
   - Trend setups also require ADX >= adx_min (10.0; 12.0 during 11:30-13:30 lunch) [L712-716].
4. G6 Post-Setup: NSE RS vs Nifty 15m (SHADOW), body_ratio>=0.25 (except SWEEP_VWAP_TRAP), vol_ratio>=0.60, LOW_PRE_ENTRY_DRIFT (LIVE: u_drift_5m_atr < 0.35) [L912-973, 1541-1593].
5. Dedup check: sig_id = f"{lane}:{symbol}:{side}:{norm_ts.isoformat()}" in _seen_keys (committed only after paper fill succeeds via defer_commit=True) [L1170, L2442, daemon.py:2290-2298].
6. G7 Option Selection: test (ATM, ITM-1, OTM-1) liquidity/spread/depth/day-vol/delta/EVAPORATING_BID/OPT_BELOW_ATP; pick highest score [L1476-1679].
7. G8 Risk & Stops: u_sl_dist = sl_atr_mult * atr14; opt_risk_pts = clamp(delta*u_sl_dist, max(4*tick, min_opt_risk_pct*ref), max_opt_risk_pct*ref); if floored, widen u_sl_dist = max(u_sl_dist, opt_risk_pts / max(0.25, delta)) [L1857-1880]. Run OI/MCX/EXHAUSTION_EXTENDED/IV_SPIKE_PRE5M filters [L1913-2205].
8. G9 RiskManager + Friction Kill-Switches (spread>20% 1R, fee>15% 1R, spread+fee>30% 1R) [L2270-2390].
9. Immediate Paper Execution: downsize lots if 5-depth ask book cannot fill requested lots (abort on DOWNSIZE_FEE_DRAG > 20% 1R), submit BUY paper order, open position [daemon.py:2126-2235].
```

### State Tracking & Exit Logic (`execution/exits.py`, `execution/position_manager.py`, `daemon.py`)
- **State Tracking**: Edge-triggered on closed 5m bars (`_seen_keys` per `lane:symbol:side:bar_ts`) + `SYMBOL_ALREADY_OPEN` (`execution/risk_manager.py:340`) + `post_loss_cooldown_bars = 2` (10m) & `consec_loss_limit = 3` (30m cooldown).
- **Exits (All lots together — NO partial exits)**:
  - **2-tick confirmed peak**: `confirmed_peak = min(prev_live_bid, cur_bid)` (`execution/exits.py:62-74`).
  - **4-stage monotonic R-ladder** (`execution/exits.py:169-265`, `trading_params.py:280-288,328-336,383-391`):
    - `RUNG_03`: Peak `>= +0.30R` -> floor `entry - 0.30R`.
    - `RUNG_1`: Peak `>= +0.85R` (MCX) / `+0.80R` (NSE) -> floor `max(be_buf, +0.35R MCX / +0.30R NSE)`.
    - `RUNG_2`: Peak `>= +1.50R` -> floor `max(be_buf, +1.00R)` + Gear-1 trail `peak - min(0.35R, Rs 1000 / total_units)`.
    - `RUNG_3`: Live executable bid `>= +3.50R` (MCX) / `+3.00R` (NSE) -> immediate 1-tick `EXIT_RUNG3_TARGET`.
  - **Stop-Loss Bypasses**: Catastrophic option drop `>= 1.35R` (`exits.py:97-115`), Deep SL breach `>= 0.15R` below `current_opt_sl` (`exits.py:118-140`), Catastrophic underlying crash `>= 1.50R` past `underlying_sl` while unlocked (`exits.py:143-166`), Underlying SL 2-tick breach while unlocked (`position_manager.py:390-409`). Normal option SL confirms in `opt_stop_confirm_ticks = 1` (`PROFIT_LOCK_CONFIRM_TICKS = 1`).
  - **Time/Theta/EOD/Kill-Switch**: No live time-stop or theta-stop (`position_manager.py:536-561` only logs MCX IV-crush/OFI-exhaust shadow tags). EOD auto-flatten (`EXIT_EOD`, `force_mark=True` if stale, `daemon.py:2417-2492`), EIA flatten (`EXIT_EIA_FLATTEN` for unlocked MCX positions, `position_manager.py:583-589`), Dashboard manual flatten (`EXIT_MANUAL` / `EXIT_MANUAL_ALL`, `daemon.py:354-389`).
- **Order Type & Price Assumptions**: Paper market-like immediate book walk (`book_price`) against live 5-depth `ask_depth` (entry) / `bid_depth` (exit); no limit/SL resting orders or MPP logic (`NOT_IN_CODE`).

## 5. ALL_FILTERS_AND_GUARDS

| # | file:line | Status | Exact Condition & Literal Threshold | Unit |
| -: | --- | --- | --- | --- |
| 1 | `daemon.py:2312` | ACTIVE | Drop tick if `not quote.is_fresh(now, MAX_FEED_AGE_SEC=10.0)` | sec |
| 2 | `daemon.py:433-444` | ACTIVE | Arm `feed_paused` if WS disconnected `>= 30.0s` or `tick_age > 30.0s` | sec |
| 3 | `daemon.py:2253` | ACTIVE | Reject `BAR_CLOSE_LATE` if `close_age > BAR_CLOSE_MAX_LATE_SEC=45.0` | sec |
| 4 | `strategy_engine.py:218-297` | ACTIVE | G1–G4: `tf==5`, `not feed_paused`, `ws_connected`, `feed_age<=10s`, `u_quote` fresh, `bars>=25`, inside `effective_entry_window` | bool/sec/bars/HHMM |
| 5 | `strategy_engine.py:311-344` | ACTIVE | Blackouts: MCX EIA (19:45–20:15 sum / 20:45–21:15 win), NSE `is_in_fo_ban`, NSE `is_in_earnings_blackout` | HHMM/bool |
| 6 | `strategy_engine.py:712-716` | ACTIVE | Trend setup ADX floor: `adx14 >= 10.0` (`>= 12.0` during 11:30–13:30 IST) | ADX pts |
| 7 | `strategy_engine.py:878-889` | SHADOW | `COUNTER_NIFTY_WEAK_RS`: NSE CE w/ Nifty `ema9<ema21 & rs<0.35%` or PE w/ `ema9>ema21 & rs>-0.35%` (skipped on reversals) | % |
| 8 | `strategy_engine.py:946,957` | ACTIVE | `bar.body_ratio >= 0.25` (except `SWEEP_VWAP_TRAP`); `snap.vol_ratio >= 0.60` | ratio |
| 9 | `strategy_engine.py:1570-1584` | LIVE | `LOW_PRE_ENTRY_DRIFT`: `u_drift_5m_atr < 0.35` | ATR |
| 10 | `strategy_engine.py:1496-1505` | ACTIVE | Option quote age `<= effective_quote_max_age(q)` (30s if 2-way book!); trade age `<= 60.0s` (20.0s if 1-way) | sec |
| 11 | `strategy_engine.py:1506-1512` | ACTIVE | `q.ask >= 5.0` (`LOW_PREM`); `rel_spread <= 0.05` & `abs_spread <= 10.0` (Crude/NSE) or `<= 1.50` (NatGas) | Rs / ratio |
| 12 | `strategy_engine.py:1513-1523` | SHADOW | `SPRD_TIGHT_SHADOW`: `rel_spread > 0.010` (also tags `SPRD_TIGHT_150` if `> 0.015`) | ratio |
| 13 | `strategy_engine.py:1524-1529` | ACTIVE | `top5_ask_qty >= 1*qty_mult` & `top5_bid_qty >= 1*qty_mult`; `vtt >= 10*qty_mult` (`qty_mult=1` MCX, `lot_size` NSE) | lots/qty |
| 14 | `strategy_engine.py:1530-1536` | ACTIVE | Live `delta` available and `0.28 <= delta <= 0.82` | delta |
| 15 | `strategy_engine.py:1604-1608` | LIVE | `EVAPORATING_BID`: `bid_qty / ask_qty < 0.35` (MCX) or `< 0.40` (NSE) | ratio |
| 16 | `strategy_engine.py:1615-1623` | LIVE | `OPT_BELOW_ATP`: `q.ltp < q.atp * 0.98` (bypassed if `ofi_z > 0` & `tape_delta_60s > 0`) | ratio |
| 17 | `strategy_engine.py:1913-1916` | SHADOW | `OI_SHORT_COVERING`: `side == PE and oi_regime == "SHORT_COVERING"` | enum |
| 18 | `strategy_engine.py:1954-1963` | SHADOW (MCX) / OFF (NSE) | `MCX_BOOK_FLOW_DEAD_BAND`: `0.70 <= opt_book_ratio <= 1.30` | ratio |
| 19 | `strategy_engine.py:1999-2012` | SHADOW (MCX) / OFF (NSE) | `MCX_OI_QUADRANT_HOSTILE`: CE w/ `SHORT_BUILDUP`/`LONG_UNWINDING`, or PE w/ `LONG_BUILDUP`/`SHORT_COVERING` | enum |
| 20 | `strategy_engine.py:2056-2099` | LIVE | `EXHAUSTION_EXTENDED`: NSE `u_vwap_dist >= 2.25 ATR` OR `side_range_pos >= 0.85` & (`opt_drift_5m_r >= 0.50R` or fallback `u_drift >= 1.5*sl_atr_mult`) | ATR / ratio / R |
| 21 | `strategy_engine.py:2169-2177` | SHADOW | `IV_SPIKE_PRE5M`: `iv_pre5m_chg_pct >= 3.75%` (`2.5*1.5%`) OR (`>= 1.5%` & skew confirms) | % |
| 22 | `risk_manager.py:298-341` | ACTIVE | `LANE_PAUSED`, `RECOVERY_LANE_PAUSED`, `ACCOUNT_DAILY_LOSS` (`>= Rs 18,000`), `DAILY_LOSS` (lane), `CONSEC_LOSS_PAUSE` (3 losses -> 30m), `COOLDOWN` (2 bars=10m), `MAX_TRADES`, `MAX_OPEN`, `SYMBOL_ALREADY_OPEN` | Rs / count / min |
| 23 | `risk_manager.py:390-475` | ACTIVE | `INSUFFICIENT_CAPITAL` (`worst_ask*units+chg > avail_cap`), `ACCOUNT_OPEN_RISK_ROOM`, `LANE_OPEN_RISK_ROOM` | Rs |
| 24 | `strategy_engine.py:2319-2385` | ACTIVE | Friction kill-switches: `spread/1R > 0.20`, `est_charges/1R > 0.15`, `(spread+fee)/1R > 0.30` | fraction of 1R |
| 25 | `daemon.py:2152-2185` | ACTIVE | `DOWNSIZE_FEE_DRAG`: if 5-depth ask forces downsizing lots, abort if `eff_rt_chg > 0.20 * eff_risk_rs` | fraction of 1R |
| 26 | `core/pricing.py:137-146` | ACTIVE | Entry `MAX_CHASE_TICKS = 10` above `ref_px` (rejects fill if 5-depth book cannot fill within 10 ticks) | ticks |

**Duplicate/Overlapping/Contradictory Filters Flagged**:
- `OI_SHORT_COVERING` (#17) is a strict subset of `MCX_OI_QUADRANT_HOSTILE` (#19) on MCX (`PE + SHORT_COVERING`).
- `EXHAUSTION_EXTENDED` (#20) `slow_grind_extreme` (`u_vwap_dist >= 3.2` / `>= 2.5` for `not is_mcx`) is completely shadowed/dead because `vwap_extended` already triggers at `>= 2.25` for `not is_mcx` (`strategy_engine.py:2056-2086`).
- Quote freshness mismatch: G7 (`strategy_engine.py:1496`) allows 30s old quotes (`is_exit=True` default), while `ExecutionEngine` (`execution_engine.py:100`) enforces 10s (`is_exit=False`).

## 6. PARAMETERS_LOT_RISK_COSTS

- **Lot Sizing (Fixed — NO dynamic risk-based sizing)**: `FIXED_LOTS_BY_SYMBOL` (`trading_params.py:113-124`): `CRUDEOIL: 2`, `NATGASMINI: 3`, `SUNPHARMA: 3`, `LT: 3`, `M&M: 2`, `BHARTIARTL: 2`, `RELIANCE: 2`, `HDFCBANK: 2`, `ICICIBANK: 1`, `INFY: 1`. Capped by `max_lots_cap` (`2` Crude, `3` NatGas/NSE) and contract `freeze_qty` (`risk_manager.py:438-451`). If fixed lots exceed capital or open-risk room, trade is **rejected outright** (only orderbook depth in `daemon.py:2155-2159` downsizes lots).
- **Concurrency, Trade Caps, Cooldowns, Drawdown (`trading_params.py:163-166,289-296,337-344,392-399`)**:
  - Shared capital: `ACCOUNT_CAPITAL_RS = 150,000` (`rolling_capital = 150,000 + min(0, total_day_pnl)`).
  - Account daily loss cap: `12% = Rs 18,000`; Lane caps: `CRUDEOIL Rs 6,000`, `NATGASMINI Rs 4,500`, `NSE_STOCK Rs 10,000`.
  - Max concurrent: `1` Crude, `1` NatGas, `6` NSE (max `1` per symbol via `SYMBOL_ALREADY_OPEN`).
  - Max trades/day: `12` Crude, `12` NatGas, `25` NSE; per symbol/day: `4` across all profiles.
  - Cooldowns: `post_loss_cooldown_bars = 2` (10m per symbol); `consec_loss_limit = 3` -> `30m` lane pause (reset only on win `> Rs 0` and `net_r >= 0.20`, `risk_manager.py:151`).
- **Per-Trade Risk Cap Formula**: Structure-derived, clamped by % of premium (NOT fixed rupee cap): `u_sl_dist = sl_atr_mult * atr14` (`1.40` Crude, `1.60` NatGas, `1.50` NSE) -> `opt_risk_pts = clamp(delta * u_sl_dist, max(4*tick, min_opt_risk_pct*ref), max_opt_risk_pct*ref)` where `(min, max)` = `(3%, 18%)` Crude, `(8%, 22%)` NatGas, `(6%, 22%)` NSE (`core/pricing.py:206-220`, `strategy_engine.py:1857-1880`). `est_total_risk = opt_risk_pts * units + est_rt_charges` (includes statutory fees, excludes spread; `risk_manager.py:470`).
- **Fee/Tax/Brokerage Formula (`trading_params.py:56-70`, `core/pricing.py:33-82`, `daemon.py:602-643`)**:
  - Primary: Live Upstox `/v2/charges/brokerage` (`product="I"`, cached per session, 403 circuit-breaker).
  - Fallback (`compute_order_charges`): Flat `Rs 30/order` brokerage + STT `0.15%` NSE sell / CTT `0.05%` MCX sell + Txn `0.03553%` NSE / `0.0418%` MCX + SEBI `0.0001%` + Stamp `0.003%` buy + GST `18%` on `(brokerage + txn + sebi)`.
- **Paper-Fill Model (`execution/execution_engine.py:82-188`, `core/pricing.py:94-158`)**:
  - Fill price: 5-depth orderbook VWAP (`ask_depth` BUY, `bid_depth` SELL). Zero extra slippage ticks added; zero latency delay modeled.
  - Entries: `MAX_CHASE_TICKS=10`, strict `MAX_FEED_AGE_SEC=10.0s`, no partial fills (all-or-nothing after `daemon.py` depth downsizing).
  - Exits: walks all 5 levels without chase cap, skips micro-stubs (`<= 0.15` or `< 50%` of top bid), fills residual qty at worst valid bid level; `30s` quote age if two-way book; EOD uses `force_mark=True` (last known bid/entry) if stale.
  - Stop-vs-target ordering (`position_manager.py:483-534`): Rung target (`EXIT_RUNG3_TARGET`) checked **before** `_evaluate_tick_stops` on each tick (tick-level, not bar-level).

## 7. TRADE_LOGGING_SCHEMA

- **Primary Closed Trades** (`reports/trades.jsonl`, `execution/position_manager.py:804-838`):
  `trade_id, lane, symbol, contract_key, trading_symbol, side, lot_size, lots, entry_ts, exit_ts, entry_fill, exit_fill, initial_opt_risk_pts, underlying_sl, underlying_entry, tick_size, exit_reason, exit_stage, gross_pnl_inr, charges_inr, net_pnl_inr, net_r, mfe_r, mae_r, bars_held, active_rung_reached, setup_reason, shadow_tags, entry_telemetry, strategy_version, checkpoint`.
- **Signals & Blocked Decisions** (`reports/decisions_YYYY-MM-DD.jsonl`, `strategy/strategy_engine.py:165-185`):
  `ts, lane, symbol, bar_ts, status, reason_code, detail, signal_id, shadow_tags, strategy_version, checkpoint`.
- **Paper Orders** (`reports/orders_YYYY-MM-DD.jsonl`, `execution/execution_engine.py:51-80`):
  `order_id, client_tag, lane, symbol, trading_symbol, side, lots, filled_lots, top_of_book_px, book_vwap_px, avg_fill_price, slippage_pts, slippage_inr, charges_inr, state, ts`.
- **Blocked-Filter Ghosts** (`reports/shadow_ghosts.jsonl`, `shadow/shadow_lab.py:335-365`):
  `shadow_id, category, tag, lane, session_bucket, profile_key, symbol, trading_symbol, side, entry_ts, exit_ts, entry_fill, exit_fill, opt_risk_pts, exit_reason, exit_stage, gross_pnl_inr, charges_inr, net_pnl_inr, net_r, mfe_r, mae_r, bars_held, detail, strategy_version, checkpoint, [exit_mark_source]`.
- **Post-Exit Variants** (`reports/shadow_eval.jsonl`, `shadow/shadow_evaluator.py:353-364,555-575`):
  `trade_id, lane, symbol, contract_key, side, entry_time, exit_time, entry_fill, lot_size, lots, initial_opt_risk_pts, charges_inr, mfe_r, mae_r, bars_held, exit_stage, shadow_tags, variants.{V0..V3}.{exit_time, exit_price, exit_reason, gross_pnl_inr, charges_inr, net_pnl_inr, net_r, [exit_mark_source]}`.
- **Metadata Coverage**: `strategy_version` & `checkpoint` recorded (`trades`, `decisions`, `shadow_ghosts`); `setup_reason` & blocked `reason_code` recorded; **code SHA-256 hash = `NOT_IN_CODE`**; **per-trade param snapshot = `NOT_IN_CODE`** (only separate dashboard config ledger in `dashboard/instrument_lab.py:228-272`).

## 8. OBVIOUS_CODE_RED_FLAGS

1. **Entry Quote Freshness Mismatch (`strategy/strategy_engine.py:1496` vs `core/pricing.py:161-174` & `execution/execution_engine.py:100`)**: `_check_candidate_liquidity` calls `effective_quote_max_age(q)` without `is_exit=False`, defaulting to `is_exit=True` (30s for two-way books). A 15–30s old quote passes G7 and then fails `ExecutionEngine` (`is_exit=False` -> 10s), producing avoidable `REJECTED_EXECUTION`.
2. **Dead `slow_grind_extreme` Branch (`strategy/strategy_engine.py:2056-2086`)**: Both `vwap_extended` and `slow_grind_extreme` gate on `not is_mcx`. Because `vwap_extended` triggers at `u_vwap_dist >= 2.25`, `slow_grind_extreme` (`>= 3.2` or `>= 2.5`) can never independently trigger.
3. **Dead Winter MCX Start-Time Constants (`trading_params.py:76,78` vs `core/clock.py:118-127`)**: `MCX_WINTER_ENTRY_START_CRUDE = 1730` and `MCX_WINTER_ENTRY_START_NATGAS = 1830` are unreachable because both profiles set `entry_start_hhmm = 1330`, failing `if start_hm >= 1700`.
4. **Docstring vs Code Contradiction on Slippage (`execution/execution_engine.py:95-96`)**: Docstring claims `"5-depth paper fill against live Ask/Bid + configured slippage ticks"`, but zero slippage ticks are added beyond `book_price()` VWAP (`slippage_pts` only measures VWAP vs top-of-book).
5. **Comment vs Code Contradiction on Filter Count (`trading_params.py:176` vs `201-214`)**: Section header claims `(2 NON-REDUNDANT FILTERS)`, while `FILTER_ACTION` defines 10 filters (4 `LIVE`, 6 `SHADOW`).
6. **Overlapping OI Filters on MCX (`strategy/strategy_engine.py:1913-1916` vs `1999-2012`)**: `OI_SHORT_COVERING` (`PE + SHORT_COVERING`) is duplicated inside `MCX_OI_QUADRANT_HOSTILE` (`PE + LONG_BUILDUP/SHORT_COVERING`) for MCX lanes.
7. **All-or-Nothing Fixed Lot Rejection (`execution/risk_manager.py:390-399,470-475`)**: If `FIXED_LOTS_BY_SYMBOL` (e.g. 2–3 lots) exceeds remaining capital or open-risk room, `RiskManager` rejects the trade outright (`INSUFFICIENT_CAPITAL` / `*_OPEN_RISK_ROOM`) instead of downsizing to 1 lot (whereas `daemon.py:2155-2159` does downsize for thin orderbook depth).
8. **Symmetric Ask Price Used for Both Legs in Risk Charge Estimate (`execution/risk_manager.py:381-388`)**: `_apply_lot_caps` prices both BUY and SELL statutory charges at `signal_ask`, whereas `_compute_open_risk` uses `stop_px`; small mismatch in pre-trade charge estimation vs actual exit charge.
