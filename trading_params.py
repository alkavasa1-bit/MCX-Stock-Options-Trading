"""
trading_params.py — Single Control Plane for ALL Editable MCX & NSE Stock Options
Parameters (v4.9 Paper Data-Collection Mode).

EDIT THIS FILE whenever you want to tune per-lane specs (CRUDEOIL, NATGASMINI,
NSE_STOCK), session timings, DST/EIA windows, orthogonal entry filters, exit rules,
or Shadow Lab (Blocked Ghosts and Exit Variants).

PAPER-ONLY POLICY: Per-day PnL locks, drawdown capital shrinkage, trade-count caps,
and lot downgrades are intentionally purged for clean fixed-lot data collection.
Do NOT put secrets, API tokens, or machine folder paths here (those stay in the
read-only .env). All other Python modules read strictly through core.config.
"""
from __future__ import annotations

from typing import Dict, Tuple

# =============================================================================
# 1. DESK RUNTIME, PAPER-ONLY LOCK, AUTO-SCHEDULE & FEED RESILIENCE
# =============================================================================
STRATEGY_VERSION = "v4.9"
STRATEGY_CHECKPOINT = "cp_20270101_v49_rrung_13sym"
PAPER_ONLY_MODE = True
PAPER_DATA_COLLECTION_POLICY = "FIXED_LOTS_NO_PNL_LOCKS_NO_LOT_DOWNGRADE"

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

# Relative orderbook chase caps (replaces unit-blind MAX_CHASE_TICKS)
MAX_CHASE_PREM_PCT_BY_LANE: Dict[str, float] = {
    "MCX_CRUDE": 0.015,
    "MCX_NATGAS": 0.020,
    "NSE_STOCKS": 0.015,
}
MAX_CHASE_R_FRAC = 0.15

# Non-blocking Paper Latency + MPP Slippage Simulator (zero time.sleep on event loop)
PAPER_EXEC_LATENCY_MS: Dict[str, Tuple[int, int]] = {
    "MCX_FO": (80, 180),
    "NSE_FO": (50, 140),
}
PAPER_SLIPPAGE_TICKS_ENTRY = 1
PAPER_SLIPPAGE_TICKS_EXIT_SL = 2
PAPER_SLIPPAGE_TICKS_EXIT_TARGET = 1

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

# SEBI CAS 2.0 (eff. Dec 7, 2026): NSE_EQ 09:15-15:30, CAS 15:30-15:40, NSE_FO 09:15-15:45

# MCX Winter (US EST) Session End Shifts & Weekly EIA Inventory Windows (IST)
MCX_WINTER_ENTRY_END_CRUDE = 2045
MCX_WINTER_ENTRY_END_NATGAS = 2045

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
# 3. UNIVERSE (13 INSTRUMENTS: 2 MCX + 11 NSE) & FIXED PER-SYMBOL LOT SIZING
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
    "SBIN",
    "HINDALCO",
    "BAJFINANCE",
)

# Explicit fixed lots per symbol — NEVER downgraded or blocked on PnL/drawdown/thin depth
FIXED_LOTS_BY_SYMBOL: Dict[str, int] = {
    "CRUDEOIL": 2,
    "NATGASMINI": 3,
    "SUNPHARMA": 4,
    "LT": 4,
    "M&M": 3,
    "BHARTIARTL": 2,
    "RELIANCE": 3,
    "HDFCBANK": 2,
    "ICICIBANK": 1,
    "INFY": 1,
    "SBIN": 2,
    "HINDALCO": 2,
    "BAJFINANCE": 1,
}

# Symbols paused from new entries (universe preserved for Forensics & Instrument Lab)
PAUSED_SYMBOLS: Tuple[str, ...] = ()

# Per-symbol IST entry windows (overrides lane window when specified)
SYMBOL_ENTRY_WINDOWS: Dict[str, Tuple[int, int]] = {
    "LT": (930, 1300),
    "INFY": (930, 1330),
    "M&M": (1100, 1445),
    "BHARTIARTL": (930, 1200),
    "RELIANCE": (1100, 1445),
    "HDFCBANK": (1000, 1445),
    "ICICIBANK": (1000, 1400),
}

