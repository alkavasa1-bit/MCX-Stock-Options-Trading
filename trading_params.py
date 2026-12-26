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
STRATEGY_VERSION = "v4.7"
STRATEGY_CHECKPOINT = "cp_20261225_v47_per_symbol_setups"
# Live paper observation window after v4.7 retail INR-aware R-ladder (R0.3 on, R0.5 off, Gear 1 trail min 0.35R/Rs1000, R3 3.5R), restored proven filters/cooldowns & dead-code cleanup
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
MCX_WINTER_ENTRY_END_CRUDE = 2100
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
# 3. UNIVERSE (10 INSTRUMENTS: 2 MCX + 8 NSE) & FIXED PER-SYMBOL LOT SIZING
# =============================================================================
STOCK_UNIVERSE: Tuple[str, ...] = (
    "RELIANCE",
    "HDFCBANK",
    "ICICIBANK",
    "INFY",
    "BHARTIARTL",
    "LT",
    "M&M",
    "SUNPHARMA",
)

# Explicit fixed lots per symbol (capped only by freeze_qty, available capital & daily loss room)
FIXED_LOTS_BY_SYMBOL: Dict[str, int] = {
    "CRUDEOIL": 2,
    "NATGASMINI": 3,
    "SUNPHARMA": 3,
    "LT": 3,
    "M&M": 2,
    "BHARTIARTL": 2,
    "RELIANCE": 2,
    "HDFCBANK": 2,
    "ICICIBANK": 1,
    "INFY": 1,
}

# Per-symbol blocked setup overrides (empty in v4.7)
SYMBOL_BLOCKED_SETUPS: Dict[str, Tuple[str, ...]] = {}

# Per-symbol allowed setup specialization (overrides profile.allowed_setups when present).
# Trend/opening-drive leaders get ORB_5M + PDHL_5M + NR_SQUEEZE_BO + pullback/reversals;
# choppy/mean-reverting bank twins & BHARTIARTL drop raw opening/PDHL breakout chasing.
SYMBOL_ALLOWED_SETUPS: Dict[str, Tuple[str, ...]] = {
    "SUNPHARMA": ("ORB_5M", "NR_SQUEEZE_BO", "PDHL_5M", "EMA_PULLBACK", "FAILED_BO_REV", "VWAP_RECLAIM_REV"),
    "LT":        ("ORB_5M", "NR_SQUEEZE_BO", "PDHL_5M", "EMA_PULLBACK", "FAILED_BO_REV", "VWAP_RECLAIM_REV"),
    "INFY":      ("ORB_5M", "NR_SQUEEZE_BO", "PDHL_5M", "EMA_PULLBACK", "FAILED_BO_REV", "VWAP_RECLAIM_REV"),
    "M&M":       ("ORB_5M", "NR_SQUEEZE_BO", "PDHL_5M", "EMA_PULLBACK", "FAILED_BO_REV", "VWAP_RECLAIM_REV"),
    "RELIANCE":  ("ORB_5M", "NR_SQUEEZE_BO", "PDHL_5M", "EMA_PULLBACK", "FAILED_BO_REV", "VWAP_RECLAIM_REV"),
    "ICICIBANK": ("NR_SQUEEZE_BO", "EMA_PULLBACK", "FAILED_BO_REV", "VWAP_RECLAIM_REV"),
    "HDFCBANK":  ("NR_SQUEEZE_BO", "EMA_PULLBACK", "FAILED_BO_REV", "VWAP_RECLAIM_REV"),
    "BHARTIARTL": ("NR_SQUEEZE_BO", "EMA_PULLBACK", "FAILED_BO_REV", "VWAP_RECLAIM_REV"),
}

# =============================================================================
# 4. CATASTROPHIC STOP & 1-TICK EXECUTION DEFAULTS
# =============================================================================

