"""
trading_params.py — Single Control Plane for ALL Editable MCX & NSE Stock Options Parameters.

EDIT THIS FILE whenever you want to tune capital, risk, daily locks, per-lane specs
(CRUDEOIL, NATGASMINI, NSE_STOCK), session timings, DST/EIA windows, entry filters,
exit rules, or Shadow Lab (Strategies, Blocked Ghosts, and Exit Variants).

Do NOT put secrets, API tokens, or machine folder paths here (those stay in the
read-only Core Files/.env). All other Python modules read strictly through
core.config (which dynamically loads and validates this file at startup).
"""
from __future__ import annotations

from typing import Dict, Tuple

# =============================================================================
# 1. DESK RUNTIME, PAPER-ONLY LOCK, AUTO-SCHEDULE & FEED RESILIENCE
# =============================================================================
STRATEGY_VERSION = "v4.0"
STRATEGY_CHECKPOINT = "cp_20261215_post_audit_filters"
CODE_FREEZE_UNTIL = "2026-12-24"                           # 10-session observation freeze: no strategy/code edits until Dec 24, 2026 calibration
PAPER_ONLY_LOCK = True                                     # Hard-locked PAPER mode for data gathering (blocks LIVE orders)
DASHBOARD_HOST = "127.0.0.1"
DASHBOARD_PORT = 8501                                      # Strictly separate from Index Desk (8500)

# Daily Auto-Start (09:00 IST LaunchAgent) & Nightly EOD Summary / Standby Schedule
AUTO_START_HHMM = 900
AUTO_SHUTDOWN_ENABLED = True                               # Marks end of active trading session at 23:40/23:58 IST (writes EOD summary)
DAEMON_STANDBY_24X7 = True                                 # Keeps dashboard + standby daemon online 24/7 (matches LaunchAgent KeepAlive=true)
AUTO_SHUTDOWN_HHMM_SUMMER = 2340                           # 25m after 23:15 summer EOD flatten & 10m after 23:30 MCX close
AUTO_SHUTDOWN_HHMM_WINTER = 2358                           # 23m after 23:35 winter EOD flatten & 3m after 23:55 MCX close

# Upstox Feed Resilience & Daily Token Expiry (03:30 AM IST)
MAX_FEED_AGE_SEC = 10.0
FEED_PAUSE_SEC = 30.0                                      # Auto-pause new entries if WS down/stale > 30s; auto-resume on recovery
FEED_TOKEN_EXPIRY_HOUR_IST = 3                             # Upstox access tokens expire daily at 03:30 IST
FEED_TOKEN_EXPIRY_MINUTE_IST = 30
FEED_QUEUE_WARN_FRAC = 0.75                                # Alert if tick_queue reaches 75% capacity
WATCHDOG_REST_SILENT_SEC = 15.0
WATCHDOG_REST_POLL_SEC = 3.0
WARMUP_5M_BARS = 25
WARMUP_15M_BARS = 25
MAX_CHASE_TICKS = 10
BROKERAGE_PER_ORDER_RS = 30.0                              # Upstox Plus flat brokerage per executed order

# =============================================================================
# 2. 2026 VERIFIED STATUTORY COST RATES & EXCHANGE CLOCKS (SSOT)
# =============================================================================
NSE_OPT_STT_SELL = 0.0015                                  # 0.15% on sell premium (eff. Apr 1, 2026)
NSE_OPT_TXN_RATE = 0.0003553                               # 0.03553% NSE exchange txn fee
MCX_OPT_CTT_SELL = 0.0005                                  # 0.05% CTT on sell premium
MCX_OPT_TXN_RATE = 0.000418                                # 0.0418% MCX exchange txn fee
OPT_STAMP_BUY = 0.00003                                    # 0.003% buy-side stamp duty
SEBI_TURNOVER_RATE = 0.000001                              # Rs 10 / crore
GST_RATE = 0.18

# SEBI CAS 2.0 (eff. Dec 7, 2026): Cash 09:15-15:30, CAS 15:30-15:40, Non-expiry F&O 15:45
NSE_LUNCH_WINDOW_HHMM: Tuple[int, int] = (1130, 1300)