# Per-symbol orthogonal setup specialization (2-4 setups per lane)
SYMBOL_ALLOWED_SETUPS: Dict[str, Tuple[str, ...]] = {
    "CRUDEOIL":   ("ORB_SQUEEZE_BO", "SWEEP_VWAP_TRAP", "FAILED_BO_REV"),
    "NATGASMINI": ("ORB_SQUEEZE_BO", "SWEEP_VWAP_TRAP", "FAILED_BO_REV"),
    "SUNPHARMA":  ("ORB_PDHL_BO", "SWEEP_VWAP_TRAP", "EMA_PULLBACK"),
    "LT":         ("ORB_PDHL_BO", "SWEEP_VWAP_TRAP", "FAILED_BO_REV", "EMA_PULLBACK"),
    "INFY":       ("ORB_PDHL_BO", "SWEEP_VWAP_TRAP", "EMA_PULLBACK"),
    "M&M":        ("FAILED_BO_REV", "EMA_PULLBACK"),
    "RELIANCE":   ("ORB_PDHL_BO", "SWEEP_VWAP_TRAP", "FAILED_BO_REV", "EMA_PULLBACK"),
    "ICICIBANK":  ("SWEEP_VWAP_TRAP", "FAILED_BO_REV"),
    "HDFCBANK":   ("SWEEP_VWAP_TRAP", "FAILED_BO_REV", "EMA_PULLBACK"),
    "BHARTIARTL": ("ORB_PDHL_BO", "SWEEP_VWAP_TRAP"),
    "SBIN":       ("ORB_PDHL_BO", "SWEEP_VWAP_TRAP", "EMA_PULLBACK"),
    "HINDALCO":   ("ORB_PDHL_BO", "SWEEP_VWAP_TRAP", "EMA_PULLBACK"),
    "BAJFINANCE": ("ORB_PDHL_BO", "SWEEP_VWAP_TRAP", "EMA_PULLBACK"),
}

# =============================================================================
# 4. CATASTROPHIC STOP, DEAD-TRADE TIME-STOP & PURE R-MULTIPLE TRAIL DEFAULTS
# =============================================================================
DEAD_TRADE_MAX_PEAK_R = 0.50
DEAD_TRADE_MAX_BARS = 6
STAGNATION_BARS_SINCE_PEAK = 4
POST_RUNG2_TRAIL_TIGHT_MFE_R = 2.00
POST_RUNG2_TRAIL_TIGHT_R = 0.20
POST_RUNG2_TRAIL_ULTRA_MFE_R = 3.00
POST_RUNG2_TRAIL_ULTRA_TIGHT_R = 0.15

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
# 5. REFERENCE CAPITAL POOL (TELEMETRY ONLY — NO PNL LOCKS) & FRICTION TELEMETRY
# =============================================================================
ACCOUNT_CAPITAL_RS = 150_000.0
# Global fallback floor (per-lane min_opt_risk_pct takes precedence; hard-capped <= 4%)
MIN_OPT_RISK_PCT = 0.025
# Hard anti-fabrication cap: reject entry if FLOOR clamp inflates structural 1R above this ratio
MAX_1R_FLOOR_INFLATION_RATIO = 1.50
# Retail friction threshold (spread telemetry)
MAX_FRICTION_SPREAD_R = 0.20
# Fee-drag threshold in percent (0-100 scale, matching fee_drag_pct_1r telemetry)
MAX_FEE_DRAG_PCT_1R = 12.0
# Read-only shadow trigger threshold for EXIT_OFI_PROFIT_LOCK
OFI_PROFIT_LOCK_ARM_R = 0.90

