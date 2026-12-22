"""
trading_params.py — Single Control Plane for ALL Editable MCX & NSE Stock Options
Parameters.

EDIT THIS FILE whenever you want to tune capital, risk, daily locks, per-lane specs
(CRUDEOIL, NATGASMINI, NSE_STOCK), session timings, DST/EIA windows, entry filters,
exit rules, or Shadow Lab (Blocked Ghosts and Exit Variants).

Do NOT put secrets, API tokens, or machine folder paths here (those stay in the
read-only Core Files/.env). All other Python modules read strictly through
core.config (which dynamically loads and validates this file at startup).
"""
from __future__ import annotations

from typing import Dict, Tuple

# =============================================================================
# 1. DESK RUNTIME, PAPER-ONLY LOCK, AUTO-SCHEDULE & FEED RESILIENCE
# =============================================================================
STRATEGY_VERSION = "v4.4"
STRATEGY_CHECKPOINT = "cp_20261222_v44_retail_rrung"
# Live paper observation window after v4.4 clock bar-flush, intrabar disable & runner unlock
CODE_FREEZE_UNTIL = "2027-01-12"
# Hard-locked PAPER mode for data gathering (blocks LIVE orders)
PAPER_ONLY_LOCK = True
DASHBOARD_HOST = "127.0.0.1"
# Strictly separate from Index Desk (8500)
DASHBOARD_PORT = 8501

# Daily Auto-Start (09:00 IST LaunchAgent) & Nightly EOD Summary / Standby Schedule
AUTO_START_HHMM = 900
# Marks end of active trading session at 23:40/23:58 IST (writes EOD summary)
AUTO_SHUTDOWN_ENABLED = True
# Keeps dashboard + standby daemon online 24/7 (matches LaunchAgent KeepAlive=true)
DAEMON_STANDBY_24X7 = True
# 25m after 23:15 summer EOD flatten & 10m after 23:30 MCX close
AUTO_SHUTDOWN_HHMM_SUMMER = 2340
# 23m after 23:35 winter EOD flatten & 3m after 23:55 MCX close
AUTO_SHUTDOWN_HHMM_WINTER = 2358

# Upstox Feed Resilience & Daily Token Expiry (03:30 AM IST)
MAX_FEED_AGE_SEC = 10.0
# Max allowed delay after a 5m/15m bar boundary before rejecting as BAR_CLOSE_LATE
BAR_CLOSE_MAX_LATE_SEC = 45.0
# Auto-pause new entries if WS down/stale > 30s; auto-resume on recovery
FEED_PAUSE_SEC = 30.0
# Upstox access tokens expire daily at 03:30 IST
FEED_TOKEN_EXPIRY_HOUR_IST = 3
FEED_TOKEN_EXPIRY_MINUTE_IST = 30
# Alert if tick_queue reaches 75% capacity
FEED_QUEUE_WARN_FRAC = 0.75
# Upstox V3 WS per-connection subscription cap
MAX_WS_SUBSCRIPTIONS = 1500
WATCHDOG_REST_SILENT_SEC = 15.0
WATCHDOG_REST_POLL_SEC = 3.0
WARMUP_5M_BARS = 25
WARMUP_15M_BARS = 25
MAX_CHASE_TICKS = 10
# Upstox Plus flat brokerage per executed order
BROKERAGE_PER_ORDER_RS = 30.0

# =============================================================================
# 2. 2026 VERIFIED STATUTORY COST RATES & EXCHANGE CLOCKS (SSOT)
# =============================================================================
# 0.15% on sell premium (eff. Apr 1, 2026)
NSE_OPT_STT_SELL = 0.0015
# 0.03553% NSE exchange txn fee
NSE_OPT_TXN_RATE = 0.0003553
MCX_OPT_CTT_SELL = 0.0005                                  # 0.05% CTT on sell premium
# 0.0418% MCX exchange txn fee
MCX_OPT_TXN_RATE = 0.000418
OPT_STAMP_BUY = 0.00003                                    # 0.003% buy-side stamp duty
SEBI_TURNOVER_RATE = 0.000001                              # Rs 10 / crore
GST_RATE = 0.18