# MCX Winter (US EST) Session Shifts & Weekly EIA Inventory Windows (IST)
MCX_WINTER_ENTRY_START_CRUDE = 1730
MCX_WINTER_ENTRY_END_CRUDE = 2230
MCX_WINTER_ENTRY_START_NATGAS = 1830
MCX_WINTER_ENTRY_END_NATGAS = 2300

EIA_CRUDE_BLACKOUT_SUMMER: Tuple[int, int] = (1945, 2015)  # Wednesday US EDT (20:00 IST release)
EIA_CRUDE_BLACKOUT_WINTER: Tuple[int, int] = (2045, 2115)  # Wednesday US EST (21:00 IST release)
EIA_CRUDE_FLATTEN_SUMMER: Tuple[int, int] = (1955, 2010)   # Flatten unlocked Crude T-5m before EIA
EIA_CRUDE_FLATTEN_WINTER: Tuple[int, int] = (2055, 2110)
EIA_NATGAS_BLACKOUT_SUMMER: Tuple[int, int] = (1945, 2015) # Thursday US EDT (20:00 IST release)
EIA_NATGAS_BLACKOUT_WINTER: Tuple[int, int] = (2045, 2115) # Thursday US EST (21:00 IST release)

NIFTY_SPOT_KEY = "NSE_INDEX|Nifty 50"

# =============================================================================
# 3. UNIVERSE & PER-STOCK HARD PROFIT TARGETS
# =============================================================================
STOCK_UNIVERSE: Tuple[str, ...] = (
    "RELIANCE",
    "HDFCBANK",
    "ICICIBANK",
    "SBIN",
    "INFY",
    "TCS",
    "BHARTIARTL",
    "LT",
    "BAJFINANCE",
    "M&M",
    "HAL",
    "HINDALCO",
    "SUNPHARMA",
)

# Per-stock precise hard profit-booking targets (option premium points above entry).
# Calibrated to each stock's lot size, ATM option premium, and intraday MFE distribution.
SYMBOL_HARD_TARGET_PTS: Dict[str, float] = {
    "RELIANCE":    3.50,                                   # Lot 500 -> Rs 1,750/lot (Rs 3,500 on 2L)
    "HDFCBANK":    2.25,                                   # Lot 650 -> Rs 1,463/lot (Rs 2,925 on 2L)
    "ICICIBANK":   3.20,                                   # Lot 700 -> Rs 2,240/lot (Rs 4,480 on 2L)
    "SBIN":        3.15,                                   # Lot 750 -> Rs 2,363/lot (Rs 4,725 on 2L)
    "INFY":        4.75,                                   # Lot 400 -> Rs 1,900/lot (Rs 3,800 on 2L)
    "TCS":        10.00,                                   # Lot 225 -> Rs 2,250/lot (Rs 4,500 on 2L)
    "BHARTIARTL":  4.75,                                   # Lot 475 -> Rs 2,256/lot (Rs 4,513 on 2L)
    "LT":         11.50,                                   # Lot 175 -> Rs 2,013/lot (Rs 4,025 on 2L)
    "BAJFINANCE":  3.00,                                   # Lot 750 -> Rs 2,250/lot (Rs 4,500 on 2L)
    "M&M":        11.00,                                   # Lot 200 -> Rs 2,200/lot (Rs 4,400 on 2L)
    "HAL":        15.00,                                   # Lot 150 -> Rs 2,250/lot (Rs 4,500 on 2L)
    "HINDALCO":    3.20,                                   # Lot 700 -> Rs 2,240/lot (Rs 4,480 on 2L)
    "SUNPHARMA":   6.40,                                   # Lot 350 -> Rs 2,240/lot (Rs 4,480 on 2L)
}

# =============================================================================
# 4. UNIFIED 2-STAGE CONVEXITY EXIT & CATASTROPHIC STOP DEFAULTS
# =============================================================================
# Per-lane Unified 2-Stage Convexity Exit thresholds live directly inside PROFILE_CONFIGS below (no shadowed globals).
UNIFIED_EXIT_ENABLED_BY_PROFILE: Dict[str, bool] = {
    "CRUDEOIL": True,                                      # Unified 2-stage convexity trail + hard target (2.25R / Rs 3,500 cap)
    "NATGASMINI": True,                                    # Unified 2-stage convexity trail + hard target (2.00R / Rs 2,000 cap)
    "NSE_STOCK": True,                                     # Unified 2-stage convexity trail + per-stock hard target
}