# =============================================================================
# 6. MICROSTRUCTURE & ORTHOGONAL FILTER GOVERNANCE
# =============================================================================
# Rolling 13-bar Kaufman ER (telemetry only)
IGNITION_ER_WINDOW = 13

# Orderbook Flow Guard (5-tick rolling top3_flow_ratio EVAPORATING_BID; ratio lives per profile)
EVAP_BID_MIN_TICKS = 5

# Filter Governance: LIVE = enforce & log ghost; SHADOW = log tag without blocking; OFF = skip
MAX_PRE_ENTRY_IV_SPIKE_5M_PCT = 1.5
# Exhaustion, Entry-Logic & Microstructure Caps
MAX_ENTRY_OPT_DRIFT_5M_R = 0.50
MAX_ENTRY_ER_13 = 0.40
# Late-cycle ADX exhaustion shadow cap; profile adx_min=0.0 disables lagging low-ADX floor
MAX_ENTRY_ADX_EXHAUSTED = 25.0
MIN_ENTRY_OPT_OFI_Z = 0.0
MAX_ENTRY_BODY_RATIO_SHADOW = 0.50
EMA_PULLBACK_MAX_BODY_RATIO = 0.55
EMA_PULLBACK_MAX_RANGE_ATR = 1.35
NR_SQUEEZE_MAX_ER_13 = 0.30
SWEEP_TRAP_MAX_VWAP_ATR = 0.50
SPRD_TIGHT_SHADOW_100_PCT = 0.010
SPRD_TIGHT_SHADOW_150_PCT = 0.015

# MCX-Only Shadow Telemetry Thresholds (zero impact on NSE_STOCK or live fills)
MCX_BOOK_DEAD_BAND_MIN = 0.70
MCX_BOOK_DEAD_BAND_MAX = 1.30
MCX_SHADOW_IV_CRUSH_PP_TIERS: Tuple[float, ...] = (0.50, 1.00)
MCX_SHADOW_IV_CRUSH_PCT_TIERS: Tuple[float, ...] = (2.0, 3.0)
MCX_SHADOW_FLOW_OFI_Z = -1.50

FILTER_ACTION: Dict[str, str] = {
    "EVAPORATING_BID":         "LIVE",
    "EXHAUSTION_EXTENDED":     "SHADOW",
    "ER13_EXHAUSTED":          "SHADOW",
    "ADX_EXHAUSTED":           "SHADOW",
    "OI_QUADRANT_HOSTILE":     "SHADOW",
    "NO_1M_IGNITION":          "LIVE",
    "OPT_OFI_HOSTILE":         "SHADOW",
    "CLIMAX_BODY_BAR":         "SHADOW",
    "IV_SPIKE_PRE5M":          "SHADOW",
    "COUNTER_NIFTY_WEAK_RS":   "SHADOW",
    "SPRD_TIGHT_SHADOW":       "SHADOW",
    "MCX_BOOK_FLOW_DEAD_BAND": "SHADOW",
    "FEE_DRAG_HIGH":           "SHADOW",
}

