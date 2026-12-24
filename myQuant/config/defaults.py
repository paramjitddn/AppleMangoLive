"""
defaults.py - Single Source of Truth for All Configuration Defaults

This file contains all default values used by both GUI and non-GUI components.
Any changes to defaults should be made here only.
"""

import os
from pathlib import Path
from typing import Dict, Any
from copy import deepcopy

BROKER_CREDENTIAL_ENV_NAMES = {
    "api_key": "API_KEY",
    "client_code": "CLIENT_ID",
    "pin": "PASSWORD",
    "totp_secret": "SMARTAPI_TOTP_SECRET",
}


_configured_data_dir = os.environ.get("MYQUANT_DATA_DIR", "").strip()
if _configured_data_dir:
    RUNTIME_DATA_DIR = Path(_configured_data_dir).expanduser()
elif os.name == "nt":
    RUNTIME_DATA_DIR = Path.home() / "Desktop" / "BotResults"
else:
    RUNTIME_DATA_DIR = Path.home() / ".myQuant"

_LEGACY_SHARED_TRADING_ENV_PATH = (
    Path(r"C:\Users\user\projects\angelalgo\.env.trading")
    if os.name == "nt"
    else Path.home() / ".myQuant" / ".env.trading"
)
TRADING_ENV_PATH = os.environ.get(
    "MYQUANT_TRADING_ENV_PATH",
    os.environ.get("ANGELALGO_ENV_PATH", str(_LEGACY_SHARED_TRADING_ENV_PATH)),
)


def _read_dotenv_values(path: str) -> Dict[str, str] | None:
    """Read one dotenv file when python-dotenv is available.

    Returning ``None`` distinguishes an unavailable optional dependency from
    an existing file that simply contains no usable credential values. The
    caller then falls back to process environment variables without emitting
    warnings during paper or file startup.
    """
    try:
        from dotenv import dotenv_values
    except ImportError:
        return None

    values = dotenv_values(path)
    return {
        str(key): str(value)
        for key, value in values.items()
        if value is not None
    }


def load_live_trading_credentials() -> Dict[str, str]:
    """Load broker credentials lazily for a broker connection.

    The central trading dotenv file is authoritative when present. If it is
    unavailable, a project-local ``myQuant/.env`` is attempted. If the
    optional ``python-dotenv`` package or either file is unavailable, values
    come from the process environment. No credential values are loaded while
    importing this module or building paper/file configurations.
    """
    local_env_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env")
    selected_path = (
        TRADING_ENV_PATH
        if os.path.isfile(TRADING_ENV_PATH)
        else local_env_path
        if os.path.isfile(local_env_path)
        else None
    )

    file_values: Dict[str, str] = {}
    if selected_path is not None:
        loaded_values = _read_dotenv_values(selected_path)
        if loaded_values is not None:
            file_values = loaded_values

    return {
        field: (
            file_values.get(environment_name, "").strip()
            or os.environ.get(environment_name, "").strip()
        )
        for field, environment_name in BROKER_CREDENTIAL_ENV_NAMES.items()
    }

# Single Source of Truth for profile-independent defaults.
MIN_ENTRY_HEALTHY_TICKS = 10
MAX_CONSECUTIVE_DUPLICATE_EXCHANGE_TIMESTAMPS = 5