WIDE_RUNNER_BE_R = 1.00
WIDE_RUNNER_BE_LOCK_R = 0.15
WIDE_RUNNER_TRAIL_ARM_R = 1.40
WIDE_RUNNER_TRAIL_DIST_R = 0.75
WIDE_RUNNER_TRAIL_TIGHT_AT_R = 2.50
WIDE_RUNNER_TRAIL_TIGHT_DIST_R = 0.50

DEAD_TRADE_MAX_PEAK_R = 0.30
DEAD_TRADE_LOSS_R = 0.35
OPT_STOP_CATASTROPHIC_R = 1.35                             # Instant exit on >=1.35R option drop (guarded against micro-stubs)
OPT_STOP_DEEP_BREACH_R = 0.15                              # Instant 1-tick exit if bid drops >=0.15R below current_opt_sl
PROFIT_LOCK_CONFIRM_TICKS = 1                              # Instant 1-tick exit once profit-locked (active_rung >= 1)
UNDERLYING_STOP_CATASTROPHIC_R = 1.50                      # Instant exit on >=1.50R underlying crash
MICRO_STUB_ABS_PX = 0.15                                   # Ignore 1-tick stub bid <= 0.15 when underlying is healthy
MICRO_STUB_ENTRY_FRAC = 0.05                               # Ignore 1-tick stub bid < 5% of entry when entry > 15 & underlying healthy

# =============================================================================
# 5. ACCOUNT-LEVEL RISK, CAPITAL POOL & STEPDOWN SAFEGUARDS
# =============================================================================
ACCOUNT_CAPITAL_RS = 150_000.0                             # Total shared capital pool (Rs 1.5 Lakh across NSE morning + MCX evening)
ACCOUNT_MAX_DAILY_LOSS_PCT = 0.08                          # 8% of start-of-day rolling capital (auto-scales daily)
ACCOUNT_MAX_DAILY_LOSS_RS = round(ACCOUNT_CAPITAL_RS * ACCOUNT_MAX_DAILY_LOSS_PCT, 2)  # Derived base fallback; runtime uses rolling capital * PCT
NSE_SESSION_END_HHMM = 1525                                # Before 15:25 NSE gets priority; after 15:25 MCX unlocks full pool
MCX_CRUDE_MORNING_CAP_RS = 30_000.0                        # Soft cap for MCX Crude before NSE_SESSION_END_HHMM
MCX_NATGAS_MORNING_CAP_RS = 20_000.0                       # Soft cap for MCX NatGas before NSE_SESSION_END_HHMM
MIN_OPT_RISK_PCT = 0.08                                    # Global fallback floor (per-lane min_opt_risk_pct in PROFILE_CONFIGS takes precedence)
INTRADAY_R_STEPDOWN_THRESH = -1.5                          # Intraday R drawdown telemetry threshold
INTRADAY_CONSEC_LOSS_STEPDOWN = 2                          # Consecutive-loss telemetry threshold
INTRADAY_STEPDOWN_LOT_MULT = 1.00                          # Keep fixed 2-lot sizing (no 2L -> 1L stepdown cut)
ROLLING_LOSS_WINDOW = 4
ROLLING_LOSS_MAX_R = 2.5
ROLLING_LOSS_MIN_TRADES = 2
MIN_WIN_RESET_INR = 0.0                                    # Any net-profitable trade (> Rs 0) resets consecutive loss streak

# =============================================================================
# 6. IGNITION, MICROSTRUCTURE & FILTER GOVERNANCE MATRIX (LIVE / SHADOW / OFF)
# =============================================================================
IGNITION_ER_WINDOW = 13                                    # Rolling 13-bar Kaufman Efficiency Ratio
IGNITION_ER_MIN = 0.28                                     # Minimum directional efficiency
IGNITION_ADX_MAX = 38.0                                    # Upper ADX cap to reject exhausted late trends
PE_BREAK_EXT_BONUS_ATR = 0.15                              # Extra ATR extension allowance on fast PE downside breakdowns