FILTER_ACTION_BY_PROFILE: Dict[str, Dict[str, str]] = {
    "CRUDEOIL": {
        "EVAPORATING_BID": "LIVE",
        "EXHAUSTION_EXTENDED": "SHADOW",
        "ER13_EXHAUSTED": "SHADOW",
        "ADX_EXHAUSTED": "SHADOW",
        "OI_QUADRANT_HOSTILE": "SHADOW",
        "NO_1M_IGNITION": "LIVE",
        "OPT_OFI_HOSTILE": "SHADOW",
        "CLIMAX_BODY_BAR": "SHADOW",
        "IV_SPIKE_PRE5M": "SHADOW",
        "MCX_BOOK_FLOW_DEAD_BAND": "SHADOW",
        "FEE_DRAG_HIGH": "SHADOW",
    },
    "NATGASMINI": {
        "EVAPORATING_BID": "LIVE",
        "EXHAUSTION_EXTENDED": "SHADOW",
        "ER13_EXHAUSTED": "SHADOW",
        "ADX_EXHAUSTED": "SHADOW",
        "OI_QUADRANT_HOSTILE": "SHADOW",
        "NO_1M_IGNITION": "LIVE",
        "OPT_OFI_HOSTILE": "SHADOW",
        "CLIMAX_BODY_BAR": "SHADOW",
        "IV_SPIKE_PRE5M": "SHADOW",
        "MCX_BOOK_FLOW_DEAD_BAND": "SHADOW",
        "FEE_DRAG_HIGH": "SHADOW",
    },
    "NSE_STOCK": {
        "EVAPORATING_BID": "LIVE",
        "EXHAUSTION_EXTENDED": "SHADOW",
        "ER13_EXHAUSTED": "SHADOW",
        "ADX_EXHAUSTED": "SHADOW",
        "OI_QUADRANT_HOSTILE": "SHADOW",
        "NO_1M_IGNITION": "LIVE",
        "OPT_OFI_HOSTILE": "SHADOW",
        "CLIMAX_BODY_BAR": "SHADOW",
        "IV_SPIKE_PRE5M": "SHADOW",
        "MCX_BOOK_FLOW_DEAD_BAND": "OFF",
        "FEE_DRAG_HIGH": "SHADOW",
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
        "entry_end_hhmm": 2045,
        "eod_flatten_hhmm_summer": 2315,
        "eod_flatten_hhmm_winter": 2335,
        "min_dte_trading_days": 1,
        "signal_timeframe_min": 5,
        "allowed_setups": ("ORB_SQUEEZE_BO", "SWEEP_VWAP_TRAP", "FAILED_BO_REV"),
        "evaporating_bid_ratio": 0.35,
        "ema_fast": 9,
        "ema_slow": 21,
        "adx_min": 0.0,
        "adx_lunch_min": 0.0,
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
        "min_opt_risk_pct": 0.025,
        "max_opt_risk_pct": 0.12,
        "opt_stop_confirm_ticks": 1,
        "rung03_arm_r": 0.45,
        "rung03_floor_r": -0.35,
        "rung1_arm_r": 0.85,
        "rung1_floor_r": 0.35,
        "rung2_arm_r": 1.50,
        "rung2_floor_r": 1.15,
        "post_rung2_trail_r": 0.35,
        "rung3_target_r": 2.50,
        "extra_rungs": ((0.65, 0.25), (1.15, 0.70)),
        "capital_rs": 150_000.0,
        "max_lots_cap": 2,
        "max_concurrent": 1,
    },
    "NATGASMINI": {
        "lane": "MCX_NATGAS",
        "exchange": "MCX_FO",
        "entry_start_hhmm": 1330,
        "entry_end_hhmm": 2045,
        "eod_flatten_hhmm_summer": 2315,
        "eod_flatten_hhmm_winter": 2335,
        "min_dte_trading_days": 1,
        "signal_timeframe_min": 5,
        "allowed_setups": ("ORB_SQUEEZE_BO", "SWEEP_VWAP_TRAP", "FAILED_BO_REV"),
        "evaporating_bid_ratio": 0.35,
        "ema_fast": 9,
        "ema_slow": 21,
        "adx_min": 0.0,
        "adx_lunch_min": 0.0,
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
        "min_opt_risk_pct": 0.015,
        "max_opt_risk_pct": 0.14,
        "opt_stop_confirm_ticks": 1,
        "rung03_arm_r": 0.45,
        "rung03_floor_r": -0.35,
        "rung1_arm_r": 0.85,
        "rung1_floor_r": 0.35,
        "rung2_arm_r": 1.50,
        "rung2_floor_r": 1.00,
        "post_rung2_trail_r": 0.35,
        "rung3_target_r": 2.50,
        "extra_rungs": ((0.65, 0.25), (1.15, 0.70)),
        "capital_rs": 150_000.0,
        "max_lots_cap": 3,
        "max_concurrent": 1,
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
        "allowed_setups": ("ORB_PDHL_BO", "SWEEP_VWAP_TRAP", "EMA_PULLBACK"),
        "evaporating_bid_ratio": 0.40,
        "ema_fast": 9,
        "ema_slow": 21,
        "adx_min": 0.0,
        "adx_lunch_min": 0.0,
        "min_body_ratio": 0.25,
        "min_vol_ratio": 0.60,
        "min_premium": 5.0,
        "max_rel_spread": 0.05,
        "max_abs_spread": 10.00,
        "max_opt_ltt_age_sec": 60.0,
        "min_depth_lots_mult": 1,
        "min_day_vol_lots": 10,
        "delta_bounds": (0.28, 0.82),
        "sl_atr_mult": 1.20,
        "min_opt_risk_pct": 0.03,
        "max_opt_risk_pct": 0.14,
        "opt_stop_confirm_ticks": 1,
        "rung03_arm_r": 0.45,
        "rung03_floor_r": -0.35,
        "rung1_arm_r": 0.80,
        "rung1_floor_r": 0.30,
        "rung2_arm_r": 1.50,
        "rung2_floor_r": 1.15,
        "post_rung2_trail_r": 0.35,
        "rung3_target_r": 2.25,
        "extra_rungs": ((0.65, 0.25), (1.15, 0.70)),
        "capital_rs": 150_000.0,
        "max_lots_cap": 4,
        "max_concurrent": 6,
    },
}