DEAD_TRADE_MAX_PEAK_R = 0.50
DEAD_TRADE_LOSS_R = 0.35
# Instant exit on >=1.35R option drop (guarded against micro-stubs)
OPT_STOP_CATASTROPHIC_R = 1.35
# Instant 1-tick exit if bid drops >=0.15R below current_opt_sl
OPT_STOP_DEEP_BREACH_R = 0.15
# Instant 1-tick exit once profit-locked (no 2-tick bleed past R-rung floor)
PROFIT_LOCK_CONFIRM_TICKS = 1
# Instant exit on >=1.50R underlying crash
UNDERLYING_STOP_CATASTROPHIC_R = 1.50
# Ignore 1-tick stub bid <= 0.15 when underlying is healthy
MICRO_STUB_ABS_PX = 0.15
# Ignore 1-tick stub bid < 5% of entry when entry > 15 & underlying healthy
MICRO_STUB_ENTRY_FRAC = 0.05

# =============================================================================
# 5. ACCOUNT-LEVEL SHARED CAPITAL POOL & FRICTION THRESHOLDS
# =============================================================================
# Single unrestricted shared capital pool (Rs 1.5 Lakh across NSE + MCX; blocks only if capital is insufficient)
ACCOUNT_CAPITAL_RS = 150_000.0
ACCOUNT_CAPITAL_EPOCH_DATE = ""
# 12% of shared capital daily loss circuit breaker (Rs 18,000 retail guard)
ACCOUNT_MAX_DAILY_LOSS_PCT = 0.12
ACCOUNT_MAX_DAILY_LOSS_RS = round(ACCOUNT_CAPITAL_RS * ACCOUNT_MAX_DAILY_LOSS_PCT, 2)
# 5m buffer before Upstox 15:20 intraday auto square-off
NSE_SESSION_END_HHMM = 1515
# Global fallback floor (per-lane min_opt_risk_pct takes precedence)
MIN_OPT_RISK_PCT = 0.08
# Retail friction kill-switches (median charges=7.3% + spread=7.7% of 1R; block toxic wide-spread/tiny-1R setups)
MAX_FRICTION_SPREAD_R = 0.20
MAX_FRICTION_FEE_R = 0.15
MAX_FRICTION_TOTAL_R = 0.30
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
# v4.5 Tightened Exhaustion Caps
MAX_ENTRY_VWAP_DIST_ATR = 2.25
MAX_ENTRY_DAY_RANGE_POS = 0.85
MAX_ENTRY_OPT_DRIFT_5M_R = 0.50
SPRD_TIGHT_SHADOW_100_PCT = 0.010
SPRD_TIGHT_SHADOW_150_PCT = 0.015

# MCX-Only Shadow Telemetry Thresholds (Pillar 1 Exit & Pillar 2 Entry — zero impact on NSE_STOCK or live fills)
MCX_BOOK_DEAD_BAND_MIN = 0.70
MCX_BOOK_DEAD_BAND_MAX = 1.30
MCX_SHADOW_IV_CRUSH_PP_TIERS: Tuple[float, ...] = (0.50, 1.00)
MCX_SHADOW_IV_CRUSH_PCT_TIERS: Tuple[float, ...] = (2.0, 3.0)
MCX_SHADOW_FLOW_OFI_Z = -1.50

FILTER_ACTION: Dict[str, str] = {
    # Proven money-saving filters promoted to LIVE in v4.7 (backed by ghosts + live trades)
    "EVAPORATING_BID":         "LIVE",
    "OPT_BELOW_ATP":           "LIVE",
    "LOW_PRE_ENTRY_DRIFT":     "LIVE",
    "EXHAUSTION_EXTENDED":     "LIVE",
    # Early/mixed-sample filters stay in SHADOW for continued calibration
    "IV_SPIKE_PRE5M":          "SHADOW",
    "COUNTER_NIFTY_WEAK_RS":   "SHADOW",
    "SPRD_TIGHT_SHADOW":       "SHADOW",
    "OI_SHORT_COVERING":       "SHADOW",
    "MCX_BOOK_FLOW_DEAD_BAND": "SHADOW",
    "MCX_OI_QUADRANT_HOSTILE": "SHADOW",
}