# Orderbook Flow & Anti-Spoof Shields
BOOK_EVAPORATING_BID_RATIO = 0.70                          # Top-3 bid/ask ratio < 0.70 -> evaporating bid
SPOOF_TBQ_TSQ_MIN = 1.25                                   # Deep book bullish while top-3 near-touch is seller-heavy
SPOOF_TOP3_FLOW_MAX = 0.65
BLOCK_WALL_CONCENTRATION_PCT = 0.65                        # Single ask level >= 65% of top-5 ask qty
BLOCK_WALL_VS_TOP3_BID_MULT = 3.5

# Filter Governance: LIVE = enforce & log ghost; SHADOW = log tag without blocking; OFF = skip
FILTER_ACTION: Dict[str, str] = {
    "OVEREXTENDED":        "SHADOW",                       # Shadow-auditing late chase entries > max_break_ext_atr past breakout level
    "VWAP_EXTENDED":       "LIVE",                         # LIVE guardrail: blocks entries > max_vwap_ext_atr from VWAP
    "LUNCH_CHOP":          "SHADOW",                       # Shadow-auditing NSE Stocks 11:30-13:00 ADX/ER guard
    "LOW_EFFICIENCY":      "SHADOW",                       # Shadow-auditing low-efficiency entries (Kaufman ER < IGNITION_ER_MIN)
    "ADX_EXHAUSTION":      "SHADOW",                       # ADX > IGNITION_ADX_MAX (shadow-auditing before promotion)
    "EVAPORATING_BID":     "LIVE",                         # LIVE guardrail: blocks entries with collapsing top-3 bid/ask ratio
    "SPOOFED_BOOK":        "LIVE",                         # LIVE guardrail: blocks deep book vs near-touch divergence
    "OPT_BELOW_ATP":       "LIVE",                         # LIVE guardrail: blocks option entries with LTP < 98% of live exchange ATP
}

FILTER_ACTION_BY_PROFILE: Dict[str, Dict[str, str]] = {
    "CRUDEOIL": {"LUNCH_CHOP": "OFF"},
    "NATGASMINI": {"LUNCH_CHOP": "OFF"},
    "NSE_STOCK": {},
}