# =============================================================================
# 8. SHADOW LAB (PILLAR B BLOCKED GHOSTS + PILLAR C EXIT VARIANTS)
# =============================================================================
SHADOW_GHOST_LAB_ENABLED = True

# Market-Native Reference Thresholds
NSE_RS_MIN_DIFF_PCT = 0.35
MCX_ASIA_RANGE_END_HHMM_SUMMER = 1700
MCX_ASIA_RANGE_END_HHMM_WINTER = 1730

# Pillar C: Pure R-Multiple Exit Variant Shadow Tests (read-only, max 8)
SHADOW_VARIANTS: Dict[str, Dict[str, object]] = {
    "V0_BASELINE": {"mode": "BASELINE"},
    "V1_CLASSIC_3RUNG": {
        "mode": "CLASSIC_3RUNG",
        "rung03_arm_r": 0.0,
        "post_rung2_trail_r": 0.0,
        "extra_rungs": (),
    },
    "V2_R_GEAR1_TRAIL": {
        "mode": "CLASSIC_3RUNG",
        "rung3_target_r": 3.50,
        "post_rung2_trail_r": 0.35,
        "extra_rungs": (),
    },
    "V3_R_TIGHT_TRAIL": {
        "mode": "CLASSIC_3RUNG",
        "rung3_target_r": 3.50,
        "post_rung2_trail_r": 0.25,
    },
    # Cost-aware mid-tier breakeven shield (+0.70R -> +0.20R covers fees + slippage)
    "V4_MID_BE_070": {
        "mode": "CLASSIC_3RUNG",
        "extra_rungs": ((0.70, 0.20),),
    },
    # Orthogonal non-ATR challenger: Pure Per-Lot INR Fixed-Step Trailing Ladder
    # (0% ATR, 0% R-multiples, 0% underlying SL — head-to-head vs live R-rungs)
    "V7_INR_STEP_LADDER": {
        "mode": "INR_STEP_LADDER",
        "ladders": {
            "CRUDEOIL": {
                "init_sl_inr": -1000.0,
                "steps": (
                    (500.0, -250.0),
                    (800.0, 300.0),
                    (1000.0, 500.0),
                    (1500.0, 1000.0),
                    (2000.0, 1750.0),
                ),
                "step_inc_inr": 400.0,
            },
            "NATGASMINI": {
                "init_sl_inr": -400.0,
                "steps": (
                    (250.0, -100.0),
                    (400.0, 150.0),
                    (600.0, 350.0),
                    (900.0, 650.0),
                ),
                "step_inc_inr": 200.0,
            },
            "NSE_STOCK": {
                "init_sl_inr": -850.0,
                "steps": (
                    (450.0, -200.0),
                    (700.0, 250.0),
                    (1000.0, 550.0),
                    (1400.0, 1000.0),
                ),
                "step_inc_inr": 350.0,
            },
        },
    },
    # Unconfounded V5.1 R-ladder shadow hypotheses (do not alter live profiles)
    "V8_R045_SHIELD": {
        "mode": "CLASSIC_3RUNG",
        "rung03_arm_r": 0.45,
        "rung03_floor_r": -0.35,
    },
    "V9_BRIDGE_115": {
        "mode": "CLASSIC_3RUNG",
        "extra_rungs": ((0.65, 0.25), (1.15, 0.70)),
    },
}