COMMON_CONFIG: Dict[str, Any] = {
    # Narrow execution scope. These limits are policy ceilings, not target rates.
    # Longer windows conservatively aggregate all writes until broker confirmation.
    "broker_policy": {
        "broker": "ANGEL_ONE",
        "underlying": "NIFTY",
        "product_type": "INTRADAY",
        "validity": "DAY",
        "write_limits": {"per_second": 9, "per_minute": 500, "per_hour": 1000},
    },
    "runtime": {
        "engine_clock_interval_seconds": 0.1,
    },
    "feed_health": {
        "min_consecutive_healthy_ticks_before_entry": (
            MIN_ENTRY_HEALTHY_TICKS
        ),
        "max_consecutive_duplicate_exchange_timestamps": (
            MAX_CONSECUTIVE_DUPLICATE_EXCHANGE_TIMESTAMPS
        ),
        "max_price_staleness_sec_entry": 30.0,
        "max_price_staleness_sec_monitor": 60.0,
        "live_bid_max_age_sec": 2.0,  # Provisional age limit for the broker bid used by live risk.
        "max_clock_delta_sec": 3.0,
        "max_price_jump_fraction": 0.30,
        "max_contract_snapshot_age_sec": 86400.0,
        "require_monotonic_exchange_timestamp": True,
        "open_position_untrusted_price_critical_sec": 60.0,
        "margin_refresh_interval_sec": 30.0,
        "max_margin_staleness_sec": 60.0,
        "reconciliation_interval_sec": 30.0,
        "max_reconciliation_staleness_sec": 60.0,
    },
    # ------------------------------------------------------------------
    # TP2 Recovery State Tracker Removed
    # ------------------------------------------------------------------
    # Future-entry TP2 recovery sizing is intentionally not part of EPE.
    # Any future recovery sizing must be implemented as a separate explicit
    # sizing module, not as an overlay hidden inside empirical entry permission.
    "empirical_entry_permission": {
        "enabled": True,
        "engine_version": "csv_live_v1",

        # Ownership contract:
        # - Baseline strategy owns entry permission.
        # - EntryRules classify positive baseline subsets; they do not gate or size.
        # - AvoidRules independently veto baseline candidates.
        # - Future ManageRules will own sizing and exit treatment.
        "entry_rules_mode": "CLASSIFY_ONLY",  # CLASSIFY_ONLY / ALLOW_LIST

        # Single source of truth for positive entry classifications.
        # CSV is loaded and validated only when enabled=True.
        "rules_csv_path": (
            "myQuant/config/empirical_entry_rules/"
            "EntryRules.csv"
        ),

        # Separate CSV-backed avoid/veto overlay. In CLASSIFY_ONLY mode this is
        # evaluated for every baseline BUY candidate, whether or not an EntryRule
        # classification matched.
        "avoid_rules_enabled": True,
        "avoid_rules_csv_path": (
            "myQuant/config/empirical_entry_rules/"
            "AvoidRules.csv"
        ),

        # APPLE v1. Same measurement thresholds for the frozen runtime and
        # offline study and opt-in FILE_PAPER protection. Streams only observe.
        "apple_observation": {
            "apple_target": "ENTRY_APPLE_EMA000_0025_RH00_02",
            "apple_green_split": 5,
            "apple_activity_max_paise": 20,
            "apple_gap_max": 0.0125,
            "apple_efficiency_max_bps": 750,
            "apple_votes_required": 2,
            "apple_anchor_gap_seconds": 2,
            "apple_recovery_gap_seconds": 5,
        },

        # Observational research filters. These are evaluated and recorded on
        # entry decisions, but never block, resize, or otherwise alter a trade.
        # Keep this separate from EntryRules/AvoidRules so a research threshold
        # cannot accidentally become executable permission logic.
        "shadow_filters": {
            "momentum_lt_minus_10": {
                "enabled": True,
                "feature": "momentum_delta_last3",
                "operator": "LT",
                "threshold": -10.0,
                "label": "MOMENTUM_LT_MINUS10",
            },
        },

        # Fail-fast config and CSV validation. In CLASSIFY_ONLY mode, optional
        # EntryRules dimensions do not pause baseline scanning; missing optional
        # values simply prevent that classification row from matching. Canonical
        # ATR-slope and signed-EMA telemetry remain mandatory system inputs.
        "strict_feature_validation": True,
        "require_unique_priorities": True,
        # Reject overlapping rules and overlapping first-entry conditions.
        # Independent additive parents must be disjoint in the CSV ranges.
        "fail_on_rule_overlap": True,
        "fail_on_first_entry_overlap": True,

        # Legacy ALLOW_LIST-only no-match policy. Ignored in CLASSIFY_ONLY mode,
        # where no EntryRule match is allowed as BASELINE_UNCLASSIFIED.
        "default_unmatched_action": "BLOCK",  # BLOCK / PROBE

        # first_entry_ignore_time_space still controls classification matching.
        # first_entry_max_lots is retained for legacy ALLOW_LIST mode only and is
        # ignored in CLASSIFY_ONLY mode; the executable first-trade cap is
        # risk.first_trade_lots below.
        "first_entry_ignore_time_space": True,
        "first_entry_max_lots": 2,

        # Expiry handling. Current classification rows use expiry_mode=ANY.
        "expiry_day_awareness_enabled": True,
        "expiry_day_type": "NON_EXPIRY",  # NON_EXPIRY / EXPIRY / UNKNOWN
    },

    "logging": {
        # Simplified logging - console only (Excel captures all important data)
        "logfile": "console_only.log",  # Dummy value for compatibility
        "log_file": "console_only.log",  # Legacy alias
        "log_progress": False,
        "max_signal_reasons": 5,
        "log_to_file": False,  # Console-only by default; opt in to file logging explicitly
        "console_output": True,  # Keep console for development
        "verbosity": "INFO",
        "tick_log_interval": 2500,
        "max_file_size": 0,  # Not used
        "backup_count": 0,   # Not used
        "log_level_overrides": {},
        "json_event_log": False,  # Disabled
        "json_event_file": "not_used.jsonl",  # Dummy value
        # Async logging configuration (Phase 1: measurement, Phase 3: implementation)
        "async_mode": False,  # Enable async logging after evidence supports it
        "async_queue_maxsize": 10000,  # Fail-first threshold for queue overflow
        "measure_logging_overhead": True,  # Enable detailed logging measurement
        "bsl_precursor_audit_enabled": False,  # Emit entry/exit audit logs for BSL precursor sizing
        # Keep repeated avoid denials auditable without writing the same
        # decision snapshot on every tick.
        "avoid_rule_block_log_dedupe_seconds": 30.0,
    },
    "debug": {
        # Environment-aware error handling configuration
        "environment": "DEVELOPMENT",  # DEVELOPMENT, TESTING, PRODUCTION
        "log_all_errors": True,
        "suppress_low_severity": False,
        "suppress_medium_severity": False,
        "performance_mode": False,
        "max_errors_per_minute": 1000,
        "detailed_green_tick_logging": False,
        "detailed_signal_logging": True,
        "enable_error_classification": True,
        "halt_on_critical_errors": True
    },
    # Production-optimized debug configuration (use via GUI toggle or config override)
    "debug_production": {
        "environment": "PRODUCTION",
        "log_all_errors": False,
        "suppress_low_severity": True,
        "suppress_medium_severity": True,
        "performance_mode": True,
        "max_errors_per_minute": 10,
        "detailed_green_tick_logging": False,
        "detailed_signal_logging": False,
        "enable_error_classification": True,
        "halt_on_critical_errors": True
    },
    "strategy": {
        "strategy_version": 1,
        "use_ema_crossover": True,
        "use_macd": False,
        "use_vwap": False,
        "use_rsi_filter": False,
        "use_htf_trend": False,
        "use_bollinger_bands": False,
        "use_stochastic": False,
        "use_atr": True,
        "use_consecutive_green": True,
        "fast_ema": 12,
        "slow_ema": 28,
        "macd_fast": 12,
        "macd_slow": 26,
        "macd_signal": 9,
        "rsi_length": 14,
        "rsi_overbought": 70,
        "rsi_oversold": 30,
        "htf_period": 40,
        "consecutive_green_bars": 3,
        "atr_len": 14,
        "indicator_update_mode": "tick",
        "min_warmup_ticks": 50,  # Minimum ticks before trading starts (Phase 0)
        # Add noise filter parameters
        "noise_filter_enabled": False,  # DISABLED - Count all price movements as green/red ticks
        "noise_filter_percentage": 0.0001,  # LEGACY FRACTION: 0.01%; see PERCENTAGE_UNITS.md
        "noise_filter_min_ticks": 1.0,      # Minimum number of ticks to consider
        # nan/recovery thresholds (kept here for future use)
        "nan_streak_threshold": 7,
        "nan_recovery_threshold": 3,
        # Control Base SL feature - dynamic green tick requirements after base SL exits
        "Enable_control_base_sl_green_ticks": False,      # Enable dynamic entry control after base SL
        "control_base_sl_green_ticks": 5,      # Required green ticks after base SL (normal uses consecutive_green_bars)

    },
     "risk": {
        "max_positions_per_day": 500,
        "base_sl_enabled": True,
        "base_sl_points": 12.0,
        "bsl_arming_mode": "IMMEDIATE",  # DELAYED applies only to the initial fixed BSL.
        "bsl_arming_distance_points": 6.0,
        "tp_points": [2.0, 5.0],
        "active_tp_level": 2,
        "tp_percents": [0.50, 0.50 ],  # LEGACY FRACTIONS: 50% / 50%; see PERCENTAGE_UNITS.md
        "cascading_cts_enabled": True,
        "cts_timers_seconds": [75, 75],
        "cts_soft_threshold_points": 2.0,  # Early adverse warning (2 points)
        "cts_hard_threshold_points": 3.0,  # Severe adverse confirmation (3 points)

        # Early handling for positions that have not reached TP1.  The
        # policy is intentionally selective: the entry ATR class is only a
        # risk modifier, while the actual action also requires live time,
        # price-progress and ATR deterioration evidence.
        "early_failure_management_enabled": True,
        # execute=False implicitly means shadow mode: the rule continues
        # through evaluation, state persistence and logging, but no early-
        # failure signal is sent to the execution layer.
        "early_failure_execute": False,
        "early_failure_stage1_seconds": 45.0,
        "early_failure_stage2_seconds": 60.0,
        "early_failure_reduce_fraction": 0.50,
        "early_failure_stagnation_lookback_seconds": 10.0,
        "early_failure_stagnation_tolerance_points": 0.05,
        "early_failure_reduce_velocearly_failureity_threshold": -15.0,
        "early_failure_exit_velocity_threshold": -30.0,
        "early_failure_stage1_exit_r": -0.25,
        "early_failure_stage2_exit_r": -0.35,
        "early_failure_atr_filter_enabled": True,
        "early_failure_atr_pct_change_min": -15.0,
        "early_failure_atr_pct_change_max": 0.0,
        "early_failure_atr_require_negative_entry_rule": True,
        # Late no-TP1 safeguard.  This is deliberately a partial reduction:
        # it only applies to a negative entry rule when live momentum is
        # negative, live ATR slope is weakening, and price movement is low
        # energy.  The remaining quantity stays eligible for TP1/TP2.
        "early_failure_late_selective_enabled": True,
        "early_failure_late_selective_min_seconds": 60.0,
        "early_failure_late_selective_max_seconds": 75.0,
        "early_failure_late_selective_momentum_delta_max": 0.0,
        "early_failure_late_selective_atr_slope_max": -0.025,
        "early_failure_late_selective_low_energy_velocity_min": -15.0,
        "early_failure_late_selective_require_negative_entry_rule": True,
        "early_failure_late_selective_reduce_fraction": 0.50,
        "early_failure_log_state": True,

        # CTS-H trigger replay / enriched logging.
        # This does not change exit behavior; it records whether trades recover
        # after touching the hard adverse threshold.
        "cts_h_replay_logging_enabled": True,
        "cts_h_replay_trigger_points": 3.0,

        # TP2 adverse ratchet: current-trade protection rule.
        # Workflow:
        #   previous completed setup hit TP2 -> current trade is ratchet-eligible
        #   selected profile adverse >= trigger_points for min_trigger_duration_sec -> ratchet armed
        #   selected profile adverse >= cap_points after arming -> exit current trade as "Ratchet"
        #
        # Compression/ATR does NOT block Ratchet. It only selects one of a few
        # transparent threshold profiles. Score profiles by net points first.
        "tp2_adverse_ratchet_enabled": False,

        # Base / NORMAL profile.
        "tp2_adverse_ratchet_trigger_points": 3.0,
        "tp2_adverse_ratchet_cap_points": 4.5,
        "tp2_adverse_ratchet_min_trigger_duration_sec": 10.0,

        # EMA-gap-slope hierarchy. This is the primary active profile driver.
        # Test A: TRENDING_DOWN 1.5 / 2.5 / 5 sec; NORMAL_UP disabled.
        # Test B: set trending_down to 2.0 / 3.0 / 5 sec if Test A overcuts recoveries.
        "tp2_ratchet_trending_down_profile_enabled": True,
        # DOWN is the confirmed dangerous universe.
        # FLAT is weaker than UP but must not be treated identically to DOWN.
        "tp2_ratchet_trending_down_include_flat": False,
        "tp2_ratchet_trending_down_require_atr_expanding": False,
        "tp2_ratchet_trending_down_trigger_points": 2.0,
        "tp2_ratchet_trending_down_cap_points": 3.0,
        "tp2_ratchet_trending_down_min_duration_sec": 5.0,

        # EMA-gap UP/STRONG_UP was point-positive and had no Ratchets in the
        # tested prior-TP2 universe. Default: do not interfere.
        "tp2_ratchet_normal_up_profile_enabled": True,
        "tp2_ratchet_normal_up_ratchet_enabled": False,
        "tp2_ratchet_normal_up_trigger_points": 3.5,
        "tp2_ratchet_normal_up_cap_points": 5.0,
        "tp2_ratchet_normal_up_min_duration_sec": 10.0,

        # STATIC = always use base thresholds.
        # COMPRESSION_AWARE = compression danger tightens, high volatility widens.
        "tp2_adverse_ratchet_profile_mode": "EMA_SLOPE_AWARE",

        # Empirical rule:
        #   EMA-gap UP / STRONG_UP = NORMAL_UP = do not interfere.
        #
        # Therefore the ratchet profile must be selected at entry and preserved
        # for the life of the trade. Do not allow tick-level refresh to convert
        # NORMAL_UP into TRENDING_DOWN after entry.
        "tp2_ratchet_dynamic_refresh_enabled": False,
        "tp2_ratchet_lock_profile_after_candidate": True,

        # Compression-danger profile: lower ATR + contracting ATR + tightening EMA gap.
        # compression_last2 is optional; when available it can also select this profile.
        "tp2_ratchet_compression_profile_enabled": True,
        "tp2_ratchet_compression_profile_active": False,
        "tp2_ratchet_compression_atr_max": 0.50,
        "tp2_ratchet_compression_require_atr_contracting": True,
        "tp2_ratchet_compression_require_ema_gap_tightening": True,
        "tp2_ratchet_compression_atr_slope_max": -0.01,
        "tp2_ratchet_compression_ema_gap_slope_max": -0.02,
        "tp2_ratchet_compression_use_last2": True,
        "tp2_ratchet_compression_last2_min": 1,
        "tp2_ratchet_compression_trigger_points": 2.5,
        "tp2_ratchet_compression_cap_points": 4.0,
        "tp2_ratchet_compression_min_duration_sec": 5.0,

        # High-volatility profile: wider cap to avoid cutting normal volatile pullbacks.
        "tp2_ratchet_high_vol_profile_enabled": True,
        "tp2_ratchet_high_vol_atr_min": 0.70,
        "tp2_ratchet_high_vol_require_atr_expanding": True,
        "tp2_ratchet_high_vol_atr_slope_min": 0.01,
        "tp2_ratchet_high_vol_trigger_points": 3.5,
        "tp2_ratchet_high_vol_cap_points": 5.0,
        "tp2_ratchet_high_vol_min_duration_sec": 5.0,
        
        # --- ASL (Adaptive Stop Loss) Ratchet Settings ---
        # TP1 pays the first leg and moves the remaining risk to entry. This
        # prevents a CTS1/CTS2 exit from giving back the whole initial risk
        # after the trade has already proved itself.
        "asl_ratchet_enabled": True,
        "asl_tp1_risk_reduction_pct": 100.0,  # Move the remaining stop to breakeven at TP1
        "asl_tp2_breakeven_buffer": 0.5,     # Points above entry to secure at TP2 (covers brokerage/STT)
        
        "use_trail_stop": True,
        "trail_activation_points": 3.0,
        "trail_distance_points": 8.0,
        "risk_per_trade_percent": 10.0,  # 0 disables the extra per-trade sizing cap.
        "daily_loss_limit_percent": 5.0,  # Percentage of available capital at session start.
        # Safety baseline: the first entry of each trading date is always
        # limited to two lots, independent of entry-rule classification.
        "first_trade_lots": 2,
        # Opt in before freezing a session. Paper dummy capital remains the
        # ordinary risk basis. Only A may spend the extra simulated cash.
        "zone_sizing": {
            "enabled": False,
            "special_reserve": 0.0,  # INR, cash only. Never a daily allowance.
            "zone_c_fraction": 0.50,
            # Live funds already include reserve money. With a nonzero
            # reserve, require a separate explicit ordinary INR ceiling.
            "live_ordinary_capital": 0.0,
            "priority_rules": [
                "ENTRY_R146_SLP020_040_G03",
                "ENTRY_P_M10_30_SH35_110_E40_75_VN200_N70_RH14P_A40_150",
            ],
            "reduced_rules": [
                "ENTRY_CWPR_C_R92_SLP000_005_ATR015_020_MGGE000_SP300_EMAGE225",
            ],
            "reserve_points": 1.0,  # Budget only. Leave the actual stop alone.
            "apple_window_seconds": 75,
            "apple_move_atr_max": 5.0,
            "apple_efficiency_min": 0.16,
            # Independent paper diagnostics. Does not enable three-zone sizing.
            "f32_observation": {
                "enabled":True,  # Enable F32 observation for research and diagnostics
                "priority_candidates": [
                    "ENTRY_P_M10_30_SH35_110_E40_75_VN200_N70_RH025_5_A40_150",
                    "ENTRY_A55_POS_000_001_EMA005_010_ATR030_040_SH50_100",
                ],
                "efficiency_below": 0.125, "offsets": (12, 11, 10, 9, 8),
                "period": 30, "minimum_hits": 3, "max_gap": 5,
                "changes": 10, "min_up": 4, "min_atr_ratio": 1.0,
                "weak_veto_count": 5, "weak_drift_max": 0.0,
            },
        },
        # Angel One NSE intraday options. Percentage points (0.15 means 0.15%).
        # One frozen schedule per run, including historical replays. See PERCENTAGE_UNITS.md.
        "commission_percent": 0.00,
        "commission_per_trade": 20.0,  # INR per executed order, including split fills.
        "tick_size": 0.05,
        "stt_percent": 0.15,  # SELL premium, from 1 April 2026.
        "stamp_duty_percent": 0.003,  # BUY premium.
        "exchange_charges_percent": 0.0355299,
        "sebi_charges_percent": 0.0001,
        "ipft_percent": 0.0000001,
        "gst_percent": 18.0,
        # Price-Above-Exit Filter (prevents re-entry after Base SL or Trailing Stop until price recovers)
        "price_above_exit_filter_enabled": False,  # Enable filter
        "price_buffer_points": 4.0,              # Points above exit price required
        "filter_duration_seconds": 600,          # Filter expires after this duration (3 min)
        "price_above_exit_use_price_condition": False,
        "price_above_exit_use_time_condition": False,
        "price_above_exit_release_mode": "any",
        
        # ------------------------------------------------------------------
        # Modular trigger pattern system
        # Shared history remains common; each module owns its own pattern list.
        # ------------------------------------------------------------------
        "trigger_pattern_families": {
            "failure_family": ["CTS1", "CTS1-S", "CTS1-H", "CTS2", "CTS2-S", "CTS2-H", "BSL", "TSL"],
            "cts_plain_family": ["CTS1", "CTS2"],
            "ctsl_soft_family": ["CTS1-S", "CTS2-S"],
            "ctsl_hard_family": ["CTS1-H", "CTS2-H"],
            "adverse_family": ["CTS1-S", "CTS1-H", "CTS2-S", "CTS2-H", "BSL"],
            "severe_family": ["CTS1-H", "CTS2-H", "BSL"],
            "bsl_family": ["BSL"],
            "tp_family": ["TP1", "TP2", "TP3"],
            "tp2_exhaustion_family": ["TP2", "BSL", "CTS1-H", "CTS2-H"]
        },

        # BSL trigger patterns
        # Level 1 = >= 2 of 3 in failure_family
        # Level 2 = >= 3 of 4 in failure_family
        "bsl_trigger_patterns": [
            {
                "enabled": False,
                "label": "FAILURE_CLUSTER_2_OF_3",
                "pattern_type": "count_in_window",
                "family": "failure_family",
                "lookback": 3,
                "threshold": 2,
                "level": 1,
                "priority": 100
            },
            {
                "enabled": False,
                "label": "FAILURE_CLUSTER_3_OF_4",
                "pattern_type": "count_in_window",
                "family": "failure_family",
                "lookback": 4,
                "threshold": 3,
                "level": 2,
                "priority": 200
            }
        ],

        # PAE trigger patterns
        # PAE remains single-level for now; only the trigger pattern is modular.
        "pae_trigger_patterns": [
            {
                "enabled": True,
                "label": "FAILURE_CLUSTER_2_OF_4",
                "pattern_type": "count_in_window",
                "family": "failure_family",
                "lookback": 4,
                "threshold": 2,
                "anchor_mode": "max_exit_price",
                "priority": 100
            }
        ],

        # Re-entry trigger patterns
        # Phase 1:
        # - These patterns only define sequence/history-based state inputs.
        # - Live gates like EMA9 slope, momentum quality, reclaim price,
        #   and cooldown remain procedural in strategy logic.
        # - "level" semantics for re-entry:
        #       1 = FRAGILE
        #       2 = FAILING
        #       3 = LOCKED
        "reentry_trigger_patterns": [
            {
                "enabled": True,
                "label": "REENTRY_FAILURE_CLUSTER_2_OF_3",
                "pattern_type": "count_in_window",
                "family": "failure_family",
                "lookback": 3,
                "threshold": 2,
                "level": 1,
                "priority": 100
            },
            {
                "enabled": True,
                "label": "REENTRY_ADVERSE_1_OF_2",
                "pattern_type": "count_in_window",
                "family": "adverse_family",
                "lookback": 2,
                "threshold": 1,
                "level": 2,
                "priority": 200
            },
            {
                "enabled": True,
                "label": "REENTRY_CATASTROPHIC_1_OF_2",
                "pattern_type": "count_in_window",
                "family": "bsl_family",
                "lookback": 2,
                "threshold": 1,
                "level": 3,
                "priority": 300
            },
            {
                "enabled": True,
                "label": "REENTRY_SEVERE_2_OF_3",
                "pattern_type": "count_in_window",
                "family": "severe_family",
                "lookback": 3,
                "threshold": 2,
                "level": 3,
                "priority": 250
            }
        ],

        # Phase 2A re-entry controls
        "reentry_observe_only": True,
        "reentry_pattern_logging_enabled": True,

        # Phase 3 minimal re-entry gate controls
        "reentry_gate_enforced": False,
        "reentry_ema9_period": 9,
        "reentry_quality_min_fragile": 60.0,
        "reentry_quality_min_locked": 65.0,
        "reentry_quality_danger_sequence_bump": 10.0,
        "reentry_reclaim_buffer_points": 0.0,
        "reentry_bsl_reclaim_buffer_points": 2.0,
        "reentry_bsl_cooldown_seconds": 180,
        "reentry_ema_positive_ticks_locked": 5,
        "reentry_gate_logging_enabled": True,
        "reentry_unlock_tp_repairs_required": 2,
        "reentry_unlock_to_fragile_after_first_tp": True,
        "reentry_unlock_ema_positive_ticks_required": 5,
        "reentry_fragile_min_hold_exits": 1,
        "reentry_fragile_tp_repairs_required": 2,

        # ------------------------------------------------------------------
        # Adaptive Stop Loss
        # Shared history is common; this module owns only the SL override.
        # ------------------------------------------------------------------
        "adaptive_stop_loss_enabled": False,
        "adaptive_stop_loss_default_points": 12.0,
        "adaptive_stop_loss_trigger_patterns": [
            {
                "enabled": True,
                "label": "ADAPTIVE_SL_FAILURE_CLUSTER_2_OF_5",
                "pattern_type": "count_in_window",
                "family": "failure_family",
                "lookback": 1,
                "threshold":1 ,
                "priority": 100,
                "base_sl_override_points": 6.0
            },
            {
                "enabled": True,
                "label": "ADAPTIVE_SL_FAILURE_CLUSTER_3_OF_5",
                "pattern_type": "count_in_window",
                "family": "failure_family",
                "lookback": 5,
                "threshold": 3,
                "priority": 200,
                "base_sl_override_points": 8.0
            }
        ],

        # ── MFP (Momentum Failure Price) Filter ───────────────────────────────────────
        # Measures from HWM of the trade (entry or TP1), not the exit price.
        # Runs independently alongside PAE. Both must pass for entry to proceed.
        "mfp_enabled": False,
        "mfp_buffer_points": 4.0,
        "mfp_filter_duration_seconds": 600,
        
        # DIRECTION FILTER
        "direction_filter_enabled": False,
        "direction_filter_bucket_minutes": 20,
        "direction_filter_use_highest_price": False,
        "direction_filter_reference_type": "hybrid",
        "direction_filter_hybrid_highest_weight": 0.6,
        "direction_filter_hybrid_open_weight": 0.3,
        "direction_filter_hybrid_average_weight": 0.1,
        
        # Advanced Direction Filter (Loss Prevention - Velocity-Based)
        # Blocks entries when price is falling rapidly (catastrophic loss prevention)
        # Based on analysis of 199 historical trades showing 84% loss reduction potential
    "adv_direction_filter_enabled": False,           # Master switch - enable by default for loss prevention
    "adv_direction_filter_roc_period": 15,            # FAST horizon: ticks for short ROC velocity calculation
    "adv_direction_filter_emergency_brake_velocity": -4.0,  # FAST horizon emergency brake (ATR multiples)
    "adv_direction_filter_max_downward_velocity": -3.0,     # FAST horizon max downward (ATR multiples)
    "adv_direction_filter_min_upward_velocity": 0.0,        # DISABLED - would block 72%+ of winners
    # NEW: dual-horizon ADF (slow drift)
    "adv_direction_filter_slow_roc_period": 350,        # SLOW horizon: ticks for long ROC / drift calculation
    "adv_direction_filter_slow_drift_velocity": -1.50,  # SLOW horizon downward drift threshold (ATR multiples)
    "adv_direction_filter_slow_drift_enabled": False,   # Enable slow-horizon drift gate
    "adv_direction_filter_slow_blocking_enabled": False,  # When True, blocks entries; when False, warns only
        
        # SL Regression (reduces Base SL afer any SL exit to minimize consecutive losses)
        "sl_regression_enabled": False,          # Master switch for SL regression feature
        "max_base_sl": 15.0,                     # Starting Base SL (normal conditions)
        "min_base_sl": 10.0,                      # Floor - Base SL cannot go below this
        "sl_regression_step": 5.0,               # Points to reduce after each SL exit
        "sl_regression_window_minutes": 20,      # Minutes before reverting to max (after last SL exit)

        # SL Position Sizing (reduces position size after SL exits for recovery period)
        # NOTE: The following percentage indicates the percent of the NORMAL position
        #       to KEEP while sizing is reduced. For example, 50.0 means "keep 50% of
        #       the normal position size" (i.e., entries are half-sized when active).
    "sl_position_sizing_enabled": False,  # Master switch for SL position sizing
    # New key name: `SL_position_size_pct` stores the percent of normal position to KEEP
    # when SL Position Sizing is active (0-100). Example: 50 -> keep 50% of normal size.
    "SL_position_size_pct": 75.0,  # Percent of normal position to KEEP (0-100)
    "sl_position_sizing_duration_seconds": 600,   # Duration to apply reduced sizing (seconds

                # ════════════════════════════════════════════════════════════════
                # MAX LOTS CAP (Optional) - User can set ceiling on position size
                # ════════════════════════════════════════════════════════════════

                "max_lots_enabled": False,  # Master switch - disabled by default (no limit)
                "max_lots": 30,            # Maximum lots per trade when enabled (user configurable)

                # Max Lots Cap on Loss (conditional capping during drawdown)
                "max_lots_cap_on_loss_enabled": False,  # Enable/disable the feature
                "max_lots_on_loss": 5,                   # Maximum lots when daily_pnl < 0

    # Session Loss Limit - stops new entries when session losses exceed limit
    "session_loss_limit_enabled": False,
    "session_loss_limit": 10000,
        "bsl_precursor_sizing_enabled": False,
        "bsl_precursor_level1_enabled": False,
        "bsl_precursor_level1_trigger_bucket": "MEDIUM",
        "bsl_precursor_level1_keep_size_pct": 50.0,
        "bsl_precursor_level2_enabled": False,
        "bsl_precursor_level2_trigger_bucket": "HIGH",
        "bsl_precursor_level2_keep_size_pct": 20.0,
            # Dynamic Intra-Day Regime Filter (blocks trades during choppy conditions)
        "dynamic_regime_filter_enabled": False,          # Master switch
        "dynamic_regime_choppy_threshold": 1.2,         # Block if VR < this (choppy market)
        "dynamic_regime_trending_threshold": 1.8,       # VR > this indicates trending (informational)
        "dynamic_regime_min_tr_periods": 12,            # Minimum TR periods before filter activates (after 10 AM)
        "dynamic_regime_early_short_window": 6,         # Short window for early session (before 10 AM)
        "dynamic_regime_early_switch_hour": 10,         # Hour to switch from early (6) to normal (12) window
        "dynamic_regime_early_switch_minute": 0,        # Minute to switch from early to normal window
    
            # ═══════════════════════════════════════════════════════════════════════════════
            # SUPPORT & RESISTANCE FILTER
            # ═══════════════════════════════════════════════════════════════════════════════
        'support_resistance': {
            'enabled': False,  # Master switch - disable by default, user enables via GUI
            'lookback_ticks': 100,  # Number of ticks to scan for support/resistance
            'tolerance_mode': 'fixed',  # 'fixed' or 'percentage'
            'entry_tolerance': 3.0,  # Fixed points tolerance (used when tolerance_mode='fixed')
            'entry_tolerance_percent': 25.0,  # Percentage of S/R range (used when tolerance_mode='percentage')
            'logging_enabled': False,  # Enable SR-specific debug logging
        },
    
            # ═══════════════════════════════════════════════════════════════════════════════
            # RAPID-FIRE SL DETECTION (Prevention of Revenge Trading)
            # ═══════════════════════════════════════════════════════════════════════════════
    
            'rapidfire_sl_detection_enabled': False,           # Master switch for feature
            'rapidfire_sl_count_threshold': 3,                 # Number of SL hits to trigger
                                                            # (hits #1, #2, #3 blocks entry)

        'rapidfire_sl_time_window_seconds': 600,           # Time window: 10 minutes = 600s
                                                            # All 3 hits must occur within this

        'rapidfire_sl_cooloff_seconds': 1800,              # Cool-off period: 30 minutes = 1800s
                                                            # After trigger, block all new entries

        'rapidfire_sl_detection_logging_enabled': False,    # Debug logging for tuning

        'rapidfire_sl_min_notional_loss': 0,               # (Optional) min notional loss to count as
                                                            # "rapid-fire" SL (ignore small losses)
                                                            # Set 0 to count ALL SL hits
        
        # Trade Time Limit - Auto-close positions after specified duration
        "trade_time_limit_enabled": False,           # Master switch
        "trade_time_limit_minutes": 3.00,            # Max minutes (1-120)
        "trade_time_limit_logging_enabled": False,    # Debug logging
        # ✅ Range Boundaries (SSOT)
        "trade_time_limit_min_minutes": 1,      # NEW
        "trade_time_limit_max_minutes": 120,    # NEW
        # ═══════════════════════════════════════════════════════════════════════════════
        # ENTRY EMA SEPARATION - Generalized Entry Control
        # ═══════════════════════════════════════════════════════════════════════════════
        
        'entry_ema_separation_enabled': False,             # Master switch
        'entry_ema_separation_threshold': 0.3,             # Min EMA separation required
        'entry_ema_persistence_ticks': 3,                  # Consecutive ticks required

        # ========================================================================
        # MOMENTUM FILTER (CORRECTED - LONG-ONLY POSITIVE BIAS)
        # ========================================================================
        # Key changes from old bidirectional:
        # - Deleted: momentum_entry_max_accel_loss (no longer used)
        # - Deleted: momentum_exit_min_strength (no longer used)
        # - Deleted: momentum_exit_accel_threshold (no longer used)
        # - Renamed: momentum_exit_quality_threshold → momentum_exit_min_quality
        # - Updated values for stricter quality requirements
        # ========================================================================
        "momentum_filter_enabled": False,

        # MOMENTUM FILTER - SEPARATE ENTRY/EXIT CONTROL (CRITICAL)
        "momentum_entry_filter_enabled": False,      # NEW: Entry filter master switch
        "momentum_exit_filter_enabled": False,       # NEW: Exit filter master switch

        # ENTRY MOMENTUM FILTER - All 4 gates must pass
        "momentum_entry_min_strength": 0.50,        # Min velocity (strength) required
        "momentum_entry_min_quality": 50.0,        # Min consistency (%) - 60% positive
        "momentum_entry_periods": 10,              # Number of ticks for velocity calc
        
        # Hysteresis / Confirmation (New)
        "momentum_block_threshold_ticks": 5,       # Require 5+ ticks of decay before blocking
        "momentum_recovery_ticks_required": 3,     # Require 3 positive ticks to re-enable (increased from 2)
        
        # MOMENTUM ENHANCEMENTS (Time-Based & Regime-Aware)
        "momentum_time_window_seconds": 60,         # Time-based window (replacing tick-based lookback)
        
        # Regime Factors (Multipliers for entry strength threshold)
        "momentum_regime_factor_trending": 0.8,     # Easier entry in trends
        "momentum_regime_factor_choppy": 1.3,       # Stricter entry in chop
        "momentum_regime_factor_transition": 1.0,   # Standard entry
        
        # Canary deployment (safety flag)
        "enable_optimized_momentum": False,          # Enable new time-based window (False = use old tick-based)

        # EXIT MOMENTUM FILTER - Any gate triggers close
        "momentum_exit_min_quality": 50.0,         # RELAXED to 50% for Stage 1 (was 70.0)
        "momentum_exit_check_interval": 6,         # Check every N ticks (performance)
        
        # Context-Aware Exits (New)
        "momentum_exit_quality_by_pnl": False,      # Enable dynamic thresholds
        "momentum_exit_quality_losing": 15.0,      # CHANGED: 25→15 Exit only on severe quality drop when losing
        "momentum_exit_quality_breakeven": 40.0,   # CHANGED: 60→40 More lenient at breakeven
        "momentum_exit_quality_winning": 50.0,     # CHANGED: 75→50 Rarely exit if winning
        "momentum_exit_quality_very_winning": 60.0, # CHANGED: 85→60 Almost never exit if very winning
        
        # PnL Boundary Thresholds (for context-aware exit quality selection)
        "momentum_exit_pnl_losing_cutoff": -5,      # Below this % = losing
        "momentum_exit_pnl_breakeven_cutoff": -3,    # Below this % = breakeven
        "momentum_exit_pnl_winning_cutoff": 2.0,      # Below this % = winning, above = very_winning

        # Momentum logging
        "momentum_logging_enabled": False,
        "momentum_log_every_n_ticks": 500,

        # EXIT FILTER ENHANCEMENTS - DEEP LOSS ONLY MODE
        # MOMEX only activates when position is in deep loss territory
        "momentum_exit_min_pnl_threshold": -3.0,     # CHANGED: -3→-8 Only check gates if PnL < -8% (allow deep recovery)
        "momentum_exit_confirmation_ticks": 7,       # CHANGED: 2→5 Require N consecutive gate failures before exit
        "momentum_exit_accel_tolerance": 0.0,        # Allow small negative accel (ATR multiplier, 0=disabled)
        "momentum_exit_use_smoothed_velocity": True, # Use averaged velocity instead of single tick
        "momentum_exit_atr_normalize": True,        # Normalize velocity/accel by ATR

        # Momentum Tracking & Decay (Advanced Direction Filter Support)
        "momentum_tracking_enabled": False,          # Enable velocity/acceleration tracking
        "momentum_decay_enabled": False,            # DISABLED for Stage 1 (was True)
        "momentum_lookback_period": 50,             # Ticks for velocity history
        "momentum_acceleration_lookback": 15,        # Ticks for acceleration history
        "momentum_min_deceleration_multiplier": -0.5, # Multiplier for ATR to detect deceleration
        "momentum_min_velocity_multiplier": 0.5,    # Multiplier for ATR to confirm positive velocity

        # NEW: Instant Velocity & Hysteresis Tuning (SSOT)
        "momentum_instant_velocity_lookback": 5,    # Ticks to look back for instant velocity check
        "green_tick_tolerance_multiplier": 2.0,     # Multiplier of tick_size for hysteresis tolerance
        "green_tick_reset_multiplier": 4.0,         # Multiplier of tick_size for full reset

        # NEW: Phase Detection Parameters (Exhaustion Detection)
        'momentum_phase_detection_enabled': False,
        'momentum_acceleration_min': 0.05,
        'momentum_acceleration_max': 0.70,

        # ═══════════════════════════════════════════════════════════════════════════════
        # Anti-Peak Momentum Logic (APML) - Prevents entries at momentum peaks
        # ═══════════════════════════════════════════════════════════════════════════════

        'momentum_apml_enabled': False,

        # Percentile threshold (35% weight in scoring)
        # Block entries when momentum is at Nth percentile or higher
        # 80 = top 20% (blocks clear extremes)
        # Lower = stricter (more entries blocked)
        # Higher = more permissive
        'momentum_apml_percentile_threshold': 80,

        # Percentile window size (number of ticks)
        # 50 = calculate percentile over last 50 ticks
        # Larger = more stable, slower adaptation
        # Smaller = faster adaptation
        'momentum_apml_percentile_window': 150,

        # Jerk threshold (40% weight in scoring)
        # Jerk = d/dt(acceleration) = rate of change of acceleration
        # -0.05 = trigger on acceleration changing by -0.05 or more
        # More negative = stricter (only sharp deceleration)
        # Less negative = more sensitive
        'momentum_apml_jerk_threshold': -0.15,

        # Absolute momentum threshold (25% weight in scoring)
        # Block if momentum > this value, regardless of history
        # 0.75 = catch overextended momentum
        # Higher = only extreme momentum triggers
        # Lower = more sensitive
        'momentum_apml_momentum_absolute': 0.20,

        # Combined score threshold to block
        # Score = 0.35×percentile + 0.40×jerk + 0.25×absolute
        # 0.70 = requires strong multi-factor evidence
        # Higher = fewer blocks (more conservative)
        # Lower = more blocks (more aggressive)
        'momentum_apml_block_confidence': 0.70,

        # === APML v2: Continuous Scoring (Phase 1) ===
        'momentum_apml_version': 'continuous',  # 'continuous' or 'discrete' (legacy)
        
        # Minimal Fix: Linear smoothing for Factor 3 only
        'momentum_apml_absolute_smoothness': 0.05,  # ±0.05 transition zone (0.10 total width)
        'momentum_apml_block_smoothness': 0.03,     # ±0.03 hysteresis (currently unused)
        
        # === APML Phase 3: Decoupled Entry/Exit ===
        'momentum_entry_apml_enabled': False,        # Enable APML for entries
        'momentum_exit_apml_enabled': False,        # Enable APML for exits (default False to prevent potential churn)
        
        # Entry-specific overrides (stricter)
        'momentum_entry_apml_block_threshold': 0.60,
        'momentum_entry_apml_absolute_center': 0.60,
        
        # Exit-specific overrides (lenient)
        'momentum_exit_apml_block_threshold': 0.75,
        'momentum_exit_apml_absolute_center': 0.70,
        
        # === Momentum Decay Hysteresis (Phase 4) ===
        'momentum_decay_hysteresis_enabled': False,  # Prevent single-tick noise triggers
        'momentum_decay_confirmation_ticks': 3,     # Require N consecutive decay ticks


    },
    "entry_filter": {
        "enabled":False, # Set to False to disable
        "layer1_session_regime": {
            "enabled": True
        },
        "layer2_time_scalar": {
            "enabled": True,
            "buckets": {
                "opening_range": {
                    "start": "09:15",
                    "end": "09:44",
                    "scalar": 0.70
                },
                "mid_day_chop": {
                    "start": "10:45",
                    "end": "13:14",
                    "scalar": 1.00
                },
                "afternoon_trend": {
                    "start": "13:15",
                    "end": "15:30",
                    "scalar": 1.00
                }
            }
        },
        "layer3_post_tp2": {
            "enabled": True,
            "bsl_points": 6.0,
            "lot_scalar": 0.80
        },
        "layer4_momentum_gate": {
            "enabled": True,
            "danger_band": [0.5, 1.0],
            "danger_lot_scalar": 0.40
        },
        "layer5_state_machine": {
            "enabled": True,
            "state_scalars": {
                "HEALTHY": 1.00,
                "WATCH": 0.90,
                "FRAGILE": 0.75,
                "FAILING": 0.40,
                "LOCKED": 0.00,
            },
            "state_gate_modes": {
                "HEALTHY": [],
                "WATCH": ["ema_positive"],
                "FRAGILE": ["ema_positive", "reclaim_ok"],
                "FAILING": ["ema_positive", "reclaim_ok", "quality_min"],
                "LOCKED": ["cooldown_cleared", "ema_streak_min", "reclaim_ok", "quality_min"],
            },
            "state_quality_thresholds": {
                "WATCH": 0.0,
                "FRAGILE": 0.0,
                "FAILING": 60.0,
                "LOCKED": 65.0,
            },
            "state_ema_streak_thresholds": {
                "WATCH": 1,
                "FRAGILE": 1,
                "FAILING": 1,
                "LOCKED": 5,
            },
            "market_unlock": {
                "enabled": True,
                "mode": "soften",
                "require_cooldown_cleared": True,
                "require_ema_positive": True,
                "require_ema_streak_min": 5,
                "require_reclaim_ok": True,
                "require_quality_min": 60.0,
                "release_target_state": "FRAGILE",
            },
            "cts1h_precursor_control": {
                "enabled": True,
                "one_shot": {
                    "consume_on_evaluate": True,
                    "rules": [
                        {
                            "label": "CTS1_TO_CTS1S",
                            "pattern": ["CTS1", "CTS1-S"],
                            "action": "reduce_size",
                            "size_scalar": 0.70,
                            "apply_time_bucket_modifier": True,
                            "enabled": True,
                        },
                        {
                            "label": "CTS1S_TO_CTS1H",
                            "pattern": ["CTS1-S", "CTS1-H"],
                            "action": "block",
                            "size_scalar": 0.00,
                            "apply_time_bucket_modifier": False,
                            "enabled": True,
                        },
                        {
                            "label": "CTS1H_TO_CTS1H",
                            "pattern": ["CTS1-H", "CTS1-H"],
                            "action": "block",
                            "size_scalar": 0.00,
                            "apply_time_bucket_modifier": False,
                            "enabled": True,
                        },
                        {
                            "label": "CTS2H_TO_CTS1H",
                            "pattern": ["CTS2-H", "CTS1-H"],
                            "action": "block",
                            "size_scalar": 0.00,
                            "apply_time_bucket_modifier": False,
                            "enabled": True,
                        },
                        {
                            "label": "BSL_TO_CTS1_TO_CTS1H",
                            "pattern": ["BSL", "CTS1", "CTS1-H"],
                            "action": "block",
                            "size_scalar": 0.00,
                            "apply_time_bucket_modifier": False,
                            "enabled": True,
                        },
                    ],
                },
                "persistent": {
                    "enabled": True,
                    "lookback": 5,
                    "outcome_weights": {
                        "CTS1": 1,
                        "CTS2": 1,
                        "CTS1-S": 2,
                        "CTS2-S": 2,
                        "CTS1-H": 4,
                        "CTS2-H": 3,
                        "BSL": 5,
                        "TP1": -1,
                        "TP2": -2,
                        "TP3": -2,
                    },
                    "watch_min_score": 2,
                    "fragile_min_score": 4,
                    "locked_min_score": 7,
                    "hard_damage_outcomes": ["CTS1-H", "CTS2-H", "BSL"],
                    "hard_damage_lock_count": 2,
                },
                "time_bucket_modifiers": {
                    "enabled": True,
                    "buckets": [
                        {
                            "start": "09:15",
                            "end": "10:14",
                            "scalar_multiplier": 0.90,
                        },
                        {
                            "start": "14:45",
                            "end": "15:14",
                            "scalar_multiplier": 0.90,
                        },
                    ],
                },
                "recovery": {
                    "enabled": True,
                    "watch_tp_needed": 1,
                    "fragile_tp_needed": 2,
                    "fragile_hard_drift_tp2_needed": 1,
                    "fragile_hard_drift_tp_needed": 2,
                },
            },
        },
        "layer6_minimum_threshold": {
            "enabled": True,
            "minimum_pct": 0.30  # LEGACY FRACTION: 30%; see PERCENTAGE_UNITS.md
        }
    },
    "performance": {
        "instrumentation_enabled": True,  # Enable for Phase 1 baseline measurement
        "instrumentation_window_size": 1000,  # Number of ticks to track
        "baseline_measurement_ticks": 1000,  # Ticks for baseline measurement
    },
    "instrument": {
        "symbol": "NIFTY",  # Default to Nifty options - lot_size now comes from instrument_mappings (SSOT)
        "exchange": "NFO",
        "product_type": "INTRADAY"
        # instrument_token: Dynamic per option contract, populated when user selects specific option
        # lot_size and tick_size removed - instrument_mappings is now SSOT
    },
    # Comprehensive instrument mapping with current lot sizes (checked 2026-07-08)
    # Exchange codes map to Angel One API: NFO->1, NSE->2, BFO->3 (via exchange_mapper.py)
    "instrument_mappings": {
        # Index Options - Updated with current lot sizes and Angel One compatible exchange codes
        "NIFTY": {"lot_size": 65, "exchange": "NFO", "tick_size": 0.05, "type": "Index Options", "angel_exchange_type": 1},
        "BANKNIFTY": {"lot_size": 30, "exchange": "NFO", "tick_size": 0.05, "type": "Index Options", "angel_exchange_type": 1},
        "FINNIFTY": {"lot_size": 60, "exchange": "NFO", "tick_size": 0.05, "type": "Index Options", "angel_exchange_type": 1},
        "MIDCPNIFTY": {"lot_size": 120, "exchange": "NFO", "tick_size": 0.05, "type": "Index Options", "angel_exchange_type": 1},
        "SENSEX": {"lot_size": 20, "exchange": "BFO", "tick_size": 0.05, "type": "Index Options", "angel_exchange_type": 3},
        "BANKEX": {"lot_size": 30, "exchange": "BFO", "tick_size": 0.05, "type": "Index Options", "angel_exchange_type": 3},
        
        # Individual Stock Options - Updated with current lot sizes and CORRECT Angel One exchange codes
        "RELIANCE": {"lot_size": 500, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        "HDFCBANK": {"lot_size": 650, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        "ICICIBANK": {"lot_size": 700, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        "INFY": {"lot_size": 400, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        "TCS": {"lot_size": 225, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        "SBIN": {"lot_size": 750, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        "LT": {"lot_size": 175, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        "WIPRO": {"lot_size": 3000, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        "MARUTI": {"lot_size": 50, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        "BHARTIARTL": {"lot_size": 475, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        
        # Additional Popular Stock Options with Current Lot Sizes
        "ADANIPORTS": {"lot_size": 475, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        "ASIANPAINT": {"lot_size": 250, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        "AXISBANK": {"lot_size": 625, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        "BAJFINANCE": {"lot_size": 750, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        "BAJAJFINSV": {"lot_size": 300, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        "COALINDIA": {"lot_size": 1350, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        "DRREDDY": {"lot_size": 625, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        "EICHERMOT": {"lot_size": 100, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        "GRASIM": {"lot_size": 250, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        "HCLTECH": {"lot_size": 400, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        "HEROMOTOCO": {"lot_size": 150, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        "HINDALCO": {"lot_size": 700, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        "HINDUNILVR": {"lot_size": 300, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        "INDUSINDBK": {"lot_size": 700, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        "ITC": {"lot_size": 1725, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        "JSWSTEEL": {"lot_size": 675, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        "KOTAKBANK": {"lot_size": 2000, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        "NESTLEIND": {"lot_size": 500, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        "NTPC": {"lot_size": 1500, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        "ONGC": {"lot_size": 2250, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        "POWERGRID": {"lot_size": 1900, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        "SUNPHARMA": {"lot_size": 350, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        # Tata Motors demerger: current F&O table uses TMPV for Tata Motors Passenger Vehicles.
        # Legacy TATAMOTORS retained for backward compatibility with older configs.
        "TATAMOTORS": {"lot_size": 1600, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        "TMPV": {"lot_size": 1600, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        "TATASTEEL": {"lot_size": 2750, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        "TECHM": {"lot_size": 600, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        "TITAN": {"lot_size": 175, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        "ULTRACEMCO": {"lot_size": 50, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Options"},
        
        # Index Futures - Same lot sizes as options with CORRECT Angel One exchange codes
        "NIFTYFUT": {"lot_size": 65, "exchange": "NFO", "tick_size": 0.05, "type": "Index Futures"},
        "BANKNIFTYFUT": {"lot_size": 30, "exchange": "NFO", "tick_size": 0.05, "type": "Index Futures"},
        
        # Stock Futures - Same lot sizes as stock options with CORRECT Angel One exchange codes
        "RELIANCEFUT": {"lot_size": 500, "exchange": "NFO", "tick_size": 0.05, "type": "Stock Futures"},
        
        # Cash Market (lot size = 1 for cash) with CORRECT Angel One exchange codes
        "NIFTY_CASH": {"lot_size": 1, "exchange": "NSE", "tick_size": 0.05, "type": "Cash Market"},
        "BANKNIFTY_CASH": {"lot_size": 1, "exchange": "NSE", "tick_size": 0.05, "type": "Cash Market"},
        "RELIANCE_CASH": {"lot_size": 1, "exchange": "NSE", "tick_size": 0.05, "type": "Cash Market"},
        "HDFCBANK_CASH": {"lot_size": 1, "exchange": "NSE", "tick_size": 0.05, "type": "Cash Market"}
    },
    "session": {
        "startup_warmup_minutes": 0.5,
        "is_intraday": True,
        "start_hour": 9,
        "start_min": 00,
        "end_hour": 15,
        "end_min": 30,
        "start_buffer_minutes": 1,
        "end_buffer_minutes": 20,
        "no_trade_start_minutes": 1,
        "no_trade_end_minutes": 10,
        "timezone": "Asia/Kolkata",
        # Session Trade Blocks - User-defined time periods where trading is blocked
        # ENABLED by default so users immediately see and can adjust common blocks
        "trade_block_enabled": False,  # Master switch for trade blocking feature
        "trade_blocks": [  # Two default trade blocks for common Indian market pause periods
            # {
            #     "start_hour": 14,
            #     "start_min": 29,
            #     "end_hour": 15,
            #     "end_min": 10
            # },
            # {
            #     "start_hour": 11,
            #     "start_min": 10,
            #     "end_hour": 11,
            #     "end_min": 30
            # }
        ],
        # L1 Optimization: Cache session times (timezone-safe, always enabled when True)
        'use_l1_session_cache': True  # Set False to revert to datetime comparison (current)
    },
    "regime_detection": {
        "enabled":False,
        "vr_trending_threshold": 1.8,
        "vr_choppy_threshold": 1.0,
        "validation_time_hour": 10,
        "validation_time_minute": 0,
        "storage_path": str(
            RUNTIME_DATA_DIR
            / "VRmarketRegime"
            / "CallVRdata"
            / "regime_storage.json"
        ),
        "vr_period_duration_seconds": 300,
        "vr_use_previous_session": True
    },
}

# Offline Gate B3.2 comparison only. Each row becomes a separate frozen
# FILE_PAPER config. No GUI, stream or broker profile consumes this matrix.
GATE_B32 = {
    "archive": (RUNTIME_DATA_DIR / "results" / "Forward Test" / "data" / "Analysis"
                / "Temp" / "OOS1112RA8" / "OOS1112RA8_analysis.zip"),
    "output": RUNTIME_DATA_DIR / "GateB32",
    "dummy_capital": 300_000.0,
    "risk": {
        "daily_loss_limit_percent": 5.0,
        "first_trade_lots": 2,
        "max_lots_enabled": False,
        "max_lots_cap_on_loss_enabled": False,
        "base_sl_enabled": True,
        "base_sl_points": 12.0,
        "asl_ratchet_enabled": True,
    },
    # (per-trade percentage, points below entry left on the stop after TP1)
    "cases": ((5, 0), (10, 0), (10, 1), (10, 2)),
}

# Gate B3.3 uses the same recordings and risk limits as B3.2. Each bot has
# its own FILE_PAPER session. fast_tp2_seconds is a reporting boundary only.
GATE_B33 = {
    **GATE_B32,
    "output": RUNTIME_DATA_DIR / "GateB33",
    "cases": ((10, "R0"), (10, "R1"), (10, "conditional")),
    "thresholds": {
        "ce_after_seconds": 15.0,  # strictly greater, measured at the TP1 fill
        "pe_dip_points": 1.0,     # at least this far below entry before TP1
        "fast_tp2_seconds": 10.0,
    },
}

# Offline PE comparison only. Vary one aspect of the conditional stop per
# experiment. The one-point qualifying dip stays the same in every case.
GATE_B35A = {
    **GATE_B33,
    "output": RUNTIME_DATA_DIR / "GateB35A",
    "cases": ((10, "R0"), (10, "conditional"), (10, "first_r0"), (10, "conditional_075")),
    "allowances": {"R0": 0.0, "conditional": 1.0, "first_r0": 1.0, "conditional_075": 0.75},
}

# Gate C1.3 is FILE_PAPER only. Reserve extra points for sizing, never move
# the actual stop or the post-TP1 ratchet. Each recording starts fresh.
GATE_C13 = {
    **GATE_B32,
    "archive": GATE_B32["archive"].parent.parent / "Astra",
    "recordings": RUNTIME_DATA_DIR / "LiveTickPrice" / "Dates",
    "output": RUNTIME_DATA_DIR / "GateC13",
    "cases": ((10, 0.0), (10, 0.5), (10, 1.0)),
    "fast_tp2_seconds": 10.0,
}

# Offline C2.1 only. The unchanged C1.3 reference is checked per recording.
# Never inject research flags into common, GUI or broker profiles.
GATE_C21 = {
    **GATE_C13,
    "output": RUNTIME_DATA_DIR / "GateC21",
    "reference": GATE_C13["output"] / "20261215_044830_226045",
    "cases": ("R0", "R1", "R2", "R3", "R4"),
    "reserve_points": 1.0,
    "oos_capital": 100_000.0,
    "oos_dir": RUNTIME_DATA_DIR / "Cloud Paper" / "Janus" / "Tick Logs",
    "oos_sources": {
        "livePrice_NIFTY15DEC2625800CE_20261214_1530.csv":
            "b3384964c76c8876d9eff3e276a2aaa84102e7ad091ae238c93e0227873d1698",
        "livePrice_NIFTY15DEC2626100PE_20261214_1530.csv":
            "190fc5ee0c45e7a0596170091f79e00ed8b109a661dc4bea7724694b9b337069",
    },
}

# APPLE gates A/B. Only the dedicated offline runner copies these settings into
# the frozen FILE_PAPER configuration. R0..R3 are local to this experiment.
GATE_APPLE = {
    "output": RUNTIME_DATA_DIR / "GateApple",
    "recordings": RUNTIME_DATA_DIR / "LiveTickPrice",
    "cases": {"R0": (False, False), "R1": (True, False),
              "R2": (False, True), "R3": (True, True)},
    "parameters": {
        "apple_study": "APPLE_AB_v1",
        **COMMON_CONFIG["empirical_entry_permission"]["apple_observation"],
        "reserve_points": 1.0,
        "fast_tp2_seconds": 10.0,
    },
}

# Editable starting amount for the desktop paper controls only. The GUI
# freezes the amount shown at launch. Headless profiles retain their own defaults.
GUI_PAPER_DUMMY_CAPITAL = 300_000.0

# F38-B is opt-in for FILE_PAPER only. Standard has no file_policy key.
# Keep the F38-B decisions as data here. No research runner or installer
# belongs in the GUI, the engine or the per-tick path.
STANDARD_FILE_POLICY = "Standard"
F38_B_SPECIAL_RESERVE = 100_000.0
F38_B_POLICY = {
    "name": "F38-B",
    "parent_rule": "ENTRY_PARENT_EMA0275_040_ATR020_035_SHLT70",
    # F34C and the repeated-observation correction.
    "parent_veto": {
        "late_ist": "14:30:00", "seconds": 10, "min_slope": 0.10,
        "lookbacks": [180, 30], "retain_f33f_on_repeat": True,
    },
    # F35-C and F36C. Incomplete recovery stays ordinary unless the EMA crossed.
    "parent_reserve": {"momentum_below": 50, "earlier_seconds": 30, "recent_seconds": 10},
    "parent_recovery": {"trend_seconds": 180, "recovery_seconds": 60,
                        "momentum_max": 50, "ema_lookback": 5},
    # F37-C uses the existing Zone C fraction and F3.2 recovery windows.
    "apple_recovery": {"premium_min": 300, "recent_seconds": 10,
                       "slope_lookback": 3, "ordinary": 1.0},
    # F38-B vetoes the weak PARENT subset. Only the qualifying absent
    # APPLE recovery uses a quarter of ordinary size. General C stays at 50%.
    "parent_weak": {"green_max": 4, "momentum_max": 40, "delta_max": 0},
    "apple_absent": {"apple_min": 50, "fraction": 0.25},
}

PROFILE_CONFIG: Dict[str, Dict[str, Any]] = {
    "FILE_PAPER": {
        "run_profile": "FILE_PAPER",
        "file_apple_protection": False,  # Gate E1. Enforce 1D + 2C together on file simulations only.
        "data_source": {
            "kind": "FILE",
            "filepath": r"C:\data\sample.csv",
        },
        "execution": {
            "kind": "PAPER",
        },
        "capital": {
            "kind": "DUMMY",
            "dummy_capital": 100000.0,
        },
    },
    "STREAM_PAPER": {
        "run_profile": "STREAM_PAPER",
        "paper_one_hour_limit": False,  # Optional limit from engine startup.
        "data_source": {
            "kind": "BROKER_STREAM",
            "exchange_type": "NFO",
            "feed_type": "SnapQuote",
        },
        "execution": {
            "kind": "PAPER",
        },
        "capital": {
            "kind": "DUMMY",
            "dummy_capital": 100000.0,
        },
        "broker_market_data": {
            "credential_source": "ENV",
            "allow_interactive_auth": False,
        },
    },
    "STREAM_LIVE": {
        "run_profile": "STREAM_LIVE",
        "data_source": {
            "kind": "BROKER_STREAM",
            "exchange_type": "NFO",
            "feed_type": "SnapQuote",
        },
        "execution": {
            "kind": "BROKER",
        },
        "capital": {
            "kind": "BROKER",
        },
        "broker_market_data": {
            "credential_source": "ENV",
            "allow_interactive_auth": False,
        },
        "broker_execution": {
            "credential_source": "ENV",
            "product_type": "INTRADAY",
        },
    },
}

# Compatibility name for profile-independent consumers. Runtime configuration
# must be created with create_config_from_defaults(profile).
DEFAULT_CONFIG = COMMON_CONFIG

# Regime-specific configurations
# These are templates that will be merged with user's GUI-modified config at session start
# All sections are copied to ensure completeness

# TRENDING regime configuration
# Start with COMPLETE copy of DEFAULT_CONFIG
TRENDING_CONFIG = deepcopy(COMMON_CONFIG)

# Override ONLY strategy-specific parameters
TRENDING_CONFIG['strategy'].update({
    'use_macd': False,  # CRITICAL: Disable MACD in trending
    'trade_block_enabled': True,
    'trade_blocks': [
        {'start_hour': 9, 'start_min': 15, 'end_hour': 9, 'end_min': 35},
        {'start_hour': 11, 'start_min': 10, 'end_hour': 11, 'end_min': 30},
        {'start_hour': 12, 'start_min': 15, 'end_hour': 13, 'end_min': 0},
        {'start_hour': 14, 'start_min': 29, 'end_hour': 15, 'end_min': 10}
    ],
})
TRENDING_CONFIG['risk'].update({
    "momentum_entry_min_strength": 1.2,      # Easier entry, trend is obvious
    "momentum_entry_min_quality": 55.0,      # Lower quality threshold
    "momentum_exit_min_quality": 60.0,     # More lenient exit in trending markets
    
    # NEW: Add separate control flags for trending
    "momentum_entry_filter_enabled": True,   # Entries allowed in trending
    "momentum_exit_filter_enabled": True,    # Exits monitored in trending
})

# CHOPPY regime configuration
# Start with COMPLETE copy of DEFAULT_CONFIG
CHOPPY_CONFIG = deepcopy(COMMON_CONFIG)

# Override ONLY strategy-specific parameters
CHOPPY_CONFIG['strategy'].update({
    'use_macd': True,  # CRITICAL: Enable MACD in choppy
    'macd_fast': 24,
    'macd_slow': 52,
    'macd_signal': 18,
    'trade_block_enabled': True,
    'trade_blocks': [
        {'start_hour': 9, 'start_min': 20, 'end_hour': 9, 'end_min': 45},
        {'start_hour': 11, 'start_min': 10, 'end_hour': 11, 'end_min': 30},
        {'start_hour': 12, 'start_min': 15, 'end_hour': 13, 'end_min': 0}
    ],
})
CHOPPY_CONFIG['risk'].update({
    "momentum_entry_min_strength": 2.0,      # Harder entry - avoid noise
    "momentum_entry_min_quality": 75.0,      # High quality threshold
    "momentum_exit_min_quality": 75.0,     # Strict exit in choppy markets
    
    # NEW: Add separate control flags for choppy
    "momentum_entry_filter_enabled": True,   # Strict entries in choppy
    "momentum_exit_filter_enabled": True,    # Strict exits in choppy
})

# TRANSITION regime configuration (uses TRENDING as safer default)
TRANSITION_CONFIG = deepcopy(TRENDING_CONFIG)
