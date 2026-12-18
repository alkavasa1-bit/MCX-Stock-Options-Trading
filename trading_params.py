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
STRATEGY_VERSION = "v4.3"
STRATEGY_CHECKPOINT = "cp_20261217_v43_intrabar_exhaustion_live"
# Live paper observation window after v4.3 exhaustion cap + 2-stage intrabar + reversal guard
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
# Auto-pause new entries if WS down/stale > 30s; auto-resume on recovery
FEED_PAUSE_SEC = 30.0
# Upstox access tokens expire daily at 03:30 IST
FEED_TOKEN_EXPIRY_HOUR_IST = 3
FEED_TOKEN_EXPIRY_MINUTE_IST = 30
# Alert if tick_queue reaches 75% capacity
FEED_QUEUE_WARN_FRAC = 0.75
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

# Per-stock precise hard profit-booking targets (option premium points above entry).
SYMBOL_HARD_TARGET_PTS: Dict[str, float] = {
    # Lot 500 -> Rs 1,750/lot (Rs 3,500 on 2L)
    "RELIANCE":    3.50,
    # Lot 650 -> Rs 1,463/lot (Rs 2,925 on 2L)
    "HDFCBANK":    2.25,
    # Lot 700 -> Rs 2,240/lot (Rs 4,480 on 2L)
    "ICICIBANK":   3.20,
    # Lot 400 -> Rs 1,900/lot (Rs 3,800 on 2L)
    "INFY":        4.75,
    # Lot 475 -> Rs 2,256/lot (Rs 4,513 on 2L)
    "BHARTIARTL":  4.75,
    # Lot 175 -> Rs 2,013/lot (Rs 4,025 on 2L)
    "LT":         11.50,
    # Lot 750 -> Rs 2,250/lot (Rs 4,500 on 2L)
    "BAJFINANCE":  3.00,
    # Lot 200 -> Rs 2,200/lot (Rs 4,400 on 2L)
    "M&M":        11.00,
    # Lot 350 -> Rs 2,240/lot (Rs 4,480 on 2L)
    "SUNPHARMA":   6.40,
}

# =============================================================================
# 4. UNIFIED 2-STAGE CONVEXITY EXIT & CATASTROPHIC STOP DEFAULTS
# =============================================================================
UNIFIED_EXIT_ENABLED_BY_PROFILE: Dict[str, bool] = {
    # Classic 3-Rung R-lock (0.70R->0.25R, 1.25R->0.85R, 1.85R target)
    "CRUDEOIL": False,
    # Classic 3-Rung R-lock (0.70R->0.25R, 1.25R->0.85R, 1.85R target)
    "NATGASMINI": False,
    # Classic 3-Rung R-lock (0.60R->0.25R, 1.10R->0.75R, 1.65R target)
    "NSE_STOCK": False,
}

WIDE_RUNNER_BE_R = 1.00
WIDE_RUNNER_BE_LOCK_R = 0.15
WIDE_RUNNER_TRAIL_ARM_R = 1.40
WIDE_RUNNER_TRAIL_DIST_R = 0.75
WIDE_RUNNER_TRAIL_TIGHT_AT_R = 2.50
WIDE_RUNNER_TRAIL_TIGHT_DIST_R = 0.50

DEAD_TRADE_MAX_PEAK_R = 0.30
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
# 8% of start-of-day rolling capital (auto-scales daily)
ACCOUNT_MAX_DAILY_LOSS_PCT = 0.08
ACCOUNT_MAX_DAILY_LOSS_RS = round(ACCOUNT_CAPITAL_RS * ACCOUNT_MAX_DAILY_LOSS_PCT, 2)
# Before 15:25 NSE gets priority; after 15:25 MCX unlocks full pool
NSE_SESSION_END_HHMM = 1525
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
# Keep fixed 2-lot sizing (no 2L -> 1L stepdown cut)
INTRADAY_STEPDOWN_LOT_MULT = 1.00
ROLLING_LOSS_WINDOW = 4
ROLLING_LOSS_MAX_R = 2.5
ROLLING_LOSS_MIN_TRADES = 2
# Any net-profitable trade (> Rs 0) resets consecutive loss streak
MIN_WIN_RESET_INR = 0.0

# =============================================================================
# 6. MICROSTRUCTURE & CLEAN FILTER GOVERNANCE (2 NON-REDUNDANT FILTERS)
# =============================================================================
# Rolling 13-bar Kaufman ER (telemetry only)
IGNITION_ER_WINDOW = 13