FILTER_ACTION_BY_PROFILE: Dict[str, Dict[str, str]] = {
    "CRUDEOIL":   {
        "EVAPORATING_BID": "LIVE",
        "OPT_BELOW_ATP": "LIVE",
        "EXHAUSTION_EXTENDED": "LIVE",
        "IV_SPIKE_PRE5M": "SHADOW",
        "OI_SHORT_COVERING": "SHADOW",
        "MCX_BOOK_FLOW_DEAD_BAND": "SHADOW",
        "MCX_OI_QUADRANT_HOSTILE": "SHADOW",
    },
    "NATGASMINI": {
        "EVAPORATING_BID": "LIVE",
        "OPT_BELOW_ATP": "LIVE",
        "EXHAUSTION_EXTENDED": "LIVE",
        "IV_SPIKE_PRE5M": "SHADOW",
        "OI_SHORT_COVERING": "SHADOW",
        "MCX_BOOK_FLOW_DEAD_BAND": "SHADOW",
        "MCX_OI_QUADRANT_HOSTILE": "SHADOW",
    },
    "NSE_STOCK":  {
        "EVAPORATING_BID": "LIVE",
        "OPT_BELOW_ATP": "LIVE",
        "EXHAUSTION_EXTENDED": "LIVE",
        "IV_SPIKE_PRE5M": "SHADOW",
        "OI_SHORT_COVERING": "SHADOW",
        "MCX_BOOK_FLOW_DEAD_BAND": "OFF",
        "MCX_OI_QUADRANT_HOSTILE": "OFF",
    },
}

