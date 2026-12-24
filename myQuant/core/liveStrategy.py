"""
core/liveStrategy.py - High-Performance Live Trading Strategy
Optimized for real-time tick-by-tick processing
F&O-ready, multi-indicator, performance-focused
No shorting, no overnight risk, all config/param driven
Handles all signal, entry, exit, and session rules for live trading
"""
from myQuant.core.preentry_market_window import ENTRY_QUALITY_TELEMETRY_FIELDS, PreentryMarketWindow
from myQuant.core import apple_recovery, parent_protection
from myQuant.core.zone_sizing import classify as classify_zone, zone_policy
import pandas as pd
import numpy as np
import logging
import json
import math
import re
from typing import Callable, Dict, Any, Optional, List, Tuple, Deque, Set, Sequence, cast
from datetime import datetime, time, timedelta
from collections import deque
from dataclasses import replace
import time as systime
import threading
import uuid
from myQuant.utils.clock import (
    market_timezone,
    market_timezone_name,
    to_market_time,
)
# Initialize module-level loggers.
logger = logging.getLogger(__name__)
analysis_logger = logging.getLogger(f"{__name__}.analysis")
analysis_logger.setLevel(logging.INFO)
_FILE_SYMBOL_PLACEHOLDERS = frozenset(
    {"datafile", "filedata", "file_data", "0"}
)


# Set the module logger to WARNING or ERROR to suppress INFO/DEBUG audit logs
logging.getLogger(__name__).setLevel(logging.WARNING)

def _smooth_threshold(value: float, threshold: float, smoothness: float = 0.05) -> float:
    """
    Smooth binary threshold with linear transition zone.
    Args:
        value: Input value to compare
        threshold: Center threshold
        smoothness: Half-width of transition zone (default 0.05)

    Returns:
        float: 0.0 to 1.0 activation
        
    Example:
        threshold=0.55, smoothness=0.05
        value=0.50 Ã¢â€ ' 0.0 (fully off)
        value=0.55 Ã¢â€ ' 0.5 (center)
        value=0.60 Ã¢â€ ' 1.0 (fully on)
    """
    if value <= threshold - smoothness:
        return 0.0
    elif value >= threshold + smoothness:
        return 1.0
    else:
        # Linear interpolation in transition zone
        return (value - (threshold - smoothness)) / (2 * smoothness)

from myQuant.utils.time_utils import is_within_session, apply_buffer_to_time, session_exit_cutoff
from types import MappingProxyType
from myQuant.utils.logger import HighPerfLogger, increment_tick_counter, get_tick_counter, format_tick_message, LoggingProfiler
from myQuant.utils.config_helper import ConfigAccessor
from myQuant.core.indicators import IncrementalEMA, IncrementalMACD, IncrementalVWAP, IncrementalATR, IncrementalVRTracker, IncrementalMomentumIndicator, SwingLevelDetector
from myQuant.core.events import TradingSignal, ExitPatternEvent, EntryContext, EntryDecision, WorkingEntryCheck, normalize_exit_outcome
from myQuant.core.signal_generator import SignalGenerator
from myQuant.core.context_builder import ContextBuilder
from myQuant.utils.enhanced_error_handler import (
    create_error_handler_from_config, ErrorSeverity,
    safe_tick_processing, safe_indicator_calculation
)
from myQuant.utils.performance_metrics import PerformanceInstrumentor
from myQuant.core.tick_gate import ClassifiedTick, FeedHealthSnapshot

class ModularIntradayStrategy:
    """
    High-performance live trading strategy optimized for real-time execution.
    Features:
    - Pure tick-by-tick processing with incremental indicators
    - Long-only, intraday-only trading strategy
    - Configurable indicator combinations (EMA, MACD, VWAP, RSI, etc.)
    - Session time management with precise buffers
    - Risk management parameters
    - Trade frequency limits with noise filtering
    - Performance-optimized consecutive green tick tracking
    """

    def __init__(self, config: MappingProxyType, indicators_module=None):
        """
        Initialize strategy with parameters.
        
        Args:
            config: IMMUTABLE frozen configuration from GUI (MappingProxyType)
            indicators_module: Optional module for calculating indicators
        """
        # CRITICAL: Enforce frozen config - fail immediately if not MappingProxyType
        if not isinstance(config, MappingProxyType):
            raise TypeError(
                f"liveStrategy requires frozen MappingProxyType config from GUI. "
                f"Got {type(config)}. Use create_config_from_defaults("
                "RunProfile.<profile>) followed by validate_and_freeze_config()."
            )
        
        self.config = config
        self.stop_requested = False  # The Cloud Kill-Switch
        # STRICT / fail-fast: initialize HighPerfLogger (requires frozen MappingProxyType & prior setup).
        # Let any exception propagate so misconfiguration is detected immediately.
        # Use high-performance logger (FAIL-FAST: requires caller to have run setup_from_config)
        self.perf_logger = HighPerfLogger(__name__, config)
        self.config_accessor = ConfigAccessor(config)
        from myQuant.core.empirical_entry_permission import EmpiricalEntryPermission

        # Pass the frozen runtime config into EPE.
        # EPE reads runtime values through ConfigAccessor, consistent with
        # liveStrategy / PositionManager and the defaults -> GUI -> validate -> freeze workflow.
        self.entry_permission_engine = EmpiricalEntryPermission(config)
        from myQuant.core.metric_failure_exit import load
        self.metric_exit_rules = load(config)
        # Observer-only context helper
        self.ctx_builder = ContextBuilder()
        self.reentry_ema9_positive_streak: int = 0
        self.indicators = indicators_module
        self.in_position = False
        self.position_id = None
        self.position_entry_time = None
        self.position_entry_price = None
        self.entry_pause_reason: Optional[str] = None
        self.position_manager = None
        self._pending_position_management_context: Dict[str, Any] = {}
        self._active_position_management: Dict[str, Any] = {}
        self._early_management_price_history: Deque[Tuple[datetime, float]] = deque(maxlen=512)
        # Tracks the last position ID whose state was reset by on_position_exit.
        # on_position_closed uses this to recognize already-handled closures
        # (e.g. when the trader fires a second closure notification after
        # position_manager's strategy_callback already ran on_position_exit).
        self._last_exit_handled_position_id: Optional[str] = None
        self.last_signal_time = None
        self.tick_price = 0.0
        # Phase 1.4 / Phase 4:
        # one authoritative execution contract.
        # open_long consumes the EntryDecision directly and does not
        # derive its own sizing anymore.
        self._pending_decision: Optional[EntryDecision] = None
        self.position_entry_decision_id: Optional[str] = None
        self._previous_completed_parent_targets = None
        self._pending_entry_analysis_event: Optional[Dict[str, Any]] = None
        self.entry_telemetry_session_high: Optional[float] = None
        self.entry_telemetry_recent_prices: Deque[float] = deque(maxlen=300)
        self._preentry_market_window = PreentryMarketWindow()
        self._zones = zone_policy(config)
        self._last_apple_block = None
        self._last_parent_veto = None
        self._entry_tool_history = {
            "atr": deque(maxlen=10),
            "ema_gap": deque(maxlen=10),
            "ema_fast": deque(maxlen=10),
            "ema_slow": deque(maxlen=10),
            "momentum": deque(maxlen=10),
            "adverse_recent": deque(maxlen=10),
            "adverse_session": deque(maxlen=10),
            "timestamp": deque(maxlen=10),
        }
        # EPE readiness is a pre-entry data-integrity state machine. In
        # CLASSIFY_ONLY mode, optional EntryRules fields never gate baseline
        # scanning; only the engine's mandatory canonical contract does.
        self._epe_entry_scan_ready: bool = False
        self._epe_entry_scan_last_missing: Tuple[str, ...] = tuple()
        self._last_canonical_entry_feature_snapshot: Optional[Dict[str, Any]] = None

        # EXIT_ANALYSIS_V1 logging is analysis-only. It does not change entry,
        # exit, sizing, or risk behavior. It captures the latest in-trade
        # market-structure snapshot so ProcessLog can later answer questions
        # from the point of view of final exit reason: BSL, CTS-H, TP1, TP2, etc.
        self.exit_analysis_logging_enabled: bool = bool(
            self.config_accessor.get_logging_param('exit_analysis_logging_enabled', True)
        )
        self.exit_analysis_include_market_snapshot: bool = bool(
            self.config_accessor.get_logging_param('exit_analysis_include_market_snapshot', True)
        )
        self.exit_analysis_schema_version: str = str(
            self.config_accessor.get_logging_param('exit_analysis_schema_version', 'EXIT_ANALYSIS_V1')
        )
        self._exit_tool_history: Dict[str, Deque[Any]] = self._make_exit_tool_history()
        self._latest_exit_market_snapshot: Dict[str, Any] = {}
        # Minimal two-leg default contract for EXIT_ANALYSIS:
        # position_id is the controlling unit; TP1 is the only partial leg;
        # TP2 or any terminal risk exit closes the remaining quantity.
        self._exit_analysis_position_qty_by_id: Dict[str, Dict[str, Any]] = {}

        # Pre-CTS failure management.  These controls act only while TP1 has
        # not been reached; TP1/TP2/CTS2 handling remains owned by the normal
        # position-manager path.
        self.early_failure_management_enabled: bool = bool(
            self.config_accessor.get_risk_param(
                "early_failure_management_enabled", True
            )
        )
        # execute=False implicitly means shadow mode.  The early-failure
        # workflow still evaluates, persists state and logs candidates; the
        # final signal is emitted only when this toggle is True.
        self.early_failure_execute: bool = bool(
            self.config_accessor.get_risk_param(
                "early_failure_execute", False
            )
        )
        self.early_failure_stage1_seconds: float = float(
            self.config_accessor.get_risk_param(
                "early_failure_stage1_seconds", 45.0
            )
        )
        self.early_failure_stage2_seconds: float = float(
            self.config_accessor.get_risk_param(
                "early_failure_stage2_seconds", 60.0
            )
        )
        self.early_failure_reduce_fraction: float = float(
            self.config_accessor.get_risk_param(
                "early_failure_reduce_fraction", 0.50
            )
        )
        self.early_failure_stagnation_lookback_seconds: float = float(
            self.config_accessor.get_risk_param(
                "early_failure_stagnation_lookback_seconds", 10.0
            )
        )
        self.early_failure_stagnation_tolerance_points: float = float(
            self.config_accessor.get_risk_param(
                "early_failure_stagnation_tolerance_points", 0.05
            )
        )
        self.early_failure_reduce_velocity_threshold: float = float(
            self.config_accessor.get_risk_param(
                "early_failure_reduce_velocity_threshold", -15.0
            )
        )
        self.early_failure_exit_velocity_threshold: float = float(
            self.config_accessor.get_risk_param(
                "early_failure_exit_velocity_threshold", -30.0
            )
        )
        self.early_failure_stage1_exit_r: float = float(
            self.config_accessor.get_risk_param(
                "early_failure_stage1_exit_r", -0.25
            )
        )
        self.early_failure_stage2_exit_r: float = float(
            self.config_accessor.get_risk_param(
                "early_failure_stage2_exit_r", -0.35
            )
        )
        self.early_failure_atr_filter_enabled: bool = bool(
            self.config_accessor.get_risk_param(
                "early_failure_atr_filter_enabled", True
            )
        )
        self.early_failure_atr_pct_change_min: float = float(
            self.config_accessor.get_risk_param(
                "early_failure_atr_pct_change_min", -15.0
            )
        )
        self.early_failure_atr_pct_change_max: float = float(
            self.config_accessor.get_risk_param(
                "early_failure_atr_pct_change_max", 0.0
            )
        )
        self.early_failure_atr_require_negative_entry_rule: bool = bool(
            self.config_accessor.get_risk_param(
                "early_failure_atr_require_negative_entry_rule", True
            )
        )
        self.early_failure_late_selective_enabled: bool = bool(
            self.config_accessor.get_risk_param(
                "early_failure_late_selective_enabled", True
            )
        )
        self.early_failure_late_selective_min_seconds: float = float(
            self.config_accessor.get_risk_param(
                "early_failure_late_selective_min_seconds", 60.0
            )
        )
        self.early_failure_late_selective_max_seconds: float = float(
            self.config_accessor.get_risk_param(
                "early_failure_late_selective_max_seconds", 75.0
            )
        )
        self.early_failure_late_selective_momentum_delta_max: float = float(
            self.config_accessor.get_risk_param(
                "early_failure_late_selective_momentum_delta_max", 0.0
            )
        )
        self.early_failure_late_selective_atr_slope_max: float = float(
            self.config_accessor.get_risk_param(
                "early_failure_late_selective_atr_slope_max", -0.025
            )
        )
        self.early_failure_late_selective_low_energy_velocity_min: float = float(
            self.config_accessor.get_risk_param(
                "early_failure_late_selective_low_energy_velocity_min", -15.0
            )
        )
        self.early_failure_late_selective_require_negative_entry_rule: bool = bool(
            self.config_accessor.get_risk_param(
                "early_failure_late_selective_require_negative_entry_rule", True
            )
        )
        self.early_failure_late_selective_reduce_fraction: float = float(
            self.config_accessor.get_risk_param(
                "early_failure_late_selective_reduce_fraction", 0.50
            )
        )
        self.early_failure_log_state: bool = bool(
            self.config_accessor.get_risk_param(
                "early_failure_log_state", True
            )
        )

        self._dev_entry_log_counter: int = 0
        self._dev_entry_block_log_counter: int = 0
        self.avoid_rule_block_log_dedupe_seconds: float = max(
            0.0,
            float(
                self.config_accessor.get_logging_param(
                    "avoid_rule_block_log_dedupe_seconds",
                    30.0,
                )
            ),
        )
        self._avoid_rule_block_log_cache: Dict[str, datetime] = {}
        self.raw_entry_trigger_count = 0
        self.epe_entry_call_count = 0
        self.entry_rule_match_count = 0
        self.duplicate_or_nonpositive_dt_count = 0
        self._entry_source_previous_timestamp: Optional[datetime] = None
        self._pre_signal_audit: Dict[str, int] = {
            "ticks_seen": 0,
            "market_data_invalid": 0,
            "symbol_guard_failed": 0,
            "session_gate_failed": 0,
            "strategy_not_ready": 0,
            "generator_invocations": 0,
        }
        self.entry_funnel: Dict[str, int] = {
            "ticks_processed": 0,
            "raw_strategy_signals": 0,
            "entry_rule_evaluations": 0,
            "entry_rule_matches": 0,
            "pending_entries_created": 0,
            "avoid_rule_evaluations": 0,
            "avoid_rule_matches": 0,
            "clearance_pending": 0,
            "fresh_revalidations": 0,
            "entries_authorized": 0,
        }

        # CTS-H trigger replay observer. This is logging/analysis-only;
        # it does not change entry or exit behavior.
        self.cts_h_replay_logging_enabled: bool = bool(
            self.config_accessor.get_risk_param('cts_h_replay_logging_enabled', True)
        )
        self.cts_h_replay_trigger_points: float = float(
            self.config_accessor.get_risk_param('cts_h_replay_trigger_points', 3.0)
        )

        # TP2 adverse ratchet. Current-trade protection rule:
        # previous completed setup hit TP2 -> this trade is ratchet-eligible.
        #
        # Minimal production design:
        # - no compression blocker
        # - no CTS-H trigger-time dependency
        # - no future-entry sizing until a completed exit reason is Ratchet
        #
        # Compression/ATR does not decide whether Ratchet is allowed. It only
        # selects one of a few transparent threshold profiles.
        self.tp2_adverse_ratchet_enabled: bool = bool(
            self.config_accessor.get_risk_param('tp2_adverse_ratchet_enabled', False)
        )
        self.tp2_adverse_ratchet_requires_compression0: bool = False

        # Base / NORMAL profile. These keys remain the primary GUI knobs.
        self.tp2_adverse_ratchet_trigger_points: float = float(
            self.config_accessor.get_risk_param('tp2_adverse_ratchet_trigger_points', self.cts_h_replay_trigger_points)
        )
        self.tp2_adverse_ratchet_cap_points: float = float(
            self.config_accessor.get_risk_param('tp2_adverse_ratchet_cap_points', 4.5)
        )
        self.tp2_adverse_ratchet_min_trigger_duration_sec: float = float(
            self.config_accessor.get_risk_param('tp2_adverse_ratchet_min_trigger_duration_sec', 10.0)
        )
        # EMA-gap-slope profiles. Data showed this is the primary discriminator
        # after prior TP2:
        #   UP / STRONG_UP = NORMAL_UP, do not interfere.
        #   DOWN / STRONG_DOWN = TRENDING_DOWN danger profile.
        #   FLAT is separate caution territory and must not be treated as DOWN.
        self.tp2_ratchet_trending_down_profile_enabled: bool = bool(
            self.config_accessor.get_risk_param('tp2_ratchet_trending_down_profile_enabled', True)
        )
        self.tp2_ratchet_trending_down_include_flat: bool = bool(
            self.config_accessor.get_risk_param('tp2_ratchet_trending_down_include_flat', False)
        )
        self.tp2_ratchet_trending_down_require_atr_expanding: bool = bool(
            self.config_accessor.get_risk_param('tp2_ratchet_trending_down_require_atr_expanding', False)
        )
        self.tp2_ratchet_trending_down_trigger_points: float = float(
            self.config_accessor.get_risk_param('tp2_ratchet_trending_down_trigger_points', 1.5)
        )
        self.tp2_ratchet_trending_down_cap_points: float = float(
            self.config_accessor.get_risk_param('tp2_ratchet_trending_down_cap_points', 2.5)
        )
        self.tp2_ratchet_trending_down_min_duration_sec: float = float(
            self.config_accessor.get_risk_param('tp2_ratchet_trending_down_min_duration_sec', 5.0)
        )

        self.tp2_ratchet_normal_up_profile_enabled: bool = bool(
            self.config_accessor.get_risk_param('tp2_ratchet_normal_up_profile_enabled', True)
        )
        self.tp2_ratchet_normal_up_ratchet_enabled: bool = bool(
            self.config_accessor.get_risk_param('tp2_ratchet_normal_up_ratchet_enabled', False)
        )
        self.tp2_ratchet_normal_up_trigger_points: float = float(
            self.config_accessor.get_risk_param('tp2_ratchet_normal_up_trigger_points', 3.5)
        )
        self.tp2_ratchet_normal_up_cap_points: float = float(
            self.config_accessor.get_risk_param('tp2_ratchet_normal_up_cap_points', 5.0)
        )
        self.tp2_ratchet_normal_up_min_duration_sec: float = float(
            self.config_accessor.get_risk_param('tp2_ratchet_normal_up_min_duration_sec', 10.0)
        )

        # Compression is report-only by default in this EMA hierarchy. It can be
        # activated later, but it is deliberately lower priority than EMA slope.
        self.tp2_ratchet_compression_profile_active: bool = bool(
            self.config_accessor.get_risk_param('tp2_ratchet_compression_profile_active', False)
        )

        # Profile selector:
        #   STATIC              -> always use base / NORMAL profile
        #   COMPRESSION_AWARE   -> compression danger can tighten, high volatility can widen
        self.tp2_adverse_ratchet_profile_mode: str = str(
            self.config_accessor.get_risk_param('tp2_adverse_ratchet_profile_mode', 'EMA_SLOPE_AWARE')
        ).strip().upper()

        # Compression danger profile. This is a profile switch, not a blocker.
        self.tp2_ratchet_compression_profile_enabled: bool = bool(
            self.config_accessor.get_risk_param('tp2_ratchet_compression_profile_enabled', True)
        )
        self.tp2_ratchet_compression_atr_max: float = float(
            self.config_accessor.get_risk_param('tp2_ratchet_compression_atr_max', 0.50)
        )
        self.tp2_ratchet_compression_require_atr_contracting: bool = bool(
            self.config_accessor.get_risk_param('tp2_ratchet_compression_require_atr_contracting', True)
        )
        self.tp2_ratchet_compression_require_ema_gap_tightening: bool = bool(
            self.config_accessor.get_risk_param('tp2_ratchet_compression_require_ema_gap_tightening', True)
        )
        self.tp2_ratchet_compression_atr_slope_max: float = float(
            self.config_accessor.get_risk_param('tp2_ratchet_compression_atr_slope_max', -0.01)
        )
        self.tp2_ratchet_compression_ema_gap_slope_max: float = float(
            self.config_accessor.get_risk_param('tp2_ratchet_compression_ema_gap_slope_max', -0.02)
        )
        # Optional trade-history compression signal. If available from telemetry,
        # compression_last2 >= min can also select COMPRESSION_DANGER. If absent,
        # it is ignored. This is a profile selector only, not a blocker.
        self.tp2_ratchet_compression_use_last2: bool = bool(
            self.config_accessor.get_risk_param('tp2_ratchet_compression_use_last2', True)
        )
        self.tp2_ratchet_compression_last2_min: int = int(
            self.config_accessor.get_risk_param('tp2_ratchet_compression_last2_min', 1)
        )
        self.tp2_ratchet_dynamic_refresh_enabled: bool = bool(
            self.config_accessor.get_risk_param('tp2_ratchet_dynamic_refresh_enabled', False)
        )
        self.tp2_ratchet_lock_profile_after_candidate: bool = bool(
            self.config_accessor.get_risk_param('tp2_ratchet_lock_profile_after_candidate', True)
        )
        self.tp2_ratchet_compression_trigger_points: float = float(
            self.config_accessor.get_risk_param('tp2_ratchet_compression_trigger_points', 2.5)
        )
        self.tp2_ratchet_compression_cap_points: float = float(
            self.config_accessor.get_risk_param('tp2_ratchet_compression_cap_points', 4.0)
        )
        self.tp2_ratchet_compression_min_duration_sec: float = float(
            self.config_accessor.get_risk_param('tp2_ratchet_compression_min_duration_sec', 5.0)
        )

        # High-volatility profile. Wider cap avoids cutting normal volatile pullbacks.
        self.tp2_ratchet_high_vol_profile_enabled: bool = bool(
            self.config_accessor.get_risk_param('tp2_ratchet_high_vol_profile_enabled', True)
        )
        self.tp2_ratchet_high_vol_atr_min: float = float(
            self.config_accessor.get_risk_param('tp2_ratchet_high_vol_atr_min', 0.70)
        )
        self.tp2_ratchet_high_vol_require_atr_expanding: bool = bool(
            self.config_accessor.get_risk_param('tp2_ratchet_high_vol_require_atr_expanding', True)
        )
        self.tp2_ratchet_high_vol_atr_slope_min: float = float(
            self.config_accessor.get_risk_param('tp2_ratchet_high_vol_atr_slope_min', 0.01)
        )
        self.tp2_ratchet_high_vol_trigger_points: float = float(
            self.config_accessor.get_risk_param('tp2_ratchet_high_vol_trigger_points', 3.5)
        )
        self.tp2_ratchet_high_vol_cap_points: float = float(
            self.config_accessor.get_risk_param('tp2_ratchet_high_vol_cap_points', 5.0)
        )
        self.tp2_ratchet_high_vol_min_duration_sec: float = float(
            self.config_accessor.get_risk_param('tp2_ratchet_high_vol_min_duration_sec', 5.0)
        )

        self._validate_tp2_ratchet_profile_config()

        self._cts_h_replay_state: Dict[str, Any] = {}
        
        # For metering daily trade count and other constraints
        self.daily_stats = {
            'trades_today': 0,
            'pnl_today': 0.0,
            'last_trade_time': None,
            'session_start_time': None
        }

        # Price-Above-Exit Filter state tracking
        self.price_above_exit_filter_enabled = self.config_accessor.get_risk_param("price_above_exit_filter_enabled")
        self.price_buffer_points = self.config_accessor.get_risk_param("price_buffer_points")
        self.filter_duration_seconds = self.config_accessor.get_risk_param("filter_duration_seconds")
        self.price_above_exit_use_price_condition = self.config_accessor.get_risk_param("price_above_exit_use_price_condition")
        self.price_above_exit_use_time_condition = self.config_accessor.get_risk_param("price_above_exit_use_time_condition")
        self.price_above_exit_release_mode = self.config_accessor.get_risk_param("price_above_exit_release_mode")
        
        # Phase 5:
        # PAE action-state mirrors are deleted.
        # Observer truth is shared exit history only.

        # Shared exit-pattern history (single source of truth for PAE / BSL / future consumers)
        self.exit_pattern_history_maxlen = 25
        self.exit_pattern_history: Deque[ExitPatternEvent] = deque(maxlen=self.exit_pattern_history_maxlen)
        self.last_exit_pattern_event: Optional[ExitPatternEvent] = None

        # Ã¢â€â‚¬Ã¢â€â‚¬ MFP (Momentum Failure Price) Filter Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬
        # Reference: HWM of the trade (entry_price, or TP1/TP2 if hit).
        # Runs independently alongside PAE. Both must pass for entry to proceed.
        self.mfp_enabled = self.config_accessor.get_risk_param("mfp_enabled")
        self.mfp_buffer_points = self.config_accessor.get_risk_param("mfp_buffer_points")
        self.mfp_filter_duration_seconds = self.config_accessor.get_risk_param("mfp_filter_duration_seconds")

        # MFP state Ã¢â‚¬â€ set on each adverse exit, reset on new position open
        self.mfp_price = None           # HWM of last adverse trade
        self.mfp_time = None            # Timestamp of that exit

        # TP hit tracking Ã¢â‚¬â€ needed to compute HWM at exit time
        # Reset in open_long(); written in on_position_exit()
        self.mfp_tp1_was_hit = False
        self.mfp_tp1_exit_price = None
        self.mfp_tp2_was_hit = False
        self.mfp_tp2_exit_price = None

        # SL Regression configuration and state tracking
        self.sl_regression_enabled = self.config_accessor.get_risk_param("sl_regression_enabled")
        self.max_base_sl = self.config_accessor.get_risk_param("max_base_sl")
        self.min_base_sl = self.config_accessor.get_risk_param("min_base_sl")
        self.sl_regression_step = self.config_accessor.get_risk_param("sl_regression_step")
        self.sl_regression_window_minutes = self.config_accessor.get_risk_param("sl_regression_window_minutes")
        
        # SL Regression runtime state
        self.current_base_sl = self.max_base_sl  # Starts at max, reduces on SL exits
        self.last_sl_exit_time = None  # Timestamp of last SL exit (Trail or Base)
        
        # SL Position Sizing configuration and runtime state
        # Read from frozen config (SSOT). Fail-fast if missing.
        self.sl_position_sizing_enabled = self.config_accessor.get_risk_param('sl_position_sizing_enabled')
        # New config key name (SSOT): SL_position_size_pct
        self.SL_position_size_pct = self.config_accessor.get_risk_param('SL_position_size_pct')
        self.sl_position_sizing_duration_seconds = self.config_accessor.get_risk_param('sl_position_sizing_duration_seconds')

        # Runtime state for SL Position Sizing
        self.last_sl_position_sizing_exit_time = None  # Timestamp of last SL exit used for sizing
        self.is_position_sizing_reduced = False

        # Validate ranges (fail-fast)
        sl_size_pct = float(self.SL_position_size_pct)  # type: ignore[arg-type]
        if not (0.0 <= sl_size_pct <= 100.0):
            raise ValueError(f"SL_position_size_pct must be 0-100, got {self.SL_position_size_pct}")
        sl_duration = int(self.sl_position_sizing_duration_seconds)  # type: ignore[arg-type]
        if not (30 <= sl_duration <= 3600):
            raise ValueError(f"sl_position_sizing_duration_seconds must be 30-3600s, got {self.sl_position_sizing_duration_seconds}")

        # Ã¢â€â‚¬Ã¢â€â‚¬ Minimal BSL precursor pre-entry sizing intervention (config-driven) Ã¢â€â‚¬Ã¢â€â‚¬
        # Detector computes a simple BSL risk score before entry evaluation.
        # Normal position sizing remains unchanged; if intervention triggers,
        # the final quantity is reduced to the configured percentage of normal size.
        self.bsl_precursor_sizing_enabled = bool(self.config_accessor.get_risk_param('bsl_precursor_sizing_enabled'))
        self.bsl_precursor_level1_enabled = bool(self.config_accessor.get_risk_param('bsl_precursor_level1_enabled'))
        self.bsl_precursor_level1_trigger_bucket = str(self.config_accessor.get_risk_param('bsl_precursor_level1_trigger_bucket')).upper()
        self.bsl_precursor_level1_keep_size_pct = float(self.config_accessor.get_risk_param('bsl_precursor_level1_keep_size_pct'))
        self.bsl_precursor_level2_enabled = bool(self.config_accessor.get_risk_param('bsl_precursor_level2_enabled'))
        self.bsl_precursor_level2_trigger_bucket = str(self.config_accessor.get_risk_param('bsl_precursor_level2_trigger_bucket')).upper()
        self.bsl_precursor_level2_keep_size_pct = float(self.config_accessor.get_risk_param('bsl_precursor_level2_keep_size_pct'))
        self.bsl_precursor_early_session_minutes = int(self.config_accessor.get_risk_param('bsl_precursor_early_session_minutes', 60))
        self.bsl_precursor_audit_enabled = bool(self.config_accessor.get_logging_param('bsl_precursor_audit_enabled', False))
        self.bsl_next_setup_delay_min_seconds = int(self.config_accessor.get_risk_param('bsl_next_setup_delay_min_seconds', 10))
        self.bsl_next_setup_delay_max_seconds = int(self.config_accessor.get_risk_param('bsl_next_setup_delay_max_seconds', 90))

        if not (0 <= int(self.bsl_next_setup_delay_min_seconds) <= 300):
            raise ValueError(f"bsl_next_setup_delay_min_seconds must be 0-300, got {self.bsl_next_setup_delay_min_seconds}")
        if not (0 <= int(self.bsl_next_setup_delay_max_seconds) <= 600):
            raise ValueError(f"bsl_next_setup_delay_max_seconds must be 0-600, got {self.bsl_next_setup_delay_max_seconds}")
        if int(self.bsl_next_setup_delay_max_seconds) < int(self.bsl_next_setup_delay_min_seconds):
            raise ValueError(
                f"bsl_next_setup_delay_max_seconds must be >= bsl_next_setup_delay_min_seconds, got {self.bsl_next_setup_delay_max_seconds} < {self.bsl_next_setup_delay_min_seconds}"
            )

        valid_bsl_buckets = {'LOW', 'MEDIUM', 'HIGH'}
        if self.bsl_precursor_level1_trigger_bucket not in valid_bsl_buckets:
            raise ValueError(f"bsl_precursor_level1_trigger_bucket must be one of {sorted(valid_bsl_buckets)}, got {self.bsl_precursor_level1_trigger_bucket}")
        if self.bsl_precursor_level2_trigger_bucket not in valid_bsl_buckets:
            raise ValueError(f"bsl_precursor_level2_trigger_bucket must be one of {sorted(valid_bsl_buckets)}, got {self.bsl_precursor_level2_trigger_bucket}")
        for _name, _val in {
            'bsl_precursor_level1_keep_size_pct': self.bsl_precursor_level1_keep_size_pct,
            'bsl_precursor_level2_keep_size_pct': self.bsl_precursor_level2_keep_size_pct,
        }.items():
            _v = float(_val)
            if not (0.0 <= _v <= 100.0):
                raise ValueError(f"{_name} must be 0-100, got {_val}")
        if not (0 <= int(self.bsl_precursor_early_session_minutes) <= 180):
            raise ValueError(f"bsl_precursor_early_session_minutes must be 0-180, got {self.bsl_precursor_early_session_minutes}")

        # ===================================================================
        # ===== CLEAN BSL STATE MACHINE ===== (PATCHED)
        # ===================================================================
        # Exit sequence tracking (compatibility mirror; shared history is the source of truth)
        self.bsl_recent_exit_sequence: Deque[str] = deque(maxlen=5)
        # Timing
        self.bsl_last_exit_time: Optional[datetime] = None
        self.bsl_last_entry_delay_seconds: Optional[float] = None
        # Active reduction state (private; no strategy-side permission mirror fields)
        self._bsl_active_reduction_level: int = 0
        self._bsl_active_reduction_keep_pct: float = 100.0
        self._bsl_active_trigger_reason: str = "NONE"
        # One-shot TP1TP2 balanced trigger
        self.bsl_tp1tp2_balanced_pending: bool = False
        self.bsl_tp1tp2_context_flag: bool = False  # prior instability
        # Config (safe defaults)
        self.bsl_delay_min: int = int(self.config_accessor.get_risk_param('bsl_next_setup_delay_min_seconds', 10))
        self.bsl_delay_max: int = int(self.config_accessor.get_risk_param('bsl_next_setup_delay_max_seconds', 90))
        # Runtime state for empirical BSL precursor sizing
        self.current_bsl_risk_score: int = 0
        self.current_bsl_risk_bucket: str = 'LOW'
        self.current_bsl_intervention_triggered: bool = False
        self.current_bsl_intervention_level: int = 0
        self.current_bsl_size_keep_pct: float = 100.0
        self.current_bsl_detector_reasons: List[str] = []
        self.current_bsl_audit_context: Dict[str, Any] = {}
        self.current_bsl_trigger_reason: str = 'NONE'
        self.current_bsl_restoration_reason: str = 'NONE'  # Ã¢â€ Â CRITICAL FIX
        self.bsl_tl_streak: int = 0  # Ã¢â€ Â CRITICAL FIX
        self.bsl_clean_recovery_streak: int = 0  # Ã¢â€ Â CRITICAL FIX
        self.bsl_last_exit_outcome: Optional[str] = None  # Ã¢â€ Â CRITICAL FIX
        self.bsl_prev_exit_outcome: Optional[str] = None  # Ã¢â€ Â CRITICAL FIX
        self.bsl_precursor_last_bucket_minutes: int = int(self.config_accessor.get_risk_param('bsl_precursor_last_bucket_minutes', 30))
        self.bsl_precursor_early_bucket_multiplier: float = float(self.config_accessor.get_risk_param('bsl_precursor_early_bucket_multiplier', 0.85))
        self.bsl_precursor_last_bucket_multiplier: float = float(self.config_accessor.get_risk_param('bsl_precursor_last_bucket_multiplier', 0.95))
        
        # Modular trigger pattern lists
        self.bsl_trigger_patterns = self.config_accessor.get_risk_param('bsl_trigger_patterns', [])
        self.pae_trigger_patterns = self.config_accessor.get_risk_param('pae_trigger_patterns', [])
        self.reentry_trigger_patterns = self.config_accessor.get_risk_param('reentry_trigger_patterns', [])

        if not isinstance(self.bsl_trigger_patterns, (list, tuple)):
            raise ValueError("risk.bsl_trigger_patterns must be a list")
        if not isinstance(self.pae_trigger_patterns, (list, tuple)):
            raise ValueError("risk.pae_trigger_patterns must be a list")
        if not isinstance(self.reentry_trigger_patterns, (list, tuple)):
            raise ValueError("risk.reentry_trigger_patterns must be a list")

        
        # Adaptive Stop Loss
        self.base_sl_points = float(self.config_accessor.get_risk_param('base_sl_points', 12.0))
        self.adaptive_stop_loss_enabled = bool(
            self.config_accessor.get_risk_param('adaptive_stop_loss_enabled', False)
        )
        self.adaptive_stop_loss_default_points = float(
            self.config_accessor.get_risk_param('adaptive_stop_loss_default_points', self.base_sl_points)
        )
        self.adaptive_stop_loss_trigger_patterns = self.config_accessor.get_risk_param(
            'adaptive_stop_loss_trigger_patterns', []
        )
        self.current_adaptive_stop_loss_points: float = self.adaptive_stop_loss_default_points
        self.current_adaptive_stop_loss_reason: str = "DEFAULT"
        # ===================================================================

        # RAPID-FIRE SL DETECTION (Revenge Trading Prevention)
        # ===================================================================

        self.rapidfire_sl_detection_enabled = self.config_accessor.get_risk_param('rapidfire_sl_detection_enabled')
        self.rapidfire_sl_count_threshold = self.config_accessor.get_risk_param('rapidfire_sl_count_threshold')
        self.rapidfire_sl_time_window_seconds = self.config_accessor.get_risk_param('rapidfire_sl_time_window_seconds')
        self.rapidfire_sl_cooloff_seconds = self.config_accessor.get_risk_param('rapidfire_sl_cooloff_seconds')
        self.rapidfire_sl_min_notional_loss = self.config_accessor.get_risk_param('rapidfire_sl_min_notional_loss')
        self.rapidfire_sl_detection_logging_enabled = self.config_accessor.get_risk_param('rapidfire_sl_detection_logging_enabled')

        # Runtime state tracking
        self.sl_exit_history = deque()  # Deque of (timestamp, loss_amount) tuples
        self.rapidfire_sl_triggered = False  # Flag indicating we're in cool-off
        self.rapidfire_sl_trigger_time = None  # When the trigger occurred
        self.rapidfire_sl_count_in_window = 0  # Current count of SL hits in window

        # Validation (fail-fast)
        if self.rapidfire_sl_detection_enabled:
            if self.rapidfire_sl_count_threshold < 2 or self.rapidfire_sl_count_threshold > 10:
                raise ValueError(f"rapidfire_sl_count_threshold must be 2-10, got {self.rapidfire_sl_count_threshold}")
            if self.rapidfire_sl_time_window_seconds < 60:
                raise ValueError(f"rapidfire_sl_time_window_seconds must be >= 60s, got {self.rapidfire_sl_time_window_seconds}")
            if self.rapidfire_sl_cooloff_seconds < 60:
                raise ValueError(f"rapidfire_sl_cooloff_seconds must be >= 60s, got {self.rapidfire_sl_cooloff_seconds}")
            if self.rapidfire_sl_min_notional_loss < 0:
                raise ValueError(f"rapidfire_sl_min_notional_loss must be >= 0, got {self.rapidfire_sl_min_notional_loss}")
            
            logger.info(
                f"[RAPID-FIRE SL DETECTION] ENABLED\n"
                f"Count threshold: {self.rapidfire_sl_count_threshold} hits\n"
                f"Time window: {self.rapidfire_sl_time_window_seconds}s ({self.rapidfire_sl_time_window_seconds//60} min)\n"
                f"Cool-off period: {self.rapidfire_sl_cooloff_seconds}s ({self.rapidfire_sl_cooloff_seconds//60} min)\n"
                f"Min loss filter: Ã¢â€šÂ¹{self.rapidfire_sl_min_notional_loss:.2f}"
            )
        else:
            logger.info("[RAPID-FIRE SL DETECTION] Disabled")

        # ===================================================================
        # SUPPORT & RESISTANCE DETECTION
        # ===================================================================
        sr_config = self.config_accessor.get_risk_param('support_resistance')
        self.sr_enabled = sr_config['enabled']
        self.sr_lookback = sr_config['lookback_ticks']
        self.sr_tolerance_mode = sr_config['tolerance_mode']
        self.sr_tolerance = sr_config['entry_tolerance'] if self.sr_tolerance_mode == 'fixed' else sr_config['entry_tolerance_percent']
        self.sr_tolerance_percent = sr_config['entry_tolerance_percent']
        self.sr_logging_enabled = sr_config['logging_enabled']
        self.sr_detector = SwingLevelDetector(lookback_ticks=self.sr_lookback)

        if self.sr_enabled:
            if self.sr_tolerance_mode == 'percentage':
                logger.info(
                    f"SupportResistance ENABLED | "
                    f"lookback={self.sr_lookback}ticks | "
                    f"tolerance_mode=PERCENTAGE | "
                    f"tolerance={self.sr_tolerance_percent}% of S/R range | "
                    f"logging={'ON' if self.sr_logging_enabled else 'OFF'}"
                )
            else:
                logger.info(
                    f"SupportResistance ENABLED | "
                    f"lookback={self.sr_lookback}ticks | "
                    f"tolerance_mode=FIXED | "
                    f"tolerance={self.sr_tolerance}pts | "
                    f"logging={'ON' if self.sr_logging_enabled else 'OFF'}"
                )
        else:
            logger.info("SupportResistance DISABLED")
        
        # ===============================================================
        # Entry EMA Separation Tracking (Generalized Entry Control)
        # ===============================================================
        self.entry_ema_sep_ok_ticks = 0  # Consecutive ticks where entry EMA sep persists

        # Session Loss Limit Configuration
        self.session_loss_limit_enabled = self.config_accessor.get_risk_param(
            'session_loss_limit_enabled'
        )
        self.session_loss_limit = self.config_accessor.get_risk_param(
            'session_loss_limit'
        )
        self.loss_limit_blocked = False  # Single flag to track blocking state
        
        # Fail-fast validation
        if self.session_loss_limit_enabled:
            if self.session_loss_limit <= 0:
                raise ValueError(f"session_loss_limit must be positive, got {self.session_loss_limit}")
        
        # DEBUG: Log SL Regression initialization
        if self.sl_regression_enabled:
            logger.warning(
                f"[SL REGRESSION] ENABLED - max={self.max_base_sl}, min={self.min_base_sl}, "
                f"step={self.sl_regression_step}, window={self.sl_regression_window_minutes}min"
            )
        else:
            logger.info("[SL REGRESSION] Disabled")

        # --- Dynamic Intra-Day Regime Filter ---
        self.dynamic_regime_filter_enabled = self.config_accessor.get_risk_param('dynamic_regime_filter_enabled')
        
        # CRITICAL: Initialize regime_enabled BEFORE it's used in the dependency check below
        # This prevents AttributeError when dynamic_regime_filter_enabled is True
        try:
            self.regime_enabled = self.config_accessor.get_regime_param('enabled')
        except KeyError:
            # Regime detection not configured - default to False
            self.regime_enabled = False

        # --- VR Tracker & Regime Storage Initialization ---
        self.vr_tracker = None
        self.regime_storage = None
        self.session_started = False
        self.session_date = None
        self.regime_validated = False
        self.current_regime = None
        self.vr_use_previous_session = False

        try:
            self.vr_use_previous_session = self.config_accessor.get_regime_param('vr_use_previous_session', True)
            vr_period = int(self.config_accessor.get_regime_param('vr_period_duration_seconds', 300))
            self.vr_tracker = IncrementalVRTracker(period_duration_seconds=vr_period)

            storage_path = self.config_accessor.get_regime_param('storage_path', None)
            if storage_path:
                from myQuant.utils.regime_storage import RegimeStorage
                self.regime_storage = RegimeStorage(storage_path)
        except Exception as e:
            logger.warning(f"VR data collection initialized without storage/regime: {e}")
        
        if self.dynamic_regime_filter_enabled:
            # Validate dependency - regime detection must be enabled
            if not self.regime_enabled:
                raise ValueError(
                    "dynamic_regime_filter_enabled requires regime_enabled=True. "
                    "Enable regime_detection.enabled in config first."
                )
            
            # Read parameters (fail-fast if missing - SSOT principle)
            self.dynamic_regime_choppy_threshold = self.config_accessor.get_risk_param('dynamic_regime_choppy_threshold')
            self.dynamic_regime_trending_threshold = self.config_accessor.get_risk_param('dynamic_regime_trending_threshold')
            self.dynamic_regime_min_tr_periods = self.config_accessor.get_risk_param('dynamic_regime_min_tr_periods')
            self.dynamic_regime_early_short_window = self.config_accessor.get_risk_param('dynamic_regime_early_short_window')
            self.dynamic_regime_early_switch_hour = self.config_accessor.get_risk_param('dynamic_regime_early_switch_hour')
            self.dynamic_regime_early_switch_minute = self.config_accessor.get_risk_param('dynamic_regime_early_switch_minute')
            
            # Validate ranges (fail-fast)
            if self.dynamic_regime_choppy_threshold <= 0:
                raise ValueError(
                    f"dynamic_regime_choppy_threshold must be positive, got {self.dynamic_regime_choppy_threshold}"
                )
            if self.dynamic_regime_min_tr_periods < 12:
                raise ValueError(
                    f"dynamic_regime_min_tr_periods must be >= 12, got {self.dynamic_regime_min_tr_periods}"
                )
            
            logger.info(
                f"[DYNAMIC REGIME FILTER] Enabled: "
                f"Choppy < {self.dynamic_regime_choppy_threshold}, "
                f"Early window: {self.dynamic_regime_early_short_window} periods (before {self.dynamic_regime_early_switch_hour:02d}:{self.dynamic_regime_early_switch_minute:02d}), "
                f"Normal window: {self.dynamic_regime_min_tr_periods} periods (after {self.dynamic_regime_early_switch_hour:02d}:{self.dynamic_regime_early_switch_minute:02d})"
            )
        else:
            logger.info("[DYNAMIC REGIME FILTER] Disabled")

        # --- Feature flags (read from validated frozen config; GUI is SSOT) ---
        # ALL parameters MUST exist in defaults.py - no fallbacks allowed
        self.use_ema_crossover = self.config_accessor.get_strategy_param('use_ema_crossover')
        self.use_macd = self.config_accessor.get_strategy_param('use_macd')
        self.use_vwap = self.config_accessor.get_strategy_param('use_vwap')
        self.use_rsi_filter = self.config_accessor.get_strategy_param('use_rsi_filter')
        self.use_htf_trend = self.config_accessor.get_strategy_param('use_htf_trend')
        self.use_bollinger_bands = self.config_accessor.get_strategy_param('use_bollinger_bands')
        self.use_atr = self.config_accessor.get_strategy_param('use_atr')
        
        # Initialize instrument SSOT parameters
        self.tick_size = float(self.config_accessor.get_current_instrument_param('tick_size'))  # type: ignore[arg-type]

        # Session/session exit config (populate using existing accessors)
        start_hour = int(self.config_accessor.get_session_param('start_hour'))  # type: ignore[arg-type]
        start_min = int(self.config_accessor.get_session_param('start_min'))  # type: ignore[arg-type]
        self.session_start = time(start_hour, start_min)
        end_hour = int(self.config_accessor.get_session_param('end_hour'))  # type: ignore[arg-type]
        end_min = int(self.config_accessor.get_session_param('end_min'))  # type: ignore[arg-type]
        self.session_end = time(end_hour, end_min)
        self.start_buffer_minutes = self.config_accessor.get_session_param('start_buffer_minutes')
        self.end_buffer_minutes = self.config_accessor.get_session_param('end_buffer_minutes')
        self._effective_session_end = session_exit_cutoff(config['session'])
        
        # L1 CACHE: Session times (bound-clock timezone safe)
        self.use_l1_session_cache = bool(
            self.config_accessor.get_session_param('use_l1_session_cache')
        )

        # Always use timezone safety when L1 enabled
        self.session_cache_timezone_safe = self.use_l1_session_cache

        # Cache session times if L1 enabled
        if self.use_l1_session_cache:
            # Cache as minutes from midnight in the bound market timezone
            self.session_start_minutes = (
                self.session_start.hour * 60 + self.session_start.minute
            )
            self.session_end_minutes = (
                self.session_end.hour * 60 + self.session_end.minute
            )
            
            logger.info(
                "L1 Cache enabled: session=%02d:%02d-%02d:%02d %s",
                self.session_start.hour,
                self.session_start.minute,
                self.session_end.hour,
                self.session_end.minute,
                market_timezone_name(),
            )
        else:
            # Not using L1 cache: will do full datetime comparison at runtime
            self.session_start_minutes = None
            self.session_end_minutes = None
            logger.info("L1 Cache disabled: using full datetime comparison (current behavior)")

        # Trading constraints
        self.max_positions_per_day = self.config_accessor.get_risk_param('max_positions_per_day')
        self.no_trade_start_minutes = self.config_accessor.get_session_param('no_trade_start_minutes')
        self.no_trade_end_minutes = self.config_accessor.get_session_param('no_trade_end_minutes')
        
        # Session Trade Blocks configuration
        self.trade_block_enabled = self.config_accessor.get_session_param('trade_block_enabled')
        self.trade_blocks = self.config_accessor.get_session_param('trade_blocks')

        # Clock SSOT was validated and bound before this strategy was built.
        # Do not create a second timezone object or permit a per-strategy one.
        tz_name = str(self.config_accessor.get_session_param('timezone'))
        if tz_name != market_timezone_name():
            raise ValueError(
                "Strategy timezone does not match the process clock SSOT: "
                f"{tz_name!r} != {market_timezone_name()!r}"
            )
        self.timezone = market_timezone()

        # Log session configuration via high-perf logger (concise lifecycle event)
        from . import indicators

        # Pillar 1: pure signal/indicator engine.
        self.instrumentation_enabled = False
        self.signal_generator = SignalGenerator(
            config_accessor=self.config_accessor,
            error_handler=None,
            timezone=self.timezone,
            instrumentation_enabled=self.instrumentation_enabled,
        )
        self.signal_generator.set_current_regime(self.current_regime)

        # Expose aliases consumed by other strategy modules.
        self.fast_ema = self.config_accessor.get_strategy_param('fast_ema')
        self.slow_ema = self.config_accessor.get_strategy_param('slow_ema')
        self.macd_fast = self.config_accessor.get_strategy_param('macd_fast')
        self.macd_slow = self.config_accessor.get_strategy_param('macd_slow')
        self.macd_signal = self.config_accessor.get_strategy_param('macd_signal')
        self.use_macd = self.config_accessor.get_strategy_param('use_macd')
        self.use_vwap = self.config_accessor.get_strategy_param('use_vwap')
        self.use_atr = self.config_accessor.get_strategy_param('use_atr')
        self.use_htf_trend = self.config_accessor.get_strategy_param('use_htf_trend')
        self.momentum_logging_enabled = self.config_accessor.get_risk_param('momentum_logging_enabled')
        self.momentum_log_every_n_ticks = self.config_accessor.get_risk_param('momentum_log_every_n_ticks')
        self.momentum_instant_lookback = int(self.config_accessor.get_risk_param('momentum_instant_velocity_lookback'))
        self.momentum_tracking_enabled = self.config_accessor.get_risk_param('momentum_tracking_enabled')
        self.momentum_decay_enabled = self.config_accessor.get_risk_param('momentum_decay_enabled')

        # Entry EMA Separation Configuration
        # ===============================================================
        self.entry_ema_separation_enabled = self.config_accessor.get_risk_param('entry_ema_separation_enabled')
        self.entry_ema_separation_threshold = self.config_accessor.get_risk_param('entry_ema_separation_threshold')
        self.entry_ema_persistence_ticks = self.config_accessor.get_risk_param('entry_ema_persistence_ticks')
        
        # Consecutive green bars are owned by SignalGenerator.
        self.consecutive_green_bars_required = self.config_accessor.get_strategy_param('consecutive_green_bars')
        self.last_bar_data = None
        
        # --- Control Base SL feature for dynamic green tick requirements ---
        try:
            self.control_base_sl_enabled = self.config_accessor.get_strategy_param('Enable_control_base_sl_green_ticks')
            self.base_sl_green_ticks = self.config_accessor.get_strategy_param('control_base_sl_green_ticks')
            self.last_exit_was_base_sl = False
            # Use existing consecutive_green_bars_required as normal threshold
            self.current_green_tick_threshold = self.consecutive_green_bars_required
        except KeyError as e:
            logger.error(f"Missing Control Base SL parameters: {e}")
            raise ValueError(f"Missing required Control Base SL parameter: {e}")
        
        # Set name and version
        self.name = "Modular Intraday Long-Only Strategy"
        self.version = "3.0"
        
        # Phase 0: Indicator warm-up period
        self.tick_count = 0
        self.min_warmup_ticks = self.config_accessor.get_strategy_param('min_warmup_ticks')
        self.warmup_complete = False
        
        # Phase 1: Performance instrumentation
        window_size = int(self.config_accessor.get('performance.instrumentation_window_size', 1000))  # type: ignore[arg-type]
        self.instrumentor = PerformanceInstrumentor(window_size=window_size)
        self.instrumentation_enabled = bool(self.config_accessor.get('performance.instrumentation_enabled', False))  # Read from config
        self.signal_generator.instrumentation_enabled = self.instrumentation_enabled
        if self.instrumentation_enabled:
            logger.info("[PHASE 1] Performance instrumentation ENABLED (window_size=%s)", window_size)
        else:
            logger.debug(f"Ã°Å¸â€Â¬ [PHASE 1] Performance instrumentation DISABLED")
        
        # Performance Baseline Measurement
        self.performance_baseline = {
            'tick_processing_time': deque(maxlen=1000),
        }
        
        # Phase 1: Logging profiler for overhead measurement
        measure_logging = bool(self.config_accessor.get_logging_param('measure_logging_overhead', True))  # type: ignore[arg-type]
        self.logging_profiler = LoggingProfiler(
            instrumentor=self.instrumentor,
            enabled=measure_logging
        )
        
        # Direction filter configuration
        self.market_open_price = None
        self.direction_filter_enabled = bool(self.config_accessor.get_risk_param("direction_filter_enabled"))  # type: ignore[arg-type]

        # === DIRECTION FILTER ENHANCEMENT ===
        self.direction_filter_use_highest_price = self.config_accessor.get_risk_param(
            'direction_filter_use_highest_price'
        )
        self.direction_filter_bucket_minutes = self.config_accessor.get_risk_param(
            'direction_filter_bucket_minutes'
        )
        self.direction_filter_reference_type = self.config_accessor.get_risk_param(
            'direction_filter_reference_type'
        )

        # Hybrid weights
        self.hybrid_highest_weight = self.config_accessor.get_risk_param(
            'direction_filter_hybrid_highest_weight'
        )
        self.hybrid_open_weight = self.config_accessor.get_risk_param(
            'direction_filter_hybrid_open_weight'
        )
        self.hybrid_average_weight = self.config_accessor.get_risk_param(
            'direction_filter_hybrid_average_weight'
        )

        logger.info(
            f"Direction Filter initialized | "
            f"enabled={self.direction_filter_enabled}, "
            f"use_highest_price={self.direction_filter_use_highest_price}, "
            f"bucket_minutes={self.direction_filter_bucket_minutes}"
        )
        
        # Initialize enhanced error handler
        # Convert MappingProxyType to dict for function that expects Dict
        config_dict = dict(config)  # type: ignore[arg-type]
        self.error_handler = create_error_handler_from_config(config_dict, "live_strategy")
        self.signal_generator.error_handler = self.error_handler

        # Session-level warmup initialization (generalized from ADF)
        self.session_warmup_minutes = float(self.config_accessor.get_session_param('startup_warmup_minutes'))
        self.session_start_time = None
        self.session_warmup_duration = timedelta(minutes=self.session_warmup_minutes)
        self.session_warmup_complete = False
        
        # --- Advanced Direction Filter (Loss Prevention - Velocity-Based) ---
        self.adv_direction_filter_enabled = self.config_accessor.get_risk_param('adv_direction_filter_enabled') # type: ignore
        # Momentum tracking (Phase 1: collect data) - MUST be initialized regardless of adv_direction_filter
        self.momentum_tracking_enabled = self.config_accessor.get_risk_param('momentum_tracking_enabled') # type: ignore
        self.momentum_decay_enabled = self.config_accessor.get_risk_param('momentum_decay_enabled') # type: ignore
        # CRITICAL: Initialize slow drift enabled flag regardless of ADF enabled state
        # This prevents AttributeError when accessed in _generate_signal_from_tick (line 2932)
        self.adv_slow_drift_enabled = self.config_accessor.get_risk_param('adv_direction_filter_slow_drift_enabled') # type: ignore
        self.adv_slow_blocking_enabled = self.config_accessor.get_risk_param('adv_direction_filter_slow_blocking_enabled') # type: ignore
        # BUG FIX: Also initialize SDG parameters and buffers regardless of ADF enabled state
        self.adv_slow_roc_period = self.config_accessor.get_risk_param("adv_direction_filter_slow_roc_period")
        self.adv_slow_drift_velocity = self.config_accessor.get_risk_param("adv_direction_filter_slow_drift_velocity")

        if self.adv_direction_filter_enabled:
            # ADF parameters - FAST horizon
            self.adv_roc_period = self.config_accessor.get_risk_param("adv_direction_filter_roc_period")
            self.adv_emergency_brake_velocity = self.config_accessor.get_risk_param("adv_direction_filter_emergency_brake_velocity")
            self.adv_max_downward_velocity = self.config_accessor.get_risk_param("adv_direction_filter_max_downward_velocity")
            self.adv_min_upward_velocity = self.config_accessor.get_risk_param("adv_direction_filter_min_upward_velocity")
            
            # Load parameters...
            roc_period = int(self.adv_roc_period)
            # SLOW horizon price buffer is owned by SignalGenerator (SSOT)

            # ATR Warmup Timer - BLOCK ALL TRADES until ATR converges
            # Start time will be set when session starts (not at initialization)
            self.adv_filter_start_time = None  # Set on first tick when session starts
            self.adv_filter_warmup_complete = False  # Track if activation has been logged
            
            roc_period_int = int(self.adv_roc_period)  # type: ignore[arg-type]
            logger.info(
                f"[ADVANCED DIRECTION FILTER - LOSS PREVENTION] Enabled\n"
                f"  ROC Period: {roc_period_int} ticks (~{roc_period_int // 12:.1f} min)\n"
                f"  Emergency Brake: {self.adv_emergency_brake_velocity}Ãƒ- ATR (blocks catastrophic moves)\n"
                f"  Max Downward: {self.adv_max_downward_velocity}Ãƒ- ATR (blocks high-velocity losses)\n"
                f"  Min Upward: {self.adv_min_upward_velocity}Ãƒ- ATR (DISABLED - preserves all winners)"
            )
        else:
            logger.info("[ADVANCED DIRECTION FILTER] Disabled")
        
        # Emit concise initialization event via high-perf logger
        self.perf_logger.session_start(f"Strategy initialized: {self.name} v{self.version}")
        # (Detailed indicator info intentionally not emitted via stdlib logger per standardization)

    def _normalize_exit(self, exit_reason: str) -> str:
        """Backward-compatible wrapper used by legacy debug paths."""
        return normalize_exit_outcome(str(exit_reason or ""))

    def _infer_exit_family(self, normalized_outcome: str) -> str:
        value = str(normalized_outcome or "").upper()

        if value.startswith("TP"):
            return "TP_FAMILY"
        if value in {"CTS1", "CTS2"}:
            return "CTS_PLAIN_FAMILY"
        if value in {"CTS1-S", "CTS2-S"}:
            return "CTSL_SOFT_FAMILY"
        if value in {"CTS1-H", "CTS2-H"}:
            return "CTSL_HARD_FAMILY"
        if value in {"CTS1-S", "CTS1-H", "CTS2-S", "CTS2-H", "BSL"}:
            return "ADVERSE_FAMILY"
        if value in {"CTS1-H", "CTS2-H", "BSL"}:
            return "SEVERE_FAMILY"
        return "OTHER_FAMILY"

    def _infer_cts_leg_from_outcome(self, normalized_outcome: str) -> Optional[int]:
        value = str(normalized_outcome or "").upper()
        if value.startswith("CTS1"):
            return 1
        if value.startswith("CTS2"):
            return 2
        return None

    def _infer_severity_tier_from_outcome(self, normalized_outcome: str) -> Optional[str]:
        value = str(normalized_outcome or "").upper()
        if value in {"CTS1", "CTS2"}:
            return "plain"
        if value in {"CTS1-S", "CTS2-S"}:
            return "soft"
        if value in {"CTS1-H", "CTS2-H"}:
            return "hard"
        if value == "BSL":
            return "collapse"
        return None

    def _compute_loss_points(self, entry_price: Optional[float], exit_price: Optional[float]) -> float:
        try:
            if entry_price is None or exit_price is None:
                return 0.0
            return max(0.0, float(entry_price) - float(exit_price))
        except Exception:
            return 0.0

    def _is_adverse_outcome(self, normalized_outcome: str) -> bool:
        return str(normalized_outcome or "").upper() in {"CTS1-S", "CTS1-H", "CTS2-S", "CTS2-H", "BSL"}

    def _is_severe_outcome(self, normalized_outcome: str) -> bool:
        return str(normalized_outcome or "").upper() in {"CTS1-H", "CTS2-H", "BSL"}

    def _record_exit_pattern_event(
        self,
        exit_reason: Optional[str],
        exit_price: Optional[float],
        exit_time: Optional[datetime],
        exit_info: Dict[str, Any]
    ) -> ExitPatternEvent:
        """Build and append one canonical exit-pattern event."""
        raw_exit_reason = str(exit_reason or "").strip()
        if raw_exit_reason.startswith("Strategy Signal: "):
            raw_exit_reason = raw_exit_reason[len("Strategy Signal: "):].strip()

        normalized_outcome = exit_info.get("broker_outcome") or normalize_exit_outcome(raw_exit_reason)
        entry_price = (
            float(exit_info.get('entry_price'))
            if exit_info.get('entry_price') is not None
            else None
        )
        exit_price_float = float(exit_price) if exit_price is not None else None
        loss_points = self._compute_loss_points(entry_price, exit_price_float)

        broker_order_ids = exit_info.get("broker_order_ids", ())
        event = ExitPatternEvent(
            raw_exit_reason=raw_exit_reason,
            normalized_outcome=normalized_outcome,
            normalized_family=self._infer_exit_family(normalized_outcome),
            exit_time=exit_time,
            exit_price=exit_price_float,
            entry_price=entry_price,
            pnl=None if broker_order_ids else float(exit_info.get('pnl', 0.0) or 0.0),
            loss_points=loss_points,
            cts_leg=self._infer_cts_leg_from_outcome(normalized_outcome),
            severity_tier=self._infer_severity_tier_from_outcome(normalized_outcome),
            was_adverse=self._is_adverse_outcome(normalized_outcome),
            was_severe=self._is_severe_outcome(normalized_outcome),
            position_id=exit_info.get('position_id'),
            is_final_exit=exit_info.get("is_final_exit") if broker_order_ids else None,
            quantity=exit_info.get("quantity") if broker_order_ids else None,
            remaining_quantity=exit_info.get("remaining_quantity") if broker_order_ids else None,
            gross_pnl=exit_info.get("gross_pnl") if broker_order_ids else None,
            broker_order_ids=broker_order_ids,
            flatten_requested_reason=exit_info.get("flatten_requested_reason") if broker_order_ids else None,
        )

        self.exit_pattern_history.append(event)
        self.last_exit_pattern_event = event

        pnl_display = "pending" if event.pnl is None else f"{event.pnl:.2f}"
        logger.info(
            f"[EXIT PATTERN] recorded | raw='{event.raw_exit_reason}' | norm={event.normalized_outcome} | "
            f"family={event.normalized_family} | tier={event.severity_tier} | "
            f"loss_pts={event.loss_points:.2f} | exit_price={event.exit_price} | "
            f"exit_time={event.exit_time} | pnl={pnl_display} | "
            f"tail={[e.normalized_outcome for e in list(self.exit_pattern_history)[-5:]]}"
        )
        return event

    def record_confirmed_live_exit(self, *, reason, price, at, **facts) -> None:
        """Publish broker-confirmed history without running paper settlement callbacks."""
        event = self._record_exit_pattern_event(reason, price, at, facts)
        logger.info(
            "[LIVE EXIT HISTORY] position=%s final=%s outcome=%s reason=%s orders=%s "
            "quantity=%s remaining=%s price=%s at=%s gross_pnl=%s net_pnl=pending flatten_requested=%s",
            event.position_id, event.is_final_exit, event.normalized_outcome, event.raw_exit_reason,
            event.broker_order_ids, event.quantity, event.remaining_quantity, event.exit_price,
            event.exit_time, event.gross_pnl, event.flatten_requested_reason,
        )

    def _get_recent_exit_pattern_events(self, lookback: int) -> List[ExitPatternEvent]:
        if lookback <= 0:
            return []
        return list(self.exit_pattern_history)[-lookback:]

    def _get_recent_normalized_exit_outcomes(self, lookback: int) -> List[str]:
        return [event.normalized_outcome for event in self._get_recent_exit_pattern_events(lookback)]

    def _exit_pattern_suffix_matches(self, pattern: List[str]) -> bool:
        if not pattern:
            return False
        recent = self._get_recent_normalized_exit_outcomes(len(pattern))
        return recent == pattern

    def _count_exit_outcome_in_window(self, outcome: str, lookback: int) -> int:
        return sum(1 for event in self._get_recent_exit_pattern_events(lookback) if event.normalized_outcome == outcome)

    def _count_legacy_ctsl_like_outcomes_in_window(self, lookback: int) -> int:
        """
        Compatibility helper for any legacy logic that still conceptually thinks in
        terms of 'CTSL'. Internally this now maps to canonical hard-tier CTS outcomes.
        """
        legacy_ctsl_equivalents = {"CTS1-H", "CTS2-H"}
        return sum(
            1
            for event in self._get_recent_exit_pattern_events(lookback)
            if str(event.normalized_outcome).upper() in legacy_ctsl_equivalents
        )

    def _get_matching_exit_events(self, lookback: int, outcome: Optional[str] = None) -> List[ExitPatternEvent]:
        events = self._get_recent_exit_pattern_events(lookback)
        if outcome is None:
            return events
        return [event for event in events if event.normalized_outcome == outcome]

    def _adverse_per_trade_last_n(self, lookback: int = 5) -> Optional[float]:
        """
        Compute the average adverse `loss_points` over the last `lookback` exit events.
        Returns None when there are no recent events.
        """
        try:
            events = self._get_recent_exit_pattern_events(lookback)
        except Exception:
            return None

        if not events:
            return None

        vals: List[float] = []
        for event in events:
            try:
                vals.append(float(event.loss_points or 0.0))
            except Exception:
                vals.append(0.0)

        return float(sum(vals)) / len(vals) if vals else None

    def _count_exit_outcomes_in_window(self, outcomes: List[str], lookback: int) -> int:
        """Count recent exit-pattern events whose normalized outcome is in the supplied family."""
        outcome_set = {str(x).upper() for x in outcomes}
        return sum(
            1
            for event in self._get_recent_exit_pattern_events(lookback)
            if str(event.normalized_outcome).upper() in outcome_set
        )

    def _resolve_trigger_pattern_family_outcomes(self, family_name: Optional[str]) -> List[str]:
        if not family_name:
            return []
        try:
            families = self.config_accessor.get_risk_param('trigger_pattern_families', {})
        except Exception:
            families = {}
        family_values = families.get(str(family_name), [])
        if not isinstance(family_values, (list, tuple)):
            return []
        return [str(x).upper() for x in family_values]

    def _get_pattern_window_outcomes(self, lookback: int) -> List[str]:
        return [str(event.normalized_outcome).upper() for event in self._get_recent_exit_pattern_events(lookback)]

    def _evaluate_count_in_window_pattern(self, pattern: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if not isinstance(pattern, dict):
            return None
        if not bool(pattern.get('enabled', True)):
            return None

        pattern_type = str(pattern.get('pattern_type', '')).strip().lower()
        if pattern_type != "count_in_window":
            return None

        lookback = int(pattern.get('lookback', 0) or 0)
        threshold = int(pattern.get('threshold', 0) or 0)
        if lookback <= 0 or threshold <= 0:
            return None

        outcomes: List[str] = []
        family_name = pattern.get('family')
        if family_name:
            outcomes = self._resolve_trigger_pattern_family_outcomes(str(family_name))
        elif isinstance(pattern.get('outcomes'), (list, tuple)):
            outcomes = [str(x).upper() for x in pattern.get('outcomes', [])]

        if not outcomes:
            return None

        window_outcomes = self._get_pattern_window_outcomes(lookback)
        outcome_set: Set[str] = set(outcomes)
        matched_outcomes = [o for o in window_outcomes if o in outcome_set]
        matched_count = len(matched_outcomes)

        if matched_count < threshold:
            return None

        return {
            "label": str(pattern.get('label', 'UNNAMED_PATTERN')).strip() or "UNNAMED_PATTERN",
            "pattern_type": "count_in_window",
            "family": str(family_name).strip() if family_name else "",
            "lookback": lookback,
            "threshold": threshold,
            "matched_count": matched_count,
            "matched_outcomes": matched_outcomes,
            "priority": int(pattern.get('priority', 0) or 0),
            "level": int(pattern.get('level', 0) or 0),
        }

    # -------------------------------------------------------------------
    # Observer -> Decider orchestration
    # -------------------------------------------------------------------
    def _build_entry_permission_runtime_context(self, timestamp: datetime, current_price: float) -> EntryContext:
        """
        Build observer facts via ContextBuilder and expose compatibility keys
        expected by EntryPermissionEngine.

        Cooldown / reclaim semantics are Decider-owned and must not come from
        ContextBuilder.
        """
        momentum_quality = self.signal_generator.get_momentum_quality()
        ctx = self.ctx_builder.build_context(
            current_time=timestamp,
            current_price=float(current_price),
            momentum_quality=float(momentum_quality),
            daily_trades=int(self.daily_stats.get('trades_today', 0)),
        )

        # Observer-only compatibility bridge.
        self.reentry_ema9_positive_streak = int(ctx.get("ema_positive_streak", 0) or 0)
        ctx["ema_positive"] = bool(self.reentry_ema9_positive_streak > 0)
        ctx["timestamp"] = timestamp
        ctx["danger_sequence"] = False
        return EntryContext(
            timestamp=timestamp,
            current_price=float(current_price),
            momentum_quality=float(ctx.get("momentum_quality", 0.0) or 0.0),
            ema_positive_streak=int(ctx.get("ema_positive_streak", 0) or 0),
            ema_positive=bool(ctx.get("ema_positive", False)),
            cooldown_active=bool(ctx.get("cooldown_active", False)),
            cooldown_cleared=bool(ctx.get("cooldown_cleared", True)),
            reclaim_ok=bool(ctx.get("reclaim_ok", True)),
            danger_sequence=bool(ctx.get("danger_sequence", False)),
            daily_trades=int(ctx.get("daily_trades", 0) or 0),
            last_failed_entry_price=ctx.get("last_failed_entry_price"),
            last_failed_exit_price=ctx.get("last_failed_exit_price"),
            last_bsl_entry_price=ctx.get("last_bsl_entry_price"),
            last_bsl_exit_time=ctx.get("last_bsl_exit_time"),
            metadata={},
        )
    def _refresh_authoritative_entry_permission_state(
        self,
        timestamp: datetime,
        current_price: float
    ) -> Dict[str, Any]:
        """
        Refresh controller state BEFORE raw entry qualification.
        This allows LOCKED / FRAGILE state to evolve even when upstream
        signal filters reject entries and evaluate_entry() is never reached.
        """
        ctx = self._build_entry_permission_runtime_context(timestamp, current_price)
        self.entry_permission_engine.update_runtime_context(ctx)
        # Pass 1 empirical EPE compatibility:
        # The new engine consumes EntryContext, not timestamp/price kwargs.
        refresh_info = self.entry_permission_engine.refresh_market_state(ctx)

        if refresh_info.get("changed"):
            logger.warning(
                "[EPE_REFRESH] changed=True | %s->%s | reason=%s",
                refresh_info.get("state_before"),
                refresh_info.get("state_after"),
                refresh_info.get("reason", ""),
            )
        elif str(refresh_info.get("state_after", "")).upper() in {"LOCKED", "FRAGILE"}:
            logger.warning(
                "[EPE_REFRESH] changed=False | state=%s | reason=%s",
                refresh_info.get("state_after"),
                refresh_info.get("reason", ""),
            )

        return refresh_info

    def _apply_bsl_precursor_sizing_to_decision(
        self,
        decision: EntryDecision,
    ) -> EntryDecision:
        """Apply the configured CTS1-density size reduction authoritatively.

        The empirical permission engine owns entry permission and the strategy
        owns only the independent, post-exit risk overlay.  Returning a new
        frozen ``EntryDecision`` keeps the executor contract intact: execution
        still receives one final lot count and PositionManager remains the only
        component that converts lots to broker quantity.
        """
        if not bool(getattr(decision, "allowed", False)):
            return decision
        if not bool(getattr(self, "bsl_precursor_sizing_enabled", False)):
            return decision

        keep_pct = float(getattr(self, "current_bsl_size_keep_pct", 100.0) or 100.0)
        keep_pct = max(1.0, min(100.0, keep_pct))
        requested_lots = max(0, int(getattr(decision, "lots", 0) or 0))
        if requested_lots <= 0 or keep_pct >= 100.0:
            return decision

        reduced_lots = max(1, int(math.floor(requested_lots * keep_pct / 100.0)))
        if reduced_lots >= requested_lots:
            return decision

        telemetry = dict(getattr(decision, "telemetry", {}) or {})
        telemetry.update(
            {
                "bsl_precursor_intervention": True,
                "bsl_precursor_intervention_level": int(
                    getattr(self, "current_bsl_intervention_level", 0) or 0
                ),
                "bsl_precursor_trigger_reason": str(
                    getattr(self, "current_bsl_trigger_reason", "NONE")
                ),
                "bsl_precursor_size_keep_pct": keep_pct,
                "bsl_precursor_requested_lots": requested_lots,
                "bsl_precursor_approved_lots": reduced_lots,
            }
        )
        base_scalar = float(getattr(decision, "size_scalar", 1.0) or 1.0)
        effective_scalar = base_scalar * (reduced_lots / requested_lots)
        reason = str(getattr(decision, "reason", "") or "").strip()
        reason = (
            f"{reason} | BSL_PRECURSOR_SIZE_DOWN: "
            f"{requested_lots}->{reduced_lots} lots "
            f"({keep_pct:.1f}% keep)"
        )
        return replace(
            decision,
            lots=reduced_lots,
            state="SIZE_DOWN",
            reason=reason,
            telemetry=telemetry,
            size_scalar=effective_scalar,
        )

    def _evaluate_authoritative_entry_permission(
        self,
        timestamp: datetime,
        current_price: float,
        base_lots: int
    ) -> EntryDecision:
        """
        Final authoritative decision path.
        State refresh should already have happened before raw entry
        qualification. This method only requests the final allow/lot/BSL
        decision.
        """
        ctx = self._build_entry_permission_runtime_context(timestamp, current_price)
        self.entry_permission_engine.update_runtime_context(ctx)
        entry_decision_id = uuid.uuid4().hex
        decision = self.entry_permission_engine.evaluate_entry(
            base_lots=int(base_lots),
            entry_decision_id=entry_decision_id,
            market_window=self._preentry_market_window, tick_count=self.tick_count,
            parent_review=self._review_parent,
        )
        try:
            if isinstance(decision.telemetry, dict):
                decision.telemetry["entry_decision_id"] = entry_decision_id
        except Exception:
            logger.exception("Failed to attach entry_decision_id to EntryDecision")

        if getattr(self, "_zones", None):
            decision = self._size_new_entry(decision, timestamp, current_price)
        decision = self._apply_bsl_precursor_sizing_to_decision(decision)
        if getattr(self, "_zones", None):
            self.entry_permission_engine.last_decision = decision

        telemetry = dict(getattr(decision, "telemetry", {}) or {})
        if bool(telemetry.get("entry_rule_matched")):
            self.entry_rule_match_count += 1
        if "rule_match_funnel" in telemetry or telemetry.get("entry_rules_evaluated"):
            self.entry_funnel["entry_rule_evaluations"] += 1
            if bool(telemetry.get("entry_rule_matched")):
                self.entry_funnel["entry_rule_matches"] += 1
        avoid_funnel = telemetry.get("avoid_rule_funnel")
        if isinstance(avoid_funnel, dict) and int(
            avoid_funnel.get("active_rule_count", 0) or 0
        ) > 0:
            self.entry_funnel["avoid_rule_evaluations"] += 1
            if avoid_funnel.get("matched_rule_ids"):
                self.entry_funnel["avoid_rule_matches"] += 1
        return decision

    def _review_parent(self, decision, context):
        # EPE calls this only for an otherwise allowed, new FILE_PAPER PARENT.
        # First trade is determined by actual opened positions, never veto counts.
        if not self.position_manager.entries_opened_on(context.timestamp):
            return None
        policy = self.config["file_policy"]
        window = self._preentry_market_window
        now, price = context.timestamp, context.current_price
        repeat = parent_protection.repeated_veto(self._last_parent_veto, window, self.tick_count, now, price)
        if repeat:
            return repeat
        self._last_parent_veto = None
        info = parent_protection.measure(window, now, price, self._entry_tool_history["momentum"], policy)
        if info["signal"] == "F33F" and policy["parent_veto"]["retain_f33f_on_repeat"]:
            self._last_parent_veto = self.tick_count, decision.telemetry["entry_decision_id"], now, price
        if info["signal"] or info["status"] != "measured":
            return info

        green = self.signal_generator.get_green_bars_count()
        slope = self._tool_slope_per_tick(self._entry_tool_history["atr"],
                                          lookback=policy["apple_recovery"]["slope_lookback"])
        candidate = parent_protection.weak_recovery(info, green, slope, policy)
        hold = parent_protection.reserve_hold(info, self._entry_tool_history["ema_gap"], policy)
        info["eligible_zone"] = "B"
        if not hold and not self._zones["special_reserve"]:
            hold = "reserve_disabled"
        if not hold:
            # One funding check for both the G2 exemption and the G3 allocation.
            # The plan belongs to this decision only. Never change either zone policy.
            manager = self.position_manager
            unit = manager.config_accessor.get_current_instrument_param("lot_size")
            stop = price - (decision.bsl_points if decision.bsl_points is not None else self.base_sl_points)
            plan = manager.zone_entry_size(price, stop, now, "A", lot_size=int(unit))
            info.update(ordinary=plan["ordinary_lots"], funded=plan["zone_lots"])
            if info["funded"] > info["ordinary"]:
                info["eligible_zone"] = "A"
                if decision.lots > info["ordinary"]:
                    decision.telemetry["zone_sizing"] = plan
                    info["reserve_reason"] = "additional_capacity"
                else:
                    info["reserve_reason"] = "permission_cap"
                return info
            hold = "no_extra_lot"
            if not candidate:
                # Equal ceilings already give the exact ordinary quantity, fees
                # and exposure. Only the zone and available cash differ.
                decision.telemetry["zone_sizing"] = dict(
                    plan, zone="B", zone_cash=min(plan["zone_cash"], plan["zone_risk_basis"]))
        info["reserve_reason"] = hold
        if candidate:
            info["signal"] = "F38_PARENT"
        return info

    def _size_new_entry(self, decision, timestamp, price):
        # Working BUY rechecks use evaluate_entry directly. Only a fresh
        # permission can receive an allocation, never a partial fill or retry.
        zone, self._last_apple_block = classify_zone(
            self._zones, self.config["empirical_entry_permission"]["apple_observation"],
            decision, self._preentry_market_window, self.tick_count, timestamp, self._last_apple_block)
        if zone is None:
            return decision
        manager = self.position_manager
        unit = (manager.contract_lot_size if self.config["data_source"]["kind"] == "BROKER_STREAM"
                else manager.config_accessor.get_current_instrument_param("lot_size"))
        stop = price - (decision.bsl_points if decision.bsl_points is not None else self.base_sl_points)
        plan = decision.telemetry.get("zone_sizing") if "parent_protection" in decision.telemetry else None
        if (zone == "C" and self.config.get("file_policy")
                and decision.telemetry.get("matched_entry_rule_id")
                == self.config["empirical_entry_permission"]["apple_observation"]["apple_target"]
                and manager.entries_opened_on(timestamp)):
            rule = self.config["file_policy"]["apple_recovery"]
            slope = self._tool_slope_per_tick(self._entry_tool_history["atr"], lookback=rule["slope_lookback"])
            recovery = apple_recovery.review_zone_c(
                self._preentry_market_window, timestamp, price, decision.telemetry.get("apple_protection") or {},
                slope, self._zones, rule)
            # Each fraction is applied to ordinary lots once. All three keep C's
            # opening loss ceiling. Only five valid non-hits can mean "absent".
            fraction, reason = self._zones["zone_c_fraction"], "zone_c"
            if recovery["restore"]:
                fraction, reason = rule["ordinary"], "restored"
            elif recovery["cohort"] == "absent":
                absent = self.config["file_policy"]["apple_absent"]
                history = self._entry_tool_history["momentum"]
                score = history[-1] if history else None
                if score is None or not 0 <= score <= 100:
                    score, reason = None, "missing_momentum"
                elif score >= absent["apple_min"]:
                    fraction, reason = absent["fraction"], "absent_momentum"
                recovery["momentum"] = score
            recovery.update(fraction=fraction, allocation_reason=reason)
            decision.telemetry["apple_recovery"] = recovery
            plan = manager.zone_entry_size(price, stop, timestamp, zone, lot_size=int(unit),
                                           apple_c_fraction=fraction)
        if plan is None:
            plan = manager.zone_entry_size(price, stop, timestamp, zone, lot_size=int(unit))
        lots = min(decision.lots, plan["zone_lots"])
        meta = dict(decision.telemetry, zone_sizing=plan, approved_lots=lots)
        if not lots:
            if self.config["execution"]["kind"] == "PAPER":
                manager.pause_if_daily_lot_unaffordable(price, stop, int(unit), timestamp)
            reason = "ZONE_SIZE_BELOW_ONE_LOT"
            meta.update(final_action="BLOCK", final_reason=reason, final_scalar=0.0)
            return replace(decision, allowed=False, lots=0, state="BLOCK", reason=reason,
                           size_scalar=0.0, telemetry=meta)
        scalar = lots / decision.lots
        meta["final_scalar"] = scalar
        return replace(decision, lots=lots, telemetry=meta, size_scalar=scalar)

    def _get_matching_exit_events_in_window(self, lookback: int, outcomes: List[str]) -> List[ExitPatternEvent]:
        """Return recent exit-pattern events whose normalized outcome is in the supplied family."""
        outcome_set = {str(x).upper() for x in outcomes}
        return [
            event
            for event in self._get_recent_exit_pattern_events(lookback)
            if str(event.normalized_outcome).upper() in outcome_set
        ]

    def _resolve_exit_anchor_price(self, events: List[ExitPatternEvent], mode: str = "max_exit_price") -> Optional[float]:
        prices = [event.exit_price for event in events if event.exit_price is not None]
        if not prices:
            return None
        if mode == "latest_exit_price":
            return prices[-1]
        return max(prices)

    def initialize_direction_filter_session(self, session_start: datetime):
        """
        Initialize/reset direction filter state at session start.
        
        Args:
            session_start: Session start timestamp (timezone-aware)
        """
        self.session_highest_price = None
        self.session_lowest_price = None
        self.session_average_price = None
        self.session_price_count = 0
        self.session_cumulative_price = 0.0
        self.session_start_time = session_start
        
        # Calculate bucket end time
        # Use configured bucket directly (no adaptivity)
        bucket_minutes = self.direction_filter_bucket_minutes
        
        self.bucket_end_time = session_start + timedelta(minutes=bucket_minutes)
        self.bucket_collection_active = True
        
        logger.debug(
            f"Direction Filter Session Reset | "
            f"Start={session_start.time()}, "
            f"Bucket Duration={bucket_minutes} min"
        )

    def _ensure_ist_time(self, current_time: datetime) -> datetime:
        """Ensure datetime is in the bound market timezone
        
        Args:
            current_time: datetime (may be naive or in any timezone)
            
        Returns:
            datetime guaranteed to be in the bound market timezone
        """
        if current_time.tzinfo is None:
            raise ValueError("Decision time must be timezone-aware")
        return to_market_time(current_time)

    def is_trading_session(self, current_time: datetime) -> bool:
        """Check if current time is within trading session
        
        Uses L1 cache if enabled (always timezone-safe)
        Falls back to datetime comparison if L1 disabled
        """
        # TIMEZONE SAFETY: Normalize through the clock SSOT before cache use.
        if self.use_l1_session_cache:
            current_time = self._ensure_ist_time(current_time)
            
            # Extract minutes from IST time
            current_minutes = current_time.hour * 60 + current_time.minute
            
            # Compare with cached minutes (with explicit None check for Pylance)
            if self.session_start_minutes is not None and self.session_end_minutes is not None:
                return self.session_start_minutes <= current_minutes <= self.session_end_minutes
            # This path should not be hit if use_l1_session_cache is True, but it satisfies the type checker.
            return False
        else:
            # Fallback: full datetime comparison (original behavior)
            return is_within_session(current_time, self.session_start, self.session_end)

    def is_within_trade_block(self, current_time: datetime) -> Tuple[bool, str]:
        """
        Check if current time is within any configured trade block period.
        
        Args:
            current_time: Current timestamp to check
            
        Returns:
            Tuple[bool, str]: (is_blocked, block_description)
                - is_blocked: True if within a trade block
                - block_description: String describing which block (for logging)
        """
        # Master switch check - fail-fast if disabled
        if not self.trade_block_enabled:
            return False, ""
        
        # Convert current time to minutes since midnight for comparison
        current_minutes = current_time.hour * 60 + current_time.minute
        
        # Check each configured block
        for idx, block in enumerate(self.trade_blocks):
            start_minutes = block['start_hour'] * 60 + block['start_min']
            end_minutes = block['end_hour'] * 60 + block['end_min']
            
            # Check if current time falls within this block
            if start_minutes <= current_minutes <= end_minutes:
                block_desc = (
                    f"Block #{idx + 1} "
                    f"({block['start_hour']:02d}:{block['start_min']:02d}-"
                    f"{block['end_hour']:02d}:{block['end_min']:02d})"
                )
                return True, block_desc
        
        return False, ""

    # Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬
    # Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬

    def can_enter_new_position(
        self,
        current_time: datetime,
        current_price: float,
        entry_health: FeedHealthSnapshot,
        *,
        continuing_entry: bool = False,
    ) -> bool:
        """
        Clean Micro-Scalping Entry Validation.
        Uses current tick state and authoritative entry gates.
        """
        gating_reasons = []
        session_gate_failed = False

        if self.entry_pause_reason is not None:
            gating_reasons.append(self.entry_pause_reason)

        if (
            not entry_health.entry_allowed
            or not entry_health.entry_streak_ready
        ):
            gating_reasons.append(
                entry_health.entry_reason
                or (
                    "Entry data warming "
                    f"{entry_health.consecutive_healthy_ticks}/"
                    f"{entry_health.required_healthy_ticks}"
                )
            )

        # 1. Trade Blocks (User-defined blackout periods)
        is_blocked, block_desc = self.is_within_trade_block(current_time)
        if is_blocked:
            session_gate_failed = True
            gating_reasons.append(f"Within trade block: {block_desc}")

        # 2. Session & Buffer Limits
        if not self.is_trading_session(current_time):
            session_gate_failed = True
            gating_reasons.append(f"Not in trading session (now={current_time.time()})")
        
        buffer_start, buffer_end = self.get_effective_session_times()
        if current_time.time() < buffer_start:
            session_gate_failed = True
            gating_reasons.append(f"Before buffer start ({current_time.time()} < {buffer_start})")
        if current_time.time() >= buffer_end:
            session_gate_failed = True
            gating_reasons.append(f"At or after buffer end ({current_time.time()} >= {buffer_end})")
            
        # Trade count and the standalone green-tick trigger authorize a new
        # trade. A working BUY already passed both at submission.
        if not continuing_entry:
            if self.daily_stats['trades_today'] >= self.max_positions_per_day:
                gating_reasons.append(f"Exceeded max trades: {self.daily_stats['trades_today']} >= {self.max_positions_per_day}")
            if not self._check_consecutive_green_ticks():
                gating_reasons.append(
                    f"Need {self.current_green_tick_threshold} green ticks, have {self.get_green_bars_count()}"
                )
        
        # 4. Session Loss Limit (Ultimate account protection)
        if getattr(self, "position_manager", None) is not None:
            risk_status = self.position_manager.daily_risk_status
            if risk_status.get("paused", False):
                gating_reasons.append(risk_status["reason"])

        if gating_reasons:
            self._pre_signal_audit[
                "session_gate_failed" if session_gate_failed else "strategy_not_ready"
            ] += 1
            reason_text = '; '.join(gating_reasons)
            if getattr(self.signal_generator, 'prev_tick_price', None):
                try:
                    symbol = self.config_accessor.get_instrument_param('symbol')
                    reason_text += f", {symbol} @ Ã¢â€šÂ¹{self.signal_generator.prev_tick_price}"
                except Exception:
                    pass
            
            self.perf_logger.entry_blocked(reason_text)
            return False
            
        return True

    def detect_volatility_regime(self) -> str:
        return self.signal_generator.detect_volatility_regime()

    def get_adf_thresholds_adaptive(self) -> Dict[str, float]:
        return self.signal_generator.get_adf_thresholds_adaptive()

    def _check_adf_slow_drift(self, current_atr: float) -> bool:
        """Delegates to SignalGenerator.check_slow_drift()."""
        return self.signal_generator.check_slow_drift(current_atr, self.tick_count)

    def check_advanced_direction_filter_dynamic(self, tick_dict: Dict[str, Any], timestamp: datetime) -> bool:
        """Delegates to SignalGenerator.check_fast_adf()."""
        return self.signal_generator.check_fast_adf(tick_dict)

    def check_session_loss_limit(self) -> bool:
        """
        Check if session loss exceeds limit.
        Returns True if can enter trade, False if blocked.
        Sets loss_limit_blocked flag on first trigger.
        """
        if not self.session_loss_limit_enabled:
            return True
        
        # Defensive check: position_manager should be set by trader.py
        if not hasattr(self, 'position_manager') or self.position_manager is None:
            logger.warning("[SESSION LOSS LIMIT] position_manager not available, skipping check")
            return True
        
        # Type checker doesn't understand hasattr check, but we've verified it exists
        pm = getattr(self, 'position_manager', None)
        if pm is None:
            return True
        session_loss = pm.daily_pnl
        
        # If loss (negative value) >= limit, block entry
        if session_loss <= -self.session_loss_limit:
            if not self.loss_limit_blocked:
                self.loss_limit_blocked = True
                logger.warning(
                    f"[SESSION LOSS LIMIT] Triggered: "
                    f"Ã¢â€šÂ¹{abs(session_loss):.2f} >= Ã¢â€šÂ¹{self.session_loss_limit:.2f}"
                )
            return False
        
        return True

    def get_effective_session_times(self):
        """
        Get effective session start and end times after applying buffers
        Returns tuple of (effective_start, effective_end) as time objects
        """
        effective_start = apply_buffer_to_time(
            self.session_start, self.start_buffer_minutes, is_start=True)
        return effective_start, self._effective_session_end

    def get_current_atr(self) -> Optional[float]:
        return self.signal_generator.get_current_atr()

    def should_exit_for_session(self, now: datetime) -> Tuple[bool, str]:
        """
        Check if positions should be exited based on user-defined session end and buffer
        
        Returns:
            Tuple[bool, str]: (should_exit, reason) - True if session ended with explanation
        """
        if not self.is_trading_session(now):
            return True, f"Outside trading session (current: {now.time().strftime('%H:%M:%S')}, session: {self.session_start.strftime('%H:%M')}-{self.session_end.strftime('%H:%M')})"
        
        # Get effective end time with buffer
        _, buffer_end = self.get_effective_session_times()
        
        if now.time() >= buffer_end:
            return True, (
                f"Session exit cutoff reached at {buffer_end:%H:%M} "
                f"({self.session_end:%H:%M} less {self.end_buffer_minutes} min)"
            )
        
        return False, ""

    def is_market_closed(self, current_time: datetime) -> bool:
        """Check if market is completely closed (after end time)"""
        return current_time.time() >= self.session_end

    def reset_incremental_trackers(self):
        """Re-init incremental trackers for deterministic runs."""
        self.signal_generator.reset_session_state()
        self.last_bar_data = None

    def reset_session_indicators(self):
        """Reset session-based indicators (like VWAP) for a new trading session."""
        self._preentry_market_window.reset()
        self._last_parent_veto = None
        self.signal_generator.reset_vwap()
        try:
            # Use perf_logger tick_debug for low-level debug in hot paths
            self.perf_logger.tick_debug(format_tick_message, get_tick_counter(), 0.0, None)
        except Exception:
            pass  # Suppress errors in session reset

    def _remember_completed_parent_targets(
        self, *, is_final_exit: bool, position_id: Any, exit_time: Any,
        normalized_outcome: str, tp1_closed_qty: Optional[float],
    ) -> None:
        """Remember the immediately preceding final position in this session."""
        if not is_final_exit or position_id is None or self.position_id != position_id:
            return
        entry_rule = self._active_position_management.get("entry_rule_id")
        if not entry_rule or not isinstance(exit_time, datetime):
            self._previous_completed_parent_targets = None
            return
        is_parent = entry_rule == "ENTRY_PARENT_EMA0275_040_ATR020_035_SHLT70"
        both_targets = normalized_outcome == "TP2" and (tp1_closed_qty or 0) > 0
        self._previous_completed_parent_targets = (exit_time, float(is_parent and both_targets))

    def _last_completed_setup_hit_tp2(self) -> bool:
        """Return True when the most recent completed setup exited through TP2.

        This deliberately uses the shared exit-pattern history rather than a
        new mirror state. It keeps TP2 as a precursor for trade management,
        not as an entry block or position-sizing signal.
        """
        event = getattr(self, "last_exit_pattern_event", None)
        if getattr(event, "is_final_exit", None) is False:
            event = next((item for item in reversed(self.exit_pattern_history)
                          if item.is_final_exit is True), None)
        return str(getattr(event, "normalized_outcome", "") or "").upper() == "TP2"

    def _coerce_int_or_none(self, value: Any) -> Optional[int]:
        try:
            if value is None:
                return None
            return int(float(value))
        except Exception:
            return None

    def _validate_tp2_ratchet_profile_config(self) -> None:
        """Fail fast on profile settings; keep the runtime branch simple."""
        if self.tp2_adverse_ratchet_profile_mode not in {"STATIC", "EMA_SLOPE_AWARE", "COMPRESSION_AWARE"}:
            raise ValueError(
                "tp2_adverse_ratchet_profile_mode must be STATIC, EMA_SLOPE_AWARE, or COMPRESSION_AWARE, "
                f"got {self.tp2_adverse_ratchet_profile_mode}"
            )

        triples = {
            "NORMAL": (
                self.tp2_adverse_ratchet_trigger_points,
                self.tp2_adverse_ratchet_cap_points,
                self.tp2_adverse_ratchet_min_trigger_duration_sec,
            ),
            "TRENDING_DOWN": (
                self.tp2_ratchet_trending_down_trigger_points,
                self.tp2_ratchet_trending_down_cap_points,
                self.tp2_ratchet_trending_down_min_duration_sec,
            ),
            "NORMAL_UP": (
                self.tp2_ratchet_normal_up_trigger_points,
                self.tp2_ratchet_normal_up_cap_points,
                self.tp2_ratchet_normal_up_min_duration_sec,
            ),
            "COMPRESSION_DANGER": (
                self.tp2_ratchet_compression_trigger_points,
                self.tp2_ratchet_compression_cap_points,
                self.tp2_ratchet_compression_min_duration_sec,
            ),
            "HIGH_VOLATILITY": (
                self.tp2_ratchet_high_vol_trigger_points,
                self.tp2_ratchet_high_vol_cap_points,
                self.tp2_ratchet_high_vol_min_duration_sec,
            ),
        }
        for profile, (trigger, cap, duration) in triples.items():
            if float(trigger) <= 0:
                raise ValueError(f"{profile} ratchet trigger must be > 0, got {trigger}")
            if float(cap) <= float(trigger):
                raise ValueError(f"{profile} ratchet cap must be > trigger, got {cap} <= {trigger}")
            if float(duration) < 0:
                raise ValueError(f"{profile} ratchet min duration must be >= 0, got {duration}")

    def _tp2_ratchet_profile_float(self, telemetry: Dict[str, Any], key: str, default: float = 0.0) -> float:
        try:
            value = telemetry.get(key, default)
            if value is None:
                return float(default)
            return float(value)
        except Exception:
            return float(default)

    def _tp2_ratchet_select_profile(self, telemetry: Dict[str, Any]) -> Dict[str, Any]:
        """
        Select a transparent Ratchet threshold profile.

        Revised minimal production hierarchy:
            1. TRENDING_DOWN      -> ema_gap_slope DOWN/STRONG_DOWN danger profile only
            2. NORMAL_UP          -> ema_gap_slope UP/STRONG_UP; Ratchet disabled by default
            3. FLAT/NORMAL        -> no TRENDING_DOWN treatment unless separately tested
            4. COMPRESSION_DANGER -> optional/report-only secondary profile
            5. NORMAL             -> fallback

        Prior TP2 remains the eligibility gate outside this method. Compression is
        not a blocker and is not the primary discriminator.
        """
        atr = self._tp2_ratchet_profile_float(telemetry, "atr", 0.0)
        ema_gap = self._tp2_ratchet_profile_float(telemetry, "ema_gap", 0.0)
        atr_slope_points = self._tp2_ratchet_profile_float(telemetry, "atr_slope_points", 0.0)
        ema_gap_slope_points = self._tp2_ratchet_profile_float(telemetry, "ema_gap_slope_points", 0.0)

        atr_slope_label = str(telemetry.get("atr_slope", "") or "").strip().upper()
        ema_gap_slope_label = str(telemetry.get("ema_gap_slope", "") or "").strip().upper()
        compression_last2 = self._coerce_int_or_none(telemetry.get("compression_last2"))

        # Normalize labels defensively. Some older logs use blanks; treat blank as UNKNOWN.
        if ema_gap_slope_label in {"STRONG DOWN", "STRONG_DOWN"}:
            ema_gap_slope_label = "STRONG_DOWN"
        elif ema_gap_slope_label in {"STRONG UP", "STRONG_UP"}:
            ema_gap_slope_label = "STRONG_UP"
        elif ema_gap_slope_label not in {"DOWN", "FLAT", "UP", "STRONG_DOWN", "STRONG_UP"}:
            ema_gap_slope_label = "UNKNOWN"

        atr_contracting = (
            atr_slope_label in {"DOWN", "STRONG_DOWN"}
            or atr_slope_points <= float(self.tp2_ratchet_compression_atr_slope_max)
        )
        atr_expanding = (
            atr_slope_label in {"UP", "STRONG_UP"}
            or atr_slope_points >= float(self.tp2_ratchet_high_vol_atr_slope_min)
        )
        ema_gap_tightening = (
            ema_gap_slope_label in {"DOWN", "STRONG_DOWN"}
            or ema_gap_slope_points <= float(self.tp2_ratchet_compression_ema_gap_slope_max)
        )

        atr_ema_compression_danger = (
            bool(self.tp2_ratchet_compression_profile_enabled)
            and atr > 0.0
            and atr <= float(self.tp2_ratchet_compression_atr_max)
            and (
                not bool(self.tp2_ratchet_compression_require_atr_contracting)
                or bool(atr_contracting)
            )
            and (
                not bool(self.tp2_ratchet_compression_require_ema_gap_tightening)
                or bool(ema_gap_tightening)
            )
        )
        last2_compression_danger = (
            bool(self.tp2_ratchet_compression_profile_enabled)
            and bool(getattr(self, "tp2_ratchet_compression_use_last2", False))
            and compression_last2 is not None
            and int(compression_last2) >= int(getattr(self, "tp2_ratchet_compression_last2_min", 1))
        )
        compression_danger = bool(atr_ema_compression_danger or last2_compression_danger)

        high_volatility = (
            bool(self.tp2_ratchet_high_vol_profile_enabled)
            and atr >= float(self.tp2_ratchet_high_vol_atr_min)
            and (
                not bool(self.tp2_ratchet_high_vol_require_atr_expanding)
                or bool(atr_expanding)
            )
        )

        # Confirmed empirical split:
        #   DOWN / STRONG_DOWN = TRENDING_DOWN danger profile.
        #   FLAT is not DOWN. It remains NORMAL/caution unless a separate
        #   FLAT-specific profile is later tested and enabled.
        ema_down_labels = {"DOWN", "STRONG_DOWN"}
        trending_down = (
            bool(getattr(self, "tp2_ratchet_trending_down_profile_enabled", True))
            and ema_gap_slope_label in ema_down_labels
            and (
                not bool(getattr(self, "tp2_ratchet_trending_down_require_atr_expanding", False))
                or bool(atr_expanding)
            )
        )
        normal_up = (
            bool(getattr(self, "tp2_ratchet_normal_up_profile_enabled", True))
            and ema_gap_slope_label in {"UP", "STRONG_UP"}
        )

        profile = "NORMAL"
        trigger = float(self.tp2_adverse_ratchet_trigger_points)
        cap = float(self.tp2_adverse_ratchet_cap_points)
        duration = float(self.tp2_adverse_ratchet_min_trigger_duration_sec)
        reason = "BASE_NORMAL_PROFILE"
        ratchet_enabled = True

        if self.tp2_adverse_ratchet_profile_mode in {"EMA_SLOPE_AWARE", "COMPRESSION_AWARE"}:
            if trending_down:
                profile = "TRENDING_DOWN"
                trigger = float(self.tp2_ratchet_trending_down_trigger_points)
                cap = float(self.tp2_ratchet_trending_down_cap_points)
                duration = float(self.tp2_ratchet_trending_down_min_duration_sec)
                reason = "EMA_GAP_SLOPE_DOWN_ONLY"
                ratchet_enabled = True
            elif normal_up:
                profile = "NORMAL_UP"
                trigger = float(self.tp2_ratchet_normal_up_trigger_points)
                cap = float(self.tp2_ratchet_normal_up_cap_points)
                duration = float(self.tp2_ratchet_normal_up_min_duration_sec)
                reason = "EMA_GAP_SLOPE_UP_DO_NOT_INTERFERE"
                ratchet_enabled = bool(getattr(self, "tp2_ratchet_normal_up_ratchet_enabled", False))
            elif compression_danger and bool(getattr(self, "tp2_ratchet_compression_profile_active", False)):
                profile = "COMPRESSION_DANGER"
                trigger = float(self.tp2_ratchet_compression_trigger_points)
                cap = float(self.tp2_ratchet_compression_cap_points)
                duration = float(self.tp2_ratchet_compression_min_duration_sec)
                reason = (
                    "COMPRESSION_LAST2"
                    if bool(last2_compression_danger) and not bool(atr_ema_compression_danger)
                    else "ATR_LOW_CONTRACTING_AND_EMA_GAP_TIGHTENING"
                )
                ratchet_enabled = True
            else:
                profile = "NORMAL"
                reason = "EMA_SLOPE_UNKNOWN_OR_COMPRESSION_REPORT_ONLY"
                ratchet_enabled = True

        return {
            "profile_mode": self.tp2_adverse_ratchet_profile_mode,
            "profile": profile,
            "profile_reason": reason,
            "ratchet_enabled": bool(ratchet_enabled),
            "trigger_points": trigger,
            "cap_points": cap,
            "min_duration_sec": duration,
            "trending_down": bool(trending_down),
            "normal_up": bool(normal_up),
            "compression_danger": bool(compression_danger),
            "atr_ema_compression_danger": bool(atr_ema_compression_danger),
            "last2_compression_danger": bool(last2_compression_danger),
            "high_volatility": bool(high_volatility),
            "atr": atr,
            "ema_gap": ema_gap,
            "atr_slope": atr_slope_label,
            "atr_slope_points": atr_slope_points,
            "ema_gap_slope": ema_gap_slope_label,
            "ema_gap_slope_points": ema_gap_slope_points,
            "atr_contracting": bool(atr_contracting),
            "atr_expanding": bool(atr_expanding),
            "ema_gap_tightening": bool(ema_gap_tightening),
            "compression_last2": compression_last2,
        }

    def _tp2_ratchet_profile_tightness(self, profile_info: Dict[str, Any]) -> Tuple[float, float, float]:
        """Lower values are tighter: cap first, then trigger, then duration."""
        return (
            float(profile_info.get("cap_points", self.tp2_adverse_ratchet_cap_points)),
            float(profile_info.get("trigger_points", self.tp2_adverse_ratchet_trigger_points)),
            float(profile_info.get("min_duration_sec", self.tp2_adverse_ratchet_min_trigger_duration_sec)),
        )

    def _tp2_ratchet_state_profile_info(self, state: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "profile_mode": state.get("tp2_adverse_ratchet_profile_mode", self.tp2_adverse_ratchet_profile_mode),
            "profile": state.get("tp2_adverse_ratchet_profile", "NORMAL"),
            "profile_reason": state.get("tp2_adverse_ratchet_profile_reason", "STATE_CURRENT_PROFILE"),
            "ratchet_enabled": bool(state.get("tp2_adverse_ratchet_profile_active", True)),
            "trigger_points": float(state.get("tp2_adverse_ratchet_trigger_points", self.tp2_adverse_ratchet_trigger_points)),
            "cap_points": float(state.get("tp2_adverse_ratchet_cap_points", self.tp2_adverse_ratchet_cap_points)),
            "min_duration_sec": float(state.get("tp2_adverse_ratchet_min_trigger_duration_sec", self.tp2_adverse_ratchet_min_trigger_duration_sec)),
            "compression_danger": bool(state.get("tp2_adverse_ratchet_compression_danger", False)),
            "atr_ema_compression_danger": bool(state.get("tp2_adverse_ratchet_atr_ema_compression_danger", False)),
            "last2_compression_danger": bool(state.get("tp2_adverse_ratchet_last2_compression_danger", False)),
            "high_volatility": bool(state.get("tp2_adverse_ratchet_high_volatility", False)),
            "atr": state.get("tp2_adverse_ratchet_atr"),
            "ema_gap": state.get("tp2_adverse_ratchet_ema_gap"),
            "atr_slope": state.get("tp2_adverse_ratchet_atr_slope"),
            "atr_slope_points": state.get("tp2_adverse_ratchet_atr_slope_points"),
            "ema_gap_slope": state.get("tp2_adverse_ratchet_ema_gap_slope"),
            "ema_gap_slope_points": state.get("tp2_adverse_ratchet_ema_gap_slope_points"),
            "atr_contracting": bool(state.get("tp2_adverse_ratchet_atr_contracting", False)),
            "atr_expanding": bool(state.get("tp2_adverse_ratchet_atr_expanding", False)),
            "ema_gap_tightening": bool(state.get("tp2_adverse_ratchet_ema_gap_tightening", False)),
            "compression_last2": state.get("tp2_adverse_ratchet_compression_last2"),
        }

    def _tp2_ratchet_apply_profile_to_state(
        self,
        state: Dict[str, Any],
        profile_info: Dict[str, Any],
        *,
        timestamp: Optional[datetime] = None,
        source: str = "ENTRY",
    ) -> bool:
        """Apply selected profile to current trade state. Returns True if profile changed."""
        old_profile = str(state.get("tp2_adverse_ratchet_profile", "") or "")
        old_trigger = state.get("tp2_adverse_ratchet_trigger_points")
        old_cap = state.get("tp2_adverse_ratchet_cap_points")
        old_duration = state.get("tp2_adverse_ratchet_min_trigger_duration_sec")

        state["tp2_adverse_ratchet_profile_mode"] = profile_info.get("profile_mode")
        state["tp2_adverse_ratchet_profile"] = profile_info.get("profile")
        state["tp2_adverse_ratchet_profile_reason"] = profile_info.get("profile_reason")
        state["tp2_adverse_ratchet_profile_active"] = bool(profile_info.get("ratchet_enabled", True))
        state["tp2_adverse_ratchet_trending_down"] = bool(profile_info.get("trending_down", False))
        state["tp2_adverse_ratchet_normal_up"] = bool(profile_info.get("normal_up", False))
        state["tp2_adverse_ratchet_compression_danger"] = bool(profile_info.get("compression_danger", False))
        state["tp2_adverse_ratchet_atr_ema_compression_danger"] = bool(profile_info.get("atr_ema_compression_danger", False))
        state["tp2_adverse_ratchet_last2_compression_danger"] = bool(profile_info.get("last2_compression_danger", False))
        state["tp2_adverse_ratchet_high_volatility"] = bool(profile_info.get("high_volatility", False))
        state["tp2_adverse_ratchet_atr"] = profile_info.get("atr")
        state["tp2_adverse_ratchet_ema_gap"] = profile_info.get("ema_gap")
        state["tp2_adverse_ratchet_atr_slope"] = profile_info.get("atr_slope")
        state["tp2_adverse_ratchet_atr_slope_points"] = profile_info.get("atr_slope_points")
        state["tp2_adverse_ratchet_ema_gap_slope"] = profile_info.get("ema_gap_slope")
        state["tp2_adverse_ratchet_ema_gap_slope_points"] = profile_info.get("ema_gap_slope_points")
        state["tp2_adverse_ratchet_atr_contracting"] = bool(profile_info.get("atr_contracting", False))
        state["tp2_adverse_ratchet_atr_expanding"] = bool(profile_info.get("atr_expanding", False))
        state["tp2_adverse_ratchet_ema_gap_tightening"] = bool(profile_info.get("ema_gap_tightening", False))
        state["tp2_adverse_ratchet_compression_last2"] = profile_info.get("compression_last2")
        state["tp2_adverse_ratchet_trigger_points"] = float(profile_info.get("trigger_points", self.tp2_adverse_ratchet_trigger_points))
        state["tp2_adverse_ratchet_cap_points"] = float(profile_info.get("cap_points", self.tp2_adverse_ratchet_cap_points))
        state["tp2_adverse_ratchet_min_trigger_duration_sec"] = float(profile_info.get("min_duration_sec", self.tp2_adverse_ratchet_min_trigger_duration_sec))
        state["tp2_adverse_ratchet_profile_last_update_time"] = timestamp
        state["tp2_adverse_ratchet_profile_last_update_source"] = source

        changed = (
            old_profile != str(state.get("tp2_adverse_ratchet_profile"))
            or old_trigger != state.get("tp2_adverse_ratchet_trigger_points")
            or old_cap != state.get("tp2_adverse_ratchet_cap_points")
            or old_duration != state.get("tp2_adverse_ratchet_min_trigger_duration_sec")
        )
        if changed:
            state["tp2_adverse_ratchet_profile_update_count"] = int(state.get("tp2_adverse_ratchet_profile_update_count") or 0) + 1
        return bool(changed)

    def _build_tp2_ratchet_live_telemetry(
        self,
        *,
        timestamp: datetime,
        current_price: float,
        updated_tick: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Build latest tick-level telemetry for dynamic Ratchet profile refresh."""
        tick = dict(updated_tick or {})
        atr_val = tick.get("atr")
        fast_ema_val = tick.get("fast_ema")
        slow_ema_val = tick.get("slow_ema")
        try:
            ema_gap_val = (
                float(fast_ema_val) - float(slow_ema_val)
                if fast_ema_val is not None and slow_ema_val is not None
                else tick.get("ema_gap")
            )
        except Exception:
            ema_gap_val = tick.get("ema_gap")

        state = getattr(self, "_cts_h_replay_state", {}) or {}
        try:
            entry_price = float(state.get("entry_price", current_price))
        except Exception:
            entry_price = float(current_price)
        adverse_now = max(0.0, float(entry_price) - float(current_price))

        try:
            momentum_quality = float(self.signal_generator.get_momentum_quality() or 0.0)
        except Exception:
            momentum_quality = 0.0

        snapshot = self._build_entry_tool_snapshot(
            timestamp=timestamp,
            current_price=float(current_price),
            atr=atr_val,
            ema_gap=ema_gap_val,
            momentum_quality=momentum_quality,
            adverse_points_recent_high=float(adverse_now),
            adverse_points_session_high=float(adverse_now),
            ema_fast=fast_ema_val,
            ema_slow=slow_ema_val,
        )

        atr_slope_label = (
            "UP" if snapshot.get("atr_expanding") is True
            else "DOWN" if snapshot.get("atr_contracting") is True
            else "FLAT"
        )
        ema_gap_slope_label = str(snapshot.get("ema_slope_direction") or "FLAT")

        return {
            "atr": atr_val,
            "ema_gap": ema_gap_val,
            "atr_slope": atr_slope_label,
            "atr_slope_points": snapshot.get("atr_slope_points"),
            "ema_gap_slope": ema_gap_slope_label,
            "ema_gap_slope_points": snapshot.get("ema_gap_slope_points"),
            "compression_last2": state.get("tp2_adverse_ratchet_compression_last2"),
        }

    def _refresh_tp2_ratchet_profile_for_tick(
        self,
        *,
        timestamp: datetime,
        current_price: float,
        updated_tick: Optional[Dict[str, Any]],
    ) -> None:
        """
        Refresh Ratchet profile during the open trade.

        Profile may update freely before a candidate starts. Once a candidate
        exists or Ratchet is armed, the profile can only tighten, not loosen.
        This keeps the workflow adaptive without making the current trade's risk
        guard move away after danger is already visible.
        """
        if not bool(getattr(self, "tp2_ratchet_dynamic_refresh_enabled", True)):
            return
        state = getattr(self, "_cts_h_replay_state", None)
        if not state:
            return
        if not bool(state.get("tp2_adverse_ratchet_previous_setup_hit_tp2", False)):
            return
        if bool(state.get("tp2_adverse_ratchet_fired", False)):
            return

        old_profile = self._tp2_ratchet_state_profile_info(state)

        # NORMAL_UP protection:
        # If the trade entered under NORMAL_UP, Ratchet is disabled by design
        # and must remain disabled for the life of this position. Do not allow
        # tick refresh to convert NORMAL_UP into TRENDING_DOWN later.
        if str(old_profile.get("profile", "")).strip().upper() == "NORMAL_UP":
            state["tp2_adverse_ratchet_profile_locked_reason"] = "LOCKED_NORMAL_UP_FOR_TRADE_LIFE"
            return

        live_telemetry = self._build_tp2_ratchet_live_telemetry(
            timestamp=timestamp,
            current_price=current_price,
            updated_tick=updated_tick,
        )
        new_profile = self._tp2_ratchet_select_profile(live_telemetry)

        candidate_active = state.get("tp2_ratchet_candidate_start_time") is not None
        candidate_seen = bool(state.get("tp2_ratchet_candidate_seen", False))
        ratchet_armed = bool(state.get("tp2_adverse_ratchet_armed", False))
        danger_started = bool(candidate_active or candidate_seen or ratchet_armed)

        apply_update = True
        if danger_started:
            if bool(getattr(self, "tp2_ratchet_lock_profile_after_candidate", False)):
                apply_update = False
            else:
                # After danger starts, only allow tightening.
                apply_update = self._tp2_ratchet_profile_tightness(new_profile) < self._tp2_ratchet_profile_tightness(old_profile)

        if not apply_update:
            return

        old_name = str(state.get("tp2_adverse_ratchet_profile", "NORMAL"))
        changed = self._tp2_ratchet_apply_profile_to_state(
            state,
            new_profile,
            timestamp=timestamp,
            source="TICK_REFRESH",
        )
        if changed:
            try:
                logger.warning(
                    "[TP2_RATCHET_TRIGGER_GATE] %s",
                    json.dumps(
                        {
                            "event": "TP2_RATCHET_TRIGGER_GATE",
                            "stage": "PROFILE_REFRESHED",
                            "timestamp": timestamp.isoformat() if hasattr(timestamp, "isoformat") else str(timestamp),
                            "entry_time": state.get("entry_time").isoformat() if hasattr(state.get("entry_time"), "isoformat") else str(state.get("entry_time") or ""),
                            "position_id": str(state.get("position_id") or ""),
                            "entry_decision_id": str(state.get("entry_decision_id") or getattr(self, "position_entry_decision_id", "") or ""),
                            "previous_profile": old_name,
                            "ratchet_profile_mode": state.get("tp2_adverse_ratchet_profile_mode"),
                            "ratchet_profile": state.get("tp2_adverse_ratchet_profile"),
                            "ratchet_profile_reason": state.get("tp2_adverse_ratchet_profile_reason"),
                            "ratchet_profile_active": bool(state.get("tp2_adverse_ratchet_profile_active", True)),
                            "trending_down": bool(state.get("tp2_adverse_ratchet_trending_down", False)),
                            "normal_up": bool(state.get("tp2_adverse_ratchet_normal_up", False)),
                            "compression_danger": bool(state.get("tp2_adverse_ratchet_compression_danger", False)),
                            "atr_ema_compression_danger": bool(state.get("tp2_adverse_ratchet_atr_ema_compression_danger", False)),
                            "last2_compression_danger": bool(state.get("tp2_adverse_ratchet_last2_compression_danger", False)),
                            "high_volatility": bool(state.get("tp2_adverse_ratchet_high_volatility", False)),
                            "atr": state.get("tp2_adverse_ratchet_atr"),
                            "ema_gap": state.get("tp2_adverse_ratchet_ema_gap"),
                            "atr_slope": state.get("tp2_adverse_ratchet_atr_slope"),
                            "atr_slope_points": state.get("tp2_adverse_ratchet_atr_slope_points"),
                            "ema_gap_slope": state.get("tp2_adverse_ratchet_ema_gap_slope"),
                            "ema_gap_slope_points": state.get("tp2_adverse_ratchet_ema_gap_slope_points"),
                            "threshold_points": state.get("tp2_adverse_ratchet_trigger_points"),
                            "cap_points": state.get("tp2_adverse_ratchet_cap_points"),
                            "min_duration_sec": state.get("tp2_adverse_ratchet_min_trigger_duration_sec"),
                            "candidate_seen": bool(state.get("tp2_ratchet_candidate_seen", False)),
                            "trigger_confirmed": bool(state.get("tp2_adverse_ratchet_confirmed", False)),
                        },
                        sort_keys=True,
                        default=str,
                    ),
                )
            except Exception:
                logger.exception("TP2 ratchet profile refresh audit log failed")

    def _reset_cts_h_replay_state(
        self,
        *,
        position_id: str,
        entry_time: datetime,
        entry_price: float,
        decision: EntryDecision,
    ) -> None:
        """Initialize per-trade CTS-H replay telemetry.

        This is observer-only. It records when a long trade first touches the
        hard adverse threshold and whether it subsequently recovers.
        """
        try:
            tp_points = self.config_accessor.get_risk_param('tp_points', [2.0, 5.0])
            tp1_points = float(tp_points[0]) if isinstance(tp_points, (list, tuple)) and tp_points else 2.0
        except Exception:
            tp1_points = 2.0

        telemetry = dict(getattr(decision, "telemetry", {}) or {})
        profile_info = self._tp2_ratchet_select_profile(telemetry)
        compression_last2 = profile_info.get("compression_last2")
        previous_setup_hit_tp2 = self._last_completed_setup_hit_tp2()
        # Ratchet eligibility is deliberately simple:
        # previous completed setup hit TP2.
        # The selected profile changes only arm/cap/persistence thresholds.
        compression0_ok = compression_last2 == 0  # audit only; not part of ratchet logic
        ratchet_reasons: List[str] = []
        if previous_setup_hit_tp2:
            ratchet_reasons.append("PREV_SETUP_TP2")
        else:
            ratchet_reasons.append("PREV_SETUP_NOT_TP2")
        tp2_ratchet_eligible = bool(self.tp2_adverse_ratchet_enabled) and bool(previous_setup_hit_tp2)
        tp2_ratchet_armed = False

        self._cts_h_replay_state = {
            "position_id": str(position_id),
            "entry_time": entry_time,
            "entry_price": float(entry_price),
            "tp1_points": float(tp1_points),
            "empirical_rule_id": telemetry.get("rule_id", telemetry.get("entry_profile_id")),
            "empirical_lot_multiplier": telemetry.get("lot_multiplier"),
            "empirical_requested_lots": telemetry.get("requested_lots"),
            "empirical_approved_lots": telemetry.get("approved_lots"),
            "tp2_adverse_ratchet_enabled": bool(self.tp2_adverse_ratchet_enabled),
            "tp2_adverse_ratchet_requires_compression0": False,
            "tp2_adverse_ratchet_eligible": bool(tp2_ratchet_eligible),
            "tp2_adverse_ratchet_armed": bool(tp2_ratchet_armed),
            "tp2_adverse_ratchet_previous_setup_hit_tp2": bool(previous_setup_hit_tp2),
            "tp2_adverse_ratchet_compression_last2": compression_last2,
            "tp2_adverse_ratchet_profile_mode": profile_info.get("profile_mode"),
            "tp2_adverse_ratchet_profile": profile_info.get("profile"),
            "tp2_adverse_ratchet_profile_reason": profile_info.get("profile_reason"),
            "tp2_adverse_ratchet_profile_active": bool(profile_info.get("ratchet_enabled", True)),
            "tp2_adverse_ratchet_trending_down": bool(profile_info.get("trending_down", False)),
            "tp2_adverse_ratchet_normal_up": bool(profile_info.get("normal_up", False)),
            "tp2_adverse_ratchet_compression_danger": bool(profile_info.get("compression_danger", False)),
            "tp2_adverse_ratchet_atr_ema_compression_danger": bool(profile_info.get("atr_ema_compression_danger", False)),
            "tp2_adverse_ratchet_last2_compression_danger": bool(profile_info.get("last2_compression_danger", False)),
            "tp2_adverse_ratchet_high_volatility": bool(profile_info.get("high_volatility", False)),
            "tp2_adverse_ratchet_atr": profile_info.get("atr"),
            "tp2_adverse_ratchet_ema_gap": profile_info.get("ema_gap"),
            "tp2_adverse_ratchet_atr_slope": profile_info.get("atr_slope"),
            "tp2_adverse_ratchet_atr_slope_points": profile_info.get("atr_slope_points"),
            "tp2_adverse_ratchet_ema_gap_slope": profile_info.get("ema_gap_slope"),
            "tp2_adverse_ratchet_ema_gap_slope_points": profile_info.get("ema_gap_slope_points"),
            "tp2_adverse_ratchet_atr_contracting": bool(profile_info.get("atr_contracting", False)),
            "tp2_adverse_ratchet_atr_expanding": bool(profile_info.get("atr_expanding", False)),
            "tp2_adverse_ratchet_ema_gap_tightening": bool(profile_info.get("ema_gap_tightening", False)),
            "tp2_adverse_ratchet_trigger_points": float(profile_info.get("trigger_points", self.tp2_adverse_ratchet_trigger_points)),
            "tp2_adverse_ratchet_cap_points": float(profile_info.get("cap_points", self.tp2_adverse_ratchet_cap_points)),
            "tp2_adverse_ratchet_reasons": list(ratchet_reasons),
            # TP2 ratchet trigger-gate telemetry.
            # Candidate = adverse touch while ratchet armed. Confirmation arms
            # only the current-trade ratchet; recovery state begins only if
            # the current trade exits as TP2 Ratchet.
            "tp2_adverse_ratchet_min_trigger_duration_sec": float(profile_info.get("min_duration_sec", self.tp2_adverse_ratchet_min_trigger_duration_sec)),
            "tp2_adverse_ratchet_confirmed": False,
            "tp2_adverse_ratchet_confirmed_time": None,
            "tp2_ratchet_candidate_seen": False,
            "tp2_ratchet_candidate_start_time": None,
            "tp2_ratchet_candidate_duration_sec": None,
            "tp2_ratchet_candidate_max_adverse": None,
            "tp2_ratchet_candidate_count": 0,
            "tp2_ratchet_trigger_rejected_reason": None,
            "tp2_ratchet_trigger_rejected_count": 0,
            "tp2_ratchet_last_candidate_rejected_time": None,
            # Backward-compatible aliases for existing ProcessLog/TP2Anal extractors.
            "tp2_adverse_ratchet_profile_entry_profile": profile_info.get("profile"),
            "tp2_adverse_ratchet_profile_update_count": 0,
            "tp2_adverse_ratchet_profile_last_update_time": entry_time,
            "tp2_adverse_ratchet_profile_last_update_source": "ENTRY",
            "tp2_adverse_ratchet_fired": False,
            "tp2_adverse_ratchet_exit_time": None,
            "tp2_adverse_ratchet_exit_price": None,
            "tp2_adverse_ratchet_adverse_points_at_exit": None,
            "cts_h_trigger_time": None,
            "cts_h_trigger_price": None,
            "points_at_trigger": None,
            "max_recovery_after_trigger": None,
            "whether_TP1_was_hit_after_trigger": False,
            "worst_price_after_trigger": None,
            "max_adverse_after_trigger": None,
            "time_to_minus_4_from_entry": None,
            "time_to_minus_4_5_from_entry": None,
            "time_to_minus_5_from_entry": None,
            "time_to_minus_5_5_from_entry": None,
            "time_to_minus_6_from_entry": None,
            "time_to_minus_7_from_entry": None,
            "price_after_15s": None,
            "recovery_after_15s": None,
            "price_after_30s": None,
            "recovery_after_30s": None,
            "price_after_45s": None,
            "recovery_after_45s": None,
            "price_after_60s": None,
            "recovery_after_60s": None,
            "time_to_first_0_5_recovery": None,
            "time_to_first_1_0_recovery": None,
            "time_to_TP1_after_trigger": None,
            "max_bounce_after_trigger": None,
            "ticks_after_trigger": 0,
        }

    def _update_cts_h_replay_state(self, *, timestamp: datetime, current_price: float) -> None:
        """Tick-level CTS-H replay observer.

        Ratchet arming/exit is handled in _check_tp2_adverse_ratchet_exit() so
        the current-trade protection rule remains single-owner and auditable.
        This observer only records adverse/recovery telemetry for analysis.
        """
        state = getattr(self, "_cts_h_replay_state", None)
        if not state:
            return
        try:
            entry_price = float(state.get("entry_price"))
            signed_points = float(current_price) - entry_price
            adverse_points = max(0.0, entry_price - float(current_price))
            entry_time = state.get("entry_time")
            try:
                seconds_after_entry = float((timestamp - entry_time).total_seconds()) if entry_time is not None else None
            except Exception:
                seconds_after_entry = None

            def _iso(value):
                if hasattr(value, "isoformat"):
                    return value.isoformat()
                return value

            def _mark_adverse_extension_thresholds() -> None:
                if seconds_after_entry is None:
                    return
                for threshold, key in (
                    (4.0, "time_to_minus_4_from_entry"),
                    (4.5, "time_to_minus_4_5_from_entry"),
                    (5.0, "time_to_minus_5_from_entry"),
                    (5.5, "time_to_minus_5_5_from_entry"),
                    (6.0, "time_to_minus_6_from_entry"),
                    (7.0, "time_to_minus_7_from_entry"),
                ):
                    if adverse_points >= threshold and state.get(key) is None:
                        state[key] = seconds_after_entry

            def _log_tp2_ratchet_gate(event_name: str, reason: Optional[str] = None) -> None:
                """Compact audit line for trigger-gate stages."""
                try:
                    logger.warning(
                        "[TP2_RATCHET_TRIGGER_GATE] %s",
                        json.dumps(
                            {
                                "event": "TP2_RATCHET_TRIGGER_GATE",
                                "stage": event_name,
                                "position_id": str(state.get("position_id") or ""),
                                "entry_decision_id": str(getattr(self, "position_entry_decision_id", "") or ""),
                                "timestamp": _iso(timestamp),
                                "entry_time": _iso(state.get("entry_time")),
                                "entry_price": round(float(entry_price), 2),
                                "current_price": round(float(current_price), 2),
                                "adverse_points": round(float(adverse_points), 2),
                                "threshold_points": round(float(state.get("tp2_adverse_ratchet_trigger_points", self.tp2_adverse_ratchet_trigger_points)), 2),
                                "min_duration_sec": round(float(state.get("tp2_adverse_ratchet_min_trigger_duration_sec", self.tp2_adverse_ratchet_min_trigger_duration_sec)), 2),
                                "candidate_seen": bool(state.get("tp2_ratchet_candidate_seen", False)),
                                "candidate_start_time": _iso(state.get("tp2_ratchet_candidate_start_time")),
                                "candidate_duration_sec": round(float(state["tp2_ratchet_candidate_duration_sec"]), 2) if state.get("tp2_ratchet_candidate_duration_sec") is not None else None,
                                "candidate_max_adverse": round(float(state["tp2_ratchet_candidate_max_adverse"]), 2) if state.get("tp2_ratchet_candidate_max_adverse") is not None else None,
                                "trigger_confirmed": bool(state.get("tp2_adverse_ratchet_confirmed", False)),
                                "trigger_rejected_reason": reason if reason is not None else state.get("tp2_ratchet_trigger_rejected_reason"),
                            },
                            sort_keys=True,
                            default=str,
                        ),
                    )
                except Exception:
                    logger.exception("TP2 recovery trigger-gate audit log failed")

            def _update_tp2_ratchet_trigger_gate() -> None:
                """Persistence-confirmed gate for current-trade TP2 ratchet arming."""
                if not bool(state.get("tp2_adverse_ratchet_armed", False)):
                    return
                if bool(state.get("tp2_adverse_ratchet_confirmed", False)):
                    return

                threshold = float(state.get("tp2_adverse_ratchet_trigger_points", self.tp2_adverse_ratchet_trigger_points))
                min_duration = float(state.get("tp2_adverse_ratchet_min_trigger_duration_sec", self.tp2_adverse_ratchet_min_trigger_duration_sec))
                is_adverse_candidate = adverse_points >= threshold

                if is_adverse_candidate:
                    start_time = state.get("tp2_ratchet_candidate_start_time")
                    if start_time is None:
                        state["tp2_ratchet_candidate_seen"] = True
                        state["tp2_ratchet_candidate_start_time"] = timestamp
                        state["tp2_ratchet_candidate_duration_sec"] = 0.0
                        state["tp2_ratchet_candidate_max_adverse"] = adverse_points
                        state["tp2_ratchet_candidate_count"] = int(state.get("tp2_ratchet_candidate_count") or 0) + 1
                        state["tp2_ratchet_trigger_rejected_reason"] = None
                        _log_tp2_ratchet_gate("CANDIDATE_SEEN")
                        duration = 0.0
                    else:
                        try:
                            duration = float((timestamp - start_time).total_seconds())
                        except Exception:
                            duration = 0.0
                        state["tp2_ratchet_candidate_duration_sec"] = duration
                        prev_max = state.get("tp2_ratchet_candidate_max_adverse")
                        state["tp2_ratchet_candidate_max_adverse"] = max(float(prev_max or 0.0), adverse_points)

                    if duration >= min_duration:
                        state["tp2_adverse_ratchet_confirmed"] = True
                        state["tp2_adverse_ratchet_confirmed_time"] = timestamp
                        state["tp2_ratchet_candidate_duration_sec"] = duration
                        state["tp2_ratchet_trigger_rejected_reason"] = None
                        _log_tp2_ratchet_gate("RATCHET_ARMED")
                    return

                # Candidate existed but adverse condition did not persist.
                if state.get("tp2_ratchet_candidate_start_time") is not None:
                    start_time = state.get("tp2_ratchet_candidate_start_time")
                    try:
                        duration = float((timestamp - start_time).total_seconds())
                    except Exception:
                        duration = state.get("tp2_ratchet_candidate_duration_sec") or 0.0
                    reason = "ADVERSE_RECOVERED_BEFORE_MIN_DURATION"
                    state["tp2_ratchet_candidate_duration_sec"] = duration
                    state["tp2_ratchet_trigger_rejected_reason"] = reason
                    state["tp2_ratchet_trigger_rejected_count"] = int(state.get("tp2_ratchet_trigger_rejected_count") or 0) + 1
                    state["tp2_ratchet_last_candidate_rejected_time"] = timestamp
                    _log_tp2_ratchet_gate("TRIGGER_REJECTED", reason=reason)
                    state["tp2_ratchet_candidate_start_time"] = None
                    state["tp2_ratchet_candidate_max_adverse"] = None

            _mark_adverse_extension_thresholds()
            _update_tp2_ratchet_trigger_gate()

            # Existing CTS-H replay raw trigger telemetry remains immediate-touch based.
            if state.get("cts_h_trigger_time") is None:
                if adverse_points >= float(self.cts_h_replay_trigger_points):
                    state["cts_h_trigger_time"] = timestamp
                    state["cts_h_trigger_price"] = float(current_price)
                    state["points_at_trigger"] = signed_points
                    state["max_recovery_after_trigger"] = signed_points
                    state["max_bounce_after_trigger"] = 0.0
                    state["worst_price_after_trigger"] = float(current_price)
                    state["max_adverse_after_trigger"] = adverse_points
                    state["ticks_after_trigger"] = 0
                    if signed_points >= float(state.get("tp1_points", 2.0)):
                        state["whether_TP1_was_hit_after_trigger"] = True
                        state["time_to_TP1_after_trigger"] = 0.0
                return

            state["ticks_after_trigger"] = int(state.get("ticks_after_trigger") or 0) + 1

            trigger_time = state.get("cts_h_trigger_time")
            trigger_price = float(state.get("cts_h_trigger_price"))
            try:
                seconds_after_trigger = float((timestamp - trigger_time).total_seconds()) if trigger_time is not None else None
            except Exception:
                seconds_after_trigger = None

            recovery_from_trigger = float(current_price) - trigger_price
            previous_worst_price = state.get("worst_price_after_trigger")
            if previous_worst_price is None:
                state["worst_price_after_trigger"] = float(current_price)
            else:
                state["worst_price_after_trigger"] = min(float(previous_worst_price), float(current_price))

            previous_max_adverse = state.get("max_adverse_after_trigger")
            if previous_max_adverse is None:
                state["max_adverse_after_trigger"] = adverse_points
            else:
                state["max_adverse_after_trigger"] = max(float(previous_max_adverse), adverse_points)
            _mark_adverse_extension_thresholds()

            previous_recovery = state.get("max_recovery_after_trigger")
            if previous_recovery is None:
                state["max_recovery_after_trigger"] = signed_points
            else:
                state["max_recovery_after_trigger"] = max(float(previous_recovery), signed_points)

            previous_bounce = state.get("max_bounce_after_trigger")
            if previous_bounce is None:
                state["max_bounce_after_trigger"] = recovery_from_trigger
            else:
                state["max_bounce_after_trigger"] = max(float(previous_bounce), recovery_from_trigger)

            if seconds_after_trigger is not None:
                for checkpoint_seconds in (15, 30, 45, 60):
                    price_key = f"price_after_{checkpoint_seconds}s"
                    recovery_key = f"recovery_after_{checkpoint_seconds}s"
                    if state.get(price_key) is None and seconds_after_trigger >= float(checkpoint_seconds):
                        state[price_key] = float(current_price)
                        state[recovery_key] = recovery_from_trigger

                if state.get("time_to_first_0_5_recovery") is None and recovery_from_trigger >= 0.5:
                    state["time_to_first_0_5_recovery"] = seconds_after_trigger
                if state.get("time_to_first_1_0_recovery") is None and recovery_from_trigger >= 1.0:
                    state["time_to_first_1_0_recovery"] = seconds_after_trigger

            if signed_points >= float(state.get("tp1_points", 2.0)):
                state["whether_TP1_was_hit_after_trigger"] = True
                if seconds_after_trigger is not None and state.get("time_to_TP1_after_trigger") is None:
                    state["time_to_TP1_after_trigger"] = seconds_after_trigger
        except Exception:
            logger.exception("CTS-H replay state update failed")


    # TP2 recovery state tracker removed.
    # Current-trade TP2 ratchet exit logic remains below; it does not create
    # future-entry sizing overlays.

    def _check_tp2_adverse_ratchet_exit(self, *, timestamp: datetime, current_price: float, updated_tick: Optional[Dict[str, Any]] = None) -> Optional[TradingSignal]:
        """Return CLOSE signal for the TP2 ratchet workflow.

        Required workflow only:
        1. Previous completed setup hit TP2 -> this current trade is eligible.
        2. Current trade adverse >= trigger_points starts/continues a candidate.
        3. Candidate must persist for min_trigger_duration_sec to arm ratchet.
        4. Once armed, current trade adverse >= cap_points closes as "Ratchet".

        Explicitly not part of this workflow:
        - Compression_Last2 gate
        - CTS-H trigger-time dependency
        - Future-entry sizing or blocking
        """
        if not bool(getattr(self, "tp2_adverse_ratchet_enabled", False)):
            return None

        state = getattr(self, "_cts_h_replay_state", None)
        if not state:
            return None
        if bool(state.get("tp2_adverse_ratchet_fired", False)):
            return None

        try:
            entry_price = float(state.get("entry_price"))
            current_price_f = float(current_price)
            cap_points = float(state.get("tp2_adverse_ratchet_cap_points", self.tp2_adverse_ratchet_cap_points))
            trigger_points = float(state.get("tp2_adverse_ratchet_trigger_points", self.tp2_adverse_ratchet_trigger_points))
            min_duration = float(state.get("tp2_adverse_ratchet_min_trigger_duration_sec", self.tp2_adverse_ratchet_min_trigger_duration_sec))
            adverse_points = max(0.0, entry_price - current_price_f)
        except Exception:
            return None

        # Eligibility is only previous completed setup hit configured full TP.
        if not bool(state.get("tp2_adverse_ratchet_previous_setup_hit_tp2", False)):
            return None

        # Refresh profile from latest tick-level ATR/EMA telemetry. Before danger
        # starts it may switch freely; after candidate/arm it may only tighten.
        self._refresh_tp2_ratchet_profile_for_tick(
            timestamp=timestamp,
            current_price=current_price_f,
            updated_tick=updated_tick,
        )

        # Re-read dynamic thresholds after possible profile refresh.
        cap_points = float(state.get("tp2_adverse_ratchet_cap_points", cap_points))
        trigger_points = float(state.get("tp2_adverse_ratchet_trigger_points", trigger_points))
        min_duration = float(state.get("tp2_adverse_ratchet_min_trigger_duration_sec", min_duration))

        # NORMAL_UP disables Ratchet for the life of the current trade.
        # Dynamic refresh must not re-enable Ratchet after an entry-time NORMAL_UP profile.
        if not bool(state.get("tp2_adverse_ratchet_profile_active", True)):
            return None

        def _iso(value):
            if hasattr(value, "isoformat"):
                return value.isoformat()
            return value

        def _log_gate(stage: str, *, rejected_reason: Optional[str] = None) -> None:
            try:
                logger.warning(
                    "[TP2_RATCHET_TRIGGER_GATE] %s",
                    json.dumps(
                        {
                            "event": "TP2_RATCHET_TRIGGER_GATE",
                            "stage": stage,
                            "timestamp": _iso(timestamp),
                            "entry_time": _iso(state.get("entry_time")),
                            "position_id": str(state.get("position_id") or ""),
                            "entry_decision_id": str(state.get("entry_decision_id") or getattr(self, "position_entry_decision_id", "") or ""),
                            "entry_price": round(entry_price, 2),
                            "current_price": round(current_price_f, 2),
                            "adverse_points": round(adverse_points, 2),
                            "threshold_points": round(trigger_points, 2),
                            "cap_points": round(cap_points, 2),
                            "min_duration_sec": round(min_duration, 2),
                            "ratchet_profile_mode": state.get("tp2_adverse_ratchet_profile_mode"),
                            "ratchet_profile": state.get("tp2_adverse_ratchet_profile"),
                            "ratchet_profile_reason": state.get("tp2_adverse_ratchet_profile_reason"),
                            "ratchet_profile_active": bool(state.get("tp2_adverse_ratchet_profile_active", True)),
                            "trending_down": bool(state.get("tp2_adverse_ratchet_trending_down", False)),
                            "normal_up": bool(state.get("tp2_adverse_ratchet_normal_up", False)),
                            "compression_danger": bool(state.get("tp2_adverse_ratchet_compression_danger", False)),
                            "atr_ema_compression_danger": bool(state.get("tp2_adverse_ratchet_atr_ema_compression_danger", False)),
                            "last2_compression_danger": bool(state.get("tp2_adverse_ratchet_last2_compression_danger", False)),
                            "high_volatility": bool(state.get("tp2_adverse_ratchet_high_volatility", False)),
                            "atr": round(float(state.get("tp2_adverse_ratchet_atr") or 0.0), 4),
                            "ema_gap": round(float(state.get("tp2_adverse_ratchet_ema_gap") or 0.0), 4),
                            "atr_slope": state.get("tp2_adverse_ratchet_atr_slope"),
                            "atr_slope_points": round(float(state.get("tp2_adverse_ratchet_atr_slope_points") or 0.0), 4),
                            "ema_gap_slope": state.get("tp2_adverse_ratchet_ema_gap_slope"),
                            "ema_gap_slope_points": round(float(state.get("tp2_adverse_ratchet_ema_gap_slope_points") or 0.0), 4),
                            "candidate_seen": bool(state.get("tp2_ratchet_candidate_seen", False)),
                            "candidate_start_time": _iso(state.get("tp2_ratchet_candidate_start_time")),
                            "candidate_duration_sec": round(float(state["tp2_ratchet_candidate_duration_sec"]), 2) if state.get("tp2_ratchet_candidate_duration_sec") is not None else None,
                            "candidate_max_adverse": round(float(state["tp2_ratchet_candidate_max_adverse"]), 2) if state.get("tp2_ratchet_candidate_max_adverse") is not None else None,
                            "trigger_confirmed": bool(state.get("tp2_adverse_ratchet_confirmed", False)),
                            "trigger_rejected_reason": rejected_reason if rejected_reason is not None else state.get("tp2_ratchet_trigger_rejected_reason"),
                            "profile_update_count": int(state.get("tp2_adverse_ratchet_profile_update_count") or 0),
                            "profile_last_update_source": state.get("tp2_adverse_ratchet_profile_last_update_source"),
                            "ratchet_exit": stage == "RATCHET_EXIT",
                        },
                        sort_keys=True,
                        default=str,
                    ),
                )
            except Exception:
                logger.exception("TP2 ratchet trigger-gate audit log failed")

        # Stage 1: adverse threshold starts/continues candidate until persistence is satisfied.
        if not bool(state.get("tp2_adverse_ratchet_armed", False)):
            if adverse_points < trigger_points:
                # Candidate existed but recovered before minimum duration completed.
                if state.get("tp2_ratchet_candidate_start_time") is not None:
                    start_time = state.get("tp2_ratchet_candidate_start_time")
                    try:
                        duration = float((timestamp - start_time).total_seconds())
                    except Exception:
                        duration = float(state.get("tp2_ratchet_candidate_duration_sec") or 0.0)
                    reason = "ADVERSE_RECOVERED_BEFORE_MIN_DURATION"
                    state["tp2_ratchet_candidate_duration_sec"] = duration
                    state["tp2_ratchet_trigger_rejected_reason"] = reason
                    state["tp2_ratchet_trigger_rejected_count"] = int(state.get("tp2_ratchet_trigger_rejected_count") or 0) + 1
                    state["tp2_ratchet_last_candidate_rejected_time"] = timestamp
                    # Reset only the active timer; retain counters/max for audit.
                    state["tp2_ratchet_candidate_start_time"] = None
                    _log_gate("TRIGGER_REJECTED", rejected_reason=reason)
                return None

            start_time = state.get("tp2_ratchet_candidate_start_time")
            if start_time is None:
                state["tp2_ratchet_candidate_seen"] = True
                state["tp2_ratchet_candidate_start_time"] = timestamp
                state["tp2_ratchet_candidate_duration_sec"] = 0.0
                state["tp2_ratchet_candidate_max_adverse"] = adverse_points
                state["tp2_ratchet_candidate_count"] = int(state.get("tp2_ratchet_candidate_count") or 0) + 1
                state["tp2_ratchet_trigger_rejected_reason"] = None
                duration = 0.0
                _log_gate("CANDIDATE_SEEN")
            else:
                try:
                    duration = float((timestamp - start_time).total_seconds())
                except Exception:
                    duration = 0.0
                state["tp2_ratchet_candidate_duration_sec"] = duration
                prev_max = float(state.get("tp2_ratchet_candidate_max_adverse") or 0.0)
                state["tp2_ratchet_candidate_max_adverse"] = max(prev_max, adverse_points)
    
            if duration < min_duration:
                return None

            # Persistence satisfied: ratchet is armed for this current trade.
            state["tp2_adverse_ratchet_armed"] = True
            state["tp2_adverse_ratchet_armed_time"] = timestamp
            state["tp2_adverse_ratchet_armed_price"] = current_price_f
            state["tp2_adverse_ratchet_adverse_points_at_arm"] = adverse_points
            state["tp2_adverse_ratchet_confirmed"] = True
            state["tp2_adverse_ratchet_confirmed_time"] = timestamp
            state["tp2_ratchet_candidate_duration_sec"] = duration

            logger.warning(
                "[TP2_RATCHET] ARMED | position_id=%s | entry=%.2f | price=%.2f | "
                "adverse=%.2f | trigger=%.2f | cap=%.2f | duration=%.2f | min_duration=%.2f",
                str(state.get("position_id")),
                entry_price,
                current_price_f,
                adverse_points,
                trigger_points,
                cap_points,
                duration,
                min_duration,
            )
            _log_gate("RATCHET_ARMED")

        # Stage 2: after arming, cap closes the current trade as Ratchet.
        if adverse_points < cap_points:
            return None

        state["tp2_adverse_ratchet_fired"] = True
        state["tp2_adverse_ratchet_exit_time"] = timestamp
        state["tp2_adverse_ratchet_exit_price"] = current_price_f
        state["tp2_adverse_ratchet_adverse_points_at_exit"] = adverse_points

        logger.warning(
            "[TP2_RATCHET] CLOSE | position_id=%s | entry=%.2f | price=%.2f | "
            "adverse=%.2f | trigger=%.2f | cap=%.2f | duration=%s | reasons=%s",
            str(state.get("position_id")),
            entry_price,
            current_price_f,
            adverse_points,
            trigger_points,
            cap_points,
            state.get("tp2_ratchet_candidate_duration_sec"),
            ";".join(str(x) for x in state.get("tp2_adverse_ratchet_reasons", []) or []),
        )
        _log_gate("RATCHET_EXIT")

        return TradingSignal(
            action="CLOSE",
            timestamp=timestamp,
            price=current_price_f,
            reason="Ratchet",
        )

    def _log_cts_h_replay_on_exit(self, *, exit_info: Dict[str, Any], exit_reason: str, exit_price: Any, exit_time: Any) -> None:
        """Emit one compact JSON replay record per position exit."""
        if not bool(getattr(self, "cts_h_replay_logging_enabled", False)):
            return
        state = getattr(self, "_cts_h_replay_state", None)
        if not state:
            return
        try:
            def _iso(value):
                if hasattr(value, "isoformat"):
                    return value.isoformat()
                return value

            entry_time = state.get("entry_time")
            entry_price = state.get("entry_price")
            exit_price_f = float(exit_price) if exit_price is not None else None
            event = {
                "event": "CTS_H_REPLAY",
                "position_id": str(exit_info.get("position_id") or state.get("position_id") or ""),
                "empirical_rule_id": state.get("empirical_rule_id"),
                "empirical_lot_multiplier": state.get("empirical_lot_multiplier"),
                "empirical_requested_lots": state.get("empirical_requested_lots"),
                "empirical_approved_lots": state.get("empirical_approved_lots"),
                "tp2_adverse_ratchet_enabled": bool(state.get("tp2_adverse_ratchet_enabled", False)),
                "tp2_adverse_ratchet_profile_mode": state.get("tp2_adverse_ratchet_profile_mode"),
                "tp2_adverse_ratchet_profile": state.get("tp2_adverse_ratchet_profile"),
                "tp2_adverse_ratchet_profile_reason": state.get("tp2_adverse_ratchet_profile_reason"),
                "tp2_adverse_ratchet_profile_active": bool(state.get("tp2_adverse_ratchet_profile_active", True)),
                "tp2_adverse_ratchet_trending_down": bool(state.get("tp2_adverse_ratchet_trending_down", False)),
                "tp2_adverse_ratchet_normal_up": bool(state.get("tp2_adverse_ratchet_normal_up", False)),
                "tp2_adverse_ratchet_compression_danger": bool(state.get("tp2_adverse_ratchet_compression_danger", False)),
                "tp2_adverse_ratchet_atr_ema_compression_danger": bool(state.get("tp2_adverse_ratchet_atr_ema_compression_danger", False)),
                "tp2_adverse_ratchet_last2_compression_danger": bool(state.get("tp2_adverse_ratchet_last2_compression_danger", False)),
                "tp2_adverse_ratchet_high_volatility": bool(state.get("tp2_adverse_ratchet_high_volatility", False)),
                "tp2_adverse_ratchet_atr": round(float(state["tp2_adverse_ratchet_atr"]), 4) if state.get("tp2_adverse_ratchet_atr") is not None else None,
                "tp2_adverse_ratchet_ema_gap": round(float(state["tp2_adverse_ratchet_ema_gap"]), 4) if state.get("tp2_adverse_ratchet_ema_gap") is not None else None,
                "tp2_adverse_ratchet_atr_slope": state.get("tp2_adverse_ratchet_atr_slope"),
                "tp2_adverse_ratchet_atr_slope_points": round(float(state["tp2_adverse_ratchet_atr_slope_points"]), 4) if state.get("tp2_adverse_ratchet_atr_slope_points") is not None else None,
                "tp2_adverse_ratchet_ema_gap_slope": state.get("tp2_adverse_ratchet_ema_gap_slope"),
                "tp2_adverse_ratchet_ema_gap_slope_points": round(float(state["tp2_adverse_ratchet_ema_gap_slope_points"]), 4) if state.get("tp2_adverse_ratchet_ema_gap_slope_points") is not None else None,
                "tp2_adverse_ratchet_requires_compression0": bool(state.get("tp2_adverse_ratchet_requires_compression0", True)),
                "tp2_adverse_ratchet_armed": bool(state.get("tp2_adverse_ratchet_armed", False)),
                "tp2_ratchet_candidate_seen": bool(state.get("tp2_ratchet_candidate_seen", False)),
                "tp2_ratchet_candidate_start_time": _iso(state.get("tp2_ratchet_candidate_start_time")),
                "tp2_ratchet_candidate_count": int(state.get("tp2_ratchet_candidate_count") or 0),
                "tp2_ratchet_trigger_rejected_reason": state.get("tp2_ratchet_trigger_rejected_reason"),
                "tp2_ratchet_trigger_rejected_count": int(state.get("tp2_ratchet_trigger_rejected_count") or 0),
                "tp2_ratchet_last_candidate_rejected_time": _iso(state.get("tp2_ratchet_last_candidate_rejected_time")),
                "tp2_adverse_ratchet_previous_setup_hit_tp2": bool(state.get("tp2_adverse_ratchet_previous_setup_hit_tp2", False)),
                "tp2_adverse_ratchet_compression_last2": state.get("tp2_adverse_ratchet_compression_last2"),
                "tp2_adverse_ratchet_profile_update_count": int(state.get("tp2_adverse_ratchet_profile_update_count") or 0),
                "tp2_adverse_ratchet_profile_last_update_source": state.get("tp2_adverse_ratchet_profile_last_update_source"),
                "tp2_adverse_ratchet_trigger_points": round(float(state["tp2_adverse_ratchet_trigger_points"]), 2) if state.get("tp2_adverse_ratchet_trigger_points") is not None else None,
                "tp2_adverse_ratchet_cap_points": round(float(state["tp2_adverse_ratchet_cap_points"]), 2) if state.get("tp2_adverse_ratchet_cap_points") is not None else None,
                "tp2_adverse_ratchet_min_trigger_duration_sec": round(float(state["tp2_adverse_ratchet_min_trigger_duration_sec"]), 2) if state.get("tp2_adverse_ratchet_min_trigger_duration_sec") is not None else None,
                "tp2_adverse_ratchet_confirmed": bool(state.get("tp2_adverse_ratchet_confirmed", False)),
                "tp2_adverse_ratchet_confirmed_time": _iso(state.get("tp2_adverse_ratchet_confirmed_time")),
                "tp2_ratchet_candidate_seen": bool(state.get("tp2_ratchet_candidate_seen", False)),
                "tp2_ratchet_candidate_start_time": _iso(state.get("tp2_ratchet_candidate_start_time")),
                "tp2_ratchet_candidate_duration_sec": round(float(state["tp2_ratchet_candidate_duration_sec"]), 2) if state.get("tp2_ratchet_candidate_duration_sec") is not None else None,
                "tp2_ratchet_candidate_max_adverse": round(float(state["tp2_ratchet_candidate_max_adverse"]), 2) if state.get("tp2_ratchet_candidate_max_adverse") is not None else None,
                "tp2_ratchet_candidate_count": int(state.get("tp2_ratchet_candidate_count") or 0),
                "tp2_ratchet_trigger_rejected_reason": state.get("tp2_ratchet_trigger_rejected_reason"),
                "tp2_ratchet_trigger_rejected_count": int(state.get("tp2_ratchet_trigger_rejected_count") or 0),
                "tp2_ratchet_last_candidate_rejected_time": _iso(state.get("tp2_ratchet_last_candidate_rejected_time")),
                "tp2_adverse_ratchet_reasons": list(state.get("tp2_adverse_ratchet_reasons", []) or []),
                "tp2_adverse_ratchet_fired": bool(state.get("tp2_adverse_ratchet_fired", False)),
                "tp2_adverse_ratchet_exit_time": _iso(state.get("tp2_adverse_ratchet_exit_time")),
                "tp2_adverse_ratchet_exit_price": round(float(state["tp2_adverse_ratchet_exit_price"]), 2) if state.get("tp2_adverse_ratchet_exit_price") is not None else None,
                "tp2_adverse_ratchet_adverse_points_at_exit": round(float(state["tp2_adverse_ratchet_adverse_points_at_exit"]), 2) if state.get("tp2_adverse_ratchet_adverse_points_at_exit") is not None else None,
                "entry_time": _iso(entry_time),
                "entry_price": round(float(entry_price), 2) if entry_price is not None else None,
                "cts_h_trigger_time": _iso(state.get("cts_h_trigger_time")),
                "cts_h_trigger_price": round(float(state["cts_h_trigger_price"]), 2) if state.get("cts_h_trigger_price") is not None else None,
                "points_at_trigger": round(float(state["points_at_trigger"]), 2) if state.get("points_at_trigger") is not None else None,
                "exit_time": _iso(exit_time),
                "exit_price": round(float(exit_price_f), 2) if exit_price_f is not None else None,
                "exit_reason": str(exit_reason),
                "max_recovery_after_trigger": round(float(state["max_recovery_after_trigger"]), 2) if state.get("max_recovery_after_trigger") is not None else None,
                "whether_TP1_was_hit_after_trigger": bool(state.get("whether_TP1_was_hit_after_trigger", False)),
                "worst_price_after_trigger": round(float(state["worst_price_after_trigger"]), 2) if state.get("worst_price_after_trigger") is not None else None,
                "max_adverse_after_trigger": round(float(state["max_adverse_after_trigger"]), 2) if state.get("max_adverse_after_trigger") is not None else None,
                "time_to_minus_4_from_entry": round(float(state["time_to_minus_4_from_entry"]), 2) if state.get("time_to_minus_4_from_entry") is not None else None,
                "time_to_minus_4_5_from_entry": round(float(state["time_to_minus_4_5_from_entry"]), 2) if state.get("time_to_minus_4_5_from_entry") is not None else None,
                "time_to_minus_5_from_entry": round(float(state["time_to_minus_5_from_entry"]), 2) if state.get("time_to_minus_5_from_entry") is not None else None,
                "time_to_minus_5_5_from_entry": round(float(state["time_to_minus_5_5_from_entry"]), 2) if state.get("time_to_minus_5_5_from_entry") is not None else None,
                "time_to_minus_6_from_entry": round(float(state["time_to_minus_6_from_entry"]), 2) if state.get("time_to_minus_6_from_entry") is not None else None,
                "time_to_minus_7_from_entry": round(float(state["time_to_minus_7_from_entry"]), 2) if state.get("time_to_minus_7_from_entry") is not None else None,
                "price_after_15s": round(float(state["price_after_15s"]), 2) if state.get("price_after_15s") is not None else None,
                "recovery_after_15s": round(float(state["recovery_after_15s"]), 2) if state.get("recovery_after_15s") is not None else None,
                "price_after_30s": round(float(state["price_after_30s"]), 2) if state.get("price_after_30s") is not None else None,
                "recovery_after_30s": round(float(state["recovery_after_30s"]), 2) if state.get("recovery_after_30s") is not None else None,
                "price_after_45s": round(float(state["price_after_45s"]), 2) if state.get("price_after_45s") is not None else None,
                "recovery_after_45s": round(float(state["recovery_after_45s"]), 2) if state.get("recovery_after_45s") is not None else None,
                "price_after_60s": round(float(state["price_after_60s"]), 2) if state.get("price_after_60s") is not None else None,
                "recovery_after_60s": round(float(state["recovery_after_60s"]), 2) if state.get("recovery_after_60s") is not None else None,
                "time_to_first_0_5_recovery": round(float(state["time_to_first_0_5_recovery"]), 2) if state.get("time_to_first_0_5_recovery") is not None else None,
                "time_to_first_1_0_recovery": round(float(state["time_to_first_1_0_recovery"]), 2) if state.get("time_to_first_1_0_recovery") is not None else None,
                "time_to_TP1_after_trigger": round(float(state["time_to_TP1_after_trigger"]), 2) if state.get("time_to_TP1_after_trigger") is not None else None,
                "max_bounce_after_trigger": round(float(state["max_bounce_after_trigger"]), 2) if state.get("max_bounce_after_trigger") is not None else None,
                "ticks_after_trigger": int(state.get("ticks_after_trigger") or 0),
            }
            logger.warning("[CTS_H_REPLAY] %s", json.dumps(event, sort_keys=True, default=str))
        except Exception:
            logger.exception("CTS-H replay exit log failed")
        finally:
            self._cts_h_replay_state = {}

    def on_position_closed(self, position_id: str, reason: str = "Unknown"):
        """
        Notify strategy that a position has been closed.
        CRITICAL: Resets position state to allow new entries.

        Two callers may fire for the same closure:
          1. position_manager.strategy_callback -> on_position_exit() (resets state first)
          2. trader's direct call               -> on_position_closed() (arrives second)

        When on_position_exit() already ran, self.position_id is None and
        self._last_exit_handled_position_id holds the ID. Treat that as a
        confirmed closure, not an unknown one.
        """
        try:
            _logger = logging.getLogger(__name__)

            if self.position_id == position_id:
                # Normal path: on_position_exit did NOT run first (e.g. manual
                # close or a code path that bypasses strategy_callback).
                self.in_position = False
                self.position_id = None
                self.position_entry_time = None
                self.position_entry_price = None
                _logger.debug(f"Strategy notified of position closure: {position_id} ({reason})")

            elif self._last_exit_handled_position_id == position_id:
                # Duplicate-notification path: on_position_exit already reset
                # state for this position. This is the expected sequence for
                # all risk-managed exits (TP / SL / Trail / CTS).
                # Clear the sentinel so it does not match a future spurious call.
                self._last_exit_handled_position_id = None
                _logger.debug(
                    f"on_position_closed: position {position_id} already handled "
                    f"by on_position_exit ({reason}) -- no-op"
                )

            else:
                # Genuinely unknown: neither active nor recently-reset.
                _logger.warning(
                    f"Position closure notification for unknown position: {position_id} "
                    f"(active={self.position_id}, last_handled={self._last_exit_handled_position_id}, "
                    f"reason={reason})"
                )
        except Exception:
            pass  # Never let logging errors stop trading

    def on_position_exit(self, exit_info: Dict):
        """
        Callback for position exits.
        Handles BOTH Control Base SL logic AND Price-Above-Exit Filter tracking.
        
        Args:
            exit_info: Dictionary containing exit details including exit_reason, exit_price, timestamp
        """
        try:
            # ------------------------------------------------------------------
            # CRITICAL SAFETY:
            # Never let strategy-side exit callback logic propagate back into
            # PositionManager close/finalization flow.
            # ------------------------------------------------------------------
            # CRITICAL: Reset position state to allow new entries
            position_id = exit_info.get('position_id')

            # Capture position context before clearing strategy-side state.
            # EPE exit processing and audit logs need the entry context even
            # after the live position mirror is reset.
            position_entry_time_before_reset = self.position_entry_time
            position_entry_price_before_reset = self.position_entry_price
            position_entry_decision_id_before_reset = self.position_entry_decision_id

            # Extract exit details before deciding whether this callback is a
            # partial exit leg or the final position close.  TP1 partial exits
            # must not clear strategy-side position identity, otherwise the
            # final exit loses entry_decision_id / entry_time / entry_price and
            # EXIT_ANALYSIS reuses a stale partial-exit snapshot.
            exit_reason = exit_info.get('exit_reason', '')
            exit_price = exit_info.get('exit_price')
            exit_time = exit_info["timestamp"]

            # Final/partial scope is resolved after the exit reason has been
            # normalized. Under the current default contract, position_id is the
            # controlling unit: TP1 scope follows actual quantity; TP2 is final
            # and closes the remainder (entry_qty - TP1_qty).
            is_final_exit = True
            closed_qty_for_exit = None
            remaining_qty_after_exit = None
            exit_scope_reason = "UNRESOLVED"
            position_entry_qty_for_exit = None
            tp1_closed_qty_for_exit = None

            entry_price_preview = exit_info.get('entry_price')
            if entry_price_preview is None:
                entry_price_preview = position_entry_price_before_reset
            try:
                if entry_price_preview is not None:
                    entry_price_preview = float(entry_price_preview)
            except Exception:
                entry_price_preview = None

            # HOTFIX: Strip "Strategy Signal: " prefix if present, to normalize exit reasons
            prefix_to_strip = "Strategy Signal: "
            if exit_reason.startswith(prefix_to_strip):
                exit_reason = exit_reason[len(prefix_to_strip):]

            self._log_cts_h_replay_on_exit(
                exit_info=exit_info,
                exit_reason=exit_reason,
                exit_price=exit_price,
                exit_time=exit_time,
            )

            current_exit_event = self._record_exit_pattern_event(
                exit_reason=exit_reason,
                exit_price=exit_price,
                exit_time=exit_time,
                exit_info=exit_info
            )

            (
                is_final_exit,
                closed_qty_for_exit,
                remaining_qty_after_exit,
                exit_scope_reason,
                position_entry_qty_for_exit,
                tp1_closed_qty_for_exit,
            ) = self._resolve_exit_scope_current_two_leg_default(
                exit_info=exit_info,
                position_id=position_id,
                normalized_outcome=current_exit_event.normalized_outcome,
            )

            try:
                self._log_exit_analysis(
                    exit_info=exit_info,
                    exit_event=current_exit_event,
                    position_entry_time=position_entry_time_before_reset,
                    position_entry_price=position_entry_price_before_reset,
                    entry_decision_id=position_entry_decision_id_before_reset,
                    is_final_exit=bool(is_final_exit),
                    closed_qty=closed_qty_for_exit,
                    remaining_qty=remaining_qty_after_exit,
                    exit_scope_reason=exit_scope_reason,
                    position_entry_qty=position_entry_qty_for_exit,
                    tp1_closed_qty=tp1_closed_qty_for_exit,
                )
            except Exception:
                logger.exception("EXIT_ANALYSIS logging failed")

            if (exit_info.get("confirmed_execution") and not exit_info["exit_order_completed"]
                    and not is_final_exit):
                # Report the actual reduction, but advance exit-driven strategy
                # state once the order completes or the position is flat.
                return

            if is_final_exit and getattr(self.entry_permission_engine, "c21_history", None) is not None:
                self.entry_permission_engine.record_completed_position(
                    position_id, exit_time, self.position_manager.completed_trades,
                )

            # A completed position replaces the prior sequence, including losses.
            # Capture before clearing position state. Partial exits do not replace it.
            self._remember_completed_parent_targets(
                is_final_exit=is_final_exit, position_id=position_id, exit_time=exit_time,
                normalized_outcome=current_exit_event.normalized_outcome,
                tp1_closed_qty=tp1_closed_qty_for_exit,
            )

            # Pass 1.3 authoritative controller input:
            # EPE owns all post-exit entry-permission state mutation.
            try:
                if exit_price is not None:
                    safe_exit_price = float(exit_price)
                else:
                    safe_exit_price = 0.0

                self.entry_permission_engine.on_exit(
                    # Raw exit_reason must be preserved so TP2RecoveryStateTracker
                    # can distinguish "TP2 Ratchet" from normal TP2 recovery.
                    exit_reason=exit_reason,
                    # Normalized outcome remains available for the broader EPE
                    # lifecycle / cooldown logic.
                    outcome=current_exit_event.normalized_outcome,
                    exit_price=safe_exit_price,
                    exit_time=exit_time,
                    entry_price=entry_price_preview,
                    entry_time=position_entry_time_before_reset,
                    duration_seconds=(
                        max(0.0, (exit_time - position_entry_time_before_reset).total_seconds())
                        if position_entry_time_before_reset is not None and exit_time is not None
                        else None
                    ),
                    position_id=position_id,
                    entry_decision_id=position_entry_decision_id_before_reset,
                )

            except Exception:
                logger.exception("EntryPermissionEngine.on_exit failed")

            # Only the final close clears active-position mirrors.  Partial TP
            # legs keep the strategy in-position so later final exits retain
            # entry identity and the exit snapshot continues to refresh.
            if is_final_exit and self.position_id == position_id:
                self.in_position = False
                self.position_id = None
                self.position_entry_time = None
                self.position_entry_price = None
                self.position_entry_decision_id = None
                self._active_position_management = {}
                self._early_management_price_history.clear()
                if position_id is not None:
                    self._exit_analysis_position_qty_by_id.pop(str(position_id), None)
                self._last_exit_handled_position_id = position_id
                logger.debug(f"Position state reset after final exit: {position_id}")
            elif not is_final_exit:
                if self._active_position_management:
                    self._active_position_management["reduce_applied"] = (
                        str(exit_reason).upper().startswith("CTS1-EARLY-REDUCE")
                        or bool(
                            self._active_position_management.get(
                                "reduce_applied", False
                            )
                        )
                    )
                logger.debug(
                    "Partial exit leg handled without clearing active position: "
                    f"position={position_id} closed_qty={closed_qty_for_exit} "
                    f"remaining_qty={remaining_qty_after_exit} reason={exit_reason}"
                )

        except Exception:
            logger.exception("on_position_exit failed unexpectedly; suppressing to protect PositionManager close flow")
            return

        # ===================================================================
        # RAPID-FIRE SL DETECTION: Record SL exits
        # ===================================================================
        
        if self.rapidfire_sl_detection_enabled:
            # Check if this is an SL exit (Trailing Stop or Base SL)
            if exit_reason in ["Trailing Stop", "Base SL", "Time Limit"] and exit_time is not None:
                # Get PnL from exit_info (passed by trader.py)
                pnl_loss = exit_info.get('pnl', 0.0)
                
                if pnl_loss != 0.0:
                    self._update_sl_exit_history(exit_time, pnl_loss)
                elif self.rapidfire_sl_detection_logging_enabled:
                    logger.warning(
                        f"[RAPID-FIRE SL] SL exit recorded but PnL not provided. "
                        f"Check exit_info dict in trader.py"
                    )
        
        # Pass 1.3+:
        # on_position_exit must not mutate strategy-side entry-permission state.
        # PAE local action state remains temporarily on liveStrategy, but its
        # activation/update must not happen from the exit callback anymore.
        # Full PAE observer cleanup is handled in a later phase.

        # Ã¢â€â‚¬Ã¢â€â‚¬ MFP (Momentum Failure Price) Filter Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬Ã¢â€â‚¬
        # Record TP hits so HWM can be computed at the time of adverse exit.
        if exit_reason == "Take Profit 1" and exit_price is not None:
            self.mfp_tp1_was_hit = True
            self.mfp_tp1_exit_price = exit_price

        elif exit_reason == "Take Profit 2" and exit_price is not None:
            self.mfp_tp2_was_hit = True
            self.mfp_tp2_exit_price = exit_price

        elif self.mfp_enabled and exit_reason in ["Trailing Stop", "Base SL", "Momentum Exit", "Time Limit"]:
            # Compute HWM: highest confirmed price reached before this adverse exit.
            # entry_price may have been cleared above; use exit_info as fallback.
            entry_px = exit_info.get('entry_price') or self.position_entry_price
            candidates = [entry_px or 0.0]
            if self.mfp_tp1_was_hit and self.mfp_tp1_exit_price is not None:
                candidates.append(self.mfp_tp1_exit_price)
            if self.mfp_tp2_was_hit and self.mfp_tp2_exit_price is not None:
                candidates.append(self.mfp_tp2_exit_price)

            self.mfp_price = max(candidates)
            self.mfp_time = exit_time

            logger.info(
                f"[MFP] Set: Ã¢â€šÂ¹{self.mfp_price:.2f} | "
                f"entry={entry_px} | "
                f"TP1={'hit @ ' + str(self.mfp_tp1_exit_price) if self.mfp_tp1_was_hit else 'not hit'} | "
                f"TP2={'hit @ ' + str(self.mfp_tp2_exit_price) if self.mfp_tp2_was_hit else 'not hit'} | "
                f"exit={exit_price} ({exit_reason}) | "
                f"block until > Ã¢â€šÂ¹{self.mfp_price + self.mfp_buffer_points:.2f} "
                f"or {self.mfp_filter_duration_seconds}s elapsed"
            )
        
        # SL Regression - Reduce Base SL after any SL exit
        if exit_reason in ["Trailing Stop", "Base SL", "Time Limit"] and exit_time is not None:
            if hasattr(self, "_reduce_base_sl_on_exit"):
                self._reduce_base_sl_on_exit(exit_time)

        # SL Position Sizing - activate reduced sizing after SL exits (trail or base)
        if exit_reason in ["Trailing Stop", "Base SL", "Time Limit", "Take Profit 2"] and self.sl_position_sizing_enabled:
            self.last_sl_position_sizing_exit_time = exit_time
            self.is_position_sizing_reduced = True
            logger.warning(
                f"SL Position Sizing activated: position size reduced to {self.SL_position_size_pct}% for {self.sl_position_sizing_duration_seconds}s"
            )

        self._update_bsl_precursor_from_exit(event=current_exit_event)
        # ===================================================================

        if self.bsl_precursor_audit_enabled:
            logger.warning(f"[BSL AUDIT DEBUG] Before audit log:")
            logger.warning(f"[BSL AUDIT DEBUG]   bsl_last_exit_outcome={self.bsl_last_exit_outcome}")
            logger.warning(f"[BSL AUDIT DEBUG]   bsl_prev_exit_outcome={self.bsl_prev_exit_outcome}")
            logger.warning(f"[BSL AUDIT DEBUG]   bsl_tp1tp2_balanced_pending={self.bsl_tp1tp2_balanced_pending}")
            logger.warning(f"[BSL AUDIT DEBUG]   bsl_active_reduction_level={self._bsl_active_reduction_level}")
            logger.warning(f"[BSL AUDIT DEBUG]   tp2_count_last3={self._count_exit_outcome_in_window('TP2', 3)}")
        if self.bsl_precursor_audit_enabled and self.current_bsl_audit_context:
            try:
                logger.info(
                    f"[BSL AUDIT EXIT] symbol={self.current_bsl_audit_context.get('symbol')} | "
                    f"entry_ts={self.current_bsl_audit_context.get('timestamp')} | exit_ts={exit_time} | "
                    f"entry={self.current_bsl_audit_context.get('entry_price')} | exit={exit_price} | "
                    f"risk={self.current_bsl_audit_context.get('risk_bucket')} score={self.current_bsl_audit_context.get('risk_score')} | "
                    f"level={self.current_bsl_audit_context.get('intervention_level')} | keep={self.current_bsl_audit_context.get('keep_pct')}% | "
                    f"trigger={self.current_bsl_audit_context.get('trigger_reason')} | restore={self.current_bsl_restoration_reason} | "
                    f"adaptive_sl={self.current_bsl_audit_context.get('adaptive_sl_points')} ({self.current_bsl_audit_context.get('adaptive_sl_reason')}) | "
                    f"base_qty={self.current_bsl_audit_context.get('base_quantity')} | final_qty={self.current_bsl_audit_context.get('final_quantity')} | "
                    f"exit_reason={exit_reason} | outcome={self.bsl_last_exit_outcome} | pnl={exit_info.get('pnl', 0.0)} | "
                    f"bsl_hit={1 if exit_reason == 'Base SL' else 0} | tp2_count_last3={self._count_exit_outcome_in_window('TP2', 3)} | "
                    f"reasons={','.join(self.current_bsl_audit_context.get('reasons', [])) if self.current_bsl_audit_context.get('reasons') else 'n/a'}"
                )
            except Exception:
                logger.exception('BSL audit exit logging failed')
            finally:
                self.current_bsl_audit_context = {}

        # Control Base SL Logic
        if not self.control_base_sl_enabled:
            return
        
        # CONTROL BASE SL LOGIC - Treat Base SL, Trailing Stop, and Time Limit as loss-inducing exits
        if exit_reason in ("Base SL", "Trailing Stop", "Time Limit", "Take Profit 2"):
            self.last_exit_was_base_sl = True
            logger.info("%s exit detected-next entry requires %s green ticks.", exit_reason, self.base_sl_green_ticks)
        elif exit_reason == "Take Profit":
            self.last_exit_was_base_sl = False
            logger.info("Profitable exit detected-threshold reset to %s green ticks.", self.consecutive_green_bars_required)

    def process_historical_data(self, data: pd.DataFrame) -> pd.DataFrame:
        """
        Process historical data maintaining incremental state.
        WARNING: Only use for initialization - live trading should use on_tick() exclusively.
        """
        if data is None or data.empty:
            return data

        # Process each tick maintaining incremental state (NO reset)
        return self.process_tick_or_bar(data)

    def _calculate_ema_separation(self, row) -> float:
        """
        Calculate separation between fast and slow EMA.
        Returns absolute difference (fast_ema - slow_ema).
        """
        try:
            fast_ema_col = self.config_accessor.get_strategy_param('fast_ema_col', 'fast_ema')
            slow_ema_col = self.config_accessor.get_strategy_param('slow_ema_col', 'slow_ema')
            
            fast_ema = None
            slow_ema = None
            
            if hasattr(row, 'get'):  # Dict-like
                fast_ema = row.get(fast_ema_col)
                slow_ema = row.get(slow_ema_col)
            elif hasattr(row, '__getitem__'):  # Series-like
                try:
                    if fast_ema_col in row.index:
                        fast_ema = row[fast_ema_col]
                    if slow_ema_col in row.index:
                        slow_ema = row[slow_ema_col]
                except (KeyError, TypeError):
                    pass 
            
            if fast_ema is None or slow_ema is None:
                return 0.0
            
            if hasattr(fast_ema, 'item'):
                fast_ema = float(fast_ema.item())
            elif hasattr(fast_ema, '__float__'):
                fast_ema = float(fast_ema)
            
            if hasattr(slow_ema, 'item'):
                slow_ema = float(slow_ema.item())
            elif hasattr(slow_ema, '__float__'):
                slow_ema = float(slow_ema)
            
            return abs(float(fast_ema) - float(slow_ema))
            
        except Exception as e:
            if self.entry_ema_separation_enabled:
                logger.debug(f"Error calculating EMA separation: {e}")
            return 0.0


    def _map_bsl_score_to_bucket(self, score: int) -> str:
        if score >= 2:
            return 'HIGH'
        if score >= 1:
            return 'MEDIUM'
        return 'LOW'

    def _normalize_bsl_exit_outcome(self, exit_reason: Optional[str]) -> str:
        """BSL uses the shared canonical exit normalization."""
        return normalize_exit_outcome(str(exit_reason or ""))

    def _get_bsl_time_context(self, timestamp: Optional[datetime]) -> Tuple[float, List[str]]:
        multiplier = 1.0
        context_tags: List[str] = []
        if timestamp is None:
            return multiplier, context_tags

        try:
            if self.session_start_time is not None:
                elapsed = timestamp - self.session_start_time
                if elapsed <= timedelta(minutes=self.bsl_precursor_early_session_minutes):
                    multiplier *= self.bsl_precursor_early_bucket_multiplier
                    context_tags.append('EARLY_FIRST_HOUR')
        except Exception:
            pass

        try:
            session_end_dt = timestamp.replace(
                hour=self.session_end.hour,
                minute=self.session_end.minute,
                second=0,
                microsecond=0
            )
            minutes_to_end = (session_end_dt - timestamp).total_seconds() / 60.0
            if 0 <= minutes_to_end <= float(self.bsl_precursor_last_bucket_minutes):
                multiplier *= self.bsl_precursor_last_bucket_multiplier
                context_tags.append('LAST_SESSION_BUCKET')
        except Exception:
            pass

        return multiplier, context_tags

    def _apply_bsl_reduction_trigger(self, level: int, trigger_reason: str, timestamp: Optional[datetime]) -> None:
        if level <= 0:
            return

        # The master switch and level switches are deliberately enforced at
        # the trigger boundary.  This keeps the detector observable when the
        # feature is disabled and prevents a stale pattern from silently
        # changing entry size.
        if level >= 2 and not self.bsl_precursor_level2_enabled:
            level = 1
        if level == 1 and not self.bsl_precursor_level1_enabled:
            return

        keep_pct = float(self.bsl_precursor_level2_keep_size_pct if level >= 2 else self.bsl_precursor_level1_keep_size_pct)
        self._bsl_active_reduction_level = level
        self._bsl_active_reduction_keep_pct = keep_pct
        self._bsl_active_trigger_reason = trigger_reason
        self.current_bsl_trigger_reason = trigger_reason

        if self.bsl_precursor_audit_enabled:
            logger.warning(
                f"[BSL PRECURSOR] REDUCE_SIZE | level={level} | trigger={trigger_reason} | "
                f"keep={keep_pct:.1f}% | tl_streak={self.bsl_tl_streak} | "
                f"prev={self.bsl_prev_exit_outcome} | last={self.bsl_last_exit_outcome} | ts={timestamp}"
            )

    def _clear_bsl_reduction(self, restoration_reason: str, timestamp: Optional[datetime]) -> None:
        self._bsl_active_reduction_level = 0
        self._bsl_active_reduction_keep_pct = 100.0
        self._bsl_active_trigger_reason = 'NONE'
        self.current_bsl_restoration_reason = restoration_reason

        tp2_count_last3 = self._count_exit_outcome_in_window('TP2', 3)
        if self.bsl_precursor_audit_enabled:
            logger.info(
                f"[BSL PRECURSOR] RESTORE_FULL_SIZE | reason={restoration_reason} | "
                f"tp2_count_last3={tp2_count_last3} | prev={self.bsl_prev_exit_outcome} | "
                f"last={self.bsl_last_exit_outcome} | ts={timestamp}"
            )

    # ------------------------------------------------------------------
    # Modular Trigger Pattern Evaluator Infrastructure
    # ------------------------------------------------------------------

    def _resolve_trigger_pattern_outcomes(self, pattern: Dict[str, Any]) -> List[str]:
        """Resolves the desired outcome list from either a family or an explicit list."""
        family_name = pattern.get('family')
        if family_name:
            families = self.config_accessor.get_risk_param('trigger_pattern_families', {})
            return families.get(family_name, [])
        return pattern.get('outcomes', [])

    def _count_exit_outcomes_in_window(self, lookback: int, target_outcomes: List[str]) -> int:
        """Counts how many of the last N exits match the target outcome list."""
        if not self.exit_pattern_history or lookback <= 0:
            return 0
        
        # Take the last 'lookback' events
        window = list(self.exit_pattern_history)[-lookback:]
        count = 0
        for event in window:
            if event.normalized_outcome in target_outcomes:
                count += 1
        return count

    def _get_matching_exit_events_in_window(self, lookback: int, target_outcomes: List[str]) -> List[ExitPatternEvent]:
        """Returns the actual ExitPatternEvent objects matching the criteria in the window."""
        if not self.exit_pattern_history or lookback <= 0:
            return []
        
        window = list(self.exit_pattern_history)[-lookback:]
        return [e for e in window if e.normalized_outcome in target_outcomes]

    def _evaluate_trigger_pattern(self, patterns: List[Dict[str, Any]]) -> Tuple[int, str]:
        """
        Evaluates a list of patterns and returns (max_level, trigger_reason).
        For PAE (single-level), max_level will be 1 if triggered, 0 otherwise.
        For BSL (multi-level), max_level will be 0, 1, or 2.
        """
        if not patterns:
            return 0, "NONE"

        triggered_level = 0
        trigger_reason = "NONE"

        # Sort by priority (higher = evaluated first / overrides)
        sorted_patterns = sorted(patterns, key=lambda x: x.get('priority', 100), reverse=True)

        for pattern in sorted_patterns:
            if not pattern.get('enabled', True):
                continue

            lookback = pattern.get('lookback', 5)
            threshold = pattern.get('threshold', 3)
            target_outcomes = self._resolve_trigger_pattern_outcomes(pattern)
            
            match_count = self._count_exit_outcomes_in_window(lookback, target_outcomes)
            
            if match_count >= threshold:
                level = pattern.get('level', 1)  # Default to level 1 for PAE/single-level
                if level > triggered_level:
                    triggered_level = level
                    trigger_reason = f"{pattern.get('label', 'PATTERN')}({match_count}/{lookback})"

        return triggered_level, trigger_reason

    def _evaluate_single_trigger_pattern(self, pattern: Dict[str, Any]) -> Dict[str, Any]:
        """
        Evaluate one modular trigger pattern against shared exit history.
        Returns a normalized result dict.
        """
        lookback = int(pattern.get('lookback', 5))
        threshold = int(pattern.get('threshold', 3))
        pattern_type = str(pattern.get('pattern_type', 'count_in_window')).strip().lower()
        target_outcomes = self._resolve_trigger_pattern_outcomes(pattern)

        match_count = self._count_exit_outcomes_in_window(lookback, target_outcomes)
        matched = (match_count >= threshold)

        return {
            "matched": matched,
            "count": match_count,
            "lookback": lookback,
            "threshold": threshold,
            "pattern_type": pattern_type,
            "outcomes": target_outcomes
        }

    def _evaluate_adaptive_stop_loss_from_history(self) -> Tuple[float, str]:
        """
        Module-local Adaptive Stop Loss evaluation.
        Shared history is common; this module only chooses the effective base SL.
        Stateless v1:
        - evaluate fresh at entry
        - if no pattern matches, use default adaptive SL points
        """
        if not self.adaptive_stop_loss_enabled:
            return self.adaptive_stop_loss_default_points, "ADAPTIVE_SL_DISABLED"

        matched_patterns = []
        for pattern in self.adaptive_stop_loss_trigger_patterns:
            if not pattern.get('enabled', True):
                continue
            eval_result = self._evaluate_single_trigger_pattern(pattern)
            if eval_result['matched']:
                matched_patterns.append((pattern, eval_result))

        if not matched_patterns:
            return self.adaptive_stop_loss_default_points, "ADAPTIVE_SL_DEFAULT"

        matched_patterns.sort(
            key=lambda x: int(x[0].get('priority', 100)),
            reverse=True
        )
        winning_pattern, winning_eval = matched_patterns[0]

        override_points = float(winning_pattern.get('base_sl_override_points', self.adaptive_stop_loss_default_points))
        reason = str(winning_pattern.get('label', 'UNNAMED_ADAPTIVE_SL_PATTERN'))

        logger.info(
            f"[ADAPTIVE SL PATTERN] matched label={reason} | "
            f"type={winning_eval['pattern_type']} | outcomes={winning_eval['outcomes']} | "
            f"count={winning_eval['count']}/{winning_eval['lookback']} | "
            f"override_sl={override_points}"
        )
        return override_points, reason

    def _update_bsl_precursor_from_exit(
        self,
        exit_reason: Optional[str] = None,
        exit_time: Optional[datetime] = None,
        event: Optional[ExitPatternEvent] = None
    ) -> None:
        if not self.bsl_precursor_sizing_enabled:
            return

        # Shared history is the source of truth.
        # If caller did not pass the already-recorded event, build a minimal fallback event.
        if event is None:
            event = self._record_exit_pattern_event(
                exit_reason=exit_reason,
                exit_price=None,
                exit_time=exit_time,
                exit_info={}
            )

        outcome = event.normalized_outcome
        self.bsl_prev_exit_outcome = self.bsl_last_exit_outcome
        self.bsl_last_exit_outcome = outcome
        self.bsl_last_exit_time = event.exit_time

        # Compatibility mirror for audit/debug only.
        recent_outcomes = self._get_recent_normalized_exit_outcomes(5)
        self.bsl_recent_exit_sequence = deque(recent_outcomes, maxlen=5)

        if self.bsl_precursor_audit_enabled:
            logger.warning(f"[BSL EXIT DEBUG] === EXIT PROCESSING START ===")
            logger.warning(
                f"[BSL EXIT DEBUG] raw='{event.raw_exit_reason}' | norm='{outcome}' | "
                f"exit_time={event.exit_time} | recent={list(self.bsl_recent_exit_sequence)}"
            )

        # Legacy TL / clean-outcome restoration is removed.
        # Restoration is now TP2-based only:
        # restore full size when TP2 count >= 2 in last 3 exits.
        self.bsl_tl_streak = 0
        self.bsl_clean_recovery_streak = 0

        tp2_count_last3 = self._count_exit_outcome_in_window('TP2', 3)
        if self._bsl_active_reduction_level > 0 and tp2_count_last3 >= 2:
            logger.info(
                f"[BSL PRECURSOR] RESTORATION_TRIGGER | reason=TP2_COUNT_2_IN_LAST_3 | "
                f"tp2_count_last3={tp2_count_last3} | prev={self.bsl_prev_exit_outcome} | "
                f"last={self.bsl_last_exit_outcome} | ts={event.exit_time}"
            )
            self._clear_bsl_reduction('TP2_COUNT_2_IN_LAST_3', event.exit_time)

        pair = (self.bsl_prev_exit_outcome, self.bsl_last_exit_outcome)

        # Modular Pattern Evaluation (Replacement for hardcoded if/else chains)
        # Patterns evaluated: FAILURE_CLUSTER_2_OF_5 (L1), FAILURE_CLUSTER_3_OF_5 (L2)
        trigger_level, trigger_reason = self._evaluate_trigger_pattern(self.bsl_trigger_patterns)

        # --- NEW: Density Gate Sizing Override ---
        recent_exits = list(self.exit_pattern_history)[-5:]
        # The concentrated failure family is the first CTS leg.  CTS2 exits
        # occur after TP1 and are already protected by the ASL ratchet, so they
        # should not reduce the size of a later, otherwise valid entry.
        cts_first_leg_count = sum(
            1
            for e in recent_exits
            if e.normalized_outcome in {"CTS1-S", "CTS1-H"}
        )

        if self.bsl_precursor_audit_enabled:
            logger.warning(
                f"[BSL EXIT DEBUG] trigger_pattern_eval={trigger_reason}/{trigger_level} | "
                f"tp2_count_last3={tp2_count_last3} | ts={event.exit_time} | cts1_density={cts_first_leg_count}/5"
            )

        if cts_first_leg_count >= 2:
            # Force Level 1 reduction as a precursor warning
            self._apply_bsl_reduction_trigger(
                level=1,
                trigger_reason="CTS1_DENSITY_WARNING",
                timestamp=event.exit_time,
            )
        elif trigger_level > 0:
            self._apply_bsl_reduction_trigger(trigger_level, trigger_reason, event.exit_time)
        else:
            # Full restoration if no pattern matches
            self._clear_bsl_reduction("NO_FAILURE_PATTERN", event.exit_time)
        if self.bsl_precursor_audit_enabled:
            logger.warning(f"[BSL EXIT DEBUG] === EXIT PROCESSING END ===")

    def _compute_bsl_setup_delay_seconds(self, entry_time: Optional[datetime]) -> Optional[float]:
        """Compute delay from the most recent exit to the next entry candidate in seconds."""
        last_exit_time = getattr(self, 'bsl_last_exit_time', None)
        if last_exit_time is None:
            last_exit_time = getattr(self, 'bsl_last_exit_time', None)
        if last_exit_time is None:
            last_exit_time = getattr(self, 'last_exit_time', None)
        if entry_time is None or last_exit_time is None:
            return None
        try:
            return max(0.0, (entry_time - last_exit_time).total_seconds())
        except Exception:
            return None

    def _update_bsl_precursor_state(self, updated_tick: Dict[str, Any], timestamp: datetime) -> None:
        """Refresh entry-time BSL sizing decision from empirical exit-sequence state."""
        try:
            context_multiplier, context_tags = self._get_bsl_time_context(timestamp)
            level = int(self._bsl_active_reduction_level)
            base_keep_pct = float(self._bsl_active_reduction_keep_pct if level > 0 else 100.0)
            effective_keep_pct = max(1.0, min(100.0, base_keep_pct * context_multiplier)) if level > 0 else 100.0

            self.current_bsl_intervention_level = level
            self.current_bsl_intervention_triggered = level > 0
            self.current_bsl_size_keep_pct = effective_keep_pct
            self.current_bsl_trigger_reason = self._bsl_active_trigger_reason if level > 0 else 'NONE'
            self.current_bsl_risk_score = level
            self.current_bsl_risk_bucket = self._map_bsl_score_to_bucket(level)

            reasons: List[str] = []
            if level > 0 and self.current_bsl_trigger_reason != 'NONE':
                reasons.append(self.current_bsl_trigger_reason)
            reasons.extend(context_tags)
            self.current_bsl_detector_reasons = reasons
        except Exception:
            logger.exception('BSL precursor update failed')
            self.current_bsl_risk_score = 0
            self.current_bsl_risk_bucket = 'LOW'
            self.current_bsl_detector_reasons = []
            self.current_bsl_intervention_level = 0
            self.current_bsl_intervention_triggered = False
            self.current_bsl_size_keep_pct = 100.0
            self.current_bsl_trigger_reason = 'NONE'
    def open_long(
        self,
        row: pd.Series,
        now: datetime,
        position_manager,
        *,
        checkpoint_time: datetime,
        commit_entry: Optional[Callable[..., Optional[str]]] = None,
    ) -> Optional[str]:
        """
        Phase 1.4 / Phase 4:
        Pure execution only.
        No market-state-derived sizing.
        No BSL precursor execution sizing.
        Uses only the already-approved _pending_decision contract.
        """
        if isinstance(row, pd.DataFrame):
            if len(row) == 1:
                row = row.iloc[0]
            else:
                return None
        if isinstance(row, pd.Series):
            row = row.to_dict()

        entry_price = row.get("close")
        if entry_price is None:
            entry_price = row.get("price")
        if entry_price is None:
            return None

        try:
            entry_price = float(entry_price)
        except Exception:
            return None

        decision = self._pending_decision
        if decision is None or not bool(decision.allowed):
            return None

        try:
            instrument_config = self.config_accessor.get("instrument")
            if not instrument_config:
                raise KeyError("instrument")
            symbol = instrument_config.get("symbol")
            if not symbol:
                raise KeyError("instrument.symbol")
        except KeyError:
            return None

        entry_decision_id = None
        try:
            if isinstance(decision.telemetry, dict):
                entry_decision_id = decision.telemetry.get("entry_decision_id")
        except Exception:
            logger.exception("Failed to read entry_decision_id from EntryDecision telemetry")

        management_context = dict(
            getattr(self, "_pending_position_management_context", {}) or {}
        )
        entry_analysis_event = getattr(self, "_pending_entry_analysis_event", None)
        management_context["high_atr_risk"] = self._early_failure_is_high_atr_risk(
            management_context
        )
        from myQuant.core.metric_failure_exit import arm
        metric_exit_entry_telemetry = dict(decision.telemetry or {})
        entry_window_snapshot = self._preentry_market_window.snapshot()
        metric_exit_entry_telemetry.update(entry_window_snapshot)
        for key in (
            "entry_ema_gap_over_atr",
            "entry_ema_fast_slope_points",
            "entry_ema_slow_slope_points",
            "entry_atr",
        ):
            value = management_context.get(key)
            if value is not None:
                metric_exit_entry_telemetry[key] = value
        management_context["metric_exit_rule_ids"] = arm(
            self.metric_exit_rules, metric_exit_entry_telemetry
        )

        def on_opened(position_id: str) -> None:
            self._last_apple_block = None  # Any actual BUY clears the veto window.
            self._last_parent_veto = None
            if commit_entry is not None:
                # The audit record belongs to this approved order. A later
                # rejected signal may have cleared transient pending state.
                self._pending_entry_analysis_event = entry_analysis_event
            opened_position = position_manager.positions.get(position_id)
            paper_entries = getattr(position_manager, "paper_entries", None)
            if isinstance(paper_entries, dict) and position_id in paper_entries:
                telemetry = decision.telemetry or {}
                if "zone_sizing" in telemetry:
                    paper_entries[position_id].update(telemetry["zone_sizing"])
                paper_entries[position_id].update(
                    entry_rule=telemetry.get("matched_entry_rule_id"),
                    requested_lots=telemetry.get("requested_lots"),
                    approved_lots=telemetry.get("approved_lots"),
                    avoid_action=telemetry.get("avoid_action"),
                )
            filled_at, filled_price = now, entry_price
            if opened_position is not None and commit_entry is not None:
                filled_at, filled_price = opened_position.entry_time, opened_position.entry_price
            self.in_position = True
            self.entry_funnel["entries_authorized"] += 1
            self.position_id = position_id
            self.position_entry_time = filled_at
            self.position_entry_price = filled_price
            self.entry_permission_engine.set_last_entry_reference(
                entry_time=self.position_entry_time,
                entry_price=self.position_entry_price,
            )
            self.position_entry_decision_id = str(entry_decision_id) if entry_decision_id is not None else None
            self._active_position_management = {
                **management_context,
                "position_id": str(position_id),
                "entry_time": filled_at,
                "entry_price": float(filled_price),
                "stage": int(
                    getattr(opened_position, "early_failure_stage", 0) or 0
                ),
                "reduce_applied": bool(
                    getattr(opened_position, "early_failure_reduce_applied", False)
                ),
                "last_action": None,
            }
            analysis_logger.info("[METRIC_EXIT_ARM] %s", json.dumps({
                "position_id": str(position_id),
                "entry_atr_slope": metric_exit_entry_telemetry.get("entry_atr_slope"),
                "atr_relative_delta5": metric_exit_entry_telemetry.get("atr_relative_delta5"),
                "entry_ema_gap_over_atr": metric_exit_entry_telemetry.get("entry_ema_gap_over_atr"),
                "entry_ema_fast_slope_points": metric_exit_entry_telemetry.get("entry_ema_fast_slope_points"),
                "entry_ema_slow_slope_points": metric_exit_entry_telemetry.get("entry_ema_slow_slope_points"),
                "entry_atr_to_median_180s": entry_window_snapshot.get("entry_atr_to_median_180s"),
                "market_window_180s_status": entry_window_snapshot.get("market_window_180s_status"),
                "rule_ids": management_context["metric_exit_rule_ids"],
            }))
            self._early_management_price_history.clear()
            self._reset_exit_tool_history()
            entry_quantity = int(opened_position.initial_quantity) if opened_position is not None else 0
            self._initialize_exit_analysis_position_qty_state(
                position_id=position_id,
                entry_qty=entry_quantity,
            )
            try:
                row_dict = row if isinstance(row, dict) else dict(row)
                self._build_exit_market_snapshot(
                    timestamp=filled_at,
                    current_price=float(filled_price),
                    updated_tick=row_dict,
                )
            except Exception:
                logger.exception("EXIT_ANALYSIS initial snapshot failed")
            self._reset_cts_h_replay_state(
                position_id=str(position_id),
                entry_time=filled_at,
                entry_price=float(filled_price),
                decision=decision,
            )
            self.daily_stats['trades_today'] += 1
            self.last_signal_time = filled_at
            self.mfp_tp1_was_hit = False
            self.mfp_tp2_was_hit = False

            logger.info(
                "[EXECUTED] lots=%d | bsl=%.1f | scalar=%.2f | state=%s | %s",
                int(decision.lots),
                (float(decision.bsl_points) if decision.bsl_points is not None else float(self.base_sl_points)),
                float(decision.size_scalar),
                str(decision.state),
                str(decision.reason),
            )

        open_approved_entry = commit_entry if commit_entry is not None else position_manager.open_position
        deferred = {} if commit_entry is None else {'on_first_fill': on_opened}
        if getattr(self, "_zones", None):
            zone = decision.telemetry["zone_sizing"]["zone"]
            deferred["sizing_zone"] = "B" if zone == "FIRST" else zone
            if zone == "C" and "apple_recovery" in decision.telemetry:
                # Admission rechecks current funds and risk with this BUY's original choice.
                deferred["apple_c_fraction"] = decision.telemetry["apple_recovery"]["fraction"]
        position_id = open_approved_entry(
            symbol=symbol,
            entry_price=entry_price,
            timestamp=now,
            checkpoint_time=checkpoint_time,
            lots_override=decision.lots,
            base_sl_points_override=decision.bsl_points,
            entry_decision_id=str(entry_decision_id) if entry_decision_id is not None else None,
            early_failure_context=management_context,
            **deferred,
        )

        if position_id and commit_entry is None:
            on_opened(position_id)

        self._pending_decision = None
        self._pending_position_management_context = {}
        return position_id

    def update_confirmed_entry(self, position: Any) -> None:
        # Subsequent fills update basis and quantity, not the count of entries.
        if self.position_id != position.position_id or not self.in_position:
            raise RuntimeError("Confirmed entry fill does not match the active strategy position")
        self.position_entry_price = position.entry_price
        self._active_position_management["entry_price"] = position.entry_price
        self._get_exit_analysis_position_qty_state(position.position_id)["entry_qty"] = position.initial_quantity
        self.entry_permission_engine.set_last_entry_reference(
            entry_time=position.entry_time, entry_price=position.entry_price,
        )



    def process_tick_or_bar(self, row):
        """
        Process tick data and update indicators.
        
        Phase A optimization: Accepts dict input (not pandas Series) to avoid
        expensive object construction on every tick. Returns dict with indicator values.
        
        Args:
            row: Dict or Series-like object with tick data
        
        Returns:
            Dict with original tick data plus calculated indicator values
        """
        # Tick counter and hot-path perf logging
        increment_tick_counter()
        if self.perf_logger:
            # STRICT: Use actual values or skip logging if missing
            close_val = row.get('close', 0) if hasattr(row, 'get') else (row['close'] if 'close' in row else 0)
            volume_val = row.get('volume') if hasattr(row, 'get') else (row['volume'] if 'volume' in row else None)
            with self.logging_profiler.measure():
                self.perf_logger.tick_debug(
                    format_tick_message,
                    get_tick_counter(), 
                    close_val, 
                    volume_val
                )
        try:
            # Phase A: Support both dict and pandas inputs (backward compatibility)
            # New code passes dicts, old code may still pass Series
            if isinstance(row, pd.DataFrame):
                if len(row) == 1:
                    row = row.iloc[0]
                else:
                    return row
            
            # Convert pandas Series to dict for uniform processing
            if isinstance(row, pd.Series):
                row = row.to_dict()

            # GRACEFUL: Extract required price - return safely if missing (live trading resilient)
            # Extract close price (required) - graceful fallback approach
            close_price = row.get('close')
            if close_price is None:
                close_price = row.get('price')
                if close_price is None:
                    # No valid price found - return original row without processing
                    return row
            
            try:
                close_price = float(close_price)
            except Exception:
                return row
            if close_price <= 0:
                return row


            # Phase A: Build result dict directly (no .copy())
            # Start with original tick data
            updated = row

            # Add the close price to the updated row for downstream processing
            updated['close'] = close_price

            timestamp_raw = row.get('timestamp')
            if timestamp_raw is None:
                raise ValueError(
                    "Indicator update requires the classified exchange timestamp"
                )
            self.ctx_builder.update_tick(close_price, timestamp_raw)
            updated = self.signal_generator.update_tick(updated, timestamp_raw)

            # Update Support/Resistance on every tick
            if self.sr_enabled:
                self.sr_detector.update(close_price)

            # Advanced Direction Filter: Price history update moved to _generate_signal_from_tick
            # This ensures filter checks velocity BEFORE including current price (no look-ahead bias)
            # The append now happens in _generate_signal_from_tick AFTER filter passes

            # VR Tracker (ALWAYS - data collection independent of regime enable flag)
            if self.vr_tracker is not None:
                # Get timestamp from tick (use tick timestamp, not system time)
                timestamp_raw = row.get('timestamp')
                if timestamp_raw is not None:
                    self.vr_tracker.update(timestamp_raw, close_price)

            return updated
        except Exception as e:
            # Log the exception to help debugging
            logger.error(f"Error in process_tick_or_bar: {e}", exc_info=True)
            # Config/indicator errors should propagate (fail-fast)
            # Only catch and handle data processing errors in live trading
            return row
        finally:
            pass
    def observe_classified_tick(self, tick: ClassifiedTick) -> None:
        self._latest_classified_tick = tick

    def get_entry_readiness(self) -> tuple[bool, tuple[str, ...]]:
        """Expose enabled entry-filter readiness for FeedHealthMonitor."""
        reasons = []
        if not self.session_warmup_complete:
            reasons.append("SESSION_WARMUP_NOT_READY")
        if not self.warmup_complete:
            reasons.append("INDICATOR_WARMUP_NOT_READY")
        reasons.extend(self.signal_generator.entry_readiness_reasons())
        normalized = tuple(dict.fromkeys(reasons))
        return not normalized, normalized

    def adopt_recovered_position(self, position: Any) -> None:
        """Converge strategy ownership with one PositionManager recovery."""
        if self.in_position or self.position_id is not None:
            raise RuntimeError("Strategy already owns a position")
        self.in_position = True
        self.position_id = str(position.position_id)
        self.position_entry_time = position.entry_time
        self.position_entry_price = float(position.entry_price)
        self.position_entry_decision_id = position.entry_decision_id
        self.entry_permission_engine.set_last_entry_reference(
            entry_time=position.entry_time,
            entry_price=float(position.entry_price),
        )
        self._reset_exit_tool_history()
        recovered_context = dict(
            getattr(position, "early_failure_context", {}) or {}
        )
        self._active_position_management = {
            **recovered_context,
            "position_id": str(position.position_id),
            "entry_time": position.entry_time,
            "entry_price": float(position.entry_price),
            "stage": int(getattr(position, "early_failure_stage", 0) or 0),
            "reduce_applied": bool(
                getattr(position, "early_failure_reduce_applied", False)
            ),
            "last_action": None,
        }
        self._active_position_management["high_atr_risk"] = bool(
            recovered_context.get("high_atr_risk", False)
            or self._early_failure_is_high_atr_risk(
                self._active_position_management
            )
        )
        self._early_management_price_history.clear()
        self._initialize_exit_analysis_position_qty_state(
            position_id=str(position.position_id),
            entry_qty=int(position.initial_quantity),
        )
        self.cancel_pending_entry("RECOVERY_RECONCILIATION")

    def pause_entries_for_recovery(self) -> None:
        self.entry_pause_reason = "RECOVERY_ACKNOWLEDGMENT_REQUIRED"
        self.cancel_pending_entry(self.entry_pause_reason)

    def acknowledge_recovery(self) -> None:
        self.entry_pause_reason = None

    def evaluate_tick(
        self,
        tick: ClassifiedTick,
        entry_health: FeedHealthSnapshot,
        *,
        working_entry: Optional[WorkingEntryCheck] = None,
    ) -> Optional[TradingSignal]:
        self._pre_signal_audit["ticks_seen"] += 1
        if not tick.price_valid:
            self._pre_signal_audit["market_data_invalid"] += 1
            return None

        tick_symbol = str(tick.symbol or "").strip()
        configured_symbol = str(
            self.config_accessor.get_instrument_param("symbol") or ""
        ).strip()
        file_symbol_placeholder = (
            tick.source == "FILE"
            and configured_symbol.casefold() in _FILE_SYMBOL_PLACEHOLDERS
        )
        if (
            tick_symbol
            and configured_symbol
            and tick_symbol != configured_symbol
            and not file_symbol_placeholder
        ):
            self._pre_signal_audit["symbol_guard_failed"] += 1
            return None

        return self.on_tick(
            tick.to_strategy_mapping(),
            entry_health=entry_health,
            working_entry=working_entry,
        )

    def on_tick(
        self,
        tick: Dict[str, Any],
        *,
        entry_health: FeedHealthSnapshot,
        working_entry: Optional[WorkingEntryCheck] = None,
    ) -> Optional[TradingSignal]:
        """
        Unified tick-by-tick entry point for live trading.
        
        Args:
            tick: Dictionary containing tick data (price, volume, timestamp, etc.)
            
        Returns:
            TradingSignal if action should be taken, None otherwise
        """
        tick_start_time = systime.perf_counter()
        if self.stop_requested:
            # Silently exit the function; no further logic executes
            self._pre_signal_audit["strategy_not_ready"] += 1
            return None

        try:
            # Ã¢Å“â€¦ ALWAYS define timestamp first
            timestamp = tick.get("timestamp")
            if timestamp is None:
                self._pre_signal_audit["market_data_invalid"] += 1
                raise ValueError(
                    "Normalized decision tick is missing exchange timestamp"
                )
            if timestamp.tzinfo is None:
                self._pre_signal_audit["market_data_invalid"] += 1
                raise ValueError(
                    "Normalized decision tick timestamp must be timezone-aware"
                )
            timestamp = to_market_time(timestamp)
            tick["timestamp"] = timestamp

            # Rollover precedes observer updates so prior-session state cannot
        # influence the first tick of a new market trading date.
            self._check_and_start_session(timestamp)

            previous_timestamp = self._entry_source_previous_timestamp
            if previous_timestamp is not None:
                dt = (timestamp - previous_timestamp).total_seconds()
                if dt <= 0:
                    self.duplicate_or_nonpositive_dt_count += 1
            self._entry_source_previous_timestamp = timestamp

            # =================================================================
            # Ã¢Å“â€¦ NEW: BUFFER POPULATION - Happens on EVERY tick (BEFORE warmup)
            # =================================================================
            # Extract price for buffer append
            price = tick.get('close') or tick.get('price')

            # Populate buffers unconditionally BEFORE warmup checks
            if price is not None:
                self.tick_price = price  # Store for other components
                
                try:
                    price_val = float(price)
                    
                    # Ã¢Å“â€¦ NEW: Time-based window updates (BEFORE any indicators)
                    # Handles both optimized (time-based) and legacy (tick-based) internally
                    self.signal_generator.update_momentum_time_window(timestamp, price_val)
                    
                    # SLOW buffer - owned by SignalGenerator
                    if self.adv_slow_drift_enabled:
                        self.signal_generator.append_slow_price(price_val)
                except (ValueError, TypeError):
                    pass  # Skip invalid price data
            # Phase 1: Start tick measurement
            if self.instrumentation_enabled:
                self.instrumentor.start_tick(timestamp)
            
            # Phase 0: Track tick count and warm-up
            self.tick_count += 1
            self.entry_funnel["ticks_processed"] += 1
            
            # Update threshold dynamically based on last exit type
            self.current_green_tick_threshold = (
                self.base_sl_green_ticks if (self.control_base_sl_enabled and self.last_exit_was_base_sl)
                else self.consecutive_green_bars_required
            )
            self.signal_generator.consecutive_green_bars_required = self.current_green_tick_threshold
            
            # DEBUG: Log FIRST tick and every 300 ticks to verify on_tick is being called
            
            if self.momentum_logging_enabled:
                if not hasattr(self, '_ontick_call_count'):
                    self._ontick_call_count = 0
                
                self._ontick_call_count += 1
                if self._ontick_call_count % 1000 == 0:
                    logger.debug(f"on_tick call #{self._ontick_call_count}")
            
            # Phase A optimization: Pass tick dict directly (no pandas conversion)
            # This eliminates expensive pd.Series() construction on every tick
            
            # Phase 1: Measure indicator updates
            if self.instrumentation_enabled:
                with self.instrumentor.measure('indicator_update'):
                    updated_tick = self.process_tick_or_bar(tick)
            else:
                updated_tick = self.process_tick_or_bar(tick)

            # Observe every processed quote, including warmup and occupied periods.
            self._preentry_market_window.update(
                timestamp, updated_tick.get("close", updated_tick.get("price")),
                updated_tick.get("fast_ema"), updated_tick.get("slow_ema"), updated_tick.get("atr"),
            )

            # Update BSL precursor detector state before any entry evaluation logic. 
            try:
                if isinstance(updated_tick, dict):
                    self._update_bsl_precursor_state(updated_tick, timestamp)
            except Exception:
                logger.exception('BSL precursor state update wrapper failed')

            # Ã¢Å“â€¦ PHASE 0: session warmup uses the SAME timestamp
            if not self.session_warmup_complete:
                if self.session_start_time is None:
                    if self.is_trading_session(timestamp):
                        self.session_start_time = timestamp
                        logger.info(
                            "SESSION WARMUP START - blocking all entries for "
                            f"{self.session_warmup_minutes:.1f} minutes"
                        )
                else:
                    elapsed = timestamp - self.session_start_time
                    if elapsed >= self.session_warmup_duration:
                        self.session_warmup_complete = True
                        logger.info(
                            "SESSION WARMUP COMPLETE - elapsed "
                            f"{elapsed.total_seconds()/60:.1f} minutes"
                        )
                    else:
                        if self.instrumentation_enabled:
                            self.instrumentor.end_tick()
                        self._pre_signal_audit["session_gate_failed"] += 1
                        self.perf_logger.entry_blocked(
                            "SESSION_WARMUP_NOT_COMPLETE"
                        )
                        return None
            
            # Phase 0: Check warm-up completion
            if not self.warmup_complete:
                if self.tick_count >= self.min_warmup_ticks:
                    self.warmup_complete = True
                    with self.logging_profiler.measure():
                        logger.info("Indicator warm-up complete after %s ticks", self.tick_count)
                else:
                    # Still warming up - skip trading
                    if self.instrumentation_enabled:
                        self.instrumentor.end_tick()
                    self._pre_signal_audit["strategy_not_ready"] += 1
                    self.perf_logger.entry_blocked(
                        f"INDICATOR_WARMUP_NOT_COMPLETE:{self.tick_count}/"
                        f"{self.min_warmup_ticks}"
                    )
                    return None
        

            # Check if SL position sizing duration has expired before signal eval
            try:
                self.check_sl_position_sizing_expiry(timestamp)
            except Exception:
                # Defensive: never fail signal generation due to sizing checks
                pass

            # ADF WARMUP START: anchor to first in-session tick (cheap, no full ADF work)
            if self.adv_direction_filter_enabled and self.adv_filter_start_time is None:
                if self.is_trading_session(timestamp):
                    self.adv_filter_start_time = timestamp

            # VR data collection and regime detection: Check for session start (ALWAYS) and validate at 10 AM (if enabled)
            try:
                # Check for session start (first tick of new day) - ALWAYS for VR data collection
                # Validate regime at 10 AM (once per session) - ONLY if regime enabled
                if self.regime_enabled and not self.regime_validated:
                    self._validate_regime_at_10am(timestamp)
            except Exception as e:
                # Defensive: never fail signal generation due to regime detection
                with self.logging_profiler.measure():
                    logger.error(f"Regime detection error: {e}", exc_info=True)

            self._update_entry_telemetry_anchors(updated_tick)

            # Phase 1: Measure signal evaluation
            if self.instrumentation_enabled:
                with self.instrumentor.measure('signal_eval'):
                    signal = self._generate_signal_from_tick(
                        updated_tick,
                        timestamp,
                        entry_health=entry_health,
                        working_entry=working_entry,
                    )
            else:
                signal = self._generate_signal_from_tick(
                    updated_tick,
                    timestamp,
                    entry_health=entry_health,
                    working_entry=working_entry,
                )
            
            return signal
            
        except Exception as e:
            # Enhanced error handling - critical path gets HIGH severity
            with self.logging_profiler.measure():
                logger.error(f"Ã°Å¸â€Â¥ [STRATEGY] Exception in on_tick: {type(e).__name__}: {e}", exc_info=True)
            return self.error_handler.handle_error(
                error=e,
                context="tick_processing_main",
                severity=ErrorSeverity.HIGH,  # Tick processing is critical for trading
                default_return=None
            )
        finally:
            # Phase 1: End tick measurement
            if self.instrumentation_enabled:
                self.instrumentor.end_tick()
            
            # Record tick processing time
            elapsed = systime.perf_counter() - tick_start_time
            self.performance_baseline['tick_processing_time'].append(elapsed)

    def check_direction_filter(self, current_price: float, 
                          timestamp: Optional[datetime] = None) -> bool:
        """
        Returns True if entry is ALLOWED, False if BLOCKED.
        
        Enhanced direction filter using highest price within time bucket
        instead of opening price for more robust market direction detection.
        
        Args:
            current_price: Current market price
            timestamp: Current timestamp (timezone-aware)
        
        Returns:
            True if entry allowed (price at/above reference)
            False if entry blocked (price below reference)
        """
        if not self.direction_filter_enabled:
            return True
        
        # Use original open-price method if not using highest
        if not self.direction_filter_use_highest_price:
            # LEGACY: Original implementation
            if self.market_open_price is None:
                self.market_open_price = current_price
                return True
            
            market_down = current_price < self.market_open_price
            return not market_down
        
        # === NEW: HIGHEST PRICE METHOD ===
        
        # Initialize on first tick
        if self.session_highest_price is None:
            self.session_highest_price = current_price
            self.session_lowest_price = current_price
            self.session_cumulative_price = current_price
            self.session_price_count = 1
            self.market_open_price = current_price
            
            logger.debug(
                f"Direction Filter INIT: "
                f"Open={current_price:.2f}, "
                f"Bucket ends in {self.direction_filter_bucket_minutes} min"
            )
            return True
        
        # Update highest/lowest/average while bucket collecting
        if self.bucket_collection_active and timestamp and self.bucket_end_time and timestamp < self.bucket_end_time:
            if current_price > self.session_highest_price:
                old_high = self.session_highest_price
                self.session_highest_price = current_price
                logger.debug(
                    f"Direction Filter: New Highest {old_high:.2f} Ã¢â€ ' {current_price:.2f}"
                )
            
            if current_price < self.session_lowest_price:
                self.session_lowest_price = current_price
            
            # Update average
            self.session_cumulative_price += current_price
            self.session_price_count += 1
            self.session_average_price = self.session_cumulative_price / self.session_price_count
            
            # During bucket: allow entries (we're still collecting data)
            return True
        
        # Bucket collection ended - use reference price for blocking
        if self.bucket_collection_active and timestamp and self.bucket_end_time and timestamp >= self.bucket_end_time:
            self.bucket_collection_active = False
            logger.info(
                f"Direction Filter BUCKET CLOSED | "
                f"Reference Price={self.session_highest_price:.2f} | "
                f"Range: {self.session_lowest_price:.2f}-{self.session_highest_price:.2f} | "
                f"Avg: {self.session_average_price:.2f}"
            )
        
        # Calculate reference price based on type
        reference_price = self._calculate_direction_filter_reference(timestamp)
        
        # Check: is market below reference?
        market_down = current_price < reference_price
        
        # Logging
        if market_down:
            logger.debug(
                f"Direction Filter BLOCKED | "
                f"Current={current_price:.2f} < "
                f"Reference={reference_price:.2f}"
            )
        
        return not market_down  # True if allowed, False if blocked

    def _calculate_direction_filter_reference(self, timestamp: Optional[datetime] = None) -> float:
        """
        Calculate the reference price for direction filter based on configured type.
        
        Types:
        - 'highest': Use highest price in bucket
        - 'open': Use opening price (legacy)
        - 'hybrid': Weighted combination
        
        Args:
            timestamp: Current timestamp for decay calculation
        
        Returns:
            Reference price to compare current price against
        """
        reference_type = self.direction_filter_reference_type
        
        # Failsafe: if critical prices are not set, default to a non-blocking high value (or handle error)
        if self.session_highest_price is None:
            return float('inf') 

        if reference_type == 'open':
            return self.market_open_price if self.market_open_price is not None else float('inf')
        
        elif reference_type == 'highest':
            reference = self.session_highest_price
            
            return reference
        
        elif reference_type == 'hybrid':
            # Failsafe checks for hybrid components
            if self.session_average_price is None or self.market_open_price is None:
                logger.warning("Direction Filter HYBRID: Missing average or open price, defaulting to 'highest'")
                return self.session_highest_price

            # Weighted combination
            reference = (
                self.session_highest_price * self.hybrid_highest_weight +
                self.market_open_price * self.hybrid_open_weight +
                self.session_average_price * self.hybrid_average_weight
            )
            
            logger.debug(
                f"Direction Filter HYBRID: "
                f"Highest({self.hybrid_highest_weight})*{self.session_highest_price:.2f} + "
                f"Open({self.hybrid_open_weight})*{self.market_open_price:.2f} + "
                f"Avg({self.hybrid_average_weight})*{self.session_average_price:.2f} = "
                f"{reference:.2f}"
            )
            
            return reference
        
        else:
            # Default to highest
            return self.session_highest_price

    def check_advanced_direction_filter(self, updated_tick: dict, tick_timestamp: Optional[datetime] = None) -> bool:
        """
        Advanced direction filter wrapper; delegates velocity and threshold checks
        to SignalGenerator, which owns the underlying momentum/ATR buffers.
        """
        if not self.adv_direction_filter_enabled:
            return True  # Filter disabled

        # Session warmup takes precedence
        if not self.session_warmup_complete:
            return True  # Let session warmup handle blocking

        if tick_timestamp is None:
            tick_timestamp = updated_tick.get('timestamp')
            if tick_timestamp is None:
                raise ValueError(
                    "Advanced direction filter requires a classified timestamp"
                )

        if tick_timestamp.tzinfo is None:
            raise ValueError(
                "Advanced direction filter timestamp must be timezone-aware"
            )

        if self.adv_filter_start_time is None:
            self.adv_filter_start_time = tick_timestamp

        if not self.adv_filter_warmup_complete:
            logger.info(
                f"[ADVANCED DIRECTION FILTER] WARMUP COMPLETE - ATR converged. "
                f"Filter now active: blocking high-velocity downward entries."
            )
            self.adv_filter_warmup_complete = True

        return self.signal_generator.check_fast_adf(updated_tick)

    def check_momentum_exit_filter(
        self,
        current_price: Optional[float] = None,
        current_atr: Optional[float] = None
    ) -> bool:
        return self.signal_generator.check_momentum_exit_filter(
            current_price=current_price,
            current_atr=current_atr,
            position_entry_price=self.position_entry_price,
        )

    def _update_entry_telemetry_anchors(self, updated_tick: Dict[str, Any]) -> None:
        price = updated_tick.get("close") if "close" in updated_tick else updated_tick.get("price")
        if price is None:
            return
        try:
            if pd.isna(price):
                return
            price_float = float(price)
        except (TypeError, ValueError):
            return

        if self.entry_telemetry_session_high is None or price_float > self.entry_telemetry_session_high:
            self.entry_telemetry_session_high = price_float

        self.entry_telemetry_recent_prices.append(price_float)

    def _tool_float(self, value, default=None):
        try:
            if value is None:
                return default
            return float(value)
        except Exception:
            return default

    def _tool_delta(self, values, lookback=3):
        vals = [v for v in values if v is not None]
        if len(vals) <= lookback:
            return None
        try:
            return float(vals[-1]) - float(vals[-1 - lookback])
        except Exception:
            return None

    def _tool_slope_per_tick(self, values, lookback=3):
        delta = self._tool_delta(values, lookback=lookback)
        if delta is None:
            return None
        return delta / float(lookback)

    def _tool_velocity_per_minute(self, values, timestamps, lookback=3):
        vals = [v for v in values if v is not None]
        ts = [t for t in timestamps if t is not None]
        if len(vals) <= lookback or len(ts) <= lookback:
            return None
        try:
            elapsed = (ts[-1] - ts[-1 - lookback]).total_seconds() / 60.0
            if elapsed <= 0:
                return None
            return (float(vals[-1]) - float(vals[-1 - lookback])) / elapsed
        except Exception:
            return None

    def _tool_bool(self, value):
        if value is None:
            return None
        return bool(value)

    def _update_entry_tool_history(
        self,
        *,
        timestamp,
        atr,
        ema_gap,
        ema_fast=None,
        ema_slow=None,
        momentum=None,
        adverse_recent=None,
        adverse_session=None,
    ):
        hist = self._entry_tool_history
        hist["timestamp"].append(timestamp)
        hist["atr"].append(self._tool_float(atr))
        hist["ema_gap"].append(self._tool_float(ema_gap))
        hist["ema_fast"].append(self._tool_float(ema_fast))
        hist["ema_slow"].append(self._tool_float(ema_slow))
        hist["momentum"].append(self._tool_float(momentum))
        hist["adverse_recent"].append(self._tool_float(adverse_recent))
        hist["adverse_session"].append(self._tool_float(adverse_session))

    def _build_entry_tool_snapshot(
        self,
        *,
        timestamp,
        current_price,
        atr,
        ema_gap,
        momentum_quality,
        adverse_points_recent_high,
        adverse_points_session_high,
        ema_fast=None,
        ema_slow=None,
    ):
        self._update_entry_tool_history(
            timestamp=timestamp,
            atr=atr,
            ema_gap=ema_gap,
            ema_fast=ema_fast,
            ema_slow=ema_slow,
            momentum=momentum_quality,
            adverse_recent=adverse_points_recent_high,
            adverse_session=adverse_points_session_high,
        )

        hist = self._entry_tool_history
        atr_now = self._tool_float(atr)
        price_now = self._tool_float(current_price)
        ema_gap_now = self._tool_float(ema_gap)
        ema_gap_over_atr = (ema_gap_now / atr_now) if atr_now is not None and atr_now > 0 and ema_gap_now is not None else None
        atr_pct_premium = (abs(atr_now) / abs(price_now) * 100.0) if atr_now is not None and price_now not in (None, 0) else None
        atr_delta_last3 = self._tool_delta(hist["atr"], lookback=3)
        atr_delta_last5 = self._tool_delta(hist["atr"], lookback=5)

        atr_pct_change_last3 = None
        try:
            atr_prev3 = list(hist["atr"])[-4]
            if atr_prev3 not in (None, 0):
                atr_pct_change_last3 = (atr_now - float(atr_prev3)) / abs(float(atr_prev3)) * 100.0
        except Exception:
            pass

        ema_fast_slope = self._tool_slope_per_tick(hist["ema_fast"], lookback=3)
        # Normalize against the current candidate ATR; never fabricate zeros.
        fast_now = self._tool_float(ema_fast)
        valid_atr = atr_now is not None and np.isfinite(atr_now) and atr_now > 0
        price_above_fast_atr = (
            (price_now - fast_now) / atr_now
            if valid_atr and price_now is not None and fast_now is not None
            and np.isfinite(price_now) and np.isfinite(fast_now) else None
        )
        fast_slope_atr = (
            ema_fast_slope / atr_now
            if valid_atr and ema_fast_slope is not None
            and np.isfinite(ema_fast_slope) else None
        )
        ema_slow_slope = self._tool_slope_per_tick(hist["ema_slow"], lookback=3)
        slow_slope_atr = (ema_slow_slope / atr_now
                          if valid_atr and ema_slow_slope is not None
                          and np.isfinite(ema_slow_slope) else None)
        ema_gap_slope = self._tool_slope_per_tick(hist["ema_gap"], lookback=3)
        adverse_recent_velocity = self._tool_velocity_per_minute(
            hist["adverse_recent"], hist["timestamp"], lookback=3
        )
        adverse_session_velocity = self._tool_velocity_per_minute(
            hist["adverse_session"], hist["timestamp"], lookback=3
        )

        atr_expanding = None
        atr_contracting = None
        if atr_delta_last3 is not None:
            atr_expanding = atr_delta_last3 > 0
            atr_contracting = atr_delta_last3 < 0

        ema_slope_direction = None
        if ema_gap_slope is not None:
            if ema_gap_slope > 0.02:
                ema_slope_direction = "UP"
            elif ema_gap_slope < -0.02:
                ema_slope_direction = "DOWN"
            else:
                ema_slope_direction = "FLAT"
        ema_fast_slope_label = None
        if ema_fast_slope is not None:
            if ema_fast_slope > 0.03:
                ema_fast_slope_label = "STRONG_UP"
            elif ema_fast_slope > 0.01:
                ema_fast_slope_label = "UP"
            elif ema_fast_slope < -0.03:
                ema_fast_slope_label = "STRONG_DOWN"
            elif ema_fast_slope < -0.01:
                ema_fast_slope_label = "DOWN"
            else:
                ema_fast_slope_label = "FLAT"

        return {
            **self._preentry_market_window.snapshot(),
            "current_price": self._tool_float(current_price),
            "entry_atr": atr_now,
            "price_above_fast_atr": price_above_fast_atr,
            "slow_slope_atr": slow_slope_atr,
            "fast_slope_atr": fast_slope_atr,
            "ema_gap_over_atr": ema_gap_over_atr,
            "atr_pct_premium": atr_pct_premium,
            "adverse_points_recent_high": self._tool_float(adverse_points_recent_high),
            "adverse_points_session_high": self._tool_float(adverse_points_session_high),
            "ema_fast": self._tool_float(ema_fast),
            "ema_slow": self._tool_float(ema_slow),
            "entry_ema_gap_signed": self._tool_float(ema_gap),
            "ema_fast_slope": ema_fast_slope_label,
            "ema_fast_slope_points": ema_fast_slope,
            "ema_slow_slope_points": ema_slow_slope,
            "ema_gap_slope_points": ema_gap_slope,
            "ema_gap_delta_last3": self._tool_delta(hist["ema_gap"], lookback=3),
            "ema_gap_delta_last5": self._tool_delta(hist["ema_gap"], lookback=5),
            "ema_slope_direction": ema_slope_direction,
            "ema_slope_persistence": None,
            "entry_atr_slope": self._tool_slope_per_tick(hist["atr"], lookback=3),
            "atr_slope_points": self._tool_slope_per_tick(hist["atr"], lookback=3),
            "atr_delta_last3": atr_delta_last3,
            "atr_delta_last5": atr_delta_last5,
            "atr_pct_change_last3": atr_pct_change_last3,
            "atr_expanding": atr_expanding,
            "atr_contracting": atr_contracting,
            "momentum_quality": self._tool_float(momentum_quality),
            "momentum_delta_last3": self._tool_delta(hist["momentum"], lookback=3),
            "momentum_slope_last3": self._tool_slope_per_tick(hist["momentum"], lookback=3),
            "adverse_recent_velocity": adverse_recent_velocity,
            "adverse_session_velocity": adverse_session_velocity,
            "adverse_per_trade_last5": self._adverse_per_trade_last_n(lookback=5),
            "adverse_per_minute_last10": self._tool_velocity_per_minute(
                hist["adverse_session"], hist["timestamp"], lookback=5
            ),
        }

    def _make_exit_tool_history(self) -> Dict[str, Deque[Any]]:
        """Create a clean per-position EXIT_ANALYSIS telemetry buffer."""
        return {
            "atr": deque(maxlen=10),
            "ema_gap": deque(maxlen=10),
            "ema_fast": deque(maxlen=10),
            "ema_slow": deque(maxlen=10),
            "momentum": deque(maxlen=10),
            "timestamp": deque(maxlen=10),
        }

    def _reset_exit_tool_history(self) -> None:
        """Reset EXIT_ANALYSIS buffers when a new position opens."""
        self._exit_tool_history = self._make_exit_tool_history()
        self._latest_exit_market_snapshot = {}

    def _update_exit_tool_history(
        self,
        *,
        timestamp: datetime,
        atr: Any,
        ema_gap: Any,
        ema_fast: Any = None,
        ema_slow: Any = None,
        momentum: Any = None,
    ) -> None:
        """Append one in-trade market snapshot for exit-reason diagnostics."""
        hist = self._exit_tool_history
        hist["timestamp"].append(timestamp)
        hist["atr"].append(self._tool_float(atr))
        hist["ema_gap"].append(self._tool_float(ema_gap))
        hist["ema_fast"].append(self._tool_float(ema_fast))
        hist["ema_slow"].append(self._tool_float(ema_slow))
        hist["momentum"].append(self._tool_float(momentum))

    def _build_exit_market_snapshot(
        self,
        *,
        timestamp: datetime,
        current_price: float,
        updated_tick: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """
        Build the latest EXIT_ANALYSIS market-structure snapshot.

        This is intentionally separate from _entry_tool_history so entry
        telemetry remains pre-entry only while exit telemetry captures the
        in-trade path up to the exit tick.
        """
        tick = dict(updated_tick or {})
        fast_ema_val = tick.get("fast_ema")
        slow_ema_val = tick.get("slow_ema")
        atr_val = tick.get("atr")

        try:
            ema_gap_val = (
                float(fast_ema_val) - float(slow_ema_val)
                if fast_ema_val is not None and slow_ema_val is not None
                else tick.get("ema_gap")
            )
        except Exception:
            ema_gap_val = tick.get("ema_gap")

        try:
            momentum_quality = float(self.signal_generator.get_momentum_quality() or 0.0)
        except Exception:
            momentum_quality = None

        self._update_exit_tool_history(
            timestamp=timestamp,
            atr=atr_val,
            ema_gap=ema_gap_val,
            ema_fast=fast_ema_val,
            ema_slow=slow_ema_val,
            momentum=momentum_quality,
        )

        hist = self._exit_tool_history
        atr_now = self._tool_float(atr_val)
        atr_delta_last3 = self._tool_delta(hist["atr"], lookback=3)
        atr_delta_last5 = self._tool_delta(hist["atr"], lookback=5)
        atr_pct_change_last3 = None
        try:
            atr_prev3 = list(hist["atr"])[-4]
            if atr_prev3 not in (None, 0):
                atr_pct_change_last3 = (atr_now - float(atr_prev3)) / abs(float(atr_prev3)) * 100.0
        except Exception:
            pass

        ema_gap_slope = self._tool_slope_per_tick(hist["ema_gap"], lookback=3)
        ema_fast_slope = self._tool_slope_per_tick(hist["ema_fast"], lookback=3)
        ema_slow_slope = self._tool_slope_per_tick(hist["ema_slow"], lookback=3)
        atr_slope = self._tool_slope_per_tick(hist["atr"], lookback=3)
        momentum_delta_last3 = self._tool_delta(hist["momentum"], lookback=3)
        momentum_slope_last3 = self._tool_slope_per_tick(hist["momentum"], lookback=3)

        ema_slope_direction = None
        if ema_gap_slope is not None:
            if ema_gap_slope > 0.02:
                ema_slope_direction = "UP"
            elif ema_gap_slope < -0.02:
                ema_slope_direction = "DOWN"
            else:
                ema_slope_direction = "FLAT"

        ema_fast_slope_label = None
        if ema_fast_slope is not None:
            if ema_fast_slope > 0.03:
                ema_fast_slope_label = "STRONG_UP"
            elif ema_fast_slope > 0.01:
                ema_fast_slope_label = "UP"
            elif ema_fast_slope < -0.03:
                ema_fast_slope_label = "STRONG_DOWN"
            elif ema_fast_slope < -0.01:
                ema_fast_slope_label = "DOWN"
            else:
                ema_fast_slope_label = "FLAT"

        snapshot = {
            "exit_snapshot_time": timestamp.isoformat() if timestamp is not None else None,
            "exit_current_price": self._tool_float(current_price),
            "exit_ema_fast": self._tool_float(fast_ema_val),
            "exit_ema_slow": self._tool_float(slow_ema_val),
            "exit_ema_gap": self._tool_float(ema_gap_val),
            "exit_ema_gap_slope_points": ema_gap_slope,
            "exit_ema_fast_slope_points": ema_fast_slope,
            "exit_ema_slow_slope_points": ema_slow_slope,
            "exit_ema_slope_direction": ema_slope_direction,
            "exit_ema_fast_slope": ema_fast_slope_label,
            "exit_atr": atr_now,
            "exit_atr_slope_points": atr_slope,
            "exit_atr_delta_last3": atr_delta_last3,
            "exit_atr_delta_last5": atr_delta_last5,
            "exit_atr_pct_change_last3": atr_pct_change_last3,
            "exit_atr_expanding": atr_delta_last3 > 0 if atr_delta_last3 is not None else None,
            "exit_atr_contracting": atr_delta_last3 < 0 if atr_delta_last3 is not None else None,
            "exit_momentum_quality": self._tool_float(momentum_quality),
            "exit_momentum_delta_last3": momentum_delta_last3,
            "exit_momentum_slope_last3": momentum_slope_last3,
            "early_failure_stage": int(
                (getattr(self, "_active_position_management", {}) or {}).get(
                    "stage", 0
                )
                or 0
            ),
            "early_failure_high_atr_risk": bool(
                (getattr(self, "_active_position_management", {}) or {}).get(
                    "high_atr_risk", False
                )
            ),
            "early_failure_reduce_applied": bool(
                (getattr(self, "_active_position_management", {}) or {}).get(
                    "reduce_applied", False
                )
            ),
        }
        self._latest_exit_market_snapshot = snapshot
        return snapshot

    def _early_failure_is_high_atr_risk(self, state: Dict[str, Any]) -> bool:
        """Return whether the entry belongs to the selective ATR risk class."""
        if not self.early_failure_atr_filter_enabled:
            return False

        rule_id = str(state.get("entry_rule_id") or "").upper()
        is_negative_rule = bool(re.search(r"(?:^|[_-])NEG(?:[_-]|$)", rule_id))
        if (
            self.early_failure_atr_require_negative_entry_rule
            and not is_negative_rule
        ):
            return False

        atr_change = self._tool_float(
            state.get("entry_atr_pct_change_last3")
        )
        if atr_change is None:
            return False
        return (
            self.early_failure_atr_pct_change_min
            <= atr_change
            < self.early_failure_atr_pct_change_max
        )

    def _early_failure_price_state(
        self,
        *,
        timestamp: datetime,
        current_price: float,
    ) -> Tuple[Optional[float], bool]:
        """Return recent price velocity and whether price progress is stalled."""
        self._early_management_price_history.append(
            (timestamp, float(current_price))
        )
        lookback = max(1.0, self.early_failure_stagnation_lookback_seconds)
        prior = None
        for prior_timestamp, prior_price in reversed(self._early_management_price_history):
            elapsed = (timestamp - prior_timestamp).total_seconds()
            if elapsed >= lookback:
                prior = (prior_timestamp, prior_price, elapsed)
                break
        if prior is None:
            return None, False
        _, prior_price, elapsed_seconds = prior
        if elapsed_seconds <= 0.0:
            return None, False
        velocity_per_minute = (
            (float(current_price) - float(prior_price))
            / (elapsed_seconds / 60.0)
        )
        price_change = float(current_price) - float(prior_price)
        stalled = price_change <= self.early_failure_stagnation_tolerance_points
        return velocity_per_minute, stalled

    def _persist_early_failure_state(
        self,
        *,
        stage: int,
        reduce_applied: Optional[bool] = None,
        checkpoint_time: Optional[datetime] = None,
    ) -> None:
        state = self._active_position_management
        if not state:
            return
        state["stage"] = max(int(state.get("stage", 0) or 0), int(stage))
        if reduce_applied is not None:
            state["reduce_applied"] = bool(reduce_applied)
        position_id = state.get("position_id")
        manager = getattr(self, "position_manager", None)
        updater = getattr(manager, "update_early_failure_state", None)
        if callable(updater) and position_id is not None:
            try:
                updater(
                    str(position_id),
                    stage=int(stage),
                    reduce_applied=reduce_applied,
                    checkpoint_time=checkpoint_time,
                )
            except Exception:
                logger.exception(
                    "Failed to persist early failure state for %s",
                    position_id,
                )

    def _log_early_failure_state(
        self,
        *,
        timestamp: datetime,
        current_price: float,
        elapsed_seconds: float,
        stage: int,
        action: str,
        reason: str,
        velocity_per_minute: Optional[float],
        stalled: bool,
        unrealized_r: Optional[float],
        live_atr_weakening: bool,
        high_atr_risk: bool,
        live_momentum_delta_last3: Optional[float] = None,
        live_atr_slope_points: Optional[float] = None,
        low_energy: bool = False,
        selective_late_weakening: bool = False,
    ) -> None:
        if not self.early_failure_log_state:
            return
        execute = self.early_failure_execute and (
            action != "REDUCE" or getattr(self, "config", {}).get("run_profile") != "STREAM_LIVE"
        )
        try:
            analysis_logger.info(
                "[EARLY_FAILURE_STATE] %s",
                json.dumps(
                    {
                        "event": "EARLY_FAILURE_STATE",
                        "timestamp": timestamp.isoformat(),
                        "position_id": self._active_position_management.get("position_id"),
                        "entry_decision_id": self.position_entry_decision_id,
                        "elapsed_seconds": round(float(elapsed_seconds), 3),
                        "stage": int(stage),
                        "current_price": round(float(current_price), 4),
                        "price_velocity_per_minute": (
                            round(float(velocity_per_minute), 4)
                            if velocity_per_minute is not None
                            else None
                        ),
                        "price_progress_stalled": bool(stalled),
                        "unrealized_r": (
                            round(float(unrealized_r), 4)
                            if unrealized_r is not None
                            else None
                        ),
                        "high_atr_risk": bool(high_atr_risk),
                        "live_atr_weakening": bool(live_atr_weakening),
                        "live_momentum_delta_last3": (
                            round(float(live_momentum_delta_last3), 4)
                            if live_momentum_delta_last3 is not None
                            else None
                        ),
                        "live_atr_slope_points": (
                            round(float(live_atr_slope_points), 4)
                            if live_atr_slope_points is not None
                            else None
                        ),
                        "low_energy": bool(low_energy),
                        "selective_late_weakening": bool(selective_late_weakening),
                        "action": str(action),
                        "reason": str(reason),
                        "execute": bool(execute),
                        "execution_mode": "ACTIVE" if execute else "SHADOW",
                    },
                    default=str,
                    separators=(",", ":"),
                ),
            )
        except Exception:
            logger.exception("Early failure state logging failed")

    def _check_csv_metric_exit(self, timestamp, price, tick):
        from myQuant.core.metric_failure_exit import trigger
        state = getattr(self, "_active_position_management", None) or {}
        manager = getattr(self, "position_manager", None)
        position = getattr(manager, "positions", {}).get(str(state.get("position_id")))
        live_metrics = dict(getattr(self, "_latest_exit_market_snapshot", {}) or {})
        rule = trigger(
            getattr(self, "metric_exit_rules", []),
            state,
            position,
            tick,
            price,
            live_metrics=live_metrics,
        )
        if rule is None:
            return None
        current_atr = live_metrics.get("exit_atr")
        entry_atr = state.get("entry_atr")
        current_gap = live_metrics.get("exit_ema_gap")
        try:
            current_gap_over_atr = float(current_gap) / float(current_atr)
        except (TypeError, ValueError, ZeroDivisionError):
            current_gap_over_atr = None
        try:
            atr_to_entry_atr = float(current_atr) / float(entry_atr)
        except (TypeError, ValueError, ZeroDivisionError):
            atr_to_entry_atr = None
        analysis_logger.info("[METRIC_EXIT_TRIGGER] %s", json.dumps({
            "rule_id": rule, "position_id": state.get("position_id"),
            "timestamp": timestamp.isoformat(), "price": price,
            "fast_ema": tick.get("fast_ema"), "slow_ema": tick.get("slow_ema"),
            "entry_atr": entry_atr,
            "current_atr": current_atr,
            "current_ema_gap": current_gap,
            "current_ema_gap_over_atr": current_gap_over_atr,
            "current_atr_to_entry_atr": atr_to_entry_atr,
            "current_ema_fast_slope_points": live_metrics.get("exit_ema_fast_slope_points"),
            "current_ema_slow_slope_points": live_metrics.get("exit_ema_slow_slope_points"),
        }))
        return TradingSignal(action="CLOSE", timestamp=timestamp, price=price,
                             reason="Metric Exit: " + rule, metadata={"pre_tp1_only": True})

    def _check_early_failure_management(
        self,
        *,
        timestamp: datetime,
        current_price: float,
        updated_tick: Optional[Dict[str, Any]] = None,
    ) -> Optional[TradingSignal]:
        """Apply the 45/60-second non-TP1 management sequence.

        The policy deliberately uses entry ATR only as a selective risk class.
        A live price-progress failure and live ATR weakening are still required
        before the 45-second reduction.  This avoids turning the historical
        entry metric into a broad entry veto.
        """
        if not self.early_failure_management_enabled:
            return None

        state = getattr(self, "_active_position_management", None)
        if not state:
            return None
        entry_time = state.get("entry_time") or self.position_entry_time
        entry_price = state.get("entry_price") or self.position_entry_price
        if entry_time is None or entry_price is None:
            return None

        try:
            elapsed_seconds = (timestamp - entry_time).total_seconds()
            entry_price_f = float(entry_price)
            current_price_f = float(current_price)
        except Exception:
            return None
        if elapsed_seconds < 0.0:
            return None

        manager = getattr(self, "position_manager", None)
        position = None
        if manager is not None:
            positions = getattr(manager, "positions", {})
            position = positions.get(str(state.get("position_id")))
        if position is None:
            return None

        tp_executed = list(getattr(position, "tp_executed", []) or [])
        # Option C uses the same completion boundary for paper and provider
        # positions. Price touches and partial fills do not change this phase.
        state["tp1_seen"] = bool(tp_executed and tp_executed[0])
        if state["tp1_seen"]:
            return None

        velocity_per_minute, stalled = self._early_failure_price_state(
            timestamp=timestamp,
            current_price=current_price_f,
        )
        if velocity_per_minute is None:
            return None

        stop_loss_price = self._tool_float(
            getattr(position, "stop_loss_price", None)
        )
        risk_points = (
            entry_price_f - stop_loss_price
            if stop_loss_price is not None
            else None
        )
        unrealized_r = None
        if risk_points is not None and risk_points > 0.0:
            unrealized_r = (current_price_f - entry_price_f) / risk_points

        live_snapshot = dict(getattr(self, "_latest_exit_market_snapshot", {}) or {})
        live_atr_pct = self._tool_float(
            live_snapshot.get("exit_atr_pct_change_last3")
        )
        live_atr_weakening = (
            live_atr_pct is not None
            and self.early_failure_atr_pct_change_min
            <= live_atr_pct
            < self.early_failure_atr_pct_change_max
        )
        live_momentum_delta_last3 = self._tool_float(
            live_snapshot.get("exit_momentum_delta_last3")
        )
        live_atr_slope_points = self._tool_float(
            live_snapshot.get("exit_atr_slope_points")
        )
        entry_rule_id = str(state.get("entry_rule_id") or "").upper()
        negative_entry_rule = bool(
            re.search(r"(?:^|[_-])NEG(?:[_-]|$)", entry_rule_id)
        )
        high_atr_risk = bool(state.get("high_atr_risk", False))
        severe_adverse = (
            velocity_per_minute <= self.early_failure_exit_velocity_threshold
        )
        adverse = velocity_per_minute <= self.early_failure_reduce_velocity_threshold
        losing = unrealized_r is None or unrealized_r <= 0.0
        low_energy = velocity_per_minute > (
            self.early_failure_late_selective_low_energy_velocity_min
        )
        selective_late_weakening = (
            self.early_failure_late_selective_enabled
            and self.early_failure_late_selective_min_seconds
            <= elapsed_seconds
            <= self.early_failure_late_selective_max_seconds
            and (
                not self.early_failure_late_selective_require_negative_entry_rule
                or negative_entry_rule
            )
            and live_momentum_delta_last3 is not None
            and live_momentum_delta_last3
            < self.early_failure_late_selective_momentum_delta_max
            and live_atr_slope_points is not None
            and live_atr_slope_points
            <= self.early_failure_late_selective_atr_slope_max
            and low_energy
            and stalled
            and losing
        )

        stage = int(state.get("stage", 0) or 0)
        action = "HOLD"
        reason = "CHECKPOINT_NOT_TRIGGERED"
        signal: Optional[TradingSignal] = None

        if stage < 1 and elapsed_seconds >= self.early_failure_stage1_seconds:
            stage = 1
            reason = "45S_NO_TP1_RECOVERING_OR_NOT_SELECTIVE"
            if (
                severe_adverse
                and stalled
                and losing
                and (
                    unrealized_r is None
                    or unrealized_r <= self.early_failure_stage1_exit_r
                )
            ):
                action = "EXIT"
                reason = "45S_NO_TP1_SEVERE_ADVERSE"
                if self.early_failure_execute:
                    signal = TradingSignal(
                        action="CLOSE",
                        timestamp=timestamp,
                        price=current_price_f,
                        reason=f"CTS1-EARLY-EXIT | {reason}",
                        metadata={"early_failure_stage": 1, "pre_tp1_only": True},
                    )
            elif (
                high_atr_risk
                and live_atr_weakening
                and adverse
                and stalled
                and losing
            ):
                action = "REDUCE"
                reason = "45S_NO_TP1_SELECTIVE_ATR_ADVERSE"
                if self.early_failure_execute and getattr(self, "config", {}).get("run_profile") != "STREAM_LIVE":
                    self._persist_early_failure_state(
                        stage=stage, reduce_applied=True, checkpoint_time=timestamp,
                    )
                    signal = TradingSignal(
                        action="CLOSE_PARTIAL",
                        timestamp=timestamp,
                        price=current_price_f,
                        reason=f"CTS1-EARLY-REDUCE | {reason}",
                        metadata={
                            "early_failure_stage": 1,
                            "pre_tp1_only": True,
                            "close_fraction": self.early_failure_reduce_fraction,
                        },
                    )
            self._persist_early_failure_state(
                stage=stage,
                reduce_applied=state.get("reduce_applied"),
                checkpoint_time=timestamp,
            )
            self._log_early_failure_state(
                timestamp=timestamp,
                current_price=current_price_f,
                elapsed_seconds=elapsed_seconds,
                stage=stage,
                action=action,
                reason=reason,
                velocity_per_minute=velocity_per_minute,
                stalled=stalled,
                unrealized_r=unrealized_r,
                live_atr_weakening=live_atr_weakening,
                high_atr_risk=high_atr_risk,
            )
            if signal is not None:
                return signal

        if stage < 2 and elapsed_seconds >= self.early_failure_stage2_seconds:
            stage = 2
            reason = "60S_NO_TP1_RECOVERING_OR_NOT_SELECTIVE"
            hard_damage = (
                stalled
                and losing
                and (
                    (
                        unrealized_r is not None
                        and unrealized_r <= self.early_failure_stage2_exit_r
                    )
                    or severe_adverse
                )
            )
            if hard_damage:
                action = "EXIT"
                reason = "60S_NO_TP1_NO_RECOVERY"
                if self.early_failure_execute:
                    signal = TradingSignal(
                        action="CLOSE",
                        timestamp=timestamp,
                        price=current_price_f,
                        reason=f"CTS1-EARLY-EXIT | {reason}",
                        metadata={"early_failure_stage": 2, "pre_tp1_only": True},
                    )
            elif selective_late_weakening and not state.get("reduce_applied"):
                action = "REDUCE"
                reason = "60S_NO_TP1_NEG_MOM_WEAK_ATR_LOW_ENERGY"
                if self.early_failure_execute and getattr(self, "config", {}).get("run_profile") != "STREAM_LIVE":
                    self._persist_early_failure_state(
                        stage=stage, reduce_applied=True, checkpoint_time=timestamp,
                    )
                    signal = TradingSignal(
                        action="CLOSE_PARTIAL",
                        timestamp=timestamp,
                        price=current_price_f,
                        reason=f"CTS1-EARLY-REDUCE | {reason}",
                        metadata={
                            "early_failure_stage": stage,
                            "pre_tp1_only": True,
                            "close_fraction": self.early_failure_late_selective_reduce_fraction,
                            "selective_late_weakening": True,
                        },
                    )
            self._persist_early_failure_state(
                stage=stage,
                reduce_applied=state.get("reduce_applied"),
                checkpoint_time=timestamp,
            )
            self._log_early_failure_state(
                timestamp=timestamp,
                current_price=current_price_f,
                elapsed_seconds=elapsed_seconds,
                stage=stage,
                action=action,
                reason=reason,
                velocity_per_minute=velocity_per_minute,
                stalled=stalled,
                unrealized_r=unrealized_r,
                live_atr_weakening=live_atr_weakening,
                high_atr_risk=high_atr_risk,
                live_momentum_delta_last3=live_momentum_delta_last3,
                live_atr_slope_points=live_atr_slope_points,
                low_energy=low_energy,
                selective_late_weakening=selective_late_weakening,
            )
            if signal is not None:
                return signal

        return None

    def _exit_info_float_any(self, exit_info: Dict[str, Any], keys: Sequence[str]) -> Optional[float]:
        """Return the first numeric value found in exit_info for partial/final detection."""
        for key in keys:
            try:
                if key in exit_info and exit_info.get(key) is not None:
                    return float(exit_info.get(key))
            except Exception:
                continue
        return None

    def _position_manager_remaining_qty(self, position_id: Any) -> Optional[float]:
        """
        Best-effort read of the remaining quantity from PositionManager after an
        exit callback.  This is intentionally defensive because PositionManager
        internals vary across test harnesses.
        """
        pm = getattr(self, "position_manager", None)
        if pm is None or position_id is None:
            return None

        def _read_qty(obj: Any) -> Optional[float]:
            if obj is None:
                return None
            for key in ["remaining_qty", "remaining_quantity", "quantity", "qty", "current_qty", "available_qty", "open_qty"]:
                try:
                    if isinstance(obj, dict) and key in obj and obj.get(key) is not None:
                        return float(obj.get(key))
                    if hasattr(obj, key) and getattr(obj, key) is not None:
                        return float(getattr(obj, key))
                except Exception:
                    continue
            return None

        # Common shapes: pm.positions[position_id], pm.open_positions[position_id]
        for attr in ["positions", "open_positions", "active_positions"]:
            try:
                container = getattr(pm, attr, None)
                if isinstance(container, dict) and position_id in container:
                    qty = _read_qty(container.get(position_id))
                    if qty is not None:
                        return qty
            except Exception:
                continue

        # Single active-position object/dict fallbacks.
        for attr in ["current_position", "position", "active_position"]:
            try:
                obj = getattr(pm, attr, None)
                if obj is None:
                    continue
                obj_id = None
                if isinstance(obj, dict):
                    obj_id = obj.get("position_id") or obj.get("id")
                else:
                    obj_id = getattr(obj, "position_id", None) or getattr(obj, "id", None)
                if obj_id is None or str(obj_id) == str(position_id):
                    qty = _read_qty(obj)
                    if qty is not None:
                        return qty
            except Exception:
                continue
        return None


    def _initialize_exit_analysis_position_qty_state(self, *, position_id: Any, entry_qty: Any) -> None:
        """Initialize the minimal TP1/TP2 quantity contract for one position_id."""
        try:
            if position_id is None:
                return
            qty = self._tool_float(entry_qty)
            self._exit_analysis_position_qty_by_id[str(position_id)] = {
                "position_id": str(position_id),
                "entry_qty": qty,
                "tp1_closed_qty": 0.0,
                "remaining_qty": qty,
            }
        except Exception:
            logger.exception("EXIT_ANALYSIS quantity-state initialization failed")

    def _get_exit_analysis_position_qty_state(self, position_id: Any) -> Dict[str, Any]:
        if position_id is None:
            return {}
        try:
            return self._exit_analysis_position_qty_by_id.setdefault(str(position_id), {
                "position_id": str(position_id),
                "entry_qty": None,
                "tp1_closed_qty": 0.0,
                "remaining_qty": None,
            })
        except Exception:
            return {}

    def _resolve_exit_scope_current_two_leg_default(
        self,
        *,
        exit_info: Dict[str, Any],
        position_id: Any,
        normalized_outcome: str,
    ) -> Tuple[bool, Optional[float], Optional[float], str, Optional[float], Optional[float]]:
        """
        Minimal current-default partial-exit contract for EXIT_ANALYSIS.

        Scope is controlled by position_id, not by a generic partial-exit engine:
          - TP1 can be partial or final. Scope follows actual remaining quantity.
          - TP1 closed quantity is the quantity reported by PositionManager.
          - TP2 is final and its closed quantity is entry_qty - TP1_closed_qty.
          - If a terminal exit (BSL/TSL/CTS/session/etc.) happens after TP1,
            it also closes the same remaining quantity.

        This deliberately avoids re-solving the broader historical partial-exit
        problem and matches the current defaults: two TP legs, 50% / 50%.
        """
        outcome = str(normalized_outcome or "").strip().upper()
        state = self._get_exit_analysis_position_qty_state(position_id)

        entry_qty = self._tool_float(state.get("entry_qty"))
        if entry_qty is None:
            entry_qty = self._exit_info_float_any(exit_info, [
                "entry_qty", "position_entry_qty", "original_qty", "position_qty", "qty_before", "quantity_before"
            ])
            if entry_qty is not None:
                state["entry_qty"] = entry_qty

        tp1_closed_qty = self._tool_float(state.get("tp1_closed_qty"), 0.0) or 0.0
        closed_qty = self._exit_info_float_any(exit_info, [
            "closed_qty", "closed_quantity", "exit_qty", "executed_qty", "requested_qty", "quantity", "qty"
        ])

        if exit_info.get("confirmed_execution"):
            entry_qty = float(exit_info["entry_qty"])
            remaining_qty = float(exit_info["remaining_qty"])
            if outcome == "TP1":
                tp1_closed_qty += float(exit_info["quantity"])
            state.update(entry_qty=entry_qty, tp1_closed_qty=tp1_closed_qty, remaining_qty=remaining_qty)
            return (remaining_qty == 0, closed_qty, remaining_qty, "CONFIRMED_EXECUTION_QUANTITY",
                    entry_qty, tp1_closed_qty)

        if outcome == "TP1":
            # TP1 scope is determined only from actual quantity data. A one-lot
            # position whose TP1 closes the full entry quantity is a final exit.
            remaining_qty = self._exit_info_float_any(exit_info, [
                "remaining_qty", "remaining_quantity", "remaining_after_request",
                "remaining_position_qty", "open_qty", "available_qty_after",
            ])
            if remaining_qty is None:
                remaining_qty = self._position_manager_remaining_qty(position_id)
            if remaining_qty is None and entry_qty is not None and closed_qty is not None:
                remaining_qty = max(0.0, float(entry_qty) - float(closed_qty))

            if closed_qty is not None:
                tp1_closed_qty = float(closed_qty)
                state["tp1_closed_qty"] = tp1_closed_qty
            if remaining_qty is not None:
                state["remaining_qty"] = float(remaining_qty)

            is_final = remaining_qty is not None and float(remaining_qty) <= 0.0
            scope_reason = (
                "TP1_FINAL_FULL_POSITION"
                if is_final
                else "TP1_PARTIAL_REMAINING_POSITION"
                if remaining_qty is not None
                else "TP1_SCOPE_UNRESOLVED_MISSING_QUANTITY"
            )
            return is_final, closed_qty, remaining_qty, scope_reason, entry_qty, tp1_closed_qty

        if outcome == "TP2":
            # Current contract: TP2 is the final TP leg. Closed quantity is the
            # remainder, not a separately guessed percentage.
            if entry_qty is not None:
                closed_qty = max(0.0, float(entry_qty) - float(tp1_closed_qty or 0.0))
            remaining_qty = 0.0
            state["remaining_qty"] = 0.0
            return True, closed_qty, remaining_qty, "TP2_FINAL_REMAINDER_CURRENT_DEFAULT", entry_qty, tp1_closed_qty

        # Non-TP exits are normally terminal in the current two-leg default,
        # but the early CTS policy deliberately supports a non-TP partial
        # reduction.  PositionManager supplies remaining_qty after the close;
        # honor it so strategy ownership remains active for the remainder.
        explicit_remaining_qty = self._exit_info_float_any(exit_info, [
            "remaining_qty", "remaining_quantity", "remaining_after_request",
            "remaining_position_qty", "open_qty", "available_qty_after",
        ])
        if explicit_remaining_qty is not None and explicit_remaining_qty > 0.0:
            if closed_qty is None and entry_qty is not None:
                closed_qty = max(
                    0.0,
                    float(entry_qty) - float(explicit_remaining_qty),
                )
            remaining_qty = float(explicit_remaining_qty)
            state["remaining_qty"] = remaining_qty
            return (
                False,
                closed_qty,
                remaining_qty,
                "NON_TP_PARTIAL_REMAINING_POSITION",
                entry_qty,
                tp1_closed_qty,
            )

        if closed_qty is None and entry_qty is not None:
            closed_qty = max(0.0, float(entry_qty) - float(tp1_closed_qty or 0.0))
        remaining_qty = 0.0
        state["remaining_qty"] = 0.0
        return True, closed_qty, remaining_qty, "TERMINAL_FINAL_FOR_POSITION_ID", entry_qty, tp1_closed_qty

    def _infer_exit_is_final_close(
        self,
        *,
        exit_info: Dict[str, Any],
        position_id: Any,
    ) -> Tuple[bool, Optional[float], Optional[float]]:
        """
        Decide whether an exit callback is a final position close or a partial
        exit leg.  EXIT_ANALYSIS is emitted for both, but only final exits clear
        active position state.

        Priority:
          1. explicit final/partial flags from PositionManager
          2. remaining quantity in exit_info
          3. remaining quantity visible in PositionManager
          4. closed vs original quantity if both are present
          5. conservative fallback: TP1 is partial, all other exits are final
        """
        # Explicit booleans first.
        for key in ["is_final_exit", "final_exit", "fully_closed", "is_fully_closed", "position_closed"]:
            try:
                if key in exit_info and exit_info.get(key) is not None:
                    return bool(exit_info.get(key)), self._exit_info_float_any(exit_info, ["closed_qty", "closed_quantity", "exit_qty", "quantity", "qty"]), self._exit_info_float_any(exit_info, ["remaining_qty", "remaining_quantity", "remaining_after_request", "remaining_position_qty"])
            except Exception:
                pass
        for key in ["is_partial_exit", "partial_exit", "is_partial"]:
            try:
                if key in exit_info and exit_info.get(key) is not None:
                    is_partial = bool(exit_info.get(key))
                    return (not is_partial), self._exit_info_float_any(exit_info, ["closed_qty", "closed_quantity", "exit_qty", "quantity", "qty"]), self._exit_info_float_any(exit_info, ["remaining_qty", "remaining_quantity", "remaining_after_request", "remaining_position_qty"])
            except Exception:
                pass

        closed_qty = self._exit_info_float_any(exit_info, [
            "closed_qty", "closed_quantity", "exit_qty", "executed_qty", "requested_qty", "quantity", "qty"
        ])
        remaining_qty = self._exit_info_float_any(exit_info, [
            "remaining_qty", "remaining_quantity", "remaining_after_request", "remaining_position_qty", "open_qty", "available_qty_after"
        ])
        if remaining_qty is None:
            remaining_qty = self._position_manager_remaining_qty(position_id)
        if remaining_qty is not None:
            return remaining_qty <= 0.0, closed_qty, remaining_qty

        original_qty = self._exit_info_float_any(exit_info, [
            "qty_before", "quantity_before", "position_qty_before", "original_qty", "position_qty"
        ])
        if closed_qty is not None and original_qty is not None:
            return closed_qty >= original_qty, closed_qty, max(0.0, original_qty - closed_qty)

        # Conservative fallback for the current two-leg configuration: TP1 is a
        # partial milestone; TP2/CTS/BSL/TSL/session exits are final.  If future
        # configs allow TP1 as 100%, PositionManager should supply remaining_qty.
        reason = str(exit_info.get("exit_reason", "") or "").strip().lower()
        if "take profit 1" in reason or re.search(r"\btp\s*1\b", reason):
            return False, closed_qty, remaining_qty
        return True, closed_qty, remaining_qty

    def _log_exit_analysis(
        self,
        *,
        exit_info: Dict[str, Any],
        exit_event: ExitPatternEvent,
        position_entry_time: Optional[datetime],
        position_entry_price: Optional[float],
        entry_decision_id: Optional[str],
        is_final_exit: bool = True,
        closed_qty: Optional[float] = None,
        remaining_qty: Optional[float] = None,
        exit_scope_reason: str = "",
        position_entry_qty: Optional[float] = None,
        tp1_closed_qty: Optional[float] = None,
    ) -> None:
        """Emit one full-precision EXIT_ANALYSIS JSON event for ProcessLog."""
        if not bool(getattr(self, "exit_analysis_logging_enabled", True)):
            return

        exit_time = exit_event.exit_time
        exit_price = exit_event.exit_price

        duration_sec = None
        try:
            if position_entry_time is not None and exit_time is not None:
                duration_sec = max(0.0, (exit_time - position_entry_time).total_seconds())
        except Exception:
            duration_sec = None

        signed_points = None
        try:
            if position_entry_price is not None and exit_price is not None:
                signed_points = float(exit_price) - float(position_entry_price)
        except Exception:
            signed_points = None

        event: Dict[str, Any] = {
            "event": "EXIT_ANALYSIS",
            "schema_version": str(getattr(self, "exit_analysis_schema_version", "EXIT_ANALYSIS_V1")),
            "source": "liveStrategy.on_position_exit",
            "exit_scope": "FINAL" if bool(is_final_exit) else "PARTIAL",
            "is_final_exit": bool(is_final_exit),
            "closed_qty": self._tool_float(closed_qty),
            "remaining_qty": self._tool_float(remaining_qty),
            "position_entry_qty": self._tool_float(position_entry_qty),
            "tp1_closed_qty": self._tool_float(tp1_closed_qty),
            "exit_scope_reason": str(exit_scope_reason or ""),
            "position_id": exit_event.position_id or exit_info.get("position_id"),
            "entry_decision_id": entry_decision_id,
            "entry_time": position_entry_time.isoformat() if position_entry_time is not None else None,
            "exit_time": exit_time.isoformat() if exit_time is not None else None,
            "duration_sec": duration_sec,
            "entry_price": self._tool_float(position_entry_price),
            "exit_price": self._tool_float(exit_price),
            "signed_points": signed_points,
            "loss_points": self._tool_float(exit_event.loss_points, 0.0),
            "pnl": self._tool_float(exit_event.pnl, 0.0),
            "exit_reason_raw": exit_event.raw_exit_reason,
            "exit_outcome": exit_event.normalized_outcome,
            "exit_family": exit_event.normalized_family,
            "severity_tier": exit_event.severity_tier,
            "was_adverse": bool(exit_event.was_adverse),
            "was_severe": bool(exit_event.was_severe),
        }

        if bool(getattr(self, "exit_analysis_include_market_snapshot", True)):
            event.update(dict(getattr(self, "_latest_exit_market_snapshot", {}) or {}))

        try:
            snapshot_price = event.get("exit_current_price")
            if snapshot_price is not None and exit_price is not None:
                event["exit_snapshot_price_diff"] = float(exit_price) - float(snapshot_price)
            snap_ts = event.get("exit_snapshot_time")
            if snap_ts and exit_time is not None:
                snap_dt = pd.to_datetime(snap_ts, errors="coerce")
                exit_dt = pd.to_datetime(exit_time, errors="coerce")
                if not pd.isna(snap_dt) and not pd.isna(exit_dt):
                    try:
                        event["exit_snapshot_age_sec"] = max(0.0, (exit_dt - snap_dt).total_seconds())
                    except TypeError:
                        event["exit_snapshot_age_sec"] = max(0.0, (exit_dt.tz_localize(None) - snap_dt.tz_localize(None)).total_seconds())
        except Exception:
            pass

        analysis_logger.info(
            "EXIT_ANALYSIS %s",
            json.dumps(event, default=str, separators=(",", ":")),
        )

    def _canonical_entry_side(self) -> Optional[str]:
        """Return option side from the configured instrument symbol only.

        This is a single authoritative source. No filename inference, default,
        or secondary source is used. A non-option or unparseable symbol remains
        genuinely unavailable as None.
        """
        instrument_config = self.config_accessor.get("instrument")
        if not hasattr(instrument_config, "get"):
            return None
        symbol = instrument_config.get("symbol")
        text = str(symbol or "").strip().upper()
        if not text:
            return None

        match = re.search(r"(CALL|PUT|CE|PE|C|P)$", text)
        if match is None:
            return None
        token = match.group(1)
        return "C" if token in {"CALL", "CE", "C"} else "P"

    def _refresh_canonical_entry_feature_snapshot(
        self,
        *,
        timestamp,
        current_price,
        updated_tick,
    ):
        """Refresh canonical EPE entry features while flat.

        This is the authoritative live source for csv_live_v1 EPE features.
        It is intentionally upstream of entry gates so the first raw entry
        candidate never has to bootstrap its own ATR-slope history.

        Returns None only when raw market inputs needed to build the snapshot
        are genuinely unavailable on this tick. While EPE is enabled, the
        pre-entry readiness gate pauses scanning only until the EPE engine's
        current mandatory contract is ready. In CLASSIFY_ONLY mode, optional
        EntryRules dimensions remain classification-only and never gate entry.
        """
        tick_dict = dict(updated_tick or {})
        cache_key = (timestamp, float(current_price))
        cached = getattr(self, "_last_canonical_entry_feature_snapshot", None)
        if isinstance(cached, dict) and cached.get("_cache_key") == cache_key:
            cached.update(self._preentry_market_window.snapshot())
            return cached

        atr_val = tick_dict.get("atr")
        fast_ema_val = tick_dict.get("fast_ema")
        slow_ema_val = tick_dict.get("slow_ema")
        if atr_val is None or fast_ema_val is None or slow_ema_val is None:
            self._last_canonical_entry_feature_snapshot = None
            return None

        ema_gap_val = float(fast_ema_val) - float(slow_ema_val)

        session_anchor = self._tool_float(self.entry_telemetry_session_high)
        recent_anchor = (
            max(self.entry_telemetry_recent_prices)
            if self.entry_telemetry_recent_prices
            else None
        )
        recent_anchor = self._tool_float(recent_anchor)

        adverse_points_recent_high = (
            max(0.0, float(recent_anchor) - float(current_price))
            if recent_anchor is not None
            else None
        )
        adverse_points_session_high = (
            max(0.0, float(session_anchor) - float(current_price))
            if session_anchor is not None
            else None
        )

        momentum_quality = self._tool_float(
            self.signal_generator.get_momentum_quality()
        )
        snapshot = self._build_entry_tool_snapshot(
            timestamp=timestamp,
            current_price=float(current_price),
            atr=atr_val,
            ema_gap=ema_gap_val,
            momentum_quality=momentum_quality,
            adverse_points_recent_high=adverse_points_recent_high,
            adverse_points_session_high=adverse_points_session_high,
            ema_fast=fast_ema_val,
            ema_slow=slow_ema_val,
        )
        snapshot["green_ticks"] = int(
            self.signal_generator.get_green_bars_count()
        )

        missing_contract_keys = [
            key for key in ("entry_atr_slope", "entry_ema_gap_signed", "entry_atr")
            if key not in snapshot
        ]
        if missing_contract_keys:
            raise RuntimeError(
                "Canonical EPE feature snapshot contract broken: "
                f"missing={missing_contract_keys}, keys={sorted(snapshot.keys())}"
            )

        snapshot["_cache_key"] = cache_key
        snapshot["_timestamp"] = timestamp
        self._last_canonical_entry_feature_snapshot = snapshot
        return snapshot

    @staticmethod
    def _canonical_metric_is_ready(value: Any) -> bool:
        """Return True only for a finite, non-missing numeric metric."""
        if value is None:
            return False
        try:
            if pd.isna(value):
                return False
        except (TypeError, ValueError):
            pass
        try:
            return bool(np.isfinite(float(value)))
        except (TypeError, ValueError, OverflowError):
            return False

    def _required_epe_entry_scan_features(self) -> Tuple[str, ...]:
        """Resolve the complete canonical market-feature readiness contract.

        The EPE engine owns the schema. In ALLOW_LIST mode it may include
        optional EntryRules dimensions. In CLASSIFY_ONLY mode it returns only
        mandatory decision inputs so positive classification cannot delay a
        baseline entry. The fallback preserves compatibility with older engines.
        """
        resolver = getattr(
            self.entry_permission_engine,
            "readiness_required_market_features",
            None,
        )
        if callable(resolver):
            required = tuple(str(name) for name in resolver())
        else:
            required = ("entry_atr_slope", "entry_ema_gap_signed")
        return tuple(sorted(set(required)))

    def _feed_canonical_entry_snapshot_to_epe(
        self,
        snapshot: Dict[str, Any],
    ) -> None:
        """Atomically feed the current canonical snapshot to EPE."""
        engine = self.entry_permission_engine
        engine.p1_signed_drift_fraction = self._preentry_market_window.signed_drift_fraction()
        rebound = self._preentry_market_window.rebound_snapshot()
        gap_change = snapshot.get("ema_gap_delta_last5")
        gap_ratio = snapshot.get("ema_gap_over_atr")
        if (getattr(engine, "p1_requalification_armed", False)
                and gap_change is not None and gap_ratio is not None
                and gap_change > 0 and gap_ratio < 1.20):
            engine.p1_requalification_armed = False
            logger.warning("[P1_REQUALIFIED] gap_change=%s gap_ratio=%s", gap_change, gap_ratio)
        previous = getattr(self, "_previous_completed_parent_targets", None)
        timestamp = snapshot.get("_timestamp")
        previous_parent_both_targets = None
        if previous is not None and isinstance(timestamp, datetime):
            completed_at, previous_value = previous
            if isinstance(completed_at, datetime) and completed_at.date() == timestamp.date() and completed_at <= timestamp:
                previous_parent_both_targets = previous_value
        self.entry_permission_engine.update_market_features(
            previous_parent_both_targets=previous_parent_both_targets,
            entry_atr_slope=snapshot.get("entry_atr_slope"),
            entry_ema_gap_signed=snapshot.get("entry_ema_gap_signed"),
            momentum_delta_last3=snapshot.get("momentum_delta_last3"),
            ema_gap_slope_points=snapshot.get("ema_gap_slope_points"),
            entry_atr=snapshot.get("entry_atr"),
            adverse_recent_velocity=snapshot.get("adverse_recent_velocity"),
            adverse_per_minute_last10=snapshot.get("adverse_per_minute_last10"),
            adverse_points_session_high=snapshot.get("adverse_points_session_high"),
            adverse_points_recent_high=snapshot.get("adverse_points_recent_high"),
            green_ticks=snapshot.get("green_ticks"),
            atr_delta_last5=snapshot.get("atr_delta_last5"),
            momentum_quality=snapshot.get("momentum_quality"),
            adverse_per_trade_last5=snapshot.get("adverse_per_trade_last5"),
            ema_gap_delta_last5=snapshot.get("ema_gap_delta_last5"),
            ema_gap_delta_last3=snapshot.get("ema_gap_delta_last3"),
            ema_fast_slope_points=snapshot.get("ema_fast_slope_points"),
            ema_gap_over_atr=snapshot.get("ema_gap_over_atr"),
            atr_pct_premium=snapshot.get("atr_pct_premium"),
            price_above_fast_atr=snapshot.get("price_above_fast_atr"),
            bearish_ema_share_180s=snapshot.get("bearish_ema_share_180s"),
            price_range_position_180s=snapshot.get("price_range_position_180s"),
            slow_slope_atr=snapshot.get("slow_slope_atr"),
            entry_atr_to_median_180s=snapshot.get("entry_atr_to_median_180s"),
            fast_slope_atr=snapshot.get("fast_slope_atr"),
            signed_drift_fraction_180s=engine.p1_signed_drift_fraction,
            signed_drift_fraction_30s=snapshot.get("signed_drift_fraction_30s"),
            rebound_decline_points_180s=rebound["rebound_decline_points_180s"],
            rebound_unrecovered_fraction_180s=rebound["rebound_unrecovered_fraction_180s"],
            rebound_180s_status=rebound["rebound_180s_status"],
            side=self._canonical_entry_side(),
            **self._preentry_market_window.entry_quality_snapshot(
                timestamp=timestamp, entry_atr=snapshot.get("entry_atr"),
            ),
        )

    def _prepare_epe_entry_scanning(
        self,
        *,
        timestamp: datetime,
        current_price: float,
        snapshot: Optional[Dict[str, Any]],
    ) -> bool:
        """Warm EPE metrics and decide whether raw entry scanning may run.

        Enabled EPE:
        - all metrics in the engine's current readiness contract must be ready;
        - incomplete warm-up clears the EPE snapshot and pauses scanning;
        - the transition is logged once per missing-feature set;
        - scanning starts only after an explicit READY transition.

        Disabled EPE:
        - never blocks the unrestricted strategy;
        - canonical telemetry is fed whenever the mandatory snapshot is usable;
        - missing telemetry remains explicit and never reuses stale values.
        """
        engine_enabled = bool(self.entry_permission_engine.enabled)
        required = self._required_epe_entry_scan_features()
        missing = tuple(
            name
            for name in required
            if snapshot is None
            or not self._canonical_metric_is_ready(snapshot.get(name))
        )

        if not engine_enabled:
            self._epe_entry_scan_ready = False
            self._epe_entry_scan_last_missing = tuple()
            if snapshot is None:
                self.entry_permission_engine.clear_market_features()
                return True
            mandatory = ("entry_atr_slope", "entry_ema_gap_signed")
            if any(
                not self._canonical_metric_is_ready(snapshot.get(name))
                for name in mandatory
            ):
                self.entry_permission_engine.clear_market_features()
                return True
            try:
                self._feed_canonical_entry_snapshot_to_epe(snapshot)
            except Exception:
                self.entry_permission_engine.clear_market_features()
                logger.debug(
                    "Canonical EPE telemetry feed unavailable while permission enforcement is disabled",
                    exc_info=True,
                )
            return True

        if missing:
            self.entry_permission_engine.clear_market_features()
            should_log = (
                self._epe_entry_scan_ready
                or missing != self._epe_entry_scan_last_missing
            )
            self._epe_entry_scan_ready = False
            self._epe_entry_scan_last_missing = missing
            if should_log:
                logger.warning(
                    "[EPE WARM-UP] Entry scanning paused; canonical metrics are getting ready | "
                    "missing=%s | price=%s | timestamp=%s",
                    list(missing),
                    current_price,
                    timestamp,
                )
            return False

        try:
            assert snapshot is not None
            self._feed_canonical_entry_snapshot_to_epe(snapshot)
        except Exception:
            self.entry_permission_engine.clear_market_features()
            self._epe_entry_scan_ready = False
            self._epe_entry_scan_last_missing = ("EPE_FEATURE_FEED_FAILED",)
            logger.exception(
                "[EPE WARM-UP] Canonical metrics were present but the atomic EPE feed failed; "
                "entry scanning remains paused"
            )
            return False

        if not self._epe_entry_scan_ready:
            logger.warning(
                "[EPE READY] Canonical EPE decision metrics are ready; entry scanning is now enabled | "
                "required=%s | timestamp=%s",
                list(required),
                timestamp,
            )
        self._epe_entry_scan_ready = True
        self._epe_entry_scan_last_missing = tuple()
        return True

    def _stage_entry_analysis(
        self,
        *,
        timestamp: datetime,
        price: float,
        updated_tick: Dict[str, Any],
        decision: EntryDecision,
        tool_snapshot: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Stage one exact, non-duplicated entry record.

        - decision_telemetry: exact EPE snapshot and outcome only.
        - analysis_telemetry: raw non-EPE observations only.
        - execution_telemetry: added after the order is executed.
        """
        def fnum(value: Any) -> Optional[float]:
            if value is None:
                return None
            try:
                if pd.isna(value):
                    return None
            except TypeError:
                pass
            return float(value)

        fast_ema = fnum(updated_tick.get("fast_ema"))
        slow_ema = fnum(updated_tick.get("slow_ema"))
        atr = fnum(updated_tick.get("atr"))
        entry_price = float(price)
        session_anchor = fnum(self.entry_telemetry_session_high)
        recent_anchor = (
            max(self.entry_telemetry_recent_prices)
            if self.entry_telemetry_recent_prices
            else None
        )
        recent_anchor = fnum(recent_anchor)

        if tool_snapshot is None:
            tool_snapshot = self._refresh_canonical_entry_feature_snapshot(
                timestamp=timestamp,
                current_price=entry_price,
                updated_tick=updated_tick,
            )
        tool_snapshot = dict(tool_snapshot or {})

        analysis_telemetry = {
            **self._preentry_market_window.rebound_snapshot(),
            "price": entry_price,
            "session_high_anchor": session_anchor,
            "recent_high_anchor": recent_anchor,
            "recent_high_window_ticks": 300,
            "atr": atr,
            "ema_fast": fast_ema,
            "ema_slow": slow_ema,
            "ema_fast_slope_points": tool_snapshot.get("ema_fast_slope_points"),
            "ema_slow_slope_points": tool_snapshot.get("ema_slow_slope_points"),
            "ema_gap_slope_points": tool_snapshot.get("ema_gap_slope_points"),
            "ema_gap_delta_last3": tool_snapshot.get("ema_gap_delta_last3"),
            "ema_gap_delta_last5": tool_snapshot.get("ema_gap_delta_last5"),
            "atr_delta_last3": tool_snapshot.get("atr_delta_last3"),
            "atr_delta_last5": tool_snapshot.get("atr_delta_last5"),
            "atr_pct_change_last3": tool_snapshot.get("atr_pct_change_last3"),
            "momentum_quality": fnum(self.signal_generator.get_momentum_quality()),
            "momentum_delta_last3": tool_snapshot.get("momentum_delta_last3"),
            "momentum_slope_last3": tool_snapshot.get("momentum_slope_last3"),
            "adverse_session_velocity": tool_snapshot.get("adverse_session_velocity"),
            "adverse_per_trade_last5": tool_snapshot.get("adverse_per_trade_last5"),
            "adverse_per_minute_last10": tool_snapshot.get("adverse_per_minute_last10"),
            "green_ticks": int(self.signal_generator.get_green_bars_count()),
            "green_required": int(self.current_green_tick_threshold),
        }

        decision_telemetry = dict(decision.telemetry or {})
        p1_shadow_ema = self._preentry_market_window.p1_shadow_ema_metrics(
            decision_telemetry.get("avoid_warning_rule_ids") or ()
        )
        if p1_shadow_ema:
            analysis_telemetry["p1_shadow_ema"] = p1_shadow_ema
        matched_entry_rule_id = (
            decision_telemetry.get("matched_entry_rule_id")
            or decision_telemetry.get("rule_id")
        )
        market_window = self._preentry_market_window
        candidate_rule_id = decision_telemetry.get("matched_entry_rule_id")
        candidate_metrics = market_window.entry_candidate_metrics(
            candidate_rule_id, decision_telemetry.get("ema_gap_delta_last5"),
            decision_telemetry.get("entry_atr"), timestamp=timestamp,
        )
        if candidate_metrics:
            candidate_metrics.update({key: decision_telemetry[key] for key in ENTRY_QUALITY_TELEMETRY_FIELDS if key in decision_telemetry})
        analysis_telemetry.update(candidate_metrics)
        analysis_telemetry.update(market_window.apple_metric_aliases(candidate_rule_id, candidate_metrics))
        self._pending_position_management_context = {
            "entry_rule_id": str(matched_entry_rule_id or ""),
            "entry_classification": str(
                decision_telemetry.get("entry_classification") or ""
            ),
            "entry_atr_pct_change_last3": fnum(
                tool_snapshot.get("atr_pct_change_last3")
            ),
            "entry_atr_slope": fnum(
                decision_telemetry.get("entry_atr_slope")
            ),
            "entry_atr": fnum(decision_telemetry.get("entry_atr")),
            "entry_ema_gap_over_atr": fnum(
                tool_snapshot.get("ema_gap_over_atr")
            ),
            "entry_ema_fast_slope_points": fnum(
                tool_snapshot.get("ema_fast_slope_points")
            ),
            "entry_ema_slow_slope_points": fnum(
                tool_snapshot.get("ema_slow_slope_points")
            ),
            "entry_momentum_delta_last3": fnum(
                tool_snapshot.get("momentum_delta_last3")
            ),
            "entry_adverse_per_minute_last10": fnum(
                tool_snapshot.get("adverse_per_minute_last10")
            ),
        }

        # Preserve exact runtime numbers. Rounding belongs only in presentation.
        self.entry_funnel["pending_entries_created"] += 1
        self._pending_entry_analysis_event = {
            "event": "ENTRY_ANALYSIS",
            "schema_version": "ENTRY_ANALYSIS_V2",
            "timestamp": timestamp.isoformat(),
            "decision_telemetry": dict(decision.telemetry or {}),
            "analysis_telemetry": analysis_telemetry,
        }
        rule_audit = getattr(getattr(self, "entry_permission_engine", None), "pending_rule_audit", None)
        if rule_audit is not None and rule_audit.entry_decision_id == decision_telemetry.get("entry_decision_id"):
            self._pending_entry_analysis_event["_rule_audit"] = rule_audit

    def pop_pending_entry_analysis_event(
        self,
        *,
        position_id: str,
        executed_qty: int,
    ) -> Optional[Dict[str, Any]]:
        event = self._pending_entry_analysis_event
        self._pending_entry_analysis_event = None
        if event is None:
            return None

        event = dict(event)
        event["execution_telemetry"] = {
            "position_id": str(position_id),
            "executed_qty": int(executed_qty),
        }
        return event

    def cancel_pending_entry(self, reason: str) -> None:
        self._pending_decision = None
        self._pending_entry_analysis_event = None
        self._pending_position_management_context = {}
        logger.info("Pending entry cancelled: %s", reason)

    def _dev_entry_snapshot(
        self,
        *,
        timestamp: datetime,
        price: float,
        updated_tick: Dict[str, Any],
    ) -> Dict[str, Any]:
        fast_ema = updated_tick.get("fast_ema")
        slow_ema = updated_tick.get("slow_ema")
        atr = updated_tick.get("atr")

        try:
            ema_gap = (
                float(fast_ema) - float(slow_ema)
                if fast_ema is not None and slow_ema is not None
                else None
            )
        except Exception:
            ema_gap = None

        epe = self.entry_permission_engine
        last_decision = getattr(epe, "last_decision", None)
        epe_telemetry = dict(getattr(last_decision, "telemetry", {}) or {})

        snapshot = {
            "ts": timestamp.strftime("%Y-%m-%d %H:%M:%S"),
            "price": round(float(price), 2),
            "in_position": bool(self.in_position),
            "epe_engine": epe_telemetry.get("engine"),
            "epe_state": getattr(last_decision, "state", None),
            "epe_final_scalar": epe_telemetry.get("final_scalar"),
            "empirical_rule_id": epe_telemetry.get("rule_id"),
            "empirical_lot_multiplier": epe_telemetry.get("lot_multiplier"),
            "entry_rules_mode": epe_telemetry.get("entry_rules_mode"),
            "entry_rule_matched": epe_telemetry.get("entry_rule_matched"),
            "entry_classification": epe_telemetry.get("entry_classification"),
            "matched_entry_rule_id": epe_telemetry.get("matched_entry_rule_id"),
            "entry_rule_execution_effect": epe_telemetry.get("entry_rule_execution_effect"),
            "permission_source": epe_telemetry.get("permission_source"),
            "avoid_action": epe_telemetry.get("avoid_action"),
            "empirical_requested_lots": epe_telemetry.get("requested_lots"),
            "empirical_approved_lots": epe_telemetry.get("approved_lots"),
            "expiry_day_awareness_enabled": epe_telemetry.get("expiry_day_awareness_enabled"),
            "expiry_day_type": epe_telemetry.get("expiry_day_type"),
            "expiry_rule_mode": epe_telemetry.get("expiry_rule_mode"),
            "final_action": epe_telemetry.get("final_action"),
            "final_scalar": epe_telemetry.get("final_scalar"),
            "v2_clean_test": epe_telemetry.get("v2_clean_test"),
            "cooldown_until": str(getattr(epe, "cooldown_until", None)),
            "reclaim_anchor": getattr(epe, "reclaim_anchor_price", None),
            "exit_tail": list(getattr(epe, "exit_history", []) or [])[-5:],
            "green_ticks": int(self.signal_generator.get_green_bars_count()),
            "green_required": int(self.current_green_tick_threshold),
            "momentum_quality": float(self.signal_generator.get_momentum_quality()),
            "atr": float(atr) if atr is not None else None,
            "fast_ema": float(fast_ema) if fast_ema is not None else None,
            "slow_ema": float(slow_ema) if slow_ema is not None else None,
            "ema_gap": ema_gap,
            "ema_gate_fast_gt_slow": bool(updated_tick.get("ema_bullish", False)),
        }

        def _round_dev_value(value: Any) -> Any:
            if isinstance(value, bool) or value is None:
                return value
            if isinstance(value, float):
                return round(value, 2)
            if isinstance(value, dict):
                return {k: _round_dev_value(v) for k, v in value.items()}
            if isinstance(value, (list, tuple)):
                return [_round_dev_value(v) for v in value]
            return value

        return _round_dev_value(snapshot)

    def _log_entry_dev_event(
        self,
        *,
        label: str,
        timestamp: datetime,
        price: float,
        updated_tick: Dict[str, Any],
        reason: str,
        decision: Optional[EntryDecision] = None,
        every_n: int = 1,
    ) -> None:
        """
        Development-stage entry diagnostics.
        Throttling is per event category. Keep this logging-only.
        """
        self._dev_entry_log_counter += 1
        if every_n > 1 and self._dev_entry_log_counter % every_n != 0:
            return

        snap = self._dev_entry_snapshot(
            timestamp=timestamp,
            price=float(price),
            updated_tick=updated_tick,
        )

        if decision is not None:
            snap.update({
                "decision_allowed": bool(decision.allowed),
                "decision_state": str(decision.state),
                "decision_lots": int(decision.lots or 0),
                "decision_size_scalar": float(decision.size_scalar or 0.0),
                "decision_reason": str(decision.reason),
                "decision_telemetry": dict(decision.telemetry or {}),
            })

        logger.info(
            "[SIGNAL AUDIT] label=%s | ts=%s | price=%.2f | reason=%s | "
            "momentum=%.3f | atr=%s | ema=%s/%s | green=%d/%d",
            label,
            snap.get("ts"),
            float(snap.get("price", price)),
            reason,
            float(snap.get("momentum_quality", 0.0) or 0.0),
            snap.get("atr"),
            snap.get("fast_ema"),
            snap.get("slow_ema"),
            int(snap.get("green_ticks", 0) or 0),
            int(snap.get("green_required", 0) or 0),
        )
        logger.debug(
            "[ENTRY_DEV] label=%s | reason=%s | ctx=%s",
            label, reason, snap,
        )

    def _avoid_rule_block_is_new(
        self, timestamp, avoid_rule_ids, entry_classification, matched_entry_rule_id,
        canonical_features, cache,
    ) -> bool:
        # The decision ID changes on every tick, so it cannot identify a
        # repeated block.  Use rule identity plus a rounded canonical snapshot
        # instead, allowing a new log when the market state materially changes.
        def _dedupe_value(value: Any) -> Any:
            if isinstance(value, (float, np.floating)):
                return round(float(value), 3)
            return value

        dedupe_payload = {
            "avoid_rule_ids": avoid_rule_ids,
            "entry_classification": entry_classification,
            "matched_entry_rule_id": matched_entry_rule_id,
            "canonical_features": {
                key: _dedupe_value(value)
                for key, value in canonical_features.items()
            },
        }
        dedupe_key = json.dumps(
            dedupe_payload,
            default=str,
            sort_keys=True,
            separators=(",", ":"),
        )
        cooldown = max(
            0.0,
            float(getattr(self, "avoid_rule_block_log_dedupe_seconds", 30.0)),
        )
        if cooldown > 0.0:
            prune_after = max(cooldown * 4.0, 300.0)
            stale_keys = []
            for key, previous_timestamp in cache.items():
                try:
                    if (timestamp - previous_timestamp).total_seconds() > prune_after:
                        stale_keys.append(key)
                except Exception:
                    stale_keys.append(key)
            for key in stale_keys:
                cache.pop(key, None)

            previous_timestamp = cache.get(dedupe_key)
            if previous_timestamp is not None:
                try:
                    elapsed = (timestamp - previous_timestamp).total_seconds()
                except Exception:
                    elapsed = cooldown
                if 0.0 <= elapsed < cooldown:
                    return False
            cache[dedupe_key] = timestamp
        return True

    def _log_avoid_rule_block_analysis(
        self,
        *,
        timestamp: datetime,
        decision: EntryDecision,
        candidate_price: Optional[float] = None,
    ) -> None:
        """Emit one durable analysis-level record for every AvoidRules denial.

        This record is intentionally independent of the module DEBUG logger.
        It contains the exact canonical decision values and the rule identities
        needed to reproduce the denial.  The complete per-rule/per-stage Avoid
        funnel remains available on accepted ENTRY_ANALYSIS records, but is not
        repeated for every denial because the rule CSV plus these canonical
        inputs are sufficient to reproduce the block.
        """
        telemetry = dict(getattr(decision, "telemetry", {}) or {})
        if telemetry.get("permission_source") != "AVOID_RULE":
            return

        raw_rule_ids = telemetry.get("avoid_rule_ids") or []
        if isinstance(raw_rule_ids, str):
            avoid_rule_ids = [raw_rule_ids]
        else:
            avoid_rule_ids = [str(value) for value in raw_rule_ids if value is not None]

        canonical_features = {
            **self._preentry_market_window.snapshot(),
            "entry_atr_slope": telemetry.get("entry_atr_slope"),
            "entry_ema_gap_signed": telemetry.get("entry_ema_gap_signed"),
            "entry_atr": telemetry.get("entry_atr"),
            "momentum_delta_last3": telemetry.get("momentum_delta_last3"),
            "adverse_recent_velocity": telemetry.get("adverse_recent_velocity"),
            "adverse_per_minute_last10": telemetry.get("adverse_per_minute_last10"),
            "adverse_points_recent_high": telemetry.get("adverse_points_recent_high"),
            "adverse_points_session_high": telemetry.get("adverse_points_session_high"),
            "session_high_drawdown": telemetry.get("session_high_drawdown"),
            "green_ticks": telemetry.get("green_ticks"),
            "seconds_since_last_entry": telemetry.get("seconds_since_last_entry"),
            "entry_time_seconds": telemetry.get("entry_time_seconds"),
            "bearish_ema_share_180s": telemetry.get("bearish_ema_share_180s"),
            "price_range_position_180s": telemetry.get("price_range_position_180s"),
            "side": telemetry.get("side"),
        }

        cache = getattr(self, "_avoid_rule_block_log_cache", None)
        if cache is None:
            cache = {}
            self._avoid_rule_block_log_cache = cache
        if not self._avoid_rule_block_is_new(
            timestamp, avoid_rule_ids, telemetry.get("entry_classification"),
            telemetry.get("matched_entry_rule_id"), canonical_features, cache,
        ):
            return

        # Keep the coverage status and every measured value (including zero).
        # A cold or gapped window otherwise repeats empty fields on each denial.
        canonical_features.update(
            (key, value)
            for key, value in self._preentry_market_window.rebound_snapshot().items()
            if value is not None
        )
        canonical_features["signed_drift_fraction_180s"] = telemetry.get("signed_drift_fraction_180s")
        canonical_features.update({key: telemetry[key] for key in ENTRY_QUALITY_TELEMETRY_FIELDS if key in telemetry})
        event = {
            "event": "AVOID_RULE_BLOCK",
            "schema_version": "AVOID_RULE_BLOCK_V2",
            "timestamp": timestamp.isoformat(),
            "entry_decision_id": telemetry.get("entry_decision_id"),
            "avoid_rule_id": avoid_rule_ids[0] if avoid_rule_ids else None,
            "avoid_rule_ids": avoid_rule_ids,
            "avoid_action": telemetry.get("avoid_action"),
            "avoid_reasons": telemetry.get("avoid_reasons") or [],
            "avoid_unresolved": telemetry.get("avoid_unresolved") or [],
            "avoid_warning_rule_ids": (
                telemetry.get("avoid_warning_rule_ids") or []
            ),
            "avoid_warning_reasons": (
                telemetry.get("avoid_warning_reasons") or []
            ),
            "reason": str(getattr(decision, "reason", "") or ""),
            "canonical_features": canonical_features,
            "entry_classification": telemetry.get("entry_classification"),
            "matched_entry_rule_id": telemetry.get("matched_entry_rule_id"),
        }
        p1_shadow_ema = self._preentry_market_window.p1_shadow_ema_metrics(
            event["avoid_warning_rule_ids"]
        )
        if p1_shadow_ema:
            event["p1_shadow_ema"] = p1_shadow_ema
        market_window = self._preentry_market_window
        matched_rule_id = event["matched_entry_rule_id"]
        candidate_metrics = market_window.entry_candidate_metrics(
            matched_rule_id, telemetry.get("ema_gap_delta_last5"), telemetry.get("entry_atr"),
            timestamp=timestamp,
        )
        if candidate_metrics:
            candidate_metrics.update({key: telemetry[key] for key in ENTRY_QUALITY_TELEMETRY_FIELDS if key in telemetry})
            event["entry_candidate_metrics"] = {
                **candidate_metrics, "candidate_price": candidate_price,
                "candidate_side": telemetry.get("side"),
            }
        apple_preentry = market_window.apple_metric_aliases(matched_rule_id, candidate_metrics)
        if apple_preentry:
            event["apple_preentry"] = {**apple_preentry, "candidate_side": telemetry.get("side")}
        if "parent_protection" in telemetry:
            event["parent_protection"] = telemetry["parent_protection"]
        avoid_funnel = telemetry.get("avoid_rule_funnel") or {}
        if candidate_metrics:
            event["matched_avoid_rule_ids"] = avoid_funnel.get("matched_rule_ids", [])
        if "apple_quality_rule_results" in avoid_funnel:
            event["apple_quality_rule_results"] = avoid_funnel["apple_quality_rule_results"]
        analysis_logger.info(
            "[AVOID_RULE_BLOCK] %s",
            json.dumps(event, default=str, separators=(",", ":")),
        )

    def _qualify_entry(
        self,
        updated_tick: Dict[str, Any],
        timestamp: datetime,
        price_float: float,
        entry_health: FeedHealthSnapshot,
        working_entry: Optional[WorkingEntryCheck] = None,
    ) -> tuple[Optional[EntryDecision], Optional[Dict[str, Any]]]:
        tick_dict = updated_tick
        # Warm the canonical feature source for a candidate or working BUY.
        # This happens before can_enter_new_position() and before raw signal
        # evaluation so EPE readiness never depends on seeing an entry
        # candidate first.
        tool_snapshot = self._refresh_canonical_entry_feature_snapshot(
            timestamp=timestamp,
            current_price=float(price_float),
            updated_tick=tick_dict,
        )

        # Refresh EPE runtime context before the entry filters run.
        self._refresh_authoritative_entry_permission_state(
            timestamp=timestamp,
            current_price=float(price_float),
        )

        # Entry scanning is paused only until the EPE engine's current
        # readiness contract is atomically staged. CLASSIFY_ONLY mode does
        # not let optional positive-classification fields gate baseline.
        metrics_ready = self._prepare_epe_entry_scanning(
            timestamp=timestamp,
            current_price=float(price_float),
            snapshot=tool_snapshot,
        )
        if not metrics_ready and working_entry is None:
            return None, tool_snapshot

        if not self.can_enter_new_position(
            timestamp, float(price_float), entry_health,
            continuing_entry=working_entry is not None,
        ):
            self._log_entry_dev_event(
                label="PRE_ENTRY_GATE_BLOCK",
                timestamp=timestamp,
                price=float(price_float),
                updated_tick=tick_dict,
                reason="can_enter_new_position=False",
                every_n=100,
            )
            if working_entry is not None:
                working_entry.allowed = False
                working_entry.reason = "ENTRY_GATE_BLOCKED"
            return None, tool_snapshot
        if not metrics_ready:
            return None, tool_snapshot

        if working_entry is not None:
            working_entry.allowed = False
            working_entry.reason = "ENTRY_FILTER_BLOCKED"
        self._pre_signal_audit["generator_invocations"] += 1
        raw_entry_ok = self.signal_generator.evaluate_entry(
            updated_tick,
            timestamp=timestamp,
            current_regime=self.current_regime,
        )
        if not raw_entry_ok:
            self._log_entry_dev_event(
                label="RAW_SIGNAL_ABSENT",
                timestamp=timestamp,
                price=float(price_float),
                updated_tick=tick_dict,
                reason="signal_generator.evaluate_entry=False",
                every_n=500,
            )
            return None, tool_snapshot
        self.entry_funnel["raw_strategy_signals"] += 1

        _atr_for_decay = updated_tick.get('atr')
        if _atr_for_decay is not None:
            if not self.signal_generator.check_momentum_decay(
                instant_lookback=self.momentum_instant_lookback,
                current_atr=float(_atr_for_decay),
                timestamp=timestamp,
                logging_enabled=self.momentum_logging_enabled,
            ):
                self._log_entry_dev_event(
                    label="MOMENTUM_DECAY_BLOCK",
                    timestamp=timestamp,
                    price=float(price_float),
                    updated_tick=tick_dict,
                    reason="check_momentum_decay=False",
                    every_n=25,
                )
                return None, tool_snapshot

        if hasattr(self, 'check_advanced_direction_filter_dynamic'):
            if not self.check_advanced_direction_filter_dynamic(tick_dict, timestamp):
                self._log_entry_dev_event(
                    label="ADF_BLOCK",
                    timestamp=timestamp,
                    price=float(price_float),
                    updated_tick=tick_dict,
                    reason="check_advanced_direction_filter_dynamic=False",
                    every_n=25,
                )
                return None, tool_snapshot
        elif not self.check_advanced_direction_filter(tick_dict, timestamp):
            self._log_entry_dev_event(
                label="ADF_BLOCK",
                timestamp=timestamp,
                price=float(price_float),
                updated_tick=tick_dict,
                reason="check_advanced_direction_filter=False",
                every_n=25,
            )
            return None, tool_snapshot

        if working_entry is not None:
            # This order already has size and protection. Use the original lots
            # and prior-entry reference to evaluate current permission.
            context = self._build_entry_permission_runtime_context(timestamp, float(price_float))
            self.entry_permission_engine.update_runtime_context(context)
            decision = self.entry_permission_engine.evaluate_entry(
                base_lots=working_entry.lots, working_entry=working_entry,
            )
            working_entry.allowed = decision.allowed
            working_entry.reason = decision.reason
            return None, tool_snapshot

        if self.control_base_sl_enabled:
            self.last_exit_was_base_sl = False

        base_lots = 0
        base_quantity = 0
        try:
            stop_loss_price = float(price_float) - float(self.base_sl_points)
            base_lots, base_quantity, _ = self.position_manager.calculate_position_size_in_lots(
                float(price_float), stop_loss_price
            )
        except Exception as e:
            self._log_entry_dev_event(
                label="BASE_LOTS_CALC_FAILED",
                timestamp=timestamp,
                price=float(price_float),
                updated_tick=tick_dict,
                reason=f"{type(e).__name__}: {e}",
                every_n=1,
            )
            base_lots = 0
            base_quantity = 0

        # The current tick's canonical snapshot was already warmed,
        # readiness-validated, and atomically fed before entry scanning.
        # Do not rebuild or feed it here; doing so would couple readiness to
        # raw entry candidates and could duplicate history samples.

        self.epe_entry_call_count += 1
        decision = self._evaluate_authoritative_entry_permission(
            timestamp=timestamp,
            current_price=float(price_float),
            base_lots=int(base_lots),
        )
        return decision, tool_snapshot

    def _generate_signal_from_tick(
        self,
        updated_tick: pd.Series,
        timestamp: datetime,
        entry_health: FeedHealthSnapshot,
        working_entry: Optional[WorkingEntryCheck] = None,
    ) -> Optional[TradingSignal]:
        try:
            price = None
            if 'close' in updated_tick:
                price = updated_tick['close']
            elif 'price' in updated_tick:
                price = updated_tick['price']

            price_float = float(price) if price is not None and not isinstance(price, (int, float)) else price  # type: ignore[arg-type]
            if price_float is None:
                self._pre_signal_audit["market_data_invalid"] += 1
                return None

            tick_dict = updated_tick if isinstance(updated_tick, dict) else updated_tick.to_dict()  # type: ignore[union-attr]

            if working_entry is not None and working_entry.allowed is None and entry_health.entry_allowed:
                try:
                    self._qualify_entry(
                        tick_dict, timestamp, float(price_float), entry_health, working_entry,
                    )
                except Exception:
                    working_entry.allowed = None
                    logger.exception("Working BUY permission unavailable")

            if self.in_position:
                self._update_cts_h_replay_state(timestamp=timestamp, current_price=float(price_float))
                try:
                    self._build_exit_market_snapshot(
                        timestamp=timestamp,
                        current_price=float(price_float),
                        updated_tick=tick_dict,
                    )
                except Exception:
                    logger.exception("EXIT_ANALYSIS tick snapshot failed")
                metric_signal = self._check_csv_metric_exit(timestamp, float(price_float), tick_dict)
                if metric_signal is not None:
                    return metric_signal
                early_failure_signal = self._check_early_failure_management(
                    timestamp=timestamp,
                    current_price=float(price_float),
                    updated_tick=tick_dict,
                )
                if early_failure_signal is not None:
                    return early_failure_signal
                ratchet_exit_signal = self._check_tp2_adverse_ratchet_exit(
                    timestamp=timestamp,
                    current_price=float(price_float),
                    updated_tick=tick_dict,
                )
                if ratchet_exit_signal is not None:
                    return ratchet_exit_signal

                exit_price = updated_tick.get('close') or updated_tick.get('price')
                exit_atr = updated_tick.get('atr')
                if exit_price is not None:
                    exit_price_float = float(exit_price) if not isinstance(exit_price, (int, float)) else exit_price
                    exit_atr_float = float(exit_atr) if exit_atr is not None and not isinstance(exit_atr, (int, float)) else exit_atr
                    if not self.check_momentum_exit_filter(
                        current_price=float(exit_price_float),
                        current_atr=exit_atr_float,
                    ):
                        return TradingSignal(
                            action="CLOSE",
                            timestamp=timestamp,
                            price=exit_price_float,
                            reason="Momentum Exit"
                        )

                should_exit, exit_reason = self.should_exit_for_session(timestamp)
                if should_exit:
                    return TradingSignal(
                        action="CLOSE",
                        timestamp=timestamp,
                        price=float(price_float),
                        reason=f"Strategy Signal: {exit_reason}"
                    )
                return None

            if working_entry is not None:
                return None

            decision, tool_snapshot = self._qualify_entry(
                tick_dict, timestamp, float(price_float), entry_health,
            )
            if decision is None:
                return None
            if not bool(decision.allowed):
                self._pending_decision = None
                self._pending_entry_analysis_event = None
                block_telemetry = dict(getattr(decision, "telemetry", {}) or {})
                block_label = (
                    "AVOID_RULE_BLOCK"
                    if block_telemetry.get("permission_source") == "AVOID_RULE"
                    else "EPE_BLOCK"
                )
                if getattr(self.entry_permission_engine, "pending_rule_audit", None) is None:
                    if block_label == "AVOID_RULE_BLOCK":
                        self._log_avoid_rule_block_analysis(
                            timestamp=timestamp, decision=decision, candidate_price=float(price_float),
                        )
                    self._log_entry_dev_event(
                        label=block_label, timestamp=timestamp, price=float(price_float),
                        updated_tick=tick_dict, reason=str(decision.reason), decision=decision,
                    )
                return TradingSignal(
                    action="HOLD",
                    timestamp=timestamp,
                    price=price_float,
                    reason=f"Final Entry Permission Blocked | {decision.reason}",
                )

            self._pending_decision = decision

            entry_decision_reason = str(self._pending_decision.reason).strip()
            duplicated_state_prefix = f"STATE={self._pending_decision.state} | "
            if entry_decision_reason.startswith(duplicated_state_prefix):
                entry_decision_reason = entry_decision_reason[len(duplicated_state_prefix):].strip()

            self._stage_entry_analysis(
                timestamp=timestamp,
                price=float(price_float),
                updated_tick=updated_tick,
                decision=self._pending_decision,
                tool_snapshot=tool_snapshot,
            )

            decision_telemetry = dict(self._pending_decision.telemetry or {})
            approval_label = (
                "BUY_APPROVED_ENTRY_CLASSIFIED"
                if decision_telemetry.get("entry_rule_matched") is True
                else "BUY_APPROVED_BASELINE_UNCLASSIFIED"
            )

            if getattr(self.entry_permission_engine, "pending_rule_audit", None) is None:
                self._log_entry_dev_event(
                    label=approval_label,
                    timestamp=timestamp,
                    price=float(price_float),
                    updated_tick=tick_dict,
                    reason=entry_decision_reason,
                    decision=self._pending_decision,
                    every_n=1,
                )

            return TradingSignal(
                action="BUY",
                timestamp=timestamp,
                price=price_float,
                state=str(self._pending_decision.state),
                reason=entry_decision_reason,
                metadata={
                    "health_snapshot_sequence": (
                        entry_health.snapshot_sequence
                    ),
                    "connection_generation": (
                        entry_health.connection_generation
                    ),
                },
            )

        except Exception as e:
            return self.error_handler.handle_error(
                error=e,
                context="signal_generation",
                severity=ErrorSeverity.HIGH,
                default_return=None
            )



    def reset_daily_counters(self, now: datetime):
        """
        Reset daily counters for a new trading session.
        
        Args:
            now: Current timestamp
        """
        self.daily_stats = {
            'trades_today': 0,
            'pnl_today': 0.0,
            'last_trade_time': None,
            'session_start_time': now
        }
        self.last_signal_time = None
        self.loss_limit_blocked = False
        self.tick_count = 0
        self.raw_entry_trigger_count = 0
        self.epe_entry_call_count = 0
        self.entry_rule_match_count = 0
        self.duplicate_or_nonpositive_dt_count = 0
        self._entry_source_previous_timestamp = None
        self._avoid_rule_block_log_cache.clear()
        self._pre_signal_audit = {
            "ticks_seen": 0,
            "market_data_invalid": 0,
            "symbol_guard_failed": 0,
            "session_gate_failed": 0,
            "strategy_not_ready": 0,
            "generator_invocations": 0,
        }
        self.entry_funnel = {
            "ticks_processed": 0,
            "raw_strategy_signals": 0,
            "entry_rule_evaluations": 0,
            "entry_rule_matches": 0,
            "pending_entries_created": 0,
            "avoid_rule_evaluations": 0,
            "avoid_rule_matches": 0,
            "clearance_pending": 0,
            "fresh_revalidations": 0,
            "entries_authorized": 0,
        }
        self.warmup_complete = False
        self.session_start_time = None
        self.session_warmup_complete = False
        self.signal_generator.reset_session_state()
        self.entry_ema_sep_ok_ticks = 0
        self._pending_decision = None
        self._pending_entry_analysis_event = None
        self._pending_position_management_context = {}
        self._active_position_management = {}
        self._previous_completed_parent_targets = None
        self._early_management_price_history.clear()
        self._cts_h_replay_state = {}
        self.position_entry_decision_id = None
        if hasattr(self, "entry_permission_engine") and hasattr(self.entry_permission_engine, "on_session_start"):
            self.entry_permission_engine.on_session_start()
        self.entry_telemetry_session_high = None
        self.entry_telemetry_recent_prices.clear()
        self._preentry_market_window.reset()
        self._last_parent_veto = None
        for history_values in self._entry_tool_history.values():
            history_values.clear()
        self._last_canonical_entry_feature_snapshot = None
        self._epe_entry_scan_ready = False
        self._epe_entry_scan_last_missing = tuple()
        
        # NEW: Initialize direction filter for session
        self.initialize_direction_filter_session(now)

        # Log daily reset via high-perf logger
        self.perf_logger.session_start(f"Daily counters reset for {now.date()}")

    def validate_parameters(self) -> List[str]:
        """
        Validate strategy parameters.
        
        Returns:
            List of validation errors (empty if valid)
        """
        errors = []
        
        # Check for required parameters
        required_params = [
            'fast_ema', 'slow_ema', 'macd_fast', 'macd_slow', 'macd_signal',
            'consecutive_green_bars', 'atr_len'
        ]
        
        for param in required_params:
            try:
                self.config_accessor.get_strategy_param(param)
            except KeyError:
                errors.append(f"Missing required parameter: {param}")
        
        # Typical validation rules
        if self.use_ema_crossover:
            if self.fast_ema >= self.slow_ema:
                errors.append("fast_ema must be less than slow_ema")
        if self.use_htf_trend:
            try:
                htf_period = self.config_accessor.get_strategy_param('htf_period')
                if htf_period <= 0:
                    errors.append("htf_period must be positive")
            except KeyError:
                errors.append("Missing required parameter: htf_period")
        
        # Validate risk parameters
        if self.max_positions_per_day <= 0:
            errors.append("max_positions_per_day must be positive")
        
        # Validate session parameters
        if self.session_start >= self.session_end:
            errors.append("Session start must be before session end")
        
        return errors
    def _check_consecutive_green_ticks(self) -> bool:
        """Check if we have enough consecutive green ticks for entry using dynamic threshold."""
        return self.get_green_bars_count() >= self.current_green_tick_threshold

    def get_green_bars_count(self) -> int:
        return int(self.signal_generator.get_green_bars_count())

    def _validate_all_required_parameters(self):
        """
        COMPREHENSIVE FAIL-FAST VALIDATION
        Every parameter used by live strategy must exist in defaults.py
        NO FALLBACKS ALLOWED - fail immediately if ANY parameter missing
        """
        required_params = [
            # Strategy parameters
            ('strategy', 'use_ema_crossover'),
            ('strategy', 'use_macd'),
            ('strategy', 'use_vwap'),
            ('strategy', 'use_rsi_filter'),
            ('strategy', 'use_htf_trend'),
            ('strategy', 'use_bollinger_bands'),
            ('strategy', 'use_atr'),
            ('strategy', 'fast_ema'),
            ('strategy', 'slow_ema'),
            ('strategy', 'consecutive_green_bars'),
            ('strategy', 'noise_filter_enabled'),
            ('strategy', 'noise_filter_percentage'),
            ('strategy', 'noise_filter_min_ticks'),
            
            # Session parameters
            ('session', 'start_hour'),
            ('session', 'start_min'),
            ('session', 'end_hour'),
            ('session', 'end_min'),
            ('session', 'start_buffer_minutes'),
            ('session', 'end_buffer_minutes'),
            ('session', 'no_trade_start_minutes'),
            ('session', 'no_trade_end_minutes'),
            ('session', 'timezone'),
            
            # Risk parameters
            ('risk', 'max_positions_per_day'),
            ('risk', 'base_sl_points'),
            ('risk', 'rapidfire_sl_detection_enabled'),
            ('risk', 'rapidfire_sl_count_threshold'),
            ('risk', 'rapidfire_sl_time_window_seconds'),
            ('risk', 'rapidfire_sl_cooloff_seconds'),
            ('risk', 'rapidfire_sl_min_notional_loss'),
            ('risk', 'rapidfire_sl_detection_logging_enabled'),
            ('risk', 'reentry_trigger_patterns'),
            ('risk', 'reentry_observe_only'),
            ('risk', 'reentry_pattern_logging_enabled'),
            ('risk', 'reentry_gate_enforced'),
            ('risk', 'reentry_ema9_period'),
            ('risk', 'reentry_quality_min_fragile'),
            ('risk', 'reentry_quality_min_locked'),
            ('risk', 'reentry_quality_danger_sequence_bump'),
            ('risk', 'reentry_reclaim_buffer_points'),
            ('risk', 'reentry_bsl_reclaim_buffer_points'),
            ('risk', 'reentry_bsl_cooldown_seconds'),
            ('risk', 'reentry_ema_positive_ticks_locked'),
            ('risk', 'reentry_gate_logging_enabled'),
            ('risk', 'reentry_unlock_tp_repairs_required'),
            ('risk', 'reentry_unlock_to_fragile_after_first_tp'),
            ('risk', 'reentry_unlock_ema_positive_ticks_required'),
            ('risk', 'reentry_fragile_min_hold_exits'),
            ('risk', 'reentry_fragile_tp_repairs_required'),
            
            # Momentum Optimization Parameters (Phase 0)
            ('risk', 'momentum_time_window_seconds'),
            ('risk', 'momentum_block_threshold_ticks'),
            ('risk', 'momentum_recovery_ticks_required'),
            ('risk', 'momentum_regime_factor_trending'),
            ('risk', 'momentum_regime_factor_choppy'),
            ('risk', 'momentum_regime_factor_transition'),
            ('risk', 'enable_optimized_momentum'),

            # MFP Filter
            ('risk', 'mfp_enabled'),
            ('risk', 'mfp_buffer_points'),
            ('risk', 'mfp_filter_duration_seconds'),
            
            # Instrument parameters
            ('instrument', 'symbol')
        ]

        # Dynamically append parameters ONLY if the feature is enabled
        try:
            if self.config_accessor.get_strategy_param('use_macd', False):
                required_params.extend([
                    ('strategy', 'macd_fast'),
                    ('strategy', 'macd_slow'),
                    ('strategy', 'macd_signal')
                ])

            if self.config_accessor.get_strategy_param('use_rsi_filter', False):
                required_params.extend([
                    ('strategy', 'rsi_oversold'),
                    ('strategy', 'rsi_overbought')
                ])
                
            if self.config_accessor.get_strategy_param('use_htf_trend', False):
                required_params.append(('strategy', 'htf_period'))
                
            if self.config_accessor.get_strategy_param('use_atr', False):
                required_params.append(('strategy', 'atr_len'))
                
        except Exception:
            # Let the main loop catch missing top-level flags
            pass

        missing = []
        for section, key in required_params:
            try:
                if section == 'strategy':
                    self.config_accessor.get_strategy_param(key)
                elif section == 'session':
                    self.config_accessor.get_session_param(key)
                elif section == 'risk':
                    self.config_accessor.get_risk_param(key)
                elif section == 'instrument':
                    self.config_accessor.get_instrument_param(key)
            except KeyError:
                missing.append(f"{section}.{key}")
        
        # Additional SSOT validation: Check that current instrument exists in instrument_mappings
        try:
            current_symbol = self.config_accessor.get_instrument_param('symbol')
            lot_size = self.config_accessor.get_current_instrument_param('lot_size')
            tick_size = self.config_accessor.get_current_instrument_param('tick_size')
            # If we get here, SSOT is properly configured
        except KeyError as e:
            missing.append(f"SSOT instrument mapping for current symbol: {str(e)}")
        
        if missing:
            raise ValueError(
                f"FATAL: Live strategy requires ALL parameters in defaults.py. Missing: {missing}. "
                f"Add these to config/defaults.py DEFAULT_CONFIG before proceeding."
            )

    # Regime detection helper methods
    def _check_and_start_session(self, current_time: datetime) -> bool:
        """
        Detect session start and trigger regime loading (if enabled).
        VR data collection happens regardless of regime_enabled flag.
        Called on first tick of trading day.
        
        Args:
            current_time: datetime object normalized by the clock SSOT
        
        Returns:
            bool: True if session was just started
        """
        # ALWAYS track session start for VR data collection
        # Regime config switching only happens if regime_enabled=True
        
        if current_time.tzinfo is None:
            raise ValueError("Session event time must be timezone-aware")
        current_time = to_market_time(current_time)
        
        # Get current date
        today = current_time.date()
        
        # Check if this is a new session
        if not self.session_started or self.session_date != today:
            # Ensure we're within market hours (use config session times)
            session_start_hour = self.config_accessor.get_session_param('start_hour')
            session_end_hour = self.config_accessor.get_session_param('end_hour')
            
            if session_start_hour <= current_time.hour < session_end_hour:
                logger.info("="*80)
                logger.info("SESSION START DETECTED: %s", today)
                logger.info("="*80)
                
                self.session_started = True
                self.session_date = today
                self.regime_validated = False
                self.reset_daily_counters(current_time)
                if self.position_manager is not None:
                    self.position_manager.rollover_to_trading_date(
                        current_time
                    )
                    self.daily_stats['trades_today'] = (
                        self.position_manager.entries_opened_on(current_time)
                    )
                
                # Trigger regime loading ONLY if regime detection is enabled
                if self.regime_enabled:
                    self._load_preliminary_regime()
                else:
                    # Still track session date for VR data collection
                    self.current_regime = None
                    self.signal_generator.set_current_regime(None)
                    logger.info("Session started (regime detection disabled - VR data collection only)")
                
                return True
        
        return False

    def _load_preliminary_regime(self):
        """Load yesterday's VR and detect preliminary regime"""
        try:
            from ..utils.regime_detector import detect_regime
            
            # Load yesterday's data (only if enabled)
            yesterday_vr = None
            if self.vr_use_previous_session and self.regime_storage is not None:
                yesterday_data = self.regime_storage.load_yesterday_data()
                
                if yesterday_data:
                    yesterday_vr = yesterday_data['vr']
                    logger.info(f"Loaded yesterday's VR: {yesterday_vr:.2f}")
                else:
                    logger.info("No yesterday's data - using TRANSITION regime")
            else:
                logger.info("Previous session data disabled - using TRANSITION regime")
            
            # Detect regime from yesterday's VR
            regime = detect_regime(yesterday_vr, self.config)
            self.current_regime = regime
            self.signal_generator.set_current_regime(regime)
            
            logger.info("Preliminary regime detected: %s", regime)
            
            # Regime switching is deliberately dormant during the isolation
            # refactor. Detection remains observational; the frozen runtime
            # configuration is never replaced during a session.
            logger.info(
                "Regime detected as %s; runtime config switching is dormant",
                regime,
            )
            
        except Exception as e:
            logger.error(f"Failed to load preliminary regime: {e}", exc_info=True)
            # Fallback to TRANSITION regime
            self.current_regime = 'TRANSITION'
            self.signal_generator.set_current_regime('TRANSITION')

    def _switch_to_regime_config(self, new_config: MappingProxyType):
        """
        Switch to regime-specific config.
        Replaces entire config object and recreates ConfigAccessor.
        
        Args:
            new_config: New frozen config from build_regime_config()
        """
        logger.info("Switching to %s config...", self.current_regime)
        
        # Replace entire config object and accessor
        self.config = new_config
        self.config_accessor = ConfigAccessor(new_config)
        
        # Re-initialize indicators with new params
        self._reinitialize_indicators()
        
        logger.info(
            f"Ã¢Å“â€œ Config switched to {self.current_regime}: "
            f"use_macd={self.config_accessor.get_strategy_param('use_macd')}, "
            f"trade_blocks={len(self.config_accessor.get_strategy_param('trade_blocks'))}"
        )

    def _reinitialize_indicators(self):
        """Re-initialize indicators with new config params"""
        self.config_accessor = ConfigAccessor(self.config)
        self.signal_generator.reinitialize_for_regime(self.config_accessor)
        self.use_macd = self.signal_generator.use_macd
        self.macd_fast = self.signal_generator.macd_fast
        self.macd_slow = self.signal_generator.macd_slow
        self.macd_signal = self.signal_generator.macd_signal
        logger.info(
            f"Indicators re-initialized: MACD={self.use_macd}, "
            f"params={self.macd_fast}/{self.macd_slow}/{self.macd_signal}"
        )

    def _validate_regime_at_10am(self, current_time: datetime):
        """
        Validate regime at 10 AM using today's data.
        Logs mismatches but doesn't switch (regime frozen for the day).
        
        Args:
            current_time: datetime from tick (time zone-aware)
        """
        if not self.regime_enabled or self.regime_validated:
            return
        
        if current_time.tzinfo is None:
            raise ValueError("Regime validation time must be timezone-aware")
        
        # Get validation time from config
        validation_hour = int(self.config_accessor.get_regime_param('validation_time_hour'))  # type: ignore[arg-type]
        validation_minute = int(self.config_accessor.get_regime_param('validation_time_minute'))  # type: ignore[arg-type]
        
        # Check if we've reached validation time
        if (current_time.hour > validation_hour or 
            (current_time.hour == validation_hour and current_time.minute >= validation_minute)):
            
            # Additional check: ensure we have enough data (12 periods = 60 minutes)
            if self.vr_tracker is None:
                return
            vr_buffer_size = self.vr_tracker.get_buffer_size()
            
            if vr_buffer_size >= 12:
                from ..utils.regime_detector import detect_regime
                
                # Calculate VR with today's data
                yesterday_tr_buffer: list[float] = []
                if self.vr_use_previous_session and self.regime_storage is not None:
                    buffer = self.regime_storage.get_yesterday_tr_buffer()
                    yesterday_tr_buffer = buffer if buffer is not None else []
                today_vr = self.vr_tracker.calculate_vr(yesterday_tr_buffer)
                
                if today_vr is not None:
                    # Detect regime from today's VR
                    validated_regime = detect_regime(today_vr, self.config)
                    
                    # Compare with preliminary regime
                    if validated_regime != self.current_regime:
                        logger.warning(
                            f"Regime mismatch at 10 AM: preliminary={self.current_regime}, "
                            f"validated={validated_regime}, VR={today_vr:.2f}. "
                            f"Keeping preliminary regime for the day."
                        )
                    else:
                        logger.info(
                            f"Regime validated at 10 AM: {validated_regime}, VR={today_vr:.2f}"
                        )
                    
                    self.regime_validated = True
                else:
                    logger.debug(f"Waiting for more data for validation ({vr_buffer_size}/12 periods)")
            else:
                logger.debug(
                    f"Waiting for more data for validation "
                    f"({vr_buffer_size}/12 periods)"
                )

    def log_entry_funnel(self) -> None:
        """Log the current session's entry-decision funnel counters."""
        logger.info(
            "[ENTRY FUNNEL] ticks=%d | raw_signals=%d | "
            "entry_evals=%d | entry_matches=%d | pending_created=%d | "
            "avoid_evals=%d | avoid_matches=%d | clearance_pending=%d | "
            "revalidations=%d | authorized=%d",
            self.entry_funnel["ticks_processed"],
            self.entry_funnel["raw_strategy_signals"],
            self.entry_funnel["entry_rule_evaluations"],
            self.entry_funnel["entry_rule_matches"],
            self.entry_funnel["pending_entries_created"],
            self.entry_funnel["avoid_rule_evaluations"],
            self.entry_funnel["avoid_rule_matches"],
            self.entry_funnel["clearance_pending"],
            self.entry_funnel["fresh_revalidations"],
            self.entry_funnel["entries_authorized"],
        )

    def log_entry_source_audit(self) -> None:
        """Log the four counters that distinguish signal-source failure modes."""
        logger.warning(
            "[ENTRY SOURCE AUDIT] raw_triggers=%d | epe_calls=%d | "
            "entry_matches=%d | nonpositive_dt=%d",
            self.raw_entry_trigger_count,
            self.epe_entry_call_count,
            self.entry_rule_match_count,
            self.duplicate_or_nonpositive_dt_count,
        )
        if hasattr(self.signal_generator, "log_signal_gate_audit"):
            self.signal_generator.log_signal_gate_audit()
        logger.warning("[PRE SIGNAL AUDIT] %s", self._pre_signal_audit)

    def on_session_end(self, event_time: datetime):
        """Finalize entry telemetry and persist regime data when enabled."""
        if event_time.tzinfo is None:
            raise ValueError("Session end event time must be timezone-aware")
        self.log_entry_funnel()
        if hasattr(self, "entry_permission_engine") and hasattr(self.entry_permission_engine, "on_session_end"):
            self.entry_permission_engine.on_session_end()
        self.position_entry_decision_id = None

        # VR/regime persistence is optional.  Do not write a synthetic
        # ``UNKNOWN`` regime when regime detection has been deliberately
        # disabled: the storage contract only accepts detected regimes.
        if not self.regime_enabled:
            logger.info(
                "Regime persistence skipped at session end "
                "(regime detection disabled)"
            )
            return

        if self.vr_tracker is None:
            return
        
        try:
            # CRITICAL: use the session date derived from the explicit event time.
            if self.session_date is None:
                raise RuntimeError("session_date is None - cannot save regime data")
            
            session_date_str = self.session_date.isoformat()
            
            # Get TR buffer and calculate final VR
            tr_buffer = self.vr_tracker.save_for_next_session()
            yesterday_tr_buffer: list[float] = []
            if self.vr_use_previous_session and self.regime_storage is not None:
                buffer = self.regime_storage.get_yesterday_tr_buffer()
                if buffer is not None:
                    yesterday_tr_buffer = buffer
            final_vr = self.vr_tracker.calculate_vr(yesterday_tr_buffer)
            
            if final_vr is None:
                logger.warning("Cannot save regime data - insufficient VR data")
                return
            
            # Use the preliminary regime when the scheduled validation has not
            # happened yet; a disabled regime path returned above.
            regime = self.current_regime if self.current_regime else 'TRANSITION'
            
            # Save session data with HISTORICAL date (from tick timestamp)
            if self.regime_storage is None:
                raise RuntimeError("Cannot save regime data - regime_storage is None")
            self.regime_storage.save_session_data(
                tr_buffer=tr_buffer,
                vr=final_vr,
                regime=regime,
                date=session_date_str,  # Uses tick date, not today()
                event_time=event_time,
            )
            
            logger.info(
                f"Saved regime data for {session_date_str}: VR={final_vr:.2f}, "
                f"regime={regime}, TR_buffer_size={len(tr_buffer)}"
            )
            
        except Exception as e:
            logger.error(f"Failed to save regime data at session end: {e}", exc_info=True)
            raise

    def run_live_loop(self):
        """The main loop for cloud-native execution."""
        while True:
            # Check for stop signal
            if self.stop_requested:
                logger.info("Exit signal received. Cleaning up...")
                break
            # Logic for processing ticks goes here (handled via on_tick in cloud context)
            import time
            time.sleep(1)

if __name__ == "__main__":
    # Minimal smoke test for development
    test_params = {
        'use_ema_crossover': True, 'fast_ema': 9, 'slow_ema': 21, 'ema_points_threshold': 2,
        'use_macd': True, 'macd_fast': 12, 'macd_slow': 26, 'macd_signal': 9,
        'use_vwap': True, 'use_htf_trend': True, 'htf_period': 20, 'symbol': 'NIFTY24DECFUT', 'lot_size': 15, 'tick_size': 0.05,
        'session': {'start_hour': 9, 'start_min': 15, 'end_hour': 15, 'end_min': 30, 'start_buffer_minutes': 5, 'end_buffer_minutes': 20, 'timezone': 'Asia/Kolkata'},
        'max_positions_per_day': 25,
        'base_sl_points': 15
    }
    from types import MappingProxyType
    import core.indicators as indicators
    # Convert dict to MappingProxyType for test
    test_config = MappingProxyType(test_params)  # type: ignore[arg-type, assignment]
    strat = ModularIntradayStrategy(test_config, indicators)  # type: ignore[arg-type]
    print("Parameter validation errors:", strat.validate_parameters())