# Orderbook Flow Guard (SPOOFED_BOOK merged into per-profile EVAPORATING_BID threshold)
# Default top-3 bid/ask ratio floor
BOOK_EVAPORATING_BID_RATIO = 0.40
SPOOF_TBQ_TSQ_MIN = 1.25
SPOOF_TOP3_FLOW_MAX = 0.35
BLOCK_WALL_CONCENTRATION_PCT = 0.65
BLOCK_WALL_VS_TOP3_BID_MULT = 3.5

# Filter Governance: LIVE = enforce & log ghost; SHADOW = log tag without blocking; OFF
# = skip
# Purged after 0->100 & 100->0 ablation: VWAP_EXTENDED, LUNCH_CHOP, LOW_EFFICIENCY,
# ADX_EXHAUSTION, OVEREXTENDED, SPOOFED_BOOK
# v4.2 OOS-Validated Entry Upgrades (Momentum Floor + IV Spike Shadow + Pullback Limit)
# Minimum signed 5m underlying drift (in ATR14 multiples) required in trade direction
MIN_PRE_ENTRY_DRIFT_5M_ATR = 0.35
# Pre-entry 5m option IV spike threshold (%) for IV_SPIKE_PRE5M filter
# (SHADOW -> promote if confirmed)
MAX_PRE_ENTRY_IV_SPIKE_5M_PCT = 1.5
# Paper Pullback Limit Entry: wait for -0.25R option pullback with
# strict-through fill & 3m timeout
# Disabled after ON/OFF audit: -0.25R pullback missed 41.2% of winners vs 9.5% of losers
PULLBACK_LIMIT_ENABLED = False
PULLBACK_LIMIT_DEPTH_R = 0.25
PULLBACK_LIMIT_TIMEOUT_SEC = 180
PULLBACK_LIMIT_STRICT_THROUGH = True
# v4.3 Live Paper Upgrades: Exhaustion Cap (LIVE on NSE @ 3.5 ATR, SHADOW on MCX) & Two-Stage Intrabar (<= 3.5 ATR)
MAX_ENTRY_VWAP_DIST_ATR = 3.50
MAX_ENTRY_DAY_RANGE_POS = 0.85
MAX_ENTRY_OPT_DRIFT_5M_R = 0.50
PULLBACK_LIMIT_MIN_U_DRIFT_1M_ATR = -0.15
ARMED_INTRABAR_ENABLED = True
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
    # Blocks extreme late-move chases (VWAP extension or day-range extreme + 5m opt spike)
    # (demoted to SHADOW after choking 8/8 trending MCX signals on Dec 17)
    "EXHAUSTION_EXTENDED": "SHADOW",
    # Tags entries where pre-entry 5m option IV surged >=
    # MAX_PRE_ENTRY_IV_SPIKE_5M_PCT (non-blocking SHADOW)
    "IV_SPIKE_PRE5M":        "SHADOW",
    # Tags NSE counter-NIFTY weak-RS entries without blocking (3/3 ghosts won +Rs 3,780)
    "COUNTER_NIFTY_WEAK_RS": "SHADOW",
}

FILTER_ACTION_BY_PROFILE: Dict[str, Dict[str, str]] = {
    "CRUDEOIL":   {
        "EVAPORATING_BID": "LIVE",
        "OPT_BELOW_ATP": "OFF",
        "EXHAUSTION_EXTENDED": "SHADOW",
        "IV_SPIKE_PRE5M": "SHADOW",
    },
    "NATGASMINI": {
        "EVAPORATING_BID": "OFF",
        "OPT_BELOW_ATP": "OFF",
        "EXHAUSTION_EXTENDED": "SHADOW",
        "IV_SPIKE_PRE5M": "SHADOW",
    },
    "NSE_STOCK":  {
        "EVAPORATING_BID": "LIVE",
        "OPT_BELOW_ATP": "LIVE",
        "EXHAUSTION_EXTENDED": "LIVE",
        "IV_SPIKE_PRE5M": "LIVE",
    },
}