# =============================================================================
# 7. PER-LANE ASSET PROFILES (SINGLE SOURCE OF TRUTH)
# =============================================================================
PROFILE_CONFIGS: Dict[str, dict] = {
    "CRUDEOIL": {
        "lane": "MCX_CRUDE",
        "exchange": "MCX_FO",
        "entry_start_hhmm": 1330,
        "entry_end_hhmm": 2100,
        "eod_flatten_hhmm_summer": 2315,
        "eod_flatten_hhmm_winter": 2335,
        "min_dte_trading_days": 1,
        "signal_timeframe_min": 5,
        "allowed_setups": ("US_RANGE_BO", "PDHL_5M", "DONCHIAN_5M", "EMA_PULLBACK"),
        "evaporating_bid_ratio": 0.35,
        "ema_fast": 9,
        "ema_slow": 21,
        "adx_min": 10.0,
        "adx_lunch_min": 12.0,
        "breakout_lookback": 6,
        "max_trades_per_symbol_day": 4,
        "min_body_ratio": 0.25,
        "min_vol_ratio": 0.60,
        "min_premium": 5.0,
        "max_rel_spread": 0.05,
        "max_abs_spread": 10.00,
        "max_opt_ltt_age_sec": 60.0,
        "min_depth_lots_mult": 1,
        "min_day_vol_lots": 10,
        "delta_bounds": (0.28, 0.82),
        "sl_atr_mult": 1.40,
        "min_opt_risk_pct": 0.03,
        "max_opt_risk_pct": 0.18,
        "opt_stop_confirm_ticks": 1,
        "entry_slip_ticks": 0,
        "exit_slip_ticks": 0,
        "rung03_arm_r": 0.30,
        "rung03_floor_r": -0.30,
        "rung05_arm_r": 0.0,
        "rung05_floor_r": -0.10,
        "rung1_arm_r": 0.85,
        "rung1_floor_r": 0.35,
        "rung15_arm_r": 1.15,
        "rung15_floor_r": 0.65,
        "rung2_arm_r": 1.50,
        "rung2_floor_r": 1.00,
        "rung25_arm_r": 2.00,
        "rung25_floor_r": 1.55,
        "rung275_arm_r": 2.50,
        "rung275_floor_r": 2.10,
        "post_rung2_trail_r": 0.35,
        "post_rung2_trail_max_inr": 1000.0,
        "rung3_target_r": 3.50,
        "stagnation_tighten_bars": 0,
        "paper_only": True,
        "capital_rs": 150_000.0,
        "max_daily_loss_rs": 6_000.0,
        "max_lots_cap": 2,
        "max_concurrent": 1,
        "max_daily_trades": 12,
        "consec_loss_limit": 3,
        "consec_loss_cooldown_min": 30,
        "post_loss_cooldown_bars": 2,
        "dead_trade_max_bars": 0,
    },
    "NATGASMINI": {
        "lane": "MCX_NATGAS",
        "exchange": "MCX_FO",
        "entry_start_hhmm": 1330,
        "entry_end_hhmm": 2230,
        "eod_flatten_hhmm_summer": 2315,
        "eod_flatten_hhmm_winter": 2335,
        "min_dte_trading_days": 1,
        "signal_timeframe_min": 5,
        "allowed_setups": ("SWEEP_VWAP_TRAP", "DONCHIAN_5M", "VWAP_RECLAIM_REV", "EMA_PULLBACK"),
        "evaporating_bid_ratio": 0.35,
        "ema_fast": 9,
        "ema_slow": 21,
        "adx_min": 10.0,
        "adx_lunch_min": 12.0,
        "breakout_lookback": 6,
        "max_trades_per_symbol_day": 4,
        "min_body_ratio": 0.25,
        "min_vol_ratio": 0.60,
        "min_premium": 5.0,
        "max_rel_spread": 0.05,
        "max_abs_spread": 1.50,
        "max_opt_ltt_age_sec": 60.0,
        "min_depth_lots_mult": 1,
        "min_day_vol_lots": 10,
        "delta_bounds": (0.28, 0.82),
        "sl_atr_mult": 1.60,
        "min_opt_risk_pct": 0.08,
        "max_opt_risk_pct": 0.22,
        "opt_stop_confirm_ticks": 1,
        "entry_slip_ticks": 0,
        "exit_slip_ticks": 0,
        "rung03_arm_r": 0.30,
        "rung03_floor_r": -0.30,
        "rung05_arm_r": 0.0,
        "rung05_floor_r": -0.10,
        "rung1_arm_r": 0.85,
        "rung1_floor_r": 0.35,
        "rung15_arm_r": 1.15,
        "rung15_floor_r": 0.65,
        "rung2_arm_r": 1.50,
        "rung2_floor_r": 1.00,
        "rung25_arm_r": 2.00,
        "rung25_floor_r": 1.55,
        "rung275_arm_r": 2.50,
        "rung275_floor_r": 2.10,
        "post_rung2_trail_r": 0.35,
        "post_rung2_trail_max_inr": 1000.0,
        "rung3_target_r": 3.50,
        "stagnation_tighten_bars": 0,
        "paper_only": True,
        "capital_rs": 150_000.0,
        "max_daily_loss_rs": 4_500.0,
        "max_lots_cap": 3,
        "max_concurrent": 1,
        "max_daily_trades": 12,
        "consec_loss_limit": 3,
        "consec_loss_cooldown_min": 30,
        "post_loss_cooldown_bars": 2,
        "dead_trade_max_bars": 0,
    },
    "NSE_STOCK": {
        "lane": "NSE_STOCKS",
        "exchange": "NSE_FO",
        "entry_start_hhmm": 930,
        "entry_end_hhmm": 1445,
        "eod_flatten_hhmm_summer": 1515,
        "eod_flatten_hhmm_winter": 1515,
        "min_dte_trading_days": 1,
        "signal_timeframe_min": 5,
        "allowed_setups": (
            "ORB_5M",
            "NR_SQUEEZE_BO",
            "PDHL_5M",
            "FAILED_BO_REV",
            "EMA_PULLBACK",
            "VWAP_RECLAIM_REV",
        ),
        "evaporating_bid_ratio": 0.40,
        "ema_fast": 9,
        "ema_slow": 21,
        "adx_min": 10.0,
        "adx_lunch_min": 12.0,
        "breakout_lookback": 6,
        "max_trades_per_symbol_day": 4,
        "min_body_ratio": 0.25,
        "min_vol_ratio": 0.60,
        "min_premium": 5.0,
        "max_rel_spread": 0.05,
        "max_abs_spread": 10.00,
        "max_opt_ltt_age_sec": 60.0,
        "min_depth_lots_mult": 1,
        "min_day_vol_lots": 10,
        "delta_bounds": (0.28, 0.82),
        "sl_atr_mult": 1.50,
        "min_opt_risk_pct": 0.06,
        "max_opt_risk_pct": 0.22,
        "opt_stop_confirm_ticks": 1,
        "entry_slip_ticks": 0,
        "exit_slip_ticks": 0,
        "rung03_arm_r": 0.30,
        "rung03_floor_r": -0.30,
        "rung05_arm_r": 0.0,
        "rung05_floor_r": -0.10,
        "rung1_arm_r": 0.85,
        "rung1_floor_r": 0.35,
        "rung15_arm_r": 1.15,
        "rung15_floor_r": 0.65,
        "rung2_arm_r": 1.50,
        "rung2_floor_r": 1.00,
        "rung25_arm_r": 2.00,
        "rung25_floor_r": 1.55,
        "rung275_arm_r": 2.50,
        "rung275_floor_r": 2.10,
        "post_rung2_trail_r": 0.35,
        "post_rung2_trail_max_inr": 1000.0,
        "rung3_target_r": 3.50,
        "stagnation_tighten_bars": 0,
        "paper_only": True,
        "capital_rs": 150_000.0,
        "max_daily_loss_rs": 10_000.0,
        "max_lots_cap": 3,
        "max_concurrent": 6,
        "max_daily_trades": 25,
        "consec_loss_limit": 3,
        "consec_loss_cooldown_min": 30,
        "post_loss_cooldown_bars": 2,
        "dead_trade_max_bars": 0,
    },
}