# =============================================================================
# 9. V5.1 PER-SYMBOL OVERLAY & PARALLEL FROZEN-SHADOW MICRO PROFILES
# =============================================================================
# Per-instrument R-rung specialization (calibrated to empirical MFE distribution, lot size & fee drag).
# Runners (SUNPHARMA, LT) trail uncapped with progressive profit capture (0.30R -> 0.20R >=2R -> 0.15R >=3R).
SYMBOL_PROFILES: Dict[str, Dict[str, object]] = {
    "SUNPHARMA": {
        "rung1_arm_r": 0.90,
        "rung1_floor_r": 0.45,
        "rung2_arm_r": 1.50,
        "rung2_floor_r": 1.15,
        "post_rung2_trail_r": 0.30,
        "rung3_target_r": 0.0,
        "extra_rungs": ((0.65, 0.25), (1.15, 0.70)),
    },
    "LT": {
        "rung1_arm_r": 0.90,
        "rung1_floor_r": 0.45,
        "rung2_arm_r": 1.50,
        "rung2_floor_r": 1.15,
        "post_rung2_trail_r": 0.30,
        "rung3_target_r": 0.0,
        "extra_rungs": ((0.65, 0.25), (1.15, 0.70)),
    },
    "RELIANCE": {
        "rung1_arm_r": 0.80,
        "rung1_floor_r": 0.35,
        "rung2_arm_r": 1.45,
        "rung2_floor_r": 1.10,
        "post_rung2_trail_r": 0.30,
        "rung3_target_r": 2.50,
        "extra_rungs": ((0.65, 0.25), (1.15, 0.70)),
    },
    "M&M": {
        "rung1_arm_r": 0.80,
        "rung1_floor_r": 0.35,
        "rung2_arm_r": 1.40,
        "rung2_floor_r": 1.05,
        "post_rung2_trail_r": 0.25,
        "rung3_target_r": 2.05,
        "extra_rungs": ((0.65, 0.25), (1.15, 0.70)),
    },
    "BHARTIARTL": {
        "rung1_arm_r": 0.80,
        "rung1_floor_r": 0.35,
        "rung2_arm_r": 1.35,
        "rung2_floor_r": 1.00,
        "post_rung2_trail_r": 0.25,
        "rung3_target_r": 2.10,
        "extra_rungs": ((0.60, 0.25), (1.15, 0.70)),
    },
    "INFY": {
        "rung1_arm_r": 0.80,
        "rung1_floor_r": 0.40,
        "rung2_arm_r": 1.35,
        "rung2_floor_r": 1.05,
        "post_rung2_trail_r": 0.25,
        "rung3_target_r": 1.90,
        "extra_rungs": ((0.60, 0.28), (1.15, 0.70)),
    },
    "HDFCBANK": {
        "rung1_arm_r": 0.75,
        "rung1_floor_r": 0.35,
        "rung2_arm_r": 1.25,
        "rung2_floor_r": 0.95,
        "post_rung2_trail_r": 0.25,
        "rung3_target_r": 1.80,
        "extra_rungs": ((0.55, 0.22), (1.00, 0.60)),
    },
    "ICICIBANK": {
        "rung1_arm_r": 0.75,
        "rung1_floor_r": 0.35,
        "rung2_arm_r": 1.15,
        "rung2_floor_r": 0.85,
        "post_rung2_trail_r": 0.20,
        "rung3_target_r": 1.50,
        "extra_rungs": ((0.55, 0.25),),
    },
    "SBIN": {
        "rung1_arm_r": 0.80,
        "rung1_floor_r": 0.35,
        "rung2_arm_r": 1.45,
        "rung2_floor_r": 1.10,
        "post_rung2_trail_r": 0.30,
        "rung3_target_r": 2.25,
        "extra_rungs": ((0.65, 0.25), (1.15, 0.70)),
    },
    "HINDALCO": {
        "rung1_arm_r": 0.80,
        "rung1_floor_r": 0.35,
        "rung2_arm_r": 1.45,
        "rung2_floor_r": 1.10,
        "post_rung2_trail_r": 0.30,
        "rung3_target_r": 2.25,
        "extra_rungs": ((0.65, 0.25), (1.15, 0.70)),
    },
    "BAJFINANCE": {
        "rung1_arm_r": 0.80,
        "rung1_floor_r": 0.35,
        "rung2_arm_r": 1.45,
        "rung2_floor_r": 1.10,
        "post_rung2_trail_r": 0.30,
        "rung3_target_r": 2.50,
        "extra_rungs": ((0.65, 0.25), (1.15, 0.70)),
    },
}