# =============================================================================
# 7. PER-LANE ASSET PROFILES (SINGLE SOURCE OF TRUTH)
# =============================================================================
PROFILE_CONFIGS: Dict[str, dict] = {
    "CRUDEOIL": {
        "lane": "MCX_CRUDE",
        "exchange": "MCX_FO",
        # Full morning + evening Crude session from 09:30 IST
        "entry_start_hhmm": 930,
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
        "require_daily_trend": False,
        "require_nifty_15m_ema": False,
        "require_opt_vwap_confirm": False,
        "min_opt_vol_ratio": 0.0,
        "max_trades_per_symbol_day": 12,
        "min_body_ratio": 0.30,
        "min_vol_ratio": 0.70,
        "min_premium": 40.0,
        "max_rel_spread": 0.05,
        "max_abs_spread": 10.00,
        "min_depth_lots_mult": 1,
        "min_day_vol_lots": 10,
        "delta_bounds": (0.28, 0.82),
        "sl_atr_mult": 1.40,
        "min_opt_risk_pct": 0.07,
        "max_opt_risk_pct": 0.28,
        "opt_stop_confirm_ticks": 2,
        "entry_slip_ticks": 1,
        "exit_slip_ticks": 1,
        "rung1_arm_r": 0.70,
        "rung1_floor_r": 0.25,
        "rung2_arm_r": 1.25,
        "rung2_floor_r": 0.85,
        "rung3_target_r": 1.85,
        "stagnation_tighten_bars": 3,
        "paper_only": True,
        # Disabled (0): Pillar C proved EXIT_STALL_TIME destroyed -Rs 10,995
        "stall_max_bars": 0,
        "stall_min_mfe_r": 0.35,
        "capital_rs": 110_000.0,
        "min_trade_risk_rs": 100.0,
        "max_trade_risk_rs": 4_000.0,
        # Real per-lane cap (prevents cross-lane bleed)
        "max_daily_loss_rs": 6_000.0,
        # Disabled for paper data collection (was 4_500.0 / 0.65)
        "day_lock_start_rs": 0.0,
        "day_lock_keep_pct": 0.0,
        "daily_profit_halt_rs": 0.0,
        "max_lots_cap": 2,
        "max_concurrent": 1,
        "max_daily_trades": 20,
        "consec_loss_limit": 3,
        "consec_loss_cooldown_min": 15,
        "post_loss_cooldown_bars": 2,
        "post_win_cooldown_bars": 1,
        "use_unified_exit": UNIFIED_EXIT_ENABLED_BY_PROFILE["CRUDEOIL"],
        "unified_stage1_trigger_r": 0.75,
        "unified_stage1_cap_inr_per_lot": 1_200.0,
        "unified_stage2_start_r": 1.15,
        "unified_stage2_cap_inr_per_lot": 2_000.0,
        "unified_trail_base_keep": 0.60,
        "unified_trail_slope": 0.22,
        "unified_trail_max_keep": 0.85,
        "unified_hard_target_r": 2.25,
        "unified_hard_target_cap_inr_per_lot": 3_500.0,
        "unified_hard_target_min_r": 1.75,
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
        "require_daily_trend": False,
        "require_nifty_15m_ema": False,
        "require_opt_vwap_confirm": False,
        "min_opt_vol_ratio": 0.0,
        "max_trades_per_symbol_day": 12,
        "min_body_ratio": 0.30,
        "min_vol_ratio": 0.70,
        "min_premium": 5.0,
        "max_rel_spread": 0.05,
        "max_abs_spread": 1.50,
        "min_depth_lots_mult": 1,
        "min_day_vol_lots": 10,
        "delta_bounds": (0.28, 0.82),
        "sl_atr_mult": 1.60,
        "min_opt_risk_pct": 0.08,
        "max_opt_risk_pct": 0.32,
        "opt_stop_confirm_ticks": 2,
        "entry_slip_ticks": 1,
        "exit_slip_ticks": 1,
        "rung1_arm_r": 0.70,
        "rung1_floor_r": 0.25,
        "rung2_arm_r": 1.25,
        "rung2_floor_r": 0.85,
        "rung3_target_r": 1.85,
        "stagnation_tighten_bars": 3,
        "paper_only": True,
        # Disabled (0): Pillar C proved EXIT_STALL_TIME destroyed -Rs 10,995
        "stall_max_bars": 0,
        "stall_min_mfe_r": 0.35,
        "capital_rs": 50_000.0,
        # Kills 20% brokerage fee drag on tiny-premium strikes
        "min_trade_risk_rs": 650.0,
        "max_trade_risk_rs": 2_500.0,
        "max_daily_loss_rs": 4_000.0,                      # Real per-lane cap
        # Disabled for paper data collection (was 3_000.0 / 0.65)
        "day_lock_start_rs": 0.0,
        "day_lock_keep_pct": 0.0,
        "daily_profit_halt_rs": 0.0,
        "max_lots_cap": 2,
        "max_concurrent": 1,
        "max_daily_trades": 20,
        "consec_loss_limit": 2,
        "consec_loss_cooldown_min": 15,
        "post_loss_cooldown_bars": 2,
        "post_win_cooldown_bars": 1,
        "use_unified_exit": UNIFIED_EXIT_ENABLED_BY_PROFILE["NATGASMINI"],
        "unified_stage1_trigger_r": 0.75,
        "unified_stage1_cap_inr_per_lot": 800.0,
        "unified_stage2_start_r": 1.15,
        "unified_stage2_cap_inr_per_lot": 1_400.0,
        "unified_trail_base_keep": 0.60,
        "unified_trail_slope": 0.22,
        "unified_trail_max_keep": 0.85,
        "unified_hard_target_r": 2.00,
        "unified_hard_target_cap_inr_per_lot": 2_000.0,
        "unified_hard_target_min_r": 1.65,
        "dead_trade_max_bars": 4,
    },
    "NSE_STOCK": {
        "lane": "NSE_STOCKS",
        "exchange": "NSE_FO",
        # Skip 09:30-09:45 opening chop
        "entry_start_hhmm": 945,
        "entry_end_hhmm": 1445,
        # SEBI CAS 2.0: 5m before 15:30 equity CAS; F&O closes 15:45
        "eod_flatten_hhmm_summer": 1525,
        "eod_flatten_hhmm_winter": 1525,
        "min_dte_trading_days": 3,
        "signal_timeframe_min": 5,
        "allowed_setups": (
            "PDHL_5M",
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
        "require_daily_trend": False,
        "require_nifty_15m_ema": False,
        "require_opt_vwap_confirm": False,
        "min_opt_vol_ratio": 0.0,
        # Raised to 3/symbol/day after Pillar B ghost showed +Rs 5,067 missed winners
        "max_trades_per_symbol_day": 3,
        "min_body_ratio": 0.30,
        "min_vol_ratio": 0.70,
        "min_premium": 10.0,
        "max_rel_spread": 0.05,
        "max_abs_spread": 10.00,
        "min_depth_lots_mult": 1,
        "min_day_vol_lots": 10,
        "delta_bounds": (0.28, 0.82),
        "sl_atr_mult": 1.50,
        "min_opt_risk_pct": 0.06,
        "max_opt_risk_pct": 0.28,
        # Eliminates -Rs 3,299 NSE SL overshoot (0/48 winners hit -1R MAE)
        "opt_stop_confirm_ticks": 1,
        "entry_slip_ticks": 1,
        "exit_slip_ticks": 1,
        "rung1_arm_r": 0.60,
        "rung1_floor_r": 0.25,
        "rung2_arm_r": 1.10,
        "rung2_floor_r": 0.75,
        "rung3_target_r": 1.65,
        "stagnation_tighten_bars": 3,
        "paper_only": True,
        # Disabled (0): Pillar C proved EXIT_STALL_TIME destroyed -Rs 10,995
        "stall_max_bars": 0,
        "stall_min_mfe_r": 0.35,
        "capital_rs": 120_000.0,
        "min_trade_risk_rs": 100.0,
        "max_trade_risk_rs": 2_800.0,
        # Real per-lane cap (NSE cannot shut down evening MCX)
        "max_daily_loss_rs": 7_500.0,
        # Disabled for paper data collection (was 5_000.0 / 0.65)
        "day_lock_start_rs": 0.0,
        "day_lock_keep_pct": 0.0,
        "daily_profit_halt_rs": 0.0,
        "max_lots_cap": 2,
        "max_concurrent": 3,
        "max_daily_trades": 24,
        "consec_loss_limit": 2,
        "consec_loss_cooldown_min": 15,
        "post_loss_cooldown_bars": 2,
        # 10m breather after a win to avoid immediate next-strike exhaustion chases
        "post_win_cooldown_bars": 2,
        "use_unified_exit": UNIFIED_EXIT_ENABLED_BY_PROFILE["NSE_STOCK"],
        "unified_stage1_trigger_r": 0.75,
        "unified_stage1_cap_inr_per_lot": 1_500.0,
        "unified_stage2_start_r": 1.10,
        "unified_stage2_cap_inr_per_lot": 2_500.0,
        "unified_trail_base_keep": 0.52,
        "unified_trail_slope": 0.20,
        "unified_trail_max_keep": 0.82,
        "unified_hard_target_r": 1.80,
        "unified_hard_target_cap_inr_per_lot": 2_250.0,
        "unified_hard_target_min_r": 1.50,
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
                "rung1_arm_r": 0.70,
                "rung1_floor_r": 0.25,
                "rung2_arm_r": 1.05,
                "rung2_floor_r": 0.60,
                "rung3_target_r": 1.65,
            },
        },
    },
    "V3_RUNG15_LOCK": {
        "mode": "CLASSIC_3RUNG",
        "rung15_arm_r": 0.85,
        "rung15_floor_r": 0.45,
    },
}