# =============================================================================
# 8. SHADOW LAB (PILLAR B BLOCKED GHOSTS + PILLAR C EXIT VARIANTS)
# =============================================================================
SHADOW_GHOST_LAB_ENABLED = True

# Microstructure Exit Thresholds
OFI_EXIT_EXHAUST_Z = -1.80
OFI_EXIT_MIN_MFE_R = 2.50
OFI_EXIT_TIGHT_KEEP = 0.70
# Disabled (0.0) in v4.6 — R-rung ladder handles risk reduction cleanly
IV_CRUSH_EXIT_DROP_PCT = 0.0

# Market-Native Reference Thresholds
NSE_RS_MIN_DIFF_PCT = 0.35
MCX_ASIA_RANGE_END_HHMM_SUMMER = 1700
MCX_ASIA_RANGE_END_HHMM_WINTER = 1730

# Pillar C: Active Baseline vs Classic 3-Rung vs 2-Week INR Runner Trail Shadow Tests (read-only)
SHADOW_VARIANTS: Dict[str, Dict[str, object]] = {
    "V0_BASELINE": {"mode": "BASELINE"},
    "V1_CLASSIC_3RUNG": {
        "mode": "CLASSIC_3RUNG",
        "rung03_arm_r": 0.0,
        "rung05_arm_r": 0.0,
    },
    "V2_INR_GEAR1_TRAIL": {
        "mode": "CLASSIC_3RUNG",
        "rung3_target_r": 3.50,
        "post_rung2_trail_r": 0.35,
        "post_rung2_trail_max_inr": 1000.0,
    },
    "V3_INR_GEAR2_STEP500": {
        "mode": "CLASSIC_3RUNG",
        "rung3_target_r": 3.50,
        "post_rung2_trail_r": 0.35,
        "post_rung2_trail_max_inr": 1000.0,
        "big_winner_arm_inr": 5000.0,
        "big_winner_arm_r": 2.00,
        "big_winner_step_inr": 500.0,
        "big_winner_min_trail_r": 0.15,
    },
}