# SEBI CAS 2.0 (eff. Dec 7, 2026): Cash 09:15-15:30, CAS 15:30-15:40, Non-expiry F&O
# 15:45

# MCX Winter (US EST) Session Shifts & Weekly EIA Inventory Windows (IST)
MCX_WINTER_ENTRY_START_CRUDE = 1730
MCX_WINTER_ENTRY_END_CRUDE = 2230
MCX_WINTER_ENTRY_START_NATGAS = 1830
MCX_WINTER_ENTRY_END_NATGAS = 2300

# Wednesday US EDT (20:00 IST release)
EIA_CRUDE_BLACKOUT_SUMMER: Tuple[int, int] = (1945, 2015)
# Wednesday US EST (21:00 IST release)
EIA_CRUDE_BLACKOUT_WINTER: Tuple[int, int] = (2045, 2115)
# Flatten unlocked Crude T-5m before EIA
EIA_CRUDE_FLATTEN_SUMMER: Tuple[int, int] = (1955, 2010)
EIA_CRUDE_FLATTEN_WINTER: Tuple[int, int] = (2055, 2110)
# Thursday US EDT (20:00 IST release)
EIA_NATGAS_BLACKOUT_SUMMER: Tuple[int, int] = (1945, 2015)
# Thursday US EST (21:00 IST release)
EIA_NATGAS_BLACKOUT_WINTER: Tuple[int, int] = (2045, 2115)
# Flatten unlocked NatGas T-5m before Thursday EIA
EIA_NATGAS_FLATTEN_SUMMER: Tuple[int, int] = (1955, 2010)
EIA_NATGAS_FLATTEN_WINTER: Tuple[int, int] = (2055, 2110)

NIFTY_SPOT_KEY = "NSE_INDEX|Nifty 50"

# =============================================================================
# 3. UNIVERSE (11 INSTRUMENTS: 2 MCX + 9 NSE) & PER-STOCK HARD PROFIT TARGETS
# =============================================================================
# Tier-3 stocks purged (0/16 wins, -Rs 27,078): SBIN, HAL, HINDALCO, TCS
STOCK_UNIVERSE: Tuple[str, ...] = (
    "RELIANCE",
    "HDFCBANK",
    "ICICIBANK",
    "INFY",
    "BHARTIARTL",
    "LT",
    "BAJFINANCE",
    "M&M",
    "SUNPHARMA",
)

# Per-symbol blocked setup overrides (empirical bleed guards)
SYMBOL_BLOCKED_SETUPS: Dict[str, Tuple[str, ...]] = {
    "BHARTIARTL": ("VWAP_RECLAIM_REV",),
}

# =============================================================================
# 4. CATASTROPHIC STOP & DEAD-TRADE DEFAULTS
# =============================================================================

DEAD_TRADE_MAX_PEAK_R = 0.50
DEAD_TRADE_LOSS_R = 0.35
# Instant exit on >=1.35R option drop (guarded against micro-stubs)
OPT_STOP_CATASTROPHIC_R = 1.35
# Instant 1-tick exit if bid drops >=0.15R below current_opt_sl
OPT_STOP_DEEP_BREACH_R = 0.15
# Instant 1-tick exit once profit-locked (active_rung >= 1)
PROFIT_LOCK_CONFIRM_TICKS = 1
# Instant exit on >=1.50R underlying crash
UNDERLYING_STOP_CATASTROPHIC_R = 1.50
# Ignore 1-tick stub bid <= 0.15 when underlying is healthy
MICRO_STUB_ABS_PX = 0.15
# Ignore 1-tick stub bid < 5% of entry when entry > 15 & underlying healthy
MICRO_STUB_ENTRY_FRAC = 0.05