# =============================================================================
# 7. PER-LANE ASSET PROFILES (SINGLE SOURCE OF TRUTH)
# =============================================================================
PROFILE_CONFIGS: Dict[str, dict] = {
    "CRUDEOIL": {
        "lane": "MCX_CRUDE",
        "exchange": "MCX_FO",
        "entry_start_hhmm": 930,
        "entry_end_hhmm": 2200,
        "eod_flatten_hhmm_summer": 2315,
        "eod_flatten_hhmm_winter": 2335,
        "min_dte_trading_days": 2,
        "signal_timeframe_min": 5,
        "setup_mode": "PDHL",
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
        "min_vol_ratio": 0.95,
        "max_break_ext_atr": 0.90,
        "max_vwap_ext_atr": 2.00,
        "min_premium": 40.0,
        "max_rel_spread": 0.05,
        "max_abs_spread": 10.00,
        "min_depth_lots_mult": 1,
        "min_day_vol_lots": 10,
        "delta_bounds": (0.28, 0.82),
        "sl_atr_mult": 1.40,
        "min_opt_risk_pct": 0.05,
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
        "stall_max_bars": 9,
        "stall_min_mfe_r": 0.35,
        "capital_rs": 110_000.0,
        "min_trade_risk_rs": 100.0,
        "max_trade_risk_rs": 4_000.0,
        "max_daily_loss_rs": 150_000.0,                    # Unrestricted until Dec 24 calibration (was 6_000.0)
        "day_lock_start_rs": 0.0,                          # Disabled until Dec 24 calibration (was 4_500.0)
        "day_lock_keep_pct": 0.0,                          # Disabled until Dec 24 calibration (was 0.65)
        "daily_profit_halt_rs": 0.0,                       # Disabled until Dec 24 quant calibration
        "max_lots_cap": 2,
        "max_concurrent": 1,
        "max_daily_trades": 24,
        "consec_loss_limit": 2,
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
        "entry_start_hhmm": 1330,                          # Europe/US session only; Shadow Lab still collects ASIA from 09:30
        "entry_end_hhmm": 2230,
        "eod_flatten_hhmm_summer": 2315,
        "eod_flatten_hhmm_winter": 2335,
        "min_dte_trading_days": 2,
        "signal_timeframe_min": 5,
        "setup_mode": "DONCHIAN_5M",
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
        "min_vol_ratio": 0.95,
        "max_break_ext_atr": 1.15,
        "max_vwap_ext_atr": 2.00,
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
        "stall_max_bars": 7,
        "stall_min_mfe_r": 0.35,
        "capital_rs": 50_000.0,
        "min_trade_risk_rs": 100.0,
        "max_trade_risk_rs": 2_500.0,
        "max_daily_loss_rs": 150_000.0,                    # Unrestricted until Dec 24 calibration (was 4_000.0)
        "day_lock_start_rs": 0.0,                          # Disabled until Dec 24 calibration (was 3_000.0)
        "day_lock_keep_pct": 0.0,                          # Disabled until Dec 24 calibration (was 0.65)
        "daily_profit_halt_rs": 0.0,                       # Disabled until Dec 24 quant calibration
        "max_lots_cap": 2,
        "max_concurrent": 1,
        "max_daily_trades": 24,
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
        "entry_start_hhmm": 930,
        "entry_end_hhmm": 1445,
        "eod_flatten_hhmm_summer": 1525,                   # SEBI CAS 2.0: 5m before 15:30 equity CAS; F&O closes 15:45
        "eod_flatten_hhmm_winter": 1525,
        "min_dte_trading_days": 3,
        "signal_timeframe_min": 5,
        "setup_mode": "PDHL",
        "ema_fast": 9,
        "ema_slow": 21,
        "adx_min": 12.0,
        "adx_lunch_min": 14.0,
        "breakout_lookback": 6,
        "require_daily_trend": False,
        "require_nifty_15m_ema": False,
        "require_opt_vwap_confirm": False,
        "min_opt_vol_ratio": 0.0,
        "max_trades_per_symbol_day": 5,
        "min_body_ratio": 0.30,
        "min_vol_ratio": 0.95,
        "max_break_ext_atr": 0.85,
        "max_vwap_ext_atr": 2.00,
        "min_premium": 10.0,
        "max_rel_spread": 0.05,
        "max_abs_spread": 10.00,
        "min_depth_lots_mult": 1,
        "min_day_vol_lots": 10,
        "delta_bounds": (0.28, 0.82),
        "sl_atr_mult": 1.50,
        "min_opt_risk_pct": 0.06,
        "max_opt_risk_pct": 0.28,
        "opt_stop_confirm_ticks": 3,
        "entry_slip_ticks": 1,
        "exit_slip_ticks": 1,
        "rung1_arm_r": 0.60,
        "rung1_floor_r": 0.20,
        "rung2_arm_r": 1.10,
        "rung2_floor_r": 0.75,
        "rung3_target_r": 1.65,
        "stagnation_tighten_bars": 3,
        "paper_only": True,
        "stall_max_bars": 8,
        "stall_min_mfe_r": 0.35,
        "capital_rs": 120_000.0,
        "min_trade_risk_rs": 100.0,
        "max_trade_risk_rs": 4_500.0,
        "max_daily_loss_rs": 150_000.0,                    # Unrestricted until Dec 24 calibration (was 7_500.0)
        "day_lock_start_rs": 0.0,                          # Disabled until Dec 24 calibration (was 5_000.0)
        "day_lock_keep_pct": 0.0,                          # Disabled until Dec 24 calibration (was 0.65)
        "daily_profit_halt_rs": 0.0,                       # Disabled until Dec 24 quant calibration
        "max_lots_cap": 2,
        "max_concurrent": 3,
        "max_daily_trades": 36,
        "consec_loss_limit": 2,
        "consec_loss_cooldown_min": 15,
        "post_loss_cooldown_bars": 2,
        "post_win_cooldown_bars": 1,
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
# 8. 3-PILLAR MARKET-NATIVE SHADOW LAB + ZERO-LAG MICROSTRUCTURE
# =============================================================================
SHADOW_STRATEGY_LAB_ENABLED = True
SHADOW_GHOST_LAB_ENABLED = True
SHADOW_MAX_TRADES_PER_STRAT_SYM_DAY = 2

# Full-Day MCX Session Shadow Experiment (compares ASIA 09:30-13:30 vs EUROPE 13:30-17:30 vs US 17:30-22:30)
SHADOW_MCX_FULL_DAY_ENABLED = True
SHADOW_MCX_FULL_DAY_START_HHMM = 930

# Zero-Lag Microstructure & Early-Ignition Thresholds
OFI_IGNITION_Z_MIN = 1.50                                  # Rolling 60s Order-Flow Imbalance Z-score for early breakout
MICRO_SKEW_IGNITION_MIN = 0.10                             # Rolling L1 micro-price skew in direction of breakout
EARLY_IGNITION_MAX_EXT_ATR = 0.35                          # Enter within first 35% of 1 ATR
OFI_EXIT_EXHAUST_Z = -1.80                                 # Negative option OFI Z-score -> tighten profit lock immediately
OFI_EXIT_TIGHT_KEEP = 0.85                                 # Lock 85% of peak gain when option order-flow flips bearish
IV_CRUSH_EXIT_DROP_PCT = 8.0                               # Tighten exit if option IV drops >= 8% while trade stalls

# Market-Native Strategy Thresholds (MCX Commodity vs NSE Single-Stock)
NSE_RS_MIN_DIFF_PCT = 0.35                                 # Stock must beat/lag NIFTY 50 by >= 0.35% intraday for RS breakout
NSE_GAP_MIN_PCT = 0.70                                     # Stock must gap >= 0.70% vs prior close for Gap-and-Go
MCX_ASIA_RANGE_END_HHMM_SUMMER = 1700                      # Asia/Europe session range (09:00-17:00 IST) before NYMEX open
MCX_ASIA_RANGE_END_HHMM_WINTER = 1730                      # Asia/Europe session range (09:00-17:30 IST) in US EST winter

# Pillar A: 13 Market-Native Alternative Entry Strategies
SHADOW_STRATEGIES_BY_PROFILE: Dict[str, Tuple[str, ...]] = {
    "CRUDEOIL": (
        "MCX_CRUDE_OFI_IGNITION",
        "MCX_ASIA_RANGE_BO",
        "MCX_US_VWAP_PULLBACK",
        "MCX_COIL_IGNITION",
    ),
    "NATGASMINI": (
        "MCX_NG_OFI_IGNITION",
        "MCX_NG_VWAP_SWEEP",
        "MCX_NG_RANGE_IGNITION",
        "MCX_NG_EMA_PULLBACK",
    ),
    "NSE_STOCK": (
        "NSE_OFI_EARLY_IGNITION",
        "NSE_RS_LEADER_BO",
        "NSE_ORB_30M",
        "NSE_GAP_AND_GO",
        "NSE_VWAP_PULLBACK",
    ),
}

SHADOW_STRATEGIES: Tuple[str, ...] = tuple(
    s for group in SHADOW_STRATEGIES_BY_PROFILE.values() for s in group
)

# Pillar C: 6 Head-to-Head Exit Counterfactuals replayed on every closed primary trade
SHADOW_VARIANTS: Dict[str, Dict[str, object]] = {
    "V0_BASELINE": {"mode": "BASELINE"},
    "V1_CLASSIC_3RUNG": {"mode": "CLASSIC_3RUNG"},
    "V2_WIDE_RUNNER": {
        "mode": "WIDE_RUNNER",
        "be_r": WIDE_RUNNER_BE_R,
        "be_lock_r": WIDE_RUNNER_BE_LOCK_R,
        "trail_arm_r": WIDE_RUNNER_TRAIL_ARM_R,
        "trail_dist_r": WIDE_RUNNER_TRAIL_DIST_R,
        "trail_tight_at_r": WIDE_RUNNER_TRAIL_TIGHT_AT_R,
        "trail_tight_dist_r": WIDE_RUNNER_TRAIL_TIGHT_DIST_R,
    },
    "V3_FIXED_20R": {"mode": "FIXED_TARGET", "target_r": 2.00},
    "V4_UNIFIED_TIGHT": {
        "mode": "UNIFIED_2STAGE",
        "s1_r": 0.45,
        "s1_cap_inr": 1200.0,
        "s2_r": 0.85,
        "s2_cap_inr": 2000.0,
        "base_keep": 0.50,
        "slope": 0.14,
        "max_keep": 0.85,
    },
    "V5_NO_TRAIL_EOD": {"mode": "NO_TRAIL_EOD"},
}