# Toggle parallel frozen-shadow evaluation of strategy/micro_engine.py (never places orders)
MICRO_SHADOW_ENABLED = True

# Explicit numeric frozen-shadow hypotheses across ALL 10 instruments.
# Both cartridges run on every symbol so Phase 3 tests them unbiased out-of-sample.
_BOTH_MICRO_CARTRIDGES: Tuple[str, ...] = (
    "MICRO_LEVEL_IGNITION",
    "MICRO_SWEEP_REVERSAL",
)

MICRO_SYMBOL_PROFILES: Dict[str, Dict[str, object]] = {
    "CRUDEOIL": {
        "entry_window": (1600, 2045),
        "min_opt_ofi_z": 0.45,
        "max_opt_drift_5m_r": 0.50,
        "evap_ratio": 0.35,
        "dead_trade_sec": 240,
        "max_fee_drag_pct_1r": 10.0,
        "ofi_profit_lock_arm_r": 0.90,
        "allowed_micro_setups": _BOTH_MICRO_CARTRIDGES,
    },
    "NATGASMINI": {
        "entry_window": (1600, 2030),
        "min_opt_ofi_z": 0.45,
        "max_opt_drift_5m_r": 0.50,
        "evap_ratio": 0.35,
        "dead_trade_sec": 180,
        "max_fee_drag_pct_1r": 12.0,
        "ofi_profit_lock_arm_r": 0.90,
        "allowed_micro_setups": _BOTH_MICRO_CARTRIDGES,
    },
    "SUNPHARMA": {
        "entry_window": (930, 1300),
        "min_opt_ofi_z": 0.45,
        "max_opt_drift_5m_r": 0.50,
        "evap_ratio": 0.40,
        "dead_trade_sec": 240,
        "max_fee_drag_pct_1r": 12.0,
        "ofi_profit_lock_arm_r": 0.90,
        "allowed_micro_setups": _BOTH_MICRO_CARTRIDGES,
    },
    "LT": {
        "entry_window": (930, 1300),
        "min_opt_ofi_z": 0.45,
        "max_opt_drift_5m_r": 0.50,
        "evap_ratio": 0.40,
        "dead_trade_sec": 240,
        "max_fee_drag_pct_1r": 12.0,
        "ofi_profit_lock_arm_r": 0.90,
        "allowed_micro_setups": _BOTH_MICRO_CARTRIDGES,
    },
    "RELIANCE": {
        "entry_window": (1100, 1445),
        "min_opt_ofi_z": 0.45,
        "max_opt_drift_5m_r": 0.50,
        "evap_ratio": 0.40,
        "dead_trade_sec": 240,
        "max_fee_drag_pct_1r": 12.0,
        "ofi_profit_lock_arm_r": 0.90,
        "allowed_micro_setups": _BOTH_MICRO_CARTRIDGES,
    },
    "INFY": {
        "entry_window": (1030, 1300),
        "min_opt_ofi_z": 0.45,
        "max_opt_drift_5m_r": 0.45,
        "evap_ratio": 0.40,
        "dead_trade_sec": 240,
        "max_fee_drag_pct_1r": 12.0,
        "ofi_profit_lock_arm_r": 0.65,
        "allowed_micro_setups": _BOTH_MICRO_CARTRIDGES,
    },
    "M&M": {
        "entry_window": (1030, 1430),
        "min_opt_ofi_z": 0.45,
        "max_opt_drift_5m_r": 0.50,
        "evap_ratio": 0.45,
        "dead_trade_sec": 240,
        "max_fee_drag_pct_1r": 12.0,
        "ofi_profit_lock_arm_r": 0.90,
        "allowed_micro_setups": _BOTH_MICRO_CARTRIDGES,
    },
    "ICICIBANK": {
        "entry_window": (1130, 1300),
        "min_opt_ofi_z": 0.45,
        "max_opt_drift_5m_r": 0.50,
        "evap_ratio": 0.40,
        "dead_trade_sec": 180,
        "max_fee_drag_pct_1r": 12.0,
        "ofi_profit_lock_arm_r": 0.90,
        "allowed_micro_setups": _BOTH_MICRO_CARTRIDGES,
    },
    "HDFCBANK": {
        "entry_window": (1000, 1255),
        "min_opt_ofi_z": 0.45,
        "max_opt_drift_5m_r": 0.50,
        "evap_ratio": 0.45,
        "dead_trade_sec": 180,
        "max_fee_drag_pct_1r": 12.0,
        "ofi_profit_lock_arm_r": 0.90,
        "allowed_micro_setups": _BOTH_MICRO_CARTRIDGES,
    },
    "BHARTIARTL": {
        "entry_window": (930, 1200),
        "min_opt_ofi_z": 0.45,
        "max_opt_drift_5m_r": 0.50,
        "evap_ratio": 0.40,
        "dead_trade_sec": 180,
        "max_fee_drag_pct_1r": 12.0,
        "ofi_profit_lock_arm_r": 0.90,
        "allowed_micro_setups": _BOTH_MICRO_CARTRIDGES,
    },
    "SBIN": {
        "entry_window": (930, 1430),
        "min_opt_ofi_z": 0.45,
        "max_opt_drift_5m_r": 0.50,
        "evap_ratio": 0.40,
        "dead_trade_sec": 240,
        "max_fee_drag_pct_1r": 12.0,
        "ofi_profit_lock_arm_r": 0.90,
        "allowed_micro_setups": _BOTH_MICRO_CARTRIDGES,
    },
    "HINDALCO": {
        "entry_window": (930, 1430),
        "min_opt_ofi_z": 0.45,
        "max_opt_drift_5m_r": 0.50,
        "evap_ratio": 0.40,
        "dead_trade_sec": 240,
        "max_fee_drag_pct_1r": 12.0,
        "ofi_profit_lock_arm_r": 0.90,
        "allowed_micro_setups": _BOTH_MICRO_CARTRIDGES,
    },
    "BAJFINANCE": {
        "entry_window": (930, 1430),
        "min_opt_ofi_z": 0.45,
        "max_opt_drift_5m_r": 0.50,
        "evap_ratio": 0.40,
        "dead_trade_sec": 240,
        "max_fee_drag_pct_1r": 12.0,
        "ofi_profit_lock_arm_r": 0.90,
        "allowed_micro_setups": _BOTH_MICRO_CARTRIDGES,
    },
}