# =============================================================================
# 5. ACCOUNT-LEVEL RISK, CAPITAL POOL & STEPDOWN SAFEGUARDS
# =============================================================================
# Total shared capital pool (Rs 1.5 Lakh across NSE morning + MCX evening)
ACCOUNT_CAPITAL_RS = 150_000.0
# Optional ISO date ("YYYY-MM-DD") from which prior trades compound into rolling capital; "" = all history
ACCOUNT_CAPITAL_EPOCH_DATE = ""
# 30% of start-of-day rolling capital in paper data-collection mode (unlocks 6 concurrent NSE slots + full evening MCX)
ACCOUNT_MAX_DAILY_LOSS_PCT = 0.30
ACCOUNT_MAX_DAILY_LOSS_RS = round(ACCOUNT_CAPITAL_RS * ACCOUNT_MAX_DAILY_LOSS_PCT, 2)
# 5m buffer before Upstox 15:20 intraday auto square-off; after 15:15 MCX unlocks full pool
NSE_SESSION_END_HHMM = 1515
# Soft cap for MCX Crude before NSE_SESSION_END_HHMM (allows 1-lot morning Crude)
MCX_CRUDE_MORNING_CAP_RS = 60_000.0
# Soft cap for MCX NatGas before NSE_SESSION_END_HHMM
MCX_NATGAS_MORNING_CAP_RS = 20_000.0
# Global fallback floor (per-lane min_opt_risk_pct takes precedence)
MIN_OPT_RISK_PCT = 0.08
# Intraday R drawdown telemetry threshold
INTRADAY_R_STEPDOWN_THRESH = -1.5
# Consecutive-loss telemetry threshold
INTRADAY_CONSEC_LOSS_STEPDOWN = 2

ROLLING_LOSS_WINDOW = 4
ROLLING_LOSS_MAX_R = 2.5
ROLLING_LOSS_MIN_TRADES = 2
# Win-streak reset requires net_pnl_inr > MIN_WIN_RESET_INR AND net_r >= 0.20 (see risk_manager.py)
MIN_WIN_RESET_INR = 0.0

# =============================================================================
# 6. MICROSTRUCTURE & CLEAN FILTER GOVERNANCE (2 NON-REDUNDANT FILTERS)
# =============================================================================
# Rolling 13-bar Kaufman ER (telemetry only)
IGNITION_ER_WINDOW = 13

# Orderbook Flow Guard (per-profile EVAPORATING_BID threshold)
BOOK_EVAPORATING_BID_RATIO = 0.40

# Filter Governance: LIVE = enforce & log ghost; SHADOW = log tag without blocking; OFF = skip
MIN_PRE_ENTRY_DRIFT_5M_ATR = 0.35
MAX_PRE_ENTRY_IV_SPIKE_5M_PCT = 1.5
# v4.4 Live Paper Upgrades: Exhaustion Cap (LIVE across NSE & MCX @ 3.5 ATR); Two-Stage Intrabar disabled after -Rs 23,391 bleed (7W/20L)
MAX_ENTRY_VWAP_DIST_ATR = 3.50
MAX_ENTRY_DAY_RANGE_POS = 0.85
MAX_ENTRY_OPT_DRIFT_5M_R = 0.50
SPRD_TIGHT_SHADOW_100_PCT = 0.010
SPRD_TIGHT_SHADOW_150_PCT = 0.015
ARMED_INTRABAR_ENABLED = False
ARMED_INTRABAR_MAX_VWAP_ATR = 3.50
ARMED_INTRABAR_MIN_BREAK_ATR = 0.08

FILTER_ACTION: Dict[str, str] = {
    # Blocks entries with collapsing top-3 bid/ask ratio (per-profile threshold)
    "EVAPORATING_BID":     "LIVE",
    # Blocks option entries with LTP < 98% of live exchange ATP
    "OPT_BELOW_ATP":       "LIVE",
    # Blocks dead/choppy closed-bar entries with signed 5m underlying drift
    # < MIN_PRE_ENTRY_DRIFT_5M_ATR (demoted to SHADOW for data gathering)
    "LOW_PRE_ENTRY_DRIFT": "SHADOW",
    # Blocks extreme late-move blow-off chases (VWAP extension or day-range extreme + active 5m opt spike;
    # zero-chase trend-day continuations pass after Phase 2 chase-gated fix)
    "EXHAUSTION_EXTENDED": "LIVE",
    # Tags entries where pre-entry 5m option IV surged >=
    # MAX_PRE_ENTRY_IV_SPIKE_5M_PCT (non-blocking SHADOW)
    "IV_SPIKE_PRE5M":        "SHADOW",
    # Tags NSE counter-NIFTY weak-RS entries without blocking (3/3 ghosts won +Rs 3,780)
    "COUNTER_NIFTY_WEAK_RS": "SHADOW",
    # Shadow-only tight relative-spread calibration (>1.0% / >1.5%) while live max_rel_spread stays 5%
    "SPRD_TIGHT_SHADOW":     "SHADOW",
}

FILTER_ACTION_BY_PROFILE: Dict[str, Dict[str, str]] = {
    "CRUDEOIL":   {
        "EVAPORATING_BID": "LIVE",
        "OPT_BELOW_ATP": "OFF",
        "EXHAUSTION_EXTENDED": "LIVE",
        "IV_SPIKE_PRE5M": "SHADOW",
    },
    "NATGASMINI": {
        "EVAPORATING_BID": "OFF",
        "OPT_BELOW_ATP": "OFF",
        "EXHAUSTION_EXTENDED": "LIVE",
        "IV_SPIKE_PRE5M": "SHADOW",
    },
    "NSE_STOCK":  {
        "EVAPORATING_BID": "LIVE",
        "OPT_BELOW_ATP": "SHADOW",
        "EXHAUSTION_EXTENDED": "LIVE",
        "IV_SPIKE_PRE5M": "SHADOW",
    },
}

# =============================================================================
# 7. PER-LANE ASSET PROFILES (SINGLE SOURCE OF TRUTH)
# =============================================================================
PROFILE_CONFIGS: Dict[str, dict] = {
    "CRUDEOIL": {
        "lane": "MCX_CRUDE",
        "exchange": "MCX_FO",
        # Europe/US session only (skips -Rs 1,525 Asian chop & NSE morning capital contention)
        "entry_start_hhmm": 1330,
        "entry_end_hhmm": 2200,
        "eod_flatten_hhmm_summer": 2315,
        "eod_flatten_hhmm_winter": 2335,
        "min_dte_trading_days": 2,
        "signal_timeframe_min": 5,
        "allowed_setups": ("DONCHIAN_5M", "PDHL_5M"),
        # Captures exact SPOOFED_BOOK sharp cutoff without cutting winners
        "evaporating_bid_ratio": 0.35,
        "ema_fast": 9,
        "ema_slow": 21,
        "adx_min": 12.0,
        "adx_lunch_min": 12.0,
        "breakout_lookback": 6,
        "max_trades_per_symbol_day": 12,
        "min_body_ratio": 0.30,
        "min_vol_ratio": 0.70,
        "min_premium": 40.0,
        "max_rel_spread": 0.05,
        "max_abs_spread": 10.00,
        "max_opt_ltt_age_sec": 20.0,
        "min_depth_lots_mult": 1,
        "min_day_vol_lots": 10,
        "delta_bounds": (0.28, 0.82),
        "sl_atr_mult": 1.40,
        "min_opt_risk_pct": 0.07,
        "max_opt_risk_pct": 0.18,
        # Instant 1-tick SL cuts 48% Crude SL overshoot worse than -1.05R
        "opt_stop_confirm_ticks": 1,
        "entry_slip_ticks": 1,
        "exit_slip_ticks": 1,
        "rung05_arm_r": 0.50,
        "rung1_arm_r": 0.80,
        "rung1_floor_r": 0.35,
        "rung15_arm_r": 1.15,
        "rung15_floor_r": 0.70,
        "rung2_arm_r": 1.50,
        "rung2_floor_r": 1.05,
        "post_rung2_trail_r": 0.45,
        "rung3_target_r": 2.25,
        "stagnation_tighten_bars": 5,
        "paper_only": True,
        "capital_rs": 110_000.0,
        "min_trade_risk_rs": 100.0,
        "max_trade_risk_rs": 5_000.0,
        # Paper data-collection caps (let setups trade freely without mid-session halts)
        "max_daily_loss_rs": 20_000.0,
        "day_lock_start_rs": 50_000.0,
        "day_lock_keep_pct": 0.65,
        "daily_profit_halt_rs": 100_000.0,
        "max_lots_cap": 2,
        "max_concurrent": 1,
        "max_daily_trades": 50,
        "consec_loss_limit": 5,
        "consec_loss_cooldown_min": 5,
        "post_loss_cooldown_bars": 1,
        "post_win_cooldown_bars": 0,
        "dead_trade_max_bars": 8,
    },
    "NATGASMINI": {
        "lane": "MCX_NATGAS",
        "exchange": "MCX_FO",
        "entry_start_hhmm": 1330,                          # Europe/US session only
        "entry_end_hhmm": 2230,
        "eod_flatten_hhmm_summer": 2315,
        "eod_flatten_hhmm_winter": 2335,
        "min_dte_trading_days": 2,
        "signal_timeframe_min": 5,
        "allowed_setups": ("DONCHIAN_5M", "VWAP_RECLAIM_REV"),
        # OFF on NatGas (all filters hurt clean NatGas)
        "evaporating_bid_ratio": 0.0,
        "ema_fast": 9,
        "ema_slow": 21,
        "adx_min": 12.0,
        "adx_lunch_min": 12.0,
        "breakout_lookback": 6,
        "max_trades_per_symbol_day": 12,
        "min_body_ratio": 0.30,
        "min_vol_ratio": 0.70,
        "min_premium": 8.5,
        "max_rel_spread": 0.05,
        "max_abs_spread": 1.50,
        "max_opt_ltt_age_sec": 20.0,
        "min_depth_lots_mult": 1,
        "min_day_vol_lots": 10,
        "delta_bounds": (0.28, 0.82),
        "sl_atr_mult": 1.60,
        "min_opt_risk_pct": 0.08,
        "max_opt_risk_pct": 0.22,
        "opt_stop_confirm_ticks": 2,
        "entry_slip_ticks": 1,
        "exit_slip_ticks": 1,
        "rung05_arm_r": 0.50,
        "rung1_arm_r": 0.80,
        "rung1_floor_r": 0.35,
        "rung15_arm_r": 1.15,
        "rung15_floor_r": 0.70,
        "rung2_arm_r": 1.50,
        "rung2_floor_r": 1.05,
        "post_rung2_trail_r": 0.45,
        "rung3_target_r": 2.25,
        "stagnation_tighten_bars": 5,
        "paper_only": True,
        "capital_rs": 50_000.0,
        # Unlocks Rs 450-640 1-lot setups to scale up to 2 lots while FRICTION_FEE_HIGH blocks fee traps
        "min_trade_risk_rs": 450.0,
        "max_trade_risk_rs": 3_200.0,
        "max_daily_loss_rs": 15_000.0,                     # Paper data-collection cap
        "day_lock_start_rs": 50_000.0,
        "day_lock_keep_pct": 0.65,
        "daily_profit_halt_rs": 100_000.0,
        "max_lots_cap": 2,
        "max_concurrent": 1,
        "max_daily_trades": 50,
        "consec_loss_limit": 5,
        "consec_loss_cooldown_min": 5,
        "post_loss_cooldown_bars": 1,
        "post_win_cooldown_bars": 0,
        "dead_trade_max_bars": 4,
    },
    "NSE_STOCK": {
        "lane": "NSE_STOCKS",
        "exchange": "NSE_FO",
        # Skip 09:15-09:30 opening chop
        "entry_start_hhmm": 930,
        "entry_end_hhmm": 1445,
        # 5m buffer before Upstox 15:20 intraday auto square-off
        "eod_flatten_hhmm_summer": 1515,
        "eod_flatten_hhmm_winter": 1515,
        "min_dte_trading_days": 3,  # intraday 15:15 flatten stays clear of E-2..E-0 expiry week without rolling a full week early
        "signal_timeframe_min": 5,
        "allowed_setups": (
            "PDHL_5M",
            "DONCHIAN_5M",
            "FAILED_BO_REV",
            "EMA_PULLBACK",
            "VWAP_RECLAIM_REV",
        ),
        "evaporating_bid_ratio": 0.40,
        "ema_fast": 9,
        "ema_slow": 21,
        "adx_min": 12.0,
        "adx_lunch_min": 14.0,
        "breakout_lookback": 6,
        # Paper data-collection mode: allow up to 10 trades/symbol/day
        "max_trades_per_symbol_day": 10,
        "min_body_ratio": 0.30,
        "min_vol_ratio": 0.70,
        "min_premium": 10.0,
        "max_rel_spread": 0.05,
        "max_abs_spread": 10.00,
        "max_opt_ltt_age_sec": 20.0,
        "min_depth_lots_mult": 1,
        "min_day_vol_lots": 10,
        "delta_bounds": (0.28, 0.82),
        "sl_atr_mult": 1.50,
        "min_opt_risk_pct": 0.06,
        "max_opt_risk_pct": 0.18,
        # Eliminates -Rs 3,299 NSE SL overshoot (0/48 winners hit -1R MAE)
        "opt_stop_confirm_ticks": 1,
        "entry_slip_ticks": 1,
        "exit_slip_ticks": 1,
        "rung05_arm_r": 0.50,
        "rung1_arm_r": 0.75,
        "rung1_floor_r": 0.35,
        "rung15_arm_r": 1.10,
        "rung15_floor_r": 0.65,
        "rung2_arm_r": 1.40,
        "rung2_floor_r": 1.00,
        "post_rung2_trail_r": 0.45,
        "rung3_target_r": 2.00,
        "stagnation_tighten_bars": 5,
        "paper_only": True,
        "capital_rs": 120_000.0,
        "min_trade_risk_rs": 100.0,
        "max_trade_risk_rs": 4_500.0,
        # Paper data-collection caps (supports all 6 concurrent slots freely)
        "max_daily_loss_rs": 30_000.0,
        "day_lock_start_rs": 50_000.0,
        "day_lock_keep_pct": 0.65,
        "daily_profit_halt_rs": 100_000.0,
        "max_lots_cap": 2,
        "max_concurrent": 6,
        "max_daily_trades": 60,
        "consec_loss_limit": 5,
        "consec_loss_cooldown_min": 5,
        "post_loss_cooldown_bars": 1,
        "post_win_cooldown_bars": 0,
        "dead_trade_max_bars": 6,
    },
}

# =============================================================================
# 8. SHADOW LAB (PILLAR B BLOCKED GHOSTS + PILLAR C EXIT VARIANTS)
# =============================================================================
# Keep Pillar B ghost tracking for LIVE filters + risk gates
SHADOW_GHOST_LAB_ENABLED = True

# Microstructure Exit Thresholds
# Negative option OFI Z-score -> tighten profit lock immediately
OFI_EXIT_EXHAUST_Z = -1.80
# Lock 85% of peak gain when option order-flow flips bearish
OFI_EXIT_TIGHT_KEEP = 0.85
# Tighten exit if option IV drops >= 8% while trade stalls
IV_CRUSH_EXIT_DROP_PCT = 8.0

# Market-Native Reference Thresholds
NSE_RS_MIN_DIFF_PCT = 0.35
MCX_ASIA_RANGE_END_HHMM_SUMMER = 1700
MCX_ASIA_RANGE_END_HHMM_WINTER = 1730

# Pillar C: Active Baseline vs Classic 3-Rung, Crude compressed 3-rung, and Rung 1.5
# intermediate lock shadow replay (read-only)
SHADOW_VARIANTS: Dict[str, Dict[str, object]] = {
    "V0_BASELINE": {"mode": "BASELINE"},
    "V1_CLASSIC_3RUNG": {"mode": "CLASSIC_3RUNG"},
    "V2_CRUDE_TIGHT_3RUNG": {
        "mode": "CLASSIC_3RUNG",
        "profile_overrides": {
            "CRUDEOIL": {
                "rung05_arm_r": 0.45,
                "rung1_arm_r": 0.70,
                "rung1_floor_r": 0.25,
                "rung15_arm_r": 0.95,
                "rung15_floor_r": 0.50,
                "rung2_arm_r": 1.20,
                "rung2_floor_r": 0.75,
                "post_rung2_trail_r": 0.35,
                "rung3_target_r": 1.75,
            },
        },
    },
    "V3_RUNG15_LOCK": {
        "mode": "CLASSIC_3RUNG",
        "rung15_arm_r": 1.00,
        "rung15_floor_r": 0.55,
    },
}
